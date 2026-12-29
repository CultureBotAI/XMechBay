#!/usr/bin/env python3
"""Private publication-store replication over existing SSH access (2026-11-29).

Inputs: explicit private hub/cache configuration and immutable store records.
Outputs: verified local objects, immutable catalog additions, and a last-run receipt.
No provider requests, deletion propagation, credentials, or shared database files.
The serve subcommand is a narrow transport endpoint, not a general file server.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from itertools import chain

from literature_store import KINDS, RECORD_SCHEMA_VERSIONS, Store, normalize_identifier, record_hash, record_sizes

HEX = re.compile(r"[0-9a-f]{64}\Z")
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")
MAX_CATALOG_BYTES = 32 * 1024 * 1024
MAX_OBJECT_BYTES = 256 * 1024 * 1024


def digest(value):
    if not isinstance(value, str) or not HEX.fullmatch(value):
        raise ValueError("Invalid content digest")
    return value


def absolute(value):
    if not isinstance(value, str) or not value.startswith("/") or any(c in value for c in "\n\r\x00"):
        raise ValueError("Expected an absolute path without control characters")
    if ".." in Path(value).parts:
        raise ValueError("Parent traversal is unsupported")
    return value


def validate_config(data):
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("Unsupported sync configuration")
    out = dict(data)
    out["root"] = absolute(data.get("root"))
    if out.get("role") not in ("hub", "cache"):
        raise ValueError("Role must be hub or cache")
    limits = {"timeout_seconds": (60, 1, 600), "max_object_bytes": (MAX_OBJECT_BYTES, 1, MAX_OBJECT_BYTES),
              "min_free_bytes": (1024**3, 0, 1024**5), "max_run_bytes": (1024**3, 1, 1024**5),
              "run_timeout_seconds": (300, 1, 3600)}
    for name, (default, low, high) in limits.items():
        n = data.get(name, default)
        if type(n) is not int or not low <= n <= high:
            raise ValueError("Invalid limit: " + name)
        out[name] = n
    def peer(value):
        if not isinstance(value, dict):
            raise ValueError("Invalid peer")
        p = dict(value)
        if not NAME.fullmatch(p.get("name", "")) or not HOST.fullmatch(p.get("host", "")):
            raise ValueError("Invalid peer name or SSH hostname")
        for k in ("root", "python", "script"):
            p[k] = absolute(p.get(k))
        if p.get("known_hosts_file") is not None:
            p["known_hosts_file"] = absolute(p["known_hosts_file"])
        return p
    out["peers"] = [peer(p) for p in data.get("peers", [])]
    if len(out["peers"]) > 32 or len({p["name"] for p in out["peers"]}) != len(out["peers"]):
        raise ValueError("Peer names must be unique; maximum 32 peers")
    out["hub"] = peer(data["hub"]) if data.get("hub") is not None else None
    if out["role"] == "cache" and (out["hub"] is None or out["peers"]):
        raise ValueError("A cache requires exactly one hub and no downstream peers")
    if out["role"] == "hub" and out["hub"] is not None:
        raise ValueError("A hub cannot have another hub")
    return out


def load_config(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
        raise ValueError("Invalid private configuration file")
    return validate_config(json.loads(path.read_text(encoding="utf-8")))


def stage_dir(store):
    path = store.root / ".sync-stage"
    if path.is_symlink():
        raise ValueError("Symlink staging directory refused")
    path.mkdir(mode=0o700, exist_ok=True)
    if not path.is_dir():
        raise ValueError("Invalid staging directory")
    return path


@contextlib.contextmanager
def stage(store):
    fd, name = tempfile.mkstemp(prefix="transfer-", dir=str(stage_dir(store)))
    try:
        with os.fdopen(fd, "w+b") as stream:
            yield Path(name), stream
    finally:
        Path(name).unlink(missing_ok=True)


def present(store, sha):
    try:
        store.object_path(digest(sha))
        return True
    except FileNotFoundError:
        return False


def inventory(store):
    records = store.records()
    # Include verified objects whose record acknowledgement was interrupted.
    # Otherwise a retry can repeatedly upload the same unreferenced object.
    objects = []
    for shard in (store.root / "objects" / "sha256").iterdir():
        if shard.is_symlink() or not shard.is_dir() or not re.fullmatch(r"[0-9a-f]{2}", shard.name):
            raise ValueError("Unexpected object shard")
        for path in shard.iterdir():
            sha = digest(path.name)
            if not sha.startswith(shard.name):
                raise ValueError("Object is in the wrong shard")
            store.object_path(sha)
            objects.append(sha)
    objects.sort()
    return {"schema_version": 1, "record_schema_versions": list(RECORD_SCHEMA_VERSIONS),
            "records": records, "objects": objects}


def peer_record_versions(value):
    # An absent advertisement is the original, publication-only protocol.
    versions = value.get("record_schema_versions", [1])
    if (not isinstance(versions, list) or not 1 <= len(versions) <= 8
            or any(type(v) is not int or v < 1 for v in versions)
            or len(set(versions)) != len(versions)):
        raise ValueError("Invalid peer record-schema capabilities")
    return set(versions)


def checked_inventory(value):
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise ValueError("Invalid peer catalog")
    records = value.get("records")
    objects = value.get("objects")
    if not isinstance(records, dict) or not isinstance(objects, list):
        raise ValueError("Invalid peer catalog fields")
    versions = peer_record_versions(value)
    for key, r in records.items():
        digest(key)
        if not isinstance(r, dict):
            raise ValueError("Invalid peer record")
        if type(r.get("schema_version")) is not int or r["schema_version"] not in RECORD_SCHEMA_VERSIONS:
            raise ValueError("Unsupported peer record schema; upgrade the local reader before synchronization")
        if r["schema_version"] not in versions:
            raise ValueError("Peer catalog exceeds its advertised record-schema capabilities")
        digest(r.get("object_sha256"))
        if type(r.get("size_bytes")) is not int or r["size_bytes"] < 1:
            raise ValueError("Invalid peer object length")
        if record_hash(r) != key:
            raise ValueError("Peer catalog record hash mismatch")
    for sha in objects:
        digest(sha)
    return value


class Peer:
    """One bounded SSH session per immutable transfer; no shell-interpolated data."""
    def __init__(self, store, settings, timeout=60, maxbytes=MAX_OBJECT_BYTES,
                 min_free_bytes=1024**3, max_run_bytes=1024**3, run_timeout_seconds=300):
        self.store, self.settings = store, settings
        self.timeout, self.maxbytes = timeout, maxbytes
        self.min_free_bytes, self.remaining_bytes = min_free_bytes, max_run_bytes
        self.deadline = time.monotonic() + run_timeout_seconds

    def command(self, operation, sha=None):
        p = self.settings
        argv = [p["python"], "-B", p["script"], "--root", p["root"], "serve", operation]
        if sha is not None:
            argv += ["--sha256", digest(sha)]
        command = ["/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=10",
                "-o", "ServerAliveCountMax=2"]
        if p.get("known_hosts_file") is not None:
            command += ["-o", "UserKnownHostsFile=" + p["known_hosts_file"]]
        return command + [p["host"], shlex.join(argv)]

    def transfer(self, operation, source=None, sha=None, output_limit=MAX_CATALOG_BYTES):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Peer run deadline reached; retry on next sync")
        with stage(self.store) as (output, stream):
            proc = subprocess.Popen(self.command(operation, sha), stdin=source if source else subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + min(self.timeout, remaining)
            total = 0
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    while True:
                        left = deadline - time.monotonic()
                        if left <= 0:
                            raise TimeoutError("Peer operation timed out")
                        if not selector.select(min(left, 1.0)):
                            continue
                        data = os.read(proc.stdout.fileno(), min(65536, output_limit - total + 1))
                        if not data:
                            break
                        total += len(data)
                        if total > output_limit:
                            raise ValueError("Peer response exceeds configured limit")
                        stream.write(data)
                proc.wait(timeout=max(0.001, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise TimeoutError("Peer operation timed out") from None
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                proc.stdout.close()
            if proc.returncode:
                # Never relay arbitrary remote stderr, which could contain private text.
                raise RuntimeError("SSH peer operation failed (exit %d)" % proc.returncode)
            stream.flush()
            if stream.tell() > output_limit:
                raise ValueError("Peer response exceeds configured limit")
            stream.seek(0)
            if operation == "object-read":
                return self.store.install_object(output, digest(sha))
            return json.load(stream)

    def inventory(self):
        return checked_inventory(self.transfer("inventory"))

    def account(self, size):
        if size > self.maxbytes or size > self.remaining_bytes:
            raise ValueError("Transfer byte budget exceeded; retry with a reviewed limit")
        if shutil.disk_usage(self.store.root).free < self.min_free_bytes + 2 * size:
            raise ValueError("Insufficient free space for verified transfer")
        self.remaining_bytes -= size

    def read_object(self, sha, size):
        self.account(size)
        path = self.transfer("object-read", sha=sha, output_limit=min(size, self.maxbytes))
        if path.stat().st_size != size:
            raise ValueError("Object length differs from catalog")
        return path

    def write_object(self, path, sha):
        self.account(path.stat().st_size)
        with path.open("rb") as source:
            reply = self.transfer("object-write", source=source, sha=sha)
        if reply != {"sha256": sha, "size_bytes": path.stat().st_size}:
            raise ValueError("Peer did not acknowledge the exact persisted object")

    def write_records(self, records, require_objects=False):
        body = json.dumps({"records": records}, sort_keys=True).encode()
        if len(body) > MAX_CATALOG_BYTES:
            raise ValueError("Catalog batch too large; split collection before transfer")
        with stage(self.store) as (_, stream):
            stream.write(body)
            stream.flush()
            stream.seek(0)
            result = self.transfer("records-write-complete" if require_objects else "records-write", source=stream)
        if result.get("count") != len(records):
            raise ValueError("Peer did not acknowledge catalog persistence")


def ensure_local(store, peer, record, available, maxbytes):
    sha, size = record["object_sha256"], record["size_bytes"]
    if not present(store, sha):
        if sha not in available:
            return False
        if size > maxbytes:
            raise ValueError("Object exceeds configured size limit")
        path = peer.read_object(sha, size)
        if path.stat().st_size != size or not present(store, sha):
            raise ValueError("Downloaded object failed persistence verification")
    if store.object_path(sha).stat().st_size != size:
        raise ValueError("Stored object length differs from record")
    return True


def sync_pair(store, peer, role, maxbytes=MAX_OBJECT_BYTES):
    remote = checked_inventory(peer.inventory())
    local_records = store.records()
    required_versions = {record["schema_version"] for record in local_records.values()}
    if not required_versions <= peer_record_versions(remote):
        raise ValueError("Peer lacks required record-schema support; upgrade it before synchronization")
    # Check lengths across both snapshots even when no installation is needed.
    record_sizes(chain(local_records.values(), remote["records"].values()))
    remote_have = set(remote["objects"])
    received = sent = 0
    if role == "hub":
        # Keep the compatibility-checked snapshot. Concurrent acquisitions are
        # sent on the next run, after checking their schemas against this peer.
        local = dict(local_records)
        # A central record becomes visible only with its complete verified payload.
        for key, record in remote["records"].items():
            if ensure_local(store, peer, record, remote_have, maxbytes):
                # Both snapshots checked the record digest. Always verify or
                # recover the payload above, even for a known record (#240).
                if key not in local_records:
                    store.install_records([record])
                    local[key] = record
                received += 1
        for record in local.values():
            sha = record["object_sha256"]
            if record["kind"] == "abstract" and sha not in remote_have and present(store, sha):
                peer.write_object(store.object_path(sha), sha)
                remote_have.add(sha)
        missing = [r for key, r in local.items() if key not in remote["records"]]
        if missing:
            peer.write_records(missing)
            sent += len(missing)
    elif role == "cache":
        for key, record in local_records.items():
            sha = record["object_sha256"]
            if not present(store, sha):
                continue  # Catalog-only entries are not worker acquisitions.
            if sha not in remote_have:
                peer.write_object(store.object_path(sha), sha)
                remote_have.add(sha)
            if key not in remote["records"]:
                # Checkpoint one complete acquisition before the next payload
                # consumes the remaining byte or time budget (issue #38).
                peer.write_records([record], require_objects=True)
                remote["records"][key] = record
                sent += 1
        remote = checked_inventory(peer.inventory())
        remote_have = set(remote["objects"])
        store.install_records(list(remote["records"].values()))
        received = len(remote["records"])
        for record in remote["records"].values():
            if record["kind"] == "abstract":
                ensure_local(store, peer, record, remote_have, maxbytes)
    else:
        raise ValueError("Invalid role")
    return {"catalog_received": received, "catalog_sent": sent,
            "catalog_total": len(store.records()), "status": "ok"}


def make_peer(store, config, settings):
    return Peer(store, settings, config["timeout_seconds"], config["max_object_bytes"],
                config["min_free_bytes"], config["max_run_bytes"], config["run_timeout_seconds"])


def write_status(store, result):
    dest = store.root / ".sync-status.json"
    if dest.is_symlink():
        raise ValueError("Symlink status file refused")
    with stage(store) as (path, stream):
        stream.write((json.dumps(result, indent=2, sort_keys=True) + "\n").encode())
        stream.flush()
        os.fsync(stream.fileno())
        os.replace(path, dest)


@contextlib.contextmanager
def sync_lock(store):
    path = store.root / ".sync.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def sync(config):
    config = validate_config(config)
    store = Store(Path(config["root"]))
    store.init()
    result = {"schema_version": 1, "started_at": datetime.now(timezone.utc).isoformat(), "peers": {}}
    with sync_lock(store):
        previous = {}
        old = store.root / ".sync-status.json"
        if old.is_symlink():
            raise ValueError("Symlink status file refused")
        if old.exists():
            if old.stat().st_size > 1024 * 1024:
                raise ValueError("Previous sync status exceeds size bound")
            previous = json.loads(old.read_text()).get("peers", {})
        peers = config["peers"] if config["role"] == "hub" else [config["hub"]]
        for p in peers:
            try:
                result["peers"][p["name"]] = sync_pair(store, make_peer(store, config, p), config["role"], config["max_object_bytes"])
                result["peers"][p["name"]]["last_success_at"] = datetime.now(timezone.utc).isoformat()
            except (OSError, ValueError, RuntimeError, TimeoutError) as error:
                result["peers"][p["name"]] = {"status": "pending", "reason": str(error)}
                if previous.get(p["name"], {}).get("last_success_at"):
                    result["peers"][p["name"]]["last_success_at"] = previous[p["name"]]["last_success_at"]
        result["status"] = "ok" if all(p["status"] == "ok" for p in result["peers"].values()) else "pending"
        result["completed_at"] = datetime.now(timezone.utc).isoformat()
        write_status(store, result)
    return result


def get(config, identifier, kind, sha256=None):
    config = validate_config(config)
    store = Store(Path(config["root"]))
    store.init()
    identifier = normalize_identifier(identifier)
    rows = [r for r in store.records().values() if identifier in r["identifiers"] and r["kind"] == kind
            and (sha256 is None or r["object_sha256"] == digest(sha256))]
    hashes = {r["object_sha256"] for r in rows}
    if not hashes:
        raise FileNotFoundError("Publication is not in the local catalog; sync first")
    if len(hashes) != 1:
        raise ValueError("Multiple content versions; select an explicit SHA-256")
    record = rows[0]
    if not present(store, record["object_sha256"]):
        if config["role"] != "cache":
            raise FileNotFoundError("Central object missing; repair from original source")
        peer = make_peer(store, config, config["hub"])
        peer.read_object(record["object_sha256"], record["size_bytes"])
    return store.resolve(identifier, kind, sha256)


def copy_bounded(source, dest, limit, disk_root=None):
    total = 0
    while True:
        block = source.read(min(1024 * 1024, limit - total + 1))
        if not block:
            break
        total += len(block)
        if total > limit:
            raise ValueError("Incoming object exceeds limit")
        if disk_root is not None and shutil.disk_usage(disk_root).free < 1024**3 + 2 * total:
            raise ValueError("Receiver free-space reserve would be exceeded")
        dest.write(block)
    dest.flush()
    os.fsync(dest.fileno())
    return total


def serve(root, operation, sha=None):
    store = Store(Path(absolute(str(root))))
    store.init()
    if operation == "inventory":
        result = inventory(store)
        payload = json.dumps(result, sort_keys=True).encode()
        if len(payload) > MAX_CATALOG_BYTES:
            raise ValueError("Catalog exceeds current protocol limit")
        sys.stdout.buffer.write(payload)
        return
    if operation == "object-read":
        path = store.object_path(digest(sha))
        if path.stat().st_size > MAX_OBJECT_BYTES:
            raise ValueError("Object exceeds protocol limit")
        with path.open("rb") as stream:
            shutil.copyfileobj(stream, sys.stdout.buffer)
        return
    if operation == "object-write":
        digest(sha)
        with stage(store) as (path, stream):
            copy_bounded(sys.stdin.buffer, stream, MAX_OBJECT_BYTES, store.root)
            persisted = store.install_object(path, sha)
            result = {"sha256": sha, "size_bytes": persisted.stat().st_size}
    elif operation in ("records-write", "records-write-complete"):
        body = sys.stdin.buffer.read(MAX_CATALOG_BYTES + 1)
        if len(body) > MAX_CATALOG_BYTES:
            raise ValueError("Catalog batch exceeds protocol limit")
        records = json.loads(body)["records"]
        if not isinstance(records, list):
            raise ValueError("Expected a record list")
        if operation == "records-write-complete":
            for record in records:
                record_hash(record)
                path = store.object_path(record["object_sha256"])
                if path.stat().st_size != record["size_bytes"]:
                    raise ValueError("Central acquisition requires its complete verified object")
        store.install_records(records)
        result = {"count": len(records)}
    else:
        raise ValueError("Unknown transport operation")
    print(json.dumps(result, sort_keys=True))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--root", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("sync")
    fetch = sub.add_parser("get")
    fetch.add_argument("--id", required=True)
    fetch.add_argument("--kind", required=True, choices=KINDS)
    fetch.add_argument("--sha256")
    wire = sub.add_parser("serve")
    wire.add_argument("operation", choices=("inventory", "object-read", "object-write", "records-write", "records-write-complete"))
    wire.add_argument("--sha256")
    args = parser.parse_args(argv)
    try:
        if args.command == "serve":
            if args.root is None or args.config is not None:
                raise ValueError("Transport requires only an explicit store root")
            serve(args.root, args.operation, args.sha256)
            return 0
        if args.config is None or args.root is not None:
            raise ValueError("Sync/get require only an explicit private configuration")
        config = load_config(args.config)
        if args.command == "sync":
            result = sync(config)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0 if result["status"] == "ok" else 1
        print(get(config, args.id, args.kind, args.sha256))
        return 0
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        print("Literature sync failed: " + str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
