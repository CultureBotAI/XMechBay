"""Library recovery, 2026-12-28. Inspect, never publish, a private Drive snapshot.

Run with PYTHONPATH=scripts. Input is the checked Drive config and an owner-only
scratch directory outside the store. Output contains private digests and counts.
"""

import argparse
import hashlib
import io
import json
import os
import re
from pathlib import Path

import literature_drive_transfer as drive


def listing(transport, directory, suffix):
    buf = io.BytesIO()
    args = ["lsjson", transport.config["remote"] + ":" + directory, "--max-depth", "1",
            "--disable", "ListR", "--hash-type", "SHA-256", "--no-modtime", "--no-mimetype"]
    if transport.run(args, buf, drive.MAX_CATALOG):
        raise ValueError("listing failed")
    found, duplicates, identities = {}, {}, set()
    for row in drive.parsed(buf.getvalue()):
        name = row["Name"]
        if not re.fullmatch("[a-f0-9]{64}" + re.escape(suffix), name):
            raise ValueError("unexpected entry in content directory")
        key = name[:64]
        if (row["Path"] != name or row["IsDir"] is not False or row["ID"] in identities
                or not drive.DRIVE_ID.fullmatch(row["ID"]) or type(row["Size"]) is not int
                or row["Size"] <= 0 or row["Hashes"].get("sha256") != key):
            raise ValueError("unverified listing entry")
        identities.add(row["ID"])
        if key in found:
            if found[key] != row["Size"]:
                raise ValueError("conflicting duplicate")
            duplicates[key] = duplicates.get(key, 1) + 1
        found[key] = row["Size"]
    return found, duplicates


def heads(transport, nodes):
    return {node: drive.read_manifest_head(transport, node) for node in nodes}


def survey(config, state):
    drive.private_directory(state)
    if config["role"] != "hub" or Path(config["root"]) in (state, *state.parents):
        raise ValueError("expected hub and separate private scratch")
    transport = drive.RcloneTransport(config, state)
    module = drive.runtime_store(config)
    nodes = [config["node"], *config["peers"]]
    start = heads(transport, nodes)
    if any(head is None for _, head in start.values()):
        raise ValueError("missing head")
    records, rd = listing(transport, "records", ".json")
    objects, od = listing(transport, "objects/sha256", "")
    published = set().union(*(rows for rows, _ in start.values()))
    extra = records.keys() - published
    if published - records.keys() or len(extra) > 64:
        raise ValueError("missing advertised records or too many unlisted records")
    local = module.Store(config["root"]).records()
    cold = published - local.keys()
    if len(cold) > 128:
        raise ValueError("too many uncached peer records for this inspection")
    evidence = {}
    for key in sorted(records):
        if key in extra or key not in local:
            row = drive.read_records(transport, module, [key])[key]
        else:
            row = local[key]
        if records[key] != len(module.canonical_bytes(row)):
            raise ValueError("record size conflict")
        obj, size = row["object_sha256"], row["size_bytes"]
        if objects.get(obj) != size and (key in published or obj in objects):
            raise ValueError("payload size conflict or missing published payload")
        evidence[key] = [obj, size, row["rights"]]
    used = {evidence[key][0] for key in published}
    spare = objects.keys() - used
    if len(spare) > 64:
        raise ValueError("too many detached objects")
    for key in sorted(spare):
        if objects[key] > config["max_object_bytes"]:
            raise ValueError("payload exceeds inspection budget")
        raw = transport.read(drive.remote_path("object", key), objects[key])
        if len(raw) != objects[key] or hashlib.sha256(raw).hexdigest() != key:
            raise ValueError("detached payload checksum mismatch")
    if start != heads(transport, nodes):
        raise ValueError("manifest changed during read-only inspection")
    return dict(at=drive.utc_now(), manifests={k: v[0] for k, v in start.items()},
                heads={k: drive.parsed(v[1])["manifest_sha256"] for k, v in start.items()},
                records=evidence, objects=objects, detached_records=sorted(extra),
                detached_objects=sorted(spare), record_duplicates=rd, object_duplicates=od,
                calls=transport.calls)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("scratch", type=Path)
    parser.add_argument("--read", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    config = drive.inspect_config(args.config)
    if args.read:
        print(json.dumps(survey(config, args.scratch.resolve()), sort_keys=True))
    else:
        print(json.dumps({"nodes": len(config["peers"]) + 1, "network": False}))


if __name__ == "__main__":
    main()
