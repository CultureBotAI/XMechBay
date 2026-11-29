#!/usr/bin/env python3
"""Constrain a dedicated SSH key to the publication protocol (#45, 2026-11-29).

Inputs: fixed administrator-supplied runtime/roots and SSH_ORIGINAL_COMMAND.
Output: a fixed server exec with protocol stdin/stdout, or a sanitized refusal.
No authentication-file changes, shell execution, credential reads, or downloads.
Deploy this gate separately at an immutable path; do not add it to a runtime pin.
"""

import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import stat
import sys


PYTHON = "/usr/bin/python3"
SOURCES = ("literature_store.py", "literature_sync.py")
HASH = re.compile(r"[0-9a-f]{64}\Z")
MAX_COMMAND_BYTES = 16384
MAX_SOURCE_BYTES = 1024 * 1024
OPERATIONS = {"inventory", "object-read", "object-write", "records-write-complete"}


class GateError(RuntimeError):
    """A fixed configuration or incoming request is outside the service scope."""


def absolute_path(value):
    if (not isinstance(value, str) or not value.startswith("/") or len(value) > 4096
            or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or os.path.normpath(value) != value or value.startswith("//")):
        raise GateError("Invalid configured path")
    value.encode("utf-8")
    return Path(value)


def real_directories(path):
    for part in reversed((path,) + tuple(path.parents)):
        if not stat.S_ISDIR(part.lstat().st_mode):
            raise GateError("Expected real directory ancestors")


def private_directory(path, mode):
    real_directories(path)
    info = path.lstat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != mode:
        raise GateError("Directory ownership or permissions differ")


def source_hash(path):
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                or before.st_uid != os.getuid() or stat.S_IMODE(before.st_mode) != 0o444):
            raise GateError("Invalid pinned source")
        data = stream.read(MAX_SOURCE_BYTES + 1)
        after = os.fstat(stream.fileno())
        current = path.lstat()
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
    if (not data or len(data) > MAX_SOURCE_BYTES
            or any(getattr(before, key) != getattr(after, key) for key in fields)
            or (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino)):
        raise GateError("Pinned source changed or is oversized")
    return hashlib.sha256(data).hexdigest()


def validate_settings(python, script, roots):
    if python != PYTHON:
        raise GateError("Unsupported interpreter")
    script = absolute_path(script)
    if script.name != "literature_sync.py" or not HASH.fullmatch(script.parent.name):
        raise GateError("Expected a content-addressed runtime")
    if not isinstance(roots, (list, tuple)) or not 1 <= len(roots) <= 8:
        raise GateError("Expected a bounded explicit root allowlist")
    roots = tuple(absolute_path(root) for root in roots)
    if len(set(roots)) != len(roots):
        raise GateError("Duplicate allowed roots")
    for root in roots:
        private_directory(root, 0o700)
    private_directory(script.parent, 0o500)
    if {path.name for path in script.parent.iterdir()} != set(SOURCES):
        raise GateError("Unexpected runtime entries")
    hashes = {name: source_hash(script.parent / name) for name in SOURCES}
    identity = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    if identity != script.parent.name:
        raise GateError("Runtime content pin mismatch")
    return {"python": PYTHON, "script": str(script), "roots": tuple(map(str, roots))}


def request_argv(original, settings):
    """Parse protocol data; never pass the supplied command to any shell."""
    if (not isinstance(original, str) or not original or len(original) > MAX_COMMAND_BYTES
            or any(ord(c) < 32 or ord(c) == 127 for c in original)
            or len(original.encode("utf-8")) > MAX_COMMAND_BYTES):
        raise GateError("Missing or invalid original command")
    try:
        words = shlex.split(original, comments=False, posix=True)
    except ValueError:
        raise GateError("Malformed original command") from None
    prefix = [settings["python"], "-B", settings["script"], "--root"]
    if (len(words) not in (7, 9) or words[:4] != prefix
            or words[4] not in settings["roots"] or words[5] != "serve"
            or words[6] not in OPERATIONS):
        raise GateError("Command is outside the allowed protocol")
    operation = words[6]
    suffix = []
    if operation in ("object-read", "object-write"):
        if len(words) != 9 or words[7] != "--sha256" or not HASH.fullmatch(words[8]):
            raise GateError("Object operation requires one exact digest")
        suffix = ["--sha256", words[8]]
    elif len(words) != 7:
        raise GateError("Unexpected protocol arguments")
    # -E/-s ignore Python environment and user site packages while retaining the
    # pinned script directory needed by the existing sibling-module import.
    return [PYTHON, "-E", "-s", "-B", settings["script"], "--root", words[4],
            "serve", operation] + suffix


def execution_environment():
    return {"HOME": pwd.getpwuid(os.getuid()).pw_dir,
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"}


def close_extra_fds():
    # Enumerate actual descriptors rather than assuming all inherited FDs are
    # below a possibly lowered process resource limit. /dev/fd exists on macOS.
    descriptors = [int(name) for name in os.listdir("/dev/fd") if name.isdecimal()]
    for fd in descriptors:
        if fd > 2:
            try:
                os.close(fd)
            except OSError as error:
                if error.errno != errno.EBADF:
                    raise


class GateParser(argparse.ArgumentParser):
    def error(self, message):
        raise GateError("Invalid fixed gate configuration")


def main(argv=None):
    parser = GateParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--python", required=True)
    parser.add_argument("--script", required=True)
    parser.add_argument("--root", action="append", required=True)
    try:
        args = parser.parse_args(argv)
        settings = validate_settings(args.python, args.script, args.root)
        command = request_argv(os.environ.get("SSH_ORIGINAL_COMMAND"), settings)
        environment = execution_environment()
        os.umask(0o077)
        os.chdir("/")
        close_extra_fds()
        os.execve(PYTHON, command, environment)
    except (GateError, OSError, ValueError, TypeError):
        print("literature-ssh-gate: request refused", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
