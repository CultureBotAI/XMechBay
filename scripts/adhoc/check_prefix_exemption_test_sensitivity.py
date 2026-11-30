#!/usr/bin/env python3
"""Confirm the prefix-exemption and PR-title tests fail when each fix is reverted.

Purpose: mutation check for XMechBay #72 (prefix exemption and title check).
Inputs: none; copies this checkout's scripts/ and tests/ to a temporary
directory per mutant, applies one textual mutation and runs the named tests.
Outputs: a baseline line (the same tests on the unmutated copy must pass), then
one line per mutant, "killed" when the tests fail as they should.
Exit 1 if the baseline fails or any mutant survives. No network, no writes to the checkout. Date: 2026-11-30.
"""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

SOURCE = Path(__file__).resolve().parents[2]
GUARD_TESTS = "tests.test_publication_guard.PublicationGuardTests"
MUTANTS = [
    ("exemption ignored", "scripts/publication_guard.py", "(commit not in exempt and not message.startswith(PREFIX))", "not message.startswith(PREFIX)", [GUARD_TESTS + ".test_prefix_exemption_waives_only_the_listed_message_prefix"]),
    ("exempt commits skip content scan", "scripts/publication_guard.py", "        if sum(line.startswith(b\"parent \") for line in header.splitlines()) > 1:", "        if commit in exempt:\n            continue\n        if sum(line.startswith(b\"parent \") for line in header.splitlines()) > 1:", [GUARD_TESTS + ".test_prefix_exempt_commits_still_get_content_and_linearity_checks"]),
    ("exemption list unsorted allowed", "scripts/publication_guard.py", " or exempt != sorted(set(exempt))", "", [GUARD_TESTS + ".test_contract_requires_exact_schema_and_unique_keys"]),
    ("exemption list unbounded", "scripts/publication_guard.py", " or len(exempt) > MAX_PREFIX_EXEMPTIONS", "", [GUARD_TESTS + ".test_contract_requires_exact_schema_and_unique_keys"]),
    ("installer skips local commit check", "scripts/install_publication_guard.py", "            raise guard.Refusal(\"Each prefix-exempt commit must be a locally available commit.\")", "            pass", [GUARD_TESTS + ".test_installer_pins_prefix_exemptions_and_requires_published_commits"]),
    ("installer skips published check", "scripts/install_publication_guard.py", "            raise guard.Refusal(\"Each prefix-exempt commit must already be on the fetched origin/main.\")", "            pass", [GUARD_TESTS + ".test_installer_pins_prefix_exemptions_and_requires_published_commits"]),
    ("installer skips origin/main presence", "scripts/install_publication_guard.py", "            raise guard.Refusal(\"Prefix exemptions need a fetched origin/main to confirm the commits are published.\")", "            published = \"\"", [GUARD_TESTS + ".test_installer_pins_prefix_exemptions_and_requires_published_commits"]),
    ("installer CLI keeps duplicates", "scripts/install_publication_guard.py", "sorted(set(args.prefix_exempt_commit))", "list(args.prefix_exempt_commit)", [GUARD_TESTS + ".test_installer_command_line_sorts_and_deduplicates_exemptions"]),
    ("title summary not required", "scripts/check_pr_title.py", " and bool(title[len(PREFIX):].strip())", "", ["tests.test_check_pr_title"]),
    ("title echoed", "scripts/check_pr_title.py", "        print(\"Pull request title starts with the public-source prefix.\")", "        print(title)", ["tests.test_check_pr_title"]),
    ("commit messages ignored", "scripts/check_pr_title.py", "        if not separator or not message.startswith(PREFIX.encode()):", "        if not separator:", ["tests.test_check_pr_title"]),
    ("partial commit range accepted", "scripts/check_pr_title.py", "    if base is not None or head is not None:", "    if base is not None and head is not None:", ["tests.test_check_pr_title"]),
]


def copy_tree(directory):
    copy = Path(directory)
    for name in ("scripts", "tests", "config", ".github", ".githooks"):
        if (SOURCE / name).exists():
            shutil.copytree(SOURCE / name, copy / name, symlinks=True)
    return copy


def main():
    with tempfile.TemporaryDirectory() as directory:
        copy = copy_tree(directory)
        tests = sorted({name for *_, names in MUTANTS for name in names})
        baseline = subprocess.run([sys.executable, "-B", "-m", "unittest", *tests], cwd=copy, capture_output=True)
        print("baseline (unmutated): " + ("passed" if baseline.returncode == 0 else "FAILED"))
        if baseline.returncode:
            return 1
    survivors = 0
    for label, relative, old, new, tests in MUTANTS:
        with tempfile.TemporaryDirectory() as directory:
            copy = copy_tree(directory)
            target = copy / relative
            text = target.read_text()
            if text.count(old) != 1:
                print(label + ": mutation anchor not found exactly once")
                survivors += 1
                continue
            target.write_text(text.replace(old, new))
            result = subprocess.run([sys.executable, "-B", "-m", "unittest", *tests], cwd=copy, capture_output=True)
            killed = result.returncode != 0
            survivors += not killed
            print(label + ": " + ("killed" if killed else "SURVIVED"))
    return 1 if survivors else 0


if __name__ == "__main__":
    sys.exit(main())
