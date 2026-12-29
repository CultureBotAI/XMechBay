# Upgrade a running literature service

Use [upgrade_literature_service.py](../scripts/adhoc/upgrade_literature_service.py)
for an existing macOS hub with the standard service wrapper, one 64-record
page, a ten-record limit and a 120-second interval. The
[initial rollout](drive-literature-transfer.md#optional-macos-qualification-tools)
has a different predecessor. An upgrade changes only the worker generation,
launcher, job and log paths. It keeps the shared transfer lock, original
deferred-import delegate, store, runtime, configuration, queue and history.

## Prepare a private plan

Use a dedicated checkout at the reviewed public commit. Keep the checkout,
predecessor, deployment records and all backups available through recovery.
In a private directory create an owner-only JSON object (mode 0600) containing
the following lowercase SHA-256 digests. Compare them to independent deployment
records and the reviewed target. Computing new values from unchecked live
files alone would authorize any intervening change.

| Key | Bytes to verify |
|---|---|
| `cli`, `plist` | Current service launcher and LaunchAgent file |
| `worker`, `binding` | Active worker script and its binding JSON |
| `config` | Existing service Drive configuration JSON |
| `legacy` | Original non-service command for manual sync and deferred ingestion |
| `driver`, `store` | Both files from the immutable Drive release named in the configuration |
| `target` | Reviewed candidate worker script in the upgrade checkout |

Never put credentials or the contents of the authentication file in the pins.
Retain the pins for rollback. Choose a fresh alphanumeric attempt of at most
32 characters. The default action checks the current job and prints the
proposed release without contacting Drive, staging files or changing launchd.

```bash
tool=scripts/adhoc/upgrade_literature_service.py
pins="$PWD/.local/records/upgrade-pins.json"
attempt=ExampleA
/usr/bin/python3 -E -s -B "$tool" --pins "$pins" --attempt "$attempt" plan
```

For each subsequent step use the same command and replace `plan` with the
action below. Each action runs separately. Check the persisted result and
exit status before continuing. Stage and trials require operational approval.
Activation and rollback require their own decisions.

## Qualify one generation

1. Run `stage` to write a fresh private attempt. The worker and its new
   binding use the existing runtime and original legacy command. Keep all
   attempt files under the private service base.
2. Run `cached` and `queue`. The client runs with network access denied.
   Check that cached bytes match and that two requests produce a single
   queue entry. If there is no eligible indexed peer record, wait. Never
   remove local data to manufacture an eligible record.
3. Choose an idle window with no other transfers or unresolved publication
   intent. Run `trial one` then `verify one`. A trial runs a separate
   one-shot job and writes to the real shared library. Verification reads
   Drive and checks membership, canonical records, local bytes and remote
   payloads. The one new record must match the queued request. If the
   original schedule served it first, preserve the evidence and start a
   fresh attempt with another eligible record. Run `resolved` and confirm
   that the queued record is available.
4. Run `trial ten` and `verify ten` only after the first trial and probes
   succeed. The second verification checks both batches for preserved
   membership and distinct additions. Wait for sufficient eligible work.
   Inspect any short batch or blocked record before starting a fresh attempt.
5. Run `preflight` while idle. Check the live pins, zero blocked records,
   proof counts, free transfer lock and absence of an open publication intent.
   It leaves the loaded job, launcher and schedule in place.

## Switch and observe

With explicit approval, run `activate` once. A separate lock in the service
installation directory serializes activation and rollback across attempts.
Under the transfer lock the helper checks identity and idle state, saves adjacent
`.bak-service-upgrade-YYYYMMDD` copies, and writes the private
`upgrade.json` journal before unloading. It checks the expected bytes on
both replacements, then releases the transfer lock before bootstrapping
the candidate so its immediate worker can run. It verifies the loaded job
and records `activation.json`. An existing mismatched backup stops activation.
Preserve it and investigate.

Run `installed` to read back the previously queued object through the live
command. Check the first two scheduled receipts. Compare the launcher and
job hashes with activation, confirm cached lookup and manual delegation,
and inspect waits, blocked records, failures, pending work and membership.
Use the observer at one and eight hours. Its optional `--audit` contacts Drive
and requires an idle job.

```bash
/usr/bin/python3 -E -s -B scripts/adhoc/observe_literature_service.py \
  --attempt "$attempt" --upgrade-pins "$pins" --hours 1
```

## Recover after an interruption

If activation fails after journaling, the helper allows up to 950 seconds
for the identified candidate to finish its initial run. It holds only the
operator lock during this wait. Recovery reacquires the transfer lock and
checks identity, pins, idle state and publication intent again before
switching files. It releases the transfer lock before loading the predecessor.
Manual rollback requires an idle window immediately. A busy or unfamiliar job, a
changed file, an open publication intent or an uncertain launchd state
requires inspection. Keep all evidence, wait for an idle window and resolve
the discrepancy before using `rollback` with the original pins and attempt.
Recovery checks the journal and both adjacent backups. It can resume
between replacements or after an interrupted bootstrap even if the staged
worker is missing. An unknown generation is never unloaded.

Confirm the predecessor's loaded arguments, both restored hashes, a cached
read and its next receipt. Preserve all publications and queued work.
Do not rewind Drive, remove locks or reuse a consumed attempt.
