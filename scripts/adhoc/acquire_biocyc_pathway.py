#!/usr/bin/env python3
"""Acquire one official BioCyc META pathway; acquisition PR, 2026-11-29.

Inputs: one case-sensitive frame ID, one existing private Netscape cookie jar,
a reviewed immutable store release, an existing private store, and a NEW private
output directory. Default: read-only plan (does not read cookie contents).
Outputs with --apply: unchanged XML, public provenance, verified store artifact
and private receipt. Validation establishes acquisition identity, not scientific
acceptance. No login, browser/keychain search, redirects, retries or bulk requests.
The cookie jar stays on the acquisition host and is never written or copied.

Format references: https://biocyc.org/web-services.shtml and
https://biocyc.org/ptools-xml-guide.shtml. Embedded XML origins remain unchanged;
they are not asserted to be approved PathwayMech evidence origins.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parent))
from acquire_chemical_source import (
    AcquisitionError, GateError, MAX_BYTES, NoRedirect, PYTHON, TIMEOUT,
    absolute, disjoint_roots, encoded, inspect_paths, parse_json, private_directory,
    read_file, request_deadline, validate_settings, write_new,
)
from install_literature_sync import check_path


SOURCE_URL = "https://websvc.biocyc.org/getxml"
USER_AGENT = "XMechBay-BioCycSource/1.0 (single-pathway acquisition)"
LICENSE = "BioCyc Databases Limited Use License"
MAX_COOKIE_BYTES = 65536
MAX_XML_NODES = 30000
MAX_XML_DEPTH = 64
XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"


def request_plan(identifier):
    if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", identifier):
        raise AcquisitionError("Expected one case-sensitive META pathway frame ID")
    query = "id=META:" + identifier + "&detail=full"
    return {"provider": "BioCyc", "dataset": "MetaCyc", "id": identifier,
            "url": SOURCE_URL + "?" + query, "source_url": SOURCE_URL,
            "query": query,
            "source_identifier": "source:biocyc:getxml-v1/META/" + identifier + "/full/ptools-xml",
            "rights": "licensed", "license": LICENSE}


def inspect_cookie_path(cookie_path, release, root, output):
    path = absolute(cookie_path)
    check_path(path)
    private_directory(path.parent, 0o700)
    # The dedicated authentication directory must never overlap synchronized
    # source material, operational outputs, or the immutable runtime.
    for other in (release, root, output):
        disjoint_roots(path.parent, other)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600
            or not 0 < info.st_size <= MAX_COOKIE_BYTES):
        raise AcquisitionError("Expected a private owned regular cookie jar")
    return path


def read_cookie_header(path):
    """Read only one explicit curl/Netscape jar; never log parser input/errors."""
    check_path(path)
    private_directory(path.parent, 0o700)
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                or before.st_uid != os.getuid() or stat.S_IMODE(before.st_mode) != 0o600):
            raise AcquisitionError("Cookie jar ownership or permissions differ")
        raw = stream.read(MAX_COOKIE_BYTES + 1)
        after, current = os.fstat(stream.fileno()), path.lstat()
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_mode", "st_uid", "st_nlink")
    if (not raw or len(raw) > MAX_COOKIE_BYTES
            or any(getattr(before, key) != getattr(after, key) for key in fields)
            or any(getattr(before, key) != getattr(current, key) for key in fields)):
        raise AcquisitionError("Cookie jar changed or exceeded its bound")
    try:
        lines = raw.decode("ascii").splitlines()
    except UnicodeError:
        raise AcquisitionError("Expected a Netscape cookie jar") from None
    if not lines or lines[0] not in ("# Netscape HTTP Cookie File", "# HTTP Cookie File"):
        raise AcquisitionError("Expected a Netscape cookie jar")
    selected = {}
    for line in lines[1:]:
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 7:
            raise AcquisitionError("Malformed cookie jar")
        domain, subdomains, path_value, secure, expiry, name, value = fields
        # No broad suffix matching: accept only the provider's exact host or its
        # own parent domain, never other cookies present in an exported jar.
        domain = domain.lower()
        if domain not in ("websvc.biocyc.org", ".websvc.biocyc.org", ".biocyc.org"):
            continue
        if subdomains not in ("TRUE", "FALSE") or secure not in ("TRUE", "FALSE"):
            raise AcquisitionError("Malformed provider cookie")
        if (domain.startswith(".") and subdomains != "TRUE"):
            raise AcquisitionError("Ambiguous provider cookie domain")
        if path_value not in ("/", "/getxml"):
            continue
        if not re.fullmatch(r"[0-9]{1,20}", expiry):
            raise AcquisitionError("Malformed provider cookie expiry")
        if int(expiry) and int(expiry) <= time.time():
            continue
        if (not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}", name)
                or not re.fullmatch(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]{1,8192}", value)):
            raise AcquisitionError("Malformed provider cookie")
        decoded = value
        for _ in range(4):
            if re.search(r"[^\s<>@]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", decoded):
                raise AcquisitionError("Cookie would disclose an email address")
            decoded = urllib.parse.unquote(decoded)
        if name in selected or len(selected) >= 32:
            raise AcquisitionError("Ambiguous or excessive provider cookies")
        selected[name] = value
    if not selected:
        raise AcquisitionError("No unexpired applicable BioCyc cookie")
    return "; ".join(name + "=" + value for name, value in selected.items())


def fetch(identifier, cookie_path):
    plan = request_plan(identifier)
    cookie_header = read_cookie_header(cookie_path)
    request = urllib.request.Request(plan["url"], method="GET", headers={
        "User-Agent": USER_AGENT, "Accept": "application/xml, text/xml",
        "Accept-Encoding": "identity"})
    request.add_unredirected_header("Cookie", cookie_header)
    # TLS verification remains enabled; no environment proxies, cookie writer,
    # automatic login, redirects, additional requests, or retry handlers.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    deadline = time.monotonic() + TIMEOUT
    try:
        with request_deadline(), opener.open(request, timeout=TIMEOUT) as response:
            if response.status != 200 or response.geturl() != plan["url"]:
                raise AcquisitionError("Provider status or final URL differs")
            media_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if media_type not in ("application/xml", "text/xml"):
                raise AcquisitionError("Provider did not return XML")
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
            # Fail closed if an opaque session value is reflected in a body.
            # Small ordinary cookie values are not meaningful secret detectors.
            for item in cookie_header.split("; "):
                value = item.split("=", 1)[1]
                if len(value) >= 8 and value.encode("ascii") in raw:
                    raise AcquisitionError("Provider body contains session material")
            return raw
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        # Issue #51: protocol errors can retain status lines or partial bodies
        # and need not inherit from URLError/OSError. Never surface that input.
        raise AcquisitionError("Authenticated provider request failed") from None


class BoundedTree(ET.TreeBuilder):
    def __init__(self):
        super().__init__()
        self.depth = self.nodes = 0

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        if self.depth > MAX_XML_DEPTH or self.nodes > MAX_XML_NODES:
            raise AcquisitionError("XML structure exceeds its bound")
        return super().start(tag, attrs)

    def end(self, tag):
        result = super().end(tag)
        self.depth -= 1
        return result

    def doctype(self, name, pubid, system):
        raise AcquisitionError("XML document types are refused")

    def pi(self, target, data):
        raise AcquisitionError("XML processing instructions are refused")


def matches_query(query, identifier):
    expected = "META:" + identifier
    if query == expected:
        return True
    pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
    return pairs in ([('id', expected)], [('id', expected), ('detail', 'full')],
                     [('detail', 'full'), ('id', expected)])


def validate_response(raw, identifier):
    request_plan(identifier)
    if not raw or len(raw) > MAX_BYTES:
        raise AcquisitionError("Response is empty or exceeds the byte bound")
    try:
        text = raw.decode("utf-8-sig")
        if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.I):
            raise AcquisitionError("XML declarations are refused")
        declaration = re.match(r"<\?xml\s+[^?]*encoding\s*=\s*['\"]([^'\"]+)['\"]", text)
        if declaration and declaration[1].lower() not in ("utf-8", "us-ascii"):
            raise AcquisitionError("Unsupported XML encoding")
        root = ET.fromstring(text, parser=ET.XMLParser(target=BoundedTree()))
    except (UnicodeError, ET.ParseError, RecursionError, ValueError):
        raise AcquisitionError("Response is not bounded UTF-8 XML") from None
    if root.tag != "ptools-xml" or [node.tag for node in root] != ["metadata", "Pathway"]:
        raise AcquisitionError("Expected one ptools-xml Pathway result")
    metadata, pathway = root
    def one_text(name):
        nodes = metadata.findall(name)
        if len(nodes) != 1 or len(nodes[0]) or not nodes[0].text:
            raise AcquisitionError("Missing or ambiguous XML metadata")
        return nodes[0].text.strip()
    if (one_text("service_name") != "getxml" or one_text("num_results") != "1"
            or not matches_query(one_text("query"), identifier)):
        raise AcquisitionError("XML service, count or query identity differs")
    pgdbs = metadata.findall("PGDB")
    if len(pgdbs) != 1 or pgdbs[0].get("orgid") != "META":
        raise AcquisitionError("XML database is not uniquely META")
    version, tools_version = pgdbs[0].get("version", ""), root.get("ptools-version", "")
    for value in (version, tools_version):
        if not re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4}){0,3}(?:[A-Za-z][A-Za-z0-9._-]{0,31})?", value):
            raise AcquisitionError("XML database or tools version is absent or invalid")
    expected = "META:" + identifier
    if (pathway.get("orgid") != "META" or pathway.get("frameid") != identifier
            or pathway.get("ID") != expected or pathway.get("resource") is not None
            or pathway.get("class", "false").lower() != "false"):
        raise AcquisitionError("XML is not the requested inlined pathway instance")
    names, reactions = pathway.findall("common-name"), pathway.findall("reaction-list")
    if (len(names) != 1 or not "".join(names[0].itertext()).strip()
            or len(reactions) != 1 or not list(reactions[0])
            or any(node.tag not in ("Reaction", "Pathway") or not node.get("frameid")
                   or node.get("orgid") != "META" for node in reactions[0])):
        raise AcquisitionError("XML lacks full pathway object structure")
    if any(node.tag in ("Error", "{http://www.w3.org/2001/XInclude}include") for node in root.iter()):
        raise AcquisitionError("XML contains an error or external inclusion")
    # Inspect native context without changing or approving its hostname. The
    # authenticated transport origin and the payload's own origin are distinct.
    base, native_url = root.get(XML_BASE, ""), one_text("url")
    for value in (base, native_url):
        if not value or len(value) > 8192 or any(c.isspace() for c in value):
            raise AcquisitionError("XML native context is absent or malformed")
        parsed = urllib.parse.urlsplit(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            raise AcquisitionError("XML native context is invalid")
    parsed_base = urllib.parse.urlsplit(base)
    if not parsed_base.path.endswith("/getxml") or not matches_query(parsed_base.query, identifier):
        raise AcquisitionError("XML native base identifies a different query")
    return {"database": "META", "frame_id": identifier, "object_type": "Pathway",
            "dataset_version": version, "ptools_version": tools_version,
            "inlined_pathway_structure_verified": True,
            "native_xml_context_preserved": True,
            "scientific_acceptance_asserted": False}


def acquire(identifier, cookie_jar, release, root, output, apply=False):
    plan = request_plan(identifier)
    release, root, output = inspect_paths(release, root, output)
    cookie_path = inspect_cookie_path(cookie_jar, release, root, output)
    if not apply:
        return dict(plan, apply=False, release=str(release), root=str(root), output=str(output),
                    existing_cookie_jar_metadata_checked=True, cookie_contents_read=False)
    raw = fetch(identifier, cookie_path)
    validation = validate_response(raw, identifier)
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    provenance = {"provider": plan["provider"], "dataset": plan["dataset"],
                  "dataset_version": validation["dataset_version"],
                  "retrieved_at": stamp, "source_modified_at": None,
                  "request": {"method": "GET", "parameters": {"id": "META:" + identifier,
                              "format": "ptools-xml", "query": plan["query"]},
                              "body_sha256": None,
                              "summary": "Single pathway with detail=full; acquisition identity validated, scientific acceptance not asserted"}}
    inspect_paths(release, root, output)
    inspect_cookie_path(cookie_path, release, root, output)
    output.mkdir(mode=0o700)
    raw_path, provenance_path = output / "response.xml", output / "provenance.json"
    write_new(raw_path, raw)
    write_new(provenance_path, encoded(provenance))
    expected = {"schema_version": 2, "identifiers": [plan["source_identifier"]],
                "kind": "artifact", "media_type": "application/xml",
                "object_sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw),
                "source_url": SOURCE_URL, "rights": plan["rights"], "title": "",
                "license": plan["license"], "acquired_at": stamp, "provenance": provenance}
    command = [PYTHON, "-E", "-s", "-B", str(release / "literature_store.py"),
               "--root", str(root), "add-artifact", str(raw_path),
               "--id", plan["source_identifier"], "--media-type", "application/xml",
               "--rights", plan["rights"], "--license", plan["license"], "--source-url", SOURCE_URL,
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
               "source_identifier": plan["source_identifier"], "source_url": SOURCE_URL,
               "request_query": plan["query"], "retrieved_at": stamp,
               "object_sha256": object_hash, "size_bytes": len(raw), "record_sha256": record_hash,
               "release_sha256": release.name, "rights": plan["rights"], "license": plan["license"],
               "validation_scope": "acquisition-identity-only", "validation": validation}
    write_new(output / "receipt.json", encoded(receipt))
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--id", required=True)
    parser.add_argument("--cookie-jar", required=True, type=Path)
    parser.add_argument("--release", required=True, type=Path)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = acquire(args.id, args.cookie_jar, args.release, args.root, args.output, args.apply)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (AcquisitionError, GateError, OSError, ValueError, subprocess.SubprocessError):
        print("biocyc-source: acquisition refused or failed; retained private files are not a success receipt",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
