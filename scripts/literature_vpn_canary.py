#!/usr/bin/env python3
"""2026-11-29: Bounded, operator-armed VPN/Drive workflow verification.

Inputs: a private, reviewed binding to one fresh object, Cisco's state-only CLI,
and the installed literature launcher/config/source. Outputs: private receipts
and two sanitized result artifacts through that workflow. Plans by default;
never changes VPN state, authenticates, polls cloud commands, or controls agents.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess
import sys
import time

HASH = re.compile(r"[0-9a-f]{64}\Z")
RUN = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
ENV = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
MAX_JSON = 1024 * 1024


class CanaryError(RuntimeError):
    """Only fixed, non-provider diagnostics may be exposed."""


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"),
                       allow_nan=False) + "\n").encode()


def decode(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise CanaryError("Duplicate JSON field")
            result[key] = value
        return result
    def constant(_):
        raise CanaryError("Non-finite JSON value")
    try:
        return json.loads(raw, object_pairs_hook=unique, parse_constant=constant)
    except (ValueError, UnicodeError, RecursionError):
        raise CanaryError("Invalid bounded JSON") from None


def absolute(value):
    if (not isinstance(value, str) or not value.startswith("/")
            or value.startswith("//") or os.path.normpath(value) != value
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise CanaryError("Expected a normalized absolute path")
    return Path(value)


def ordinary(path, directory=False):
    for parent in reversed(path.parents):
        if not stat.S_ISDIR(parent.lstat().st_mode):
            raise CanaryError("Linked path component refused")
    info = path.lstat()
    if not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode):
        raise CanaryError("Expected an ordinary path")
    if not directory and info.st_nlink != 1:
        raise CanaryError("Hardlinked file refused")
    return info


def private_dir(path):
    info = ordinary(path, True)
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise CanaryError("Directory must be private and owned")


def read(path, mode=None, limit=MAX_JSON, system=False):
    ordinary(path)
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (before.st_uid not in ((0, os.getuid()) if system else (os.getuid(),))
                or before.st_mode & 0o022
                or (mode is not None and stat.S_IMODE(before.st_mode) != mode)):
            raise CanaryError("Unsafe file ownership or mode")
        raw = stream.read(limit + 1)
        after, current = os.fstat(stream.fileno()), path.lstat()
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_mode", "st_uid", "st_nlink")
    if (len(raw) > limit or any(getattr(before, k) != getattr(after, k) for k in fields)
            or any(getattr(before, k) != getattr(current, k) for k in fields)):
        raise CanaryError("File changed or exceeded its bound")
    return raw


def pinned(path, expected, mode=None, system=False):
    if not isinstance(expected, str) or not HASH.fullmatch(expected):
        raise CanaryError("Invalid source digest")
    raw = read(path, mode, limit=32 * 1024 * 1024, system=system)
    if hashlib.sha256(raw).hexdigest() != expected:
        raise CanaryError("Pinned source changed")
    return raw


def now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def utc(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value):
        raise CanaryError("Invalid fixed deadline")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00").timestamp()
    except ValueError:
        raise CanaryError("Invalid fixed deadline") from None


def inspect(path):
    private_dir(path.parent)
    config = decode(read(path, 0o600))
    fields = {"schema_version", "run_id", "cisco_binary", "cisco_sha256",
              "workflow_launcher", "workflow_launcher_sha256", "workflow_source",
              "workflow_source_sha256", "workflow_config", "workflow_config_sha256",
              "identifier", "object_sha256", "size_bytes", "output_directory",
              "deadline_utc", "poll_seconds", "command_timeout_seconds"}
    if not isinstance(config, dict) or set(config) != fields or type(config["schema_version"]) is not int or config["schema_version"] != 1:
        raise CanaryError("Invalid canary binding")
    if not isinstance(config["run_id"], str) or not RUN.fullmatch(config["run_id"]):
        raise CanaryError("Invalid run identifier")
    if (not isinstance(config["identifier"], str)
            or not re.fullmatch(r"source:[a-z0-9-]+:[A-Za-z0-9._/-]+", config["identifier"])):
        raise CanaryError("Expected one fixed synthetic source identifier")
    if not isinstance(config["object_sha256"], str) or not HASH.fullmatch(config["object_sha256"]):
        raise CanaryError("Invalid object digest")
    for key, low, high in (("size_bytes", 1, 65536), ("poll_seconds", 1, 60),
                           ("command_timeout_seconds", 1, 300)):
        if type(config[key]) is not int or not low <= config[key] <= high:
            raise CanaryError("Invalid canary bound")
    if not 0 < utc(config["deadline_utc"]) - time.time() <= 3600:
        raise CanaryError("Deadline must be within the next hour")
    for key, mode, system in (("cisco_binary", None, True),
                              ("workflow_launcher", 0o700, False),
                              ("workflow_source", 0o444, False),
                              ("workflow_config", 0o600, False)):
        target = absolute(config[key])
        pinned(target, config["cisco_sha256" if key == "cisco_binary" else key + "_sha256"], mode, system)
        if key in ("cisco_binary", "workflow_launcher") and not os.access(target, os.X_OK):
            raise CanaryError("Pinned command is not executable")
    source_parent = ordinary(absolute(config["workflow_source"]).parent, True)
    if source_parent.st_uid != os.getuid() or stat.S_IMODE(source_parent.st_mode) != 0o500:
        raise CanaryError("Workflow source release must be immutable and owned")
    private_dir(absolute(config["workflow_config"]).parent)
    workflow = decode(read(absolute(config["workflow_config"]), 0o600))
    drive_path = absolute(workflow["drive_config"])
    private_dir(drive_path.parent)
    drive = decode(pinned(drive_path, workflow["drive_config_sha256"], 0o600))
    root = absolute(drive["root"])
    private_dir(root)
    output = absolute(config["output_directory"])
    private_dir(output.parent)
    if os.path.lexists(output):
        raise CanaryError("Run output already exists; never reuse a run")
    if output == root or root in output.parents or output in root.parents:
        raise CanaryError("Canary evidence must be outside the store")
    config["root"] = str(root)
    return config


def object_path(config, sha=None):
    sha = sha or config["object_sha256"]
    return Path(config["root"]) / "objects" / "sha256" / sha[:2] / sha


def require_absent(config):
    if os.path.lexists(object_path(config)):
        raise CanaryError("Target already cached; choose fresh synthetic bytes")


def command(args, timeout):
    """Bound stdout and process lifetime; retain no stderr/provider diagnostics."""
    def reset_interrupt():
        # A detached shell can pass SIGINT=SIG_IGN to this single-threaded probe.
        # Its owned Python workflow must be able to enter BaseException cleanup.
        signal.signal(signal.SIGINT, signal.SIG_DFL)

    child = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env=ENV, start_new_session=True,
                             preexec_fn=reset_interrupt)
    output = bytearray()
    deadline = time.monotonic() + timeout
    wall_deadline = time.time() + timeout
    completed = False
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            while selector.get_map():
                left = min(deadline - time.monotonic(), wall_deadline - time.time())
                if left <= 0:
                    raise CanaryError("Command deadline exceeded")
                for key, _ in selector.select(min(left, 0.2)):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                    else:
                        output.extend(chunk)
                        if len(output) > MAX_JSON:
                            raise CanaryError("Command output exceeded its bound")
            while True:
                left = min(deadline - time.monotonic(), wall_deadline - time.time())
                if left <= 0:
                    raise CanaryError("Command deadline exceeded")
                try:
                    code = child.wait(timeout=min(0.2, left))
                    break
                except subprocess.TimeoutExpired:
                    pass
            completed = True
            return code, bytes(output)
    except subprocess.TimeoutExpired:
        raise CanaryError("Command deadline exceeded") from None
    finally:
        if not completed:
            # Issue #62: a launcher can exit while its own descendants retain
            # the pipe. Do not poll/reap that launcher before group cleanup:
            # its unreaped PID prevents this group ID being reused meanwhile.
            try:
                os.killpg(child.pid, signal.SIGINT)
            except ProcessLookupError:
                pass
            else:
                # The workflow's Drive child has its own session. SIGINT lets
                # the workflow clean that child up before forced termination.
                grace, wall_grace = time.monotonic() + 2, time.time() + 2
                while min(grace - time.monotonic(), wall_grace - time.time()) > 0:
                    time.sleep(min(0.05, max(0, grace - time.monotonic()),
                                   max(0, wall_grace - time.time())))
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    # Darwin can report EPERM for a group containing only the
                    # unreaped launcher zombie. Reap only after that refusal;
                    # accept it only if the group then demonstrably disappears.
                    # Never send a second signal to a potentially reused PID.
                    if child.poll() is None:
                        raise
                    try:
                        os.killpg(child.pid, 0)
                    except ProcessLookupError:
                        pass
                    else:
                        raise
        child.wait(timeout=5)
        child.stdout.close()


def connected(raw):
    """Only the final Cisco state line can establish a connection."""
    states = re.findall(rb"(?m)^\s*>>\s*state:\s*([^\r\n]+)", raw)
    return bool(states) and states[-1].strip() == b"Connected"


def persist_new(path, value):
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(encode(value))
        stream.flush()
        os.fsync(stream.fileno())


def run(config, runner=command, monotonic=time.monotonic, sleep=time.sleep):
    require_absent(config)
    remaining = utc(config["deadline_utc"]) - time.time()
    if not 0 < remaining <= 3600:
        raise CanaryError("Canary deadline elapsed")
    end = monotonic() + remaining
    output = Path(config["output_directory"])
    output.mkdir(mode=0o700)
    private_dir(output)
    summary = {"schema_version": 1, "run_id": config["run_id"],
               "started_at": now(), "status": "failed"}

    def budget():
        # Issue #63: macOS monotonic time can pause during sleep. Retain the
        # monotonic bound against clock rollback and the UTC bound after wake.
        left = min(end - monotonic(), utc(config["deadline_utc"]) - time.time())
        if left <= 0:
            raise CanaryError("Canary deadline elapsed")
        return min(config["command_timeout_seconds"], left)

    def vpn():
        pinned(Path(config["cisco_binary"]), config["cisco_sha256"], system=True)
        code, raw = runner([config["cisco_binary"], "state"], min(10, budget()))
        return code == 0 and connected(raw)

    def workflow(args):
        for key, mode in (("workflow_launcher", 0o700), ("workflow_source", 0o444), ("workflow_config", 0o600)):
            pinned(Path(config[key]), config[key + "_sha256"], mode)
        code, raw = runner([config["workflow_launcher"]] + args, budget())
        if code != 0:
            raise CanaryError("Workflow did not confirm sharing or retrieval")
        value = decode(raw)
        if not isinstance(value, dict):
            raise CanaryError("Invalid workflow receipt")
        return value

    def publish(name, value):
        result_path = output / (name + ".json")
        persist_new(result_path, value)
        provenance = {"provider": "XMechBay", "dataset": "synthetic VPN canary",
                      "dataset_version": "1", "retrieved_at": now(), "source_modified_at": None,
                      "request": {"method": "LOCAL", "parameters": {}, "body_sha256": None,
                                  "summary": "Sanitized local verification of one synthetic Drive transfer"}}
        prov_path = output / (name + "-provenance.json")
        persist_new(prov_path, provenance)
        if not vpn():
            raise CanaryError("VPN not connected immediately before publication")
        result = workflow(["ingest-artifact", str(result_path), "--id",
                           "source:xmechbay:vpn-canary/" + config["run_id"] + "/" + name,
                           "--media-type", "application/json", "--provenance-file", str(prov_path),
                           "--rights", "open-access", "--license", "CC0-1.0",
                           "--title", "Synthetic VPN Drive verification"])
        expected = hashlib.sha256(encode(value)).hexdigest()
        if (result.get("status") != "shared" or result.get("object_sha256") != expected
                or not isinstance(result.get("record_sha256"), str)
                or not HASH.fullmatch(result["record_sha256"])
                or result.get("size_bytes") != len(encode(value))
                or Path(result.get("local_path", "")) != object_path(config, expected)):
            raise CanaryError("Result artifact publication was not verified")
        if hashlib.sha256(read(object_path(config, expected), limit=65536)).hexdigest() != expected:
            raise CanaryError("Result artifact was not persisted")
        return result["record_sha256"]

    try:
        while not vpn():
            sleep(min(config["poll_seconds"], budget()))
        require_absent(config)
        result = workflow(["get", "--id", config["identifier"], "--kind", "artifact",
                           "--sha256", config["object_sha256"]])
        if not vpn():
            raise CanaryError("VPN not connected immediately after retrieval")
        expected_path = object_path(config)
        if (result.get("status") != "ok" or result.get("scope") != "single-object"
                or result.get("object_sha256") != config["object_sha256"]
                or result.get("downloaded_objects") != 1 or result.get("uploaded_objects") != 0
                or Path(result.get("local_path", "")) != expected_path):
            raise CanaryError("Expected exactly one new cloud object")
        raw = read(expected_path, limit=65536)
        if len(raw) != config["size_bytes"] or hashlib.sha256(raw).hexdigest() != config["object_sha256"]:
            raise CanaryError("Downloaded object failed independent verification")
        download = {"schema_version": 1, "run_id": config["run_id"],
                    "status": "download-verified", "verified_at": now(),
                    "object_sha256": config["object_sha256"], "size_bytes": len(raw),
                    "downloaded_objects": 1, "vpn_connected_before_get": True,
                    "vpn_connected_after_get": True}
        first_record = publish("download", download)
        if not vpn():
            raise CanaryError("VPN not connected after first publication")
        completion = {"schema_version": 1, "run_id": config["run_id"],
                      "status": "roundtrip-verified", "verified_at": now(),
                      "download_object_sha256": config["object_sha256"],
                      "download_result_record_sha256": first_record,
                      "first_result_shared": True, "vpn_connected_before_first_publication": True,
                      "vpn_connected_after_first_publication": True}
        final_record = publish("complete", completion)
        summary.update(status="ok", completion_record_sha256=final_record,
                       download_result_record_sha256=first_record)
    except (CanaryError, OSError, ValueError, KeyError, TypeError):
        summary["status"] = "failed"
        raise CanaryError("Canary did not complete; inspect the private sanitized receipt") from None
    finally:
        summary["finished_at"] = now()
        persist_new(output / "status.json", summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = inspect(absolute(str(args.config)))
        require_absent(config)
        if args.apply:
            result = run(config)
        else:
            result = {"status": "planned", "run_id": config["run_id"], "deadline_utc": config["deadline_utc"],
                      "object_sha256": config["object_sha256"], "size_bytes": config["size_bytes"],
                      "network_used": False, "vpn_changed": False}
        print(encode(result).decode(), end="")
        return 0
    except (CanaryError, OSError, ValueError, KeyError, TypeError):
        print("VPN canary refused or incomplete; no VPN settings were changed", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
