"""Recovery evidence, 2026-12-28. Read local library staging and metadata only.

Print private hash links and rights fields. No object bytes, citation text,
credentials or provider URLs are emitted. Run via stdin on each owner host.
"""

import argparse
import hashlib
import json
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path


def read(path, keep=False):
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
            or path.resolve(strict=True) != path or (keep and before.st_size > 1024**2)):
        raise ValueError("unexpected private file")
    digest, raw = hashlib.sha256(), bytearray()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
            if keep:
                raw.extend(block)
    after = path.lstat()
    if not os.path.samestat(before, after) or after.st_mtime_ns != before.st_mtime_ns:
        raise ValueError("file changed during read")
    return digest.hexdigest(), raw


def orphan_evidence(root, hashes):
    matches = {k: {"staged": [], "markers": []} for k in hashes}
    counts = {}
    for group in (".stage", ".sync-stage", ".drive-transfer", ".literature-workflow/.stage"):
        directory = root / group
        if directory.resolve(strict=True) != directory:
            raise ValueError("unexpected stage path")
        files = [p for p in directory.iterdir() if p.name.startswith(("transfer-", "source-", "object-"))]
        counts[group] = len(files)
        for file in files:
            if file.is_dir() and not file.is_symlink():
                continue
            digest, _ = read(file)
            if digest in matches:
                matches[digest]["staged"].append(group)
    for key in hashes:
        path = root / "objects/sha256" / key[:2] / key
        if path.resolve(strict=True) != path or read(path)[0] != key:
            raise ValueError("unverified orphan")
        with path.open("rb") as stream:
            prefix = stream.read(4096).lstrip()
        matches[key]["date"] = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).date().isoformat()
        for marker, kind in [(b"%PDF-", "pdf"), (b"{", "json-like"), (b"[", "json-like"),
                             (b"<", "markup"), (b"PK", "zip-like")]:
            if prefix.startswith(marker):
                matches[key]["markers"].append(kind)
    return dict(matches=matches, examined=counts)


def records(root, one=None):
    summary = {}
    for path in sorted((root / "records").iterdir()):
        if one and path.stem != one:
            continue
        digest, raw = read(path, True)
        if digest + ".json" != path.name:
            raise ValueError("record mismatch")
        doc = json.loads(raw)
        obj = doc["object_sha256"]
        if not re.fullmatch("[a-f0-9]{64}", obj):
            raise ValueError("bad digest")
        payload = root / "objects/sha256" / obj[:2] / obj
        summary[digest] = dict(obj=obj, rights=doc["rights"], license=doc["license"],
                               source=bool(doc["source_url"]), size=doc["size_bytes"],
                               kind=doc["kind"], present=payload.is_file() and not payload.is_symlink())
    if one and len(summary) != 1:
        raise ValueError("missing canary")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--orphan", nargs="+")
    parser.add_argument("--one")
    args = parser.parse_args()
    if args.orphan:
        if not all(re.fullmatch("[a-f0-9]{64}", key) for key in args.orphan):
            raise ValueError("bad orphan digest")
        report = orphan_evidence(args.root, args.orphan)
    else:
        report = records(args.root, args.one)
    print(json.dumps(report, sort_keys=True, separators=(",", ":")))


if __name__ == "__main__":
    main()
