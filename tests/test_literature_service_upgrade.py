"""Service upgrade and recovery, #231, 2026-12-28.

Temporary hub and pinned releases, synthetic publications and a launchd double.
Only local files and owned subprocesses are used. No provider access.
"""

import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/adhoc"))
import upgrade_literature_service as up
import observe_literature_service as observer
from tests.test_literature_service import Local, service, store

roll = up.roll
write = up.installer.write_new
sha = up.sha


class UpgradeTest(unittest.TestCase):
    def replace(self, obj, name, value):
        item = patch.object(obj, name, value)
        item.start()
        self.addCleanup(item.stop)

    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = self.home = Path(temp.name).resolve()
        base = home / "service"
        base.mkdir()
        for key, value in {
            "BASE": base,
            "CLI": home / "client",
            "PLIST": home / "job.plist",
            "LEGACY": base / "original-launcher",
            "PY": [sys.executable, "-E", "-s", "-B"],
            "ATTEMPT": None,
            "ROOT": None,
            "WORKER": None,
        }.items():
            self.replace(roll, key, value)
        self.replace(up.installer, "PYTHON", sys.executable)
        self.replace(up.installer, "launchctl", self.launchctl)
        self.busy = False
        self.changes = []
        self.trials = {}
        self.legacy = b"#!/bin/sh\nprintf 'delegate %s\\n' \"$1\"\n"
        write(roll.LEGACY, self.legacy, 0o500)
        self.store = store.Store(home / "hub")
        self.store.init()
        self.peer = store.Store(home / "peer")
        self.peer.init()
        self.cloud = Local(self.peer.root)
        self.cloud.calls = {}
        self.state = self.store.root / ".drive-transfer"
        self.state.mkdir()
        previous = roll.CODE + b"\n# earlier release\n"
        root = self.previous = base / sha(previous)
        root.mkdir()
        write(root / roll.SOURCE.name, previous, 0o444)
        bundle = {name: roll.raw(roll.SCRIPTS / name) for name in up.installer.SOURCES}
        digests = {name: sha(content) for name, content in bundle.items()}
        release = base / "releases" / sha(json.dumps(digests, sort_keys=True).encode())
        release.mkdir(parents=True)
        for name, source in bundle.items():
            write(release / name, source, 0o444)
        release.chmod(0o500)
        self.addCleanup(release.chmod, 0o700)
        auth = home / "auth"
        auth.mkdir()
        write(
            auth / "config",
            b"[test]\ntype = drive\nroot_folder_id = synthetic-folder\ntoken = example\n",
        )
        cfg = dict(
            schema_version=1,
            role="hub",
            node="hub",
            hub=None,
            peers=["peer"],
            root=str(self.store.root),
            release=str(release),
            remote="test",
            folder_id="synthetic-folder",
            rclone_binary=str(roll.LEGACY),
            rclone_sha256=sha(self.legacy),
            rclone_config=str(auth / "config"),
            min_free_bytes=0,
        )
        config = up.installer.encoded(cfg)
        write(root / "drive.json", config)
        binding = up.installer.encoded(
            dict(
                config=str(root / "drive.json"),
                config_sha256=sha(config),
                bundle=digests,
                legacy=str(roll.LEGACY),
                legacy_sha256=sha(self.legacy),
            )
        )
        write(root / (sha(binding) + ".json"), binding, 0o400)
        self.original = self.loaded = up.scheduled(root, sha(binding))
        write(roll.PLIST, plistlib.dumps(self.original))
        write(roll.CLI, roll.launcher(up.program(root, sha(binding))), 0o700)
        self.before = up.read_pair()
        self.pins = home / "private.json"
        roll.save(
            self.pins,
            dict(
                worker=root.name,
                target=sha(roll.CODE),
                binding=sha(binding),
                cli=sha(self.before[0]),
                plist=sha(self.before[1]),
                config=sha(config),
                legacy=sha(self.legacy),
                driver=digests["literature_drive_transfer.py"],
                store=digests["literature_store.py"],
            ),
        )
        (self.state / "service-v1").mkdir()
        self.u = up.Upgrade(self.pins, "fresh")
        self.hub().directories(True)

    def hub(self):
        hub = service.Hub(
            self.u.driver, store, self.store, self.u.validated, self.state
        )
        hub.transport = lambda: self.cloud
        return hub

    def launchctl(self, action, target, path=None, required=True):
        name = target.split("/")[-1]
        live = name == roll.LABEL
        if action == "print":
            job = self.loaded if live else self.trials.get(name)
            if job is None:
                return SimpleNamespace(
                    returncode=113, stdout="", stderr="Could not find service " + name
                )
            lines = [
                "arguments = {",
                *job["ProgramArguments"],
                "}",
                "path = " + str(roll.PLIST),
                "program = " + sys.executable,
                "stdout path = " + job["StandardOutPath"],
                "stderr path = " + job["StandardErrorPath"],
                "run interval = 120 seconds",
                "properties = runatload | inferred program",
                "state = running" if self.busy else "state = not running",
                "active count = 1" if self.busy else "active count = 0",
                "last exit code = 0",
                "runs = 1",
            ]
            return SimpleNamespace(returncode=0, stdout="\n".join(lines), stderr="")
        if action == "bootout":
            if live:
                self.changes.append("unload")
                self.loaded = None
            else:
                del self.trials[name]
            return
        self.assertEqual(action, "bootstrap")
        job = plistlib.loads(Path(path).read_bytes())
        if job["Label"] == roll.LABEL:
            self.assertIsNone(self.loaded)
            self.changes.append("load")
            self.loaded = job
            return
        self.trials[job["Label"]] = job
        args = job["ProgramArguments"]
        event, rc = self.hub().worker(int(args[8]), int(args[10]), int(args[12]))
        self.assertEqual(rc, 0, event)
        write(Path(job["StandardOutPath"]), json.dumps(event).encode())

    def record(self, target, name):
        path = self.home / "blob"
        path.write_bytes(name.encode())
        rec = target.import_file(
            path, "doi:10.1234/" + name, "pdf", "application/pdf", "", "open-access"
        )
        obj = rec["object_sha256"]
        shutil.copyfile(
            target.object_path(obj), self.peer.root / "objects/sha256" / obj
        )
        key = store.record_hash(rec)
        if target != self.peer:
            shutil.copyfile(
                target.root / "records" / (key + ".json"),
                self.peer.root / "records" / (key + ".json"),
            )
        return key

    def lookup(self, record, cli=None):
        hub = self.hub()
        result, rc = hub.lookup(
            hub.request(
                record["identifiers"][0], record["kind"], record["object_sha256"]
            )
        )
        return rc, result

    def queue_peer(self):
        u = self.u
        self.assertFalse(u.plan()["network"])
        self.assertFalse(u.attempt.exists())
        u.stage()
        self.assertEqual(up.read_pair(), self.before)
        own = self.record(self.store, "initial")
        peer = self.record(self.peer, "incoming")
        u.driver.publish_manifest(self.cloud, "hub", [own], None)
        u.driver.publish_manifest(self.cloud, "peer", [peer], None)
        self.hub().run(0, 1, 64)
        self.replace(roll, "sandbox_get", self.lookup)
        self.replace(u.driver, "RcloneTransport", lambda cfg, state: self.cloud)
        u.qualify("cached", None)
        u.qualify("queue", None)
        return u

    def test_competing_schedule_consumed_request_before_trial(self):
        u = self.queue_peer()
        self.hub().run(1, 1, 64)
        self.assertEqual(self.hub().pending(), [])
        with self.assertRaisesRegex(RuntimeError, "already handled"):
            u.qualify("trial", "one")
        self.assertFalse((u.root / "one").exists())

    def test_trial_requires_remote_payload_and_bound_request(self):
        u = self.queue_peer()
        with redirect_stdout(io.StringIO()):
            u.qualify("trial", "one")
        target = roll.read(u.root / "target.json")
        payload = self.store.records()[target["record"]]["object_sha256"]
        remote = self.peer.root / "objects/sha256" / payload
        original = remote.read_bytes()
        remote.write_bytes(b"!" * len(original))
        with self.assertRaises(u.driver.TransferError):
            u.qualify("verify", "one")
        remote.write_bytes(original)
        target["request"] = sha(b"another request")
        queue = roll.read(u.root / "queue.json")
        queue["target"] = target
        for name, data in (("queue", queue), ("target", target)):
            (u.root / (name + ".json")).write_bytes(up.installer.encoded(data))
        with self.assertRaisesRegex(RuntimeError, "request differs"):
            u.qualify("verify", "one")
        self.assertFalse((u.root / "one/verified.json").exists())

    def test_competing_schedule_cannot_qualify_the_wrong_peer(self):
        u = self.queue_peer()
        trial = roll.trial

        def compete(*args, **kwargs):
            self.hub().run(1, 1, 64)
            other = self.record(self.peer, "second")
            u.driver.publish_manifest(self.cloud, "peer", self.peer.records(), None)
            self.assertNotIn(other, self.store.records())
            return trial(*args, **kwargs)

        with patch.object(roll, "trial", compete), redirect_stdout(io.StringIO()):
            u.qualify("trial", "one")
        self.assertEqual(u.event("one")["imported"], 1)
        with self.assertRaisesRegex(RuntimeError, "queued record"):
            u.qualify("verify", "one")
        self.assertFalse((u.root / "one/verified.json").exists())
        with self.assertRaises(FileNotFoundError):
            u.qualify("trial", "ten")
        self.assertFalse((u.root / "ten").exists())

    def test_qualified_upgrade_and_rollback(self):
        u = self.queue_peer()
        with self.assertRaises(FileNotFoundError):
            u.qualify("trial", "ten")
        with redirect_stdout(io.StringIO()):
            u.qualify("trial", "one")
        self.assertEqual(u.qualify("verify", "one")["remote_payloads"], 1)
        self.assertEqual(self.hub().pending(), [])
        u.qualify("resolved", None)
        for i in range(10):
            self.record(self.store, "more" + str(i))
        with redirect_stdout(io.StringIO()):
            u.qualify("trial", "ten")
        proof = u.qualify("verify", "ten")
        self.assertEqual(proof["canonical_records"], 11)
        self.assertEqual(proof["remote_payloads"], 11)
        self.assertEqual(proof["current_head_count"], 12)
        self.assertTrue(u.activate(preflight=True)["idle"])
        self.assertFalse(u.journal.exists())
        self.assertEqual(self.changes, [])
        self.assertEqual(u.activate()["release"], u.root.name)
        self.assertEqual(up.read_pair(), u.new)
        self.assertEqual(self.loaded, u.job)
        self.assertEqual(up.read_pair(u.suffix), self.before)
        snapshot = observer.observe(
            1, False, up.Upgrade(self.pins, "fresh", recovery=True)
        )
        self.assertEqual(snapshot["worker_receipts"], 0)
        self.assertFalse(snapshot["open_intent"])
        check = subprocess.check_output
        self.assertEqual(
            json.loads(check([roll.CLI, "service-status"]))["queue_depth"], 0
        )
        self.assertEqual(check([roll.CLI, "sync"]), b"delegate sync\n")
        self.assertEqual(check([roll.CLI, "ingest"]), b"delegate ingest\n")
        self.assertEqual(self.recover()["release"], self.previous.name)
        self.assertEqual(self.changes, ["unload", "load", "unload", "load"])
        self.assertEqual(self.store.records().keys(), self.peer.records().keys())
        self.assert_before()
        self.assertEqual(len(self.store.records()), 12)

    def recover(self):
        u = up.Upgrade(self.pins, "fresh", recovery=True)
        return u.rollback()

    def assert_before(self):
        self.assertEqual(up.read_pair(), self.before)
        self.assertEqual(self.loaded, self.original)
        self.assertEqual(roll.LEGACY.read_bytes(), self.legacy)

    def qualified_files(self):
        # Keep actual pin, backup, lock and scheduler checks for fault injection.
        # The end-to-end case above generates the publication proofs from bytes.
        u = self.u
        u.stage()
        target = {"request": sha(b"example request"), "record": sha(b"example record")}
        roll.save(u.root / "target.json", target)
        for name, data in (
            ("cached", {"payload_verified": True}),
            ("queue", {"deduplicated": True, "target": target}),
            (
                "resolved",
                {
                    "payload_verified": True,
                    "published": True,
                    "network": False,
                    "target": target,
                },
            ),
        ):
            roll.save(u.root / (name + ".json"), data)
        events = {}
        for tag, count in up.COUNTS.items():
            folder = u.root / tag
            folder.mkdir()
            write(folder / "job.plist", plistlib.dumps(u.trial_job(tag)))
            event = dict(
                limit=count,
                added_to_manifest=count,
                status="partial",
                blocked_local_records=0,
                imported=1,
            )
            events[tag] = event
            roll.save(folder / "event.json", event)
            roll.save(folder / "stdout.log", event)
            proof = dict(
                status="verified",
                target=target,
                canonical_records=sum(e["limit"] for e in events.values()),
                runs={
                    k: dict(unique_added=e["limit"], retained_in_latest=e["limit"])
                    for k, e in events.items()
                },
                remote_payloads=1,
                verified_local_payloads=1,
            )
            roll.save(folder / "verified.json", dict(events=events, verification=proof))
        return u

    def test_busy_transfer_job_or_intent_never_switches(self):
        u = self.qualified_files()
        with u.lock(), self.assertRaises(u.driver.TransferError):
            u.activate()
        self.busy = True
        with self.assertRaisesRegex(RuntimeError, "Busy"):
            u.activate()
        self.busy = False
        roll.save(self.state / "service-v1/publishing.json", {"before": ["example"]})
        with self.assertRaisesRegex(RuntimeError, "intent"):
            u.activate()
        self.assertEqual(self.changes, [])
        self.assertFalse(u.journal.exists())
        self.assert_before()

    def test_unverified_or_mismatched_evidence_never_switches(self):
        u = self.u
        u.stage()
        with self.assertRaises(FileNotFoundError):
            u.activate()
        with self.assertRaisesRegex(RuntimeError, "fresh"):
            u.stage()
        self.assertEqual(self.changes, [])
        self.assert_before()

    def test_cross_attempt_proof_or_changed_trial_args_rejected(self):
        u = self.qualified_files()
        path = u.root / "ten/job.plist"
        changed = u.trial_job("ten")
        changed["ProgramArguments"][8] = "1"
        path.write_bytes(plistlib.dumps(changed))
        with self.assertRaisesRegex(RuntimeError, "settings"):
            u.activate()
        self.assertFalse(u.journal.exists())
        self.assert_before()

    def test_drift_in_every_pin_is_refused(self):
        u = self.qualified_files()
        for path in (
            self.previous / roll.SOURCE.name,
            self.previous / "drive.json",
            self.previous / (u.pins["binding"] + ".json"),
            roll.LEGACY,
            Path(u.cfg["release"]) / "literature_drive_transfer.py",
            Path(u.cfg["release"]) / "literature_store.py",
            Path(u.argv[4]),
            Path(u.argv[5]),
            u.root / "drive.json",
            u.root / "literature",
        ):
            with self.subTest(name=path.name):
                before, mode = path.read_bytes(), path.stat().st_mode & 0o777
                path.chmod(0o600)
                path.write_bytes(before + b" ")
                path.chmod(mode)
                with self.assertRaisesRegex(RuntimeError, "pin changed"):
                    u.activate()
                path.chmod(0o600)
                path.write_bytes(before)
                path.chmod(mode)
        self.assertEqual(self.changes, [])
        self.assert_before()

    def test_failed_bootstrap_restores_previous_service(self):
        u = self.qualified_files()

        def fail(action, *args, **kwargs):
            if action == "bootstrap" and up.read_pair() == u.new:
                raise RuntimeError("bootstrap failure")
            return self.launchctl(action, *args, **kwargs)

        with (
            patch.object(up.installer, "launchctl", fail),
            self.assertRaisesRegex(RuntimeError, "bootstrap failure"),
        ):
            u.activate()
        self.assert_before()
        self.assertTrue(u.journal.exists())
        self.assertEqual(self.changes, ["unload", "load"])

    def test_run_at_load_can_transfer_and_receipt_failure_restores_idle_job(self):
        u = self.qualified_files()
        save = up.save
        started = []

        def launch(action, *args, **kwargs):
            if action == "bootout":
                self.assertFalse(self.busy)
                with self.assertRaises(u.driver.TransferError), u.lock():
                    self.fail("unload without transfer lock")
            result = self.launchctl(action, *args, **kwargs)
            if action == "bootstrap":
                # RunAtLoad must be able to start even with a zero lock wait.
                with u.lock():
                    started.append(self.loaded)
                self.busy = self.loaded == u.job
            return result

        def finish_worker(_):
            self.assertTrue(self.busy)
            with u.lock():
                self.busy = False

        def fail(path, data):
            if path.name == "activation.json":
                self.assertTrue(self.busy)
                with self.assertRaises(u.driver.TransferError), u.driver.operation_lock(roll.BASE):
                    self.fail("missing upgrade lock")
                raise OSError("simulated interruption")
            save(path, data)

        with (
            patch.object(up.installer, "launchctl", launch),
            patch.object(up.time, "sleep", finish_worker),
            patch.object(up, "save", fail),
            self.assertRaisesRegex(OSError, "simulated interruption"),
        ):
            u.activate()
        self.assert_before()
        self.assertEqual(started, [u.job, self.original])
        self.assertEqual(self.changes, ["unload", "load", "unload", "load"])
        with self.assertRaisesRegex(RuntimeError, "already used"):
            u.activate()

    def test_automatic_recovery_never_unloads_persistently_busy_generation(self):
        u = self.qualified_files()

        def fail(path, data):
            self.assertEqual(path.name, "activation.json")
            self.busy = True
            raise OSError("receipt failure")

        with (
            patch.object(up, "save", fail),
            patch.object(up, "RECOVERY_WAIT", 0),
            self.assertRaisesRegex(RuntimeError, "Inspect job") as caught,
        ):
            u.activate()
        self.assertIn("Busy", str(caught.exception.__cause__))
        self.assertEqual(self.changes, ["unload", "load"])
        self.assertEqual(self.loaded, u.job)
        self.assertEqual(up.read_pair(), u.new)
        self.busy = False
        self.recover()
        self.assert_before()

    def test_switch_serializes_activation_and_manual_rollback(self):
        u = self.qualified_files()
        with u.driver.operation_lock(roll.BASE), self.assertRaises(u.driver.TransferError):
            u.activate()
        self.assert_before()
        self.assertFalse(u.journal.exists())
        u.activate()
        recovery = up.Upgrade(self.pins, "fresh", recovery=True)
        with u.driver.operation_lock(roll.BASE), self.assertRaises(recovery.driver.TransferError):
            recovery.rollback()
        self.assertEqual(self.loaded, u.job)
        self.assertEqual(up.read_pair(), u.new)

    def test_crash_between_replacements_recovers_without_candidate(self):
        u = self.qualified_files()
        with u.lock():
            u.prepare_switch()
            roll.unload(u.old_job)
            roll.replace_exact(roll.PLIST, self.before[1], u.new[1], 0o600)
        u.root.rename(u.attempt / "offline")
        with patch.object(roll, "CODE", b"changed checkout"):
            self.recover()
            self.recover()
        self.assertEqual(self.changes, ["unload", "load"])
        self.assert_before()

    def test_unexpected_or_busy_job_and_backup_drift_block_rollback(self):
        u = self.qualified_files()
        u.activate()
        self.busy = True
        with self.assertRaisesRegex(RuntimeError, "Busy"):
            self.recover()
        self.busy = False
        self.loaded = self.original
        with self.assertRaisesRegex(RuntimeError, "identity"):
            self.recover()
        self.loaded = u.job
        backup = up.pair(u.suffix)[0]
        backup.write_bytes(b"changed")
        with self.assertRaisesRegex(RuntimeError, "predecessor"):
            self.recover()
        self.assertEqual(self.changes, ["unload", "load"])
        self.assertEqual(up.read_pair(), u.new)

    def test_intervening_operator_edit_is_never_overwritten(self):
        u = self.qualified_files()
        unload = roll.unload

        def edit(job):
            unload(job)
            roll.CLI.write_bytes(b"external change")

        with (
            patch.object(roll, "unload", edit),
            self.assertRaisesRegex(RuntimeError, "Inspect job"),
        ):
            u.activate()
        self.assertEqual(roll.CLI.read_bytes(), b"external change")
        self.assertEqual(roll.PLIST.read_bytes(), self.before[1])
        self.assertIsNone(self.loaded)

    def test_rollback_preserves_queue_intent_and_prior_release(self):
        u = self.qualified_files()
        pending = self.state / "service-v1/requests/example.json"
        roll.save(pending, {"example": 1})
        u.activate()
        intent = self.state / "service-v1/publishing.json"
        roll.save(intent, {"in_progress": True})
        with self.assertRaisesRegex(RuntimeError, "intent"):
            self.recover()
        self.assertEqual(roll.read(intent), {"in_progress": True})
        self.assertEqual(roll.read(pending), {"example": 1})
        self.assertEqual(up.read_pair(), u.new)
        self.assertEqual(up.read_pair(u.suffix), self.before)
