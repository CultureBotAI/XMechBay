"""Single-run Drive qualification, 2026-12-26. Build a private, hash-pinned
candidate from the checkout and a validated existing binding. No scheduler
changes. Run one then ten through the same CLI. Keep only private receipts.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import install_literature_drive as installer  # noqa: E402 - use this checkout's installer


def check(value, message):
    if not value:
        raise RuntimeError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def save(path, data):
    raw = installer.encoded(data)
    if not path.exists():
        installer.write_new(path, raw, 0o600)
    check(installer.read_file(path) == raw, "Receipt mismatch")


def installed(plist):
    raw = installer.read_file(plist)
    args = plistlib.loads(raw)["ProgramArguments"]
    config = Path(args[6])
    cfg = installer.read_file(config)
    driver = Path(args[4])
    return {
        "plist": sha(raw),
        "config": sha(cfg),
        "driver": sha(installer.read_file(driver)),
        "store": sha(installer.read_file(driver.with_name("literature_store.py"))),
    }


def build(base, plist, stage, budget, publish_limit=10):
    # The installed files are read-only inputs. No launchctl invocation.
    original = installer.read_file(plist)
    current = plistlib.loads(original)
    args = current["ProgramArguments"]
    check(
        current["Label"] == installer.LABEL
        and args[5] == "--config"
        and args[7:9] == ["sync", "--publish-limit"],
        "Unexpected schedule",
    )
    check(not base.exists(), "Use a fresh private trial directory")
    binding = Path(args[6])
    binding_data = installer.parse_config(installer.read_file(binding))
    check(
        Path(binding_data["release"]) / installer.SOURCES[1] == Path(args[4]),
        "Binding differs from live launcher",
    )
    bundle = {name: installer.read_file(SCRIPTS / name) for name in installer.SOURCES}
    check(
        sha(bundle["literature_store.py"]) == installed(plist)["store"],
        "Store pin changed",
    )
    runtime = installer.runtime_module(bundle, SCRIPTS)
    runtime.inspect_config(binding)
    copied = dict(binding_data)
    del copied["release"]
    copied["run_timeout_seconds"] = budget
    plan, content = installer.make_plan(
        Path.home(), base, copied, bundle, runtime, publish_limit=publish_limit
    )
    info = {
        "action": "stage" if stage else "plan",
        "installed": installed(plist),
        "release": plan["release_sha256"],
        "config": plan["config_sha256"],
        "budget": budget,
        "lock_wait": json.loads(content)["lock_wait_seconds"],
        "publish_limit": publish_limit,
    }
    if stage:
        base.mkdir(mode=0o700)
        release = Path(plan["release"])
        release.parent.mkdir(mode=0o700)
        release.mkdir(mode=0o700)
        for name, data in bundle.items():
            installer.write_new(release / name, data, 0o444)
        release.chmod(0o500)
        check(installer.verify_release(plan, bundle), "Release readback failed")
        installer.write_new(base / "config.json", content, 0o600)
        save(base / "trial.json", info)
        check(installed(plist) == info["installed"], "Installed files changed")
    return info


def qualify(base, plist, mode):
    control = json.loads(installer.read_file(base / "trial.json"))
    binding = base / "config.json"
    check(installed(plist) == control["installed"], "Live pins changed")
    check(sha(installer.read_file(binding)) == control["config"], "Trial config drift")
    code = base / "releases" / control["release"] / "literature_drive_transfer.py"
    bundle = {name: installer.read_file(SCRIPTS / name) for name in installer.SOURCES}
    check(
        installer.verify_release({"release": str(code.parent)}, bundle),
        "Candidate drift",
    )
    if mode == "ten":
        one = json.loads(installer.read_file(base / "one.json"))
        check(
            one["result"]["added_to_manifest"] == 1
            and one["release"] == control["release"],
            "Single checkpoint not verified",
        )
    cmd = [installer.PYTHON, "-E", "-s", "-B", str(code), "--config", str(binding)]
    if mode == "check":
        cmd.append("plan")
    else:
        count = {"one": 1, "ten": 10}[mode]
        cmd.extend(["sync", "--publish-limit", str(count)])
    start = time.monotonic()
    with (
        (base / (mode + ".out")).open("xb") as out,
        (base / (mode + ".err")).open("xb") as err,
    ):
        result = subprocess.run(
            cmd,
            env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
            cwd="/",
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
        )
    duration = round(time.monotonic() - start, 3)
    check(
        result.returncode == 0,
        "Trial failed, check private error and checkpoint receipts",
    )
    data = json.loads(installer.read_file(base / (mode + ".out")))
    check(
        installed(plist) == control["installed"], "Installed files changed during test"
    )
    if mode == "check":
        check(
            data["status"] == "planned" and not data["network_used"],
            "Offline validation failed",
        )
        return {"plan": True, "elapsed_s": duration, "release": control["release"]}
    added = data["added_to_manifest"]
    check(
        data["status"] in ("partial", "ok")
        and data["publish_limit"] == count
        and data["published_records"] - data["starting_published_records"] == added
        and data["starting_publication_records"] - data["remaining_publication_records"]
        == added
        and data["transfer_calls"]["upload_heads"]
        == data["transfer_calls"]["upload_manifests"]
        == added
        and data["transfer_calls"]["read_heads"] >= added
        and data["transfer_calls"]["read_manifests"] >= added
        and data["manifest_sha256"] != data["starting_manifest_sha256"],
        "Checkpoint totals differ",
    )
    check(added == count, "Incomplete batch, inspect partial receipt before retry")
    verified = {
        "elapsed_s": duration,
        "release": control["release"],
        "installed_pins_unchanged": True,
        "result": data,
    }
    save(base / (mode + ".json"), verified)
    return verified


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "stage", "check", "one", "ten"))
    parser.add_argument("--trial", required=True, type=Path)
    parser.add_argument("--budget", type=int, default=900)
    opt = parser.parse_args()
    root = opt.trial.absolute()
    agent = Path.home() / "Library" / "LaunchAgents" / (installer.LABEL + ".plist")
    if opt.mode in ("plan", "stage"):
        receipt = build(root, agent, opt.mode == "stage", opt.budget)
    else:
        receipt = qualify(root, agent, opt.mode)
    print(json.dumps(receipt, sort_keys=True))
