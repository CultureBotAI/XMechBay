"""Source-binding regressions for shared-store canary issue #39, 2026-11-29."""
import hashlib
import importlib.util
from pathlib import Path
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location(
    "literature_canary", Path(__file__).resolve().parents[1] / "scripts/adhoc/canary_literature_sync.py")
canary = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(canary)


class CanaryPinTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.source = self.base / "source"
        self.output = self.base / "output"
        self.source.mkdir()
        self.output.mkdir(mode=0o700)
        for name in ("literature_store.py", "literature_sync.py"):
            (self.source / name).write_bytes(b"# independent synthetic source\n")

    def snapshot(self):
        result = canary.snapshot_release(self.source, self.output)
        self.addCleanup(result[0].chmod, 0o700)
        return result

    def test_original_source_changes_do_not_change_executed_pin_or_initial_hash(self):
        release, bundle, hashes, identity = self.snapshot()
        original = bundle["literature_store.py"]
        (self.source / "literature_store.py").write_bytes(b"# different later source\n")
        canary.verify_snapshot(release, bundle)
        self.assertEqual((release / "literature_store.py").read_bytes(), original)
        self.assertEqual(hashes["literature_store.py"], hashlib.sha256(original).hexdigest())
        self.assertEqual(release.name, identity)

    def test_tampered_snapshot_is_refused_even_if_readonly_permissions_restored(self):
        release, bundle, _, _ = self.snapshot()
        file = release / "literature_sync.py"
        file.chmod(0o600)
        file.write_bytes(b"# replacement code\n")
        file.chmod(0o444)
        with self.assertRaisesRegex(RuntimeError, "initial pin"):
            canary.verify_snapshot(release, bundle)

    def test_writable_snapshot_is_refused_without_content_changes(self):
        release, bundle, _, _ = self.snapshot()
        (release / "literature_sync.py").chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, "initial pin"):
            canary.verify_snapshot(release, bundle)


if __name__ == "__main__":
    unittest.main()
