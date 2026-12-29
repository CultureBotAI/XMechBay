"""Source-binding regressions for shared-store canary issue #39, 2026-11-29."""
import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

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


class ArtifactCanaryTests(unittest.TestCase):
    """Run real pinned store/server commands with only SSH launch substituted."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.base.chmod(0o700)
        source = Path(__file__).resolve().parents[1] / "scripts"
        self.release, self.bundle, _, _ = canary.snapshot_release(source, self.base)
        self.addCleanup(self.release.chmod, 0o700)
        self.store_script = self.release / "literature_store.py"
        self.sync_script = self.release / "literature_sync.py"
        with mock.patch.object(sys, "path", [str(self.release)] + sys.path):
            spec = importlib.util.spec_from_file_location("canary_sync_fixture", self.sync_script)
            self.sync = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.sync)
        self.hub, self.cache = self.base / "hub", self.base / "cache"
        for root in (self.hub, self.cache):
            self.run_command(self.store_script, "--root", root, "init")
        self.config = self.base / "config.json"
        self.config.write_text(json.dumps({"schema_version": 1, "role": "cache", "root": str(self.cache),
            "hub": {"name": "hub", "host": "localhost", "root": str(self.hub),
                    "python": sys.executable, "script": str(self.sync_script)}, "peers": [],
            "min_free_bytes": 0}))
        self.config.chmod(0o600)

    def run_command(self, script, *argv):
        canary.verify_snapshot(self.release, self.bundle)
        args = list(map(str, argv))
        if script == self.sync_script:
            def local_command(peer, operation, sha=None):
                command = [sys.executable, "-B", peer.settings["script"], "--root", peer.settings["root"],
                           "serve", operation]
                return command + (["--sha256", sha] if sha is not None else [])
            output, error = io.StringIO(), io.StringIO()
            with mock.patch.object(self.sync.Peer, "command", local_command), \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
                status = self.sync.main(args)
            if status:
                raise RuntimeError("Synthetic canary command failed: " + error.getvalue())
            result = output.getvalue()
        else:
            completed = subprocess.run([sys.executable, "-B", str(script)] + args,
                                       capture_output=True, text=True, timeout=10)
            if completed.returncode:
                raise RuntimeError("Synthetic store command failed: " + completed.stderr)
            result = completed.stdout
        canary.verify_snapshot(self.release, self.bundle)
        return result

    def exercise(self, runner=None):
        return canary.exercise_artifact(runner or self.run_command, self.store_script, self.sync_script,
                                        self.hub, self.cache, self.config, self.base)

    def test_single_artifact_canary_persists_catalog_fetch_and_worker_revision(self):
        receipt = self.exercise()
        self.assertEqual(receipt["artifact_units"], 1)
        self.assertEqual(receipt["artifact_versions"], 2)
        self.assertTrue(receipt["catalog_before_artifact"])
        self.assertTrue(receipt["on_demand_artifact"])
        self.assertTrue(receipt["worker_artifact_upload"])
        self.assertNotEqual(receipt["initial_sha256"], receipt["uploaded_sha256"])
        for root in (self.hub, self.cache):
            store = self.sync.Store(root)
            self.assertEqual(len(store.records()), 2)
            self.assertEqual(store.verify()["missing_objects"], [])
            for sha in (receipt["initial_sha256"], receipt["uploaded_sha256"]):
                path = store.object_path(sha)
                self.assertGreater(path.stat().st_size, 0)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_zero_exit_without_catalog_persistence_is_not_success(self):
        def runner(script, *argv):
            if script == self.sync_script:
                return '{"status":"ok"}'
            return self.run_command(script, *argv)
        with self.assertRaises((OSError, RuntimeError)):
            self.exercise(runner)
        self.assertEqual(self.sync.Store(self.cache).records(), {})

    def test_eager_artifact_transfer_is_not_reported_as_on_demand(self):
        def runner(script, *argv):
            result = self.run_command(script, *argv)
            if script == self.sync_script and argv[-1] == "sync":
                hub, cache = self.sync.Store(self.hub), self.sync.Store(self.cache)
                for record in hub.records().values():
                    sha = record["object_sha256"]
                    cache.install_object(hub.object_path(sha), sha)
            return result
        with self.assertRaisesRegex(RuntimeError, "on-demand semantics"):
            self.exercise(runner)

    def test_upload_ack_without_central_bytes_is_not_success(self):
        sync_calls = []
        def runner(script, *argv):
            if script == self.sync_script and argv[-1] == "sync":
                sync_calls.append(True)
                if len(sync_calls) == 2:
                    return '{"status":"ok"}'
            return self.run_command(script, *argv)
        with self.assertRaises((OSError, RuntimeError)):
            self.exercise(runner)
        self.assertEqual(len(self.sync.Store(self.hub).records()), 1)
        self.assertEqual(len(self.sync.Store(self.cache).records()), 2)

    def check_post_upload_worker_damage(self, damage):
        # Issue #49: inject damage only AFTER the real second sync succeeds.
        # The hub remains complete, so only the post-sync worker proof catches it.
        sync_calls = []
        def runner(script, *argv):
            result = self.run_command(script, *argv)
            if script == self.sync_script and argv[-1] == "sync":
                sync_calls.append(True)
                if len(sync_calls) == 2:
                    sha = hashlib.sha256(b'{"synthetic":true,"revision":2}\n').hexdigest()
                    cache = self.sync.Store(self.cache)
                    if damage == "record":
                        key = next(key for key, row in cache.records().items() if row["object_sha256"] == sha)
                        (self.cache / "records" / (key + ".json")).unlink()
                    elif damage == "object":
                        cache.object_path(sha).unlink()
                    else:
                        cache.object_path(sha).write_bytes(b"Synthetic damaged object\n")
            return result
        with self.assertRaises((OSError, RuntimeError)):
            self.exercise(runner)
        self.assertEqual(len(sync_calls), 2)
        self.assertEqual(len(self.sync.Store(self.hub).records()), 2)
        self.assertEqual(self.sync.Store(self.hub).verify()["missing_objects"], [])

    def test_post_upload_missing_worker_record_is_not_success(self):
        self.check_post_upload_worker_damage("record")

    def test_post_upload_missing_worker_object_is_not_success(self):
        self.check_post_upload_worker_damage("object")

    def test_post_upload_corrupt_worker_object_is_not_success(self):
        self.check_post_upload_worker_damage("corrupt")


if __name__ == "__main__":
    unittest.main()
