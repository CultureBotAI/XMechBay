"""Synthetic installer persistence and refusal tests; no launchd calls (2026-11-29)."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "install_literature_sync.py"
SPEC = importlib.util.spec_from_file_location("literature_installer_under_test", SCRIPT)
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)


class FakeLaunchd:
    """Only the documented print/bootstrap exchange, with retained job identity."""
    def __init__(self, plan):
        self.plan, self.loaded, self.calls = plan, False, []

    def __call__(self, *args, required=True):
        self.calls.append(args)
        if args[0] == "bootstrap":
            self.loaded = True
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[0] != "print":
            raise AssertionError("Unexpected launchctl mutation")
        if len(args[1].split("/")) == 2:
            return subprocess.CompletedProcess(args, 0, "GUI domain", "")
        if not self.loaded:
            return subprocess.CompletedProcess(args, 113, "", 'Could not find service "' + installer.LABEL + '"')
        text = "path = " + self.plan["plist_path"] + "\narguments = {\n"
        text += "\n".join(self.plan["plist"]["ProgramArguments"]) + "\n}\n"
        return subprocess.CompletedProcess(args, 0, text, "")


class LiteratureInstallerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        # macOS /var is a symlink: the installer intentionally requires real paths.
        self.base = Path(self.temporary.name).resolve()
        self.addCleanup(self.cleanup)
        self.home = self.base / "home"
        self.home.mkdir(mode=0o700)
        self.root = self.home / "installation"
        self.data = self.home / "Literature"
        self.input = self.home / "candidate.json"
        self.config = {"schema_version": 1, "role": "hub", "root": str(self.data), "hub": None, "peers": []}
        self.input.write_text(json.dumps(self.config))
        self.input.chmod(0o600)
        self.plan, self.config_bytes, self.bundle, self.store_class = installer.build_plan(
            self.input, self.root, self.home)
        self.launchd = FakeLaunchd(self.plan)

    def cleanup(self):
        # The installer never deletes releases; tests only retire their own fixture.
        if self.root.exists():
            for path in self.root.glob("releases/*"):
                if path.is_dir() and not path.is_symlink():
                    path.chmod(0o700)
        self.temporary.cleanup()

    def install(self, plan=None, config_bytes=None, bundle=None, store_class=None):
        with mock.patch.object(installer, "launchctl", side_effect=self.launchd):
            return installer.install(plan or self.plan, config_bytes or self.config_bytes,
                                     bundle or self.bundle, store_class or self.store_class, os.getuid())

    def test_default_plan_has_no_files_or_launchctl_side_effects(self):
        with mock.patch.object(installer.Path, "home", return_value=self.home), \
                mock.patch.object(installer, "launchctl") as launch, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            result = installer.main(["--config", str(self.input), "--root", str(self.root)])
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output.getvalue())["action"], "plan")
        launch.assert_not_called()
        self.assertFalse(self.root.exists())
        self.assertFalse(self.data.exists())
        self.assertFalse((self.home / "Library").exists())
        plist = self.plan["plist"]
        self.assertEqual(plist["ProgramArguments"], ["/usr/bin/python3", "-B",
            self.plan["release"] + "/literature_sync.py", "--config", self.plan["config_path"], "sync"])
        self.assertTrue(plist["RunAtLoad"])
        self.assertEqual(plist["StartInterval"], 900)
        self.assertEqual(plist["Umask"], 0o077)
        self.assertNotIn("KeepAlive", plist)

    def test_install_persists_exact_release_private_config_and_verified_receipt(self):
        result = self.install()
        self.assertEqual(result["action"], "installed")
        self.assertTrue(result["loaded"])
        self.assertEqual(Path(self.plan["config_path"]).read_bytes(), self.config_bytes)
        self.assertEqual(plistlib.loads(Path(self.plan["plist_path"]).read_bytes()), self.plan["plist"])
        self.assertEqual(json.loads((self.root / "installation.json").read_bytes()), result)
        for directory in (self.data, self.root, self.root / "releases", self.root / "logs"):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertTrue((self.data / "objects" / "sha256").is_dir())
        for path in (Path(self.plan["config_path"]), Path(self.plan["plist_path"]), self.root / "installation.json"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(Path(self.plan["release"]).stat().st_mode & 0o777, 0o500)
        for name, data in self.bundle.items():
            path = Path(self.plan["release"]) / name
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(path.stat().st_mode & 0o777, 0o444)
        self.assertEqual([args[0] for args in self.launchd.calls], ["print", "print", "bootstrap", "print"])

    def test_overlapping_roots_refuse_plan_and_apply_without_side_effects(self):
        # Include an existing catalog: this was the concrete poisoning case.
        self.store_class(self.data).init()
        before = {str(p): (p.stat().st_ino, p.stat().st_mtime_ns)
                  for p in self.home.rglob("*")}
        pairs = ((self.data, self.data),
                 (self.data / "records", self.data),
                 (self.root, self.root / "data"),
                 (self.data / "records" / "..", self.data))
        for root, data in pairs:
            with self.subTest(root=root, data=data):
                config = dict(self.config, root=str(data))
                with mock.patch.object(installer, "launchctl") as launch, \
                        self.assertRaisesRegex(ValueError, "disjoint"):
                    installer.make_plan(self.home, root, config, self.bundle)
                launch.assert_not_called()
                # Even a stale/manually supplied plan must fail before launchd
                # or Store.init; normal CLI plans already reject this layout.
                plan = dict(self.plan, root=str(root), store=str(data))
                store = mock.Mock(side_effect=self.store_class)
                with self.assertRaisesRegex(ValueError, "disjoint"):
                    self.install(plan=plan, store_class=store)
                store.assert_not_called()
                self.assertEqual(self.launchd.calls, [])
                self.assertEqual(before, {str(p): (p.stat().st_ino, p.stat().st_mtime_ns)
                                          for p in self.home.rglob("*")})
        self.assertEqual(self.store_class(self.data).records(), {})

    def test_default_installation_root_is_disjoint_and_planning_is_read_only(self):
        with mock.patch.object(installer.Path, "home", return_value=self.home), \
                mock.patch.object(installer, "launchctl") as launch, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            result = installer.main(["--config", str(self.input)])
        self.assertEqual(result, 0)
        plan = json.loads(output.getvalue())
        self.assertEqual(plan["root"], str(self.home / ".local/share/xmechbay/literature-sync"))
        launch.assert_not_called()
        self.assertFalse((self.home / ".local").exists())
        self.assertFalse(self.data.exists())

    def assert_alias_roots_refused_without_side_effects(self, root, data):
        before = {str(p): (p.stat().st_ino, p.stat().st_mtime_ns)
                  for p in self.home.rglob("*")}
        with mock.patch.object(installer, "launchctl") as launch, \
                self.assertRaisesRegex(ValueError, "disjoint"):
            installer.make_plan(self.home, root, dict(self.config, root=str(data)), self.bundle)
        launch.assert_not_called()
        plan = dict(self.plan, root=str(root), store=str(data))
        store = mock.Mock(side_effect=self.store_class)
        with self.assertRaisesRegex(ValueError, "disjoint"):
            self.install(plan=plan, store_class=store)
        store.assert_not_called()
        self.assertEqual(self.launchd.calls, [])
        self.assertEqual(before, {str(p): (p.stat().st_ino, p.stat().st_mtime_ns)
                                  for p in self.home.rglob("*")})

    def test_case_aliases_refuse_before_creation_and_for_existing_catalog(self):
        for existing in (False, True):
            if existing:
                self.store_class(self.data).init()
            for root, data in ((self.home / "literature/records", self.data),
                               (self.home / "LITERATURE", self.data),
                               (self.home / "literature", self.data / "nested")):
                with self.subTest(existing=existing, root=root, data=data):
                    self.assert_alias_roots_refused_without_side_effects(root, data)

    def test_unicode_normalization_and_casefold_aliases_refuse_before_creation(self):
        for root, data in ((self.home / "Cafe\u0301/records", self.home / "Caf\u00e9"),
                           (self.home / "CAF\u00c9", self.home / "cafe\u0301/nested"),
                           (self.home / "STRASSE/records", self.home / "Stra\u00dfe")):
            with self.subTest(root=root, data=data):
                self.assert_alias_roots_refused_without_side_effects(root, data)

    def test_existing_filesystem_identity_aliases_refuse_in_both_directions(self):
        self.store_class(self.data).init()
        alias = self.home / "unrelated-volume-alias"
        alias.mkdir(mode=0o700)
        original_lstat = Path.lstat
        # Model a filesystem alias using the real target's device/inode; no
        # mount or symlink is created, and all other filesystem reads are real.
        def aliased_lstat(path):
            return original_lstat(self.data if path == alias else path)
        with mock.patch.object(Path, "lstat", aliased_lstat):
            for root, data in ((alias, self.data),
                               (alias / "records", self.data),
                               (self.data, alias / "nested"),
                               (alias / "NewStore/records", self.data / "NewStore"),
                               (self.data / "NewStore", alias / "newstore/nested")):
                with self.subTest(root=root, data=data):
                    self.assert_alias_roots_refused_without_side_effects(root, data)
            # Shared/aliased parents alone are normal; distinct relative
            # sibling suffixes must remain usable without creating either root.
            root, data = alias / "SeparateInstall", self.data / "NewStore"
            plan, _ = installer.make_plan(self.home, root, dict(self.config, root=str(data)), self.bundle)
            self.assertEqual(plan["root"], str(root))
            self.assertFalse(root.exists())
            self.assertFalse(data.exists())

    def test_plan_rejects_symlinked_existing_parent_before_creation(self):
        target = self.home / "real-parent"
        target.mkdir(mode=0o700)
        alias = self.home / "alias-parent"
        alias.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "ancestor"):
            installer.make_plan(self.home, alias / "installation", self.config, self.bundle)
        config = dict(self.config, root=str(alias / "data"))
        with self.assertRaisesRegex(ValueError, "ancestor"):
            installer.make_plan(self.home, self.root, config, self.bundle)
        self.assertEqual(list(target.iterdir()), [])
        self.assertFalse(self.root.exists())

    def test_identical_loaded_reapply_changes_nothing(self):
        self.install()
        before = {p: p.stat().st_mtime_ns for p in self.root.rglob("*")}
        store = mock.Mock(side_effect=self.store_class)
        self.launchd.calls.clear()
        self.assertEqual(self.install(store_class=store)["action"], "unchanged")
        store.assert_not_called()
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.root.rglob("*")})
        self.assertEqual([x[0] for x in self.launchd.calls], ["print", "print"])

    def test_loaded_update_refuses_before_store_or_file_changes(self):
        self.install()
        before = Path(self.plan["config_path"]).read_bytes()
        changed = json.loads(self.config_bytes)
        changed["timeout_seconds"] = 30
        plan, config_bytes = installer.make_plan(self.home, self.root, changed, self.bundle, 300)
        store = mock.Mock(side_effect=self.store_class)
        with self.assertRaisesRegex(RuntimeError, "Loaded job differs"):
            self.install(plan, config_bytes, store_class=store)
        store.assert_not_called()
        self.assertEqual(Path(self.plan["config_path"]).read_bytes(), before)
        self.assertEqual(list(self.root.glob("*.bak-*")), [])

    def test_unloaded_update_keeps_adjacent_exact_config_and_plist_backups(self):
        self.install()
        original = {Path(self.plan[k]): Path(self.plan[k]).read_bytes() for k in ("config_path", "plist_path")}
        self.launchd.loaded = False
        changed = json.loads(self.config_bytes)
        changed["timeout_seconds"] = 30
        plan, config_bytes = installer.make_plan(self.home, self.root, changed, self.bundle, 300)
        self.launchd.plan = plan
        result = self.install(plan, config_bytes)
        self.assertEqual(len(result["backups"]), 2)
        for path, content in original.items():
            backups = list(path.parent.glob(path.name + ".bak-literature-sync-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), content)
            self.assertEqual(backups[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads((self.root / "installation.json").read_bytes()), result)

    def test_ambiguous_job_query_failure_is_not_absence(self):
        def query(*args, required=True):
            return subprocess.CompletedProcess(args, 0 if required else 1, "", "permission denied")
        with mock.patch.object(installer, "launchctl", side_effect=query), \
                self.assertRaisesRegex(RuntimeError, "establish"):
            installer.install(self.plan, self.config_bytes, self.bundle, self.store_class, os.getuid())
        self.assertFalse(self.root.exists())
        self.assertFalse(self.data.exists())

    def test_loaded_unowned_label_is_not_replaced(self):
        self.launchd.loaded = True
        with self.assertRaisesRegex(RuntimeError, "Loaded job differs"):
            self.install()
        self.assertFalse(self.root.exists())
        self.assertFalse(self.data.exists())

    def test_foreign_plist_refused_without_launchctl_or_store_init(self):
        path = Path(self.plan["plist_path"])
        path.parent.mkdir(parents=True)
        path.write_bytes(plistlib.dumps({"Label": installer.LABEL, "ProgramArguments": ["/usr/bin/true"]}))
        path.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "not owned"):
            self.install()
        self.assertEqual(self.launchd.calls, [])
        self.assertFalse(self.data.exists())

    def test_modified_immutable_release_refused_before_launchctl(self):
        self.install()
        path = Path(self.plan["release"]) / "literature_sync.py"
        path.chmod(0o600)
        path.write_bytes(b"# changed source\n")
        path.chmod(0o444)
        self.launchd.calls.clear()
        with self.assertRaisesRegex(ValueError, "release bytes"):
            self.install()
        self.assertEqual(self.launchd.calls, [])

    def test_symlink_ancestor_and_nonprivate_store_refuse_without_writes(self):
        target = self.home / "other"
        target.mkdir(mode=0o700)
        self.root.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "ancestor|ordinary"):
            self.install()
        self.assertEqual(list(target.iterdir()), [])
        self.root.unlink()  # Retire only this test's synthetic link.
        self.data.mkdir(mode=0o755)
        self.data.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "0700"):
            self.install()
        self.assertFalse(self.root.exists())
        self.assertEqual(list(self.data.iterdir()), [])

    def test_unsafe_existing_log_is_detected_before_any_mutation(self):
        (self.root / "logs").mkdir(parents=True, mode=0o700)
        self.root.chmod(0o700)
        (self.root / "logs" / "stdout.log").symlink_to(self.input)
        with self.assertRaises(ValueError):
            self.install()
        self.assertFalse(self.data.exists())
        self.assertFalse(Path(self.plan["config_path"]).exists())
        self.assertEqual(self.launchd.calls, [])

    def test_failed_bootstrap_retains_files_but_does_not_claim_success(self):
        launch = self.launchd
        def failing(*args, required=True):
            if args[0] == "bootstrap":
                raise RuntimeError("synthetic bootstrap failure")
            return launch(*args, required=required)
        with mock.patch.object(installer, "launchctl", side_effect=failing), \
                self.assertRaisesRegex(RuntimeError, "bootstrap failure"):
            installer.install(self.plan, self.config_bytes, self.bundle, self.store_class, os.getuid())
        self.assertEqual(Path(self.plan["config_path"]).read_bytes(), self.config_bytes)
        self.assertTrue(Path(self.plan["plist_path"]).is_file())
        self.assertTrue(installer.verify_release(self.plan, self.bundle))
        self.assertFalse((self.root / "installation.json").exists())

    def test_loaded_verification_rejects_wrong_runtime(self):
        result = subprocess.CompletedProcess([], 0, self.plan["plist_path"], "")
        with self.assertRaisesRegex(RuntimeError, "does not identify"):
            installer.verify_loaded(result, self.plan)

    def test_captured_source_not_replaced_source_or_bytecode_is_executed(self):
        source = self.base / "sources"
        source.mkdir()
        bundle = {"literature_store.py": b"class Store: pass\n",
                  "literature_sync.py": b"from literature_store import Store\nVALUE = 'captured'\n"}
        for name in installer.SOURCES:
            (source / name).write_text("raise AssertionError('replacement source executed')\n")
        (source / "__pycache__").mkdir()
        (source / "__pycache__" / "literature_sync.invalid.pyc").write_bytes(b"untrusted stale bytes")
        previous = sys.modules.get("literature_store")
        sync, store = installer.runtime_modules(bundle, source)
        self.assertEqual(sync.VALUE, "captured")
        self.assertIs(sync.Store, store.Store)
        self.assertIs(sys.modules.get("literature_store"), previous)

    def test_release_copies_captured_bytes_even_if_source_changes_later(self):
        # A plan holds immutable bytes. The apply path never reopens source paths.
        bundle = dict(self.bundle)
        bundle["literature_sync.py"] += b"\n# synthetic independent release\n"
        plan, config_bytes = installer.make_plan(self.home, self.root, json.loads(self.config_bytes), bundle)
        self.launchd.plan = plan
        self.assertNotEqual(plan["release"], self.plan["release"])
        self.install(plan, config_bytes, bundle)
        self.assertEqual((Path(plan["release"]) / "literature_sync.py").read_bytes(), bundle["literature_sync.py"])

    def test_interval_and_nonmac_apply_fail_without_artifacts(self):
        for interval in (0, 299, 86401, True):
            with self.assertRaises(ValueError):
                installer.make_plan(self.home, self.root, self.config, self.bundle, interval)
        with mock.patch.object(installer.sys, "platform", "synthetic"), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            installer.main(["--config", str(self.input), "--root", str(self.root), "--apply"])
        self.assertFalse(self.root.exists())


if __name__ == "__main__":
    unittest.main()
