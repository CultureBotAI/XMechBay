#!/usr/bin/env python3
"""Private, append-only publication catalog and content store (2026-11-29).

Inputs: explicitly selected local files and citation/provenance metadata.
Outputs: immutable SHA-256 objects and canonical JSON acquisition records.
No provider calls, credential loading, publication, deletion, or SQLite syncing.
Designed for local filesystems; synchronize immutable entries, not open state.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from typing import Any, Dict, Iterable, Iterator, List, Optional, Union
from urllib.parse import urlsplit


PathLike = Union[str, Path]
MAX_RECORD_BYTES = 65536
KINDS = ("abstract", "fulltext", "pdf", "supplement")
RIGHTS = ("unknown", "open-access", "licensed")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_FIELDS = {
    "schema_version", "identifiers", "kind", "media_type", "object_sha256",
    "size_bytes", "source_url", "rights", "title", "license", "acquired_at",
}


class StoreError(RuntimeError):
    """Malformed, ambiguous, unsafe, missing, or corrupt store data."""


def normalize_identifier(identifier: str) -> str:
    """Normalize DOI/PMID/PMCID spellings; never infer cross-identifier aliases."""
    if not isinstance(identifier, str):
        raise StoreError("identifier must be text")
    value = identifier.strip()
    value = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", value, flags=re.I)
    value = re.sub(r"^doi:\s*", "", value, flags=re.I)
    if re.fullmatch(r"10\.[0-9]{4,9}/[^\s\x00-\x1f\x7f]+", value):
        return "doi:" + value.lower()
    match = re.fullmatch(r"pmid:\s*([0-9]+)", value, flags=re.I)
    if match and int(match[1]) > 0:
        return "pmid:" + str(int(match[1]))
    match = re.fullmatch(r"(?:pmcid:)?\s*PMC([0-9]+)", value, flags=re.I)
    if match and int(match[1]) > 0:
        return "pmcid:PMC" + str(int(match[1]))
    raise StoreError("expected a DOI, pmid:<number>, or pmcid:PMC<number>")


def canonical_bytes(record: Dict[str, Any]) -> bytes:
    return (json.dumps(record, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def record_hash(record: Dict[str, Any]) -> str:
    validate_record(record)
    return hashlib.sha256(canonical_bytes(record)).hexdigest()


def _digest(value: str) -> str:
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise StoreError("expected a lowercase SHA-256 digest")
    return value


def _text(value: Any, name: str, limit: int, empty: bool = True) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise StoreError("invalid " + name)
    if (not empty and not value.strip()) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise StoreError("invalid " + name)
    return value


def validate_record(record: Dict[str, Any]) -> None:
    """Validate one canonical acquisition; presence of its object is optional."""
    if not isinstance(record, dict) or set(record) != _FIELDS:
        raise StoreError("unexpected acquisition record fields")
    if type(record["schema_version"]) is not int or record["schema_version"] != 1:
        raise StoreError("unsupported record schema")
    identifiers = record["identifiers"]
    if not isinstance(identifiers, list) or not 1 <= len(identifiers) <= 16:
        raise StoreError("expected 1 to 16 explicit identifiers")
    if any(not isinstance(v, str) or len(v) > 2048 for v in identifiers):
        raise StoreError("invalid identifier")
    if identifiers != sorted(set(normalize_identifier(v) for v in identifiers)):
        raise StoreError("identifiers must be normalized, sorted, and unique")
    if record["kind"] not in KINDS or record["rights"] not in RIGHTS:
        raise StoreError("invalid kind or rights classification")
    media = _text(record["media_type"], "media_type", 200, empty=False)
    if not re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", media):
        raise StoreError("media_type must be a MIME type without parameters")
    _digest(record["object_sha256"])
    if type(record["size_bytes"]) is not int or record["size_bytes"] <= 0:
        raise StoreError("empty or invalid object size")
    source_url = _text(record["source_url"], "source_url", 8192)
    if source_url:
        try:
            parsed = urlsplit(source_url)
            if (parsed.scheme not in ("http", "https") or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None
                    or parsed.query or parsed.fragment or any(c.isspace() for c in source_url)):
                raise StoreError("source_url must be a public URL without credentials, query, or fragment")
        except ValueError as exc:
            raise StoreError("invalid source_url") from exc
    _text(record["title"], "title", 16384)
    _text(record["license"], "license", 4096)
    timestamp = _text(record["acquired_at"], "acquired_at", 40, empty=False)
    try:
        if not timestamp.endswith("Z"):
            raise ValueError("not UTC")
        datetime.fromisoformat(timestamp[:-1] + "+00:00")
    except ValueError as exc:
        raise StoreError("acquired_at must be an ISO 8601 UTC timestamp ending Z") from exc
    if len(canonical_bytes(record)) > MAX_RECORD_BYTES:
        raise StoreError("record exceeds size bound")


def _absolute(path: PathLike) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def _directories(path: Path, create: bool = False, missing_error: bool = False) -> None:
    """Reject symlink parents without resolving them into different locations."""
    for part in reversed((path,) + tuple(path.parents)):
        try:
            info = part.lstat()
        except FileNotFoundError:
            if not create:
                if missing_error:
                    raise FileNotFoundError(str(part)) from None
                raise StoreError("store directory is absent") from None
            try:
                part.mkdir(mode=0o700)
            except FileExistsError:
                pass
            info = part.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise StoreError("directory or parent is not a real directory")


@contextmanager
def _reader(path: Path) -> Iterator[Any]:
    _directories(path.parent)
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise StoreError("cannot open regular file: " + str(path)) from exc
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise StoreError("file must be regular, without links")
        yield stream
        after = os.fstat(stream.fileno())
        current = path.lstat()
        fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        if (any(getattr(before, f) != getattr(after, f) for f in fields)
                or (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino)):
            raise StoreError("file changed while being read")


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with _reader(path) as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sync_directory(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Store:
    """One private local mirror; no methods remove or overwrite content entries."""

    def __init__(self, root: PathLike):
        self.root = _absolute(root)

    def init(self) -> None:
        _directories(self.root, create=True)
        if self.root.stat().st_mode & 0o077:
            raise StoreError("store root must be private (mode 0700); refusing to change existing permissions")
        for directory in (self.root / "objects" / "sha256", self.root / "records", self.root / ".stage"):
            _directories(directory, create=True)

    @contextmanager
    def _writer(self) -> Iterator[None]:
        self.init()
        lock = self.root / ".write.lock"
        fd = os.open(str(lock), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise StoreError("unsafe store lock")
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _object_location(self, sha256: str) -> Path:
        sha256 = _digest(sha256)
        return self.root / "objects" / "sha256" / sha256[:2] / sha256

    def object_path(self, sha256: str) -> Path:
        """Return the local object only after rehashing all of its bytes."""
        path = self._object_location(sha256)
        _directories(path.parent, missing_error=True)
        if not os.path.lexists(str(path)):
            raise FileNotFoundError(str(path))
        if _hash_file(path) != sha256:
            raise StoreError("object SHA-256 mismatch")
        return path

    def _install_staged(self, staged: Path, destination: Path, expected: str) -> None:
        with self._writer():
            self._install_staged_locked(staged, destination, expected)

    def _install_staged_locked(self, staged: Path, destination: Path, expected: str) -> None:
        """Install while the caller holds the store's exclusive writer lock."""
        _directories(destination.parent, create=True)
        if os.path.lexists(str(destination)):
            if _hash_file(destination) != expected:
                raise StoreError("existing immutable entry is corrupt; no overwrite performed")
            return
        # The lock serializes cooperating local writers. Rename exposes only
        # a fully written/fsynced file; no shared inode or partial final name.
        os.replace(str(staged), str(destination))
        _sync_directory(destination.parent)

    def _copy_object(self, source: PathLike, expected: Optional[str] = None) -> Any:
        if expected is not None:
            _digest(expected)
        self.init()
        fd, name = tempfile.mkstemp(prefix="object-", dir=str(self.root / ".stage"))
        staged = Path(name)
        digest = hashlib.sha256()
        size = 0
        try:
            with os.fdopen(fd, "wb") as output, _reader(_absolute(source)) as incoming:
                for chunk in iter(lambda: incoming.read(1024 * 1024), b""):
                    digest.update(chunk)
                    size += len(chunk)
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            sha256 = digest.hexdigest()
            if not size or (expected is not None and sha256 != expected):
                raise StoreError("empty payload or object SHA-256 mismatch")
            destination = self._object_location(sha256)
            self._install_staged(staged, destination, sha256)
            if self.object_path(sha256).stat().st_size != size:
                raise StoreError("installed object size mismatch")
            return destination, sha256, size
        finally:
            if staged.exists():
                staged.unlink()

    def install_object(self, source: PathLike, expected_sha256: str) -> Path:
        """Import one already acquired object using an externally supplied hash."""
        return self._copy_object(source, expected_sha256)[0]

    def import_file(self, source: PathLike, identifier: str, kind: str,
                    media_type: str, source_url: str, rights: str,
                    title: str = "", license: str = "",
                    identifiers: Optional[List[str]] = None,
                    acquired_at: Optional[str] = None) -> Dict[str, Any]:
        """Import explicit bytes and provenance; source paths are never recorded.

        Alias identifiers must have been verified by the caller. Rights/license
        are assertions supplied by the caller, not a grant to redistribute.
        """
        ids = sorted(set(normalize_identifier(v) for v in [identifier] + (identifiers or [])))
        record = {
            "schema_version": 1, "identifiers": ids, "kind": kind,
            "media_type": media_type, "object_sha256": "0" * 64, "size_bytes": 1,
            "source_url": source_url, "rights": rights, "title": title, "license": license,
            "acquired_at": acquired_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        validate_record(record)
        _, record["object_sha256"], record["size_bytes"] = self._copy_object(source)
        self.install_records([record])
        return record

    def install_records(self, records: Iterable[Dict[str, Any]]) -> List[str]:
        """Add validated immutable records, including catalog-only entries.

        Validate the entire supplied batch before writing; crashes may leave a
        valid prefix, and replay completes it without replacing existing data.
        Issue #40: one digest cannot acquire contradictory lengths, even when
        its payload is absent or two metadata writers run concurrently.
        """
        encoded = []
        incoming_sizes = {}
        for record in records:
            validate_record(record)
            payload = canonical_bytes(record)
            encoded.append((hashlib.sha256(payload).hexdigest(), payload))
            # Derive the checks from the frozen bytes that will be persisted.
            frozen = json.loads(payload)
            sha, size = frozen["object_sha256"], frozen["size_bytes"]
            if sha in incoming_sizes and incoming_sizes[sha] != size:
                raise StoreError("conflicting sizes for one object in incoming records")
            incoming_sizes[sha] = size
        hashes = []
        # Keep validation against existing state and every record installation
        # in one critical section. Object installers use this same lock.
        with self._writer():
            known_sizes = dict(incoming_sizes)
            for record in self.records().values():
                sha, size = record["object_sha256"], record["size_bytes"]
                if sha in known_sizes and known_sizes[sha] != size:
                    raise StoreError("conflicting sizes for one object in existing metadata")
                known_sizes[sha] = size
            for sha, size in incoming_sizes.items():
                try:
                    local = self.object_path(sha)
                except FileNotFoundError:
                    continue  # An on-demand catalog need not contain payloads.
                if local.stat().st_size != size:
                    raise StoreError("catalog/object size mismatch")
            for digest, payload in encoded:
                fd, name = tempfile.mkstemp(prefix="record-", dir=str(self.root / ".stage"))
                staged = Path(name)
                try:
                    with os.fdopen(fd, "wb") as output:
                        output.write(payload)
                        output.flush()
                        os.fsync(output.fileno())
                    destination = self.root / "records" / (digest + ".json")
                    self._install_staged_locked(staged, destination, digest)
                    if _hash_file(destination) != digest:
                        raise StoreError("installed record SHA-256 mismatch")
                    hashes.append(digest)
                finally:
                    if staged.exists():
                        staged.unlink()
        return hashes

    def records(self) -> Dict[str, Dict[str, Any]]:
        """Read a validated catalog snapshot; absent payloads remain valid."""
        directory = self.root / "records"
        _directories(directory)
        result = {}
        for path in sorted(directory.iterdir()):
            if not re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
                raise StoreError("unexpected entry in records directory")
            with _reader(path) as stream:
                raw = stream.read(MAX_RECORD_BYTES + 1)
            if len(raw) > MAX_RECORD_BYTES:
                raise StoreError("record exceeds size bound")
            digest = path.stem
            if hashlib.sha256(raw).hexdigest() != digest:
                raise StoreError("record SHA-256 mismatch")
            try:
                record = json.loads(raw)
                validate_record(record)
            except (ValueError, UnicodeError, TypeError) as exc:
                raise StoreError("malformed acquisition record") from exc
            if raw != canonical_bytes(record):
                raise StoreError("record is not canonical JSON")
            result[digest] = record
        return result

    def resolve(self, identifier: str, kind: str, sha256: Optional[str] = None) -> Path:
        identifier = normalize_identifier(identifier)
        if kind not in KINDS:
            raise StoreError("invalid kind")
        if sha256 is not None:
            _digest(sha256)
        matches = [r for r in self.records().values()
                   if identifier in r["identifiers"] and r["kind"] == kind
                   and (sha256 is None or r["object_sha256"] == sha256)]
        digests = {r["object_sha256"] for r in matches}
        if not digests:
            raise StoreError("no matching catalog entry")
        if len(digests) > 1:
            raise StoreError("multiple content versions; choose an explicit SHA-256")
        path = self.object_path(next(iter(digests)))
        if any(r["size_bytes"] != path.stat().st_size for r in matches):
            raise StoreError("catalog/object size mismatch")
        return path

    def verify(self) -> Dict[str, Any]:
        """Verify metadata and every present referenced object; report misses."""
        records = self.records()
        expected = {}
        for record in records.values():
            digest, size = record["object_sha256"], record["size_bytes"]
            if digest in expected and expected[digest] != size:
                raise StoreError("conflicting sizes for one object")
            expected[digest] = size
        missing, present = [], []
        for digest, size in sorted(expected.items()):
            path = self._object_location(digest)
            if not os.path.lexists(str(path)):
                missing.append(digest)
                continue
            path = self.object_path(digest)
            if path.stat().st_size != size:
                raise StoreError("catalog/object size mismatch")
            present.append(digest)
        return {"records": len(records), "present_objects": present, "missing_objects": missing}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    add = commands.add_parser("add", help="import an explicitly selected local payload")
    add.add_argument("source", type=Path)
    add.add_argument("--id", dest="identifier", required=True)
    add.add_argument("--alias", action="append", default=[])
    add.add_argument("--kind", choices=KINDS, required=True)
    add.add_argument("--media-type", required=True)
    add.add_argument("--source-url", default="", help="public URL, without query or credentials")
    add.add_argument("--rights", choices=RIGHTS, required=True)
    add.add_argument("--title", default="")
    add.add_argument("--license", default="")
    add.add_argument("--acquired-at")
    listing = commands.add_parser("list", help="print the validated metadata catalog")
    listing.add_argument("--id", dest="identifier")
    listing.add_argument("--kind", choices=KINDS)
    get = commands.add_parser("get", help="resolve a verified local path; never downloads")
    get.add_argument("--id", dest="identifier", required=True)
    get.add_argument("--kind", choices=KINDS, required=True)
    get.add_argument("--sha256")
    commands.add_parser("verify")
    args = parser.parse_args(argv)
    try:
        store = Store(args.root)
        if args.command == "init":
            store.init()
            output = {"initialized": True}
        elif args.command == "add":
            output = store.import_file(args.source, args.identifier, args.kind, args.media_type,
                                       args.source_url, args.rights, args.title, args.license,
                                       args.alias, args.acquired_at)
        elif args.command == "list":
            output = store.records()
            identifier = normalize_identifier(args.identifier) if args.identifier else None
            output = {h: r for h, r in output.items()
                      if (identifier is None or identifier in r["identifiers"])
                      and (args.kind is None or args.kind == r["kind"])}
        elif args.command == "get":
            print(store.resolve(args.identifier, args.kind, args.sha256))
            return 0
        else:
            output = store.verify()
        print(json.dumps(output, sort_keys=True, ensure_ascii=False))
        return 0
    except (StoreError, OSError) as exc:
        print("literature-store: " + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
