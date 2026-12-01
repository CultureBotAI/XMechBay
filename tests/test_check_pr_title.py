"""Pull request title prefix check (2026-11-30, XMechBay #72).

Inputs: synthetic titles and the workflow file in this tree.
Outputs: unittest assertions; never contacts GitHub.
"""

import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE / "scripts"))
import check_pr_title as check
sys.path.pop(0)


class PullRequestTitleTests(unittest.TestCase):
    def run_main(self, environ):
        with patch("sys.stdout", new=io.StringIO()) as out, patch("sys.stderr", new=io.StringIO()) as err:
            code = check.main(environ)
        return code, out.getvalue() + err.getvalue()

    def test_prefix_with_space_and_summary_is_required(self):
        for title, allowed in [
            ("[public-source] Add a synthetic feature", True),
            ("[public-source]Missing space", False),
            ("[public-source]\tTab", False),
            ("[public-source] ", False),
            ("[public-source]    ", False),
            ("[Public-Source] Wrong case", False),
            (" [public-source] Leading space", False),
            ("Add a synthetic feature", False),
            ("", False),
        ]:
            with self.subTest(title=title):
                self.assertIs(check.title_ok(title), allowed)
                self.assertEqual(self.run_main({"PR_TITLE": title})[0], 0 if allowed else 1)

    def test_missing_title_fails_closed(self):
        self.assertEqual(self.run_main({})[0], 1)

    def test_title_is_never_echoed(self):
        title = "::error::synthetic injected annotation"
        code, output = self.run_main({"PR_TITLE": title})
        self.assertEqual(code, 1)
        self.assertNotIn(title, output)
        code, output = self.run_main({"PR_TITLE": "[public-source] " + title})
        self.assertEqual(code, 0)
        self.assertNotIn(title, output)

    def test_workflow_passes_title_only_through_env_and_runs_on_edits(self):
        workflow = (SOURCE / ".github/workflows/pr-title.yml").read_text()
        self.assertRegex(workflow, r"types: \[opened, edited, reopened, synchronize\]")
        self.assertNotIn("pull_request_target", workflow)
        expressions = [line.strip() for line in workflow.splitlines() if "${{" in line]
        self.assertEqual(expressions, [
            "PR_TITLE: ${{ github.event.pull_request.title }}",
            "PR_BASE_SHA: ${{ github.event.pull_request.base.sha }}",
            "PR_HEAD_SHA: ${{ github.event.pull_request.head.sha }}",
        ])
        self.assertIn("fetch-depth: 0", workflow)
        self.assertRegex(workflow, r"(?m)^permissions:\n  contents: read$")
        self.assertIn("persist-credentials: false", workflow)
        self.assertRegex(workflow, r"(?m)^    name: Pull request title prefix$")



class PullRequestCommitTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.environment = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Example Maintainer")
        self.git("config", "user.email", "maintainer@example.invalid")
        self.base = self.commit("[public-source] Synthetic base")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True).stdout.decode().strip()

    def commit(self, message):
        self.git("commit", "--allow-empty", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def run_main(self, head, title="[public-source] Synthetic title", base=None):
        environ = {"PR_TITLE": title, "PR_BASE_SHA": base or self.base, "PR_HEAD_SHA": head}
        with patch("sys.stdout", new=io.StringIO()) as out, patch("sys.stderr", new=io.StringIO()) as err:
            code = check.main(environ, self.root)
        return code, out.getvalue() + err.getvalue()

    def test_every_commit_in_the_pull_request_needs_the_prefix(self):
        good = self.commit("[public-source] Synthetic change")
        self.assertEqual(self.run_main(good)[0], 0)
        secret = "::warning::synthetic unprefixed subject"
        bad = self.commit(secret)
        code, output = self.run_main(bad)
        self.assertEqual(code, 1)
        self.assertIn(bad[:12], output)
        self.assertNotIn(good[:12], output)
        self.assertNotIn(secret, output)
        self.assertEqual(self.run_main(self.commit("[public-source]Missing space"), base=bad)[0], 1)

    def test_commits_already_on_the_base_are_not_rechecked(self):
        self.git("commit", "--allow-empty", "-qm", "Unprefixed commit already on the base")
        base = self.git("rev-parse", "HEAD")
        head = self.commit("[public-source] Synthetic change")
        self.assertEqual(self.run_main(head, base=base)[0], 0)

    def test_bad_title_still_fails_when_commits_pass(self):
        head = self.commit("[public-source] Synthetic change")
        self.assertEqual(self.run_main(head, title="Unprefixed title")[0], 1)

    def test_partial_or_malformed_commit_range_fails_closed(self):
        head = self.commit("[public-source] Synthetic change")
        for environ in [{"PR_TITLE": "[public-source] T", "PR_HEAD_SHA": head}, {"PR_TITLE": "[public-source] T", "PR_BASE_SHA": self.base}, {"PR_TITLE": "[public-source] T", "PR_BASE_SHA": "short", "PR_HEAD_SHA": head}, {"PR_TITLE": "[public-source] T", "PR_BASE_SHA": "1" * 40, "PR_HEAD_SHA": head}]:
            with self.subTest(environ=environ), patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()):
                self.assertEqual(check.main(environ, self.root), 1)


if __name__ == "__main__":
    unittest.main()
