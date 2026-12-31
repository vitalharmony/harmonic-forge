#!/usr/bin/env python3
"""merge_record.py (harmonic-forge#1870): the `merge-record` status.

`gh` is a stand-in that answers by path. Git is real: a local bare origin holds
main and the PR heads, and the merge guard's own cache clone fetches from it.
Run: `python3 tools/gh/test_merge_record.py`.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import merge_record as m

REPO = "vitalharmony/harmonic-forge"
ACCOUNT = "vitalharmony"
ISSUE = 7
PR = 9
STAMP = "2026-12-27T10:00:00Z"
TOOLING = {"tooling-exception", "preclose-inspected"}
FORGED = "someone-else"


def git(cwd, *args) -> str:
    done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if done.returncode:
        raise AssertionError(f"git {args}: {done.stderr}")
    return done.stdout.strip()


def footer(body: str, fields: str) -> str:
    digest = hashlib.sha256(body.encode()).hexdigest()
    return f"{body}\n\n<!-- l1-post v1; {fields}; body-sha256={digest} -->\n"


def comment(number: int, body: str, login: str = ACCOUNT, updated: str = STAMP) -> dict:
    return {"id": number, "created_at": STAMP, "updated_at": updated, "body": body,
            "login": login, "html_url": f"https://example.test/{number}"}


def report(number: int, verdict: str, sha: str, login: str = ACCOUNT, poster: str = "LANE3", **kw) -> dict:
    body = f"## Lane 3 Gate Results — {verdict}\n\n**Verdict:** {verdict}\nHead-SHA: `{sha}`\n\nTCs ran."
    return comment(number, footer(body, f"kind=gate-result; posted-by={poster}; sha={sha}"), login, **kw)


def carry_forward(number: int, sha: str, from_sha: str, passed: int, login: str = ACCOUNT) -> dict:
    body = f"## Gate carry-forward — F{ISSUE}\n\n**Target:** {sha}"
    return comment(number, footer(body, f"kind=carry-forward; sha={sha}; from-sha={from_sha}; pass={passed}"),
                   login)


def record(number: int, *entries: dict, login: str = ACCOUNT, status: str = "complete") -> dict:
    receipt = {"repo": REPO, "issue": ISSUE, "status": status, "pass_history": list(entries)}
    return comment(number, m.preclose_record.render(REPO, ISSUE, receipt), login)


def merge_grant(number: int, key: str = f"F{ISSUE}", by: str = "batch", head: str = "any", hours: float = 6,
                login: str = ACCOUNT, **kw) -> dict:
    now = datetime.now(timezone.utc)
    return comment(number, m.merge_grant.grant_body(key, by, now.isoformat(), (now + timedelta(hours=hours)).isoformat(),
                                                    head), login, **kw)


def grant_ended(number: int, key: str = f"F{ISSUE}", by: str = "batch") -> dict:
    now = datetime.now(timezone.utc).isoformat()
    return comment(number, m.merge_grant.ended_body(key, by, now, now))


class GitHub:
    """`gh` for one repo. `down` holds the path parts whose reads fail. The issue
    holds a live merge grant unless a test takes it away."""

    def __init__(self):
        self.prs: dict[int, dict] = {}
        self.labels: set[str] = set()
        self.comments: list[dict] = []
        self.grants: list[dict] = [merge_grant(1000)]
        self.pr_comments: list[dict] = []
        self.statuses: dict[str, list[dict]] = {}
        self.writer = "github-actions[bot]"
        self.down: set[str] = set()
        self.calls: list[tuple] = []

    def open_pr(self, number: int, sha: str, *, branch: str = f"feat/{ISSUE}-thing", title: str = "A change",
                bot: bool = False, closing=(), files=("tools/x.py",), changed: int | None = None) -> None:
        self.prs[number] = {"sha": sha, "branch": branch, "title": title, "bot": bot, "closing": closing,
                            "files": [f if isinstance(f, dict) else {"filename": f, "previous_filename": None}
                                      for f in files], "changed": changed}

    def __call__(self, args, seconds: int = 0) -> subprocess.CompletedProcess:
        self.calls.append(tuple(args))
        line = " ".join(args)
        if any(part in line for part in self.down):
            return subprocess.CompletedProcess(args, 1, "", "down")
        return subprocess.CompletedProcess(args, 0, self.answer(tuple(args), line), "")

    def answer(self, args: tuple, line: str) -> str:
        def rows(items) -> str:
            return "\n".join(json.dumps(item) for item in items)

        if args[:2] == ("pr", "view"):
            pr = self.prs[int(args[2])]
            if "closingIssuesReferences" in line:
                closing = pr["closing"]
                return json.dumps({"headRefOid": pr["sha"],
                                   "changedFiles": len(pr["files"]) if pr["changed"] is None else pr["changed"],
                                   "closingIssuesReferences": closing if closing is None
                                   else [{"number": n} for n in closing]})
            if "headRefName" in line:
                return pr["branch"] + "\n"
            return json.dumps({"title": pr["title"],
                               "author": {"login": "app/dependabot" if pr["bot"] else ACCOUNT, "is_bot": pr["bot"]}})
        path = next(a for a in args if a.startswith("repos/")).split("?")[0].removeprefix(f"repos/{REPO}")
        if "POST" in args:
            fields = dict(a.split("=", 1) for a in args if "=" in a and not a.startswith("repos/"))
            self.statuses.setdefault(path.rsplit("/", 1)[1], []).insert(0, {**fields, "creator": self.writer})
            return "{}"
        if path == "":
            return "main\n"
        if path == "/pulls":
            return rows({"number": n, "sha": pr["sha"]} for n, pr in self.prs.items())
        if path.endswith("/files"):
            return rows(self.prs[int(path.split("/")[2])]["files"])
        if path.endswith("/statuses"):
            return rows(self.statuses.get(path.split("/")[2], []))
        if path == f"/issues/{ISSUE}/comments":
            return rows(self.comments + self.grants)
        if path.endswith("/comments") and int(path.split("/")[2]) in self.prs:
            return rows(self.pr_comments)
        if path == f"/issues/{ISSUE}":
            return json.dumps({"labels": [{"name": name} for name in sorted(self.labels)]})
        raise AssertionError(f"unexpected read: {line}")

    def posts(self) -> int:
        return sum("POST" in call for call in self.calls)


class Base(unittest.TestCase):
    """main: base, then one more commit. `head` branches from the base;
    `rebased` is the same change on main's tip; `extra` adds a commit to it."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
               "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        for role in ("AUTHOR", "COMMITTER"):
            env |= {f"GIT_{role}_NAME": "t", f"GIT_{role}_EMAIL": "t@example.com"}
        with mock.patch.dict(os.environ, env, clear=True):
            cls.origin = Path(tmp.name) / "origin.git"
            work = Path(tmp.name) / "work"
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(cls.origin)], check=True)
            # A SHA is fetched by name, as GitHub allows.
            git(cls.origin, "config", "uploadpack.allowAnySHA1InWant", "true")
            subprocess.run(["git", "clone", "-q", str(cls.origin), str(work)], check=True, capture_output=True)

            def commit(name: str, text: str) -> str:
                (work / name).write_text(text)
                git(work, "add", name)
                git(work, "commit", "-q", "-m", name)
                return git(work, "rev-parse", "HEAD")

            git(work, "checkout", "-q", "-b", "main")
            base = commit("a.txt", "a\n")
            git(work, "push", "-q", "origin", "main")
            git(work, "checkout", "-q", "--detach", base)
            cls.head = commit("b.txt", "b\n")
            git(work, "fetch", "-q", "origin")
            cls.entry = {"sha": cls.head, "epoch": 0, "surviving": 0,
                         "change_identity": m.preclose_passes.change_identity(work, cls.head)}
            git(work, "checkout", "-q", "main")
            commit("c.txt", "c\n")
            git(work, "push", "-q", "origin", "main")
            git(work, "checkout", "-q", "--detach", "main")
            cls.rebased = commit("b.txt", "b\n")
            cls.extra = commit("d.txt", "d\n")
            git(work, "push", "-q", "origin", *[f"{sha}:refs/keep/{sha}" for sha in
                                                (cls.head, cls.rebased, cls.extra)])

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.gh = GitHub()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "GITHUB_"))}
        for patcher in (
                mock.patch.dict(os.environ, {**env, "HOME": home.name, "GIT_CONFIG_GLOBAL": "/dev/null"}, clear=True),
                mock.patch.object(m, "run_gh", self.gh),
                mock.patch.object(m.guard, "_gh"), mock.patch.object(m.preclose_record, "RUNNER"),
                mock.patch.object(m.guard, "FETCH_BUDGET_SECONDS"),
                mock.patch.object(m.preclose_record, "_CACHE", {}),
                mock.patch.object(m.guard, "_cache_remote_url", return_value=str(self.origin))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def open_pr(self, sha: str | None = None, number: int = PR, **kw) -> None:
        sha = sha or self.head
        git(self.origin, "update-ref", f"refs/pull/{number}/head", sha)
        self.gh.open_pr(number, sha, **kw)

    def run_all(self, *args: str) -> int:
        m.preclose_record._CACHE.clear()  # each run is its own process
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            code = m.main(["--repo", REPO, *args])
        self.err = err.getvalue()
        return code

    def verdict(self, sha: str | None = None, **kw) -> tuple[str, str]:
        """Open the PR at `sha`, run, and return the status written on it."""
        self.open_pr(sha, **kw)
        self.assertEqual(self.run_all(), 0)
        newest = self.gh.statuses[sha or self.head][0]
        self.assertEqual(newest["context"], "merge-record")
        return newest["state"], newest["description"]

    def assertState(self, result: tuple[str, str], state: str, text: str) -> None:
        self.assertEqual(result[0], state, result[1])
        self.assertIn(text, result[1])


class WhichIssueTests(Base):
    def test_a_merge_that_closes_an_issue_fails(self):
        self.gh.labels, self.gh.comments = TOOLING, [record(1, self.entry)]
        self.assertState(self.verdict(closing=(12, 13)), "failure", "would close #12, #13")

    def test_a_closing_word_in_the_text_is_not_read(self):
        """GitHub's own list decides, so "This fixed #12 in an earlier release" passes."""
        self.gh.labels, self.gh.comments = TOOLING, [record(1, self.entry)]
        self.assertState(self.verdict(title="This fixed #12 in an earlier release"), "success", "covers this head")
        self.assertFalse([c for c in self.gh.calls if c[:2] == ("pr", "view") and "body" in " ".join(c)])

    def test_a_missing_closing_list_is_a_failed_read(self):
        self.gh.labels, self.gh.comments = TOOLING, [record(1, self.entry)]
        self.assertState(self.verdict(closing=None), "failure", "could not read the issues this PR will close")

    def test_a_bot_pr_needs_no_review_record(self):
        self.gh.pr_comments = [merge_grant(1, f"F{PR}")]
        self.assertState(self.verdict(branch="dependabot/pip/x", bot=True), "success", "bot")

    def test_a_pr_that_names_no_issue_fails(self):
        self.assertState(self.verdict(branch="topic", title="No issue"), "failure", "(harmonic-forge#<N>)")

    def test_an_issue_that_could_not_be_read_fails(self):
        """`merge_issues` answers None, which the local hook reads as allow."""
        self.gh.down = {"headRefName"}
        self.assertState(self.verdict(), "failure", "could not read which issue")


class ToolingIssueTests(Base):
    def setUp(self):
        super().setUp()
        self.gh.labels, self.gh.comments = set(TOOLING), [record(1, self.entry)]

    def test_the_reviewed_head_passes(self):
        self.assertState(self.verdict(), "success", "#7's preclose record covers this head")

    def test_a_clean_rebase_of_the_reviewed_head_passes(self):
        self.assertState(self.verdict(self.rebased), "success", "covers this head")

    def test_one_commit_past_the_reviewed_head_fails(self):
        self.assertState(self.verdict(self.extra), "failure", "does not cover this head")

    def test_no_label_is_pending(self):
        self.gh.labels = {"tooling-exception"}
        self.assertState(self.verdict(), "pending", "no preclose-inspected label")

    def test_no_record_is_pending(self):
        self.gh.comments = []
        self.assertState(self.verdict(), "pending", "no completed preclose record")

    def test_a_planned_pass_alone_is_pending(self):
        self.gh.comments = [record(1, status="planned")]
        self.assertState(self.verdict(), "pending", "no completed preclose record")

    def test_blocking_findings_fail_the_head_they_cover(self):
        self.gh.comments = [record(1, {**self.entry, "surviving": 1, "hostile_blocking": ["tools/x.py:1"]})]
        self.assertState(self.verdict(), "failure", "blocking findings")

    def test_another_accounts_record_counts_for_nothing(self):
        self.gh.comments = [record(1, self.entry, login=FORGED)]
        self.assertState(self.verdict(), "pending", "no completed preclose record")

    def test_a_record_that_does_not_parse_fails(self):
        self.gh.comments.append(comment(2, m.preclose_record.heading(REPO, ISSUE) + "\n\nbroken"))
        self.assertState(self.verdict(), "failure", "preclose record")

    def test_a_failed_fetch_is_a_failed_read(self):
        self.open_pr()
        git(self.origin, "update-ref", "-d", f"refs/pull/{PR}/head")
        self.assertEqual(self.run_all(), 0)
        self.assertEqual(self.gh.statuses[self.head][0]["description"], "could not read the PR's commits")

    def test_release_documents_alone_still_need_the_record(self):
        self.gh.comments = []
        self.assertState(self.verdict(files=("README.md",)), "pending", "no completed preclose record")


class GatedIssueTests(Base):
    def test_a_pass_for_this_head_passes(self):
        self.gh.comments = [report(1, "PASS", self.head)]
        self.assertState(self.verdict(), "success", "Lane 3 PASS covers this head")

    def test_no_report_is_pending(self):
        self.assertState(self.verdict(), "pending", "no Lane 3 PASS for this head")

    def test_a_pass_for_another_head_is_pending(self):
        self.gh.comments = [report(1, "PASS", self.head)]
        self.assertState(self.verdict(self.rebased), "pending", "no Lane 3 PASS for this head")

    def test_a_newest_report_that_is_not_a_pass_fails(self):
        for verdict in ("FAIL", "BLOCKED"):
            with self.subTest(verdict=verdict):
                self.gh.comments = [report(1, "PASS", self.head), report(2, verdict, self.head)]
                self.assertState(self.verdict(), "failure", f"report is {verdict}")

    def test_an_edited_pass_fails(self):
        self.gh.comments = [report(1, "PASS", self.head, updated="2026-12-27T11:00:00Z")]
        self.assertState(self.verdict(), "failure", "edited")

    def test_a_pass_another_lane_posted_fails(self):
        self.gh.comments = [report(1, "PASS", self.head, poster="LANE1")]
        self.assertState(self.verdict(), "failure", "not posted by Lane 3")

    def test_another_accounts_reports_change_nothing(self):
        self.gh.comments = [report(1, "PASS", self.head, login=FORGED)]
        self.assertState(self.verdict(), "pending", "no Lane 3 PASS")
        self.gh.comments = [report(1, "PASS", self.head), report(2, "FAIL", self.head, login=FORGED)]
        self.assertState(self.verdict(), "success", "covers this head")

    def test_a_carry_forward_brings_the_pass_to_a_clean_rebase(self):
        self.gh.comments = [report(1, "PASS", self.head), carry_forward(2, self.rebased, self.head, 1)]
        self.assertState(self.verdict(self.rebased), "success", "carried forward")

    def test_a_carry_forward_to_a_changed_head_fails(self):
        self.gh.comments = [report(1, "PASS", self.head), carry_forward(2, self.extra, self.head, 1)]
        self.assertState(self.verdict(self.extra), "failure", "not the gated change")

    def test_a_carry_forward_of_an_older_pass_fails(self):
        self.gh.comments = [report(1, "PASS", self.head), report(2, "PASS", self.extra),
                            carry_forward(3, self.rebased, self.head, 1)]
        self.assertState(self.verdict(self.rebased), "failure", "newer gate report")

    def test_another_accounts_carry_forward_counts_for_nothing(self):
        self.gh.comments = [report(1, "PASS", self.head), carry_forward(2, self.rebased, self.head, 1, login=FORGED)]
        self.assertState(self.verdict(self.rebased), "pending", "no Lane 3 PASS")

    def test_release_documents_alone_need_no_report(self):
        files = ("README.md", "docs/ROADMAP.md", "docs/ide.md", "release-notes/v0.5.0.md")
        self.assertState(self.verdict(files=files), "success", "release documents only")

    def test_the_release_documents_are_the_release_approvals_own(self):
        """A file added to the approval cannot be freed of its report here unseen, or the reverse."""
        approval = m.merge_grant.release_grant
        self.assertEqual((*m.RELEASE_DOCS, approval.PAGE), approval.DOCS)

    def test_any_other_file_needs_a_report(self):
        for other in ("mise.toml", "docs/README.md", "tools/release-notes/x.py",
                      {"filename": "release-notes/x.md", "previous_filename": "tools/x.py"}):
            with self.subTest(other=other):
                self.assertState(self.verdict(files=("README.md", other)), "pending", "no Lane 3 PASS")

    PAGE = "infographic/machine.html"
    RELEASE_FILES = ("release-notes/v0.5.0.md", "README.md", "docs/ROADMAP.md", "docs/ide.md", PAGE)

    def release(self, number: int = 1, **kw) -> dict:
        return merge_grant(number, **{"key": f"F{PR}", "by": "release-0.5", "head": self.head, **kw})

    def test_the_page_is_a_release_document_under_the_releases_own_grant(self):
        """harmonic-forge#2327, with a BATCH grant beside it or none."""
        for batch in ([], [merge_grant(2, f"F{PR}")]):
            with self.subTest(batch=bool(batch)):
                self.gh.grants, self.gh.pr_comments = [], [self.release(), *batch]
                self.assertState(self.verdict(files=self.RELEASE_FILES), "success", "release documents only")

    def test_the_page_needs_a_report_on_any_other_pr(self):
        issue, pr = merge_grant(1000), merge_grant(1, f"F{PR}")
        for grants, pr_comments in (([], []), ([issue], []), ([], [pr]), ([issue], [pr])):
            for files in ((self.PAGE,), (self.PAGE, "README.md")):
                with self.subTest(issue=bool(grants), pr=bool(pr_comments), files=files):
                    self.gh.grants, self.gh.pr_comments = grants, pr_comments
                    self.assertState(self.verdict(files=files), "pending", "no Lane 3 PASS")

    def test_a_release_grant_that_does_not_count_leaves_the_page_its_report(self):
        broken = comment(2, m.merge_grant.heading(f"F{PR}") + "\n\nno marker")
        for name, on_pr in (("another head", [self.release(head=self.rebased)]),
                            ("expired", [self.release(hours=-1)]),
                            ("edited", [self.release(updated="2026-12-27T11:00:00Z")]),
                            ("ended", [self.release(), grant_ended(2, f"F{PR}", "release-0.5")]),
                            ("another account's", [self.release(login=FORGED)]),
                            ("a newer unreadable record", [self.release(), broken])):
            with self.subTest(name):
                self.gh.pr_comments = on_pr
                self.assertState(self.verdict(files=(self.PAGE,)), "pending", "no Lane 3 PASS")
        for key in (f"F{ISSUE}", f"F{PR}"):
            with self.subTest("on the issue", key=key):
                self.gh.pr_comments = []
                self.gh.grants = [merge_grant(1000), self.release(1001, key=key)]
                self.assertState(self.verdict(files=(self.PAGE,)), "pending", "no Lane 3 PASS")

    def test_a_release_grant_frees_the_page_and_nothing_else(self):
        self.gh.pr_comments = [self.release()]
        for files in ((self.PAGE, "tools/x.py"), (self.PAGE, "infographic/index.html"),
                      ({"filename": self.PAGE, "previous_filename": "infographic/index.html"},)):
            with self.subTest(files=files):
                self.assertState(self.verdict(files=files), "pending", "no Lane 3 PASS")

    def test_a_part_of_the_file_list_is_a_failed_read(self):
        self.assertState(self.verdict(files=("README.md",), changed=2), "failure", "the PR's files (1 of 2)")


class MergeGrantTests(Base):
    """harmonic-forge#2242: a PR that passes its review still needs a live grant on record."""

    def setUp(self):
        super().setUp()
        self.gh.labels, self.gh.comments = set(TOOLING), [record(1, self.entry)]

    def pending(self, text: str, **kw) -> None:
        self.assertState(self.verdict(**kw), "pending", "no live merge grant: BATCH F7" + text)

    def test_no_grant_is_pending(self):
        self.gh.grants = []
        self.assertEqual(self.verdict(), ("pending", "no live merge grant: BATCH F7"))

    def test_a_lane_3_pass_needs_one_too(self):
        self.gh.labels, self.gh.comments, self.gh.grants = set(), [report(1, "PASS", self.head)], []
        self.pending("")

    def test_release_documents_need_one_too(self):
        self.gh.labels, self.gh.comments, self.gh.grants = set(), [], []
        self.pending("", files=("README.md",))

    def test_the_success_text_says_when_the_grant_ends(self):
        self.assertRegex(self.verdict()[1], r"covers this head; merge grant until .*Z\)$")

    def test_another_accounts_grant_counts_for_nothing(self):
        self.gh.grants = [merge_grant(1000, login=FORGED)]
        self.gh.pr_comments = [merge_grant(1001, f"F{PR}", login=FORGED)]
        self.assertEqual(self.verdict(), ("pending", "no live merge grant: BATCH F7"))

    def test_another_accounts_record_ends_nothing(self):
        self.gh.grants.append({**grant_ended(1001), "login": FORGED})
        self.assertState(self.verdict(), "success", "merge grant until")

    def test_an_expired_grant_is_pending(self):
        self.gh.grants = [merge_grant(1000, hours=-1)]
        self.pending(" (the batch grant expired at")

    def test_a_live_grant_then_an_expired_one_is_pending(self):
        self.gh.grants.append(merge_grant(1001, hours=-1))
        self.pending(" (the batch grant expired at")

    def test_an_edited_grant_is_pending(self):
        self.gh.grants = [merge_grant(1000, updated="2026-12-27T11:00:00Z")]
        self.pending(" (the batch grant's record was edited)")

    def test_an_ended_grant_is_pending(self):
        self.gh.grants.append(grant_ended(1001))
        self.pending(" (the batch grant ended at")

    def test_a_batch_grant_covers_a_later_head(self):
        self.assertState(self.verdict(self.rebased), "success", "merge grant until")

    def test_a_release_grant_on_the_pr_covers_its_own_head_only(self):
        self.gh.grants = []
        self.gh.pr_comments = [merge_grant(1, f"F{PR}", "release-0.5", self.head)]
        self.assertState(self.verdict(), "success", "merge grant until")
        self.pending(f" (the release-0.5 grant is for head {self.head[:12]})", sha=self.rebased)

    def test_the_grant_must_name_the_thread_it_is_on(self):
        self.gh.grants, self.gh.pr_comments = [merge_grant(1000, f"F{PR}")], [merge_grant(1, f"F{ISSUE}")]
        self.pending("")

    def test_a_missing_review_is_named_and_not_the_grant(self):
        self.gh.grants = []
        for labels, comments, text in ((TOOLING, [], "no completed preclose record"),
                                       (set(), [], "no Lane 3 PASS")):
            with self.subTest(text):
                self.gh.labels, self.gh.comments = set(labels), comments
                state, said = self.verdict()
                self.assertState((state, said), "pending", text)
                self.assertNotIn("grant", said)

    def test_a_bot_pr_needs_its_own_grant(self):
        self.assertEqual(self.verdict(branch="dependabot/pip/x", bot=True),
                         ("pending", "no live merge grant: BATCH F9"))

    def test_a_thread_that_cannot_be_read_fails(self):
        for number, name in ((PR, "the PR's comments"), (ISSUE, "#7's comments")):
            with self.subTest(name):
                self.gh.down = {f"issues/{number}/comments"}
                self.assertState(self.verdict(), "failure", f"could not read {name}")


class StatusTests(Base):
    def test_one_prs_failed_read_does_not_stop_the_others(self):
        self.gh.comments = [report(1, "PASS", self.head)]
        self.open_pr(self.rebased, 8)
        self.open_pr()
        self.gh.down = {"pulls/8/files"}
        self.assertEqual(self.run_all(), 0)
        self.assertEqual(self.gh.statuses[self.rebased][0]["description"], "could not read the PR's files")
        self.assertIn("the PR's files: gh exited 1: down", self.err)  # the job log says why
        self.assertEqual(self.gh.statuses[self.head][0]["state"], "success")

    def test_an_unexpected_fault_is_a_failure(self):
        for fault in (KeyError("x"), SystemExit("x")):
            with self.subTest(fault=fault), mock.patch.object(m, "gather", side_effect=fault):
                self.assertState(self.verdict(), "failure", "could not be judged")

    def test_two_prs_on_one_head_share_the_worst_state(self):
        self.gh.comments = [report(1, "PASS", self.head)]
        self.open_pr(number=8)
        for args in ((), ("--pr", "8")):
            with self.subTest(args=args):
                self.gh.statuses.clear()
                self.open_pr(closing=(12,))
                self.assertEqual(self.run_all(*args), 0)
                newest = self.gh.statuses[self.head][0]
                self.assertEqual((newest["state"], newest["description"]),
                                 ("failure", "PR #9: the merge would close #12: unlink it from the PR"))

    def test_pending_is_worse_than_success(self):
        self.assertEqual(m.combine([(1, "success", "a"), (2, "pending", "b")]), ("pending", "PR #2: b"))

    def test_an_unchanged_status_is_not_written_again(self):
        self.verdict()
        self.assertEqual((self.run_all(), self.gh.posts()), (0, 1))
        self.gh.comments = [report(1, "PASS", self.head)]
        self.assertEqual((self.run_all(), self.gh.posts()), (0, 2))

    def test_a_status_written_by_hand_does_not_stop_the_workflows_own(self):
        """Only the workflow's own status satisfies the required check."""
        self.gh.writer = ACCOUNT
        self.verdict()
        self.gh.writer = "github-actions[bot]"
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            self.assertEqual((self.run_all(), self.gh.posts()), (0, 2))
            self.assertEqual((self.run_all(), self.gh.posts()), (0, 2))

    def test_pr_judges_that_head_only(self):
        self.open_pr(self.rebased, 8)
        self.open_pr()
        self.assertEqual(self.run_all("--pr", "8"), 0)
        self.assertEqual(set(self.gh.statuses), {self.rebased})
        self.assertEqual((self.run_all("--pr", "99"), self.gh.posts()), (0, 1))

    def test_only_a_failed_write_or_an_unread_list_exits_non_zero(self):
        self.open_pr()
        for down in ("POST", "pulls?state=open"):
            with self.subTest(down=down):
                self.gh.down = {down}
                self.assertEqual(self.run_all(), 1)
                self.assertEqual(self.gh.statuses, {})

    def test_a_repo_that_is_not_the_accounts_own_is_refused(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(m.main(["--repo", "someone/else"]), 1)
        self.assertEqual(self.gh.calls, [])

    def test_a_description_fits_githubs_limit(self):
        state, text = m.combine([(1, "failure", "x\n" * 200)])
        self.assertEqual((state, len(text), "\n" in text), ("failure", 140, False))


class WorkflowTests(unittest.TestCase):
    """The workflow holds a write token, so its shape is part of the rule."""

    TEXT = (Path(__file__).resolve().parents[2] / m.gate_ci.MERGE_RECORD_WORKFLOW).read_text()
    CODE = "\n".join(line for line in TEXT.splitlines() if not line.lstrip().startswith("#"))

    def test_it_runs_the_default_branch_and_never_the_prs_code(self):
        self.assertIn("ref: ${{ github.event.repository.default_branch }}", self.CODE)
        self.assertIn("if: github.event_name == 'schedule' || "
                      "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)\n", self.CODE)
        self.assertEqual(self.CODE.count("ref: ${{"), 1)
        self.assertNotIn("head.", self.CODE)
        self.assertNotIn("  pull_request:", self.CODE)

    def test_its_job_never_shares_the_required_name(self):
        self.assertIn("    name: merge-record-check", self.CODE)
        self.assertEqual(self.CODE.count("name: merge-record\n"), 1)  # the workflow's own

    def test_it_also_runs_every_hour_because_a_grant_expires_with_no_event(self):
        self.assertIn('  schedule:\n    - cron: "23 * * * *"\n', self.CODE)

    def test_a_running_job_is_never_cancelled(self):
        self.assertIn("cancel-in-progress: false", self.CODE)


if __name__ == "__main__":
    unittest.main()
