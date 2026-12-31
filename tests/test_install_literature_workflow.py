"""Synthetic workflow installation, preservation and refusal tests, 2026-11-30.

Inputs are independently authored temporary instructions, synthetic credentials
and pinned local source. No cloud, real user files, VPN or launchd operations.
"""

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SPEC = importlib.util.spec_from_file_location("workflow_installer_test", SCRIPTS / "install_literature_workflow.py")
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)
STORE_SPEC = importlib.util.spec_from_file_location("workflow_installer_store", SCRIPTS / "literature_store.py")
store_module = importlib.util.module_from_spec(STORE_SPEC)
STORE_SPEC.loader.exec_module(store_module)
SENTINEL = "synthetic-token-placeholder"


class WorkflowInstallerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name).resolve()
        self.base.chmod(0o700)
        self.addCleanup(self.cleanup)
        self.home = self.base / "example-home"
        self.home.mkdir(mode=0o700)
        self.root = self.home / "workflow-installation"
        self.store = self.home / "source-store"
        store_module.Store(self.store).init()
        self.auth = self.home / "authentication"
        self.auth.mkdir(mode=0o700)
        self.oauth = self.auth / "rclone.conf"
        self.oauth.write_text('[literature-drive]\ntype = drive\nroot_folder_id = syntheticFolder123\n'
                              'token = {"access_token":"' + SENTINEL + '","token_type":"Bearer"}\n')
        self.oauth.chmod(0o600)
        self.binary = self.home / "synthetic-rclone"
        self.binary.write_bytes(b"#!/bin/sh\nexit 99\n")
        self.binary.chmod(0o500)
        self.drive = self.home / "drive-installation"
        self.drive.mkdir(mode=0o700)
        drive_bundle = {name: (SCRIPTS / name).read_bytes()
                        for name in ("literature_drive_transfer.py", "literature_store.py")}
        self.drive_hashes = {name: installer.digest(raw) for name, raw in drive_bundle.items()}
        release_hash = installer.digest(json.dumps(self.drive_hashes, sort_keys=True).encode())
        self.drive_release = self.drive / release_hash
        self.drive_release.mkdir(mode=0o700)
        for name, raw in drive_bundle.items():
            path = self.drive_release / name
            path.write_bytes(raw)
            path.chmod(0o444)
        self.drive_release.chmod(0o500)
        self.drive_config = self.drive / "config.json"
        self.drive_config.write_bytes(installer.encoded({
            "schema_version": 1, "role": "cache", "node": "example-worker", "hub": "example-hub", "peers": [],
            "root": str(self.store), "release": str(self.drive_release),
            "rclone_binary": str(self.binary), "rclone_sha256": installer.digest(self.binary.read_bytes()),
            "rclone_config": str(self.oauth), "remote": "literature-drive", "folder_id": "syntheticFolder123"}))
        self.drive_config.chmod(0o600)
        self.instructions = self.home / "instructions"
        self.instructions.mkdir(mode=0o700)
        self.context = self.instructions / "AGENTS.md"
        self.original = (b"# Synthetic instructions\r\n\r\n<!-- common-agreements:begin -->\r\n"
                         b"Preserve this common rule.\r\n<!-- common-agreements:end -->\r\n"
                         b"\r\nLocal workflow guidance without a trailing newline.")
        self.context.write_bytes(self.original)
        self.context.chmod(0o644)
        self.skill_parent = self.home / "example-skills"
        self.skill_parent.mkdir(mode=0o700)
        self.skill = self.skill_parent / "shared-literature"
        self.candidate = {"schema_version": 1, "drive_config": str(self.drive_config),
                          "drive_config_sha256": installer.digest(self.drive_config.read_bytes()),
                          "drive_release": str(self.drive_release), "drive_source_sha256": self.drive_hashes,
                          "context_files": [str(self.context)], "skill_directories": [str(self.skill)]}
        self.input = self.home / "candidate.json"
        self.write_candidate()
        self.source_repo = self.home / "reviewed-source"
        self.source = self.source_repo / "scripts"
        self.source.mkdir(parents=True, mode=0o700)
        (self.source / "literature_workflow.py").write_bytes((SCRIPTS / "literature_workflow.py").read_bytes())
        (self.source_repo / "docs").mkdir()
        (self.source_repo / "docs/literature-workflow-context.md").write_bytes(
            b"Use `{{launcher}}` for selected research files. Read `{{skill_path}}`.\n")
        skill_source = self.source_repo / ".agents/skills/shared-literature"
        (skill_source / "references").mkdir(parents=True)
        (skill_source / "SKILL.md").write_bytes(b"---\nname: shared-literature\n---\nSynthetic usage.\n")
        (skill_source / "references/artifact-provenance.md").write_bytes(b"Synthetic artifact metadata instructions.\n")
        self.plan, self.package, self.runtime = self.build()

    def cleanup(self):
        for path in self.base.rglob("*"):
            if path.is_dir() and not path.is_symlink():
                path.chmod(0o700)
        self.temporary.cleanup()

    def write_candidate(self):
        self.input.write_bytes(installer.encoded(self.candidate))
        self.input.chmod(0o600)

    def build(self):
        return installer.build_plan(self.input, self.root, self.home, self.source)

    def prepare(self):
        return installer.install(self.plan, self.package, self.runtime, prepare=True)

    def apply(self):
        return installer.install(self.plan, self.package, self.runtime)

    def prepared_status(self):
        return subprocess.run(["/usr/bin/python3", "-E", "-s", "-B",
                               self.plan["release"] + "/literature_workflow.py", "--config",
                               self.plan["config_path"], "status"],
                              env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
                              capture_output=True, text=True, timeout=20)

    def preview(self, *arguments):
        return subprocess.run([self.plan["preview_launcher"], *map(str, arguments)],
                              env={"PATH": "/nonexistent", "PYTHONPATH": "/nonexistent"},
                              capture_output=True, text=True, timeout=20)

    def test_one_preview_canary_ingests_gets_and_matches_activated_launcher(self):
        prepared = self.prepare()
        preview = Path(prepared["preview_launcher"])
        stable = Path(self.plan["launcher"])
        self.assertEqual(preview.read_bytes(), self.package["outputs"][stable][0])
        self.assertEqual(preview.stat().st_mode & 0o777, 0o700)
        self.assertEqual(installer.digest(preview.read_bytes()), prepared["preview_sha256"])
        self.assertFalse(stable.exists())
        self.assertFalse(self.skill.exists())
        self.assertEqual(self.context.read_bytes(), self.original)
        source = self.home / "validated-synthetic.txt"
        payload = b"One independently authored synthetic publication abstract.\n"
        source.write_bytes(payload)
        imported = self.preview("ingest", source, "--id", "doi:10.1234/workflow-canary", "--kind", "abstract",
                                "--media-type", "text/plain", "--rights", "open-access", "--defer")
        self.assertEqual(imported.returncode, 2, imported.stderr)
        result = json.loads(imported.stdout)
        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["reason"], "deferred")
        self.assertEqual(Path(result["local_path"]).read_bytes(), payload)
        self.assertEqual(source.read_bytes(), payload)
        fetched = self.preview("get", "--id", "doi:10.1234/workflow-canary", "--kind", "abstract",
                               "--sha256", installer.digest(payload))
        self.assertEqual(fetched.returncode, 0, fetched.stderr)
        self.assertEqual(json.loads(fetched.stdout)["scope"], "local-cache")
        self.assertEqual(Path(json.loads(fetched.stdout)["local_path"]).read_bytes(), payload)
        self.apply()
        self.assertEqual(stable.read_bytes(), preview.read_bytes())
        self.assertEqual(stable.stat().st_mode & 0o777, preview.stat().st_mode & 0o777)
        self.assertEqual(json.loads((self.root / "installation.json").read_bytes())["preview_sha256"], installer.digest(stable.read_bytes()))

    def test_held_launcher_preserves_local_import_and_refuses_every_sync(self):
        original = self.plan["preview_sha256"]
        self.candidate["hold_publication"] = True
        self.write_candidate()
        self.plan, self.package, self.runtime = self.build()
        self.assertTrue(self.plan["hold_publication"])
        self.assertNotEqual(original, self.plan["preview_sha256"])
        self.prepare()
        self.assertTrue(json.loads(self.preview("status").stdout)["hold_publication"])
        source = self.home / "synthetic.txt"
        source.write_bytes(b"Synthetic local text")
        args = ("--id", "doi:10.1234/example", "--kind", "abstract")
        imported = self.preview("ingest", source, *args, "--media-type", "text/plain", "--rights", "unknown")
        self.assertEqual(imported.returncode, 2, imported.stderr)
        result = json.loads(imported.stdout)
        self.assertEqual((result["status"], result["reason"]), ("pending", "deferred"))
        self.assertEqual(Path(result["local_path"]).read_bytes(), source.read_bytes())
        for extra in ((), ("--record-sha256", result["record_sha256"])):
            sync = self.preview("sync", *extra)
            self.assertEqual(sync.returncode, 1)
            self.assertIn("publication held", sync.stderr)
        self.assertFalse((self.store / ".drive-transfer").exists())
        fetched = self.preview("get", *args)
        self.assertEqual(fetched.returncode, 0, fetched.stderr)
        self.assertEqual(json.loads(fetched.stdout)["scope"], "local-cache")
        self.apply()
        self.assertEqual(Path(self.plan["launcher"]).read_bytes(), Path(self.plan["preview_launcher"]).read_bytes())
        del self.candidate["hold_publication"]
        self.write_candidate()
        with self.assertRaisesRegex(ValueError, "explicitly retain"):
            self.build()
        self.candidate["hold_publication"] = False
        self.write_candidate()
        released, _, _ = self.build()
        self.assertEqual(released["preview_sha256"], original)

    def test_hold_refuses_ambiguous_settings(self):
        for value in (0, 1, "true", None):
            self.candidate["hold_publication"] = value
            self.write_candidate()
            with self.assertRaisesRegex(ValueError, "publication hold"):
                self.build()

    def test_activation_refuses_missing_changed_or_nonmatching_preview(self):
        self.prepare()
        preview = Path(self.plan["preview_launcher"])
        original = preview.read_bytes()
        preview.unlink()
        with self.assertRaisesRegex(RuntimeError, "Prepare this exact"):
            self.apply()
        preview.write_bytes(original + b"# unexpected mutation\n")
        preview.chmod(0o700)
        with self.assertRaisesRegex(ValueError, "preview launcher"):
            self.apply()
        preview.write_bytes(original)
        preview.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "preview launcher"):
            self.apply()
        self.assertFalse(Path(self.plan["launcher"]).exists())
        self.assertEqual(self.context.read_bytes(), self.original)

    def test_one_synthetic_canary_prepare_status_apply_and_launcher(self):
        store_before = {str(path): path.stat().st_mtime_ns for path in self.store.rglob("*")}
        oauth_before = self.oauth.read_bytes()
        drive_before = self.drive_config.read_bytes()
        prepared = self.prepare()
        self.assertEqual(prepared["action"], "prepared")
        self.assertFalse(Path(self.plan["launcher"]).exists())
        self.assertFalse(self.skill.exists())
        self.assertEqual(self.context.read_bytes(), self.original)
        result = self.prepared_status()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(json.loads(result.stdout)["network_used"])
        receipt = self.apply()
        self.assertEqual(receipt["action"], "installed")
        result = subprocess.run([self.plan["launcher"], "status"],
                                env={"PATH": "/nonexistent", "PYTHONPATH": "/nonexistent"},
                                text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(json.loads(result.stdout)["network_used"])
        self.assertEqual(self.oauth.read_bytes(), oauth_before)
        self.assertEqual(self.drive_config.read_bytes(), drive_before)
        self.assertEqual(store_before, {str(path): path.stat().st_mtime_ns for path in self.store.rglob("*")})
        self.assertEqual(Path(receipt["backups"][str(self.context)]).read_bytes(), self.original)
        self.assertTrue(self.context.read_bytes().startswith(self.original))
        self.assertEqual(self.context.stat().st_mode & 0o777, 0o644)
        release = Path(self.plan["release"])
        self.assertEqual(release.stat().st_mode & 0o777, 0o500)
        self.assertEqual({path.name for path in release.iterdir()}, set(installer.FILES))
        for name, raw in self.package["bundle"].items():
            self.assertEqual((release / name).read_bytes(), raw)
            self.assertEqual((release / name).stat().st_mode & 0o777, 0o444)
        self.assertEqual((self.skill / "references/artifact-provenance.md").read_bytes(), self.package["bundle"]["artifact-provenance.md"])
        self.assertEqual(Path(self.plan["config_path"]).stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads((self.root / "installation.json").read_bytes()), receipt)
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(SENTINEL.encode(), path.read_bytes())
                self.assertNotIn(hashlib.sha256(oauth_before).hexdigest().encode(), path.read_bytes())

    def test_plan_is_read_only_and_explicit(self):
        self.assertFalse(self.root.exists())
        self.assertFalse(self.skill.exists())
        self.assertEqual(self.context.read_bytes(), self.original)
        self.assertFalse(self.plan["cloud_access_performed"])
        self.assertEqual(len(self.plan["targets"]), 4)
        self.assertIn(b"exec /usr/bin/env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin /usr/bin/python3 -E -s -B", self.package["outputs"][Path(self.plan["launcher"])][0])

    def test_plan_rejects_installation_and_skill_overlap_without_writes(self):
        before = {str(path): path.stat().st_mtime_ns for path in self.home.rglob("*")}
        for root in (self.skill / "runtime", self.skill, self.skill_parent):
            with self.subTest(root=root), self.assertRaisesRegex(ValueError, "disjoint"):
                installer.build_plan(self.input, root, self.home, self.source)
        self.assertEqual(before, {str(path): path.stat().st_mtime_ns for path in self.home.rglob("*")})
        self.assertFalse(self.root.exists())
        self.assertFalse(self.skill.exists())
        self.assertFalse(Path(self.plan["launcher"]).exists())
        self.assertEqual(self.context.read_bytes(), self.original)

    def test_apply_requires_matching_preparation_and_target_snapshot(self):
        with self.assertRaisesRegex(RuntimeError, "Prepare this exact"):
            self.apply()
        self.assertFalse(self.root.exists())
        self.prepare()
        self.context.write_bytes(self.original + b"\nA concurrent new instruction.\n")
        with self.assertRaisesRegex(RuntimeError, "captured inputs"):
            self.apply()
        plan, package, runtime = self.build()
        with self.assertRaisesRegex(RuntimeError, "Prepare this exact"):
            installer.install(plan, package, runtime)
        self.assertFalse(Path(self.plan["launcher"]).exists())

    def test_unknown_launcher_or_skill_content_is_refused(self):
        launcher = Path(self.plan["launcher"])
        launcher.parent.mkdir(parents=True)
        launcher.write_bytes(b"#!/bin/sh\nexit 7\n")
        launcher.chmod(0o700)
        with self.assertRaisesRegex(ValueError, "not owned"):
            self.build()
        launcher.unlink()
        (self.skill / "references").mkdir(parents=True)
        (self.skill / "SKILL.md").write_bytes(b"Unknown existing skill body.\n")
        (self.skill / "references/artifact-provenance.md").write_bytes(b"Unknown provenance.\n")
        with self.assertRaisesRegex(ValueError, "not owned"):
            self.build()
        self.assertFalse(self.root.exists())

    def test_unknown_extra_skill_files_and_symlink_targets_are_refused(self):
        self.skill.mkdir()
        (self.skill / "unrelated.md").write_bytes(b"Retain this file.")
        with self.assertRaisesRegex(ValueError, "unexpected content"):
            self.build()
        self.assertEqual((self.skill / "unrelated.md").read_bytes(), b"Retain this file.")
        self.candidate["skill_directories"] = [str(self.skill_parent / "alias" / "shared-literature")]
        (self.skill_parent / "alias").symlink_to(self.instructions, target_is_directory=True)
        self.write_candidate()
        with self.assertRaises(ValueError):
            self.build()

    def test_common_block_and_surrounding_bytes_are_preserved(self):
        payload = b"Use an updated selected-source workflow.\n"
        existing = self.original + b"\n" + installer.BEGIN + b"\nold\n" + installer.END + b"\r\nSuffix.\x20\r\n"
        updated = installer.managed_context(existing, payload)
        self.assertEqual(updated[:updated.index(installer.BEGIN)], existing[:existing.index(installer.BEGIN)])
        self.assertEqual(updated[updated.index(installer.END) + len(installer.END):], existing[existing.index(installer.END) + len(installer.END):])
        for malformed in (installer.BEGIN + b"\nmissing end", installer.END + installer.BEGIN,
                          existing + installer.BEGIN, installer.COMMON_BEGIN + installer.BEGIN + installer.END + installer.COMMON_END):
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                installer.managed_context(malformed, payload)

    def test_preparation_uses_captured_sources_after_originals_are_changed(self):
        marker = self.home / "unexpected-execution"
        (self.source / "literature_workflow.py").write_text("from pathlib import Path\nPath(" + repr(str(marker)) + ").write_text('bad')\n")
        (self.source_repo / "docs/literature-workflow-context.md").unlink()
        self.prepare()
        self.assertFalse(marker.exists())
        self.assertEqual(Path(self.plan["release"]).joinpath("literature_workflow.py").read_bytes(), self.package["bundle"]["literature_workflow.py"])
        result = self.prepared_status()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(marker.exists())

    def test_new_prepare_keeps_active_command_and_binding_unchanged(self):
        self.prepare()
        self.apply()
        launcher = Path(self.plan["launcher"])
        old_launcher, old_binding = launcher.read_bytes(), Path(self.plan["config_path"]).read_bytes()
        source = self.source / "literature_workflow.py"
        source.write_bytes(source.read_bytes() + b"\n# Synthetic reviewed revision.\n")
        plan, package, runtime = self.build()
        self.assertNotEqual(plan["release"], self.plan["release"])
        installer.install(plan, package, runtime, prepare=True)
        self.assertEqual(launcher.read_bytes(), old_launcher)
        self.assertEqual(Path(self.plan["config_path"]).read_bytes(), old_binding)
        self.assertEqual(self.context.read_bytes(), self.package["outputs"][self.context][0])
        receipt = installer.install(plan, package, runtime)
        self.assertEqual(Path(receipt["backups"][str(launcher)]).read_bytes(), old_launcher)
        self.assertEqual(launcher.read_bytes(), package["outputs"][launcher][0])

    def test_owned_skill_and_context_updates_have_adjacent_backups(self):
        self.prepare()
        self.apply()
        old_skill = (self.skill / "SKILL.md").read_bytes()
        old_context = self.context.read_bytes()
        source_skill = self.source_repo / ".agents/skills/shared-literature/SKILL.md"
        source_skill.write_bytes(old_skill + b"Reviewed additional synthetic instruction.\n")
        source_context = self.source_repo / "docs/literature-workflow-context.md"
        source_context.write_bytes(source_context.read_bytes() + b"A revised workflow sentence.\n")
        plan, package, runtime = self.build()
        installer.install(plan, package, runtime, prepare=True)
        receipt = installer.install(plan, package, runtime)
        for path, previous in ((self.context, old_context), (self.skill / "SKILL.md", old_skill)):
            backup = Path(receipt["backups"][str(path)])
            self.assertEqual(backup.parent, path.parent)
            self.assertEqual(backup.read_bytes(), previous)
        self.assertEqual(self.context.read_bytes().split(installer.BEGIN)[0], old_context.split(installer.BEGIN)[0])

    def test_repeated_skill_upgrades_recognize_only_recorded_intact_backups(self):
        self.prepare()
        self.apply()
        source_skill = self.source_repo / ".agents/skills/shared-literature/SKILL.md"
        for revision in (b"Synthetic revision two.\n", b"Synthetic revision three.\n"):
            source_skill.write_bytes(source_skill.read_bytes() + revision)
            plan, package, runtime = self.build()
            installer.install(plan, package, runtime, prepare=True)
            receipt = installer.install(plan, package, runtime)
            check, captured, module = self.build()
            self.assertEqual(installer.install(check, captured, module)["action"], "unchanged")
        saved = list(self.skill.glob("SKILL.md.bak-literature-workflow-*"))
        self.assertEqual(len(saved), 2)
        for path in saved:
            self.assertEqual(installer.snapshot(path)[0], receipt["backup_states"][str(path)])
        saved[0].chmod(0o600)
        saved[0].write_bytes(b"Unexpected backup modification.\n")
        saved[0].chmod(0o444)
        with self.assertRaisesRegex(ValueError, "Retained backup"):
            self.build()

    def test_drive_config_or_release_drift_is_refused_before_writes(self):
        self.drive_config.write_bytes(self.drive_config.read_bytes() + b" ")
        with self.assertRaises(Exception):
            self.prepare()
        self.assertFalse(self.root.exists())

    def test_input_modes_target_aliases_and_protected_paths_are_refused(self):
        self.input.chmod(0o644)
        with self.assertRaises(ValueError):
            self.build()
        self.input.chmod(0o600)
        self.candidate["context_files"].append(str(self.context))
        self.write_candidate()
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.build()
        self.candidate["context_files"] = [str(self.base / "AGENTS.md")]
        self.write_candidate()
        with self.assertRaisesRegex(ValueError, "inside"):
            self.build()
        self.assertFalse(self.root.exists())

    def test_altered_release_binding_or_preparation_is_refused(self):
        self.prepare()
        binding = Path(self.plan["config_path"])
        original = binding.read_bytes()
        binding.write_bytes(original + b" ")
        with self.assertRaisesRegex(ValueError, "Immutable binding"):
            self.apply()
        binding.write_bytes(original)
        prepared_path = self.root / "preparation.json"
        prepared = json.loads(prepared_path.read_bytes())
        prepared["binding"]["release_sha256"] = "0" * 64
        prepared_path.write_bytes(installer.encoded(prepared))
        with self.assertRaisesRegex(RuntimeError, "Prepare this exact"):
            self.apply()
        self.assertFalse(Path(self.plan["launcher"]).exists())

    def test_idempotent_reapply_and_mutable_oauth_do_not_rewrite(self):
        self.prepare()
        self.apply()
        before = {str(path): path.stat().st_mtime_ns for path in self.root.rglob("*")}
        self.oauth.write_text(self.oauth.read_text().replace(SENTINEL, "synthetic-refreshed-token"))
        plan, package, runtime = self.build()
        self.assertEqual(installer.install(plan, package, runtime)["action"], "unchanged")
        self.assertEqual(before, {str(path): path.stat().st_mtime_ns for path in self.root.rglob("*")})

    def test_partial_apply_preserves_backups_and_a_rollback_journal(self):
        self.prepare()
        original_replace = installer.atomic_replace
        def fail_context(path, content, mode, expected):
            if path == self.context:
                raise OSError("Synthetic write interruption")
            return original_replace(path, content, mode, expected)
        with mock.patch.object(installer, "atomic_replace", side_effect=fail_context):
            with self.assertRaisesRegex(OSError, "interruption"):
                self.apply()
        journals = list((self.root / "receipts").glob("*.json"))
        self.assertEqual(len(journals), 1)
        receipt = json.loads(journals[0].read_bytes())
        self.assertEqual(receipt["action"], "applying")
        self.assertEqual(Path(receipt["backups"][str(self.context)]).read_bytes(), self.original)
        self.assertEqual(self.context.read_bytes(), self.original)
        self.assertFalse((self.root / "installation.json").exists())

    def test_cli_failure_is_sanitized(self):
        with mock.patch.object(installer, "build_plan", side_effect=ValueError(SENTINEL)), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as output:
            self.assertEqual(installer.main(["--config", str(self.input)]), 1)
        self.assertNotIn(SENTINEL, output.getvalue())


if __name__ == "__main__":
    unittest.main()
