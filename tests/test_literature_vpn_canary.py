"""Synthetic bounded VPN canary tests; no provider, auth, or live host access."""
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import signal
import sys
import tempfile
import time
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1] / "scripts" / "literature_vpn_canary.py"
SPEC = importlib.util.spec_from_file_location("vpn_canary", SOURCE)
vpn = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(vpn)


def save(path, raw, mode=0o600):
    path.write_bytes(raw)
    path.chmod(mode)
    return hashlib.sha256(raw).hexdigest()


class FakeWorkflow:
    """Real persisted fake acquisitions and uploads, with synthetic VPN states."""
    def __init__(self, case, states=None, skip_payload=False, pending=False):
        self.case = case
        self.states = list(states or [b">> state: Connected\n"])
        self.calls = []
        self.skip_payload = skip_payload
        self.pending = pending
        self.published = []

    def __call__(self, args, timeout):
        self.calls.append(args)
        assert timeout > 0
        if args[0] == str(self.case.cisco):
            assert args[1:] == ["state"]
            raw = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            return 0, raw
        assert args[0] == str(self.case.launcher)
        if args[1] == "get":
            assert args[2:] == ["--id", self.case.binding["identifier"], "--kind", "artifact",
                               "--sha256", self.case.binding["object_sha256"]]
            path = self.case.target()
            path.parent.mkdir(mode=0o700, exist_ok=True)
            if not self.skip_payload:
                save(path, self.case.payload, 0o444)
            return 0, vpn.encode({"status": "ok", "scope": "single-object", "object_sha256": self.case.digest,
                                  "local_path": str(path), "downloaded_objects": 1, "uploaded_objects": 0,
                                  "transferred_bytes": len(self.case.payload)})
        assert args[1] == "ingest-artifact"
        raw = Path(args[2]).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        path = vpn.object_path(self.case.config, digest)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        save(path, raw, 0o444)
        identifier = args[args.index("--id") + 1]
        record = {"identifier": identifier, "object_sha256": digest, "size_bytes": len(raw)}
        record_raw = vpn.encode(record)
        record_sha = hashlib.sha256(record_raw).hexdigest()
        save(self.case.root / "records" / (record_sha + ".json"), record_raw, 0o444)
        result = {"status": "pending" if self.pending else "shared", "object_sha256": digest,
                  "record_sha256": record_sha, "size_bytes": len(raw), "local_path": str(path)}
        if not self.pending:
            save(self.case.cloud / (record_sha + ".json"), raw)
            self.published.append(json.loads(raw))
        return (2 if self.pending else 0), vpn.encode(result)


class VpnCanaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.base.chmod(0o700)
        self.root = self.base / "library"
        self.cloud = self.base / "fake-cloud"
        self.release = self.base / "release"
        for path in (self.root, self.cloud, self.release):
            path.mkdir(mode=0o700)
        (self.root / "objects").mkdir(mode=0o700)
        (self.root / "objects" / "sha256").mkdir(mode=0o700)
        (self.root / "records").mkdir(mode=0o700)
        self.cisco = self.base / "vpn-state"
        self.launcher = self.base / "literature"
        self.workflow = self.release / "literature_workflow.py"
        self.workflow_config = self.base / "workflow.json"
        drive = self.base / "drive.json"
        self.payload = b"Independent synthetic VPN payload.\n"
        self.digest = hashlib.sha256(self.payload).hexdigest()
        drive_sha = save(drive, vpn.encode({"root": str(self.root)}))
        config_sha = save(self.workflow_config, vpn.encode({"drive_config": str(drive), "drive_config_sha256": drive_sha}))
        self.binding = {
            "schema_version": 1, "run_id": "example-test", "cisco_binary": str(self.cisco),
            "cisco_sha256": save(self.cisco, b"#!/bin/sh\nexit 1\n", 0o700),
            "workflow_launcher": str(self.launcher),
            "workflow_launcher_sha256": save(self.launcher, b"#!/bin/sh\nexit 1\n", 0o700),
            "workflow_source": str(self.workflow),
            "workflow_source_sha256": save(self.workflow, b"# Synthetic workflow pin\n", 0o444),
            "workflow_config": str(self.workflow_config), "workflow_config_sha256": config_sha,
            "identifier": "source:example:vpn-proof-v1", "object_sha256": self.digest,
            "size_bytes": len(self.payload), "output_directory": str(self.base / "result"),
            "deadline_utc": datetime.fromtimestamp(time.time() + 600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "poll_seconds": 1, "command_timeout_seconds": 10}
        self.release.chmod(0o500)
        self.addCleanup(self.release.chmod, 0o700)
        self.binding_path = self.base / "canary.json"
        save(self.binding_path, vpn.encode(self.binding))
        self.config = vpn.inspect(self.binding_path)

    def target(self):
        return vpn.object_path(self.config)

    def test_one_roundtrip_canary_persists_and_publishes_only_sanitized_results(self):
        fake = FakeWorkflow(self, [b">> state: Disconnected\n", b">> state: Connected\n"])
        result = vpn.run(self.config, runner=fake, sleep=lambda _: None)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.target().read_bytes(), self.payload)
        self.assertEqual(len(fake.published), 2)
        self.assertEqual(fake.published[0]["status"], "download-verified")
        self.assertEqual(fake.published[1]["status"], "roundtrip-verified")
        self.assertEqual(fake.published[1]["download_result_record_sha256"], result["download_result_record_sha256"])
        self.assertNotIn(str(self.base), json.dumps(fake.published))
        self.assertNotIn("state:", json.dumps(fake.published))
        self.assertEqual(sum(call[1] == "get" for call in fake.calls), 1)
        self.assertEqual(sum(call[1] == "ingest-artifact" for call in fake.calls), 2)
        self.assertEqual(json.loads((self.base / "result" / "status.json").read_bytes()), result)
        for path in (self.base / "result").iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_cisco_exact_final_state_required(self):
        for raw in (b"Disconnected", b">> state: Disconnected\n", b">> state: Reconnecting\n",
                    b">> state: Connected\n>> state: Unknown\n", b">> state: Connected elsewhere\n"):
            self.assertFalse(vpn.connected(raw), raw)
        self.assertTrue(vpn.connected(b"\r >> state: Unknown\r\n >> state: Connected\r\n"))

    def test_plan_has_no_subprocess_or_mutation(self):
        with mock.patch.object(vpn, "command", side_effect=AssertionError("No execution")):
            self.assertEqual(vpn.main(["--config", str(self.binding_path)]), 0)
        self.assertFalse((self.base / "result").exists())
        self.assertFalse(self.target().exists())

    def test_cached_target_refused_without_deletion(self):
        self.target().parent.mkdir(mode=0o700)
        save(self.target(), self.payload, 0o444)
        with self.assertRaises(vpn.CanaryError):
            vpn.run(self.config, runner=FakeWorkflow(self))
        self.assertEqual(self.target().read_bytes(), self.payload)
        self.assertFalse((self.base / "result").exists())

    def test_claimed_download_without_disk_payload_fails(self):
        fake = FakeWorkflow(self, skip_payload=True)
        with self.assertRaises(vpn.CanaryError):
            vpn.run(self.config, runner=fake)
        self.assertFalse(fake.published)
        self.assertEqual(json.loads((self.base / "result" / "status.json").read_bytes())["status"], "failed")

    def test_pending_publication_cannot_attest_roundtrip(self):
        fake = FakeWorkflow(self, pending=True)
        with self.assertRaises(vpn.CanaryError):
            vpn.run(self.config, runner=fake)
        self.assertTrue(list((self.root / "records").iterdir()))
        self.assertFalse(fake.published)
        self.assertFalse((self.base / "result" / "complete.json").exists())

    def test_vpn_drop_after_first_publication_leaves_no_success_attestation(self):
        fake = FakeWorkflow(self, [b">> state: Connected\n"] * 3 + [b">> state: Disconnected\n"])
        with self.assertRaises(vpn.CanaryError):
            vpn.run(self.config, runner=fake)
        self.assertEqual(len(fake.published), 1)
        self.assertFalse((self.base / "result" / "complete.json").exists())

    def test_wait_deadline_stops_without_workflow_command(self):
        ticks = [0]
        def sleep(_):
            ticks[0] += 1000
        fake = FakeWorkflow(self, [b">> state: Disconnected\n"])
        with self.assertRaises(vpn.CanaryError):
            vpn.run(self.config, runner=fake, monotonic=lambda: ticks[0], sleep=sleep)
        self.assertTrue(all(call[1] == "state" for call in fake.calls))

    def test_utc_deadline_stops_when_monotonic_clock_pauses_during_sleep(self):
        wall = [time.time()]
        def wake(_):
            wall[0] += 1000
        fake = FakeWorkflow(self, [b">> state: Disconnected\n"])
        with mock.patch.object(vpn.time, "time", side_effect=lambda: wall[0]):
            with self.assertRaises(vpn.CanaryError):
                vpn.run(self.config, runner=fake, monotonic=lambda: 0, sleep=wake)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][1:], ["state"])
        self.assertFalse(fake.published)

    def test_changed_source_is_refused_before_workflow_execution(self):
        self.workflow.chmod(0o644)
        self.workflow.write_bytes(b"# Changed\n")
        self.workflow.chmod(0o444)
        fake = FakeWorkflow(self)
        with self.assertRaises(vpn.CanaryError):
            vpn.run(self.config, runner=fake)
        self.assertTrue(all(call[1] == "state" for call in fake.calls))

    def test_command_has_fixed_minimal_environment(self):
        sentinel = "XMECHBAY_SYNTHETIC_PARENT_SECRET"
        probe = ("import os,json; print(json.dumps({"
                 "'names': sorted(os.environ), 'path': os.environ.get('PATH'), "
                 "'sentinel_present': 'XMECHBAY_SYNTHETIC_PARENT_SECRET' in os.environ}))")
        with mock.patch.dict(os.environ, {sentinel: "synthetic-parent-secret-sentinel"}), \
                mock.patch.object(vpn.subprocess, "Popen", wraps=vpn.subprocess.Popen) as spawned:
            code, raw = vpn.command([sys.executable, "-E", "-s", "-B", "-c", probe], 10)
        spawned.assert_called_once()
        self.assertEqual(spawned.call_args.kwargs["env"], {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"})
        self.assertEqual(code, 0)
        env = json.loads(raw)
        self.assertEqual(env["path"], vpn.ENV["PATH"])
        self.assertFalse(env["sentinel_present"])
        # Issue #68: Apple Python can add this key after exec. The exact input
        # environment remains asserted above; no arbitrary additions are allowed.
        allowed = {"PATH", "LC_CTYPE"}
        if sys.platform == "darwin":
            allowed.add("__CF_USER_TEXT_ENCODING")
        self.assertFalse(set(env["names"]) - allowed)

    def expired_command(self, child, signals, error):
        # Force expiry before the first read and skip the real grace period.
        # Both the child and group signals are synthetic.
        with mock.patch.object(vpn.subprocess, "Popen", return_value=child), \
                mock.patch.object(vpn.selectors, "DefaultSelector"), \
                mock.patch.object(vpn.time, "monotonic", side_effect=[0, 1, 2, 5]), \
                mock.patch.object(vpn.os, "killpg", side_effect=signals) as send_signal:
            with self.assertRaises(error) as raised:
                vpn.command(["synthetic"], 0)
        child.stdout.close.assert_called_once_with()
        return [call.args[1] for call in send_signal.call_args_list], raised.exception

    def test_interrupt_refusal_reaps_exited_launcher_and_keeps_original_error(self):
        for first in (True, False):
            with self.subTest(initial_interrupt=first):
                child = mock.Mock(pid=1234)
                child.poll.return_value = 0
                signals = [] if first else [None]
                calls, error = self.expired_command(
                    child, signals + [PermissionError(), ProcessLookupError()], vpn.CanaryError)
                self.assertIn("deadline", str(error))
                child.poll.assert_called_once_with()
                child.wait.assert_called_once_with(timeout=5)
                self.assertEqual(calls, [signal.SIGINT, 0] if first else
                                 [signal.SIGINT, signal.SIGKILL, 0])

    def test_refusal_with_live_launcher_or_surviving_group_still_fails(self):
        for code in (None, 0):
            with self.subTest(returncode=code):
                child = mock.Mock(pid=1234)
                child.poll.return_value = code
                refusal = PermissionError()
                calls, error = self.expired_command(child, [refusal, None], PermissionError)
                self.assertIs(error, refusal)
                self.assertEqual(calls, [signal.SIGINT] if code is None else [signal.SIGINT, 0])

    def test_pipe_closed_when_bounded_wait_fails(self):
        child = mock.Mock(pid=1234)
        child.wait.side_effect = vpn.subprocess.TimeoutExpired("synthetic", 5)
        self.expired_command(child, [ProcessLookupError()], vpn.subprocess.TimeoutExpired)

    def test_command_timeout_is_bounded(self):
        with self.assertRaises(vpn.CanaryError):
            vpn.command([sys.executable, "-c", "import time; time.sleep(30)"], 0.1)

    def test_command_wall_clock_jump_terminates_owned_process(self):
        wall = [time.time()]
        calls = [0]
        def jumped_clock():
            calls[0] += 1
            return wall[0] if calls[0] == 1 else wall[0] + 1000
        started = time.monotonic()
        with mock.patch.object(vpn.time, "time", side_effect=jumped_clock):
            with self.assertRaises(vpn.CanaryError):
                vpn.command([sys.executable, "-c", "import time; time.sleep(30)"], 30)
        self.assertLess(time.monotonic() - started, 5)

    def test_exited_launcher_nested_session_is_cleaned_up(self):
        # Issue #62: the direct launcher exits. A workflow stays in its group,
        # starts a transfer in a separate session, and owns that child's cleanup.
        script = self.base / "nested_processes.py"
        script.write_text('''import os, signal, subprocess, sys, time
from pathlib import Path
base = Path(sys.argv[2])
if sys.argv[1] == "launcher":
    subprocess.Popen([sys.executable, __file__, "workflow", str(base), str(os.getpid())])
elif sys.argv[1] == "workflow":
    child = subprocess.Popen([sys.executable, __file__, "transfer", str(base)], start_new_session=True)
    try:
        # Reparenting proves the launcher exited without reaping its PID.
        while os.getppid() == int(sys.argv[3]) or not (base / "transfer-ready").exists():
            time.sleep(0.01)
        (base / "workflow-ready").write_text("ready")
        time.sleep(30)
    finally:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait(timeout=2)
        (base / "nested-cleaned").write_text("cleaned")
elif sys.argv[1] == "transfer":
    time.sleep(1.1)  # Deliberately exceed the cleanup test's command budget.
    (base / "transfer-ready").write_text(str(os.getpid()))
    time.sleep(30)
''')
        # Issue #230: allow bounded fixture setup before the real runner
        # starts its timeout. Even on a readiness timeout, return the child
        # so the runner retains ownership of process-group cleanup.
        spawn = vpn.subprocess.Popen
        ready = self.base / "workflow-ready"
        started = None

        def launch_fixture(*args, **kwargs):
            nonlocal started
            child = spawn(*args, **kwargs)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if ready.exists():
                    started = time.monotonic()
                    break
                time.sleep(0.01)
            return child

        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            with mock.patch.object(vpn.subprocess, "Popen", launch_fixture), \
                    self.assertRaisesRegex(vpn.CanaryError, "Command deadline exceeded"):
                vpn.command([sys.executable, str(script), "launcher", str(self.base)], 1)
        finally:
            signal.signal(signal.SIGINT, previous)
        self.assertIsNotNone(started, "fixture failed to become ready within 15 seconds")
        self.assertEqual(ready.read_text(), "ready")
        self.assertEqual((self.base / "nested-cleaned").read_text(), "cleaned")
        transfer_pid = int((self.base / "transfer-ready").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(transfer_pid, 0)
        self.assertLess(time.monotonic() - started, 6)


if __name__ == "__main__":
    unittest.main()
