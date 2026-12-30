#!/usr/bin/env python3
"""Check whether every open agent session's folder has GitHub's current main. Read-only.

Purpose: session-freshness skill; 2026-12-29.
Inputs: the private fleet-status host configuration (local or SSH hosts) or a
saved collection, and GitHub through the `gh` command or canned answers.
Outputs: Markdown or JSON on standard output. Nothing is written anywhere.
In a session's folder it runs only reading Git subcommands, with every Git
transport disabled, so it cannot fetch, pull, switch branches or rewrite the index.
Python 3.9+, standard library only. This file is also the per-host collector
(`--collect`); other hosts receive it on standard input.
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
import glob
import html
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import threading
import time
import unicodedata

sys.dont_write_bytecode = True

SCHEMA_VERSION = 1
MAX_BYTES = 8 * 1024 * 1024
PER_PAGE = 100
FILES_PER_COMPARISON = 300
TAIL_BYTES = 4_000_000
FOLDERS_PER_SESSION = 12

# The only Git subcommands this file may run in a folder. Every one reads.
GIT_READ_ONLY = ("rev-parse", "symbolic-ref", "config", "rev-list", "merge-base", "status", "ls-files")
# No index rewrite, no transport of any kind (so no fetch, not even a lazy one), no file-monitor daemon or hook.
GIT_GUARDS = ("--no-optional-locks", "-c", "protocol.allow=never", "-c", "core.fsmonitor=false")

SHA = re.compile(r"[0-9a-f]{40}")
SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
ORIGIN = re.compile(r"(?:https?://|ssh://|git://)?(?:[^@/\s]+@)?github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?")
TIMESTAMP = re.compile(r'"timestamp"\s*:\s*"([0-9T:.\-]+)')
CHANGE_DIRECTORY = re.compile(r"\bcd\s+[\"']?((?:~|/)[A-Za-z0-9_./+-]*[A-Za-z0-9_+-])")
WORKING_DIRECTORY = re.compile(r"\b(?:workdir|cwd)\\*[\"']?\s*:\s*\\*[\"']((?:~|/)[^\"'\\\s]*)")
AGENTS = ("codex", "claude", "agy")
# How fleet-session-status recognizes an agent started through a launcher, and what is not a session.
RUNTIMES = ("node", "nodejs", "bash", "zsh", "sh")
LAUNCHERS = {"codex-work": "codex", "codex-personal": "codex", "claude-work": "claude", "claude-personal": "claude"}
SERVICES = ("app-server", "app-server-daemon", "remote-control", "mic-serve", "mcp")
SERVICE_ACTIONS = ("serve", "start", "run", "proxy", "daemon")
DAEMON_ACTIONS = ("bootstrap", "start", "restart", "stop", "update", "pid-update-loop", "version", "help",
                  "enable-remote-control", "disable-remote-control")
SOURCES = ("cwd", "log", "named")
SESSION_STATES = ("read", "partial", "failed", "not_requested")
COUNTS = ("behind_cached", "ahead_cached", "unpushed", "uncommitted_tracked", "untracked")
MAX_COUNT = 10 ** 9
MAX_AGE_SECONDS = 10 ** 10
# What Git says of a folder that no repository holds. With a path after it, "not a git repository" means the opposite:
# a linked worktree whose repository was moved or deleted.
NO_REPOSITORY = re.compile(r"not a git repository \(or any (?:of the parent directories|parent up to mount point)")
NO_WORK_TREE = "this operation must be run in a work tree"  # a bare repository, or a path inside a .git directory
FILTER_KEYS = r"^filter\..*\.(clean|process)$"
FILTER_NAME = re.compile(r"[A-Za-z0-9_-]+")


# ------------------------------------------------------------ collector: Git


def git_argv(folder, *args):
    """Build a Git command line, refusing anything that is not a reading subcommand."""
    if not args or args[0] not in GIT_READ_ONLY:
        raise ValueError("git_subcommand_not_read_only")
    name, rest = args[0], args[1:]
    if not rest:
        raise ValueError("git_arguments_missing")
    if name == "config" and not (rest[0] == "--get" and len(rest) == 2
                                 or rest[:2] == ("--name-only", "--get-regexp") and len(rest) == 3):
        raise ValueError("git_config_is_read_only")
    if name == "symbolic-ref":
        names = [item for item in rest if not item.startswith("-")]
        if len(names) != 1 or any(item in ("-d", "--delete", "-m") for item in rest):
            raise ValueError("git_symbolic_ref_is_read_only")
    return ["git", *GIT_GUARDS, "-C", str(folder), *args]


def git_env():
    """The environment without any inherited GIT_ variable: one of them could redirect Git or lift a guard."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1", "LC_ALL": "C"})
    return env


class Deadline:
    """When this process must stop starting programs (monotonic seconds), or None for no limit."""

    at = None

    @classmethod
    def limit(cls, timeout):
        return timeout if cls.at is None else min(timeout, cls.at - time.monotonic())


def run_full(argv, timeout=25, env=None):
    """(exit status, output, error text); the status is None if the command timed out or could not start."""
    timeout = Deadline.limit(timeout)
    if timeout <= 0:
        return None, "", ""
    try:
        result = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError):
        return None, "", ""
    return result.returncode, result.stdout, result.stderr


def run(argv, timeout=25, env=None):
    """Standard output of a finished command, or None if it failed, timed out or could not start."""
    status, output, _ = run_full(argv, timeout=timeout, env=env)
    return output if status == 0 else None


def run_git(folder, *args, timeout=25):
    return run(git_argv(folder, *args), timeout=timeout, env=git_env())


def ask_git(folder, *args, timeout=25):
    """(answered, first line). Git exits 1 to answer "there is none"; any other failure is no answer at all."""
    status, output, _ = run_full(git_argv(folder, *args), timeout=timeout, env=git_env())
    return status in (0, 1), first_line(output) if status == 0 else None


def first_line(text):
    lines = (text or "").strip().splitlines()
    return lines[0].strip() if lines else None


def count(text):
    value = first_line(text)
    return int(value) if value is not None and value.isdigit() else None


def repo_slug(url):
    """owner/name of a GitHub address. The address itself, which can hold a credential, is never kept."""
    match = ORIGIN.fullmatch(url.strip()) if isinstance(url, str) else None
    if not match:
        return None
    slug = "%s/%s" % (match.group(1), match.group(2))
    return slug if valid_slug(slug) else None


def valid_slug(value):
    return isinstance(value, str) and bool(SLUG.fullmatch(value)) and value.split("/")[1] not in (".", "..")


def tilde(path, home=None):
    """Write a path relative to the home folder, so reports carry no personal home path."""
    if path is None:
        return None
    home = (home or os.path.expanduser("~")).rstrip("/")
    if home and path == home:
        return "~"
    if home and path.startswith(home + "/"):
        return "~" + path[len(home):]
    return path


def empty_facts(path, problem=None):
    return {
        "path": tilde(path), "problem": problem, "repo": None, "branch": None, "head": None,
        "main_ref": None, "cached_main": None, "merge_base": None, "behind_cached": None, "ahead_cached": None,
        "unpushed": None, "pushed_ancestors": [], "pushed_ancestors_truncated": False,
        "unpushed_roots": None, "unpushed_roots_truncated": False,
        "uncommitted_tracked": None, "untracked": None, "last_fetch_age_seconds": None, "errors": [],
    }


def filtered_files(top):
    """Whether `git status` could start a content filter here: True, False, or None if that could not be found out.

    A clean or process filter is a program the repository's owner chose (Git LFS, for
    example). It can write into the folder, so it must not run. Many machines configure
    one for every repository; it matters only where a tracked file uses it.
    """
    status, output, _ = run_full(git_argv(top, "config", "--name-only", "--get-regexp", FILTER_KEYS), env=git_env())
    if status == 1:
        return False
    if status != 0:
        return None
    names = {line.split(".", 1)[1].rsplit(".", 1)[0] for line in output.splitlines() if line.count(".") >= 2}
    if all(FILTER_NAME.fullmatch(name) for name in names):
        using = [":(attr:filter=%s)" % name for name in sorted(names)]
    else:
        using = [":(exclude,attr:!filter)"]  # a name a pathspec cannot hold: ask for any file with a filter
    files = run_git(top, "ls-files", "-z", "--", *using, timeout=40)
    return None if files is None else bool(files)


def folder_facts(path, untracked_timeout=20):
    """Read-only facts about the work tree holding path, or None if there is none.

    A folder that could not be read is not a folder without a repository: it comes back
    with `problem` set and everything else unknown.
    """
    path = os.path.expanduser(path)
    try:
        if not stat.S_ISDIR(os.stat(path).st_mode):
            return empty_facts(path, "folder_missing")
    except (FileNotFoundError, NotADirectoryError):
        return empty_facts(path, "folder_missing")
    except OSError:
        return empty_facts(path, "folder_unreadable")
    status, output, trouble = run_full(git_argv(path, "rev-parse", "--show-toplevel"), timeout=10, env=git_env())
    top = first_line(output) if status == 0 else None
    if not top:
        nothing_here = status == 128 and (NO_REPOSITORY.search(trouble) or NO_WORK_TREE in trouble)
        return None if nothing_here else empty_facts(path, "folder_unreadable")
    if top.rstrip("/") == os.path.expanduser("~").rstrip("/"):
        return None
    facts = empty_facts(top)
    errors = facts["errors"]
    branch_read, facts["branch"] = ask_git(top, "symbolic-ref", "-q", "--short", "HEAD")
    if not branch_read:
        errors.append("branch_unreadable")
    origin_read, origin = ask_git(top, "config", "--get", "remote.origin.url")
    head_read, head = ask_git(top, "rev-parse", "-q", "--verify", "HEAD^{commit}")
    facts["repo"], facts["head"] = repo_slug(origin), head if head and SHA.fullmatch(head) else None
    facts["problem"] = "head_unreadable" if not head_read else "origin_unreadable" if not origin_read else None
    named_read, named = ask_git(top, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
    for ref in ([named] if named else []) + ["origin/main", "origin/master"]:
        cached_read, cached = ask_git(top, "rev-parse", "-q", "--verify", "refs/remotes/%s^{commit}" % ref)
        named_read = named_read and cached_read
        if cached and SHA.fullmatch(cached):
            facts["main_ref"], facts["cached_main"] = ref, cached
            break
    if not facts["cached_main"] and not named_read:
        errors.append("main_ref_unreadable")
    if facts["head"]:
        if facts["cached_main"]:
            _, base = ask_git(top, "merge-base", "HEAD", facts["cached_main"])
            facts["merge_base"] = base if base and SHA.fullmatch(base) else None
            facts["behind_cached"] = count(run_git(top, "rev-list", "--count", "HEAD..%s" % facts["cached_main"]))
            facts["ahead_cached"] = count(run_git(top, "rev-list", "--count", "%s..HEAD" % facts["cached_main"]))
        facts["unpushed"] = count(run_git(top, "rev-list", "--count", "HEAD", "--not", "--remotes", timeout=40))
        if facts["unpushed"] is None:
            errors.append("unpushed_count_failed")
        elif not facts["unpushed"]:
            facts["unpushed_roots"] = []
        else:
            listing = run_git(top, "rev-list", "--boundary", "HEAD", "--not", "--remotes", timeout=40)
            ancestors = [line[1:] for line in (listing or "").splitlines() if line.startswith("-") and SHA.fullmatch(line[1:])]
            facts["pushed_ancestors"], facts["pushed_ancestors_truncated"] = ancestors[:3], len(ancestors) > 3
            # "Unpushed" is this folder's own view: a push to an address, or from a single-branch clone, leaves no
            # remote-tracking branch. GitHub can be asked about the oldest of these commits: without them it has none.
            listing = run_git(top, "rev-list", "--topo-order", "--parents", "HEAD", "--not", "--remotes", timeout=40)
            family = {line.split()[0]: line.split()[1:] for line in (listing or "").splitlines() if line.strip()}
            roots = [item for item, parents in family.items() if not any(parent in family for parent in parents)]
            if roots and all(SHA.fullmatch(item) for item in roots):
                facts["unpushed_roots"], facts["unpushed_roots_truncated"] = roots[:3], len(roots) > 3
    filtered = filtered_files(top)
    # Submodules are not entered: each is a repository of its own, with filters of its own.
    status = None if filtered is not False else run_git(
        top, "status", "--porcelain=v1", "-z", "--untracked-files=no", "--ignore-submodules=dirty", timeout=60)
    if filtered:
        errors.append("status_skipped_content_filter")
    elif status is None:
        errors.append("status_failed")
    else:
        entries, changed, index = status.split("\0"), 0, 0
        while index < len(entries):
            entry = entries[index]
            if entry:
                changed += 1
                if entry[0] in "RC":
                    index += 1  # a rename or copy carries its source path as one more field
            index += 1
        facts["uncommitted_tracked"] = changed
    others = run_git(top, "ls-files", "--others", "--exclude-standard", "-z", timeout=untracked_timeout)
    if others is None:
        errors.append("untracked_scan_failed")
    else:
        facts["untracked"] = sum(1 for entry in others.split("\0") if entry)
    # Worktrees of one repository share its remote-tracking refs, so the newest fetch made in any of them counts.
    common = first_line(run_git(top, "rev-parse", "--git-common-dir"))
    if common:
        common = common if os.path.isabs(common) else os.path.join(top, common)
        times = []
        for marker in [os.path.join(common, "FETCH_HEAD")] + glob.glob(os.path.join(glob.escape(common), "worktrees", "*", "FETCH_HEAD")):
            try:
                times.append(os.path.getmtime(marker))
            except OSError:
                pass
        if times:
            facts["last_fetch_age_seconds"] = max(0, int(time.time() - max(times)))
    return facts


# ------------------------------------------------------- collector: sessions


def agent_kind(command):
    base = os.path.basename((command or "").strip())
    if base == "codex" or base.startswith("codex-"):
        return "codex"
    if base == "claude" or "/claude/versions/" in (command or ""):
        return "claude"
    if base == "agy":
        return "agy"
    return None


def identify(command, arguments):
    """(agent, native, the words after the agent's own name) of one process, or None if it is no agent.

    The rules are those of fleet_collect.py in fleet-session-status. `native` is False for
    a launcher: Node or a shell running an agent's script. Arguments stay on the host.
    """
    agent = agent_kind(command)
    if agent:
        rest = arguments[len(command):] if arguments.startswith(command) else arguments.partition(" ")[2]
        return agent, True, rest.split()
    words = arguments.split()
    if os.path.basename(command.strip()).lstrip("-") not in RUNTIMES or len(words) < 2:
        return None
    name = os.path.basename(words[1])
    if name == "cli.js" and "/claude-code/" in words[1]:
        agent = "claude"
    elif name == "codex.js" and "/@openai/codex/" in words[1]:
        agent = "codex"
    else:
        agent = LAUNCHERS.get(name, name)
    return (agent, False, words[2:]) if agent in AGENTS else None


def is_service(words):
    """Whether an agent's arguments start a service instead of a session.

    A process listing does not show quotes, so an opening prompt such as "mcp server keeps
    failing" looks like a subcommand at first. Only options, each with at most one value,
    may follow a service's name. In doubt it is a session: a row too many can be seen.
    """
    if not words or words[0] not in SERVICES:
        return False
    rest = words[1:]
    if rest and rest[0] in SERVICE_ACTIONS:
        rest = rest[2:] if rest[0] == "daemon" and rest[1:2] and rest[1] in DAEMON_ACTIONS else rest[1:]
    option = [len(word) > 1 and word.startswith("-") for word in rest]
    return all(option[index] or index > 0 and option[index - 1] for index in range(len(rest)))


def parse_ps(listing, arguments):
    """Agent sessions: agent processes that own a terminal.

    listing is `ps -A -o pid=,ppid=,tty=,comm=` and arguments is `ps -A -o pid=,args=`.
    Left out: service processes, an agent's own child, a launcher whose agent runs as a
    process of its own, and the `codex sandbox` helper that runs one tool for a session.
    """
    said = {}
    for line in arguments.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            said[int(parts[0])] = parts[1]
    parents, rows = {}, {}
    for line in listing.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        pid = int(parts[0])
        parents[pid] = int(parts[1])
        known = identify(parts[3], said.get(pid, ""))
        if known is None or parts[2] in ("??", "?", "-") or is_service(known[2]):
            continue
        rows[pid] = {"pid": pid, "ppid": int(parts[1]), "tty": parts[2], "agent": known[0], "native": known[1],
                     "first": (known[2] or [""])[0], "args": said.get(pid, "")}

    def above(row):
        """Agent rows of the same kind on the same terminal among this process's ancestors, nearest first."""
        seen, pid = {row["pid"]}, row["ppid"]
        while pid in parents and pid not in seen:
            seen.add(pid)
            other = rows.get(pid)
            if other and other["agent"] == row["agent"] and other["tty"] == row["tty"]:
                yield other
            pid = parents[pid]

    dropped = set()
    for row in rows.values():
        ancestors = list(above(row))
        if row["agent"] == "codex" and row["first"] == "sandbox" and any(item["native"] for item in ancestors):
            dropped.add(row["pid"])
            continue
        for item in ancestors:
            if item["native"]:
                if item["pid"] == row["ppid"]:
                    dropped.add(row["pid"])
                break
            if row["native"]:
                dropped.add(item["pid"])
    return [row for pid, row in rows.items() if pid not in dropped]


def log_folders(log_path, hours, now=None, home=None):
    """Existing local folders named by `cd` or a working-directory field in the last hours of a session log.

    Only the end of the log is read and only folder paths are taken from it. A `cd`
    that follows `ssh` on the same line ran on another host and is left out.
    """
    if not log_path or hours <= 0:
        return {}
    try:
        size = os.path.getsize(log_path)
        with open(log_path, "rb") as handle:
            start = max(0, size - TAIL_BYTES)
            handle.seek(start)
            lines = handle.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return {}
    if start:
        lines = lines[1:]
    home = (home or os.path.expanduser("~")).rstrip("/")
    cut = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime((now or time.time()) - hours * 3600))
    found = {}
    for line in lines:
        stamp = TIMESTAMP.search(line)
        if not stamp or stamp.group(1) < cut:
            continue
        names = [match.group(1) for match in WORKING_DIRECTORY.finditer(line)]
        names += [match.group(1) for match in CHANGE_DIRECTORY.finditer(line)
                  if "ssh " not in line[max(0, match.start() - 1500):match.start()]]
        for name in names:
            path = os.path.normpath(home + name[1:] if name.startswith("~") else name)
            if os.path.isdir(path):
                found[path] = stamp.group(1)
    return found


def session_logs(pid, agent, arguments, home):
    """The session's identifier and its log files: the one named after it first, then any it holds open."""
    match = UUID.search(arguments or "")
    session, logs = (match.group(0) if match else None), []
    if agent == "codex":
        if session:
            logs += sorted(glob.glob(glob.escape(home) + "/.codex*/sessions/*/*/*/rollout-*" + session + ".jsonl"))
        opened = run(["lsof", "-p", str(pid), "-Fn"], timeout=20) or ""
        held = [line[1:] for line in opened.splitlines()
                if line.startswith("n") and "rollout-" in line and line.endswith(".jsonl")]
        if held and not session:
            newest = max(held, key=lambda name: os.path.getmtime(name) if os.path.exists(name) else 0)
            named = UUID.search(os.path.basename(newest))
            session = named.group(0) if named else None
        logs += held
    elif agent == "claude" and session:
        logs += sorted(glob.glob(glob.escape(home) + "/.claude*/projects/*/" + session + ".jsonl"))
    return session, list(dict.fromkeys(logs))[:4]


def describe_session(row, log_hours):
    home = os.path.expanduser("~").rstrip("/")
    pid, notes = row["pid"], []
    listing = run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], timeout=15) or ""
    cwd = next((line[1:] for line in listing.splitlines() if line.startswith("n")), None)
    if cwd is None:
        try:
            cwd = os.readlink("/proc/%d/cwd" % pid)
        except OSError:
            notes.append("working_folder_unreadable")
    session, logs = session_logs(pid, row["agent"], row["args"], home)
    used = {}
    for log in logs if log_hours > 0 else []:
        for path, stamp in log_folders(log, log_hours, home=home).items():
            used[path] = max(stamp, used.get(path, ""))
    recent = sorted(used, key=used.get, reverse=True)[:FOLDERS_PER_SESSION]
    return {"agent": row["agent"], "pid": pid, "tty": row["tty"], "session": (session or "")[:8], "cwd": cwd,
            "used": recent, "notes": notes}


def collect(folders=(), discover=True, log_hours=2.0, deadline=None):
    """One host's sessions and the repositories they use. Reads only.

    After `deadline` seconds no further program is started: what was read by then is
    reported and the rest is unknown.
    """
    ends = None if deadline is None else time.monotonic() + deadline
    Deadline.at = ends
    try:
        data = collect_now(folders, discover, log_hours)
        if ends is not None and time.monotonic() >= ends:
            data["errors"].append("deadline_reached")
        return data
    finally:
        Deadline.at = None


def collect_now(folders, discover, log_hours):
    errors, sessions, state = [], [], "not_requested"
    if discover:
        listing = run(["ps", "-A", "-o", "pid=,ppid=,tty=,comm="], timeout=20)
        arguments = run(["ps", "-A", "-o", "pid=,args="], timeout=20)
        if not (listing or "").strip():
            errors.append("process_list_failed")
            state = "failed"
        else:
            state = "read"
            if arguments is None:
                errors.append("process_arguments_failed")
                state = "partial"
            rows = parse_ps(listing, arguments or "")
            with ThreadPoolExecutor(max_workers=6) as pool:
                sessions = list(pool.map(lambda row: describe_session(row, log_hours), rows))
    named = [os.path.expanduser(folder) for folder in folders]
    wanted = list(dict.fromkeys(
        [path for session in sessions for path in [session["cwd"], *session["used"]] if path] + named))
    with ThreadPoolExecutor(max_workers=4) as pool:
        facts = dict(zip(wanted, pool.map(folder_facts, wanted)))
    unique = {}
    for path in wanted:
        if facts[path]:
            unique.setdefault(facts[path]["path"], facts[path])
    for path in named:
        if not facts[path]:
            errors.append("not_a_git_folder: " + tilde(path))
    rows = []
    for session in sessions:
        seen, used = [], []
        for path, source in [(session["cwd"], "cwd")] + [(path, "log") for path in session["used"]]:
            top = facts[path]["path"] if path and facts.get(path) else None
            if top and top not in seen:
                seen.append(top)
                used.append({"path": top, "source": source})
        rows.append({"agent": session["agent"], "pid": session["pid"], "tty": session["tty"],
                     "session": session["session"], "cwd": tilde(session["cwd"]), "folders": used,
                     "notes": session["notes"]})
    return {"schema_version": SCHEMA_VERSION, "observed_at": utc_now(), "sessions_state": state, "sessions": rows,
            "folders": sorted(unique.values(), key=lambda item: item["path"]), "errors": errors}


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------ validation


def plain(value, limit=4096):
    return isinstance(value, str) and len(value) <= limit and not any(ord(char) < 32 for char in value)


def validate_collection(data):
    """Check a collector's answer before any value from it is shown or sent to GitHub."""
    def fail():
        raise ValueError("collection_invalid")

    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        fail()
    sessions, folders, errors = data.get("sessions"), data.get("folders"), data.get("errors", [])
    if (not isinstance(sessions, list) or not isinstance(folders, list) or not isinstance(errors, list)
            or len(sessions) > 500 or len(folders) > 2000 or len(errors) > 200
            or data.get("sessions_state", "read") not in SESSION_STATES
            or not all(plain(item, 2048) for item in errors)):
        fail()
    for folder in folders:
        if not isinstance(folder, dict) or not plain(folder.get("path")) or not folder["path"]:
            fail()
        problem = folder.get("problem")
        if problem is not None and not (isinstance(problem, str) and CODE.fullmatch(problem)):
            fail()
        if folder.get("repo") is not None and not valid_slug(folder["repo"]):
            fail()
        if folder.get("branch") is not None and not plain(folder["branch"], 255):
            fail()
        if folder.get("main_ref") is not None and not plain(folder["main_ref"], 255):
            fail()
        for name in ("head", "cached_main", "merge_base"):
            if folder.get(name) is not None and not (isinstance(folder[name], str) and SHA.fullmatch(folder[name])):
                fail()
        for name in ("pushed_ancestors", "unpushed_roots"):
            commits = folder.get(name)
            if commits is not None and (not isinstance(commits, list) or len(commits) > 8
                                        or not all(isinstance(item, str) and SHA.fullmatch(item) for item in commits)):
                fail()
        for name in COUNTS:
            if folder.get(name) is not None and (type(folder[name]) is not int or not 0 <= folder[name] <= MAX_COUNT):
                fail()
        age = folder.get("last_fetch_age_seconds")
        if age is not None and (type(age) not in (int, float) or not 0 <= age <= MAX_AGE_SECONDS):  # also NaN and infinity
            fail()
        notes = folder.get("errors", [])
        if not isinstance(notes, list) or len(notes) > 20 or not all(plain(item, 200) for item in notes):
            fail()
    for session in sessions:
        if (not isinstance(session, dict) or session.get("agent") not in AGENTS or type(session.get("pid")) is not int
                or not plain(session.get("tty"), 64) or not plain(session.get("session", ""), 64)
                or (session.get("cwd") is not None and not plain(session["cwd"]))):
            fail()
        used = session.get("folders", [])
        if not isinstance(used, list) or len(used) > 64:
            fail()
        for item in used:
            if not isinstance(item, dict) or not plain(item.get("path")) or item.get("source") not in SOURCES:
                fail()
    return data


# ------------------------------------------------------------ GitHub


class NotFound(Exception):
    """GitHub does not know the repository, branch or commit."""


class ApiError(Exception):
    """GitHub could not be asked; the message is a short code."""


JQ_REPOSITORY = "{default_branch: .default_branch, full_name: .full_name}"
JQ_TIP = "{sha: .sha, date: .commit.committer.date}"
JQ_COMMIT = "{sha: .sha}"
JQ_COMPARE = ("{ahead_by: .ahead_by, behind_by: .behind_by, total_commits: .total_commits, "
              "merge_base: .merge_base_commit.sha, "
              "commits: [.commits[] | {sha: .sha, date: .commit.committer.date, "
              "subject: (.commit.message | split(\"\\n\") | .[0])}], "
              "files: [(.files // [])[] | .filename]}")


def gh_call(path, jq):
    """Ask GitHub through the `gh` command, which holds the sign-in; this file never sees a token."""
    try:
        result = subprocess.run(["gh", "api", "--hostname", "github.com", path, "--jq", jq],
                                capture_output=True, text=True, errors="replace", timeout=60)
    except FileNotFoundError:
        raise ApiError("gh_not_installed")
    except (OSError, subprocess.SubprocessError):
        raise ApiError("github_request_timed_out")
    if result.returncode:
        problem = result.stderr or ""
        if "HTTP 404" in problem or "HTTP 422" in problem:
            raise NotFound()
        if "HTTP 401" in problem or "gh auth login" in problem:
            raise ApiError("github_not_signed_in")
        if "HTTP 403" in problem or "HTTP 429" in problem:
            raise ApiError("github_refused_or_rate_limited")
        raise ApiError("github_request_failed")
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise ApiError("github_answer_unreadable")


def fixture_call(answers):
    def call(path, jq):
        answer = answers.get(path)
        if answer is None or answer == {"error": "not_found"}:
            raise NotFound()
        if isinstance(answer, dict) and set(answer) == {"error"}:
            raise ApiError(str(answer["error"]))
        return answer
    return call


class GitHub:
    """Asks each question once, however many folders or threads need the answer."""

    def __init__(self, call=None):
        self.call, self.memo, self.lock = call or gh_call, {}, threading.Lock()

    def get(self, path, jq):
        with self.lock:
            future = self.memo.get(path)
            mine = future is None
            if mine:
                future = self.memo[path] = Future()
        if mine:
            try:
                future.set_result(("ok", self.call(path, jq)))
            except NotFound:
                future.set_result(("not_found", None))
            except ApiError as error:
                code = str(error)
                future.set_result(("error", code if CODE.fullmatch(code) else "github_request_failed"))
            except Exception:
                future.set_result(("error", "github_request_failed"))
        state, value = future.result()
        if state == "error":
            raise ApiError(value)
        return value

    def main(self, repo):
        """The default branch of a repository on GitHub and the commit it points to now."""
        info = self.get("repos/%s" % repo, JQ_REPOSITORY)
        branch = info.get("default_branch") if isinstance(info, dict) else None
        if not plain(branch, 255) or not branch or not re.fullmatch(r"[A-Za-z0-9_./-]+", branch):
            raise ApiError("repository_not_found" if info is None else "github_answer_unreadable")
        tip = self.get("repos/%s/commits/%s" % (repo, branch), JQ_TIP)
        if not isinstance(tip, dict) or not isinstance(tip.get("sha"), str) or not SHA.fullmatch(tip["sha"]):
            raise ApiError("github_answer_unreadable")
        name = info.get("full_name")  # GitHub's own spelling; hosts may differ in letter case
        return {"repo": name if valid_slug(name) and name.lower() == repo.lower() else repo, "branch": branch,
                "sha": tip["sha"], "date": tip.get("date") if plain(tip.get("date"), 40) else None}

    def has_commit(self, repo, sha):
        """Whether GitHub holds this commit at all, on any branch or pull request."""
        answer = self.get("repos/%s/commits/%s" % (repo, sha), JQ_COMMIT)
        return isinstance(answer, dict) and answer.get("sha") == sha

    def has_none(self, repo, commits):
        """Whether GitHub is known to hold none of these commits; False if it has one or did not answer."""
        try:
            return not any(self.has_commit(repo, item) for item in commits)
        except ApiError:
            return False

    def compare(self, repo, base, tip, page=None):
        """What tip has beyond base, or None if GitHub does not have base."""
        if base == tip:
            return {"ahead_by": 0, "behind_by": 0, "total_commits": 0, "merge_base": tip, "commits": [], "files": []}
        path = "repos/%s/compare/%s...%s?per_page=%d" % (repo, base, tip, PER_PAGE)
        answer = self.get(path + ("&page=%d" % page if page else ""), JQ_COMPARE)
        if answer is None:
            return None
        if (not isinstance(answer, dict) or type(answer.get("ahead_by")) is not int or type(answer.get("behind_by")) is not int
                or not isinstance(answer.get("commits"), list) or not isinstance(answer.get("files", []), list)):
            raise ApiError("github_answer_unreadable")
        return answer


def summarize_files(names):
    names = [name for name in names if isinstance(name, str)]
    tops = Counter(name.split("/")[0] + "/" if "/" in name else "(top level)" for name in names)
    return {"count": len(names), "truncated": len(names) >= FILES_PER_COMPARISON,
            "directories": [[name, tops[name]] for name in sorted(tops, key=lambda name: (-tops[name], name))]}


def assess(folder, github, max_commits=8):
    """Compare one folder's commit with GitHub's main. Whatever cannot be found out stays None."""
    result = {"state": "unknown", "reason": None, "behind": None, "behind_is_upper_bound": False, "ahead": None,
              "head_on_github": None, "basis": None, "basis_sha": None, "main": None,
              "missing": [], "missing_total": None, "files": None}
    repo, head = folder.get("repo"), folder.get("head")
    if folder.get("problem"):
        result["reason"] = folder["problem"]
        return result
    if not repo:
        result["reason"] = "no_github_origin"
        return result
    if not head:
        result["reason"] = "no_commit"
        return result
    try:
        main = result["main"] = github.main(repo)
        tip = main["sha"]
        answer, basis, basis_sha = github.compare(repo, head, tip), "head", head
        result["head_on_github"] = answer is not None or github.has_commit(repo, head)
        if answer is None and result["head_on_github"]:
            result["reason"] = "no_common_history_with_main"
            return result
        if answer is None:
            # HEAD's history is its unpushed commits plus the history of the pushed commits they start from. With one
            # such commit, what main has beyond it is exactly what the folder lacks, provided GitHub has none of the
            # commits the folder calls unpushed (main could hold them). With several, the smallest count is still too
            # high by whatever only the others hold. The merge base with the folder's old copy of main misses pushed
            # work that main has taken in since, so it is the last resort and never exact.
            ancestors = folder.get("pushed_ancestors") or []
            tried = [("pushed-ancestor", item, github.compare(repo, item, tip)) for item in ancestors]
            roots = folder.get("unpushed_roots")
            exact = (len(ancestors) == 1 and not folder.get("pushed_ancestors_truncated")
                     and bool(roots) and not folder.get("unpushed_roots_truncated") and github.has_none(repo, roots))
            if not any(item[2] for item in tried) and folder.get("merge_base"):
                tried.append(("merge-base", folder["merge_base"], github.compare(repo, folder["merge_base"], tip)))
                exact = False
            answers = [item for item in tried if item[2] is not None]
            if not answers:
                unrelated = any(github.has_commit(repo, item) for _, item, _ in tried)
                result["reason"] = "no_common_history_with_main" if unrelated else "head_not_on_github"
                return result
            basis, basis_sha, answer = min(answers, key=lambda item: item[2]["ahead_by"])
            result["behind_is_upper_bound"] = answer["ahead_by"] > 0 and not exact
        behind, commits = answer["ahead_by"], answer["commits"]
        if behind > len(commits):
            last = github.compare(repo, basis_sha, tip, page=(behind + PER_PAGE - 1) // PER_PAGE)
            commits = last["commits"] if last else commits
    except ApiError as error:
        result["reason"] = str(error)
        return result
    newest = [item for item in reversed(commits) if isinstance(item, dict)][:max(0, max_commits)]
    result.update({
        "state": "behind" if behind else "current", "behind": behind, "basis": basis, "basis_sha": basis_sha,
        "ahead": answer["behind_by"] if basis == "head" else None, "missing_total": behind,
        "missing": [{"sha": str(item.get("sha", ""))[:40], "date": str(item.get("date") or "")[:40],
                     "subject": str(item.get("subject") or "")[:300]} for item in newest],
        "files": summarize_files(answer.get("files", [])),
    })
    return result


def build_report(hosts, github, repo_pattern=None, max_commits=8):
    """Join each host's collection with GitHub's answers. hosts: [{key, label, collection | error}]."""
    pattern = re.compile(repo_pattern) if repo_pattern else None
    summary = {"sessions": 0, "folders": 0, "current": 0, "behind": 0, "unknown": 0, "hosts_not_reached": 0, "skipped": 0,
               "sessions_skipped": 0, "sessions_unread": 0, "hosts_sessions_unknown": 0, "hosts_cut_off": 0}
    report_hosts, pending = [], {}
    for host in hosts:
        entry = {"key": host["key"], "label": host.get("label", host["key"])}
        if "collection" not in host:
            entry.update({"reachable": False, "error": host.get("error", "host_observation_failed")})
            summary["hosts_not_reached"] += 1
            report_hosts.append(entry)
            continue
        collection = host["collection"]
        folders = []
        for folder in collection["folders"]:
            # A folder whose repository could not be read may be one the pattern asks for, so it stays.
            if pattern and not (folder.get("repo") and pattern.search(folder["repo"])) and (folder.get("repo") or not folder.get("problem")):
                summary["skipped"] += 1
                continue
            folders.append(dict(folder))
            key = (folder.get("repo"), folder.get("problem"), folder.get("head"), folder.get("merge_base"),
                   tuple(folder.get("pushed_ancestors") or ()), bool(folder.get("pushed_ancestors_truncated")),
                   tuple(folder.get("unpushed_roots") or ()), bool(folder.get("unpushed_roots_truncated")))
            pending.setdefault(key, []).append(folders[-1])
        kept = {folder["path"] for folder in folders}
        sessions, left_out = [], 0
        for session in collection["sessions"]:
            used = [item for item in session.get("folders", []) if item["path"] in kept]
            if session.get("folders") and not used and session.get("cwd") is not None:
                left_out += 1  # every folder of this session is outside the pattern, the one it works in included
                continue
            sessions.append(dict(session, folders=used))
        state = collection.get("sessions_state", "read")
        entry.update({"reachable": True, "observed_at": collection.get("observed_at"), "sessions_state": state,
                      "sessions": sessions, "sessions_skipped": left_out, "folders": folders,
                      "errors": list(collection.get("errors", []))})
        summary["sessions"] += len(sessions)
        summary["sessions_skipped"] += left_out
        summary["sessions_unread"] += sum(1 for session in sessions if session.get("cwd") is None)
        summary["hosts_sessions_unknown"] += state in ("failed", "partial")
        summary["hosts_cut_off"] += "deadline_reached" in entry["errors"]
        summary["folders"] += len(folders)
        report_hosts.append(entry)
    keys = list(pending)
    if keys:
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda key: assess(pending[key][0], github, max_commits), keys))
        for key, result in zip(keys, results):
            for folder in pending[key]:
                folder["assessment"] = result
                summary[result["state"]] += 1
    return {"schema_version": SCHEMA_VERSION, "generated_at": utc_now(), "hosts": report_hosts, "summary": summary}


def incomplete(report):
    """Whether something the report should cover could not be read."""
    return any(report["summary"][name] for name in (
        "hosts_not_reached", "unknown", "sessions_unread", "hosts_sessions_unknown", "hosts_cut_off"))


# ------------------------------------------------------------ report


REASONS = {
    "no_github_origin": "the folder has no GitHub origin",
    "no_commit": "the folder has no commit yet",
    "head_not_on_github": "its commit is not on GitHub and no pushed ancestor is known",
    "no_common_history_with_main": "its branch shares no history with main on GitHub",
    "folder_missing": "the folder does not exist any more",
    "folder_unreadable": "Git could not read the folder",
    "head_unreadable": "Git could not read the folder's commit",
    "origin_unreadable": "Git could not read the folder's origin address",
}
NOTES = {
    "status_skipped_content_filter": "changed files not counted: tracked files use a content filter (such as Git LFS), "
                                     "and `git status` would run it",
}


def clean(value):
    """One line of visible characters; a control, direction or other unprintable character becomes U+FFFD."""
    return "".join("\ufffd" if unicodedata.category(char).startswith("C") else char
                   for char in " ".join(str("" if value is None else value).split()))


def cell(value):
    """Text that cannot break a table, render as markup, or notify anyone if the report is pasted elsewhere."""
    text = html.escape(clean(value), quote=False).replace("@", "(at)")
    for character in ("\\", "|", "`", "[", "]", "*", "_"):
        text = text.replace(character, "\\" + character)
    return text


def code_text(value):
    """A short machine code as a code span; anything else as escaped text."""
    return "`%s`" % value if isinstance(value, str) and CODE.fullmatch(value) else cell(value)


def code(value, limit=None):
    """A path, branch or commit as written: a code span needs no escapes and cannot notify anyone."""
    text = clean(value)
    if limit and len(text) > limit:
        text = text[:limit] + "\u2026"
    return "`%s`" % text.replace("`", "'").replace("|", "\\|")


def age_text(seconds):
    if seconds is None:
        return "no fetch recorded"
    if seconds < 90 * 60:
        return "fetched %d min ago" % (seconds // 60)
    if seconds < 48 * 3600:
        return "fetched %d h ago" % (seconds // 3600)
    return "fetched %d d ago" % (seconds // 86400)


def shown(value):
    return "?" if value is None else str(value)


def uncommitted_text(folder):
    tracked, untracked = folder.get("uncommitted_tracked"), folder.get("untracked")
    if tracked is None and untracked is None:
        return "?"
    if tracked == 0 and untracked == 0:
        return "0"
    return "%s tracked, %s untracked" % (shown(tracked), shown(untracked))


def own_view_text(folder):
    if folder.get("problem") in ("folder_missing", "folder_unreadable"):
        return "?"
    if not folder.get("cached_main"):
        return ("? " if "main_ref_unreadable" in folder.get("errors", []) else "no main ref, ") + age_text(folder.get("last_fetch_age_seconds"))
    return "behind %s, %s" % (shown(folder.get("behind_cached")), age_text(folder.get("last_fetch_age_seconds")))


def folder_row(label, folder):
    assessment = folder.get("assessment") or {}
    behind = shown(assessment.get("behind"))
    if assessment.get("behind_is_upper_bound"):
        behind = "at most " + behind
    ahead = "not on GitHub" if assessment.get("head_on_github") is False else shown(assessment.get("ahead"))
    unread = folder.get("problem") in ("folder_missing", "folder_unreadable")
    no_origin = "?" if unread or folder.get("problem") == "origin_unreadable" else "no GitHub origin"
    no_branch = "?" if unread or "branch_unreadable" in folder.get("errors", []) else "(detached)"
    return [cell(label), code(folder["path"]), cell(folder.get("repo") or no_origin),
            code(folder["branch"]) if folder.get("branch") else no_branch,
            code(folder["head"][:9]) if folder.get("head") else "?", behind, ahead, shown(folder.get("unpushed")),
            uncommitted_text(folder), own_view_text(folder)]


def render(report):
    summary = report["summary"]
    lines = [
        "# Session freshness: do open sessions have GitHub's main?", "",
        "Each folder's commit is compared with the default branch on GitHub as it is now, not with the "
        "folder's last fetch. Nothing was fetched, pulled or switched; a `?` is a value that could not be read.", "",
        "**Summary:** %d sessions, %d folders: %d current, %d behind, %d not determined." % (
            summary["sessions"], summary["folders"], summary["current"], summary["behind"], summary["unknown"]),
    ]
    if summary["hosts_not_reached"]:
        lines.append("%d host(s) not reached; their sessions are unknown, not absent." % summary["hosts_not_reached"])
    if summary["hosts_sessions_unknown"]:
        lines.append("On %d host(s) the list of sessions could not be read completely." % summary["hosts_sessions_unknown"])
    if summary["hosts_cut_off"]:
        lines.append("%d host(s) ran out of time before everything was read." % summary["hosts_cut_off"])
    if summary["skipped"]:
        lines.append("%d folder(s) of repositories outside the chosen pattern were left out." % summary["skipped"])
    header = ["Session", "Folder", "Repository", "Branch", "HEAD", "Behind main", "Ahead of main", "Unpushed",
              "Uncommitted", "By its own last fetch"]
    behind, unknown, unpushed_heads = {}, [], False
    for host in report["hosts"]:
        lines += ["", "## %s" % cell(host["label"]), ""]
        if not host.get("reachable"):
            lines.append("Host not reached (%s). Its sessions are unknown, not absent." % code_text(host.get("error")))
            continue
        folders = {folder["path"]: folder for folder in host["folders"]}
        rows, used, outside = [], set(), []
        for session in sorted(host["sessions"], key=lambda item: (item.get("tty", ""), item.get("pid", 0))):
            label = " ".join(part for part in (session["agent"], session.get("tty", ""), session.get("session", "")) if part)
            if session.get("cwd") is None:
                unknown.append("%s %s: the folder it works in could not be read" % (cell(host["label"]), cell(label)))
            elif not session.get("folders"):
                outside.append("%s in %s" % (cell(label), code(session["cwd"])))
            for item in session.get("folders", []):
                used.add(item["path"])
                suffix = " (recent command)" if item.get("source") == "log" else ""
                rows.append(folder_row(label + suffix, folders[item["path"]]))
        rows += [folder_row("(named folder)", folder) for path, folder in folders.items() if path not in used]
        if rows:
            lines += ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
            lines += ["| " + " | ".join(row) + " |" for row in rows]
        state, left_out = host.get("sessions_state", "read"), host.get("sessions_skipped", 0)
        if state == "failed":
            lines += ["", "The process list could not be read, so this host's sessions are unknown, not absent."]
        elif state == "partial":
            lines += ["", "Process arguments could not be read, so sessions started through a launcher may be missing here."]
        elif state == "not_requested":
            lines += ["", "Sessions were not looked for; only named folders were checked."]
        elif not host["sessions"] and not left_out:
            lines += ["", "No open agent session was found."]
        if left_out:
            lines += ["", "%d open session(s) work only in repositories outside the chosen pattern and are not listed." % left_out]
        if outside:
            lines += ["", "Open sessions not in a Git folder, with no folder named in their recent commands (%d): %s." % (
                len(outside), "; ".join(outside))]
        for error in host.get("errors", []):
            lines.append("")
            lines.append("Collector note: %s" % code_text(error))
        for folder in host["folders"]:
            assessment = folder.get("assessment") or {}
            place = "%s %s" % (cell(host["label"]), code(folder["path"]))
            if folder.get("errors"):
                lines += ["", "Shown as `?` for %s: %s." % (code(folder["path"]), "; ".join(
                    NOTES.get(item) or code_text(item) for item in folder["errors"]))]
            unpushed_heads = unpushed_heads or assessment.get("head_on_github") is False
            if assessment.get("state") == "behind":
                name = (assessment.get("main") or {}).get("repo") or folder["repo"]
                group = behind.setdefault(name, {}).setdefault(assessment["basis_sha"], {"assessment": assessment, "places": []})
                group["places"].append(place)
            elif assessment.get("state") != "current":
                unknown.append("%s (%s): %s" % (place, cell(folder.get("repo") or ("repository unknown" if folder.get("problem") else "no repository")),
                                                REASONS.get(assessment.get("reason")) or code_text(assessment.get("reason") or "not_compared")))
    if unpushed_heads:
        lines += ["", "\"not on GitHub\": the folder's commit has not been pushed, so \"behind\" is counted from the pushed "
                  "commit its unpushed work starts from. \"at most\" marks a count that can be too high: there are several "
                  "such commits, or GitHub has none of them and the count starts at the merge base with the folder's old "
                  "copy of main, or GitHub has some of the work the folder calls unpushed (or could not say)."]
    lines += ["", "## What main has that these folders lack", ""]
    if not behind:
        lines.append("No compared folder is behind.")
    for repo in sorted(behind):
        groups = sorted(behind[repo].values(), key=lambda group: -group["assessment"]["behind"])
        main = groups[0]["assessment"].get("main") or {}
        lines += ["### %s" % cell(repo), "",
                  "%s is at `%s` (%s)." % (cell(main.get("branch") or "main"), (main.get("sha") or "?")[:9], cell(main.get("date") or "date unknown")), ""]
        for group in groups:
            assessment = group["assessment"]
            basis = {"head": "commit", "merge-base": "merge base", "pushed-ancestor": "pushed ancestor"}.get(assessment["basis"], "commit")
            lines.append("**Behind %s%d** from %s `%s`: %s" % (
                "at most " if assessment["behind_is_upper_bound"] else "", assessment["behind"], basis,
                (assessment["basis_sha"] or "?")[:9], "; ".join(group["places"])))
            lines.append("")
            for item in assessment["missing"]:
                lines.append("- `%s` %s %s" % (item["sha"][:9], cell(item["date"][:10]), cell(item["subject"])))
            older = assessment["missing_total"] - len(assessment["missing"])
            if older > 0:
                lines.append("- and %d older commit(s)" % older)
            files = assessment.get("files")
            if files and files["count"]:
                parts = ", ".join("%s %d" % (code(name, limit=80), number) for name, number in files["directories"][:8])
                more = len(files["directories"]) - 8
                lines.append("")
                lines.append("Files changed on main since then: %s%s (%s%d files%s)." % (
                    parts, ", and %d more folders" % more if more > 0 else "",
                    "at least " if files["truncated"] else "", files["count"],
                    "; GitHub lists no more than %d" % FILES_PER_COMPARISON if files["truncated"] else ""))
            lines.append("")
    if unknown:
        lines += ["## Not determined", ""] + ["- " + item for item in unknown]
    return "\n".join(lines).rstrip() + "\n"


# ------------------------------------------------------------ command line


def valid_folder(path):
    return plain(path, 1024) and (path.startswith("/") or path.startswith("~/"))


def parse_folder_arguments(values, keys):
    """--folder HOST=PATH, repeated: extra folders to check on a configured host."""
    result = {}
    for value in values:
        key, separator, path = value.partition("=")
        if not separator or key not in keys or not valid_folder(path):
            raise ValueError("folder_argument_invalid")
        result.setdefault(key, []).append(path)
    return result


def collect_host(key, host, fleet_status, folders=(), log_hours=2.0, only_folders=False, timeout=240):
    """One host's collection: in this process for a local host, over SSH with this file on standard input otherwise."""
    label = host.get("label", key)
    # The collector stops before the wait for it does, so a slow host still answers with what it has read.
    deadline = max(timeout * 3 // 4, timeout - 30)
    try:
        if host.get("transport", "ssh") == "local":
            data = collect(folders=folders, discover=not only_folders, log_hours=log_hours, deadline=deadline)
        else:
            command = [host.get("python", "/usr/bin/python3"), "-B", "-", "--collect", "--log-hours", "%g" % log_hours,
                       "--deadline", "%d" % deadline]
            if only_folders:
                command.append("--only-folders")
            for folder in folders:
                command += ["--folder", folder]
            raw = fleet_status.run_ssh_command(host, shlex.join(command), input_bytes=Path(__file__).resolve().read_bytes(),
                                               timeout=timeout, retry_after_timeout=False)[0]
            if len(raw) > MAX_BYTES:
                raise RuntimeError("collection_size_limit")
            data = json.loads(raw)
        validate_collection(data)
    except RuntimeError as error:
        code = str(error)
        return {"key": key, "label": label, "error": code if CODE.fullmatch(code) else "host_observation_failed"}
    except (ValueError, OSError, TypeError, KeyError, AttributeError):
        return {"key": key, "label": label, "error": "collection_invalid"}
    return {"key": key, "label": label, "collection": data}


def read_json(path):
    with open(path, "rb") as handle:
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("file_size_limit")
    return json.loads(data)


def hosts_from_snapshot(path, requested):
    envelope = read_json(path)
    if not isinstance(envelope, dict) or envelope.get("schema_version") != SCHEMA_VERSION or not isinstance(envelope.get("hosts"), dict):
        raise ValueError("snapshot_invalid")
    hosts = []
    for key, item in envelope["hosts"].items():
        if requested and key not in requested:
            continue
        if not isinstance(item, dict) or not plain(item.get("label", key), 80):
            raise ValueError("snapshot_invalid")
        entry = {"key": key, "label": item.get("label", key)}
        if "collection" in item:
            entry["collection"] = validate_collection(item["collection"])
        else:
            code = item.get("error")
            entry["error"] = code if isinstance(code, str) and CODE.fullmatch(code) else "host_observation_failed"
        hosts.append(entry)
    if not hosts:
        raise ValueError("host_not_configured")
    return hosts


def hosts_from_config(args):
    scripts = Path(__file__).resolve().parents[2] / "fleet-session-status" / "scripts"
    sys.path.insert(0, str(scripts))
    import fleet_status  # noqa: E402  the host configuration and SSH route are shared with fleet-session-status

    default = Path(__file__).resolve().parents[4] / ".local" / "fleet-status.json"
    config = fleet_status.load_config(args.config or Path(os.environ.get("XMECHBAY_FLEET_CONFIG", str(default))))
    aliases = config.get("aliases") or {}
    named = {}
    for key, values in parse_folder_arguments(args.folder, set(config["hosts"]) | set(aliases)).items():
        named.setdefault(aliases.get(key, key), []).extend(values)
    # With --only-folders the named folders say which hosts are meant.
    requested = list(named) if args.only_folders and named and not args.hosts and not args.all else args.hosts
    keys = fleet_status.selected_keys(requested, config["hosts"], aliases, args.all)
    if any(key not in keys for key in named):
        raise ValueError("folder_host_not_selected")
    own = config.get("session_freshness") or {}
    if not isinstance(own, dict):
        raise ValueError("configuration_session_freshness_invalid")
    folders = {}
    for key, values in (own.get("folders") or {}).items():
        if aliases.get(key, key) not in config["hosts"] or not isinstance(values, list) or not all(valid_folder(item) for item in values):
            raise ValueError("configuration_session_freshness_invalid")
        folders.setdefault(aliases.get(key, key), []).extend(values)
    for key, values in named.items():
        folders.setdefault(key, []).extend(values)
    if args.repo is None and own.get("repo_pattern") is not None:
        if not plain(own["repo_pattern"], 500):
            raise ValueError("configuration_session_freshness_invalid")
        args.repo = own["repo_pattern"]
    needs_tailscale = any(config["hosts"][key].get("transport", "ssh") == "ssh"
                          and config["hosts"][key].get("tailscale") is not False for key in keys)
    status = fleet_status.discover_tailscale_status() if needs_tailscale else None

    def one(key):
        host = fleet_status.enrich_host_with_tailscale(key, config["hosts"][key], aliases=aliases, ts_status=status)
        return collect_host(key, host, fleet_status, folders=folders.get(key, ()), log_hours=args.log_hours,
                            only_folders=args.only_folders, timeout=args.timeout)

    with ThreadPoolExecutor(max_workers=min(4, len(keys))) as pool:
        return list(pool.map(one, keys))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("hosts", nargs="*", help="configured host keys or aliases")
    parser.add_argument("--all", action="store_true", help="check every configured host")
    parser.add_argument("--config", type=Path, help="private host configuration (default: .local/fleet-status.json or XMECHBAY_FLEET_CONFIG)")
    parser.add_argument("--folder", action="append", default=[], metavar="HOST=PATH",
                        help="also check this folder on that host (repeatable); with --collect, a plain PATH")
    parser.add_argument("--only-folders", action="store_true", help="check only the named folders; do not look for sessions")
    parser.add_argument("--log-hours", type=float, default=2.0,
                        help="how far back to read each session's own log for folders it worked in (0 turns this off)")
    parser.add_argument("--repo", metavar="PATTERN", help="keep only repositories whose owner/name matches this regular expression")
    parser.add_argument("--max-commits", type=int, default=8, help="missing commits to list per folder")
    parser.add_argument("--timeout", type=int, default=240, help="seconds to wait for one host")
    parser.add_argument("--deadline", type=float, default=None, help="with --collect: seconds after which nothing more is read")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    parser.add_argument("--snapshot", type=Path, help="saved collections instead of live hosts (no SSH)")
    parser.add_argument("--github-fixture", type=Path, help="canned GitHub answers instead of the gh command (no network)")
    parser.add_argument("--collect", action="store_true", help="print this host's collection as JSON and stop")
    args = parser.parse_args(argv)
    try:
        if (not 0 <= args.log_hours <= 168 or not 0 <= args.max_commits <= 100 or not 10 <= args.timeout <= 1800
                or args.deadline is not None and not 0 <= args.deadline <= 1800):
            raise ValueError("argument_out_of_range")
        if args.collect:
            if not all(valid_folder(folder) for folder in args.folder):
                raise ValueError("folder_argument_invalid")
            print(json.dumps(collect(folders=args.folder, discover=not args.only_folders, log_hours=args.log_hours,
                                     deadline=args.deadline)))
            return 0
        if args.repo is not None:
            re.compile(args.repo)
        hosts = hosts_from_snapshot(args.snapshot, args.hosts) if args.snapshot else hosts_from_config(args)
        if args.github_fixture:
            answers = read_json(args.github_fixture)
            if not isinstance(answers, dict) or not isinstance(answers.get("answers"), dict):
                raise ValueError("github_fixture_invalid")
            github = GitHub(call=fixture_call(answers["answers"]))
        else:
            github = GitHub()
        report = build_report(hosts, github, repo_pattern=args.repo, max_commits=args.max_commits)
        text = json.dumps(report, indent=2) + "\n" if args.json else render(report)
    except (ValueError, OSError, re.error) as error:
        code = str(error)
        print("session-freshness: " + (code if CODE.fullmatch(code) else "input_invalid"), file=sys.stderr)
        return 1
    print(text, end="")
    return 2 if incomplete(report) else 0


if __name__ == "__main__":
    sys.exit(main())
