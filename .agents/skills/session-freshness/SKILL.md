---
name: session-freshness
description: Check, read-only, whether the folder of every open agent session (Codex, Claude Code, Antigravity) on the configured Macs has the current main of its GitHub repository. Compares each folder's commit with GitHub's default branch as it is now, not with the folder's last fetch, and shows commits behind, unpushed commits, uncommitted files and what main has that the session lacks. It never fetches, pulls or switches branches. Use this whenever the user asks whether sessions are up to date, stale, behind main or on an old checkout, whether a merged change has reached a session, which folders need a pull, what a long-running session is missing from main, or before telling sessions to update or rebase, even if they do not say "freshness".
---

# Session freshness: do open sessions have GitHub's main?

A session that started days ago keeps working on the commit it started from.
Its folder still says "up to date", because that folder compares itself with
its own last fetch, which may be weeks old. This skill asks GitHub what main is
**now** and reports, for the folder of every open session, how far behind it
is and what it is missing.

It is an observation. It changes nothing in any folder and sends no input to
any session. Updating a folder is a separate step that needs its own approval
(see [the fleet control contract](../../../docs/fleet-control-contract.md)).

## Run it

From the checkout root. Hosts come from the same private configuration as
`fleet-session-status` (`.local/fleet-status.json`, `XMECHBAY_FLEET_CONFIG` or
`--config`); `gh` must be signed in on the Mac that runs the command, and only
there.

```bash
S=.agents/skills/session-freshness/scripts/session_freshness.py

python3 "$S" --all                          # every configured host
python3 "$S" laptop-a                       # one host (key or alias)
python3 "$S" --all --repo '^example-org/'   # only repositories matching this pattern
python3 "$S" --all --folder laptop-a=~/work/ExampleClaw   # also check a folder no session is in
python3 "$S" --only-folders --folder laptop-a=~/work/ExampleClaw   # that folder alone, no session looked for
python3 "$S" --all --json                   # the full report, for another program

# Offline preview with fictional data: no SSH, no network.
python3 "$S" --snapshot examples/session-freshness-snapshot.json \
  --github-fixture examples/session-freshness-github.json
```

Exit status: `0` every host was read and every folder determined; `2` the
report is incomplete (a host was not reached or ran out of time, its list of
sessions could not be read, or a folder could not be read or compared), so
read the "not reached", "ran out of time", "unknown" and "Not determined"
lines before using it; `1` bad input. The offline preview exits `2` on purpose: one of its hosts
is unreachable.

Keep a real report private. It names real folders, branches and commit
subjects; save it under the ignored `.local/`, never in Git.

Standing choices can live in the private configuration, so the command stays
short:

```json
"session_freshness": {
  "repo_pattern": "^example-org/",
  "folders": {"laptop-a": ["~/work/ExampleClaw"]}
}
```

## Read the report

One table per host, one row per folder a session uses.

| Column | Meaning |
|---|---|
| Session | Agent, terminal and the first characters of its session identifier. `(recent command)` marks a folder the session is not standing in but named in a command in its own log during the last two hours (`--log-hours`); sessions often work in a worktree somewhere else. A row labelled `(named folder)` is one you asked for with `--folder` that no session uses. |
| Behind main | Commits on GitHub's main that the folder's commit does not have. This is the number that matters. When the folder's commit was never pushed, the count starts at the pushed commit its unpushed work begins from. `at most N` marks a count that can be too high: there are several such commits, or GitHub has none of them and the count starts at the merge base with the folder's old copy of main, or GitHub has some of the work the folder calls unpushed (a push to an address leaves no remote-tracking branch) or could not say. |
| Ahead of main | Commits the folder has that main does not, as GitHub sees it. `not on GitHub` means the commit was never pushed, so GitHub cannot say; look at Unpushed. |
| Unpushed | Commits in the folder that none of its remote-tracking branches contain, by the folder's own records. |
| Uncommitted | Changed tracked files and untracked files. Ignored files and changes inside a submodule are not counted. |
| By its own last fetch | What the folder itself would tell you: behind its cached copy of main, and how long ago anything was fetched. When this says "behind 0" and Behind main says 21, the folder is not wrong, it is old. |

A `?` is a value that could not be read. It is never shown as `0`, and a line
under the table gives the reason. A folder that could not be compared at all
appears under **Not determined** with the reason (Git could not read it, it
no longer exists, no GitHub origin, no commit yet, the commit is not on GitHub
and no pushed ancestor is known, the branch shares no history with main, or
GitHub refused the request). So does a session whose working folder could not
be read.

**What main has that these folders lack** follows the tables: per repository,
where main is now, then each distinct starting point with the folders that sit
on it, the newest missing commits (`--max-commits`, default 8) and the changed
files grouped by top-level directory. Folders on the same commit are compared
with GitHub once. Use this section to judge whether being behind matters: a
session writing records may not care about a website change, but it does care
about a new validation rule or records added in the area it is working on.

A host that was not reached is listed as not reached. Its sessions are
unknown, not absent. The same holds for a host whose process list could not be
read. "No open agent session was found" appears only when the list was read
and held none. With `--repo`, sessions that work only in other repositories
are counted in a line of their own.

Control and text-direction characters in paths, branches and commit subjects
are shown as `�`, so a report cannot change a terminal or hide what it says.

## What it does in a session's folder, exactly

The owner of a session has to be able to trust this, so the guarantees are
narrow and tested.

- **Git:** only `rev-parse`, `symbolic-ref` (reading form), `config` (one
  value, or the names of the configured filters), `rev-list`, `merge-base`,
  `status` and `ls-files`. The script's one Git wrapper refuses every other
  subcommand. Each call runs with `--no-optional-locks`,
  `protocol.allow=never` and `core.fsmonitor=false`, and with
  `GIT_OPTIONAL_LOCKS=0`, `GIT_NO_LAZY_FETCH=1` and `GIT_TERMINAL_PROMPT=0`;
  no other `GIT_` variable is passed on. No index refresh is written, and no
  transport of any kind can start, so there is no fetch, not even a lazy one
  in a partial clone. The tests take a real repository, read it, and require
  every byte of the folder and of its `.git` directory to be unchanged.
- **No program of the repository:** `git status` would run a content filter
  the repository uses (Git LFS, for example), and such a filter can write into
  the folder. Where a tracked file uses a configured filter, `git status` is
  not run and the changed files are shown as `?`. Submodules are not entered.
- **Processes:** `ps`, with arguments, to find agent processes that have a
  terminal, and `lsof` for a process's working directory and open log file.
  Arguments are looked at on the host and not sent. Service processes such as
  an MCP or app server are not sessions.
- **Logs:** the last 4 MB of each session's own log, searched for folder
  names in recent commands. Nothing else from a log leaves the host: no
  prompt, no output, no command text.
- **GitHub:** reads through `gh api` from the orchestrating Mac: the default
  branch, its tip, and a comparison between two commits. GitHub is sent
  repository names and commit identifiers, nothing else. The origin address
  is reduced to `owner/name` on the host, so a credential embedded in a
  remote address never travels.
- **Other hosts** receive this one script on standard input over the SSH
  route `fleet-session-status` already uses. Nothing is installed or left
  behind. The copy starts no further program after a deadline that lies
  before the end of the wait (`--timeout`), so a slow host answers with what it
  has read, marked incomplete, and no second copy is started beside it.

## Limits

- It finds the folder a session stands in and folders named in `cd` commands
  or tool working directories in its recent log. A folder reached only through
  a script, or used longer ago than `--log-hours`, is not seen; name it with
  `--folder`.
- Only agent processes with a terminal are sessions. An agent started by
  another agent is counted with its parent.
- "Unpushed" trusts the folder's own remote-tracking branches, which are as
  old as its last fetch. A branch someone else deleted on GitHub still counts
  as pushed.
- Only `origin` on github.com, and only its default branch. A repository in
  the home folder itself is skipped.
- GitHub lists at most 300 changed files per comparison; the report says when
  that limit was reached. The commit count is exact either way.
- The report describes one moment. Main moves; rerun before acting on it.
- It authorizes nothing. "Behind 21" is a reason to plan an update at a
  moment when the sessions using that folder are idle, not an instruction to
  pull under a working session.
