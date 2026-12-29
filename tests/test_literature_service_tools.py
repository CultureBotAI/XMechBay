"""2026-12-27. Synthetic PR 205 qualification and reporting regressions.
Use disposable files and a simulated job only. No provider or scheduler calls.
"""

import contextlib
import json
import os
from pathlib import Path
import plistlib
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "adhoc"))
import measure_drive_fanout as fanout
import observe_literature_service as observe
import rollout_literature_service as roll


class ServiceTools(unittest.TestCase):
    def replace(self, module, name, value):
        mock = patch.object(module, name, value)
        mock.start()
        self.addCleanup(mock.stop)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.umask, os.umask(0o077))
        self.base = Path(tmp.name).resolve()
        for name in (
            "CLI",
            "PLIST",
            "ORIGINAL",
            "LEGACY",
            "BASE",
            "ATTEMPT",
            "ROOT",
            "WORKER",
        ):
            self.replace(roll, name, self.base / name.lower())
        self.replace(roll.installer, "launchctl", self.launch)
        self.replace(roll, "show", self.show)
        self.replace(roll, "inspect", self.inspect)
        self.replace(roll, "unload", self.unload)
        self.replace(
            roll,
            "checked_runtime",
            lambda: (
                SimpleNamespace(
                    operation_lock=lambda *a, **kw: contextlib.nullcontext()
                ),
                {"root": str(self.base)},
            ),
        )
        self.replace(roll, "checked_release", lambda: None)
        self.replace(roll, "validate_proofs", lambda: None)
        self.replace(roll, "launcher", lambda: b"new launcher")
        self.replace(roll, "live_job", lambda: self.job("new"))
        self.old = self.job("old")
        hashes = {name: roll.sha(name.encode()) for name in roll.installer.SOURCES}
        release = self.base / roll.sha(json.dumps(hashes, sort_keys=True).encode())
        release.mkdir()
        for name in hashes:
            (release / name).write_bytes(name.encode())
        self.driver = release / roll.installer.SOURCES[1]
        self.config = self.base / "prior.json"
        roll.save(self.config, {"release": str(release)})
        self.old["ProgramArguments"] = [
            "python3",
            "-E",
            "-s",
            "-B",
            str(self.driver),
            "--config",
            str(self.config),
        ]
        roll.ORIGINAL.write_bytes(plistlib.dumps(self.old))
        roll.PLIST.write_bytes(roll.ORIGINAL.read_bytes())
        roll.LEGACY.write_bytes(b"original")
        roll.CLI.write_bytes(b"original")
        pins = dict(
            plist=roll.sha(roll.PLIST.read_bytes()),
            cli=roll.sha(roll.CLI.read_bytes()),
            config=roll.sha(self.config.read_bytes()),
        )
        self.replace(roll, "baseline", lambda: pins)
        self.running = self.old
        self.mode = "ok"
        self.clock = []
        self.attempt("first")

    def attempt(self, name):
        roll.select_attempt(name)
        roll.ROOT.mkdir(mode=0o700, parents=True)
        roll.save(roll.ROOT / "drive.json", {"root": str(self.base)})

    def job(self, arg):
        return dict(
            Label=roll.LABEL,
            ProgramArguments=[arg],
            StandardOutPath=str(roll.ROOT / "live/stdout.log"),
            StandardErrorPath=str(roll.ROOT / "live/stderr.log"),
        )

    def launch(self, action, domain, path):
        self.assertEqual(action, "bootstrap")
        self.clock.append(roll.time.time())
        self.running = plistlib.loads(Path(path).read_bytes())
        if self.running != self.old:
            if self.mode == "absent":
                self.running = None
                raise RuntimeError("failed launch")
            if self.mode == "unexpected":
                self.running = self.job("other")

    def show(self, label):
        return SimpleNamespace(
            returncode=int(self.running is None),
            stderr="Could not find service " + label,
            stdout="",
        )

    def inspect(self, job, idle=False):
        if self.running != job or (idle and self.mode == "busy" and job != self.old):
            raise RuntimeError("Not safe to unload")
        return (
            [] if self.mode in {"interval", "busy"} else ["run interval = 120 seconds"]
        )

    def unload(self, job):
        self.inspect(job, True)
        self.running = None

    def assert_original(self):
        self.assertEqual(self.running, self.old)
        self.assertEqual(roll.CLI.read_bytes(), b"original")
        self.assertEqual(roll.PLIST.read_bytes(), roll.ORIGINAL.read_bytes())

    def test_restore_known_idle_or_absent_after_switch_error(self):
        for self.mode in ("interval", "absent"):
            self.attempt(self.mode)
            with self.assertRaisesRegex(
                RuntimeError, "Interval mismatch|failed launch"
            ):
                roll.switch("activate")
            self.assert_original()

    def test_receipt_failure_restores_old_job(self):
        save = roll.save

        def fail(path, data):
            if path.name == "activation.json":
                raise OSError("receipt")
            save(path, data)

        with (
            patch.object(roll, "save", fail),
            self.assertRaisesRegex(OSError, "receipt"),
        ):
            roll.switch("activate")
        self.assert_original()

    def test_refuse_unexpected_or_busy_replacement(self):
        for self.mode in ("unexpected", "busy"):
            self.attempt(self.mode)
            with self.assertRaisesRegex(RuntimeError, "Activation unconfirmed"):
                roll.switch("activate")
            self.assertEqual(
                self.running, self.job("other" if self.mode == "unexpected" else "new")
            )
            self.mode = "ok"
            self.running = self.job("new")
            roll.switch("rollback")
            self.assert_original()

    def test_intervening_changes_survive_unload(self):
        roll.switch("activate")

        def edit(job):
            self.unload(job)
            roll.CLI.write_bytes(b"external change")

        with (
            patch.object(roll, "unload", edit),
            self.assertRaisesRegex(RuntimeError, "Concurrent change"),
        ):
            roll.switch("rollback")
        self.assertEqual(roll.CLI.read_bytes(), b"external change")

    def test_original_pin_drift_refuses_rollback_before_unload(self):
        roll.switch("activate")
        for path in (self.config, self.driver):
            original = path.read_bytes()
            path.write_bytes(original + b" ")
            with (
                patch.object(roll, "unload") as unload,
                self.assertRaisesRegex(RuntimeError, "Config changed|Release changed"),
            ):
                roll.switch("rollback")
            unload.assert_not_called()
            self.assertEqual(self.running, self.job("new"))
            self.assertEqual(roll.CLI.read_bytes(), b"new launcher")
            path.write_bytes(original)

    def test_original_pin_drift_before_bootstrap(self):
        roll.switch("activate")

        def change_config(job):
            self.unload(job)
            self.config.write_bytes(b"{}")

        with (
            patch.object(roll, "unload", change_config),
            self.assertRaisesRegex(RuntimeError, "Config changed"),
        ):
            roll.switch("rollback")
        self.assertIsNone(self.running)
        self.assertEqual(len(self.clock), 1)

    def test_rollback_without_checkout_or_staged_worker_and_reactivation(self):
        (roll.ROOT / "one").mkdir()
        first = roll.ROOT
        self.attempt("retry")
        self.assertFalse((roll.ROOT / "one").exists())
        activation = roll.switch("activate")
        self.assertLessEqual(activation["time"], self.clock[0])
        receipt = roll.ROOT / "activation.json"
        roll.WORKER.write_bytes(b"damaged")
        with (
            patch.object(roll, "CODE", b"later checkout"),
            patch.object(roll, "live_job", side_effect=AssertionError),
        ):
            roll.select_attempt("retry")
            roll.switch("rollback")
        self.assert_original()
        self.attempt("again")
        roll.switch("activate")
        self.assertEqual(roll.read(receipt), activation)
        self.assertTrue((first / "one").is_dir())
        with self.assertRaises(RuntimeError):
            roll.select_attempt("../invalid")

    def test_observe_failure_only_window_and_exclude_later_receipt(self):
        start = roll.switch("activate")["time"]
        runs = self.base / ".drive-transfer/service-v1/runs"
        runs.mkdir(parents=True)
        failure = dict(
            start=start + 1,
            pid=12,
            finished_at=observe.iso(start + 2),
            status="failed",
            added_to_manifest=0,
            imported=0,
            requested=0,
            queue_depth=1,
            timings={},
            phase="heads",
        )
        roll.save(runs / "one.json", failure)
        roll.save(
            runs / "two.json",
            dict(
                failure,
                pid=13,
                start=start + 3601,
                finished_at=observe.iso(start + 3610),
            ),
        )
        (roll.ROOT / "live/stderr.log").write_text(json.dumps(failure) + "\n")
        with patch.object(observe.time, "time", return_value=start + 7200):
            result = observe.observe(1, True)
        self.assertEqual(result["worker_receipts"], 1)
        self.assertEqual(result["totals"]["failed"], 1)
        self.assertIsNone(result["last_snapshot"])
        self.assertEqual(result["audit"]["status"], "no_publication_to_verify")

    def test_index_limit(self):
        p = self.base / "index.json"
        p.write_bytes(b" " * (9 << 20) + b"{}")
        self.assertEqual(roll.read(p), {})
        with p.open("r+b") as f:
            f.truncate((32 << 20) + 1)
        with self.assertRaises(ValueError):
            roll.read(p)

    def test_audit_refuses_regression_even_with_no_net_growth(self):
        start = roll.switch("activate")["time"]
        runs = self.base / ".drive-transfer/service-v1/runs"
        runs.mkdir(parents=True)
        added = dict(
            start=start + 1,
            pid=1,
            finished_at=observe.iso(start + 2),
            status="partial",
            added_to_manifest=1,
            imported=0,
            requested=0,
            queue_depth=0,
            timings={},
            starting_manifest_sha256="a" * 64,
            manifest_sha256="b" * 64,
            starting_published_records=1,
            published_records=2,
        )
        lost = dict(
            added,
            start=start + 3,
            pid=2,
            finished_at=observe.iso(start + 4),
            manifest_sha256="a" * 64,
            published_records=1,
            added_to_manifest=0,
        )
        for row in (added, lost):
            roll.save(runs / (str(row["pid"]) + ".json"), row)
        (roll.ROOT / "live/stdout.log").write_text(
            json.dumps(added) + "\n" + json.dumps(lost) + "\n"
        )
        with (
            patch.object(observe.time, "time", return_value=start + 3600),
            self.assertRaisesRegex(RuntimeError, "discrepancy"),
        ):
            observe.observe(1, True)

    def test_lookup_nodes(self):
        self.assertEqual(
            fanout.lookup_nodes(
                dict(role="cache", node="leaf", peers=[], hub="central")
            ),
            ["central"],
        )
        self.assertEqual(
            fanout.lookup_nodes(dict(role="hub", node="central", peers=["leaf"])),
            ["central", "leaf"],
        )

    def test_audit_permits_only_bound_recovery(self):
        start = roll.switch("activate")["time"]
        runs = self.base / ".drive-transfer/service-v1/runs"
        runs.mkdir(parents=True)
        first = dict(
            start=start + 1,
            pid=1,
            finished_at=observe.iso(start + 2),
            status="failed",
            phase="publish",
            added_to_manifest=0,
            imported=0,
            requested=0,
            queue_depth=0,
            timings={},
            starting_manifest_sha256="a" * 64,
            manifest_sha256="a" * 64,
            intended_manifest_sha256="b" * 64,
            starting_published_records=1,
            published_records=1,
        )
        next_row = dict(
            first,
            start=start + 3,
            pid=2,
            finished_at=observe.iso(start + 4),
            status="ok",
            phase="complete",
            starting_manifest_sha256="b" * 64,
            manifest_sha256="b" * 64,
            starting_published_records=3,
            published_records=3,
            recovered=2,
        )
        roll.save(runs / "one.json", first)
        (roll.ROOT / "live/stderr.log").write_text(json.dumps(first) + "\n")

        def check_row(row):
            (runs / "two.json").write_text(json.dumps(row))
            (roll.ROOT / "live/stdout.log").write_text(json.dumps(row) + "\n")
            return observe.observe(1, True)

        with (
            patch.object(observe.time, "time", return_value=start + 3600),
            patch.object(
                observe, "audit", return_value={"status": "verified"}
            ) as audit,
        ):
            result = check_row(next_row)
            audit.assert_called_once_with(first, next_row)
            self.assertEqual(result["recovered_in_window"], 2)
            for change in (
                dict(recovered=1),
                dict(starting_manifest_sha256="c" * 64, manifest_sha256="c" * 64),
            ):
                with self.assertRaisesRegex(RuntimeError, "discrepancy"):
                    check_row(dict(next_row, **change))
            self.assertEqual(audit.call_count, 1)

    def test_measure_validates_config_and_release_before_loading(self):
        source = {
            n: b"raise AssertionError('unexpected execution')"
            for n in roll.installer.SOURCES
        }
        hashes = {n: roll.sha(b) for n, b in source.items()}
        directory = self.base / roll.sha(json.dumps(hashes, sort_keys=True).encode())
        directory.mkdir()
        for name, data in source.items():
            (directory / name).write_bytes(data)
            (directory / name).chmod(0o444)
        cfg = self.base / "binding.json"
        cfg.write_text(json.dumps({"release": str(directory)}))
        alias = self.base / "symlink.json"
        alias.symlink_to(cfg)
        with patch.object(roll.installer, "runtime_module") as load:
            with self.assertRaises(ValueError):
                fanout.measure(cfg, True)
            directory.chmod(0o500)
            self.addCleanup(directory.chmod, 0o700)
            with self.assertRaises(fanout.trusted_drive.TransferError):
                fanout.measure(alias, True)
            cfg.chmod(0o644)
            with self.assertRaises(fanout.trusted_drive.TransferError):
                fanout.measure(cfg, True)
            cfg.chmod(0o600)
            driver = directory / roll.installer.SOURCES[1]
            driver.chmod(0o644)
            with self.assertRaises(fanout.trusted_drive.TransferError):
                fanout.measure(cfg, True)
            load.assert_not_called()

    def test_measure_fresh_store_uses_normal_operation_lock(self):
        import literature_drive_transfer as drive

        state = self.base / ".drive-transfer"
        cfg = dict(
            role="cache",
            hub="central",
            root=str(self.base),
            release=str(self.base),
            run_timeout_seconds=60,
            lock_wait_seconds=0,
        )
        fake = SimpleNamespace(
            checked_records=lambda *a: {},
            read_manifest_head=lambda *a: ([], None),
            RcloneTransport=lambda *a: SimpleNamespace(transferred=0),
        )
        with patch.object(
            fanout,
            "validated_runtime",
            return_value=(fake, cfg, None, SimpleNamespace(records=lambda: {})),
        ):
            fanout.measure(self.config, True)
            self.assertFalse(state.exists())
            self.assertEqual(fanout.measure(self.config, False)["missing_unique"], 0)
            self.assertTrue((state / "lock").is_file())
            with drive.operation_lock(state), self.assertRaises(drive.TransferError):
                fanout.measure(self.config, False)


class StagedPins(unittest.TestCase):
    def test_drift_is_rejected_before_loading(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(roll.installer, "runtime_module") as load,
        ):
            root = Path(tmp).resolve()
            cfg = root / "drive.json"
            cfg.write_text(json.dumps(dict(release=str(root))))
            worker = root / "worker"
            worker.write_bytes(roll.CODE)
            for name in roll.installer.SOURCES:
                (root / name).write_bytes(b"candidate")
            pins = dict(
                config=str(cfg),
                config_sha256=roll.sha(cfg.read_bytes()),
                bundle={n: roll.sha(b"candidate") for n in roll.installer.SOURCES},
            )
            path = root / "binding"
            data = json.dumps(pins).encode()
            path.write_bytes(data)
            with (
                patch.object(roll, "binding", return_value=(path, data)),
                patch.object(roll, "WORKER", worker),
            ):
                original = cfg.read_bytes()
                cfg.write_bytes(original + b" ")
                with self.assertRaisesRegex(RuntimeError, "Configuration drift"):
                    roll.checked_runtime()
                cfg.write_bytes(original)
                (root / roll.installer.SOURCES[0]).write_bytes(b"changed")
                with self.assertRaisesRegex(RuntimeError, "Runtime drift"):
                    roll.checked_runtime()
                load.assert_not_called()
