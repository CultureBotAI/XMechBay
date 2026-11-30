"""Synthetic checks that application bootstrap never carries user tokens."""

import configparser
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import contextlib
import io
import os


SPEC = importlib.util.spec_from_file_location(
    "prepare_drive_oauth_app",
    Path(__file__).resolve().parents[1] / "scripts/adhoc/prepare_drive_oauth_app.py",
)
APP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(APP)


class OAuthApplicationBootstrapTest(unittest.TestCase):
    def setUp(self):
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)

    def test_session_reuse_requires_explicit_cli_flag_and_stays_out_of_stdout(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            source = base / "source.conf"
            source.write_text('[origin]\ntype = drive\nclient_id = example-client\n'
                              'client_secret = <synthetic-app>\n'
                              'token = {"refresh_token":"example-user-session"}\n')
            source.chmod(0o600)
            for reuse in (False, True):
                destination = base / str(reuse) / "rclone.conf"
                arguments = ["prepare", "--source-config", str(source),
                             "--source-remote", "origin", "--destination-config",
                             str(destination), "--remote", "transfer", "--folder-id",
                             "example_folder_id", "--apply"]
                if reuse:
                    arguments.append("--reuse-session")
                output = io.StringIO()
                with patch("sys.argv", arguments), contextlib.redirect_stdout(output):
                    APP.main()
                self.assertEqual("example-user-session" in destination.read_text(), reuse)
                self.assertNotIn("example-user-session", output.getvalue())
                self.assertNotIn("<synthetic-app>", output.getvalue())

    def test_only_application_settings_cross_profiles(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            source = base / "source.conf"
            source.write_text(
                '[origin]\ntype = drive\nclient_id = example-client\n'
                'client_secret = <synthetic-app>\n'
                'token = {"refresh_token":"example-user-token"}\n'
                'service_account_file = example-service-account.json\n',
                encoding="utf-8",
            )
            source.chmod(0o600)
            destination = base / "dedicated" / "rclone.conf"
            APP.prepare(APP.read_application(source, "origin"), destination,
                        "transfer", "example_folder_id")
            result = configparser.ConfigParser(interpolation=None)
            result.read(destination)
            self.assertEqual(set(result["transfer"]), {
                "type", "scope", "root_folder_id", "client_id", "client_secret"})
            self.assertNotIn("example-user-token", destination.read_text())
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
            self.assertEqual(destination.parent.stat().st_mode & 0o777, 0o700)
            with self.assertRaises(ValueError):
                APP.prepare(APP.read_application(source, "origin"), destination,
                            "transfer", "example_folder_id")

    def test_refuses_missing_custom_app_and_symlink(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            with self.assertRaises(ValueError):
                APP.prepare({}, base / "new.conf", "transfer", "example_folder_id")
            link = base / "alias"
            link.symlink_to(base, target_is_directory=True)
            with self.assertRaises(ValueError):
                APP.prepare({"client_id": "example", "client_secret": "example"},
                            link / "new.conf", "transfer", "example_folder_id")


if __name__ == "__main__":
    unittest.main()
