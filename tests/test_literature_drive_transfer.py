"""Independent synthetic Drive transport integration tests, 2026-11-29.

The fake rclone exercises real subprocess bounds and pinned-release execution;
all accounts, tokens, catalog entries and payloads are synthetic fixtures.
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
FAKE_RCLONE = r'''#!/usr/bin/python3
# Synthetic rclone double: fixed private cloud directory adjacent to executable.
import hashlib, json, os, pathlib, shutil, sys, time
base = pathlib.Path(__file__).parent
args = sys.argv[1:]
operation = next((value for value in args if value in ('cat', 'copyto', 'lsjson')), None)
if operation is None:
    sys.exit(9)
i = args.index(operation)
mode = (base / 'fault').read_text() if (base / 'fault').exists() else ''
if mode == 'read-fails':
    sys.stderr.write('synthetic-secret-placeholder')
    sys.exit(7)
if mode == 'stderr':
    sys.stderr.write('synthetic-secret-placeholder' * 1000)
    sys.exit(7)
if mode == 'timeout':
    time.sleep(5)
if operation == 'lsjson':
    relative = args[i + 1].split(':', 1)[1]
    source = base / 'cloud' / relative
    if not source.is_dir():
        sys.exit(3)
    entries = []
    for path in sorted(source.iterdir()):
        raw = path.read_bytes() if path.is_file() else b''
        entries.append({'Path': path.name, 'Name': path.name, 'IsDir': path.is_dir(),
                        'Size': len(raw), 'ID': 'synthetic-' + path.name[:-5],
                        'Hashes': {'sha256': hashlib.sha256(raw).hexdigest()}})
    if entries and mode.startswith('listing-'):
        if mode == 'listing-missing':
            entries.pop(0)
        elif mode in ('listing-duplicate', 'listing-duplicate-bad-checksum',
                      'listing-duplicate-no-checksum', 'listing-duplicate-bad-size'):
            duplicate = dict(entries[0], ID='synthetic-duplicate-id')
            if mode == 'listing-duplicate-bad-checksum':
                duplicate['Hashes'] = {'sha256': '0' * 64}
            elif mode == 'listing-duplicate-no-checksum':
                duplicate['Hashes'] = {}
            elif mode == 'listing-duplicate-bad-size':
                duplicate['Size'] += 1
            entries.append(duplicate)
        elif mode == 'listing-duplicate-id' and len(entries) > 1:
            entries[1]['ID'] = entries[0]['ID']
        elif mode == 'listing-no-checksum':
            for entry in entries:
                entry.pop('Hashes')
        elif mode == 'listing-empty-checksum':
            for entry in entries:
                entry['Hashes']['sha256'] = ''
        elif mode == 'listing-bad-checksum':
            entries[0]['Hashes']['sha256'] = '0' * 64
        elif mode == 'listing-malformed-checksum':
            entries[0]['Hashes']['sha256'] = None
        elif mode == 'listing-bad-size':
            entries[0]['Size'] += 1
        elif mode == 'listing-bool-size':
            entries[0]['Size'] = True
        elif mode == 'listing-path-escape':
            entries[0]['Path'] = '../' + entries[0]['Name']
        elif mode == 'listing-directory':
            entries[0]['IsDir'] = True
        elif mode == 'listing-malformed':
            entries = {'entries': entries}
    if mode == 'listing-unrelated-huge':
        entries.extend({'Path': 'unrelated-' + str(n), 'Name': 'unrelated-' + str(n),
                        'Unused': 'x' * 4096} for n in range(128))
    unfiltered_bytes = len(json.dumps(entries))
    wanted = None
    listing_args = args[i + 2:]
    if '--files-from-raw' in args:
        selection_path = pathlib.Path(args[args.index('--files-from-raw') + 1])
        wanted = selection_path.read_text().splitlines()
        if isinstance(entries, list):
            entries = [entry for entry in entries if entry.get('Path') in wanted]
        listing_args = ['<wanted-list>' if value == str(selection_path) else value for value in listing_args]
    if mode == 'listing-unrelated-in-output':
        entries.extend([{'Name': 'unrelated-folder', 'IsDir': True},
                        {'Name': 'f' * 64 + '.json', 'Size': False},
                        {'Name': 'f' * 64 + '.json', 'Hashes': None}])
    with (base / 'listings.jsonl').open('a') as stream:
        stream.write(json.dumps({'path': relative, 'args': listing_args, 'wanted': wanted,
                                 'unfiltered_bytes': unfiltered_bytes}) + '\n')
    if mode == 'listing-oversize':
        sys.stdout.write(' ' * (32 * 1024 * 1024 + 1))
    else:
        sys.stdout.write(json.dumps(entries))
elif operation == 'cat':
    relative = args[i + 1].split(':', 1)[1]
    source = base / 'cloud' / relative
    if not source.exists():
        sys.exit(3)
    raw = source.read_bytes()
    if mode == 'oversize':
        raw += b'x' * 65536
    objects = [raw]
    if mode in ('duplicate-names', 'duplicate-corrupt-selection'):
        objects.append(raw)
        if mode == 'duplicate-corrupt-selection' and relative.startswith('objects/sha256/'):
            objects[0] = bytes([raw[0] ^ 1]) + raw[1:]
    if '--no-traverse' in args:
        objects = objects[:1]
    with (base / 'reads.jsonl').open('a') as stream:
        stream.write(json.dumps({'path': relative, 'no_traverse': '--no-traverse' in args,
                                 'selected_objects': len(objects)}) + '\n')
    for raw in objects:
        # rclone cat applies --head per object, not to the combined output.
        if '--head' in args:
            raw = raw[:int(args[args.index('--head') + 1])]
        sys.stdout.buffer.write(raw)
else:
    source = pathlib.Path(args[i + 1])
    relative = args[i + 2].split(':', 1)[1]
    destination = base / 'cloud' / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    refusal = base / 'refuse-upload'
    if refusal.exists() and refusal.read_text() == relative:
        sys.exit(1)
    raw = source.read_bytes()
    if '--immutable' in args and destination.exists() and destination.read_bytes() != raw:
        sys.exit(1)
    if mode != 'false-success':
        destination.write_bytes(raw)
    with (base / 'events.jsonl').open('a') as stream:
        stream.write(json.dumps({'operation': operation, 'path': relative,
                                 'immutable': '--immutable' in args}) + '\n')
'''


class DriveTransferTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.base.chmod(0o700)
        bundle = {name: (SCRIPTS / name).read_bytes()
                  for name in ("literature_drive_transfer.py", "literature_store.py")}
        hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in bundle.items()}
        release_hash = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
        self.release = self.base / release_hash
        self.release.mkdir(mode=0o700)
        for name, raw in bundle.items():
            (self.release / name).write_bytes(raw)
            (self.release / name).chmod(0o444)
        self.release.chmod(0o500)
        self.addCleanup(self.release.chmod, 0o700)
        spec = importlib.util.spec_from_file_location("synthetic_drive_transfer", self.release / "literature_drive_transfer.py")
        self.transfer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.transfer)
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
        self.configs = {}
        for node, role in (("central", "hub"), ("worker", "cache"), ("other", "cache")):
            root = self.base / node
            config = {"schema_version": 1, "role": role, "node": node,
                      "hub": None if role == "hub" else "central",
                      "peers": ["worker", "other"] if role == "hub" else [],
                      "root": str(root), "release": str(self.release),
                      "rclone_binary": str(self.binary), "rclone_sha256": hashlib.sha256(self.binary.read_bytes()).hexdigest(),
                      "rclone_config": str(self.oauth), "remote": "literature-drive",
                      "folder_id": "synthetic-folder-id", "min_free_bytes": 0,
                      "timeout_seconds": 10, "run_timeout_seconds": 60}
            self.store_module = self.transfer.runtime_store(config)
            self.store_module.Store(root).init()
            self.configs[node] = config
        self.source = self.base / "synthetic-source.bin"
        self.source.write_bytes(b"synthetic-publication-payload\n")
        self.source.chmod(0o600)

    def store(self, node):
        return self.store_module.Store(self.configs[node]["root"])

    def add(self, node, kind="pdf", payload=None, identifier="doi:10.1234/synthetic"):
        if payload is not None:
            self.source.write_bytes(payload)
        return self.store(node).import_file(self.source, identifier, kind, "application/pdf" if kind == "pdf" else "text/plain",
                                           "https://example.invalid/publication", "unknown",
                                           acquired_at="2026-01-01T00:00:00Z")

    def sync(self, node, selected=None):
        return self.transfer.run(self.configs[node], selected=selected)

    def config_file(self, node):
        path = self.auth / (node + ".json")
        path.write_bytes(self.transfer.encoded(self.configs[node]))
        path.chmod(0o600)
        return path

    def cli(self, node, *args):
        return subprocess.run(["/usr/bin/python3", "-E", "-s", "-B",
                               str(self.release / "literature_drive_transfer.py"),
                               "--config", str(self.config_file(node)), *args],
                              capture_output=True, timeout=30,
                              env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}, cwd="/")

    def cloud_snapshot(self):
        return {str(path.relative_to(self.cloud)): path.read_bytes()
                for path in self.cloud.rglob("*") if path.is_file()}

    def verified_head(self, node):
        pointer = json.loads((self.cloud / self.transfer.remote_path("head", node=node)).read_bytes())
        sha = pointer["manifest_sha256"]
        raw = (self.cloud / self.transfer.remote_path("manifest", sha, node)).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), sha)
        return sha, json.loads(raw)["records"]

    def recovery_setup(self, count=1):
        self.add("worker", payload=b"baseline")
        self.sync("worker")
        self.add("central", payload=b"unrelated incoming item")
        self.sync("central")
        base = self.verified_head("worker")[1]
        selected = []
        for number in range(count):
            self.source.write_bytes(("example " + str(number)).encode())
            record = self.store("worker").import_file(
                self.source, "doi:10.1234/test-" + str(number), "pdf", "application/pdf",
                "https://example.invalid/paper", "open-access", license="CC BY 4.0",
                acquired_at="2026-01-01T00:00:00Z")
            selected.append(self.store_module.record_hash(record))
        return base, selected

    def recovery_args(self, base, selected, limit=1):
        cfg = self.transfer.validate_config(self.configs["worker"])
        path = self.auth / "recovery.json"
        raw = self.transfer.encoded(dict(
            schema_version=1, node="worker", approved_records=selected, base_records=base,
            config_sha256=hashlib.sha256(self.transfer.encoded(cfg)).hexdigest()))
        path.write_bytes(raw)
        path.chmod(0o600)
        return ("sync", "--publish-limit", str(limit), "--recovery-plan", str(path),
                "--recovery-sha256", hashlib.sha256(raw).hexdigest())

    def test_receive_one_is_local_only_and_resumes_with_unpublished_work(self):
        held = self.add("worker", payload=b"pending review")
        pdf = self.add("central", payload=b"on demand")
        abstract = self.add("central", kind="abstract", payload=b"cached text")
        self.sync("central")
        baseline = self.cloud_snapshot()
        hub_head, keys = self.verified_head("central")
        worker = self.store("worker")
        pending = self.store_module.record_hash(held)
        for count, status in ((1, "partial"), (2, "ok"), (2, "ok")):
            result = self.cli("worker", "receive", "--limit", "1")
            self.assertEqual(result.returncode, 0, result.stderr)
            receipt = json.loads(result.stdout)
            self.assertEqual(receipt["status"], status)
            self.assertEqual(receipt["scope"], "incoming-only")
            self.assertEqual(receipt["hub_manifest_sha256"], hub_head)
            self.assertEqual(receipt["remaining_incoming_records"], 2 - count)
            self.assertEqual(receipt["remaining_publication_records"], 1)
            self.assertEqual(receipt["excluded_outgoing"], 1)
            self.assertEqual(receipt["added_to_manifest"], 0)
            self.assertEqual(receipt["uploaded_objects"], 0)
            self.assertFalse(any(k.startswith("upload") for k in receipt["transfer_calls"]))
            self.assertEqual(set(worker.records()), {pending, *keys[:count]})
            self.assertEqual(self.cloud_snapshot(), baseline)
        self.assertEqual(worker.object_path(abstract["object_sha256"]).read_bytes(), b"cached text")
        self.assertFalse(worker.has_object_file(pdf["object_sha256"]))

    def test_receive_validates_each_existing_record_once_and_times_the_attempt(self):
        template = self.add("worker", payload=b"local only", identifier="doi:10.1234/local")
        worker = self.store("worker")
        worker.install_records([dict(template, identifiers=["doi:10.1234/local-%d" % i])
                                for i in range(128)])
        before = worker.records()
        for i in range(4):
            self.add("central", identifier="doi:10.1234/incoming-%d" % i, payload=b"incoming")
        self.sync("central")
        remote = self.cloud_snapshot()
        validations = []
        load = self.transfer.runtime_store

        def observe(*args, **kwargs):
            module = load(*args, **kwargs)
            validate = module.validate_record

            def count(row):
                if row["object_sha256"] == template["object_sha256"]:
                    validations.append(row["identifiers"][0])
                validate(row)

            module.validate_record = count
            return module

        args = ["--config", str(self.config_file("worker")), "receive", "--limit", "4"]
        with mock.patch.object(self.transfer, "runtime_store", side_effect=observe), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(self.transfer.main(args), 0)
        self.assertCountEqual(validations, [row["identifiers"][0] for row in before.values()])
        receipt = json.loads(output.getvalue())
        self.assertEqual(receipt, json.loads((worker.root / ".drive-transfer/status.json").read_bytes()))
        self.assertEqual(receipt["status"], "ok")
        self.assertEqual(receipt["uploaded_objects"], 0)
        self.assertEqual(self.cloud_snapshot(), remote)
        self.assertEqual(worker.records(), {**before, **self.store("central").records()})
        timing = receipt["timings"]
        self.assertEqual(set(timing["drive_seconds"]), set(receipt["transfer_calls"]))
        for field in ("catalog_seconds", "install_seconds", "verification_seconds", "preflight_seconds"):
            self.assertGreater(timing[field], 0)
        self.assertGreaterEqual(timing["writer_wait_seconds"], 0)
        self.assertGreater(timing["total_seconds"], sum(timing["drive_seconds"].values()))

    def test_receive_times_final_cached_abstract_check_on_failure(self):
        self.add("central", kind="abstract")
        self.sync("central")
        cfg = self.configs["worker"]
        first = self.transfer.run(cfg, "receive", receive_limit=1)
        self.assertEqual(first["status"], "ok")
        before = self.cloud_snapshot()
        monotonic = self.transfer.time.monotonic
        offset = 0

        def slow_failure(store, record):
            nonlocal offset
            offset += 2
            return False

        with mock.patch.object(self.transfer, "time", wraps=self.transfer.time) as clock, \
                mock.patch.object(self.transfer, "have_object", side_effect=slow_failure) as check:
            clock.monotonic.side_effect = lambda: monotonic() + offset
            with self.assertRaisesRegex(self.transfer.TransferError, "required local object") as failure:
                self.transfer.run(cfg, "receive", receive_limit=1)
        check.assert_called_once()
        receipt = failure.exception.transfer_receipt
        self.assertEqual(receipt["starting_incoming_records"], 0)
        self.assertGreaterEqual(receipt["timings"]["verification_seconds"], 2)
        self.assertEqual(receipt, json.loads((self.base / "worker/.drive-transfer/status.json").read_bytes()))
        self.assertEqual(self.cloud_snapshot(), before)

    def test_receive_distinguishes_conflicting_sizes_from_catalog_overflow(self):
        incoming = self.add("central")
        self.sync("central")
        worker = self.store("worker")
        worker.install_records([dict(incoming, size_bytes=incoming["size_bytes"] + 1)])
        local, remote = worker.records(), self.cloud_snapshot()
        # Exercise the small catalog bound before the first status file exists.
        for limit, reason in ((len(self.transfer.encoded(local)) - 1, "Catalog exceeds its bound"),
                              (self.transfer.MAX_CATALOG, "Conflicting object sizes")):
            with self.subTest(reason=reason), mock.patch.object(self.transfer, "MAX_CATALOG", limit):
                with self.assertRaises(self.transfer.TransferError) as failure:
                    self.transfer.run(self.configs["worker"], "receive", receive_limit=1)
                receipt = failure.exception.transfer_receipt
                self.assertEqual(receipt["reason"], reason)
                self.assertEqual(receipt, json.loads((worker.root / ".drive-transfer/status.json").read_bytes()))
                self.assertNotIn(incoming["object_sha256"], json.dumps(receipt))
                self.assertEqual(worker.records(), local)
                self.assertEqual(self.cloud_snapshot(), remote)

    def test_receive_rechecks_concurrent_conflict_under_writer_lock(self):
        incoming = self.add("central")
        self.sync("central")
        before = self.cloud_snapshot()
        conflicting = dict(incoming, size_bytes=incoming["size_bytes"] + 1)
        worker = self.store("worker")

        class AnotherWriter(self.transfer.RcloneTransport):
            def read(self, path, limit, missing=False):
                data = super().read(path, limit, missing)
                if path.startswith("records/"):
                    worker.install_records([conflicting])
                return data

        with self.assertRaisesRegex(self.transfer.TransferError, "Conflicting object sizes") as failure:
            self.transfer.run(self.configs["worker"], "receive", receive_limit=1,
                              transport_factory=AnotherWriter)
        receipt = failure.exception.transfer_receipt
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["reason"], "Conflicting object sizes")
        self.assertEqual(receipt["remaining_incoming_records"], 1)
        self.assertIn("read_records", receipt["timings"]["drive_seconds"])
        self.assertEqual(list(worker.records().values()), [conflicting])
        self.assertEqual(self.cloud_snapshot(), before)

    def test_receive_timings_survive_failed_provider_and_preflight(self):
        (self.base / "fault").write_text("read-fails")
        result = self.cli("worker", "receive", "--limit", "1")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn(b"synthetic-secret", result.stderr)
        failure = json.loads(result.stderr.splitlines()[-1])
        self.assertEqual(failure["status"], "failed")
        self.assertGreater(failure["timings"]["drive_seconds"]["read_heads"], 0)
        self.assertGreater(failure["timings"]["total_seconds"], 0)
        self.assertEqual(failure, json.loads((self.base / "worker/.drive-transfer/status.json").read_bytes()))
        self.configs["worker"]["rclone_sha256"] = "0" * 64
        refused = self.cli("worker", "receive", "--limit", "1")
        self.assertEqual(refused.returncode, 1)
        event = json.loads(refused.stderr.splitlines()[-1])
        self.assertEqual(event["phase"], "preflight")
        self.assertEqual(event["timings"]["preflight_seconds"], event["timings"]["total_seconds"])

    def test_receive_catchup_preserves_checkpoints_and_excludes_outgoing(self):
        held = self.add("worker", payload=b"held")
        for i in range(6):
            self.add("central", identifier="doi:10.1234/backlog-%d" % i)
        self.sync("central")
        before = self.cloud_snapshot()
        keys = self.verified_head("central")[1]
        cfg = dict(self.configs["worker"], run_timeout_seconds=300)

        class StopAfterFirstRecord(self.transfer.RcloneTransport):
            def read(self, path, limit, missing=False):
                data = super().read(path, limit, missing)
                if path.startswith("records/"):
                    self.deadline = 0
                return data

        first = self.transfer.run(cfg, "receive", receive_limit=4, transport_factory=StopAfterFirstRecord)
        self.assertEqual(first["checkpoint_reserve_seconds"], 30)
        self.assertEqual(first["stop_reason"], "checkpoint_reserve")
        self.assertEqual(first["remaining_incoming_records"], 5)
        pending = self.store_module.record_hash(held)
        self.assertEqual(set(self.store("worker").records()), {pending, keys[0]})
        for count, reads, status in ((5, 4, "partial"), (6, 1, "ok"), (6, 0, "ok")):
            result = self.cli("worker", "receive", "--limit", "4")
            self.assertEqual(result.returncode, 0, result.stderr)
            receipt = json.loads(result.stdout)
            self.assertEqual(receipt["status"], status)
            self.assertEqual(receipt["transfer_calls"].get("read_records", 0), reads)
            self.assertEqual(receipt["excluded_outgoing"], 1)
            self.assertEqual(receipt["uploaded_objects"], 0)
            self.assertEqual(set(self.store("worker").records()), {pending, *keys[:count]})
            self.assertEqual(self.cloud_snapshot(), before)

    def test_receive_bounds_final_audit_when_provider_omits_hashes(self):
        for i in range(3):
            self.add("central", identifier="doi:10.1234/warm-%d" % i)
        self.sync("central")
        self.store("worker").install_records(self.store("central").records().values())
        (self.base / "fault").write_text("listing-no-checksum")
        result = self.transfer.run(self.configs["worker"], "receive", receive_limit=1)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["stop_reason"], "verification_limit")
        self.assertEqual(result["remaining_unverified_records"], 3)
        self.assertNotIn("read_records", result["transfer_calls"])
        self.assertEqual(self.transfer.run(self.configs["worker"], "receive", receive_limit=3)["status"], "ok")

    def test_receive_defers_audit_at_deadline_after_install_and_between_reads(self):
        for i in range(3):
            self.add("central", identifier="doi:10.1234/audit-%d" % i)
        self.sync("central")
        before = self.cloud_snapshot()
        records = self.store("central").records()
        self.store("worker").install_records(list(records.values())[:2])
        (self.base / "fault").write_text("listing-no-checksum")

        class ExpireAfterRead(self.transfer.RcloneTransport):
            def read(self, path, limit, missing=False):
                data = super().read(path, limit, missing)
                if path.startswith("records/"):
                    self.deadline = 0
                return data

        # First the last missing record is installed. On the next run the
        # same deadline is reached after the first of three audit reads.
        for incoming in (1, 0):
            receipt = self.transfer.run(self.configs["worker"], "receive", receive_limit=4,
                                        transport_factory=ExpireAfterRead)
            self.assertEqual(receipt["starting_incoming_records"], incoming)
            self.assertEqual(receipt["remaining_incoming_records"], 0)
            self.assertEqual(receipt["status"], "partial")
            self.assertEqual(receipt["stop_reason"], "checkpoint_reserve")
            self.assertEqual(receipt["remaining_unverified_records"], 2)
            self.assertEqual(receipt["transfer_calls"]["read_records"], 1)
            self.assertEqual(self.store("worker").records(), records)
        result = self.transfer.run(self.configs["worker"], "receive", receive_limit=4)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["transfer_calls"]["read_records"], 3)
        self.assertEqual(self.cloud_snapshot(), before)

    def test_receive_refuses_unsafe_modes_and_missing_hub(self):
        self.add("worker")
        for node, args in (("worker", []), ("worker", ["--limit", "0"]), ("worker", ["--limit", "101"]),
                           ("worker", ["--limit", "1", "--publish-limit", "1"]),
                           ("worker", ["--limit", "1", "--recovery-plan", "example"]),
                           ("central", ["--limit", "1"]), ("worker", ["--limit", "1"])):
            with self.subTest(node=node, args=args):
                self.assertNotEqual(self.cli(node, "receive", *args).returncode, 0)
                self.assertEqual(self.cloud_snapshot(), {})
        for mode in ({"receive_limit": True}, {"receive_limit": 1, "plan_path": self.source},
                     {"receive_limit": 1, "selected": "0"*64}, {"receive_limit": 1, "publish_limit": 1}):
            with self.assertRaises(self.transfer.TransferError):
                self.transfer.run(self.configs["worker"], operation="receive", **mode)

    def test_receive_keeps_existing_manifest_and_forbids_transport_writes(self):
        self.recovery_setup()
        baseline = self.cloud_snapshot()
        result = self.cli("worker", "receive", "--limit", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["status"], "ok")
        self.assertEqual(receipt["excluded_outgoing"], 1)
        self.assertEqual(receipt["manifest_sha256"], self.verified_head("worker")[0])
        self.assertEqual(self.cloud_snapshot(), baseline)
        transport = self.transfer.RcloneTransport(self.transfer.validate_config(self.configs["worker"]), self.base)
        transport.receive_only = True
        for command in ("copyto", "copy", "delete"):
            with self.assertRaisesRegex(self.transfer.TransferError, "refuses remote writes"):
                transport.run([command], io.BytesIO(), 1)

    def test_recovery_outgoing_canary(self):
        base, selected = self.recovery_setup()
        self.add("worker", payload=b"never approved")
        before = set(self.store("worker").records())
        result = self.cli("worker", *self.recovery_args(base, selected))
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["scope"], "approved-outgoing")
        self.assertGreater(receipt["remaining_incoming_records"], 0)
        self.assertEqual(receipt["recovery_remaining"], 0)
        self.assertEqual(receipt["excluded_outgoing"], 1)
        self.assertEqual(receipt["added_to_manifest"], 1)
        self.assertEqual(self.verified_head("worker")[1], sorted(base + selected))
        self.assertEqual(set(self.store("worker").records()), before)
        row = self.store("worker").records()[selected[0]]
        self.assertEqual((self.cloud / "records" / (selected[0] + ".json")).read_bytes(),
                         self.store_module.canonical_bytes(row))
        self.assertEqual((self.cloud / "objects/sha256" / row["object_sha256"]).read_bytes(), b"example 0")

    def test_recovery_checkpoint_and_resume_with_detached_object(self):
        base, selected = self.recovery_setup(2)
        args = self.recovery_args(base, selected, 2)
        refusal = self.base / "refuse-upload"
        refusal.write_text(self.transfer.remote_path("record", selected[1]))
        failed = self.cli("worker", *args)
        self.assertEqual(failed.returncode, 1)
        status = json.loads((self.store("worker").root / ".drive-transfer/status.json").read_bytes())
        self.assertEqual((status["added_to_manifest"], status["recovery_remaining"]), (1, 1))
        self.assertEqual(self.verified_head("worker")[1], sorted(base + selected[:1]))
        refusal.unlink()
        result = self.cli("worker", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual((receipt["added_to_manifest"], receipt["uploaded_objects"]), (1, 0))
        self.assertEqual(self.verified_head("worker")[1], sorted(base + selected))
        events = self.base / "events.jsonl"
        saved = events.read_bytes()
        replay = self.cli("worker", *args)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(json.loads(replay.stdout)["added_to_manifest"], 0)
        self.assertEqual(json.loads(replay.stdout)["verified_prior_records"], 2)
        obj = self.store("worker").records()[selected[0]]["object_sha256"]
        (self.cloud / self.transfer.remote_path("object", obj)).write_bytes(b"corrupt!!")
        self.assertEqual(self.cli("worker", *args).returncode, 1)
        self.assertEqual(events.read_bytes(), saved)

    def test_recovery_requires_intact_inherited_payloads_before_writing(self):
        base, selected = self.recovery_setup()
        args = self.recovery_args(base, selected)
        obj = self.store("worker").records()[base[0]]["object_sha256"]
        path = self.cloud / self.transfer.remote_path("object", obj)
        path.unlink()
        events = self.base / "events.jsonl"
        saved = events.read_bytes()
        for damaged in (None, b"bad hash"):
            if damaged is not None:
                path.write_bytes(damaged)
            before = self.cloud_snapshot()
            self.assertEqual(self.cli("worker", *args).returncode, 1)
            self.assertEqual(before, self.cloud_snapshot())
            self.assertEqual(events.read_bytes(), saved)

    def test_recovery_rights_screen(self):
        data = dict(rights="open-access", source_url="https://example.invalid/paper", license="CC0-1.0")
        self.assertTrue(self.transfer.recovery_rights(data))
        for change in (dict(rights="licensed"), dict(rights="unknown"), dict(source_url=""),
                       dict(license=""), dict(license="CC BY-NC-ND 4.0"), dict(license="custom")):
            self.assertFalse(self.transfer.recovery_rights({**data, **change}))

    def test_recovery_preserves_detached_bytes_and_checks_damaged_object(self):
        base, selected = self.recovery_setup()
        args = self.recovery_args(base, selected)
        refusal = self.base / "refuse-upload"
        refusal.write_text("heads/worker.json")
        self.assertEqual(self.cli("worker", *args).returncode, 1)
        refusal.unlink()
        self.assertEqual(self.verified_head("worker")[1], base)
        obj = self.store("worker").records()[selected[0]]["object_sha256"]
        file = self.cloud / self.transfer.remote_path("object", obj)
        raw = file.read_bytes()
        file.write_bytes(b"x" * len(raw))
        before = self.cloud_snapshot()
        self.assertEqual(self.cli("worker", *args).returncode, 1)
        self.assertEqual(before, self.cloud_snapshot())
        file.write_bytes(raw)
        events = self.base / "events.jsonl"
        prior = events.stat().st_size
        result = self.cli("worker", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        paths = [json.loads(line)["path"] for line in events.read_bytes()[prior:].splitlines()]
        self.assertFalse(any(p.startswith(("records/", "objects/")) for p in paths))
        self.assertEqual(self.verified_head("worker")[1], sorted(base + selected))

    def test_recovery_rejects_unsafe_or_unapproved_inputs(self):
        base, selected = self.recovery_setup()
        unknown = self.store_module.record_hash(self.add("worker", payload=b"unknown"))
        before = self.cloud_snapshot()
        for prior, keys in ((base, [unknown]), (base, []), (base, selected * 2),
                            (["f" * 64], selected), (base, ["0" * 64])):
            result = self.cli("worker", *self.recovery_args(prior, keys))
            self.assertEqual(result.returncode, 1, (prior, keys))
        args = self.recovery_args(base, selected)
        for invalid in (args[:-2], args[:-1] + ("f" * 64,), args[:1] + args[3:]):
            self.assertEqual(self.cli("worker", *invalid).returncode, 1)
        self.configs["worker"]["folder_id"] = "different-synthetic-id"
        self.assertEqual(self.cli("worker", *args).returncode, 1)
        self.assertEqual(before, self.cloud_snapshot())

    def test_recovery_lock_wait_does_not_overwrite_owner(self):
        base, selected = self.recovery_setup()
        self.configs["worker"]["lock_wait_seconds"] = 1
        args = self.recovery_args(base, selected)
        state = self.store("worker").root / ".drive-transfer"
        before = (state / "status.json").read_bytes()
        with self.transfer.operation_lock(state):
            failed = self.cli("worker", *args)
        self.assertEqual(failed.returncode, 1)
        event, = (state / "failures").glob("*.json")
        receipt = json.loads(event.read_bytes())
        self.assertEqual(receipt["reason"], "lock_wait_timeout")
        self.assertGreaterEqual(receipt["lock_wait_seconds"], 1)
        self.assertEqual(before, (state / "status.json").read_bytes())
        self.assertEqual(self.verified_head("worker")[1], base)

    def test_periodic_one_record_cli_canary(self):
        record = self.add("central")
        sha = self.store_module.record_hash(record)
        result = self.cli("central", "sync", "--publish-limit", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        status = self.store("central").root / ".drive-transfer/status.json"
        self.assertEqual(receipt, json.loads(status.read_bytes()))
        self.assertEqual((receipt["status"], receipt["scope"], receipt["added_to_manifest"]),
                         ("ok", "bounded-catalog", 1))
        self.assertEqual((receipt["remaining_incoming_records"], receipt["remaining_publication_records"]), (0, 0))
        self.assertEqual(self.verified_head("central"), (receipt["manifest_sha256"], [sha]))
        self.assertEqual((self.cloud / self.transfer.remote_path("record", sha)).read_bytes(),
                         self.store_module.canonical_bytes(record))
        self.assertEqual((self.cloud / self.transfer.remote_path("object", record["object_sha256"])).read_bytes(),
                         self.source.read_bytes())
        reads = [json.loads(line)["path"] for line in (self.base / "reads.jsonl").read_text().splitlines()]
        self.assertIn(self.transfer.remote_path("object", record["object_sha256"]), reads)
        self.assertIn(self.transfer.remote_path("record", sha), reads)

    def test_periodic_checkpoints_previous_unit_on_failure_and_continues_via_cli(self):
        records = [self.add("central", identifier="doi:10.1234/entry-" + str(i)) for i in range(3)]
        hashes = sorted(map(self.store_module.record_hash, records))
        refusal = self.base / "refuse-upload"
        refusal.write_text(self.transfer.remote_path("record", hashes[1]))
        self.assertEqual(self.cli("central", "sync", "--publish-limit", "3").returncode, 1)
        status = self.store("central").root / ".drive-transfer/status.json"
        failed = json.loads(status.read_bytes())
        self.assertEqual((failed["status"], failed["added_to_manifest"], failed["remaining_publication_records"]),
                         ("failed", 1, 2))
        self.assertEqual(self.verified_head("central"), (failed["manifest_sha256"], hashes[:1]))
        refusal.unlink()
        for count in (2, 3):
            result = self.cli("central", "sync", "--publish-limit", "1")
            self.assertEqual(result.returncode, 0, result.stderr)
            receipt = json.loads(result.stdout)
            self.assertEqual(self.verified_head("central"), (receipt["manifest_sha256"], hashes[:count]))
            self.assertEqual(receipt["remaining_publication_records"], 3 - count)
            self.assertEqual(receipt["status"], "ok" if count == 3 else "partial")
        before = self.cloud_snapshot()
        replay = self.cli("central", "sync", "--publish-limit", "3")
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(json.loads(replay.stdout)["added_to_manifest"], 0)
        self.assertEqual(self.cloud_snapshot(), before)

    def test_periodic_cold_peer_records_forwarded_and_discovered_with_on_demand_objects(self):
        records = [self.add("worker", kind=kind, identifier="doi:10.1234/" + kind, payload=kind.encode())
                   for kind in ("pdf", "abstract")]
        hashes = sorted(map(self.store_module.record_hash, records))
        self.assertEqual(self.cli("worker", "sync", "--publish-limit", "2").returncode, 0)
        for i in (1, 2):
            result = self.cli("central", "sync", "--publish-limit", "1")
            self.assertEqual(result.returncode, 0, result.stderr)
            receipt = json.loads(result.stdout)
            self.assertEqual((receipt["remaining_incoming_records"], receipt["remaining_publication_records"]),
                             (2 - i, 2 - i))
            self.assertEqual(self.verified_head("central"), (receipt["manifest_sha256"], hashes[:i]))
            self.assertEqual(set(self.store("central").records()), set(hashes[:i]))
            self.assertEqual((receipt["downloaded_objects"], receipt["uploaded_objects"]), (1, 0))
        for i in (1, 2):
            result = self.cli("other", "sync", "--publish-limit", "1")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["remaining_incoming_records"], 2 - i)
            self.assertEqual(set(self.store("other").records()), set(hashes[:i]))
        self.assertFalse(self.transfer.have_object(self.store("other"), records[0]))
        self.assertEqual(self.store("other").object_path(records[1]["object_sha256"]).read_bytes(), b"abstract")
        self.assertEqual(self.verified_head("other")[1], [])

    def test_periodic_forwarding_rechecks_existing_remote_payload_before_head(self):
        record = self.add("central")
        self.add("worker")
        self.sync("worker")
        path = self.cloud / self.transfer.remote_path("object", record["object_sha256"])
        path.write_bytes(b"x" * record["size_bytes"])
        result = self.cli("central", "sync", "--publish-limit", "1")
        self.assertEqual(result.returncode, 1)
        self.assertFalse((self.cloud / self.transfer.remote_path("head", node="central")).exists())

    def test_periodic_restores_previous_hub_head_before_extending_it(self):
        original = self.add("central")
        self.sync("central")
        old_head = self.verified_head("central")
        root = self.base / "restored"
        self.configs["central"]["root"] = str(root)
        self.store("central").init()
        new = self.add("central", identifier="doi:10.1234/new", payload=b"Another synthetic publication")
        first = self.cli("central", "sync", "--publish-limit", "1")
        self.assertEqual(first.returncode, 0, first.stderr)
        receipt = json.loads(first.stdout)
        self.assertEqual((receipt["status"], receipt["downloaded_objects"], receipt["added_to_manifest"]),
                         ("partial", 1, 0))
        self.assertEqual(self.verified_head("central"), old_head)
        self.assertTrue(self.transfer.have_object(self.store("central"), original))
        second = self.cli("central", "sync", "--publish-limit", "1")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout)["status"], "ok")
        self.assertEqual(set(self.verified_head("central")[1]), set(map(self.store_module.record_hash, [original, new])))

    def test_periodic_settled_catalog_without_server_hash_requires_canonical_body(self):
        record = self.add("central")
        self.sync("central")
        path = self.cloud / self.transfer.remote_path("record", self.store_module.record_hash(record))
        raw = path.read_bytes()
        path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
        (self.base / "fault").write_text("listing-no-checksum")
        self.assertEqual(self.cli("central", "sync", "--publish-limit", "1").returncode, 1)
        status = self.store("central").root / ".drive-transfer/status.json"
        self.assertEqual(json.loads(status.read_bytes())["status"], "failed")

    def test_periodic_head_extension_verifies_inherited_record_before_new_writes(self):
        old = self.add("central")
        self.sync("central")
        old_head = self.verified_head("central")
        old_sha = self.store_module.record_hash(old)
        path = self.cloud / self.transfer.remote_path("record", old_sha)
        raw = path.read_bytes()
        self.add("central", identifier="doi:10.1234/next", payload=b"Next synthetic publication")
        path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
        (self.base / "fault").write_text("listing-no-checksum")
        before = self.cloud_snapshot()
        result = self.cli("central", "sync", "--publish-limit", "1")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.verified_head("central"), old_head)
        self.assertEqual(self.cloud_snapshot(), before)
        path.write_bytes(raw)
        (self.base / "fault").unlink()
        reads = self.base / "reads.jsonl"
        reads.write_text("")
        result = self.cli("central", "sync", "--publish-limit", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.verified_head("central")[1]), 2)
        self.assertNotIn(self.transfer.remote_path("record", old_sha),
                         [json.loads(line)["path"] for line in reads.read_text().splitlines()])

    def test_periodic_one_shared_restore_settles_warm_records_but_keeps_cold_metadata_pending(self):
        records = [self.add("central", kind="abstract", identifier=f"doi:10.1234/abstract-{i}") for i in range(2)]
        self.sync("central")
        cache = self.store("worker")
        cache.install_records(records)
        obj = records[0]["object_sha256"]
        status = cache.root / ".drive-transfer/status.json"
        cloud_object = self.cloud / self.transfer.remote_path("object", obj)
        original = cloud_object.read_bytes()
        cloud_object.write_bytes(b"x" * len(original))
        self.assertEqual(self.cli("worker", "sync", "--publish-limit", "1").returncode, 1)
        self.assertEqual(json.loads(status.read_bytes())["status"], "failed")
        with self.assertRaises(FileNotFoundError):
            cache.object_path(obj)
        cloud_object.write_bytes(original)
        first = self.cli("worker", "sync", "--publish-limit", "1")
        self.assertEqual(first.returncode, 0, first.stderr)
        receipt = json.loads(status.read_bytes())
        self.assertEqual(json.loads(first.stdout), receipt)
        self.assertEqual((receipt["status"], receipt["downloaded_objects"], receipt["remaining_incoming_records"]),
                         ("ok", 1, 0))
        self.assertEqual(cache.object_path(obj).read_bytes(), self.source.read_bytes())

        records.extend(self.add("central", kind="abstract", identifier=f"doi:10.1234/abstract-{i}") for i in (2, 3))
        self.sync("central")
        cache.object_path(obj).unlink()
        second = self.cli("worker", "sync", "--publish-limit", "1")
        self.assertEqual(second.returncode, 0, second.stderr)
        receipt = json.loads(status.read_bytes())
        self.assertEqual(json.loads(second.stdout), receipt)
        missing_metadata = set(map(self.store_module.record_hash, records)) - cache.records().keys()
        self.assertTrue(missing_metadata)
        self.assertEqual((receipt["status"], receipt["downloaded_objects"], receipt["remaining_incoming_records"]),
                         ("partial", 1, len(missing_metadata)))
        self.assertEqual(cache.object_path(obj).read_bytes(), self.source.read_bytes())

    def test_periodic_pending_hub_publication_precedes_unrelated_payload_audit(self):
        warm = self.add("central")
        self.sync("central")
        hub = self.store("central")
        warm_path = hub.object_path(warm["object_sha256"])
        original = warm_path.read_bytes()
        records = [self.add("central", identifier=f"doi:10.1234/pending-{i}", payload=f"synthetic-{i}".encode())
                   for i in (1, 2)]
        warm_path.write_bytes(b"x" * len(original))
        first = self.cli("central", "sync", "--publish-limit", "1")
        self.assertEqual(first.returncode, 0, first.stderr)
        receipt = json.loads(first.stdout)
        self.assertEqual((receipt["status"], receipt["remaining_publication_records"]), ("partial", 1))
        warm_sha = self.store_module.record_hash(warm)
        pending = sorted(map(self.store_module.record_hash, records))
        self.assertEqual(self.verified_head("central"), (receipt["manifest_sha256"], sorted([warm_sha, pending[0]])))
        warm_path.write_bytes(original)
        second = self.cli("central", "sync", "--publish-limit", "1")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout)["status"], "ok")
        previous = self.verified_head("central")
        warm_path.write_bytes(b"x" * len(original))
        self.assertEqual(self.cli("central", "sync", "--publish-limit", "1").returncode, 1)
        self.assertEqual(json.loads((hub.root / ".drive-transfer/status.json").read_bytes())["status"], "failed")
        self.assertEqual(self.verified_head("central"), previous)

    def test_periodic_cache_hashes_the_selected_publication_before_advertising(self):
        records = sorted((self.add("worker", identifier=f"doi:10.1234/local-{i}", payload=f"local-{i}".encode())
                          for i in (1, 2)), key=self.store_module.record_hash)
        first, corrupt = records
        cache = self.store("worker")
        corrupt_path = cache.object_path(corrupt["object_sha256"])
        corrupt_path.write_bytes(b"x" * corrupt["size_bytes"])
        result = self.cli("worker", "sync", "--publish-limit", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual((receipt["status"], receipt["remaining_publication_records"]), ("partial", 1))
        head = self.verified_head("worker")
        self.assertEqual(head, (receipt["manifest_sha256"], [self.store_module.record_hash(first)]))
        cloud_object = self.cloud / self.transfer.remote_path("object", first["object_sha256"])
        self.assertEqual(hashlib.sha256(cloud_object.read_bytes()).hexdigest(), first["object_sha256"])
        self.assertEqual(self.cli("worker", "sync", "--publish-limit", "1").returncode, 1)
        self.assertEqual(json.loads((cache.root / ".drive-transfer/status.json").read_bytes())["status"], "failed")
        self.assertEqual(self.verified_head("worker"), head)

    def test_periodic_selection_and_bounds_rejected_before_transport(self):
        for args in (("--publish-limit", "0"), ("--publish-limit", "101"),
                     ("--publish-limit", "1", "--record-sha256", "a" * 64)):
            with self.subTest(args=args):
                self.assertNotEqual(self.cli("central", "sync", *args).returncode, 0)
        self.assertEqual(self.cloud_snapshot(), {})

    def test_one_synthetic_canary_runs_cli_and_preserves_on_demand_upload_and_get(self):
        record = self.add("worker")
        sha = self.store_module.record_hash(record)
        result = self.cli("worker", "sync", "--record-sha256", sha)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["scope"], "single-record")
        self.assertEqual((self.cloud / "objects" / "sha256" / record["object_sha256"]).read_bytes(), self.source.read_bytes())
        events = [json.loads(line) for line in (self.base / "events.jsonl").read_text().splitlines()]
        self.assertTrue(events[0]["path"].startswith("objects/sha256/"))
        self.assertTrue(events[-1]["path"].startswith("heads/"))
        self.assertFalse(events[-1]["immutable"])
        self.assertTrue(all(event["immutable"] for event in events[:-1]))
        self.assertEqual(self.cli("central", "sync", "--record-sha256", sha).returncode, 0)
        self.assertEqual(self.store("central").object_path(record["object_sha256"]).read_bytes(), self.source.read_bytes())
        self.assertEqual(self.cli("other", "sync").returncode, 0)
        self.assertIn(sha, self.store("other").records())
        with self.assertRaises(FileNotFoundError):
            self.store("other").object_path(record["object_sha256"])
        fetched = self.cli("other", "get", "--id", "doi:10.1234/synthetic", "--kind", "pdf")
        self.assertEqual(fetched.returncode, 0, fetched.stderr)
        self.assertEqual(self.store("other").object_path(record["object_sha256"]).read_bytes(), self.source.read_bytes())
        for node in self.configs:
            status = Path(self.configs[node]["root"]) / ".drive-transfer" / "status.json"
            self.assertEqual(json.loads(status.read_bytes())["status"], "ok")
            self.assertEqual(status.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(b"synthetic-token-placeholder", status.read_bytes())

    def test_abstracts_arrive_with_catalog_and_replay_is_idempotent(self):
        record = self.add("central", kind="abstract", payload=b"Synthetic abstract\n")
        self.sync("central")
        self.sync("worker")
        self.assertEqual(self.store("worker").object_path(record["object_sha256"]).read_bytes(), b"Synthetic abstract\n")
        before = {str(path.relative_to(self.cloud)): path.read_bytes() for path in self.cloud.rglob("*") if path.is_file()}
        self.sync("worker")
        after = {str(path.relative_to(self.cloud)): path.read_bytes() for path in self.cloud.rglob("*") if path.is_file()}
        self.assertEqual(before, after)

    def test_full_catalog_one_record_cli_canary_verifies_remote_metadata_and_persistence(self):
        record = self.add("central")
        sha = self.store_module.record_hash(record)
        raw = self.store_module.canonical_bytes(record)
        result = self.cli("central", "sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.cloud / self.transfer.remote_path("record", sha)).read_bytes(), raw)
        self.assertEqual((self.cloud / self.transfer.remote_path("object", record["object_sha256"])).read_bytes(),
                         self.source.read_bytes())
        # Cold import must read the new body, even when listing supplies its hash.
        reads = self.base / "reads.jsonl"
        reads.write_text("")
        cold = self.cli("worker", "sync")
        self.assertEqual(cold.returncode, 0, cold.stderr)
        paths = [json.loads(line)["path"] for line in reads.read_text().splitlines()]
        self.assertIn(self.transfer.remote_path("record", sha), paths)
        self.assertEqual(self.store("worker").records(), {sha: record})
        self.assertFalse(self.transfer.have_object(self.store("worker"), record))
        before = self.cloud_snapshot()
        reads.write_text("")
        (self.base / "listings.jsonl").write_text("")
        warm = self.cli("worker", "sync")
        self.assertEqual(warm.returncode, 0, warm.stderr)
        receipt = json.loads(warm.stdout)
        status = Path(self.configs["worker"]["root"]) / ".drive-transfer/status.json"
        self.assertEqual(json.loads(status.read_bytes()), receipt)
        self.assertEqual((receipt["status"], receipt["scope"], receipt["catalog_records"]),
                         ("ok", "full-catalog", 1))
        self.assertEqual(self.store("worker").records(), {sha: record})
        paths = [json.loads(line)["path"] for line in reads.read_text().splitlines()]
        self.assertFalse(any(path.startswith("records/") for path in paths))
        listings = [json.loads(line) for line in (self.base / "listings.jsonl").read_text().splitlines()]
        self.assertEqual(len(listings), 1)
        self.assertEqual(listings[0]["path"], "records")
        self.assertEqual(listings[0]["wanted"], [sha + ".json"])
        self.assertEqual(listings[0]["args"], ["--max-depth", "1", "--disable", "ListR",
                                              "--files-from-raw", "<wanted-list>",
                                              "--hash-type", "SHA-256", "--no-modtime", "--no-mimetype"])
        self.assertEqual(self.cloud_snapshot(), before)

    def test_warm_full_catalog_cli_batches_metadata_with_one_new_record(self):
        # Build the warm fixture incrementally. A single cold 32-record setup
        # can spend its entire CLI budget starting synthetic rclone processes.
        # Keep both deadlines and the measured 33-record sync unchanged.
        records = []
        for start in range(0, 32, 8):
            records.extend(self.add("central", identifier="doi:10.1234/catalog-" + str(i))
                           for i in range(start, start + 8))
            for node in ("central", "worker"):
                seed = self.cli(node, "sync")
                self.assertEqual(seed.returncode, 0, seed.stderr)
                self.assertEqual(json.loads(seed.stdout)["catalog_records"], len(records))
        new = self.add("central", payload=b"New synthetic payload", identifier="doi:10.1234/new")
        new_sha = self.store_module.record_hash(new)
        self.sync("central", new_sha)
        reads = self.base / "reads.jsonl"
        reads.write_text("")
        (self.base / "listings.jsonl").write_text("")
        before = self.cloud_snapshot()
        result = self.cli("worker", "sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["catalog_records"], 33)
        self.assertEqual(receipt["downloaded_objects"], 0)
        self.assertEqual(receipt["uploaded_objects"], 0)
        self.assertEqual(self.store("worker").records(),
                         {self.store_module.record_hash(r): r for r in records + [new]})
        paths = [json.loads(line)["path"] for line in reads.read_text().splitlines()]
        self.assertEqual([p for p in paths if p.startswith("records/")],
                         [self.transfer.remote_path("record", new_sha)])
        self.assertEqual(len((self.base / "listings.jsonl").read_text().splitlines()), 1)
        self.assertEqual(self.cloud_snapshot(), before)

    def test_full_catalog_missing_hash_uses_bounded_record_read(self):
        record = self.add("central")
        self.sync("central")
        self.sync("worker")
        sha = self.store_module.record_hash(record)
        for mode in ("listing-no-checksum", "listing-empty-checksum"):
            with self.subTest(mode=mode):
                (self.base / "fault").write_text(mode)
                (self.base / "reads.jsonl").write_text("")
                self.sync("worker")
                paths = [json.loads(line)["path"] for line in (self.base / "reads.jsonl").read_text().splitlines()]
                self.assertIn(self.transfer.remote_path("record", sha), paths)
        path = self.cloud / self.transfer.remote_path("record", sha)
        path.write_bytes(path.read_bytes().replace(b"synthetic", b"damagedxx", 1))
        with self.assertRaises(self.transfer.TransferError):
            self.sync("worker")

    def test_full_catalog_refuses_missing_ambiguous_or_invalid_listing_before_changes(self):
        self.add("central")
        self.add("central", identifier="doi:10.1234/second")
        self.sync("central")
        self.sync("worker")
        before, local = self.cloud_snapshot(), self.store("worker").records()
        for mode in ("listing-missing", "listing-duplicate-id", "listing-bad-checksum",
                     "listing-duplicate-bad-checksum", "listing-duplicate-no-checksum", "listing-duplicate-bad-size",
                     "listing-malformed-checksum", "listing-bad-size", "listing-bool-size",
                     "listing-path-escape", "listing-directory", "listing-malformed", "listing-oversize"):
            with self.subTest(mode=mode):
                (self.base / "fault").write_text(mode)
                result = self.cli("worker", "sync")
                self.assertEqual(result.returncode, 1)
                self.assertEqual(self.store("worker").records(), local)
                self.assertEqual(self.cloud_snapshot(), before)
                status = Path(self.configs["worker"]["root"]) / ".drive-transfer/status.json"
                self.assertEqual(json.loads(status.read_bytes())["status"], "failed")

    def test_warm_full_catalog_rejects_actual_remote_body_damage_or_removal(self):
        record = self.add("central")
        self.sync("central")
        self.sync("worker")
        path = self.cloud / self.transfer.remote_path("record", self.store_module.record_hash(record))
        original = path.read_bytes()
        for damaged in (False, True):
            with self.subTest(damaged=damaged):
                if damaged:
                    path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
                else:
                    path.unlink()
                with self.assertRaises(self.transfer.TransferError):
                    self.sync("worker")

    def test_empty_full_catalog_does_not_require_a_records_directory(self):
        for node in ("central", "worker", "central"):
            result = self.cli(node, "sync")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["catalog_records"], 0)
        self.assertFalse((self.cloud / "records").exists())
        self.assertFalse((self.base / "listings.jsonl").exists())

    def test_full_catalog_ignores_unreferenced_invalid_and_duplicate_entries(self):
        record = self.add("central")
        self.sync("central")
        self.sync("worker")
        (self.cloud / "records/unrelated-folder").mkdir()
        (self.cloud / "records/unrelated.txt").write_text("Unreferenced synthetic text")
        (self.cloud / "records" / ("e" * 64 + ".json")).write_text("Not a catalog record")
        before = self.cloud_snapshot()
        (self.base / "fault").write_text("listing-unrelated-in-output")
        result = self.cli("worker", "sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.store("worker").records(), {self.store_module.record_hash(record): record})
        self.assertEqual(self.cloud_snapshot(), before)

    def test_full_catalog_filters_unrelated_output_before_run_byte_accounting(self):
        self.add("central")
        self.sync("central")
        self.sync("worker")
        (self.base / "fault").write_text("listing-unrelated-huge")
        self.configs["worker"]["max_run_bytes"] = 4096
        result = self.cli("worker", "sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(json.loads(result.stdout)["transferred_bytes"], 4096)
        listing = json.loads((self.base / "listings.jsonl").read_text().splitlines()[-1])
        self.assertGreater(listing["unfiltered_bytes"], 4096)
        self.assertEqual(len(listing["wanted"]), 1)
        self.assertNotIn("--no-traverse", listing["args"])

    def test_full_catalog_equivalent_duplicates_allow_warm_and_cold_records(self):
        record = self.add("central")
        self.sync("central")
        self.sync("worker")
        sha = self.store_module.record_hash(record)
        (self.base / "fault").write_text("listing-duplicate")
        before = self.cloud_snapshot()
        for node in ("worker", "other"):
            with self.subTest(node=node):
                (self.base / "reads.jsonl").write_text("")
                result = self.cli(node, "sync")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.store(node).records(), {sha: record})
                paths = [json.loads(line)["path"] for line in (self.base / "reads.jsonl").read_text().splitlines()]
                record_reads = [p for p in paths if p.startswith("records/")]
                self.assertEqual(record_reads, [] if node == "worker" else [self.transfer.remote_path("record", sha)])
        # Only the new cache's empty publication was added; existing cloud bytes survive.
        after = self.cloud_snapshot()
        self.assertTrue(all(after[path] == raw for path, raw in before.items()))

    def test_full_catalog_preserves_peer_publication_after_manifest_snapshot(self):
        first = self.add("worker")
        self.sync("worker")
        second = self.add("worker", identifier="doi:10.1234/concurrent")
        owner = self

        class ConcurrentPublication(self.transfer.RcloneTransport):
            def record_metadata(self, wanted):
                owner.sync("worker", owner.store_module.record_hash(second))
                return super().record_metadata(wanted)

        self.transfer.run(self.configs["central"], transport_factory=ConcurrentPublication)
        self.assertEqual(set(self.store("central").records()), {self.store_module.record_hash(first)})
        self.sync("central")
        self.assertEqual(set(self.store("central").records()),
                         {self.store_module.record_hash(r) for r in (first, second)})
        self.assertEqual(self.store("central").verify()["missing_objects"], [])

    def test_duplicate_name_canary_cli_upload_and_get_read_one_exact_object(self):
        record = self.add("worker")
        sha = self.store_module.record_hash(record)
        expected = self.source.read_bytes()
        (self.base / "fault").write_text("duplicate-names")
        published = self.cli("worker", "sync", "--record-sha256", sha)
        self.assertEqual(published.returncode, 0, published.stderr)
        cloud_object = self.cloud / "objects" / "sha256" / record["object_sha256"]
        self.assertEqual(cloud_object.read_bytes(), expected)
        before, events = self.cloud_snapshot(), (self.base / "events.jsonl").read_bytes()

        class LegacyReadTransport(self.transfer.RcloneTransport):
            def run(self, args, output, limit):
                return super().run([arg for arg in args if arg != "--no-traverse"], output, limit)

        # Same production read/subprocess path with just the flag omitted:
        # duplicate head bytes concatenate and prevent the requested import.
        with self.assertRaisesRegex(self.transfer.TransferError, "Malformed bounded JSON"):
            self.transfer.run(self.configs["central"], "get", identifier=record["identifiers"][0],
                              kind="pdf", transport_factory=LegacyReadTransport)
        self.assertEqual(self.store("central").records(), {})
        with self.assertRaises(FileNotFoundError):
            self.store("central").object_path(record["object_sha256"])
        fetched = self.cli("central", "get", "--id", record["identifiers"][0], "--kind", "pdf")
        self.assertEqual(fetched.returncode, 0, fetched.stderr)
        self.assertEqual(json.loads(fetched.stdout)["downloaded_objects"], 1)
        self.assertEqual(self.store("central").records(), {sha: record})
        self.assertEqual(self.store("central").object_path(record["object_sha256"]).read_bytes(), expected)
        self.assertEqual(self.cloud_snapshot(), before)
        self.assertEqual((self.base / "events.jsonl").read_bytes(), events)
        reads = [json.loads(line) for line in (self.base / "reads.jsonl").read_text().splitlines()]
        self.assertTrue(reads)
        legacy_reads = [read for read in reads if not read["no_traverse"]]
        self.assertEqual(legacy_reads, [{"path": "heads/worker.json", "no_traverse": False,
                                         "selected_objects": 2}])
        self.assertTrue(all(read["selected_objects"] == 1 for read in reads if read["no_traverse"]))

    def test_corrupt_selected_duplicate_is_rejected_before_hub_import(self):
        record = self.add("worker")
        self.sync("worker")
        before, events = self.cloud_snapshot(), (self.base / "events.jsonl").read_bytes()
        (self.base / "fault").write_text("duplicate-corrupt-selection")
        fetched = self.cli("central", "get", "--id", record["identifiers"][0], "--kind", "pdf")
        self.assertEqual(fetched.returncode, 1)
        self.assertNotIn(b"synthetic-token-placeholder", fetched.stdout + fetched.stderr)
        self.assertEqual(self.store("central").records(), {})
        with self.assertRaises(FileNotFoundError):
            self.store("central").object_path(record["object_sha256"])
        status = Path(self.configs["central"]["root"]) / ".drive-transfer" / "status.json"
        self.assertEqual(json.loads(status.read_bytes())["status"], "failed")
        self.assertEqual(self.cloud_snapshot(), before)
        self.assertEqual((self.base / "events.jsonl").read_bytes(), events)
        reads = [json.loads(line) for line in (self.base / "reads.jsonl").read_text().splitlines()]
        selected = reads[-1]
        self.assertEqual(selected["path"], "objects/sha256/" + record["object_sha256"])
        self.assertTrue(selected["no_traverse"])
        self.assertEqual(selected["selected_objects"], 1)

    def test_verified_cached_get_works_offline_without_constructing_transport_or_subprocess(self):
        record = self.add("worker")
        (self.base / "fault").write_text("stderr")  # Any fake cloud request fails.
        factory = mock.Mock(side_effect=AssertionError("Offline get constructed a transport"))
        with mock.patch.object(self.transfer.subprocess, "Popen", side_effect=AssertionError("Offline get started a subprocess")) as spawned:
            result = self.transfer.run(self.configs["worker"], "get",
                                       identifier="doi:10.1234/synthetic", kind="pdf",
                                       transport_factory=factory)
        factory.assert_not_called()
        spawned.assert_not_called()
        self.assertEqual(result["scope"], "local-cache")
        self.assertEqual(result["transferred_bytes"], 0)
        self.assertEqual(result["object_sha256"], record["object_sha256"])
        self.assertEqual(Path(result["local_path"]).read_bytes(), self.source.read_bytes())
        status = Path(self.configs["worker"]["root"]) / ".drive-transfer" / "status.json"
        self.assertEqual(json.loads(status.read_bytes()), result)
        self.assertNotIn(b"synthetic-token-placeholder", status.read_bytes())
        cli = self.cli("worker", "get", "--id", "doi:10.1234/synthetic", "--kind", "pdf")
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual(json.loads(cli.stdout)["scope"], "local-cache")
        self.assertFalse((self.base / "events.jsonl").exists())

    def test_ambiguous_or_corrupt_cached_object_fails_without_network(self):
        first = self.add("worker")
        second = self.add("worker", payload=b"Another synthetic version")
        factory = mock.Mock(side_effect=AssertionError("Invalid local evidence triggered transport"))
        with self.assertRaises(self.transfer.TransferError):
            self.transfer.run(self.configs["worker"], "get", identifier="doi:10.1234/synthetic", kind="pdf",
                              transport_factory=factory)
        factory.assert_not_called()
        selected = self.transfer.run(self.configs["worker"], "get", identifier="doi:10.1234/synthetic", kind="pdf",
                                     sha256=second["object_sha256"], transport_factory=factory)
        self.assertEqual(selected["object_sha256"], second["object_sha256"])
        path = self.store("worker").object_path(first["object_sha256"])
        path.write_bytes(b"damaged synthetic payload")
        with self.assertRaises(RuntimeError):
            self.transfer.run(self.configs["worker"], "get", identifier="doi:10.1234/synthetic", kind="pdf",
                              sha256=first["object_sha256"], transport_factory=factory)
        factory.assert_not_called()

    def test_get_without_local_catalog_falls_through_to_verified_transfer(self):
        record = self.add("central")
        self.sync("central")
        self.assertEqual(self.store("worker").records(), {})
        result = self.transfer.run(self.configs["worker"], "get",
                                   identifier="doi:10.1234/synthetic", kind="pdf")
        self.assertEqual(result["object_sha256"], record["object_sha256"])
        self.assertGreater(result["transferred_bytes"], 0)
        self.assertEqual(Path(result["local_path"]).read_bytes(), self.source.read_bytes())

    def test_known_missing_get_reads_only_target_and_never_uploads_unrelated_acquisitions(self):
        target_bytes = b"Requested synthetic PDF"
        target = self.add("central", payload=target_bytes)
        self.sync("central")
        unrelated = self.add("worker", payload=b"Private unrelated acquisition", identifier="doi:10.1234/unrelated")
        self.store("worker").install_records([target])
        before, events = self.cloud_snapshot(), (self.base / "events.jsonl").read_bytes()
        reads = []

        class ReadOnlyTransport(self.transfer.RcloneTransport):
            def read(self, path, limit, missing=False):
                reads.append(path)
                return super().read(path, limit, missing)

            def upload(self, *args, **kwargs):
                raise AssertionError("get attempted an upload")

            def upload_bytes(self, *args, **kwargs):
                raise AssertionError("get attempted a metadata publication")

        result = self.transfer.run(self.configs["worker"], "get",
                                   identifier="doi:10.1234/synthetic", kind="pdf",
                                   transport_factory=ReadOnlyTransport)
        self.assertEqual(reads, ["objects/sha256/" + target["object_sha256"]])
        self.assertEqual(result["scope"], "single-object")
        self.assertEqual(result["uploaded_objects"], 0)
        self.assertEqual(result["downloaded_objects"], 1)
        self.assertEqual(Path(result["local_path"]).read_bytes(), target_bytes)
        self.assertEqual(self.cloud_snapshot(), before)
        self.assertEqual((self.base / "events.jsonl").read_bytes(), events)
        self.assertIn(self.store_module.record_hash(unrelated), self.store("worker").records())

    def test_unknown_get_discovers_catalog_without_upload_or_abstract_payload_batch(self):
        target_bytes = b"Requested synthetic PDF"
        target = self.add("central", payload=target_bytes)
        abstract = self.add("central", kind="abstract", payload=b"Unrequested synthetic abstract",
                            identifier="doi:10.1234/abstract")
        self.sync("central")
        unrelated = self.add("worker", payload=b"Private unrelated acquisition", identifier="doi:10.1234/unrelated")
        before, events = self.cloud_snapshot(), (self.base / "events.jsonl").read_bytes()
        result = self.transfer.run(self.configs["worker"], "get",
                                   identifier="doi:10.1234/synthetic", kind="pdf")
        self.assertEqual(result["scope"], "single-object")
        self.assertEqual(result["uploaded_objects"], 0)
        self.assertEqual(result["downloaded_objects"], 1)
        self.assertEqual(Path(result["local_path"]).read_bytes(), target_bytes)
        self.assertEqual(self.cloud_snapshot(), before)
        self.assertEqual((self.base / "events.jsonl").read_bytes(), events)
        catalog = self.store("worker").records()
        self.assertEqual(set(catalog), {self.store_module.record_hash(r) for r in (target, abstract, unrelated)})
        with self.assertRaises(FileNotFoundError):
            self.store("worker").object_path(abstract["object_sha256"])
        self.assertFalse((self.cloud / "heads" / "worker.json").exists())

    def test_exact_local_get_does_not_depend_on_unrelated_lookup_checkpoint(self):
        record = self.add("worker")
        worker = self.store("worker")
        cfg = self.configs["worker"]
        state = worker.root / ".drive-transfer"
        state.mkdir(mode=0o700)
        checkpoint = state / "lookup-v1.json"
        checkpoint.write_bytes(b"{")
        checkpoint.chmod(0o600)
        provider = mock.Mock(side_effect=AssertionError("Attempted a network operation"))
        query = dict(identifier=record["identifiers"][0], kind="pdf", transport_factory=provider)
        sha = record["object_sha256"]
        result = self.transfer.run(cfg, "get", sha256=sha, **query)
        self.assertEqual(result["scope"], "local-cache")
        self.assertEqual(Path(result["local_path"]).read_bytes(), self.source.read_bytes())
        with self.assertRaisesRegex(self.transfer.TransferError, "Malformed"):
            self.transfer.run(cfg, "get", **query)
        worker.object_path(sha).write_bytes(b"corrupt")
        with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
            self.transfer.run(cfg, "get", sha256=sha, **query)
        self.assertEqual(checkpoint.read_bytes(), b"{")
        provider.assert_not_called()

    def test_lookup_finishing_another_query_releases_only_resolved_guards(self):
        first = self.add("central")
        second = self.add("central", identifier="doi:10.1234/second")
        self.sync("central")
        cfg = self.configs["worker"]
        first_id, second_id = first["identifiers"][0], second["identifiers"][0]
        state = self.store("worker").root / ".drive-transfer"
        with mock.patch.object(self.transfer, "LOOKUP_RECORD_LIMIT", 1):
            with self.assertRaisesRegex(self.transfer.TransferError, "incomplete"):
                self.transfer.run(cfg, "get", identifier=first_id, kind="pdf")
        self.assertTrue(json.loads((state / "lookup-v1.json").read_bytes())["pending"])
        self.transfer.run(cfg, "get", identifier=second_id, kind="pdf")
        self.assertEqual(json.loads((state / "lookup-v1.json").read_bytes())["pending"], [])
        provider = mock.Mock(side_effect=AssertionError("Unnecessary network request"))
        result = self.transfer.run(cfg, "get", identifier=first_id, kind="pdf", transport_factory=provider)
        self.assertEqual(result["scope"], "local-cache")
        self.assertEqual(Path(result["local_path"]).read_bytes(), self.source.read_bytes())
        provider.assert_not_called()

    def test_lookup_alias_guard_persists_before_provider_failure(self):
        local = self.add("worker")
        identifier = local["identifiers"][0]
        other = self.add("central", payload=b"another version")
        alias = dict(other, identifiers=sorted([identifier, "doi:10.1234/alias"]))
        key = self.store_module.record_hash(alias)
        cfg = self.configs["worker"]
        state = self.store("worker").root / ".drive-transfer"
        state.mkdir(mode=0o700)
        self.transfer.save_lookup(state, cfg, {key: alias}, set())
        (self.base / "fault").write_text("stderr")
        with self.assertRaises(self.transfer.TransferError):
            self.transfer.run(cfg, "get", identifier=identifier, kind="pdf")
        saved = json.loads((state / "lookup-v1.json").read_bytes())
        self.assertEqual(saved["pending"], [self.transfer.lookup_key(identifier, "pdf")])

    def test_lookup_deadline_receive_interleaving_and_multiple_versions(self):
        a = self.add("central", payload=b"version one")
        b = self.add("central", payload=b"version two")
        self.sync("central")
        before = self.cloud_snapshot()
        cfg = self.configs["worker"]
        query = dict(identifier=a["identifiers"][0], kind="pdf")
        state = self.store("worker").root / ".drive-transfer"

        class ExpireAfterRead(self.transfer.RcloneTransport):
            def read(self, path, limit, missing=False):
                raw = super().read(path, limit, missing)
                if path.startswith("records/"):
                    self.deadline = 0
                return raw

        with self.assertRaises(self.transfer.TransferError) as failure:
            self.transfer.run(cfg, "get", transport_factory=ExpireAfterRead, **query)
        event = failure.exception.transfer_receipt
        self.assertEqual((event["reason"], event["discovery_reads"], event["remaining_records"]),
                         ("lookup_incomplete", 1, 1))
        self.assertEqual(self.store("worker").records(), {})
        checkpoint = state / "lookup-v1.json"
        self.assertEqual(checkpoint.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(json.loads(checkpoint.read_bytes())["records"]), 1)
        self.transfer.run(cfg, "receive", receive_limit=1)
        self.assertEqual(len(self.store("worker").records()), 1)
        for _ in range(2):
            with self.assertRaisesRegex(self.transfer.TransferError, "unambiguous") as failure:
                self.transfer.run(cfg, "get", **query)
            self.assertEqual(failure.exception.transfer_receipt["remaining_records"], 0)
            self.assertNotIn("read_objects", failure.exception.transfer_receipt["transfer_calls"])
        for record in (a, b):
            result = self.transfer.run(cfg, "get", sha256=record["object_sha256"], **query)
            raw = Path(result["local_path"]).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), record["object_sha256"])
        self.assertEqual(self.cloud_snapshot(), before)

    def test_lookup_rechecks_checkpoint_and_changed_manifest_before_reporting_absence(self):
        self.add("central", payload=b"first")
        self.add("central", identifier="doi:10.1234/another", payload=b"second")
        self.sync("central")
        cfg = self.configs["worker"]
        query = dict(identifier="doi:10.1234/absent", kind="pdf")
        with mock.patch.object(self.transfer, "LOOKUP_RECORD_LIMIT", 1):
            with self.assertRaisesRegex(self.transfer.TransferError, "incomplete"):
                self.transfer.run(cfg, "get", **query)
        checkpoint = self.store("worker").root / ".drive-transfer" / "lookup-v1.json"
        raw = checkpoint.read_bytes()
        saved = json.loads(raw)
        key, record = next(iter(saved["records"].items()))
        record["title"] = "Tampered"
        checkpoint.write_bytes(self.transfer.encoded(saved))
        with self.assertRaisesRegex(self.transfer.TransferError, "record hash"):
            self.transfer.run(cfg, "get", **query)
        checkpoint.write_bytes(raw)
        remaining = [sha for sha in self.verified_head("central")[1] if sha != key]
        manifest = self.transfer.encoded(dict(schema_version=1, node="central",
                                              record_schema_versions=[1, 2], records=remaining))
        sha = hashlib.sha256(manifest).hexdigest()
        (self.cloud / self.transfer.remote_path("manifest", sha, "central")).write_bytes(manifest)
        head = self.transfer.encoded(dict(schema_version=1, node="central", manifest_sha256=sha))
        (self.cloud / self.transfer.remote_path("head", node="central")).write_bytes(head)
        before = self.cloud_snapshot()
        for identifier in (query["identifier"], record["identifiers"][0]):
            with self.assertRaisesRegex(self.transfer.TransferError, "unambiguous") as failure:
                self.transfer.run(cfg, "get", identifier=identifier, kind="pdf")
            event = failure.exception.transfer_receipt
            self.assertEqual((event["reason"], event["remaining_records"]), ("missing_or_ambiguous", 0))
            self.assertNotIn("read_objects", event["transfer_calls"])
        self.assertEqual(set(json.loads(checkpoint.read_bytes())["records"]), set(remaining))
        self.assertEqual(self.store("worker").records(), {})
        self.assertEqual(self.cloud_snapshot(), before)

    def test_hub_unknown_get_imports_only_requested_complete_record_without_publication(self):
        target_bytes = b"Requested peer PDF"
        target = self.add("worker", payload=target_bytes)
        other = self.add("worker", payload=b"Unrequested peer PDF", identifier="doi:10.1234/other")
        self.sync("worker")
        local = self.add("central", payload=b"Unpublished hub acquisition", identifier="doi:10.1234/local")
        before, events = self.cloud_snapshot(), (self.base / "events.jsonl").read_bytes()
        result = self.transfer.run(self.configs["central"], "get",
                                   identifier="doi:10.1234/synthetic", kind="pdf")
        self.assertEqual(result["downloaded_objects"], 1)
        self.assertEqual(result["uploaded_objects"], 0)
        self.assertEqual(Path(result["local_path"]).read_bytes(), target_bytes)
        self.assertEqual(set(self.store("central").records()),
                         {self.store_module.record_hash(r) for r in (target, local)})
        self.assertNotIn(self.store_module.record_hash(other), self.store("central").records())
        self.assertEqual(self.store("central").verify()["missing_objects"], [])
        self.assertEqual(self.cloud_snapshot(), before)
        self.assertEqual((self.base / "events.jsonl").read_bytes(), events)
        self.assertFalse((self.cloud / "heads" / "central.json").exists())

    def test_warm_reader_cli_gets_one_new_paper_without_rereading_known_records(self):
        self.add("central")
        self.add("central", identifier="doi:10.1234/previous")
        self.sync("central")
        self.sync("worker")
        requested = self.add("central", payload=b"New synthetic paper", identifier="doi:10.1234/new")
        sha = self.store_module.record_hash(requested)
        self.sync("central", sha)
        reads = self.base / "reads.jsonl"
        reads.write_text("")
        before = self.cloud_snapshot()
        result = self.cli("worker", "get", "--id", "doi:10.1234/new", "--kind", "pdf")
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["downloaded_objects"], 1)
        self.assertEqual(Path(receipt["local_path"]).read_bytes(), b"New synthetic paper")
        self.assertEqual(self.store("worker").records()[sha], requested)
        paths = [json.loads(line)["path"] for line in reads.read_text().splitlines()]
        self.assertEqual([p for p in paths if p.startswith("records/")],
                         [self.transfer.remote_path("record", sha)])
        self.assertEqual([p for p in paths if p.startswith("objects/")],
                         [self.transfer.remote_path("object", requested["object_sha256"])])
        self.assertEqual(self.cloud_snapshot(), before)

    def test_reader_rejects_missing_or_corrupt_new_record_or_shared_payload_before_catalog_install(self):
        self.add("worker", identifier="doi:10.1234/local")
        initial = self.store("worker").records()
        record = self.add("central")  # Different citation, same payload as the local one.
        digest = self.store_module.record_hash(record)
        self.sync("central")
        for kind, sha in (("record", digest), ("object", record["object_sha256"])):
            path = self.cloud / self.transfer.remote_path(kind, sha)
            original = path.read_bytes()
            for missing in (True, False):
                with self.subTest(kind=kind, missing=missing):
                    if missing:
                        path.unlink()
                    else:
                        path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
                    with self.assertRaises(self.transfer.TransferError):
                        self.transfer.run(self.configs["worker"], "get", identifier="doi:10.1234/synthetic",
                                          kind="pdf")
                    self.assertEqual(self.store("worker").records(), initial)
                    path.write_bytes(original)

    def test_reader_discovers_two_remote_versions_with_a_warm_catalog(self):
        self.add("worker", identifier="doi:10.1234/prior")
        self.sync("worker")
        self.sync("central")
        first = self.add("worker", payload=b"First version")
        second = self.add("other", payload=b"Second version")
        self.sync("worker", self.store_module.record_hash(first))
        self.sync("other", self.store_module.record_hash(second))
        with self.assertRaisesRegex(self.transfer.TransferError, "unambiguous"):
            self.transfer.run(self.configs["central"], "get", identifier="doi:10.1234/synthetic", kind="pdf")
        self.assertNotIn(self.store_module.record_hash(first), self.store("central").records())
        selected = self.transfer.run(self.configs["central"], "get", identifier="doi:10.1234/synthetic",
                                     kind="pdf", sha256=second["object_sha256"])
        self.assertEqual(Path(selected["local_path"]).read_bytes(), b"Second version")
        self.assertNotIn(self.store_module.record_hash(first), self.store("central").records())

    def test_reader_rejects_new_remote_record_conflicting_with_warm_metadata(self):
        prior = self.add("worker", identifier="doi:10.1234/prior")
        self.sync("worker")
        self.sync("central")
        # A second peer advertises canonical metadata with a different size for the same bytes.
        conflict = dict(prior, size_bytes=prior["size_bytes"] + 1, identifiers=["doi:10.1234/new"])
        digest = self.store_module.record_hash(conflict)
        (self.cloud / self.transfer.remote_path("record", digest)).write_bytes(
            self.store_module.canonical_bytes(conflict))
        manifest = self.transfer.encoded(dict(schema_version=1, node="other",
                                               record_schema_versions=[1, 2], records=[digest]))
        manifest_sha = hashlib.sha256(manifest).hexdigest()
        path = self.cloud / self.transfer.remote_path("manifest", manifest_sha, "other")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(manifest)
        (self.cloud / self.transfer.remote_path("head", node="other")).write_bytes(
            self.transfer.encoded(dict(schema_version=1, node="other", manifest_sha256=manifest_sha)))
        with self.assertRaisesRegex(self.transfer.TransferError, "Conflicting object sizes"):
            self.transfer.run(self.configs["central"], "get", identifier="doi:10.1234/new", kind="pdf")
        self.assertNotIn(digest, self.store("central").records())

    def test_hub_get_does_not_import_records_when_target_object_fails_verification(self):
        target = self.add("worker")
        self.sync("worker")
        (self.cloud / "objects" / "sha256" / target["object_sha256"]).write_bytes(b"Damaged remote payload")
        before, events = self.cloud_snapshot(), (self.base / "events.jsonl").read_bytes()
        with self.assertRaises(self.transfer.TransferError):
            self.transfer.run(self.configs["central"], "get",
                              identifier="doi:10.1234/synthetic", kind="pdf")
        self.assertEqual(self.store("central").records(), {})
        self.assertEqual(self.cloud_snapshot(), before)
        self.assertEqual((self.base / "events.jsonl").read_bytes(), events)

    def test_installer_inspection_uses_only_captured_store_and_runtime_rejects_override(self):
        source = self.release / "literature_store.py"
        source.chmod(0o600)
        source.write_bytes(b'raise RuntimeError("Synthetic checkout changed after capture")\n')
        source.chmod(0o444)
        with mock.patch.object(self.transfer, "runtime_store", side_effect=AssertionError("Reopened mutable Store source")) as reread:
            result = self.transfer.inspect_inputs(self.configs["worker"], verify_runtime=False,
                                                  captured_store=self.store_module)
        reread.assert_not_called()
        self.assertEqual(result["node"], "worker")
        with self.assertRaises(self.transfer.TransferError):
            self.transfer.inspect_inputs(self.configs["worker"], verify_runtime=False)
        with self.assertRaises(self.transfer.TransferError):
            self.transfer.inspect_inputs(self.configs["worker"], verify_runtime=True,
                                          captured_store=self.store_module)
        with self.assertRaises(self.transfer.TransferError):
            self.transfer.inspect_inputs(self.configs["worker"], verify_runtime=True)

    def test_generic_v2_artifact_keeps_exact_schema_and_provenance(self):
        provenance = {"provider": "Example", "dataset": "Synthetic", "dataset_version": "1",
                      "retrieved_at": None, "source_modified_at": None,
                      "request": {"method": "LOCAL", "parameters": {}, "body_sha256": None, "summary": "Synthetic artifact"}}
        record = self.store("worker").import_artifact(self.source, "source:example:fixture-json", "application/json",
                                                     "https://example.invalid/data", "unknown", provenance,
                                                     acquired_at="2026-01-01T00:00:00Z")
        sha = self.store_module.record_hash(record)
        self.sync("worker")
        self.sync("central")
        self.assertEqual(self.store("central").records()[sha], record)
        self.sync("other")
        self.assertEqual(self.store("other").records()[sha], record)
        self.assertFalse(self.transfer.have_object(self.store("other"), record))

    def test_plan_has_no_network_or_store_state_side_effects(self):
        result = self.cli("worker", "plan")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(json.loads(result.stdout)["network_used"])
        self.assertFalse((self.base / "events.jsonl").exists())
        self.assertFalse((Path(self.configs["worker"]["root"]) / ".drive-transfer").exists())

    def test_false_success_upload_cannot_publish_a_head(self):
        self.add("worker")
        (self.base / "fault").write_text("false-success")
        with self.assertRaises(self.transfer.TransferError):
            self.sync("worker")
        self.assertFalse((self.cloud / "heads" / "worker.json").exists())
        self.assertEqual(json.loads((Path(self.configs["worker"]["root"]) / ".drive-transfer" / "status.json").read_bytes())["status"], "failed")

    def test_hub_rejects_missing_or_corrupt_object_before_catalog_acceptance(self):
        record = self.add("worker")
        self.sync("worker")
        path = self.cloud / "objects" / "sha256" / record["object_sha256"]
        path.write_bytes(b"corrupted")
        with self.assertRaises(self.transfer.TransferError):
            self.sync("central")
        self.assertEqual(self.store("central").records(), {})
        path.unlink()
        with self.assertRaises(self.transfer.TransferError):
            self.sync("central")
        self.assertEqual(self.store("central").records(), {})

    def test_manifest_and_record_hashes_are_verified_before_import(self):
        record = self.add("worker")
        self.sync("worker")
        path = self.cloud / "records" / (self.store_module.record_hash(record) + ".json")
        original = path.read_bytes()
        path.write_bytes(original + b" ")
        with self.assertRaises(self.transfer.TransferError):
            self.sync("central")
        self.assertEqual(self.store("central").records(), {})
        path.write_bytes(original)
        head = json.loads((self.cloud / "heads" / "worker.json").read_bytes())
        manifest = self.cloud / "manifests" / "worker" / (head["manifest_sha256"] + ".json")
        manifest.write_bytes(manifest.read_bytes() + b" ")
        with self.assertRaises(self.transfer.TransferError):
            self.sync("central")

    def test_hub_restores_its_previous_manifest_into_a_fresh_store(self):
        record = self.add("central")
        self.sync("central")
        restored_root = self.base / "central-restored"
        restored = self.store_module.Store(restored_root)
        restored.init()
        self.transfer.run(dict(self.configs["central"], root=str(restored_root)))
        self.assertEqual(restored.records()[self.store_module.record_hash(record)], record)
        self.assertEqual(restored.object_path(record["object_sha256"]).read_bytes(), self.source.read_bytes())

    def test_single_record_canary_never_discards_previous_manifest_entries(self):
        first = self.add("worker")
        self.sync("worker", self.store_module.record_hash(first))
        second = self.add("worker", payload=b"Second synthetic payload", identifier="doi:10.1234/second")
        self.sync("worker", self.store_module.record_hash(second))
        head = json.loads((self.cloud / "heads" / "worker.json").read_bytes())
        manifest = json.loads((self.cloud / "manifests" / "worker" / (head["manifest_sha256"] + ".json")).read_bytes())
        self.assertEqual(set(manifest["records"]), {self.store_module.record_hash(first), self.store_module.record_hash(second)})

    def test_selected_cache_preserves_cold_membership_and_reuses_detached_bytes(self):
        base, (target, held) = self.recovery_setup(2)
        worker = self.store("worker")
        (worker.root / "records" / (base[0] + ".json")).unlink()
        before = self.verified_head("worker")
        refusal = self.base / "refuse-upload"
        refusal.write_text("heads/worker.json")
        with self.assertRaises(self.transfer.TransferError):
            self.sync("worker", target)
        self.assertEqual(self.verified_head("worker"), before)
        status = json.loads((worker.root / ".drive-transfer/status.json").read_bytes())
        self.assertEqual(status["scope"], "single-record")
        self.assertEqual(status["status"], "failed")
        self.assertGreater(status["transfer_seconds"], 0)
        self.assertIn("lock_wait_seconds", status)
        refusal.unlink()
        receipt = self.sync("worker", target)
        self.assertEqual(receipt["added_to_manifest"], 1)
        self.assertEqual(receipt["uploaded_objects"], 0)
        self.assertNotIn("upload_records", receipt["transfer_calls"])
        self.assertEqual(self.verified_head("worker")[1], sorted(base + [target]))
        self.assertEqual(set(worker.records()), {target, held})
        snapshot = self.cloud_snapshot()
        replay = self.sync("worker", target)
        self.assertEqual(replay["added_to_manifest"], 0)
        self.assertFalse(any(k.startswith("upload") for k in replay["transfer_calls"]))
        self.assertEqual(snapshot, self.cloud_snapshot())

    def test_selected_cache_rejects_detached_conflicts_and_corrupt_advertised_target(self):
        record = self.add("worker")
        key = self.store_module.record_hash(record)
        paths = (self.cloud / "records" / (key + ".json"),
                 self.cloud / "objects/sha256" / record["object_sha256"])
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"conflict")
            before = self.cloud_snapshot()
            with self.assertRaises(self.transfer.TransferError):
                self.sync("worker", key)
            self.assertEqual(self.cloud_snapshot(), before)
            path.unlink()
        self.sync("worker", key)
        for path in paths:
            original = path.read_bytes()
            for corrupt in (True, False):
                if corrupt:
                    path.write_bytes(b"corrupt")
                else:
                    path.unlink()
                before = self.cloud_snapshot()
                with self.assertRaises(self.transfer.TransferError):
                    self.sync("worker", key)
                self.assertEqual(self.cloud_snapshot(), before)
                path.write_bytes(original)

    def test_selected_cache_hub_hit_imports_only_target_and_never_republishes(self):
        record = self.add("central", "abstract", b"synthetic text")
        key = self.store_module.record_hash(record)
        self.add("central", payload=b"unrelated")
        self.sync("central")
        before = self.cloud_snapshot()
        receipt = self.sync("worker", key)
        self.assertEqual(receipt["added_to_manifest"], 0)
        self.assertEqual(receipt["downloaded_objects"], 1)
        self.assertEqual(receipt["transfer_calls"]["read_records"], 1)
        self.assertEqual(self.cloud_snapshot(), before)
        self.assertEqual(self.store("worker").records(), {key: record})
        self.assertEqual(self.store("worker").object_path(record["object_sha256"]).read_bytes(),
                         b"synthetic text")

    def test_selected_cache_refuses_a_concurrent_first_head(self):
        key = self.store_module.record_hash(self.add("worker"))
        path = self.cloud / "heads/worker.json"

        class RacingHead(self.transfer.RcloneTransport):
            def upload_bytes(self, name, raw, mutable=False):
                super().upload_bytes(name, raw, mutable)
                if name.startswith("manifests/"):
                    path.parent.mkdir(exist_ok=True)
                    path.write_bytes(b"concurrent writer")

        with self.assertRaisesRegex(self.transfer.TransferError, "head changed"):
            self.transfer.run(self.configs["worker"], selected=key, transport_factory=RacingHead)
        self.assertEqual(path.read_bytes(), b"concurrent writer")

    def test_selected_cli_reuses_warm_metadata_and_verifies_selected_remote_bytes(self):
        first = self.add("central")
        second = self.add("central", identifier="doi:10.1234/second")
        self.sync("central")
        record = self.add("central", identifier="doi:10.1234/third")
        selected = self.store_module.record_hash(record)
        object_path = self.transfer.remote_path("object", record["object_sha256"])
        record_path = self.transfer.remote_path("record", selected)
        reads = self.base / "reads.jsonl"
        for _ in range(2):  # New record sharing a payload, then an already advertised record.
            reads.write_text("")
            result = self.cli("central", "sync", "--record-sha256", selected)
            self.assertEqual(result.returncode, 0, result.stderr)
            manifest_sha = json.loads((self.cloud / "heads/central.json").read_bytes())["manifest_sha256"]
            manifest_raw = (self.cloud / "manifests/central" / (manifest_sha + ".json")).read_bytes()
            self.assertEqual(hashlib.sha256(manifest_raw).hexdigest(), manifest_sha)
            self.assertEqual(set(json.loads(manifest_raw)["records"]),
                             {self.store_module.record_hash(item) for item in (first, second, record)})
            self.assertEqual((self.cloud / record_path).read_bytes(), self.store_module.canonical_bytes(record))
            self.assertEqual((self.cloud / object_path).read_bytes(), self.source.read_bytes())
            paths = [json.loads(line)["path"] for line in reads.read_text().splitlines()]
            self.assertEqual([p for p in paths if p.startswith("records/")], [record_path])
            self.assertEqual(paths.count(object_path), 1)

    def test_selected_sync_rejects_missing_or_corrupt_warm_remote_record_and_object(self):
        record = self.add("central")
        sha = self.store_module.record_hash(record)
        self.sync("central")
        head = self.cloud / "heads/central.json"
        original_head = head.read_bytes()
        for path in (self.cloud / self.transfer.remote_path("record", sha),
                     self.cloud / self.transfer.remote_path("object", record["object_sha256"])):
            original = path.read_bytes()
            for missing in (True, False):
                with self.subTest(path=path.parent.name, missing=missing):
                    if missing:
                        path.unlink()
                    else:
                        path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
                    with self.assertRaises(self.transfer.TransferError):
                        self.sync("central", sha)
                    self.assertEqual(head.read_bytes(), original_head)
                    path.write_bytes(original)

    def test_selected_checks_unknown_unrelated_record_before_publication(self):
        other = self.add("worker")
        self.sync("worker")
        other_path = self.cloud / self.transfer.remote_path("record", self.store_module.record_hash(other))
        target = self.add("central", identifier="doi:10.1234/target")
        selected = self.store_module.record_hash(target)
        other_path.write_bytes(b"invalid remote record")
        for missing in (False, True):
            with self.subTest(missing=missing):
                if missing:
                    other_path.unlink()
                with self.assertRaises(self.transfer.TransferError):
                    self.sync("central", selected)
                self.assertFalse((self.cloud / "heads/central.json").exists())

    def test_selected_new_record_rejects_missing_previously_advertised_shared_object(self):
        previous = self.add("central")
        self.sync("central")
        selected = self.store_module.record_hash(self.add("central", identifier="doi:10.1234/next"))
        head = self.cloud / "heads/central.json"
        before = head.read_bytes()
        (self.cloud / self.transfer.remote_path("object", previous["object_sha256"])).unlink()
        with self.assertRaises(self.transfer.TransferError):
            self.sync("central", selected)
        self.assertEqual(head.read_bytes(), before)
        self.assertFalse((self.cloud / self.transfer.remote_path("record", selected)).exists())

    def test_selected_local_metadata_only_cannot_advertise_an_unpublished_object(self):
        record = self.add("central")
        self.store("worker").install_records([record])
        with self.assertRaises(self.transfer.TransferError):
            self.sync("worker", self.store_module.record_hash(record))
        self.assertFalse((self.cloud / "heads/worker.json").exists())

    def test_path_injection_and_unknown_config_fields_are_refused(self):
        for path in ("../escape", "objects/sha256/../../escape", "other:root", "heads/a/b.json", "heads/worker.json\n"):
            with self.assertRaises(self.transfer.TransferError):
                self.transfer.check_remote_path(path)
        for key, value in (("node", "../escape"), ("folder_id", "../escape"), ("remote", "remote:other"), ("arbitrary", "value")):
            config = dict(self.configs["worker"], **{key: value})
            with self.assertRaises(self.transfer.TransferError):
                self.transfer.validate_config(config)
        with mock.patch.object(self.transfer, "RcloneTransport") as transport:
            with self.assertRaises(RuntimeError):
                self.transfer.run(self.configs["worker"], "get", identifier="malformed", kind="pdf")
            transport.assert_not_called()

    def test_oauth_binding_rejects_extra_remote_impersonation_and_wrong_folder_but_allows_refresh(self):
        original = self.oauth.read_text()
        for suffix in ("\n[other]\ntype=drive\n", "\nimpersonate=synthetic\n", "\nauth_url=https://example.invalid\n"):
            self.oauth.write_text(original + suffix)
            with self.assertRaises(self.transfer.TransferError):
                self.transfer.inspect_auth(self.configs["worker"])
        self.oauth.write_text(original.replace("synthetic-folder-id", "other-synthetic-folder"))
        with self.assertRaises(self.transfer.TransferError):
            self.transfer.inspect_auth(self.configs["worker"])
        self.oauth.write_text(original.replace("synthetic-token-placeholder", "refreshed-synthetic-token"))
        self.transfer.inspect_auth(self.configs["worker"])

    def test_private_auth_symlink_and_executable_tampering_are_refused(self):
        self.oauth.chmod(0o644)
        with self.assertRaises(self.transfer.TransferError):
            self.transfer.inspect_inputs(self.configs["worker"], True)
        self.oauth.chmod(0o600)
        link = self.auth / "alias.conf"
        link.symlink_to(self.oauth.name)
        with self.assertRaises(self.transfer.TransferError):
            self.transfer.inspect_inputs(dict(self.configs["worker"], rclone_config=str(link)), True)
        self.binary.chmod(0o700)
        self.binary.write_text(FAKE_RCLONE + "\n# changed\n")
        self.binary.chmod(0o500)
        with self.assertRaises(self.transfer.TransferError):
            self.transfer.inspect_inputs(self.configs["worker"], True)

    def test_protocol_stderr_and_time_are_bounded_and_not_disclosed(self):
        self.add("worker")
        (self.base / "fault").write_text("stderr")
        result = self.cli("worker", "sync")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn(b"synthetic-secret-placeholder", result.stderr + result.stdout)
        (self.base / "fault").write_text("timeout")
        config = dict(self.configs["worker"], timeout_seconds=1)
        with self.assertRaises(self.transfer.TransferError):
            self.transfer.run(config)

    def test_run_and_object_budgets_fail_before_advertisement(self):
        record = self.add("worker")
        with self.assertRaises(self.transfer.TransferError):
            self.transfer.run(dict(self.configs["worker"], max_run_bytes=1))
        with self.assertRaises(self.transfer.TransferError):
            self.transfer.run(dict(self.configs["worker"], max_object_bytes=1))
        self.assertFalse((self.cloud / "heads" / "worker.json").exists())
        self.assertIn(self.store_module.record_hash(record), self.store("worker").records())

    def test_concurrent_drive_writer_is_refused(self):
        state = Path(self.configs["worker"]["root"]) / ".drive-transfer"
        state.mkdir(mode=0o700)
        with self.transfer.operation_lock(state):
            with self.assertRaises(self.transfer.TransferError):
                self.sync("worker")

    def test_periodic_lock_timeout_is_logged_without_replacing_owner_status(self):
        cfg = dict(self.configs["worker"], lock_wait_seconds=1)
        state = Path(cfg["root"]) / ".drive-transfer"
        state.mkdir(mode=0o700)
        owner = state / "status.json"
        owner.write_bytes(b"unchanged")
        owner.chmod(0o600)
        with self.transfer.operation_lock(state):
            with self.assertRaisesRegex(self.transfer.TransferError, "wait expired"):
                self.transfer.run(cfg, publish_limit=1)
        self.assertEqual(owner.read_bytes(), b"unchanged")
        event, = (state / "failures").glob("*.json")
        error = json.loads(event.read_bytes())
        self.assertEqual((error["reason"], error["phase"]), ("lock_wait_timeout", "lock"))
        self.assertGreaterEqual(error["lock_wait_seconds"], 1)
        self.assertEqual(event.stat().st_mode & 0o777, 0o600)

    def test_periodic_wait_then_publish_once(self):
        import threading
        cfg = dict(self.configs["worker"], lock_wait_seconds=3)
        self.add("worker")
        state = Path(cfg["root"]) / ".drive-transfer"
        state.mkdir(mode=0o700)
        ready, release = threading.Event(), threading.Event()
        def holder():
            with self.transfer.operation_lock(state):
                ready.set()
                release.wait(3)
        thread = threading.Thread(target=holder)
        thread.start()
        self.assertTrue(ready.wait(3))
        threading.Timer(0.4, release.set).start()
        receipt = self.transfer.run(cfg, publish_limit=1)
        thread.join()
        self.assertGreater(receipt["lock_wait_seconds"], 0)
        self.assertEqual(receipt["added_to_manifest"], 1)
        self.assertEqual(json.loads((state / "status.json").read_bytes()), receipt)

    def test_periodic_wait_limits_and_safe_error_details(self):
        for value in (-1, 601, True, 1.5):
            with self.assertRaises(self.transfer.TransferError):
                self.transfer.validate_config(dict(self.configs["worker"], lock_wait_seconds=value))
        for exc in [OSError(5, "sensitive"), RuntimeError("sensitive"),
                    self.transfer.TransferError("sensitive")]:
            self.assertNotIn("sensitive", json.dumps(self.transfer.failure_fields(exc)))
        (self.base / "fault").write_text("read-fails")
        result = self.cli("worker", "sync", "--publish-limit", "1")
        self.assertEqual(result.returncode, 1)
        # A platform launcher may print a warning before the CLI diagnostic.
        failure = json.loads(result.stderr.splitlines()[-1])
        self.assertEqual(failure["phase"], "transfer")
        self.assertEqual(failure["reason"], "remote_read_failed")
        self.assertNotIn(b"synthetic-secret-placeholder", result.stderr)
        self.assertEqual(json.loads((self.store("worker").root /
                       ".drive-transfer/status.json").read_bytes()), failure)

    def test_periodic_ten_checkpoints_and_idempotent_replay(self):
        for i in range(11):
            self.add("central", identifier="doi:10.1234/example-%d" % i)
        first = self.transfer.run(self.configs["central"], publish_limit=1)
        self.assertEqual(first["added_to_manifest"], 1)
        result = self.transfer.run(self.configs["central"], publish_limit=10)
        self.assertEqual(result["added_to_manifest"], 10)
        self.assertEqual(result["published_records"], 11)
        self.assertEqual(result["transfer_calls"]["upload_heads"], 10)
        self.assertEqual(result["transfer_calls"]["upload_manifests"], 10)
        replay = self.transfer.run(self.configs["central"], publish_limit=10)
        self.assertEqual(replay["added_to_manifest"], 0)
        self.assertEqual(replay["manifest_sha256"], result["manifest_sha256"])

    def test_preflight_and_busy_diagnostics_do_not_leak_or_replace_status(self):
        cfg = self.configs["worker"]
        state = Path(cfg["root"]) / ".drive-transfer"
        state.mkdir(mode=0o700)
        with self.transfer.operation_lock(state):
            busy = self.cli("worker", "sync")
        self.assertEqual(busy.returncode, 1)
        event = json.loads(busy.stderr.splitlines()[-1])
        self.assertEqual((event["phase"], event["reason"]), ("lock", "lock_busy"))
        self.assertEqual(event["lock_wait_limit"], 0)
        self.assertFalse((state / "status.json").exists())
        self.assertEqual(json.loads(next((state/"failures").glob("*.json")).read_bytes()), event)
        cfg["rclone_sha256"] = "0" * 64
        failed = self.cli("worker", "sync", "--publish-limit", "1")
        self.assertEqual(failed.returncode, 1)
        event = json.loads(failed.stderr.splitlines()[-1])
        self.assertEqual(event["phase"], "preflight")
        self.assertEqual(event["reason"], "rclone executable hash differs")
        self.assertNotIn(str(self.base), json.dumps(event))

    def test_mid_batch_fault_logs_committed_checkpoint_and_can_resume(self):
        for i in range(2):
            self.add("central", identifier="doi:10.1234/checkpoint-%d" % i)
        original = self.transfer.publish_manifest
        count = 0
        def fail_later(*args):
            nonlocal count
            count += 1
            if count == 2:
                raise self.transfer.TransferError("Run time bound exceeded")
            return original(*args)
        with mock.patch.object(self.transfer, "publish_manifest", side_effect=fail_later):
            with self.assertRaises(self.transfer.TransferError):
                self.transfer.run(self.configs["central"], publish_limit=2)
        state = self.store("central").root / ".drive-transfer"
        log, = (state/"failures").glob("*.json")
        failure = json.loads(log.read_bytes())
        self.assertEqual((failure["reason"], failure["added_to_manifest"]), ("run_timeout",1))
        self.assertEqual(failure["remaining_publication_records"],1)
        later = self.transfer.run(self.configs["central"], publish_limit=2)
        self.assertEqual(later["starting_manifest_sha256"],failure["manifest_sha256"])
        self.assertEqual(later["added_to_manifest"],1)
        self.assertEqual(json.loads(log.read_bytes()),failure)


if __name__ == "__main__":
    unittest.main()
