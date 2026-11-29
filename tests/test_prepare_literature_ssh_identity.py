"""Issue #45-47 synthetic preparation tests; no real keys or SSH connections."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "adhoc" / "prepare_literature_ssh_identity.py"
SPEC = importlib.util.spec_from_file_location("prepare_literature_identity", SCRIPT)
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


class PrepareLiteratureIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.ssh = self.base / "ssh"
        self.workspace = self.base / "workspace"
        self.ssh.mkdir(mode=0o700)
        self.workspace.mkdir(mode=0o700)
        self.config = self.ssh / "config"
        self.config.write_bytes(b"Host old-peer\n  HostName worker.example.invalid\n")
        self.trust = self.base / "known_hosts"
        self.trust.write_bytes(b"hub.example.invalid ssh-ed25519 AAAATESTFIXTURE\n")
        self.trust.chmod(0o600)
        self.argv = [str(SCRIPT), "--ssh-dir", str(self.ssh), "--workspace", str(self.workspace),
                     "--known-hosts", str(self.trust), "--key-name", "literature_identity",
                     "--alias", "literature-hub", "--host", "hub.example.invalid",
                     "--comment", "literature-example"]
        self.keygen_calls = []

    def fake_keygen(self, command, **kwargs):
        self.assertEqual(command[:4], ["/usr/bin/ssh-keygen", "-q", "-t", "ed25519"])
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.keygen_calls.append(command)
        key = Path(command[command.index("-f") + 1])
        key.write_bytes(b"synthetic non-key placeholder\n")
        key.chmod(0o600)
        key.with_name(key.name + ".pub").write_bytes(b"ssh-ed25519 AAAATESTFIXTURE literature-example\n")
        return subprocess.CompletedProcess(command, 0, b"", b"")

    def run_helper(self, apply=False, argv=None):
        output = io.StringIO()
        arguments = list(self.argv if argv is None else argv) + (["--apply"] if apply else [])
        original_read = helper.read_public

        def no_private_read(path, *args, **kwargs):
            self.assertNotIn(Path(path).name, ("identity", "literature_identity"))
            return original_read(path, *args, **kwargs)

        with mock.patch.object(sys, "argv", arguments), contextlib.redirect_stdout(output), \
                mock.patch.object(helper.subprocess, "run", side_effect=self.fake_keygen), \
                mock.patch.object(helper, "read_public", side_effect=no_private_read):
            self.assertEqual(helper.main(), 0)
        return json.loads(output.getvalue())

    def test_default_plan_has_no_side_effects(self):
        before = {str(p.relative_to(self.base)) for p in self.base.rglob("*")}
        result = self.run_helper()
        self.assertEqual(result["action"], "plan")
        self.assertEqual(before, {str(p.relative_to(self.base)) for p in self.base.rglob("*")})
        self.assertEqual(self.keygen_calls, [])

    def test_canary_preparation_preserves_config_and_is_idempotent(self):
        original = self.config.read_bytes()
        result = self.run_helper(apply=True)
        self.assertEqual(result["action"], "prepared")
        self.assertFalse(result["config_activation"])
        self.assertEqual(self.config.read_bytes(), original)
        receipt = json.loads((self.workspace / "preparation.json").read_bytes())
        self.assertEqual(Path(receipt["backup"]).read_bytes(), original)
        self.assertTrue((self.workspace / "config.proposed").read_bytes().endswith(b"Host *\n" + original))
        for path in (self.ssh / "literature_identity", self.ssh / "literature_identity.pub",
                     self.workspace / "config.proposed", self.workspace / "preparation.json", Path(receipt["backup"])):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.stat().st_nlink, 1)
        self.assertEqual(self.run_helper(apply=True)["action"], "unchanged")
        self.assertEqual(len(self.keygen_calls), 1)

    @unittest.skipUnless(shutil.which("ssh"), "OpenSSH needed for effective configuration regression")
    def test_leading_include_and_global_directives_keep_existing_host_settings(self):
        included = self.base / "included-config"
        included.write_text("Port 2202\nServerAliveInterval 27\n")
        original = ('Include "' + str(included) + '"\nUser example-user\n\n'
                    'Host old-peer\n  HostName worker.example.invalid\n').encode()
        self.config.write_bytes(original)

        def effective(path, host):
            result = subprocess.run([shutil.which("ssh"), "-G", "-o", "IgnoreUnknown=UseKeychain",
                                     "-F", str(path), host], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        before = effective(self.config, "old-peer")
        self.assertIn("port 2202\n", before)
        self.assertIn("user example-user\n", before)
        self.run_helper(apply=True)
        proposal = self.workspace / "config.proposed"
        self.assertEqual(effective(proposal, "old-peer"), before)
        dedicated = effective(proposal, "literature-hub")
        for expected in ("hostname hub.example.invalid\n", "identitiesonly yes\n", "batchmode yes\n",
                         "identityagent none\n", "addkeystoagent false\n", "stricthostkeychecking true\n"):
            self.assertIn(expected, dedicated)

    def test_ssh_expansion_and_controls_are_rejected_before_mutations(self):
        values = ("%d", "${EXAMPLE}", "$EXAMPLE", "quoted\"path", "back\\slash",
                  "line\nfeed", "carriage\rreturn", "tab\tpath", "\x00", "\x1b", "\x7f", "\x85")
        for field in ("--ssh-dir", "--known-hosts"):
            for value in values:
                with self.subTest(field=field, value=repr(value)):
                    argv = list(self.argv)
                    argv[argv.index(field) + 1] = str(self.base / value)
                    with self.assertRaisesRegex(ValueError, "expansion or control"):
                        self.run_helper(apply=True, argv=argv)
                    self.assertEqual(list(self.workspace.iterdir()), [])
                    self.assertEqual(list(self.ssh.iterdir()), [self.config])
        self.assertEqual(self.keygen_calls, [])

    def test_existing_identity_refused_without_reading_or_overwriting(self):
        key = self.ssh / "literature_identity"
        key.write_bytes(b"pre-existing synthetic fixture\n")
        key.chmod(0o600)
        before = (key.read_bytes(), key.stat().st_ino)
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.run_helper(apply=True)
        self.assertEqual((key.read_bytes(), key.stat().st_ino), before)
        self.assertEqual(self.keygen_calls, [])
        self.assertEqual(list(self.workspace.iterdir()), [])

    def test_relative_path_cannot_hide_expansion_in_working_directory(self):
        argv = list(self.argv)
        argv[argv.index("--ssh-dir") + 1] = "relative-ssh"
        with mock.patch.object(helper.os, "getcwd", return_value="/synthetic/%h"), \
                self.assertRaisesRegex(ValueError, "expansion or control"):
            self.run_helper(apply=True, argv=argv)
        self.assertEqual(self.keygen_calls, [])
        self.assertEqual(list(self.workspace.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
