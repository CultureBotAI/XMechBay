"""Offline tests for the fleet-ops skill (synthetic fixtures only; no SSH, GitHub or sessions)."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".agents/skills/fleet-ops/scripts"
EXAMPLES = ROOT / "examples"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


OPS = load("fleet_ops")
PROBE = load("host_resources_probe")


def config(**extra):
    """The example config with overrides, written to a temporary directory (never into examples/)."""
    base = json.loads((EXAMPLES / "fleet-ops.json").read_text())
    base["fleet_status_config"] = str(EXAMPLES / "fleet-hosts.json")
    base.update(extra)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "fleet-ops.json"
        path.write_text(json.dumps(base))
        return OPS.load_config(path)


def session(host, role, project, status, repo=None, target="T1/1", tmux=None, window=None, **extra):
    row = {"host_key": host, "role": role, "project_label": project, "repo_label": repo or project,
           "status": status, "target_short": target, "tmux_session": tmux, "tmux_window": window or (project if tmux else None),
           "tty": "ttys001", "pid": 1, "agent": "codex"}
    row.update(extra)
    return row


def example_payload():
    sys.path.insert(0, str(OPS.STATUS_SCRIPTS))
    import fleet_dashboard
    reports, meta = fleet_dashboard.collect_dashboard_reports(snapshot_path=EXAMPLES / "fleet-snapshot.json")
    return fleet_dashboard.build_dashboard_payload(reports, mode=meta["mode"], role_overrides=meta["role_overrides"])


def healthy_host(**changes):
    host = json.loads((EXAMPLES / "fleet-ops-resources.json").read_text())["workstation-local"]
    host.update(changes)
    return host


class ProbeTests(unittest.TestCase):
    def test_df_and_swap(self):
        df = "Filesystem 1024-blocks Used Available Capacity\n/dev/disk3s5 1948404040 1864240152 23848520 99% /\n"
        self.assertEqual(PROBE.parse_df(df), {"free_gib": 22.7, "total_gib": 1858.1, "used_pct": 95.7})
        self.assertEqual(PROBE.parse_df(None)["free_gib"], None)
        swap = PROBE.parse_swap("total = 32768.00M  used = 31413.25M  free = 1354.75M  (encrypted)")
        self.assertEqual(swap, {"total_gib": 32.0, "used_gib": 30.68})
        self.assertEqual(PROBE.parse_swap(""), {"total_gib": None, "used_gib": None})

    def test_claude_retention_reports_only_existing_config_dirs(self):
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / ".claude").mkdir()
            (Path(home) / ".claude/settings.json").write_text(json.dumps({"cleanupPeriodDays": 3650}))
            with mock.patch.object(PROBE, "HOME", home):
                self.assertEqual(PROBE.claude_retention(), {".claude": 3650})

    def test_guard_state_counts_failed_rescues(self):
        with tempfile.TemporaryDirectory() as home:
            state = Path(home) / "Library/Application Support/XMechBay/tmp-state-guard/state"
            state.mkdir(parents=True)
            (state / "latest.json").write_text(json.dumps({"status": "unrescued", "exit_code": 20, "entries": [
                {"rescue": {"status": "failed"}}, {"rescue": {"status": "skipped", "reason": "entry-cap"}}, {"rescue": {"status": "rescued"}}]}))
            with mock.patch.object(PROBE, "HOME", home):
                guard = PROBE.guard_state()
            self.assertEqual((guard["failed"], guard["skipped"], guard["at_risk"]), (1, {"entry-cap": 1}, 3))


class ManifestTests(unittest.TestCase):
    def test_manifest_repos_reads_only_the_mechs_section(self):
        text = ("version: 1\ncapability_catalogue:\n  github:\n    display_name: NotAMech\n"
                "mechs:\n  alpha:\n    display_name: AlphaMech\n    github: example-org/AlphaMech\n"
                "    capabilities:\n      x:\n        github: ignored/deeper\n"
                "  beta:\n    github: example-org/BetaMech\n    display_name: BetaMech\n"
                "vendored: {}\n")
        self.assertEqual(OPS.manifest_repos(text), {"AlphaMech": "example-org/AlphaMech"})


class CollectionTests(unittest.TestCase):
    def test_ssh_probe_words_are_shell_quoted(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return types.SimpleNamespace(returncode=0, stdout="{}", stderr="")

        watch = ["~/Données/x y", "~/$(touch pwned)/`id`"]
        with mock.patch.object(OPS.subprocess, "run", fake_run):
            OPS.probe_host("h", {"host": "worker.example.invalid", "python": "/usr/bin/python3"}, watch)
        remote = calls[0][-1]
        self.assertEqual(shlex.split(remote), ["/usr/bin/python3", "-", "--watch", watch[0], "--watch", watch[1]])
        self.assertIn("'~/$(touch pwned)/`id`'", remote)  # single-quoted: never expanded remotely
        self.assertIn("Données", remote)
        self.assertEqual(calls[0][-3:-1], ["--", "worker.example.invalid"])

    def test_non_json_probe_output_becomes_a_host_error(self):
        with mock.patch.object(OPS.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="Welcome!\n{", stderr="")):
            result = OPS.probe_host("h", {"transport": "local"}, [])
        self.assertIn("not JSON", result["error"])

    def test_each_failing_repository_keeps_its_own_error(self):
        def fake_graphql(chunk):
            if len(chunk) > 1:
                return {}, "batch error"
            return {}, f"error for {chunk[0][1]}"

        with mock.patch.object(OPS, "graphql", fake_graphql):
            out = OPS.collect_issues({"A": "o/a", "B": "o/b"}, batch=2)
        self.assertEqual(out["A"]["error"], "error for o/a")
        self.assertEqual(out["B"]["error"], "error for o/b")


class OwnershipTests(unittest.TestCase):
    def test_explicit_then_list_then_busiest_host(self):
        cfg = config(claws={"a": {"host": "h1", "mechs": ["*"]}, "b": {"host": "h2", "mechs": ["ListedMech"]}},
                     mech_owner={"PinnedMech": "b"})
        rows = [session("h1", "mech", "LoopMech", "idle"), session("h2", "mech", "LoopMech", "Goal stalled"),
                session("h1", "mech", "IdleMech", "idle")]
        by = OPS.mech_sessions(rows)
        self.assertEqual(OPS.claw_for_mech("PinnedMech", by, cfg), "b")
        self.assertEqual(OPS.claw_for_mech("ListedMech", by, cfg), "b")
        self.assertEqual(OPS.claw_for_mech("IdleMech", by, cfg), "a")
        self.assertEqual(OPS.claw_for_mech("LoopMech", by, cfg), "a")
        self.assertIsNone(OPS.claw_for_mech("Nowhere", by, config(claws={})))

    def test_unknown_owner_is_reported_and_ignored(self):
        cfg = config(claws={"a": {"host": "h1", "mechs": ["*"]}}, mech_owner={"M": "typo"})
        payload = {"sessions": [session("h1", "claw", "claw", "idle", repo="claw"), session("h1", "mech", "M", "idle")]}
        findings = OPS.analyze(payload, {}, {}, cfg)
        self.assertTrue(any("unknown claw 'typo'" in f["title"] for f in findings))
        self.assertEqual(OPS.claw_for_mech("M", OPS.mech_sessions(payload["sessions"]), cfg), "a")

    def test_a_live_catch_all_claw_is_preferred(self):
        cfg = config(claws={"dead": {"host": "h1", "mechs": ["*"], "repo": "claw"}, "live": {"host": "h1", "mechs": ["*"], "repo": "claw2"}})
        sessions = [session("h1", "claw", "claw2", "idle", repo="claw2"), session("h1", "mech", "M", "idle")]
        by = OPS.mech_sessions(sessions)
        self.assertEqual(OPS.claw_for_mech("M", by, cfg), "dead")
        self.assertEqual(OPS.claw_for_mech("M", by, cfg, OPS.live_claws(sessions, cfg)), "live")


class RuleTests(unittest.TestCase):
    def test_example_findings_cover_every_rule_family(self):
        payload = example_payload()
        resources = json.loads((EXAMPLES / "fleet-ops-resources.json").read_text())
        issues = json.loads((EXAMPLES / "fleet-ops-issues.json").read_text())
        findings = OPS.analyze(payload, resources, issues, config())
        titles = {f["title"]: f for f in findings}

        def one(fragment):
            hits = [f for t, f in titles.items() if fragment in t]
            self.assertTrue(hits, fragment)
            return hits[0]

        self.assertEqual(one("laptop-a: 31.0 GiB free")["severity"], "critical")
        self.assertEqual(one("left at-risk work unrescued (skipped 12")["severity"], "critical")
        self.assertEqual(one("claw claw-b has no live session")["owner"], {"kind": "user", "key": "claws"})
        self.assertEqual(one("waits for a human (APPROVAL)")["owner"]["kind"], "user")
        self.assertEqual(one("laptop-b: resource probe failed")["category"], "observation")
        self.assertEqual(one("swap 30.5 of 32.0")["owner"]["kind"], "xmechbay")
        self.assertEqual(one("221.0 GiB in a watched path")["owner"], {"kind": "claw", "key": "claw-a"})
        self.assertEqual(one("PRs with failing checks")["evidence"]["prs"], [102])
        self.assertEqual(one("PRs mergeable with green checks")["owner"], {"kind": "user", "key": "merges"})
        self.assertEqual(one("draft PRs untouched")["evidence"]["prs"], [90])
        self.assertIn("default 30", one("deletes old transcripts")["title"])
        self.assertIn("TraitMech", one("fleet Mechs have no session")["evidence"]["mechs"])
        self.assertFalse(any(f["mech"] == "DetachedMech" and "no session is working" in f["title"] for f in findings))  # UNKNOWN
        self.assertEqual([f["id"] for f in findings], [f"F{i:03d}" for i in range(1, len(findings) + 1)])
        severities = [OPS.SEVERITY_ORDER[f["severity"]] for f in findings]
        self.assertEqual(severities, sorted(severities))

    def test_a_flagged_mech_is_not_also_reported_as_not_working(self):
        cfg = config(claws={"a": {"host": "h1", "mechs": ["*"]}})
        payload = {"sessions": [session("h1", "claw", "claw", "idle", repo="claw"), session("h1", "mech", "M", "Goal stalled")],
                   "canonical_mechs": ["M"]}
        titles = [f["title"] for f in OPS.analyze(payload, {}, {}, cfg)]
        self.assertIn("M on h1: goal stalled", titles)
        self.assertFalse(any("no session is working" in t for t in titles))

    def test_prompts_on_claw_sessions_reach_the_user(self):
        cfg = config(claws={"a": {"host": "h1", "mechs": ["*"]}})
        payload = {"sessions": [session("h1", "claw", "claw", "APPROVAL", repo="claw")]}
        hits = [f for f in OPS.analyze(payload, {}, {}, cfg) if "waits for a human (APPROVAL)" in f["title"]]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["owner"], {"kind": "user", "key": "prompt"})

    def test_healthy_host_yields_no_resource_findings(self):
        self.assertEqual(OPS.resource_findings({"ok": healthy_host()}, config(), {}), [])

    def test_unmeasured_sizes_are_unobserved_not_zero(self):
        host = healthy_host(tmp_roots=[{"path": "/private/tmp", "gib": None, "error": "timeout", "children": []}],
                            watched=[{"path": "~/work/BigMech/.temp", "exists": True, "gib": None, "error": "timeout"}],
                            codex_sessions={"path": "~/.codex/sessions", "exists": True, "gib": None, "error": "timeout"})
        titles = [f["title"] for f in OPS.resource_findings({"h": host}, config(), {})]
        self.assertEqual(sum("unknown (timeout)" in t for t in titles), 3)

    def test_guard_failure_states(self):
        cases = {
            "failed": dict(status="rescued", exit_code=10, skipped={}, failed=2),
            "unrescued": dict(status="unrescued", exit_code=20, skipped={}, failed=0),
            "incomplete": dict(status="incomplete", exit_code=30, skipped={}, failed=0, unknown=4),
            "no report": {},
            "stale": dict(status="ok", exit_code=0, skipped={}, failed=0, finished_at="2020-01-01T00:00:00"),  # no zone
        }
        expected = {"failed": "unrescued (skipped 0, failed 2)", "unrescued": "unrescued", "incomplete": "run incomplete (4 unknown",
                    "no report": "installed but has no report", "stale": "report is"}
        for name, guard in cases.items():
            guard = {"installed": True, "finished_at": "2099-01-01T00:00:00+00:00", **guard}
            titles = [f["title"] for f in OPS.resource_findings({"h": healthy_host(guard=guard)}, config(), {})]
            self.assertTrue(any(expected[name] in t for t in titles), (name, titles))

    def test_watched_path_routes_by_component_not_substring(self):
        cfg = config(claws={"a": {"host": "h", "mechs": ["*"]}}, mech_owner={"TaxonMech": "a"})
        host = healthy_host(watched=[{"path": "~/work/NotTaxonMech/.temp", "exists": True, "gib": 500.0},
                                     {"path": "~/work/TaxonMech/.temp", "exists": True, "gib": 500.0}])
        findings = [f for f in OPS.resource_findings({"h": host}, cfg, {}, mechs={"TaxonMech"}) if "watched" in f["title"]]
        owners = sorted((f["evidence"]["path"], f["owner"]["kind"]) for f in findings)
        self.assertEqual(owners, [("~/work/NotTaxonMech/.temp", "xmechbay"), ("~/work/TaxonMech/.temp", "claw")])

    def test_only_checked_and_unblocked_prs_count_as_green(self):
        prs = [{"number": 1, "draft": False, "mergeable": "MERGEABLE", "review": None, "checks": "SUCCESS", "updated_at": "2099-01-01T00:00:00Z"},
               {"number": 2, "draft": False, "mergeable": "MERGEABLE", "review": None, "checks": None, "updated_at": "2099-01-01T00:00:00Z"},
               {"number": 3, "draft": False, "mergeable": "MERGEABLE", "review": "CHANGES_REQUESTED", "checks": "SUCCESS", "updated_at": "2099-01-01T00:00:00Z"}]
        findings = OPS.backlog_findings({"M": {"repo": "o/m", "open_prs": 3, "open_issues": 0, "prs": prs}}, config(), {})
        green = [f for f in findings if "green" in f["title"]][0]
        self.assertEqual((green["evidence"]["prs"], green["evidence"]["mergeable_without_checks"]), ([1], [2]))


class TargetTests(unittest.TestCase):
    def test_hint_forms_and_unmatched_hint(self):
        target = OPS.claw_targets({"sessions": [session("h", "claw", "c", "idle", target="T11/1", tty="ttys009")]}, {"host": "h"})[0]
        for hint in ("11", "T11", "T11/1", "ttys009", "/dev/ttys009"):
            self.assertTrue(OPS.hint_matches(hint, target), hint)
        self.assertFalse(OPS.hint_matches("1", target))
        chosen, reason = OPS.choose_target([target], {"target_hint": "12"}, "fleet")
        self.assertIsNone(chosen)
        self.assertIn("matches 0 of 1", reason)

    def test_non_front_tabs_foreign_tmux_and_process_rows_are_not_chosen(self):
        rows = [session("h", "claw", "c", "idle", target="T11/2"), session("h", "claw", "c", "idle", target="P123"),
                session("h", "claw", "c", "idle", target="%3", tmux="mechs", window="claw"),
                session("h", "claw", "c", "idle", target="T12/1", stale_cached=True)]
        targets = OPS.claw_targets({"sessions": rows}, {"host": "h"})
        self.assertEqual([t["target"] for t in targets], ["T11/2", "%3"])
        self.assertIsNone(OPS.choose_target([targets[0]], {}, "fleet")[0])
        self.assertIn("tab 2", OPS.choose_target([targets[0]], {}, "fleet")[1])
        self.assertIsNone(OPS.choose_target([targets[1]], {}, "fleet")[0])
        self.assertEqual(OPS.choose_target([targets[1]], {}, "mechs")[0]["tmux_window"], "claw")

    def test_two_claws_on_one_host_are_never_guessed(self):
        payload = {"sessions": [session("h1", "claw", "claw", "idle", target="T1/1"), session("h1", "claw", "claw", "idle", target="T2/1")]}
        targets = OPS.claw_targets(payload, {"host": "h1", "repo": "claw"})
        chosen, reason = OPS.choose_target(targets, {}, "fleet")
        self.assertIsNone(chosen)
        self.assertIn("2 live claw sessions", reason)

    def test_goal_text_limit_is_enforced(self):
        with self.assertRaises(ValueError):
            OPS.render_goal("r", "x" * 1000, "y")


class PlanTests(unittest.TestCase):
    def test_observe_and_plan_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "fleet-ops.json"
            data = json.loads((EXAMPLES / "fleet-ops.json").read_text())
            data["fleet_status_config"] = str(EXAMPLES / "fleet-hosts.json")
            cfg_path.write_text(json.dumps(data))
            run = Path(tmp) / "run-1"
            argv = ["--config", str(cfg_path), "observe", "--snapshot", str(EXAMPLES / "fleet-snapshot.json"),
                    "--resources-json", str(EXAMPLES / "fleet-ops-resources.json"),
                    "--issues-json", str(EXAMPLES / "fleet-ops-issues.json"), "--out", str(run)]
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(OPS.main(argv), 0)
                self.assertEqual(OPS.main(["--config", str(cfg_path), "plan", str(run)]), 0)
            for name in ("sessions.json", "resources.json", "issues.json", "findings.json", "REPORT.md"):
                self.assertTrue((run / name).stat().st_size > 0, name)
            plan = run / "plan"
            goal = (plan / "goals/claw-a.txt").read_text()
            self.assertLess(len(goal), OPS.GOAL_LIMIT)
            self.assertNotIn("@", goal + (plan / "briefs/claw-a.md").read_text())
            self.assertIn("~/agent-work/claw/fleet-ops/run-1/brief.md", goal)
            dispatch = (plan / "DISPATCH.md").read_text()
            goal_path = str((plan / "goals/claw-a.txt").resolve())
            self.assertIn(f"XMECHBAY_TMUX_SESSION=fleet bash {(ROOT / '.agents/skills/mac-orchestration/scripts/mac-term.sh').resolve()} "
                          f"-H worker-a.example.invalid tmux-paste sample-claw {goal_path}", dispatch)
            self.assertIn(str((plan / "briefs/claw-a.md").resolve()), dispatch)  # absolute paths: runs from any directory
            self.assertIn("Nothing here has been sent", dispatch)
            summary = json.loads((plan / "summary.json").read_text())
            self.assertTrue(summary["claws"]["claw-a"]["target_resolved"])
            # claw-b's only Mech is UNKNOWN (no claw finding), so it gets no brief; its absence is a user finding instead
            self.assertNotIn("claw-b", summary["claws"])
            self.assertIn("claw claw-b has no live session", (plan / "DECISIONS.md").read_text())
            self.assertEqual(sorted(p.name for p in EXAMPLES.iterdir() if p.suffix == ".json" and p.name.startswith("tmp")), [])

    def test_terminal_dispatch_checks_the_selected_tab_tty(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run-2"
            run.mkdir()
            cfg = config(claws={"c": {"host": "laptop-b", "repo": "claw", "mechs": ["*"]}})
            payload = {"sessions": [session("laptop-b", "claw", "claw", "idle", repo="claw", target="T7/1", tty="ttys044"),
                                    session("laptop-b", "mech", "M", "Goal stalled")]}
            (run / "sessions.json").write_text(json.dumps(payload))
            (run / "findings.json").write_text(json.dumps(OPS.analyze(payload, {}, {}, cfg)))
            OPS.plan(run, cfg)
            dispatch = (run / "plan/DISPATCH.md").read_text()
            self.assertIn("# Proceed only if this line shows tty ttys044", dispatch)
            self.assertIn("-H worker-b.example.invalid windows | grep '|7|'", dispatch)
            self.assertIn("-H worker-b.example.invalid paste 7 ", dispatch)


class ObservationAndDraftTests(unittest.TestCase):
    def test_host_observation_blind_clusters_and_port_watch_health(self):
        cfg = config(claws={})
        payload = {
            "hosts": [
                {"key": "h-down", "reachable": False, "errors": ["ssh_probe_timed_out"], "last_reachable": None},
                {"key": "h-partial", "reachable": True, "inventory_state": "partial",
                 "errors": ["agent_discovery_partial", "tmux_probe_failed"], "screens_text": "1/4",
                 "health": {"status": "unknown", "process_status": "unknown", "occupancy_pct": None}},
                {"key": "h-ports", "reachable": True, "inventory_state": "complete", "errors": [], "screens_text": "2/2",
                 "health": {"status": "warning", "process_status": "critical", "occupancy_pct": 42.5}},
            ],
            "sessions": [
                session("h-partial", "mech", "AlphaMech", "UNKNOWN", target="P101", transport="process"),
                session("h-partial", "mech", "BetaMech", "UNKNOWN", target="P102", transport="process"),
                session("h-down", "mech", "GhostMech", "UNKNOWN", target="P999", transport="process", stale_cached=True),
            ],
        }
        findings = OPS.analyze(payload, {}, {}, cfg)
        by_title = {f["title"]: f for f in findings}
        self.assertEqual(by_title["h-down: session collection unreachable"]["severity"], "critical")
        self.assertIn("agent_discovery_partial, tmux_probe_failed",
                      [t for t in by_title if t.startswith("h-partial: session collection partial")][0])
        self.assertEqual(by_title["h-partial: port-watch health report missing or unknown"]["owner"]["kind"], "xmechbay")
        self.assertEqual(by_title["h-partial: 2 agent sessions have no readable screen"]["evidence"]["count"], 2)
        self.assertFalse(any("h-down:" in t and "no readable screen" in t for t in by_title))
        self.assertEqual(by_title["h-ports: port-watch health critical (TCP 42.5%, process critical)"]["severity"], "critical")

    def test_other_role_prompts_stalls_sprawl_and_composer_draft_guard(self):
        cfg = config(claws={"c": {"host": "h1", "repo": "claw", "mechs": ["*"]}},
                     thresholds={"non_working_sessions_warn": 3, "achieved_goal_age_hours": 1})
        rows = [
            session("h1", "claw", "claw", "UNKNOWN", repo="claw", target="T10/1", human_block_kind="draft", flags=["draft"]),
            session("h1", "other", "sys_maint", "APPROVAL", target="T11/1"),
            session("h1", "other", "ext_repo", "Goal stalled", target="T12/1"),
            session("h1", "mech", "AlphaMech", "Goal achieved", target="%1", tmux="fleet", up_seconds=7200, wait_seconds=7200),
            session("h1", "mech", "BetaMech", "Goal achieved", target="%2", tmux="fleet", up_seconds=7200,
                    delta={"kind": "unchanged", "seconds": 5400}),
            session("h2", "mech", "AlphaMech", "idle", target="T20/1"),
            session("h2", "mech", "GammaMech", "Goal achieved", target="T21/1", up_seconds=86400, timer_text="◎ 14h", wait_seconds=15),
            session("h2", "mech", "DeltaMech", "Goal achieved", target="T22/1", up_seconds=86400, timer_text="◎ 9h", wait_seconds=-1),
        ]
        payload = {"sessions": rows}
        findings = OPS.analyze(payload, {}, {}, cfg)
        titles = [f["title"] for f in findings]
        self.assertIn("other session sys_maint on h1 waits for a human (APPROVAL)", titles)
        self.assertIn("non-Mech session ext_repo on h1: goal stalled", titles)
        self.assertIn("claw session claw on h1 has an unsent composer draft (T10/1)", titles)
        self.assertIn("h1: 5 non-working agent sessions across all roles", titles)
        self.assertIn("h1: 2 sessions parked at Goal achieved for 1h+", titles)
        self.assertNotIn("h2: 2 sessions parked at Goal achieved for 1h+", titles)
        self.assertIn("1 Mechs have live sessions on multiple hosts", titles)

        targets = OPS.claw_targets(payload, cfg["claws"]["c"])
        chosen, reason = OPS.choose_target(targets, cfg["claws"]["c"], "fleet")
        self.assertIsNone(chosen)
        self.assertIn("unsent composer draft", reason)


class RecommendTests(unittest.TestCase):
    def test_recommend_deduplicates_tracked_issues_and_sanitizes_new_drafts(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "fleet-ops.json"
            cfg_data = json.loads((EXAMPLES / "fleet-ops.json").read_text())
            cfg_data["fleet_status_config"] = str(EXAMPLES / "fleet-hosts.json")
            cfg_data["infra_repos"] = {"xmechbay": "example-org/XMechBay", "claw": "example-org/claw"}
            cfg_path.write_text(json.dumps(cfg_data))

            run = tmp_path / "run-rec"
            run.mkdir()
            payload = {
                "hosts": [
                    {"key": "host-a", "reachable": True, "inventory_state": "complete",
                     "errors": ["tmux_probe_failed"], "screens_text": "2/2",
                     "health": {"status": "unknown", "process_status": "unknown", "occupancy_pct": None}},
                    {"key": "host-b", "reachable": True, "inventory_state": "partial",
                     "errors": ["agent_discovery_partial", "terminal_window_unreadable", "tmux_probe_failed"],
                     "screens_text": "1/7",
                     "health": {"status": "ok", "process_status": "ok", "occupancy_pct": 1.2}},
                ],
                "sessions": [
                    session("host-a", "claw", "sample-claw", "UNKNOWN", repo="sample-claw", target="T1/1", human_block_kind="draft"),
                    session("host-a", "mech", "SampleMech", "Goal stalled", target="%1", tmux="fleet"),
                    session("host-b", "mech", "SampleMech", "UNKNOWN", target="P10", transport="process"),
                    session("host-b", "mech", "OtherMech", "UNKNOWN", target="P11", transport="process"),
                    session("host-b", "mech", "ThirdMech", "UNKNOWN", target="P12", transport="process"),
                    session("host-b", "mech", "FourthMech", "UNKNOWN", target="P13", transport="process"),
                    session("host-b", "mech", "FifthMech", "UNKNOWN", target="P14", transport="process"),
                ],
            }
            resources = {
                "host-a": healthy_host(swap={"total_gib": 24.0, "used_gib": 22.8},
                                       claude_cleanup_period_days={".claude": "absent"}),
                "host-b": healthy_host(swap={"total_gib": 32.0, "used_gib": 30.1},
                                       codex_sessions={"path": "~/.codex/sessions", "exists": True, "gib": 80.0}),
            }
            prs = [{"number": n, "title": f"PR {n}", "draft": True, "updated_at": "2026-01-01T00:00:00Z",
                    "mergeable": "UNKNOWN", "review": None, "checks": "FAILURE"} for n in range(1, 11)]
            issues = {"BrokenMech": {"repo": "example-org/BrokenMech", "open_issues": 5, "open_prs": 10, "prs": prs}}
            (run / "sessions.json").write_text(json.dumps(payload))
            (run / "resources.json").write_text(json.dumps(resources))
            (run / "issues.json").write_text(json.dumps(issues))

            open_issues = {
                "example-org/XMechBay": [
                    {"number": 116, "title": "Maintained, verified archiving of closed Codex session logs", "url": "https://example.invalid/116"},
                    {"number": 117, "title": "Fleet memory: one primary loop per Mech, retire duplicate idle sessions", "url": "https://example.invalid/117"},
                    {"number": 144, "title": "Make tmux the standard session transport with explicit server identity", "url": "https://example.invalid/144"},
                ],
                "example-org/claw": [
                    {"number": 1227, "title": "Claw sessions should publish a machine-readable role and status file", "url": "https://example.invalid/1227"},
                ],
                "example-org/BrokenMech": [
                    {"number": 459, "title": "10 of 10 open PRs fail checks with one shared pin error", "url": "https://example.invalid/459"},
                ],
            }
            open_path = tmp_path / "open-issues.json"
            open_path.write_text(json.dumps(open_issues))

            with contextlib.redirect_stdout(io.StringIO()) as out_buf:
                rc = OPS.main(["--config", str(cfg_path), "recommend", str(run), "--open-issues-json", str(open_path)])
            self.assertEqual(rc, 0)
            cli_summary = json.loads(out_buf.getvalue())
            self.assertGreaterEqual(cli_summary["by_status"].get("tracked", 0), 3)
            self.assertGreaterEqual(cli_summary["by_status"].get("new_issue", 0), 3)

            rec_dir = run / "recommendations"
            self.assertEqual(rec_dir.stat().st_mode & 0o777, 0o700)
            for fname in ("RECOMMENDATIONS.md", "ISSUE_DRAFTS.md", "recommendations.json"):
                fpath = rec_dir / fname
                self.assertEqual(fpath.stat().st_mode & 0o777, 0o600)
                self.assertGreater(fpath.stat().st_size, 0)

            full = json.loads((rec_dir / "recommendations.json").read_text())
            by_rule = {r["rule"]: r for r in full["recommendations"]}
            self.assertEqual(by_rule["R-CI-COHORT-BROKENMECH"]["tracking"]["status"], "tracked")
            self.assertEqual(by_rule["R-CI-COHORT-BROKENMECH"]["tracking"]["matched_issues"][0]["number"], 459)
            self.assertEqual(by_rule["R-SWAP-SESSION-SPRAWL"]["tracking"]["status"], "tracked")
            self.assertEqual(by_rule["R-CODEX-LOG-ARCHIVE"]["tracking"]["status"], "tracked")
            self.assertEqual(by_rule["R-CLAW-DISPATCH"]["tracking"]["status"], "tracked")

            self.assertEqual(by_rule["R-TMUX-COLLECT"]["tracking"]["status"], "new_issue")
            self.assertIn("example-org/XMechBay#144", by_rule["R-TMUX-COLLECT"]["tracking"]["issue_draft"]["body"])
            self.assertEqual(by_rule["R-PORT-WATCH"]["tracking"]["status"], "new_issue")
            self.assertEqual(by_rule["R-CLAUDE-RETENTION"]["tracking"]["status"], "new_issue")

            drafts_md = (rec_dir / "ISSUE_DRAFTS.md").read_text()
            self.assertNotIn("@", drafts_md)
            self.assertNotIn("/Users/", drafts_md)
            self.assertNotIn("host-a", drafts_md)
            self.assertNotIn("host-b", drafts_md)

    def test_recommend_no_github_and_lookup_failure_never_claim_new_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = config(infra_repos={"xmechbay": "example-org/XMechBay", "claw": "example-org/claw"})
            run = tmp_path / "run-offline"
            run.mkdir()
            payload = {"hosts": [{"key": "h1", "reachable": True, "errors": ["tmux_probe_failed"],
                                  "health": {"status": "ok", "process_status": "ok"}}], "sessions": []}
            (run / "sessions.json").write_text(json.dumps(payload))
            summary_off = OPS.recommend(run, cfg, no_github=True)
            self.assertEqual(summary_off["new_issue_drafts"], [])
            self.assertIn("unverified_offline", summary_off["by_status"])

            with mock.patch.object(OPS, "fetch_open_issues_for_repo", return_value=([], "gh auth failed")):
                summary_err = OPS.recommend(run, cfg, no_github=False)
            self.assertEqual(summary_err["new_issue_drafts"], [])
            self.assertIn("lookup_failed", summary_err["by_status"])

    def test_paginated_github_issue_fetch_and_pr_filtering(self):
        calls = []
        page_1 = json.dumps([
            {"number": 201, "title": "First page issue", "html_url": "https://example.invalid/201"},
            {"number": 202, "title": "Open PR disguised in issues API", "pull_request": {"url": "https://example.invalid/pr/202"}},
        ])
        page_2 = json.dumps([
            {"number": 5, "title": "Older page issue beyond 100 ceiling", "html_url": "https://example.invalid/5"},
        ])

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return types.SimpleNamespace(returncode=0, stdout=page_1 + "\n" + page_2, stderr="")

        with mock.patch.object(OPS.subprocess, "run", fake_run):
            rows, err = OPS.fetch_open_issues_for_repo("example-org/XMechBay")
        self.assertIsNone(err)
        self.assertEqual(calls[0][:3], ["gh", "api", "--paginate"])
        self.assertIn("repos/example-org/XMechBay/issues?state=open&per_page=100", calls[0][3])
        self.assertEqual([r["number"] for r in rows], [201, 5])

    def test_repo_slug_validation_and_infra_repo_guards(self):
        for bad in ("-flag/repo", "org/../repo", "single", "", None, "org/-bad"):
            self.assertFalse(OPS.is_valid_repo_slug(bad), bad)
        self.assertTrue(OPS.is_valid_repo_slug("example-org/XMechBay_1.0"))

        with mock.patch.object(OPS.subprocess, "run") as run_mock:
            rows, err = OPS.fetch_open_issues_for_repo("-evil/flag")
        self.assertEqual(rows, [])
        self.assertIn("invalid repository slug", err)
        run_mock.assert_not_called()

        with self.assertRaises(SystemExit):
            config(infra_repos={"typo": "example-org/XMechBay"})
        with self.assertRaises(SystemExit):
            config(infra_repos={"xmechbay": "../escape"})
        with self.assertRaises(ValueError):
            OPS.load_open_issue_index({"example-org/XMechBay"}, open_issues_json=Path("x.json"), no_github=True)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "fleet-ops.json"
            cfg_data = json.loads((EXAMPLES / "fleet-ops.json").read_text())
            cfg_data["fleet_status_config"] = str(EXAMPLES / "fleet-hosts.json")
            cfg_path.write_text(json.dumps(cfg_data))
            run = tmp_path / "run-cli"
            run.mkdir()
            (run / "sessions.json").write_text(json.dumps({"hosts": [], "sessions": []}))
            open_path = tmp_path / "open.json"
            open_path.write_text("{}")
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    OPS.main(["--config", str(cfg_path), "recommend", str(run), "--open-issues-json", str(open_path), "--no-github"])
                with self.assertRaises(SystemExit):
                    OPS.main(["--config", str(cfg_path), "recommend", str(run), "--no-github", "--infra-repo", "unknown=example-org/x"])

    def test_open_issues_json_missing_repo_and_malformed_shapes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bad_list = tmp_path / "list.json"
            bad_list.write_text(json.dumps(["not", "a", "dict"]))
            idx, errs, mode = OPS.load_open_issue_index({"example-org/XMechBay"}, open_issues_json=bad_list)
            self.assertEqual((idx, mode), ({}, "file"))
            self.assertIn("must be a JSON object", errs["example-org/XMechBay"])

            partial = tmp_path / "partial.json"
            partial.write_text(json.dumps({"example-org/XMechBay": []}))
            idx2, errs2, _ = OPS.load_open_issue_index({"example-org/XMechBay", "example-org/claw"}, open_issues_json=partial)
            self.assertEqual(idx2, {"example-org/XMechBay": []})
            self.assertIn("missing from --open-issues-json", errs2["example-org/claw"])

            cfg = config(infra_repos={"xmechbay": "example-org/XMechBay", "claw": "example-org/claw"},
                         claws={"c": {"host": "h1", "repo": "claw", "mechs": ["*"]}})
            run = tmp_path / "run-missing"
            run.mkdir()
            (run / "sessions.json").write_text(json.dumps({"hosts": [], "sessions": []}))
            summary = OPS.recommend(run, cfg, open_issues_json=partial)
            self.assertEqual(summary["new_issue_drafts"], [])
            self.assertEqual(summary["by_status"], {"lookup_failed": 1})

    def test_word_bounded_issue_matching_avoids_false_positives(self):
        ci_groups = [("open prs", "fail*"), ("prs", "failing checks"), ("prs", "fail*", "check*"), ("shared", "ci", "fail*")]
        ci_index = {
            "example-org/SampleMech": [
                {"number": 10, "title": "Citation validation fails on missing shared DOI"},
                {"number": 11, "title": "Species lookup fails when shared cache is cold"},
                {"number": 12, "title": "CI: 8 of 10 sampled open PRs fail checks"},
            ]
        }
        hits = OPS.match_open_issues(ci_index, ["example-org/SampleMech"], ci_groups)
        self.assertEqual([h["number"] for h in hits], [12])

        cfg = config(infra_repos={"xmechbay": "example-org/XMechBay", "claw": "example-org/claw"}, claws={})
        guard = {"installed": True, "status": "unrescued", "exit_code": 20, "skipped": {"entry-cap": 2}, "failed": 0,
                 "finished_at": "2099-01-01T00:00:00+00:00"}
        resources = {"h1": healthy_host(guard=guard)}
        findings = OPS.analyze({"hosts": [], "sessions": []}, resources, {}, cfg)
        unrelated_guard_issues = {
            "example-org/XMechBay": [
                {"number": 141, "title": "tmp-state guard: survey other system-owned top-level names"},
                {"number": 67, "title": "tmp-state guard: incomplete status on gutted clones"},
            ]
        }
        recs = OPS.synthesize_recommendations({"hosts": [], "sessions": []}, resources, {}, findings, cfg,
                                              open_index=unrelated_guard_issues, source_mode="file")
        by_rule = {r["rule"]: r for r in recs}
        self.assertEqual(by_rule["R-TMP-GUARD"]["tracking"]["status"], "new_issue")

    def test_sanitize_public_text_and_new_issue_code_tokens(self):
        dbl_handle = "@" * 2 + "maintainer"
        real_email = "alice" + "@" + "lab.edu"
        tagged_real_email = "@" * 2 + real_email
        example_email = "alice@example.invalid"
        tagged_example_email = "@" + example_email
        mac_path = "/" + "Users/sample_user/work/repo"
        var_path = "/" + "private/var/folders/ab/cd123/T/scratch.json"
        tmp_subpath = "/" + "tmp/run_dir/state.json"
        home_tilde = "~" + "/agent-work/claw/brief.md"
        win_path = "C:\\" + "Users\\sample_user\\repo\\out.txt"
        mdns_host = "builder-node" + ".local"
        priv_ip1 = ".".join(("192", "168", "1", "25"))
        priv_ip2 = ".".join(("10", "4", "8", "12"))
        priv_ip3 = ".".join(("172", "20", "1", "9"))
        gh_token = "ghp_" + ("A" * 24)

        raw = (
            f"Ping {dbl_handle}, {real_email}, {tagged_real_email}, keep {example_email} and {tagged_example_email}. "
            f"Paths: {mac_path}. ({var_path}) `{tmp_subpath}`: {home_tilde}; {win_path}. "
            f"Net: {mdns_host} at {priv_ip1}, {priv_ip2}, {priv_ip3}; token {gh_token}; host box-m5 vs `/tmp` and `.codex/sessions`."
        )
        cleaned = OPS.sanitize_public_text(raw, private_terms={"box-m5", "local", "tmux"})
        self.assertNotIn("@maintainer", cleaned)
        self.assertIn("Ping maintainer,", cleaned)
        self.assertNotIn(real_email, cleaned)
        self.assertIn("<redacted-email>", cleaned)
        self.assertIn(example_email, cleaned)
        self.assertNotIn("@" + example_email, cleaned)
        self.assertIn("Paths: <local-path>. (<local-path>) `<local-path>`: <local-path>; <local-path>.", cleaned)
        self.assertNotIn("sample_user", cleaned)
        self.assertNotIn(mdns_host, cleaned)
        self.assertNotIn(priv_ip1, cleaned)
        self.assertNotIn(priv_ip2, cleaned)
        self.assertNotIn(priv_ip3, cleaned)
        self.assertNotIn(gh_token, cleaned)
        self.assertNotIn("box-m5", cleaned)
        self.assertIn("host <host> vs `/tmp` and `.codex/sessions`.", cleaned)

        cfg = config(infra_repos={"xmechbay": "example-org/XMechBay", "claw": "example-org/claw"}, claws={})
        resources = {"box-m5": healthy_host(codex_sessions={"path": "~/.codex/sessions", "exists": True, "gib": 60.0},
                                            claude_cleanup_period_days={".claude": "absent"})}
        findings = OPS.analyze({"hosts": [], "sessions": []}, resources, {}, cfg)
        recs = OPS.synthesize_recommendations({"hosts": [], "sessions": []}, resources, {}, findings, cfg,
                                              open_index={"example-org/XMechBay": [], "example-org/claw": []},
                                              source_mode="file", private_terms={"box-m5"})
        by_rule = {r["rule"]: r for r in recs}
        self.assertIn("`.codex/sessions`", by_rule["R-CODEX-LOG-ARCHIVE"]["tracking"]["issue_draft"]["body"])
        self.assertIn("`.claude`", by_rule["R-CLAUDE-RETENTION"]["tracking"]["issue_draft"]["body"])

        drafts_md = OPS.render_issue_drafts_md(f"run-box-m5-{dbl_handle}", recs, private_terms={"box-m5"})
        self.assertNotIn("box-m5", drafts_md)
        self.assertNotIn("@maintainer", drafts_md)

    def test_private_dir_and_atomic_file_writes_reject_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real_outside = base / "outside"
            real_outside.mkdir()
            victim = real_outside / "victim.txt"
            victim.write_text("preserve-me")

            sym_dir = base / "sym-run"
            sym_dir.symlink_to(real_outside)
            with self.assertRaises(ValueError):
                OPS.ensure_private_dir(sym_dir)

            run = base / "clean-run"
            run.mkdir()
            (run / "sessions.json").write_text(json.dumps({"hosts": [], "sessions": []}))
            (run / "recommendations").symlink_to(real_outside)
            with self.assertRaises(ValueError):
                OPS.recommend(run, config(claws={}), no_github=True)

            (run / "recommendations").unlink()
            rec_dir = OPS.ensure_private_dir(run / "recommendations")
            sym_file = rec_dir / "RECOMMENDATIONS.md"
            sym_file.symlink_to(victim)
            with self.assertRaises(ValueError):
                OPS.write_private_file(sym_file, "overwritten")
            self.assertEqual(victim.read_text(), "preserve-me")

            sym_file.unlink()
            written = OPS.write_private_file(sym_file, "safe-private-content\n")
            self.assertEqual(written.stat().st_mode & 0o777, 0o600)
            self.assertEqual(written.read_text(), "safe-private-content\n")
            self.assertEqual([p.name for p in rec_dir.iterdir() if p.name.startswith(".")], [])


class HardeningEdgeCaseTests(unittest.TestCase):
    def test_live_vs_snapshot_stale_port_watch_health(self):
        cfg = config(infra_repos={"xmechbay": "example-org/XMechBay", "claw": "example-org/claw"}, claws={}, mech_owner={})
        live_payload = {
            "mode": "live",
            "hosts": [{"key": "h-live", "reachable": True, "errors": [],
                       "health": {"status": "stale", "process_status": "ok", "occupancy_pct": 3.0}}],
            "sessions": [],
        }
        live_findings = OPS.analyze(live_payload, {}, {}, cfg)
        self.assertIn("h-live: port-watch health report is stale", [f["title"] for f in live_findings])
        recs = OPS.synthesize_recommendations(live_payload, {}, {}, live_findings, cfg, source_mode="disabled")
        port_rec = [r for r in recs if r["rule"] == "R-PORT-WATCH"][0]
        self.assertIn("stale `port-watch` telemetry", port_rec["conclusion"])
        self.assertNotIn("0 of", port_rec["conclusion"])
        self.assertNotIn("0 host(s)", port_rec["conclusion"])

        snap_payload = {**live_payload, "mode": "snapshot"}
        self.assertEqual(OPS.analyze(snap_payload, {}, {}, cfg), [])
        self.assertEqual(OPS.synthesize_recommendations(snap_payload, {}, {}, [], cfg, source_mode="disabled"), [])

    def test_supervisor_stalls_usage_limits_and_target_guards(self):
        cfg = config(claws={"c": {"host": "h1", "repo": "claw", "mechs": ["*"]}})
        payload = {
            "sessions": [
                session("h1", "claw", "claw", "Goal stalled", repo="claw", target="T1/1"),
                session("h1", "mechbay", "XMechBay", "Goal hit usage limits", target="T2/1"),
            ]
        }
        titles = [f["title"] for f in OPS.analyze(payload, {}, {}, cfg)]
        self.assertIn("claw session claw on h1: goal stalled", titles)
        self.assertIn("mechbay session XMechBay on h1 hit usage limits", titles)

        self.assertEqual(OPS.choose_target([], {}, "fleet")[0], None)
        prompt_target = OPS.claw_targets(
            {"sessions": [session("h1", "claw", "claw", "APPROVAL", repo="claw", target="T1/1")]}, cfg["claws"]["c"]
        )
        self.assertIsNone(OPS.choose_target(prompt_target, cfg["claws"]["c"], "fleet")[0])
        self.assertIn("waits for a human", OPS.choose_target(prompt_target, cfg["claws"]["c"], "fleet")[1])

        limit_target = OPS.claw_targets(
            {"sessions": [session("h1", "claw", "claw", "Goal hit usage limits", repo="claw", target="T1/1")]}, cfg["claws"]["c"]
        )
        self.assertIsNone(OPS.choose_target(limit_target, cfg["claws"]["c"], "fleet")[0])
        self.assertIn("usage limits", OPS.choose_target(limit_target, cfg["claws"]["c"], "fleet")[1])

        nameless_tmux = [{"target": "%9", "transport": "tmux", "window": None, "tab": None,
                          "tmux_session": "fleet", "tmux_window": None, "tty": "ttys009", "pid": 9,
                          "status": "idle", "has_draft": False}]
        self.assertIsNone(OPS.choose_target(nameless_tmux, {}, "fleet")[0])
        self.assertIn("no tmux window name", OPS.choose_target(nameless_tmux, {}, "fleet")[1])

    def test_nullable_config_and_malformed_rows_do_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "nulls.json"
            cfg_path.write_text(json.dumps({
                "schema_version": 1, "thresholds": None, "infra_repos": None,
                "claws": None, "hosts": None, "mech_owner": None, "repos": None,
            }))
            cfg = OPS.load_config(cfg_path)
            payload = {
                "hosts": [{"key": None, "reachable": True}, {"reachable": True}],
                "sessions": [session(None, "mech", None, "idle"), session("h1", "mech", "AlphaMech", "idle")],
            }
            findings = OPS.analyze(payload, {}, {}, cfg)
            report = OPS.render_report("r-null", payload, {}, {}, findings, cfg)
            self.assertIn("| h1 |", report)

            malformed_open = {"CultureBotAI/XMechBay": [None, "bad", {"number": "nan"}, {"number": True, "title": "skip"}]}
            self.assertEqual(OPS.match_open_issues(malformed_open, ["CultureBotAI/XMechBay"], [("skip",)]), [])

    def test_decoupled_disk_headroom_and_no_false_manifest_drift(self):
        cfg = config(infra_repos={"xmechbay": "example-org/XMechBay", "claw": "example-org/claw"}, claws={})
        payload = {"hosts": [], "sessions": [session("h1", "mech", "AlphaMech", "Working")]}
        resources = {"h1": healthy_host(disk={"free_gib": 32.0, "total_gib": 1000.0, "used_pct": 96.8},
                                        codex_sessions={"path": "~/.codex/sessions", "exists": True, "gib": 2.5})}
        issues = {"AlphaMech": {"repo": "example-org/AlphaMech", "open_issues": 1, "open_prs": 0, "prs": []}}
        findings = OPS.analyze(payload, resources, issues, cfg)
        recs = OPS.synthesize_recommendations(payload, resources, issues, findings, cfg, source_mode="disabled")
        rules = {r["rule"]: r for r in recs}
        self.assertIn("R-DISK-HEADROOM", rules)
        self.assertEqual(rules["R-DISK-HEADROOM"]["priority"], "P0")
        self.assertNotIn("R-CODEX-LOG-ARCHIVE", rules)
        self.assertNotIn("R-MANIFEST-CLASSIFICATION", rules)
        self.assertNotIn("0 host(s)", rules["R-DISK-HEADROOM"]["conclusion"])

    def test_report_live_claw_and_recommend_recomputes_findings(self):
        cfg = config(claws={
            "dead": {"host": "h1", "mechs": ["*"], "repo": "claw-dead"},
            "live": {"host": "h1", "mechs": ["*"], "repo": "claw-live"},
        })
        payload = {
            "hosts": [{"key": "h1", "reachable": True, "errors": [], "health": {"status": "ok", "process_status": "ok"}}],
            "sessions": [
                session("h1", "claw", "claw-live", "idle", repo="claw-live", target="T1/1"),
                session("h1", "mech", "AlphaMech", "Working", target="T2/1"),
                session("h1", "mech", "GhostMech", "idle", target="T3/1", stale_cached=True),
            ],
        }
        report = OPS.render_report("r-live", payload, {"h1": healthy_host()}, {}, [], cfg)
        self.assertIn("| AlphaMech | h1: Working | live |", report)
        self.assertTrue(any(line.startswith("| h1 |") and line.endswith("| 2 |") for line in report.splitlines()), report)

        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run-recompute"
            run.mkdir()
            parked_payload = {
                "hosts": [],
                "sessions": [
                    session("h1", "mech", "AlphaMech", "Goal achieved", wait_seconds=5000),
                    session("h1", "mech", "BetaMech", "Goal achieved", wait_seconds=5000),
                ],
            }
            (run / "sessions.json").write_text(json.dumps(parked_payload))
            (run / "findings.json").write_text("[]")  # stale empty findings with 12h default
            override_cfg = config(infra_repos={"xmechbay": "example-org/XMechBay", "claw": "example-org/claw"},
                                  claws={}, thresholds={"achieved_goal_age_hours": 1})
            summary = OPS.recommend(run, override_cfg, no_github=True)
            self.assertEqual(summary["total"], 1)

        self.assertIn("No systemic recommendations were triggered", OPS.render_issue_drafts_md("clean", []))
        tracked_only = [{"id": "R01", "priority": "P1", "tracking": {"status": "tracked", "issue_draft": None}}]
        self.assertIn("already tracked by open GitHub issues", OPS.render_issue_drafts_md("tracked", tracked_only))

    def test_sentence_final_punctuation_hostname_harvest_and_repo_sanitization(self):
        real_email = "alice" + "@" + "lab.edu"
        tagged_email = "@" * 2 + real_email
        ip_a = ".".join(("192", "168", "1", "42"))
        ip_b = ".".join(("10", "0", "1", "5"))
        inline_secret = "api_" + "key=" + ("Z" * 20)
        prose = f"Contact {real_email}. Also {tagged_email}. IPs {ip_a}. and {ip_b}. Secret ({inline_secret}). Host Studio-WS04."
        cfg = config(infra_repos={"xmechbay": "example-org/XMechBay", "claw": "example-org/claw"},
                     claws={"c": {"host": "main", "mechs": ["*"]}}, mech_owner={})
        resources = {"main": healthy_host(hostname="studio-ws04.corp.net")}
        terms = OPS.collect_private_host_terms(cfg, {"hosts": [{"key": "main"}], "sessions": [session("remote-rig", "mech", "M", "idle")]}, resources)
        self.assertIn("studio-ws04.corp.net", terms)
        self.assertIn("studio-ws04", terms)
        self.assertIn("remote-rig", terms)

        cleaned = OPS.sanitize_public_text(prose, private_terms=terms)
        self.assertIn("Contact <redacted-email>.", cleaned)
        self.assertIn("Also <redacted-email>.", cleaned)
        self.assertNotIn(real_email, cleaned)
        self.assertIn("IPs <redacted-ip>. and <redacted-ip>.", cleaned)
        self.assertNotIn(ip_a, cleaned)
        self.assertNotIn(ip_b, cleaned)
        self.assertNotIn("Z" * 20, cleaned)
        self.assertIn("Host <host>.", cleaned)

        rec = OPS.build_recommendation(
            "R-TEST", "P1", "observability", "t", "c", "r", {},
            ["studio-ws04/Repo"], [("match",)], "studio-ws04/Repo", "Title on Studio-WS04", "Body on studio-ws04.",
            {"studio-ws04/Repo": []}, {}, "file", private_terms=terms,
        )
        self.assertEqual(rec["tracking"]["issue_draft"]["repo"], "<host>/Repo")
        md = OPS.render_issue_drafts_md("run-1", [rec], private_terms=terms)
        self.assertNotIn("studio-ws04", md.lower())

    def test_all_rules_self_deduplicate_and_skip_prs_in_open_issues_json(self):
        cfg = config(infra_repos={"xmechbay": "example-org/XMechBay", "claw": "example-org/claw"},
                     claws={"c": {"host": "h1", "repo": "claw", "mechs": ["*"]}}, mech_owner={})
        prs = [{"number": n, "title": f"PR {n}", "draft": True, "updated_at": "2020-01-01T00:00:00Z",
                "mergeable": "UNKNOWN", "review": None, "checks": "FAILURE"} for n in range(1, 7)]
        issues = {
            "AlphaMech": {"repo": "example-org/AlphaMech", "open_issues": 3, "open_prs": 105, "prs": prs},
        }
        payload = {
            "mode": "live",
            "hosts": [{"key": "h1", "reachable": True, "inventory_state": "partial",
                       "errors": ["tmux_probe_failed", "agent_discovery_partial"],
                       "health": {"status": "stale", "process_status": "ok"}}],
            "sessions": [
                session("h1", "claw", "claw", "UNKNOWN", repo="claw", target="T1/1", human_block_kind="draft"),
                session("h1", "mech", "AlphaMech", "Goal stalled", target="P1", transport="process"),
                session("h1", "mech", "BetaMech", "Goal stalled", target="P2", transport="process"),
                session("h1", "mech", "GammaMech", "Goal stalled", target="P3", transport="process"),
                session("h1", "mech", "DeltaMech", "APPROVAL", target="T4/1", agent="agy",
                        skip_permissions=False, agy_work_fixable=True, agy_work_status="fixable"),
                session("h2", "mech", "AlphaMech", "idle", target="T2/1"),
                session("h2", "mech", "BetaMech", "idle", target="T3/1"),
            ],
        }
        guard_variants = [
            {"installed": True, "status": "unrescued", "exit_code": 20, "skipped": {"cap": 1}, "failed": 0, "finished_at": "2099-01-01T00:00:00+00:00"},
            {"installed": True, "status": "incomplete", "exit_code": 30, "skipped": {}, "failed": 0, "unknown": 2, "finished_at": "2099-01-01T00:00:00+00:00"},
            {"installed": False},
        ]
        seen_rules = set()
        for guard in guard_variants:
            resources = {
                "h1": healthy_host(disk={"free_gib": 30.0, "total_gib": 1000.0, "used_pct": 97.0},
                                   swap={"total_gib": 32.0, "used_gib": 29.0},
                                   codex_sessions={"path": "~/.codex/sessions", "exists": True, "gib": 55.0},
                                   claude_cleanup_period_days={".claude": "absent"},
                                   guard=guard),
                "h2": healthy_host(swap={"total_gib": 32.0, "used_gib": 28.0}),
            }
            findings = OPS.analyze(payload, resources, issues, cfg)
            empty_idx = {"example-org/XMechBay": [], "example-org/claw": [], "example-org/AlphaMech": []}
            first_pass = OPS.synthesize_recommendations(payload, resources, issues, findings, cfg,
                                                        open_index=empty_idx, source_mode="file")
            seen_rules |= {r["rule"] for r in first_pass}
            seeded_idx = {"example-org/XMechBay": [], "example-org/claw": [], "example-org/AlphaMech": []}
            for idx_num, rec in enumerate(first_pass, 1):
                draft = rec["tracking"]["issue_draft"]
                # Also inject a PR with the same title first to prove PR entries are ignored
                seeded_idx[draft["repo"]].append({"number": 900 + idx_num, "title": draft["title"], "pull_request": {}})
            pr_only_pass = OPS.synthesize_recommendations(payload, resources, issues, findings, cfg,
                                                          open_index=seeded_idx, source_mode="file")
            self.assertTrue(all(r["tracking"]["status"] == "new_issue" for r in pr_only_pass))

            for idx_num, rec in enumerate(first_pass, 1):
                draft = rec["tracking"]["issue_draft"]
                seeded_idx[draft["repo"]].append({"number": idx_num, "title": draft["title"]})
            second_pass = OPS.synthesize_recommendations(payload, resources, issues, findings, cfg,
                                                         open_index=seeded_idx, source_mode="file")
            untracked = [r["rule"] for r in second_pass if r["tracking"]["status"] != "tracked"]
            self.assertEqual(untracked, [], guard)
        self.assertEqual(len(seen_rules), 13)

    def test_null_host_claw_does_not_match_null_session_and_missing_run_dir_not_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "inner-nulls.json"
            cfg_path.write_text(json.dumps({
                "schema_version": 1,
                "claws": {"broken": None},
                "hosts": {"h1": None},
                "mech_owner": {},
                "repos": {},
            }))
            cfg = OPS.load_config(cfg_path)
            payload = {
                "hosts": None,
                "canonical_mechs": None,
                "stats": None,
                "sessions": [
                    session(None, "claw", "claw", "idle", target="T1/1"),
                    session(None, "mech", "OrphanMech", "idle", target="T2/1"),
                ],
            }
            self.assertEqual(OPS.claw_targets(payload, cfg["claws"]["broken"]), [])
            self.assertIsNone(OPS.claw_for_mech("OrphanMech", {"OrphanMech": payload["sessions"][1:]}, cfg))
            findings = OPS.analyze(payload, {}, {}, cfg)
            titles = [f["title"] for f in findings]
            self.assertIn("claw 'broken' has no host", titles)
            self.assertIn("claw broken has no live session on None", titles)
            self.assertIn("| OrphanMech |", OPS.render_report("r-orphan", payload, {}, {}, findings, cfg))

            missing_run = tmp_path / "does-not-exist"
            with self.assertRaises(SystemExit):
                OPS.plan(missing_run, cfg)
            self.assertFalse(missing_run.exists())
            with self.assertRaises(SystemExit):
                OPS.recommend(missing_run, cfg, no_github=True)
            self.assertFalse(missing_run.exists())


class TwoFleetRoleRoutingTests(unittest.TestCase):
    def test_empty_mechs_list_never_acts_as_catch_all(self):
        cfg = config(
            claws={
                "a-maintainer": {"host": "h1", "repo": "claw", "mechs": []},
                "b-supervisor": {"host": "h1", "repo": "claw", "mechs": ["*"]},
            },
            mech_owner={},
        )
        rows = [
            session("h1", "claw", "claw", "idle", repo="claw", target="T1/1"),
            session("h1", "mech", "AlphaMech", "idle", target="T2/1"),
        ]
        by = OPS.mech_sessions(rows)
        self.assertEqual(OPS.claw_mechs(cfg["claws"]["a-maintainer"]), [])
        self.assertEqual(OPS.claw_for_mech("AlphaMech", by, cfg), "b-supervisor")

    def test_two_fleet_four_claw_workload_routing_and_plan_resolution(self):
        cfg = config(
            hosts={
                "laptop-a": {"tmux_session": "claw-primary", "watch": ["~/work/DiscoverMech/.temp"]},
                "laptop-b": {"watch": ["~/work/HighPrMech/.temp"]},
            },
            claws={
                "io-discovery": {
                    "host": "laptop-b",
                    "label": "IO discovery supervisor",
                    "repo": "sample-claw",
                    "mechs": ["*"],
                    "target_hint": "T10/1",
                    "roles": ["discovery_supervisor"],
                },
                "compute-steward": {
                    "host": "laptop-a",
                    "label": "Compute stewardship supervisor",
                    "repo": "sample-claw",
                    "mechs": ["*"],
                    "tmux_session": "claw-primary",
                    "roles": ["stewardship_supervisor"],
                },
                "compute-infra": {
                    "host": "laptop-a",
                    "label": "Compute infrastructure supervisor",
                    "repo": "sample-claw",
                    "mechs": ["BootstrapMech"],
                    "tmux_session": "claw-secondary",
                    "roles": ["infrastructure_supervisor"],
                },
                "io-closure-cleanup": {
                    "host": "laptop-b",
                    "label": "IO closure steward and maintainer",
                    "repo": "sample-claw",
                    "mechs": [],
                    "target_hint": "T20/1",
                    "roles": ["closure_steward", "fleet_maintainer"],
                },
            },
            mech_owner={},
            thresholds={"non_working_sessions_warn": 3},
        )
        payload = {
            "mode": "live",
            "generated_at": "2026-11-15T20:00:00Z",
            "hosts": [
                {"key": "laptop-a", "reachable": True, "errors": [], "health": {"status": "ok", "process_status": "ok"}},
                {"key": "laptop-b", "reachable": True, "errors": ["tmux_probe_failed"], "health": {"status": "ok", "process_status": "ok"}},
                {"key": "workstation-local", "reachable": False, "errors": ["ssh_probe_timed_out"], "last_reachable": None},
            ],
            "canonical_mechs": [
                "DiscoverMech", "HighPrMech", "HighIssueMech", "SingleFailMech",
                "CohortFailMech", "BootstrapMech", "UnobservedMech",
            ],
            "sessions": [
                session("laptop-a", "claw", "sample-claw", "idle", repo="sample-claw", target="%1",
                        tmux="claw-primary", window="primary", tty="ttys001"),
                session("laptop-a", "claw", "sample-claw", "idle", repo="sample-claw", target="%2",
                        tmux="claw-secondary", window="primary", tty="ttys002"),
                session("laptop-b", "claw", "sample-claw", "idle", repo="sample-claw", target="T10/1", tty="ttys003"),
                session("laptop-b", "claw", "sample-claw", "idle", repo="sample-claw", target="T20/1", tty="ttys004"),
                session("laptop-a", "mech", "DiscoverMech", "idle", target="T101/1"),
                session("laptop-b", "mech", "DiscoverMech", "idle", target="T102/1"),
                session("laptop-a", "mech", "HighPrMech", "Goal stalled", target="T103/1"),
                session("laptop-a", "mech", "HighIssueMech", "Working", target="T104/1"),
                session("laptop-b", "mech", "SingleFailMech", "Working", target="T105/1"),
                session("laptop-a", "mech", "CohortFailMech", "Goal stalled", target="T106/1"),
                session("laptop-b", "mech", "BootstrapMech", "idle", target="T107/1"),
                session("laptop-b", "mech", "UnobservedMech", "idle", target="T108/1"),
            ],
        }
        resources = {
            "laptop-a": healthy_host(
                swap={"total_gib": 32.0, "used_gib": 30.0},
                watched=[{"path": "~/work/DiscoverMech/.temp", "exists": True, "gib": 150.0}],
            ),
            "laptop-b": healthy_host(
                swap={"total_gib": 24.0, "used_gib": 22.0},
                codex_sessions={"path": "~/.codex/sessions", "exists": True, "gib": 75.0},
                watched=[{"path": "~/work/HighPrMech/.temp", "exists": True, "gib": 160.0}],
            ),
            "workstation-local": {"error": "probe timeout"},
        }
        cohort_prs = [{"number": n, "title": f"Fail {n}", "draft": True, "updated_at": "2026-11-14T00:00:00Z",
                       "mergeable": "UNKNOWN", "review": None, "checks": "FAILURE"} for n in range(1, 9)]
        issues = {
            "DiscoverMech": {
                "repo": "example-org/DiscoverMech",
                "open_issues": 14,
                "open_prs": 3,
                "prs": [
                    {"number": 11, "title": "Unreviewed green", "draft": False, "updated_at": "2026-11-15T00:00:00Z",
                     "mergeable": "MERGEABLE", "review": None, "checks": "SUCCESS"},
                    {"number": 12, "title": "Approved green", "draft": False, "updated_at": "2026-11-15T00:00:00Z",
                     "mergeable": "MERGEABLE", "review": "APPROVED", "checks": "SUCCESS"},
                    {"number": 13, "title": "Old draft", "draft": True, "updated_at": "2026-09-01T00:00:00Z",
                     "mergeable": "MERGEABLE", "review": None, "checks": None},
                ],
            },
            "HighPrMech": {"repo": "example-org/HighPrMech", "open_issues": 20, "open_prs": 40, "prs": []},
            "HighIssueMech": {"repo": "example-org/HighIssueMech", "open_issues": 150, "open_prs": None, "prs": []},
            "SingleFailMech": {
                "repo": "example-org/SingleFailMech",
                "open_issues": 10,
                "open_prs": 1,
                "prs": [{"number": 21, "title": "Broken", "draft": False, "updated_at": "2026-11-15T00:00:00Z",
                         "mergeable": "MERGEABLE", "review": None, "checks": "FAILURE"}],
            },
            "CohortFailMech": {"repo": "example-org/CohortFailMech", "open_issues": 12, "open_prs": 10, "prs": cohort_prs},
            "BootstrapMech": {"repo": "example-org/BootstrapMech", "open_issues": 0, "open_prs": 0, "prs": []},
            "UnobservedMech": {"repo": "example-org/UnobservedMech", "error": "gh timeout"},
        }

        findings = OPS.analyze(payload, resources, issues, cfg)
        self.assertNotIn("_live_claws", cfg)
        by_title = {f["title"]: f for f in findings}

        self.assertEqual(by_title["DiscoverMech: no session is working"]["owner"], {"kind": "claw", "key": "io-discovery"})
        self.assertIn("source discovery", by_title["DiscoverMech: no session is working"]["action"])
        self.assertEqual(by_title["HighPrMech on laptop-a: goal stalled"]["owner"], {"kind": "claw", "key": "compute-steward"})
        self.assertEqual(by_title["HighIssueMech: 150 open issues, 0 open PRs"]["owner"], {"kind": "claw", "key": "compute-steward"})
        self.assertEqual(by_title["SingleFailMech: 1 PRs with failing checks"]["owner"], {"kind": "claw", "key": "compute-steward"})
        self.assertEqual(by_title["CohortFailMech: 8 PRs with failing checks"]["owner"], {"kind": "claw", "key": "compute-infra"})
        self.assertEqual(by_title["CohortFailMech on laptop-a: goal stalled"]["owner"], {"kind": "claw", "key": "compute-infra"})
        # Pinned BootstrapMech routes to compute-infra and never receives discovery-lane action text when idle
        self.assertEqual(by_title["BootstrapMech: no session is working"]["owner"], {"kind": "claw", "key": "compute-infra"})
        self.assertNotIn("source discovery", by_title["BootstrapMech: no session is working"]["action"])
        self.assertEqual(by_title["BootstrapMech: no session is working"]["evidence"]["mode"], "pinned")
        # UnobservedMech on laptop-b (where io-discovery runs) still routes to compute-steward, never blind discovery
        self.assertEqual(by_title["UnobservedMech: no session is working"]["owner"], {"kind": "claw", "key": "compute-steward"})

        self.assertEqual(by_title["DiscoverMech: 2 PRs mergeable with green checks"]["owner"], {"kind": "user", "key": "merges"})
        self.assertEqual(by_title["DiscoverMech: 2 PRs mergeable with green checks"]["evidence"]["prs"], [11, 12])
        self.assertEqual(by_title["DiscoverMech: 1 green PRs awaiting closure-steward diff review"]["owner"],
                         {"kind": "claw", "key": "io-closure-cleanup"})
        self.assertEqual(by_title["DiscoverMech: 1 green PRs awaiting closure-steward diff review"]["evidence"]["prs"], [11])
        self.assertEqual(by_title["DiscoverMech: 1 draft PRs untouched for 14+ days"]["owner"],
                         {"kind": "claw", "key": "io-closure-cleanup"})

        # Host-local laptop-b hygiene routes to io-closure-cleanup; coordinator/cross-host & laptop-a stay on XMechBay
        self.assertEqual(by_title["laptop-b: swap 22.0 of 24.0 GiB in use"]["owner"], {"kind": "claw", "key": "io-closure-cleanup"})
        self.assertEqual(by_title["laptop-b: 75.0 GiB of Codex session logs"]["owner"], {"kind": "claw", "key": "io-closure-cleanup"})
        self.assertEqual(by_title["laptop-b: 160.0 GiB in a watched path"]["owner"], {"kind": "claw", "key": "io-closure-cleanup"})
        # DiscoverMech's primary writer is discovery-only, so its watched-path retention re-routes to the steward on laptop-a
        self.assertEqual(by_title["laptop-a: 150.0 GiB in a watched path"]["owner"], {"kind": "claw", "key": "compute-steward"})
        self.assertEqual(by_title["1 Mechs have live sessions on multiple hosts"]["owner"], {"kind": "xmechbay", "key": "maintenance"})
        self.assertEqual(by_title["UnobservedMech: GitHub query failed"]["owner"], {"kind": "xmechbay", "key": "maintenance"})
        self.assertEqual(by_title["laptop-a: swap 30.0 of 32.0 GiB in use"]["owner"], {"kind": "xmechbay", "key": "maintenance"})
        self.assertEqual(by_title["workstation-local: session collection unreachable"]["owner"], {"kind": "xmechbay", "key": "maintenance"})
        self.assertEqual(by_title["workstation-local: resource probe failed"]["owner"], {"kind": "xmechbay", "key": "maintenance"})

        report = OPS.render_report("run-two-fleet", payload, resources, issues, findings, cfg)
        self.assertIn("### Claw roles", report)
        self.assertIn("| DiscoverMech | discover |", report)
        self.assertIn("| CohortFailMech | infra |", report)
        self.assertIn("| BootstrapMech | pinned |", report)
        self.assertIn("| UnobservedMech | unknown |", report)

        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run-two-fleet"
            run.mkdir()
            (run / "sessions.json").write_text(json.dumps(payload))
            (run / "findings.json").write_text(json.dumps(findings))
            summary = OPS.plan(run, cfg)
            for claw_key in ("io-discovery", "compute-steward", "compute-infra", "io-closure-cleanup"):
                self.assertIn(claw_key, summary["claws"])
                self.assertTrue(summary["claws"][claw_key]["target_resolved"], summary["claws"][claw_key])
            dispatch = (run / "plan/DISPATCH.md").read_text()
            self.assertIn("XMECHBAY_TMUX_SESSION=claw-primary", dispatch)
            self.assertIn("XMECHBAY_TMUX_SESSION=claw-secondary", dispatch)
            self.assertIn("fleet-ops/compute-steward/run-two-fleet/brief.md", dispatch)
            self.assertIn("fleet-ops/compute-infra/run-two-fleet/brief.md", dispatch)
            self.assertIn("## Role boundaries", (run / "plan/briefs/io-discovery.md").read_text())
            self.assertIn("Never merge, push to another session's branch", (run / "plan/briefs/io-closure-cleanup.md").read_text())

    def test_sibling_claw_death_role_fallbacks_closure_scoping_and_cohort_guards(self):
        cfg = config(
            infra_repos={"xmechbay": "example-org/XMechBay", "claw": "example-org/claw"},
            claws={
                "compute-steward": {
                    "host": "laptop-a", "repo": "sample-claw", "mechs": ["*"],
                    "tmux_session": "claw-primary", "roles": ["stewardship_supervisor"],
                },
                "compute-infra": {
                    "host": "laptop-a", "repo": "sample-claw", "mechs": ["BootstrapMech"],
                    "tmux_session": "claw-secondary", "roles": ["infrastructure_supervisor"],
                },
                "io-discovery": {
                    "host": "laptop-b", "repo": "sample-claw", "mechs": ["*"],
                    "target_hint": "T10/1", "roles": ["discovery_supervisor"],
                },
                "io-closure": {
                    "host": "laptop-b", "repo": "sample-claw", "mechs": ["ScopedMech"],
                    "target_hint": "T20/1", "roles": ["closure_steward"],
                },
            },
            mech_owner={"ScopedMech": "io-closure"},  # invalid non-writer mech_owner must warn and fall back
            thresholds={"pr_backlog_warn": 200},
        )
        # claw-secondary and T20/1 are absent while siblings claw-primary and T10/1 stay alive
        partial_payload = {
            "hosts": [{"key": "laptop-a", "reachable": True, "errors": [], "health": {"status": "ok", "process_status": "ok"}}],
            "sessions": [
                session("laptop-a", "claw", "sample-claw", "idle", repo="sample-claw", target="%1",
                        tmux="claw-primary", window="primary", tty="ttys001"),
                session("laptop-b", "claw", "sample-claw", "idle", repo="sample-claw", target="T10/1", tty="ttys003"),
                session("laptop-a", "mech", "CohortFailMech", "Goal stalled", target="T101/1"),
                session("laptop-b", "mech", "ScopedMech", "idle", target="T102/1"),
            ],
        }
        cohort_prs = [{"number": n, "title": f"Fail {n}", "draft": True, "updated_at": "2026-11-14T00:00:00Z",
                       "mergeable": "UNKNOWN", "review": None, "checks": "FAILURE"} for n in range(1, 7)]
        green_100 = [{"number": n, "title": f"Green {n}", "draft": False, "updated_at": "2026-11-15T00:00:00Z",
                      "mergeable": "MERGEABLE", "review": None, "checks": "SUCCESS"} for n in range(1, 101)]
        issues = {
            "CohortFailMech": {"repo": "example-org/CohortFailMech", "open_issues": 2, "open_prs": 6, "prs": cohort_prs},
            "ScopedMech": {"repo": "example-org/ScopedMech", "open_issues": 1, "open_prs": 1, "prs": green_100[:1]},
            "TruncatedMech": {"repo": "example-org/TruncatedMech", "open_issues": 1, "open_prs": 120, "prs": green_100},
        }
        live = OPS.live_claws(partial_payload["sessions"], cfg)
        self.assertEqual(live, {"compute-steward", "io-discovery"})
        self.assertEqual(OPS.mech_mode("TruncatedMech", issues["TruncatedMech"], cfg["thresholds"]), "steward")

        findings = OPS.analyze(partial_payload, {}, issues, cfg)
        by_title = {f["title"]: f for f in findings}
        # Missing sibling claws are flagged even though another claw runs on the same host
        self.assertIn("claw compute-infra has no live session on laptop-a", by_title)
        self.assertIn("claw io-closure has no live session on laptop-b", by_title)
        # Dead compute-infra falls back to live compute-steward for CohortFailMech
        self.assertEqual(by_title["CohortFailMech: 6 PRs with failing checks"]["owner"], {"kind": "claw", "key": "compute-steward"})
        # Non-writer io-closure never captures writer ownership or pinned lane of ScopedMech
        self.assertIn("mech_owner assigns ScopedMech to non-writer claw 'io-closure'", by_title)
        self.assertEqual(OPS.mech_lane_label("ScopedMech", cfg, issues=issues), "discover")
        self.assertEqual(by_title["ScopedMech: no session is working"]["owner"], {"kind": "claw", "key": "io-discovery"})

        recs = OPS.synthesize_recommendations(partial_payload, {}, issues, findings, cfg, source_mode="disabled")
        by_rule = {r["rule"]: r for r in recs}
        self.assertEqual(by_rule["R-CLAW-DISPATCH"]["evidence"]["dead_claws"], ["compute-infra", "io-closure"])

        # Combined supervisor + closure_steward reviews green PRs fleet-wide unless closure_mechs narrows it;
        # accept_infra_cohorts=False keeps cohorts on stewardship_supervisor
        combined_cfg = config(
            claws={
                "steward": {"host": "h1", "repo": "claw", "mechs": ["*"], "roles": ["stewardship_supervisor"]},
                "infra-closure": {
                    "host": "h2", "repo": "claw", "mechs": ["BootstrapMech"], "accept_infra_cohorts": False,
                    "roles": ["infrastructure_supervisor", "closure_steward"],
                },
            },
            mech_owner={},
        )
        live_both = {"steward", "infra-closure"}
        self.assertEqual(OPS.claw_for_mech("CohortFailMech", {}, combined_cfg, live_both, issues=issues), "steward")
        self.assertEqual(OPS.claw_for_mech("BootstrapMech", {}, combined_cfg, live_both, issues=issues), "infra-closure")
        self.assertEqual(OPS.closure_claw_for_mech("ScopedMech", combined_cfg, live=live_both), "infra-closure")

    def test_role_config_validation_and_dead_role_claw_fallback(self):
        cfg = config(
            claws={
                "bad-claw": {
                    "host": "h1", "mechs": "not-a-list", "closure_mechs": [""],
                    "accept_infra_cohorts": "false", "roles": ["unknown_role", ""], "tmux_session": "bad:name",
                },
                "dup-1": {"host": "h1", "mechs": ["*"], "roles": ["discovery_supervisor"]},
                "dup-2": {"host": "h1", "mechs": ["*"], "roles": ["discovery_supervisor"]},
                "offline-closure": {"host": "h2", "repo": "claw-off", "mechs": [], "roles": ["closure_steward", "fleet_maintainer"]},
                "live-steward": {"host": "h1", "repo": "claw-live", "mechs": ["*"], "roles": ["stewardship_supervisor"]},
            },
            mech_owner={},
        )
        payload = {
            "hosts": [{"key": "h2", "reachable": True, "errors": ["tmux_probe_failed"], "health": {"status": "ok", "process_status": "ok"}}],
            "sessions": [session("h1", "claw", "claw-live", "idle", repo="claw-live", target="T1/1")],
        }
        issues = {
            "StaleMech": {
                "repo": "example-org/StaleMech",
                "open_issues": 5,
                "open_prs": 30,
                "prs": [
                    {"number": 1, "title": "Green", "draft": False, "updated_at": "2026-11-15T00:00:00Z",
                     "mergeable": "MERGEABLE", "review": None, "checks": "SUCCESS"},
                    {"number": 2, "title": "Stale draft", "draft": True, "updated_at": "2026-09-01T00:00:00Z",
                     "mergeable": "MERGEABLE", "review": None, "checks": None},
                ],
            }
        }
        findings = OPS.analyze(payload, {}, issues, cfg)
        by_title = {f["title"]: f for f in findings}
        self.assertIn("claw 'bad-claw' mechs must be a list of non-empty strings", by_title)
        self.assertIn("claw 'bad-claw' closure_mechs must be a list of non-empty strings", by_title)
        self.assertIn("claw 'bad-claw' accept_infra_cohorts must be a boolean", by_title)
        self.assertIn("claw 'bad-claw' roles must be a list of non-empty strings", by_title)
        self.assertIn("claw 'bad-claw' names unknown role 'unknown_role'", by_title)
        self.assertIn("claw 'bad-claw' tmux_session must be a valid session name", by_title)
        self.assertIn("host 'h1' assigns role 'discovery_supervisor' to multiple claws (dup-1, dup-2)", by_title)
        # Dead offline-closure claw does not capture h2 maintenance, green PR review, or stale drafts
        self.assertEqual(by_title["h2: session collection partial (tmux_probe_failed)"]["owner"], {"kind": "xmechbay", "key": "maintenance"})
        self.assertNotIn("StaleMech: 1 green PRs awaiting closure-steward diff review", by_title)
        self.assertEqual(by_title["StaleMech: 1 draft PRs untouched for 14+ days"]["owner"], {"kind": "claw", "key": "live-steward"})


class DashboardBlockerAndHtmlTests(unittest.TestCase):
    def test_observe_dashboard_html_extracts_payload_and_guards_errors(self):
        sys.path.insert(0, str(OPS.STATUS_SCRIPTS))
        import fleet_dashboard

        payload = example_payload()
        payload["sessions"][0]["activity"] = "Check </script> tag safety & escaping"
        html_doc = fleet_dashboard.render_dashboard_html(payload, csrf_token="", static_export=True)
        extracted = OPS.extract_dashboard_html_payload(html_doc)
        self.assertEqual(len(extracted["sessions"]), len(payload["sessions"]))
        self.assertEqual(extracted["sessions"][0]["activity"], "Check </script> tag safety & escaping")

        slash_escaped = '<!doctype html><script id="initial-payload" type="application/json">{"sessions":[{"activity":"a<\\/script>b"}]}</script>'
        self.assertEqual(OPS.extract_dashboard_html_payload(slash_escaped)["sessions"][0]["activity"], "a</script>b")

        for bad_html in ("<html><body>no script</body></html>",
                         '<script id="initial-payload">{bad json}</script>',
                         '<script id="initial-payload">["not-an-object"]</script>',
                         '<script id="initial-payload">{"hosts": []}</script>'):
            with self.assertRaises(SystemExit):
                OPS.extract_dashboard_html_payload(bad_html)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "fleet-ops.json"
            data = json.loads((EXAMPLES / "fleet-ops.json").read_text())
            data["fleet_status_config"] = str(EXAMPLES / "fleet-hosts.json")
            cfg_path.write_text(json.dumps(data))
            html_path = tmp_path / "dashboard-latest.html"
            html_path.write_text(html_doc)
            run = tmp_path / "run-html"
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc = OPS.main([
                    "--config", str(cfg_path), "observe",
                    "--dashboard-html", str(html_path),
                    "--resources-json", str(EXAMPLES / "fleet-ops-resources.json"),
                    "--no-issues", "--out", str(run),
                ])
                self.assertEqual(rc, 0)
                with self.assertRaises(SystemExit):
                    OPS.main([
                        "--config", str(cfg_path), "observe",
                        "--dashboard-html", str(html_path),
                        "--dashboard-url", "http://127.0.0.1:8765",
                        "--no-issues", "--out", str(tmp_path / "run-conflict"),
                    ])
            saved = json.loads((run / "sessions.json").read_text())
            self.assertEqual(len(saved["sessions"]), len(payload["sessions"]))

    def test_three_way_human_blockers_decisions_order_dispatch_guards_and_agy_work_rec(self):
        cfg = config(
            infra_repos={"xmechbay": "example-org/XMechBay", "claw": "example-org/claw"},
            claws={
                "claw-pasted": {"host": "h1", "repo": "claw-pasted", "mechs": ["AlphaMech"]},
                "claw-reply": {"host": "h1", "repo": "claw-reply", "mechs": ["BetaMech"]},
                "claw-subapproval": {"host": "h1", "repo": "claw-sub", "mechs": ["GammaMech"]},
                "claw-ready": {"host": "h2", "repo": "claw-ready", "mechs": ["*"]},
            },
            mech_owner={},
            thresholds={"idle_sessions_warn": 2},
        )
        rows = [
            # Claws blocked by pasted prompt, agent message, and subagent approval vs ready claw
            session("h1", "claw", "claw-pasted", "idle", repo="claw-pasted", target="T1/1",
                    human_block_kind="pasted_prompt", is_pasted_prompt=True, flags=["draft", "pasted-prompt"],
                    composer_text="[Pasted text #1 +18 lines]"),
            session("h1", "claw", "claw-reply", "idle", repo="claw-reply", target="T2/1",
                    human_block_kind="agent_message", flags=["agent-message"],
                    agent_message="Should I open the PR for BetaMech?"),
            session("h1", "claw", "claw-sub", "Working", repo="claw-sub", target="T3/1",
                    flags=["subagent-approval"], keystroke_hint="1 / 2 / 3"),
            session("h2", "claw", "claw-ready", "idle", repo="claw-ready", target="T4/1"),
            # Mechs with all 3 human blocker classes + agy-work fixable vs already enabled
            session("h1", "mech", "AlphaMech", "APPROVAL", target="T10/1", agent="agy",
                    human_block_kind="keystroke", skip_permissions=False,
                    agy_work_fixable=True, agy_work_status="fixable",
                    keystroke_hint="1 / y / n", activity="Allow run_command pytest?"),
            session("h1", "mech", "BetaMech", "APPROVAL", target="T11/1", agent="agy",
                    human_block_kind="keystroke", skip_permissions=True,
                    agy_work_fixable=False, agy_work_status="already_enabled",
                    keystroke_hint="y / n", activity="Approve git push origin --delete?"),
            session("h2", "mech", "GammaMech", "idle", target="%1", tmux="fleet", window="gamma",
                    human_block_kind="agent_message", flags=["agent-message"],
                    agent_message="Ready to merge PR #42; reply yes or no."),
            session("h2", "mech", "DeltaMech", "UNKNOWN", target="T12/1",
                    human_block_kind="pasted_prompt", is_pasted_prompt=True, flags=["draft", "pasted-prompt"],
                    composer_text="Audit open curation issues\nand summarize priorities"),
            session("h2", "mech", "EpsilonMech", "idle", target="T13/1",
                    human_block_kind="pasted_prompt", is_pasted_prompt=False, flags=["draft"],
                    composer_text="check status"),
            session("h2", "mech", "StalledMech", "Goal stalled", target="T14/1"),
            # Non-Mech session with agent_message
            session("h2", "other", "ExampleTool", "idle", target="T15/1",
                    human_block_kind="agent_message", flags=["agent-message"],
                    agent_message="Confirm export target directory?"),
        ]
        payload = {
            "mode": "live",
            "generated_at": "2026-11-16T23:00:00Z",
            "hosts": [{"key": "h1", "reachable": True, "errors": [], "health": {"status": "ok", "process_status": "ok"}},
                      {"key": "h2", "reachable": True, "errors": [], "health": {"status": "ok", "process_status": "ok"}}],
            "canonical_mechs": ["AlphaMech", "BetaMech", "GammaMech", "DeltaMech", "EpsilonMech", "StalledMech", "DormantMech"],
            "sessions": rows,
        }
        issues = {
            "StalledMech": {
                "repo": "example-org/StalledMech", "open_issues": 1, "open_prs": 1,
                "prs": [{"number": 7, "title": "Green PR", "draft": False, "updated_at": "2026-11-16T00:00:00Z",
                         "mergeable": "MERGEABLE", "review": None, "checks": "SUCCESS"}],
            }
        }
        findings = OPS.analyze(payload, {}, issues, cfg)
        by_title = {f["title"]: f for f in findings}

        # Human-blocked Mechs do not trigger false "no session is working", and blocked idle rows do not count as idle sprawl
        for m in ("AlphaMech", "BetaMech", "GammaMech", "DeltaMech", "EpsilonMech"):
            self.assertNotIn(f"{m}: no session is working", by_title)
        self.assertFalse(any("idle Mech/claw sessions" in t for t in by_title), list(by_title))

        # Verify owners and tailored actions across all 3 blocker classes
        alpha_f = by_title["AlphaMech on h1 waits for a human (APPROVAL)"]
        self.assertEqual(alpha_f["owner"], {"kind": "user", "key": "prompt"})
        self.assertTrue(alpha_f["evidence"]["agy_work_fixable"])
        self.assertIn("agy-work -c", alpha_f["action"])
        self.assertIn("1 / y / n", alpha_f["action"])

        beta_f = by_title["BetaMech on h1 waits for a human (APPROVAL)"]
        self.assertFalse(beta_f["evidence"].get("agy_work_fixable", False))
        self.assertIn("already running agy-work, stopped on a standing Ask rule", beta_f["action"])

        gamma_f = by_title["GammaMech on h2 awaits a user reply (%1)"]
        self.assertEqual(gamma_f["owner"], {"kind": "user", "key": "agent-message"})
        self.assertIn("tmux fleet:gamma", gamma_f["action"])
        self.assertIn("Ready to merge PR #42", gamma_f["action"])

        delta_f = by_title["DeltaMech on h2 has a pasted prompt not running (T12/1)"]
        self.assertEqual(delta_f["owner"], {"kind": "user", "key": "draft"})
        self.assertIn("NOT running", delta_f["action"])

        eps_f = by_title["EpsilonMech on h2 has an unsent composer draft (T13/1)"]
        self.assertEqual(eps_f["owner"], {"kind": "user", "key": "draft"})

        other_f = by_title["other session ExampleTool on h2 awaits a user reply (T15/1)"]
        self.assertEqual(other_f["owner"], {"kind": "user", "key": "agent-message"})

        # Verify REPORT.md annotations and Human blockers summary
        report = OPS.render_report("run-hb", payload, {}, issues, findings, cfg)
        self.assertIn("Human blockers: 9 (3 keystroke/TUI prompts [1 fixable via agy-work -c], 3 agent messages awaiting reply, 3 pasted/unsent composer prompts).", report)
        self.assertIn("h1: APPROVAL [agy-work fixable]", report)
        self.assertIn("h2: idle [awaiting reply]", report)
        self.assertIn("h2: UNKNOWN [pasted not running]", report)
        self.assertIn("h2: idle [draft]", report)

        # Verify choose_target guards on pasted_prompt, agent_message, and subagent-approval claws
        for c_key, expected_reason in (
            ("claw-pasted", "has a pasted prompt not running"),
            ("claw-reply", "awaits a user reply"),
            ("claw-subapproval", "waits for a human (subagent-approval)"),
        ):
            t_list = OPS.claw_targets(payload, cfg["claws"][c_key])
            chosen, reason = OPS.choose_target(t_list, cfg["claws"][c_key], "fleet")
            self.assertIsNone(chosen, c_key)
            self.assertIn(expected_reason, reason)

        # Verify plan() DECISIONS.md ordering and prepared claw brief summary
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run-hb"
            run.mkdir()
            (run / "sessions.json").write_text(json.dumps(payload))
            (run / "issues.json").write_text(json.dumps(issues))
            (run / "findings.json").write_text(json.dumps(findings))
            summary = OPS.plan(run, cfg)
            self.assertTrue(summary["claws"]["claw-ready"]["target_resolved"])
            decisions_md = (run / "plan/DECISIONS.md").read_text()
            headings = [line for line in decisions_md.splitlines() if line.startswith("## ")]
            self.assertEqual(headings, [
                "## 1. Pasted / unsent prompts not running (press Enter or clear)",
                "## 2. Antigravity approvals fixable via agy-work -c",
                "## 3. Interactive TUI prompts & keystrokes",
                "## 4. Agent messages awaiting your plain-text reply",
                "## 5. PR merges & fleet scope",
                "## Prepared claw briefs (`DISPATCH.md`)",
            ])
            self.assertIn("Ready for canary-first dispatch after approval: `claw-ready`", decisions_md)

            rec_summary = OPS.recommend(run, cfg, open_issues_json=None, no_github=True)
            self.assertGreaterEqual(rec_summary["total"], 2)
            full_recs = json.loads((run / "recommendations/recommendations.json").read_text())["recommendations"]
            by_rule = {r["rule"]: r for r in full_recs}
            self.assertIn("R-AGY-WORK-PERMISSIONS", by_rule)
            self.assertEqual(by_rule["R-AGY-WORK-PERMISSIONS"]["evidence"]["count"], 1)
            self.assertEqual(by_rule["R-CLAW-DISPATCH"]["evidence"]["reply_claws"], ["h1:T2/1"])
            drafts_md = (run / "recommendations/ISSUE_DRAFTS.md").read_text()
            self.assertNotIn("@", drafts_md)
            self.assertNotIn("h1", drafts_md)
            self.assertNotIn("h2", drafts_md)

        # Non-subagent keystroke_prompt row preserves its own status/PROMPT label in choose_target
        non_sub_payload = {
            "sessions": [
                session("h1", "claw", "claw-custom", "idle", repo="claw-custom", target="T9/1",
                        human_block_kind="keystroke", flags=[]),
            ],
        }
        non_sub_claw = {"host": "h1", "repo": "claw-custom"}
        non_sub_targets = OPS.claw_targets(non_sub_payload, non_sub_claw)
        chosen_ns, reason_ns = OPS.choose_target(non_sub_targets, non_sub_claw, "fleet")
        self.assertIsNone(chosen_ns)
        self.assertNotIn("subagent-approval", reason_ns)
        self.assertIn("waits for a human (idle)", reason_ns)


class IssueBacklogDiscoveryAndMergeAuthorityTests(unittest.TestCase):
    """Synthetic claws and Mechs: an issues-only backlog may stay in the discover lane when the
    deployment opts in, and a closure steward's briefs reflect an explicit merge_authority."""

    CLAWS = {
        "io-discovery": {"host": "laptop-b", "repo": "sample-claw", "mechs": ["*"], "roles": ["discovery_supervisor"]},
        "compute-steward": {"host": "laptop-a", "repo": "sample-claw", "mechs": ["*"], "roles": ["stewardship_supervisor"]},
        "compute-closure": {"host": "laptop-a", "repo": "sample-claw", "mechs": [],
                            "roles": ["closure_steward", "fleet_maintainer"], "merge_authority": "after_per_pr_review"},
    }
    ISSUES = {"IssueHeavyMech": {"repo": "example-org/IssueHeavyMech", "open_issues": 400, "open_prs": 4, "prs": [
        {"number": n, "draft": False, "mergeable": "MERGEABLE", "checks": "SUCCESS", "review": None,
         "updated_at": "2026-01-01T00:00:00Z"} for n in range(1, 5)]}}

    def cfg(self, opt_in):
        return config(claws=self.CLAWS, mech_owner={}, thresholds={"discover_ignores_issue_backlog": opt_in})

    def test_issue_backlog_keeps_steward_lane_by_default(self):
        cfg = self.cfg(False)
        self.assertEqual(OPS.mech_mode("IssueHeavyMech", self.ISSUES["IssueHeavyMech"], cfg["thresholds"]), "steward")
        self.assertEqual(OPS.claw_for_mech("IssueHeavyMech", {}, cfg, issues=self.ISSUES), "compute-steward")

    def test_opt_in_routes_writer_to_discovery_and_issues_to_triage_only(self):
        cfg = self.cfg(True)
        self.assertEqual(OPS.mech_mode("IssueHeavyMech", self.ISSUES["IssueHeavyMech"], cfg["thresholds"]), "discover")
        self.assertEqual(OPS.claw_for_mech("IssueHeavyMech", {}, cfg, issues=self.ISSUES), "io-discovery")
        found = [f for f in OPS.backlog_findings(self.ISSUES, cfg, {}) if "open issues" in f["title"]]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["owner"], OPS.owner("claw", "compute-steward"))
        self.assertIn("do not edit record files", found[0]["action"])

    def test_opt_in_never_overrides_pr_cap_or_failing_checks(self):
        cfg = self.cfg(True)
        over_cap = dict(self.ISSUES["IssueHeavyMech"], open_prs=30)
        self.assertEqual(OPS.mech_mode("IssueHeavyMech", over_cap, cfg["thresholds"]), "steward")
        failing = dict(self.ISSUES["IssueHeavyMech"])
        failing["prs"] = [dict(p, checks="FAILURE") if p["number"] == 1 else p for p in failing["prs"]]
        self.assertEqual(OPS.mech_mode("IssueHeavyMech", failing, cfg["thresholds"]), "steward")

    def test_merge_authority_changes_closure_brief_and_goal_only_for_that_claw(self):
        cfg = self.cfg(False)
        closure = cfg["claws"]["compute-closure"]
        brief = OPS.render_brief("r1", "compute-closure", closure, [], "~/out", cfg["thresholds"])
        self.assertIn("owner-granted merge authority", brief)
        self.assertIn("--match-head-commit", brief)
        self.assertIn("No merges except under the closure lane's merge authority above", brief)
        self.assertIn("merges only as the brief's merge authority allows",
                      OPS.render_goal("r1", "~/out/brief.md", "~/out", merge_authority=OPS.has_merge_authority(closure)))
        steward = OPS.render_brief("r1", "compute-steward", cfg["claws"]["compute-steward"], [], "~/out", cfg["thresholds"])
        self.assertIn("- No merges, no answering", steward)
        self.assertNotIn("merge authority", steward)
        self.assertIn(", no merges,", OPS.render_goal("r1", "~/out/brief.md", "~/out"))

    def test_merge_authority_is_validated(self):
        claws = dict(self.CLAWS)
        claws["compute-closure"] = dict(claws["compute-closure"], merge_authority="always")
        claws["compute-steward"] = dict(claws["compute-steward"], merge_authority="after_per_pr_review")
        cfg = config(claws=claws, mech_owner={})
        titles = [f["title"] for f in OPS.config_findings(cfg)]
        self.assertTrue(any("compute-closure" in t and "merge_authority must be one of" in t for t in titles))
        self.assertTrue(any("compute-steward" in t and "without the closure_steward role" in t for t in titles))
        self.assertFalse(OPS.has_merge_authority(cfg["claws"]["compute-closure"]))
        self.assertFalse(OPS.has_merge_authority(cfg["claws"]["compute-steward"]))
        brief = OPS.render_brief("r1", "compute-closure", cfg["claws"]["compute-closure"], [], "~/out", cfg["thresholds"])
        self.assertIn("Never merge, push", brief)

    def test_triage_claw_brief_marks_the_mech_triage_only(self):
        cfg = self.cfg(True)
        items = [f for f in OPS.backlog_findings(self.ISSUES, cfg, {}) if f["owner"] == OPS.owner("claw", "compute-steward")]
        for n, item in enumerate(items, 1):
            item["id"] = f"F{n:03d}"
        brief = OPS.render_brief("r1", "compute-steward", cfg["claws"]["compute-steward"], items, "~/out", cfg["thresholds"])
        self.assertIn("Triage-only Mechs (IssueHeavyMech)", brief)
        self.assertIn("Do not run record_review, resolve_review_findings or repairs", brief)
        plain = OPS.render_brief("r1", "compute-steward", cfg["claws"]["compute-steward"], [], "~/out", cfg["thresholds"])
        self.assertNotIn("Triage-only Mechs", plain)

    def test_no_triage_claw_sends_issue_finding_to_user_not_discovery(self):
        claws = {k: v for k, v in self.CLAWS.items() if k != "compute-steward"}
        cfg = config(claws=claws, mech_owner={}, thresholds={"discover_ignores_issue_backlog": True})
        found = [f for f in OPS.backlog_findings(self.ISSUES, cfg, {}) if "open issues" in f["title"]]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["owner"], OPS.owner("user", "config"))
        self.assertNotIn(OPS.owner("claw", "io-discovery"), [f["owner"] for f in OPS.backlog_findings(self.ISSUES, cfg, {})
                                                              if "issue" in f["title"]])

    def test_triage_prefers_a_live_claw_across_roles(self):
        claws = dict(self.CLAWS)
        claws["compute-cycle"] = {"host": "laptop-a", "repo": "sample-claw", "mechs": ["*"], "roles": ["cycle_supervisor"]}
        cfg = config(claws=claws, mech_owner={}, thresholds={"discover_ignores_issue_backlog": True})
        self.assertEqual(OPS.issue_triage_claw_for_mech("IssueHeavyMech", cfg, live={"io-discovery", "compute-cycle"}), "compute-cycle")
        self.assertEqual(OPS.issue_triage_claw_for_mech("IssueHeavyMech", cfg, live=None), "compute-steward")

    def test_merge_authority_rejected_on_a_writer_claw(self):
        claws = dict(self.CLAWS)
        claws["compute-closure"] = dict(claws["compute-closure"], roles=["closure_steward", "stewardship_supervisor"])
        cfg = config(claws=claws, mech_owner={})
        titles = [f["title"] for f in OPS.config_findings(cfg)]
        self.assertTrue(any("compute-closure" in t and "also a writer role" in t for t in titles))
        self.assertFalse(OPS.has_merge_authority(cfg["claws"]["compute-closure"]))

    def test_green_prs_route_to_merge_claw_except_infra_repos(self):
        cfg = self.cfg(False)
        green = [f for f in OPS.backlog_findings(self.ISSUES, cfg, {}) if "mergeable with green checks" in f["title"]]
        self.assertEqual([f["owner"] for f in green], [OPS.owner("claw", "compute-closure")])
        self.assertIn("Under your merge authority", green[0]["action"])
        self.assertFalse(any("awaiting closure-steward diff review" in f["title"] for f in OPS.backlog_findings(self.ISSUES, cfg, {})))
        infra = {"InfraTool": dict(self.ISSUES["IssueHeavyMech"], repo=cfg["infra_repos"]["xmechbay"])}
        infra_green = [f for f in OPS.backlog_findings(infra, cfg, {}) if "mergeable with green checks" in f["title"]]
        self.assertEqual([f["owner"] for f in infra_green], [OPS.owner("user", "merges")])

    def test_non_boolean_opt_in_is_flagged_and_treated_as_off(self):
        cfg = config(claws=self.CLAWS, mech_owner={}, thresholds={"discover_ignores_issue_backlog": "true"})
        self.assertTrue(any("must be a boolean" in f["title"] for f in OPS.config_findings(cfg)))
        self.assertEqual(OPS.mech_mode("IssueHeavyMech", self.ISSUES["IssueHeavyMech"], cfg["thresholds"]), "steward")

    def test_plan_writes_merge_goal_only_for_the_merge_claw(self):
        cfg = self.cfg(True)
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run-merge"
            run.mkdir()
            payload = {"sessions": []}
            (run / "sessions.json").write_text(json.dumps(payload))
            live = {"io-discovery", "compute-steward", "compute-closure"}
            findings = OPS.rank(OPS.backlog_findings(self.ISSUES, cfg, {}, live=live))
            for n, item in enumerate(findings, 1):
                item["id"] = f"F{n:03d}"
            self.assertIn(OPS.owner("claw", "compute-closure"), [f["owner"] for f in findings])
            (run / "findings.json").write_text(json.dumps(findings))
            OPS.plan(run, cfg)
            goals = {p.stem: p.read_text() for p in (run / "plan/goals").iterdir()}
            self.assertIn("merges only as the brief's merge authority allows", goals["compute-closure"])
            for key, text in goals.items():
                if key != "compute-closure":
                    self.assertIn("no merges", text)

    def test_tailscale_probe_fallback_dispatch_alias_and_redaction(self):
        ts_ip = ".".join(["100", "73", "8", "9"])
        ts_dns = "m5.sample-net." + "ts.net"
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs.get("input")))
            if cmd[-2] == "worker-lan.example.invalid":
                return types.SimpleNamespace(returncode=255, stdout="", stderr="Could not resolve hostname")
            return types.SimpleNamespace(returncode=0, stdout='{"free_gib": 200.0}', stderr="")

        host_cfg = {
            "host": "worker-lan.example.invalid",
            "tailscale_host": ts_ip,
            "python": "/usr/bin/python3",
        }
        with mock.patch.object(OPS.subprocess, "run", fake_run):
            res = OPS.probe_host("h1", host_cfg, ["~/watch-dir"])
        self.assertEqual(res["free_gib"], 200.0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0][-2], "worker-lan.example.invalid")
        self.assertEqual(calls[1][0][-2], ts_ip)
        self.assertIn("HostKeyAlias=worker-lan.example.invalid", calls[1][0])
        # Both attempts receive the full probe source text via stdin input
        self.assertTrue(calls[0][1] and calls[1][1] and calls[0][1] == calls[1][1])

        # Public draft sanitization scrubs both Tailscale MagicDNS and CGNAT IPv4
        scrubbed = OPS.sanitize_public_text(f"Reached {ts_dns} at {ts_ip} during probe")
        self.assertNotIn(ts_dns, scrubbed)
        self.assertNotIn(ts_ip, scrubbed)
        self.assertIn("<redacted-host>", scrubbed)
        self.assertIn("<redacted-ip>", scrubbed)

        # Auto-discovered IPv6 Tailscale route in plan() resolves target, HostKeyAlias, and scp brackets (#30)
        ts_ipv6 = "fd7a:115c:" + "a1e0::abcd:99"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fs_cfg_path = tmp_path / "fleet-status.json"
            fs_cfg_path.write_text(json.dumps({
                "schema_version": 1,
                "hosts": {"h1": {"host": "worker-lan.example.invalid", "python": "/usr/bin/python3"}},
            }))
            cfg = config(
                fleet_status_config=str(fs_cfg_path),
                claws={"c1": {"host": "h1", "repo": "claw", "mechs": ["*"], "roles": ["stewardship_supervisor"]}},
            )
            cfg["_dir"] = str(tmp_path)
            run_dir = tmp_path / "run-ts-plan"
            run_dir.mkdir()
            (run_dir / "sessions.json").write_text(json.dumps({
                "hosts": [{"key": "h1", "reachable": True, "route": "tailscale"}],
                "sessions": [],
            }))
            (run_dir / "findings.json").write_text(json.dumps([{
                "id": "F001",
                "severity": "warning",
                "category": "backlog",
                "title": "Sample finding",
                "action": "Inspect queue.",
                "owner": OPS.owner("claw", "c1"),
                "evidence": {},
            }]))
            import fleet_status as fs_mod
            fake_ts = {"peers": [{
                "short_name": "h1",
                "dns_name": None,
                "host_slug": "h1",
                "ips": [ts_ipv6],
                "ipv4": None,
                "online": True,
                "targets": [ts_ipv6],
            }]}
            with mock.patch.object(fs_mod, "discover_tailscale_status", return_value=fake_ts):
                OPS.plan(run_dir, cfg)
            disp = (run_dir / "plan" / "DISPATCH.md").read_text()
            self.assertIn("HostKeyAlias=worker-lan.example.invalid", disp)
            self.assertIn(f"[{ts_ipv6}]:", disp)
            self.assertIn("--host-key-alias worker-lan.example.invalid", disp)

    def test_zero_session_discover_mechs_route_to_live_discovery_supervisor_and_socket_guard(self):
        cfg = config(
            claws={
                "io-discovery": {"host": "laptop-b", "repo": "sample-claw", "mechs": ["*"],
                                 "tmux_session": "claw-discovery", "roles": ["discovery_supervisor"]},
                "compute-steward": {"host": "laptop-a", "repo": "sample-claw", "mechs": ["*"],
                                    "tmux_session": "claw-fleet", "roles": ["stewardship_supervisor"]},
            },
            mech_owner={"ZeroPinnedMech": "compute-steward"},
        )
        issues = {
            "ZeroDiscoverMech": {"repo": "example-org/ZeroDiscoverMech", "open_issues": 3, "open_prs": 1, "prs": [
                {"number": 1, "draft": False, "mergeable": "MERGEABLE", "checks": "SUCCESS", "review": None,
                 "updated_at": "2026-11-15T00:00:00Z"},
            ]},
            "ZeroPinnedMech": {"repo": "example-org/ZeroPinnedMech", "open_issues": 0, "open_prs": 0, "prs": []},
            "ZeroStewardMech": {"repo": "example-org/ZeroStewardMech", "open_issues": 1, "open_prs": 30, "prs": []},
        }
        canonical = ["ZeroDiscoverMech", "ZeroPinnedMech", "ZeroStewardMech", "ZeroUnknownMech"]
        healthy_hosts = [
            {"key": "laptop-a", "reachable": True, "errors": [], "health": {"status": "ok", "process_status": "ok"}},
            {"key": "laptop-b", "reachable": True, "errors": [], "health": {"status": "ok", "process_status": "ok"}},
        ]
        live_claws_sessions = [
            session("laptop-b", "claw", "sample-claw", "idle", repo="sample-claw",
                    target="%4", tmux="claw-discovery", window="primary", tty="ttys004"),
            session("laptop-a", "claw", "sample-claw", "idle", repo="sample-claw",
                    target="%5", tmux="claw-fleet", window="primary", tty="ttys005"),
        ]

        # 1. All hosts reachable & live discovery_supervisor -> ZeroDiscoverMech routes to io-discovery; others stay dormant
        payload = {"hosts": healthy_hosts, "canonical_mechs": canonical, "sessions": live_claws_sessions}
        findings = OPS.analyze(payload, {}, issues, cfg)
        by_title = {f["title"]: f for f in findings}
        self.assertIn("ZeroDiscoverMech: no active session (ready for discovery)", by_title)
        disc_f = by_title["ZeroDiscoverMech: no active session (ready for discovery)"]
        self.assertEqual(disc_f["owner"], OPS.owner("claw", "io-discovery"))
        self.assertEqual(disc_f["evidence"], {"mode": "discover", "states": {}})
        dormant = [f for f in findings if f["owner"] == OPS.owner("user", "dormant-mechs")]
        self.assertEqual(len(dormant), 1)
        self.assertEqual(dormant[0]["evidence"]["mechs"], ["ZeroPinnedMech", "ZeroStewardMech", "ZeroUnknownMech"])

        # 2. Offline discovery_supervisor -> ZeroDiscoverMech stays in dormant-mechs
        no_disc_payload = {"hosts": healthy_hosts, "canonical_mechs": canonical, "sessions": [live_claws_sessions[1]]}
        no_disc_findings = OPS.analyze(no_disc_payload, {}, issues, cfg)
        self.assertFalse(any("ready for discovery" in f["title"] for f in no_disc_findings))
        dormant_no_disc = [f for f in no_disc_findings if f["owner"] == OPS.owner("user", "dormant-mechs")][0]
        self.assertIn("ZeroDiscoverMech", dormant_no_disc["evidence"]["mechs"])

        # 3. Unreachable/stale/missing host or severe collector errors -> ZeroDiscoverMech stays in dormant-mechs
        for bad_hosts in (
            [],
            [healthy_hosts[1]],  # laptop-a configured by compute-steward is missing
            [{"key": "laptop-a", "reachable": False, "errors": ["ssh_probe_timed_out"]}, healthy_hosts[1]],
            [{"key": "laptop-a", "reachable": True, "snapshot_stale": True, "errors": []}, healthy_hosts[1]],
            [{"key": "laptop-a", "reachable": True, "inventory_state": "unknown", "errors": []}, healthy_hosts[1]],
            [{"key": "laptop-a", "reachable": True, "errors": ["process_probe_failed"]}, healthy_hosts[1]],
            [{"key": "laptop-a", "reachable": True, "errors": ["agent_identity_probe_failed"]}, healthy_hosts[1]],
            [{"key": "laptop-a", "reachable": True, "errors": ["terminal_probe_failed"]}, healthy_hosts[1]],
            [{"key": "laptop-a", "reachable": True, "errors": ["tmux_probe_failed"]}, healthy_hosts[1]],
        ):
            unobs_payload = {
                "hosts": bad_hosts,
                "canonical_mechs": canonical,
                "sessions": live_claws_sessions,
            }
            unobs_findings = OPS.analyze(unobs_payload, {}, issues, cfg)
            self.assertFalse(any("ready for discovery" in f["title"] for f in unobs_findings), bad_hosts)

        # Benign agent_discovery_partial + terminal_window_unreadable still allow zero-session discovery
        benign_hosts = [
            healthy_hosts[0],
            {"key": "laptop-b", "reachable": True, "errors": ["agent_discovery_partial", "terminal_window_unreadable"],
             "health": {"status": "ok", "process_status": "ok"}},
        ]
        benign_findings = OPS.analyze(
            {"hosts": benign_hosts, "canonical_mechs": canonical, "sessions": live_claws_sessions},
            {}, issues, cfg,
        )
        self.assertTrue(any(f["title"] == "ZeroDiscoverMech: no active session (ready for discovery)" for f in benign_findings))

        # Role routing disabled keeps zero-session Mechs in dormant-mechs
        legacy_cfg = config(
            claws={"legacy": {"host": "laptop-b", "repo": "sample-claw", "mechs": ["*"], "tmux_session": "claw-discovery"}},
            mech_owner={},
        )
        legacy_findings = OPS.analyze(
            {"hosts": healthy_hosts, "canonical_mechs": canonical, "sessions": [live_claws_sessions[0]]},
            {}, issues, legacy_cfg,
        )
        self.assertFalse(any("ready for discovery" in f["title"] for f in legacy_findings))

        # End-to-end plan() populates io-discovery brief with ZeroDiscoverMech
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-zero-disc"
            run_dir.mkdir()
            (run_dir / "sessions.json").write_text(json.dumps(payload))
            (run_dir / "issues.json").write_text(json.dumps(issues))
            (run_dir / "findings.json").write_text(json.dumps(findings))
            OPS.plan(run_dir, cfg)
            brief_txt = (run_dir / "plan/briefs/io-discovery.md").read_text()
            self.assertIn("ZeroDiscoverMech: no active session (ready for discovery)", brief_txt)

        # 4. Stale cached session for ZeroDiscoverMech keeps it out of zero-session discovery
        stale_payload = {
            "hosts": healthy_hosts,
            "canonical_mechs": canonical,
            "sessions": live_claws_sessions + [session("laptop-a", "mech", "ZeroDiscoverMech", "Working", stale_cached=True)],
        }
        self.assertFalse(any("ready for discovery" in f["title"] for f in OPS.analyze(stale_payload, {}, issues, cfg)))

        # 5. Non-default tmux_socket claw is excluded from claw_matching_targets, reported clearly in activity_findings,
        # and rejected cleanly in choose_target
        alt_row = dict(
            session("laptop-b", "claw", "sample-claw", "idle", repo="sample-claw",
                    target="alt_server:%0", tmux="claw-discovery", window="primary", tty="ttys009"),
            tmux_socket="alt_server",
        )
        alt_payload = {"hosts": healthy_hosts, "sessions": [alt_row, live_claws_sessions[1]]}
        self.assertEqual(OPS.claw_matching_targets(alt_payload, cfg["claws"]["io-discovery"]), [])
        alt_findings = OPS.analyze(alt_payload, {}, {}, cfg)
        missing_f = [f for f in alt_findings if f["title"] == "claw io-discovery has no live session on laptop-b"][0]
        self.assertIn("non-default tmux socket 'alt_server'", missing_f["action"])
        alt_targets = OPS.claw_targets(alt_payload, cfg["claws"]["io-discovery"])
        chosen_alt, reason_alt = OPS.choose_target(alt_targets, cfg["claws"]["io-discovery"], "claw-discovery")
        self.assertIsNone(chosen_alt)
        self.assertIn("non-default tmux socket 'alt_server'", reason_alt)
        # Sibling default-socket claw still resolves cleanly despite an extra non-default-socket session
        mixed_targets = OPS.claw_targets({"sessions": [live_claws_sessions[0], alt_row]}, cfg["claws"]["io-discovery"])
        chosen_ok, _ = OPS.choose_target(mixed_targets, cfg["claws"]["io-discovery"], "claw-discovery")
        self.assertIsNotNone(chosen_ok)
        self.assertEqual(chosen_ok["target"], "%4")

    def test_claw_session_report_reconciliation_and_duplicate_binding_warnings(self):
        cfg = config(
            claws={
                "worker-eco": {
                    "host": "laptop-b",
                    "repo": "sample-claw",
                    "tmux_session": "claw-discovery",
                    "brief_dir": "~/agent-work/claw/fleet-ops/worker-eco",
                    "mechs": ["*"],
                },
                "worker-ptm": {
                    "host": "laptop-b",
                    "repo": "sample-claw",
                    "target_hint": "claw-ptm:primary",
                    "brief_dir": "~/agent-work/ptm/reports/",
                    "mechs": ["*"],
                },
                "other-host-claw": {
                    "host": "laptop-a",
                    "repo": "sample-claw",
                    "tmux_session": "claw-fleet",
                    "brief_dir": "~/agent-work/claw/fleet-ops/other-host-claw",
                    "mechs": ["*"],
                },
            },
            mech_owner={},
        )
        self.assertEqual(
            OPS.claw_session_map(cfg, host="laptop-b"),
            {"worker-eco": "claw-discovery", "worker-ptm": "claw-ptm"},
        )
        self.assertEqual(
            OPS.claw_report_roots(cfg, host="laptop-b"),
            {
                "worker-eco": "~/agent-work/claw/fleet-ops/worker-eco",
                "worker-ptm": "~/agent-work/ptm/reports",
            },
        )
        self.assertEqual(OPS.config_findings(cfg), [])

        sessions = [
            session("laptop-b", "claw", "sample-claw", "idle", target="%4", tmux="claw-discovery", window="primary"),
            dict(
                session("laptop-b", "claw", "sample-claw", "idle", target="alt:%9", tmux="claw-ptm", window="primary"),
                tmux_socket="alt_server",
            ),
            session("laptop-b", "claw", "sample-claw", "idle", target="%8", tmux="claw-stale", window="primary", stale_cached=True),
        ]
        observed = [
            {"claw": "worker-eco", "run": "20261129T0700Z", "has_report_md": True, "has_summary_json": True},
            {"claw": "worker-ptm", "run": "20261129T0600Z", "has_report_md": True, "has_summary_json": False},
            {"claw": "claw-stale", "run": "20261129T0500Z", "has_report_md": True, "has_summary_json": False},
            {"claw": "mystery-worker", "run": "20261129T0700Z", "has_report_md": True, "has_summary_json": True},
        ]
        rows, findings = OPS.reconcile_claw_reports(cfg, sessions, observed, host="laptop-b")
        by_run = {(r["observed_claw"], r["run"]): r for r in rows}
        self.assertTrue(by_run[("worker-eco", "20261129T0700Z")]["session_visible"])
        self.assertEqual(by_run[("worker-eco", "20261129T0700Z")]["visible_session"], "claw-discovery:primary")
        # Non-default socket, stale cached session, and unmapped claw are all flagged as hidden/unmapped.
        self.assertFalse(by_run[("worker-ptm", "20261129T0600Z")]["session_visible"])
        self.assertFalse(by_run[("claw-stale", "20261129T0500Z")]["session_visible"])
        self.assertFalse(by_run[("mystery-worker", "20261129T0700Z")]["session_visible"])
        titles = [f["title"] for f in findings]
        self.assertEqual(len(findings), 3)
        self.assertIn("hidden/unmapped claw report mystery-worker/20261129T0700Z has no visible session", titles)
        self.assertIn("hidden/unmapped claw report worker-ptm/20261129T0600Z has no visible session", titles)
        self.assertIn("hidden/unmapped claw report claw-stale/20261129T0500Z has no visible session", titles)

        # Duplicate tmux_session or brief_dir on the same host triggers config_findings warnings.
        dup_cfg = config(
            claws={
                "claw-one": {
                    "host": "laptop-b",
                    "tmux_session": "claw-shared",
                    "brief_dir": "~/agent-work/claw/fleet-ops/shared/",
                    "mechs": ["*"],
                },
                "claw-two": {
                    "host": "laptop-b",
                    "tmux_session": "claw-shared",
                    "brief_dir": "~/agent-work/claw/fleet-ops/shared",
                    "mechs": ["*"],
                },
            }
        )
        dup_titles = [f["title"] for f in OPS.config_findings(dup_cfg)]
        self.assertTrue(any("assigns tmux_session 'claw-shared' to multiple claws" in t for t in dup_titles), dup_titles)
        self.assertTrue(any("assigns brief_dir '~/agent-work/claw/fleet-ops/shared' to multiple claws" in t for t in dup_titles), dup_titles)

        # End-to-end observe --heartbeat-json includes Claw reports table and hidden-report warning in REPORT.md.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "fleet-ops.json"
            cfg_path.write_text(json.dumps({
                "schema_version": 1,
                "claws": {
                    "worker-eco": {
                        "host": "laptop-b",
                        "repo": "sample-claw",
                        "tmux_session": "claw-discovery",
                        "brief_dir": "~/agent-work/claw/fleet-ops/worker-eco",
                        "mechs": ["*"],
                    },
                },
            }))
            status_path = tmp_path / "status.json"
            status_path.write_text(json.dumps({"hosts": [{"key": "laptop-b", "reachable": True, "errors": []}], "sessions": []}))
            hb_path = tmp_path / "hb.json"
            hb_path.write_text(json.dumps({
                "host_label": "laptop-b",
                "sessions": [{"session": "claw-discovery", "window": "primary", "pane_id": "%4", "state": "idle"}],
                "recent_reports": [
                    {"claw": "worker-eco", "run": "20261129T0700Z", "has_canary_json": True, "has_report_md": True, "has_summary_json": True},
                    {"claw": "orphan-worker", "run": "20261129T0700Z", "has_report_md": True, "has_summary_json": False},
                ],
            }))
            out_dir = tmp_path / "run-hb"
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc = OPS.main([
                    "--config", str(cfg_path), "observe",
                    "--status-json", str(status_path),
                    "--resources-json", str(EXAMPLES / "fleet-ops-resources.json"),
                    "--no-issues",
                    "--heartbeat-json", str(hb_path),
                    "--out", str(out_dir),
                ])
            self.assertEqual(rc, 0)
            rep_md = (out_dir / "REPORT.md").read_text()
            self.assertIn("## Claw reports & session bindings", rep_md)
            self.assertIn("| laptop-b | worker-eco | 20261129T0700Z | claw-discovery:primary | yes | canary,report,summary |", rep_md)
            self.assertIn("| laptop-b | orphan-worker | 20261129T0700Z | unmapped | NO (hidden) | report |", rep_md)
            self.assertIn("hidden/unmapped claw report orphan-worker/20261129T0700Z has no visible session", rep_md)

    def test_reconcile_adversarial_cross_host_dedupe_basenames_and_missing_sessions(self):
        cfg = config(
            claws={
                "worker-eco": {
                    "host": "laptop-b",
                    "tmux_session": "claw-discovery",
                    "brief_dir": "~/repo-a/runs",
                    "mechs": ["*"],
                },
                "worker-alt": {
                    "host": "laptop-b",
                    "target_hint": "claw-alt:primary",
                    "brief_dir": "~/repo-b/runs",
                    "mechs": ["*"],
                },
                "other-host": {
                    "host": "laptop-a",
                    "tmux_session": "claw-discovery",
                    "brief_dir": "~/repo-c/other",
                    "mechs": ["*"],
                },
            },
            mech_owner={},
        )
        # 1. Unknown heartbeat host_label must NOT borrow laptop-a's claw-discovery session or re-attribute host,
        # and must surface missing_sessions + non-ok tmux_status even with empty recent_reports.
        payload = {
            "sessions": [
                session("laptop-a", "claw", "sample-claw", "idle", target="%1", tmux="claw-discovery", window="primary"),
                # Hostless session row must never match a specific host.
                {"role": "claw", "tmux_session": "claw-discovery", "tmux_window": "primary", "status": "idle"},
            ],
            "heartbeats": [
                {
                    "host_label": "vpn-alias",
                    "tmux_status": "not_running",
                    "sessions": [],
                    "recent_reports": [{"claw": "worker-eco", "run": "20261129T0700Z", "has_report_md": True}],
                    "missing_sessions": ["worker-eco->claw-discovery"],
                },
                # Duplicate heartbeat must not emit duplicate rows or duplicate findings.
                {
                    "host_label": "vpn-alias",
                    "tmux_status": "not_running",
                    "sessions": [],
                    "recent_reports": [{"claw": "worker-eco", "run": "20261129T0700Z", "has_report_md": True}],
                    "missing_sessions": ["worker-eco->claw-discovery"],
                },
                # Empty recent_reports heartbeat still surfaces missing_sessions and tmux_status.
                {
                    "host_label": "vpn-empty",
                    "tmux_status": "error",
                    "sessions": [],
                    "recent_reports": [],
                    "missing_sessions": ["worker-alt->claw-alt"],
                },
            ],
            # Ambiguous basename "runs" shared by worker-eco and worker-alt must NOT misattribute to worker-eco.
            "claw_reports": [
                {"host": "laptop-b", "claw": "runs", "run": "20261129T0800Z", "has_report_md": True},
            ],
        }
        rows, finds = OPS.reconcile_payload_reports(payload, cfg)
        by_obs = {(r["host"], r["observed_claw"], r["run"]): r for r in rows}
        self.assertEqual(len(rows), 2)
        self.assertFalse(by_obs[("vpn-alias", "worker-eco", "20261129T0700Z")]["session_visible"])
        self.assertFalse(by_obs[("laptop-b", "runs", "20261129T0800Z")]["session_visible"])
        titles = [f["title"] for f in finds]
        self.assertEqual(titles.count("hidden/unmapped claw report worker-eco/20261129T0700Z has no visible session"), 1)
        self.assertIn("hidden/unmapped claw report runs/20261129T0800Z has no visible session", titles)
        self.assertIn("configured claw session missing in heartbeat: worker-eco->claw-discovery", titles)
        self.assertIn("configured claw session missing in heartbeat: worker-alt->claw-alt", titles)
        self.assertIn("heartbeat tmux status on vpn-alias is not_running", titles)
        self.assertIn("heartbeat tmux status on vpn-empty is error", titles)

        # 2. config_findings catches target_hint tmux collision, normalized brief_dir collision, and bad brief_dir type.
        bad_cfg = config(
            claws={
                "c1": {"host": "laptop-b", "tmux_session": "claw-dup", "brief_dir": "~/a//b/", "mechs": ["*"]},
                "c2": {"host": "laptop-b", "target_hint": "claw-dup:primary", "brief_dir": "~/a/b", "mechs": ["*"]},
                "c3": {"host": "laptop-b", "brief_dir": 123, "mechs": ["*"]},
            },
            mech_owner={},
        )
        bad_titles = [f["title"] for f in OPS.config_findings(bad_cfg)]
        self.assertTrue(any("assigns tmux_session 'claw-dup' to multiple claws" in t for t in bad_titles), bad_titles)
        self.assertTrue(any("assigns brief_dir '~/a/b' to multiple claws" in t for t in bad_titles), bad_titles)
        self.assertTrue(any("claw 'c3' brief_dir must be a non-empty string" in t for t in bad_titles), bad_titles)

        # 3. Markdown cells escape pipe characters safely in render_report.
        esc_payload = {
            "hosts": [],
            "sessions": [],
            "claw_reports": [{"host": "h|1", "claw": "c|a", "run": "r|1", "has_report_md": True}],
        }
        md = OPS.render_report("r-esc", esc_payload, {}, {}, [], cfg)
        self.assertIn("| h\\|1 | c\\|a | r\\|1 |", md)


class CohortRolesDraftClosureTests(unittest.TestCase):
    """Synthetic tests for disjoint cohort_mechs, held_mechs, green_drafts, and canonical closure_policy briefs."""

    def _cohort_cfg(self, **extra):
        claws = {
            "io-eco": {
                "host": "laptop-b", "repo": "sample-claw", "tmux_session": "example-tmux-a",
                "brief_dir": "~/agent-work/claw/fleet-ops/io-eco",
                "roles": ["discovery_supervisor"], "cohort_mechs": ["EcoMechA", "EcoMechB"],
            },
            "io-chem": {
                "host": "laptop-b", "repo": "sample-claw", "tmux_session": "example-tmux-b",
                "brief_dir": "~/agent-work/claw/fleet-ops/io-chem",
                "roles": ["discovery_supervisor"], "cohort_mechs": ["ChemMechA"], "mechs": [],
            },
            "io-cell": {
                "host": "laptop-b", "repo": "sample-claw", "tmux_session": "example-tmux-c",
                "brief_dir": "~/agent-work/claw/fleet-ops/io-cell",
                "roles": ["discovery_supervisor"], "cohort_mechs": ["CellMechA"],
            },
            "io-spec": {
                "host": "laptop-b", "repo": "sample-claw", "tmux_session": "example-tmux-d",
                "brief_dir": "~/agent-work/claw/fleet-ops/io-spec",
                "roles": ["cycle_supervisor"], "mechs": ["PinnedSpecMech"],
            },
            "compute-steward": {
                "host": "laptop-a", "repo": "sample-claw", "tmux_session": "example-tmux-e",
                "brief_dir": "~/agent-work/claw/fleet-ops/compute-steward",
                "roles": ["stewardship_supervisor"], "mechs": ["*"],
            },
            "compute-infra": {
                "host": "laptop-a", "repo": "sample-claw", "tmux_session": "example-tmux-f",
                "brief_dir": "~/agent-work/claw/fleet-ops/compute-infra",
                "roles": ["infrastructure_supervisor"], "mechs": [], "accept_infra_cohorts": True,
            },
            "compute-closure": {
                "host": "laptop-a", "repo": "sample-claw", "tmux_session": "example-tmux-g",
                "brief_dir": "~/agent-work/claw/fleet-ops/compute-closure",
                "roles": ["closure_steward"], "mechs": [],
            },
        }
        base = {"claws": claws, "mech_owner": {}, "held_mechs": ["HeldMech"]}
        base.update(extra)
        return config(**base)

    def test_disjoint_same_host_cohorts_route_by_lane_without_pinned_bypass(self):
        cfg = self._cohort_cfg()
        self.assertEqual(OPS.config_findings(cfg), [])
        # Omitting `mechs` alongside `cohort_mechs` never makes the claw a catch-all
        self.assertEqual(OPS.claw_mechs(cfg["claws"]["io-eco"]), [])

        cohort_fail_prs = [
            {"number": n, "title": f"Fail {n}", "draft": False, "updated_at": "2026-11-29T00:00:00Z",
             "mergeable": "MERGEABLE", "review": None, "checks": "FAILURE"}
            for n in range(1, 7)
        ]
        issues = {
            "EcoMechA": {
                "repo": "example-org/EcoMechA", "open_issues": 4, "open_prs": 1,
                "prs": [{"number": 1, "title": "Green PR", "draft": False, "updated_at": "2026-11-29T00:00:00Z",
                         "mergeable": "MERGEABLE", "review": "APPROVED", "checks": "SUCCESS"}],
            },
            "EcoMechB": {
                "repo": "example-org/EcoMechB", "open_issues": 2, "open_prs": 1,
                "prs": [{"number": 9, "title": "Broken", "draft": False, "updated_at": "2026-11-29T00:00:00Z",
                         "mergeable": "MERGEABLE", "review": None, "checks": "FAILURE"}],
            },
            "ChemMechA": {"repo": "example-org/ChemMechA", "open_issues": 1, "open_prs": 6, "prs": cohort_fail_prs},
            "CellMechA": {"repo": "example-org/CellMechA", "open_issues": 0, "open_prs": 0, "prs": []},
            "UnlistedMech": {"repo": "example-org/UnlistedMech", "open_issues": 0, "open_prs": 0, "prs": []},
            "PinnedSpecMech": {"repo": "example-org/PinnedSpecMech", "open_issues": 0, "open_prs": 1, "prs": [
                {"number": 2, "title": "Fail", "draft": False, "updated_at": "2026-11-29T00:00:00Z",
                 "mergeable": "MERGEABLE", "review": None, "checks": "FAILURE"}
            ]},
        }
        live = set(cfg["claws"])

        # Healthy cohort Mechs stay in `discover` lane and route to their matching cohort claw
        self.assertEqual(OPS.mech_lane_label("EcoMechA", cfg, issues=issues), "discover")
        self.assertEqual(OPS.claw_for_mech("EcoMechA", {}, cfg, live=live, issues=issues), "io-eco")
        self.assertEqual(OPS.claw_for_mech("CellMechA", {}, cfg, live=live, issues=issues), "io-cell")
        # Failing PR in EcoMechB moves to `steward` lane -> compute-steward, NEVER io-eco
        self.assertEqual(OPS.mech_lane_label("EcoMechB", cfg, issues=issues), "steward")
        self.assertEqual(OPS.claw_for_mech("EcoMechB", {}, cfg, live=live, issues=issues), "compute-steward")
        # Systemic CI cohort in ChemMechA moves to `infra` lane -> compute-infra, NEVER io-chem
        self.assertEqual(OPS.mech_lane_label("ChemMechA", cfg, issues=issues), "infra")
        self.assertEqual(OPS.claw_for_mech("ChemMechA", {}, cfg, live=live, issues=issues), "compute-infra")
        # Pinned specialist Mech remains `pinned` on io-spec even with a failing PR
        self.assertEqual(OPS.mech_lane_label("PinnedSpecMech", cfg, issues=issues), "pinned")
        self.assertEqual(OPS.claw_for_mech("PinnedSpecMech", {}, cfg, live=live, issues=issues), "io-spec")
        # Unlisted healthy Mech is NOT captured by cohort claws
        self.assertIsNone(OPS.claw_for_mech("UnlistedMech", {}, cfg, live=live, issues=issues))

    def test_ambiguous_cohort_and_pinned_overlaps_are_flagged_and_rejected(self):
        cfg = config(
            claws={
                "eco-h1": {"host": "h1", "roles": ["discovery_supervisor"], "cohort_mechs": ["OverlapMech", "OnlyH1"]},
                "eco-h2": {"host": "h2", "roles": ["discovery_supervisor"], "cohort_mechs": ["OverlapMech", "OnlyH2"]},
                "pin-1": {"host": "h1", "roles": ["cycle_supervisor"], "mechs": ["DualPinMech"]},
                "pin-2": {"host": "h2", "roles": ["cycle_supervisor"], "mechs": ["DualPinMech"]},
                "bad-cohort": {
                    "host": "h3", "roles": ["closure_steward"], "cohort_mechs": ["*"], "mechs": ["ExtraMech"],
                },
            },
            mech_owner={},
        )
        titles = [f["title"] for f in OPS.config_findings(cfg)]
        self.assertIn("role 'discovery_supervisor' assigns OverlapMech to multiple claws (eco-h1, eco-h2)", titles)
        self.assertIn("pinned ownership for DualPinMech is claimed by multiple claws (pin-1, pin-2)", titles)
        self.assertTrue(any("bad-cohort" in t and "cohort_mechs must be a list" in t for t in titles), titles)
        self.assertTrue(any("bad-cohort" in t and "without a supervisor role" in t for t in titles), titles)
        self.assertTrue(any("bad-cohort" in t and "both cohort_mechs and non-empty mechs" in t for t in titles), titles)

        issues = {
            "OverlapMech": {"repo": "example-org/OverlapMech", "open_issues": 0, "open_prs": 0, "prs": []},
            "DualPinMech": {"repo": "example-org/DualPinMech", "open_issues": 0, "open_prs": 0, "prs": []},
        }
        # Ambiguous ownership returns None instead of silently picking sorted first claw
        self.assertIsNone(OPS.claw_for_mech("OverlapMech", {}, cfg, live=set(cfg["claws"]), issues=issues))
        self.assertIsNone(OPS.claw_for_mech("DualPinMech", {}, cfg, live=set(cfg["claws"]), issues=issues))

    def test_held_mechs_suppress_writer_delegation_but_keep_blockers_and_errors(self):
        cfg = self._cohort_cfg(held_mechs=["HeldMech", "HeldErrMech"])
        self.assertEqual(OPS.mech_lane_label("HeldMech", cfg), "held")
        self.assertIsNone(OPS.claw_for_mech("HeldMech", {}, cfg, live=set(cfg["claws"])))
        self.assertIsNone(OPS.closure_claw_for_mech("HeldMech", cfg, live=set(cfg["claws"])))
        self.assertIsNone(OPS.issue_triage_claw_for_mech("HeldMech", cfg, live=set(cfg["claws"])))

        payload = {
            "mode": "live",
            "generated_at": "2026-11-29T20:00:00Z",
            "hosts": [{"key": "laptop-a", "reachable": True, "errors": [], "health": {"status": "ok", "process_status": "ok"}}],
            "canonical_mechs": ["HeldMech", "HeldErrMech", "EcoMechA"],
            "sessions": [
                session("laptop-a", "claw", "sample-claw", "idle", repo="sample-claw", target="%1", tmux="example-tmux-e", window="primary"),
                session("laptop-a", "mech", "HeldMech", "APPROVAL", target="T5/1"),
                session("laptop-a", "mech", "HeldMech", "Goal stalled", target="T6/1"),
                session("laptop-a", "mech", "HeldMech", "Goal hit usage limits", target="T7/1"),
            ],
        }
        issues = {
            "HeldMech": {
                "repo": "example-org/HeldMech", "open_issues": 250, "open_prs": 40,
                "prs": [{"number": 1, "title": "Broken", "draft": False, "updated_at": "2026-11-29T00:00:00Z",
                         "mergeable": "MERGEABLE", "review": None, "checks": "FAILURE"}],
            },
            "HeldErrMech": {"repo": "example-org/HeldErrMech", "error": "gh timeout"},
        }
        findings = OPS.analyze(payload, {}, issues, cfg)
        titles = [f["title"] for f in findings]
        # Human blockers, usage limits, and observation errors STAY visible for held Mechs
        self.assertTrue(any("HeldMech on laptop-a waits for a human (APPROVAL)" in t for t in titles), titles)
        self.assertIn("HeldMech on laptop-a hit usage limits", titles)
        self.assertIn("HeldErrMech: GitHub query failed", titles)
        # Ordinary writer & backlog findings are SUPPRESSED for held Mechs
        self.assertFalse(any("HeldMech" in t and ("goal stalled" in t or "failing checks" in t or "open PRs" in t) for t in titles), titles)
        self.assertFalse(any("HeldErrMech" in str(f.get("evidence")) and "no session" in f["title"] for f in findings))

        report = OPS.render_report("run-held", payload, {}, issues, findings, cfg)
        self.assertIn("| HeldMech | held |", report)

        # Invalid held_mechs and held_mechs + mech_owner conflict are reported
        bad_held = config(claws=cfg["claws"], held_mechs=["*", "HeldMech"], mech_owner={"HeldMech": "compute-steward"})
        bad_titles = [f["title"] for f in OPS.config_findings(bad_held)]
        self.assertIn("held_mechs must be a list of explicit non-empty Mech names", bad_titles)
        self.assertTrue(any("held_mechs includes HeldMech" in t for t in bad_titles), bad_titles)

    def test_green_draft_classification_dedup_wip_and_fallback(self):
        cfg_with_closure = self._cohort_cfg()
        cfg_with_merge = self._cohort_cfg()
        cfg_with_merge["claws"]["compute-closure"]["merge_authority"] = "after_per_pr_review"
        issues = {
            "EcoMechA": {
                "repo": "example-org/EcoMechA",
                "open_issues": 1,
                "open_prs": 6,
                "reviewed_draft_heads": ["sha-reviewed-repo"],
                "prs": [
                    {"number": 10, "title": "Add candidate record", "draft": True, "updated_at": "2026-11-29T00:00:00Z",
                     "mergeable": "MERGEABLE", "review": None, "checks": "SUCCESS", "head_sha": "sha-10"},
                    {"number": 10, "title": "Add candidate record", "draft": True, "updated_at": "2026-11-29T00:00:00Z",
                     "mergeable": "MERGEABLE", "review": None, "checks": "SUCCESS", "head_sha": "sha-10"},
                    {"number": 11, "title": "[WIP] Exploring schema ideas", "draft": True, "updated_at": "2026-11-29T00:00:00Z",
                     "mergeable": "MERGEABLE", "review": None, "checks": "SUCCESS", "head_sha": "sha-11"},
                    {"number": 12, "title": "Already reviewed draft", "draft": True, "updated_at": "2026-11-29T00:00:00Z",
                     "mergeable": "MERGEABLE", "review": None, "checks": "SUCCESS", "head_sha": "sha-12", "reviewed_head_sha": "sha-12"},
                    {"number": 13, "title": "Repo-level reviewed draft", "draft": True, "updated_at": "2026-11-29T00:00:00Z",
                     "mergeable": "MERGEABLE", "review": None, "checks": "SUCCESS", "head_sha": "sha-reviewed-repo"},
                    {"number": 14, "title": "Unknown mergeable draft", "draft": True, "updated_at": "2026-11-29T00:00:00Z",
                     "mergeable": "UNKNOWN", "review": None, "checks": "SUCCESS", "head_sha": "sha-14"},
                ],
            }
        }
        # Live closure_steward gets pre-undraft classification even when merge_authority is set (never merges drafts)
        finds = OPS.backlog_findings(issues, cfg_with_merge, {}, live={"compute-closure"})
        gd = [f for f in finds if "green draft PRs awaiting pre-undraft classification" in f["title"]]
        self.assertEqual(len(gd), 1)
        self.assertEqual(gd[0]["owner"], OPS.owner("claw", "compute-closure"))
        self.assertEqual(gd[0]["evidence"]["prs"], [10])
        self.assertEqual(gd[0]["evidence"]["draft_heads"], [{"number": 10, "head_sha": "sha-10"}])
        self.assertEqual(gd[0]["evidence"]["intentional_wip_skipped"], [11])
        self.assertIn("never undraft or merge automatically", gd[0]["action"])

        # No live closure_steward -> falls back cleanly to user:merges
        finds_offline = OPS.backlog_findings(issues, cfg_with_closure, {}, live=set())
        gd_offline = [f for f in finds_offline if "green draft PRs awaiting pre-undraft classification" in f["title"]]
        self.assertEqual(len(gd_offline), 1)
        self.assertEqual(gd_offline[0]["owner"], OPS.owner("user", "merges"))
        self.assertIn("No live closure_steward in scope", gd_offline[0]["action"])

        # collect_issues captures commit oid as head_sha
        fake_data = {
            "r0": {
                "nameWithOwner": "example-org/EcoMechA",
                "issues": {"totalCount": 0},
                "pullRequests": {
                    "totalCount": 1,
                    "nodes": [{
                        "number": 42, "title": "Draft", "isDraft": True, "updatedAt": "2026-11-29T00:00:00Z",
                        "mergeable": "MERGEABLE", "reviewDecision": None,
                        "commits": {"nodes": [{"commit": {"oid": "deadbeef1234", "statusCheckRollup": {"state": "SUCCESS"}}}]},
                    }],
                },
            }
        }
        with mock.patch.object(OPS, "graphql", lambda chunk: (fake_data, "")):
            collected = OPS.collect_issues({"EcoMechA": "example-org/EcoMechA"}, batch=1)
        self.assertEqual(collected["EcoMechA"]["prs"][0]["head_sha"], "deadbeef1234")

    def test_role_briefs_name_stage_keys_and_canonical_closure_policy(self):
        cfg = self._cohort_cfg()
        claws = dict(cfg["claws"])
        claws["merge-closure"] = dict(claws["compute-closure"], merge_authority="after_per_pr_review")
        briefs = {key: OPS.render_brief("r1", key, claw, [], "~/out", cfg["thresholds"]) for key, claw in claws.items()}
        stage_number = re.compile(r"Stage[s]?\s*\d", re.IGNORECASE)
        # Stage numbers differ between goal-cycle versions: no rule text or rendered brief may carry one
        for role, rule in OPS.ROLE_BRIEF_RULES.items():
            text = rule.format(pr_cap=25)
            self.assertIsNone(stage_number.search(text), role)
            self.assertNotIn("infra_tasks", text, role)
            self.assertNotIn("--allow-pending-cleanup", text, role)
        for key, brief in briefs.items():
            self.assertIsNone(stage_number.search(brief), key)
            self.assertNotIn("--allow-pending-cleanup", brief, key)

        disc = briefs["io-eco"]
        self.assertIn("the `add_records` stage only", disc)
        self.assertIn("`causal_graphs` and `protein_examples` stages edit existing records and belong to "
                      "`stewardship_supervisor`", disc)
        self.assertIn("stage numbers differ between goal-cycle versions", disc)
        stew = briefs["compute-steward"]
        for key in ("open_issue_triage", "causal_graphs", "protein_examples", "record_review", "resolve_review_findings"):
            self.assertIn(f"`{key}`", stew)
        self.assertNotIn("add_records", stew)
        self.assertIn("the `infrastructure` stage", briefs["compute-infra"])
        self.assertNotIn("stage numbers differ", briefs["compute-closure"])  # no stage-bearing role

        steps = ("commit_and_push_pr", "independent_adversarial_review", "make_issues", "address_issues",
                 "independent_rereview", "verify_checks", "merge", "delete_branch", "delete_worktree")
        self.assertEqual(OPS.CLOSURE_POLICY_STEPS, steps)
        steps_text = ", ".join(f"`{s}`" for s in steps)
        states_text = "/".join(f"`{s}`" for s in OPS.CLOSURE_OBLIGATION_STATES)
        for key in ("compute-closure", "merge-closure", "io-spec"):
            brief = briefs[key]
            self.assertIn(steps_text, brief, key)
            # The canonical flag (pr_maintenance_policy) and XMechBay's added cleanup-obligation rule stay distinct
            self.assertIn("Where the goal cycle's `pr_maintenance_policy` sets `blocked_closure_holds_goal`, a PR marked "
                          "`blocked`, a blocked shared-check fix or more open non-draft PRs than the open-PR limit holds "
                          "the goal.", brief, key)
            self.assertIn("XMechBay adds one closure rule: a cleanup obligation still `pending` or `unverified_offline` "
                          "also holds the goal open.", brief, key)
            self.assertNotIn("Under `blocked_closure_holds_goal`, a cleanup obligation", brief, key)
            self.assertIn("rereview_after_fixes", brief, key)
            for field in OPS.CLOSURE_EVIDENCE_FIELDS:
                self.assertIn(f"`{field}`", brief, (key, field))
        self.assertIn("none may be skipped. Your part is the read-only review, issues and evidence", briefs["compute-closure"])
        self.assertIn("no step may be skipped", briefs["merge-closure"])
        for key in ("compute-closure", "merge-closure"):
            self.assertIn(states_text, briefs[key])
            self.assertIn("ready_for_undraft_review", briefs[key])
        self.assertIn("none skipped", briefs["io-spec"])
        self.assertNotIn("verify required fixes on the reviewed head", briefs["compute-closure"])
        self.assertIn("Never merge, push to another session's branch", briefs["compute-closure"])
        merge = briefs["merge-closure"]
        self.assertIn("--match-head-commit <sha>", merge)
        self.assertIn("`<sha>` is the re-reviewed head that the last independent review and checks passed", merge)
        self.assertIn("Never auto-undraft green drafts", merge)


class CohortRoutingReviewFixTests(unittest.TestCase):
    """Synthetic regression tests for the Phase 1 review fixes: scope sharing, infra cohorts, held Mechs,
    cohort overlaps, green-draft states and brief evidence."""

    def _pr(self, number, **changes):
        row = {"number": number, "title": f"Change {number}", "draft": False, "updated_at": "2026-11-29T00:00:00Z",
               "mergeable": "MERGEABLE", "review": None, "checks": "SUCCESS"}
        row.update(changes)
        return row

    def _titles(self, cfg):
        return [f["title"] for f in OPS.config_findings(cfg)]

    def test_disjoint_plain_mechs_never_exempt_same_host_role_sharing(self):
        cfg = config(claws={
            "d1": {"host": "h", "roles": ["discovery_supervisor"], "mechs": ["AlphaMech"]},
            "d2": {"host": "h", "roles": ["discovery_supervisor"], "mechs": ["BetaMech"]},
            "st": {"host": "h2", "roles": ["stewardship_supervisor"], "mechs": ["*"]},
        }, mech_owner={})
        self.assertFalse(OPS._has_explicit_disjoint_scope(cfg["claws"]["d1"]))
        titles = self._titles(cfg)
        self.assertIn("host 'h' assigns role 'discovery_supervisor' to multiple claws (d1, d2)", titles)
        self.assertIn("claw 'd1' pins AlphaMech to a discovery-only claw", titles)
        self.assertIn("claw 'd2' pins BetaMech to a discovery-only claw", titles)

        cohort = config(claws={
            "d1": {"host": "h", "roles": ["discovery_supervisor"], "cohort_mechs": ["AlphaMech"]},
            "d2": {"host": "h", "roles": ["discovery_supervisor"], "cohort_mechs": ["BetaMech"], "mechs": []},
            "st": {"host": "h2", "roles": ["stewardship_supervisor"], "mechs": ["*"]},
        }, mech_owner={})
        self.assertTrue(OPS._has_explicit_disjoint_scope(cohort["claws"]["d1"]))
        self.assertEqual(OPS.config_findings(cohort), [])
        # A cohort Mech with a failing PR leaves the discovery claw for stewardship repair
        issues = {"AlphaMech": {"repo": "example-org/AlphaMech", "open_issues": 0, "open_prs": 1,
                                "prs": [self._pr(1, checks="FAILURE")]}}
        self.assertEqual(OPS.claw_for_mech("AlphaMech", {}, cohort, live=set(cohort["claws"]), issues=issues), "st")

    def test_mech_owner_on_discovery_only_claw_is_flagged(self):
        cfg = config(claws={
            "disc": {"host": "h", "roles": ["discovery_supervisor", "closure_steward"], "mechs": ["*"]},
            "mixed": {"host": "h2", "roles": ["discovery_supervisor", "stewardship_supervisor"], "mechs": ["GammaMech"]},
            "st": {"host": "h2", "roles": ["cycle_supervisor"], "mechs": ["*"]},
        }, mech_owner={"AlphaMech": "disc", "BetaMech": "st"})
        titles = self._titles(cfg)
        self.assertIn("mech_owner assigns AlphaMech to discovery-only claw 'disc'", titles)
        self.assertFalse(any("BetaMech" in t for t in titles), titles)
        self.assertFalse(any("'mixed'" in t for t in titles), titles)
        self.assertTrue(OPS.is_discovery_only_claw(cfg["claws"]["disc"]))
        self.assertFalse(OPS.is_discovery_only_claw(cfg["claws"]["mixed"]))

    def test_failing_mech_without_steward_or_cycle_claw_goes_to_user(self):
        cfg = config(claws={
            "disc": {"host": "h", "roles": ["discovery_supervisor"], "mechs": ["*"]},
            "closure": {"host": "h", "roles": ["closure_steward"], "mechs": []},
        }, mech_owner={})
        issues = {"FailMech": {"repo": "example-org/FailMech", "open_issues": 0, "open_prs": 1,
                               "prs": [self._pr(4, checks="FAILURE")]}}
        by_mech = OPS.mech_sessions([session("h", "mech", "FailMech", "Working")])
        live = set(cfg["claws"])
        self.assertEqual(OPS.mech_lane_label("FailMech", cfg, issues=issues), "steward")
        self.assertIsNone(OPS.claw_for_mech("FailMech", by_mech, cfg, live=live, issues=issues))
        failing = [f for f in OPS.backlog_findings(issues, cfg, by_mech, live=live) if "failing checks" in f["title"]]
        self.assertEqual(len(failing), 1)
        self.assertEqual(failing[0]["owner"], OPS.owner("user", "unassigned-mech"))

    def test_cohort_mech_with_truncated_pr_list_goes_to_steward(self):
        cfg = config(claws={
            "eco": {"host": "h", "roles": ["discovery_supervisor"], "cohort_mechs": ["AlphaMech"]},
            "st": {"host": "h2", "roles": ["stewardship_supervisor"], "mechs": ["*"]},
        }, mech_owner={})
        issues = {"AlphaMech": {"repo": "example-org/AlphaMech", "open_issues": 0, "open_prs": 3, "prs": [self._pr(1)]}}
        self.assertEqual(OPS.mech_lane_label("AlphaMech", cfg, issues=issues), "steward")
        self.assertEqual(OPS.claw_for_mech("AlphaMech", {}, cfg, live=set(cfg["claws"]), issues=issues), "st")

    def test_infra_cohort_claws_take_only_their_cohort(self):
        failing = [self._pr(n, checks="FAILURE") for n in range(1, 7)]
        issues = {m: {"repo": f"example-org/{m}", "open_issues": 0, "open_prs": 6, "prs": failing}
                  for m in ("AlphaMech", "BetaMech", "GammaMech")}
        claws = {
            "inf1": {"host": "h", "roles": ["infrastructure_supervisor"], "cohort_mechs": ["AlphaMech"]},
            "inf2": {"host": "h", "roles": ["infrastructure_supervisor"], "cohort_mechs": ["BetaMech"]},
            "st": {"host": "h2", "roles": ["stewardship_supervisor"], "mechs": ["*"]},
        }
        cfg = config(claws=claws, mech_owner={})
        live = set(claws)
        self.assertFalse(OPS.accepts_infra_cohorts(cfg["claws"]["inf1"]))
        self.assertEqual(OPS.config_findings(cfg), [])
        self.assertEqual(OPS.mech_lane_label("GammaMech", cfg, issues=issues), "infra")
        self.assertEqual(OPS.claw_for_mech("AlphaMech", {}, cfg, live=live, issues=issues), "inf1")
        self.assertEqual(OPS.claw_for_mech("BetaMech", {}, cfg, live=live, issues=issues), "inf2")
        # An unlisted infra-lane Mech is never captured by a cohort claw's sort order
        self.assertEqual(OPS.claw_for_mech("GammaMech", {}, cfg, live=live, issues=issues), "st")

        # An explicit opt-in makes inf1 a catch-all, so the same-host pair is no longer exempt
        opted = config(claws=dict(claws, inf1=dict(claws["inf1"], accept_infra_cohorts=True)), mech_owner={})
        self.assertTrue(OPS.accepts_infra_cohorts(opted["claws"]["inf1"]))
        self.assertIn("host 'h' assigns role 'infrastructure_supervisor' to multiple claws (inf1, inf2)", self._titles(opted))
        self.assertEqual(OPS.claw_for_mech("GammaMech", {}, opted, live=live, issues=issues), "inf1")

        # Two same-host catch-all infra claws are ambiguous: a finding, and no sort-order owner
        both = config(claws={
            "inf1": {"host": "h", "roles": ["infrastructure_supervisor"]},
            "inf2": {"host": "h", "roles": ["infrastructure_supervisor"]},
            "st": {"host": "h2", "roles": ["stewardship_supervisor"], "mechs": ["*"]},
        }, mech_owner={})
        self.assertIn("host 'h' assigns role 'infrastructure_supervisor' to multiple claws (inf1, inf2)", self._titles(both))
        self.assertIsNone(OPS.claw_for_mech("GammaMech", {}, both, live=live, issues=issues))
        self.assertEqual(OPS.mech_owner("GammaMech", {}, both, live=live, issues=issues), OPS.owner("user", "unassigned-mech"))

    def test_held_mechs_fail_closed(self):
        claws = {"st": {"host": "h", "roles": ["stewardship_supervisor"], "mechs": ["*"]}}
        issues = {"HeldMech": {"repo": "example-org/HeldMech", "open_issues": 0, "open_prs": 1,
                               "prs": [self._pr(1, checks="FAILURE")]}}
        payload = {"mode": "live", "generated_at": "2026-11-29T20:00:00Z", "hosts": [],
                   "canonical_mechs": ["HeldMech"], "sessions": []}
        # A lone string holds that Mech, with a warning
        as_string = config(claws=claws, mech_owner={}, held_mechs="HeldMech")
        self.assertTrue(OPS.is_held_mech("HeldMech", as_string))
        self.assertIsNone(OPS.claw_for_mech("HeldMech", {}, as_string, live={"st"}, issues=issues))
        self.assertEqual(OPS.mech_lane_label("HeldMech", as_string, issues=issues), "held")
        self.assertIn("held_mechs is a string; holding it as the one-item list ['HeldMech']", self._titles(as_string))
        # Names match case-insensitively everywhere a hold applies
        lower = config(claws=claws, mech_owner={}, held_mechs=["heldmech"])
        self.assertTrue(OPS.is_held_mech("HeldMech", lower))
        self.assertEqual(OPS.backlog_findings(issues, lower, {}, live={"st"}), [])
        self.assertIn("| HeldMech | held | none | held |", OPS.render_report("r", payload, {}, issues, [], lower))
        self.assertFalse(any("held_mechs" in f["title"] for f in OPS.analyze(payload, {}, issues, lower)))
        # A held name matching no observed or configured Mech is reported
        ghost = config(claws=claws, mech_owner={}, held_mechs=["GhostMech"])
        ghost_titles = [f["title"] for f in OPS.analyze(payload, {}, issues, ghost)]
        self.assertIn("held_mechs names 'GhostMech', which matches no known Mech", ghost_titles)
        self.assertEqual(OPS.held_mechs_findings(ghost, {"ghostmech"}), [])
        configured = config(claws=claws, mech_owner={}, held_mechs=["PinnedMech"], repos={"PinnedMech": "example-org/PinnedMech"})
        self.assertEqual(OPS.held_mechs_findings(configured, set()), [])
        # Other non-list values hold nothing and are reported
        bad = config(claws=claws, mech_owner={}, held_mechs={"HeldMech": True})
        self.assertFalse(OPS.is_held_mech("HeldMech", bad))
        self.assertIn("held_mechs must be a list of explicit non-empty Mech names", self._titles(bad))

    def test_cohort_overlaps_and_empty_cohort_are_flagged(self):
        cfg = config(claws={
            "eco": {"host": "h", "roles": ["discovery_supervisor"],
                    "cohort_mechs": ["AlphaMech", "BetaMech", "HeldMech", "OwnedMech"]},
            "pin": {"host": "h2", "roles": ["stewardship_supervisor"], "mechs": ["AlphaMech"]},
            "cyc": {"host": "h2", "roles": ["cycle_supervisor"], "mechs": ["*"]},
            "empty": {"host": "h3", "roles": ["stewardship_supervisor"], "cohort_mechs": []},
        }, mech_owner={"OwnedMech": "cyc"}, held_mechs=["heldmech"])
        titles = self._titles(cfg)
        self.assertIn("claw 'eco' cohort_mechs includes AlphaMech, which mechs pins to pin", titles)
        self.assertIn("claw 'eco' cohort_mechs includes OwnedMech, which mech_owner assigns to 'cyc'", titles)
        self.assertIn("claw 'eco' cohort_mechs includes held Mech HeldMech", titles)
        self.assertIn("claw 'empty' sets cohort_mechs to [], which scopes it to no Mechs", titles)
        self.assertFalse(any("BetaMech" in t for t in titles), titles)
        self.assertFalse(OPS._has_explicit_disjoint_scope(cfg["claws"]["empty"]))
        self.assertEqual(OPS.claw_mechs(cfg["claws"]["empty"]), [])
        # The flagged cohort entry is dead: the pinned claw owns the Mech in every lane
        self.assertEqual(OPS.claw_for_mech("AlphaMech", {}, cfg, live=set(cfg["claws"])), "pin")

    def test_green_draft_states_and_changed_heads(self):
        cfg = config(claws={
            "st": {"host": "h", "roles": ["stewardship_supervisor"], "mechs": ["*"]},
            "closure": {"host": "h", "roles": ["closure_steward"], "mechs": []},
        }, mech_owner={})
        issues = {"AlphaMech": {"repo": "example-org/AlphaMech", "open_issues": 0, "open_prs": 7, "prs": [
            self._pr(1, draft=True, checks=None, head_sha="head-1"),
            self._pr(2, draft=True, checks="PENDING", head_sha="head-2"),
            self._pr(3, draft=True, mergeable="CONFLICTING", head_sha="head-3"),
            self._pr(4, draft=True, review="CHANGES_REQUESTED", head_sha="head-4"),
            self._pr(5, draft=True, head_sha="head-5-new", reviewed_head_sha="head-5-old"),
            self._pr(6, draft=True),
            self._pr(30, head_sha="head-30"),
        ]}}
        finds = OPS.backlog_findings(issues, cfg, {}, live={"st"})
        gd = [f for f in finds if "green draft PRs awaiting pre-undraft classification" in f["title"]]
        self.assertEqual(len(gd), 1)
        # Only green, mergeable, unblocked drafts qualify; a changed head is offered again; a missing SHA is kept
        self.assertEqual(gd[0]["evidence"]["prs"], [5, 6])
        self.assertEqual(gd[0]["evidence"]["draft_heads"], [{"number": 5, "head_sha": "head-5-new"}, {"number": 6, "head_sha": None}])
        # Drafts never join the non-draft green-PR merge finding
        green = [f for f in finds if "PRs mergeable with green checks" in f["title"]]
        self.assertEqual(len(green), 1)
        self.assertEqual(green[0]["evidence"]["prs"], [30])

    def test_collect_issues_without_commit_oid_has_no_head_sha(self):
        def node(number, commits):
            return {"number": number, "title": "Draft", "isDraft": True, "updatedAt": "2026-11-29T00:00:00Z",
                    "mergeable": "MERGEABLE", "reviewDecision": None, "commits": commits}
        fake = {"r0": {"nameWithOwner": "example-org/AlphaMech", "issues": {"totalCount": 0}, "pullRequests": {
            "totalCount": 2,
            "nodes": [node(1, {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]}),
                      node(2, {"nodes": []})],
        }}}
        with mock.patch.object(OPS, "graphql", lambda chunk: (fake, "")):
            prs = OPS.collect_issues({"AlphaMech": "example-org/AlphaMech"}, batch=1)["AlphaMech"]["prs"]
        self.assertEqual([("head_sha" in p, p["checks"]) for p in prs], [(False, "SUCCESS"), (False, None)])

    def test_brief_evidence_keeps_short_keys_and_whole_shas(self):
        shas = [hashlib.sha1(f"synthetic-draft-{n}".encode()).hexdigest() for n in range(8)]
        prs = [self._pr(10 + n, draft=True, head_sha=sha) for n, sha in enumerate(shas)]
        prs.append(self._pr(40, draft=True, title="[WIP] Draft notes", head_sha="head-wip"))
        issues = {"AlphaMech": {"repo": "example-org/AlphaMech", "open_issues": 0, "open_prs": 9, "prs": prs}}
        cfg = config(claws={"closure": {"host": "h", "roles": ["closure_steward"], "mechs": []}}, mech_owner={})
        gd = [f for f in OPS.backlog_findings(issues, cfg, {}, live={"closure"}) if "green draft" in f["title"]][0]
        gd["id"] = "F001"
        self.assertGreater(len(json.dumps(gd["evidence"], sort_keys=True)), OPS.BRIEF_EVIDENCE_LIMIT)
        brief = OPS.render_brief("r1", "closure", cfg["claws"]["closure"], [gd], "~/out", cfg["thresholds"])
        line = next(l for l in brief.splitlines() if l.startswith("- [info] F001"))
        evidence = json.loads(line.split(" Evidence: ", 1)[1])
        self.assertEqual(evidence["repo"], "example-org/AlphaMech")
        self.assertEqual(evidence["prs"], list(range(10, 18)))
        self.assertEqual(evidence["intentional_wip_skipped"], [40])
        self.assertEqual(evidence["classification"], "pre_undraft_readiness")
        self.assertEqual(evidence["draft_heads"], {"count": 8, "first": {"10": shas[0], "11": shas[1], "12": shas[2]}})
        self.assertNotIn("omitted_keys", evidence)
        self.assertNotIn("shortened_lists", evidence)
        for token in re.findall(r"(?<![0-9a-f])[0-9a-f]{7,}(?![0-9a-f])", brief):
            self.assertIn(token, shas)

        # At the 30-PR evidence cap with 3-digit numbers, draft heads and every key still fit whole
        many = [hashlib.sha1(f"synthetic-cap-{n}".encode()).hexdigest() for n in range(30)]
        capped = {"repo": "example-org/AlphaMech", "prs": list(range(100, 130)), "classification": "pre_undraft_readiness",
                  "draft_heads": [{"number": 100 + n, "head_sha": sha} for n, sha in enumerate(many)],
                  "intentional_wip_skipped": []}
        decoded = json.loads(OPS.brief_evidence_text(capped))
        self.assertEqual(decoded["draft_heads"], {"count": 30, "first": {"100": many[0], "101": many[1], "102": many[2]}})
        self.assertEqual(decoded["prs"], list(range(100, 130)))
        self.assertEqual(set(decoded), set(capped))
        # A missing head SHA keeps its PR pairing as null
        self.assertEqual(json.loads(OPS.brief_evidence_text({"draft_heads": [{"number": 5, "head_sha": "head-5"},
                                                                             {"number": 6, "head_sha": None}]})),
                         {"draft_heads": {"count": 2, "first": {"5": "head-5", "6": None}}})
        # A list that cannot fit keeps whole leading items; any other oversize value is left out and named
        text = OPS.brief_evidence_text({"error": "x" * 500, "repo": "example-org/AlphaMech", "prs": list(range(100, 130))}, limit=120)
        decoded = json.loads(text)
        self.assertEqual(decoded["repo"], "example-org/AlphaMech")
        self.assertEqual(decoded["prs"], list(range(100, 100 + len(decoded["prs"]))))
        self.assertLess(len(decoded["prs"]), 30)
        self.assertEqual(decoded["shortened_lists"], {"prs": 30})
        self.assertEqual(decoded["omitted_keys"], ["error"])
        self.assertEqual(OPS.brief_evidence_text({}), "")


class DiscoveryOnlyRepairRoutingTests(unittest.TestCase):
    """Synthetic regression tests for #73: findings that repair or maintain existing PRs or records never go to a
    discovery-only claw, whichever way it became the Mech's primary writer."""

    HEALTHY_HOSTS = [{"key": h, "reachable": True, "errors": [], "health": {"status": "ok", "process_status": "ok"}}
                     for h in ("h", "h2", "h3", "h4", "h5")]

    def _pr(self, number, **changes):
        row = {"number": number, "title": f"Change {number}", "draft": False, "updated_at": "2026-11-29T00:00:00Z",
               "mergeable": "MERGEABLE", "review": None, "checks": "SUCCESS"}
        row.update(changes)
        return row

    def _cfg(self, claws, **extra):
        base = {"claws": claws, "mech_owner": {}, "hosts": {}}
        base.update(extra)
        return config(**base)

    def _one_failing(self, mech="AlphaMech"):
        return {mech: {"repo": f"example-org/{mech}", "open_issues": 0, "open_prs": 1, "prs": [self._pr(1, checks="FAILURE")]}}

    def _failing_owner(self, cfg, issues, mech="AlphaMech"):
        found = [f for f in OPS.backlog_findings(issues, cfg, {}, live=set(cfg["claws"]))
                 if f["title"] == f"{mech}: 1 PRs with failing checks"]
        self.assertEqual(len(found), 1)
        return found[0]["owner"]

    def test_issue_73_failing_pr_on_pinned_discovery_claw_goes_to_steward(self):
        cfg = self._cfg({
            "d1": {"host": "h", "roles": ["discovery_supervisor"], "mechs": ["AlphaMech"]},
            "d2": {"host": "h", "roles": ["discovery_supervisor"], "mechs": ["BetaMech"]},
            "st": {"host": "h2", "roles": ["stewardship_supervisor"], "mechs": ["*"]},
        })
        issues = self._one_failing()
        payload = {"mode": "live", "generated_at": "2026-11-29T20:00:00Z", "hosts": self.HEALTHY_HOSTS[:2],
                   "canonical_mechs": ["AlphaMech"], "sessions": []}
        findings = OPS.analyze(payload, {}, issues, cfg)
        failing = [f for f in findings if f["title"] == "AlphaMech: 1 PRs with failing checks"]
        self.assertEqual([f["owner"] for f in failing], [OPS.owner("claw", "st")])
        self.assertNotIn(OPS.owner("claw", "d1"), [f["owner"] for f in findings])
        # The configuration warnings stay
        titles = [f["title"] for f in findings]
        self.assertIn("host 'h' assigns role 'discovery_supervisor' to multiple claws (d1, d2)", titles)
        self.assertIn("claw 'd1' pins AlphaMech to a discovery-only claw", titles)
        # The report names the claw that gets the Mech's findings, not the discovery claw
        self.assertIn("| AlphaMech | pinned | none | st |", OPS.render_report("r", payload, {}, issues, findings, cfg))

    def test_issue_73_without_steward_or_cycle_claw_goes_to_user(self):
        cfg = self._cfg({
            "d1": {"host": "h", "roles": ["discovery_supervisor"], "mechs": ["AlphaMech"]},
            "d2": {"host": "h", "roles": ["discovery_supervisor"], "mechs": ["BetaMech"]},
        })
        self.assertEqual(self._failing_owner(cfg, self._one_failing()), OPS.owner("user", "unassigned-mech"))

    def test_ci_failure_cohort_on_discovery_only_claw_goes_to_steward(self):
        cohort = [self._pr(n, checks="FAILURE") for n in range(1, 7)]
        issues = {m: {"repo": f"example-org/{m}", "open_issues": 0, "open_prs": 6, "prs": cohort}
                  for m in ("AlphaMech", "BetaMech")}
        claws = {
            "d1": {"host": "h", "roles": ["discovery_supervisor"], "mechs": ["AlphaMech"]},
            "inf": {"host": "h3", "roles": ["infrastructure_supervisor"], "mechs": [], "accept_infra_cohorts": True},
            "st": {"host": "h2", "roles": ["stewardship_supervisor"], "mechs": ["*"]},
        }
        title = "AlphaMech: 6 PRs with failing checks"
        for cfg in (self._cfg(claws),
                    self._cfg(dict(claws, d1=dict(claws["d1"], mechs=[])), mech_owner={"AlphaMech": "d1"})):
            self.assertEqual(OPS.mech_mode("AlphaMech", issues["AlphaMech"], cfg["thresholds"]), "infra")
            owners = {f["title"]: f["owner"] for f in OPS.backlog_findings(issues, cfg, {}, live=set(cfg["claws"]))}
            # The re-route uses the stewardship and cycle roles, even in the infra lane
            self.assertEqual(owners[title], OPS.owner("claw", "st"))
            # An unpinned cohort Mech still takes the infra lane
            self.assertEqual(owners["BetaMech: 6 PRs with failing checks"], OPS.owner("claw", "inf"))

    def test_discovery_finding_for_cohort_mech_stays_with_its_discovery_claw(self):
        cfg = self._cfg({
            "d1": {"host": "h", "roles": ["discovery_supervisor"], "cohort_mechs": ["AlphaMech"]},
            "d2": {"host": "h", "roles": ["discovery_supervisor"], "cohort_mechs": ["BetaMech"]},
            "st": {"host": "h2", "roles": ["stewardship_supervisor"], "mechs": ["*"]},
        })
        self.assertEqual(OPS.config_findings(cfg), [])
        stale_draft = self._pr(5, draft=True, checks=None, updated_at="2026-01-01T00:00:00Z")
        issues = {"AlphaMech": {"repo": "example-org/AlphaMech", "open_issues": 0, "open_prs": 1, "prs": [stale_draft]},
                  "BetaMech": {"repo": "example-org/BetaMech", "open_issues": 0, "open_prs": 0, "prs": []}}
        payload = {"mode": "live", "generated_at": "2026-11-29T20:00:00Z", "hosts": self.HEALTHY_HOSTS[:2],
                   "canonical_mechs": ["AlphaMech", "BetaMech"], "sessions": [session("h", "mech", "AlphaMech", "idle")]}
        by_mech = OPS.mech_sessions(payload["sessions"])
        live = set(cfg["claws"])
        self.assertEqual(OPS.mech_lane_label("AlphaMech", cfg, issues=issues), "discover")
        activity = {f["title"]: f for f in OPS.activity_findings(payload, cfg, by_mech, issues=issues, live=live)}
        idle = activity["AlphaMech: no session is working"]
        self.assertEqual(idle["owner"], OPS.owner("claw", "d1"))
        self.assertIn("source discovery", idle["action"])
        self.assertEqual(activity["BetaMech: no active session (ready for discovery)"]["owner"], OPS.owner("claw", "d2"))
        # The same discover-lane Mech's stale-draft triage is maintenance: it goes to the steward
        stale = [f for f in OPS.backlog_findings(issues, cfg, by_mech, live=live) if "untouched for" in f["title"]]
        self.assertEqual([f["owner"] for f in stale], [OPS.owner("claw", "st")])
        # The report's Responsible-claw column names each discover-lane cohort Mech's discovery claw (#94)
        report = OPS.render_report("r", payload, {}, issues, [], cfg)
        self.assertIn("| AlphaMech | discover | h: idle | d1 |", report)
        self.assertIn("| BetaMech | discover | none | d2 |", report)

    def test_mech_owner_on_discovery_only_claw_sends_repair_to_steward_then_cycle(self):
        claws = {
            "d1": {"host": "h", "roles": ["discovery_supervisor"], "mechs": []},
            "st": {"host": "h2", "roles": ["stewardship_supervisor"], "mechs": ["*"]},
            "cy": {"host": "h3", "roles": ["cycle_supervisor"], "mechs": ["*"]},
        }
        cfg = self._cfg(claws, mech_owner={"AlphaMech": "d1"})
        self.assertIn("mech_owner assigns AlphaMech to discovery-only claw 'd1'", [f["title"] for f in OPS.config_findings(cfg)])
        issues = self._one_failing()
        self.assertEqual(self._failing_owner(cfg, issues), OPS.owner("claw", "st"))
        no_steward = self._cfg({k: v for k, v in claws.items() if k != "st"}, mech_owner={"AlphaMech": "d1"})
        self.assertEqual(self._failing_owner(no_steward, issues), OPS.owner("claw", "cy"))

    def test_no_repair_or_maintenance_finding_reaches_a_discovery_only_claw(self):
        cfg = self._cfg({
            "dpin": {"host": "h", "roles": ["discovery_supervisor"], "mechs": ["PinMech"]},
            "downer": {"host": "h", "roles": ["discovery_supervisor"], "mechs": []},
            "dcohort": {"host": "h3", "roles": ["discovery_supervisor"], "cohort_mechs": ["CohortMech"]},
            "dstar": {"host": "h4", "roles": ["discovery_supervisor", "closure_steward"], "mechs": ["*"]},
            "dmaint": {"host": "h5", "roles": ["discovery_supervisor", "fleet_maintainer"], "mechs": ["MaintMech"]},
            "st": {"host": "h2", "roles": ["stewardship_supervisor"], "mechs": ["*"]},
        }, mech_owner={"OwnMech": "downer"})
        self.assertIn("claw 'dstar' combines closure_steward with discovery-only writer roles",
                      [f["title"] for f in OPS.config_findings(cfg)])
        discovery_only = {k for k, c in cfg["claws"].items() if OPS.is_discovery_only_claw(c)}
        self.assertEqual(discovery_only, {"dpin", "downer", "dcohort", "dstar", "dmaint"})
        mechs = ["PinMech", "OwnMech", "CohortMech", "StarMech", "MaintMech"]
        live = set(cfg["claws"])
        resources = {host: healthy_host(watched=[{"path": f"~/work/{m}/.temp", "exists": True, "gib": 500.0} for m in mechs])
                     for host in ("h", "h3", "h4", "h5")}
        green_stale_draft = self._pr(7, draft=True, updated_at="2026-01-01T00:00:00Z", head_sha="head-7")
        scenarios = {
            # discover lane: green and stale drafts, idle sessions, one absent Mech ready for discovery
            "healthy": ({m: {"repo": f"example-org/{m}", "open_issues": 0, "open_prs": 2,
                             "prs": [green_stale_draft, self._pr(8)]} for m in mechs + ["AbsentMech"]},
                        [session("h", "mech", m, "idle") for m in mechs]),
            # steward lane: failing PR, PR and issue backlogs, stalled and paused goals
            "repair": ({m: {"repo": f"example-org/{m}", "open_issues": 150, "open_prs": 30,
                            "prs": [self._pr(1, checks="FAILURE"), green_stale_draft]} for m in mechs},
                       [session("h", "mech", m, "Goal stalled") for m in mechs]
                       + [session("h3", "mech", m, "Goal paused") for m in mechs]),
        }
        seen, maint_hygiene = set(), set()
        for name, (issues, sessions) in scenarios.items():
            payload = {"mode": "live", "generated_at": "2026-11-29T20:00:00Z", "hosts": self.HEALTHY_HOSTS,
                       "canonical_mechs": sorted(issues), "sessions": sessions}
            by_mech = OPS.mech_sessions(sessions)
            findings = (OPS.backlog_findings(issues, cfg, by_mech, live=live)
                        + OPS.activity_findings(payload, cfg, by_mech, issues=issues, live=live)
                        + OPS.resource_findings(resources, cfg, by_mech, mechs, issues=issues, live=live))
            for f in findings:
                if f["owner"]["kind"] == "claw" and f["owner"]["key"] in discovery_only:
                    if f["owner"]["key"] == "dmaint" and f["category"] in ("resources", "hygiene", "durability"):
                        # Host-local hygiene on h5 stays with its fleet_maintainer, discovery-only or not
                        self.assertEqual(f["host"], "h5", f["title"])
                        if f["mech"]:
                            maint_hygiene.add(f["mech"])
                        continue
                    self.assertIn(f["category"], ("backlog", "activity"), (name, f["title"], f["owner"]))
                    self.assertTrue(f["action"].startswith("Run bounded source discovery"), (name, f["title"], f["owner"]))
                    seen.add((f["mech"], f["owner"]["key"]))
            titles = {f["title"]: f["owner"] for f in findings}
            if name == "repair":
                for mech in mechs:
                    for title in (f"{mech}: 1 PRs with failing checks", f"{mech}: 30 open PRs, 150 open issues",
                                  f"{mech} on h: goal stalled", f"{mech} on h3: goal paused",
                                  f"{mech}: 1 draft PRs untouched for 14+ days"):
                        self.assertEqual(titles[title], OPS.owner("claw", "st"), title)
            else:
                for mech in mechs:
                    self.assertEqual(titles[f"{mech}: 1 draft PRs untouched for 14+ days"], OPS.owner("claw", "st"))
                    self.assertEqual(titles[f"{mech}: 1 green draft PRs awaiting pre-undraft classification"],
                                     OPS.owner("user", "merges"))
                self.assertEqual(titles["PinMech: no session is working"], OPS.owner("claw", "st"))
                self.assertEqual(titles["OwnMech: no session is working"], OPS.owner("claw", "st"))
        # Discovery work itself still reaches the cohort and catch-all discovery claws
        self.assertEqual(seen, {("CohortMech", "dcohort"), ("StarMech", "dstar"), ("AbsentMech", "dstar")})
        # Every watched path on h5 falls back to the host's fleet_maintainer, since no re-routed claw runs there
        self.assertEqual(maint_hygiene, set(mechs))


class RereviewFixTests(unittest.TestCase):
    """Synthetic regression tests for the re-review of the Phase 1 fixes: a discover-lane Mech keeps one writer,
    the infra catch-all predicate, and the cohort-overlap warning text."""

    HOSTS = [{"key": h, "reachable": True, "errors": [], "health": {"status": "ok", "process_status": "ok"}}
             for h in ("h", "h2", "h3")]

    def _pr(self, number, **changes):
        row = {"number": number, "title": f"Change {number}", "draft": False, "updated_at": "2026-11-29T00:00:00Z",
               "mergeable": "MERGEABLE", "review": None, "checks": "SUCCESS"}
        row.update(changes)
        return row

    def _handback_cfg(self, claws=None):
        claws = claws or {
            "d1": {"host": "h", "roles": ["discovery_supervisor"], "cohort_mechs": ["AlphaMech"]},
            "st": {"host": "h2", "roles": ["stewardship_supervisor"], "mechs": ["*"]},
        }
        return config(claws=claws, mech_owner={}, hosts={}, thresholds={"discover_ignores_issue_backlog": True})

    def _handback_issues(self, open_issues, checks=None):
        stale = self._pr(5, draft=True, mergeable="UNKNOWN", checks=checks, updated_at="2026-01-01T00:00:00Z")
        return {"AlphaMech": {"repo": "example-org/AlphaMech", "open_issues": open_issues, "open_prs": 1, "prs": [stale]}}

    def _steward_brief(self, cfg, issues, claw="st"):
        payload = {"mode": "live", "generated_at": "2026-11-29T20:00:00Z", "hosts": self.HOSTS[:2],
                   "canonical_mechs": ["AlphaMech"],
                   "sessions": [session("h", "mech", "AlphaMech", "Goal stalled", target="T2/1"),
                                session("h", "mech", "AlphaMech", "Goal paused", target="T3/1")]}
        findings = OPS.analyze(payload, {}, issues, cfg)
        mine = [f for f in findings if f["owner"] == OPS.owner("claw", claw)]
        by_title = {f["title"]: f for f in mine}
        return findings, by_title, OPS.render_brief("r1", claw, cfg["claws"][claw], mine, "~/out", cfg["thresholds"])

    def test_discover_lane_handback_keeps_one_writer_with_and_without_issue_backlog(self):
        cfg = self._handback_cfg()
        for open_issues in (400, 0):
            issues = self._handback_issues(open_issues)
            self.assertEqual(OPS.mech_lane_label("AlphaMech", cfg, issues=issues), "discover", open_issues)
            findings, by_title, brief = self._steward_brief(cfg, issues)
            stale = by_title["AlphaMech: 1 draft PRs untouched for 14+ days"]
            stall = by_title["AlphaMech on h: goal stalled"]
            paused = by_title["AlphaMech on h: goal paused"]
            self.assertIn("close an obsolete one with a reason", stale["action"])
            self.assertIn("hand back to d1, this discover-lane Mech's only writer", stale["action"])
            self.assertIn("Never advance, rebase or push to another session's branch", stale["action"])
            self.assertIn("report the blocker for d1", stall["action"])
            self.assertIn("Do not repair, edit records, push or open PRs", stall["action"])
            self.assertIn("Do not resume or close it or send input to its session", paused["action"])
            for item in (stale, stall, paused):
                self.assertEqual(item["evidence"]["writer_claw"], "d1")
                self.assertTrue(item["evidence"]["triage_only"])
            # The brief never tells the steward to write to the discovery claw's Mech, and its boundary
            # line appears even without the issue backlog
            self.assertIn("Triage-only Mechs (AlphaMech): another claw is their only writer", brief)
            self.assertIn("close obsolete stale drafts", brief)
            self.assertIn("advance or push to any branch", brief)
            for forbidden in ("Advance, split or close", "Propose resume or close", "repair with verified facts"):
                self.assertNotIn(forbidden, brief, (open_issues, forbidden))
            triage = [f for f in findings if f["title"] == "AlphaMech: 400 open issues, 1 open PRs"]
            self.assertEqual([f["owner"] for f in triage], [OPS.owner("claw", "st")] if open_issues else [])
            # The discovery claw is not handed repair or maintenance work either
            self.assertFalse([f for f in findings if f["owner"] == OPS.owner("claw", "d1") and f["mech"] == "AlphaMech"])

    def test_steward_lane_and_cycle_writer_keep_the_writer_actions(self):
        # Steward lane: the steward is the writer, so it still advances drafts and repairs stalls
        cfg = self._handback_cfg()
        issues = self._handback_issues(0, checks="FAILURE")
        self.assertEqual(OPS.mech_lane_label("AlphaMech", cfg, issues=issues), "steward")
        _, by_title, brief = self._steward_brief(cfg, issues)
        self.assertEqual(by_title["AlphaMech: 1 draft PRs untouched for 14+ days"]["action"],
                         "Advance, split or close each stale draft with a reason.")
        self.assertIn("repair with verified facts", by_title["AlphaMech on h: goal stalled"]["action"])
        self.assertIn("Propose resume or close", by_title["AlphaMech on h: goal paused"]["action"])
        self.assertNotIn("Triage-only Mechs", brief)
        # Discover lane with a cycle supervisor as the writer: nothing is re-routed, so nothing is handed back
        cycle = self._handback_cfg({"cy": {"host": "h2", "roles": ["cycle_supervisor"], "mechs": ["*"]}})
        issues = self._handback_issues(0)
        self.assertIsNone(OPS.discover_lane_writer("AlphaMech", {}, cycle, issues=issues))
        _, by_title, brief = self._steward_brief(cycle, issues, claw="cy")
        self.assertEqual(by_title["AlphaMech: 1 draft PRs untouched for 14+ days"]["action"],
                         "Advance, split or close each stale draft with a reason.")
        self.assertNotIn("Triage-only Mechs", brief)

    def test_star_scoped_infra_claw_is_a_catch_all_for_routing_and_config_findings(self):
        failing = [self._pr(n, checks="FAILURE") for n in range(1, 7)]
        issues = {"GammaMech": {"repo": "example-org/GammaMech", "open_issues": 0, "open_prs": 6, "prs": failing}}
        claws = {
            # mechs omitted beside cycle_supervisor gives inf1 a '*' scope
            "inf1": {"host": "h", "roles": ["infrastructure_supervisor", "cycle_supervisor"], "accept_infra_cohorts": False},
            "inf2": {"host": "h", "roles": ["infrastructure_supervisor"], "accept_infra_cohorts": True},
            "st": {"host": "h2", "roles": ["stewardship_supervisor"], "mechs": ["*"]},
        }
        live = set(claws)
        cfg = config(claws=claws, mech_owner={})
        self.assertEqual(OPS.mech_lane_label("GammaMech", cfg, issues=issues), "infra")
        self.assertFalse(OPS.accepts_infra_cohorts(cfg["claws"]["inf1"]))
        self.assertTrue(OPS.is_infra_catch_all(cfg["claws"]["inf1"]))
        self.assertTrue(OPS.is_infra_catch_all(cfg["claws"]["inf2"]))
        self.assertFalse(OPS.is_infra_catch_all(cfg["claws"]["st"]))
        self.assertIsNone(OPS.claw_for_mech("GammaMech", {}, cfg, live=live, issues=issues))
        self.assertEqual(OPS.mech_owner("GammaMech", {}, cfg, live=live, issues=issues), OPS.owner("user", "unassigned-mech"))
        title = "host 'h' assigns role 'infrastructure_supervisor' to multiple claws (inf1, inf2)"
        dup = [f for f in OPS.config_findings(cfg) if f["title"] == title]
        self.assertEqual(len(dup), 1)
        self.assertEqual(dup[0]["evidence"], {"infra_catch_alls": ["inf1", "inf2"]})
        self.assertIn("goes to user:unassigned-mech", dup[0]["action"])
        self.assertIn("stays a catch-all whatever accept_infra_cohorts says", dup[0]["action"])

        # Remedy 1: accept_infra_cohorts: false on the claw without a '*' scope leaves one catch-all and one owner
        fixed = config(claws=dict(claws, inf2=dict(claws["inf2"], accept_infra_cohorts=False)), mech_owner={})
        self.assertFalse(OPS.is_infra_catch_all(fixed["claws"]["inf2"]))
        self.assertEqual(OPS.claw_for_mech("GammaMech", {}, fixed, live=live, issues=issues), "inf1")
        dup = [f for f in OPS.config_findings(fixed) if f["title"] == title]
        self.assertEqual([f["evidence"] for f in dup], [{}])  # the plain duplicate-role warning remains

        # Two '*'-scoped claws: accept_infra_cohorts: false does not stop either being a catch-all ...
        both_star = dict(claws, inf2={"host": "h", "roles": ["infrastructure_supervisor", "cycle_supervisor"],
                                      "accept_infra_cohorts": False})
        star_cfg = config(claws=both_star, mech_owner={})
        self.assertTrue(OPS.is_infra_catch_all(star_cfg["claws"]["inf2"]))
        self.assertIsNone(OPS.claw_for_mech("GammaMech", {}, star_cfg, live=live, issues=issues))
        # ... Remedy 2: explicit cohort_mechs on one of them, or Remedy 3: removing its infrastructure role
        for inf2 in (dict(both_star["inf2"], cohort_mechs=["BetaMech"]), dict(both_star["inf2"], roles=["cycle_supervisor"])):
            remedied = config(claws=dict(both_star, inf2=inf2), mech_owner={})
            self.assertFalse(OPS.is_infra_catch_all(remedied["claws"]["inf2"]), inf2)
            self.assertEqual(OPS.claw_for_mech("GammaMech", {}, remedied, live=live, issues=issues), "inf1", inf2)

    def test_cohort_overlap_warning_names_the_reroute_when_the_pin_is_discovery_only(self):
        failing = {"AlphaMech": {"repo": "example-org/AlphaMech", "open_issues": 0, "open_prs": 1,
                                 "prs": [self._pr(1, checks="FAILURE")]}}
        claws = {
            "d1": {"host": "h", "roles": ["discovery_supervisor"], "mechs": ["AlphaMech"]},
            "st": {"host": "h2", "roles": ["stewardship_supervisor"], "cohort_mechs": ["AlphaMech"]},
        }
        pinned = config(claws=claws, mech_owner={})
        owned = config(claws=dict(claws, d1=dict(claws["d1"], mechs=[])), mech_owner={"AlphaMech": "d1"})
        for cfg, title in ((pinned, "claw 'st' cohort_mechs includes AlphaMech, which mechs pins to d1"),
                           (owned, "claw 'st' cohort_mechs includes AlphaMech, which mech_owner assigns to 'd1'")):
            actions = {f["title"]: f["action"] for f in OPS.config_findings(cfg)}
            self.assertIn("may still receive AlphaMech's re-routed repair and maintenance findings", actions[title])
            self.assertNotIn("never routes", actions[title])
            # The warning is right: the failing PR reaches the cohort entry's claw
            found = [f for f in OPS.backlog_findings(failing, cfg, {}, live=set(cfg["claws"])) if "failing checks" in f["title"]]
            self.assertEqual([f["owner"] for f in found], [OPS.owner("claw", "st")])
        # A discovery cohort entry takes no re-routed work, and a pin on a writer that is not discovery-only wins:
        # both keep "never routes"
        for other, pin_roles in ((dict(claws["st"], roles=["discovery_supervisor"], host="h3"), ["discovery_supervisor"]),
                                 (claws["st"], ["cycle_supervisor"])):
            cfg = config(claws=dict(claws, st=other, d1=dict(claws["d1"], roles=pin_roles)), mech_owner={})
            actions = {f["title"]: f["action"] for f in OPS.config_findings(cfg)}
            self.assertIn("never routes", actions["claw 'st' cohort_mechs includes AlphaMech, which mechs pins to d1"], pin_roles)

    def test_cohort_overlap_reroute_warning_skips_held_and_ambiguous_entries(self):
        # #99: the warning names a re-route only when the cohort entry could receive one
        failing = {"AlphaMech": {"repo": "example-org/AlphaMech", "open_issues": 0, "open_prs": 1,
                                 "prs": [self._pr(1, checks="FAILURE")]}}
        d1 = {"host": "h", "roles": ["discovery_supervisor"], "mechs": ["AlphaMech"]}
        st = {"host": "h2", "roles": ["stewardship_supervisor"], "cohort_mechs": ["AlphaMech"]}
        # A held Mech gets no writer work, so its cohort entry never routes
        held = config(claws={"d1": d1, "st": st}, mech_owner={}, held_mechs=["AlphaMech"])
        action = {f["title"]: f["action"] for f in OPS.config_findings(held)}[
            "claw 'st' cohort_mechs includes AlphaMech, which mechs pins to d1"]
        self.assertIn("never routes", action)
        self.assertNotIn("re-routed", action)
        # Two stewardship cohort entries are ambiguous: the re-route goes to user:unassigned-mech, never to either
        two = config(claws={"d1": d1, "st": st, "st2": dict(st, host="h3")}, mech_owner={})
        actions = {f["title"]: f["action"] for f in OPS.config_findings(two)}
        for key in ("st", "st2"):
            action = actions[f"claw '{key}' cohort_mechs includes AlphaMech, which mechs pins to d1"]
            self.assertIn("never routes", action, key)
            self.assertNotIn("re-routed", action, key)
        found = [f for f in OPS.backlog_findings(failing, two, {}, live=set(two["claws"])) if "failing checks" in f["title"]]
        self.assertEqual([f["owner"] for f in found], [OPS.owner("user", "unassigned-mech")])
        # A '*'-scoped steward outranks a cycle cohort entry while it is live, so that entry only may receive them
        ranked = config(claws={"d1": d1, "cy": dict(st, roles=["cycle_supervisor"]),
                               "st": {"host": "h3", "roles": ["stewardship_supervisor"], "mechs": ["*"]}}, mech_owner={})
        action = {f["title"]: f["action"] for f in OPS.config_findings(ranked)}[
            "claw 'cy' cohort_mechs includes AlphaMech, which mechs pins to d1"]
        self.assertIn("may still receive AlphaMech's re-routed repair and maintenance findings", action)
        for live, expected in ((set(ranked["claws"]), "st"), ({"d1", "cy"}, "cy")):
            found = [f for f in OPS.backlog_findings(failing, ranked, {}, live=live) if "failing checks" in f["title"]]
            self.assertEqual([f["owner"] for f in found], [OPS.owner("claw", expected)], sorted(live))

    def test_cycle_writer_is_not_told_its_own_discover_lane_mech_is_triage_only(self):
        # #96: with the opt-in and 400 issues, a claw that is both the Mech's writer and its issue triage claw (a
        # cycle supervisor, or any writer that is not discovery-only) keeps the writer's actions, and its brief
        # never lists the Mech as triage-only
        issues = self._handback_issues(400)
        for roles in (["cycle_supervisor"], ["cycle_supervisor", "stewardship_supervisor"],
                      ["discovery_supervisor", "stewardship_supervisor"]):
            cfg = self._handback_cfg({"cy": {"host": "h2", "roles": roles, "mechs": ["*"]}})
            self.assertEqual(OPS.mech_lane_label("AlphaMech", cfg, issues=issues), "discover", roles)
            self.assertEqual(OPS.claw_for_mech("AlphaMech", {}, cfg, issues=issues), "cy", roles)
            self.assertEqual(OPS.issue_triage_claw_for_mech("AlphaMech", cfg), "cy", roles)
            _, by_title, brief = self._steward_brief(cfg, issues, claw="cy")
            issue = by_title["AlphaMech: 400 open issues, 1 open PRs"]
            self.assertNotIn("triage_only", issue["evidence"], roles)
            self.assertIn("Triage and resolve open review/curation issues", issue["action"], roles)
            self.assertNotIn("Triage open issues only", issue["action"], roles)
            self.assertEqual(by_title["AlphaMech: 1 draft PRs untouched for 14+ days"]["action"],
                             "Advance, split or close each stale draft with a reason.", roles)
            self.assertIn("repair with verified facts", by_title["AlphaMech on h: goal stalled"]["action"], roles)
            self.assertNotIn("Triage-only Mechs", brief, roles)
            self.assertNotIn("another claw is their only writer", brief, roles)
        # A writer that also holds discovery_supervisor runs discovery on an idle Mech, and the issue finding does
        # not tell it to stop: the opt-in keeps the backlog from pausing discovery
        cfg = self._handback_cfg({"dc": {"host": "h2", "roles": ["discovery_supervisor", "cycle_supervisor"], "mechs": ["*"]}})
        payload = {"mode": "live", "generated_at": "2026-11-29T20:00:00Z", "hosts": self.HOSTS[:2],
                   "canonical_mechs": ["AlphaMech"], "sessions": [session("h", "mech", "AlphaMech", "idle")]}
        mine = [f for f in OPS.analyze(payload, {}, issues, cfg) if f["owner"] == OPS.owner("claw", "dc")]
        brief = OPS.render_brief("r1", "dc", cfg["claws"]["dc"], mine, "~/out", cfg["thresholds"])
        self.assertIn("AlphaMech: 400 open issues, 1 open PRs", brief)
        self.assertIn("Run bounded source discovery", brief)
        self.assertNotIn("before starting new record discovery", brief)
        self.assertNotIn("Triage-only Mechs", brief)

    def test_issue_triage_is_triage_only_only_beside_a_discovery_only_writer(self):
        # #96: the steward still triages a discover-lane Mech's issues without editing records when another
        # writer or no writer covers it, but only a discovery-only writer makes the Mech triage-only
        issues = self._handback_issues(400)
        steward = {"host": "h2", "roles": ["stewardship_supervisor"], "mechs": ["*"]}
        for claws in ({"cy1": {"host": "h", "roles": ["cycle_supervisor"], "cohort_mechs": ["AlphaMech"]}, "st": steward},
                      {"st": steward}):
            cfg = self._handback_cfg(claws)
            self.assertIsNone(OPS.discover_lane_writer("AlphaMech", {}, cfg, issues=issues), sorted(claws))
            _, by_title, brief = self._steward_brief(cfg, issues)
            issue = by_title["AlphaMech: 400 open issues, 1 open PRs"]
            self.assertIn("Triage open issues only", issue["action"], sorted(claws))
            self.assertNotIn("triage_only", issue["evidence"], sorted(claws))
            self.assertNotIn("Triage-only Mechs", brief, sorted(claws))
        # A discovery-only writer keeps the tag (see test_discover_lane_handback_keeps_one_writer_with_and_without_issue_backlog)
        _, by_title, _ = self._steward_brief(self._handback_cfg(), issues)
        self.assertTrue(by_title["AlphaMech: 400 open issues, 1 open PRs"]["evidence"]["triage_only"])

    def test_watched_path_of_a_discover_lane_mech_is_reported_not_requested_from_its_session(self):
        # #98: the re-routed claw on the path's host reports the path for the discovery writer instead of asking
        # that writer's session, so it never conflicts with the triage-only line in the same brief
        cfg = self._handback_cfg()
        path = "~/work/AlphaMech/.temp"
        on_h2 = {"h2": healthy_host(watched=[{"path": path, "exists": True, "gib": 150.0}])}
        payload = {"mode": "live", "generated_at": "2026-11-29T20:00:00Z", "hosts": self.HOSTS[:2],
                   "canonical_mechs": ["AlphaMech"], "sessions": [session("h", "mech", "AlphaMech", "Goal paused")]}
        mine = [f for f in OPS.analyze(payload, on_h2, self._handback_issues(0), cfg) if f["owner"] == OPS.owner("claw", "st")]
        watched = {f["title"]: f for f in mine}["h2: 150.0 GiB in a watched path"]
        self.assertIn("for d1, this discover-lane Mech's only writer", watched["action"])
        self.assertIn("send no input to its session", watched["action"])
        self.assertNotIn("Ask the owning session", watched["action"])
        self.assertEqual(watched["evidence"], {"path": path, "mode": "discover", "triage_only": True, "writer_claw": "d1"})
        brief = OPS.render_brief("r1", "st", cfg["claws"]["st"], mine, "~/out", cfg["thresholds"])
        self.assertIn("Triage-only Mechs (AlphaMech): another claw is their only writer", brief)
        self.assertIn("watched paths", brief)
        self.assertNotIn("Ask the owning session", brief)
        ask = "Ask the owning session for a retention inventory (what it still needs), then archive or delete with approval."
        # In the steward lane the steward is the writer, so it asks the owning session as before
        steward_lane = OPS.resource_findings(on_h2, cfg, {}, {"AlphaMech"}, issues=self._handback_issues(0, checks="FAILURE"),
                                             live=set(cfg["claws"]))
        self.assertEqual([(f["owner"], f["action"], f["evidence"]) for f in steward_lane if "watched" in f["title"]],
                         [(OPS.owner("claw", "st"), ask, {"path": path})])
        # On a host where no re-routed claw runs, the path still falls back to the host's maintenance owner
        maint = self._handback_cfg(dict(cfg["claws"], m={"host": "h3", "roles": ["fleet_maintainer"], "mechs": []}))
        on_h3 = {"h3": healthy_host(watched=[{"path": path, "exists": True, "gib": 150.0}])}
        fallback = OPS.resource_findings(on_h3, maint, {}, {"AlphaMech"}, issues=self._handback_issues(0), live=set(maint["claws"]))
        self.assertEqual([(f["owner"], f["action"], f["evidence"]) for f in fallback if "watched" in f["title"]],
                         [(OPS.owner("claw", "m"), ask, {"path": path})])

    def test_migration_notes_on_overlapping_pins_and_unsettled_mech_owner(self):
        claws = {
            "p1": {"host": "h", "roles": ["cycle_supervisor"], "mechs": ["AlphaMech"]},
            "p2": {"host": "h2", "roles": ["cycle_supervisor"], "mechs": ["AlphaMech"]},
            "maint": {"host": "h", "roles": ["fleet_maintainer"], "mechs": []},
        }
        overlap = "role 'cycle_supervisor' assigns AlphaMech to multiple claws (p1, p2)"
        duplicate = "pinned ownership for AlphaMech is claimed by multiple claws (p1, p2)"
        # A mech_owner entry naming a writer settles the owner, but the role overlap warning still fires
        settled = config(claws=claws, mech_owner={"AlphaMech": "p1"})
        self.assertEqual(OPS.claw_for_mech("AlphaMech", {}, settled), "p1")
        titles = [f["title"] for f in OPS.config_findings(settled)]
        self.assertIn(overlap, titles)
        self.assertNotIn(duplicate, titles)
        # An unknown or non-writer mech_owner leaves the Mech unassigned and still suppresses the duplicate warning
        for key, warning in (("maint", "mech_owner assigns AlphaMech to non-writer claw 'maint'"),
                             ("missing-claw", "mech_owner names unknown claw 'missing-claw' for AlphaMech")):
            cfg = config(claws=claws, mech_owner={"AlphaMech": key})
            self.assertIsNone(OPS.claw_for_mech("AlphaMech", {}, cfg), key)
            self.assertEqual(OPS.mech_owner("AlphaMech", {}, cfg), OPS.owner("user", "unassigned-mech"), key)
            titles = [f["title"] for f in OPS.config_findings(cfg)]
            self.assertIn(warning, titles)
            self.assertIn(overlap, titles)
            self.assertNotIn(duplicate, titles)
        # Without any mech_owner entry the duplicate-pinned warning fires
        self.assertIn(duplicate, [f["title"] for f in OPS.config_findings(config(claws=claws, mech_owner={}))])



# --------------------------------------------------------------------------- goal-cycle status consumer
# Synthetic cycle-status exports (producer contract schema_version 1), written independently from the documented
# JSON shape: reserved example Mech names, opaque hex keys, relative or temporary paths only.

CYCLE_NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
CYCLE_RUN = "0a1b2c3d4e5f0a1b2c3d4e5f"
CYCLE_STAGE_KEYS = ("open_issue_triage", "add_records", "causal_graphs", "protein_examples", "record_review",
                    "resolve_review_findings", "infrastructure")
CYCLE_MANDATORY = {"open_issue_triage", "record_review", "resolve_review_findings", "infrastructure"}
CYCLE_REMOTE = ("commit_and_push_pr", "independent_adversarial_review", "make_issues", "address_issues",
                "independent_rereview", "verify_checks", "merge", "delete_branch.remote")
CYCLE_LOCAL = ("delete_branch.local", "delete_worktree", "checkout_ready", "session_durability")
CYCLE_MECHS = ("AlphaMech", "BetaMech", "GammaMech", "DeltaMech", "EpsilonMech", "ZetaMech", "EtaMech")
# The producer's uniform row key set, pinned here independently of fleet_ops so that a key-set drift shows.
CYCLE_ROW_KEYS = ("repository_key", "run_key", "state", "error_code", "cycle", "parent_version", "stage", "stage_key",
                  "stage_count", "mandatory_stage", "applicability", "stage_plan", "status", "pinning",
                  "effective_profile_hash", "workflow_sha256", "open_pr_limit", "stage1_inventory_status",
                  "stage1_budget_state", "closure_obligations", "revision", "observed_at")
FIXTURES = Path(__file__).resolve().parent / "fixtures"
# Documents generated by the producer itself (scripts/adhoc/generate_cycle_status_fixture.py) at 05:10 UTC.
PRODUCER_EXPORT = FIXTURES / "cycle-status-export-producer.json"
PRODUCER_EXPORT_NO_ROWS = FIXTURES / "cycle-status-export-producer-no-rows.json"
PRODUCER_NOW = datetime(2026, 11, 30, 5, 11, tzinfo=timezone.utc)


def cycle_stamp(moment):
    return moment.astimezone(timezone.utc).isoformat()


def cycle_obligations(closed=True, now=CYCLE_NOW, local=None):
    """A predecessor's verified closure (closed=True), or none yet: every required step of the current goal pending."""
    at = cycle_stamp(now - timedelta(hours=1))

    def item(step):
        status = "verified" if closed else "pending"
        return {"step": step, "required": True, "status": status, "reason": None,
                "evidence_at": at if closed else None, "observed_at": None}

    remote = [item(step) for step in CYCLE_REMOTE]
    locals_ = [item(step) for step in CYCLE_LOCAL[:3]]
    locals_.append({"step": "session_durability", "required": True, "status": "verified", "reason": None,
                    "evidence_at": None, "observed_at": cycle_stamp(now - timedelta(minutes=5))})
    for entry in locals_:
        if entry["step"] in (local or {}):
            status, reason = local[entry["step"]]
            entry.update(status=status, reason=reason, evidence_at=None)
    goal = {"cycle": 1, "stage": 1, "parent_version": "2.1.0"} if closed else None
    return {"goal": goal, "remote": remote, "local": locals_}


def cycle_stage1(stage_key, parent_version, budget, now=CYCLE_NOW):
    """Stage-1 inventory and budget as the producer reports them: frozen while stage 1 runs (budget unobservable),
    absent (no archive) with the verified triage closure's budget afterwards, nothing before stage 1."""
    def inventory(issues, prs):
        frozen = cycle_stamp(now - timedelta(days=1))
        def part(state, extra=()):
            out = {"state": state, "count": None, "frozen_at": None, "sha256": None}
            if state == "frozen":
                out.update(count=2, frozen_at=frozen, sha256="4" * 64)
            for name in extra:
                out[name] = 1 if state == "frozen" else None
            return out
        return {"issues": part(issues), "prs": part(prs, ("non_draft_count",))}

    empty = {"state": "not_started", "selected_group_count": None, "limit_seconds": None, "started_at": None,
             "ended_at": None, "elapsed_seconds": None}
    if parent_version not in ("2.0.0", "2.1.0"):
        return (inventory("not_applicable_parent_version", "not_applicable_parent_version"),
                dict(empty, state="not_applicable_parent_version"))
    prs = "not_required_parent_2_0" if parent_version == "2.0.0" else None
    if stage_key == "open_issue_triage":
        return inventory("frozen", prs or "frozen"), dict(empty, state="unobservable")
    if stage_key is None:
        return inventory("absent", prs or "absent"), empty
    if budget == "consumed":
        return inventory("absent", prs or "absent"), {
            "state": "consumed", "selected_group_count": 2, "limit_seconds": 14400,
            "started_at": cycle_stamp(now - timedelta(days=1, hours=3)), "ended_at": cycle_stamp(now - timedelta(days=1)),
            "elapsed_seconds": 10800}
    return inventory("absent", prs or "absent"), dict(empty, state=budget)


def cycle_row(name, stage_key="add_records", now=CYCLE_NOW, phase="waiting", hold_reasons=(), limit=25,
              limit_source="manifest", obligations=None, applicability="enabled", state="ok", error_code=None,
              run_key=CYCLE_RUN, age=timedelta(minutes=5), parent_version="2.1.0", stage=None, budget="consumed",
              tick=None, stale=False, blocker_code="none"):
    key = name.lower()
    if state != "ok":
        row = {k: None for k in CYCLE_ROW_KEYS}
        row.update(repository_key=key, run_key=run_key, state=state, error_code=error_code)
        return row
    if stage is None:
        stage = CYCLE_STAGE_KEYS.index(stage_key) + 1 if stage_key else 0
    if obligations is None:
        obligations = cycle_obligations(closed=stage_key not in (None, "open_issue_triage"), now=now)
    inventory, budget_state = cycle_stage1(stage_key, parent_version, budget, now=now)
    return {
        "repository_key": key, "run_key": run_key, "state": "ok", "error_code": None, "cycle": 1,
        "parent_version": parent_version, "stage": stage, "stage_key": stage_key, "stage_count": 7,
        "mandatory_stage": stage_key in CYCLE_MANDATORY,
        "applicability": {"value": applicability, "reason_recorded": False} if stage_key else None,
        "stage_plan": [{"stage": n, "stage_key": k, "mandatory": k in CYCLE_MANDATORY, "applicability": "enabled"}
                       for n, k in enumerate(CYCLE_STAGE_KEYS, 1)],
        "status": {"phase": phase, "blocker_code": blocker_code, "awaiting_goal": False, "held": bool(hold_reasons),
                   "hold_reasons": list(hold_reasons), "stale": stale, "latest_tick": tick},
        "pinning": {"parent_version": parent_version, "is_current_parent": parent_version == "2.1.0", "pending_next_profile": False,
                    "pending_parent_migration": False},
        "effective_profile_hash": "1" * 64, "workflow_sha256": "2" * 64,
        "open_pr_limit": {"value": limit, "source": limit_source, "frozen": False},
        "stage1_inventory_status": inventory,
        "stage1_budget_state": budget_state,
        "closure_obligations": obligations,
        "revision": {"parent_revision": "a" * 40, "repository_baseline_head": None, "freshness_fetched_head": None,
                     "last_verified_head": None},
        "observed_at": cycle_stamp(now - age),
    }


def cycle_revision(rows):
    """state_revision as the producer documents it, computed here independently of fleet_ops."""
    def strip(value):
        if isinstance(value, dict):
            return {k: strip(v) for k, v in value.items() if k != "observed_at"}
        if isinstance(value, list):
            return [strip(v) for v in value]
        return value
    return hashlib.sha256(json.dumps(strip(rows), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def cycle_export(rows, now=CYCLE_NOW, exported=None, unsupervised=(), warnings=()):
    ok = [r["observed_at"] for r in rows if r["state"] == "ok"]
    return {
        "schema_version": 1, "export": "cycle-status-export",
        "exported_at": exported or cycle_stamp(now - timedelta(minutes=1)),
        "observed_at": min(ok, key=datetime.fromisoformat) if ok else None,
        "state_revision": cycle_revision(rows),
        "exporter": {"package_version": "0.0.0", "known_parent_version": "2.1.0", "known_parent_sha256": "3" * 64},
        "network": "none", "complete": all(r["state"] == "ok" for r in rows), "warnings": list(warnings),
        "runs": [{"run_key": CYCLE_RUN, "supervisor": {"heartbeat_at": cycle_stamp(now - timedelta(minutes=2)),
                                                        "running": True, "stop_requested": False,
                                                        "observation": "current"}}],
        "unsupervised_repository_keys": list(unsupervised), "repositories": rows,
    }


def cycle_pr(number, draft=False, checks="PENDING", **extra):
    row = {"number": number, "title": f"Example change {number}", "draft": draft, "mergeable": "MERGEABLE",
           "checks": checks, "review": None, "updated_at": "2026-11-29T00:00:00Z", "head_sha": f"{number:040x}"}
    row.update(extra)
    return row


def cycle_issues(names=CYCLE_MECHS, **overrides):
    out = {m: {"repo": f"example-org/{m}", "open_issues": 0, "open_prs": 0, "prs": []} for m in names}
    out.update(overrides)
    return out


def cycle_payload(idle=(), absent=(), extra_sessions=()):
    sessions = [session("laptop-a", "claw", "sample-claw", "idle", repo="sample-claw", target="%1",
                        tmux="example-disc", window="disc"),
                session("laptop-a", "claw", "sample-claw", "idle", repo="sample-claw", target="%2",
                        tmux="example-stew", window="stew")]
    sessions += [session("laptop-a", "mech", m, "idle", target=f"T{n}/1") for n, m in enumerate(idle, 3)]
    sessions += list(extra_sessions)
    return {"mode": "live", "generated_at": "2026-11-30T11:55:00+00:00",
            "hosts": [{"key": "laptop-a", "reachable": True, "errors": [],
                       "health": {"status": "ok", "process_status": "ok"}}],
            "canonical_mechs": list(idle) + list(absent), "sessions": sessions}


# A synthetic cycle_status_refresh_command (#136) for in-process gating tests: any valid argv enables discovery. It
# passes the producer a staleness bound of at least the 30 min discovery bound (#143).
CYCLE_REFRESH_EXAMPLE = ["example-cycle-status-refresh", "--max-age-seconds", "1800", "--output", "cycle-status.json"]
# A refresh command for main()-level tests: it rewrites the export beside the config (its working directory) with
# the bytes of SOURCE (default: the export itself), through a temporary file and os.replace, as the producer does.
# When SOURCE is absent it writes nothing, and it exits with the number in SOURCE.exit when that file exists (else 0).
CYCLE_REFRESH_REWRITE = ("import os, sys; target = sys.argv[1]; source = sys.argv[2] if len(sys.argv) > 2 else target; "
                         "data = open(source, 'rb').read() if os.path.exists(source) else None; "
                         "data is None or open(target + '.tmp', 'wb').write(data); "
                         "data is None or os.replace(target + '.tmp', target); exit_file = source + '.exit'; "
                         "sys.exit(int(open(exit_file).read()) if os.path.exists(exit_file) else 0)")


def cycle_refresh_argv(source=None):
    """The refresh stub as a cycle_status_refresh_command: no shell, relative paths from the config's directory."""
    return [sys.executable, "-B", "-c", CYCLE_REFRESH_REWRITE, "export.json"] + ([source] if source else [])


def cycle_config(**extra):
    claws = {
        "disc": {"host": "laptop-a", "repo": "sample-claw", "tmux_session": "example-disc",
                 "brief_dir": "~/agent-work/claw/fleet-ops/disc", "roles": ["discovery_supervisor"],
                 "cohort_mechs": list(CYCLE_MECHS)},
        "stew": {"host": "laptop-a", "repo": "sample-claw", "tmux_session": "example-stew",
                 "brief_dir": "~/agent-work/claw/fleet-ops/stew", "roles": ["stewardship_supervisor"], "mechs": ["*"]},
    }
    base = {"claws": claws, "mech_owner": {}, "held_mechs": [], "cycle_status_refresh_command": CYCLE_REFRESH_EXAMPLE}
    base.update(extra)
    return config(**base)


class GoalCycleStatusTests(unittest.TestCase):
    """The read-only goal-cycle status consumer: activation, fail-closed reader, gating, binding, report."""

    def _activate(self, cfg, doc, payload, issues, now=CYCLE_NOW, raw=None):
        """Write the export to a temporary file, read it the way observe does, and attach the view to cfg."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cycle-status.json"
            path.write_bytes(raw if raw is not None else json.dumps(doc).encode())
            state = OPS.read_cycle_status({"path": path, "error": None}, cfg, now=now)
        cfg["_cycle"] = OPS.build_cycle_view(state, cfg, OPS.known_mech_names(payload, issues), issues)
        return state

    def _finding(self, findings, title):
        hits = [f for f in findings if f["title"] == title]
        self.assertEqual(len(hits), 1, [f["title"] for f in findings])
        return hits[0]

    def _write_case(self, tmp, cfg_extra=None, doc=None, idle=("AlphaMech", "BetaMech"), issues=None):
        """Files for a main()-level run: config, payload, resources, issues and (optionally) an export."""
        tmp = Path(tmp)
        data = json.loads((EXAMPLES / "fleet-ops.json").read_text())
        data["fleet_status_config"] = str(EXAMPLES / "fleet-hosts.json")
        data["claws"] = {
            "disc": {"host": "laptop-a", "repo": "sample-claw", "tmux_session": "fleet",
                     "brief_dir": "~/agent-work/claw/fleet-ops/disc", "roles": ["discovery_supervisor"],
                     "cohort_mechs": list(CYCLE_MECHS)},
            "stew": {"host": "laptop-a", "repo": "sample-claw", "tmux_session": "example-stew",
                     "brief_dir": "~/agent-work/claw/fleet-ops/stew", "roles": ["stewardship_supervisor"],
                     "mechs": ["*"]},
        }
        data["mech_owner"] = {}
        data["cycle_status_refresh_command"] = cycle_refresh_argv()
        data.update(cfg_extra or {})
        (tmp / "fleet-ops.json").write_text(json.dumps(data))
        payload = cycle_payload(idle=idle)
        payload["sessions"][0].update(tmux_session="fleet", tmux_window="disc")
        (tmp / "payload.json").write_text(json.dumps(payload))
        (tmp / "resources.json").write_text("{}")
        (tmp / "issues.json").write_text(json.dumps(issues if issues is not None else cycle_issues(idle)))
        if doc is not None:
            (tmp / "export.json").write_text(json.dumps(doc))
        return tmp

    def _observe(self, tmp, run, flag=True):
        argv = ["--config", str(tmp / "fleet-ops.json"), "observe", "--status-json", str(tmp / "payload.json"),
                "--resources-json", str(tmp / "resources.json"), "--issues-json", str(tmp / "issues.json"),
                "--out", str(run)]
        if flag:
            argv += ["--cycle-status-json", str(tmp / "export.json")]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return OPS.main(argv)

    def _plan(self, tmp, run, flag=True, config_name="fleet-ops.json"):
        argv = ["--config", str(tmp / config_name), "plan", str(run)]
        if flag:
            argv += ["--cycle-status-json", str(tmp / "export.json")]
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = OPS.main(argv)
        return code, err.getvalue()

    def _verify_command(self, line):
        """The verify-binding command of a bound DISPATCH.md block's first line, `<command> && {` (#134)."""
        self.assertTrue(line.endswith(" && {"), line)
        return line[:-len(" && {")]

    def _blocks(self, dispatch):
        """The bash command blocks of a DISPATCH.md, each without its closing fence."""
        return [block.split("```", 1)[0] for block in dispatch.split("```bash\n")[1:]]

    def _guard_line(self, dispatch, discovery=False):
        """The verify-binding line (`<command> && {`) of a DISPATCH.md's first block without add_records discovery, or
        (discovery=True) of its first discovery block, whose first line is the refresh step (#136)."""
        for block in self._blocks(dispatch):
            lines = block.splitlines()
            if ("refresh-cycle-status" in lines[0]) == discovery:
                return lines[1] if discovery else lines[0]
        self.fail(f"no {'discovery' if discovery else 'plain'} block in DISPATCH.md")

    def _verify_full(self, line=None, argv=None):
        """Run a DISPATCH.md block's verify-binding check in-process (from the block's first line, its argv after the
        interpreter and script path), or argv; returns (exit code, stdout, stderr)."""
        argv = shlex.split(self._verify_command(line))[2:] if line is not None else argv
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = OPS.main(argv)
        return code, out.getvalue(), err.getvalue()

    def _verify(self, line):
        code, _, err = self._verify_full(line)
        return code, err

    def _run_block(self, tmp, block):
        """Run a DISPATCH.md command block whole in bash, as an operator pasting it would, with every dispatch command
        stubbed (ssh, scp, bash, mkdir and cp only print `WOULD-RUN <name>`); its verify-binding check runs for real
        with this interpreter. Returns (exit code, the stubbed commands that ran)."""
        bin_dir = Path(tmp) / "stub-bin"
        if not bin_dir.exists():
            bin_dir.mkdir()
            for name in ("ssh", "scp", "bash", "mkdir", "cp"):
                (bin_dir / name).write_text(f'#!/bin/sh\necho "WOULD-RUN {name}"\n')
                (bin_dir / name).chmod(0o755)
            (bin_dir / "python3").write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -B "$@"\n')
            (bin_dir / "python3").chmod(0o755)
        env = dict(os.environ, PATH=os.pathsep.join([str(bin_dir), "/usr/bin", "/bin"]), HOME=str(tmp),
                   PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run(["/bin/bash", "-c", block], env=env, capture_output=True, text=True, timeout=120)
        return result.returncode, [line for line in result.stdout.splitlines() if line.startswith("WOULD-RUN")]

    def _snapshot(self, run):
        """Every file under a run with its bytes and modification time, to show a command wrote nothing."""
        return {str(p.relative_to(run)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in sorted(Path(run).rglob("*")) if p.is_file()}

    def test_absent_activation_keeps_observe_and_plan_outputs_identical(self):
        """No export configured: a config without the new keys and the example's explicit null/[] forms produce
        byte-identical runs and plans, with no goal-cycle artifact, section, binding or finding."""
        outputs = []
        for variant in ("keys_missing", "keys_null", "keys_invalid"):
            with tempfile.TemporaryDirectory() as tmp:
                tmp = self._write_case(tmp)
                data = json.loads((tmp / "fleet-ops.json").read_text())
                if variant == "keys_missing":
                    for key in ("cycle_status_json", "cycle_excluded_mechs", "cycle_gated_mechs",
                                "cycle_status_refresh_command"):
                        data.pop(key, None)
                    data["thresholds"].pop("cycle_status_max_age_hours", None)
                    data["thresholds"].pop("cycle_status_discovery_max_age_minutes", None)
                elif variant == "keys_null":
                    data["cycle_status_refresh_command"] = None
                    self.assertIsNone(data["cycle_status_json"])
                    self.assertEqual(data["cycle_excluded_mechs"], [])
                    self.assertIsNone(data["cycle_gated_mechs"])
                else:
                    # Without an active export these keys change nothing, so even invalid values raise no warning
                    data.update(cycle_excluded_mechs="GhostMech", cycle_gated_mechs=["*", ""],
                                cycle_status_refresh_command="refresh the export")
                    data["thresholds"]["cycle_status_max_age_hours"] = "six"
                    data["thresholds"]["cycle_status_discovery_max_age_minutes"] = -30
                (tmp / "fleet-ops.json").write_text(json.dumps(data))
                run = tmp / "run-same"
                self.assertEqual(self._observe(tmp, run, flag=False), 0)
                self.assertEqual(self._plan(tmp, run, flag=False)[0], 0)
                self.assertFalse((run / OPS.CYCLE_STATUS_RUN_FILE).exists())
                self.assertFalse((run / OPS.CYCLE_BINDING_RUN_FILE).exists())
                files = {}
                for path in sorted(p for p in run.rglob("*") if p.is_file()):
                    files[str(path.relative_to(run))] = path.read_text().replace(str(tmp), "<tmp>")
                outputs.append(files)
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(outputs[0], outputs[2])
        files = outputs[0]
        self.assertNotIn("Goal cycle", files["REPORT.md"])
        self.assertNotIn("cycle_binding", files["plan/summary.json"])
        self.assertNotIn("goal-cycle", files["plan/DISPATCH.md"])
        self.assertFalse(any("Goal cycle" in text for name, text in files.items() if name.startswith("plan/briefs/")))
        findings = json.loads(files["findings.json"])
        self.assertFalse(any(f["owner"].get("key") == "cycle-status" or "stage_key" in f["evidence"] for f in findings))
        # Without an export, a stage-1 Mech is still offered discovery exactly as before (nothing is gated)
        self.assertIn("Run bounded source discovery", self._finding(findings, "AlphaMech: no session is working")["action"])

    def test_stage_one_first_and_add_records_discovery(self):
        cfg = cycle_config()
        payload = cycle_payload(idle=("AlphaMech", "BetaMech", "EpsilonMech"), absent=("GammaMech", "DeltaMech"))
        issues = cycle_issues(("AlphaMech", "BetaMech", "EpsilonMech", "GammaMech", "DeltaMech"))
        rows = [cycle_row("AlphaMech", "open_issue_triage"), cycle_row("BetaMech", "add_records"),
                cycle_row("EpsilonMech", "causal_graphs"), cycle_row("GammaMech", "open_issue_triage"),
                cycle_row("DeltaMech", "add_records")]
        state = self._activate(cfg, cycle_export(rows), payload, issues)
        self.assertTrue(state["valid"], state["error"])
        live = {"disc", "stew"}
        # Stage 1 first: the lane is capped away from discovery and the writer is the stewardship claw
        self.assertEqual(OPS.mech_lane_label("AlphaMech", cfg, issues=issues), "steward")
        self.assertEqual(OPS.claw_for_mech("AlphaMech", {}, cfg, live=live, issues=issues), "stew")
        self.assertEqual(OPS.mech_lane_label("BetaMech", cfg, issues=issues), "discover")
        findings = OPS.analyze(payload, {}, issues, cfg)
        alpha = self._finding(findings, "AlphaMech: no session is working")
        self.assertEqual(alpha["owner"], {"kind": "claw", "key": "stew"})
        self.assertIn("`open_issue_triage`", alpha["action"])
        self.assertIn("Stage 1 first", alpha["action"])
        self.assertNotIn("Run bounded source discovery", alpha["action"])
        self.assertEqual(alpha["evidence"]["stage_key"], "open_issue_triage")
        # add_records: discovery exactly as without an export, owned by the discovery claw
        beta = self._finding(findings, "BetaMech: no session is working")
        self.assertEqual(beta["owner"], {"kind": "claw", "key": "disc"})
        self.assertIn("Run bounded source discovery", beta["action"])
        # A later stage: that stage's goal only, never discovery
        eps = self._finding(findings, "EpsilonMech: no session is working")
        self.assertIn("`causal_graphs`", eps["action"])
        self.assertEqual(eps["owner"], {"kind": "claw", "key": "stew"})
        titles = [f["title"] for f in findings]
        self.assertIn("DeltaMech: no active session (ready for discovery)", titles)
        self.assertNotIn("GammaMech: no active session (ready for discovery)", titles)
        # The current goal's own open obligations (no verified closure yet) hold no finding of their own
        self.assertFalse(any("closure obligations hold the goal" in t for t in titles), titles)
        # Before the first verified closure the current goal's own pending steps are its work, not a hold
        self.assertEqual(cfg["_cycle"]["mechs"]["AlphaMech"]["routing"], "open_issue_triage work only")
        self.assertFalse(cfg["_cycle"]["mechs"]["AlphaMech"]["closure_hold"])
        self.assertEqual(cfg["_cycle"]["mechs"]["AlphaMech"]["current_goal_pending"], 11)

    def test_closure_hold_supervisor_hold_and_open_pr_limit_suppress_new_work(self):
        cfg = cycle_config()
        idle = ("AlphaMech", "BetaMech", "GammaMech", "DeltaMech", "EpsilonMech", "ZetaMech")
        payload = cycle_payload(idle=idle)
        issues = cycle_issues(idle,
                              AlphaMech={"repo": "example-org/AlphaMech", "open_issues": 0, "open_prs": 1, "prs": [cycle_pr(1)]},
                              DeltaMech={"repo": "example-org/DeltaMech", "open_issues": 0, "open_prs": 2,
                                         "prs": [cycle_pr(1), cycle_pr(2)]},
                              BetaMech={"repo": "example-org/BetaMech", "open_issues": 0, "open_prs": 2,
                                        "prs": [cycle_pr(1), cycle_pr(2, draft=None)]})
        rows = [cycle_row("AlphaMech", limit=2), cycle_row("BetaMech", limit=2), cycle_row("DeltaMech", limit=2),
                cycle_row("GammaMech", obligations=cycle_obligations(
                    local={"session_durability": ("unknown", "host_unobserved")})),
                cycle_row("EpsilonMech", limit=None, limit_source="invalid_frozen_scope"),
                cycle_row("ZetaMech", phase="blocked", hold_reasons=("held_phase", "stop_requested"))]
        self._activate(cfg, cycle_export(rows), payload, issues)
        findings = OPS.analyze(payload, {}, issues, cfg)
        by_title = {f["title"]: f for f in findings}
        # Control: one non-draft PR is below the limit of two, so discovery stays
        self.assertIn("Run bounded source discovery", by_title["AlphaMech: no session is working"]["action"])
        for mech in ("BetaMech", "GammaMech", "DeltaMech", "EpsilonMech", "ZetaMech"):
            idle_finding = by_title[f"{mech}: no session is working"]
            self.assertNotIn("Run bounded source discovery", idle_finding["action"], mech)
            self.assertEqual(idle_finding["owner"], {"kind": "claw", "key": "stew"}, mech)
            self.assertEqual(OPS.mech_lane_label(mech, cfg, issues=issues), "steward", mech)
        # Closure hold from the predecessor's closure: reported to the user and named in the action
        hold = by_title["GammaMech: closure obligations hold the goal (1 open)"]
        self.assertEqual(hold["owner"], {"kind": "user", "key": "cycle-status"})
        self.assertEqual(hold["evidence"]["obligations"], ["local.session_durability=unknown (host_unobserved)"])
        self.assertIn("local.session_durability=unknown (host_unobserved)", by_title["GammaMech: no session is working"]["action"])
        # Open-PR limit: two non-draft PRs reach a limit of two
        limit = by_title["DeltaMech: open non-draft PRs at or above the canonical open-PR limit 2"]
        self.assertEqual(limit["owner"], {"kind": "claw", "key": "stew"})
        # Every gate here forbids new work and the discovery claw is these Mechs' only writer without the export, so
        # the idle findings are hand-backs to it (#142)
        self.assertTrue(by_title["DeltaMech: no session is working"]["action"].startswith(
            "Open non-draft PRs are at or above the canonical open-PR limit (2), at the `add_records` stage: report the "
            "held obligations and the stage state for disc"))
        for mech in ("BetaMech", "GammaMech", "DeltaMech", "EpsilonMech", "ZetaMech"):
            self.assertEqual(by_title[f"{mech}: no session is working"]["evidence"]["writer_claw"], "disc", mech)
            self.assertIn("Do not finish, continue or start a goal", by_title[f"{mech}: no session is working"]["action"])
        # An unobservable count (a PR row whose draft flag is not a boolean) or an unknown limit fails closed
        self.assertEqual(cfg["_cycle"]["mechs"]["BetaMech"]["pr_limit_reached"], None)
        self.assertIn("open non-draft PR count unobserved", cfg["_cycle"]["mechs"]["BetaMech"]["routing"])
        self.assertIn("open-PR limit unknown", cfg["_cycle"]["mechs"]["EpsilonMech"]["routing"])
        # The cycle supervisor's own hold
        self.assertIn("ZetaMech: held by the goal-cycle supervisor (held_phase, stop_requested)", by_title)

    def test_goal_null_add_records_and_applicability(self):
        """A cycle whose first stage is add_records (a pinned 1.0.0 parent) has no verified closure yet: its own
        pending steps do not hold discovery, but an unobserved host or a durability alert does; an add_records stage
        that is not enabled never gets discovery."""
        cfg = cycle_config()
        idle = ("AlphaMech", "BetaMech", "GammaMech", "DeltaMech")
        payload = cycle_payload(idle=idle)
        issues = cycle_issues(idle)

        def fresh(name, **local):
            return cycle_row(name, "add_records", stage=1, parent_version="1.0.0", limit=None,
                             limit_source="not_applicable_parent_version",
                             obligations=cycle_obligations(closed=False, local=local))

        rows = [fresh("AlphaMech"), fresh("BetaMech", **{"delete_branch.local": ("unknown", "host_unobserved")}),
                fresh("GammaMech", session_durability=("pending", "durability_alert")),
                cycle_row("DeltaMech", applicability="not_applicable")]
        self._activate(cfg, cycle_export(rows), payload, issues)
        findings = OPS.analyze(payload, {}, issues, cfg)
        by_title = {f["title"]: f for f in findings}
        alpha = cfg["_cycle"]["mechs"]["AlphaMech"]
        self.assertEqual((alpha["closure_hold"], alpha["current_goal_pending"], alpha["routing"]), (False, 11, "discovery allowed"))
        self.assertIn("Run bounded source discovery", by_title["AlphaMech: no session is working"]["action"])
        for mech, label in (("BetaMech", "local.delete_branch.local=unknown (host_unobserved)"),
                            ("GammaMech", "local.session_durability=pending (durability_alert)")):
            gate = cfg["_cycle"]["mechs"][mech]
            self.assertTrue(gate["closure_hold"], mech)
            self.assertIn("closure held", gate["routing"])
            action = by_title[f"{mech}: no session is working"]["action"]
            self.assertNotIn("Run bounded source discovery", action)
            self.assertIn(label, action)
            self.assertNotIn("current goal not yet closed", action)
        # Only a verified predecessor closure raises the closure-hold finding; these are reported in REPORT.md
        self.assertFalse(any("closure obligations hold the goal" in t for t in by_title), list(by_title))
        delta = by_title["DeltaMech: no session is working"]
        self.assertIn("Its applicability is `not_applicable`: start no add_records.", delta["action"])
        self.assertEqual(cfg["_cycle"]["mechs"]["DeltaMech"]["routing"], "add_records paused; applicability not_applicable")
        report = OPS.render_report("run-fresh", payload, {}, issues, findings, cfg)
        self.assertIn("| AlphaMech | `add_records` | waiting | no | none (not_applicable_parent_version); open non-draft 0 | "
                      "current goal not yet closed (11 steps pending, not a hold) | discovery allowed |", report)
        self.assertIn("current goal not yet closed (10 steps pending, not a hold), local.delete_branch.local=unknown "
                      "(host_unobserved) | add_records paused; closure held |", report)

    def test_reader_fails_closed(self):
        cfg = cycle_config()
        good_rows = [cycle_row("AlphaMech")]
        good = cycle_export(good_rows)

        def code(doc=None, raw=None, now=CYCLE_NOW, setup=None, config_=None):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "export.json"
                if setup is not None:
                    path = setup(Path(tmp))
                else:
                    path.write_bytes(raw if raw is not None else json.dumps(doc).encode())
                state = OPS.read_cycle_status({"path": path, "error": None}, config_ or cfg, now=now)
            return state["error"]["code"] if state["error"] else "ok"

        self.assertEqual(code(good), "ok")

        def file_symlink(tmp):
            (tmp / "real.json").write_text(json.dumps(good))
            (tmp / "export.json").symlink_to(tmp / "real.json")
            return tmp / "export.json"

        def parent_symlink(tmp):
            (tmp / "real").mkdir()
            (tmp / "real" / "export.json").write_text(json.dumps(good))
            (tmp / "alias").symlink_to(tmp / "real")
            return tmp / "alias" / "export.json"

        def directory(tmp):
            (tmp / "export.json").mkdir()
            return tmp / "export.json"

        self.assertEqual(code(setup=file_symlink), "symlink")
        self.assertEqual(code(setup=parent_symlink), "symlink")
        self.assertEqual(code(setup=directory), "unreadable")
        self.assertEqual(code(setup=lambda tmp: tmp / "absent.json"), "missing")
        self.assertEqual(code(raw=b"{not json"), "not_json")
        self.assertEqual(code(raw=b'{"schema_version": 1, "schema_version": 1}'), "not_json")
        self.assertEqual(code(raw=json.dumps(good).replace('"cycle": 1', '"cycle": NaN', 1).encode()), "not_json")
        self.assertEqual(code(raw=b"\xff\xfe"), "not_json")
        self.assertEqual(code(dict(good, schema_version=2)), "unsupported_schema")
        self.assertEqual(code(dict(good, schema_version=True)), "unsupported_schema")
        self.assertEqual(code(dict(good, export="other-export")), "unsupported_schema")
        # The envelope is strict: anything outside its closed shape fails the whole document
        for mutate in (lambda d: d["runs"][0]["supervisor"].update(observation="sleepy"),
                       lambda d: d.update(warnings="none"),
                       lambda d: d["exporter"].pop("known_parent_sha256"),
                       lambda d: d["unsupervised_repository_keys"].append("Not-A-Key"),
                       lambda d: d.update(complete="yes")):
            broken = json.loads(json.dumps(good))
            mutate(broken)
            self.assertEqual(code(broken), "schema_violation")
        # A row that cannot be attributed to a Mech fails the document too (it could hide a duplicate row)
        for stray in ("not a row", {"state": "ok"}, dict(cycle_row("BetaMech"), repository_key="Beta Mech")):
            rows = [cycle_row("AlphaMech"), stray]
            unattributed = dict(cycle_export([cycle_row("AlphaMech")]), repositories=rows,
                                state_revision=cycle_revision(rows))
            self.assertEqual(code(unattributed), "schema_violation")
        # A row-level violation is not a document failure (see test_rows_are_validated_one_by_one)
        unknown_phase = json.loads(json.dumps(good))
        unknown_phase["repositories"][0]["status"]["phase"] = "sleeping"
        unknown_phase["state_revision"] = cycle_revision(unknown_phase["repositories"])
        self.assertEqual(code(unknown_phase), "ok")
        self.assertEqual(code(dict(good, exported_at="2026-11-30T11:59:00Z")), "schema_violation")
        self.assertEqual(code(dict(good, observed_at=None)), "schema_violation")
        self.assertEqual(code(dict(good, observed_at=cycle_stamp(CYCLE_NOW - timedelta(minutes=9)))), "schema_violation")
        tampered = json.loads(json.dumps(good))
        tampered["repositories"][0]["stage_key"] = "causal_graphs"
        tampered["repositories"][0]["stage"] = 3
        self.assertEqual(code(tampered), "revision_mismatch")
        stale = cycle_export([cycle_row("AlphaMech", age=timedelta(hours=7))])
        self.assertEqual(code(stale), "stale")
        self.assertEqual(code(cycle_export(good_rows, exported=cycle_stamp(CYCLE_NOW - timedelta(hours=7)))), "stale")
        self.assertEqual(code(stale, config_=cycle_config(thresholds={"cycle_status_max_age_hours": 8})), "ok")
        self.assertEqual(code(cycle_export(good_rows, exported=cycle_stamp(CYCLE_NOW + timedelta(hours=1)))), "future")
        self.assertEqual(code(cycle_export([cycle_row("AlphaMech", age=-timedelta(minutes=5))])), "future")
        with mock.patch.object(OPS, "CYCLE_STATUS_MAX_BYTES", 256):
            self.assertEqual(code(good), "too_large")
        invalid_setting = OPS.cycle_status_setting(None, dict(cfg, cycle_status_json=5))
        self.assertEqual(OPS.read_cycle_status(invalid_setting, cfg)["error"]["code"], "setting_invalid")
        self.assertIsNone(OPS.cycle_status_setting(None, dict(cfg, cycle_status_json=None)))

    def test_unusable_export_blocks_cycle_writer_routing_but_not_excluded_mechs_or_blockers(self):
        cfg = cycle_config(cycle_excluded_mechs=["AlphaMech"])
        approval = session("laptop-a", "mech", "BetaMech", "APPROVAL", target="T9/1")
        payload = cycle_payload(idle=("AlphaMech", "BetaMech", "GammaMech"), extra_sessions=[approval])
        issues = cycle_issues(("AlphaMech", "BetaMech", "GammaMech"),
                              GammaMech={"repo": "example-org/GammaMech", "open_issues": 0, "open_prs": 2,
                                         "prs": [cycle_pr(1, checks="FAILURE"), cycle_pr(2, draft=True, checks="SUCCESS")]})
        stale = cycle_export([cycle_row(m, age=timedelta(hours=7)) for m in ("BetaMech", "GammaMech")])
        state = self._activate(cfg, stale, payload, issues)
        self.assertEqual(state["error"]["code"], "stale")
        findings = OPS.analyze(payload, {}, issues, cfg)
        titles = [f["title"] for f in findings]
        error = self._finding(findings, "goal-cycle status unusable (stale): cycle-dependent writer routing blocked for 2 Mechs")
        self.assertEqual(error["severity"], "critical")
        self.assertEqual(error["evidence"]["mechs"], ["BetaMech", "GammaMech"])
        for mech in ("BetaMech", "GammaMech"):
            self.assertIsNone(OPS.claw_for_mech(mech, {}, cfg, live={"disc", "stew"}, issues=issues))
            self.assertEqual(OPS.mech_lane_label(mech, cfg, issues=issues), "cycle-blocked")
            self.assertNotIn(f"{mech}: no session is working", titles)
        # Never an assumed stage 1 either: no failing-PR repair or triage for a blocked Mech
        self.assertNotIn("GammaMech: 1 PRs with failing checks", titles)
        # Read-only closure classification and human blockers do not depend on cycle state
        self.assertIn("GammaMech: 1 green draft PRs awaiting pre-undraft classification", titles)
        self.assertTrue(any(t.startswith("BetaMech on laptop-a waits for a human") for t in titles), titles)
        # The excluded specialist keeps today's routing through the failure
        self.assertIn("Run bounded source discovery", self._finding(findings, "AlphaMech: no session is working")["action"])
        report = OPS.render_report("run-stale", payload, {}, issues, findings, cfg)
        self.assertIn("is unusable (stale: ", report)
        self.assertIn("| AlphaMech | — | — | — | — | — | excluded (config) |", report)
        self.assertIn("| BetaMech | cycle-blocked |", report)

    def test_row_failures_block_only_that_mech(self):
        cfg = cycle_config()
        idle = CYCLE_MECHS
        payload = cycle_payload(idle=idle)
        issues = cycle_issues(idle, AlphaMech={"repo": "example-org/AlphaMech", "open_issues": 0, "open_prs": 1,
                                               "prs": [cycle_pr(1, checks="FAILURE")]},
                              BetaMech={"repo": "example-org/BetaMech", "open_issues": 150, "open_prs": 30,
                                        "prs": [cycle_pr(n) for n in range(1, 31)]})
        rows = [cycle_row("AlphaMech", state="state_invalid", error_code="malformed_ledger"),
                cycle_row("BetaMech", state="not_initialized", error_code="ledger_absent"),
                cycle_row("GammaMech", phase="unknown"),
                cycle_row("EpsilonMech"), cycle_row("EpsilonMech", run_key="f" * 24),
                cycle_row("ZetaMech", stage_key=None, stage=0),
                cycle_row("EtaMech")]
        state = self._activate(cfg, cycle_export(rows, unsupervised=("deltamech",)), payload, issues)
        self.assertTrue(state["valid"], state["error"])
        expected = {"AlphaMech": "row_state_invalid", "BetaMech": "row_not_initialized", "GammaMech": "phase_unknown",
                    "DeltaMech": "unsupervised", "EpsilonMech": "ambiguous_rows", "ZetaMech": "pre_stage_1"}
        findings = OPS.analyze(payload, {}, issues, cfg)
        titles = [f["title"] for f in findings]
        for mech, reason in expected.items():
            self.assertEqual(cfg["_cycle"]["mechs"][mech]["reason"], reason, mech)
            if reason != "pre_stage_1":
                self.assertIn(f"{mech}: canonical cycle state unusable ({reason}); cycle-dependent writer routing blocked",
                              titles)
            self.assertNotIn(f"{mech}: no session is working", titles)
            self.assertIsNone(OPS.claw_for_mech(mech, {}, cfg, live={"disc", "stew"}, issues=issues), mech)
        self.assertNotIn("AlphaMech: 1 PRs with failing checks", titles)
        self.assertFalse(any(t.startswith("BetaMech: 30 open PRs") or t.startswith("BetaMech: 150 open issues") for t in titles), titles)
        # The sibling with a good row is untouched
        self.assertIn("Run bounded source discovery", self._finding(findings, "EtaMech: no session is working")["action"])
        # A Mech the view never saw is blocked too, not assumed to be at stage 1
        self.assertTrue(OPS.cycle_blocks_writer("UnseenMech", cfg))
        self.assertIsNone(OPS.claw_for_mech("UnseenMech", {}, cfg, live={"disc", "stew"}))

    def test_cycle_excluded_mechs_validation_and_behavior(self):
        def titles(cfg):
            active = dict(cfg, _cycle={"mechs": {}})
            return [f["title"] for f in OPS.cycle_config_findings(active, ["AlphaMech", "BetaMech"])]

        as_string = cycle_config(cycle_excluded_mechs="AlphaMech")
        self.assertEqual(OPS.cycle_excluded_list(as_string), ["AlphaMech"])
        self.assertIn("cycle_excluded_mechs is a string; excluding it as the one-item list ['AlphaMech']", titles(as_string))
        bad = cycle_config(cycle_excluded_mechs={"AlphaMech": True})
        self.assertEqual(OPS.cycle_excluded_list(bad), [])
        self.assertIn("cycle_excluded_mechs must be a list of explicit non-empty Mech names", titles(bad))
        star = cycle_config(cycle_excluded_mechs=["*", "AlphaMech"])
        self.assertEqual(OPS.cycle_excluded_list(star), ["AlphaMech"])
        self.assertIn("cycle_excluded_mechs must be a list of explicit non-empty Mech names", titles(star))
        self.assertEqual(titles(cycle_config(cycle_excluded_mechs=["AlphaMech"])), titles(cycle_config()))
        bad_age = cycle_config(thresholds={"cycle_status_max_age_hours": "6"})
        self.assertIn("thresholds.cycle_status_max_age_hours must be a positive number", titles(bad_age))
        self.assertEqual(OPS.cycle_status_max_age_hours(bad_age), 6)
        # Case-insensitive, and an unknown name is flagged because the intended Mech is still gated
        cfg = cycle_config(cycle_excluded_mechs=["alphamech", "GhostMech"])
        payload = cycle_payload(idle=("AlphaMech", "BetaMech"))
        issues = cycle_issues(("AlphaMech", "BetaMech"))
        self._activate(cfg, cycle_export([cycle_row("BetaMech", "open_issue_triage")]), payload, issues)
        self.assertIsNone(OPS.cycle_gate("AlphaMech", cfg))
        findings = OPS.analyze(payload, {}, issues, cfg)
        found = [f["title"] for f in findings]
        self.assertIn("cycle_excluded_mechs names 'GhostMech', which matches no known Mech", found)
        self.assertNotIn("cycle_excluded_mechs names 'alphamech', which matches no known Mech", found)
        # The excluded Mech has no row yet keeps discovery; the gated sibling is at stage 1
        self.assertIn("Run bounded source discovery", self._finding(findings, "AlphaMech: no session is working")["action"])
        self.assertIn("`open_issue_triage`", self._finding(findings, "BetaMech: no session is working")["action"])
        self.assertEqual(cfg["_cycle"]["mechs"]["AlphaMech"]["routing"], "excluded (config)")
        self.assertEqual(cfg["_cycle"]["mechs"]["GhostMech"]["routing"], "excluded (config)")

    def test_report_section_lists_stage_status_limits_and_held_obligations(self):
        cfg = cycle_config(held_mechs=["DeltaMech"])
        payload = cycle_payload(idle=("AlphaMech", "BetaMech", "GammaMech", "DeltaMech"))
        issues = cycle_issues(("AlphaMech", "BetaMech", "GammaMech", "DeltaMech"),
                              BetaMech={"repo": "example-org/BetaMech", "open_issues": 0, "open_prs": 1, "prs": [cycle_pr(1)]})
        rows = [cycle_row("AlphaMech", "open_issue_triage"), cycle_row("BetaMech"),
                cycle_row("GammaMech", obligations=cycle_obligations(local={"delete_worktree": ("unknown", "host_unobserved")})),
                cycle_row("DeltaMech"), cycle_row("Claw")]
        doc = cycle_export(rows)
        self._activate(cfg, doc, payload, issues)
        findings = OPS.analyze(payload, {}, issues, cfg)
        report = OPS.render_report("run-report", payload, {}, issues, findings, cfg)
        self.assertIn("## Goal cycle status", report)
        self.assertLess(report.index("## Goal cycle status"), report.index("## Findings"))
        self.assertIn(f"state_revision `{doc['state_revision'][:12]}`", report)
        self.assertIn(f"config_fingerprint `{OPS.config_fingerprint(cfg)[:12]}`", report)
        self.assertIn("| Mech | Stage key | Status | Mandatory | Open-PR limit | Held obligations | Routing |", report)
        self.assertIn("| AlphaMech | `open_issue_triage` | waiting | yes | 25 (manifest); open non-draft 0 | "
                      "current goal not yet closed (11 steps pending, not a hold) | open_issue_triage work only |", report)
        self.assertIn("| BetaMech | `add_records` | waiting | no | 25 (manifest); open non-draft 1 | none | discovery allowed |", report)
        self.assertIn("local.delete_worktree=unknown (host_unobserved) | add_records paused; closure held |", report)
        self.assertIn("| DeltaMech | `add_records` |", report)
        self.assertIn("| held (config) |", report)
        self.assertIn(OPS.CANONICAL_OBLIGATION_NOTE, report)
        # Every XMechBay-local obligation state maps to a canonical one (documented mapping, enforced here)
        self.assertEqual(set(OPS.CLOSURE_OBLIGATION_CANONICAL), set(OPS.CLOSURE_OBLIGATION_STATES))
        self.assertTrue(all(status in OPS.CS_OBLIGATION_STATUSES and (reason is None or reason in OPS.CS_OBLIGATION_REASONS)
                            for status, reason in OPS.CLOSURE_OBLIGATION_CANONICAL.values()))
        self.assertEqual(OPS.CLOSURE_OBLIGATION_CANONICAL["unverified_offline"], ("unknown", "host_unobserved"))
        self.assertIn("Export rows matching no observed Mech (repository keys match Mech names case-insensitively): `claw`.", report)

    def test_plan_binding_rejects_changed_revision_config_or_activation(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        rows = [cycle_row("AlphaMech", "open_issue_triage", now=now), cycle_row("BetaMech", now=now)]
        doc = cycle_export(rows, now=now)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = self._write_case(tmp, doc=doc)
            run1, run2, run3 = tmp / "run-1", tmp / "run-2", tmp / "run-3"
            self.assertEqual(self._observe(tmp, run1), 0)
            self.assertEqual(self._observe(tmp, run2), 0)
            self.assertEqual(self._observe(tmp, run3, flag=False), 0)
            # verify-binding needs a plan: a bound run that was never planned is refused
            code, _, err = self._verify_full(argv=["--config", str(tmp / "fleet-ops.json"), "verify-binding", str(run2),
                                                   "--cycle-status-json", str(tmp / "export.json")])
            self.assertEqual(code, 2)
            self.assertIn("this run has no plan/summary.json; run plan first", err)
            bound = json.loads((run1 / OPS.CYCLE_STATUS_RUN_FILE).read_text())
            self.assertEqual(bound["state_revision"], doc["state_revision"])
            self.assertTrue(bound["valid"])
            self.assertIn("## Goal cycle status", (run1 / "REPORT.md").read_text())
            code, err = self._plan(tmp, run1)
            self.assertEqual(code, 0, err)
            summary = json.loads((run1 / "plan/summary.json").read_text())
            self.assertEqual(summary["cycle_binding"]["state_revision"], doc["state_revision"])
            dispatch = (run1 / "plan/DISPATCH.md").read_text()
            self.assertIn(f"Bound to goal-cycle state_revision `{doc['state_revision']}`", dispatch)
            # Every command block is one command list guarded by the read-only binding check (#134): the check and
            # `&& {`, the block's commands inside the braces, then `}`; and that exact check passes. The block that
            # carries add_records discovery (disc, for BetaMech; #136) has the refresh step, ending ` &&`, before its
            # check, which runs in discovery mode; stew's block carries none and is unchanged
            blocks = self._blocks(dispatch)
            self.assertEqual(len(blocks), 2)
            verify_lines, discovery_blocks = [], []
            for block in blocks:
                lines = block.rstrip("\n").splitlines()
                head = 2 if "refresh-cycle-status" in lines[0] else 1
                discovery_blocks.append(head == 2)
                if head == 2:
                    self.assertTrue(lines[0].endswith(" &&"), block)
                    refresh = shlex.split(lines[0][:-len(" &&")])
                    self.assertEqual(refresh[:2], ["python3", str(Path(OPS.__file__).resolve())])
                    self.assertEqual(refresh[refresh.index("refresh-cycle-status") + 1], str(run1.resolve()))
                self.assertEqual(lines[-1], "}", block)
                self.assertGreater(len(lines), head + 1, block)
                self.assertTrue(all(line.startswith("  ") for line in lines[head:-1]), block)
                self.assertFalse(any("verify-binding" in line or "refresh-cycle-status" in line for line in lines[head:]),
                                 block)
                verify_lines.append(lines[head - 1])
            # #143: the discovery block comes after the plain one
            self.assertEqual(discovery_blocks, [False, True])
            for line in verify_lines:
                argv = shlex.split(self._verify_command(line))
                self.assertEqual(argv[:2], ["python3", str(Path(OPS.__file__).resolve())])
                self.assertIn("verify-binding", argv)
                self.assertEqual(argv[argv.index("verify-binding") + 1], str(run1.resolve()))
            self.assertEqual(shlex.split(self._verify_command(verify_lines[1]))[-2:], ["--discovery", "disc"])
            self.assertNotIn("--discovery", verify_lines[0])
            self.assertEqual(self._verify(verify_lines[0]), (0, ""))
            self.assertEqual(self._verify(verify_lines[1]), (0, ""))
            # Pasted whole, a block runs its dispatch commands once its check passes (the discovery block once its
            # refresh rewrote the export and its discovery check passed)
            for block in blocks:
                code, ran = self._run_block(tmp, block)
                self.assertEqual(code, 0)
                self.assertTrue(ran)
            brief = (run1 / "plan/briefs/stew.md").read_text()
            self.assertIn("## Goal cycle (canonical export)", brief)
            self.assertIn("- AlphaMech: canonical stage `open_issue_triage` (status `waiting`, mandatory); "
                          "open_issue_triage work only; canonical open-PR limit 25 (open non-draft 0).", brief)
            self.assertIn("XMechBay's `unverified_offline` is canonical `unknown` with reason `host_unobserved`", brief)
            self.assertIn("- BetaMech: canonical stage `add_records` (status `waiting`); discovery allowed; "
                          "canonical open-PR limit 25 (open non-draft 0).", (run1 / "plan/briefs/disc.md").read_text())
            # The canonical state changed after observe: refused before anything is written
            changed = cycle_export([cycle_row("AlphaMech", "add_records", now=now), cycle_row("BetaMech", now=now)], now=now)
            (tmp / "export.json").write_text(json.dumps(changed))
            code, err = self._plan(tmp, run2)
            self.assertEqual(code, 2)
            self.assertIn("state_revision changed", err)
            self.assertIn("No dispatch commands were written", err)
            self.assertFalse((run2 / "plan").exists())
            code, err = self._plan(tmp, run1)
            self.assertEqual(code, 2)
            # The earlier plan is invalidated, not left usable: plan/STALE, and its own first lines now fail
            self.assertIn("a later plan of this run was refused", (run1 / "plan" / OPS.PLAN_STALE_FILE).read_text())
            code, err = self._verify(verify_lines[1])
            self.assertEqual(code, 2)
            self.assertIn("binding check failed, do not dispatch", err)
            # ... and pasted whole, each block stops at its first step: nothing is copied or pasted, and it exits 2
            for block in blocks:
                self.assertEqual(self._run_block(tmp, block), (2, []))
            # The refused fresh run got no plan/ at all, so no marker either
            self.assertFalse((run2 / "plan").exists())
            # Same rows (same revision) but the export has gone stale since observe
            old = now - timedelta(hours=7)
            (tmp / "export.json").write_text(json.dumps(cycle_export(
                [cycle_row("AlphaMech", "open_issue_triage", now=old), cycle_row("BetaMech", now=old)], now=old)))
            code, err = self._plan(tmp, run2)
            self.assertEqual(code, 2)
            self.assertIn("unusable (stale", err)
            (tmp / "export.json").write_text(json.dumps(doc))
            # The config changed after observe
            data = json.loads((tmp / "fleet-ops.json").read_text())
            data["thresholds"]["pr_backlog_warn"] = 30
            (tmp / "edited.json").write_text(json.dumps(data))
            code, err = self._plan(tmp, run2, config_name="edited.json")
            self.assertEqual(code, 2)
            self.assertIn("config_fingerprint changed", err)
            self.assertFalse((run2 / "plan").exists())
            # Activation must match: a bound run planned without the export, and an unbound run planned with one
            code, err = self._plan(tmp, run2, flag=False)
            self.assertEqual(code, 2)
            self.assertIn("no export is configured now", err)
            code, err = self._plan(tmp, run3)
            self.assertEqual(code, 2)
            self.assertIn("observed without one", err)
            self.assertFalse((run3 / "plan").exists())
            # Unchanged export and config: the second run plans too, and a successful re-plan clears the stale marker
            code, err = self._plan(tmp, run2)
            self.assertEqual(code, 0, err)
            self.assertEqual(self._plan(tmp, run1)[0], 0)
            self.assertFalse(os.path.lexists(run1 / "plan" / OPS.PLAN_STALE_FILE))
            self.assertEqual(self._verify(verify_lines[1])[0], 0)
            # A plan/ written for another binding than the run's is refused by verify-binding
            summary_path = run1 / "plan/summary.json"
            summary = json.loads(summary_path.read_text())
            summary["cycle_binding"]["state_revision"] = "0" * 64
            summary_path.write_text(json.dumps(summary))
            code, err = self._verify(verify_lines[1])
            self.assertEqual(code, 2)
            self.assertIn("another goal-cycle binding", err)
            # recommend recomputes findings with the run's own gates (stage 1 first, no discovery for AlphaMech)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(OPS.main(["--config", str(tmp / "fleet-ops.json"), "recommend", str(run2), "--no-github"]), 0)
            cfg = OPS.load_config(tmp / "fleet-ops.json")
            cfg["_cycle"] = OPS.read_run_cycle_view(run2)
            payload = json.loads((run2 / "sessions.json").read_text())
            issues = json.loads((run2 / "issues.json").read_text())
            self.assertEqual(OPS.analyze(payload, {}, issues, cfg), json.loads((run2 / "findings.json").read_text()))


    def test_config_key_activation_is_relative_to_the_config_and_the_flag_wins(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        doc = cycle_export([cycle_row("AlphaMech", "open_issue_triage", now=now), cycle_row("BetaMech", now=now)], now=now)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = self._write_case(tmp, doc=doc, cfg_extra={"cycle_status_json": "export.json"})
            # Activated by the config key alone; the relative path resolves from the config's directory
            elsewhere = tmp / "elsewhere"
            elsewhere.mkdir()
            cwd = os.getcwd()
            try:
                os.chdir(elsewhere)
                self.assertEqual(self._observe(tmp, tmp / "run-config", flag=False), 0)
                code, err = self._plan(tmp, tmp / "run-config", flag=False)
            finally:
                os.chdir(cwd)
            self.assertEqual(code, 0, err)
            bound = json.loads((tmp / "run-config" / OPS.CYCLE_STATUS_RUN_FILE).read_text())
            self.assertTrue(bound["valid"])
            self.assertEqual(bound["state_revision"], doc["state_revision"])
            # The flag overrides the config key: a corrupt file named by the flag fails closed, though the config's is valid
            (tmp / "corrupt.json").write_text("{")
            argv = ["--config", str(tmp / "fleet-ops.json"), "observe", "--status-json", str(tmp / "payload.json"),
                    "--resources-json", str(tmp / "resources.json"), "--issues-json", str(tmp / "issues.json"),
                    "--out", str(tmp / "run-flag"), "--cycle-status-json", str(tmp / "corrupt.json")]
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(OPS.main(argv), 0)
            flagged = json.loads((tmp / "run-flag" / OPS.CYCLE_STATUS_RUN_FILE).read_text())
            self.assertEqual((flagged["valid"], flagged["error"]["code"], flagged["source"]), (False, "not_json", "corrupt.json"))
            # And a valid flag wins over a config key that names a missing file
            data = json.loads((tmp / "fleet-ops.json").read_text())
            data["cycle_status_json"] = "missing.json"
            (tmp / "fleet-ops.json").write_text(json.dumps(data))
            self.assertEqual(self._observe(tmp, tmp / "run-flag-ok"), 0)
            self.assertTrue(json.loads((tmp / "run-flag-ok" / OPS.CYCLE_STATUS_RUN_FILE).read_text())["valid"])
            code, err = self._plan(tmp, tmp / "run-flag-ok", flag=False)
            self.assertEqual(code, 2)
            self.assertIn("unusable (missing", err)
            self.assertEqual(self._plan(tmp, tmp / "run-flag-ok")[0], 0)

    def test_producer_bound_decides_staleness_and_state_revision(self):
        """#143, on documents the producer built itself: the base runtime exported again 11 min later, when alphamech's
        observation is 16 min old, is stale at the producer's default 900 s bound (state_revision changes and the Mech
        is blocked), and not with --max-age-seconds 1800, which keeps the earlier state_revision and its discovery."""
        later = datetime(2026, 11, 30, 5, 21, tzinfo=timezone.utc)
        base, at_900, at_1800 = (json.loads((FIXTURES / f"cycle-status-export-producer{suffix}.json").read_text())
                                 for suffix in ("", "-later-900s", "-later-1800s"))

        def alpha(doc):
            return next(row for row in doc["repositories"] if row["repository_key"] == "alphamech")

        self.assertEqual([alpha(doc)["status"]["stale"] for doc in (base, at_900, at_1800)], [False, True, False])
        self.assertEqual([doc["exported_at"] for doc in (at_900, at_1800)], [cycle_stamp(later)] * 2)
        self.assertEqual(at_1800["state_revision"], base["state_revision"])
        self.assertNotEqual(at_900["state_revision"], base["state_revision"])
        names = ("AlphaMech", "BetaMech", "GammaMech", "DeltaMech", "EpsilonMech", "ZetaMech", "EtaMech",
                 "ThetaMech", "IotaMech")
        payload, issues = cycle_payload(idle=names), cycle_issues(names)
        # At 900 s every row this runtime supervises is past the producer's bound, so the consumer refuses the whole
        # export as stale and blocks every gated Mech; the 6 h consumer bound never comes into play
        cfg = cycle_config()
        state = self._activate(cfg, at_900, payload, issues, now=later)
        self.assertEqual(state["error"], {"code": "stale", "detail": "no ok row is fresh: every ok row is stale or unusable"})
        self.assertTrue(cfg["_cycle"]["mechs"]["AlphaMech"]["blocked"])
        # At 1800 s the consumer re-derives and accepts the same revision, and alphamech keeps its discovery
        cfg = cycle_config()
        state = self._activate(cfg, at_1800, payload, issues, now=later)
        self.assertTrue(state["valid"], state["error"])
        gate = cfg["_cycle"]["mechs"]["AlphaMech"]
        self.assertFalse(gate["blocked"])
        self.assertTrue(gate["discovery"])
        self.assertEqual(gate["routing"], "discovery allowed")

    def test_producer_generated_export(self):
        """A document generated by the producer itself from a synthetic runtime (reserved example names; see
        scripts/adhoc/generate_cycle_status_fixture.py): every warning form, a stage-0 closure goal, and stale,
        not_initialized, held, unrecognized-tick, unverified-stage-1 and stage-0 rows beside a clean one."""
        names = ("AlphaMech", "BetaMech", "GammaMech", "DeltaMech", "EpsilonMech", "ZetaMech", "EtaMech",
                 "ThetaMech", "IotaMech")
        cfg = cycle_config()
        payload = cycle_payload(idle=names)
        issues = cycle_issues(names)
        state = self._activate(cfg, None, payload, issues, now=PRODUCER_NOW, raw=PRODUCER_EXPORT.read_bytes())
        self.assertTrue(state["valid"], state["error"])
        view = cfg["_cycle"]
        # Warnings are advisory and every producer form is recognized, including requested_key_unsupervised:KEY
        self.assertEqual(view["warning_codes"], {"durability_unverified": 1, "held": 1, "requested_key_unsupervised": 1,
                                                 "row_not_initialized": 1, "stale_observation": 1})
        self.assertEqual(view["unrecognized_warnings"], {})
        gates = view["mechs"]
        self.assertEqual(gates["AlphaMech"]["routing"], "discovery allowed")
        # The closure of adopted work before stage 1 is a closure goal at stage 0
        self.assertEqual(gates["BetaMech"]["closure_goal"], {"cycle": 1, "stage": 0, "parent_version": "2.1.0"})
        self.assertEqual(gates["BetaMech"]["routing"], "open_issue_triage work only")
        self.assertEqual(gates["GammaMech"]["latest_tick"], {"phase": "unknown", "blocker": "unknown"})
        self.assertEqual(gates["GammaMech"]["routing"], "add_records paused; latest supervisor tick unknown")
        self.assertEqual(gates["DeltaMech"]["routing"],
                         "add_records paused; Stage-1 evidence unverified (budget no_verified_closure)")
        self.assertEqual(gates["ThetaMech"]["routing"], "add_records paused; supervisor hold")
        for mech, reason in (("EpsilonMech", "row_stale"), ("ZetaMech", "unsupervised"),
                             ("EtaMech", "row_not_initialized"), ("IotaMech", "pre_stage_1")):
            self.assertEqual((gates[mech]["blocked"], gates[mech]["reason"]), (True, reason), mech)
        self.assertEqual(gates["EpsilonMech"]["detail"], "the producer marks the row stale")
        findings = OPS.analyze(payload, {}, issues, cfg)
        titles = [f["title"] for f in findings]
        self.assertIn("Run bounded source discovery", self._finding(findings, "AlphaMech: no session is working")["action"])
        for mech in ("BetaMech", "GammaMech", "DeltaMech", "ThetaMech"):
            self.assertNotIn("Run bounded source discovery", self._finding(findings, f"{mech}: no session is working")["action"])
        self.assertIn("GammaMech: latest goal-cycle supervisor tick unrecognized (phase unknown, blocker unknown); "
                      "discovery and new work held", titles)
        self.assertIn("DeltaMech: Stage-1 evidence missing or invalid (budget no_verified_closure); discovery blocked", titles)
        self.assertIn("EpsilonMech: canonical cycle state stale (the producer marks the row stale); cycle-dependent writer "
                      "routing blocked", titles)
        self.assertIn("IotaMech: no canonical stage yet (stage 0, closing adopted work before stage 1); cycle-dependent "
                      "writer routing blocked", titles)
        self.assertFalse(any(t.startswith("goal-cycle export carries") for t in titles), titles)
        # An export that selects no row at all (the bare no_rows_selected warning) is valid; every gated Mech is blocked
        cfg = cycle_config()
        state = self._activate(cfg, None, payload, issues, now=PRODUCER_NOW, raw=PRODUCER_EXPORT_NO_ROWS.read_bytes())
        self.assertTrue(state["valid"], state["error"])
        self.assertEqual(cfg["_cycle"]["warning_codes"], {"no_rows_selected": 1, "requested_key_unsupervised": 1})
        self.assertEqual({g["reason"] for g in cfg["_cycle"]["mechs"].values()}, {"no_row", "unsupervised"})

    def test_warnings_are_advisory(self):
        """No warning fails the document or gates anything; an unrecognized one is counted and reported, never echoed."""
        cfg = cycle_config()
        payload = cycle_payload(idle=("AlphaMech", "BetaMech"))
        issues = cycle_issues(("AlphaMech", "BetaMech"))
        rows = [cycle_row("AlphaMech"), cycle_row("BetaMech", "open_issue_triage")]
        warnings = ["requested_key_unsupervised:gammamech", "no_rows_selected", f"held:{CYCLE_RUN}/alphamech",
                    f"future_code:{CYCLE_RUN}", "Odd Text <b>", 7]
        state = self._activate(cfg, cycle_export(rows, warnings=warnings), payload, issues)
        self.assertTrue(state["valid"], state["error"])
        view = cfg["_cycle"]
        self.assertEqual(view["export_warnings"], 6)
        self.assertEqual(view["warning_codes"], {"held": 1, "no_rows_selected": 1, "requested_key_unsupervised": 1})
        self.assertEqual(view["unrecognized_warnings"], {"(malformed)": 2, "future_code": 1})
        self.assertEqual(view["mechs"]["AlphaMech"]["routing"], "discovery allowed")
        findings = OPS.analyze(payload, {}, issues, cfg)
        info = self._finding(findings, "goal-cycle export carries 3 unrecognized warnings ((malformed), future_code); "
                                       "advisory, nothing gated")
        self.assertEqual((info["severity"], info["owner"]), ("info", {"kind": "user", "key": "cycle-status"}))
        report = OPS.render_report("run-warn", payload, {}, issues, findings, cfg)
        self.assertIn("6 export warnings (held 1, no_rows_selected 1, requested_key_unsupervised 1, 3 unrecognized; "
                      "advisory, never gated on)", report)
        self.assertNotIn("Odd Text", report)

    def test_rows_are_validated_one_by_one(self):
        """A malformed, future or stale row blocks only its own Mech; the document fails only as a whole."""
        names = ("AlphaMech", "BetaMech", "GammaMech", "DeltaMech", "EpsilonMech", "ZetaMech", "EtaMech", "ThetaMech",
                 "IotaMech", "KappaMech")
        cfg = cycle_config()
        payload = cycle_payload(idle=names)
        issues = cycle_issues(names)
        recent = {"phase": "waiting", "blocker": None, "observed_at": cycle_stamp(CYCLE_NOW - timedelta(minutes=1))}
        future_tick = dict(recent, observed_at=cycle_stamp(CYCLE_NOW + timedelta(minutes=10)))
        bad_obligation = cycle_obligations()
        bad_obligation["local"][0]["status"] = "unverified_offline"
        carries_state = dict(cycle_row("ZetaMech", state="not_initialized", error_code="ledger_absent"), cycle=1)
        rows = [cycle_row("AlphaMech", phase="sleeping"), cycle_row("BetaMech", tick=recent),
                cycle_row("GammaMech", age=-timedelta(minutes=5)), cycle_row("DeltaMech", stale=True),
                cycle_row("EpsilonMech", age=timedelta(hours=7)), carries_state,
                cycle_row("EtaMech", tick=future_tick), cycle_row("ThetaMech", obligations=bad_obligation),
                # #138: stage_count is bounded 4..7 like the producer's schema
                dict(cycle_row("IotaMech"), stage_count=8), dict(cycle_row("KappaMech"), stage_count=3)]
        state = self._activate(cfg, cycle_export(rows), payload, issues)
        self.assertTrue(state["valid"], state["error"])
        expected = {"AlphaMech": ("row_invalid", "repositories[0].status.phase: value outside the documented closed set"),
                    "GammaMech": ("row_future", "observed_at or the latest tick is in the future"),
                    "DeltaMech": ("row_stale", "the producer marks the row stale"),
                    "EpsilonMech": ("row_stale", "observed_at is older than 6 h"),
                    "ZetaMech": ("row_invalid", "repositories[5]: a row that is not ok carries no state"),
                    "EtaMech": ("row_future", "observed_at or the latest tick is in the future"),
                    "ThetaMech": ("row_invalid", "repositories[7].closure_obligations.local[0].status: value outside the "
                                                 "documented closed set"),
                    "IotaMech": ("row_invalid", "repositories[8].stage_count: must be an integer in range"),
                    "KappaMech": ("row_invalid", "repositories[9].stage_count: must be an integer in range")}
        gates = cfg["_cycle"]["mechs"]
        for mech, (reason, detail) in expected.items():
            self.assertEqual((gates[mech]["reason"], gates[mech]["detail"]), (reason, detail), mech)
        self.assertEqual(gates["BetaMech"]["routing"], "discovery allowed")
        findings = OPS.analyze(payload, {}, issues, cfg)
        self.assertIn("Run bounded source discovery", self._finding(findings, "BetaMech: no session is working")["action"])
        self.assertFalse(any(f["severity"] == "critical" for f in findings))

        # The whole document is stale only when it has a stale ok row and no fresh one
        def error(rows_):
            return self._activate(cycle_config(), cycle_export(rows_), payload, issues)["error"]

        self.assertEqual(error([cycle_row("DeltaMech", stale=True), cycle_row("EpsilonMech", age=timedelta(hours=7)),
                                cycle_row("AlphaMech", phase="sleeping")])["code"], "stale")
        self.assertIsNone(error([cycle_row("DeltaMech", stale=True), cycle_row("BetaMech")]))
        # The envelope's observed_at cannot be checked against a row whose observation is unreadable: it then only has
        # to be no later than every readable ok row
        doc = cycle_export([cycle_row("BetaMech"), cycle_row("AlphaMech", age=timedelta(minutes=30))])
        doc["repositories"][1]["observed_at"] = "yesterday"
        doc["state_revision"] = cycle_revision(doc["repositories"])
        self.assertEqual(doc["observed_at"], cycle_stamp(CYCLE_NOW - timedelta(minutes=30)))
        check = cycle_config()
        self.assertTrue(self._activate(check, doc, payload, issues)["valid"])
        self.assertEqual(check["_cycle"]["mechs"]["AlphaMech"]["reason"], "row_invalid")
        doc["observed_at"] = cycle_stamp(CYCLE_NOW - timedelta(minutes=1))
        self.assertEqual(self._activate(cycle_config(), doc, payload, issues)["error"]["code"], "schema_violation")

    def test_unknown_latest_tick_and_missing_stage_one_evidence_block_discovery(self):
        names = ("AlphaMech", "BetaMech", "GammaMech", "DeltaMech", "EpsilonMech", "ZetaMech", "EtaMech")
        cfg = cycle_config()
        payload = cycle_payload(idle=names)
        issues = cycle_issues(names)
        at = cycle_stamp(CYCLE_NOW - timedelta(minutes=1))
        invalid_issues = cycle_row("EpsilonMech")
        invalid_issues["stage1_inventory_status"]["issues"]["state"] = "invalid"
        pending_prs = cycle_row("ZetaMech")
        pending_prs["stage1_inventory_status"]["prs"]["state"] = "pending_freshness"
        rows = [cycle_row("AlphaMech", tick={"phase": "unknown", "blocker": None, "observed_at": at}),
                cycle_row("BetaMech", tick={"phase": "waiting", "blocker": "unknown", "observed_at": at}),
                cycle_row("GammaMech", budget="no_verified_closure"), cycle_row("DeltaMech", budget="invalid"),
                invalid_issues, pending_prs, cycle_row("EtaMech", tick={"phase": "waiting", "blocker": None, "observed_at": at})]
        self._activate(cfg, cycle_export(rows), payload, issues)
        gates = cfg["_cycle"]["mechs"]
        self.assertEqual(gates["EtaMech"]["routing"], "discovery allowed")
        self.assertEqual(gates["AlphaMech"]["routing"], "add_records paused; latest supervisor tick unknown")
        self.assertEqual(gates["BetaMech"]["routing"], "add_records paused; latest supervisor tick unknown")
        for mech, text in (("GammaMech", "budget no_verified_closure"), ("DeltaMech", "budget invalid"),
                           ("EpsilonMech", "budget consumed, issue inventory invalid"),
                           ("ZetaMech", "budget consumed, PR inventory pending_freshness")):
            self.assertEqual(gates[mech]["routing"], f"add_records paused; Stage-1 evidence unverified ({text})", mech)
        findings = OPS.analyze(payload, {}, issues, cfg)
        for mech in names[:-1]:
            action = self._finding(findings, f"{mech}: no session is working")["action"]
            self.assertNotIn("Run bounded source discovery", action, mech)
            self.assertEqual(OPS.mech_lane_label(mech, cfg, issues=issues), "steward", mech)
        self.assertIn("latest tick is unrecognized (phase unknown, blocker None)",
                      self._finding(findings, "AlphaMech: no session is working")["action"])
        self.assertIn("stage-1 evidence is missing or invalid (budget no_verified_closure)",
                      self._finding(findings, "GammaMech: no session is working")["action"])
        self.assertIn("Run bounded source discovery", self._finding(findings, "EtaMech: no session is working")["action"])
        tick = self._finding(findings, "BetaMech: latest goal-cycle supervisor tick unrecognized (phase waiting, blocker "
                                       "unknown); discovery and new work held")
        self.assertEqual(tick["owner"], {"kind": "user", "key": "cycle-status"})

    def test_supervisor_hold_and_open_pr_limit_leave_backlog_report_and_close_only(self):
        cfg = cycle_config()
        idle = ("AlphaMech", "BetaMech", "GammaMech")
        payload = cycle_payload(idle=idle)

        def repo(name):
            prs = [cycle_pr(1, checks="FAILURE"), cycle_pr(2, draft=True, updated_at="2026-10-01T00:00:00Z")]
            return {"repo": f"example-org/{name}", "open_issues": 0, "open_prs": 2, "prs": prs}

        issues = {name: repo(name) for name in idle}
        # DeltaMech: a PR whose draft flag is unobserved leaves its count against the limit of 2 unresolved
        idle += ("DeltaMech",)
        issues["DeltaMech"] = dict(repo("DeltaMech"), open_prs=3)
        issues["DeltaMech"]["prs"].append(cycle_pr(3, draft=None))
        # #135: a closure hold and an unrecognized latest tick restrict the backlog too
        idle += ("EpsilonMech", "ZetaMech")
        issues.update(EpsilonMech=repo("EpsilonMech"), ZetaMech=repo("ZetaMech"))
        payload = cycle_payload(idle=idle)
        at = cycle_stamp(CYCLE_NOW - timedelta(minutes=1))
        rows = [cycle_row("AlphaMech", phase="blocked", hold_reasons=("held_phase", "stop_requested")),
                cycle_row("BetaMech", "causal_graphs", limit=1), cycle_row("GammaMech", "causal_graphs"),
                cycle_row("DeltaMech", "causal_graphs", limit=2),
                cycle_row("EpsilonMech", "causal_graphs", obligations=cycle_obligations(
                    local={"session_durability": ("unknown", "host_unobserved")})),
                cycle_row("ZetaMech", "causal_graphs", tick={"phase": "unknown", "blocker": None, "observed_at": at})]
        self._activate(cfg, cycle_export(rows), payload, issues)
        findings = OPS.analyze(payload, {}, issues, cfg)
        days = OPS.DEFAULT_THRESHOLDS["pr_stale_days"]
        closure = "Closure obligations hold the goal (local.session_durability=unknown (host_unobserved))"
        for mech, why in (("AlphaMech", "The cycle supervisor holds this Mech (held_phase, stop_requested)"),
                          ("BetaMech", "Open non-draft PRs are at or above the canonical open-PR limit (1)"),
                          ("DeltaMech", "The canonical open-PR limit check is unresolved (unobserved count or unknown limit)"),
                          ("EpsilonMech", closure),
                          ("ZetaMech", "The cycle supervisor's latest tick is unrecognized (phase unknown, blocker None)")):
            failing = self._finding(findings, f"{mech}: 1 PRs with failing checks")["action"]
            stale = self._finding(findings, f"{mech}: 1 draft PRs untouched for {days}+ days")["action"]
            self.assertTrue(failing.startswith(f"{why}: report each failing PR's cause"), failing)
            self.assertTrue(stale.startswith(f"{why}: report each stale draft and close obsolete ones"), stale)
            for text in (failing, stale):
                self.assertNotIn("Fix or close", text)
                self.assertNotIn("Advance, split", text)
                self.assertIn("split or open no PR", text)
        # Every reason but a closure hold also rules out fixing failing PRs; a closure hold keeps only the PR that closes
        # a held obligation, so the obligations can still be finished (stale drafts are never advanced under a gate)
        zeta = self._finding(findings, "ZetaMech: 1 PRs with failing checks")["action"]
        self.assertTrue(zeta.endswith("fix, advance, split or open no PR until a tick is recognized again."), zeta)
        self.assertTrue(self._finding(findings, f"ZetaMech: 1 draft PRs untouched for {days}+ days")["action"].endswith(
            "advance (undraft), split or open no PR until a tick is recognized again."))
        self.assertTrue(self._finding(findings, "EpsilonMech: 1 PRs with failing checks")["action"].endswith(
            "fix only a PR that closes a held obligation, and split or open no PR until they are verified."))
        self.assertTrue(self._finding(findings, f"EpsilonMech: 1 draft PRs untouched for {days}+ days")["action"].endswith(
            "advance (undraft), split or open no PR until they are verified."))
        # Control: neither held nor at the limit
        self.assertEqual(self._finding(findings, "GammaMech: 1 PRs with failing checks")["action"],
                         "Fix or close each failing PR; file an issue for any infrastructure cause.")
        self.assertEqual(self._finding(findings, f"GammaMech: 1 draft PRs untouched for {days}+ days")["action"],
                         "Advance, split or close each stale draft with a reason.")

    def test_excluded_or_held_mechs_and_the_export(self):
        """An excluded Mech the export reports raises a warning (it is routed as without an export, hold included); a
        Mech both held and excluded is reported as held."""
        cfg = cycle_config(cycle_excluded_mechs=["AlphaMech", "BetaMech", "GammaMech", "DeltaMech"],
                           held_mechs=["DeltaMech"])
        idle = ("AlphaMech", "BetaMech", "GammaMech", "DeltaMech")
        payload = cycle_payload(idle=idle)
        issues = cycle_issues(idle)
        rows = [cycle_row("AlphaMech", phase="blocked", hold_reasons=("stop_requested",)), cycle_row("BetaMech"),
                cycle_row("DeltaMech")]
        self._activate(cfg, cycle_export(rows), payload, issues)
        findings = OPS.analyze(payload, {}, issues, cfg)
        titles = [f["title"] for f in findings]
        held = self._finding(findings, "AlphaMech: excluded from goal-cycle gating, but the export reports it held by the "
                                       "cycle supervisor (stop_requested)")
        self.assertEqual((held["severity"], held["owner"]), ("warning", {"kind": "user", "key": "config"}))
        self.assertIn("BetaMech: excluded from goal-cycle gating, but the export reports it", titles)
        self.assertFalse(any(t.startswith("GammaMech: excluded") or t.startswith("DeltaMech: excluded") for t in titles), titles)
        self.assertEqual(cfg["_cycle"]["mechs"]["DeltaMech"]["routing"], "held (config)")
        report = OPS.render_report("run-held", payload, {}, issues, findings, cfg)
        self.assertIn("| DeltaMech | `add_records` | waiting | no | 25 (manifest); open non-draft unknown | none | "
                      "held (config) |", report)

    def test_cycle_gated_mechs_limits_gating_to_the_canary(self):
        cfg = cycle_config(cycle_gated_mechs=["alphamech"])
        idle = ("AlphaMech", "BetaMech", "GammaMech")
        payload = cycle_payload(idle=idle)
        issues = cycle_issues(idle)
        self._activate(cfg, cycle_export([cycle_row("AlphaMech", "open_issue_triage")]), payload, issues)
        self.assertEqual(cfg["_cycle"]["gated_only"], ["alphamech"])
        for mech in ("BetaMech", "GammaMech", "UnseenMech"):
            self.assertIsNone(OPS.cycle_gate(mech, cfg), mech)
        self.assertEqual(cfg["_cycle"]["mechs"]["BetaMech"]["routing"], "not gated (cycle_gated_mechs)")
        findings = OPS.analyze(payload, {}, issues, cfg)
        titles = [f["title"] for f in findings]
        # Outside the canary: routed exactly as without an export, with no missing-row warning
        self.assertIn("Run bounded source discovery", self._finding(findings, "BetaMech: no session is working")["action"])
        self.assertFalse(any("canonical cycle state" in t for t in titles), titles)
        self.assertIn("`open_issue_triage`", self._finding(findings, "AlphaMech: no session is working")["action"])
        report = OPS.render_report("run-canary", payload, {}, issues, findings, cfg)
        self.assertIn("Gating is limited to cycle_gated_mechs: alphamech; every other Mech routes as without an export.", report)
        # An unusable export blocks only the canary
        cfg = cycle_config(cycle_gated_mechs=["AlphaMech"])
        self._activate(cfg, None, payload, issues, raw=b"{")
        findings = OPS.analyze(payload, {}, issues, cfg)
        self._finding(findings, "goal-cycle status unusable (not_json): cycle-dependent writer routing blocked for 1 Mechs")
        self.assertTrue(OPS.cycle_blocks_writer("AlphaMech", cfg))
        self.assertFalse(OPS.cycle_blocks_writer("BetaMech", cfg))
        self.assertIn("Run bounded source discovery", self._finding(findings, "BetaMech: no session is working")["action"])

        def scope(value):
            check = cycle_config(cycle_gated_mechs=value)
            check["_cycle"] = {"mechs": {}}
            return OPS.cycle_gated_list(check), [f["title"] for f in OPS.cycle_config_findings(check, idle)]

        everything = ("cycle_gated_mechs names no Mech it can gate (not a list of Mech names, '*' or empty), so every "
                      "Mech is gated")
        for value in ([], ["*"], ["*", "AlphaMech"], {"AlphaMech": True}, 5, " "):
            gated, found = scope(value)
            self.assertIsNone(gated, value)
            self.assertIn(everything, found, value)
        self.assertEqual(scope("AlphaMech"), (["AlphaMech"], ["cycle_gated_mechs is a string; gating it as the one-item list "
                                                             "['AlphaMech']"]))
        self.assertEqual(scope(["AlphaMech", ""]), (["AlphaMech"], ["cycle_gated_mechs must be a list of explicit non-empty "
                                                                   "Mech names"]))
        self.assertEqual(scope(["AlphaMech", "GhostMech"])[1], ["cycle_gated_mechs names 'GhostMech', which matches no "
                                                                "known Mech"])
        self.assertEqual(scope(None), (None, []))

    def test_cycle_config_warnings_need_an_active_export(self):
        cfg = cycle_config(cycle_excluded_mechs="GhostMech", cycle_gated_mechs={},
                           thresholds={"cycle_status_max_age_hours": "six"})
        payload = cycle_payload(idle=("AlphaMech",))
        issues = cycle_issues(("AlphaMech",))
        inactive = [f["title"] for f in OPS.analyze(payload, {}, issues, cfg)]
        self.assertFalse(any("cycle_" in t for t in inactive), inactive)
        self._activate(cfg, cycle_export([cycle_row("AlphaMech")]), payload, issues)
        active = [f["title"] for f in OPS.analyze(payload, {}, issues, cfg)]
        for title in ("cycle_excluded_mechs is a string; excluding it as the one-item list ['GhostMech']",
                      "cycle_excluded_mechs names 'GhostMech', which matches no known Mech",
                      "thresholds.cycle_status_max_age_hours must be a positive number"):
            self.assertIn(title, active)
        self.assertTrue(any(t.startswith("cycle_gated_mechs names no Mech it can gate") for t in active), active)

    def test_stage_zero_legacy_stage_and_blocker_messages(self):
        cfg = cycle_config()
        idle = ("AlphaMech", "BetaMech", "GammaMech")
        payload = cycle_payload(idle=idle)
        issues = cycle_issues(idle)
        rows = [cycle_row("AlphaMech", stage_key=None, stage=0),
                cycle_row("BetaMech", stage_key=None, stage=5, parent_version="1.0.0", limit=None,
                          limit_source="not_applicable_parent_version", hold_reasons=("legacy_migration_required",)),
                cycle_row("GammaMech", "causal_graphs", blocker_code="agent_busy")]
        self._activate(cfg, cycle_export(rows), payload, issues)
        findings = OPS.analyze(payload, {}, issues, cfg)
        stage0 = self._finding(findings, "AlphaMech: no canonical stage yet (stage 0, closing adopted work before stage 1); "
                                         "cycle-dependent writer routing blocked")
        legacy = self._finding(findings, "BetaMech: no canonical stage key (stage 5 is outside the pinned stage plan "
                                         "(legacy_migration_required)); cycle-dependent writer routing blocked")
        for item in (stage0, legacy):
            self.assertNotIn("Restore this Mech's row", item["action"])
        self.assertIn("start stage 1", stage0["action"])
        self.assertIn("migrate the legacy cycle", legacy["action"])
        report = OPS.render_report("run-stage0", payload, {}, issues, findings, cfg)
        self.assertIn("| GammaMech | `causal_graphs` | waiting (blocker: agent_busy) |", report)
        self.assertIn("A legacy (ledger schema_version 1) row has applicability `unknown`", report)

    def test_unusable_export_with_the_same_error_still_plans_and_clock_changes_refuse(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        old = now - timedelta(hours=7)
        stale = cycle_export([cycle_row("AlphaMech", "open_issue_triage", now=old), cycle_row("BetaMech", now=old)], now=old)
        with tempfile.TemporaryDirectory() as tmp:
            # BetaMech stays outside gating, so the plan has claw work that does not depend on the export
            tmp = self._write_case(tmp, doc=stale, cfg_extra={"cycle_excluded_mechs": ["BetaMech"]})
            run = tmp / "run-stale"
            self.assertEqual(self._observe(tmp, run), 0)
            self.assertEqual(json.loads((run / OPS.CYCLE_STATUS_RUN_FILE).read_text())["error"]["code"], "stale")
            # Unusable at observe and at plan with the same code: plan proceeds (observe already blocked the Mechs)
            code, err = self._plan(tmp, run)
            self.assertEqual(code, 0, err)
            dispatch = (run / "plan/DISPATCH.md").read_text()
            self.assertIn("Bound to a goal-cycle export that was unusable at observe (`stale`)", dispatch)
            briefs = [p.read_text() for p in sorted((run / "plan/briefs").glob("*.md"))]
            self.assertTrue(briefs)
            for brief in briefs:
                self.assertIn("This brief is bound to a goal-cycle export that was unusable at observe (`stale`)", brief)
                self.assertNotIn("None", brief)
            line = dispatch.split("```bash\n")[1].splitlines()[0]
            # verify-binding is read-only, whether it passes or fails
            before = self._snapshot(run)
            code, out, _ = self._verify_full(line)
            self.assertEqual(code, 0)
            self.assertIn("binding ok: export unusable at observe and now (stale)", out)
            self.assertEqual(self._snapshot(run), before)
            (tmp / "export.json").write_text("[]")
            self.assertEqual(self._verify(line)[0], 2)
            self.assertEqual(self._snapshot(run), before)
            (tmp / "export.json").write_text(json.dumps(stale))
            # Another code is a different situation: refused, and the existing plan is marked stale
            (tmp / "export.json").write_text("{")
            code, err = self._plan(tmp, run)
            self.assertEqual(code, 2)
            self.assertIn("unusable (not_json", err)
            self.assertTrue((run / "plan" / OPS.PLAN_STALE_FILE).exists())
            self.assertEqual(self._verify(line)[0], 2)
            # The marker alone keeps the old plan unusable, even once the binding would hold again
            (tmp / "export.json").write_text(json.dumps(stale))
            code, err = self._verify(line)
            self.assertEqual(code, 2)
            self.assertIn("marks this run's plan stale", err)
            # A successful re-plan replaces the plan in full and clears the marker
            self.assertEqual(self._plan(tmp, run)[0], 0)
            self.assertFalse(os.path.lexists(run / "plan" / OPS.PLAN_STALE_FILE))
            self.assertEqual(self._verify(line)[0], 0)
            # A usable export after an unusable observation needs a new observe
            fresh = cycle_export([cycle_row("AlphaMech", "open_issue_triage", now=now), cycle_row("BetaMech", now=now)],
                                 now=now)
            (tmp / "export.json").write_text(json.dumps(fresh))
            code, err = self._plan(tmp, run)
            self.assertEqual(code, 2)
            self.assertIn("unusable at observe (stale) but is usable now", err)
            # Same rows, so the same state_revision, but one row ages past the bound after observe: refused
            aging = cycle_export([cycle_row("AlphaMech", "open_issue_triage", now=now, age=timedelta(hours=5)),
                                  cycle_row("BetaMech", now=now)], now=now)
            (tmp / "export.json").write_text(json.dumps(aging))
            run2 = tmp / "run-aging"
            self.assertEqual(self._observe(tmp, run2), 0)
            cfg = OPS.load_config(tmp / "fleet-ops.json")
            setting = {"path": tmp / "export.json", "error": None}
            self.assertIsNotNone(OPS.verify_cycle_binding(run2, cfg, setting, now=now + timedelta(minutes=30)))
            with self.assertRaises(OPS.PlanRefused) as refused:
                OPS.verify_cycle_binding(run2, cfg, setting, now=now + timedelta(hours=2))
            self.assertIn("per-Mech goal-cycle gates changed since observe (row freshness against the clock): AlphaMech",
                          str(refused.exception))

    def test_active_export_never_widens_the_issue_backlog(self):
        """#132: with discover_ignores_issue_backlog and role routing, a gated Mech's issue backlog is triage-only with
        the export wherever it is triage-only without it (the cycle's lane cap changes the lane, not that), and a gate
        that forbids new work leaves triage and close actions only, also for a claw that is the Mech's own writer."""
        names = ("AlphaMech", "BetaMech", "GammaMech", "DeltaMech", "EpsilonMech", "ZetaMech", "EtaMech", "ThetaMech",
                 "IotaMech")
        # #142: ThetaMech (closure hold) and IotaMech (supervisor hold at record_review) are idle: no session works
        idle = ("ThetaMech", "IotaMech")
        at = cycle_stamp(CYCLE_NOW - timedelta(minutes=1))
        closure_hold = cycle_obligations(local={"session_durability": ("unknown", "host_unobserved")})
        rows = [cycle_row("AlphaMech", phase="blocked", hold_reasons=("held_phase",)),
                cycle_row("BetaMech", obligations=closure_hold),
                cycle_row("GammaMech", tick={"phase": "unknown", "blocker": None, "observed_at": at}),
                cycle_row("DeltaMech", limit=3), cycle_row("EpsilonMech", limit=None, limit_source="invalid_frozen_scope"),
                cycle_row("ZetaMech", "open_issue_triage"), cycle_row("EtaMech"),
                cycle_row("ThetaMech", obligations=closure_hold),
                cycle_row("IotaMech", "record_review", phase="blocked", hold_reasons=("held_phase",))]
        issues = cycle_issues(names)
        stale_draft = cycle_pr(9, draft=True, updated_at="2026-10-01T00:00:00Z")
        for name in names:
            issues[name].update(open_issues=160, open_prs=1, prs=[stale_draft])
        issues["DeltaMech"].update(open_prs=4, prs=[cycle_pr(1), cycle_pr(2), cycle_pr(3), stale_draft])
        # Every other Mech has a stalled or paused goal, and every Mech a large watched path on the stewardship claw's host
        busy = [m for m in names if m not in idle]
        goals = dict(zip(busy, ("Goal stalled", "Goal paused") * 4))
        payload = cycle_payload(idle=idle, extra_sessions=[session("laptop-a", "mech", m, goals[m], target=f"T{n}/1")
                                                           for n, m in enumerate(busy, 3 + len(idle))])
        resources = {"laptop-a": healthy_host(watched=[{"path": f"~/work/{m}/.temp", "exists": True, "gib": 150.0 + n}
                                                       for n, m in enumerate(names)])}
        thresholds = dict(json.loads((EXAMPLES / "fleet-ops.json").read_text())["thresholds"],
                          discover_ignores_issue_backlog=True)
        why = {"AlphaMech": "The cycle supervisor holds this Mech (held_phase)",
               "BetaMech": "Closure obligations hold the goal (local.session_durability=unknown (host_unobserved))",
               "GammaMech": "The cycle supervisor's latest tick is unrecognized (phase unknown, blocker None)",
               "DeltaMech": "Open non-draft PRs are at or above the canonical open-PR limit (3)",
               "EpsilonMech": "The canonical open-PR limit check is unresolved (unobserved count or unknown limit)",
               "ThetaMech": "Closure obligations hold the goal (local.session_durability=unknown (host_unobserved))",
               "IotaMech": "The cycle supervisor holds this Mech (held_phase)"}
        claw = {"host": "laptop-a", "repo": "sample-claw", "brief_dir": "~/agent-work/claw/fleet-ops/x"}
        discovery_and_stewardship = {
            "disc": dict(claw, tmux_session="example-disc", roles=["discovery_supervisor"], mechs=[], cohort_mechs=list(names)),
            "stew": dict(claw, tmux_session="example-stew", roles=["stewardship_supervisor", "cycle_supervisor"], mechs=["*"])}
        cycle_writer = {"cyc": dict(claw, tmux_session="example-stew", roles=["cycle_supervisor"], cohort_mechs=list(names))}

        def run(claws, key, export):
            cfg = cycle_config(claws=claws, thresholds=thresholds)
            if export:
                self._activate(cfg, cycle_export(rows), payload, issues)
            findings = OPS.analyze(payload, resources, issues, cfg)
            backlog = {m: self._finding(findings, f"{m}: 160 open issues, {issues[m]['open_prs']} open PRs") for m in names}
            items = [f for f in findings if f["owner"] == {"kind": "claw", "key": key}]
            brief = OPS.render_brief("run", key, cfg["claws"][key], items, "~/x", cfg["thresholds"],
                                     cycle_view=cfg.get("_cycle"))
            return findings, backlog, brief

        def resolves(item):
            return "resolve open review/curation issues" in item["action"]

        def idle_findings(findings, mech):
            return [f for f in findings if f["title"] == f"{mech}: no session is working"]

        # A discovery claw writes these Mechs; the stewardship/cycle claw only triages their issues
        findings_before, before, brief_before = run(discovery_and_stewardship, "stew", export=False)
        findings, after, brief_after = run(discovery_and_stewardship, "stew", export=True)
        # #142: an idle Mech under a gate that forbids new work, whose only writer without the export is the discovery
        # claw, is handed back to that claw: the stewardship claw reports its held obligations and stage state, and
        # finishes, continues or starts nothing
        for mech in idle:
            [prior] = idle_findings(findings_before, mech)
            self.assertEqual(prior["owner"], {"kind": "claw", "key": "disc"}, mech)
            self.assertIn("Run bounded source discovery", prior["action"])
            [handback] = idle_findings(findings, mech)
            self.assertEqual(handback["owner"], {"kind": "claw", "key": "stew"}, mech)
            self.assertEqual(handback["evidence"]["writer_claw"], "disc", mech)
            self.assertTrue(handback["evidence"]["triage_only"], mech)
            self.assertEqual((handback["evidence"]["mode"], handback["evidence"]["lane_without_cycle"]),
                             ("steward", "discover"), mech)
            self.assertIn("report the held obligations and the stage state for disc, this Mech's only writer without "
                          "the goal-cycle export, or the user. Do not finish, continue or start a goal, push, or delete "
                          "a branch or worktree", handback["action"])
        self.assertTrue(idle_findings(findings, "ThetaMech")[0]["action"].startswith(
            f"{why['ThetaMech']}, at the `add_records` stage: report the held obligations"))
        self.assertTrue(idle_findings(findings, "IotaMech")[0]["action"].startswith(
            f"{why['IotaMech']}, at the `record_review` stage: report the held obligations"))
        for mech in names:
            self.assertTrue(before[mech]["action"].startswith("Triage open issues only"), mech)
            self.assertTrue(before[mech]["evidence"].get("triage_only"), mech)
            self.assertEqual(after[mech]["owner"], {"kind": "claw", "key": "stew"}, mech)
            self.assertFalse(resolves(after[mech]), (mech, after[mech]["action"]))
        for mech, reason in why.items():
            self.assertTrue(after[mech]["action"].startswith(f"{reason}: triage open issues only (label, deduplicate, "
                                                             "close obsolete ones with a reason) via gh; resolve none, edit "
                                                             "no record files and open no PR until"), after[mech]["action"])
            self.assertTrue(after[mech]["evidence"]["cycle_triage_only"], mech)
        # No hold, but Stage 1 first: the lane is capped to steward, and the issues stay triage-only
        self.assertEqual(after["ZetaMech"]["evidence"]["mode"], "steward")
        self.assertTrue(after["ZetaMech"]["action"].startswith("Triage open issues only"))
        self.assertIn("the cycle's lane cap does not change that", after["ZetaMech"]["action"])
        # Discovery allowed: exactly as without the export
        strip = lambda item: {k: v for k, v in item.items() if k != "id"}  # noqa: E731
        self.assertEqual(strip(after["EtaMech"]), strip(before["EtaMech"]))
        self.assertFalse(any("Triage and resolve" in f["action"] for f in findings))
        self.assertIn("- Triage-only Mechs (AlphaMech, BetaMech, DeltaMech, EpsilonMech, EtaMech, GammaMech, IotaMech, "
                      "ThetaMech, ZetaMech)", brief_before)
        self.assertNotIn("Goal-cycle triage-only", brief_before)
        self.assertNotIn("Triage and resolve", brief_after)
        self.assertIn("- Goal-cycle triage-only issue backlogs (AlphaMech, BetaMech, DeltaMech, EpsilonMech, GammaMech, "
                      "IotaMech, ThetaMech, ZetaMech): ", brief_after)
        # The handed-back idle Mechs keep the stewardship brief's Triage-only Mechs rule (#142)
        self.assertIn("- Triage-only Mechs (EtaMech, IotaMech, ThetaMech): another claw is their only writer", brief_after)
        # The same holds for every other finding of a Mech under a gate that forbids new work: its stale draft, stalled
        # or paused goal, idle stage and watched path are reported, never advanced, repaired, resumed, finished,
        # continued or requested from its session
        self.assert_gated_findings_report_only(findings, "stew", why, idle=idle)

        # A cycle supervisor that is these Mechs' own writer resolves their issues without the export; a gate that
        # forbids new work leaves it triage only, and the lane cap alone keeps what it had
        findings_before, before, _ = run(cycle_writer, "cyc", export=False)
        findings, after, brief_after = run(cycle_writer, "cyc", export=True)
        for mech in names:
            self.assertTrue(resolves(before[mech]), mech)
            self.assertEqual(after[mech]["owner"], {"kind": "claw", "key": "cyc"}, mech)
            self.assertTrue(resolves(after[mech]) <= resolves(before[mech]), mech)
        for mech, reason in why.items():
            self.assertTrue(after[mech]["action"].startswith(f"{reason}: triage open issues only"), after[mech]["action"])
        self.assertEqual(after["ZetaMech"]["action"], "Triage and resolve open review/curation issues by theme "
                         "(fleet-issue-review) as this Mech's writer; the goal cycle keeps it out of discovery meanwhile.")
        self.assertEqual(strip(after["EtaMech"]), strip(before["EtaMech"]))
        self.assertIn("- Goal-cycle triage-only issue backlogs (AlphaMech, BetaMech, DeltaMech, EpsilonMech, GammaMech, "
                      "IotaMech, ThetaMech): ", brief_after)
        # The cycle claw owns its idle Mechs with and without the export, so their stage action is not wider than its
        # "Check the backlog and propose the next goal" and is not handed back (no discovery-only writer, #142)
        for mech in idle:
            [prior], [now_] = idle_findings(findings_before, mech), idle_findings(findings, mech)
            self.assertEqual((prior["owner"], now_["owner"]), ({"kind": "claw", "key": "cyc"},) * 2, mech)
            self.assertTrue(prior["action"].startswith("Check the backlog and propose the next goal"), mech)
            self.assertTrue(now_["action"].startswith("The canonical goal cycle has this Mech at the"), mech)
            self.assertNotIn("writer_claw", now_["evidence"], mech)
        self.assert_gated_findings_report_only(findings, "cyc", {m: r for m, r in why.items() if m not in idle})

        # #145: a discovery writer that also holds another writer role (mix: discovery_supervisor and cycle_supervisor for
        # a cohort of four idle Mechs) keeps them under every gate that forbids new work. The export gives their stage
        # action, stale drafts and watched paths to no other claw than without it, in particular not to the catch-all
        # stewardship claw (stew), which without the export only triages their issues.
        mixed = ("KappaMech", "LambdaMech", "MuMech", "NuMech")
        mixed_rows = [cycle_row("KappaMech", obligations=closure_hold),
                      cycle_row("LambdaMech", "record_review", phase="blocked", hold_reasons=("held_phase",)),
                      cycle_row("MuMech", tick={"phase": "unknown", "blocker": None, "observed_at": at}),
                      cycle_row("NuMech", "record_review", limit=3)]
        mixed_why = {"KappaMech": why["ThetaMech"], "LambdaMech": why["IotaMech"], "MuMech": why["GammaMech"],
                     "NuMech": why["DeltaMech"]}
        mixed_issues = cycle_issues(mixed)
        for name in mixed:
            mixed_issues[name].update(open_issues=160, open_prs=1, prs=[stale_draft])
        mixed_issues["NuMech"].update(open_prs=4, prs=[cycle_pr(1), cycle_pr(2), cycle_pr(3), stale_draft])
        mixed_payload = cycle_payload(idle=mixed)
        mixed_resources = {"laptop-a": healthy_host(watched=[{"path": f"~/work/{m}/.temp", "exists": True, "gib": 150.0 + n}
                                                             for n, m in enumerate(mixed)])}
        mix_and_stew = {
            "mix": dict(claw, tmux_session="example-disc", roles=["discovery_supervisor", "cycle_supervisor"], mechs=[],
                        cohort_mechs=list(mixed)),
            "stew": dict(claw, tmux_session="example-stew", roles=["stewardship_supervisor"], mechs=["*"])}

        def run_mixed(export, claws=mix_and_stew):
            cfg = cycle_config(claws=claws, thresholds=thresholds)
            if export:
                self._activate(cfg, cycle_export(mixed_rows), mixed_payload, mixed_issues)
            return OPS.analyze(mixed_payload, mixed_resources, mixed_issues, cfg)

        findings_before, findings = run_mixed(export=False), run_mixed(export=True)
        days = OPS.DEFAULT_THRESHOLDS["pr_stale_days"]
        stage_text = {"KappaMech": "at the `add_records` stage. Closure obligations hold the goal",
                      "LambdaMech": "at the `record_review` stage. Propose or continue that stage's goal only",
                      "MuMech": "The cycle supervisor's latest tick is unrecognized",
                      "NuMech": "at the `record_review` stage. Propose or continue that stage's goal only"}
        for mech in mixed:
            prior = {f["title"]: f for f in findings_before if f.get("mech") == mech}
            now_ = {f["title"]: f for f in findings if f.get("mech") == mech}
            for title in set(prior) & set(now_):
                self.assertEqual(now_[title]["owner"], prior[title]["owner"], (mech, title))
            idle_title = f"{mech}: no session is working"
            self.assertEqual(prior[idle_title]["owner"], {"kind": "claw", "key": "mix"}, mech)
            self.assertIn("Run bounded source discovery", prior[idle_title]["action"])
            self.assertTrue(now_[idle_title]["action"].startswith("The canonical goal cycle has this Mech at the"), mech)
            self.assertIn(stage_text[mech], now_[idle_title]["action"])
            self.assertNotIn("writer_claw", now_[idle_title]["evidence"], mech)
            stale = now_[f"{mech}: 1 draft PRs untouched for {days}+ days"]
            self.assertEqual(stale["owner"], {"kind": "claw", "key": "mix"}, mech)
            self.assertTrue(stale["action"].startswith(f"{mixed_why[mech]}: report each stale draft"), stale["action"])
            [watched] = [f for t, f in now_.items() if t.endswith("GiB in a watched path")]
            self.assertEqual(watched["owner"], {"kind": "claw", "key": "mix"}, mech)
            self.assertTrue(watched["action"].startswith(f"{mixed_why[mech]}: report the path and its size"), mech)
            backlog = now_[f"{mech}: 160 open issues, {mixed_issues[mech]['open_prs']} open PRs"]
            self.assertEqual(backlog["owner"], {"kind": "claw", "key": "stew"}, mech)
            self.assertTrue(backlog["action"].startswith(f"{mixed_why[mech]}: triage open issues only"), mech)
        # stew keeps only the issue triage it has without the export, plus the open-PR limit warning that only the
        # export raises (the Mech's stewardship side)
        self.assertEqual(sorted(f["title"] for f in findings
                                if f["owner"] == {"kind": "claw", "key": "stew"} and f.get("mech") in mixed),
                         sorted([f"{m}: 160 open issues, {mixed_issues[m]['open_prs']} open PRs" for m in mixed]
                                + ["NuMech: open non-draft PRs at or above the canonical open-PR limit 3"]))
        # With no writer claw without the export, the idle Mechs' stage action goes to user:unassigned-mech, as their
        # idle finding does without the export, not to stew
        stew_only = {"stew": mix_and_stew["stew"]}
        lone_before, lone = run_mixed(False, stew_only), run_mixed(True, stew_only)
        for mech in mixed:
            title = f"{mech}: no session is working"
            self.assertEqual(self._finding(lone_before, title)["owner"], {"kind": "user", "key": "unassigned-mech"}, mech)
            self.assertEqual(self._finding(lone, title)["owner"], {"kind": "user", "key": "unassigned-mech"}, mech)
            self.assertTrue(self._finding(lone, title)["action"].startswith("The canonical goal cycle has this Mech at the"))

    def test_lane_cap_alone_routes_a_capped_mechs_work_as_without_the_export(self):
        """#139, #145: under the goal cycle's lane cap alone (no gate that forbids new work), a capped Mech's stalled or
        paused goal, stale draft and watched path follow the routing without the export: a hand-back when a
        discovery-only claw is its only writer without the export, else that writer with the same action. Its idle stage
        action (Stage 1 first, missing Stage-1 evidence, a later stage) always stays with a claw that may do stage work:
        the writer without the export when it may own non-discovery work, else the stewardship or cycle claw that
        triages its issues without the export (#147; the capped routing's claw only when no claw writes it, #148), never a
        hand-back; the hand-backs leave the brief's Triage-only Mechs rule out, since it would forbid that stage work. A
        cycle-blocked Mech keeps no writer."""
        names = ("AlphaMech", "BetaMech", "GammaMech", "DeltaMech", "EpsilonMech", "ZetaMech")
        idle = ("AlphaMech", "BetaMech", "GammaMech", "ZetaMech")
        # ZetaMech has no row, so it is cycle-blocked
        rows = [cycle_row("AlphaMech", "open_issue_triage"), cycle_row("BetaMech", budget="no_verified_closure"),
                cycle_row("GammaMech", "record_review"), cycle_row("DeltaMech", budget="no_verified_closure"),
                cycle_row("EpsilonMech", "open_issue_triage")]
        stale_draft = cycle_pr(9, draft=True, updated_at="2026-10-01T00:00:00Z")
        issues = cycle_issues(names)
        for name in names:
            issues[name].update(open_prs=1, prs=[stale_draft])
        payload = cycle_payload(idle=idle, extra_sessions=[
            session("laptop-a", "mech", "DeltaMech", "Goal stalled", target="T9/1"),
            session("laptop-a", "mech", "EpsilonMech", "Goal paused", target="T10/1")])
        resources = {"laptop-a": healthy_host(watched=[{"path": f"~/work/{m}/.temp", "exists": True, "gib": 150.0 + n}
                                                       for n, m in enumerate(names)])}
        thresholds = dict(json.loads((EXAMPLES / "fleet-ops.json").read_text())["thresholds"],
                          discover_ignores_issue_backlog=True)
        claw = {"host": "laptop-a", "repo": "sample-claw", "brief_dir": "~/agent-work/claw/fleet-ops/x"}
        stew = {"kind": "claw", "key": "stew"}
        days = OPS.DEFAULT_THRESHOLDS["pr_stale_days"]
        capped = ("AlphaMech", "BetaMech", "GammaMech", "DeltaMech", "EpsilonMech")
        stage_text = {"AlphaMech": "Stage 1 first: do only open-issue triage",
                      "BetaMech": "Its stage-1 evidence is missing or invalid (budget no_verified_closure)",
                      "GammaMech": "Propose or continue that stage's goal only"}
        strip = lambda item: {k: v for k, v in item.items() if k != "id"}  # noqa: E731

        def run(writer_roles):
            claws = {"writer": dict(claw, tmux_session="example-disc", roles=writer_roles, mechs=[], cohort_mechs=list(names)),
                     "stew": dict(claw, tmux_session="example-stew", roles=["stewardship_supervisor", "cycle_supervisor"]
                                  if writer_roles == ["discovery_supervisor"] else ["stewardship_supervisor"], mechs=["*"])}
            out = []
            for export in (False, True):
                cfg = cycle_config(claws=claws, thresholds=thresholds)
                if export:
                    self._activate(cfg, cycle_export(rows), payload, issues)
                    self.assertEqual({m: cfg["_cycle"]["mechs"][m]["new_work"] for m in capped}, dict.fromkeys(capped, True))
                findings = OPS.analyze(payload, resources, issues, cfg)
                items = [f for f in findings if f["owner"] == stew]
                out += [findings, OPS.render_brief("run", "stew", cfg["claws"]["stew"], items, "~/x", cfg["thresholds"],
                                                   cycle_view=cfg.get("_cycle"))]
            return out

        def mine(findings, mech):
            return {f["title"]: f for f in findings if f.get("mech") == mech}

        # A discovery-only writer: stew (stewardship and cycle supervisor) gets hand-backs, as without the export
        before, brief_before, after, brief_after = run(["discovery_supervisor"])
        role = "writer, this Mech's only writer without the goal-cycle export"
        for mech in capped:
            prior, now_ = mine(before, mech), mine(after, mech)
            for title in set(prior) & set(now_) - {f"{mech}: no session is working"}:
                self.assertEqual(now_[title]["owner"], prior[title]["owner"], (mech, title))
            stale = now_[f"{mech}: 1 draft PRs untouched for {days}+ days"]
            self.assertEqual(stale["owner"], stew, mech)
            self.assertEqual(stale["action"], "Inspect each stale draft via gh without writing to the repository: close an "
                             f"obsolete one with a reason, and report a salvageable one to hand back to {role}. Never "
                             "advance, rebase or push to another session's branch.")
            [watched] = [f for t, f in now_.items() if t.endswith("GiB in a watched path")]
            self.assertEqual(watched["owner"], stew, mech)
            self.assertTrue(watched["action"].startswith(f"Report the path and its size for {role}, or the user"), mech)
            for item in (stale, watched):
                self.assertEqual({k: item["evidence"].get(k) for k in ("mode", "lane_without_cycle", "writer_claw", "triage_only")},
                                 {"mode": "steward", "lane_without_cycle": "discover", "writer_claw": "writer",
                                  "triage_only": None}, (mech, item["title"]))
        stall = self._finding(after, "DeltaMech on laptop-a: goal stalled")
        self.assertEqual(stall["owner"], stew)
        self.assertTrue(stall["action"].startswith("Diagnose the stall read-only from authoritative state (ledger, receipts, "
                                                   f"GitHub) and report the blocker for {role}, or the user. Do not repair"))
        paused = self._finding(after, "EpsilonMech on laptop-a: goal paused")
        self.assertEqual(paused["owner"], stew)
        self.assertTrue(paused["action"].endswith("send input to its session: writer remains this Mech's only writer "
                                                  "without the goal-cycle export."), paused["action"])
        # Stage-1 work keeps a claw: the idle stage action goes to stew, the cycle supervisor, and is not handed back
        # to the discovery-only writer, which may do no stage work
        for mech, text in stage_text.items():
            prior = self._finding(before, f"{mech}: no session is working")
            self.assertEqual(prior["owner"], {"kind": "claw", "key": "writer"}, mech)
            now_ = self._finding(after, f"{mech}: no session is working")
            self.assertEqual(now_["owner"], stew, mech)
            self.assertIn(text, now_["action"], mech)
            self.assertNotIn("writer_claw", now_["evidence"], mech)
        for mech in ("BetaMech", "DeltaMech"):
            warning = self._finding(after, f"{mech}: Stage-1 evidence missing or invalid (budget no_verified_closure); "
                                           "discovery blocked")
            self.assertEqual(warning["owner"], {"kind": "user", "key": "cycle-status"})
        # Without the export these Mechs are triage-only for stew; with it the cap gives stew their stage work, which the
        # Triage-only Mechs rule would forbid, so no capped Mech is listed there
        self.assertIn("- Triage-only Mechs (AlphaMech, BetaMech, DeltaMech, EpsilonMech, GammaMech, ZetaMech)", brief_before)
        self.assertNotIn("- Triage-only Mechs", brief_after)
        # A cycle-blocked Mech keeps no writer: its watched path goes to the host's maintenance owner, unchanged by #139
        [zeta] = [f for f in after if f.get("mech") == "ZetaMech" and f["title"].endswith("GiB in a watched path")]
        self.assertEqual(zeta["owner"], {"kind": "xmechbay", "key": "maintenance"})
        self.assertEqual(zeta["action"], "Ask the owning session for a retention inventory (what it still needs), then "
                                         "archive or delete with approval.")

        # A writer that may own non-discovery work (discovery and cycle supervisor) keeps every one of these findings,
        # with the action it has without the export; its idle stage action stays with it too, so stew (stewardship
        # only) never writes beside it
        before, _, after, brief_after = run(["discovery_supervisor", "cycle_supervisor"])
        for mech in capped:
            prior, now_ = mine(before, mech), mine(after, mech)
            for title in set(prior) & set(now_):
                self.assertEqual(now_[title]["owner"], prior[title]["owner"], (mech, title))
                if title != f"{mech}: no session is working":
                    self.assertEqual(strip(now_[title]), strip(prior[title]), (mech, title))
            self.assertEqual(now_[f"{mech}: 1 draft PRs untouched for {days}+ days"]["owner"],
                             {"kind": "claw", "key": "writer"}, mech)
        self.assertEqual(self._finding(after, "DeltaMech on laptop-a: goal stalled")["action"],
                         "Diagnose the stall from authoritative state (ledger, receipts, GitHub); repair with verified facts "
                         "or report the blocker.")
        for mech, text in stage_text.items():
            now_ = self._finding(after, f"{mech}: no session is working")
            self.assertEqual(now_["owner"], {"kind": "claw", "key": "writer"}, mech)
            self.assertIn(text, now_["action"], mech)
        self.assertFalse([f["title"] for f in after if f["owner"] == stew and f.get("mech") in capped])

    def test_per_host_stewardship_claws_never_split_a_gated_mechs_work(self):
        """#147: with one catch-all stewardship claw per host and a discovery-only writer, a gated idle Mech's stage
        action (the lane cap alone) and its hand-back (a gate that forbids new work) go to the stewardship claw that the
        routing without the export gives the Mech's issue triage and stale drafts, not to the one on the host of the
        Mech's sessions, which the capped steward-lane routing prefers and which has none of its work without the
        export."""
        names = ("AlphaMech", "BetaMech", "GammaMech", "DeltaMech", "EpsilonMech")
        idle = ("AlphaMech", "BetaMech", "GammaMech", "DeltaMech")
        closure_hold = cycle_obligations(local={"session_durability": ("unknown", "host_unobserved")})
        rows = [cycle_row("AlphaMech", "open_issue_triage"),  # the lane cap alone: Stage 1 first
                cycle_row("BetaMech", obligations=closure_hold),  # a closure hold at add_records
                cycle_row("GammaMech", "record_review"),  # the lane cap alone: a later stage
                cycle_row("DeltaMech", "record_review", phase="blocked", hold_reasons=("held_phase",)),  # supervisor hold
                cycle_row("EpsilonMech", "open_issue_triage")]  # the lane cap alone, a stalled goal
        stale_draft = cycle_pr(9, draft=True, updated_at="2026-10-01T00:00:00Z")
        issues = cycle_issues(names)
        for name in names:
            issues[name].update(open_issues=160, open_prs=1, prs=[stale_draft])
        claws = {
            "disc": {"host": "laptop-a", "repo": "sample-claw", "tmux_session": "example-disc",
                     "brief_dir": "~/agent-work/claw/fleet-ops/disc", "roles": ["discovery_supervisor"], "mechs": [],
                     "cohort_mechs": list(names)},
            "stew_a": {"host": "laptop-a", "repo": "sample-claw", "tmux_session": "example-stewa",
                       "brief_dir": "~/agent-work/claw/fleet-ops/stewa", "roles": ["stewardship_supervisor"], "mechs": ["*"]},
            "stew_b": {"host": "laptop-b", "repo": "sample-claw", "tmux_session": "example-stewb",
                       "brief_dir": "~/agent-work/claw/fleet-ops/stewb", "roles": ["stewardship_supervisor"], "mechs": ["*"]}}
        sessions = [session(c["host"], "claw", "sample-claw", "idle", repo="sample-claw", target=f"%{n}",
                            tmux=c["tmux_session"], window=key) for n, (key, c) in enumerate(sorted(claws.items()), 1)]
        # Every Mech's sessions run on laptop-b, the host of stew_b
        sessions += [session("laptop-b", "mech", m, "idle", target=f"T{n}/1") for n, m in enumerate(idle, 4)]
        sessions.append(session("laptop-b", "mech", "EpsilonMech", "Goal stalled", target="T9/1"))
        payload = {"mode": "live", "generated_at": "2026-11-30T11:55:00+00:00",
                   "hosts": [{"key": h, "reachable": True, "errors": [], "health": {"status": "ok", "process_status": "ok"}}
                             for h in ("laptop-a", "laptop-b")],
                   "canonical_mechs": list(names), "sessions": sessions}
        resources = {"laptop-a": healthy_host(),
                     "laptop-b": healthy_host(watched=[{"path": f"~/work/{m}/.temp", "exists": True, "gib": 150.0 + n}
                                                       for n, m in enumerate(names)])}
        thresholds = dict(json.loads((EXAMPLES / "fleet-ops.json").read_text())["thresholds"],
                          discover_ignores_issue_backlog=True)
        stew_a = {"kind": "claw", "key": "stew_a"}
        runs = []
        for export in (False, True):
            cfg = cycle_config(claws=claws, thresholds=thresholds)
            if export:
                self._activate(cfg, cycle_export(rows), payload, issues)
            findings = OPS.analyze(payload, resources, issues, cfg)
            self.assertFalse([f["title"] for f in findings if f["owner"] == {"kind": "user", "key": "config"}])
            briefs = {key: OPS.render_brief("run", key, cfg["claws"][key],
                                            [f for f in findings if f["owner"] == {"kind": "claw", "key": key}], "~/x",
                                            cfg["thresholds"], cycle_view=cfg.get("_cycle"))
                      for key in ("stew_a", "stew_b")}
            runs.append((findings, briefs))
        (before, briefs_before), (after, briefs_after) = runs
        for mech in names:
            prior = {f["title"]: f for f in before if f.get("mech") == mech}
            now_ = {f["title"]: f for f in after if f.get("mech") == mech}
            # Without the export stew_a holds the Mech's stale draft and triages its issues; stew_b has none of its work
            [draft] = [f for t, f in prior.items() if "draft PRs untouched" in t]
            self.assertEqual(draft["owner"], stew_a, mech)
            self.assertEqual(prior[f"{mech}: 160 open issues, 1 open PRs"]["owner"], stew_a, mech)
            claws_before = {f["owner"]["key"] for f in prior.values() if f["owner"]["kind"] == "claw"}
            claws_after = {f["owner"]["key"] for f in now_.values() if f["owner"]["kind"] == "claw"}
            self.assertNotIn("stew_b", claws_before, mech)
            # With the export no claw gets work of the Mech that it has none of without the export
            self.assertLessEqual(claws_after, claws_before, mech)
            for title in set(prior) & set(now_) - {f"{mech}: no session is working"}:
                self.assertEqual(now_[title]["owner"], prior[title]["owner"], (mech, title))
        # The lane cap alone: the stage action goes to stew_a, not handed back (Stage-1 work keeps a claw)
        for mech, text in (("AlphaMech", "Stage 1 first: do only open-issue triage"),
                           ("GammaMech", "Propose or continue that stage's goal only")):
            self.assertEqual(self._finding(before, f"{mech}: no session is working")["owner"],
                             {"kind": "claw", "key": "disc"}, mech)
            stage = self._finding(after, f"{mech}: no session is working")
            self.assertEqual(stage["owner"], stew_a, mech)
            self.assertIn(text, stage["action"], mech)
            self.assertNotIn("writer_claw", stage["evidence"], mech)
        # A gate that forbids new work: the hand-back to disc goes to stew_a too
        for mech in ("BetaMech", "DeltaMech"):
            handback = self._finding(after, f"{mech}: no session is working")
            self.assertEqual(handback["owner"], stew_a, mech)
            self.assertEqual((handback["evidence"]["writer_claw"], handback["evidence"]["triage_only"]), ("disc", True))
            self.assertIn("report the held obligations and the stage state for disc, this Mech's only writer without the "
                          "goal-cycle export, or the user", handback["action"])
        self.assertFalse([f["title"] for f in after if f["owner"] == {"kind": "claw", "key": "stew_b"} and f.get("mech")])
        # Only stew_a's brief lists the handed-back Mechs as triage-only
        self.assertIn("- Triage-only Mechs (BetaMech, DeltaMech)", briefs_after["stew_a"])
        for brief in (briefs_before["stew_b"], briefs_after["stew_b"]):
            self.assertNotIn("Triage-only Mechs", brief)

    def _cli(self, argv):
        """Run fleet_ops.main in-process (so a mutated module is what runs); returns (exit code, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = OPS.main(argv)
        return code, out.getvalue(), err.getvalue()

    def _discovery_block_argv(self, block):
        """(refresh argv, discovery verify-binding argv) of a discovery block's first two lines, without python3 and
        the script path (#136)."""
        lines = block.splitlines()
        self.assertTrue(lines[0].endswith(" &&"), block)
        return shlex.split(lines[0][:-len(" &&")])[2:], shlex.split(self._verify_command(lines[1]))[2:]

    def test_discovery_needs_cycle_evidence_at_most_30_minutes_old(self):
        """#136: add_records discovery needs the row's oldest observation (its observed_at, latest tick and closure
        obligation observations) at most 30 min old when read; the Mech's other work keeps the 6 h bound."""
        issues = cycle_issues(("AlphaMech", "BetaMech", "DeltaMech"))
        payload = cycle_payload(idle=("AlphaMech", "BetaMech"), absent=("DeltaMech",))

        def gates(beta=None, alpha_age=timedelta(minutes=5), delta_age=timedelta(minutes=5), **cfg_extra):
            cfg = cycle_config(**cfg_extra)
            rows = [cycle_row("AlphaMech", "open_issue_triage", age=alpha_age), beta or cycle_row("BetaMech"),
                    cycle_row("DeltaMech", age=delta_age)]
            state = self._activate(cfg, cycle_export(rows), payload, issues)
            self.assertTrue(state["valid"], state["error"])
            return cfg, OPS.analyze(payload, {}, issues, cfg)

        # 29 minutes: discovery, owned by the discovery claw and marked as discovery work for dispatch. The row's
        # event times (a closure verified 1 h ago, a stage-1 budget that ended a day ago) are not observations.
        cfg, findings = gates(cycle_row("BetaMech", age=timedelta(minutes=29)))
        beta = cfg["_cycle"]["mechs"]["BetaMech"]
        self.assertEqual((beta["discovery"], beta["routing"]), (True, "discovery allowed"))
        self.assertEqual(beta["discovery_evidence_at"], cycle_stamp(CYCLE_NOW - timedelta(minutes=29)))
        self.assertEqual(cfg["_cycle"]["discovery_max_age_minutes"], 30)
        self.assertEqual(OPS.mech_lane_label("BetaMech", cfg, issues=issues), "discover")
        idle = self._finding(findings, "BetaMech: no session is working")
        self.assertEqual(idle["owner"], {"kind": "claw", "key": "disc"})
        self.assertIn("Run bounded source discovery", idle["action"])
        self.assertIs(idle["evidence"]["cycle_discovery"], True)
        ready = self._finding(findings, "DeltaMech: no active session (ready for discovery)")
        self.assertEqual((ready["evidence"]["cycle_discovery"], ready["evidence"]["stage_key"]), (True, "add_records"))
        self.assertEqual(OPS.cycle_discovery_mechs(findings), {"disc": ["BetaMech", "DeltaMech"]})
        self.assertFalse(any("discovery bound" in f["title"] for f in findings))
        # 31 minutes: discovery paused; the Mech is not blocked and keeps its other (stewardship) work
        stamp = cycle_stamp(CYCLE_NOW - timedelta(minutes=31))
        cfg, findings = gates(cycle_row("BetaMech", age=timedelta(minutes=31)))
        beta = cfg["_cycle"]["mechs"]["BetaMech"]
        self.assertEqual((beta["discovery"], beta["discovery_eligible"], beta["blocked"], beta["new_work"]),
                         (False, True, False, True))
        self.assertEqual(beta["routing"], "add_records paused; cycle evidence older than the 30-min discovery bound")
        # The pause never moves the lane (test_a_discovery_pause_never_moves_the_mechs_other_work); the idle finding
        # leaves the discovery-only claw because it is no discovery work
        self.assertEqual(OPS.mech_lane_label("BetaMech", cfg, issues=issues), "discover")
        idle = self._finding(findings, "BetaMech: no session is working")
        self.assertEqual(idle["owner"], {"kind": "claw", "key": "stew"})
        self.assertNotIn("Run bounded source discovery", idle["action"])
        self.assertIn(f"Its goal-cycle evidence (oldest observation {stamp}) was older than the add_records discovery "
                      "bound when read", idle["action"])
        self.assertNotIn("cycle_discovery", idle["evidence"])
        warning = self._finding(findings, f"BetaMech: goal-cycle evidence older than the 30-min discovery bound (oldest "
                                          f"observation {stamp}); discovery paused")
        self.assertEqual(warning["owner"], {"kind": "user", "key": "cycle-status"})
        self.assertEqual(OPS.cycle_discovery_mechs(findings), {"disc": ["DeltaMech"]})
        # An absent Mech whose discovery is paused is not ready for discovery: it is listed as dormant
        cfg, findings = gates(delta_age=timedelta(minutes=31))
        self.assertNotIn("DeltaMech: no active session (ready for discovery)", [f["title"] for f in findings])
        self.assertEqual(self._finding(findings, "1 fleet Mechs have no session on any observed host")["evidence"],
                         {"mechs": ["DeltaMech"]})
        self.assertEqual(OPS.cycle_discovery_mechs(findings), {"disc": ["BetaMech"]})
        # Without roles, a catch-all claw's next goal for an add_records Mech is discovery work too
        solo = {"solo": {"host": "laptop-a", "repo": "sample-claw", "mechs": ["*"], "brief_dir": "~/agent-work/x"}}
        for age, tagged in ((29, True), (31, False)):
            cfg, findings = gates(cycle_row("BetaMech", age=timedelta(minutes=age)), claws=solo)
            idle = self._finding(findings, "BetaMech: no session is working")
            self.assertEqual(idle["owner"], {"kind": "claw", "key": "solo"})
            self.assertEqual(idle["evidence"].get("cycle_discovery", False), tagged)
            self.assertEqual(idle["action"].startswith("Check the backlog and propose the next goal"), tagged)
        # The oldest observation decides: a latest tick or a closure obligation's observation 31 minutes old pauses
        # discovery of a row observed 5 minutes ago; a tick 29 minutes old does not
        tick = {"phase": "waiting", "blocker": None, "observed_at": stamp}
        cfg, _ = gates(cycle_row("BetaMech", tick=tick))
        beta = cfg["_cycle"]["mechs"]["BetaMech"]
        self.assertEqual((beta["discovery"], beta["discovery_evidence_at"]), (False, stamp))
        cfg, _ = gates(cycle_row("BetaMech", tick=dict(tick, observed_at=cycle_stamp(CYCLE_NOW - timedelta(minutes=29)))))
        self.assertTrue(cfg["_cycle"]["mechs"]["BetaMech"]["discovery"])
        row = cycle_row("BetaMech")
        durability = row["closure_obligations"]["local"][-1]
        self.assertEqual((durability["step"], durability["status"]), ("session_durability", "verified"))
        durability["observed_at"] = stamp
        cfg, _ = gates(row)
        self.assertEqual(cfg["_cycle"]["mechs"]["BetaMech"]["discovery_evidence_at"], stamp)
        self.assertFalse(cfg["_cycle"]["mechs"]["BetaMech"]["discovery"])
        # The bound is thresholds.cycle_status_discovery_max_age_minutes
        bound = {"cycle_status_discovery_max_age_minutes": 10}
        cfg, _ = gates(cycle_row("BetaMech", age=timedelta(minutes=11)), thresholds=bound)
        self.assertEqual(cfg["_cycle"]["mechs"]["BetaMech"]["routing"],
                         "add_records paused; cycle evidence older than the 10-min discovery bound")
        cfg, _ = gates(cycle_row("BetaMech", age=timedelta(minutes=9)), thresholds=bound)
        self.assertTrue(cfg["_cycle"]["mechs"]["BetaMech"]["discovery"])
        # Work other than discovery keeps the 6 h bound: a stage-1 row 5 h 59 min old routes, 6 h 1 min is row_stale
        cfg, findings = gates(alpha_age=timedelta(hours=5, minutes=59))
        alpha = cfg["_cycle"]["mechs"]["AlphaMech"]
        self.assertEqual((alpha["blocked"], alpha["new_work"], alpha["routing"]), (False, True, "open_issue_triage work only"))
        self.assertEqual(self._finding(findings, "AlphaMech: no session is working")["owner"], {"kind": "claw", "key": "stew"})
        cfg, findings = gates(alpha_age=timedelta(hours=6, minutes=1))
        self.assertEqual(cfg["_cycle"]["mechs"]["AlphaMech"]["routing"], "blocked: row_stale")
        self.assertNotIn("AlphaMech: no session is working", [f["title"] for f in findings])

    def test_a_discovery_pause_never_moves_the_mechs_other_work(self):
        """#136: evidence beyond the discovery bound, or no refresh command, pauses add_records discovery only. The Mech
        stays in the discover lane, so its stale draft, stalled goal, watched path and issue backlog go to the same
        claw with the same actions as with fresh evidence (here: hand-back and triage-only beside a discovery claw)."""
        names = ("BetaMech", "EtaMech")
        issues = cycle_issues(names)
        stale_draft = cycle_pr(9, draft=True, updated_at="2026-10-01T00:00:00Z")
        for name in names:
            issues[name].update(open_issues=160, open_prs=1, prs=[stale_draft])
        payload = cycle_payload(extra_sessions=[session("laptop-a", "mech", "BetaMech", "Goal stalled", target="T3/1"),
                                                session("laptop-a", "mech", "EtaMech", "Goal paused", target="T4/1")])
        resources = {"laptop-a": healthy_host(watched=[{"path": f"~/work/{m}/.temp", "exists": True, "gib": 150.0 + n}
                                                       for n, m in enumerate(names)])}
        thresholds = dict(json.loads((EXAMPLES / "fleet-ops.json").read_text())["thresholds"],
                          discover_ignores_issue_backlog=True)

        def claw_findings(age, refresh=CYCLE_REFRESH_EXAMPLE):
            cfg = cycle_config(thresholds=thresholds, cycle_status_refresh_command=refresh)
            self._activate(cfg, cycle_export([cycle_row(m, age=timedelta(minutes=age)) for m in names]), payload, issues)
            findings = OPS.analyze(payload, resources, issues, cfg)
            self.assertEqual([OPS.mech_lane_label(m, cfg, issues=issues) for m in names], ["discover", "discover"])
            return cfg, sorted(({k: v for k, v in f.items() if k != "id"} for f in findings if f["owner"]["kind"] == "claw"),
                               key=lambda f: (f["title"], f["owner"]["key"]))

        cfg, fresh = claw_findings(29)
        self.assertTrue(all(cfg["_cycle"]["mechs"][m]["discovery"] for m in names))
        actions = " ".join(f["action"] for f in fresh)
        self.assertEqual(len(fresh), 8)
        self.assertEqual({f["owner"]["key"] for f in fresh}, {"stew"})
        self.assertEqual(actions.count("this discover-lane Mech's only writer"), 6)
        self.assertEqual(actions.count("Triage open issues only"), 2)
        for age, refresh in ((31, CYCLE_REFRESH_EXAMPLE), (29, None)):
            cfg, paused = claw_findings(age, refresh)
            self.assertFalse(any(cfg["_cycle"]["mechs"][m]["discovery"] for m in names))
            self.assertEqual(paused, fresh, (age, refresh))

    def test_plain_binding_keeps_the_six_hour_bound_and_discovery_mode_needs_30_minutes(self):
        """#136: verify-binding without --discovery ignores the discovery bound (the Mechs' other work keeps 6 h);
        --discovery CLAW also needs CLAW's discovery Mechs' evidence within 30 min at that moment."""
        now = datetime.now(timezone.utc).replace(microsecond=0)
        rows = [cycle_row("AlphaMech", "open_issue_triage", now=now, age=timedelta(hours=5, minutes=30)),
                cycle_row("BetaMech", now=now)]
        with tempfile.TemporaryDirectory() as tmp:
            tmp = self._write_case(tmp, doc=cycle_export(rows, now=now))
            run = tmp / "run"
            self.assertEqual(self._observe(tmp, run), 0)
            code, err = self._plan(tmp, run)
            self.assertEqual(code, 0, err)
            cfg = OPS.load_config(tmp / "fleet-ops.json")
            setting = {"path": tmp / "export.json", "error": None}

            def check(minutes, claw=None):
                try:
                    return OPS.verify_binding(run, cfg, setting, now=now + timedelta(minutes=minutes), discovery_claw=claw)
                except OPS.PlanRefused as refused:
                    return f"refused: {refused}"

            self.assertTrue(check(24, "disc").startswith("binding ok (discovery, claw disc): state_revision"))
            self.assertIn("goal-cycle evidence at most 30 min old for BetaMech", check(24, "disc"))
            self.assertTrue(check(26, "disc").startswith(
                "refused: add_records discovery needs goal-cycle evidence at most 30 min old, but it no longer holds for: "
                f"BetaMech (oldest observation {cycle_stamp(now - timedelta(minutes=5))}, older than 30 min)"))
            self.assertTrue(check(26).startswith("binding ok: state_revision"))
            self.assertTrue(check(29).startswith("binding ok: state_revision"))
            self.assertEqual(check(31), "refused: per-Mech goal-cycle gates changed since observe (row freshness against "
                                        "the clock): AlphaMech. Re-run observe, then plan.")
            self.assertTrue(check(0, "disc").startswith("binding ok (discovery"))
            self.assertEqual(check(0, "stew"), "refused: claw 'stew' has no add_records discovery work in this run's "
                                               "findings; this is not its discovery check")

    def test_discovery_dispatch_refreshes_the_export_then_checks_it_then_dispatches(self):
        """#136: a block that carries discovery is refresh-cycle-status && verify-binding --discovery && { ... }: the
        refresh must rewrite the export, the refreshed export must keep the bound state_revision and the discovery
        Mechs' evidence within 30 min; otherwise nothing is dispatched. Blocks without discovery are unaffected."""
        now = datetime.now(timezone.utc).replace(microsecond=0)

        def export(age, stage="add_records", producer_bound=timedelta(seconds=1800)):
            """The export as the producer writes it with --max-age-seconds producer_bound (#143): a row observed
            longer ago than that is marked status.stale, which is inside the hashed row and changes state_revision."""
            return cycle_export([cycle_row("AlphaMech", "open_issue_triage", now=now),
                                 cycle_row("BetaMech", stage, now=now, age=age, stale=age > producer_bound)], now=now)

        # At the documented producer bound (1800 s) a 31 min old row is stale, so the state changed; only a producer
        # run with a larger bound (3600 s here) writes the same state with 31 min old evidence
        fresh, aged, changed = export(timedelta(minutes=1)), export(timedelta(minutes=31)), export(
            timedelta(minutes=1), stage="causal_graphs")
        aged_same = export(timedelta(minutes=31), producer_bound=timedelta(seconds=3600))
        self.assertTrue(aged["repositories"][1]["status"]["stale"])
        self.assertEqual(fresh["state_revision"], aged_same["state_revision"])
        self.assertNotEqual(fresh["state_revision"], aged["state_revision"])
        self.assertNotEqual(fresh["state_revision"], changed["state_revision"])
        with tempfile.TemporaryDirectory() as tmp:
            tmp = self._write_case(tmp, doc=fresh,
                                   cfg_extra={"cycle_status_refresh_command": cycle_refresh_argv("refreshed.json")})
            source, exit_file, run = tmp / "refreshed.json", tmp / "refreshed.json.exit", tmp / "run"
            self.assertEqual(self._observe(tmp, run), 0)
            code, err = self._plan(tmp, run)
            self.assertEqual(code, 0, err)
            dispatch = (run / "plan/DISPATCH.md").read_text()
            self.assertIn("Refresh command (no shell, run in the config's directory): \x60", dispatch)
            # #143: the header states the producer's bound, and discovery blocks come after every plain block
            self.assertIn("The producer's \x60--max-age-seconds\x60, in this refresh command and in whatever wrote the "
                          "export observe read, must be at least the discovery bound (1800 s for 30 min); otherwise the "
                          "effective bound is the producer's (900 s by default)", dispatch)
            self.assertIn("Discovery blocks come after every plain block, and must be run after them", dispatch)
            self.assertLess(dispatch.index("## stew ("), dispatch.index("## disc ("))
            self.assertEqual(json.loads((run / "plan/summary.json").read_text())["claws"]["disc"]["discovery_mechs"],
                             ["BetaMech"])
            blocks = self._blocks(dispatch)
            self.assertEqual(["refresh-cycle-status" in b for b in blocks], [False, True])
            disc = [b for b in blocks if "refresh-cycle-status" in b]
            stew = [b for b in blocks if "refresh-cycle-status" not in b]
            self.assertEqual((len(disc), len(stew)), (1, 1))
            self.assertIn("/disc/", disc[0])
            refresh_argv, verify_argv = self._discovery_block_argv(disc[0])
            self.assertEqual(verify_argv[-2:], ["--discovery", "disc"])

            def setup(refreshed, exit_code=None):
                """The aged export with the same state (a 3600 s producer bound) on disk, and what the refresh stub will
                write (None: nothing)."""
                (tmp / "export.json").write_text(json.dumps(aged_same))
                if refreshed is None:
                    if source.exists():
                        source.unlink()
                else:
                    source.write_text(json.dumps(refreshed))
                if exit_code is None:
                    if exit_file.exists():
                        exit_file.unlink()
                else:
                    exit_file.write_text(str(exit_code))

            def steps(refreshed, exit_code=None):
                """The block's refresh and discovery check, in-process: (refresh exit, its stderr, check exit, its
                output), the check only after a successful refresh."""
                setup(refreshed, exit_code)
                code, _, err = self._cli(refresh_argv)
                if code:
                    return code, err, None, None
                check, out, check_err = self._cli(verify_argv)
                return code, err, check, out + check_err

            def pasted(refreshed, exit_code=None):
                setup(refreshed, exit_code)
                return self._run_block(tmp, disc[0])

            # The discovery check alone refuses the aged export, so a passing block shows the refresh ran first
            setup(fresh)
            self.assertEqual(self._cli(verify_argv)[0], 2)
            self.assertEqual(steps(fresh)[0::2], (0, 0))
            code, ran = pasted(fresh)
            self.assertEqual(code, 0)
            self.assertTrue(ran)
            self.assertEqual(json.loads((tmp / "export.json").read_text()), fresh)
            # The producer's exit 3 (an export written with warnings) is a successful refresh
            self.assertEqual(steps(fresh, exit_code=3)[0::2], (0, 0))
            # The refreshed export's evidence is 31 minutes old, from a producer whose bound (3600 s) left the row and
            # so the state unchanged: the discovery check refuses on the 30 min bound, nothing is dispatched ...
            refresh, _, check, out = steps(aged_same)
            self.assertEqual((refresh, check), (0, 2))
            self.assertIn("no longer holds for: BetaMech", out)
            self.assertEqual(pasted(aged_same), (2, []))
            # ... while a block without discovery dispatches on that same export
            code, ran = self._run_block(tmp, stew[0])
            self.assertEqual(code, 0)
            self.assertTrue(ran)
            # At the documented 1800 s producer bound the refresh marks the 31 min old row stale (#143): the state
            # changed, so the discovery block refuses, and so does every block run after it on the replaced export
            refresh, _, check, out = steps(aged)
            self.assertEqual((refresh, check), (0, 2))
            self.assertIn("goal-cycle state_revision changed", out)
            self.assertEqual(pasted(aged), (2, []))
            self.assertEqual(json.loads((tmp / "export.json").read_text()), aged)
            self.assertEqual(self._run_block(tmp, stew[0]), (2, []))
            # The state changed: refused, re-run observe and plan
            refresh, _, check, out = steps(changed)
            self.assertEqual((refresh, check), (0, 2))
            self.assertIn("goal-cycle state_revision changed", out)
            self.assertIn("Re-run observe, then plan.", out)
            self.assertEqual(pasted(changed), (2, []))
            # A refresh that rewrites nothing, or exits 1, fails the block before its check
            refresh, err, check, _ = steps(None)
            self.assertEqual((refresh, check), (2, None))
            self.assertIn("did not rewrite the export at the path fleet-ops reads (export.json)", err)
            self.assertEqual(pasted(None), (2, []))
            refresh, err, check, _ = steps(fresh, exit_code=1)
            self.assertEqual((refresh, check), (2, None))
            self.assertIn("the refresh command exited 1", err)
            self.assertEqual(pasted(fresh, exit_code=1), (2, []))
            # The refresh runs only the command observe bound: with a changed config it runs nothing
            original = (tmp / "fleet-ops.json").read_text()
            data = json.loads(original)
            data["thresholds"]["pr_backlog_warn"] = 30
            (tmp / "fleet-ops.json").write_text(json.dumps(data))
            refresh, err, check, _ = steps(fresh)
            self.assertEqual((refresh, check), (2, None))
            self.assertIn("config_fingerprint", err)
            self.assertEqual(json.loads((tmp / "export.json").read_text()), aged_same)
            (tmp / "fleet-ops.json").write_text(original)
            self.assertEqual(steps(fresh)[0::2], (0, 0))
            # ... and nothing for a plan marked stale
            (run / "plan" / OPS.PLAN_STALE_FILE).write_text("stale\n")
            refresh, err, check, _ = steps(fresh)
            self.assertEqual((refresh, check), (2, None))
            self.assertIn("marks this run's plan stale", err)
            self.assertEqual(json.loads((tmp / "export.json").read_text()), aged_same)

    def test_without_a_refresh_command_no_discovery_is_routed_or_dispatched(self):
        """#136: no usable cycle_status_refresh_command fails closed for discovery only: a finding asks for it, no
        Mech gets discovery work and no block refreshes, while every other block is planned and dispatched."""
        now = datetime.now(timezone.utc).replace(microsecond=0)
        doc = cycle_export([cycle_row("AlphaMech", "open_issue_triage", now=now), cycle_row("BetaMech", now=now)], now=now)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = self._write_case(tmp, doc=doc, cfg_extra={"cycle_status_refresh_command": None})
            run = tmp / "run"
            self.assertEqual(self._observe(tmp, run), 0)
            code, err = self._plan(tmp, run)
            self.assertEqual(code, 0, err)
            findings = json.loads((run / "findings.json").read_text())
            missing = self._finding(findings, "cycle_status_refresh_command is not configured: no Mech gets add_records "
                                              "discovery work")
            self.assertEqual(missing["owner"], {"kind": "user", "key": "config"})
            self.assertEqual(OPS.cycle_discovery_mechs(findings), {})
            beta = self._finding(findings, "BetaMech: no session is working")
            self.assertEqual(beta["owner"], {"kind": "claw", "key": "stew"})
            self.assertIn("No valid cycle_status_refresh_command is configured", beta["action"])
            view = json.loads((run / OPS.CYCLE_STATUS_RUN_FILE).read_text())
            self.assertEqual(view["mechs"]["BetaMech"]["routing"], "add_records paused; no valid cycle_status_refresh_command")
            self.assertIn("cycle_status_refresh_command: **not configured**, so no discovery", (run / "REPORT.md").read_text())
            dispatch = (run / "plan/DISPATCH.md").read_text()
            self.assertNotIn("refresh-cycle-status", dispatch)
            self.assertNotIn("--discovery", dispatch)
            blocks = self._blocks(dispatch)
            self.assertEqual(len(blocks), 1)
            code, ran = self._run_block(tmp, blocks[0])
            self.assertEqual(code, 0)
            self.assertTrue(ran)
            code, _, err = self._cli(["--config", str(tmp / "fleet-ops.json"), "refresh-cycle-status", str(run),
                                      "--cycle-status-json", str(tmp / "export.json")])
            self.assertEqual(code, 2)
            self.assertIn("no valid cycle_status_refresh_command is configured", err)
        # A malformed value is no refresh command either
        payload, issues = cycle_payload(idle=("BetaMech",)), cycle_issues(("BetaMech",))
        for value in ("refresh the export", [], ["", "x"], [" "], ["refresh", "a\nb"], ["refresh", 1]):
            cfg = cycle_config(cycle_status_refresh_command=value)
            self._activate(cfg, cycle_export([cycle_row("BetaMech")]), payload, issues)
            self.assertIsNone(OPS.cycle_refresh_command(cfg), value)
            self.assertEqual(cfg["_cycle"]["mechs"]["BetaMech"]["routing"],
                             "add_records paused; no valid cycle_status_refresh_command")
            self.assertIn("cycle_status_refresh_command must be a non-empty list of non-empty strings without control "
                          "characters", [f["title"] for f in OPS.cycle_config_findings(cfg, ["BetaMech"])])

    def test_plan_withholds_a_discovery_block_whose_evidence_aged_past_the_bound(self):
        """#136: plan checks the discovery bound too. A discovery claw's block is withheld when its Mechs' evidence is
        older than 30 min at plan (same state, so the binding holds); the other blocks are planned as usual."""
        now = datetime.now(timezone.utc).replace(microsecond=0)

        def export(age):
            return cycle_export([cycle_row("AlphaMech", "open_issue_triage", now=now),
                                 cycle_row("BetaMech", now=now, age=age)], now=now)

        with tempfile.TemporaryDirectory() as tmp:
            tmp = self._write_case(tmp, doc=export(timedelta(minutes=25)))
            run = tmp / "run"
            self.assertEqual(self._observe(tmp, run), 0)
            self.assertEqual(json.loads((run / OPS.CYCLE_STATUS_RUN_FILE).read_text())["mechs"]["BetaMech"]["routing"],
                             "discovery allowed")
            # Planned once while the evidence is within the bound: an ordinary, sendable brief and goal for disc
            self.assertEqual(self._plan(tmp, run)[0], 0)
            brief_file, goal_file = run / "plan/briefs/disc.md", run / "plan/goals/disc.txt"
            self.assertFalse(brief_file.read_text().startswith("WITHHELD"))
            self.assertFalse(goal_file.read_text().startswith("WITHHELD"))
            (tmp / "export.json").write_text(json.dumps(export(timedelta(minutes=35))))
            code, err = self._plan(tmp, run)
            self.assertEqual(code, 0, err)
            # #144: the re-plan withholds disc and overwrites its brief and goal with marked ones; the goal carries no
            # instructions, and the other claws' files are unmarked
            mark = f"WITHHELD, do not send: XMechBay fleet-ops {run.name} withheld this claw's block (at plan, add_records discovery no longer holds for: BetaMech"
            self.assertTrue(brief_file.read_text().startswith(mark), brief_file.read_text()[:200])
            self.assertIn("# XMechBay fleet-ops brief", brief_file.read_text())
            self.assertTrue(goal_file.read_text().startswith(mark))
            self.assertNotIn("carry it out", goal_file.read_text())
            self.assertFalse((run / "plan/briefs/stew.md").read_text().startswith("WITHHELD"))
            self.assertFalse((run / "plan/goals/stew.txt").read_text().startswith("WITHHELD"))
            decisions = (run / "plan/DECISIONS.md").read_text()
            self.assertNotIn("No user decisions required", decisions)
            self.assertIn("No other user decisions in this run, but the withheld claw blocks below need you: refresh the "
                          "goal-cycle export, then re-run observe and plan.", decisions)
            dispatch = (run / "plan/DISPATCH.md").read_text()
            self.assertIn("## disc (1 findings, host laptop-a)\n\n**Withheld: this claw's brief carries add_records "
                          "discovery work (BetaMech), and at plan, add_records discovery no longer holds for: BetaMech "
                          f"(oldest observation {cycle_stamp(now - timedelta(minutes=35))}, older than 30 min). No command is given for it: "
                          "refresh the export, then re-run observe and plan.**", dispatch)
            blocks = self._blocks(dispatch)
            self.assertEqual(len(blocks), 1)
            self.assertIn("/stew/", blocks[0])
            self.assertNotIn("refresh-cycle-status", blocks[0])
            summary = json.loads((run / "plan/summary.json").read_text())
            self.assertTrue(summary["claws"]["disc"]["reason"].startswith("withheld: at plan"))
            self.assertIn("- Waiting on target resolution or blocker clearance before dispatch: `disc` (withheld: at plan, "
                          "add_records discovery no longer holds for: BetaMech", (run / "plan/DECISIONS.md").read_text())
            code, ran = self._run_block(tmp, blocks[0])
            self.assertEqual(code, 0)
            self.assertTrue(ran)
            # Fresh evidence again (a refresh, same state): the same run plans its discovery block
            (tmp / "export.json").write_text(json.dumps(export(timedelta(minutes=1))))
            self.assertEqual(self._plan(tmp, run)[0], 0)
            self.assertEqual(len([b for b in self._blocks((run / "plan/DISPATCH.md").read_text())
                                  if "refresh-cycle-status" in b]), 1)
            self.assertFalse(brief_file.read_text().startswith("WITHHELD"))
            self.assertFalse(goal_file.read_text().startswith("WITHHELD"))
            self.assertIn("No user decisions required in this run.", (run / "plan/DECISIONS.md").read_text())

    def test_discovery_bound_and_refresh_command_config_findings(self):
        """#136: the discovery bound must be a positive number no larger than the non-discovery bound (else the
        smaller of 30 min and that bound applies), and the refresh command an argv list; warned only with an export."""
        payload, issues = cycle_payload(idle=("BetaMech",)), cycle_issues(("BetaMech",))

        def check(**extra):
            cfg = cycle_config(**extra)
            self._activate(cfg, cycle_export([cycle_row("BetaMech")]), payload, issues)
            titles = [f["title"] for f in OPS.cycle_config_findings(cfg, ["BetaMech"])
                      if f["title"].startswith(("thresholds.cycle_status_discovery", "cycle_status_refresh"))]
            return OPS.cycle_status_discovery_max_age_minutes(cfg), titles

        self.assertEqual(check(), (30, []))
        self.assertEqual(check(thresholds={"cycle_status_discovery_max_age_minutes": 360}), (360, []))
        positive = "thresholds.cycle_status_discovery_max_age_minutes must be a positive number"
        for bad in (0, -5, "30", True, None):
            self.assertEqual(check(thresholds={"cycle_status_discovery_max_age_minutes": bad}), (30, [positive]), bad)
        self.assertEqual(check(thresholds={"cycle_status_discovery_max_age_minutes": 361}),
                         (30, ["thresholds.cycle_status_discovery_max_age_minutes (361) exceeds the non-discovery bound "
                               "thresholds.cycle_status_max_age_hours (360 min)"]))
        self.assertEqual(check(thresholds={"cycle_status_max_age_hours": 0.25}),
                         (15, ["thresholds.cycle_status_discovery_max_age_minutes (30) exceeds the non-discovery bound "
                               "thresholds.cycle_status_max_age_hours (15 min)"]))
        self.assertEqual(check(cycle_status_refresh_command=None),
                         (30, ["cycle_status_refresh_command is not configured: no Mech gets add_records discovery work"]))
        self.assertEqual(check(cycle_status_refresh_command=["example-refresh", ""]),
                         (30, ["cycle_status_refresh_command must be a non-empty list of non-empty strings without "
                               "control characters"]))
        # Without an export none of this is checked (the no-export identity test runs the CLI with invalid values)
        cfg = cycle_config(cycle_status_refresh_command=[], thresholds={"cycle_status_discovery_max_age_minutes": -1})
        self.assertEqual(OPS.cycle_config_findings(cfg, ["BetaMech"]), [])

    def assert_gated_findings_report_only(self, findings, key, why, idle=()):
        """Every finding the claw gets for a Mech under a gate that forbids new work is report, triage and close only,
        and names the gate: no resolve, fix, advance, repair, resume, finish, continue or request to the Mech's session.
        An `idle` Mech has no goal finding; its idle finding must be the hand-back (#142)."""
        permissive = ("Triage and resolve", "Fix or close", "Advance, split", "repair with verified facts",
                      "Propose resume or close", "Ask the owning session", "finish and verify", "Propose or continue")
        days = OPS.DEFAULT_THRESHOLDS["pr_stale_days"]
        for mech, reason in why.items():
            mine = {f["title"]: f["action"] for f in findings
                    if f["owner"] == {"kind": "claw", "key": key} and f.get("mech") == mech}
            for title, action in mine.items():
                self.assertFalse(any(text in action for text in permissive), (mech, title, action))
            watched = next(t for t in mine if t.endswith("GiB in a watched path"))
            expected = {f"{mech}: 1 draft PRs untouched for {days}+ days": f"{reason}: report each stale draft",
                        watched: f"{reason}: report the path and its size"}
            if mech in idle:
                expected[f"{mech}: no session is working"] = f"{reason}, at the `"
            else:
                goal = next(t for t in mine if t.startswith(f"{mech} on laptop-a: goal "))
                expected[goal] = (f"{reason}: diagnose the stall read-only" if goal.endswith("stalled")
                                  else f"{reason}: report whether to resume or close the paused goal")
            for title, start in expected.items():
                self.assertTrue(mine[title].startswith(start), (mech, title, mine[title]))

    def test_reused_out_never_binds_findings_computed_without_the_view(self):
        """#133: observe binds findings.json to the run's goal-cycle view (cycle_binding.json), a reused --out keeps no
        earlier binding, and plan and verify-binding refuse findings that were not computed from the bound view."""
        now = datetime.now(timezone.utc).replace(microsecond=0)
        doc = cycle_export([cycle_row("AlphaMech", "open_issue_triage", now=now), cycle_row("BetaMech", now=now)], now=now)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = self._write_case(tmp, doc=doc)
            run = tmp / "run"
            view_path, binding_path = run / OPS.CYCLE_STATUS_RUN_FILE, run / OPS.CYCLE_BINDING_RUN_FILE
            self.assertEqual(self._observe(tmp, run), 0)
            self.assertEqual(json.loads(binding_path.read_text()), {
                "schema_version": 1, "state_revision": doc["state_revision"],
                "config_fingerprint": json.loads(view_path.read_text())["config_fingerprint"], "valid": True,
                "cycle_status_sha256": hashlib.sha256(view_path.read_bytes()).hexdigest(),
                "findings_sha256": hashlib.sha256((run / "findings.json").read_bytes()).hexdigest()})
            bound_view, bound_binding = view_path.read_bytes(), binding_path.read_bytes()
            self.assertEqual(self._plan(tmp, run)[0], 0)
            line = self._guard_line((run / "plan/DISPATCH.md").read_text())
            self.assertEqual(self._verify(line)[0], 0)
            # Observe again into the same --out without the export: the earlier view and binding are gone
            self.assertEqual(self._observe(tmp, run, flag=False), 0)
            self.assertFalse(os.path.lexists(view_path))
            self.assertFalse(os.path.lexists(binding_path))
            self.assertNotIn("## Goal cycle status", (run / "REPORT.md").read_text())
            # The earlier plan's check fails, with the export and without one
            code, err = self._verify(line)
            self.assertEqual(code, 2)
            self.assertIn("observed without one", err)
            code, _, err = self._verify_full(argv=["--config", str(tmp / "fleet-ops.json"), "verify-binding", str(run)])
            self.assertEqual(code, 2)
            self.assertIn("plan/ was written for a goal-cycle binding this run no longer has", err)
            code, err = self._plan(tmp, run)
            self.assertEqual(code, 2)
            self.assertIn("observed without one", err)
            # A view left behind (as observe did before #133) cannot certify these ungated findings, nor can its binding
            view_path.write_bytes(bound_view)
            code, err = self._plan(tmp, run)
            self.assertEqual(code, 2)
            self.assertIn("cycle_status.json has no cycle_binding.json", err)
            binding_path.write_bytes(bound_binding)
            code, err = self._plan(tmp, run)
            self.assertEqual(code, 2)
            self.assertIn("findings.json was not computed from the run's goal-cycle view (findings_sha256 differ", err)
            self.assertEqual(self._verify(line)[0], 2)
            view_path.unlink()
            code, err = self._plan(tmp, run)
            self.assertEqual(code, 2)
            self.assertIn("has cycle_binding.json but no cycle_status.json", err)
            binding_path.unlink()
            # Unbound and planned without an export, these findings plan as before
            self.assertEqual(self._plan(tmp, run, flag=False)[0], 0)
            # Bound again by a new observe with the export, then rebound by a later observe with other input: the plan
            # written in between is refused, since its findings are no longer the run's
            self.assertEqual(self._observe(tmp, run), 0)
            self.assertEqual(self._plan(tmp, run)[0], 0)
            line = self._guard_line((run / "plan/DISPATCH.md").read_text())
            self.assertEqual(self._verify(line)[0], 0)
            issues = json.loads((tmp / "issues.json").read_text())
            issues["AlphaMech"]["open_issues"] = 150
            (tmp / "issues.json").write_text(json.dumps(issues))
            self.assertEqual(self._observe(tmp, run), 0)
            code, err = self._verify(line)
            self.assertEqual(code, 2)
            self.assertIn("plan/ was written from other findings than the run's findings.json", err)
            self.assertEqual(self._plan(tmp, run)[0], 0)
            line = self._guard_line((run / "plan/DISPATCH.md").read_text())
            self.assertEqual(self._verify(line)[0], 0)
            # An edited findings.json is refused
            (run / "findings.json").write_text("[]\n")
            code, err = self._verify(line)
            self.assertEqual(code, 2)
            self.assertIn("(findings_sha256 differ from cycle_binding.json)", err)

    def test_deeply_nested_json_is_an_unusable_export_not_a_crash(self):
        """#137: JSON nested deeper than the closed schema allows fails the document as schema_violation before any
        recursive step, so observe keeps its observation, and plan and verify-binding refuse without a traceback."""
        payload, issues = cycle_payload(idle=("AlphaMech", "BetaMech")), cycle_issues(("AlphaMech", "BetaMech"))
        rows = [cycle_row("AlphaMech"), cycle_row("BetaMech")]
        deep = "0" * 40
        for _ in range(40):
            deep = [deep]
        rows[1]["revision"]["parent_revision"] = deep  # 40 levels: harmless to json and recursion, never in the schema
        state = self._activate(cycle_config(), cycle_export(rows), payload, issues)
        self.assertEqual(state["error"], {"code": "schema_violation",
                                          "detail": f"JSON nested deeper than {OPS.CYCLE_STATUS_MAX_DEPTH} levels"})
        now = datetime.now(timezone.utc).replace(microsecond=0)
        fresh = [cycle_row("AlphaMech", "open_issue_triage", now=now), cycle_row("BetaMech", now=now)]
        with tempfile.TemporaryDirectory() as tmp:
            tmp = self._write_case(tmp, doc=cycle_export(fresh, now=now))
            run = tmp / "run"
            self.assertEqual(self._observe(tmp, run), 0)
            self.assertEqual(self._plan(tmp, run)[0], 0)
            line = self._guard_line((run / "plan/DISPATCH.md").read_text())
            # 700 levels: json.loads accepts it, but a recursive walk of it overflows the interpreter's stack
            fresh[1]["revision"]["parent_revision"] = "@deep@"
            raw = json.dumps(cycle_export(fresh, now=now)).replace('"@deep@"', "[" * 700 + "]" * 700)
            (tmp / "export.json").write_text(raw)
            code, err = self._plan(tmp, run)
            self.assertEqual(code, 2)
            self.assertIn("the current goal-cycle export is unusable (", err)
            self.assertTrue((run / "plan" / OPS.PLAN_STALE_FILE).exists())
            code, err = self._verify(line)
            self.assertEqual(code, 2)
            self.assertIn("binding check failed, do not dispatch", err)
            # observe keeps the whole observation and fails closed on the export
            run2 = tmp / "run-deep"
            self.assertEqual(self._observe(tmp, run2), 0)
            view = json.loads((run2 / OPS.CYCLE_STATUS_RUN_FILE).read_text())
            self.assertFalse(view["valid"])
            self.assertIn(view["error"]["code"], ("schema_violation", "not_json"))  # not_json if json.loads gives up first
            findings = json.loads((run2 / "findings.json").read_text())
            self.assertTrue(any(f["severity"] == "critical" and f["title"].startswith("goal-cycle status unusable (")
                                for f in findings))
            self.assertIn("## Goal cycle status", (run2 / "REPORT.md").read_text())
            code, err = self._plan(tmp, run2)
            self.assertEqual(code, 0, err)  # unusable at observe and now with the same code: plans, every gated Mech blocked


if __name__ == "__main__":
    unittest.main()
