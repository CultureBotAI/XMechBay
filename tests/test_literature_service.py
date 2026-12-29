"""2026-12-26 service qualification with temporary hubs and synthetic records.
The optional real rclone test uses only two private local directories.
"""

import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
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

    def test_checksumless_peer_outside_page_cannot_be_forwarded(self):
        other = self.add(self.other, "3", b"more")
        shutil.copyfile(
            self.other.object_path(other["object_sha256"]),
            self.flat.with_name(other["object_sha256"]),
        )
        for rec in (self.rec, other):
            obj = rec["object_sha256"]
            self.store.install_object(self.other.object_path(obj), obj)
        self.store.install_records([self.rec, other])
        keys = sorted(map(store.record_hash, [self.rec, other]))
        drive.publish_manifest(self.cloud, "peer", keys, None)
        meta = self.cloud.record_metadata(keys)
        self.cloud.record_metadata = lambda _: {
            k: (size, "") for k, (size, _) in meta.items()
        }
        path = self.other.root / "records" / (keys[1] + ".json")
        valid = path.read_bytes()
        path.write_bytes(b"!" * len(valid))
        for priority in (False, True):
            if priority:
                service.client(self.h, {}, ["sync", "--record-sha256", keys[1]])
            with patch.object(drive, "inspect_auth"):
                event, code = self.h.worker(3, 1, 1)
            self.assertEqual(drive.read_manifest_head(self.cloud, "hub")[0], [])
            self.assertEqual((code, event.get("reason")), (1, "metadata_page_limit"))
            with self.assertRaises(ValueError):
                self.h.run(3, 2, 1)
            self.assertEqual(drive.read_manifest_head(self.cloud, "hub")[0], [])
        path.write_bytes(valid)
        self.h.run(3, 2, 1)
        self.assertTrue(set(keys) <= self.h.own)

    def test_publication_budget_includes_readback_and_checkpoint(self):
        self.h.run(2, 1, 2)
        rows = [self.add(self.store, str(i), bytes([i]) * 12000) for i in (8, 9)]
        self.h.cfg["max_run_bytes"] = 32000
        for expected in (3, 4):
            self.cloud.transferred = 0
            self.h.run(2, 1, 2)
            self.assertEqual(len(self.h.own), expected)
            self.assertLessEqual(self.cloud.transferred, 32000)
        self.assertTrue(set(map(store.record_hash, rows)) <= self.h.own)

    def test_settled_hub_rehashes_local_payload(self):
        self.h.run(2, 1, 2)
        self.store.object_path(self.own["object_sha256"]).write_bytes(b"bad")
        with patch.object(drive, "inspect_auth"):
            result, code = self.h.worker(2, 1, 2)
        self.assertEqual((code, result["phase"]), (1, "verify_local"))

    def test_normalized_request_bound(self):
        with self.assertRaises(ValueError):
            self.h.request("10.1234/" + "a" * 2040, "pdf")
        q = self.h.request("10.1234/" + "a" * 2036, "pdf")
        self.h.queue(q)
        self.assertEqual(self.h.pending()[0][2], q)
        prior = dict(q, identifier="doi:10.1234/" + "b" * 2040)
        name = service.sha(drive.encoded(prior)) + ".json"
        self.h.write(self.h.requests / name, prior)
        self.h.run(1, 1, 1)
        self.assertEqual(self.h.pending(), [])

    def test_settled_verification_rotates_within_the_limit(self):
        self.h.run(2, 1, 2)
        last = None
        with patch.object(drive, "inspect_auth"):
            for _ in range(2):
                event, code = self.h.worker(1, 1, 1)
                self.assertEqual(
                    (code, event["status"], event["verified_records"]),
                    (0, "catalog_current", 1),
                )
                cursor = self.h.read(self.h.base / "verified-through.json")["record"]
                self.assertNotEqual(cursor, last)
                last = cursor

    def test_concurrent_last_slot_and_overfull_recovery(self):
        from concurrent.futures import ThreadPoolExecutor

        start = threading.Barrier(2)

        def submit(i):
            start.wait()
            try:
                self.h.queue(self.request(i))
                return True
            except ValueError:
                return False

        with (
            patch.object(service, "MAX_REQUESTS", 1),
            ThreadPoolExecutor(2) as executor,
        ):
            self.assertEqual(sum(executor.map(submit, ["7", "8"])), 1)
        self.h.queue(self.request("9"))
        with patch.object(service, "MAX_REQUESTS", 1):
            self.h.run(1, 1, 2)
            self.h.run(1, 1, 2)
            self.assertEqual(self.h.pending(), [])

    def test_index_swap_retries_and_revalidates(self):
        self.h.run(0, 1, 1)
        old_read = drive.read_file

        def swap(path, *args, **kwargs):
            if path == self.h.index:
                swap.count += 1
                if swap.count == 1:
                    tmp = path.with_suffix(".new")
                    tmp.write_bytes(swap.data)
                    tmp.replace(path)
                    raise drive.TransferError("File changed or exceeded its bound")
            return old_read(path, *args, **kwargs)

        swap.count, swap.data = 0, self.h.index.read_bytes()
        with patch.object(drive, "read_file", swap):
            self.assertEqual(self.h.lookup(self.request("2"))[1], 0)
            self.assertEqual(swap.count, 2)
            swap.count, swap.data = 0, b'{"bad":true}'
            with self.assertRaises((ValueError, KeyError)):
                self.h.lookup(self.request("2"))

    def test_waiter_sees_records_published_by_previous_lock_owner(self):
        # Finish a real one-item exchange at the lock handoff, without sleeps.
        previous = service.Hub(drive, store, self.store, self.h.cfg, self.state)
        previous.transport = lambda: self.cloud
        lock = drive.operation_lock

        def handoff(state, wait_seconds=0):
            if state == self.state:
                with patch.object(drive, "operation_lock", lock):
                    previous.run(1, 1, 1)
                self.assertEqual(previous.stats["imported"], 1)
                self.assertIn(store.record_hash(self.rec), previous.own)
            return lock(state, wait_seconds)

        with (
            patch.object(drive, "operation_lock", handoff),
            patch.object(self.h, "download", wraps=self.h.download) as download,
        ):
            self.h.run(1, 1, 1)
        self.assertEqual(self.h.stats["starting_incoming_records"], 0)
        self.assertEqual(self.h.stats["imported"], 0)
        self.assertEqual(self.h.stats["added_to_manifest"], 1)
        self.assertIn(store.record_hash(self.own), self.h.own)
        for call in download.call_args_list:
            self.assertNotIn(self.rec["object_sha256"], call.args[1])

    def test_lock_event(self):
        latest = self.h.base / "latest.json"
        old = {"reason": "network_unavailable"}
        self.h.write(latest, old)
        with patch.object(drive, "inspect_auth"), drive.operation_lock(self.state):
            result, code = self.h.worker(1, 1, 1)
        self.assertEqual((code, result["reason"]), (1, "lock_busy"))
        self.assertEqual(self.h.report()["last_hour"]["failures"], 1)
        self.assertEqual(self.h.read(latest), old)

    def test_only_lock_owner_updates_latest(self):
        latest = self.h.base / "latest.json"
        write = self.h.write

        def observe(path, data):
            if path == latest:
                other = service.Hub(drive, store, self.store, self.h.cfg, self.state)
                event, code = other.worker(1, 1, 1)
                self.assertEqual((code, event["reason"]), (1, "lock_busy"))
            write(path, data)

        with (
            patch.object(drive, "inspect_auth"),
            patch.object(self.h, "write", observe),
        ):
            event, code = self.h.worker(1, 1, 1)
        self.assertEqual(code, 0)
        self.assertEqual(self.h.read(latest), event)
        self.assertEqual(len(list(self.h.events.glob("*.json"))), 2)
        with patch.object(drive, "inspect_auth", side_effect=OSError()):
            other = service.Hub(drive, store, self.store, self.h.cfg, self.state)
            self.assertEqual(other.worker(1, 1, 1)[1], 1)
        self.assertEqual(self.h.read(latest), event)

    def test_oversized_priority_and_local_link_do_not_block_safe_work(self):
        large = self.add(self.store, "4", b"larger than limit")
        self.h.cfg["max_object_bytes"] = 10
        key = store.record_hash(large)
        self.assertEqual(
            service.client(self.h, {}, ["sync", "--record-sha256", key])[0]["status"],
            "object_too_large",
        )
        stale = self.h.base / "priority" / (key + ".json")
        self.h.write(stale, {"record": key})
        payload = self.store.object_path(self.own["object_sha256"])
        alias = self.base / "linked"
        os.link(payload, alias)
        self.h.queue(self.request("1"))
        self.h.run(1, 1, 1)
        self.assertEqual(self.h.own, {store.record_hash(self.rec)})
        self.assertFalse(stale.exists())
        self.assertEqual(self.h.stats["blocked_local_records"], 1)
        self.assertEqual(self.h.stats["remaining_publication_records"], 2)
        self.assertEqual(payload.stat().st_nlink, 2)
        self.assertEqual(self.h.pending(), [])
        other = self.add(self.store, "5", b"ok")
        self.h.run(1, 1, 1)
        self.assertIn(store.record_hash(other), self.h.own)
        self.assertNotIn(store.record_hash(self.own), self.h.own)
        self.assertNotIn(key, self.h.own)

    def test_unaffordable_priority_keeps_marker_and_yields_slot(self):
        large = self.add(self.store, "4", b"x" * 16000)
        key = store.record_hash(large)
        self.h.cfg["max_run_bytes"] = 24000
        self.assertEqual(
            service.client(self.h, {}, ["sync", "--record-sha256", key])[1], 2
        )
        self.h.queue(self.request("1"))
        self.h.run(1, 1, 1)
        self.assertEqual(self.h.own, {store.record_hash(self.rec)})
        self.assertEqual(self.h.pending(), [])
        self.assertEqual(self.h.stats["deferred_for_bytes"], 1)
        self.assertTrue((self.h.base / "priority" / (key + ".json")).exists())

    def test_priority_serialization_and_capacity(self):
        from concurrent.futures import ThreadPoolExecutor

        key = store.record_hash(self.own)
        another = store.record_hash(self.add(self.store, "5", b"more"))

        def admit(k):
            return service.client(self.h, {}, ["sync", "--record-sha256", k])[0][
                "status"
            ]

        with patch.object(service, "MAX_REQUESTS", 1), ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(admit, [key, key])), ["pending", "pending"])
            self.assertEqual(admit(another), "priority_full")
        marker = self.h.base / "priority" / (key + ".json")
        unlink = Path.unlink

        def guarded(path, *args, **kwargs):
            if path == marker:
                with (
                    self.assertRaises(drive.TransferError),
                    drive.operation_lock(self.h.base),
                ):
                    pass
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", guarded):
            self.h.run(1, 1, 1)
        self.assertFalse(marker.exists())
        self.assertEqual(admit(key), "ok")

    def test_linked_local_payload_shared_with_queued_peer(self):
        local = dict(self.rec, rights="unknown")
        self.store.install_records([local])
        payload = self.store.install_object(self.flat, local["object_sha256"])
        alias = self.base / "linked-peer"
        os.link(payload, alias)
        self.h.queue(self.request("1"))
        for bound in (3, 10):
            with self.subTest(max_object_bytes=bound):
                safe = self.own if bound == 3 else self.add(self.store, "4", b"ok")
                self.h.cfg["max_object_bytes"] = bound
                before = len(self.store.records())
                with patch.object(
                    self.store, "install_object", wraps=self.store.install_object
                ) as install:
                    self.h.run(1, 1, 1)
                    install.assert_not_called()
                self.assertEqual(len(self.store.records()), before)
                self.assertIn(store.record_hash(safe), self.h.own)
                self.assertNotIn(store.record_hash(self.rec), self.h.own)
                self.assertNotIn(store.record_hash(local), self.h.own)
                self.assertEqual(len(self.h.pending()), 1)
                self.assertEqual(payload.stat().st_nlink, 2)
                self.assertEqual(alias.read_bytes(), b"peer")
        self.assertEqual(len(self.h.own), 2)
        alias.unlink()
        self.h.run(2, 1, 1)
        self.assertEqual(self.h.pending(), [])
        self.assertIn(store.record_hash(self.rec), self.h.own)
        self.assertIn(store.record_hash(local), self.h.own)

    def test_missing_local_only_payload_restored_by_advertised_match(self):
        from copy import deepcopy

        local = deepcopy(self.rec)
        local["rights"] = "unknown"
        self.assertNotEqual(store.record_hash(local), store.record_hash(self.rec))
        self.store.install_records([local])
        self.h.queue(self.request("1"))
        self.h.run(1, 1, 1)
        self.assertIn(store.record_hash(self.rec), self.h.own)
        self.assertEqual(self.h.pending(), [])
        self.assertEqual(
            self.store.object_path(local["object_sha256"]).read_bytes(), b"peer"
        )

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
        intended = self.h.stats["intended_manifest_sha256"]
        self.h.run(2, 1, 2)
        self.assertEqual(self.h.stats["recovered"], 2)
        self.assertEqual(self.h.stats["starting_manifest_sha256"], intended)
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
