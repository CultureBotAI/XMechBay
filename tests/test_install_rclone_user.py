"""Synthetic installation checks: checksum gate and existing-target protection."""

import contextlib
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile


SPEC = importlib.util.spec_from_file_location(
    "install_rclone_user",
    Path(__file__).resolve().parents[1] / "scripts/adhoc/install_rclone_user.py",
)
INSTALL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(INSTALL)


class RcloneUserInstallTest(unittest.TestCase):
    def setUp(self):
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)

    def run_case(self, valid_checksum):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            packed = io.BytesIO()
            with zipfile.ZipFile(packed, "w") as archive:
                archive.writestr("rclone-v1.74.3-osx-amd64/rclone", b"example-binary")
            data = packed.getvalue()
            digest = hashlib.sha256(data).hexdigest() if valid_checksum else "0" * 64

            def fake_fetch(url, destination):
                if url.endswith("SHA256SUMS"):
                    destination.write_text(digest + "  rclone-v1.74.3-osx-amd64.zip\n")
                else:
                    destination.write_bytes(data)

            workspace = base / "downloads"
            binary = base / "bin" / "rclone"
            arguments = ["install", "--workspace", str(workspace),
                         "--bin-dir", str(binary.parent), "--apply"]
            with patch("sys.argv", arguments), \
                 patch.object(INSTALL.Path, "home", return_value=base), \
                 patch.object(INSTALL.platform, "system", return_value="Darwin"), \
                 patch.object(INSTALL.platform, "machine", return_value="x86_64"), \
                 patch.object(INSTALL, "fetch", side_effect=fake_fetch), \
                 patch.object(INSTALL.subprocess, "run", return_value=
                              subprocess.CompletedProcess([], 0, "rclone v1.74.3\n")) as execute, \
                 contextlib.redirect_stdout(io.StringIO()):
                if valid_checksum:
                    INSTALL.main()
                    self.assertEqual(binary.read_bytes(), b"example-binary")
                    self.assertEqual(binary.stat().st_mode & 0o777, 0o700)
                    self.assertTrue((workspace / "receipt.json").is_file())
                    execute.assert_called_once()
                    with self.assertRaises(ValueError):
                        INSTALL.main()
                else:
                    with self.assertRaises(ValueError):
                        INSTALL.main()
                    self.assertFalse(binary.exists())
                    execute.assert_not_called()

    def test_verified_install_and_no_overwrite(self):
        self.run_case(True)

    def test_checksum_failure_never_installs_or_executes(self):
        self.run_case(False)


if __name__ == "__main__":
    unittest.main()
