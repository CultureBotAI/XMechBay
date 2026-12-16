#!/usr/bin/env python3
"""One synthetic publication through the real SSH sync path, 2026-11-29.

Inputs: reviewed source/release directory, a NEW private output directory, local SSH
hostname, local SSH server PUBLIC key and interpreter. Shared-store feature PR.
Outputs: private hub/cache stores, pinned host-key file, config and receipt.
Never reads private keys, contacts publishers, changes global SSH trust, deletes
content, or touches production stores. The peer must be this same machine.
--artifact additionally checks one v2 source family and a worker revision.
This program does not install a schedule; its launcher environment is external.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def write(path, data):
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def pdf_bytes():
    text = b"BT /F1 18 Tf 40 100 Td (Synthetic synchronization canary) Tj ET\n"
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 500 200] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
               b"<< /Length " + str(len(text)).encode() + b" >>\nstream\n" + text + b"endstream"]
    result = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for n, body in enumerate(objects, 1):
        offsets.append(len(result))
        result.extend(str(n).encode() + b" 0 obj\n" + body + b"\nendobj\n")
    start = len(result)
    result.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        result.extend(("%010d 00000 n \n" % offset).encode())
    result.extend(b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n" + str(start).encode() + b"\n%%EOF\n")
    return bytes(result)


def snapshot_release(source, output):
    names = ("literature_store.py", "literature_sync.py")
    bundle = {}
    for name in names:
        file = source / name
        if file.is_symlink() or not file.is_file():
            raise ValueError("Release source missing or symlinked")
        bundle[name] = file.read_bytes()
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in bundle.items()}
    release_hash = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    releases = output / "releases"
    releases.mkdir(mode=0o700)
    release = releases / release_hash
    release.mkdir(mode=0o700)
    for name, data in bundle.items():
        write(release / name, data)
        (release / name).chmod(0o444)
    release.chmod(0o500)
    verify_snapshot(release, bundle)
    return release, bundle, hashes, release_hash


def verify_snapshot(release, bundle):
    for name, expected in bundle.items():
        file = release / name
        if file.is_symlink() or file.read_bytes() != expected or file.stat().st_mode & 0o222:
            raise RuntimeError("Canary release changed from its initial pin")


def exercise_artifact(run, store_script, sync_script, hub, cache, config_path, output):
    """PR #44 v2 canary: metadata-only, demand fetch, then one worker revision.

    Inputs are existing isolated canary stores and their pinned command runner.
    Outputs are exact synthetic files, verified acquisition records and summary.
    All transfers use the same config/interpreter/SSH path as the publication.
    """
    identifier = "source:example:literature-sync-canary-json"
    first_raw = b'{"synthetic":true,"revision":1}\n'
    second_raw = b'{"synthetic":true,"revision":2}\n'
    provenance = {"provider": "Synthetic canary", "dataset": "Source artifact verification",
                  "dataset_version": "", "retrieved_at": None, "source_modified_at": None,
                  "request": {"method": "LOCAL", "parameters": {}, "body_sha256": None,
                              "summary": "Independently authored synthetic JSON fixture"}}
    provenance_path = output / "synthetic-artifact-provenance.json"
    write(provenance_path, (json.dumps(provenance, sort_keys=True) + "\n").encode())

    def verify_record(root, row, raw):
        sha = hashlib.sha256(raw).hexdigest()
        if (row.get("schema_version") != 2 or row.get("identifiers") != [identifier]
                or row.get("kind") != "artifact" or row.get("media_type") != "application/json"
                or row.get("object_sha256") != sha or row.get("size_bytes") != len(raw)
                or row.get("rights") != "open-access" or row.get("provenance") != provenance):
            raise RuntimeError("Synthetic artifact import returned unexpected metadata")
        record_bytes = (json.dumps(row, sort_keys=True, separators=(",", ":"),
                                   ensure_ascii=False, allow_nan=False) + "\n").encode()
        record_path = root / "records" / (hashlib.sha256(record_bytes).hexdigest() + ".json")
        object_path = root / "objects" / "sha256" / sha[:2] / sha
        if record_path.read_bytes() != record_bytes or object_path.read_bytes() != raw:
            raise RuntimeError("Synthetic artifact record or object did not persist exactly")
        return sha, record_path, record_bytes, object_path

    def add(root, filename, raw):
        path = output / filename
        write(path, raw)
        row = json.loads(run(store_script, "--root", root, "add-artifact", path,
                             "--id", identifier, "--media-type", "application/json",
                             "--rights", "open-access", "--license", "Synthetic test fixture",
                             "--provenance-file", provenance_path))
        return row, verify_record(root, row, raw)

    first, (sha, record_path, record_bytes, _) = add(hub, "synthetic-artifact.json", first_raw)
    result = json.loads(run(sync_script, "--config", config_path, "sync"))
    cache_path = cache / "objects" / "sha256" / sha[:2] / sha
    if (result["status"] != "ok" or os.path.lexists(str(cache_path))
            or (cache / "records" / record_path.name).read_bytes() != record_bytes):
        raise RuntimeError("Artifact catalog-only sync did not preserve on-demand semantics")
    fetched = Path(run(sync_script, "--config", config_path, "get", "--id", identifier,
                       "--kind", "artifact", "--sha256", sha).strip())
    if fetched != cache_path or fetched.read_bytes() != first_raw:
        raise RuntimeError("On-demand artifact transfer did not persist exact bytes")
    second, (uploaded_sha, _, _, _) = add(cache, "synthetic-artifact-revision.json", second_raw)
    result = json.loads(run(sync_script, "--config", config_path, "sync"))
    if result["status"] != "ok":
        raise RuntimeError("Worker artifact synchronization failed")
    verify_record(hub, second, second_raw)
    verify_record(hub, first, first_raw)
    verify_record(cache, first, first_raw)
    verify_record(cache, second, second_raw)
    return {"artifact_units": 1, "artifact_versions": 2, "source_identifier": identifier,
            "initial_sha256": sha, "uploaded_sha256": uploaded_sha,
            "catalog_before_artifact": True, "on_demand_artifact": True,
            "worker_artifact_upload": True}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--release", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--python", default="/usr/bin/python3")
    p.add_argument("--host", default="localhost", choices=("localhost", "127.0.0.1"))
    p.add_argument("--host-public-key", type=Path, default=Path("/etc/ssh/ssh_host_ed25519_key.pub"))
    p.add_argument("--artifact", action="store_true", help="also exercise a v2 source artifact and worker revision")
    args = p.parse_args(argv)
    if args.output.exists() or args.output.is_symlink():
        p.error("Output must be a new private directory")
    output = args.output.absolute()
    output.mkdir(mode=0o700, parents=True)
    source = args.release.resolve(strict=True)
    # Capture before execution and use exactly these immutable bytes (#39).
    release, bundle, source_hashes, release_hash = snapshot_release(source, output)
    store_script, sync_script = release / "literature_store.py", release / "literature_sync.py"
    key = args.host_public_key.read_text().split()
    if len(key) < 2 or key[0] != "ssh-ed25519" or not re.fullmatch(r"[A-Za-z0-9+/=]+", key[1]):
        p.error("Expected the local SSH server's Ed25519 PUBLIC key")
    hosts = output / "known_hosts"
    write(hosts, (args.host + " " + " ".join(key[:2]) + "\n").encode())
    events = []
    def verify_pin():
        verify_snapshot(release, bundle)
    def run(script, *argv):
        verify_pin()
        command = [args.python, "-B", str(script)] + [str(v) for v in argv]
        result = subprocess.run(command, capture_output=True, timeout=120,
                                env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"})
        events.append({"command": command, "returncode": result.returncode})
        if result.returncode:
            raise RuntimeError("Canary command failed; no production store changed: " + result.stderr.decode(errors="replace")[-1000:])
        verify_pin()
        return result.stdout.decode()
    try:
        hub, cache = output / "hub", output / "cache"
        run(store_script, "--root", hub, "init")
        run(store_script, "--root", cache, "init")
        fixture = output / "synthetic.pdf"
        write(fixture, pdf_bytes())
        identifier = "doi:10.0000/literature-sync-canary"
        row = json.loads(run(store_script, "--root", hub, "add", fixture, "--id", identifier,
                             "--kind", "pdf", "--media-type", "application/pdf", "--rights", "open-access",
                             "--title", "SYNTHETIC synchronization canary", "--license", "Synthetic test fixture"))
        # CLI prints the record itself; never infer a successful import from exit alone.
        sha = hashlib.sha256(fixture.read_bytes()).hexdigest()
        hub_path = hub / "objects" / "sha256" / sha[:2] / sha
        if not hub_path.is_file() or hub_path.read_bytes() != fixture.read_bytes():
            raise RuntimeError("Initial synthetic import did not persist")
        config = {"schema_version": 1, "role": "cache", "root": str(cache), "hub": {
            "name": "hub", "host": args.host, "root": str(hub), "python": args.python,
            "script": str(sync_script), "known_hosts_file": str(hosts)}, "peers": []}
        config_path = output / "cache-config.json"
        write(config_path, (json.dumps(config, indent=2) + "\n").encode())
        first = json.loads(run(sync_script, "--config", config_path, "sync"))
        cache_path = cache / "objects" / "sha256" / sha[:2] / sha
        if first["status"] != "ok" or cache_path.exists() or not list((cache / "records").glob("*.json")):
            raise RuntimeError("Catalog-only synchronization did not preserve on-demand semantics")
        fetched = Path(run(sync_script, "--config", config_path, "get", "--id", identifier, "--kind", "pdf").strip())
        if fetched != cache_path or fetched.read_bytes() != fixture.read_bytes():
            raise RuntimeError("On-demand PDF transfer did not persist exact bytes")
        # A worker's new abstract for the same publication must return to the hub.
        abstract = output / "synthetic-abstract.txt"
        write(abstract, b"Synthetic abstract for synchronization verification only.\n")
        run(store_script, "--root", cache, "add", abstract, "--id", identifier,
            "--kind", "abstract", "--media-type", "text/plain", "--rights", "open-access")
        second = json.loads(run(sync_script, "--config", config_path, "sync"))
        ahash = hashlib.sha256(abstract.read_bytes()).hexdigest()
        aobject = hub / "objects" / "sha256" / ahash[:2] / ahash
        if second["status"] != "ok" or aobject.read_bytes() != abstract.read_bytes():
            raise RuntimeError("Worker acquisition did not reach central storage")
        artifact_result = None
        if args.artifact:
            artifact_result = exercise_artifact(run, store_script, sync_script, hub, cache, config_path, output)
        for root in (hub, cache):
            run(store_script, "--root", root, "verify")
        receipt = {"status": "PASS", "publication_units": 1, "pdf_sha256": sha,
                   "abstract_sha256": ahash, "catalog_before_pdf": True,
                   "on_demand_pdf": True, "worker_upload": True, "events": events,
                   "release_sha256": source_hashes, "release": str(release), "release_id": release_hash,
                   "limits": "Same-host SSH validates transport, not reachability or deployment on other hosts. Synthetic private stores only."}
        if artifact_result is not None:
            receipt["artifact"] = artifact_result
    except Exception as error:
        receipt = {"status": "FAIL", "reason": str(error), "events": events,
                   "limits": "No production store changed; retain failed canary for diagnosis."}
    write(output / "receipt.json", (json.dumps(receipt, indent=2) + "\n").encode())
    print(json.dumps({"status": receipt["status"], "receipt": str(output / "receipt.json")}))
    return 0 if receipt["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
