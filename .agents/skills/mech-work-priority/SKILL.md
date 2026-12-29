---
name: mech-work-priority
description: Rank the next work for each Mech in the fleet and say which Mac should do it. Builds one ordered work list from a fleet-ops run (sessions, pull-request and issue backlog, host resources) plus a short hand-written overlay, then routes each ready item to the host that prefers that kind of work (compute and data-heavy work to one Mac, API and literature work to another, slack to whichever has room). Use this whenever the user asks what a Mech or the fleet should work on next, how to split or divide work between machines, which host should take a task, why a Mech has no session, what to start when a host frees up, or for a per-Mech priority or work plan, even if they do not say "priority".
---

# Mech work priority: what next, for which Mech, on which Mac

`fleet-ops` answers "what is wrong and who owns it". This skill answers the
next question: **given everything open, what should each Mech do next, in what
order, and on which machine.** It produces a plan to read and propose. It
starts no session, sends no input and merges nothing.

Use it after an observation, not instead of one. The inputs are:

| Input | What it carries | Who writes it |
|---|---|---|
| A fleet-ops run directory | sessions, backlog per Mech, host resources, and the goal-cycle gates when the run has them | `fleet_ops.py observe` |
| A config | hosts, what each prefers, limits, held Mechs | the operator, once |
| An overlay (optional) | judgement the run cannot see | you, per planning round |

## Workflow

1. **Observe.** Run `fleet-ops` `observe` (see that skill) and note the run
   directory. A plan built from an old run routes work to hosts as they were;
   check the `Observed` line and re-observe if it is more than an hour or two
   old, or after anything large changed (a host restarted, disk freed). A host
   whose session snapshot the run marks stale counts as not read, so nothing
   new is routed to it. The same holds for every host of a run that fleet-ops
   read from a saved snapshot (`observe --snapshot`) and not live. `--replay`
   accepts such a snapshot and ranks the run as it was; the plan then says so
   at the top. Use it to study an old run or the synthetic example, never to
   decide what to start now.
2. **Write the overlay.** Add what only you know: owner decisions that are
   pending, campaigns that are planned but not started, commits that exist on
   one machine only, holds, and corrections to the derived items. Give every
   item its evidence, and say when a claim was not re-checked today. See
   [the field reference](references/fields.md).
3. **Rank.**

   ```bash
   python3 .agents/skills/mech-work-priority/scripts/mech_work_priority.py rank \
     --config .local/mech-work-priority.json \
     --run .local/fleet-ops/runs/<run> \
     --overlay <overlay.json>
   ```

   It writes `PRIORITY.md`, `priority.json` and `items.json` under
   `<run>/priority/` (private: files 0600, in a directory it creates at 0700)
   and prints the action counts. An output directory that already exists keeps
   its mode; the script prints a note when other accounts can list it. Exit 2
   means an input was wrong; nothing is written, and the message names the
   field.
4. **Read the plan critically before showing it.** The script orders and
   routes; it does not know whether a count is stale, whether two items are the
   same work, or whether a "ready" item has a blocker nobody recorded. Check
   the list under "Reading the plan" below, fix the overlay or config, and
   rank again. Two or three rounds is normal.
5. **Present it** as a proposal: owner decisions first, then what would start
   on each host, then what waits and why. Starting sessions, answering
   prompts, merging and deleting each need their own authorization; the plan
   grants none.

To try it on the synthetic example:

```bash
python3 .agents/skills/fleet-ops/scripts/fleet_ops.py --config examples/fleet-ops.json \
  observe --snapshot examples/fleet-snapshot.json --resources-json examples/fleet-ops-resources.json \
  --issues-json examples/fleet-ops-issues.json --out .local/fleet-ops/runs/example
python3 .agents/skills/mech-work-priority/scripts/mech_work_priority.py rank \
  --config examples/mech-work-priority.json --run .local/fleet-ops/runs/example \
  --overlay examples/mech-work-priority-overlay.json --replay
```

The example run is built from a saved snapshot, which fleet-ops marks stale;
`--replay` is what lets it be ranked.

## How the order is decided

Items sort by, in turn:

1. **Consequence**: `P0` (work or data is being lost now), `P1` (a person or a
   session is blocked, or work exists in one place only), `P2` (throughput),
   `P3` (hygiene and growth), then unranked.
2. **The ladder**, within one consequence level. Earlier rungs go first
   because they unblock or protect what later rungs depend on:

   | Rung | Kind | Default | Meaning |
   |---|---|---|---|
   | 1 | `answer_prompt` | P1 | a session is waiting for a person |
   | 2 | `protect_work` | P1 | commits or data that exist in one place only |
   | 3 | `stalled_goal` | P2 | a paused, stalled or usage-limited goal |
   | 4 | `in_flight` | P2 | work a session is doing now |
   | 5 | `resolve_findings` | P2 | pull requests with changes requested |
   | 6 | `merge_ready` | P2 | green pull requests awaiting review |
   | 7 | `repair_prs` | P2 | failing checks and conflicts |
   | 8 | `campaign` | P2 | a planned multi-session goal, not started |
   | 9 | `classify_drafts` | P3 | green drafts: undraft or close |
   | 10 | `issue_triage` | P3 | open issues to triage |
   | 11 | `add_records` | P3 | discovery of new records |
   | 12 | `maintenance` | P3 | cleanup |

   Finishing comes before starting: a green pull request that nobody reviews
   is finished work earning nothing, and new discovery on top of a long review
   queue only lengthens it. That is why discovery for a Mech is **blocked**
   once its open pull requests reach `pr_backlog_blocks_discovery` (20).
3. **Weight** (larger first): the number of pull requests or issues behind the
   item, so the biggest pile leads its rung.
4. Mech name, then title, so two runs on the same inputs give the same list.

The consequence of an item is a judgement. The defaults are a starting point;
raise or lower one in the overlay and write why in `evidence`.

## How the host is decided

Each item has a **workload**: `compute` (CPU or memory bound), `data` (large
local files), `api` (network bound: literature and source retrieval, GitHub),
`light` (review, repair, small edits) or `unclassified`. Each host lists the
workloads it `prefers`, may `takes_slack` (accept anything it does not
`refuses` when no preferring host has room), and has limits.

A ready item is routed in this order:

1. an explicit `host` on the item;
2. `state_host`: the machine that holds the item's local state (unpushed
   commits, a built index). Work goes to its state, not the other way;
3. the Mech profile's `host`;
4. hosts that prefer the workload, in config order, then slack hosts.

A candidate must pass every gate, and **an unknown reading closes the gate**:
reachable, disk at or above the floor for that workload, load per CPU at or
below `max_load_per_cpu`, and a free session slot. If the first choice fails
and another host passes, the item spills over and the plan says why. If none
passes, the item **waits** on its first choice with the reason.

`refuses` means never, not "last choice". A Mech pinned to a host that refuses
the item's workload, or an item whose `state_host` refuses it, is
**unroutable**: the two settings contradict each other and the reason names
both, so the owner can change one. Two cases still go to a refusing host, each
named under Warnings: an explicit `host` on the item, which is the one
deliberate override, and `protect_work` on its `state_host`, because work that
exists only there cannot be published from anywhere else. A host that lists
the same workload under `prefers` and `refuses` is a config error.

A host's session count is a reading only when the run's inventory of that host
is complete. A partial inventory or a stale snapshot leaves the count unknown,
and a host with a session ceiling and an unknown count takes nothing, not
even steward work for a supervisor that is supposed to be there already
(`steward_sessions: 0`), and not a work stream that would reuse the Mech's
idle session there: a count that is unknown also means sessions may be
missing from the plan, so the Mech may not be idle.

One exception: `protect_work` routed to its `state_host` is not held back by
that host's disk floor or load limit, only by reachability and the session
ceiling. Publishing commits that exist in one place is how a full disk stops
being dangerous, so the gate that protects the host must not block it. The
plan says when it applied the exception.

Two kinds of ready work use sessions differently:

- **Work streams** (`campaign`, `add_records`, `other`) need a session of
  their own on the Mech's branch. A Mech runs `max_active_per_mech` streams at
  a time (default 1); the rest appear under "Next for a Mech that is already
  busy". A stream reuses the Mech's idle session on that host when there is one.
  What counts against the limit: work in progress (with or without a known
  host), a session waiting for a person, and any session of the Mech that
  could not be read (an unknown screen, or a cached row from an unreachable
  host). An unread session may be working, so it is counted as busy and the
  plan says how many were counted that way. If you know that session is gone,
  raise `max_active` for that Mech in the config so a stream can start anyway,
  and say why in your proposal. A stream that has to `wait` for a host also
  keeps its Mech's place: a lower-ranked stream of the same Mech shows as
  `next` and does not start on another host in front of it. If the
  lower-ranked work should go first, say so in the overlay (raise its
  consequence, or block the waiting item with the reason).
- **Steward work** (everything else: review, repair, triage, publishing
  at-risk commits, cleanup) joins the host's **steward queue**. One steward
  session per host (`steward_sessions`, default 1; 0 when an existing
  supervisor does it) works down the queue in order, so twenty review items
  cost one session, not twenty.

Held Mechs (`held_mechs`) get no new work: their ready items show as `held`.
Decisions that belong to the owner still reach the owner, and a session found
working on a held Mech raises a warning rather than being hidden. This list
is the skill's own. fleet-ops keeps a `held_mechs` list in its own config,
and a run records it only inside the goal-cycle gate (below), so write the
same Mechs in both lists.

When a goal-cycle export is active, `fleet-ops observe` saves each Mech's
gate in the run as `cycle_status.json`, and this skill reads it. Derived
discovery that the gate pauses is `blocked`, with the gate's own words as the
reason. A Mech the gate does not know is paused too, and a file that cannot
be read pauses derived discovery for every Mech. A Mech that fleet-ops' own
config holds is paused as well, and when it is missing from this skill's
`held_mechs` Warnings asks for it to be added, because only its discovery is
stopped here. A run without the file is ranked as before, because fleet-ops
writes none when no export is active.
Only discovery is gated here: a gate that blocks all writer work for a Mech
is named under Warnings, and that Mech's other items still have to be
checked against the fleet-ops plan.

## Reading the plan

`PRIORITY.md` has, in order: hosts with their open and closed gates; decisions
for the owner; what to start on each host; each host's steward queue; what
waits for room; one row per Mech; what is running; what is next for busy Mechs;
what is blocked, held or unroutable; warnings. Before presenting it, check:

- **Closed gates first.** A host below its disk floor takes nothing, and the
  plan then pushes its work to the other host or to "waiting". That is a
  finding to report at the top, not a detail in a table.
- **Counts are a lower bound.** fleet-ops reads the first 100 pull requests of
  a repository; a Mech with more is larger than its weight says.
- **`ready` is a claim.** A derived item is ready only as far as the run can
  see. Add `blocked_by` for anything you know stands in the way (an owner
  hold, a failing dependency, a missing credential). Naming a blocker is
  enough: the item becomes `blocked` and is routed nowhere.
- **Authority is not capacity.** Routing review to a host says it has room,
  not that it may merge. Say in the proposal who merges.
- **Cached session rows from an unreachable host are kept against their
  Mech** as sessions that could not be read. They produce no work item, they
  count as busy, and Warnings names the Mech. Check the host before moving
  that Mech's work elsewhere. Rows from a host whose snapshot is stale or
  saved are read the same way unless you rank with `--replay`.
- **Pull requests in no pile.** A pull request whose checks are pending or
  never ran, or whose mergeability GitHub has not computed, is in no item.
  Warnings names them per Mech. A repository without checks has every pull
  request there, so its review work has to come from the overlay.
- **No backlog is not an empty backlog.** A run made with `--no-issues` has
  coverage `issues empty` and a warning; the plan then holds session and
  overlay items only.
- **The goal-cycle gate is a reading of its own time.** Discovery that the
  gate allowed shows as `start`, and Warnings says when the gate was read.
  fleet-ops refreshes the gate before it dispatches discovery, so do not
  start discovery from this plan alone. An overlay that releases or adds
  discovery past the gate keeps your word and is named under Warnings.
- **Three kinds of waiting reach the owner**, each with its own wording: a
  prompt that takes a keystroke, a question the agent asked in plain text, and
  text sitting unsent in a composer. The last may be the interface's own
  suggestion and not something a person typed; read the screen before calling
  it a draft.
- **Changes requested is not ready.** A green pull request with changes
  requested is counted under `resolve_findings`, not `merge_ready`, the same
  way fleet-ops leaves it out of its ready set.
- **Overlay rules that matched nothing** are listed under Warnings: usually
  the backlog moved and the rule is out of date. Remove or fix them. A rule
  with a misspelled key is an input error, because a missing `title_contains`
  would otherwise make the rule match everything.
- **A session working on a held Mech**, or one Mech with work streams on two
  hosts, is flagged under Warnings. Report it; do not resolve it yourself.

When the split looks wrong, change the cause, not the output: a host preference
or limit in the config, a Mech profile, a `kind_workload` override, or one
item's workload in the overlay. Then rank again.

## What this skill does not do

- It does not start, stop or type into any session, and it does not dispatch.
  Use `fleet-ops` and `mac-orchestration` for that, each with its own
  authorization. Starting several sessions at once also needs a canary first.
- It does not decide for the owner. `needs_owner` items are listed for the
  owner with their evidence; put your recommendation in the proposal.
- It does not observe. Without a current fleet-ops run it has nothing true to
  rank; with `--items` it ranks a saved list as it was, under the config you
  give it now.
- It keeps real plans out of Git: configs with real hosts, overlays and the
  `priority/` output belong in ignored local storage. The files under
  `examples/` are synthetic.

Regression tests: `python3 -B -m unittest discover -s tests -p 'test_mech_work_priority.py'`.
