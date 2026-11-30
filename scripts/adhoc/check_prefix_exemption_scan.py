#!/usr/bin/env python3
"""Run the candidate guard's ancestry scan with and without a prefix exemption.

Purpose: before installing a prefix exemption (XMechBay #72), confirm that the
exempt commit passes every other guard check (content, paths, linearity, root)
under the scanner in this tree, so the exemption alone unblocks publication.
Inputs: argv[1] clean root commit ID, argv[2] tip commit ID to scan,
argv[3:] commit IDs to exempt from the message prefix. Run inside a clone.
Outputs: one line per mode with the guard's counts or its refusal text. No
network calls, no pushes, no writes. Date: 2026-11-30.
"""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import publication_guard as guard  # noqa: E402


def main(argv):
    clean_root, tip, exempt = argv[1], argv[2], sorted(set(argv[3:]))
    root = Path(guard.git(Path.cwd(), "rev-parse", "--show-toplevel").decode().strip())
    base = {"schema_version": 1, "repository_id": 1, "repository_full_name": "example-org/fleet-tools", "clean_root": clean_root, "remote_name": "origin"}
    updates = [("refs/heads/public/exemption-check", tip, "refs/heads/public/exemption-check", guard.ZERO)]
    for label, contract in (("without exemption", base), ("with exemption", {**base, "prefix_exempt_commits": exempt})):
        guard.validate_contract(contract)
        try:
            print(label + ": passed", guard.scan_updates(root, contract, updates, []))
        except guard.Refusal as error:
            print(label + ": refused:", error)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
