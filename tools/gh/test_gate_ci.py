#!/usr/bin/env python3
"""Tests for gate_ci.py (harmonic-forge#504).

AC1 says a prose instruction does not satisfy this issue, so the check is
mechanical — and a mechanical check is only worth what its tests are. The one
that matters most is `test_replaying_the_live_incident_does_not_pass`: the
issue's AC5 names a real SHA whose CI is still red on GitHub today, and that
test drives the real code path against a recorded copy of that real payload.
"""
from __future__ import annotations

import json
import re
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gate_ci  # noqa: E402


_READABLE = object()


def fake_gh(checks=(), pulls=(), required=_READABLE, fail=(), main_tip=None, bare_runs=(),
            message="ordinary commit\n", attempts=(), run_status="completed",
            extra_runs=(), total_count=None, runs_listed=None, jobs_by_id=None,
            statuses=(), compare_status=None):
    """A `run` stand-in that ROUTES BY ENDPOINT.

    `compare_status` (harmonic-forge#1495): what `/compare/<sha>...main` reports
    as `.status` (`ahead`, `identical`, `behind`, `diverged`), for
    `sha_is_on_main`. `None` means the endpoint fails, like `main_tip`.

    The first version returned one payload for every command, which worked only
    while there was one call. Once the check consulted branch protection and
    the commit's PRs as well, every test errored — the stub was answering
    "here are some check runs" to "what are the required checks?".

    `main_tip` (harmonic-forge#788): the SHA `/branches/main` reports as
    `.commit.sha`, for `sha_is_current_main_tip`'s own call. `None` means the
    endpoint fails, matching every other unset fixture's fail-closed default.

    harmonic-forge#1276 (sticky-wicket condition 8): `attempts` are EARLIER
    attempts' jobs of run 1, returned only for `filter=all` (`filter=latest`
    drops them, as GitHub does); `run_status` is run 1's run-level status,
    separate from its jobs'; `extra_runs` are further workflow runs
    (`{"status", "jobs"}`, ids 200+); `total_count` overrides the runs list's
    reported total (default: the number of runs listed). `runs_listed`, when
    given, is emitted VERBATIM as the runs list (each object carrying its own
    `total_count`, so two "pages" can disagree), and `jobs_by_id` answers each
    run's jobs read -- for the guards that need exact ids and totals
    (sticky-wicket 6690231556 conditions 2-4).
    """
    if required is _READABLE:
        # harmonic-forge#1103: the PASS gate now refuses an unreadable required
        # set, so the default models a READABLE protection naming every check
        # the fixture carries (`verify` when it carries none) -- the "consider
        # every check" behaviour these tests were written against. Pass
        # `required=None` for a protection naming no contexts (an empty
        # required set); `fail=("/protection",)` for an unreadable one.
        required = {c["name"] for c in checks} or {"verify"}

    def run(cmd):
        url = next((a for a in cmd if a.startswith("repos/")), "")
        for marker in fail:
            if marker in url:
                return 1, "gh: simulated failure"
        if "/compare/" in url:
            if compare_status is None:
                return 1, "gh: simulated failure"
            return 0, compare_status
        if url.endswith("/branches/main"):
            # Exact suffix, not a substring: `/branches/main/protection` (the
            # required-checks lookup, checked next) contains "/branches/main"
            # too, and a bare `in` check swallowed it -- a real regression
            # this test class introduced and its own suite caught.
            if main_tip is None:
                return 1, "gh: simulated failure"
            # `--jq ".commit.sha"` returns the bare string, not JSON-quoted.
            return 0, main_tip
        if "/protection" in url:
            return 0, json.dumps(sorted(required)) if required else (0, "null")[1]
        if "/pulls" in url:
            listed = list(pulls)
            # `stale_against_pr` asks gh to filter to open PRs with `--jq`;
            # the real CLI drops closed ones before returning. Honour that, or
            # a closed merge PR (harmonic-forge#788's main-tip case) reads as
            # a live one. Entries without `state` are pre-filtered fixtures
            # from older tests and pass through unchanged.
            if any('select(.state == "open")' in a for a in cmd):
                listed = [p for p in listed if p.get("state", "open") == "open"]
            return 0, json.dumps(listed)
        if re.fullmatch(r"repos/[^/]+/[^/]+/commits/[0-9a-fA-F]+", url) and ".commit.message" in cmd:
            # harmonic-forge#1066: the head commit's message, for the Render-Pending read.
            return 0, message
        if re.fullmatch(r"repos/[^/]+/[^/]+/commits/[0-9a-fA-F]+", url):
            # Short-SHA resolution (`--jq .sha`): the fixture's SHAs are hex, padded to 40.
            return 0, url.rsplit("/", 1)[1].ljust(40, "0")
        if "/statuses" in url:
            # harmonic-forge#1283: the commit status LIST, newest first, as
            # `--jq '.[] | {context, state, creator: .creator.login, updated_at}'`
            # streams it (one object per line, `creator` already flattened).
            return 0, "\n".join(json.dumps(s) for s in statuses)
        if "/actions/runs?" in url and runs_listed is not None:
            return 0, "\n".join(json.dumps(o) for o in runs_listed)
        if "/actions/runs/" in url and "/jobs" in url and jobs_by_id is not None:
            m = re.search(r"/runs/(\d+)/", url)
            jobs = jobs_by_id.get(int(m.group(1)), []) if m else []
            return 0, "\n".join(json.dumps(c) for c in jobs)
        if "/actions/runs?" in url:
            # `--jq '.workflow_runs[] | {id, name, ...}'` streams one object per line. The
            # fixture models every check as a job of ONE workflow run (harmonic-forge#805);
            # `bare_runs` are workflow runs that have no jobs at all.
            objs = ([{"id": 1, "name": "ci", "status": run_status,
                      "conclusion": "success" if run_status == "completed" else None}]
                    if (checks or attempts) else [])
            objs += [dict(r, id=100 + i) for i, r in enumerate(bare_runs)]
            objs += [{"id": 200 + i, "name": "ci", "status": r["status"],
                      "conclusion": r.get("conclusion")} for i, r in enumerate(extra_runs)]
            total = len(objs) if total_count is None else total_count
            return 0, "\n".join(json.dumps(dict(o, total_count=total)) for o in objs)
        if "/actions/runs/" in url and "/jobs" in url:
            # `--jq '.jobs[]'` streams ONE OBJECT PER LINE, not an array.
            # Run 1 carries the fixture's jobs (plus `attempts` under filter=all);
            # a bare run (id 100+) has none; an extra run (200+) its own.
            every = "filter=all" in url
            m = re.search(r"/runs/(\d+)/", url)
            rid = int(m.group(1)) if m else -1
            if rid == 1:
                jobs = list(checks) + (list(attempts) if every else [])
            elif rid >= 200:
                jobs = list(extra_runs[rid - 200].get("jobs", ()))
            else:
                jobs = []
            return 0, "\n".join(json.dumps(c) for c in jobs)
        return 0, "null"
    return run


def check(name, conclusion="success", status="completed"):
    return {"name": name, "status": status, "conclusion": conclusion,
            "completed_at": "2026-09-09T00:00:00Z"}


def fake_runs(*runs):
    """Back-compat shim: only check-runs matter, nothing required, no PRs."""
    return fake_gh(checks=runs)


def failing_run(code=1, out="gh: not found"):
    def run(cmd):
        return code, out
    return run


PASS_BODY = """## Lane 3 Gate Results — harmonic-forge#494

**Verdict:** PASS
**Head-SHA:** 0359854f1234567890abcdef1234567890abcdef

All nine cases executed.
"""


class VerdictParsingTests(unittest.TestCase):
    def test_a_verdict_line_is_read(self):
        self.assertEqual(gate_ci.verdict_of(PASS_BODY), "PASS")

    def test_fail_and_blocked_are_read(self):
        for word in ("FAIL", "BLOCKED"):
            with self.subTest(word=word):
                self.assertEqual(
                    gate_ci.verdict_of(f"**Verdict:** {word}\n"), word)

    def test_a_verdict_in_the_heading_is_read(self):
        """`post_lane_discussion` deliberately does not require PASS/FAIL in the
        heading, so both shapes exist in the corpus."""
        self.assertEqual(
            gate_ci.verdict_of("### Lane 3 Gate Results — H395 — PASS\n"), "PASS")

    def test_no_verdict_reads_as_none(self):
        self.assertIsNone(gate_ci.verdict_of("## Lane 3 Gate Results\n\nnotes\n"))

    def test_the_sha_is_read(self):
        self.assertTrue(gate_ci.gated_sha(PASS_BODY).startswith("0359854f"))

    def test_an_abbreviated_sha_is_read(self):
        self.assertEqual(gate_ci.gated_sha("Head-SHA: `0359854`\n"), "0359854")

    def test_a_body_with_no_sha_reads_as_none(self):
        self.assertIsNone(gate_ci.gated_sha("**Verdict:** PASS\n"))


class OnlyPassIsGatedTests(unittest.TestCase):
    """A verification layer that can silence a failure report is worse than
    none. Only PASS authorises a merge, so only PASS has to clear the bar."""

    def test_fail_posts_without_touching_ci(self):
        def explode(cmd):
            raise AssertionError("CI must not be consulted for a FAIL")
        ok, _ = gate_ci.check_gate_result("o/r", "**Verdict:** FAIL\n", run=explode)
        self.assertTrue(ok)

    def test_blocked_posts_without_touching_ci(self):
        def explode(cmd):
            raise AssertionError("CI must not be consulted for a BLOCKED")
        ok, _ = gate_ci.check_gate_result("o/r", "**Verdict:** BLOCKED\n", run=explode)
        self.assertTrue(ok)

    def test_a_body_that_is_not_a_gate_report_is_not_gated(self):
        ok, _ = gate_ci.check_gate_result("o/r", "no verdict here\n",
                                          run=failing_run())
        self.assertTrue(ok)


class PassRequiresGreenCiTests(unittest.TestCase):
    def test_green_ci_lets_a_pass_through(self):
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_runs(check("verify")))
        self.assertTrue(ok, msg)

    def test_red_ci_refuses_a_pass(self):
        """AC1, and the incident itself."""
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_runs(check("verify", "failure")))
        self.assertFalse(ok)
        self.assertIn("RED", msg)
        self.assertIn("verify:failure", msg)

    def test_a_pending_check_refuses_a_pass(self):
        """AC3: waiting is the correct behaviour, not a judgment call."""
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_runs(check("verify", None, "in_progress")))
        self.assertFalse(ok)
        self.assertIn("BLOCKED", msg)

    def test_no_checks_at_all_refuses_a_pass(self):
        """'No checks yet' is not 'nothing failing'.

        I made exactly this mistake in a wait-loop while implementing this
        issue: it tested "every check completed", an empty list satisfied that
        vacuously, and it reported done on a PR whose CI had not registered.
        """
        ok, msg = gate_ci.check_gate_result("o/r", PASS_BODY, run=fake_runs())
        self.assertFalse(ok)
        self.assertIn("not completed", msg)

    def test_unreadable_required_checks_refuses_a_pass(self):
        """harmonic-forge#1103 AC1. `required_checks` returning None used to
        fall through to `ci_conclusion(required=None)`, which judged only the
        runs it saw, so a head whose required check had not reported read
        green. The PASS gate must refuse with a named reason instead."""
        with mock.patch.object(gate_ci, "required_checks", return_value=None):
            ok, msg = gate_ci.check_gate_result(
                "o/r", PASS_BODY, run=fake_runs(check("lint")))
        self.assertFalse(ok, msg)
        self.assertIn("cannot read o/r's required checks; retry", msg)

    def test_an_unreadable_protection_endpoint_refuses_a_pass(self):
        """AC1 through the real `required_checks`: protection read fails."""
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(checks=[check("verify")], fail=("/protection",)))
        self.assertFalse(ok, msg)
        self.assertIn("required checks; retry", msg)

    # --- harmonic-forge#1263: a bare 404 needs a positive fact ----------------

    BARE_404 = "gh: Not Found (HTTP 404)\n"

    def _bare_404_then(self, code, out, first=None):
        """A runner whose protection read fails and whose branch read answers
        (code, out); records the commands so a test can count the reads."""
        calls = []

        def run(cmd):
            calls.append(cmd)
            if any(a.endswith("/protection") for a in cmd):
                return 1, self.BARE_404 if first is None else first
            self.assertIn("repos/o/r/branches/main", cmd)
            self.assertEqual(cmd[-2:], ["--jq", ".protected"])
            return code, out
        return run, calls

    def test_a_bare_404_on_a_readable_unprotected_branch_requires_nothing(self):
        run, calls = self._bare_404_then(0, "false\n")
        self.assertEqual(gate_ci.required_checks("o/r", run=run, bare_404_ok=True), set())
        self.assertEqual(len(calls), 2)

    def test_a_bare_404_needs_the_exact_positive_fact(self):
        for code, out, why in ((0, "true\n", "protected"), (0, "null\n", "no field"), (0, "", "no output"),
                               (0, "False\n", "not GitHub's literal"), (0, "false\ntrue\n", "two lines"),
                               (0, "falsey\n", "a prefix"),
                               (1, "gh: Branch not found (HTTP 404)\n", "no such branch"),
                               (1, "gh: Not Found (HTTP 404)\n", "repo not visible"),
                               (1, "false\n", "a failed read saying false"),
                               (1, "gh: Server Error (HTTP 500)\n", "server error")):
            with self.subTest(why=why):
                run, calls = self._bare_404_then(code, out)
                self.assertIsNone(gate_ci.required_checks("o/r", run=run, bare_404_ok=True))
                self.assertEqual(len(calls), 2)

    def test_a_non_404_failure_is_unreadable_with_no_second_read(self):
        for first in ("gh: Server Error (HTTP 500)\n", "gh: Forbidden (HTTP 403)\n", "", "connection refused\n",
                      "gh: Branch not protected (HTTP 500)\n"):
            with self.subTest(first=first):
                run, calls = self._bare_404_then(0, "false\n", first=first)
                self.assertIsNone(gate_ci.required_checks("o/r", run=run, bare_404_ok=True))
                self.assertEqual(len(calls), 1)

    def test_a_404_with_other_text_still_needs_the_positive_fact(self):
        first = "gh: Something else entirely (HTTP 404)\n"
        run, _ = self._bare_404_then(1, "gh: Not Found (HTTP 404)\n", first=first)
        self.assertIsNone(gate_ci.required_checks("o/r", run=run, bare_404_ok=True))
        run, _ = self._bare_404_then(0, "false\n", first=first)
        self.assertEqual(gate_ci.required_checks("o/r", run=run, bare_404_ok=True), set())

    def test_the_branch_not_protected_path_makes_no_second_read(self):
        for bare_404_ok in (True, False):
            with self.subTest(bare_404_ok=bare_404_ok):
                run, calls = self._bare_404_then(0, "true\n", first="gh: Branch not protected (HTTP 404)\n")
                self.assertEqual(gate_ci.required_checks("o/r", run=run, bare_404_ok=bare_404_ok), set())
                self.assertEqual(len(calls), 1)

    def test_a_named_branch_is_the_one_read_twice(self):
        calls = []

        def run(cmd):
            calls.append(cmd)
            return (1, self.BARE_404) if any(a.endswith("/protection") for a in cmd) else (0, "false\n")
        self.assertEqual(gate_ci.required_checks("o/r", branch="rel", run=run, bare_404_ok=True), set())
        self.assertIn("repos/o/r/branches/rel", calls[1])

    def test_the_default_reads_a_bare_404_as_unreadable_with_no_second_read(self):
        """Operator ruling A: the new path is opt-in."""
        run, calls = self._bare_404_then(0, "false\n")
        self.assertIsNone(gate_ci.required_checks("o/r", run=run))
        self.assertEqual(len(calls), 1)

    def _merge_runner(self, checks, sha="a" * 40):
        """A bare-404 repo whose branch reads `protected: false` and whose head
        has `checks`: the shape on which the judge itself would say green."""
        inner = fake_gh(checks=checks)

        def run(cmd):
            if any(a.endswith("/protection") for a in cmd):
                return 1, self.BARE_404
            if cmd[-2:] == ["--jq", ".protected"]:
                return 0, "false\n"
            if cmd[-2:] == ["--jq", ".head.sha"]:
                return 0, sha + "\n"
            return inner(cmd)
        return run

    def _merge_ci_state(self, run):
        hooks = str(Path(gate_ci.__file__).resolve().parents[1] / "hooks")
        if hooks not in sys.path:
            sys.path.insert(0, hooks)
        import batch_auth  # noqa: PLC0415
        return batch_auth.merge_ci_state("o/r", 7, run=run)

    def test_a_merge_on_a_bare_404_repo_stays_unknown_so_it_asks(self):
        state, detail, sha = self._merge_ci_state(self._merge_runner([check("verify")]))
        self.assertEqual(state, "unknown", detail)
        self.assertIn("required checks", detail)
        self.assertEqual(sha, "a" * 40)

    def test_a_shadowed_verify_at_the_merge_check_asks_and_does_not_allow(self):
        """Pass 1's survivor: the PR's own later job named `verify` hides a red one."""
        checks = [check("verify", conclusion="failure"), check("verify")]
        state, detail, _ = self._merge_ci_state(self._merge_runner(checks))
        self.assertEqual(state, "unknown", detail)

    def test_a_bare_404_pass_is_judged_like_any_unprotected_branch(self):
        """End to end through `check_gate_result`: the empty set does not wave a
        PASS through. A red observed check refuses, as for every unprotected repo."""
        def bare(checks, protected="false\n"):
            inner = fake_gh(checks=checks)

            def run(cmd):
                if any(a.endswith("/protection") for a in cmd):
                    return 1, self.BARE_404
                if cmd[-2:] == ["--jq", ".protected"]:
                    return 0, protected
                return inner(cmd)
            return run
        ok, msg = gate_ci.check_gate_result("o/r", PASS_BODY, run=bare([check("verify")]))
        self.assertTrue(ok, msg)
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY, run=bare([check("verify"), check("lint", conclusion="failure")]))
        self.assertFalse(ok, msg)
        self.assertIn("RED", msg)
        ok, msg = gate_ci.check_gate_result("o/r", PASS_BODY, run=bare([check("verify")], protected="true\n"))
        self.assertFalse(ok, msg)
        self.assertIn("required checks; retry", msg)

    def test_an_unprotected_branch_judges_its_observed_checks(self):
        """harmonic-forge#1103 preclose survivor 1: GitHub's 404 "Branch not
        protected" is a permanent repo state, not an unreadable read. A PASS
        with green observed checks is allowed; a red observed check still
        refuses."""
        def unprotected(checks):
            inner = fake_gh(checks=checks)

            def run(cmd):
                if any("/protection" in a for a in cmd):
                    return 1, "gh: Branch not protected (HTTP 404)\n"
                return inner(cmd)
            return run
        self.assertEqual(gate_ci.required_checks("o/r", run=unprotected([])), set())
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY, run=unprotected([check("verify"), check("lint")]))
        self.assertTrue(ok, msg)
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=unprotected([check("verify"), check("lint", conclusion="failure")]))
        self.assertFalse(ok, msg)
        self.assertIn("RED", msg)

    def test_an_unprotected_branch_requires_verify(self):
        """harmonic-forge#1103 reforge fix 1: an empty required set fails
        closed onto DEFAULT_REQUIRED_CHECKS. Lint green with verify absent
        must not PASS; verify green does."""
        def unprotected(checks):
            inner = fake_gh(checks=checks)

            def run(cmd):
                if any("/protection" in a for a in cmd):
                    return 1, "gh: Branch not protected (HTTP 404)\n"
                return inner(cmd)
            return run
        ok, msg = gate_ci.check_gate_result("o/r", PASS_BODY, run=unprotected([check("lint")]))
        self.assertFalse(ok, msg)
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY, run=unprotected([check("lint"), check("verify")]))
        self.assertTrue(ok, msg)

    def test_a_non_404_branch_not_protected_failure_is_unreadable(self):
        """harmonic-forge#1103 preclose pass 3: the phrase without GitHub's
        404 is not proof of an unprotected branch; None, and PASS refuses."""
        def broken(checks):
            inner = fake_gh(checks=checks)

            def run(cmd):
                if any("/protection" in a for a in cmd):
                    return 1, "gh: Branch not protected lookup failed (HTTP 500)\n"
                return inner(cmd)
            return run
        self.assertIsNone(gate_ci.required_checks("o/r", run=broken([])))
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY, run=broken([check("verify"), check("lint")]))
        self.assertFalse(ok, msg)

    def test_an_empty_protection_read_is_unreadable(self):
        """harmonic-forge#1103 preclose pass 2: exit 0 with empty stdout is
        unparseable, so None, and the PASS gate refuses."""
        def empty(checks):
            inner = fake_gh(checks=checks)

            def run(cmd):
                if any("/protection" in a for a in cmd):
                    return 0, ""
                return inner(cmd)
            return run
        self.assertIsNone(gate_ci.required_checks("o/r", run=empty([])))
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY, run=empty([check("verify"), check("lint")]))
        self.assertFalse(ok, msg)
        self.assertIn("required checks; retry", msg)

    def test_an_unreadable_api_refuses_a_pass(self):
        """Fail closed. An unreachable API is not evidence of health."""
        ok, msg = gate_ci.check_gate_result("o/r", PASS_BODY, run=failing_run())
        self.assertFalse(ok)

    def test_a_pass_with_no_sha_is_refused(self):
        """AC2. Without the SHA there is nothing to check, and a reader cannot
        tell what was gated."""
        ok, msg = gate_ci.check_gate_result(
            "o/r", "**Verdict:** PASS\n", run=failing_run())
        self.assertFalse(ok)
        self.assertIn("head SHA", msg)

    def test_nonrequired_skipped_and_neutral_do_not_poison_required_green(self):
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(checks=[check("verify"), check("build-and-push", "skipped"),
                                check("lint", "neutral")], required={"verify"}))
        self.assertTrue(ok, msg)

    def test_required_skipped_check_refuses_a_pass(self):
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(checks=[check("verify", "skipped")], required={"verify"}))
        self.assertFalse(ok)
        self.assertIn("verify:skipped", msg)

    def test_one_red_among_many_greens_still_refuses(self):
        ok, _ = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_runs(check("a"), check("b", "failure"), check("c")))
        self.assertFalse(ok)

    def test_an_unrecognised_conclusion_refuses(self):
        """Fail closed on a vocabulary this module does not know, rather than
        guessing it is benign."""
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_runs(check("verify", "something_new")))
        self.assertFalse(ok)


class NoPrOverrideTests(unittest.TestCase):
    """harmonic-forge#788: hrse#2095's live incident replayed. `verify` is
    gated to `pull_request` events (HRSE2 `.github/workflows/ci.yml:82`), so
    a `main`-branch data-migration action's own reference SHA never gets a
    run at all -- reproducing exactly `test_no_checks_at_all_refuses_a_pass`
    above, but for a shape that can never resolve by waiting."""

    SHA = PASS_BODY.split("Head-SHA:** ")[1].split("\n")[0].strip()

    def test_no_override_behaves_exactly_as_before(self):
        """Passing no override at all must not change any existing
        behaviour -- this is the same call `test_no_checks_at_all_refuses_a_pass`
        makes, with the new keyword simply omitted."""
        ok, msg = gate_ci.check_gate_result("o/r", PASS_BODY, run=fake_runs())
        self.assertFalse(ok)
        self.assertIn("not completed", msg)

    def test_override_lets_a_main_tip_sha_through(self):
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY, run=fake_gh(main_tip=self.SHA),
            ack_no_pr_required="hrse#2095 production backfill, no PR")
        self.assertTrue(ok, msg)
        self.assertIn("no-pr-override", msg)
        self.assertIn("hrse#2095 production backfill, no PR", msg)

    def test_override_does_not_fire_when_main_has_moved_past_the_sha(self):
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY, run=fake_gh(main_tip="a" * 40),
            ack_no_pr_required="should not matter")
        self.assertFalse(ok)
        self.assertIn("not completed", msg)
        self.assertNotIn("no-pr-override", msg)

    def test_override_does_not_fire_when_an_open_pr_contains_the_sha(self):
        """AC3, pinned for real (preclose finding: the first version of this
        test built no PR at all and passed on the main-tip mismatch alone).
        The SHA IS main's tip here, so only the open PR can refuse it."""
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(main_tip=self.SHA,
                        pulls=[{"number": 7, "state": "open", "head": self.SHA}]),
            ack_no_pr_required="should not matter")
        self.assertFalse(ok)
        self.assertNotIn("no-pr-override", msg)

    def test_a_closed_merge_pr_does_not_block_the_override(self):
        """A main-tip commit always has its own merge PR, closed. That is the
        hrse#2095 shape (PR #2106) and must not refuse."""
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(main_tip=self.SHA,
                        pulls=[{"number": 2106, "state": "closed", "head": "b" * 40}]),
            ack_no_pr_required="migration on main")
        self.assertTrue(ok, msg)

    def test_override_does_not_fire_while_ci_is_pending(self):
        """Preclose finding: a run in flight is not 'CI cannot run'."""
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(main_tip=self.SHA,
                        checks=[check("verify", None, "in_progress")]),
            ack_no_pr_required="should not matter")
        self.assertFalse(ok)
        self.assertNotIn("no-pr-override", msg)

    def test_override_does_not_fire_when_check_runs_are_unreadable(self):
        """Preclose finding: a failed check-runs read is `unknown`, and an
        unread CI must never be published as one that cannot exist."""
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(main_tip=self.SHA, fail=("/actions/runs",)),
            ack_no_pr_required="should not matter")
        self.assertFalse(ok)
        self.assertNotIn("no-pr-override", msg)

    def test_override_fires_when_the_required_check_never_ran(self):
        """The literal hrse#2095 state: other checks ran on main's tip, the
        required `verify` never did."""
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(main_tip=self.SHA, checks=[check("render-and-deploy")],
                        required={"verify"}),
            ack_no_pr_required="migration on main")
        self.assertTrue(ok, msg)
        self.assertIn("no-pr-override", msg)

    # harmonic-forge#1276: hrse's scheduled and workflow_dispatch CI runs create
    # `verify` and skip it, so the "cannot run" state reads `unknown`, not `absent`.
    def test_override_fires_when_every_required_check_was_skipped(self):
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(main_tip=self.SHA,
                        checks=[check("verify", "skipped"), check("render-and-deploy"),
                                check("build-and-push", "skipped")],
                        required={"verify"}),
            ack_no_pr_required="hrse#2607 production apply on main")
        self.assertTrue(ok, msg)
        # post_lane_discussion.py reads this exact prefix to record the override.
        self.assertTrue(msg.startswith("[GATE] no-pr-override:"), msg)
        self.assertIn("never ran or was skipped", msg)

    def test_a_newer_skipped_run_never_hides_an_older_red_one(self):
        """Pitch finding 1: a tag-push `verify` failed, then a scheduled or
        author-dispatched run skipped it. The failure still refuses."""
        older = dict(check("verify", "failure"), completed_at="2026-09-09T00:00:00Z")
        newer = dict(check("verify", "skipped"), completed_at="2026-09-10T00:00:00Z")
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(main_tip=self.SHA, checks=[older, newer], required={"verify"}),
            ack_no_pr_required="should not matter")
        self.assertFalse(ok)
        self.assertNotIn("no-pr-override", msg)
        self.assertFalse(gate_ci._required_checks_all_skipped(
            "o/r", self.SHA, {"verify"},
            run=fake_gh(checks=[older, newer], required={"verify"})))

    # harmonic-forge#1276 pass-1 survivors and sticky-wicket conditions 2-5.
    def test_a_failed_earlier_attempt_hidden_by_a_skipped_rerun_refuses(self):
        """Survivors 1-2: attempt 1's verify failed, a re-run attempt skipped
        it. filter=latest shows only the skip; filter=all must see the red."""
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(main_tip=self.SHA, checks=[check("verify", "skipped")],
                        attempts=[check("verify", "failure")], required={"verify"}),
            ack_no_pr_required="should not matter")
        self.assertFalse(ok)
        self.assertNotIn("no-pr-override", msg)

    def test_an_unfinished_run_with_no_verify_job_yet_refuses(self):
        """Survivor 3: a tag-push run is in flight with only tag-proof; its
        verify does not exist yet. Older scheduled skips must not authorize."""
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(main_tip=self.SHA, checks=[check("verify", "skipped")],
                        extra_runs=[{"status": "in_progress",
                                     "jobs": [check("tag-proof", None, "in_progress")]}],
                        required={"verify"}),
            ack_no_pr_required="should not matter")
        self.assertFalse(ok)
        self.assertNotIn("no-pr-override", msg)

    def test_a_queued_run_with_no_jobs_at_all_refuses(self):
        self.assertFalse(gate_ci._required_checks_all_skipped(
            "o/r", self.SHA, {"verify"},
            run=fake_gh(checks=[check("verify", "skipped")],
                        extra_runs=[{"status": "queued", "jobs": []}])))

    def test_a_possibly_truncated_run_list_refuses(self):
        for total in (gate_ci.RUNS_LIST_CAP, 2):
            with self.subTest(total=total):
                self.assertFalse(gate_ci._required_checks_all_skipped(
                    "o/r", self.SHA, {"verify"},
                    run=fake_gh(checks=[check("verify", "skipped")], total_count=total)))

    # Sticky-wicket 6690231556: each run-list guard pinned ALONE, with a twin
    # that passes under the real code.
    @staticmethod
    def _listed(ids, totals):
        runs = [{"id": i, "status": "completed", "total_count": t} for i, t in zip(ids, totals)]
        jobs = {i: [check("verify", "skipped")] for i in ids}
        return runs, jobs

    def _predicate(self, ids, totals):
        runs, jobs = self._listed(ids, totals)
        return gate_ci._required_checks_all_skipped(
            "o/r", self.SHA, {"verify"}, run=fake_gh(runs_listed=runs, jobs_by_id=jobs))

    def test_the_run_cap_alone_refuses_a_full_list(self):
        cap = gate_ci.RUNS_LIST_CAP
        self.assertFalse(self._predicate(list(range(1, cap + 1)), [cap] * cap))

    def test_one_run_under_the_cap_is_accepted(self):
        n = gate_ci.RUNS_LIST_CAP - 1
        self.assertTrue(self._predicate(list(range(1, n + 1)), [n] * n))

    def test_a_duplicated_run_id_alone_refuses(self):
        self.assertFalse(self._predicate([1, 200, 200], [3, 3, 3]))

    def test_distinct_run_ids_are_accepted(self):
        self.assertTrue(self._predicate([1, 200, 201], [3, 3, 3]))

    def test_pages_that_disagree_on_total_count_alone_refuse(self):
        """A run created mid-read: page 1 says 2, page 2 says 3. With the
        per-page guard deleted, page 1's total (2) equals the runs read, so
        only that guard can refuse."""
        self.assertFalse(self._predicate([1, 2], [2, 3]))

    def test_pages_that_agree_on_total_count_are_accepted(self):
        self.assertTrue(self._predicate([1, 2], [2, 2]))

    def test_a_skipped_run_beside_a_green_run_of_the_same_check_is_not_all_skipped(self):
        green = dict(check("verify"), completed_at="2026-09-09T00:00:00Z")
        skipped = dict(check("verify", "skipped"), completed_at="2026-09-10T00:00:00Z")
        self.assertFalse(gate_ci._required_checks_all_skipped(
            "o/r", self.SHA, {"verify"},
            run=fake_gh(checks=[green, skipped], required={"verify"})))

    def test_skipped_required_without_the_flag_still_refuses(self):
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(main_tip=self.SHA, checks=[check("verify", "skipped")],
                        required={"verify"}))
        self.assertFalse(ok)
        self.assertIn("verify:skipped", msg)

    def test_skipped_override_refuses_an_unrecognised_conclusion(self):
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(main_tip=self.SHA, checks=[check("verify", "something_new")],
                        required={"verify"}),
            ack_no_pr_required="should not matter")
        self.assertFalse(ok)
        self.assertNotIn("no-pr-override", msg)

    def test_skipped_override_refuses_a_mixed_required_set(self):
        """`verify` skipped while `lint` ran green reads `unknown`: CI did run
        for this SHA, so it is not the all-skipped case. (A required check
        that is MISSING reads `absent`, which #788's override already governs,
        unchanged by #1276.)"""
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(main_tip=self.SHA,
                        checks=[check("verify", "skipped"), check("lint")],
                        required={"verify", "lint"}),
            ack_no_pr_required="should not matter")
        self.assertFalse(ok)
        self.assertNotIn("no-pr-override", msg)

    def test_skipped_override_refuses_when_main_has_moved(self):
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(main_tip="a" * 40, checks=[check("verify", "skipped")],
                        required={"verify"}),
            ack_no_pr_required="should not matter")
        self.assertFalse(ok)
        self.assertNotIn("no-pr-override", msg)

    def test_skipped_override_refuses_with_an_open_pr(self):
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY,
            run=fake_gh(main_tip=self.SHA, checks=[check("verify", "skipped")],
                        required={"verify"},
                        pulls=[{"number": 7, "state": "open", "head": self.SHA}]),
            ack_no_pr_required="should not matter")
        self.assertFalse(ok)
        self.assertNotIn("no-pr-override", msg)

    def test_all_skipped_predicate_directly(self):
        f = gate_ci._required_checks_all_skipped
        sha = self.SHA
        self.assertTrue(f("o/r", sha, {"verify"},
                          run=fake_gh(checks=[check("verify", "skipped")])))
        self.assertFalse(f("o/r", sha, {"verify"},
                           run=fake_gh(checks=[check("verify", None, "in_progress")])))
        self.assertFalse(f("o/r", sha, {"verify"},
                           run=fake_gh(checks=[check("verify", "skipped")],
                                       fail=("/actions/runs",))))
        self.assertFalse(f("o/r", sha, {"verify"}, run=fake_gh(checks=[])))
        # Empty required: every visible non-default check must be green.
        self.assertTrue(f("o/r", sha, set(),
                          run=fake_gh(checks=[check("verify", "skipped"), check("x")],
                                      required=None)))
        self.assertFalse(f("o/r", sha, set(),
                           run=fake_gh(checks=[check("verify", "skipped"),
                                               check("x", "skipped")], required=None)))

    def test_override_does_not_fire_on_red_ci_even_with_a_pr_less_sha(self):
        """The override is consulted ONLY at the final no-checks-at-all
        branch -- a SHA that DOES have CI, and it's red, is refused on that
        basis regardless of the flag."""
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY, run=fake_gh(checks=[check("verify", "failure")],
                                          main_tip=self.SHA),
            ack_no_pr_required="should not matter")
        self.assertFalse(ok)
        self.assertIn("RED", msg)

    def test_override_does_not_fire_when_the_lookup_itself_fails(self):
        """A failed lookup must not be silently treated as confirmed-no-PR."""
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY, run=fake_gh(main_tip=None),
            ack_no_pr_required="should not matter")
        self.assertFalse(ok)
        self.assertNotIn("no-pr-override", msg)

    def test_sha_is_current_main_tip_directly(self):
        self.assertTrue(gate_ci.sha_is_current_main_tip("o/r", self.SHA, run=fake_gh(main_tip=self.SHA)))
        self.assertFalse(gate_ci.sha_is_current_main_tip("o/r", self.SHA, run=fake_gh(main_tip="a" * 40)))
        self.assertIsNone(gate_ci.sha_is_current_main_tip("o/r", self.SHA, run=fake_gh(main_tip=None)))


class Ac5LiveIncidentReplayTests(unittest.TestCase):
    """AC5: replaying the gate on harmonic-forge#494's merge SHA must not PASS.

    `0359854` is the real merge commit of PR #501 (which closed #494). Its
    `verify` check is still `failure` on GitHub today — confirmed live while
    writing this. The payload below is that real response, recorded so the test
    is deterministic and offline; the SHA and conclusion are not invented.
    """

    RECORDED = check("verify", "failure")

    def test_the_recorded_payload_still_matches_github(self):
        """The offline replay below is only as honest as this.

        The recorded conclusion is a hand-written dict, so the replay would
        keep passing if GitHub's record changed — it proves the CODE behaves,
        not that the incident is still what the issue says. Set
        `GATE_CI_LIVE=1` to check the record itself. Verified by hand at
        merge time: `0359854` -> `verify: failure`.
        """
        if not os.environ.get("GATE_CI_LIVE"):
            self.skipTest("set GATE_CI_LIVE=1 to verify the record against GitHub")
        state, detail = gate_ci.ci_conclusion(
            "vitalharmony/harmonic-forge", "0359854")
        self.assertEqual(state, "red", detail)

    def test_replaying_the_live_incident_does_not_pass(self):
        body = ("## Lane 3 Gate Results — harmonic-forge#494\n\n"
                "**Verdict:** PASS\n**Head-SHA:** 0359854\n")
        ok, msg = gate_ci.check_gate_result(
            "vitalharmony/harmonic-forge", body, run=fake_runs(self.RECORDED))
        self.assertFalse(ok, "the incident's own PASS must not be postable")
        self.assertIn("0359854", msg)
        self.assertIn("verify:failure", msg)

    def test_the_same_report_as_fail_is_postable(self):
        """The corrective verdict must never be blocked."""
        body = ("## Lane 3 Gate Results — harmonic-forge#494\n\n"
                "**Verdict:** FAIL\n**Head-SHA:** 0359854\n")
        ok, _ = gate_ci.check_gate_result(
            "vitalharmony/harmonic-forge", body, run=fake_runs(self.RECORDED))
        self.assertTrue(ok)


class CiConclusionStatesTests(unittest.TestCase):
    def test_absent_is_its_own_state_not_green(self):
        state, _ = gate_ci.ci_conclusion("o/r", "abc1234", run=fake_runs())
        self.assertEqual(state, "absent")

    def test_unparseable_payload_is_unknown(self):
        state, _ = gate_ci.ci_conclusion("o/r", "abc1234",
                                         run=lambda cmd: (0, "{not json"))
        self.assertEqual(state, "unknown")

    def test_a_red_unrequired_job_demotes_a_scoped_pending(self):
        """P1 after the post-verdict check: verify runs, frontend failed. The
        state stays `pending` (never `absent`, which the no-PR and post-merge
        exceptions release on); the red job is reported only to a caller that
        passes `visible_bad_out`."""
        runs = [{"name": "verify", "status": "in_progress", "conclusion": None,
                 "workflow_status": "in_progress", "workflow_event": "pull_request",
                 "workflow_path": ".github/workflows/ci.yml"},
                {"name": "frontend", "status": "completed", "conclusion": "failure"}]
        seen: list[str] = []
        state, detail = gate_ci._judge_runs(runs, "a" * 40, {"verify"}, seen)
        self.assertEqual(state, "pending", detail)
        self.assertEqual(seen, ["frontend:failure"])
        self.assertEqual(gate_ci._judge_runs(runs, "a" * 40, {"verify"})[0], "pending")
        quiet: list[str] = []
        self.assertEqual(gate_ci._judge_runs(runs[:1], "a" * 40, {"verify"}, quiet)[0],
                         "pending")
        self.assertEqual(quiet, [])
        # Post-verdict finding 1: the state this snapshot yields must not be one
        # the no-PR acknowledgment (and the post-merge claim, same `absent` test)
        # can stand on.
        self.assertFalse(gate_ci._no_pr_state_eligible("o/r", "a" * 40, {"verify"}, state))
        green = [{"name": "verify", "status": "completed", "conclusion": "success"},
                 {"name": "frontend", "status": "completed", "conclusion": "failure"}]
        self.assertEqual(gate_ci._judge_runs(green, "a" * 40, {"verify"})[0], "green")

    def test_a_red_sibling_wins_over_pending(self):
        """harmonic-forge#894 PATCH A4 (C4 condition 3): a visible failure is
        red even while another job runs. `pending` now releases ready-for-l3
        to the local check path, so it must never cover a known failure."""
        state, _ = gate_ci.ci_conclusion(
            "o/r", "abc1234",
            run=fake_runs(check("a", "failure"), check("b", None, "queued")))
        self.assertEqual(state, "red")


class CliTests(unittest.TestCase):
    """`return 0 if ok else 1` — mutating it to `return 0` left the old test
    green, because it only ever exercised the accepting path."""

    def _run_cli(self, body, checker):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.md"
            path.write_text(body, encoding="utf-8")
            # harmonic-forge#804: `main` applies the repo's registered identity; the
            # fake repo has none, and that step has its own tests.
            with mock.patch.object(gate_ci, "check_gate_result", checker), \
                 mock.patch.dict(sys.modules, {"manifest_identity": mock.Mock()}):
                return gate_ci.main(["--repo", "o/r", "--file", str(path)])

    def test_an_accepted_report_exits_zero(self):
        self.assertEqual(
            self._run_cli("**Verdict:** FAIL\n", lambda r, b: (True, "ok")), 0)

    def test_a_REFUSED_report_exits_nonzero(self):
        """The half that matters: a shell caller doing `gate_ci.py … || abort`
        would have shipped the regression undetected."""
        self.assertEqual(
            self._run_cli(PASS_BODY, lambda r, b: (False, "[GATE] REFUSED")), 1)


class HookPathRunsAsTheReposSlot(unittest.TestCase):
    """harmonic-forge#804 preclose: `enforce_gate_ci_on_raw_post.py` calls
    `check_gate_result` in-process, so `main()`'s identity call is never reached;
    the lookups must still run under the repo's slot."""

    def tearDown(self) -> None:
        gate_ci._SLOT_ENV = None

    def test_check_gate_result_sets_the_repos_slot_env_for_its_gh_calls(self) -> None:
        slot_env = {"GH_CONFIG_DIR": "/slots/harmonicarchitect"}
        with mock.patch.object(gate_ci, "_slot_env_for", return_value=slot_env) as resolver:
            gate_ci.check_gate_result("harmonicarchitect/kenekted-platform", "no verdict here")
        resolver.assert_called_once_with("harmonicarchitect/kenekted-platform")
        self.assertEqual(gate_ci._SLOT_ENV, slot_env)

    def test_run_passes_the_slot_env_to_the_subprocess(self) -> None:
        gate_ci._SLOT_ENV = {"GH_CONFIG_DIR": "/slots/x"}
        ok = mock.Mock(returncode=0, stdout="{}", stderr="")
        with mock.patch("subprocess.run", return_value=ok) as run:
            gate_ci._run(["gh", "api", "x"])
        self.assertEqual(run.call_args.kwargs["env"], {"GH_CONFIG_DIR": "/slots/x"})

    def test_an_unregistered_repo_inherits_the_callers_environment(self) -> None:
        self.assertIsNone(gate_ci._slot_env_for("someone/else"))


class RenderPendingTests(unittest.TestCase):
    """harmonic-forge#1066: a PASS on a head still marked Render-Pending is refused."""

    MARKED = "render: pending baselines\n\nRender-Pending: 39013060663\n"

    def test_a_marked_head_is_refused_naming_the_run(self):
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY, run=fake_gh(checks=[check("verify")], message=self.MARKED))
        self.assertFalse(ok)
        self.assertIn("39013060663", msg)
        self.assertIn("lane1-rebase", msg)

    def test_an_unmarked_head_still_passes(self):
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY, run=fake_gh(checks=[check("verify")]))
        self.assertTrue(ok, msg)

    def test_an_unreadable_message_fails_closed(self):
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY, run=fake_gh(checks=[check("verify")], message=""))
        self.assertFalse(ok)
        self.assertIn("could not read", msg)

    def test_a_body_text_line_is_not_a_trailer(self):
        body = "subject\n\nRender-Pending: 1\n\nA closing paragraph that is prose.\n"
        self.assertIsNone(gate_ci.render_pending_from_message(body))

    def test_a_trailer_beside_another_trailer_is_read(self):
        msg = "subject\n\nSigned-off-by: A <a@b>\nRender-Pending: 9\n"
        self.assertEqual(gate_ci.render_pending_from_message(msg), "9")


class PrecloseRegressionTests(unittest.TestCase):
    """The twelve findings the harmonic-forge#504 panel raised against this
    diff, each with the test whose absence let it through."""

    def _report(self, heading_extra="", lead="**Verdict:** PASS\n",
                sha="**Head-SHA:** 0359854\n"):
        return f"## Lane 3 Gate Results — H999{heading_extra}\n\n{lead}{sha}"

    # --- keyed on the body, never on the author's stamp -------------------
    def test_a_gate_report_is_recognised_by_its_heading(self):
        """74 of 98 real gate comments carry no `kind=gate-result` footer, and
        `lane_state.py` scores them from the heading regardless. Keying on the
        flag meant omitting it skipped the check while the state model still
        recorded `gate.pass`."""
        self.assertTrue(gate_ci.looks_like_a_gate_report(self._report()))
        self.assertFalse(gate_ci.looks_like_a_gate_report("## Handoff — H1\n"))

    # --- the verdict comes from the lead, not from anywhere ---------------
    def test_a_per_case_result_line_is_not_the_verdict(self):
        """`**Result:** FAIL on TC4's optional half only; overall PASS.` sat in
        the lead of a PASS report and made the whole thing read FAIL — which
        skipped the CI check entirely."""
        body = ("## Lane 3 Gate Results — H999 — PASS\n\n"
                "**Verdict:** PASS\n**Head-SHA:** 0359854\n\n"
                "### Per-case\n**Result:** FAIL on TC4.\n")
        self.assertEqual(gate_ci.verdict_of(body), "PASS")

    def test_a_real_fail_report_with_per_case_passes_reads_fail(self):
        """hrse#373's genuine FAIL report has per-TC `**Result:** PASS` lines.
        Reading them routed a FAILURE report into the refusal path — the
        'worse than none' outcome this module warns about."""
        body = ("# Lane 3 Gate Results — H373\n\n**Verdict:** FAIL\n\n"
                "### TC1\n**Result:** PASS\n### TC2\n**Result:** PASS\n")
        self.assertEqual(gate_ci.verdict_of(body), "FAIL")

    def test_a_heading_and_lead_that_disagree_are_refused(self):
        body = self._report(heading_extra=" — PASS", lead="**Verdict:** FAIL\n")
        self.assertEqual(gate_ci.verdict_of(body), "CONFLICT")
        ok, msg = gate_ci.check_gate_result("o/r", body, run=failing_run())
        self.assertFalse(ok)
        self.assertIn("DIFFERENT", msg)

    def test_a_hedged_verdict_on_a_gate_report_is_refused(self):
        """`L3P`, `Conditional PASS — 8/9 cases` and `✅ PASS` all satisfy
        `validate_lead`, which requires the LINE and never its content. Each
        derived to None and posted with the CI check silently skipped —
        indistinguishable from a genuine green."""
        for lead in ("**Verdict:** L3P\n",
                     "**Verdict:** Conditional PASS — 8/9 cases\n",
                     "**Verdict:** \u2705 PASS\n"):
            with self.subTest(lead=lead):
                ok, msg = gate_ci.check_gate_result(
                    "o/r", self._report(lead=lead), run=failing_run())
                self.assertFalse(ok, f"{lead!r} slipped through")
                self.assertIn("could not be read", msg)

    # --- required checks only, deduped, paginated -------------------------
    def test_only_required_checks_are_consulted(self):
        """hrse `main`'s tip carries THIRTY runs of a re-dispatched
        `render-and-deploy` dashboard workflow, one `cancelled`. Its only
        required check, `verify`, is green. Reading every run poisoned that SHA
        permanently, and 'fix the failure and re-gate' is unactionable — you
        cannot un-cancel a historical run of an unrelated workflow."""
        state, detail = gate_ci.ci_conclusion(
            "o/r", "abc1234",
            run=fake_gh(checks=[check("verify"),
                                check("render-and-deploy", "cancelled")]),
            required={"verify"})
        self.assertEqual(state, "green", detail)

    def test_without_required_checks_every_check_counts(self):
        """The fallback is the STRICTER direction: unable to establish what is
        required means treat everything as required."""
        state, _ = gate_ci.ci_conclusion(
            "o/r", "abc1234",
            run=fake_gh(checks=[check("verify"),
                                check("render-and-deploy", "cancelled")]))
        self.assertEqual(state, "red")

    def test_a_missing_required_check_is_absent_not_green(self):
        state, msg = gate_ci.ci_conclusion(
            "o/r", "abc1234", run=fake_gh(checks=[check("lint")]),
            required={"verify"})
        self.assertEqual(state, "absent")
        self.assertIn("verify", msg)

    def test_only_the_latest_run_of_each_name_counts(self):
        """`filter=latest` does NOT dedupe — thirty same-named runs came back
        from one request. A historical failure of a workflow that has since
        succeeded is not evidence about this commit."""
        old = check("verify", "failure")
        old["completed_at"] = "2026-09-01T00:00:00Z"
        new = check("verify", "success")
        new["completed_at"] = "2026-09-09T00:00:00Z"
        state, _ = gate_ci.ci_conclusion("o/r", "abc1234",
                                         run=fake_gh(checks=[old, new]))
        self.assertEqual(state, "green")

    def test_newer_queued_rerun_beats_older_completed_success(self):
        old = check("verify", "success")
        old["completed_at"] = "2026-09-01T00:00:00Z"
        queued = {"name": "verify", "status": "queued", "conclusion": None,
                  "created_at": "2026-09-02T00:00:00Z"}
        state, detail = gate_ci.ci_conclusion(
            "o/r", "abc1234", run=fake_gh(checks=[old, queued]), required={"verify"})
        self.assertEqual(state, "pending")
        self.assertIn("verify", detail)

    def test_the_check_run_request_paginates(self):
        """The default page is 30 and hrse's `main` tip already carries exactly
        thirty. `--jq .check_runs` also discarded `total_count`, so truncation
        could not even be detected — the same 'a partial list read as nothing
        failing' error, one level up."""
        seen = []

        def spy(cmd):
            seen.append(cmd)
            return 0, ""
        gate_ci.ci_conclusion("o/r", "abc1234" + "0" * 33, run=spy)  # a full SHA: no resolution call first
        joined = " ".join(seen[0])
        self.assertIn("--paginate", joined)
        self.assertIn("per_page=100", joined)

    # --- the SHA must be current ------------------------------------------
    def test_a_stale_sha_is_refused_even_when_green(self):
        """The original incident plus one push: Lane 3 truthfully gates A which
        is green, a correction pushes B which is red, the report names A."""
        ok, msg = gate_ci.check_gate_result(
            "o/r", self._report(),
            run=fake_gh(checks=[check("verify")],
                        pulls=[{"number": 42, "head": "bbbbbbb"}]))
        self.assertFalse(ok)
        self.assertIn("not the current head", msg)

    def test_a_current_sha_passes(self):
        ok, msg = gate_ci.check_gate_result(
            "o/r", self._report(),
            run=fake_gh(checks=[check("verify")],
                        pulls=[{"number": 42, "head": "0359854"}]))
        self.assertTrue(ok, msg)

    # --- the SHA is where real reports put it -----------------------------
    def test_a_sha_stated_in_the_heading_is_read(self):
        """Real reports write `... at \u0060f09eeeff\u0060` and `... @ \u00603b8c55ec\u0060`
        in the heading. The label-anchored regex alone read a SHA from 0 of 23
        real gate comments, while its docstring claimed it read real reports."""
        for heading in ("## Lane 3 Gate Results — H1739 (resolver, at `f09eeeff`)",
                        "## Lane 3 Gate Results — H1725 (tie-safety, PR #1727 @ `3b8c55ec`)"):
            with self.subTest(heading=heading):
                self.assertIsNotNone(gate_ci.gated_sha(heading + "\n"))


class StackedProbePrTests(unittest.TestCase):
    """harmonic-forge#816: a probe PR stacked on the gated PR must not block a valid PASS, and a
    real correction pushed to the gated PR must still refuse, whatever branch it targets."""

    SHA = "86c52894ea0000000000000000000000000000ff"
    PR_A = {"number": 390, "head": SHA, "ref": "feat/389-x", "base": "main"}
    PROBE = {"number": 391, "head": "58047cb0de1111", "ref": "i389-probe", "base": "feat/389-x"}

    def stale(self, *pulls, branch=None):
        return gate_ci.stale_against_pr("o/r", self.SHA, run=fake_gh(pulls=pulls),
                                        branch=branch)[0]

    def test_a_stacked_probe_is_not_stale(self):
        self.assertFalse(self.stale(self.PR_A, self.PROBE))

    def test_the_gated_pr_itself_heading_past_the_sha_is_still_stale(self):
        moved = dict(self.PR_A, head="99999999aaaa")
        self.assertTrue(self.stale(moved))
        self.assertTrue(self.stale(moved, self.PROBE))

    def test_another_pr_against_main_that_moved_on_is_still_stale(self):
        other = {"number": 7, "head": "12345678bbbb", "ref": "other", "base": "main"}
        self.assertTrue(self.stale(self.PR_A, other))

    def test_a_gated_pr_targeting_a_non_default_branch_still_refuses_its_correction(self):
        """The fail-open the review found: a base-is-not-default filter dropped this PR."""
        moved = {"number": 42, "head": "99999999aaaa", "ref": "feat/2-b", "base": "feat/1-a"}
        self.assertTrue(self.stale(moved))

    def test_a_probe_stacked_on_a_non_default_base_gated_pr_is_ignored(self):
        gated = {"number": 42, "head": self.SHA, "ref": "feat/2-b", "base": "feat/1-a"}
        probe = {"number": 43, "head": "58047cb0de1111", "ref": "probe", "base": "feat/2-b"}
        self.assertFalse(self.stale(gated, probe))

    def test_a_known_gated_branch_considers_only_that_pr(self):
        other = {"number": 7, "head": "12345678bbbb", "ref": "other", "base": "main"}
        self.assertFalse(self.stale(self.PR_A, other, self.PROBE, branch="feat/389-x"))
        moved = dict(self.PR_A, head="99999999aaaa")
        self.assertTrue(self.stale(moved, self.PROBE, branch="feat/389-x"))

    def test_the_gated_pr_stacked_on_another_candidate_is_not_dropped(self):
        """It heads AT the SHA, so it is the gated PR; the probe stacked on it is what is ignored."""
        base_pr = {"number": 41, "head": "0000000000aa", "ref": "feat/1-a", "base": "main"}
        gated = {"number": 42, "head": self.SHA, "ref": "feat/2-b", "base": "feat/1-a"}
        probe = {"number": 43, "head": "58047cb0de1111", "ref": "probe", "base": "feat/2-b"}
        self.assertTrue(self.stale(base_pr, gated, probe))  # the base PR heads elsewhere: strict
        self.assertFalse(self.stale(gated, probe))

    def test_a_mutual_base_cycle_does_not_empty_the_candidates(self):
        a = {"number": 1, "head": "aaaaaaaaaaaa", "ref": "a", "base": "b"}
        b = {"number": 2, "head": "bbbbbbbbbbbb", "ref": "b", "base": "a"}
        self.assertTrue(self.stale(a, b))

    def test_a_pr_is_never_stacked_on_itself(self):
        odd = {"number": 3, "head": "cccccccccccc", "ref": "x", "base": "x"}
        self.assertTrue(self.stale(odd))

    def test_a_branch_that_matches_no_pr_falls_back_to_strict_not_to_passing(self):
        moved = dict(self.PR_A, head="99999999aaaa")
        self.assertTrue(self.stale(moved, branch="feat/renamed"))

class ReadsActionsNotCheckRuns(unittest.TestCase):
    """harmonic-forge#805: a fine-grained PAT cannot read `commits/<sha>/check-runs` (403, no
    permission exists for it), so the gate reads Actions runs and their jobs instead."""

    SHA = "0359854f1234567890abcdef1234567890abcdef"

    def test_no_check_runs_endpoint_is_ever_called(self) -> None:
        seen = []
        inner = fake_gh(checks=[check("verify")])

        def spy(cmd):
            seen.extend(a for a in cmd if a.startswith("repos/"))
            return inner(cmd)

        state, _ = gate_ci.ci_conclusion("o/r", self.SHA, run=spy)
        self.assertEqual(state, "green")
        self.assertFalse([u for u in seen if "check-runs" in u], seen)
        self.assertTrue(any("actions/runs?head_sha=" + self.SHA in u for u in seen), seen)
        self.assertTrue(any("/jobs" in u and "filter=latest" in u for u in seen), seen)

    def test_an_unreadable_jobs_list_is_unknown_not_green(self) -> None:
        state, detail = gate_ci.ci_conclusion(
            "o/r", self.SHA, run=fake_gh(checks=[check("verify")], fail=("/jobs",)))
        self.assertEqual(state, "unknown")
        self.assertIn("jobs", detail)

    def test_a_failed_job_is_red(self) -> None:
        state, detail = gate_ci.ci_conclusion(
            "o/r", self.SHA, run=fake_gh(checks=[check("verify", conclusion="failure")]))
        self.assertEqual(state, "red")
        self.assertIn("verify", detail)

    def test_a_workflow_run_with_no_jobs_is_read_as_a_check_not_ignored(self) -> None:
        """A startup_failure run has no jobs; it must not read as green."""
        broken = {"name": "docs", "status": "completed", "conclusion": "startup_failure"}
        state, detail = gate_ci.ci_conclusion(
            "o/r", self.SHA, run=fake_gh(checks=[check("verify")], bare_runs=[broken]))
        self.assertEqual(state, "red")
        self.assertIn("docs", detail)

    def test_a_queued_run_with_no_jobs_is_pending(self) -> None:
        queued = {"name": "docs", "status": "queued", "conclusion": None}
        state, _ = gate_ci.ci_conclusion(
            "o/r", self.SHA, run=fake_gh(checks=[check("verify")], bare_runs=[queued]))
        self.assertEqual(state, "pending")

    def test_an_abbreviated_sha_is_resolved_to_the_full_sha_before_the_runs_lookup(self) -> None:
        full = "0359854f1234567890abcdef1234567890abcdef"
        calls = []
        inner = fake_gh(checks=[check("verify")])

        def run(cmd):
            url = next((a for a in cmd if a.startswith("repos/")), "")
            calls.append(url)
            if url.endswith("/commits/0359854"):
                return 0, full
            return inner(cmd)

        state, _ = gate_ci.ci_conclusion("o/r", "0359854", run=run)
        self.assertEqual(state, "green")
        self.assertTrue(any(f"head_sha={full}" in u for u in calls), calls)

    def test_an_unresolvable_abbreviated_sha_is_unknown_not_absent(self) -> None:
        state, _ = gate_ci.ci_conclusion("o/r", "0359854", run=lambda cmd: (1, "gh: not found"))
        self.assertEqual(state, "unknown")

    def test_a_sha_with_no_workflow_runs_is_absent(self) -> None:
        state, _ = gate_ci.ci_conclusion("o/r", self.SHA, run=fake_gh(checks=[]))
        self.assertEqual(state, "absent")



class VisibleTextVerdictTests(unittest.TestCase):
    """harmonic-forge#1103 reforge: `verdict_of` and `looks_like_a_gate_report`
    read only the visible text (`markdown_strip.visible_text`)."""

    PRIOR = "```\n## Lane 3 Gate Results — H1 — FAIL\n**Verdict:** FAIL\n```\n"
    REAL = "## Lane 3 Gate Results — H1 — PASS\n**Verdict:** PASS\n"

    def test_a_fenced_fail_above_a_real_pass_reads_pass(self):
        self.assertEqual(gate_ci.verdict_of(self.PRIOR + "\n" + self.REAL), "PASS")

    def test_a_fenced_pass_alone_has_no_verdict(self):
        body = "```\n" + self.REAL + "```\n"
        self.assertIsNone(gate_ci.verdict_of(body))
        self.assertFalse(gate_ci.looks_like_a_gate_report(body))

    def test_a_tilde_fenced_pass_alone_has_no_verdict(self):
        body = "~~~\n" + self.REAL + "~~~\n"
        self.assertIsNone(gate_ci.verdict_of(body))


class RegressionFixTests(unittest.TestCase):
    """harmonic-forge#1103 reforge regressions: a fenced gate heading must
    still RUN the CI check, and the authorizing read judges one snapshot with
    every visible check before `absent`."""

    REAL = "## Lane 3 Gate Results — H1 — PASS\n**Verdict:** PASS\n**Head-SHA:** " + "a" * 40 + "\n"

    def _assert_runs_and_refuses(self, body):
        for checks in ([check("verify", "failure")], []):
            ok, msg = gate_ci.check_gate_result("o/r", body, run=fake_gh(checks=checks))
            self.assertNotIn("not a gate report", msg)
            self.assertFalse(ok, msg)

    def test_a_tilde_fenced_pass_runs_the_ci_check(self):
        self._assert_runs_and_refuses("~~~\n" + self.REAL + "~~~\n")

    def test_a_four_backtick_fence_around_a_fence_runs_the_ci_check(self):
        self._assert_runs_and_refuses("````\n```\n" + self.REAL + "```\n````\n")

    def test_unprotected_verify_missing_lint_red_is_red_not_absent(self):
        state, detail = gate_ci.authorizing_conclusion(
            "o/r", "a" * 40, set(), run=fake_gh(checks=[check("lint", "failure")]))
        self.assertEqual(state, "red", detail)

    def test_one_snapshot_of_check_runs(self):
        inner = fake_gh(checks=[check("lint"), check("verify")])
        calls = []

        def run(cmd):
            url = next((a for a in cmd if a.startswith("repos/")), "")
            if "/actions/runs?" in url:
                calls.append(url)
                if len(calls) > 1:
                    return 0, ""
            return inner(cmd)
        state, detail = gate_ci.authorizing_conclusion("o/r", "a" * 40, set(), run=run)
        self.assertEqual(len(calls), 1)
        self.assertEqual(state, "green", detail)


def status(context, state="success", creator="github-actions[bot]",
           updated_at="2026-11-07T19:09:37Z"):
    return {"context": context, "state": state, "creator": creator, "updated_at": updated_at}


class StatusChecks(unittest.TestCase):
    """harmonic-forge#1283: a required context satisfied by a commit status."""

    SHA = "a" * 40
    REQ = {"verify", "ui-approval"}

    def _judge(self, required=None, **kw):
        kw.setdefault("checks", [check("verify")])
        return gate_ci.authorizing_conclusion(
            "o/r", self.SHA, self.REQ if required is None else required,
            run=fake_gh(required=self.REQ, **kw))

    def test_required_status_from_actions_bot_is_green(self):
        state, detail = self._judge(statuses=[status("ui-approval")])
        self.assertEqual(state, "green", detail)
        self.assertIn("ui-approval:success", detail)

    def test_status_from_user_token_is_ignored(self):
        state, detail = self._judge(statuses=[status("ui-approval", creator="vitalharmony")])
        self.assertEqual(state, "absent", detail)
        self.assertIn("ui-approval", detail)

    def test_older_bot_status_behind_newer_user_status_is_green(self):
        state, detail = self._judge(statuses=[
            status("ui-approval", "failure", creator="vitalharmony"),
            status("ui-approval", "success")])
        self.assertEqual(state, "green", detail)

    def test_failure_and_error_status_are_red(self):
        for raw in ("failure", "error"):
            with self.subTest(state=raw):
                state, detail = self._judge(statuses=[status("ui-approval", raw)])
                self.assertEqual(state, "red", detail)

    def test_pending_status_is_pending(self):
        state, detail = self._judge(statuses=[status("ui-approval", "pending")])
        self.assertEqual(state, "pending", detail)

    def test_newest_status_per_context_wins(self):
        state, detail = self._judge(statuses=[
            status("ui-approval", "failure", updated_at="2026-11-07T20:00:00Z"),
            status("ui-approval", "success", updated_at="2026-11-07T19:00:00Z")])
        self.assertEqual(state, "red", detail)

    def test_unreadable_status_is_unknown(self):
        state, detail = self._judge(fail=("/statuses",))
        self.assertEqual(state, "unknown", detail)

    def test_unreadable_status_with_red_job_is_red(self):
        state, detail = self._judge(checks=[check("verify", "failure")], fail=("/statuses",))
        self.assertEqual(state, "red", detail)

    def test_unreadable_status_with_unrequired_red_job_is_unknown(self):
        """Pass 1 survivor: only a red REQUIRED job makes a failed read red."""
        state, detail = self._judge(checks=[check("verify"), check("lint", "failure")],
                                    fail=("/statuses",))
        self.assertEqual(state, "unknown", detail)
        state, detail = self._judge(
            checks=[check("verify")], fail=("/statuses",),
            bare_runs=[{"name": "ui-approval", "status": "completed", "conclusion": "cancelled"}])
        self.assertEqual(state, "unknown", detail)

    def test_unreadable_status_with_required_red_and_unrequired_pending_is_red(self):
        state, detail = self._judge(
            checks=[check("verify", "failure"), check("lint", "in_progress", status="in_progress")],
            fail=("/statuses",))
        self.assertEqual(state, "red", detail)

    def test_cancelled_jobless_run_does_not_hide_status(self):
        state, detail = self._judge(
            # started_at after the status's updated_at, so _latest_per_name would
            # pick the run if the replacement did not drop it (pass 1 survivor).
            bare_runs=[{"name": "ui-approval", "status": "completed", "conclusion": "cancelled",
                        "started_at": "2026-11-07T19:10:00Z"}],
            statuses=[status("ui-approval", updated_at="2026-11-07T19:09:37Z")])
        self.assertEqual(state, "green", detail)

    def test_red_jobless_run_without_status_stays_red(self):
        state, detail = self._judge(
            bare_runs=[{"name": "ui-approval", "status": "completed",
                        "conclusion": "startup_failure"}])
        self.assertEqual(state, "red", detail)

    def test_no_status_read_when_jobs_cover_required(self):
        inner = fake_gh(checks=[check("verify"), check("ui-approval")], required=self.REQ)

        def run(cmd):
            url = next((a for a in cmd if a.startswith("repos/")), "")
            if "/statuses" in url:
                raise AssertionError("statuses read although jobs cover every required name")
            return inner(cmd)
        state, detail = gate_ci.authorizing_conclusion("o/r", self.SHA, self.REQ, run=run)
        self.assertEqual(state, "green", detail)

    def test_unprotected_repo_reads_no_status(self):
        """AC8: on the DEFAULT_REQUIRED_CHECKS fallback, a bot `verify` status
        alone never satisfies the gate."""
        state, detail = gate_ci.authorizing_conclusion(
            "o/r", self.SHA, set(),
            run=fake_gh(checks=[check("lint")], required=None, statuses=[status("verify")]))
        self.assertEqual(state, "absent", detail)


class LaneTokenRequiredChecksTests(unittest.TestCase):
    """harmonic-forge#1396 amendment: under a lane's fine-grained token (no
    Administration) the protection read is 403, and `required_checks` reads the
    same contexts from `branches/<b>`. Every verdict must equal the admin read's."""

    FORBIDDEN = ('{"message":"Resource not accessible by personal access token","status":"403"}'
                 "gh: Resource not accessible by personal access token (HTTP 403)")

    def _run(self, credential, protection, checks):
        """`protection`: a list of contexts, "unprotected", or "unreadable"."""
        inner = fake_gh(checks=checks)

        def run(cmd):
            url = next((a for a in cmd if a.startswith("repos/")), "")
            if url.endswith("/protection"):
                if credential == "lane":
                    return 1, self.FORBIDDEN
                if protection == "unprotected":
                    return 1, "gh: Branch not protected (HTTP 404)"
                if protection == "unreadable":
                    return 1, "gh: HTTP 502"
                return 0, json.dumps(protection)
            if re.fullmatch(r"repos/[^/]+/[^/]+/branches/[^/]+", url):
                if protection == "unreadable":
                    return 1, "gh: HTTP 502"
                if protection == "unprotected":
                    return 0, json.dumps({"protected": False, "contexts": None})
                return 0, json.dumps({"protected": True, "contexts": protection})
            return inner(cmd)
        return run

    SCENARIOS = {
        "green": (["verify"], [check("verify")]),
        "red": (["verify"], [check("verify", "failure")]),
        "pending": (["verify"], [check("verify", None, "in_progress")]),
        "missing required context": (["verify", "ui-approval"], [check("verify")]),
        "unprotected branch": ("unprotected", [check("verify")]),
        "unreadable": ("unreadable", [check("verify")]),
    }

    def test_lane_token_verdicts_equal_the_admin_reads(self):
        for name, (protection, checks) in self.SCENARIOS.items():
            with self.subTest(name):
                verdicts = {}
                for credential in ("admin", "lane"):
                    run = self._run(credential, protection, checks)
                    required = gate_ci.required_checks("o/r", run=run)
                    state = (gate_ci.ci_conclusion("o/r", "abc1234", run=run, required=required)[0]
                             if required is not None else "unreadable")
                    verdicts[credential] = (required, state)
                self.assertEqual(verdicts["admin"], verdicts["lane"], name)

    def test_a_protected_branch_with_omitted_contexts_is_unreadable(self):
        # Preclose pass 2: never an empty required set, which reads green.
        for body in ('{"protected": true, "contexts": null}', '{"protected": true}'):
            with self.subTest(body):
                def run(cmd, body=body):
                    if cmd[2].endswith("/protection"):
                        return 1, self.FORBIDDEN
                    return 0, body
                self.assertIsNone(gate_ci.required_checks("o/r", run=run))

    def test_a_lane_token_that_cannot_read_the_branch_is_unreadable(self):
        def run(cmd):
            return 1, self.FORBIDDEN
        self.assertIsNone(gate_ci.required_checks("o/r", run=run))

    def test_a_malformed_branch_body_is_unreadable(self):
        for body in ("", "null", "[]", '{"protected": "yes"}', '{"protected": true, "contexts": [1]}'):
            with self.subTest(body):
                def run(cmd, body=body):
                    if cmd[2].endswith("/protection"):
                        return 1, self.FORBIDDEN
                    return 0, body
                self.assertIsNone(gate_ci.required_checks("o/r", run=run))


class PostMergeReadonlyTests(unittest.TestCase):
    """harmonic-forge#1495: a Tier R PASS at an ancestor of `main` whose AE carried
    F1494's claim. `check_gate_result` takes the claim as a keyword; the AE-and-
    sweep read that produces it is `post_lane_discussion`'s and is tested there."""

    SHA = PASS_BODY.split("Head-SHA:** ")[1].split("\n")[0].strip()
    CLAIM = "hrse#2855 TC1: read-only against main, nothing to build"

    def gate(self, claim=CLAIM, ack=None, **fixture):
        fixture.setdefault("compare_status", "ahead")
        return gate_ci.check_gate_result(
            "o/r", PASS_BODY, run=fake_gh(**fixture),
            ack_no_pr_required=ack, post_merge_readonly=claim)

    def test_an_ancestor_that_is_not_the_tip_posts_with_the_claim(self):
        """TC1: main has moved on (`main_tip` is another SHA); the claim stands in
        for the acknowledgment and the main-tip condition."""
        ok, msg = self.gate(main_tip="a" * 40)
        self.assertTrue(ok, msg)
        self.assertIn("post-merge-read-only", msg)
        self.assertIn(self.CLAIM, msg)
        self.assertNotIn("no-pr-override", msg)

    def test_the_tip_itself_is_on_main(self):
        ok, msg = self.gate(compare_status="identical")
        self.assertTrue(ok, msg)

    def test_a_closed_merge_pr_does_not_block_it(self):
        ok, msg = self.gate(pulls=[{"number": 2106, "state": "closed", "head": "b" * 40}])
        self.assertTrue(ok, msg)

    def test_a_skipped_required_check_counts_as_cannot_run(self):
        ok, msg = self.gate(checks=[check("verify", "skipped")], required={"verify"})
        self.assertTrue(ok, msg)

    def test_no_claim_refuses_with_the_unchanged_message(self):
        """TC2."""
        ok, msg = self.gate(claim=None)
        self.assertFalse(ok)
        self.assertIn("CI has not completed", msg)

    def test_an_open_pr_containing_the_sha_refuses(self):
        """TC4."""
        ok, msg = self.gate(pulls=[{"number": 7, "state": "open", "head": self.SHA}])
        self.assertFalse(ok)
        self.assertNotIn("post-merge-read-only", msg)

    def test_a_sha_not_on_main_or_an_unreadable_compare_refuses(self):
        """TC5: `behind` and `diverged` are not ancestors, and a failed call is
        never read as 'on main'."""
        for status in ("behind", "diverged", "", None):
            with self.subTest(status=status):
                ok, msg = self.gate(compare_status=status)
                self.assertFalse(ok)
                self.assertIn("CI has not completed", msg)

    def test_an_unreadable_open_pr_lookup_refuses(self):
        ok, msg = self.gate(fail=("/pulls",))
        self.assertFalse(ok)

    def test_red_pending_and_unread_ci_still_refuse(self):
        for label, fixture in (
                ("red", dict(checks=[check("verify", "failure")], required={"verify"})),
                ("pending", dict(checks=[check("verify", None, "in_progress")], required={"verify"})),
                ("unread", dict(fail=("/actions/runs",)))):
            with self.subTest(label):
                ok, msg = self.gate(**fixture)
                self.assertFalse(ok)
                self.assertNotIn("post-merge-read-only", msg)

    def test_an_acknowledgment_alongside_the_claim_leaves_the_tip_route_in_charge(self):
        """TC6: with `ack_no_pr_required` the existing tip-plus-ack branch alone
        decides. At the tip it posts as a no-pr-override; past the tip it refuses
        even though the claim and the ancestry would have admitted it."""
        ok, msg = self.gate(ack="migration on main", main_tip=self.SHA)
        self.assertTrue(ok, msg)
        self.assertIn("no-pr-override", msg)
        ok, msg = self.gate(ack="migration on main", main_tip="a" * 40)
        self.assertFalse(ok)
        self.assertNotIn("post-merge-read-only", msg)

    def test_the_tip_plus_ack_route_is_unchanged_without_the_claim(self):
        """TC10's gate_ci half."""
        ok, msg = gate_ci.check_gate_result(
            "o/r", PASS_BODY, run=fake_gh(main_tip=self.SHA),
            ack_no_pr_required="hrse#2095 production backfill, no PR")
        self.assertTrue(ok, msg)
        self.assertIn("no-pr-override", msg)

    def test_sha_is_on_main_reads_only_ahead_and_identical(self):
        for status, expected in (("ahead", True), ("identical", True), ("behind", False),
                                 ("diverged", False), ("", False)):
            with self.subTest(status):
                self.assertIs(gate_ci.sha_is_on_main("o/r", self.SHA, run=fake_gh(compare_status=status)), expected)
        self.assertIsNone(gate_ci.sha_is_on_main("o/r", self.SHA, run=fake_gh()))

    def test_the_claim_reader_ignores_a_fenced_line_and_an_empty_reason(self):
        line = "**Post-merge read-only:** why\n"
        self.assertEqual(gate_ci.merged_readonly_lines("AE\n" + line), ["why"])
        self.assertEqual(gate_ci.merged_readonly_lines("AE\n```\n" + line + "```\n"), [])
        self.assertEqual(gate_ci.merged_readonly_lines("AE\n**Post-merge read-only:**   \n"), [])


class WhereACallerLooksTests(unittest.TestCase):
    """harmonic-forge#1870: `merge-record` cannot be green while the PASS it
    waits for is being posted, and no PR-head status exists on a main commit."""

    SHA = "a" * 40

    def names(self, *required, **kw):
        return gate_ci.required_checks("o/r", run=fake_gh(required=required), **kw)

    def test_each_place_drops_only_what_is_not_due_there(self):
        every = ("verify", "merge-record", "ui-approval")
        self.assertEqual(self.names(*every, at="gate"), {"verify", "ui-approval"})
        self.assertEqual(self.names(*every, at="merge"), set(every))
        self.assertEqual(self.names(*every, at="main"), {"verify"})
        self.assertEqual(self.names(*every), self.names(*every, at="gate"))

    def test_an_unknown_place_raises(self):
        for at in ("", "head", None):
            with self.subTest(at=at), self.assertRaises(ValueError):
                self.names("verify", at=at)

    def test_unreadable_and_nothing_required_stay_apart(self):
        for at in ("gate", "merge", "main"):
            with self.subTest(at=at):
                self.assertIsNone(gate_ci.required_checks("o/r", run=failing_run(), at=at))
                self.assertEqual(gate_ci.required_checks(
                    "o/r", run=failing_run(out="gh: Branch not protected (HTTP 404)"), at=at), set())

    def test_a_pass_posts_while_merge_record_is_pending(self):
        ok, msg = gate_ci.check_gate_result("o/r", PASS_BODY, run=fake_gh(
            checks=[check("verify")], required=("verify", "merge-record"),
            statuses=[{"context": "merge-record", "state": "pending", "creator": "github-actions[bot]",
                       "updated_at": "2026-12-27T00:00:00Z"}]))
        self.assertTrue(ok, msg)

    def test_the_workflows_own_runs_are_never_read(self):
        """Every comment starts one, so each would cost a call to read."""
        runs = [{"id": 1, "name": "ci", "status": "completed", "conclusion": "success",
                 "path": ".github/workflows/ci.yml"}]
        runs += [{"id": n, "name": "merge-record", "status": "completed", "conclusion": "success",
                  "path": gate_ci.MERGE_RECORD_WORKFLOW} for n in range(2, 32)]
        answer, calls = fake_gh(runs_listed=runs, jobs_by_id={1: [check("verify")]}), []

        def run(cmd):
            calls.append(" ".join(cmd))
            return answer(cmd)

        self.assertEqual(gate_ci.ci_conclusion("o/r", self.SHA, run=run, required={"verify"})[0], "green")
        self.assertEqual({re.search(r"/runs/(\d+)/", c).group(1) for c in calls if "/jobs" in c}, {"1"})


class NewestMainRunTests(unittest.TestCase):
    """harmonic-forge#2059: the newest finished run on `main`, in two calls."""

    OLD, NEW = "a" * 40, "b" * 40

    def wf(self, run_id, sha, event="schedule", days=0, **more):
        started = datetime.now(timezone.utc) - timedelta(days=days)
        return {"id": run_id, "name": "ci", "status": "completed", "conclusion": "success", "event": event,
                "path": ".github/workflows/ci.yml", "head_sha": sha,
                "started_at": started.strftime("%Y-%m-%dT%H:%M:%SZ"), **more}

    def read(self, listed, jobs, required=frozenset({"verify"})):
        """`listed`: the runs, newest first, or raw text, or None for a 404.
        `jobs`: {run id: jobs, or raw text, or None for a failed read}."""
        self.calls = []

        def answer(value):
            if value is None:
                return 1, "gh: Not Found (HTTP 404)"
            return 0, value if isinstance(value, str) else "".join(json.dumps(v) + "\n" for v in value)

        def run(cmd):
            url = next(a for a in cmd if a.startswith("repos/"))
            self.calls.append(url)
            if "/actions/workflows/ci.yml/runs?" in url:
                # The whole command: a fake that reads only the URL passes a broken --jq.
                self.assertEqual(cmd, [
                    "gh", "api",
                    "repos/o/r/actions/workflows/ci.yml/runs?branch=main&status=completed&per_page=100", "--jq",
                    ".workflow_runs[] | {id, name, status, conclusion, event, path, head_sha, "
                    "started_at: .run_started_at}"])
                return answer(listed)
            run_id = int(url.split("/runs/")[1].split("/")[0])
            self.assertEqual(cmd, ["gh", "api", "--paginate",
                                   f"repos/o/r/actions/runs/{run_id}/jobs?per_page=100&filter=latest",
                                   "--jq", ".jobs[]"])
            return answer(jobs[run_id])

        return gate_ci.newest_main_conclusion("o/r", set(required), run=run)

    def verify(self, conclusion):
        return [{"name": "verify", "status": "completed", "conclusion": conclusion},
                {"name": "integration", "status": "completed", "conclusion": "failure"}]

    def test_the_newest_run_answers_in_two_calls(self):
        runs = [self.wf(2, self.NEW), self.wf(1, self.OLD)]
        for conclusion, state in (("failure", "red"), ("success", "green"), ("cancelled", "red"),
                                  ("timed_out", "red"), ("action_required", "red"), ("neutral", "green")):
            with self.subTest(conclusion=conclusion):
                sha, got, detail = self.read(runs, {2: self.verify(conclusion), 1: self.verify("success")})
                self.assertEqual((sha, got, detail), (self.NEW, state, f"verify:{conclusion}"))
                self.assertEqual(len(self.calls), 2)

    def test_a_newer_green_run_answers_for_an_older_red_one(self):
        runs = [self.wf(2, self.NEW), self.wf(1, self.OLD)]
        self.assertEqual(self.read(runs, {2: self.verify("success"), 1: self.verify("failure")})[:2],
                         (self.NEW, "green"))

    def test_a_pull_request_run_is_skipped(self):
        forks = [self.wf(n, self.NEW, event="pull_request") for n in range(10, 40)]
        got = self.read([*forks, self.wf(1, self.OLD, event="push")], {1: self.verify("failure")})
        self.assertEqual(got[:2], (self.OLD, "red"))

    def test_no_answer_when_there_is_no_run_to_judge(self):
        no_sha, no_id, no_event = self.wf(1, self.OLD), self.wf(1, self.OLD), self.wf(1, self.OLD)
        del no_sha["head_sha"], no_id["id"], no_event["event"]
        no_start = self.wf(1, self.OLD, started_at=None)
        for listed in (None, [], "not json", "[1]", "7", [no_sha], [no_id], [no_event], [no_start], [self.wf(1, None)],
                       [self.wf(1, "")], [self.wf(None, self.OLD)], [self.wf(1, self.OLD, event="pull_request")]):
            with self.subTest(listed=listed):
                self.assertIsNone(self.read(listed, {}))
                self.assertEqual(len(self.calls), 1)

    def test_a_run_older_than_a_week_gives_no_answer(self):
        """GitHub still lists the runs of a deleted or unused workflow. hrse's
        daily run has left a 48-hour gap, so a few days old still answers."""
        for days, answers in ((3, True), (6, True), (8, False), (400, False)):
            with self.subTest(days=days):
                got = self.read([self.wf(1, self.OLD, days=days)], {1: self.verify("failure")})
                self.assertEqual(got and got[:2], (self.OLD, "red") if answers else None)
                self.assertEqual(len(self.calls), 2 if answers else 1)

    def test_a_run_whose_jobs_cannot_be_read_is_unknown_never_no_answer(self):
        for jobs in (None, "not json", "7"):
            with self.subTest(jobs=jobs):
                self.assertEqual(self.read([self.wf(1, self.OLD)], {1: jobs})[:2], (self.OLD, "unknown"))

    def test_a_run_without_the_required_check_gives_no_answer(self):
        broken = self.wf(1, self.OLD, conclusion="startup_failure")
        other = [{"name": "lint", "status": "completed", "conclusion": "success"}]
        # A skipped job is in the list and never ran; `stale` and None are no verdict either.
        for jobs in ([], other, self.verify("skipped"), self.verify("stale"), self.verify(None)):
            with self.subTest(jobs=jobs):
                self.assertIsNone(self.read([broken], {1: jobs}))

    def test_nothing_is_read_without_one_declared_workflow(self):
        for required in (set(), {"other"}, {"verify", "other"}):
            with self.subTest(required=required):
                self.assertIsNone(self.read([self.wf(1, self.OLD)], {1: self.verify("success")}, required))
                self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
