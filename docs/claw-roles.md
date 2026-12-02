# Roles for a supervised fleet

This is a reusable role design. Each deployment chooses its role holders,
supported agent types, cycle stages and authorization scopes in private
configuration. This document establishes no live assignment, service readiness
or permission to merge, restart, resume or send input.

## Responsibilities

A role is a documented responsibility held by an identified session. A small
deployment can give several compatible roles to one session. Multiple sessions
must not claim the same ownership boundary without an explicit handoff.

| Role | Config key (`roles`) | Responsibility | Boundary |
| --- | --- | --- | --- |
| Coordinator | *(coordinator session)* | Observe activity, resources and backlog; route findings; prepare a decision list and briefs for the owning supervisors | Does not perform domain work or send input to another supervisor's workers |
| Cycle supervisor | `cycle_supervisor` | Track all configured stages for its assigned repositories in smaller single-lane deployments; verify closure receipts; diagnose stalls and escalate prompts | Controls only explicitly bound sessions; does not acquire merge or restart authority from its role |
| Discovery supervisor | `discovery_supervisor` | Run the `add_records` stage only: bounded source discovery and net-new records (`add/...` branches and discovery saturation ledgers) for repositories in the `discover` lane (optionally scoped to disjoint `cohort_mechs`) | Does not edit existing records (the `causal_graphs` and `protein_examples` stages edit existing records and belong to `stewardship_supervisor`), schemas or workflows; of a repository's findings, a discovery-only claw (no other supervisor role) owns only discovery ones, so failing-PR and CI repair, stale drafts, backlogs, stalls and other repair or maintenance findings go to the Mech's `stewardship_supervisor`, then `cycle_supervisor` claw (else the user), even when `mech_owner`, pinned `mechs` or `cohort_mechs` name the discovery claw (the first two are also flagged as configuration warnings), and closure work goes to a `closure_steward` or the user; stops opening PRs when a repository reaches its open-PR cap or fails checks |
| Stewardship supervisor | `stewardship_supervisor` | Run the `open_issue_triage` stage, existing-record curation in the `causal_graphs` and `protein_examples` stages, the `record_review` and `resolve_review_findings` stages, and failing-PR repair outside a systemic CI-failure cohort for repositories in the `steward` lane; triage-only issue work (label, deduplicate, close obsolete) for `discover`-lane repositories kept there by `discover_ignores_issue_backlog`, unless it is also that repository's writer, which then resolves them | Pauses net-new record additions until open PRs and status checks clear; for a triage-only repository (a `discover`-lane repository whose only writer is a discovery claw) works without writing to the repository, closing obsolete issues and stale drafts with a reason, reporting, and handing work back, and never edits records, advances or pushes to a branch, or opens PRs; does not merge PRs |
| Infrastructure supervisor | `infrastructure_supervisor` | Run the `infrastructure` stage (tracked in the `INFRA_TASKS.md` notebook), fix shared CI, schema and workflow causes once on `main`, maintain shared exporters/infrastructure tasks, and bootstrap explicitly assigned repositories (`infra` lane) | Does not mass-edit scientific claims across open PR branches when one base-branch fix resolves the cohort |
| Closure steward | `closure_steward` | Enforce the canonical `closure_policy` read-only via `gh`: review mergeable green PR heads, classify green draft PRs (`intentional_wip` vs `ready_for_undraft_review`), triage stale drafts, file defect issues, require an independent re-review of the new head after fixes (`rereview_after_fixes`), and record exact-head per-PR closure evidence (`pr_url`, `head_sha`, `review_verdict`, `issues_filed`, `checks_verified`, `remote_merge_sha`, `remote_branch_obligation`, `local_cleanup_obligation`); with an owner-granted `merge_authority`, merge non-draft Mech-repository PRs after its own review, pinned to the re-reviewed head | Never merges without that grant, never auto-undrafts green drafts, never skips a `closure_policy` step (a cleanup obligation still `pending` or `unverified_offline` holds the goal open, an XMechBay closure rule), never merges infrastructure repositories, never pushes to another session's branch, substitutes batch sampling for per-PR diff review, or edits repository checkouts |
| Fleet maintainer | `fleet_maintainer` | Run read-only space/session inventories first, clean approved regenerable scratch on its host, refresh checkouts at idle checkpoints, and retire duplicate/completed loops via graceful exit | Does not change scientific content, touch unreachable hosts, or treat generic maintenance guidance as permission to remove data |

The owning repository session remains responsible for its changes and evidence.
The canonical `closure_policy` has nine steps, in order: `commit_and_push_pr`,
`independent_adversarial_review`, `make_issues`, `address_issues`,
`independent_rereview`, `verify_checks`, `merge`, `delete_branch` and
`delete_worktree`. No step may be skipped. Fixes change the head, so after them
(`rereview_after_fixes`) the new head needs an independent re-review, and the
merge pins that re-reviewed head. A receipt records per-PR exact-head evidence:
`pr_url`, `head_sha`, `review_verdict`, `issues_filed`, `checks_verified`,
`remote_merge_sha` (distinguishing merge-queue submission from actual remote
merge), and separate `remote_branch_obligation` and writer-host
`local_cleanup_obligation` states (`pending`, `unverified_offline`, `verified`).
These state names are XMechBay's own and stay in role briefs. Anything read
from the canonical cycle-status export uses its names (`verified`, `pending`,
`unknown`, `not_required`, each with a reason): `unverified_offline` is
canonical `unknown` with reason `host_unobserved`, the other two keep their
names, and `not_required` has no XMechBay counterpart.

`blocked_closure_holds_goal` is a goal-cycle flag, and its meaning depends on
the cycle version. In the culturebotai-claw `mech-goal-cycle` 2.1.0 template it
sits under `pr_maintenance_policy`, not `closure_policy`, and holds the goal for
a PR whose disposition is `blocked`, a blocked shared-check fix, or more open
non-draft PRs than the open-PR limit. The 1.0.0 and 2.0.0 templates lack it.
XMechBay adds one closure rule, which is not part of the flag's definition: an
obligation still `pending` or `unverified_offline` also holds the goal open. If
a writer host is offline when a PR merges remotely, record
`local_cleanup_obligation: unverified_offline` and route local branch/worktree
cleanup back to that host when connectivity returns. A supervisor verifies the
receipt against the actual repository state before advancing the cycle.

**Merge authority is explicit and specific to the current task.** Green CI,
historical approval, a role assignment or a policy document does not authorize
a merge or an undraft. Without the owner's approval, record the PR and decision
needed, mark the closure as held, and route it to the owner's decision list.
Green draft PRs (`mergeable == "MERGEABLE"` and `checks == "SUCCESS"`,
excluding intentional WIP drafts) are classified read-only as `intentional_wip`
vs `ready_for_undraft_review`; undraft authority stays separate from merge
authority. Fleet-ops skips a draft whose head was already reviewed only when the
backlog input it reads records that review (see the fleet-ops skill); otherwise
an unchanged green draft is offered again on every run. Subsequent work may
proceed only if the configured cycle permits that held state. An owner who wants
a closure steward to merge records that grant in private configuration
(`merge_authority: "after_per_pr_review"`): non-draft Mech repositories only,
after the steward's own adversarial review of the exact head SHA and an
independent re-review of any new head after fixes, with every check green and
nothing awaiting the owner's decision. Each merge is pinned with
`--match-head-commit` to that re-reviewed head and logged in the steward's
report. Related external discussion: [held closure handling](https://github.com/CultureBotAI/culturebotai-claw/issues/1248).

## Two-fleet workload split and exclusive-writer contract

Larger deployments can split domain supervision into two complementary fleets so
record production never starves review, repair and infrastructure maintenance:

1. **Discovery and add-record fleet (`discovery_supervisor`):** network- and
   literature-bound `source_discovery` and net-new `add_records` work, writing
   only new record files on `add/...` branches and updating discovery saturation
   ledgers in dedicated discovery worktrees.
2. **Stewardship, closure and infrastructure fleet (`stewardship_supervisor`,
   `infrastructure_supervisor`, `closure_steward`, `fleet_maintainer`):**
   validation- and test-heavy `open_issue_triage`, existing-record curation
   (`causal_graphs`, `protein_examples`), `record_review`,
   `resolve_review_findings`, failing-PR repair, shared CI/exporter
   infrastructure (the `infrastructure` stage), read-only green-PR diff review,
   and host session/storage hygiene.

To prevent cross-session branch collisions and duplicate loops across hosts,
routing enforces **at most one active writer lane per repository** from observed
backlog state (unless pinned via `mech_owner` or an explicit writer
`claws.<key>.mechs` list). A claw that receives a `discover`-lane repository's
re-routed findings does not become a second writer: it works without writing to
the repository, closing obsolete issues and stale drafts with a reason,
reporting, and handing work back to the discovery claw or the user.

| Lane | Entry condition | Active writer | Concurrent read-only / hygiene lanes |
| --- | --- | --- | --- |
| `cycle-blocked` | An active goal-cycle status export (`cycle_status_json` or `--cycle-status-json`) cannot place a gated repository in a canonical stage: the export is unusable, or its row is missing, duplicated, `not_initialized`, `state_invalid`, malformed, stale or future, in phase `unknown` or without a stage key (stage 0, or outside the pinned plan). With `cycle_gated_mechs` set, only the listed repositories are gated | None (fail closed: cycle-dependent writer findings are suppressed and a `user:cycle-status` finding names the reason; no stage is assumed) | Human blockers, observation errors, closure-steward review and merge decisions remain |
| `held` | Listed in top-level `held_mechs` (matched case-insensitively; a lone string counts as a one-item list) | None (ordinary writer findings suppressed; human blockers and observation errors remain visible) | Coordinator / user handle explicit prompts or observation errors only |
| `pinned` | Explicit `mech_owner` entry or single writer `claws.<key>.mechs` list (for example, bootstrap or specialist repositories; ambiguous multi-claw claims are rejected) | Configured supervisor claw, in every lane, including failing-PR and CI repair; a discovery-only claw is the exception, since its pinned Mechs' repair and maintenance findings go to their stewardship or cycle supervisor claw (and pinning to a discovery-only claw is a configuration warning) | `closure_steward` (read-only diff/draft review via `gh`), `fleet_maintainer` (host-local hygiene) |
| `infra` | Systemic check-failure cohort (`>= pr_ci_cohort_min` and `>= pr_ci_cohort_ratio` failing PRs) | `infrastructure_supervisor` whose `cohort_mechs` names the Mech, else an infra catch-all: one whose scope is `*` (`mechs: ["*"]`, or `mechs` omitted on a claw that also holds a cycle, discovery or stewardship role), whatever `accept_infra_cohorts` says, or one that accepts infra cohorts (`accept_infra_cohorts: true`, or, with that field omitted, no `cohort_mechs` and omitted or non-empty `mechs`); two same-host catch-alls are ambiguous, so the Mech goes unassigned with a configuration warning; falls back to `stewardship_supervisor` / `cycle_supervisor` | `closure_steward` (green-draft and stale-draft classification via `gh`), `fleet_maintainer` (host-local duplicate-loop inventory) |
| `steward` | Open PRs `>= pr_backlog_warn`, any non-cohort failing check, truncated PR sample (`open_prs > len(prs)`), or open issues `>= issue_steward_warn` (ignored when `discover_ignores_issue_backlog` is true) | `stewardship_supervisor` (or `cycle_supervisor`); also owns the `open_issue_triage`, `causal_graphs`, `protein_examples`, `record_review` and `resolve_review_findings` stages | `closure_steward` (read-only diff review of green PRs and green-draft classification via `gh`) |
| `discover` | Open PRs `< pr_backlog_warn`, zero failing checks across all open PRs, and open issues `< issue_steward_warn` (any issue count when `discover_ignores_issue_backlog` is true) | `discovery_supervisor` (the `add_records` stage only, net-new records; the lane's stale-draft, stall, paused-goal and same-host watched-path findings go to the stewardship or cycle supervisor claw, which only closes obsolete drafts, reports and hands work back, so the discovery claw stays the only writer; same-host claws may share this role only when each sets explicit, non-wildcard, pairwise-disjoint `cohort_mechs` and no pinned `mechs`. Plain `mechs` lists never qualify, because they pin a Mech in every lane; `cohort_mechs` scopes role routing without a `pinned`-lane bypass) or `cycle_supervisor` | `closure_steward` (diff review of green PRs and green-draft classification via `gh`); with the opt-in, `stewardship_supervisor` triages issues without editing records (a triage claw that is itself the writer resolves them), also when an active goal-cycle export caps the lane |
| `unknown` | Backlog unobserved (`--no-issues` or query failure) | `stewardship_supervisor` / `cycle_supervisor` (never triggers blind discovery) | Coordinator restores backlog observation |

**Repair and maintenance never go to a discovery-only claw.** The lane picks a
repository's primary writer. A claw whose only supervisor role is
`discovery_supervisor` owns only the discovery findings among a repository's
findings (source discovery and `add_records` in the `discover` lane). Findings
that repair or maintain
existing PRs or records (failing checks, CI-failure cohorts, stale drafts, PR
and issue backlogs, stalled or paused goals, watched-path retention) go instead
to the repository's `stewardship_supervisor` claw, then its `cycle_supervisor`
claw, and otherwise to the user, however the discovery claw became the primary
writer (`mech_owner`, pinned `mechs`, `cohort_mechs` or a catch-all). Stale
drafts go first to a live `closure_steward` in scope, and are re-routed only
without one. Closure work is not part of this re-route: green drafts go to a
`closure_steward` in scope, else to the user's merge decisions, and green PRs
awaiting diff review go to a `closure_steward` in scope. None of these ever
reaches a discovery-only claw, even one that also holds `closure_steward`,
which is flagged as a configuration warning. In the `discover` lane the
discovery claw stays the only writer, so the claw that receives the re-routed
stale-draft, stall, paused-goal or watched-path findings closes obsolete drafts
with a reason, reports (a large watched path too, without asking the writer's
session for a retention inventory), and hands salvageable work back, never
advancing or pushing to another session's branch.
Host-local hygiene is unchanged: a claw that also holds `fleet_maintainer` still
gets its host's hygiene findings.

**Workload-matched host placement.** Because `discover`, `steward` and `infra`
are mutually exclusive per repository and `closure_steward` operates read-only
through GitHub metadata and diffs, heterogeneous multi-host deployments can bind
CPU-intensive lanes (`stewardship_supervisor`, `infrastructure_supervisor`) to
higher-compute hosts while placing I/O- and API-bound lanes
(`discovery_supervisor`, `closure_steward`, and host-local `fleet_maintainer`)
on lighter hosts. Claws holding only non-writer roles configure `"mechs": []` so
they never capture repositories as catch-all owners; cross-host duplicate-loop
and coordinator-query findings remain with the Coordinator.

## Canonical goal-cycle status

The goal-cycle owner holds cycle state; XMechBay does not keep a second copy.
When a deployment activates the canonical read-only export
(`cycle_status_json` or `--cycle-status-json`, `schema_version` 1), fleet-ops
gates routing on it and fails closed when the export or a repository's row is
unusable. The export's envelope is validated strictly, but each repository row
on its own, so a malformed, stale or future row blocks only that repository;
export warnings are advisory and never gate. Stage 1 comes first: a repository
whose canonical stage is `open_issue_triage` gets only stage-1 work. The
`discover` lane and `add_records` discovery apply only while the canonical
stage is `add_records` and the cycle's stage-1 closure is verified with a
valid triage budget. Discovery also needs fresh evidence: the repository's
oldest observation in the export must be at most 30 minutes old (configurable,
never looser than the 6 h bound that all other work keeps) whenever fleet-ops
reads it. It also needs a configured refresh command: every dispatch block
that carries discovery work first regenerates the export, then re-verifies
that the state is unchanged and the evidence fresh. Such blocks come after
every plain block, since the refresh replaces the export the other blocks
verify against. The producer marks a row stale past its own
`--max-age-seconds` (900 s by default), which blocks the repository and changes
the state, so that bound must be at least the discovery bound (1800 s for 30
minutes) in the refresh command and wherever the export observe reads is
written; otherwise the producer's bound is the effective one. An open obligation of the
predecessor's verified closure,
an unknown or alerted step of the current goal, the supervisor's own hold, or
a latest supervisor tick it cannot classify holds the goal (no new goal,
discovery or PR); the current goal's own pending steps before its first
verified closure are its work, not a hold. The per-repository `open_pr_limit`
suppresses new-PR work at or above the limit. There, and under any hold (a
closure hold, the supervisor's own hold or an unrecognized tick), failing and
stale draft PRs get report and close actions only (a closure hold still lets a
failing PR that closes a held obligation be fixed; no draft is advanced and no
PR is split or opened), the open-issue backlog is triage-only, and stalled or
paused goals and large watched paths are reported only. An idle repository
there whose only writer without the export is a discovery-only claw is handed
back to that claw: the claw that gets the finding (the one that triages the
repository's issues without the export) reports the held obligations and
stage state, finishes, continues or starts no goal, and keeps the
repository on its triage-only list; any other idle repository's stage work
keeps its owner without the export. The lane cap moves a repository out of the
`discover` lane without turning its triage-only issue backlog into resolve
work, and without giving its stalled or paused goal, stale drafts or watched
paths to another claw: under every gate they keep their owner without the
export, and under the cap alone also their action, a hand-back where a
discovery-only claw is the repository's only writer without the export. Under
the cap alone its stage work goes to that writer when it may own non-discovery
work, otherwise to the stewardship or cycle claw that triages the repository's
issues without the export (chosen without preferring the host of its
sessions), and only when no claw writes the repository without the export to
the `steward`-lane claw, so Stage 1 always has a claw that may do it.
Observe and plan outputs are bound to the export's `state_revision`, the
per-repository gates, the configuration's fingerprint and the run's findings:
plan refuses a run whose binding no longer holds, or whose findings were not
computed from the bound view, and marks its earlier plan stale; every dispatch
block runs only if its read-only `verify-binding` check exits 0. A deployment
can keep named repositories outside the cycle, such as a pinned specialist, with
`cycle_excluded_mechs`, and gate only a canary with `cycle_gated_mechs`. The
fleet-ops skill documents the reader, the decision table and the binding.

## Session ownership and capability checks

Before assigning work, read the session's current screen and available reports,
confirm its role with the operator, and record its binding privately. Bindings
include the relevant socket/window, session/pane, process, tty and thread.
Unknown or ambiguous sessions remain observe-only.

Check that the installed supervisor supports the selected agent and transport.
Support for one Terminal application does not imply support for another agent
or for tmux. Use the [fleet control contract](fleet-control-contract.md) for
prompt handling, ownership and verification; raw terminal commands do not inherit
the helper's checks.

| Contract layer | Role mapping | Input boundary |
| --- | --- | --- |
| Reporting interface | Coordinator's observation and planning | No session input |
| Host controller | An explicitly authorized controller | Only identified host-loop targets, with before/after checks |
| Repository supervisor | Supervisor roles (`cycle_supervisor`, `discovery_supervisor`, `stewardship_supervisor`, `infrastructure_supervisor`) | Only the sessions in its verified supervisor map |
| Task dispatcher | The session that launched workers | Only its owned workers |

Fleet-wide roles may need host-local actions. An SSH process may have a different
environment or authentication context from a logged-in agent. Verify the required
context instead of assuming credentials or service access propagate. Provisioning
credentials and restarting sessions require the operator's specific authorization;
keep those actions and receipts outside public source.

## Declaring cycle stages

Map each configured stage to the repository's actual skill or mark it
`not_applicable` with a reason. Do not infer capability from a repository name or
assume that every project uses the same skill names. A manifest can resolve
generic stages such as discovery, record addition, graph curation and record
review to the appropriate local implementation.

Define evidence for completion alongside the stage:

- Discovery and record addition need a ledger of searched sources, candidate
  records and deduplication decisions. A statement that no new records were found
  is limited to the declared search frontier and available sources.
- Graph curation needs before/after coverage and evidence for edited assertions;
  records with no applicable graph should say so.
- Record review needs validated, versioned findings tied to the target records.
  Choose batch sizes to keep each PR reviewable and retain independent review of
  each exact head.
- Publication needs the source/destination checks in the
  [publication policy](publication-policy.md), plus the repository's own checks
  and required human decisions.

Related external design discussions cover [stage-to-skill mappings](https://github.com/CultureBotAI/culturebotai-claw/issues/1246),
[discovery evidence](https://github.com/CultureBotAI/culturebotai-claw/issues/1247)
and [review work-in-progress limits](https://github.com/CultureBotAI/culturebotai-claw/issues/1230).
These references describe design work, not the capabilities or state of a live deployment.

## Optional research services

Search, literature-access and chemical-database services can support discovery,
curation and record review when the operator has the required access. The
[library-service guide](lbnl-tdm-and-cborg-mcp.md) describes one integration family;
using this role design does not require that institution or those services.

The maintainer verifies configuration and runs an authorized provider canary.
The supervisor arranges any approved environment refresh at a safe checkpoint.
The coordinator places dependent work only where readiness is verified. The
closure steward checks that publication contains permitted claims and citations,
rather than private credentials, licensed full text or operational receipts.

The read-only `scripts/adhoc/lbnl_readiness_inventory.py` reports configured
names, booleans and modes. Its output belongs in private storage. Configuration
presence is not proof that a provider works; a canary verifies only what it
actually exercised.

## Adoption

1. Select role holders and record their ownership boundaries privately.
2. Verify the installed tools support the intended agents and transports.
3. Map cycle stages to skills and define their closure evidence.
4. Test routing and receipts with synthetic fixtures, then one authorized live
   canary using the intended launcher and environment.
5. Review the result before expanding the rollout or changing source pins.

External discussions of [supervisor self-description](https://github.com/CultureBotAI/culturebotai-claw/issues/1227)
and [manifest operations fields](https://github.com/CultureBotAI/culturebotai-claw/issues/1228)
may inform a deployment's design. Historical inventories, research reports,
runtime bindings and prior authorization records remain private evidence; they
are not prerequisites to use this generic guide.
