#!/usr/bin/env python3
"""Offline tests for the session-freshness skill (2026-12-29).

Inputs: throwaway Git repositories built in temporary directories, canned
process listings and session logs, canned GitHub answers, and the repository's
synthetic examples. Output: unittest results. No SSH, no network, no real
session folder and no live settings are touched.
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
SCRIPT = ROOT / ".agents/skills/session-freshness/scripts/session_freshness.py"
SPEC = importlib.util.spec_from_file_location("session_freshness_test", SCRIPT)
SF = importlib.util.module_from_spec(SPEC)
sys.modules["session_freshness_test"] = SF
SPEC.loader.exec_module(SF)

AT = chr(64)
SLUG = "example-org/SampleMech"
MUTATING = (
    "fetch", "pull", "switch", "checkout", "reset", "merge", "rebase", "commit", "push", "stash",
    "clean", "gc", "add", "remote", "branch", "tag", "worktree", "update-ref", "restore", "am",
    "cherry-pick", "submodule", "prune", "repack", "maintenance", "update-index", "read-tree",
)


def isolated_env():
    env = dict(os.environ)
    env.update({
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_AUTHOR_NAME": "Test Author", "GIT_AUTHOR_EMAIL": "author" + AT + "example.invalid",
        "GIT_COMMITTER_NAME": "Test Author", "GIT_COMMITTER_EMAIL": "author" + AT + "example.invalid",
    })
    return env


def git(folder, *args):
    result = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, env=isolated_env())
    if result.returncode:
        raise AssertionError("git %s failed: %s" % (" ".join(args), result.stderr))
    return result.stdout.strip()


def commit(folder, name, text, subject):
    (Path(folder) / name).write_text(text)
    git(folder, "add", name)
    git(folder, "commit", "-q", "-m", subject)
    return git(folder, "rev-parse", "HEAD")


def tree_state(folder):
    """Every file under folder, the Git directory included: size, content hash and modification time."""
    state = {}
    for base, dirs, files in os.walk(folder):
        dirs.sort()
        for name in sorted(files):
            path = Path(base) / name
            info = path.lstat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "link"
            state[str(path.relative_to(folder))] = (info.st_size, digest, info.st_mtime_ns)
        state[str(Path(base).relative_to(folder)) + "/"] = tuple(sorted(dirs + files))
    return state


class LocalGitHub:
    """A stand-in for GitHub answered from a bare repository on disk."""

    def __init__(self, bare, slug=SLUG):
        self.bare, self.slug, self.paths = bare, slug, []

    def __call__(self, path, jq):
        self.paths.append(path)
        prefix = "repos/%s" % self.slug
        if path == prefix:
            return {"default_branch": "main"}
        if path == prefix + "/commits/main":
            return {"sha": git(self.bare, "rev-parse", "main"), "date": git(self.bare, "log", "-1", "--format=%cI", "main")}
        if path.startswith(prefix + "/compare/"):
            spec, _, query = path[len(prefix) + 9:].partition("?")
            base, head = spec.split("...")
            page = int(dict(item.split("=") for item in query.split("&")).get("page", "1"))
            if subprocess.run(["git", "-C", str(self.bare), "cat-file", "-e", base + "^{commit}"],
                              capture_output=True).returncode:
                raise SF.NotFound()
            lines = [line for line in git(self.bare, "log", "--reverse", "--format=%H%x09%cI%x09%s", base + ".." + head).splitlines() if line]
            commits = [dict(zip(("sha", "date", "subject"), line.split("\t", 2))) for line in lines]
            merge_base = git(self.bare, "merge-base", base, head)
            return {
                "ahead_by": len(commits), "behind_by": int(git(self.bare, "rev-list", "--count", head + ".." + base)),
                "total_commits": len(commits), "merge_base": merge_base,
                "commits": commits[(page - 1) * 100:page * 100],
                "files": [line for line in git(self.bare, "diff", "--name-only", merge_base, head).splitlines() if line],
            }
        raise SF.NotFound()


class CannedGitHub:
    """Canned answers keyed by path; a value that is an exception is raised."""

    def __init__(self, answers):
        self.answers, self.paths = answers, []

    def __call__(self, path, jq):
        self.paths.append(path)
        answer = self.answers.get(path, SF.NotFound())
        if isinstance(answer, Exception):
            raise answer
        return answer


def sha(letter):
    return letter * 40


def facts(**changes):
    value = {
        "path": "~/work/SampleMech", "repo": SLUG, "branch": "main", "head": sha("a"),
        "main_ref": "origin/main", "cached_main": sha("a"), "merge_base": sha("a"),
        "behind_cached": 0, "ahead_cached": 0, "unpushed": 0, "pushed_ancestors": [],
        "pushed_ancestors_truncated": False, "uncommitted_tracked": 0, "untracked": 0,
        "last_fetch_age_seconds": 3600, "errors": [],
    }
    value.update(changes)
    return value


def compare_answer(ahead, behind=0, commits=None, files=None, merge_base=None):
    commits = commits if commits is not None else [
        {"sha": "%040x" % (index + 1), "date": "2026-01-0%dT00:00:00Z" % (index % 9 + 1), "subject": "Commit %d" % (index + 1)}
        for index in range(min(ahead, 100))]
    return {"ahead_by": ahead, "behind_by": behind, "total_commits": ahead, "merge_base": merge_base or sha("a"),
            "commits": commits, "files": files if files is not None else ["data/one.yaml"]}


def github_with(compares, tip=sha("f")):
    answers = {"repos/%s" % SLUG: {"default_branch": "main"},
               "repos/%s/commits/main" % SLUG: {"sha": tip, "date": "2026-01-09T00:00:00Z"}}
    for base, answer in compares.items():
        answers["repos/%s/compare/%s...%s?per_page=100" % (SLUG, base, tip)] = answer
    canned = CannedGitHub(answers)
    return SF.GitHub(call=canned), canned


class ReadOnlyGitTests(unittest.TestCase):
    def test_wrapper_refuses_every_subcommand_that_can_change_a_folder(self):
        for name in MUTATING:
            with self.subTest(name=name), self.assertRaises(ValueError):
                SF.git_argv("/work/x", name)
            self.assertNotIn(name, SF.GIT_READ_ONLY)

    def test_config_and_symbolic_ref_are_allowed_only_in_their_reading_form(self):
        self.assertIn("config", SF.git_argv("/work/x", "config", "--get", "remote.origin.url"))
        self.assertIn("symbolic-ref", SF.git_argv("/work/x", "symbolic-ref", "-q", "--short", "HEAD"))
        for args in (("config", "user.name", "someone"), ("config", "--unset", "x"), ("config", "--get"),
                     ("symbolic-ref", "HEAD", "refs/heads/other"), ("symbolic-ref", "-d", "HEAD"),
                     ("rev-parse",), ()):
            with self.subTest(args=args), self.assertRaises(ValueError):
                SF.git_argv("/work/x", *args)

    def test_every_git_call_forbids_transports_index_writes_and_the_file_monitor(self):
        argv = SF.git_argv("/work/x", "status", "--porcelain")
        self.assertIn("--no-optional-locks", argv)
        self.assertIn("protocol.allow=never", argv)
        self.assertIn("core.fsmonitor=false", argv)
        self.assertLess(argv.index("protocol.allow=never"), argv.index("status"))
        env = SF.git_env()
        self.assertEqual(env["GIT_OPTIONAL_LOCKS"], "0")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_NO_LAZY_FETCH"], "1")

    def test_origin_address_is_reduced_to_owner_and_name(self):
        secret = "s3cr3t-value"
        for url in ("https://github.com/example-org/SampleMech.git", "https://github.com/example-org/SampleMech",
                    "https://someone:" + secret + AT + "github.com/example-org/SampleMech.git",
                    "git" + AT + "github.com:example-org/SampleMech.git", "ssh://git" + AT + "github.com/example-org/SampleMech"):
            with self.subTest(url=url.replace(secret, "…")):
                self.assertEqual(SF.repo_slug(url), SLUG)
        for url in ("", None, "/work/origin.git", "https://gitlab.example.invalid/a/b.git",
                    "https://github.com/only-owner", "https://github.com/a/b/c"):
            self.assertIsNone(SF.repo_slug(url))


class FolderFactsTests(unittest.TestCase):
    """A session folder that has not fetched while its origin moved on."""

    def setUp(self):
        self.env = mock.patch.dict(os.environ, isolated_env())
        self.env.start()
        self.addCleanup(self.env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.origin, self.seed, self.session = base / "origin.git", base / "seed", base / "session"
        git(base, "init", "-q", "--bare", "--initial-branch=main", str(self.origin))
        git(base, "clone", "-q", str(self.origin), str(self.seed))
        commit(self.seed, "a.txt", "one\n", "First record")
        self.shared = commit(self.seed, "b.txt", "one\n", "Second record")
        git(self.seed, "push", "-q", "origin", "HEAD:main")
        git(base, "clone", "-q", str(self.origin), str(self.session))
        # the origin moves on after the session folder was made
        commit(self.seed, "data.txt", "new\n", "Add the new records")
        self.tip = commit(self.seed, "pages.txt", "new\n", "Regenerate the pages")
        git(self.seed, "push", "-q", "origin", "HEAD:main")
        # the session: one local commit, one edited file, one new file, one file touched without change
        self.own_commit = commit(self.session, "work.txt", "mine\n", "Local work")
        (self.session / "a.txt").write_text("edited\n")
        (self.session / "scratch.txt").write_text("untracked\n")
        (self.session / "b.txt").write_text("one\n")
        later = time.time() + 30
        os.utime(self.session / "b.txt", (later, later))
        git(self.session, "remote", "set-url", "origin", "https://github.com/%s.git" % SLUG)

    def test_reading_a_folder_changes_no_byte_of_it_or_of_its_git_directory(self):
        before, origin_before = tree_state(self.session), tree_state(self.origin)
        result = SF.folder_facts(str(self.session))
        self.assertEqual(result["head"], self.own_commit)
        self.assertEqual(tree_state(self.session), before)
        self.assertEqual(tree_state(self.origin), origin_before)

    def test_reports_branch_head_unpushed_and_uncommitted(self):
        result = SF.folder_facts(str(self.session))
        self.assertEqual(result["repo"], SLUG)
        self.assertEqual(result["branch"], "main")
        self.assertEqual(result["head"], self.own_commit)
        self.assertEqual(result["unpushed"], 1)
        self.assertEqual(result["pushed_ancestors"], [self.shared])
        self.assertEqual(result["uncommitted_tracked"], 1, "a touched but unchanged file is not a change")
        self.assertEqual(result["untracked"], 1)
        self.assertEqual(result["merge_base"], self.shared)
        self.assertEqual(result["errors"], [])

    def test_the_folders_own_view_is_stale_because_nothing_is_fetched(self):
        result = SF.folder_facts(str(self.session))
        self.assertEqual(result["cached_main"], self.shared)
        self.assertEqual(result["behind_cached"], 0)
        self.assertEqual(result["ahead_cached"], 1)
        self.assertEqual(git(self.session, "rev-parse", "origin/main"), self.shared)

    def test_github_comparison_finds_what_the_stale_folder_cannot_see(self):
        report = SF.build_report(
            [{"key": "laptop-a", "label": "Laptop A", "collection": SF.collect(folders=[str(self.session)], discover=False)}],
            SF.GitHub(call=LocalGitHub(self.origin)))
        folder = report["hosts"][0]["folders"][0]
        self.assertEqual(folder["behind_cached"], 0)
        assessment = folder["assessment"]
        self.assertEqual(assessment["state"], "behind")
        self.assertEqual(assessment["behind"], 2)
        self.assertFalse(assessment["head_on_github"])
        self.assertEqual(assessment["basis"], "merge-base")
        self.assertEqual([item["subject"] for item in assessment["missing"]], ["Regenerate the pages", "Add the new records"])
        self.assertEqual(assessment["main"]["sha"], self.tip)
        text = SF.render(report)
        self.assertIn("Add the new records", text)
        self.assertIn("1 tracked, 1 untracked", text)

    def test_collecting_runs_only_read_only_git_subcommands(self):
        seen = []
        real = subprocess.run

        def recorder(argv, *args, **kwargs):
            seen.append(list(argv))
            return real(argv, *args, **kwargs)

        with mock.patch.object(SF.subprocess, "run", recorder):
            SF.collect(folders=[str(self.session)], discover=False)
        git_calls = [argv for argv in seen if argv and os.path.basename(argv[0]) == "git"]
        self.assertGreater(len(git_calls), 5)
        for argv in git_calls:
            position = argv.index("-C") + 2
            self.assertIn(argv[position], SF.GIT_READ_ONLY, argv)
            self.assertFalse(set(argv) & set(MUTATING), argv)
        self.assertEqual(len(seen), len(git_calls), "folder mode runs nothing but git")

    def test_detached_head_and_a_folder_with_no_remote_are_reported_not_guessed(self):
        git(self.session, "checkout", "-q", "--detach", self.shared)
        self.assertIsNone(SF.folder_facts(str(self.session))["branch"])
        lone = Path(self.tmp.name) / "lone"
        git(self.tmp.name, "init", "-q", "--initial-branch=main", str(lone))
        commit(lone, "x.txt", "x\n", "Only commit")
        result = SF.folder_facts(str(lone))
        self.assertIsNone(result["repo"])
        self.assertIsNone(result["cached_main"])
        self.assertIsNone(result["behind_cached"])
        self.assertIsNone(result["merge_base"])
        self.assertEqual(result["unpushed"], 1)

    def test_a_path_inside_a_repository_resolves_to_its_top_and_a_plain_folder_to_none(self):
        inner = self.session / "sub"
        inner.mkdir()
        self.assertEqual(SF.folder_facts(str(inner))["path"], SF.tilde(str(self.session)))
        plain = Path(self.tmp.name) / "plain"
        plain.mkdir()
        self.assertIsNone(SF.folder_facts(str(plain)))

    def test_last_fetch_age_is_the_newest_fetch_of_any_worktree_of_the_repository(self):
        self.assertIsNone(SF.folder_facts(str(self.session))["last_fetch_age_seconds"], "a clone records no fetch")
        linked = Path(self.tmp.name).resolve() / "linked"
        git(self.session, "worktree", "add", "-q", "--detach", str(linked), self.shared)
        marker = self.session / ".git" / "FETCH_HEAD"
        marker.write_text("")
        then = time.time() - 7200
        os.utime(marker, (then, then))
        for folder in (self.session, linked):
            age = SF.folder_facts(str(folder))["last_fetch_age_seconds"]
            self.assertTrue(7100 <= age <= 7400, (folder.name, age))

    def test_a_slow_untracked_scan_is_unknown_not_zero(self):
        real = SF.run_git

        def slow(folder, *args, **kwargs):
            return None if args and args[0] == "ls-files" else real(folder, *args, **kwargs)

        with mock.patch.object(SF, "run_git", slow):
            result = SF.folder_facts(str(self.session))
        self.assertIsNone(result["untracked"])
        self.assertEqual(result["uncommitted_tracked"], 1)
        self.assertIn("untracked_scan_failed", result["errors"])

    def test_collection_never_carries_the_origin_address(self):
        git(self.session, "remote", "set-url", "origin", "https://someone:s3cr3t-value%sgithub.com/%s.git" % (AT, SLUG))
        text = json.dumps(SF.collect(folders=[str(self.session)], discover=False))
        self.assertNotIn("s3cr3t-value", text)
        self.assertIn(SLUG, text)


class SessionDiscoveryTests(unittest.TestCase):
    def test_agent_kind_recognizes_the_three_agents_and_nothing_else(self):
        self.assertEqual(SF.agent_kind("/opt/tools/bin/codex"), "codex")
        self.assertEqual(SF.agent_kind("codex-personal"), "codex")
        self.assertEqual(SF.agent_kind("claude"), "claude")
        self.assertEqual(SF.agent_kind("/opt/share/claude/versions/2.1.0"), "claude")
        self.assertEqual(SF.agent_kind("agy"), "agy")
        for other in ("codexbar-helper-app", "/usr/bin/python3", "node", "git", "claudette", ""):
            self.assertIsNone(SF.agent_kind(other), other)

    def test_processes_without_a_terminal_and_agent_children_are_dropped(self):
        listing = "\n".join([
            "  101   1 ttys001 /opt/tools/bin/codex",
            "  102 101 ttys001 /opt/tools/bin/codex",
            "  103   1 ??      /opt/tools/bin/codex",
            "  104   1 ttys002 claude",
            "  105   1 ttys003 /usr/bin/python3",
            "  106   1 ttys004 /opt/Some Folder/agy",
            "garbage",
        ])
        sessions = SF.parse_ps(listing)
        self.assertEqual([(item["pid"], item["agent"], item["tty"]) for item in sessions],
                         [(101, "codex", "ttys001"), (104, "claude", "ttys002"), (106, "agy", "ttys004")])

    def test_recent_commands_name_folders_but_remote_and_old_commands_do_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            for name in ("alpha", "beta", "gamma", "delta", "old"):
                (home / name).mkdir()
            now = time.time()
            stamp = lambda ago: time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - ago)) + "Z"
            log = home / "session.jsonl"
            lines = [
                {"timestamp": stamp(86400), "payload": "first line is skipped"},
                {"timestamp": stamp(7 * 3600), "command": "cd ~/old && ls"},
                {"timestamp": stamp(600), "command": "cd ~/alpha && git status"},
                {"timestamp": stamp(300), "arguments": json.dumps({"cmd": "ls", "workdir": str(home / "beta")})},
                {"timestamp": stamp(200), "command": "ssh worker-a 'cd ~/gamma && git status'"},
                {"timestamp": stamp(100), "command": "cd ~/missing && ls"},
            ]
            unquoted_key = '{"timestamp":"%s","input":"exec({cmd:\\"ls\\",workdir:\\"%s\\"})"}' % (stamp(50), home / "delta")
            log.write_text("\n".join([json.dumps(line) for line in lines] + [unquoted_key]) + "\n")
            found = SF.log_folders(str(log), hours=2, now=now, home=str(home))
            self.assertEqual(sorted(found), [str(home / "alpha"), str(home / "beta"), str(home / "delta")])
            self.assertEqual(SF.log_folders(str(log), hours=0, now=now, home=str(home)), {})
            self.assertEqual(SF.log_folders(str(home / "absent.jsonl"), hours=2, now=now, home=str(home)), {})

    def test_a_sessions_own_log_is_found_by_its_identifier_before_any_other_open_log(self):
        session = "01234567-89ab-4cde-8f01-23456789abcd"
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            day = home / ".codex-second" / "sessions" / "2026" / "01" / "09"
            day.mkdir(parents=True)
            own = day / ("rollout-2026-01-09T00-00-00-%s.jsonl" % session)
            other = day / "rollout-2026-01-08T00-00-00-99999999-89ab-4cde-8f01-23456789abcd.jsonl"
            own.write_text("")
            other.write_text("")
            listing = "p100\nn/dev/null\nn%s\n" % other
            with mock.patch.object(SF, "run", lambda argv, **kwargs: listing):
                self.assertEqual(SF.session_logs(100, "codex", "codex resume --no-daemon " + session, str(home)),
                                 (session, [str(own), str(other)]))
                self.assertEqual(SF.session_logs(100, "codex", "codex", str(home)),
                                 ("99999999-89ab-4cde-8f01-23456789abcd", [str(other)]))
            project = home / ".claude" / "projects" / "-work-x"
            project.mkdir(parents=True)
            (project / (session + ".jsonl")).write_text("")
            self.assertEqual(SF.session_logs(100, "claude", "claude --resume " + session, str(home)),
                             (session, [str(project / (session + ".jsonl"))]))
            self.assertEqual(SF.session_logs(100, "agy", "agy", str(home)), (None, []))

    def test_paths_are_written_relative_to_the_home_folder(self):
        home = os.path.expanduser("~")
        self.assertEqual(SF.tilde(os.path.join(home, "work", "x")), "~/work/x")
        self.assertEqual(SF.tilde(home), "~")
        self.assertEqual(SF.tilde("/srv/shared/x"), "/srv/shared/x")
        self.assertIsNone(SF.tilde(None))


class CompareTests(unittest.TestCase):
    def test_behind_comes_from_github_while_the_last_fetch_says_current(self):
        github, canned = github_with({sha("a"): compare_answer(3)})
        result = SF.assess(facts(behind_cached=0), github)
        self.assertEqual((result["state"], result["behind"], result["ahead"]), ("behind", 3, 0))
        self.assertTrue(result["head_on_github"])
        self.assertEqual(result["basis"], "head")
        self.assertEqual(result["missing_total"], 3)

    def test_a_folder_at_main_is_current(self):
        github, _ = github_with({sha("f"): compare_answer(0, commits=[], files=[])})
        result = SF.assess(facts(head=sha("f")), github)
        self.assertEqual((result["state"], result["behind"], result["missing"]), ("current", 0, []))

    def test_head_missing_from_github_is_counted_from_the_merge_base_and_labelled(self):
        github, _ = github_with({sha("b"): compare_answer(5)})
        result = SF.assess(facts(head=sha("c"), merge_base=sha("b"), unpushed=4), github)
        self.assertEqual((result["state"], result["behind"]), ("behind", 5))
        self.assertFalse(result["head_on_github"])
        self.assertEqual((result["basis"], result["basis_sha"]), ("merge-base", sha("b")))
        self.assertIsNone(result["ahead"], "GitHub cannot count commits it does not have")
        self.assertFalse(result["behind_is_upper_bound"])

    def test_without_a_main_ref_the_newest_pushed_ancestor_is_used(self):
        github, _ = github_with({sha("d"): compare_answer(5)})
        result = SF.assess(facts(head=sha("c"), merge_base=None, cached_main=None, pushed_ancestors=[sha("d")]), github)
        self.assertEqual((result["behind"], result["basis"], result["behind_is_upper_bound"]), (5, "pushed-ancestor", False))

    def test_several_pushed_ancestors_give_an_upper_bound(self):
        github, _ = github_with({sha("d"): compare_answer(5), sha("e"): compare_answer(2)})
        result = SF.assess(facts(head=sha("c"), merge_base=None, pushed_ancestors=[sha("d"), sha("e")]), github)
        self.assertEqual((result["behind"], result["basis_sha"], result["behind_is_upper_bound"]), (2, sha("e"), True))

    def test_head_missing_and_no_usable_ancestor_is_unknown(self):
        github, _ = github_with({})
        result = SF.assess(facts(head=sha("c"), merge_base=None, pushed_ancestors=[]), github)
        self.assertEqual((result["state"], result["behind"], result["reason"]), ("unknown", None, "head_not_on_github"))

    def test_a_commit_github_has_but_cannot_relate_to_main_is_unrelated_history(self):
        github, canned = github_with({})
        canned.answers["repos/%s/commits/%s" % (SLUG, sha("c"))] = {"sha": sha("c")}
        result = SF.assess(facts(head=sha("c"), merge_base=None), github)
        self.assertEqual((result["state"], result["behind"], result["reason"]), ("unknown", None, "no_common_history_with_main"))
        self.assertTrue(result["head_on_github"])

    def test_a_pushed_ancestor_unrelated_to_main_is_unrelated_history_too(self):
        github, canned = github_with({})
        canned.answers["repos/%s/commits/%s" % (SLUG, sha("d"))] = {"sha": sha("d")}
        result = SF.assess(facts(head=sha("c"), merge_base=None, unpushed=7, pushed_ancestors=[sha("d")]), github)
        self.assertEqual((result["state"], result["reason"]), ("unknown", "no_common_history_with_main"))
        self.assertFalse(result["head_on_github"])
        text = SF.render(SF.build_report([{"key": "a", "label": "A", "collection": collection(
            [facts(head=sha("c"), merge_base=None, unpushed=7, pushed_ancestors=[sha("d")])])}], github))
        self.assertIn("shares no history with main", text)

    def test_a_github_failure_is_unknown_never_zero(self):
        canned = CannedGitHub({"repos/%s" % SLUG: SF.ApiError("github_refused_or_rate_limited")})
        result = SF.assess(facts(), SF.GitHub(call=canned))
        self.assertEqual((result["state"], result["behind"]), ("unknown", None))
        self.assertEqual(result["reason"], "github_refused_or_rate_limited")
        report = SF.build_report([{"key": "a", "label": "A", "collection": collection([facts()])}], SF.GitHub(call=canned))
        self.assertIn("| ? |", SF.render(report))
        self.assertEqual(report["summary"]["unknown"], 1)

    def test_a_folder_without_a_github_origin_or_a_commit_is_unknown(self):
        github, canned = github_with({})
        self.assertEqual(SF.assess(facts(repo=None), github)["reason"], "no_github_origin")
        self.assertEqual(SF.assess(facts(head=None), github)["reason"], "no_commit")
        self.assertEqual(canned.paths, [])

    def test_missing_commits_are_listed_newest_first_and_capped(self):
        github, _ = github_with({sha("a"): compare_answer(5)})
        result = SF.assess(facts(), github, max_commits=3)
        self.assertEqual([item["subject"] for item in result["missing"]], ["Commit 5", "Commit 4", "Commit 3"])
        self.assertEqual(result["missing_total"], 5)

    def test_a_long_gap_reads_the_last_page_for_the_newest_commits(self):
        github, canned = github_with({sha("a"): compare_answer(230)})
        last = "repos/%s/compare/%s...%s?per_page=100&page=3" % (SLUG, sha("a"), sha("f"))
        canned.answers[last] = compare_answer(230, commits=[
            {"sha": "%040x" % (index + 201), "date": "2026-01-09T00:00:00Z", "subject": "Commit %d" % (index + 201)}
            for index in range(30)], files=[])
        result = SF.assess(facts(), github, max_commits=2)
        self.assertEqual([item["subject"] for item in result["missing"]], ["Commit 230", "Commit 229"])
        self.assertEqual(result["behind"], 230)
        self.assertIn(last, canned.paths)

    def test_changed_files_are_grouped_by_top_folder_and_a_full_page_is_flagged(self):
        files = ["data/a.yaml", "data/b.yaml", "pages/x.html", "README.md"]
        github, _ = github_with({sha("a"): compare_answer(1, files=files)})
        summary = SF.assess(facts(), github)["files"]
        self.assertEqual((summary["count"], summary["truncated"]), (4, False))
        self.assertEqual(summary["directories"], [["data/", 2], ["(top level)", 1], ["pages/", 1]])
        github, _ = github_with({sha("a"): compare_answer(1, files=["data/%d.yaml" % index for index in range(300)])})
        self.assertTrue(SF.assess(facts(), github)["files"]["truncated"])

    def test_folders_at_the_same_commit_are_compared_once(self):
        github, canned = github_with({sha("a"): compare_answer(3)})
        hosts = [{"key": "a", "label": "A", "collection": collection([facts(), facts(path="~/work/second")])},
                 {"key": "b", "label": "B", "collection": collection([facts(path="~/work/third")])}]
        report = SF.build_report(hosts, github)
        self.assertEqual(sum("/compare/" in path for path in canned.paths), 1)
        self.assertEqual(report["summary"]["behind"], 3)

    def test_values_from_a_host_are_checked_before_they_reach_github(self):
        for bad in (facts(repo="example-org/SampleMech/../../users"), facts(repo="a b/c"), facts(head="HEAD"),
                    facts(merge_base="--upload-pack=x"), facts(pushed_ancestors=["zz"]), facts(unpushed=-1),
                    facts(unpushed="3"), facts(path=5)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                SF.validate_collection(collection([bad]))
        for bad in ({}, {"schema_version": 2, "sessions": [], "folders": []}, {"schema_version": 1, "sessions": {}, "folders": []}):
            with self.assertRaises(ValueError):
                SF.validate_collection(bad)
        SF.validate_collection(collection([facts()]))

    def test_repositories_outside_the_pattern_are_counted_as_skipped(self):
        github, canned = github_with({sha("a"): compare_answer(0, commits=[], files=[])})
        hosts = [{"key": "a", "label": "A", "collection": collection([facts(), facts(path="~/work/other", repo="other-org/Tool")])}]
        report = SF.build_report(hosts, github, repo_pattern="^example-org/")
        self.assertEqual(report["summary"]["skipped"], 1)
        self.assertEqual([folder["repo"] for folder in report["hosts"][0]["folders"]], [SLUG])
        self.assertFalse(any("other-org" in path for path in canned.paths))


def collection(folders, sessions=None):
    if sessions is None:
        sessions = [{"agent": "codex", "pid": 100 + index, "tty": "ttys%03d" % index, "session": "abcd%04d" % index,
                     "cwd": folder["path"], "folders": [{"path": folder["path"], "source": "cwd"}], "notes": []}
                    for index, folder in enumerate(folders)]
    return {"schema_version": 1, "observed_at": "2026-01-09T00:00:00Z", "sessions": sessions, "folders": folders, "errors": []}


class RenderTests(unittest.TestCase):
    def report(self, folder=None, sessions=None, compares=None, extra_hosts=()):
        github, _ = github_with(compares if compares is not None else {sha("a"): compare_answer(3)})
        hosts = [{"key": "laptop-a", "label": "Laptop A", "collection": collection([folder or facts()], sessions)}]
        return SF.build_report(hosts + list(extra_hosts), github)

    def test_table_row_shows_behind_ahead_unpushed_uncommitted_and_the_folders_own_view(self):
        text = SF.render(self.report(facts(unpushed=2, uncommitted_tracked=4, untracked=None, last_fetch_age_seconds=3 * 86400)))
        row = next(line for line in text.splitlines() if line.startswith("| codex"))
        cells = [cell.strip() for cell in row.strip("|").split("|")]
        self.assertEqual(cells[1:6], ["`~/work/SampleMech`", SLUG, "`main`", "`aaaaaaaaa`", "3"])
        self.assertEqual(cells[6:9], ["0", "2", "4 tracked, ? untracked"])
        self.assertIn("behind 0", cells[9])
        self.assertIn("3 d ago", cells[9])

    def test_what_main_has_lists_the_missing_commits_and_changed_folders(self):
        text = SF.render(self.report())
        section = text.split("## What main has that these folders lack", 1)[1]
        self.assertIn(SLUG, section)
        self.assertIn("Commit 3", section)
        self.assertIn("data/", section)
        self.assertLess(section.index("Commit 3"), section.index("Commit 1"))

    def test_two_spellings_of_one_repository_share_a_section(self):
        lower = SLUG.lower()
        github, canned = github_with({sha("a"): compare_answer(3)})
        for key in list(canned.answers):
            canned.answers[key.replace(SLUG, lower)] = canned.answers[key]
        canned.answers["repos/%s" % SLUG] = canned.answers["repos/%s" % lower] = {"default_branch": "main", "full_name": SLUG}
        hosts = [{"key": "a", "label": "A", "collection": collection([facts()])},
                 {"key": "b", "label": "B", "collection": collection([facts(repo=lower, path="~/work/elsewhere")])}]
        text = SF.render(SF.build_report(hosts, github))
        section = text.split("## What main has that these folders lack", 1)[1]
        self.assertEqual(section.count("### "), 1)
        self.assertIn("### " + SLUG, section)
        self.assertIn("`~/work/elsewhere`", section)

    def test_summary_counts_sessions_folders_and_states(self):
        report = self.report()
        self.assertEqual({key: report["summary"][key] for key in ("sessions", "folders", "current", "behind", "unknown")},
                         {"sessions": 1, "folders": 1, "current": 0, "behind": 1, "unknown": 0})
        self.assertIn("1 behind", SF.render(report))

    def test_a_host_that_was_not_reached_is_never_shown_as_having_no_sessions(self):
        report = self.report(extra_hosts=[{"key": "laptop-b", "label": "Laptop B", "error": "ssh_probe_timed_out"}])
        text = SF.render(report)
        self.assertIn("not reached", text)
        self.assertIn("ssh_probe_timed_out", text)
        self.assertEqual(report["summary"]["hosts_not_reached"], 1)
        self.assertNotIn("Laptop B: 0 sessions", text)

    def test_commit_subjects_cannot_break_the_table_or_notify_anyone(self):
        subject = "Thanks %ssomeone | `x` <b> [link](http://example.invalid)" % AT
        answer = compare_answer(1, commits=[{"sha": sha("9"), "date": "2026-01-02T00:00:00Z", "subject": subject}])
        text = SF.render(self.report(compares={sha("a"): answer}))
        line = next(line for line in text.splitlines() if "Thanks" in line)
        self.assertNotIn(AT, line)
        self.assertNotIn("<b>", line)
        self.assertNotIn("[link](", line)

    def test_a_session_outside_any_git_folder_is_still_listed(self):
        sessions = [{"agent": "claude", "pid": 7, "tty": "ttys009", "session": "feedc0de", "cwd": "~", "folders": [], "notes": []},
                    {"agent": "codex", "pid": 8, "tty": "ttys010", "session": "", "cwd": "~/work/SampleMech",
                     "folders": [{"path": "~/work/SampleMech", "source": "cwd"}], "notes": []}]
        text = SF.render(self.report(sessions=sessions))
        self.assertIn("claude ttys009 feedc0de", text)
        self.assertIn("not in a Git folder", text)
        self.assertFalse(any(line.startswith("| claude ttys009") for line in text.splitlines()),
                         "a session with no folder has nothing to put in the table")

    def test_paths_and_branches_are_shown_as_written_without_escape_characters(self):
        text = SF.render(self.report(facts(path="~/work/sys_maint/a_b", branch="fix/snake_case|x")))
        row = next(line for line in text.splitlines() if line.startswith("| codex"))
        self.assertIn("`~/work/sys_maint/a_b`", row)
        self.assertIn("`fix/snake_case\\|x`", row)
        self.assertEqual(len(row.replace("\\|", "").strip("|").split("|")), 10)

    def test_a_folder_known_only_from_recent_commands_is_marked(self):
        sessions = [{"agent": "codex", "pid": 8, "tty": "ttys010", "session": "abcd0000", "cwd": "~",
                     "folders": [{"path": "~/work/SampleMech", "source": "log"}], "notes": []}]
        row = next(line for line in SF.render(self.report(sessions=sessions)).splitlines() if line.startswith("| codex"))
        self.assertIn("recent command", row)

    def test_head_missing_from_github_is_explained_in_the_row(self):
        folder = facts(head=sha("c"), merge_base=sha("b"), unpushed=4)
        text = SF.render(self.report(folder, compares={sha("b"): compare_answer(5)}))
        row = next(line for line in text.splitlines() if line.startswith("| codex"))
        self.assertIn("5", row)
        self.assertIn("not on GitHub", row)


class CommandLineTests(unittest.TestCase):
    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = SF.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_offline_example_renders_without_starting_any_program(self):
        def refuse(*args, **kwargs):
            raise AssertionError("no program may run in snapshot mode")

        with mock.patch.object(SF.subprocess, "run", refuse):
            code, out, _ = self.run_main("--snapshot", str(EXAMPLES / "session-freshness-snapshot.json"),
                                         "--github-fixture", str(EXAMPLES / "session-freshness-github.json"))
        self.assertEqual(code, 2, "the example includes a host that was not reached")
        self.assertIn("## What main has that these folders lack", out)
        self.assertIn("example-org/SampleMech", out)
        self.assertIn("not reached", out)

    def test_json_output_carries_the_schema_version_and_every_folder(self):
        code, out, _ = self.run_main("--snapshot", str(EXAMPLES / "session-freshness-snapshot.json"),
                                     "--github-fixture", str(EXAMPLES / "session-freshness-github.json"), "--json")
        data = json.loads(out)
        self.assertEqual(data["schema_version"], 1)
        self.assertGreaterEqual(data["summary"]["folders"], 3)
        self.assertTrue(all("assessment" in folder for host in data["hosts"] for folder in host.get("folders", [])))

    def test_examples_hold_no_home_path_host_name_or_address(self):
        for name in ("session-freshness-snapshot.json", "session-freshness-github.json"):
            text = (EXAMPLES / name).read_text()
            self.assertNotIn(AT, text)
            self.assertNotIn("/" + "Users/", text)
            self.assertNotIn(".local", text)
            json.loads(text)

    def test_collect_mode_prints_one_json_document_for_named_folders(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, isolated_env()):
            folder = Path(tmp).resolve() / "repo"
            git(tmp, "init", "-q", "--initial-branch=main", str(folder))
            commit(folder, "x.txt", "x\n", "Only commit")
            code, out, _ = self.run_main("--collect", "--only-folders", "--folder", str(folder))
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual((data["schema_version"], data["sessions"], len(data["folders"])), (1, [], 1))
        SF.validate_collection(data)

    def test_an_ssh_host_receives_the_collector_on_standard_input(self):
        calls = []

        class FakeFleetStatus:
            @staticmethod
            def run_ssh_command(host, command, input_bytes=None, timeout=60):
                calls.append((host, command, input_bytes, timeout))
                return json.dumps(collection([facts()])).encode(), "ssh", host["host"], None

        host = {"host": "worker-a.example.invalid", "python": "/usr/bin/python3"}
        result = SF.collect_host("laptop-a", host, FakeFleetStatus, folders=["~/work/extra"], log_hours=2)
        self.assertEqual(result["collection"]["folders"][0]["repo"], SLUG)
        _, command, payload, _ = calls[0]
        self.assertTrue(command.startswith("/usr/bin/python3 -B - --collect"))
        self.assertIn("--folder '~/work/extra'", command)
        self.assertEqual(payload, SCRIPT.read_bytes())

    def test_a_failed_or_malformed_host_answer_becomes_a_not_reached_host(self):
        class Failing:
            @staticmethod
            def run_ssh_command(host, command, input_bytes=None, timeout=60):
                raise RuntimeError("ssh_probe_timed_out")

        class Garbled:
            @staticmethod
            def run_ssh_command(host, command, input_bytes=None, timeout=60):
                return b"not json", "ssh", "x", None

        host = {"host": "worker-a.example.invalid"}
        self.assertEqual(SF.collect_host("a", host, Failing)["error"], "ssh_probe_timed_out")
        self.assertEqual(SF.collect_host("a", host, Garbled)["error"], "collection_invalid")

    def test_folder_arguments_must_name_a_configured_host_and_a_plain_path(self):
        self.assertEqual(SF.parse_folder_arguments(["a=~/work/x", "a=/srv/y", "b=~/z"], {"a", "b"}),
                         {"a": ["~/work/x", "/srv/y"], "b": ["~/z"]})
        for bad in (["c=~/x"], ["no-equals"], ["a="], ["a=relative/path"], ["a=~/x\n"], ["a=-oProxyCommand"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                SF.parse_folder_arguments(bad, {"a", "b"})


if __name__ == "__main__":
    unittest.main()
