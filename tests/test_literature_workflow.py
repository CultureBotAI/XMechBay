"""Synthetic pinned-workflow CLI, persistence and refusal tests, 2026-11-29.

Uses the existing subprocess Drive double; no accounts, providers or live stores.
"""

import hashlib
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from tests.test_literature_drive_transfer import FAKE_RCLONE


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


class LiteratureWorkflowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.base.chmod(0o700)
        self.workflow_release, _ = self.bundle({
            "literature_workflow.py": (SCRIPTS / "literature_workflow.py").read_bytes(),
            "shared-literature.SKILL.md": b"# Synthetic workflow skill\n",
            "literature-workflow-context.md": b"Synthetic workflow context.\n",
            "artifact-provenance.md": b"Synthetic provenance reference.\n"})
        self.drive_release, self.drive_hashes = self.bundle({
            name: (SCRIPTS / name).read_bytes()
            for name in ("literature_drive_transfer.py", "literature_store.py")})
        spec = importlib.util.spec_from_file_location("synthetic_workflow", self.workflow_release / "literature_workflow.py")
        self.workflow = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.workflow)
        self.binary = self.base / "rclone-synthetic"
        self.binary.write_text(FAKE_RCLONE)
        self.binary.chmod(0o500)
        self.cloud = self.base / "cloud"
        self.cloud.mkdir(mode=0o700)
        self.auth = self.base / "authentication"
        self.auth.mkdir(mode=0o700)
        self.oauth = self.auth / "rclone.conf"
        self.oauth.write_text("[literature-drive]\ntype = drive\nscope = drive\nroot_folder_id = synthetic-folder-id\ntoken = synthetic-token-placeholder\n")
        self.oauth.chmod(0o600)
        store_spec = importlib.util.spec_from_file_location("synthetic_workflow_store", self.drive_release / "literature_store.py")
        self.store_module = importlib.util.module_from_spec(store_spec)
        store_spec.loader.exec_module(self.store_module)
        self.configs, self.bindings, self.paths = {}, {}, {}
        for node, role in (("central", "hub"), ("worker", "cache"), ("other", "cache")):
            root = self.base / node
            self.store_module.Store(root).init()
            config = {"schema_version": 1, "role": role, "node": node,
                      "hub": None if role == "hub" else "central",
                      "peers": ["worker", "other"] if role == "hub" else [],
                      "root": str(root), "release": str(self.drive_release),
                      "rclone_binary": str(self.binary), "rclone_sha256": hashlib.sha256(self.binary.read_bytes()).hexdigest(),
                      "rclone_config": str(self.oauth), "remote": "literature-drive",
                      "folder_id": "synthetic-folder-id", "min_free_bytes": 0,
                      "timeout_seconds": 10, "run_timeout_seconds": 60}
            config_path = self.auth / (node + "-drive.json")
            config_raw = self.workflow.encoded(config)
            config_path.write_bytes(config_raw)
            config_path.chmod(0o600)
            binding = {"schema_version": 1, "drive_config": str(config_path),
                       "drive_config_sha256": hashlib.sha256(config_raw).hexdigest(),
                       "drive_release": str(self.drive_release), "drive_source_sha256": self.drive_hashes}
            binding_path = self.auth / (node + "-workflow.json")
            binding_path.write_bytes(self.workflow.encoded(binding))
            binding_path.chmod(0o600)
            self.configs[node], self.bindings[node], self.paths[node] = config, binding, binding_path
        self.source = self.base / "validated-source.pdf"
        self.source.write_bytes(b"Synthetic validated publication bytes\n")
        self.source.chmod(0o600)

    def bundle(self, files):
        hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()}
        sha = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
        release = self.base / sha
        release.mkdir(mode=0o700)
        for name, raw in files.items():
            (release / name).write_bytes(raw)
            (release / name).chmod(0o444)
        release.chmod(0o500)
        self.addCleanup(release.chmod, 0o700)
        return release, hashes

    def cli(self, node, *args):
        return subprocess.run(["/usr/bin/python3", "-E", "-s", "-B",
                               str(self.workflow_release / "literature_workflow.py"),
                               "--config", str(self.paths[node]), *map(str, args)],
                              capture_output=True, timeout=30,
                              env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}, cwd="/")

    def store(self, node):
        return self.store_module.Store(self.configs[node]["root"])

    def ingest_args(self, *extra):
        return ("ingest", self.source, "--id", "doi:10.1234/synthetic", "--kind", "pdf",
                "--media-type", "application/pdf", "--rights", "open-access", "--license", "CC0",
                "--source-url", "https://example.invalid/article", "--acquired-at", "2026-01-01T00:00:00Z", *extra)

    def limits(self, **limits):
        self.configs["worker"].update(limits)
        raw = self.workflow.encoded(self.configs["worker"])
        Path(self.bindings["worker"]["drive_config"]).write_bytes(raw)
        self.bindings["worker"]["drive_config_sha256"] = hashlib.sha256(raw).hexdigest()
        self.paths["worker"].write_bytes(self.workflow.encoded(self.bindings["worker"]))

    def parsed_ingest(self):
        return self.workflow.parser().parse_args(
            ["--config", str(self.paths["worker"]), *map(str, self.ingest_args("--defer"))])

    def assert_no_import(self):
        self.assertEqual(self.store("worker").records(), {})
        self.assertFalse(any(path.is_file() for path in (self.base / "worker" / "objects").rglob("*")))
        self.assertFalse((self.base / "events.jsonl").exists())

    def test_one_synthetic_canary_ingests_publishes_and_fetches_through_cli(self):
        original = self.source.read_bytes()
        published = self.cli("worker", *self.ingest_args())
        self.assertEqual(published.returncode, 0, published.stderr)
        result = json.loads(published.stdout)
        self.assertEqual(result["status"], "shared")
        sha, obj = result["record_sha256"], result["object_sha256"]
        self.assertEqual((self.cloud / "objects" / "sha256" / obj).read_bytes(), original)
        self.assertEqual(Path(result["local_path"]).read_bytes(), original)
        self.assertEqual(self.source.read_bytes(), original)
        receipt = Path(result["receipt_path"])
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(receipt.read_bytes())["status"], "shared")
        synced = self.cli("central", "sync", "--record-sha256", sha)
        self.assertEqual(synced.returncode, 0, synced.stderr)
        self.assertEqual(self.store("central").object_path(obj).read_bytes(), original)
        events = (self.base / "events.jsonl").read_bytes()
        fetched = self.cli("other", "get", "--id", "doi:10.1234/synthetic", "--kind", "pdf", "--sha256", obj)
        self.assertEqual(fetched.returncode, 0, fetched.stderr)
        self.assertEqual(json.loads(fetched.stdout)["downloaded_objects"], 1)
        self.assertEqual(self.store("other").object_path(obj).read_bytes(), original)
        self.assertEqual(self.store("other").records()[sha], self.store("worker").records()[sha])
        self.assertEqual((self.base / "events.jsonl").read_bytes(), events)
        self.assertNotIn(b"synthetic-token-placeholder", published.stdout + fetched.stdout + receipt.read_bytes())

    def test_failed_publication_is_durable_pending_then_exact_retry_shares_same_record(self):
        (self.base / "fault").write_text("stderr")
        pending = self.cli("worker", *self.ingest_args())
        self.assertEqual(pending.returncode, 2, pending.stderr)
        result = json.loads(pending.stdout)
        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["reason"], "publication-failed")
        sha = result["record_sha256"]
        record = self.store("worker").records()[sha]
        self.assertEqual(self.store("worker").object_path(record["object_sha256"]).read_bytes(), self.source.read_bytes())
        self.assertEqual(json.loads(Path(result["receipt_path"]).read_bytes())["status"], "pending")
        self.assertFalse((self.cloud / "heads" / "worker.json").exists())
        self.assertNotIn(b"synthetic-secret-placeholder", pending.stdout + pending.stderr)
        (self.base / "fault").unlink()
        retried = self.cli("worker", "sync", "--record-sha256", sha)
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertEqual(self.store("worker").records(), {sha: record})
        self.assertEqual(json.loads(Path(result["receipt_path"]).read_bytes())["status"], "shared")
        self.assertEqual((self.cloud / "objects" / "sha256" / record["object_sha256"]).read_bytes(), self.source.read_bytes())

    def test_deferred_ingest_has_no_network_and_full_sync_keeps_last_attempt_receipt(self):
        pending = self.cli("worker", *self.ingest_args("--defer"))
        self.assertEqual(pending.returncode, 2, pending.stderr)
        result = json.loads(pending.stdout)
        self.assertEqual(result["reason"], "deferred")
        self.assertFalse((self.base / "events.jsonl").exists())
        receipt = Path(result["receipt_path"])
        before = receipt.read_bytes()
        self.assertEqual(self.cli("worker", "sync").returncode, 0)
        self.assertEqual(receipt.read_bytes(), before)
        status = self.cli("worker", "status")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["last_ingest_attempts"]["pending"], 1)
        self.assertIn("last-attempt", json.loads(status.stdout)["publication_note"])

    def test_get_uses_drive_offline_fast_path_and_does_not_invoke_broken_network(self):
        pending = self.cli("worker", *self.ingest_args("--defer"))
        self.assertEqual(pending.returncode, 2)
        (self.base / "fault").write_text("stderr")
        fetched = self.cli("worker", "get", "--id", "doi:10.1234/synthetic", "--kind", "pdf")
        self.assertEqual(fetched.returncode, 0, fetched.stderr)
        result = json.loads(fetched.stdout)
        self.assertEqual(result["scope"], "local-cache")
        self.assertEqual(result["transferred_bytes"], 0)
        self.assertEqual(result["downloaded_objects"], 0)
        self.assertFalse((self.base / "events.jsonl").exists())
        self.assertFalse((self.base / "reads.jsonl").exists())

    def synthetic_catalog(self, count):
        # Publish one fixture, then populate the synthetic hub directly so
        # the measured subprocesses belong only to the operation under test.
        seed = self.cli("central", *self.ingest_args())
        self.assertEqual(seed.returncode, 0, seed.stderr)
        template = self.store("central").records()[json.loads(seed.stdout)["record_sha256"]]
        keys = []
        for i in range(count):
            record = dict(template, identifiers=["doi:10.1234/fixture-%d" % i])
            key = self.store_module.record_hash(record)
            keys.append(key)
            (self.cloud / "records" / (key + ".json")).write_bytes(self.store_module.canonical_bytes(record))
        manifest = self.workflow.encoded(dict(schema_version=1, node="central",
                                              record_schema_versions=[1, 2], records=sorted(keys)))
        sha = hashlib.sha256(manifest).hexdigest()
        (self.cloud / "manifests/central" / (sha + ".json")).write_bytes(manifest)
        head = self.workflow.encoded(dict(schema_version=1, node="central", manifest_sha256=sha))
        (self.cloud / "heads/central.json").write_bytes(head)
        reads = self.base / "reads.jsonl"
        reads.write_text("")
        return head, reads

    def test_complete_lookup_miss_has_a_distinct_receipt_from_incomplete_discovery(self):
        self.synthetic_catalog(2)
        result = self.cli("worker", "get", "--id", "doi:10.1234/absent", "--kind", "pdf")
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"operation refused or failed", result.stderr)
        status = self.store("worker").root / ".drive-transfer" / "status.json"
        event = json.loads(status.read_bytes())
        self.assertEqual(event["reason"], "missing_or_ambiguous")
        self.assertEqual(event["remaining_records"], 0)
        self.assertNotIn("read_objects", event["transfer_calls"])

    def test_cold_get_retries_without_exposing_a_partial_match_or_uploading(self):
        head, reads = self.synthetic_catalog(9)
        events = (self.base / "events.jsonl").read_bytes()
        keys = sorted(p for p in (self.cloud / "records").glob("*.json")
                      if "fixture-" in p.read_text())
        target = json.loads(keys[0].read_bytes())
        args = ("get", "--id", target["identifiers"][0], "--kind", "pdf")
        for remaining in (5, 1):
            result = self.cli("worker", *args)
            self.assertEqual(result.returncode, 1, result.stderr)
            status = self.store("worker").root / ".drive-transfer" / "status.json"
            self.assertIn(b"lookup_incomplete", result.stderr, status.read_bytes())
            expected = dict(status="failed", reason="lookup_incomplete",
                            discovery_reads=4, remaining_records=remaining)
            self.assertEqual(json.loads(result.stderr.splitlines()[-1]), expected)
            self.assertEqual(json.loads(status.read_bytes())["remaining_records"], remaining)
            self.assertEqual(self.store("worker").records(), {})
            self.assertNotIn("objects/", reads.read_text())
        result = self.cli("worker", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        info = json.loads(result.stdout)
        self.assertEqual(info["discovery_reads"], 1)
        self.assertEqual(info["uploaded_objects"], 0)
        self.assertEqual(Path(info["local_path"]).read_bytes(), self.source.read_bytes())
        self.assertEqual(info["object_sha256"], target["object_sha256"])
        self.assertEqual(len(self.store("worker").records()), 1)
        paths = [json.loads(line)["path"] for line in reads.read_text().splitlines()]
        self.assertEqual([p for p in paths if p.startswith("records/")],
                         ["records/" + key.name for key in keys])
        self.assertEqual((self.cloud / "heads/central.json").read_bytes(), head)
        self.assertEqual((self.base / "events.jsonl").read_bytes(), events)

    def test_selected_artifact_skips_a_thousand_cold_hub_records(self):
        head, reads = self.synthetic_catalog(1000)
        self.source.write_bytes(b'{"sample": 42}\n')
        descriptor = self.base / "provenance.json"
        descriptor.write_bytes(self.workflow.encoded({
            "provider": "Example", "dataset": "Synthetic", "dataset_version": "1",
            "retrieved_at": None, "source_modified_at": None,
            "request": {"method": "GET", "parameters": {}, "body_sha256": None, "summary": "Fixture"}}))
        result = self.cli("worker", "ingest-artifact", self.source, "--id", "source:example:cold",
                          "--media-type", "application/json", "--provenance-file", descriptor,
                          "--rights", "open-access", "--source-url", "https://example.invalid/cold")
        self.assertEqual(result.returncode, 0, result.stderr)
        info = json.loads(result.stdout)
        key, obj = info["record_sha256"], info["object_sha256"]
        self.assertEqual(json.loads(Path(info["receipt_path"]).read_bytes())["status"], "shared")
        self.assertEqual(set(self.store("worker").records()), {key})
        self.assertEqual((self.cloud / "heads/central.json").read_bytes(), head)
        self.assertEqual((self.cloud / "objects/sha256" / obj).read_bytes(), self.source.read_bytes())
        paths = [json.loads(line)["path"] for line in reads.read_text().splitlines()]
        self.assertEqual([p for p in paths if p.startswith("records/")], ["records/" + key + ".json"])
        self.assertEqual([p for p in paths if p.startswith("objects/")], ["objects/sha256/" + obj])
        self.assertFalse((self.base / "listings.jsonl").exists())
        self.assertEqual(info["drive_receipt"]["added_to_manifest"], 1)
        self.assertLessEqual(info["drive_receipt"]["transfer_calls"]["read_records"], 2)

    def test_artifact_preserves_exact_provenance_and_license(self):
        provenance = {"provider": "Example", "dataset": "Synthetic", "dataset_version": "1",
                      "retrieved_at": None, "source_modified_at": None,
                      "request": {"method": "GET", "parameters": {"id": "fixture"},
                                  "body_sha256": None, "summary": "Validated synthetic source"}}
        descriptor = self.base / "provenance.json"
        descriptor.write_bytes(self.workflow.encoded(provenance))
        result = self.cli("worker", "--hold-publication", "ingest-artifact", self.source,
                          "--id", "source:example:fixture",
                          "--media-type", "application/json", "--provenance-file", descriptor,
                          "--rights", "licensed", "--license", "Synthetic institutional license")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stdout)["reason"], "deferred")
        self.assertFalse((self.base / "events.jsonl").exists())
        self.assertFalse((self.base / "reads.jsonl").exists())
        record = self.store("worker").records()[json.loads(result.stdout)["record_sha256"]]
        self.assertEqual(record["schema_version"], 2)
        self.assertEqual(record["provenance"], provenance)
        self.assertEqual(record["rights"], "licensed")
        self.assertEqual(record["license"], "Synthetic institutional license")

    def test_invalid_artifact_metadata_never_imports_or_publishes(self):
        descriptor = self.base / "provenance.json"
        descriptor.write_text('{"token":"synthetic-private-sentinel"}')
        result = self.cli("worker", "ingest-artifact", self.source, "--id", "source:example:fixture",
                          "--media-type", "application/json", "--provenance-file", descriptor, "--rights", "unknown")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.store("worker").records(), {})
        self.assertFalse((self.base / "events.jsonl").exists())
        self.assertNotIn(b"synthetic-private-sentinel", result.stdout + result.stderr)

    def test_binding_config_mutation_is_refused_before_loading_code(self):
        config_path = Path(self.bindings["worker"]["drive_config"])
        config_path.write_bytes(config_path.read_bytes() + b" ")
        with mock.patch.object(self.workflow, "captured_module", side_effect=AssertionError("Unverified source executed")) as execute:
            with self.assertRaises(self.workflow.WorkflowError):
                self.workflow.inspect_config(self.paths["worker"])
        execute.assert_not_called()

    def test_source_mutation_is_refused_before_either_module_executes(self):
        source = self.drive_release / "literature_store.py"
        source.chmod(0o600)
        source.write_bytes(b'raise RuntimeError("Unverified source executed")\n')
        source.chmod(0o444)
        with mock.patch.object(self.workflow, "captured_module", side_effect=AssertionError("Unverified source executed")) as execute:
            with self.assertRaises(self.workflow.WorkflowError):
                self.workflow.inspect_inputs(self.bindings["worker"])
        execute.assert_not_called()

    def test_symlink_or_public_binding_and_extra_source_fields_are_refused(self):
        binding_path = self.paths["worker"]
        binding_path.chmod(0o644)
        with self.assertRaises(self.workflow.WorkflowError):
            self.workflow.inspect_config(binding_path)
        binding_path.chmod(0o600)
        alias = self.auth / "binding-alias.json"
        alias.symlink_to(binding_path.name)
        with self.assertRaises(self.workflow.WorkflowError):
            self.workflow.inspect_config(alias)
        changed = dict(self.bindings["worker"], command="unapproved")
        with self.assertRaises(self.workflow.WorkflowError):
            self.workflow.validate_config(changed)
        changed = dict(self.bindings["worker"], drive_source_sha256=dict(self.drive_hashes, extra="0" * 64))
        with self.assertRaises(self.workflow.WorkflowError):
            self.workflow.validate_config(changed)

    def test_oauth_refresh_does_not_change_workflow_binding_or_get_hashed(self):
        before = self.paths["worker"].read_bytes()
        self.oauth.write_text(self.oauth.read_text().replace("synthetic-token-placeholder", "refreshed-synthetic-token"))
        result = self.cli("worker", "status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.paths["worker"].read_bytes(), before)
        self.assertNotIn(b"refreshed-synthetic-token", result.stdout + result.stderr)

    def test_mutated_workflow_asset_refuses_before_store_or_network_changes(self):
        asset = self.workflow_release / "artifact-provenance.md"
        asset.chmod(0o600)
        asset.write_bytes(b"Changed synthetic asset\n")
        asset.chmod(0o444)
        result = self.cli("worker", *self.ingest_args())
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.store("worker").records(), {})
        self.assertFalse((self.base / "events.jsonl").exists())

    def test_read_only_status_list_and_verify_have_no_network_or_workflow_state(self):
        for command in ("status", "list", "verify"):
            result = self.cli("worker", command)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.base / "worker" / ".literature-workflow").exists())
        self.assertFalse((self.base / "events.jsonl").exists())

    def test_status_retries_atomic_drive_replacement_only(self):
        directory = self.base / "worker" / ".drive-transfer"
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / "status.json"
        path.write_bytes(b'{"status":"old"}')
        path.chmod(0o600)
        previous = path.stat()
        replacement = directory / "new"
        replacement.write_bytes(b'{"status":"ok","private":"omit"}')
        replacement.chmod(0o600)
        fstat = os.fstat

        def replace_after_open(fd):
            info = fstat(fd)
            if os.path.samestat(previous, info) and replacement.exists():
                os.replace(replacement, path)
            return info

        args = self.workflow.parser().parse_args(["--config", str(self.paths["worker"]), "status"])
        with mock.patch.object(os, "fstat", side_effect=replace_after_open):
            result, code = self.workflow.execute(args)
        self.assertEqual(code, 0)
        self.assertFalse(replacement.exists())
        self.assertEqual(result["last_drive_attempt"], {"status": "ok"})
        self.assertFalse((self.base / "events.jsonl").exists())

    def test_status_refuses_unsafe_file_on_first_read(self):
        path = self.base / "status.json"
        path.write_bytes(b"{}")
        path.chmod(0o644)
        link = self.base / "status-link"
        link.symlink_to(path)
        for candidate in (path, link):
            with self.subTest(path=candidate), mock.patch.object(
                    self.workflow, "read_file", wraps=self.workflow.read_file) as read:
                with self.assertRaises(self.workflow.WorkflowError):
                    self.workflow.read_drive_status(candidate)
                read.assert_called_once_with(candidate, self.workflow.MAX_CONFIG, 0o600)

    def test_status_preserves_original_error_without_safe_replacement(self):
        for change in ("unchanged", "deleted", "symlink", "invalid-mode"):
            with self.subTest(change=change):
                path = self.base / change
                path.write_bytes(b"{}")
                path.chmod(0o600)
                error = self.workflow.WorkflowError("Original read failure")

                def fail(*args):
                    if change == "deleted":
                        path.unlink()
                    elif change in ("symlink", "invalid-mode"):
                        other = self.base / "new-diagnostic"
                        if change == "symlink":
                            other.symlink_to(self.source)
                        else:
                            other.write_bytes(b"{}")
                            other.chmod(0o644)
                        os.replace(other, path)
                    raise error

                with mock.patch.object(self.workflow, "read_file", side_effect=fail) as read:
                    with self.assertRaises(self.workflow.WorkflowError) as raised:
                        self.workflow.read_drive_status(path)
                self.assertIs(raised.exception, error)
                read.assert_called_once_with(path, self.workflow.MAX_CONFIG, 0o600)

    def test_status_rejects_continuously_replaced_diagnostics(self):
        directory = self.base / "worker" / ".drive-transfer"
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / "status.json"
        path.write_bytes(b"{}")
        path.chmod(0o600)
        args = self.workflow.parser().parse_args(["--config", str(self.paths["worker"]), "status"])
        original = self.workflow.read_file
        replacements = []

        def unstable(candidate, *args, **kwargs):
            if candidate != path:
                return original(candidate, *args, **kwargs)
            replacements.append(candidate)
            self.assertLessEqual(len(replacements), 3)
            other = directory / "new"
            other.write_bytes(b"{}")
            other.chmod(0o600)
            os.replace(other, path)
            raise self.workflow.WorkflowError("Replaced during read")

        with mock.patch.object(self.workflow, "read_file", side_effect=unstable):
            with self.assertRaises(self.workflow.WorkflowError):
                self.workflow.execute(args)
        self.assertEqual(len(replacements), 3)

    def test_invalid_arguments_exit_one_not_pending_and_never_echo_input(self):
        result = self.cli("worker", "--unapproved-command", "synthetic-secret-placeholder")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn(b"synthetic-secret-placeholder", result.stdout + result.stderr)
        self.assertFalse((self.base / "events.jsonl").exists())

    def test_corrupt_local_payload_is_not_returned_as_cached_success(self):
        result = self.cli("worker", *self.ingest_args("--defer"))
        self.assertEqual(result.returncode, 2)
        Path(json.loads(result.stdout)["local_path"]).write_bytes(b"Damaged synthetic object")
        fetched = self.cli("worker", "get", "--id", "doi:10.1234/synthetic", "--kind", "pdf")
        self.assertEqual(fetched.returncode, 1)
        self.assertFalse((self.base / "events.jsonl").exists())

    def test_status_overlapping_receipt_write_waits_for_one_complete_receipt(self):
        imported = self.cli("worker", *self.ingest_args("--defer"))
        self.assertEqual(imported.returncode, 2)
        result = json.loads(imported.stdout)
        sha, receipt_path = result["record_sha256"], Path(result["receipt_path"])
        _, config, drive, module = self.workflow.inspect_config(self.paths["worker"])
        store = module.Store(config["root"])
        paused, release, reader_started = threading.Event(), threading.Event(), threading.Event()
        errors, responses = [], []
        original_replace = self.workflow.os.replace

        def pause_replace(source, destination):
            if Path(destination) == receipt_path:
                paused.set()
                if not release.wait(10):
                    raise AssertionError("Receipt test did not release writer")
            return original_replace(source, destination)

        def writer():
            try:
                self.workflow.write_receipt(drive, receipt_path.parent, sha, store.records()[sha],
                                            "pending", "publication-failed")
            except BaseException as error:
                errors.append(error)

        def reader():
            reader_started.set()
            responses.append(self.cli("worker", "status"))

        with mock.patch.object(self.workflow.os, "replace", side_effect=pause_replace):
            writing = threading.Thread(target=writer, daemon=True)
            reading = threading.Thread(target=reader, daemon=True)
            writing.start()
            try:
                self.assertTrue(paused.wait(5))
                staging = receipt_path.parent.parent / ".stage"
                self.assertTrue(list(staging.glob("receipt-*")))
                self.assertEqual({path.name for path in receipt_path.parent.iterdir()}, {sha + ".json"})
                reading.start()
                self.assertTrue(reader_started.wait(5))
                time.sleep(0.05)
                self.assertTrue(reading.is_alive())
            finally:
                release.set()
                writing.join(10)
                if reading.ident is not None:
                    reading.join(10)
        self.assertEqual(errors, [])
        self.assertFalse(writing.is_alive())
        self.assertFalse(reading.is_alive())
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0].returncode, 0, responses[0].stderr)
        self.assertEqual(json.loads(responses[0].stdout)["last_ingest_attempts"]["pending"], 1)

    def test_interrupted_receipt_staging_preserves_old_receipt_and_does_not_block_retry(self):
        imported = self.cli("worker", *self.ingest_args("--defer"))
        self.assertEqual(imported.returncode, 2)
        result = json.loads(imported.stdout)
        sha, receipt_path = result["record_sha256"], Path(result["receipt_path"])
        before = receipt_path.read_bytes()
        # The child exits after fsyncing a staged receipt, before its rename.
        # _exit deliberately skips cleanup, as an interrupted process would.
        child = '''import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("interrupted_workflow", sys.argv[1])
workflow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workflow)
_, config, drive, module = workflow.inspect_config(sys.argv[2])
store = module.Store(config["root"])
directory = workflow.receipt_directory(store)
original_replace = os.replace
def stop_before_replace(source, destination):
    if str(destination).endswith(sys.argv[3] + ".json"):
        os._exit(23)
    return original_replace(source, destination)
os.replace = stop_before_replace
workflow.write_receipt(drive, directory, sys.argv[3], store.records()[sys.argv[3]], "pending", "publishing")
'''
        stopped = subprocess.run(["/usr/bin/python3", "-E", "-s", "-B", "-c", child,
                                  str(self.workflow_release / "literature_workflow.py"),
                                  str(self.paths["worker"]), sha], capture_output=True, timeout=15)
        self.assertEqual(stopped.returncode, 23, stopped.stderr)
        self.assertEqual(receipt_path.read_bytes(), before)
        orphaned = list((receipt_path.parent.parent / ".stage").glob("receipt-*"))
        self.assertEqual(len(orphaned), 1)
        orphan_bytes = orphaned[0].read_bytes()
        self.assertEqual(self.cli("worker", "status").returncode, 0)
        retried = self.cli("worker", "sync", "--record-sha256", sha)
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertEqual(json.loads(receipt_path.read_bytes())["status"], "shared")
        self.assertEqual(orphaned[0].read_bytes(), orphan_bytes)
        self.assertEqual(orphaned[0].stat().st_mode & 0o777, 0o600)

    def test_receipt_catalog_still_refuses_unknown_paths(self):
        imported = self.cli("worker", *self.ingest_args("--defer"))
        self.assertEqual(imported.returncode, 2)
        receipt = Path(json.loads(imported.stdout)["receipt_path"])
        unexpected = receipt.parent / "unowned-entry"
        unexpected.write_bytes(b"Preserve unexpected local evidence")
        result = self.cli("worker", "status")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(unexpected.read_bytes(), b"Preserve unexpected local evidence")

    def test_source_replacement_or_growth_before_open_never_reaches_store(self):
        self.limits(max_object_bytes=64)
        original = self.source.read_bytes()
        original_open = self.workflow.os.open
        for action in ("replacement", "growth"):
            with self.subTest(action=action):
                self.source.write_bytes(original)
                changed = []
                def change_before_open(path, flags, *args, **kwargs):
                    if Path(path) == self.source and not changed:
                        changed.append(True)
                        if action == "replacement":
                            other = self.base / "producer-replacement"
                            other.write_bytes(b"x" * 128)
                            other.replace(self.source)
                        else:
                            with self.source.open("ab") as stream:
                                stream.write(b"x" * 128)
                    return original_open(path, flags, *args, **kwargs)
                with mock.patch.object(self.workflow.os, "open", side_effect=change_before_open):
                    with self.assertRaisesRegex(self.workflow.WorkflowError, "changed before"):
                        self.workflow.execute(self.parsed_ingest())
                self.assertEqual(changed, [True])
                self.assertGreater(self.source.stat().st_size, 64)
                self.assert_no_import()

    def test_growth_during_actual_read_is_bounded_before_store_import(self):
        self.limits(max_object_bytes=64)
        original_open, original_read = self.workflow.os.open, self.workflow.os.read
        source_fd, changed, read_sizes = [], [], []
        def remember_open(path, flags, *args, **kwargs):
            fd = original_open(path, flags, *args, **kwargs)
            if Path(path) == self.source:
                source_fd.append(fd)
            return fd
        def grow_during_read(fd, size):
            if source_fd and fd == source_fd[0]:
                read_sizes.append(size)
                if not changed:
                    changed.append(True)
                    with self.source.open("ab") as stream:
                        stream.write(b"x" * 4096)
            return original_read(fd, size)
        with mock.patch.object(self.workflow.os, "open", side_effect=remember_open), \
                mock.patch.object(self.workflow.os, "read", side_effect=grow_during_read):
            with self.assertRaisesRegex(self.workflow.WorkflowError, "byte bound"):
                self.workflow.execute(self.parsed_ingest())
        self.assertEqual(read_sizes, [65])
        self.assert_no_import()

    def test_free_space_reserve_is_checked_during_snapshot_and_before_store_copy(self):
        self.limits(min_free_bytes=1024)
        enough = mock.Mock(free=10**9)
        insufficient = mock.Mock(free=1024)
        for readings in ([insufficient], [enough, insufficient]):
            with self.subTest(readings=len(readings)), \
                    mock.patch.object(self.workflow.shutil, "disk_usage", side_effect=readings):
                with self.assertRaisesRegex(self.workflow.WorkflowError, "Free-space reserve"):
                    self.workflow.execute(self.parsed_ingest())
            self.assert_no_import()

    def test_store_import_uses_verified_snapshot_when_original_changes_after_capture(self):
        self.limits(max_object_bytes=64)
        original = self.source.read_bytes()
        capture = self.workflow.source_snapshot
        @contextmanager
        def change_after_capture(*args, **kwargs):
            with capture(*args, **kwargs) as snapshot:
                self.source.write_bytes(b"Later producer version" * 100)
                yield snapshot
        with mock.patch.object(self.workflow, "source_snapshot", side_effect=change_after_capture):
            result, code = self.workflow.execute(self.parsed_ingest())
        self.assertEqual(code, 2)
        self.assertEqual(result["object_sha256"], hashlib.sha256(original).hexdigest())
        self.assertEqual(Path(result["local_path"]).read_bytes(), original)
        self.assertEqual(self.source.read_bytes(), b"Later producer version" * 100)
        self.assertEqual(len(self.store("worker").records()), 1)
        staging = self.base / "worker" / ".literature-workflow" / ".stage"
        self.assertEqual(list(staging.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
