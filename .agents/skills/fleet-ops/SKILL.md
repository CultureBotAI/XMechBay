---
name: fleet-ops
description: Optimize the use of the Mech fleet. Observe every Mac's agent sessions, host observability and port-watch health, host resources (disk, swap, temporary-root growth, tmp-state guard, transcript retention) and every Mech repository's issue and PR backlog in one pass; rank what needs attention; decide whether each item belongs to the user, the claw responsible for that Mech, or XMechBay maintenance; prepare per-claw briefs and guarded dispatch commands; and synthesize systemic infrastructure, supervision, workflow and capacity conclusions with non-duplicate GitHub issue drafts (`recommend`). Use for fleet health checks, interpreting fleet session status reports, "what should the fleet do next", disk or memory pressure across hosts, stalled or idle Mech loops, PR/issue backlog triage across Mechs, delegating work to claws, and drafting systemic fleet issues.
---

# Fleet operations: observe, decide, delegate

The fleet is a set of Macs running **claw** sessions (supervisors) and **Mech**
sessions (one repository each). This skill gives one global view of activity,
resources and backlog, and routes every problem to the party that owns it. It
never acts on a Mech session directly: Mech work is delegated to the claw
responsible for that Mech, following the
[fleet control contract](../../../docs/fleet-control-contract.md). Practices
behind the thresholds and actions are in the
[fleet operations playbook](../../../docs/fleet-operations-playbook.md).

## 1. Observe (read-only)

```bash
S=.agents/skills/fleet-ops/scripts/fleet_ops.py
python3 $S observe                                   # live: sessions, resources, GitHub backlog
python3 $S observe --dashboard-url http://127.0.0.1:8765   # reuse a running fleet dashboard's /api/status
python3 $S observe --dashboard-html .local/fleet-reports/dashboard-latest.html   # reuse a saved dashboard HTML export
python3 $S observe --status-json path/to/status.json # reuse a saved /api/status JSON payload
python3 $S observe --no-issues                       # skip GitHub
# offline example with the synthetic fixtures:
python3 $S --config examples/fleet-ops.json observe --snapshot examples/fleet-snapshot.json \
  --resources-json examples/fleet-ops-resources.json --issues-json examples/fleet-ops-issues.json --out .local/fleet-ops/runs/example
```

- **Sessions** come from the `fleet-session-status` collector, a live dashboard
  (`--dashboard-url`), a rendered dashboard HTML snapshot (`--dashboard-html`,
  parsing `<script id="initial-payload">`), a saved `/api/status` JSON file
  (`--status-json`), or an offline fixture (`--snapshot`); these four session
  source flags are mutually exclusive. Screen states are observations, not proof
  of work.
- **Resources** come from `host_resources_probe.py`, run locally or piped over
  SSH to the system Python. It only reads, bounds every `du` with a timeout and
  reports a timeout as unknown, never as zero (fleet-ops raises an observation
  finding for it).
- **Backlog** is one GraphQL query per three repositories through `gh` (the
  newest 100 open PRs per repository; older drafts beyond that are not counted).
  The repository list comes from the claw fleet manifest (`fleet_manifest`), plus
  `repos` in the config.

A run directory (default `.local/fleet-ops/runs/<UTC>/`, mode 0700) keeps
`sessions.json`, `resources.json`, `issues.json`, `findings.json` and
`REPORT.md` (and `cycle_status.json` and `cycle_binding.json` when a goal-cycle
status export is active).
Show the user the report's host table and the critical and warning findings
first; the backlog rows can be long.

### Goal-cycle status (optional, read-only)

```bash
python3 $S observe --cycle-status-json path/to/cycle-status.json   # or set cycle_status_json in the config
python3 $S plan .local/fleet-ops/runs/<run> --cycle-status-json path/to/cycle-status.json
python3 $S verify-binding .local/fleet-ops/runs/<run> --cycle-status-json path/to/cycle-status.json
# a dispatch block that carries add_records discovery runs these two first (see "Discovery freshness" below)
python3 $S refresh-cycle-status .local/fleet-ops/runs/<run> --cycle-status-json path/to/cycle-status.json
python3 $S verify-binding .local/fleet-ops/runs/<run> --cycle-status-json path/to/cycle-status.json --discovery <claw>
```

The canonical goal-cycle owner (the culturebotai-claw supervisor) exports each
supervised repository's cycle state as JSON (`kg-microbe-workflows
cycle-status-export`, `schema_version` 1). Fleet-ops reads that file only when
activated explicitly: `--cycle-status-json PATH` on `observe`, `plan` and
`verify-binding`, or `cycle_status_json` in the config (the flag wins).
Without either, observe, plan and recommend behave exactly as before, and the
other goal-cycle config keys below change nothing and raise no warning.

The reader writes nothing. It refuses a symlink at the export file or at its
immediate directory; symlinks higher up the path (such as macOS `/var`) are
followed, so pass a path you control. It reads at most 4 MiB of strict JSON (no
duplicate keys, `NaN` or `Infinity`, containers nested at most 32 deep, so
deeper JSON is a `schema_violation` and never a crash) and pins every key and
closed enum of the producer's schema in `fleet_ops.py` (the producer is not
imported).

- **Envelope, strict.** `schema_version` 1, `export: cycle-status-export`,
  the top-level keys, `exporter`, `network`, `complete`, `runs`,
  `unsupervised_repository_keys`, the producer's `state_revision`
  recomputed over the raw rows, and the top-level `observed_at` (the oldest
  ok row's; when a row's state or observation cannot be read, it only has to be
  no later than every readable ok row). A row that is not an object with a
  valid `repository_key` cannot be attributed to a Mech, so it fails the
  document too.
- **Rows, one by one.** Any other row problem blocks only that row's Mech: an
  unknown enum value, a wrong key set, a non-ok row that carries state
  (`row_invalid`); an `observed_at` or latest tick more than 60 s in the
  future (`row_future`); or a stale row (`row_stale`), which is a row the
  producer marks `status.stale` (its own bound, 15 minutes by default) or one
  whose `observed_at` is older than `thresholds.cycle_status_max_age_hours`
  (default 6).
- **Staleness of the whole document.** The document fails as `stale` only
  when its `exported_at` is older than that bound, or when it has a stale ok
  row and no fresh one (a fresh row is an ok row with no schema, future or
  stale problem). It fails as `future` when `exported_at` or its
  `observed_at` is more than 60 s ahead. One dead runtime among several
  therefore blocks only its own Mechs.
- **Warnings, advisory.** `warnings` must be a list. Its items are counted by
  code (all producer forms, including `requested_key_unsupervised:KEY` and
  the bare `no_rows_selected`) and shown in REPORT.md; an unrecognized item
  is counted under a sanitized code and raises one info finding. No warning
  fails the document or gates anything; gating reads the rows only.

A document-level failure (`missing`, `symlink`, `unreadable`,
`too_large`, `not_json`, `unsupported_schema`, `schema_violation`,
`revision_mismatch`, `stale`, `future`, `setting_invalid`) fails closed:
one critical `user:cycle-status` finding, and cycle-dependent writer routing
is blocked for every gated Mech. No Mech is ever assumed to be at stage 1.

Rows match Mechs by `repository_key`, which equals the Mech name compared
case-insensitively. A Mech in `held_mechs` is held whatever the export says,
then `cycle_excluded_mechs` and, when set, `cycle_gated_mechs` decide which
Mechs are gated. For each gated Mech:

| Canonical state | Effect |
|---|---|
| No row (or `unsupervised_repository_keys`), two rows for one key, a row `not_initialized`, `state_invalid`, `row_invalid`, `row_future` or `row_stale`, `status.phase` `unknown`, or no `stage_key` (stage 0 while the supervisor closes adopted work before stage 1, or a stage outside the pinned plan, such as a legacy cycle needing migration) | `cycle-blocked` lane with no writer, as for a held Mech: no discovery, next-goal, stall, failing-PR, backlog or triage finding; a `user:cycle-status` warning names the reason and what resolves it. Human blockers, usage limits, observation errors, closure-steward review, green drafts and merge decisions stay. |
| Any `stage_key` but `add_records`; Stage 1 first: `open_issue_triage` gets only stage-1 work | Never the `discover` lane (a backlog-derived `discover` becomes `steward`). An idle Mech's finding names the canonical stage and rules out discovery and new record PRs. It goes to the owner that the routing without the export gives the Mech's non-discovery work: its writer claw when that claw may own such work (such as a discovery and cycle supervisor), and for a discovery-only writer the stewardship or cycle claw that triages the Mech's issues without the export (and has its stale drafts unless a closure steward takes them), not the one on the host of the Mech's sessions (#147). Only a Mech that no claw writes without the export gets it from the `steward`-lane claw (#148), so the stage's work always has a claw that may do it. The cap never turns a triage-only issue backlog into resolve work: one that is triage-only in the `discover` lane (`discover_ignores_issue_backlog`) stays triage-only for the same claw. The Mech's stalled or paused goal, stale drafts and watched paths follow the routing without the export (#139): the same claw and action, or, when a discovery-only claw is the Mech's only writer without the export, the same hand-back to it (report, and close obsolete drafts, only). Such a hand-back does not list the Mech under the brief's Triage-only Mechs, whose rule would forbid the stage's work. |
| `add_records` | Discovery as before, but only with applicability `enabled`, valid stage-1 evidence, no closure or supervisor hold, a recognized latest tick, the open-PR limit not reached, the row's oldest observation within the discovery bound (30 min by default), and a configured refresh command (see "Discovery freshness" below). A legacy (ledger `schema_version` 1) row has applicability `unknown`, so it never gets discovery. |
| Stage-1 evidence at `add_records`: `stage1_budget_state` other than `consumed`, `unused` or `not_applicable_parent_version` (so `no_verified_closure` or `invalid`), or a stage-1 issue or PR inventory `invalid` or `pending_freshness` | No discovery, and a `user:cycle-status` warning: the cycle reached `add_records` without a verified, budgeted stage-1 closure. An `absent` inventory past stage 1 is accepted, since the producer reads only the current cycle's archive. |
| A closure obligation of the predecessor's verified closure (`closure_obligations.goal` set, its stage 0..7, 0 being the closure of adopted work) still `pending` or `unknown`; or, before the first verified closure (`goal` null), a step that is `unknown` or `pending` with a reason (such as `durability_alert`) | Holds the goal: no discovery, new goal or new PR, while the current stage's own work continues. Failing-PR and stale-draft findings switch to report and close actions; only a failing PR that closes a held obligation may still be fixed, no draft is advanced, and no PR is split or opened. The issue backlog is triage-only, and a stalled or paused goal or a large watched path is reported only (no repair, resume, archive or input to the Mech's sessions). An idle Mech whose only writer without the export is a discovery-only claw is handed back to that claw: the stewardship or cycle claw that gets its finding (the one that triages the Mech's issues without the export, #147) reports the held obligations and stage state for it or the user, finishes, continues or starts no goal, pushes nothing, deletes no branch or worktree, and keeps the Mech on its brief's Triage-only Mechs list. Any other idle Mech's stage action goes to the owner its idle finding has without the export (its writer claw, or `user:unassigned-mech` when it has none), and its stalled or paused goal, stale drafts and watched paths keep their owner without the export too (#145). A hold from a verified predecessor closure also raises a `user:cycle-status` warning. Before the first verified closure the export lists the current goal's own steps as plain `pending`: they are that goal's work, reported as "current goal not yet closed" but not a hold, since otherwise the PR that closes the goal could never start. |
| `status.held`, the supervisor's own hold (`held_phase`, `stop_requested` and the other `hold_reasons`) | As a closure hold, with an info finding naming `hold_reasons`. The Mech's failing-PR and stale-draft findings switch to report and close actions only: no fix, advance (undraft), split or new PR until the hold is resolved. Its issue backlog is triage-only (label, deduplicate, close obsolete issues; no resolution, record edit or PR), whichever claw owns it, a stalled or paused goal or a large watched path is reported only, and an idle Mech is handed back or keeps its owner without the export as under a closure hold, at any stage. |
| `status.latest_tick` with phase or blocker `unknown` | Fails closed as a hold: no discovery, new goal or PR, and a `user:cycle-status` warning. Failing-PR, stale-draft, issue-backlog, stalled or paused goal, idle and watched-path findings are restricted as under a supervisor hold. |
| `open_pr_limit` | Compared with the live backlog's open non-draft PR count (`issues.json`; the export's own count is frozen at stage 1). At or above the limit, no new-PR work, a warning for the Mech's stewardship side, report-and-close-only failing-PR and stale-draft actions, a triage-only issue backlog, report-only stalled or paused goals and watched paths, and the idle routing of a closure hold. An unobservable count, or a null limit from `invalid_frozen_scope`, fails closed the same way; a cycle that defines no limit (`not_applicable_parent_version`) is not limited. |

`status.blocker_code` is shown in REPORT.md for information only; the
supervisor's hold is `status.held` with its `hold_reasons`.

Observe saves `cycle_status.json` in the run: the per-Mech gates, the export's
`state_revision`, the warning counts and the `config_fingerprint` (SHA-256 of
the canonical JSON of the loaded config). REPORT.md gains a `## Goal cycle
status` section with each Mech's stage key, status, mandatory flag, open-PR
limit, held obligations and routing. Observe writes `cycle_binding.json` last:
the view's `state_revision` and `config_fingerprint` and the SHA-256 of
`cycle_status.json` and of `findings.json`, binding the findings to the view
they were computed from. It first removes both files from a reused `--out`, so
a run observed again without an export is unbound.

Plan checks the run's binding before writing anything and exits 2 when it no
longer holds: the `config_fingerprint` changed; the export's
`state_revision` changed; a Mech's gate rebuilt from the current export
differs from the bound one (a row went stale against the clock without changing
its state, so the revision alone cannot show it); the export became unusable,
or became usable after an unusable observation; or a bound run is planned
without an export (or an unbound run with one). One case still plans: when the
export was unusable at observe and is unusable now **with the same error
code**, observe's findings already block every gated Mech's cycle-dependent
work, and the rest of the plan (human blockers, merges, maintenance, excluded
or ungated Mechs) does not depend on the export. DISPATCH.md then says so.

Plan and verify-binding also refuse findings that were not computed from the
bound view: `cycle_status.json` without `cycle_binding.json` or the reverse,
or a binding whose revision, fingerprint or digests differ from the run's files
(an edited `findings.json`, or a view left behind by an older observe).

A refused plan invalidates an earlier plan of the same run: it writes
`plan/STALE` (never creating `plan/` for a run that has none), and the next
successful plan removes it. In a bound run's DISPATCH.md, every command block is
one command list:

```bash
python3 .../fleet_ops.py --config CONFIG verify-binding RUN && {
  ...dispatch commands...
}
```

(plus `--cycle-status-json` when plan was given the flag). Pasted whole, its
dispatch commands run only if the check exits 0, and the block exits 2 when it
fails. The check is read-only and exits 2 when `plan/STALE` exists, when
`plan/summary.json` was written for another binding or from other findings (it
records the SHA-256 of `findings.json`, so a later observe invalidates it), when
the plan is bound but the run no longer is, or when the binding check above
fails. Briefs state the bound revision and each listed Mech's canonical stage
key. `recommend` reuses the run's `cycle_status.json`.

#### Discovery freshness and the refresh command

`add_records` discovery has its own, tighter bound, checked whenever
fleet-ops reads the export: at observe, at plan and in each discovery
dispatch. It is `thresholds.cycle_status_discovery_max_age_minutes` (default
30), and it applies to a row's **oldest observation**:

- the row's `observed_at`, the supervisor's last observation of the
  repository (the ledger's `last_observed_at`);
- `status.latest_tick.observed_at`, which the producer may report older than
  the row in the middle of a sweep;
- each closure obligation's `observed_at` (a session-durability observation).

These are exactly the keys `state_revision` leaves out: the times that age
while the state stays the same. `exported_at` is not used, because every
export rewrites it without observing anything. Event times (`evidence_at`,
`frozen_at`, `started_at`, `ended_at`) are not used either: they record when
something happened, not when it was last seen.

A Mech whose evidence is older keeps its stage and all its other work, which
stay under `cycle_status_max_age_hours`; only discovery pauses. Its routing
says "cycle evidence older than the N-min discovery bound", a
`user:cycle-status` warning names its oldest observation, and its idle action
rules out discovery until the export is refreshed and observe and plan re-run.

`cycle_status_refresh_command` is the argv that regenerates the export at
the path fleet-ops reads (`cycle_status_json`, or the `--cycle-status-json`
path given to plan). For example, the producer with `--output`:
`["kg-microbe-workflows", "cycle-status-export", "--runtime",
"path/to/runtime", "--max-age-seconds", "1800", "--output",
"cycle-status.json"]`. It is a list of strings, run without a shell, in the
config file's directory, with no input, for at most 300 s. Without a usable
one, no Mech gets discovery (routing "no valid cycle_status_refresh_command")
and a `user:config` warning asks for it; every other finding and block is
unchanged.

**The producer's own bound.** The producer marks a row `status.stale` when
its observation is older than its `--max-age-seconds` (900 s by default).
`status.stale` is inside the hashed row, so the flip changes
`state_revision`, and fleet-ops treats a row the producer marks stale as
`row_stale`, which blocks that Mech. The producer's `--max-age-seconds`, in
`cycle_status_refresh_command` **and** in whatever writes the export that
observe reads, must therefore be at least the discovery bound (1800 s for the
default 30 min); otherwise the effective bound is the producer's 900 s, both
for discovery and for the Mech's other work. The 6 h
`cycle_status_max_age_hours` bound governs non-discovery work only up to the
producer's bound.

Findings that carry discovery work for a gated Mech have `cycle_discovery` in
their evidence: an idle Mech's discovery (or its next goal at `add_records`)
and an absent Mech ready for discovery. The dispatch block of a claw with such
a finding is:

```bash
python3 .../fleet_ops.py --config CONFIG refresh-cycle-status RUN &&
python3 .../fleet_ops.py --config CONFIG verify-binding RUN --discovery CLAW && {
  ...dispatch commands...
}
```

- **`refresh-cycle-status`** runs nothing unless the run is bound, its plan
  is not stale, and the config is the one observe bound, so it runs exactly
  the command plan saw. It exits 2 unless the command exits 0, 2 or 3 (the
  producer's codes for an export it wrote: ok, partial, with warnings) and the
  export path then holds a regular file replaced or rewritten since the command
  started. It writes nothing in the run.
- **`verify-binding --discovery CLAW`** makes every check of the plain
  verify-binding. The refreshed export must therefore keep the bound
  `state_revision`. `observed_at` is excluded from it, but `status.stale` is
  not: an unchanged state keeps the revision only while no row crossed the
  producer's `--max-age-seconds` since observe (see above). A changed state
  means re-run observe, then plan. In addition, each of CLAW's discovery Mechs
  must still get discovery from the export read at that moment. It refuses a
  claw that has no discovery work.
- **Plain verify-binding and plan** compare gates without the discovery
  bound, so a block without discovery is not refused for discovery evidence
  older than 30 min. It still verifies the export on disk, which the first
  discovery block's refresh replaces: if any row crossed the producer's bound
  since observe, or anything else changed, every block run after that refresh
  refuses, plain or discovery.
- **Order.** Plan therefore emits every discovery block after all plain
  blocks, and the DISPATCH.md header says so: run the plain blocks first.
- **Plan** still checks the bound. If a claw's discovery Mechs' evidence is
  older at plan, that claw gets no command block, only a **Withheld** note
  (refresh the export, then re-run observe and plan); the other blocks are
  planned as usual. The withheld claw's brief and goal are still written, so a
  re-plan overwrites an earlier sendable pair, but both start with
  "WITHHELD, do not send", and the goal carries no instructions. When nothing
  else needs the user, DECISIONS.md says "No other user decisions in this
  run" and names the refresh-and-replan step, never "No user decisions
  required".
- A claw's block is refreshed, checked or withheld as a whole, including any
  findings in it that are not discovery.

`cycle_excluded_mechs` keeps named Mechs, such as a pinned specialist outside
the goal cycle, out of gating: they route as without an export, also when the
export is unusable, and are reported as `excluded (config)`. If the export
still has a row for an excluded Mech, a `user:config` warning says so (naming
a supervisor hold that is then ignored). A Mech both held and excluded is
reported as `held (config)`.

`cycle_gated_mechs` is the canary mechanism. When it lists Mech names, only
those Mechs are gated by the export; every other Mech routes exactly as
without an export, with no missing-row warning, also when the export is
unusable. When it is absent or `null`, every Mech is gated. A value that
cannot narrow gating safely (`[]`, a `*` entry, or anything but a list or
string) gates every Mech and raises a warning. A one-Mech canary therefore
sets `cycle_gated_mechs: ["SampleMech"]` and nothing else, then removes the key
when the canary has passed.

Obligation states read from the export use the canonical names (`verified`,
`pending`, `unknown`, `not_required`, each with a reason). Role briefs, which
do not read the export, keep XMechBay's own `pending`, `unverified_offline`
and `verified`: `unverified_offline` is canonical `unknown` with reason
`host_unobserved`, the other two keep their names, and `not_required` has no
XMechBay counterpart.

## 2. Decide who owns each finding

| Owner | Gets | Examples |
|---|---|---|
| **user** | Decisions only the user can make | merges, all three human-blocker classes across any role (`keystroke` TUI prompts including `subagent-approval` and the `agy_work_fixable` subset fixable via `agy-work -c`; `agent_message` end-of-turn plain-text questions/approvals; `pasted_prompt` / unsent composer drafts not running), usage limits, supervisor (`claw`/`mechbay`) or non-Mech stalls, starting a missing claw, dormant Mechs |
| **claw** (role-routed or explicit owner) | Mech work, read-only closure review, or host-local hygiene | `discovery_supervisor`: bounded discovery/add-record work in `discover` lane; `stewardship_supervisor`: stalls, pauses, failing PRs, PR/issue backlog batching in `steward` lane; `infrastructure_supervisor`: systemic CI cohorts (`infra` lane) and pinned bootstrap Mechs (`pinned` lane); `closure_steward`: read-only diff review of unapproved green PRs and stale-draft triage; `fleet_maintainer`: reachable same-host session/storage hygiene |
| **XMechBay maintenance** | Coordinator-owned observability, cross-host hygiene, unreachable hosts, and unmaintained hosts | unreachable hosts (`reachable: false`), failed resource probes, Coordinator GitHub query failures, cross-host duplicate-loop hygiene, and host observability/resource/durability/hygiene findings on hosts without a live `fleet_maintainer` claw |

A Mech's primary writer claw is resolved in this order:
1. `held_mechs` (`held` lane): suppresses ordinary writer and backlog delegation while preserving human-blocker and observation-error findings;
2. `mech_owner` in the config (must reference a supervisor/writer claw; `pinned` lane);
3. a single supervisor/writer claw whose `mechs` list explicitly names the Mech (`pinned` lane; ambiguous multi-claw claims are rejected and flagged in `config_findings`). A pinned claw gets the Mech's work in every lane, including failing-PR and CI repair, unless it is discovery-only (below); a `mech_owner` entry or pinned `mechs` on a discovery-only claw is flagged as a configuration warning;
4. when any claw declares `roles` (see [`docs/claw-roles.md`](../../../docs/claw-roles.md)),
   the Mech's observed backlog lane (preferring explicit `cohort_mechs` before catch-all `["*"]`, rejecting ambiguous explicit overlap, and preferring live matching role claws before offline fallbacks):
   - `infra` (`>= pr_ci_cohort_min` and `>= pr_ci_cohort_ratio` failing PRs) -> an `infrastructure_supervisor` whose `cohort_mechs` names the Mech, else an infra catch-all: one whose scope is `*` (`mechs: ["*"]`, or `mechs` omitted on a claw that also holds a cycle, discovery or stewardship role), whatever `accept_infra_cohorts` says, or one that accepts infra cohorts (`accept_infra_cohorts: true`, or, with that field omitted, no `cohort_mechs` and omitted or non-empty `mechs`); two catch-alls on one host leave the Mech unassigned; falls back to `stewardship_supervisor` / `cycle_supervisor`;
   - `steward` (`open_prs >= pr_backlog_warn`, any failing check, `open_prs > len(prs)`, or `open_issues >= issue_steward_warn` unless `discover_ignores_issue_backlog` is true) -> `stewardship_supervisor` (or `cycle_supervisor`; also owns the `open_issue_triage`, `causal_graphs`, `protein_examples`, `record_review` and `resolve_review_findings` stages);
   - `discover` (healthy queue below those thresholds with all open PRs observed) -> `discovery_supervisor` (the `add_records` stage only, net-new records; same-host claws may share a supervisor role only when each sets explicit, non-wildcard, pairwise-disjoint `cohort_mechs` and no pinned `mechs`, since plain `mechs` lists pin a Mech in every lane) or `cycle_supervisor`;
   - `unknown` (`--no-issues` or query error) -> `stewardship_supervisor` / `cycle_supervisor` (never triggers blind discovery);
5. otherwise a catch-all supervisor claw (`"mechs": ["*"]`) on the host running
   the Mech's busiest loop.

With an active goal-cycle status export (section 1), a Mech whose canonical
state is unusable gets no writer at all (`cycle-blocked` lane, after
`held_mechs`), and the `discover` lane applies only while its canonical stage
is `add_records` and discovery is allowed; otherwise a backlog-derived
`discover` lane becomes `steward`. The cap moves the lane only. Whether an
issue backlog is resolved or only triaged, and by which claw, follows the
routing without the export, so a triage-only backlog stays triage-only; a gate
that forbids new work makes it triage-only for any owner. Briefs list such
backlogs as goal-cycle triage-only issue backlogs. Under such a gate the Mech's
stale-draft, stalled or paused goal and watched-path findings are report-only
too, and an idle Mech whose only writer without the export is a discovery-only
claw is handed back to it: the claw that gets the finding reports the held
obligations and stage state and finishes, continues or starts nothing, and its
brief keeps the Mech under "Triage-only Mechs". With an active export, no claw
gets wider work than without it under any gate that forbids new work.

The export never gives these findings of a gated Mech to another claw than the
routing without it would (#145, #139). Under every gate, the Mech's stalled or
paused goal, stale drafts (unless a closure steward takes them) and watched
paths take their owner from the routing without the export (`without_cycle`),
with the restricted action under a gate that forbids new work. Under the cap
alone (no such gate) they take their action from it as well: the same action,
or, when a discovery-only claw is the Mech's only writer without the export,
the hand-back to it. Such a hand-back keeps the capped lane as `mode`, adds
`lane_without_cycle` and `writer_claw`, and does not list the Mech under
"Triage-only Mechs", whose rule would forbid the stage's work. An idle Mech's
stage action, and under a gate that forbids new work the hand-back above, goes
to the owner that the routing without the export gives the Mech's
non-discovery work: its writer claw when that claw may own such work, and for a
discovery-only writer the stewardship or cycle claw that triages the Mech's
issues without the export and has its stale drafts unless a closure steward
takes them (`stewardship_claw_for_mech`). That claw is chosen without the
capped `steward` lane's preference for the host of the Mech's sessions, so one
stewardship claw per host never splits a Mech's work between two claws (#147).
Under such a gate a Mech that no claw writes without the export goes to
`user:unassigned-mech`, as its idle finding does without the export. The one
exception: under the cap alone, when no claw writes the Mech without the
export, the stage action goes to the `steward`-lane claw, because Stage 1 must
have a claw (#148). A cycle-blocked Mech keeps no writer either
way. The open-PR limit warning, which only the export raises, and REPORT.md's
Responsible-claw column follow the capped `steward` lane (#149).

**Repair and maintenance never go to a discovery-only claw.** That order picks
the Mech's primary writer claw, and each Mech finding takes it as its owner,
with one exception. Of a Mech's findings, a discovery-only claw (one whose only
supervisor role is `discovery_supervisor`, even with `closure_steward` or
`fleet_maintainer` added) owns only discovery findings: bounded source discovery
and `add_records` for a Mech whose lane is `discover` (an idle Mech, or one
with no session that is ready for discovery). Every other Mech finding repairs
or maintains existing PRs or records: failing checks and CI-failure cohorts, stale drafts, PR and issue
backlogs, stalled or paused goals, an idle Mech outside the `discover` lane,
and watched-path retention. When the primary writer is discovery-only, whether
through `mech_owner`, pinned `mechs`, `cohort_mechs` or a catch-all, such a
finding goes to the Mech's `stewardship_supervisor` claw, then its
`cycle_supervisor` claw (explicit scope before catch-all, live before offline;
an `infra`-lane Mech uses the same two roles), and otherwise to
`user:unassigned-mech`. In the `discover` lane the discovery claw stays the
Mech's only writer, so the claw that receives its re-routed stale-draft, stall,
paused-goal or watched-path findings works without writing to the repository:
it closes obsolete drafts with a reason, reports (a large watched path too,
rather than asking the writer's session for a retention inventory), and hands
salvageable work back, never advancing or pushing to another session's branch,
and its brief lists the Mech as triage-only. Closure
findings never go to a discovery-only claw
either, even one holding `closure_steward`; `config_findings` flags that
combination. Discovery findings are issued only in the `discover` lane, so a
discovery-only claw named by `mech_owner` or pinned `mechs` gets no findings
for that Mech, and the report's Responsible-claw column names the claw that
does. Host-local hygiene is unchanged: a claw that also holds `fleet_maintainer`
still gets its host's hygiene findings, including a watched path that falls
back to the host's maintenance owner.

Briefs and docs name goal-cycle stages by key only (`open_issue_triage`,
`add_records`, `causal_graphs`, `protein_examples`, `record_review`,
`resolve_review_findings`, `infrastructure`); stage numbers differ between
goal-cycle versions. `INFRA_TASKS.md` is the infrastructure stage's notebook,
not a stage key.

An explicit `"mechs": []`, a `cohort_mechs` claw outside its matching lane, or a
claw holding only `closure_steward` / `fleet_maintainer` never acts as a
catch-all primary Mech owner. When a live `closure_steward` claw (not a
discovery-only one) is configured,
`user:merges` keeps merge authority while `closure_steward` receives read-only
diff-review findings for unapproved green PRs, pre-undraft classification
findings for green draft PRs (`mergeable == "MERGEABLE"` and `checks == "SUCCESS"`,
excluding intentional WIP drafts; falling back to `user:merges` when no live
`closure_steward` is in scope), and stale-draft triage. Undraft authority stays
separate from merge authority. Closure briefs carry the canonical
`closure_policy`: its nine steps by key, in order, with none skipped; an
independent re-review of the new head after fixes (`rereview_after_fixes`),
which is the head `--match-head-commit` pins; and per-PR evidence fields.
They also state `blocked_closure_holds_goal` as the culturebotai-claw
`mech-goal-cycle` 2.1.0 template defines it, under `pr_maintenance_policy`: a
PR marked `blocked`, a blocked shared-check fix, or more open non-draft PRs
than the open-PR limit holds the goal. The 1.0.0 and 2.0.0 templates lack the
flag, so it applies only where the deployment's cycle sets it. Briefs add one
XMechBay closure rule, which is not part of the flag's definition: a
remote-branch or writer-host local-cleanup obligation still `pending` or
`unverified_offline` also holds the goal open. These obligation-state names
are XMechBay's own and stay in role briefs; anything read from the canonical
cycle-status export uses its names instead (mapping in section 1). A
closure steward whose config sets `merge_authority: "after_per_pr_review"` gets
brief and goal text that let it merge non-draft Mech-repository PRs after its
own review of the exact head with green checks; every other claw keeps the
no-merge rule. With `discover_ignores_issue_backlog`, a Mech whose only backlog
is open issues stays in the `discover` lane. Its issue finding goes to a live
stewardship claw, else a live cycle supervisor (then offline ones), as
triage-only work with no record edits or PRs; when a discovery-only claw is the
Mech's writer, the triage claw's brief also lists the Mech as triage-only, so
the discovery claw remains the only writer. When the triage claw is itself the
Mech's writer (a claw that is not discovery-only, such as a cycle supervisor),
it gets a writer finding instead: triage and resolve the issues, without
pausing discovery. With no such claw in scope, the finding goes to the user as a configuration warning, never to
the discovery claw. `merge_authority` is rejected on a claw that also holds a
supervisor (writer) role, and green PRs in `infra_repos` repositories always
stay with `user:merges`. With a valid grant, the Mech's green-PR finding goes to
that closure claw instead of `user:merges`.

**Green-draft dedup needs reviewed-heads input.** Fleet-ops skips an
already-reviewed green draft only when the backlog data it analyzes (`issues.json`,
for example supplied with `observe --issues-json`) says so. It reads three
optional keys: `reviewed_draft_heads` on a Mech's entry (a list of head SHAs),
and `reviewed_head_sha` (skipped when it equals the PR's `head_sha`) and
`intentional_wip: true` on a PR row. `collect_issues` sets only `head_sha`
(from the head commit's `oid`, omitted when GitHub returns none) and never
these three keys, and nothing in fleet-ops writes them. Without them, an
unchanged green draft is offered for classification again on every run.

## 3. Plan

```bash
python3 $S plan .local/fleet-ops/runs/<run>
```

This writes `plan/briefs/<claw>.md` (the claw's findings with evidence and the
standing rules), `plan/goals/<claw>.txt` (under 1000 characters, pointing at the
brief), `plan/DECISIONS.md` (ordered into high-leverage human action buckets:
pasted/unsent prompts not running -> `agy-work -c` approval stalls -> interactive
TUI keystrokes -> plain-text agent messages awaiting reply -> supervisor/claw
stalls -> merges & fleet scope, plus prepared claw brief readiness),
`plan/MAINTENANCE.md` and `plan/DISPATCH.md` with the exact copy and paste
commands. It sends nothing. A run observed with a goal-cycle status export is
planned only while its binding still holds (section 1); otherwise plan exits 2,
writes no new plan and marks an earlier one `plan/STALE`. Each command block
of such a run starts with a read-only `verify-binding` line: run it first and
continue only if it exits 0. A block that carries `add_records` discovery
starts with `refresh-cycle-status` and then `verify-binding --discovery CLAW`
(section 1).

## 3b. Interpret, recommend, and draft systemic issues (read-only)

When interpreting a fleet status or `fleet-ops` run to draw root-cause
infrastructure, supervision, workflow and capacity conclusions — and to prepare
non-duplicate GitHub issues — run `recommend`:

```bash
python3 $S recommend .local/fleet-ops/runs/<run>
# override infrastructure target repositories (xmechbay or claw):
python3 $S recommend .local/fleet-ops/runs/<run> --infra-repo xmechbay=example-org/XMechBay --infra-repo claw=example-org/claw
# offline / deterministic open-issue reconciliation (--open-issues-json and --no-github are mutually exclusive):
python3 $S recommend .local/fleet-ops/runs/<run> --open-issues-json path/to/open-issues.json
python3 $S recommend .local/fleet-ops/runs/<run> --no-github
```

`recommend` recomputes findings under the active `--config` thresholds and
aggregates per-host observability (`tmux_probe_failed`, detached `P*` session
clusters, `agent_discovery_partial`, missing/stale/degraded `port-watch`
health), claw and permission supervision readiness (composer drafts, awaiting
user replies, plain-`agy` approval stalls fixable via `agy-work` /
`R-AGY-WORK-PERMISSIONS`, multi-claw role routing, missing claws, manifest vs
`CANONICAL_MECHS` drift), workflow bottlenecks (mass CI check-failure cohorts
such as >=50% failing PRs in one repository, >100-PR GraphQL truncation,
multi-Mech publication stalls), and host capacity/durability (swap saturation +
multi-host duplicate loops + session sprawl, Codex rollout growth, low free-disk
headroom, `tmp-state` guard state, Claude 30-day transcript deletion).

It queries paginated open issues read-only across `infra_repos`
(`CultureBotAI/XMechBay`, `CultureBotAI/culturebotai-claw`) and any Mech
repository with a systemic CI cohort, then writes atomic mode-`0600` files under
`<run>/recommendations/`:

- `RECOMMENDATIONS.md`: prioritized (`P0`–`P2`) causal conclusions, concrete
  recommendations, local evidence, and `tracked` links to existing open issues.
- `ISSUE_DRAFTS.md`: public-safe GitHub issue drafts (omitting hostnames, local
  paths, private IPs, emails, tokens, and `@`-mentions) for untracked systemic
  gaps (`new_issue`), or marked `unverified_offline` / `lookup_failed` when
  GitHub was not queried or reconciliation was incomplete.
- `recommendations.json`: structured summary and full recommendation objects.
- `open_issues_snapshot.json`: cached open-issue index written when live GitHub
  reconciliation (`source_mode == "github"`) runs.

**Never call `gh issue create` automatically.** Show the user the exact target
repository, title and body for each proposed new issue and proceed only after
explicit yes/no approval in the current conversation.

## 4. Dispatch (needs the user's approval for the batch)

1. Present `DECISIONS.md` and the per-claw finding counts; get approval to
   dispatch, naming the claws.
2. Confirm each target. `DISPATCH.md` lists the live claw candidates and
   resolves one only when it is unambiguous and controllable:
   - more than one matching claw session on the host, or a `target_hint` that
     does not match exactly one candidate, leaves it unresolved. Set
     `target_hint` (a terminal id such as `10` or `T10/1`, a tty, or a tmux
     session/window selector such as `claw-primary:steward`) or per-claw
     `tmux_session` only after reading the screens and confirming which claw
     owns the Mechs;
   - a claw session with an unsent composer draft or pasted prompt not running
     (`human_block_kind: "draft"` / `"pasted_prompt"`), a human prompt
     (`APPROVAL`, `QUESTION`, `SIGN-IN`, `TRUST-PROMPT`, `UPDATE-PROMPT`, or
     `subagent-approval`), an end-of-turn agent message awaiting user reply
     (`human_block_kind: "agent_message"`), or `Goal hit usage limits` is left
     unresolved so pasting never merges a goal into unsent text or a blocked
     session;
   - a Terminal claw must be tab 1, and the plan's first command lists the
     window so you can check that its selected tab has the claw's tty, because
     `mac-term.sh paste` types into the selected tab;
   - a claw inside a tmux session other than its configured controller-owned
     session (`claws.<key>.tmux_session`, falling back to
     `hosts.<key>.tmux_session`, then `controller_tmux_session`, default
     `fleet`), or without a `tmux_window` name, is left unresolved; the plan
     never retargets `XMECHBAY_TMUX_SESSION` to an unconfigured session.
   All paths in `DISPATCH.md` are absolute, so it runs from any directory.
   In a run bound to a goal-cycle export, every block's first line is the
   read-only `verify-binding` check: run it immediately before the rest of
   that block and continue only if it exits 0. Exit 2 means the plan is stale
   or its binding moved; re-run observe, then plan. A block that carries
   `add_records` discovery first runs `refresh-cycle-status` (it regenerates
   the export) and checks with `verify-binding --discovery CLAW`; paste the
   block whole, so a failed step stops it.
3. **Canary one claw**: copy its brief to the claw's host, read the screen,
   paste the goal with `mac-term.sh paste` (Terminal) or `tmux-paste` (tmux),
   read the screen again, and confirm the claw started on the brief.
4. Only then send the remaining claws, one at a time with the same checks.
5. Record what was sent where in the private run directory.

Never type into a screen that shows a prompt, never resume goals in bulk
(resumes spend usage), and never send a Mech session input directly: the claw
owns its Mechs. The guarded helpers refuse unreadable or prompting screens.

## 5. Follow up

Read each claw's `report.md`/`summary.json` (named in its brief), act on the
user decisions, run maintenance with the matching skills (`safe-delete`,
`fleet-repo-crud-cleanup`, `disk-usage-report`, the tmp-state guard installer),
and run `observe` again to confirm the findings moved. For every systemic cause
the run exposes, link the open issue that already tracks it. `recommend` marks a
cause `tracked` when an issue title matches its keywords, so confirm the matched
issue covers the observed cause before linking it; otherwise draft one for the
right repository, checking open issues first when the lookup was incomplete
(`unverified_offline`, `lookup_failed`). File a new issue only after the user's
yes, as section 3b requires for `gh issue create`.

## Configuration

Copy [`examples/fleet-ops.json`](../../../examples/fleet-ops.json) to the
ignored `.local/fleet-ops.json` (or set `XMECHBAY_FLEET_OPS_CONFIG`):

- `fleet_status_config`: the `fleet-session-status` host config, relative to
  this file (hosts, SSH destinations, Python paths).
- `fleet_manifest`: path to the claw fleet manifest (`mechs:` with
  `display_name` and `github`), `repos` for additions or overrides.
- `hosts.<key>.watch`: extra directories to size on that host, such as a
  campaign's `.temp`. A watched path whose name contains a Mech is routed to
  the claw that owns that Mech's repair and maintenance findings (a stewardship
  or cycle supervisor claw in place of a discovery-only one) when it runs on the
  same host, or otherwise to the host's maintenance owner (a live
  `fleet_maintainer` claw on that host, else XMechBay).
- `claws.<key>`: `host`, `label`, `repo` (the claw checkout's basename),
  `mechs` (explicit Mech names for pinned ownership, `["*"]` for catch-all
  supervisors, or `[]` for non-catch-all / cohort-scoped claws), optional
  `cohort_mechs` (explicit non-wildcard Mech names for lane-scoped role
  routing without creating a `pinned`-lane bypass; the only way same-host
  claws may share a supervisor role. `config_findings` flags `cohort_mechs: []`
  as a no-op scope, and a cohort entry that another claw's `mechs` pins, that
  `mech_owner` assigns, or that is held, since such an entry never routes; when
  the pin or `mech_owner` names a discovery-only claw and the re-route could
  pick the cohort claw (a stewardship or cycle claw, for a Mech that is not held
  and that no two claws claim explicitly in one of those roles), the warning
  says instead that the entry may still receive the Mech's re-routed repair and
  maintenance findings, which any live claw ahead of it takes first),
  optional `roles` (`discovery_supervisor`,
  `stewardship_supervisor`, `infrastructure_supervisor`, `closure_steward`,
  `fleet_maintainer`, `cycle_supervisor`), optional `accept_infra_cohorts`
  (boolean controlling whether an `infrastructure_supervisor` receives systemic
  `infra` cohorts of Mechs outside its scope; when omitted, a claw with
  `cohort_mechs` does not; a claw whose scope is `*` is an infra catch-all
  whatever this field says), optional `closure_mechs` (Mech scope override when a claw
  combines a supervisor role with `closure_steward`), optional `merge_authority`
  (only `"after_per_pr_review"`, only on a `closure_steward` claw; the owner's
  explicit grant, recorded in private config), `brief_dir` on that host,
  optional `target_hint`, and optional `tmux_session` (when one host runs
  multiple controller-owned tmux sessions).
- `held_mechs`: optional list of explicit Mech names isolated from ordinary
  fleet writer/backlog delegation while preserving human-blocker and
  observation-error findings. Names match case-insensitively; a lone string is
  held as a one-item list (with a warning); a name that matches no observed or
  configured Mech is flagged, because the intended Mech is then not held.
- `cycle_status_json`: optional path (relative to this file) to the canonical
  goal-cycle status export (section 1); `null` or absent leaves fleet-ops
  unchanged, `--cycle-status-json` overrides it, and any value other than a
  non-empty path string fails closed (`setting_invalid`).
- `cycle_excluded_mechs`: optional list of explicit Mech names kept outside
  goal-cycle gating (for example a pinned specialist) and reported as
  `excluded (config)`. Names match case-insensitively; a lone string is
  excluded as a one-item list (with a warning); `*`, empty names and non-list
  values are flagged (a non-list excludes nothing); a name that matches no
  observed or configured Mech is flagged, because that Mech stays gated.
- `cycle_gated_mechs`: optional list of explicit Mech names, the only Mechs an
  active export gates (the canary mechanism; section 1). `null` or absent
  gates every Mech. Names match case-insensitively; a lone string is gated as
  a one-item list (with a warning); `[]`, a `*` entry or a non-list value
  gates every Mech (with a warning); empty or non-string entries are flagged
  and skipped; a name that matches no observed or configured Mech is flagged,
  because that Mech is then not gated.
- `cycle_status_refresh_command`: optional argv list (no shell; run in this
  file's directory) that regenerates the export at the path fleet-ops reads.
  Every dispatch block that carries `add_records` discovery runs it first
  (section 1). With an active export, `null` or absent means that no Mech gets
  discovery work, with a warning. So does any value that is not a non-empty
  list of non-empty strings without control characters.
- The goal-cycle keys (`cycle_excluded_mechs`, `cycle_gated_mechs`,
  `cycle_status_refresh_command`, `thresholds.cycle_status_max_age_hours`,
  `thresholds.cycle_status_discovery_max_age_minutes`) are validated, and
  their warnings raised, only while an export is active. The discovery bound
  must be a positive number of minutes no larger than the non-discovery bound;
  otherwise the smaller of 30 minutes and that bound applies.
- `mech_owner`: explicit Mech-to-claw ownership overrides.
- `hosts.<key>.tmux_session`: default controller-owned tmux session on that host.
- `infra_repos`: map of infrastructure repositories (`xmechbay`, `claw`) checked
  and targeted by `recommend` (defaults to `CultureBotAI/XMechBay` and
  `CultureBotAI/culturebotai-claw`; overridable via `--infra-repo KEY=OWNER/REPO`).
- `thresholds`: override any default in `DEFAULT_THRESHOLDS` (`disk_critical_gib`,
  `disk_warn_gib`, `swap_warn_ratio`, `swap_warn_min_gib`, `tmp_root_warn_gib`,
  `watch_warn_gib`, `codex_sessions_warn_gib`, `guard_stale_hours`,
  `idle_sessions_warn`, `non_working_sessions_warn`, `blind_sessions_warn`,
  `achieved_goal_age_hours`, `pr_stale_days`, `pr_backlog_warn`,
  `issue_steward_warn`, `discover_ignores_issue_backlog`, `pr_ci_cohort_min`,
  `pr_ci_cohort_ratio`, `cycle_status_max_age_hours`,
  `cycle_status_discovery_max_age_minutes`).

Keep the real config, runs, briefs and dispatch records under `.local/`; they
hold hostnames and paths. Only synthetic examples belong in Git.

## Migration notes

These changes affect existing configurations without any config edit:

- **Duplicate pinned Mechs route nowhere.** Two writer claws whose `mechs` lists
  name the same Mech (with no `mech_owner` entry) used to route it to the live
  claw or the one on its busiest loop's host. Now the claim is ambiguous: every
  writer finding for that Mech goes to `user:unassigned-mech`, the report row
  reads `pinned | … | unassigned`, and `config_findings` warns that pinned
  ownership is claimed by multiple claws. To keep a single owner, add a
  `mech_owner` entry naming it, or list the Mech in only one claw's `mechs`.
  A `mech_owner` entry that names an unknown or non-writer claw does not settle
  the claim: the Mech still goes to `user:unassigned-mech`, and the
  duplicate-pinned warning does not fire, because any `mech_owner` entry for the
  Mech suppresses it; only the `mech_owner` warning (and, when the pinning
  claws share a supervisor role, the role overlap warning below) flags the
  problem. Point `mech_owner` at a writer claw.
- **Overlapping supervisor scopes warn even when `mech_owner` settles them.** A
  new warning, "role R assigns M to multiple claws", fires whenever two claws
  that share a supervisor role both name M in explicit `mechs` or
  `cohort_mechs`, on the same host or not. A `mech_owner` entry settles who owns
  M and suppresses only the duplicate-pinned warning, not this one. Keep
  explicit scopes disjoint across claws that share a role.
- **Green-draft findings appear on every run.** Any configuration, with or
  without `roles`, now gets a "green draft PRs awaiting pre-undraft
  classification" finding for each Mech with green drafts, owned by the closure steward in scope or
  else `user:merges`. A stale green draft appears in both the stale-draft and
  the green-draft finding. No setting turns this off; drafts titled as WIP
  (`WIP`, `DNM`, `do not merge`) are skipped, and reviewed-heads input (above)
  skips heads already reviewed.
- **Repair and maintenance findings leave discovery-only claws.** A claw whose
  only supervisor role is `discovery_supervisor` used to own every finding for
  a Mech it held through `mech_owner` or pinned `mechs`, including failing-PR
  and CI repair, and the stale-draft, backlog, stall and watched-path findings
  of a `discover`-lane Mech it held through `cohort_mechs` or `["*"]`. Those
  findings now go to the Mech's stewardship supervisor claw, then its cycle
  supervisor claw, else `user:unassigned-mech`; a watched-path finding goes to
  that claw only when it runs on the path's host, else to the host's
  maintenance owner. Of a Mech's findings, a discovery-only claw keeps only
  discovery ones, so a Mech pinned to one gets none from it (host hygiene for a
  claw that also holds `fleet_maintainer` is unchanged), and the report's
  Responsible-claw column names the claw that gets them. A `mech_owner` entry or pinned `mechs` on such
  a claw also raises a configuration warning: move those Mechs to
  `cohort_mechs`, or pin them to a stewardship or cycle supervisor claw. For a
  `discover`-lane Mech, the discovery claw stays the only writer, so the claw
  that receives its stale-draft, stall, paused-goal or watched-path findings is
  told to close obsolete drafts, report (a watched path included, without asking
  the writer's session) and hand work back, and its brief lists the Mech as
  triage-only.
- **Closure findings skip discovery-only claws.** A claw that holds
  `closure_steward` but whose only supervisor role is `discovery_supervisor`
  no longer receives green-PR diff review, green-draft classification or
  stale-draft triage. They go to another closure steward in scope; without one,
  green drafts go to `user:merges` and stale drafts to the Mech's stewardship
  side. `config_findings` flags the combination.
- **Same-host infrastructure catch-alls are ambiguous.** An
  `infrastructure_supervisor` claw is an infra catch-all when its scope is `*`
  (`mechs: ["*"]`, or `mechs` omitted on a claw that also holds a cycle,
  discovery or stewardship role), whatever `accept_infra_cohorts` says, or when
  it accepts infra cohorts. Two catch-alls on one host used to resolve by
  liveness and sort order (with a duplicate-role warning). An `infra`-lane Mech
  outside every explicit `cohort_mechs` now goes to `user:unassigned-mech`,
  and the duplicate-role warning names the catch-alls. This includes a
  `*`-scoped claw with `accept_infra_cohorts: false` beside a claw that
  accepts infra cohorts. Keep one catch-all per host: set
  `accept_infra_cohorts: false` on the others, and give any other `*`-scoped
  claw explicit `cohort_mechs` or remove its `infrastructure_supervisor` role.
  The plain duplicate-role warning remains while two infrastructure claws share
  a host without explicit, pairwise-disjoint `cohort_mechs`.
- **Briefs name stages by key.** Role briefs no longer carry stage numbers, and
  closure briefs list the `closure_policy` steps by key.
- **Brief evidence is compact JSON.** Each brief line's evidence used to be the
  finding's evidence as JSON cut at 400 characters, which could stop in the
  middle of a value. It is now compact JSON that never cuts a value, limited to
  about 600 characters (`BRIEF_EVIDENCE_LIMIT`, plus the notes below):
  `draft_heads` becomes a count plus a PR-number-to-SHA map of the first three,
  a list of numbers or names that does not fit keeps its leading whole items
  (its full length goes under `shortened_lists`), and any other value that does
  not fit is named under `omitted_keys`. Anything that reads brief evidence
  must expect this shape; the full evidence stays in `findings.json`.
