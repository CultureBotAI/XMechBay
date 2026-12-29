"""Upgrade an existing hub service, issue #231, 2026-12-28.

Inputs are private reviewed SHA-256 pins and a new attempt name. Output is
a read-only plan by default. Separate operations stage, qualify, switch or
recover one generation. Never replace the original deferred-import delegate.
"""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import plistlib
import re
import stat
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rollout_literature_service as roll
from trial_drive_checkpoint import check, installer, save, sha
from verify_drive_trial import verify_snapshots


FIELDS = {
    "cli",
    "plist",
    "worker",
    "binding",
    "config",
    "legacy",
    "driver",
    "store",
    "target",
}
COUNTS = {"one": 1, "ten": 10}
RECOVERY_WAIT = 950  # Same upper bound as a qualification trial.
SUFFIX = r"\.bak-service-upgrade-[0-9]{8}"


def owned(path, mode, digest=None):
    data = installer.read_file(path)
    info = path.lstat()
    check(
        info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == mode,
        "Unexpected file owner or permissions",
    )
    if digest is not None:
        check(sha(data) == digest, "File pin changed")
    return data


def pair(suffix=""):
    return tuple(path.with_name(path.name + suffix) for path in (roll.CLI, roll.PLIST))


def read_pair(suffix=""):
    cli, plist = pair(suffix)
    return owned(cli, 0o700), owned(plist, 0o600)


def identity(job, idle):
    lines = roll.inspect(job, idle)
    check(
        "path = " + str(roll.PLIST) in lines
        and "program = " + installer.PYTHON in lines
        and "run interval = 120 seconds" in lines
        and any(
            line.startswith("properties = ") and "runatload" in line.split()
            for line in lines
        ),
        "Loaded service differs from the pinned schedule",
    )
    return lines


def program(root, binding):
    return [*roll.PY, str(root / roll.SOURCE.name), str(root / (binding + ".json"))]


def scheduled(root, binding):
    return roll.plist("live", 10, 1, 64, 120, program=program(root, binding), root=root)


class Upgrade:
    """One pinned transition. Resolve the predecessor from backups during recovery."""

    def __init__(self, pins, attempt, recovery=False):
        roll.select_attempt(attempt)
        self.attempt = roll.ATTEMPT
        self.journal = self.attempt / "upgrade.json"
        p = self.pins = installer.parse_config(owned(pins, 0o600))
        check(
            set(p) == FIELDS
            and all(
                isinstance(v, str) and re.fullmatch("[a-f0-9]{64}", v)
                for v in p.values()
            ),
            "Invalid upgrade pins",
        )
        check(p["worker"] != p["target"], "Target is already installed")
        self.root = self.attempt / p["target"]
        self.suffix = ""
        if recovery:
            self.suffix = installer.parse_config(owned(self.journal, 0o600))["backup"]
            check(re.fullmatch(SUFFIX, self.suffix), "Unexpected backup name")
        self.old = read_pair(self.suffix)
        check(
            tuple(map(sha, self.old)) == (p["cli"], p["plist"]),
            "Unexpected predecessor",
        )
        self.old_job = plistlib.loads(self.old[1])
        self.previous = Path(self.old_job["ProgramArguments"][4]).parent
        check(
            self.previous.name == p["worker"]
            and (
                self.previous.parent == roll.BASE
                or self.previous.parent.parent == roll.BASE / "attempts"
            ),
            "Unexpected predecessor directory",
        )
        check(
            self.old_job == scheduled(self.previous, p["binding"])
            and self.old[0] == roll.launcher(program(self.previous, p["binding"])),
            "Unrecognized service wrapper or schedule",
        )
        self.config = owned(self.previous / "drive.json", 0o600, p["config"])
        self.cfg = installer.parse_config(self.config)
        self.state = Path(self.cfg["root"]) / ".drive-transfer"
        self.sources = self.previous_inputs()
        self.driver = installer.runtime_module(self.sources, Path(self.cfg["release"]))
        self.validated = self.driver.validate_config(self.cfg)
        check(self.validated["role"] == "hub", "Expected a hub")
        self.binding = installer.encoded(self.binding_for(self.root))
        self.argv = program(self.root, sha(self.binding))
        self.job = scheduled(self.root, sha(self.binding))
        self.new = roll.launcher(self.argv), plistlib.dumps(self.job)
        if recovery:
            self.check_journal()
        else:
            check(
                roll.ROOT == self.root and sha(roll.CODE) == p["target"],
                "Candidate differs from the reviewed source",
            )

    def binding_for(self, root):
        p = self.pins
        return {
            "legacy": str(roll.LEGACY),
            "legacy_sha256": p["legacy"],
            "config": str(root / "drive.json"),
            "config_sha256": p["config"],
            "bundle": {
                "literature_drive_transfer.py": p["driver"],
                "literature_store.py": p["store"],
            },
        }

    def previous_inputs(self):
        p = self.pins
        installer.require_private_directory(roll.BASE)
        installer.require_private_directory(self.previous)
        owned(self.previous / roll.SOURCE.name, 0o444, p["worker"])
        binding = owned(self.previous / (p["binding"] + ".json"), 0o400, p["binding"])
        check(
            installer.parse_config(binding) == self.binding_for(self.previous),
            "Unexpected predecessor binding",
        )
        owned(roll.LEGACY, 0o500, p["legacy"])
        owned(self.previous / "drive.json", 0o600, p["config"])
        bundle = self.binding_for(self.previous)["bundle"]
        release = (
            roll.BASE / "releases" / sha(json.dumps(bundle, sort_keys=True).encode())
        )
        check(str(release) == self.cfg["release"], "Unexpected runtime path")
        sources = {n: owned(release / n, 0o444, bundle[n]) for n in installer.SOURCES}
        check(installer.verify_release(self.cfg, sources), "Runtime drift")
        installer.require_private_directory(self.state)
        installer.require_private_directory(self.state / "service-v1")
        return sources

    def plan(self):
        identity(self.old_job, False)
        check(not os.path.lexists(self.attempt), "Use a fresh upgrade attempt")
        return {
            "action": "plan",
            "prior": self.pins["worker"],
            "release": self.root.name,
            "binding": sha(self.binding),
            "interval": 120,
            "limit": 10,
            "network": False,
        }

    def stage(self):
        self.plan()
        installer.private_directory(self.attempt.parent)
        self.attempt.mkdir(mode=0o700)
        self.root.mkdir(mode=0o700)
        installer.write_new(self.root / "drive.json", self.config)
        installer.write_new(Path(self.argv[4]), roll.CODE, 0o444)
        installer.write_new(Path(self.argv[5]), self.binding, 0o400)
        installer.write_new(self.root / "literature", self.new[0], 0o500)
        save(self.attempt / "pins.json", self.pins)
        self.candidate()
        check(read_pair() == self.old, "Live service changed while staging")
        return {"action": "staged", "release": self.root.name, "network": False}

    def candidate(self):
        self.previous_inputs()
        installer.require_private_directory(self.attempt)
        installer.require_private_directory(self.root)
        check(
            installer.parse_config(owned(self.attempt / "pins.json", 0o600))
            == self.pins,
            "Different upgrade attempt",
        )
        owned(Path(self.argv[4]), 0o444, self.pins["target"])
        owned(Path(self.argv[5]), 0o400, sha(self.binding))
        owned(self.root / "drive.json", 0o600, self.pins["config"])
        owned(self.root / "literature", 0o500, sha(self.new[0]))

    def trial_job(self, tag):
        return roll.plist(tag, COUNTS[tag], 1, 64, program=self.argv, root=self.root)

    def event(self, tag):
        folder = self.root / tag
        n = COUNTS[tag]
        job = self.trial_job(tag)
        check(
            plistlib.loads(owned(folder / "job.plist", 0o600)) == job,
            "Trial used different settings",
        )
        event = roll.read(folder / "event.json")
        check(
            event == json.loads(roll.raw(folder / "stdout.log"))
            and event["status"] in ("partial", "catalog_current", "ok")
            and event["limit"] == event["added_to_manifest"] == n
            and (tag != "one" or event["imported"] == 1)
            and event["blocked_local_records"] == 0,
            "Incomplete or blocked trial",
        )
        return event

    def target(self):
        target = roll.read(self.root / "target.json")
        check(
            target == roll.read(self.root / "queue.json")["target"]
            and set(target) == {"record", "request"},
            "Queued target changed",
        )
        return {k: self.driver.digest(v) for k, v in target.items()}

    def proof(self, tag):
        events = {key: self.event(key) for key in (["one"] if tag == "one" else COUNTS)}
        counts = {key: COUNTS[key] for key in events}
        return events, counts

    def verified(self, tag):
        events, counts = self.proof(tag)
        receipt = roll.read(self.root / tag / "verified.json")
        result = receipt["verification"]
        check(
            receipt["events"] == events
            and result["target"] == self.target()
            and result["status"] == "verified"
            and result["canonical_records"] == sum(counts.values())
            and result["remote_payloads"] == result["verified_local_payloads"] > 0
            and all(
                result["runs"][key]["retained_in_latest"]
                == result["runs"][key]["unique_added"]
                == n
                for key, n in counts.items()
            ),
            "Unverified trial results",
        )

    def qualify(self, action, tag):
        self.candidate()
        check(
            read_pair() == self.old and not os.path.lexists(self.journal),
            "Attempt already used or predecessor changed",
        )
        if action in ("cached", "queue", "resolved"):
            if action == "resolved":
                self.verified("one")
            return roll.probe_store(action, self.validated, bind_target=True)
        self.check_transport()
        if action == "verify":
            events, counts = self.proof(tag)
            result = verify_snapshots(
                self.driver, self.validated, events, counts, queued=self.target()
            )
            save(
                self.root / tag / "verified.json",
                {"verification": result, "events": events},
            )
            self.verified(tag)
            return result
        check(
            action == "trial"
            and roll.read(self.root / "cached.json")["payload_verified"]
            and roll.read(self.root / "queue.json")["deduplicated"],
            "Offline probes required",
        )
        if tag == "ten":
            self.verified("one")
            self.resolved()
        else:
            # The original schedule can satisfy this request at any time.
            # Verification also checks the exact delta after the trial (#234).
            target = self.target()
            request = self.state / "service-v1/requests" / (target["request"] + ".json")
            check(os.path.lexists(request), "Queued request already handled")
            data = installer.parse_config(owned(request, 0o600))
            check(
                sha(self.driver.encoded(data)) == target["request"], "Request changed"
            )
        self.no_intent()
        identity(self.old_job, True)
        return roll.trial(tag, COUNTS[tag], 1, 64, job=self.trial_job(tag))

    def resolved(self):
        probe = roll.read(self.root / "resolved.json")
        check(
            probe["published"]
            and probe["payload_verified"]
            and not probe["network"]
            and probe["target"] == self.target(),
            "Request resolution required",
        )

    def no_intent(self):
        intent = self.state / "service-v1/publishing.json"
        if os.path.lexists(intent):
            check(
                installer.parse_config(owned(intent, 0o600)) == {},
                "Open publication intent",
            )

    def check_transport(self):
        binary = Path(self.validated["rclone_binary"])
        check(
            os.access(binary, os.X_OK)
            and self.driver.file_hash(binary, self.driver.MAX_OBJECT)
            == self.validated["rclone_sha256"],
            "Transfer executable changed",
        )
        self.driver.inspect_auth(self.validated)

    def ready(self):
        self.candidate()
        self.check_transport()
        self.no_intent()
        check(
            read_pair() == self.old and not os.path.lexists(self.journal),
            "Attempt already used or predecessor changed",
        )
        identity(self.old_job, True)
        self.verified("one")
        self.verified("ten")
        self.resolved()
        check(
            roll.read(self.root / "cached.json")["payload_verified"]
            and roll.read(self.root / "queue.json")["deduplicated"]
            and self.event("one")["imported"] > 0,
            "Missing offline or peer evidence",
        )

    def journal_data(self):
        return {
            "backup": self.suffix,
            "pins": self.pins,
            "candidate_cli": sha(self.new[0]),
            "candidate_plist": sha(self.new[1]),
        }

    def check_journal(self):
        installer.require_private_directory(self.attempt)
        check(
            installer.parse_config(owned(self.journal, 0o600)) == self.journal_data()
            and read_pair(self.suffix) == self.old,
            "Recovery pins changed",
        )
        self.previous_inputs()

    def lock(self):
        # Fail immediately if a transfer is active. Never unload a busy job.
        return self.driver.operation_lock(self.state, wait_seconds=0)

    def switch_lock(self):
        # Serialize operators across attempts. Workers never take this lock.
        installer.require_private_directory(roll.BASE)
        return self.driver.operation_lock(roll.BASE, wait_seconds=0)

    def prepare_switch(self):
        self.suffix = ".bak-service-upgrade-" + datetime.now().strftime("%Y%m%d")
        for path, content, mode in zip(pair(self.suffix), self.old, (0o700, 0o600)):
            roll.create(path, content, mode)
        logs = self.root / "live"
        logs.mkdir(mode=0o700)
        for stream in ("stdout.log", "stderr.log"):
            installer.write_new(logs / stream, b"")
        self.ready()
        installer.write_new(self.journal, installer.encoded(self.journal_data()))
        self.check_journal()

    def replace(self, before, after):
        cli, plist = before
        check(read_pair() == before, "Concurrent change")
        roll.replace_exact(roll.PLIST, plist, after[1], 0o600)
        check(read_pair() == (cli, after[1]), "Concurrent change")
        roll.replace_exact(roll.CLI, cli, after[0], 0o700)
        check(read_pair() == after, "Replacement failed")

    def bootstrap(self, job, expected):
        installer.require_absent(roll.show(roll.LABEL))
        self.check_journal()
        if expected == self.new:
            self.candidate()
            self.check_transport()
        check(read_pair() == expected, "Concurrent change")
        installer.launchctl("bootstrap", roll.DOMAIN, str(roll.PLIST))
        identity(job, False)
        check(read_pair() == expected, "Concurrent change")
        self.check_journal()

    def activate(self, preflight=False):
        if preflight:
            with self.lock():
                self.ready()
                return {"action": "preflight", "idle": True, "release": self.root.name}
        with self.switch_lock():
            prepared = False
            try:
                with self.lock():
                    self.ready()
                    self.prepare_switch()
                    prepared = True
                    self.candidate()
                    identity(self.old_job, True)
                    check(read_pair() == self.old, "Concurrent change")
                    roll.unload(self.old_job)
                    self.replace(self.old, self.new)
                # RunAtLoad can start the worker inside bootstrap.
                started = time.time()
                self.bootstrap(self.job, self.new)
                self.candidate()
                result = dict(
                    action="installed",
                    release=self.root.name,
                    time=started,
                    cli=sha(self.new[0]),
                    plist=sha(self.new[1]),
                    backup=self.suffix,
                )
                save(self.root / "activation.json", result)
                return result
            except BaseException:
                if not prepared:
                    raise
                try:
                    self.wait_for_candidate()
                    self.restore()
                except Exception as exc:
                    raise RuntimeError(
                        "Inspect job and files before retrying rollback"
                    ) from exc
                raise

    def wait_for_candidate(self):
        """Let an immediate startup finish without holding the transfer lock."""
        deadline = time.monotonic() + RECOVERY_WAIT
        wall = time.time() + RECOVERY_WAIT
        while read_pair() == self.new:
            view = roll.show(roll.LABEL)
            if view.returncode:
                installer.require_absent(view)
                return
            lines = identity(self.job, False)
            if "state = not running" in lines and "active count = 0" in lines:
                return
            left = min(deadline - time.monotonic(), wall - time.time())
            check(left > 0, "Busy job during automatic recovery")
            time.sleep(min(1, left))

    def rollback(self):
        with self.switch_lock():
            return self.restore()

    def restore(self):
        # Revalidate all preconditions under the transfer lock after waiting.
        with self.lock():
            reload_previous = self.restore_files_locked()
        if reload_previous:
            self.bootstrap(self.old_job, self.old)
        return self.restored()

    def restore_files_locked(self):
        # Use only the pinned predecessor, backups and pre-switch journal.
        # The staged worker and its activation receipt may be unavailable.
        self.check_journal()
        self.no_intent()
        current = read_pair()
        check(
            all(
                value in allowed
                for value, allowed in zip(current, zip(self.old, self.new))
            ),
            "Unexpected live file",
        )
        view = roll.show(roll.LABEL)
        if view.returncode:
            installer.require_absent(view)
        elif current == self.old:
            identity(self.old_job, False)
            return False
        else:
            check(current[1] == self.new[1], "Unexpected loaded generation")
            identity(self.job, True)
            roll.unload(self.job)
        self.check_journal()
        self.replace(current, self.old)
        return True

    def restored(self):
        result = {"action": "restored", "release": self.pins["worker"]}
        save(self.attempt / "restored.json", result)
        return result

    def installed(self):
        self.candidate()
        check(read_pair() == self.new, "Unexpected installed service")
        identity(self.job, False)
        return roll.probe_store("installed", self.validated)


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--pins", required=True, type=Path)
    p.add_argument("--attempt", required=True)
    p.add_argument(
        "action",
        nargs="?",
        default="plan",
        choices=(
            "plan",
            "stage",
            "cached",
            "queue",
            "trial",
            "verify",
            "resolved",
            "preflight",
            "activate",
            "installed",
            "rollback",
        ),
    )
    p.add_argument("tag", nargs="?", choices=COUNTS)
    args = p.parse_args()
    if bool(args.tag) != (args.action in ("verify", "trial")):
        p.error("Only trial and verify require a tag")
    action = args.action
    u = Upgrade(
        installer.absolute(args.pins), args.attempt, action in ("rollback", "installed")
    )
    if action == "rollback":
        return u.rollback()
    if action in ("plan", "stage", "installed"):
        return getattr(u, action)()
    if action in ("preflight", "activate"):
        return u.activate(action == "preflight")
    return u.qualify(action, args.tag)


if __name__ == "__main__":
    print(json.dumps(main(), sort_keys=True))
