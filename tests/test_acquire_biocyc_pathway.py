"""Synthetic authenticated BioCyc acquisition tests; acquisition PR, 2026-11-29.

All XML and session values are independently authored placeholders. No live calls.
"""

import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
import urllib.error


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SPEC = importlib.util.spec_from_file_location(
    "acquire_biocyc_pathway", SCRIPTS / "adhoc/acquire_biocyc_pathway.py")
acquisition = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acquisition)
FRAME = "PWY-123"
SESSION = "synthetic-session-placeholder"


def synthetic_response():
    return b'''<?xml version="1.0" encoding="UTF-8"?>
<ptools-xml ptools-version="1.0" xml:base="http://legacy.example.invalid/getxml?META:PWY-123">
 <metadata><url>http://legacy.example.invalid/</url><service_name>getxml</service_name>
 <query>META:PWY-123</query><num_results>1</num_results><PGDB orgid="META" version="2.5"/></metadata>
 <Pathway ID="META:PWY-123" orgid="META" frameid="PWY-123">
  <common-name>Synthetic pathway</common-name>
  <reaction-list><Reaction orgid="META" frameid="SYNTHETIC-RXN" resource="getxml?META:SYNTHETIC-RXN"/></reaction-list>
  <evidence><Evidence-Code orgid="META" frameid="SYNTHETIC-EVIDENCE" resource="getxml?META:SYNTHETIC-EVIDENCE"/></evidence>
 </Pathway>
</ptools-xml>
'''


def cookie_text(domain=".biocyc.org", subdomains="TRUE", path="/", expiry="0", name="session", value=SESSION):
    return ("# Netscape HTTP Cookie File\n" + "\t".join(
        (domain, subdomains, path, "TRUE", expiry, name, value)) + "\n").encode("ascii")


class Response(io.BytesIO):
    def __init__(self, raw, **headers):
        super().__init__(raw)
        self.status = 200
        self.headers = {"Content-Type": "application/xml; charset=UTF-8", **headers}
        self.url = acquisition.request_plan(FRAME)["url"]

    def geturl(self):
        return self.url


class BioCycAcquisitionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.base.chmod(0o700)
        bundle = {name: (SCRIPTS / name).read_bytes()
                  for name in ("literature_store.py", "literature_sync.py")}
        hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in bundle.items()}
        identity = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
        self.release = self.base / identity
        self.release.mkdir(mode=0o700)
        for name, raw in bundle.items():
            file = self.release / name
            file.write_bytes(raw)
            file.chmod(0o444)
        self.release.chmod(0o500)
        self.addCleanup(self.release.chmod, 0o700)
        self.root = self.base / "catalog"
        subprocess.run([acquisition.PYTHON, "-B", str(self.release / "literature_store.py"),
                        "--root", str(self.root), "init"], check=True, capture_output=True)
        self.output = self.base / "acquisition"
        auth = self.base / "authentication"
        auth.mkdir(mode=0o700)
        self.cookie = auth / "cookies.txt"
        self.cookie.write_bytes(cookie_text())
        self.cookie.chmod(0o600)

    def acquire(self, response=None, apply=True):
        opener = mock.Mock()
        opener.open.return_value = response or Response(synthetic_response())
        with mock.patch.object(acquisition.urllib.request, "build_opener", return_value=opener):
            result = acquisition.acquire(FRAME, self.cookie, self.release, self.root, self.output, apply)
        return result, opener

    def test_one_synthetic_canary_persists_exact_xml_record_receipt_without_cookie(self):
        raw = synthetic_response()
        before = self.cookie.read_bytes()
        receipt, opener = self.acquire(Response(raw))
        self.assertEqual(receipt["status"], "verified")
        digest = hashlib.sha256(raw).hexdigest()
        self.assertEqual(receipt["object_sha256"], digest)
        self.assertEqual((self.root / "objects" / "sha256" / digest[:2] / digest).read_bytes(), raw)
        record_path = self.root / "records" / (receipt["record_sha256"] + ".json")
        record = json.loads(record_path.read_bytes())
        self.assertEqual(record["source_url"], acquisition.SOURCE_URL)
        self.assertEqual(record["rights"], "licensed")
        self.assertEqual(record["provenance"]["dataset_version"], "2.5")
        self.assertEqual(record["provenance"]["request"]["parameters"]["query"], "id=META:PWY-123&detail=full")
        self.assertFalse(receipt["validation"]["scientific_acceptance_asserted"])
        self.assertEqual(hashlib.sha256(record_path.read_bytes()).hexdigest(), receipt["record_sha256"])
        self.assertEqual((self.output / "response.xml").read_bytes(), raw)
        self.assertEqual(json.loads((self.output / "receipt.json").read_bytes()), receipt)
        self.assertEqual(self.cookie.read_bytes(), before)
        for root in (self.output, self.root):
            for path in root.rglob("*"):
                if path.is_file():
                    self.assertNotIn(SESSION.encode(), path.read_bytes())
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o700)
        for file in self.output.iterdir():
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_header("Cookie"), "session=" + SESSION)
        self.assertEqual(request.get_header("User-agent"), acquisition.USER_AGENT)
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 30)
        opener.open.assert_called_once()

    def test_plan_has_no_cookie_read_network_or_output_side_effect(self):
        with mock.patch.object(acquisition, "read_cookie_header") as cookies:
            result, opener = self.acquire(apply=False)
        self.assertFalse(result["apply"])
        self.assertFalse(result["cookie_contents_read"])
        self.assertNotIn(str(self.cookie), json.dumps(result))
        cookies.assert_not_called()
        opener.open.assert_not_called()
        self.assertFalse(self.output.exists())
        self.assertEqual(list((self.root / "records").iterdir()), [])

    def test_wrong_frame_database_type_version_or_reference_only_refused(self):
        raw = synthetic_response()
        invalid = [raw.replace(b'frameid="PWY-123"', b'frameid="PWY-456"'),
                   raw.replace(b'orgid="META"', b'orgid="OTHER"'),
                   raw.replace(b'<Pathway ', b'<Compound ').replace(b'</Pathway>', b'</Compound>'),
                   raw.replace(b'version="2.5"', b'version=""'),
                   raw.replace(b'ptools-version="1.0"', b'ptools-version=""'),
                   raw.replace(b'ID="META:PWY-123"', b'resource="getxml?META:PWY-123"'),
                   raw.replace(b'<reaction-list>', b'<unexpected>').replace(b'</reaction-list>', b'</unexpected>'),
                   raw.replace(b'<num_results>1</num_results>', b'<num_results>2</num_results>'),
                   raw.replace(b'<query>META:PWY-123</query>', b'<query>META:PWY-456</query>'),
                   raw.replace(b'</ptools-xml>', b'<Error/></ptools-xml>')]
        for value in invalid:
            with self.subTest(raw=value), self.assertRaises(acquisition.AcquisitionError):
                self.acquire(Response(value))
            self.assertFalse(self.output.exists())

    def test_embedded_origin_is_preserved_without_approval_or_relabeling(self):
        raw = synthetic_response()
        result = acquisition.validate_response(raw, FRAME)
        self.assertTrue(result["native_xml_context_preserved"])
        self.assertFalse(result["scientific_acceptance_asserted"])
        self.assertIn(b"http://legacy.example.invalid/", raw)
        with self.assertRaises(acquisition.AcquisitionError):
            acquisition.validate_response(raw.replace(b'getxml?META:PWY-123', b'getxml?META:PWY-456'), FRAME)

    def test_query_descriptor_can_use_official_parameter_form(self):
        raw = synthetic_response().replace(b'<query>META:PWY-123</query>',
                                           b'<query>id=META%3APWY-123&amp;detail=full</query>')
        acquisition.validate_response(raw, FRAME)
        for query in ("id=META:PWY-123&detail=low", "id=META:PWY-123&id=META:PWY-123",
                      "id=META:PWY-123&other=1", "META:PWY-123#fragment"):
            self.assertFalse(acquisition.matches_query(query, FRAME))

    def test_html_dtd_entities_processing_instructions_and_oversized_xml_refused(self):
        raw = synthetic_response()
        values = [b'<html>Sign in</html>', b'<!DOCTYPE x [<!ENTITY e "value">]>' + raw,
                  b'<?instruction external?>' + raw, b' ' * (acquisition.MAX_BYTES + 1),
                  raw.replace(b'<evidence>', b'<xi:include xmlns:xi="http://www.w3.org/2001/XInclude" href="file:///example"/><evidence>')]
        for value in values:
            with self.subTest(size=len(value)), self.assertRaises(acquisition.AcquisitionError):
                acquisition.validate_response(value, FRAME)
        with mock.patch.object(acquisition, "MAX_XML_DEPTH", 3):
            with self.assertRaises(acquisition.AcquisitionError):
                acquisition.validate_response(raw, FRAME)
        with mock.patch.object(acquisition, "MAX_XML_NODES", 3):
            with self.assertRaises(acquisition.AcquisitionError):
                acquisition.validate_response(raw, FRAME)

    def test_cookie_domain_path_expiry_and_duplicate_scoping(self):
        values = [cookie_text(domain="attacker.example.invalid"),
                  cookie_text(domain="biocyc.org", subdomains="FALSE"),
                  cookie_text(path="/credentials"), cookie_text(expiry="1"),
                  cookie_text() + cookie_text().split(b'\n', 1)[1],
                  cookie_text(value="x\rInjected: true"),
                  cookie_text(value="person%40example.invalid")]
        for value in values:
            self.cookie.write_bytes(value)
            with self.assertRaises(acquisition.AcquisitionError):
                acquisition.read_cookie_header(self.cookie)
        self.cookie.write_bytes(cookie_text(domain="websvc.biocyc.org", subdomains="FALSE")
                                + cookie_text(domain="example.invalid").split(b'\n', 1)[1])
        self.assertEqual(acquisition.read_cookie_header(self.cookie), "session=" + SESSION)
        self.cookie.write_bytes(cookie_text().replace(b'.biocyc.org', b'#HttpOnly_.biocyc.org'))
        self.assertEqual(acquisition.read_cookie_header(self.cookie), "session=" + SESSION)

    def test_cookie_symlink_hardlink_permissions_and_store_overlap_refused(self):
        link = self.cookie.parent / "alias"
        link.symlink_to(self.cookie.name)
        with self.assertRaises(ValueError):
            acquisition.inspect_cookie_path(link, self.release, self.root, self.output)
        link.unlink()
        os.link(self.cookie, link)
        with self.assertRaises(ValueError):
            acquisition.inspect_cookie_path(self.cookie, self.release, self.root, self.output)
        link.unlink()
        self.cookie.chmod(0o644)
        with self.assertRaises(acquisition.AcquisitionError):
            acquisition.inspect_cookie_path(self.cookie, self.release, self.root, self.output)
        self.cookie.chmod(0o600)
        shared = self.root / "cookies.txt"
        shared.write_bytes(cookie_text())
        shared.chmod(0o600)
        with self.assertRaises(ValueError):
            acquisition.inspect_cookie_path(shared, self.release, self.root, self.output)

    def test_http_errors_redirects_encoding_and_secret_echo_refused(self):
        raw = synthetic_response()
        responses = [Response(raw, **{"Content-Type": "text/html"}),
                     Response(raw, **{"Content-Encoding": "gzip"}),
                     Response(raw, **{"Content-Length": str(len(raw) + 1)}),
                     Response(raw, **{"Content-Length": str(acquisition.MAX_BYTES + 1)}),
                     Response(raw.replace(b'Synthetic pathway', SESSION.encode()))]
        wrong_url = Response(raw)
        wrong_url.url = "https://example.invalid/"
        responses.append(wrong_url)
        for response in responses:
            with self.assertRaises(acquisition.AcquisitionError):
                self.acquire(response)
            self.assertFalse(self.output.exists())
        with self.assertRaises(acquisition.AcquisitionError):
            acquisition.NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.invalid/")
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.HTTPError(acquisition.SOURCE_URL, 403, SESSION, {}, io.BytesIO(SESSION.encode()))
        with mock.patch.object(acquisition.urllib.request, "build_opener", return_value=opener):
            with self.assertRaisesRegex(acquisition.AcquisitionError, "Authenticated provider request failed"):
                acquisition.fetch(FRAME, self.cookie)

    def test_arbitrary_urls_queries_and_multiple_ids_are_not_requestable(self):
        for identifier in ("META:PWY-123", "https://example.invalid/", "PWY-1,PWY-2", "PWY-1?x=y",
                           "PWY-1\n", "", "PWY-1/other"):
            with self.assertRaises(acquisition.AcquisitionError):
                acquisition.request_plan(identifier)

    def test_release_tampering_and_existing_output_refused_before_request(self):
        self.output.mkdir(mode=0o700)
        with mock.patch.object(acquisition, "fetch") as fetch:
            with self.assertRaises(acquisition.AcquisitionError):
                acquisition.acquire(FRAME, self.cookie, self.release, self.root, self.output, True)
            fetch.assert_not_called()
        self.output.rmdir()
        source = self.release / "literature_sync.py"
        source.chmod(0o600)
        source.write_bytes(b"# Synthetic changed source\n")
        source.chmod(0o444)
        with mock.patch.object(acquisition, "fetch") as fetch:
            with self.assertRaises(acquisition.GateError):
                acquisition.acquire(FRAME, self.cookie, self.release, self.root, self.output, True)
            fetch.assert_not_called()

    def test_exit_zero_without_persisted_expected_record_is_not_success(self):
        with mock.patch.object(acquisition.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"{}", b"")):
            with self.assertRaisesRegex(acquisition.AcquisitionError, "exact expected record"):
                self.acquire()
        self.assertTrue((self.output / "response.xml").is_file())
        self.assertFalse((self.output / "receipt.json").exists())

    def test_cli_errors_never_echo_private_diagnostics(self):
        with mock.patch.object(acquisition, "acquire", side_effect=OSError(SESSION)), mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            code = acquisition.main(["--id", FRAME, "--cookie-jar", str(self.cookie),
                                     "--release", str(self.release), "--root", str(self.root), "--output", str(self.output), "--apply"])
        self.assertEqual(code, 1)
        self.assertNotIn(SESSION, err.getvalue())

    def test_protocol_errors_at_open_and_read_are_sanitized_before_cli_or_import(self):
        # Issue #51: these protocol exceptions bypass URLError and may carry
        # sensitive status-line text or partial response bodies.
        for point in ("open", "read"):
            for error in (http.client.BadStatusLine(SESSION),
                          http.client.IncompleteRead(SESSION.encode(), 100),
                          http.client.HTTPException(SESSION)):
                with self.subTest(point=point, exception=type(error).__name__):
                    opener = mock.Mock()
                    if point == "open":
                        opener.open.side_effect = error
                    else:
                        response = Response(synthetic_response())
                        response.read = mock.Mock(side_effect=error)
                        opener.open.return_value = response
                    with mock.patch.object(acquisition.urllib.request, "build_opener", return_value=opener), \
                            mock.patch.object(acquisition.subprocess, "run") as importer, \
                            mock.patch("sys.stderr", new_callable=io.StringIO) as err, \
                            mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                        code = acquisition.main([
                            "--id", FRAME, "--cookie-jar", str(self.cookie),
                            "--release", str(self.release), "--root", str(self.root),
                            "--output", str(self.output), "--apply"])
                    self.assertEqual(code, 1)
                    self.assertEqual(out.getvalue(), "")
                    self.assertEqual(err.getvalue(), "biocyc-source: acquisition refused or failed; retained private files are not a success receipt\n")
                    self.assertNotIn(SESSION, err.getvalue())
                    importer.assert_not_called()
                    self.assertFalse(self.output.exists())
                    self.assertEqual(list((self.root / "records").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
