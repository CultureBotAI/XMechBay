#!/usr/bin/env python3
"""Probe: does an active goal-cycle export widen any of a claw's work (issues #132, #142)?

Purpose: end-to-end evidence for PR #131, fix round 2 (issue #132), 2026-12-01, extended
the same day by the fix round for issue #142 (idle Mechs). It replays the re-review's N1
scenario through the CLI (observe and plan, with and without the producer-generated
export) and widens it to every finding the stewardship claw gets for the gated Mechs.
The Mechs are ThetaMech (supervisor hold), AlphaMech (open-PR limit reached), GammaMech
(unrecognized latest tick), DeltaMech (Stage-1 evidence missing: the lane cap alone, no
gate that forbids new work), and two idle Mechs (#142): KappaMech (closure obligations
hold the goal at add_records) and LambdaMech (supervisor hold at record_review). Each
Mech has a large open-issue backlog, a stale draft and a large watched path on claw-b's
host; the first four also have a stalled or paused goal, the last two no working session.
Inputs: examples/fleet-ops.json, fleet-hosts.json and fleet-ops-resources.json, and
tests/fixtures/cycle-status-export-producer-idle-holds.json (built by the producer with
scripts/adhoc/generate_cycle_status_fixture.py), all from this checkout. Sessions are
synthetic and written by this script. --work-dir (default .local/cycle-probe-132,
git-ignored); --max-age-hours (default 48: the fixture was exported 2026-11-30 05:10 UTC).
Outputs: run directories under --work-dir. Per Mech: its gate, and each claw-b finding's
action without and with the export, marked WIDENED when the export adds a permissive
action (resolve, fix, advance, repair, resume, finish or continue a goal, or a request to
the Mech's session) that was not there without it. It also prints the brief's
triage-only rule lines.
Exit 1 if anything widens under a gate that forbids new work, 2 if the export is not usable.
A widening under the lane cap alone is reported, but is an owner question and does not fail.
Run from the checkout root with the interpreter under test (for example /usr/bin/python3).
"""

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
PERMISSIVE = ("Triage and resolve", "Fix or close", "Advance, split", "repair with verified facts",
              "Propose resume or close", "Ask the owning session", "finish and verify", "Propose or continue")


def pr(number: int, draft: bool, updated: str) -> dict:
    return {"number": number, "title": f"Example change {number}", "draft": draft, "mergeable": "MERGEABLE",
            "checks": "PENDING", "review": None, "updated_at": updated, "head_sha": f"{number:040x}"}


def write_inputs(work: Path, max_age: float) -> tuple:
    cfg = json.loads((ROOT / "examples/fleet-ops.json").read_text())
    cfg.pop("cycle_status_json", None)
    cfg["fleet_status_config"] = str(ROOT / "examples/fleet-hosts.json")
    cfg["repos"] = {m: f"example-org/{m}" for m in MECHS}
    cfg["cycle_gated_mechs"] = list(MECHS)
    cfg["mech_owner"] = {}
    cfg["thresholds"].update(discover_ignores_issue_backlog=True, cycle_status_max_age_hours=max_age)
    cfg["claws"]["claw-a"].update(roles=["discovery_supervisor"], mechs=[], cohort_mechs=list(MECHS))
    cfg["claws"]["claw-b"].update(roles=["stewardship_supervisor", "cycle_supervisor"], mechs=["*"])
    stale = pr(9, True, "2026-10-01T00:00:00Z")
    issues = {m: {"repo": f"example-org/{m}", "open_issues": 160, "open_prs": 1, "prs": [stale]} for m in MECHS}
    issues["AlphaMech"].update(open_prs=4, prs=[pr(n, False, "2026-11-29T00:00:00Z") for n in (1, 2, 3)] + [stale])
    host = {"key": "laptop-b", "reachable": True, "errors": [], "health": {"status": "ok", "process_status": "ok"}}
    sessions = [{"host_key": "laptop-b", "role": "mech", "project_label": m, "repo_label": m, "status": GOALS[m],
                 "target_short": f"T{n}/1", "tmux_session": None, "tmux_window": None, "tty": "ttys001", "pid": 1,
                 "agent": "codex"} for n, m in enumerate(MECHS, 1)]
    payload = {"mode": "live", "generated_at": "2026-12-01T00:00:00+00:00", "hosts": [host, dict(host, key="laptop-a")],
               "canonical_mechs": list(MECHS), "sessions": sessions}
    probe = json.loads((ROOT / "examples/fleet-ops-resources.json").read_text())["workstation-local"]
    probe["watched"] = [{"path": f"~/work/{m}/.temp", "exists": True, "gib": 150.0 + n} for n, m in enumerate(MECHS)]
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


def claw_b(findings: list, mech: str) -> dict:
    return {f["title"]: f["action"] for f in findings if f["owner"] == {"kind": "claw", "key": "claw-b"}
            and f.get("mech") == mech}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--work-dir", type=Path, default=ROOT / ".local/cycle-probe-132")
    parser.add_argument("--max-age-hours", type=float, default=48)
    args = parser.parse_args()
    work = args.work_dir.resolve()
    work.mkdir(parents=True, exist_ok=True)
    paths = write_inputs(work, args.max_age_hours)
    without, _, brief_without = run(paths, work / "run-without", export=False)
    with_export, gates, brief_with = run(paths, work / "run-with", export=True)
    failed = False
    for mech in MECHS:
        gate = gates.get(mech) or {}
        forbids = gate.get("new_work") is False
        print(f"{mech}: {gate.get('routing')} ({'gate forbids new work' if forbids else 'lane cap alone'})")
        before, after = claw_b(without, mech), claw_b(with_export, mech)
        before_text = " ".join(before.values())
        for title in sorted(set(before) | set(after)):
            added = [p for p in PERMISSIVE if p in after.get(title, "") and p not in before_text]
            label = "WIDENED" if added else "not widened"
            failed = failed or (bool(added) and forbids)
            print(f"  {label}: {title}\n    without: {before.get(title, '(none)')}\n    with:    {after.get(title, '(none)')}")
    for label, brief in (("without", brief_without), ("with", brief_with)):
        rules = [line[:160] for line in brief.splitlines()
                 if "riage-only" in line and line.startswith("- ") and not line.startswith("- [")]
        print(f"triage-only rule lines {label} the export: {rules or ['(none)']}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
