#!/usr/bin/env python3
"""Keep the roster of one orchestrator and report the state of every session in it.

Purpose: an orchestrator that hands work to other agent sessions (Claude Code, Codex,
Antigravity) has to know, at any time and after its own context was compacted, which sessions
it runs, where each one is, what it was asked to do and whether it is working, idle or stuck.
The roster is a JSON file; this program edits it and compares it with the live screens.

Inputs: --roster FILE (or $SESSION_ROSTER); for a live check tmux and Terminal.app on this Mac or
over ssh; for an offline check --snapshot FILE. Outputs: Markdown or JSON on standard output, the
roster, and beside it FILE.state.json with the last observation, both with mode 0600.

It only reads the sessions: no command here types into a session, starts or stops one, or opens an
application. Python 3.9 standard library. Added 2026-12-30.
"""

import argparse
import concurrent.futures
import contextlib
import datetime as dt
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from typing import Any, Dict
import uuid

AGENTS = ("claude", "codex", "agy")
STUCK_MINUTES = 30
SCROLLBACK = 300
VERSION = 3
NBSP = "\xa0"

# The order is the order of the report: what needs somebody first, then work, then free capacity.
GROUPS = (
    ("answer", "waiting for an answer"),
    ("trouble", "in trouble"),
    ("finished", "finished, to check"),
    ("stopped", "idle with an open task"),
    ("working", "working"),
    ("free", "free"),
    ("unknown", "not known"),
)
IDLE = {"finished": "finished, to check", "stopped": "with an open task", "free": "free"}
STATES = {"idle": "idle", "Goal achieved": "idle", "Working": "working", "Pursuing goal": "working",
          "Goal paused": "trouble", "Goal stalled": "trouble", "Goal hit usage limits": "trouble",
          "APPROVAL": "answer", "QUESTION": "answer", "SIGN-IN": "answer", "TRUST-PROMPT": "answer", "UPDATE-PROMPT": "answer"}

ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")
SGR = re.compile(r"\x1b\[([0-9;:]*)m")
SIGN = re.compile(r"^[│┃\s]*[❯›»>](?=\s|$)")
RULE = re.compile(r"^[\s│╭╰]*[─━═]{8,}")
MODE_LINE = re.compile(r"shift\+tab to cycle|\? for shortcuts|(?:auto|plan) mode on|accept edits on|bypass permissions on", re.I)
MENU_HINT = re.compile(r"\b(?:to submit answer|Enter to (?:select|confirm|submit)|to navigate questions|enter Select)\b", re.I)
CHOICE = re.compile(r"^[│┃\s]*[❯›»>]\s*\d+[.)]\s")
# A running turn: a mark, then for Codex "(5m 3s • esc to interrupt)", whatever stands before it; for Claude a text and "…".
MARK = re.compile(r"^\s?[•◦●○⏺✻✽✶✳✢·*⠁-⣿]\s+\S")
LIVE = re.compile(r"\((?:\d+[dhms]\s*)+[•·]\s*esc to interrupt\b|\besc to interrupt\s*[•·]\s*\d+[dhms]")
SPINNER = re.compile(r"^(?:[✻✽✶✳✢·]\s+\S.*…\s*(?:\(|$)|\*\s+\S.*…\s*\()")
LONG_SPINNER = re.compile(r"^[✻✽✶✳✢]\s+\S[^…]*…\s*\((?:[^()]*·\s*)?\d+[hms]")  # its text goes over several lines
SPINNER_ANY = re.compile(r"^\s*(?:[✻✽✶✳✢·*]\s+\S.*…|[⠁-⣿]\s)")
ELAPSED = re.compile(r"\((?:[^()]*·\s*)?((?:\d+h\s*)?(?:\d+m\s*)?\d+s)\b")
STEP = re.compile(r"…\s*\(([^·()]*[^·()\d\s][^·()]*?)\s*·\s*(?:\d+h|\d+m|\d+s)")  # the step a plan is at, in Claude's spinner
DONE = re.compile(r"^[✻✽✶✳✢]\s+\S+ for \d")  # Claude's line below a finished turn
SAID = re.compile(r"^[⏺•●]\s+(?=\S)")
QUEUED = re.compile(r"^•\s+(?:Queued follow-up|Messages to be submitted)")  # Codex shows waiting messages below its status line
QUESTION_KEYS = re.compile(r"^\s*(?:⇧[←→]\s+to\b|⌃\]\s*skip\b|enter submit\b)")  # not "⇧← edit last queued message", the hint below a waiting message
OUTPUT = re.compile(r"^\s*(?:⎿|└\s|※|∷)")  # output of a tool, or a note by the program: not the agent's message
HINT = re.compile(r"^\s{20,}\S|^\s*new task\? /clear")  # what Claude Code writes at the right, right above its input box
# What a program itself prints when a turn ends badly, with its mark. "⏺" also opens an agent's message, so there only the exact words count.
OWN, ANY = r"^\s*[■⎿└∷]\s*", r"^\s*[■⎿└∷⏺●]\s*"
STOPPED = (
    ("interrupted", re.compile(OWN + r"(?:Interrupted\b|Conversation interrupted)")),
    ("usage limit", re.compile(ANY + r"(?:You(?:'|’)?(?:ve| have) (?:hit|reached) your\b|You(?:'|’)?(?:re| are) out of\b|Credit balance is too low)|"
                               + OWN + r"(?:Goal paused · )?(?:Individual |Weekly |Daily |Session )?(?:quota|usage limit|limit) reached\b", re.I)),
    ("sign-in", re.compile(ANY + r"(?:Login expired|Invalid API key|Not logged in|Please run /login|OAuth token (?:has )?expired)")),
    ("error", re.compile(ANY + r"(?:API Error(?::|\s\()|Unable to connect to API\b|Prompt is too long\b|Context limit reached\b|Request timed out\b)|"
                         + OWN + r"(?i:API error(?::|\s\()|Connection error\b)|^■\s*\S")),
)
# Antigravity gives no mark, so there the words must be the last ones, but for a number of the error or a line of help.
AFTER = re.compile(r"Error ID|^\s*(?:Run|Use|Type|See) /\w")
LAST_WORDS = (("usage limit", re.compile(r"^\s*(?:Individual|Weekly|Daily) quota reached\b")), ("error", re.compile(r"^\s*There was a network issue connecting\b")))
NOTICES = (
    (re.compile(r"(\d+)% until auto-compact"), r"context almost full (\1% left)"),
    (re.compile(r"(?<!\d)(1?\d|2[0-5])% context left"), r"\1% context left"),
    (re.compile(r"used (\d+)% of your [^·\n]{0,40}?limit", re.I), r"\1% of a usage limit used"),
    (re.compile(r"/restart to (?:apply|update)", re.I), "update waits for a restart"),
    (re.compile(r"\b(\d+) (?:background )?(?:shells?|tasks?|agents?) (?:still )?running", re.I), r"\1 background task(s) running"),
)
# Tokens that the shared reader does not know, account names without a domain, and times that are no part of a word or a commit.
SECRETS = re.compile(r"\b(?:A[KS]IA[A-Z0-9]{16}\b|AIza[\w-]{35}|xox[abeprs]-[\w-]{10,}|eyJ[\w-]{10,}\.[\w-]{10,}(?:\.[\w-]+)?)|-----BEGIN [A-Z ]*PRIVATE KEY-----.*|"
                     r"\b(?i:bearer)\s*[\w.~+/=-]{16,}|"
                     r"(?i:\b(?:api[_-]?key|(?:access|refresh|auth)[_-]?token|client[_-]?secret|token|secret|passw(?:or)?d)[\"']?\s*[:=]\s*[\"']?)[^\s\"']{8,}")
ACCOUNT = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*")
UNIT = r"\d+(?:\.\d+)?\s*(?:days?|hours?|minutes?|seconds?|[dhms])"
TIME = re.compile(r"(?<![\w.])%s(?:\s*%s)*(?!\w)" % (UNIT, UNIT), re.I)


class Problem(Exception):
    """A mistake in the input or the roster; the message is for the operator."""


def now():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def stamp(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value):
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        raise Problem("%s is not a time such as 2026-01-31T09:30:00Z" % value)


def span(start, end, up=False):
    """The time between two moments. An upper limit is rounded up."""
    seconds = max(0, int((end - parse_time(start)).total_seconds()))
    minutes = -(-seconds // 60) if up else seconds // 60
    if minutes < 60:
        return "%d min" % minutes
    if minutes < 48 * 60:
        return "%d h %02d min" % divmod(minutes, 60)
    return "%d days" % (-(-minutes // 1440) if up else minutes // 1440)


def shared_reader():
    """The reader of agent screens that this repository maintains, in the skill fleet-session-status."""
    here = Path(__file__).resolve()
    for path in (here.with_name("fleet_view.py"), here.parents[2] / "fleet-session-status/scripts/fleet_view.py"):
        if path.is_file():
            spec = importlib.util.spec_from_file_location("roster_fleet_view", str(path))
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise SystemExit("roster: fleet_view.py is missing; it comes with the skill fleet-session-status and belongs beside this skill or this file")


READER = shared_reader()


def clean(text):
    return ANSI.sub("", text).replace(NBSP, " ")


def private(text, limit=240):
    """Screen text for a report: no escape sequences, account addresses, tokens or long paths."""
    return READER.private_text(ACCOUNT.sub("[account]", SECRETS.sub("[secret]", clean(text))), limit)


# ---------------------------------------------------------------- reading a screen

def bright_text(line):
    """What is left of a line without its dimmed parts: suggestions and placeholders are dimmed."""
    out, dim, at = [], False, 0
    for match in SGR.finditer(line):
        if not dim:
            out.append(line[at:match.start()])
        codes, i = re.split("[;:]", match.group(1) or "0"), 0
        while i < len(codes):
            code = codes[i] or "0"
            if code in ("38", "48"):  # a colour: its parameters are not styles
                i += 4 if i + 1 < len(codes) and codes[i + 1] == "2" else 2
            elif code == "2":
                dim = True
            elif code in ("0", "22"):
                dim = False
            i += 1
        at = match.end()
    if not dim:
        out.append(line[at:])
    return clean("".join(out))


def typed_text(line):
    """Text after the prompt sign of an input box."""
    return line.strip(" │┃")[1:].strip(" │┃▏█")


def plain_screen(raw, agent=""):
    """The screen without colours and without suggested text in an input box, which only its colour tells from typed text."""
    out, suggested = [], False
    for line in raw.split("\n"):
        text = clean(line).rstrip()
        sign = SIGN.match(text)
        if sign:
            whole, bright = typed_text(text), typed_text(bright_text(line))
            # the cursor lights up the first letter of a suggestion
            suggested = "\x1b" in line and bool(whole) and (not bright or len(bright) == 1 < len(whole))
            out.append(sign.group(0) if suggested else text)
        elif suggested and text.strip() and not RULE.match(text) and not bright_text(line).strip():
            continue  # a suggestion of several lines
        else:
            suggested = False
            out.append(text)
    # The shared reader knows a footer by the name of the model. Claude Code shows one only with some status lines.
    signs = [index for index, text in enumerate(out) if SIGN.match(text)]
    near = [index for index, text in enumerate(out[:signs[-1]]) if text.strip() and not RULE.match(text)][-3:] if signs and agent in ("", "claude") else []
    for index, text in enumerate(out):  # words that the shared reader takes for a state wherever they stand
        if signs and index < signs[-1]:
            out[index] = "" if index in near and HINT.match(text) else text.replace("task(s)", "tasks")
        else:
            out[index] = re.sub(r"\s*Update available! Run: .*", "", text)
    below = out[signs[-1] + 1:] if signs else []
    rule = next((index for index, text in enumerate(below) if RULE.match(text)), None)
    if rule is not None and any(MODE_LINE.search(text) for text in below[rule:]) and not any(READER._is_footer(text.strip(), True) for text in below):
        out.insert(signs[-1] + rule + 2, "Claude Opus · high")
    return "\n".join(out)


def without_secrets(lines):
    """The same lines without tokens, also where the screen has broken one over several lines."""
    out = [list(line) for line in lines]
    for start, line in enumerate(lines):
        places = [(row, column) for row in range(start, min(start + 6, len(lines)))
                  for column in range(len(lines[row]) - len(lines[row].lstrip()), len(lines[row].rstrip()))]
        text, own = "".join(lines[row][column] for row, column in places), len(line.strip())
        for match in list(READER.SECRET.finditer(text)) + list(SECRETS.finditer(text)):
            if match.start() < own:
                for row, column in places[match.start():match.end()]:
                    out[row][column] = ""
                row, column = places[match.start()]
                out[row][column] = "[secret]"
    return ["".join(letters) for letters in out]


def digest(lines):
    """Digest of some lines without the times in them, to see whether something new stands there."""
    return hashlib.sha256(TIME.sub("#", " ".join(" ".join(lines).split())).encode()).hexdigest()[:16]


def live_line(texts):
    """Where the status line of a running turn stands, and the line. Plans, output and waiting messages may stand below it."""
    for index in reversed(range(len(texts))):
        text, whole = texts[index], " ".join(line.strip() for line in texts[index:index + 3])  # a narrow pane breaks the line
        running = MARK.match(text) and LIVE.search(whole)
        if SPINNER.match(text) or running and running.start() <= len(text.strip()) + 1:
            return index, text if LIVE.search(text) or not running else whole
        if DONE.match(text) or SAID.match(text) and not QUEUED.match(text):
            break
        if LONG_SPINNER.match(whole):
            return index, whole
    return -1, ""


def stop_line(texts):
    """How the program says that the last turn ended badly: (kind, line). A later message means that it went on."""
    last = next((text for text in reversed(texts) if not RULE.match(text) and not AFTER.search(text)), "")
    for name, pattern in LAST_WORDS:
        if pattern.match(last):
            return name, last
    for text in reversed(texts):
        for name, pattern in STOPPED:
            if pattern.match(text):
                return name, text
        if SAID.match(text):
            break
    return "", ""


def read_screen(raw, agent=""):
    """What a screen says about its session. Every answer is a reading of the screen, not proof."""
    screen = plain_screen(raw, agent)
    view = READER.analyze_session({"agent": agent, "screen": screen})
    texts, gaps = [], set()
    for line in READER.clean(screen)[-50000:].splitlines()[-160:]:
        if line.strip():
            texts.append(line.rstrip())
        else:
            gaps.add(len(texts))
    lines, shown = [text.strip(" \t│┃") for text in texts], without_secrets(texts)  # stripped as the shared reader does it; for the report
    status, gemini = view["status"], agent == "agy" or (view["model"] or "").startswith("Gemini")
    seen = {"state": "unknown", "detail": "", "busy_for": "", "notices": [], "said": "", "message": [], "digest": ""}
    for pattern, words in NOTICES:
        match = pattern.search("\n".join(lines[-12:]))
        if match:
            seen["notices"].append(match.expand(words))

    signs = [index for index, line in enumerate(lines) if READER._is_composer_line(line, lines, index)]
    box = signs[-1] if signs and not any(SAID.match(text) for text in texts[signs[-1] + 1:]) else None
    end = len(texts) if box is None else box
    asked = [index for index in range(end) if re.match(r"[❯›](?:\s|$)", texts[index]) or index in signs and texts[index].startswith(">")]
    start = asked[-1] + 1 if asked else 0
    said = [index for index in range(start, end) if SAID.match(texts[index])]
    if not said:  # no marks: the operator's message ends at the first empty line
        said = [next((index for index in sorted(gaps) if asked and start <= index < end), start)]
    mine, output = [], None
    for index in range(said[-1], end):
        depth = len(texts[index]) - len(texts[index].lstrip())
        if OUTPUT.match(texts[index]):
            output = depth
        elif gemini and output is not None and (index in gaps or depth <= output):  # only Antigravity goes on below the output of a tool without a new mark
            output = None
        if output is None and not DONE.match(texts[index]) and not RULE.match(texts[index]):
            mine.append(index)
    seen["message"] = message = [texts[index] for index in mine]
    seen["digest"] = digest(message)
    below = lines[end + 1:] if box is not None else lines[-6:]

    at, live = live_line(texts[:end])
    # Below its status line Codex shows waiting messages of the operator, which may hold any words, and its own questions, with key hints.
    queue = next((index for index, text in enumerate(texts) if live and index > at and QUEUED.match(text)), None)
    held = queue is not None and any(QUESTION_KEYS.search(text) for text in texts[queue:])
    if held or STATES.get(status) == "answer" and queue is None or MENU_HINT.search("\n".join(below)) or box is None and any(CHOICE.match(text) for text in texts[-16:]):
        tail = max(0, len(lines) - 16)
        if held:  # its question stands below this line
            tail = max(tail, 1 + max(index for index, text in enumerate(texts) if QUEUED.match(text)))
        first = next((index for index in range(tail, len(lines)) if re.match(r"^(?:[❯›»>]\s*)?(?:1[.)]\s|(?:Yes|Allow)\b)", lines[index])
                      or held and QUESTION_KEYS.search(lines[index])), len(lines))
        words = [re.sub(r"^\?\s+", "", shown[index].strip(" \t│┃")) for index in range(max(tail, first - 4), first) if re.search(r"\w", lines[index]) and not SIGN.match(lines[index])
                 and not lines[index].startswith("↳") and not any(pattern.search(lines[index]) for pattern in (MODE_LINE, LIVE, QUEUED, QUESTION_KEYS))
                 and not READER._is_footer(lines[index])]
        if not words and live and not held:  # "Reviewing 1 approval request"
            words = [live.strip("•◦ ")]
        kind = status.lower().replace("-prompt", "") if STATES.get(status) == "answer" else "question"
        if kind == "question" and re.search(r"\b(?:log ?in|sign[ -]in)\b", " ".join(words), re.I):
            kind = "sign-in"
        seen.update(state="answer", detail=private(kind + (": " + " / ".join(words) if words else "")), digest=digest(texts[said[-1]:]))
        return seen

    if live or status == "Working" or any(re.search(r"(?:^|·\s*)esc to interrupt\b", line) for line in below):
        step, elapsed = STEP.search(" ".join(line.strip() for line in shown[-40:])), ELAPSED.search(live)
        seen.update(state="working", said=private(step.group(1).strip() if step and "esc to" not in step.group(1) else re.split("⎿|─{4}", view["activity"] or "")[0].strip(), 160),
                    busy_for=elapsed.group(1) if elapsed else (view["timer"] or {}).get("text", ""))
        return seen
    kind, line = stop_line(shown[start:end])
    if kind == "interrupted":
        seen["notices"].append("its last turn was interrupted")
    elif kind:
        seen.update(state="trouble", detail=private("%s: %s" % (kind, line.strip("■⎿└∷⏺● "))))
        return seen
    if STATES.get(status) in ("working", "trouble") or "task-present" in view["flags"]:  # a goal, or work in the background
        seen.update(state=STATES.get(status, "working"), detail=status, busy_for=(view["timer"] or {}).get("text", ""), said=private(view["activity"] or "", 160))
        return seen
    if box is None or not (STATES.get(status) == "idle" or "draft" in view["flags"] and view["model"]):
        return seen  # text behind a ">" is a draft only above the status line of an agent

    seen["state"] = "idle"
    if "draft" in view["flags"]:
        seen["notices"].append("unsent text in the input box" if "\x1b" in raw else "text in the input box, maybe only a suggestion")
    if status == "Goal achieved":
        seen["notices"].append("its goal is reported as achieved")
    # a question or request in plain text at the end of the message
    asks = re.findall(r"[^.?!]*\?(?=[\s\"')*]|$)", " ".join(shown[index].strip() for index in mine)[-400:])
    ending = " ".join(shown[index].strip() for index in mine[-3:])
    request = view.get("agent_message") or ""
    if request and any(shown[index] != texts[index] for index in mine):
        request = "a request that holds a token; read it on the screen"
    seen["detail"] = private(request if request and not OUTPUT.match(request) else (asks[-1].strip() if asks and asks[-1].strip() in ending else ""))
    return seen


def fingerprint(raw):
    """Digest of a screen without what changes by itself: numbers, spinners, tips."""
    lines = [clean(line).strip() for line in raw.split("\n")]
    kept = [re.sub(r"\d+", "#", line) for line in lines
            if line and not SPINNER_ANY.match(line) and "esc to interrupt" not in line and "Tip:" not in line]
    return hashlib.sha256("\n".join(kept).encode()).hexdigest()[:16]


def marker_shown(lines, marker):
    """Is a line of the message the marker, and nothing else? The screen may break the line, also inside a word."""
    pattern = re.compile(marker)
    for start in range(len(lines)):
        for glue in (" ", ""):
            for size in (1, 2, 3):
                text = glue.join(line.strip(" ⏺•●*`") for line in lines[start:start + size])
                if pattern.fullmatch(text) or pattern.fullmatch(text.rstrip(" .!*`")):
                    return True
    return False


# ---------------------------------------------------------------- reading a host

TMUX_LINE = "#{pane_pid}|#{pane_dead}|#{pane_id}|#{session_name}:#{window_name}|#{pane_current_path}"
PREPARE = "PATH=$PATH:/opt/homebrew/bin:/usr/local/bin; LC_ALL=en_US.UTF-8; export PATH LC_ALL\n"
# No index rewrite, no transport, no file-monitor program. (A clean filter that a checkout configures can still run.)
GIT = "git --no-optional-locks -c protocol.allow=never -c core.fsmonitor=false -C "
GONE = re.compile(r"can.t find (?:pane|window|session)|no server running|error connecting to .*No such file|can.t get (?:window|tab)", re.I)
TERMINAL_SCRIPT = """on run argv
if application "Terminal" is running then
tell application "Terminal"
set w to window id ((item 1 of argv) as integer)
set n to (item 2 of argv) as integer
return (tty of tab n of w) & linefeed & (contents of tab n of w)
end tell
end if
end run"""


def tmux_command(socket):
    return "tmux" + (" -S " + shlex.quote(socket) if socket else "")


def probe_script(sessions, nonce, checkouts=()):
    """One sh script that reads every wanted screen of a host, so that a check is one connection."""
    out = [PREPARE + "echo %s ps; ps -axo pid=,ppid=,tty=,comm=" % nonce]
    for index, session in enumerate(sessions):
        out.append("echo; echo %s session %d" % (nonce, index))
        if session.get("pane"):
            tmux, pane = tmux_command(session.get("socket")), shlex.quote(session["pane"])
            out.append("%s display-message -p -t %s '%s' </dev/null 2>&1 && %s capture-pane -e -p -t %s -S -%d </dev/null"
                       % (tmux, pane, TMUX_LINE, tmux, pane, SCROLLBACK))
        else:
            # Terminal is read only while it runs: asking it when it does not would start it.
            out.append("if ps -axo comm= | grep -q '/Terminal.app/Contents/MacOS/Terminal$'; then\n"
                       "osascript - %d %d 2>&1 <<'OSA'\n%s\nOSA\nelse echo 'Terminal does not run'; fi"
                       % (session["window"], session.get("tab", 1), TERMINAL_SCRIPT))
    for index, checkout in enumerate(checkouts):  # last, so that a slow checkout costs no session its reading
        git = GIT + shlex.quote(checkout["path"])
        out.append("echo; echo %s checkout %d; %s rev-parse --short HEAD </dev/null 2>&1 && %s branch --show-current </dev/null && "
                   "%s status --porcelain --ignore-submodules=dirty </dev/null | wc -l" % (nonce, index, git, git, git))
    out.append("echo; echo %s end" % nonce)
    return "\n".join(out) + "\n"


def run_on(host, script, timeout=60):
    """Run a read-only script and return its parts, each under a line that starts with the nonce."""
    command = ["sh", "-s"]
    if host.get("ssh"):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host["ssh"]):  # neither an option of ssh nor user@host
            raise Problem("%s is not a bare host name or ssh alias" % host["ssh"])
        command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=12", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3"]
        for option in host.get("ssh_options", []):
            if not re.fullmatch(r"HostKeyAlias=[A-Za-z0-9][A-Za-z0-9.-]*", option):  # other options can run programs
                raise Problem("the only ssh option allowed here is HostKeyAlias=NAME; put others into the ssh configuration")
            command += ["-o", option]
        command += [host["ssh"], "sh -s"]
    nonce, errors, ended = "ROSTER-" + uuid.uuid4().hex, b"", "no answer within %d seconds" % timeout
    try:
        result = subprocess.run(command, input=script(nonce).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        output, errors, ended = result.stdout, result.stderr, "no complete answer (exit %d)" % result.returncode
    except subprocess.TimeoutExpired as error:
        output = error.stdout or b""
    except OSError as error:
        raise Problem(str(error))
    parts, name = {}, None
    for line in output.decode("utf-8", "replace").split("\n"):
        if line.startswith(nonce + " "):
            name = line[len(nonce) + 1:].strip()
            parts[name] = []
        elif name:
            parts[name].append(line)
    if "end" not in parts:
        if name:
            del parts[name]  # cut off; the parts before it are whole
        if len(parts) < 2:
            reason = clean(errors.decode("utf-8", "replace")).strip().splitlines()
            raise Problem(private(re.sub(r"[\w.+-]+@(?=[\w-])", "", reason[-1])) if reason else ended)
    return {key: "\n".join(value) for key, value in parts.items()}


def agent_kind(command):
    base = os.path.basename(command)
    if base == "claude" or "/claude/versions/" in command:
        return "claude"
    if base == "codex" or base.startswith("codex-"):
        return "codex"
    return "agy" if base == "agy" else ""


def parse_ps(text):
    """{pid: (parent, tty, agent or "")}"""
    table = {}
    for line in text.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), parts[2], agent_kind(parts[3].strip().lstrip("-")))
    return table


def agent_below(pid, table):
    """The first agent process at or below a pane's process: a pane started from a shell says "bash"."""
    todo = [pid] if pid in table else []
    while todo:
        current = todo.pop(0)
        if table[current][2]:
            return current, table[current][2]
        todo += sorted(child for child, (parent, _, _) in table.items() if parent == current)
    return None, ""


def read_host(host, sessions, checkouts=()):
    """One observation per session ({pid, agent_pid, agent, screen} or {error}) and one per checkout."""
    parts = run_on(host, lambda nonce: probe_script(sessions, nonce, checkouts))
    table, seen = parse_ps(parts.get("ps", "")), []
    for index, session in enumerate(sessions):
        head, _, screen = parts.get("session %d" % index, "no answer in time").partition("\n")
        failed = {"error": private(head.strip()) or "no answer", "gone": bool(GONE.search(clean(head)))}
        if session.get("pane"):
            fields = head.split("|", 4)
            if len(fields) != 5 or not fields[0].isdigit():
                gone = failed["gone"] or head.strip() == "|||:|"  # some versions of tmux print empty fields and no error
                seen.append({"error": "the pane is gone", "gone": True} if gone else failed)
                continue
            pid = int(fields[0])
            item: Dict[str, Any] = {"where": fields[3], "cwd": fields[4]}
        else:
            match = re.fullmatch(r"/dev/(ttys\d+)", head.strip())
            if not match:
                seen.append(dict(failed, error="the window is gone") if failed["gone"] else failed)
                continue
            tty = match.group(1)
            roots = [p for p, (parent, t, _) in table.items() if t == tty and table.get(parent, (0, "", ""))[1] != tty]
            if not roots:
                seen.append({"error": "no process is left in this window", "gone": True})
                continue
            pid, item = min(roots, key=lambda root: (agent_below(root, table)[0] is None, root)), {"where": tty}
        agent_pid, agent = agent_below(pid, table)
        item.update(pid=pid, agent_pid=agent_pid, agent=agent, screen=screen)
        seen.append(item)
    trees = []
    for index in range(len(checkouts)):
        values = parts.get("checkout %d" % index, "no answer in time").strip().splitlines()
        if len(values) == 3 and values[-1].strip().isdigit():
            trees.append({"head": values[0], "branch": values[1].strip(), "dirty": int(values[-1])})
        else:
            trees.append({"error": private(values[0]) if values else "no answer"})
    return seen, trees


# ---------------------------------------------------------------- judging a session

def place(session):
    where = session["host"] + (", tmux " + session["pane"] if session.get("pane") else "")
    return where + (", window %d" % session["window"] if session.get("window") else "") + (", tab %d" % session["tab"] if session.get("tab", 1) > 1 else "")


def spot(session):
    """What makes a place one place; the window beside a pane is only a view of it."""
    return (session.get("socket"), session["pane"]) if session.get("pane") else (session["window"], session.get("tab", 1))


def judge(session, seen, before, moment):
    """The state of a session from its screen, its process and its task in the roster."""
    task, detail, last_words = session.get("task"), "", ""
    row: Dict[str, Any] = {
        "name": session["name"], "group": "unknown", "text": "", "said": "", "notices": [], "print": "",
        "folder": os.path.basename(seen.get("cwd", "").rstrip("/")), "agent_pid": seen.get("agent_pid"), "added": session.get("added", ""),
    }
    if seen.get("error"):
        row.update(group="trouble" if seen.get("gone") else "unknown", text=seen["error"])
    elif session.get("pid") and seen.get("pid") and seen["pid"] != session["pid"]:
        row.update(group="trouble", text="another process is in this place; confirm which session it is before any input")
    elif "agent_pid" in seen and not seen["agent_pid"]:
        row.update(group="trouble", text="the agent has ended; only a shell is left")
    elif session.get("agent") and seen.get("agent") and seen["agent"] != session["agent"]:
        row.update(group="trouble", text="%s runs here, the roster says %s; confirm which session it is before any input" % (seen["agent"], session["agent"]))
    else:
        view = read_screen(seen.get("screen", ""), session.get("agent", ""))
        row.update(said=view["said"], notices=list(view["notices"]), print=fingerprint(seen.get("screen", "")))
        if session.get("agent_pid") and seen.get("agent_pid") and seen["agent_pid"] != session["agent_pid"]:
            row["notices"].append("the agent was restarted since it was added")
        state, detail = view["state"], view["detail"]
        last_words = view["digest"] if state in ("answer", "trouble", "idle") else ""
        if state == "working":
            row.update(group="working", text="Working" + (" for " + view["busy_for"] if view["busy_for"] else ""))
            if not task:
                row["notices"].append("the roster has no task for it")
        elif state == "answer":
            row.update(group="answer", text="Waits for an answer (%s)" % detail)
        elif state == "trouble":
            row.update(group="trouble", text=detail)
        elif state == "idle":
            done = bool(task and task.get("done_marker") and marker_shown(view["message"], task["done_marker"]))
            if task and detail and not done:
                row.update(group="answer", text="Waits for an answer (its last message: %s)" % detail)
            else:
                row.update(group="finished" if done else "stopped" if task else "free",
                           text="Says it is finished; not checked yet" if done else "Idle, and its last message has no end marker" if task else "Free")
                if detail:
                    row["notices"].append("its last message asks: " + detail)
        else:
            row["text"] = "The screen shows neither work nor an empty input box"
    keep = TIME.sub("#", row["text"]) if row["group"] in ("answer", "trouble") else ""
    row["key"] = [row["group"], task.get("since") if task else "", place(session), keep + " " + last_words]
    old = (before or {}).get(session["name"]) or {}
    if old.get("added") != row["added"]:
        old = {}  # another session under an old name
    # What was last known, across checks that could not read the session.
    last = old.get("known") if old.get("group") == "unknown" else old
    same = old if row["group"] == "unknown" else last
    if same and same["key"] == row["key"]:
        row.update(since=min(same["since"], stamp(moment)), earliest=same["earliest"])
    else:  # it began at some time after the last check that knew the state
        row.update(since=stamp(moment), earliest=last["seen"] if last else "")
    if row["earliest"] > row["since"]:
        row["earliest"] = ""  # the clock was set back, so nobody knows
    row["seen"] = stamp(moment) if row["group"] != "unknown" else last["seen"] if last else ""
    if row["group"] == "unknown" and last:
        row["known"] = {key: value for key, value in last.items() if key != "known"}
    row["still"] = min(last["still"], stamp(moment)) if last and row["print"] and last["print"] == row["print"] else stamp(moment)
    if row["group"] == "working" and (moment - parse_time(row["still"])).total_seconds() >= STUCK_MINUTES * 60:
        row["notices"].append("no visible change for " + span(row["still"], moment) + ", maybe stuck")
    return row


def lasted(row, moment):
    """How long a state has lasted, as far as the checks can tell."""
    low = span(row["since"], moment)
    if not row["earliest"]:
        return "at least " + low if row["since"] != stamp(moment) else "not known yet"
    high = span(row["earliest"], moment, up=True)
    if low == "0 min":
        return "at most " + high
    share = (moment - parse_time(row["since"])).total_seconds() / max(1.0, (moment - parse_time(row["earliest"])).total_seconds())
    return low if low == high else "about " + high if share > 0.9 else low + " to " + high


def headline(rows):
    counts = {name: sum(row["group"] == name for row in rows) for name, _ in GROUPS}
    idle = sum(counts[name] for name in IDLE)
    inner = ["%d %s" % (counts[name], words) for name, words in IDLE.items() if counts[name]]
    parts = ["%d working" % counts["working"], "%d idle" % idle + (" (" + ", ".join(inner) + ")" if inner else "")]
    parts += ["%d %s" % (counts[name], words) for name, words in GROUPS if name in ("answer", "trouble", "unknown") and counts[name]]
    return "%d session%s: %s." % (len(rows), "" if len(rows) == 1 else "s", ", ".join(parts)), dict(counts, idle=idle, total=len(rows))


def tree_words(tree):
    return tree.get("error") or "%s at %s, %s" % (tree["branch"] or "no branch", tree["head"],
                                                  "%d changed or new files" % tree["dirty"] if tree["dirty"] else "clean")


def changes(rows, before, trees=None, trees_before=None):
    if before is None:
        return ["first check of this roster"]
    words, out = dict(GROUPS), []
    for row in rows:
        old = before.get(row["name"])
        if not old or old.get("added") != row["added"]:
            out.append("%s: new in the roster, %s" % (row["name"], words[row["group"]]))
            continue
        if old["group"] != row["group"]:
            out.append("%s: %s -> %s" % (row["name"], words[old["group"]], words[row["group"]]))
        elif old["key"][3] != row["key"][3]:
            out.append("%s: still %s, with %s" % (row["name"], words[row["group"]], "a new last message" if row["group"] in IDLE else "something new: " + row["text"]))
        if old.get("agent_pid") and row["agent_pid"] and old["agent_pid"] != row["agent_pid"]:
            out.append("%s: the agent was restarted" % row["name"])
    names = {row["name"] for row in rows}
    out += ["%s: no longer in the roster" % name for name in before if name not in names]
    for name, tree in (trees or {}).items():
        old = (trees_before or {}).get(name)
        if old and tree_words(old) != tree_words(tree):
            out.append("%s: %s -> %s" % (name, tree_words(old), tree_words(tree)))
    return out


def cell(text):
    return re.sub(r"\s+", " ", str(text)).replace("|", "/").strip()


def markdown(roster, rows, trees, changed, moment, previous):
    order = {name: index for index, (name, _) in enumerate(GROUPS)}
    known = {session["name"]: session for session in roster["sessions"]}
    out = ["**%s, %s:** %s" % (cell(roster["name"]), moment.strftime("%H:%MZ %d %b"), headline(rows)[0]), "",
           "| Session | Role | Where | State | For | Task | Next |", "|---|---|---|---|---|---|---|"]
    for row in sorted(rows, key=lambda item: order[item["group"]]):
        session, task = known[row["name"]], known[row["name"]].get("task") or {}
        done = [item for item in roster.get("history", []) if item.get("session") == row["name"]]
        what = task or (done[-1] if done else {})
        what = ("" if task or not what else "none; last: ") + (what.get("what") or "none") + (" (%s)" % what["ref"] if what.get("ref") else "")
        out.append("| " + " | ".join(cell(value) for value in (
            row["name"], session.get("role", ""), place(session) + (", in " + row["folder"] if row["folder"] else ""),
            "; ".join([row["text"]] + row["notices"]), lasted(row, moment), what, task.get("next", ""))) + " |")
    said = [(row["name"], row["said"]) for row in rows if row["group"] == "working" and row["said"]]
    if said:
        out += ["", "What the working sessions show as their current step (their claim, not checked):"]
        out += ["- %s: %s" % (name, cell(words)) for name, words in said]
    if trees:
        out += ["", "Checkouts:"] + ["- %s: %s" % (cell(name), cell(tree_words(tree))) for name, tree in trees.items()]
    out += ["", "Changes since %s: %s." % (previous or "the start", cell("; ".join(changed)) if changed else "none")]
    if roster.get("waiting_on_owner"):
        out += ["", "Waiting on the owner:"]
        out += ["%d. %s" % (number, cell(item)) for number, item in enumerate(roster["waiting_on_owner"], 1)]
    return "\n".join(out)


# ---------------------------------------------------------------- the roster file

def write_private(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(value, out, indent=2, ensure_ascii=False)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, str(path))
    except BaseException:
        os.unlink(name)
        raise


@contextlib.contextmanager
def alone(path, needed=True):
    """One writer at a time: agents like to send several commands at once, and each rewrites the whole file."""
    handle = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = os.open(str(path) + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(handle, fcntl.LOCK_EX)
    except OSError:
        if needed:
            raise
    try:
        yield
    finally:
        if handle is not None:
            os.close(handle)


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise Problem("%s cannot be read: %s" % (path, error.strerror))
    except ValueError as error:
        raise Problem("%s is not valid JSON: %s" % (path, error))


def load(path):
    if not path.exists():
        raise Problem("there is no roster at %s; start one with: init TITLE" % path)
    roster = read_json(path)
    if not isinstance(roster, dict) or not isinstance(roster.get("sessions"), list):
        raise Problem("%s is not a roster" % path)
    for session in roster["sessions"]:
        if not (isinstance(session, dict) and session.get("name") and session.get("host") and (session.get("pane") or session.get("window"))):
            raise Problem("%s holds a session without a name, a host or a place" % path)
        try:
            re.compile((session.get("task") or {}).get("done_marker") or "")
            valid = all(isinstance(session.get(key, 1), int) for key in ("window", "tab"))
        except (re.error, AttributeError, TypeError):
            valid = False
        if not valid:
            raise Problem("%s: the window, the tab or the end marker of %s is not valid" % (path, session["name"]))
    return roster


def sound(row):
    """Does a row of the last observation hold what the next check reads from it?"""
    for key in ("since", "still", "seen", "earliest"):
        if row[key] or key in ("since", "still"):
            parse_time(row[key])
    return (row["group"] in dict(GROUPS) and len(row["key"]) == 4 and all(isinstance(item, str) for item in row["key"] + row["notices"] + [row["print"], row["added"]])
            and ("known" not in row or sound(row["known"])))


def last_check(path):
    """The last observation, or nothing when it is missing, damaged or of another version of this program."""
    if not path.exists():
        return {}
    try:
        last = read_json(path)
        parse_time(last["at"])
        if last["version"] == VERSION and all(sound(row) for row in last["rows"].values()) and all(tree_words(tree) for tree in last["checkouts"].values()):
            return last
    except (Problem, KeyError, TypeError, AttributeError):
        pass
    print("roster: the last observation in %s cannot be used, so this counts as a first check" % path, file=sys.stderr)
    return {}


def find(roster, name):
    for session in roster["sessions"]:
        if session["name"] == name:
            return session
    raise Problem("%s is not in the roster; it has: %s" % (name, ", ".join(s["name"] for s in roster["sessions"]) or "nobody"))


def host_of(roster, name):
    if name not in roster.get("hosts", {}):
        raise Problem("host %s is not in the roster; add it with: host %s --ssh ALIAS" % (name, name))
    return roster["hosts"][name]


def observe(roster, snapshot=None):
    sessions, checkouts, found, trees = roster["sessions"], roster.get("checkouts", []), {}, {}
    if snapshot is not None:
        absent = {"error": "not in the snapshot"}
        return ({s["name"]: snapshot.get("sessions", {}).get(s["name"], absent) for s in sessions},
                {c["name"]: snapshot.get("checkouts", {}).get(c["name"], absent) for c in checkouts})

    def one(name):
        mine, own = [s for s in sessions if s["host"] == name], [c for c in checkouts if c["host"] == name]
        try:
            seen, tree = read_host(host_of(roster, name), mine, own)
        except Problem as error:
            seen, tree = [{"error": "%s cannot be read: %s" % (name, error)}] * len(mine), [{"error": "not read"}] * len(own)
        return zip((s["name"] for s in mine), seen), zip((c["name"] for c in own), tree)

    names = sorted({item["host"] for item in sessions + checkouts})
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(names))) as pool:
        for seen, tree in pool.map(one, names):
            found.update(seen)
            trees.update(tree)
    return found, {c["name"]: trees[c["name"]] for c in checkouts}


def command_check(args, path):
    """One check at a time: a slow one would replace the newer observation of a fast one."""
    saving = not args.no_save and not args.snapshot  # a snapshot is not the sessions, so the next check must not be compared with it
    with alone(path.with_name(path.name + ".state.json"), needed=False) if saving and path.exists() else contextlib.nullcontext():
        check(args, path, saving)


def check(args, path, saving):
    roster = load(path)
    if not roster["sessions"]:
        raise Problem("the roster has no session yet; see: discover, add")
    saved = path.with_name(path.name + ".state.json")
    last = last_check(saved)
    before = last.get("rows")
    moment = parse_time(args.now) if args.now else now()  # before the screens are read: what they show is at least that new
    found, trees = observe(roster, read_json(Path(args.snapshot)) if args.snapshot else None)
    rows = [judge(session, found[session["name"]], before, moment) for session in roster["sessions"]]
    changed = changes(rows, before, trees, last.get("checkouts"))
    text, counts = headline(rows)
    noted = [[re.sub(r"\d+", "#", " ".join(row["notices"])) for row in which] for which in (rows, [(before or {}).get(row["name"], {"notices": []}) for row in rows])]
    if args.json:
        print(json.dumps({"at": stamp(moment), "headline": text, "counts": counts, "rows": rows, "changes": changed, "checkouts": trees,
                          "waiting_on_owner": roster.get("waiting_on_owner", [])}, indent=2, ensure_ascii=False))
    elif args.brief and before and not changed and noted[0] == noted[1]:
        print("%s No change since %s." % (text, last["at"]))
    else:
        print(markdown(roster, rows, trees, changed, moment, last.get("at", "")))
    if saving:
        try:
            write_private(saved, {"version": VERSION, "at": stamp(moment), "rows": {row["name"]: row for row in rows}, "checkouts": trees})
        except OSError as error:
            raise Problem("this observation could not be saved, so the next check cannot be compared with it: %s" % error.strerror)


def command_discover(args, path):
    host = {"ssh": args.ssh, "ssh_options": args.ssh_option} if args.ssh else {} if args.host == "local" else host_of(load(path), args.host)
    parts = run_on(host, lambda nonce: PREPARE + "echo %s ps; ps -axo pid=,ppid=,tty=,comm=; echo %s panes; %s list-panes -a -F '%s' 2>&1; "
                   "echo %s end\n" % (nonce, nonce, tmux_command(args.socket), TMUX_LINE, nonce))
    table, panes, held = parse_ps(parts["ps"]), {}, set()
    for line in parts.get("panes", "no answer in time").splitlines():
        fields = line.split("|", 4)
        if len(fields) == 5 and fields[0].isdigit():
            panes.setdefault(fields[2], fields)  # a window linked into a viewer session is listed twice
        elif line.strip():
            print("tmux says: " + private(line))
    if panes:
        print("| Pane | Window | Agent | PID | Folder |\n|---|---|---|---|---|")
    else:
        print("No tmux pane could be listed. That is not proof that no session runs.")
    for pane, fields in sorted(panes.items(), key=lambda item: int(item[0][1:])):
        pid, agent = agent_below(int(fields[0]), table)
        held.add(pid)
        print("| %s | %s | %s | %s | %s |" % (pane, cell(fields[3]), agent or "none", pid or "", cell(fields[4])))
    outside = [(pid, tty, name) for pid, (_, tty, name) in sorted(table.items())
               if name and tty.startswith("ttys") and not held.intersection(ancestry(pid, table))]
    if outside:
        print("\nAgents outside this tmux server (in a Terminal window or another server):")
        for pid, tty, name in outside:
            print("- %s, PID %d on %s" % (name, pid, tty))


def ancestry(pid, table):
    out = []
    while pid in table and pid not in out:
        out.append(pid)
        pid = table[pid][0]
    return out


def add_session(args, roster):
    if any(session["name"] == args.session for session in roster["sessions"]):
        raise Problem("%s is in the roster already; remove it first" % args.session)
    if not args.pane and not args.window:
        raise Problem("give --pane or --window")
    if args.pane and not re.fullmatch(r"%\d+", args.pane):
        raise Problem("--pane takes the pane's own id, such as %12: names and numbers of windows can change")
    session = {"name": args.session, "role": args.role, "host": args.host}
    session.update({key: value for key, value in (("pane", args.pane), ("socket", args.socket), ("window", args.window), ("tab", args.tab)) if value})
    seen = read_host(host_of(roster, args.host), [session])[0][0]
    if seen.get("error"):
        raise Problem("%s cannot be added: %s" % (args.session, seen["error"]))
    if not seen["agent_pid"]:
        raise Problem("%s cannot be added: no claude, codex or agy runs there" % args.session)
    for other in roster["sessions"]:
        if other["host"] == args.host and (other.get("agent_pid") == seen["agent_pid"] or spot(other) == spot(session)):
            raise Problem("%s cannot be added: %s is this session already" % (args.session, other["name"]))
    session.update(agent=seen["agent"], pid=seen["pid"], agent_pid=seen["agent_pid"], added=dt.datetime.now(dt.timezone.utc).isoformat())
    roster["sessions"].append(session)
    print("added %s: %s, PID %d, in %s" % (args.session, seen["agent"], seen["agent_pid"], seen.get("cwd") or seen["where"]))


def assign_task(args, roster):
    session = find(roster, args.session)
    if session.get("task"):
        raise Problem("%s still has the task: %s. Close it first with: close" % (args.session, session["task"]["what"]))
    if args.done_marker:
        try:
            re.compile(args.done_marker)
        except re.error as error:
            raise Problem("--done-marker is not a valid pattern: %s" % error)
        if not args.offline:
            seen = read_host(host_of(roster, session["host"]), [session])[0][0]
            if seen.get("error"):
                print("roster: %s was not read (%s), so nobody looked whether the end marker is on its screen already" % (args.session, seen["error"]), file=sys.stderr)
            lines = [line for line in clean(seen.get("screen", "")).split("\n") if line.strip()][-60:]
            if marker_shown(lines, args.done_marker):
                raise Problem("this end marker is on the screen of %s already, from earlier work or in the message you sent, so the next check would call "
                              "the task finished. Use a pattern that the message does not match, such as READY [0-9a-f]{40} for 'READY <full commit>'; "
                              "--offline skips this look" % args.session)
    session["task"] = {key: value for key, value in (("what", args.what), ("ref", args.ref), ("done_marker", args.done_marker),
                                                     ("next", args.next), ("since", stamp(now()))) if value}


def edit_waiting(args, roster):
    items = roster.setdefault("waiting_on_owner", [])
    if args.clear:
        if args.clear.isdigit():
            hits = [int(args.clear) - 1] if 0 < int(args.clear) <= len(items) else []
        else:
            hits = [index for index, item in enumerate(items) if args.clear.lower() in item.lower()]
        if len(hits) != 1:
            raise Problem("%s on the list for %s; give the number of one entry" % ("%d entries are" % len(hits) if hits else "nothing is", args.clear))
        del items[hits[0]]
    if args.add:
        items.append(args.add)
    print("\n".join("%d. %s" % pair for pair in enumerate(items, 1)) or "nothing waits on the owner")


def command_edit(args, path):
    with alone(path):
        if args.command == "init":
            if path.exists():
                raise Problem("%s exists already" % path)
            write_private(path, {"name": args.name, "hosts": {"local": {}}, "sessions": [], "checkouts": [], "waiting_on_owner": [], "history": []})
            print("started %s" % path)
            return
        roster = load(path)
        if args.command == "host":  # a host that cannot be read is not worth a place on the roster
            twin = next((name for name, other in roster.get("hosts", {}).items() if name != args.host and other.get("ssh") == args.ssh), None)
            if twin:
                raise Problem("%s is the host %s already; a session would be counted twice" % (args.ssh, twin))
            host = {"ssh": args.ssh, "ssh_options": args.ssh_option}
            run_on(host, lambda nonce: "echo %s ready; echo %s end\n" % (nonce, nonce))
            roster.setdefault("hosts", {})[args.host] = host
        elif args.command == "add":
            add_session(args, roster)
        elif args.command == "remove":
            session = find(roster, args.session)
            if session.get("task"):
                raise Problem("%s still has the task: %s. Close it first with: close" % (args.session, session["task"]["what"]))
            roster["sessions"].remove(session)
        elif args.command == "assign":
            assign_task(args, roster)
        elif args.command == "close":
            session = find(roster, args.session)
            if not session.get("task"):
                raise Problem("%s has no open task" % args.session)
            roster.setdefault("history", []).append(dict(session.pop("task"), session=args.session, closed=stamp(now()), result=args.result))
        elif args.command == "waiting":
            edit_waiting(args, roster)
        elif args.command == "checkout":
            host_of(roster, args.host)
            kept = [item for item in roster.get("checkouts", []) if item["name"] != args.label]
            roster["checkouts"] = kept + [{"name": args.label, "host": args.host, "path": args.path}]
        write_private(path, roster)


def parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--roster", default=argparse.SUPPRESS, help="the roster file (or $SESSION_ROSTER)")
    top = argparse.ArgumentParser(description="Roster of the sessions one orchestrator runs. It only reads the sessions.", parents=[common])
    sub = top.add_subparsers(dest="command", required=True)

    def command(name, text):
        return sub.add_parser(name, help=text, description=text, parents=[common])

    p = command("init", "start a roster")
    p.add_argument("name", help="title of the report, such as 'Release work'")
    p = command("host", "name another Mac; 'local' is there from the start")
    p.add_argument("host")
    p.add_argument("--ssh", required=True, help="bare host name or ssh alias")
    p.add_argument("--ssh-option", action="append", default=[], help="only HostKeyAlias=NAME")
    p = command("discover", "list the tmux panes of a Mac and the agents in them")
    p.add_argument("host", nargs="?", default="local")
    p.add_argument("--ssh", help="read this host without a roster")
    p.add_argument("--ssh-option", action="append", default=[], help="with --ssh, only HostKeyAlias=NAME")
    p.add_argument("--socket", help="path of another tmux server socket")
    p = command("add", "add a session; its process is recorded")
    p.add_argument("session")
    p.add_argument("--host", default="local")
    p.add_argument("--role", default="", help="what it is for, such as 'writer' or 'reviewer, read-only'")
    p.add_argument("--pane", help="tmux pane id, such as %%12")
    p.add_argument("--socket", help="path of another tmux server socket")
    p.add_argument("--window", type=int, help="Terminal window id, for a session outside tmux or for the view of a pane")
    p.add_argument("--tab", type=int, help="tab of that window, default 1")
    p = command("remove", "take a session off the roster; the session itself is not touched")
    p.add_argument("session")
    p = command("assign", "note the task a session was given; it sends nothing")
    p.add_argument("session")
    p.add_argument("what")
    p.add_argument("--ref", help="issue or pull request")
    p.add_argument("--done-marker", help="pattern for the whole line that ends the hand-back; see SKILL.md")
    p.add_argument("--next", help="what follows when it is done")
    p.add_argument("--offline", action="store_true", help="do not look at the screen for the marker")
    p = command("close", "close a task after you checked its result")
    p.add_argument("session")
    p.add_argument("--result", required=True)
    p = command("waiting", "show, add or clear what waits on the owner")
    p.add_argument("--add")
    p.add_argument("--clear", help="remove one entry: its number, or text that only it holds")
    p = command("checkout", "also report branch and state of a checkout")
    p.add_argument("label")
    p.add_argument("path", help="full path on its host")
    p.add_argument("--host", default="local")
    p = command("check", "read every session and report")
    p.add_argument("--json", action="store_true")
    p.add_argument("--brief", action="store_true", help="one line when nothing changed")
    p.add_argument("--no-save", action="store_true", help="do not keep this observation as the last one (never kept with --snapshot)")
    p.add_argument("--snapshot", help="read the screens from this file, not from the sessions")
    p.add_argument("--now", help=argparse.SUPPRESS)
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    chosen = getattr(args, "roster", None) or os.environ.get("SESSION_ROSTER")
    if not chosen and not (args.command == "discover" and (args.ssh or args.host == "local")):
        print("roster: give --roster FILE or set SESSION_ROSTER", file=sys.stderr)
        return 2
    path = Path(chosen).expanduser() if chosen else None
    try:
        {"check": command_check, "discover": command_discover}.get(args.command, command_edit)(args, path)
    except (Problem, OSError) as error:
        print("roster: %s" % error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
