"""Independent synthetic chemical acquisition tests for PR #44, 2026-11-29."""

import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
import urllib.error


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SPEC = importlib.util.spec_from_file_location(
    "acquire_chemical_source", SCRIPTS / "adhoc/acquire_chemical_source.py")
acquisition = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acquisition)


def synthetic_response(cid=123):
    # Independently authored placeholders; never copied from a provider record.
    return json.dumps({"PropertyTable": {"Properties": [{
        "CID": cid, "MolecularFormula": "C2H4", "MolecularWeight": "28.0",
        "InChI": "InChI=1S/synthetic-placeholder",
        "InChIKey": "AAAAAAAAAAAAAA-BBBBBBBBBB-C", "SMILES": "synthetic-placeholder",
        "Charge": 0, "CovalentUnitCount": 1,
    }]}}, indent=2).encode()


def synthetic_chebi_response(**overrides):
    # Independently authored schema fixture, not a transformed provider export.
    value = {"id": 123, "chebi_accession": "CHEBI:123", "name": "Synthetic compound",
             "chemical_data": {"formula": "C2H3", "charge": -1, "mass": "27.0",
                               "monoisotopic_mass": "27.0"},
             "default_structure": {"smiles": "synthetic-placeholder",
                                   "standard_inchi": "InChI=1S/synthetic-placeholder/p-1",
                                   "standard_inchi_key": "AAAAAAAAAAAAAA-BBBBBBBBBB-M"},
             "modified_on": None, "is_released": True, "database_accessions": []}
    value.update(overrides)
    return json.dumps(value, indent=2).encode()


class Response(io.BytesIO):
    def __init__(self, raw, provider="pubchem", **headers):
        super().__init__(raw)
        self.status = 200
        self.headers = {"Content-Type": "application/json", **headers}
        self.url = acquisition.request_plan("123", provider)["url"]

    def geturl(self):
        return self.url


class ChemicalAcquisitionTests(unittest.TestCase):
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

    def acquire(self, response=None, apply=True, provider="pubchem"):
        opener = mock.Mock()
        opener.open.return_value = response or Response(synthetic_response())
        with mock.patch.object(acquisition.urllib.request, "build_opener", return_value=opener):
            result = acquisition.acquire("123", self.release, self.root, self.output, apply, provider)
        return result, opener

    def test_one_synthetic_canary_persists_exact_response_record_and_receipt(self):
        raw = synthetic_response()
        receipt, opener = self.acquire(Response(raw))
        self.assertEqual(receipt["status"], "verified")
        digest = hashlib.sha256(raw).hexdigest()
        self.assertEqual(receipt["object_sha256"], digest)
        object_path = self.root / "objects" / "sha256" / digest[:2] / digest
        self.assertEqual(object_path.read_bytes(), raw)
        record_path = self.root / "records" / (receipt["record_sha256"] + ".json")
        record = json.loads(record_path.read_bytes())
        self.assertEqual(record["identifiers"], [receipt["source_identifier"]])
        self.assertEqual(record["provenance"]["retrieved_at"], receipt["retrieved_at"])
        self.assertIsNone(record["provenance"]["source_modified_at"])
        self.assertEqual(record["rights"], "unknown")
        self.assertEqual(hashlib.sha256(record_path.read_bytes()).hexdigest(), receipt["record_sha256"])
        self.assertEqual((self.output / "response.json").read_bytes(), raw)
        self.assertEqual(json.loads((self.output / "receipt.json").read_bytes()), receipt)
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o700)
        for file in self.output.iterdir():
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("User-agent"), acquisition.USER_AGENT)
        self.assertIsNone(request.get_header("Authorization"))
        self.assertIsNone(request.get_header("Cookie"))
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 30)
        opener.open.assert_called_once()

    def test_one_chebi_synthetic_canary_persists_with_attribution_and_distinct_source(self):
        raw = synthetic_chebi_response()
        receipt, opener = self.acquire(Response(raw, "chebi"), provider="chebi")
        self.assertEqual(receipt["provider"], "ChEBI")
        self.assertEqual(receipt["rights"], "open-access")
        self.assertEqual(receipt["license"], "CC-BY-4.0")
        record = json.loads((self.root / "records" / (receipt["record_sha256"] + ".json")).read_bytes())
        self.assertEqual(record["identifiers"], ["source:chebi:public-compound-v1/123/JSON"])
        self.assertNotEqual(record["identifiers"], [acquisition.request_plan("123")["source_identifier"]])
        self.assertEqual(record["provenance"]["provider"], "ChEBI")
        self.assertEqual(record["source_url"], "https://www.ebi.ac.uk/chebi/backend/api/public/compound/123/")
        self.assertFalse(receipt["scientific_identity_equivalence_asserted"])
        digest = hashlib.sha256(raw).hexdigest()
        self.assertEqual((self.root / "objects" / "sha256" / digest[:2] / digest).read_bytes(), raw)
        self.assertEqual((self.output / "response.json").read_bytes(), raw)
        self.assertEqual(json.loads((self.output / "receipt.json").read_bytes()), receipt)
        opener.open.assert_called_once()

    def test_chebi_requires_both_matching_ids_and_released_structure(self):
        for overrides in ({"id": 124}, {"id": True}, {"chebi_accession": "CHEBI:124"},
                          {"is_released": False}, {"default_structure": None},
                          {"chemical_data": {"formula": "C2H3", "mass": "27.0", "charge": True}}):
            with self.subTest(overrides=overrides), self.assertRaises(acquisition.AcquisitionError):
                self.acquire(Response(synthetic_chebi_response(**overrides), "chebi"), provider="chebi")
            self.assertFalse(self.output.exists())

    def test_cross_provider_response_or_unknown_provider_is_refused(self):
        with self.assertRaises(acquisition.AcquisitionError):
            acquisition.validate_response(synthetic_response(), "123", "chebi")
        with self.assertRaises(acquisition.AcquisitionError):
            acquisition.validate_response(synthetic_chebi_response(), "123", "pubchem")
        with self.assertRaises(acquisition.AcquisitionError):
            acquisition.request_plan("123", "https://example.invalid/")

    def test_plan_has_no_network_or_output_side_effect(self):
        result, opener = self.acquire(apply=False)
        self.assertFalse(result["apply"])
        opener.open.assert_not_called()
        self.assertFalse(self.output.exists())
        self.assertEqual(list((self.root / "records").iterdir()), [])

    def test_identity_mismatch_refuses_before_output_or_import(self):
        with self.assertRaisesRegex(acquisition.AcquisitionError, "CID differs"):
            self.acquire(Response(synthetic_response(124)))
        self.assertFalse(self.output.exists())
        self.assertEqual(list((self.root / "records").iterdir()), [])

    def test_http_error_has_no_evidence_or_server_body_echo(self):
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.HTTPError(
            acquisition.request_plan("123")["url"], 503, "synthetic provider text", {}, io.BytesIO(b"private error"))
        with mock.patch.object(acquisition.urllib.request, "build_opener", return_value=opener):
            with self.assertRaisesRegex(acquisition.AcquisitionError, "Anonymous provider request failed"):
                acquisition.acquire("123", self.release, self.root, self.output, True)
        self.assertFalse(self.output.exists())

    def test_oversized_header_and_stream_are_refused(self):
        for response in (Response(b"{}", **{"Content-Length": str(acquisition.MAX_BYTES + 1)}),
                         Response(b" " * (acquisition.MAX_BYTES + 1))):
            with self.subTest(size=response.getbuffer().nbytes):
                with self.assertRaises(acquisition.AcquisitionError):
                    self.acquire(response)
                self.assertFalse(self.output.exists())

    def test_html_or_duplicate_json_is_not_chemical_evidence(self):
        responses = [Response(b"<html>sign in</html>", **{"Content-Type": "text/html"}),
                     Response(b'{"PropertyTable":{},"PropertyTable":{}}')]
        for response in responses:
            with self.assertRaises(acquisition.AcquisitionError):
                self.acquire(response)
            self.assertFalse(self.output.exists())

    def test_identifier_cannot_select_url_query_or_multiple_records(self):
        for identifier in ("https://example.invalid/", "123,456", "123?x=y", "123/JSON",
                           "123\n", "00123", "0", "-1"):
            with self.subTest(identifier=identifier), self.assertRaises(acquisition.AcquisitionError):
                acquisition.request_plan(identifier)
        with self.assertRaises(acquisition.AcquisitionError):
            acquisition.NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.invalid/")
        response = Response(synthetic_response())
        response.url = "https://example.invalid/"
        with self.assertRaises(acquisition.AcquisitionError):
            self.acquire(response)

    def test_existing_output_and_output_inside_catalog_refused_before_network(self):
        for output in (self.root / "records" / "poison", self.base):
            with mock.patch.object(acquisition, "fetch") as fetch:
                with self.assertRaises((ValueError, acquisition.AcquisitionError)):
                    acquisition.acquire("123", self.release, self.root, output, True)
                fetch.assert_not_called()

    def test_release_tampering_refused_before_network(self):
        source = self.release / "literature_sync.py"
        source.chmod(0o600)
        source.write_bytes(b"# independently authored changed source\n")
        source.chmod(0o444)
        with mock.patch.object(acquisition, "fetch") as fetch:
            with self.assertRaises(acquisition.GateError):
                acquisition.acquire("123", self.release, self.root, self.output, True)
            fetch.assert_not_called()

    def test_exit_zero_without_persisted_record_is_not_success(self):
        with mock.patch.object(acquisition.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"{}", b"")):
            with self.assertRaisesRegex(acquisition.AcquisitionError, "exact expected record"):
                self.acquire()
        self.assertTrue((self.output / "response.json").is_file())
        self.assertFalse((self.output / "receipt.json").exists())


if __name__ == "__main__":
    unittest.main()
