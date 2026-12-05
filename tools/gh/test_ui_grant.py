#!/usr/bin/env python3
"""harmonic-forge#1274 (reforge, comment 6699562919): the UI grant's glob
meaning, its pending store, `record` (plan grants on the issue, merge grants on
the one matching PR), and `l1_post.py`'s mandatory `**UI change:**`
declaration with its brand-path cross-check (AC3, AC6, AC7).

The store and GitHub are faked; nothing reaches ~/.claude/state/ui-grant/ or
the network.

Kill checks (each a single-line guard):
- `record` posting a merge grant with zero matching PRs (`if digest and
  digest.startswith(prefix):` -> `if True:`) fails
  `test_merge_record_refuses_zero_matching_prs`; with two
  (`if len(candidates) == 1:` -> `if candidates:`) fails
  `test_merge_record_refuses_two_matching_prs`;
- reading a user-token status as the digest (`if status.get("login") ==
  STATUS_CREATOR:` -> `if True:`) fails `test_a_user_token_status_is_not_read_as_the_digest`;
- `find_record` dropping its author test fails
  `test_only_the_approvers_exact_record_counts`;
- the title/branch disagreement guard (`if branch_match and int(branch_match.group(1)) != number:`)
  removed fails `test_a_pr_whose_title_and_branch_disagree_refuses`;
- `l1_post` accepting a handoff with no `**UI change:**` line (the `fail` on an
  empty value) fails `test_main_refuses_a_handoff_with_no_ui_change_line`
  (through `main()`), as does deleting `validate_ui_brand` from main()'s steps;
- the `none` cross-check removed (`if named:` -> `if False:`) fails
  `test_none_naming_a_brand_path_is_refused`;
- the plan-record test (`if ui_grant.find_record(thread, key, "plan") is None:`)
  removed fails `test_a_declared_change_needs_a_recorded_plan_grant`.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "hooks"))

import ui_grant as G  # noqa: E402

HRSE, FORGE, ISSUE, KEY = "vitalharmony/hrse", "vitalharmony/harmonic-forge", 2615, "H2615"
DIGEST = "ab" * 32
NOW = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
INFRA = "vitalharmony/cymagraph-infra"
PREFIXES = {HRSE: "H", FORGE: "F", INFRA: "I", "kenekted/kenekted-platform": "K"}


def _done(stdout: str = "", code: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, stdout, stderr)


def _lines(items) -> str:
    return "".join(json.dumps(i) + "\n" for i in items)


class FakeGitHub:
    """`gh api` for the record path: opt-in reads, open PRs, statuses, comments,
    and the post/refetch pair `imc_waiver.post_and_confirm` makes."""

    def __init__(self, prs=None, statuses=None, opted=(HRSE,), fail_refetch=False, contents_error=False,
                 target=None, target_error=None, fail_post=False):
        self.prs = prs or []  # [{number, title, ref, sha}] on hrse
        self.statuses = statuses or {}  # sha -> [{login, description}]
        self.opted, self.fail_refetch, self.contents_error = opted, fail_refetch, contents_error
        self.posts: list[tuple[str, str]] = []
        # harmonic-forge#1453: the plan grant's one issue read. `target` overrides
        # fields of an open issue the operator's account opened; `target_error`
        # is the stderr of a failed read.
        self.target, self.target_error, self.fail_post = target or {}, target_error, fail_post
        self.target_reads = 0

    def __call__(self, argv, **kw):
        path = next((a for a in argv[2:] if a.startswith("repos/")), "")
        # harmonic-forge#1356: record which calls carry the shim caller marker.
        self.calls = getattr(self, "calls", [])
        self.calls.append((path, (kw.get("env") or {}).get("GH_SHIM_CALLER")))
        if "--method" in argv:
            if self.fail_post:
                return _done("", 1, "gh: Server Error (HTTP 502)")
            body = Path(argv[argv.index("-F") + 1].split("@", 1)[1]).read_text()
            self.posts.append((path, body))
            return _done(f"https://github.com/{path.split('/issues/')[0][6:]}/issues/"
                         f"{path.split('/')[4]}#issuecomment-{len(self.posts)}")
        if "/issues/comments/" in path:
            return _done("" if self.fail_refetch else self.posts[-1][1])
        if "/contents/" in path:
            if self.contents_error:
                return _done("", 1, "gh: Server Error (HTTP 502)")
            repo = "/".join(path.split("/")[1:3])
            return _done("abc\n") if repo in self.opted else _done("", 1, "gh: Not Found (HTTP 404)")
        if "/pulls?" in path:
            return _done(_lines(self.prs) if path.startswith(f"repos/{HRSE}/") else "")
        if "/statuses?" in path:
            return _done(_lines(self.statuses.get(path.split("/")[4], [])))
        if path.endswith("/comments?per_page=100"):
            # The thread: the issue's UI-change comment, then every comment posted on it.
            on = path[:-len("?per_page=100")]
            posted = [{"login": "vitalharmony", "body": body, "html_url": f"posted-{n}"}
                      for n, (where, body) in enumerate(self.posts, 1) if where == on]
            return _done(_lines([{"login": "vitalharmony", "body": "**UI change:** the dark logo is "
                                  "replaced; the old mark goes away", "html_url": "u"}, *posted]))
        if re.fullmatch(r"repos/[^/]+/[^/]+/issues/\d+", path):
            self.target_reads += 1
            if self.target_error:
                return _done("", 1, self.target_error)
            repo = "/".join(path.split("/")[1:3])
            return _done(json.dumps({"state": "open", "login": "vitalharmony", "is_pr": False,
                                     "repository_url": f"https://api.github.com/repos/{repo}",
                                     **self.target}) + "\n")
        raise AssertionError(f"unexpected gh call {argv}")


def actions_status(digest: str = DIGEST, login: str = "github-actions[bot]") -> dict:
    return {"login": login, "description": f"needs operator line UI <KEY> {digest[:16]}: <reason>; "
                                           f"digest {digest}"}


class _Store(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # harmonic-forge#1680: every record test also isolates the owed-handoff
        # store and the session id, so no re-owe ever reaches the real
        # ~/.cache/harmonic-forge/handoff_owed/ of the session running the suite.
        # Sticky-wicket PATCH P4: the re-owe's owner is read from the session id
        # and its task list, so both are isolated too (a temp task store).
        self.tasks = Path(tmp.name) / "tasks"
        for patcher in (mock.patch.object(G, "UI_STATE_DIR", Path(tmp.name)),
                        mock.patch.object(G.handoff_owed, "OWED_DIR", Path(tmp.name) / "owed"),
                        mock.patch.object(G.tasklist_owed, "TASKS_DIR", self.tasks),
                        mock.patch.dict(os.environ, {"LANE": "1",
                                                     "CLAUDE_CODE_SESSION_ID": "sess-ui"})):
            patcher.start()
            self.addCleanup(patcher.stop)
        import batch_auth  # noqa: PLC0415
        prefixes = mock.patch.object(batch_auth, "REPO_PREFIXES", PREFIXES)
        prefixes.start()
        self.addCleanup(prefixes.stop)

    def pending(self, mode="merge", digest=DIGEST[:16], key=KEY, issue=ISSUE, now=NOW, repo=HRSE,
                session="s1"):
        return G.write_pending(key, repo, issue, mode, digest if mode == "merge" else None,
                               "logo restored", session, f"UI {key}: logo restored", now)

    def task(self, key=KEY, owner="lane1", status="in_progress", session="sess-ui"):
        """An entry in `session`'s task list for `key` (tasklist_hold's shape)."""
        base = self.tasks / session
        base.mkdir(parents=True, exist_ok=True)
        n = len(list(base.glob("*.json"))) + 1
        (base / f"{n}.json").write_text(json.dumps({
            "id": str(n), "subject": f"{key} logo", "status": status,
            "metadata": {"owner": owner}}))


class RecordPlan(_Store):
    """AC3: a plan grant's public record is posted on the issue and refetched."""

    def test_plan_record_posts_on_the_issue(self):
        self.pending("plan")
        gh = FakeGitHub()
        lines = G.record(KEY, now=NOW, runner=gh)
        self.assertEqual(len(gh.posts), 1)
        path, body = gh.posts[0]
        self.assertEqual(path, f"repos/{HRSE}/issues/{ISSUE}/comments")
        self.assertEqual(body.split("\n", 1)[0], "## UI plan grant — H2615")
        self.assertIn("**UI change:** the dark logo is replaced; the old mark goes away", body)
        grant = G.read_grant(KEY)
        self.assertIsNone(grant["plan"])
        self.assertEqual(grant["recorded"][0]["mode"], "plan")
        self.assertIn("recorded on vitalharmony/hrse#2615", lines[0])
        self.assertIsNotNone(G.find_record([{"login": "vitalharmony", "body": body}], KEY, "plan"))

    def test_a_failed_refetch_leaves_it_pending(self):
        """AC4 (harmonic-forge#1453): no exit; the entry stays retryable."""
        self.pending("plan")
        lines = G.record(KEY, now=NOW, runner=FakeGitHub(fail_refetch=True))
        self.assertIn("plan: pending, will post (the post failed", lines[0])
        self.assertEqual(G.read_grant(KEY)["plan"]["status"], "pending")

    def test_record_needs_lane_one(self):
        self.pending("plan")
        with mock.patch.dict(os.environ, {"LANE": "2"}), self.assertRaisesRegex(SystemExit, "LANE"):
            G.record(KEY, now=NOW, runner=FakeGitHub())

    def test_a_grant_typed_during_the_post_is_kept_not_wiped(self):
        """Pass-2 test-honesty 4 (sticky-wicket 6702216500): the operator types
        a new UI line while `record` is posting the older one. The newer grant
        survives as pending and the run refuses. Kill check: removing the
        replaced-during-the-post guard in `_finish` fails this."""
        self.pending("plan")
        gh = FakeGitHub()
        real = gh.__call__

        def typed_mid_post(argv, **kw):
            if "--method" in argv:
                self.pending("plan", now=NOW + timedelta(minutes=1))
            return real(argv, **kw)

        # harmonic-forge#1453 change 3c: no exit; the older grant's record is on
        # the thread, so it reports recorded, and the newer one stays pending.
        lines = G.record(KEY, now=NOW, runner=typed_mid_post)
        self.assertIn("plan: recorded on vitalharmony/hrse#2615", lines[0])
        grant = G.read_grant(KEY)
        self.assertEqual(grant["plan"]["status"], "pending")
        self.assertEqual(grant["plan"]["granted_at"], G.imc_waiver._iso(NOW + timedelta(minutes=1)))
        self.assertFalse(grant.get("recorded"))

    def test_a_plan_that_cannot_record_never_blocks_a_merge_record(self):
        """Pass-2 survivor 1, kept through harmonic-forge#1453 change 7: modes are
        independent. A plan whose issue reads 404 or fails stays pending, and the
        merge entry in the same `record` call is still recorded."""
        pr = {"number": 2620, "title": "Logo (hrse#2615)", "ref": "fix/2615-logo", "sha": "c" * 40}
        for error in ("gh: Not Found (HTTP 404)", "gh: Server Error (HTTP 502)"):
            with self.subTest(error=error):
                self.pending("plan")
                self.pending("merge")
                gh = FakeGitHub(prs=[pr], statuses={"c" * 40: [actions_status()]}, target_error=error)
                lines = G.record(KEY, now=NOW, runner=gh)
                self.assertIn("plan: pending, will post", lines[0])
                self.assertIn("merge: recorded on vitalharmony/hrse#2620", lines[1])
                self.assertEqual(G.read_grant(KEY)["plan"]["status"], "pending")

    def test_an_expired_merge_entry_still_drops(self):
        """harmonic-forge#1453 AC4: merge keeps its 7-day pending TTL."""
        self.pending("merge", now=NOW - timedelta(days=G.MERGE_TTL_DAYS + 1))
        lines = G.record(KEY, now=NOW, runner=FakeGitHub())
        self.assertIn("merge: DROPPED, expired", lines[0])
        self.assertIsNone(G.read_grant(KEY)["merge"])


class RecordPlanReOwes(_Store):
    """harmonic-forge#1680 AC5 (kill check 5): a recorded plan grant releases an
    open `awaiting-ui-grant` exception, so the handoff is owed again."""

    EXCEPTION = {"login": "vitalharmony", "html_url": "e",
                 "body": "## R-0039 filing-bar exception: `awaiting-ui-grant`\n\nx"}
    HANDOFF = {"login": "vitalharmony", "html_url": "h", "body": "## Handoff: H2615 — logo\n\nx"}

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patcher in (mock.patch.object(G.handoff_owed, "OWED_DIR", Path(tmp.name) / "owed"),
                        mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "sess-ui"})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_record(self, thread):
        self.pending("plan")
        gh = FakeGitHub()
        real = gh.__call__

        def runner(argv, **kw):
            path = next((a for a in argv[2:] if a.startswith("repos/")), "")
            if path.endswith("/comments?per_page=100"):
                return _done(_lines(thread))
            return real(argv, **kw)

        return G.record(KEY, now=NOW, runner=runner)

    def owed(self, session="sess-ui"):
        return [(e["repo"], e["issue"]) for e in G.handoff_owed.outstanding(session)]

    def test_an_open_exception_makes_the_handoff_owed_again(self):
        lines = self.run_record([self.EXCEPTION])
        self.assertEqual(self.owed(), [(HRSE, ISSUE)])
        self.assertIn(f"ui-grant: {KEY} plan: handoff owed again for {HRSE}#{ISSUE} "
                      "(awaiting-ui-grant released)", lines)

    def test_s1a_the_re_owe_record_carries_the_re_owe_route(self):
        """harmonic-forge#1680 pass-2 survivor 1 (D142): the record is tagged so
        harmonic-forge#1691's stale clear does not judge it by its lateness."""
        self.run_record([self.EXCEPTION])
        [entry] = G.handoff_owed.outstanding("sess-ui")
        self.assertEqual(entry["route"]["kind"], G.handoff_owed.REOWE_ROUTE)
        self.assertTrue(entry["route"]["grant"])

    def test_s1b_a_re_owe_on_an_old_issue_survives_the_stale_clear(self):
        """End to end: an issue filed a day before its grant is re-owed, and
        `clear --reason stale` on the open issue with no handoff refuses."""
        self.run_record([self.EXCEPTION])
        old_open = lambda repo, issue, timeout, **_kw: (  # noqa: E731
            {"state": "open", "created_at": "2020-01-01T00:00:00Z", "comments": []}, "")
        code, message = G.handoff_owed.clear(f"{HRSE}#{ISSUE}", "stale", read=old_open)
        self.assertEqual(code, 1, message)
        self.assertEqual(self.owed(), [(HRSE, ISSUE)])

    def thread_runner(self, thread):
        gh = FakeGitHub()
        real = gh.__call__

        def runner(argv, **kw):
            path = next((a for a in argv[2:] if a.startswith("repos/")), "")
            if path.endswith("/comments?per_page=100"):
                return _done(_lines(thread))
            return real(argv, **kw)

        runner.gh = gh
        return runner

    def sweep_as(self, session, runner, now=NOW):
        with mock.patch.object(G, "_refuses_real_store", return_value=False), \
                mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": session}):
            return G.sweep(now=now, runner=runner)

    def test_p4_a_non_owning_sweep_leaves_the_re_owe_pending(self):
        """Sticky-wicket PATCH P4: the grant was typed in session s1, and this
        session's task list holds nothing for the key. Its sweep records the
        grant (D22) but re-owes nothing into its own store. Kill check: `_owns`
        always true re-owes here, and this fails."""
        self.pending("plan", session="s1")
        lines = self.sweep_as("sess-ui", self.thread_runner([self.EXCEPTION]))
        self.assertEqual(self.owed(), [])
        self.assertEqual(G.read_grant(KEY)["recorded"][0]["reowe"], G.REOWE_PENDING)
        self.assertTrue(any(f"left pending: this session does not own {KEY}" in line
                            for line in "\n".join(lines).split("\n")), lines)
        self.assertFalse(any(G.REOWE_FAILED in line or line.startswith("operator-owed:")
                             for line in lines))

    def test_p4_t2_the_typing_session_re_owes_a_key_outside_its_checkout(self):
        """Pass-2 T2: one Lane 1 session owns H, I and O, and its checkout names
        one repo. The session the operator typed `UI I42:` into re-owes I42's
        handoff whatever its cwd (here the forge worktree)."""
        self.pending("plan", key="I42", issue=42, repo=INFRA, session="sess-ui")
        lines = self.sweep_as("sess-ui", self.thread_runner([self.EXCEPTION]))
        self.assertEqual(self.owed(), [(INFRA, 42)], lines)
        self.assertEqual(G.read_grant("I42")["recorded"][0]["reowe"], G.REOWE_DONE)

    def test_p4_an_open_lane1_task_entry_owns_the_re_owe(self):
        """The second owner source: this session's task list holds an open
        `lane1` entry for the key. Another owner, or a closed entry, does not."""
        for owner, status, owns in (("lane2", "pending", False), ("lane1", "completed", False),
                                    ("lane1", "in_progress", True)):
            with self.subTest(owner=owner, status=status):
                self.task(owner=owner, status=status)
                self.pending("plan", session="s1", now=NOW + timedelta(minutes=len(owner + status)))
                self.sweep_as("sess-ui", self.thread_runner([self.EXCEPTION]))
                self.assertEqual(bool(self.owed()), owns)

    def test_p4_the_owners_sweep_discharges_a_re_owe_another_session_left(self):
        """The forge session's sweep records an hrse grant typed in the hrse
        session (D22); the hrse session's next sweep re-owes it, posting nothing."""
        self.pending("plan", session="sess-ui")
        runner = self.thread_runner([self.EXCEPTION])
        self.sweep_as("sess-forge", runner)
        self.assertEqual((self.owed(), self.owed("sess-forge")), ([], []))
        lines = self.sweep_as("sess-ui", runner)
        self.assertEqual(self.owed(), [(HRSE, ISSUE)])
        self.assertIn(f"ui-grant: {KEY} plan: handoff owed again for {HRSE}#{ISSUE} "
                      "(awaiting-ui-grant released)", lines)
        self.assertEqual(G.read_grant(KEY)["recorded"][0]["reowe"], G.REOWE_DONE)
        self.assertEqual(len(runner.gh.posts), 1)

    def test_p5_an_unowned_re_owe_is_raised_once_across_sessions(self):
        """Sticky-wicket PATCH P5: no session owns the re-owe (its typing session
        was cleared). Inside the grace window nothing is raised; after it, one
        `operator-owed:` line naming `record --key`, once across both Lane 1
        sessions. Kill check: raising on every tick prints two lines and fails."""
        self.pending("plan", session="s-gone")
        runner = self.thread_runner([self.EXCEPTION])
        raised = []
        for session, hours in (("sess-ui", 0), ("sess-ui", 1), ("sess-ui", 3), ("sess-forge", 4),
                               ("sess-ui", 5)):
            lines = self.sweep_as(session, runner, now=NOW + timedelta(hours=hours))
            raised += [(hours, line) for line in lines if line.startswith("operator-owed:")]
        self.assertEqual([hours for hours, _ in raised], [3], raised)  # after the grace window
        raised = [line for _, line in raised]
        self.assertTrue(raised[0].startswith(f"operator-owed: ui-grant re-owe {KEY}:"), raised[0])
        self.assertIn(f"`python3 tools/gh/ui_grant.py record --key {KEY}`", raised[0])
        self.assertEqual(self.owed(), [])
        self.assertEqual(G.read_grant(KEY)["recorded"][0]["reowe"], G.REOWE_PENDING)

    def test_p5_an_unwritable_marker_repeats_the_line_with_a_diagnostic(self):
        self.pending("plan", session="s-gone")
        runner = self.thread_runner([self.EXCEPTION])
        self.sweep_as("sess-ui", runner)  # records it, inside the grace window
        with mock.patch.object(G.os, "open", side_effect=PermissionError("read-only")):
            lines = self.sweep_as("sess-ui", runner, now=NOW + timedelta(hours=3))
        self.assertTrue(any(line.startswith("operator-owed: ui-grant re-owe") for line in lines))
        self.assertTrue(any("raised state not recorded" in line for line in lines), lines)

    def test_no_exception_comment_re_owes_nothing(self):
        lines = self.run_record([])
        self.assertEqual(self.owed(), [])
        self.assertEqual(len(lines), 1)

    def test_a_handoff_newer_than_the_exception_re_owes_nothing(self):
        self.run_record([self.EXCEPTION, self.HANDOFF])
        self.assertEqual(self.owed(), [])

    def test_an_exception_newer_than_a_handoff_is_open(self):
        self.run_record([self.HANDOFF, self.EXCEPTION])
        self.assertEqual(self.owed(), [(HRSE, ISSUE)])

    def test_a_failed_re_owe_never_un_records_the_grant(self):
        with mock.patch.object(G.handoff_owed, "record", return_value=False):
            lines = self.run_record([self.EXCEPTION])
        self.assertTrue(any("NOT RE-OWED:" in line and f"record --key {KEY}" in line for line in lines))
        recorded = G.read_grant(KEY)["recorded"][0]
        self.assertEqual((recorded["mode"], recorded["reowe"]), ("plan", "pending"))

    def test_a_failed_re_owe_exits_non_zero_and_the_next_record_retries_it(self):
        """Preclose pass 1, survivor 1 (kill checks 7 and 8): the re-owe read
        fails after the grant is posted and the pending entry consumed. `main`
        exits 1 with a named line, and the next `record --key` re-owes the
        handoff without posting again; a third run has nothing left to do."""
        self.pending("plan")
        gh = FakeGitHub()
        real = gh.__call__
        state = {"fail": True}

        def runner(argv, **kw):
            path = next((a for a in argv[2:] if a.startswith("repos/")), "")
            if path.endswith("/comments?per_page=100"):
                if gh.posts and state["fail"]:  # the re-owe read, after the post
                    return _done("", 1, "gh: Server Error (HTTP 502)")
                return _done(_lines([self.EXCEPTION]))
            return real(argv, **kw)

        clock = mock.patch.object(G.imc_waiver, "_now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        out = io.StringIO()
        with mock.patch.object(G.subprocess, "run", runner), contextlib.redirect_stdout(out):
            first = G.main(["record", "--key", KEY])
        self.assertEqual(first, 1)
        self.assertIn(f"ui-grant: {KEY} plan: handoff for {HRSE}#{ISSUE} NOT RE-OWED:", out.getvalue())
        self.assertEqual(self.owed(), [])
        self.assertIsNone(G.read_grant(KEY)["plan"])

        state["fail"] = False
        out = io.StringIO()
        with mock.patch.object(G.subprocess, "run", runner), contextlib.redirect_stdout(out):
            second = G.main(["record", "--key", KEY])
        self.assertEqual(second, 0)
        self.assertIn("(awaiting-ui-grant released)", out.getvalue())
        self.assertEqual(self.owed(), [(HRSE, ISSUE)])
        self.assertEqual(len(gh.posts), 1)
        self.assertEqual(G.read_grant(KEY)["recorded"][0]["reowe"], "done")
        with mock.patch.object(G.subprocess, "run", runner), \
                self.assertRaisesRegex(SystemExit, "no pending UI grant"):
            G.record(KEY, now=NOW, runner=runner)


class RecordMerge(_Store):
    """Reforge step 5: a merge grant goes on the single open PR naming the key
    whose head digest starts with the typed prefix."""

    PR = {"number": 2620, "title": "Restore the logo (hrse#2615)", "ref": "fix/2615-logo", "sha": "c" * 40}

    def test_merge_record_posts_on_the_one_matching_pr(self):
        self.pending()
        other = {"number": 2621, "title": "Unrelated (hrse#2600)", "ref": "fix/2600-x", "sha": "d" * 40}
        gh = FakeGitHub(prs=[other, self.PR], statuses={"c" * 40: [actions_status()],
                                                        "d" * 40: [actions_status()]})
        lines = G.record(KEY, now=NOW, runner=gh)
        self.assertEqual([p for p, _ in gh.posts], [f"repos/{HRSE}/issues/2620/comments"])
        body = gh.posts[0][1]
        self.assertEqual(body.split("\n", 1)[0], "## UI grant — H2615")
        # The exact marker HRSE2's scripts/ui_approval.py reads; change both together.
        self.assertRegex(body, re.compile(
            r"(?m)^<!-- ui-grant key=H2615 mode=merge granted_at=\S* digest=" + DIGEST + r" -->$"))
        self.assertIn("recorded on vitalharmony/hrse#2620 for digest " + DIGEST, lines[0])
        self.assertEqual(G.read_grant(KEY)["recorded"][0]["head_sha"], "c" * 40)

    def test_f1356_only_the_pr_list_read_is_a_sanctioned_shim_caller(self):
        self.pending()
        gh = FakeGitHub(prs=[self.PR], statuses={"c" * 40: [actions_status()]})
        G.record(KEY, now=NOW, runner=gh)
        marked = [path for path, caller in gh.calls if caller]
        self.assertEqual(marked, [f"repos/{HRSE}/pulls?state=open&per_page=100"])
        self.assertTrue(all(caller in (None, "ui_grant") for _, caller in gh.calls))
        self.assertTrue(any("/statuses?" in p and c is None for p, c in gh.calls))
        self.assertTrue(any("/contents/" in p and c is None for p, c in gh.calls))

    def test_merge_record_refuses_zero_matching_prs(self):
        self.pending(digest="cd" * 8)
        gh = FakeGitHub(prs=[self.PR], statuses={"c" * 40: [actions_status()]})
        lines = G.record(KEY, now=NOW, runner=gh)
        self.assertIn("merge: REFUSED, nothing posted: no open PR names H2615", lines[0])
        self.assertIn("vitalharmony/hrse#2620", lines[0])
        self.assertEqual(gh.posts, [])
        self.assertEqual(G.read_grant(KEY)["merge"]["status"], "pending")

    def test_merge_record_refuses_two_matching_prs(self):
        self.pending()
        twin = {**self.PR, "number": 2622, "sha": "e" * 40}
        gh = FakeGitHub(prs=[self.PR, twin], statuses={"c" * 40: [actions_status()],
                                                       "e" * 40: [actions_status()]})
        lines = G.record(KEY, now=NOW, runner=gh)
        self.assertIn("REFUSED, nothing posted: 2 open PRs name H2615", lines[0])
        self.assertEqual(gh.posts, [])

    def test_a_pr_whose_title_and_branch_disagree_refuses(self):
        """Pass-2 survivor 12's guard, kept for the record's PR mapping."""
        self.pending()
        wrong = {**self.PR, "title": "Logo (hrse#2615)", "ref": "feat/2600-other"}
        gh = FakeGitHub(prs=[wrong], statuses={"c" * 40: [actions_status()]})
        lines = G.record(KEY, now=NOW, runner=gh)
        self.assertIn("REFUSED", lines[0])
        self.assertIn("names #2615 but its branch", lines[0])
        self.assertEqual(gh.posts, [])

    def test_a_forge_key_maps_by_title_across_repos(self):
        """F1274's own shape: an hrse PR on branch feat/1274-... titled
        `(harmonic-forge#1274)` is F1274's, never H1274's."""
        pr = {"number": 2630, "title": "UI approval (harmonic-forge#1274)", "ref": "feat/1274-ui",
              "sha": "c" * 40}
        self.pending(key="F1274", issue=1274, repo=FORGE)
        gh = FakeGitHub(prs=[pr], statuses={"c" * 40: [actions_status()]})
        self.assertIn("recorded on vitalharmony/hrse#2630", G.record("F1274", now=NOW, runner=gh)[0])
        self.pending(key="H1274", issue=1274)
        gh = FakeGitHub(prs=[pr], statuses={"c" * 40: [actions_status()]})
        self.assertIn("REFUSED", G.record("H1274", now=NOW, runner=gh)[0])

    def test_a_user_token_status_is_not_read_as_the_digest(self):
        self.pending()
        gh = FakeGitHub(prs=[self.PR], statuses={"c" * 40: [actions_status(login="vitalharmony")]})
        lines = G.record(KEY, now=NOW, runner=gh)
        self.assertIn("digest not reported", lines[0])
        self.assertEqual(gh.posts, [])

    def test_an_unreadable_opt_in_read_refuses(self):
        self.pending()
        lines = G.record(KEY, now=NOW, runner=FakeGitHub(prs=[self.PR], contents_error=True))
        self.assertIn("REFUSED", lines[0])
        self.assertIn("HTTP 502", lines[0])

    def test_cli_exit_code_follows_refusals(self):
        self.pending(digest="cd" * 8)
        with mock.patch.object(G.subprocess, "run", FakeGitHub(prs=[self.PR], statuses={
                "c" * 40: [actions_status()]})), mock.patch.object(G.imc_waiver, "_now", return_value=NOW):
            self.assertEqual(G.main(["record", "--key", KEY]), 1)
        self.assertEqual(G.main(["status", "--key", KEY]), 0)


class FindRecord(unittest.TestCase):
    def test_only_the_approvers_exact_record_counts(self):
        grant = {"key": KEY, "repo": HRSE, "issue": ISSUE,
                 "plan": {"reason": "r", "granted_at": "t", "session_id": "s", "digest": None}}
        body = G.comment_body(grant, "plan", "x")
        self.assertIsNotNone(G.find_record([{"login": "vitalharmony", "body": body}], KEY, "plan"))
        for comment in ({"login": "kytxii", "body": body},
                        {"login": "vitalharmony", "body": "> " + body},
                        {"login": "vitalharmony", "body": body.replace("mode=plan", "mode=merge")},
                        {"login": "vitalharmony", "body": body.replace("H2615", "H2614")}):
            with self.subTest(comment=comment["body"][:30]):
                self.assertIsNone(G.find_record([comment], KEY, "plan"))


class BrandHandoff(unittest.TestCase):
    """AC6/AC7 reforged: a mandatory `**UI change:**` declaration that fails
    closed; a declared change needs the recorded plan grant."""

    #: HRSE2's real `brand` list (frontend/ui-version.toml).
    BRAND = ["frontend/src/assets/**", "frontend/public/favicon.svg", "frontend/src/index.css",
             "frontend/src/token-pairings.toml", "frontend/src/components/ui/**",
             "extension/static/icons/**"]

    def body(self, row: str = "| frontend/src/pages/Home.tsx | 3 | Modify |",
             ui_change: str | None = "none") -> str:
        lead = f"**UI change:** {ui_change}\n" if ui_change is not None else ""
        return (f"## Handoff: hrse#2615\n\n**Scope:** logo\n**Next:** Lane 2\n{lead}\n"
                f"### Affected Files\n| File | Lines | Change |\n|---|---|---|\n{row}\n\n### Issue\nx\n")

    def check(self, body: str, comments=None, repo: str = HRSE):
        import l1_post  # noqa: PLC0415
        return l1_post.validate_ui_brand(body, repo, ISSUE, globs=self.BRAND,
                                         comments=[] if comments is None else comments)

    def refused(self, body: str, comments=None) -> str:
        with self.assertRaises(SystemExit) as caught:
            self.check(body, comments)
        return str(caught.exception)

    def test_a_handoff_with_no_ui_change_line_is_refused(self):
        self.assertIn("no filled `**UI change:**` lead line", self.refused(self.body(ui_change=None)))

    def test_placeholder_values_are_refused(self):
        for value in ("{what is replaced}", "<what is replaced, and what goes away>"):
            with self.subTest(value=value):
                self.assertIn("no filled", self.refused(self.body(ui_change=value)))

    def test_none_with_no_brand_path_passes(self):
        for value in ("none", "None.", "`none`", "**none**"):
            with self.subTest(value=value):
                self.assertIsNone(self.check(self.body(ui_change=value)))

    def test_the_template_lead_declares_none(self):
        template = (HERE.parents[1] / "templates" / "lane1-handoff.md").read_text()
        template = template[template.index("## Handoff:"):]  # a post starts at its heading
        import l1_post  # noqa: PLC0415
        match = G.UI_CHANGE_RE.search(l1_post.lead_region(template))
        self.assertIsNotNone(match)
        self.assertEqual(match.group("text").strip(), "none")

    def test_a_declared_change_needs_a_recorded_plan_grant(self):
        body = self.body("| frontend/src/assets/logo.svg | 1 | Replace |",
                         ui_change="the dark logo is replaced; the old mark goes away")
        self.assertIn("no recorded UI plan grant", self.refused(body, comments=[]))
        grant = {"key": KEY, "repo": HRSE, "issue": ISSUE,
                 "plan": {"reason": "r", "granted_at": "t", "session_id": "s", "digest": None}}
        record = G.comment_body(grant, "plan", "x")
        self.assertIn("no recorded UI plan grant",
                      self.refused(body, comments=[{"login": "kytxii", "body": record}]))
        self.assertIsNone(self.check(body, comments=[{"login": "vitalharmony", "body": record}]))

    def test_the_refusal_names_the_awaiting_ui_grant_discharge(self):
        """harmonic-forge#1680 AC6 (kill check 6)."""
        body = self.body("| frontend/src/assets/logo.svg | 1 | Replace |",
                         ui_change="the dark logo is replaced; the old mark goes away")
        message = self.refused(body, comments=[])
        self.assertIn(f"--repo {HRSE} --defer-existing {ISSUE} "
                      "--handoff-exception awaiting-ui-grant", message)
        # harmonic-forge#1680 (D60): the printed repair passes gh_issue's declaration check.
        import shlex  # noqa: PLC0415
        self.assertIn(shlex.quote("**UI change:** the dark logo is replaced; the old mark goes away"),
                      message)
        import gh_issue  # noqa: PLC0415
        self.assertIsNone(gh_issue.ui_change_refusal(
            "**UI change:** the dark logo is replaced; the old mark goes away"))

    def test_none_passes_on_the_declaration_alone(self):
        """The Affected Files scanner was deleted (sticky-wicket 6702216500,
        operator ruling 2026-11-07): `none` is not cross-checked against brand
        paths; the merge-time `ui-approval` status is the stop."""
        for row in ("| frontend/src/assets/cymagraph-small-dark.svg | 1-9 | Replace |",
                    "- frontend/src/index.css"):
            with self.subTest(row=row):
                self.assertIsNone(self.check(self.body(row)))

    def test_a_repo_outside_the_owner_is_unaffected(self):
        self.assertIsNone(self.check(self.body(ui_change=None), repo="kenekted/kenekted-platform"))


class SettlePlan(_Store):
    """harmonic-forge#1453: a pending plan entry has no expiry and is recorded,
    dropped or kept by one issue read (`read_target`, `settle_plan`)."""

    def test_t1_a_plan_typed_eight_days_ago_is_recorded(self):
        """AC2/AC4: no TTL on a plan grant. Kill check K1."""
        self.pending("plan", now=NOW - timedelta(days=8))
        self.assertIsNone(G.read_grant(KEY)["plan"]["expires_at"])
        gh = FakeGitHub()
        outcome, line = G.settle_plan(KEY, now=NOW, runner=gh)
        self.assertEqual(outcome, "recorded", line)
        self.assertEqual(len(gh.posts), 1)

    def test_t3_each_drop_verdict_drops_and_never_posts(self):
        """Kill checks K4 (PR) and K5 (author)."""
        cases = {
            "pr": ({"is_pr": True}, None, "the number is a PR"),
            "author": ({"login": "kytxii"}, None, "opened by 'kytxii'"),
            "closed": ({"state": "closed"}, None, "the issue is closed"),
            "transferred": ({"repository_url": "https://api.github.com/repos/vitalharmony/other"},
                            None, "now lives at"),
            "deleted": ({}, "gh: Gone (HTTP 410)", "HTTP 410"),
        }
        for name, (target, error, why) in cases.items():
            with self.subTest(case=name):
                self.pending("plan")
                gh = FakeGitHub(target=target, target_error=error)
                outcome, line = G.settle_plan(KEY, now=NOW, runner=gh)
                self.assertEqual(outcome, "dropped", line)
                self.assertIn(why, line)
                self.assertEqual(gh.posts, [])
                self.assertIsNone(G.read_grant(KEY)["plan"])

    def test_t3_a_404_keeps_the_entry_pending(self):
        """AC1: not filed yet. Kill check K6."""
        self.pending("plan")
        gh = FakeGitHub(target_error="gh: Not Found (HTTP 404)")
        outcome, line = G.settle_plan(KEY, now=NOW, runner=gh)
        self.assertEqual(outcome, "pending")
        self.assertIn("not filed yet", line)
        self.assertEqual(G.read_grant(KEY)["plan"]["status"], "pending")
        self.assertEqual(gh.posts, [])

    def test_t3_any_other_read_failure_keeps_and_reports(self):
        self.pending("plan")
        outcome, line = G.settle_plan(KEY, now=NOW, runner=FakeGitHub(target_error="gh: boom (HTTP 502)"))
        self.assertEqual(outcome, "pending")
        self.assertIn("HTTP 502", line)
        self.assertIsNotNone(G.read_grant(KEY)["plan"])

    def test_t4_a_failed_post_leaves_a_retryable_entry(self):
        """AC4."""
        self.pending("plan")
        outcome, _ = G.settle_plan(KEY, now=NOW, runner=FakeGitHub(fail_post=True))
        self.assertEqual(outcome, "pending")
        entry = G.read_grant(KEY)["plan"]
        self.assertEqual(entry["status"], "pending")
        self.assertNotIn("claimed_at", entry)
        outcome, _ = G.settle_plan(KEY, now=NOW, runner=FakeGitHub())
        self.assertEqual(outcome, "recorded")

    def test_t4_post_landed_refetch_failed_then_a_rerun_posts_nothing(self):
        """Change 3a: idempotent re-entry. Kill check K8."""
        self.pending("plan")
        gh = FakeGitHub(fail_refetch=True)
        self.assertEqual(G.settle_plan(KEY, now=NOW, runner=gh)[0], "pending")
        self.assertEqual(len(gh.posts), 1)
        gh.fail_refetch = False
        outcome, line = G.settle_plan(KEY, now=NOW, runner=gh)
        self.assertEqual(outcome, "recorded", line)
        self.assertEqual(len(gh.posts), 1)
        self.assertEqual(G.read_grant(KEY)["recorded"][0]["comment_url"], "posted-1")

    def test_t5_a_fresh_claim_by_another_pass_posts_nothing(self):
        """Change 3b. Kill check K9."""
        self.pending("plan")
        grant = G.read_grant(KEY)
        grant["plan"].update(status="posting", claimed_at=G.imc_waiver._iso(NOW - timedelta(seconds=30)))
        G.imc_waiver.write_json_atomic(G.grant_path(KEY), grant)
        gh = FakeGitHub()
        outcome, line = G.settle_plan(KEY, now=NOW, runner=gh)
        self.assertEqual(outcome, "pending")
        self.assertIn("claimed by another pass", line)
        self.assertEqual(gh.posts, [])

    def test_t5_a_stale_claim_is_taken_over(self):
        self.pending("plan")
        grant = G.read_grant(KEY)
        grant["plan"].update(status="posting", claimed_at=G.imc_waiver._iso(NOW - timedelta(hours=1)))
        G.imc_waiver.write_json_atomic(G.grant_path(KEY), grant)
        gh = FakeGitHub()
        self.assertEqual(G.settle_plan(KEY, now=NOW, runner=gh)[0], "recorded")
        self.assertEqual(len(gh.posts), 1)

    def test_t6_another_pass_finishing_first_is_recorded_not_an_exit(self):
        """Change 3c: `_finish` finds the entry gone. Kill check K10."""
        self.pending("plan")
        gh = FakeGitHub()
        real = gh.__call__

        def other_pass_finishes(argv, **kw):
            result = real(argv, **kw)
            if "--method" in argv:
                with G.grant_lock(KEY):
                    current = G.read_grant(KEY)
                    current["recorded"] = [{**current["plan"], "status": "recorded"}]
                    current["plan"] = None
                    G.imc_waiver.write_json_atomic(G.grant_path(KEY), current)
            return result

        outcome, line = G.settle_plan(KEY, now=NOW, runner=other_pass_finishes)
        self.assertEqual(outcome, "recorded", line)

    def test_t7_a_drop_keeps_a_newer_entry_written_during_the_read(self):
        """Change 4. Kill check K11."""
        self.pending("plan")
        gh = FakeGitHub(target={"state": "closed"})
        real = gh.__call__

        def typed_during_read(argv, **kw):
            if re.fullmatch(r"repos/[^/]+/[^/]+/issues/\d+", argv[2]):
                self.pending("plan", now=NOW + timedelta(minutes=1))
            return real(argv, **kw)

        outcome, _ = G.settle_plan(KEY, now=NOW, runner=typed_during_read)
        self.assertEqual(outcome, "pending")
        self.assertEqual(G.read_grant(KEY)["plan"]["granted_at"],
                         G.imc_waiver._iso(NOW + timedelta(minutes=1)))

    def test_t8_a_grant_file_naming_another_target_is_refused(self):
        """Change 5. Kill check K12."""
        self.pending("plan", issue=2999)
        gh = FakeGitHub()
        outcome, line = G.settle_plan(KEY, now=NOW, runner=gh)
        self.assertEqual(outcome, "refused")
        self.assertIn("names vitalharmony/hrse#2999", line)
        self.assertEqual((gh.posts, gh.target_reads), ([], 0))

    def test_t8_outside_lane_one_is_refused(self):
        self.pending("plan")
        with mock.patch.dict(os.environ, {"LANE": "2"}):
            outcome, _ = G.settle_plan(KEY, now=NOW, runner=FakeGitHub())
        self.assertEqual(outcome, "refused")

    def test_t12_status_says_no_expiry(self):
        """AC3."""
        self.pending("plan")
        self.assertIn("plan pending (no expiry), will post", G._status_line(KEY))

    def test_s5_a_retyped_grant_after_a_recorded_one_gets_its_own_record(self):
        """Preclose pass 1, S5: two grants' records on one thread. `_record_for`
        narrows to this entry's `granted_at`, so the earlier record never
        stands in for the retyped grant."""
        self.pending("plan", now=NOW - timedelta(days=1))
        gh = FakeGitHub()
        self.assertEqual(G.settle_plan(KEY, now=NOW, runner=gh)[0], "recorded")
        self.pending("plan", now=NOW)
        outcome, line = G.settle_plan(KEY, now=NOW, runner=gh)
        self.assertEqual(outcome, "recorded", line)
        self.assertEqual(len(gh.posts), 2)
        urls = [r["comment_url"] for r in G.read_grant(KEY)["recorded"]]
        self.assertEqual([u.rsplit("-", 1)[-1] for u in urls], ["1", "2"])

    def test_s5_record_for_picks_this_entrys_record_among_two(self):
        def record(granted_at, url):
            grant = {"key": KEY, "repo": HRSE, "issue": ISSUE, "plan": {
                "reason": "r", "granted_at": granted_at, "session_id": "s", "digest": None}}
            return {"login": "vitalharmony", "body": G.comment_body(grant, "plan", "x"), "html_url": url}

        thread = [record("2026-11-01T00:00:00Z", "old"), record("2026-11-05T00:00:00Z", "new")]
        self.assertEqual(G._record_for(thread, KEY, "2026-11-01T00:00:00Z")["html_url"], "old")
        self.assertEqual(G._record_for(thread, KEY, "2026-11-05T00:00:00Z")["html_url"], "new")
        self.assertIsNone(G._record_for(thread, KEY, "2026-11-06T00:00:00Z"))

    def test_drop_pending_never_removes_a_recorded_grant(self):
        self.pending("plan")
        G.settle_plan(KEY, now=NOW, runner=FakeGitHub())
        self.pending("merge")
        self.assertEqual(G.drop_pending(KEY, now=NOW), (["merge"], []))
        grant = G.read_grant(KEY)
        self.assertEqual((grant["plan"], grant["merge"], len(grant["recorded"])), (None, None, 1))


class DropPending(_Store):
    """Sticky-wicket PATCH P1–P3 (replacing preclose pass 1's S1 fix): `UI
    <KEY> drop` is one lock and no GitHub read. It deletes an entry no post was
    attempted for, marks one with `post_attempted_at` `dropped`, and the next
    settle reconciles a `dropped` entry against the thread without posting."""

    def no_network(self):
        """Every way ui_grant reaches GitHub raises (P2's kill check)."""
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        boom = AssertionError("drop made a GitHub call")
        stack.enter_context(mock.patch.object(G.subprocess, "run", side_effect=boom))
        stack.enter_context(mock.patch.object(G, "issue_comments", side_effect=boom))
        stack.enter_context(mock.patch.object(G, "read_target", side_effect=boom))
        return stack

    def failed_post_landed(self):
        """Pass-2 T3's shape: claim, POST lands, refetch fails, release. The
        entry is `pending` again, its record is on the thread."""
        self.pending("plan")
        gh = FakeGitHub(fail_refetch=True)
        self.assertEqual(G.settle_plan(KEY, now=NOW, runner=gh)[0], "pending")
        self.assertEqual(len(gh.posts), 1)
        gh.fail_refetch = False
        return gh

    def sweep(self, runner, now=NOW):
        with mock.patch.object(G, "_refuses_real_store", return_value=False):
            return G.sweep(now=now, runner=runner)

    def test_p1_a_claim_stamps_the_attempt_and_release_keeps_it(self):
        self.pending("plan")
        G.settle_plan(KEY, now=NOW, runner=FakeGitHub(fail_post=True))
        entry = G.read_grant(KEY)["plan"]
        self.assertEqual((entry["status"], entry["post_attempted_at"]),
                         ("pending", G.imc_waiver._iso(NOW)))
        self.assertNotIn("claimed_at", entry)

    def test_p2_t1_a_drop_makes_no_github_call(self):
        """Pass-2 T1: an unfiled number's grant (its thread reads 404). The drop
        reads nothing, so there is no 404 to misjudge; the entry is gone and a
        later filing at that number posts nothing."""
        self.pending("plan", key="H9999", issue=9999)
        self.pending("merge", key="H9999", issue=9999)
        with self.no_network():
            removed, notes = G.drop_pending("H9999", now=NOW)
        self.assertEqual(removed, ["plan", "merge"])
        self.assertEqual(notes, ["nothing was posted for H9999's plan grant"])
        gh = FakeGitHub()
        self.assertEqual(self.sweep(gh), [])
        self.assertEqual(gh.posts, [])
        self.assertEqual(G.read_grant("H9999")["plan"], None)

    def test_p2_a_drop_of_a_stamped_entry_also_makes_no_github_call(self):
        self.failed_post_landed()
        with self.no_network():
            G.drop_pending(KEY, now=NOW)
        self.assertEqual(G.read_grant(KEY)["plan"]["status"], G.STATUS_DROPPED)

    def test_p1_p2_t3_a_landed_post_is_marked_dropped_never_reported_removed(self):
        """Pass-2 T3: the other pass claimed, posted (landed), failed its
        refetch and released, all before the drop. The stamp survives the
        release, so the drop says the post may have landed. Kill check (P1):
        without the stamp this reports `removed` and fails."""
        self.failed_post_landed()
        removed, notes = G.drop_pending(KEY, now=NOW)
        self.assertEqual(removed, [])
        self.assertEqual(len(notes), 1)
        self.assertIn("marked dropped, not removed", notes[0])
        self.assertIn(f"may have landed on {HRSE}#{ISSUE}", notes[0])
        self.assertIn("a posted record stays recorded", notes[0])
        entry = G.read_grant(KEY)["plan"]
        self.assertEqual(entry["status"], G.STATUS_DROPPED)
        self.assertNotIn("claimed_at", entry)

    def test_p2_a_drop_mid_post_refuses_and_keeps_the_entry(self):
        self.pending("plan")
        grant = G.read_grant(KEY)
        grant["plan"].update(status="posting", claimed_at=G.imc_waiver._iso(NOW - timedelta(seconds=30)),
                             post_attempted_at=G.imc_waiver._iso(NOW - timedelta(seconds=30)))
        G.imc_waiver.write_json_atomic(G.grant_path(KEY), grant)
        with self.assertRaisesRegex(G.RecordRefused, "in flight"):
            G.drop_pending(KEY, now=NOW)
        self.assertEqual(G.read_grant(KEY)["plan"]["status"], "posting")

    def test_p2_a_stale_claim_is_marked_dropped(self):
        self.pending("plan")
        grant = G.read_grant(KEY)
        old = G.imc_waiver._iso(NOW - timedelta(hours=1))
        grant["plan"].update(status="posting", claimed_at=old, post_attempted_at=old)
        G.imc_waiver.write_json_atomic(G.grant_path(KEY), grant)
        self.assertEqual(G.drop_pending(KEY, now=NOW)[0], [])
        self.assertEqual(G.read_grant(KEY)["plan"]["status"], G.STATUS_DROPPED)

    def test_p3_a_drop_during_the_settles_read_is_never_posted(self):
        """The drop lands between the settle's thread read and its claim, on an
        entry whose earlier post failed (stamped). Kill check (P3): a `_claim`
        that ignores `dropped` posts it, and this fails."""
        self.pending("plan")
        G.settle_plan(KEY, now=NOW, runner=FakeGitHub(fail_post=True))
        gh = FakeGitHub()
        real = gh.__call__

        def dropped_during_read(argv, **kw):
            result = real(argv, **kw)
            if any(a.endswith("/comments?per_page=100") for a in argv):
                G.drop_pending(KEY, now=NOW)
            return result

        outcome, line = G.settle_plan(KEY, now=NOW, runner=dropped_during_read)
        self.assertEqual(outcome, "pending", line)
        self.assertIn("dropped by the operator during the read", line)
        self.assertEqual(gh.posts, [])
        self.assertEqual(G.read_grant(KEY)["plan"]["status"], G.STATUS_DROPPED)

    def test_p3_a_drop_with_no_stamp_during_the_read_posts_nothing(self):
        self.pending("plan")
        gh = FakeGitHub()
        real = gh.__call__

        def dropped_during_read(argv, **kw):
            result = real(argv, **kw)
            if any(a.endswith("/comments?per_page=100") for a in argv):
                self.assertEqual(G.drop_pending(KEY, now=NOW)[0], ["plan"])
            return result

        outcome, line = G.settle_plan(KEY, now=NOW, runner=dropped_during_read)
        self.assertEqual(outcome, "none", line)
        self.assertEqual(gh.posts, [])

    def test_p3_a_dropped_entry_whose_record_landed_stands_and_is_owed(self):
        """The sweep finds the dropped grant's record: it moves to `recorded`
        and the line is `operator-owed:`, never quiet housekeeping. It posts
        nothing more."""
        gh = self.failed_post_landed()
        G.drop_pending(KEY, now=NOW)
        lines = self.sweep(gh)
        self.assertEqual(len(gh.posts), 1)
        self.assertEqual(len(lines), 1, lines)
        first = lines[0].split("\n")[0]
        self.assertTrue(first.startswith(f"operator-owed: ui-grant {KEY} plan: the dropped grant had "
                                         "already posted at posted-1; it stands"), first)
        grant = G.read_grant(KEY)
        self.assertIsNone(grant["plan"])
        self.assertEqual([(r["comment_url"], r["reowe"]) for r in grant["recorded"]],
                         [("posted-1", G.REOWE_PENDING)])

    def test_p3_a_dropped_entry_with_no_record_is_deleted_quietly(self):
        self.pending("plan")
        G.settle_plan(KEY, now=NOW, runner=FakeGitHub(fail_post=True))  # stamped, never landed
        G.drop_pending(KEY, now=NOW)
        gh = FakeGitHub()
        self.assertEqual(self.sweep(gh), [])
        self.assertEqual(gh.posts, [])
        self.assertIsNone(G.read_grant(KEY)["plan"])
        self.assertFalse(G.read_grant(KEY)["recorded"])

    def test_p3_a_dropped_entry_on_a_gone_target_is_deleted(self):
        for target, error in (({"state": "closed"}, None), ({}, "gh: Not Found (HTTP 404)")):
            with self.subTest(error=error):
                self.pending("plan")
                G.settle_plan(KEY, now=NOW, runner=FakeGitHub(fail_post=True))
                G.drop_pending(KEY, now=NOW)
                outcome, line = G.settle_plan(KEY, now=NOW, runner=FakeGitHub(target=target,
                                                                               target_error=error))
                self.assertEqual(outcome, "cleared", line)
                self.assertIsNone(G.read_grant(KEY)["plan"])

    def test_p3_an_unreadable_thread_keeps_it_dropped_and_says_so(self):
        gh = self.failed_post_landed()
        G.drop_pending(KEY, now=NOW)
        real = gh.__call__

        def thread_fails(argv, **kw):
            if any(a.endswith("/comments?per_page=100") for a in argv):
                return _done("", 1, "gh: Server Error (HTTP 502)")
            return real(argv, **kw)

        lines = self.sweep(thread_fails)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("dropped, unconfirmed", lines[0])
        self.assertIn("HTTP 502", lines[0])
        self.assertEqual(G.read_grant(KEY)["plan"]["status"], G.STATUS_DROPPED)
        self.assertEqual(len(gh.posts), 1)

    def test_p3_status_names_a_dropped_entry(self):
        self.failed_post_landed()
        G.drop_pending(KEY, now=NOW)
        self.assertIn("plan dropped, a post attempted at", G._status_line(KEY))


class Sweep(_Store):
    """harmonic-forge#1453: Lane 1's belt tick settles pending plan entries."""

    def keys(self, count):
        for n in range(count):
            self.pending("plan", key=f"H{3000 + n}", issue=3000 + n, now=NOW - timedelta(minutes=count - n))

    def test_t9_cap_oldest_first_and_the_deferred_line(self):
        self.keys(G.SWEEP_CAP + 2)
        gh = FakeGitHub()
        with mock.patch.object(G, "_refuses_real_store", return_value=False):
            lines = G.sweep(now=NOW, runner=gh)
        self.assertEqual(len(gh.posts), G.SWEEP_CAP)
        self.assertIn("issues/3000/", gh.posts[0][0])
        self.assertEqual(lines[-1], "ui-grant: sweep: 2 pending plan entries deferred to the next "
                                    f"tick (cap {G.SWEEP_CAP})")
        self.assertIsNotNone(G.read_grant(f"H{3000 + G.SWEEP_CAP + 1}")["plan"])

    def test_t9_silent_when_idle_and_on_not_filed_yet(self):
        with mock.patch.object(G, "_refuses_real_store", return_value=False):
            self.assertEqual(G.sweep(now=NOW, runner=FakeGitHub()), [])
            self.keys(2)
            self.assertEqual(G.sweep(now=NOW, runner=FakeGitHub(
                target_error="gh: Not Found (HTTP 404)")), [])

    def test_t9_one_key_raising_does_not_stop_the_next(self):
        """Change 2. Kill check K13."""
        self.keys(2)
        real = G.settle_plan

        def first_raises(key, **kw):
            if key == "H3000":
                raise RuntimeError("boom")
            return real(key, **kw)

        gh = FakeGitHub()
        with mock.patch.object(G, "_refuses_real_store", return_value=False), \
                mock.patch.object(G, "settle_plan", first_raises):
            lines = G.sweep(now=NOW, runner=gh)
        self.assertIn("H3000 plan: pending, will post (settling failed: RuntimeError: boom)", lines[0])
        self.assertIn("H3001 plan: recorded", lines[1])

    def test_s2_never_settling_entries_rotate_so_a_newer_grant_is_recorded(self):
        """Preclose pass 1, S2: twelve entries whose issue read always fails
        cannot hold every slot; the newer grant on an open issue is recorded
        within two ticks."""
        self.keys(G.SWEEP_CAP + 2)
        self.pending("plan", key="H4000", issue=4000, now=NOW)
        gh = FakeGitHub()
        real = gh.__call__

        def old_ones_fail(argv, **kw):
            path = next((a for a in argv[2:] if a.startswith("repos/")), "")
            if re.fullmatch(r"repos/[^/]+/[^/]+/issues/3\d{3}", path):
                return _done("", 1, "gh: Server Error (HTTP 502)")
            return real(argv, **kw)

        with mock.patch.object(G, "_refuses_real_store", return_value=False):
            for tick in range(2):
                G.sweep(now=NOW + timedelta(minutes=30 * (tick + 1)), runner=old_ones_fail)
        self.assertEqual([p for p, _ in gh.posts], [f"repos/{HRSE}/issues/4000/comments"])
        self.assertIsNone(G.read_grant("H4000")["plan"])

    def test_s2_each_settle_stamps_its_attempt(self):
        self.pending("plan")
        G.settle_plan(KEY, now=NOW, runner=FakeGitHub(target_error="gh: Not Found (HTTP 404)"))
        self.assertEqual(G.read_grant(KEY)["plan"]["last_attempt_at"], G.imc_waiver._iso(NOW))

    def test_s6_a_failed_read_is_printed_not_silenced(self):
        """Preclose pass 1, S6: an owed failure reason (HTTP 502) is a line."""
        self.keys(1)
        with mock.patch.object(G, "_refuses_real_store", return_value=False):
            lines = G.sweep(now=NOW, runner=FakeGitHub(target_error="gh: Server Error (HTTP 502)"))
        self.assertEqual(len(lines), 1)
        self.assertIn("H3000 plan: pending, will post (the issue read failed: gh: Server Error "
                      "(HTTP 502))", lines[0])

    def test_t9_a_test_never_settles_the_real_store(self):
        self.keys(1)
        with mock.patch.object(G, "REAL_STATE_DIR", G.state_dir()):
            self.assertEqual(G.sweep(now=NOW, runner=FakeGitHub()), [])
        self.assertIsNotNone(G.read_grant("H3000")["plan"])

    def test_t9_outside_lane_one_does_nothing(self):
        self.keys(1)
        with mock.patch.dict(os.environ, {"LANE": "3"}), \
                mock.patch.object(G, "_refuses_real_store", return_value=False):
            self.assertEqual(G.sweep(now=NOW, runner=FakeGitHub()), [])


def _harness():
    import test_l1_post_dry_run as dry  # noqa: PLC0415
    return dry


class MainWiring(_harness().Harness):
    """Pass-2 survivor 11: the declaration is enforced through `l1_post.main()`,
    not only by calling `validate_ui_brand` directly."""

    QUIET = ("validate_handoff", "validate_plan_first_declared", "validate_plan_first_spec",
             "validate_board_fields_set", "validate_milestone_set",
             "validate_tooling_exception_labelled", "validate_pitch_inspected",
             "validate_te_lead_fields", "validate_lead")

    def run_handoff(self, text: str):
        dry = _harness()
        with contextlib.ExitStack() as stack:
            for name in self.QUIET:
                stack.enter_context(mock.patch.object(dry.L, name))
            stack.enter_context(mock.patch.object(dry.L, "issue_labels", return_value=set()))
            argv = ("--repo", dry.REPO, "--issue", dry.ISSUE, "--kind", "handoff", "--sha", dry.SHA_A,
                    "--branch", "main", "--file", self.body(text), "--plan-first", "false")
            return self.run_main(*argv, "--dry-run")

    def test_main_refuses_a_handoff_with_no_ui_change_line(self):
        code, _, _ = self.run_handoff("## Handoff: F1115\n\n**Scope:** x\n**Next:** Lane 2\n")
        self.assertIsNotNone(code)
        self.assertIn("no filled `**UI change:**` lead line", code)

    #: harmonic-forge#1453: a handoff declaring a UI change on F1115 (the harness's issue).
    DECLARED = ("## Handoff: F1115\n\n**Scope:** x\n**Next:** Lane 2\n"
                "**UI change:** the dark logo is replaced; the old mark goes away\n")

    def pending_world(self):
        """A temp grant store holding a plan entry for F1115 typed 8 days ago, LANE=1,
        and a fake GitHub behind every ui_grant read and post."""
        dry = _harness()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        stack.enter_context(mock.patch.object(G, "UI_STATE_DIR", Path(tmp.name)))
        stack.enter_context(mock.patch.object(G.handoff_owed, "OWED_DIR", Path(tmp.name) / "owed"))
        stack.enter_context(mock.patch.object(G.tasklist_owed, "TASKS_DIR", Path(tmp.name) / "tasks"))
        stack.enter_context(mock.patch.dict(os.environ, {"LANE": "1"}))
        G.write_pending("F1115", dry.REPO, int(dry.ISSUE), "plan", None, "logo", "s1",
                        "UI F1115: logo", NOW - timedelta(days=8))
        gh, real = FakeGitHub(), subprocess.run

        def only_gh(argv, *args, **kw):  # subprocess is one module: git keeps the real run
            return gh(argv, **kw) if argv[:2] == ["gh", "api"] else real(argv, *args, **kw)

        stack.enter_context(mock.patch.object(G.subprocess, "run", only_gh))
        return gh

    def run_declared(self, *extra):
        dry = _harness()
        with contextlib.ExitStack() as stack:
            for name in self.QUIET:
                stack.enter_context(mock.patch.object(dry.L, name))
            stack.enter_context(mock.patch.object(dry.L, "issue_labels", return_value=set()))
            argv = ("--repo", dry.REPO, "--issue", dry.ISSUE, "--kind", "handoff", "--sha", dry.SHA_A,
                    "--branch", "main", "--file", self.body(self.DECLARED), "--plan-first", "false")
            return self.run_main(*argv, *extra)

    def test_t2_a_dry_run_with_a_pending_plan_posts_nothing(self):
        """Change 1: the dry run passes on the read-only target check and writes
        nothing. Kill check K3."""
        gh = self.pending_world()
        code, out, err = self.run_declared("--dry-run")
        self.assertIsNone(code, err)
        self.assertIn("UI plan grant for F1115 is pending", out)
        self.assertEqual(gh.posts, [])
        self.assertEqual(G.read_grant("F1115")["plan"]["status"], "pending")

    def test_t1_t2_the_real_post_records_the_pending_plan_then_posts(self):
        """AC1/AC2/AC4: a plan typed 8 days before the handoff satisfies the
        check; the real post records it before posting. Kill checks K1, K2."""
        gh = self.pending_world()
        self.assertIsNone(self.run_declared("--dry-run")[0])
        self.assertEqual(gh.posts, [])
        code, _, err = self.run_declared()
        self.assertIsNone(code, err)
        self.assertEqual([p for p, _ in gh.posts], ["repos/vitalharmony/harmonic-forge/issues/1115/comments"])
        self.assertTrue(gh.posts[0][1].startswith("## UI plan grant — F1115"))
        self.posted.assert_called_once()
        self.assertIsNone(G.read_grant("F1115")["plan"])

    def test_the_real_post_refuses_when_the_record_does_not_land(self):
        gh = self.pending_world()
        self.assertIsNone(self.run_declared("--dry-run")[0])
        gh.fail_post = True
        code, _, _ = self.run_declared()
        self.assertIn("was not recorded, so the handoff is not posted", code)
        self.posted.assert_not_called()

    def test_s3_a_record_landed_by_another_pass_lets_the_handoff_post(self):
        """Preclose pass 1, S3: the other session's sweep records (or still holds
        the claim on) the grant while this handoff validates. settle_plan says
        `pending`, but the record is on the thread, so the handoff posts."""
        gh = self.pending_world()
        self.assertIsNone(self.run_declared("--dry-run")[0])
        real = G.settle_plan

        def other_pass_records(key, **kw):
            self.assertEqual(real(key, **kw)[0], "recorded")  # the other session's sweep
            return "pending", f"ui-grant: {key} plan: pending, will post (claimed by another pass)"

        with mock.patch.object(G, "settle_plan", other_pass_records):
            code, _, err = self.run_declared()
        self.assertIsNone(code, err)
        self.assertEqual(len(gh.posts), 1)
        self.posted.assert_called_once()

    def test_s3_refused_and_dropped_still_refuse_at_once(self):
        self.pending_world()
        for outcome in ("refused", "dropped"):
            with self.subTest(outcome=outcome):
                self.assertIsNone(self.run_declared("--dry-run")[0])
                with mock.patch.object(G, "settle_plan", return_value=(
                        outcome, f"ui-grant: F1115 plan: {outcome.upper()}")):
                    code, _, _ = self.run_declared()
                self.assertIn("was not recorded, so the handoff is not posted: "
                              f"ui-grant: F1115 plan: {outcome.upper()}", code)
                self.assertNotIn("refetch", code)  # refused on the outcome, not the refetch
        self.posted.assert_not_called()

    def test_s7_recorded_with_no_record_on_the_thread_refuses(self):
        """Preclose pass 1, S7: settle_plan reports `recorded` from local state
        alone (`by another pass`) but the thread has no record; the refetch
        guard refuses."""
        gh = self.pending_world()
        self.assertIsNone(self.run_declared("--dry-run")[0])
        line = "ui-grant: F1115 plan: recorded on vitalharmony/harmonic-forge#1115 by another pass"
        with mock.patch.object(G, "settle_plan", return_value=("recorded", line)):
            code, _, _ = self.run_declared()
        self.assertIsNotNone(code)
        self.assertIn("the refetch does not find it", code)
        self.assertEqual(gh.posts, [])
        self.posted.assert_not_called()

    def test_s8_the_dry_run_refuses_a_target_that_cannot_record(self):
        """Preclose pass 1, S8: the dry run's read-only target check refuses a
        closed issue, a PR, or an unfiled number, and drops nothing."""
        cases = (({"state": "closed"}, None, "the issue is closed"),
                 ({"is_pr": True}, None, "the number is a PR"),
                 ({}, "gh: Not Found (HTTP 404)", "not filed yet"))
        for target, error, why in cases:
            with self.subTest(why=why):
                gh = self.pending_world()
                gh.target, gh.target_error = target, error
                code, _, _ = self.run_declared("--dry-run")
                self.assertIsNotNone(code)
                self.assertIn("pending UI plan grant cannot be recorded", code)
                self.assertIn(why, code)
                self.assertEqual(gh.posts, [])
                self.assertEqual(G.read_grant("F1115")["plan"]["status"], "pending")

    def test_p3_a_dropped_plan_entry_authorizes_no_handoff(self):
        """Sticky-wicket PATCH P3: an entry the operator dropped (a post was
        attempted, unconfirmed) is not a pending grant: the handoff refuses as
        if none were typed, and nothing posts."""
        gh = self.pending_world()
        grant = G.read_grant("F1115")
        grant["plan"].update(status=G.STATUS_DROPPED, post_attempted_at=G.imc_waiver._iso(NOW))
        G.imc_waiver.write_json_atomic(G.grant_path("F1115"), grant)
        code, _, _ = self.run_declared("--dry-run")
        self.assertIsNotNone(code)
        self.assertIn("has no recorded UI plan grant", code)
        self.assertEqual(gh.posts, [])

    def test_main_accepts_the_same_handoff_declaring_none(self):
        code, _, err = self.run_handoff("## Handoff: F1115\n\n**Scope:** x\n**Next:** Lane 2\n"
                                        "**UI change:** none\n")
        self.assertIsNone(code, err)


if __name__ == "__main__":
    unittest.main()
