#!/usr/bin/env python3
"""Prepare one private library SSH identity and inactive alias, issue #45, 2026-11-29.

Inputs: explicit SSH/config paths, dedicated key name, alias, host, public trust.
Outputs with --apply: host-local keypair, adjacent config backup, proposal and
receipt. Default plans only. Never reads private-key bytes, activates aliases,
changes authorized_keys, loads an agent, or makes any network connection.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import unicodedata


def checked(path, directory=False):
    path = Path(os.path.abspath(str(path)))
    for parent in reversed(path.parents):
        if not stat.S_ISDIR(parent.lstat().st_mode):
            raise ValueError("Symlink/non-directory ancestor refused")
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid or info.st_uid != os.getuid():
        raise ValueError("Expected an ordinary owned path")
    return path


def read_public(path, limit=65536):
    checked(path)
    if path.stat().st_size > limit:
        raise ValueError("Public/config input exceeds bound")
    return path.read_bytes()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write_new(path, data):
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    if read_public(path) != data:
        raise RuntimeError("Persisted public/config bytes differ")


def key_metadata(path):
    # Deliberately stat-only: private-key contents never enter this helper.
    checked(path)
    info = path.stat()
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError("Dedicated identity must be mode 0600")
    return {k: getattr(info, k) for k in ("st_dev", "st_ino", "st_size", "st_mtime_ns")}


def literal_ssh_path(path):
    """Issue #47: SSH expands tokens and environment references inside quotes."""
    value = os.path.abspath(str(path))
    if any(c in value for c in ('"', "\\", "%", "$")) or any(
            unicodedata.category(c) == "Cc" for c in value):
        raise ValueError("Unsupported expansion or control character in an SSH path")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("ssh-dir", "workspace", "known-hosts"):
        parser.add_argument("--" + name, required=True, type=Path)
    for name in ("key-name", "alias", "host", "comment"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    for value in (args.key_name, args.alias, args.host, args.comment):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value) or value in (".", ".."):
            parser.error("Names must be simple tokens, without paths or contact information")
    # Refuse interpretation hazards before reading inputs or creating outputs.
    literal_ssh_path(args.ssh_dir / args.key_name)
    literal_ssh_path(args.known_hosts)
    ssh_dir = checked(args.ssh_dir, directory=True)
    if stat.S_IMODE(ssh_dir.stat().st_mode) != 0o700:
        raise ValueError("SSH directory must already have mode 0700")
    workspace = checked(args.workspace, directory=True)
    if stat.S_IMODE(workspace.stat().st_mode) != 0o700:
        raise ValueError("Workspace must already have mode 0700")
    trust = checked(args.known_hosts)
    config = ssh_dir / "config"
    original = read_public(config)
    key = ssh_dir / args.key_name
    public = ssh_dir / (args.key_name + ".pub")
    proposal = workspace / "config.proposed"
    receipt_path = workspace / "preparation.json"
    request = {"ssh_dir": str(ssh_dir), "key": str(key), "alias": args.alias,
               "host": args.host, "comment": args.comment, "known_hosts": str(trust),
               "known_hosts_sha256": sha(read_public(trust)), "original_config_sha256": sha(original)}
    if receipt_path.exists():
        prior = json.loads(read_public(receipt_path))
        if (prior["request"] != request or prior["private_key_metadata"] != key_metadata(key)
                or prior["public_key_sha256"] != sha(read_public(public))
                or prior["proposal_sha256"] != sha(read_public(proposal))
                or sha(read_public(Path(prior["backup"]))) != sha(original)):
            raise ValueError("Existing preparation changed; inspect without replacing it")
        print(json.dumps({"action": "unchanged", "receipt": str(receipt_path)}))
        return 0
    for path in (key, public, proposal, receipt_path):
        if os.path.lexists(str(path)):
            raise ValueError("Dedicated output already exists without this helper's receipt")
    for line in original.decode("utf-8").splitlines():
        words = line.split()
        if words and words[0].lower() == "host" and args.alias.lower() in [w.lower() for w in words[1:]]:
            raise ValueError("Alias already explicitly present")
    # Prepend scalar options before Include/Host *; preserve every original byte.
    # IdentityFile is additive: pre-existing wildcard entries remain unchanged.
    block = ("# Dedicated literature sync; proposed by issue #45 helper.\n"
             "Host " + args.alias + "\n"
             "  HostName " + args.host + "\n"
             "  IdentityFile \"" + str(key) + "\"\n"
             "  IdentitiesOnly yes\n  IdentityAgent none\n  AddKeysToAgent no\n"
             "  UseKeychain no\n  BatchMode yes\n  StrictHostKeyChecking yes\n"
             "  UpdateHostKeys no\n  ForwardAgent no\n"
             "  UserKnownHostsFile \"" + str(trust) + "\"\n\n"
             # Issue #46: leading Include/global directives in the original
             # config must not accidentally inherit the dedicated Host block.
             "Host *\n").encode()
    if not args.apply:
        print(json.dumps({"action": "plan", "request": request,
                          "proposal": str(proposal), "config_activation": False}, sort_keys=True))
        return 0
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = config.with_name(config.name + ".bak-literature-sync-" + stamp)
    write_new(backup, original)
    staged_dir = Path(tempfile.mkdtemp(prefix=".literature-key-", dir=str(ssh_dir)))
    staged = staged_dir / "identity"
    result = subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                             "-C", args.comment, "-f", str(staged)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=30)
    if result.returncode:
        raise RuntimeError("Dedicated key generation failed; staging retained")
    staged_public = staged.with_name(staged.name + ".pub")
    staged_public.chmod(0o600)
    key_metadata(staged)
    public_bytes = read_public(staged_public)
    if not public_bytes.startswith(b"ssh-ed25519 "):
        raise ValueError("Unexpected generated public key")
    # Atomic exclusive links avoid overwriting a racing destination; bytes never
    # leave this host. Retain incomplete staging on any failure for diagnosis.
    os.link(staged, key)
    os.link(staged_public, public)
    staged.unlink()
    staged_public.unlink()
    staged_dir.rmdir()
    write_new(proposal, block + original)
    if read_public(config) != original:
        raise ValueError("Existing config changed; no activation performed")
    receipt = {"request": request, "backup": str(backup), "proposal": str(proposal),
               "private_key_metadata": key_metadata(key), "public_key_sha256": sha(public_bytes),
               "proposal_sha256": sha(read_public(proposal)), "config_activation": False,
               "prepared_at": datetime.now(timezone.utc).isoformat()}
    write_new(receipt_path, (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode())
    print(json.dumps({"action": "prepared", "public_key": str(public),
                      "receipt": str(receipt_path), "config_activation": False}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
