"""2026-12-27. P0–P2 overnight review. Read production launchd logs and
receipts since activation. Print aggregate JSON. Optional --audit reads
Drive using the existing pinned verifier and lock. No transfer or job edits.
"""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import plistlib
from statistics import median
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rollout_literature_service as rollout
from trial_drive_checkpoint import check, sha
from verify_drive_trial import verify_snapshots


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def end(event):
    return datetime.fromisoformat(
        event["finished_at"].replace("Z", "+00:00")
    ).timestamp()


def distribution(values):
    data = sorted(values)
    if not data:
        return {}
    return dict(
        min=data[0],
        median=round(median(data), 3),
        p95=data[math.ceil(len(data) * 0.95) - 1],
        max=data[-1],
    )


def count(rows):
    return dict(
        runs=len(rows),
        failed=sum(r["status"] == "failed" for r in rows),
        no_publication=sum(not r["added_to_manifest"] for r in rows),
        added=sum(r["added_to_manifest"] for r in rows),
        imported=sum(r["imported"] for r in rows),
    )


def summarize(rows, start, stop):
    hours = (stop - start) / 3600
    totals = count(rows)
    snapshots = [r for r in rows if "published_records" in r]
    check(hours > 0, "Invalid observation window")
    first, last = (snapshots[0], snapshots[-1]) if snapshots else ({}, {})
    # A failed head readback can leave the previous receipt one checkpoint
    # behind. Count only the exact intended manifest verified on the next run.
    gaps = recovered = 0
    for a, b in zip(snapshots, snapshots[1:]):
        changed = a["manifest_sha256"] != b["starting_manifest_sha256"]
        delta = b["starting_published_records"] - a["published_records"]
        if not changed and not delta:
            continue
        if (
            changed
            and a["status"] == "failed"
            and a.get("phase") == "publish"
            and a["added_to_manifest"] == 0
            and a.get("intended_manifest_sha256") == b["starting_manifest_sha256"]
            and 0 < delta == b.get("recovered")
        ):
            recovered += delta
        else:
            gaps += 1
    inconsistent = sum(
        r["starting_published_records"] + r["added_to_manifest"]
        != r["published_records"]
        for r in snapshots
    )
    hourly = []
    for i in range(math.ceil(hours)):
        left = start + 3600 * i
        right = min(stop, left + 3600)
        hourly.append(
            dict(
                hour=i + 1,
                minutes=round((right - left) / 60, 2),
                **count([r for r in rows if left < end(r) <= right]),
            )
        )
    failures = Counter(
        (r.get("phase"), r.get("reason"), r.get("detail"))
        for r in rows
        if r["status"] == "failed"
    )
    times = {}
    for row in rows:
        for name, values in row["timings"].items():
            times.setdefault(name, []).extend(values)
    return dict(
        start=iso(start),
        through=iso(stop),
        hours=round(hours, 4),
        totals=totals,
        per_hour={k: round(totals[k] / hours, 2) for k in ("added", "imported")},
        intervals=hourly,
        last_snapshot=last.get("finished_at"),
        published=[
            first.get("starting_published_records"),
            last.get("published_records"),
        ],
        incoming=[
            first.get("starting_incoming_records"),
            last.get("remaining_incoming_records"),
        ],
        outgoing=[
            first.get("starting_publication_records"),
            last.get("remaining_publication_records"),
        ],
        manifest_discontinuities=gaps,
        inconsistent_counts=inconsistent,
        recovered=sum(r.get("recovered", 0) for r in rows),
        recovered_in_window=recovered,
        failures=[
            dict(phase=p, reason=r, detail=d, count=n)
            for (p, r, d), n in failures.items()
        ],
        requested=sum(r["requested"] for r in rows),
        peak_queue=max((r["queue_depth"] for r in rows), default=None),
        seconds={
            field: distribution(r[field] for r in rows if field in r)
            for field in (
                "local_seconds",
                "elapsed_seconds",
                "budget_remaining",
                "lock_wait_seconds",
            )
        },
        seconds_since_receipt=round(stop - end(rows[-1]), 3) if rows else None,
        longest_gap_between_runs_seconds=round(
            max(
                [rows[0]["start"] - start]
                + [b["start"] - end(a) for a, b in zip(rows, rows[1:])]
            ),
            3,
        )
        if rows
        else None,
        calls={k: distribution(v) for k, v in times.items()},
    )


def audit(first, last, runtime=None):
    driver, config = runtime or rollout.checked_runtime()
    event = dict(
        last,
        starting_manifest_sha256=first["starting_manifest_sha256"],
        starting_published_records=first["starting_published_records"],
    )
    change = last["published_records"] - first["starting_published_records"]
    check(change > 0, "No progress to verify")
    return verify_snapshots(driver, config, {"window": event}, {"window": change})


def observe(hours, remote, upgrade=None):
    root = rollout.ROOT
    active = rollout.read(root / "activation.json")
    if upgrade is None:
        job = rollout.live_job()
        client = rollout.launcher()
        baseline = rollout.baseline()
    else:
        upgrade.check_journal()
        upgrade.candidate()
        check(root == upgrade.root and active["backup"] == upgrade.suffix,
              "Unexpected upgrade attempt")
        job, client, baseline = upgrade.job, upgrade.new[0], upgrade.pins
    check(
        rollout.raw(rollout.CLI) == client
        and rollout.raw(rollout.PLIST) == plistlib.dumps(job),
        "Launcher or job changed",
    )
    for path, name in [(rollout.CLI, "cli"), (rollout.PLIST, "plist")]:
        check(
            sha(rollout.raw(path)) == active[name]
            and sha(rollout.raw(path.with_name(path.name + active["backup"])))
            == baseline[name],
            "Unexpected installed file or backup",
        )
    lines = rollout.inspect(job, idle=remote)
    start = active["time"]
    now = time.time()
    stop = min(now, start + hours * 3600)
    state = (
        Path(rollout.read(root / "drive.json")["root"])
        / ".drive-transfer"
        / "service-v1"
    )
    logs = []
    other = 0
    for name in ("stdout.log", "stderr.log"):
        for line in (root / "live" / name).read_bytes().splitlines():
            try:
                record = json.loads(line)
                if start <= record["start"] and end(record) <= stop:
                    logs.append(record)
            except (ValueError, KeyError, TypeError):
                other += 1

    def key(r):
        return r["start"], r["pid"]

    receipts = {}
    for path in (state / "runs").glob("*.json"):
        event = rollout.read(path)
        if event["start"] >= start and end(event) <= stop:
            receipts[key(event)] = event
    rows = sorted(logs, key=key)
    result = summarize(rows, start, stop)
    index = state / "index.json"
    snapshot = rollout.read(index) if index.exists() else None
    result.update(
        full_window=now >= start + hours * 3600,
        checked=iso(now),
        production_logs=len(logs),
        worker_receipts=len(receipts),
        unmatched=sum(receipts.get(key(r)) != r for r in logs),
        duplicate_logs=len(logs) - len({key(r) for r in logs}),
        other_lines=other,
        job=[
            s
            for s in lines
            if s.startswith(("runs = ", "last exit code = "))
            or s in ("state = running", "state = not running")
        ],
        index_size=len(snapshot["records"]) if snapshot else None,
        advertised=len(set().union(*snapshot["members"].values()))
        if snapshot
        else None,
        lookup_queue=len(list((state / "requests").glob("*.json"))),
        priority_queue=len(list((state / "priority").glob("*.json"))),
        open_intent=bool(rollout.read(state / "publishing.json"))
        if (state / "publishing.json").exists()
        else False,
    )
    if remote:
        check(
            not result["open_intent"]
            and not result["unmatched"]
            and not result["other_lines"]
            and len(receipts) == len(logs)
            and not result["duplicate_logs"],
            "Check transfer receipts first",
        )
        snapshots = [r for r in rows if "published_records" in r]
        added = result["totals"]["added"]
        change = (
            snapshots[-1]["published_records"]
            - snapshots[0]["starting_published_records"]
            if snapshots
            else 0
        )
        check(
            not result["manifest_discontinuities"]
            and not result["inconsistent_counts"]
            and added + result["recovered_in_window"] == change
            and all(
                (r["manifest_sha256"] != r["starting_manifest_sha256"])
                == (r["added_to_manifest"] > 0)
                for r in snapshots
            ),
            "Manifest or publication count discrepancy",
        )
        if (
            snapshots
            and snapshots[-1]["published_records"]
            > snapshots[0]["starting_published_records"]
        ):
            if upgrade is None:
                result["audit"] = audit(snapshots[0], snapshots[-1])
            else:
                result["audit"] = audit(snapshots[0], snapshots[-1],
                                        (upgrade.driver, upgrade.validated))
        else:
            result["audit"] = {"status": "no_publication_to_verify"}
    return result


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=float, default=8)
    parser.add_argument("--audit", action="store_true")
    parser.add_argument("--attempt", default="default")
    parser.add_argument("--upgrade-pins", type=Path)
    opts = parser.parse_args()
    if not 0 < opts.hours <= 168:
        parser.error("Invalid window")
    rollout.select_attempt(opts.attempt)
    upgrade = None
    if opts.upgrade_pins:
        from upgrade_literature_service import Upgrade
        upgrade = Upgrade(opts.upgrade_pins.absolute(), opts.attempt, recovery=True)
    print(json.dumps(observe(opts.hours, opts.audit, upgrade), indent=2))
