#!/usr/bin/env python3
"""Refuse pull requests whose title or commit messages lack the public-source prefix (2026-11-30).

A squash merge of a multi-commit pull request uses the title as the commit
subject on main; a single-commit squash or a rebase merge keeps the commits'
own messages. Either way an unprefixed message on main makes the local
publication guard refuse every later push (XMechBay #72, #107).
Inputs: environment variables set by CI from the pull request event:
PR_TITLE, and PR_BASE_SHA plus PR_HEAD_SHA (both or neither) to check every
commit in base..head of the current Git checkout.
Outputs: exit 0 when the title is "[public-source] " followed by a summary
and every commit message starts with the prefix; exit 1 otherwise. Titles and
messages are never printed: they are untrusted input and could otherwise
inject workflow commands into the CI log. Short commit IDs are printed.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys


PREFIX = "[public-source] "
OID = re.compile(r"[0-9a-f]{40}\Z")


def title_ok(title: str) -> bool:
    return title.startswith(PREFIX) and bool(title[len(PREFIX):].strip())


def git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True).stdout


def unprefixed_commits(root: Path, base: str, head: str) -> tuple[int, list[str]]:
    """Return the number of commits in base..head and the IDs lacking the prefix."""
    commits = git(root, "rev-list", base + ".." + head, "--").decode().split()
    bad = []
    for commit in commits:
        # Same test as the guard: the raw message after the header block.
        _, separator, message = git(root, "cat-file", "commit", commit).partition(b"\n\n")
        if not separator or not message.startswith(PREFIX.encode()):
            bad.append(commit)
    return len(commits), bad


def main(environ=None, root: Path | None = None) -> int:
    environ = os.environ if environ is None else environ
    failed = False
    title = environ.get("PR_TITLE")
    if title is None:
        print("PR_TITLE is not set; the title check cannot run.", file=sys.stderr)
        failed = True
    elif title_ok(title):
        print("Pull request title starts with the public-source prefix.")
    else:
        print('Pull request title must start with "[public-source] " (with the space) followed by a summary, '
              "because a squash merge uses it as the commit subject on main.", file=sys.stderr)
        failed = True
    base, head = environ.get("PR_BASE_SHA"), environ.get("PR_HEAD_SHA")
    if base is not None or head is not None:
        if not (base and head and OID.fullmatch(base) and OID.fullmatch(head)):
            print("PR_BASE_SHA and PR_HEAD_SHA must both be full commit IDs.", file=sys.stderr)
            return 1
        try:
            total, bad = unprefixed_commits(root or Path.cwd(), base, head)
        except (OSError, subprocess.CalledProcessError):
            print("Commit messages could not be read; fetch the full history.", file=sys.stderr)
            return 1
        if bad:
            print("%d of %d commits lack the public-source message prefix: %s" % (len(bad), total, ", ".join(oid[:12] for oid in bad)), file=sys.stderr)
            failed = True
        else:
            print("All %d commits start with the public-source prefix." % total)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
