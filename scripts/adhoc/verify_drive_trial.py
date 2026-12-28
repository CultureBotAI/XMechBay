"""Verify a checkpoint trial, 2026-12-26. Reopen remote immutable manifests
and compare their membership with local records and the current head. No
upload, catalog modification or launchd change. Store an aggregate receipt.
"""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from trial_drive_checkpoint import SCRIPTS, check, installed, installer, save, sha


def verify(base, plan):
    receipt = json.loads(installer.read_file(base / "trial.json"))
    if (
        installed(
            Path.home() / "Library" / "LaunchAgents" / (installer.LABEL + ".plist")
        )
        != receipt["installed"]
    ):
        raise RuntimeError("Installed release differs from the baseline")
    config_path = base / "config.json"
    check(
        sha(installer.read_file(config_path)) == receipt["config"],
        "Trial config mismatch",
    )
    release = base / "releases" / receipt["release"]
    bundle = {name: installer.read_file(SCRIPTS / name) for name in installer.SOURCES}
    check(
        installer.verify_release({"release": str(release)}, bundle),
        "Candidate unavailable",
    )
    source = release / "literature_drive_transfer.py"
    spec = importlib.util.spec_from_file_location("trial_drive", source)
    drive = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(drive)
    config = drive.inspect_config(config_path)
    if plan:
        return {"plan": True, "release": receipt["release"], "network_used": False}
    checks = {}
    for key in ("one", "ten"):
        saved = json.loads(installer.read_file(base / (key + ".json")))
        check(
            saved["release"] == receipt["release"]
            and saved["installed_pins_unchanged"]
            and json.loads(installer.read_file(base / (key + ".out")))
            == saved["result"],
            "Invalid checkpoint receipt",
        )
        checks[key] = saved["result"]
    result = verify_snapshots(drive, config, checks, {"one": 1, "ten": 10})
    save(base / "verified.json", result)
    return result


def verify_snapshots(drive, config, checks, counts, *, queued=None):
    module = drive.runtime_store(config)
    store = module.Store(config["root"])
    node = config["node"]
    state = store.root / ".drive-transfer"
    with drive.operation_lock(state, wait_seconds=config["lock_wait_seconds"]):
        cloud = drive.RcloneTransport(config, state)
        hashes, head = drive.read_manifest_head(cloud, node)
        latest = drive.parsed(head)["manifest_sha256"]
        manifests = {latest: set(hashes)}

        def snapshot(key):
            if key is None:
                return set()
            if key not in manifests:
                raw = cloud.read(
                    drive.remote_path("manifest", key, node), drive.MAX_CATALOG
                )
                check(sha(raw) == key, "Remote manifest hash mismatch")
                manifest = drive.parsed(raw)
                items = manifest["records"]
                check(
                    drive.encoded(manifest) == raw
                    and manifest["node"] == node
                    and manifest["schema_version"] == 1
                    and manifest["record_schema_versions"] == [1, 2]
                    and sorted(set(items)) == items,
                    "Invalid manifest",
                )
                manifests[key] = {drive.digest(i) for i in items}
            return manifests[key]

        deltas = {}
        added = set()
        prior = set()
        for key, expected in counts.items():
            trial = checks[key]
            start = snapshot(trial["starting_manifest_sha256"])
            finish = snapshot(trial["manifest_sha256"])
            change = finish - start
            if queued is not None:
                check(prior <= start, "Trial history lost prior membership")
                if key == "one":
                    check(change == {queued["record"]}, "Trial did not publish the queued record")
                prior = finish
            check(
                start <= finish <= manifests[latest]
                and len(start) == trial["starting_published_records"]
                and len(finish) == trial["published_records"]
                and len(change) == expected
                and not added & change,
                "Remote membership mismatch",
            )
            added.update(change)
            deltas[key] = {
                "before": len(start),
                "after": len(finish),
                "unique_added": len(change),
                "remaining_from_start": len(start & finish),
                "retained_in_latest": len(change & manifests[latest]),
            }
        local = drive.checked_records(module, store.records())
        metadata = cloud.record_metadata(added)
        verified = drive.read_records(
            cloud, module, sorted(added), cached_records=local, metadata=metadata
        )
        check(
            set(verified) == added
            and all(
                local.get(key) == rec and drive.have_object(store, rec)
                for key, rec in verified.items()
            ),
            "Canonical record or local object differs",
        )
        if queued is not None:
            rec = verified[queued["record"]]
            request = {"identifier": module.normalize_identifier(rec["identifiers"][0]),
                       "kind": rec["kind"], "object": rec["object_sha256"]}
            check(sha(drive.encoded(request)) == queued["request"], "Trial request differs")
            objects = {rec["object_sha256"]: rec for rec in verified.values()}
            for rec in objects.values():
                drive.read_verified_object(cloud, rec, config)
        result = {
            "status": "verified",
            "runs": deltas,
            "canonical_records": len(verified),
            "current_head": latest,
            "current_head_count": len(hashes),
            "verified_local_payloads": len(
                {v["object_sha256"] for v in verified.values()}
            ),
            "checks_at": drive.utc_now(),
            "calls": cloud.calls,
        }
        if queued is not None:
            result["target"] = queued
            result["remote_payloads"] = len(objects)
    return result


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trial", type=Path, required=True)
    parser.add_argument("--plan", action="store_true")
    args = parser.parse_args()
    print(json.dumps(verify(args.trial.resolve(), args.plan), sort_keys=True))
