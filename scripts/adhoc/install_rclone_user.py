#!/usr/bin/env python3
"""Install official pinned rclone on one Mac without administrator access.

Purpose: Drive-transfer setup, 2026-11-29. Inputs: explicit durable download
directory and user binary directory. Outputs: verified archive, checksum list,
one new executable, and a non-secret receipt. Default is a read-only plan.
The existing target is never overwritten. This does not configure OAuth.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import zipfile


VERSION = "1.74.3"


def user_path(value):
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError("paths must be absolute")
    # Refuse symlinks in deployment paths, including dangling links.
    for candidate in (path, *path.parents):
        if candidate.is_symlink():
            raise ValueError("deployment paths must not contain symlinks")
    resolved = path.resolve()
    if Path.home().resolve() not in resolved.parents:
        raise ValueError("deployment paths must be below the current user's home")
    return resolved


def fetch(url, destination):
    if destination.exists():
        raise ValueError("download destination already exists; use a fresh workspace")
    subprocess.run(
        ["/usr/bin/curl", "--fail", "--silent", "--show-error", "--location",
         "--proto", "=https", "--proto-redir", "=https", "--tlsv1.2",
         "--connect-timeout", "20", "--max-time", "180",
         "--output", str(destination), url],
        check=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--bin-dir", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    if platform.system() != "Darwin":
        raise ValueError("this helper supports macOS only")
    arch = {"x86_64": "amd64", "arm64": "arm64"}.get(platform.machine())
    if not arch:
        raise ValueError("unsupported macOS architecture")
    workspace = user_path(args.workspace)
    bin_dir = user_path(args.bin_dir)
    target = bin_dir / "rclone"
    if target.exists() or target.is_symlink():
        raise ValueError("rclone target already exists; refusing to overwrite")
    archive_name = f"rclone-v{VERSION}-osx-{arch}.zip"
    origin = f"https://downloads.rclone.org/v{VERSION}/"
    plan = {"version": VERSION, "architecture": arch,
            "archive_url": origin + archive_name,
            "checksum_url": origin + "SHA256SUMS", "target": str(target),
            "workspace": str(workspace), "apply": args.apply}
    print(json.dumps(plan, sort_keys=True), flush=True)
    if not args.apply:
        return
    workspace.mkdir(mode=0o700, parents=True, exist_ok=False)
    bin_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    sums = workspace / "SHA256SUMS"
    archive = workspace / archive_name
    fetch(origin + "SHA256SUMS", sums)
    fetch(origin + archive_name, archive)
    expected = []
    for line in sums.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-fA-F]{64})\s+\*?(.+)", line)
        if match and match.group(2) == archive_name:
            expected.append(match.group(1).lower())
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if len(expected) != 1 or digest != expected[0]:
        raise ValueError("official archive SHA-256 verification failed")
    member = f"rclone-v{VERSION}-osx-{arch}/rclone"
    with zipfile.ZipFile(archive) as package:
        if package.namelist().count(member) != 1:
            raise ValueError("archive must contain exactly one expected executable")
        binary = package.read(member)
    if not binary:
        raise ValueError("empty executable")
    # Exclusive creation protects an existing installation from accidental edits.
    with target.open("xb") as installed:
        installed.write(binary)
    target.chmod(0o700)
    version = subprocess.run([str(target), "version"], check=True,
                             capture_output=True, text=True).stdout
    if version.splitlines()[0] != f"rclone v{VERSION}":
        raise ValueError("installed executable did not report the pinned version")
    receipt = dict(plan, archive_sha256=digest,
                   binary_sha256=hashlib.sha256(binary).hexdigest(),
                   binary_bytes=len(binary), version_output=version)
    (workspace / "receipt.json").write_text(
        json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(version.strip())
    print("Verified official checksum and installed executable; receipt saved.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError,
            zipfile.BadZipFile) as exc:
        raise SystemExit(f"Installation refused or failed: {exc}")
