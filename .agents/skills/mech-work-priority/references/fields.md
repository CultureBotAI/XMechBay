# Field reference: config, overlay, items and actions

Read this when writing or correcting a config or an overlay. Every file is
JSON. An unknown key is an input error (exit 2), so a misspelled hold or limit
cannot vanish silently. In the config, a key that starts with an underscore
(`_note`) is a comment.

## Contents

- [Config](#config)
- [Overlay](#overlay)
- [Item fields](#item-fields)
- [Derived items](#derived-items)
- [Actions in the plan](#actions-in-the-plan)
- [Commands and outputs](#commands-and-outputs)

## Config

Written once per fleet and kept in ignored local storage. A synthetic example
is in `examples/mech-work-priority.json`.

```json
{
  "schema_version": 1,
  "hosts": {
    "laptop-a": {
      "prefers": ["compute", "data"],
      "max_sessions": 8,
      "min_free_gib_by_workload": {"data": 100, "compute": 50},
      "max_load_per_cpu": 1.5
    },
    "laptop-b": {"prefers": ["api"], "takes_slack": true, "refuses": ["data"], "max_sessions": 6}
  },
  "held_mechs": ["DetachedMech"],
  "mech_profiles": {"IndexMech": {"workload": "data"}},
  "max_active_per_mech": 1
}
```

Host keys must match the host keys in the fleet-ops run. Hosts are tried in the
order written, so list the first choice for a workload first.

| Key | Meaning | Default |
|---|---|---|
| `hosts.<key>.prefers` | workloads this host is the first choice for | none |
| `hosts.<key>.takes_slack` | accept any workload it does not refuse when no preferring host has room | false |
| `hosts.<key>.refuses` | workloads never sent here: not as slack, not by a Mech's pin and not for local state. Only an item's own `host`, or `protect_work` on its `state_host`, goes there anyway, with a warning. A workload cannot also be in `prefers` | none |
| `hosts.<key>.max_sessions` | ceiling on agent sessions of every kind on the host | no ceiling |
| `hosts.<key>.steward_sessions` | sessions reserved for the steward queue; 0 when an existing supervisor works it. On a host with a ceiling the session count must still be known, or steward work waits | 1 |
| `hosts.<key>.min_free_gib` | disk floor for any work | none |
| `hosts.<key>.min_free_gib_by_workload` | a floor per workload; wins over `min_free_gib` | none |
| `hosts.<key>.max_load_per_cpu` | one-minute load divided by CPUs above which nothing new starts | none |
| `held_mechs` | Mechs that get no new work | none |
| `mech_profiles.<Mech>.workload` | workload of the Mech's own subject-matter work | the kind's default |
| `mech_profiles.<Mech>.host` | pin the Mech's work to one host; work the host refuses becomes `unroutable` | none |
| `mech_profiles.<Mech>.max_active` | work streams this Mech may run at once | `max_active_per_mech` |
| `max_active_per_mech` | work streams one Mech may run at once | 1 |
| `kind_workload` | move a whole kind to another workload, e.g. `{"merge_ready": "compute"}` to send review to the compute host | the ladder's defaults |
| `thresholds.issue_triage_p2` | open issues at which triage becomes P2 | 100 |
| `thresholds.pr_backlog_blocks_discovery` | open pull requests at which discovery is blocked | 20 |
| `derive_discovery` | derive an `add_records` item for every Mech in the backlog | true |
| `mechs` | extra Mechs to list even when the run does not mention them | none |

A limit that is set but cannot be checked closes the gate: a host with a disk
floor and an unknown disk reading takes nothing. A limit that is not set is not
checked. Set the limits you mean to enforce. A limit written as `null` is not
set: `max_active`, `max_active_per_mech` and `steward_sessions` then take their
defaults, and so does any other key written as `null`.

`derive` and `rank` check the config the same way before reading anything. A
key the script does not know, or a value of the wrong shape, is an input error
that names the key: `hosts`, `mech_profiles`, `thresholds` and `kind_workload`
are objects, `mechs` and `held_mechs` are lists of names (a bare string would
be read letter by letter), `derive_discovery` is `true` or `false`, and a Mech
profile's `host` is the name of a configured host.

A Mech profile's workload applies to the Mech's own work (`in_flight`,
`campaign`, `add_records`, `protect_work`, `stalled_goal`, `other`). Review,
repair and triage keep the workload of their kind, so a data-heavy Mech's pull
requests can still be reviewed on the other host.

## Overlay

Written per planning round. A synthetic example is in
`examples/mech-work-priority-overlay.json`.

```json
{
  "schema_version": 1,
  "notes": "what this round's judgement rests on",
  "items": [
    {"mech": "ArchiveMech", "title": "Publish 12 commits that exist only on laptop-a",
     "kind": "protect_work", "workload": "light", "state_host": "laptop-a",
     "evidence": "branch audit, today"}
  ],
  "adjust": [
    {"mech": "OtherMech", "kind": "add_records",
     "set": {"title": "Search the literature for new example records", "consequence": "P2"},
     "reason": "the owner asked for more records this cycle"}
  ],
  "drop": [
    {"mech": "SampleMech", "kind": "issue_triage"}
  ]
}
```

- `items`, `adjust` and `drop` are lists. Anything else, an empty object
  included, is an input error that names the key.
- `items` adds work the run cannot see.
- `adjust` changes derived items that match `mech` and `kind` (and
  `title_contains`, when given). `set` may change `title`, `consequence`,
  `readiness`, `workload`, `state_host`, `host`, `blocked_by`, `evidence` and
  `weight`. `reason` is for the reader. Setting `blocked_by` alone blocks a
  ready item. Setting a `readiness` other than `blocked` clears the blocker the
  item had, so `{"readiness": "ready"}` releases derived discovery. Setting
  `readiness: ready` together with `blocked_by` is an input error.
- `drop` removes derived items that match `mech` and `kind` (and
  `title_contains`).
- A rule may hold only `mech`, `kind`, `title_contains` and `reason` (and `set`
  in `adjust`). Any other key is an input error: a misspelled `title_contains`
  would silently widen the rule to every item of that kind.
- Rules run in the order drop, adjust, add. A rule that matches nothing is
  listed under the plan's Warnings: the backlog has usually moved and the rule
  is stale.

## Item fields

| Field | Required | Meaning |
|---|---|---|
| `mech` | yes | the Mech (or another repository in scope) |
| `title` | yes | the work, as an action: "Publish 12 commits …", not "commits" |
| `kind` | yes | a rung of the ladder (see SKILL.md) or `other` |
| `consequence` | no | `P0` to `P3` or `unranked`; defaults to the kind's level |
| `readiness` | no | `ready` (default), `in_progress`, `needs_owner`, `blocked` |
| `workload` | no | `compute`, `data`, `api`, `light`, `unclassified` |
| `state_host` | no | the host that holds the item's local state; ready work is routed there, unless the host refuses the workload (then `unroutable`, except `protect_work`) |
| `running_on` | no | the host where it runs now (for `in_progress` items) |
| `host` | no | force a host, overriding every preference and the host's `refuses` list (named under Warnings) |
| `blocked_by` | when blocked | what stands in the way, in words the owner can act on; on its own it makes a ready item `blocked` |
| `evidence` | no | where the claim comes from and when it was last checked |
| `weight` | no | how much work it holds (pull requests, issues); larger goes first among equals |

Write `evidence` as if a stranger will check it: a file, a pull request number,
a screen read with its time. "Not re-checked today" is useful evidence too.

## Derived items

From the run's sessions (rows with role `mech` only). The states follow
fleet-ops' own signals (`status`, `human_block_kind`, `flags`, `agent_message`,
`is_pasted_prompt`), so the two reports agree on what waits for a person:

| Session state | Item |
|---|---|
| an approval, question, sign-in, trust or update prompt | `answer_prompt`, `needs_owner`: "Answer the … prompt" |
| a question the agent asked in plain text | `answer_prompt`, `needs_owner`: "Reply to the agent's question" |
| unsent text in the composer | `answer_prompt`, `needs_owner`: "Send or clear the unsent text" |
| goal paused, stalled or at a usage limit | `stalled_goal`, `needs_owner` |
| working | `in_flight`, `in_progress`, `running_on` that host |
| idle | no item; counted for the Mech, and it can take a new stream |
| unknown (the screen could not be read) | no item; counted as busy for the Mech |
| cached (a row kept from an unreachable host, or any row from a host whose snapshot is stale or saved, without `--replay`) | no item; counted as busy for the Mech, named under Warnings |

A prompt or stalled goal holds its Mech's work stream whether or not the row
names a host; the item then says "a host the run did not name".

A host row gives a session count only when its `inventory_state` is
`complete`. A partial inventory leaves the count unknown. A snapshot the run
marks stale, or a run whose `sessions.json` says `"mode": "snapshot"` (read
from a saved file, not live), leaves the count and reachability of the host
unknown unless the plan is made with `--replay`. The rows from such a host are
as old as its snapshot, so they are read as cached: an old "idle" may be
working now.

From the run's backlog, per Mech:

| Backlog | Item |
|---|---|
| green, mergeable, non-draft pull requests without changes requested | `merge_ready`, weight = count |
| pull requests with changes requested | `resolve_findings`, weight = count |
| failing checks or conflicts, without changes requested | `repair_prs`, weight = count |
| green drafts without changes requested | `classify_drafts`, weight = count |
| open issues | `issue_triage` (P2 at or above `issue_triage_p2`), weight = count |
| always, unless the Mech is held or `derive_discovery` is false | `add_records`; blocked when the pull-request queue is at or above `pr_backlog_blocks_discovery`, or unknown, or when the run's goal-cycle gate pauses discovery for the Mech |

Each pull request is counted in at most one row. Changes requested wins over
failing checks or a conflict, because resolving the findings includes getting
the checks green. A pull request that fits no row (checks pending or not run,
or mergeability not computed yet) is named per Mech under Warnings; in a
repository without checks that is every pull request, so read that warning.

A run file that is missing, unreadable or not the object fleet-ops writes is
reported as unknown coverage, never as an empty backlog. That includes a
`sessions.json` whose `hosts` or `sessions` is not a list. An `issues.json` with
no Mech in it (what `observe --no-issues` writes) is coverage `empty`, with the
same warning. A wrong shape further inside a file is unknown at the smallest
scope that is true: a Mech whose `prs` is not a list has an unknown backlog,
like a failed query, and a host whose `disk` is not an object has an unknown
disk reading.

`cycle_status.json` is optional. fleet-ops writes it only while a goal-cycle
export is active, and a run without it is ranked with no gate. When the run
has one, coverage gains `cycle` (`ok` or `unreadable`) and each Mech's gate is
looked up the way fleet-ops does it: by name without case; a gate with
`gated: false` leaves the Mech alone; when the file has a `gated_only` list, a
Mech outside it is not gated; any other Mech without a gate is closed. One
gate that is off still pauses discovery: `routing: "held (config)"` is what
fleet-ops writes for a Mech its own config holds. Such a Mech is named under
Warnings when this config's `held_mechs` does not list it.
Derived discovery is `blocked` unless the Mech's gate has `discovery: true`,
and the gate's `routing` text is the reason. An unreadable file blocks
derived discovery for every Mech and raises a warning. The gate is applied to
derived discovery only. Discovery that the overlay releases or adds past the
gate stays ready and is named under Warnings, and so is every Mech whose
gate blocks all writer work.

## Actions in the plan

| Action | Meaning |
|---|---|
| `owner` | a decision for the owner; takes no host capacity |
| `start` | a work stream that can start on the named host now |
| `steward` | joins the named host's steward queue |
| `wait` | the right host is known but a gate is closed or it is full; a waiting work stream keeps its Mech's place |
| `running` | a session is doing it now |
| `next` | ready, but the Mech's limit of work streams is taken by streams that run or wait for a host |
| `blocked` | `blocked_by` says why |
| `held` | the Mech is held in the config |
| `unroutable` | no configured host accepts it: an unknown `state_host`, every host refuses the workload, or the Mech's pin or the item's `state_host` names a host that refuses it |

## Commands and outputs

```text
mech_work_priority.py rank   --config CONFIG (--run RUN [--replay] | --items FILE) [--overlay OVERLAY] [--out DIR]
mech_work_priority.py derive --run RUN [--replay] [--config CONFIG] [--overlay OVERLAY] --out FILE
```

`--replay` accepts a session snapshot the run marks stale, or a run read from a
saved snapshot, and ranks the run as it was. The plan carries a "Replay" line
and `priority.json` has `"replay": true`. It applies while deriving, so it is
an error with `--items`.

`rank` writes three private files (0600) to `--out`, by default
`<run>/priority/`. It creates that directory at 0700. A directory that already
exists keeps its mode, and the script prints a note when other accounts can
list it:

- `PRIORITY.md`: the plan to read.
- `priority.json`: the same plan as data (`items` with `id`, `route.action`,
  `route.host`, `route.why`; `hosts`; `mechs`; `coverage`; `warnings`).
- `items.json`: the inventory before routing, which `rank --items` accepts. Its shape is
  checked when it is read back: a key that is absent or null is "not known", a key of the
  wrong type is an input error that names it, and a `priority.json` is refused by name.
  Use it to re-rank the same observation under a different config. Each item
  records whether its workload was written on the item or filled from a
  default (`workload_from`); a defaulted workload is resolved again under the
  config in use, so a changed Mech profile or `kind_workload` takes effect,
  while a workload written on the item is kept.

`derive` writes the inventory alone. Exit 0 on success; exit 2 with a message
naming the field when an input is wrong, with nothing written.
