"""Pull request title prefix check (2026-11-30, XMechBay #72).

Inputs: synthetic titles and the workflow file in this tree.
Outputs: unittest assertions; never contacts GitHub.
"""

import io
from pathlib import Path
import re
import sys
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
        self.assertEqual(expressions, ["PR_TITLE: ${{ github.event.pull_request.title }}"])
        self.assertRegex(workflow, r"(?m)^permissions:\n  contents: read$")
        self.assertIn("persist-credentials: false", workflow)
        self.assertRegex(workflow, r"(?m)^    name: Pull request title prefix$")


if __name__ == "__main__":
    unittest.main()
