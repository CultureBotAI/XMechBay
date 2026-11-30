#!/usr/bin/env python3
"""Prepare a separate Drive OAuth configuration without starting sign-in.

Purpose: Drive-transfer setup, 2026-11-29. Inputs: existing rclone profile,
source remote, destination profile, remote name and explicit folder ID.
Outputs: presence-only metadata or a new private application-only profile.
The explicit --reuse-session mode may reuse a local session in another profile
on the SAME host. Never transfer that resulting profile to another host.
"""

import argparse
import configparser
import json
import os
from pathlib import Path
import re
import stat


def check_path(path):
    path = Path(path).expanduser()
    if not path.is_absolute():
        raise ValueError("configuration paths must be absolute")
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError("configuration paths must not contain symlinks")
    return path


def read_remote(source, remote):
    source = check_path(source)
    info = source.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise ValueError("source must be a private regular file")
    config = configparser.ConfigParser(interpolation=None)
    with source.open(encoding="utf-8") as handle:
        config.read_file(handle)
    if not config.has_section(remote) or config.get(remote, "type", fallback="") != "drive":
        raise ValueError("source remote must exist and have type drive")
    return config[remote]


def read_application(source, remote):
    config = read_remote(source, remote)
    return {key: config.get(key, fallback="").strip()
            for key in ("client_id", "client_secret")}


def prepare(application, destination, remote, folder_id, token=None):
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", remote):
        raise ValueError("invalid remote name")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", folder_id):
        raise ValueError("invalid folder ID")
    if not all(application.get(key) for key in ("client_id", "client_secret")):
        raise ValueError("a custom OAuth application ID and secret are required")
    destination = check_path(destination)
    if destination.exists():
        raise ValueError("destination exists; refusing to overwrite")
    destination.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if destination.parent.stat().st_mode & 0o077:
        raise ValueError("destination parent must have private permissions")
    config = configparser.ConfigParser(interpolation=None)
    config[remote] = {
        "type": "drive", "scope": "drive", "root_folder_id": folder_id,
        "client_id": application["client_id"],
        "client_secret": application["client_secret"],
    }
    if token is not None:
        # Explicit same-host reuse only; reject malformed/empty session material.
        parsed = json.loads(token)
        if not isinstance(parsed, dict) or not parsed.get("refresh_token"):
            raise ValueError("source session is missing its refresh token")
        config[remote]["token"] = token
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        config.write(handle)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-config", required=True)
    parser.add_argument("--source-remote", required=True)
    parser.add_argument("--destination-config")
    parser.add_argument("--remote")
    parser.add_argument("--folder-id")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--application-only", action="store_false", dest="reuse_session",
                      help="copy application settings only (default; safe for another host)")
    mode.add_argument("--reuse-session", action="store_true",
                      help="explicitly reuse the local session on this same host only")
    parser.set_defaults(reuse_session=False)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    application = read_application(args.source_config, args.source_remote)
    print(json.dumps({"client_id_present": bool(application["client_id"]),
                      "client_secret_present": bool(application["client_secret"]),
                      "session_reuse_requested": args.reuse_session,
                      "sign_in_started": False}))
    if args.apply:
        if not all((args.destination_config, args.remote, args.folder_id)):
            raise ValueError("apply requires destination, remote and folder ID")
        token = None
        if args.reuse_session:
            token = read_remote(args.source_config, args.source_remote).get("token", "")
        prepare(application, args.destination_config, args.remote, args.folder_id, token)
        print("Created private profile; session reused locally." if args.reuse_session
              else "Created private application-only profile; human sign-in is pending.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, configparser.Error):
        # Parser errors can embed source lines, including tokens. Never print them.
        raise SystemExit("OAuth preparation refused: check private paths, source remote, application settings, and destination collision.")
