#!/usr/bin/env python3
"""Generate synthetic cycle-status-export fixtures with the PRODUCER's own exporter.

Purpose: tests/fixtures/cycle-status-export-producer*.json for the read-only
goal-cycle status consumer (public/read-only-cycle-status-consumer, review
round 1, finding 15; 2026-11-30). A fixture built by the producer catches
contract drift (warning forms, the stage-0 closure goal) that hand-built
fixtures cannot.
Inputs: none from the operator. Every runtime input (config, heartbeat, STOP,
ledgers, status ticks, archived stage-1 scopes) is synthetic, written below
--work-dir in a temporary directory that is removed afterwards. The fleet
manifest is synthetic too: reserved example names (alphamech ... iotamech,
example-org/...) built from the packaged manifest's capability catalogue.
Outputs: three canonical JSON documents in --out-dir, each validated by the
producer's validate_document: cycle-status-export-producer.json (nine
requested keys, eight supervised targets),
cycle-status-export-producer-no-rows.json (a requested key nothing supervises,
hence no_rows_selected) and, added 2026-12-01 for issue #142 (PR #131),
cycle-status-export-producer-idle-holds.json (the same rows plus kappamech,
closure-held at add_records, and lambdamech, held by the supervisor at
record_review; read by probe_cycle_issue_backlog_widening.py), and for issue
#143 cycle-status-export-producer-later-900s.json and
cycle-status-export-producer-later-1800s.json (the base runtime exported 11
min later at the default 900 s bound and with --max-age-seconds 1800). The
first two are unchanged by these additions. Prints the producer's exit code
for each.
Run it read-only inside the producer checkout's own environment, without
bytecode, for example:
  cd <claw checkout> && uv run --frozen --extra dev python -B <this file> \
      --out-dir <xmechbay>/tests/fixtures --work-dir <xmechbay>/.local/cycle-fixture-gen
It writes nothing into the producer checkout.
"""

import argparse
import copy
import hashlib
import json
import tempfile
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import kg_microbe_progress as progress
from kg_microbe_fleet import FleetManifest, load_fleet_manifest
from kg_microbe_progress import cycle_status as cs
from kg_microbe_workflows import PARENT_PATH, load_document

NOW = "2026-11-30T05:10:00+00:00"
LATER = "2026-11-30T05:21:00+00:00"  # SEEN is then 16 min old: past the producer's default 900 s, within 1800 s
SEEN = "2026-11-30T05:05:00+00:00"
TICK = "2026-11-30T05:05:30+00:00"
OLD = "2026-11-30T03:00:00+00:00"
FROZEN = "2026-11-30T04:00:00Z"
RUN_ID = "example-run-one"
NAMES = ("AlphaMech", "BetaMech", "GammaMech", "DeltaMech", "EpsilonMech", "ZetaMech", "EtaMech",
         "ThetaMech", "IotaMech", "KappaMech", "LambdaMech")
KEYS = tuple(name.lower() for name in NAMES)
# The two original documents request and supervise only these nine keys, so they are unchanged by the two added
# for the idle-holds document (issue #142, 2026-12-01).
BASE_KEYS = KEYS[:9]
HOLD_KEYS = KEYS[9:]
LIMITS = {"alphamech": 3, "deltamech": 2}


def synthetic_manifest():
    """The packaged manifest's catalogue with reserved example Mechs only (no real member)."""
    packaged = load_fleet_manifest()
    template = packaged.get(packaged.keys[0])
    mechs = {}
    for name, key in zip(NAMES, KEYS):
        mechs[key] = replace(template, key=key, display_name=name, github=f"example-org/{name}",
                             environment_variable=f"{key.upper()}_ROOT", open_pr_limit=LIMITS.get(key), tags=())
    return FleetManifest(mechs, packaged.capability_catalogue, packaged.vendored_governance, packaged.source)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value))


def github(key):
    return f"example-org/{NAMES[KEYS.index(key)]}"


def effective(key):
    parent = load_document(PARENT_PATH.read_bytes())
    return {
        "parent_id": parent["id"], "parent_version": parent["version"],
        "parent_sha256": "1" * 64, "profile_sha256": "2" * 64, "schema_sha256": "3" * 64,
        "parent_repository": "example-org/example-claw", "parent_revision": "a" * 40,
        "profile_id": f"{key}-workflow", "profile_version": "1.0.0", "repository_key": key,
        "github_repository": github(key), "adaptation_skill": ".claude/skills/local/SKILL.md",
        "stages": [{"stage": item["stage"], "key": item["key"], "goal_text": item["goal_text"],
                    "skill_paths": [".claude/skills/local/SKILL.md"], "applicability": "enabled",
                    "required_outputs": item["required_outputs"]} for item in parent["stages"]],
        "sources": [{"path": f"profiles/{key}/{kind}.yaml", "sha256": digit * 64, "kind": kind}
                    for kind, digit in (("parent", "1"), ("profile", "2"), ("schema", "3"))],
        "closure_policy": copy.deepcopy(parent["closure_policy"]),
    }


def ledger(root, key, *, stage, phase="waiting", observed=SEEN, completed=(), **extra):
    pinned = effective(key)
    value = {
        "schema_version": 2, "run_id": RUN_ID, "repository_key": key, "cycle": 1, "stage": stage,
        "created_at": "2026-11-29T00:00:00+00:00", "last_observed_at": observed,
        "completed_stages": list(completed), "phase": phase, "blocked_reason": "synthetic reason",
        "awaiting_goal": False, "baseline_head": "b" * 40,
        "workflow": {"sha256": progress.digest(pinned), "effective": pinned},
        "cycle_versions": {"1": "2.1.0"}, "parent_version": "2.1.0",
    }
    value.update(extra)
    write(root / key / "ledger.json", value)


def durability(at=SEEN):
    return {"schema_version": "1.0.0", "observed_at": at, "status": "healthy", "alert": False, "complete": True,
            "repository_count": 1, "unpushed_commits": 0, "at_risk_files": 0, "overdue_files": 0}


def tick(root, key, *, phase="waiting", updated=TICK, blocker=None, stage=2):
    decision = {"phase": phase, "reason": "synthetic decision"}
    if blocker is not None:
        decision["blocker"] = blocker
    write(root / key / "status.json", {
        "run_id": RUN_ID, "repository_key": key, "cycle": 1, "stage": stage, "phase": phase,
        "decision": decision, "updated_at": updated, "session_durability": durability()})


def issue_scope(key, count=2):
    issues = [{"number": n, "title": f"Example issue {n}", "labels": ["severity:low"],
               "updatedAt": "2026-11-29T00:00:00Z"} for n in range(1, count + 1)]
    snapshot = {"repository": github(key), "frozen_at": FROZEN, "issues": issues, "complete": True,
                "total_count": count, "pages": 1}
    content = json.dumps(snapshot, sort_keys=True, indent=2) + "\n"
    return {"sha256": hashlib.sha256(content.encode()).hexdigest(), "content": content, "frozen_at": FROZEN,
            "issues": issues}


def pr_scope(key, *, limit, drafts=(False, True)):
    rows = [{"number": i + 1, "title": f"Example change {i + 1}", "updatedAt": "2026-11-29T00:00:00Z",
             "is_draft": draft, "head_sha": "c" * 40, "base_sha": "d" * 40, "head_branch": "example-branch",
             "base_branch": "main", "checks_state": "unknown", "mergeability": "unknown", "failing_checks": [],
             "checks_complete": False, "check_count": 0} for i, draft in enumerate(drafts)]
    snapshot = {"repository": github(key), "frozen_at": FROZEN, "complete": True, "total_count": len(rows),
                "pages": 1, "open_non_draft_limit": limit, "limit_source": "manifest", "prs": rows}
    content = json.dumps(snapshot, indent=2, sort_keys=True) + "\n"
    return {"sha256": hashlib.sha256(content.encode()).hexdigest(), "content": content, "frozen_at": FROZEN,
            "prs": rows, "open_non_draft_limit": limit, "limit_source": "manifest"}


def closure(stage, *, stage_key=None, groups=None):
    record = {"stage": stage, "cycle": 1, "receipt_sha256": "0" * 64, "goal_identity": {},
              "verification": {"verified_at": SEEN, "status": "merged", "head_sha": "e" * 40, "pr_number": 7,
                               "merge_commit_sha": "f" * 40, "merged_at": SEEN},
              "completion_authority": "verified_receipt", "parent_version": "2.1.0", "workflow_sha256": "9" * 64}
    if stage_key is not None:
        record["stage_key"] = stage_key
    if groups is not None:
        budget = {"limit_seconds": 14400, "selected_group_ids": [f"G-{n}" for n in range(groups)],
                  "work_intervals": [], "critical_high_completed_at": "2026-11-29T09:00:00Z",
                  "started_at": "2026-11-29T10:00:00Z", "ended_at": "2026-11-29T12:30:00Z"}
        record["goal_evidence_snapshot"] = {"outcome": "completed", "issue_triage": {"budget": budget}}
    return record


def runtime(base, holds=False):
    """The synthetic runtime; with holds, also kappamech and lambdamech for the idle-holds document (#142)."""
    root = base / RUN_ID
    supervised = [key for key in (KEYS if holds else BASE_KEYS) if key != "zetamech"]
    write(root / "config.json", {"run_id": RUN_ID, "targets": [
        {"repository_key": key, "github_repository": github(key)} for key in supervised]})
    write(root / "heartbeat.json", {"pid": 1, "updated_at": SEEN, "running": True})
    triage = closure(1, stage_key="open_issue_triage", groups=2)
    archive = "cycles/cycle-000001"
    # alphamech: add_records after a verified, budgeted stage-1 closure with archived scopes: discovery allowed
    ledger(root, "alphamech", stage=2, completed=[triage])
    write(root / "alphamech" / archive / "issue-scope.json", issue_scope("alphamech"))
    write(root / "alphamech" / archive / "pr-scope.json", pr_scope("alphamech", limit=3))
    tick(root, "alphamech")
    # betamech: stage 1 after a verified closure of adopted work at stage 0 (closure goal stage 0)
    ledger(root, "betamech", stage=1, completed=[closure(0)], issue_scope=issue_scope("betamech"),
           pr_scope=pr_scope("betamech", limit=25))
    tick(root, "betamech", stage=1)
    # gammamech: add_records, but the latest supervisor tick is in an unrecognized phase with an unknown blocker
    ledger(root, "gammamech", stage=2, completed=[triage])
    tick(root, "gammamech", phase="synthetic-unrecognized-phase", blocker="synthetic-unrecognized-blocker")
    # deltamech: add_records with no verified stage-1 closure in this cycle (budget no_verified_closure)
    ledger(root, "deltamech", stage=2)
    tick(root, "deltamech")
    # epsilonmech: add_records, last observed two hours before the export (stale at the producer's bound)
    ledger(root, "epsilonmech", stage=2, completed=[triage], observed=OLD)
    # etamech: supervised target without a ledger (not_initialized)
    # thetamech: add_records held by the supervisor (a held phase)
    ledger(root, "thetamech", stage=2, completed=[triage], phase="blocked")
    tick(root, "thetamech", phase="blocked")
    # iotamech: stage 0, closing adopted work before stage 1 (no stage key yet)
    ledger(root, "iotamech", stage=0)
    tick(root, "iotamech", stage=0)
    if holds:
        # kappamech: add_records after a verified, budgeted stage-1 closure with archived scopes, but its session
        # durability observation is older than the producer's 900 s bound: every local closure step of that
        # predecessor's closure is unknown (host_unobserved), so closure obligations hold the goal
        ledger(root, "kappamech", stage=2, completed=[triage])
        write(root / "kappamech" / archive / "issue-scope.json", issue_scope("kappamech"))
        write(root / "kappamech" / archive / "pr-scope.json", pr_scope("kappamech", limit=3))
        write(root / "kappamech" / "status.json", {
            "run_id": RUN_ID, "repository_key": "kappamech", "cycle": 1, "stage": 2, "phase": "waiting",
            "decision": {"phase": "waiting", "reason": "synthetic decision"}, "updated_at": TICK,
            "session_durability": durability(at=OLD)})
        # lambdamech: record_review (stage 5) after verified closures of stages 1-4, held by the supervisor
        later = [closure(n, stage_key=key) for n, key in ((2, "add_records"), (3, "causal_graphs"),
                                                          (4, "protein_examples"))]
        ledger(root, "lambdamech", stage=5, completed=[triage] + later, phase="blocked")
        tick(root, "lambdamech", phase="blocked", stage=5)
    return root


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    args = parser.parse_args()
    manifest = synthetic_manifest()
    now = datetime.fromisoformat(NOW)
    later = datetime.fromisoformat(LATER)
    args.work_dir.mkdir(parents=True, exist_ok=True)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.work_dir.resolve()) as tmp:
        root = runtime(Path(tmp).resolve() / "base")
        holds = runtime(Path(tmp).resolve() / "holds", holds=True)
        documents = {
            "cycle-status-export-producer.json": cs.build_export([root], manifest=manifest, now=now,
                                                                 repository_keys=list(BASE_KEYS)),
            "cycle-status-export-producer-no-rows.json": cs.build_export([root], manifest=manifest, now=now,
                                                                         repository_keys=["zetamech"]),
            # #142: the base document's rows plus two Mechs for idle gated hand-backs (a closure hold at add_records,
            # a supervisor hold at record_review); read by scripts/adhoc/probe_cycle_issue_backlog_widening.py
            "cycle-status-export-producer-idle-holds.json": cs.build_export([holds], manifest=manifest, now=now,
                                                                            repository_keys=list(KEYS)),
            # #143: the base runtime exported again 11 min later, when alphamech's observation is 16 min old, at the
            # producer's default bound (900 s: stale, a new state_revision) and with --max-age-seconds 1800 (not stale)
            "cycle-status-export-producer-later-900s.json": cs.build_export(
                [root], manifest=manifest, now=later, repository_keys=list(BASE_KEYS)),
            "cycle-status-export-producer-later-1800s.json": cs.build_export(
                [root], manifest=manifest, now=later, repository_keys=list(BASE_KEYS), max_age_seconds=1800),
        }
    for name, (document, code) in documents.items():
        cs.validate_document(document)
        raw = cs.canonical_bytes(document)
        if b"/" + b"Users/" in raw or b"/" + b"home/" in raw or tmp.encode() in raw:
            raise SystemExit(f"{name}: a path leaked into the export")
        (args.out_dir / name).write_bytes(raw)
        print(f"{name}: producer exit {code}, {len(document['repositories'])} rows, warnings {document['warnings']}")


if __name__ == "__main__":
    main()
