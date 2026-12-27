"""2026-12-26 service qualification with temporary hubs and synthetic records.
The optional real rclone test uses only two private local directories.
"""

import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import literature_service as service
import literature_drive_transfer as drive
import literature_store as store


class Local:
    def __init__(self, root):
        self.root = root
        self.transferred = 0
        self.deadline = time.monotonic() + 300

    def account(self, n):
        self.transferred += n

    def run(self, args, out, limit):
        self.assert_copy(args)

        def folder(name):
            return (
                self.root / name.split(":")[1]
                if name.startswith("test:")
                else Path(name)
            )

        src, dst = map(folder, args[1:3])
        dest = dst
        dest.mkdir(exist_ok=True, parents=True)
        for name in (
            Path(args[args.index("--files-from-raw") + 1]).read_text().splitlines()
        ):
            shutil.copyfile(src / name, dst / name)
        return 0

    def assert_copy(self, args):
        assert args[0] == "copy" and "--files-from-raw" in args
        if args[2].startswith("test:"):
            assert "--immutable" in args

    def read(self, path, limit, missing=False):
        return (self.root / path).read_bytes()

    def record_metadata(self, keys):
        return {
            k: ((self.root / "records" / (k + ".json")).stat().st_size, k) for k in keys
        }

    def upload_bytes(self, path, raw, mutable=False):
        target = self.root / path
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.write_bytes(raw)


class ServiceTest(unittest.TestCase):
    def setUp(self):
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.store = store.Store(self.base / "hub")
        self.store.init()
        self.other = store.Store(self.base / "peer")
        self.other.init()
        self.state = self.store.root / ".drive-transfer"
        self.state.mkdir(mode=0o700)
        cfg = dict(
            node="hub",
            peers=["peer"],
            remote="test",
            folder_id="folder",
            team_drive="",
            max_run_bytes=1 << 28,
            max_object_bytes=1 << 24,
            min_free_bytes=0,
            lock_wait_seconds=0,
        )
        self.h = service.Hub(drive, store, self.store, cfg, self.state)
        self.h.directories(True)
        self.cloud = Local(self.other.root)
        self.h.transport = lambda: self.cloud
        self.rec = self.add(self.other, "1", b"peer")
        self.flat = self.other.root / "objects/sha256" / self.rec["object_sha256"]
        shutil.copyfile(self.other.object_path(self.rec["object_sha256"]), self.flat)
        self.own = self.add(self.store, "2", b"own")
        drive.publish_manifest(self.cloud, "hub", set(), None)
        drive.publish_manifest(self.cloud, "peer", {store.record_hash(self.rec)}, None)

    def add(self, target, i, raw):
        path = self.base / "blob"
        path.write_bytes(raw)
        return target.import_file(
            path, "doi:10.1234/" + i, "pdf", "application/pdf", "", "open-access"
        )

    def request(self, i):
        return self.h.request("doi:10.1234/" + i, "pdf")

    def test_offline_and_ambiguous(self):
        with drive.operation_lock(self.state):
            self.assertEqual(self.h.lookup(self.request("2"))[1], 0)
            self.add(self.store, "2", b"alternative")
            self.assertEqual(self.h.lookup(self.request("2"))[1], 4)
            self.assertEqual(
                self.h.lookup(
                    self.h.request("doi:10.1234/2", "pdf", self.own["object_sha256"])
                )[1],
                0,
            )

    def test_queue_and_replay(self):
        for _ in range(2):
            self.assertEqual(self.h.lookup(self.request("1"))[1], 3)
        self.assertEqual(len(self.h.pending()), 1)
        self.h.run(1, 1, 1)
        self.assertEqual(self.h.stats["added_to_manifest"], 1)
        self.assertEqual(self.h.stats["imported"], 1)
        self.assertEqual(self.h.lookup(self.request("1"))[1], 0)
        self.assertEqual(self.h.lookup(self.request("3"))[1], 1)
        self.assertEqual(self.h.pending(), [])
        self.h.run(5, 1, 5)
        self.assertEqual(len(self.h.own), 2)
        self.h.run(5, 1, 5)
        self.assertEqual(self.h.stats["remaining_publication_records"], 0)
        self.assertEqual(len(self.h.own), 2)

    def test_partial_cannot_claim_absence(self):
        more = self.add(self.other, "3", b"peer2")
        drive.publish_manifest(
            self.cloud, "peer", {store.record_hash(r) for r in (self.rec, more)}, None
        )
        self.h.run(0, 1, 1)
        self.assertEqual(self.h.lookup(self.request("9"))[1], 3)
        self.h.run(0, 1, 1)
        self.assertEqual(self.h.lookup(self.request("9"))[1], 1)
        data = self.h.read(self.h.index)
        data["at"] = 0
        self.h.write(self.h.index, data)
        self.assertEqual(self.h.lookup(self.request("9"))[1], 3)
        data["members"]["peer"] = []
        self.h.write(self.h.index, data)
        with self.assertRaises(ValueError):
            self.h.cached()

    def test_corrupt_payload(self):
        self.flat.write_bytes(b"oops")
        with self.assertRaises(ValueError):
            self.h.run(1, 1, 1)
        self.assertEqual(drive.read_manifest_head(self.cloud, "hub")[0], [])
        self.assertFalse(self.h.intent.exists())

    def test_lock_event(self):
        with patch.object(drive, "inspect_auth"), drive.operation_lock(self.state):
            result, code = self.h.worker(1, 1, 1)
        self.assertEqual((code, result["reason"]), (1, "lock_busy"))
        self.assertEqual(self.h.report()["last_hour"]["failures"], 1)

    def test_deadline_and_recovery(self):
        self.cloud.deadline = time.monotonic() + 5
        self.h.run(2, 1, 1)
        self.assertEqual(self.h.own, set())
        self.cloud.deadline = time.monotonic() + 300
        upload = self.cloud.upload_bytes

        def fault(path, raw, mutable=False):
            upload(path, raw, mutable)
            if mutable:
                raise TimeoutError

        with (
            patch.object(self.cloud, "upload_bytes", fault),
            self.assertRaises(TimeoutError),
        ):
            self.h.run(2, 1, 2)
        self.h.run(2, 1, 2)
        self.assertEqual(self.h.stats["recovered"], 2)
        self.assertEqual(len(self.h.own), 2)

    def test_bad_queue(self):
        self.h.write(self.h.requests / "bad.json", {"path": "../outside"})
        with self.assertRaises((ValueError, KeyError)):
            self.h.pending()

    def test_selected_publish_and_status(self):
        key = store.record_hash(self.own)
        cmd = ["sync", "--record-sha256", key]
        self.assertEqual(service.client(self.h, {}, cmd)[1], 2)
        with patch.object(drive, "inspect_auth"):
            result, code = self.h.worker(1, 1, 1)
        self.assertEqual((code, result["requested"]), (0, 1))
        self.assertEqual(self.h.own, {key})
        self.assertEqual(service.client(self.h, {}, cmd)[1], 0)
        self.assertEqual(self.h.report()["last_hour"]["added"], 1)
        self.assertEqual(list((self.h.base / "priority").iterdir()), [])

    def test_ingestion_defers_and_preserves_argv(self):
        for verb in ("ingest", "ingest-artifact"):
            args = [verb, "example", "--id", "doi:10.1234/2"]
            with patch.object(service, "pinned"), patch.object(os, "execve") as called:
                service.client(
                    self.h, {"legacy": "prior", "legacy_sha256": "test"}, args
                )
            self.assertEqual(
                called.call_args[0][1], ["prior", verb, "--defer", *args[1:]]
            )

    def test_local_only_does_not_queue(self):
        result, code = service.client(
            self.h,
            {},
            ["get", "--kind", "pdf", "--id", "doi:10.1234/1", "--local-only"],
        )
        self.assertEqual((code, result["status"]), (3, "uncached"))
        self.assertEqual(self.h.pending(), [])

    def test_network_problem_preserves_request(self):
        q = self.request("1")
        self.h.queue(q)
        with (
            patch.object(drive, "inspect_auth"),
            patch.object(
                self.cloud,
                "read",
                side_effect=drive.TransferError(
                    "Remote read failed or exceeded its bound"
                ),
            ),
        ):
            event, code = self.h.worker(1, 1, 1)
        self.assertEqual((code, event["detail"]), (1, "remote_read_failed"))
        self.assertEqual(self.h.lookup(q)[0]["status"], "network_unavailable")
        self.assertEqual(len(self.h.pending()), 1)

    def test_immutable_upload_readback_failure_never_moves_head(self):
        key = store.record_hash(self.own)
        original = self.cloud.run

        def sabotage(args, out, limit):
            result = original(args, out, limit)
            if args[2] == "test:records":
                (self.other.root / "records" / (key + ".json")).write_bytes(b"wrong")
            return result

        self.cloud.run = sabotage
        with self.assertRaises(ValueError):
            self.h.run(2, 1, 1)
        self.assertEqual(drive.read_manifest_head(self.cloud, "hub")[0], [])

    @unittest.skipUnless(shutil.which("rclone"), "optional local rclone")
    def test_local_rclone(self):
        cfg = dict(
            self.h.cfg,
            rclone_binary=shutil.which("rclone"),
            rclone_config="/dev/null",
            run_timeout_seconds=60,
            timeout_seconds=20,
        )
        transport = drive.RcloneTransport(cfg, self.state)
        transport.pins = lambda: None

        def local(args, out, limit):
            args = [a.replace("test:", str(self.other.root) + "/") for a in args]
            return transport.run(args, out, limit)

        self.cloud.run = local
        self.h.run(2, 1, 1)
        self.assertEqual(self.h.stats["added_to_manifest"], 2)
        self.assertEqual(self.h.lookup(self.request("1"))[1], 0)


if __name__ == "__main__":
    unittest.main()
