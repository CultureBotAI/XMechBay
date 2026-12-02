#!/usr/bin/env python3
"""Compare fleet-ops observe and plan outputs of a baseline revision with the working tree.

Purpose: evidence for the read-only goal-cycle status consumer
(public/read-only-cycle-status-consumer, 2026-11-30) that, with no cycle-status
export configured, fleet-ops writes exactly what the baseline wrote.
Inputs: --rev (the baseline commit, for example the branch's base) and the
offline example fixtures (examples/fleet-snapshot.json, fleet-ops-resources.json,
fleet-ops-issues.json). Two configs are generated from examples/fleet-ops.json:
the example itself and a role-routed variant (discovery cohort plus a
stewardship/cycle claw, discover_ignores_issue_backlog true).
Outputs: run directories under --work-dir (default .local/cycle-compare, which
is git-ignored), one line per config ("identical" or "DIFFERS" with a unified
diff); exit 1 on any difference. Lines carrying the snapshot's observation time
("Sessions observed", "generated_at") are ignored because they record when the
command ran. Both versions run back to back so time-derived fixture fields agree.
Run from the checkout root with the interpreter under test (for example
/usr/bin/python3).
"""

import argparse
import difflib
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".agents/skills/fleet-ops/scripts/fleet_ops.py"
RUNNER = ("import sys; p=sys.argv[1]; src=open(sys.argv[2]).read(); sys.argv=[p]+sys.argv[3:]; "
          "g={'__name__':'__main__','__file__':p}; exec(compile(src,p,'exec'),g)")
VOLATILE = ("Sessions observed", "generated_at")


def configs(work):
    base = json.loads((ROOT / "examples/fleet-ops.json").read_text())
    base["fleet_status_config"] = str(ROOT / "examples/fleet-hosts.json")
    roles = json.loads(json.dumps(base))
    roles["claws"]["claw-a"].update(roles=["discovery_supervisor"], mechs=[], cohort_mechs=["SampleMech"])
    roles["claws"]["claw-b"]["roles"] = ["stewardship_supervisor", "cycle_supervisor"]
    roles["mech_owner"] = {}
    roles["thresholds"]["discover_ignores_issue_backlog"] = True
    out = {}
    for name, data in (("default", base), ("roles", roles)):
        path = work / f"{name}-config.json"
        path.write_text(json.dumps(data, indent=1))
        out[name] = path
    return out


def run(prefix, config, out):
    if out.exists():
        shutil.rmtree(out)
    fixtures = ["--snapshot", "examples/fleet-snapshot.json", "--resources-json", "examples/fleet-ops-resources.json",
                "--issues-json", "examples/fleet-ops-issues.json"]
    for argv in (["--config", str(config), "observe", *fixtures, "--out", str(out)],
                 ["--config", str(config), "plan", str(out)]):
        result = subprocess.run(prefix + argv, cwd=ROOT, capture_output=True, text=True)
        if result.returncode:
            raise SystemExit(f"{argv[2]} failed (exit {result.returncode}): {result.stderr[-400:]}")


def stable_lines(path):
    return [line for line in path.read_text().splitlines(keepends=True) if not any(v in line for v in VOLATILE)]


def compare(left, right):
    names = sorted({p.relative_to(left) for p in left.rglob("*") if p.is_file()}
                   | {p.relative_to(right) for p in right.rglob("*") if p.is_file()})
    diff = []
    for name in names:
        a, b = left / name, right / name
        if not a.exists() or not b.exists():
            diff.append(f"only in one tree: {name}\n")
            continue
        diff += difflib.unified_diff(stable_lines(a), stable_lines(b), f"baseline/{name}", f"worktree/{name}")
    return diff


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rev", required=True, help="baseline commit to compare against")
    parser.add_argument("--work-dir", type=Path, default=ROOT / ".local/cycle-compare")
    args = parser.parse_args()
    work = args.work_dir.resolve()
    work.mkdir(parents=True, exist_ok=True)
    source = subprocess.run(["git", "show", f"{args.rev}:{SCRIPT.relative_to(ROOT).as_posix()}"], cwd=ROOT,
                            capture_output=True, text=True, check=True).stdout
    baseline_source = work / "baseline_fleet_ops.src"
    baseline_source.write_text(source)
    baseline = [sys.executable, "-B", "-c", RUNNER, str(SCRIPT), str(baseline_source)]
    worktree = [sys.executable, "-B", str(SCRIPT)]
    failed = False
    for name, config in configs(work).items():
        out, kept = work / f"run-{name}", work / "baseline" / f"run-{name}"
        run(baseline, config, out)
        if kept.exists():
            shutil.rmtree(kept)
        kept.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(out), str(kept))
        run(worktree, config, out)
        diff = compare(kept, out)
        print(f"{name}: {'identical' if not diff else 'DIFFERS'}")
        sys.stdout.writelines(diff)
        failed = failed or bool(diff)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
