"""Library recovery, 2026-12-28. Compare four private inventories and optional Drive survey.

Write private snapshot files for safekeeping and an audit report. No live
library writes. Rights labels describe existing metadata, never authorization.
"""

import argparse
import hashlib
import json
import os
import stat
from collections import Counter
from pathlib import Path


def private_directory(folder):
    info = folder.lstat()
    if (folder.resolve(strict=True) != folder.absolute() or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("expected an owned private directory without links")


def save(folder, name, obj):
    private_directory(folder)
    if Path(name).name != name or name in ("", ".", ".."):
        raise ValueError("invalid output name")
    raw = (json.dumps(obj, sort_keys=True, separators=(",", ":")) + "\n").encode()
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
        except FileExistsError:
            pass  # Verify a repeated run without replacing anything.
        else:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError("unsafe snapshot output")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            if not os.path.samestat(info, os.fstat(fd)) or stream.read(len(raw) + 1) != raw:
                raise ValueError("snapshot changed")
    finally:
        os.close(directory)
    return hashlib.sha256(raw).hexdigest()


def compare(source, archive, hub, peer):
    for item in (source, archive):
        if (not item["verified"] or item["sample"] or item["errors"] or item["linked"]
                or not item["objects"] or not item["records"]):
            raise ValueError("incomplete, linked or invalid snapshot")
    report = {}
    for key in ("objects", "records", "receipts"):
        first, second = source[key], archive[key]
        same = first.keys() & second.keys()
        mismatched = [k for k in same if first[k] != second[k]]
        missing = first.keys() - second.keys()
        # Peers inventory sizes only. Receipts must all match the copy,
        # regardless of whether a peer might also have them.
        unique = set(first)
        if key != "receipts":
            for other in (hub, peer):
                sizes = other.get(key, {})
                unique.difference_update(k for k in first.keys() & sizes.keys()
                                         if sizes[k] == (first[k] if key == "objects" else first[k][0]))
        report[key] = dict(source=len(first), archived=len(second), matched=len(same) - len(mismatched),
                           different=sorted(mismatched), extra=sorted(second.keys() - first.keys()),
                           outside_copy=len(missing), source_only=len(unique),
                           uncovered=sorted(unique - second.keys()))
    return report


def orphan_audit(source):
    refs = {row[1] for row in source["records"].values()}
    orphans = source["objects"].keys() - refs
    matches = {}
    for obj in sorted(orphans):
        matches[obj] = {"size": source["objects"][obj], "receipts": [
            k for k, row in source["receipts"].items() if row[2] == obj]}
    return matches


def assess(source, cloud):
    published = set().union(*cloud["manifests"].values())
    records = source["records"]
    complete = {k for k, row in records.items() if source["objects"].get(row[1]) == row[2]}
    pending = complete - published
    spare = set(cloud["detached_objects"])
    extras = set(cloud["detached_records"])
    audit = {}
    for key in sorted(extras):
        obj, size, rights = cloud["records"][key]
        audit[key] = {"same_metadata": key in records and records[key][1:3] == [obj, size],
                      "object": obj, "rights": rights, "object_present": obj in cloud["objects"],
                      "object_detached": obj in spare, "local_payload": obj in source["objects"]}
    advertised_objects = {cloud["records"][k][0] for k in published}
    detached = {}
    for obj in sorted(spare):
        detached[obj] = dict(local=obj in source["objects"],
                             links=sorted(k for k in extras if cloud["records"][k][0] == obj),
                             candidates=sorted(k for k in pending if records[k][1] == obj))
    return {
        "pending": len(pending), "missing_records": len(pending - cloud["records"].keys()),
        "pending_objects": len({records[k][1] for k in pending}),
        "missing_objects": len({records[k][1] for k in pending} - cloud["objects"].keys()),
        "already_advertised_objects": len({records[k][1] for k in pending} & advertised_objects),
        "rights": Counter(records[k][4] for k in pending),
        "license_present_by_rights": Counter(records[k][4] for k in pending if records[k][5]),
        "kinds": Counter(records[k][3] for k in pending),
        "detached_records": audit, "detached_objects": detached,
        "orphan_in_drive": sorted(set(orphan_audit(source)) & cloud["objects"].keys()),
        "unlinked_on_drive": sorted(spare - {cloud["records"][k][0] for k in extras}),
        "pending_record_hashes": sorted(pending),
    }


def review_summary(root, source, cloud):
    """Join separately captured metadata without generating an approval list."""
    from literature_drive_transfer import recovery_rights

    published = set().union(*cloud["manifests"].values())
    orphans = set(orphan_audit(source))
    summaries = {}
    for label in ("source", "peer", "hub"):
        rows = json.loads((root / (label + "-metadata.json")).read_bytes())
        pending = {k: r for k, r in rows.items() if r["present"] and k not in published}
        if label == "source":
            if set(rows) != set(source["records"]) or set(pending) != set(assess(source, cloud)["pending_record_hashes"]):
                raise ValueError("source snapshot changed")
        screen = {k for k, r in pending.items() if recovery_rights(dict(
            rights=r["rights"], license=r["license"], source_url=r["source"]))}
        summaries[label] = dict(
            pending=len(pending), detached=len(pending.keys() & cloud["records"].keys()),
            missing_source=sum(not r["source"] for r in pending.values()),
            rights=Counter(r["rights"] for r in pending.values()),
            unlabelled_open=sum(r["rights"] == "open-access" and not r["license"] for r in pending.values()),
            screened=len(screen), screened_kinds=Counter(pending[k]["kind"] for k in screen),
            orphan_references=sum(r["obj"] in orphans for r in rows.values()))
    return summaries


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--drive", type=Path)
    parser.add_argument("--review", action="store_true", help="join local metadata (PYTHONPATH=scripts)")
    args = parser.parse_args()
    os.umask(0o077)
    private_directory(args.root)
    data = [json.loads((args.root / (name + ".json")).read_bytes())
            for name in ("source", "backup", "hub", "peer")]
    source, backup = data[:2]
    result = compare(*data)
    print(json.dumps({k: {n: len(v) if isinstance(v, list) else v for n, v in row.items()}
                      for k, row in result.items()}))
    if any(row["different"] or row["uncovered"] or row["extra"] for row in result.values()):
        save(args.root, "discrepancies.json", result)
        raise ValueError("archive needs review")
    folder = args.root / "preserve"
    folder.mkdir(mode=0o700, exist_ok=True)
    config = source.pop("configuration")
    sums = {file: save(folder, file, doc) for file, doc in (
        ("source-inventory.json", source), ("nonsecret-settings.json", config),
        ("verified-copy.json", backup), ("coverage.json", result))}
    save(folder, "checksums.json", sums)
    orphans = orphan_audit(source)
    save(args.root, "unreferenced.json", orphans)
    print("unreferenced", len(orphans), "with receipts", sum(bool(x["receipts"]) for x in orphans.values()))
    if args.drive:
        cloud = json.loads(args.drive.read_bytes())
        report = assess(source, cloud)
        save(args.root, "reconciliation.json", report)
        print(json.dumps({k: v for k, v in report.items() if
                          k not in {"detached_records", "detached_objects", "pending_record_hashes"}}))
        if args.review:
            summary = review_summary(args.root, source, cloud)
            save(args.root, "review.json", summary)
            print(json.dumps(summary))


if __name__ == "__main__":
    main()
