"""Synthetic screens, roster file and fake-host tests of the session-roster skill; 2026-12-30."""

import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / ".agents/skills/session-roster/scripts/roster.py"
SPEC = importlib.util.spec_from_file_location("roster", SCRIPT)
ROSTER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ROSTER)

DIM, OFF, RULE = "\x1b[2m", "\x1b[0m", "─" * 60
CLAUDE_IDLE = "⏺ All done.\n✻ Baked for 3m 12s · done 9:41 AM\n%s\n❯\xa0\n%s\n  ⏵⏵ auto mode on (shift+tab to cycle)" % (RULE, RULE)
CLAUDE_BUSY = ("✶ Baking… (Run the test suite · 26m 4s · ↓ 12.1k tokens)\n  ⎿  Tip: a tip\n%s\n❯\xa0\n%s\n"
               "  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt" % (RULE, RULE))
CODEX_IDLE = "• Report complete.\n\n› %sAsk Codex to do anything%s\n\n  GPT-example high · projects/example" % (DIM, OFF)
CODEX_BUSY = "› look at the tests\n\n• Working (5m 3s • esc to interrupt)\n\n› %sAsk Codex to do anything%s\n\n  GPT-example high" % (DIM, OFF)
AGY_IDLE = "Done.\n%s\n>\n%s\n? for shortcuts          Gemini example · high" % (RULE, RULE)
AGY_BUSY = "⣾ Reading files\n%s\n>\n%s\nesc to cancel            Gemini example · high" % (RULE, RULE)
T0 = dt.datetime(2026, 1, 5, 10, 0, tzinfo=dt.timezone.utc)


def later(minutes):
    return T0 + dt.timedelta(minutes=minutes)


def seen(screen, **extra):
    return dict({"pid": 10, "agent_pid": 11, "agent": "claude", "screen": screen}, **extra)


def judged(screen, task=None, before=None, moment=T0, **extra):
    session = {"name": "writer", "host": "local", "pane": "%1", "pid": 10, "agent_pid": 11}
    if task:
        session["task"] = task
    return ROSTER.judge(session, seen(screen, **extra) if screen is not None else extra, before, moment)


class ScreenTests(unittest.TestCase):
    def state(self, screen):
        return ROSTER.read_screen(screen)["state"]

    def test_idle_and_busy_screens_of_the_three_agents(self):
        for name, screen, state in (("claude idle", CLAUDE_IDLE, "idle"), ("claude busy", CLAUDE_BUSY, "working"),
                                    ("codex idle", CODEX_IDLE, "idle"), ("codex busy", CODEX_BUSY, "working"),
                                    ("agy idle", AGY_IDLE, "idle"), ("agy busy", AGY_BUSY, "working")):
            with self.subTest(name):
                self.assertEqual(self.state(screen), state)

    def test_time_and_step_of_a_working_session(self):
        view = ROSTER.read_screen(CLAUDE_BUSY)
        self.assertEqual((view["busy_for"], view["said"]), ("26m 4s", "Run the test suite"))
        self.assertEqual(ROSTER.read_screen(CODEX_BUSY)["busy_for"], "5m 3s")

    def test_dialogs(self):
        for word, screen in (
                ("approval", "Do you want to proceed?\n❯ 1. Yes\n  2. No\n\nEsc to cancel · Tab to amend"),
                ("approval", "› run it\n\nWould you like to run the following command?\n› 1. Yes, proceed (y)\n  2. No (esc)\n"
                             "Press enter to confirm or esc to cancel"),
                ("approval", "Requesting permission for: npm view example\n> 1. Yes\n  2. No\nesc to cancel"),
                ("question", "Which colour?\n❯ 1. Red\n  2. Blue\nEnter to select · ↑/↓ to navigate · Esc to cancel"),
                ("trust", "Do you trust the files in this folder?\n❯ 1. Yes\n  2. No"),
                ("sign-in", "Select login method:\n❯ 1. Subscription\n  2. Console")):
            with self.subTest(screen):
                view = ROSTER.read_screen(screen)
                self.assertEqual(view["state"], "answer")
                self.assertTrue(view["detail"].startswith(word), view["detail"])

    def test_a_dialog_shows_what_it_asks_for(self):
        view = ROSTER.read_screen("⏺ Working on it.\nRequesting permission for: rm -rf build/old\n\nDo you want to proceed?\n> 1. Yes\n  2. No\nesc to cancel")
        self.assertIn("rm -rf build/old / Do you want to proceed?", view["detail"])
        self.assertNotIn("Yes", view["detail"])

    def test_a_question_in_plain_text_is_pointed_out(self):
        self.assertIn("ask something", ROSTER.read_screen(CLAUDE_IDLE.replace("All done.", "Version 2 or 3? I need\n  this to go on."))["notices"][0])
        self.assertEqual(ROSTER.read_screen("⏺ Which one?\n❯ the first\n⏺ Thank you.\n  It is changed.\n  And tested.\n" + CLAUDE_IDLE)["notices"], [])

    def test_short_dialog_below_a_message_of_the_operator_is_not_an_input_box(self):
        self.assertEqual(self.state("❯ clean up\nDo you want to proceed?\n❯ 1. Yes\n  2. No"), "answer")

    def test_words_of_a_dialog_in_the_conversation_are_not_a_dialog(self):
        plan = "⏺ The plan:\n  1. Yes to the fix\n  4. No installs\n  Do you want to proceed?\n"
        self.assertEqual(self.state(plan + CLAUDE_IDLE), "idle")
        self.assertEqual(self.state(plan + CLAUDE_BUSY), "working")

    def test_suggestion_placeholder_and_draft_in_the_input_box(self):
        box = "%s\n❯\xa0%s\n%s\n  ⏵⏵ auto mode on"
        dimmed = box % (RULE, DIM + "yes, merge it" + OFF, RULE)
        cursor = box % (RULE, "\x1b[7my\x1b[0;2mes, merge it" + OFF, RULE)
        draft = box % (RULE, "\x1b[38;2;200;2;2myes, merge it" + OFF, RULE)
        for name, screen, words in (("dimmed", dimmed, ""), ("cursor on a suggestion", cursor, ""), ("placeholder", CODEX_IDLE, ""),
                                    ("placeholder without colours", CODEX_IDLE.replace(DIM, "").replace(OFF, ""), ""),
                                    ("draft", draft, "unsent text"), ("without colours", box % (RULE, "yes, merge it", RULE), "maybe")):
            with self.subTest(name):
                view = ROSTER.read_screen(screen)
                self.assertEqual(view["state"], "idle")
                self.assertIn(words, view["detail"])
                self.assertEqual(bool(words), bool(view["detail"]))

    def test_limit_error_and_paused_goal(self):
        limit = "⏺ Work.\n  ⎿  You've hit your session limit · resets 3pm\n" + CLAUDE_IDLE.split("\n", 2)[2]
        self.assertEqual(ROSTER.read_screen(limit)["detail"], "usage limit: hit your session limit")
        self.assertEqual(self.state("■ stream disconnected before completion\n" + CODEX_IDLE.split("\n", 2)[2]), "trouble")
        self.assertEqual(ROSTER.read_screen(CODEX_IDLE + " · Goal paused (/goal resume)")["detail"], "Goal paused (/goal resume)")

    def test_an_old_error_far_above_does_not_count(self):
        self.assertEqual(self.state("API Error\n" + "⏺ later work\n" * 8 + CLAUDE_IDLE), "idle")

    def test_unreadable_screens_are_not_called_idle(self):
        for screen in ("", "\n\n", "$ ls\nexample.txt", "Loading"):
            with self.subTest(screen):
                self.assertEqual(self.state(screen), "unknown")

    def test_notices_and_hidden_address(self):
        view = ROSTER.read_screen("⏺ Signed in as sample.person" + "@" + "example.org\n" + CLAUDE_IDLE.split("\n", 1)[1] + "  2% until auto-compact")
        self.assertEqual(view["notices"], ["context almost full (2% left)"])
        self.assertEqual(view["said"], "Signed in as [account]")


class JudgeTests(unittest.TestCase):
    task = {"what": "Fix it", "done_marker": "WORK READY [0-9a-f]{40}", "since": "2026-01-05T09:00:00Z"}

    def test_idle_depends_on_the_task_and_its_end_marker(self):
        ready = "⏺ Pushed.\n  WORK READY 0123456789abcdef0123456789abcdef01234567\n" + CLAUDE_IDLE
        self.assertEqual(judged(CLAUDE_IDLE)["group"], "free")
        self.assertEqual(judged(CLAUDE_IDLE, self.task)["group"], "stopped")
        self.assertEqual(judged(ready, self.task)["group"], "finished")
        self.assertEqual(judged(ready.replace("cdef0123", "cdef\n  0123"), self.task)["group"], "stopped")
        self.assertEqual(judged(ready.replace("READY 0", "READY\n  0"), self.task)["group"], "finished")

    def test_the_instruction_itself_is_not_the_end_marker(self):
        asked = "❯ End with WORK READY <full commit>\n" + CLAUDE_IDLE
        self.assertEqual(judged(asked, self.task)["group"], "stopped")

    def test_a_marker_on_the_screen_does_not_finish_a_working_session(self):
        self.assertEqual(judged("WORK READY " + "a" * 40 + "\n" + CLAUDE_BUSY, self.task)["group"], "working")

    def test_process_checks(self):
        self.assertIn("another process", judged(CLAUDE_IDLE, pid=99)["text"])
        self.assertIn("agent has ended", judged("$ ", agent_pid=None)["text"])
        self.assertIn("restarted", judged(CLAUDE_IDLE, agent_pid=12)["notices"][0])
        self.assertEqual(judged(None, error="the pane is gone", gone=True)["group"], "trouble")
        self.assertEqual(judged(None, error="laptop-a cannot be read")["group"], "unknown")

    def test_duration_is_kept_while_the_state_lasts(self):
        first = judged(CLAUDE_BUSY, self.task)
        self.assertFalse(first["since_known"])
        second = judged(CLAUDE_BUSY.replace("26m 4s", "41m 9s"), self.task, {"writer": first}, later(15))
        self.assertEqual((second["since"], second["notices"]), (first["since"], []))
        third = judged(CLAUDE_BUSY.replace("26m 4s", "56m 9s"), self.task, {"writer": second}, later(30))
        self.assertEqual(third["notices"], ["no visible change for 30 min, maybe stuck"])
        fourth = judged(CLAUDE_IDLE, self.task, {"writer": third}, later(45))
        self.assertEqual((fourth["since"], fourth["since_known"]), (ROSTER.stamp(later(45)), True))

    def test_headline_and_changes(self):
        rows = [dict(judged(CLAUDE_IDLE), name="a"), dict(judged(CLAUDE_IDLE, self.task), name="b"), dict(judged(CLAUDE_BUSY), name="c"),
                dict(judged(None, error="no answer"), name="d")]
        text, counts = ROSTER.headline(rows)
        self.assertEqual(text, "4 sessions: 1 working, 2 idle (1 with an open task, 1 free), 1 not known.")
        self.assertEqual((counts["idle"], counts["total"]), (2, 4))
        before = {"a": dict(rows[0], group="working"), "b": rows[1], "c": rows[2], "e": rows[0]}
        self.assertEqual(ROSTER.changes(rows, before), ["a: working -> free", "d: new in the roster, not known", "e: no longer in the roster"])


class FileTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = self.folder / "private/roster.json"

    def run_main(self, *arguments):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ROSTER.main(["--roster", str(self.path)] + list(arguments))
        return code, out.getvalue(), err.getvalue()

    def fake_host(self, screen):
        """A PATH with a tmux and a ps that know one pane, %1, with a claude below a shell."""
        fake = self.folder / "bin"
        fake.mkdir(exist_ok=True)
        (self.folder / "screen").write_text(screen, encoding="utf-8")
        (self.folder / "calls").touch()
        (fake / "ps").write_text("#!/bin/sh\necho '10 1 ttys001 -bash'\necho '11 10 ttys001 /opt/example/claude'\necho '12 1 ttys002 codex'\n")
        (fake / "tmux").write_text(
            "#!/bin/sh\necho \"$1\" >> '%s/calls'\nline='10|0|%%1|work:writer|projects/example'\ncase \"$1 $4\" in\n"
            "'list-panes '*) echo \"$line\"; echo \"$line\";;\n'display-message %%1') echo \"$line\";;\n'capture-pane '*) cat '%s/screen';;\n"
            "*) echo \"can't find pane\"; exit 1;;\nesac\n" % (self.folder, self.folder))
        for name in ("ps", "tmux"):
            (fake / name).chmod(0o755)
        patch = mock.patch.dict(os.environ, {"PATH": "%s:%s" % (fake, os.environ["PATH"])})
        patch.start()
        self.addCleanup(patch.stop)

    def test_whole_course_on_a_fake_host(self):
        self.fake_host(CLAUDE_IDLE)
        self.assertEqual(self.run_main("init", "Example work")[0], 0)
        out = self.run_main("discover")[1]
        self.assertEqual(out.count("| %1 | work:writer | claude | 11 | projects/example |"), 1)
        self.assertIn("codex, PID 12 on ttys002", out)
        self.assertNotIn("PID 11 on", out)
        self.assertIn("added writer: claude, PID 11", self.run_main("add", "writer", "--pane", "%1", "--role", "only writer")[1])
        self.assertIn("the pane is gone", self.run_main("add", "other", "--pane", "%2")[2])
        self.assertIn("1 idle (1 free)", self.run_main("check")[1])
        self.assertEqual(self.run_main("assign", "writer", "Fix the importer", "--ref", "#41", "--done-marker", "READY [0-9a-f]{40}")[0], 0)
        self.assertIn("still has the task", self.run_main("assign", "writer", "Something else")[2])
        self.assertIn("still has the task", self.run_main("remove", "writer")[2])
        (self.folder / "screen").write_text(CLAUDE_BUSY, encoding="utf-8")
        out = self.run_main("check")[1]
        self.assertIn("writer: free -> working", out)
        self.assertIn("Fix the importer (#41)", out)
        self.assertRegex(self.run_main("check", "--brief")[1], r"^1 session: 1 working, 0 idle\. No change since \S+\.\n$")
        (self.folder / "screen").write_text("READY " + "a" * 40 + "\n" + CLAUDE_IDLE, encoding="utf-8")
        self.assertIn("1 finished, to check", self.run_main("check", "--brief")[1])
        self.assertEqual(self.run_main("close", "writer", "--result", "checked")[0], 0)
        self.assertIn("none; last: Fix the importer (#41)", self.run_main("check")[1])
        self.assertIn("WARNING", self.run_main("assign", "writer", "Next", "--done-marker", "READY [0-9a-f]{40}")[2])
        self.assertEqual(set((self.folder / "calls").read_text().split()), {"list-panes", "display-message", "capture-pane"})
        for name in ("roster.json", "roster.json.state.json"):
            self.assertEqual(stat.S_IMODE((self.path.parent / name).stat().st_mode), 0o600)

    def test_a_look_without_saving_and_an_unreachable_host(self):
        self.fake_host(CLAUDE_IDLE)
        self.run_main("init", "Example work")
        self.run_main("add", "writer", "--pane", "%1")
        self.run_main("check", "--no-save")
        self.assertFalse((self.path.parent / "roster.json.state.json").exists())
        with mock.patch.object(ROSTER, "run_on", side_effect=ROSTER.Problem("no answer within 60 seconds")):
            code, out, _ = self.run_main("check")
        self.assertEqual(code, 0)
        self.assertIn("0 idle, 1 not known", out)
        self.assertIn("local cannot be read: no answer within 60 seconds", out)

    def test_waiting_list_and_mistakes(self):
        self.assertIn("there is no roster", self.run_main("check")[2])
        self.run_main("init", "Example work")
        self.assertIn("exists already", self.run_main("init", "Example work")[2])
        self.assertIn("no session yet", self.run_main("check")[2])
        self.assertEqual(self.run_main("waiting", "--add", "May PR 57 be merged?")[1], "1. May PR 57 be merged?\n")
        self.assertIn("nothing on the list", self.run_main("waiting", "--clear", "PR 58")[2])
        self.assertEqual(self.run_main("waiting", "--clear", "pr 57")[1], "nothing waits on the owner\n")
        for name in ("-oProxyCommand=x", "somebody" + "@" + "laptop-a"):
            self.assertIn("not a bare host name", self.run_main("host", "other", "--ssh=" + name)[2])
            self.assertIn("not a bare host name", self.run_main("discover", "other", "--ssh=" + name)[2])
        self.assertIn("own id", self.run_main("add", "writer", "--pane", "writer")[2])

    def test_example_files(self):
        self.path = ROOT / "examples/session-roster.json"
        code, out, err = self.run_main("check", "--no-save", "--snapshot", str(ROOT / "examples/session-roster-snapshot.json"),
                                       "--now", "2026-01-05T10:00:00Z", "--json")
        self.assertEqual((code, err), (0, ""))
        report = json.loads(out)
        self.assertEqual({row["name"]: row["group"] for row in report["rows"]},
                         {"writer": "working", "reviewer": "finished", "helper": "free", "scout": "answer"})
        self.assertFalse((ROOT / "examples/session-roster.json.state.json").exists())


class ReadOnlyTests(unittest.TestCase):
    def test_the_program_has_no_way_to_type_or_start(self):
        source = SCRIPT.read_text(encoding="utf-8")
        for word in ("send-keys", "paste-buffer", "load-buffer", "new-window", "kill-", "respawn", "do script", "keystroke", "activate", "open -a"):
            self.assertNotIn(word, source)

    def test_terminal_is_read_only_while_it_runs(self):
        script = ROSTER.probe_script([{"window": 187}], "N")
        self.assertLess(script.index("Terminal.app/Contents/MacOS/Terminal"), script.index("osascript"))


if __name__ == "__main__":
    unittest.main()
