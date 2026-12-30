"""Synthetic screens, roster file and fake-host tests of the session-roster skill; 2026-12-30."""

import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / ".agents/skills/session-roster/scripts/roster.py"
SPEC = importlib.util.spec_from_file_location("roster", SCRIPT)
assert SPEC and SPEC.loader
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
BOX = "%s\n❯\xa0\n%s\n  ⏵⏵ auto mode on (shift+tab to cycle)" % (RULE, RULE)
CODEX_BOX = "\n› %sAsk Codex to do anything%s\n\n  GPT-example high · projects/example" % (DIM, OFF)
AGY_BOX = "\n%s\n>\n%s\n? for shortcuts          Gemini example · high" % (RULE, RULE)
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
        held = "› look\n\n• Working (5m 3s • esc to interrupt)\n\n• Queued follow-up inputs\n"
        for word, screen in (
                ("approval", "Do you want to proceed?\n❯ 1. Yes\n  2. No\n\nEsc to cancel · Tab to amend"),
                ("approval", "› run it\n\nWould you like to run the following command?\n› 1. Yes, proceed (y)\n  2. No (esc)\n"
                             "Press enter to confirm or esc to cancel"),
                ("approval", "Requesting permission for: npm view example\n> 1. Yes\n  2. No\nesc to cancel"),
                ("question", "Which colour?\n❯ 1. Red\n  2. Blue\nEnter to select · ↑/↓ to navigate · Esc to cancel"),
                ("question: Question 1/2 (2 unanswered) / Which branch?", "  Question 1/2 (2 unanswered)\n  Which branch?\n\n    1. main\n    2. dev\n\n› add a note\n\n"
                                           "  tab or esc to clear notes | enter to submit answer | esc to interrupt"),
                ("question", "  Question 1/1 (1 unanswered)\n  Which branch?\n\n› Type your answer (optional)\n\n  enter to submit answer | esc to interrupt"),
                ("question", "⏺ Two questions\n  ⇧← to answer\n" + BOX),
                ("approval", "┃ helper needs approval for Bash\n┃ rm -rf build\n┃ ctrl+k approve · alt+j manage" + AGY_BOX),
                ("approval", "Allow creation of examples/report.md?\n❯ Yes, allow\n  No, deny\n\n  Enter to confirm · Esc to cancel"),
                ("question: Continue", "Continue with the sandbox off?\n❯ Yes\n  No\n\n  Esc to cancel · Enter to confirm"),
                ("question: ", "❯ plan the fix\n⏺ I have a plan.\n Would you like to proceed?\n\n ❯ 1. Yes, and auto-accept edits\n   2. No, keep planning"),
                ("question", "? Which branch?\n> main\n  dev\n\n  ↑/↓ Navigate · enter Select"),
                ("question: Which branch should I use?", held + "  Which branch should I use?\n  › 1. main\n    2. dev\n    enter submit   ⌃] skip   ⇧→ main prompt"),
                ("question: Which branch should I use?", held + "  Which branch should I use?\n  › 1. main\n    2. dev\n    enter submit   ⌃] skip\n" + CODEX_BOX),
                ("question", held + "  ? Which branch should I use?\n    ⇧← to answer\n" + CODEX_BOX),
                ("approval: Reviewing 1 approval request", held + "  ↳ also check the tests\n\n• Reviewing 1 approval request (1m 2s • esc to interrupt)\n" + CODEX_BOX),
                ("question: Which branch should I use?", held + "  ? Which branch should I use?\n    ⇧← to\n    answer\n" + CODEX_BOX),
                ("question: 5 questions", "› look\n\n• Ran the tests\n  + 1 line\n\n• Working (5m 3s • esc to interrupt)\n\n• Queued follow-up inputs\n  ? 5 questions\n    ⇧← to answer\n" + CODEX_BOX),
                ("trust", "Do you trust the files in this folder?\n❯ 1. Yes\n  2. No"),
                ("sign-in", "Select login method:\n❯ 1. Subscription\n  2. Console")):
            with self.subTest(screen):
                view = ROSTER.read_screen(screen)
                self.assertEqual(view["state"], "answer")
                self.assertTrue(view["detail"].startswith(word), view["detail"])
                self.assertNotIn("auto mode", view["detail"])

    def test_a_dialog_shows_what_it_asks_for(self):
        view = ROSTER.read_screen("⏺ Working on it.\nRequesting permission for: rm -rf build/old\n\nDo you want to proceed?\n> 1. Yes\n  2. No\nesc to cancel")
        self.assertIn("rm -rf build/old / Do you want to proceed?", view["detail"])
        self.assertNotIn("Yes", view["detail"])

    def test_a_question_in_plain_text(self):
        asking = CLAUDE_IDLE.replace("All done.", "Which version, 2 or 3? I need\n  this to go on.")
        self.assertIn("Which version, 2 or 3?", ROSTER.read_screen(asking)["detail"])
        self.assertIn("confirm", ROSTER.read_screen("⏺ It is ready.\n  Please confirm that I should push it.\n" + BOX)["detail"])
        for hint in ("  new task? /clear to save 141.5k …", " " * 30 + "Ready to update?", "∷ Want a tip?"):
            self.assertEqual(ROSTER.read_screen("⏺ Done.\n%s\n%s" % (hint, BOX))["detail"], "", hint)
        self.assertEqual(ROSTER.read_screen("⏺ Which one?\n❯ the first\n⏺ Thank you.\n  It is changed.\n  And tested.\n" + BOX)["detail"], "")

    def test_short_dialog_below_a_message_of_the_operator_is_not_an_input_box(self):
        self.assertEqual(self.state("❯ clean up\nDo you want to proceed?\n❯ 1. Yes\n  2. No"), "answer")

    def test_words_of_a_dialog_in_the_conversation_are_not_a_dialog(self):
        plan = "⏺ The plan:\n  1. Yes to the fix\n  4. No installs\n  Do you want to proceed?\n"
        self.assertEqual(self.state(plan + CLAUDE_IDLE), "idle")
        self.assertEqual(self.state(plan + CLAUDE_BUSY), "working")

    def test_more_kinds_of_work(self):
        plan = "✶ Fixing… (26m 4s · ↓ 12.1k tokens)\n  ⎿  ✔ one\n" + "     ◻ another\n" * 12
        codex = "› look\n\n• Working (5m 3s • esc to interrupt)\n"
        helpers = " · esc to interrupt\n  ● main\n" + "  ○ reviewer  2m 3s · ↓ 20k tokens\n" * 8
        for name, screen in (
                ("goal of Codex", "• Batch 8 reviewed\n" + CODEX_BOX + " · Pursuing goal (3h 1m)"),
                ("goal of Claude", "⏺ Batch 3 done.\n◎ /goal active (2h)\n" + BOX),
                ("helpers in the background", "⏺ Three reviewers run.\n✻ Waiting for 3 background agents to finish\n" + BOX),
                ("task of Antigravity", "Running validation" + AGY_BOX + " · 1 task(s)"),
                ("long plan below the spinner", plan + BOX),
                ("spinner with any text", "⏺ Go.\n✶ pytest on the importer, the exporter and every test that names one of the two formats by name… (26m 4s · ↓ 1k tokens)\n" + BOX),
                ("message that waits, Claude", "✶ Baking… (26m 4s)\n\n❯ also run the tests\n  Press up to edit queued messages\n" + BOX),
                ("message that waits, Codex", codex + "\n• Queued follow-up inputs\n  ↳ is it ready ?\n    › 1. Yes, proceed (y)\n" + CODEX_BOX),
                ("message that waits, with its key hint", codex + "\n• Queued follow-up inputs\n  ↳ make sure to answer issue 5\n    ⇧← edit last queued message\n" + CODEX_BOX),
                ("status line broken by a narrow pane", "• Go.\n\n◦ Running pytest on the importer (5m 3s • esc\nto interrupt)\n" + CODEX_BOX),
                ("spinner broken by a narrow pane", "⏺ Go.\n✶ Running the long step name that wraps\n  before its end… (2m 14s)\n" + BOX),
                ("output of two lines", codex + "  └ cd projects/example && pytest\n    tests/test_b.py\n" + CODEX_BOX),
                ("other words and mark", "◦ Checking the importer (second pass) (1h 3m 9s • esc to interrupt)\n" + CODEX_BOX),
                ("paused goal, but a running turn", codex + CODEX_BOX + " · Goal paused (/goal resume)"),
                ("list of helpers below the box", "✶ Baking… (26m 4s · ↓ 12.1k tokens)\n" + BOX + helpers)):
            with self.subTest(name):
                self.assertEqual(self.state(screen), "working")

    def test_views_that_hide_the_state(self):
        for name, screen in (("transcript", "❯ run it\n⏺ Running.\n%s\n  Showing detailed transcript · ctrl+o to toggle · ctrl+e to show all" % RULE),
                             ("settings", "❯ /usage\n%s\n  Settings:  Status   Config   Usage\n  Current session\n  Esc to cancel" % RULE)):
            with self.subTest(name):
                self.assertEqual(self.state(screen), "unknown")

    def test_suggestion_placeholder_and_draft_in_the_input_box(self):
        box = "%s\n❯\xa0%s\n%s\n  ⏵⏵ auto mode on"
        dimmed = box % (RULE, DIM + "yes, merge it" + OFF, RULE)
        cursor = box % (RULE, "\x1b[7my\x1b[0;2mes, merge it" + OFF, RULE)
        long = box % (RULE, DIM + "yes, merge it" + OFF + "\n  " + DIM + "and tell me" + OFF, RULE)
        draft = box % (RULE, "\x1b[38;2;200;2;2myes, merge it" + OFF, RULE)
        for name, screen, words in (("dimmed", dimmed, ""), ("cursor on a suggestion", cursor, ""), ("two lines", long, ""), ("placeholder", CODEX_IDLE, ""),
                                    ("placeholder without colours", CODEX_IDLE.replace(DIM, "").replace(OFF, ""), ""),
                                    ("draft", draft, "unsent text"), ("without colours", box % (RULE, "yes, merge it", RULE), "maybe"),
                                    ("a list", box % (RULE, "1. check\n  2. run", RULE), "maybe")):
            with self.subTest(name):
                view = ROSTER.read_screen(screen)
                self.assertEqual(view["state"], "idle")
                self.assertIn(words, " ".join(view["notices"]))
                self.assertEqual(bool(words), bool(view["notices"]))

    def test_stops(self):
        limit = "  ⎿  You've hit your session limit · resets 3pm\n"
        for words, screen in (
                ("usage limit: You've hit your session limit", "⏺ Work.\n" + limit + BOX),
                ("usage limit", "⏺ Work.\n" + limit + "✻ Baked for 3m\n  5 tasks (2 done, 3 open)\n" + "  ◻ another\n" * 5 + BOX),
                ("usage limit: You're out of extra usage", "  ⎿  You're out of extra usage · resets 3pm\n" + BOX),
                ("usage limit: Credit balance", "⏺ Credit balance is too low\n" + BOX),
                ("usage limit: Individual quota", "Individual quota reached. Resets in 3h." + AGY_BOX),
                ("sign-in", "⏺ Login expired · Please run /login\n" + BOX),
                ("sign-in", "⏺ Invalid API key · Please run /login\n" + BOX),
                ("error: Selected model is at capacity", "■ Selected model is at capacity. Please try a different model.\n" + CODEX_BOX),
                ("error: stream disconnected", "■ stream disconnected before completion\n" + CODEX_BOX),
                ("error: There was a network issue", "There was a network issue connecting to the server." + AGY_BOX),
                ("usage limit: You've hit your usage limit", "■ You've hit your usage limit. Try later.\n" + CODEX_BOX + " · Pursuing goal (3h 1m)"),
                ("error: API Error: 529", "⏺ API Error: 529 Overloaded\n◎ /goal active (2h)\n" + BOX),
                ("usage limit: Session limit", "⏺ Work.\n  ⎿  Session limit reached ∙ resets 3pm\n" + BOX),
                ("error: API Error: Unable to connect to API", "⏺ Pushed.\n  Ran 5 shell commands\n∷ API Error: Unable to connect to API: certificate verification\n  failed. If it is a\n"
                                                               "  proxy, see the documentation\n  new task? /clear to save 141.5k … · ✘ Auto-update failed\n" + BOX),
                ("error: Unable to connect", "⏺ Unable to connect to API. Check your internet connection\n" + BOX),
                ("error: API Error (529)", "  ⎿  API Error (529) overloaded\n" + BOX),
                ("error: API Error (529)", "⏺ API Error (529) overloaded\n" + BOX),
                ("error: Connection error", "∷ Connection error\n" + BOX),
                ("usage limit: Individual quota", "Individual quota reached. Resets in 3h.\nRun /usage for details." + AGY_BOX),
                ("Goal paused", "• Report.\n" + CODEX_BOX + " · Goal paused (/goal resume)")):
            with self.subTest(screen):
                view = ROSTER.read_screen(screen)
                self.assertEqual((view["state"], view["detail"][:len(words)]), ("trouble", words))

    def test_ordinary_words_are_not_a_state(self):
        for screen in ("API Error\n" + "⏺ later work\n" * 8 + BOX, "⏺ The client now retries after an API Error.\n" + BOX,
                       "⏺ Test 'rate limit reached' passes.\n" + BOX, "⏺ The function is no longer overloaded.\n" + BOX,
                       "⏺ API error handling is done.\n" + BOX, "⏺ The client retries at an\n  API Error: from the server.\n" + BOX,
                       "⏺ The importer goes on after\n  Interrupted downloads.\n" + BOX, "⏺ I closed 3 task(s).\n" + BOX,
                       "There was a network issue connecting to the server.\nTried again.\nIt is fixed." + AGY_BOX,
                       CLAUDE_IDLE + "    Update available! Run: brew upgrade example",
                       "⏺ Done.\n∷ Compacted while idle, before the prompt cache expired\n" + BOX,
                       "⏺ Done. The log says:\n  * Loading records…\n✻ Baked for 3s\n" + BOX,
                       "• Audit of the pattern:\n  Working (5m 3s • esc to interrupt)\n  All tests passed.\n" + CODEX_BOX,
                       "• Done. A run can be stopped (press esc to interrupt) at any time.\n" + CODEX_BOX,
                       "  ⎿  You've hit your session limit\n❯ go on\n⏺ Done.\n" + BOX):
            with self.subTest(screen):
                self.assertEqual(self.state(screen), "idle")

    def test_status_lines_without_a_known_model(self):
        for line in ("[Opus 5.6] example | main | 45%", "main | ctx 45%", "Opus 5.6 · main"):
            with self.subTest(line):
                self.assertEqual(self.state("⏺ Done.\n%s\n❯\xa0\n%s\n  %s\n  ⏵⏵ auto mode on (shift+tab to cycle)" % (RULE, RULE, line)), "idle")

    def test_unreadable_screens_are_not_called_idle(self):
        for screen in ("", "\n\n", "$ ls\nexample.txt", "Loading", "Build log\n> Note: it ended before the prompt", "Python 3.9\n>>> x = 1", "$ cat <<X\n> echo test"):
            with self.subTest(screen):
                self.assertEqual(self.state(screen), "unknown")

    def test_notices_and_hidden_text(self):
        view = ROSTER.read_screen(CLAUDE_IDLE + "  2% until auto-compact")
        self.assertEqual(view["notices"], ["context almost full (2% left)"])
        secret = "sk-" + "a1B2" * 10
        asked = "Requesting permission for: tool --as sample.person" + "@" + "example.org --key " + secret + "\n\nDo you want to proceed?\n> 1. Yes\n  2. No\nesc to cancel"
        detail = ROSTER.read_screen(asked)["detail"]
        self.assertIn("Requesting permission for: tool", detail)
        self.assertNotIn(secret, detail)
        self.assertNotIn("sample.person", detail)
        for cut in (10, 25, 39):  # the screen breaks the line inside the token
            detail = ROSTER.read_screen(asked.replace(secret, secret[:cut] + "\n" + secret[cut:]))["detail"]
            self.assertIn("[secret]", detail)
            self.assertFalse(secret[:cut] in detail or secret[cut:] in detail, detail)

    def test_more_forms_of_secrets(self):
        letters = "a1B2" * 9
        for name, text in (("cloud key", "AK" + "IA" + "ABCD1234" * 2), ("search key", "AI" + "za" + letters[:35]), ("chat token", "xo" + "xb-" + letters),
                           ("header", "Authorization: Bearer " + letters), ("assignment", "pass" + "word=" + letters[:12]), ("key file", "-----BEGIN " + "PRIVATE KEY----- " + letters),
                           ("account without a domain", "sample.person" + "@" + "laptop")):
            with self.subTest(name):
                shown = ROSTER.private("use %s now" % text)
                self.assertTrue(shown.startswith("use ") and ("[secret]" in shown or "[account]" in shown), shown)
                self.assertNotIn(text[-10:], shown)
        self.assertEqual(ROSTER.private("The token count is 512, the password field is empty."), "The token count is 512, the password field is empty.")

    def test_a_secret_that_starts_a_broken_line(self):
        first, second = "sk-" + "a1B2" * 4, "c3D4" * 4
        for name, screen, state in (("dialog", "Requesting permission for: tool\n%s\n%s\n\nDo you want to proceed?\n> 1. Yes\n  2. No\nesc to cancel", "answer"),
                                    ("error", "■ %s\n%s was refused\n" + CODEX_BOX, "trouble"),
                                    ("question", "⏺ It failed.\n  Should I go on with\n  %s\n  %s ?\n" + BOX, "idle"),
                                    ("request", "⏺ Please confirm that I should use\n  %s\n  %s\n" + BOX, "idle")):
            with self.subTest(name):
                view = ROSTER.read_screen(screen % (first, second))
                self.assertEqual(view["state"], state)
                self.assertTrue(view["detail"])
                self.assertFalse(first in view["detail"] or second in view["detail"], view["detail"])
        other = "xo" + "xb-" + "a1B2" * 3  # a token that the shared reader does not know
        self.assertEqual(ROSTER.without_secrets(["use " + other, "  " + second, "(now)"]), ["use [secret]", "  ", "(now)"])


class JudgeTests(unittest.TestCase):
    task = {"what": "Fix it", "done_marker": "WORK READY [0-9a-f]{40}", "since": "2026-01-05T09:00:00Z"}

    def test_idle_depends_on_the_task_and_its_end_marker(self):
        ready = "⏺ Pushed.\n  WORK READY 0123456789abcdef0123456789abcdef01234567\n✻ Baked for 3m 12s · done 9:41 AM\n" + BOX
        self.assertEqual(judged(CLAUDE_IDLE)["group"], "free")
        self.assertEqual(judged(CLAUDE_IDLE, self.task)["group"], "stopped")
        self.assertEqual(judged(ready, self.task)["group"], "finished")
        self.assertEqual(judged(ready.replace("cdef0123", "cdef\n  0123"), self.task)["group"], "finished")
        self.assertEqual(judged(ready.replace("READY 0", "READY\n  0"), self.task)["group"], "finished")
        self.assertEqual(judged("⏺ Pushed.\n  `WORK READY %s`.\n%s" % ("a" * 40, BOX), self.task)["group"], "finished")

    def test_the_instruction_itself_is_not_the_end_marker(self):
        asked = "❯ End with WORK READY <full commit>\n" + CLAUDE_IDLE
        self.assertEqual(judged(asked, self.task)["group"], "stopped")

    def test_only_a_line_of_the_last_message_can_be_the_end_marker(self):
        ready, stop = "WORK READY " + "a" * 40, "⏺ I cannot reproduce it and stopped.\n" + BOX
        for name, screen in (("before a later message", "⏺ Pushed.\n  %s\n❯ The test still fails.\n%s" % (ready, stop)),
                             ("before a numbered message", "⏺ Pushed.\n  %s\n❯ 1. No, two tests fail\n  2. Fix them\n%s" % (ready, stop)),
                             ("quoted by the operator", "❯ I looked at\n  %s\n  Two tests fail.\n%s" % (ready, stop)),
                             ("quoted to Antigravity", "> I looked at\n  %s\n\nI cannot reproduce it.%s" % (ready, AGY_BOX)),
                             ("in a draft", "⏺ Stopped.\n%s\n❯ %s\n%s\n  ⏵⏵ auto mode on" % (RULE, ready, RULE)),
                             ("in the output of a tool", "❯ go on\n⏺ Bash(cat notes)\n  ⎿  Old:\n     %s\n%s" % (ready, stop)),
                             ("in the last output", "❯ go on\n⏺ Bash(cat notes)\n  ⎿  Old:\n     %s\n%s" % (ready, BOX)),
                             ("taken back", "❯ go on\n⏺ %s\n⏺ The push failed after all.\n%s" % (ready, BOX)),
                             ("inside a sentence", "⏺ I will not print %s because two tests fail.\n%s" % (ready, BOX)),
                             ("inside a sentence, broken after it", "⏺ I will not print %s\n  because two tests fail.\n%s" % (ready, BOX))):
            with self.subTest(name):
                self.assertEqual(judged(screen, self.task)["group"], "stopped")

    def test_the_end_marker_of_antigravity_after_the_output_of_a_tool(self):
        ready = "WORK READY " + "a" * 40
        for name, screen, group in (("after it", "> Fix it\n\nRan the tests:\n  └ 42 passed\n\nAll checks green.\n%s%s", "finished"),
                                    ("right below it", "> Fix it\n\n● Ran the tests\n  └ 42 passed\n  All checks green.\n  %s%s", "finished"),
                                    ("in it", "> Fix it\n\n● Read the notes\n  └ Old:\n    %s%s", "stopped")):
            with self.subTest(name):
                self.assertEqual(judged(screen % (ready, AGY_BOX), self.task)["group"], group)

    def test_only_hints_right_above_the_input_box_are_dropped(self):
        deep = "⏺ Table:\n%sWORK READY %s\n  one\n  two\n  three\n%s" % (" " * 24, "a" * 40, BOX)
        self.assertEqual(judged(deep, self.task)["group"], "finished")
        table = "› Report\n\n  Commit   WORK READY\n%s%s\n  Worked for 2m 0s • 4:51 AM\n%s" % (" " * 24, "a" * 40, CODEX_BOX)
        self.assertEqual(len(ROSTER.read_screen(table, "codex")["message"]), 3)  # only Claude Code writes such hints

    def test_a_question_with_and_without_a_task(self):
        asking = "⏺ It is ready.\n  Should I push it?\n" + BOX
        self.assertEqual(judged(asking, self.task)["group"], "answer")
        row = judged(asking)
        self.assertEqual(row["group"], "free")
        self.assertIn("Should I push it?", row["notices"][0])

    def test_a_marker_on_the_screen_does_not_finish_a_working_session(self):
        self.assertEqual(judged("WORK READY " + "a" * 40 + "\n" + CLAUDE_BUSY, self.task)["group"], "working")

    def test_process_checks(self):
        self.assertIn("another process", judged(CLAUDE_IDLE, pid=99)["text"])
        self.assertIn("agent has ended", judged("$ ", agent_pid=None)["text"])
        self.assertIn("restarted", judged(CLAUDE_IDLE, agent_pid=12)["notices"][0])
        self.assertEqual(judged(None, error="the pane is gone", gone=True)["group"], "trouble")
        self.assertEqual(judged(None, error="laptop-a cannot be read")["group"], "unknown")

    def test_another_agent_than_recorded(self):
        session = {"name": "writer", "host": "local", "pane": "%1", "agent": "claude"}
        self.assertIn("codex runs here", ROSTER.judge(session, seen(CODEX_IDLE, agent="codex"), None, T0)["text"])

    def test_how_long_a_state_has_lasted(self):
        first = judged(CLAUDE_BUSY, self.task)
        self.assertEqual(ROSTER.lasted(first, T0), "not known yet")
        second = judged(CLAUDE_BUSY.replace("26m 4s", "41m 9s"), self.task, {"writer": first}, later(15))
        self.assertEqual((ROSTER.lasted(second, later(15)), second["notices"]), ("at least 15 min", []))
        third = judged(CLAUDE_BUSY.replace("26m 4s", "56m 9s"), self.task, {"writer": second}, later(30))
        self.assertEqual(third["notices"], ["no visible change for 30 min, maybe stuck"])
        fourth = judged(CLAUDE_IDLE, self.task, {"writer": third}, later(90))
        self.assertEqual(ROSTER.lasted(fourth, later(90)), "at most 1 h 00 min")
        fifth = judged(CLAUDE_IDLE, self.task, {"writer": fourth}, later(100))
        self.assertEqual(ROSTER.lasted(fifth, later(100)), "10 min to 1 h 10 min")

    def test_limits_of_a_time(self):
        for seconds, words in ((0, "0 min"), (30, "1 min"), (119, "2 min"), (3600, "1 h 00 min"), (71 * 3600, "3 days")):
            row = {"since": ROSTER.stamp(T0), "earliest": ROSTER.stamp(T0 - dt.timedelta(seconds=seconds))}
            self.assertEqual(ROSTER.lasted(row, T0), "at most " + words)
        self.assertEqual(ROSTER.span(ROSTER.stamp(T0), T0 + dt.timedelta(seconds=119)), "1 min")

    def test_a_clock_that_was_set_back(self):
        first = judged(CLAUDE_BUSY, self.task, None, later(10))
        second = judged(CLAUDE_IDLE, self.task, {"writer": first}, later(5))
        self.assertEqual(ROSTER.lasted(second, later(20)), "at least 15 min")
        third = judged(CLAUDE_BUSY, self.task, {"writer": first}, later(5))
        self.assertEqual((ROSTER.lasted(third, later(20)), third["still"]), ("at least 15 min", ROSTER.stamp(later(5))))

    def test_a_failed_reading_does_not_restart_the_clock(self):
        first = judged(CLAUDE_IDLE, self.task)
        second = judged(CLAUDE_IDLE, self.task, {"writer": first}, later(10))
        lost = judged(None, self.task, {"writer": second}, later(20), error="no answer")
        lost = judged(None, self.task, {"writer": lost}, later(30), error="no answer")
        self.assertEqual((lost["group"], ROSTER.lasted(lost, later(30))), ("unknown", "10 min to 20 min"))
        busy = judged(CLAUDE_BUSY, self.task)
        unread = judged(None, self.task, {"writer": busy}, later(25), error="no answer")
        self.assertIn("maybe stuck", judged(CLAUDE_BUSY, self.task, {"writer": unread}, later(50))["notices"][0])
        again = judged(CLAUDE_IDLE, self.task, {"writer": lost}, later(40))
        self.assertEqual(ROSTER.lasted(again, later(40)), "at least 40 min")
        other = judged(CLAUDE_BUSY, self.task, {"writer": lost}, later(40))
        self.assertEqual(ROSTER.lasted(other, later(40)), "at most 30 min")

    def test_headline_and_changes(self):
        rows = [dict(judged(CLAUDE_IDLE), name="a"), dict(judged(CLAUDE_IDLE, self.task), name="b"), dict(judged(CLAUDE_BUSY), name="c"),
                dict(judged(None, error="no answer"), name="d")]
        text, counts = ROSTER.headline(rows)
        self.assertEqual(text, "4 sessions: 1 working, 2 idle (1 with an open task, 1 free), 1 not known.")
        self.assertEqual((counts["idle"], counts["total"]), (2, 4))
        before = {"a": dict(rows[0], group="working"), "b": rows[1], "c": dict(rows[2], agent_pid=9), "e": rows[0]}
        self.assertEqual(ROSTER.changes(rows, before), ["a: working -> free", "c: the agent was restarted", "d: new in the roster, not known",
                                                        "e: no longer in the roster"])

    def test_changes_inside_a_state(self):
        first = judged("Requesting permission for: ls\n\nDo you want to proceed?\n> 1. Yes\n  2. No\nesc to cancel")
        second = judged("Requesting permission for: rm x\n\nDo you want to proceed?\n> 1. Yes\n  2. No\nesc to cancel", None, {"writer": first}, later(5))
        self.assertIn("rm x", ROSTER.changes([second], {"writer": first})[0])
        self.assertEqual(ROSTER.lasted(second, later(5)), "at most 5 min")
        for name, one, two, words in (
                ("other pull request", "Requesting permission for: gh pr merge 57", "Requesting permission for: gh pr merge 58", "merge 58"),
                ("other change of one file", "Do you want to edit a.py?\n- 1", "Do you want to edit a.py?\n- 2", "something new")):
            with self.subTest(name):
                shown = [judged("⏺ Go.\n%s\n\nDo you want to proceed?\n❯ 1. Yes\n  2. No\nEsc to cancel" % asked) for asked in (one, two)]
                self.assertIn(words, " ".join(ROSTER.changes([shown[1]], {"writer": shown[0]})))
                self.assertEqual(ROSTER.changes([shown[0]], {"writer": shown[0]}), [])
        ready = [judged("⏺ WORK READY %s\n%s" % (letter * 40, BOX), self.task) for letter in "ab"]
        self.assertEqual(ROSTER.changes([ready[1]], {"writer": ready[0]}), ["writer: still finished, to check, with a new last message"])
        commits = [judged("⏺ Pushed %sd4.\n%s" % (number, BOX)) for number in ("0123", "4567")]  # no "4567 days"
        self.assertIn("a new last message", ROSTER.changes([commits[1]], {"writer": commits[0]})[0])
        limit = [judged("  ⎿  You've hit your session limit · resets in %s\n%s" % (time, BOX)) for time in ("2h 5m", "1h 50m")]
        self.assertEqual(ROSTER.changes([limit[1]], {"writer": limit[0]}), [])
        tree, moved = {"branch": "main", "head": "abc", "dirty": 0}, {"branch": "fix", "head": "abc", "dirty": 2}
        self.assertEqual(ROSTER.changes([first], {"writer": first}, {"shared": moved}, {"shared": tree}),
                         ["shared: main at abc, clean -> fix at abc, 2 changed or new files"])

    def test_agents_are_known_by_their_program(self):
        table = ROSTER.parse_ps("10 1 ttys001 -bash\n11 10 ttys001 /opt/share/claude/versions/2.1.0\n12 1 ttys002 codex-aarch64-apple-darwin\n13 1 ttys003 vim")
        self.assertEqual([ROSTER.agent_below(pid, table) for pid in (10, 12, 13, 0)], [(11, "claude"), (12, "codex"), (None, ""), (None, "")])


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
        (fake / "osascript").write_text("#!/bin/sh\ncat >/dev/null\necho /dev/ttys00$2\ncat '%s/screen'\n" % self.folder)
        (fake / "ssh").write_text("#!/bin/sh\necho \"ssh $*\" >> '%s/ssh-calls'\nexec sh -s\n" % self.folder)
        for name in ("ps", "tmux", "osascript", "ssh"):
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
        (self.folder / "screen").write_text("⏺ Pushed.\n  READY " + "a" * 40 + "\n" + BOX, encoding="utf-8")
        self.assertIn("1 finished, to check", self.run_main("check", "--brief")[1])
        self.assertEqual(self.run_main("close", "writer", "--result", "checked")[0], 0)
        self.assertIn("none; last: Fix the importer (#41)", self.run_main("check")[1])
        again = ["assign", "writer", "Next", "--done-marker", "READY [0-9a-f]{40}"]
        self.assertIn("is on the screen of writer already", self.run_main(*again)[2])
        self.assertNotIn("task", json.loads(self.path.read_text(encoding="utf-8"))["sessions"][0])
        self.assertEqual(self.run_main(*again, "--offline")[0], 0)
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
        self.fake("tmux", "echo \"can't find pane\"; exit 1")
        code, _, err = self.run_main("assign", "writer", "Next", "--done-marker", "READY [0-9a-f]{40}")
        self.assertEqual(code, 0)
        self.assertIn("nobody looked whether the end marker is on its screen", err)

    def start(self, screen=CLAUDE_IDLE):
        self.fake_host(screen)
        self.run_main("init", "Example work")
        self.run_main("add", "writer", "--pane", "%1")

    def fake(self, name, text):
        path = self.folder / "bin" / name
        path.write_text("#!/bin/sh\n" + text + "\n", encoding="utf-8")
        path.chmod(0o755)

    def test_a_terminal_window(self):
        self.fake_host(CLAUDE_BUSY)
        self.run_main("init", "Example work")
        self.assertIn("Terminal does not run", self.run_main("add", "helper", "--window", "4")[2])
        terminal = "echo '3 1 ?? /System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal'\n"
        # An old process of the same terminal without an agent must not hide the shell that has one.
        self.fake("ps", terminal + "echo '9 1 ttys004 node'; echo '40 3 ttys004 login'; echo '41 40 ttys004 -zsh'; echo '42 41 ttys004 claude'")
        self.assertIn("added helper: claude, PID 42", self.run_main("add", "helper", "--window", "4")[1])
        self.assertIn("1 working", self.run_main("check")[1])
        # Its processes are gone: another agent, below process 1, must not be taken for it.
        self.fake("ps", terminal + "echo '1 0 ?? /sbin/launchd'; echo '50 1 ?? tmux'; echo '60 50 ttys009 claude'")
        self.assertIn("no process is left in this window", self.run_main("check")[1])
        self.assertIn("no process is left", self.run_main("add", "other", "--window", "4")[2])
        self.fake("ps", terminal + "echo '70 1 ttys004 claude'; echo '80 1 ttys005 claude'")  # the agent was restarted there
        self.assertIn("helper is this session already", self.run_main("add", "other", "--window", "4", "--tab", "1")[2])
        self.run_main("add", "other", "--window", "5", "--tab", "2")
        self.assertIn("| local, window 5, tab 2 |", self.run_main("check")[1])

    def test_a_host_over_ssh(self):
        self.fake_host(CLAUDE_IDLE)
        self.run_main("init", "Example work")
        self.assertEqual(self.run_main("host", "laptop", "--ssh", "laptop-a", "--ssh-option", "HostKeyAlias=laptop-a.example")[0], 0)
        self.assertIn("added writer", self.run_main("add", "writer", "--host", "laptop", "--pane", "%1")[1])
        self.assertIn("1 idle (1 free)", self.run_main("check")[1])
        for call in (self.folder / "ssh-calls").read_text().splitlines():
            self.assertEqual(call, "ssh -o BatchMode=yes -o ConnectTimeout=12 -o ServerAliveInterval=5 -o ServerAliveCountMax=3 "
                                   "-o HostKeyAlias=laptop-a.example laptop-a sh -s")
        self.assertIn("laptop-a is the host laptop already", self.run_main("host", "other", "--ssh", "laptop-a")[2])
        self.fake("ssh", "echo 'somebody%slaptop-a: Permission denied' >&2; exit 255" % "@")
        out = self.run_main("check")[1]
        self.assertIn("laptop cannot be read: laptop-a: Permission denied", out)
        self.assertNotIn("somebody", out)

    def test_one_place_is_one_session(self):
        self.start()
        self.assertIn("writer is this session already", self.run_main("add", "again", "--pane", "%1")[2])
        self.fake("ps", "echo '10 1 ttys001 -bash'; echo '19 10 ttys001 claude'")  # the agent was restarted there
        self.assertIn("writer is this session already", self.run_main("add", "again", "--pane", "%1")[2])
        self.run_main("check", "--now", "2026-01-05T10:00:00Z")
        self.run_main("remove", "writer")
        self.run_main("add", "writer", "--pane", "%1")
        out = self.run_main("check", "--now", "2026-01-05T13:00:00Z")[1]
        self.assertIn("writer: new in the roster", out)
        self.assertIn("not known yet", out)

    def test_a_tool_that_fails_is_not_a_lost_session(self):
        self.start()
        self.fake("tmux", "echo 'sh: tmux: command not found'; exit 127")
        self.assertIn("1 not known", self.run_main("check")[1])
        out = self.run_main("discover")[1]
        self.assertIn("tmux says: sh: tmux: command not found", out)
        self.assertIn("not proof", out)
        self.fake("tmux", "echo '|||:|'")
        self.assertIn("the pane is gone", self.run_main("check")[1])

    def test_brief_reports_news_inside_a_state(self):
        dialog = "Requesting permission for: %s\n\nDo you want to proceed?\n> 1. Yes\n  2. No\nesc to cancel"
        self.start(dialog % "ls")
        self.run_main("check")
        self.assertIn("No change", self.run_main("check", "--brief")[1])
        (self.folder / "screen").write_text(dialog % "rm x", encoding="utf-8")
        self.assertIn("something new: Waits for an answer (approval: Requesting permission for: rm x", self.run_main("check", "--brief")[1])
        for left in (24, 23):  # a number that only counts on is no news
            (self.folder / "screen").write_text(CODEX_IDLE + " · %d%% context left" % left, encoding="utf-8")
            out = self.run_main("check", "--brief")[1]
        self.assertIn("No change", out)

    def test_what_is_kept_of_a_check(self):
        self.start()
        self.run_main("check")
        saved = self.path.with_name("roster.json.state.json")
        kept = saved.read_text(encoding="utf-8")
        snapshot = self.folder / "snapshot.json"
        snapshot.write_text(json.dumps({"sessions": {"writer": seen(CLAUDE_BUSY)}}), encoding="utf-8")
        self.assertIn("1 working", self.run_main("check", "--snapshot", str(snapshot))[1])
        self.assertEqual(saved.read_text(encoding="utf-8"), kept)
        with mock.patch.object(ROSTER.tempfile, "mkstemp", side_effect=PermissionError(13, "Permission denied")):
            code, out, err = self.run_main("check")
        self.assertEqual(code, 1)
        self.assertIn("1 idle (1 free)", out)
        self.assertIn("could not be saved", err)

    def test_checkouts(self):
        self.start()
        tree = self.folder / "tree"
        git = ["git", "-c", "user.name=Example", "-c", "user.email=example", "-C", str(tree)]
        subprocess.run(["git", "init", "-q", str(tree)], check=True)
        subprocess.run(git + ["checkout", "-q", "-b", "topic"], check=True)
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "start"], check=True)
        self.fake("monitor", "touch '%s/started'" % self.folder)
        subprocess.run(git + ["config", "core.fsmonitor", str(self.folder / "bin/monitor")], check=True)
        self.run_main("checkout", "shared", str(tree))
        self.assertRegex(self.run_main("check")[1], r"- shared: topic at [0-9a-f]+, clean\n")
        (tree / "new").touch()
        self.assertRegex(self.run_main("check", "--brief")[1], r"shared: topic at \w+, clean -> topic at \w+, 1 changed or new files")
        self.assertFalse((self.folder / "started").exists())
        self.fake("git", "exec sleep 20")
        whole = ROSTER.run_on
        with mock.patch.object(ROSTER, "run_on", side_effect=lambda host, script: whole(host, script, 3)):
            out = self.run_main("check")[1]
        self.assertIn("1 idle (1 free)", out)
        self.assertIn("- shared: no answer in time", out)

    def test_a_damaged_observation_counts_as_a_first_check(self):
        self.start()
        self.run_main("check")
        saved = self.path.with_name("roster.json.state.json")
        whole = saved.read_text(encoding="utf-8")
        for text in (whole[:40], "[]", '{"rows": []}', whole.replace('"version": 3', '"version": 2'), whole.replace('"group": "free"', '"group": "idle"'),
                     re.sub(r'"at": "[^"]*"', '"at": "today"', whole), re.sub(r'"since": "[^"]*"', '"since": "today"', whole), re.sub(r'"still": "[^"]*"', '"still": 5', whole),
                     whole.replace('"notices": []', '"notices": [5]'), whole.replace('"checkouts": {}', '"checkouts": {"shared": {}}'),
                     whole.replace('"notices": []', '"notices": [], "known": {"group": "free"}')):
            self.assertNotEqual(text, whole)
            with self.subTest(text[:60]):
                saved.write_text(text, encoding="utf-8")
                code, out, err = self.run_main("check")
                self.assertEqual(code, 0)
                self.assertIn("first check", out)
                self.assertIn("cannot be used", err)
        self.path.write_text('{"sessions": [{"name": "writer", "pane": "%1"}]}', encoding="utf-8")
        self.assertIn("without a name, a host or a place", self.run_main("check")[2])
        for damage in ('"window": "4"', '"pane": "%1", "task": {"done_marker": "READY ["}', '"pane": "%1", "task": "Fix it"'):
            self.path.write_text('{"sessions": [{"name": "writer", "host": "local", %s}]}' % damage, encoding="utf-8")
            self.assertIn("of writer is not valid", self.run_main("check")[2])

    def test_two_checks_at_the_same_time(self):
        self.start()
        self.fake("ps", "mkdir '%s/asked' 2>/dev/null && sleep 2; echo '10 1 ttys001 -bash'; echo '11 10 ttys001 claude'" % self.folder)
        command = [sys.executable, "-B", str(SCRIPT), "--roster", str(self.path), "check", "--now"]
        slow = subprocess.Popen(command + ["2026-01-05T10:00:00Z"], stdout=subprocess.DEVNULL)
        while not (self.folder / "asked").exists():
            self.assertIsNone(slow.poll())
            time.sleep(0.05)
        fast = subprocess.run(command + ["2026-01-05T10:01:00Z"], stdout=subprocess.PIPE, check=True).stdout.decode()
        self.assertEqual(slow.wait(), 0)
        self.assertIn("Changes since 2026-01-05T10:00:00Z", fast)
        self.assertEqual(json.loads(self.path.with_name("roster.json.state.json").read_text(encoding="utf-8"))["at"], "2026-01-05T10:01:00Z")

    def test_edits_at_the_same_time_are_all_kept(self):
        self.start()
        self.fake("ps", "touch '%s/asked'; sleep 2; echo '10 1 ttys001 -bash'; echo '12 1 ttys002 codex'" % self.folder)
        self.fake("tmux", "[ $1 = display-message ] && echo '12|0|%2|work:reviewer|projects/example'; exit 0")
        command = [sys.executable, "-B", str(SCRIPT), "--roster", str(self.path)]
        slow = subprocess.Popen(command + ["add", "reviewer", "--pane", "%2"], stdout=subprocess.DEVNULL)
        while not (self.folder / "asked").exists():  # now the slow command has read the roster and waits for the host
            self.assertIsNone(slow.poll())
            time.sleep(0.05)
        many = [["assign", "writer", "Fix it"]] + [["waiting", "--add", "Question %d" % number] for number in range(4)]
        running = [subprocess.Popen(command + more, stdout=subprocess.DEVNULL) for more in many]
        self.assertEqual([process.wait() for process in running + [slow]], [0] * (len(many) + 1))
        roster = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual([session["name"] for session in roster["sessions"]], ["writer", "reviewer"])
        self.assertEqual(roster["sessions"][0]["task"]["what"], "Fix it")
        self.assertEqual(sorted(roster["waiting_on_owner"]), ["Question %d" % number for number in range(4)])

    def test_waiting_list_and_mistakes(self):
        self.assertIn("there is no roster", self.run_main("check")[2])
        self.run_main("init", "Example work")
        self.assertIn("exists already", self.run_main("init", "Example work")[2])
        self.assertIn("no session yet", self.run_main("check")[2])
        self.assertEqual(self.run_main("waiting", "--add", "May PR 57 be merged?")[1], "1. May PR 57 be merged?\n")
        self.assertIn("nothing is on the list", self.run_main("waiting", "--clear", "PR 58")[2])
        self.run_main("waiting", "--add", "May PR 5 be closed?")
        self.assertIn("2 entries are on the list", self.run_main("waiting", "--clear", "PR 5")[2])
        self.assertEqual(self.run_main("waiting", "--clear", "2")[1], "1. May PR 57 be merged?\n")
        self.assertEqual(self.run_main("waiting", "--clear", "pr 57")[1], "nothing waits on the owner\n")
        self.assertIn("only ssh option", self.run_main("host", "other", "--ssh", "laptop-a", "--ssh-option", "ProxyCommand=touch x")[2])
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
    def test_every_command_in_the_probe_only_reads(self):
        """The whole script sent to a host, line by line, with hostile names, against the forms that are allowed."""
        evil = "/x/a'; touch PWNED; '$(touch PWNED)"
        script = ROSTER.probe_script([{"pane": evil, "socket": evil}, {"window": 187}], "NONCE", [{"path": evil}])
        quoted = re.escape(ROSTER.shlex.quote(evil))
        head, rest = script.split(" <<'OSA'\n", 1)
        inside, tail = rest.split("\nOSA\n", 1)
        allowed = (
            r"PATH=\$PATH:/opt/homebrew/bin:/usr/local/bin; LC_ALL=en_US\.UTF-8; export PATH LC_ALL",
            r"echo NONCE ps; ps -axo pid=,ppid=,tty=,comm=", r"echo; echo NONCE (?:session \d+|end)", r"else echo 'Terminal does not run'; fi",
            r"tmux -S QUOTED display-message -p -t QUOTED '[^']*' </dev/null 2>&1 && tmux -S QUOTED capture-pane -e -p -t QUOTED -S -\d+ </dev/null",
            r"if ps -axo comm= \| grep -q '/Terminal\.app/Contents/MacOS/Terminal\$'; then", r"osascript - \d+ \d+ 2>&1",
            r"echo; echo NONCE checkout \d+; GIT rev-parse --short HEAD </dev/null 2>&1 && GIT branch --show-current </dev/null && "
            r"GIT status --porcelain --ignore-submodules=dirty </dev/null \| wc -l")
        git = r"git --no-optional-locks -c protocol\.allow=never -c core\.fsmonitor=false -C QUOTED"
        patterns = [form.replace("GIT", git).replace("QUOTED", quoted) for form in allowed]
        for line in (head + "\n" + tail).strip().split("\n"):
            with self.subTest(line):
                self.assertTrue(any(re.fullmatch(pattern, line) for pattern in patterns))
        self.assertEqual([line for line in inside.split("\n") if not re.match(r"(?:on run argv|end\b)", line)], [
            "if application \"Terminal\" is running then", "tell application \"Terminal\"", "set w to window id ((item 1 of argv) as integer)",
            "set n to (item 2 of argv) as integer", "return (tty of tab n of w) & linefeed & (contents of tab n of w)"])

    def test_the_commands_of_discover_and_host_only_read(self):
        sent = []
        with mock.patch.object(ROSTER, "run_on", side_effect=lambda _, script: sent.append(script("NONCE")) or {"ps": "", "panes": ""}), \
                tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            path = Path(folder) / "roster.json"
            for words in (["init", "Example work"], ["host", "laptop", "--ssh", "laptop-a"], ["discover", "--socket", "/x/a'; touch PWNED; '"]):
                self.assertEqual(ROSTER.main(["--roster", str(path)] + words), 0)
        self.assertEqual(sent[0], "echo NONCE ready; echo NONCE end\n")
        self.assertEqual(sent[1], ROSTER.PREPARE + "echo NONCE ps; ps -axo pid=,ppid=,tty=,comm=; echo NONCE panes; tmux -S %s list-panes -a -F '%s' 2>&1; echo NONCE end\n"
                         % (ROSTER.shlex.quote("/x/a'; touch PWNED; '"), ROSTER.TMUX_LINE))

    def test_the_program_has_no_way_to_type_or_start(self):
        source = SCRIPT.read_text(encoding="utf-8")
        for word in ("send-keys", "paste-buffer", "load-buffer", "set-buffer", "new-window", "new-session", "kill-", "respawn", "do script", "keystroke",
                     "key code", "activate", "open -a", "os.system", "shell=True", "Popen", "os.kill", "git fetch", "git pull"):
            self.assertNotIn(word, source)


if __name__ == "__main__":
    unittest.main()
