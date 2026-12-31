"""Synthetic Drive installer persistence/refusal tests; feature PR, 2026-11-29.

No OAuth login, cloud requests, real launchctl invocation, or existing store use.
"""

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SPEC = importlib.util.spec_from_file_location("drive_installer_under_test", SCRIPTS / "install_literature_drive.py")
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)
STORE_SPEC = importlib.util.spec_from_file_location("drive_installer_fixture_store", SCRIPTS / "literature_store.py")
store_module = importlib.util.module_from_spec(STORE_SPEC)
STORE_SPEC.loader.exec_module(store_module)
SENTINEL = "synthetic-oauth-placeholder"


class FakeLaunchd:
    def __init__(self, plan):
        self.plan, self.loaded, self.calls = plan, False, []

    def __call__(self, *args, required=True):
        self.calls.append(args)
        if args[0] == "bootstrap":
            self.loaded = True
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[0] != "print":
            raise AssertionError("Unexpected launchd action")
        if len(args[1].split("/")) == 2:
            return subprocess.CompletedProcess(args, 0, "GUI domain", "")
        if not self.loaded:
            return subprocess.CompletedProcess(args, 113, "", 'Could not find service "' + installer.LABEL + '"')
        text = ("\tpath = " + self.plan["plist_path"] + "\n\tprogram = /usr/bin/python3\n\targuments = {\n\t\t"
                + "\n\t\t".join(self.plan["plist"]["ProgramArguments"]) + "\n\t}\n")
        return subprocess.CompletedProcess(args, 0, text, "")


class DriveInstallerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name).resolve()
        self.base.chmod(0o700)
        self.addCleanup(self.cleanup)
        self.home = self.base / "home"
        self.home.mkdir(mode=0o700)
        self.root = self.home / "installation"
        self.data = self.home / "Literature"
        store_module.Store(self.data).init()
        self.auth = self.home / "authentication"
        self.auth.mkdir(mode=0o700)
        self.oauth = self.auth / "rclone.conf"
        self.oauth.write_text('[literature-drive]\ntype = drive\nroot_folder_id = syntheticFolder123\n'
                              'scope = drive\ntoken = {"access_token":"' + SENTINEL + '","token_type":"Bearer"}\n')
        self.oauth.chmod(0o600)
        self.binary = self.home / "rclone-example"
        self.binary.write_bytes(b"#!/bin/sh\nexit 99\n")
        self.binary.chmod(0o500)
        self.input = self.home / "candidate.json"
        self.config = {"schema_version": 1, "role": "hub", "node": "example-hub", "hub": None,
                       "peers": ["example-cache"], "root": str(self.data),
                       "rclone_binary": str(self.binary), "rclone_sha256": hashlib.sha256(self.binary.read_bytes()).hexdigest(),
                       "rclone_config": str(self.oauth), "remote": "literature-drive", "folder_id": "syntheticFolder123"}
        self.write_config()
        self.plan, self.content, self.bundle, self.runtime = installer.build_plan(self.input, self.root, self.home)
        self.launchd = FakeLaunchd(self.plan)

    def cleanup(self):
        for path in self.root.glob("releases/*"):
            if path.is_dir() and not path.is_symlink():
                path.chmod(0o700)
        self.temporary.cleanup()

    def write_config(self):
        self.input.write_text(json.dumps(self.config))
        self.input.chmod(0o600)

    def install(self, plan=None, content=None, prepare=False):
        with mock.patch.object(installer, "launchctl", side_effect=self.launchd):
            return installer.install(plan or self.plan, content or self.content, self.bundle, self.runtime, os.getuid(), prepare)

    def test_client_pin_is_fresh_cache_only_and_leaves_loaded_job_alone(self):
        with self.assertRaises(ValueError):
            installer.client_runtime(self.input, self.root, self.home, prepare=True)
        self.config.update(role="cache", node="example-cache", hub="example-hub", peers=[])
        self.write_config()
        old = Path(self.plan["plist_path"])
        old.parent.mkdir(parents=True)
        old.write_bytes(b"Synthetic scheduled job")
        self.launchd.loaded = True
        with mock.patch.object(installer, "launchctl", self.launchd):
            plan = installer.client_runtime(self.input, self.root, self.home)
            self.assertFalse(self.root.exists())
            self.assertNotIn("plist", plan)
            result = installer.client_runtime(self.input, self.root, self.home, prepare=True)
            self.assertEqual(result, dict(plan, action="prepared-client"))
            self.assertEqual(json.loads((self.root / "client.json").read_bytes()), result)
            config = Path(result["config_path"])
            self.assertEqual(hashlib.sha256(config.read_bytes()).hexdigest(), result["config_sha256"])
            self.assertEqual(json.loads(config.read_bytes())["release"], result["release"])
            self.assertTrue(installer.verify_release(result, self.bundle))
            self.assertFalse((self.root / "preparation.json").exists())
            with self.assertRaisesRegex(ValueError, "fresh"):
                installer.client_runtime(self.input, self.root, self.home, prepare=True)
        self.assertEqual(old.read_bytes(), b"Synthetic scheduled job")
        self.assertEqual(self.launchd.calls, [])

    def test_client_requires_an_existing_private_parent_even_for_planning(self):
        self.config.update(role="cache", node="example-cache", hub="example-hub", peers=[])
        self.write_config()
        parent = self.home / "parent"
        with mock.patch.object(installer, "launchctl", self.launchd):
            for mode in (None, 0o755):
                if mode is not None:
                    parent.mkdir()
                    parent.chmod(mode)
                for prepare in (False, True):
                    with self.assertRaises((FileNotFoundError, ValueError)):
                        installer.client_runtime(self.input, parent / "client", self.home, prepare=prepare)
                    self.assertFalse((parent / "client").exists())
        self.assertEqual(self.launchd.calls, [])

    def test_fanout_plan_accepts_prepared_release_without_transfer_state(self):
        self.install(prepare=True)
        spec = importlib.util.spec_from_file_location(
            "diagnostic_under_test", SCRIPTS / "adhoc" / "measure_drive_fanout.py"
        )
        diagnostic = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(diagnostic)
        result = diagnostic.measure(Path(self.plan["config_path"]), True)
        self.assertEqual(result["role"], "hub")
        self.assertEqual(result["release"], Path(self.plan["release"]).name)
        self.assertFalse((self.data / ".drive-transfer").exists())

    def test_one_synthetic_canary_persists_exact_private_installation_without_oauth(self):
        original_oauth = self.oauth.read_bytes()
        before_store = {str(path.relative_to(self.data)): path.stat().st_mtime_ns for path in self.data.rglob("*")}
        prepared = self.install(prepare=True)
        self.assertEqual(prepared["action"], "prepared")
        self.assertFalse(prepared["loaded"])
        self.assertFalse(Path(self.plan["plist_path"]).exists())
        self.assertFalse((self.home / "Library").exists())
        self.assertFalse((self.root / "installation.json").exists())
        self.assertEqual([args[0] for args in self.launchd.calls], ["print", "print"])
        self.assertEqual(json.loads((self.root / "preparation.json").read_bytes()), prepared)
        self.launchd.calls.clear()
        receipt = self.install()
        self.assertEqual(receipt["action"], "installed")
        self.assertEqual(Path(self.plan["config_path"]).read_bytes(), self.content)
        installed_plist = plistlib.loads(Path(self.plan["plist_path"]).read_bytes())
        self.assertEqual(installed_plist, self.plan["plist"])
        self.assertEqual(installed_plist["ProgramArguments"][5:],
                         ["--config", self.plan["config_path"], "sync", "--publish-limit", "1"])
        self.assertEqual(json.loads((self.root / "installation.json").read_bytes()), receipt)
        self.assertEqual(self.oauth.read_bytes(), original_oauth)
        self.assertEqual(before_store, {str(path.relative_to(self.data)): path.stat().st_mtime_ns for path in self.data.rglob("*")})
        self.assertEqual([args[0] for args in self.launchd.calls], ["print", "print", "bootstrap", "print"])
        release = Path(self.plan["release"])
        self.assertEqual(set(path.name for path in release.iterdir()), set(installer.SOURCES))
        self.assertEqual(release.stat().st_mode & 0o777, 0o500)
        for name, data in self.bundle.items():
            self.assertEqual((release / name).read_bytes(), data)
            self.assertEqual((release / name).stat().st_mode & 0o777, 0o444)
        for file in (Path(self.plan["config_path"]), Path(self.plan["plist_path"]), self.root / "installation.json"):
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        oauth_hash = hashlib.sha256(original_oauth).hexdigest().encode()
        for file in self.root.rglob("*"):
            if file.is_file():
                self.assertNotIn(SENTINEL.encode(), file.read_bytes())
                self.assertNotIn(oauth_hash, file.read_bytes())

    def test_plan_is_read_only_and_uses_fixed_source_pin_and_environment(self):
        with mock.patch.object(installer.Path, "home", return_value=self.home), \
                mock.patch.object(installer, "launchctl") as launch, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(installer.main(["--config", str(self.input), "--root", str(self.root)]), 0)
        self.assertEqual(json.loads(output.getvalue())["action"], "plan")
        launch.assert_not_called()
        self.assertFalse(self.root.exists())
        self.assertFalse((self.home / "Library").exists())
        plist = self.plan["plist"]
        self.assertEqual(plist["ProgramArguments"][:4], ["/usr/bin/python3", "-E", "-s", "-B"])
        self.assertEqual(plist["ProgramArguments"][4], self.plan["release"] + "/literature_drive_transfer.py")
        self.assertEqual(plist["EnvironmentVariables"], {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"})
        self.assertEqual(plist["StartInterval"], 900)
        self.assertEqual(plist["Umask"], 0o077)

    def test_loaded_identical_reapply_and_token_refresh_need_no_update(self):
        self.install(prepare=True)
        self.install()
        before = {str(path): path.stat().st_mtime_ns for path in self.root.rglob("*")}
        self.oauth.write_text(self.oauth.read_text().replace(SENTINEL, "synthetic-refreshed-placeholder"))
        self.launchd.calls.clear()
        self.assertEqual(self.install()["action"], "unchanged")
        self.assertEqual(before, {str(path): path.stat().st_mtime_ns for path in self.root.rglob("*")})
        self.assertEqual([args[0] for args in self.launchd.calls], ["print", "print"])

    def test_loaded_change_is_refused_before_writes(self):
        self.install(prepare=True)
        self.install()
        updated, content = installer.make_plan(self.home, self.root, self.config, self.bundle, self.runtime, 1800)
        old_plist = Path(self.plan["plist_path"]).read_bytes()
        self.launchd.calls.clear()
        with self.assertRaisesRegex(RuntimeError, "Loaded job differs"):
            self.install(updated, content)
        self.assertEqual(Path(self.plan["plist_path"]).read_bytes(), old_plist)
        self.assertEqual([args[0] for args in self.launchd.calls], ["print", "print"])

    def test_unloaded_config_update_preserves_adjacent_backup(self):
        self.install(prepare=True)
        old = Path(self.plan["config_path"]).read_bytes()
        self.config["peers"].append("example-second-cache")
        updated, content = installer.make_plan(self.home, self.root, self.config, self.bundle, self.runtime)
        self.launchd = FakeLaunchd(updated)
        result = self.install(updated, content, prepare=True)
        backups = list(self.root.glob("config.json.bak-literature-drive-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), old)
        self.assertIn(str(backups[0]), result["backups"])
        self.assertEqual(Path(updated["config_path"]).read_bytes(), content)
        self.assertFalse(Path(updated["plist_path"]).exists())
        self.assertEqual(self.install(updated, content)["action"], "installed")

    def test_legacy_unbounded_schedule_upgrades_after_explicit_retirement(self):
        path = Path(self.plan["plist_path"])
        path.parent.mkdir(parents=True)
        old_source = self.root / "releases" / ("a" * 64) / installer.SOURCES[1]
        legacy_args = [installer.PYTHON, "-E", "-s", "-B", str(old_source),
                       "--config", self.plan["config_path"], "sync"]
        legacy = plistlib.dumps(dict(self.plan["plist"], ProgramArguments=legacy_args))
        path.write_bytes(legacy)
        path.chmod(0o600)
        self.launchd.loaded = True
        with self.assertRaisesRegex(RuntimeError, "Loaded job differs"):
            self.install()
        self.launchd.loaded = False
        with self.assertRaisesRegex(RuntimeError, "Retire the existing owned schedule"):
            self.install(prepare=True)
        retired = self.home / "retired.plist"
        path.rename(retired)
        self.install(prepare=True)
        self.assertEqual(self.install()["action"], "installed")
        self.assertEqual(plistlib.loads(path.read_bytes()), self.plan["plist"])
        self.assertEqual(retired.read_bytes(), legacy)

    def test_unknown_schedule_arguments_are_refused(self):
        path = Path(self.plan["plist_path"])
        path.parent.mkdir(parents=True)
        common = self.plan["plist"]["ProgramArguments"][:8]
        for suffix in (["--publish-limit"], ["--publish-limit", "0"], ["--publish-limit", "101"],
                       ["--publish-limit", "05"], ["--publish-limit", "+1"], ["--publish-limit", 1],
                       ["--publish-limit", "1", "--publish-limit", "1"], ["--other"]):
            with self.subTest(suffix=suffix):
                path.write_bytes(plistlib.dumps(dict(self.plan["plist"], ProgramArguments=common + suffix)))
                path.chmod(0o600)
                with self.assertRaisesRegex(ValueError, "not owned"):
                    self.install(prepare=True)
        self.assertEqual(self.launchd.calls, [])

    def test_custom_scheduled_limit_is_pinned_from_cli_plan_to_activation(self):
        with mock.patch.object(installer.Path, "home", return_value=self.home), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            code = installer.main(["--config", str(self.input), "--root", str(self.root), "--publish-limit", "100"])
        self.assertEqual(code, 0)
        custom = json.loads(output.getvalue())
        self.assertEqual(custom["publish_limit"], 100)
        self.assertEqual(custom["plist"]["ProgramArguments"][-2:], ["--publish-limit", "100"])
        self.launchd = FakeLaunchd(custom)
        self.install(custom, prepare=True)
        with self.assertRaisesRegex(RuntimeError, "Prepared installation differs"):
            self.install()
        self.assertEqual(self.install(custom)["action"], "installed")
        self.assertEqual(plistlib.loads(Path(custom["plist_path"]).read_bytes()), custom["plist"])
        self.assertEqual(self.install(custom)["action"], "unchanged")
        with self.assertRaisesRegex(RuntimeError, "Loaded job differs"):
            self.install()

    def test_receive_schedule_requires_cache_and_exact_prepared_argv(self):
        with self.assertRaisesRegex(ValueError, "Receive limit"):
            installer.build_plan(self.input, self.root, self.home, receive_limit=1)
        self.config.update(node="example-cache", role="cache", hub="example-hub", peers=[])
        self.write_config()
        for limit in (0, -1, 101, True, 2.5, "4"):
            with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, "Receive limit"):
                installer.build_plan(self.input, self.root, self.home, receive_limit=limit)
        with self.assertRaisesRegex(ValueError, "Receive limit"):
            installer.build_plan(self.input, self.root, self.home, receive_limit=1, publish_limit=1)
        with mock.patch.object(installer.Path, "home", return_value=self.home), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            code = installer.main(["--config", str(self.input), "--root", str(self.root), "--receive-limit", "1"])
        self.assertEqual(code, 0)
        plan = json.loads(output.getvalue())
        self.assertEqual(plan["plist"]["ProgramArguments"][-3:], ["receive", "--limit", "1"])
        self.assertNotIn("publish_limit", plan)
        sync, content, _, _ = installer.build_plan(self.input, self.root, self.home)
        self.launchd = FakeLaunchd(plan)
        self.install(plan, content, prepare=True)
        with self.assertRaisesRegex(RuntimeError, "Prepared installation differs"):
            self.install(sync, content)
        self.assertEqual(self.install(plan, content)["action"], "installed")
        self.assertEqual(self.install(plan, content)["action"], "unchanged")
        self.launchd.plan = sync
        with self.assertRaisesRegex(RuntimeError, "receive-only arguments"):
            self.install(plan, content)

    def test_receive_verifies_one_complete_loaded_arguments_block(self):
        self.config.update(node="example-cache", role="cache", hub="example-hub", peers=[])
        self.write_config()
        plan, _, _, _ = installer.build_plan(self.input, self.root, self.home, receive_limit=1)
        args = "\n".join(plan["plist"]["ProgramArguments"])
        start = "arguments = {\n"
        end = "\n}"
        exact = start + args + end
        prefix = "path = " + plan["plist_path"] + "\nprogram = /usr/bin/python3\n"
        for fields in (prefix.replace("program = ", "program = other-"), prefix + "program = other\n",
                       prefix.replace(".plist", ".plist.extra")):
            result = subprocess.CompletedProcess([], 0, fields + exact, "")
            with self.subTest(fields=fields), self.assertRaisesRegex(RuntimeError, "program or plist"):
                installer.verify_loaded(result, plan)
        for block in (args, start + args, exact + "\n" + exact, start + "extra\n" + args + end,
                      start + args + "\n--limit\n100" + end, start + args + "\nextra" + end):
            result = subprocess.CompletedProcess([], 0, prefix + block, "")
            with self.subTest(block=block), self.assertRaisesRegex(RuntimeError, "receive-only arguments"):
                installer.verify_loaded(result, plan)

    def test_publish_limit_requires_an_integer_within_the_runtime_bound(self):
        for value in (0, -1, 101, True, 1.5, "5"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Publish limit"):
                installer.make_plan(self.home, self.root, self.config, self.bundle,
                                    self.runtime, publish_limit=value)
        self.assertFalse(self.root.exists())

    def test_failed_launchctl_inspection_does_not_prove_absence(self):
        def unknown(*args, required=True):
            return subprocess.CompletedProcess(args, 1, "", "Synthetic permission error")
        with mock.patch.object(installer, "launchctl", side_effect=unknown):
            with self.assertRaisesRegex(RuntimeError, "unloaded"):
                installer.install(self.plan, self.content, self.bundle, self.runtime, os.getuid(), prepare=True)
        self.assertFalse(self.root.exists())

    def test_existing_unowned_job_and_changed_release_are_refused(self):
        self.install(prepare=True)
        self.install()
        plist_path = Path(self.plan["plist_path"])
        original = plist_path.read_bytes()
        plist_path.write_bytes(plistlib.dumps({"Label": "example.unrelated"}))
        with self.assertRaisesRegex(ValueError, "not owned"):
            self.install()
        plist_path.write_bytes(original)
        source = Path(self.plan["release"]) / installer.SOURCES[0]
        source.chmod(0o600)
        source.write_bytes(b"# synthetic altered source\n")
        source.chmod(0o444)
        with self.assertRaisesRegex(ValueError, "Immutable release"):
            self.install()

    def test_overlapping_roots_wrong_pin_and_forged_plan_fail_before_launch(self):
        for root in (self.data, self.data / "nested", self.auth / "installation"):
            with self.subTest(root=root), self.assertRaises((ValueError, RuntimeError)):
                installer.make_plan(self.home, root, self.config, self.bundle, self.runtime)
        with self.assertRaisesRegex(ValueError, "source pin"):
            installer.make_plan(self.home, self.root, dict(self.config, release="/example/other"), self.bundle, self.runtime)
        with self.assertRaisesRegex(ValueError, "captured inputs"):
            self.install(plan=dict(self.plan, label="example.unrelated"))
        self.assertEqual(self.launchd.calls, [])
        self.assertFalse(self.root.exists())

    def test_private_input_and_oauth_binding_are_rechecked(self):
        self.input.chmod(0o644)
        with self.assertRaises(ValueError):
            installer.build_plan(self.input, self.root, self.home)
        self.input.chmod(0o600)
        self.oauth.write_text(self.oauth.read_text().replace("syntheticFolder123", "differentSyntheticFolder"))
        with self.assertRaises((ValueError, RuntimeError)):
            self.install()
        self.assertEqual(self.launchd.calls, [])
        self.assertFalse(self.root.exists())

    def test_missing_store_is_not_created_by_planning(self):
        missing = self.home / "missing-store"
        with self.assertRaises((ValueError, RuntimeError, OSError)):
            installer.make_plan(self.home, self.root, dict(self.config, root=str(missing)), self.bundle, self.runtime)
        self.assertFalse(missing.exists())
        self.assertFalse(self.root.exists())

    def test_launchagent_directory_cannot_overlap_the_store(self):
        alternate = self.home / "Library"
        store_module.Store(alternate).init()
        with self.assertRaisesRegex(ValueError, "disjoint"):
            installer.make_plan(self.home, self.root, dict(self.config, root=str(alternate)), self.bundle, self.runtime)
        self.assertFalse((alternate / "LaunchAgents").exists())
        self.assertFalse(self.root.exists())

    def test_activation_requires_the_same_prepared_pin_config_and_schedule(self):
        with self.assertRaisesRegex(RuntimeError, "Prepare the exact"):
            self.install()
        self.assertFalse(self.root.exists())
        self.install(prepare=True)
        old_config = Path(self.plan["config_path"]).read_bytes()
        changed, content = installer.make_plan(self.home, self.root, self.config, self.bundle, self.runtime, 1800)
        with self.assertRaisesRegex(RuntimeError, "Prepared installation differs"):
            self.install(changed, content)
        self.assertEqual(Path(self.plan["config_path"]).read_bytes(), old_config)
        self.assertFalse(Path(self.plan["plist_path"]).exists())
        self.assertNotIn("bootstrap", [args[0] for args in self.launchd.calls])
        receipt_path = self.root / "preparation.json"
        receipt = json.loads(receipt_path.read_bytes())
        receipt["release_sha256"] = "0" * 64
        receipt_path.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(RuntimeError, "Prepared installation differs"):
            self.install()
        self.assertFalse(Path(self.plan["plist_path"]).exists())

    def test_preparation_refuses_loaded_job_or_lingering_autostart_plist(self):
        self.install(prepare=True)
        self.install()
        old_config = Path(self.plan["config_path"]).read_bytes()
        with self.assertRaisesRegex(RuntimeError, "explicitly unloaded"):
            self.install(prepare=True)
        self.launchd.loaded = False
        with self.assertRaisesRegex(RuntimeError, "schedule file"):
            self.install(prepare=True)
        self.assertEqual(Path(self.plan["config_path"]).read_bytes(), old_config)

    def test_captured_store_is_used_after_original_sources_change_or_disappear(self):
        # Issue #55: an inspection after capture must never execute later bytes.
        source_dir = self.home / "captured-sources"
        source_dir.mkdir(mode=0o700)
        for name, data in self.bundle.items():
            (source_dir / name).write_bytes(data)
        captured_runtime = installer.runtime_module(self.bundle, source_dir)
        marker = self.home / "unexpected-execution"
        replacement = "from pathlib import Path\nPath(" + repr(str(marker)) + ").write_text('executed')\nraise RuntimeError('changed source')\n"
        (source_dir / "literature_store.py").write_text(replacement)
        for deleted in (False, True):
            if deleted:
                for name in installer.SOURCES:
                    (source_dir / name).unlink()
            with self.subTest(deleted=deleted):
                plan, content = installer.make_plan(self.home, self.root, self.config, self.bundle, captured_runtime)
                self.assertEqual(plan, self.plan)
                self.assertEqual(content, self.content)
                self.assertFalse(marker.exists())
                self.assertFalse(self.root.exists())
        with mock.patch.object(installer, "launchctl", side_effect=self.launchd):
            prepared = installer.install(self.plan, self.content, self.bundle, captured_runtime, os.getuid(), prepare=True)
        self.assertEqual(prepared["action"], "prepared")
        self.assertFalse(marker.exists())
        self.assertEqual((Path(self.plan["release"]) / "literature_store.py").read_bytes(), self.bundle["literature_store.py"])

    def test_cli_never_echoes_provider_exception_contents(self):
        with mock.patch.object(installer, "build_plan", side_effect=RuntimeError(SENTINEL)), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as error:
            self.assertEqual(installer.main(["--config", str(self.input)]), 1)
        self.assertNotIn(SENTINEL, error.getvalue())
        self.assertNotIn("Traceback", error.getvalue())


if __name__ == "__main__":
    unittest.main()
