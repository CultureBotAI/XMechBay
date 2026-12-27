"""Drive timeout diagnosis, 2026-12-26. Use the installed transfer module
and its private config. Read only heads, manifests and one record. Return
aggregate counts and timings. Never print identifiers, provider text or paths.
"""

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time


def lookup_nodes(cfg):
    if cfg["role"] == "cache":
        return [cfg["hub"]]
    return [cfg["node"], *cfg["peers"]]


def measure(path, plan):
    release = Path(json.loads(path.read_bytes())["release"])
    code = release / "literature_drive_transfer.py"
    hashes = {
        p: hashlib.sha256((release / p).read_bytes()).hexdigest()
        for p in ("literature_drive_transfer.py", "literature_store.py")
    }
    if (
        hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
        != release.name
    ):
        raise ValueError("Release mismatch")
    spec = importlib.util.spec_from_file_location("drive", code)
    drive = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(drive)
    start = time.monotonic()
    cfg = drive.inspect_config(path)
    module = drive.runtime_store(cfg)
    store = module.Store(cfg["root"])
    state = store.root / ".drive-transfer"
    result = {
        "config_validation_s": round(time.monotonic() - start, 3),
        "role": cfg["role"],
        "release": release.name,
        "budget": cfg["run_timeout_seconds"],
        "plan": plan,
    }
    if plan:
        return result
    # Use the normal advisory lock. A diagnostic must not start another writer.
    start = time.monotonic()
    with (state / "lock").open("rb") as fp:
        while True:
            try:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() - start >= 330:
                    raise RuntimeError("Busy transfer lock")
                time.sleep(0.25)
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
