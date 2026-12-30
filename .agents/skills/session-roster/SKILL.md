---
name: session-roster
description: Keep a roster of the agent sessions that you orchestrate yourself (Claude Code, Codex, Antigravity in tmux panes or Terminal windows, on this Mac or over ssh) and report on them - where each one is, which are working and on what, which are idle, finished, stuck or waiting for an answer, how many of each, and what changed since the last check. Use this whenever you supervise, monitor, watch or hand work to a named group of sessions; when the user asks an orchestrator "status", "what are the sessions doing", "how many are idle", "who is free", "is anything stuck or waiting for me"; before assigning work to a session and after it reports back; and when an orchestration session resumes after a restart or a compacted context and has to find its sessions again, even if nobody says "roster". Not for a table of every session on every Mac, whoever runs it - that is fleet-session-status.
---

# Session roster: know your sessions and say how they are doing

An orchestrator loses track in predictable ways. Its list of sessions lives only in its context and
is gone after a compaction. A session that sits at an empty prompt looks "done". A question on a
screen waits for hours because nobody said so. This skill keeps the list in a file, compares it with
the live screens in one command, and says what a useful status report contains.

`scripts/roster.py` (in this skill's folder) only reads the sessions. It never types into one, starts or
stops one, or opens an application. Sending work is a separate step with its own rules (in XMechBay: the
`mac-orchestration` skill), and being on the roster gives nobody permission for it. The script reads
screens with `fleet_view.py` of the skill `fleet-session-status`; if you copy this skill elsewhere, copy
that file beside `roster.py`.

Use another skill for another question: `fleet-session-status` lists every session on every Mac,
`fleet-ops` ranks what needs attention across a fleet, `session-freshness` says whether checkouts are
behind main. The roster is about **your** sessions and the work **you** gave them.

## Set up once

Keep the roster in a place that survives your session and is never committed, because it holds paths
and host names: an ignored folder of the project (`.local/`, `.temp/`) or `~/agent-work/<project>/`. Not
`/tmp`. Use one roster per orchestrator, and write its path in your notes or handoff, since the next
context has to find it.

```bash
R=<this skill's folder>/scripts/roster.py
export SESSION_ROSTER=~/agent-work/example/roster.json    # or --roster FILE on every call

python3 "$R" init "Release work"
python3 "$R" host laptop-a --ssh laptop-a                 # "local" is there from the start
python3 "$R" discover laptop-a                            # panes, agents, process ids, folders
python3 "$R" add writer   --host laptop-a --pane %12 --role "only writer"
python3 "$R" add reviewer --host laptop-a --pane %14 --role "reviewer, read-only"
python3 "$R" add helper   --window 187 --role "tests"     # a Terminal window on this Mac, outside tmux
python3 "$R" checkout "shared checkout" /full/path/to/repo --host laptop-a
```

Add only sessions that are yours to run. `discover` also shows sessions of other orchestrators; leave
those alone and out of your counts. `add` records the process id, so a later check notices when another
process has taken the place.

## Record the work, both ways

```bash
python3 "$R" assign writer "Fix the importer" --ref "#41" \
  --done-marker 'IMPORTER READY [0-9a-f]{40}' --next "review the pull request"
python3 "$R" close writer --result "PR 57 checked: tests pass at the pushed commit"
python3 "$R" waiting --add "May PR 57 be merged?"         # and: waiting --clear 1
```

- **Ask every session to end its hand-back with a fixed line**, such as
  `IMPORTER READY <full commit>`, and record it as a pattern your own message does not match (the 40
  hexadecimal digits do that). The pattern stands for the whole line, and the line has to be in the
  session's last message. Without a marker, "finished" and "gave up" look the same.
- **`assign` after the message has arrived**, not when you plan to send it. It refuses while an earlier
  task is open, which is the moment to look at that task first. It also refuses an end marker that is on
  the screen already, since the next check would call the task finished.
- **`close` after you checked the result**, not when the marker appears. The marker is a claim. Look at the
  thing itself: the commit on the remote, the pull request, the test log, the file on disk.

## Check

```bash
python3 "$R" check            # the full report
python3 "$R" check --brief    # one line when nothing changed; for a timer
python3 "$R" check --json     # for another program
```

Each check compares with the one before it, so use `--no-save` for a look that should not count. What
counts as news: another state, another question or dialog, a new last message of an idle session, a
restarted agent, a changed checkout or notice. A clock or percentage that only moves on is no news.

| State | What was seen | What to do |
|---|---|---|
| Waits for an answer | a permission, question, sign-in, trust or update dialog; or a task is open and the last message ends with a question | First in the report. Answer only what you were given to answer; sign-in and trust belong to the user |
| in trouble | usage limit, error, sign-in expired, paused goal, agent ended, pane gone, another process in its place | Say which. After a changed process, find out what it is before any input |
| Says it is finished | idle, and the end marker is a line of its last message | Check the result, then `close` |
| Idle, no end marker | idle, although a task is open, and no question at the end of the last message | Read its last message. It may have stopped early, or ask for something in words that the check does not know; then report it as waiting for an answer |
| Working | a running turn, with its time and current step | Leave it. "No visible change for 30 min" is a reason to look, not to interrupt |
| Free | idle, no task on the roster | Read its last message first: it may ask you something. Then name it, and propose work or say that none is ready |
| not known | host not reached, a tool that failed, or a screen that fits nothing (such as an open settings view) | Say "not known". Do not count it as idle or as working |

"For" says how long a state has lasted as far as the checks can tell: "10 min to 25 min" means that it
began between two checks. The states are readings of a screen, not proof. When one surprises you, read
the screen yourself before you act on it or report it.

## Report

Answer the user's real questions in this order: does anything need me, what is being done, who is
free, what comes next. A good report:

1. **First sentence: the counts and whether anything waits on the user.** "4 sessions: 1 working,
   3 idle (2 free, 1 finished and being checked); nothing waits on you."
2. **Table, one row per session:** name and role, where it is, state and for how long, the current task
   or the last one finished. Use the names the user uses. Do not drop a session because it is dull; a
   missing row reads as "fine".
3. **Changes since the last report,** then shared things: checkouts, open pull requests, notices such as
   a nearly full context.
4. **Next:** what you are already authorised to do and will do now, and for every free session a concrete
   suggestion or "nothing ready for it". Reporting a step does not authorise it; anything else goes below.
5. **Waiting on you:** numbered, one decision each, with your recommendation. Put a question you need
   answered now at the very end, alone.

Example:

> 4 sessions: 1 working, 3 idle (2 free, 1 finished and being checked). One decision waits on you.
>
> | Session | State | Task |
> |---|---|---|
> | writer (laptop-a, %12) | Working for 26 min, now running the test suite | Importer fix, #41 |
> | reviewer (laptop-a, %14) | Finished 5 min ago; I am checking its findings | Review of PR 55 |
> | helper (this Mac, window 187) | Free for 3 h | Last: test fixtures, merged |
> | scout (laptop-b, %3) | Free for 1 h 10 min | Last: dependency survey |
>
> Since the last report: reviewer finished; the shared checkout is clean on main.
>
> Next, as you asked: I file the confirmed findings and send them to the writer when it is idle. The helper could
> take the documentation (#44), which does not touch the importer. Nothing is ready for the scout.
>
> Waiting on you:
> 1. PR 55: I recommend merging it after the two findings are fixed.
>
> May I merge PR 55 once its two findings are fixed and checked?

For a periodic check with no change, write one line: "05:15Z: no change; writer working, 3 idle."
Keep apart what you saw, what a session claims and what you checked. Give durations from the report,
not from memory, and no guess of when a session will be done.

## Habits that prevent mistakes

- **A check never sends.** A timer that also answers prompts or pastes work will one day do it into the
  wrong dialog, or twice. Look first; act in a separate step.
- **Before you send:** same process as on the roster, idle, empty input box, no dialog, task closed. Send
  once, then read the screen to see that it arrived. If that is unclear, look again; do not send again.
- **Grey text in an input box is a suggestion** of the program, not a draft of the user. The check tells
  them apart where the screen has colours; in a Terminal window it can only say "maybe".
- **Idle sessions are capacity, but do not invent work for them.** Two writers in one checkout cost more
  than an idle session. Give parallel work its own worktree, or a read-only role.
- **After a restart or compaction** run `check` first. The roster knows the sessions and tasks; your
  summary of them may be old. An approval that was used up stays used up.
- **Put no secrets, account names or message texts on the roster.** The report hides e-mail addresses, long
  paths and common forms of tokens, but not everything private: read it before you pass it on.
- **When the user names, moves or retires a session, change the roster at once** (`remove`, `add`).

To see a report without any live session, from an XMechBay checkout:

```bash
python3 "$R" --roster examples/session-roster.json check --no-save \
  --snapshot examples/session-roster-snapshot.json --now 2026-01-05T10:00:00Z
```
