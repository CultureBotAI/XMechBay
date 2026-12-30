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
import datetime as dt
import hashlib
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

ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")
SGR = re.compile(r"\x1b\[([0-9;:]*)m")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
COMPOSER = re.compile(r"^[│\s]*[❯›»>](?=\s|$)")
CHOICE = re.compile(r"^[│\s]*[❯›»>]\s*\d+[.)]\s")
PLACEHOLDER = re.compile(r"Ask Codex to do anything|Try \"")

PROMPTS = (
    ("sign-in", r"Sign in with|authentication required|Log in to continue|Please run /login|Select login method"),
    ("trust", r"Do you trust|Trust this folder|trust the (?:files|contents)"),
    ("update", r"Skip until next version|Update now"),
    ("approval", r"Requesting permission|Allow command|Do you want to (?:proceed|allow|make|create|run|overwrite)|"
                 r"Would you like to (?:run|proceed|make|grant)|Run this command\?|Allow access to|Accept changes\?"),
    ("question", r"Enter to select|↑/↓ to navigate|to navigate questions|Type your answer|⇧← to answer|"
                 r"Press enter to confirm|\[y/N\]|\(y/n\)"),
)
LIMIT = re.compile(r"hit your .{0,24}limit|usage limit reached|limit reached|Goal hit usage limits|out of credits", re.I)
ERROR = re.compile(r"API Error|stream disconnected|Connection error|Internal server error|Overloaded|"
                   r"Request timed out|connection lost", re.I)
PAUSED = re.compile(r"Goal (?:paused|stalled|blocked)[^·|]*", re.I)
BUSY = re.compile(r"esc to interrupt", re.I)
BUSY_IN_BRACKETS = re.compile(r"\([^)]*esc to interrupt", re.I)
AGY_BUSY = re.compile(r"^\s*esc to cancel\b", re.I)
SPINNER = re.compile(r"^\s*(?:[✻✽✶✳✢·*]\s+\S.*…|[⠁-⣿]\s)")
ELAPSED = re.compile(r"\((?:[^()]*·\s*)?((?:\d+h\s*)?(?:\d+m\s*)?\d+s)\b")
SAID = re.compile(r"^\s*[⏺•●]\s+(?=\S)")
STEP = re.compile(r"…\s*\(([^·()]*[^·()\d\s][^·()]*?)\s*·\s*(?:\d+h|\d+m|\d+s)")  # the step a plan is at, in Claude's spinner
NOTICES = (
    (re.compile(r"(\d+)% until auto-compact"), r"context almost full (\1% left)"),
    (re.compile(r"(\d+)% context left"), r"\1% context left"),
    (re.compile(r"used (\d+)% of your [^·\n]{0,40}?limit", re.I), r"\1% of a usage limit used"),
    (re.compile(r"/restart to (?:apply|update)", re.I), "update waits for a restart"),
    (re.compile(r"\b(\d+) (?:background )?(?:shells?|tasks?|agents?) (?:still )?running", re.I), r"\1 background task(s) running"),
)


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


def span(start, end):
    minutes = max(0, int((end - parse_time(start)).total_seconds() // 60))
    if minutes < 60:
        return "%d min" % minutes
    if minutes < 48 * 60:
        return "%d h %02d min" % divmod(minutes, 60)
    return "%d days" % (minutes // 1440)


def clean(text):
    """Screen text for a report: no escape sequences, no account address."""
    return EMAIL.sub("[account]", ANSI.sub("", text)).replace(NBSP, " ")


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
    return ANSI.sub("", "".join(out)).replace(NBSP, " ")


def typed_text(line):
    """Text after the prompt sign of an input box."""
    return line.strip(" │")[1:].strip(" │▏█")


def find_dialog(lines):
    text = "\n".join(lines)
    for name, pattern in PROMPTS:
        if re.search(pattern, text, re.I):
            return name
    return "question" if any(CHOICE.match(line) for line in lines) else ""


def read_screen(raw):
    """What a screen says about its session. Every answer is a reading of the screen, not proof."""
    pairs = [(line, clean(line).rstrip()) for line in raw.split("\n")]
    pairs = [(line, text) for line, text in pairs if text.strip()]
    lines = [text for _, text in pairs]
    seen = {"state": "unknown", "detail": "", "busy_for": "", "notices": [], "said": ""}
    if not lines:
        return seen
    foot, near = lines[-4:], lines[-12:]
    for pattern, words in NOTICES:
        match = pattern.search("\n".join(near))
        if match:
            seen["notices"].append(match.expand(words))
    said = [text for text in lines if SAID.match(text) and not BUSY.search(text)]
    if said:
        seen["said"] = SAID.sub("", said[-1])[:160]

    # The input box is the lowest line that starts with a prompt sign. A dialog replaces it, so with
    # an input box on the screen the words of a dialog are only part of the conversation; below the
    # last message of the operator, which starts with the same sign, they are a dialog.
    composer = None
    for index in range(len(lines) - 1, max(-1, len(lines) - 13), -1):
        if CHOICE.match(lines[index]):
            break
        if COMPOSER.match(lines[index]):
            composer = index
            break
    if composer is not None and find_dialog(lines[composer + 1:]):
        composer = None
    dialog = "" if composer is not None else find_dialog(lines[-14:])

    spinner = [text for text in near if SPINNER.match(text)]
    if dialog == "question" and not any(CHOICE.match(text) for text in near) and any(BUSY.search(text) for text in foot):
        dialog = ""  # words of a question in the output of a session that works
    if dialog:
        tail = lines[-14:]
        first = next((index for index, text in enumerate(tail) if re.match(r"^[│\s]*(?:[❯›»>]\s*)?1[.)]\s", text)), len(tail))
        asked = [text.strip(" │") for text in tail[max(0, first - 4):first] if re.search(r"\w", text) and not COMPOSER.match(text)]
        seen.update(state="answer", detail=dialog + (": " + " / ".join(asked)[-240:] if asked else ""))
        return seen
    if (any(BUSY.search(text) for text in foot) or any(BUSY_IN_BRACKETS.search(text) for text in near)
            or any(AGY_BUSY.match(text) for text in foot) or (spinner and composer is not None)):
        elapsed = [match.group(1) for match in (ELAPSED.search(text) for text in near
                                               if SPINNER.match(text) or BUSY.search(text)) if match]
        step = STEP.search(" ".join(near))
        seen.update(state="working", busy_for=elapsed[-1] if elapsed else "", said=step.group(1).strip() if step else seen["said"])
        return seen
    above = "\n".join(lines[max(0, (len(lines) if composer is None else composer) - 6):])
    for pattern, words in ((LIMIT, "usage limit"), (ERROR, "error on the screen")):
        match = pattern.search(above)
        if match:
            seen.update(state="trouble", detail="%s: %s" % (words, match.group(0)))
            return seen
    paused = PAUSED.search("\n".join(foot))
    if paused:
        seen.update(state="trouble", detail=paused.group(0).strip())
        return seen
    if composer is not None:
        seen["state"] = "idle"
        whole, bright = typed_text(lines[composer]), typed_text(bright_text(pairs[composer][0]))
        if PLACEHOLDER.match(whole):
            pass
        elif whole and "\x1b" not in pairs[composer][0]:
            seen["detail"] = "text in the input box, maybe only a suggestion"
        elif bright and not (len(bright) == 1 and len(whole) > 1):  # the cursor lights up one letter of a suggestion
            seen["detail"] = "unsent text in the input box"
        message = [text for text in lines[max(0, composer - 9):composer] if re.search(r"\w", text) and not re.match(r"^\s*[✻✽✶✳✢·]\s", text)]
        if re.search(r"\?(?:\s|$)", "\n".join(message[-3:])):
            seen["notices"].append("its last message seems to ask something; read it")
    elif "? for shortcuts" in "\n".join(foot):
        seen["state"] = "idle"
    return seen


def fingerprint(raw):
    """Digest of a screen without what changes by itself: numbers, spinners, tips."""
    lines = [clean(line).strip() for line in raw.split("\n")]
    kept = [re.sub(r"\d+", "#", line) for line in lines
            if line and not SPINNER.match(line) and not BUSY.search(line) and "Tip:" not in line]
    return hashlib.sha256("\n".join(kept).encode()).hexdigest()[:16]


def marker_shown(raw, marker):
    """Is the end marker among the last lines? The screen may break it over two lines."""
    lines = [clean(line).strip() for line in raw.split("\n")]
    return bool(re.search(marker, re.sub(r"\s+", " ", " ".join([line for line in lines if line][-60:]))))


# ---------------------------------------------------------------- reading a host

TMUX_LINE = "#{pane_pid}|#{pane_dead}|#{pane_id}|#{session_name}:#{window_name}|#{pane_current_path}"
PREPARE = "PATH=$PATH:/opt/homebrew/bin:/usr/local/bin; LC_ALL=en_US.UTF-8; export PATH LC_ALL\n"
TERMINAL_SCRIPT = """on run argv
tell application "Terminal"
set w to window id ((item 1 of argv) as integer)
set t to tab ((item 2 of argv) as integer) of w
return (tty of t) & linefeed & (contents of t)
end tell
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
        elif session.get("window"):
            # Terminal is read only while it runs: asking it when it does not would start it.
            out.append("if ps -axo comm= | grep -q '/Terminal.app/Contents/MacOS/Terminal$'; then\n"
                       "osascript - %d %d 2>&1 <<'OSA'\n%s\nOSA\nelse echo 'Terminal does not run'; fi"
                       % (session["window"], session.get("tab", 1), TERMINAL_SCRIPT))
    for index, checkout in enumerate(checkouts):
        git = "git --no-optional-locks -C " + shlex.quote(checkout["path"])
        out.append("echo; echo %s checkout %d; %s rev-parse --short HEAD </dev/null 2>&1 && %s branch --show-current </dev/null && "
                   "%s status --porcelain </dev/null | wc -l" % (nonce, index, git, git, git))
    out.append("echo; echo %s end" % nonce)
    return "\n".join(out) + "\n"


def run_on(host, script, timeout=60):
    """Run a read-only script and return its parts, one per line that starts with the nonce."""
    command = ["sh", "-s"]
    if host.get("ssh"):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host["ssh"]):  # neither an option of ssh nor user@host
            raise Problem("%s is not a bare host name or ssh alias" % host["ssh"])
        command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=12"]
        for option in host.get("ssh_options", []):
            command += ["-o", option]
        command += [host["ssh"], "sh -s"]
    nonce = "ROSTER-" + uuid.uuid4().hex
    try:
        result = subprocess.run(command, input=script(nonce).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Problem("no answer within %d seconds" % timeout)
    except OSError as error:
        raise Problem(str(error))
    parts, name = {}, None
    for line in result.stdout.decode("utf-8", "replace").split("\n"):
        if line.startswith(nonce + " "):
            name = line[len(nonce) + 1:].strip()
            parts[name] = []
        elif name:
            parts[name].append(line)
    if "end" not in parts:
        reason = clean(result.stderr.decode("utf-8", "replace")).strip().splitlines()
        raise Problem(reason[-1][:160] if reason else "no complete answer (exit %d)" % result.returncode)
    return {key: "\n".join(value) for key, value in parts.items()}


def parse_ps(text):
    table = {}
    for line in text.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), parts[2], os.path.basename(parts[3].strip().lstrip("-")))
    return table


def agent_below(pid, table):
    """The first agent process at or below a pane's process: a pane started from a shell says "bash"."""
    todo = [pid]
    while todo:
        current = todo.pop(0)
        if current in table and table[current][2] in AGENTS:
            return current, table[current][2]
        todo += sorted(child for child, (parent, _, _) in table.items() if parent == current)
    return None, ""


def read_host(host, sessions, checkouts=()):
    """One observation per session ({pid, agent_pid, agent, screen} or {error}) and one per checkout."""
    parts = run_on(host, lambda nonce: probe_script(sessions, nonce, checkouts))
    table, seen = parse_ps(parts["ps"]), []
    for index, session in enumerate(sessions):
        head, _, screen = parts.get("session %d" % index, "").partition("\n")
        if session.get("pane"):
            fields = head.split("|", 4)
            if len(fields) != 5 or not fields[0].isdigit():
                gone = not head.strip() or "can't find" in head or "no server" in head
                seen.append({"error": "the pane is gone" if gone else clean(head)[:120], "gone": True})
                continue
            pid = int(fields[0])
            item: Dict[str, Any] = {"where": fields[3], "cwd": fields[4]}
        elif session.get("window"):
            match = re.fullmatch(r"/dev/(ttys\d+)", head.strip())
            if not match:
                seen.append({"error": clean(head).strip()[:120] or "the window is gone", "gone": True})
                continue
            tty = match.group(1)
            roots = [p for p, (parent, t, _) in table.items() if t == tty and table.get(parent, (0, "", ""))[1] != tty]
            pid, item = (min(roots) if roots else 0), {"where": tty}
        else:
            seen.append({"error": "the roster names no pane and no window"})
            continue
        agent_pid, agent = agent_below(pid, table)
        item.update(pid=pid, agent_pid=agent_pid, agent=agent, screen=screen)
        seen.append(item)
    trees = []
    for index in range(len(checkouts)):
        values = parts.get("checkout %d" % index, "").strip().splitlines()
        if len(values) == 3 and values[-1].strip().isdigit():
            trees.append({"head": values[0], "branch": values[1].strip(), "dirty": int(values[-1])})
        else:
            trees.append({"error": clean(values[0])[:120] if values else "no answer"})
    return seen, trees


# ---------------------------------------------------------------- judging a session

def judge(session, seen, before, moment):
    """The state of a session from its screen, its process and its task in the roster."""
    task = session.get("task")
    row: Dict[str, Any] = {
        "name": session["name"], "group": "unknown", "text": "", "said": "", "notices": [], "print": "",
        "folder": os.path.basename(seen.get("cwd", "").rstrip("/")),
    }
    if seen.get("error"):
        row.update(group="trouble" if seen.get("gone") else "unknown", text=seen["error"])
    elif session.get("pid") and seen.get("pid") and seen["pid"] != session["pid"]:
        row.update(group="trouble", text="another process is in this place; confirm which session it is before any input")
    elif "agent_pid" in seen and not seen["agent_pid"]:
        row.update(group="trouble", text="the agent has ended; only a shell is left")
    else:
        view = read_screen(seen.get("screen", ""))
        row.update(said=view["said"], notices=list(view["notices"]), print=fingerprint(seen.get("screen", "")))
        if session.get("agent_pid") and seen.get("agent_pid") and seen["agent_pid"] != session["agent_pid"]:
            row["notices"].append("the agent was restarted since it was added")
        state, detail = view["state"], view["detail"]
        if state == "working":
            row.update(group="working", text="Working" + (" for " + view["busy_for"] if view["busy_for"] else ""))
            if not task:
                row["notices"].append("the roster has no task for it")
        elif state == "answer":
            row.update(group="answer", text="Waits for an answer (%s)" % detail)
        elif state == "trouble":
            row.update(group="trouble", text=detail)
        elif state == "idle":
            if task and task.get("done_marker") and marker_shown(seen["screen"], task["done_marker"]):
                row.update(group="finished", text="Says it is finished; not checked yet")
            elif task:
                row.update(group="stopped", text="Idle, and its task has no end marker on the screen")
            else:
                row.update(group="free", text="Free")
            if detail:
                row["notices"].append(detail)
        else:
            row["text"] = "The screen shows neither work nor an input box"
    old = (before or {}).get(session["name"]) or {}
    row["key"] = [row["group"], task.get("since") if task else None]
    same = old.get("key") == row["key"]
    row["since"] = old["since"] if same else stamp(moment)
    row["since_known"] = old["since_known"] if same else bool(old)  # the first check cannot know when a state began
    row["still"] = old["still"] if row["print"] and old.get("print") == row["print"] else stamp(moment)
    if row["group"] == "working" and (moment - parse_time(row["still"])).total_seconds() >= STUCK_MINUTES * 60:
        row["notices"].append("no visible change for " + span(row["still"], moment) + ", maybe stuck")
    return row


def headline(rows):
    counts = {name: sum(row["group"] == name for row in rows) for name, _ in GROUPS}
    idle = sum(counts[name] for name in IDLE)
    inner = ["%d %s" % (counts[name], words) for name, words in IDLE.items() if counts[name]]
    parts = ["%d working" % counts["working"], "%d idle" % idle + (" (" + ", ".join(inner) + ")" if inner else "")]
    parts += ["%d %s" % (counts[name], words) for name, words in GROUPS if name in ("answer", "trouble", "unknown") and counts[name]]
    return "%d session%s: %s." % (len(rows), "" if len(rows) == 1 else "s", ", ".join(parts)), dict(counts, idle=idle, total=len(rows))


def changes(rows, before):
    if before is None:
        return ["first check of this roster"]
    words, out = dict(GROUPS), []
    for row in rows:
        old = before.get(row["name"])
        if not old:
            out.append("%s: new in the roster, %s" % (row["name"], words[row["group"]]))
        elif old["group"] != row["group"]:
            out.append("%s: %s -> %s" % (row["name"], words[old["group"]], words[row["group"]]))
    names = {row["name"] for row in rows}
    return out + ["%s: no longer in the roster" % name for name in before if name not in names]


def cell(text):
    return re.sub(r"\s+", " ", str(text)).replace("|", "/").strip()


def place(session, row):
    where = session["host"] + (", tmux " + session["pane"] if session.get("pane") else "")
    where += ", window %d" % session["window"] if session.get("window") else ""
    return where + (", in " + row["folder"] if row["folder"] else "")


def markdown(roster, rows, trees, changed, moment, previous):
    order = {name: index for index, (name, _) in enumerate(GROUPS)}
    known = {session["name"]: session for session in roster["sessions"]}
    out = ["**%s, %s:** %s" % (cell(roster["name"]), moment.strftime("%H:%MZ %d %b"), headline(rows)[0]), "",
           "| Session | Role | Where | State | For | Task | Next |", "|---|---|---|---|---|---|---|"]
    for row in sorted(rows, key=lambda item: order[item["group"]]):
        session, task = known[row["name"]], known[row["name"]].get("task") or {}
        lasted = span(row["since"], moment)
        if not row["since_known"]:
            lasted = "at least " + lasted if row["since"] != stamp(moment) else "not known yet"
        done = [item for item in roster.get("history", []) if item.get("session") == row["name"]]
        what = task or (done[-1] if done else {})
        what = ("" if task or not what else "none; last: ") + (what.get("what") or "none") + (" (%s)" % what["ref"] if what.get("ref") else "")
        out.append("| " + " | ".join(cell(value) for value in (
            row["name"], session.get("role", ""), place(session, row), "; ".join([row["text"]] + row["notices"]),
            lasted, what, task.get("next", ""))) + " |")
    said = [(row["name"], row["said"]) for row in rows if row["group"] == "working" and row["said"]]
    if said:
        out += ["", "What the working sessions show as their current step (their claim, not checked):"]
        out += ["- %s: %s" % (name, cell(words)) for name, words in said]
    if trees:
        out += ["", "Checkouts:"]
        for checkout, tree in zip(roster["checkouts"], trees):
            state = tree.get("error") or "%s at %s, %s" % (tree["branch"] or "no branch", tree["head"],
                                                          "%d changed or new files" % tree["dirty"] if tree["dirty"] else "clean")
            out.append("- %s: %s" % (cell(checkout["name"]), cell(state)))
    out += ["", "Changes since %s: %s." % (previous or "the start", "; ".join(changed) if changed else "none")]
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
        os.replace(name, str(path))
    except BaseException:
        os.unlink(name)
        raise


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
    return roster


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
                [snapshot.get("checkouts", {}).get(c["name"], absent) for c in checkouts])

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
    return found, [trees[c["name"]] for c in checkouts]


def command_check(args, path):
    roster = load(path)
    if not roster["sessions"]:
        raise Problem("the roster has no session yet; see: discover, add")
    saved = path.with_name(path.name + ".state.json")
    last = read_json(saved) if saved.exists() else {}
    before = last.get("rows")
    found, trees = observe(roster, read_json(Path(args.snapshot)) if args.snapshot else None)
    moment = parse_time(args.now) if args.now else now()
    rows = [judge(session, found[session["name"]], before, moment) for session in roster["sessions"]]
    changed = changes(rows, before)
    text, counts = headline(rows)
    if not args.no_save:
        write_private(saved, {"at": stamp(moment), "rows": {row["name"]: row for row in rows}})
    if args.json:
        print(json.dumps({"at": stamp(moment), "headline": text, "counts": counts, "rows": rows, "changes": changed, "checkouts": trees,
                          "waiting_on_owner": roster.get("waiting_on_owner", [])}, indent=2, ensure_ascii=False))
    elif args.brief and before and not changed and [row["notices"] for row in rows] == [before[row["name"]]["notices"] for row in rows]:
        print("%s No change since %s." % (text, last["at"]))
    else:
        print(markdown(roster, rows, trees, changed, moment, last.get("at", "")))


def command_discover(args, path):
    host = {"ssh": args.ssh, "ssh_options": args.ssh_option} if args.ssh else {} if args.host == "local" else host_of(load(path), args.host)
    parts = run_on(host, lambda nonce: PREPARE + "echo %s ps; ps -axo pid=,ppid=,tty=,comm=; echo %s panes; %s list-panes -a -F '%s' 2>&1; "
                   "echo %s end\n" % (nonce, nonce, tmux_command(args.socket), TMUX_LINE, nonce))
    table, panes, held = parse_ps(parts["ps"]), {}, set()
    for line in parts["panes"].splitlines():
        fields = line.split("|", 4)
        if len(fields) == 5 and fields[0].isdigit():
            panes.setdefault(fields[2], fields)  # a window linked into a viewer session is listed twice
    print("| Pane | Window | Agent | PID | Folder |\n|---|---|---|---|---|")
    for pane, fields in sorted(panes.items(), key=lambda item: int(item[0][1:])):
        pid, agent = agent_below(int(fields[0]), table)
        held.add(pid)
        print("| %s | %s | %s | %s | %s |" % (pane, cell(fields[3]), agent or "none", pid or "", cell(fields[4])))
    outside = [(pid, tty, name) for pid, (_, tty, name) in sorted(table.items())
               if name in AGENTS and tty.startswith("ttys") and not held.intersection(ancestry(pid, table))]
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
    session.update(agent=seen["agent"], pid=seen["pid"], agent_pid=seen["agent_pid"], added=stamp(now()))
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
            if not seen.get("error") and marker_shown(seen["screen"], args.done_marker):
                print("WARNING: this end marker is on the screen already, perhaps in the message you sent. Use a pattern that the "
                      "message does not match, such as READY [0-9a-f]{40} for 'READY <full commit>'.", file=sys.stderr)
    session["task"] = {key: value for key, value in (("what", args.what), ("ref", args.ref), ("done_marker", args.done_marker),
                                                     ("next", args.next), ("since", stamp(now()))) if value}


def command_edit(args, path):
    if args.command == "init":
        if path.exists():
            raise Problem("%s exists already" % path)
        write_private(path, {"name": args.name, "hosts": {"local": {}}, "sessions": [], "checkouts": [], "waiting_on_owner": [], "history": []})
        print("started %s" % path)
        return
    roster = load(path)
    if args.command == "host":  # a host that cannot be read is not worth a place on the roster
        run_on({"ssh": args.ssh, "ssh_options": args.ssh_option}, lambda nonce: "echo %s end\n" % nonce)
        roster.setdefault("hosts", {})[args.host] = {"ssh": args.ssh, "ssh_options": args.ssh_option}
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
        items = roster.setdefault("waiting_on_owner", [])
        if args.clear:
            left = [item for item in items if args.clear.lower() not in item.lower()]
            if len(left) == len(items):
                raise Problem("nothing on the list holds: %s" % args.clear)
            items[:] = left
        if args.add:
            items.append(args.add)
        print("\n".join("%d. %s" % pair for pair in enumerate(items, 1)) or "nothing waits on the owner")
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
    p.add_argument("--ssh-option", action="append", default=[], help="such as HostKeyAlias=NAME; may be repeated")
    p = command("discover", "list the tmux panes of a Mac and the agents in them")
    p.add_argument("host", nargs="?", default="local")
    p.add_argument("--ssh", help="read this host without a roster")
    p.add_argument("--ssh-option", action="append", default=[], help="with --ssh, such as HostKeyAlias=NAME")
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
    p.add_argument("--done-marker", help="pattern of the line that ends the hand-back; must not match the message you sent")
    p.add_argument("--next", help="what follows when it is done")
    p.add_argument("--offline", action="store_true", help="do not look at the screen for the marker")
    p = command("close", "close a task after you checked its result")
    p.add_argument("session")
    p.add_argument("--result", required=True)
    p = command("waiting", "show, add or clear what waits on the owner")
    p.add_argument("--add")
    p.add_argument("--clear", help="remove the items that hold this text")
    p = command("checkout", "also report branch and state of a checkout")
    p.add_argument("label")
    p.add_argument("path", help="full path on its host")
    p.add_argument("--host", default="local")
    p = command("check", "read every session and report")
    p.add_argument("--json", action="store_true")
    p.add_argument("--brief", action="store_true", help="one line when nothing changed")
    p.add_argument("--no-save", action="store_true", help="do not keep this observation as the last one")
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
    except Problem as error:
        print("roster: %s" % error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
