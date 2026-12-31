"""Synthetic private-store persistence, identity, and failure tests (2026-11-29)."""

import contextlib
from concurrent.futures import ThreadPoolExecutor
import copy
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "literature_store.py"
SPEC = importlib.util.spec_from_file_location("literature_store_under_test", SCRIPT)
store_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(store_module)
Store = store_module.Store
StoreError = store_module.StoreError
STAMP = "2026-01-02T03:04:05Z"


class LiteratureStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.store = Store(self.base / "catalog")
        self.source = self.base / "synthetic-abstract.txt"
        self.source.write_text("Synthetic publication abstract.\n", encoding="utf-8")

    def add(self, **overrides):
        args = dict(source=self.source, identifier="doi:10.1234/example",
                    kind="abstract", media_type="text/plain",
                    source_url="https://example.invalid/article", rights="unknown",
                    title="Synthetic publication", acquired_at=STAMP)
        args.update(overrides)
        return self.store.import_file(**args)

    def test_acquisition_requires_portable_extended_utc(self):
        for value in ("20260102T030405Z", "2026-01-02 03:04:05Z", "2026-02-30T00:00:00Z",
                      "2026-01-02T03:04:05.1234567Z", "2026-01-02T03:04:05+00:00"):
            with self.subTest(value=value), self.assertRaises(StoreError):
                self.add(acquired_at=value)
        self.store.init()
        self.assertEqual(self.store.records(), {})

    def test_one_import_canary_persists_and_resolves_exact_bytes(self):
        record = self.add(identifiers=["PMID:000123"])
        expected = self.source.read_bytes()
        path = self.store.resolve("https://doi.org/10.1234/EXAMPLE", "abstract")
        self.assertEqual(path.read_bytes(), expected)
        self.assertEqual(path.stat().st_size, len(expected))
        self.assertEqual(record["object_sha256"], hashlib.sha256(expected).hexdigest())
        self.assertEqual(self.store.resolve("pmid:123", "abstract"), path)
        persisted = self.store.records()
        self.assertEqual(list(persisted.values()), [record])
        self.assertEqual(self.store.root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.store.root / "records" / (next(iter(persisted)) + ".json")).stat().st_mode & 0o777, 0o600)
        self.assertNotIn(str(self.source), json.dumps(record))

    def test_constructor_and_failed_read_do_not_create_store(self):
        self.assertFalse(self.store.root.exists())
        with self.assertRaises(StoreError):
            self.store.records()
        self.assertFalse(self.store.root.exists())

    def test_normalization_does_not_guess_aliases(self):
        normalize = store_module.normalize_identifier
        self.assertEqual(normalize(" DOI: 10.1234/EXAMPLE "), "doi:10.1234/example")
        self.assertEqual(normalize("https://dx.doi.org/10.1234/EXAMPLE"), "doi:10.1234/example")
        self.assertEqual(normalize("PMID:00042"), "pmid:42")
        self.assertEqual(normalize("PMC00123"), "pmcid:PMC123")
        for value in ("42", "pmid:0", "doi:../../outside", "10.1/abc", "PMID:abc"):
            with self.subTest(value=value), self.assertRaises(StoreError):
                normalize(value)

    def test_metadata_only_mirror_then_exact_on_demand_object(self):
        record = self.add()
        worker = Store(self.base / "worker")
        hashes = worker.install_records([record])
        self.assertEqual(worker.records(), {hashes[0]: record})
        self.assertEqual(worker.verify()["missing_objects"], [record["object_sha256"]])
        with self.assertRaises(FileNotFoundError):
            worker.resolve("doi:10.1234/example", "abstract")
        source_path = self.store.object_path(record["object_sha256"])
        worker.install_object(source_path, record["object_sha256"])
        self.assertEqual(worker.resolve("doi:10.1234/example", "abstract").read_bytes(), self.source.read_bytes())
        self.assertEqual(worker.verify()["missing_objects"], [])

    def test_replay_preserves_existing_inode_and_deduplicates_content(self):
        record = self.add()
        original_object = self.store.object_path(record["object_sha256"])
        inode = original_object.stat().st_ino
        first_records = self.store.records()
        self.add()
        self.assertEqual(self.store.records(), first_records)
        self.assertEqual(original_object.stat().st_ino, inode)
        self.add(source_url="https://example.invalid/second-acquisition")
        self.assertEqual(len(self.store.records()), 2)
        self.assertEqual(self.store.verify()["present_objects"], [record["object_sha256"]])

    def test_conflicting_versions_require_explicit_selection(self):
        first = self.add()
        self.source.write_text("A different revision.\n")
        second = self.add()
        with self.assertRaisesRegex(StoreError, "multiple content versions"):
            self.store.resolve("doi:10.1234/example", "abstract")
        self.assertEqual(self.store.resolve("doi:10.1234/example", "abstract", first["object_sha256"]).read_text(), "Synthetic publication abstract.\n")
        self.assertEqual(self.store.resolve("doi:10.1234/example", "abstract", second["object_sha256"]).read_text(), "A different revision.\n")

    def test_wrong_expected_hash_does_not_publish_object(self):
        with self.assertRaisesRegex(StoreError, "SHA-256 mismatch"):
            self.store.install_object(self.source, "0" * 64)
        self.assertEqual(list((self.store.root / "objects" / "sha256").iterdir()), [])
        self.assertEqual(list((self.store.root / ".stage").iterdir()), [])

    def test_empty_payload_is_rejected(self):
        self.source.write_bytes(b"")
        with self.assertRaisesRegex(StoreError, "empty payload"):
            self.add()
        self.assertEqual(self.store.records(), {})

    def test_invalid_provenance_fails_before_copy_or_creation(self):
        for args in ({"source_url": "https://example.invalid/file?token=synthetic"},
                     {"source_url": "https://example.invalid/file#fragment"},
                     {"source_url": "file:///relative/local"},
                     {"source_url": "https://example.invalid/space here"},
                     {"rights": "unrestricted"}, {"kind": "unknown"},
                     {"media_type": "text/plain; charset=utf-8"},
                     {"acquired_at": "yesterday"}):
            with self.subTest(args=args), self.assertRaises(StoreError):
                self.add(**args)
            self.assertFalse(self.store.root.exists())

    def test_source_symlink_hardlink_and_fifo_are_refused(self):
        link = self.base / "linked-source"
        link.symlink_to(self.source)
        with self.assertRaises(StoreError):
            self.add(source=link)
        link.unlink()
        os.link(self.source, link)
        with self.assertRaises(StoreError):
            self.add(source=link)
        link.unlink()
        os.mkfifo(link)
        with self.assertRaises(StoreError):
            self.add(source=link)

    def test_symlink_parent_and_existing_public_root_are_refused(self):
        target = self.base / "target"
        target.mkdir(mode=0o700)
        alias = self.base / "alias"
        alias.symlink_to(target, target_is_directory=True)
        with self.assertRaises(StoreError):
            Store(alias / "catalog").init()
        self.assertFalse((target / "catalog").exists())
        self.store.root.mkdir(mode=0o755)
        self.store.root.chmod(0o755)
        with self.assertRaisesRegex(StoreError, "private"):
            self.store.init()
        self.assertEqual(self.store.root.stat().st_mode & 0o777, 0o755)

    def test_object_corruption_is_detected_and_not_repaired_by_overwrite(self):
        record = self.add()
        path = self.store.object_path(record["object_sha256"])
        path.write_bytes(b"corrupt")
        with self.assertRaises(StoreError):
            self.store.resolve("doi:10.1234/example", "abstract")
        with self.assertRaisesRegex(StoreError, "no overwrite"):
            self.add()
        self.assertEqual(path.read_bytes(), b"corrupt")

    def test_object_symlink_is_not_followed_even_when_bytes_match(self):
        record = self.add()
        path = self.store.object_path(record["object_sha256"])
        path.unlink()
        path.symlink_to(self.source)
        with self.assertRaises(StoreError):
            self.store.object_path(record["object_sha256"])
        with self.assertRaises(StoreError):
            self.add()

    def test_record_corruption_is_detected_and_preserved(self):
        self.add()
        record_path = next((self.store.root / "records").iterdir())
        record_path.write_text("{}\n")
        with self.assertRaisesRegex(StoreError, "record SHA-256 mismatch"):
            self.store.records()
        with self.assertRaisesRegex(StoreError, "record SHA-256 mismatch"):
            self.add()
        self.assertEqual(record_path.read_text(), "{}\n")

    def test_all_metadata_validated_before_first_record_write(self):
        good = self.add()
        bad = copy.deepcopy(good)
        bad["size_bytes"] = False
        worker = Store(self.base / "worker")
        with self.assertRaises(StoreError):
            worker.install_records([good, bad])
        self.assertFalse(worker.root.exists())
        bad = copy.deepcopy(good)
        bad["identifiers"] = ["DOI:10.1234/EXAMPLE"]
        with self.assertRaises(StoreError):
            worker.install_records([bad])

    def test_oversized_and_noncanonical_records_refused(self):
        record = self.add()
        record["title"] = "x" * 16385
        with self.assertRaises(StoreError):
            self.store.install_records([record])
        record = next(iter(self.store.records().values()))
        raw = json.dumps(record, indent=2).encode()
        path = self.store.root / "records" / (hashlib.sha256(raw).hexdigest() + ".json")
        path.write_bytes(raw)
        with self.assertRaisesRegex(StoreError, "canonical"):
            self.store.records()

    def test_size_conflict_canary_rejects_without_poisoning_existing_catalog(self):
        record = self.add()
        before = self.store.records()
        paths = [self.store.object_path(record["object_sha256"])] + list((self.store.root / "records").iterdir())
        snapshot = {path: (path.read_bytes(), path.stat().st_ino) for path in paths}
        bad = copy.deepcopy(record)
        bad["size_bytes"] += 1
        with self.assertRaisesRegex(StoreError, "conflicting sizes"):
            self.store.install_records([bad])
        self.assertEqual(self.store.records(), before)
        self.assertEqual({path: (path.read_bytes(), path.stat().st_ino) for path in paths}, snapshot)
        self.assertEqual(self.store.resolve("doi:10.1234/example", "abstract").read_bytes(), self.source.read_bytes())
        self.assertEqual(self.store.verify()["present_objects"], [record["object_sha256"]])

    def test_conflicting_incoming_batch_writes_no_records(self):
        record = self.add()
        bad = copy.deepcopy(record)
        bad["size_bytes"] += 1
        worker = Store(self.base / "worker")
        worker.init()
        with self.assertRaisesRegex(StoreError, "incoming records"):
            worker.install_records([record, bad])
        self.assertEqual(worker.records(), {})
        self.assertEqual(list((worker.root / ".stage").iterdir()), [])

    def test_conflict_with_metadata_only_record_rejects_entire_new_batch(self):
        record = self.add()
        worker = Store(self.base / "worker")
        worker.install_records([record])
        before = worker.records()
        self.assertEqual(worker.verify()["missing_objects"], [record["object_sha256"]])
        unrelated = copy.deepcopy(record)
        unrelated["object_sha256"] = "a" * 64
        bad = copy.deepcopy(record)
        bad["size_bytes"] += 1
        with self.assertRaisesRegex(StoreError, "existing metadata"):
            worker.install_records([unrelated, bad])
        self.assertEqual(worker.records(), before)
        self.assertEqual(list((worker.root / ".stage").iterdir()), [])

    def test_conflict_with_unreferenced_local_object_rejects_entire_batch(self):
        record = self.add()
        worker = Store(self.base / "worker")
        path = worker.install_object(self.source, record["object_sha256"])
        before = (path.read_bytes(), path.stat().st_ino)
        unrelated = copy.deepcopy(record)
        unrelated["object_sha256"] = "a" * 64
        bad = copy.deepcopy(record)
        bad["size_bytes"] += 1
        with self.assertRaisesRegex(StoreError, "catalog/object size mismatch"):
            worker.install_records([unrelated, bad])
        self.assertEqual(worker.records(), {})
        self.assertEqual((path.read_bytes(), path.stat().st_ino), before)

    def test_consistent_metadata_only_revisions_remain_supported(self):
        record = self.add()
        worker = Store(self.base / "worker")
        worker.install_records([record])
        revision = copy.deepcopy(record)
        revision["title"] = "Updated synthetic title"
        worker.install_records([revision])
        self.assertEqual(len(worker.records()), 2)
        self.assertEqual(worker.verify()["missing_objects"], [record["object_sha256"]])

    def test_receive_bound_includes_a_concurrent_addition_and_replay_is_free(self):
        seed = self.add(title="Example \u2603")
        extra = dict(seed, title="Concurrent record")
        later = dict(seed, title="Next entry")
        rows = {store_module.record_hash(row): row for row in (seed, extra)}
        limit = len(store_module.canonical_bytes(rows))
        receiver = store_module.ReceiveStore(self.store.root, limit)
        receiver.snapshot()
        receiver.check_candidate(store_module.record_hash(later), later)
        self.store.install_records([extra])
        receiver.install_records([seed])
        with self.assertRaisesRegex(StoreError, "bound"):
            receiver.install_records([later])
        self.assertEqual(self.store.records(), rows)
        receiver.verify_snapshot()
        with self.assertRaisesRegex(StoreError, "bound"):
            store_module.ReceiveStore(self.store.root, limit - 1).snapshot()

    def test_receive_rejects_changes_links_and_disappearance_before_install(self):
        seed = self.add()
        digest = store_module.record_hash(seed)
        original = self.store.root / "records" / (digest + ".json")
        for change in ("edit", "link", "unlink", "replace"):
            with self.subTest(change=change):
                root = self.base / change
                worker = Store(root)
                worker.init()
                worker.install_records([seed])
                receiver = store_module.ReceiveStore(root, 100000)
                receiver.snapshot()
                path = root / "records" / original.name
                if change == "edit":
                    path.chmod(0o600)
                    path.write_bytes(b"x" * path.stat().st_size)
                elif change == "link":
                    os.link(path, root / "second")
                else:
                    path.unlink()
                    if change == "replace":
                        path.symlink_to(original)
                with self.assertRaises(StoreError):
                    receiver.install_records([dict(seed, title="Another example")])
                self.assertFalse(any(p.name != original.name for p in path.parent.iterdir()))

    def test_receive_final_check_rehashes_even_with_a_matching_stat_hint(self):
        seed = self.add()
        digest = store_module.record_hash(seed)
        receiver = store_module.ReceiveStore(self.store.root, 100000)
        receiver.snapshot()
        path = self.store.root / "records" / (digest + ".json")
        path.chmod(0o600)
        path.write_bytes(b"x" * path.stat().st_size)
        with mock.patch.object(receiver, "_identity", return_value=receiver._files[digest]):
            with self.assertRaisesRegex(StoreError, "SHA-256 mismatch"):
                receiver.verify_snapshot()

    def test_concurrent_contradictory_metadata_writers_cannot_both_commit(self):
        record = self.add()
        contradictory = copy.deepcopy(record)
        contradictory["size_bytes"] += 1
        worker = Store(self.base / "worker")
        worker.init()
        original_records = worker.records
        barrier = threading.Barrier(2)

        def checked_records():
            # A second file descriptor must not acquire the writer lock during
            # state validation. This detects moving the check outside the lock.
            fd = os.open(str(worker.root / ".write.lock"), os.O_RDWR)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
            return original_records()

        def attempt(row):
            barrier.wait(timeout=5)
            try:
                worker.install_records([row])
                return "accepted"
            except StoreError:
                return "rejected"

        with mock.patch.object(worker, "records", side_effect=checked_records):
            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(attempt, [record, contradictory]))
        self.assertCountEqual(outcomes, ["accepted", "rejected"])
        self.assertEqual(len(worker.records()), 1)
        self.assertEqual(worker.verify()["missing_objects"], [record["object_sha256"]])

    def test_concurrent_writers_never_expose_partial_or_duplicate_entries(self):
        self.store.init()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.add(), range(8)))
        self.assertTrue(all(record == results[0] for record in results))
        self.assertEqual(len(self.store.records()), 1)
        self.assertEqual(len(self.store.verify()["present_objects"]), 1)
        self.assertEqual(list((self.store.root / ".stage").iterdir()), [])

    def test_cli_import_and_resolve_in_fresh_process(self):
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), "--root", str(self.store.root),
                                 "add", str(self.source), "--id", "pmid:123", "--kind", "abstract",
                                 "--media-type", "text/plain", "--rights", "unknown"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), "--root", str(self.store.root),
                                 "get", "--id", "PMID:123", "--kind", "abstract"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(result.stdout.strip()).read_bytes(), self.source.read_bytes())
        self.assertEqual(self.store.verify()["present_objects"], [record["object_sha256"]])

    def test_cli_error_is_nonzero_without_secret_url_echo(self):
        output, error = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            status = store_module.main(["--root", str(self.store.root), "add", str(self.source),
                                       "--id", "pmid:123", "--kind", "abstract", "--media-type", "text/plain",
                                       "--rights", "unknown", "--source-url", "https://example.invalid/?key=synthetic"])
        self.assertEqual(status, 1)
        self.assertNotIn("synthetic", error.getvalue())
        self.assertEqual(output.getvalue(), "")


class ArtifactStoreTests(unittest.TestCase):
    """Generic source schema, private persistence and v1 compatibility, 2026-11-29."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.store = Store(self.base / "catalog")
        self.source = self.base / "synthetic.json"
        self.source.write_bytes(b'{"id":42,"name":"synthetic"}\n')

    def provenance(self):
        return {"provider": "Example provider", "dataset": "Synthetic dataset",
                "dataset_version": "2026.1", "retrieved_at": None,
                "source_modified_at": None,
                "request": {"method": "GET", "parameters": {},
                            "body_sha256": None, "summary": "Retrieve public record 42"}}

    def add(self, **overrides):
        args = dict(source=self.source, identifier="source:example:Record42-json",
                    media_type="application/json", source_url="https://example.invalid/record/42",
                    rights="unknown", provenance=self.provenance(), acquired_at=STAMP)
        args.update(overrides)
        return self.store.import_artifact(**args)

    def test_artifact_canary_persists_exact_bytes_and_private_catalog(self):
        record = self.add()
        path = self.store.resolve("source:example:Record42-json", "artifact")
        self.assertEqual(path.read_bytes(), self.source.read_bytes())
        self.assertGreater(path.stat().st_size, 0)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(record["schema_version"], 2)
        self.assertIsNone(record["provenance"]["retrieved_at"])
        self.assertEqual(list(self.store.records().values()), [record])
        self.assertEqual(self.store.verify()["missing_objects"], [])
        self.assertNotIn(str(self.source), json.dumps(record))

    def test_existing_v1_canonical_bytes_hash_and_inode_survive_artifact_import(self):
        # This independently authored v1 fixture is deliberately serialized
        # without canonical_bytes, so a v1 encoding change fails the test.
        body = b"Synthetic publication abstract.\n"
        sha = hashlib.sha256(body).hexdigest()
        expected = ('{"acquired_at":"2026-01-02T03:04:05Z",'
                    '"identifiers":["doi:10.1234/example"],"kind":"abstract",'
                    '"license":"","media_type":"text/plain","object_sha256":"' + sha + '",'
                    '"rights":"unknown","schema_version":1,"size_bytes":32,'
                    '"source_url":"https://example.invalid/article","title":"Synthetic publication"}\n').encode()
        source = self.base / "abstract.txt"
        source.write_bytes(body)
        old = self.store.import_file(source, "doi:10.1234/example", "abstract", "text/plain",
                                     "https://example.invalid/article", "unknown",
                                     title="Synthetic publication", acquired_at=STAMP)
        self.assertEqual(store_module.canonical_bytes(old), expected)
        expected_hash = hashlib.sha256(expected).hexdigest()
        self.assertEqual(store_module.record_hash(old), expected_hash)
        path = self.store.root / "records" / (expected_hash + ".json")
        before = (path.read_bytes(), path.stat().st_ino)
        self.add()
        self.assertEqual((path.read_bytes(), path.stat().st_ino), before)
        self.assertEqual(self.store.records()[expected_hash], old)

    def test_mime_preserves_json_sdf_tsv_html_without_transforming_bytes(self):
        for name, media_type, payload in (("json", "application/json", b'{"id":42}\n'),
                                          ("sdf", "chemical/x-mdl-sdfile", b"Synthetic\n$$$$\n"),
                                          ("tsv", "text/tab-separated-values", b"id\tvalue\n42\t1\n"),
                                          ("html", "text/html", b"<p>Synthetic evidence</p>\n")):
            with self.subTest(name=name):
                self.source.write_bytes(payload)
                record = self.add(identifier="source:example:Record42-" + name, media_type=media_type)
                self.assertEqual(record["media_type"], media_type)
                self.assertEqual(self.store.object_path(record["object_sha256"]).read_bytes(), payload)
        self.assertEqual(len(self.store.records()), 4)

    def test_source_identifiers_preserve_key_case_and_never_become_publication_aliases(self):
        normalize = store_module.normalize_identifier
        self.assertNotEqual(normalize("source:example:Record42"), normalize("source:example:record42"))
        for value in ("source:EXAMPLE:42", "source:example:", "source:example:bad key"):
            with self.subTest(value=value), self.assertRaises(StoreError):
                normalize(value)
        with self.assertRaises(StoreError):
            self.add(identifier="doi:10.1234/example")
        with self.assertRaises(StoreError):
            self.store.import_file(self.source, "source:example:42", "abstract", "text/plain", "", "unknown")
        with self.assertRaises(StoreError):
            self.store.import_file(self.source, "pmid:42", "artifact", "text/plain", "", "unknown")
        record = self.add()
        record["identifiers"].append("source:example:alias")
        with self.assertRaises(StoreError):
            self.store.install_records([record])

    def test_private_or_unbounded_provenance_is_rejected_before_store_creation(self):
        bad_values = []
        for field, value in (("provider", ""), ("dataset_version", "x" * 201),
                             ("dataset", "contact@example.invalid"),
                             ("dataset", "contact%40example.invalid"),
                             ("dataset", "https://example.invalid/?key=value"),
                             ("dataset", "api_key=synthetic-placeholder"),
                             ("dataset", "line%0abreak")):
            bad = self.provenance()
            bad[field] = value
            bad_values.append(bad)
        for field, value in (("headers", {}), ("method", "PUT"),
                             ("parameters", {"token": "synthetic-placeholder"}),
                             ("parameters", {"query": "x" * 1025}),
                             ("summary", "Bearer synthetic-placeholder"),
                             ("summary", "https://example.invalid/#private"),
                             ("body_sha256", "A" * 64)):
            bad = self.provenance()
            bad["request"][field] = value
            bad_values.append(bad)
        for index, bad in enumerate(bad_values):
            with self.subTest(index=index), self.assertRaises(StoreError):
                self.add(provenance=bad)
            self.assertFalse(self.store.root.exists())

    def test_fractional_utc_preserves_original_bytes_at_every_precision(self):
        for width in range(1, 7):
            with self.subTest(width=width):
                stamp = "2026-01-02T03:04:05." + "123450"[:width] + "Z"
                provenance = self.provenance()
                provenance.update(retrieved_at=stamp, source_modified_at=stamp)
                record = self.add(acquired_at=stamp, provenance=provenance)
                self.assertEqual(record["acquired_at"], stamp)
                self.assertEqual(record["provenance"], provenance)
                raw = store_module.canonical_bytes(record)
                digest = hashlib.sha256(raw).hexdigest()
                self.assertEqual((self.store.root / "records" / (digest + ".json")).read_bytes(), raw)
                self.assertEqual(self.store.records()[digest], record)

    def test_retrieval_timestamp_and_request_descriptor_remain_explicit(self):
        provenance = self.provenance()
        provenance["retrieved_at"] = "2025-12-01T12:34:56.123Z"
        provenance["source_modified_at"] = "2025-11-01T00:00:00Z"
        provenance["request"].update(method="POST", parameters={"id": "42", "format": "json"},
                                      body_sha256=hashlib.sha256(b"synthetic request").hexdigest())
        record = self.add(provenance=provenance)
        provenance["request"]["parameters"]["id"] = "different"
        self.assertEqual(record["provenance"]["request"]["parameters"]["id"], "42")
        self.assertEqual(record["acquired_at"], STAMP)
        self.assertNotEqual(record["provenance"]["retrieved_at"], STAMP)
        for value in ("2026-01-01", "2026-01-01T00:00:00+00:00", "2026-02-30T00:00:00Z"):
            bad = self.provenance()
            bad["retrieved_at"] = value
            with self.subTest(value=value), self.assertRaises(StoreError):
                self.add(provenance=bad)
        local = self.provenance()
        local["request"]["method"] = "LOCAL"
        self.add(provenance=local)
        local["request"]["parameters"] = {"id": "42"}
        with self.assertRaises(StoreError):
            self.add(provenance=local)

    def test_artifact_revisions_require_explicit_hash_selection(self):
        first = self.add()
        self.source.write_bytes(b'{"id":42,"revision":2}\n')
        second = self.add()
        with self.assertRaisesRegex(StoreError, "multiple content versions"):
            self.store.resolve("source:example:Record42-json", "artifact")
        self.assertNotEqual(first["object_sha256"], second["object_sha256"])
        self.assertEqual(self.store.resolve("source:example:Record42-json", "artifact",
                                           second["object_sha256"]).read_bytes(), self.source.read_bytes())

    def test_provenance_reader_rejects_duplicate_oversized_and_linked_inputs(self):
        path = self.base / "provenance.json"
        for raw in (b'{"provider":"first","provider":"second"}', b"x" * 65537, b"\xff"):
            path.write_bytes(raw)
            with self.assertRaises(StoreError):
                store_module.load_provenance(path)
        path.write_text(json.dumps(self.provenance()))
        linked = self.base / "linked.json"
        linked.symlink_to(path)
        with self.assertRaises(StoreError):
            store_module.load_provenance(linked)
        linked.unlink()
        os.link(path, linked)
        with self.assertRaises(StoreError):
            store_module.load_provenance(path)

    def test_artifact_cli_requires_explicit_rights_and_persists_json(self):
        provenance = self.base / "provenance.json"
        provenance.write_text(json.dumps(self.provenance()))
        argv = [sys.executable, "-B", str(SCRIPT), "--root", str(self.store.root),
                "add-artifact", str(self.source), "--id", "source:example:Record42-json",
                "--media-type", "application/json", "--provenance-file", str(provenance)]
        refused = subprocess.run(argv, capture_output=True, text=True)
        self.assertNotEqual(refused.returncode, 0)
        self.assertFalse(self.store.root.exists())
        result = subprocess.run(argv + ["--rights", "unknown"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual(self.store.object_path(record["object_sha256"]).read_bytes(), self.source.read_bytes())


if __name__ == "__main__":
    unittest.main()
