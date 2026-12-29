"""Private library recovery, 2026-12-28. Read a store without locking or mutation.

Output SHA-256 inventory JSON to stdout. Use --one RECORD for a single-record
canary. Optional settings are projected from the deployed JSON and schedule
files by field name. Never open an authentication file or copy source text.
"""

import argparse
import hashlib
import json
import os
import plistlib
import re
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

DIGEST = re.compile(r"[0-9a-f]{64}")


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def regular(path):
    info = path.lstat()
    check(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid(), "unsafe file")
    return info


def directory(path):
    check(path.resolve(strict=True) == path.absolute() and path.is_dir(), "unsafe directory")
    return path


def read(path, small=False):
    before = regular(path)
    check(not small or before.st_size <= 2 ** 20, "metadata size limit")
    hasher, raw = hashlib.sha256(), bytearray()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        check(os.path.samestat(before, os.fstat(stream.fileno())), "file replaced")
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
            if small:
                raw.extend(chunk)
        after = regular(path)
        check(os.path.samestat(before, after) and before.st_size == after.st_size
              and before.st_mtime_ns == after.st_mtime_ns, "file changed")
    return hasher.hexdigest(), after.st_size, after.st_nlink, bytes(raw)


def safe(value):
    if type(value) in (int, bool):
        return value
    check(isinstance(value, str) and len(value) <= 1024
          and re.fullmatch(r"[a-zA-Z0-9_./ ~+-]*", value), "unexpected configuration format")
    return value


def settings(base, agents):
    result = {}
    shared = ("schema_version", "role", "root", "timeout_seconds", "run_timeout_seconds",
              "min_free_bytes", "max_run_bytes", "max_object_bytes")
    for name in ("literature-drive", "literature-sync"):
        path = directory(base / name) / "config.json"
        digest, _, _, raw = read(path, True)
        config = json.loads(raw)
        out = {k: safe(config[k]) for k in shared}
        check(config["role"] == "cache" and config["peers"] == [], "expected a cache deployment")
        out["peers"] = []
        if name == "literature-drive":
            for k in ("node", "hub", "remote", "folder_id", "team_drive", "release",
                      "rclone_binary", "rclone_sha256", "rclone_config"):
                out[k] = safe(config[k])
            release = directory(Path(out["release"]))
            out["source_hashes"] = {k: read(release / k)[0] for k in
                                    ("literature_drive_transfer.py", "literature_store.py")}
        else:
            out["hub"] = {k: safe(config["hub"][k]) for k in
                          ("name", "host", "python", "script", "known_hosts_file", "root")}
        plist_hash, _, _, body = read(directory(agents) / ("org.xmechbay." + name + ".plist"), True)
        schedule = plistlib.loads(body)
        result[name] = dict(config=out, original_sha256=digest, plist_sha256=plist_hash,
                            schedule={k: safe(schedule[k]) for k in
                                      ("Label", "RunAtLoad", "StartInterval", "Nice") if k in schedule})
    bindings = {}
    for path in directory(base / "literature-workflow/bindings").glob("*.json"):
        digest, _, _, raw = read(path, True)
        check(path.stem == digest, "binding name mismatch")
        config = json.loads(raw)
        bindings[digest] = {k: safe(config[k]) for k in
                            ("schema_version", "drive_config", "drive_config_sha256", "drive_release")}
        bindings[digest]["drive_source_sha256"] = {
            key: safe(config["drive_source_sha256"][key])
            for key in ("literature_drive_transfer.py", "literature_store.py")
        }
    result["workflow_bindings"] = bindings
    return result


def objects(root):
    for shard in sorted(directory(root / "objects/sha256").iterdir()):
        check(re.fullmatch("[a-f0-9]{2}", shard.name), "invalid shard")
        for entry in sorted(directory(shard).iterdir()):
            check(DIGEST.fullmatch(entry.name) and entry.name.startswith(shard.name), "invalid object name")
            yield entry


def metadata(path):
    for entry in sorted(directory(path).iterdir()):
        check(entry.name == entry.stem + ".json" and DIGEST.fullmatch(entry.stem), "invalid metadata name")
        yield entry


def inventory(root, one=None, names=False):
    directory(root)
    result = {"objects": {}, "records": {}, "receipts": {}, "started": now(), "sample": one,
              "verified": not names, "linked": [], "errors": []}
    records, receipts = root / "records", root / ".literature-workflow/receipts"
    if one:
        check(DIGEST.fullmatch(one), "invalid canary")
    for path in ([directory(records) / (one + ".json")] if one else metadata(records)):
        if names:
            result["records"][path.stem] = regular(path).st_size
            continue
        digest, size, links, raw = read(path, True)
        doc = json.loads(raw)
        if digest != path.stem or raw != (json.dumps(doc, ensure_ascii=False, sort_keys=True,
                                                     separators=(",", ":"), allow_nan=False) + "\n").encode():
            result["errors"].append(["record", path.stem, digest])
        if links != 1:
            result["linked"].append(["record", path.stem])
        obj = doc["object_sha256"]
        check(DIGEST.fullmatch(obj), "invalid object digest")
        license_text = doc.get("license") or ""
        result["records"][path.stem] = [size, obj, doc["size_bytes"], doc["kind"], doc["rights"],
                                         license_text, doc["acquired_at"][:10]]
    if one:
        check(not names, "canary requires content verification")
        obj = result["records"][one][1]
        paths = [directory(root / "objects/sha256" / obj[:2]) / obj]
    else:
        paths = objects(root)
    for path in paths:
        if names:
            result["objects"][path.name] = regular(path).st_size
            continue
        digest, size, links, _ = read(path)
        if path.name != digest or size <= 0:
            result["errors"].append(["object", path.name, digest])
        if links != 1:
            result["linked"].append(["object", path.name])
        result["objects"][path.name] = size
    if not names:
        for key, row in result["records"].items():
            if row[1] in result["objects"] and result["objects"][row[1]] != row[2]:
                result["errors"].append(["size", key])
        for path in metadata(receipts):
            if one and path.stem != one:
                continue
            digest, size, links, raw = read(path, True)
            receipt = json.loads(raw)
            if links != 1:
                result["linked"].append(["receipt", path.stem])
            if receipt["record_sha256"] != path.stem:
                result["errors"].append(["receipt", path.stem])
            result["receipts"][path.stem] = [digest, size, receipt["object_sha256"], receipt["status"]]
    result["finished"] = now()
    return result


def now():
    return datetime.now(timezone.utc).isoformat()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--one")
    parser.add_argument("--first", action="store_true")
    parser.add_argument("--names", action="store_true")
    parser.add_argument("--settings", action="store_true")
    args = parser.parse_args()
    if args.first:
        for path in metadata(args.root / "records"):
            obj = json.loads(read(path, True)[3])["object_sha256"]
            if (DIGEST.fullmatch(obj) and (args.root / "objects/sha256" / obj[:2] / obj).is_file()
                    and (args.root / ".literature-workflow/receipts" / path.name).is_file()):
                args.one = path.stem
                break
        check(args.one, "no complete canary")
    result = inventory(args.root, args.one, args.names)
    if args.settings:
        result["configuration"] = settings(Path.home() / ".local/share/xmechbay",
                                           Path.home() / "Library/LaunchAgents")
    json.dump(result, sys.stdout, sort_keys=True, separators=(",", ":"))
    if result["errors"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
