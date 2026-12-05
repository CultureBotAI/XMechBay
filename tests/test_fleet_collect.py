"""Synthetic collector tests: identities, coverage and observation-only probes.

Purpose: on-demand fleet table and local HTML dashboard PR; inputs are fixtures/mocks.
No SSH or live agent sessions; 2026-11-14.
"""

import ast
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / ".agents/skills/fleet-session-status/scripts/fleet_collect.py"
SPEC = importlib.util.spec_from_file_location("fleet_collect", SCRIPT)
COLLECTOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(COLLECTOR)
SID = "11111111-2222-4333-8444-555555555555"
SID2 = "22222222-3333-4444-8555-666666666666"


def process(pid, ppid, executable, tty="ttys001"):
    return {"pid": pid, "ppid": ppid, "executable": executable,
            "executable_path": executable, "tty": tty,
            "started_at": "2026-01-01T00:00:00+00:00", "age_seconds": 60,
            "errors": []}


def pane(pid=10, tty="ttys001", command="codex"):
    return {"pid": pid, "pane": "%1", "tty": tty, "tmux_session": "sample",
            "window": "example-project", "tmux_window_id": "@1", "pane_index": "0",
            "command": command, "cwd": "/srv/example-project"}


class IdentityTests(unittest.TestCase):
    def test_python39_syntax(self):
        ast.parse(SCRIPT.read_text(), feature_version=(3, 9))

    def test_process_age_and_start_are_distinct(self):
        rows, errors = COLLECTOR.parse_processes(
            "101 100 ttys001 2-03:04:05 Mon Jan  5 12:34:56 2026 /opt/bin/agy\n")
        self.assertFalse(errors)
        self.assertEqual(rows[101]["age_seconds"], 183845)
        self.assertTrue(rows[101]["started_at"].endswith("+00:00"))
        self.assertNotIn("args", rows[101])
        self.assertEqual(COLLECTOR.age_seconds("02:03"), 123)

    def test_metadata_errors_are_reported(self):
        rows, errors = COLLECTOR.parse_processes("broken\n")
        self.assertFalse(rows)
        self.assertEqual(errors, ["process_row_unparsed"])

    def test_allowlisted_explicit_resume_forms(self):
        for agent, text in (("agy", "agy --conversation=" + SID),
                            ("claude", "claude --resume=" + SID)):
            with self.subTest(text=text):
                self.assertEqual(COLLECTOR.argv_identity(text, agent)["session_id"], SID)

    def test_uuid_in_prompt_or_unknown_position_is_not_identity(self):
        for agent, text in (("agy", 'agy -p "use --conversation ' + SID + '"'),
                            ("codex", 'codex "resume ' + SID + '"'),
                            ("codex", "codex exec resume " + SID),
                            ("agy", "agy --unknown-flag --conversation=" + SID),
                            ("agy", "agy -c"), ("codex", "codex resume --last")):
            with self.subTest(text=text):
                self.assertIsNone(COLLECTOR.argv_identity(text, agent)["session_id"])

    def test_identity_changing_and_unknown_flags_invalidate_ids_in_either_order(self):
        for agent, launch in (("claude", "--resume=" + SID),
                              ("codex", "resume " + SID),
                              ("agy", "--conversation=" + SID)):
            for flag in ("--fork-session", "--fork-session=true", "--unknown-future-option", "--continue"):
                for args in (launch + " " + flag, flag + " " + launch):
                    with self.subTest(agent=agent, args=args):
                        self.assertIsNone(COLLECTOR.argv_identity(agent + " " + args, agent)["session_id"])

    def test_recognized_options_after_resume_are_checked(self):
        self.assertEqual(COLLECTOR.argv_identity("agy --conversation=" + SID + " --no-alt-screen", "agy")["session_id"], SID)
        self.assertIsNone(COLLECTOR.argv_identity("claude --resume=" + SID + " --model --fork-session", "claude")["session_id"])
        self.assertIsNone(COLLECTOR.argv_identity("claude --resume=" + SID + " --resume invalid", "claude")["session_id"])
        self.assertIsNone(COLLECTOR.argv_identity("claude --resume=" + SID + ' --prompt "example" --fork-session', "claude")["session_id"])

    def test_flat_positional_and_split_flag_ids_are_ambiguous(self):
        for agent, split in (("codex", ["resume", SID]),
                             ("agy", ["--conversation", SID]),
                             ("claude", ["--resume", SID]), ("claude", ["-r", SID])):
            separate_args = [agent] + split
            one_prompt_arg = [agent, " ".join(split)]
            self.assertEqual(" ".join(separate_args), " ".join(one_prompt_arg))
            with self.subTest(agent=agent, split=split):
                identities = COLLECTOR.parse_arguments(
                    "10 " + " ".join(one_prompt_arg) + "\n", {10: process(10, 1, agent)}, {10})
                self.assertIsNone(identities[10]["session_id"])
                self.assertFalse(identities[10]["session_id_inheritable"])

    def test_literal_quotes_and_backslashes_are_not_shell_interpreted(self):
        for option in ("'--resume=" + SID + "'", '"--resume=' + SID + '"',
                       "--resume=" + SID + "\\", "--resume=" + SID + " '"):
            with self.subTest(option=option):
                identity = COLLECTOR.argv_identity("claude " + option, "claude")
                self.assertEqual(identity["agent"], "claude")
                self.assertIsNone(identity["session_id"])
                self.assertFalse(identity["session_id_inheritable"])
                processes = {10: process(10, 1, "node"), 11: process(11, 10, "claude")}
                identities = {10: COLLECTOR.argv_identity("node /opt/bin/claude --resume=" + SID, "node"),
                              11: identity}
                self.assertIsNone(COLLECTOR.logical_agents(processes, identities)[0]["session_id"])

    def test_flat_ps_prompt_text_cannot_forge_an_id(self):
        processes = {10: process(10, 1, "agy")}
        identities = COLLECTOR.parse_arguments(
            "10 agy --prompt use --conversation " + SID + "\n", processes, {10})
        self.assertIsNone(identities[10]["session_id"])
        self.assertFalse(identities[10]["session_id_inheritable"])

    def test_any_prompt_option_declines_even_an_earlier_id(self):
        for agent, launch in (("agy", "--conversation=" + SID),
                              ("claude", "--resume=" + SID), ("codex", "resume " + SID)):
            for prompt in ("--prompt example", "--prompt=example", "--system-prompt use --resume " + SID):
                for args in (launch + " " + prompt, prompt + " " + launch):
                    with self.subTest(agent=agent, args=args):
                        self.assertIsNone(COLLECTOR.argv_identity(agent + " " + args, agent)["session_id"])

    def test_flat_value_boundaries_are_not_guessed(self):
        for value in ("--model example", "--config example", "--config=example", "--add-dir /srv/example"):
            for args in (value + " --conversation=" + SID,
                         "--conversation=" + SID + " " + value):
                with self.subTest(args=args):
                    self.assertIsNone(COLLECTOR.argv_identity("agy " + args, "agy")["session_id"])

    def test_known_node_cli_paths_are_verified_but_arbitrary_scripts_are_not(self):
        for path, expected in (("/opt/lib/node_modules/anthropic/claude-code/cli.js", "claude"),
                               ("/opt/lib/node_modules/@openai/codex/bin/codex.js", "codex"),
                               ("/srv/example/codex.js", None), ("/srv/example/cli.js", None)):
            with self.subTest(path=path):
                self.assertEqual(COLLECTOR.argv_identity("node " + path, "node")["agent"], expected)

    def test_raw_argv_and_unrequested_processes_never_serialize(self):
        processes = {10: process(10, 1, "agy")}
        identities = COLLECTOR.parse_arguments(
            "10 agy --conversation=" + SID + " --prompt PRIVATE_ARGUMENT\n11 unrelated SECRET\n",
            processes, {10})
        output = json.dumps(identities)
        self.assertNotIn("PRIVATE_ARGUMENT", output)
        self.assertNotIn("SECRET", output)
        self.assertEqual(set(identities), {10})

    def test_same_agent_wrapper_is_collapsed_and_id_inherited(self):
        processes = {10: process(10, 1, "node"), 11: process(11, 10, "claude")}
        identities = {10: COLLECTOR.argv_identity("node /opt/bin/claude --resume=" + SID, "node"),
                      11: COLLECTOR.argv_identity("claude", "claude")}
        rows = COLLECTOR.logical_agents(processes, identities)
        self.assertEqual([row["pid"] for row in rows], [11])
        self.assertEqual(rows[0]["session_id"], SID)

    def test_independent_agents_sharing_tty_are_not_collapsed(self):
        processes = {10: process(10, 1, "agy"), 11: process(11, 1, "agy")}
        self.assertEqual(len(COLLECTOR.logical_agents(processes, {})), 2)

    def test_native_child_agent_is_not_mistaken_for_launcher_duplicate(self):
        processes = {10: process(10, 1, "codex"), 11: process(11, 10, "codex")}
        self.assertEqual(len(COLLECTOR.logical_agents(processes, {})), 2)

    def test_native_child_does_not_inherit_its_native_parents_wrapper_id(self):
        processes = {10: process(10, 1, "node"), 11: process(11, 10, "claude"),
                     12: process(12, 11, "claude")}
        identities = {10: COLLECTOR.argv_identity("node /opt/bin/claude --resume=" + SID, "node")}
        rows = COLLECTOR.logical_agents(processes, identities)
        self.assertEqual([(row["pid"], row["session_id"]) for row in rows], [(11, SID), (12, None)])

    def test_nested_native_session_inherits_only_its_own_wrapper(self):
        processes = {10: process(10, 1, "node"), 11: process(11, 10, "claude"),
                     12: process(12, 11, "node"), 13: process(13, 12, "claude")}
        identities = {10: COLLECTOR.argv_identity("node /opt/bin/claude --resume=" + SID, "node"),
                      12: COLLECTOR.argv_identity("node /opt/bin/claude --resume=" + SID2, "node")}
        rows = COLLECTOR.logical_agents(processes, identities)
        self.assertEqual([(row["pid"], row["session_id"]) for row in rows], [(11, SID), (13, SID2)])

    def test_different_agent_runtime_is_an_inheritance_boundary(self):
        processes = {10: process(10, 1, "node"), 11: process(11, 10, "node"),
                     12: process(12, 11, "codex")}
        identities = {10: {"agent": "codex", "session_id": SID},
                      11: {"agent": "claude", "session_id": SID2}}
        rows = COLLECTOR.logical_agents(processes, identities)
        self.assertEqual([(row["pid"], row["session_id"]) for row in rows], [(10, SID), (11, SID2), (12, None)])

    def test_conflicting_ancestor_session_ids_are_unknown(self):
        processes = {10: process(10, 1, "node"), 11: process(11, 10, "codex")}
        identities = {10: {"agent": "codex", "session_id": SID},
                      11: {"agent": "codex", "session_id": SID2}}
        row = COLLECTOR.logical_agents(processes, identities)[0]
        self.assertIsNone(row["session_id"])
        self.assertIn("session_id_ambiguous", row["errors"])

    def test_unknown_native_options_cannot_restore_an_id_from_its_wrapper(self):
        processes = {10: process(10, 1, "node"), 11: process(11, 10, "claude")}
        identities = {10: COLLECTOR.argv_identity("node /opt/bin/claude --resume=" + SID, "node"),
                      11: COLLECTOR.argv_identity("claude --resume=" + SID + " --fork-session", "claude")}
        rows = COLLECTOR.logical_agents(processes, identities)
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["session_id"])

    def test_daemon_subcommands_are_not_agent_sessions(self):
        processes = {10: process(10, 1, "codex", "??")}
        identities = {10: COLLECTOR.argv_identity("codex app-server", "codex")}
        self.assertEqual(COLLECTOR.logical_agents(processes, identities), [])

    def test_codex_sandbox_helpers_of_a_session_are_not_agent_sessions(self):
        # A session's tool sandbox runs under the same executable name and tty,
        # directly or below a launcher. The quoted option mirrors the real shape.
        helper = 'codex sandbox -c example.policy="all" -c example.setting=1'
        for parents in ({11: 10, 12: 10}, {20: 10, 11: 20, 12: 20}):
            with self.subTest(parents=parents):
                processes = {10: process(10, 1, "codex")}
                processes.update({pid: process(pid, ppid, "node" if pid == 20 else "codex")
                                  for pid, ppid in parents.items()})
                identities = {10: COLLECTOR.argv_identity("codex --no-alt-screen", "codex"),
                              11: COLLECTOR.argv_identity(helper, "codex"),
                              12: COLLECTOR.argv_identity(helper, "codex")}
                self.assertTrue(identities[11]["helper"])
                self.assertFalse(identities[11]["service"])
                rows = COLLECTOR.logical_agents(processes, identities)
                self.assertEqual([row["pid"] for row in rows], [10])

    def test_sandbox_word_without_a_session_above_it_stays_visible(self):
        # Flat process text cannot tell the subcommand from a prompt that starts
        # with the same word, so a process with no session above it is kept.
        prompt = COLLECTOR.argv_identity("codex sandbox the flaky example tests", "codex")
        processes = {10: process(10, 1, "bash"), 11: process(11, 10, "codex")}
        self.assertEqual([row["pid"] for row in COLLECTOR.logical_agents(processes, {11: prompt})], [11])
        # A session above it on another tty is not corroboration either.
        processes = {10: process(10, 1, "codex"), 11: process(11, 10, "codex", "ttys002")}
        identities = {10: COLLECTOR.argv_identity("codex", "codex"), 11: prompt}
        self.assertEqual([row["pid"] for row in COLLECTOR.logical_agents(processes, identities)], [10, 11])
        # Nor is an agent of another kind.
        processes = {10: process(10, 1, "claude"), 11: process(11, 10, "codex")}
        identities = {10: COLLECTOR.argv_identity("claude", "claude"), 11: prompt}
        self.assertEqual([row["pid"] for row in COLLECTOR.logical_agents(processes, identities)], [10, 11])

    def test_helpers_of_a_session_whose_prompt_starts_with_sandbox_are_dropped(self):
        prompt = COLLECTOR.argv_identity("codex sandbox the flaky example tests", "codex")
        processes = {10: process(10, 1, "bash"), 11: process(11, 10, "codex"), 12: process(12, 11, "codex")}
        identities = {11: prompt, 12: COLLECTOR.argv_identity("codex sandbox -c example.setting=1", "codex")}
        self.assertEqual([row["pid"] for row in COLLECTOR.logical_agents(processes, identities)], [11])

    def test_sandbox_prompt_session_started_through_a_launcher_stays_visible(self):
        # The launcher carries the same words as its native child; it is that
        # session's own wrapper, not a session above it.
        words = "sandbox the flaky example tests"
        processes = {10: process(10, 1, "bash"), 11: process(11, 10, "node"), 12: process(12, 11, "codex"),
                     13: process(13, 12, "codex")}
        identities = {11: COLLECTOR.argv_identity("node /opt/lib/node_modules/@openai/codex/bin/codex.js " + words, "node"),
                      12: COLLECTOR.argv_identity("codex " + words, "codex"),
                      13: COLLECTOR.argv_identity("codex sandbox -c example.setting=1", "codex")}
        self.assertEqual(identities[11]["agent"], "codex")
        self.assertEqual([row["pid"] for row in COLLECTOR.logical_agents(processes, identities)], [12])

    def test_sandbox_option_and_other_agents_are_not_helpers(self):
        for text, agent in (("codex --sandbox read-only", "codex"), ("codex -s read-only", "codex"),
                            ("claude sandbox", "claude"), ("agy sandbox", "agy")):
            with self.subTest(text=text):
                identity = COLLECTOR.argv_identity(text, agent)
                self.assertFalse(identity.get("helper"))
                self.assertFalse(identity["service"])

    def test_only_agent_candidates_and_known_runtime_ancestors_get_argv_read(self):
        processes = {1: process(1, 0, "launchd"), 10: process(10, 1, "bash"),
                     11: process(11, 10, "node"), 12: process(12, 11, "codex"),
                     20: process(20, 1, "node", "ttys002")}
        self.assertEqual(COLLECTOR.candidate_pids(processes, []), {10, 11, 12})

    def test_terminal_hints_select_only_local_runtime_candidates(self):
        processes = {10: process(10, 1, "node"), 11: process(11, 1, "node", "ttys002"),
                     12: process(12, 1, "node", "??")}
        for hint in ({"title": "Claude session", "process_names": []},
                     {"title": "example-project", "process_names": ["node"]}):
            with self.subTest(hint=hint):
                self.assertEqual(COLLECTOR.candidate_pids(processes, [], [{"tty": "ttys001", **hint}]), {10})
        self.assertEqual(COLLECTOR.candidate_pids(processes, [], [{"tty": "ttys001", "title": "ordinary shell"}]), set())

    @patch.object(COLLECTOR, "MAX_RUNTIME_CANDIDATES", 1)
    def test_terminal_runtime_candidates_have_a_hard_cap(self):
        processes = {10: process(10, 1, "node"), 11: process(11, 1, "node")}
        tabs = [{"tty": "ttys001", "title": "Codex"}]
        self.assertEqual(COLLECTOR.candidate_pids(processes, [], tabs), {10})

    def test_cyclic_ancestry_terminates(self):
        processes = {10: process(10, 11, "bash"), 11: process(11, 10, "codex")}
        self.assertIsNone(COLLECTOR.pane_for_process(processes[11], [pane(99)], processes))


class ObservationTests(unittest.TestCase):
    def test_system_stats_returns_bounded_numeric_fields_without_paths(self):
        info = COLLECTOR.system_stats()
        self.assertEqual(set(info), {"arch", "cpu_count", "loadavg_1m", "disk_free_gib", "disk_total_gib"})
        if info["arch"] is not None:
            self.assertIsInstance(info["arch"], str)
        if info["cpu_count"] is not None:
            self.assertIsInstance(info["cpu_count"], int)
            self.assertGreaterEqual(info["cpu_count"], 1)
        if info["disk_free_gib"] is not None:
            self.assertGreaterEqual(info["disk_free_gib"], 0)
            self.assertGreater(info["disk_total_gib"], 0)

    @patch.object(COLLECTOR, "MAX_PANES", 2)
    def test_linked_memberships_do_not_consume_unique_pane_budget(self):
        aliases = [f"%1\t10\t/dev/ttys001\tview-{index:03}\t@1\tproject-a\t0\tcodex\t/srv/a"
                   for index in range(150)]
        second = "%2\t20\t/dev/ttys002\tfleet\t@2\tproject-b\t0\tagy\t/srv/b"
        rows, errors = COLLECTOR.parse_panes("\n".join(aliases + [second]))
        self.assertFalse(errors)
        self.assertEqual([row["pane"] for row in rows], ["%1", "%2"])
        self.assertEqual(len(rows[0]["tmux_sessions"]), 150)
        reversed_rows, errors = COLLECTOR.parse_panes("\n".join(list(reversed(aliases)) + [second]))
        self.assertFalse(errors)
        self.assertEqual(rows[0], reversed_rows[0])

    @patch.object(COLLECTOR, "MAX_PANES", 1)
    def test_unique_pane_cap_keeps_later_memberships_of_admitted_pane(self):
        text = ("%1\t10\t/dev/ttys001\tfleet\t@1\tproject-a\t0\tcodex\t/srv/a\n"
                "%2\t20\t/dev/ttys002\tfleet\t@2\tproject-b\t0\tagy\t/srv/b\n"
                "%1\t10\t/dev/ttys001\tviewer\t@1\tproject-a\t0\tcodex\t/srv/a\n")
        rows, errors = COLLECTOR.parse_panes(text)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tmux_sessions"], ["fleet", "viewer"])
        self.assertEqual(errors, ["tmux_panes_truncated"])

    def test_conflicting_identity_for_one_pane_cannot_attach_an_agent(self):
        text = ("%1\t10\t/dev/ttys001\tfleet\t@1\tproject-a\t0\tcodex\t/srv/a\n"
                "%1\t20\t/dev/ttys002\tviewer\t@1\tproject-a\t0\tcodex\t/srv/a\n")
        rows, errors = COLLECTOR.parse_panes(text)
        self.assertFalse(rows)
        self.assertEqual(errors, ["pane_rows_invalid"])
        self.assertIsNone(COLLECTOR.pane_for_process(process(11, 10, "codex"), rows,
            {10: process(10, 1, "bash"), 11: process(11, 10, "codex")}))

    def test_terminal_absence_does_not_call_osascript(self):
        class NeverRun:
            def run(self, *args, **kwargs):
                raise AssertionError("must not launch Terminal")
        self.assertEqual(COLLECTOR.terminal_tabs(NeverRun(), {}, set()), ([], ["terminal_not_running"]))

    def test_hidden_minimized_and_background_tabs_are_preserved(self):
        fake = {"tabs": [{"window_id": 5, "tab": 2, "tty": "ttys001", "selected": False,
                          "visible": False, "minimized": True, "title": "", "screen": ">", "errors": []}], "errors": []}
        class FakeRunner:
            def run(self, command, **kwargs):
                self.command = command
                return json.dumps(fake)
        processes = {1: process(1, 0, "Terminal")}
        processes[1]["executable_path"] = "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal"
        rows, errors = COLLECTOR.terminal_tabs(FakeRunner(), processes, {"ttys001"})
        self.assertFalse(errors)
        self.assertTrue(rows[0]["minimized"])
        self.assertFalse(rows[0]["selected"])

    def test_tmux_ancestry_precedes_a_terminal_viewer(self):
        processes = {10: process(10, 1, "bash"), 11: process(11, 10, "codex"),
                     20: process(20, 1, "tmux", "ttys002")}
        self.assertEqual(COLLECTOR.pane_for_process(processes[11], [pane(10)], processes)["pane"], "%1")
        self.assertIsNone(COLLECTOR.pane_for_process(processes[20], [pane(10)], processes))

    def test_screen_bytes_are_bounded(self):
        text, truncated = COLLECTOR.screen_tail("x" * 50000)
        self.assertTrue(truncated)
        self.assertLessEqual(len(text.encode()), COLLECTOR.MAX_SCREEN_BYTES)

    def test_lone_utf16_surrogate_does_not_crash_screen_tail(self):
        text, truncated = COLLECTOR.screen_tail("\udc00• Working on synthetic task\n>\n")
        self.assertFalse(truncated)
        self.assertIn("Working on synthetic task", text)

    def test_darwin_zombie_process_row_is_ignored_without_parse_error(self):
        ps_text = (
            "10 1 ttys001 01:00 Mon Jan 5 12:00:00 2026 /bin/bash\n"
            "99 1 ?? - - <defunct>\n"
            "100 10 ?? 00:00 - (python3) <defunct>\n"
        )
        rows, errors = COLLECTOR.parse_processes(ps_text)
        self.assertEqual(set(rows), {10})
        self.assertEqual(errors, [])

    def test_health_missing_invalid_and_valid_reports(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "health.json"
            self.assertIsNone(COLLECTOR.read_health(path)["report"])
            path.write_text('{"schema_version":1,"status":"ok"}')
            self.assertEqual(COLLECTOR.read_health(path)["error"], "health_report_invalid")
            path.write_text(json.dumps({"schema_version": 1, "observed_at": "2026-01-01T00:00:00Z",
                                        "status": "ok", "host": {}, "private_extra": "do not transport"}))
            health = COLLECTOR.read_health(path)
            self.assertIsNone(health["error"])
            self.assertNotIn("private_extra", health["report"])

    def test_health_symlink_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "health.json"
            real = Path(temporary) / "real.json"
            real.write_text("{}")
            path.symlink_to(real)
            self.assertEqual(COLLECTOR.read_health(path)["error"], "health_report_missing_or_unsupported")

    @patch.object(COLLECTOR, "discover_tmux_sockets", return_value=([], False))
    @patch.object(COLLECTOR.shutil, "which", return_value="/mock/tmux")
    @patch.object(COLLECTOR.Path, "is_file", return_value=False)
    def test_no_terminal_still_collects_tmux_without_any_input(self, is_file, which, discover):
        commands = []
        class FakeRunner:
            def run(self, command, **kwargs):
                commands.append(command)
                if command[0] == "/usr/bin/env":
                    return "10 1 ttys001 01:00 Mon Jan 5 12:00:00 2026 /bin/bash\n11 10 ttys001 00:59 Mon Jan 5 12:00:01 2026 /opt/bin/codex\n"
                if command[1:2] == ["list-panes"]:
                    return ("%1\t10\t/dev/ttys001\tsample\t@1\texample-project\t0\tcodex\t/srv/example-project\n"
                            "%1\t10\t/dev/ttys001\tviewer\t@1\texample-project\t0\tcodex\t/srv/example-project\n")
                if command[0] == "/bin/ps":
                    return "10 /bin/bash\n11 codex resume " + SID + "\n"
                if command[0] == "/usr/sbin/lsof":
                    return "p11\nfcwd\nn/srv/example-project\n"
                if command[1:2] == ["capture-pane"]:
                    return "synthetic screen\n>\n"
                raise AssertionError(command)
        report = COLLECTOR.collect(Path("/example/absent-health.json"), FakeRunner())
        self.assertEqual(len(report["sessions"]), 1)
        self.assertIn("system", report)
        self.assertEqual(report["sessions"][0]["target"]["transport"], "tmux")
        self.assertEqual(report["sessions"][0]["target"]["tmux_sessions"], ["sample", "viewer"])
        self.assertEqual(len([command for command in commands if command[1:2] == ["capture-pane"]]), 1)
        self.assertIsNone(report["sessions"][0]["session_id"])
        self.assertEqual(report["coverage"]["terminal"], "unavailable")
        self.assertEqual(report["coverage"]["tmux"], "complete")
        self.assertFalse(any("osascript" in command[0] for command in commands))
        self.assertFalse(any(word in {"send-keys", "paste-buffer", "kill", "do script"} for command in commands for word in command))
        self.assertNotIn("args", report["sessions"][0])

    @patch.object(COLLECTOR, "discover_tmux_sockets", return_value=([], False))
    @patch.object(COLLECTOR.shutil, "which", return_value="/mock/tmux")
    @patch.object(COLLECTOR.Path, "is_file", return_value=False)
    def test_codex_sandbox_helpers_do_not_hide_their_sessions_pane(self, is_file, which, discover):
        class FakeRunner:
            def run(self, command, **kwargs):
                if command[0] == "/usr/bin/env":
                    return ("10 1 ttys001 01:00 Mon Jan 5 12:00:00 2026 /bin/bash\n"
                            "11 10 ttys001 00:59 Mon Jan 5 12:00:01 2026 /opt/bin/codex\n"
                            "12 11 ttys001 00:30 Mon Jan 5 12:00:30 2026 /opt/example/codex\n"
                            "13 11 ttys001 00:30 Mon Jan 5 12:00:30 2026 /opt/example/codex\n")
                if command[1:2] == ["list-panes"]:
                    return "%1\t10\t/dev/ttys001\tsample\t@1\texample-project\t0\tcodex\t/srv/example-project\n"
                if command[0] == "/bin/ps":
                    helper = '/opt/example/codex sandbox -c example.policy="all" -c example.setting=1\n'
                    return "10 /bin/bash\n11 /opt/bin/codex --no-alt-screen\n12 " + helper + "13 " + helper
                if command[0] == "/usr/sbin/lsof":
                    return "p11\nfcwd\nn/srv/example-project\n"
                if command[1:2] == ["capture-pane"]:
                    return "synthetic screen\n>\n"
                raise AssertionError(command)
        report = COLLECTOR.collect(Path("/example/absent-health.json"), FakeRunner())
        self.assertEqual([row["pid"] for row in report["sessions"]], [11])
        row = report["sessions"][0]
        self.assertEqual(row["target"]["transport"], "tmux")
        self.assertIn("synthetic screen", row["screen"])
        self.assertNotIn("screen_shared_between_agents", row["errors"])

    @patch.object(COLLECTOR, "discover_tmux_sockets", return_value=([], False))
    @patch.object(COLLECTOR.shutil, "which", return_value="/mock/tmux")
    @patch.object(COLLECTOR.Path, "is_file", return_value=False)
    def test_linked_pane_without_verified_process_has_one_unknown_row(self, is_file, which, discover):
        class FakeRunner:
            def run(self, command, **kwargs):
                if command[0] == "/usr/bin/env":
                    return "10 1 ttys001 01:00 Mon Jan 5 12:00:00 2026 /bin/bash\n"
                if command[1:2] == ["list-panes"]:
                    return ("%1\t10\t/dev/ttys001\tsample\t@1\texample-project\t0\tcodex\t/srv/example-project\n"
                            "%1\t10\t/dev/ttys001\tviewer\t@1\texample-project\t0\tcodex\t/srv/example-project\n")
                if command[0] == "/bin/ps":
                    return "10 /bin/bash\n"
                raise AssertionError("Unverified identity must not trigger a screen probe: " + str(command))
        report = COLLECTOR.collect(Path("/example/absent-health.json"), FakeRunner())
        self.assertEqual(len(report["sessions"]), 1)
        row = report["sessions"][0]
        self.assertIsNone(row["pid"])
        self.assertEqual(row["screen"], "")
        self.assertEqual(row["errors"], ["agent_process_unverified"])
        self.assertEqual(row["target"]["tmux_sessions"], ["sample", "viewer"])

    @patch.object(COLLECTOR.shutil, "which", return_value=None)
    @patch.object(COLLECTOR.Path, "is_file", return_value=False)
    def test_standalone_terminal_node_agent_is_verified_and_its_screen_captured(self, is_file, which):
        commands = []
        class FakeRunner:
            def run(self, command, **kwargs):
                commands.append(command)
                if command[0] == "/usr/bin/env":
                    return ("1 0 ?? 02:00 Mon Jan 5 12:00:00 2026 /System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal\n"
                            "10 1 ttys001 01:00 Mon Jan 5 12:00:00 2026 /bin/zsh\n"
                            "11 10 ttys001 00:59 Mon Jan 5 12:00:01 2026 /opt/bin/node\n"
                            "99 1 ?? 02:00 Mon Jan 5 12:00:00 2026 /opt/bin/node\n")
                if command[0] == "/usr/bin/osascript":
                    wanted = json.loads(command[-1])
                    return json.dumps({"tabs": [{"window_id": 4, "tab": 2, "tty": "ttys001",
                                      "selected": False, "visible": False, "minimized": True,
                                      "title": "example-project", "process_names": ["zsh", "node"],
                                      "screen": "verified agent screen" if "ttys001" in wanted else "", "errors": []}], "errors": []})
                if command[0] == "/bin/ps":
                    if command[2] != "10,11":
                        raise AssertionError("argv probes must remain confined to positive Terminal candidates")
                    return "10 /bin/zsh\n11 node /opt/lib/node_modules/anthropic/claude-code/cli.js --resume=" + SID + "\n"
                if command[0] == "/usr/sbin/lsof":
                    return "p11\nfcwd\nn/srv/example-project\n"
                raise AssertionError(command)
        report = COLLECTOR.collect(Path("/example/absent-health.json"), FakeRunner())
        self.assertEqual(len(report["sessions"]), 1)
        row = report["sessions"][0]
        self.assertEqual((row["agent"], row["pid"], row["session_id"]), ("claude", 11, SID))
        self.assertEqual(row["target"]["transport"], "terminal")
        self.assertEqual(row["screen"], "verified agent screen")
        self.assertTrue(row["target"]["minimized"])
        terminal_calls = [command for command in commands if command[0] == "/usr/bin/osascript"]
        self.assertEqual([json.loads(command[-1]) for command in terminal_calls], [[], ["ttys001"]])
        self.assertEqual(report["coverage"]["agent_discovery"], "partial")
        self.assertIn("agent_discovery_partial", report["errors"])

    @patch.object(COLLECTOR.shutil, "which", return_value=None)
    @patch.object(COLLECTOR.Path, "is_file", return_value=False)
    def test_codex_sandbox_helpers_do_not_hide_their_sessions_screen(self, is_file, which):
        class FakeRunner:
            def run(self, command, **kwargs):
                if command[0] == "/usr/bin/env":
                    return ("1 0 ?? 02:00 Mon Jan 5 12:00:00 2026 /System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal\n"
                            "10 1 ttys001 01:00 Mon Jan 5 12:00:00 2026 /bin/zsh\n"
                            "11 10 ttys001 00:59 Mon Jan 5 12:00:01 2026 /opt/bin/codex\n"
                            "12 11 ttys001 00:30 Mon Jan 5 12:00:30 2026 /opt/example/codex\n"
                            "13 11 ttys001 00:30 Mon Jan 5 12:00:30 2026 /opt/example/codex\n")
                if command[0] == "/usr/bin/osascript":
                    wanted = json.loads(command[-1])
                    return json.dumps({"tabs": [{"window_id": 4, "tab": 1, "tty": "ttys001",
                                      "selected": True, "visible": True, "minimized": False,
                                      "title": "example-project", "process_names": ["zsh", "codex"],
                                      "screen": "verified agent screen" if "ttys001" in wanted else "", "errors": []}], "errors": []})
                if command[0] == "/bin/ps":
                    helper = '/opt/example/codex sandbox -c example.policy="all" -c example.setting=1\n'
                    return "10 /bin/zsh\n11 /opt/bin/codex --no-alt-screen\n12 " + helper + "13 " + helper
                if command[0] == "/usr/sbin/lsof":
                    return "p11\nfcwd\nn/srv/example-project\n"
                raise AssertionError(command)
        report = COLLECTOR.collect(Path("/example/absent-health.json"), FakeRunner())
        self.assertEqual([row["pid"] for row in report["sessions"]], [11])
        row = report["sessions"][0]
        self.assertEqual(row["agent"], "codex")
        self.assertEqual(row["screen"], "verified agent screen")
        self.assertNotIn("screen_shared_between_agents", row["errors"])

    @patch.object(COLLECTOR.shutil, "which", return_value=None)
    @patch.object(COLLECTOR.Path, "is_file", return_value=False)
    def test_unhinted_node_is_not_globally_inspected_and_discovery_is_partial(self, is_file, which):
        class FakeRunner:
            def run(self, command, **kwargs):
                if command[0] == "/usr/bin/env":
                    return "10 1 ?? 01:00 Mon Jan 5 12:00:00 2026 /opt/bin/node\n"
                raise AssertionError("an unhinted runtime must not trigger argv inspection")
        report = COLLECTOR.collect(Path("/example/absent-health.json"), FakeRunner())
        self.assertEqual(report["sessions"], [])
        self.assertEqual(report["coverage"]["processes"], "complete")
        self.assertEqual(report["coverage"]["agent_discovery"], "partial")

    @patch.object(COLLECTOR.shutil, "which", return_value=None)
    @patch.object(COLLECTOR.Path, "is_file", return_value=False)
    def test_title_hint_never_establishes_agent_or_uuid_without_argv_verification(self, is_file, which):
        class FakeRunner:
            def run(self, command, **kwargs):
                if command[0] == "/usr/bin/env":
                    return ("1 0 ?? 02:00 Mon Jan 5 12:00:00 2026 /System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal\n"
                            "10 1 ttys001 01:00 Mon Jan 5 12:00:00 2026 /opt/bin/node\n")
                if command[0] == "/usr/bin/osascript":
                    if json.loads(command[-1]):
                        raise AssertionError("unverified process must not get its screen captured")
                    return json.dumps({"tabs": [{"window_id": 4, "tab": 1, "tty": "ttys001",
                                      "title": "Claude --resume " + SID, "process_names": [], "screen": "", "errors": []}], "errors": []})
                if command[0] == "/bin/ps":
                    return "10 node /srv/example/ordinary-script.js --resume " + SID + "\n"
                raise AssertionError(command)
        report = COLLECTOR.collect(Path("/example/absent-health.json"), FakeRunner())
        self.assertEqual(report["sessions"], [])
        self.assertEqual(report["coverage"]["agent_discovery"], "complete")

    @patch.object(COLLECTOR, "MAX_SESSIONS", 1)
    @patch.object(COLLECTOR.shutil, "which", return_value=None)
    @patch.object(COLLECTOR.Path, "is_file", return_value=False)
    def test_logical_session_cap_is_explicit(self, is_file, which):
        class FakeRunner:
            def run(self, command, **kwargs):
                if command[0] == "/usr/bin/env":
                    return "10 1 ttys001 01:00 Mon Jan 5 12:00:00 2026 agy\n11 1 ttys002 01:00 Mon Jan 5 12:00:00 2026 agy\n"
                if command[0] == "/bin/ps":
                    return "10 agy -c\n11 agy -c\n"
                if command[0] == "/usr/sbin/lsof":
                    return "p10\nfcwd\nn/srv/example-project\n"
                raise AssertionError(command)
        report = COLLECTOR.collect(Path("/example/absent-health.json"), FakeRunner())
        self.assertEqual(len(report["sessions"]), 1)
        self.assertIn("session_inventory_truncated", report["errors"])
        self.assertEqual(report["coverage"]["processes"], "partial")

    def test_parse_processes_handles_five_token_zombies_and_whitespace_comm(self):
        ps_text = (
            "1 0 ?? 05:00 Mon Jan 5 12:00:00 2026 /sbin/launchd\n"
            "99 1 ?? - -\n"
            "100 1 ?? 00:01 - <defunct>\n"
            "105 1 ?? 01:00 Mon Jan 5 12:00:00 2026    \n"
        )
        rows, errors = COLLECTOR.parse_processes(ps_text)
        self.assertEqual(errors, [])
        self.assertIn(1, rows)
        self.assertIn(105, rows)
        self.assertEqual(rows[105]["executable"], "")
        self.assertNotIn(99, rows)
        self.assertNotIn(100, rows)

    def test_terminal_tabs_rejects_non_list_tab_errors(self):
        procs = {
            1: {"executable_path": "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal"},
        }

        class BadTabErrorsRunner:
            def run(self, command, **kwargs):
                return json.dumps({
                    "tabs": [{
                        "window_id": 1, "tab": 1, "tty": "ttys001",
                        "title": "codex", "process_names": ["codex"],
                        "screen": "x" * 20000, "errors": "not-a-list",
                    }],
                    "errors": [],
                })

        tabs, errors = COLLECTOR.terminal_tabs(BadTabErrorsRunner(), procs, {"ttys001"})
        self.assertEqual(tabs, [])
        self.assertEqual(errors, ["terminal_probe_failed"])

    def test_agy_skip_permissions_evidence_proves_true_false_and_rejects_spoofing(self):
        # Plain agy launches prove skip_permissions is False
        plain = COLLECTOR.argv_identity("agy --project sample-mech-1234abcd -c", "agy")
        self.assertIs(plain["skip_permissions"], False)

        # Standard agy-work launch proves skip_permissions is True
        agy_work = COLLECTOR.argv_identity(
            "agy --project sample-mech-1234abcd --dangerously-skip-permissions "
            "--conversation=11111111-1111-4111-8111-111111111111",
            "agy",
        )
        self.assertIs(agy_work["skip_permissions"], True)

        # Prompt flags, positional prompt text, option-value collision, quotes, or conflicting flags yield None
        spoof_cases = [
            "agy --project --dangerously-skip-permissions",
            "agy -p --dangerously-skip-permissions",
            "agy --prompt=--dangerously-skip-permissions",
            "agy explain --dangerously-skip-permissions",
            'agy --project "sample" --dangerously-skip-permissions',
            "agy --dangerously-skip-permissions --no-dangerously-skip-permissions",
        ]
        for cmd in spoof_cases:
            with self.subTest(cmd=cmd):
                self.assertIsNone(COLLECTOR.argv_identity(cmd, "agy")["skip_permissions"])

        # Non-agy agents return None for skip_permissions
        self.assertIsNone(
            COLLECTOR.argv_identity("claude --dangerously-skip-permissions", "claude")["skip_permissions"]
        )
        self.assertIsNone(
            COLLECTOR.argv_identity("codex --dangerously-bypass-approvals-and-sandbox", "codex")["skip_permissions"]
        )

        # Missing argv or conflicting wrapper/child evidence yields None
        procs = {
            10: {"pid": 10, "ppid": 1, "tty": "ttys001", "age_seconds": 60,
                 "started_at": "2026-01-01T00:00:00+00:00", "errors": [], "executable": "zsh", "executable_path": "/bin/zsh"},
            11: {"pid": 11, "ppid": 10, "tty": "ttys001", "age_seconds": 60,
                 "started_at": "2026-01-01T00:00:00+00:00", "errors": [], "executable": "agy", "executable_path": "/usr/local/bin/agy"},
            12: {"pid": 12, "ppid": 1, "tty": "ttys002", "age_seconds": 60,
                 "started_at": "2026-01-01T00:00:00+00:00", "errors": [], "executable": "agy", "executable_path": "/usr/local/bin/agy"},
        }
        identities = {
            10: COLLECTOR.argv_identity("zsh /usr/local/bin/agy --dangerously-skip-permissions", "zsh"),
            11: COLLECTOR.argv_identity("agy --project sample-mech", "agy"),
            # 12 intentionally missing from identities -> argv_identity_unavailable
        }
        # Wrapper True + child False conflicts -> None; pid 12 missing argv -> None
        logical = {row["pid"]: row for row in COLLECTOR.logical_agents(procs, identities)}
        self.assertIsNone(logical[11]["skip_permissions"])
        self.assertIsNone(logical[12]["skip_permissions"])

    @patch.object(COLLECTOR, "MAX_PANES", 1)
    def test_remain_on_exit_dead_pane_is_ignored_without_parse_error_or_budget_drain(self):
        # Exited remain-on-exit panes emit "dead" for #{?pane_dead,dead,#{pane_pid}}
        text = (
            "%44\tdead\t/dev/ttys019\tclaw-fleet\t@44\tprimary\t0\tpython3\t/srv/claw\n"
            "%44\tdead\t/dev/ttys019\txmb-view\t@44\tprimary\t0\tpython3\t/srv/claw\n"
            "%1\t10\t/dev/ttys001\tmechs\t@1\texample-project\t0\tcodex\t/srv/example-project\n"
        )
        rows, errors = COLLECTOR.parse_panes(text)
        self.assertEqual(errors, [])
        self.assertEqual([row["pane"] for row in rows], ["%1"])

        # Empty pid field without dead marker remains a parse error
        bad_rows, bad_errors = COLLECTOR.parse_panes(
            "%45\t\t/dev/ttys036\tclaw-secondary\t@45\tprimary\t0\tpython3\t/srv/claw\n"
        )
        self.assertEqual(bad_rows, [])
        self.assertEqual(bad_errors, ["tmux_row_unparsed"])

        # Conflicting dead + live rows for the same pane ID invalidate that pane
        conflict_rows, conflict_errors = COLLECTOR.parse_panes(
            "%44\tdead\t/dev/ttys019\tclaw-fleet\t@44\tprimary\t0\tpython3\t/srv/claw\n"
            "%44\t10\t/dev/ttys019\txmb-view\t@44\tprimary\t0\tpython3\t/srv/claw\n"
        )
        self.assertEqual(conflict_rows, [])
        self.assertEqual(conflict_errors, ["pane_rows_invalid"])

    def test_terminal_script_guards_null_tabs_window_id_and_tty(self):
        script = COLLECTOR.TERMINAL_SCRIPT
        self.assertIn("!windows || !Number.isInteger(windows.length) || windows.length < 0", script)
        self.assertIn("!tabs || !Number.isInteger(tabs.length) || tabs.length < 0", script)
        self.assertIn('typeof rawId !== "number" || !Number.isInteger(rawId) || rawId <= 0', script)
        self.assertIn('typeof rawTty !== "string" || !rawTty', script)
        self.assertIn('typeof rawScreen !== "string"', script)

        # Partial unreadable window reports terminal_window_unreadable while preserving readable tab screens
        fake = {
            "tabs": [{
                "window_id": 12, "tab": 1, "tty": "ttys009", "selected": True,
                "visible": True, "minimized": False, "title": "claude",
                "process_names": ["claude"], "processes_readable": True,
                "screen": "readable window screen", "errors": [],
            }],
            "errors": ["terminal_window_unreadable"],
        }
        class PartialTerminalRunner:
            def run(self, command, **kwargs):
                return json.dumps(fake)
        procs = {1: process(1, 0, "Terminal")}
        procs[1]["executable_path"] = "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal"
        rows, errors = COLLECTOR.terminal_tabs(PartialTerminalRunner(), procs, {"ttys009"})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["screen"], "readable window screen")
        self.assertEqual(errors, ["terminal_window_unreadable"])

        # Execute TERMINAL_SCRIPT against a pure synthetic Application mock via osascript or node (never touches Terminal)
        mock_body = (
            "const mockApplication = function(name) {\n"
            "  return {\n"
            "    running: function() { return true; },\n"
            "    windows: function() {\n"
            "      return [\n"
            "        { id: function() { return null; }, tabs: function() { return []; } },\n"
            "        { id: function() { return 7; }, tabs: function() { return null; } },\n"
            "        { id: function() { return 12; }, name: function() { return null; },\n"
            "          visible: function() { return true; }, miniaturized: function() { return false; },\n"
            "          tabs: function() {\n"
            "            return [\n"
            "              { tty: function() { return '/dev/ttys009'; }, selected: function() { return true; },\n"
            "                customTitle: function() { return null; }, processes: function() { return ['claude']; },\n"
            "                contents: function() { return null; } },\n"
            "              { tty: function() { return '/dev/ttys010'; }, selected: function() { return false; },\n"
            "                customTitle: function() { return 'ok'; }, processes: function() { return ['codex']; },\n"
            "                contents: function() { return 'synthetic live screen'; } }\n"
            "            ];\n"
            "          }\n"
            "        }\n"
            "      ];\n"
            "    }\n"
            "  };\n"
            "};\n"
            "function execHarness(argv) {\n"
            "  return (function(Application) {\n"
            + script
            + "\n    return run(argv);\n"
            "  })(mockApplication);\n"
            "}\n"
        )
        js_cmd = None
        if shutil.which("/usr/bin/osascript"):
            js_cmd = [
                "/usr/bin/osascript", "-l", "JavaScript", "-e",
                mock_body + "function run(argv) { return execHarness(argv); }\n",
                json.dumps(["ttys009", "ttys010"]),
            ]
        elif shutil.which("node"):
            js_cmd = [
                shutil.which("node"), "-e",
                mock_body + "process.stdout.write(execHarness(process.argv.slice(1)));\n",
                json.dumps(["ttys009", "ttys010"]),
            ]
        if js_cmd:
            proc = subprocess.run(js_cmd, capture_output=True, text=True, check=True, timeout=10)
            parsed = json.loads(proc.stdout)
            self.assertEqual([t["tty"] for t in parsed["tabs"]], ["ttys009", "ttys010"])
            self.assertEqual(parsed["tabs"][0]["screen"], "")
            self.assertEqual(parsed["tabs"][0]["errors"], ["terminal_screen_unreadable"])
            self.assertEqual(parsed["tabs"][1]["screen"], "synthetic live screen")
            self.assertEqual(parsed["tabs"][1]["errors"], [])
            self.assertIn("terminal_window_unreadable", parsed["errors"])

    def test_discover_tmux_sockets_filters_default_symlinks_unsafe_names_and_caps(self):
        with tempfile.TemporaryDirectory() as tmp:
            sock_dir = Path(tmp) / "tmux-test"
            sock_dir.mkdir(mode=0o700)
            sockets = []
            try:
                for name in ("default", "alt_server", "-badflag", "good.sock"):
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.bind(str(sock_dir / name))
                    sockets.append(s)
                (sock_dir / "regular_file").write_text("not a socket")
                (sock_dir / "sym_sock").symlink_to(sock_dir / "alt_server")
                names, truncated = COLLECTOR.discover_tmux_sockets(sock_dir)
                self.assertEqual(names, ["alt_server", "good.sock"])
                self.assertFalse(truncated)

                # Symlinked socket_dir itself is rejected
                sym_dir = Path(tmp) / "tmux-sym"
                sym_dir.symlink_to(sock_dir)
                self.assertEqual(COLLECTOR.discover_tmux_sockets(sym_dir), ([], False))

                # Relative TMUX_TMPDIR is rejected
                with patch.dict(os.environ, {"TMUX_TMPDIR": "relative/tmp"}, clear=False):
                    self.assertEqual(COLLECTOR.discover_tmux_sockets(), ([], False))

                with patch.object(COLLECTOR, "MAX_TMUX_SOCKETS", 1):
                    capped, was_truncated = COLLECTOR.discover_tmux_sockets(sock_dir)
                self.assertEqual(capped, ["alt_server"])
                self.assertTrue(was_truncated)

                # Group-readable (0o740) or group-writable directory is rejected
                os.chmod(sock_dir, 0o740)
                self.assertEqual(COLLECTOR.discover_tmux_sockets(sock_dir), ([], False))
            finally:
                for s in sockets:
                    s.close()

    @patch.object(COLLECTOR, "discover_tmux_sockets", return_value=(["alt_server", "stale_server"], False))
    @patch.object(COLLECTOR.shutil, "which", return_value="/mock/tmux")
    @patch.object(COLLECTOR.Path, "is_file", return_value=False)
    def test_multi_socket_tmux_disambiguates_colliding_pane_ids_and_ignores_stale_sockets(self, is_file, which, discover):
        commands = []
        class FakeRunner:
            def run(self, command, **kwargs):
                commands.append(command)
                if command[0] == "/usr/bin/env":
                    return (
                        "10 1 ttys001 01:00 Mon Jan 5 12:00:00 2026 /bin/bash\n"
                        "11 10 ttys001 00:59 Mon Jan 5 12:00:01 2026 /opt/bin/codex\n"
                        "20 1 ttys002 01:00 Mon Jan 5 12:00:00 2026 /bin/bash\n"
                        "21 20 ttys002 00:58 Mon Jan 5 12:00:02 2026 /opt/bin/claude\n"
                    )
                if command[1:2] == ["list-panes"]:
                    return "%0\t10\t/dev/ttys001\tdefault-sess\t@0\tdefault-win\t0\tcodex\t/srv/default-app\n"
                if command[1:4] == ["-L", "alt_server", "list-panes"]:
                    return (
                        "%0\t20\t/dev/ttys002\talt-sess\t@0\talt-win\t0\tclaude\t/srv/alt-app\n"
                        "%1\t30\t/dev/ttys003\talt-sess\t@1\tunverified-win\t0\tcodex\t/srv/unverified\n"
                    )
                if command[1:4] == ["-L", "stale_server", "list-panes"]:
                    raise COLLECTOR.ProbeFailure("not_running")
                if command[0] == "/bin/ps":
                    return "10 /bin/bash\n11 codex\n20 /bin/bash\n21 claude\n"
                if command[0] == "/usr/sbin/lsof":
                    return "p11\nfcwd\nn/srv/default-app\np21\nfcwd\nn/srv/alt-app\n"
                if command[1:2] == ["capture-pane"]:
                    return "default socket screen\n>\n"
                if command[1:4] == ["-L", "alt_server", "capture-pane"]:
                    return "alt socket screen\n>\n"
                raise AssertionError(command)

        report = COLLECTOR.collect(Path("/example/absent-health.json"), FakeRunner())
        self.assertEqual(report["coverage"]["tmux"], "complete")
        self.assertNotIn("tmux_probe_failed", report["errors"])
        self.assertEqual(len(report["sessions"]), 3)
        by_pid = {row["pid"]: row for row in report["sessions"]}
        self.assertEqual(by_pid[11]["screen"], "default socket screen\n>")
        self.assertNotIn("tmux_socket", by_pid[11]["target"])
        self.assertEqual(by_pid[11]["errors"], [])
        self.assertEqual(by_pid[21]["screen"], "alt socket screen\n>")
        self.assertEqual(by_pid[21]["target"]["tmux_socket"], "alt_server")
        self.assertEqual(by_pid[21]["target"]["pane"], "%0")
        self.assertEqual(by_pid[21]["errors"], [])
        self.assertEqual(by_pid[None]["target"]["tmux_socket"], "alt_server")
        self.assertEqual(by_pid[None]["target"]["pane"], "%1")
        self.assertEqual(by_pid[None]["errors"], ["agent_process_unverified"])

    @patch.object(COLLECTOR, "discover_tmux_sockets", return_value=(["alt_server"], False))
    @patch.object(COLLECTOR.shutil, "which", return_value="/mock/tmux")
    @patch.object(COLLECTOR.Path, "is_file", return_value=False)
    def test_named_socket_only_and_cross_socket_pane_cap_and_partial_errors(self, is_file, which, discover):
        # 1. Absent default server + live named socket -> complete with zero errors
        class NamedOnlyRunner:
            def run(self, command, **kwargs):
                if command[0] == "/usr/bin/env":
                    return "20 1 ttys002 01:00 Mon Jan 5 12:00:00 2026 /bin/bash\n"
                if command[1:2] == ["list-panes"]:
                    raise COLLECTOR.ProbeFailure("not_running")
                if command[1:4] == ["-L", "alt_server", "list-panes"]:
                    return "%0\t20\t/dev/ttys002\talt-sess\t@0\talt-win\t0\tbash\t/srv/alt\n"
                raise AssertionError(command)

        rep_named = COLLECTOR.collect(Path("/example/absent-health.json"), NamedOnlyRunner())
        self.assertEqual(rep_named["coverage"]["tmux"], "complete")
        self.assertNotIn("tmux_probe_failed", rep_named["errors"])

        # 2. Cross-socket MAX_PANES cap truncates second socket cleanly
        class CapRunner:
            def run(self, command, **kwargs):
                if command[0] == "/usr/bin/env":
                    return "10 1 ttys001 01:00 Mon Jan 5 12:00:00 2026 /bin/bash\n"
                if command[1:2] == ["list-panes"]:
                    return "%0\t10\t/dev/ttys001\tdef\t@0\tw\t0\tbash\t/srv/a\n"
                if command[1:4] == ["-L", "alt_server", "list-panes"]:
                    return "%0\t20\t/dev/ttys002\talt\t@0\tw\t0\tbash\t/srv/b\n"
                raise AssertionError(command)

        with patch.object(COLLECTOR, "MAX_PANES", 1):
            rep_cap = COLLECTOR.collect(Path("/example/absent-health.json"), CapRunner())
        self.assertEqual(rep_cap["coverage"]["tmux"], "partial")
        self.assertIn("tmux_panes_truncated", rep_cap["errors"])

        # 3. Default succeeds while named socket fails -> partial + tmux_probe_failed
        class MixedFailRunner:
            def run(self, command, **kwargs):
                if command[0] == "/usr/bin/env":
                    return "10 1 ttys001 01:00 Mon Jan 5 12:00:00 2026 /bin/bash\n"
                if command[1:2] == ["list-panes"]:
                    return "%0\t10\t/dev/ttys001\tdef\t@0\tw\t0\tbash\t/srv/a\n"
                if command[1:4] == ["-L", "alt_server", "list-panes"]:
                    raise COLLECTOR.ProbeFailure("probe_failed")
                raise AssertionError(command)

        rep_mix = COLLECTOR.collect(Path("/example/absent-health.json"), MixedFailRunner())
        self.assertEqual(rep_mix["coverage"]["tmux"], "partial")
        self.assertIn("tmux_probe_failed", rep_mix["errors"])

    @patch.object(COLLECTOR, "discover_tmux_sockets", return_value=([], False))
    @patch.object(COLLECTOR.shutil, "which", return_value="/mock/tmux")
    @patch.object(COLLECTOR.Path, "is_file", return_value=False)
    def test_absent_default_tmux_server_reports_not_running_without_error(self, is_file, which, discover):
        class NoServerRunner:
            def run(self, command, **kwargs):
                if command[0] == "/usr/bin/env":
                    return "10 1 ttys001 01:00 Mon Jan 5 12:00:00 2026 /bin/bash\n"
                if command[1:2] == ["list-panes"]:
                    raise COLLECTOR.ProbeFailure("not_running")
                raise AssertionError(command)

        report = COLLECTOR.collect(Path("/example/absent-health.json"), NoServerRunner())
        self.assertEqual(report["coverage"]["tmux"], "not_running")
        self.assertNotIn("tmux_probe_failed", report["errors"])

        # Runner.run strips TMUX, forces tmux -u without forcing LC_ALL=C (which breaks tab delimiters),
        # maps English and localized list-panes absent-server stderr to not_running,
        # and does not misclassify capture-pane on a socket named "list-panes".
        seen_envs = []
        seen_cmds = []

        def fake_subproc(stderr_bytes, returncode=1):
            def _run(cmd, stdout, stderr, timeout, check, **kwargs):
                seen_cmds.append(cmd)
                seen_envs.append(kwargs.get("env"))
                stderr.write(stderr_bytes)
                return type("Proc", (), {"returncode": returncode})()
            return _run

        runner = COLLECTOR.Runner()
        with patch.dict(os.environ, {"TMUX": "/tmp/tmux-501/alt_server,123,0", "LC_ALL": "en_US.UTF-8"}, clear=False):
            with patch.object(COLLECTOR.subprocess, "run", side_effect=fake_subproc(b"no server running on /tmp/tmux-501/default\n")):
                with self.assertRaisesRegex(COLLECTOR.ProbeFailure, "^not_running$"):
                    runner.run(["/opt/homebrew/bin/tmux", "list-panes", "-a", "-F", "#{pane_id}"])
            self.assertNotIn("TMUX", seen_envs[-1])
            self.assertEqual(seen_envs[-1].get("LC_ALL"), "en_US.UTF-8")
            self.assertEqual(seen_cmds[-1][:3], ["/opt/homebrew/bin/tmux", "-u", "list-panes"])

            # Existing -u flag is not duplicated
            with patch.object(COLLECTOR.subprocess, "run", side_effect=fake_subproc(b"no server running on /tmp/tmux-501/default\n")):
                with self.assertRaisesRegex(COLLECTOR.ProbeFailure, "^not_running$"):
                    runner.run(["/opt/homebrew/bin/tmux", "-u", "list-panes", "-a", "-F", "#{pane_id}"])
            self.assertEqual(seen_cmds[-1][:3], ["/opt/homebrew/bin/tmux", "-u", "list-panes"])

            with patch.object(COLLECTOR.subprocess, "run", side_effect=fake_subproc(b"error connecting to /tmp/tmux-501/stale (Connection refused)\n")):
                with self.assertRaisesRegex(COLLECTOR.ProbeFailure, "^not_running$"):
                    runner.run(["/opt/homebrew/bin/tmux", "-L", "stale", "list-panes", "-a", "-F", "#{pane_id}"])
            self.assertEqual(seen_cmds[-1][:5], ["/opt/homebrew/bin/tmux", "-u", "-L", "stale", "list-panes"])

            # Localized strerror() matches without forcing LC_ALL=C
            with patch.object(COLLECTOR.os, "strerror", side_effect=lambda code: "fichier absent" if code == COLLECTOR.errno.ENOENT else "refuse"):
                with patch.object(COLLECTOR.subprocess, "run", side_effect=fake_subproc(b"error connecting to /tmp/tmux-501/default (Fichier absent)\n")):
                    with self.assertRaisesRegex(COLLECTOR.ProbeFailure, "^not_running$"):
                        runner.run(["/opt/homebrew/bin/tmux", "list-panes", "-a", "-F", "#{pane_id}"])

            with patch.object(COLLECTOR.subprocess, "run", side_effect=fake_subproc(b"no server running on /tmp/tmux-501/list-panes\n")):
                with self.assertRaisesRegex(COLLECTOR.ProbeFailure, "^probe_failed$"):
                    runner.run(["/opt/homebrew/bin/tmux", "-L", "list-panes", "capture-pane", "-p", "-t", "%0", "-S", "-80"])

            with patch.object(COLLECTOR.subprocess, "run", side_effect=fake_subproc(b"permission denied\n")):
                with self.assertRaisesRegex(COLLECTOR.ProbeFailure, "^probe_failed$"):
                    runner.run(["/opt/homebrew/bin/tmux", "list-panes", "-a", "-F", "#{pane_id}"])


if __name__ == "__main__":
    unittest.main()
