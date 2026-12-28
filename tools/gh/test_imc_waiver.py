#!/usr/bin/env python3
"""AC5 (harmonic-forge#895): `imc_waiver.py record` refuses on every missing
precondition, and writes its receipt only after a refetch finds the comment.
Every state path is a temp dir; `gh` is a fake runner."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "hooks"))
import batch_auth  # noqa: E402
import imc_waiver  # noqa: E402

KEY = "F892"
URL = "https://github.com/vitalharmony/harmonic-forge/issues/892#issuecomment-123"


def setUpModule() -> None:
    """Who sent the prompt is not under test here. A Claude session's own
    entrypoint would ask for a proof (harmonic-forge#2133)."""
    import os  # noqa: PLC0415
    env = patch.dict(os.environ)
    env.start()
    unittest.addModuleCleanup(env.stop)
    os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)


class FakeGh:
    """POST returns URL; the refetch returns whatever `fetched` says."""

    def __init__(self, post_ok: bool = True, fetched: str | None = None) -> None:
        self.calls: list[list[str]] = []
        self.post_ok = post_ok
        self.fetched = fetched
        self.posted_body: str | None = None

    def __call__(self, argv, **_kw):
        self.calls.append(list(argv))
        if "--method" in argv:
            body_arg = argv[argv.index("-F") + 1]
            self.posted_body = Path(body_arg.split("@", 1)[1]).read_text(encoding="utf-8")
            if not self.post_ok:
                return subprocess.CompletedProcess(argv, 1, "", "HTTP 403")
            return subprocess.CompletedProcess(argv, 0, URL + "\n", "")
        body = self.posted_body if self.fetched is None else self.fetched
        return subprocess.CompletedProcess(argv, 0, (body or "") + "\n", "")


class RecordTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "imc"
        self.batch = self.tmp / "batch-authorized.json"
        for target, value in ((imc_waiver, ("IMC_STATE_DIR", self.state)),
                              (batch_auth, ("STATE_PATH", self.batch))):
            patcher = patch.object(target, *value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.now = datetime.now(timezone.utc)
        lane = patch.dict(imc_waiver.os.environ, {"LANE": "1"})
        lane.start()
        self.addCleanup(lane.stop)

    def hook_record(self, granted: datetime | None = None) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / f"{KEY}.json").write_text(json.dumps({
            "key": KEY, "repo": "vitalharmony/harmonic-forge", "issue": 892,
            "granted_at": imc_waiver._iso(granted or self.now), "session_id": "sess-1",
            "line": "BATCH F892 IMC F892", "hook_version": "1"}))

    def grant(self) -> None:
        batch_auth.authorize([KEY], actions=["gh pr merge"], state_path=self.batch)

    def record(self, branch: str = "fix/892-imc-waiver", gh: FakeGh | None = None):
        return imc_waiver.record(KEY, branch=branch, now=self.now,
                                 batch_state_path=self.batch, runner=gh or FakeGh())

    def receipt_exists(self) -> bool:
        return (self.state / f"{KEY}.waiver.json").exists()

    def test_refuses_outside_lane_1(self) -> None:
        self.hook_record()
        with patch.dict(imc_waiver.os.environ, {"LANE": "2"}):
            with self.assertRaises(SystemExit) as refused:
                imc_waiver.record("F892", branch="fix/892-x", batch_state_path=self.batch)
        self.assertIn("LANE", str(refused.exception))

    def test_refuses_with_no_hook_record(self) -> None:
        self.grant()
        with self.assertRaises(SystemExit) as refused:
            self.record()
        self.assertIn("no IMC hook record", str(refused.exception))
        self.assertIn("`BATCH IMC F892`", str(refused.exception))
        self.assertNotIn("BATCH ...", str(refused.exception))
        self.assertFalse(self.receipt_exists())

    def test_refuses_with_an_expired_hook_record(self) -> None:
        self.grant()
        self.hook_record(self.now - timedelta(hours=12, minutes=1))
        with self.assertRaises(SystemExit) as refused:
            self.record()
        self.assertIn("expired", str(refused.exception))
        self.assertFalse(self.receipt_exists())
        # harmonic-forge#1951: the refusal shows the grant time local, never raw UTC.
        self.assertRegex(str(refused.exception), r"\(granted [^)]*\(\d{2}:\d{2}Z\), 12h TTL\)")

    def test_refuses_with_no_live_batch_grant(self) -> None:
        self.hook_record()
        with self.assertRaises(SystemExit) as refused:
            self.record()
        self.assertIn("no live BATCH merge grant", str(refused.exception))

    def test_refuses_with_a_consumed_grant(self) -> None:
        self.hook_record()
        self.grant()
        state = json.loads(self.batch.read_text())
        for target in state[KEY]["targets"]:
            target["consumed"] = True
        self.batch.write_text(json.dumps(state))
        with self.assertRaises(SystemExit):
            self.record()

    def test_refuses_on_a_wrong_branch_shape(self) -> None:
        self.hook_record()
        self.grant()
        for branch in ("l1/f892-imc", "fix/893-other", "fix/8920-x", "main", "feat/892_x", ""):
            with self.subTest(branch=branch):
                gh = FakeGh()
                with self.assertRaises(SystemExit) as refused:
                    self.record(branch=branch, gh=gh)
                self.assertIn("does not match", str(refused.exception))
                self.assertEqual(gh.calls, [], "nothing is posted on a refusal")
        self.assertFalse(self.receipt_exists())

    def test_posts_refetches_then_writes_receipt(self) -> None:
        self.hook_record()
        self.grant()
        gh = FakeGh()
        receipt = self.record(branch="feat/892-imc", gh=gh)
        self.assertEqual(len(gh.calls), 2)
        self.assertIn("repos/vitalharmony/harmonic-forge/issues/892/comments", gh.calls[0])
        self.assertIn("repos/vitalharmony/harmonic-forge/issues/comments/123", gh.calls[1])
        body = gh.posted_body or ""
        self.assertTrue(body.startswith("## IMC waiver — F892"))
        for part in ("**Who:**", "sess-1", "**When:**", "R-0229", "R-0230",
                     "kill-check receipt", "cross-family", "**What is not waived:** everything else"):
            self.assertIn(part, body)
        saved = json.loads((self.state / f"{KEY}.waiver.json").read_text())
        self.assertEqual(saved, receipt)
        self.assertEqual(saved["comment_url"], URL)
        self.assertEqual(saved["status"], "recorded")
        self.assertEqual(saved["branch"], "feat/892-imc")
        hook = json.loads((self.state / f"{KEY}.json").read_text())
        self.assertEqual(saved["granted_at"], hook["granted_at"])

    def saved(self) -> dict:
        return json.loads((self.state / f"{KEY}.waiver.json").read_text())

    def test_receipt_stays_pending_when_refetch_does_not_find_comment(self) -> None:
        self.hook_record()
        self.grant()
        with self.assertRaises(SystemExit) as refused:
            self.record(gh=FakeGh(fetched="something else"))
        self.assertIn("refetch", str(refused.exception))
        self.assertEqual(self.saved()["status"], "pending")
        self.assertIsNone(self.saved()["comment_url"])

    def test_receipt_stays_pending_when_post_fails(self) -> None:
        self.hook_record()
        self.grant()
        with self.assertRaises(SystemExit):
            self.record(gh=FakeGh(post_ok=False))
        self.assertEqual(self.saved()["status"], "pending")

    def test_pending_receipt_is_written_before_the_post(self) -> None:
        self.hook_record()
        self.grant()
        seen: list = []

        class Crash(FakeGh):
            def __call__(inner, argv, **kw):
                seen.append(imc_waiver.waiver_receipt("vitalharmony/harmonic-forge", 892))
                raise KeyboardInterrupt("crash mid-post")

        with self.assertRaises(KeyboardInterrupt):
            self.record(gh=Crash())
        self.assertEqual(seen[0]["status"], "pending")
        self.assertIsNotNone(imc_waiver.waiver_receipt("vitalharmony/harmonic-forge", 892))

    def test_crash_after_post_keeps_receipt_and_retry_completes(self) -> None:
        self.hook_record()
        self.grant()

        class CrashOnRefetch(FakeGh):
            def __call__(inner, argv, **kw):
                if "--method" not in argv:
                    raise KeyboardInterrupt("crash after post")
                return super().__call__(argv, **kw)

        with self.assertRaises(KeyboardInterrupt):
            self.record(gh=CrashOnRefetch())
        self.assertEqual(self.saved()["status"], "pending")
        receipt = self.record()
        self.assertEqual(receipt["status"], "recorded")
        self.assertEqual(self.saved()["comment_url"], URL)

    def test_unreadable_receipt_counts_as_present(self) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        path = self.state / f"{KEY}.waiver.json"
        for content in ('{"key": "F89', '["a list"]', ""):
            path.write_text(content)
            self.assertEqual(imc_waiver.waiver_receipt("vitalharmony/harmonic-forge", 892),
                             {"unreadable": True}, content)
        path.unlink()
        self.assertIsNone(imc_waiver.waiver_receipt("vitalharmony/harmonic-forge", 892))

    def test_cross_account_key_refused(self) -> None:
        with self.assertRaises(SystemExit) as refused:
            imc_waiver.record("K12", branch="fix/12-x", now=self.now,
                              batch_state_path=self.batch, runner=FakeGh())
        self.assertIn("not a home repo in projects.toml", str(refused.exception))


class EndGh(FakeGh):
    """Adds the comment-list read `end` uses to find a prior post."""

    def __init__(self, existing: list[tuple[str, str]] | None = None, **kw) -> None:
        super().__init__(**kw)
        self.existing = existing or []

    def __call__(self, argv, **kw):
        if list(argv[:3]) == ["gh", "api", "user"]:
            return subprocess.CompletedProcess(argv, 0, "vitalharmony\n", "")
        if "--paginate" in argv:
            self.calls.append(list(argv))
            out = "".join(json.dumps([e[0], e[1], e[2] if len(e) > 2 else "vitalharmony"]) + "\n"
                          for e in self.existing)
            return subprocess.CompletedProcess(argv, 0, out, "")
        return super().__call__(argv, **kw)


def sticky_receipt() -> dict:
    """Two passes after the waiver's granted_at (2026-10-17T01:02:03Z), both
    with the forced cross-family call -- the IMC stop (pass 1, F1042)."""
    run = {"completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": True}
    return {"status": "complete", "pass_history": [
        {"sha": "a", "surviving": 2, **run}, {"sha": "b", "surviving": 1, **run}]}


class EndTests(unittest.TestCase):
    """harmonic-forge#1042: `imc_waiver.py end`."""

    def setUp(self) -> None:
        import preclose_check  # noqa: PLC0415
        self.pc = preclose_check
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "imc"
        self.batch = self.tmp / "batch-authorized.json"
        for target, value in ((imc_waiver, ("IMC_STATE_DIR", self.state)),
                              (batch_auth, ("STATE_PATH", self.batch))):
            patcher = patch.object(target, *value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.preclose = sticky_receipt()
        finder = patch.object(preclose_check, "find_receipt",
                              lambda repo, issue: self.preclose)
        finder.start()
        self.addCleanup(finder.stop)
        # harmonic-forge#2064: the real ledger (its `_unkeyed` folder) is never read.
        self.ledger = self.tmp / "xf-ledger"
        ledger_env = patch.dict("os.environ", {"XF_LEDGER_ROOT": str(self.ledger)})
        ledger_env.start()
        self.addCleanup(ledger_env.stop)
        self.now = datetime(2026, 10, 17, 1, 2, 3, tzinfo=timezone.utc)
        self.state.mkdir(parents=True)
        (self.state / f"{KEY}.json").write_text(json.dumps(
            {"key": KEY, "granted_at": imc_waiver._iso(self.now)}))
        (self.state / f"{KEY}.waiver.json").write_text(json.dumps(
            {"key": KEY, "status": "recorded", "comment_url": URL,
             "granted_at": imc_waiver._iso(self.now)}))
        batch_auth.authorize([KEY], actions=["gh pr merge"], state_path=self.batch)

    def end(self, gh=None, now=None):
        return imc_waiver.end(KEY, reason="sticky-wicket PATCH", now=now or self.now,
                              batch_state_path=self.batch, runner=gh or EndGh())

    def archived(self, kind: str = "waiver") -> list[Path]:
        return sorted((self.state / "archive").glob(f"{KEY}.{kind}.*.json"))

    def test_end_archives_receipt_and_posts(self) -> None:
        archive = self.state / "archive" / f"{KEY}.waiver.20261017T010203Z.json"
        seen: dict = {}

        class Watch(EndGh):
            def __call__(self, argv, **kw):
                if "--method" in argv:
                    seen["at_post"] = json.loads(archive.read_text()) if archive.exists() else None
                    live = archive.parent.parent / f"{KEY}.waiver.json"
                    seen["live_at_post"] = json.loads(live.read_text()) if live.exists() else None
                return super().__call__(argv, **kw)

        gh = Watch()
        final = self.end(gh)
        # Pass 1 (fail-direction): IMC stays enforced -- the live receipt is
        # still in place, marked `ending` -- until the post has succeeded.
        self.assertIsNone(seen["at_post"])
        self.assertEqual(seen["live_at_post"]["status"], "ending")
        self.assertEqual(seen["live_at_post"]["comment_url"], URL)
        self.assertFalse((self.state / f"{KEY}.waiver.json").exists())
        files = self.archived()
        self.assertEqual([p.name for p in files], [f"{KEY}.waiver.20261017T010203Z.json"])
        saved = json.loads(files[0].read_text())
        self.assertEqual(saved, final)
        self.assertEqual(saved["status"], "ended")
        self.assertEqual(saved["end_comment_url"], URL)
        body = gh.posted_body or ""
        self.assertTrue(body.startswith("## IMC ended — F892"))
        self.assertIn("sticky-wicket PATCH", body)
        self.assertIn(URL, body)
        self.assertIn("R-0229", body)
        self.assertIsNone(imc_waiver.waiver_receipt("vitalharmony/harmonic-forge", 892))

    def test_imc_refusal_does_not_fire_after_end(self) -> None:
        with self.assertRaises(SystemExit):
            self.pc.imc_refusal("vitalharmony/harmonic-forge", 892, "--force")
        self.end()
        self.pc.imc_refusal("vitalharmony/harmonic-forge", 892, "--force")
        self.assertFalse(self.pc.imc_forced("vitalharmony/harmonic-forge", 892))

    def test_end_refuses_at_pass_count_1(self) -> None:
        # Under-waiver pass (pass 2, test-honesty): only the count can refuse it.
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": True}]}
        gh = EndGh()
        with self.assertRaises(SystemExit) as raised:
            self.end(gh)
        self.assertIn("not at an IMC stop", str(raised.exception))
        self.assertTrue((self.state / f"{KEY}.waiver.json").exists())
        self.assertEqual(gh.calls, [])
        self.assertTrue(imc_waiver.live_merge_grant(KEY, self.batch))

    def test_end_refuses_with_no_preclose_receipt(self) -> None:
        self.preclose = None
        with self.assertRaises(SystemExit):
            self.end()

    def test_end_refuses_one_waived_pass_even_if_cap_message_says_stop(self) -> None:
        """Reforge pass 2 sticky-wicket: only the pass count may refuse here.
        cap_message is pinned to STICKY_WICKET, so the `len(waived) >=
        MAX_PASSES` check is the deciding condition."""
        import preclose_passes  # noqa: PLC0415
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": True}]}
        with patch.object(preclose_passes, "cap_message",
                          return_value=preclose_passes.STICKY_WICKET):
            with self.assertRaises(SystemExit) as refused:
                self.end()
        self.assertIn("not at an IMC stop", str(refused.exception))
        self.assertTrue((self.state / f"{KEY}.waiver.json").exists())

    def test_end_refuses_a_ruled_cluster_without_a_waiver_era_pass(self) -> None:
        """Reforge pass 2 (test honesty): a current-epoch PATCH cluster whose
        passes all ran before the waiver, or without the forced cross-family
        call, is no IMC stop. Only `and waived` can refuse it."""
        for entry in ({"completed_at": "2026-10-17T00:00:00Z", "cross_family_ran": True},
                      {"completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": False}):
            self.preclose = {"status": "complete",
                             "pass_history": [{"sha": "a", "surviving": 2, **entry}],
                             "mechanism_cluster": {"epoch": 0, "verdict": "PATCH"}}
            gh = EndGh()
            with self.assertRaises(SystemExit) as refused:
                self.end(gh)
            self.assertIn("not at an IMC stop", str(refused.exception))
            self.assertTrue((self.state / f"{KEY}.waiver.json").exists())
            self.assertEqual(gh.calls, [])

    def test_end_accepts_an_epoch_capped_before_the_waiver(self) -> None:
        """harmonic-forge#1154 (a): two current-epoch passes before the grant."""
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, "completed_at": "2026-10-16T22:00:00Z", "cross_family_ran": True},
            {"sha": "b", "surviving": 1, "completed_at": "2026-10-16T23:00:00Z", "cross_family_ran": True}]}
        self.end()
        self.assertFalse((self.state / f"{KEY}.waiver.json").exists())

    def test_end_refuses_one_pass_before_the_waiver(self) -> None:
        """harmonic-forge#1154 (b)."""
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, "completed_at": "2026-10-16T22:00:00Z", "cross_family_ran": True}]}
        with self.assertRaises(SystemExit):
            self.end()

    def test_end_refuses_a_capped_epoch_with_no_grant_time(self) -> None:
        """harmonic-forge#1154 (d)."""
        import imc_waiver  # noqa: PLC0415
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, "completed_at": "2026-10-16T22:00:00Z", "cross_family_ran": True},
            {"sha": "b", "surviving": 1, "completed_at": "2026-10-16T23:00:00Z", "cross_family_ran": True}]}
        self.assertIsNone(imc_waiver.imc_stop("o/r", 1, None))

    def test_end_refuses_a_post_grant_pass_without_cross_family(self) -> None:
        """harmonic-forge#1154 (e): after the grant counts by time alone."""
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, "completed_at": "2026-10-16T22:00:00Z", "cross_family_ran": True},
            {"sha": "b", "surviving": 1, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": False}]}
        with self.assertRaises(SystemExit):
            self.end()

    def test_end_stops_on_a_cap_with_passes_on_both_sides_of_the_waiver(self) -> None:
        """harmonic-forge#1310 AC1: the harmonic-forge#1244 shape."""
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 8, "completed_at": "2026-10-16T22:00:00Z", "cross_family_ran": True},
            {"sha": "b", "surviving": 6, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": True}]}
        self.end()
        self.assertFalse((self.state / f"{KEY}.waiver.json").exists())

    def test_an_unrequired_cross_family_run_is_not_under_the_waiver(self) -> None:
        """harmonic-forge#1641 sticky-wicket PATCH (a): a call run on a
        not-triggered gate is not the forced call, so `_under_waiver` and
        `imc_stop` never count it, even after the grant."""
        granted = imc_waiver._iso(self.now)
        run = {"completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": True}
        unrequired = {**run, "cross_family_unrequired": True}
        self.assertTrue(imc_waiver._under_waiver(run, self.now))
        self.assertFalse(imc_waiver._under_waiver(unrequired, self.now))
        # Control: the same two passes with the forced call are the IMC stop.
        self.preclose = sticky_receipt()
        self.assertIsNotNone(imc_waiver.imc_stop("o/r", 1, granted))
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, **unrequired},
            {"sha": "b", "surviving": 1, **unrequired}]}
        self.assertIsNone(imc_waiver.imc_stop("o/r", 1, granted))
        with self.assertRaises(SystemExit) as refused:
            self.end()
        self.assertIn("not at an IMC stop", str(refused.exception))

    def test_end_stops_on_a_cap_whose_last_pass_is_clean(self) -> None:
        """harmonic-forge#1826 reforge (supersedes harmonic-forge#1310 AC3): the
        cap with a pass under the waiver is the stop even when the last pass
        left no survivors."""
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 8, "completed_at": "2026-10-16T22:00:00Z", "cross_family_ran": True},
            {"sha": "b", "surviving": 0, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": True}]}
        self.assertEqual(self.end()["end_stop"], "pass cap reached with a pass under the waiver among the last two")
        self.assertFalse((self.state / f"{KEY}.waiver.json").exists())

    def test_cap_with_survivors_and_a_waived_pass_is_the_stop(self) -> None:
        """harmonic-forge#1826 reforge: survivors on the last pass still stop."""
        import imc_waiver  # noqa: PLC0415
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 0, "completed_at": "2026-10-16T22:00:00Z", "cross_family_ran": True},
            {"sha": "b", "surviving": 3, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": True}]}
        self.assertEqual(imc_waiver.imc_stop("o/r", 1, imc_waiver._iso(self.now)),
                         "pass cap reached with a pass under the waiver among the last two")

    def test_clean_cap_with_no_pass_under_the_waiver_is_no_stop(self) -> None:
        """harmonic-forge#1826 reforge: the cap alone is not the stop; neither
        post-grant pass ran the forced cross-family call."""
        import imc_waiver  # noqa: PLC0415
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": False},
            {"sha": "b", "surviving": 0, "completed_at": "2026-10-17T03:00:00Z", "cross_family_ran": False}]}
        self.assertIsNone(imc_waiver.imc_stop("o/r", 1, imc_waiver._iso(self.now)))
        with self.assertRaises(SystemExit):
            self.end()

    def test_one_clean_waived_pass_below_the_cap_is_no_stop(self) -> None:
        """harmonic-forge#1826 reforge: below the cap a pass can still run."""
        import imc_waiver  # noqa: PLC0415
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 0, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": True}]}
        self.assertIsNone(imc_waiver.imc_stop("o/r", 1, imc_waiver._iso(self.now)))
        with self.assertRaises(SystemExit):
            self.end()

    def test_end_refuses_when_the_only_waived_pass_is_outside_the_last_two(self) -> None:
        """harmonic-forge#1310 AC1: the slice over the last two passes."""
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": True},
            {"sha": "b", "surviving": 2, "completed_at": "2026-10-17T03:00:00Z", "cross_family_ran": False},
            {"sha": "c", "surviving": 2, "completed_at": "2026-10-17T04:00:00Z", "cross_family_ran": False}]}
        with self.assertRaises(SystemExit):
            self.end()

    def test_end_stops_on_a_cap_whose_first_pass_was_clean(self) -> None:
        """harmonic-forge#1310 AC1 as amended: clean, then survivors under the waiver."""
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 0, "completed_at": "2026-10-16T22:00:00Z", "cross_family_ran": True},
            {"sha": "b", "surviving": 3, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": True}]}
        self.end()
        self.assertFalse((self.state / f"{KEY}.waiver.json").exists())

    def test_end_stops_when_the_waived_pass_is_the_older_of_the_last_two(self) -> None:
        """harmonic-forge#1310 AC1: the waived pass may be either of the two."""
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": True},
            {"sha": "b", "surviving": 2, "completed_at": "2026-10-17T03:00:00Z", "cross_family_ran": False}]}
        self.end()
        self.assertFalse((self.state / f"{KEY}.waiver.json").exists())

    def test_end_refuses_a_post_grant_pass_in_an_earlier_epoch(self) -> None:
        """harmonic-forge#1310: the cap is the current epoch's alone."""
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, "epoch": 0, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": True},
            {"sha": "b", "surviving": 2, "epoch": 1, "completed_at": "2026-10-17T03:00:00Z", "cross_family_ran": True}]}
        with self.assertRaises(SystemExit):
            self.end()

    def test_end_keeps_the_cluster_reason_at_a_cap_with_a_waived_pass(self) -> None:
        """harmonic-forge#1310 AC4: the cap stop never replaces an existing reason."""
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, "completed_at": "2026-10-16T22:00:00Z", "cross_family_ran": True},
            {"sha": "b", "surviving": 2, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": True}],
                         "mechanism_cluster": {"epoch": 0, "verdict": "PATCH"}}
        self.assertIn("mechanism-cluster verdict PATCH", self.end()["end_stop"])

    # harmonic-forge#1300: a REFORGE verdict recorded before the waiver.
    # The grant is self.now, 2026-10-17T01:02:03Z.
    PRE_GRANT = {"completed_at": "2026-10-16T22:00:00Z", "cross_family_ran": True}

    def test_end_accepts_a_reforge_verdict_before_the_waiver(self) -> None:
        """harmonic-forge#1300 AC1 (the harmonic-forge#1289 shape)."""
        self.preclose = {"status": "complete",
                         "pass_history": [{"sha": "a", "surviving": 3, **self.PRE_GRANT}],
                         "mechanism_cluster": {"epoch": 0, "verdict": "REFORGE"}}
        self.end()
        self.assertFalse((self.state / f"{KEY}.waiver.json").exists())

    def test_end_refuses_a_patch_verdict_before_the_waiver(self) -> None:
        """harmonic-forge#1300 AC2: after PATCH a pass can still run under the waiver."""
        self.preclose = {"status": "complete",
                         "pass_history": [{"sha": "a", "surviving": 3, **self.PRE_GRANT}],
                         "mechanism_cluster": {"epoch": 0, "verdict": "PATCH"}}
        with self.assertRaises(SystemExit):
            self.end()
        self.assertTrue((self.state / f"{KEY}.waiver.json").exists())

    def test_end_refuses_reforge_with_a_pass_after_the_grant(self) -> None:
        """harmonic-forge#1300 AC2: a current-epoch pass at or after the grant."""
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 3, **self.PRE_GRANT},
            {"sha": "b", "surviving": 1, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": False}],
            "mechanism_cluster": {"epoch": 0, "verdict": "REFORGE"}}
        with self.assertRaises(SystemExit):
            self.end()

    def test_end_refuses_reforge_with_an_unreadable_pass_time(self) -> None:
        """harmonic-forge#1300 AC2: an unreadable time counts as after the grant."""
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 3, "completed_at": "not a time", "cross_family_ran": True}],
            "mechanism_cluster": {"epoch": 0, "verdict": "REFORGE"}}
        with self.assertRaises(SystemExit):
            self.end()

    def test_reforge_before_the_waiver_needs_a_grant_time(self) -> None:
        """harmonic-forge#1300 AC2: no granted_at, no stop."""
        import imc_waiver  # noqa: PLC0415
        self.preclose = {"status": "complete",
                         "pass_history": [{"sha": "a", "surviving": 3, **self.PRE_GRANT}],
                         "mechanism_cluster": {"epoch": 0, "verdict": "REFORGE"}}
        self.assertIsNone(imc_waiver.imc_stop("o/r", 1, None))

    def test_reforge_with_no_passes_is_no_stop(self) -> None:
        """harmonic-forge#1300 AC2: a REFORGE cluster with an empty pass history."""
        import imc_waiver  # noqa: PLC0415
        self.preclose = {"status": "complete", "pass_history": [],
                         "mechanism_cluster": {"epoch": 0, "verdict": "REFORGE"}}
        self.assertIsNone(imc_waiver.imc_stop("o/r", 1, imc_waiver._iso(self.now)))

    def test_end_accepts_reforge_recorded_after_the_grant_on_a_pre_grant_pass(self) -> None:
        """harmonic-forge#1300 threat model: the manufacturable path is accepted
        on purpose. The cluster carries no recorded time, so a REFORGE verdict
        written after the grant on a pre-grant pass cannot be told apart, and
        ending is the stricter state (BATCH revoked, R-0229 owed)."""
        self.preclose = {"status": "complete",
                         "pass_history": [{"sha": "a", "surviving": 3, **self.PRE_GRANT}],
                         "mechanism_cluster": {"epoch": 0, "verdict": "REFORGE",
                                               "comment_url": "https://example.invalid/after-grant"}}
        self.end()
        self.assertFalse((self.state / f"{KEY}.waiver.json").exists())

    def test_end_refuses_a_new_epoch_after_a_capped_one(self) -> None:
        """harmonic-forge#1154 (f): only the current epoch is counted."""
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, "completed_at": "2026-10-16T21:00:00Z", "cross_family_ran": True},
            {"sha": "b", "surviving": 1, "completed_at": "2026-10-16T22:00:00Z", "cross_family_ran": True},
            {"sha": "c", "surviving": 1, "completed_at": "2026-10-16T23:00:00Z", "cross_family_ran": True,
             "epoch": 1}]}
        with self.assertRaises(SystemExit):
            self.end()

    def test_end_stops_when_both_passes_are_waived_and_the_second_was_clean(self) -> None:
        """harmonic-forge#1826 reforge: not the sticky-wicket stop, but the cap
        with a pass under the waiver."""
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": True}, {"sha": "b", "surviving": 0, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": True}]}
        self.assertEqual(self.end()["end_stop"], "pass cap reached with a pass under the waiver among the last two")

    def test_end_accepts_a_current_epoch_cluster_verdict(self) -> None:
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, "completed_at": "2026-10-17T02:00:00Z",
             "cross_family_ran": True}],
                         "mechanism_cluster": {"epoch": 0, "verdict": "PATCH"}}
        self.assertEqual(self.end()["status"], "ended")

    def test_end_refuses_passes_from_before_the_waiver(self) -> None:
        """Pass 1 (silent-bypass): a survivor pass recorded before granted_at,
        or passes without the forced cross-family call, are no IMC stop. (Two
        passes before the grant are harmonic-forge#1154's capped-epoch stop:
        no pass can run under the waiver, so none is dodged.)"""
        early = {"completed_at": "2026-10-17T00:00:00Z", "cross_family_ran": True}
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, **early}]}
        with self.assertRaises(SystemExit) as refused:
            self.end()
        self.assertIn("not at an IMC stop", str(refused.exception))
        self.assertTrue((self.state / f"{KEY}.waiver.json").exists())
        late_no_cf = {"completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": False}
        self.preclose["pass_history"] = [{"sha": "a", "surviving": 2, **late_no_cf},
                                         {"sha": "b", "surviving": 1, **late_no_cf}]
        with self.assertRaises(SystemExit):
            self.end()
        self.assertTrue((self.state / f"{KEY}.waiver.json").exists())

    def test_end_refuses_an_unruled_or_stale_epoch_cluster(self) -> None:
        self.preclose = {"status": "complete", "pass_history": [
            {"sha": "a", "surviving": 2, "epoch": 1, "completed_at": "2026-10-17T02:00:00Z", "cross_family_ran": True}],
            "mechanism_cluster": {"epoch": 0, "verdict": "REFORGE"}}
        with self.assertRaises(SystemExit):
            self.end()
        self.preclose["mechanism_cluster"] = {"epoch": 1}
        with self.assertRaises(SystemExit):
            self.end()
        # Pass 2 cross-family: an unrecognized verdict is not a stop.
        self.preclose["mechanism_cluster"] = {"epoch": 1, "verdict": "NOT_A_RULING"}
        with self.assertRaises(SystemExit):
            self.end()
        self.assertTrue((self.state / f"{KEY}.waiver.json").exists())

    def test_retry_after_archive_write_before_unlink_posts_once(self) -> None:
        """Reforge: a crash after the archived `ended` file is written but
        before the live journal is removed. The retry resumes the same run id,
        finds the prior post by marker and author, and does not repost."""
        gh = EndGh()
        real_unlink = Path.unlink
        def crash(path, *a, **kw):
            if path.name == f"{KEY}.waiver.json":
                raise OSError("killed")
            return real_unlink(path, *a, **kw)
        with patch.object(Path, "unlink", crash), self.assertRaises(OSError):
            self.end(gh)
        live = json.loads((self.state / f"{KEY}.waiver.json").read_text())
        self.assertEqual(live["status"], "ending")  # never rewritten as `ended`
        retry = EndGh(existing=[(URL, gh.posted_body or "")])
        final = self.end(retry, now=self.now + timedelta(minutes=5))
        self.assertEqual(final["end_comment_url"], URL)
        self.assertFalse(any("--method" in c for c in retry.calls))
        self.assertEqual(len(self.archived()), 1)
        self.assertFalse((self.state / f"{KEY}.waiver.json").exists())

    def test_resumes_a_legacy_ended_live_receipt_without_reposting(self) -> None:
        """Pass 2: a live receipt left `ended` (pre-reforge crash window)
        resumes its own run id instead of starting a fresh end."""
        path = self.state / f"{KEY}.waiver.json"
        data = json.loads(path.read_text())
        ended_at = imc_waiver._iso(self.now)
        data.update(status="ended", ended_at=ended_at, end_reason="r",
                    end_comment_url="https://x/first")
        path.write_text(json.dumps(data))
        gh = EndGh()
        final = self.end(gh, now=self.now + timedelta(minutes=5))
        self.assertEqual(final["end_comment_url"], "https://x/first")
        self.assertEqual(final["ended_at"], ended_at)
        self.assertFalse(any("--method" in c for c in gh.calls))

    def test_a_marker_from_another_author_is_not_the_end_comment(self) -> None:
        marker = imc_waiver.end_marker(KEY, imc_waiver._iso(self.now))
        forged = imc_waiver.end_heading(KEY) + "\n\n" + marker
        gh = EndGh(existing=[("https://x/forged", forged, "someone-else")])
        final = self.end(gh)
        self.assertNotEqual(final["end_comment_url"], "https://x/forged")
        self.assertEqual(sum(1 for c in gh.calls if "--method" in c), 1)

    def test_overlapping_ends_post_once(self) -> None:
        """Pass 2 (second-run), tightened in reforge pass 1 (test honesty):
        `end` holds a per-key lock, so a second run waits for the first.
        Posts are counted across BOTH runners; without the lock both read
        the same `recorded` receipt and both post."""
        import threading
        inside, release = threading.Event(), threading.Event()
        posted: list = []

        class Counting(EndGh):
            def __init__(self, slow: bool, **kw):
                super().__init__(**kw)
                self.slow = slow

            def __call__(self, argv, **kw):
                if "--method" in argv:
                    posted.append(1)
                    if self.slow:
                        inside.set()
                        release.wait(5)
                return super().__call__(argv, **kw)

        outcome: dict = {}

        def run(name, gh):
            try:
                outcome[name] = self.end(gh)
            except SystemExit as exc:
                outcome[name] = exc

        t = threading.Thread(target=run, args=("first", Counting(True)))
        t.start()
        inside.wait(5)
        t2 = threading.Thread(target=run, args=("second", Counting(False)))
        t2.start()
        t2.join(0.3)
        self.assertTrue(t2.is_alive(), "second end must wait on the lock")
        release.set()
        t.join(5)
        t2.join(5)
        self.assertEqual(len(posted), 1, "two overlapping ends posted twice")
        self.assertEqual(outcome["first"]["status"], "ended")

    def test_no_unconsumed_batch_target_and_no_hook_record_after_end(self) -> None:
        self.assertTrue(imc_waiver.live_merge_grant(KEY, self.batch))
        self.end()
        self.assertFalse(imc_waiver.live_merge_grant(KEY, self.batch))
        entry = json.loads(self.batch.read_text())[KEY]
        self.assertTrue(all(t["consumed"] for t in entry["targets"]))

    def test_end_puts_the_revoked_grant_on_record_as_ended(self) -> None:
        import merge_grant  # noqa: PLC0415
        with patch.object(merge_grant, "STATE_DIR", self.tmp / "merge-grants"), \
                patch.dict(imc_waiver.os.environ, {"LANE": "1"}), \
                patch.object(merge_grant.imc_waiver, "post_and_confirm", return_value=URL) as post:
            self.assertEqual(self.end()["status"], "ended")
        self.assertEqual([call.args[2].split("\n", 1)[0] for call in post.call_args_list],
                         [f"## Merge grant ended — {KEY}", f"## IMC ended — {KEY}"])

    def test_a_failed_grant_record_never_fails_the_end(self) -> None:
        import merge_grant  # noqa: PLC0415
        for fault in (SystemExit("refused"), RuntimeError("boom")):
            with self.subTest(fault=fault), patch.object(merge_grant, "sync", side_effect=fault):
                self.setUp()
                gh = EndGh()
                self.assertEqual(self.end(gh)["status"], "ended")
                self.assertTrue((gh.posted_body or "").startswith("## IMC ended"))
                self.assertFalse(imc_waiver.live_merge_grant(KEY, self.batch))

    def test_hook_record_archived_not_deleted(self) -> None:
        self.end()
        self.assertFalse((self.state / f"{KEY}.json").exists())
        self.assertEqual(len(self.archived("hook")), 1)
        with patch.dict(imc_waiver.os.environ, {"LANE": "1"}):
            with self.assertRaises(SystemExit) as raised:
                imc_waiver.record(KEY, branch="feat/892-x", now=self.now,
                                  batch_state_path=self.batch, runner=EndGh())
        self.assertIn("no IMC hook record", str(raised.exception))

    def test_retry_after_crash_posts_once_archives_once(self) -> None:
        class CrashOnPost(EndGh):
            def __call__(self, argv, **kw):
                if "--method" in argv:
                    return subprocess.CompletedProcess(argv, 1, "", "network down")
                return super().__call__(argv, **kw)

        with self.assertRaises(SystemExit):
            self.end(CrashOnPost())
        # A failed post leaves IMC enforced: nothing archived, the live
        # receipt still read by waiver_receipt (pass 1, fail-direction).
        self.assertEqual(len(self.archived()), 0)
        live = json.loads((self.state / f"{KEY}.waiver.json").read_text())
        self.assertEqual(live["status"], "ending")
        self.assertIsNotNone(imc_waiver.waiver_receipt("vitalharmony/harmonic-forge", 892))
        gh = EndGh()
        final = self.end(gh, now=self.now + timedelta(minutes=5))
        self.assertEqual(len(self.archived()), 1)
        self.assertEqual(final["status"], "ended")
        self.assertEqual(sum(1 for c in gh.calls if "--method" in c), 1)

    def test_a_marker_only_comment_is_not_the_end_comment(self) -> None:
        """Pass 1 (cross-family): a comment carrying only the end marker (an
        edited-down prior post) never counts; the full comment is posted."""
        marker = imc_waiver.end_marker(KEY, imc_waiver._iso(self.now))
        gh = EndGh(existing=[("https://x/edited", marker)])
        final = self.end(gh)
        self.assertEqual(sum(1 for c in gh.calls if "--method" in c), 1)
        self.assertNotEqual(final["end_comment_url"], "https://x/edited")

    def test_retry_after_post_does_not_repost(self) -> None:
        class CrashOnRefetch(EndGh):
            def __call__(self, argv, **kw):
                if ("--method" not in argv and "--paginate" not in argv
                        and list(argv[:3]) != ["gh", "api", "user"]):
                    return subprocess.CompletedProcess(argv, 1, "", "boom")
                return super().__call__(argv, **kw)

        first = CrashOnRefetch()
        with self.assertRaises(SystemExit):
            self.end(first)
        gh = EndGh(existing=[(URL, first.posted_body or "")])
        final = self.end(gh, now=self.now + timedelta(minutes=5))
        self.assertEqual(final["end_comment_url"], URL)
        self.assertFalse(any("--method" in c for c in gh.calls))
        self.assertEqual(len(self.archived()), 1)

    def test_end_with_nothing_to_end_refuses(self) -> None:
        self.end()
        with self.assertRaises(SystemExit) as raised:
            self.end()
        self.assertIn("no IMC waiver receipt", str(raised.exception))


HEAD = "a698528838af5652c987ef399986f2d36fb921e0"
#: After the grant (EndTests.now, 2026-10-17T01:02:03Z).
PLANNED_AT = "2026-10-17T02:00:00+00:00"
UNCHECKABLE = {"assumptions": [{"verdict": "uncheckable"}, {"verdict": "uncheckable"}]}
CHECKED = {"assumptions": [{"verdict": "uncheckable"}, {"verdict": "confirmed"}]}


class FailedCallStopTests(unittest.TestCase):
    """harmonic-forge#2064: a pass planned under the waiver whose cross-family
    call at the planned head, after the plan, did not run or checked nothing
    is an IMC stop, read from the ledger. Borrows EndTests' isolation (IMC
    state, BATCH state, preclose receipt, XF_LEDGER_ROOT) without re-running
    its tests."""

    end = EndTests.end

    def setUp(self) -> None:
        EndTests.setUp(self)
        self.preclose = {"status": "planned", "reviewed_sha": HEAD,
                         "planned_at": PLANNED_AT, "pass_history": []}

    def ledger_call(self, *, report: dict | None = UNCHECKABLE, status: str = "ok",
                    head: str | None = HEAD, called_at: str = "2026-10-17T03:00:00Z",
                    call_id: str = "call-1", folder: str = "vitalharmony__harmonic-forge__892") -> Path:
        record = {"status": status, "family": "codex", "caller_family": "claude",
                  "exit_code": 0 if status == "ok" else 1,
                  "binding": {"head_sha": head, "called_at": called_at, "call_id": call_id,
                              "issue": KEY}}
        if report is not None:
            record["report"] = report
        where = self.ledger / folder
        where.mkdir(parents=True, exist_ok=True)
        (where / f"{call_id}.brief").write_text("brief")
        path = where / f"{call_id}.jsonl"
        path.write_text(json.dumps(record) + "\n")
        return path

    def stop(self) -> str | None:
        return imc_waiver.imc_stop("vitalharmony/harmonic-forge", 892, imc_waiver._iso(self.now))

    def test_ac1_uncheckable_call_at_the_planned_head_is_the_stop(self) -> None:
        self.ledger_call()
        stop = self.stop()
        self.assertIsNotNone(stop)
        self.assertIn(f"failed cross-family call at planned head {HEAD[:12]}", stop)
        self.assertIn("checked nothing", stop)
        final = self.end()
        self.assertIn("failed cross-family call", final["end_stop"])
        self.assertFalse((self.state / f"{KEY}.waiver.json").exists())

    def test_ac1_a_call_that_did_not_run_is_the_stop(self) -> None:
        self.ledger_call(report=None, status="process-error")
        self.assertIn("did not run", self.stop() or "")

    def test_ac2_checked_ledger_call_is_no_stop(self) -> None:
        self.ledger_call(report=CHECKED)
        self.assertIsNone(self.stop())
        gh = EndGh()
        with self.assertRaises(SystemExit) as refused:
            self.end(gh)
        self.assertIn("not at an IMC stop", str(refused.exception))
        self.assertTrue((self.state / f"{KEY}.waiver.json").exists())
        self.assertEqual(gh.calls, [])

    def test_ac3_receipt_not_planned_is_no_stop(self) -> None:
        self.ledger_call()
        self.preclose = {**self.preclose, "status": "complete"}
        self.assertIsNone(self.stop())

    def test_ac3_plan_before_the_waiver_is_no_stop(self) -> None:
        self.ledger_call()
        self.preclose = {**self.preclose, "planned_at": "2026-10-17T00:00:00+00:00"}
        self.assertIsNone(self.stop())

    def test_ac3_call_at_another_head_is_no_stop(self) -> None:
        self.ledger_call(head="b" * 40)
        self.assertIsNone(self.stop())

    def test_ac3_call_before_the_plan_is_no_stop(self) -> None:
        self.ledger_call(called_at="2026-10-17T01:30:00Z")
        self.assertIsNone(self.stop())

    def test_ac3_no_grant_time_is_no_stop(self) -> None:
        self.ledger_call()
        self.assertIsNone(imc_waiver.imc_stop("vitalharmony/harmonic-forge", 892, None))

    def test_ac3_receipt_without_a_head_is_no_stop(self) -> None:
        """Preclose pass 1 finding 3: the ledger record's head is null too (what
        cross_family_call.sh writes for a non-git --cwd), so only the head
        guard, not the head comparison, keeps this from being a stop."""
        self.ledger_call(head=None)
        receipt = dict(self.preclose)
        del receipt["reviewed_sha"]
        self.preclose = receipt
        self.assertIsNone(self.stop())
        # Sticky-wicket patch 2: the record's head is "" too, so the head
        # comparison "" == "" would match and only the `or not head` guard
        # keeps this from being a stop.
        for path in self.ledger.glob("*/*"):
            path.unlink()
        self.ledger_call(head="")
        self.preclose = {**receipt, "reviewed_sha": ""}
        self.assertIsNone(self.stop())

    def test_ac2_checked_retry_after_a_failed_call_is_no_stop(self) -> None:
        """Preclose pass 1 finding 1: a failed call, then a retry at the same
        planned head that checked an assumption. The pass can be completed,
        so it is no stop, whichever entry the ledger lists first."""
        for failed_id, checked_id in (("call-1", "call-2"), ("call-2", "call-1")):
            with self.subTest(failed=failed_id):
                for path in self.ledger.glob("*/*"):
                    path.unlink()
                self.ledger_call(call_id=failed_id, called_at="2026-10-17T03:00:00Z")
                self.ledger_call(call_id=checked_id, report=CHECKED,
                                 called_at="2026-10-17T03:10:00Z")
                self.assertIsNone(self.stop())

    def test_a_non_hashable_verdict_is_not_checked(self) -> None:
        """Preclose pass 1 finding 4: a JSON-array verdict is not a check and
        never crashes `end` with TypeError."""
        self.ledger_call(report={"assumptions": [{"verdict": ["confirmed"]}]})
        self.assertIn("checked nothing", self.stop() or "")

    def test_ac4_unreadable_ledger_entry_refuses_and_changes_nothing(self) -> None:
        bad = self.ledger / "vitalharmony__harmonic-forge__892"
        bad.mkdir(parents=True)
        (bad / "broken.jsonl").write_text("{not json\n")
        (bad / "broken.brief").write_text("brief")
        live = self.state / f"{KEY}.waiver.json"
        before = live.read_bytes()
        gh = EndGh()
        with self.assertRaises(SystemExit) as refused:
            self.end(gh)
        message = str(refused.exception)
        self.assertIn("cross-family ledger", message)
        # Preclose pass 1 finding 2: the bad entry itself is named.
        self.assertIn(str(bad / "broken.jsonl"), message)
        self.assertNotIn("not at an IMC stop", message)
        self.assertEqual(live.read_bytes(), before)
        self.assertEqual(gh.calls, [])
        self.assertTrue(imc_waiver.live_merge_grant(KEY, self.batch))

    def test_ac4_deeply_nested_ledger_entry_names_the_entry(self) -> None:
        """Sticky-wicket patch 1: 10,000 nested arrays raise RecursionError,
        not ValueError; the refusal still names the entry."""
        bad = self.ledger / "vitalharmony__harmonic-forge__892"
        bad.mkdir(parents=True)
        (bad / "deep.jsonl").write_text("[" * 10_000 + "]" * 10_000 + "\n")
        (bad / "deep.brief").write_text("brief")
        live = self.state / f"{KEY}.waiver.json"
        before = live.read_bytes()
        gh = EndGh()
        with self.assertRaises(SystemExit) as refused:
            self.end(gh)
        message = str(refused.exception)
        self.assertIn(str(bad / "deep.jsonl"), message)
        self.assertNotIn("not at an IMC stop", message)
        self.assertEqual(live.read_bytes(), before)
        self.assertEqual(gh.calls, [])

    def test_unkeyed_failed_call_at_the_head_is_the_stop(self) -> None:
        """`xf_ledger.entries` reads the issue's folder and `_unkeyed`."""
        self.ledger_call(folder="_unkeyed")
        self.assertIsNotNone(self.stop())

    def test_f1481_shape_is_the_stop(self) -> None:
        """The live case: pass 1 before the grant, a PATCH cluster, pass 2
        planned after the grant, its call ran but checked nothing."""
        self.preclose = {"status": "planned", "reviewed_sha": HEAD,
                         "planned_at": PLANNED_AT,
                         "pass_history": [{"sha": "db83083d7fac", "surviving": 2,
                                           "completed_at": "2026-10-17T00:15:50Z",
                                           "cross_family_ran": True}],
                         "mechanism_cluster": {"epoch": 0, "verdict": "PATCH"}}
        self.ledger_call(head="db83083d7fac587ef2b26cf470340986fa4f9e34", report=CHECKED,
                         called_at="2026-10-17T00:14:02Z", call_id="call-0")
        self.ledger_call(called_at="2026-10-17T03:34:35Z")
        self.assertIn("failed cross-family call", self.stop() or "")


class EndRuleTextTests(unittest.TestCase):
    def test_r0384_names_end_and_r0229(self) -> None:
        # harmonic-forge#1775: R-0384 moved out of the always-loaded lane-shorthand.md.
        text = (HERE.parent.parent / "rules" / "lane-tooling-reference.md").read_text(encoding="utf-8")
        span = text.split("<!-- R-0384 -->", 1)[1].split("<!-- /R-0384 -->", 1)[0]
        flat = " ".join(span.split())
        self.assertIn("imc_waiver.py end --key <K>", flat)
        self.assertIn("after which R-0229 is owed", flat)


class StateDirTests(unittest.TestCase):
    def test_default_state_dir_resolves_home_at_call_time(self) -> None:
        with tempfile.TemporaryDirectory() as home, patch.dict("os.environ", {"HOME": home}):
            self.assertEqual(imc_waiver.state_dir(), Path(home) / ".claude" / "state" / "imc")



class StateRunner:
    """Answers `gh api repos/<repo>/issues/<N> --jq .state` from `states`."""

    def __init__(self, states: dict[int, str]) -> None:
        self.states = states
        self.calls: list[list[str]] = []

    def __call__(self, argv, **_kw):
        self.calls.append(list(argv))
        number = int(argv[2].rsplit("/", 1)[1])
        return subprocess.CompletedProcess(argv, 0, self.states.get(number, "open") + "\n", "")


class RetireTests(unittest.TestCase):
    """harmonic-forge#1124 AC1/AC4/AC6. Every path is a temp dir."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.state = self.tmp / "imc"
        self.state.mkdir()
        patcher = patch.object(imc_waiver, "IMC_STATE_DIR", self.state)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = datetime(2026, 10, 21, 12, 0, 0, tzinfo=timezone.utc)

    def files(self, key: str = KEY, granted: datetime | None = None) -> None:
        (self.state / f"{key}.json").write_text(json.dumps(
            {"key": key, "granted_at": imc_waiver._iso(granted or self.now)}))
        (self.state / f"{key}.waiver.json").write_text(json.dumps(
            {"key": key, "status": "recorded", "comment_url": URL}))

    def test_retire_refuses_open_issue(self) -> None:
        self.files()
        with self.assertRaises(SystemExit):
            imc_waiver.retire(KEY, reason="closed", now=self.now, runner=StateRunner({892: "open"}))
        self.assertTrue((self.state / f"{KEY}.json").exists())
        self.assertTrue((self.state / f"{KEY}.waiver.json").exists())

    def test_retire_archives_never_deletes(self) -> None:
        self.files()
        moved = imc_waiver.retire(KEY, reason="closed", now=self.now,
                                  runner=StateRunner({892: "closed"}))
        stamp = imc_waiver._stamp(self.now)
        archive = self.state / "archive"
        hook = archive / f"{KEY}.hook.{stamp}.json"
        receipt = archive / f"{KEY}.waiver.{stamp}.json"
        self.assertEqual(sorted(moved), sorted([hook, receipt]))
        self.assertEqual(json.loads(hook.read_text())["key"], KEY)
        data = json.loads(receipt.read_text())
        self.assertEqual(data["comment_url"], URL)
        self.assertEqual(data["status"], "recorded")
        self.assertEqual(data["retired_at"], imc_waiver._iso(self.now))
        self.assertEqual(data["retire_reason"], "closed")
        self.assertFalse((self.state / f"{KEY}.json").exists())
        self.assertFalse((self.state / f"{KEY}.waiver.json").exists())
        # flock on this file is `end`'s exclusion: retire never unlinks it.
        self.assertTrue((self.state / f"{KEY}.end.lock").exists())

    def test_end_holders_still_serialize_after_retire(self) -> None:
        """Pass 2 #2: an `end` that opened the lock file while retire held it
        must still exclude a later holder once retire is done."""
        import fcntl
        self.files()
        early: list = []
        real_write = imc_waiver.write_json_atomic

        def opened_mid_retire(path, data):
            early.append(open(self.state / f"{KEY}.end.lock", "a+"))
            return real_write(path, data)
        with patch.object(imc_waiver, "write_json_atomic", side_effect=opened_mid_retire):
            imc_waiver.retire(KEY, reason="closed", known_closed=True, now=self.now)
        self.assertEqual(len(early), 1)
        first = early[0]
        self.addCleanup(first.close)
        fcntl.flock(first, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with imc_waiver._end_lock(KEY, blocking=False) as second:
            self.assertFalse(second, "two `end` holders on one key at once")

    def test_retire_same_second_never_overwrites(self) -> None:
        self.files()
        imc_waiver.retire(KEY, reason="closed", known_closed=True, now=self.now)
        self.files()
        imc_waiver.retire(KEY, reason="closed", known_closed=True, now=self.now)
        self.assertEqual(len(list((self.state / "archive").glob("*.json"))), 4)

    def test_retire_refuses_an_interrupted_end(self) -> None:
        self.files()
        (self.state / f"{KEY}.waiver.json").write_text(json.dumps({"status": "ending"}))
        with self.assertRaises(SystemExit):
            imc_waiver.retire(KEY, reason="closed", known_closed=True, now=self.now)
        self.assertTrue((self.state / f"{KEY}.waiver.json").exists())

    def test_nonblocking_retire_skips_held_lock(self) -> None:
        import fcntl
        self.files()
        import threading
        got: list = []
        with open(self.state / f"{KEY}.end.lock", "a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            worker = threading.Thread(target=lambda: got.append(imc_waiver.retire(
                KEY, reason="closed", known_closed=True, now=self.now, blocking=False)))
            worker.start()
            worker.join(2)
            finished = not worker.is_alive()
            # Assert after releasing the lock, so a blocking retire cannot hang the suite.
        worker.join(5)
        self.assertTrue(finished, "retire(blocking=False) waited on a held lock")
        self.assertEqual(got, [[]])
        self.assertTrue((self.state / f"{KEY}.json").exists())
        self.assertTrue((self.state / f"{KEY}.waiver.json").exists())

    def test_expired_orphan_hook_record_stays_and_reads_absent(self) -> None:
        """AC4 as amended: an expired, receipt-less hook record is left where
        it is; `live_hook_record()` already treats it as absent."""
        old = self.now - timedelta(hours=imc_waiver.TTL_HOURS + 1)
        (self.state / "F1.json").write_text(json.dumps({"granted_at": imc_waiver._iso(old)}))
        self.assertIsNone(imc_waiver.live_hook_record("F1", now=self.now))
        self.assertTrue((self.state / "F1.json").exists())
        self.assertFalse(hasattr(imc_waiver, "archive_expired_hook_records"))

    def test_all_closed_reads_named_issues_only(self) -> None:
        self.files("F900")
        self.files("F901")
        (self.state / "F902.json").write_text(json.dumps({"granted_at": imc_waiver._iso(self.now)}))
        runner = StateRunner({900: "closed", 901: "open", 902: "closed"})
        out = __import__("io").StringIO()
        with patch("sys.stdout", out):
            self.assertEqual(imc_waiver.retire_all_closed(runner=runner), 0)
        self.assertEqual(len(runner.calls), 3)
        for argv in runner.calls:
            self.assertEqual(argv[:2], ["gh", "api"])
            self.assertRegex(argv[2], r"^repos/vitalharmony/harmonic-forge/issues/\d+$")
            self.assertNotIn("search", " ".join(argv))
        text = out.getvalue()
        self.assertIn("retired F900:", text)
        self.assertIn("kept F901: open", text)
        self.assertIn("retired F902:", text)
        self.assertTrue((self.state / "F901.waiver.json").exists())
        self.assertFalse((self.state / "F900.waiver.json").exists())
        self.assertFalse((self.state / "F902.json").exists())



class RearmAfterEndTests(unittest.TestCase):
    """harmonic-forge#1145 K6: `end` revokes the key's merge targets; the
    operator's next `BATCH K IMC K` line re-arms the grant through the hook,
    so `record` passes its grant check and preclose's IMC guard finds the
    matching receipt."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "imc"
        self.batch = self.tmp / "batch-authorized.json"
        for target, value in ((imc_waiver, ("IMC_STATE_DIR", self.state)),
                              (batch_auth, ("STATE_PATH", self.batch))):
            patcher = patch.object(target, *value)
            patcher.start()
            self.addCleanup(patcher.stop)
        lane = patch.dict(imc_waiver.os.environ, {"LANE": "1"})
        lane.start()
        self.addCleanup(lane.stop)
        import preclose_check  # noqa: PLC0415
        self.preclose = sticky_receipt()
        finder = patch.object(preclose_check, "find_receipt",
                              lambda repo, issue: self.preclose)
        finder.start()
        self.addCleanup(finder.stop)

    def hook_record(self, granted: datetime) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / f"{KEY}.json").write_text(json.dumps({
            "key": KEY, "repo": "vitalharmony/harmonic-forge", "issue": 892,
            "granted_at": imc_waiver._iso(granted), "session_id": "sess-1",
            "line": f"BATCH {KEY} IMC {KEY}", "hook_version": "1"}))

    def test_k6_end_then_operator_line_rearms_record_and_guard(self) -> None:
        import expand_lane_shorthand as hook  # noqa: PLC0415

        # The waiver predates sticky_receipt()'s two passes (02:00Z), so `end` is at its IMC stop.
        first = datetime(2026, 10, 17, 1, 2, 3, tzinfo=timezone.utc)
        self.hook_record(first)
        batch_auth.authorize([KEY], actions=["gh pr merge"], state_path=self.batch)
        imc_waiver.record(KEY, branch="fix/892-x", now=first,
                          batch_state_path=self.batch, runner=FakeGh())
        imc_waiver.end(KEY, reason="sticky-wicket PATCH", now=first + timedelta(hours=2),
                       batch_state_path=self.batch, runner=EndGh())
        self.assertFalse(imc_waiver.live_merge_grant(KEY, self.batch))

        receipt = hook.authorize_batch(f"BATCH {KEY} IMC {KEY}", state_path=self.batch)
        self.assertIn(f"re-armed {KEY}", receipt)
        self.assertNotIn(f"extended {KEY}", receipt)
        self.assertTrue(imc_waiver.live_merge_grant(KEY, self.batch))

        second = first + timedelta(hours=3)
        self.hook_record(second)
        recorded = imc_waiver.record(KEY, branch="fix/892-x", now=second,
                                     batch_state_path=self.batch, runner=FakeGh())
        self.assertEqual(recorded["status"], "recorded")
        self.assertEqual(recorded["granted_at"], imc_waiver._iso(second))
        self.assertIsNone(imc_waiver.unmatched_hook_record(
            "vitalharmony/harmonic-forge", 892, second))

class IsoUtcTests(unittest.TestCase):
    """harmonic-forge#1956: `_iso` labels only a UTC instant with `Z`."""

    def test_local_offset_moment_is_converted_to_utc(self) -> None:
        local = datetime(2026, 12, 15, 8, 9, tzinfo=timezone(timedelta(hours=-8)))
        self.assertEqual(imc_waiver._iso(local), "2026-12-15T16:09:00Z")

    def test_utc_moment_is_unchanged(self) -> None:
        self.assertEqual(imc_waiver._iso(datetime(2026, 12, 15, 16, 9, tzinfo=timezone.utc)),
                         "2026-12-15T16:09:00Z")

    def test_naive_moment_is_read_as_utc(self) -> None:
        self.assertEqual(imc_waiver._iso(datetime(2026, 12, 15, 16, 9)), "2026-12-15T16:09:00Z")


if __name__ == "__main__":
    unittest.main()
