#!/usr/bin/env python3
"""Probe: does an active goal-cycle export widen or move any of a claw's work (issues #132, #139, #142, #145)?

Purpose: end-to-end evidence for PR #131, fix round 2 (issue #132), 2026-12-01, extended
the same day by the fix round for issue #142 (idle Mechs) and on 2026-12-02 by the fix
for issues #145 and #139 (the export never moves a Mech's work to another claw than the
routing without it; a discovery-only owner without the export gets a hand-back). It
replays the re-review's N1 scenario through the CLI (observe and plan, with and without
the producer-generated export) in two claw layouts and compares every claw-owned finding
of the gated Mechs.
Layout "discovery-only writer": claw-a is a discovery_supervisor for the six Mechs,
claw-b a stewardship and cycle supervisor for every Mech. The Mechs are ThetaMech
(supervisor hold), AlphaMech (open-PR limit reached), GammaMech (unrecognized latest
tick), DeltaMech (Stage-1 evidence missing: the lane cap alone, no gate that forbids new
work), and two idle Mechs (#142): KappaMech (closure obligations hold the goal at
add_records) and LambdaMech (supervisor hold at record_review); the first four have a
stalled or paused goal.
Layout "mixed writer" (#145): claw-a (mix) holds discovery_supervisor and
cycle_supervisor for a cohort of four idle Mechs, claw-b (stew) is a
stewardship_supervisor for every Mech: KappaMech (closure hold at add_records),
LambdaMech (supervisor hold at record_review), GammaMech (unrecognized tick) and
AlphaMech (open-PR limit reached). The producer-built fixture has no un-held row at
record_review with the limit reached, so AlphaMech's limit is at add_records here;
tests/test_fleet_ops.py covers the limit at record_review with a hand-built row.
In both layouts each Mech has a large open-issue backlog, a stale draft and a large
watched path on claw-b's host.
Inputs: examples/fleet-ops.json, fleet-hosts.json and fleet-ops-resources.json, and
tests/fixtures/cycle-status-export-producer-idle-holds.json (built by the producer with
scripts/adhoc/generate_cycle_status_fixture.py), all from this checkout. Sessions are
synthetic and written by this script. --work-dir (default .local/cycle-probe-132,
git-ignored); --max-age-hours (default 48: the fixture was exported 2026-11-30 05:10 UTC).
Outputs: run directories under --work-dir, one subdirectory per layout. Per Mech: its
gate, and each claw-owned finding's owner and action without and with the export,
marked WIDENED when the export adds to claw-b a permissive action (resolve, fix,
advance, repair, resume, finish or continue a goal, or a request to the Mech's session)
that claw-b did not have without it, and MOVED when the export gives a finding to
another owner than without it, unless it is a hand-back whose writer_claw is the owner
without the export. A finding that only the export adds is listed as such. It also
prints claw-b's brief's triage-only rule lines.
Exit 1 if anything is WIDENED or MOVED (under a gate that forbids new work or under the
lane cap alone), 2 if the export is not usable.
Run from the checkout root with the interpreter under test (for example /usr/bin/python3).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".agents/skills/fleet-ops/scripts/fleet_ops.py"
EXPORT = ROOT / "tests/fixtures/cycle-status-export-producer-idle-holds.json"
MECHS = ("ThetaMech", "AlphaMech", "GammaMech", "DeltaMech", "KappaMech", "LambdaMech")
GOALS = {"ThetaMech": "Goal stalled", "AlphaMech": "Goal paused", "GammaMech": "Goal stalled", "DeltaMech": "Goal stalled",
         "KappaMech": "idle", "LambdaMech": "idle"}
MIX = ("KappaMech", "LambdaMech", "GammaMech", "AlphaMech")
# (directory, title, Mechs and their session states, claw-a roles, claw-b roles)
LAYOUTS = (
    ("discovery-only", "discovery-only writer", GOALS, ["discovery_supervisor"],
     ["stewardship_supervisor", "cycle_supervisor"]),
    ("mixed", "mixed writer (#145)", {m: "idle" for m in MIX}, ["discovery_supervisor", "cycle_supervisor"],
     ["stewardship_supervisor"]),
)
PERMISSIVE = ("Triage and resolve", "Fix or close", "Advance, split", "repair with verified facts",
              "Propose resume or close", "Ask the owning session", "finish and verify", "Propose or continue")


def pr(number: int, draft: bool, updated: str) -> dict:
    return {"number": number, "title": f"Example change {number}", "draft": draft, "mergeable": "MERGEABLE",
            "checks": "PENDING", "review": None, "updated_at": updated, "head_sha": f"{number:040x}"}


def write_inputs(work: Path, max_age: float, goals: dict, roles_a: list, roles_b: list) -> dict:
    mechs = list(goals)
    cfg = json.loads((ROOT / "examples/fleet-ops.json").read_text())
    cfg.pop("cycle_status_json", None)
    cfg["fleet_status_config"] = str(ROOT / "examples/fleet-hosts.json")
    cfg["repos"] = {m: f"example-org/{m}" for m in mechs}
    cfg["cycle_gated_mechs"] = mechs
    cfg["mech_owner"] = {}
    cfg["thresholds"].update(discover_ignores_issue_backlog=True, cycle_status_max_age_hours=max_age)
    cfg["claws"]["claw-a"].update(roles=roles_a, mechs=[], cohort_mechs=mechs)
    cfg["claws"]["claw-b"].update(roles=roles_b, mechs=["*"])
    stale = pr(9, True, "2026-10-01T00:00:00Z")
    issues = {m: {"repo": f"example-org/{m}", "open_issues": 160, "open_prs": 1, "prs": [stale]} for m in mechs}
    issues["AlphaMech"].update(open_prs=4, prs=[pr(n, False, "2026-11-29T00:00:00Z") for n in (1, 2, 3)] + [stale])
    host = {"key": "laptop-b", "reachable": True, "errors": [], "health": {"status": "ok", "process_status": "ok"}}
    sessions = [{"host_key": "laptop-b", "role": "mech", "project_label": m, "repo_label": m, "status": goals[m],
                 "target_short": f"T{n}/1", "tmux_session": None, "tmux_window": None, "tty": "ttys001", "pid": 1,
                 "agent": "codex"} for n, m in enumerate(mechs, 1)]
    payload = {"mode": "live", "generated_at": "2026-12-01T00:00:00+00:00", "hosts": [host, dict(host, key="laptop-a")],
               "canonical_mechs": mechs, "sessions": sessions}
    probe = json.loads((ROOT / "examples/fleet-ops-resources.json").read_text())["workstation-local"]
    probe["watched"] = [{"path": f"~/work/{m}/.temp", "exists": True, "gib": 150.0 + n} for n, m in enumerate(mechs)]
    work.mkdir(parents=True, exist_ok=True)
    paths = {name: work / f"{name}.json" for name in ("config", "issues", "payload", "resources")}
    for name, data in (("config", cfg), ("issues", issues), ("payload", payload), ("resources", {"laptop-b": probe})):
        paths[name].write_text(json.dumps(data, indent=1))
    return paths


def run(paths: dict, out: Path, export: bool) -> tuple:
    if out.exists():
        shutil.rmtree(out)
    flag = ["--cycle-status-json", str(EXPORT)] if export else []
    for argv in (["observe", "--status-json", str(paths["payload"]), "--resources-json", str(paths["resources"]),
                  "--issues-json", str(paths["issues"]), *flag, "--out", str(out)], ["plan", str(out), *flag]):
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), "--config", str(paths["config"]), *argv], cwd=ROOT,
                                capture_output=True, text=True)
        if result.returncode:
            raise SystemExit(f"{argv[0]} failed (exit {result.returncode}): {result.stderr[-400:]}")
    gates = {}
    if export:
        view = json.loads((out / "cycle_status.json").read_text())
        if not view["valid"]:
            print("the export is not usable now (raise --max-age-hours)", file=sys.stderr)
            raise SystemExit(2)
        gates = view["mechs"]
    findings = json.loads((out / "findings.json").read_text())
    brief = out / "plan/briefs/claw-b.md"
    return findings, gates, brief.read_text() if brief.exists() else ""


def owned(findings: list, mech: str) -> dict:
    """The Mech's findings, by title, that a claw owns (or that went to a non-claw owner where a claw had them)."""
    return {f["title"]: f for f in findings if f.get("mech") == mech}


def who(item: dict | None) -> str:
    if item is None:
        return "(none)"
    return f"{item['owner']['kind']}:{item['owner']['key']}"


def compare(mechs: list, without: list, with_export: list, gates: dict) -> bool:
    failed = False
    for mech in mechs:
        gate = gates.get(mech) or {}
        forbids = gate.get("new_work") is False
        print(f"{mech}: {gate.get('routing')} ({'gate forbids new work' if forbids else 'lane cap alone'})")
        before, after = owned(without, mech), owned(with_export, mech)
        b_text = " ".join(f["action"] for f in before.values() if f["owner"] == {"kind": "claw", "key": "claw-b"})
        for title in sorted(set(before) | set(after)):
            prior, now = before.get(title), after.get(title)
            if not any(f is not None and f["owner"]["kind"] == "claw" for f in (prior, now)):
                continue
            labels = []
            if now is not None and now["owner"] == {"kind": "claw", "key": "claw-b"}:
                if [p for p in PERMISSIVE if p in now["action"] and p not in b_text]:
                    labels.append("WIDENED")
            if prior is not None and now is not None and now["owner"] != prior["owner"]:
                handback = (prior["owner"]["kind"] == "claw"
                            and (now.get("evidence") or {}).get("writer_claw") == prior["owner"]["key"])
                labels.append("handed back" if handback else "MOVED")
            if prior is None:
                labels.append("added by the export")
            failed = failed or "WIDENED" in labels or "MOVED" in labels
            print(f"  {', '.join(labels) or 'unchanged owner, not widened'}: {title}\n"
                  f"    without: [{who(prior)}] {prior['action'] if prior else ''}\n"
                  f"    with:    [{who(now)}] {now['action'] if now else ''}")
    return failed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--work-dir", type=Path, default=ROOT / ".local/cycle-probe-132")
    parser.add_argument("--max-age-hours", type=float, default=48)
    args = parser.parse_args()
    work = args.work_dir.resolve()
    failed = False
    for directory, title, goals, roles_a, roles_b in LAYOUTS:
        print(f"== Layout: {title}; claw-a {roles_a}, claw-b {roles_b}")
        layout = work / directory
        paths = write_inputs(layout, args.max_age_hours, goals, roles_a, roles_b)
        without, _, brief_without = run(paths, layout / "run-without", export=False)
        with_export, gates, brief_with = run(paths, layout / "run-with", export=True)
        failed = compare(list(goals), without, with_export, gates) or failed
        for label, brief in (("without", brief_without), ("with", brief_with)):
            rules = [line[:160] for line in brief.splitlines()
                     if "riage-only" in line and line.startswith("- ") and not line.startswith("- [")]
            print(f"claw-b triage-only rule lines {label} the export: {rules or ['(none)']}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
