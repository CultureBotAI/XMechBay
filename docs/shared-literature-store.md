# Shared publication store

Each participating Mac has a private local `~/Literature` directory. One Mac is
the hub: it retains complete publication objects acquired on any participating
worker. Each worker receives the whole metadata catalog and abstract objects.
PDFs, full text and supplements download from the hub only when requested. A
worker's new acquisitions upload to the hub on its next successful sync.

This is a local object store replicated over existing SSH access. It does not
mount a network filesystem, synchronize a live Zotero/SQLite database, replace
an existing reference manager, or remove original downloads and caches. It
does not discover publications or obtain publisher credentials. Existing
acquisition tools continue to retrieve and validate a publication before an
explicit import.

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

Set `literature_release` to the exact release directory from the installation
receipt and `literature_config` to its installed `config_path`. These are shell
variables for the examples, not global environment changes. Use the actual
configured data root in place of `"$HOME/Literature"` if it differs.

```bash
# Import a previously acquired and validated local PDF. The original remains.
/usr/bin/python3 -B "$literature_release/literature_store.py" \
  --root "$HOME/Literature" add acquisitions/example.pdf \
  --id doi:10.1234/example --kind pdf --media-type application/pdf \
  --rights open-access --source-url https://example.invalid/article

# Search the local catalog, including objects not downloaded here yet.
/usr/bin/python3 -B "$literature_release/literature_store.py" \
  --root "$HOME/Literature" list --id doi:10.1234/example

# Upload complete local additions, then refresh the catalog and abstracts.
/usr/bin/python3 -B "$literature_release/literature_sync.py" \
  --config "$literature_config" sync

# Fetch a PDF from the hub only if absent; print its verified local path.
/usr/bin/python3 -B "$literature_release/literature_sync.py" \
  --config "$literature_config" get --id doi:10.1234/example --kind pdf

# Verify local objects and enumerate catalog entries with missing objects.
/usr/bin/python3 -B "$literature_release/literature_store.py" \
  --root "$HOME/Literature" verify
```

For multiple content versions, repeat `get` with the selected `--sha256` from
`list`. Use the printed object path with `open -a Preview <object-path>` for a
PDF; the hash filename does not need a `.pdf` extension. The store module also
has `get`, but it resolves local objects only and never downloads. Use the sync
module's `get` for on-demand access. Keep an acquisition in its durable original
location until its bytes and central copy have been verified; importing does
not authorize cleanup.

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
