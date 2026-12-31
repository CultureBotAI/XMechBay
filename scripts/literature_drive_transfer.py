#!/usr/bin/env python3
"""Transfer an existing private literature store through one Drive folder.

Inputs: an explicit private binding config, an already authenticated dedicated
rclone config, a pinned rclone binary, and a two-file immutable runtime release.
Outputs: append-only content-addressed objects/records/manifests, a per-node head
published last, and a sanitized local receipt. Implements the Drive transfer PR
(2026-11-29); never logs credentials or provider diagnostics, discovers accounts,
authenticates, shares, deletes, evicts, or changes the existing SSH transport.
"""

from __future__ import annotations

import argparse
import configparser
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import types


FILES = ("literature_drive_transfer.py", "literature_store.py")
HASH = re.compile(r"[0-9a-f]{64}\Z")
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{10,200}\Z")
MAX_CATALOG = 32 * 1024 * 1024
MAX_OBJECT = 256 * 1024 * 1024
MAX_RECORD = 65536
MAX_PUBLISH_LIMIT = 100
LOOKUP_RECORD_LIMIT = 4
LOOKUP_DISCOVERY_SECONDS = 15
LIMITS = {"timeout_seconds": (60, 1, 600),
          "lock_wait_seconds": (330, 0, 600),
          "run_timeout_seconds": (300, 1, 3600),
          "max_object_bytes": (MAX_OBJECT, 1, MAX_OBJECT),
          "max_run_bytes": (1024**3, 1, 1024**5),
          "min_free_bytes": (1024**3, 0, 1024**5)}


class TransferError(RuntimeError):
    """A bounded transfer could not be verified; no provider text is included."""


def utc_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def failure_fields(exc):
    # Only this module's literal errors may reach diagnostics. Never render
    # provider exceptions, command lines, paths, credentials or identifiers.
    if isinstance(exc, TransferError):
        reason = {
            "A Drive transfer is already running": "lock_busy",
            "Drive lock wait expired": "lock_wait_timeout",
            "Run time bound exceeded": "run_timeout",
            "rclone time bound exceeded": "command_timeout",
            "Remote read failed or exceeded its bound": "remote_read_failed",
            "Remote upload failed": "remote_upload_failed",
            "Remote catalog listing failed": "remote_listing_failed",
            "Lookup requires one unambiguous object": "missing_or_ambiguous",
            "Lookup discovery is incomplete": "lookup_incomplete",
        }.get(str(exc))
        if not reason:
            reason = "transfer_check_failed"
            tb = exc.__traceback__
            while tb and tb.tb_next:
                tb = tb.tb_next
            if (tb and tb.tb_frame.f_code.co_filename == __file__
                    and str(exc) in tb.tb_frame.f_code.co_consts):
                reason = str(exc)
    elif isinstance(exc, subprocess.TimeoutExpired):
        reason = "process_timeout"
    elif isinstance(exc, OSError):
        reason = "os_error"
    else:
        reason = "operation_failed"
    result = {"reason": reason, "error_type": type(exc).__name__}
    if isinstance(exc, OSError) and isinstance(exc.errno, int):
        result["errno"] = exc.errno
    return result


def encoded(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def parsed(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise TransferError("Duplicate JSON field")
            result[key] = value
        return result
    def constant(value):
        raise TransferError("Non-finite JSON value")
    try:
        return json.loads(raw, object_pairs_hook=unique, parse_constant=constant)
    except (ValueError, UnicodeError, RecursionError):
        raise TransferError("Malformed bounded JSON") from None


def digest(value):
    if not isinstance(value, str) or not HASH.fullmatch(value):
        raise TransferError("Invalid digest")
    return value


def absolute(value):
    if (not isinstance(value, str) or not value.startswith("/")
            or value.startswith("//") or os.path.normpath(value) != value
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise TransferError("Expected an explicit normalized absolute path")
    return Path(value)


def real_path(path, directory=False):
    for parent in reversed(path.parents):
        if not stat.S_ISDIR(parent.lstat().st_mode):
            raise TransferError("Symlink or non-directory ancestor refused")
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or (not directory and info.st_nlink != 1):
        raise TransferError("Expected an ordinary path without links")
    return info


def private_directory(path):
    info = real_path(path, directory=True)
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise TransferError("Directory must be private and owned")


def read_file(path, limit, mode=None, owner=True):
    real_path(path)
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                or (owner and before.st_uid != os.getuid())
                or (mode is not None and stat.S_IMODE(before.st_mode) != mode)):
            raise TransferError("Invalid file ownership or permissions")
        raw = stream.read(limit + 1)
        after, current = os.fstat(stream.fileno()), path.lstat()
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_mode", "st_uid", "st_nlink")
    if (len(raw) > limit or any(getattr(before, k) != getattr(after, k) for k in fields)
            or any(getattr(before, k) != getattr(current, k) for k in fields)):
        raise TransferError("File changed or exceeded its bound")
    return raw


def file_hash(path, limit):
    info = real_path(path)
    if info.st_size > limit or info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022:
        raise TransferError("Unsafe or oversized pinned executable")
    return hashlib.sha256(read_file(path, limit, owner=False)).hexdigest()


def validate_config(data):
    required = {"schema_version", "role", "node", "hub", "peers", "root", "release",
                "rclone_binary", "rclone_sha256", "rclone_config", "remote", "folder_id"}
    if (not isinstance(data, dict) or not required <= set(data)
            or set(data) - required - set(LIMITS) - {"team_drive"}
            or type(data["schema_version"]) is not int or data["schema_version"] != 1):
        raise TransferError("Invalid Drive transfer configuration")
    out = dict(data)
    if out["role"] not in ("hub", "cache") or not isinstance(out["node"], str) or not NAME.fullmatch(out["node"]):
        raise TransferError("Invalid node or role")
    if (not isinstance(out["peers"], list) or len(out["peers"]) > 32
            or any(not isinstance(p, str) or not NAME.fullmatch(p) for p in out["peers"])
            or len(set(out["peers"])) != len(out["peers"]) or out["node"] in out["peers"]):
        raise TransferError("Invalid peer allowlist")
    if out["role"] == "hub":
        if out["hub"] is not None:
            raise TransferError("Hub cannot have another hub")
    elif (not isinstance(out["hub"], str) or not NAME.fullmatch(out["hub"])
          or out["hub"] == out["node"] or out["peers"]):
        raise TransferError("Cache requires one distinct hub")
    for name in ("root", "release", "rclone_binary", "rclone_config"):
        out[name] = str(absolute(out[name]))
    digest(out["rclone_sha256"])
    if not isinstance(out["remote"], str) or not NAME.fullmatch(out["remote"]):
        raise TransferError("Invalid explicit remote name")
    if not isinstance(out["folder_id"], str) or not DRIVE_ID.fullmatch(out["folder_id"]):
        raise TransferError("Invalid explicit Drive folder ID")
    out.setdefault("team_drive", "")
    if not isinstance(out["team_drive"], str) or (out["team_drive"] and not DRIVE_ID.fullmatch(out["team_drive"])):
        raise TransferError("Invalid Drive team binding")
    for name, (default, low, high) in LIMITS.items():
        value = out.setdefault(name, default)
        if type(value) is not int or not low <= value <= high:
            raise TransferError("Invalid transfer bound")
    root = Path(out["root"])
    for name in ("release", "rclone_binary", "rclone_config"):
        path = Path(out[name])
        if path == root or root in path.parents or path in root.parents:
            raise TransferError("Runtime and authentication must be outside the store")
    return out


def inspect_auth(config):
    """Validate one dedicated Drive binding; OAuth token bytes never leave here."""
    path = Path(config["rclone_config"])
    private_directory(path.parent)
    raw = read_file(path, 65536, mode=0o600)
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    try:
        parser.read_string(raw.decode("utf-8"))
    except (configparser.Error, UnicodeError):
        raise TransferError("Invalid private rclone configuration") from None
    if parser.defaults() or parser.sections() != [config["remote"]]:
        raise TransferError("Expected one dedicated rclone remote")
    settings = dict(parser[config["remote"]])
    allowed = {"type", "scope", "root_folder_id", "team_drive", "token", "client_id", "client_secret"}
    if (set(settings) - allowed or settings.get("type") != "drive"
            or settings.get("scope", "drive") not in ("drive", "drive.file")
            or settings.get("root_folder_id") != config["folder_id"]
            or settings.get("team_drive", "") != config.get("team_drive", "")
            or not settings.get("token")):
        raise TransferError("Private rclone provider binding differs")
    # Tokens may refresh in-place. Do not hash, freeze, print, or copy them.


def runtime_store(config, verify_runtime=True):
    release = Path(config["release"]) if verify_runtime else Path(__file__).resolve().parent
    bundle = {}
    for name in FILES:
        bundle[name] = read_file(release / name, 4 * 1024 * 1024,
                                 mode=0o444 if verify_runtime else None)
    if verify_runtime:
        info = real_path(release, directory=True)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o500:
            raise TransferError("Runtime directory is not immutable and private")
        hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in bundle.items()}
        expected = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
        if release.name != expected:
            raise TransferError("Runtime source pin differs")
    module = types.ModuleType("drive_transfer_store")
    module.__file__ = str(release / "literature_store.py")
    exec(compile(bundle["literature_store.py"], module.__file__, "exec"), module.__dict__)
    return module


def _inspect_binding(config, verify_runtime, captured_store=None):
    # Issue #55: installer inspection must use its already captured Store code,
    # rather than reopening mutable checkout sources after the bundle snapshot.
    if verify_runtime and captured_store is not None:
        raise TransferError("Installed runtime inspection cannot use a supplied module")
    if not verify_runtime and captured_store is None:
        raise TransferError("Installer inspection requires a captured Store module")
    config = validate_config(config)
    root = Path(config["root"])
    for path in (root, root / "objects", root / "objects" / "sha256", root / "records", root / ".stage"):
        private_directory(path)
    state = root / ".drive-transfer"
    if os.path.lexists(str(state)):
        private_directory(state)
    if file_hash(Path(config["rclone_binary"]), MAX_OBJECT) != config["rclone_sha256"]:
        raise TransferError("rclone executable hash differs")
    if not os.access(config["rclone_binary"], os.X_OK):
        raise TransferError("Pinned rclone is not executable")
    inspect_auth(config)
    module = runtime_store(config, True) if verify_runtime else captured_store
    return config, module


def inspect_inputs(config, verify_runtime=False, captured_store=None):
    config, module = _inspect_binding(config, verify_runtime, captured_store)
    checked_records(module, module.Store(config["root"]).records())
    return config


def _read_config(path):
    path = absolute(str(path))
    private_directory(path.parent)
    return parsed(read_file(path, 65536, mode=0o600))


def inspect_config(path, verify_runtime=True):
    return inspect_inputs(_read_config(path), verify_runtime)


def checked_records(module, records):
    if not isinstance(records, dict) or len(encoded(records)) > MAX_CATALOG:
        raise TransferError("Catalog exceeds its bound")
    sizes = {}
    for sha, record in records.items():
        digest(sha)
        if module.record_hash(record) != sha:
            raise TransferError("Catalog record hash differs")
        obj, size = record["object_sha256"], record["size_bytes"]
        if obj in sizes and sizes[obj] != size:
            raise TransferError("Conflicting object sizes")
        sizes[obj] = size
    return records


def remote_path(kind, sha=None, node=None):
    if kind == "head":
        if not isinstance(node, str) or not NAME.fullmatch(node):
            raise TransferError("Invalid node path")
        return "heads/" + node + ".json"
    digest(sha)
    if kind == "record":
        return "records/" + sha + ".json"
    if kind == "object":
        return "objects/sha256/" + sha
    if kind == "manifest" and isinstance(node, str) and NAME.fullmatch(node):
        return "manifests/" + node + "/" + sha + ".json"
    raise TransferError("Invalid fixed-layout path")


def check_remote_path(path):
    patterns = (r"heads/[a-z0-9][a-z0-9_-]{0,63}\.json",
                r"records/[0-9a-f]{64}\.json", r"objects/sha256/[0-9a-f]{64}",
                r"manifests/[a-z0-9][a-z0-9_-]{0,63}/[0-9a-f]{64}\.json")
    if not isinstance(path, str) or not any(re.fullmatch(p, path) for p in patterns):
        raise TransferError("Remote path is outside the fixed layout")
    return path


@contextmanager
def staged(state):
    fd, name = tempfile.mkstemp(prefix="transfer-", dir=str(state))
    path = Path(name)
    try:
        with os.fdopen(fd, "w+b") as stream:
            yield path, stream
    finally:
        if path.exists():
            path.unlink()


def persisted(path, raw):
    if os.path.lexists(str(path)):
        read_file(path, MAX_CATALOG, mode=0o600)
    with staged(path.parent) as (temporary, stream):
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
        os.replace(str(temporary), str(path))
    if read_file(path, max(MAX_CATALOG, len(raw)), mode=0o600) != raw:
        raise TransferError("Local receipt did not persist exactly")


class RcloneTransport:
    receive_only = False

    def __init__(self, config, state):
        self.config, self.state = config, state
        self.deadline = time.monotonic() + config["run_timeout_seconds"]
        self.transferred = 0
        self.calls = {}
        self.call_seconds = {}
        self.last_call = None
        self.last_exit = None

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TransferError("Run time bound exceeded")
        return min(remaining, self.config["timeout_seconds"])

    def account(self, size):
        if size < 0 or self.transferred + size > self.config["max_run_bytes"]:
            raise TransferError("Run byte bound exceeded")
        self.transferred += size

    def pins(self):
        if file_hash(Path(self.config["rclone_binary"]), MAX_OBJECT) != self.config["rclone_sha256"]:
            raise TransferError("rclone executable pin changed")
        runtime_store(self.config)
        inspect_auth(self.config)

    def run(self, args, output, limit):
        if self.receive_only and args[0] not in ("cat", "lsjson"):
            raise TransferError("Receive mode refuses remote writes")
        action = {"cat": "read", "lsjson": "list", "copyto": "upload", "copy": "batch"}[args[0]]
        if action != "list":
            section = args[1 if action == "read" else 2].partition(":")[2].split("/")[0]
            if section in {"records", "heads", "manifests", "objects"}:
                action += "_" + section
        self.last_call, self.last_exit = action, None
        self.pins()
        timeout = self.remaining()
        self.calls[action] = self.calls.get(action, 0) + 1
        start = time.monotonic()
        try:
            code = self._invoke(args, output, limit, timeout)
        finally:
            self.call_seconds[action] = self.call_seconds.get(action, 0.0) + (time.monotonic() - start)
        self.pins()
        return code

    def _invoke(self, args, output, limit, timeout):
        config = self.config
        command = [config["rclone_binary"], "--config", config["rclone_config"],
                   "--drive-root-folder-id", config["folder_id"],
                   "--drive-team-drive", config["team_drive"], "--drive-skip-shortcuts",
                   "--log-level", "ERROR", "--stats", "0", "--retries", "1",
                   "--low-level-retries", "1", "--checkers", "1", "--transfers", "1",
                   "--contimeout", str(max(1, min(10, int(timeout)))) + "s",
                   "--timeout", str(max(1, int(timeout))) + "s",
                   "--max-duration", str(max(1, int(timeout))) + "s"] + args
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
                                   cwd="/", start_new_session=True)
        deadline, counts = time.monotonic() + timeout, {"out": 0, "err": 0}
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ, "out")
                selector.register(process.stderr, selectors.EVENT_READ, "err")
                while selector.get_map():
                    remaining = min(deadline, self.deadline) - time.monotonic()
                    if remaining <= 0:
                        self.remaining()  # Identify the run deadline separately.
                        raise TransferError("rclone time bound exceeded")
                    for key, _ in selector.select(min(remaining, 0.25)):
                        chunk = os.read(key.fileobj.fileno(), 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        kind = key.data
                        counts[kind] += len(chunk)
                        if counts[kind] > (limit if kind == "out" else 16384):
                            raise TransferError("rclone output exceeded its bound")
                        if kind == "out":
                            self.account(len(chunk))
                            if shutil.disk_usage(self.state).free < self.config["min_free_bytes"] + len(chunk):
                                raise TransferError("Free-space reserve would be exceeded")
                            output.write(chunk)
                remaining = min(deadline, self.deadline) - time.monotonic()
                if remaining <= 0:
                    self.remaining()
                    raise TransferError("rclone time bound exceeded")
                code = process.wait(timeout=remaining)
                self.last_exit = code
            output.flush()
            return code
        except BaseException:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
            raise
        finally:
            process.stdout.close()
            process.stderr.close()

    def destination(self, path):
        return self.config["remote"] + ":" + check_remote_path(path)

    def read(self, path, limit, missing=False):
        with staged(self.state) as (_, stream):
            # Exact-file lookup avoids concatenating same-name Drive duplicates.
            code = self.run(["cat", self.destination(path), "--no-traverse", "--head", str(limit + 1)],
                            stream, limit + 1)
            if code in (3, 4) and missing and stream.tell() == 0:
                return None
            if code or stream.tell() > limit:
                raise TransferError("Remote read failed or exceeded its bound")
            stream.seek(0)
            return stream.read(limit + 1)

    def record_metadata(self, wanted):
        return self._metadata(wanted, "records", ".json", MAX_RECORD)

    def object_metadata(self, wanted):
        return self._metadata(wanted, "objects/sha256", "", self.config["max_object_bytes"])

    def _metadata(self, wanted, directory, suffix, maximum):
        """Enumerate a fixed content directory once, retaining duplicate evidence.

        Drive supplies SHA-256 for binary files in its normal listing response.
        No per-file stat, recursive traversal, or payload download is needed.
        """
        names = {digest(sha) + suffix for sha in wanted}
        if not names:
            return {}
        selection = ("\n".join(sorted(names)) + "\n").encode("ascii")
        if len(selection) > MAX_CATALOG:
            raise TransferError("Catalog selection exceeds its bound")
        if shutil.disk_usage(self.state).free < self.config["min_free_bytes"] + len(selection):
            raise TransferError("Free-space reserve would be exceeded")
        with staged(self.state) as (selection_path, selected):
            selected.write(selection)
            selected.flush()
            with staged(self.state) as (_, stream):
                # Ordinary traversal preserves duplicate names. --no-traverse
                # would instead stat one arbitrary object for each wanted name.
                code = self.run(["lsjson", self.config["remote"] + ":" + directory,
                                 "--max-depth", "1", "--disable", "ListR",
                                 "--files-from-raw", str(selection_path),
                                 "--hash-type", "SHA-256", "--no-modtime", "--no-mimetype"],
                                stream, MAX_CATALOG)
                if code:
                    raise TransferError("Remote catalog listing failed")
                stream.seek(0)
                entries = parsed(stream.read(MAX_CATALOG + 1))
        if not isinstance(entries, list):
            raise TransferError("Invalid remote catalog listing")
        grouped, identities = {}, set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue  # Cannot name an advertised entry.
            name, identity = entry.get("Name"), entry.get("ID")
            path = entry.get("Path")
            if not ((isinstance(name, str) and name in names) or (isinstance(path, str) and path in names)):
                continue  # Unreferenced objects cannot invalidate this snapshot.
            size, hashes = entry.get("Size"), entry.get("Hashes", {})
            if (not isinstance(name, str) or name not in names
                    or path != name or entry.get("IsDir") is not False
                    or not isinstance(identity, str) or not DRIVE_ID.fullmatch(identity)
                    or type(size) is not int or not 0 <= size <= maximum
                    or not isinstance(hashes, dict) or set(hashes) - {"sha256"}):
                raise TransferError("Invalid remote catalog entry")
            sha = name[:64]
            if identity in identities:
                raise TransferError("Ambiguous remote catalog entry")
            checksum = hashes.get("sha256", "")
            if checksum != "":
                digest(checksum)
            grouped.setdefault(sha, []).append((size, checksum))
            identities.add(identity)
        records = {}
        for sha, values in grouped.items():
            size, checksum = values[0]
            if len(values) > 1 and (checksum != sha or any(value != (size, sha) for value in values)):
                raise TransferError("Conflicting or unverifiable duplicate record")
            records[sha] = (size, checksum)
        return records

    def upload(self, path, source, expected_sha, size, mutable=False):
        digest(expected_sha)
        if size > max(self.config["max_object_bytes"], MAX_CATALOG):
            raise TransferError("Upload exceeds its bound")
        if file_hash(source, max(self.config["max_object_bytes"], MAX_CATALOG)) != expected_sha:
            raise TransferError("Upload source hash differs")
        if source.stat().st_size != size:
            raise TransferError("Upload source size differs")
        self.account(size)
        args = ["copyto", str(source), self.destination(path), "--checksum"]
        if not mutable:
            args.append("--immutable")
        code = self.run(args, io.BytesIO(), 1024)
        if code:
            raise TransferError("Remote upload failed")
        raw = self.read(path, size)
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != expected_sha:
            raise TransferError("Remote upload readback differs")

    def upload_bytes(self, path, raw, mutable=False):
        with staged(self.state) as (source, stream):
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            self.upload(path, source, hashlib.sha256(raw).hexdigest(), len(raw), mutable)


def read_manifest_head(transport, node):
    head_raw = transport.read(remote_path("head", node=node), 2048, missing=True)
    if head_raw is None:
        return [], None
    head = parsed(head_raw)
    if (not isinstance(head, dict) or set(head) != {"schema_version", "node", "manifest_sha256"}
            or type(head["schema_version"]) is not int or head["schema_version"] != 1
            or head["node"] != node or encoded(head) != head_raw):
        raise TransferError("Invalid node head")
    sha = digest(head["manifest_sha256"])
    raw = transport.read(remote_path("manifest", sha, node), MAX_CATALOG)
    if hashlib.sha256(raw).hexdigest() != sha:
        raise TransferError("Manifest checksum differs")
    manifest = parsed(raw)
    if (not isinstance(manifest, dict)
            or set(manifest) != {"schema_version", "node", "record_schema_versions", "records"}
            or type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1
            or manifest["node"] != node or manifest["record_schema_versions"] != [1, 2]
            or any(type(value) is not int for value in manifest["record_schema_versions"])
            or not isinstance(manifest["records"], list) or encoded(manifest) != raw):
        raise TransferError("Invalid node manifest")
    hashes = manifest["records"]
    for item in hashes:
        digest(item)
    if hashes != sorted(set(hashes)):
        raise TransferError("Manifest record hashes must be sorted and unique")
    return hashes, head_raw


def read_records(transport, module, hashes, *, cached_records=None, metadata=None):
    records, total = {}, 0
    for item in hashes:
        if metadata is not None:
            if item not in metadata:
                raise TransferError("Advertised remote record is missing")
            size, checksum = metadata[item]
            if checksum and checksum != item:
                raise TransferError("Remote record checksum differs")
        if (cached_records is not None and item in cached_records
                and (metadata is None or checksum == item)):
            record_raw = module.canonical_bytes(cached_records[item])
        else:
            record_raw = transport.read(remote_path("record", item), MAX_RECORD)
        if metadata is not None and len(record_raw) != size:
            raise TransferError("Remote record size differs")
        total += len(record_raw) + len(item) + 8
        if len(record_raw) > MAX_RECORD or total > MAX_CATALOG or hashlib.sha256(record_raw).hexdigest() != item:
            raise TransferError("Catalog exceeds bounds or record checksum differs")
        record = parsed(record_raw)
        if module.record_hash(record) != item or module.canonical_bytes(record) != record_raw:
            raise TransferError("Remote record is not canonical")
        records[item] = record
    return checked_records(module, records)


def read_manifest(transport, module, node, *, cached_records=None):
    hashes, head_raw = read_manifest_head(transport, node)
    return read_records(transport, module, hashes, cached_records=cached_records), head_raw


def have_object(store, record):
    try:
        path = store.object_path(record["object_sha256"])
    except FileNotFoundError:
        return False
    if path.stat().st_size != record["size_bytes"]:
        raise TransferError("Local object size differs")
    return True


def read_verified_object(transport, record, config, *, allow_absent=False):
    sha, size = record["object_sha256"], record["size_bytes"]
    if size > config["max_object_bytes"]:
        raise TransferError("Requested object exceeds its bound")
    path = remote_path("object", sha)
    raw = transport.read(path, size, missing=True) if allow_absent else transport.read(path, size)
    if allow_absent and raw is None:
        return None
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != sha:
        raise TransferError("Remote object checksum or size differs")
    return raw


def ensure_object(store, transport, record, state, config):
    if have_object(store, record):
        return False
    if shutil.disk_usage(state).free < config["min_free_bytes"] + 2 * record["size_bytes"]:
        raise TransferError("Free-space reserve would be exceeded")
    raw = read_verified_object(transport, record, config)
    with staged(state) as (source, stream):
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
        store.install_object(source, record["object_sha256"])
    if not have_object(store, record):
        raise TransferError("Imported object did not persist")
    return True


def lookup_key(identifier, kind):
    return hashlib.sha256(encoded([identifier, kind])).hexdigest()


def lookup_checkpoint(state, module):
    """Keep partial metadata out of the searchable and publishable store."""
    path = state / "lookup-v1.json"
    if not os.path.lexists(str(path)):
        return {}, set()
    raw = read_file(path, MAX_CATALOG, mode=0o600)
    data = parsed(raw)
    if (not isinstance(data, dict) or set(data) != {"pending", "records"}
            or not isinstance(data["pending"], list) or encoded(data) != raw):
        raise TransferError("Invalid lookup checkpoint")
    pending = {digest(key) for key in data["pending"]}
    records = checked_records(module, data["records"])
    if any(len(module.canonical_bytes(record)) > MAX_RECORD for record in records.values()):
        raise TransferError("Oversized lookup record")
    return records, pending


def save_lookup(state, config, records, pending):
    raw = encoded({"records": records, "pending": sorted(pending)})
    if len(raw) > MAX_CATALOG:
        raise TransferError("Lookup checkpoint exceeds its bound")
    if shutil.disk_usage(state).free < config["min_free_bytes"] + len(raw):
        raise TransferError("Free-space reserve would be exceeded")
    persisted(state / "lookup-v1.json", raw)


def unresolved_queries(pending, local, discovered):
    """A complete snapshot resolves earlier queries too, except competing versions."""
    first, ambiguous = {}, set()
    for catalog in (local, discovered):
        for record in catalog.values():
            for identifier in record["identifiers"]:
                key = lookup_key(identifier, record["kind"])
                if key in pending:
                    obj = record["object_sha256"]
                    if first.setdefault(key, obj) != obj:
                        ambiguous.add(key)
    return ambiguous


def discover_cache(config, module, transport, state, local, saved, pending, query, receipt):
    """Issue #360. Reconcile by immutable hash against a fresh hub snapshot."""
    receipt.update(scope="lookup", discovery_limit=LOOKUP_RECORD_LIMIT,
                   discovery_reads=0, uploaded_objects=0, downloaded_objects=0)
    # A scheduled receive between attempts could install just one version.
    # Remember the query before any remote call so a retry cannot mistake
    # that prefix for a complete answer, even after a provider timeout.
    if query not in pending:
        pending.add(query)
        save_lookup(state, config, saved, pending)
    deadline = transport.deadline
    transport.deadline = min(deadline, time.monotonic() + LOOKUP_DISCOVERY_SECONDS)
    try:
        hashes, head = read_manifest_head(transport, config["hub"])
        if head is None:
            raise TransferError("Hub manifest unavailable for lookup")
        staged_records = {key: saved[key] for key in hashes if key not in local and key in saved}
        known = checked_records(module, {**local, **staged_records})
        sizes = {r["object_sha256"]: r["size_bytes"] for r in known.values()}
        catalog_bytes = len(encoded(known))
        missing = [key for key in hashes if key not in local and key not in staged_records]
        receipt.update(remaining_records=len(missing))
        for key in missing[:LOOKUP_RECORD_LIMIT]:
            if time.monotonic() >= transport.deadline:
                break
            try:
                record = read_records(transport, module, [key])[key]
            except TransferError as exc:
                if str(exc) == "Run time bound exceeded" and transport.deadline < deadline:
                    break
                raise
            if sizes.setdefault(record["object_sha256"], record["size_bytes"]) != record["size_bytes"]:
                raise TransferError("Conflicting object sizes")
            # Charge conservatively for the comma between dictionary entries.
            catalog_bytes += len(encoded({key: record})) - 2
            if catalog_bytes > MAX_CATALOG:
                raise TransferError("Catalog exceeds its bound")
            staged_records[key] = record
            save_lookup(state, config, staged_records, pending)
            receipt["discovery_reads"] += 1
            receipt["remaining_records"] -= 1
        if receipt["remaining_records"]:
            raise TransferError("Lookup discovery is incomplete")
        return staged_records
    finally:
        transport.deadline = deadline


def retrieve(config, module, store, transport, state, identifier, kind, sha256,
             local, checkpoint, query, receipt):
    """Issue #59: get performs only catalog reads and the requested object read.

    A known local record needs no cloud catalog discovery. Otherwise caches may
    install the validated hub catalog without payloads; hubs install only the
    requested records, after their complete object has been verified. This path
    never publishes records, manifests or heads and never batches abstracts.
    """
    def matching(records):
        return {sha: record for sha, record in records.items()
                if identifier in record["identifiers"] and record["kind"] == kind
                and (sha256 is None or record["object_sha256"] == sha256)}

    transport.receive_only = True
    saved, pending = checkpoint
    matches = matching(local)
    discovered = {}
    cache = config["role"] == "cache"
    cold = not matches or (sha256 is None and query in pending)
    if cold and cache:
        discovered = discover_cache(config, module, transport, state, local, saved, pending, query, receipt)
        matches.update(matching(discovered))
        save_lookup(state, config, discovered, unresolved_queries(pending, local, discovered))
    elif cold:
        for node in [config["node"]] + config["peers"]:
            records, _ = read_manifest(transport, module, node, cached_records=local)
            discovered.update(records)
        combined = checked_records(module, dict(local, **discovered))
        matches = matching(combined)
    hashes = {record["object_sha256"] for record in matches.values()}
    if len(hashes) != 1:
        raise TransferError("Lookup requires one unambiguous object")
    record = next(iter(matches.values()))
    downloaded = ensure_object(store, transport, record, state, config)
    expected = matches
    if discovered:
        if not downloaded:
            # A new citation can refer to a payload already held under another record.
            read_verified_object(transport, record, config)
        # Bound the final store writes too. A larger snapshot stays private.
        if cache:
            expected = discovered if len(discovered) <= LOOKUP_RECORD_LIMIT else {next(iter(matches)): record}
        store.install_records(expected.values())
    persisted_records = checked_records(module, store.records())
    if any(persisted_records.get(sha) != value for sha, value in expected.items()):
        raise TransferError("Retrieved catalog records did not persist exactly")
    path = store.resolve(identifier, kind, sha256)
    return {"scope": "single-object", "catalog_records": len(persisted_records),
            "downloaded_objects": int(downloaded), "uploaded_objects": 0,
            "object_sha256": next(iter(hashes)), "local_path": str(path)}


def publish_manifest(transport, node, records, old_head, *, recheck=False):
    manifest = {"schema_version": 1, "node": node,
                "record_schema_versions": [1, 2], "records": sorted(records)}
    raw = encoded(manifest)
    if len(raw) > MAX_CATALOG:
        raise TransferError("Manifest exceeds its bound")
    sha = hashlib.sha256(raw).hexdigest()
    head = encoded({"schema_version": 1, "node": node, "manifest_sha256": sha})
    if head != old_head:
        transport.upload_bytes(remote_path("manifest", sha, node), raw)
        if recheck and transport.read(remote_path("head", node=node), 2048,
                                      missing=old_head is None) != old_head:
            raise TransferError("Publication head changed before update")
        transport.upload_bytes(remote_path("head", node=node), head, mutable=True)
    return sha, head


def recovery_plan(path, expected, config):
    """Check a separately approved, private and destination-bound allowlist."""
    path = absolute(str(path))
    private_directory(path.parent)
    raw = read_file(path, MAX_CATALOG, mode=0o600)
    if hashlib.sha256(raw).hexdigest() != digest(expected):
        raise TransferError("Recovery plan checksum differs")
    plan = parsed(raw)
    if (config["role"] != "cache" or not config["lock_wait_seconds"]
            or not isinstance(plan, dict) or encoded(plan) != raw
            or set(plan) != {"schema_version", "node", "config_sha256", "base_records", "approved_records"}
            or type(plan["schema_version"]) is not int or plan["schema_version"] != 1
            or plan["node"] != config["node"]
            or plan["config_sha256"] != hashlib.sha256(encoded(config)).hexdigest()):
        raise TransferError("Invalid recovery plan or destination")
    for key in ("base_records", "approved_records"):
        values = plan[key]
        if (not isinstance(values, list) or not values
                or len(values) != len({digest(sha) for sha in values})):
            raise TransferError("Recovery requires distinct record hashes")
    if set(plan["base_records"]).intersection(plan["approved_records"]):
        raise TransferError("Recovery plan overlaps prior publication")
    return plan


def recovery_rights(record):
    """A narrow metadata screen. An explicit review of each record is still required."""
    return (record["rights"] == "open-access" and bool(record["source_url"])
            and record["license"].strip() in {
                "CC BY 4.0", "CC-BY-4.0", "https://creativecommons.org/licenses/by/4.0/",
                "CC0", "CC0-1.0", "https://creativecommons.org/publicdomain/zero/1.0/",
            })


def recovery_queue(plan, local, own, peers):
    """Resume from the checked head, never from a last-attempt counter."""
    base, allowed = set(plan["base_records"]), set(plan["approved_records"])
    if not base <= own <= base | allowed:
        raise TransferError("Review changed recovery baseline")
    queue = [key for key in plan["approved_records"] if key not in own and key not in peers]
    for key in allowed:
        record = local.get(key)
        if not record or not recovery_rights(record):
            raise TransferError("Missing recovery record or rights evidence")
    return queue


@contextmanager
def measured(timings, field):
    start = time.monotonic()
    try:
        yield
    finally:
        timings[field] += time.monotonic() - start


def bounded_exchange(config, module, store, transport, state, limit, receipt, *, recovery=None,
                     receive_only=False):
    """Advance at most limit distinct records from this snapshot. Each published
    unit has its own read-back head, so later failure cannot roll it back."""
    hub = config["role"] == "hub"
    node = config["node"]
    if receive_only:
        if hub or recovery is not None:
            raise TransferError("Receive mode requires a cache without a publication plan")
        transport.receive_only = True
        # Leave time to finish a local install and persist the receipt. Never
        # interrupt the store writer halfway through a durable checkpoint.
        reserve = min(30, config["run_timeout_seconds"] / 10)
        receipt["checkpoint_reserve_seconds"] = reserve
        transport.deadline -= reserve
        timings = receipt["timings"]
        with measured(timings, "catalog_seconds"):
            local = store.snapshot()
    else:
        local = checked_records(module, store.records())
    own_hashes, head = read_manifest_head(transport, node)
    own, peers = set(own_hashes), set()
    if recovery is not None and (hub or head is None):
        raise TransferError("Recovery requires an existing cache head")
    peers_to_read = config["peers"] if hub else [config["hub"]]
    for peer in peers_to_read:
        hashes, peer_head = read_manifest_head(transport, peer)
        if receive_only and peer_head is None:
            raise TransferError("Receive mode requires a verified hub head")
        if recovery is not None and peer_head is None:
            raise TransferError("Recovery requires a verified hub head")
        peers.update(hashes)
    advertised = own | peers
    planned = recovery_queue(recovery, local, own, peers) if recovery is not None else []
    wanted = advertised.union(planned[:limit])
    metadata = transport.record_metadata(wanted) if wanted else {}
    for sha in advertised:
        if sha not in metadata:
            raise TransferError("Advertised remote record is missing")
        size, checksum = metadata[sha]
        if (checksum and checksum != sha) or (sha in local and size != len(module.canonical_bytes(local[sha]))):
            raise TransferError("Advertised remote record metadata differs")

    # File presence is a scheduling hint. A selected unit and the eventual
    # complete receipt require actual content verification.
    available = {}

    def file_present(record):
        obj = record["object_sha256"]
        if obj not in available:
            available[obj] = store.has_object_file(obj)
        return available[obj]

    incoming = advertised - local.keys()
    missing_payloads = {}
    for sha in advertised & local.keys():
        if (hub or local[sha]["kind"] == "abstract") and not file_present(local[sha]):
            incoming.add(sha)
            missing_payloads.setdefault(local[sha]["object_sha256"], set()).add(sha)
    if hub:
        outgoing = (local.keys() | peers) - own
    else:
        outgoing = {sha for sha in local.keys() - advertised if file_present(local[sha])}
    known_objects = {local[sha]["object_sha256"] for sha in advertised & local.keys()}
    unchecked_records = {sha for sha in advertised if not metadata[sha][1]}
    verified_local_objects = set()

    # Recover the node's prior publication first, especially a restored hub.
    # A forwarded peer record consumes one unit for both import and publication.
    restore = incoming & own
    eligible = incoming if receive_only else incoming | outgoing
    queue = sorted(restore) + sorted(eligible - restore)
    if receive_only:
        receipt.update(excluded_outgoing=len(outgoing), hub_manifest_sha256=parsed(peer_head)["manifest_sha256"])
    detached = {}
    if recovery is not None:
        # Do not confuse missing bytes with a completed record or consume the
        # recovery limit on background downloads.
        queue = planned
        if not set(queue) <= outgoing:
            raise TransferError("Recovery payload unavailable")
        receipt.update(recovery_remaining=len(queue), excluded_outgoing=len(outgoing) - len(queue))
        completed = set(recovery["approved_records"]) & advertised
        # A new cumulative manifest must not propagate a broken baseline.
        # Check all prior cache entries in the same bounded provider listing.
        checkpoints = own | completed
        if not checkpoints <= local.keys():
            raise TransferError("Missing local recovery checkpoint metadata")
        wanted_objects = {local[key]["object_sha256"] for key in checkpoints.union(queue[:limit])}
        detached = transport.object_metadata(wanted_objects)
        for key in checkpoints:
            obj = local[key]["object_sha256"]
            if metadata[key][1] != key or detached.get(obj) != (local[key]["size_bytes"], obj):
                raise TransferError("Unverified recovery checkpoint")
        receipt["verified_prior_records"] = len(completed)
    receipt.update(catalog_records=len(local), published_records=len(own),
                   starting_published_records=len(own),
                   starting_manifest_sha256=parsed(head)["manifest_sha256"] if head else None,
                   starting_incoming_records=len(incoming), starting_publication_records=len(outgoing),
                   remaining_incoming_records=len(incoming), remaining_publication_records=len(outgoing),
                   downloaded_objects=0, uploaded_objects=0, added_to_manifest=0,
                   manifest_sha256=parsed(head)["manifest_sha256"] if head else None)
    processed = 0
    for sha in queue:
        if processed == limit:
            break
        if sha not in incoming and sha not in outgoing:
            continue  # Already restored through another record's verified payload.
        if receive_only and time.monotonic() >= transport.deadline:
            receipt["stop_reason"] = "checkpoint_reserve"
            return "partial"
        processed += 1
        if sha in advertised:
            # Reopen the canonical record bytes for this unit, including warm
            # peer records the hub is about to advertise under its own head.
            record = read_records(transport, module, [sha], metadata=metadata)[sha]
            unchecked_records.discard(sha)
        else:
            record = local[sha]
        obj = record["object_sha256"]
        downloaded = False
        if sha in incoming:
            if receive_only:
                store.check_candidate(sha, record)
            elif sha not in local:
                checked_records(module, {**local, sha: record})
            if hub or record["kind"] == "abstract":
                downloaded = ensure_object(store, transport, record, state, config)
                verified_local_objects.add(obj)
                receipt["downloaded_objects"] += int(downloaded)
            if receive_only:
                with measured(timings, "install_seconds"):
                    store.install_records([record])
                with measured(timings, "verification_seconds"):
                    saved = store.remember(sha)
            else:
                store.install_records([record])
                saved = store.records().get(sha)
            if saved != record:
                raise TransferError("Imported record did not persist exactly")
            local[sha] = record
            incoming.discard(sha)
            if obj in verified_local_objects:
                # Only already-installed metadata was included in this index.
                incoming.difference_update(missing_payloads.get(obj, ()))
            receipt.update(catalog_records=len(local), remaining_incoming_records=len(incoming))
        if receive_only:
            continue
        if sha in outgoing:
            inherited = unchecked_records & own
            if inherited:
                read_records(transport, module, sorted(inherited), metadata=metadata)
                unchecked_records.difference_update(inherited)
            if record["size_bytes"] > config["max_object_bytes"] or not have_object(store, record):
                raise TransferError("New publication requires a complete bounded local object")
            verified_local_objects.add(obj)
            if recovery is not None:
                if sha in metadata:
                    if read_records(transport, module, [sha], metadata=metadata)[sha] != record:
                        raise TransferError("Recovery record differs")
                if obj in detached and detached[obj] != (record["size_bytes"], obj):
                    raise TransferError("Recovery object metadata differs")
            if sha in advertised or obj in known_objects or obj in detached:
                if not downloaded:
                    read_verified_object(transport, record, config)
            else:
                transport.upload(remote_path("object", obj), store.object_path(obj), obj, record["size_bytes"])
                receipt["uploaded_objects"] += 1
            if sha not in advertised and (recovery is None or sha not in metadata):
                transport.upload_bytes(remote_path("record", sha), module.canonical_bytes(record))
            if recovery is None:
                manifest_sha, head = publish_manifest(transport, node, own | {sha}, head)
            else:
                manifest_sha, head = publish_manifest(transport, node, own | {sha}, head, recheck=True)
            own.add(sha)
            known_objects.add(obj)
            outgoing.remove(sha)
            receipt.update(manifest_sha256=manifest_sha, published_records=len(own),
                           remaining_publication_records=len(outgoing))
            receipt["added_to_manifest"] += 1
            if recovery is not None:
                receipt["recovery_remaining"] -= 1
    if recovery is not None:
        return "partial" if receipt["recovery_remaining"] else "ok"
    if not incoming and (receive_only or not outgoing):
        # A settled bounded run must also resolve any advertised record for
        # which the provider supplied no strong hash. Defer this fallback
        # until after progress is durable, even on a cold provider.
        if unchecked_records:
            if receive_only and len(unchecked_records) > limit - processed:
                # Missing provider checksums cannot turn the last small
                # receive into a full catalog download or an unverified OK.
                receipt.update(stop_reason="verification_limit",
                               remaining_unverified_records=len(unchecked_records))
                return "partial"

            def audit_candidates():
                # Keep one aggregate size and integrity check across the
                # audit, stopping only between complete provider reads.
                for item in sorted(unchecked_records):
                    if receive_only and time.monotonic() >= transport.deadline:
                        return
                    yield item

            audited = read_records(transport, module, audit_candidates(), metadata=metadata)
            if len(audited) != len(unchecked_records):
                receipt.update(stop_reason="checkpoint_reserve",
                               remaining_unverified_records=len(unchecked_records) - len(audited))
                return "partial"
        verification = measured(timings, "verification_seconds") if receive_only else nullcontext()
        with verification:
            for sha, record in local.items():
                obj = record["object_sha256"]
                if (hub or (sha in advertised and record["kind"] == "abstract")) and obj not in verified_local_objects:
                    if not have_object(store, record):
                        raise TransferError("Completed snapshot lacks its required local object")
                    verified_local_objects.add(obj)
    if receive_only:
        return "partial" if incoming else "ok"
    if head is None:
        receipt["manifest_sha256"], _ = publish_manifest(transport, node, own, None)
    return "partial" if incoming or outgoing else "ok"


def selected_cache_exchange(config, module, store, transport, state, selected):
    """Verify one cache publication using manifest membership, never peer catalog hydration."""
    node, hub = config["node"], config["hub"]
    local = checked_records(module, store.records())
    own, old_head = read_manifest_head(transport, node)
    peers, hub_head = read_manifest_head(transport, hub)
    advertised = set(own) | set(peers)
    manifest = parsed(old_head)["manifest_sha256"] if old_head else None
    downloaded = uploaded = added = 0
    if selected in advertised:
        # A scheduled publication may already have resolved a pending attempt.
        # Membership alone cannot attest either the citation or its payload.
        record = read_records(transport, module, [selected])[selected]
        checked_records(module, {**local, selected: record})
        if record["kind"] == "abstract":
            downloaded = int(ensure_object(store, transport, record, state, config))
        if not downloaded:
            read_verified_object(transport, record, config)
        store.install_records([record])
        local = store.records()
        if local.get(selected) != record:
            raise TransferError("Imported record did not persist exactly")
        witness = node if selected in own else hub
        if selected not in read_manifest_head(transport, witness)[0]:
            raise TransferError("Selected record disappeared during verification")
    else:
        record = local.get(selected)
        if record is None or not have_object(store, record):
            raise TransferError("Selected canary record is unavailable")
        # A prior interrupted attempt can leave immutable bytes without a head.
        # Reuse only exact matches and fail closed on a broken shared payload.
        path = remote_path("record", selected)
        raw = module.canonical_bytes(record)
        existing = transport.read(path, MAX_RECORD, missing=True)
        if existing is not None and existing != raw:
            raise TransferError("Detached record differs from selected record")
        obj = record["object_sha256"]
        shared = any(key in advertised and item["object_sha256"] == obj
                     for key, item in local.items())
        if read_verified_object(transport, record, config, allow_absent=not shared) is None:
            transport.upload(remote_path("object", obj), store.object_path(obj), obj, record["size_bytes"])
            uploaded = 1
        if existing is None:
            transport.upload_bytes(path, raw)
        # Carry forward the complete verified membership even on a cold cache.
        expected = set(own) | {selected}
        manifest, head = publish_manifest(transport, node, expected, old_head, recheck=True)
        confirmed, current = read_manifest_head(transport, node)
        if current != head or set(confirmed) != expected:
            raise TransferError("Selected publication did not persist exactly")
        added = 1
    return {"scope": "single-record", "catalog_records": len(local),
            "published_records": len(own) + added, "added_to_manifest": added,
            "manifest_sha256": manifest, "uploaded_objects": uploaded,
            "hub_manifest_sha256": parsed(hub_head)["manifest_sha256"] if hub_head else None,
            "downloaded_objects": downloaded}


def exchange(config, module, store, transport, state, selected=None):
    if selected is not None:
        digest(selected)
        if config["role"] == "cache":
            return selected_cache_exchange(config, module, store, transport, state, selected)
    local = checked_records(module, store.records())
    nodes = config["peers"] if config["role"] == "hub" else [config["hub"]]
    remote = {}
    if selected is None:
        # Capture advertised membership before listing. A concurrent publisher
        # may add other records; those do not change these manifest snapshots.
        snapshots = {node: read_manifest_head(transport, node) for node in [config["node"]] + nodes}
        wanted = {sha for hashes, _ in snapshots.values() for sha in hashes}
        metadata = transport.record_metadata(wanted) if wanted else {}
        own_hashes, old_head = snapshots[config["node"]]
        own = read_records(transport, module, own_hashes, cached_records=local, metadata=metadata)
        for node in nodes:
            records = read_records(transport, module, snapshots[node][0], cached_records=local, metadata=metadata)
            remote.update(records)
    else:
        # The selected record itself must always be read from Drive. Unrelated
        # manifest entries retain the selected-operation warm-cache semantics.
        cached_records = dict(local)
        cached_records.pop(selected, None)
        own, old_head = read_manifest(transport, module, config["node"], cached_records=cached_records)
        for node in nodes:
            records, _ = read_manifest(transport, module, node, cached_records=cached_records)
            remote.update(records)
    checked_records(module, dict(local, **remote, **{k: v for k, v in own.items() if k not in remote}))
    # A node's previous publication is also a recoverable source. In particular,
    # a hub with a newly initialized local store must restore its own complete
    # objects before re-advertising that catalog.
    all_sources = dict(own, **remote)
    incoming = {sha: r for sha, r in all_sources.items() if selected is None or sha == selected}
    downloaded = 0
    for record in incoming.values():
        installed = False
        if config["role"] == "hub" or record["kind"] == "abstract":
            installed = ensure_object(store, transport, record, state, config)
            downloaded += installed
        if selected is not None and not installed:
            read_verified_object(transport, record, config)
    store.install_records(incoming.values())
    local = checked_records(module, store.records())
    for sha, record in incoming.items():
        if local.get(sha) != record:
            raise TransferError("Imported record did not persist exactly")
        if config["role"] == "hub" and not have_object(store, record):
            raise TransferError("Hub record lacks its complete object")
    eligible = {}
    for sha, record in local.items():
        if selected is not None and sha != selected:
            continue
        if have_object(store, record):
            if config["role"] == "hub" or sha not in remote or sha in own:
                eligible[sha] = record
        elif config["role"] == "hub":
            raise TransferError("Hub publication requires complete objects")
    if selected is not None and selected not in eligible and selected not in incoming:
        raise TransferError("Selected canary record is unavailable")
    published = checked_records(module, dict(own, **eligible))
    known_objects = {r["object_sha256"] for r in own.values()}
    if selected in incoming:
        known_objects.add(incoming[selected]["object_sha256"])
    uploaded = 0
    for sha in sorted(set(published) - set(own)):
        record = published[sha]
        if record["size_bytes"] > config["max_object_bytes"]:
            raise TransferError("Publication object exceeds its bound")
        if not have_object(store, record):
            raise TransferError("New publication lacks a complete local object")
        obj = record["object_sha256"]
        if obj not in known_objects:
            transport.upload(remote_path("object", obj), store.object_path(obj), obj, record["size_bytes"])
            known_objects.add(obj)
            uploaded += 1
        elif selected is not None and selected not in incoming:
            # Another record advertises this payload. Verify it before publishing a new citation.
            read_verified_object(transport, record, config)
        transport.upload_bytes(remote_path("record", sha), module.canonical_bytes(record))
    sha, _ = publish_manifest(transport, config["node"], published, old_head)
    return {"catalog_records": len(local), "published_records": len(published),
            "downloaded_objects": downloaded, "uploaded_objects": uploaded,
            "manifest_sha256": sha, "scope": "single-record" if selected else "full-catalog"}


@contextmanager
def operation_lock(state, wait_seconds=0):
    if type(wait_seconds) is not int or not 0 <= wait_seconds <= 600:
        raise TransferError("Invalid lock wait bound")
    lock = state / "lock"
    fd = os.open(str(lock), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600):
            raise TransferError("Unsafe transfer lock")
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not wait_seconds:
                    raise TransferError("A Drive transfer is already running") from None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TransferError("Drive lock wait expired") from None
                time.sleep(min(0.25, remaining))
                if time.monotonic() >= deadline:
                    raise TransferError("Drive lock wait expired") from None
        if not os.path.samestat(info, lock.lstat()):
            raise TransferError("Transfer lock changed while waiting")
        yield
    finally:
        os.close(fd)


@contextmanager
def logged_attempt(state, receipt, wait_seconds, started=None):
    start = time.monotonic()
    phase = "lock"
    try:
        with operation_lock(state, wait_seconds):
            acquired = time.monotonic()
            receipt["lock_wait_seconds"] = round(acquired - start, 3)
            phase = "transfer"
            try:
                yield
            except Exception as exc:
                receipt.update(failure_fields(exc), status="failed", phase=phase)
                raise
            finally:
                receipt["transfer_seconds"] = round(time.monotonic() - acquired, 3)
                if started is not None:
                    receipt["timings"]["total_seconds"] = round(time.monotonic() - started, 6)
                receipt["finished_at"] = utc_now()
                try:
                    persisted(state / "status.json", encoded(receipt))
                except Exception:
                    phase = "receipt"
                    raise
    except Exception as exc:
        if phase == "lock":
            receipt["lock_wait_seconds"] = round(time.monotonic() - start, 3)
            if started is not None:
                receipt["timings"]["total_seconds"] = round(time.monotonic() - started, 6)
        # Only the lock owner may update status.json. A waiting or failed
        # process has its own durable result, even if a later run succeeds.
        receipt.update(failure_fields(exc), phase=phase, status="failed")
        receipt.setdefault("finished_at", utc_now())
        event = {k: v for k, v in receipt.items() if k not in ("local_path", "object_sha256")}
        exc.transfer_receipt = event
        try:
            folder = state / "failures"
            folder.mkdir(mode=0o700, exist_ok=True)
            private_directory(folder)
            persisted(folder / ("%d-%d.json" % (time.time_ns(), os.getpid())), encoded(event))
        except Exception:
            event["failure_log_error"] = True
            print(json.dumps(event, sort_keys=True), file=sys.stderr)
        raise


def run(config, operation="sync", selected=None, identifier=None, kind=None, sha256=None,
        transport_factory=RcloneTransport, *, publish_limit=None, plan_path=None, plan_sha256=None,
        receive_limit=None, _started=None):
    started = time.monotonic() if _started is None else _started
    if operation == "receive":
        # Validate the catalog once under the Drive lock before any remote I/O.
        config, module = _inspect_binding(config, True)
    else:
        config = inspect_inputs(config, verify_runtime=True)
        module = runtime_store(config)
    if Path(__file__).absolute() != Path(config["release"]) / FILES[0]:
        raise TransferError("Mutations must execute the pinned runtime")
    if operation not in ("sync", "get", "receive"):
        raise TransferError("Invalid operation")
    if operation == "receive" or receive_limit is not None:
        if (operation != "receive" or config["role"] != "cache" or type(receive_limit) is not int
                or not 1 <= receive_limit <= MAX_PUBLISH_LIMIT
                or any(x is not None for x in (selected, publish_limit, plan_path, plan_sha256))):
            raise TransferError("Invalid receive-only request")
    if publish_limit is not None and (operation != "sync" or selected is not None
                                      or type(publish_limit) is not int or not 1 <= publish_limit <= MAX_PUBLISH_LIMIT):
        raise TransferError("Invalid periodic publication limit")
    recovery = None
    if plan_path is not None or plan_sha256 is not None:
        if publish_limit is None or not plan_path or not plan_sha256:
            raise TransferError("Recovery requires a plan, digest and limit")
        recovery = recovery_plan(plan_path, plan_sha256, config)
    if operation == "get":
        identifier = module.normalize_identifier(identifier)
        if kind not in module.KINDS or selected is not None:
            raise TransferError("Invalid get request")
        if sha256 is not None:
            digest(sha256)
    store = (module.ReceiveStore(config["root"], MAX_CATALOG) if operation == "receive"
             else module.Store(config["root"]))
    state = store.root / ".drive-transfer"
    state.mkdir(mode=0o700, exist_ok=True)
    private_directory(state)
    limit = receive_limit if operation == "receive" else publish_limit
    wait = config["lock_wait_seconds"] if limit is not None else 0
    receipt = {"schema_version": 1, "node": config["node"], "operation": operation,
               "started_at": utc_now(), "status": "failed", "lock_wait_limit": wait}
    if selected is not None:
        receipt.update(scope="single-record")
    if publish_limit is not None:
        receipt.update(scope="bounded-catalog", publish_limit=publish_limit)
    if operation == "receive":
        receipt.update(scope="incoming-only", receive_limit=receive_limit)
    if recovery is not None:
        receipt.update(scope="approved-outgoing", plan_sha256=plan_sha256)
    if operation == "receive":
        receipt["timings"] = dict(preflight_seconds=round(time.monotonic() - started, 6),
                                  catalog_seconds=0.0, install_seconds=0.0,
                                  verification_seconds=0.0, writer_wait_seconds=0.0)
    with logged_attempt(state, receipt, wait, started if operation == "receive" else None):
        transport = None
        try:
            # Issue #54: a verified unique local object remains usable offline.
            # Keep both normal local locks and receipt persistence, but do not
            # construct a transport or start a subprocess on this path.
            if operation == "get":
                query = lookup_key(identifier, kind)
                with store._writer():
                    records = checked_records(module, store.records())
                    matches = [r for r in records.values()
                               if identifier in r["identifiers"] and r["kind"] == kind
                               and (sha256 is None or r["object_sha256"] == sha256)]
                    hashes = {r["object_sha256"] for r in matches}
                    if len(hashes) > 1:
                        raise TransferError("Lookup requires one unambiguous object")
                    # An explicit local hash needs only its own verified
                    # record and bytes, even if discovery state is unusable.
                    checkpoint = ({}, set())
                    if config["role"] == "cache" and (not hashes or sha256 is None):
                        checkpoint = lookup_checkpoint(state, module)
                    saved, pending = checkpoint
                    if hashes and sha256 is None and query not in pending and any(
                            identifier in r["identifiers"] and r["kind"] == kind and r["object_sha256"] not in hashes
                            for r in saved.values()):
                        # An alternate version may be known through another
                        # query's aliases. Recheck it against the current head.
                        pending.add(query)
                        save_lookup(state, config, saved, pending)
                    if hashes and (sha256 is not None or query not in pending):
                        try:
                            path = store.resolve(identifier, kind, sha256)
                        except FileNotFoundError:
                            pass  # Catalog-only cache; use the bounded transport.
                        else:
                            receipt.update(status="ok", scope="local-cache",
                                           catalog_records=len(records),
                                           object_sha256=next(iter(hashes)), local_path=str(path),
                                           transferred_bytes=0, downloaded_objects=0, uploaded_objects=0)
                            return receipt
            transport = transport_factory(config, state)
            if operation == "get":
                result = retrieve(config, module, store, transport, state, identifier, kind, sha256,
                                  records, checkpoint, query, receipt)
            elif limit is not None:
                try:
                    status = bounded_exchange(config, module, store, transport, state, limit, receipt,
                                              recovery=recovery, receive_only=operation == "receive")
                    if operation == "receive":
                        with measured(receipt["timings"], "verification_seconds"):
                            store.verify_snapshot()
                except module.ObjectSizeConflict as exc:
                    raise TransferError("Conflicting object sizes") from exc
                except module.CatalogLimitError as exc:
                    raise TransferError("Catalog exceeds its bound") from exc
                finally:
                    receipt["transferred_bytes"] = transport.transferred
                receipt["status"] = status
                return receipt
            else:
                result = exchange(config, module, store, transport, state, selected)
            receipt.update(result, status="ok", transferred_bytes=transport.transferred)
            return receipt
        finally:
            if operation == "receive":
                timings = receipt["timings"]
                timings["writer_wait_seconds"] = store.writer_wait
                receipt["timings"] = {key: round(value, 6) for key, value in timings.items()}
                if isinstance(transport, RcloneTransport):
                    receipt["timings"]["drive_seconds"] = {
                        key: round(value, 6) for key, value in transport.call_seconds.items()}
            if isinstance(transport, RcloneTransport):
                receipt.update(transfer_calls=transport.calls, transferred_bytes=transport.transferred)
                if receipt["status"] == "failed":
                    receipt.update(last_call=transport.last_call, last_exit=transport.last_exit)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("plan")
    receive = commands.add_parser("receive", allow_abbrev=False, help="Import a bounded cache update without publishing")
    receive.add_argument("--limit", required=True, type=int, dest="receive_limit")
    sync = commands.add_parser("sync")
    selection = sync.add_mutually_exclusive_group()
    selection.add_argument("--record-sha256")
    selection.add_argument("--publish-limit", type=int, help="checkpoint up to this many periodic record updates")
    sync.add_argument("--recovery-plan", type=Path, help="private reviewed outgoing allowlist")
    sync.add_argument("--recovery-sha256", help="independently checked allowlist digest")
    get = commands.add_parser("get")
    get.add_argument("--id", required=True)
    get.add_argument("--kind", required=True)
    get.add_argument("--sha256")
    args = parser.parse_args(argv)
    started = time.monotonic()
    try:
        config = _read_config(args.config) if args.command == "receive" else inspect_config(args.config)
        if args.command == "plan":
            result = {"status": "planned", "node": config["node"], "role": config["role"],
                      "root": config["root"], "release": config["release"],
                      "rclone_sha256": config["rclone_sha256"], "network_used": False}
        else:
            result = run(config, args.command, selected=getattr(args, "record_sha256", None),
                         identifier=getattr(args, "id", None), kind=getattr(args, "kind", None),
                         sha256=getattr(args, "sha256", None), publish_limit=getattr(args, "publish_limit", None),
                         receive_limit=getattr(args, "receive_limit", None), _started=started,
                         plan_path=getattr(args, "recovery_plan", None),
                         plan_sha256=getattr(args, "recovery_sha256", None))
        print(json.dumps(result, sort_keys=True))
        return 0
    except Exception as exc:
        event = getattr(exc, "transfer_receipt", None)
        if event is None:
            event = dict(failure_fields(exc), status="failed", phase="preflight",
                         operation=args.command, finished_at=utc_now())
            if args.command == "receive":
                elapsed = round(time.monotonic() - started, 6)
                event["timings"] = dict(preflight_seconds=elapsed, total_seconds=elapsed)
        print(json.dumps(event, sort_keys=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
