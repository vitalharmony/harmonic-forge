"""harmonic-forge#650 -- gh_scan_patterns classification, budget cache,
lock-contention behavior, and the one-shot override.
"""
import json
import os
import shlex
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import gh_scan_patterns as gsp  # noqa: E402


class ScanReason(unittest.TestCase):
    def test_issue_list_is_a_scan(self):
        self.assertIsNotNone(gsp.scan_reason(["issue", "list"]))

    def test_pr_list_is_a_scan(self):
        self.assertIsNotNone(gsp.scan_reason(["pr", "list"]))
        self.assertIsNotNone(gsp.scan_reason(["pr", "list", "--repo", "o/r", "--state", "all"]))

    def test_pr_list_for_one_head_is_not_a_scan(self):
        # harmonic-forge#954: l1-post's open-PR check for its own branch.
        self.assertIsNone(gsp.scan_reason(["pr", "list", "--repo", "o/r", "--head", "b", "--base", "main"]))
        self.assertIsNone(gsp.scan_reason(["pr", "list", "--head=b"]))

    def test_an_empty_or_borrowed_head_is_still_a_scan(self):
        # Preclose pass 1: an empty value is gh's no-filter default, and a
        # --head that is another flag's value filters nothing.
        for argv in (["pr", "list", "--head="], ["pr", "list", "--head", ""],
                     ["pr", "list", "--search", "--head", "--limit", "1000"],
                     ["pr", "list", "-S", "--head"],
                     ["pr", "list", "--head", "b", "--head", ""],
                     ["pr", "list", "--head=b", "--head="]):
            with self.subTest(argv=argv):
                self.assertIsNotNone(gsp.scan_reason(argv))

    def test_search_subcommand_is_a_scan(self):
        self.assertIsNotNone(gsp.scan_reason(["search", "issues", "foo"]))

    def test_project_item_list_is_a_scan(self):
        self.assertIsNotNone(gsp.scan_reason(["project", "item-list", "1", "--owner", "x"]))

    def test_api_issues_list_with_paginate_is_a_scan(self):
        self.assertIsNotNone(gsp.scan_reason(["api", "repos/o/r/issues", "--paginate"]))

    def test_api_issues_list_with_query_string_is_a_scan(self):
        self.assertIsNotNone(gsp.scan_reason(["api", "repos/o/r/issues?state=open"]))

    def test_api_pulls_list_is_a_scan(self):
        self.assertIsNotNone(gsp.scan_reason(["api", "repos/o/r/pulls"]))

    def test_api_repo_wide_comments_list_is_a_scan(self):
        self.assertIsNotNone(gsp.scan_reason(["api", "repos/o/r/issues/comments"]))

    def test_api_search_path_is_a_scan(self):
        self.assertIsNotNone(gsp.scan_reason(["api", "search/issues"]))

    def test_graphql_search_query_separate_token_is_a_scan(self):
        self.assertIsNotNone(
            gsp.scan_reason(["api", "graphql", "-f", 'query={search(query:"x"){nodes{id}}}'])
        )

    def test_graphql_search_query_glued_token_is_a_scan(self):
        self.assertIsNotNone(
            gsp.scan_reason(["api", "graphql", '-fquery={search(query:"x"){nodes{id}}}'])
        )

    def test_single_issue_read_is_not_a_scan(self):
        self.assertIsNone(gsp.scan_reason(["api", "repos/o/r/issues/123"]))

    def test_an_unpaginated_issue_thread_read_is_refused(self):
        """harmonic-forge#1469 AC3: the first page alone (30) reads the rest of
        the thread as absent (hrse#289)."""
        for argv in (["api", "repos/o/r/issues/123/comments"],
                     ["api", "/repos/o/r/issues/123/comments"],
                     ["api", "repos/o/r/issues/123/comments?since=2026-01-01T00:00:00Z"],
                     ["api", "-XGET", "repos/o/r/issues/123/comments", "-f", "since=x"]):
            with self.subTest(argv=argv):
                reason = gsp.scan_reason(argv)
                self.assertIsNotNone(reason)
                self.assertIn("hrse#289", reason)

    def test_a_paginated_or_explicit_page_thread_read_passes(self):
        for argv in (["api", "repos/o/r/issues/123/comments", "--paginate"],
                     ["api", "--paginate", "repos/o/r/issues/123/comments"],
                     ["api", "repos/o/r/issues/123/comments?per_page=100"],
                     ["api", "repos/o/r/issues/123/comments?since=x&page=2"],
                     ["api", "-XGET", "repos/o/r/issues/123/comments", "-F", "per_page=100"],
                     ["api", "-XGET", "repos/o/r/issues/123/comments", "-fpage=2"],
                     ["api", "repos/o/r/issues/comments/987"],
                     ["api", "repos/o/r/issues/123/comments", "-X", "POST", "-f", "body=hi"],
                     ["api", "repos/o/r/issues/123/comments", "-f", "body=hi"]):
            with self.subTest(argv=argv):
                self.assertIsNone(gsp.scan_reason(argv))

    def test_project_item_add_is_not_a_scan(self):
        self.assertIsNone(gsp.scan_reason(["project", "item-add", "1"]))

    def test_graphql_without_search_is_not_a_scan(self):
        self.assertIsNone(gsp.scan_reason(["api", "graphql", "-f", "query={viewer{login}}"]))

    def test_unrelated_commands_are_not_scans(self):
        for argv in ([], ["auth", "status"], ["--version"], ["pr", "view", "5"]):
            with self.subTest(argv=argv):
                self.assertIsNone(gsp.scan_reason(argv))


def headers(remaining: int, resource: str = "core", reset: float | None = None) -> str:
    return (f"HTTP/2.0 200 OK\r\nX-Ratelimit-Limit: 5000\r\nX-Ratelimit-Remaining: {remaining}\r\n"
            f"X-Ratelimit-Reset: {int(reset or time.time() + 1800)}\r\n"
            f"X-Ratelimit-Resource: {resource}\r\n\r\n")


class Budget(unittest.TestCase):
    """harmonic-forge#2164: both figures come from the account's record, or one header read."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"HOME": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        for name in ("GH_CONFIG_DIR", "GH_ACCT_HOME", "LANE", "GH_TOKEN", "GITHUB_TOKEN"):
            os.environ.pop(name, None)
        os.environ["GH_CONFIG_DIR"] = "/any/vitalharmony"
        self.calls = []

    def served(self, stdout, returncode=0):
        def run(argv, **_kwargs):
            self.calls.append(argv)
            return mock.Mock(stdout=stdout(argv) if callable(stdout) else stdout, returncode=returncode)
        return mock.patch.object(gsp.subprocess, "run", side_effect=run)

    def age(self, seconds):
        path = gsp.gh_budget.record_path("vitalharmony")
        data = json.loads(path.read_text())
        for figure in data.values():
            figure["seen_at"] -= seconds
        path.write_text(json.dumps(data))

    def test_403_response_still_parses_headers(self):
        """A 403 rate-limit response still carries the X-Ratelimit-* headers
        in `gh api -i`'s stdout, regardless of exit code."""
        with self.served(headers(0).replace("200 OK", "403 Forbidden") + '{"message": "rate limited"}', 1):
            self.assertEqual(gsp.budget()[0], 0)

    def test_the_figure_is_the_header_not_the_endpoint(self):
        def reply(argv):
            return '{"resources": {"core": {"remaining": 4975}}}' if "rate_limit" in argv else headers(1862) + "{}"
        with self.served(reply):
            self.assertEqual(gsp.budget()[0], 1862)
        self.assertFalse([argv for argv in self.calls if "rate_limit" in argv])

    def test_a_fresh_figure_costs_no_read(self):
        for resource, ask in (("core", gsp.budget), ("graphql", gsp.graphql_budget)):
            with self.subTest(resource):
                gsp.gh_budget.note("vitalharmony-lane2", headers(4000, resource))
                with self.served("unused"):
                    self.assertEqual(ask()[0], 4000)
        self.assertEqual(self.calls, [])

    def test_a_figure_over_a_minute_old_is_read_again_and_noted(self):
        gsp.gh_budget.note("vitalharmony", headers(500))
        self.age(61)
        with self.served(headers(4000)):
            self.assertEqual([gsp.budget()[0], gsp.budget()[0]], [4000, 4000])
        self.assertEqual(len(self.calls), 1)

    def test_a_caller_that_waited_reads_what_the_first_one_noted(self):
        """The record is read again under the lock."""
        real_flock = gsp.fcntl.flock

        def noted_meanwhile(fd, how):
            real_flock(fd, how)
            if not isinstance(fd, int):
                return  # gh_budget's own write lock
            gsp.gh_budget.note("vitalharmony", headers(999))
        with mock.patch.object(gsp.fcntl, "flock", side_effect=noted_meanwhile), self.served("unused"):
            self.assertEqual(gsp.budget()[0], 999)
        self.assertEqual(self.calls, [])

    def test_a_live_answer_that_is_not_current_is_unknown(self):
        for name, text in (("a passed reset", headers(0, reset=time.time() - 5)),
                           ("the other budget", headers(7, "graphql"))):
            with self.subTest(name), self.served(text):
                self.assertIsNone(gsp._fetch_budget_live())

    def test_a_fresh_graphql_reading_is_never_the_record(self):
        gsp.gh_budget.note("vitalharmony", headers(4800, "graphql"))
        with self.served(headers(3000, "graphql")):
            self.assertEqual(gsp.graphql_budget()[0], 4800)
            self.assertEqual(gsp.graphql_budget(fresh=True)[0], 3000)

    def test_unreadable_headers_are_unknown(self):
        with self.served("garbage", 1):
            self.assertIsNone(gsp.budget())
            self.assertIsNone(gsp.graphql_budget())

    def test_a_record_that_cannot_be_written_still_answers(self):
        (Path(os.environ["HOME"]) / ".claude").write_text("a file, not a folder")
        with self.served(headers(4000)):
            self.assertEqual(gsp.budget()[0], 4000)


class Override(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._patch = mock.patch.object(
            gsp, "_OVERRIDE_FILE", Path(self._tmpdir.name) / "gh_scan_override")
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self._tmpdir.cleanup()

    def test_absent_override_is_false(self):
        self.assertFalse(gsp.consume_override())

    def test_fresh_override_consumed_exactly_once(self):
        gsp._OVERRIDE_FILE.write_text("")
        self.assertTrue(gsp.consume_override())
        self.assertFalse(gsp._OVERRIDE_FILE.exists())
        self.assertFalse(gsp.consume_override())

    def test_stale_override_is_deleted_and_treated_as_absent(self):
        gsp._OVERRIDE_FILE.write_text("")
        old_time = time.time() - gsp._OVERRIDE_MAX_AGE_SECONDS - 60
        os.utime(gsp._OVERRIDE_FILE, (old_time, old_time))
        self.assertFalse(gsp.consume_override())
        self.assertFalse(gsp._OVERRIDE_FILE.exists())

    def test_a_directory_at_the_override_path_is_never_a_valid_grant(self):
        """harmonic-forge#650 preclose-check: `mkdir -p` on the override
        path used to pass `stat()`, fail silently on `unlink()`, and still
        return True -- an agent could self-grant with `mkdir` alone."""
        gsp._OVERRIDE_FILE.mkdir()
        self.assertFalse(gsp.override_present())
        self.assertFalse(gsp.consume_override())
        self.assertTrue(gsp._OVERRIDE_FILE.is_dir())  # left untouched, not deleted
        gsp._OVERRIDE_FILE.rmdir()

    def test_one_touch_grants_exactly_one_scan_under_concurrent_callers(self):
        """harmonic-forge#650 preclose-check: two racing callers both
        observing the file as fresh before either deleted it used to grant
        both. The lock must make exactly one caller win."""
        import threading

        gsp._OVERRIDE_FILE.write_text("")
        results: list[bool] = []
        lock = threading.Lock()

        def worker() -> None:
            got = gsp.consume_override()
            with lock:
                results.append(got)

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(results), 1)

    def test_override_present_does_not_consume(self):
        """The hook only peeks; only the shim's `consume_override()` may
        delete the grant (harmonic-forge#650 preclose-check: both layers
        consuming meant a typed scan was refused even with a fresh
        override, because the hook had already deleted it)."""
        gsp._OVERRIDE_FILE.write_text("")
        self.assertTrue(gsp.override_present())
        self.assertTrue(gsp._OVERRIDE_FILE.exists())
        self.assertTrue(gsp.override_present())  # repeatable, still not consumed
        self.assertTrue(gsp.consume_override())
        self.assertFalse(gsp._OVERRIDE_FILE.exists())


class ValueTakingFlags(unittest.TestCase):
    """harmonic-forge#650 preclose-check: a flag with a value placed before
    the endpoint/subcommand used to hide the scan from classification
    entirely, because the value token (e.g. "GET") was read as if it were
    the endpoint or subcommand."""

    def test_dash_x_get_before_endpoint_is_still_a_scan(self):
        self.assertIsNotNone(gsp.scan_reason(["api", "-X", "GET", "repos/o/r/issues", "--paginate"]))

    def test_glued_dash_x_get_is_still_a_scan(self):
        self.assertIsNotNone(gsp.scan_reason(["api", "-XGET", "repos/o/r/issues"]))

    def test_long_method_equals_form_is_still_a_scan(self):
        self.assertIsNotNone(gsp.scan_reason(["api", "--method=GET", "search/issues"]))

    def test_header_flag_before_endpoint_is_still_a_scan(self):
        self.assertIsNotNone(
            gsp.scan_reason(["api", "-H", "Accept: application/vnd.github+json", "repos/o/r/issues"])
        )

    def test_repo_flag_before_subcommand_is_still_a_scan(self):
        self.assertIsNotNone(gsp.scan_reason(["issue", "-R", "vitalharmony/hrse", "list"]))

    def test_method_flag_before_endpoint_reaches_the_real_path(self):
        # Regression guard for the parser itself, independent of scan
        # classification: the endpoint must be recovered correctly even
        # when method flags precede it, or *no* classification (scan or
        # not) can ever be trusted.
        method, positional = gsp._split_argv(["api", "-X", "GET", "repos/o/r/issues"])
        self.assertEqual(method, "GET")
        self.assertEqual(positional, ["api", "repos/o/r/issues"])


class WriteMethodsAreNeverScans(unittest.TestCase):
    """harmonic-forge#650 preclose-check: `gh api repos/o/r/issues -X POST`
    (creating an issue -- `mise run gh-new-issue`'s own shape) used to match
    the same collection-path pattern as a GET list scan and be refused."""

    def test_post_create_against_a_collection_path_is_not_a_scan(self):
        self.assertIsNone(gsp.scan_reason(["api", "repos/o/r/issues", "-X", "POST", "-f", "title=x"]))

    def test_implicit_post_via_field_flag_is_not_a_scan(self):
        self.assertIsNone(gsp.scan_reason(["api", "repos/o/r/issues", "-f", "title=x"]))

    def test_post_to_pulls_collection_is_not_a_scan(self):
        self.assertIsNone(gsp.scan_reason(["api", "repos/o/r/pulls", "-X", "POST", "-f", "head=x"]))

    def test_get_to_the_same_collection_path_is_still_a_scan(self):
        self.assertIsNotNone(gsp.scan_reason(["api", "repos/o/r/issues"]))


class GhBasenameNormalization(unittest.TestCase):
    """harmonic-forge#650 preclose-check: calling `gh` by absolute path
    used to skip the hook's `stripped[0] == "gh"` exact-string check."""

    def test_bare_gh_is_recognized(self):
        self.assertTrue(gsp.is_gh_invocation("gh"))

    def test_absolute_path_gh_is_recognized(self):
        self.assertTrue(gsp.is_gh_invocation("/usr/bin/gh"))

    def test_relative_path_gh_is_recognized(self):
        self.assertTrue(gsp.is_gh_invocation("./gh"))

    def test_non_gh_binary_is_not_recognized(self):
        self.assertFalse(gsp.is_gh_invocation("ghost"))
        self.assertFalse(gsp.is_gh_invocation("/usr/bin/curl"))



class BudgetProbeWithholdsProjectsToken(unittest.TestCase):
    """harmonic-forge#1463 AC3: the budget probe never inherits the projects token."""

    def _probe_seen(self, probe) -> dict:
        from unittest import mock  # noqa: PLC0415
        with tempfile.TemporaryDirectory() as tmp:
            slot = Path(tmp) / "vitalharmony-projects"
            slot.mkdir()
            (slot / "token").write_text("projtok\n")
            env = {"HOME": tmp, "GH_ACCT_HOME": tmp, "GH_TOKEN": "projtok", "GITHUB_TOKEN": "projtok", "PATH": os.environ.get("PATH", "")}
            seen = {}

            def fake_run(argv, **kwargs):
                seen.update(kwargs.get("env") or {})
                raise OSError("stop")
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(gsp.subprocess, "run", side_effect=fake_run):
                probe()
            return seen

    def test_probe_env_drops_the_projects_token(self):
        seen = self._probe_seen(gsp._fetch_budget_live)
        self.assertNotIn("GH_TOKEN", seen)
        self.assertNotIn("GITHUB_TOKEN", seen)
        self.assertIn("PATH", seen)

    def test_graphql_probe_drops_the_projects_token(self):
        """Sticky-wicket PATCH, preclose pass 2: the second probe is covered too."""
        seen = self._probe_seen(gsp.graphql_budget)
        self.assertNotIn("GH_TOKEN", seen)
        self.assertNotIn("GITHUB_TOKEN", seen)
        self.assertIn("PATH", seen)


class ProbeNeverRunsOnTheKeyring(unittest.TestCase):
    """harmonic-forge#1466: in a lane with no lane token, neither probe runs gh."""

    def test_no_lane_token_means_no_gh_call(self):
        from unittest import mock  # noqa: PLC0415
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "vitalharmony-lane1").mkdir()  # no token file
            env = {"HOME": tmp, "LANE": "1", "GH_ACCT_HOME": tmp, "GH_CONFIG_DIR": str(Path(tmp) / "vitalharmony-lane1"),
                   "PATH": os.environ.get("PATH", "")}
            ran = []
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(gsp.subprocess, "run", side_effect=lambda *a, **k: ran.append(a)):
                self.assertIsNone(gsp._fetch_budget_live())
                self.assertIsNone(gsp.graphql_budget())
            self.assertEqual(ran, [])

    def test_import_failure_in_a_lane_means_no_gh_call(self):
        from unittest import mock  # noqa: PLC0415
        import builtins  # noqa: PLC0415
        real_import = builtins.__import__

        def no_helper(name, *a, **k):
            if name == "projects_token":
                raise ImportError("simulated")
            return real_import(name, *a, **k)
        with mock.patch.dict(os.environ, {"LANE": "1"}), mock.patch.object(builtins, "__import__", no_helper):
            self.assertIsNone(gsp._probe_env())


class ProbeUnreadableTokenIsUnknown(unittest.TestCase):
    """harmonic-forge#1466 preclose pass 1: a malformed token file outside a lane
    is an unknown budget, never an exception."""

    def test_malformed_projects_token_file(self):
        from unittest import mock  # noqa: PLC0415
        with tempfile.TemporaryDirectory() as tmp:
            slot = Path(tmp) / "vitalharmony-projects"
            slot.mkdir()
            (slot / "token").write_bytes(b"\xff\xfe\x00bad")
            env = {"HOME": tmp, "GH_ACCT_HOME": tmp, "GH_TOKEN": "x", "PATH": os.environ.get("PATH", "")}
            ran = []

            def record(*a, **k):
                ran.append(a)
                raise OSError("stop")
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(gsp.subprocess, "run", side_effect=record):
                self.assertIsNone(gsp._fetch_budget_live())
                self.assertIsNone(gsp.graphql_budget())
            self.assertEqual(ran, [], "an undecodable projects token file outside a lane must not run gh")


class BudgetsSpent(unittest.TestCase):
    """harmonic-forge#2165: which budget a command spends, in every form it has."""
    REST, GRAPHQL = frozenset({"core"}), frozenset({"graphql"})

    def _all(self, expected, *commands):
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual(gsp.budgets_spent(command.split()), expected)

    def test_rest_only(self):
        self._all(self.REST, "run list -R o/r", "workflow list", "secret list", "variable list", "cache list", "ssh-key list",
                  "api repos/o/r/issues/1", "api -X PATCH repos/o/r/issues/1 -f state=x",
                  "api repos/o/graphql/issues/1")

    def test_graphql_only(self):
        self._all(self.GRAPHQL, "issue view 5", "issue -R o/r close 5", "issue comment 5 --body-file f",
                  "pr view 5", "pr checks 5 --watch", "project view 3", "project item-add 3", "release list",
                  "api graphql -f query=q", "api -f query=q /graphql",
                  "api https://api.github.com/graphql")

    def test_a_mixed_or_unnamed_command_needs_both(self):
        self._all(self.REST | self.GRAPHQL, "pr merge 5 --squash", "pr diff 5", "pr create --title t",
                  "release view v1", "run view 5", "run watch 5", "workflow run ci.yml", "workflow view ci.yml",
                  "secret set S", "variable set V", "repo view o/r", "issue develop 5", "my-extension run", "search issues x", "")

    def test_only_a_read_of_the_budget_is_a_budget_read(self):
        for command, expected in (("api rate_limit", True), ("api -i /rate_limit", True),
                                  ("api -i repos/vitalharmony/harmonic-forge", True),
                                  ("api repos/vitalharmony/harmonic-forge", False),
                                  ("api -i repos/o/r/issues/1", False), ("api graphql -f query=q", False),
                                  ("issue view rate_limit", False), ("api repos/o/r/rate_limit", False), ("", False)):
            with self.subTest(command=command):
                self.assertEqual(gsp.is_budget_read(command.split()), expected)

    def test_only_the_two_exact_probes_and_rate_limit_are_budget_reads(self):
        rest, graphql = ["api", "-i", "repos/vitalharmony/harmonic-forge"], ["api", "-i", "graphql", "-f"]
        readme = (Path(gsp.__file__).parent / "README.md").read_text()
        for command in ("gh api -i repos/vitalharmony/harmonic-forge",
                        "gh api -i graphql -f 'query={rateLimit{remaining resetAt}}'"):
            with self.subTest(command=command):
                self.assertIn(f"`{command}`", readme)
                self.assertTrue(gsp.is_budget_read(shlex.split(command)[1:]))
        for argv in ([*rest, "-X", "PATCH", "-f", "a=b"], ["api", "-i", "-X", "DELETE", rest[-1]],
                     ["api", "--include", "-X", "PATCH", rest[-1], "-F", "a=b"], ["api", rest[-1]],
                     ["api", "-i", "repos/o/r/issues/1"],
                     ["api", "--include", "repos/vitalharmony/harmonic-forge"],
                     ["api", "graphql", "-f", "query={rateLimit{remaining resetAt}}"],
                     [*graphql, "query={rateLimit{remaining} viewer{login}}"],
                     [*graphql, "query=mutation{a}", "-f", "query={rateLimit{remaining resetAt}}"]):
            with self.subTest(argv=argv):
                self.assertFalse(gsp.is_budget_read(argv))

    def test_both_probes_are_budget_reads(self):
        ran = []
        with mock.patch.object(gsp.subprocess, "run", side_effect=lambda cmd, **_k: ran.append(cmd) or mock.Mock(stdout="")), \
                mock.patch.object(gsp, "_probe_env", return_value={}), mock.patch.object(gsp.gh_budget, "note"):
            gsp._fetch_budget_live()
            gsp._fetch_graphql_live()
        self.assertEqual([gsp.is_budget_read(cmd[1:]) for cmd in ran], [True, True])


if __name__ == "__main__":
    unittest.main()
