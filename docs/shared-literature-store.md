# Shared publication and source store

Each participating Mac has a private local `~/Literature` directory. One Mac is
the hub: it retains complete source objects acquired on any participating
worker. Each worker receives the whole metadata catalog and abstract objects.
PDFs, full text, supplements and generic source artifacts download from the hub only when requested. A
worker's new acquisitions upload to the hub on its next successful sync.

The [research workflow](literature-workflow.md) uses a stable `literature` command
and the configured Drive transport to register, publish and retrieve material.
The store also supports a separately configured SSH transport. It does not
mount a network filesystem, synchronize a live Zotero/SQLite database, replace
an existing reference manager, or remove original downloads and caches. It
does not discover publications or obtain publisher credentials. Existing
acquisition tools continue to retrieve and validate source material. The research
workflow then registers the selected result and publishes it as part of acquisition.

The [Google Drive transport](drive-literature-transfer.md) uses the same store
format when machines cannot reach each other directly. It has separate
authentication, immutable runtime and scheduling, and can coexist with SSH.

## Identity and storage

The catalog records normalized DOI, PMID or PMCID identifiers, payload kind,
MIME type, size, SHA-256, acquisition time, source URL, rights and optional title
and license text. Supply aliases only when their relationship is known; the
store does not infer them. Source URLs must contain no credentials, query or
fragment. An empty source URL supports a local acquisition without retaining
its original filesystem path. Do not put keys, personal paths or contact
information into free-text provenance fields.

Objects live at `objects/sha256/<first-two-hex>/<sha256>` and have no extension;
MIME type is retained in the catalog. Identical bytes share one object. Different
versions of the same publication remain distinct, and a lookup with multiple
content versions requires `--sha256`. The store verifies persisted bytes and
hashes; provider response validation and scientific interpretation remain with
the acquisition workflow. Rights and license fields record provenance, not a
grant to redistribute licensed text. Stores and configuration stay private.

The hub accepts acquisition records only with complete verified objects. A
worker may intentionally have metadata for objects absent locally; `verify`
reports those missing objects without treating a catalog-only cache as corrupt.
Sync is additive. It does not propagate deletion, evict downloaded objects or
discard conflicting versions. Further sync runs may be needed to distribute
an acquisition to every peer.

## Generic source artifacts (record schema v2)

Use the same store and service for API JSON, SDF structures, TSV tables, HTML
pages and other explicitly selected evidence files. The bytes remain unchanged;
`kind` is `artifact`, and the MIME type distinguishes representations. Generic
records use schema version 2 and exactly one identifier of the form
`source:<namespace>:<opaque-key>`. The namespace is 1–64 lowercase ASCII letters,
digits, dots, underscores or hyphens, starting with a letter or digit. The key
is case-sensitive, 1–1024 characters, starts with a letter or digit, and permits
ASCII letters, digits and `._~:/%+-`. Choose a stable public provider/request
identifier with an explicit representation suffix, such as
`source:example:Record42-json`. It names a retrieval or artifact family; it does
not assert chemical, biological or publication identity equivalence. No aliases
are inferred or accepted for these records.

Version 2 retains the original 11 record fields and adds exactly one
`provenance` object. `acquired_at` is the time of entry into this store. The
actual retrieval time and source modification time are separate fields; leave
them `null` if unknown instead of inventing historical dates. A private,
explicitly prepared provenance file has this exact shape:

```json
{
  "provider": "Example provider",
  "dataset": "Synthetic source records",
  "dataset_version": "2026.1",
  "retrieved_at": "2026-01-02T03:04:05Z",
  "source_modified_at": null,
  "request": {
    "method": "GET",
    "parameters": {},
    "body_sha256": null,
    "summary": "Public record 42 in JSON representation"
  }
}
```

All fields are required, with empty strings allowed for unknown dataset/version
or summary. `provider` is nonempty and at most 80 characters; dataset/version
are at most 200 each, and summary at most 1000. Acquisition time and non-null
source timestamps use UTC `YYYY-MM-DDTHH:MM:SS[.ffffff]Z`. The optional fraction
has one to six digits. Validation preserves the original precision and bytes.
Check legacy catalogs for other timestamp formats before upgrading readers.
The request method is `GET`, `POST` or
`LOCAL`. The optional body digest is 64 lowercase SHA-256 hex characters; it
records the digest of a caller-selected public request body, never the body
itself. `LOCAL` requires empty parameters and a null body digest.

Parameters are an explicitly selected public descriptor, never a captured raw
query. Only `id`, `accession`, `query`, `format`, `page`, `offset`, `limit`,
`version` and `dataset` are allowed, with string values of at most 1024
characters. There are at most 16 entries (currently at most nine distinct
allowlisted names). Source URLs remain queryless and have no credentials or
fragment. No headers, cookies, environment values, email addresses, personal
paths or credentials belong in these descriptors. Structural checks reject
unknown fields and known private-looking patterns, including common encoded
forms; these checks cannot prove arbitrary free text is public. The caller
must select and review safe public metadata. A digest/summary may intentionally
omit details needed to reproduce a sensitive request; do not claim full
reproducibility when the descriptor is incomplete.

Import only bytes already acquired under the applicable rights, and supply
`--rights` explicitly. The original file remains:

```bash
"$HOME/.local/bin/literature" ingest-artifact acquisitions/example.json \
  --id source:example:Record42-json --media-type application/json \
  --rights unknown --source-url https://example.invalid/record/42 \
  --provenance-file private/example-provenance.json

"$HOME/.local/bin/literature" get \
  --id source:example:Record42-json --kind artifact
```

`Store.import_artifact(...)` is the equivalent Python API; `Store.import_file`
and the existing `add` CLI continue to create publication-only version 1
records. Multiple byte versions under one source identifier are retained and
require an explicit object SHA-256 at retrieval. Payload validation, scientific
interpretation and licensing checks belong to the acquisition workflow. Raw
responses and private provenance files stay outside public Git.

## Reader compatibility and bounds

The upgraded reader accepts both record schemas without rewriting any version
1 record, canonical bytes or hash. Inventory envelopes remain version 1 and
advertise `record_schema_versions: [1, 2]` separately. A missing advertisement
means publication-only version 1. Both hub and cache validate the incoming
catalog and peer support for the local catalog snapshot before transferring
objects or catalog additions. Unsupported incoming record versions, or sending
version 2 to a version 1 peer, fail with an upgrade error. Concurrent hub
acquisitions outside that checked snapshot wait for the next sync.

Upgrade every reader and each pinned peer/gate runtime path before the first
production version 2 import. First verify existing version 1 hashes, then run
one synthetic artifact through the actual scheduled environment, including
metadata-only replication, on-demand retrieval, upload and exact byte checks.
Only then import production artifacts. Old readers cannot open version 2
catalogs. Once version 2 data exists, rollback must use a reader that still
supports version 2; restoring an old binary/config is not a valid rollback,
and deleting new records to make it work violates append-only preservation.

Each canonical record and provenance-file input is bounded to 64 KiB. The
complete serialized inventory/catalog transfer is bounded to 32 MiB; there is
no catalog pagination. The configurable object maximum is at most 256 MiB.
Run byte/time limits and minimum free space further bound transfers. Full
catalog replication therefore has a finite capacity: a larger catalog requires
a separately reviewed protocol extension, not a silent partial view. These
limits do not automatically shrink or delete existing data. Local imports do
not impose the transport object limit. A hub can share metadata for an oversized
PDF and verify its local copy on replay. The size limit still prevents transfer
of the PDF itself.

## Private configuration

Keep configuration outside public Git. The following is a template: replace
every angle-bracket placeholder with a reviewed absolute path before use.
JSON does not expand `~` or shell variables. Use the same local `~/Literature`
location on each Mac, expanded for that Mac's login account.

```json
{
  "schema_version": 1,
  "role": "cache",
  "root": "<absolute local Literature path>",
  "hub": {
    "name": "hub",
    "host": "hub.example.invalid",
    "root": "<absolute Literature path on hub>",
    "python": "/usr/bin/python3",
    "script": "<absolute pinned release path on hub>/literature_sync.py"
  },
  "peers": [],
  "timeout_seconds": 60,
  "max_object_bytes": 268435456,
  "min_free_bytes": 1073741824,
  "max_run_bytes": 1073741824,
  "run_timeout_seconds": 300
}
```

For the hub, set `role` to `hub`, `hub` to `null`, and put worker peer objects
in `peers`. Each peer has a unique name, a bare SSH hostname or alias, and its
own absolute root, interpreter and deployed script paths. The optional
`known_hosts_file` is an absolute path to an existing private host-key file;
otherwise SSH uses its normal trust configuration. Batch SSH uses strict host
checking and cannot ask for passwords or approve new host keys. The installer
does not configure credentials, host trust or remote access.

The byte and time budgets bound each peer interaction/run; objects above the
configured maximum are deferred. Failed or unreachable peers produce a nonzero
sync exit and a private `~/Literature/.sync-status.json` receipt. Per-peer
`last_success_at` survives later failed attempts. Inspect that receipt before
assuming the catalog is current; a loaded LaunchAgent alone does not prove sync
success. Periodic scheduling retries later without `KeepAlive` or a tight loop.

## Installation and canary

Run the installer from a reviewed source checkout as the intended macOS GUI
login user. The default is a plan with no filesystem or launchd changes:

```bash
/usr/bin/python3 -B scripts/install_literature_sync.py \
  --config private/sync-config.json
```

Its default installation base is
`~/.local/share/xmechbay/literature-sync`; `--root` selects another private
installation base, separate from the configured data root. The plan identifies
the release path, source hashes, installed config and LaunchAgent plist.
Retain this output privately. Resolve peer script paths to the exact releases
deployed on those peers.

Before production rollout, test one synthetic publication through the pinned
release with the intended interpreter, configuration and launcher environment.
Verify nonempty persisted catalog/object bytes and hashes, catalog-only PDF
behavior before `get`, on-demand retrieval, and a worker acquisition returning
to the hub. `scripts/adhoc/canary_literature_sync.py` can exercise these data
operations through real same-host SSH using a reviewed source/release directory
and a new private output directory. It snapshots the two source files into a
private immutable release before execution, records their initial hashes and
checks the pin before and after every command. It does not prove another host's reachability or
the LaunchAgent's execution environment. Those need a canary through the actual
installed job before enabling multiple production peers. Retain failed canary
evidence and retry the canary after a fix.

After the plan and applicable canary have passed, explicit apply installs and
starts the schedule:

```bash
/usr/bin/python3 -B scripts/install_literature_sync.py \
  --config private/sync-config.json --apply
```

Apply uses `Store.init()` to create the data layout. Existing roots must already
be private; the installer refuses symlink paths and unexpected/public existing
directories instead of changing their permissions. Installation and data roots
must be disjoint. Planning and apply reject equality or nesting in either
direction, including case/Unicode spelling variants and existing directory
identity aliases. This deliberately also refuses case/Unicode variants on a
case-sensitive filesystem; choose clearly different sibling directory names.

Data and installation roots use mode `0700`; installed config, plist, logs and
receipts use `0600`.
Each content-addressed release contains exact copies of `literature_store.py`
and `literature_sync.py`, with files `0444` inside a `0500` directory. Existing
release bytes are verified and never overwritten. `-B` avoids bytecode writes.

The LaunchAgent is `org.xmechbay.literature-sync`, under the login user's
`Library/LaunchAgents`. It uses `RunAtLoad` and a 900-second interval; change the
interval with `--interval` (300–86400 seconds). Its command is exactly:

```text
/usr/bin/python3 -B <pinned-release>/literature_sync.py --config <installed-config> sync
```

Apply verifies the loaded job's plist, release and config identity and writes
`installation.json` in the installation base. Actual sync outcomes are in the
store's `.sync-status.json`; stdout/stderr logs are under the installation
base's `logs/`. A failed bootstrap or identity check returns an error and retains
the installed files and backups for diagnosis; it does not claim successful
activation or automatically stop a job.

## Daily commands

Install the [stable research workflow](literature-workflow.md) after the Drive
transport. Its private binding selects the reviewed transport and local root.
These commands use Drive for synchronization and uncached reads without
depending on the session's shell PATH or direct SSH connectivity.

```bash
# Register and publish a validated local PDF. The original remains.
"$HOME/.local/bin/literature" ingest acquisitions/example.pdf \
  --id doi:10.1234/example --kind pdf --media-type application/pdf \
  --rights open-access --source-url https://example.invalid/article

# Search the local catalog, including objects not downloaded here yet.
"$HOME/.local/bin/literature" list --id doi:10.1234/example

# Upload complete local additions, then refresh the catalog and abstracts.
"$HOME/.local/bin/literature" sync

# Retrieve through Drive only if absent; return its verified local path.
"$HOME/.local/bin/literature" get --id doi:10.1234/example --kind pdf

# Verify local objects and enumerate catalog entries with missing objects.
"$HOME/.local/bin/literature" verify
```

For multiple content versions, repeat `get` with the selected `--sha256` from
`list`. Use the printed object path with `open -a Preview <object-path>` for a
PDF; the hash filename does not need a `.pdf` extension. The low-level store module
also has `get`, which resolves local objects only. The stable workflow's `get`
uses the configured Drive path for on-demand access. Keep an acquisition in its durable original
location until its bytes and central copy have been verified; importing does
not authorize cleanup. Ingestion exits `2` when the local import persisted but
publication is pending; keep the source and report that state. The recurring
Drive job can retry it, or use `sync --record-sha256 HASH` for an explicit retry.

## Dedicated SSH service authorization

When a worker needs a new SSH identity for this service, use a dedicated key
whose private part stays on that worker. Do not grant it unrestricted shell
access to the hub. OpenSSH's `restrict` option disables forwarding, PTY requests
and user SSH startup hooks, but does not restrict the requested command by
itself. Pair it with the forced-command gate in `scripts/literature_ssh_gate.py`
(issue #45). The existing store, sync protocol and runtime release are unchanged.

Deploy the reviewed gate separately, for example under an absolute
`ssh-gates/<gate-file-sha256>/` directory. Verify its exact source hash and
readback; use a user-owned directory with mode `0500` and gate file `0444`.
Do not add the gate to an existing runtime release: that release must still
contain exactly its original two files. The configured runtime script must
point to `literature_sync.py` inside its content-addressed, user-owned `0500`
release; the gate rechecks both `0444` source files and the aggregate release
hash before every operation. Allowed stores must already exist as real,
user-owned `0700` directories without symlink ancestors.

The following authorization-line template is illustrative, not a command to
append automatically. Replace all example paths and the public-key placeholder
with the reviewed private deployment values, preserving one physical line:

```text
restrict,command="/usr/bin/python3 -I -B /example/ssh-gates/GATE_SHA/literature_ssh_gate.py --python /usr/bin/python3 --script /example/runtime/releases/RUNTIME_SHA/literature_sync.py --root /example/Literature" ssh-ed25519 PUBLIC_KEY literature-sync
```

The gate accepts only the exact existing peer command shape and the operations
`inventory`, `object-read`, `object-write`, and `records-write-complete`.
Object operations require one lowercase SHA-256 digest. Shell/subsystem
requests, alternate interpreters or releases, unlisted roots, extra arguments,
and incomplete-record writes are refused. The gate parses the requested
command without evaluating it, reconstructs fixed execution arguments, clears
inherited environment values, disables Python environment and user-site
injection, and closes descriptors other than protocol stdin/stdout/stderr.
Refusals do not print the original command or configured paths.

`--root` can be repeated for up to eight explicitly reviewed roots, allowing an
isolated synthetic canary and production store during setup. After verifying
the canary, tighten the authorization line to the production root only. Each
allowed root grants access to its complete publication store; this is not
per-article authorization. The gate neither installs keys nor changes SSH
daemon settings.

Back up the client's SSH configuration and the server's effective
authorized-keys file beside their originals before additive edits. Preserve
existing entries. Add the service public key with its forced command and use
an owner-only authorization file. Keep the service identity and authorization
files outside Git. A service-specific client alias can select the key and a
private known-hosts file containing a separately verified server public key:

```text
Host literature-hub
    HostName hub.example.invalid
    User example-user
    IdentityFile ~/.ssh/literature_sync_ed25519
    IdentitiesOnly yes
    BatchMode yes
    StrictHostKeyChecking yes
    UserKnownHostsFile ~/.ssh/literature_known_hosts
```

Place the alias before matching general defaults and inspect its effective
configuration; SSH identity-file entries can accumulate across matching
blocks. Use this alias as the hub's `host` in the worker's backed-up private
sync configuration. A private `known_hosts_file` in that configuration can
also pin the server trust used by the sync transport. Authentication must work
without prompts in the actual scheduled environment.

Canary one synthetic publication through the actual alias and forced command,
verify nonempty exact persisted bytes, and confirm that arbitrary commands and
alternate-root requests fail. Local gate tests alone do not establish SSH
authentication, authorized-key restrictions, or remote deployment. Revoke this
service's authorization by removing only its exact public-key entry after
preserving the current file; do not remove unrelated keys or publications.

## Updating or restoring an installation

An identical apply verifies the existing loaded job without rewriting files.
A changed config, release or plist is refused while that job is loaded. Arrange
an idle maintenance window, explicitly stop only this schedule, and re-plan
before applying an update. Do not unload a running transfer merely to satisfy
the installer.

Every changed existing config/plist is backed up beside the original as
`<name>.bak-literature-sync-<UTC timestamp>`, and the copied bytes are verified
before atomic replacement. Previous releases, data and backups remain. To
restore a reviewed version, stop this schedule when idle, preserve the current
config/plist, restore the matching adjacent backups, and bootstrap that plist
in the same user's GUI domain. Check the loaded release/config identity and a
fresh sync receipt. The installer provides no uninstall, deletion, automatic
rollback or credential changes.
