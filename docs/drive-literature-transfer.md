# Literature transfer through Google Drive

## Optional hub service

The staged [hub service](../scripts/literature_service.py) separates local
lookups from network work. It is an optional entry point for a hub. The
standalone transport and other nodes retain their existing entry points.
The client needs private store access. It does not require Drive networking
or token access for a lookup. Only the scheduled worker reads the provider
binding for these requests.

| Client result | Exit | What the caller should do |
|---|---:|---|
| `ok` | 0 | Use the rehashed local payload and returned path. |
| `missing` | 1 | The complete verified snapshot has no matching identifier, kind and optional digest. Check rights before any external acquisition. |
| `pending` or `network_unavailable` | 3 | Keep the request key. Recheck after a worker run. Avoid a second download. |
| `uncached` | 3 | A `get --local-only` call did not enqueue a request. |
| `ambiguous` | 4 | Select the intended object with `--sha256`. |
| `integrity_failure` | 5 | Inspect the binding, local store and worker diagnostics before continuing. |

Check both the JSON status and the exit code. An old client can report exit
1 for an operational error. The new client places lookup errors and pending
results on standard error. A complete negative answer expires after 15 minutes.
Requests contain a normalized identifier, a kind and an optional object digest.
Their canonical hash is the queue key. No code, URL, provider or destination
path can be supplied through the queue.

With this service enabled, imports use the existing verified deferred path
and return exit 2 for durable local data pending publication. Use
`literature sync --record-sha256 HASH` to prioritize a local record or
check its membership in the last verified hub manifest. Repeating a pending
request reuses its slot. A new request above the object limit or beyond
the 4,096-entry priority cap returns exit 1 with `object_too_large` or
`priority_full`. The existing
`literature status` reports historical attempts. Use
`literature service-status` for the queue, the last transfer lock owner's
receipt, stage timings and rolling one-hour counts. Preflight and lock
failures have individual receipts and count toward the hourly totals.
Manual full sync, list and verify
delegate to the preserved launcher.

### Recovery and verification

The worker holds the same exclusive transfer lock. It reads the three
configured node heads on a three-node deployment and validates membership
and duplicate evidence against a fresh Drive listing. Records are reused
only with a matching canonical SHA-256 and size. Unknown records are fetched
in bounded pages into private staging. Every page updates the durable index
under `.drive-transfer/service-v1`. Partial indexes cannot prove absence.

Each record without a provider checksum needs a fresh canonical read
in this run. If the page budget cannot cover those records and make
progress on new metadata, the worker reports `metadata_page_limit` with
the minimum number of slots required. Review the provider listing and
page budget before retrying. The byte budget also covers remote readback
and the checkpoint. The worker reduces the batch to fit and reports
`publication_byte_limit` if no selected record fits.

A missing or linked local-only payload stays pending. Check
`blocked_local_records` for the count at discovery. A matching advertised
record can restore a missing payload. Linked files require local inspection.
Peer records that share the unsafe destination and lookups for that payload
remain pending until the file passes verification.
The worker can still publish unrelated verified records. A priority entry
that exceeds the object limit loses its slot. An entry that exceeds only
the current run's remaining bytes keeps its priority for a later run.

The worker prioritizes restoring previously advertised hub data, then
requested objects and selected publications, then alternates incoming and
outgoing records. Uploads use immutable content paths. A batch must pass
per-file size, SHA-256 and remote readback checks before a single cumulative
manifest and head can advance. The worker rechecks the prior head before
updating it. The publication intent remains on disk until the verified
checkpoint is complete. After an interrupted update, the next run reopens
the head and requires prior membership and either all or none of the batch.
Never infer success from staged objects, a process exit or a pending import
receipt. Never remove someone else's lock or edit a head by hand.

The worker reserves time for publication and yields before another page
or batch when the remaining budget is too short. A `partial` receipt may
include index progress, imports, or a verified publication. Check the
individual counters. A timeout inside a running command is still an error.
When the catalog is current, the worker rotates through local payloads
under the record limit. A `catalog_current` receipt gives the number
rehashed in this run. Only `ok` confirms a complete check in that run.
Private runs are retained under `.drive-transfer/service-v1/runs/`.
Keep index files, request identifiers, real logs, bindings and rollback
copies outside the public source tree.

Use the [synthetic tests](../tests/test_literature_service.py) before
qualification. Test a network-disabled cache hit, a deduplicated request,
an actual peer download, single-record publication, a ten-record batch,
and independent membership and payload checks. Retain the original
configuration, runtime, launcher and plist for rollback.

### Optional macOS qualification tools

For a hub already running the service, follow the
[service upgrade and recovery procedure](literature-service-upgrade.md).
The initial rollout described below starts from the standalone transport.

[The rollout helper](../scripts/adhoc/rollout_literature_service.py)
expects an existing bounded Drive LaunchAgent, initialized hub and peer
manifests, and a separately installed literature launcher that supports
`ingest --defer` and `ingest-artifact --defer`. The underlying workflow
remains responsible for manual full sync and the local import receipts.

Before running `plan`, prepare an owner-only JSON file at
`.local/records/service-baseline.json` in this checkout. Use the reviewed
SHA-256 hashes of the installed launcher, LaunchAgent plist and Drive
configuration as the values for `cli`, `plist` and `config`. Only the
optional offline `lookup` probe needs an additional `lookup` value with
the identifier for a PDF. Keep this file private and preserve it for
rollback. The helper checks the pins before staging.

Use `--help` to inspect the modes. Choose a fresh alphanumeric
`--attempt` name for each qualification campaign and pass the same name
to every step, including observation and rollback. The default attempt
is `default`. Requalify under a new name after a failed trial or rollback.
Each attempt retains its private logs, proofs and recovery journal.
Staging creates private files. A trial
can change the real library. Run `trial one` and `verify one` before
larger trials. The activation checks also require a verified
`trial ten --limit 10 --size 64`, plus the `cached`, `queue` and
`resolved` probes. Run the queue probe while there is an outstanding
peer object and verify resolution after a worker run. Use `preflight`
to inspect readiness without switching the job. Activation and rollback
are separate operator decisions.

Before activation the helper verifies the exact staged bytes and records
the replacement identity. If activation fails it attempts to restore
the original job. A busy or unexpected job requires inspection before a
retry. Use `rollback --attempt NAME` when the matching job is idle. Keep
the original backups, private baseline and attempt journal available.

After activation, [the observation helper](../scripts/adhoc/observe_literature_service.py)
compares production logs with private receipts for the first `--hours`
hours since activation. Only `--audit` contacts Drive. It requires an
idle worker and checks the window against remote manifests, record
metadata and local payloads under the transfer lock. The audit credits an
interrupted publication in `recovered_in_window` only when the next snapshot
confirms the failed publisher's intended manifest hash and the exact
increase in membership. Other discontinuities fail the audit.

## Standalone transport

This optional transport connects existing private literature stores through one
Google Drive folder. Each machine makes outbound HTTPS requests; the machines do
not need to reach each other over SSH. The hub retains complete objects. Workers
receive the full catalog and abstracts, and retrieve PDFs and other source
artifacts on demand. The existing SSH transport can continue alongside it.

For everyday research, install the [stable literature workflow](literature-workflow.md).
It makes Drive retrieval and registration/publication part of the acquisition
workflow, with a discoverable skill and scoped instructions for configured agents.
The low-level transport commands below remain useful for deployment verification.

The transport publishes immutable objects and canonical records by SHA-256,
then a checksummed manifest, and finally that node's head pointer. Uploads are
read back and verified before publication succeeds. Imports verify sizes,
hashes and the existing store schema. Updates are additive: no remote deletion,
local eviction, original-source removal, or scientific evidence approval is
performed. Each node must have a unique configured name and one writer.

### Single-record publication

On a cache, ingestion and an exact retry validate the cache and hub heads
and manifests. Only the requested record and payload are opened on Drive.
The manifest lists still grow with the catalogs. A growing number of uncached
records adds no per-record remote reads to this operation.

If either manifest already advertises the record, the cache verifies its
canonical bytes, payload and membership before reporting success. Abstracts
are cached locally. Other files remain available on demand. A hub hit alone
does not require a new cache manifest. Otherwise the cache verifies the local
source, checks any existing detached bytes, and uploads missing immutable
content with readback. It appends the selected hash to the complete prior
membership, checks that its previous head still matches before replacing it,
and reopens the resulting manifest. A head recheck cannot make simultaneous
writers safe. Keep one writer per node.

The single-record receipt covers the selected record and its payload.
Unrelated entries have no fresh body verification in this path. The hub
retains its separate checks on peer records before forwarding them. Run
catalog reconciliation separately from selected publication.

A full sync captures each participating head and manifest, then enumerates the
fixed records directory once, within the existing byte and time bounds. A private
wanted-name file filters rclone's output before byte accounting; unrelated entries
are outside the captured catalog. Every advertised record must be present.
Known canonical local metadata can replace a body download only when its SHA-256
and size match the server's SHA-256 and size. Unknown records, or records without
a server SHA-256, still require bounded body reads and canonical validation.
Distinct file IDs with the same name are accepted only when every duplicate has
the expected strong SHA-256 and the same valid size. Conflicting or unverifiable
duplicates, missing records and corrupt or malformed matching entries refuse the
run. No MD5 fallback or deletion is performed. Records added by concurrent publishers outside the
captured manifests are left for a later sync. Empty catalogs need no records
directory. A cold catalog may require substantially more reads.

### Receiving without publishing

On a cache that must keep local acquisitions private until separate review,
use `receive --limit N` with the pinned transport. The cache reads a verified
hub manifest and any existing cache manifest. Each run imports up to N
missing catalog records or required abstracts. Other payloads stay on demand.
The next run discovers progress from the installed records and objects.
Only remote reads and listings are allowed. A cache with no previous
publication leaves its remote head absent.

For this schedule use `--receive-limit N` on the installer for the plan,
preparation and activation. Use the same positive integer throughout.
Qualify the exact receive command first, starting with one unit. Verify the
installed bytes, unchanged cache head and zero uploads. The loaded job's
final three arguments must be `receive --limit N`. Keep any legacy job
backed up and unloaded during activation. An ordinary `sync` can publish
unreviewed local records, including when its publication limit is one.

Receipts have scope `incoming-only`. The field `hub_manifest_sha256` identifies
the source snapshot. A successful run reports `partial` while incoming work
remains. An `ok` receipt can still have a nonzero `excluded_outgoing` count.
Use the separate reviewed recovery procedure below for any authorized
outgoing work. This schedule does not change direct client commands.

### Receive cost and integrity

Each receive builds a new in-memory index under the transfer lock before
the first provider call. It verifies each local record's bytes, canonical
representation, schema, object size consistency and aggregate catalog bound.
The index expires with this invocation. It is never a persistent trust decision.

For each checkpoint the cache enumerates the catalog under the writer lock,
checks file identity, size, timestamps and link counts, and validates any
concurrent additions against the same size and byte limits. It releases the
writer lock between checkpoints and during Drive calls. The receiver reopens
the individual installed record and compares it with the expected record.
Before reporting either progress or completion it checks the catalog again,
including a fresh hash of every previously indexed file. A failure leaves
earlier durable checkpoints available for the next attempt.

Use the optional `timings` object on receive receipts to diagnose slow runs.
Values are monotonic elapsed seconds. Older receipts can omit the object.

| Field | Measurement |
| --- | --- |
| `preflight_seconds` | Configuration, pin and argument checks before waiting for the transfer lock |
| `catalog_seconds` | Initial local catalog scan and validation inside the transfer budget |
| `drive_seconds` | Cumulative subprocess time by action, including failed calls, excluding local pin checks |
| `install_seconds` | Metadata checkpoint installations, including conflict checks and their writer waits |
| `writer_wait_seconds` | Time blocked acquiring store writer locks, including object installs |
| `verification_seconds` | Metadata readbacks, the final check of required cached abstracts and the final catalog hash pass |
| `total_seconds` | Start of the invocation after argument parsing through receipt construction |

Read the existing top-level `lock_wait_seconds` and `transfer_seconds`
alongside these measurements. Some intervals overlap. The total also
includes other local work such as executable verification. Early failures
can have fewer fields. The timing fields contain no source or provider text.

To compare two trusted source checkouts offline, run the same benchmark
from the candidate tree for each. It builds a disposable synthetic catalog,
measures one four-record CLI receive against a fake provider and verifies
the resulting records and unchanged remote files. Only the receive command
is timed. Run a small canary first.

```bash
python3 -B scripts/adhoc/benchmark_literature_receive.py --records 1
python3 -B scripts/adhoc/benchmark_literature_receive.py --records 4096 --checkout ../base
python3 -B scripts/adhoc/benchmark_literature_receive.py --records 4096
```

### Bounded cache catch-up

Use one receive-only job. A second timer or a manual job alongside the
original competes for the same library lock. Keep the existing release,
configuration, job definition and original logs for rollback. Verify and
back up the current files before a separately approved switchover.

1. Record both manifest hashes, the local catalog and stored object hashes.
   Use the offline installer plan for a single receive. Verify the pinned
   release, cache role, store, provider binding and final arguments.
2. After approval, qualify one record with the intended job environment,
   while other transfers are idle. Require an exact local record match,
   verified abstract bytes when applicable, zero uploads and an unchanged
   cache head and manifest. A busy lock is a reason to wait for the next
   opportunity. Leave the current owner alone.
3. After that check passes, a candidate limit of four can be tested using
   the same procedure. Keep a 300-second transfer budget. Each installed
   record is a checkpoint. On interruption, rediscover work from the store
   and the current manifests. Never infer the publication queue from a
   count of pending receipts.
4. Inspect each result before continuing. Stop on integrity failures,
   unexpected publication, repeated lock contention or a stalled queue.
   Leave outgoing review and any approved publication separate.

Receive reserves 10% of the transfer budget, capped at 30 seconds, for
local checkpointing and the receipt. The provider deadline is shortened
accordingly. At a record boundary, `partial` with `checkpoint_reserve`
means the next record was left for a later run. During a final audit,
`remaining_unverified_records` counts entries still unchecked in this
snapshot. A retry checks the current snapshot again. A provider timeout
during a record remains a failure. Local validation, lock wait and filesystem
operations can extend wall time beyond the provider budget.

If the final audit needs more record bodies than the remaining allowance
because the provider omitted hashes, the result is `partial` with
`stop_reason=verification_limit` and `remaining_unverified_records`.
Check the provider metadata or arrange a separately bounded audit before
claiming completion. Repeating an undersized limit may leave that result
unchanged.

### Bidirectional updates

Use `sync --publish-limit N` for recurring updates. Each run takes up to N
distinct records from the captured backlog. A hub recovers any missing pieces
of its own prior publication first, imports peer records with their payloads,
and adds them to its cumulative head. A cache imports the hub's catalog and
abstracts; PDFs and other source objects stay on demand. Each new head entry
requires a verified remote payload and canonical record, followed by readback
of its manifest and head. If a later unit fails, the next invocation discovers
the earlier committed units from the head. Plain `sync` continues to publish
the full batch with one final head update.

Queue discovery uses file metadata to identify missing local payloads. Each
chosen unit verifies the bytes it uses. When one verified payload restores
several records whose metadata is already installed, their incoming count
drops together. A cumulative head also requires verification of any inherited
record lacking a server SHA-256 before the head can advance. To report a
drained snapshot, the runtime checks the required local payloads by hash,
reusing checks already performed during that run.

Bounded receipts have scope `bounded-catalog`. A successful unit-limited run
exits zero and reports `partial` while work from its snapshot remains. Inspect
`remaining_incoming_records` and `remaining_publication_records`; a forwarded
record can appear in both queues. `added_to_manifest` counts confirmed head
additions in this run. `ok` means the node has drained its current snapshot.
Each peer observes the new head during its own run. An error exits nonzero
with status `failed`; after a checkpoint the receipt retains the last confirmed
manifest. An interruption during a head readback requires the next run to read
the actual head. One record, its required readbacks, and initial catalog
inspection still have to fit the configured byte, time and disk budgets.

## Resuming a cache lookup

A cache with a verified local match can serve it offline. For a new identifier,
`get` reads a fresh hub head and verifies the manifest. Discovery reuses
matching catalog hashes and opens at most four new record bodies per attempt.
The provider budget for discovery is 15 seconds or the remaining run budget,
whichever is shorter. Local catalog validation, checkpoint writes and the
requested payload can take additional time. Hub lookups still examine peer
catalogs.

The private file `.drive-transfer/lookup-v1.json` holds verified metadata
and digests of unresolved queries. Each retry verifies the checkpoint and
reuses only hashes in the new manifest. A scheduled receive can install one
version between retries. The pending query still requires a complete check
before an unqualified lookup can return that version. A complete scan
also clears earlier pending queries unless competing versions remain.
A local hit with an explicit object hash verifies the local record, size
and bytes independently of the discovery checkpoint.

Exit 1 with `lookup_incomplete` means more discovery is needed. Check
`discovery_reads` and `remaining_records` in the receipt. Retry the same
lookup later or let the receiver catch up. A new manifest can change the
remaining count. A command timeout or integrity failure has its own failure
reason. Previous verified reads survive interruption.

Only a complete snapshot can establish absence or a unique match during
discovery. With multiple object hashes, supply the intended `--sha256`.
After verifying the requested payload, a cache installs up to four records
from a small snapshot or just the selected record from a larger one. The
remaining metadata stays outside the store. Lookup cannot upload.

## Investigating an interrupted cache publication

Keep operational evidence in a separate owner-only directory. The helpers in
`scripts/adhoc/` read private data. Keep their JSON output private.

1. Run `literature_inventory.py` on the original store and an independent
   copy. Check one complete record first with `--first` and the corresponding
   `--one HASH` on the copy. Compare full inventories only after that check.
   The optional `--settings` projection includes file references and pins.
   It does not read authentication files. Use `--names` for a size-only peer
   census. This cannot establish the integrity of any peer's copy.
2. Save these as `source.json`, `backup.json`, `hub.json` and `peer.json`.
   Run `reconcile_literature_backup.py DIRECTORY` to check coverage and create
   a preservation bundle with a checksum index. Use an owned 0700 directory.
   A replay requires single-link 0600 files with exactly the original bytes.
   All receipts must be covered.
   Keep original files and verify the bundle independently after copying.
3. With `PYTHONPATH=scripts`, `inspect_literature_drive.py CONFIG SCRATCH`
   checks local config. Adding `--read` inspects remote heads, content names,
   server hashes, and detached bytes from a hub. It rechecks heads at the end.
   A moving or ambiguous inventory needs resolution before any publication.
   Pass the captured output to reconciliation with `--drive FILE`.
4. `literature_recovery_evidence.py` reads metadata or checks specific
   unreferenced hashes against staging with `--orphan HASH ...`. Save local
   metadata as `source-metadata.json`, `peer-metadata.json` and
   `hub-metadata.json` for reconciliation with `--review` and
   `PYTHONPATH=scripts`. These are point-in-time observations. A staging match
   does not establish citation, provenance, or permission to publish.

### Optional outgoing recovery

Only use the recovery mode after separate authorization and review of the
specific source, version, rights, attribution, and destination for each record.
Reserve one writer per node. The existing local lock and a head recheck reduce
conflicts but Drive does not provide an atomic compare-and-swap here. Keep the
original release, config, and manifest pins for rollback. No installer or
scheduled invocation selects this mode by default.

The pinned runtime accepts `sync --publish-limit N --recovery-plan PATH
--recovery-sha256 DIGEST` on a cache with a positive bounded lock wait and
existing cache and hub heads. This is a **write operation**. The digest is a
separately checked SHA-256 of the exact private file, never an inferred grant
of permission. Use an absolute path, an owned 0600 file and an owned 0700
directory. The plan uses the runtime's canonical `encoded` JSON with exactly
these fields.

| Field | Required value |
| --- | --- |
| `schema_version` | Integer 1 |
| `node` | Cache node name |
| `config_sha256` | SHA-256 of `encoded(validate_config(config))` including defaults and release |
| `base_records` | All record hashes in the reviewed nonempty cache manifest |
| `approved_records` | Nonempty ordered list of reviewed outgoing hashes |

Lists must be distinct internally and disjoint. Keep both fixed across retries.
Any missing baseline entry or unplanned addition to the cache head stops the
run. A conservative metadata check requires open access, a source URL and an
explicit recognized CC BY 4.0 or CC0 label. Other terms require separate
review. The audit does not create a plan.

Start with a separately approved single record and limit one. Confirm remote
bytes, record, manifest, head and receipt before considering further work.
The queue skips incoming work and unlisted records. It verifies detached
content before reuse and checks local canonical records and provider hashes
and sizes for the entire inherited cache baseline and any already advertised
plan records on retry. A failed readback requires a fresh
inspection. Never delete detached files or restore a stale head.

Receipts have scope `approved-outgoing`. Inspect `plan_sha256`,
`verified_prior_records`, `added_to_manifest`, `recovery_remaining` and
`excluded_outgoing`. In this scope `ok` means the reviewed list is complete.
The regular transfer queues can still have work. Stop invoking recovery to
leave it. Existing release pins and schedules need no change for testing.

## Account and folder setup

Choose a dedicated Drive folder with appropriate private permissions. Record
its exact folder ID, rather than selecting a folder by a potentially duplicated
display name. These scripts never create sharing permissions or invite anyone.

Install rclone on each participating host and authenticate each host separately.
`scripts/adhoc/install_rclone_user.py` can install a pinned official macOS binary
in a user directory after checking its published archive checksum; it defaults
to a plan and refuses an existing target.

Use a separate rclone configuration, mode `0600` inside a directory with mode
`0700`, containing exactly one Drive remote. The runtime checks its provider,
scope, folder ID and optional shared-drive ID. It rejects service-account,
impersonation and endpoint overrides. OAuth tokens remain mutable so rclone can
refresh them; tokens are never included in receipts or source pins.

The folder binding restricts this tool's operations. It is not a folder-scoped
Google permission: a folder created outside rclone generally needs the broader
`drive` OAuth scope. The user reviews and completes Google's consent screen.
`drive.file` only sees files authorized to that OAuth application; it does not
automatically grant access to an existing folder. See the official
[rclone Drive scope documentation](https://rclone.org/drive/#scopes).

`scripts/adhoc/prepare_drive_oauth_app.py` prepares a new private profile from
explicit existing OAuth application settings. Its default mode excludes user
tokens, suitable for preparing another host's fresh sign-in. The explicit
`--reuse-session` mode is only for another profile on the same host. Never copy
a profile made with that mode to another machine. Existing destinations are
refused. Sign-in itself remains a human action.

## Binding and installation

Keep the deployment JSON outside public Git. Required fields are
`schema_version` (1), `role` (`hub` or `cache`), `node`, `hub`, `peers`, `root`,
`rclone_binary`, `rclone_sha256`, `rclone_config`, `remote`, and `folder_id`.
The hub has `hub: null` and an explicit worker-name list in `peers`; each cache
names its hub and has an empty `peers` list. Paths must be absolute. The store
must already exist and pass validation. Resolve a symlinked rclone launcher to
its ordinary binary and record that binary's SHA-256.

The installer computes `release` from the captured transport and store sources;
a supplied value must match. It creates a separate immutable release containing
exactly those two files. Defaults bound each object to 256 MiB, the catalog to
32 MiB, a run to 1 GiB and five minutes, and retain 1 GiB of free disk space.
Large collections need an explicitly reviewed protocol extension; an incomplete
transfer is not reported as a complete catalog.

### Qualify a receive-only schedule

Choose this path when publication requires separate approval. Keep the old
job definition and configuration backed up. Plan first, then unload the
idle old job and retain its plist outside the automatic loading directory
before preparation. Use the same installation root throughout.

```bash
/usr/bin/python3 -E -s -B scripts/install_literature_drive.py \
  --config private/drive-binding.json --receive-limit 1
/usr/bin/python3 -E -s -B scripts/install_literature_drive.py \
  --config private/drive-binding.json --receive-limit 1 --prepare
```

Set `drive_release` and `drive_config` from the preparation receipt. Run
the exact candidate once with the intended job environment and lock.

```bash
/usr/bin/python3 -E -s -B "$drive_release/literature_drive_transfer.py" \
  --config "$drive_config" receive --limit 1
```

Check the incoming-only receipt, the new local record, any required
abstract, the unchanged remote cache head and zero uploads. A settled
snapshot with no incoming work cannot demonstrate an import. After approval,
use the same installer command with `--receive-limit 1 --apply` in place of
preparation. Verify the loaded arguments and the first scheduled receipt.
Stop here for a receive-only installation. The following publishing examples
and the separate checkpoint trial helper can write to the remote library.

### Qualify a publishing schedule

```bash
# Read-only validation and plan.
/usr/bin/python3 -E -s -B scripts/install_literature_drive.py \
  --config private/drive-binding.json

# Prepare the exact release/configuration without enabling a schedule.
/usr/bin/python3 -E -s -B scripts/install_literature_drive.py \
  --config private/drive-binding.json --prepare
```

Use the exact release and installed configuration paths from the result. First
run one selected record through the same interpreter, runtime, credentials and
environment intended for recurring work:

```bash
/usr/bin/python3 -E -s -B "$drive_release/literature_drive_transfer.py" \
  --config "$drive_config" sync --record-sha256 "$record_sha256"
```

Verify the cloud bytes and the hub's persisted object and record. Test a cache's
catalog before downloading the payload, then its explicit `get`. A synthetic
canary proves protocol behavior; it cannot establish cloud authentication,
VPN routing or provider permissions. A real canary must establish those parts.

For the scheduled path, run one pending unit with the same release, folder,
interpreter and environment using `sync --publish-limit 1`. Verify the
receipt, persisted records, exact payloads and cumulative head. The installer
defaults to one unit per interval. To drain a larger queue, choose a measured
limit from 1 through 100, allowing time for catalog inspection and per-unit
readbacks. Pass the same `--publish-limit N` to installer plan, prepare and
apply. A later scheduled run resumes from verified data after a timeout.

Periodic sync waits for the existing exclusive lock for up to
`lock_wait_seconds` (default 330, allowed range 0 to 600). A value of
zero keeps immediate refusal. A waiting process neither removes the lock
nor interrupts the owner. The transfer clock starts only after acquisition.
Allow time for local validation, the lock wait and the transfer itself
when choosing a schedule. Direct lookups, selected records and plain sync
still refuse a busy lock immediately.

To test an isolated candidate before changing a schedule, run
`scripts/adhoc/trial_drive_checkpoint.py` with `--trial` pointing to a
new private directory. Run `plan`, `stage` and `check` first. The helper
uses the current schedule's configuration and the same store and authentication
paths. It creates an immutable trial release and a private configuration.
It never loads or unloads an agent. Select the overall transfer budget
with `--budget` during planning and staging (default 900 seconds for this
trial). The production default remains 300 seconds.

With authorization for live publication, run `one` and verify its receipt,
then run `ten` with the same directory. Each run advances the actual
library. A first checkpoint may restore a prior publication without adding
a record. Inspect partial progress before any retry. The helper refuses to
overwrite captured output. Use `scripts/adhoc/verify_drive_trial.py --trial`
with the same directory for a separate check of the manifest changes and
local objects. Activation remains a separate decision.

After the real canary passes, apply the installer to the same candidate JSON.
Apply requires the matching prepared source, configuration and schedule pin;
it does not itself attest that the cloud canary succeeded.
This loads `org.xmechbay.literature-drive` with a 15-minute schedule and an
initial run. For an upgrade from a plain-sync or bounded schedule, unload
this job and retain its owned plist outside LaunchAgents before preparing.
The preparation receipt pins the exact new schedule options. Configuration and
plist replacements made while unloaded receive adjacent backups.

## Retrieval and health

```bash
/usr/bin/python3 -E -s -B "$drive_release/literature_drive_transfer.py" \
  --config "$drive_config" get --id "$source_identifier" --kind artifact
```

Specify `--sha256` when an identifier has multiple content versions. Verified
local objects can be returned without network access. Missing objects use the
verified Drive transfer path. Each store keeps a private
`.drive-transfer/status.json` receipt; inspect its completion status and scope
before claiming synchronization succeeded. A loaded job or a successful process
launch is not proof that bytes were transferred.

On failure the CLI writes a JSON event to standard error with a timestamp,
operation, phase and reason. Once the state directory has passed validation,
failed attempts also have private files under `.drive-transfer/failures/`.
Only the current owner writes `status.json`. A lock timeout has its own
file and leaves that owner's receipt untouched. Configuration failures
before a trusted directory is available are reported on standard error.
Receipts include the measured wait, transfer call counts and verified
checkpoint totals when available. Provider stderr and command arguments
stay out of these diagnostics.

For a slow selected publication on an updated cache, inspect
`lock_wait_seconds`, `transfer_seconds` and `transfer_calls` in the
single-record receipt. The cache reads both manifests and opens only
the selected record and payload.

A [cold cache lookup](#resuming-a-cache-lookup) limits new record reads
per attempt. A selected operation on the hub or an older cache release
can still read every missing catalog entry. To estimate
this cost, run `scripts/adhoc/measure_drive_fanout.py --config` with the
installed binding. Use `--plan` first. The read-only probe counts missing
entries per node and times one record read. The same record in multiple
manifests can cost several reads. Together these reads can exhaust the
run budget even when each finishes within its own timeout.

To stop scheduled Drive transfers, boot out only its dedicated LaunchAgent.
Keep source objects, catalogs, OAuth profiles and prior immutable releases;
stopping the schedule does not remove data or alter the existing SSH service.
