#!/usr/bin/env python3
"""Offline tests for the mech-work-priority skill (2026-12-28).

Inputs: synthetic run directories, configs and overlays written from scratch in
temporary directories, plus the repository's own synthetic examples.
Output: unittest results. No SSH, GitHub, sessions or live settings are touched.
"""
import contextlib
import importlib.util
import io
import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


MWP = load("mech_work_priority", ROOT / ".agents/skills/mech-work-priority/scripts/mech_work_priority.py")

HOST_FACTS = {
    "laptop-a": {"reachable": True, "sessions": 2, "disk_free_gib": 400.0, "cpus": 16, "load_1m": 4.0},
    "laptop-b": {"reachable": True, "sessions": 1, "disk_free_gib": 80.0, "cpus": 8, "load_1m": 1.0},
}


def config(**extra):
    """Two hosts: laptop-a prefers compute and data work, laptop-b prefers API work and takes slack."""
    base = {
        "schema_version": 1,
        "hosts": {
            "laptop-a": {
                "prefers": ["compute", "data"],
                "max_sessions": 6,
                "min_free_gib": 20,
                "min_free_gib_by_workload": {"data": 100},
            },
            "laptop-b": {"prefers": ["api"], "takes_slack": True, "max_sessions": 4, "min_free_gib": 20},
        },
    }
    base.update(extra)
    return base


def inventory(items, hosts=None, mechs=None):
    return {
        "schema_version": 1,
        "observed_at": "2026-01-15T12:00:00Z",
        "sources": {},
        "coverage": {"sessions": "ok", "issues": "ok", "resources": "ok"},
        "hosts": json.loads(json.dumps(hosts or HOST_FACTS)),
        "mechs": mechs or {},
        "items": [MWP.normalize_item(item, "overlay", {}) for item in items],
        "notes": [],
    }


def item(mech, title, kind, **extra):
    row = {"mech": mech, "title": title, "kind": kind}
    row.update(extra)
    return row


def routes(result):
    """title -> (action, host) for compact assertions."""
    return {row["title"]: (row["route"]["action"], row["route"]["host"]) for row in result["items"]}


def session(host, mech, status, stream=None, role="mech", human=None, agent="codex"):
    return {
        "host_key": host,
        "role": role,
        "project_label": mech,
        "stream_label": stream,
        "status": status,
        "timer_text": "",
        "human_block_kind": human,
        "agent": agent,
    }


def pull(number, draft=False, checks="SUCCESS", mergeable="MERGEABLE", review=None):
    return {
        "number": number,
        "title": "Example change %d" % number,
        "draft": draft,
        "updated_at": "2026-01-14T10:00:00Z",
        "mergeable": mergeable,
        "review": review,
        "checks": checks,
    }


def host_row(key, sessions, reachable=True, inventory="complete", stale=False):
    return {"key": key, "reachable": reachable, "session_count": sessions, "inventory_state": inventory, "snapshot_stale": stale}


class RunDir:
    """A synthetic fleet-ops run directory in a temporary folder."""

    def __init__(self, case, sessions=None, issues=None, resources=None, host_rows=None):
        temp = tempfile.TemporaryDirectory()
        case.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "run"
        self.path.mkdir()
        if sessions is not None:
            hosts = host_rows or [host_row("laptop-a", 2), host_row("laptop-b", 1)]
            doc = {"schema_version": 1, "generated_at": "2026-01-15T12:00:00Z", "hosts": hosts, "sessions": sessions}
            (self.path / "sessions.json").write_text(json.dumps(doc))
        if issues is not None:
            (self.path / "issues.json").write_text(json.dumps(issues))
        if resources is not None:
            (self.path / "resources.json").write_text(json.dumps(resources))


RESOURCES = {
    "laptop-a": {"disk": {"free_gib": 400.0}, "cpus": 16, "loadavg": [4.0, 3.0, 2.0]},
    "laptop-b": {"disk": {"free_gib": 80.0}, "cpus": 8, "loadavg": [1.0, 1.0, 1.0]},
}


def kinds(inv, mech):
    return sorted(row["kind"] for row in inv["items"] if row["mech"] == mech)


def one(inv, mech, kind):
    rows = [row for row in inv["items"] if row["mech"] == mech and row["kind"] == kind]
    if len(rows) != 1:
        raise AssertionError("expected one %s item for %s, found %d" % (kind, mech, len(rows)))
    return rows[0]


class ClassifySessionTests(unittest.TestCase):
    def test_a_prompt_outranks_every_other_reading_of_the_screen(self):
        self.assertEqual(MWP.classify_session(session("h", "M", "Working", human="keystroke")), "prompt")
        for status in ("APPROVAL", "QUESTION", "SIGN-IN", "TRUST-PROMPT", "UPDATE-PROMPT", "APPROVAL,QUESTION"):
            self.assertEqual(MWP.classify_session(session("h", "M", status)), "prompt", status)
        approval = session("h", "M", "Working")
        approval["flags"] = ["subagent-approval"]
        self.assertEqual(MWP.classify_session(approval), "prompt")

    def test_an_agent_question_and_an_unsent_draft_also_wait_for_a_person(self):
        # The same three categories fleet-ops reports: keystroke prompt, agent message, composer draft.
        for extra in ({"human_block_kind": "agent_message"}, {"flags": ["agent-message"]}, {"agent_message": "Shall I push?"}):
            row = dict(session("h", "M", "idle"), **extra)
            self.assertEqual(MWP.classify_session(row), "message", extra)
        for extra in ({"human_block_kind": "draft"}, {"human_block_kind": "pasted_prompt"}, {"is_pasted_prompt": True}, {"flags": ["draft"]}):
            row = dict(session("h", "M", "Working"), **extra)
            self.assertEqual(MWP.classify_session(row), "draft", extra)
        both = dict(session("h", "M", "QUESTION"), agent_message="Shall I push?", is_pasted_prompt=True)
        self.assertEqual(MWP.classify_session(both), "prompt")

    def test_goal_states_map_to_working_stalled_or_idle(self):
        cases = {
            "Working": "working",
            "Pursuing goal": "working",
            "Goal paused (/goal resume)": "stalled",
            "Goal stalled": "stalled",
            "Goal hit usage limits": "stalled",
            "idle": "idle",
            "Goal achieved": "idle",
            "UNKNOWN": "unknown",
            "": "unknown",
            None: "unknown",
        }
        for status, expected in cases.items():
            self.assertEqual(MWP.classify_session(session("h", "M", status)), expected, repr(status))


class DeriveTests(unittest.TestCase):
    def test_pull_request_backlog_becomes_review_repair_and_draft_items(self):
        issues = {
            "SampleMech": {
                "repo": "example-org/SampleMech",
                "open_issues": 150,
                "open_prs": 5,
                "prs": [
                    pull(1),
                    pull(2),
                    pull(3, checks="FAILURE"),
                    pull(4, checks=None, mergeable="CONFLICTING"),
                    pull(5, draft=True),
                ],
            }
        }
        inv = MWP.derive(RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path, None, config())
        self.assertEqual(
            kinds(inv, "SampleMech"),
            ["add_records", "classify_drafts", "issue_triage", "merge_ready", "repair_prs"],
        )
        self.assertIn("2 green", one(inv, "SampleMech", "merge_ready")["title"])
        self.assertIn("2 pull requests", one(inv, "SampleMech", "repair_prs")["title"])
        self.assertIn("1 green draft", one(inv, "SampleMech", "classify_drafts")["title"])
        triage = one(inv, "SampleMech", "issue_triage")
        self.assertIn("150", triage["title"])
        self.assertEqual(triage["consequence"], "P2")  # at or above the default 100-issue threshold
        self.assertEqual(triage["workload"], "api")
        self.assertEqual(inv["mechs"]["SampleMech"]["open_prs"], 5)

    def test_small_issue_queue_stays_p3_and_empty_queue_makes_no_item(self):
        issues = {
            "SampleMech": {"repo": "example-org/SampleMech", "open_issues": 3, "open_prs": 0, "prs": []},
            "OtherMech": {"repo": "example-org/OtherMech", "open_issues": 0, "open_prs": 0, "prs": []},
        }
        inv = MWP.derive(RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path, None, config())
        self.assertEqual(one(inv, "SampleMech", "issue_triage")["consequence"], "P3")
        self.assertEqual(kinds(inv, "OtherMech"), ["add_records"])

    def test_discovery_is_blocked_by_a_large_or_unknown_pull_request_queue(self):
        issues = {
            "BusyMech": {"repo": "example-org/BusyMech", "open_issues": 0, "open_prs": 30, "prs": [pull(n) for n in range(1, 31)]},
            "QuietMech": {"repo": "example-org/QuietMech", "open_issues": 0, "open_prs": 2, "prs": [pull(1), pull(2)]},
            "FailedMech": {"repo": "example-org/FailedMech", "error": "query failed"},
        }
        inv = MWP.derive(RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path, None, config())
        busy = one(inv, "BusyMech", "add_records")
        self.assertEqual(busy["readiness"], "blocked")
        self.assertIn("30 open pull requests", busy["blocked_by"])
        self.assertEqual(one(inv, "QuietMech", "add_records")["readiness"], "ready")
        failed = one(inv, "FailedMech", "add_records")
        self.assertEqual(failed["readiness"], "blocked")
        self.assertIn("unknown", failed["blocked_by"])
        self.assertTrue(any("FailedMech" in note for note in inv["notes"]))

    def test_truncated_pull_request_list_is_stated_in_the_evidence(self):
        issues = {"BigMech": {"repo": "example-org/BigMech", "open_issues": 0, "open_prs": 185, "prs": [pull(n) for n in range(1, 101)]}}
        inv = MWP.derive(RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path, None, config())
        self.assertIn("100 of 185", one(inv, "BigMech", "merge_ready")["evidence"])

    def test_sessions_become_running_prompt_and_stalled_items(self):
        sessions = [
            session("laptop-a", "SampleMech", "Working", stream="causal"),
            session("laptop-b", "SampleMech", "APPROVAL", stream="review", human="keystroke"),
            session("laptop-a", "OtherMech", "Goal paused (/goal resume)", stream="records"),
            session("laptop-a", "OtherMech", "idle", stream="spare"),
            session("laptop-a", "sample-claw", "Working", role="claw"),
        ]
        inv = MWP.derive(RunDir(self, sessions=sessions, issues={}, resources=RESOURCES).path, None, config())
        running = one(inv, "SampleMech", "in_flight")
        self.assertEqual((running["readiness"], running["running_on"]), ("in_progress", "laptop-a"))
        prompt = one(inv, "SampleMech", "answer_prompt")
        self.assertEqual((prompt["readiness"], prompt["running_on"]), ("needs_owner", "laptop-b"))
        stalled = one(inv, "OtherMech", "stalled_goal")
        self.assertEqual((stalled["readiness"], stalled["running_on"]), ("needs_owner", "laptop-a"))
        self.assertEqual(inv["mechs"]["OtherMech"]["sessions"]["laptop-a"], {"stalled": 1, "idle": 1})
        self.assertNotIn("sample-claw", inv["mechs"])  # only Mech sessions make Mech work

    def test_missing_run_files_are_unknown_not_empty(self):
        backlog = {"SampleMech": {"repo": "example-org/SampleMech", "open_issues": 0, "open_prs": 0, "prs": []}}
        inv = MWP.derive(RunDir(self, sessions=[], issues=backlog).path, None, config())
        self.assertEqual(inv["coverage"], {"sessions": "ok", "issues": "ok", "resources": "missing"})
        self.assertIsNone(inv["hosts"]["laptop-a"]["disk_free_gib"])
        result = MWP.rank(
            {**inv, "items": [MWP.normalize_item(item("SampleMech", "Rebuild the index", "campaign", workload="data"), "overlay", {})]},
            config(hosts={"laptop-a": {"prefers": ["data"], "min_free_gib": 50}}),
        )
        self.assertEqual(routes(result)["Rebuild the index"], ("wait","laptop-a"))
        self.assertIn("disk free unknown", result["items"][0]["route"]["why"])
        self.assertTrue(any("resources" in warning for warning in result["warnings"]))

    def test_cached_rows_from_an_unreachable_host_are_recorded_against_their_mech(self):
        row = session("laptop-b", "SampleMech", "Working")
        row["stale_cached"] = True
        hosts = [host_row("laptop-a", 0), host_row("laptop-b", 1, reachable=False)]
        inv = MWP.derive(RunDir(self, sessions=[row], issues={}, resources=RESOURCES, host_rows=hosts).path, None, config())
        self.assertEqual(kinds(inv, "SampleMech"), [])
        self.assertIs(inv["hosts"]["laptop-b"]["reachable"], False)
        self.assertEqual(inv["mechs"]["SampleMech"]["sessions"], {"laptop-b": {"cached": 1}})
        self.assertTrue(any("SampleMech" in note and "laptop-b" in note and "cached" in note for note in inv["notes"]))

    def test_changes_requested_is_not_ready_to_merge(self):
        prs = [pull(1)] + [pull(n, review="CHANGES_REQUESTED") for n in (2, 3, 4, 5)] + [pull(6, draft=True, review="CHANGES_REQUESTED")]
        issues = {"SampleMech": {"repo": "example-org/SampleMech", "open_issues": 0, "open_prs": 6, "prs": prs}}
        inv = MWP.derive(RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path, None, config())
        self.assertEqual(one(inv, "SampleMech", "merge_ready")["weight"], 1)
        findings = one(inv, "SampleMech", "resolve_findings")
        self.assertEqual(findings["weight"], 5)
        self.assertIn("changes requested", findings["title"])
        self.assertNotIn("classify_drafts", kinds(inv, "SampleMech"))

    def test_a_pull_request_is_counted_in_one_pile_even_when_two_things_are_wrong_with_it(self):
        prs = [
            pull(1, review="CHANGES_REQUESTED", checks="FAILURE"),
            pull(2, checks="FAILURE"),
            pull(3, review="CHANGES_REQUESTED", mergeable="CONFLICTING"),
            pull(4, mergeable="CONFLICTING"),
        ]
        issues = {"SampleMech": {"repo": "example-org/SampleMech", "open_issues": 0, "open_prs": 4, "prs": prs}}
        inv = MWP.derive(RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path, None, config())
        findings, repair = one(inv, "SampleMech", "resolve_findings"), one(inv, "SampleMech", "repair_prs")
        # The reviewer's findings come first: whoever resolves them has to get the checks green anyway.
        self.assertEqual((findings["weight"], repair["weight"]), (2, 2))
        self.assertIn("#1", findings["evidence"])
        self.assertIn("#3", findings["evidence"])
        self.assertNotIn("#1", repair["evidence"])
        self.assertNotIn("#3", repair["evidence"])
        self.assertIn("1 with failing checks, 1 conflicting", repair["title"])

    def test_a_run_built_from_a_saved_snapshot_is_not_a_current_reading(self):
        # fleet-ops `observe --snapshot` records mode "snapshot"; a fresh fixture is not marked stale host by host.
        run = RunDir(self, sessions=[], issues={}, resources=RESOURCES).path
        doc = json.loads((run / "sessions.json").read_text())
        doc["mode"] = "snapshot"
        (run / "sessions.json").write_text(json.dumps(doc))
        inv = MWP.derive(run, None, config())
        for key in ("laptop-a", "laptop-b"):
            self.assertIsNone(inv["hosts"][key]["reachable"], key)
            self.assertIsNone(inv["hosts"][key]["sessions"], key)
        self.assertTrue(any("snapshot" in note and "--replay" in note for note in inv["notes"]))
        replayed = MWP.derive(run, None, config(), replay=True)
        self.assertIs(replayed["hosts"]["laptop-a"]["reachable"], True)
        self.assertEqual(replayed["hosts"]["laptop-b"]["sessions"], 1)
        self.assertTrue(any("as it was" in note for note in replayed["notes"]))

    def test_derive_rejects_a_config_of_the_wrong_shape_before_reading_the_run(self):
        run = RunDir(self, sessions=[], issues={}, resources=RESOURCES).path
        broken = (
            ("thresholds", config(thresholds=[100, 20])),
            ("held_mechs", config(held_mechs="DetachedMech")),
            ("mechs", config(mechs="FooMech")),
            ("mechs", config(mechs=["FooMech", 7])),
            ("hosts", {"schema_version": 1, "hosts": ["laptop-a"]}),
            ("mech_profiles", config(mech_profiles=["AMech"])),
            ("derive_discovery", config(derive_discovery="no")),
        )
        for word, bad in broken:
            with self.assertRaises(MWP.InputError, msg=word) as caught:
                MWP.derive(run, None, bad)
            self.assertIn(word, str(caught.exception))

    def test_an_overlay_rule_that_names_a_blocker_blocks_the_item_and_one_that_clears_it_unblocks(self):
        issues = {
            "SampleMech": {"repo": "example-org/SampleMech", "open_issues": 0, "open_prs": 1, "prs": [pull(1)]},
            "BusyMech": {"repo": "example-org/BusyMech", "open_issues": 0, "open_prs": 30, "prs": [pull(n) for n in range(1, 31)]},
        }
        overlay = {
            "adjust": [
                {"mech": "SampleMech", "kind": "merge_ready", "set": {"blocked_by": "the owner has not approved merging"}},
                {"mech": "BusyMech", "kind": "add_records", "set": {"readiness": "ready"}, "reason": "the queue is being drained"},
            ]
        }
        inv = MWP.derive(RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path, overlay, config())
        held = one(inv, "SampleMech", "merge_ready")
        self.assertEqual((held["readiness"], held["blocked_by"]), ("blocked", "the owner has not approved merging"))
        freed = one(inv, "BusyMech", "add_records")
        self.assertEqual((freed["readiness"], freed["blocked_by"]), ("ready", None))
        contradiction = {"adjust": [{"mech": "SampleMech", "kind": "merge_ready", "set": {"readiness": "ready", "blocked_by": "x"}}]}
        with self.assertRaises(MWP.InputError) as caught:
            MWP.derive(RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path, contradiction, config())
        self.assertIn("blocked_by", str(caught.exception))

    def test_session_rows_from_a_host_that_was_not_read_are_not_current_either(self):
        hosts = [host_row("laptop-a", 3, stale=True), host_row("laptop-b", 1)]
        rows = [
            session("laptop-a", "SampleMech", "idle"),
            session("laptop-a", "OtherMech", "Working", stream="causal"),
            session("laptop-a", "ThirdMech", "APPROVAL"),
            session("laptop-b", "FourthMech", "idle"),
        ]
        overlay = {"items": [item("SampleMech", "Literature search", "add_records", workload="api")]}
        run = RunDir(self, sessions=rows, issues={"SampleMech": {"repo": "example-org/SampleMech", "open_issues": 0, "open_prs": 0, "prs": []}},
                     resources=RESOURCES, host_rows=hosts).path
        inv = MWP.derive(run, overlay, config(derive_discovery=False))
        # An old "idle" may be working now, an old "Working" may have stopped, an old prompt may be answered.
        for mech in ("SampleMech", "OtherMech", "ThirdMech"):
            self.assertEqual(inv["mechs"][mech]["sessions"], {"laptop-a": {"cached": 1}}, mech)
            self.assertTrue(any(mech in note and "laptop-a" in note and "counted as busy" in note for note in inv["notes"]), mech)
        self.assertEqual(kinds(inv, "OtherMech"), [])
        self.assertEqual(kinds(inv, "ThirdMech"), [])
        self.assertEqual(inv["mechs"]["FourthMech"]["sessions"], {"laptop-b": {"idle": 1}})  # the live host is read as before
        self.assertEqual(routes(MWP.rank(inv, config()))["Literature search"], ("next", None))
        replayed = MWP.derive(run, overlay, config(derive_discovery=False), replay=True)
        self.assertEqual(replayed["mechs"]["SampleMech"]["sessions"], {"laptop-a": {"idle": 1}})
        self.assertEqual(one(replayed, "OtherMech", "in_flight")["running_on"], "laptop-a")
        self.assertEqual(one(replayed, "ThirdMech", "answer_prompt")["running_on"], "laptop-a")

    def test_a_session_waiting_for_a_person_holds_its_mech_s_stream_even_when_the_row_names_no_host(self):
        rows = [session(None, "SampleMech", "APPROVAL", stream="causal"), session(None, "OtherMech", "Goal stalled (/goal resume)")]
        overlay = {
            "items": [
                item("SampleMech", "Literature search", "add_records", workload="api"),
                item("OtherMech", "Other search", "add_records", workload="api"),
                item("ThirdMech", "Approve the release", "merge_ready", readiness="needs_owner"),
                item("ThirdMech", "Third search", "add_records", workload="api"),
            ]
        }
        run = RunDir(self, sessions=rows, issues={"SampleMech": {"repo": "example-org/SampleMech", "open_issues": 0, "open_prs": 0, "prs": []}},
                     resources=RESOURCES).path
        inv = MWP.derive(run, overlay, config(derive_discovery=False))
        prompt = one(inv, "SampleMech", "answer_prompt")
        self.assertIsNone(prompt["running_on"])
        self.assertIn("a host the run did not name", prompt["title"])
        got = routes(MWP.rank(inv, config()))
        self.assertEqual(got["Literature search"], ("next", None))
        self.assertEqual(got["Other search"], ("next", None))
        # A decision the owner wrote into the overlay is not a session, so it holds no stream.
        self.assertEqual(got["Third search"], ("start", "laptop-b"))

    def test_a_run_made_without_the_backlog_says_so_and_does_not_look_like_an_empty_backlog(self):
        # fleet-ops `observe --no-issues` writes issues.json as an empty object.
        run = RunDir(self, sessions=[session("laptop-a", "SampleMech", "idle")], issues={}, resources=RESOURCES).path
        inv = MWP.derive(run, None, config())
        self.assertEqual(inv["coverage"]["issues"], "empty")
        result = MWP.rank(inv, config())
        self.assertTrue(any("issues.json" in warning and "backlogs are unknown" in warning for warning in result["warnings"]))
        # A run file that parses but is not the object fleet-ops writes was not read either.
        for name in ("sessions", "issues", "resources"):
            (run / (name + ".json")).write_text("[]")
        odd = MWP.derive(run, None, config())
        self.assertEqual(odd["coverage"], {"sessions": "unreadable", "issues": "unreadable", "resources": "unreadable"})

    def test_pull_requests_that_fit_no_pile_are_named_and_not_dropped(self):
        prs = [
            pull(1, mergeable="UNKNOWN"),
            pull(2, checks=None),
            pull(3, checks="PENDING"),
            pull(4, draft=True, checks=None),
            pull(5),
        ]
        issues = {"SampleMech": {"repo": "example-org/SampleMech", "open_issues": 0, "open_prs": 5, "prs": prs}}
        inv = MWP.derive(RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path, None, config())
        self.assertEqual(one(inv, "SampleMech", "merge_ready")["weight"], 1)
        notes = [note for note in inv["notes"] if "SampleMech" in note and "in no item" in note]
        self.assertEqual(len(notes), 1)
        self.assertIn("4 open pull requests", notes[0])
        for number in ("#1", "#2", "#3", "#4"):
            self.assertIn(number, notes[0])
        self.assertNotIn("#5", notes[0])
        tidy = {"SampleMech": {"repo": "example-org/SampleMech", "open_issues": 0, "open_prs": 1, "prs": [pull(5)]}}
        clean = MWP.derive(RunDir(self, sessions=[], issues=tidy, resources=RESOURCES).path, None, config())
        self.assertFalse(any("in no item" in note for note in clean["notes"]))

    def test_agent_questions_and_unsent_drafts_reach_the_owner_with_their_own_wording(self):
        asking = dict(session("laptop-a", "SampleMech", "idle", stream="curation"), agent_message="Shall I push?")
        drafted = dict(session("laptop-b", "OtherMech", "Working", stream="search"), is_pasted_prompt=True)
        inv = MWP.derive(RunDir(self, sessions=[asking, drafted], issues={}, resources=RESOURCES).path, None, config())
        question = one(inv, "SampleMech", "answer_prompt")
        self.assertEqual((question["readiness"], question["running_on"]), ("needs_owner", "laptop-a"))
        self.assertIn("question", question["title"])
        draft = one(inv, "OtherMech", "answer_prompt")
        self.assertEqual(draft["readiness"], "needs_owner")
        self.assertIn("unsent text", draft["title"])

    def test_a_partial_inventory_or_a_stale_snapshot_is_not_a_current_reading(self):
        hosts = [host_row("laptop-a", 2, inventory="partial"), host_row("laptop-b", 1, stale=True)]
        run = RunDir(self, sessions=[], issues={}, resources=RESOURCES, host_rows=hosts).path
        inv = MWP.derive(run, None, config())
        self.assertIsNone(inv["hosts"]["laptop-a"]["sessions"])  # a lower bound is not a count
        self.assertIs(inv["hosts"]["laptop-a"]["reachable"], True)
        self.assertIsNone(inv["hosts"]["laptop-b"]["reachable"])
        self.assertIsNone(inv["hosts"]["laptop-b"]["sessions"])
        self.assertTrue(any("laptop-a" in note and "partial" in note for note in inv["notes"]))
        self.assertTrue(any("laptop-b" in note and "stale" in note for note in inv["notes"]))
        replayed = MWP.derive(run, None, config(), replay=True)
        self.assertIs(replayed["hosts"]["laptop-b"]["reachable"], True)
        self.assertEqual(replayed["hosts"]["laptop-b"]["sessions"], 1)
        self.assertTrue(any("laptop-b" in note and "as it was" in note for note in replayed["notes"]))

    def test_run_files_with_inner_values_of_the_wrong_shape_are_unknown_not_a_crash(self):
        # prs is not a list: that Mech's backlog is unknown, and discovery does not start blind.
        issues = {
            "SampleMech": {"repo": "example-org/SampleMech", "open_prs": 3, "open_issues": 1, "prs": 3},
            "OtherMech": {"repo": "example-org/OtherMech", "open_prs": 1, "open_issues": 0, "prs": [pull(1)]},
        }
        inv = MWP.derive(RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path, None, config())
        self.assertIsNone(inv["mechs"]["SampleMech"]["open_prs"])
        self.assertTrue(any("SampleMech" in note and "unknown" in note for note in inv["notes"]))
        self.assertEqual(kinds(inv, "SampleMech"), ["add_records"])
        self.assertEqual(one(inv, "SampleMech", "add_records")["readiness"], "blocked")
        self.assertEqual(kinds(inv, "OtherMech"), ["add_records", "merge_ready"])  # the other Mech is read as usual
        # disk is not an object: the disk reading is unknown, the rest of the probe is kept.
        resources = {"laptop-a": {"disk": "error: df failed", "cpus": 16, "loadavg": [4.0]}, "laptop-b": RESOURCES["laptop-b"]}
        inv = MWP.derive(RunDir(self, sessions=[], issues={}, resources=resources).path, None, config())
        self.assertIsNone(inv["hosts"]["laptop-a"]["disk_free_gib"])
        self.assertEqual(inv["hosts"]["laptop-a"]["cpus"], 16)
        self.assertEqual(inv["hosts"]["laptop-b"]["disk_free_gib"], 80.0)
        # hosts or sessions is not a list: the file is not what fleet-ops writes.
        for key, bad in (("hosts", 3), ("sessions", True), ("hosts", {"laptop-a": {}}), ("sessions", "none"), ("sessions", {})):
            run = RunDir(self, sessions=[], issues={}, resources=RESOURCES).path
            doc = json.loads((run / "sessions.json").read_text())
            doc[key] = bad
            (run / "sessions.json").write_text(json.dumps(doc))
            inv = MWP.derive(run, None, config())
            self.assertEqual(inv["coverage"]["sessions"], "unreadable", (key, bad))
            self.assertIsNone(inv["hosts"]["laptop-a"]["reachable"], (key, bad))
            self.assertIsNone(inv["hosts"]["laptop-a"]["sessions"], (key, bad))

    def test_an_overlay_whose_lists_are_not_lists_is_an_input_error(self):
        run = RunDir(self, sessions=[], issues={}, resources=RESOURCES).path
        for key in ("items", "adjust", "drop"):
            for bad in (3, True, "SampleMech", {"mech": "SampleMech"}, {}):
                with self.assertRaises(MWP.InputError, msg=(key, bad)) as caught:
                    MWP.derive(run, {key: bad}, config())
                self.assertIn(key, str(caught.exception))
        self.assertEqual(MWP.derive(run, {"items": None, "adjust": None, "drop": None}, config())["items"], [])

    def cycle_run(self, gates, names, **extra):
        issues = {name: {"repo": "example-org/%s" % name, "open_issues": 0, "open_prs": 0, "prs": []} for name in names}
        run = RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path
        if gates is not None:
            view = {"schema_version": 1, "valid": True, "read_at": "2026-01-15T11:59:00Z", "gated_only": None, "mechs": gates}
            view.update(extra)
            (run / "cycle_status.json").write_text(json.dumps(view))
        return run

    def test_the_goal_cycle_gate_saved_with_the_run_blocks_the_discovery_it_pauses(self):
        gates = {
            "OpenMech": {"gated": True, "blocked": False, "discovery": True, "routing": "discovery allowed"},
            "pausedmech": {"gated": True, "blocked": False, "discovery": False, "routing": "add_records paused; supervisor hold"},
            "FreeMech": {"gated": False, "blocked": False, "discovery": False, "routing": "excluded (config)"},
            "StuckMech": {"gated": True, "blocked": True, "discovery": False, "routing": "blocked: no_row"},
        }
        names = ("OpenMech", "PausedMech", "FreeMech", "StuckMech", "NewMech")
        inv = MWP.derive(self.cycle_run(gates, names), None, config())
        self.assertEqual(inv["coverage"]["cycle"], "ok")
        self.assertEqual(one(inv, "OpenMech", "add_records")["readiness"], "ready")
        self.assertEqual(one(inv, "FreeMech", "add_records")["readiness"], "ready")  # the gate leaves it alone
        paused = one(inv, "PausedMech", "add_records")  # matched without case, as fleet-ops does
        self.assertEqual(paused["readiness"], "blocked")
        self.assertIn("goal-cycle gate", paused["blocked_by"])
        self.assertIn("supervisor hold", paused["blocked_by"])
        self.assertIn("no_row", one(inv, "StuckMech", "add_records")["blocked_by"])
        # A Mech the gate does not know is not assumed open.
        unknown = one(inv, "NewMech", "add_records")
        self.assertEqual(unknown["readiness"], "blocked")
        self.assertIn("no gate", unknown["blocked_by"])
        # The gate is a reading of its own time, and a gate that blocks writer work is said aloud.
        self.assertTrue(any("goal-cycle gate" in note and "2026-01-15T11:59:00Z" in note for note in inv["notes"]))
        self.assertTrue(any("StuckMech" in note and "writer work" in note for note in inv["notes"]))
        result = MWP.rank(inv, config())
        actions = {row["mech"]: row["route"]["action"] for row in result["items"]}
        self.assertEqual(actions["PausedMech"], "blocked")
        self.assertEqual(actions["OpenMech"], "start")
        # With cycle_gated_mechs set, a Mech outside the list is not gated.
        scoped = MWP.derive(self.cycle_run(gates, names, gated_only=["openmech", "pausedmech", "stuckmech"]), None, config())
        self.assertEqual(one(scoped, "NewMech", "add_records")["readiness"], "ready")

    def test_a_mech_that_fleet_ops_holds_gets_no_derived_discovery(self):
        # fleet-ops switches the gate off for a Mech its own config holds, and says so in the routing text.
        gates = {
            "HeldMech": {"gated": False, "blocked": False, "discovery": False, "routing": "held (config)"},
            "FreeMech": {"gated": False, "blocked": False, "discovery": False, "routing": "excluded (config)"},
        }
        run = self.cycle_run(gates, ("HeldMech", "FreeMech"))
        inv = MWP.derive(run, None, config())
        held = one(inv, "HeldMech", "add_records")
        self.assertEqual(held["readiness"], "blocked")
        self.assertIn("fleet-ops holds", held["blocked_by"])
        self.assertTrue(any("HeldMech" in note and "held_mechs" in note for note in inv["notes"]))
        self.assertEqual(one(inv, "FreeMech", "add_records")["readiness"], "ready")
        self.assertFalse(any("FreeMech" in note for note in inv["notes"]))
        actions = {row["mech"]: row["route"]["action"] for row in MWP.rank(inv, config())["items"]}
        self.assertEqual(actions, {"HeldMech": "blocked", "FreeMech": "start"})
        # Held in both lists: this skill's own hold applies and there is nothing to add.
        both = MWP.derive(run, None, config(held_mechs=["heldmech"]))
        self.assertEqual(kinds(both, "HeldMech"), [])
        self.assertFalse(any("HeldMech" in note for note in both["notes"]))
        # The overlay cannot quietly add discovery for it either.
        added = MWP.derive(run, {"items": [item("HeldMech", "Search for new example records", "add_records")]}, config())
        self.assertTrue(any("HeldMech" in note and "fleet-ops holds" in note and "overlay" in note for note in added["notes"]))

    def test_a_run_without_a_goal_cycle_gate_is_ranked_as_before_and_a_broken_one_blocks_discovery(self):
        names = ("OpenMech",)
        plain = MWP.derive(self.cycle_run(None, names), None, config())
        self.assertNotIn("cycle", plain["coverage"])
        self.assertEqual(one(plain, "OpenMech", "add_records")["readiness"], "ready")
        for broken in ("not json", "[]", '{"mechs": []}', '{"mechs": "OpenMech"}', "3"):
            run = self.cycle_run(None, names)
            (run / "cycle_status.json").write_text(broken)
            inv = MWP.derive(run, None, config())
            self.assertEqual(inv["coverage"]["cycle"], "unreadable", broken)
            blocked = one(inv, "OpenMech", "add_records")
            self.assertEqual(blocked["readiness"], "blocked", broken)
            self.assertIn("could not be read", blocked["blocked_by"])
            warnings = MWP.rank(inv, config())["warnings"]
            self.assertTrue(any("cycle_status.json" in line and "unreadable" in line for line in warnings), broken)

    def test_discovery_released_past_the_goal_cycle_gate_is_named_under_warnings(self):
        gates = {"PausedMech": {"gated": True, "blocked": False, "discovery": False, "routing": "add_records paused; closure held"}}
        run = self.cycle_run(gates, ("PausedMech",))
        release = {"adjust": [{"mech": "PausedMech", "kind": "add_records", "set": {"readiness": "ready"}, "reason": "owner said go"}]}
        inv = MWP.derive(run, release, config())
        self.assertEqual(one(inv, "PausedMech", "add_records")["readiness"], "ready")  # the overlay is the owner's word
        self.assertTrue(any("PausedMech" in note and "closure held" in note and "overlay" in note for note in inv["notes"]))
        added = {"items": [item("PausedMech", "Search for new example records", "add_records")]}
        inv = MWP.derive(run, added, config())
        self.assertTrue(any("PausedMech" in note and "closure held" in note for note in inv["notes"]))

    def test_a_misspelled_key_in_an_overlay_rule_is_an_error_not_a_wider_rule(self):
        run = RunDir(self, sessions=[session("laptop-a", "SampleMech", "Working", stream="causal")], issues={}, resources=RESOURCES).path
        for overlay in (
            {"drop": [{"mech": "SampleMech", "kind": "in_flight", "title_contain": "causal"}]},
            {"adjust": [{"mech": "SampleMech", "kind": "in_flight", "titel_contains": "causal", "set": {"consequence": "P1"}}]},
        ):
            with self.assertRaises(MWP.InputError) as caught:
                MWP.derive(run, overlay, config())
            self.assertIn("contain", str(caught.exception))

    def test_overlay_adds_adjusts_and_drops_and_reports_what_matched_nothing(self):
        issues = {"SampleMech": {"repo": "example-org/SampleMech", "open_issues": 4, "open_prs": 1, "prs": [pull(1)]}}
        overlay = {
            "schema_version": 1,
            "items": [item("SampleMech", "Publish 12 local commits", "protect_work", state_host="laptop-a", evidence="branch audit")],
            "adjust": [
                {"mech": "samplemech", "kind": "merge_ready", "set": {"consequence": "P1"}, "reason": "blocks a release"},
                {"mech": "SampleMech", "kind": "repair_prs", "set": {"consequence": "P0"}, "reason": "stale entry"},
            ],
            "drop": [{"mech": "SampleMech", "kind": "add_records", "reason": "discovery is paused"}],
        }
        inv = MWP.derive(RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path, overlay, config())
        self.assertEqual(kinds(inv, "SampleMech"), ["issue_triage", "merge_ready", "protect_work"])
        self.assertEqual(one(inv, "SampleMech", "merge_ready")["consequence"], "P1")
        self.assertEqual(one(inv, "SampleMech", "protect_work")["source"], "overlay")
        self.assertTrue(any("repair_prs" in note and "matched nothing" in note for note in inv["notes"]))

    def test_mech_profile_sets_the_workload_of_the_mech_s_own_work(self):
        issues = {"SampleMech": {"repo": "example-org/SampleMech", "open_issues": 2, "open_prs": 0, "prs": []}}
        cfg = config(mech_profiles={"SampleMech": {"workload": "compute"}})
        inv = MWP.derive(RunDir(self, sessions=[session("laptop-a", "SampleMech", "Working")], issues=issues, resources=RESOURCES).path, None, cfg)
        self.assertEqual(one(inv, "SampleMech", "add_records")["workload"], "compute")
        self.assertEqual(one(inv, "SampleMech", "in_flight")["workload"], "compute")
        self.assertEqual(one(inv, "SampleMech", "issue_triage")["workload"], "api")  # housekeeping keeps its own class


class RankTests(unittest.TestCase):
    def test_consequence_first_then_the_ladder(self):
        result = MWP.rank(
            inventory(
                [
                    item("AMech", "Add records", "add_records", consequence="P1"),
                    item("BMech", "Answer the prompt", "answer_prompt", consequence="P2", readiness="needs_owner"),
                    item("CMech", "Review green PRs", "merge_ready", consequence="P2"),
                    item("DMech", "Triage", "issue_triage", consequence="P2"),
                    item("EMech", "Stop the corruption", "repair_prs", consequence="P0"),
                ]
            ),
            config(max_active_per_mech=5),
        )
        self.assertEqual(
            [row["title"] for row in result["items"]],
            ["Stop the corruption", "Add records", "Answer the prompt", "Review green PRs", "Triage"],
        )
        self.assertEqual([row["id"] for row in result["items"]], ["W001", "W002", "W003", "W004", "W005"])

    def test_the_larger_pile_goes_first_among_equals(self):
        issues = {
            "AMech": {"repo": "example-org/AMech", "open_issues": 0, "open_prs": 1, "prs": [pull(1)]},
            "BMech": {"repo": "example-org/BMech", "open_issues": 0, "open_prs": 3, "prs": [pull(1), pull(2), pull(3)]},
        }
        cfg = config(derive_discovery=False)
        inv = MWP.derive(RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path, None, cfg)
        result = MWP.rank(inv, cfg)
        self.assertEqual([row["mech"] for row in result["items"]], ["BMech", "AMech"])
        overlay = {"adjust": [{"mech": "AMech", "kind": "merge_ready", "set": {"weight": 9}, "reason": "one large change"}]}
        inv = MWP.derive(RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path, overlay, cfg)
        self.assertEqual([row["mech"] for row in MWP.rank(inv, cfg)["items"]], ["AMech", "BMech"])

    def test_ready_work_goes_to_the_host_that_prefers_its_workload(self):
        result = MWP.rank(
            inventory(
                [
                    item("AMech", "Recompute embeddings", "campaign", workload="compute"),
                    item("BMech", "Rebuild the evidence store", "campaign", workload="data"),
                    item("CMech", "Literature search", "add_records", workload="api"),
                    item("DMech", "Review green PRs", "merge_ready"),
                    item("EMech", "Unsorted job", "other", consequence="P3"),
                ]
            ),
            config(),
        )
        got = routes(result)
        self.assertEqual(got["Recompute embeddings"], ("start", "laptop-a"))
        self.assertEqual(got["Rebuild the evidence store"], ("start", "laptop-a"))
        self.assertEqual(got["Literature search"], ("start", "laptop-b"))
        self.assertEqual(got["Review green PRs"], ("steward", "laptop-b"))  # light work goes to the slack host
        self.assertEqual(got["Unsorted job"], ("start", "laptop-b"))
        self.assertTrue(any("unclassified" in warning and "Unsorted job" in warning for warning in result["warnings"]))

    def test_local_state_keeps_work_on_its_host_and_the_mismatch_is_flagged(self):
        result = MWP.rank(
            inventory([item("AMech", "Finish the literature pass", "campaign", workload="api", state_host="laptop-a")]),
            config(),
        )
        self.assertEqual(routes(result)["Finish the literature pass"], ("start", "laptop-a"))
        self.assertIn("local state", result["items"][0]["route"]["why"])
        self.assertTrue(any("laptop-b prefers api" in warning for warning in result["warnings"]))

    def test_unknown_state_host_is_unroutable(self):
        result = MWP.rank(inventory([item("AMech", "Recover", "protect_work", state_host="laptop-z")]), config())
        self.assertEqual(routes(result)["Recover"], ("unroutable", None))
        self.assertTrue(any("laptop-z" in warning for warning in result["warnings"]))

    def test_a_closed_gate_spills_to_the_slack_host_or_queues(self):
        hosts = json.loads(json.dumps(HOST_FACTS))
        hosts["laptop-a"]["disk_free_gib"] = 30.0  # below the 100 GiB floor for data work, above the general 20
        work = [item("AMech", "Rebuild the evidence store", "campaign", workload="data")]
        spilled = MWP.rank(inventory(work, hosts=hosts), config())
        self.assertEqual(routes(spilled)["Rebuild the evidence store"], ("start", "laptop-b"))
        self.assertIn("spillover", spilled["items"][0]["route"]["why"])
        self.assertIn("below the 100 GiB floor", spilled["items"][0]["route"]["why"])
        strict = config()
        strict["hosts"]["laptop-b"]["refuses"] = ["data"]
        queued = MWP.rank(inventory(work, hosts=hosts), strict)
        self.assertEqual(routes(queued)["Rebuild the evidence store"], ("wait","laptop-a"))
        self.assertTrue(any("laptop-a" in warning and "floor" in warning for warning in queued["warnings"]))

    def test_session_limit_is_respected_and_an_idle_session_absorbs_work(self):
        hosts = json.loads(json.dumps(HOST_FACTS))
        hosts["laptop-a"]["sessions"] = 6  # full: max_sessions is 6
        cfg = config()
        cfg["hosts"]["laptop-b"]["refuses"] = ["compute"]
        work = [item("AMech", "Recompute embeddings", "campaign", workload="compute")]
        full = MWP.rank(inventory(work, hosts=hosts), cfg)
        self.assertEqual(routes(full)["Recompute embeddings"], ("wait","laptop-a"))
        self.assertIn("6 of 6 sessions", full["items"][0]["route"]["why"])
        mechs = {"AMech": {"sessions": {"laptop-a": {"idle": 1}}}}
        reuse = MWP.rank(inventory(work, hosts=hosts, mechs=mechs), cfg)
        self.assertEqual(routes(reuse)["Recompute embeddings"], ("start", "laptop-a"))
        self.assertIn("idle session", reuse["items"][0]["route"]["why"])
        self.assertEqual(reuse["hosts"]["laptop-a"]["new_sessions"], 0)

    def test_capacity_is_claimed_in_rank_order(self):
        hosts = json.loads(json.dumps(HOST_FACTS))
        hosts["laptop-b"]["sessions"] = 3  # one slot left of four
        result = MWP.rank(
            inventory(
                [
                    item("AMech", "Routine search", "add_records", workload="api", consequence="P3"),
                    item("BMech", "Urgent search", "add_records", workload="api", consequence="P1"),
                ],
                hosts=hosts,
            ),
            config(),
        )
        got = routes(result)
        self.assertEqual(got["Urgent search"], ("start", "laptop-b"))
        self.assertEqual(got["Routine search"], ("wait","laptop-b"))

    def test_one_active_stream_per_mech_unless_the_profile_allows_more(self):
        work = [
            item("AMech", "causal: Working", "in_flight", readiness="in_progress", running_on="laptop-a"),
            item("AMech", "Literature search", "add_records", workload="api"),
            item("AMech", "Review green PRs", "merge_ready"),
            item("BMech", "First", "campaign", workload="api", consequence="P1"),
            item("BMech", "Second", "campaign", workload="compute", consequence="P2"),
        ]
        default = routes(MWP.rank(inventory(work), config()))
        self.assertEqual(default["causal: Working"], ("running", "laptop-a"))
        self.assertEqual(default["Literature search"], ("next", None))
        # A reviewer works on other branches, so review of a busy Mech is not held back.
        self.assertEqual(default["Review green PRs"], ("steward", "laptop-b"))
        self.assertEqual(default["First"], ("start", "laptop-b"))
        self.assertEqual(default["Second"], ("next", None))
        wider = MWP.rank(inventory(work), config(mech_profiles={"AMech": {"max_active": 2}, "BMech": {"max_active": 2}}))
        got = routes(wider)
        self.assertEqual(got["Literature search"], ("start", "laptop-b"))
        self.assertEqual(got["Second"], ("start", "laptop-a"))
        self.assertTrue(any("AMech" in warning and "one writer per branch" in warning for warning in wider["warnings"]))

    def test_a_waiting_stream_keeps_its_mech_s_place_ahead_of_lower_ranked_streams(self):
        hosts = json.loads(json.dumps(HOST_FACTS))
        hosts["laptop-a"]["disk_free_gib"] = 30.0  # below the 100 GiB floor for data work
        strict = config()
        strict["hosts"]["laptop-b"]["refuses"] = ["data"]
        work = [
            item("AMech", "Rebuild the evidence store", "campaign", workload="data", consequence="P1"),
            item("AMech", "Literature search", "add_records", workload="api", consequence="P2"),
            item("BMech", "Other search", "add_records", workload="api", consequence="P3"),
        ]
        result = MWP.rank(inventory(work, hosts=hosts), strict)
        got = routes(result)
        self.assertEqual(got["Rebuild the evidence store"], ("wait", "laptop-a"))
        # Starting the lower-ranked stream would take the Mech's one place and leave the P1 work behind it.
        self.assertEqual(got["Literature search"], ("next", None))
        why = {row["title"]: row["route"]["why"] for row in result["items"]}["Literature search"]
        self.assertIn("waiting for a host", why)
        self.assertNotIn("already active", why)
        self.assertEqual(got["Other search"], ("start", "laptop-b"))  # another Mech is not held back
        strict["mech_profiles"] = {"AMech": {"max_active": 2}}
        wider = routes(MWP.rank(inventory(work, hosts=hosts), strict))
        self.assertEqual(wider["Rebuild the evidence store"], ("wait", "laptop-a"))
        self.assertEqual(wider["Literature search"], ("start", "laptop-b"))

    def test_a_limit_of_zero_streams_starts_nothing_and_says_why(self):
        work = [item("AMech", "Literature search", "add_records", workload="api")]
        result = MWP.rank(inventory(work), config(mech_profiles={"AMech": {"max_active": 0}}))
        self.assertEqual(routes(result)["Literature search"], ("next", None))
        self.assertIn("0 work streams at a time", result["items"][0]["route"]["why"])

    def test_steward_work_shares_one_session_per_host_and_ignores_the_stream_limit(self):
        hosts = json.loads(json.dumps(HOST_FACTS))
        hosts["laptop-b"]["sessions"] = 3  # one slot left of four
        work = [
            item("AMech", "causal: Working", "in_flight", readiness="in_progress", running_on="laptop-a"),
            item("AMech", "Publish local commits", "protect_work", workload="light"),
            item("AMech", "Review green PRs", "merge_ready"),
            item("BMech", "Repair PRs", "repair_prs"),
            item("CMech", "Triage issues", "issue_triage"),
            item("DMech", "Literature search", "add_records", workload="api"),
        ]
        result = MWP.rank(inventory(work, hosts=hosts), config())
        got = routes(result)
        for title in ("Publish local commits", "Review green PRs", "Repair PRs", "Triage issues"):
            self.assertEqual(got[title], ("steward", "laptop-b"), title)
        # The four steward items took the one free slot between them, so the stream has no room.
        self.assertEqual(got["Literature search"], ("wait", "laptop-b"))
        self.assertEqual(result["hosts"]["laptop-b"]["steward_items"], 4)
        self.assertEqual(result["hosts"]["laptop-b"]["steward_sessions"], 1)
        self.assertEqual(result["hosts"]["laptop-b"]["new_sessions"], 1)
        text = MWP.render(result)
        self.assertIn("## Steward queue", text)
        self.assertIn("steward queue of 4 (1 new session)", text)

    def test_existing_steward_needs_no_session_and_a_full_host_makes_steward_work_wait(self):
        hosts = json.loads(json.dumps(HOST_FACTS))
        hosts["laptop-b"]["sessions"] = 4  # full
        work = [item("AMech", "Review green PRs", "merge_ready")]
        full = MWP.rank(inventory(work, hosts=hosts), config())
        self.assertEqual(routes(full)["Review green PRs"], ("wait", "laptop-b"))
        self.assertIn("no room for a steward session", full["items"][0]["route"]["why"])
        cfg = config()
        cfg["hosts"]["laptop-b"]["steward_sessions"] = 0  # a supervisor already runs there
        existing = MWP.rank(inventory(work, hosts=hosts), cfg)
        self.assertEqual(routes(existing)["Review green PRs"], ("steward", "laptop-b"))
        self.assertEqual(existing["hosts"]["laptop-b"]["new_sessions"], 0)

    def test_an_unknown_session_count_closes_a_host_with_a_ceiling_even_for_an_existing_steward(self):
        hosts = json.loads(json.dumps(HOST_FACTS))
        hosts["laptop-b"]["sessions"] = None  # a partial inventory: the count is not a reading
        work = [item("AMech", "Review green PRs", "merge_ready")]
        cfg = config()
        cfg["hosts"]["laptop-b"]["steward_sessions"] = 0  # a supervisor is supposed to run there
        result = MWP.rank(inventory(work, hosts=hosts), cfg)
        self.assertEqual(routes(result)["Review green PRs"], ("wait", "laptop-b"))
        self.assertIn("session count unknown", result["items"][0]["route"]["why"])
        # Without a ceiling there is nothing for the count to be checked against.
        cfg["hosts"]["laptop-b"]["max_sessions"] = None
        open_host = MWP.rank(inventory(work, hosts=hosts), cfg)
        self.assertEqual(routes(open_host)["Review green PRs"], ("steward", "laptop-b"))

    def test_an_idle_session_is_not_reused_on_a_host_whose_ceiling_cannot_be_checked(self):
        hosts = json.loads(json.dumps(HOST_FACTS))
        hosts["laptop-b"]["sessions"] = None  # a partial inventory: the count is not a reading
        mechs = {"AMech": {"sessions": {"laptop-b": {"idle": 1}}}}
        work = [item("AMech", "Search the literature", "campaign", workload="api")]
        result = MWP.rank(inventory(work, hosts=hosts, mechs=mechs), config())
        self.assertEqual(routes(result)["Search the literature"], ("wait", "laptop-b"))
        self.assertIn("session count unknown", result["items"][0]["route"]["why"])
        self.assertEqual(result["hosts"]["laptop-b"]["starts"], 0)
        # Without a ceiling there is nothing to check, and the idle session is reused.
        cfg = config()
        cfg["hosts"]["laptop-b"]["max_sessions"] = None
        open_host = MWP.rank(inventory(work, hosts=hosts, mechs=mechs), cfg)
        self.assertEqual(routes(open_host)["Search the literature"], ("start", "laptop-b"))
        self.assertIn("reuses", open_host["items"][0]["route"]["why"])

    def test_kind_workload_moves_a_whole_kind_to_another_class_of_host(self):
        cfg = config(kind_workload={"merge_ready": "compute"})
        raw = item("AMech", "Review green PRs", "merge_ready")
        result = MWP.rank({**inventory([]), "items": [MWP.normalize_item(raw, "overlay", {}, cfg["kind_workload"])]}, cfg)
        self.assertEqual(routes(result)["Review green PRs"], ("steward", "laptop-a"))
        with self.assertRaises(MWP.InputError):
            MWP.rank(inventory([]), config(kind_workload={"merge_ready": "gpu"}))

    def test_closed_gates_group_workloads_that_share_a_floor(self):
        hosts = json.loads(json.dumps(HOST_FACTS))
        hosts["laptop-a"]["disk_free_gib"] = 10.0
        result = MWP.rank(inventory([], hosts=hosts), config())
        closed = result["hosts"]["laptop-a"]["closed_gates"]
        self.assertEqual(
            closed,
            [
                "10 GiB free is below the 100 GiB floor for data work",
                "10 GiB free is below the 20 GiB floor for compute, api, light and unclassified work",
            ],
        )

    def test_a_session_that_could_not_be_read_occupies_the_mech_s_stream(self):
        work = [item("AMech", "Literature search", "add_records", workload="api")]
        for state in ("unknown", "cached"):
            mechs = {"AMech": {"sessions": {"laptop-a": {state: 1}}}}
            result = MWP.rank(inventory(work, mechs=mechs), config())
            self.assertEqual(routes(result)["Literature search"], ("next", None), state)
            self.assertIn("could not be read", result["items"][0]["route"]["why"])
        # Once the operator has read the screen, the Mech's own limit is the way to say so.
        mechs = {"AMech": {"sessions": {"laptop-a": {"unknown": 1}}}}
        cleared = MWP.rank(inventory(work, mechs=mechs), config(mech_profiles={"AMech": {"max_active": 2}}))
        self.assertEqual(routes(cleared)["Literature search"], ("start", "laptop-b"))

    def test_work_in_progress_counts_with_or_without_a_host(self):
        work = [
            item("AMech", "Index rebuild", "campaign", readiness="in_progress"),
            item("AMech", "Literature search", "add_records", workload="api"),
            item("BMech", "Parked", "campaign", readiness="blocked", blocked_by="owner hold", running_on="laptop-a"),
            item("BMech", "Other search", "add_records", workload="api"),
        ]
        got = routes(MWP.rank(inventory(work), config()))
        self.assertEqual(got["Index rebuild"], ("running", None))
        self.assertEqual(got["Literature search"], ("next", None))
        # A blocked item holds no session, even if it names where it would run.
        self.assertEqual(got["Other search"], ("start", "laptop-b"))

    def test_protecting_work_is_not_held_back_by_the_disk_or_load_of_its_own_host(self):
        hosts = json.loads(json.dumps(HOST_FACTS))
        hosts["laptop-a"].update(disk_free_gib=5.0, load_1m=64.0)  # below the 20 GiB floor, load 4 per CPU
        cfg = config()
        cfg["hosts"]["laptop-a"]["max_load_per_cpu"] = 1.5
        work = [
            item("AMech", "Publish 12 commits that exist only here", "protect_work", workload="light", state_host="laptop-a"),
            item("BMech", "Rebuild the index", "campaign", workload="data", state_host="laptop-a"),
        ]
        result = MWP.rank(inventory(work, hosts=hosts), cfg)
        got = routes(result)
        self.assertEqual(got["Publish 12 commits that exist only here"], ("steward", "laptop-a"))
        self.assertIn("disk", result["items"][0]["route"]["why"])
        self.assertEqual(got["Rebuild the index"], ("wait", "laptop-a"))
        # An unreachable host still cannot be asked to publish anything.
        hosts["laptop-a"]["reachable"] = False
        down = routes(MWP.rank(inventory(work, hosts=hosts), cfg))
        self.assertEqual(down["Publish 12 commits that exist only here"], ("wait", "laptop-a"))

    def test_a_null_limit_means_not_set_instead_of_a_crash(self):
        cfg = config(max_active_per_mech=None, mech_profiles={"AMech": {"max_active": None}})
        cfg["hosts"]["laptop-b"]["steward_sessions"] = None
        work = [
            item("AMech", "First", "campaign", workload="api", consequence="P1"),
            item("AMech", "Second", "campaign", workload="api"),
            item("AMech", "Review green PRs", "merge_ready"),
        ]
        result = MWP.rank(inventory(work), cfg)
        got = routes(result)
        self.assertEqual(got["First"], ("start", "laptop-b"))
        self.assertEqual(got["Second"], ("next", None))  # the default limit of one stream
        self.assertEqual(got["Review green PRs"], ("steward", "laptop-b"))
        self.assertEqual(result["hosts"]["laptop-b"]["steward_sessions"], 1)  # the default steward session

    def test_held_mech_is_listed_but_only_its_prompts_reach_the_owner(self):
        result = MWP.rank(
            inventory(
                [
                    item("HeldMech", "Review green PRs", "merge_ready"),
                    item("HeldMech", "Answer the prompt", "answer_prompt", readiness="needs_owner", running_on="laptop-a"),
                ]
            ),
            config(held_mechs=["heldmech"]),
        )
        got = routes(result)
        self.assertEqual(got["Review green PRs"], ("held", None))
        self.assertEqual(got["Answer the prompt"], ("owner", "laptop-a"))
        self.assertEqual(result["hosts"]["laptop-b"]["starts"], 0)

    def test_owner_and_blocked_items_take_no_capacity(self):
        result = MWP.rank(
            inventory(
                [
                    item("AMech", "Approve the merge", "merge_ready", readiness="needs_owner", consequence="P1"),
                    item("BMech", "Add records", "add_records", readiness="blocked", blocked_by="waiting for the schema release"),
                ]
            ),
            config(),
        )
        got = routes(result)
        self.assertEqual(got["Approve the merge"], ("owner", None))
        self.assertEqual(got["Add records"], ("blocked", None))
        self.assertIn("schema release", result["items"][1]["route"]["why"])
        self.assertEqual([facts["starts"] for facts in result["hosts"].values()], [0, 0])

    def test_unreachable_or_unknown_hosts_fail_closed(self):
        for reachable, phrase in ((False, "unreachable"), (None, "reachability unknown")):
            hosts = json.loads(json.dumps(HOST_FACTS))
            hosts["laptop-b"]["reachable"] = reachable
            result = MWP.rank(inventory([item("AMech", "Literature search", "add_records", workload="api")], hosts=hosts), config())
            self.assertEqual(routes(result)["Literature search"], ("wait","laptop-b"), phrase)
            self.assertIn(phrase, result["items"][0]["route"]["why"])

    def test_load_gate_closes_a_busy_host(self):
        hosts = json.loads(json.dumps(HOST_FACTS))
        hosts["laptop-a"]["load_1m"] = 40.0  # 2.5 per CPU on 16 CPUs
        cfg = config()
        cfg["hosts"]["laptop-a"]["max_load_per_cpu"] = 1.5
        cfg["hosts"]["laptop-b"]["refuses"] = ["compute"]
        result = MWP.rank(inventory([item("AMech", "Recompute", "campaign", workload="compute")], hosts=hosts), cfg)
        self.assertEqual(routes(result)["Recompute"], ("wait","laptop-a"))
        self.assertIn("load per CPU 2.50", result["items"][0]["route"]["why"])

    def test_forced_host_and_profile_pin_override_preference(self):
        result = MWP.rank(
            inventory(
                [
                    item("AMech", "Literature search", "add_records", workload="api", host="laptop-a"),
                    item("BMech", "Other search", "add_records", workload="api"),
                ]
            ),
            config(mech_profiles={"BMech": {"host": "laptop-a"}}),
        )
        got = routes(result)
        self.assertEqual(got["Literature search"], ("start", "laptop-a"))
        self.assertEqual(got["Other search"], ("start", "laptop-a"))

    def test_a_refused_workload_is_not_sent_to_a_host_by_a_pin_or_by_local_state(self):
        strict = config(mech_profiles={"BMech": {"host": "laptop-b"}})
        strict["hosts"]["laptop-b"]["refuses"] = ["data"]
        work = [
            item("AMech", "Forced rebuild", "campaign", workload="data", host="laptop-b"),
            item("BMech", "Pinned rebuild", "campaign", workload="data"),
            item("CMech", "Stateful rebuild", "campaign", workload="data", state_host="laptop-b"),
            item("DMech", "Publish 3 local commits", "protect_work", workload="data", state_host="laptop-b"),
            item("BMech", "Pinned search", "add_records", workload="api"),
        ]
        result = MWP.rank(inventory(work), strict)
        got = routes(result)
        why = {row["title"]: row["route"]["why"] for row in result["items"]}
        # "Never sent here" holds against a pin and against local state: the owner has to resolve the contradiction.
        self.assertEqual(got["Pinned rebuild"], ("unroutable", None))
        self.assertIn("pinned to laptop-b", why["Pinned rebuild"])
        self.assertIn("refuses data work", why["Pinned rebuild"])
        self.assertEqual(got["Stateful rebuild"], ("unroutable", None))
        self.assertIn("refuses data work", why["Stateful rebuild"])
        # An explicit host on the item is the one deliberate override, and it is said out loud.
        self.assertEqual(got["Forced rebuild"], ("start", "laptop-b"))
        self.assertTrue(any("Forced rebuild" in warning and "refuses data work" in warning for warning in result["warnings"]))
        # Publishing work that exists only on that host cannot be done anywhere else.
        self.assertEqual(got["Publish 3 local commits"], ("steward", "laptop-b"))
        self.assertTrue(any("Publish 3 local commits" in warning and "refuses data work" in warning for warning in result["warnings"]))
        # Work the host does not refuse still follows the pin.
        self.assertEqual(got["Pinned search"], ("start", "laptop-b"))
        # One warning per overridden refusal, not a second one about a better host.
        self.assertEqual(len([warning for warning in result["warnings"] if "Forced rebuild" in warning]), 1)

    def test_a_host_cannot_both_prefer_and_refuse_a_workload(self):
        both = config()
        both["hosts"]["laptop-b"]["prefers"] = ["api", "data"]
        both["hosts"]["laptop-b"]["refuses"] = ["data"]
        with self.assertRaisesRegex(MWP.InputError, "laptop-b.*both prefers and refuses.*data"):
            MWP.rank(inventory([item("AMech", "Rebuild", "campaign", workload="data")]), both)

    def test_every_mech_in_scope_is_listed_even_with_nothing_to_do(self):
        result = MWP.rank(
            inventory([item("AMech", "Add records", "add_records")], mechs={"AMech": {}, "ZMech": {"sessions": {}}}),
            config(),
        )
        self.assertEqual([row["mech"] for row in result["mechs"]], ["AMech", "ZMech"])
        text = MWP.render(result)
        self.assertIn("| ZMech |", text)
        self.assertIn("no known work", text)

    def test_ranking_is_deterministic(self):
        work = [item("M%d" % n, "Add records %d" % n, "add_records", workload="api") for n in (3, 1, 2)]
        first = MWP.rank(inventory(work), config())
        second = MWP.rank(inventory(list(reversed(work))), config())
        self.assertEqual(json.dumps(first, sort_keys=True), json.dumps(second, sort_keys=True))

    def test_table_cells_escape_pipes_and_newlines(self):
        result = MWP.rank(inventory([item("AMech", "Fix a|b\nsecond line", "repair_prs")]), config())
        text = MWP.render(result)
        self.assertIn("Fix a\\|b second line", text)


class ValidationTests(unittest.TestCase):
    def test_bad_values_name_the_allowed_ones(self):
        for field, value in (("workload", "gpu"), ("kind", "party"), ("consequence", "P9"), ("readiness", "soon")):
            raw = item("AMech", "Thing", "campaign")
            raw[field] = value
            with self.assertRaises(MWP.InputError) as caught:
                MWP.normalize_item(raw, "overlay", {})
            self.assertIn(field, str(caught.exception))
            self.assertIn(value, str(caught.exception))

    def test_blocked_item_needs_its_reason_and_items_need_a_mech_and_title(self):
        with self.assertRaises(MWP.InputError):
            MWP.normalize_item(item("AMech", "Thing", "campaign", readiness="blocked"), "overlay", {})
        with self.assertRaises(MWP.InputError):
            MWP.normalize_item({"title": "Thing", "kind": "campaign"}, "overlay", {})
        with self.assertRaises(MWP.InputError):
            MWP.normalize_item({"mech": "AMech", "kind": "campaign"}, "overlay", {})

    def test_an_item_that_names_a_blocker_is_blocked_and_cannot_also_say_ready(self):
        named = MWP.normalize_item(item("AMech", "Thing", "campaign", blocked_by="waiting for the schema release"), "overlay", {})
        self.assertEqual((named["readiness"], named["blocked_by"]), ("blocked", "waiting for the schema release"))
        result = MWP.rank(inventory([item("AMech", "Thing", "campaign", blocked_by="waiting for the schema release")]), config())
        self.assertEqual(routes(result)["Thing"], ("blocked", None))
        self.assertEqual([facts["starts"] for facts in result["hosts"].values()], [0, 0])
        with self.assertRaises(MWP.InputError) as caught:
            MWP.normalize_item(item("AMech", "Thing", "campaign", readiness="ready", blocked_by="x"), "overlay", {})
        self.assertIn("blocked_by", str(caught.exception))
        # A blocker written on work that is running or with the owner is a note, not a change of state.
        running = MWP.normalize_item(
            item("AMech", "Thing", "in_flight", readiness="in_progress", running_on="laptop-a", blocked_by="slow"), "overlay", {}
        )
        self.assertEqual(running["readiness"], "in_progress")

    def test_config_values_of_the_wrong_shape_are_input_errors_not_crashes(self):
        broken = (
            ("thresholds", config(thresholds=[100, 20])),
            ("thresholds", config(thresholds={"issue_triage_p2": "many"})),
            ("held_mechs", config(held_mechs="DetachedMech")),
            ("held_mechs", config(held_mechs=["AMech", None])),
            ("mechs", config(mechs="FooMech")),
            ("derive_discovery", config(derive_discovery=1)),
        )
        for word, bad in broken:
            with self.assertRaises(MWP.InputError, msg=word) as caught:
                MWP.rank(inventory([]), bad)
            self.assertIn(word, str(caught.exception))
        fine = config(thresholds=None, held_mechs=None, mechs=None, derive_discovery=None, mech_profiles=None, kind_workload=None)
        self.assertEqual(MWP.rank(inventory([]), fine)["items"], [])

    def test_a_pin_that_is_not_a_host_name_is_an_input_error_not_a_crash(self):
        for bad in (["laptop-a"], {"laptop-a": True}, 3, True):
            with self.assertRaises(MWP.InputError, msg=bad) as caught:
                MWP.rank(inventory([]), config(mech_profiles={"AMech": {"host": bad}}))
            self.assertIn("mech_profiles.AMech.host", str(caught.exception))

    def test_config_must_name_hosts_with_known_workloads(self):
        with self.assertRaises(MWP.InputError):
            MWP.rank(inventory([]), {"schema_version": 1, "hosts": {}})
        with self.assertRaises(MWP.InputError):
            MWP.rank(inventory([]), {"schema_version": 1, "hosts": {"laptop-a": {"prefers": ["gpu"]}}})
        with self.assertRaises(MWP.InputError):
            MWP.rank(inventory([]), config(mech_profiles={"AMech": {"host": "laptop-z"}}))

    def test_a_misspelled_config_key_is_an_error_not_a_silently_ignored_limit(self):
        # A hold or a limit that is spelled wrong would otherwise vanish and work would be routed past it.
        broken = (
            config(held_mech=["AMech"]),
            config(hosts={"laptop-a": {"prefers": ["api"], "max_session": 2}}),
            config(mech_profiles={"AMech": {"hosts": "laptop-a"}}),
        )
        for bad, word in zip(broken, ("held_mech", "max_session", "hosts")):
            with self.assertRaises(MWP.InputError) as caught:
                MWP.rank(inventory([]), bad)
            self.assertIn(word, str(caught.exception))

    def test_config_keys_starting_with_an_underscore_are_comments(self):
        annotated = config(_note="limits proposed, not yet agreed")
        annotated["hosts"]["laptop-a"]["_why"] = "large disk"
        self.assertEqual(MWP.rank(inventory([]), annotated)["items"], [])


class CliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)

    def call(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = MWP.main([str(arg) for arg in argv])
        return code, out.getvalue(), err.getvalue()

    def write(self, name, payload):
        path = self.tmp / name
        path.write_text(json.dumps(payload))
        return path

    def test_rank_writes_private_report_json_and_items(self):
        issues = {"SampleMech": {"repo": "example-org/SampleMech", "open_issues": 2, "open_prs": 1, "prs": [pull(1)]}}
        run = RunDir(self, sessions=[session("laptop-a", "SampleMech", "Working")], issues=issues, resources=RESOURCES).path
        code, out, err = self.call("rank", "--config", self.write("config.json", config()), "--run", run)
        self.assertEqual((code, err), (0, ""))
        target = run / "priority"
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
        for name in ("PRIORITY.md", "priority.json", "items.json"):
            self.assertEqual(stat.S_IMODE((target / name).stat().st_mode), 0o600, name)
        text = (target / "PRIORITY.md").read_text()
        for heading in ("## Hosts", "## Decisions for the owner", "## Start now", "## Per Mech", "## Warnings"):
            self.assertIn(heading, text)
        self.assertIn(str(target / "PRIORITY.md"), out)
        saved = json.loads((target / "priority.json").read_text())
        self.assertEqual(saved["schema_version"], 1)
        got = routes(saved)
        self.assertEqual(got["Review 1 green pull request for merge"], ("steward", "laptop-b"))
        self.assertEqual(got["Add evidence-backed records (discovery)"], ("next", None))  # the Mech is busy

    def test_an_existing_output_directory_keeps_its_mode_and_the_files_in_it_are_private(self):
        run = RunDir(self, sessions=[], issues={}, resources=RESOURCES).path
        shared = self.tmp / "shared"
        shared.mkdir()
        shared.chmod(0o755)
        code, out, err = self.call("rank", "--config", self.write("config.json", config()), "--run", run, "--out", shared)
        self.assertEqual((code, err), (0, ""))
        # The script does not change a directory it did not create; what it writes there is still 0600.
        self.assertEqual(stat.S_IMODE(shared.stat().st_mode), 0o755)
        for name in ("PRIORITY.md", "priority.json", "items.json"):
            self.assertEqual(stat.S_IMODE((shared / name).stat().st_mode), 0o600, name)
        self.assertIn("other accounts can list", out)
        self.assertIn(str(shared), out)

    def test_derive_checks_the_config_like_rank_does(self):
        run = RunDir(self, sessions=[], issues={}, resources=RESOURCES).path
        bad = self.write("bad.json", config(thresholds=[100, 20]))
        code, _, err = self.call("derive", "--run", run, "--config", bad, "--out", self.tmp / "items.json")
        self.assertEqual(code, 2)
        self.assertIn("thresholds", err)
        self.assertFalse((self.tmp / "items.json").exists())

    def test_rank_refuses_an_items_file_of_the_wrong_shape_instead_of_crashing(self):
        issues = {"SampleMech": {"repo": "example-org/SampleMech", "open_issues": 2, "open_prs": 0, "prs": []}}
        run = RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path
        cfg = self.write("config.json", config())
        items = self.tmp / "items.json"
        self.assertEqual(self.call("derive", "--config", cfg, "--run", run, "--out", items)[0], 0)
        self.assertEqual(self.call("rank", "--config", cfg, "--items", items, "--out", self.tmp / "a")[0], 0)
        # The plan written beside items.json also has an items list, and is not an items file.
        code, _, err = self.call("rank", "--config", cfg, "--items", self.tmp / "a/priority.json", "--out", self.tmp / "b")
        self.assertEqual(code, 2)
        self.assertIn("priority.json", err)
        self.assertIn("items.json", err)
        self.assertFalse((self.tmp / "b").exists())
        good = json.loads(items.read_text())
        host = sorted(good["hosts"])[0]
        cases = [
            ("hosts", lambda d: d.__setitem__("hosts", [])),
            ("mechs", lambda d: d.__setitem__("mechs", ["SampleMech"])),
            ("sources", lambda d: d.__setitem__("sources", "run")),
            ("coverage", lambda d: d.__setitem__("coverage", ["ok"])),
            ("notes", lambda d: d.__setitem__("notes", "one note")),
            ("hosts.%s" % host, lambda d: d["hosts"].__setitem__(host, "up")),
            ("reachable", lambda d: d["hosts"][host].__setitem__("reachable", "yes")),
            ("sessions", lambda d: d["hosts"][host].__setitem__("sessions", "three")),
            ("disk_free_gib", lambda d: d["hosts"][host].__setitem__("disk_free_gib", "400")),
            ("mechs.SampleMech", lambda d: d["mechs"].__setitem__("SampleMech", [])),
            ("mechs.SampleMech.sessions", lambda d: d["mechs"]["SampleMech"].__setitem__("sessions", {host: {"idle": "one"}})),
        ]
        for word, change in cases:
            broken = json.loads(json.dumps(good))
            change(broken)
            code, _, err = self.call("rank", "--config", cfg, "--items", self.write("broken.json", broken), "--out", self.tmp / "c")
            self.assertEqual(code, 2, word)
            self.assertIn(word, err)
            self.assertFalse((self.tmp / "c").exists(), word)
        # A key that is absent or null is "not known", as it is everywhere else.
        sparse = json.loads(json.dumps(good))
        sparse["mechs"], sparse["sources"], sparse["notes"] = None, None, None
        del sparse["coverage"]
        self.assertEqual(self.call("rank", "--config", cfg, "--items", self.write("sparse.json", sparse), "--out", self.tmp / "d")[0], 0)

    def test_a_null_mech_entry_in_an_items_file_is_not_known_not_a_crash(self):
        issues = {"SampleMech": {"repo": "example-org/SampleMech", "open_issues": 2, "open_prs": 0, "prs": []}}
        run = RunDir(self, sessions=[session("laptop-a", "SampleMech", "idle")], issues=issues, resources=RESOURCES).path
        cfg = self.write("config.json", config())
        items = self.tmp / "items.json"
        self.assertEqual(self.call("derive", "--config", cfg, "--run", run, "--out", items)[0], 0)
        sparse = json.loads(items.read_text())
        sparse["mechs"]["SampleMech"] = None
        code, _, err = self.call("rank", "--config", cfg, "--items", self.write("sparse.json", sparse), "--out", self.tmp / "out")
        self.assertEqual((code, err), (0, ""))
        saved = json.loads((self.tmp / "out/priority.json").read_text())
        self.assertIn("SampleMech", {row["mech"] for row in saved["items"]})

    def test_derive_then_rank_from_the_saved_items_gives_the_same_plan(self):
        issues = {"SampleMech": {"repo": "example-org/SampleMech", "open_issues": 2, "open_prs": 0, "prs": []}}
        run = RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path
        cfg = self.write("config.json", config())
        items = self.tmp / "items.json"
        self.assertEqual(self.call("derive", "--config", cfg, "--run", run, "--out", items)[0], 0)
        self.assertEqual(self.call("rank", "--config", cfg, "--items", items, "--out", self.tmp / "a")[0], 0)
        self.assertEqual(self.call("rank", "--config", cfg, "--run", run, "--out", self.tmp / "b")[0], 0)
        first = json.loads((self.tmp / "a/priority.json").read_text())
        second = json.loads((self.tmp / "b/priority.json").read_text())
        self.assertEqual(first["items"], second["items"])

    def test_saved_items_follow_a_changed_workload_default_but_keep_an_explicit_one(self):
        issues = {"IndexMech": {"repo": "example-org/IndexMech", "open_issues": 0, "open_prs": 1, "prs": [pull(1)]}}
        run = RunDir(self, sessions=[], issues=issues, resources=RESOURCES).path
        overlay = self.write("overlay.json", {"items": [
            item("IndexMech", "Rebuild the index", "campaign"),
            item("IndexMech", "Fetch source papers", "campaign", workload="api"),
        ]})
        first = self.write("first.json", config(mech_profiles={"IndexMech": {"workload": "data", "max_active": 3}}))
        items = self.tmp / "items.json"
        self.assertEqual(self.call("derive", "--config", first, "--run", run, "--overlay", overlay, "--out", items)[0], 0)
        second = self.write("second.json", config(
            mech_profiles={"IndexMech": {"workload": "compute", "max_active": 3}}, kind_workload={"merge_ready": "compute"},
        ))
        self.assertEqual(self.call("rank", "--config", second, "--items", items, "--out", self.tmp / "again")[0], 0)
        saved = json.loads((self.tmp / "again/priority.json").read_text())
        workloads = {row["title"]: row["workload"] for row in saved["items"]}
        self.assertEqual(workloads["Rebuild the index"], "compute")  # followed the changed profile
        self.assertEqual(workloads["Review 1 green pull request for merge"], "compute")  # followed kind_workload
        self.assertEqual(workloads["Fetch source papers"], "api")  # written on the item: kept

    def test_replay_ranks_a_stale_snapshot_as_it_was_and_says_so(self):
        hosts = [host_row("laptop-a", 2, stale=True), host_row("laptop-b", 1, stale=True)]
        run = RunDir(self, sessions=[], issues={}, resources=RESOURCES, host_rows=hosts).path
        overlay = self.write("overlay.json", {"items": [item("AMech", "Literature search", "add_records", workload="api")]})
        cfg = self.write("config.json", config())
        self.assertEqual(self.call("rank", "--config", cfg, "--run", run, "--overlay", overlay, "--out", self.tmp / "live")[0], 0)
        live = json.loads((self.tmp / "live/priority.json").read_text())
        self.assertEqual(routes(live)["Literature search"][0], "wait")
        self.assertEqual(self.call("rank", "--config", cfg, "--run", run, "--overlay", overlay, "--replay", "--out", self.tmp / "replay")[0], 0)
        replay = json.loads((self.tmp / "replay/priority.json").read_text())
        self.assertEqual(routes(replay)["Literature search"], ("start", "laptop-b"))
        self.assertIn("Replay", (self.tmp / "replay/PRIORITY.md").read_text())

    def test_input_errors_exit_2_without_writing_a_plan(self):
        run = RunDir(self, sessions=[], issues={}, resources=RESOURCES).path
        overlay = self.write("overlay.json", {"schema_version": 1, "items": [item("AMech", "Thing", "campaign", workload="gpu")]})
        code, _, err = self.call("rank", "--config", self.write("config.json", config()), "--run", run, "--overlay", overlay)
        self.assertEqual(code, 2)
        self.assertIn("gpu", err)
        self.assertFalse((run / "priority").exists())
        code, _, err = self.call("rank", "--config", self.tmp / "absent.json", "--run", run)
        self.assertEqual(code, 2)
        self.assertIn("absent.json", err)
        code, _, err = self.call("rank", "--config", self.write("config2.json", config()), "--run", self.tmp / "no-such-run")
        self.assertEqual(code, 2)
        self.assertIn("no-such-run", err)


class WrongShapeTests(unittest.TestCase):
    """One wrong value at a time, in every input document: a plan or a message, never a traceback."""

    REPLACEMENTS = (None, 3, True, "text", [], {})

    def documents(self):
        cfg = config(
            held_mechs=["DetachedMech"],
            mechs=["SampleMech"],
            mech_profiles={"IndexMech": {"workload": "data", "host": "laptop-a", "max_active": 1}},
            max_active_per_mech=1,
            thresholds={"issue_triage_p2": 100, "pr_backlog_blocks_discovery": 20},
            kind_workload={"issue_triage": "light"},
            derive_discovery=True,
        )
        cfg["hosts"]["laptop-a"].update(max_load_per_cpu=1.5, steward_sessions=1)
        cfg["hosts"]["laptop-b"]["refuses"] = ["data"]
        working = session("laptop-a", "SampleMech", "Working", stream="causal")
        working.update(flags=[], stale_cached=False)
        sessions = {
            "schema_version": 1,
            "generated_at": "2026-01-15T12:00:00Z",
            "mode": "live",
            "hosts": [host_row("laptop-a", 2), host_row("laptop-b", 1)],
            "sessions": [working, session("laptop-b", "IndexMech", "idle"), session("laptop-b", "OtherMech", "APPROVAL", human="keystroke")],
        }
        issues = {
            "SampleMech": {
                "repo": "example-org/SampleMech", "open_prs": 3, "open_issues": 12,
                "prs": [pull(1), pull(2, draft=True, checks="FAILURE", mergeable="CONFLICTING", review="CHANGES_REQUESTED"), pull(3, checks=None, mergeable="UNKNOWN")],
            },
            "IndexMech": {"repo": "example-org/IndexMech", "open_prs": 0, "open_issues": 0, "prs": []},
            "BrokenMech": {"error": "query failed"},
        }
        overlay = {
            "schema_version": 1,
            "items": [
                item("IndexMech", "Rebuild the example index", "campaign", workload="data", consequence="P1", state_host="laptop-a"),
                item("SampleMech", "Publish local example commits", "protect_work", state_host="laptop-b"),
            ],
            "adjust": [{"mech": "SampleMech", "kind": "issue_triage", "set": {"consequence": "P2"}, "reason": "example"}],
            "drop": [{"mech": "IndexMech", "kind": "add_records", "reason": "example"}],
            "notes": ["example note"],
        }
        cycle = {
            "schema_version": 1, "valid": True, "read_at": "2026-01-15T11:59:00Z", "gated_only": ["samplemech", "indexmech"],
            "mechs": {
                "SampleMech": {"gated": True, "blocked": False, "discovery": True, "routing": "discovery allowed"},
                "IndexMech": {"gated": True, "blocked": True, "discovery": False, "routing": "blocked: no_row"},
                "OtherMech": {"gated": False, "blocked": False, "discovery": False, "routing": "excluded (config)"},
            },
        }
        return {"config": cfg, "sessions": sessions, "issues": issues, "resources": RESOURCES, "overlay": overlay, "cycle": cycle}

    @staticmethod
    def paths(value, path=()):
        yield path
        if isinstance(value, dict):
            for key in value:
                yield from WrongShapeTests.paths(value[key], path + (key,))
        elif isinstance(value, list):
            for index, inner in enumerate(value):
                yield from WrongShapeTests.paths(inner, path + (index,))

    @staticmethod
    def replaced(doc, path, new):
        if not path:
            return new
        doc = json.loads(json.dumps(doc))
        target = doc
        for step in path[:-1]:
            target = target[step]
        target[path[-1]] = new
        return doc

    def test_no_single_wrong_value_in_any_input_ends_in_a_traceback(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        tmp = Path(temp.name)
        run = tmp / "run"
        run.mkdir()
        files = {
            "config": tmp / "config.json", "overlay": tmp / "overlay.json", "items": tmp / "items.json",
            "sessions": run / "sessions.json", "issues": run / "issues.json", "resources": run / "resources.json",
            "cycle": run / "cycle_status.json",
        }
        base = self.documents()
        for name, doc in base.items():
            files[name].write_text(json.dumps(doc))
        base["items"] = MWP.derive(run, base["overlay"], base["config"])
        files["items"].write_text(json.dumps(base["items"]))
        from_run = ["rank", "--config", str(files["config"]), "--run", str(run), "--overlay", str(files["overlay"]), "--out", str(tmp / "out")]
        from_items = ["rank", "--config", str(files["config"]), "--items", str(files["items"]), "--out", str(tmp / "out")]
        tried = 0
        for name, doc in base.items():
            commands = [from_items] if name == "items" else [from_run, from_items] if name == "config" else [from_run]
            for path in self.paths(doc):
                old = doc
                for step in path:
                    old = old[step]
                for new in self.REPLACEMENTS:
                    if type(new) is type(old) and new == old:
                        continue
                    files[name].write_text(json.dumps(self.replaced(doc, path, new)))
                    tried += 1
                    for argv in commands:
                        where = "%s %s = %s (%s)" % (name, ".".join(str(step) for step in path) or "(root)", json.dumps(new), argv[3])
                        try:
                            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                                code = MWP.main(argv)
                        except Exception as error:  # the point of the test: nothing but an exit code leaves main
                            self.fail("%s raised %s: %s" % (where, type(error).__name__, error))
                        self.assertIn(code, (0, 2), where)
            files[name].write_text(json.dumps(doc))
        self.assertGreater(tried, 1500)


class ExampleTests(unittest.TestCase):
    """The shipped examples must rank cleanly against a run made by the current fleet-ops."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        ops = load("fleet_ops", ROOT / ".agents/skills/fleet-ops/scripts/fleet_ops.py")
        ops_config = json.loads((EXAMPLES / "fleet-ops.json").read_text())
        ops_config["fleet_status_config"] = str(EXAMPLES / "fleet-hosts.json")
        (self.tmp / "fleet-ops.json").write_text(json.dumps(ops_config))
        self.run_dir = self.tmp / "run"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = ops.main(
                [
                    "--config", str(self.tmp / "fleet-ops.json"), "observe",
                    "--snapshot", str(EXAMPLES / "fleet-snapshot.json"),
                    "--resources-json", str(EXAMPLES / "fleet-ops-resources.json"),
                    "--issues-json", str(EXAMPLES / "fleet-ops-issues.json"),
                    "--out", str(self.run_dir),
                ]
            )
        self.assertEqual(code, 0)

    def test_derive_reads_the_run_directory_fleet_ops_writes(self):
        # The example is a fixed snapshot, which fleet-ops marks stale: live, it closes every host.
        live = MWP.derive(self.run_dir, None, {})
        self.assertIsNone(live["hosts"]["laptop-a"]["reachable"])
        inv = MWP.derive(self.run_dir, None, {}, replay=True)
        self.assertEqual(inv["coverage"], {"sessions": "ok", "issues": "ok", "resources": "ok"})
        self.assertEqual(inv["hosts"]["laptop-a"]["disk_free_gib"], 31.0)
        self.assertEqual(inv["hosts"]["laptop-a"]["sessions"], 3)
        self.assertIsNone(inv["hosts"]["laptop-b"]["disk_free_gib"])  # the example probe for laptop-b is empty
        self.assertEqual(inv["mechs"]["SampleMech"]["sessions"], {"laptop-a": {"working": 1}, "laptop-b": {"prompt": 1}})
        self.assertEqual(one(inv, "SampleMech", "answer_prompt")["running_on"], "laptop-b")
        self.assertEqual(one(inv, "SampleMech", "in_flight")["running_on"], "laptop-a")
        self.assertIn("1 green", one(inv, "SampleMech", "merge_ready")["title"])
        self.assertIn("3 of 30", one(inv, "SampleMech", "merge_ready")["evidence"])

    def test_the_gate_fleet_ops_writes_for_a_mech_it_holds_is_the_one_this_skill_reads_as_a_hold(self):
        ops = sys.modules["fleet_ops"]
        ops_config = ops.load_config(self.tmp / "fleet-ops.json")
        ops_config["held_mechs"] = ["OtherMech"]
        view = ops.build_cycle_view({"valid": False, "error": {"code": "example"}}, ops_config, ["OtherMech", "SampleMech"], {})
        self.assertIs(view["mechs"]["OtherMech"]["gated"], False)
        self.assertEqual(view["mechs"]["OtherMech"]["routing"], MWP.FLEET_OPS_HELD)
        (self.run_dir / "cycle_status.json").write_text(json.dumps(view))
        inv = MWP.derive(self.run_dir, None, {}, replay=True)
        self.assertEqual(inv["coverage"]["cycle"], "ok")
        self.assertIn("fleet-ops holds", one(inv, "OtherMech", "add_records")["blocked_by"])
        self.assertTrue(any("OtherMech" in note and "held_mechs" in note for note in inv["notes"]))

    def test_shipped_config_and_overlay_rank_without_input_errors(self):
        out = self.tmp / "priority"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            code = MWP.main(
                [
                    "rank", "--config", str(EXAMPLES / "mech-work-priority.json"),
                    "--run", str(self.run_dir),
                    "--overlay", str(EXAMPLES / "mech-work-priority-overlay.json"),
                    "--replay", "--out", str(out),
                ]
            )
        self.assertEqual((code, err.getvalue()), (0, ""))
        result = json.loads((out / "priority.json").read_text())
        got = routes(result)
        self.assertEqual(got["Search the literature for new example records"], ("start", "laptop-b"))
        # Publishing commits is steward work: it must not wait for a session slot or a busy Mech.
        self.assertEqual(got["Publish 12 commits that exist only on laptop-a"], ("steward", "laptop-a"))
        # laptop-a is below its floor for data work and laptop-b refuses it, so the rebuild waits.
        self.assertEqual(got["Rebuild the example evidence index"], ("wait","laptop-a"))
        self.assertFalse([warning for warning in result["warnings"] if "not a configured host" in warning])
        held = [row for row in result["items"] if row["route"]["action"] == "held"]
        self.assertTrue(held and all(row["mech"] == "DetachedMech" for row in held))
        owner = [row["title"] for row in result["items"] if row["route"]["action"] == "owner"]
        self.assertEqual(len(owner), 1)
        self.assertIn("APPROVAL", owner[0])


if __name__ == "__main__":
    unittest.main()
