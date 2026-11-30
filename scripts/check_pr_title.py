#!/usr/bin/env python3
"""Refuse pull request titles that lack the public-source prefix (2026-11-30).

GitHub uses the pull request title as the squash commit subject when a pull
request has more than one commit. A title without the prefix therefore puts an
unprefixed commit on main, which the local publication guard then refuses in
every later push (XMechBay #72).
Inputs: the PR_TITLE environment variable, set by CI from the pull request event.
Outputs: exit 0 when the title is "[public-source] " followed by a summary;
exit 1 otherwise. The title itself is never printed: it is untrusted input and
could otherwise inject workflow commands into the CI log.
"""

from __future__ import annotations

import os
import sys


PREFIX = "[public-source] "


def title_ok(title: str) -> bool:
    return title.startswith(PREFIX) and bool(title[len(PREFIX):].strip())


def main(environ=None) -> int:
    title = (os.environ if environ is None else environ).get("PR_TITLE")
    if title is None:
        print("PR_TITLE is not set; the title check cannot run.", file=sys.stderr)
        return 1
    if title_ok(title):
        print("Pull request title starts with the public-source prefix.")
        return 0
    print('Pull request title must start with "[public-source] " (with the space) followed by a summary, '
          "because a squash merge uses it as the commit subject on main.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
