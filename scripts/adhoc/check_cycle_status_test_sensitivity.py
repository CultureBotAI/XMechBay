#!/usr/bin/env python3
"""Mutation check: the goal-cycle status tests must fail when the behavior they cover is reverted.

Purpose: evidence for the read-only goal-cycle status consumer
(public/read-only-cycle-status-consumer, PR #131, 2026-11-30, its review round 1,
findings 1-16, its fix round 2 for issues #132-#135, #137 and #138,
issue #136, the discovery freshness bound and refresh before each discovery
dispatch, and the fix round for issues #142-#144: idle gated Mechs handed back,
discovery blocks last and the producer bound stated, withheld blocks in
DECISIONS.md and their marked files, 2026-12-01, and the fix for issues #145 and
#139: the export never moves a Mech's idle stage action, stall, stale draft or
watched path to another claw than the routing without it, and the lane cap alone
hands them back like that routing, 2026-12-02, and the fix for issue #147: an
idle gated Mech's stage action and hand-back take their owner from the routing
without the export, never from the capped routing's host preference, 2026-12-02)
that each test in tests/test_fleet_ops.py::GoalCycleStatusTests
detects its distinction instead of merely passing: every fix has a mutation
that reverts it.
Inputs: none beyond the checkout. Each mutation is one exact-text replacement in
fleet_ops.py, executed in memory as a separate module and swapped into the test
module; no file is modified.
Outputs: one line per mutation, "caught" or "MISSED"; exit 1 if the unmutated
tests fail or any mutation is missed. Run from the checkout root.
"""

import importlib.util
import io
from pathlib import Path
import sys
import types
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".agents/skills/fleet-ops/scripts/fleet_ops.py"
spec = importlib.util.spec_from_file_location("test_fleet_ops", ROOT / "tests" / "test_fleet_ops.py")
tests = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tests)
SOURCE = SCRIPT.read_text()
CLASS = "GoalCycleStatusTests."

# (name, exact text, replacement, test)
MUTATIONS = [
    ("lane cap", 'if mode == "discover" and not cycle_allows_discovery_lane(mech, config):', "if False:",
     "test_stage_one_first_and_add_records_discovery"),
    ("idle action rewording", 'if not gate.get("discovery"):', "if False:",
     "test_stage_one_first_and_add_records_discovery"),
    ("claw_for_mech block", 'repair or maintenance finding to a discovery-only claw, even when this returns one. With an active goal-cycle\n'
     '    status export, a Mech whose canonical state is unusable gets None as well (`cycle_blocks_writer`), and its lane is\n'
     '    capped so that backlog alone never selects discovery (`cycle_capped_mode`)."""\n'
     '    if is_held_mech(mech, config) or cycle_blocks_writer(mech, config):',
     'repair or maintenance finding to a discovery-only claw, even when this returns one."""\n'
     '    if is_held_mech(mech, config):', "test_row_failures_block_only_that_mech"),
    ("failing-PR guard", "if failing and not cycle_blocked:", "if failing:", "test_row_failures_block_only_that_mech"),
    ("PR/issue backlog guard", "        if cycle_blocked:\n            pass", "        if False:\n            pass",
     "test_row_failures_block_only_that_mech"),
    ("activity guard", "is_held = is_held_mech(mech, config) or cycle_blocks_writer(mech, config)",
     "is_held = is_held_mech(mech, config)",
     "test_unusable_export_blocks_cycle_writer_routing_but_not_excluded_mechs_or_blockers"),
    ("unseen Mech blocked", "return dict(_CYCLE_MISSING_GATE, mech=mech.strip())", "return None",
     "test_row_failures_block_only_that_mech"),
    ("state_revision check", 'if cycle_state_revision(rows) != doc["state_revision"]:', "if False:",
     "test_reader_fails_closed"),
    ("exported_at stale check", 'if age(doc["exported_at"]) > limit:', "if False:", "test_reader_fails_closed"),
    ("parent symlink check",
     "if stat.S_ISLNK(parent.st_mode) and not (target.parent in MACOS_ROOT_SYMLINKS and parent.st_uid == 0):",
     "if False:", "test_reader_fails_closed"),
    ("phase enum check (per row)", '_cs_enum(status["phase"], CS_PHASES, f"{where}.status.phase")', "pass",
     "test_rows_are_validated_one_by_one"),
    ("predecessor unknown obligations hold", 'if item["status"] in ("pending", "unknown")]', 'if item["status"] in ("pending",)]',
     "test_closure_hold_supervisor_hold_and_open_pr_limit_suppress_new_work"),
    ("open-PR count bound", 'else False if upper is not None and upper < limit["value"] else None)', "else False)",
     "test_closure_hold_supervisor_hold_and_open_pr_limit_suppress_new_work"),
    ("goal-null own pending is a hold",
     'if closure["goal"] is not None or item["status"] == "unknown" or item.get("reason") is not None]', "if True]",
     "test_goal_null_add_records_and_applicability"),
    ("goal-null alerted step ignored",
     'if closure["goal"] is not None or item["status"] == "unknown" or item.get("reason") is not None]',
     'if closure["goal"] is not None or item["status"] == "unknown"]', "test_goal_null_add_records_and_applicability"),
    ("applicability", ' and gate["applicability"] == "enabled"\n                 and stage1_ok)', "\n                 and stage1_ok)",
     "test_goal_null_add_records_and_applicability"),
    ("plan binding", "bound, rebuilt = _verify_cycle_binding(run_dir, config, cycle_setting)",
     "bound, rebuilt = read_run_cycle_view(run_dir), None",
     "test_plan_binding_rejects_changed_revision_config_or_activation"),
    ("config fingerprint check", 'if config_fingerprint(config) != bound.get("config_fingerprint"):', "if False:",
     "test_plan_binding_rejects_changed_revision_config_or_activation"),
    ("brief open-PR limit", 'limit_text = ("" if limit is None else', 'limit_text = ("" if True else',
     "test_plan_binding_rejects_changed_revision_config_or_activation"),
    ("flag over config", '    if cli_path is not None:\n        return {"path": Path(os.path.expanduser(str(cli_path))), "error": None, "from_flag": True}\n'
     '    raw = config.get("cycle_status_json")',
     '    raw = config.get("cycle_status_json")\n    if cli_path is not None and raw is None:\n'
     '        return {"path": Path(os.path.expanduser(str(cli_path))), "error": None, "from_flag": True}',
     "test_config_key_activation_is_relative_to_the_config_and_the_flag_wins"),
    ("config-relative path", 'return {"path": resolve_path(config, raw.strip()), "error": None}',
     'return {"path": Path(raw.strip()), "error": None}',
     "test_config_key_activation_is_relative_to_the_config_and_the_flag_wins"),
    # Review round 1 (findings 1-16)
    ("#1 warnings validated strictly again", '    _cs_list(doc["warnings"], "warnings")\n',
     '    for index, warning in enumerate(_cs_list(doc["warnings"], "warnings")):\n'
     '        _cs_text(warning, CS_WARNING_RE, f"warnings[{index}]")\n', "test_warnings_are_advisory"),
    ("#1 requested_key_unsupervised form dropped", "|requested_key_unsupervised:[a-z][a-z0-9_-]*", "",
     "test_producer_generated_export"),
    ("#1 bare no_rows_selected form dropped", '|no_rows_selected)\\Z"', ')\\Z"', "test_producer_generated_export"),
    ("#1 unrecognized warnings not reported", "    if unrecognized:\n        out.append(", "    if False:\n        out.append(",
     "test_warnings_are_advisory"),
    ("#2 closure goal stage 0 rejected", '_cs_int(goal["stage"], f"{where}.closure_obligations.goal.stage", lo=0, hi=7)',
     '_cs_int(goal["stage"], f"{where}.closure_obligations.goal.stage", lo=1, hi=7)', "test_producer_generated_export"),
    ("#3 a bad row fails the document", "        try:\n            _cs_row(row, where)\n        except CycleStatusError as error:\n"
     '            problems.append({"code": "schema_violation", "detail": error.detail})\n        else:\n            problems.append(None)',
     "        _cs_row(row, where)\n        problems.append(None)", "test_rows_are_validated_one_by_one"),
    ("#3 unattributable row accepted",
     '            _cs_fail(where, "a row that is not an object with a valid repository_key cannot be attributed to a Mech")',
     '            problems.append({"code": "schema_violation", "detail": where})\n            continue',
     "test_reader_fails_closed"),
    ("#3 per-row future check dropped",
     '        if age(row["observed_at"]) < -CYCLE_STATUS_FUTURE_TOLERANCE_SECONDS or (\n'
     '                tick is not None and age(tick["observed_at"]) < -CYCLE_STATUS_FUTURE_TOLERANCE_SECONDS):',
     "        if False:", "test_rows_are_validated_one_by_one"),
    ("#3 future tick ignored",
     ' or (\n                tick is not None and age(tick["observed_at"]) < -CYCLE_STATUS_FUTURE_TOLERANCE_SECONDS):',
     ":", "test_rows_are_validated_one_by_one"),
    ("#3 producer stale flag ignored", '        elif row["status"]["stale"]:', "        elif False:",
     "test_rows_are_validated_one_by_one"),
    ("#3 per-row age ignored", '        elif age(row["observed_at"]) > limit:', "        elif False:",
     "test_rows_are_validated_one_by_one"),
    ("#3 no-fresh-row document check dropped", "    if stale and not fresh:", "    if False:",
     "test_rows_are_validated_one_by_one"),
    ("#3 non-ok row may carry state", '            _cs_fail(where, "a row that is not ok carries no state")', "            pass",
     "test_rows_are_validated_one_by_one"),
    ("#3 envelope observed_at not checked", "        consistent = claimed == oldest\n", "        consistent = True\n",
     "test_reader_fails_closed"),
    ("#3 unreadable row forces equality",
     "        consistent = oldest is None or (claimed is not None and claimed <= oldest)", "        consistent = claimed == oldest",
     "test_rows_are_validated_one_by_one"),
    ("#4 same-code unusable export refused", "        if bound.get(\"valid\") or bound_code != code:", "        if True:",
     "test_unusable_export_with_the_same_error_still_plans_and_clock_changes_refuse"),
    ("#4 usable-now export accepted", '    elif not bound.get("valid"):\n        problems.append(',
     '    elif False:\n        problems.append(',
     "test_unusable_export_with_the_same_error_still_plans_and_clock_changes_refuse"),
    ("#5 clock-changed gates accepted", "        if changed:", "        if False:",
     "test_unusable_export_with_the_same_error_still_plans_and_clock_changes_refuse"),
    ("#5 refused plan not marked stale", "        mark_plan_stale(run_dir, str(refused))", "        pass",
     "test_plan_binding_rejects_changed_revision_config_or_activation"),
    ("#5 verify-binding ignores plan/STALE", '    if os.path.lexists(run_dir / "plan" / PLAN_STALE_FILE):', "    if False:",
     "test_unusable_export_with_the_same_error_still_plans_and_clock_changes_refuse"),
    ("#5 successful plan keeps plan/STALE", "        (out / PLAN_STALE_FILE).unlink()", "        pass",
     "test_plan_binding_rejects_changed_revision_config_or_activation"),
    ("#5 plan written for another binding accepted",
     '    if (planned.get("state_revision"), planned.get("config_fingerprint")) != (',
     '    if False and (planned.get("state_revision"), planned.get("config_fingerprint")) != (',
     "test_plan_binding_rejects_changed_revision_config_or_activation"),
    ("#5 verify line not emitted",
     '            commands = [f"{verify_line} && {{"] + [f"  {line}" for line in commands] + ["}"]', "            pass",
     "test_plan_binding_rejects_changed_revision_config_or_activation"),
    ("#4 unusable binding brief shows a revision",
     '    if view.get("valid"):\n        bound = (f"- This brief is bound to goal-cycle state_revision',
     '    if True:\n        bound = (f"- This brief is bound to goal-cycle state_revision',
     "test_unusable_export_with_the_same_error_still_plans_and_clock_changes_refuse"),
    ("#4 verify-binding message for an unusable binding", '    if not bound.get("valid"):\n        return (f"binding ok: export unusable',
     '    if False:\n        return (f"binding ok: export unusable',
     "test_unusable_export_with_the_same_error_still_plans_and_clock_changes_refuse"),
    ("#5 verify-binding writes", '    run_dir = Path(run_dir)\n    if os.path.lexists(run_dir / "plan" / PLAN_STALE_FILE):',
     '    run_dir = Path(run_dir)\n    write_private_file(run_dir / "verify.log", "x")\n'
     '    if os.path.lexists(run_dir / "plan" / PLAN_STALE_FILE):',
     "test_unusable_export_with_the_same_error_still_plans_and_clock_changes_refuse"),
    ("#5 verify-binding without a plan", '    if not summary_path.is_file():\n        raise PlanRefused(',
     '    if False:\n        raise PlanRefused(', "test_plan_binding_rejects_changed_revision_config_or_activation"),
    ("#7 unresolved limit leaves backlog actions",
     '    if gate.get("pr_limit_reached") is None:\n        return ("The canonical open-PR limit check is unresolved',
     '    if False:\n        return ("The canonical open-PR limit check is unresolved',
     "test_supervisor_hold_and_open_pr_limit_leave_backlog_report_and_close_only"),
    ("#6 unknown latest tick ignored",
     '                    tick_unknown=tick is not None and (tick["phase"] == "unknown" or tick["blocker"] == "unknown"),',
     "                    tick_unknown=False,", "test_unknown_latest_tick_and_missing_stage_one_evidence_block_discovery"),
    ("#6 unknown tick blocker ignored", ' or tick["blocker"] == "unknown"),', "),",
     "test_unknown_latest_tick_and_missing_stage_one_evidence_block_discovery"),
    ("#6 new work ignores the tick", ' and not gate["tick_unknown"]\n', "\n",
     "test_unknown_latest_tick_and_missing_stage_one_evidence_block_discovery"),
    ("#7 supervisor hold leaves backlog actions",
     '    if gate.get("held_by_supervisor"):\n        return (f"The cycle supervisor holds this Mech',
     '    if False:\n        return (f"The cycle supervisor holds this Mech',
     "test_supervisor_hold_and_open_pr_limit_leave_backlog_report_and_close_only"),
    ("#7 reached limit leaves backlog actions",
     '    if gate.get("pr_limit_reached") is True:\n        return (f"Open non-draft PRs',
     '    if False:\n        return (f"Open non-draft PRs',
     "test_supervisor_hold_and_open_pr_limit_leave_backlog_report_and_close_only"),
    ("#7 stale drafts still advanced or split", "            elif restriction is not None:\n                stale_action = (",
     "            elif False:\n                stale_action = (",
     "test_supervisor_hold_and_open_pr_limit_leave_backlog_report_and_close_only"),
    ("#8 stage-1 evidence ignored", "\n                 and stage1_ok)", ")",
     "test_unknown_latest_tick_and_missing_stage_one_evidence_block_discovery"),
    ("#8 incomplete stage-1 inventory ignored",
     "\n                                     and stage1[\"issues\"] not in CS_STAGE1_INVENTORY_INCOMPLETE"
     "\n                                     and stage1[\"prs\"] not in CS_STAGE1_INVENTORY_INCOMPLETE))",
     "))", "test_unknown_latest_tick_and_missing_stage_one_evidence_block_discovery"),
    ("#9 excluded Mech's row not reported",
     '        if gate.get("routing") == "excluded (config)" and gate.get("export_rows"):', "        if False:",
     "test_excluded_or_held_mechs_and_the_export"),
    ("#10 stage 0 reported as no_stage", '        if row["stage"] == 0:', "        if False:",
     "test_stage_zero_legacy_stage_and_blocker_messages"),
    ("#10 stage-0 finding text", '    if reason == "pre_stage_1":', "    if False:",
     "test_stage_zero_legacy_stage_and_blocker_messages"),
    ("#11 excluded checked before held",
     '    if is_held_mech(mech, config):\n        gate.update(gated=False, routing="held (config)")\n        return gate\n'
     '    if key in set(view["excluded"]):\n        gate.update(gated=False, routing="excluded (config)")\n        return gate',
     '    if key in set(view["excluded"]):\n        gate.update(gated=False, routing="excluded (config)")\n        return gate\n'
     '    if is_held_mech(mech, config):\n        gate.update(gated=False, routing="held (config)")\n        return gate',
     "test_excluded_or_held_mechs_and_the_export"),
    ("#12 blocker code hidden", '        if gate.get("blocker_code") not in (None, "none"):', "        if False:",
     "test_stage_zero_legacy_stage_and_blocker_messages"),
    ("#13 gated list ignored for known Mechs",
     '    if gated_only is not None and key not in set(gated_only):\n        gate.update(gated=False, routing="not gated (cycle_gated_mechs)")',
     '    if False:\n        gate.update(gated=False, routing="not gated (cycle_gated_mechs)")',
     "test_cycle_gated_mechs_limits_gating_to_the_canary"),
    ("#13 gated list ignored for unseen Mechs", "    if isinstance(gated_only, list) and key not in set(gated_only):\n        return None",
     "    if False:\n        return None", "test_cycle_gated_mechs_limits_gating_to_the_canary"),
    ("#13 '*' narrows gating", '    if isinstance(raw, list) and any(isinstance(m, str) and m.strip() == "*" for m in raw):\n        return None',
     "    if False:\n        return None", "test_cycle_gated_mechs_limits_gating_to_the_canary"),
    ("#13 empty list gates nothing", "    return _cycle_names(raw) or None", "    return _cycle_names(raw)",
     "test_cycle_gated_mechs_limits_gating_to_the_canary"),
    ("#16 cycle config warnings without an export",
     '    if not isinstance(config.get("_cycle"), dict):\n        return []\n    out = []\n    raw_excluded',
     "    out = []\n    raw_excluded", "test_cycle_config_warnings_need_an_active_export"),
    # Fix round 2 (issues #132-#135, #137, #138)
    ("#132 lane cap decides the issue backlog",
     '    base = without_cycle(config)\n    discover_lane = has_role_routing(config) and mech_lane_label(mech, base,',
     '    base = config\n    discover_lane = has_role_routing(config) and mech_lane_label(mech, base,',
     "test_active_export_never_widens_the_issue_backlog"),
    ("#132 gate restriction ignored for the issue backlog", "    restricted = (None if restriction is None else",
     "    restricted = (None if True else", "test_active_export_never_widens_the_issue_backlog"),
    ("#132 writer claw resolves under a gate that forbids new work",
     '        if restricted:\n            action = restricted\n        elif capped:\n            action = ("Triage and resolve',
     '        if False:\n            action = restricted\n        elif capped:\n            action = ("Triage and resolve',
     "test_active_export_never_widens_the_issue_backlog"),
    ("#132 brief omits cycle triage-only backlogs", "    if cycle_triage:", "    if False:",
     "test_active_export_never_widens_the_issue_backlog"),
    ("#132 stalled or paused goal ignores the gate",
     "                restriction = cycle_backlog_restriction(cycle_gate(mech, config))\n"
     "                writer = (None if restriction is not None\n",
     "                restriction = None\n                writer = (None if restriction is not None\n",
     "test_active_export_never_widens_the_issue_backlog"),
    ("#132 watched path ignores the gate",
     "                restriction = cycle_backlog_restriction(cycle_gate(mech, config))\n"
     "                # A discover-lane Mech's discovery writer keeps its session",
     "                restriction = None\n                # A discover-lane Mech's discovery writer keeps its session",
     "test_active_export_never_widens_the_issue_backlog"),
    ("#133 observe keeps an earlier binding",
     "    remove_run_binding(run_dir)  # a reused --out keeps no earlier goal-cycle binding (#133)", "    pass",
     "test_reused_out_never_binds_findings_computed_without_the_view"),
    ("#133 findings not checked against the view", "    check_findings_binding(run_dir, bound)\n", "",
     "test_reused_out_never_binds_findings_computed_without_the_view"),
    ("#133 plan from other findings accepted", '    if planned.get("findings_sha256") != _sha256_bytes(',
     '    if False and planned.get("findings_sha256") != _sha256_bytes(',
     "test_reused_out_never_binds_findings_computed_without_the_view"),
    ("#133 bound plan accepted for an unbound run",
     '        if summary_path.is_file() and json.loads(summary_path.read_text()).get("cycle_binding"):', "        if False:",
     "test_reused_out_never_binds_findings_computed_without_the_view"),
    ("#134 verify line does not guard its block",
     '            commands = [f"{verify_line} && {{"] + [f"  {line}" for line in commands] + ["}"]',
     "            commands = [verify_line] + commands", "test_plan_binding_rejects_changed_revision_config_or_activation"),
    ("#135 unknown tick leaves backlog actions",
     '    if gate.get("tick_unknown"):\n        tick = gate.get("latest_tick") or {}\n        return (',
     '    if False:\n        tick = gate.get("latest_tick") or {}\n        return (',
     "test_supervisor_hold_and_open_pr_limit_leave_backlog_report_and_close_only"),
    ("#135 closure hold leaves backlog actions",
     '    if gate.get("closure_hold"):\n        return (f"Closure obligations hold the goal',
     '    if False:\n        return (f"Closure obligations hold the goal',
     "test_supervisor_hold_and_open_pr_limit_leave_backlog_report_and_close_only"),
    ("#135 closure hold forbids fixing the PR that closes it", '"until they are verified", True)',
     '"until they are verified", False)', "test_supervisor_hold_and_open_pr_limit_leave_backlog_report_and_close_only"),
    ("#137 nesting depth bound dropped", "    if _cs_too_deep(doc, CYCLE_STATUS_MAX_DEPTH):", "    if False:",
     "test_deeply_nested_json_is_an_unusable_export_not_a_crash"),
    ("#138 stage_count upper bound dropped", '_cs_int(row["stage_count"], f"{where}.stage_count", lo=4, hi=7)',
     '_cs_int(row["stage_count"], f"{where}.stage_count", lo=4)', "test_rows_are_validated_one_by_one"),
    ("#138 stage_count lower bound dropped", '_cs_int(row["stage_count"], f"{where}.stage_count", lo=4, hi=7)',
     '_cs_int(row["stage_count"], f"{where}.stage_count", hi=7)', "test_rows_are_validated_one_by_one"),
    # Issue #136 (owner decision 2026-12-01): discovery freshness bound and refresh before each discovery dispatch
    ("#136 discovery bound ignored at observe", "    discovery = eligible and fresh and refresh_ok",
     "    discovery = eligible and refresh_ok", "test_discovery_needs_cycle_evidence_at_most_30_minutes_old"),
    ("#136 refresh command not required for discovery", "    discovery = eligible and fresh and refresh_ok",
     "    discovery = eligible and fresh", "test_without_a_refresh_command_no_discovery_is_routed_or_dispatched"),
    ("#136 latest tick not part of the evidence", '    if tick is not None:\n        stamps.append(tick["observed_at"])',
     '    if False:\n        stamps.append(tick["observed_at"])', "test_discovery_needs_cycle_evidence_at_most_30_minutes_old"),
    ("#136 closure observations not part of the evidence",
     '    stamps += [item["observed_at"] for side in ("remote", "local") for item in closure[side]\n'
     '               if item["observed_at"] is not None]', "    stamps += []",
     "test_discovery_needs_cycle_evidence_at_most_30_minutes_old"),
    ("#136 newest observation used", "    return min(stamps, key=datetime.fromisoformat)",
     "    return max(stamps, key=datetime.fromisoformat)", "test_discovery_needs_cycle_evidence_at_most_30_minutes_old"),
    ("#136 discovery measured against the 6 h bound",
     "evidence = cycle_discovery_evidence(doc, problems, now, cycle_status_discovery_max_age_minutes(config))",
     "evidence = cycle_discovery_evidence(doc, problems, now, cycle_status_max_age_hours(config) * 60)",
     "test_discovery_needs_cycle_evidence_at_most_30_minutes_old"),
    ("#136 configured discovery bound ignored",
     "        return min(CYCLE_STATUS_DEFAULT_DISCOVERY_MAX_AGE_MINUTES, other)\n    return raw\n",
     "        return min(CYCLE_STATUS_DEFAULT_DISCOVERY_MAX_AGE_MINUTES, other)\n    return CYCLE_STATUS_DEFAULT_DISCOVERY_MAX_AGE_MINUTES\n",
     "test_discovery_needs_cycle_evidence_at_most_30_minutes_old"),
    ("#136 discovery bound above the non-discovery bound accepted",
     "    if not _cycle_positive_number(raw) or raw > other:", "    if not _cycle_positive_number(raw):",
     "test_discovery_bound_and_refresh_command_config_findings"),
    ("#136 fallback ignores a smaller non-discovery bound",
     "        return min(CYCLE_STATUS_DEFAULT_DISCOVERY_MAX_AGE_MINUTES, other)",
     "        return CYCLE_STATUS_DEFAULT_DISCOVERY_MAX_AGE_MINUTES",
     "test_discovery_bound_and_refresh_command_config_findings"),
    ("#136 non-positive discovery bound not reported",
     "    if not _cycle_positive_number(discovery_age):\n        out.append(", "    if False:\n        out.append(",
     "test_discovery_bound_and_refresh_command_config_findings"),
    ("#136 discovery bound above the non-discovery bound not reported", "    elif discovery_age > other_minutes:",
     "    elif False:", "test_discovery_bound_and_refresh_command_config_findings"),
    ("#136 missing refresh command not reported",
     '    if config.get("cycle_status_refresh_command") is None:\n        out.append(', "    if False:\n        out.append(",
     "test_without_a_refresh_command_no_discovery_is_routed_or_dispatched"),
    ("#136 malformed refresh command not reported",
     "    elif cycle_refresh_command(config) is None:\n        out.append(", "    elif False:\n        out.append(",
     "test_discovery_bound_and_refresh_command_config_findings"),
    ("#136 control characters accepted in the refresh argv", " or CYCLE_REFRESH_ARG_RE.search(arg)", "",
     "test_without_a_refresh_command_no_discovery_is_routed_or_dispatched"),
    ("#136 blank refresh program accepted", "not isinstance(raw[0], str) or not raw[0].strip():",
     "not isinstance(raw[0], str):", "test_without_a_refresh_command_no_discovery_is_routed_or_dispatched"),
    ("#136 idle stage action omits the discovery bound",
     '    if gate.get("discovery_eligible") and gate.get("discovery_evidence_fresh") is not True:\n'
     '        parts.append(f"Its goal-cycle evidence',
     '    if False:\n        parts.append(f"Its goal-cycle evidence',
     "test_discovery_needs_cycle_evidence_at_most_30_minutes_old"),
    ("#136 stale-evidence finding dropped",
     '        if gate.get("discovery_eligible") and gate.get("discovery_evidence_fresh") is not True:\n'
     '            bound = view.get("discovery_max_age_minutes")',
     '        if False:\n            bound = view.get("discovery_max_age_minutes")',
     "test_discovery_needs_cycle_evidence_at_most_30_minutes_old"),
    ("#136 idle discovery not marked as discovery work", '                    evidence["cycle_discovery"] = True',
     "                    pass", "test_discovery_dispatch_refreshes_the_export_then_checks_it_then_dispatches"),
    ("#136 absent-Mech discovery not marked as discovery work",
     '                        absent_evidence.update(stage_key=gate.get("stage_key"), cycle_discovery=True)',
     "                        pass", "test_discovery_needs_cycle_evidence_at_most_30_minutes_old"),
    ("#136 plain binding compares the discovery bound",
     "    return {key: value for key, value in gate.items() if key not in CYCLE_DISCOVERY_FRESHNESS_KEYS}",
     "    return gate", "test_plain_binding_keeps_the_six_hour_bound_and_discovery_mode_needs_30_minutes"),
    ("#136 discovery mode skips the bound", '    if stale:\n        raise PlanRefused(f"add_records discovery needs',
     '    if False:\n        raise PlanRefused(f"add_records discovery needs',
     "test_plain_binding_keeps_the_six_hour_bound_and_discovery_mode_needs_30_minutes"),
    ("#136 discovery mode accepts a claw without discovery work",
     '    if not mechs:\n        raise PlanRefused(f"claw {claw!r} has no add_records discovery work',
     '    if False:\n        raise PlanRefused(f"claw {claw!r} has no add_records discovery work',
     "test_plain_binding_keeps_the_six_hour_bound_and_discovery_mode_needs_30_minutes"),
    ("#136 --discovery ignored", "        return verify_discovery_binding(run_dir, bound, rebuilt, discovery_claw)",
     "        pass", "test_plain_binding_keeps_the_six_hour_bound_and_discovery_mode_needs_30_minutes"),
    ("#136 discovery pause moves the lane (widens other work)",
     'if mode == "discover" and not cycle_allows_discovery_lane(mech, config):',
     'if mode == "discover" and not cycle_allows_discovery(mech, config):',
     "test_a_discovery_pause_never_moves_the_mechs_other_work"),
    ("#136 absent Mech ready for discovery while paused",
     '                        and "discovery_supervisor" in claw_roles(config["claws"].get(primary))\n'
     '                        and cycle_allows_discovery(mech, config)):',
     '                        and "discovery_supervisor" in claw_roles(config["claws"].get(primary))):',
     "test_discovery_needs_cycle_evidence_at_most_30_minutes_old"),
    ("#136 plan keeps a discovery block whose evidence aged", "        if withheld:\n            dispatch += [",
     "        if False:\n            dispatch += [", "test_plan_withholds_a_discovery_block_whose_evidence_aged_past_the_bound"),
    ("#136 withheld block missing from DECISIONS.md when there are no user decisions",
     'withheld = [k for k, v in sorted((claw_summary or {}).items())', 'withheld = [] and [k for k, v in sorted((claw_summary or {}).items())',
     "test_plan_withholds_a_discovery_block_whose_evidence_aged_past_the_bound"),
    ("#136 discovery block without the refresh step",
     '            commands = ([f"{refresh_line} &&", f"{verify_line} --discovery {shlex.quote(str(key))} && {{"]',
     '            commands = ([f"{verify_line} --discovery {shlex.quote(str(key))} && {{"]',
     "test_discovery_dispatch_refreshes_the_export_then_checks_it_then_dispatches"),
    ("#136 discovery block checked in plain mode", 'f"{verify_line} --discovery {shlex.quote(str(key))} && {{"]',
     'f"{verify_line} && {{"]', "test_discovery_dispatch_refreshes_the_export_then_checks_it_then_dispatches"),
    ("#136 refresh exit status ignored", "    if result.returncode not in CYCLE_REFRESH_OK_EXIT_CODES:", "    if False:",
     "test_discovery_dispatch_refreshes_the_export_then_checks_it_then_dispatches"),
    ("#136 producer exit 3 (warnings) refused", "CYCLE_REFRESH_OK_EXIT_CODES = (0, 2, 3)",
     "CYCLE_REFRESH_OK_EXIT_CODES = (0,)", "test_discovery_dispatch_refreshes_the_export_then_checks_it_then_dispatches"),
    ("#136 refresh that rewrote nothing accepted",
     "    if after == before or after[4] < started - CYCLE_REFRESH_MTIME_SLACK_NS:", "    if False:",
     "test_discovery_dispatch_refreshes_the_export_then_checks_it_then_dispatches"),
    ("#136 refresh runs a changed config's command",
     '    if bound.get("config_fingerprint") != config_fingerprint(config):', "    if False:",
     "test_discovery_dispatch_refreshes_the_export_then_checks_it_then_dispatches"),
    ("#136 refresh runs for a stale plan", '    if os.path.lexists(Path(run_dir, "plan", PLAN_STALE_FILE)):',
     "    if False:", "test_discovery_dispatch_refreshes_the_export_then_checks_it_then_dispatches"),
    ("#136 refresh not run in the config's directory", 'cwd=config["_dir"]', "cwd=None",
     "test_discovery_dispatch_refreshes_the_export_then_checks_it_then_dispatches"),
    # Fix round for issues #142-#144 (re-review of d95482a, 2026-12-01)
    ("#142 idle Mech under a forbidding gate not handed back",
     "                    if writer:\n                        # #142: with an active export",
     "                    if False:\n                        # #142: with an active export",
     "test_active_export_never_widens_the_issue_backlog"),
    ("#142 hand-back writer taken from the capped routing",
     "discover_lane_writer(mech, by_mech, idle_base, live=live, issues=issues)\n"
     "                              if restriction is not None else None)",
     "discover_lane_writer(mech, by_mech, config, live=live, issues=issues)\n"
     "                              if restriction is not None else None)",
     "test_active_export_never_widens_the_issue_backlog"),
    ("#142 hand-back loses the brief's Triage-only Mechs rule",
     '                        evidence = dict(_handback_evidence(evidence, writer), mode=evidence.get("mode"),',
     '                        evidence = dict(evidence, writer_claw=writer, mode=evidence.get("mode"),',
     "test_active_export_never_widens_the_issue_backlog"),
    ("#143 producer-stale rows accepted (producer bound ignored)", '        elif row["status"]["stale"]:', "        elif False:",
     "test_producer_bound_decides_staleness_and_state_revision"),
    ("#143 discovery blocks not ordered after plain blocks",
     "key=lambda kv: (kv[0][0], bool(discovery_by_claw.get(kv[0][1])),", "key=lambda kv: (kv[0][0], False,",
     "test_discovery_dispatch_refreshes_the_export_then_checks_it_then_dispatches"),
    ("#143 DISPATCH.md header omits the producer bound",
     '                         f"The producer\'s `--max-age-seconds`, in this refresh command and in whatever wrote the export "',
     '                         f"The producer\'s bound is not stated "',
     "test_discovery_dispatch_refreshes_the_export_then_checks_it_then_dispatches"),
    ("#143 DISPATCH.md header omits that discovery blocks run last",
     '"Discovery blocks come after every plain block, and must be run after them: a discovery block\'s "',
     '"Blocks may run in any order: a discovery block\'s "',
     "test_discovery_dispatch_refreshes_the_export_then_checks_it_then_dispatches"),
    ("#144 DECISIONS.md says no user decisions above a withheld block",
     '            lines.append("No other user decisions in this run, but the withheld claw blocks below need you: refresh the "',
     '            lines.append("No user decisions required in this run.") or lines.append("No other user decisions in this run, but the withheld claw blocks below need you: refresh the "',
     "test_plan_withholds_a_discovery_block_whose_evidence_aged_past_the_bound"),
    ("#144 withheld brief and goal not marked", '            brief, goal = f"{mark}\\n\\n{brief}", mark', "            pass",
     "test_plan_withholds_a_discovery_block_whose_evidence_aged_past_the_bound"),
    # Fix for issues #145 and #139 (the export never moves a Mech's work to another claw, 2026-12-02)
    ("#145 idle owner under a forbidding gate taken from the capped routing",
     "                        m_owner = mech_owner(mech, by_mech, idle_base, live=live, issues=issues)",
     "                        m_owner = mech_owner(mech, by_mech, config, live=live, issues=issues)",
     "test_active_export_never_widens_the_issue_backlog"),
    ("#145 idle stage action under the lane cap alone not kept by the writer without the export",
     "                    if restriction is not None or base_key:", "                    if restriction is not None:",
     "test_lane_cap_alone_routes_a_capped_mechs_work_as_without_the_export"),
    ("#145 Stage-1 work under the lane cap alone given to a discovery-only writer",
     "                        m_owner = mech_owner(mech, by_mech, idle_base, live=live, issues=issues)",
     "                        m_owner = mech_owner(mech, by_mech, idle_base, live=live, issues=issues,\n"
     "                                             discovery=restriction is None)",
     "test_lane_cap_alone_routes_a_capped_mechs_work_as_without_the_export"),
    ("#139 stall not handed back under the lane cap alone",
     "                          else discover_lane_writer(mech, by_mech, goal_routing, live=live, issues=issues))",
     "                          else discover_lane_writer(mech, by_mech, config, live=live, issues=issues))",
     "test_lane_cap_alone_routes_a_capped_mechs_work_as_without_the_export"),
    ("#145 stall owner taken from the capped routing",
     "mech_owner(mech, by_mech, goal_routing, live=live, issues=issues), host, mech, evidence))",
     "mech_owner(mech, by_mech, config, live=live, issues=issues), host, mech, evidence))",
     "test_lane_cap_alone_routes_a_capped_mechs_work_as_without_the_export"),
    ("#132 stall hand-back ahead of a forbidding gate's restriction",
     "                writer = (None if restriction is not None\n"
     "                          else discover_lane_writer(mech, by_mech, goal_routing",
     "                writer = (None if False\n"
     "                          else discover_lane_writer(mech, by_mech, goal_routing",
     "test_active_export_never_widens_the_issue_backlog"),
    ("#139 stale draft not handed back under the lane cap alone",
     "                      else discover_lane_writer(mech, by_mech, stale_routing, live=live, issues=issues))",
     "                      else discover_lane_writer(mech, by_mech, config, live=live, issues=issues))",
     "test_lane_cap_alone_routes_a_capped_mechs_work_as_without_the_export"),
    ("#145 stale-draft owner taken from the capped routing",
     "mech_owner(mech, by_mech, stale_routing, live=live, issues=issues)",
     "mech_owner(mech, by_mech, config, live=live, issues=issues)",
     "test_active_export_never_widens_the_issue_backlog"),
    ("#132 stale-draft hand-back ahead of a forbidding gate's restriction",
     "            writer = (None if closure_key or restriction is not None", "            writer = (None if closure_key",
     "test_active_export_never_widens_the_issue_backlog"),
    ("#139 watched path not handed back under the lane cap alone",
     "                writer = (discover_lane_writer(mech, by_mech, watch_routing, live=live, issues=issues)",
     "                writer = (discover_lane_writer(mech, by_mech, config, live=live, issues=issues)",
     "test_lane_cap_alone_routes_a_capped_mechs_work_as_without_the_export"),
    ("#145 watched-path owner taken from the capped routing",
     "                mo = mech_owner(mech, by_mech, watch_routing, live=live, issues=issues) if mech else None",
     "                mo = mech_owner(mech, by_mech, config, live=live, issues=issues) if mech else None",
     "test_active_export_never_widens_the_issue_backlog"),
    ("#139 cycle-blocked Mech routed as without the export",
     '    return without_cycle(config) if gate is not None and not gate.get("blocked") else config',
     "    return without_cycle(config) if gate is not None else config",
     "test_lane_cap_alone_routes_a_capped_mechs_work_as_without_the_export"),
    ("#139 capped hand-back lists the Mech as triage-only",
     '            dict(evidence, mode=lane, lane_without_cycle="discover", writer_claw=writer))',
     '            dict(evidence, mode=lane, lane_without_cycle="discover", writer_claw=writer, triage_only=True))',
     "test_lane_cap_alone_routes_a_capped_mechs_work_as_without_the_export"),
    ("#139 capped hand-back worded and marked as discover-lane",
     '    if lane == "discover":\n        return "this discover-lane Mech\'s only writer"',
     '    if True:\n        return "this discover-lane Mech\'s only writer"',
     "test_lane_cap_alone_routes_a_capped_mechs_work_as_without_the_export"),
    # Fix for issue #147 (per-host stewardship claws: an idle gated Mech's stage action and hand-back take their owner
    # from the routing without the export, 2026-12-02)
    ("#147 lane cap alone: a discovery-only writer's stage action from the capped (host-preferring) routing",
     "                    if restriction is not None or base_key:",
     "                    if restriction is not None or (base_key and not is_discovery_only_claw(\n"
     '                            config["claws"].get(base_key))):',
     "test_per_host_stewardship_claws_never_split_a_gated_mechs_work"),
    ("#147 forbidding gate: the hand-back's owner from the capped (host-preferring) routing",
     "                    if restriction is not None or base_key:",
     "                    if (restriction is not None or base_key) and not writer:",
     "test_per_host_stewardship_claws_never_split_a_gated_mechs_work"),
]


def mutant(old, new):
    if SOURCE.count(old) != 1:
        raise SystemExit(f"anchor matches {SOURCE.count(old)} times, not once: {old[:70]!r}")
    module = types.ModuleType("fleet_ops_mutant")
    module.__file__ = str(SCRIPT)
    exec(compile(SOURCE.replace(old, new), str(SCRIPT), "exec"), module.__dict__)
    return module


def passes(test, module=None):
    original = tests.OPS
    if module is not None:
        tests.OPS = module
    try:
        result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(
            unittest.defaultTestLoader.loadTestsFromName(CLASS + test, tests))
    finally:
        tests.OPS = original
    return result.wasSuccessful()


baseline_ok = all(passes(test) for test in sorted({m[3] for m in MUTATIONS}))
print("baseline (unmutated):", "passes" if baseline_ok else "FAILS")
missed = 0
for name, old, new, test in MUTATIONS:
    caught = not passes(test, mutant(old, new))
    missed += not caught
    print(f"{name}: {'caught' if caught else 'MISSED'} ({test})")
sys.exit(0 if baseline_ok and not missed else 1)
