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


if __name__ == "__main__":
    unittest.main()
