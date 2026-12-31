"""Synthetic receive benchmark for the catalog validation PR, 2026-12-31.

Run from a source checkout. Pass a trusted checkout and synthetic catalog size.
Reports one CLI run and verifies its on-disk result against a fake Drive.
No installed library, credentials or network connection are used.
"""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
import test_literature_drive_transfer as fixtures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, default=ROOT)
    parser.add_argument("--records", type=int, choices=range(1, 32769), metavar="N", required=True)
    args = parser.parse_args()
    fixtures.SCRIPTS = args.checkout.resolve() / "scripts"
    case = fixtures.DriveTransferTests()
    try:
        case.setUp()
        seed = case.add("worker", payload=b"local example only")
        worker = case.store("worker")
        for index in range(1, args.records):
            row = dict(seed, identifiers=["doi:10.1234/example-%d" % index])
            digest = case.store_module.record_hash(row)
            path = worker.root / "records" / (digest + ".json")
            path.write_bytes(case.store_module.canonical_bytes(row))
        for index in range(4):
            case.add("central", identifier="doi:10.1234/new-%d" % index, payload=b"remote example")
        case.sync("central")
        expected = {**worker.records(), **case.store("central").records()}
        case.assertEqual(len(expected), args.records + 4)
        before = case.cloud_snapshot()
        command = [sys.executable, "-IB", str(case.release / "literature_drive_transfer.py"),
                   "--config", str(case.config_file("worker")), "receive", "--limit", "4"]
        started = time.monotonic()
        result = subprocess.run(command, capture_output=True, check=True, timeout=180)
        elapsed = time.monotonic() - started
        receipt = json.loads(result.stdout)
        case.assertEqual(receipt, json.loads((worker.root / ".drive-transfer/status.json").read_bytes()))
        case.assertEqual(receipt["status"], "ok")
        case.assertEqual(receipt["uploaded_objects"], 0)
        case.assertEqual(receipt["added_to_manifest"], 0)
        case.assertEqual(worker.records(), expected)
        case.assertEqual(case.cloud_snapshot(), before)
        print(json.dumps(dict(initial=args.records, verified=len(expected), wall_seconds=round(elapsed, 3),
                              transfer_seconds=receipt["transfer_seconds"], calls=receipt["transfer_calls"],
                              timings=receipt.get("timings"), uploads=receipt["uploaded_objects"])))
    finally:
        case.doCleanups()


if __name__ == "__main__":
    main()
