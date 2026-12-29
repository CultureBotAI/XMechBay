#!/usr/bin/env python3
"""Acquire one anonymous chemical-source artifact for PR #44 (2026-11-29).

Inputs: one PubChem CID or ChEBI number, a reviewed immutable release, an existing
private store, and a NEW private output directory. Default: read-only plan.
Outputs with --apply: exact JSON bytes, public provenance, and a verified private
receipt; one v2 artifact in the store. No identity aliases or scientific claims.
Requires the adjacent repository's reviewed installer and SSH-gate path guards.
No arbitrary URLs, credentials, cookies, proxy settings, redirects, or retries.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from install_literature_sync import absolute, disjoint_roots, read_file
from literature_ssh_gate import GateError, PYTHON, private_directory, validate_settings


MAX_BYTES = 2 * 1024 * 1024
TIMEOUT = 30
USER_AGENT = "XMechBay-ChemicalSource/1.0 (anonymous single-record acquisition)"
PROPERTIES = (
    "MolecularFormula", "MolecularWeight", "InChI", "InChIKey", "SMILES",
    "Charge", "CovalentUnitCount", "AtomStereoCount", "DefinedAtomStereoCount",
    "UndefinedAtomStereoCount", "BondStereoCount", "DefinedBondStereoCount",
    "UndefinedBondStereoCount",
)


class AcquisitionError(RuntimeError):
    """A bounded acquisition or its persisted evidence could not be verified."""


def encoded(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def parse_json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise AcquisitionError("Duplicate JSON field")
            result[key] = value
        return result
    def constant(value):
        raise AcquisitionError("Non-finite JSON value")
    try:
        return json.loads(raw, object_pairs_hook=unique, parse_constant=constant)
    except (ValueError, UnicodeError, RecursionError):
        raise AcquisitionError("Response is not valid bounded JSON") from None


def request_plan(identifier, provider="pubchem"):
    if not isinstance(identifier, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", identifier):
        raise AcquisitionError("Expected exactly one positive canonical numeric source ID")
    if provider == "pubchem":
        url = ("https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/cid/" + identifier
               + "/property/" + ",".join(PROPERTIES) + "/JSON")
        return {"provider": "PubChem", "id": identifier, "url": url,
                "dataset": "PUG REST compound property table",
                "summary": "Properties: " + ",".join(PROPERTIES),
                "source_identifier": "source:pubchem:pug-rest-properties-v1/cid/" + identifier + "/JSON",
                "rights": "unknown", "license": ""}
    if provider == "chebi":
        return {"provider": "ChEBI", "id": identifier,
                "url": "https://www.ebi.ac.uk/chebi/backend/api/public/compound/" + identifier + "/",
                "dataset": "ChEBI public compound record",
                "summary": "Released compound JSON; identity and structure fields verified",
                "source_identifier": "source:chebi:public-compound-v1/" + identifier + "/JSON",
                "rights": "open-access", "license": "CC-BY-4.0"}
    raise AcquisitionError("Unsupported chemical source")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        raise AcquisitionError("Provider redirect refused")


@contextmanager
def request_deadline():
    """Bound DNS, TLS, headers and slow response bodies in this macOS CLI."""
    if signal.getitimer(signal.ITIMER_REAL) != (0.0, 0.0):
        raise AcquisitionError("An existing process timer prevents a bounded request")
    previous = signal.getsignal(signal.SIGALRM)
    def expired(signum, frame):
        raise AcquisitionError("Provider request exceeded the time bound")
    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, TIMEOUT)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def fetch(identifier, provider="pubchem"):
    plan = request_plan(identifier, provider)
    request = urllib.request.Request(plan["url"], method="GET", headers={
        "User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": "identity"})
    # Empty ProxyHandler ignores environment-provided proxies; no cookie or
    # authentication handlers are installed. The default HTTPS handler verifies TLS.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    deadline = time.monotonic() + TIMEOUT
    try:
        with request_deadline(), opener.open(request, timeout=TIMEOUT) as response:
            if response.status != 200 or response.geturl() != plan["url"]:
                raise AcquisitionError("Provider status or final URL differs")
            media_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                raise AcquisitionError("Provider did not return JSON")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise AcquisitionError("Encoded response refused")
            length = response.headers.get("Content-Length")
            if length is not None and (not length.isdecimal() or not 0 < int(length) <= MAX_BYTES):
                raise AcquisitionError("Provider response length is outside the bound")
            chunks, count = [], 0
            while True:
                if time.monotonic() > deadline:
                    raise AcquisitionError("Provider response exceeded the time bound")
                chunk = response.read(min(65536, MAX_BYTES + 1 - count))
                if not chunk:
                    break
                chunks.append(chunk)
                count += len(chunk)
                if count > MAX_BYTES:
                    raise AcquisitionError("Provider response exceeds the byte bound")
            raw = b"".join(chunks)
            if not raw or (length is not None and len(raw) != int(length)):
                raise AcquisitionError("Provider response is empty or truncated")
            return raw
    except (urllib.error.URLError, OSError, ValueError):
        # Never copy server bodies, headers, or network diagnostics into receipts.
        raise AcquisitionError("Anonymous provider request failed") from None


def validate_response(raw, identifier, provider="pubchem"):
    request_plan(identifier, provider)
    if not raw or len(raw) > MAX_BYTES:
        raise AcquisitionError("Response is empty or exceeds the byte bound")
    value = parse_json(raw)
    try:
        if provider == "pubchem":
            rows = value["PropertyTable"]["Properties"]
            if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
                raise AcquisitionError("Expected exactly one chemical record")
            row = rows[0]
            if type(row.get("CID")) is not int or row["CID"] != int(identifier):
                raise AcquisitionError("Provider CID differs from the requested CID")
            formula, inchi, key = row.get("MolecularFormula"), row.get("InChI"), row.get("InChIKey")
            weight = row.get("MolecularWeight")
        else:
            if (not isinstance(value, dict) or type(value.get("id")) is not int
                    or value["id"] != int(identifier)
                    or value.get("chebi_accession") != "CHEBI:" + identifier):
                raise AcquisitionError("Provider ChEBI identity differs from the requested ID")
            if value.get("is_released") is not True:
                raise AcquisitionError("ChEBI compound is not released")
            chemical, structure = value["chemical_data"], value["default_structure"]
            if not isinstance(chemical, dict) or not isinstance(structure, dict):
                raise AcquisitionError("ChEBI compound lacks chemical structure data")
            if type(chemical.get("charge")) is not int:
                raise AcquisitionError("ChEBI compound lacks an explicit integer charge")
            formula, inchi, key = chemical.get("formula"), structure.get("standard_inchi"), structure.get("standard_inchi_key")
            weight = chemical.get("mass")
        for field in (formula, inchi, key):
            if not isinstance(field, str) or not 0 < len(field) <= 16384:
                raise AcquisitionError("Chemical identity fields are absent")
        if (not inchi.startswith("InChI=")
                or not re.fullmatch(r"[A-Z]{14}-[A-Z]{10}-[A-Z]", key)):
            raise AcquisitionError("Chemical identity fields are malformed")
        if isinstance(weight, bool) or not isinstance(weight, (str, int, float)):
            raise AcquisitionError("Molecular weight is absent")
        if not math.isfinite(float(weight)) or float(weight) <= 0:
            raise AcquisitionError("Molecular weight is invalid")
    except (KeyError, TypeError, ValueError, OverflowError):
        raise AcquisitionError("Response is not the selected provider's chemical record") from None


def write_new(path, raw):
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    if read_file(path, max(MAX_BYTES, len(raw))) != raw:
        raise AcquisitionError("Private output did not persist exactly")


def inspect_paths(release, root, output):
    release, root, output = map(absolute, (release, root, output))
    validate_settings(PYTHON, str(release / "literature_sync.py"), [str(root)])
    for directory in (root / "objects" / "sha256", root / "records", root / ".stage"):
        private_directory(directory, 0o700)
    disjoint_roots(output, root)
    disjoint_roots(output, release)
    private_directory(output.parent, 0o700)
    if os.path.lexists(str(output)):
        raise AcquisitionError("Output must be a fresh private directory")
    return release, root, output


def acquire(identifier, release, root, output, apply=False, provider="pubchem"):
    plan = request_plan(identifier, provider)
    release, root, output = inspect_paths(release, root, output)
    if not apply:
        return dict(plan, apply=False, release=str(release), root=str(root), output=str(output))
    raw = fetch(identifier, provider)
    validate_response(raw, identifier, provider)
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    provenance = {"provider": plan["provider"], "dataset": plan["dataset"],
                  "dataset_version": "", "retrieved_at": stamp, "source_modified_at": None,
                  "request": {"method": "GET", "parameters": {"id": identifier, "format": "JSON"},
                              "body_sha256": None, "summary": plan["summary"]}}
    # Revalidate before any write: network time must not stale the path/pin checks.
    inspect_paths(release, root, output)
    output.mkdir(mode=0o700)
    raw_path, provenance_path = output / "response.json", output / "provenance.json"
    write_new(raw_path, raw)
    write_new(provenance_path, encoded(provenance))
    expected = {"schema_version": 2, "identifiers": [plan["source_identifier"]],
                "kind": "artifact", "media_type": "application/json",
                "object_sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw),
                "source_url": plan["url"], "rights": plan["rights"], "title": "",
                "license": plan["license"], "acquired_at": stamp, "provenance": provenance}
    command = [PYTHON, "-E", "-s", "-B", str(release / "literature_store.py"),
               "--root", str(root), "add-artifact", str(raw_path),
               "--id", plan["source_identifier"], "--media-type", "application/json",
               "--rights", plan["rights"], "--license", plan["license"], "--source-url", plan["url"],
               "--provenance-file", str(provenance_path), "--acquired-at", stamp]
    validate_settings(PYTHON, str(release / "literature_sync.py"), [str(root)])
    result = subprocess.run(command, capture_output=True, timeout=TIMEOUT,
                            env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}, cwd="/")
    validate_settings(PYTHON, str(release / "literature_sync.py"), [str(root)])
    if result.returncode or parse_json(result.stdout) != expected:
        raise AcquisitionError("Store import did not return the exact expected record; private files retained")
    record_bytes = encoded(expected)
    record_hash = hashlib.sha256(record_bytes).hexdigest()
    object_hash = expected["object_sha256"]
    if (read_file(root / "records" / (record_hash + ".json"), 65536) != record_bytes
            or read_file(root / "objects" / "sha256" / object_hash[:2] / object_hash, MAX_BYTES) != raw):
        raise AcquisitionError("Store record or object differs from acquired bytes")
    receipt = {"schema_version": 1, "status": "verified", "provider": plan["provider"],
               "source_identifier": plan["source_identifier"], "source_url": plan["url"],
               "retrieved_at": stamp, "object_sha256": object_hash, "size_bytes": len(raw),
               "record_sha256": record_hash, "release_sha256": release.name,
               "rights": plan["rights"], "license": plan["license"],
               "scientific_identity_equivalence_asserted": False}
    write_new(output / "receipt.json", encoded(receipt))
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--provider", choices=("pubchem", "chebi"), required=True)
    parser.add_argument("--id", required=True)
    parser.add_argument("--release", required=True, type=Path)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = acquire(args.id, args.release, args.root, args.output, args.apply, args.provider)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (AcquisitionError, GateError, OSError, ValueError, subprocess.SubprocessError):
        print("chemical-source: acquisition refused or failed; retained private files are not a success receipt",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
