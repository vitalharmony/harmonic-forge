#!/usr/bin/env python3
"""Tests for report_red_main.py (harmonic-forge#566).

`run=`/`sha=` are injected everywhere -- no test reaches `gh api`.
"""

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import report_red_main as m  # noqa: E402


def green_run(cmd):
    joined = " ".join(cmd)
    if "commits/main" in joined:
        return 0, "deadbeef00000000000000000000000000000000\n"
    if "protection" in joined:
        return 0, "null"
    if "actions/runs?" in joined:  # harmonic-forge#805: Actions runs, then jobs
        return 0, json.dumps({"id": 1, "name": "ci", "status": "completed", "conclusion": "success"}) + "\n"
    if "/jobs" in joined:
        return 0, json.dumps({"name": "verify", "status": "completed",
                              "conclusion": "success"}) + "\n"
    return 1, "unexpected call"


def red_run(cmd):
    joined = " ".join(cmd)
    if "commits/main" in joined:
        return 0, "cafebabe00000000000000000000000000000000\n"
    if "protection" in joined:
        return 0, "null"
    if "actions/runs?" in joined:  # harmonic-forge#805: Actions runs, then jobs
        return 0, json.dumps({"id": 1, "name": "ci", "status": "completed", "conclusion": "success"}) + "\n"
    if "/jobs" in joined:
        return 0, json.dumps({"name": "verify", "status": "completed",
                              "conclusion": "failure"}) + "\n"
    return 1, "unexpected call"


def unreachable_run(cmd):
    return 1, "connection refused"


def unprotected_dependabot_noise_run(cmd):
    """No branch protection (protection -> 404-shaped null), and the only
    check run on the commit is an unrelated failing Dependabot job --
    live-reproduced against vitalharmony/cymagraph-infra's real main tip."""
    joined = " ".join(cmd)
    if "commits/main" in joined:
        return 0, "b581e1f500000000000000000000000000000000\n"
    if "protection" in joined:
        return 0, "null"
    if "actions/runs?" in joined:  # harmonic-forge#805: Actions runs, then jobs
        return 0, json.dumps({"id": 1, "name": "ci", "status": "completed", "conclusion": "success"}) + "\n"
    if "/jobs" in joined:
        return 0, json.dumps({"name": "Dependabot", "status": "completed",
                              "conclusion": "failure"}) + "\n"
    return 1, "unexpected call"


class CheckRepoTests(unittest.TestCase):
    def test_a_green_main_reports_nothing(self):
        self.assertIsNone(m.check_repo("vitalharmony/hrse", run=green_run))

    def test_a_red_main_reports_sha_and_detail(self):
        result = m.check_repo("vitalharmony/hrse", run=red_run)
        self.assertIsNotNone(result)
        sha, detail = result
        self.assertTrue(sha.startswith("cafebabe"))
        self.assertIn("verify:failure", detail)

    def test_an_unreachable_api_reports_nothing_not_red(self):
        """AC5: unreachable GitHub must never read as a red main."""
        self.assertIsNone(m.check_repo("vitalharmony/hrse", run=unreachable_run))

    def test_a_missing_sha_reports_nothing(self):
        def no_sha_run(cmd):
            return 1, "not found"
        self.assertIsNone(m.check_repo("vitalharmony/hrse", run=no_sha_run))

    def test_an_unprotected_branch_does_not_read_dependabot_noise_as_red(self):
        """Preclose finding, live-reproduced against cymagraph-infra's real
        main tip: an unprotected branch must not fall back to treating
        EVERY check run as required. Without DEFAULT_REQUIRED_CHECKS, an
        unrelated failing Dependabot run reads as a red main."""
        self.assertIsNone(m.check_repo("vitalharmony/cymagraph-infra",
                                       run=unprotected_dependabot_noise_run))


class PrHeadStatusTests(unittest.TestCase):
    """harmonic-forge#1870: `merge-record` and `ui-approval` are written on a
    PR's head, so a commit of main never has them and is not red for it."""

    def test_a_green_main_is_not_red_for_a_pr_head_status(self):
        def run(cmd):
            joined = " ".join(cmd)
            if "protection" in joined:
                return 0, json.dumps(["verify", "merge-record", "ui-approval"])
            return (0, "") if "/statuses" in joined else green_run(cmd)

        with mock.patch.object(m.gate_ci, "ci_conclusion", wraps=m.gate_ci.ci_conclusion) as judged:
            self.assertIsNone(m.check_repo("vitalharmony/hrse", run=run))
            self.assertEqual(m._read_repo("vitalharmony/hrse", run)[1], "green")
        self.assertEqual([call.kwargs["required"] for call in judged.call_args_list], [{"verify"}] * 2)

    def test_a_failed_verify_is_red_with_those_names_required(self):
        def run(cmd):
            joined = " ".join(cmd)
            if "protection" in joined:
                return 0, json.dumps(["verify", "merge-record", "ui-approval"])
            return (0, "") if "/statuses" in joined else red_run(cmd)

        self.assertIn("verify:failure", m.check_repo("vitalharmony/hrse", run=run)[1])
        self.assertEqual(m._read_repo("vitalharmony/hrse", run)[1], "red")


class NewestRunTests(unittest.TestCase):
    """harmonic-forge#2059: hrse's shape. The tip carries many runs and no
    `verify`; the scheduled run on an older commit has one."""

    TIP, JUDGED = "d" * 40, "e" * 40

    def hrse(self, conclusion="failure", workflow=0, jobs=0, days=0):
        self.calls = []
        started = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def run(cmd):
            url = next(a for a in cmd if a.startswith("repos/"))
            self.calls.append(url)
            if "protection" in url:
                return 0, json.dumps(["verify"])
            if url.endswith("commits/main"):
                return 0, self.TIP + "\n"
            if "/actions/workflows/ci.yml/runs?" in url:
                return workflow, json.dumps({"id": 7, "name": "CI", "status": "completed", "event": "schedule",
                                             "path": ".github/workflows/ci.yml", "head_sha": self.JUDGED,
                                             "started_at": started}) + "\n"
            if "actions/runs?" in url:
                return 0, "".join(json.dumps({"id": n, "name": "comment", "status": "completed",
                                              "conclusion": "success"}) + "\n" for n in range(100, 140))
            if "/runs/7/jobs" in url:
                return jobs, json.dumps({"name": "verify", "status": "completed", "conclusion": conclusion}) + "\n"
            return 0, json.dumps({"name": "note", "status": "completed", "conclusion": "success"}) + "\n"

        return run

    def test_ac1_a_red_scheduled_run_is_reported_with_its_own_commit(self):
        self.assertEqual(m.check_repo("vitalharmony/hrse", run=self.hrse()), (self.JUDGED, "verify:failure"))
        self.assertEqual(m._read_repo("vitalharmony/hrse", self.hrse()), (self.JUDGED, "red", "verify:failure"))

    def test_ac2_two_calls_after_the_required_checks_however_many_runs_the_tip_has(self):
        for conclusion, state in (("failure", "red"), ("success", "green")):
            with self.subTest(conclusion=conclusion):
                got = m._read_repo("vitalharmony/hrse", self.hrse(conclusion))
                self.assertEqual(got, (self.JUDGED, state, f"verify:{conclusion}"))
                self.assertEqual(len([url for url in self.calls if "protection" not in url]), 2, self.calls)

    def test_a_repo_without_that_workflow_is_read_at_its_tip(self):
        # The second: GitHub still lists a deleted workflow's old runs. The
        # third: `verify` moved, and the one left behind is skipped on `main`.
        for shape in ({"workflow": 1}, {"days": 8}, {"conclusion": "skipped"}):
            with self.subTest(shape=shape):
                head, state, detail = m._read_repo("vitalharmony/hrse", self.hrse(**shape))
                self.assertEqual((head, state), (self.TIP, "absent"))
                self.assertIn("verify", detail)

    def test_unreadable_jobs_are_unknown_and_the_tip_is_not_read_instead(self):
        run = self.hrse(jobs=1)
        self.assertEqual(m._read_repo("vitalharmony/hrse", run)[:2], (self.JUDGED, "unknown"))
        self.assertFalse([url for url in self.calls if "commits/main" in url or "actions/runs?" in url])

    def test_an_explicit_commit_is_the_one_judged(self):
        run = self.hrse()
        with mock.patch.object(m.gate_ci, "ci_conclusion", return_value=("red", "verify:failure")) as judged:
            self.assertEqual(m.check_repo("vitalharmony/hrse", run=run, sha=self.TIP), (self.TIP, "verify:failure"))
        self.assertEqual(judged.call_args.args[1], self.TIP)
        self.assertFalse([url for url in self.calls if "workflows" in url])


class CheckAllTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmpdir.name) / "main-ci-status.json"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_ac1_a_red_repo_is_reported(self):
        reports = m.check_all({"vitalharmony/hrse": "H"}, run=red_run,
                              state_path=self.state_path)
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["repo"], "vitalharmony/hrse")

    def test_ac2_the_report_names_the_merge_commit_and_failing_checks(self):
        reports = m.check_all({"vitalharmony/hrse": "H"}, run=red_run,
                              state_path=self.state_path)
        self.assertTrue(reports[0]["sha"].startswith("cafebabe"))
        self.assertIn("verify:failure", reports[0]["detail"])

    def test_a_green_repo_is_never_reported(self):
        reports = m.check_all({"vitalharmony/hrse": "H"}, run=green_run,
                              state_path=self.state_path)
        self.assertEqual(reports, [])

    def test_ac3_an_unchanged_red_does_not_repeat(self):
        first = m.check_all({"vitalharmony/hrse": "H"}, run=red_run,
                            state_path=self.state_path)
        second = m.check_all({"vitalharmony/hrse": "H"}, run=red_run,
                             state_path=self.state_path)
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])

    def test_ac3_a_new_red_sha_after_a_prior_red_reports_again(self):
        m.check_all({"vitalharmony/hrse": "H"}, run=red_run,
                    state_path=self.state_path)

        def different_red_run(cmd):
            joined = " ".join(cmd)
            if "commits/main" in joined:
                return 0, "1111111100000000000000000000000000000000\n"
            if "protection" in joined:
                return 0, "null"
            if "actions/runs?" in joined:  # harmonic-forge#805: Actions runs, then jobs
                return 0, json.dumps({"id": 1, "name": "ci", "status": "completed", "conclusion": "success"}) + "\n"
            if "/jobs" in joined:
                return 0, json.dumps({"name": "verify", "status": "completed",
                                      "conclusion": "failure"}) + "\n"
            return 1, "unexpected"

        second = m.check_all({"vitalharmony/hrse": "H"}, run=different_red_run,
                             state_path=self.state_path)
        self.assertEqual(len(second), 1)
        self.assertTrue(second[0]["sha"].startswith("1111111"))

    def test_ac3_a_red_that_recovers_then_reports_again_if_it_goes_red(self):
        m.check_all({"vitalharmony/hrse": "H"}, run=red_run,
                    state_path=self.state_path)
        recovered = m.check_all({"vitalharmony/hrse": "H"}, run=green_run,
                                state_path=self.state_path)
        self.assertEqual(recovered, [])
        # Same red sha as before, but the repo had gone green in between --
        # a real re-occurrence, not a stale duplicate.
        again = m.check_all({"vitalharmony/hrse": "H"}, run=red_run,
                            state_path=self.state_path)
        self.assertEqual(len(again), 1)

    def test_ac3_a_transient_unknown_between_two_reds_does_not_re_report(self):
        """Preclose finding: a non-terminal reading (unknown/pending/absent)
        must never overwrite the stored 'red' memory -- otherwise the NEXT
        call reads the still-red commit as new and reports it a second
        time, which is exactly the duplicate AC3 forbids."""
        first = m.check_all({"vitalharmony/hrse": "H"}, run=red_run,
                            state_path=self.state_path)
        self.assertEqual(len(first), 1)

        def sha_resolves_but_checks_unknown(cmd):
            joined = " ".join(cmd)
            if "commits/main" in joined:
                return 0, "cafebabe00000000000000000000000000000000\n"
            if "protection" in joined:
                return 0, "null"
            if "actions/runs?" in joined:  # harmonic-forge#805: Actions runs, then jobs
                return 0, json.dumps({"id": 1, "name": "ci", "status": "completed", "conclusion": "success"}) + "\n"
            if "/jobs" in joined:
                return 1, "rate limited"  # ci_conclusion() -> "unknown"
            return 1, "unexpected call"

        blip = m.check_all({"vitalharmony/hrse": "H"},
                           run=sha_resolves_but_checks_unknown,
                           state_path=self.state_path)
        self.assertEqual(blip, [])

        third = m.check_all({"vitalharmony/hrse": "H"}, run=red_run,
                            state_path=self.state_path)
        self.assertEqual(third, [], "the transient blip must not have erased "
                                    "the stored red, causing a re-report")

    def test_ac5_an_unreachable_repo_among_others_does_not_break_the_rest(self):
        def mixed_run(cmd):
            return unreachable_run(cmd) if "hrse" in " ".join(cmd) else red_run(cmd)

        reports = m.check_all(
            {"vitalharmony/hrse": "H", "vitalharmony/harmonic-forge": "F"},
            run=mixed_run, state_path=self.state_path)
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["repo"], "vitalharmony/harmonic-forge")

    def test_a_corrupt_state_file_is_treated_as_empty_not_fatal(self):
        self.state_path.write_text("not json", encoding="utf-8")
        reports = m.check_all({"vitalharmony/hrse": "H"}, run=red_run,
                              state_path=self.state_path)
        self.assertEqual(len(reports), 1)


class HandleTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmpdir.name) / "main-ci-status.json"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_ac4_no_report_produces_no_output(self):
        import unittest.mock as mock
        with mock.patch.object(m, "check_all", return_value=[]):
            self.assertEqual(m.handle(state_path=self.state_path), {})

    def test_a_report_produces_sessionstart_additional_context(self):
        import unittest.mock as mock
        with mock.patch.object(m, "check_all", return_value=[
            {"repo": "vitalharmony/hrse", "sha": "cafebabe00", "detail": "verify:failure"}
        ]):
            out = m.handle(state_path=self.state_path)
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("vitalharmony/hrse", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn("cafebabe", out["hookSpecificOutput"]["additionalContext"])

    def test_an_internal_exception_never_escapes_handle(self):
        """A SessionStart hook must never fail a session start over this
        feature (AC5's spirit, extended to the whole handler)."""
        import unittest.mock as mock
        with mock.patch.object(m, "check_all", side_effect=RuntimeError("boom")):
            self.assertEqual(m.handle(state_path=self.state_path), {})

    def test_ac4_never_gates_reverts_or_fixes(self):
        """Static check on actual `run([...])` call sites, not prose: every
        list literal passed to `run`/`_run` must be a read-only `gh api`
        call. Scoped to `["...]` argv literals so this doesn't false-positive
        on the module's own docstring discussing merges and reverts in
        prose."""
        import ast

        tree = ast.parse(Path(m.__file__).read_text(encoding="utf-8"))
        mutating = {"POST", "PATCH", "DELETE", "PUT"}
        found_any_call = False
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            for arg in node.args:
                if not isinstance(arg, ast.List):
                    continue
                strings = [elt.value for elt in arg.elts
                          if isinstance(elt, ast.Constant) and isinstance(elt.value, str)]
                if strings and strings[0] == "gh":
                    found_any_call = True
                    self.assertFalse(
                        any(s in mutating for s in strings),
                        f"mutating gh invocation found: {strings}")
                    self.assertNotIn("merge", strings)
                    self.assertNotIn("close", strings)
        self.assertTrue(found_any_call, "expected at least one gh argv literal")


class SweepTests(unittest.TestCase):
    """harmonic-forge#2039: each repo under its own slot, in parallel, inside
    one deadline, with an atomic state save per recorded reading. Every
    blocking fake waits on an event that tearDown sets, so no worker thread
    outlives its test."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmpdir.name) / "main-ci-status.json"
        self.events: list[threading.Event] = []

    def tearDown(self):
        for event in self.events:
            event.set()
        self.tmpdir.cleanup()

    def _event(self) -> threading.Event:
        event = threading.Event()
        self.events.append(event)
        return event

    def _blocking(self, slow_repo: str, wait_s: float, slow_answer, fast_answer):
        """A runner where `slow_repo`'s calls wait on an event for up to
        `wait_s` and then answer from `slow_answer`; every other repo answers
        from `fast_answer` at once."""
        event = self._event()

        def run(cmd):
            if f"repos/{slow_repo}/" in " ".join(cmd):
                event.wait(wait_s)
                return slow_answer(cmd)
            return fast_answer(cmd)

        return run, event

    def test_tc1_ac1_each_repo_is_read_with_its_own_slot_env(self):
        calls: list[tuple[list, object]] = []

        def fake_run(cmd, env=None, timeout=30.0):
            calls.append((cmd, env))
            return red_run(cmd)

        def fake_gate_run(cmd):
            calls.append((cmd, m.gate_ci._SLOT_ENV))
            return red_run(cmd)

        repos = {"kenekted/kenekted-ai": "Y", "vitalharmony/hrse": "H"}
        with mock.patch.object(m, "_slot_env", side_effect=lambda repo: {"SLOT": repo}), \
                mock.patch.object(m, "_run", side_effect=fake_run), \
                mock.patch.object(m.gate_ci, "_run", side_effect=fake_gate_run):
            m.check_all(repos, run=None, state_path=self.state_path)
        for repo in repos:
            mine = [(cmd, env) for cmd, env in calls if f"repos/{repo}/" in " ".join(cmd)]
            self.assertTrue(mine, repo)
            for cmd, env in mine:
                self.assertEqual(env, {"SLOT": repo}, cmd)
            joined = [" ".join(cmd) for cmd, _ in mine]
            self.assertTrue(any("branches/main/protection" in j for j in joined), repo)
            self.assertTrue(any("actions/runs" in j for j in joined), repo)

    def test_tc2_ac2_each_call_is_capped_at_what_is_left_of_the_deadline(self):
        timeouts: list[float] = []

        def fake_subprocess_run(cmd, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with mock.patch.object(m.subprocess, "run", side_effect=fake_subprocess_run):
            m._run_for("vitalharmony/hrse", time.monotonic() + 0.5)(["gh", "api", "x"])
            self.assertEqual(len(timeouts), 1)
            self.assertLessEqual(timeouts[0], 0.5)
            code, _ = m._run_for("vitalharmony/hrse", time.monotonic() - 1)(["gh", "api", "x"])
        self.assertEqual(code, 1)
        self.assertEqual(len(timeouts), 1, "a call past the deadline must run nothing")

    def test_tc3_ac2_the_sweep_returns_at_the_deadline(self):
        a, b = "vitalharmony/harmonic-forge", "vitalharmony/openclaw-projects"
        run, _ = self._blocking(b, 3.0, green_run, red_run)
        start = time.monotonic()
        reports = m.check_all({a: "F", b: "O"}, run=run, state_path=self.state_path,
                              deadline=time.monotonic() + 0.5)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 1.5)
        self.assertEqual([r["repo"] for r in reports], [a])
        self.assertNotIn(b, m._load_state(self.state_path))

    def test_tc4_a_slow_repo_does_not_stop_a_later_repo_from_being_read(self):
        slow, fast = "vitalharmony/hrse", "kenekted/kenekted-ai"
        run, _ = self._blocking(slow, 3.0, green_run, red_run)
        reports = m.check_all({slow: "H", fast: "Y"}, run=run, state_path=self.state_path,
                              deadline=time.monotonic() + 0.5)
        self.assertEqual([r["repo"] for r in reports], [fast])
        state = m._load_state(self.state_path)
        self.assertEqual(state.get(fast, {}).get("state"), "red")
        self.assertNotIn(slow, state)

    def test_tc5_ac3_a_reading_is_saved_as_it_arrives(self):
        a, b = "vitalharmony/harmonic-forge", "vitalharmony/openclaw-projects"
        run, release = self._blocking(b, 5.0, green_run, red_run)
        helper = threading.Thread(target=m.check_all, args=({a: "F", b: "O"},),
                                  kwargs={"run": run, "state_path": self.state_path,
                                          "deadline": time.monotonic() + 5})
        helper.start()
        saved = False
        poll_until = time.monotonic() + 2.0
        while time.monotonic() < poll_until:
            entry = m._load_state(self.state_path).get(a) or {}
            if entry.get("state") == "red" and entry.get("sha", "").startswith("cafebabe"):
                saved = True
                break
            time.sleep(0.02)
        release.set()
        helper.join(10)
        self.assertTrue(saved, "A's red was not saved while B was still being read")

    def test_tc6_ac4_a_failed_replace_keeps_the_prior_file(self):
        self.state_path.write_text(json.dumps({"x": 1}), encoding="utf-8")
        with mock.patch.object(m.os, "replace", side_effect=OSError("boom")):
            m._save_state({"y": 2}, self.state_path)
        self.assertEqual(json.loads(self.state_path.read_text(encoding="utf-8")), {"x": 1})
        leftovers = list(Path(self.tmpdir.name).glob("main-ci-status.json.*"))
        self.assertEqual(leftovers, [])

    def test_tc7_ac4_a_normal_save_goes_through_os_replace(self):
        real_replace = m.os.replace
        targets: list = []

        def recording_replace(src, dst):
            targets.append(Path(dst))
            return real_replace(src, dst)

        with mock.patch.object(m.os, "replace", side_effect=recording_replace):
            m._save_state({"y": 2}, self.state_path)
        self.assertEqual(targets, [self.state_path])
        self.assertEqual(json.loads(self.state_path.read_text(encoding="utf-8")), {"y": 2})

    def test_tc8_state_is_written_from_the_main_thread_only(self):
        real_save = m._save_state
        on_main: list[bool] = []

        def recording_save(state, path=None):
            on_main.append(threading.current_thread() is threading.main_thread())
            return real_save(state, path)

        with mock.patch.object(m, "_save_state", side_effect=recording_save):
            m.check_all({"vitalharmony/hrse": "H", "vitalharmony/harmonic-forge": "F"},
                        run=red_run, state_path=self.state_path)
        self.assertEqual(on_main, [True, True])

    def test_tc9_ac2_a_slow_gh_is_cut_and_every_worker_exits_within_the_bound(self):
        release = self._event()
        lock = threading.Lock()
        seen: list[tuple[threading.Thread, float]] = []

        def slow_gh(cmd, **kwargs):
            timeout = kwargs.get("timeout")
            with lock:
                seen.append((threading.current_thread(), timeout))
            release.wait(min(timeout, 5))
            raise subprocess.TimeoutExpired(cmd, timeout)

        start = time.monotonic()
        with mock.patch.object(m, "_slot_env", return_value={}), \
                mock.patch.object(m.subprocess, "run", side_effect=slow_gh):
            m.check_all({"vitalharmony/hrse": "H", "vitalharmony/harmonic-forge": "F"},
                        run=None, state_path=self.state_path,
                        deadline=time.monotonic() + 0.5)
            elapsed = time.monotonic() - start
            self.assertLess(elapsed, 1.5)
            self.assertTrue(seen)
            for _, timeout in seen:
                self.assertLessEqual(timeout, 0.5)
            for thread, _ in seen:
                thread.join(max(0.0, start + 1.5 - time.monotonic()))
                self.assertFalse(thread.is_alive(), "a worker outlived the bound")

    def test_tc10_ac2_handle_passes_the_hook_deadline(self):
        with mock.patch.object(m, "check_all", return_value=[]) as check_all:
            m.handle(Path(self.tmpdir.name) / "s.json")
        self.assertEqual(check_all.call_args.kwargs["deadline"],
                         m._HOOK_T0 + m.SWEEP_BUDGET_S)

    def test_tc11_a_non_dict_state_entry_does_not_lose_another_repos_red(self):
        """Preclose pass 1, S1: a corrupt per-repo entry reads as empty, so
        `a/repo`'s new red is still printed and the run does not raise."""
        self.state_path.write_text(json.dumps({"b/repo": "red"}), encoding="utf-8")
        with mock.patch.object(m, "REPO_PREFIXES", {"a/repo": "A", "b/repo": "B"}), \
                mock.patch.object(m, "_HOOK_T0", time.monotonic()), \
                mock.patch.object(m, "_run_for", side_effect=lambda repo, deadline=None: red_run):
            out = m.handle(state_path=self.state_path)
        self.assertIn("a/repo", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(m._load_state(self.state_path)["a/repo"]["state"], "red")

    def test_tc12_ac1_each_repo_gets_its_own_slot_env_under_a_deadline(self):
        """Preclose pass 1, S2: production always passes a deadline, so the
        slot env is asserted on that branch of `_run_for` too."""
        calls: list[tuple[list, object]] = []

        def fake_run(cmd, env=None, timeout=30.0):
            calls.append((cmd, env))
            return red_run(cmd)

        repos = {"kenekted/kenekted-ai": "Y", "vitalharmony/hrse": "H"}
        with mock.patch.object(m, "_slot_env", side_effect=lambda repo: {"SLOT": repo}), \
                mock.patch.object(m, "_run", side_effect=fake_run):
            m.check_all(repos, run=None, state_path=self.state_path,
                        deadline=time.monotonic() + 10)
        for repo in repos:
            mine = [env for cmd, env in calls if f"repos/{repo}/" in " ".join(cmd)]
            self.assertTrue(mine, repo)
            self.assertEqual(mine, [{"SLOT": repo}] * len(mine), repo)

    def test_tc13_ac4_the_temp_file_is_created_beside_the_target(self):
        """Preclose pass 2, S1: `os.replace` is atomic only within one
        filesystem, so the temp file must sit in the target's own directory.
        The system temp dir is pointed elsewhere, so a `dir=None` mkstemp
        writes there and this fails."""
        elsewhere = tempfile.TemporaryDirectory()
        self.addCleanup(elsewhere.cleanup)
        real_replace = m.os.replace
        moves: list[tuple[Path, Path]] = []

        def recording_replace(src, dst):
            moves.append((Path(src), Path(dst)))
            return real_replace(src, dst)

        with mock.patch.object(tempfile, "tempdir", elsewhere.name), \
                mock.patch.object(m.os, "replace", side_effect=recording_replace):
            self.assertNotEqual(Path(tempfile.gettempdir()), self.state_path.parent)
            m._save_state({"y": 2}, self.state_path)
        self.assertEqual(len(moves), 1)
        src, dst = moves[0]
        self.assertEqual(dst, self.state_path)
        self.assertEqual(src.parent, dst.parent)

    def test_tc14_ac5_a_read_that_raises_still_lets_another_repos_red_be_reported(self):
        """Preclose pass 2, S2: an exception inside one repo's read (the
        cross-family `[1]` TypeError arises in `gate_ci.ci_conclusion`) is
        that repo's None, never an escape that costs `a/repo`'s red."""
        real_conclusion = m.gate_ci.ci_conclusion

        def conclusion(repo, head, *args, **kwargs):
            if repo == "b/repo":
                raise TypeError("'NoneType' object is not subscriptable")
            return real_conclusion(repo, head, *args, **kwargs)

        with mock.patch.object(m.gate_ci, "ci_conclusion", side_effect=conclusion):
            reports = m.check_all({"a/repo": "A", "b/repo": "B"}, run=red_run,
                                  state_path=self.state_path)
            self.assertEqual([r["repo"] for r in reports], ["a/repo"])
            fresh = Path(self.tmpdir.name) / "fresh.json"
            with mock.patch.object(m, "REPO_PREFIXES", {"a/repo": "A", "b/repo": "B"}), \
                    mock.patch.object(m, "_HOOK_T0", time.monotonic()), \
                    mock.patch.object(m, "_run_for",
                                      side_effect=lambda repo, deadline=None: red_run):
                out = m.handle(state_path=fresh)
        self.assertIn("a/repo", out["hookSpecificOutput"]["additionalContext"])

    def test_tc15_ac2_the_sweep_budget_fits_inside_the_hook_registration(self):
        """Preclose pass 2, S3: the budget is compared with the SessionStart
        timeout read from where the hook is registered, leaving 5 s for
        start-up, the final save and the print."""
        settings = Path(m.__file__).resolve().parents[2] / ".claude" / "settings.json"
        data = json.loads(settings.read_text(encoding="utf-8"))
        timeouts = [hook.get("timeout")
                    for group in data["hooks"]["SessionStart"]
                    for hook in group.get("hooks", [])
                    if "report_red_main.py" in hook.get("command", "")]
        self.assertEqual(len(timeouts), 1, "report_red_main.py must be registered once")
        self.assertIsInstance(timeouts[0], (int, float))
        self.assertGreaterEqual(timeouts[0], 20)
        self.assertLessEqual(m.SWEEP_BUDGET_S, timeouts[0] - 5)


if __name__ == "__main__":
    unittest.main()
