"""Synthetic recovery audit tests, 2026-12-28. Local fixtures only."""

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

from scripts.adhoc import literature_inventory as inv
from scripts.adhoc import literature_recovery_evidence as evidence
from scripts.adhoc import reconcile_literature_backup as audit


class AuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        for path in ("records", ".literature-workflow/receipts", ".literature-workflow/.stage",
                     ".sync-stage", ".drive-transfer", ".stage"):
            (self.root / path).mkdir(parents=True)
        self.obj = self.payload(b"synthetic content")
        record = dict(object_sha256=self.obj, rights="unknown", license="", kind="artifact",
                      acquired_at="2026-01-01", source_url="", size_bytes=17)
        raw = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
        self.key = hashlib.sha256(raw).hexdigest()
        (self.root / "records" / (self.key + ".json")).write_bytes(raw)
        receipt = dict(record_sha256=self.key, object_sha256=self.obj, status="pending")
        (self.root / ".literature-workflow/receipts" / (self.key + ".json")).write_text(json.dumps(receipt))

    def payload(self, data):
        key = hashlib.sha256(data).hexdigest()
        folder = self.root / "objects/sha256" / key[:2]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / key).write_bytes(data)
        return key

    def test_integrity_and_coverage(self):
        self.payload(b"second object")
        source = inv.inventory(self.root)
        archive = inv.inventory(self.root)
        self.assertEqual(audit.compare(source, archive, {}, {})["records"]["matched"], 1)
        self.assertEqual(evidence.records(self.root)[self.key]["obj"], self.obj)
        del archive["objects"][self.obj]
        self.assertEqual(audit.compare(source, archive, {}, {})["objects"]["uncovered"], [self.obj])
        with self.assertRaises(ValueError):
            audit.compare(source, inv.inventory(self.root, one=self.key), {}, {})
        (self.root / "objects/sha256" / self.obj[:2] / self.obj).write_bytes(b"different content")
        with self.assertRaises(ValueError):
            audit.compare(source, inv.inventory(self.root), {}, {})

    def test_private_outputs_are_replayable_but_never_redirected(self):
        folder = self.root / "preserve"
        folder.mkdir(mode=0o700)
        link = self.root / "redirect"
        link.symlink_to(folder, target_is_directory=True)
        with self.assertRaises(ValueError):
            audit.save(link, "unexpected.json", {})
        self.assertEqual(list(folder.iterdir()), [])
        folder.chmod(0o755)
        with self.assertRaises(ValueError):
            audit.save(folder, "unexpected.json", {})
        folder.chmod(0o700)
        name = "evidence.json"
        digest = audit.save(folder, name, {})
        self.assertEqual(audit.save(folder, name, {}), digest)
        with self.assertRaises(ValueError):
            audit.save(folder, name, {"changed": True})
        self.assertEqual((folder / name).read_bytes(), b"{}\n")
        (folder / "alias.json").symlink_to(folder / name)
        with self.assertRaises(ValueError):
            audit.save(folder, "alias.json", {})
        os.link(folder / name, folder / "another.json")
        with self.assertRaises(ValueError):
            audit.save(folder, name, {})

    def test_unreferenced_is_not_detached(self):
        orphan = self.payload(b"<unreferenced>")
        (self.root / ".literature-workflow/.stage/source-test").write_bytes(b"<unreferenced>")
        inventory = inv.inventory(self.root)
        matches = evidence.orphan_evidence(self.root, audit.orphan_audit(inventory))["matches"]
        self.assertEqual(matches[orphan]["staged"], [".literature-workflow/.stage"])
        cloud = dict(manifests={"central": []}, objects={self.obj: 17}, detached_objects=[self.obj],
                     records={self.key: [self.obj, 17, "unknown"]}, detached_records=[self.key])
        result = audit.assess(inventory, cloud)
        self.assertEqual(result["pending"], 1)
        self.assertEqual(result["missing_records"], 0)
        self.assertEqual(result["detached_objects"][self.obj]["links"], [self.key])
        self.assertFalse(result["orphan_in_drive"])
