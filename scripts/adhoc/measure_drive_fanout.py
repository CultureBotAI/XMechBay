"""Drive timeout diagnosis, 2026-12-26. Use the installed transfer module
and its private config. Read only heads, manifests and one record. Return
aggregate counts and timings. Never print identifiers, provider text or paths.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import install_literature_drive as installer
import literature_drive_transfer as trusted_drive


def lookup_nodes(cfg):
    if cfg["role"] == "cache":
        return [cfg["hub"]]
    return [cfg["node"], *cfg["peers"]]


def validated_runtime(path):
    """Check the binding and capture immutable bytes before executing either source."""
    path = trusted_drive.absolute(str(path))
    trusted_drive.private_directory(path.parent)
    config = installer.parse_config(trusted_drive.read_file(path, 65536, mode=0o600))
    release = trusted_drive.absolute(config["release"])
    installer.require_private_directory(release, 0o500)
    bundle = {
        name: trusted_drive.read_file(release / name, 4 << 20, mode=0o444)
        for name in installer.SOURCES
    }
    hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in bundle.items()}
    if hashlib.sha256(
        json.dumps(hashes, sort_keys=True).encode()
    ).hexdigest() != release.name or not installer.verify_release(config, bundle):
        raise ValueError("Release mismatch")
    trusted_drive.validate_config(config)
    drive = installer.runtime_module(bundle, release)
    cfg = drive.inspect_inputs(config, verify_runtime=True)
    module = drive._captured_store
    return drive, cfg, module, module.Store(cfg["root"])


def measure(path, plan):
    start = time.monotonic()
    drive, cfg, module, store = validated_runtime(path)
    state = Path(cfg["root"]) / ".drive-transfer"
    result = {
        "config_validation_s": round(time.monotonic() - start, 3),
        "role": cfg["role"],
        "release": Path(cfg["release"]).name,
        "budget": cfg["run_timeout_seconds"],
        "plan": plan,
    }
    if plan:
        return result
    # Use the normal advisory lock. A diagnostic must not start another writer.
    start = time.monotonic()
    state.mkdir(mode=0o700, exist_ok=True)
    trusted_drive.private_directory(state)
    with trusted_drive.operation_lock(
        state, wait_seconds=cfg.get("lock_wait_seconds", 330)
    ):
        result["wait_s"] = round(time.monotonic() - start, 3)
        local = drive.checked_records(module, store.records())
        transport = drive.RcloneTransport(cfg, state)
        start = time.monotonic()
        snapshots = [
            set(drive.read_manifest_head(transport, n)[0]) for n in lookup_nodes(cfg)
        ]
        seconds = time.monotonic() - start
        remote = set.union(*snapshots)
        uncached = sorted(remote - local.keys())
        calls = sum(len(s - local.keys()) for s in snapshots)
        result.update(
            local=len(local),
            manifest_records=list(map(len, snapshots)),
            heads_seconds=round(seconds, 3),
            missing_unique=len(uncached),
            missing_per_manifest=[len(s - local.keys()) for s in snapshots],
            record_calls_on_miss=calls,
            transferred_bytes=transport.transferred,
        )
        if uncached:
            start = time.monotonic()
            drive.read_records(transport, module, uncached[:1])
            elapsed = time.monotonic() - start
            result.update(
                one_record_s=round(elapsed, 3),
                average_s_required=round(
                    (cfg["run_timeout_seconds"] - seconds) / calls, 4
                ),
            )
    return result


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--plan", action="store_true")
    args = parser.parse_args()
    print(json.dumps(measure(args.config, args.plan), sort_keys=True))
