#!/usr/bin/env python3
"""Rank the next work for each Mech and route it to the Mac that suits it.

Purpose: turn one fleet-ops run directory plus an optional hand-written overlay
into one ordered work list, and name a host for every item that is ready, so
each machine gets the kind of work it is good at.

Inputs:
  --run DIR       a fleet-ops run directory (sessions.json, issues.json,
                  resources.json); a missing file is reported as unknown.
                  cycle_status.json is read when the run has one
  --items FILE    an items file written earlier by `derive`, instead of --run
  --overlay FILE  judgement the run cannot show: extra items, adjustments to
                  derived items, and derived items to drop
  --config FILE   hosts with their preferred workloads and limits, held Mechs
                  and per-Mech profiles

Outputs (`rank`): PRIORITY.md, priority.json and items.json in a private
directory (0700, files 0600), by default <run>/priority/.
Outputs (`derive`): the items file alone.

The script reads its inputs and writes those files. It starts no session,
sends no input to any session and calls no network service.
Standard library only; runs on Python 3.9.
"""
import argparse
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

SCHEMA_VERSION = 1
CONSEQUENCES = ("P0", "P1", "P2", "P3", "unranked")
READINESS = ("ready", "in_progress", "needs_owner", "blocked")
WORKLOADS = ("compute", "data", "api", "light", "unclassified")

# The ladder. Within one consequence level, a kind listed earlier goes first.
# Each entry: kind, default consequence, default workload (None = no default).
LADDER = (
    ("answer_prompt", "P1", "light"),  # a session is waiting for a person
    ("protect_work", "P1", None),  # work that exists in one place only
    ("stalled_goal", "P2", None),  # a paused, stalled or usage-limited goal
    ("in_flight", "P2", None),  # work a session is doing now
    ("resolve_findings", "P2", "light"),  # review findings on an open change
    ("merge_ready", "P2", "light"),  # green pull requests awaiting review
    ("repair_prs", "P2", "light"),  # failing checks and conflicts
    ("campaign", "P2", None),  # a planned multi-session goal, not started
    ("classify_drafts", "P3", "light"),  # green drafts: undraft or close
    ("issue_triage", "P3", "api"),  # open issues to triage
    ("add_records", "P3", "api"),  # discovery of new records
    ("maintenance", "P3", "light"),  # hygiene and cleanup
    ("other", "unranked", None),
)
KINDS = tuple(entry[0] for entry in LADDER)
KIND_RUNG = {entry[0]: index for index, entry in enumerate(LADDER)}
KIND_CONSEQUENCE = {entry[0]: entry[1] for entry in LADDER}
KIND_WORKLOAD = {entry[0]: entry[2] for entry in LADDER}

# A stream is ready work that needs a session of its own on the Mech's working
# branch. Streams share the Mech's limit (max_active): finish what is running
# before starting more. Every other ready kind is steward work (review, repair,
# triage, publishing commits, cleanup): one steward session per host works
# through that queue in order, so those items take no session each.
STREAM_KINDS = frozenset(("campaign", "add_records", "other"))
# Kinds that are the Mech's own subject matter: a Mech profile's workload
# applies to them. Pull-request and issue housekeeping keeps its own class.
PROFILE_WORKLOAD_KINDS = frozenset(("in_flight", "campaign", "add_records", "protect_work", "stalled_goal", "other"))

# Owner items that derive makes from a session row: the session still holds the Mech's stream.
SESSION_OWNER_KINDS = frozenset(("answer_prompt", "stalled_goal"))

PROMPT_WORDS = ("APPROVAL", "QUESTION", "SIGN-IN", "TRUST-PROMPT", "UPDATE-PROMPT")
# Session states in which a person is being waited for, and states that could not be read.
WAITING_STATES = ("prompt", "message", "draft")
UNREAD_STATES = ("unknown", "cached")
SESSION_STATES = ("working",) + WAITING_STATES + ("stalled", "idle") + UNREAD_STATES
DEFAULT_THRESHOLDS = {
    # An issue queue this long is a P2 triage item; shorter queues are P3.
    "issue_triage_p2": 100,
    # At or above this many open pull requests, discovery waits for the queue.
    "pr_backlog_blocks_discovery": 20,
}
ITEM_FIELDS = (
    "mech", "title", "kind", "consequence", "readiness", "workload",
    "state_host", "running_on", "host", "blocked_by", "evidence", "weight",
)
# Written by this script into items.json and accepted back from it.
INTERNAL_FIELDS = frozenset(("source", "id", "route", "reason", "workload_from"))
RULE_KEYS = ("mech", "kind", "title_contains", "reason")
ADJUSTABLE = ("title", "consequence", "readiness", "workload", "state_host", "host", "blocked_by", "evidence", "weight")
ACTIONS = ("owner", "start", "steward", "wait", "running", "next", "blocked", "held", "unroutable")
CONFIG_KEYS = (
    "schema_version", "hosts", "held_mechs", "mech_profiles", "kind_workload",
    "max_active_per_mech", "thresholds", "derive_discovery", "mechs",
)
HOST_KEYS = (
    "prefers", "refuses", "takes_slack", "max_sessions", "steward_sessions",
    "min_free_gib", "min_free_gib_by_workload", "max_load_per_cpu",
)
PROFILE_KEYS = ("workload", "host", "max_active")


class InputError(Exception):
    """A config, overlay, items file or run directory this script cannot use."""


# ---------------------------------------------------------------- reading


def read_json(path, what):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        raise InputError("%s not found: %s" % (what, path))
    except (OSError, ValueError) as error:
        raise InputError("%s is not readable JSON: %s (%s)" % (what, path, error))


def read_run_file(run_dir, name):
    """Return (data, state). A missing or broken file is 'missing' or 'unreadable', never empty."""
    path = Path(run_dir) / name
    if not path.is_file():
        return None, "missing"
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle), "ok"
    except (OSError, ValueError):
        return None, "unreadable"


def plural(count, singular, many=None):
    return "%d %s" % (count, singular if count == 1 else (many or singular + "s"))


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def listed(words):
    words = list(words)
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


# ---------------------------------------------------------------- items


def classify_session(row):
    """Read one session row's state: prompt, message, draft, stalled, working, idle or unknown.

    The first three mean a person is being waited for, and use the same signals
    as fleet-ops: a keystroke prompt, a question the agent asked in text, and
    unsent text in the composer. They win over everything else on the screen,
    because input sent to such a session answers the prompt or joins the draft.
    A paused or usage-limited goal is not working even if a timer still shows.
    """
    status = str(row.get("status") or "")
    kind = row.get("human_block_kind")
    flags = row.get("flags")
    flags = {flag for flag in flags if isinstance(flag, str)} if isinstance(flags, (list, tuple)) else set()
    if status.startswith(PROMPT_WORDS) or kind in ("keystroke", "prompt") or "subagent-approval" in flags:
        return "prompt"
    if kind == "agent_message" or "agent-message" in flags or str(row.get("agent_message") or "").strip():
        return "message"
    if kind in ("draft", "pasted_prompt") or row.get("is_pasted_prompt") or flags & {"draft", "pasted-prompt"}:
        return "draft"
    lower = status.lower()
    if "stalled" in lower or "paused" in lower or "usage limit" in lower:
        return "stalled"
    if "working" in lower or "pursuing" in lower:
        return "working"
    if "idle" in lower or "achieved" in lower:
        return "idle"
    return "unknown"


def profile_for(profiles, mech):
    wanted = str(mech).lower()
    for name, profile in (profiles or {}).items():
        if str(name).lower() == wanted and isinstance(profile, dict):
            return profile
    return {}


def check_kind_workload(kind_workload):
    if not isinstance(kind_workload, dict) or any(k not in KINDS or v not in WORKLOADS for k, v in kind_workload.items()):
        raise InputError("config kind_workload must map kinds (%s) to workloads (%s)" % (", ".join(KINDS), ", ".join(WORKLOADS)))
    return kind_workload


def normalize_item(raw, source, profiles, kind_workload=None):
    """Validate one item and fill its defaults. Raises InputError naming the bad field."""
    if not isinstance(raw, dict):
        raise InputError("an item must be an object, got %r" % (raw,))
    unknown = sorted(set(raw) - set(ITEM_FIELDS) - INTERNAL_FIELDS)
    if unknown:
        raise InputError("item has unknown field(s) %s; allowed: %s" % (", ".join(unknown), ", ".join(ITEM_FIELDS)))
    mech = str(raw.get("mech") or "").strip()
    title = str(raw.get("title") or "").strip()
    if not mech:
        raise InputError("item needs a mech: %r" % (raw,))
    if not title:
        raise InputError("item for %s needs a title" % mech)
    kind = raw.get("kind")
    if kind not in KINDS:
        raise InputError("item '%s' (%s): kind %r is not one of %s" % (title, mech, kind, ", ".join(KINDS)))
    consequence = raw.get("consequence") or KIND_CONSEQUENCE[kind]
    if consequence not in CONSEQUENCES:
        raise InputError(
            "item '%s' (%s): consequence %r is not one of %s" % (title, mech, consequence, ", ".join(CONSEQUENCES))
        )
    readiness = raw.get("readiness") or "ready"
    if readiness not in READINESS:
        raise InputError("item '%s' (%s): readiness %r is not one of %s" % (title, mech, readiness, ", ".join(READINESS)))
    workload = raw.get("workload")
    # A workload filled from a default is resolved again when a saved items file
    # is ranked under another config; one written on the item is kept.
    defaulted = not workload or raw.get("workload_from") == "default"
    if defaulted:
        # The Mech's own subject matter follows the Mech; housekeeping follows its kind.
        profile_workload = profile_for(profiles, mech).get("workload") if kind in PROFILE_WORKLOAD_KINDS else None
        workload = profile_workload or (kind_workload or {}).get(kind) or KIND_WORKLOAD[kind] or "unclassified"
    if workload not in WORKLOADS:
        raise InputError("item '%s' (%s): workload %r is not one of %s" % (title, mech, workload, ", ".join(WORKLOADS)))
    blocked_by = str(raw.get("blocked_by") or "").strip() or None
    if blocked_by and readiness == "ready":
        # Something stands in the way, so the work is not ready: route nothing past a named blocker.
        if raw.get("readiness"):
            raise InputError(
                "item '%s' (%s) says ready and names a blocker in blocked_by: set readiness to blocked or remove blocked_by"
                % (title, mech)
            )
        readiness = "blocked"
    if readiness == "blocked" and not blocked_by:
        raise InputError("item '%s' (%s) is blocked: say what blocks it in blocked_by" % (title, mech))
    weight = raw.get("weight")
    if weight is not None and number(weight) is None:
        raise InputError("item '%s' (%s): weight must be a number (how much work it holds)" % (title, mech))
    item = {
        "mech": mech,
        "title": title,
        "kind": kind,
        "consequence": consequence,
        "readiness": readiness,
        "workload": workload,
        "workload_from": "default" if defaulted else "item",
        "state_host": raw.get("state_host") or None,
        "running_on": raw.get("running_on") or None,
        "host": raw.get("host") or None,
        "blocked_by": blocked_by,
        "evidence": str(raw.get("evidence") or "").strip() or None,
        "weight": weight or 0,
        "source": raw.get("source") or source,
    }
    for field in ("state_host", "running_on", "host"):
        if item[field] is not None and not isinstance(item[field], str):
            raise InputError("item '%s' (%s): %s must be a host key" % (title, mech, field))
    return item


def canonical(names, mech):
    """Keep one spelling per Mech: the first one seen wins, matched without case."""
    key = str(mech).lower()
    if key not in names:
        names[key] = str(mech)
    return names[key]


def pr_numbers(rows, limit=5):
    shown_numbers = ", ".join("#%s" % row.get("number") for row in rows[:limit])
    return shown_numbers + (", ..." if len(rows) > limit else "")


def backlog_items(mech, entry, thresholds, derive_discovery, notes):
    """Items one Mech's pull-request and issue backlog implies."""
    items = []
    failed = not isinstance(entry, dict) or bool(entry.get("error"))
    # Not what fleet-ops writes: nothing in the entry is trusted, least of all as an empty queue.
    misshapen = not failed and entry.get("prs") is not None and not isinstance(entry["prs"], list)
    if failed or misshapen:
        notes.append(
            "%s: %s, so its pull requests and issues are unknown"
            % (mech, "the backlog query failed" if failed else "the pull requests in its backlog entry are not a list")
        )
        open_prs = open_issues = None
        rows = []
    else:
        open_prs, open_issues = number(entry.get("open_prs")), number(entry.get("open_issues"))
        rows = [row for row in (entry.get("prs") or []) if isinstance(row, dict)]
    scope = ""
    if open_prs is not None and open_prs > len(rows):
        scope = "; only %d of %d open pull requests were read" % (len(rows), open_prs)

    def is_green(row):
        return row.get("checks") == "SUCCESS" and row.get("mergeable") == "MERGEABLE"

    # A reviewer asked for changes: green checks do not make it ready, and it is not an idle draft.
    changes = [row for row in rows if row.get("review") == "CHANGES_REQUESTED"]
    ready = [row for row in rows if is_green(row) and not row.get("draft") and row not in changes]
    drafts = [row for row in rows if is_green(row) and row.get("draft") and row not in changes]
    # One pile per pull request. Changes requested wins over failing checks or a
    # conflict: whoever resolves the findings has to get the checks green anyway.
    failing = [row for row in rows if row.get("checks") in ("FAILURE", "ERROR") and row not in changes]
    conflicting = [row for row in rows if row.get("mergeable") == "CONFLICTING" and row not in failing and row not in changes]
    placed = {id(row) for pile in (ready, changes, drafts, failing, conflicting) for row in pile}
    leftover = [row for row in rows if id(row) not in placed]
    if leftover:
        # Not green, not failing, not conflicting: GitHub has not said yet, or no checks ran.
        notes.append(
            "%s: %s in no item (checks pending or not run, or mergeability not computed yet): %s"
            % (mech, plural(len(leftover), "open pull request is", "open pull requests are"), pr_numbers(leftover))
        )
    if ready:
        items.append(
            {
                "mech": mech,
                "kind": "merge_ready",
                "title": "Review %s for merge" % plural(len(ready), "green pull request"),
                "evidence": "issues.json: %s%s" % (pr_numbers(ready), scope),
                "weight": len(ready),
            }
        )
    if changes:
        items.append(
            {
                "mech": mech,
                "kind": "resolve_findings",
                "title": "Resolve review findings on %s (changes requested)" % plural(len(changes), "pull request"),
                "evidence": "issues.json: %s%s" % (pr_numbers(changes), scope),
                "weight": len(changes),
            }
        )
    if failing or conflicting:
        items.append(
            {
                "mech": mech,
                "kind": "repair_prs",
                "title": "Repair %s (%d with failing checks, %d conflicting)"
                % (plural(len(failing) + len(conflicting), "pull request"), len(failing), len(conflicting)),
                "evidence": "issues.json: %s%s" % (pr_numbers(failing + conflicting), scope),
                "weight": len(failing) + len(conflicting),
            }
        )
    if drafts:
        items.append(
            {
                "mech": mech,
                "kind": "classify_drafts",
                "title": "Classify %s (undraft or close)" % plural(len(drafts), "green draft"),
                "evidence": "issues.json: %s%s" % (pr_numbers(drafts), scope),
                "weight": len(drafts),
            }
        )
    if open_issues:
        items.append(
            {
                "mech": mech,
                "kind": "issue_triage",
                "title": "Triage %s" % plural(open_issues, "open issue"),
                "consequence": "P2" if open_issues >= thresholds["issue_triage_p2"] else "P3",
                "evidence": "issues.json: open_issues",
                "weight": open_issues,
            }
        )
    if derive_discovery:
        discovery = {
            "mech": mech,
            "kind": "add_records",
            "title": "Add evidence-backed records (discovery)",
            "evidence": "default work for a Mech whose review queue is short",
        }
        limit = thresholds["pr_backlog_blocks_discovery"]
        if open_prs is None:
            # Never start blind discovery on a queue nobody could read.
            discovery.update(readiness="blocked", blocked_by="pull request backlog unknown; read the queue first")
        elif open_prs >= limit:
            discovery.update(
                readiness="blocked",
                blocked_by="%d open pull requests (limit %d); shrink the review queue first" % (open_prs, limit),
            )
        items.append(discovery)
    return items, open_prs, open_issues, (None if failed else entry.get("repo"))


CYCLE_FILE = "cycle_status.json"
# What fleet-ops writes as the routing of a Mech its own config holds. It switches the gate off
# for that Mech (`gated: false`) because the hold already stops the Mech's work there.
FLEET_OPS_HELD = "held (config)"


def read_cycle_gates(run_dir):
    """The goal-cycle gates fleet-ops saved with the run, as (state, view).

    fleet-ops writes the file only while a goal-cycle export is active, so
    'missing' means no gate applies. 'unreadable' closes discovery for every Mech.
    """
    view, state = read_run_file(run_dir, CYCLE_FILE)
    if state == "ok" and not (isinstance(view, dict) and isinstance(view.get("mechs"), dict)):
        return "unreadable", None
    return state, view


def cycle_gate(view, mech):
    """One Mech's gate, looked up the way fleet-ops does. None when the gate leaves the Mech alone."""
    key = str(mech).casefold()
    for name, gate in view["mechs"].items():
        if isinstance(name, str) and name.casefold() == key and isinstance(gate, dict):
            return gate if gate.get("gated") else None
    gated_only = view.get("gated_only")
    if isinstance(gated_only, list) and key not in gated_only:
        return None
    # A Mech the export does not know is not assumed open.
    return {"blocked": True, "discovery": False, "routing": "no gate for this Mech in the run's goal-cycle export"}


def held_by_fleet_ops(view, mech):
    """True when the run's gate is off for this Mech because fleet-ops' own config holds it."""
    key = str(mech).casefold()
    for name, gate in view["mechs"].items():
        if isinstance(name, str) and name.casefold() == key and isinstance(gate, dict):
            return not gate.get("gated") and gate.get("routing") == FLEET_OPS_HELD
    return False


def discovery_pause(state, view, mech):
    """Why the run's goal-cycle gate keeps this Mech from discovery, or None when it does not."""
    if state == "missing":
        return None
    if state != "ok":
        return "the goal-cycle gate saved with the run (%s) could not be read" % CYCLE_FILE
    if held_by_fleet_ops(view, mech):
        return "fleet-ops holds this Mech in its own config, as the goal-cycle gate saved with the run records"
    gate = cycle_gate(view, mech)
    if gate is None or gate.get("discovery") is True:
        return None
    return "the goal-cycle gate saved with the run pauses discovery (%s)" % (str(gate.get("routing") or "").strip() or "no reason given")


def session_items(mech, host, state, row):
    label = str(row.get("stream_label") or row.get("agent") or "session")
    status = str(row.get("status") or "").strip() or "state unknown"
    running_on, host = host or None, host or "a host the run did not name"
    evidence = "sessions.json: status '%s' on %s" % (status, host)
    if state == "prompt":
        return {
            "mech": mech, "kind": "answer_prompt", "readiness": "needs_owner", "running_on": running_on,
            "title": "Answer the %s prompt in %s on %s" % (status, label, host), "evidence": evidence,
        }
    if state == "message":
        return {
            "mech": mech, "kind": "answer_prompt", "readiness": "needs_owner", "running_on": running_on,
            "title": "Reply to the agent's question in %s on %s" % (label, host),
            "evidence": evidence + ", with a question from the agent waiting",
        }
    if state == "draft":
        return {
            "mech": mech, "kind": "answer_prompt", "readiness": "needs_owner", "running_on": running_on,
            "title": "Send or clear the unsent text in the composer of %s on %s" % (label, host),
            "evidence": evidence + ", with unsent composer text (it may be a suggestion, not a draft)",
        }
    if state == "stalled":
        return {
            "mech": mech, "kind": "stalled_goal", "readiness": "needs_owner", "running_on": running_on,
            "title": "Decide whether to resume %s on %s (%s)" % (label, host, status), "evidence": evidence,
        }
    if state == "working":
        timer = str(row.get("timer_text") or "").strip()
        return {
            "mech": mech, "kind": "in_flight", "readiness": "in_progress", "running_on": running_on,
            "title": "%s: %s%s" % (label, status, " " + timer if timer else ""), "evidence": evidence,
        }
    return None


def matches(item, rule):
    if item["mech"].lower() != str(rule.get("mech") or "").lower() or item["kind"] != rule.get("kind"):
        return False
    needle = rule.get("title_contains")
    return not needle or str(needle).lower() in item["title"].lower()


def apply_overlay(items, overlay, profiles, kind_workload, names, notes):
    """Drop, adjust, then add. A rule that matches nothing is reported: it is usually stale."""
    if not isinstance(overlay, dict):
        raise InputError("the overlay must be an object with items, adjust and drop lists")
    unknown = sorted(set(overlay) - {"schema_version", "items", "adjust", "drop", "notes"})
    if unknown:
        raise InputError("overlay has unknown key(s): %s" % ", ".join(unknown))
    for key in ("items", "adjust", "drop"):
        if overlay.get(key) is not None and not isinstance(overlay[key], list):
            raise InputError("overlay %s must be a list" % key)
    for rule in overlay.get("drop") or []:
        if not isinstance(rule, dict) or not rule.get("mech") or rule.get("kind") not in KINDS:
            raise InputError("overlay drop needs mech and a known kind: %r" % (rule,))
        check_keys("overlay drop rule for %s" % rule["mech"], rule, RULE_KEYS)
        kept = [item for item in items if not matches(item, rule)]
        if len(kept) == len(items):
            notes.append("overlay drop for %s/%s matched nothing" % (rule["mech"], rule["kind"]))
        items[:] = kept
    for rule in overlay.get("adjust") or []:
        changes = rule.get("set") if isinstance(rule, dict) else None
        if not isinstance(rule, dict) or not rule.get("mech") or rule.get("kind") not in KINDS or not isinstance(changes, dict):
            raise InputError("overlay adjust needs mech, a known kind and a set object: %r" % (rule,))
        check_keys("overlay adjust rule for %s" % rule["mech"], rule, RULE_KEYS + ("set",))
        bad = sorted(set(changes) - set(ADJUSTABLE))
        if bad:
            raise InputError("overlay adjust cannot set %s; allowed: %s" % (", ".join(bad), ", ".join(ADJUSTABLE)))
        hit = False
        for index, item in enumerate(items):
            if matches(item, rule):
                merged = dict(item)
                merged.update(changes)
                names_blocker = bool(str(changes.get("blocked_by") or "").strip())
                if names_blocker and "readiness" not in changes and item["readiness"] == "ready":
                    # The rule says what stands in the way of a derived item: that blocks it.
                    merged["readiness"] = "blocked"
                elif changes.get("readiness") not in (None, "blocked") and "blocked_by" not in changes:
                    # The rule moves the item out of blocked, so the blocker it inherited no longer applies.
                    merged["blocked_by"] = None
                if changes.get("workload"):
                    merged["workload_from"] = "item"
                items[index] = normalize_item(merged, item["source"], profiles, kind_workload)
                hit = True
        if not hit:
            notes.append("overlay adjust for %s/%s matched nothing" % (rule["mech"], rule["kind"]))
    for raw in overlay.get("items") or []:
        item = normalize_item(raw, "overlay", profiles, kind_workload)
        item["mech"] = canonical(names, item["mech"])
        items.append(item)


def derive(run_dir, overlay=None, config=None, replay=False):
    """Build the inventory: host facts, Mechs in scope and every candidate work item.

    `replay` accepts a stale session snapshot and ranks the run as it was
    observed. It is for the examples and for re-reading an old run, never for a
    plan that will be acted on.
    """
    config = config or {}
    check_config_keys(config)
    run_dir = Path(run_dir)
    if not run_dir.is_dir():
        raise InputError("run directory not found: %s" % run_dir)
    thresholds = dict(DEFAULT_THRESHOLDS)
    thresholds.update(config.get("thresholds") or {})
    derive_discovery = config.get("derive_discovery") is not False
    profiles = config.get("mech_profiles") or {}
    kind_workload = check_kind_workload(config.get("kind_workload") or {})
    held = {str(name).lower() for name in config.get("held_mechs") or []}
    notes, names, items = [], {}, []
    sessions_doc, sessions_state = read_run_file(run_dir, "sessions.json")
    issues_doc, issues_state = read_run_file(run_dir, "issues.json")
    resources_doc, resources_state = read_run_file(run_dir, "resources.json")
    if sessions_state == "ok" and not (
        isinstance(sessions_doc, dict)
        and all(sessions_doc.get(key) is None or isinstance(sessions_doc[key], list) for key in ("hosts", "sessions"))
    ):
        # Not the object fleet-ops writes: nothing in it is read, and nothing is read as empty.
        sessions_state, sessions_doc = "unreadable", None
    if resources_state == "ok" and not isinstance(resources_doc, dict):
        resources_state = "unreadable"
    if issues_state == "ok" and not isinstance(issues_doc, dict):
        issues_state = "unreadable"
    elif issues_state == "ok" and not issues_doc:
        # fleet-ops `observe --no-issues` writes an empty object: the backlog was not collected.
        issues_state = "empty"
    coverage = {"sessions": sessions_state, "issues": issues_state, "resources": resources_state}
    cycle_state, cycle_view = read_cycle_gates(run_dir)
    if cycle_state != "missing":
        coverage["cycle"] = cycle_state

    hosts = {}

    def host_facts(key):
        return hosts.setdefault(
            str(key), {"reachable": None, "sessions": None, "disk_free_gib": None, "cpus": None, "load_1m": None}
        )

    for key in config.get("hosts") or {}:
        host_facts(key)
    saved_snapshot = isinstance(sessions_doc, dict) and sessions_doc.get("mode") == "snapshot"
    # Hosts whose rows are an old reading. Their sessions count as busy, like cached rows.
    not_current = set()
    if isinstance(sessions_doc, dict):
        for row in sessions_doc.get("hosts") or []:
            if isinstance(row, dict) and row.get("key"):
                key = str(row["key"])
                facts = host_facts(key)
                facts["reachable"] = row.get("reachable") if isinstance(row.get("reachable"), bool) else None
                facts["sessions"] = number(row.get("session_count"))
                state = row.get("inventory_state")
                if facts["reachable"] and state != "complete":
                    # A partial inventory makes the count a lower bound, which is not a count.
                    facts["sessions"] = None
                    notes.append(
                        "%s: the session inventory is %s, so its session count is unknown and sessions there may be missing from this plan"
                        % (key, state or "not stated")
                    )
                # fleet-ops calls a host observation live only when the run was not
                # read from a saved snapshot and the host's own snapshot is not stale.
                stale = bool(row.get("snapshot_stale"))
                if stale or saved_snapshot:
                    if replay:
                        notes.append(
                            "%s: %s session snapshot accepted (--replay): the plan shows this host as it was, not as it is"
                            % (key, "stale" if stale else "saved")
                        )
                    else:
                        not_current.add(key)
                        facts["reachable"], facts["sessions"] = None, None
                        notes.append(
                            "%s: %s, so the host counts as not read (--replay ranks an old run as it was)"
                            % (key, "the session snapshot is stale" if stale else "the run was read from a saved snapshot, not live")
                        )
    if isinstance(resources_doc, dict):
        for key, probe in resources_doc.items():
            if not isinstance(probe, dict):
                continue
            facts = host_facts(key)
            disk = probe.get("disk")
            facts["disk_free_gib"] = number(disk.get("free_gib")) if isinstance(disk, dict) else None
            facts["cpus"] = number(probe.get("cpus"))
            load = probe.get("loadavg")
            facts["load_1m"] = number(load[0]) if isinstance(load, list) and load else None

    mechs = {}

    def mech_facts(name):
        return mechs.setdefault(canonical(names, name), {"repo": None, "open_prs": None, "open_issues": None, "sessions": {}})

    # The backlog file is the denominator when it exists: its keys come from the fleet manifest.
    if isinstance(issues_doc, dict):
        for mech in sorted(issues_doc):
            facts = mech_facts(mech)
            derived, open_prs, open_issues, repo = backlog_items(
                canonical(names, mech), issues_doc[mech], thresholds,
                derive_discovery and str(mech).lower() not in held, notes,
            )
            facts.update(repo=repo, open_prs=open_prs, open_issues=open_issues)
            paused = discovery_pause(cycle_state, cycle_view, mech)
            for row in derived:
                if paused and row["kind"] == "add_records" and row.get("readiness") in (None, "ready"):
                    row.update(readiness="blocked", blocked_by=paused)
            items.extend(normalize_item(row, "derived", profiles, kind_workload) for row in derived)
    if isinstance(sessions_doc, dict):
        for row in sessions_doc.get("sessions") or []:
            if not isinstance(row, dict) or row.get("role") != "mech" or not row.get("project_label"):
                continue
            host = str(row.get("host_key") or "")
            # A cached row comes from a host that was not reached, and a row from a stale or
            # saved snapshot is as old: what it says is not current. An old "idle" may be working.
            old = host in not_current or (saved_snapshot and not replay)
            state = "cached" if row.get("stale_cached") or old else classify_session(row)
            facts = mech_facts(row["project_label"])
            counts = facts["sessions"].setdefault(host, {})
            counts[state] = counts.get(state, 0) + 1
            derived = session_items(canonical(names, row["project_label"]), host, state, row)
            if derived:
                items.append(normalize_item(derived, "derived", profiles, kind_workload))
    for name in sorted(mechs, key=str.lower):
        for host in sorted(mechs[name]["sessions"]):
            counts = mechs[name]["sessions"][host]
            if counts.get("cached"):
                why = "its snapshot is not current" if host in not_current or (saved_snapshot and not replay) else "the host was not reached"
                notes.append(
                    "%s: %s on %s (%s); counted as busy until the host is read"
                    % (name, plural(counts["cached"], "cached session row"), host or "a host the run did not name", why)
                )
            if counts.get("unknown"):
                notes.append(
                    "%s: %s on %s in a state that could not be read; counted as busy until someone reads the screen"
                    % (name, plural(counts["unknown"], "session"), host or "a host the run did not name")
                )
    for name in config.get("mechs") or []:
        mech_facts(name)
    if overlay is not None:
        apply_overlay(items, overlay, profiles, kind_workload, names, notes)
        for item in items:
            mech_facts(item["mech"])
    for item in items:
        item["mech"] = canonical(names, item["mech"])
    if cycle_state != "missing":
        allowed = []
        for item in items:
            if item["kind"] != "add_records" or item["readiness"] != "ready":
                continue
            paused = discovery_pause(cycle_state, cycle_view, item["mech"])
            if paused:
                # Only the overlay can make such an item ready: the owner's word stands, and is said aloud.
                notes.append(
                    "%s: \"%s\" is ready in this plan although %s: the overlay released or added it, so check it against the fleet-ops plan before starting it"
                    % (item["mech"], item["title"], paused)
                )
            elif cycle_gate(cycle_view, item["mech"]) is not None and item["mech"] not in allowed:
                allowed.append(item["mech"])
        if allowed:
            read_at = cycle_view.get("read_at")
            notes.append(
                "discovery for %s is allowed by the goal-cycle gate saved with the run, read at %s: that is a reading of its own time, and fleet-ops refreshes the gate before it dispatches discovery"
                % (listed(allowed), read_at if isinstance(read_at, str) and read_at else "a time the file does not state")
            )
        if cycle_state == "ok":
            only_there = [name for name in sorted(mechs, key=str.lower) if name.lower() not in held and held_by_fleet_ops(cycle_view, name)]
            if only_there:
                notes.append(
                    "%s: held in fleet-ops' config but not in this config's held_mechs. Derived discovery is blocked here and %s other items are not held: add %s to held_mechs"
                    % (listed(only_there), "its" if len(only_there) == 1 else "their", "it" if len(only_there) == 1 else "them")
                )
            stuck = [name for name in sorted(mechs, key=str.lower) if (cycle_gate(cycle_view, name) or {}).get("blocked")]
            if stuck:
                notes.append(
                    "the goal-cycle gate saved with the run blocks new writer work for %s; this plan applies that gate to discovery only, so check %s other items against the fleet-ops plan"
                    % (listed(stuck), "its" if len(stuck) == 1 else "their")
                )
    observed = sessions_doc.get("generated_at") if isinstance(sessions_doc, dict) else None
    return {
        "schema_version": SCHEMA_VERSION,
        "observed_at": observed,
        "sources": {"run": str(run_dir)},
        "coverage": coverage,
        "replay": bool(replay),
        "hosts": {key: hosts[key] for key in sorted(hosts)},
        "mechs": {key: mechs[key] for key in sorted(mechs, key=str.lower)},
        "items": items,
        "notes": notes,
    }


# ---------------------------------------------------------------- ranking


def check_keys(where, mapping, allowed):
    """Reject a key the script does not read. A misspelled hold or limit must not vanish silently.

    Keys that start with an underscore are comments.
    """
    unknown = sorted(key for key in mapping if not str(key).startswith("_") and key not in allowed)
    if unknown:
        raise InputError("%s has unknown key(s) %s; allowed: %s" % (where, ", ".join(unknown), ", ".join(allowed)))


def check_config_keys(config):
    """Key names and value shapes, for derive and rank alike. `null` means "not set" everywhere."""
    if not isinstance(config, dict):
        raise InputError("the config must be an object")
    check_keys("config", config, CONFIG_KEYS)
    for key in ("hosts", "mech_profiles", "thresholds", "kind_workload"):
        if config.get(key) is not None and not isinstance(config[key], dict):
            raise InputError("config %s must be an object" % key)
    for key in ("mechs", "held_mechs"):
        names = config.get(key)
        # A bare string would be read letter by letter, and the Mech meant would not be held.
        if names is not None and (not isinstance(names, list) or any(not isinstance(name, str) or not name.strip() for name in names)):
            raise InputError("config %s must be a list of Mech names" % key)
    for key, value in (config.get("thresholds") or {}).items():
        if key not in DEFAULT_THRESHOLDS or number(value) is None:
            raise InputError("config thresholds: %s must be a number under one of %s" % (key, ", ".join(DEFAULT_THRESHOLDS)))
    if config.get("derive_discovery") is not None and not isinstance(config["derive_discovery"], bool):
        raise InputError("config derive_discovery must be true or false")
    hosts = config.get("hosts")
    for key, host in (hosts.items() if isinstance(hosts, dict) else ()):
        if isinstance(host, dict):
            check_keys("config hosts.%s" % key, host, HOST_KEYS)
    profiles = config.get("mech_profiles")
    for name, profile in (profiles.items() if isinstance(profiles, dict) else ()):
        if isinstance(profile, dict):
            check_keys("config mech_profiles.%s" % name, profile, PROFILE_KEYS)


def validate_config(config):
    check_config_keys(config)
    hosts = config.get("hosts")
    if not isinstance(hosts, dict) or not hosts:
        raise InputError("config needs a non-empty hosts object: nothing can be routed without a host")
    for key, host in hosts.items():
        if not isinstance(host, dict):
            raise InputError("config hosts.%s must be an object" % key)
        for field in ("prefers", "refuses"):
            values = host.get(field) or []
            if not isinstance(values, list) or any(value not in WORKLOADS for value in values):
                raise InputError("config hosts.%s.%s must list workloads from %s" % (key, field, ", ".join(WORKLOADS)))
        clash = [value for value in host.get("prefers") or [] if value in (host.get("refuses") or [])]
        if clash:
            raise InputError("config hosts.%s both prefers and refuses %s work: keep it in one list" % (key, " and ".join(clash)))
        for field in ("max_sessions", "min_free_gib", "max_load_per_cpu", "steward_sessions"):
            if host.get(field) is not None and number(host[field]) is None:
                raise InputError("config hosts.%s.%s must be a number" % (key, field))
        floors = host.get("min_free_gib_by_workload") or {}
        if not isinstance(floors, dict) or any(k not in WORKLOADS or number(v) is None for k, v in floors.items()):
            raise InputError("config hosts.%s.min_free_gib_by_workload must map workloads to numbers" % key)
    profiles = config.get("mech_profiles") or {}
    if not isinstance(profiles, dict):
        raise InputError("config mech_profiles must be an object")
    for name, profile in profiles.items():
        if not isinstance(profile, dict):
            raise InputError("config mech_profiles.%s must be an object" % name)
        if profile.get("workload") is not None and profile["workload"] not in WORKLOADS:
            raise InputError("config mech_profiles.%s.workload must be one of %s" % (name, ", ".join(WORKLOADS)))
        pin = profile.get("host")
        if pin is not None and not isinstance(pin, str):
            raise InputError("config mech_profiles.%s.host must be the name of a configured host" % name)
        if pin is not None and pin not in hosts:
            raise InputError("config mech_profiles.%s.host '%s' is not a configured host" % (name, pin))
        if profile.get("max_active") is not None and number(profile["max_active"]) is None:
            raise InputError("config mech_profiles.%s.max_active must be a number" % name)
    check_kind_workload(config.get("kind_workload") or {})
    if config.get("max_active_per_mech") is not None and number(config["max_active_per_mech"]) is None:
        raise InputError("config max_active_per_mech must be a number")


def sort_key(item):
    """Consequence, then the ladder, then the larger pile of work, then names so the order is stable."""
    return (
        CONSEQUENCES.index(item["consequence"]),
        KIND_RUNG[item["kind"]],
        -(item.get("weight") or 0),
        item["mech"].lower(),
        item["title"],
    )


def disk_floor(host_config, workload):
    floors = host_config.get("min_free_gib_by_workload") or {}
    return floors[workload] if workload in floors else host_config.get("min_free_gib")


def decision(action, host, why):
    return {"action": action, "host": host, "why": why}


class Router:
    """Assigns ready items to hosts in rank order, so higher-ranked work claims room first."""

    def __init__(self, inventory, config):
        self.hosts_config = config["hosts"]
        self.facts = inventory.get("hosts") or {}
        self.profiles = config.get("mech_profiles") or {}
        self.default_active = config.get("max_active_per_mech")
        if self.default_active is None:
            self.default_active = 1
        self.held = {str(name).lower() for name in config.get("held_mechs") or []}
        self.new_sessions = {key: 0 for key in self.hosts_config}
        self.starts = {key: 0 for key in self.hosts_config}
        self.steward_items = {key: 0 for key in self.hosts_config}
        self.steward_reserved = {key: None for key in self.hosts_config}
        self.idle = {}
        # A Mech entry may be null in an items file: nothing is known about it.
        for mech, facts in (inventory.get("mechs") or {}).items():
            for host, counts in ((facts or {}).get("sessions") or {}).items():
                if counts.get("idle"):
                    self.idle[(host, mech.lower())] = counts["idle"]
        # A stream is occupied by work in progress (with or without a known
        # host), by a prompt or stalled goal that still holds its session, and
        # by any session that could not be read: unknown is not idle.
        self.active, self.unread = {}, {}
        # Streams this plan could not place yet. Each keeps its Mech's place, so a
        # lower-ranked stream of the same Mech does not start in front of it.
        self.waiting = {}
        for item in inventory.get("items") or []:
            from_session = item.get("running_on") or (item.get("source") == "derived" and item["kind"] in SESSION_OWNER_KINDS)
            if item["readiness"] == "in_progress" or (item["readiness"] == "needs_owner" and from_session):
                key = item["mech"].lower()
                self.active[key] = self.active.get(key, 0) + 1
        for mech, facts in (inventory.get("mechs") or {}).items():
            unread = sum(
                number(counts.get(state)) or 0
                for counts in ((facts or {}).get("sessions") or {}).values()
                for state in UNREAD_STATES
            )
            if unread:
                key = mech.lower()
                self.unread[key] = unread
                self.active[key] = self.active.get(key, 0) + unread

    def max_active(self, mech):
        value = profile_for(self.profiles, mech).get("max_active")
        return self.default_active if value is None else value

    def refused(self, host, workload):
        return workload in (self.hosts_config[host].get("refuses") or [])

    def candidates(self, item):
        """Hosts to try, in order, each with the reason it is on the list."""
        workload = item["workload"]
        for field, reason in (("host", "forced to this host in the overlay"), ("state_host", "its local state is on this host")):
            if item.get(field):
                if item[field] not in self.hosts_config:
                    return [], "%s '%s' is not a configured host" % (field, item[field])
                # `refuses` means never. An explicit host on the item is the one
                # deliberate override, and work that exists only on a host is
                # published from it; both are named under Warnings. Any other
                # local state on a refusing host is a contradiction to resolve.
                if field == "state_host" and item["kind"] != "protect_work" and self.refused(item[field], workload):
                    return [], (
                        "its local state is on %s, which refuses %s work: move the state, or change the workload or the host's refuses list"
                        % (item[field], workload)
                    )
                return [(item[field], reason)], None
        pinned = profile_for(self.profiles, item["mech"]).get("host")
        if pinned:
            if self.refused(pinned, workload):
                return [], (
                    "the Mech is pinned to %s in mech_profiles, which refuses %s work: change the pin, the workload or the host's refuses list"
                    % (pinned, workload)
                )
            return [(pinned, "the Mech is pinned to this host in mech_profiles")], None
        order = list(self.hosts_config)
        preferred = [key for key in order if workload in (self.hosts_config[key].get("prefers") or [])]
        accepts = [key for key in order if workload not in (self.hosts_config[key].get("refuses") or [])]
        slack = [key for key in accepts if self.hosts_config[key].get("takes_slack") and key not in preferred]
        found = [(key, "prefers %s work" % workload) for key in preferred] + [(key, "takes slack") for key in slack]
        if not found:
            found = [(key, "no host prefers %s work" % workload) for key in accepts]
        if not found:
            return [], "every configured host refuses %s work" % workload
        return found, None

    def host_gate(self, host, workload, reach_only=False):
        """Reachability, disk and load. Unknown facts close the gate: unknown is not zero."""
        facts = self.facts.get(host) or {}
        host_config = self.hosts_config[host]
        if facts.get("reachable") is False:
            return "unreachable"
        if facts.get("reachable") is None:
            return "reachability unknown"
        if reach_only:
            return None
        floor = disk_floor(host_config, workload)
        if floor is not None:
            free = facts.get("disk_free_gib")
            if free is None:
                return "disk free unknown"
            if free < floor:
                return "%g GiB free is below the %g GiB floor for %s work" % (free, floor, workload)
        limit = host_config.get("max_load_per_cpu")
        if limit is not None:
            load, cpus = facts.get("load_1m"), facts.get("cpus")
            if load is None or not cpus:
                return "load unknown"
            if load / cpus > limit:
                return "load per CPU %.2f is above %g" % (load / cpus, limit)
        return None

    def room(self, host, needed):
        """None when the host can take `needed` more sessions, else the reason it cannot."""
        ceiling = self.hosts_config[host].get("max_sessions")
        if ceiling is None:
            return None
        # Unknown is not zero: without a count, a ceiling cannot be shown to hold,
        # not even for work that needs no new session.
        now = (self.facts.get(host) or {}).get("sessions")
        if now is None:
            return "session count unknown"
        if needed <= 0:
            return None
        used = now + self.new_sessions[host]
        if used + needed > ceiling:
            return "%d of %d sessions in use" % (used, ceiling)
        return None

    def place(self, host, item, stream):
        """Try one host. Returns (reason it is closed or None, note to add to the route)."""
        # Work that exists only on this host is published from it. A full disk
        # or a busy CPU makes that more urgent, not less, so only reachability
        # and a steward to do it are required.
        protecting = item["kind"] == "protect_work" and item.get("state_host") == host
        closed = self.host_gate(host, item["workload"], reach_only=protecting)
        if closed:
            return closed, ""
        note = ""
        if protecting:
            skipped = self.host_gate(host, item["workload"])
            if skipped:
                note = "; the disk and load limits of this host do not hold back publishing work that exists only there (%s)" % skipped
        mech_key = item["mech"].lower()
        if stream:
            if self.idle.get((host, mech_key), 0) > 0:
                # Reusing an idle session adds none, but a ceiling that cannot be checked still closes
                # the host: a count that is unknown also means sessions there may be missing from the plan.
                closed = self.room(host, 0)
                if closed:
                    return closed, ""
                self.idle[(host, mech_key)] -= 1
                self.starts[host] += 1
                return None, "; reuses the Mech's idle session there"
            closed = self.room(host, 1)
            if closed:
                return closed, ""
            self.new_sessions[host] += 1
            self.starts[host] += 1
            return None, ""
        if self.steward_reserved[host] is None:
            wanted = self.hosts_config[host].get("steward_sessions")
            wanted = 1 if wanted is None else wanted
            closed = self.room(host, wanted)
            if closed:
                return closed + (", no room for a steward session" if wanted else ", so the steward session there cannot be confirmed"), ""
            self.steward_reserved[host] = wanted
            self.new_sessions[host] += wanted
        self.steward_items[host] += 1
        return None, note

    def route(self, item):
        mech_key = item["mech"].lower()
        readiness = item["readiness"]
        if readiness == "needs_owner":
            # A held Mech's prompts still reach the owner: holding stops new work, not answers.
            return decision("owner", item.get("running_on") or item.get("state_host"), "needs the owner's decision")
        if readiness == "in_progress":
            return decision("running", item.get("running_on"), "a session is already on it")
        if mech_key in self.held:
            return decision("held", None, "the Mech is held in the config")
        if readiness == "blocked":
            return decision("blocked", None, item.get("blocked_by") or "blocked")
        stream = item["kind"] in STREAM_KINDS
        limit = self.max_active(item["mech"])
        active = self.active.get(mech_key, 0)
        waiting = self.waiting.get(mech_key, 0)
        if stream and active + waiting >= limit:
            parts = []
            if active:
                parts.append("%s already active" % plural(active, "work stream is", "work streams are"))
            if waiting:
                parts.append(
                    "%s waiting for a host and %s place"
                    % (plural(waiting, "higher-ranked work stream is", "higher-ranked work streams are"), "keeps its" if waiting == 1 else "keep their")
                )
            if parts:
                why = "%s for this Mech (limit %d)" % (" and ".join(parts), limit)
            else:
                why = "the config allows this Mech %s at a time" % plural(limit, "work stream")
            unread = self.unread.get(mech_key, 0)
            if unread:
                why += "; %s of them could not be read and %s as busy" % (plural(unread, "session"), "counts" if unread == 1 else "count")
            return decision("next", None, why)
        found, problem = self.candidates(item)
        if not found:
            return decision("unroutable", None, problem)
        refusals = []
        for host, reason in found:
            closed, note = self.place(host, item, stream)
            if closed:
                refusals.append("%s: %s" % (host, closed))
                continue
            if stream:
                self.active[mech_key] = active + 1
            if refusals:
                note += "; spillover, because " + "; ".join(refusals)
            return decision("start" if stream else "steward", host, reason + note)
        if stream:
            self.waiting[mech_key] = waiting + 1
        return decision("wait", found[0][0], "; ".join(refusals))

    def closed_gates(self, host):
        """What is closed on this host as observed, before the plan claims any room."""
        facts = self.facts.get(host) or {}
        host_config = self.hosts_config[host]
        if facts.get("reachable") is not True:
            return ["unreachable" if facts.get("reachable") is False else "reachability unknown"]
        closed = []
        free = facts.get("disk_free_gib")
        by_floor = {}
        for workload in WORKLOADS:
            floor = disk_floor(host_config, workload)
            if floor is None:
                continue
            if free is None:
                by_floor.setdefault(None, []).append(workload)
            elif free < floor:
                by_floor.setdefault(floor, []).append(workload)
        if None in by_floor:
            closed.append("disk free unknown, so %s work cannot be placed" % listed(by_floor.pop(None)))
        for floor in sorted(by_floor, reverse=True):
            closed.append("%g GiB free is below the %g GiB floor for %s work" % (free, floor, listed(by_floor[floor])))
        limit = host_config.get("max_load_per_cpu")
        if limit is not None:
            load, cpus = facts.get("load_1m"), facts.get("cpus")
            if load is None or not cpus:
                closed.append("load unknown")
            elif load / cpus > limit:
                closed.append("load per CPU %.2f is above %g" % (load / cpus, limit))
        full = self.room(host, 1)
        if full:
            closed.append(full)
        return closed


def rank(inventory, config):
    """Order every item and route the ready ones. Returns the full result object."""
    validate_config(config)
    items = sorted((dict(item) for item in inventory.get("items") or []), key=sort_key)
    router = Router(inventory, config)
    closed_before = {key: router.closed_gates(key) for key in config["hosts"]}
    warnings = []
    coverage = inventory.get("coverage") or {}
    explain = {
        "sessions": "session states and host session counts are unknown",
        "issues": "pull request and issue backlogs are unknown",
        "resources": "host disk and load are unknown",
        "cycle": "the goal-cycle gate is unknown, so derived discovery is blocked for every Mech",
    }
    for name in ("sessions", "issues", "resources", "cycle"):
        if coverage.get(name) not in (None, "ok"):
            file_name = CYCLE_FILE if name == "cycle" else name + ".json"
            warnings.append("%s was %s in the run: %s" % (file_name, coverage[name], explain[name]))
    warnings.extend(inventory.get("notes") or [])
    for index, item in enumerate(items, 1):
        item["id"] = "W%03d" % index
        item["route"] = router.route(item)
    hosts_config = config["hosts"]
    hosts = {}
    for key, host_config in hosts_config.items():
        facts = dict((inventory.get("hosts") or {}).get(key) or {})
        hosts[key] = {
            "reachable": facts.get("reachable"),
            "sessions": facts.get("sessions"),
            "disk_free_gib": facts.get("disk_free_gib"),
            "cpus": facts.get("cpus"),
            "load_1m": facts.get("load_1m"),
            "prefers": list(host_config.get("prefers") or []),
            "refuses": list(host_config.get("refuses") or []),
            "takes_slack": bool(host_config.get("takes_slack")),
            "max_sessions": host_config.get("max_sessions"),
            "starts": router.starts[key],
            "steward_items": router.steward_items[key],
            "steward_sessions": router.steward_reserved[key] or 0,
            "new_sessions": router.new_sessions[key],
            "closed_gates": closed_before[key],
        }
        for reason in closed_before[key]:
            warnings.append("%s: %s" % (key, reason))
    writers = {}
    for item in items:
        action, host = item["route"]["action"], item["route"]["host"]
        label = "%s (%s, %s)" % (item["id"], item["mech"], item["title"])
        if action == "unroutable":
            warnings.append("%s cannot be routed: %s" % (label, item["route"]["why"]))
        if item["workload"] == "unclassified" and action in ("start", "steward", "wait", "next", "unroutable"):
            warnings.append("%s has an unclassified workload: set compute, data, api or light in the overlay" % label)
        refused = action in ("start", "steward", "wait") and host and router.refused(host, item["workload"])
        if refused:
            # Only an explicit host, or publishing work that exists only there, gets this far.
            warnings.append(
                "%s is routed to %s, which refuses %s work, because %s"
                % (
                    label, host, item["workload"],
                    "the overlay names that host for it" if item.get("host") else "the work exists only there and has to be published from it",
                )
            )
        elif action in ("start", "steward", "wait") and host and (item.get("state_host") or item.get("host")):
            prefers = hosts_config[host].get("prefers") or []
            better = [key for key in hosts_config if key != host and item["workload"] in (hosts_config[key].get("prefers") or [])]
            if item["workload"] not in prefers and better:
                warnings.append(
                    "%s is tied to %s, but %s prefers %s work; moving it is the owner's decision"
                    % (label, host, " and ".join(better), item["workload"])
                )
        if action in ("start", "running") and host:
            writers.setdefault(item["mech"], set()).add(host)
        if action == "running" and item["mech"].lower() in router.held:
            warnings.append("%s: the Mech is held, yet a session is working on it" % label)
    for mech in sorted(writers, key=str.lower):
        if len(writers[mech]) > 1:
            warnings.append(
                "%s has work streams on %s: keep one writer per branch (separate worktrees and branches)"
                % (mech, " and ".join(sorted(writers[mech])))
            )
    scope = dict(inventory.get("mechs") or {})
    for item in items:
        scope.setdefault(item["mech"], {})
    first = {}
    for item in items:
        first.setdefault(item["mech"], item["id"])
    mechs = []
    for name in sorted(scope, key=lambda mech: (first.get(mech, "Z"), mech.lower())):
        facts = scope[name] or {}
        mechs.append(
            {
                "mech": name,
                "held": name.lower() in router.held,
                "repo": facts.get("repo"),
                "open_prs": facts.get("open_prs"),
                "open_issues": facts.get("open_issues"),
                "sessions": facts.get("sessions") or {},
                "items": [item["id"] for item in items if item["mech"] == name],
            }
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "observed_at": inventory.get("observed_at"),
        "sources": dict(inventory.get("sources") or {}),
        "coverage": coverage,
        "replay": bool(inventory.get("replay")),
        "hosts": hosts,
        "items": items,
        "mechs": mechs,
        "warnings": warnings,
    }


# ---------------------------------------------------------------- report


def cell(value):
    text = "" if value is None else str(value)
    return " ".join(text.split()).replace("|", "\\|")


def table(header, rows):
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    lines.extend("| " + " | ".join(cell(value) for value in row) + " |" for row in rows)
    return lines


def shown(value, unit=""):
    return "unknown" if value is None else "%g%s" % (value, unit)


def sessions_text(sessions):
    parts = []
    for host in sorted(sessions):
        counts = sessions[host]
        inner = ", ".join("%d %s" % (counts[state], state) for state in SESSION_STATES if counts.get(state))
        if inner:
            parts.append("%s: %s" % (host, inner))
    return "; ".join(parts) or "none"


def render(result):
    """The Markdown report: decisions first, then what goes where, then the per-Mech view."""
    items = result["items"]
    by_id = {item["id"]: item for item in items}

    def having(action, host=None):
        return [i for i in items if i["route"]["action"] == action and (host is None or i["route"]["host"] == host)]

    lines = ["# Mech work priority", ""]
    sources = result.get("sources") or {}
    lines.append("Observed: %s" % (result.get("observed_at") or "unknown"))
    for name in ("run", "items", "overlay", "config"):
        if sources.get(name):
            lines.append("%s: `%s`" % (name.capitalize(), sources[name]))
    coverage = result.get("coverage") or {}
    if coverage:
        lines.append("Coverage: " + ", ".join("%s %s" % (name, coverage[name]) for name in sorted(coverage)))
    if result.get("replay"):
        lines.append("Replay: stale session snapshots were accepted. This plan shows the fleet as it was observed, not as it is.")
    lines += ["", "## Hosts", ""]
    rows = []
    for key, host in result["hosts"].items():
        load = None if host["load_1m"] is None or not host["cpus"] else "%.2f" % (host["load_1m"] / host["cpus"])
        plan = "%s (%s)" % (plural(host["starts"], "stream"), plural(host["new_sessions"] - host["steward_sessions"], "new session"))
        if host["steward_items"]:
            plan += "; steward queue of %d (%s)" % (host["steward_items"], plural(host["steward_sessions"], "new session"))
        rows.append(
            (
                key,
                ", ".join(host["prefers"]) or "nothing in particular",
                "yes" if host["takes_slack"] else "no",
                "%s / %s" % (shown(host["sessions"]), shown(host["max_sessions"]) if host["max_sessions"] is not None else "no limit"),
                shown(host["disk_free_gib"], " GiB"),
                load or "unknown",
                {True: "yes", False: "NO", None: "unknown"}[host["reachable"]],
                plan,
                "; ".join(host["closed_gates"]) or "none",
            )
        )
    lines += table(
        ("Host", "Prefers", "Takes slack", "Sessions now / max", "Disk free", "Load per CPU", "Reachable", "This plan adds", "Closed as observed"),
        rows,
    )
    lines += ["", "## Decisions for the owner", ""]
    owner = having("owner")
    if owner:
        lines += table(
            ("#", "Mech", "Decision", "P", "Where", "Evidence"),
            [(i["id"], i["mech"], i["title"], i["consequence"], i["route"]["host"] or "", i["evidence"] or "") for i in owner],
        )
    else:
        lines.append("None.")
    lines += ["", "## Start now", "", "Work streams: one session each, on the Mech's own branch.", ""]
    if not having("start"):
        lines += ["Nothing is ready to start within the configured limits.", ""]
    for key in result["hosts"]:
        mine = having("start", key)
        if mine:
            lines += ["### %s" % key, ""]
            lines += table(
                ("#", "Mech", "Work", "P", "Kind", "Workload", "Why this host"),
                [(i["id"], i["mech"], i["title"], i["consequence"], i["kind"], i["workload"], i["route"]["why"]) for i in mine],
            )
            lines.append("")
    lines += ["## Steward queue", "", "Review, repair, triage and publishing: a steward session on the host works down its list in order.", ""]
    if not having("steward"):
        lines += ["Nothing is queued for a steward.", ""]
    for key in result["hosts"]:
        mine = having("steward", key)
        if mine:
            lines += ["### %s" % key, ""]
            lines += table(
                ("#", "Mech", "Work", "P", "Kind", "Workload", "Why this host"),
                [(i["id"], i["mech"], i["title"], i["consequence"], i["kind"], i["workload"], i["route"]["why"]) for i in mine],
            )
            lines.append("")
    waiting = having("wait")
    if waiting:
        lines += ["## Waiting: right host, no room yet", ""]
        lines += table(
            ("#", "Mech", "Work", "P", "Workload", "Host", "Waiting on"),
            [(i["id"], i["mech"], i["title"], i["consequence"], i["workload"], i["route"]["host"], i["route"]["why"]) for i in waiting],
        )
        lines.append("")
    lines += ["## Per Mech", ""]
    rows = []
    for mech in result["mechs"]:
        mine = [by_id[item_id] for item_id in mech["items"]]
        if mine:
            top = mine[0]
            where = top["route"]["host"]
            first = "%s %s (%s)" % (top["id"], top["title"], top["consequence"])
            action = top["route"]["action"] + (" on %s" % where if where else "")
            then = "; ".join("%s %s [%s]" % (i["id"], i["title"], i["route"]["action"]) for i in mine[1:4])
            if len(mine) > 4:
                then += "; and %d more" % (len(mine) - 4)
        else:
            first, action, then = "no known work", "", ""
        name = mech["mech"] + (" (held)" if mech["held"] else "")
        backlog = "%s PRs, %s issues" % (shown(mech["open_prs"]), shown(mech["open_issues"]))
        rows.append((name, sessions_text(mech["sessions"]), backlog, first, action, then))
    lines += table(("Mech", "Sessions", "Backlog", "First item", "Action", "Then"), rows)
    running = having("running")
    if running:
        lines += ["", "## Running now", ""]
        lines += table(("#", "Mech", "Work", "Host"), [(i["id"], i["mech"], i["title"], i["route"]["host"] or "") for i in running])
    later = having("next")
    if later:
        lines += ["", "## Next for a Mech that is already busy", ""]
        lines += table(
            ("#", "Mech", "Work", "P", "Workload", "Why it waits"),
            [(i["id"], i["mech"], i["title"], i["consequence"], i["workload"], i["route"]["why"]) for i in later],
        )
    stopped = sorted(having("blocked") + having("held") + having("unroutable"), key=lambda i: i["id"])
    if stopped:
        lines += ["", "## Blocked, held or unroutable", ""]
        lines += table(
            ("#", "Mech", "Work", "P", "State", "Reason"),
            [(i["id"], i["mech"], i["title"], i["consequence"], i["route"]["action"], i["route"]["why"]) for i in stopped],
        )
    lines += ["", "## Warnings", ""]
    if result["warnings"]:
        lines += ["- " + " ".join(str(warning).split()) for warning in result["warnings"]]
    else:
        lines.append("None.")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- command line


def write_private(path, text):
    """Write a 0600 file atomically; the report can name hosts, repositories and local work."""
    path = Path(path)
    handle, temp_name = tempfile.mkstemp(prefix=".%s." % path.name, dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(text)
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, str(path))
    except BaseException:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
        raise


def private_dir(path):
    """Create the output directory at 0700, or use an existing one as it is.

    Returns the path and whether other accounts can list it. A directory the
    script did not create keeps its mode: it may be the reader's own folder.
    The files written into it are 0600 either way.
    """
    path = Path(path)
    if not path.exists():
        path.mkdir(parents=True, mode=0o700)
        os.chmod(str(path), 0o700)
        return path, False
    if not path.is_dir():
        raise InputError("output path exists and is not a directory: %s" % path)
    return path, bool(stat.S_IMODE(path.stat().st_mode) & 0o077)


HOST_FACT_NUMBERS = ("sessions", "disk_free_gib", "cpus", "load_1m")
MECH_FACT_NUMBERS = ("open_prs", "open_issues")


def check_items_file(inventory, path):
    """An items file is read back from disk and may have been edited: check its shape like any input.

    A key that is absent or null is "not known". A key of the wrong type is an error that names it.
    """
    if isinstance(inventory.get("mechs"), list) and "warnings" in inventory:
        raise InputError("%s is a plan (priority.json), not an items file: pass the items.json written beside it" % path)
    for key in ("hosts", "mechs", "sources", "coverage"):
        if inventory.get(key) is not None and not isinstance(inventory[key], dict):
            raise InputError("items file %s must be an object: %s" % (key, path))
    notes = inventory.get("notes")
    if notes is not None and (not isinstance(notes, list) or any(not isinstance(note, str) for note in notes)):
        raise InputError("items file notes must be a list of strings: %s" % path)
    for host, facts in (inventory.get("hosts") or {}).items():
        if facts is None:
            continue
        if not isinstance(facts, dict):
            raise InputError("items file hosts.%s must be an object: %s" % (host, path))
        if facts.get("reachable") is not None and not isinstance(facts["reachable"], bool):
            raise InputError("items file hosts.%s.reachable must be true, false or null: %s" % (host, path))
        for field in HOST_FACT_NUMBERS:
            if facts.get(field) is not None and number(facts[field]) is None:
                raise InputError("items file hosts.%s.%s must be a number or null: %s" % (host, field, path))
    for mech, facts in (inventory.get("mechs") or {}).items():
        if facts is None:
            continue
        if not isinstance(facts, dict):
            raise InputError("items file mechs.%s must be an object: %s" % (mech, path))
        for field in MECH_FACT_NUMBERS:
            if facts.get(field) is not None and number(facts[field]) is None:
                raise InputError("items file mechs.%s.%s must be a number or null: %s" % (mech, field, path))
        sessions = facts.get("sessions")
        if sessions is not None and not (
            isinstance(sessions, dict)
            and all(isinstance(counts, dict) and all(number(count) is not None for count in counts.values()) for counts in sessions.values())
        ):
            raise InputError("items file mechs.%s.sessions must map each host to a count per state: %s" % (mech, path))


def load_inventory(args, config):
    if args.items:
        if args.overlay:
            raise InputError("--overlay applies while deriving: use it with --run, not with --items")
        if args.replay:
            raise InputError("--replay applies while deriving: use it with --run, not with --items")
        inventory = read_json(args.items, "items file")
        if not isinstance(inventory, dict) or not isinstance(inventory.get("items"), list):
            raise InputError("items file has no items list: %s" % args.items)
        check_items_file(inventory, args.items)
        profiles = config.get("mech_profiles") or {}
        kind_workload = check_kind_workload(config.get("kind_workload") or {})
        inventory["items"] = [
            normalize_item(item, (item.get("source") if isinstance(item, dict) else None) or "items", profiles, kind_workload)
            for item in inventory["items"]
        ]
        inventory["sources"] = dict(inventory.get("sources") or {}, items=str(args.items))
        return inventory
    overlay = read_json(args.overlay, "overlay") if args.overlay else None
    inventory = derive(args.run, overlay, config, replay=args.replay)
    if args.overlay:
        inventory["sources"]["overlay"] = str(args.overlay)
    return inventory


def command_derive(args):
    config = read_json(args.config, "config") if args.config else {}
    inventory = load_inventory(args, config)
    out = Path(args.out)
    if not out.parent.is_dir():
        raise InputError("output directory not found: %s" % out.parent)
    write_private(out, json.dumps(inventory, indent=1) + "\n")
    print("%s for %s written to %s" % (plural(len(inventory["items"]), "item"), plural(len(inventory["mechs"]), "Mech"), out))
    return 0


def command_rank(args):
    config = read_json(args.config, "config")
    validate_config(config)
    inventory = load_inventory(args, config)
    inventory["sources"]["config"] = str(args.config)
    result = rank(inventory, config)
    report = render(result)
    if args.out:
        target = Path(args.out)
    elif args.run:
        target = Path(args.run) / "priority"
    else:
        raise InputError("--out is required with --items")
    target, listable = private_dir(target)
    write_private(target / "items.json", json.dumps(inventory, indent=1) + "\n")
    write_private(target / "priority.json", json.dumps(result, indent=1) + "\n")
    write_private(target / "PRIORITY.md", report)
    counts = {action: sum(1 for item in result["items"] if item["route"]["action"] == action) for action in ACTIONS}
    print(", ".join("%d %s" % (counts[action], action) for action in ACTIONS if counts[action]) or "no items")
    print("%s; report: %s" % (plural(len(result["warnings"]), "warning"), target / "PRIORITY.md"))
    if listable:
        print("note: %s already existed and other accounts can list it; the files in it are private (0600)" % target)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("rank", "order every item, route the ready ones and write the report"),
        ("derive", "write the items file only, to inspect before ranking"),
    ):
        sub = commands.add_parser(name, help=text)
        source = sub.add_mutually_exclusive_group(required=True)
        source.add_argument("--run", help="fleet-ops run directory")
        if name == "rank":
            source.add_argument("--items", help="items file written by derive")
        sub.add_argument("--overlay", help="judgement overlay (with --run)")
        sub.add_argument(
            "--replay", action="store_true",
            help="accept a stale session snapshot and rank the run as it was observed (examples and old runs only)",
        )
        sub.add_argument("--config", required=name == "rank", help="hosts, limits, held Mechs and Mech profiles")
        sub.add_argument("--out", required=name == "derive", help="output directory (rank) or items file (derive)")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if not hasattr(args, "items"):
        args.items = None
    try:
        return command_rank(args) if args.command == "rank" else command_derive(args)
    except InputError as error:
        print("error: %s" % error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
