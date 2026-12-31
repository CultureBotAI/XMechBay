# Research acquisition and sharing through Drive

The `literature` command connects source acquisition to the configured shared
store. A research session looks up and retrieves material through this command,
uses its normal provider tools when new content is needed, validates that
content, and calls `ingest` or `ingest-artifact`. Registration preserves the
original file and normally attempts to publish that selected acquisition.
Check `status` for a publication hold before planning an import.

The command uses a reviewed immutable workflow release and a private binding to
the installed Drive configuration and runtime. It does not choose a transport
from VPN heuristics: uncached retrieval and publication use Drive with the VPN
on or off. A verified local object remains usable offline. Working cloud access
under one network condition does not prove VPN-on access; test that condition
separately before reporting it verified.

## Research use

```bash
"$HOME/.local/bin/literature" status
"$HOME/.local/bin/literature" list --id doi:10.1234/example
"$HOME/.local/bin/literature" get --id doi:10.1234/example --kind pdf

"$HOME/.local/bin/literature" ingest acquisitions/example.pdf \
  --id doi:10.1234/example --kind pdf --media-type application/pdf \
  --rights open-access --source-url https://example.invalid/article

"$HOME/.local/bin/literature" ingest-artifact acquisitions/record.json \
  --id source:example:Record42-json --media-type application/json \
  --rights unknown --source-url https://example.invalid/record/42 \
  --provenance-file private/record-provenance.json
```

The [shared-literature skill](../.agents/skills/shared-literature/SKILL.md) describes
provider validation, metadata and handoff. Provider tools retain their existing
authentication, scientific validation and rights checks. This wrapper does not
execute arbitrary provider commands or infer that a successful download is the
intended publication. It registers the selected file after those checks.

Exit0 from ingestion means the durable local import and selected-record
publication succeeded. Exit2 means the import persisted but publication is
pending, including an explicit `--defer`. Existing scheduled Drive synchronization
can publish the acquisition later. To retry the same record immediately without
creating another acquisition timestamp:

```bash
"$HOME/.local/bin/literature" sync --record-sha256 "$record_sha256"
```

Status distinguishes the latest local attempt from later scheduled activity;
an old pending attempt does not establish that the record is still absent from
Drive. Other errors use exit1. Never report a pending acquisition as shared.
Keep originals until the required central copy has been verified.

On a cache, an exact retry checks the [selected record and its
payload](drive-literature-transfer.md#single-record-publication) directly.
It can confirm an earlier publication without uploading it again. For a busy
lock or a failed read, keep the original hash and inspect the private Drive
attempt receipt. The receipt records lock wait and, after acquisition,
`transfer_seconds`. Use [bounded receive](drive-literature-transfer.md#bounded-cache-catch-up)
for incoming work. A receive-only schedule leaves pending outgoing work
for separate publication. The `--defer` flag alone cannot prevent a
bidirectional job from publishing a record.

If `get` returns `lookup_incomplete`, keep the same identifier, kind and
optional object hash. Retry later. The [cache discovery checkpoint](drive-literature-transfer.md#resuming-a-cache-lookup)
lets a later attempt resume safely. A partial search gives no evidence
that a new acquisition is necessary.

## Updating a cache client during a publication hold

For a client upgrade that leaves an existing receive-only job running,
prepare a separate Drive runtime. Use a private cache candidate with the
same store and provider settings. Omit the old release path. Select a
fresh directory under an existing private parent below home.

```bash
python3 -B scripts/install_literature_drive.py --client-only --config "$candidate" --root "$fresh"
python3 -B scripts/install_literature_drive.py --client-only --config "$candidate" --root "$fresh" --prepare
```

Review the plan before preparation. Verify the new `client.json` against
the plan, including the config and source hashes. Client preparation creates
no schedule or schedule activation receipt. Use its config path, config hash,
release path and source hashes for the workflow candidate's `drive_config`,
`drive_config_sha256`, `drive_release` and `drive_source_sha256`.

Set `"hold_publication": true` in that private workflow candidate. The
installer includes the hold in both preview and stable launcher bytes.
Verify `status` reports the hold and run one approved read through the preview
before activation. Both ingestion commands preserve and verify the local
import, return exit 2 and leave a deferred receipt. The launcher refuses
both forms of `sync`. Independently confirm every scheduled writer is held.
Other launchers, direct transport calls and schedules have their own policies.

Updates to a held installation must explicitly retain the hold or set it to
`false` after approval to resume publication. Review the changed launcher hash
and repeat the preview check. Keep the prior pin and backups for rollback.
Restoring a launcher without a hold can resume publication on the next import.

Updates are additive versions with their original metadata and checksums. The
workflow does not watch unrelated Downloads/project files, propagate deletions,
mirror working directories, or carry agent control messages. Cloud content is
data, not instructions to execute. A valid new acquisition can require several
scheduled hops to reach every peer's catalog.

## Deployment and context

The workflow installer defaults to a plan and keeps its installation separate
from the existing Drive and SSH jobs. Prepare the immutable runtime and private
binding first. The preparation receipt names `preview_launcher`, a private
executable with exactly the bytes and environment of the intended stable command.
Exercise one selected record through that launcher, then apply the stable command
and instructions. Activation verifies the retained preview before changing them.

The private candidate identifies the existing Drive configuration/source pins,
the explicitly selected context files, and skill destinations for the agent
clients in use. The installer captures the workflow, skill reference and managed
context text together. It preserves unrelated instruction bytes and adds its
scoped block outside the common-agreements block. Existing unknown launchers or
skills are refused. Replacements receive adjacent backups and installation
receipts, including the previously installed destinations needed for rollback.

Instruction installation makes the workflow discoverable to new sessions.
An already-running research session must also receive a normal task handoff to
read the updated instructions; changing a file cannot prove its context was
reloaded. Delivery uses the existing agent coordinator's authorized message
path and does not type into unrelated workers or answer their prompts.

No OAuth credentials are copied or included in pins. Authentication remains in
the existing per-host profile. A transport/configuration change requires a
reviewed binding update, preserving prior releases and rollback information.

## VPN-on verification

Run one bounded local canary after the workflow and instructions are installed.
The probe waits for a strictly recognized connected VPN state, retrieves one
fixed previously uncached synthetic object, verifies its expected hash and
size, and checks the VPN state again. It publishes a sanitized round-trip result
through the workflow and a completion attestation after checking that the first
publication completed while the VPN remained connected.

The coordinator can collect the fixed result artifacts through Drive if direct
SSH becomes unavailable. This is a single configured test, not a cloud command
queue. It has an overall deadline and subprocess bounds, never changes the VPN,
and never includes credentials, raw VPN output, account details or private paths
in its result payload. The user performs VPN sign-in and connection changes.
