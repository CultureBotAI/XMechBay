#!/usr/bin/env python3
"""Use an existing private literature store and its pinned Drive transport.

Inputs: a private binding, explicit lookup/sync requests, or already validated
local source files and metadata. Outputs: verified local objects/catalog entries
and private publication-attempt receipts. No acquisition, login, or SSH fallback.
Workflow integration, 2026-11-29; stock macOS Python 3.9, standard library only.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import types


DRIVE_FILES = ("literature_drive_transfer.py", "literature_store.py")
FILES = ("literature_workflow.py", "shared-literature.SKILL.md",
         "literature-workflow-context.md", "artifact-provenance.md")
HASH = re.compile(r"[0-9a-f]{64}\Z")
PUBLICATION_KINDS = ("abstract", "fulltext", "pdf", "supplement")
KINDS = PUBLICATION_KINDS + ("artifact",)
RIGHTS = ("unknown", "open-access", "licensed")
MAX_CONFIG = 65536
MAX_SOURCE = 4 * 1024 * 1024
FILE_FIELDS = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_mode", "st_uid", "st_nlink")
FAILURES = (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError)


class WorkflowError(RuntimeError):
    """A local binding, source, or operation could not be verified."""


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # Exit 2 is reserved for a verified durable import pending publication.
        raise WorkflowError("Invalid command arguments")


def encoded(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def parsed(raw):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise WorkflowError("Duplicate configuration field")
            value[key] = item
        return value
    def constant(value):
        raise WorkflowError("Non-finite JSON value")
    try:
        return json.loads(raw, object_pairs_hook=unique, parse_constant=constant)
    except (ValueError, UnicodeError, RecursionError):
        raise WorkflowError("Malformed bounded JSON") from None


def digest(value):
    if not isinstance(value, str) or not HASH.fullmatch(value):
        raise WorkflowError("Invalid source pin")
    return value


def absolute(value):
    if (not isinstance(value, str) or not value.startswith("/")
            or value.startswith("//") or os.path.normpath(value) != value
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise WorkflowError("Expected an explicit normalized absolute path")
    return Path(value)


def real_path(path, directory=False):
    for parent in reversed(path.parents):
        if not stat.S_ISDIR(parent.lstat().st_mode):
            raise WorkflowError("Symlink or non-directory ancestor refused")
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or (not directory and info.st_nlink != 1):
        raise WorkflowError("Expected an ordinary path without links")
    return info


def private_directory(path, mode=0o700):
    info = real_path(path, directory=True)
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != mode:
        raise WorkflowError("Directory must be private and owned")


def read_file(path, limit, mode):
    real_path(path)
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                or before.st_uid != os.getuid() or stat.S_IMODE(before.st_mode) != mode):
            raise WorkflowError("Invalid file ownership or permissions")
        raw = stream.read(limit + 1)
        after, current = os.fstat(stream.fileno()), path.lstat()
    if (len(raw) > limit or any(getattr(before, k) != getattr(after, k) for k in FILE_FIELDS)
            or any(getattr(before, k) != getattr(current, k) for k in FILE_FIELDS)):
        raise WorkflowError("File changed or exceeded its bound")
    return raw


def validate_config(data):
    fields = {"schema_version", "drive_config", "drive_config_sha256",
              "drive_release", "drive_source_sha256"}
    if (not isinstance(data, dict) or set(data) != fields
            or type(data["schema_version"]) is not int or data["schema_version"] != 1):
        raise WorkflowError("Invalid workflow binding")
    out = dict(data)
    for name in ("drive_config", "drive_release"):
        out[name] = str(absolute(out[name]))
    digest(out["drive_config_sha256"])
    hashes = out["drive_source_sha256"]
    if not isinstance(hashes, dict) or set(hashes) != set(DRIVE_FILES):
        raise WorkflowError("Expected the two pinned Drive source files")
    out["drive_source_sha256"] = {name: digest(hashes[name]) for name in DRIVE_FILES}
    return out


def captured_module(name, path, raw):
    module = types.ModuleType(name)
    module.__file__ = str(path)
    exec(compile(raw, str(path), "exec"), module.__dict__)
    return module


def inspect_inputs(binding):
    """Read-only installer/runtime inspection; import only captured pinned bytes."""
    binding = validate_config(binding)
    config_path, release = Path(binding["drive_config"]), Path(binding["drive_release"])
    private_directory(config_path.parent)
    raw_config = read_file(config_path, MAX_CONFIG, 0o600)
    data = parsed(raw_config)
    if not isinstance(data, dict) or data.get("release") != str(release):
        raise WorkflowError("Drive configuration points at another release")
    if hashlib.sha256(raw_config).hexdigest() != binding["drive_config_sha256"]:
        raise WorkflowError("Drive configuration pin changed")
    private_directory(release, 0o500)
    bundle = {name: read_file(release / name, MAX_SOURCE, 0o444) for name in DRIVE_FILES}
    hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in bundle.items()}
    expected = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    if hashes != binding["drive_source_sha256"] or release.name != expected:
        raise WorkflowError("Installed Drive source pin changed")
    # Validate every executable source before executing either captured module.
    store = captured_module("workflow_store", release / DRIVE_FILES[1], bundle[DRIVE_FILES[1]])
    drive = captured_module("workflow_drive", release / DRIVE_FILES[0], bundle[DRIVE_FILES[0]])
    config = drive.inspect_inputs(data, verify_runtime=False, captured_store=store)
    return binding, config, drive, store


def inspect_config(path):
    path = absolute(str(path))
    private_directory(path.parent)
    return inspect_inputs(parsed(read_file(path, MAX_CONFIG, 0o600)))


def inspect_own_release():
    release = Path(__file__).absolute().parent
    private_directory(release, 0o500)
    hashes = {name: hashlib.sha256(read_file(release / name, MAX_SOURCE, 0o444)).hexdigest()
              for name in FILES}
    expected = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    if Path(__file__).name != FILES[0] or release.name != expected:
        raise WorkflowError("Workflow must execute its immutable installed release")


def receipt_directory(store, create=False):
    state = store.root / ".literature-workflow"
    if create:
        state.mkdir(mode=0o700, exist_ok=True)
    if not os.path.lexists(str(state)):
        return None
    private_directory(state)
    receipts = state / "receipts"
    if create:
        staging = state / ".stage"
        staging.mkdir(mode=0o700, exist_ok=True)
        private_directory(staging)
        fd = os.open(str(state / ".receipt.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600):
                raise WorkflowError("Unsafe publication receipt lock")
        finally:
            os.close(fd)
        receipts.mkdir(mode=0o700, exist_ok=True)
    if not os.path.lexists(str(receipts)):
        return None  # Initialization can stop before exposing a receipt catalog.
    private_directory(receipts)
    return receipts


@contextmanager
def receipt_lock(directory, exclusive=False):
    fd = os.open(str(directory.parent / ".receipt.lock"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600):
            raise WorkflowError("Unsafe publication receipt lock")
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


@contextmanager
def staged_file(staging, prefix):
    private_directory(staging)
    fd, name = tempfile.mkstemp(prefix=prefix, dir=str(staging))
    path = Path(name)
    identity = os.fstat(fd)
    try:
        with os.fdopen(fd, "w+b") as stream:
            yield path, stream
    finally:
        try:
            current = path.lstat()
        except FileNotFoundError:
            pass  # A completed receipt was renamed into the catalog.
        else:
            if (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino):
                path.unlink()  # Only this invocation's own temporary file.


@contextmanager
def source_snapshot(source, directory, config):
    """Bound the actual opened source; Store receives only this private snapshot."""
    before = real_path(source)
    limit = config["max_object_bytes"]
    if not 0 < before.st_size <= limit:
        raise WorkflowError("Selected source is empty or exceeds the configured object bound")
    fd = os.open(str(source), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        opened = os.fstat(fd)
        if any(getattr(before, key) != getattr(opened, key) for key in FILE_FIELDS):
            raise WorkflowError("Selected source changed before it was opened")
        with staged_file(directory.parent / ".stage", "source-") as (snapshot, output):
            count, sha = 0, hashlib.sha256()
            while True:
                chunk = os.read(fd, min(1024 * 1024, limit - count + 1))
                if not chunk:
                    break
                if count + len(chunk) > limit:
                    raise WorkflowError("Selected source exceeded its byte bound during read")
                # Keep room for the immutable Store copy and bounded metadata,
                # as well as preserving the configured free-space reserve.
                required = config["min_free_bytes"] + count + 2 * len(chunk) + MAX_CONFIG
                if shutil.disk_usage(directory).free < required:
                    raise WorkflowError("Free-space reserve would be exceeded")
                output.write(chunk)
                count += len(chunk)
                sha.update(chunk)
            after, current = os.fstat(fd), source.lstat()
            if (count != before.st_size
                    or any(getattr(before, key) != getattr(after, key) for key in FILE_FIELDS)
                    or any(getattr(before, key) != getattr(current, key) for key in FILE_FIELDS)):
                raise WorkflowError("Selected source changed during snapshot")
            output.flush()
            os.fsync(output.fileno())
            os.fchmod(output.fileno(), 0o400)
            if shutil.disk_usage(directory).free < config["min_free_bytes"] + count + MAX_CONFIG:
                raise WorkflowError("Free-space reserve would be exceeded by import")
            yield snapshot, sha.hexdigest(), count
    finally:
        os.close(fd)


def checked_receipt(raw, record_sha):
    receipt = parsed(raw)
    fields = {"schema_version", "record_sha256", "object_sha256", "size_bytes",
              "status", "reason", "updated_at"}
    if (not isinstance(receipt, dict) or set(receipt) != fields
            or type(receipt["schema_version"]) is not int or receipt["schema_version"] != 1
            or receipt["record_sha256"] != record_sha
            or receipt["status"] not in ("pending", "shared")
            or receipt["reason"] not in ("publishing", "deferred", "publication-failed", "verified")
            or type(receipt["size_bytes"]) is not int or receipt["size_bytes"] <= 0
            or not isinstance(receipt["updated_at"], str) or len(receipt["updated_at"]) > 40):
        raise WorkflowError("Invalid private publication receipt")
    digest(receipt["object_sha256"])
    return receipt


def receipts(store):
    directory = receipt_directory(store)
    if directory is None:
        return {}
    result = {}
    with receipt_lock(directory):
        for path in directory.iterdir():
            if not re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
                raise WorkflowError("Unexpected publication receipt entry")
            result[path.stem] = checked_receipt(read_file(path, MAX_CONFIG, 0o600), path.stem)
            if len(result) > 100000:
                raise WorkflowError("Publication receipts exceed their bound")
    return result


def write_receipt(drive, directory, sha, record, status, reason):
    receipt = {"schema_version": 1, "record_sha256": digest(sha),
               "object_sha256": record["object_sha256"], "size_bytes": record["size_bytes"],
               "status": status, "reason": reason,
               "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}
    path = directory / (sha + ".json")
    with receipt_lock(directory, exclusive=True):
        if os.path.lexists(str(path)):
            checked_receipt(read_file(path, MAX_CONFIG, 0o600), sha)
        with staged_file(directory.parent / ".stage", "receipt-") as (temporary, stream):
            stream.write(encoded(receipt))
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(str(temporary), str(path))
        fd = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        if checked_receipt(read_file(path, MAX_CONFIG, 0o600), sha) != receipt:
            raise WorkflowError("Publication receipt did not persist exactly")
    return path


def verify_import(store, module, record):
    sha = module.record_hash(record)
    if store.records().get(sha) != record:
        raise WorkflowError("Imported record did not persist exactly")
    path = store.object_path(record["object_sha256"])
    if path.stat().st_size != record["size_bytes"]:
        raise WorkflowError("Imported object size differs")
    return sha, path


def ingest(args, config, drive, module, store):
    directory = receipt_directory(store, create=True)
    source = Path(os.path.abspath(str(args.source)))
    provenance = module.load_provenance(args.provenance_file) if args.command == "ingest-artifact" else None
    with source_snapshot(source, directory, config) as (snapshot, expected_sha, size):
        if args.command == "ingest-artifact":
            record = store.import_artifact(snapshot, args.identifier, args.media_type,
                                           args.source_url, args.rights, provenance,
                                           args.title, args.license, args.acquired_at)
        else:
            record = store.import_file(snapshot, args.identifier, args.kind, args.media_type,
                                       args.source_url, args.rights, args.title, args.license,
                                       args.alias, args.acquired_at)
        if record["object_sha256"] != expected_sha or record["size_bytes"] != size:
            raise WorkflowError("Imported bytes differ from the bounded source snapshot")
    sha, path = verify_import(store, module, record)
    result = {"status": "pending", "record_sha256": sha, "object_sha256": record["object_sha256"],
              "size_bytes": record["size_bytes"], "local_path": str(path),
              "receipt_path": str(directory / (sha + ".json")),
              "reason": "deferred" if args.defer else "publication-failed"}
    # The canonical store record is durable before any provider request. A
    # pending attempt is written first so interruption never looks shared.
    try:
        write_receipt(drive, directory, sha, record, "pending", "deferred" if args.defer else "publishing")
        if args.defer:
            return result, 2
        published = drive.run(config, "sync", selected=sha)
        if published.get("status") != "ok" or published.get("scope") != "single-record":
            raise WorkflowError("Selected publication was not verified")
        write_receipt(drive, directory, sha, record, "shared", "verified")
        result.update(status="shared", reason="verified", drive_receipt=published)
        return result, 0
    except FAILURES:
        try:
            write_receipt(drive, directory, sha, record, "pending", "publication-failed")
        except FAILURES:
            # The verified canonical record itself remains the scheduled sync's
            # retry input even if a separate receipt cannot be written.
            result["receipt_path"] = None
        return result, 2


def read_drive_status(path):
    """Retry only atomic replacements of the mutable Drive diagnostic."""
    def replaced(previous):
        try:
            current = path.lstat()
        except OSError:
            return False
        return (not os.path.samestat(previous, current)
                and all(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                        and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600
                        for info in (previous, current)))

    for attempt in range(3):
        before = path.lstat()
        try:
            raw = read_file(path, MAX_CONFIG, 0o600)
        except (FileNotFoundError, WorkflowError):
            if attempt == 2 or not replaced(before):
                raise
            continue
        return parsed(raw)


def execute(args):
    _, config, drive, module = inspect_config(args.config)
    store = module.Store(config["root"])
    if args.command in ("ingest", "ingest-artifact"):
        if args.hold_publication:
            args.defer = True
        return ingest(args, config, drive, module, store)
    if args.command == "get":
        return drive.run(config, "get", identifier=args.identifier, kind=args.kind, sha256=args.sha256), 0
    if args.command == "sync":
        if args.hold_publication:
            raise WorkflowError("Publication held")
        attempts = receipts(store)
        result = drive.run(config, "sync", selected=args.record_sha256)
        if attempts and args.record_sha256 in attempts:
            records = store.records()
            directory = receipt_directory(store)
            sha = args.record_sha256
            if sha in records and drive.have_object(store, records[sha]):
                write_receipt(drive, directory, sha, records[sha], "shared", "verified")
        # A scheduled/full sync can race later ingests. Only an explicit retry
        # of one exact record updates its local publication-attempt receipt.
        return result, 0
    if args.command == "verify":
        return store.verify(), 0
    records = store.records()
    if args.command == "list":
        identifier = module.normalize_identifier(args.identifier) if args.identifier else None
        return {sha: record for sha, record in records.items()
                if (identifier is None or identifier in record["identifiers"])
                and (args.kind is None or record["kind"] == args.kind)}, 0
    attempts = receipts(store)
    result = {"status": "ok", "node": config["node"], "role": config["role"],
              "root": config["root"], "catalog_records": len(records),
              "last_ingest_attempts": {status: sum(r["status"] == status for r in attempts.values())
                                       for status in ("pending", "shared")},
              "publication_note": "Local last-attempt receipts; scheduled Drive sync may publish later.",
              "last_drive_attempt": None, "network_used": False}
    if args.hold_publication:
        result.update(hold_publication=True,
                      publication_note="This launcher defers imports and refuses sync. Check schedules separately.")
    drive_status = store.root / ".drive-transfer" / "status.json"
    if os.path.lexists(str(drive_status)):
        private_directory(drive_status.parent)
        attempt = read_drive_status(drive_status)
        if not isinstance(attempt, dict):
            raise WorkflowError("Invalid Drive status")
        result["last_drive_attempt"] = {key: attempt[key] for key in
                                        ("operation", "status", "scope", "started_at", "finished_at")
                                        if key in attempt}
    return result, 0


def parser():
    result = ArgumentParser(description=__doc__, allow_abbrev=False)
    result.add_argument("--config", required=True, type=Path)
    result.add_argument("--hold-publication", action="store_true")
    commands = result.add_subparsers(dest="command", required=True)
    for name in ("status", "verify"):
        commands.add_parser(name, allow_abbrev=False)
    listing = commands.add_parser("list", allow_abbrev=False)
    listing.add_argument("--id", dest="identifier")
    listing.add_argument("--kind", choices=KINDS)
    get = commands.add_parser("get", allow_abbrev=False)
    get.add_argument("--id", dest="identifier", required=True)
    get.add_argument("--kind", choices=KINDS, required=True)
    get.add_argument("--sha256")
    sync = commands.add_parser("sync", allow_abbrev=False)
    sync.add_argument("--record-sha256")
    for name in ("ingest", "ingest-artifact"):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument("source", type=Path)
        command.add_argument("--id", dest="identifier", required=True)
        command.add_argument("--media-type", required=True)
        command.add_argument("--source-url", default="")
        command.add_argument("--rights", choices=RIGHTS, required=True)
        command.add_argument("--title", default="")
        command.add_argument("--license", default="")
        command.add_argument("--acquired-at")
        command.add_argument("--defer", action="store_true")
        if name == "ingest":
            command.add_argument("--kind", choices=PUBLICATION_KINDS, required=True)
            command.add_argument("--alias", action="append", default=[])
        else:
            command.add_argument("--provenance-file", required=True, type=Path)
    return result


def main(argv=None):
    try:
        args = parser().parse_args(argv)
        inspect_own_release()
        result, code = execute(args)
        print(json.dumps(result, sort_keys=True, ensure_ascii=False))
        return code
    except FAILURES as exc:
        event = getattr(exc, "transfer_receipt", {})
        if event.get("reason") == "lookup_incomplete":
            print(json.dumps({key: event[key] for key in
                              ("status", "reason", "discovery_reads", "remaining_records")}), file=sys.stderr)
            return 1
        if isinstance(exc, WorkflowError) and str(exc) == "Publication held":
            print("literature: publication held by this launcher", file=sys.stderr)
            return 1
        print("literature: operation refused or failed; no unverified publication is reported", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
