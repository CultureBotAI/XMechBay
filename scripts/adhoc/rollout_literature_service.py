"""2026-12-26, optional hub rollout. Validate installed pins, stage
isolated releases and one-shot launchd trials. Output private logs, verified
receipts and reversible launcher backups. No credential copies or edits.
"""

import argparse
from functools import lru_cache
import json
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from trial_drive_checkpoint import check, installer, save, sha, SCRIPTS
from verify_drive_trial import verify_snapshots

HOME = Path.home()
BASE = HOME / ".local/share/xmechbay/literature-service-v1"
CLI = HOME / ".local/bin/literature"
PLIST = HOME / "Library/LaunchAgents" / (installer.LABEL + ".plist")
DOMAIN = "gui/" + str(os.getuid())
LABEL = installer.LABEL
PY = [installer.PYTHON, "-E", "-s", "-B"]
ENV = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
BASELINE = SCRIPTS.parent / ".local/records/service-baseline.json"
SOURCE = SCRIPTS / "literature_service.py"
raw = installer.read_file
CODE = raw(SOURCE)
ATTEMPT = BASE / "attempts" / "default"
ROOT = ATTEMPT / sha(CODE)
WORKER = ROOT / SOURCE.name
LEGACY = BASE / "original-launcher"
ORIGINAL = BASE / "original.plist"


@lru_cache(maxsize=1)
def baseline():
    """Read the private pins once per invocation, after CLI argument parsing."""
    installer.private_file(BASELINE)
    return json.loads(installer.read_file(BASELINE, 4096))


def select_attempt(name):
    """A fresh attempt isolates all proofs, logs and the rollback journal."""
    global ATTEMPT, ROOT, WORKER
    check(name.isascii() and name.isalnum() and len(name) <= 32, "Invalid attempt name")
    ATTEMPT = BASE / "attempts" / name
    ROOT = ATTEMPT / sha(CODE)
    WORKER = ROOT / SOURCE.name


def read(path):
    if path.name == "index.json":
        return json.loads(raw(path, 32 << 20))
    return json.loads(raw(path))


def create(path, data, mode=0o600):
    if not path.exists():
        installer.write_new(path, data, mode)
    check(raw(path) == data, "Unexpected file contents")


def original_inputs(original, launcher):
    """Check the prior job's own pins without loading the candidate."""
    old = raw(original)
    check(
        sha(old) == baseline()["plist"] and sha(raw(launcher)) == baseline()["cli"],
        "Unknown baseline",
    )
    args = plistlib.loads(old)["ProgramArguments"]
    contents = raw(Path(args[6]))
    check(sha(contents) == baseline()["config"], "Config changed")
    config = installer.parse_config(contents)
    release = Path(config["release"])
    check(release / installer.SOURCES[1] == Path(args[4]), "Driver changed")
    bundle = {name: sha(raw(release / name)) for name in installer.SOURCES}
    check(
        sha(json.dumps(bundle, sort_keys=True).encode()) == release.name,
        "Release changed",
    )
    return config, bundle


def binding(stage_runtime=False):
    config, bundle = original_inputs(
        ORIGINAL if ORIGINAL.exists() else PLIST, LEGACY if LEGACY.exists() else CLI
    )
    sources = {n: raw(SCRIPTS / n) for n in installer.SOURCES}
    check(
        sha(sources["literature_store.py"]) == bundle["literature_store.py"],
        "Store drift",
    )
    bundle = {name: sha(content) for name, content in sources.items()}
    release = BASE / "releases" / sha(json.dumps(bundle, sort_keys=True).encode())
    config = installer.encoded(dict(config, release=str(release)))
    cfg = ROOT / "drive.json"
    if stage_runtime:
        installer.private_directory(BASE / "releases")
        if not release.exists():
            release.mkdir(mode=0o700)
            for name, content in sources.items():
                create(release / name, content, 0o444)
            release.chmod(0o500)
        check(
            installer.verify_release({"release": str(release)}, sources),
            "Driver pin mismatch",
        )
        create(cfg, config, 0o600)
    data = installer.encoded(
        {
            "legacy": str(LEGACY),
            "legacy_sha256": baseline()["cli"],
            "config": str(cfg),
            "config_sha256": sha(config),
            "bundle": bundle,
        }
    )
    return ROOT / (sha(data) + ".json"), data


def checked_release():
    """Capture and check the exact bytes before loading any candidate code."""
    path, data = binding()
    check(raw(path) == data and raw(WORKER) == CODE, "Release drift")
    pins = json.loads(data)
    contents = raw(Path(pins["config"]))
    check(sha(contents) == pins["config_sha256"], "Configuration drift")
    cfg = installer.parse_config(contents)
    release = Path(cfg["release"])
    sources = {name: raw(release / name) for name in installer.SOURCES}
    check(
        {n: sha(b) for n, b in sources.items()} == pins["bundle"]
        and installer.verify_release(cfg, sources),
        "Runtime drift",
    )
    return path, cfg, sources


def checked_runtime():
    _, cfg, sources = checked_release()
    mod = installer.runtime_module(sources, Path(cfg["release"]))
    check(
        mod.inspect_config(ROOT / "drive.json") == mod.validate_config(cfg),
        "Configuration changed",
    )
    return mod, mod.validate_config(cfg)


def command():
    path, _, _ = checked_release()
    return [*PY, str(WORKER), str(path)]


def launcher(program=None):
    args = shlex.join([*(command() if program is None else program), "client"])
    return (
        "#!/bin/sh\n# Private literature client, using the prepared service release.\numask 077\n"
        "exec /usr/bin/env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin " + args + ' "$@"\n'
    ).encode()


def stage(apply):
    path, data = binding()
    check(
        sha(raw(CLI)) == baseline()["cli"] and sha(raw(PLIST)) == baseline()["plist"],
        "Live job changed",
    )
    if not apply:
        return {
            "action": "plan",
            "release": ROOT.name,
            "binding": path.stem,
            "network": False,
        }
    installer.private_directory(BASE)
    installer.private_directory(BASE / "attempts")
    installer.private_directory(ATTEMPT)
    create(LEGACY, raw(CLI), 0o500)
    create(ORIGINAL, raw(PLIST))
    installer.private_directory(ROOT)
    binding(True)
    create(WORKER, CODE, 0o444)
    create(path, data, 0o400)
    create(ROOT / "literature", launcher(), 0o500)
    result = subprocess.run(
        [*command(), "prepare"], cwd="/", env=ENV, check=True, capture_output=True
    )
    receipt = json.loads(result.stdout)
    check(receipt["status"] == "ready", "Offline validation failed")
    return dict(receipt, release=ROOT.name)


def plist(tag, limit, pages, size, interval=None, *, program=None, root=None):
    log = (root or ROOT) / tag
    job = {
        "Label": LABEL if interval else LABEL + ".trial-" + tag,
        "ProgramArguments": [
            *(command() if program is None else program),
            "worker",
            "--limit",
            str(limit),
            "--pages",
            str(pages),
            "--page-size",
            str(size),
        ],
        "RunAtLoad": True,
        "Umask": 0o077,
        "EnvironmentVariables": ENV,
        "StandardOutPath": str(log / "stdout.log"),
        "StandardErrorPath": str(log / "stderr.log"),
    }
    if interval:
        job["StartInterval"] = interval
    return job


def show(label):
    return installer.launchctl("print", DOMAIN + "/" + label, required=False)


def inspect(job, idle=False):
    view = show(job["Label"])
    lines = [line.strip() for line in view.stdout.splitlines()]
    check(view.returncode == 0, "Job is absent")
    start = lines.index("arguments = {") + 1
    check(
        lines[start : lines.index("}", start)] == job["ProgramArguments"]
        and "stdout path = " + job["StandardOutPath"] in lines
        and "stderr path = " + job["StandardErrorPath"] in lines,
        "Unexpected job identity",
    )
    if idle:
        check(
            "state = not running" in lines and "active count = 0" in lines, "Busy job"
        )
    return lines


def unload(job):
    inspect(job, True)
    installer.launchctl("bootout", DOMAIN + "/" + job["Label"])
    for _ in range(80):
        result = show(job["Label"])
        if result.returncode:
            installer.require_absent(result)
            return
        time.sleep(0.25)
    raise RuntimeError("launchd did not unload")


def trial(tag, limit, pages, size, *, job=None):
    check(tag.isalnum() and len(tag) < 24 and tag != "live", "Invalid test name")
    if job is None:
        job = plist(tag, limit, pages, size)
    installer.require_absent(show(job["Label"]))
    inspect(plistlib.loads(raw(PLIST)), True)
    folder = ROOT / tag
    folder.mkdir(mode=0o700)
    path = folder / "job.plist"
    create(path, plistlib.dumps(job))
    installer.launchctl("bootstrap", DOMAIN, str(path))
    deadline = time.monotonic() + 950
    while time.monotonic() < deadline:
        lines = inspect(job)
        if (
            "runs = 1" in lines
            and "state = not running" in lines
            and "active count = 0" in lines
            and any(line.startswith("last exit code = ") for line in lines)
        ):
            success = "last exit code = 0" in lines
            unload(job)
            out = Path(job["StandardOutPath" if success else "StandardErrorPath"])
            event = json.loads(raw(out).splitlines()[-1])
            save(folder / "event.json", event)
            print(json.dumps(event, sort_keys=True), flush=True)
            check(success, "Trial did not complete")
            return {"action": "trial", "tag": tag, "release": ROOT.name}
        time.sleep(5)
    raise RuntimeError("Check active job before any retry")


def verify(tag):
    check(tag.isalnum() and len(tag) < 24, "Invalid tag")
    event = read(ROOT / tag / "event.json")
    job = plistlib.loads(raw(ROOT / tag / "job.plist"))
    check(
        job["ProgramArguments"][:6] == command()
        and event["status"] in ("partial", "ok", "catalog_current")
        and event == json.loads(raw(ROOT / tag / "stdout.log")),
        "Invalid launchd trial",
    )
    drive, config = checked_runtime()
    check(
        event["added_to_manifest"] == event["limit"] and event["limit"] > 0,
        "Inspect incomplete checkpoint",
    )
    result = verify_snapshots(drive, config, {tag: event}, {tag: event["limit"]})
    save(ROOT / tag / "verified.json", result)
    return result


def sandbox_get(record, cli=None):
    # Add a network deny rule to a test of the actual installed-style wrapper.
    cmd = [
        "/usr/bin/sandbox-exec",
        "-p",
        "(version 1)(allow default)(deny network*)",
        str(cli or ROOT / "literature"),
        "get",
        "--kind",
        record["kind"],
        "--id",
        record["identifiers"][0],
    ]
    if "object_sha256" in record:
        cmd.extend(["--sha256", record["object_sha256"]])
    result = subprocess.run(cmd, env=ENV, cwd="/", capture_output=True, timeout=180)
    lines = (result.stdout if result.returncode == 0 else result.stderr).splitlines()
    check(lines and lines[-1].startswith(b"{"), "No client response")
    data = json.loads(lines[-1])
    if result.returncode == 0:
        check(
            sha(raw(Path(data["local_path"]), 256 << 20)) == data["object_sha256"],
            "Cached payload mismatch",
        )
        if "object_sha256" in record:
            check(data["object_sha256"] == record["object_sha256"], "Wrong version")
    return result.returncode, data


def probe(mode):
    check(raw(ROOT / "literature") == launcher(), "Staged client changed")
    cfg = read(Path(read(binding()[0])["config"]))
    return probe_store(mode, cfg)


def probe_store(mode, cfg, *, bind_target=False):
    store = Path(cfg["root"])
    state = store / ".drive-transfer/service-v1"
    index = read(state / "index.json")
    members = index["members"]
    own = set(members[cfg["node"]])
    if mode == "cached":
        key = next(
            k
            for k in sorted(own)
            if k in index["records"] and (store / "records" / (k + ".json")).exists()
        )
        rc, data = sandbox_get(index["records"][key])
        check(rc == 0, "Offline lookup failed")
        result = {
            "status": data["status"],
            "scope": data["scope"],
            "payload_verified": True,
            "network": False,
        }
    elif mode == "queue":
        # First recoverable paper in the authorized hub backlog, no new external acquisition.
        avail = [
            k
            for k in sorted(set(index["records"]) - own)
            if not (store / "records" / (k + ".json")).exists()
        ]
        check(avail, "No outstanding indexed peer record")
        key = next((k for k in avail if index["records"][k]["kind"] == "pdf"), avail[0])
        r = index["records"][key]
        rc, data = sandbox_get(r)
        check(rc == 3 and data["queued"], "Expected pending")
        path = state / "requests" / (data["request"] + ".json")
        stamp = path.stat().st_mtime_ns
        rc2, data2 = sandbox_get(r)
        check(
            rc2 == rc
            and data2["request"] == data["request"]
            and path.stat().st_mtime_ns == stamp,
            "Request not deduplicated",
        )
        save(ROOT / "target.json", {"record": key, "request": data["request"]})
        result = {
            "status": data["status"],
            "deduplicated": True,
            "kind": r["kind"],
            "network": False,
        }
    elif mode == "lookup":
        rc, data = sandbox_get({"identifiers": [baseline()["lookup"]], "kind": "pdf"})
        return {"status": data["status"], "exit": rc, "network": False}
    else:
        target = read(ROOT / "target.json")
        k = target["record"]
        check(
            k in own
            and not (state / "requests" / (target["request"] + ".json")).exists(),
            "Not yet resolved",
        )
        rc, data = sandbox_get(
            index["records"][k], CLI if mode == "installed" else None
        )
        check(rc == 0, "Queued request unavailable")
        result = {
            "status": data["status"],
            "scope": data["scope"],
            "payload_verified": True,
            "published": True,
            "network": False,
        }
    if bind_target and mode in ("queue", "resolved"):
        result["target"] = read(ROOT / "target.json")
    save(ROOT / (mode + ".json"), result)
    return result


def replace_exact(path, old, new, mode):
    check(raw(path) == old, "Unexpected live file")
    if new == old:
        return
    tmp = path.with_name("." + path.name + ".service-" + str(time.time_ns()))
    installer.write_new(tmp, new, mode)
    check(raw(path) == old, "Concurrent change")
    os.replace(tmp, path)
    check(raw(path) == new, "Replacement did not persist")


def live_job():
    return plist("live", 10, 1, 64, 120)


def validate_proofs():
    check(raw(ROOT / "literature") == launcher(), "Prepared launcher changed")
    for tag, count in (("one", 1), ("ten", 10)):
        test = read(ROOT / tag / "verified.json")
        event = read(ROOT / tag / "event.json")
        check(
            test["status"] == "verified"
            and test["runs"][tag]["unique_added"] == count
            and test["runs"][tag]["retained_in_latest"] == count
            and test["canonical_records"] == count
            and event["added_to_manifest"] == count
            and event["status"] in ("ok", "partial", "catalog_current")
            and event["imported"] > 0,
            "Missing trial verification",
        )
    check(
        read(ROOT / "cached.json")["payload_verified"]
        and read(ROOT / "queue.json")["deduplicated"]
        and read(ROOT / "resolved.json")["published"],
        "Missing offline verification",
    )
    check(
        plistlib.loads(raw(ROOT / "ten/job.plist"))["ProgramArguments"]
        == live_job()["ProgramArguments"],
        "Scheduled arguments differ from qualification",
    )


def restore():
    # Recovery uses the pre-switch journal, independently of the checkout,
    # candidate execution and the final activation receipt.
    path = ATTEMPT / "rollback.json"
    installer.private_file(path)
    journal = read(path)
    job = journal["job"]
    old = raw(ORIGINAL)
    orig = raw(LEGACY)
    replacement = plistlib.dumps(job)
    current_job, current_cli = raw(PLIST), raw(CLI)
    check(
        sha(old) == baseline()["plist"]
        and sha(orig) == baseline()["cli"]
        and job["Label"] == LABEL
        and current_job in (old, replacement)
        and (current_cli == orig or sha(current_cli) == journal["cli"]),
        "Unknown job",
    )
    original_inputs(ORIGINAL, LEGACY)
    loaded = show(LABEL)
    if loaded.returncode:
        installer.require_absent(loaded)
    elif current_job == replacement:
        unload(job)
    else:
        inspect(plistlib.loads(old))
    original_inputs(ORIGINAL, LEGACY)
    check(raw(PLIST) == current_job and raw(CLI) == current_cli, "Concurrent change")
    replace_exact(CLI, current_cli, orig, 0o700)
    replace_exact(PLIST, current_job, old, 0o600)
    view = show(LABEL)
    if view.returncode:
        installer.require_absent(view)
        check(raw(PLIST) == old and raw(CLI) == orig, "Concurrent change")
        original_inputs(PLIST, CLI)
        installer.launchctl("bootstrap", DOMAIN, str(PLIST))
    inspect(plistlib.loads(old))
    return {"action": "restored", "release": journal["release"]}


def switch(mode):
    if mode == "rollback":
        return restore()
    job = live_job()
    validate_proofs()
    check(
        raw(CLI) == raw(LEGACY) and raw(PLIST) == raw(ORIGINAL), "Original pins changed"
    )
    old = plistlib.loads(raw(PLIST))
    inspect(old, True)
    if mode == "preflight":
        return {
            "action": mode,
            "limit": 10,
            "interval": 120,
            "idle": True,
            "verified": True,
        }
    from datetime import datetime

    backup = ".bak-library-service-" + datetime.now().strftime("%Y%m%d")
    for path, perms in ((CLI, 0o700), (PLIST, 0o600)):
        create(path.with_name(path.name + backup), raw(path), perms)
    logs = ROOT / "live"
    installer.private_directory(logs)
    for stream in ("StandardOutPath", "StandardErrorPath"):
        create(Path(job[stream]), b"")
    mod, cfg = checked_runtime()
    candidate = launcher()
    previous_plist, previous_cli = raw(ORIGINAL), raw(LEGACY)
    check(
        sha(previous_plist) == baseline()["plist"]
        and sha(previous_cli) == baseline()["cli"],
        "Original pins changed",
    )
    journal = ATTEMPT / "rollback.json"
    check(not journal.exists(), "Select a new attempt and qualify it before retrying")
    save(journal, {"job": job, "cli": sha(candidate), "release": ROOT.name})
    try:
        with mod.operation_lock(
            Path(cfg["root"]) / ".drive-transfer", wait_seconds=330
        ):
            checked_release()
            unload(old)
            replace_exact(PLIST, previous_plist, plistlib.dumps(job), 0o600)
            replace_exact(CLI, previous_cli, candidate, 0o700)
        started = time.time()
        installer.launchctl("bootstrap", DOMAIN, str(PLIST))
        lines = inspect(job)
        check("run interval = 120 seconds" in lines, "Interval mismatch")
        check(
            raw(PLIST) == plistlib.dumps(job) and raw(CLI) == candidate,
            "Live files changed",
        )
        result = {
            "action": "installed",
            "release": ROOT.name,
            "backup": backup,
            "plist": sha(raw(PLIST)),
            "cli": sha(raw(CLI)),
            "time": started,
        }
        save(ROOT / "activation.json", result)
        return result
    except BaseException:
        try:
            restore()
        except Exception as exc:
            raise RuntimeError(
                "Activation unconfirmed. Inspect the loaded job and files. "
                "Retry rollback with the same attempt only when idle."
            ) from exc
        raise


def audit_live():
    job = live_job()
    lines = inspect(job, True)
    check(
        "last exit code = 0" in lines
        and raw(CLI) == launcher()
        and raw(PLIST) == plistlib.dumps(job),
        "Inspect live scheduler",
    )
    events = [json.loads(line) for line in raw(ROOT / "live/stdout.log").splitlines()]
    check(bool(events), "No live result")
    event = events[-1]
    check(
        event["status"] in ("ok", "partial", "catalog_current")
        and event["added_to_manifest"] > 0,
        "No confirmed progress",
    )
    mod, config = checked_runtime()
    result = verify_snapshots(
        mod,
        config,
        {"live": event},
        {"live": event["added_to_manifest"]},
    )
    save(ROOT / ("live/verified-" + str(event["pid"]) + ".json"), result)
    return result


def finish_index():
    """Continue a verified metadata-only trial. Yield to the original schedule."""
    check(read(ROOT / "one/verified.json")["status"] == "verified", "Canary required")
    old = plistlib.loads(raw(ORIGINAL))
    path = (
        Path(read(ROOT / "drive.json")["root"])
        / ".drive-transfer/service-v1/index.json"
    )
    for number in range(1, 9):
        tag = "index" + str(number)
        receipt = ROOT / tag / "event.json"
        if not receipt.exists():
            check(not receipt.parent.exists(), "Trial still active or interrupted")
            start = time.monotonic()
            while "state = not running" not in inspect(old):
                check(time.monotonic() - start < 740, "Original schedule still active")
                time.sleep(8)
            trial(tag, 0, 32, 64)
        event = read(receipt)
        check(
            event["status"] in ("ok", "partial", "catalog_current")
            and event["limit"] == 0
            and event["added_to_manifest"] == 0
            and event["imported"] == 0,
            "Unexpected index trial result",
        )
        if event["unindexed"] == 0:
            idx = read(path)
            check(
                set(idx["records"]) == set().union(*idx["members"].values()),
                "Incomplete index",
            )
            return {"status": "indexed", "records": len(idx["records"]), "last": tag}
    raise RuntimeError("Review remaining metadata queue")


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument(
        "mode",
        choices=(
            "plan",
            "stage",
            "trial",
            "verify",
            "cached",
            "queue",
            "resolved",
            "installed",
            "lookup",
            "preflight",
            "activate",
            "rollback",
            "audit-live",
            "finish-index",
        ),
    )
    p.add_argument("tag", nargs="?", default="one")
    p.add_argument("--limit", type=int, default=1)
    p.add_argument("--pages", type=int, default=1)
    p.add_argument("--size", type=int, default=1)
    p.add_argument(
        "--attempt", default="default", help="Alphanumeric qualification attempt"
    )
    a = p.parse_args()
    select_attempt(a.attempt)
    if a.mode == "finish-index":
        return finish_index()
    if a.mode in ("preflight", "activate", "rollback"):
        return switch(a.mode)
    if a.mode == "audit-live":
        return audit_live()
    if a.mode in ("cached", "queue", "resolved", "installed", "lookup"):
        return probe(a.mode)
    if a.mode in ("plan", "stage"):
        return stage(a.mode == "stage")
    if a.mode == "trial":
        if a.limit > 1 or a.size > 1 or a.pages > 1:
            check(
                read(ROOT / "one/verified.json")["status"] == "verified",
                "Canary required",
            )
        return trial(a.tag, a.limit, a.pages, a.size)
    return verify(a.tag)


if __name__ == "__main__":
    print(json.dumps(main(), sort_keys=True))
