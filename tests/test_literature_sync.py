"""Synthetic store-sync integration and refusal tests, 2026-11-29.

Inputs: temporary synthetic stores and bounded local subprocess fixtures.
Outputs: unittest results for the shared-publication-store change; no network.
The --peer-fixture entry point preserves every fake-peer source used by tests.
"""

import hashlib
import importlib.util
import json
from pathlib import Path
import shlex
import sys
import tempfile
import time
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "literature_sync.py"
with mock.patch.object(sys, "path", [str(SCRIPT.parent)] + sys.path):
    SPEC = importlib.util.spec_from_file_location("literature_sync_under_test", SCRIPT)
    sync_module = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(sync_module)
    from literature_store import Store, StoreError, record_hash

STAMP = "2026-01-02T03:04:05Z"
IDENTIFIER = "doi:10.1234/synthetic-publication"


class LocalPeer:
    """Network-free peer using the same real Store persistence methods."""

    def __init__(self, local, remote):
        self.local_store, self.remote_store = local, remote
        self.events = []

    def inventory(self):
        return sync_module.inventory(self.remote_store)

    def read_object(self, sha, size):
        source = self.remote_store.object_path(sha)
        if source.stat().st_size != size:
            raise ValueError("Synthetic peer length mismatch")
        self.events.append(("read-object", sha))
        return self.local_store.install_object(source, sha)

    def write_object(self, source, sha):
        self.remote_store.install_object(source, sha)
        self.events.append(("write-object", sha))

    def write_records(self, records, require_objects=False):
        if require_objects:
            for record in records:
                record_hash(record)
                path = self.remote_store.object_path(record["object_sha256"])
                if path.stat().st_size != record["size_bytes"]:
                    raise ValueError("Synthetic peer acquisition incomplete")
        self.remote_store.install_records(records)
        self.events.append(("write-records", require_objects))


def local_server_command(peer, operation, sha=None):
    """Replace only SSH launch; run the actual transport server unchanged."""
    argv = [sys.executable, "-B", str(SCRIPT), "--root", peer.settings["root"],
            "serve", operation]
    if sha is not None:
        argv += ["--sha256", sha]
    return argv


def peer_fixture(mode):
    """Adversarial child behaviors; data and code are entirely synthetic."""
    if mode == "stall":
        time.sleep(30)
    elif mode == "oversized":
        sys.stdout.buffer.write(b"12345")
    elif mode == "corrupt":
        sys.stdout.buffer.write(b"BROKEN")
    elif mode == "short":
        sys.stdout.buffer.write(b"short")
    elif mode == "failure":
        sys.stderr.write("SYNTHETIC_PRIVATE_DIAGNOSTIC\n")
        return 7
    else:
        raise ValueError("Unknown test fixture")
    return 0


class LiteratureSyncTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.hub = Store(self.base / "hub")
        self.worker = Store(self.base / "worker")
        self.hub.init()
        self.worker.init()
        self.sequence = 0

    def add(self, store, kind="abstract", body=b"Synthetic abstract.\n", identifier=IDENTIFIER):
        self.sequence += 1
        path = self.base / ("input-%d" % self.sequence)
        path.write_bytes(body)
        return store.import_file(path, identifier, kind,
                                 "application/pdf" if kind == "pdf" else "text/plain",
                                 "https://example.invalid/publication", "unknown",
                                 title="Synthetic publication", acquired_at=STAMP)

    def settings(self, remote):
        return {"name": "example-peer", "host": "worker.example.invalid",
                "root": str(remote.root), "python": sys.executable, "script": str(SCRIPT)}

    def add_artifact(self, store, body=b'{"id":42}\n'):
        self.sequence += 1
        path = self.base / ("artifact-%d.json" % self.sequence)
        path.write_bytes(body)
        provenance = {"provider": "Example provider", "dataset": "Synthetic records",
                      "dataset_version": "1", "retrieved_at": STAMP,
                      "source_modified_at": None, "request": {
                          "method": "GET", "parameters": {}, "body_sha256": None,
                          "summary": "Public record 42"}}
        return store.import_artifact(path, "source:example:Record42-json", "application/json",
                                     "https://example.invalid/record/42", "unknown", provenance,
                                     acquired_at=STAMP)

    def config(self, role="cache"):
        local, remote = (self.worker, self.hub) if role == "cache" else (self.hub, self.worker)
        return {"schema_version": 1, "role": role, "root": str(local.root),
                "hub": self.settings(remote) if role == "cache" else None,
                "peers": [] if role == "cache" else [self.settings(remote)],
                "timeout_seconds": 5, "max_object_bytes": 1024 * 1024,
                "min_free_bytes": 0, "max_run_bytes": 1024 * 1024,
                "run_timeout_seconds": 30}

    def peer(self, local=None, remote=None, **limits):
        return sync_module.Peer(local or self.worker, self.settings(remote or self.hub),
                                min_free_bytes=0, **limits)

    def assert_missing(self, store, record):
        with self.assertRaises(FileNotFoundError):
            store.object_path(record["object_sha256"])

    def content_snapshot(self, store):
        return {str(path.relative_to(store.root)): (path.read_bytes(), path.stat().st_ino)
                for subtree in ("records", "objects")
                for path in (store.root / subtree).rglob("*") if path.is_file()}

    def fixture(self, peer, mode):
        return mock.patch.object(peer, "command", return_value=[
            sys.executable, "-B", str(Path(__file__).resolve()), "--peer-fixture", mode])

    def test_byte_limited_retry_checkpoints_one_acquisition_then_advances(self):
        self.add(self.worker, "fulltext", b"version1", "doi:10.1234/synthetic-one")
        self.add(self.worker, "fulltext", b"version2", "doi:10.1234/synthetic-two")
        with mock.patch.object(sync_module.Peer, "command", local_server_command):
            with self.assertRaisesRegex(ValueError, "budget"):
                sync_module.sync_pair(self.worker, self.peer(max_run_bytes=8), "cache")
            self.assertEqual(len(self.hub.records()), 1)
            result = sync_module.sync_pair(self.worker, self.peer(max_run_bytes=8), "cache")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(self.hub.records()), 2)
        self.assertEqual(len(self.hub.verify()["present_objects"]), 2)

    def test_retry_recovers_acknowledged_object_without_retransmission(self):
        record = self.add(self.worker, "fulltext", b"orphaned-object")
        sha = record["object_sha256"]
        self.hub.install_object(self.worker.object_path(sha), sha)
        self.assertFalse(self.hub.records())
        peer = self.peer(max_run_bytes=1)
        with mock.patch.object(sync_module.Peer, "command", local_server_command), \
                mock.patch.object(peer, "write_object", wraps=peer.write_object) as upload:
            result = sync_module.sync_pair(self.worker, peer, "cache")
            upload.assert_not_called()
        self.assertEqual(result["status"], "ok")
        self.assertIn(record_hash(record), self.hub.records())

    def test_actual_server_canary_catalog_abstract_and_on_demand_pdf(self):
        abstract = self.add(self.hub)
        pdf = self.add(self.hub, "pdf", b"%PDF-1.4\nSynthetic test payload.\n")
        peer = self.peer()
        with mock.patch.object(sync_module.Peer, "command", local_server_command):
            result = sync_module.sync_pair(self.worker, peer, "cache")
            self.assertEqual(result["status"], "ok")
            self.assertEqual(self.worker.records(), self.hub.records())
            self.assertEqual(self.worker.object_path(abstract["object_sha256"]).read_bytes(),
                             self.hub.object_path(abstract["object_sha256"]).read_bytes())
            self.assert_missing(self.worker, pdf)
            with mock.patch.object(sync_module, "make_peer", return_value=peer):
                fetched = sync_module.get(self.config(), IDENTIFIER, "pdf")
            self.assertEqual(fetched.read_bytes(), b"%PDF-1.4\nSynthetic test payload.\n")
            self.assertGreater(fetched.stat().st_size, 0)
            self.assertEqual(fetched.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.worker.verify()["missing_objects"], [])
            self.assertEqual(list((self.worker.root / ".sync-stage").iterdir()), [])

    def test_local_acquisition_uploads_object_before_complete_record(self):
        record = self.add(self.worker, "pdf", b"Synthetic local PDF acquisition")
        peer = LocalPeer(self.worker, self.hub)
        sync_module.sync_pair(self.worker, peer, "cache")
        self.assertEqual(peer.events[:2], [("write-object", record["object_sha256"]),
                                         ("write-records", True)])
        self.assertEqual(self.hub.records(), self.worker.records())
        self.assertEqual(self.hub.verify()["missing_objects"], [])

    def test_hub_collects_worker_fulltext_but_pushes_only_abstract_objects(self):
        worker_pdf = self.add(self.worker, "pdf", b"Worker PDF")
        hub_pdf = self.add(self.hub, "pdf", b"Hub PDF", "pmid:101")
        abstract = self.add(self.hub, identifier="pmid:102")
        sync_module.sync_pair(self.hub, LocalPeer(self.hub, self.worker), "hub")
        self.assertEqual(self.hub.records(), self.worker.records())
        self.assertEqual(self.hub.object_path(worker_pdf["object_sha256"]).read_bytes(), b"Worker PDF")
        self.assertEqual(self.worker.object_path(abstract["object_sha256"]).read_bytes(), b"Synthetic abstract.\n")
        self.assert_missing(self.worker, hub_pdf)

    def test_oversized_hub_pdf_allows_metadata_replay_without_transfer(self):
        record = self.add(self.hub, "pdf", b"Large local PDF")
        peer = LocalPeer(self.hub, self.worker)
        for _ in range(2):
            result = sync_module.sync_pair(self.hub, peer, "hub", maxbytes=4)
            self.assertEqual(result["status"], "ok")
        self.assertEqual(peer.events, [("write-records", False)])
        self.assertEqual(self.worker.records(), self.hub.records())
        self.assert_missing(self.worker, record)
        self.assertEqual(self.hub.object_path(record["object_sha256"]).read_bytes(), b"Large local PDF")

    def test_oversized_remote_payload_refused_only_when_transfer_needed(self):
        record = self.add(self.worker, "pdf", b"Remote PDF")
        peer = LocalPeer(self.hub, self.worker)
        with self.assertRaisesRegex(ValueError, "size limit"):
            sync_module.sync_pair(self.hub, peer, "hub", maxbytes=4)
        self.assertEqual(peer.events, [])
        self.assert_missing(self.hub, record)
        self.assertEqual(self.hub.records(), {})
        self.worker.object_path(record["object_sha256"]).unlink()
        result = sync_module.sync_pair(self.hub, peer, "hub", maxbytes=4)
        self.assertEqual(result["catalog_received"], 0)
        self.assertEqual(self.hub.records(), {})

    def test_incomplete_worker_catalog_does_not_become_central_acquisition(self):
        source = Store(self.base / "third-source")
        record = self.add(source, "pdf", b"Only catalog is replicated")
        self.worker.install_records([record])
        sync_module.sync_pair(self.hub, LocalPeer(self.hub, self.worker), "hub")
        self.assertEqual(self.hub.records(), {})
        self.assertEqual(self.worker.records(), {record_hash(record): record})

    def test_repeated_sync_is_idempotent_and_preserves_existing_entries(self):
        self.add(self.worker, "pdf", b"Worker bytes")
        self.add(self.hub, identifier="pmid:103")
        peer = LocalPeer(self.worker, self.hub)
        sync_module.sync_pair(self.worker, peer, "cache")
        before = (self.content_snapshot(self.hub), self.content_snapshot(self.worker))
        sync_module.sync_pair(self.worker, peer, "cache")
        self.assertEqual(before, (self.content_snapshot(self.hub), self.content_snapshot(self.worker)))

    def test_unchanged_ssh_catalog_avoids_per_record_scans_and_staging(self):
        for number in range(4):
            self.add(self.worker, body=b"Shared bytes", identifier="pmid:%d" % (101 + number))
        sync_module.sync_pair(self.hub, LocalPeer(self.hub, self.worker), "hub")
        for role, local, remote in (("hub", self.hub, self.worker), ("cache", self.worker, self.hub)):
            with self.subTest(role=role):
                before = self.content_snapshot(local)
                peer = LocalPeer(local, remote)
                with mock.patch.object(local, "records", wraps=local.records) as scans, \
                        mock.patch.object(tempfile, "mkstemp", wraps=tempfile.mkstemp) as staged:
                    result = sync_module.sync_pair(local, peer, role)
                self.assertEqual(result["catalog_received"], 4)
                self.assertEqual(peer.events, [])
                self.assertEqual(self.content_snapshot(local), before)
                # Initial snapshot, optional cache batch check and final count.
                self.assertEqual(scans.call_count, 2 if role == "hub" else 3)
                staged.assert_not_called()

    def test_hub_repairs_known_payload_and_checkpoints_only_new_record(self):
        known = self.add(self.worker, "pdf", b"First")
        self.hub.install_records([known])
        added = self.add(self.worker, "pdf", b"Next")
        peer = LocalPeer(self.hub, self.worker)
        with mock.patch.object(self.hub, "install_records", wraps=self.hub.install_records) as install:
            result = sync_module.sync_pair(self.hub, peer, "hub")
        install.assert_called_once_with([added])
        self.assertEqual(result["catalog_received"], 2)
        self.assertEqual(self.hub.records(), self.worker.records())
        self.assertEqual(self.hub.object_path(known["object_sha256"]).read_bytes(), b"First")
        self.assertEqual(self.hub.object_path(added["object_sha256"]).read_bytes(), b"Next")

    def test_replay_still_refuses_corrupt_local_payload(self):
        record = self.add(self.worker)
        peer = LocalPeer(self.hub, self.worker)
        sync_module.sync_pair(self.hub, peer, "hub")
        self.hub.object_path(record["object_sha256"]).write_bytes(b"Corrupt")
        with self.assertRaisesRegex(StoreError, "object SHA-256 mismatch"):
            sync_module.sync_pair(self.hub, peer, "hub")

    def test_snapshot_length_conflict_fails_before_payload_repair(self):
        record = self.add(self.worker)
        self.hub.install_records([dict(record, size_bytes=record["size_bytes"] + 1)])
        peer = LocalPeer(self.hub, self.worker)
        with self.assertRaisesRegex(StoreError, "conflicting sizes"):
            sync_module.sync_pair(self.hub, peer, "hub")
        self.assertEqual(peer.events, [])
        self.assert_missing(self.hub, record)

    def test_conflicting_versions_survive_union_and_need_explicit_selection(self):
        first = self.add(self.hub, body=b"First revision")
        second = self.add(self.worker, body=b"Second revision")
        sync_module.sync_pair(self.worker, LocalPeer(self.worker, self.hub), "cache")
        self.assertEqual(len(self.worker.records()), 2)
        self.assertEqual(self.worker.records(), self.hub.records())
        with self.assertRaisesRegex(ValueError, "Multiple content versions"):
            sync_module.get(self.config(), IDENTIFIER, "abstract")
        for record, expected in ((first, b"First revision"), (second, b"Second revision")):
            self.assertEqual(sync_module.get(self.config(), IDENTIFIER, "abstract",
                                            record["object_sha256"]).read_bytes(), expected)

    def test_offline_peer_reports_pending_without_changing_content(self):
        self.add(self.worker)
        before = self.content_snapshot(self.worker)
        peer = mock.Mock()
        peer.inventory.side_effect = OSError("Synthetic offline peer")
        with mock.patch.object(sync_module, "make_peer", return_value=peer):
            result = sync_module.sync(self.config())
        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["peers"]["example-peer"]["status"], "pending")
        self.assertEqual(self.content_snapshot(self.worker), before)
        status_path = self.worker.root / ".sync-status.json"
        self.assertEqual(json.loads(status_path.read_text()), result)
        self.assertEqual(status_path.stat().st_mode & 0o777, 0o600)

    def test_cached_get_works_without_constructing_a_network_peer(self):
        self.add(self.worker)
        with mock.patch.object(sync_module, "make_peer", side_effect=AssertionError("Network attempted")):
            self.assertEqual(sync_module.get(self.config(), IDENTIFIER, "abstract").read_bytes(),
                             b"Synthetic abstract.\n")

    def test_bad_inventory_record_hash_is_rejected_before_any_copy(self):
        record = self.add(self.hub)
        bad = sync_module.inventory(self.hub)
        bad["records"][record_hash(record)]["title"] = "Altered metadata"
        peer = mock.Mock()
        peer.inventory.return_value = bad
        with self.assertRaisesRegex(ValueError, "record hash mismatch"):
            sync_module.sync_pair(self.worker, peer, "cache")
        self.assertEqual(self.worker.records(), {})
        peer.read_object.assert_not_called()
        peer.write_object.assert_not_called()

    def test_inventory_path_and_object_digest_injection_are_rejected(self):
        record = self.add(self.hub)
        for key in ("../outside", "A" * 64, "0" * 63):
            with self.subTest(key=key), self.assertRaises(ValueError):
                sync_module.checked_inventory({"schema_version": 1, "records": {key: record}, "objects": []})
        with self.assertRaises(ValueError):
            sync_module.checked_inventory({"schema_version": 1, "records": {}, "objects": ["../../outside"]})

    def test_invalid_hosts_and_paths_are_refused(self):
        for host in ("-oProxyCommand=bad", "worker;bad", "worker\nother", "user@worker", "worker bad"):
            config = self.config()
            config["hub"]["host"] = host
            with self.subTest(host=host), self.assertRaises(ValueError):
                sync_module.validate_config(config)
        for path in ("relative", "/safe/../outside", "/safe\nother", "/safe\x00other"):
            config = self.config()
            config["hub"]["script"] = path
            with self.subTest(path=path), self.assertRaises(ValueError):
                sync_module.validate_config(config)

    def test_literal_shell_characters_in_configured_paths_remain_one_argument(self):
        config = self.config()
        config["hub"]["script"] = "/synthetic/path with spaces/$(not-executed);script.py"
        config = sync_module.validate_config(config)
        peer = sync_module.make_peer(self.worker, config, config["hub"])
        command = peer.command("object-read", "a" * 64)
        remote = shlex.split(command[-1])
        self.assertEqual(remote[2], config["hub"]["script"])
        self.assertEqual(remote[-2:], ["--sha256", "a" * 64])
        self.assertEqual(command[-2], "worker.example.invalid")

    def test_transfer_deadline_kills_stalled_child_and_cleans_stage(self):
        peer = self.peer(timeout=0.2)
        started = time.monotonic()
        with self.fixture(peer, "stall"), self.assertRaises(TimeoutError):
            peer.transfer("inventory")
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(list((self.worker.root / ".sync-stage").iterdir()), [])

    def test_expired_whole_run_deadline_starts_no_subprocess(self):
        peer = self.peer()
        peer.deadline = time.monotonic() - 1
        with mock.patch.object(sync_module.subprocess, "Popen") as spawn, self.assertRaises(TimeoutError):
            peer.transfer("inventory")
        spawn.assert_not_called()

    def test_response_bound_and_remote_diagnostic_redaction(self):
        peer = self.peer()
        with self.fixture(peer, "oversized"), self.assertRaisesRegex(ValueError, "exceeds configured limit"):
            peer.transfer("inventory", output_limit=4)
        with self.fixture(peer, "failure"), self.assertRaises(RuntimeError) as error:
            peer.transfer("inventory")
        self.assertNotIn("SYNTHETIC_PRIVATE_DIAGNOSTIC", str(error.exception))
        self.assertEqual(list((self.worker.root / ".sync-stage").iterdir()), [])

    def test_corrupted_download_never_publishes_object_or_record(self):
        peer = self.peer()
        sha = hashlib.sha256(b"GOOD!!").hexdigest()
        with self.fixture(peer, "corrupt"), self.assertRaisesRegex(StoreError, "SHA-256 mismatch"):
            peer.read_object(sha, 6)
        with self.assertRaises(FileNotFoundError):
            self.worker.object_path(sha)
        self.assertEqual(self.worker.records(), {})
        self.assertEqual(list((self.worker.root / ".sync-stage").iterdir()), [])

    def test_short_payload_is_not_accepted_as_declared_length(self):
        peer = self.peer()
        sha = hashlib.sha256(b"short").hexdigest()
        with self.fixture(peer, "short"), self.assertRaisesRegex(ValueError, "length differs"):
            peer.read_object(sha, 10)
        self.assertEqual(self.worker.records(), {})

    def test_byte_budget_and_low_disk_refuse_before_process_launch(self):
        for peer in (self.peer(maxbytes=4), self.peer(max_run_bytes=4)):
            with mock.patch.object(peer, "transfer") as transfer, self.assertRaises(ValueError):
                peer.read_object("a" * 64, 5)
            transfer.assert_not_called()
        peer = self.peer()
        with mock.patch.object(sync_module.shutil, "disk_usage", return_value=mock.Mock(free=1)), \
                mock.patch.object(peer, "transfer") as transfer, self.assertRaisesRegex(ValueError, "free space"):
            peer.read_object("a" * 64, 5)
        transfer.assert_not_called()

    def test_actual_server_refuses_complete_record_until_object_persisted(self):
        record = self.add(self.worker, "pdf", b"Synthetic acquisition")
        peer = self.peer()
        with mock.patch.object(sync_module.Peer, "command", local_server_command):
            with self.assertRaises(RuntimeError):
                peer.write_records([record], require_objects=True)
            self.assertEqual(self.hub.records(), {})
            peer.write_object(self.worker.object_path(record["object_sha256"]), record["object_sha256"])
            peer.write_records([record], require_objects=True)
        self.assertEqual(self.hub.records(), self.worker.records())
        self.assertEqual(self.hub.verify()["missing_objects"], [])

    def test_actual_server_rejects_hash_mismatch_without_overwriting_existing_content(self):
        record = self.add(self.hub)
        before = self.content_snapshot(self.hub)
        wrong = self.base / "wrong-payload"
        wrong.write_bytes(b"Different bytes")
        peer = self.peer()
        with mock.patch.object(sync_module.Peer, "command", local_server_command), self.assertRaises(RuntimeError):
            peer.write_object(wrong, record["object_sha256"])
        self.assertEqual(self.content_snapshot(self.hub), before)

    def test_actual_server_refuses_corrupt_stored_object(self):
        record = self.add(self.hub)
        source = self.hub.object_path(record["object_sha256"])
        source.write_bytes(b"corrupt")
        peer = self.peer()
        with mock.patch.object(sync_module.Peer, "command", local_server_command), self.assertRaises(RuntimeError):
            peer.read_object(record["object_sha256"], record["size_bytes"])
        self.assert_missing(self.worker, record)
        self.assertEqual(source.read_bytes(), b"corrupt")

    def test_actual_server_artifact_catalog_is_on_demand_and_cached_get_is_offline(self):
        record = self.add_artifact(self.hub)
        peer = self.peer()
        with mock.patch.object(sync_module.Peer, "command", local_server_command):
            sync_module.sync_pair(self.worker, peer, "cache")
            self.assertEqual(self.hub.records(), self.worker.records())
            self.assert_missing(self.worker, record)
            with mock.patch.object(sync_module, "make_peer", return_value=peer):
                path = sync_module.get(self.config(), "source:example:Record42-json", "artifact")
            self.assertEqual(path.read_bytes(), b'{"id":42}\n')
            self.assertGreater(path.stat().st_size, 0)
        with mock.patch.object(sync_module, "make_peer", side_effect=AssertionError("Network attempted")):
            self.assertEqual(sync_module.get(self.config(), "source:example:Record42-json", "artifact"), path)

    def test_worker_artifact_upload_is_complete_before_record_and_retains_revisions(self):
        first = self.add_artifact(self.hub, b'{"revision":1}\n')
        second = self.add_artifact(self.worker, b'{"revision":2}\n')
        peer = LocalPeer(self.worker, self.hub)
        sync_module.sync_pair(self.worker, peer, "cache")
        self.assertEqual(peer.events[:2], [("write-object", second["object_sha256"]),
                                         ("write-records", True)])
        self.assertEqual(len(self.hub.records()), 2)
        self.assertEqual(self.hub.records(), self.worker.records())
        self.assert_missing(self.worker, first)
        self.assertEqual(self.hub.verify()["missing_objects"], [])

    def test_old_peer_refuses_v2_before_object_or_catalog_mutation_in_both_roles(self):
        self.add_artifact(self.hub)
        self.add_artifact(self.worker, b'{"worker":true}\n')
        before = (self.content_snapshot(self.hub), self.content_snapshot(self.worker))
        for role in ("hub", "cache"):
            local, remote = (self.hub, self.worker) if role == "hub" else (self.worker, self.hub)
            for caps in (None, [1]):
                inventory = {"schema_version": 1, "records": {}, "objects": []}
                if caps is not None:
                    inventory["record_schema_versions"] = caps
                peer = LocalPeer(local, remote)
                with self.subTest(role=role, caps=caps), \
                        mock.patch.object(peer, "inventory", return_value=inventory), \
                        self.assertRaisesRegex(ValueError, "upgrade it"):
                    sync_module.sync_pair(local, peer, role)
                self.assertEqual(peer.events, [])
                self.assertEqual(before, (self.content_snapshot(self.hub), self.content_snapshot(self.worker)))

    def test_legacy_absent_capability_keeps_publication_sync_working_in_both_roles(self):
        self.add(self.hub, identifier="pmid:101")
        self.add(self.worker, identifier="pmid:102")
        for role in ("hub", "cache"):
            local, remote = (self.hub, self.worker) if role == "hub" else (self.worker, self.hub)
            peer = LocalPeer(local, remote)
            def legacy_inventory():
                value = sync_module.inventory(remote)
                del value["record_schema_versions"]
                return value
            with mock.patch.object(peer, "inventory", side_effect=legacy_inventory):
                sync_module.sync_pair(local, peer, role)
        self.assertEqual(self.hub.records(), self.worker.records())
        self.assertEqual(len(self.hub.records()), 2)

    def test_incompatible_or_misadvertised_incoming_schema_causes_no_mutation(self):
        record = self.add_artifact(self.hub)
        before = (self.content_snapshot(self.hub), self.content_snapshot(self.worker))
        for role in ("hub", "cache"):
            for caps, version in (([1], 2), ([1, 2, 3], 3), ([], 2), ([True], 2), ([1, 1], 2)):
                bad = sync_module.inventory(self.hub)
                bad["record_schema_versions"] = caps
                bad["records"][record_hash(record)]["schema_version"] = version
                peer = LocalPeer(self.worker, self.hub)
                with self.subTest(role=role, caps=caps, version=version), \
                        mock.patch.object(peer, "inventory", return_value=bad), self.assertRaises(ValueError):
                    sync_module.sync_pair(self.worker, peer, role)
                self.assertEqual(peer.events, [])
                self.assertEqual(before, (self.content_snapshot(self.hub), self.content_snapshot(self.worker)))

    def test_hub_defers_concurrent_v2_acquisition_after_legacy_capability_snapshot(self):
        self.add(self.worker)
        peer = LocalPeer(self.hub, self.worker)
        remote = peer.inventory()
        del remote["record_schema_versions"]
        original_install = self.hub.install_records
        def concurrent_install(records):
            result = original_install(records)
            with mock.patch.object(self.hub, "install_records", original_install):
                self.add_artifact(self.hub)
            return result
        with mock.patch.object(peer, "inventory", return_value=remote), \
                mock.patch.object(self.hub, "install_records", side_effect=concurrent_install):
            sync_module.sync_pair(self.hub, peer, "hub")
        self.assertEqual(len(self.hub.records()), 2)
        self.assertEqual(len(self.worker.records()), 1)
        self.assertTrue(all(row["schema_version"] == 1 for row in self.worker.records().values()))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--peer-fixture":
        raise SystemExit(peer_fixture(sys.argv[2]))
    unittest.main()
