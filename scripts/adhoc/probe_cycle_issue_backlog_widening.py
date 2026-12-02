#!/usr/bin/env python3
"""Probe: does an active goal-cycle export widen or move any of a claw's work (issues #132, #139, #142, #145, #147)?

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
Outputs: run directories under --work-dir, one subdirectory per layout (and sweep/ for
the sweep's temporary exports). Per Mech: its
gate, and each claw-owned finding's owner and action without and with the export,
marked WIDENED when the export adds to claw-b a permissive action (resolve, fix,
advance, repair, resume, finish or continue a goal, or a request to the Mech's session)
that claw-b did not have without it, and MOVED when the export gives a finding to
another owner than without it, unless it is a hand-back whose writer_claw is the owner
without the export. A finding that only the export adds is listed as such. It also
prints claw-b's brief's triage-only rule lines.
Sweep (#147, 2026-12-02; five reviews in a row each found one more layout that the
hand-picked layouts above missed): in-process, with the synthetic helpers of
tests/test_fleet_ops.py, one Mech (AlphaMech) per cell, every combination of
- the writer without the export: none, a discovery-only claw, or a discovery and cycle
  supervisor (cohort scope, on laptop-a);
- one catch-all stewardship claw (laptop-a), or two on different hosts (laptop-a,
  laptop-b), with the Mech's session on either host;
- every gate: none (discovery allowed); the lane cap alone at Stage 1 first, with
  Stage-1 evidence missing, and at a later stage; closure hold; supervisor hold;
  unrecognized tick; open-PR limit reached at add_records and at record_review; the
  limit unresolved; the #136 freshness pause (discovery paused, lane kept);
- every activity state: idle, stalled, paused, absent, busy.
Each cell has a large issue backlog, a stale draft and a large watched path on the Mech's
host. W is the owner that the routing without the export gives the Mech's stale draft,
its non-discovery writer work (checked to be the only owner of such work, issue triage
aside). A finding of the Mech with the export passes when its owner is a user:* owner,
its owner without the export, or W for a hand-back, for an idle stage action that
replaces the discovery the Mech has without the export, or for a finding that only the
export raises. The idle case relaxes "the same owner as without the export" on purpose:
without the export the idle finding is discovery work, which a discovery-only writer
may own; with it the finding is stage work, whose owner without the export is W.
Anything else is MOVED, except two listed exceptions that are printed with their cells
but do not fail the probe: #148 (no writer without the export, lane cap alone: the idle
stage action goes to the capped steward-lane claw) and #149 (the open-PR limit warning
goes to the capped steward-lane claw). Each cell is also checked to have its gate and
activity state, one W and no configuration warning. A cycle-blocked row is not swept:
it keeps no writer, and its watched path goes to the host's maintenance owner. At
40c4e17 the sweep flags 9 findings, all in the #147 cells (a discovery-only writer, two
stewardship claws, the Mech idle on laptop-b: 3 stage actions under the lane cap alone,
6 hand-backs under gates that forbid new work), and with the fix none.
Exit 1 if anything is WIDENED or MOVED (under a gate that forbids new work or under the
lane cap alone, in the layouts or the sweep) or a sweep cell fails its checks, 2 if the
export is not usable. --sweep-only skips the CLI layouts; --verbose prints every finding
the sweep checks.
Run from the checkout root with the interpreter under test (for example /usr/bin/python3).
"""

from __future__ import annotations

import argparse
from collections import Counter
import copy
from datetime import timedelta
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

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

# ---------------------------------------------------------------------------------------------- the sweep (#147)
SWEEP_MECH = "AlphaMech"
SWEEP_WRITERS = (("no writer", None), ("discovery-only writer", ["discovery_supervisor"]),
                 ("discovery+cycle writer", ["discovery_supervisor", "cycle_supervisor"]))
SWEEP_STEWARDS = (("one stewardship catch-all", ("laptop-a",)),
                  ("two stewardship catch-alls", ("laptop-a", "laptop-b")))
SWEEP_MECH_HOSTS = ("laptop-a", "laptop-b")
SWEEP_STATES = (("idle", "idle"), ("stalled", "Goal stalled"), ("paused", "Goal paused"), ("absent", None),
                ("busy", "Working"))
CAP_ALONE = ("cap alone: Stage 1 first", "cap alone: Stage-1 evidence missing", "cap alone: later stage")
LIMIT_TITLE = "open non-draft PRs at or above the canonical open-PR limit"
DISCOVERY_ACTION = "Run bounded source discovery"


def load_tests():
    spec = importlib.util.spec_from_file_location("probe_test_fleet_ops", ROOT / "tests" / "test_fleet_ops.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sweep_gates(T) -> list:
    """(name, row builder, expected (discovery, new_work) in the gate, open-PR limit reached)."""
    at = T.cycle_stamp(T.CYCLE_NOW - timedelta(minutes=1))
    closure_hold = T.cycle_obligations(local={"session_durability": ("unknown", "host_unobserved")})
    return [
        ("none (discovery allowed)", lambda m: T.cycle_row(m), (True, True), False),
        ("cap alone: Stage 1 first", lambda m: T.cycle_row(m, "open_issue_triage"), (False, True), False),
        ("cap alone: Stage-1 evidence missing", lambda m: T.cycle_row(m, budget="no_verified_closure"), (False, True),
         False),
        ("cap alone: later stage", lambda m: T.cycle_row(m, "record_review"), (False, True), False),
        ("closure hold", lambda m: T.cycle_row(m, obligations=closure_hold), (False, False), False),
        ("supervisor hold", lambda m: T.cycle_row(m, "record_review", phase="blocked", hold_reasons=("held_phase",)),
         (False, False), False),
        ("unknown tick", lambda m: T.cycle_row(m, tick={"phase": "unknown", "blocker": None, "observed_at": at}),
         (False, False), False),
        ("PR limit reached at add_records", lambda m: T.cycle_row(m, limit=3), (False, False), True),
        ("PR limit reached at record_review", lambda m: T.cycle_row(m, "record_review", limit=3), (False, False), True),
        ("PR limit unresolved", lambda m: T.cycle_row(m, limit=None, limit_source="invalid_frozen_scope"), (False, False),
         False),
        ("discovery paused (#136 freshness)", lambda m: T.cycle_row(m, age=timedelta(minutes=45)), (False, True),
         False),
    ]


def sweep_cell(T, work: Path, writer_roles, steward_hosts, mech_host: str, row, state_status, limit: bool) -> tuple:
    """One Mech in one layout, gate and activity state: (findings without, findings with the export, gate view)."""
    OPS, m = T.OPS, SWEEP_MECH
    base = {"repo": "sample-claw"}
    claws = {}
    if writer_roles:
        claws["writer"] = dict(base, host="laptop-a", tmux_session="example-writer", roles=list(writer_roles), mechs=[],
                               cohort_mechs=[m], brief_dir="~/agent-work/claw/fleet-ops/writer")
    for host in steward_hosts:
        key = "stew-" + host[-1]
        claws[key] = dict(base, host=host, tmux_session="example-" + key, roles=["stewardship_supervisor"], mechs=["*"],
                          brief_dir="~/agent-work/claw/fleet-ops/" + key)
    sessions = [T.session(claw["host"], "claw", "sample-claw", "idle", repo="sample-claw", target=f"%{n}",
                          tmux=claw["tmux_session"], window=claw["tmux_session"])
                for n, (key, claw) in enumerate(sorted(claws.items()), 1)]
    if state_status is not None:
        sessions.append(T.session(mech_host, "mech", m, state_status, target="T9/1"))
    hosts = ("laptop-a", "laptop-b")
    payload = {"mode": "live", "generated_at": "2026-11-30T11:55:00+00:00",
               "hosts": [{"key": h, "reachable": True, "errors": [], "health": {"status": "ok", "process_status": "ok"}}
                         for h in hosts],
               "canonical_mechs": [m], "sessions": sessions}
    stale = T.cycle_pr(9, draft=True, updated_at="2026-10-01T00:00:00Z")
    issues = T.cycle_issues((m,))
    issues[m].update(open_issues=160, open_prs=1, prs=[stale])
    if limit:
        issues[m].update(open_prs=4, prs=[T.cycle_pr(1), T.cycle_pr(2), T.cycle_pr(3), stale])
    resources = {h: T.healthy_host() for h in hosts}
    resources[mech_host] = T.healthy_host(watched=[{"path": f"~/work/{m}/.temp", "exists": True, "gib": 150.0}])
    thresholds = dict(json.loads((ROOT / "examples/fleet-ops.json").read_text())["thresholds"],
                      discover_ignores_issue_backlog=True)
    out = []
    for export in (False, True):
        cfg = T.cycle_config(claws=copy.deepcopy(claws), thresholds=thresholds)
        view = None
        if export:
            with tempfile.TemporaryDirectory(dir=work) as tmp:
                path = Path(tmp) / "cycle-status.json"
                path.write_text(json.dumps(T.cycle_export([row])))
                state = OPS.read_cycle_status({"path": path, "error": None}, cfg, now=T.CYCLE_NOW)
            cfg["_cycle"] = OPS.build_cycle_view(state, cfg, OPS.known_mech_names(payload, issues), issues)
            if not cfg["_cycle"].get("valid"):
                raise SystemExit(f"sweep: the export is not usable: {cfg['_cycle'].get('error')}")
            view = cfg["_cycle"]["mechs"].get(m)
        out.append(OPS.analyze(copy.deepcopy(payload), copy.deepcopy(resources), copy.deepcopy(issues), cfg))
        out.append(view)
    return out[0], out[2], out[3]


def label(o: dict) -> str:
    return f"{o['kind']}:{o['key']}"


def capped_steward(steward_hosts, mech_host: str | None) -> str:
    """The steward-lane claw that the capped routing picks: the stewardship catch-all on the host of the Mech's session,
    else (another host, or no session) the first by name."""
    return "stew-" + (mech_host if mech_host in steward_hosts else steward_hosts[0])[-1]


def sweep_judge(cell: dict, without: list, with_export: list) -> tuple:
    """(results, sanity problems) for one cell; each result is (verdict, title, owner without, owner with)."""
    m = SWEEP_MECH
    before = {f["title"]: f for f in without if f.get("mech") == m}
    after = {f["title"]: f for f in with_export if f.get("mech") == m}
    problems = []
    drafts = [f for t, f in before.items() if "draft PRs untouched" in t]
    if len(drafts) != 1:
        return [], [f"{len(drafts)} stale-draft findings without the export"]
    # W: the owner that the routing without the export gives the Mech's non-discovery writer work (its stale draft)
    w = drafts[0]["owner"]
    others = {label(f["owner"]) for t, f in before.items()
              if f["owner"]["kind"] == "claw" and not f["action"].startswith(DISCOVERY_ACTION)
              and not t.startswith(f"{m}: 160 open issues")}
    if others - {label(w)}:
        owners = sorted(others | {label(w)})
        problems.append(f"non-discovery writer work without the export has more than one owner: {owners}")
    for title, f in sorted(after.items()):
        o, p = f["owner"], before.get(title)
        handback = isinstance(f.get("evidence"), dict) and f["evidence"].get("writer_claw")
        if o["kind"] == "user":
            verdict = "user owner"
        elif p is not None and p["owner"] == o:
            verdict = "same owner"
        elif handback:
            verdict = "hand-back to W" if o == w else "MOVED (hand-back to another claw than W)"
        elif p is not None and p["action"].startswith(DISCOVERY_ACTION) and not f["action"].startswith(DISCOVERY_ACTION):
            verdict = "stage work to W" if o == w else "MOVED (stage work to another claw than W)"
        elif p is None:
            verdict = "added, to W" if o == w else "MOVED (added, to another claw than W)"
        else:
            verdict = "MOVED"
        if verdict.startswith("MOVED"):
            steward = capped_steward(cell["stewards"], None if cell["state"] == "absent" else cell["mech_host"])
            if (cell["writer"] == "no writer" and cell["gate"] in CAP_ALONE and title == f"{m}: no session is working"
                    and o == {"kind": "claw", "key": steward}):
                verdict = "EXCEPTION #148"
            elif LIMIT_TITLE in title and o == {"kind": "claw", "key": steward}:
                verdict = "EXCEPTION #149"
        yield_owner = label(p["owner"]) if p is not None else "(none)"
        cell.setdefault("results", []).append((verdict, title, yield_owner, label(o), label(w)))
    return cell.get("results", []), problems


def sweep(work: Path, verbose: bool) -> bool:
    T = load_tests()
    work.mkdir(parents=True, exist_ok=True)
    gates = sweep_gates(T)
    m = SWEEP_MECH
    counts, failed, cells, sanity = Counter(), [], 0, []
    exceptions = []
    layouts = [(w, roles, s, hosts, mh) for w, roles in SWEEP_WRITERS for s, hosts in SWEEP_STEWARDS
               for mh in SWEEP_MECH_HOSTS]
    for writer, roles, stewards, steward_hosts, mech_host in layouts:
        for gate, build, expected, limit in gates:
            for state, status in SWEEP_STATES:
                cells += 1
                cell = {"writer": writer, "stewards": steward_hosts, "mech_host": mech_host, "gate": gate, "state": state}
                where = f"{writer} / {stewards} / Mech on {mech_host} / {gate} / {state}"
                without, with_export, view = sweep_cell(T, work, roles, steward_hosts, mech_host, build(m), status, limit)
                got = (view or {}).get("discovery"), (view or {}).get("new_work")
                if got != expected:
                    sanity.append(f"{where}: gate is (discovery, new_work) = {got}, expected {expected}")
                titles = {f["title"] for f in without if f.get("mech") == m}
                state_titles = {"idle": f"{m}: no session is working", "stalled": f"{m} on {mech_host}: goal stalled",
                                "paused": f"{m} on {mech_host}: goal paused"}
                for name, title in state_titles.items():
                    if (title in titles) != (name == state):
                        sanity.append(f"{where}: activity finding {title!r} {'missing' if name == state else 'present'}")
                config_warnings = [f["title"] for f in without + with_export if f["owner"] == {"kind": "user", "key": "config"}]
                if config_warnings:
                    sanity.append(f"{where}: configuration warnings {config_warnings}")
                results, problems = sweep_judge(cell, without, with_export)
                sanity += [f"{where}: {p}" for p in problems]
                for verdict, title, before_owner, after_owner, w in results:
                    counts[verdict] += 1
                    line = f"  {verdict}: {where}: {title}: without [{before_owner}], with [{after_owner}], W [{w}]"
                    if verdict.startswith("MOVED"):
                        failed.append(line)
                    elif verdict.startswith("EXCEPTION"):
                        exceptions.append(line)
                    elif verbose:
                        print(line)
    print(f"== Sweep: {len(SWEEP_WRITERS) * len(SWEEP_STEWARDS) * len(SWEEP_MECH_HOSTS)} layouts x {len(gates)} gates x "
          f"{len(SWEEP_STATES)} activity states = {cells} cells; {sum(counts.values())} findings with the export checked")
    for verdict, n in sorted(counts.items()):
        print(f"  {verdict}: {n}")
    print("Listed exceptions (#148: no writer without the export, lane cap alone, idle stage action from the stewardship "
          "claw; #149: the open-PR limit warning follows the capped steward lane):")
    print("\n".join(exceptions) or "  (none)")
    print("Sanity problems:" if sanity else "Sanity: every cell has its gate and activity state, one W, no config warning")
    print("\n".join("  " + s for s in sanity))
    print("Moved findings:" if failed else "Moved findings: none")
    print("\n".join(failed))
    return bool(failed or sanity)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--work-dir", type=Path, default=ROOT / ".local/cycle-probe-132")
    parser.add_argument("--max-age-hours", type=float, default=48)
    parser.add_argument("--verbose", action="store_true", help="print every checked finding of the sweep")
    parser.add_argument("--sweep-only", action="store_true", help="skip the CLI layouts")
    args = parser.parse_args()
    work = args.work_dir.resolve()
    failed = False
    for directory, title, goals, roles_a, roles_b in ([] if args.sweep_only else LAYOUTS):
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
    failed = sweep(work / "sweep", args.verbose) or failed
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
