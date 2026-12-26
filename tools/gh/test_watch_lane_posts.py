#!/usr/bin/env python3
"""Unit tests for watch_lane_posts.py (harmonic-forge#442) -- pure parsing
logic only, no live gh/API calls. Fixtures are real comment bodies from
hrse#1530 (trimmed), not invented shapes."""
import argparse
import contextlib
import datetime as dt
import io
import json
import os
import re
import sys
import subprocess
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import belt_candidates
import candidate_store  # harmonic-forge#1593: the writer
import deferral_store  # harmonic-forge#1564
import watch_lane_posts
from belt_mechanics import SeenSet, Watermarks, query_since
from watch_lane_posts import (
    QUEUE_KINDS,
    _BRANCH_ISSUE_RE,
    _classify,
    branch_ahead_lines,
    branch_ahead_without_completion,
    discover_from_worktree,
    discover_queue,
    drop_closed_targets,
    RootNotARepo,
    cycle_is_quiet,
    enumerate_repo_roots,
    enumerate_worktrees,
    next_poll_interval,
    sleep_before_next_poll,
    MONITOR_LIFETIME_S,
    report_resolution,
    resolve_worktree,
)

#: `skills/belt-and-suspenders/DESIGN.md`, two directories above `tools/gh/`
#: (the same relative path the skill's own docstring names, harmonic-
#: forge#570). harmonic-forge#659 moved the skill's former body, which these
#: doc-sync tests read, from `SKILL.md` to `DESIGN.md`; `SKILL.md` itself is now
#: a short "run belt_plan.py" procedure, asserted in
#: `skills/belt-and-suspenders/test_skill_text.py`.
_SKILL_MD = Path(__file__).resolve().parent.parent.parent / "skills" / "belt-and-suspenders" / "DESIGN.md"


class ClassifyTests(unittest.TestCase):
    def test_l1_post_marker_wins_regardless_of_heading(self):
        body = ("## Handoff: hrse#1530 — some title\n\nbody text\n\n"
                "<!-- l1-post v1; kind=handoff; posted-by=LANE-unset -->")
        self.assertEqual(_classify(body), ("l1", "handoff"))

    def test_l1_ready_for_l3_marker_with_extra_fields(self):
        body = ("## Ready for Lane 3 — hrse#1530\n\nbody\n\n"
                "<!-- l1-post v1; kind=ready-for-l3; sha=abc123; checks=x,y -->")
        self.assertEqual(_classify(body), ("l1", "ready-for-l3"))

    def test_l2_heading_no_marker(self):
        body = "## L2D — receipt-backed status (harmonic-forge#371)\n\nsome narrative"
        self.assertEqual(_classify(body), ("l2", "## L2D — receipt-backed status (harmonic-forge#371)"))

    def test_l2_plan_heading(self):
        body = "## L2P — receipt-backed status (harmonic-forge#371)\n\nplan text"
        lane, _ = _classify(body)
        self.assertEqual(lane, "l2")

    def test_l3_heading_spelled_out_not_a_short_code(self):
        body = "## Lane 3 Test Spec — hrse#1530 (NULL-tolerant sync predicate)\n\nspec text"
        lane, _ = _classify(body)
        self.assertEqual(lane, "l3")

    def test_plain_comment_is_unclassified(self):
        self.assertIsNone(_classify("just a plain chat comment, no heading, no marker"))

    def test_unrelated_heading_is_unclassified(self):
        self.assertIsNone(_classify("## Some other heading entirely\n\ntext"))

    def test_l2_marker_reads_as_l2_not_l1(self):
        """harmonic-forge#583 AC2: once `l2_post.py` stamps the same
        `l1-post` marker Lane 1 uses, the marker's mere presence must no
        longer imply Lane 1 -- `posted-by=LANE2` has to route this to `l2`,
        or a real Lane 2 post silently reads as a Lane 1 one."""
        body = ("## L2D — receipt-backed status (harmonic-forge#371)\n\ntext\n\n"
                "<!-- l1-post v1; kind=completion; posted-by=LANE2 -->")
        self.assertEqual(_classify(body), ("l2", "completion"))

    def test_l3_marker_reads_as_l3(self):
        body = ("## Lane 3 Gate Results\n\ntext\n\n"
                "<!-- l1-post v1; kind=gate-result; posted-by=LANE3 -->")
        self.assertEqual(_classify(body), ("l3", "gate-result"))

    def test_marker_with_no_posted_by_still_defaults_to_l1(self):
        """Backward compatibility (AC5): every marker minted before
        harmonic-forge#583 carries no `posted-by` at all -- this is Lane
        1's entire historical corpus, and it must keep reading as `l1`."""
        body = "note\n\n<!-- l1-post v1; kind=discussion -->"
        self.assertEqual(_classify(body), ("l1", "discussion"))

    def test_corpus_l1_post_via_composed_l2_body_reads_as_l2(self):
        """harmonic-forge#583 AC3: feed a REAL `l2_post.py`-composed body
        (not a synthetic string that avoids the awkward cases) through
        `_classify` and assert lane=`l2` for every kind."""
        import l2_post as lp
        for kind in ("plan", "completion", "blocked", "finding"):
            body = lp.compose_body(kind, [], "a real narrative")
            lane, detail = _classify(body)
            self.assertEqual(lane, "l2", f"kind={kind}")
            self.assertEqual(detail, kind)

    def test_corpus_hrse1676_l2p_heading_still_reads_as_l2(self):
        """harmonic-forge#583 AC3/AC8, real corpus example named in the
        issue: hrse#1676's actual `## L2P` comment, posted before
        `l2_post.py` stamped a marker at all. Must still classify as `l2`
        -- the heading fallback, not a marker -- and this test asserts it
        rather than assuming the earlier `test_l2_plan_heading` covers the
        AC (that test predates #583 and was not written against this AC)."""
        body = "## L2P — receipt-backed status (harmonic-forge#371)\n\nplan narrative"
        self.assertEqual(_classify(body)[0], "l2")

    def test_corpus_hrse1754_lane2_completion_prose_heading(self):
        """harmonic-forge#583 AC3, the second real corpus example named in
        the issue: hrse#1754's `## Lane 2 completion:` comment did not match
        `_L2_HEADING_RE` at all (a prose heading, not a short code) and was
        "surfaced only because it happened to carry an l1-post marker from
        a different path, and the watcher labelled it l1" -- the exact
        misclassification this issue's AC2 exists to fix by making the
        marker's `posted-by` field authoritative over a blind kind=X ->
        lane=l1 assumption. A body carrying that heading AND a genuine
        `posted-by=LANE2` marker must classify as `l2`, not `l1`."""
        body = ("## Lane 2 completion: hrse#1754\n\ntext\n\n"
                "<!-- l1-post v1; kind=completion; posted-by=LANE2 -->")
        self.assertEqual(_classify(body), ("l2", "completion"))
        # And the same heading with NO marker at all (a hand-typed post
        # bypassing l2_post.py entirely) is still unclassified by heading
        # alone -- this module doesn't attempt prose-heading matching, and
        # #583 does not claim to fix that half; only the marker-carrying
        # case (the one that actually happened) is in scope here.
        headless = "## Lane 2 completion: hrse#1754\n\ntext, no marker at all"
        self.assertIsNone(_classify(headless))


class RetiredTokenMarkingTests(unittest.TestCase):
    """harmonic-forge#609. `L2P` stopped being emitted at #583, but historical
    comments carry it and the belt renders a comment's first line straight into
    the lane's task display -- where it reads as current. An operator saw
    exactly that and corrected Lane 1 by hand."""

    def test_a_retired_token_is_marked_not_reproduced_bare(self):
        self.assertEqual(
            watch_lane_posts._mark_retired_tokens(
                "## L2P — receipt-backed status (harmonic-forge#371)"),
            "## L2P [retired -> L2S or L2D] — receipt-backed status "
            "(harmonic-forge#371)")

    def test_the_quote_is_marked_not_falsified(self):
        """The comment is an accurate record of what was posted. The token
        must still be visible, not silently rewritten to L2S."""
        marked = watch_lane_posts._mark_retired_tokens("## L2P — x")
        self.assertIn("L2P", marked)

    def test_live_tokens_are_untouched(self):
        for headline in ("## L2S — plan", "## L2D — done", "## L2B — blocked",
                         "## L3S — spec", "## Lane 3 Gate Update"):
            with self.subTest(headline=headline):
                self.assertEqual(watch_lane_posts._mark_retired_tokens(headline),
                                 headline)

    def test_classify_marks_a_historical_l2p_heading(self):
        """End to end through the path that actually feeds the display."""
        lane, detail = watch_lane_posts._classify(
            "## L2P — receipt-backed status (harmonic-forge#371)\n\nbody")
        self.assertEqual(lane, "l2")
        self.assertIn("[retired -> L2S or L2D]", detail)

    def test_the_marking_reads_the_shared_registry(self):
        """Driven from `retired_artifacts.RETIRED_ARTIFACTS`, not a second
        list -- a second list is the drift this repo keeps paying for."""
        from retired_artifacts import RETIRED_ARTIFACTS
        self.assertIn("L2P", RETIRED_ARTIFACTS)
        self.assertIn("L2S", RETIRED_ARTIFACTS["L2P"])
        self.assertIn("L2D", RETIRED_ARTIFACTS["L2P"])


class PrefixMapIsDerivedTests(unittest.TestCase):
    """harmonic-forge#605 preclose finding. Three independent copies of the
    prefix map existed -- this module's `_PREFIX_REPO`, its `_BRANCH_ISSUE_RE`
    character class, and `batch_auth.REPO_PREFIXES` -- and no test tied any of
    them together. Onboarding openclaw showed the cost: `O` reached the
    manifest and `lane-shorthand.md` while the belt still read `[hHfFiI]`, so
    a branch named `l2/o12-fix` resolved to nothing."""

    def test_every_manifest_repo_has_a_prefix_the_belt_can_resolve(self):
        import manifest as onboard_manifest
        for prefix, repo in onboard_manifest.prefix_repos().items():
            with self.subTest(repo=repo):
                self.assertEqual(watch_lane_posts._PREFIX_REPO.get(prefix), repo)

    def test_the_branch_regex_accepts_every_manifest_prefix(self):
        """The regex class and the map must not be able to disagree."""
        for prefix in watch_lane_posts._PREFIX_REPO:
            for letter in (prefix.lower(), prefix.upper()):
                with self.subTest(letter=letter):
                    match = _BRANCH_ISSUE_RE.search(f"l2/{letter}12-fix")
                    self.assertIsNotNone(match, f"{letter}12 does not resolve")
                    self.assertEqual(match.group("num"), "12")

    def test_openclaw_specifically_resolves(self):
        """The concrete case the finding named, in the branch shapes actually
        used live (`__gate__/h1343-tc5` exists in the HRSE2 checkout today)."""
        for branch in ("l2/o12-fix", "__gate__/o12-tc1", "o12"):
            with self.subTest(branch=branch):
                match = _BRANCH_ISSUE_RE.search(branch)
                self.assertIsNotNone(match)
                self.assertEqual(match.group("prefix"), "o")
        self.assertEqual(watch_lane_posts._PREFIX_REPO["o"],
                         "vitalharmony/openclaw-projects")

    def test_batch_auth_agrees_with_the_manifest(self):
        """The third copy. `BATCH O12` resolving against a stale table is
        silent, which is why this is asserted rather than reviewed."""
        import manifest as onboard_manifest
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "hooks"))
        import batch_auth
        # harmonic-forge#820: every onboarded repo, whatever its account.
        expected = {p.repo: p.prefix for p in onboard_manifest.load() if p.repo}
        self.assertEqual(batch_auth.REPO_PREFIXES, expected)


class BranchIssueRegexTests(unittest.TestCase):
    """Real branch names observed live across this repo's worktrees,
    2026-09-03 -- not invented shapes."""

    def _num_prefix(self, branch):
        m = _BRANCH_ISSUE_RE.search(branch)
        if not m:
            return None
        return m.group("prefix"), m.group("num")

    def test_l2_h_prefixed(self):
        self.assertEqual(self._num_prefix("l2/h1530-null-tolerant-sync-predicate"),
                         ("h", "1530"))

    def test_h_prefixed_no_lane_segment(self):
        self.assertEqual(self._num_prefix("h1522/tier-group-rename"), ("h", "1522"))

    def test_bare_digits_no_letter_prefix(self):
        self.assertEqual(self._num_prefix("fix/1498-workflow-secrets-context"),
                         (None, "1498"))

    def test_f_prefixed_cross_repo_subject(self):
        self.assertEqual(self._num_prefix("l2/f433-drift-check-patch-id"), ("f", "433"))

    def test_bare_digits_spike_branch(self):
        self.assertEqual(self._num_prefix("spike/733-plan"), (None, "733"))

    def test_no_issue_number_returns_none(self):
        self.assertIsNone(self._num_prefix("docs/priorities-reconcile-sep3"))
        self.assertIsNone(self._num_prefix("docs/transaction-log-regen-sep3"))


class DiscoverFromWorktreeTests(unittest.TestCase):
    """End-to-end against real temporary git repos -- no network, no gh."""

    def _repo(self, remote_url: str, branch: str) -> str:
        tmp = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", "-b", branch, tmp], check=True)
        subprocess.run(["git", "-C", tmp, "remote", "add", "origin", remote_url], check=True)
        subprocess.run(["git", "-C", tmp, "commit", "-q", "--allow-empty", "-m", "x"],
                       check=True, env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                                        "PATH": __import__("os").environ.get("PATH", ""),
                                        # harmonic-forge#1114: keep the run's temp root.
                                        **{k: v for k, v in __import__("os").environ.items()
                                           if k in ("TMPDIR", "TMP", "TEMP")}})
        return tmp

    def test_h_prefix_overrides_worktree_repo(self):
        """A hrse-repo worktree hosting a branch about a forge issue must
        resolve to harmonic-forge -- the real F433 case."""
        repo = self._repo("git@github.com:vitalharmony/hrse.git",
                          "l2/f433-drift-check-patch-id")
        self.assertEqual(discover_from_worktree(repo),
                         ("vitalharmony/harmonic-forge", 433))

    def test_unprefixed_number_uses_worktree_own_repo(self):
        repo = self._repo("https://github.com/vitalharmony/hrse.git",
                          "fix/1498-workflow-secrets-context")
        self.assertEqual(discover_from_worktree(repo), ("vitalharmony/hrse", 1498))

    def test_branch_with_no_issue_number_is_none(self):
        repo = self._repo("https://github.com/vitalharmony/hrse.git",
                          "docs/priorities-reconcile-sep3")
        self.assertIsNone(discover_from_worktree(repo))

    def test_non_git_path_is_none(self):
        tmp = tempfile.mkdtemp()
        self.assertIsNone(discover_from_worktree(tmp))


class ResolveWorktreeReasonTests(unittest.TestCase):
    """harmonic-forge#570 AC6 -- an unresolved worktree carries a reason,
    not just a `None`, so a lane between issues (detached HEAD, its normal
    resting state per hrse#570's own cross-lane evidence) is not silently
    read as 'nothing to watch'."""

    def _repo(self, remote_url: str, branch: str | None = None) -> str:
        tmp = tempfile.mkdtemp()
        args = ["git", "init", "-q"]
        if branch:
            args += ["-b", branch]
        args.append(tmp)
        subprocess.run(args, check=True)
        subprocess.run(["git", "-C", tmp, "remote", "add", "origin", remote_url], check=True)
        subprocess.run(["git", "-C", tmp, "commit", "-q", "--allow-empty", "-m", "x"],
                       check=True, env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                                        "PATH": __import__("os").environ.get("PATH", ""),
                                        # harmonic-forge#1114: keep the run's temp root.
                                        **{k: v for k, v in __import__("os").environ.items()
                                           if k in ("TMPDIR", "TMP", "TEMP")}})
        return tmp

    def test_resolved_pair_reports_resolved(self):
        repo = self._repo("https://github.com/vitalharmony/hrse.git",
                          "fix/1498-workflow-secrets-context")
        pair, reason = resolve_worktree(repo)
        self.assertEqual(pair, ("vitalharmony/hrse", 1498))
        self.assertEqual(reason, "resolved")

    def test_detached_head_names_the_reason(self):
        repo = self._repo("https://github.com/vitalharmony/hrse.git", branch="main")
        subprocess.run(["git", "-C", repo, "checkout", "-q", "--detach"], check=True)
        pair, reason = resolve_worktree(repo)
        self.assertIsNone(pair)
        self.assertIn("detached HEAD", reason)

    def test_branch_with_no_issue_number_names_the_reason(self):
        repo = self._repo("https://github.com/vitalharmony/hrse.git",
                          "docs/priorities-reconcile-sep3")
        pair, reason = resolve_worktree(repo)
        self.assertIsNone(pair)
        self.assertIn("names no issue number", reason)

    def test_non_git_path_names_the_reason(self):
        tmp = tempfile.mkdtemp()
        pair, reason = resolve_worktree(tmp)
        self.assertIsNone(pair)
        self.assertIn("not a git worktree", reason)


class ReportResolutionTests(unittest.TestCase):
    """`report_resolution` is the fail-loud surface AC6 asks for -- asserted
    against its actual stderr output, not just the return value."""

    def _detached(self) -> str:
        tmp = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", "-b", "main", tmp], check=True)
        subprocess.run(["git", "-C", tmp, "remote", "add", "origin",
                       "https://github.com/vitalharmony/hrse.git"], check=True)
        subprocess.run(["git", "-C", tmp, "commit", "-q", "--allow-empty", "-m", "x"],
                       check=True, env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                                        "PATH": __import__("os").environ.get("PATH", ""),
                                        # harmonic-forge#1114: keep the run's temp root.
                                        **{k: v for k, v in __import__("os").environ.items()
                                           if k in ("TMPDIR", "TMP", "TEMP")}})
        subprocess.run(["git", "-C", tmp, "checkout", "-q", "--detach"], check=True)
        return tmp

    def test_zero_resolved_is_stated_loudly(self):
        import io
        from contextlib import redirect_stderr
        buf = io.StringIO()
        with redirect_stderr(buf):
            resolutions = report_resolution([self._detached()])
        self.assertEqual(len(resolutions), 1)
        self.assertIsNone(resolutions[0][1])
        out = buf.getvalue()
        self.assertIn("0/1 resolved", out)
        self.assertIn("ZERO of 1 --worktrees target(s) resolved", out)

    def test_empty_worktree_list_prints_nothing(self):
        import io
        from contextlib import redirect_stderr
        buf = io.StringIO()
        with redirect_stderr(buf):
            resolutions = report_resolution([])
        self.assertEqual(resolutions, [])
        self.assertEqual(buf.getvalue(), "")


def _fake_conditional(*, count=0, pages=None, state="open", labels=()):
    """A `_etag_cache.conditional_get` fake (harmonic-forge#1393): the issue read answers
    with `count` comments, a thread page answers with `pages[page - 1]` (a list of
    comment dicts, default none)."""
    Response = watch_lane_posts._etag_cache.Response
    pages = pages or []

    def conditional_get(account, path, counter=None):
        if "/comments" in path:
            page = int(path.rsplit("page=", 1)[1])
            return Response(200, json.dumps(pages[page - 1] if page <= len(pages) else []), False)
        return Response(200, json.dumps({"state": state, "comments": count, "milestone": None,
                                         "labels": [{"name": n} for n in labels]}), False)
    return conditional_get


def _fake_milestones(titles, raise_=None):
    """A `conditional_get` fake for the open-milestones read (harmonic-forge#1489)."""
    Response = watch_lane_posts._etag_cache.Response

    def conditional_get(account, path, counter=None):
        if raise_ is not None:
            raise raise_
        assert "milestones" in path, path
        return Response(200, json.dumps([{"title": t} for t in titles]), False)
    return conditional_get


def _fake_completed(stdout, returncode=0):
    result = subprocess.CompletedProcess(args=[], returncode=returncode)
    result.stdout = stdout
    result.stderr = ""
    return result


class DiscoverQueueTests(unittest.TestCase):
    """`discover_queue` never touches a real network; every `gh` call is
    mocked. Real marker/heading shapes throughout, matching `_classify`'s
    own fixtures."""

    def _l1(self, kind):
        return f"## Some post\n\n<!-- l1-post v1; kind={kind}; posted-by=LANE1 -->"

    def _mock_gh(self, comments: dict):
        """`comments`: {issue: [comment bodies, in order]}.

        harmonic-forge#518: every call now goes through
        `belt_mechanics.gh_as`, so the argv shape is
        `["gh-as", <account>, "gh", ...]`.

        harmonic-forge#686: there is no longer a `search_results` half. The
        candidate set is an argument to `discover_queue`, supplied by the
        caller from what the belt already holds, so a `search/issues` call
        reaching this mock is itself the regression — it fails loudly below
        rather than being served, which is what makes these tests evidence
        for AC1 and not merely compatible with it.
        """
        def run(argv, **kwargs):
            self.assertEqual(argv[0], "gh-as",
                             f"every call must be account-scoped: {argv}")
            gh_argv = argv[3:]  # strip ["gh-as", <account>, "gh"]
            self.assertNotIn(
                "search/issues", gh_argv,
                "harmonic-forge#686: no belt path may issue an "
                f"issue-number-free account-wide scan: {argv}")
            if "api" in gh_argv and any("/comments" in a for a in gh_argv):
                # harmonic-forge#570 preclose finding: the comments fetch
                # must be an explicit GET and must read every page -- assert both
                # rather than just tolerating whichever shape shows up, so a
                # regression back to an implicit POST or a single page fails
                # this test instead of silently passing. (harmonic-forge#1393: the
                # pages are explicit `page=` reads, not `--paginate`.)
                self.assertIn("-X", gh_argv, f"comments fetch must be explicit GET: {gh_argv}")
                self.assertEqual(gh_argv[gh_argv.index("-X") + 1], "GET")
                self.assertNotIn("--paginate", gh_argv)
                path = next(a for a in gh_argv if a.startswith("repos/") and "/comments" in a)
                self.assertIn("per_page=100&page=1", path, f"comments fetch must read page 1: {path}")
                issue = int(path.split("/comments", 1)[0].rsplit("/", 1)[-1])
                bodies = comments.get(issue, [])
                return _fake_completed('HTTP/2.0 200 OK\r\nEtag: W/"t"\r\n\r\n'
                                       + json.dumps([{"body": b} for b in bodies]))
            if "api" in gh_argv and "--jq" in gh_argv and any(
                    "labels" in a for a in gh_argv):
                # harmonic-forge#686/#854: `_issue_meta`'s single-issue read
                # (state + labels, one call). Bounded -- distinct from the
                # comments fetch above, which lists an unbounded collection.
                return _fake_completed('{"state": "open", "labels": []}')
            raise AssertionError(f"unexpected gh call: {argv}")
        return run

    def test_issue_with_matching_marker_as_latest_comment_is_queued(self):
        with patch("belt_mechanics.subprocess.run",
                  side_effect=self._mock_gh(
                      comments={1530: [self._l1("handoff"), self._l1("ready-for-l3")]},
                  )):
            self.assertEqual(
                discover_queue("vitalharmony/hrse", "l3", {1530})[0],
                {1530: "ready-for-l3 owes=spec"})

    def test_issue_superseded_by_a_later_comment_is_not_queued(self):
        """The self-clearing property: once Lane 3 (or anyone) posts after
        the marker, the issue drops out with no separate bookkeeping."""
        with patch("belt_mechanics.subprocess.run",
                  side_effect=self._mock_gh(
                      comments={1530: [self._l1("ready-for-l3"),
                                       "## Lane 3 Gate Results — PASS"]},
                  )):
            self.assertEqual(
                discover_queue("vitalharmony/hrse", "l3", {1530})[0], {})

    def test_no_candidates_yields_empty_queue(self):
        """harmonic-forge#686: an empty candidate set (nothing the caller
        already holds names this repo) short-circuits with no `gh` call at
        all -- there is no search fallback to fall back to."""
        with patch("belt_mechanics.subprocess.run",
                  side_effect=self._mock_gh(comments={})):
            self.assertEqual(
                discover_queue("vitalharmony/hrse", "l3", set())[0], {})

    def test_issue_found_by_two_kind_searches_is_deduplicated(self):
        """A candidate is only a candidate; the real classification decides
        the kind. An issue that could match two kinds (e.g. it once carried
        an `ae` marker, later superseded by `ready-for-l3`) must appear
        once, with whichever kind is actually latest."""
        with patch("belt_mechanics.subprocess.run",
                  side_effect=self._mock_gh(
                      comments={1530: [self._l1("ae"), self._l1("ready-for-l3")]},
                  )):
            queue, _ok = discover_queue("vitalharmony/hrse", "l3", {1530})
            self.assertEqual(queue, {1530: "ready-for-l3 owes=spec"})

    def test_two_real_currently_queued_issues_hrse1058_and_1531(self):
        """Live shape observed 2026-09-03: two separate issues, each with
        its own ready-for-l3 comment, no cross-contamination."""
        with patch("belt_mechanics.subprocess.run",
                  side_effect=self._mock_gh(
                      comments={
                          1058: [self._l1("handoff"), "## L2P", "## L2D",
                                 self._l1("ready-for-l3")],
                          1531: [self._l1("handoff"), "## L2P", "## L2D",
                                 self._l1("ready-for-l3")],
                      },
                  )):
            queue, _ok = discover_queue("vitalharmony/hrse", "l3", {1058, 1531})
            self.assertEqual(queue, {1058: "ready-for-l3 owes=spec", 1531: "ready-for-l3 owes=spec"})

    def test_ae_and_sweep_marker_is_queued_for_l3(self):
        """harmonic-forge#579 AC2 -- live reproduction: `kind=ae-and-sweep`
        is a real, valid Lane 1 choice with 9 live markers already on
        vitalharmony/hrse. Before that fix, `QUEUE_KINDS["l3"]` did not
        contain the string at all, so `discover_queue` printed nothing for a
        real, actionable AE."""
        with patch("belt_mechanics.subprocess.run",
                  side_effect=self._mock_gh(
                      comments={1725: [self._l1("ae-and-sweep")]},
                  )):
            queue, _ok = discover_queue("vitalharmony/hrse", "l3", {1725})
            self.assertEqual(queue, {1725: "ae-and-sweep owes=gate"})

    def test_l2_finding_after_ready_for_l3_does_not_drop_the_issue(self):
        """harmonic-forge#580 AC1 -- live reproduction: a `## L2 Finding`
        comment posted after `ready-for-l3` must not change the issue's
        Lane 3 queue membership. Before the fix, the finding became
        `last_kind`, failed the `last_kind[0] == 'l1'` check, and silently
        dropped a genuinely queued issue out of the belt."""
        with patch("belt_mechanics.subprocess.run",
                  side_effect=self._mock_gh(
                      comments={571: [
                          self._l1("ready-for-l3"),
                          "## L2 Finding — receipt-backed finding (harmonic-forge#571)",
                      ]},
                  )):
            queue, _ok = discover_queue("vitalharmony/hrse", "l3", {571})
            self.assertEqual(queue, {571: "ready-for-l3 owes=spec"})

    def test_l2_finding_does_not_resurrect_a_superseded_issue(self):
        """The finding-skip must not go too far the other direction: an
        issue genuinely superseded by a real status transition (not a
        finding) must still drop, finding present or not. Uses an `l3`-
        classified superseding comment, which never reaches the `l2`-only
        skip predicate at all -- a coarser check than the one below."""
        with patch("belt_mechanics.subprocess.run",
                  side_effect=self._mock_gh(
                      comments={571: [
                          self._l1("ready-for-l3"),
                          "## L2 Finding — receipt-backed finding (harmonic-forge#571)",
                          "## Lane 3 Gate Results — PASS",
                      ]},
                  )):
            queue, _ok = discover_queue("vitalharmony/hrse", "l3", {571})
            self.assertEqual(queue, {})

    def test_a_real_l2_status_transition_still_supersedes_after_a_finding(self):
        """harmonic-forge#580 preclose finding: the previous test's
        superseding comment was `l3`-classified, which never reaches the
        `l2`-only skip predicate (`classified[0] == "l2" and
        _L2_FINDING_RE.match(...)`) at all -- so it could not distinguish
        the correct fix from an over-broad one that skips EVERY `l2`
        heading (including real `L2P`/`L2D`/`L2B` transitions), not just
        `L2 Finding`. This uses a genuine `## L2D` status comment (no
        finding at all) as the superseding event: it must still end
        `discover_queue`'s "last classified" walk and drop the issue out
        of Lane 2's own queue. Reproduced live: mutating the skip predicate
        from `_L2_FINDING_RE` to the broader `_L2_HEADING_RE` makes this
        test fail while leaving every other test in this file green."""
        with patch("belt_mechanics.subprocess.run",
                  side_effect=self._mock_gh(
                      comments={571: [
                          self._l1("handoff"),
                          "## L2D — receipt-backed status (harmonic-forge#371)",
                      ]},
                  )):
            queue, _ok = discover_queue("vitalharmony/hrse", "l2", {571})
            self.assertEqual(queue, {})

    def test_a_real_marker_carrying_finding_still_does_not_drop_the_issue(self):
        """harmonic-forge#583 AC1 regression: `l2_post.py` now stamps a
        marker on `finding` too (previously it fell back to the heading
        exclusively), so `_classify` returns `("l2", "finding")` for it
        instead of `("l2", "## L2 Finding — ...")`. The finding-skip
        predicate (`_is_l2_finding`) must recognize BOTH shapes -- this
        uses a real `l2_post.compose_body("finding", ...)` output, not a
        hand-typed heading, so a regression that only widened the heading
        regex and forgot the marker-kind branch would be caught here."""
        import l2_post as lp
        finding_body = lp.compose_body("finding", [], "diagnosed a defect")
        with patch("belt_mechanics.subprocess.run",
                  side_effect=self._mock_gh(
                      comments={571: [self._l1("ready-for-l3"), finding_body]},
                  )):
            queue, _ok = discover_queue("vitalharmony/hrse", "l3", {571})
            self.assertEqual(queue, {571: "ready-for-l3 owes=spec"})


class BranchAheadWithoutCompletionTests(unittest.TestCase):
    """harmonic-forge#583 AC4. `_run_git` and `_fetch_all_comments` are the
    only I/O boundaries -- mocked directly rather than through a real repo,
    matching this file's existing convention (`DiscoverQueueTests` mocks at
    the `subprocess.run` layer for the same reason)."""

    def test_no_commits_ahead_reports_nothing(self):
        with patch("watch_lane_posts._run_git",
                  side_effect=lambda wt, *a: {"merge-base": "abc",
                                              "rev-list": "0"}[a[0]]), \
             patch("watch_lane_posts._fetch_all_comments", return_value=[]):
            self.assertIsNone(
                branch_ahead_without_completion("/wt", "o/r", 1))

    def test_ahead_with_no_completion_posted_reports(self):
        with patch("watch_lane_posts._run_git") as run_git, \
             patch("watch_lane_posts._fetch_all_comments", return_value=[]):
            run_git.side_effect = lambda wt, *a: (
                "abc" if a[0] == "merge-base" else
                "3" if a[0] == "rev-list" else "fix/1-x")
            report = branch_ahead_without_completion("/wt", "o/r", 1)
            self.assertIsNotNone(report)
            self.assertIn("o/r#1", report)
            self.assertIn("3 commit", report)
            self.assertIn("no completion posted", report)

    def test_ahead_but_completion_already_posted_reports_nothing(self):
        """The steady, correct state: a completion was posted and the
        branch is ahead because of it -- not a gap."""
        import l2_post as lp
        completion_body = lp.compose_body("completion", [], "clean", lead={
            "Status": "done", "Change": "x", "Next": "ready for review"})
        with patch("watch_lane_posts._run_git") as run_git, \
             patch("watch_lane_posts._fetch_all_comments",
                  return_value=[{"body": completion_body}]):
            run_git.side_effect = lambda wt, *a: (
                "abc" if a[0] == "merge-base" else
                "3" if a[0] == "rev-list" else "fix/1-x")
            self.assertIsNone(
                branch_ahead_without_completion("/wt", "o/r", 1))

    def test_ahead_but_completion_posted_via_legacy_heading_reports_nothing(self):
        """AC5: a completion posted before harmonic-forge#583 landed (no
        marker, heading only) must be recognized too."""
        with patch("watch_lane_posts._run_git") as run_git, \
             patch("watch_lane_posts._fetch_all_comments",
                  return_value=[{"body": "## L2D — receipt-backed status "
                                          "(harmonic-forge#371)\n\ntext"}]):
            run_git.side_effect = lambda wt, *a: (
                "abc" if a[0] == "merge-base" else
                "3" if a[0] == "rev-list" else "fix/1-x")
            self.assertIsNone(
                branch_ahead_without_completion("/wt", "o/r", 1))

    def test_no_origin_main_reports_nothing_rather_than_raising(self):
        with patch("watch_lane_posts._run_git", return_value=None):
            self.assertIsNone(
                branch_ahead_without_completion("/wt", "o/r", 1))

    def test_failed_comment_fetch_reports_nothing_not_a_false_positive(self):
        """harmonic-forge#583 preclose finding: `_fetch_all_comments`
        returns `None` (not `[]`) on a failed fetch. Silently treating that
        as "no completion" would turn "I could not check" into a false
        positive claim that a real completion doesn't exist -- worse than
        staying silent for one cycle, since the next successful poll
        re-checks from scratch."""
        with patch("watch_lane_posts._run_git") as run_git, \
             patch("watch_lane_posts._fetch_all_comments", return_value=None):
            run_git.side_effect = lambda wt, *a: (
                "abc" if a[0] == "merge-base" else
                "3" if a[0] == "rev-list" else "fix/1-x")
            self.assertIsNone(
                branch_ahead_without_completion("/wt", "o/r", 1))

    def test_finding_after_completion_does_not_reassert_the_gap(self):
        """harmonic-forge#583 preclose finding: a `finding` (harmonic-
        forge#571 -- a defect report, never a status transition) posted
        after a real completion must not un-classify it. `_is_l2_finding`
        already protects `discover_queue` from exactly this; it must
        protect this function's own "latest l2 event" walk too."""
        import l2_post as lp
        completion_body = lp.compose_body("completion", [], "clean", lead={
            "Status": "done", "Change": "x", "Next": "ready for review"})
        finding_body = lp.compose_body("finding", [], "an unrelated defect note")
        with patch("watch_lane_posts._run_git") as run_git, \
             patch("watch_lane_posts._fetch_all_comments",
                  return_value=[{"body": completion_body}, {"body": finding_body}]):
            run_git.side_effect = lambda wt, *a: (
                "abc" if a[0] == "merge-base" else
                "3" if a[0] == "rev-list" else "fix/1-x")
            self.assertIsNone(
                branch_ahead_without_completion("/wt", "o/r", 1))


class BranchAheadLinesTests(unittest.TestCase):
    """harmonic-forge#583 preclose finding: `branch_ahead_lines` (the
    factored-out per-cycle wiring `main()` calls) must be reachable with NO
    `--watch` argument at all -- it takes no `watch` parameter by design,
    which is the direct proof that the belt-and-suspenders `--worktrees
    ... --watch l1` command (the one real Lane 2 belt invocation) actually
    reaches this feature."""

    def test_reports_and_updates_state_with_no_watch_concept_involved(self):
        with patch("watch_lane_posts._run_git") as run_git, \
             patch("watch_lane_posts._fetch_all_comments", return_value=[]):
            run_git.side_effect = lambda wt, *a: (
                "abc" if a[0] == "merge-base" else
                "3" if a[0] == "rev-list" else "fix/1-x")
            resolutions = [("/wt", ("o/r", 1), "resolved")]
            last_ahead: dict[str, str | None] = {}
            lines = branch_ahead_lines(resolutions, last_ahead)
            self.assertEqual(len(lines), 1)
            self.assertIn("no completion posted", lines[0])
            # harmonic-forge#1393: the state holds the (repo, issue, branch, HEAD) key
            self.assertEqual(last_ahead["/wt"], "o/r#1|fix/1-x|fix/1-x")

    def test_unresolved_worktree_is_dropped_from_state_and_silent(self):
        last_ahead = {"/wt": "a stale prior report"}
        lines = branch_ahead_lines([("/wt", None, "detached HEAD")], last_ahead)
        self.assertEqual(lines, [])
        self.assertNotIn("/wt", last_ahead)

    def test_unchanged_report_is_not_reprinted(self):
        with patch("watch_lane_posts._run_git") as run_git, \
             patch("watch_lane_posts._fetch_all_comments", return_value=[]):
            run_git.side_effect = lambda wt, *a: (
                "abc" if a[0] == "merge-base" else
                "3" if a[0] == "rev-list" else "fix/1-x")
            resolutions = [("/wt", ("o/r", 1), "resolved")]
            last_ahead: dict[str, str | None] = {}
            first = branch_ahead_lines(resolutions, last_ahead)
            second = branch_ahead_lines(resolutions, last_ahead)
            self.assertEqual(len(first), 1)
            self.assertEqual(second, [])


class ClassifyFencedBlockTests(unittest.TestCase):
    """harmonic-forge#583 preclose finding / this file's own R-0334
    (`rules/lane-shorthand.md`): a marker quoted as evidence inside a
    fenced code block must never be read as a real transition -- now
    load-bearing for LANE attribution, not just `kind`, since `posted-by`
    controls which lane a comment is credited to."""

    def test_marker_quoted_inside_a_fence_is_not_read_as_a_real_transition(self):
        body = (
            "Reviewing the belt's own docstring, which quotes its marker "
            "shape as an example:\n\n"
            "```\n"
            "<!-- l1-post v1; kind=completion; posted-by=LANE2 -->\n"
            "```\n\n"
            "No real transition happened here."
        )
        self.assertIsNone(_classify(body))

    def test_a_real_marker_outside_any_fence_still_classifies(self):
        body = ("## L2D — receipt-backed status (harmonic-forge#371)\n\ntext\n\n"
                "<!-- l1-post v1; kind=completion; posted-by=LANE2 -->")
        self.assertEqual(_classify(body), ("l2", "completion"))

    def test_quoted_marker_in_a_fence_does_not_silence_ac4s_gap_detector(self):
        """The concrete failure mode: a Lane 1 review comment pasting Lane
        2's completion footer as evidence must not make
        `branch_ahead_without_completion` believe a completion exists."""
        quoting_body = {"body": (
            "Evidence review:\n\n```\n"
            "<!-- l1-post v1; kind=completion; posted-by=LANE2 -->\n```\n"
        )}
        with patch("watch_lane_posts._run_git") as run_git, \
             patch("watch_lane_posts._fetch_all_comments", return_value=[quoting_body]):
            run_git.side_effect = lambda wt, *a: (
                "abc" if a[0] == "merge-base" else
                "3" if a[0] == "rev-list" else "fix/1-x")
            report = branch_ahead_without_completion("/wt", "o/r", 1)
            self.assertIsNotNone(report)
            self.assertIn("no completion posted", report)


class BeltSkillDocSyncTests(unittest.TestCase):
    """harmonic-forge#579 AC3, preclose finding: the doc-vs-code drift this
    AC exists to fix was previously checkable only by eyeballing --
    `skills/belt-and-suspenders/test_skill_text.py` deliberately excludes
    the "Fires on" line from its own assertions (see its `_prose_only`),
    and that file is not wired into `tools/run_tests.py`'s `TEST_DIRS`
    (pre-existing gap, out of scope here) regardless. This asserts the
    property mechanically, from a file `mise run test` does collect."""

    def test_lane_2_fires_on_line_matches_queue_kinds_l2_exactly(self):
        text = _SKILL_MD.read_text(encoding="utf-8")
        match = re.search(r"^Fires on (.+?)\.\s", text, re.MULTILINE)
        self.assertIsNotNone(match, "SKILL.md's Lane 2 'Fires on ...' line was not found")
        listed = set(re.findall(r"`([\w-]+)`", match.group(1)))
        self.assertEqual(listed, set(QUEUE_KINDS["l2"]),
                         "SKILL.md's Lane 2 'Fires on ...' line must list exactly "
                         "QUEUE_KINDS['l2'], no more and no less")


class EnumerateWorktreesTests(unittest.TestCase):
    """harmonic-forge#590: Lane 1's belt is worktrees-first, and the worktree
    set is not static, so it is read from git rather than hardcoded."""

    _PORCELAIN = (
        "worktree /home/u/harmonic-forge\n"
        "HEAD abc123\n"
        "branch refs/heads/main\n"
        "\n"
        "worktree /tmp/hrse2-1676-impl\n"
        "HEAD def456\n"
        "branch refs/heads/feat/1676-backfill\n"
        "\n"
        "worktree /home/u/HRSE2-lane3\n"
        "HEAD 789abc\n"
        "detached\n"
        "\n"
    )

    def test_parses_every_worktree_path(self):
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=self._PORCELAIN, stderr="")
        with patch("watch_lane_posts.subprocess.run", return_value=completed):
            self.assertEqual(
                enumerate_worktrees(),
                ["/home/u/harmonic-forge", "/tmp/hrse2-1676-impl",
                 "/home/u/HRSE2-lane3"])

    def test_ephemeral_impl_worktree_is_included(self):
        """The whole point: a `/tmp/<repo>-<issue>-impl` checkout that no
        hardcoded --worktrees list could have named is discovered."""
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=self._PORCELAIN, stderr="")
        with patch("watch_lane_posts.subprocess.run", return_value=completed):
            self.assertIn("/tmp/hrse2-1676-impl", enumerate_worktrees())

    def test_l1_tools_worktrees_are_skipped_silently(self):
        """harmonic-forge#762 AC8 / TC11: Lane 1's fixed tools worktrees are
        detached by design and name no issue, so they never reach resolution
        or a per-tick "unresolved" line."""
        porcelain = self._PORCELAIN + (
            "worktree /home/u/Harmonic_Projects/.worktrees/hrse2-l1-tools\n"
            "HEAD aaa111\n"
            "detached\n"
            "\n"
            "worktree /home/u/Harmonic_Projects/.worktrees/harmonic-forge-l1-tools\n"
            "HEAD bbb222\n"
            "detached\n"
            "\n")
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=porcelain, stderr="")
        with patch("watch_lane_posts.subprocess.run", return_value=completed):
            paths = enumerate_worktrees()
        self.assertEqual(paths, ["/home/u/harmonic-forge", "/tmp/hrse2-1676-impl",
                                 "/home/u/HRSE2-lane3"])

    def test_returns_empty_on_git_failure_rather_than_raising(self):
        for exc in (subprocess.CalledProcessError(128, "git"),
                    subprocess.TimeoutExpired("git", 15),
                    OSError("git not found")):
            with self.subTest(exc=type(exc).__name__):
                with patch("watch_lane_posts.subprocess.run", side_effect=exc):
                    self.assertEqual(enumerate_worktrees(), [])

    def test_not_a_repo_yields_no_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(enumerate_worktrees(cwd=tmp), [])


class BeltLane1IsWorktreesFirstTests(unittest.TestCase):
    """harmonic-forge#590 AC1/AC2: SKILL.md's Lane 1 belt watches the live
    worktrees. harmonic-forge#640 retired the repo-wide sweep for Lane 1
    entirely (operator ruling: worktrees/queued-plans discover, gh only
    enriches) -- it is no longer a suspenders backstop either. Asserted
    mechanically because the regression that produced #590 was a prose edit
    that read plausibly."""

    def _lane1_belt_command(self) -> str:
        text = _SKILL_MD.read_text(encoding="utf-8")
        match = re.search(r"^- \*\*Lane 1\*\*.*?```\n(.*?)```",
                          text, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(match, "SKILL.md's Lane 1 belt command block was not found")
        return match.group(1)

    def test_lane1_belt_arms_all_worktrees(self):
        self.assertIn("--all-worktrees", self._lane1_belt_command())

    def test_lane1_belt_does_not_arm_the_repo_wide_sweep(self):
        """#590's property, restated for #618's flag split.

        The forbidden thing is the UNBOUNDED sweep (`--sweep-for l1`), not
        `--queue-for l1` -- which since #618 means the same bounded thing for
        Lane 1 that it always meant for Lane 2 and Lane 3, and which Lane 1's
        belt now legitimately arms to see a plan awaiting PROCEED."""
        self.assertNotIn("--sweep-for", self._lane1_belt_command(),
                         "the repo-wide sweep is the suspenders' backstop "
                         "(harmonic-forge#590); arming it as the belt is the "
                         "regression that issue fixed")

    def test_lane1_belt_arms_its_bounded_inbound_queue(self):
        """#618. A Plan-First issue has no worktree until Lane 1 approves the
        plan, so a worktrees-only belt cannot see the most time-sensitive thing
        Lane 1 owes. Four plans stalled exactly there."""
        self.assertIn("--queue-for l1", self._lane1_belt_command())

    #: Tokens after `--all-worktrees` that are repo roots: anything up to the
    #: next flag. `\S+` is NOT enough and was the shipped defect (#594 preclose
    #: finding) -- it matches `--watch` and `l2`, so the bare CWD-dependent
    #: form this test exists to forbid satisfied a two-group match and passed.
    _ROOTS_RE = re.compile(r"--all-worktrees((?:\s+(?!-)\S+)*)")

    def _lane1_repo_roots(self) -> list[str]:
        match = self._ROOTS_RE.search(self._lane1_belt_command())
        self.assertIsNotNone(match, "the Lane 1 belt must arm --all-worktrees")
        return match.group(1).split()

    def test_lane1_belt_does_not_seed_roots_through_worktrees(self):
        """AC3: --worktrees names worktrees to watch, nothing else."""
        self.assertNotIn("--worktrees", self._lane1_belt_command())

    def test_lane1_belt_carries_no_run_it_from_here_caveat(self):
        """AC1: a command that needs a caveat is not a command a skill can
        arm. If there is nothing to warn about, there is no warning."""
        text = _SKILL_MD.read_text(encoding="utf-8")
        lane1 = text.split("- **Lane 1**", 1)[1].split("- **Lane 2**", 1)[0]
        self.assertNotIn("Run it from the HRSE2 checkout", lane1)

    def test_no_armed_command_anywhere_arms_lane1s_repo_wide_sweep(self):
        """harmonic-forge#640 preclose finding 1: scoping this to "the
        suspenders section" left every heading before it unchecked -- the
        exact retired command re-armed immediately above `## The suspenders`
        (or anywhere else in the file outside a historical mention) passed
        both doc-sync suites green under the old, narrower scoping. Checked
        FILE-WIDE, not section-scoped: the operator ruled the unbounded sweep
        out for Lane 1 entirely, not just out of one section."""
        text = _SKILL_MD.read_text(encoding="utf-8")
        armed = [line for line in text.splitlines()
                 if "watch_lane_posts.py" in line and "--sweep-for l1" in line]
        self.assertFalse(armed,
                         "harmonic-forge#640 retired the repo-wide sweep for "
                         "Lane 1; no command arming it may remain anywhere in "
                         f"SKILL.md, found: {armed!r}")

    def test_discover_l1_sweep_is_actually_deleted(self):
        """harmonic-forge#766: supersedes #640's "retired, not deleted" call
        -- a retired command kept as a refusing stub, or a function kept
        alive only for a doc's own sake, still exposes the retired flag as
        something callable/spelled. Both are gone now; `SweepForFlagIs
        UnrecognizedTests` covers the flag itself being unrecognized."""
        self.assertNotIn("discover_l1_sweep", dir(watch_lane_posts))
        self.assertNotIn("discover_l1_sweep", _SKILL_MD.read_text(encoding="utf-8"))


class DropClosedTargetsTests(unittest.TestCase):
    """harmonic-forge#590 preclose finding 1: an abandoned `/tmp/*-impl`
    checkout for a merged issue reads as "1 commit ahead with no completion
    posted" forever, because main took the work as a squash merge."""

    def setUp(self):
        watch_lane_posts._CLOSED_SEEN.clear()
        # harmonic-forge#854: discover_queue now honors _CLOSED_SEEN, so a
        # pair left behind here would hide a later test's candidate.
        self.addCleanup(watch_lane_posts._CLOSED_SEEN.clear)

    def _rows(self):
        return [("/tmp/hf-568-impl", ("vitalharmony/harmonic-forge", 568), "resolved"),
                ("/tmp/hrse2-1780-impl", ("vitalharmony/hrse", 1780), "resolved"),
                ("/home/u/HRSE2-lane3", None, "detached HEAD with no branch name")]

    def test_closed_issue_target_is_demoted_and_named(self):
        with patch("watch_lane_posts._issue_is_open",
                   side_effect=lambda repo, issue: issue != 568):
            kept = drop_closed_targets(self._rows())
        by_path = {path: (pair, reason) for path, pair, reason in kept}
        self.assertIsNone(by_path["/tmp/hf-568-impl"][0])
        self.assertIn("closed", by_path["/tmp/hf-568-impl"][1])
        self.assertIn("abandoned worktree", by_path["/tmp/hf-568-impl"][1])

    def test_open_issue_target_survives_untouched(self):
        with patch("watch_lane_posts._issue_is_open", return_value=True):
            kept = drop_closed_targets(self._rows())
        self.assertEqual(kept, self._rows())

    def test_already_unresolved_row_is_passed_through_not_re_asked(self):
        with patch("watch_lane_posts._issue_is_open", return_value=True) as is_open:
            drop_closed_targets([("/home/u/HRSE2-lane3", None, "detached HEAD")])
        is_open.assert_not_called()

    def test_closed_verdict_is_cached_so_the_belt_does_not_re_ask_every_cycle(self):
        rows = [("/tmp/hf-568-impl", ("vitalharmony/harmonic-forge", 568), "resolved")]
        with patch("watch_lane_posts._issue_is_open", return_value=False) as is_open:
            drop_closed_targets(rows)
            drop_closed_targets(rows)
            drop_closed_targets(rows)
        self.assertEqual(is_open.call_count, 1)


class EnumerateRepoRootsTests(unittest.TestCase):
    """harmonic-forge#590 preclose finding 3 and harmonic-forge#594: roots are
    NAMED, a root contributing nothing is never silent, and two spellings of
    one repository collapse to one identity."""

    def test_two_distinct_repos_are_unioned(self):
        with patch("watch_lane_posts._git_common_dir",
                   side_effect=["/a/.git", "/b/.git"]), \
             patch("watch_lane_posts.enumerate_worktrees",
                   side_effect=[["/a", "/tmp/a-1-impl"], ["/b"]]):
            self.assertEqual(enumerate_repo_roots(["/a", "/b"]),
                             ["/a", "/b", "/tmp/a-1-impl"])

    def test_no_roots_means_the_repo_containing_cwd(self):
        """The bare flag keeps its #590 meaning."""
        with patch("watch_lane_posts._git_common_dir",
                   return_value="/a/.git") as common, \
             patch("watch_lane_posts.enumerate_worktrees", return_value=["/a"]):
            self.assertEqual(enumerate_repo_roots([]), ["/a"])
        common.assert_called_once_with(None)

    def test_named_roots_do_not_also_enumerate_cwd(self):
        """AC1: the result must not depend on where the command was run."""
        with patch("watch_lane_posts._git_common_dir",
                   return_value="/a/.git") as common, \
             patch("watch_lane_posts.enumerate_worktrees", return_value=["/a"]):
            enumerate_repo_roots(["/a"])
        self.assertEqual([c.args[0] for c in common.call_args_list], ["/a"],
                         "CWD must not be enumerated when roots are named -- "
                         "that is the cwd dependence #594 removes")

    def test_two_spellings_of_one_repo_collapse_and_are_reported(self):
        """AC4: `~/harmonic-forge` is a symlink to the real checkout."""
        with patch("watch_lane_posts._git_common_dir", return_value="/real/.git"), \
             patch("watch_lane_posts.enumerate_worktrees", return_value=["/real"]), \
             patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(
                enumerate_repo_roots(["/home/u/hf", "/home/u/Projects/hf"]), ["/real"])
        self.assertIn("same repository", err.getvalue())

    def test_same_repo_is_enumerated_once_not_twice(self):
        with patch("watch_lane_posts._git_common_dir", return_value="/a/.git"), \
             patch("watch_lane_posts.enumerate_worktrees",
                   return_value=["/a"]) as enum:
            enumerate_repo_roots(["/a", "/a-sibling"])
        self.assertEqual(enum.call_count, 1)

    def test_named_root_that_is_not_a_repo_raises(self):
        """AC5: an asserted root contributing nothing is a typo, and arming a
        narrower belt than was asked for is what this protocol refuses."""
        with patch("watch_lane_posts._git_common_dir",
                   side_effect=["/a/.git", None]), \
             patch("watch_lane_posts.enumerate_worktrees", return_value=["/a"]):
            with self.assertRaises(RootNotARepo) as caught:
                enumerate_repo_roots(["/a", "/not/a/repo"])
        self.assertIn("/not/a/repo", str(caught.exception))

    def test_cwd_that_is_not_a_repo_only_warns(self):
        """Nobody asserted CWD was a repo, so it is not a typo -- warn, and
        say what to do instead."""
        with patch("watch_lane_posts._git_common_dir", return_value=None), \
             patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(enumerate_repo_roots([]), [])
        self.assertIn("not a git repo", err.getvalue())
        self.assertIn("--all-worktrees <path>", err.getvalue())

    def test_each_root_reports_its_own_contribution(self):
        """An aggregate count cannot show that one root added zero."""
        with patch("watch_lane_posts._git_common_dir",
                   side_effect=["/a/.git", "/b/.git"]), \
             patch("watch_lane_posts.enumerate_worktrees",
                   side_effect=[["/a", "/tmp/a-1-impl"], []]), \
             patch("sys.stderr", new_callable=io.StringIO) as err:
            enumerate_repo_roots(["/a", "/b"])
        self.assertIn("root /a: 2 worktree(s)", err.getvalue())
        self.assertIn("root /b: 0 worktree(s)", err.getvalue())


class GitCommonDirTests(unittest.TestCase):
    """AC4: repo identity must survive a symlinked path."""

    def test_symlinked_repo_resolves_to_the_real_common_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            (real / ".git").mkdir(parents=True)
            link = Path(tmp) / "link"
            link.symlink_to(real)
            completed = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=f"{link}/.git\n", stderr="")
            with patch("watch_lane_posts.subprocess.run", return_value=completed):
                self.assertEqual(watch_lane_posts._git_common_dir(str(link)),
                                 str(real / ".git"))

    def test_not_a_repo_is_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(watch_lane_posts._git_common_dir(tmp))


class BeltNeverSilentDocTests(unittest.TestCase):
    """harmonic-forge#590 preclose finding 4: the never-silent guarantee
    attributed Lane 1's belt to `--queue-for`, a branch it no longer enters."""

    def test_guarantee_does_not_claim_lane1_uses_queue_for_above(self):
        text = _SKILL_MD.read_text(encoding="utf-8")
        para = re.search(r"\*\*A monitor that never printed.*?\n\n",
                         text, re.DOTALL)
        self.assertIsNotNone(para, "the never-silent guarantee paragraph was not found")
        self.assertNotIn("every Lane 1 and Lane 3 command above", para.group(0),
                         "Lane 1's belt is worktrees-first and never enters the "
                         "--queue-for branch this sentence points at")

    def test_guarantee_covers_lane1s_belt_under_worktrees(self):
        text = _SKILL_MD.read_text(encoding="utf-8")
        para = re.search(r"\*\*A monitor that never printed.*?\n\n",
                         text, re.DOTALL)
        self.assertIn("Lane 1's belt", para.group(0))


class EveryLaneBeltDerivesItsRepoSetTests(unittest.TestCase):
    """harmonic-forge#596. Asserted PER LANE because #590/#594 fixed Lane 1 and
    left Lanes 2 and 3 carrying the same defects -- a guard written for one lane
    proves nothing about the other two, which is how that shipped.

    The property is DERIVATION, not a list. An earlier cut of this issue named
    four repos in the commands and pinned them with a test; that fixed the
    instance and made the wrong answer permanent, against R-0122's standing
    requirement that the repo set be derived. The manifest is the source."""

    _LANES = ("Lane 1", "Lane 2", "Lane 3")

    def _lane_block(self, lane: str) -> str:
        text = _SKILL_MD.read_text(encoding="utf-8")
        after = text.split(f"- **{lane}**", 1)
        self.assertEqual(len(after), 2, f"{lane}'s section was not found")
        for terminator in ("- **Lane 2**", "- **Lane 3**", "**A monitor that never"):
            if terminator in after[1]:
                return after[1].split(terminator, 1)[0]
        return after[1]

    def _commands(self, lane: str) -> list[str]:
        return re.findall(r"```\n(.*?)```", self._lane_block(lane), re.DOTALL)

    def test_every_lane_derives_its_repo_set_from_the_manifest(self):
        for lane in self._LANES:
            with self.subTest(lane=lane):
                joined = " ".join(self._commands(lane))
                self.assertIn("--account-repos", joined,
                              f"{lane} must derive its repo set (R-0122), not list it")

    def test_no_lane_command_hardcodes_a_repo(self):
        """The failure this replaces: naming repos fixed the instance and left
        'which repos?' a question someone answers correctly forever."""
        for lane in self._LANES:
            with self.subTest(lane=lane):
                joined = " ".join(self._commands(lane))
                self.assertNotIn("--repo vitalharmony/", joined)
                for hardcoded in ("~/Harmonic_Projects/HRSE2", "~/harmonic-forge ",
                                  "cymagraph-infra", "openclaw-projects"):
                    self.assertNotIn(hardcoded, joined,
                                     f"{lane} hardcodes {hardcoded!r}")

    def test_lane_2_keeps_queue_discovery_as_well_as_worktrees(self):
        """#596 preclose finding 1. Lane 2's inbound handoff has NO worktree --
        Lane 2 creates it only after picking the issue up -- so worktrees-only
        made every inbound handoff invisible, which is the belt's whole job for
        this lane. Lane 1's belt can be worktrees-only; that asymmetry is
        load-bearing and does not transfer."""
        joined = " ".join(self._commands("Lane 2"))
        self.assertIn("--all-worktrees", joined)
        self.assertIn("--queue-for l2", joined)

    def test_every_lane_command_is_a_single_unwrapped_line(self):
        """A backslash-continued command is not copy-pasteable, and these are
        armed verbatim by the skill."""
        for lane in self._LANES:
            with self.subTest(lane=lane):
                for cmd in self._commands(lane):
                    self.assertNotIn("\\\n", cmd)

    def test_no_lane_command_names_a_static_worktree_path(self):
        """A hardcoded worktree list is what #590 removed; it goes stale the
        moment an ephemeral /tmp checkout appears, and silently."""
        for lane in self._LANES:
            with self.subTest(lane=lane):
                for cmd in self._commands(lane):
                    self.assertNotIn("--worktrees ", cmd)

    def test_the_suspenders_section_arms_no_separate_lane1_command(self):
        """harmonic-forge#640: Check 2 used to arm its own `--sweep-for l1`
        command outside any lane bullet, so the per-lane guard above never
        reached it -- that command is retired, and Check 2 now points back at
        the belt's own `--all-worktrees --queue-for l1` (already covered by
        `test_every_lane_derives_its_repo_set_from_the_manifest`) rather than
        repeating a second, unbounded one."""
        text = _SKILL_MD.read_text(encoding="utf-8")
        suspenders_section = text.split("## The suspenders", 1)[1].split("## Role: Lane 1", 1)[0]
        self.assertNotIn("--sweep-for l1", suspenders_section,
                         "the repo-wide sweep is retired for Lane 1; no command "
                         "arming it should remain in the suspenders section")


class DiscoverQueueFailsClosedPerIssueTests(unittest.TestCase):
    """harmonic-forge#602 — found by an out-of-family (Codex/gpt-5.6-sol)
    review of the design assessment, after four in-family passes missed it.

    `_fetch_all_comments` returns None on a FAILED fetch. `discover_queue`
    consumed that as `or ()` and still reported `fetch_ok=True`, so
    `queue_cycle` counted the repo as reporting and retracted the issue with
    `left-queue-for-<lane>` -- telling the lane the ball moved on because one
    comment fetch hit a rate limit."""

    def test_one_issue_comment_fetch_failure_marks_the_repo_unreliable(self):
        with patch("watch_lane_posts._fetch_all_comments", return_value=None):
            queued, fetch_ok = discover_queue("vitalharmony/hrse", "l3", {1530})
        self.assertFalse(fetch_ok, "a failed comment fetch must not report success")
        self.assertEqual(queued, {})

    def test_a_genuinely_empty_comment_list_still_reports_success(self):
        """`[]` means zero comments and must stay distinguishable from None --
        otherwise the fix trades a false retraction for a stuck queue."""
        with patch("watch_lane_posts._fetch_all_comments", return_value=[]):
            queued, fetch_ok = discover_queue("vitalharmony/hrse", "l3", {1530})
        self.assertTrue(fetch_ok)
        self.assertEqual(queued, {})

    def test_queue_cycle_does_not_retract_on_an_issue_level_failure(self):
        """The end-to-end property, with `discover_queue` NOT mocked.

        harmonic-forge#602 preclose finding: the first version of this test
        patched `discover_queue` -- the unit under change -- so it passed with
        the entire fix reverted. It verified `queue_cycle`'s carry-forward
        against a value the test itself supplied. Patching one level lower, at
        `_fetch_all_comments`, is what connects the two halves."""
        last = {("vitalharmony/hrse", 1530): "ready-for-l3"}
        with patch("watch_lane_posts._fetch_all_comments", return_value=None):
            queue, lines, ok = watch_lane_posts.queue_cycle(
                ["vitalharmony/hrse"], "l3", last, "2026-09-10T00:00:00Z",
                candidate_pairs={("vitalharmony/hrse", 1530)})
        self.assertEqual(queue, last, "the prior queue must carry forward")
        self.assertEqual(ok, set(), "a failed repo must not be counted as reporting")
        self.assertFalse([line for line in lines if "left-queue" in line],
                         f"a transient failure must not retract: {lines!r}")

    def test_a_still_queued_issue_is_not_retracted_and_a_checked_gone_one_is(self):
        """The fix must not buy safety by never retracting anything: an
        issue this cycle actually CHECKED (its number is in candidate_pairs)
        and found superseded still retracts."""
        last = {("vitalharmony/hrse", 1530): "ready-for-l3",
                ("vitalharmony/hrse", 1600): "ready-for-l3"}
        queued_body = "body\n<!-- l1-post v1; kind=ready-for-l3; posted-by=LANE-unset -->"
        superseded = [
            {"body": queued_body},
            {"body": "## Lane 3 Gate Results — PASS"},
        ]
        def fake_comments(repo, issue):
            return [{"body": queued_body}] if issue == 1530 else superseded
        with patch("watch_lane_posts._fetch_all_comments", side_effect=fake_comments):
            queue, lines, ok = watch_lane_posts.queue_cycle(
                ["vitalharmony/hrse"], "l3", last, "2026-09-10T00:00:00Z",
                candidate_pairs={("vitalharmony/hrse", 1530),
                                 ("vitalharmony/hrse", 1600)})
        self.assertEqual(ok, {"vitalharmony/hrse"})
        self.assertIn(("vitalharmony/hrse", 1530), queue)
        self.assertNotIn(("vitalharmony/hrse", 1600), queue)
        self.assertIn("vitalharmony/hrse#1600 left-queue-for-l3", lines)

    def test_a_queued_issue_whose_candidate_disappears_carries_forward_not_retracted(self):
        """harmonic-forge#686 preclose finding 2. 1600 was queued last cycle
        but its worktree (or --issues) no longer names it this cycle -- it
        is simply not in `candidate_pairs`, so `discover_queue` never looked
        at it. That must read as "unknown", the same as a failed fetch, not
        as "verified gone" -- a worktree disappearing must not silently
        retract a still-live marker."""
        last = {("vitalharmony/hrse", 1530): "ready-for-l3",
                ("vitalharmony/hrse", 1600): "ready-for-l3"}
        body = "body\n<!-- l1-post v1; kind=ready-for-l3; posted-by=LANE-unset -->"
        with patch("watch_lane_posts._fetch_all_comments",
                   return_value=[{"body": body}]):
            queue, lines, ok = watch_lane_posts.queue_cycle(
                ["vitalharmony/hrse"], "l3", last, "2026-09-10T00:00:00Z",
                candidate_pairs={("vitalharmony/hrse", 1530)})
        self.assertEqual(ok, {"vitalharmony/hrse"})
        self.assertIn(("vitalharmony/hrse", 1530), queue)
        self.assertIn(("vitalharmony/hrse", 1600), queue,
                       "an uninspected candidate must carry forward, not vanish")
        self.assertFalse([l for l in lines if "left-queue" in l],
                          f"an uninspected candidate must not retract: {lines!r}")


class RecordedOnlyCandidateCarryForwardTests(unittest.TestCase):
    """harmonic-forge#691 preclose finding 2. The worktree-scan carry-forward
    above (`test_a_queued_issue_whose_candidate_disappears_carries_forward_
    not_retracted`) is correct for a candidate set derived from a partial
    scan. It is WRONG for a belt whose candidate set is `read_queue_
    candidates` alone (Lane 3's canonical belt: `--queue-for l3`, no
    `--worktrees`/`--issues`/`--all-worktrees`) -- there, that source is a
    full re-read of the candidates directory every tick, so an issue's
    absence from it IS the decisive "no longer queue-eligible" signal, not
    an artifact of a partial scan. `recorded_only=True` is the caller's
    (arm-time) declaration of that property; this reproduces the reporter's
    exact 3-tick repro end to end, `discover_queue` unmocked."""

    _READY = "body\n<!-- l1-post v1; kind=ready-for-l3; posted-by=LANE-unset -->"

    def test_ineligible_recorded_candidate_leaves_queue_not_carried_forward(self):
        """Tick 1: 1530 is a candidate (ready-for-l3 recorded) and checks out
        live -> queued. Tick 2: the file behind it was overwritten with an
        ineligible kind (Lane 3 posted its own gate-result) -- simulated
        here by the issue simply no longer appearing in `candidate_pairs`,
        exactly what `read_queue_candidates` would now return. With
        `recorded_only=True` this must NOT carry forward; it must leave the
        queue."""
        last: dict = {}
        with patch("watch_lane_posts._fetch_all_comments",
                   return_value=[{"body": self._READY}]):
            queue1, lines1, ok1 = watch_lane_posts.queue_cycle(
                ["vitalharmony/hrse"], "l3", last, "2026-09-10T00:00:00Z",
                candidate_pairs={("vitalharmony/hrse", 1530)},
                recorded_only=True)
        self.assertEqual(ok1, {"vitalharmony/hrse"})
        self.assertIn(("vitalharmony/hrse", 1530), queue1)
        self.assertIn("vitalharmony/hrse#1530 queued-for-l3 kind=ready-for-l3 owes=spec", lines1)

        # Tick 2: 1530 no longer a recorded candidate at all (file overwritten
        # with a non-queue-eligible kind, e.g. Lane 3's own gate-result).
        with patch("watch_lane_posts._fetch_all_comments",
                   return_value=[{"body": self._READY}]):
            queue2, lines2, ok2 = watch_lane_posts.queue_cycle(
                ["vitalharmony/hrse"], "l3", queue1, "2026-09-10T00:05:00Z",
                candidate_pairs=set(),
                recorded_only=True)
        self.assertEqual(ok2, {"vitalharmony/hrse"})
        self.assertNotIn(("vitalharmony/hrse", 1530), queue2,
                          "a recorded-only belt must not carry an ineligible "
                          "candidate forward indefinitely")
        self.assertIn("vitalharmony/hrse#1530 left-queue-for-l3", lines2)

        # Tick 3: a genuine SECOND ready-for-l3 is recorded on the same
        # issue (e.g. after a fix-and-retest cycle). It must be queued and
        # emit a line -- not suppressed as a duplicate of the stale marker
        # that was correctly dropped at tick 2.
        with patch("watch_lane_posts._fetch_all_comments",
                   return_value=[{"body": self._READY}]):
            queue3, lines3, ok3 = watch_lane_posts.queue_cycle(
                ["vitalharmony/hrse"], "l3", queue2, "2026-09-10T00:10:00Z",
                candidate_pairs={("vitalharmony/hrse", 1530)},
                recorded_only=True)
        self.assertEqual(ok3, {"vitalharmony/hrse"})
        self.assertIn(("vitalharmony/hrse", 1530), queue3)
        self.assertIn("vitalharmony/hrse#1530 queued-for-l3 kind=ready-for-l3 owes=spec", lines3,
                       "a genuine re-post must not be suppressed as a duplicate "
                       "of a marker that was already dropped from the queue")

    def test_default_recorded_only_false_preserves_worktree_ambiguity(self):
        """`recorded_only` defaults to `False` -- every existing worktree/
        `--issues`-derived belt keeps carrying an uninspected candidate
        forward exactly as before (see the sibling test above this class,
        `test_a_queued_issue_whose_candidate_disappears_carries_forward_
        not_retracted`, which asserts the old behavior with no
        `recorded_only` argument at all)."""
        last = {("vitalharmony/hrse", 1600): "ready-for-l3"}
        with patch("watch_lane_posts._fetch_all_comments",
                   return_value=[{"body": self._READY}]):
            queue, lines, ok = watch_lane_posts.queue_cycle(
                ["vitalharmony/hrse"], "l3", last, "2026-09-10T00:00:00Z",
                candidate_pairs=set())
        self.assertIn(("vitalharmony/hrse", 1600), queue,
                       "recorded_only=False (the default) must still carry "
                       "an uninspected worktree-sourced candidate forward")
        self.assertFalse([l for l in lines if "left-queue" in l])

    def _fetch_failed_cycle(self, last, candidate_pairs, recorded_only, closed):
        """harmonic-forge#1834: drive the fetch-failed branch -- the repo's
        read fails with nothing read -- with `closed_marked` pinned, so no
        test reads the machine's real candidates directory."""
        with patch("watch_lane_posts.discover_queue", return_value=({}, False)), \
             patch("watch_lane_posts.belt_candidates.closed_marked",
                   return_value=closed):
            return watch_lane_posts.queue_cycle(
                ["vitalharmony/hrse"], "l3", last, "2026-09-10T00:00:00Z",
                candidate_pairs=candidate_pairs, recorded_only=recorded_only)

    def test_fetch_failed_drops_closed_marked_unchecked_issue(self):
        """AC1/AC3 first bullet: a failed read does not carry forward an
        unchecked issue whose candidate carries a live closed mark."""
        last = {("vitalharmony/hrse", 1600): "ready-for-l3"}
        queue, lines, ok = self._fetch_failed_cycle(
            last, set(), recorded_only=False, closed=True)
        self.assertEqual(ok, set())
        self.assertNotIn(("vitalharmony/hrse", 1600), queue,
                         "a closed-marked issue must not ride a failed read forward")
        self.assertIn("vitalharmony/hrse#1600 left-queue-for-l3", lines)

    def test_fetch_failed_drops_recorded_only_absent_issue(self):
        """AC1/AC3 second bullet: on a recorded-only belt a failed read does
        not carry forward an issue absent from the candidate set."""
        last = {("vitalharmony/hrse", 1600): "ready-for-l3"}
        queue, lines, ok = self._fetch_failed_cycle(
            last, set(), recorded_only=True, closed=False)
        self.assertEqual(ok, set())
        self.assertNotIn(("vitalharmony/hrse", 1600), queue,
                         "a recorded-only belt must not carry an absent "
                         "candidate forward on a failed read")
        self.assertIn("vitalharmony/hrse#1600 left-queue-for-l3", lines)

    def test_fetch_failed_keeps_checked_unread_open_issue(self):
        """AC2/AC3 third bullet: an issue the cycle meant to check but could
        not read, still open, carries forward with no retraction
        (harmonic-forge#1564's per-item rule)."""
        last = {("vitalharmony/hrse", 1530): "ready-for-l3"}
        queue, lines, ok = self._fetch_failed_cycle(
            last, {("vitalharmony/hrse", 1530)}, recorded_only=True, closed=False)
        self.assertEqual(ok, set())
        self.assertIn(("vitalharmony/hrse", 1530), queue,
                      "a checked-but-unread open issue must carry forward")
        self.assertFalse([l for l in lines if "left-queue" in l],
                         f"a checked-but-unread issue must not retract: {lines!r}")

    def test_fetch_failed_drops_checked_closed_marked_issue(self):
        """harmonic-forge#1834 preclose pass 1: a checked issue whose read came
        back closed lands in neither `read` nor `retired`; when another
        issue's read fails, this cycle's closed read still drops it and emits
        the retraction line, as the success branch does. The read is real
        (`discover_queue` runs, `_issue_meta` answers closed), so the test
        pins the behavior, not the closed mark standing in for it."""
        last = {("vitalharmony/hrse", 1600): "ready-for-l3"}

        def meta(repo, issue):
            return ("closed", set()) if issue == 1600 else ("open", set())
        with patch("watch_lane_posts._issue_meta", side_effect=meta), \
             patch("watch_lane_posts._fetch_all_comments", return_value=None), \
             patch("watch_lane_posts.belt_candidates.retire_candidate"), \
             patch("watch_lane_posts._retire_imc"), \
             patch("watch_lane_posts.belt_candidates.closed_marked", return_value=True):
            queue, lines, ok = watch_lane_posts.queue_cycle(
                ["vitalharmony/hrse"], "l3", last, "2026-09-10T00:00:00Z",
                candidate_pairs={("vitalharmony/hrse", 1600), ("vitalharmony/hrse", 1601)},
                recorded_only=False)
        self.assertEqual(ok, set())
        self.assertNotIn(("vitalharmony/hrse", 1600), queue,
                         "a checked closed-marked issue must not ride a failed read forward")
        self.assertIn("vitalharmony/hrse#1600 left-queue-for-l3", lines)


class CommentWatchCycleTests(unittest.TestCase):
    """harmonic-forge#599 preclose finding: every behavior AC1/AC3/AC4/AC6 name
    lived inside `while True:` with no seam, so six mutations of it -- including
    advance-on-failure, the exact regression AC6 names -- left the suite green.
    These drive `comment_watch_cycle` directly."""

    NOW = "2026-09-10T12:00:00Z"
    HANDOFF = ("## Handoff\n\n<!-- l1-post v1; kind=handoff; posted-by=LANE1 -->")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.wm = Watermarks(root / "wm")
        self.seen = SeenSet(root / "seen.tsv")
        self.primed = set()
        self.target = [("vitalharmony/hrse", 1530)]
        self.key = watch_lane_posts._wm_key("vitalharmony/hrse", 1530)

    def tearDown(self):
        self.tmp.cleanup()

    def _cycle(self, comments, now=None, allow_priming=True, promote=True,
                fetch=None):
        deferred = []
        with patch("watch_lane_posts._fetch_comments",
                   **({"side_effect": fetch} if fetch else {"return_value": comments})):
            lines, _fetch_failed = watch_lane_posts.comment_watch_cycle(
                self.target, {"l1"}, now or self.NOW,
                self.wm, self.seen, self.primed, allow_priming=allow_priming,
                deferred_advances=deferred)
        if promote:
            # What `main()` does (harmonic-forge#697): the real delivery path.
            watch_lane_posts.deliver_comment_lines(
                lines, self.seen, self.wm, deferred, out=io.StringIO())
        return lines

    @staticmethod
    def _announced(lines):
        """Live announcements only -- not the AC4 'PRIMED at first arm' line."""
        return [l for l in lines if "PRIMED at first arm" not in l]

    def test_another_lanes_post_refreshes_the_task_list_even_when_filtered(self):
        """harmonic-forge#1221: a Lane 1 handoff seen by a Lane 2 belt that does
        not watch l1 is dropped from the lines, but still reaches the
        task-list marker helper, before any filter."""
        comment = {"id": 91, "body": self.HANDOFF, "created_at": "2026-09-10T11:59:00Z"}
        with patch("watch_lane_posts._fetch_comments", return_value=[comment]), \
                patch.object(watch_lane_posts._tasklist_owed, "record_if_stale") as rec:
            watch_lane_posts.comment_watch_cycle(
                self.target, {"l3"}, self.NOW, self.wm, self.seen, self.primed,
                self_lane="l2")
        rec.assert_called_once()
        self.assertEqual(rec.call_args.args[:2], ("vitalharmony/hrse", 1530))
        self.assertEqual(rec.call_args.args[3], "2026-09-10T11:59:00Z")

    def test_this_lanes_own_post_never_reaches_the_task_list_helper(self):
        """harmonic-forge#1221 AC3."""
        comment = {"id": 92, "body": self.HANDOFF, "created_at": "2026-09-10T11:59:00Z"}
        with patch("watch_lane_posts._fetch_comments", return_value=[comment]), \
                patch.object(watch_lane_posts._tasklist_owed, "record_if_stale") as rec:
            watch_lane_posts.comment_watch_cycle(
                self.target, {"l2"}, self.NOW, self.wm, self.seen, self.primed,
                self_lane="l1")
        rec.assert_not_called()

    def test_a_raising_task_list_helper_never_breaks_the_tick(self):
        """harmonic-forge#1221 AC6."""
        comment = {"id": 93, "body": self.HANDOFF, "created_at": "2026-09-10T11:59:00Z"}
        with patch("watch_lane_posts._fetch_comments", return_value=[comment]), \
                patch.object(watch_lane_posts._tasklist_owed, "record_if_stale",
                             side_effect=RuntimeError("boom")):
            lines, fetch_failed = watch_lane_posts.comment_watch_cycle(
                self.target, {"l1"}, self.NOW, self.wm, self.seen, self.primed,
                self_lane="l2")
        self.assertFalse(fetch_failed)
        self.assertTrue(lines, "the event must still be emitted when the marker step raises")

    def test_a_failed_tasklist_import_is_named_on_stderr(self):
        """harmonic-forge#1221 AC6 (pass-1 survivor 1)."""
        code = ("import sys; sys.modules['tasklist_owed'] = None; "
                "sys.path.insert(0, 'tools/gh'); import watch_lane_posts; "
                "print(watch_lane_posts._tasklist_owed)")
        done = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True,
                              text=True, cwd=Path(__file__).resolve().parents[2])
        self.assertEqual(done.stdout.strip(), "None")
        self.assertIn("task-list markers off", done.stderr)

    def test_a_broken_tasklist_module_is_named_and_the_belt_still_loads(self):
        """harmonic-forge#1221 AC6 (pass-2 survivor 1): a module that raises a
        non-ImportError at import turns markers off; it never stops the belt."""
        with tempfile.TemporaryDirectory() as scratch:
            (Path(scratch) / "tasklist_owed.py").write_text("raise RuntimeError('broken')\n")
            root = Path(__file__).resolve().parents[2]
            code = ("import sys, importlib.util; "
                    f"spec = importlib.util.spec_from_file_location('tasklist_owed', {str(Path(scratch) / 'tasklist_owed.py')!r}); "
                    "mod = importlib.util.module_from_spec(spec); "
                    "sys.meta_path.insert(0, type('F', (), {'find_spec': staticmethod("
                    "lambda n, p=None, t=None: spec if n == 'tasklist_owed' else None)})()); "
                    f"sys.path.insert(0, {str(root / 'tools/gh')!r}); import watch_lane_posts; "
                    "print(watch_lane_posts._tasklist_owed)")
            done = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True,
                                  text=True, cwd=root)
        self.assertEqual(done.stdout.strip(), "None", done.stderr)
        self.assertIn("task-list markers off", done.stderr)

    def test_a_failed_fetch_reports_fetch_failed_true(self):
        """harmonic-forge#638 preclose finding 2 -- 'I do not know' must never
        read as 'nothing found' for backoff purposes."""
        with patch("watch_lane_posts._fetch_comments", return_value=None):
            _lines, fetch_failed = watch_lane_posts.comment_watch_cycle(
                self.target, {"l1"}, self.NOW, self.wm, self.seen, self.primed)
        self.assertTrue(fetch_failed)

    def test_a_successful_fetch_reports_fetch_failed_false(self):
        with patch("watch_lane_posts._fetch_comments", return_value=[]):
            _lines, fetch_failed = watch_lane_posts.comment_watch_cycle(
                self.target, {"l1"}, self.NOW, self.wm, self.seen, self.primed)
        self.assertFalse(fetch_failed)

    def test_a_failed_fetch_does_not_advance_the_watermark(self):
        """AC1/AC6, and mutation M1 -- the exact regression this issue is about."""
        self.wm.advance("vitalharmony", self.key,
                        watch_lane_posts._parse_iso("2026-09-10T10:00:00Z"))
        before = self.wm.get("vitalharmony", self.key)
        self._cycle(None)
        self.assertEqual(self.wm.get("vitalharmony", self.key), before,
                         "a failed fetch must hold the watermark")

    def test_a_thread_short_after_its_retry_holds_the_watermark_and_is_emitted_later(self):
        """harmonic-forge#1830 AC2: the thread read stays one comment short after its
        refreshed re-read (count 2, one comment listed twice). The real
        `_fetch_all_comments` runs under a faked `conditional_get`. The cycle must
        report fetch_failed and hold the watermark, so the handoff missing from the
        short read is announced on the next cycle well past the overlap window, once
        the thread reads whole."""
        _etag_cache = watch_lane_posts._etag_cache
        old = {"id": 90, "body": "note", "created_at": "2026-09-10T09:00:00Z",
               "updated_at": "2026-09-10T09:00:00Z"}
        handoff = {"id": 91, "body": self.HANDOFF, "created_at": "2026-09-10T11:59:00Z",
                   "updated_at": "2026-09-10T11:59:00Z"}
        thread = {"comments": [old]}

        def cond(account, path, counter=None):
            if "/comments" in path:
                return _etag_cache.Response(200, json.dumps(thread["comments"]), False)
            return _etag_cache.Response(200, json.dumps(
                {"state": "open", "labels": [], "milestone": None, "comments": 2}), False)

        def cycle(now):
            deferred = []
            watch_lane_posts._reset_tick_reads()
            # The module stubs `_issue_meta` (no count); the real issue read is what
            # records the comment count this test is about.
            with patch.object(_etag_cache, "conditional_get", side_effect=cond), \
                    patch.object(watch_lane_posts, "_issue_meta", watch_lane_posts._read_issue_meta), \
                    contextlib.redirect_stderr(io.StringIO()):
                lines, failed = watch_lane_posts.comment_watch_cycle(
                    self.target, {"l1"}, now, self.wm, self.seen, self.primed,
                    deferred_advances=deferred)
            watch_lane_posts.deliver_comment_lines(
                lines, self.seen, self.wm, deferred, out=io.StringIO())
            return lines, failed

        held = watch_lane_posts._parse_iso("2026-09-10T10:00:00Z")
        self.wm.advance("vitalharmony", self.key, held)
        lines, failed = cycle(self.NOW)
        self.assertTrue(failed, "a short thread is a failed read")
        self.assertEqual(lines, [])
        self.assertEqual(self.wm.get("vitalharmony", self.key), held,
                         "a short thread must hold the watermark")
        thread["comments"] = [old, handoff]
        later, failed = cycle("2026-09-10T18:00:00Z")
        self.assertFalse(failed)
        self.assertTrue(any("handoff" in ln for ln in self._announced(later)), later)

    def test_a_page_shift_holds_the_watermark_and_the_settled_read_emits_the_handoff(self):
        """harmonic-forge#1833 AC4: a 101-comment thread whose handoff is c101. While
        cycle 1 reads it, c5 is deleted and c102 added after page 1, so pass 1 is the
        right length (101) with the handoff missing. The cycle must fail and hold the
        watermark; cycle 2 reads the settled thread and announces the handoff."""
        _etag_cache = watch_lane_posts._etag_cache

        def note(i, at="2026-09-10T09:00:00Z"):
            return {"id": i, "body": f"note {i}", "created_at": at, "updated_at": at}
        handoff = {"id": 101, "body": self.HANDOFF, "created_at": "2026-09-10T11:59:00Z",
                   "updated_at": "2026-09-10T11:59:00Z"}
        before = [note(i) for i in range(1, 101)] + [handoff]
        settled = ([note(i) for i in range(1, 5)] + [note(i) for i in range(6, 101)]
                   + [handoff, note(102, "2026-09-10T12:00:00Z")])
        state = {"reads": 0, "shift": True}

        def cond(account, path, counter=None):
            if "/comments" in path:
                n = int(path.rsplit("page=", 1)[1])
                state["reads"] += 1
                thread = before if state["shift"] and state["reads"] == 1 else settled
                return _etag_cache.Response(
                    200, json.dumps(thread[(n - 1) * 100:n * 100]), False)
            return _etag_cache.Response(200, json.dumps(
                {"state": "open", "labels": [], "milestone": None, "comments": 101}), False)

        def cycle(now):
            deferred = []
            state["reads"] = 0
            watch_lane_posts._reset_tick_reads()
            with patch.object(_etag_cache, "conditional_get", side_effect=cond), \
                    patch.object(watch_lane_posts, "_issue_meta", watch_lane_posts._read_issue_meta), \
                    contextlib.redirect_stderr(io.StringIO()):
                lines, failed = watch_lane_posts.comment_watch_cycle(
                    self.target, {"l1"}, now, self.wm, self.seen, self.primed,
                    deferred_advances=deferred)
            watch_lane_posts.deliver_comment_lines(
                lines, self.seen, self.wm, deferred, out=io.StringIO())
            return lines, failed

        held = watch_lane_posts._parse_iso("2026-09-10T10:00:00Z")
        self.wm.advance("vitalharmony", self.key, held)
        lines, failed = cycle(self.NOW)
        self.assertTrue(failed, "a thread that moved during its read is a failed read")
        self.assertEqual(lines, [])
        self.assertEqual(self.wm.get("vitalharmony", self.key), held,
                         "a moved thread must hold the watermark")
        state["shift"] = False
        later, failed = cycle("2026-09-10T18:00:00Z")
        self.assertFalse(failed)
        self.assertTrue(any("handoff" in ln for ln in self._announced(later)), later)

    def test_a_successful_fetch_advances_the_watermark(self):
        self._cycle([])
        self.assertEqual(self.wm.get("vitalharmony", self.key),
                         watch_lane_posts._parse_iso(self.NOW))

    def test_the_missed_window_is_re_read_next_cycle(self):
        """AC6's second half: after a failure, the next query still starts from
        the held watermark, so the comment that was missed is fetched again."""
        self.wm.advance("vitalharmony", self.key,
                        watch_lane_posts._parse_iso("2026-09-10T10:00:00Z"))
        self._cycle(None)
        seen_since = {}
        def capture(repo, issue, since):
            seen_since["since"] = since
            return []
        with patch("watch_lane_posts._fetch_comments", side_effect=capture):
            watch_lane_posts.comment_watch_cycle(
                self.target, {"l1"}, self.NOW, self.wm, self.seen, self.primed)
        self.assertLessEqual(seen_since["since"], "2026-09-10T10:00:00Z",
                             "the re-read must cover the window the failure missed")

    def test_the_query_applies_overlap(self):
        """AC3, mutation M2."""
        self.wm.advance("vitalharmony", self.key,
                        watch_lane_posts._parse_iso("2026-09-10T11:59:00Z"))
        got = {}
        def capture(repo, issue, since):
            got["since"] = since
            return []
        with patch("watch_lane_posts._fetch_comments", side_effect=capture):
            watch_lane_posts.comment_watch_cycle(
                self.target, {"l1"}, self.NOW, self.wm, self.seen, self.primed)
        self.assertLess(got["since"], "2026-09-10T11:59:00Z",
                        "the query must start before the watermark (overlap)")

    def test_first_cycle_primes_and_does_not_announce(self):
        """AC4, mutation M5."""
        lines = self._cycle([{"id": "1", "body": self.HANDOFF}])
        self.assertEqual(self._announced(lines), [])
        self.assertEqual(self.seen.status("1"), SeenSet.PRIMED)

    def test_second_cycle_announces(self):
        """Mutation M4 -- priming must not be permanent."""
        self._cycle([{"id": "1", "body": self.HANDOFF}])
        lines = self._cycle([{"id": "2", "body": self.HANDOFF}])
        self.assertEqual(len(lines), 1)
        self.assertIn("vitalharmony/hrse#1530", lines[0])
        self.assertEqual(self.seen.status("2"), SeenSet.EMITTED)

    def test_an_already_seen_comment_is_not_re_announced(self):
        """Mutations M3/M6 -- what makes overlap affordable."""
        self._cycle([{"id": "1", "body": self.HANDOFF}])
        self._cycle([{"id": "2", "body": self.HANDOFF}])
        again = self._cycle([{"id": "2", "body": self.HANDOFF}])
        self.assertEqual(again, [], "overlap re-delivers; the seen-set dedups")

    def test_priming_is_per_target_so_a_failed_first_fetch_still_primes(self):
        """Preclose finding: a scalar `priming` cleared once per cycle meant a
        target whose first fetch failed never primed, then replayed its whole
        overlap window as new -- priming inverted into what it prevents."""
        self._cycle(None)                       # cycle 1 fails for this target
        self.assertNotIn("vitalharmony/hrse#1530", self.primed)
        lines = self._cycle([{"id": "1", "body": self.HANDOFF}])
        self.assertEqual(self._announced(lines), [],
                         "the first SUCCESSFUL cycle must still prime")

    def test_what_priming_suppressed_is_named_not_counted(self):
        """The overlap window reaches backwards into live work, so priming can
        swallow a handoff posted moments before arming. A count cannot tell the
        operator that happened."""
        with patch("sys.stderr", new_callable=io.StringIO) as err:
            self._cycle([{"id": "1", "body": self.HANDOFF}])
        out = err.getvalue()
        self.assertIn("SUPPRESSED", out)
        self.assertIn("vitalharmony/hrse#1530", out)

    def _thread(self, owed_at: str, size: int = 35):
        """A >30-comment thread with one owed marker at `owed_at`, served the
        way the REST `since=` filter does: only comments at or after `since`."""
        thread = [{"id": str(100 + n), "body": "chatter",
                   "created_at": f"2026-09-10T0{n % 10}:00:00Z"} for n in range(size)]
        thread.append({"id": "7029911999", "body": self.HANDOFF, "created_at": owed_at,
                       "html_url": "https://github.com/vitalharmony/hrse/issues/1530#issuecomment-7029911999"})
        asked = {}

        def fetch(repo, issue, since):
            asked["since"] = since
            return [c for c in thread if c["created_at"] >= since]
        return fetch, asked

    def test_an_owed_post_from_before_first_arm_is_named_at_first_arm(self):
        """harmonic-forge#1469 AC2 (hrse#1810's shape): an owed marker posted
        hours before the belt's first arm, on a thread past one page, must reach
        the first-arm PRIMED line. The first-arm fetch used to start 15 minutes
        back, so it was never fetched and nothing named it."""
        fetch, asked = self._thread(owed_at="2026-09-10T10:00:00Z")   # NOW - 2 h
        with patch("sys.stderr", new_callable=io.StringIO):
            lines = self._cycle(None, fetch=fetch)
        primed = [l for l in lines if "PRIMED at first arm" in l]
        self.assertEqual(len(primed), 1, lines)
        self.assertIn("issuecomment-7029911999", primed[0])
        self.assertLessEqual(asked["since"], "2026-09-10T10:00:00Z")

    def test_a_rearmed_belt_names_a_new_targets_owed_post_without_announcing_it(self):
        """harmonic-forge#1469 sticky-wicket REFORGE, required test 2: on a
        re-armed belt (priming off process-wide) a target seen for the first
        time is still primed and read back to the horizon, so a 3 h-old owed
        post is named on the PRIMED line and not announced as live."""
        fetch, asked = self._thread(owed_at="2026-09-10T09:00:00Z")
        with patch("sys.stderr", new_callable=io.StringIO):
            lines = self._cycle(None, fetch=fetch, allow_priming=False)
        self.assertEqual(asked["since"], "2026-09-09T12:00:00Z")
        self.assertEqual(self._announced(lines), [])
        primed = [l for l in lines if "PRIMED at first arm" in l]
        self.assertEqual(len(primed), 1, lines)
        self.assertIn("issuecomment-7029911999", primed[0])
        self.assertEqual(self.seen.status("7029911999"), SeenSet.PRIMED)

    def test_a_rearmed_belt_never_announces_a_first_sight_marker_as_live(self):
        """Required test 3 (the pass-1 survivor): on a re-armed belt, a marker
        from before first sight (here 10 h old, the kind that may already have
        been acted on) is primed, never announced, even with the wide read."""
        fetch, _asked = self._thread(owed_at="2026-09-10T02:00:00Z")
        with patch("sys.stderr", new_callable=io.StringIO):
            lines = self._cycle(None, fetch=fetch, allow_priming=False)
        self.assertEqual(self._announced(lines), [])

    def test_an_unreadable_watermark_is_not_first_sight(self):
        """Reforge preclose pass 1: a watermark file that exists but cannot be
        read means the target WAS read before. On a re-armed belt its owed post
        is read from the horizon and announced live (the seen-set dedups what
        was handled), never silently primed."""
        self.wm.advance("vitalharmony", self.key, watch_lane_posts._parse_iso("2026-09-10T11:50:00Z"))
        self.wm._path("vitalharmony", self.key).write_text("", encoding="utf-8")
        fetch, asked = self._thread(owed_at="2026-09-10T10:00:00Z")
        with patch("sys.stderr", new_callable=io.StringIO):
            lines = self._cycle(None, fetch=fetch, allow_priming=False)
        self.assertEqual(asked["since"], "2026-09-09T12:00:00Z")
        self.assertEqual(len(self._announced(lines)), 1, lines)
        self.assertEqual([l for l in lines if "PRIMED at first arm" in l], [])
        self.assertNotEqual(self.seen.status("7029911999"), SeenSet.PRIMED)

    def test_an_unreadable_watermark_on_a_fresh_belt_still_primes(self):
        """Reforge preclose pass 2: on a FRESH belt (allow_priming on) an
        unreadable watermark primes as main did, so a 24 h read never turns
        a target's whole recent history into live announcements."""
        self.wm.advance("vitalharmony", self.key, watch_lane_posts._parse_iso("2026-09-10T11:50:00Z"))
        self.wm._path("vitalharmony", self.key).write_text("", encoding="utf-8")
        fetch, asked = self._thread(owed_at="2026-09-10T10:00:00Z")
        with patch("sys.stderr", new_callable=io.StringIO):
            lines = self._cycle(None, fetch=fetch, allow_priming=True)
        self.assertEqual(asked["since"], "2026-09-09T12:00:00Z")
        self.assertEqual(self._announced(lines), [])
        primed = [l for l in lines if "PRIMED at first arm" in l]
        self.assertEqual(len(primed), 1, lines)
        self.assertIn("issuecomment-7029911999", primed[0])
        self.assertEqual(self.seen.status("7029911999"), SeenSet.PRIMED)

    def test_a_watermarked_target_on_a_rearmed_belt_reads_narrow_and_announces_live(self):
        """Required test 4 (the #697 guard): a target with a watermark never
        takes the first-sight branch."""
        self.wm.advance("vitalharmony", self.key, watch_lane_posts._parse_iso("2026-09-10T11:50:00Z"))
        fetch, asked = self._thread(owed_at="2026-09-10T11:55:00Z")
        lines = self._cycle(None, fetch=fetch, allow_priming=False)
        self.assertEqual(asked["since"], "2026-09-10T11:45:00Z")
        self.assertEqual(len(self._announced(lines)), 1, lines)

    def test_a_second_cycle_does_not_reprime_the_target(self):
        """Required test 5: after first sight the target is primed once; the
        next cycle reads from its watermark and announces new posts live."""
        fetch, _asked = self._thread(owed_at="2026-09-10T09:00:00Z")
        with patch("sys.stderr", new_callable=io.StringIO):
            self._cycle(None, fetch=fetch, allow_priming=False)
        self.assertIn("vitalharmony/hrse#1530", self.primed)
        self.assertIsNotNone(self.wm.get("vitalharmony", self.key))
        lines = self._cycle([{"id": "9", "body": self.HANDOFF, "created_at": "2026-09-10T12:01:00Z"}],
                            now="2026-09-10T12:05:00Z", allow_priming=False)
        self.assertEqual(len(self._announced(lines)), 1, lines)
        self.assertEqual([l for l in lines if "PRIMED at first arm" in l], [])

    def test_a_later_arm_still_reads_from_its_watermark(self):
        """harmonic-forge#1469: the wider first-arm read is for a target with no
        watermark only; an armed target keeps the watermark-minus-overlap read."""
        self.wm.advance("vitalharmony", self.key, watch_lane_posts._parse_iso("2026-09-10T11:50:00Z"))
        fetch, asked = self._thread(owed_at="2026-09-10T10:00:00Z")
        self._cycle(None, fetch=fetch)
        # min(watermark 11:50, now - 15 min = 11:45): the pre-#1469 read.
        self.assertEqual(asked["since"], "2026-09-10T11:45:00Z")

    def test_suppressed_markers_carry_their_comment_url_and_no_state_edit_advice(self):
        """harmonic-forge#921: the printed recovery used to advise a state edit, which
        replays nothing (the watermark has advanced) or re-primes the same marker.
        The only recovery that works is reading the thread, so each suppressed marker is
        named with its URL on stderr AND on the stdout line the lane actually sees."""
        url = "https://github.com/vitalharmony/hrse/issues/1530#issuecomment-1"
        with patch("sys.stderr", new_callable=io.StringIO) as err:
            lines = self._cycle([{"id": "1", "body": self.HANDOFF, "html_url": url}])
        out = err.getvalue()
        primed = [l for l in lines if "PRIMED at first arm" in l]
        self.assertEqual(len(primed), 1)
        self.assertIn(url, primed[0])
        self.assertIn(url, out)
        self.assertIn("open each URL above", out)
        for state_edit in ("delete", "seen", str(self.seen.path)):
            self.assertNotIn(state_edit, out.replace("seen-set entry", ""),
                             f"the recovery must not advise editing state ({state_edit})")

    def test_a_fixture_comment_without_html_url_still_gets_a_permalink(self):
        with patch("sys.stderr", new_callable=io.StringIO) as err:
            lines = self._cycle([{"id": "7", "body": self.HANDOFF}])
        permalink = "https://github.com/vitalharmony/hrse/issues/1530#issuecomment-7"
        self.assertIn(permalink, err.getvalue())
        self.assertIn(permalink, [l for l in lines if "PRIMED at first arm" in l][0])

    def test_design_doc_recovery_reads_the_thread_and_never_advises_deleting_state(self):
        """harmonic-forge#921 AC2: the DESIGN.md upgrade paragraph is the other text that
        used to say 'replay by deleting that seen file'. Pin both halves so it cannot
        regress past the code-side tests."""
        text = " ".join(_SKILL_MD.read_text().split())
        self.assertIn("read them from the thread", text)
        self.assertNotIn("replay by deleting", text)
        self.assertNotIn("deleting that seen file", text)

    # --- harmonic-forge#697 ------------------------------------------------

    def _new_process(self):
        """A fresh process on the same on-disk state: what a Monitor re-arm is."""
        self.seen = SeenSet(self.seen.path)
        self.primed = set()
        return watch_lane_posts.priming_allowed(self.seen)

    def test_rearm_emits_a_post_that_landed_between_runs(self):
        """AC1/AC3: the hrse#1948 spec, primed and never emitted at 20:21:16Z."""
        self._cycle([{"id": "1", "body": self.HANDOFF}])       # run 1, first arm
        allow = self._new_process()                            # run 2, re-arm
        self.assertFalse(allow, "a re-arm must never prime")
        lines = self._cycle([{"id": "1", "body": self.HANDOFF},
                             {"id": "2", "body": self.HANDOFF}],
                            allow_priming=allow)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("vitalharmony/hrse#1530", lines[0])
        self.assertEqual(self.seen.status("2"), SeenSet.EMITTED)

    def test_a_quiet_first_arm_does_not_make_the_next_arm_prime(self):
        """Preclose finding 1: a first arm that saw no comment leaves the
        seen-set empty, so `priming_allowed` is True again on the re-arm.
        The target's watermark is what stops it priming."""
        self._cycle([])                                        # quiet first arm
        allow = self._new_process()
        self.assertTrue(allow, "the seen-set alone cannot tell")
        lines = self._cycle([{"id": "2", "body": self.HANDOFF}], allow_priming=allow)
        self.assertEqual(len(self._announced(lines)), 1, lines)
        self.assertEqual(self.seen.status("2"), SeenSet.EMITTED)

    def test_a_pending_emit_survives_a_late_rearm(self):
        """Preclose finding 2: the watermark advanced before the flush, so a
        re-arm more than ~11 minutes later queried past the PENDING comment."""
        self._cycle([{"id": "1", "body": self.HANDOFF}])       # primes, mark=12:00
        self._cycle([{"id": "2", "body": self.HANDOFF,
                      "created_at": "2026-09-10T12:04:00Z"}],
                    now="2026-09-10T12:05:00Z", allow_priming=False,
                    promote=False)                             # killed before flush
        allow = self._new_process()
        got = {}
        def capture(repo, issue, since):
            got["since"] = since
            return [{"id": "2", "body": self.HANDOFF}]
        lines = self._cycle(None, now="2026-09-10T12:30:00Z",
                            allow_priming=allow, fetch=capture)
        self.assertLessEqual(got["since"], "2026-09-10T12:04:00Z",
                             "the late re-arm must still reach the pending comment")
        self.assertEqual(len(lines), 1, lines)
        self.assertEqual(self.seen.status("2"), SeenSet.EMITTED)

    def test_deliver_prints_before_recording(self):
        """Preclose finding 3: the print-promote-advance order lives in one
        tested function, not in `main()`'s untested loop."""
        self.seen.add("5", SeenSet.PENDING)
        deferred = [("vitalharmony", self.key,
                     watch_lane_posts._parse_iso("2026-09-10T12:10:00Z"))]
        class Killed(Exception):
            pass
        class DyingOut:
            def write(self, _):
                raise Killed()
            def flush(self):
                pass
        with self.assertRaises(Killed):
            watch_lane_posts.deliver_comment_lines(
                ["x"], self.seen, self.wm, deferred, out=DyingOut())
        self.assertEqual(self.seen.status("5"), SeenSet.PENDING)
        self.assertIsNone(self.wm.get("vitalharmony", self.key))
        out = io.StringIO()
        watch_lane_posts.deliver_comment_lines(["x"], self.seen, self.wm, deferred, out=out)
        self.assertEqual(out.getvalue(), "x\n")
        self.assertEqual(self.seen.status("5"), SeenSet.EMITTED)
        self.assertIsNotNone(self.wm.get("vitalharmony", self.key))

    def test_main_delivers_through_the_tested_function(self):
        """Preclose finding 3: pin `main()` to the tested seams."""
        import inspect
        src = inspect.getsource(watch_lane_posts._main)  # harmonic-forge#958: main() wraps _main
        self.assertIn("allow_priming=allow_priming", src)
        self.assertIn("deferred_advances=deferred_advances", src)
        self.assertIn("deliver_comment_lines(comment_lines", src)

    def test_a_run_killed_after_emit_re_emits_on_next_arm(self):
        """AC2/AC3: the hrse#1902 spec, recorded emitted and never delivered."""
        self._cycle([{"id": "1", "body": self.HANDOFF}])
        allow = self._new_process()
        self._cycle([{"id": "2", "body": self.HANDOFF}],
                    allow_priming=allow, promote=False)        # killed before flush
        allow = self._new_process()
        self.assertEqual(self.seen.status("2"), SeenSet.PENDING)
        lines = self._cycle([{"id": "2", "body": self.HANDOFF}], allow_priming=allow)
        self.assertEqual(len(lines), 1, "an unconfirmed emit must be re-emitted")
        self.assertEqual(self.seen.status("2"), SeenSet.EMITTED)

    def test_a_delivered_emit_is_not_re_emitted_on_next_arm(self):
        self._cycle([{"id": "1", "body": self.HANDOFF}])
        allow = self._new_process()
        self._cycle([{"id": "2", "body": self.HANDOFF}], allow_priming=allow)
        allow = self._new_process()
        lines = self._cycle([{"id": "2", "body": self.HANDOFF}], allow_priming=allow)
        self.assertEqual(lines, [])

    def test_first_arm_suppression_is_named_on_stdout(self):
        """AC4: stderr goes to a file the lane never reads."""
        lines = self._cycle([{"id": "1", "body": self.HANDOFF}])
        primed = [l for l in lines if "PRIMED at first arm" in l]
        self.assertEqual(len(primed), 1, lines)
        self.assertIn("vitalharmony/hrse#1530", primed[0])
        self.assertIn("l1", primed[0])

    def test_priming_allowed_only_on_an_empty_seen_set(self):
        self.assertTrue(watch_lane_posts.priming_allowed(self.seen))
        self.seen.add("9", SeenSet.PRIMED)
        self.assertFalse(watch_lane_posts.priming_allowed(self.seen))


def _m1891(kind: str, posted_by: str, extra: str = "") -> str:
    """`_marker`'s footer shape; `_marker` is defined further down."""
    return f"<!-- l1-post v1; kind={kind};{extra} posted-by={posted_by}; sha=abc -->"


class Lane2CompletionQueuesToLane1Tests(unittest.TestCase):
    """harmonic-forge#1891 (hrse#2915, hrse#1810). A Lane 2 completion or
    blocked post reached Lane 1 only as a one-shot comment-watch line, so one
    printed where no session read it was never offered again. Both are Lane 1
    queue kinds now: queued until Lane 1's next post, re-offered by
    `OfferState` at once to a new session and every 4 hours within one."""

    REPO = "vitalharmony/hrse"
    N = 2915
    T0 = 1_800_000_000.0
    SESSION = (4242, 987654)
    NOW = "2026-11-27T23:11:30Z"
    L2D_1 = "## L2D — H2915\n\nFirst.\n\n" + _m1891("completion", "LANE2")
    L1_REWORK = "## Rework — H2915\n\nFix.\n\n" + _m1891("rework", "LANE1", " rework=correction;")
    L2D_2 = "## L2D — H2915\n\nSecond.\n\n" + _m1891("completion", "LANE2")
    L2B = "## L2B — H2915\n\nBlocked.\n\n" + _m1891("blocked", "LANE2")
    L1_READY = "## Ready for Lane 3\n\n" + _m1891("ready-for-l3", "LANE1")
    L1_DISCUSSION = "Noted.\n\n" + _m1891("discussion", "LANE1")
    L2_FINDING = "Finding text.\n\n" + _m1891("finding", "LANE2")
    LINE = f"{REPO}#{N} queued-for-l1 kind=completion owes=review"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.sticky = False
        for patcher in (patch.object(candidate_store, "DEFAULT_CANDIDATES_DIR", self.dir / "candidates"),
                        patch.object(deferral_store, "DEFAULT_CANDIDATES_DIR", self.dir / "candidates"),
                        patch("watch_lane_posts._sticky_wicket_owed",
                              side_effect=lambda *a, **k: self.sticky),
                        patch("watch_lane_posts._prune_batch")):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def c(cid, body, at="2026-11-27T23:00:00Z"):
        return {"id": cid, "body": body, "created_at": at, "updated_at": at}

    RETRACTED = f"{REPO}#{N} left-queue-for-l1"

    def _queue(self, comments, now_ts=T0, session=SESSION, pairs=None):
        offers = watch_lane_posts.OfferState(self.dir / "offered.json", now=now_ts)
        self.err = io.StringIO()
        with patch("watch_lane_posts._fetch_all_comments", return_value=comments), \
             patch("watch_lane_posts._issue_meta", return_value=("open", set(), None)), \
             contextlib.redirect_stderr(self.err):
            _, lines, _ = watch_lane_posts.queue_cycle(
                [self.REPO], "l1", {}, "t",
                candidate_pairs={(self.REPO, self.N)} if pairs is None else pairs,
                offers=offers, session=session, now_ts=now_ts)
        with contextlib.redirect_stdout(io.StringIO()):
            watch_lane_posts.deliver_queue_lines(lines, offers)
        return lines

    def _watch(self, seen, comments, allow_priming):
        wm = Watermarks(self.dir / "wm")
        deferred = []
        with patch("watch_lane_posts._fetch_comments", return_value=comments):
            lines, _ = watch_lane_posts.comment_watch_cycle(
                [(self.REPO, self.N)], {"l2", "l3"}, self.NOW, wm, seen, set(),
                allow_priming=allow_priming, deferred_advances=deferred, self_lane="l1")
        # The sink nobody reads: a dying Monitor window's last poll.
        watch_lane_posts.deliver_comment_lines(lines, seen, wm, deferred, out=io.StringIO())
        return lines

    def test_h2915_completion_printed_to_an_unread_sink_is_queued_for_a_new_session(self):
        """AC2/AC4: the hrse#2915 shape. The second L2D is emitted on a dying
        window's last poll, the new belt process skips it as settled, and only
        the queue offers it again -- at once, to a new session."""
        seen_path = self.dir / "seen.tsv"
        first = [self.c(1, self.L2D_1), self.c(2, self.L1_REWORK)]
        self._watch(SeenSet(seen_path), first, allow_priming=True)  # first arm primes
        thread = first + [self.c(3, self.L2D_2, "2026-11-27T23:07:33Z")]
        seen = SeenSet(seen_path)
        emitted = self._watch(seen, thread, watch_lane_posts.priming_allowed(seen))
        self.assertTrue(any("#2915" in line for line in emitted), emitted)
        self.assertEqual(seen.status("3"), SeenSet.EMITTED)
        seen = SeenSet(seen_path)  # the re-armed belt: a new process
        self.assertEqual(
            [l for l in self._watch(seen, thread, watch_lane_posts.priming_allowed(seen))
             if "PRIMED" not in l], [],
            "comment-watch never re-emits a settled comment; the queue must carry it")
        self.assertEqual(self._queue(thread, session=(9999, 1)), [self.LINE])

    def _assert_retracted(self, later_body):
        """Lane 1's own retraction goes to stderr (harmonic-forge#1393), and
        the offer is dropped, so the item is never offered again."""
        self.assertEqual(self._queue([self.c(1, self.L2D_2)]), [self.LINE])
        self.assertEqual(self._queue([self.c(1, self.L2D_2), self.c(2, later_body)],
                                     now_ts=self.T0 + 1800), [])
        self.assertIn(self.RETRACTED, self.err.getvalue())
        self.assertIsNone(watch_lane_posts.OfferState(
            self.dir / "offered.json", now=self.T0 + 1800).get((self.REPO, self.N)))

    def test_ready_for_l3_retracts_it(self):
        """AC1/AC4: a newer Lane 1 ready-for-l3 retracts the completion."""
        self._assert_retracted(self.L1_READY)

    def test_lane1_discussion_and_rework_retract_it(self):
        for body in (self.L1_DISCUSSION, self.L1_REWORK):
            with self.subTest(body=body[:20]):
                (self.dir / "offered.json").unlink(missing_ok=True)
                self._assert_retracted(body)

    def test_same_session_reoffer_waits_for_the_backstop(self):
        """AC2: within one session, the existing 4-hour re-offer."""
        thread = [self.c(1, self.L2D_2)]
        self.assertEqual(self._queue(thread), [self.LINE])
        self.assertEqual(self._queue(thread, now_ts=self.T0 + 1800), [])
        self.assertEqual(self._queue(
            thread, now_ts=self.T0 + watch_lane_posts.REOFFER_INTERVAL_S), [self.LINE])

    def test_lane2_blocked_queues_as_unblock(self):
        self.assertEqual(self._queue([self.c(1, self.L2B)]),
                         [f"{self.REPO}#{self.N} queued-for-l1 kind=blocked owes=unblock"])

    def test_a_lane1_stamped_completion_does_not_queue(self):
        """Lane 1 never queues work to itself."""
        body = "## L2D\n\n" + _m1891("completion", "LANE1")
        self.assertEqual(self._queue([self.c(1, body)]), [])

    def test_a_later_lane2_finding_keeps_the_completion_queued(self):
        self.assertEqual(self._queue([self.c(1, self.L2D_2), self.c(2, self.L2_FINDING)]),
                         [self.LINE])
        self.assertNotIn(self.RETRACTED, self.err.getvalue())

    L2_DISCUSSION = "A note.\n\n" + _m1891("discussion", "LANE2")
    L3_DISCUSSION = "A note.\n\n" + _m1891("discussion", "LANE3")
    UNLANED_DISCUSSION = "A note.\n\n" + _m1891("discussion", "LANE-unset")
    L2B_LINE = f"{REPO}#{N} queued-for-l1 kind=blocked owes=unblock"

    def _assert_stays_queued(self, status_body, line, later_body):
        """Preclose pass 1 survivor 1: a later non-queue post that is not Lane
        1's keeps the status queued, on an existing offer and before the
        first poll alike."""
        self.assertEqual(self._queue([self.c(1, status_body)]), [line])
        thread = [self.c(1, status_body), self.c(2, later_body)]
        self.assertEqual(self._queue(thread, now_ts=self.T0 + 1800), [])
        self.assertNotIn(self.RETRACTED, self.err.getvalue())
        self.assertIsNotNone(watch_lane_posts.OfferState(
            self.dir / "offered.json", now=self.T0 + 1800).get((self.REPO, self.N)))
        (self.dir / "offered.json").unlink()
        self.assertEqual(self._queue(thread, session=(9999, 1)), [line])

    def test_completion_then_lane2_discussion_stays_queued(self):
        self._assert_stays_queued(self.L2D_2, self.LINE, self.L2_DISCUSSION)

    def test_completion_then_lane3_discussion_stays_queued(self):
        self._assert_stays_queued(self.L2D_2, self.LINE, self.L3_DISCUSSION)

    def test_completion_then_unlaned_discussion_stays_queued(self):
        self._assert_stays_queued(self.L2D_2, self.LINE, self.UNLANED_DISCUSSION)

    def test_blocked_then_lane2_or_lane3_discussion_stays_queued(self):
        for body in (self.L2_DISCUSSION, self.L3_DISCUSSION):
            with self.subTest(body=body):
                (self.dir / "offered.json").unlink(missing_ok=True)
                self._assert_stays_queued(self.L2B, self.L2B_LINE, body)

    def test_lane1_post_after_a_discussion_still_retracts_blocked(self):
        self.assertEqual(self._queue([self.c(1, self.L2B)]), [self.L2B_LINE])
        thread = [self.c(1, self.L2B), self.c(2, self.L3_DISCUSSION), self.c(3, self.L1_DISCUSSION)]
        self.assertEqual(self._queue(thread, now_ts=self.T0 + 1800), [])
        self.assertIn(self.RETRACTED, self.err.getvalue())

    def test_an_unlaned_ready_for_l3_retracts_it(self):
        self._assert_retracted("## Ready for Lane 3\n\n" + _m1891("ready-for-l3", "LANE-unset"))

    def test_an_uncovered_sticky_wicket_wins_over_a_newest_completion(self):
        self.sticky = True
        for body, kind in ((self.L2D_2, "completion"), (self.L2B, "blocked")):
            with self.subTest(kind=kind):
                (self.dir / "offered.json").unlink(missing_ok=True)
                self.assertEqual(
                    self._queue([self.c(1, body)]),
                    [f"{self.REPO}#{self.N} queued-for-l1 kind=gate-result "
                     f"owes={watch_lane_posts.STICKY_OWES}"])

    def _post_discussion(self, lane, body):
        """`post_lane_discussion.main()`'s own record path, posting `body` as
        a `discussion` under `LANE=lane`, with the store at this test's temp
        dir and nothing reaching GitHub or `~/.claude/state`."""
        import post_lane_discussion as P
        path = self.dir / "body.md"
        path.write_text(body)
        argv = ["post_lane_discussion.py", "--repo", self.REPO, "--issue", str(self.N),
                "--file", str(path), "--kind", "discussion"]
        with patch.object(sys, "argv", argv), \
             patch.dict("os.environ", {"LANE": lane}), \
             patch.object(P, "candidate_store", candidate_store), \
             patch.object(P, "_afk_toggle", None), \
             patch.object(P, "apply_project_identity"), \
             patch.object(P, "issue_labels", return_value=set()), \
             patch.object(P, "comment_body", return_value=("https://example/1", 1)), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            P.main()

    def test_store_keeps_completion_after_a_lane3_discussion(self):
        """Preclose pass 2 survivor 1: the candidate store, not only the
        thread, keeps the completion queued after a Lane 3 discussion, so a
        new session with no worktree candidate is still offered it."""
        store = self.dir / "candidates"
        candidate_store.record_candidate(self.REPO, self.N, "completion", "l2", base_dir=store)
        self._post_discussion("3", "A note.\n")
        pairs = watch_lane_posts.read_queue_candidates([self.REPO], "l1", base_dir=store)
        self.assertEqual(pairs, {(self.REPO, self.N)})
        thread = [self.c(1, self.L2D_2), self.c(2, self.L3_DISCUSSION)]
        self.assertEqual(self._queue(thread, session=(9999, 1), pairs=pairs), [self.LINE])

    def test_store_lane1_discussion_still_evicts_the_completion(self):
        """The inverse: a Lane 1 discussion ends the item, in the store too."""
        store = self.dir / "candidates"
        candidate_store.record_candidate(self.REPO, self.N, "completion", "l2", base_dir=store)
        self._post_discussion("1", "Noted.\n")
        pairs = watch_lane_posts.read_queue_candidates([self.REPO], "l1", base_dir=store)
        self.assertEqual(pairs, set())
        thread = [self.c(1, self.L2D_2), self.c(2, self.L1_DISCUSSION)]
        self.assertEqual(self._queue(thread, session=(9999, 1), pairs=pairs), [])

    def test_store_lane2_discussion_on_no_worktree_issue_reaches_the_comment_watch(self):
        """Post-verdict survivor 1 (harmonic-forge#1516): a Lane 2 or Lane 3
        discussion on an issue with no worktree and no prior store entry is
        recorded, so Lane 1's comment watch (`--watch l2,l3`) reads it."""
        for lane in ("2", "3"):
            with self.subTest(lane=lane):
                self._post_discussion(lane, "Lane 1: question before I proceed.\n")
                read = watch_lane_posts.read_watched_discussion_candidates(
                    [self.REPO], {"l2", "l3"})
                self.assertIn((self.REPO, self.N), read)

    def test_store_lane3_discussion_retracts_an_offered_item_with_no_thread_read(self):
        """Post-verdict survivor 2 (harmonic-forge#1141): a Lane 3 discussion
        after an offered `ready-for-l3` (Lane 3's queue) or `handoff` (Lane 2's)
        retracts the offer from the store alone when the thread cannot be read."""
        for lane, kind in (("l3", "ready-for-l3"), ("l2", "handoff")):
            with self.subTest(lane=lane):
                body = f"## {kind}\n\n" + _m1891(kind, "LANE1")
                offers_path = self.dir / f"offered-{lane}.json"
                t0 = time.time() - 60
                candidate_store.record_candidate(self.REPO, self.N, kind, "l1")
                pairs = watch_lane_posts.read_queue_candidates([self.REPO], lane)
                self.assertEqual(pairs, {(self.REPO, self.N)})
                offers = watch_lane_posts.OfferState(offers_path, now=t0)
                with patch("watch_lane_posts._fetch_all_comments",
                           return_value=[self.c(1, body)]), \
                     patch("watch_lane_posts._issue_meta", return_value=("open", set(), None)), \
                     contextlib.redirect_stderr(io.StringIO()):
                    _, lines, _ = watch_lane_posts.queue_cycle(
                        [self.REPO], lane, {}, "t", candidate_pairs=pairs,
                        offers=offers, session=self.SESSION, now_ts=t0)
                with contextlib.redirect_stdout(io.StringIO()):
                    watch_lane_posts.deliver_queue_lines(lines, offers)
                self.assertEqual(len(lines), 1)
                self.assertIn(f"queued-for-{lane} kind={kind}", lines[0])
                self._post_discussion("3", "A note.\n")
                pairs = watch_lane_posts.read_queue_candidates([self.REPO], lane)
                self.assertEqual(pairs, set())
                now_ts = time.time() + 1
                offers = watch_lane_posts.OfferState(offers_path, now=now_ts)
                with patch("watch_lane_posts._fetch_all_comments",
                           side_effect=RuntimeError("thread fetch failed")), \
                     patch("watch_lane_posts._issue_meta",
                           side_effect=RuntimeError("issue read failed")), \
                     contextlib.redirect_stderr(io.StringIO()):
                    _, lines, _ = watch_lane_posts.queue_cycle(
                        [self.REPO], lane, {}, "t", candidate_pairs=pairs,
                        offers=offers, session=self.SESSION, now_ts=now_ts)
                self.assertEqual(lines, [f"{self.REPO}#{self.N} left-queue-for-{lane}"])

    def test_completion_then_discussion_footered_lane3_fail_queues_fail_review(self):
        """Preclose pass 2 survivor 2(a): a Lane 3 FAIL gate report posted as
        `kind=discussion` ends the completion and queues its own review."""
        fail = ("## Lane 3 Gate Results — H2915 — FAIL\n\n**Verdict:** FAIL\n\n"
                + _m1891("discussion", "LANE3"))
        self.assertEqual(
            self._queue([self.c(1, self.L2D_2), self.c(2, fail)]),
            [f"{self.REPO}#{self.N} queued-for-l1 kind=gate-result owes=fail-review"])

    def test_completion_then_lane3_spec_queues_spec_review(self):
        """Preclose pass 2 survivor 2(b): a newer Lane 1 queue item, a Lane 3
        spec, replaces the completion."""
        spec = "## Lane 3 Test Spec — H2915\n\n" + _m1891("spec", "LANE3")
        self.assertEqual(
            self._queue([self.c(1, self.L2D_2), self.c(2, spec)]),
            [f"{self.REPO}#{self.N} queued-for-l1 kind=spec owes=spec-review"])


class Lane1InboundQueueTests(unittest.TestCase):
    """harmonic-forge#618. Lane 1's inbound is handed UP by Lane 2, which is the
    reverse of every other lane's, and the code hardcoded the downward
    direction."""

    PLAN = "## Plan — H1383\n\n<!-- l1-post v1; kind=plan; posted-by=LANE2 -->"
    L1 = "## L1 review\n\n<!-- l1-post v1; kind=discussion; posted-by=LANE1 -->"
    DISC = "## Plan — H1\n\n<!-- l1-post v1; kind=discussion; posted-by=LANE2 -->"
    HANDOFF = "## Handoff\n\n<!-- l1-post v1; kind=handoff; posted-by=LANE1 -->"

    def _queue(self, bodies, lane="l1"):
        with patch("watch_lane_posts._fetch_all_comments",
                   return_value=[{"body": b} for b in bodies]):
            return discover_queue("vitalharmony/hrse", lane, {1383})[0]

    def test_a_lane2_plan_queues_to_lane1(self):
        self.assertEqual(self._queue([self.PLAN]), {1383: "plan owes=plan-review"})

    def test_it_clears_once_lane1_answers(self):
        """Self-clearing, the same way every other lane's queue is."""
        self.assertEqual(self._queue([self.PLAN, self.L1]), {})

    def test_a_plan_posted_as_discussion_does_not_queue(self):
        """Why the four stalled. `discussion` is deliberately not queue-eligible
        (63 issues measured, none actionable), which is why harmonic-forge#618's
        real fix is the guard that makes a plan carry `kind=plan` at the source."""
        self.assertEqual(self._queue([self.DISC]), {})

    def test_posters_are_directional(self):
        """The hardcoded `last_kind[0] == "l1"` is correct for lanes 2 and 3 --
        Lane 1 hands work DOWN -- and structurally wrong for Lane 1. Adding
        QUEUE_KINDS["l1"] alone changed nothing; this is what made it work."""
        self.assertEqual(watch_lane_posts.QUEUE_POSTERS["l1"], ("l2", "l3"))
        self.assertEqual(watch_lane_posts.QUEUE_POSTERS["l2"], ("l1",))

    def test_lane1_never_queues_its_own_marker(self):
        """"Already acted" is still expressed by Lane 1's own marker being
        newest -- it must not queue work to itself."""
        self.assertNotIn("l1", watch_lane_posts.QUEUE_POSTERS["l1"])

    def test_lane2_and_lane3_are_unchanged(self):
        self.assertEqual(self._queue([self.HANDOFF], "l2"), {1383: "handoff owes=plan"})

    def test_discussion_is_not_a_lane1_queue_kind(self):
        """Adding it would reintroduce the 63-issue noise on the lane with the
        least capacity to absorb it."""
        self.assertNotIn("discussion", watch_lane_posts.QUEUE_KINDS["l1"])


class SweepFlagIsSeparateTests(unittest.TestCase):
    """harmonic-forge#618. `--queue-for l1` used to route to the UNBOUNDED
    repo-wide sweep, so it meant something categorically different from
    `--queue-for l2` -- an inconsistency that was itself a trap."""

    def test_queue_for_means_the_same_thing_for_every_lane(self):
        for lane in ("l1", "l2", "l3"):
            with self.subTest(lane=lane):
                self.assertIn(lane, watch_lane_posts.QUEUE_KINDS)
                self.assertIn(lane, watch_lane_posts.QUEUE_POSTERS)

    def test_queue_cycle_always_uses_the_bounded_discover_queue(self):
        """harmonic-forge#766: `queue_cycle` no longer has an unbounded-sweep
        branch at all -- superseding harmonic-forge#618's mutation-guard
        (which tested that a `sweep=` kwarg routed correctly) now that there
        is no such kwarg to route on."""
        with patch("watch_lane_posts.discover_queue",
                   return_value=({}, True)) as bounded:
            watch_lane_posts.queue_cycle(["o/r"], "l1", {},
                                         "2026-09-10T12:00:00Z")
        bounded.assert_called_once()


class SweepForFlagIsUnrecognizedTests(unittest.TestCase):
    """harmonic-forge#766: supersedes #640/#659's parse-time REFUSAL (which
    still spelled the flag back in its own error message, teaching the exact
    command it forbade). The flag no longer exists in the parser at all, so
    both former mechanisms (Lane 1's newest-marker sweep, Lane 3's repo-wide
    Check C sweep) now fail identically, with argparse's own generic
    "unrecognized arguments" -- never a message that echoes the token."""

    def test_the_belt_and_the_timers_are_background_callers(self):
        """harmonic-forge#2165: the marker is set before the belt's first `gh` call,
        and in each timer unit whose job calls `gh`."""
        seen = []
        with patch.dict(os.environ), \
             patch("watch_lane_posts._main", side_effect=lambda: seen.append(os.environ.get("GH_SHIM_BACKGROUND")) or 0):
            os.environ.pop("GH_SHIM_BACKGROUND", None)
            watch_lane_posts.main()
        self.assertEqual(seen, ["1"])
        tools = Path(watch_lane_posts.__file__).resolve().parents[1]
        for unit in ("telemetry/systemd/forge-ci-history", "telemetry/systemd/forge-thread-extract",
                     "worktree/systemd/forge-worktree-gc"):
            text = (tools / f"{unit}.service").read_text()
            self.assertIn("\nEnvironment=GH_SHIM_BACKGROUND=1\n", text, unit)
            # The shim reads the marker, so it must be the first `gh`. The thread extractor
            # reads it itself: telemetry/test_extract_threads.py.
            if "thread-extract" not in unit:
                self.assertIn("\nEnvironment=PATH=%h/.local/bin:", text, unit)

    def test_sweep_for_l1_is_unrecognized(self):
        with patch.object(sys, "argv", ["watch_lane_posts.py", "--sweep-for", "l1",
                                        "--repo", "o/r", "--watch", "l2"]), \
             patch("watch_lane_posts.assert_identity"), \
             patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(SystemExit) as caught:
                watch_lane_posts.main()
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("unrecognized arguments", err.getvalue())
        self.assertNotIn("RETIRED", err.getvalue())

    def test_sweep_for_l3_is_unrecognized(self):
        argv = ["watch_lane_posts.py", "--sweep-for", "l3",
                "--account-repos", "vitalharmony", "--interval", "300"]
        with patch.object(sys, "argv", argv), \
             patch.dict(os.environ, {"LANE": "3"}), \
             patch("watch_lane_posts.assert_identity"), \
             patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(SystemExit) as caught:
                watch_lane_posts.main()
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("unrecognized arguments", err.getvalue())
        self.assertNotIn("RETIRED", err.getvalue())

    def test_lane3_table_holds_only_the_queue_belt(self):
        entries = [e for e in watch_lane_posts.CANONICAL_BELTS["3"] if not e.get("repo")]
        # harmonic-forge#917: one belt per workspace, each with its own lock.
        self.assertEqual([e["lock"] for e in entries],
                         [f"belt-lane3-{ws}.lock" for ws in watch_lane_posts.manifest_workspaces()])
        for entry in entries:
            self.assertNotIn("--sweep-for", entry["argv"])

    def test_help_output_does_not_contain_the_retired_flag(self):
        with patch.object(sys, "argv", ["watch_lane_posts.py", "--help"]), \
             patch("sys.stdout", new_callable=io.StringIO) as out:
            with self.assertRaises(SystemExit):
                watch_lane_posts.main()
        self.assertNotIn("--sweep-for", out.getvalue())


class BeltDedupMechanicTests(unittest.TestCase):
    """harmonic-forge#599. `SKILL.md` declares dedup as one mechanic with three
    parts -- watermark, overlap, seen-set -- and says "Do not simplify it back."
    The comment-watch path had none of them: one in-memory `since`, advanced
    unconditionally after a fetch that swallowed failures to `[]`."""

    def test_fetch_comments_returns_none_on_failure_not_empty(self):
        """`[]` means zero comments; failure must be distinguishable, or the
        caller cannot know whether to hold its watermark."""
        with patch.object(watch_lane_posts._etag_cache, "conditional_get",
                          side_effect=RuntimeError("rate limit")):
            self.assertIsNone(watch_lane_posts._fetch_comments("r", 1, "s"))

    def test_fetch_comments_returns_none_on_unparseable_body(self):
        def page_is_not_json(account, path, counter=None):
            return _fake_conditional(count=1)(account, path) if "/comments" not in path \
                else watch_lane_posts._etag_cache.Response(200, "not json", False)
        with patch.object(watch_lane_posts._etag_cache, "conditional_get", side_effect=page_is_not_json):
            self.assertIsNone(watch_lane_posts._fetch_comments("r", 1, "s"))

    def test_a_genuinely_empty_result_is_still_a_list(self):
        with patch.object(watch_lane_posts._etag_cache, "conditional_get",
                          side_effect=_fake_conditional(count=0)):
            self.assertEqual(watch_lane_posts._fetch_comments("r", 1, "s"), [])

    def test_overlap_reads_from_before_the_watermark(self):
        """AC3. `query_since` returns `min(watermark, now - K)`, so the seam
        between cycles is re-read rather than assumed."""
        now = watch_lane_posts._parse_iso("2026-09-10T12:00:00Z")
        mark = watch_lane_posts._parse_iso("2026-09-10T11:59:00Z")
        self.assertLess(query_since(mark, watch_lane_posts._OVERLAP_MINUTES, now),
                        mark, "the query must start BEFORE the watermark")

    def test_overlap_never_skips_a_stalled_target(self):
        """A watermark older than the overlap floor wins, so a target unread
        for an hour is re-read from where it stopped, not from now-K."""
        now = watch_lane_posts._parse_iso("2026-09-10T12:00:00Z")
        stale = watch_lane_posts._parse_iso("2026-09-10T11:00:00Z")
        self.assertEqual(
            query_since(stale, watch_lane_posts._OVERLAP_MINUTES, now), stale)

    def test_watermark_key_survives_a_slash_in_the_repo_name(self):
        """`Watermarks` builds a filename from this key."""
        key = watch_lane_posts._wm_key("vitalharmony/hrse", 1530)
        self.assertNotIn("/", key)
        self.assertIn("1530", key)

    def test_watermark_is_per_target_not_per_repo(self):
        """Two issues in one repo fail independently; a shared marker would let
        one issue's failure advance past another's unread window -- the same
        argument `Watermarks` makes one level up about accounts vs repos."""
        self.assertNotEqual(watch_lane_posts._wm_key("o/r", 1),
                            watch_lane_posts._wm_key("o/r", 2))

    def test_seen_set_distinguishes_primed_from_emitted(self):
        """AC4. A bare-id file could not say afterwards whether a comment was
        reported or suppressed at arm."""
        with tempfile.TemporaryDirectory() as tmp:
            s = SeenSet(Path(tmp) / "seen.tsv")
            s.prime(["1", "2"])
            s.add("3", SeenSet.EMITTED)
            self.assertEqual(s.status("1"), SeenSet.PRIMED)
            self.assertEqual(s.status("3"), SeenSet.EMITTED)

    def test_the_belt_imports_the_mechanics_the_skill_declares_mandatory(self):
        """The finding itself: the module imported four names from
        `belt_mechanics` and used none of `Watermarks`, `SeenSet` or
        `query_since`, under documentation asserting all three are required."""
        for name in ("Watermarks", "SeenSet", "query_since"):
            self.assertTrue(hasattr(watch_lane_posts, name),
                            f"{name} is declared mandatory and is not imported")


class QueueKeyIsRepoQualifiedTests(unittest.TestCase):
    """harmonic-forge#596 AC2: hrse#570 and harmonic-forge#570 both exist. A
    queue keyed on the bare issue number lets one evict the other."""

    def test_two_repos_same_issue_number_both_survive(self):
        with patch("watch_lane_posts.discover_queue",
                   side_effect=[{570: "handoff"}, {570: "handoff"}]):
            queue = {}
            for repo in ("vitalharmony/hrse", "vitalharmony/harmonic-forge"):
                for issue, kind in watch_lane_posts.discover_queue(repo, "l3").items():
                    queue[(repo, issue)] = kind
        self.assertEqual(len(queue), 2)
        self.assertEqual(sorted(queue),
                         [("vitalharmony/harmonic-forge", 570),
                          ("vitalharmony/hrse", 570)])


class NextPollIntervalTests(unittest.TestCase):
    """harmonic-forge#638 AC1/AC2/AC3."""

    def test_a_zero_streak_returns_the_base_interval_unchanged(self) -> None:
        """AC1: the cycle that just found something (or the very first
        cycle) polls at the armed cadence, not a backed-off one."""
        for base in (60, 90, 300, 600):
            with self.subTest(base=base):
                self.assertEqual(next_poll_interval(base, 0), base)

    def test_a_negative_streak_is_treated_the_same_as_zero(self) -> None:
        """Defensive: no caller should ever construct one, but a function
        this central to AC2's guarantee must not behave strangely on an
        out-of-domain input either."""
        self.assertEqual(next_poll_interval(60, -1), 60)

    def test_the_interval_roughly_doubles_each_further_quiet_cycle(self) -> None:
        base = 60
        prev = next_poll_interval(base, 1)
        for streak in range(2, 4):
            current = next_poll_interval(base, streak)
            self.assertGreater(current, prev, f"streak={streak}")
            prev = current

    def test_growth_caps_at_ten_times_the_base_interval(self) -> None:
        """AC1's 'capped' half -- sustained quiet must not grow unbounded."""
        for base in (60, 300, 600):
            with self.subTest(base=base):
                self.assertEqual(next_poll_interval(base, 1000), base * 10)

    def test_never_returns_anything_but_a_positive_finite_interval(self) -> None:
        """AC2: there is no quiet-streak length, however long, that makes
        this function express 'stop polling'. Swept across a wide range of
        streak lengths and bases -- the guarantee is about EVERY input, not
        one example."""
        for base in (30, 60, 90, 300, 600, 3600):
            for streak in (0, 1, 2, 5, 10, 50, 1000, 10_000):
                value = next_poll_interval(base, streak)
                self.assertIsInstance(value, int)
                self.assertGreater(value, 0)
                self.assertLessEqual(value, base * 10)

    def test_the_cap_scales_with_each_lanes_own_base_preserving_urgency_order(self) -> None:
        """AC3: a shared global cap would let a backed-off sweep (600s base)
        converge to the SAME interval as a backed-off Lane 3 watcher (60s
        base), erasing the urgency difference the armed intervals encode.
        The cap must scale with base instead, so Lane 3 stays strictly more
        frequent than the sweep at every backoff level, not just at the
        base."""
        lane3_capped = next_poll_interval(60, 1000)
        sweep_capped = next_poll_interval(600, 1000)
        self.assertLess(lane3_capped, sweep_capped)
        self.assertEqual(sweep_capped / lane3_capped, 10)


class CycleIsQuietTests(unittest.TestCase):
    """harmonic-forge#638 preclose findings 1/2/3.

    Finding 1: dedup makes an unchanged, still-queued item look "quiet" --
    `queue_cycle` only emits a line on a queue-marker CHANGE, not on every
    cycle a queued item remains unpicked. A non-empty `queue` in queue-for/
    sweep-for mode must never read as quiet, printed line or not.

    Finding 2: a failed fetch (repo-fetch half via `ok_repos` short of
    `repos`, or comment-fetch half via `comment_fetch_failed`) must never
    read as quiet either -- "I do not know" is not "nothing found".

    Finding 3: none of the original 9 tests exercised the loop's own
    reset-trigger logic -- the preclose demonstrated live that replacing
    `quiet_streak = 0 if cycle_emitted else quiet_streak + 1` with
    `quiet_streak = quiet_streak + 1` (backoff never resets, an outright
    AC1 violation) still left the full suite green. These tests drive
    `cycle_is_quiet` itself, the function that decision now routes through,
    so that exact mutation is caught: it would report `quiet=True` on a
    cycle carrying real queued work or a failed fetch, which every test
    below asserts must be `False`.
    """

    def test_printed_line_is_never_quiet(self):
        self.assertFalse(cycle_is_quiet(True, {}, "l1", set(), [], False))

    def test_no_mode_no_queue_no_failure_is_quiet(self):
        """The ordinary quiet case: comment-watch-only mode, nothing printed,
        nothing failed."""
        self.assertTrue(cycle_is_quiet(False, {}, None, set(), [], False))

    def test_nonempty_queue_is_never_quiet_even_with_no_printed_line(self):
        """Finding 1: a queued item that didn't change this cycle prints
        nothing, but real work is still outstanding."""
        queue = {("vitalharmony/hrse", 1530): "l1:handoff"}
        self.assertFalse(cycle_is_quiet(False, queue, "l1", {"vitalharmony/hrse"},
                                         ["vitalharmony/hrse"], False))

    def test_a_repo_that_failed_to_report_is_never_quiet(self):
        """Finding 1 (fetch half): `ok_repos` short of `repos` means at least
        one repo's own queue_cycle fetch failed -- unknown, not empty."""
        self.assertFalse(cycle_is_quiet(False, {}, "l1", set(),
                                         ["vitalharmony/hrse"], False))

    def test_comment_fetch_failure_is_never_quiet(self):
        """Finding 2."""
        self.assertFalse(cycle_is_quiet(False, {}, None, set(), [], True))

    def test_empty_queue_with_mode_and_all_repos_reporting_is_quiet(self):
        """A queue-for/sweep-for mode that genuinely found nothing, from
        every repo it asked, is quiet."""
        self.assertTrue(cycle_is_quiet(False, {}, "l1", {"vitalharmony/hrse"},
                                        ["vitalharmony/hrse"], False))

    def test_the_exact_mutation_the_preclose_demonstrated_is_caught(self):
        """Reproduces the preclose's own live check: with a non-empty queue
        and no printed line, the loop's reset condition must fire. Simulates
        `quiet_streak = 0 if not cycle_is_quiet(...) else quiet_streak + 1`
        across three cycles of sustained real work sitting in queue -- a
        mutation that always increments (backoff never resets) would let
        `quiet_streak` grow unboundedly here; the correct behavior holds it
        at 0 throughout."""
        queue = {("vitalharmony/hrse", 1530): "l1:handoff"}
        quiet_streak = 0
        for _ in range(3):
            quiet = cycle_is_quiet(False, queue, "l1", {"vitalharmony/hrse"},
                                    ["vitalharmony/hrse"], False)
            quiet_streak = 0 if not quiet else quiet_streak + 1
        self.assertEqual(quiet_streak, 0,
                          "real outstanding work must hold the backoff at 0")


class BeltNeverPausesDocSyncTests(unittest.TestCase):
    """harmonic-forge#638 AC6: SKILL.md states plainly that the belt does
    not pause, and why -- doc-SYNC against the actual constant, not a
    number that could silently drift from the code it describes."""

    def test_skill_md_states_the_belt_never_pauses(self) -> None:
        text = _SKILL_MD.read_text(encoding="utf-8")
        self.assertIn("belt never pauses", text.lower())

    def test_skill_md_names_the_real_cap_multiplier(self) -> None:
        """Doc-sync: the "10x" figure in the doc must match
        `_BACKOFF_CAP_MULTIPLIER`, not a hand-typed number that can drift
        the moment the constant changes."""
        from watch_lane_posts import _BACKOFF_CAP_MULTIPLIER

        text = _SKILL_MD.read_text(encoding="utf-8")
        self.assertIn(f"{int(_BACKOFF_CAP_MULTIPLIER)}x", text)

    def test_skill_md_documents_the_suspenders_never_stop_guarantee(self) -> None:
        text = _SKILL_MD.read_text(encoding="utf-8")
        self.assertIn("Never call `stop`", text)


def _with_interval(argv: list[str], value: str) -> list[str]:
    argv = list(argv)
    argv[argv.index("--interval") + 1] = value
    return argv


class CanonicalBeltEnforcementTests(unittest.TestCase):
    """harmonic-forge#651 AC1/AC2. Every invocation reaches `main()`'s
    `while True:` loop (there is no one-shot/test-exempt mode), so every
    invocation is gated by `_enforce_canonical_belt` against
    `CANONICAL_BELTS[LANE]` -- compared as PARSED argparse values (`--watch`
    order-insensitive), never as a raw-argv string, so `--interval=300`,
    `--int 300`, or a reordered `--watch` cannot slip past.
    `_check_git_staleness` and `_acquire_belt_lock` are patched out in every
    case: this class is about the argv/LANE gate alone."""

    def _run(self, argv: list[str], env: dict[str, str] | None,
             session_ws: str | None = None, state: str | None = None):
        # harmonic-forge#917: the watcher checks --workspace against its own cwd's
        # workspace. These cases run in a checkout that may be registered nowhere
        # (a CI runner), so the session's workspace is the one the argv names unless
        # a test passes another.
        if session_ws is None:
            session_ws = (argv[argv.index("--workspace") + 1]
                          if "--workspace" in argv else "vh")
        if state is None:
            state = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, state, True)
        patches = [
            # harmonic-forge#917 preclose: never read or seed the operator's real
            # belt state from a test.
            patch("watch_lane_posts._BELT_STATE", Path(state)),
            patch("watch_lane_posts._session_workspace", return_value=session_ws),
            patch.object(sys, "argv", ["watch_lane_posts.py", *argv]),
            patch("watch_lane_posts.assert_identity"),
            patch("watch_lane_posts._check_git_staleness"),
            patch("watch_lane_posts._acquire_belt_lock"),
            patch("watch_lane_posts.queue_cycle", side_effect=KeyboardInterrupt),
            patch("watch_lane_posts.time.sleep"),
        ]
        err = io.StringIO()
        patches.append(patch("sys.stderr", err))
        saved_lane = os.environ.get("LANE")
        try:
            if env is None:
                os.environ.pop("LANE", None)
            else:
                os.environ.update(env)
            for p in patches:
                p.start()
            try:
                watch_lane_posts.main()
                outcome = None
            except SystemExit as exc:
                outcome = exc.code
            except KeyboardInterrupt:
                outcome = "looped"
            finally:
                for p in reversed(patches):
                    p.stop()
        finally:
            if saved_lane is None:
                os.environ.pop("LANE", None)
            else:
                os.environ["LANE"] = saved_lane
        return outcome, err.getvalue()

    def test_a_dead_extra_account_degrades_the_belt_and_does_not_break_the_canonical_check(self):
        """harmonic-forge#820 (preclose): dropping a dead account by REWRITING the parsed
        --account-repos made the arguments differ from the canonical command, so the belt refused
        to start. It must start, warn loudly, and poll only the healthy accounts."""
        # The vh belt: its repos are all on the healthy account (harmonic-forge#917).
        argv = next(e for e in watch_lane_posts.CANONICAL_BELTS["1"]
                    if e["workspace"] == "vh")["argv"]
        dead = ([ "vitalharmony"], [("harmonicarchitect", "slot missing")])
        with patch.object(watch_lane_posts, "_verified_accounts", return_value=dead):
            outcome, err = self._run(list(argv), {"LANE": "1"})
        self.assertEqual(outcome, "looped", err)
        self.assertNotIn("canonical command", err)
        self.assertIn("harmonicarchitect is NOT polled", err)

    def test_a_dead_extra_account_is_named_on_stdout_once_per_process(self):
        """epoch-2 (cross-family): the stderr warning reached only the plugin
        belt's log; one stdout line now names the dropped account(s), once."""
        argv = next(e for e in watch_lane_posts.CANONICAL_BELTS["1"]
                    if e["workspace"] == "vh")["argv"]
        dead = (["vitalharmony"], [("harmonicarchitect", "slot missing")])
        out = io.StringIO()
        with patch.object(watch_lane_posts, "_DROPPED_ACCOUNTS_ANNOUNCED", False), \
                patch.object(watch_lane_posts, "_verified_accounts", return_value=dead), \
                contextlib.redirect_stdout(out):
            for _ in range(2):
                outcome, err = self._run(list(argv), {"LANE": "1"})
                self.assertEqual(outcome, "looped", err)
        lines = [line for line in out.getvalue().splitlines()
                 if line.startswith("belt-accounts-dropped:")]
        self.assertEqual(lines, ["belt-accounts-dropped: harmonicarchitect NOT polled by this "
                                 "belt (identity check failed); their repos get no events "
                                 "until the belt restarts with the login fixed "
                                 "(harmonic-forge#1746)"])
        with patch.object(watch_lane_posts, "_DROPPED_ACCOUNTS_ANNOUNCED", False), \
                contextlib.redirect_stdout(io.StringIO()) as two:
            self.assertFalse(watch_lane_posts.announce_dropped_accounts([]))
            self.assertTrue(watch_lane_posts.announce_dropped_accounts(["a", "b"]))
        self.assertIn("belt-accounts-dropped: a, b NOT polled", two.getvalue())

    def test_a_scoped_belt_never_inherits_the_unscoped_belts_seen_set(self):
        """harmonic-forge#917 sticky-wicket: the upgrade boundary is the #697 first-arm
        PRIMED announcement, never a copy of the account-wide seen-set (which is keyed
        by bare comment id and would silently settle other workspaces' markers)."""
        state = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, state, True)
        (state / "watermarks" / "l1+ql2").mkdir(parents=True)
        (state / "seen-l1+ql2.tsv").write_text("424242\temitted\n", encoding="utf-8")
        (state / "watermarks" / "l1+ql2" / "t").write_text("x", encoding="utf-8")
        entry = next(e for e in watch_lane_posts.CANONICAL_BELTS["2"]
                     if e["workspace"] == "vh")
        outcome, err = self._run(list(entry["argv"]), {"LANE": "2"}, state=str(state))
        self.assertEqual(outcome, "looped", err)
        scoped = state / "seen-l1+ql2@vh.tsv"
        self.assertNotIn("424242", scoped.read_text(encoding="utf-8")
                         if scoped.exists() else "")
        self.assertFalse((state / "watermarks" / "l1+ql2@vh" / "t").exists())

    def test_an_unscoped_belt_is_refused(self):
        """harmonic-forge#917: the pre-#917 account-wide command no longer matches."""
        argv = list(watch_lane_posts._BELT_ARGV["2"])
        outcome, err = self._run(argv, {"LANE": "2"})
        self.assertEqual(outcome, 2)
        self.assertIn("canonical command", err)

    def test_another_workspaces_belt_is_refused_by_the_watcher_itself(self):
        """harmonic-forge#917 preclose: the hook is not registered everywhere, so the
        watcher refuses a canonical entry for a workspace other than its checkout's."""
        entry = next(e for e in watch_lane_posts.CANONICAL_BELTS["2"]
                     if e["workspace"] == "vh")
        outcome, err = self._run(list(entry["argv"]), {"LANE": "2"},
                                 session_ws="leasepal")
        self.assertEqual(outcome, 2)
        self.assertIn("not this checkout's workspace", err)

    def test_an_undeclared_workspace_is_refused(self):
        argv = [*watch_lane_posts._BELT_ARGV["2"], "--workspace", "nowhere"]
        outcome, err = self._run(argv, {"LANE": "2"})
        self.assertEqual(outcome, 2)
        self.assertIn("canonical command", err)

    def test_each_workspace_belt_keeps_its_own_state(self):
        """harmonic-forge#917: belt_id carries the workspace, so two workspaces'
        Lane 2 belts never share watermarks, seen-sets or tick logs."""
        logs = {}
        # harmonic-forge#1507: the leasepal workspace's one repo moved to the
        # `leasepal` account (operator ruling 2026-11-23, P work deferred), so
        # its vitalharmony/harmonicarchitect belt correctly watches nothing and
        # refuses; the per-workspace state property is checked on the rest.
        for entry in [e for e in watch_lane_posts.CANONICAL_BELTS["2"]
                      if not e.get("repo") and e.get("workspace") != "leasepal"]:
            outcome, err = self._run(list(entry["argv"]), {"LANE": "2"})
            self.assertEqual(outcome, "looped", err)
            line = next(l for l in err.splitlines() if "tick log:" in l)
            logs[entry["workspace"]] = line
            self.assertIn(f"@{entry['workspace']}.jsonl", line)
        self.assertEqual(len(set(logs.values())), len(logs))

    def test_dropping_queue_for_l1_is_refused(self):
        argv = [a for a in watch_lane_posts.CANONICAL_BELTS["1"][0]["argv"]
                if a not in ("--queue-for", "l1")]
        outcome, err = self._run(argv, {"LANE": "1"})
        self.assertEqual(outcome, 2)
        self.assertIn("canonical command", err)

    def test_interval_60_is_refused(self):
        argv = _with_interval(watch_lane_posts.CANONICAL_BELTS["1"][0]["argv"], "60")
        outcome, err = self._run(argv, {"LANE": "1"})
        self.assertEqual(outcome, 2)
        self.assertIn("canonical command", err)

    def test_an_extra_unexpected_watch_value_is_refused(self):
        """Lane 1's canonical entry already watches l2 and l3 -- adding a
        third (l1, watching itself) must still be caught, proving the
        comparison is an exact-set match, not merely `>=` the required set."""
        argv = [*watch_lane_posts.CANONICAL_BELTS["1"][0]["argv"], "--watch", "l1"]
        outcome, err = self._run(argv, {"LANE": "1"})
        self.assertEqual(outcome, 2)
        self.assertIn("canonical command", err)

    def test_canonical_argv_in_a_different_order_is_accepted(self):
        """The comparison is over PARSED values (`vars(args)`, `--watch`
        sorted), not the raw token sequence -- so a reordering of the exact
        same canonical flags must be accepted, not refused."""
        canonical = watch_lane_posts.CANONICAL_BELTS["1"][0]["argv"]
        # Swap the two --watch pairs and move --interval 300 to the front.
        reordered = ["--interval", "300", "--all-worktrees", "--account-repos",
                     "vitalharmony,harmonicarchitect", "--watch", "l3", "--watch", "l2",
                     "--queue-for", "l1", "--deadline-seconds",
                     str(watch_lane_posts.MONITOR_LIFETIME_S),
                     "--workspace", watch_lane_posts.CANONICAL_BELTS["1"][0]["workspace"]]
        self.assertEqual(sorted(canonical), sorted(reordered),
                         "test fixture drifted from CANONICAL_BELTS['1']")
        outcome, _err = self._run(reordered, {"LANE": "1"})
        self.assertEqual(outcome, "looped",
                         "a reordered-but-identical canonical command must "
                         "reach the poll loop, not be refused")

    def test_lane_env_var_unset_is_refused(self):
        argv = watch_lane_posts.CANONICAL_BELTS["1"][0]["argv"]
        outcome, err = self._run(argv, None)
        self.assertEqual(outcome, 2)
        self.assertIn("LANE=1|2|3", err)

    def test_allow_abbrev_is_disabled(self):
        """AC1: `allow_abbrev=False` on the parser -- a glued/abbreviated
        form of a canonical flag must not silently parse as if spelled out,
        which would let it slip past the exact-match comparison undetected."""
        parser = argparse.ArgumentParser(allow_abbrev=False)
        # Build the real parser the way main() does, minus running main()
        # itself -- easiest done by asserting on the module-level behavior:
        # an abbreviated `--int` for `--interval` must be REJECTED by argparse
        # itself (unrecognized argument), proving abbreviation is off.
        argv = ["--all-worktrees", "--account-repos", "vitalharmony",
                "--queue-for", "l1", "--watch", "l2", "--watch", "l3",
                "--int", "300"]
        outcome, err = self._run(argv, {"LANE": "1"})
        self.assertEqual(outcome, 2)
        self.assertIn("unrecognized", err.lower())


class BeltLockTests(unittest.TestCase):
    """harmonic-forge#651 AC2. `_acquire_belt_lock` takes an exclusive,
    non-blocking `flock` -- a second instance while the first still holds it
    must exit 4, never block."""

    def test_second_attempt_while_first_holds_the_lock_exits_4(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp)
            lock_path = lock_dir / "belt-lane1.lock"
            marker = lock_dir / "acquired"
            holder_script = (
                "import fcntl, json, os, sys, time\n"
                "fh = open(sys.argv[1], 'a+')\n"
                "fcntl.flock(fh.fileno(), fcntl.LOCK_EX)\n"
                "fh.write(json.dumps({'pid': os.getpid(), 'start': 'test', "
                "'session_pid': None}))\n"
                "fh.flush()\n"
                "open(sys.argv[2], 'w').close()\n"
                "time.sleep(10)\n"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", holder_script, str(lock_path), str(marker)])
            try:
                deadline = time.time() + 5
                while not marker.exists():
                    if time.time() > deadline:
                        self.fail("holder subprocess never acquired the lock")
                    time.sleep(0.05)
                with patch("watch_lane_posts.BELT_LOCK_DIR", lock_dir), \
                     patch("watch_lane_posts._nearest_session_pid",
                          return_value=None):
                    with self.assertRaises(SystemExit) as caught:
                        watch_lane_posts._acquire_belt_lock("belt-lane1.lock")
                self.assertEqual(caught.exception.code, 4)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


class GitStalenessTests(unittest.TestCase):
    """harmonic-forge#651 AC3. Local-git-only staleness check: two temp
    repos, one standing in for `origin/main`, the local one deliberately one
    commit behind it (reproduced by advancing origin from a THIRD clone --
    resetting the local repo back a commit would just discard the same
    commit object, not exercise a real fetch of new history)."""

    def _run_git(self, args, cwd):
        result = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                                text=True, timeout=15)
        self.assertEqual(result.returncode, 0,
                         f"git {args} failed: {result.stderr}")
        return result.stdout.strip()

    def _init_repos(self, root: Path) -> Path:
        origin = root / "origin.git"
        origin.mkdir()
        self._run_git(["init", "--bare", "-b", "main"], cwd=origin)

        seed = root / "seed"
        seed.mkdir()
        self._run_git(["init", "-b", "main"], cwd=seed)
        self._run_git(["config", "user.email", "t@example.invalid"], cwd=seed)
        self._run_git(["config", "user.name", "T"], cwd=seed)
        (seed / "f.txt").write_text("a\n")
        self._run_git(["add", "f.txt"], cwd=seed)
        self._run_git(["commit", "-q", "-m", "A"], cwd=seed)
        self._run_git(["remote", "add", "origin", str(origin)], cwd=seed)
        self._run_git(["push", "-q", "origin", "main"], cwd=seed)

        local = root / "local"
        self._run_git(["clone", "-q", str(origin), str(local)], cwd=root)

        advancer = root / "advancer"
        self._run_git(["clone", "-q", str(origin), str(advancer)], cwd=root)
        self._run_git(["config", "user.email", "t@example.invalid"], cwd=advancer)
        self._run_git(["config", "user.name", "T"], cwd=advancer)
        (advancer / "f.txt").write_text("b\n")
        self._run_git(["commit", "-aq", "-m", "B"], cwd=advancer)
        self._run_git(["push", "-q", "origin", "main"], cwd=advancer)

        (local / "tools" / "gh").mkdir(parents=True)
        return local

    def _guard(self, local, merge=None):
        """Run the guard against `local` with os.execv patched (and the
        merge step optionally replaced). Returns (execv mock, SystemExit|None,
        stderr text)."""
        fake_file = local / "tools" / "gh" / "watch_lane_posts.py"
        caught = None
        with patch.object(watch_lane_posts, "__file__", str(fake_file)), \
             patch("staleness_ff.os.execv") as execv, \
             patch("sys.stderr", new_callable=io.StringIO) as err:
            ctx = patch("staleness_ff._merge_ff", side_effect=merge) if merge \
                else contextlib.nullcontext()
            with ctx:
                try:
                    watch_lane_posts._check_git_staleness(argparse.ArgumentParser())
                except SystemExit as exc:
                    caught = exc
        return execv, caught, err.getvalue()

    def _refuses(self, local, needle):
        before = self._run_git(["rev-parse", "HEAD"], cwd=local)
        main_before = self._run_git(["rev-parse", "refs/heads/main"], cwd=local)
        execv, caught, err = self._guard(local)
        self.assertIsNotNone(caught)
        self.assertEqual(caught.code, 2)
        self.assertIn(needle, err)
        execv.assert_not_called()
        self.assertEqual(self._run_git(["rev-parse", "HEAD"], cwd=local), before)
        self.assertEqual(self._run_git(["rev-parse", "refs/heads/main"], cwd=local),
                         main_before)

    def test_read_only_git_timeout_fails_open(self):
        """A timeout in a read-only check, before any write, fails open as the
        count phase does: no traceback, no refusal, no re-exec."""
        real = watch_lane_posts.staleness_ff._git

        def status_times_out(repo_root, *args):
            if args[:1] == ("status",):
                raise subprocess.TimeoutExpired(["git"], 15)
            return real(repo_root, *args)
        with tempfile.TemporaryDirectory() as tmp:
            local = self._init_repos(Path(tmp))
            with patch("staleness_ff._git", side_effect=status_times_out):
                execv, caught, err = self._guard(local)
            self.assertIsNone(caught)
            execv.assert_not_called()
            self.assertIn("fast-forward check failed", err)

    def test_merge_timeout_or_oserror_refuses(self):
        """Sticky-wicket PATCH (AC3): from merge --ff-only on the checkout may
        have changed, so a timeout or OSError there refuses, never fails open."""
        for exc in (subprocess.TimeoutExpired(["git"], 15), OSError("boom")):
            with tempfile.TemporaryDirectory() as tmp:
                local = self._init_repos(Path(tmp))
                execv, caught, err = self._guard(local, merge=exc)
                self.assertIsNotNone(caught)
                self.assertEqual(caught.code, 2)
                self.assertIn("merge --ff-only failed or timed out", err)
                execv.assert_not_called()

    def test_execv_failure_after_fast_forward_refuses(self):
        """Sticky-wicket PATCH (AC1): a failed re-exec after a successful
        fast-forward refuses, so the belt never runs pre-merge code."""
        with tempfile.TemporaryDirectory() as tmp:
            local = self._init_repos(Path(tmp))
            fake_file = local / "tools" / "gh" / "watch_lane_posts.py"
            with patch.object(watch_lane_posts, "__file__", str(fake_file)), \
                 patch("staleness_ff.os.execv", side_effect=OSError("exec failed")), \
                 patch("sys.stderr", new_callable=io.StringIO) as err:
                with self.assertRaises(SystemExit) as cm:
                    watch_lane_posts._check_git_staleness(argparse.ArgumentParser())
            self.assertEqual(cm.exception.code, 2)
            self.assertIn("fast-forwarded but re-exec failed", err.getvalue())

    def test_refuses_naming_a_rebase_in_progress(self):
        """AC4: a stopped rebase detaches HEAD; the refusal names the rebase."""
        with tempfile.TemporaryDirectory() as tmp:
            local = self._init_repos(Path(tmp))
            self._run_git(["checkout", "-q", "--detach"], cwd=local)
            (local / ".git" / "rebase-merge").mkdir()
            self._refuses(local, "rebase is in progress")

    def test_fast_forwards_and_reexecs_when_clean_on_main_and_behind(self):
        """harmonic-forge#1075 AC1 (flips the #651 refusal test)."""
        with tempfile.TemporaryDirectory() as tmp:
            local = self._init_repos(Path(tmp))
            old = self._run_git(["rev-parse", "HEAD"], cwd=local)
            execv, caught, err = self._guard(local)
            new = self._run_git(["rev-parse", "HEAD"], cwd=local)
            self.assertNotEqual(old, new)
            self.assertEqual(self._run_git(
                ["rev-list", "--count", "HEAD..origin/main"], cwd=local), "0")
            self.assertIn(f"fast-forwarded ~/harmonic-forge {old[:12]}..{new[:12]}", err)
            execv.assert_called_once_with(sys.executable, [sys.executable, *sys.argv])
            # After the (patched) re-exec, a second run finds 0 behind and continues.
            execv2, caught2, _ = self._guard(local)
            self.assertIsNone(caught2)
            execv2.assert_not_called()

    def test_refuses_when_dirty(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = self._init_repos(Path(tmp))
            (local / "f.txt").write_text("dirty\n")
            self._refuses(local, "dirty")

    def test_refuses_when_detached(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = self._init_repos(Path(tmp))
            self._run_git(["checkout", "-q", "--detach"], cwd=local)
            self._refuses(local, "detached")

    def test_refuses_on_another_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = self._init_repos(Path(tmp))
            self._run_git(["checkout", "-q", "-b", "other"], cwd=local)
            self._refuses(local, "not refs/heads/main")

    def test_refuses_when_diverged(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = self._init_repos(Path(tmp))
            self._run_git(["-c", "user.email=t@example.invalid", "-c", "user.name=T",
                           "commit", "-q", "--allow-empty", "-m", "L"], cwd=local)
            self._refuses(local, "diverged")

    def test_refuses_when_merge_in_progress(self):
        """AC4."""
        with tempfile.TemporaryDirectory() as tmp:
            local = self._init_repos(Path(tmp))
            head = self._run_git(["rev-parse", "HEAD"], cwd=local)
            (local / ".git" / "MERGE_HEAD").write_text(head + "\n")
            self._refuses(local, "merge is in progress")

    def test_failed_merge_with_zero_behind_reexecs(self):
        """AC3: a concurrent lane fast-forwarded first; our merge failed."""
        with tempfile.TemporaryDirectory() as tmp:
            local = self._init_repos(Path(tmp))

            def concurrent(repo_root):
                self._run_git(["merge", "-q", "--ff-only", "origin/main"], cwd=local)
                return 128, "fatal: Unable to create index.lock"
            execv, caught, _ = self._guard(local, merge=concurrent)
            execv.assert_called_once()

    def test_failed_merge_still_behind_refuses_with_git_message(self):
        """AC3: still behind after a failed merge -> refuse, nothing moved."""
        with tempfile.TemporaryDirectory() as tmp:
            local = self._init_repos(Path(tmp))
            before = self._run_git(["rev-parse", "HEAD"], cwd=local)
            execv, caught, err = self._guard(
                local, merge=lambda _r: (128, "fatal: Unable to create index.lock"))
            self.assertEqual(caught.code, 2)
            self.assertIn("index.lock", err)
            execv.assert_not_called()
            self.assertEqual(self._run_git(["rev-parse", "HEAD"], cwd=local), before)

    def test_fails_open_on_a_broken_git_invocation(self):
        """AC3: any git error must warn and continue, never block the belt."""
        with tempfile.TemporaryDirectory() as tmp:
            not_a_repo = Path(tmp) / "tools" / "gh"
            not_a_repo.mkdir(parents=True)
            fake_file = not_a_repo / "watch_lane_posts.py"
            with patch.object(watch_lane_posts, "__file__", str(fake_file)), \
                 patch("sys.stderr", new_callable=io.StringIO) as err:
                parser = argparse.ArgumentParser()
                watch_lane_posts._check_git_staleness(parser)  # must not raise
            self.assertIn("staleness check failed", err.getvalue())


class AccountFollowsTheRepo(unittest.TestCase):
    """harmonic-forge#804: `--repo harmonicarchitect/...` used to poll as the process-wide
    vitalharmony default, 404 on every call, and read as "no new work". `--repo` is
    `action="append"`, so `main()` hands the resolver a LIST; the first cut crashed on it
    (preclose, second pass), and its tests passed a bare string `main()` never produces."""

    def _parse(self, *argv):
        return watch_lane_posts._build_parser().parse_args(list(argv))

    def test_the_shape_parse_args_produces_is_a_list(self) -> None:
        self.assertEqual(self._parse("--repo", "vitalharmony/hrse").repo, ["vitalharmony/hrse"])

    def test_a_parsed_repo_list_resolves_to_its_manifest_account(self) -> None:
        args = self._parse("--repo", "vitalharmony/hrse")
        self.assertEqual(watch_lane_posts._account_for_repo_arg(args.repo, args.account_repos),
                         "vitalharmony")

    def test_account_repos_names_the_account_directly(self) -> None:
        args = self._parse("--account-repos", "harmonicarchitect", "--queue-for", "l2")
        self.assertEqual(watch_lane_posts._account_for_repo_arg(args.repo, args.account_repos),
                         "harmonicarchitect")

    def test_an_unregistered_or_missing_repo_falls_back_to_the_default(self) -> None:
        self.assertIsNone(watch_lane_posts._account_for_repo_arg(["someone/else"]))
        self.assertIsNone(watch_lane_posts._account_for_repo_arg(None))

    def test_a_repo_set_spanning_accounts_is_refused_not_polled_as_one(self) -> None:
        def account(repo):
            return {"a/x": "acct1", "b/y": "acct2"}[repo]
        with patch("manifest_identity.account_for", side_effect=account):
            with self.assertRaises(SystemExit) as caught:
                watch_lane_posts._account_for_repo_arg(["a/x", "b/y"])
        self.assertIn("spans accounts", str(caught.exception))

    def test_a_non_default_account_is_returned_for_its_repo(self) -> None:
        with patch("manifest_identity.account_for", return_value="harmonicarchitect"):
            self.assertEqual(
                watch_lane_posts._account_for_repo_arg(["harmonicarchitect/kenekted-platform"]),
                "harmonicarchitect")


class PerRepoAccountTests(unittest.TestCase):
    """harmonic-forge#820: one belt polls repos on more than one account, each through ITS slot."""

    def test_a_registered_repo_resolves_to_its_own_account(self) -> None:
        self.assertEqual(watch_lane_posts._account_of("kenekted/kenekted-platform"),
                         "harmonicarchitect")
        self.assertEqual(watch_lane_posts._account_of("vitalharmony/hrse"), "vitalharmony")

    def test_an_unregistered_repo_falls_back_to_the_process_account(self) -> None:
        self.assertEqual(watch_lane_posts._account_of("someone/else"), watch_lane_posts._ACCOUNT)

    def test_each_call_is_scoped_to_its_repos_account(self) -> None:
        seen = []
        base = _fake_conditional(count=0)
        with patch.object(watch_lane_posts._etag_cache, "conditional_get",
                          side_effect=lambda account, path, counter=None: seen.append(account) or base(account, path)):
            watch_lane_posts._fetch_comments("kenekted/kenekted-platform", 59, "2026-01-01T00:00:00Z")
            watch_lane_posts._fetch_comments("vitalharmony/hrse", 1, "2026-01-01T00:00:00Z")
        self.assertEqual(seen, ["harmonicarchitect", "vitalharmony"])

    def test_a_dead_extra_account_is_left_out_not_fatal(self) -> None:
        def assert_identity(account):
            if account == "harmonicarchitect":
                raise watch_lane_posts.IdentityMismatch("slot missing")
        with patch.object(watch_lane_posts, "assert_identity", side_effect=assert_identity):
            verified, skipped = watch_lane_posts._verified_accounts(
                "vitalharmony, harmonicarchitect", "vitalharmony")
        self.assertEqual(verified, ["vitalharmony"])
        self.assertEqual([a for a, _ in skipped], ["harmonicarchitect"])

    def test_every_healthy_account_is_kept_once(self) -> None:
        with patch.object(watch_lane_posts, "assert_identity"):
            verified, skipped = watch_lane_posts._verified_accounts(
                "vitalharmony,harmonicarchitect,harmonicarchitect", "vitalharmony")
        self.assertEqual((verified, skipped), (["vitalharmony", "harmonicarchitect"], []))


def _marker(kind: str, posted_by: str | None = "LANE1", extra: str = "") -> str:
    by = f" posted-by={posted_by};" if posted_by else ""
    return f"<!-- l1-post v1; kind={kind};{extra}{by} sha=abc -->"


class CommentWatchOwnershipTests(unittest.TestCase):
    """harmonic-forge#851 Part 1: a belt hears only the kinds its own lane owes
    (`KIND_OWNER`), plus unowned kinds -- never another lane's channel."""

    NOW = "2026-10-02T04:00:00Z"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.wm = Watermarks(root / "wm")
        self.seen = SeenSet(root / "seen.tsv")

    def tearDown(self):
        self.tmp.cleanup()

    def _emitted(self, bodies, self_lane, watch):
        comments = [{"id": str(i), "body": b, "created_at": self.NOW}
                    for i, b in enumerate(bodies, 1)]
        with patch("watch_lane_posts._fetch_comments", return_value=comments):
            lines, _ = watch_lane_posts.comment_watch_cycle(
                [("vitalharmony/hrse", 851)], set(watch), self.NOW, self.wm, self.seen,
                # An already-armed target (harmonic-forge#1469: a target seen for
                # the first time is primed whatever allow_priming says).
                {"vitalharmony/hrse#851"}, allow_priming=False, deferred_advances=[],
                self_lane=self_lane)
        return [line.rsplit(" — ", 1)[1] for line in lines]

    def test_lane2_belt_suppresses_lane3_channel_kinds(self):
        """AC1.1: the exact relay observed live on hrse#1888/#1897."""
        kinds = ["ready-for-l3", "ae", "sweep", "ae-and-sweep"]
        self.assertEqual(self._emitted([_marker(k) for k in kinds], "l2", {"l1"}), [])

    def test_lane2_belt_still_hears_its_own_kinds(self):
        bodies = [_marker("handoff"), _marker("rework"), _marker("discussion")]
        self.assertEqual(self._emitted(bodies, "l2", {"l1"}),
                         ["handoff", "rework", "discussion"])

    def test_lane2_belt_suppresses_misattributed_pass_gate_result(self):
        """AC1.1: a PASS gate result stamped LANE1 or LANE-unset classifies as
        `l1`; ownership keys on `kind=`, so it is suppressed whoever posted it."""
        pass_body = "## Lane 3 Gate Results — H1 — PASS\n\n**Verdict:** PASS\n\n"
        bodies = [pass_body + _marker("gate-result", "LANE1"),
                  pass_body + _marker("gate-result", "LANE-unset")]
        self.assertEqual(self._emitted(bodies, "l2", {"l1"}), [])

    FAIL_HEAD = "## Lane 3 Gate Results — H1 — FAIL\n\n**Verdict:** FAIL\n\n"

    def test_l2_comment_watch_drops_a_fail_gate_result(self):
        """harmonic-forge#1099 AC1 (kill check 2): Lane 2 takes work only from
        Lane 1, so no FAIL reaches Lane 2's comment watch, whoever posted it,
        marked or markerless."""
        for poster in ("LANE1", "LANE-unset", "LANE3"):
            with self.subTest(poster=poster):
                self.seen = SeenSet(Path(self.tmp.name) / f"seen-{poster}.tsv")
                fail = self.FAIL_HEAD + _marker("gate-result", poster)
                self.assertEqual(self._emitted([fail], "l2", {"l1"}), [])
        markerless = "## Lane 3 Gate Results — H851 — FAIL\n\n**Verdict:** FAIL\n"
        self.assertEqual(self._emitted([markerless], "l2", {"l1"}), [])

    def test_l2_comment_watch_drops_a_discussion_footered_gate_report(self):
        """F1099 preclose survivor 2: a gate report footered kind=discussion,
        from LANE1 or LANE-unset, is not Lane 2's news either."""
        for poster in ("LANE1", "LANE-unset"):
            with self.subTest(poster=poster):
                self.seen = SeenSet(Path(self.tmp.name) / f"seen-d-{poster}.tsv")
                fail = self.FAIL_HEAD + _marker("discussion", poster)
                self.assertEqual(self._emitted([fail], "l2", {"l1"}), [])

    def test_l1_comment_watch_prints_a_lane_unset_fail(self):
        """harmonic-forge#1099 AC2 (kill check 2b): Lane 1's belt watches only
        l2 and l3, so a FAIL stamped LANE-unset (lane `l1`) reaches it only
        through `_fail_owed_to_l1` -- and still does after a later discussion,
        which would hide it from the newest-marker-wins queue."""
        fail = self.FAIL_HEAD + _marker("gate-result", "LANE-unset")
        self.assertEqual(self._emitted([fail, _marker("discussion")], "l1", {"l2", "l3"}),
                         ["gate-result"])

    def test_l1_comment_watch_prints_a_fail_from_every_poster(self):
        head = self.FAIL_HEAD
        for poster in ("LANE1", "LANE-unset", "LANE3"):
            with self.subTest(poster=poster):
                self.seen = SeenSet(Path(self.tmp.name) / f"seen-{poster}.tsv")
                fail = head + _marker("gate-result", poster)
                self.assertEqual(self._emitted([fail], "l1", {"l2", "l3"}), ["gate-result"])

    def test_l1_comment_watch_drops_a_lane1_stamped_pass(self):
        """A PASS owes no review, so a LANE1-stamped one stays filtered by the
        poster-lane watch (Lane 1 never hears itself)."""
        pass_body = "## Lane 3 Gate Results — H1 — PASS\n\n**Verdict:** PASS\n\n"
        self.assertEqual(
            self._emitted([pass_body + _marker("gate-result", "LANE1")], "l1", {"l2", "l3"}), [])

    def test_lane2_belt_still_ignores_lane3_pass_and_ae(self):
        pass_body = "## Lane 3 Gate Results — H1 — PASS\n\n**Verdict:** PASS\n\n"
        bodies = [pass_body + _marker("gate-result", "LANE3"), _marker("ae", "LANE3")]
        self.assertEqual(self._emitted(bodies, "l2", {"l1"}), [])

    def test_lane3_belt_never_hears_a_fail(self):
        fail = ("## Lane 3 Gate Results — H1 — FAIL\n\n**Verdict:** FAIL\n\n"
                + _marker("gate-result", "LANE-unset"))
        self.assertEqual(self._emitted([fail], "l3", {"l1"}), [])

    def test_lane2_still_hears_plan_ratification_discussion(self):
        """A Plan-First ratification is a Lane 1 `discussion` (hrse#1584)."""
        self.assertEqual(self._emitted([_marker("discussion")], "l2", {"l1"}), ["discussion"])

    def test_lane3_belt_emits_its_own_channel_kinds(self):
        """AC1.2."""
        kinds = ["ready-for-l3", "ae", "sweep", "ae-and-sweep", "discussion"]
        self.assertEqual(self._emitted([_marker(k) for k in kinds], "l3", {"l1"}), kinds)

    def test_lane3_belt_suppresses_lane2_kinds(self):
        """AC1.2."""
        self.assertEqual(
            self._emitted([_marker("handoff"), _marker("rework")], "l3", {"l1"}), [])

    def test_lane1_belt_output_unchanged(self):
        """AC1.3: every kind Lane 2 or Lane 3 posts still reaches Lane 1, and so
        does a markerless status heading."""
        bodies = [_marker(k, "LANE2") for k in ("plan", "completion", "blocked", "finding",
                                                 "discussion")]
        bodies += [_marker(k, "LANE3") for k in ("spec", "gate-result", "discussion")]
        bodies.append("## L2D -- legacy, no marker")
        bodies.append("## Lane 3 Gate Results -- PASS")
        emitted = self._emitted(bodies, "l1", {"l2", "l3"})
        self.assertEqual(len(emitted), len(bodies), emitted)

    def test_unknown_kind_emitted_on_every_lane(self):
        """AC1.5: noise is recoverable; a silently dropped kind is not."""
        for lane, watch in (("l1", {"l2", "l3"}), ("l2", {"l1"}), ("l3", {"l1"})):
            with self.subTest(lane=lane):
                self.seen = SeenSet(Path(self.tmp.name) / f"seen-{lane}.tsv")
                poster = {"l1": "LANE2", "l2": "LANE1", "l3": "LANE1"}[lane]
                self.assertEqual(
                    self._emitted([_marker("brand-new-kind", poster)], lane, watch),
                    ["brand-new-kind"])

    def test_no_queue_lane_keeps_every_comment(self):
        """A non-queue invocation (`self_lane=None`) is unchanged."""
        self.assertEqual(self._emitted([_marker("ae")], None, {"l1"}), ["ae"])


class QueueCycleOwesTests(unittest.TestCase):
    """harmonic-forge#851 AC1.6, AC2.1, AC2.2: what a queued line obliges."""

    def _queue(self, bodies, lane, issue=851):
        with patch("watch_lane_posts._fetch_all_comments",
                   return_value=[{"body": b} for b in bodies]), \
             patch("watch_lane_posts._issue_meta", return_value=("open", set())):
            return discover_queue("vitalharmony/harmonic-forge", lane, {issue})[0]

    FAIL = "## Lane 3 Gate Results — FAIL\n\nTC2 failed.\n\n"
    PASS = "## Lane 3 Gate Results — PASS\n\nAll green.\n\n"

    def test_l3_owes_values(self):
        cases = {"ready-for-l3": "spec", "sweep": "gate", "ae-and-sweep": "gate",
                 "ae": "sweep-missing"}
        for kind, owes in cases.items():
            with self.subTest(kind=kind):
                self.assertEqual(self._queue([_marker(kind)], "l3"),
                                 {851: f"{kind} owes={owes}"})

    def test_queue_cycle_line_carries_owes(self):
        with patch("watch_lane_posts.discover_queue",
                   return_value=({851: "ready-for-l3 owes=spec"}, True)):
            _, lines, _ = watch_lane_posts.queue_cycle(
                ["vitalharmony/harmonic-forge"], "l3", {}, "2026-10-02T04:00:00Z",
                candidate_pairs={("vitalharmony/harmonic-forge", 851)})
        self.assertEqual(lines, ["vitalharmony/harmonic-forge#851 queued-for-l3 "
                                 "kind=ready-for-l3 owes=spec"])

    def test_plan_first_handoff_renders_owes_plan(self):
        self.assertEqual(self._queue([_marker("handoff", extra=" plan-first=true;")], "l2"),
                         {851: "handoff owes=plan"})

    def test_implement_handoff_renders_owes_implement(self):
        self.assertEqual(self._queue([_marker("handoff", extra=" plan-first=false;")], "l2"),
                         {851: "handoff owes=implement"})

    def test_a_quoted_superseded_footer_never_sets_owes(self):
        """Reforge ruling, fix 2: the handoff's own (last) footer decides,
        never a `>`-quoted older one above it, in either direction."""
        quoted_true = "> " + _marker("handoff", extra=" plan-first=true;")
        quoted_false = "> " + _marker("handoff", extra=" plan-first=false;")
        own_false = _marker("handoff", extra=" plan-first=false;")
        own_true = _marker("handoff", extra=" plan-first=true;")
        self.assertEqual(self._queue([f"{quoted_true}\n\nNew handoff.\n\n{own_false}"], "l2"),
                         {851: "handoff owes=implement"})
        self.assertEqual(self._queue([f"{quoted_false}\n\nNew handoff.\n\n{own_true}"], "l2"),
                         {851: "handoff owes=plan"})

    def test_a_quoted_footer_never_sets_the_queued_kind(self):
        """Sticky-wicket PATCH (epoch 2): `_classify` and `_queue_owes` share
        one reader, so the kind and `owes=` both come from the own footer."""
        quoted_handoff = "> " + _marker("handoff", extra=" plan-first=true;")
        own_rework = _marker("rework")
        self.assertEqual(self._queue([f"{quoted_handoff}\n\nRework.\n\n{own_rework}"], "l2"),
                         {851: "rework owes=fix"})
        quoted_rework = "> " + _marker("rework")
        own_handoff = _marker("handoff", extra=" plan-first=false;")
        self.assertEqual(self._queue([f"{quoted_rework}\n\nHandoff.\n\n{own_handoff}"], "l2"),
                         {851: "handoff owes=implement"})

    def test_handoff_without_plan_first_field_is_fail_safe_plan(self):
        self.assertEqual(self._queue([_marker("handoff")], "l2"), {851: "handoff owes=plan"})

    def test_rework_owes_fix(self):
        self.assertEqual(self._queue([_marker("rework")], "l2"), {851: "rework owes=fix"})

    def _queue_l1(self, bodies, sticky=False):
        with patch("watch_lane_posts._sticky_wicket_owed", return_value=sticky):
            return self._queue(bodies, "l1")

    def test_fail_from_lane3_does_not_queue_to_l2(self):
        """harmonic-forge#1099 AC1 (kill check 1): a gate result of any verdict
        is never Lane 2's trigger, whoever posted it."""
        for poster in ("LANE3", "LANE1", "LANE-unset"):
            with self.subTest(poster=poster):
                self.assertEqual(
                    self._queue([self.FAIL + _marker("gate-result", poster)], "l2"), {})
        self.assertEqual(self._queue(["## Lane 3 Gate Results — FAIL\n\nTC2 failed."], "l2"), {})
        self.assertNotIn("gate-result", watch_lane_posts.QUEUE_KINDS["l2"])
        self.assertNotIn("gate-result", watch_lane_posts.OWES["l2"])
        self.assertNotIn("l2", watch_lane_posts.QUEUE_ANY_POSTER_KINDS)

    def test_fail_from_lane3_queues_to_l1_owes_fail_review(self):
        """harmonic-forge#1099 AC2 (kill check 3)."""
        self.assertEqual(self._queue_l1([self.FAIL + _marker("gate-result", "LANE3")]),
                         {851: "gate-result owes=fail-review"})

    def test_fail_from_lane_unset_and_lane1_queues_to_l1(self):
        """harmonic-forge#1099 AC2 (kill check 3): any poster, through
        `QUEUE_ANY_POSTER_KINDS["l1"]` -- a LANE1 stamp is not in
        `QUEUE_POSTERS["l1"]`."""
        for poster in ("LANE-unset", "LANE1"):
            with self.subTest(poster=poster):
                self.assertEqual(
                    self._queue_l1([self.FAIL + _marker("gate-result", poster)]),
                    {851: "gate-result owes=fail-review"})

    def test_fail_shapes_the_poster_accepts_all_queue_to_l1(self):
        """Preclose pass 1 survivor 1: the verdict is read the way gate_ci reads
        it -- heading OR lead block -- and any heading level the poster takes."""
        shapes = {
            "lead-block verdict": "## Lane 3 Gate Results — H851\n\n**Verdict:** FAIL\n**Finding:** x\n\n",
            "### heading": "### Lane 3 Gate Results — FAIL\n\nTC2 failed.\n\n",
            "unreadable verdict": "## Lane 3 Gate Results — H851\n\nNo verdict stated anywhere.\n\n",
        }
        for name, body in shapes.items():
            with self.subTest(shape=name):
                self.assertEqual(self._queue_l1([body + _marker("gate-result", "LANE3")]),
                                 {851: "gate-result owes=fail-review"})

    def test_markerless_fail_gate_result_queues_to_l1(self):
        """Most of the historical corpus carries no kind footer."""
        self.assertEqual(self._queue_l1(["## Lane 3 Gate Results — FAIL\n\nTC2 failed."]),
                         {851: "gate-result owes=fail-review"})

    def test_pass_queues_to_no_lane(self):
        """harmonic-forge#1099 AC2 (kill check 6): a PASS or BLOCKED owes no
        review; Lane 1 owes the close or the unblock, which is not queued."""
        for verdict in ("PASS", "BLOCKED"):
            body = f"## Lane 3 Gate Results — H851\n\n**Verdict:** {verdict}\n\n"
            for lane in ("l1", "l2", "l3"):
                with self.subTest(verdict=verdict, lane=lane):
                    with patch("watch_lane_posts._sticky_wicket_owed", return_value=False):
                        self.assertEqual(
                            self._queue([body + _marker("gate-result", "LANE3")], lane), {})
        self.assertEqual(self._queue_l1([self.PASS + _marker("gate-result", "LANE3")]), {})

    def test_blocked_newest_keeps_an_owed_sticky_wicket(self):
        """F1099 preclose survivor 1: a PASS or BLOCKED newest does not drop an
        uncovered sticky-wicket trigger from Lane 1's queue."""
        for verdict in ("PASS", "BLOCKED"):
            with self.subTest(verdict=verdict):
                body = f"## Lane 3 Gate Results — H851\n\n**Verdict:** {verdict}\n\n"
                self.assertEqual(
                    self._queue_l1([body + _marker("gate-result", "LANE3")], sticky=True),
                    {851: f"gate-result owes={watch_lane_posts.STICKY_OWES}"})

    def test_markerless_fail_at_any_heading_level_queues_to_l1(self):
        """F1099 preclose survivor 3: every heading level `_is_gate_report`
        accepts classifies as a Lane 3 post, so the FAIL reaches Lane 1."""
        for hashes in ("#", "###", "####"):
            with self.subTest(hashes=hashes):
                body = f"{hashes} Lane 3 Gate Results — H851\n\n**Verdict:** FAIL\n"
                self.assertEqual(self._queue_l1([body]), {851: "gate-result owes=fail-review"})

    def test_finding_footered_gate_report_still_queues_to_l1(self):
        """F1099 preclose pass 2 survivor 2: a gate-report FAIL footered
        kind=finding is not skipped as a Lane 2 finding."""
        body = "## Lane 3 Gate Results — H851\n\n**Verdict:** FAIL\n\n"
        self.assertEqual(self._queue_l1([body + _marker("finding", "LANE2")]),
                         {851: "gate-result owes=fail-review"})

    def test_second_fail_renders_owes_sticky_wicket(self):
        """harmonic-forge#1099 AC2 (kill check 4): a sticky-owed FAIL renders
        `STICKY_OWES`, not `fail-review`."""
        self.assertEqual(
            self._queue_l1([self.FAIL + _marker("gate-result", "LANE3")], sticky=True),
            {851: f"gate-result owes={watch_lane_posts.STICKY_OWES}"})
        self.assertEqual(watch_lane_posts.STICKY_OWES, "sticky-wicket")

    def test_lane1_rework_newest_drops_fail_from_l1_and_queues_fix_to_l2(self):
        """harmonic-forge#1099 AC2: Lane 1's own rework ends its review, and is
        Lane 2's only trigger."""
        bodies = [self.FAIL + _marker("gate-result", "LANE3"), _marker("rework", "LANE1")]
        self.assertEqual(self._queue_l1(bodies), {})
        self.assertEqual(self._queue(bodies, "l2"), {851: "rework owes=fix"})

    def test_any_poster_exception_does_not_widen_handoff(self):
        """The per-kind exception never lets a Lane 2 `handoff` queue to Lane 2."""
        self.assertEqual(self._queue([_marker("handoff", "LANE2")], "l2"), {})

    def test_l3_spec_queues_to_l1(self):
        """AC2.2."""
        self.assertEqual(self._queue([_marker("spec", "LANE3")], "l1"),
                         {851: "spec owes=spec-review"})
        self.assertIn("l3", watch_lane_posts.QUEUE_POSTERS["l1"])

    def test_recorded_fail_gate_result_is_a_candidate_for_l1_not_l2(self):
        """The no-network pre-filter honors the same any-poster exception,
        now Lane 1's (harmonic-forge#1099)."""
        got = {}
        with tempfile.TemporaryDirectory() as tmp:
            for poster in ("l3", "l1"):
                Path(tmp, "a.json").write_text(json.dumps({
                    "repo": "vitalharmony/harmonic-forge", "issue": 851, "kind": "gate-result",
                    "posted_by": poster, "posted_at": "2026-10-02T03:00:00Z"}))
                for lane in ("l1", "l2"):
                    got[(poster, lane)] = watch_lane_posts.read_queue_candidates(
                        ["vitalharmony/harmonic-forge"], lane,
                        now=dt.datetime(2026, 10, 2, 4, tzinfo=dt.UTC), base_dir=Path(tmp))
        for poster in ("l3", "l1"):
            self.assertEqual(got[(poster, "l1")], {("vitalharmony/harmonic-forge", 851)})
            self.assertEqual(got[(poster, "l2")], set())


class TickRateLimitSnapshotTests(unittest.TestCase):
    """harmonic-forge#959 AC1: `ratelimit` is this tick's snapshot. The tick
    clears it where it snapshots the call counts, before any call."""

    def test_the_tick_clears_ratelimit_beside_the_call_snapshot(self):
        import inspect
        import watch_lane_posts
        src = inspect.getsource(watch_lane_posts._main)
        start = src.index("_calls_at_start = (")
        self.assertIn("_COUNTER.ratelimit.clear()", src[start:start + 900])
        self.assertIn("ratelimit=dict(_COUNTER.ratelimit)", src)


class QueueNoiseFilterTests(unittest.TestCase):
    """Operator ruling 2026-09-14 (harmonic-forge#663)."""

    def test_l2_and_l3_exclude_epic_and_tooling_exception(self):
        from watch_lane_posts import queue_qualifiers
        for lane in ("l2", "l3"):
            excluded = queue_qualifiers("vitalharmony/hrse", lane)
            self.assertIn("epic", excluded)
            self.assertIn("tooling-exception", excluded)
            self.assertNotIn("milestone", excluded)

    def test_l1_keeps_tooling_exception_issues(self):
        from watch_lane_posts import queue_qualifiers
        excluded = queue_qualifiers("vitalharmony/hrse", "l1")
        self.assertIn("epic", excluded)
        self.assertNotIn("tooling-exception", excluded)

    def test_discover_queue_actually_calls_queue_qualifiers(self):
        """harmonic-forge#686 preclose finding: `discover_queue` used to
        reimplement this filter inline from the constants directly, leaving
        `queue_qualifiers` an untested orphan the two tests above exercised
        in isolation -- a change to one could silently stop matching the
        other. Patching `queue_qualifiers` itself and asserting it was
        actually called (not just that its constants happen to still agree)
        is what ties them back together."""
        calls = []
        def spy(repo, lane):
            calls.append((repo, lane))
            return frozenset({"epic"})
        with patch("watch_lane_posts.queue_qualifiers", side_effect=spy), \
             patch("watch_lane_posts._issue_meta", return_value=("open", set())), \
             patch("watch_lane_posts._fetch_all_comments", return_value=[]):
            discover_queue("vitalharmony/hrse", "l3", {1530})
        self.assertIn(("vitalharmony/hrse", "l3"), calls)

    # `test_discover_queue_passes_qualifiers_to_search` was removed by
    # harmonic-forge#686: `discover_queue` no longer searches, so there are
    # no qualifiers to pass to one. The filter `queue_qualifiers` used to
    # express as a search qualifier is restored below as a per-issue label
    # check instead -- `DiscoverQueueLabelFilterTests`.


class DiscoverQueueLabelFilterTests(unittest.TestCase):
    """harmonic-forge#686 preclose finding: `_search_candidates` applied
    `queue_qualifiers`' filter as a search qualifier; removing the search
    left the filter defined but never called, so an epic or a Lane-1-owned
    Tooling Exception issue could land on Lane 2/3's queue the moment a
    worktree or `--issues` handed its number in as a candidate."""

    HANDOFF = "## Handoff\n\n<!-- l1-post v1; kind=handoff; posted-by=LANE1 -->"

    def test_an_epic_labeled_candidate_is_never_queued(self):
        with patch("watch_lane_posts._issue_meta", return_value=("open", {"epic"})), \
             patch("watch_lane_posts._fetch_all_comments",
                   return_value=[{"body": self.HANDOFF}]):
            queue, ok = discover_queue("vitalharmony/hrse", "l2", {1})
        self.assertTrue(ok)
        self.assertEqual(queue, {})

    def test_a_tooling_exception_candidate_is_never_queued_for_l2_or_l3(self):
        with patch("watch_lane_posts._issue_meta",
                   return_value=("open", {"tooling-exception"})), \
             patch("watch_lane_posts._fetch_all_comments",
                   return_value=[{"body": self.HANDOFF}]):
            for lane in ("l2", "l3"):
                with self.subTest(lane=lane):
                    queue, ok = discover_queue("vitalharmony/hrse", lane, {1})
                    self.assertTrue(ok)
                    self.assertEqual(queue, {})

    def test_a_tooling_exception_candidate_still_queues_for_l1(self):
        """Lane 1 owns Tooling Exception issues -- the filter is asymmetric,
        matching `queue_qualifiers`."""
        with patch("watch_lane_posts._issue_meta",
                   return_value=("open", {"tooling-exception"})), \
             patch("watch_lane_posts._fetch_all_comments",
                   return_value=[{"body":
                       "## Plan\n\n<!-- l1-post v1; kind=plan; posted-by=LANE2 -->"}]):
            queue, ok = discover_queue("vitalharmony/hrse", "l1", {1})
        self.assertTrue(ok)
        self.assertEqual(queue, {1: "plan owes=plan-review"})

    def test_a_label_fetch_failure_does_not_drop_the_repo_for_l1(self):
        """Fail open on the filter itself for Lane 1 (distinct from a
        comment-fetch failure, which still fails the repo per
        `DiscoverQueueFailsClosedPerIssueTests`): an unfetchable label set
        must not make Lane 1's real, classifiable work disappear. For l2/l3
        the issue is held instead (harmonic-forge#1828,
        `UnreadableLabelsHoldL2L3Tests`)."""
        with patch("watch_lane_posts._issue_meta", return_value=(None, None)), \
             patch("watch_lane_posts._fetch_all_comments",
                   return_value=[{"body":
                       "## Plan\n\n<!-- l1-post v1; kind=plan; posted-by=LANE2 -->"}]):
            queue, ok = discover_queue("vitalharmony/hrse", "l1", {1})
        self.assertTrue(ok)
        self.assertEqual(queue, {1: "plan owes=plan-review"})


class UnreadableLabelsHoldL2L3Tests(unittest.TestCase):
    """harmonic-forge#1828. On 2026-12-10 the belt queued three Lane 1 Tooling
    Exception handoffs to Lane 2: the label read failed, `_issue_meta` returned
    `(None, None, None)`, and the `tooling-exception` exclusion was skipped.
    For l2/l3 an unreadable label set now holds the candidate for the cycle
    (AC1), reported once on stderr (AC4); `_fail_may_reach` agrees (AC2); and
    Lane 1's queue keeps failing open."""

    REPO = "vitalharmony/hrse"
    UNREADABLE = (None, None, None)
    HANDOFF = "## Handoff\n\n<!-- l1-post v1; kind=handoff; posted-by=LANE1 -->"
    READY = "body\n<!-- l1-post v1; kind=ready-for-l3; posted-by=LANE1 -->"
    PLAN = "## Plan\n\n<!-- l1-post v1; kind=plan; posted-by=LANE2 -->"

    def _cycle(self, lane, body, meta, last=None, issue=1690):
        out, err = io.StringIO(), io.StringIO()
        with patch("watch_lane_posts._issue_meta", return_value=meta), \
             patch("watch_lane_posts._fetch_all_comments", return_value=[{"body": body}]), \
             patch("watch_lane_posts._sticky_wicket_owed", return_value=False), \
             patch("sys.stdout", out), patch("sys.stderr", err):
            queue, lines, ok = watch_lane_posts.queue_cycle(
                [self.REPO], lane, dict(last or {}), "2026-12-10T12:00:00Z",
                candidate_pairs={(self.REPO, issue)})
        return queue, lines, ok, out.getvalue(), err.getvalue()

    def test_no_queued_line_for_l2_or_l3_and_one_stderr_note(self):
        for lane, body in (("l2", self.HANDOFF), ("l3", self.READY)):
            with self.subTest(lane=lane):
                queue, lines, ok, out, err = self._cycle(lane, body, self.UNREADABLE)
                self.assertFalse([l for l in lines if "queued-for-" in l],
                                 f"an unreadable label set must not queue to {lane}: {lines!r}")
                self.assertNotIn((self.REPO, 1690), queue)
                note = (f"[watch_lane_posts] {self.REPO}#1690: labels unreadable; "
                        f"not queued to {lane} this cycle")
                self.assertEqual(err.count(note), 1, err)

    def test_the_skip_note_is_never_on_stdout(self):
        for lane, body in (("l2", self.HANDOFF), ("l3", self.READY)):
            with self.subTest(lane=lane):
                queue, lines, ok, out, err = self._cycle(lane, body, self.UNREADABLE)
                self.assertNotIn("labels unreadable", out)
                self.assertFalse([l for l in lines if "labels unreadable" in l])
                self.assertIn("labels unreadable", err)

    def test_l1_still_queues_on_an_unreadable_label_set(self):
        queue, lines, ok, out, err = self._cycle("l1", self.PLAN, self.UNREADABLE)
        self.assertIn(f"{self.REPO}#1690 queued-for-l1 kind=plan owes=plan-review", lines)
        self.assertNotIn("labels unreadable", err)

    def test_a_previously_queued_l2_issue_is_carried_forward_not_retracted(self):
        """Tick 1 reads the labels (a non-TE issue) and queues it to l2. Tick 2's
        label read fails: the issue is held like a failed comment fetch, so the
        prior queue carries forward and no `left-queue-for-l2` is emitted."""
        queue1, lines1, ok1, *_ = self._cycle("l2", self.HANDOFF, ("open", set(), None))
        self.assertTrue([l for l in lines1 if l.startswith(f"{self.REPO}#1690 queued-for-l2 kind=handoff")],
                        lines1)
        queue2, lines2, ok2, *_ = self._cycle("l2", self.HANDOFF, self.UNREADABLE, last=queue1)
        self.assertFalse([l for l in lines2 if "left-queue-for-l2" in l],
                         f"a failed label read must not retract: {lines2!r}")
        self.assertIn((self.REPO, 1690), queue2)
        self.assertNotIn(self.REPO, ok2)

    def test_fail_may_reach_holds_l2_l3_and_delivers_l1(self):
        with patch("watch_lane_posts._issue_meta", return_value=self.UNREADABLE):
            self.assertFalse(watch_lane_posts._fail_may_reach(self.REPO, 1690, "l2"))
            self.assertFalse(watch_lane_posts._fail_may_reach(self.REPO, 1690, "l3"))
            self.assertTrue(watch_lane_posts._fail_may_reach(self.REPO, 1690, "l1"))


class CommentWatchToolingExceptionHoldTests(unittest.TestCase):
    """harmonic-forge#1828 AC7 (operator decision 39, preclose pass-1 finding 1):
    Lane 2's belt printed a Lane 1 handoff on a Tooling Exception issue through
    the comment watch, whatever the labels. For `self_lane` l2/l3 the comment
    watch now emits no line for any post on a `tooling-exception` issue; an
    unreadable label set defers the issue through the fetch-failure path; Lane
    1's comment watch is unchanged."""

    NOW = "2026-12-10T12:00:00Z"
    LATER = "2026-12-10T12:05:00Z"
    REPO = "vitalharmony/harmonic-forge"
    ISSUE = 1828
    TE = ("open", {"tooling-exception", "tooling", "infrastructure"}, None)
    PLAIN = ("open", {"tooling", "infrastructure"}, None)
    UNREADABLE = (None, None, None)
    BODIES = (_marker("handoff", extra=" plan-first=false;"),
              _marker("ready-for-l3"),
              _marker("discussion"),
              # Markerless: classifies by heading alone, as an l2 status post.
              "## L2D — F1828\n\nImplementation posted.")
    WATCH = {"l1": {"l2", "l3"}, "l2": {"l1"}, "l3": {"l1", "l2"}}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.account = watch_lane_posts._account_of(self.REPO)
        self.key = watch_lane_posts._wm_key(self.REPO, self.ISSUE)

    def _state(self, name):
        return Watermarks(self.root / name / "wm"), SeenSet(self.root / name / "seen.tsv")

    def _cycle(self, lane, meta, bodies, state, now=None, rec=None):
        wm, seen = state
        comments = [{"id": str(i), "body": b, "created_at": self.NOW,
                     "updated_at": self.NOW} for i, b in enumerate(bodies, 1)]
        with patch("watch_lane_posts._fetch_comments", return_value=comments), \
             patch("watch_lane_posts._issue_meta", return_value=meta), \
             patch.object(watch_lane_posts._tasklist_owed, "record_if_stale",
                          rec or MagicMock()), \
             patch("sys.stderr", io.StringIO()):
            lines, fetch_failed = watch_lane_posts.comment_watch_cycle(
                [(self.REPO, self.ISSUE)], self.WATCH[lane], now or self.NOW, wm, seen,
                # An already-armed target (harmonic-forge#1469).
                {f"{self.REPO}#{self.ISSUE}"}, allow_priming=False,
                deferred_advances=[], self_lane=lane)
        return lines, fetch_failed

    def test_a_te_issue_gives_l2_and_l3_no_line_and_still_reaches_l1(self):
        for lane in ("l2", "l3"):
            with self.subTest(lane=lane):
                control, _ = self._cycle(lane, self.PLAIN, self.BODIES, self._state(f"{lane}-plain"))
                self.assertTrue(control, f"the same posts must reach {lane} off a TE issue")
                state = self._state(f"{lane}-te")
                rec = MagicMock()
                lines, fetch_failed = self._cycle(lane, self.TE, self.BODIES, state, rec=rec)
                self.assertEqual(lines, [], f"a TE issue must give {lane} no line: {lines!r}")
                self.assertFalse(fetch_failed)
                # Skip sits after the task-list refresh, and is not a deferral.
                self.assertTrue(rec.called, "the task-list refresh must still run on a TE issue")
                self.assertIsNotNone(state[0].get(self.account, self.key),
                                     "a TE issue's watermark advances: its posts are not owed")
        lines, _ = self._cycle("l1", self.TE, self.BODIES, self._state("l1-te"))
        self.assertIn(f"{self.REPO}#{self.ISSUE} l2 — ## L2D — F1828", lines)

    def test_unreadable_labels_defer_the_issue_and_emit_once_readable(self):
        state = self._state("l2-unreadable")
        lines, fetch_failed = self._cycle("l2", self.UNREADABLE, self.BODIES[:1], state)
        self.assertEqual(lines, [])
        self.assertTrue(fetch_failed)
        self.assertIsNone(state[0].get(self.account, self.key),
                          "an unreadable label set must hold the watermark")
        lines, fetch_failed = self._cycle("l2", self.PLAIN, self.BODIES[:1], state, now=self.LATER)
        self.assertFalse(fetch_failed)
        self.assertEqual([l.rsplit(" — ", 1)[1] for l in lines], ["handoff"])
        # Lane 1 reads no labels here: unchanged on the same stub.
        lines, fetch_failed = self._cycle("l1", self.UNREADABLE, self.BODIES[3:], self._state("l1-u"))
        self.assertFalse(fetch_failed)
        self.assertTrue(lines)

    def test_a_non_te_issues_plan_first_discussion_still_reaches_l2(self):
        lines, fetch_failed = self._cycle("l2", self.PLAIN, (_marker("discussion"),),
                                          self._state("l2-discussion"))
        self.assertFalse(fetch_failed)
        self.assertEqual([l.rsplit(" — ", 1)[1] for l in lines], ["discussion"])


class DiscoverQueueActiveMilestoneTests(unittest.TestCase):
    """harmonic-forge#952: a candidate whose milestone is set and outside the
    project's `active_milestones` is skipped, reported on stderr only, and
    left in the store; no milestone, or no list, queues as before."""

    HANDOFF = "## Handoff\n\n<!-- l1-post v1; kind=handoff; posted-by=LANE1 -->"

    def run_queue(self, repo: str, milestone: str | None, active: frozenset[str]):
        err, out = io.StringIO(), io.StringIO()
        with patch("watch_lane_posts._issue_meta", return_value=("open", set(), milestone)), \
             patch("watch_lane_posts._active_milestones", return_value=active), \
             patch("watch_lane_posts._fetch_all_comments", return_value=[{"body": self.HANDOFF}]), \
             patch("watch_lane_posts.belt_candidates.retire_candidate") as retire, \
             patch("sys.stderr", err), patch("sys.stdout", out):
            queue, ok = discover_queue(repo, "l2", {1})
        self.assertTrue(ok)
        retire.assert_not_called()
        return queue, err.getvalue(), out.getvalue()

    def test_an_in_release_candidate_is_queued(self):
        queue, _, _ = self.run_queue("vitalharmony/hrse", "3.0", frozenset({"3.0"}))
        self.assertEqual(queue, {1: "handoff owes=plan"})

    def test_an_out_of_release_candidate_is_skipped_and_reported_on_stderr(self):
        queue, err, out = self.run_queue("vitalharmony/hrse", "3.2", frozenset({"3.0"}))
        self.assertEqual(queue, {})
        self.assertIn("skipped-out-of-release vitalharmony/hrse#1 milestone=3.2", err)
        self.assertEqual(out, "")

    def test_a_candidate_with_no_milestone_is_queued(self):
        queue, _, _ = self.run_queue("vitalharmony/hrse", None, frozenset({"3.0"}))
        self.assertEqual(queue, {1: "handoff owes=plan"})

    def test_no_list_means_no_filtering(self):
        queue, _, _ = self.run_queue("vitalharmony/hrse", "3.2", frozenset())
        self.assertEqual(queue, {1: "handoff owes=plan"})

    def test_harmonic_forge_is_unaffected_by_the_shipped_manifest(self):
        # harmonic-forge#1382 C1: forge's release is @current-release, so a
        # turnover from 0.3 to 0.4 moves the belt with R-0404 and the filing gate.
        watch_lane_posts._TICK_RELEASE.clear()
        with patch.object(watch_lane_posts, "_current_release", _REAL_CURRENT_RELEASE), \
             patch("watch_lane_posts._etag_cache.conditional_get", _fake_milestones(["0.4", "Later"])):
            self.assertEqual(watch_lane_posts._active_milestones("vitalharmony/harmonic-forge"),
                             frozenset({"0.4"}))
        watch_lane_posts._TICK_RELEASE.clear()
        with patch.object(watch_lane_posts, "_current_release", _REAL_CURRENT_RELEASE), \
             patch("watch_lane_posts._etag_cache.conditional_get", _fake_milestones(["Later", "Platform", "3.3"])):
            self.assertEqual(watch_lane_posts._active_milestones("vitalharmony/hrse"), frozenset({"3.3", "Platform"}))
        watch_lane_posts._TICK_RELEASE.clear()

    def _forge_tick(self, milestones):
        """harmonic-forge#1382 P3: a forge-shaped repo (`@current-release`, no
        open milestone); returns the milestones reads one queue pass made."""
        watch_lane_posts._TICK_RELEASE.clear()
        project = [type("P", (), {"repo": "vitalharmony/harmonic-forge",
                                  "active_milestones": ("@current-release",)})()]
        fake, calls = _fake_milestones([]), []

        def counting(account, path, counter=None):
            calls.append(path)
            return fake(account, path, counter)
        with patch("watch_lane_posts.onboard_manifest.load", return_value=project), \
             patch.object(watch_lane_posts, "_current_release", _REAL_CURRENT_RELEASE), \
             patch("watch_lane_posts._etag_cache.conditional_get", counting), \
             patch("watch_lane_posts._issue_meta", side_effect=lambda r, n: ("open", set(), milestones[n])), \
             patch("watch_lane_posts._fetch_all_comments", return_value=[{"body": self.HANDOFF}]), \
             patch("watch_lane_posts.belt_candidates.retire_candidate"), \
             patch("sys.stderr", io.StringIO()), patch("sys.stdout", io.StringIO()):
            queue, ok = discover_queue("vitalharmony/harmonic-forge", "l2", set(milestones))
        watch_lane_posts._TICK_RELEASE.clear()
        self.assertTrue(ok)
        return queue, [c for c in calls if "milestones" in c]

    def test_unmilestoned_candidates_make_no_milestones_read(self):
        queue, reads = self._forge_tick({1: None, 2: None})
        self.assertEqual(queue, {1: "handoff owes=plan", 2: "handoff owes=plan"})
        self.assertEqual(reads, [])

    def test_a_milestoned_candidate_still_reads_the_release(self):
        # The zero-read test above is not vacuous: the read path is live.
        _, reads = self._forge_tick({1: None, 2: "Later"})
        self.assertEqual(len(reads), 1)

    # harmonic-forge#1489: `@current-release` (every read patched, N6).
    def _token(self, titles=None, raise_=None):
        watch_lane_posts._TICK_RELEASE.clear()
        project = [type("P", (), {"repo": "vitalharmony/hrse",
                                  "active_milestones": ("@current-release", "Platform")})()]
        fake = _fake_milestones(titles or [], raise_=raise_)
        calls = []

        def counting(account, path, counter=None):
            calls.append(path)
            return fake(account, path, counter)
        err = io.StringIO()
        with patch("watch_lane_posts.onboard_manifest.load", return_value=project), \
             patch.object(watch_lane_posts, "_current_release", _REAL_CURRENT_RELEASE), \
             patch("watch_lane_posts._etag_cache.conditional_get", counting), patch("sys.stderr", err):
            first = watch_lane_posts._active_milestones("vitalharmony/hrse")
            second = watch_lane_posts._active_milestones("vitalharmony/hrse")
        watch_lane_posts._TICK_RELEASE.clear()
        return first, second, calls, err.getvalue()

    def test_token_takes_the_lowest_open_release(self):
        first, _, _, _ = self._token(["3.10", "Later", "3.9", "Platform"])
        self.assertEqual(first, frozenset({"3.9", "Platform"}))

    def test_token_follows_the_next_release_when_one_closes(self):
        first, _, _, _ = self._token(["3.10"])  # 3.9 closed, no file edit
        self.assertEqual(first, frozenset({"3.10", "Platform"}))

    def test_two_open_releases_scope_only_the_lower(self):
        first, _, _, _ = self._token(["3.4", "3.3"])
        self.assertEqual(first, frozenset({"3.3", "Platform"}))

    def test_no_open_release_keeps_only_literals(self):
        first, _, _, err = self._token(["Later", "Platform"])
        self.assertEqual(first, frozenset({"Platform"}))
        self.assertIn("resolves to nothing", err)

    def test_a_failed_read_holds_milestoned_candidates(self):
        first, second, calls, err = self._token(raise_=RuntimeError("502"))
        self.assertIsNone(first)
        self.assertIsNone(second)
        self.assertEqual(len(calls), 1)  # the failure is cached too (N2)
        self.assertIn("holding milestoned candidates", err)

    def test_token_alone_with_nothing_open_holds_candidates(self):
        # Pass 1 survivor: an empty set would read as "no filtering".
        watch_lane_posts._TICK_RELEASE.clear()
        project = [type("P", (), {"repo": "vitalharmony/hrse", "active_milestones": ("@current-release",)})()]
        with patch("watch_lane_posts.onboard_manifest.load", return_value=project), \
             patch.object(watch_lane_posts, "_current_release", _REAL_CURRENT_RELEASE), \
             patch("watch_lane_posts._etag_cache.conditional_get", _fake_milestones(["Later"])), \
             patch("sys.stderr", io.StringIO()):
            self.assertIsNone(watch_lane_posts._active_milestones("vitalharmony/hrse"))
        watch_lane_posts._TICK_RELEASE.clear()

    def test_a_non_list_body_is_a_failed_read(self):
        watch_lane_posts._TICK_RELEASE.clear()
        Response = watch_lane_posts._etag_cache.Response
        with patch.object(watch_lane_posts, "_current_release", _REAL_CURRENT_RELEASE), \
             patch("watch_lane_posts._etag_cache.conditional_get", lambda a, p, c=None: Response(200, "{}", False)), \
             patch("sys.stderr", io.StringIO()):
            self.assertIs(watch_lane_posts._current_release("vitalharmony/hrse"),
                          watch_lane_posts._RELEASE_READ_FAILED)
        watch_lane_posts._TICK_RELEASE.clear()

    def test_repo_case_shares_one_read(self):
        watch_lane_posts._TICK_RELEASE.clear()
        calls = []
        fake = _fake_milestones(["3.3"])

        def counting(account, path, counter=None):
            calls.append(path)
            return fake(account, path, counter)
        with patch.object(watch_lane_posts, "_current_release", _REAL_CURRENT_RELEASE), \
             patch("watch_lane_posts._etag_cache.conditional_get", counting), patch("sys.stderr", io.StringIO()):
            watch_lane_posts._current_release("vitalharmony/hrse")
            watch_lane_posts._current_release("VitalHarmony/HRSE")
        self.assertEqual(len(calls), 1)
        watch_lane_posts._TICK_RELEASE.clear()

    def test_one_read_per_tick(self):
        _, second, calls, _ = self._token(["3.3"])
        self.assertEqual(second, frozenset({"3.3", "Platform"}))
        self.assertEqual(len(calls), 1)  # N1

    def test_a_new_tick_reads_again(self):
        watch_lane_posts._TICK_RELEASE["vitalharmony/hrse"] = "3.2"
        watch_lane_posts._reset_tick_reads()
        try:
            self.assertNotIn("vitalharmony/hrse", watch_lane_posts._TICK_RELEASE)
        finally:
            watch_lane_posts._end_tick_reads()

    def test_an_edited_list_takes_effect_without_a_restart(self):
        # Preclose pass 1 survivor: the list was cached for the process's life.
        def project(active):
            return [type("P", (), {"repo": "vitalharmony/hrse", "active_milestones": active})()]
        with patch("watch_lane_posts.onboard_manifest.load", side_effect=[project(("3.0",)), project(("3.0", "3.1"))]):
            self.assertEqual(watch_lane_posts._active_milestones("vitalharmony/hrse"), frozenset({"3.0"}))
            self.assertEqual(watch_lane_posts._active_milestones("vitalharmony/hrse"), frozenset({"3.0", "3.1"}))

    def test_an_unreadable_manifest_holds_milestoned_candidates(self):
        # Preclose pass 2: a half-saved manifest must not dispatch for a tick.
        err = io.StringIO()
        with patch("watch_lane_posts.onboard_manifest.load", side_effect=RuntimeError("bad toml")), \
             patch("sys.stderr", err):
            self.assertIsNone(watch_lane_posts._active_milestones("vitalharmony/hrse"))
        self.assertIn("holding milestoned candidates", err.getvalue())
        held, _, _ = self.run_queue("vitalharmony/hrse", "3.2", None)
        self.assertEqual(held, {})
        unmilestoned, _, _ = self.run_queue("vitalharmony/hrse", None, None)
        self.assertEqual(unmilestoned, {1: "handoff owes=plan"})

    def test_a_fail_still_reaches_its_lane_out_of_release(self):
        with patch("watch_lane_posts._issue_meta", return_value=("open", set(), "3.2")):
            self.assertTrue(watch_lane_posts._fail_may_reach("vitalharmony/hrse", 1, "l2"))


class DeadlineAwareSleep(unittest.TestCase):
    """harmonic-forge#680. The belt went blind for ~20 minutes of every quiet
    30-minute window and missed a real Lane 3 spec. Two independent causes."""

    BASE = 300

    def test_the_sleep_never_exceeds_one_base_interval(self):
        """NC1/AC1. A post made at any point must be emitted within one base
        interval, so a 600s sleep at a 300s base fails by construction — the
        FIRST doubling, long before any cap is reached."""
        for streak in range(0, 12):
            with self.subTest(quiet_streak=streak):
                self.assertLessEqual(
                    sleep_before_next_poll(self.BASE, streak, 1800, 0), self.BASE)

    def test_no_sleep_ends_after_the_deadline(self):
        """AC2/TC3, asserted directly rather than inferred from a poll count."""
        deadline = 1800
        now = 0.0
        while True:
            sleep_for = sleep_before_next_poll(self.BASE, 5, deadline, now)
            if sleep_for is None:
                break
            self.assertLessEqual(now + sleep_for, deadline,
                                 f"a sleep starting at {now} ends past {deadline}")
            now += sleep_for

    def test_the_window_poll_count_is_measured_not_derived(self):
        """AC3/NC2. **Seven, and the spec's estimate of six was one low.**

        NC2 worked the schedule to "6 polls per window"; walking the actual
        implementation gives 7, because the final clamped sleep lands one more
        poll inside the reserve before the window ends. Asserting the measured
        number rather than the quoted one is the whole point of AC3 — a count
        derived from a schedule is the same species of claim as the 3000s cap
        that was never reachable.
        """
        now, polls = 0.0, 0
        while True:
            polls += 1
            sleep_for = sleep_before_next_poll(self.BASE, polls, MONITOR_LIFETIME_S, now)
            if sleep_for is None:
                break
            now += sleep_for
        self.assertEqual(polls, 7)
        self.assertGreater(polls, 2, "2 polls per window was the defect")

    def test_the_loop_stops_rather_than_sleeping_into_the_kill(self):
        self.assertIsNone(sleep_before_next_poll(self.BASE, 1, 1800, 1799))
        self.assertIsNone(sleep_before_next_poll(self.BASE, 1, 1800, 1800))

    def test_an_absent_deadline_keeps_the_previous_behaviour(self):
        """A belt started by hand, or an older invocation, must not crash."""
        self.assertEqual(sleep_before_next_poll(self.BASE, 7, None, 0), self.BASE)

    def test_next_poll_interval_is_kept_and_still_honours_its_own_contract(self):
        """NC1 keeps the function rather than deleting it: its AC2 property is
        worth preserving as an invariant, and a lane armed at a longer base
        could use it with headroom. It simply no longer decides the sleep."""
        for streak in range(0, 40):
            self.assertGreater(next_poll_interval(600, streak), 0)


class CapAndLifetimeAgree(unittest.TestCase):
    """AC2 — the RELATIONSHIP is asserted, not two constants that happen to
    agree today. This is the test that fails if either value moves alone."""

    def test_every_canonical_belt_declares_the_shared_lifetime(self):
        from watch_lane_posts import CANONICAL_BELTS

        for lane, entries in CANONICAL_BELTS.items():
            for entry in entries:
                argv = entry["argv"]
                with self.subTest(lane=lane):
                    self.assertIn("--deadline-seconds", argv)
                    value = argv[argv.index("--deadline-seconds") + 1]
                    self.assertEqual(int(value), MONITOR_LIFETIME_S)

    def test_the_monitor_timeout_is_derived_from_the_same_constant(self):
        """NC3's premise: one number, not two. `belt_plan` must not declare
        its own lifetime."""
        import importlib.util
        from pathlib import Path as _Path

        spec = importlib.util.spec_from_file_location(
            "belt_plan_f680",
            _Path(__file__).resolve().parents[1] / "lane" / "belt_plan.py")
        belt_plan = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(belt_plan)
        self.assertEqual(belt_plan.MONITOR_TIMEOUT_MS, MONITOR_LIFETIME_S * 1000)

    def test_no_canonical_sleep_can_outlive_the_declared_lifetime(self):
        """The two numbers the original defect set against each other, checked
        together: with a 300s base inside MONITOR_LIFETIME_S, every scheduled
        sleep fits."""
        now = 0.0
        while True:
            sleep_for = sleep_before_next_poll(300, 9, MONITOR_LIFETIME_S, now)
            if sleep_for is None:
                break
            self.assertLessEqual(now + sleep_for, MONITOR_LIFETIME_S)
            now += sleep_for


class RecordLineRefsTests(unittest.TestCase):
    """harmonic-forge#685 preclose finding 3. `queue_cycle` and
    `branch_ahead_lines` are the two emit sites that print a `<repo>#<issue>
    ...` row to stdout with no matching `tick.record_match`/`record_emit`
    call beside it -- every AE/sweep/queued-for-l3/branch-ahead event they
    surface was invisible to the tick log even on a belt that otherwise
    ticked correctly."""

    def _tick(self):
        from belt_mechanics import TickLog
        return TickLog(path=Path(self.tmp.name) / "ticks.jsonl", lane="l3",
                        trigger="belt")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_queued_for_line_is_recorded_bare(self):
        tick = self._tick()
        watch_lane_posts._record_line_refs(
            tick, ["vitalharmony/hrse#1530 queued-for-l3 kind=ready-for-l3"])
        self.assertEqual([e["id"] for e in tick.matched], ["hrse#1530"])
        self.assertEqual([e["id"] for e in tick.emitted], ["hrse#1530"])

    def test_a_left_queue_retraction_is_not_recorded(self):
        """A retraction names an issue that dropped out -- there is no
        marker to record, unlike a genuine detection."""
        tick = self._tick()
        watch_lane_posts._record_line_refs(
            tick, ["vitalharmony/hrse#1600 left-queue-for-l3"])
        self.assertEqual(tick.matched, [])
        self.assertEqual(tick.emitted, [])

    def test_a_branch_ahead_line_is_recorded_bare(self):
        tick = self._tick()
        watch_lane_posts._record_line_refs(
            tick, ["vitalharmony/hrse#1530 branch fix/1530-x is 2 commits "
                   "ahead of origin/main with no completion posted"])
        self.assertEqual([e["id"] for e in tick.matched], ["hrse#1530"])

    def test_none_tick_is_a_silent_no_op(self):
        """The belt runs with `tick=None` outside an armed belt (e.g. a
        `--repo/--issues` one-shot); recording must not require one."""
        watch_lane_posts._record_line_refs(None, ["vitalharmony/hrse#1 queued-for-l3 kind=ae"])  # no raise


class ReadQueueCandidatesTests(unittest.TestCase):
    """harmonic-forge#691 (rescoped). The no-worktree-yet replacement for
    #686's removed scan: `l1_post.py`/`l2_post.py`/`post_lane_discussion.py`
    write via the shared `belt_candidates` module, this reads -- no GitHub
    call on this side, ever. `read_queue_candidates` is now a thin wrapper
    over `belt_candidates.read_candidates` bound to this repo's own
    `QUEUE_KINDS`/`QUEUE_POSTERS`, so it takes `lane` and filters by
    kind/poster eligibility (AC2'), not just repo and age."""

    def _record(self, base, repo, issue, kind, posted_by):
        candidate_store.record_candidate(repo, issue, kind, posted_by, base_dir=base)

    def test_a_recent_eligible_entry_is_returned(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self._record(base, "vitalharmony/hrse", 1921, "handoff", "l1")
            got = watch_lane_posts.read_queue_candidates(
                ["vitalharmony/hrse"], "l2",
                now=dt.datetime(2026, 9, 18, 12, tzinfo=dt.timezone.utc), base_dir=base)
        self.assertEqual(got, {("vitalharmony/hrse", 1921)})

    def test_an_entry_for_a_repo_not_in_the_manifest_is_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self._record(base, "vitalharmony/other", 1, "handoff", "l1")
            got = watch_lane_posts.read_queue_candidates(
                ["vitalharmony/hrse"], "l2",
                now=dt.datetime(2026, 9, 18, 12, tzinfo=dt.timezone.utc), base_dir=base)
        self.assertEqual(got, set())

    def test_an_entry_older_than_the_max_age_is_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self._record(base, "vitalharmony/hrse", 1, "handoff", "l1")
            # Relative to the record's real timestamp: a fixed date here went
            # red once the wall clock came within max-age of it.
            got = watch_lane_posts.read_queue_candidates(
                ["vitalharmony/hrse"], "l2",
                now=dt.datetime.now(dt.timezone.utc)
                + dt.timedelta(days=belt_candidates.DEFAULT_MAX_AGE_DAYS + 1), base_dir=base)
        self.assertEqual(got, set())

    def test_a_kind_ineligible_for_the_requesting_lane_is_excluded(self):
        """AC2': the reader returns a candidate only when its newest entry
        is queue-eligible for the requesting lane -- `discussion` is not in
        `QUEUE_KINDS` for any lane."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self._record(base, "vitalharmony/hrse", 1, "discussion", "l1")
            got = watch_lane_posts.read_queue_candidates(
                ["vitalharmony/hrse"], "l2",
                now=dt.datetime(2026, 9, 18, 12, tzinfo=dt.timezone.utc), base_dir=base)
        self.assertEqual(got, set())

    def test_lane3_is_populated_by_l1_post_kinds_ac7(self):
        """AC7': Lane 3 is included deliberately -- its
        ready-for-l3/ae/sweep/ae-and-sweep kinds are already
        `l1_post.py`-posted (posted_by='l1'), which `QUEUE_POSTERS['l3']`
        already accepts."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self._record(base, "vitalharmony/hrse", 1530, "ready-for-l3", "l1")
            got = watch_lane_posts.read_queue_candidates(
                ["vitalharmony/hrse"], "l3",
                now=dt.datetime(2026, 9, 18, 12, tzinfo=dt.timezone.utc), base_dir=base)
        self.assertEqual(got, {("vitalharmony/hrse", 1530)})

    def test_a_missing_directory_returns_empty_not_an_error(self):
        got = watch_lane_posts.read_queue_candidates(
            ["vitalharmony/hrse"], "l2", base_dir=Path("/nonexistent/dir"))
        self.assertEqual(got, set())

    def test_a_malformed_file_is_skipped_not_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            base.mkdir(parents=True, exist_ok=True)
            (base / "vitalharmony__hrse__99.json").write_text("not json at all", encoding="utf-8")
            self._record(base, "vitalharmony/hrse", 5, "handoff", "l1")
            got = watch_lane_posts.read_queue_candidates(
                ["vitalharmony/hrse"], "l2",
                now=dt.datetime(2026, 9, 18, 12, tzinfo=dt.timezone.utc), base_dir=base)
        self.assertEqual(got, {("vitalharmony/hrse", 5)})

    def test_no_gh_call_is_ever_made(self):
        """The whole point: this reads local files, never GitHub."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self._record(base, "vitalharmony/hrse", 1, "handoff", "l1")
            with patch("belt_mechanics.subprocess.run",
                      side_effect=AssertionError("no gh call expected")):
                got = watch_lane_posts.read_queue_candidates(
                    ["vitalharmony/hrse"], "l2",
                    now=dt.datetime(2026, 9, 18, 12, tzinfo=dt.timezone.utc), base_dir=base)
        self.assertEqual(got, {("vitalharmony/hrse", 1)})


class FailChannelAgreementTests(unittest.TestCase):
    """harmonic-forge#851 sticky-wicket PATCH (epoch 2, pass 2), retargeted by
    harmonic-forge#1099: a gate report owing a review reaches Lane 1 on both
    channels and Lane 2 on neither. Across poster x footer kind x heading x
    verdict x labels: Lane 2's comment watch and queue are always silent, and
    whenever Lane 1's queue holds a report, Lane 1's comment watch prints it.
    (The converse does not hold: Lane 1 owns `gate-result`, so its comment
    watch also prints a PASS, which owes a close, not a review.)"""

    NOW = "2026-10-02T04:00:00Z"
    REPO = "vitalharmony/hrse"
    WATCH = {"l1": {"l2", "l3"}, "l2": {"l1"}}

    def _body(self, poster, footer, heading, verdict):
        lines = []
        if heading:
            lines.append(f"## Lane 3 Gate Results — H851 — {verdict}")
        lines.append(f"**Verdict:** {verdict}" if verdict != "unreadable" else "Results below.")
        if footer:
            by = f" posted-by={poster};" if poster else ""
            lines.append(f"<!-- l1-post v1; kind={footer};{by} sha=abc -->")
        return "\n\n".join(lines)

    def _emitted(self, body, labels, lane):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        comments = [{"id": "1", "body": body, "created_at": self.NOW}]
        with patch("watch_lane_posts._fetch_comments", return_value=comments), \
             patch("watch_lane_posts._issue_meta",
                   return_value=("open", labels) if labels is not None else (None, None)):
            lines, _ = watch_lane_posts.comment_watch_cycle(
                [(self.REPO, 851)], self.WATCH[lane], self.NOW, Watermarks(root / "wm"),
                SeenSet(root / "seen.tsv"), set(), allow_priming=False,
                deferred_advances=[], self_lane=lane)
        return bool(lines)

    def _queued(self, body, labels, lane):
        # harmonic-forge#854: discover_queue reads labels from _issue_meta's
        # one issue read; an unreadable read is (None, None), failing open for
        # l1 and holding the issue for l2/l3 (harmonic-forge#1828 AC1).
        meta = ("open", labels) if labels is not None else (None, None)
        with patch("watch_lane_posts._fetch_all_comments", return_value=[{"body": body}]), \
             patch("watch_lane_posts._issue_meta", return_value=meta), \
             patch("watch_lane_posts._sticky_wicket_owed", return_value=False), \
             patch("sys.stderr", io.StringIO()):
            queue, ok = discover_queue(self.REPO, lane, {851})
        self.assertEqual(ok, not (labels is None and lane in ("l2", "l3")))
        return 851 in queue

    def test_fail_reaches_lane1_on_both_channels_and_lane2_on_neither(self):
        import itertools
        posters = ("LANE1", "LANE3", "LANE-unset")
        footers = ("gate-result", "discussion", None)
        headings = (True, False)
        verdicts = ("FAIL", "PASS", "unreadable")
        label_sets = ({"tooling-exception"}, set(), None)
        checked = 0
        for poster, footer, heading, verdict, labels in itertools.product(
                posters, footers, headings, verdicts, label_sets):
            if footer != "gate-result" and not heading:
                continue  # not a gate report at all
            body = self._body(poster, footer, heading, verdict)
            with self.subTest(poster=poster, footer=footer, heading=heading,
                              verdict=verdict, labels=labels):
                self.assertFalse(self._queued(body, labels, "l2"))
                # F1099 preclose survivor 2: no exception -- a gate report is
                # never Lane 2's news, whatever its footer kind or poster (a
                # Plan-First ratification `discussion` is not a gate report).
                self.assertFalse(self._emitted(body, labels, "l2"))
                if self._queued(body, labels, "l1"):
                    self.assertTrue(self._emitted(body, labels, "l1"))
                    checked += 1
                self.assertEqual(self._queued(body, labels, "l1"), verdict != "PASS")
        self.assertGreater(checked, 20)

    def test_a_discussion_footered_fail_report_reaches_lane1_on_both_channels(self):
        body = self._body("LANE3", "discussion", True, "FAIL")
        self.assertTrue(self._emitted(body, set(), "l1"))
        self.assertTrue(self._queued(body, set(), "l1"))
        self.assertFalse(self._emitted(body, set(), "l2"))
        self.assertFalse(self._queued(body, set(), "l2"))
        passing = self._body("LANE3", "discussion", True, "PASS")
        self.assertFalse(self._queued(passing, set(), "l1"))

    def test_a_fail_on_a_tooling_exception_issue_reaches_lane1(self):
        """Lane 1 owns Tooling Exception work, so its label never excludes the
        FAIL from Lane 1; only an epic does, and unreadable labels fail open."""
        body = self._body("LANE-unset", "gate-result", True, "FAIL")
        self.assertTrue(self._emitted(body, {"tooling-exception"}, "l1"))
        self.assertFalse(self._emitted(body, {"epic"}, "l1"))
        self.assertTrue(self._emitted(body, None, "l1"))


#: harmonic-forge#854: `discover_queue`'s per-issue read now also returns the
#: issue's STATE, so a test that left `_issue_meta` unpatched reached live
#: GitHub and a genuinely closed issue (hrse#1530) changed its result. Unit
#: tests never call GitHub: default every test to an open, unlabelled issue;
#: a test that needs another answer patches `_issue_meta` itself.
_REAL_ISSUE_META = watch_lane_posts._issue_meta
_ISSUE_META_PATCHER = patch("watch_lane_posts._issue_meta", return_value=("open", set()))


#: harmonic-forge#1489 preclose pass 1: the live manifest names @current-release,
#: so every unpatched discover_queue test would read GitHub's milestones. The
#: module stub answers 3.3; the token tests patch the real resolver back in.
_REAL_CURRENT_RELEASE = watch_lane_posts._current_release
_CURRENT_RELEASE_PATCHER = patch.object(watch_lane_posts, "_current_release", return_value="3.3")


def setUpModule():
    _ISSUE_META_PATCHER.start()
    # harmonic-forge#1920: the tool-side receipt backstop; these tests exercise
    # what runs after it (test_post_lane_discussion_dry_run.py tests it).
    import _preflight  # noqa: PLC0415
    backstop = patch.object(_preflight, "require", return_value=None)
    backstop.start()
    unittest.addModuleCleanup(backstop.stop)
    _CURRENT_RELEASE_PATCHER.start()
    # harmonic-forge#1564: `queue_cycle` now reads the deferral store for Lane 1,
    # so an unredirected test would read the operator's real entries (and
    # `discover_queue` would fetch their threads). The kill-check runner
    # bypasses tools/run_tests.py's redirect, so the module redirects itself;
    # a test that needs its own store still patches over this one.
    global _CANDIDATES_TMP, _CANDIDATES_PATCHERS
    _CANDIDATES_TMP = tempfile.TemporaryDirectory()
    _CANDIDATES_PATCHERS = [patch.object(module, "DEFAULT_CANDIDATES_DIR",
                                         Path(_CANDIDATES_TMP.name))
                            for module in (candidate_store, deferral_store)]
    for patcher in _CANDIDATES_PATCHERS:
        patcher.start()
    # harmonic-forge#1393: no test may write the real `~/.claude/state/belt/etag` cache.
    global _ETAG_TMP, _ETAG_ROOT_PATCHER
    _ETAG_TMP = tempfile.TemporaryDirectory()
    _ETAG_ROOT_PATCHER = patch.object(watch_lane_posts._etag_cache, "cache_root",
                                      return_value=Path(_ETAG_TMP.name))
    _ETAG_ROOT_PATCHER.start()


def tearDownModule():
    for patcher in _CANDIDATES_PATCHERS:
        patcher.stop()
    _CANDIDATES_TMP.cleanup()
    _CURRENT_RELEASE_PATCHER.stop()
    _ETAG_ROOT_PATCHER.stop()
    _ETAG_TMP.cleanup()
    _ISSUE_META_PATCHER.stop()


class IssueMetaReadTests(unittest.TestCase):
    """harmonic-forge#854 preclose pass 1: the module-wide stub above hides
    `_issue_meta` itself, so its one read and its parse are tested here
    against the real function, with only the gh transport faked."""

    def test_one_read_returns_state_and_labels(self):
        body = ('{"state": "closed", "labels": [{"name": "epic"}, {"name": "bug"}], '
                '"milestone": {"title": "3.2"}, "comments": 4}')
        with patch.object(watch_lane_posts._etag_cache, "conditional_get",
                          return_value=watch_lane_posts._etag_cache.Response(200, body, False)) as g:
            got = _REAL_ISSUE_META("vitalharmony/hrse", 7)
        # harmonic-forge#952: the milestone rides in the same single read.
        self.assertEqual(got, ("closed", {"epic", "bug"}, "3.2"))
        g.assert_called_once()
        # harmonic-forge#1393: the full issue object through the conditional reader (no
        # `--jq`), and its comment count kept for the thread's page count.
        self.assertEqual(g.call_args.args[1], "repos/vitalharmony/hrse/issues/7")
        self.assertEqual(watch_lane_posts._ISSUE_COMMENTS[("vitalharmony/hrse", 7)], 4)

    def test_a_304_serves_the_cached_body(self):
        body = '{"state": "open", "labels": [], "milestone": null, "comments": 0}'
        with patch.object(watch_lane_posts._etag_cache, "conditional_get",
                          return_value=watch_lane_posts._etag_cache.Response(304, body, True)):
            self.assertEqual(_REAL_ISSUE_META("vitalharmony/hrse", 7), ("open", set(), None))

    def test_a_read_without_state_fails_open(self):
        with patch.object(watch_lane_posts._etag_cache, "conditional_get",
                          return_value=watch_lane_posts._etag_cache.Response(200, '["epic"]', False)):
            self.assertEqual(_REAL_ISSUE_META("vitalharmony/hrse", 7), (None, None, None))


class ClosedIssueRetirementTests(unittest.TestCase):
    """harmonic-forge#854 (REFORGE): a closed issue leaves every queue, and its
    candidate entry is marked closed in place on a successful cycle only. No
    in-process cache and no unlink. Runs against a temp candidates directory,
    never the live store, because the kill-check runner bypasses
    tools/run_tests.py."""

    HANDOFF = "## Handoff\n\n<!-- l1-post v1; kind=handoff; plan-first=false; sha=abc -->"
    REPO = "vitalharmony/hrse"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        patcher = patch.object(candidate_store, "DEFAULT_CANDIDATES_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write(self, issue: int, posted_at: str = "2026-10-01T00:00:00Z") -> Path:
        path = belt_candidates._candidate_path(self.dir, self.REPO, issue)
        path.write_text(json.dumps({"repo": self.REPO, "issue": issue, "kind": "handoff",
                                    "posted_by": "l1", "posted_at": posted_at}))
        return path

    def _entry(self, path: Path) -> dict:
        return json.loads(path.read_text())

    def _discover(self, issues, read_at="2026-10-02T00:00:00Z"):
        when = dt.datetime.strptime(read_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        return discover_queue(self.REPO, "l2", set(issues), when)

    def _candidates(self):
        return belt_candidates.read_candidates(
            [self.REPO], "l2", queue_kinds={"l2": ("handoff",)}, queue_posters={"l2": ("l1",)},
            now=dt.datetime(2026, 10, 2, 1, tzinfo=dt.timezone.utc), base_dir=self.dir)

    def test_a_closed_issue_is_queued_to_no_lane_from_the_same_read(self):
        path = self._write(1)
        meta = patch("watch_lane_posts._issue_meta", return_value=("closed", set()))
        comments = patch("watch_lane_posts._fetch_all_comments", return_value=[{"body": self.HANDOFF}])
        with meta as m, comments as c:
            queue, ok = self._discover({1})
        self.assertTrue(ok)
        self.assertEqual(queue, {})
        self.assertEqual(m.call_count, 1)
        c.assert_not_called()
        self.assertTrue(path.exists())
        self.assertIn("closed_at", self._entry(path))

    def test_a_closed_epic_or_tooling_exception_issue_is_marked_too(self):
        for number, label in enumerate(("epic", "tooling-exception"), start=2):
            with self.subTest(label=label):
                path = self._write(number)
                with patch("watch_lane_posts._issue_meta", return_value=("closed", {label})), \
                     patch("watch_lane_posts._fetch_all_comments", return_value=[]):
                    self._discover({number})
                self.assertIn("closed_at", self._entry(path))

    def test_a_marked_entry_is_no_longer_a_candidate(self):
        self._write(3)
        self.assertEqual(self._candidates(), {(self.REPO, 3)})
        with patch("watch_lane_posts._issue_meta", return_value=("closed", set())), \
             patch("watch_lane_posts._fetch_all_comments", return_value=[]):
            self._discover({3})
        self.assertEqual(self._candidates(), set())

    def test_a_fresh_post_after_a_mark_restores_candidacy(self):
        path = self._write(4)
        with patch("watch_lane_posts._issue_meta", return_value=("closed", set())), \
             patch("watch_lane_posts._fetch_all_comments", return_value=[]):
            self._discover({4})
        candidate_store.record_candidate(self.REPO, 4, "handoff", "l1", base_dir=self.dir)
        self.assertNotIn("closed_at", self._entry(path))
        self.assertIn((self.REPO, 4), belt_candidates.read_candidates(
            [self.REPO], "l2", queue_kinds={"l2": ("handoff",)}, queue_posters={"l2": ("l1",)},
            base_dir=self.dir))

    def test_a_reopened_issue_with_no_new_post_is_offered_again_after_the_recheck_window(self):
        # Preclose (reforge pass 1): the mark is not a permanent latch. A pair
        # marked closed is skipped for CLOSED_RECHECK, then offered again so
        # its state is re-read; a reopen with no new post is queued then.
        self._write(5)
        with patch("watch_lane_posts._issue_meta", return_value=("closed", set())), \
             patch("watch_lane_posts._fetch_all_comments", return_value=[]):
            self._discover({5})
        marked = belt_candidates._parse_iso(self._entry(
            belt_candidates._candidate_path(self.dir, self.REPO, 5))["closed_at"])
        # The closed mark is wall-clock, the fixture post is pinned to 2026-10-01:
        # without a wide age window this went red once the post aged past 14 days.
        kw = dict(queue_kinds={"l2": ("handoff",)}, queue_posters={"l2": ("l1",)}, base_dir=self.dir,
                  max_age_days=36500)
        soon = marked + dt.timedelta(minutes=30)
        later = marked + belt_candidates.CLOSED_RECHECK + dt.timedelta(minutes=1)
        self.assertEqual(belt_candidates.read_candidates([self.REPO], "l2", now=soon, **kw), set())
        self.assertEqual(belt_candidates.read_candidates([self.REPO], "l2", now=later, **kw),
                         {(self.REPO, 5)})
        with patch("watch_lane_posts._issue_meta", return_value=("open", set())), \
             patch("watch_lane_posts._fetch_all_comments", return_value=[{"body": self.HANDOFF}]):
            queue, ok = self._discover({5}, read_at="2026-10-02T00:10:00Z")
        self.assertEqual(queue, {5: "handoff owes=implement"})

    def test_a_still_closed_recheck_refreshes_the_mark(self):
        path = self._write(12)
        first = dt.datetime(2026, 10, 2, 1, tzinfo=dt.timezone.utc)
        read = dt.datetime(2026, 10, 2, 0, tzinfo=dt.timezone.utc)
        self.assertTrue(belt_candidates.retire_candidate(self.REPO, 12, read_before=read, now=first))
        second = first + dt.timedelta(hours=2)
        self.assertTrue(belt_candidates.retire_candidate(self.REPO, 12, read_before=read, now=second))
        self.assertEqual(self._entry(path)["closed_at"], "2026-10-02T03:00:00Z")

    def test_a_post_landing_during_retirement_is_never_overwritten(self):
        # retire_candidate reads and rewrites under the store lock; a writer
        # holding the lock first lands its fresh entry, and retire then sees
        # it (posted after the store read) and leaves it unmarked.
        import threading
        path = self._write(13)
        read_before = dt.datetime(2026, 10, 2, 0, tzinfo=dt.timezone.utc)
        result = {}
        with belt_candidates._store_lock(self.dir):
            worker = threading.Thread(target=lambda: result.setdefault(
                "marked", belt_candidates.retire_candidate(self.REPO, 13, read_before=read_before)))
            worker.start()
            worker.join(timeout=0.3)
            self.assertTrue(worker.is_alive())  # blocked on the lock
            path.write_text(json.dumps({"repo": self.REPO, "issue": 13, "kind": "ready-for-l3",
                                        "posted_by": "l1", "posted_at": "2026-10-02T00:00:09Z"}))
        worker.join(timeout=5)
        self.assertFalse(result["marked"])
        self.assertEqual(self._entry(path)["kind"], "ready-for-l3")
        self.assertNotIn("closed_at", self._entry(path))

    def test_record_candidate_holds_the_lock_retire_waits_on(self):
        # The other side of the race, driven through record_candidate itself:
        # while its write is in progress, retire_candidate must be blocked.
        import threading
        self._write(16)
        entered, release = threading.Event(), threading.Event()
        real_replace = candidate_store._replace
        recorder = {}

        def slow_replace(path, entry):
            if threading.current_thread() is recorder.get("thread"):
                entered.set()
                release.wait(5)
            real_replace(path, entry)
        result = {}
        with patch.object(candidate_store, "_replace", side_effect=slow_replace):
            record = threading.Thread(target=lambda: candidate_store.record_candidate(
                self.REPO, 16, "ready-for-l3", "l1", base_dir=self.dir))
            recorder["thread"] = record
            record.start()
            self.assertTrue(entered.wait(5))
            retire = threading.Thread(target=lambda: result.setdefault(
                "marked", belt_candidates.retire_candidate(
                    self.REPO, 16, read_before=dt.datetime(2026, 10, 2, tzinfo=dt.timezone.utc))))
            retire.start()
            retire.join(timeout=0.3)
            blocked = retire.is_alive()
            release.set()
            record.join(timeout=5)
            retire.join(timeout=5)
        self.assertTrue(blocked, "retire_candidate ran while record_candidate was writing")
        self.assertFalse(result["marked"])
        entry = self._entry(belt_candidates._candidate_path(self.dir, self.REPO, 16))
        self.assertEqual(entry["kind"], "ready-for-l3")
        self.assertNotIn("closed_at", entry)

    def test_every_store_mutation_happens_under_the_lock(self):
        # 1b: the three mutation sites -- record, retire, prune -- each write
        # or unlink only while _store_lock is held.
        held = {"depth": 0}
        real_lock, real_replace, real_unlink = (
            belt_candidates._store_lock, belt_candidates._replace, Path.unlink)

        import contextlib

        @contextlib.contextmanager
        def counting_lock(base):
            with real_lock(base):
                held["depth"] += 1
                try:
                    yield
                finally:
                    held["depth"] -= 1

        def guarded_replace(path, entry):
            self.assertGreater(held["depth"], 0, "_replace outside the store lock")
            real_replace(path, entry)

        def guarded_unlink(path, *a, **kw):
            if path.parent == self.dir:
                self.assertGreater(held["depth"], 0, "unlink outside the store lock")
            return real_unlink(path, *a, **kw)
        def guarded_archive(path, entry):
            self.assertGreater(held["depth"], 0, "archive outside the store lock")
            return 1
        stale = self._write(17, posted_at="2026-01-01T00:00:00Z")
        self._write(18)
        with patch.object(belt_candidates, "_store_lock", counting_lock), \
             patch.object(belt_candidates, "_replace", guarded_replace), \
             patch.object(candidate_store, "_store_lock", counting_lock), \
             patch.object(candidate_store, "_replace", guarded_replace), \
             patch.object(Path, "unlink", guarded_unlink), \
             patch.object(belt_candidates, "_archive_candidate", guarded_archive):
            candidate_store.record_candidate(self.REPO, 19, "handoff", "l1", base_dir=self.dir)
            self.assertTrue(belt_candidates.retire_candidate(
                self.REPO, 18, read_before=dt.datetime(2026, 10, 2, tzinfo=dt.timezone.utc)))
            self._candidates_pruned()
        self.assertFalse(stale.exists())

    def _candidates_pruned(self):
        return belt_candidates.read_candidates(
            [self.REPO], "l2", queue_kinds={"l2": ("handoff",)}, queue_posters={"l2": ("l1",)},
            now=dt.datetime(2026, 10, 2, 1, tzinfo=dt.timezone.utc), base_dir=self.dir, prune=True)

    def test_a_post_landing_before_the_prune_takes_the_lock_is_kept(self):
        # 1a: the age prune re-reads under the lock. A record_candidate that
        # refreshed the entry after read_candidates' unlocked read keeps it,
        # and nothing is archived.
        import contextlib
        stale = self._write(20, posted_at="2026-01-01T00:00:00Z")
        real_lock = belt_candidates._store_lock

        @contextlib.contextmanager
        def lock_after_a_post(base):
            stale.write_text(json.dumps({"repo": self.REPO, "issue": 20, "kind": "handoff",
                                         "posted_by": "l1", "posted_at": "2026-10-02T00:30:00Z"}))
            with real_lock(base):
                yield
        with patch.object(belt_candidates, "_store_lock", lock_after_a_post), \
             patch.object(belt_candidates, "_archive_candidate", return_value=1) as archived:
            self._candidates_pruned()
        self.assertTrue(stale.exists())
        self.assertEqual(self._entry(stale)["posted_at"], "2026-10-02T00:30:00Z")
        archived.assert_not_called()

    def test_a_closed_issue_carried_forward_by_a_failed_cycle_leaves_a_mixed_source_queue(self):
        # Post-verdict: a failed cycle marks the closed issue. harmonic-forge#1834:
        # that cycle's own closed read drops it there, with its retraction line.
        # The second cycle is F854's exit itself: a successful cycle whose prior
        # queue still holds #23, no longer a candidate, with the mark on disk,
        # must drop it through the closed-mark exit, not carry it again.
        self._write(23)
        self._write(24)
        prior = {(self.REPO, 23): "handoff owes=implement"}

        def meta(repo, issue):
            return ("closed", set()) if issue == 23 else ("open", set())
        when = dt.datetime(2026, 10, 2, tzinfo=dt.timezone.utc)
        with patch("watch_lane_posts._issue_meta", side_effect=meta), \
             patch("watch_lane_posts._fetch_all_comments", return_value=None):
            queue, lines, ok = watch_lane_posts.queue_cycle([self.REPO], "l2", prior, "t",
                                            candidate_pairs={(self.REPO, 23), (self.REPO, 24)},
                                            store_read_at=when)
        self.assertEqual(ok, set())
        self.assertNotIn((self.REPO, 23), queue)  # dropped on the failed cycle
        self.assertIn(f"{self.REPO}#23 left-queue-for-l2", lines)
        self.assertTrue(belt_candidates.closed_marked(self.REPO, 23))
        with patch("watch_lane_posts._issue_meta", side_effect=meta), \
             patch("watch_lane_posts._fetch_all_comments", return_value=[]):
            queue2, lines2, ok2 = watch_lane_posts.queue_cycle([self.REPO], "l2", prior, "t",
                                             candidate_pairs={(self.REPO, 24)},
                                             recorded_only=False, store_read_at=when)
        self.assertEqual(ok2, {self.REPO})
        self.assertNotIn((self.REPO, 23), queue2)
        self.assertIn(f"{self.REPO}#23 left-queue-for-l2", lines2)

    def test_a_reopened_checked_issue_with_a_live_mark_rides_a_failed_read_forward(self):
        # harmonic-forge#1834 pass 2 finding 1: #23 was closed (mark still live)
        # and reopened. This cycle reads it open, then its thread read fails.
        # A checked issue is decided by this cycle's read, never by the mark:
        # it carries forward with no retraction (harmonic-forge#1564 per-item).
        prior = {(self.REPO, 23): "handoff owes=implement"}
        when = dt.datetime(2026, 10, 2, tzinfo=dt.timezone.utc)
        with patch("watch_lane_posts._issue_meta", return_value=("open", set())), \
             patch("watch_lane_posts._fetch_all_comments", return_value=None), \
             patch("watch_lane_posts.belt_candidates.closed_marked", return_value=True):
            queue, lines, ok = watch_lane_posts.queue_cycle([self.REPO], "l2", prior, "t",
                                            candidate_pairs={(self.REPO, 23)},
                                            recorded_only=False, store_read_at=when)
        self.assertEqual(ok, set())
        self.assertEqual(queue.get((self.REPO, 23)), "handoff owes=implement")
        self.assertFalse([l for l in lines if "left-queue" in l], lines)

    def test_a_checked_issue_read_closed_with_no_mark_leaves_on_a_failed_cycle(self):
        # harmonic-forge#1834 pass 2 finding 2: #24 reads closed but no mark is
        # written (no store entry, or the write fails); #23's thread read fails.
        # The closed read itself drops #24, with its retraction line.
        prior = {(self.REPO, 24): "handoff owes=implement"}
        when = dt.datetime(2026, 10, 2, tzinfo=dt.timezone.utc)

        def meta(repo, issue):
            return ("closed", set()) if issue == 24 else ("open", set())
        with patch("watch_lane_posts._issue_meta", side_effect=meta), \
             patch("watch_lane_posts._fetch_all_comments", return_value=None), \
             patch("watch_lane_posts.belt_candidates.retire_candidate"), \
             patch("watch_lane_posts._retire_imc"), \
             patch("watch_lane_posts.belt_candidates.closed_marked", return_value=False):
            queue, lines, ok = watch_lane_posts.queue_cycle([self.REPO], "l2", prior, "t",
                                            candidate_pairs={(self.REPO, 23), (self.REPO, 24)},
                                            recorded_only=False, store_read_at=when)
        self.assertEqual(ok, set())
        self.assertNotIn((self.REPO, 24), queue)
        self.assertIn(f"{self.REPO}#24 left-queue-for-l2", lines)

    def test_a_failed_mark_is_logged(self):
        path = self._write(21)
        path.write_text("{not json")
        with patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertFalse(belt_candidates.retire_candidate(
                self.REPO, 21, read_before=dt.datetime(2026, 10, 2, tzinfo=dt.timezone.utc)))
        self.assertIn("could not mark closed", err.getvalue())

    def test_a_missing_entry_is_not_logged(self):
        with patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertFalse(belt_candidates.retire_candidate(
                self.REPO, 22, read_before=dt.datetime(2026, 10, 2, tzinfo=dt.timezone.utc)))
        self.assertEqual(err.getvalue(), "")

    def test_a_failed_issue_read_keeps_the_issue_open_and_unmarked(self):
        # harmonic-forge#1828 AC1: for l2 an unreadable label set now holds the
        # issue this cycle (the repo reports unreliable, so nothing retracts);
        # it is still never retired.
        path = self._write(6)
        with patch("watch_lane_posts._issue_meta", return_value=(None, None)), \
             patch("watch_lane_posts._fetch_all_comments", return_value=[{"body": self.HANDOFF}]), \
             patch("sys.stderr", io.StringIO()):
            queue, ok = self._discover({6})
        self.assertFalse(ok)
        self.assertEqual(queue, {})
        self.assertNotIn("closed_at", self._entry(path))

    def test_a_failed_comment_fetch_does_not_stop_another_issues_closed_mark(self):
        # AC4 as amended by the sticky-wicket ruling: marking depends only on
        # the per-issue state read. The repo is still reported unreliable.
        # Both roles: small ints iterate in value order, so the (8, 7) case
        # visits the failing fetch before the closed issue (AC5).
        for closed, failing in ((7, 8), (8, 7)):
            with self.subTest(closed=closed):
                closed_path = self._write(closed)
                self._write(failing)

                def meta(repo, issue, closed=closed):
                    return ("closed", set()) if issue == closed else ("open", set())
                with patch("watch_lane_posts._issue_meta", side_effect=meta), \
                     patch("watch_lane_posts._fetch_all_comments", return_value=None):
                    queue, ok = self._discover({7, 8})
                self.assertFalse(ok)
                self.assertEqual(queue, {})
                self.assertIn("closed_at", self._entry(closed_path))

    def test_an_entry_posted_after_the_store_was_read_is_not_marked(self):
        path = self._write(9, posted_at="2026-10-02T00:00:05Z")
        with patch("watch_lane_posts._issue_meta", return_value=("closed", set())), \
             patch("watch_lane_posts._fetch_all_comments", return_value=[]):
            self._discover({9}, read_at="2026-10-02T00:00:00Z")
        self.assertNotIn("closed_at", self._entry(path))

    def test_an_entry_stamped_in_the_same_second_as_the_read_is_not_marked(self):
        path = self._write(10, posted_at="2026-10-02T12:00:00Z")
        read_before = dt.datetime(2026, 10, 2, 12, 0, 0, 100000, tzinfo=dt.timezone.utc)
        self.assertFalse(belt_candidates.retire_candidate(self.REPO, 10, read_before=read_before))
        self.assertNotIn("closed_at", self._entry(path))

    def test_retirement_never_unlinks(self):
        path = self._write(11)
        with patch.object(Path, "unlink", side_effect=AssertionError("unlink")), \
             patch("watch_lane_posts._issue_meta", return_value=("closed", set())), \
             patch("watch_lane_posts._fetch_all_comments", return_value=[]):
            self._discover({11})
        self.assertTrue(path.exists())


class MissingIssueRetiresTests(unittest.TestCase):
    """harmonic-forge#866: an issue that 404s while its repo reads 200 under the
    same account is missing -- retired like a closed issue, never marking the
    repo unreliable. Any other failure stays unreadable. `gh_as` is the only
    thing faked; `_issue_meta` and `_http_status` run for real."""

    REPO = "vitalharmony/harmonic-forge"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        # Only the default is redirected: REAL_CANDIDATES_DIR stays the real
        # path, so harmonic-forge#865's guard does not refuse this temp dir.
        for target, value in (("candidate_store.DEFAULT_CANDIDATES_DIR", self.dir),
                              ("watch_lane_posts._issue_meta", _REAL_ISSUE_META)):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # harmonic-forge#1393: the issue read goes through `_etag_cache.conditional_get`;
        # `fake_gh` sets the status it answers with, and `_http_status` (the
        # confirmed-missing probe) still runs through the faked `gh_as`.
        self._issue_status = 200
        cond = patch.object(watch_lane_posts._etag_cache, "conditional_get", side_effect=self._cond)
        cond.start()
        self.addCleanup(cond.stop)

    def _cond(self, account, path, counter=None):
        Response = watch_lane_posts._etag_cache.Response
        if self._issue_status == 200:
            return Response(200, '{"state": "open", "labels": [], "milestone": null, "comments": 0}', False)
        return Response(self._issue_status, None, False)

    def fake_gh(self, issue_status: int | None, repo_status: int | None, *, raise_on=None):
        from belt_mechanics import GhAsError
        self._issue_status = issue_status

        def gh(account, argv, check=True, counter=None, **_):
            if raise_on and raise_on in argv:
                raise subprocess.TimeoutExpired(argv, 5)
            path = next(a for a in argv if a.startswith("repos/"))
            if "--include" in argv:
                code = issue_status if "/issues/" in path else repo_status
                if code is None:
                    return "garbage, no status line"
                head = "HTTP/2.0 301 Moved Permanently\nlocation: x\n\n" if code == 404 else ""
                return f"{head}HTTP/2.0 {code} Status\ncontent-type: application/json\n\n{{}}"
            raise GhAsError(f"gh api {path} -> exit 1: gh: Not Found (HTTP 404)")
        return gh

    def write(self, issue: int) -> Path:
        path = belt_candidates._candidate_path(self.dir, self.REPO, issue)
        path.write_text(json.dumps({"repo": self.REPO, "issue": issue, "kind": "gate-result",
                                    "posted_by": "l1", "posted_at": "2026-10-01T00:00:00Z"}))
        return path

    def discover(self, issues):
        when = dt.datetime(2026, 10, 2, tzinfo=dt.timezone.utc)
        return discover_queue(self.REPO, "l2", set(issues), when)

    def test_404_with_a_readable_repo_is_missing_and_retired(self):
        path = self.write(2095)
        err = io.StringIO()
        with patch("watch_lane_posts.gh_as", self.fake_gh(404, 200)), \
             patch("watch_lane_posts._fetch_all_comments", side_effect=AssertionError("no fetch")), \
             patch("sys.stderr", err):
            queue, ok = self.discover({2095})
        self.assertTrue(ok)
        self.assertEqual(queue, {})
        self.assertIn("closed_at", json.loads(path.read_text()))
        self.assertIn("readable as", err.getvalue())  # names the account queried

    def test_410_with_a_readable_repo_is_missing_and_discharges_its_deferral(self):
        """harmonic-forge#1564 preclose #4: a deleted issue answers 410. It is
        missing, so Lane 1 discharges its recorded deferral and the repo's
        read stays good, instead of failing every tick."""
        path = self.write(2095)
        with patch.object(deferral_store, "DEFAULT_CANDIDATES_DIR", self.dir):
            deferral_store.record_deferral(self.REPO, 2095, "filing", operator_login="vitalharmony")
            with patch("watch_lane_posts.gh_as", self.fake_gh(410, 200)), \
                 patch("watch_lane_posts._fetch_all_comments", side_effect=AssertionError("no fetch")), \
                 patch("sys.stderr", io.StringIO()):
                when = dt.datetime(2026, 10, 2, tzinfo=dt.timezone.utc)
                queue, ok = discover_queue(self.REPO, "l1", {2095}, when)
            self.assertIsNone(deferral_store.deferral_entry(self.REPO, 2095))
        self.assertTrue(ok)
        self.assertEqual(queue, {})
        self.assertIn("closed_at", json.loads(path.read_text()))

    def test_404_with_an_unreadable_repo_stays_unreadable(self):
        path = self.write(7)
        with patch("watch_lane_posts.gh_as", self.fake_gh(404, 404)), \
             patch("watch_lane_posts._fetch_all_comments", return_value=None), \
             patch("sys.stderr", io.StringIO()):
            queue, ok = self.discover({7})
        self.assertFalse(ok)
        self.assertNotIn("closed_at", json.loads(path.read_text()))

    def test_a_502_stays_unreadable(self):
        with patch("watch_lane_posts.gh_as", self.fake_gh(502, 200)), \
             patch("sys.stderr", io.StringIO()):
            self.assertEqual(_REAL_ISSUE_META(self.REPO, 7), (None, None, None))

    def test_an_unparseable_status_stays_unreadable(self):
        with patch("watch_lane_posts.gh_as", self.fake_gh(None, 200)), \
             patch("sys.stderr", io.StringIO()):
            self.assertEqual(_REAL_ISSUE_META(self.REPO, 7), (None, None, None))

    def test_a_probe_timeout_stays_unreadable_and_the_cycle_continues(self):
        with patch("watch_lane_posts.gh_as", self.fake_gh(404, 200, raise_on="--include")), \
             patch("sys.stderr", io.StringIO()):
            self.assertEqual(_REAL_ISSUE_META(self.REPO, 7), (None, None, None))

    def test_the_last_status_line_wins_after_a_redirect(self):
        with patch("watch_lane_posts.gh_as", self.fake_gh(404, 200)):
            self.assertEqual(watch_lane_posts._http_status(self.REPO, f"repos/{self.REPO}/issues/7"), 404)

    def test_the_fail_path_guard_drops_a_missing_issue(self):
        with patch("watch_lane_posts.gh_as", self.fake_gh(404, 200)), \
             patch("sys.stderr", io.StringIO()):
            self.assertFalse(watch_lane_posts._fail_may_reach(self.REPO, 2095, "l2"))

    def test_the_fail_path_guard_still_delivers_on_an_unreadable_issue(self):
        # harmonic-forge#1828 AC2: Lane 1 still fails open; l2 now holds.
        with patch("watch_lane_posts.gh_as", self.fake_gh(502, 200)), \
             patch("sys.stderr", io.StringIO()):
            self.assertTrue(watch_lane_posts._fail_may_reach(self.REPO, 7, "l1"))
            self.assertFalse(watch_lane_posts._fail_may_reach(self.REPO, 7, "l2"))

    # harmonic-forge#866 preclose pass 1: a worktree whose issue is missing is
    # dropped by `drop_closed_targets` too, so it never reaches the comment
    # watch (whose 404 kept the belt from ever going quiet). `_issue_is_open`
    # runs for real here; only `gh_as` is faked.

    def drop(self, issue: int):
        watch_lane_posts._CLOSED_SEEN.clear()
        self.addCleanup(watch_lane_posts._CLOSED_SEEN.clear)
        rows = [(f"/wt/forge-{issue}", (self.REPO, issue), "branch")]
        return drop_closed_targets(rows)

    def test_a_missing_issue_worktree_is_dropped_before_the_comment_watch(self):
        with patch("watch_lane_posts.gh_as", self.fake_gh(404, 200)), \
             patch("sys.stderr", io.StringIO()):
            kept = self.drop(2095)
        self.assertIsNone(kept[0][1])
        self.assertIn((self.REPO, 2095), watch_lane_posts._CLOSED_SEEN)

    def test_a_dropped_missing_issue_is_not_probed_again(self):
        with patch("watch_lane_posts.gh_as", wraps=self.fake_gh(404, 200)) as g, \
             patch("sys.stderr", io.StringIO()):
            self.drop(2095)
            calls = g.call_count
            drop_closed_targets([("/wt/forge-2095", (self.REPO, 2095), "branch")])
        self.assertEqual(g.call_count, calls)

    def test_a_404_worktree_with_an_unreadable_repo_stays_watched(self):
        with patch("watch_lane_posts.gh_as", self.fake_gh(404, 404)), \
             patch("sys.stderr", io.StringIO()):
            kept = self.drop(7)
        self.assertEqual(kept[0][1], (self.REPO, 7))

    def test_a_502_worktree_stays_watched(self):
        with patch("watch_lane_posts.gh_as", self.fake_gh(502, 200)), \
             patch("sys.stderr", io.StringIO()):
            kept = self.drop(7)
        self.assertEqual(kept[0][1], (self.REPO, 7))


class WorkspaceRepoSetTests(unittest.TestCase):
    """harmonic-forge#917 AC2: a belt's repo set is its workspace's projects only."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        rows = []
        for name, repo, account, ws, prefix in (
                ("hrse", "vitalharmony/hrse", "vitalharmony", "vh", "H"),
                ("forge", "vitalharmony/harmonic-forge", "vitalharmony", "vh", "F"),
                ("leasepal", "LeasePAL-ML/LeasePAL-App-Prototype", "vitalharmony",
                 "leasepal", "P"),
                ("kenekted", "kenekted/kenekted-platform", "harmonicarchitect",
                 "kenekted", "K"),
                ("kenekted-ai", "kenekted/kenekted-ai", "harmonicarchitect", "kenekted", "Y"),
                ("kenekted-docs", "kenekted/kenekted-docs", "harmonicarchitect",
                 "kenekted", "D")):
            rows.append(
                f'[[project]]\nname = "{name}"\nprefix = "{prefix}"\nrepo = "{repo}"\n'
                f'account = "{account}"\nonboarded = true\nworkspace = "{ws}"\n'
                '[project.protocol]\nworktree_name = "{checkout}-lane{lane}"\n'
                'l1_post_task = "l1-post"\nlane_comment_task = "lane-comment"\n'
                'gate_checkout_task = "gate-checkout"\nlane3_begin_task = "lane3-begin"\n'
                'lane3_end_task = "lane3-end"\ngate_task = "check"\nruns_lane3 = true\n')
        manifest = Path(self._tmp.name) / "projects.toml"
        manifest.write_text("\n".join(rows), encoding="utf-8")
        self._env = patch.dict(os.environ, {"FORGE_PROJECTS_MANIFEST": str(manifest)})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    ACCOUNTS = "vitalharmony,harmonicarchitect"

    def test_leasepal_covers_only_leasepal(self):
        self.assertEqual(watch_lane_posts.manifest_repos(self.ACCOUNTS, "leasepal"),
                         ["leasepal-ml/leasepal-app-prototype"])

    def test_vh_never_covers_leasepal_or_kenekted(self):
        repos = watch_lane_posts.manifest_repos(self.ACCOUNTS, "vh")
        self.assertEqual(repos, ["vitalharmony/harmonic-forge", "vitalharmony/hrse"])

    def test_kenekted_covers_all_three(self):
        self.assertEqual(watch_lane_posts.manifest_repos(self.ACCOUNTS, "kenekted"),
                         ["kenekted/kenekted-ai", "kenekted/kenekted-docs",
                          "kenekted/kenekted-platform"])

    def test_a_workspace_with_no_repos_refuses_rather_than_watching_nothing(self):
        with self.assertRaises(watch_lane_posts.AccountReposUnavailable):
            watch_lane_posts.manifest_repos("harmonicarchitect", "leasepal")


class OneReadPerTickTests(unittest.TestCase):
    """harmonic-forge#958 AC5 (rescoped): within a tick, one `issues/{n}` read
    serves `_issue_meta` and `_issue_is_open`, and one full-thread read serves
    every `_fetch_all_comments` caller; outside a tick nothing is cached."""

    def setUp(self):
        self.calls = []
        self.addCleanup(watch_lane_posts._end_tick_reads)
        # The module-wide stub hides `_issue_meta` (setUpModule); these tests
        # need the real one, with only the gh transport faked.
        real = patch.object(watch_lane_posts, "_issue_meta", _REAL_ISSUE_META)
        real.start()
        self.addCleanup(real.stop)

    def fake_gh_as(self, account, path, counter=None):
        """The `_etag_cache.conditional_get` seam (harmonic-forge#1393): the issue read
        and each thread page are separate reads, so a thread costs the issue read plus
        one page here."""
        self.calls.append(path)
        if "/comments" in path:
            return watch_lane_posts._etag_cache.Response(200, '[{"id": 1, "body": "x"}]', False)
        return watch_lane_posts._etag_cache.Response(
            200, '{"state": "open", "labels": [], "milestone": null, "comments": 1}', False)

    def test_meta_and_is_open_share_one_issue_read_within_a_tick(self):
        with patch.object(watch_lane_posts._etag_cache, "conditional_get", side_effect=self.fake_gh_as):
            watch_lane_posts._reset_tick_reads()
            watch_lane_posts._issue_meta("vitalharmony/hrse", 5)
            self.assertTrue(watch_lane_posts._issue_is_open("vitalharmony/hrse", 5))
            watch_lane_posts._issue_meta("vitalharmony/hrse", 5)
        self.assertEqual(len(self.calls), 1, self.calls)

    def test_the_full_thread_is_read_once_per_tick(self):
        with patch.object(watch_lane_posts._etag_cache, "conditional_get", side_effect=self.fake_gh_as):
            watch_lane_posts._reset_tick_reads()
            first = watch_lane_posts._fetch_all_comments("vitalharmony/hrse", 5)
            second = watch_lane_posts._fetch_all_comments("vitalharmony/hrse", 5)
        self.assertEqual(first, second)
        # the issue read (for the page count) plus one page, once; the second call is cached
        self.assertEqual(len(self.calls), 2, self.calls)

    def test_a_new_tick_reads_again(self):
        with patch.object(watch_lane_posts._etag_cache, "conditional_get", side_effect=self.fake_gh_as):
            watch_lane_posts._reset_tick_reads()
            watch_lane_posts._issue_meta("vitalharmony/hrse", 5)
            watch_lane_posts._reset_tick_reads()
            watch_lane_posts._issue_meta("vitalharmony/hrse", 5)
        self.assertEqual(len(self.calls), 2)

    def test_nothing_is_cached_outside_a_tick(self):
        with patch.object(watch_lane_posts._etag_cache, "conditional_get", side_effect=self.fake_gh_as):
            watch_lane_posts._reset_tick_reads()  # a tick opens...
            watch_lane_posts._end_tick_reads()    # ...and ends: the cache is off again
            watch_lane_posts._fetch_all_comments("vitalharmony/hrse", 5)
            watch_lane_posts._fetch_all_comments("vitalharmony/hrse", 5)
        self.assertEqual(len(self.calls), 4)  # nothing cached: issue read + page, twice

    def test_a_failed_read_is_not_cached_and_still_fails_open(self):
        def failing(account, path, counter=None):
            self.calls.append(path)
            return watch_lane_posts._etag_cache.Response(403, None, False)
        with patch.object(watch_lane_posts._etag_cache, "conditional_get", side_effect=failing), \
                patch.object(watch_lane_posts, "_confirmed_missing", return_value=False):
            watch_lane_posts._reset_tick_reads()
            self.assertTrue(watch_lane_posts._issue_is_open("vitalharmony/hrse", 5))  # AC6: fail open
            self.assertIsNone(watch_lane_posts._fetch_all_comments("vitalharmony/hrse", 5))  # None, never []
            self.assertTrue(watch_lane_posts._issue_is_open("vitalharmony/hrse", 5))
        self.assertEqual(len(self.calls), 3)  # each failure re-attempted, none served from cache

    def test_a_closed_issue_is_not_open_and_an_open_one_is(self):
        # harmonic-forge#958 preclose pass 2 (sticky-wicket PATCH): the closed branch.
        def state(value):
            return lambda account, path, counter=None: watch_lane_posts._etag_cache.Response(
                200, '{"state": "%s", "labels": [], "milestone": null, "comments": 0}' % value, False)
        with patch.object(watch_lane_posts._etag_cache, "conditional_get", side_effect=state("closed")):
            watch_lane_posts._reset_tick_reads()
            self.assertFalse(watch_lane_posts._issue_is_open("vitalharmony/hrse", 5))
        with patch.object(watch_lane_posts._etag_cache, "conditional_get", side_effect=state("open")):
            watch_lane_posts._reset_tick_reads()
            self.assertTrue(watch_lane_posts._issue_is_open("vitalharmony/hrse", 5))

    def test_a_missing_issue_is_not_open(self):
        def gone(account, path, counter=None):
            return watch_lane_posts._etag_cache.Response(404, None, False)
        with patch.object(watch_lane_posts._etag_cache, "conditional_get", side_effect=gone), \
                patch.object(watch_lane_posts, "_confirmed_missing", return_value=True):
            watch_lane_posts._reset_tick_reads()
            self.assertFalse(watch_lane_posts._issue_is_open("vitalharmony/hrse", 5))


class OfferStateTest(unittest.TestCase):
    """harmonic-forge#1007: a re-armed belt does not re-offer an unchanged
    queued item to the same lane session; a new marker, a new session, or the
    4-hour backstop re-offers it. All state lives in a temp dir."""

    REPO = "vitalharmony/hrse"
    BODY = "body\n<!-- l1-post v1; kind=ready-for-l3; posted-by=LANE-unset -->"
    SUPERSEDED = "## Lane 3 Gate Results — PASS"
    T0 = 1_800_000_000.0
    SESSION = (4242, 987654)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "offered-test.json"

    def tearDown(self):
        self._tmp.cleanup()

    def _comments(self, mapping):
        def fake(repo, issue):
            return mapping.get(issue, [])
        return fake

    def _cycle(self, comments, *, now_ts, session=SESSION, last_queue=None,
               candidates=(1530,), recorded_only=False, tick=None, offers=None):
        offers = offers or watch_lane_posts.OfferState(self.path, now=now_ts)
        err = io.StringIO()
        with patch("watch_lane_posts._fetch_all_comments",
                   side_effect=self._comments(comments)), \
             patch("watch_lane_posts._issue_meta", return_value=("open", set())), \
             contextlib.redirect_stderr(err):
            queue, lines, ok = watch_lane_posts.queue_cycle(
                [self.REPO], "l3", dict(last_queue or {}), "t",
                candidate_pairs={(self.REPO, n) for n in candidates},
                recorded_only=recorded_only, offers=offers, session=session,
                tick=tick, now_ts=now_ts)
        with contextlib.redirect_stdout(io.StringIO()):
            watch_lane_posts.deliver_queue_lines(lines, offers)
        return queue, lines, offers

    def _tick(self):
        return watch_lane_posts.TickLog(path=Path(self._tmp.name) / "ticks.jsonl",
                                        lane="l3", trigger="belt")

    def _queued(self, lines):
        return [line for line in lines if "queued-for-" in line and "left-" not in line]

    def test_ac1_same_session_new_process_does_not_reoffer(self):
        c = {1530: [{"id": 11, "body": self.BODY}]}
        _, lines1, _ = self._cycle(c, now_ts=self.T0)
        self.assertEqual(len(self._queued(lines1)), 1)
        tick = self._tick()
        _, lines2, _ = self._cycle(c, now_ts=self.T0 + 1800, tick=tick)
        self.assertEqual(lines2, [])
        self.assertEqual(tick.reoffer_suppressed, 1)

    def test_ac2_new_comment_of_same_kind_reoffers(self):
        self._cycle({1530: [{"id": 11, "body": self.BODY}]}, now_ts=self.T0)
        _, lines, _ = self._cycle(
            {1530: [{"id": 11, "body": self.BODY}, {"id": 12, "body": self.BODY}]},
            now_ts=self.T0 + 1800)
        self.assertEqual(len(self._queued(lines)), 1)

    def test_ac3_backstop_reoffers_after_interval(self):
        c = {1530: [{"id": 11, "body": self.BODY}]}
        self._cycle(c, now_ts=self.T0)
        _, lines, _ = self._cycle(
            c, now_ts=self.T0 + watch_lane_posts.REOFFER_INTERVAL_S)
        self.assertEqual(len(self._queued(lines)), 1)

    def test_ac4_corrupt_state_file_reoffers(self):
        self.path.write_text("{not json", encoding="utf-8")
        _, lines, _ = self._cycle({1530: [{"id": 11, "body": self.BODY}]},
                                  now_ts=self.T0)
        self.assertEqual(len(self._queued(lines)), 1)

    def test_ac5_cleared_item_from_earlier_process_retracts_once(self):
        self._cycle({1530: [{"id": 11, "body": self.BODY}]}, now_ts=self.T0)
        gone = {1530: [{"id": 11, "body": self.BODY},
                       {"id": 12, "body": self.SUPERSEDED}]}
        _, lines, offers = self._cycle(gone, now_ts=self.T0 + 1800)
        self.assertEqual(lines, [f"{self.REPO}#1530 left-queue-for-l3"])
        self.assertIsNone(watch_lane_posts.OfferState(self.path, now=self.T0 + 3600).get((self.REPO, 1530)))
        _, lines3, _ = self._cycle(gone, now_ts=self.T0 + 3600)
        self.assertEqual(lines3, [])

    def test_ac6_tick_record_carries_reoffer_suppressed(self):
        c = {1530: [{"id": 11, "body": self.BODY}]}
        self._cycle(c, now_ts=self.T0)
        tick = self._tick()
        self._cycle(c, now_ts=self.T0 + 1800, tick=tick)
        record = tick.write()
        self.assertEqual(record["reoffer_suppressed"], 1)
        on_disk = json.loads(tick.path.read_text().splitlines()[-1])
        self.assertEqual(on_disk["reoffer_suppressed"], 1)

    # harmonic-forge#1141: the candidate store retires an unchecked offer.
    def _store(self, issue=1530, **entry):
        store = Path(self._tmp.name) / "candidates"
        store.mkdir(exist_ok=True)
        (store / f"vitalharmony__hrse__{issue}.json").write_text(json.dumps(
            {"repo": self.REPO, "issue": issue, "posted_by": "LANE3", **entry}))
        return patch.object(candidate_store, "DEFAULT_CANDIDATES_DIR", store)

    @staticmethod
    def _iso(ts):
        return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _offer_then_unchecked(self, store_patch, now_ts):
        self._cycle({1530: [{"id": 11, "body": self.BODY}]}, now_ts=self.T0)
        with store_patch:
            _, lines, _ = self._cycle({}, now_ts=now_ts, candidates=())
        return lines

    def test_h2396_superseded_offer_retracts(self):
        lines = self._offer_then_unchecked(
            self._store(kind="discussion", posted_at=self._iso(self.T0 + 60)), self.T0 + 1800)
        self.assertEqual(lines, [f"{self.REPO}#1530 left-queue-for-l3"])
        self.assertIsNone(watch_lane_posts.OfferState(self.path, now=self.T0 + 1800).get((self.REPO, 1530)))

    def test_closed_candidate_retires_offer(self):
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = self._offer_then_unchecked(
            self._store(kind="ready-for-l3", posted_at=self._iso(self.T0 - 60), closed_at=now),
            self.T0 + 1800)
        self.assertEqual(lines, [f"{self.REPO}#1530 left-queue-for-l3"])

    def test_older_nonofferable_candidate_keeps_offer(self):
        lines = self._offer_then_unchecked(
            self._store(kind="discussion", posted_at=self._iso(self.T0 - 60)), self.T0 + 1800)
        self.assertEqual(lines, [])
        self.assertIsNotNone(watch_lane_posts.OfferState(self.path, now=self.T0 + 1800).get((self.REPO, 1530)))

    def test_missing_candidate_keeps_offer(self):
        store = Path(self._tmp.name) / "empty-candidates"
        store.mkdir()
        lines = self._offer_then_unchecked(
            patch.object(candidate_store, "DEFAULT_CANDIDATES_DIR", store),
            self.T0 + 1800)
        self.assertEqual(lines, [])

    def test_retirement_makes_no_github_call(self):
        store_patch = self._store(kind="discussion", posted_at=self._iso(self.T0 + 60))
        self._cycle({1530: [{"id": 11, "body": self.BODY}]}, now_ts=self.T0)
        with store_patch, \
                patch("watch_lane_posts._fetch_all_comments", side_effect=AssertionError("gh")), \
                patch("watch_lane_posts._issue_meta", side_effect=AssertionError("gh")):
            offers = watch_lane_posts.OfferState(self.path, now=self.T0 + 1800)
            _, lines, _ = watch_lane_posts.queue_cycle(
                [self.REPO], "l3", {}, "t", candidate_pairs=set(), offers=offers,
                session=self.SESSION, now_ts=self.T0 + 1800)
        self.assertEqual(lines, [f"{self.REPO}#1530 left-queue-for-l3"])

    def test_unclassified_candidate_keeps_offer(self):
        for kind in (None, ""):
            with self.subTest(kind=kind):
                self.path.unlink(missing_ok=True)
                lines = self._offer_then_unchecked(
                    self._store(kind=kind, posted_at=self._iso(self.T0 + 60)), self.T0 + 1800)
                self.assertEqual(lines, [])
        self.path.unlink(missing_ok=True)
        store = Path(self._tmp.name) / "candidates"
        (store / "vitalharmony__hrse__1530.json").write_text(json.dumps(
            {"repo": self.REPO, "issue": 1530, "posted_at": self._iso(self.T0 + 60)}))
        lines = self._offer_then_unchecked(
            patch.object(candidate_store, "DEFAULT_CANDIDATES_DIR", store),
            self.T0 + 1800)
        self.assertEqual(lines, [])

    def test_undecodable_candidate_keeps_offer_without_crashing(self):
        store = Path(self._tmp.name) / "bad-candidates"
        store.mkdir()
        (store / "vitalharmony__hrse__1530.json").write_bytes(b"\xff\xfe not utf-8")
        lines = self._offer_then_unchecked(
            patch.object(candidate_store, "DEFAULT_CANDIDATES_DIR", store),
            self.T0 + 1800)
        self.assertEqual(lines, [])

    def test_expired_closed_mark_keeps_offer(self):
        stale = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = self._offer_then_unchecked(
            self._store(kind="ready-for-l3", posted_at=self._iso(self.T0 - 60), closed_at=stale),
            self.T0 + 1800)
        self.assertEqual(lines, [])

    # harmonic-forge#1848: the store check runs on a failed repo too.
    def _offer_then_failed_repo(self, store_patch, *, recorded_only=False, checked=1531):
        self._cycle({1530: [{"id": 11, "body": self.BODY}]}, now_ts=self.T0)
        offers = watch_lane_posts.OfferState(self.path, now=self.T0 + 1800)
        with store_patch, \
                patch("watch_lane_posts._fetch_all_comments", return_value=None), \
                patch("watch_lane_posts._issue_meta", return_value=("open", set())), \
                contextlib.redirect_stderr(io.StringIO()):
            _, lines, ok = watch_lane_posts.queue_cycle(
                [self.REPO], "l3", {}, "t", candidate_pairs={(self.REPO, checked)},
                recorded_only=recorded_only, offers=offers, session=self.SESSION,
                now_ts=self.T0 + 1800)
        self.assertNotIn(self.REPO, ok)  # the repo's fetch really failed
        with contextlib.redirect_stdout(io.StringIO()):
            watch_lane_posts.deliver_queue_lines(lines, offers)
        return lines

    def test_1848_superseded_offer_retracts_on_failed_repo(self):
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = self._offer_then_failed_repo(
            self._store(kind="ready-for-l3", posted_at=self._iso(self.T0 - 60), closed_at=now))
        self.assertEqual(lines, [f"{self.REPO}#1530 left-queue-for-l3"])
        self.assertIsNone(watch_lane_posts.OfferState(self.path, now=self.T0 + 1800).get((self.REPO, 1530)))

    def test_1848_checked_unread_offer_kept_on_failed_repo_despite_closed_mark(self):
        """Preclose pass 1: a checked issue whose read failed is unknown state, which the
        in-process failed branch never drops on the closed mark (#1834); a restart must not either."""
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = self._offer_then_failed_repo(
            self._store(kind="ready-for-l3", posted_at=self._iso(self.T0 - 60), closed_at=now),
            checked=1530)
        self.assertEqual(lines, [])
        self.assertIsNotNone(watch_lane_posts.OfferState(self.path, now=self.T0 + 1800).get((self.REPO, 1530)))

    def test_1848_unsuperseded_offer_kept_on_failed_repo(self):
        """AC2: not superseded, not read, not on a recorded-only belt: kept, no line."""
        lines = self._offer_then_failed_repo(
            self._store(kind="discussion", posted_at=self._iso(self.T0 - 60)))
        self.assertEqual(lines, [])
        self.assertIsNotNone(watch_lane_posts.OfferState(
            self.path, now=self.T0 + 1800).get((self.REPO, 1530)))

    def test_1848_unchecked_offer_retracts_on_failed_repo_recorded_only(self):
        """Sticky-wicket latent 3: on a recorded-only belt an unchecked issue's absence is
        decisive, as in the in-process failed branch (#1834), so a restart retracts it too."""
        lines = self._offer_then_failed_repo(
            self._store(kind="discussion", posted_at=self._iso(self.T0 - 60)),
            recorded_only=True)
        self.assertEqual(lines, [f"{self.REPO}#1530 left-queue-for-l3"])
        self.assertIsNone(watch_lane_posts.OfferState(
            self.path, now=self.T0 + 1800).get((self.REPO, 1530)))

    def test_1848_unpolled_repo_offer_kept_recorded_only(self):
        """Preclose finding 1: a repo not in this cycle's `repos` was never read, so a
        recorded-only belt does not treat its absence as decisive; the offer ages out."""
        self._cycle({1530: [{"id": 11, "body": self.BODY}]}, now_ts=self.T0)
        other = "vitalharmony/harmonic-forge"
        offers = watch_lane_posts.OfferState(self.path, now=self.T0 + 1800)
        with patch("watch_lane_posts._fetch_all_comments", return_value=[]), \
                patch("watch_lane_posts._issue_meta", return_value=("open", set())), \
                contextlib.redirect_stderr(io.StringIO()):
            _, lines, ok = watch_lane_posts.queue_cycle(
                [other], "l3", {}, "t", candidate_pairs=set(), recorded_only=True,
                offers=offers, session=self.SESSION, now_ts=self.T0 + 1800)
        self.assertNotIn(self.REPO, ok)
        with contextlib.redirect_stdout(io.StringIO()):
            watch_lane_posts.deliver_queue_lines(lines, offers)
        self.assertEqual(lines, [])
        self.assertIsNotNone(watch_lane_posts.OfferState(
            self.path, now=self.T0 + 1800).get((self.REPO, 1530)))

    def test_1848_newer_post_supersedes_unchecked_offer_on_failed_repo(self):
        """Preclose finding 2: no closed mark, not recorded-only, so only #1141's store
        supersession (a newer non-queue post) retracts the unchecked offer."""
        lines = self._offer_then_failed_repo(
            self._store(kind="discussion", posted_at=self._iso(self.T0 + 60)))
        self.assertEqual(lines, [f"{self.REPO}#1530 left-queue-for-l3"])
        self.assertIsNone(watch_lane_posts.OfferState(
            self.path, now=self.T0 + 1800).get((self.REPO, 1530)))

    def _failed_repo_cycle(self, *, last_queue, checked, read, closed_mark, recorded_only):
        """Offer 1530 from an earlier cycle, then run a cycle in which sibling 1531's
        fetch fails (the repo leaves ok_repos) and 1530 reads as `read`."""
        seed, _, _ = self._cycle({1530: [{"id": 11, "body": self.BODY}]}, now_ts=self.T0)
        offers = watch_lane_posts.OfferState(self.path, now=self.T0 + 1800)
        mark = (dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if closed_mark else None)
        state = {"failed": ("open", set()), "closed": ("closed", set()),
                 "missing": ("missing", None)}[read]
        meta = lambda repo, issue: state if issue == 1530 else ("open", set())
        pairs = {(self.REPO, 1531)} | ({(self.REPO, 1530)} if checked else set())
        with self._store(kind="ready-for-l3", posted_at=self._iso(self.T0 - 60), closed_at=mark), \
                patch("watch_lane_posts._issue_meta", side_effect=meta), \
                patch("watch_lane_posts._fetch_all_comments", return_value=None), \
                patch("watch_lane_posts._retire_imc"), \
                contextlib.redirect_stderr(io.StringIO()):
            _, lines, ok = watch_lane_posts.queue_cycle(
                [self.REPO], "l3", dict(seed) if last_queue else {}, "t",
                candidate_pairs=pairs, recorded_only=recorded_only, offers=offers,
                session=self.SESSION, now_ts=self.T0 + 1800)
        self.assertNotIn(self.REPO, ok)
        with contextlib.redirect_stdout(io.StringIO()):
            watch_lane_posts.deliver_queue_lines(lines, offers)
        return f"{self.REPO}#1530 left-queue-for-l3" in lines

    def test_1848_restart_matches_in_process_on_failed_repo(self):
        """Sticky-wicket parity: after a restart the persisted-offer pass makes the
        in-process failed branch's keep-or-retract call for every kind of key."""
        rows = [(checked, read, mark, rec)
                for checked, reads in ((True, ("failed", "closed", "missing")), (False, ("failed",)))
                for read in reads for mark in (False, True) for rec in (False, True)]
        for checked, read, mark, rec in rows:
            with self.subTest(checked=checked, read=read, closed_mark=mark, recorded_only=rec):
                kw = dict(checked=checked, read=read, closed_mark=mark, recorded_only=rec)
                self.path.unlink(missing_ok=True)
                in_process = self._failed_repo_cycle(last_queue=True, **kw)
                self.path.unlink(missing_ok=True)
                restart = self._failed_repo_cycle(last_queue=False, **kw)
                self.assertEqual(restart, in_process)

    def test_1848_restart_checked_closed_read_retracts_on_failed_repo(self):
        """Preclose pass 2: checked 1530 reads closed while sibling 1531's fetch fails."""
        self.assertTrue(self._failed_repo_cycle(
            last_queue=False, checked=True, read="closed", closed_mark=True, recorded_only=False))
        self.assertIsNone(watch_lane_posts.OfferState(
            self.path, now=self.T0 + 1800).get((self.REPO, 1530)))

    def test_1848_retired_offer_retracts_on_failed_repo(self):
        """Sticky-wicket latent 4: an issue retired this cycle (a discharged deferral)
        retracts after a restart even though its repo's fetch failed."""
        self._cycle({1530: [{"id": 11, "body": self.BODY}]}, now_ts=self.T0)
        offers = watch_lane_posts.OfferState(self.path, now=self.T0 + 1800)

        def fake_discover(repo, lane, checked, read_at, *, retired_out=None, **_):
            retired_out.add(1530)
            return {}, False

        with patch("watch_lane_posts.discover_queue", side_effect=fake_discover), \
                contextlib.redirect_stderr(io.StringIO()):
            _, lines, ok = watch_lane_posts.queue_cycle(
                [self.REPO], "l3", {}, "t", candidate_pairs={(self.REPO, 1530)},
                offers=offers, session=self.SESSION, now_ts=self.T0 + 1800)
        self.assertNotIn(self.REPO, ok)
        self.assertEqual(lines, [f"{self.REPO}#1530 left-queue-for-l3"])

    def test_1015_same_process_poll_not_counted_new_process_counted(self):
        c = {1530: [{"id": 11, "body": self.BODY}]}
        self._cycle(c, now_ts=self.T0)
        # Same process: the previous poll's queue is carried in last_queue.
        tick = self._tick()
        queue, _, _ = self._cycle(c, now_ts=self.T0 + 300, tick=tick)
        self.assertEqual(tick.reoffer_suppressed, 1)
        tick = self._tick()
        self._cycle(c, now_ts=self.T0 + 600, tick=tick, last_queue=queue)
        self.assertEqual(tick.reoffer_suppressed, 0)
        # New process: empty last_queue, persisted entry suppresses.
        tick = self._tick()
        self._cycle(c, now_ts=self.T0 + 900, tick=tick)
        self.assertEqual(tick.reoffer_suppressed, 1)

    def test_ac1_different_or_unknown_session_reoffers(self):
        c = {1530: [{"id": 11, "body": self.BODY}]}
        self._cycle(c, now_ts=self.T0)
        _, lines, _ = self._cycle(c, now_ts=self.T0 + 60, session=(5151, 111))
        self.assertEqual(len(self._queued(lines)), 1, "a new session is re-offered")
        # An entry whose session_pid is null: re-offered even to a known session.
        self._cycle(c, now_ts=self.T0 + 120, session=(None, None))
        _, lines, _ = self._cycle(c, now_ts=self.T0 + 180)
        self.assertEqual(len(self._queued(lines)), 1, "a null-session entry re-offers")

    def test_pc1_unknown_session_prints_once_per_process(self):
        c = {1530: [{"id": 11, "body": self.BODY}]}
        unknown = (None, None)
        offers = watch_lane_posts.OfferState(self.path, now=self.T0)
        queue, lines1, _ = self._cycle(c, now_ts=self.T0, session=unknown,
                                       offers=offers)
        self.assertEqual(len(self._queued(lines1)), 1, "first tick offers")
        _, lines2, _ = self._cycle(c, now_ts=self.T0 + 60, session=unknown,
                                   last_queue=queue, offers=offers)
        self.assertEqual(self._queued(lines2), [], "same process: printed once")
        # A new process (empty last_queue) re-offers to the unknown session.
        _, lines3, _ = self._cycle(c, now_ts=self.T0 + 120, session=unknown)
        self.assertEqual(len(self._queued(lines3)), 1)

    def test_pass2_unknown_session_new_same_kind_comment_reoffers(self):
        unknown = (None, None)
        offers = watch_lane_posts.OfferState(self.path, now=self.T0)
        queue, _, _ = self._cycle({1530: [{"id": 11, "body": self.BODY}]},
                                  now_ts=self.T0, session=unknown, offers=offers)
        _, lines, _ = self._cycle(
            {1530: [{"id": 11, "body": self.BODY}, {"id": 12, "body": self.BODY}]},
            now_ts=self.T0 + 60, session=unknown, last_queue=queue, offers=offers)
        self.assertEqual(len(self._queued(lines)), 1,
                         "same process, new comment id: a new offer")

    def test_pass2_non_ascii_digit_key_is_skipped(self):
        offers = watch_lane_posts.OfferState(self.path, now=self.T0)
        offers.entries["o/r#٣"] = {"marker": "m", "comment_id": 1}
        offers.entries[f"{self.REPO}#7"] = {"marker": "m", "comment_id": 1}
        self.assertEqual(offers.keys(), [(self.REPO, 7)])

    def test_pc2_save_oserror_does_not_kill_belt(self):
        offers = watch_lane_posts.OfferState(self.path, now=self.T0)
        offers.record((self.REPO, 1530), "m", 1, self.SESSION, self.T0)
        out, err = io.StringIO(), io.StringIO()
        with patch.object(watch_lane_posts.OfferState, "save",
                          side_effect=OSError(28, "No space left on device")), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            watch_lane_posts.deliver_queue_lines(["x queued-for-l3 kind=m"], offers)
        self.assertIn("queued-for-l3", out.getvalue())
        self.assertIn("save failed", err.getvalue())
        self.assertIsNotNone(offers.get((self.REPO, 1530)), "in-memory state kept")

    def test_pc3_future_offered_at_never_suppresses_and_is_pruned(self):
        future = self.T0 + 86400
        state = watch_lane_posts.OfferState(self.path, now=future)
        state.record((self.REPO, 1530), "m", 11, self.SESSION, future)
        self.assertFalse(state.suppresses((self.REPO, 1530), "m", 11, self.SESSION,
                                          self.T0, watch_lane_posts.REOFFER_INTERVAL_S))
        state.save()
        loaded = watch_lane_posts.OfferState(self.path, now=self.T0)
        self.assertIsNone(loaded.get((self.REPO, 1530)))

    def test_pc4_unstattable_state_file_loads_empty(self):
        self.path.write_text("{}", encoding="utf-8")
        err = io.StringIO()
        with patch.object(Path, "exists", side_effect=PermissionError(13, "denied")), \
             contextlib.redirect_stderr(err):
            state = watch_lane_posts.OfferState(self.path, now=self.T0)
        self.assertEqual(state.entries, {})
        self.assertIn("unreadable", err.getvalue())

    def test_ac5a_persisted_entry_never_drives_carry_forward(self):
        self._cycle({1600: [{"id": 21, "body": self.BODY}]}, now_ts=self.T0,
                    candidates=(1600,))
        # The 1600 worktree is gone: absent from candidates, new process.
        for step in (1, 2):
            queue, lines, _ = self._cycle({}, now_ts=self.T0 + 1800 * step,
                                          candidates=())
            self.assertNotIn((self.REPO, 1600), queue)
            self.assertEqual(self._queued(lines), [])

    def test_ac5a_entries_older_than_max_age_are_pruned_on_load(self):
        old = self.T0 - (belt_candidates.DEFAULT_MAX_AGE_DAYS + 1) * 86400
        state = watch_lane_posts.OfferState(self.path, now=old)
        state.record((self.REPO, 1530), "m", 1, self.SESSION, old)
        state.record((self.REPO, 1531), "m", 1, self.SESSION, self.T0)
        state.save()
        loaded = watch_lane_posts.OfferState(self.path, now=self.T0)
        self.assertIsNone(loaded.get((self.REPO, 1530)))
        self.assertIsNotNone(loaded.get((self.REPO, 1531)))

    def test_ac4_state_saved_only_after_print(self):
        offers = watch_lane_posts.OfferState(self.path, now=self.T0)
        with patch("watch_lane_posts._fetch_all_comments",
                   return_value=[{"id": 11, "body": self.BODY}]), \
             patch("watch_lane_posts._issue_meta", return_value=("open", set())), \
             contextlib.redirect_stderr(io.StringIO()):
            _, lines, _ = watch_lane_posts.queue_cycle(
                [self.REPO], "l3", {}, "t", candidate_pairs={(self.REPO, 1530)},
                offers=offers, session=self.SESSION, now_ts=self.T0)

        def boom(*a, **k):
            if a and "queued-for-" in str(a[0]):
                raise BrokenPipeError("print failed")
        with patch("builtins.print", side_effect=boom):
            with self.assertRaises(BrokenPipeError):
                watch_lane_posts.deliver_queue_lines(lines, offers)
        self.assertIsNone(watch_lane_posts.OfferState(self.path, now=self.T0 + 3600).get((self.REPO, 1530)))


class ImcBeltLifecycleTests(unittest.TestCase):
    """harmonic-forge#1124 AC3 and AC5 (belt half). Temp stores only."""

    def setUp(self):
        import imc_waiver
        import batch_auth
        self.imc, self.ba = imc_waiver, batch_auth
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = self.tmp / "imc"
        self.store.mkdir()
        archive_root = self.tmp / "telemetry"
        archive_root.mkdir()
        (archive_root / ".hf-telemetry-test-root").write_text("t", encoding="utf-8")
        for patcher in (patch.object(imc_waiver, "IMC_STATE_DIR", self.store),
                        patch.dict(os.environ, {"HARMONIC_FORGE_TELEMETRY_ARCHIVE":
                                                str(archive_root)})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_belt_cycle_retires_closed_imc_key(self):
        (self.store / "F900.json").write_text(json.dumps({"key": "F900"}))
        (self.store / "F900.waiver.json").write_text(json.dumps({"status": "recorded"}))
        with patch("watch_lane_posts._issue_meta", return_value=("closed", set())), \
                patch("belt_candidates.retire_candidate"), \
                patch.object(self.imc.subprocess, "run") as imc_run, \
                patch("watch_lane_posts.gh_as") as gh:
            discover_queue("vitalharmony/harmonic-forge", "l1", {900})
        imc_run.assert_not_called()
        gh.assert_not_called()
        self.assertFalse((self.store / "F900.waiver.json").exists())
        self.assertTrue(list((self.store / "archive").glob("F900.waiver.*.json")))

    def test_entry_8_days_expired_pruned_without_batch_line(self):
        state_path = self.tmp / "batch-authorized.json"
        self.ba.authorize(["F10", "F11"], state_path=state_path)
        now = dt.datetime.now(dt.timezone.utc)
        state = self.ba._load(state_path)
        state["F10"]["expires_at"] = (now - dt.timedelta(days=8)).isoformat()
        state["F11"]["expires_at"] = (now - dt.timedelta(days=6)).isoformat()
        self.ba._save(state, state_path)
        watch_lane_posts.queue_cycle(["vitalharmony/harmonic-forge"], "l1", {},
                                     "2026-10-21T00:00:00Z", batch_state_path=state_path)
        state = self.ba._load(state_path)
        self.assertNotIn("F10", state)
        self.assertIn("F11", state)


class TokenSinksT2Tests(unittest.TestCase):
    """harmonic-forge#1393 (token-sinks T2): the watcher's emit filter. Retractions of
    Lane 1's own queue go to stderr; branch-ahead notices are keyed by commit, persisted,
    counted after the newest completion, and never sent for a tooling-exception issue."""

    COMPLETION = ("## L2D — receipt-backed status (harmonic-forge#371)\n\ntext")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.notices = Path(self.tmp.name) / "branch-ahead-notified.json"
        self.head = "aaa111"
        self.count = "3"
        self.author_dates = ""     # `git log --format=%at base..HEAD`: one epoch per commit

    def git(self, wt, *a):
        if a[0] == "merge-base":
            return "base"
        if a[0] == "log":
            return self.author_dates
        if a[0] == "rev-list":
            return self.count
        if a[0] == "rev-parse":
            return self.head
        return "fix/1-x"

    def lines(self, comments=(), last_ahead=None, labels=frozenset(), resolutions=None):
        res = resolutions if resolutions is not None else [("/wt", ("o/r", 1), "resolved")]
        with patch("watch_lane_posts._run_git", side_effect=self.git), \
             patch("watch_lane_posts._fetch_all_comments", return_value=list(comments)), \
             patch("watch_lane_posts._issue_meta", return_value=("open", labels, None)):
            return branch_ahead_lines(res, {} if last_ahead is None else last_ahead, self.notices)

    # one notice per commit key, not per report string
    def test_many_polls_at_one_head_print_one_notice(self):
        last: dict = {}
        first = self.lines(last_ahead=last)
        self.count = "4"                       # the report string changes, the HEAD does not
        again = self.lines(last_ahead=last)
        self.assertEqual((len(first), again), (1, []))

    def test_a_restarted_watcher_does_not_re_announce_the_same_head(self):
        self.assertEqual(len(self.lines()), 1)
        self.assertEqual(self.lines(last_ahead={}), [])   # a new process: empty in-memory state

    def test_a_new_head_prints_one_more(self):
        self.assertEqual(len(self.lines()), 1)
        self.head = "bbb222"
        self.assertEqual(len(self.lines()), 1)

    def test_keys_are_pruned_when_the_worktree_is_gone(self):
        self.lines()
        self.assertEqual(len(json.loads(self.notices.read_text())), 1)
        self.lines(resolutions=[])
        self.assertEqual(json.loads(self.notices.read_text()), {})

    # counted after the newest completion
    def test_commits_after_a_completion_are_not_announced_here(self):
        """Operator ruling 2026-11-18 (harmonic-forge#1393 post-verdict): unreported work after a
        completion is tracked by its own issue; this notice speaks only for no completion."""
        done = [{"body": self.COMPLETION, "created_at": "2026-11-18T01:00:00Z"}]
        t = watch_lane_posts._parse_iso("2026-11-18T01:00:00Z").timestamp()
        self.author_dates = f"{int(t) - 500}\n{int(t) + 10}\n{int(t) + 20}"
        self.assertEqual(self.lines(comments=done), [])

    def test_a_completion_with_nothing_after_it_is_silent(self):
        done = [{"body": self.COMPLETION, "created_at": "2026-11-18T01:00:00Z"}]
        t = watch_lane_posts._parse_iso("2026-11-18T01:00:00Z").timestamp()
        self.author_dates = f"{int(t) - 500}\n{int(t) - 1}"
        self.assertEqual(self.lines(comments=done), [])

    def test_a_rebase_after_the_completion_does_not_count_as_new_work(self):
        """A real repository: a rebase gives every commit a new COMMITTER date and keeps its
        AUTHOR date. `rev-list --after` read the committer date and re-announced reported work."""
        import subprocess as sp
        root = Path(self.tmp.name) / "repo"
        root.mkdir()
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

        def git(*a, when=None):
            e = dict(env)
            if when:
                e["GIT_AUTHOR_DATE"] = e["GIT_COMMITTER_DATE"] = when
            sp.run(["git", "-C", str(root), *a], check=True, capture_output=True, env=e)
        sp.run(["git", "init", "-q", "-b", "main", str(root)], check=True, env=env)
        git("commit", "--allow-empty", "-m", "base", when="2026-11-17T00:00:00Z")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        git("checkout", "-q", "-b", "fix/1-x")
        git("commit", "--allow-empty", "-m", "work", when="2026-11-18T00:30:00Z")   # before the L2D
        git("checkout", "-q", "main")
        git("commit", "--allow-empty", "-m", "main moves", when="2026-11-18T02:00:00Z")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        git("checkout", "-q", "fix/1-x")
        git("rebase", "-q", "main", when="2026-11-18T03:00:00Z")   # new committer dates, same author dates
        done = [{"body": self.COMPLETION, "created_at": "2026-11-18T01:00:00Z"}]
        with patch("watch_lane_posts._fetch_all_comments", return_value=done), \
             patch("watch_lane_posts._issue_meta", return_value=("open", set(), None)):
            self.assertIsNone(branch_ahead_without_completion(str(root), "o/r", 1))

    def test_each_lane_has_its_own_notice_store(self):
        l1 = watch_lane_posts._branch_notices_path("l1")
        l2 = watch_lane_posts._branch_notices_path("l2")
        self.assertNotEqual(l1, l2)
        # one lane announcing a HEAD never silences another lane's watcher
        other = Path(self.tmp.name) / "other.json"
        with patch("watch_lane_posts._run_git", side_effect=self.git), \
             patch("watch_lane_posts._fetch_all_comments", return_value=[]), \
             patch("watch_lane_posts._issue_meta", return_value=("open", set(), None)):
            first = branch_ahead_lines([("/wt", ("o/r", 1), "resolved")], {}, self.notices)
            second = branch_ahead_lines([("/wt", ("o/r", 1), "resolved")], {}, other)
        self.assertEqual((len(first), len(second)), (1, 1))

    def test_the_poll_loop_uses_a_per_lane_notice_store(self):
        import ast
        tree = ast.parse(Path(watch_lane_posts.__file__).read_text(encoding="utf-8"))
        main = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_main")
        calls = [n for n in ast.walk(main) if isinstance(n, ast.Call)
                 and getattr(n.func, "id", None) == "branch_ahead_lines"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(ast.unparse(calls[0].args[2]).split("(")[0], "_branch_notices_path")

    # tooling-exception issues
    def test_a_tooling_exception_issue_prints_nothing_in_any_lane(self):
        self.assertEqual(self.lines(labels=frozenset({"tooling-exception"})), [])

    def test_an_unreadable_label_set_prints_nothing(self):
        with patch("watch_lane_posts._run_git", side_effect=self.git), \
             patch("watch_lane_posts._fetch_all_comments", return_value=[]), \
             patch("watch_lane_posts._issue_meta", return_value=(None, None, None)):
            self.assertIsNone(branch_ahead_without_completion("/wt", "o/r", 1))

    # retractions
    def retraction_output(self, lane):
        offers = watch_lane_posts.OfferState(Path(self.tmp.name) / "offers.json", now=1_800_000_000.0)
        out, err = io.StringIO(), io.StringIO()
        with patch("watch_lane_posts._fetch_all_comments", return_value=[]), \
             patch("watch_lane_posts._issue_meta", return_value=("open", set(), None)), \
             contextlib.redirect_stderr(err):
            queue, lines, _ok = watch_lane_posts.queue_cycle(
                ["vitalharmony/hrse"], lane, {("vitalharmony/hrse", 1530): "ready-for-l3 owes=spec"},
                "t", candidate_pairs={("vitalharmony/hrse", 1530)}, recorded_only=False,
                offers=offers, session=(1, 2), tick=None, now_ts=1_800_000_000.0)
        return lines, err.getvalue()

    def test_lane_1s_own_retraction_goes_to_stderr_not_stdout(self):
        lines, err = self.retraction_output("l1")
        self.assertFalse([l for l in lines if "left-queue-for" in l], lines)
        self.assertIn("vitalharmony/hrse#1530 left-queue-for-l1", err)

    def test_a_lane_2_retraction_stays_on_stdout(self):
        lines, _ = self.retraction_output("l2")
        self.assertIn("vitalharmony/hrse#1530 left-queue-for-l2", lines)

    def test_a_lane_3_retraction_stays_on_stdout(self):
        lines, _ = self.retraction_output("l3")
        self.assertIn("vitalharmony/hrse#1530 left-queue-for-l3", lines)


class DiscussionCandidateWatchTests(unittest.TestCase):
    """harmonic-forge#1516: a Plan-First ratification is a Lane 1 `discussion` posted
    while Lane 2 has no branch on the issue. The recorded candidate must reach the
    comment watch, be announced once, and not be primed away."""

    REPO = "vitalharmony/harmonic-forge"
    ISSUE = 1512
    PAIR = (REPO, ISSUE)
    NOW = "2026-11-23T21:00:00Z"
    POSTED = dt.datetime(2026, 11, 23, 20, 43, 52, tzinfo=dt.timezone.utc)
    DISCUSSION = {
        "id": 7113473035, "created_at": "2026-11-23T20:43:41Z",
        "html_url": "https://github.com/vitalharmony/harmonic-forge/issues/1512#issuecomment-7113473035",
        "body": "## Verdict: PROCEED\n\n<!-- l1-post v1; kind=discussion; posted-by=LANE1 -->",
    }

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.wm = Watermarks(root / "wm")
        self.seen = SeenSet(root / "seen.tsv")
        self.primed: set = set()
        self.store = root / "candidates"

    def _cycle(self, targets, live, comments=None, now=None, allow_priming=True):
        deferred: list = []
        with patch("watch_lane_posts._fetch_comments",
                   return_value=[self.DISCUSSION] if comments is None else comments):
            lines, _failed = watch_lane_posts.comment_watch_cycle(
                targets, {"l1"}, now or self.NOW, self.wm, self.seen, self.primed,
                allow_priming=allow_priming, deferred_advances=deferred, self_lane="l2",
                live_candidates=live)
        watch_lane_posts.deliver_comment_lines(lines, self.seen, self.wm, deferred, out=io.StringIO())
        return lines

    # -- the reader ------------------------------------------------------------
    def test_only_a_watched_lanes_recent_discussion_in_the_belts_repos_is_read(self):
        base = self.store
        candidate_store.record_candidate(self.REPO, 1, "discussion", "l1", base_dir=base)   # read
        candidate_store.record_candidate(self.REPO, 2, "finding", "l1", base_dir=base)      # not a discussion
        candidate_store.record_candidate(self.REPO, 3, "gate-result", "l1", base_dir=base)  # not a discussion
        candidate_store.record_candidate(self.REPO, 4, "discussion", "l2", base_dir=base)   # lane not watched
        candidate_store.record_candidate("vitalharmony/hrse", 5, "discussion", "l1", base_dir=base)  # other repo
        candidate_store.record_candidate(self.REPO, 6, "handoff", "l1", base_dir=base)      # a queue kind
        belt_candidates._candidate_path(base, self.REPO, 7).write_text("{not json")          # malformed
        read = watch_lane_posts.read_watched_discussion_candidates([self.REPO], {"l1"}, base_dir=base)
        self.assertEqual(set(read), {(self.REPO, 1)})
        self.assertIsInstance(read[(self.REPO, 1)], dt.datetime)

    def test_a_discussion_older_than_the_replay_horizon_is_not_read(self):
        candidate_store.record_candidate(self.REPO, 1, "discussion", "l1", base_dir=self.store)
        later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(
            hours=watch_lane_posts._WATERMARK_STALE_HOURS + 1)
        self.assertEqual(watch_lane_posts.read_watched_discussion_candidates(
            [self.REPO], {"l1"}, now=later, base_dir=self.store), {})

    def test_a_closed_marked_candidate_is_still_read(self):
        # harmonic-forge#1891 post-verdict R1: the closed mark is the queue's
        # retirement (#854). Lane 1's queue read now unions in Lane 2/3
        # discussions, so a queue scan can mark one; the comment watch must
        # still read it.
        candidate_store.record_candidate(self.REPO, 1, "discussion", "l1", base_dir=self.store)
        path = belt_candidates._candidate_path(self.store, self.REPO, 1)
        entry = json.loads(path.read_text())
        entry["closed_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        path.write_text(json.dumps(entry))
        self.assertEqual(set(watch_lane_posts.read_watched_discussion_candidates(
            [self.REPO], {"l1"}, base_dir=self.store)), {(self.REPO, 1)})

    def test_a_closed_marked_candidate_is_still_skipped_by_the_queue_read(self):
        candidate_store.record_candidate(self.REPO, 1, "discussion", "l3", base_dir=self.store)
        path = belt_candidates._candidate_path(self.store, self.REPO, 1)
        entry = json.loads(path.read_text())
        entry["closed_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        path.write_text(json.dumps(entry))
        self.assertEqual(watch_lane_posts.read_queue_candidates(
            [self.REPO], "l1", base_dir=self.store), set())

    def test_the_lane1_queue_read_accepts_a_one_shot_iterator(self):
        # harmonic-forge#1891 post-verdict R3: Lane 1 reads `repos` twice.
        candidate_store.record_candidate(self.REPO, 1, "completion", "l2", base_dir=self.store)
        candidate_store.record_candidate(self.REPO, 1, "discussion", "l3", base_dir=self.store)
        self.assertEqual(watch_lane_posts.read_queue_candidates(
            iter([self.REPO]), "l1", base_dir=self.store), {(self.REPO, 1)})

    # -- the cycle: TC1 --------------------------------------------------------
    def test_a_live_candidate_with_no_worktree_is_announced_once_then_not_again(self):
        first = self._cycle([self.PAIR], {self.PAIR: self.POSTED})
        self.assertEqual(first, ["vitalharmony/harmonic-forge#1512 l1 — discussion"])
        second = self._cycle([self.PAIR], {self.PAIR: self.POSTED}, now="2026-11-23T21:05:00Z")
        self.assertEqual(second, [], "the watermark and the seen-set must stop a repeat")

    def test_without_the_live_seed_the_post_is_primed_away_which_is_why_the_seed_exists(self):
        """The handoff's step 2 said priming applies unchanged. It does not survive
        contact with the cycle: a never-read target is primed on first sight, and
        the discussion the candidate exists to announce is suppressed."""
        lines = self._cycle([self.PAIR], None)
        self.assertEqual(len(lines), 1)
        self.assertIn("PRIMED at first arm, not announced", lines[0])
        self.assertNotEqual(lines[0], "vitalharmony/harmonic-forge#1512 l1 — discussion",
                            "the plain announcement is what the lane acts on; this is the suppression notice")
        self.assertEqual(self._cycle([self.PAIR], None, now="2026-11-23T21:05:00Z"), [],
                         "and it is never announced afterwards")

    def test_a_candidate_gets_no_live_seed_once_it_has_a_watermark(self):
        self.wm.advance("vitalharmony", watch_lane_posts._wm_key(self.REPO, self.ISSUE),
                        dt.datetime(2026, 11, 23, 20, 59, tzinfo=dt.timezone.utc))
        lines = self._cycle([self.PAIR], {self.PAIR: self.POSTED}, comments=[])
        self.assertEqual(lines, [])

    # -- TC3: a worktree-resolved pair is unchanged ----------------------------
    def test_a_worktree_pair_behaves_the_same_with_or_without_another_live_candidate(self):
        other = (self.REPO, 9999)
        def run(live):
            self.setUp()
            self.wm.advance("vitalharmony", watch_lane_posts._wm_key(self.REPO, self.ISSUE),
                            dt.datetime(2026, 11, 23, 20, 40, tzinfo=dt.timezone.utc))
            return self._cycle([self.PAIR], live)
        self.assertEqual(run(None), run({other: self.POSTED}))
        self.assertEqual(run(None), ["vitalharmony/harmonic-forge#1512 l1 — discussion"])

    # -- the arm-time split ----------------------------------------------------
    def test_a_genuine_first_arm_primes_the_candidates_it_finds_and_announces_later_ones(self):
        split = watch_lane_posts.split_live_discussion_candidates
        early, late = (self.REPO, 1), (self.REPO, 2)
        live, arm = split({early: self.POSTED}, None, allow_priming=True)
        self.assertEqual((live, arm), ({}, {early}))
        live, arm = split({early: self.POSTED, late: self.POSTED}, arm, allow_priming=True)
        self.assertEqual(set(live), {late})
        self.assertEqual(arm, {early}, "the arm-time set is fixed at the first cycle")

    def test_a_re_arm_over_an_existing_seen_set_announces_every_candidate(self):
        split = watch_lane_posts.split_live_discussion_candidates
        live, arm = split({(self.REPO, 1): self.POSTED}, None, allow_priming=False)
        self.assertEqual(set(live), {(self.REPO, 1)})
        self.assertEqual(arm, set())

    # -- the wiring ------------------------------------------------------------
    def test_main_adds_the_recorded_discussions_to_the_comment_watch_targets(self):
        source = Path(watch_lane_posts.__file__).read_text()
        self.assertIn("read_watched_discussion_candidates(repos, watch)", source)
        self.assertIn("sorted(discovered | static_pairs | set(discussion_candidates))", source)
        self.assertIn("live_candidates=live_candidates", source)
        self.assertIn("split_live_discussion_candidates(", source)


class DeferralTriggerTests(unittest.TestCase):
    """harmonic-forge#1564 (design amendment): Lane 1's belt queues a recorded
    R-0352 deferral when its recorded `operator_login` posts `go`, optionally
    with one token. Every case runs the real `discover_queue`, `_classify` and
    `queue_cycle` on fixture threads; only the GitHub reads are patched, and
    every store write goes to a temp directory."""

    REPO = "vitalharmony/hrse"
    N = 2764
    OTHER = 2765
    OP = "vitalharmony"
    MARKER = "deferral-trigger owes=handoff"
    LINE = f"vitalharmony/hrse#{N} queued-for-l1 kind=deferral-trigger owes=handoff"
    DEFERRAL = ("## R-0039 filing-bar exception: `blocked-on-prerequisite`\n\n"
                "No Lane 1 handoff accompanies this filing.\n\n"
                "**Reason given at filing time:** waits on hrse#1810\n")
    # l1_post stamps no posted-by (l1_post.py's footer); lane-comment does.
    L1_HANDOFF = "## Handoff: H2764\n\nScope.\n\n" + _marker("handoff", None, " plan-first=false;")
    L1_POST_DISCUSSION = "Noted.\n\n" + _marker("discussion", None)
    L1_POST_REWORK = "## Rework — H2764\n\nFix.\n\n" + _marker("rework", None, " rework=correction;")
    LANE1_DISCUSSION = "Not released yet.\n\n" + _marker("discussion", "LANE1")
    LANE_UNSET_DISCUSSION = "Not released yet.\n\n" + _marker("discussion", "LANE-unset")
    L2_FINDING = "Finding text.\n\n" + _marker("finding", "LANE2")
    L2_PLAN = "## Plan\n\nSteps.\n\n" + _marker("plan", "LANE2")
    UNVERIFIABLE = ("Checked.\n\n<!-- l1-post v1; kind=discussion; posted-by=LANE1; "
                    "body-sha256=" + "0" * 64 + " -->")
    IMC = "## IMC waiver — K2764\n\nWaived."
    UI = "## UI grant — H2764\n\nGranted."
    T0 = 1_800_000_000.0
    SESSION = (4242, 987654)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for patcher in (patch.object(candidate_store, "DEFAULT_CANDIDATES_DIR", self.dir / "candidates"),
                        patch.object(deferral_store, "DEFAULT_CANDIDATES_DIR", self.dir / "candidates"),
                        patch("watch_lane_posts._sticky_wicket_owed", return_value=False),
                        patch("watch_lane_posts._prune_batch")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def c(self, cid, body, login=None):
        return {"id": cid, "body": body, "user": {"login": login or self.OP}}

    def thread(self, *extra):
        return [self.c(100, self.DEFERRAL), *extra]

    def record(self, source="filing", recorded_at=None, login=OP):
        deferral_store.record_deferral(self.REPO, self.N, source, operator_login=login)
        if recorded_at is not None:
            path = deferral_store._deferral_path(self.REPO, self.N, None)
            entry = json.loads(path.read_text(encoding="utf-8"))
            entry["recorded_at"] = recorded_at
            path.write_text(json.dumps(entry), encoding="utf-8")

    def entry(self):
        return deferral_store.deferral_entry(self.REPO, self.N)

    def discover(self, comments, meta=("open", set(), None), active=None, lane="l1"):
        ids: dict = {}
        err = io.StringIO()
        with patch("watch_lane_posts._fetch_all_comments", return_value=comments), \
             patch("watch_lane_posts._issue_meta", return_value=meta), \
             patch("watch_lane_posts._active_milestones", return_value=active), \
             contextlib.redirect_stderr(err):
            queue, ok = discover_queue(self.REPO, lane, {self.N}, marker_ids=ids)
        self.assertTrue(ok)
        self.stderr = err.getvalue()
        return queue, ids

    def queued(self, comments, **kw):
        return self.discover(comments, **kw)[0] == {self.N: self.MARKER}

    # AC3
    def test_a_go_after_the_deferral_queues_from_an_empty_candidate_set(self):
        self.record()
        for body in ("go", "go R", "go E3", "go H2766", "go #2766", "Go."):
            with self.subTest(body=body), \
                 patch("watch_lane_posts._fetch_all_comments", return_value=self.thread(self.c(101, body))), \
                 patch("watch_lane_posts._issue_meta", return_value=("open", set(), None)), \
                 contextlib.redirect_stderr(io.StringIO()):
                _, lines, _ = watch_lane_posts.queue_cycle([self.REPO], "l1", {}, "t", candidate_pairs=set())
                self.assertEqual(lines, [self.LINE])

    def test_a_quote_reply_then_go_is_not_watched(self):
        """N1 (inverted): a Quote reply ending in `go` is the accepted residual."""
        self.record()
        self.assertFalse(self.queued(self.thread(self.c(101, "> Waits on hrse#1810.\n\ngo"))))

    # AC4
    def test_tool_and_lane_posts_queue_nothing(self):
        """Each lane or tool post appears twice: as written, and with `go` as
        its first line, so the classified-comment exclusion itself is what
        keeps it out, not just the grammar (preclose #12)."""
        self.record()
        for body in (self.L1_POST_DISCUSSION, self.L2_FINDING, self.UNVERIFIABLE, self.IMC, self.UI,
                     "Prerequisite merged; unblocked.",
                     *self.GO_FIRST_CLASSIFIED):
            with self.subTest(body=body[:24]):
                self.assertFalse(self.queued(self.thread(self.c(101, body))))

    # The tool and lane posts the operator login also posts, each opening with `go`.
    GO_FIRST_CLASSIFIED = (
        "go\n\n" + _marker("discussion", "LANE2"),
        "go\n\n" + _marker("finding", "LANE2"),
        "go\n\n" + _marker("discussion", None),
        "go\n\n" + _marker("discussion", "LANE-unset"),
    )

    def test_a_classified_comment_whose_first_line_is_go_queues_nothing(self):
        """preclose #1: a `posted-by=LANE2` discussion, an l2 finding, an
        `l1_post` discussion and a `LANE-unset` discussion, from the operator
        login, each opening with `go`."""
        self.record()
        for body in self.GO_FIRST_CLASSIFIED:
            with self.subTest(body=body[-40:]):
                self.assertIsNotNone(watch_lane_posts._classify(body))
                self.assertTrue(watch_lane_posts.RELEASE_RE.fullmatch(watch_lane_posts._first_raw_line(body)))
                self.assertFalse(self.queued(self.thread(self.c(101, body))))

    def test_a_quoted_heading_by_another_login_keeps_the_pending_release(self):
        """preclose #7: the anchor is the recorded login's own deferral
        comment, so a collaborator quoting the heading after the `go` neither
        moves the anchor nor drops the release."""
        self.record()
        queue, ids = self.discover(self.thread(self.c(101, "go"),
                                               self.c(102, self.DEFERRAL, login="kytxii")))
        self.assertEqual(queue, {self.N: self.MARKER})
        self.assertEqual(ids, {self.N: 101})

    def test_wording_outside_the_grammar_queues_nothing(self):
        self.record()
        for body in ("go ahead and file it", "ok go", "## go", "go later", "go ahead", "go E3x"):
            with self.subTest(body=body):
                self.assertFalse(self.queued(self.thread(self.c(101, body))))

    def test_a_go_by_another_login_queues_nothing(self):
        """`kytxii` is hrse's second collaborator. The second thread carries a
        copied deferral heading by that login as the newest anchor, so only the
        recorded filing login, not the anchor's, keeps it out."""
        self.record()
        self.assertFalse(self.queued(self.thread(self.c(101, "go", login="kytxii"))))
        self.assertFalse(self.queued(self.thread(self.c(101, self.DEFERRAL, login="kytxii"),
                                                 self.c(102, "go", login="kytxii"))))

    def test_a_go_on_an_entry_with_no_operator_login_queues_nothing(self):
        self.record(login=None)
        self.assertNotIn("operator_login", self.entry())
        self.assertFalse(self.queued(self.thread(self.c(101, "go"))))

    # AC5
    def test_a_go_before_the_deferral_queues_nothing(self):
        self.record()
        self.assertFalse(self.queued([self.c(99, "go"), self.c(100, self.DEFERRAL)]))

    # AC6
    def test_a_lane_1_handoff_after_the_go_discharges_the_entry(self):
        self.record()
        queue, _ = self.discover(self.thread(self.c(101, "go"), self.c(102, self.L1_HANDOFF)))
        self.assertEqual(queue, {})
        self.assertIsNone(self.entry())

    def test_a_lane1_lane_comment_clears_and_a_second_go_queues_under_its_id(self):
        self.record()
        cleared = self.thread(self.c(101, "go"), self.c(102, self.LANE1_DISCUSSION))
        queue, _ = self.discover(cleared)
        self.assertEqual(queue, {})
        self.assertIsNotNone(self.entry())
        queue, ids = self.discover(cleared + [self.c(103, "go")])
        self.assertEqual(queue, {self.N: self.MARKER})
        self.assertEqual(ids, {self.N: 103})

    def test_a_lane_unset_discussion_does_not_clear(self):
        self.record()
        queue, ids = self.discover(self.thread(self.c(101, "go"), self.c(102, self.LANE_UNSET_DISCUSSION)))
        self.assertEqual(queue, {self.N: self.MARKER})
        self.assertEqual(ids, {self.N: 101})

    def test_an_l1_post_kind_other_than_handoff_does_not_clear(self):
        self.record()
        for body in (self.L1_POST_DISCUSSION, self.L1_POST_REWORK):
            with self.subTest(body=body[:24]):
                queue, ids = self.discover(self.thread(self.c(101, "go"), self.c(102, body)))
                self.assertEqual(queue, {self.N: self.MARKER})
                self.assertEqual(ids, {self.N: 101})
                self.assertIsNotNone(self.entry())

    # AC7
    def test_a_closed_issue_discharges_the_entry(self):
        self.record()
        queue, _ = self.discover(self.thread(self.c(101, "go")), meta=("closed", set(), None))
        self.assertEqual(queue, {})
        self.assertIsNone(self.entry())

    def _discharge_lines(self):
        return [line for line in self.stderr.splitlines()
                if f"deferral discharged {self.REPO}#{self.N}" in line]

    def test_a_backfill_entry_with_no_anchor_is_discharged_with_one_line(self):
        self.record(source="backfill")
        queue, _ = self.discover([self.c(101, "go")])
        self.assertEqual(queue, {})
        self.assertIsNone(self.entry())
        self.assertEqual(len(self._discharge_lines()), 1)

    def test_an_old_filing_entry_with_no_anchor_is_discharged_with_one_line(self):
        old = (dt.datetime.now(dt.timezone.utc) - watch_lane_posts.DEFERRAL_NO_ANCHOR_GRACE
               - dt.timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.record(recorded_at=old)
        queue, _ = self.discover([])
        self.assertEqual(queue, {})
        self.assertIsNone(self.entry())
        self.assertEqual(len(self._discharge_lines()), 1)

    def test_a_fresh_filing_entry_with_an_empty_thread_is_kept(self):
        self.record()
        queue, _ = self.discover([])
        self.assertEqual(queue, {})
        self.assertIsNotNone(self.entry())
        self.assertEqual(self._discharge_lines(), [])

    # preclose #12
    def test_a_closed_deferral_retracts_on_a_tick_whose_other_fetch_fails(self):
        """The deferral closes on a tick where another candidate's thread read
        fails; the item retracts and the next tick does not re-emit it."""
        self.record()
        key = (self.REPO, self.N)

        def meta(_repo, issue):
            return ("closed", set(), None) if issue == self.N else ("open", set(), None)

        err = io.StringIO()
        with patch("watch_lane_posts._issue_meta", side_effect=meta), \
             patch("watch_lane_posts._fetch_all_comments", return_value=None), \
             contextlib.redirect_stderr(err):
            queue1, lines1, ok1 = watch_lane_posts.queue_cycle(
                [self.REPO], "l1", {key: self.MARKER}, "t", candidate_pairs={(self.REPO, self.OTHER)})
        self.assertEqual(ok1, set())
        self.assertIsNone(self.entry())
        with patch("watch_lane_posts._issue_meta", side_effect=meta), \
             patch("watch_lane_posts._fetch_all_comments", return_value=[]), \
             contextlib.redirect_stderr(err):
            queue2, lines2, _ = watch_lane_posts.queue_cycle(
                [self.REPO], "l1", queue1, "t", candidate_pairs={(self.REPO, self.OTHER)})
        self.assertNotIn(key, queue2)
        self.assertEqual(lines1 + lines2, [])
        self.assertEqual(err.getvalue().count(f"{self.REPO}#{self.N} left-queue-for-l1"), 1)

    def test_a_closed_deferral_retracts_with_offer_state_on_a_failed_tick(self):
        """preclose #0: the same retraction through `queue_cycle`'s `offers`
        call site, the one `main()` runs. The closed deferral's queued item is
        an owed plan review (AC8: it wins over the trigger), so only
        `retired_out` retracts it: the fix (d) filter covers the deferral
        kind alone (N4)."""
        self.record()
        key = (self.REPO, self.N)
        marker = "plan owes=plan-review"
        offers = watch_lane_posts.OfferState(self.dir / "offered.json", now=self.T0)
        offers.record(key, marker, 101, self.SESSION, self.T0)

        def meta(_repo, issue):
            return ("closed", set(), None) if issue == self.N else ("open", set(), None)

        err = io.StringIO()
        with patch("watch_lane_posts._issue_meta", side_effect=meta), \
             patch("watch_lane_posts._fetch_all_comments", return_value=None), \
             contextlib.redirect_stderr(err):
            queue, lines, ok = watch_lane_posts.queue_cycle(
                [self.REPO], "l1", {key: marker}, "t", candidate_pairs={(self.REPO, self.OTHER)},
                offers=offers, session=self.SESSION, now_ts=self.T0 + 60)
        self.assertEqual(ok, set())
        self.assertIsNone(self.entry())
        self.assertNotIn(key, queue)
        self.assertEqual(lines, [])
        self.assertEqual(err.getvalue().count(f"{self.REPO}#{self.N} left-queue-for-l1"), 1)
        self.assertIsNone(offers.get(key))

    def test_a_writer_discharged_release_retracts_on_a_failed_tick(self):
        """preclose #9: tick 1 queues the go; `l1_post` then discharges the
        entry at the writer; tick 2's other read fails. The item is not
        carried forward, and retracts once, in recorded-only mode too."""
        key = (self.REPO, self.N)
        for recorded_only in (False, True):
            with self.subTest(recorded_only=recorded_only):
                self.record()
                err = io.StringIO()
                with patch("watch_lane_posts._issue_meta", return_value=("open", set(), None)), \
                     contextlib.redirect_stderr(err):
                    with patch("watch_lane_posts._fetch_all_comments",
                               return_value=self.thread(self.c(101, "go"))):
                        queue1, lines1, _ = watch_lane_posts.queue_cycle(
                            [self.REPO], "l1", {}, "t", candidate_pairs=set(),
                            recorded_only=recorded_only)
                    self.assertEqual(lines1, [self.LINE])
                    self.assertTrue(deferral_store.discharge_deferral(self.REPO, self.N, "handoff posted"))
                    with patch("watch_lane_posts._fetch_all_comments", return_value=None):
                        queue2, lines2, ok2 = watch_lane_posts.queue_cycle(
                            [self.REPO], "l1", queue1, "t",
                            candidate_pairs={(self.REPO, self.OTHER)}, recorded_only=recorded_only)
                self.assertEqual(ok2, set())
                self.assertNotIn(key, queue2)
                self.assertEqual(lines2, [])
                self.assertEqual(err.getvalue().count(f"{self.REPO}#{self.N} left-queue-for-l1"), 1)

    def test_a_failed_tick_still_carries_a_release_whose_entry_stands(self):
        """The fix (d) filter is the entry's absence only: a non-deferral
        item, and a deferral item whose entry stands, are carried."""
        self.record()
        key = (self.REPO, self.N)
        other = (self.REPO, self.OTHER)
        with patch("watch_lane_posts._issue_meta", return_value=("open", set(), None)), \
             patch("watch_lane_posts._fetch_all_comments", return_value=None), \
             contextlib.redirect_stderr(io.StringIO()):
            queue, lines, _ = watch_lane_posts.queue_cycle(
                [self.REPO], "l1", {key: self.MARKER, other: "handoff owes=review"}, "t",
                candidate_pairs={other})
        self.assertEqual(queue, {key: self.MARKER, other: "handoff owes=review"})
        self.assertEqual(lines, [])

    # preclose #1, #13: the store is Lane 1's only
    def test_lane_2_never_reads_the_deferral_store_as_candidates(self):
        self.record()
        with patch("watch_lane_posts._issue_meta", return_value=("open", set(), None)) as meta, \
             patch("watch_lane_posts._fetch_all_comments", return_value=self.thread(self.c(101, "go"))), \
             contextlib.redirect_stderr(io.StringIO()):
            _, lines, _ = watch_lane_posts.queue_cycle([self.REPO], "l2", {}, "t", candidate_pairs=set())
        self.assertEqual(lines, [])
        meta.assert_not_called()

    def test_lane_2_discover_queue_never_queues_a_deferral(self):
        self.record()
        queue, _ = self.discover(self.thread(self.c(101, "go")), lane="l2")
        self.assertEqual(queue, {})
        self.assertIsNotNone(self.entry())

    def test_lane_2_leaves_a_closed_issues_deferral_intact(self):
        self.record()
        queue, _ = self.discover(self.thread(self.c(101, "go")), meta=("closed", set(), None), lane="l2")
        self.assertEqual(queue, {})
        self.assertIsNotNone(self.entry())

    # AC8
    def test_an_owed_plan_review_wins_over_the_trigger(self):
        self.record()
        queue, _ = self.discover(self.thread(self.c(101, "go"), self.c(102, self.L2_PLAN)))
        self.assertEqual(queue, {self.N: "plan owes=plan-review"})

    # AC9
    def test_an_out_of_release_deferral_is_skipped(self):
        self.record()
        queue, _ = self.discover(self.thread(self.c(101, "go")), meta=("open", set(), "3.2"),
                                 active=frozenset({"3.3"}))
        self.assertEqual(queue, {})
        self.assertIn(f"skipped-out-of-release {self.REPO}#{self.N} milestone=3.2", self.stderr)
        self.assertIsNotNone(self.entry())

    def test_a_failed_thread_read_carries_the_item_forward(self):
        """Tick 1 queues the go; tick 2's thread read fails, so the item is
        carried, neither re-emitted nor retracted, and the entry stays."""
        self.record()
        err = io.StringIO()
        with patch("watch_lane_posts._issue_meta", return_value=("open", set(), None)), \
             contextlib.redirect_stderr(err):
            with patch("watch_lane_posts._fetch_all_comments", return_value=self.thread(self.c(101, "go"))):
                queue1, lines1, _ = watch_lane_posts.queue_cycle(
                    [self.REPO], "l1", {}, "t", candidate_pairs=set())
            with patch("watch_lane_posts._fetch_all_comments", return_value=None):
                queue2, lines2, ok2 = watch_lane_posts.queue_cycle(
                    [self.REPO], "l1", queue1, "t", candidate_pairs=set())
        self.assertEqual(lines1, [self.LINE])
        self.assertEqual(queue2, {(self.REPO, self.N): self.MARKER})
        self.assertEqual((lines2, ok2), ([], set()))
        self.assertNotIn("left-queue-for-l1", err.getvalue())
        self.assertIsNotNone(self.entry())

    # AC10
    def _cycle(self, comments, now_ts, session=SESSION):
        offers = watch_lane_posts.OfferState(self.dir / "offered.json", now=now_ts)
        with patch("watch_lane_posts._fetch_all_comments", return_value=comments), \
             patch("watch_lane_posts._issue_meta", return_value=("open", set(), None)), \
             contextlib.redirect_stderr(io.StringIO()):
            _, lines, _ = watch_lane_posts.queue_cycle(
                [self.REPO], "l1", {}, "t", candidate_pairs=set(), offers=offers,
                session=session, now_ts=now_ts)
        with contextlib.redirect_stdout(io.StringIO()):
            watch_lane_posts.deliver_queue_lines(lines, offers)
        return lines

    def test_the_same_trigger_is_not_reoffered_to_the_same_session(self):
        self.record()
        first = self.thread(self.c(101, "go"))
        self.assertEqual(self._cycle(first, self.T0), [self.LINE])
        later = first + [self.c(102, "## L2 Finding\n\nUnrelated.")]
        self.assertEqual(self._cycle(later, self.T0 + 1800), [])
        self.assertEqual(self._cycle(later, self.T0 + 1800, session=(9999, 1)), [self.LINE])


class DeferralTriggerPureTests(unittest.TestCase):
    """`_deferral_trigger` itself (harmonic-forge#1564)."""

    DEFERRAL = DeferralTriggerTests.DEFERRAL
    OP = "vitalharmony"

    def c(self, cid, body, login="vitalharmony"):
        return {"id": cid, "body": body, "user": {"login": login}}

    def test_the_last_anchor_is_used(self):
        comments = [self.c(1, self.DEFERRAL), self.c(2, "go"), self.c(3, self.DEFERRAL)]
        self.assertEqual(watch_lane_posts._deferral_trigger(comments, self.OP), ("cleared", None))

    def test_parent_epic_heading_is_no_anchor(self):
        comments = [self.c(1, "## R-0039 filing-bar exception: `parent-epic`\n\nx"), self.c(2, "go")]
        self.assertEqual(watch_lane_posts._deferral_trigger(comments, self.OP), ("no-anchor", None))

    def test_the_newest_release_is_named(self):
        comments = [self.c(1, self.DEFERRAL), self.c(2, "go"), self.c(3, "go E3!")]
        self.assertEqual(watch_lane_posts._deferral_trigger(comments, self.OP), ("queued", 3))

    def test_a_lazy_blockquote_continuation_is_no_release(self):
        """The first raw line is the `>` line, so the `go` after it is no
        release however it renders."""
        comments = [self.c(1, self.DEFERRAL), self.c(2, "> Waits on hrse#1810.\ngo")]
        self.assertEqual(watch_lane_posts._deferral_trigger(comments, self.OP), ("cleared", None))

    def test_a_go_after_an_html_comment_is_not_watched(self):
        """N1 (inverted): a `go` after an HTML comment is the accepted residual."""
        for body in ("<!-- note to self -->\ngo", "<!--\nhidden\n-->\n\ngo E3", "<!-- x --> go"):
            with self.subTest(body=body):
                comments = [self.c(1, self.DEFERRAL), self.c(2, body)]
                self.assertEqual(watch_lane_posts._deferral_trigger(comments, self.OP), ("cleared", None))

    def test_a_fenced_go_is_no_release(self):
        comments = [self.c(1, self.DEFERRAL), self.c(2, "```\ngo\n```")]
        self.assertEqual(watch_lane_posts._deferral_trigger(comments, self.OP), ("cleared", None))

    def test_the_release_grammar_is_one_constant(self):
        self.assertEqual(watch_lane_posts.RELEASE_RE.pattern, r"(?i)^go(\s+(?:[a-z]\d*|#?\d+))?[.!]?$")

    def test_the_heading_text_is_the_one_gh_issue_posts(self):
        import gh_issue  # noqa: PLC0415
        self.assertIs(gh_issue.deferral_store, deferral_store)
        self.assertTrue(watch_lane_posts._DEFERRAL_ANCHOR_RE.fullmatch(
            f"{deferral_store.DEFERRAL_HEADING} `deferred-design-record`"))


class PluginBelts(unittest.TestCase):
    """harmonic-forge#1746: the lane plugin's deadline-free belt."""

    CANON = {"1": [{"argv": [*watch_lane_posts._BELT_ARGV["1"], "--workspace", "vh"],
                    "lock": "belt-lane1-vh.lock", "workspace": "vh"},
                   {"argv": [*watch_lane_posts._BELT_ARGV["1"], "--workspace", "vh",
                             "--scope-repo", "o/a"],
                    "lock": "belt-lane1-vh~o__a.lock", "workspace": "vh", "repo": "o/a",
                    "workspace_lock": "belt-lane1-vh.lock"}]}

    def test_plugin_argv_drops_only_the_deadline(self):
        plugin = watch_lane_posts._build_plugin_belts(self.CANON)
        for canon, entry in zip(self.CANON["1"], plugin["1"]):
            self.assertNotIn("--deadline-seconds", entry["argv"])
            at = canon["argv"].index("--deadline-seconds")
            self.assertEqual(entry["argv"], canon["argv"][:at] + canon["argv"][at + 2:])
            self.assertEqual({k: v for k, v in entry.items() if k not in ("argv", "plugin")},
                             {k: v for k, v in canon.items() if k != "argv"})
            self.assertTrue(entry["plugin"])

    def test_matcher_accepts_a_plugin_argv_only_under_the_supervisor(self):
        """Point 6 (S3): a deadline-free argv runs only with BELT_PLUGIN_MONITOR=1."""
        plugin = watch_lane_posts._build_plugin_belts(self.CANON)
        parser = watch_lane_posts._build_parser()
        with patch.object(watch_lane_posts, "CANONICAL_BELTS", self.CANON), \
                patch.object(watch_lane_posts, "PLUGIN_BELTS", plugin):
            args = parser.parse_args(plugin["1"][1]["argv"])
            with patch.dict(os.environ, {"BELT_PLUGIN_MONITOR": "1"}):
                self.assertIs(watch_lane_posts._matching_canonical_entry(parser, args, "1"),
                              plugin["1"][1])
            for value in (None, "0", "true"):
                env = {k: v for k, v in os.environ.items() if k != "BELT_PLUGIN_MONITOR"}
                if value is not None:
                    env["BELT_PLUGIN_MONITOR"] = value
                with self.subTest(value=value), patch.dict(os.environ, env, clear=True):
                    self.assertIsNone(
                        watch_lane_posts._matching_canonical_entry(parser, args, "1"))
            # The harness argv is unaffected either way.
            canon_args = parser.parse_args(self.CANON["1"][0]["argv"])
            self.assertIs(watch_lane_posts._matching_canonical_entry(parser, canon_args, "1"),
                          self.CANON["1"][0])

    def test_a_moved_checkout_exits_75_and_never_execs(self):
        """Point 2: the per-poll HEAD check against BELT_CODE_HEAD."""
        parser = watch_lane_posts._build_parser()
        with patch.object(watch_lane_posts, "_check_git_staleness") as stale, \
                patch.object(watch_lane_posts, "_checkout_head", return_value="b" * 40), \
                patch.object(watch_lane_posts.os, "execv") as execv, \
                patch.object(watch_lane_posts.staleness_ff.os, "execv") as replay, \
                contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as caught:
            watch_lane_posts.pick_up_deployed_code(parser, "a" * 40, 1)
        self.assertEqual(caught.exception.code, 75)
        stale.assert_not_called()
        execv.assert_not_called()
        replay.assert_not_called()

    def test_an_unmoved_checkout_runs_on(self):
        parser = watch_lane_posts._build_parser()
        with patch.object(watch_lane_posts, "_check_git_staleness"), \
                patch.object(watch_lane_posts, "_checkout_head", return_value="a" * 40):
            for poll in range(1, 13):
                watch_lane_posts.pick_up_deployed_code(parser, "a" * 40, poll)

    def test_the_loop_runs_the_pickup_only_in_plugin_mode(self):
        """The poll loop in `_main` calls `pick_up_deployed_code` under the one
        plugin-mode predicate, with the baseline `_main` read before anything
        could refuse or fast-forward (points 2, 4 and 6)."""
        import ast
        import inspect
        tree = ast.parse(inspect.getsource(watch_lane_posts._main).lstrip())
        guarded = [node for node in ast.walk(tree)
                   if isinstance(node, ast.If)
                   and ast.unparse(node.test) == "staleness_ff.plugin_mode()"
                   and "pick_up_deployed_code(parser, code_head, polls_this_window)"
                   in ast.unparse(node)]
        self.assertEqual(len(guarded), 1)
        seeds = [ast.unparse(node) for node in ast.walk(tree)
                 if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "code_head"]
        self.assertEqual(seeds, ["code_head = code_baseline() if staleness_ff.plugin_mode() else None"])
        source = inspect.getsource(watch_lane_posts._main)
        self.assertLess(source.index("code_head = code_baseline()"),
                        source.index("_enforce_canonical_belt(parser, args)"))

    def test_the_belt_lock_is_released_by_an_exec(self):
        """A harness belt's fast-forward still re-execs (argv replay outside plugin
        mode): an inherited lock would leave the new image unable to take its own."""
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(watch_lane_posts, "BELT_LOCK_DIR", Path(tmp)):
            held = watch_lane_posts._acquire_belt_lock("belt-lane1-vh.lock")
            handles = held if isinstance(held, tuple) else (held,)
            self.assertTrue(handles)
            for handle in handles:
                self.assertFalse(os.get_inheritable(handle.fileno()))
                handle.close()

    def test_every_sixth_poll_runs_the_staleness_check(self):
        parser = watch_lane_posts._build_parser()
        with patch.object(watch_lane_posts, "_check_git_staleness") as stale, \
                patch.object(watch_lane_posts, "_checkout_head", return_value=None):
            for poll in range(1, 13):
                watch_lane_posts.pick_up_deployed_code(parser, "a" * 40, poll)
        self.assertEqual(stale.call_count, 2)

    def test_the_self_exec_and_its_callbacks_are_gone(self):
        """The reforge deletes `_reexec_belt` and the `reexec` parameters (03a34a01)."""
        import inspect
        self.assertFalse(hasattr(watch_lane_posts, "_reexec_belt"))
        self.assertNotIn("reexec", inspect.signature(watch_lane_posts._check_git_staleness).parameters)
        self.assertNotIn("reexec", inspect.signature(
            watch_lane_posts.staleness_ff.fast_forward_or_reason).parameters)
        self.assertNotIn("os.execv(", inspect.getsource(watch_lane_posts))


class PluginTableRefusal(unittest.TestCase):
    """harmonic-forge#1746 point 3 (N4): a plugin argv the loaded table refuses
    exits 75 only when the checkout moved since the supervisor's sample."""

    def _enforce(self, head, base):
        parser = watch_lane_posts._build_parser()
        args = parser.parse_args(["--interval", "301"])  # in no table
        env = {"LANE": "1", "BELT_PLUGIN_MONITOR": "1", "BELT_CODE_HEAD": base}
        with patch.dict(os.environ, env), \
                patch.object(watch_lane_posts, "_checkout_head", return_value=head), \
                contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as caught:
            watch_lane_posts._enforce_canonical_belt(parser, args)
        return caught.exception.code

    def test_a_refusal_after_a_deploy_restarts(self):
        self.assertEqual(self._enforce("b" * 40, "a" * 40), 75)

    def test_a_refusal_at_an_unchanged_head_is_exit_2(self):
        self.assertEqual(self._enforce("a" * 40, "a" * 40), 2)

    def test_outside_plugin_mode_a_refusal_is_exit_2(self):
        parser = watch_lane_posts._build_parser()
        args = parser.parse_args(["--interval", "301"])
        env = {k: v for k, v in os.environ.items() if k != "BELT_PLUGIN_MONITOR"}
        env.update(LANE="1", BELT_CODE_HEAD="a" * 40)
        with patch.dict(os.environ, env, clear=True), \
                patch.object(watch_lane_posts, "_checkout_head", return_value="b" * 40), \
                contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as caught:
            watch_lane_posts._enforce_canonical_belt(parser, args)
        self.assertEqual(caught.exception.code, 2)


class CodeBaseline(unittest.TestCase):
    """harmonic-forge#1746 point 4 (S2): the baseline is BELT_CODE_HEAD; a missing
    one is re-sampled with a stderr note and never disables the pickup."""

    def test_the_environment_value_is_the_baseline(self):
        with patch.dict(os.environ, {"BELT_CODE_HEAD": "a" * 40}), \
                patch.object(watch_lane_posts, "_checkout_head") as sample:
            self.assertEqual(watch_lane_posts.code_baseline(), "a" * 40)
        sample.assert_not_called()

    def test_a_missing_value_is_resampled_and_kept(self):
        env = {k: v for k, v in os.environ.items() if k != "BELT_CODE_HEAD"}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(watch_lane_posts, "_checkout_head", return_value="c" * 40), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(watch_lane_posts.code_baseline(), "c" * 40)
            self.assertEqual(os.environ.get("BELT_CODE_HEAD"), "c" * 40)
        self.assertIn("BELT_CODE_HEAD is not set; re-sampled", err.getvalue())

    def test_a_resampled_baseline_still_picks_up_a_deploy(self):
        env = {k: v for k, v in os.environ.items() if k != "BELT_CODE_HEAD"}
        parser = watch_lane_posts._build_parser()
        with patch.dict(os.environ, env, clear=True), \
                patch.object(watch_lane_posts, "_checkout_head",
                             side_effect=["c" * 40, "d" * 40]), \
                contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as caught:
            base = watch_lane_posts.code_baseline()
            watch_lane_posts.pick_up_deployed_code(parser, base, 1)
        self.assertEqual(caught.exception.code, 75)

    def test_a_missing_baseline_is_resampled_on_later_polls(self):
        """epoch-2 (cross-family): no BELT_CODE_HEAD and a failed startup
        re-sample left the pickup off for the process's life. A later poll's
        successful read becomes the baseline; the deploy after it exits 75."""
        env = {k: v for k, v in os.environ.items() if k != "BELT_CODE_HEAD"}
        parser = watch_lane_posts._build_parser()
        heads = [None, None, None, "b" * 40, "b" * 40, "c" * 40]
        with patch.dict(os.environ, env, clear=True), \
                patch.object(watch_lane_posts, "_check_git_staleness"), \
                patch.object(watch_lane_posts, "_checkout_head", side_effect=heads), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            base = watch_lane_posts.code_baseline()  # the failed startup re-sample
            self.assertIsNone(base)
            for poll in (1, 2, 3, 4):
                watch_lane_posts.pick_up_deployed_code(parser, base, poll)
            self.assertEqual(os.environ.get("BELT_CODE_HEAD"), "b" * 40)
            with self.assertRaises(SystemExit) as caught:
                watch_lane_posts.pick_up_deployed_code(parser, base, 5)
        self.assertEqual(caught.exception.code, 75)
        self.assertIn("baseline re-sampled at poll 3", err.getvalue())


class PluginFastForwardExits75(unittest.TestCase):
    """harmonic-forge#1746 point 2 (N3): under BELT_PLUGIN_MONITOR=1 a fast-forward
    exits 75 from `staleness_ff._reexec` itself, at the startup site and at the
    sixth-poll site alike, and never replays argv. Outside plugin mode it still
    re-execs (`GitStalenessTests` pins that)."""

    _run_git = GitStalenessTests._run_git
    _init_repos = GitStalenessTests._init_repos

    def _at(self, site):
        with tempfile.TemporaryDirectory() as tmp:
            local = self._init_repos(Path(tmp))
            old = self._run_git(["rev-parse", "HEAD"], cwd=local)
            fake_file = local / "tools" / "gh" / "watch_lane_posts.py"
            parser = argparse.ArgumentParser()
            with patch.object(watch_lane_posts, "__file__", str(fake_file)), \
                    patch.dict(os.environ, {"BELT_PLUGIN_MONITOR": "1", "BELT_CODE_HEAD": old}), \
                    patch("staleness_ff.os.execv") as execv, \
                    contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as caught:
                if site == "startup":
                    watch_lane_posts._check_git_staleness(parser)
                else:
                    watch_lane_posts.pick_up_deployed_code(
                        parser, old, watch_lane_posts.STALENESS_EVERY_POLLS)
            new = self._run_git(["rev-parse", "HEAD"], cwd=local)
        self.assertNotEqual(old, new)  # it did fast-forward
        execv.assert_not_called()
        return caught.exception.code

    def test_the_startup_site_exits_75(self):
        self.assertEqual(self._at("startup"), 75)

    def test_the_periodic_site_exits_75(self):
        self.assertEqual(self._at("periodic"), 75)


class SleepOrNudgeTests(unittest.TestCase):
    """harmonic-forge#1890: a same-machine post wakes the inter-poll sleep early.
    A post is a valid last_action file whose signature differs from the
    baseline the poll recorded at its start (sticky-wicket REFORGE,
    issuecomment-7656843613). A fake monotonic clock and sleeper (no real
    sleeping); `path_of` points into a temp directory, so no test reads the
    live afk state."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.now = 0.0
        self.slept: list[int] = []
        self.writes: list[tuple[float, str, str]] = []  # (clock time, digit, body)

    def clock(self):
        return self.now

    def sleeper(self, seconds):
        self.slept.append(seconds)
        start = self.now
        self.now += seconds
        for at, digit, body in sorted(self.writes):
            if start < at <= self.now:
                self._write(digit, body)

    def path_of(self, digit):
        return self.tmp / f"last_action-{digit}.json"

    def _write(self, digit, body='{"lane": "1", "at": 1}'):
        # Replace, so each write is a new inode as a fresh post would be.
        path = self.path_of(digit)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(body)
        os.replace(tmp, path)

    def baseline(self, digits=("1",)):
        return watch_lane_posts._nudge_signatures(list(digits), path_of=self.path_of)

    def run_sleep(self, seconds=300, digits=("1",), baseline=None, floor=30):
        baseline = self.baseline(digits) if baseline is None else baseline
        return watch_lane_posts._sleep_or_nudge(
            seconds, list(digits), baseline, self.now + floor,
            clock=self.clock, sleeper=self.sleeper, path_of=self.path_of)

    def test_an_action_after_the_floor_wakes_within_one_check(self):
        self.writes.append((61, "1", '{"at": 2}'))
        self.assertTrue(self.run_sleep())
        self.assertEqual(sum(self.slept), 65)

    def test_an_unchanged_file_never_wakes(self):
        self._write("1")
        self._write("2")
        self.assertFalse(self.run_sleep(digits=("1", "2")))
        self.assertEqual(sum(self.slept), 300)

    def test_a_post_during_the_poll_body_wakes_at_the_floor(self):
        """The baseline is taken at the poll's start, so a post that lands
        while the poll runs is a change the sleep sees."""
        baseline = self.baseline()
        self._write("1")
        self.assertTrue(self.run_sleep(baseline=baseline))
        self.assertEqual(sum(self.slept), 30)

    def test_no_afk_toggle_sleeps_once_for_the_full_time(self):
        with patch.object(watch_lane_posts, "_afk_toggle", None):
            self.assertEqual(watch_lane_posts._nudge_signatures(["1"]), {})
            got = watch_lane_posts._sleep_or_nudge(
                300, ["1"], {}, 30, clock=self.clock, sleeper=self.sleeper)
        self.assertFalse(got)
        self.assertEqual(self.slept, [300])

    def test_no_file_sleeps_the_full_time(self):
        self.assertFalse(self.run_sleep())
        self.assertEqual(sum(self.slept), 300)

    def test_a_burst_gives_one_early_poll_and_the_next_waits_for_the_floor(self):
        for k in range(10):
            self.writes.append((36 + k * 0.1, "1", '{"at": %d}' % k))
        self.assertTrue(self.run_sleep())
        self.assertEqual(sum(self.slept), 40)
        # The loop polls and records a new baseline: the burst is behind it.
        self.slept.clear()
        self.assertFalse(self.run_sleep())
        self.slept.clear()
        self.writes.append((self.now + 2, "1", '{"at": 99}'))
        self.assertTrue(self.run_sleep())
        self.assertEqual(sum(self.slept), 30)

    def test_an_action_before_the_floor_waits_until_the_floor(self):
        self.writes.append((3, "1", '{"at": 2}'))
        self.assertTrue(self.run_sleep())
        self.assertEqual(sum(self.slept), 30)

    def test_a_directory_in_place_of_the_file_never_wakes(self):
        baseline = self.baseline()
        self.path_of("1").mkdir()
        self.assertFalse(self.run_sleep(baseline=baseline))

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads a mode-000 file")
    def test_a_real_mode_000_file_never_wakes(self):
        baseline = self.baseline()
        self._write("1")
        path = self.path_of("1")
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        self.assertFalse(self.run_sleep(baseline=baseline))
        self.assertEqual(sum(self.slept), 300)

    def test_a_file_that_is_not_a_small_json_object_never_wakes(self):
        for body in ("not json", "[1]", "", "{}" + " " * 5000):
            with self.subTest(body=body[:12]):
                self.now = 0.0
                baseline = self.baseline()
                self._write("1", body)
                self.assertFalse(self.run_sleep(baseline=baseline))

    def test_a_fifo_never_blocks_and_never_wakes(self):
        """Preclose pass 2, P1: a named pipe with no writer must not block."""
        baseline = self.baseline()
        os.mkfifo(self.path_of("1"))
        got = []
        # A blocking open would hang here, so the case runs in a thread and a
        # hang fails the test instead of the suite (pitch change 2).
        worker = threading.Thread(target=lambda: got.append(self.run_sleep(baseline=baseline)),
                                  daemon=True)
        worker.start()
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive(), "the FIFO read blocked")
        self.assertEqual(got, [False])
        self.assertEqual(sum(self.slept), 300)

    def test_a_fifo_holding_a_json_object_never_wakes(self):
        """Only a regular file is a post: a pipe whose writer has sent a
        valid body is still no action."""
        baseline = self.baseline()
        path = self.path_of("1")
        os.mkfifo(path)
        keep = os.open(path, os.O_RDONLY | os.O_NONBLOCK)  # lets the writer open
        self.addCleanup(os.close, keep)
        writer = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, writer)
        os.write(writer, b'{"lane": "1", "at": 1}')
        self.assertFalse(self.run_sleep(baseline=baseline))

    @unittest.skipUnless(os.path.exists("/dev/zero"), "needs /dev/zero")
    def test_a_symlink_to_an_endless_device_never_wakes(self):
        baseline = self.baseline()
        os.symlink("/dev/zero", self.path_of("1"))
        self.assertFalse(self.run_sleep(baseline=baseline))

    def test_a_file_dated_in_the_future_is_still_one_unchanged_file(self):
        """No file time is compared with the clock: a future mtime on an
        unchanged file is no action."""
        self._write("1")
        future = time.time() + 10_000
        os.utime(self.path_of("1"), (future, future))
        self.assertFalse(self.run_sleep())

    def test_an_unreadable_path_never_wakes(self):
        def no_home(digit):
            raise RuntimeError("Could not determine home directory.")

        self.assertEqual(watch_lane_posts._nudge_signatures(["1"], path_of=no_home), {"1": None})
        got = watch_lane_posts._sleep_or_nudge(
            300, ["1"], {"1": None}, 30, clock=self.clock, sleeper=self.sleeper, path_of=no_home)
        self.assertFalse(got)

    def test_the_total_slept_never_exceeds_seconds(self):
        for seconds in (1, 4, 5, 7, 29, 31, 299, 300):
            with self.subTest(seconds=seconds):
                self.slept.clear()
                self.assertFalse(self.run_sleep(seconds=seconds))
                self.assertEqual(sum(self.slept), seconds)
                self.assertTrue(all(0 < s <= 5 for s in self.slept))


class NudgeMainLoopTests(unittest.TestCase):
    """harmonic-forge#1890 pitch change 1: `main()` records the baseline at the
    poll's start and sleeps through `_sleep_or_nudge`, so a post that lands
    during the poll wakes the sleep at the floor. Reuses the line-filter
    suite's `main()` harness; the sleep runs the real `_sleep_or_nudge` with
    a fake clock and sleeper, then stops the loop."""

    def setUp(self):
        import test_watch_lane_posts_line_filter as lf
        if watch_lane_posts._afk_toggle is None:
            self.skipTest("afk_toggle did not import")
        self.lf = lf
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        self.files = tmp
        self.woke = []

    def path_of(self, digit):
        return self.files / f"last_action-{digit}.json"

    def _spy(self, seconds, digits, baseline, floor_until, **kw):
        now = [watch_lane_posts._monotonic()]

        def sleeper(s):
            now[0] += s

        self.woke.append(watch_lane_posts._real_sleep_or_nudge(
            seconds, digits, baseline, floor_until,
            clock=lambda: now[0], sleeper=sleeper))
        raise self.lf.MainLoopWiring._Slept()

    def _plain_sleep(self, seconds):
        if seconds == 300:
            raise self.lf.MainLoopWiring._Slept()

    def _run(self, write_during_poll):
        def queue_effect(kw):
            if write_during_poll:
                for digit in "123":
                    self.path_of(digit).write_text('{"lane": "%s", "at": 1}' % digit)
            return {}, [], {self.lf.REPO}

        harness = self.lf.MainLoopWiring("run")
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        extra = (
            patch.object(watch_lane_posts._afk_toggle, "last_action_path", side_effect=self.path_of),
            patch.object(watch_lane_posts, "_real_sleep_or_nudge",
                         watch_lane_posts._sleep_or_nudge, create=True),
            patch.object(watch_lane_posts, "_sleep_or_nudge", side_effect=self._spy),
            # After the harness's own patch, so this one wins: one 300s sleep.
            patch.object(watch_lane_posts, "sleep_before_next_poll", return_value=300),
            # A plain 300s sleep in place of the nudge ends the loop too, so the
            # test fails on `woke` instead of looping (kill check R12).
            patch.object(watch_lane_posts.time, "sleep", side_effect=self._plain_sleep),
        )
        outcome, _out, err = harness._run(queue_effect=queue_effect, extra=extra)
        self.assertEqual(outcome, "kept-polling", err)

    def test_a_post_during_the_poll_wakes_the_sleep(self):
        self._run(write_during_poll=True)
        self.assertEqual(self.woke, [True])

    def test_no_post_sleeps_the_full_interval(self):
        self._run(write_during_poll=False)
        self.assertEqual(self.woke, [False])


if __name__ == "__main__":
    unittest.main()
