# Literature transfer through Google Drive

This optional transport connects existing private literature stores through one
Google Drive folder. Each machine makes outbound HTTPS requests; the machines do
not need to reach each other over SSH. The hub retains complete objects. Workers
receive the full catalog and abstracts, and retrieve PDFs and other source
artifacts on demand. The existing SSH transport can continue alongside it.

The transport publishes immutable objects and canonical records by SHA-256,
then a checksummed manifest, and finally that node's head pointer. Uploads are
read back and verified before publication succeeds. Imports verify sizes,
hashes and the existing store schema. Updates are additive: no remote deletion,
local eviction, original-source removal, or scientific evidence approval is
performed. Each node must have a unique configured name and one writer.

For a single-record sync, the transport verifies each participating head and
manifest. It resolves unrelated record hashes from matching canonical local
metadata when available and reads unknown records from Drive. The receipt
covers the selected record and its payload on Drive. It does not attest that
unrelated cached entries are still present remotely.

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

This optimization only reduces verification reads for already published records.
Publishing a local backlog still uploads and reads back each new record (and any
new payload) individually before updating the head. A large unpublished backlog
can therefore still exceed the run deadline. Failed runs do not claim a complete
publication; this change does not add publication batching or resume checkpoints.

A lookup for a new publication also reuses unrelated metadata from the local
catalog. It reads new matching records from Drive, checks for conflicting
versions and verifies the requested payload before accepting its citation.
A previously verified local record and payload can still be retrieved offline.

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

After the real canary passes, apply the installer to the same candidate JSON.
Apply requires the matching prepared source, configuration and schedule pin;
it does not itself attest that the cloud canary succeeded.
This loads `org.xmechbay.literature-drive` with a 15-minute schedule and an
initial run. The existing SSH LaunchAgent is unaffected. Existing loaded changes
are refused; stop this specific job before a reviewed update. Configuration and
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

To stop scheduled Drive transfers, boot out only its dedicated LaunchAgent.
Keep source objects, catalogs, OAuth profiles and prior immutable releases;
stopping the schedule does not remove data or alter the existing SSH service.
