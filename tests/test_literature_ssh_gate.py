"""Synthetic confinement and real local-server gate tests (#45, 2026-11-29).

Inputs: repository runtime copies and temporary private stores; no SSH/network.
Outputs: unittest assertions. No authentication files or existing stores change.
"""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/literature_ssh_gate.py"
SPEC = importlib.util.spec_from_file_location("literature_gate_under_test", SCRIPT)
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)


class LiteratureSSHGateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.data = self.base / "catalog"
        self.canary = self.base / "isolated-canary"
        for root in (self.data, self.canary):
            root.mkdir(mode=0o700)
        bundle = {name: (ROOT / "scripts" / name).read_bytes() for name in gate.SOURCES}
        hashes = {name: hashlib.sha256(data).hexdigest() for name, data in bundle.items()}
        identity = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
        self.release = self.base / identity
        self.release.mkdir(mode=0o700)
        for name, data in bundle.items():
            (self.release / name).write_bytes(data)
            (self.release / name).chmod(0o444)
        self.release.chmod(0o500)
        self.script = self.release / "literature_sync.py"
        self.settings = gate.validate_settings(gate.PYTHON, str(self.script),
                                               [str(self.data), str(self.canary)])

    def cleanup(self):
        if self.release.exists() and not self.release.is_symlink():
            self.release.chmod(0o700)
        self.temporary.cleanup()

    def original(self, operation="inventory", root=None, sha=None):
        args = [gate.PYTHON, "-B", str(self.script), "--root", str(root or self.data), "serve", operation]
        if sha is not None:
            args += ["--sha256", sha]
        return shlex.join(args)

    def cli(self):
        return ["--python", gate.PYTHON, "--script", str(self.script),
                "--root", str(self.data), "--root", str(self.canary)]

    def run_gate(self, original, payload=b""):
        env = dict(os.environ, SSH_ORIGINAL_COMMAND=original,
                   PYTHONPATH=str(self.base / "untrusted-imports"),
                   PYTHONSTARTUP=str(self.base / "untrusted-startup"))
        return subprocess.run([sys.executable, "-I", "-B", str(SCRIPT)] + self.cli(),
                              input=payload, capture_output=True, env=env, timeout=10)

    def test_actual_server_canary_writes_and_reads_exact_object_through_gate(self):
        if not Path(gate.PYTHON).exists():
            self.skipTest("Fixed system interpreter unavailable")
        payload = b"Synthetic service-confinement canary.\n"
        sha = hashlib.sha256(payload).hexdigest()
        result = self.run_gate(self.original("object-write", root=self.canary, sha=sha), payload)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(json.loads(result.stdout), {"sha256": sha, "size_bytes": len(payload)})
        persisted = self.canary / "objects/sha256" / sha[:2] / sha
        self.assertEqual(persisted.read_bytes(), payload)
        self.assertEqual(persisted.stat().st_mode & 0o777, 0o600)
        result = self.run_gate(self.original("object-read", root=self.canary, sha=sha))
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(result.stdout, payload)
        self.assertEqual(list(self.data.iterdir()), [])

    def test_all_allowed_operations_have_fixed_exec_shape(self):
        for operation in gate.OPERATIONS:
            sha = "a" * 64 if operation.startswith("object-") else None
            for root in (self.data, self.canary):
                with self.subTest(operation=operation, root=root):
                    actual = gate.request_argv(self.original(operation, root, sha), self.settings)
                    expected = [gate.PYTHON, "-E", "-s", "-B", str(self.script), "--root", str(root), "serve", operation]
                    self.assertEqual(actual, expected + (["--sha256", sha] if sha else []))

    def test_shell_subsystems_unknown_operations_and_injected_arguments_refused(self):
        requests = ["", "sh", "sftp", "scp -t /example", "true", "echo hidden",
                    self.original("records-write"), self.original("sync"),
                    self.original() + " ; true", self.original() + " && true",
                    self.original() + " | cat", self.original() + " > /example",
                    self.original() + " --sha256 " + "a" * 64,
                    self.original() + " --root " + str(self.data),
                    self.original().replace(" serve ", " serve$(true) "),
                    self.original().replace(" -B ", " -c ")]
        for original in requests:
            with self.subTest(original=original), self.assertRaises(gate.GateError):
                gate.request_argv(original, self.settings)

    def test_alternate_interpreter_runtime_and_root_refused(self):
        for original in (self.original().replace(gate.PYTHON, "/usr/bin/other", 1),
                         self.original().replace(str(self.script), str(self.base / "other.py")),
                         self.original(root=self.base),
                         self.original(root=self.data / "nested"),
                         self.original(root=str(self.data) + "/../catalog")):
            with self.subTest(original=original), self.assertRaises(gate.GateError):
                gate.request_argv(original, self.settings)

    def test_digest_shape_and_option_count_are_exact(self):
        for sha in (None, "a" * 63, "A" * 64, "../outside", "a" * 64 + " extra", ""):
            with self.subTest(sha=sha), self.assertRaises(gate.GateError):
                gate.request_argv(self.original("object-read", sha=sha), self.settings)
        with self.assertRaises(gate.GateError):
            gate.request_argv(self.original("object-write", sha="a" * 64) + " --sha256 " + "b" * 64, self.settings)

    def test_missing_malformed_control_and_oversize_commands_refused(self):
        for original in (None, "'", self.original() + "\n", self.original() + "\x00",
                         "x" * (gate.MAX_COMMAND_BYTES + 1), "é" * gate.MAX_COMMAND_BYTES):
            with self.subTest(length=len(original) if original else 0), self.assertRaises(gate.GateError):
                gate.request_argv(original, self.settings)

    def test_gate_configuration_requires_system_interpreter_and_explicit_roots(self):
        for python, script, roots in (("/example/python", str(self.script), [str(self.data)]),
                                     (gate.PYTHON, "relative", [str(self.data)]),
                                     (gate.PYTHON, str(self.script), []),
                                     (gate.PYTHON, str(self.script), [str(self.data)] * 2),
                                     (gate.PYTHON, str(self.script), ["/example"] * 9),
                                     (gate.PYTHON, str(self.script), [str(self.base / "absent")])):
            with self.subTest(python=python, script=script, roots=roots), self.assertRaises((gate.GateError, OSError)):
                gate.validate_settings(python, script, roots)

    def test_symlink_root_and_nonprivate_root_refused(self):
        alias = self.base / "alias"
        alias.symlink_to(self.data, target_is_directory=True)
        with self.assertRaises(gate.GateError):
            gate.validate_settings(gate.PYTHON, str(self.script), [str(alias)])
        self.data.chmod(0o755)
        with self.assertRaises(gate.GateError):
            gate.validate_settings(gate.PYTHON, str(self.script), [str(self.data)])

    def test_runtime_content_hash_and_readonly_modes_are_required(self):
        self.script.chmod(0o644)
        with self.assertRaises(gate.GateError):
            gate.validate_settings(gate.PYTHON, str(self.script), [str(self.data)])
        self.script.write_bytes(b"# synthetic tampering\n")
        self.script.chmod(0o444)
        with self.assertRaisesRegex(gate.GateError, "pin mismatch"):
            gate.validate_settings(gate.PYTHON, str(self.script), [str(self.data)])

    def test_extra_runtime_files_symlinks_and_hardlinks_refused(self):
        self.release.chmod(0o700)
        extra = self.release / "extra.py"
        extra.write_bytes(b"# synthetic\n")
        self.release.chmod(0o500)
        with self.assertRaises(gate.GateError):
            gate.validate_settings(gate.PYTHON, str(self.script), [str(self.data)])
        self.release.chmod(0o700)
        extra.unlink()
        original = self.script.read_bytes()
        external = self.base / "external-source"
        external.write_bytes(original)
        external.chmod(0o444)
        self.script.unlink()
        self.script.symlink_to(external)
        self.release.chmod(0o500)
        with self.assertRaises((gate.GateError, OSError)):
            gate.validate_settings(gate.PYTHON, str(self.script), [str(self.data)])
        self.release.chmod(0o700)
        self.script.unlink()
        os.link(external, self.script)
        self.release.chmod(0o500)
        with self.assertRaises(gate.GateError):
            gate.validate_settings(gate.PYTHON, str(self.script), [str(self.data)])

    def test_main_refusals_are_redacted_and_never_exec(self):
        for args, original in ((self.cli(), "SYNTHETIC_SECRET_MARKER"),
                               (self.cli() + ["--unknown", "SYNTHETIC_SECRET_MARKER"], self.original())):
            error = io.StringIO()
            with mock.patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": original}), \
                    mock.patch.object(gate.os, "execve") as execute, contextlib.redirect_stderr(error):
                result = gate.main(args)
            self.assertEqual(result, 1)
            execute.assert_not_called()
            self.assertEqual(error.getvalue(), "literature-ssh-gate: request refused\n")

    def test_execution_uses_clean_environment_and_closes_nonstandard_fds(self):
        original_listdir = os.listdir
        def listdir(path):
            return ["0", "1", "2", "7", "12"] if str(path) == "/dev/fd" else original_listdir(path)
        with mock.patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": self.original(),
                                          "PYTHONPATH": "/example/injected", "OTHER_SECRET": "synthetic"}), \
                mock.patch.object(gate.os, "umask") as mask, mock.patch.object(gate.os, "chdir") as cwd, \
                mock.patch.object(gate.os, "listdir", side_effect=listdir), \
                mock.patch.object(gate.os, "close") as close, mock.patch.object(gate.os, "execve") as execute:
            self.assertEqual(gate.main(self.cli()), 0)
        mask.assert_called_once_with(0o077)
        cwd.assert_called_once_with("/")
        self.assertEqual(close.call_args_list, [mock.call(7), mock.call(12)])
        executable, args, environment = execute.call_args.args
        self.assertEqual(executable, gate.PYTHON)
        self.assertEqual(args[:4], [gate.PYTHON, "-E", "-s", "-B"])
        self.assertEqual(set(environment), {"HOME", "PATH", "LC_ALL"})
        self.assertNotIn("PYTHONPATH", environment)
        self.assertNotIn("OTHER_SECRET", environment)


if __name__ == "__main__":
    unittest.main()
