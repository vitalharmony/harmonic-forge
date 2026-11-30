#!/usr/bin/env python3
"""harmonic-forge#687 — the owed-handoff obligation and its Stop hook.

Written AC4 and AC5 first, per the handoff: they are the two that would
otherwise be missed, and AC4 is the observed failure shape (hrse#1919 —
issue created, board-field write rejected, non-zero exit) rather than a
hypothetical.

Every test redirects `handoff_owed.OWED_DIR` into a temp directory. The
module resolves it at import time into a module-level constant, so it is
patched with `mock.patch.object` exactly as `test_statusline_compaction.py`
does for `MARKER_DIR` — reassigning `Path.home()` would not reach it.
"""
from __future__ import annotations

import calendar
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))

import enforce_handoff_owed as hook  # noqa: E402
import handoff_owed  # noqa: E402

REPO = "vitalharmony/harmonic-forge"
_REAL_READ_ISSUE = handoff_owed.read_issue
GH_ISSUE = Path(__file__).resolve().parent.parent / "gh" / "gh_issue.py"


class _TempStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(
            handoff_owed, "OWED_DIR", Path(self._tmp.name) / "handoff_owed")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)
        # harmonic-forge#1691: decide() reads each owed issue; no test reaches
        # the network. An unreadable issue keeps the record, as before #1691.
        reader = mock.patch.object(handoff_owed, "read_issue",
                                   return_value=(None, "stubbed: no network in tests"))
        reader.start()
        self.addCleanup(reader.stop)

    def block_reason(self, session: str) -> str:
        verdict, reason = hook.decide({"session_id": session})
        return reason if verdict == "block" else ""


class DeferralRouteText(_TempStore):
    """harmonic-forge#1382 C2: a parking filing's block names the deferral retry,
    never a handoff command R-0404 would refuse."""

    def test_a_deferral_entry_names_the_retry_not_a_handoff(self) -> None:
        handoff_owed.record(REPO, 77, "u", key="s-def",
                            route={"kind": "deferral", "milestone": "Later",
                                   "trigger": "0.4 planning", "owner": "operator"})
        reason = self.block_reason("s-def")
        self.assertIn("--defer-existing 77", reason)
        self.assertIn("--deferral-trigger '0.4 planning'", reason)
        self.assertNotIn("--kind handoff", reason)
        self.assertIn("Route 2 below does not apply", reason)

    def test_an_ordinary_entry_still_names_the_handoff(self) -> None:
        handoff_owed.record(REPO, 78, "u", key="s-plain")
        reason = self.block_reason("s-plain")
        self.assertIn("--kind handoff", reason)
        self.assertNotIn("--defer-existing", reason)


class AC4BoardWriteFailure(_TempStore):
    """A run that creates the issue and THEN fails must still owe a handoff."""

    def test_the_record_is_written_before_anything_that_can_fail(self):
        """The ordering IS the acceptance criterion.

        `gh_issue.py` records immediately after `create_issue()` returns a
        URL and before board resolution, so all three post-creation exits
        (no-board-with-requested-fields, `add_to_board()` failure, success)
        are already covered by one placement. This asserts the source
        ordering directly, because a later refactor that moves the record
        below the board writes would pass every other test in this file
        while reintroducing hrse#1919 exactly.
        """
        source = GH_ISSUE.read_text(encoding="utf-8")
        record_at = source.index("handoff_owed.record,")  # via _contained (harmonic-forge#1578)
        board_at = source.index("resolve_board_for_repo(args.repo)")
        self.assertLess(
            record_at, board_at,
            "the obligation must be recorded before board resolution — "
            "hrse#1919 created the issue and then exited non-zero")

    def test_a_nonzero_exit_does_not_discard_the_record(self):
        """Simulates the run: record written, then the process exits 1."""
        handoff_owed.record(REPO, 1919, "https://x/issues/1919", key="s1")
        self.assertEqual(len(handoff_owed.outstanding("s1")), 1)
        self.assertIn("1919", self.block_reason("s1"))

    def test_a_failed_creation_records_nothing(self):
        """No issue means no obligation — a block nobody can discharge is
        the one outcome worse than missing the block entirely."""
        self.assertEqual(handoff_owed.outstanding("s1"), [])
        self.assertEqual(self.block_reason("s1"), "")


class AC5IndependentObligations(_TempStore):
    """Two issues in one turn are two obligations; discharging one keeps
    the other."""

    def setUp(self) -> None:
        super().setUp()
        handoff_owed.record(REPO, 701, "https://x/issues/701", key="s1")
        handoff_owed.record(REPO, 702, "https://x/issues/702", key="s1")

    def test_both_are_recorded(self):
        self.assertEqual(
            sorted(e["issue"] for e in handoff_owed.outstanding("s1")),
            [701, 702])

    def test_discharging_one_still_blocks_on_the_other(self):
        handoff_owed.discharge(REPO, 701)
        reason = self.block_reason("s1")
        self.assertIn("702", reason)
        self.assertNotIn("701", reason)

    def test_discharging_both_allows_the_stop(self):
        handoff_owed.discharge(REPO, 701)
        handoff_owed.discharge(REPO, 702)
        self.assertEqual(self.block_reason("s1"), "")
        self.assertEqual(hook.decide({"session_id": "s1"})[0], "allow")

    def test_the_same_number_in_a_different_repo_is_a_different_obligation(self):
        """`hrse#701` and `harmonic-forge#701` are not the same issue."""
        handoff_owed.record("vitalharmony/hrse", 701, key="s1")
        handoff_owed.discharge(REPO, 701)
        self.assertEqual(
            [(e["repo"], e["issue"]) for e in handoff_owed.outstanding("s1")],
            [(REPO, 702), ("vitalharmony/hrse", 701)])


class AC1Blocking(_TempStore):
    def test_a_turn_with_no_filing_is_never_blocked(self):
        self.assertEqual(hook.decide({"session_id": "quiet"}), ("allow", ""))

    def test_the_message_names_the_issue_and_the_literal_command(self):
        handoff_owed.record(REPO, 687, "https://x/issues/687", key="s1")
        reason = self.block_reason("s1")
        self.assertIn(f"{REPO}#687", reason)
        self.assertIn("mise run l1-post", reason)
        self.assertIn("--kind handoff", reason)
        self.assertIn("--issue 687", reason)

    def test_all_three_discharge_routes_are_named(self):
        """Risk 1 from the accepted plan: `l1_post.py` validates handoff
        shape, so a session whose handoff is rejected must be able to see
        the other two routes at the moment it is stuck."""
        handoff_owed.record(REPO, 687, key="s1")
        reason = self.block_reason("s1")
        self.assertIn("--handoff-exception", reason)
        self.assertIn("stale", reason)

    def test_the_recursion_guard_is_honoured_first(self):
        handoff_owed.record(REPO, 687, key="s1")
        with mock.patch.object(sys, "stdin",
                               _stdin({"session_id": "s1", "stop_hook_active": True})):
            with mock.patch("builtins.print") as printed:
                self.assertEqual(hook.main(), 0)
        printed.assert_not_called()

    def test_a_missing_session_id_never_blocks(self):
        """Without a key there is no way to attribute an obligation to this
        turn, and blocking on someone else's record is worse than missing."""
        handoff_owed.record(REPO, 687, key="s1")
        self.assertEqual(hook.decide({"session_id": ""}), ("allow", ""))
        self.assertEqual(hook.decide({}), ("allow", ""))

    def test_an_unreadable_store_never_blocks(self):
        """Exercised through the real filesystem, not by mocking `_read`.

        The first version of this test patched `_read` to raise `OSError` —
        which cannot happen, because `_read` already catches it. That test
        would have passed against a `decide()` with no defence at all while
        asserting nothing about the code as it actually runs. A store whose
        session file is unreadable is the real shape, so that is what this
        makes.
        """
        import os
        handoff_owed.OWED_DIR.mkdir(parents=True, exist_ok=True)
        unreadable = handoff_owed.OWED_DIR / "s1.json"
        unreadable.write_text(json.dumps([{"repo": REPO, "issue": 687}]),
                              encoding="utf-8")
        os.chmod(unreadable, 0o000)
        self.addCleanup(os.chmod, unreadable, 0o600)
        self.assertEqual(hook.decide({"session_id": "s1"})[0], "allow")

    def test_a_store_that_raises_at_any_depth_still_ends_the_turn(self):
        """`main()` is the production contract: a hook that can wedge a
        session into never ending its turn is worse than one that misses a
        stop. Asserted against a failure injected below every guard."""
        with mock.patch.object(hook, "decide", side_effect=RuntimeError):
            with mock.patch.object(sys, "stdin", _stdin({"session_id": "s1"})):
                with mock.patch("builtins.print") as printed:
                    self.assertEqual(hook.main(), 0)
        printed.assert_not_called()


class F1031QuestionEndsTurn(_TempStore):
    """harmonic-forge#1031 AC2/AC3: refused, allowed, question-ends-turn."""

    def _transcript(self, text: str) -> str:
        path = Path(self._tmp.name) / "t.jsonl"
        record = {"type": "assistant",
                  "message": {"content": [{"type": "text", "text": text}]}}
        path.write_text(json.dumps(record) + "\n", encoding="utf-8")
        return str(path)

    def _owe(self, session: str) -> None:
        handoff_owed.record(REPO, 1031, "u", key=session)

    def test_refused_when_the_turn_ends_with_a_statement(self):
        self._owe("s")
        verdict, reason = hook.decide(
            {"session_id": "s", "transcript_path": self._transcript("Filed it. Done.")})
        self.assertEqual(verdict, "block")
        self.assertIn("#1031", reason)

    def test_allowed_with_nothing_owed(self):
        verdict, _ = hook.decide(
            {"session_id": "s", "transcript_path": self._transcript("Done.")})
        self.assertEqual(verdict, "allow")

    def test_allowed_when_the_turn_ends_with_a_question(self):
        self._owe("s")
        verdict, _ = hook.decide({"session_id": "s", "transcript_path":
                                  self._transcript("Should this be a parent epic?")})
        self.assertEqual(verdict, "allow")

    def test_decisions_needed_none_is_not_a_question(self):
        self._owe("s")
        text = "Filed.\n\n## DECISIONS NEEDED\n\n**None**\n"
        verdict, _ = hook.decide(
            {"session_id": "s", "transcript_path": self._transcript(text)})
        self.assertEqual(verdict, "block")

    def _verdict(self, text: str) -> str:
        self._owe("s")
        verdict, _ = hook.decide(
            {"session_id": "s", "transcript_path": self._transcript(text)})
        return verdict

    def test_a_heading_ending_in_a_question_mark_does_not_escape(self):
        """Survivors 1/2 (sticky-wicket PATCH 6222366002)."""
        text = "### What changed?\nFiled it.\n\n## DECISIONS NEEDED\nNone\n"
        self.assertEqual(self._verdict(text), "block")

    def test_a_quoted_question_does_not_escape(self):
        self.assertEqual(self._verdict("> did you mean X?\n\nFiled it."), "block")

    def test_a_question_in_a_code_fence_does_not_escape(self):
        text = "Filed.\n```sql\nSELECT * FROM t WHERE id = ?\n```\nDone."
        self.assertEqual(self._verdict(text), "block")

    def test_a_list_marker_none_decisions_section_does_not_escape(self):
        """Survivor 4: `- None` read as a live decision."""
        self.assertEqual(
            self._verdict("Filed.\n\n## DECISIONS NEEDED\n- None\n"), "block")

    def test_real_question_shapes_escape(self):
        """Survivor 5 plus the sticky-wicket positive cases."""
        for text in ("Filed it.\n\nProceed?", "1. Merge now?",
                     "**Merge now?**", "Merge now? I need your answer."):
            with self.subTest(text=text):
                self.assertEqual(self._verdict(text), "allow")

    def test_a_self_answered_question_does_not_escape(self):
        """Post-verdict survivor 1: a question answered on its own line."""
        self.assertEqual(self._verdict("Is it done? Yes, it is."), "block")

    def test_a_question_after_mixed_fences_escapes(self):
        """Post-verdict survivor 2: a fence closes only on the same char and
        a run at least as long (CommonMark)."""
        for text in ("```markdown\n~~~\n```\n\nProceed?",
                     "````markdown\n```\n````\n\nProceed?"):
            with self.subTest(text=text):
                self.assertEqual(self._verdict(text), "allow")

    def test_an_unreadable_transcript_keeps_the_block(self):
        self._owe("s")
        verdict, _ = hook.decide(
            {"session_id": "s", "transcript_path": "/nonexistent/t.jsonl"})
        self.assertEqual(verdict, "block")


class AC6PositiveSignalOnly(_TempStore):
    def test_an_issue_created_by_another_route_produces_no_obligation(self):
        """The obligation exists only because `gh_issue.py` wrote it. This
        is the gate-on-presence design `block_missing_preclose_inspection.py`
        was corrected into — gating on absence made an ordinary action
        deniable with a lie as its only escape."""
        self.assertEqual(hook.decide({"session_id": "s1"}), ("allow", ""))


class AC3ExceptionRequiresAReason(unittest.TestCase):
    """The exception is refused at the parser, before anything is filed."""

    def _run(self, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(GH_ISSUE), "--repo", REPO,
             "--title", "t", "--milestone", "Later", *extra],
            capture_output=True, text=True)

    def test_an_exception_without_a_reason_is_refused(self):
        result = self._run("--handoff-exception", "parent-epic")
        self.assertEqual(result.returncode, 2)
        self.assertIn("requires --handoff-exception-reason", result.stderr)

    def test_an_empty_reason_is_refused(self):
        result = self._run("--handoff-exception", "parent-epic",
                           "--handoff-exception-reason", "   ")
        self.assertEqual(result.returncode, 2)

    def test_a_reason_naming_no_rule_is_refused(self):
        result = self._run("--handoff-exception-reason", "because")
        self.assertEqual(result.returncode, 2)
        self.assertIn("names no rule", result.stderr)

    def test_an_unrecognised_exception_is_refused(self):
        result = self._run("--handoff-exception", "i-am-busy",
                           "--handoff-exception-reason", "r")
        self.assertEqual(result.returncode, 2)

    def test_blocked_on_prerequisite_without_blocked_by_is_refused(self):
        """harmonic-forge#1381 AC1: refused at the parser, naming the flag."""
        result = self._run("--handoff-exception", "blocked-on-prerequisite",
                           "--handoff-exception-reason", "waits on F1")
        self.assertEqual(result.returncode, 2)
        self.assertIn("requires --blocked-by", result.stderr)

    def test_blocked_by_with_another_exception_is_refused(self):
        result = self._run("--handoff-exception", "parent-epic",
                           "--handoff-exception-reason", "r",
                           "--blocked-by", "vitalharmony/harmonic-forge#1")
        self.assertEqual(result.returncode, 2)

    def test_a_malformed_blocker_is_refused(self):
        result = self._run("--handoff-exception", "blocked-on-prerequisite",
                           "--handoff-exception-reason", "r", "--blocked-by", "F1290")
        self.assertEqual(result.returncode, 2)
        self.assertIn("is not OWNER/REPO#N", result.stderr)


class AC3ExceptionPostsItsReason(_TempStore):
    def setUp(self) -> None:
        super().setUp()
        import gh_issue
        self.gh_issue = gh_issue
        self.args = mock.Mock(repo=REPO, handoff_exception="parent-epic",
                              handoff_exception_reason="children carry the work",
                              blocked_by=None)
        handoff_owed.record(REPO, 700, key="s1")

    def _blocked(self, listed_ids: str, lookup_rc: int = 0):
        """A `_run` stand-in for the blocked-on-prerequisite path: the blocker
        lookup returns id 42, the POST answers whatever, the re-read lists
        `listed_ids`, the comment posts."""
        self.args.handoff_exception = "blocked-on-prerequisite"
        self.args.blocked_by = "vitalharmony/harmonic-forge#1290"
        calls: list[list[str]] = []

        def run(cmd, check=False):
            calls.append(cmd)
            joined = " ".join(cmd)
            if joined.endswith("issues/1290 --jq .id"):
                return mock.Mock(returncode=lookup_rc, stdout="42\n", stderr="")
            if "-X POST" in joined and "blocked_by" in joined:
                return mock.Mock(returncode=1, stdout="", stderr="422 already been taken")
            if "blocked_by" in joined:
                return mock.Mock(returncode=0, stdout=listed_ids, stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")
        return run, calls

    def test_blocked_on_prerequisite_links_then_posts_then_clears(self):
        """AC2: the link is confirmed by re-read (a 422 duplicate still counts
        when the blocker is listed), and only then the comment and discharge."""
        run, calls = self._blocked("42\n")
        with mock.patch.object(self.gh_issue, "_run", side_effect=run):
            self.assertTrue(self.gh_issue._discharge_exception(self.args, 700, "https://x/700"))
        posts = [i for i, c in enumerate(calls) if "-X" in c and "POST" in c]
        link = next(i for i in posts if "blocked_by" in " ".join(calls[i]))
        comment = next(i for i in posts if "comments" in " ".join(calls[i]))
        self.assertLess(link, comment)
        self.assertIn("issue_id=42", calls[link])
        self.assertEqual(handoff_owed.outstanding("s1"), [])

    def test_an_unlisted_link_leaves_the_obligation_standing(self):
        """AC2: a write the re-read does not show posts no discharge."""
        run, calls = self._blocked("7\n")
        with mock.patch.object(self.gh_issue, "_run", side_effect=run):
            self.assertFalse(self.gh_issue._discharge_exception(self.args, 700, "https://x/700"))
        self.assertFalse(any("comments" in " ".join(c) for c in calls))
        self.assertEqual(len(handoff_owed.outstanding("s1")), 1)

    def test_an_unreadable_blocker_leaves_the_obligation_standing(self):
        run, calls = self._blocked("42\n", lookup_rc=1)
        with mock.patch.object(self.gh_issue, "_run", side_effect=run):
            self.assertFalse(self.gh_issue._discharge_exception(self.args, 700, "https://x/700"))
        self.assertEqual(len(handoff_owed.outstanding("s1")), 1)

    def test_parent_epic_writes_no_link(self):
        """AC6: the other exceptions behave exactly as before."""
        for exception in ("parent-epic", "deferred-design-record"):
            self.args.handoff_exception = exception
            with mock.patch.object(self.gh_issue, "_run",
                                   return_value=mock.Mock(returncode=0, stderr="")) as run:
                self.assertTrue(self.gh_issue._discharge_exception(self.args, 700, "https://x/700"))
            self.assertFalse(any("blocked_by" in " ".join(c[0][0]) for c in run.call_args_list))

    def test_the_reason_is_posted_to_the_issue_then_the_record_clears(self):
        with mock.patch.object(self.gh_issue, "_run",
                               return_value=mock.Mock(returncode=0, stderr="")) as run:
            self.assertTrue(
                self.gh_issue._discharge_exception(self.args, 700, "https://x/700"))
        body = next(a for a in run.call_args[0][0] if a.startswith("body="))
        self.assertIn("children carry the work", body)
        self.assertIn("parent-epic", body)
        self.assertEqual(handoff_owed.outstanding("s1"), [])

    def test_a_failed_comment_leaves_the_obligation_standing(self):
        """AC3 says the reason goes to the ISSUE, never to local state
        alone. So if the comment does not post, the claim did not happen."""
        with mock.patch.object(self.gh_issue, "_run",
                               return_value=mock.Mock(returncode=1, stderr="boom")):
            self.assertFalse(
                self.gh_issue._discharge_exception(self.args, 700, "https://x/700"))
        self.assertEqual(len(handoff_owed.outstanding("s1")), 1)

    def test_no_exception_claimed_is_a_no_op(self):
        self.args.handoff_exception = None
        with mock.patch.object(self.gh_issue, "_run") as run:
            self.assertTrue(
                self.gh_issue._discharge_exception(self.args, 700, "https://x/700"))
        run.assert_not_called()
        self.assertEqual(len(handoff_owed.outstanding("s1")), 1)


class StoreMechanics(_TempStore):
    def test_recording_the_same_issue_twice_keeps_one_entry(self):
        handoff_owed.record(REPO, 687, key="s1")
        handoff_owed.record(REPO, 687, key="s1")
        self.assertEqual(len(handoff_owed.outstanding("s1")), 1)

    def test_discharge_sweeps_every_session_not_just_the_caller(self):
        """A handoff is routinely posted by a different session than the one
        that filed. Session-scoping the clear would leave the filer blocked
        with the handoff already live on the issue."""
        handoff_owed.record(REPO, 687, key="filer")
        self.assertEqual(handoff_owed.discharge(REPO, 687), 1)
        self.assertEqual(handoff_owed.outstanding("filer"), [])

    def test_discharging_something_never_recorded_is_zero_not_an_error(self):
        self.assertEqual(handoff_owed.discharge(REPO, 4242), 0)

    def test_stale_files_are_pruned_on_write(self):
        handoff_owed.record(REPO, 1, key="ancient")
        stale = handoff_owed.OWED_DIR / "ancient.json"
        old = time.time() - (handoff_owed.PRUNE_AFTER_DAYS + 1) * 86400
        import os
        os.utime(stale, (old, old))
        handoff_owed.record(REPO, 2, key="current")
        self.assertFalse(stale.exists())
        self.assertEqual(len(handoff_owed.outstanding("current")), 1)

    def test_a_fresh_file_is_not_pruned(self):
        handoff_owed.record(REPO, 1, key="other")
        handoff_owed.record(REPO, 2, key="current")
        self.assertEqual(len(handoff_owed.outstanding("other")), 1)

    def test_an_unwritable_store_reports_failure_without_raising(self):
        with mock.patch.object(Path, "mkdir", side_effect=OSError):
            self.assertFalse(handoff_owed.record(REPO, 687, key="s1"))

    def test_a_corrupt_session_file_reads_as_empty(self):
        handoff_owed.OWED_DIR.mkdir(parents=True, exist_ok=True)
        (handoff_owed.OWED_DIR / "s1.json").write_text("{not json",
                                                       encoding="utf-8")
        self.assertEqual(handoff_owed.outstanding("s1"), [])


#: The exact footer l1_post writes (harmonic-forge#1691 pass-1 survivor 3).
FOOTER = ("<!-- l1-post v1; kind=handoff; plan-first=false; sha=abc1234; body-sha256="
          + "0" * 64 + "; checks=body-validation,tier-set -->")
HANDOFF = "## Handoff\n\nbody\n\n" + FOOTER


def _issue(state="open", created="2026-11-29T10:00:00Z", comments=()):
    return {"state": state, "created_at": created, "comments": list(comments)}


class F1691SelfCheck(_TempStore):
    """harmonic-forge#1691 AC1/AC2/AC4: the hook drops a record its issue
    contradicts, keeps one it cannot check, and names the sanctioned clear."""

    RECORDED = calendar.timegm(time.strptime("2026-11-29T10:00:00Z", "%Y-%m-%dT%H:%M:%SZ"))

    def _owe(self, issue: int = 2615, session: str = "s1") -> None:
        handoff_owed.record(REPO, issue, "u", key=session, now=self.RECORDED)

    def _decide(self, reader, session: str = "s1"):
        with mock.patch("sys.stderr") as err:
            verdict = hook.decide({"session_id": session}, read=reader)
        note = "".join(c.args[0] for c in err.write.call_args_list)
        return verdict, note

    def test_a_closed_issue_is_dropped_with_a_note(self):
        self._owe()
        (verdict, _), note = self._decide(lambda r, i, t: (_issue(state="closed"), ""))
        self.assertEqual(verdict, "allow")
        self.assertIn(f"{REPO}#2615", note)
        self.assertIn("closed", note)
        self.assertEqual(handoff_owed.outstanding("s1"), [])

    def test_an_issue_with_a_posted_handoff_is_dropped(self):
        self._owe()
        (verdict, _), note = self._decide(
            lambda r, i, t: (_issue(comments=["hi", HANDOFF]), ""))
        self.assertEqual(verdict, "allow")
        self.assertIn("posted handoff", note)

    def test_an_issue_created_long_before_the_record_is_dropped(self):
        self._owe()
        (verdict, _), note = self._decide(
            lambda r, i, t: (_issue(created="2026-11-29T09:40:00Z"), ""))
        self.assertEqual(verdict, "allow")
        self.assertIn("20 min before the record", note)

    def test_a_fresh_genuine_record_still_blocks(self):
        """Created 5 s before its record: what every real filing looks like."""
        self._owe()
        (verdict, reason), note = self._decide(
            lambda r, i, t: (_issue(created="2026-11-29T09:59:55Z",
                                    comments=["a quoted <!-- l1-post v1; kind=handoff; --> x\nmore"]), ""))
        self.assertEqual(verdict, "block")
        self.assertIn("#2615", reason)
        self.assertEqual(note, "")
        self.assertEqual(len(handoff_owed.outstanding("s1")), 1)

    def test_a_read_failure_keeps_the_record(self):
        """AC2: a shim refusal (exit 3) never drops a record."""
        self._owe()
        (verdict, _), _note = self._decide(
            lambda r, i, t: (None, "`gh api` exited 3 (gh-shim: refused, REST core budget low)"))
        self.assertEqual(verdict, "block")
        self.assertEqual(len(handoff_owed.outstanding("s1")), 1)

    def test_an_empty_read_or_a_raising_reader_keeps_the_record(self):
        def boom(r, i, t):
            raise RuntimeError("offline")
        for reader in (lambda r, i, t: ({}, ""), lambda r, i, t: (None, ""), boom):
            with self.subTest(reader=reader):
                self._owe()
                (verdict, _), _note = self._decide(reader)
                self.assertEqual(verdict, "block")

    def test_at_most_three_issues_are_read_per_stop(self):
        for issue in (1, 2, 3, 4):
            self._owe(issue)
        calls = []

        def reader(r, i, t):
            calls.append(i)
            return None, "unreadable"
        (verdict, reason), _note = self._decide(reader)
        self.assertEqual(verdict, "block")
        self.assertEqual(len(calls), 3)
        self.assertIn("#4", reason)

    def test_one_total_deadline_bounds_every_read(self):
        """AC2: a slow reader stops being called once the total deadline is spent."""
        for issue in (1, 2, 3):
            self._owe(issue)
        timeouts = []

        def slow(r, i, t):
            timeouts.append(t)
            time.sleep(0.3)
            return None, "slow"
        with mock.patch.object(handoff_owed, "READ_DEADLINE_SECONDS", 0.5):
            start = time.monotonic()
            (verdict, _), _note = self._decide(slow)
            elapsed = time.monotonic() - start
        self.assertEqual(verdict, "block")
        self.assertEqual(len(timeouts), 2)
        self.assertLess(elapsed, 0.85)
        self.assertTrue(all(t <= 0.5 for t in timeouts))

    def test_route_three_names_the_sanctioned_clear(self):
        """AC4: never 'cleared by hand' from the store directory."""
        self._owe()
        reason = self.block_reason("s1")
        self.assertIn("handoff_owed.py clear --key", reason)
        self.assertIn("--reason stale", reason)
        self.assertIn("--reason unreadable --operator-said", reason)
        self.assertNotIn("cleared by hand", reason)

    def test_the_default_reader_is_the_shim_reader(self):
        """`decide()` with no reader reads through `handoff_owed.read_issue`."""
        self._owe()
        with mock.patch.object(handoff_owed, "read_issue",
                               return_value=(_issue(state="closed"), "")) as reader:
            with mock.patch("sys.stderr"):
                self.assertEqual(hook.decide({"session_id": "s1"})[0], "allow")
        reader.assert_called_once()


class F1691ReadIssue(unittest.TestCase):
    """The reader's two gh reads, with subprocess stubbed (AC2)."""

    def _run(self, *results):
        it = iter(results)

        def run(argv, **kwargs):
            item = next(it)
            if isinstance(item, BaseException):
                raise item
            return item
        return mock.patch.object(handoff_owed.subprocess, "run", side_effect=run)

    def test_shape_from_the_issue_and_comments_reads(self):
        issue = mock.Mock(returncode=0, stdout=json.dumps(
            {"state": "open", "created_at": "2026-11-05T18:35:18Z"}), stderr="")
        comments = mock.Mock(returncode=0, stdout=json.dumps([[{"body": "a"}], [{"body": HANDOFF}]]),
                             stderr="")
        with self._run(issue, comments) as run:
            data, why = handoff_owed.read_issue("vitalharmony/hrse", 2615, 7)
        self.assertEqual(why, "")
        self.assertEqual(data["comments"], ["a", HANDOFF])
        argvs = [c.args[0] for c in run.call_args_list]
        self.assertEqual(argvs[0][:3], ["gh", "api", "repos/vitalharmony/hrse/issues/2615"])
        self.assertIn("--paginate", argvs[1])

    def test_a_shim_refusal_or_timeout_is_a_failed_read(self):
        refused = mock.Mock(returncode=3, stdout="", stderr="gh-shim: refused, REST core budget low")
        with self._run(refused):
            data, why = handoff_owed.read_issue("vitalharmony/hrse", 1, 7)
        self.assertIsNone(data)
        self.assertIn("exited 3", why)
        with self._run(subprocess.TimeoutExpired("gh", 1)):
            self.assertIsNone(handoff_owed.read_issue("vitalharmony/hrse", 1, 7)[0])


def _load_shim():
    import importlib.machinery
    import importlib.util
    path = Path(__file__).resolve().parent.parent / "gh" / "gh_shim"
    loader = importlib.machinery.SourceFileLoader("gh_shim_f1691", str(path))
    spec = importlib.util.spec_from_file_location("gh_shim_f1691", path, loader=loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class F1691PassOneSurvivors(_TempStore):
    """harmonic-forge#1691 preclose pass 1: one test per survivor."""

    RECORDED = F1691SelfCheck.RECORDED

    def setUp(self) -> None:
        super().setUp()
        # These tests drive the real reader with `subprocess.run` stubbed, or
        # pass a reader; none reaches the network.
        real = mock.patch.object(handoff_owed, "read_issue", _REAL_READ_ISSUE)
        real.start()
        self.addCleanup(real.stop)

    def _owe(self, issue=2615, session="s1", now=None):
        handoff_owed.record(REPO, issue, "u", key=session,
                            now=self.RECORDED if now is None else now)

    def _decide(self, reader, session="s1", end=None):
        with mock.patch("sys.stderr"):
            return hook.decide({"session_id": session}, read=reader, end=end)

    # Survivor 1: the hook's reads carry the marker the shim exempts, exactly.
    def test_s1_the_hook_reads_are_the_shapes_the_shim_exempts(self):
        shim = _load_shim()
        argvs = []

        def run(argv, **kwargs):
            argvs.append((argv[1:], kwargs["env"].get("GH_SHIM_CALLER")))
            body = ({"state": "open", "created_at": "2026-11-29T10:00:00Z"}
                    if len(argvs) == 1 else [[{"body": "a"}]])
            return mock.Mock(returncode=0, stdout=json.dumps(body), stderr="")
        with mock.patch.object(handoff_owed.subprocess, "run", side_effect=run):
            handoff_owed.read_issue(REPO, 2615, 7)
        self.assertEqual(len(argvs), 2)
        for argv, caller in argvs:
            self.assertEqual(caller, "handoff_owed")
            with mock.patch.dict("os.environ", {"GH_SHIM_CALLER": caller}):
                self.assertTrue(shim._is_handoff_owed_read(argv), argv)

    # Survivor 2: a stale record in one session never discharges another's genuine one.
    def test_s2_only_the_stale_session_record_is_dropped(self):
        created = calendar.timegm(time.strptime("2026-11-29T09:40:00Z", "%Y-%m-%dT%H:%M:%SZ"))
        self._owe(session="a")                       # 20 min after creation: stale
        self._owe(session="b", now=created + 5)      # 5 s after creation: genuine
        reader = lambda r, i, t: (_issue(created="2026-11-29T09:40:00Z"), "")  # noqa: E731
        self.assertEqual(self._decide(reader, "a")[0], "allow")
        self.assertEqual(handoff_owed.outstanding("a"), [])
        self.assertEqual(len(handoff_owed.outstanding("b")), 1)
        self.assertEqual(self._decide(reader, "b")[0], "block")

    # Survivor 3: an indented or incomplete footer is not a posted handoff.
    def test_s3_a_lenient_footer_lookalike_never_drops_a_record(self):
        self._owe()
        for body in ("x\n   " + FOOTER, "x\n<!-- l1-post v1; kind=handoff; plan-first=false; sha=abc",
                     "x\n<!-- l1-post v1; kind=handoff; plan-first=false; sha=abc -->"):
            with self.subTest(body=body):
                verdict, _ = self._decide(lambda r, i, t: (_issue(comments=[body]), ""))
                self.assertEqual(verdict, "block")
                self.assertEqual(len(handoff_owed.outstanding("s1")), 1)
        self.assertEqual(self._decide(lambda r, i, t: (_issue(comments=[HANDOFF]), ""))[0], "allow")

    # Survivor 4: metadata alone decides without the comments fetch; a malformed page fails.
    def _reads(self, *stdouts):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            if len(calls) > len(stdouts):
                return mock.Mock(returncode=1, stdout="", stderr="comments read failed")
            return mock.Mock(returncode=0, stdout=json.dumps(stdouts[len(calls) - 1]), stderr="")
        return calls, mock.patch.object(handoff_owed.subprocess, "run", side_effect=run)

    def test_s4_metadata_decides_without_the_comments_read(self):
        for state, created in (("closed", "2026-11-29T09:59:55Z"), ("open", "2026-11-29T09:00:00Z")):
            with self.subTest(state=state):
                calls, patch = self._reads({"state": state, "created_at": created})
                with patch:
                    reason = handoff_owed.is_stale(REPO, 2615, "2026-11-29T10:00:00Z")
                self.assertIsNotNone(reason)
                self.assertEqual(len(calls), 1)

    def test_s4_a_malformed_comment_page_is_a_failed_read(self):
        meta = {"state": "open", "created_at": "2026-11-29T09:59:55Z"}
        for pages in ([{"body": HANDOFF}], [[{"nobody": 1}]], [[{"body": 5}]], [["x"]], {"a": 1}):
            with self.subTest(pages=pages):
                _calls, patch = self._reads(meta, pages)
                with patch:
                    data, why = handoff_owed.read_issue(REPO, 2615, 7)
                self.assertIsNone(data)
                self.assertIn("comment pages", why)

    # Survivor 5: the cap rotates, so a fourth issue is eventually read.
    def test_s5_a_fourth_issue_is_read_on_the_next_stop(self):
        for issue in (1, 2, 3, 4):
            self._owe(issue)
        calls = []

        def reader(r, i, t):
            calls.append(i)
            return (_issue(state="closed"), "") if i == 4 else (None, "unreadable")
        self.assertEqual(self._decide(reader)[0], "block")
        self.assertEqual(calls, [1, 2, 3])
        calls.clear()
        self._decide(reader)
        self.assertEqual(calls[0], 4)
        self.assertNotIn(4, [e["issue"] for e in handoff_owed.outstanding("s1")])

    # Survivor 6: one deadline from the hook's start bounds every step after it.
    def test_s6_a_spent_deadline_reads_and_scans_nothing(self):
        self._owe()
        reader = mock.Mock(return_value=(_issue(state="closed"), ""))
        with mock.patch.object(handoff_owed, "discharge_stale") as scan:
            verdict, _ = self._decide(reader, end=time.monotonic() - 1)
        self.assertEqual(verdict, "block")
        reader.assert_not_called()
        scan.assert_not_called()

    def test_s6_no_store_scan_after_a_read_spends_the_budget(self):
        self._owe()

        def slow(r, i, t):
            time.sleep(0.25)
            return _issue(state="closed"), ""
        with mock.patch.object(handoff_owed, "discharge_stale") as scan:
            verdict, _ = self._decide(slow, end=time.monotonic() + 0.1)
        self.assertEqual(verdict, "block")
        scan.assert_not_called()
        self.assertEqual(handoff_owed.discharge_stale(REPO, 2615, _issue(state="closed"),
                                                      end=time.monotonic() - 1), (0, False))
        self.assertEqual(len(handoff_owed.outstanding("s1")), 1)

    def test_s6_the_identity_lookup_counts_against_the_read_deadline(self):
        def slow_env(repo):
            time.sleep(0.25)
            return {}
        with mock.patch.object(handoff_owed, "_gh_env", side_effect=slow_env), \
             mock.patch.object(handoff_owed.subprocess, "run") as run:
            data, why = handoff_owed._gh_json(["api", "x"], REPO, time.monotonic() + 0.1)
        self.assertIsNone(data)
        self.assertIn("deadline", why)
        run.assert_not_called()

    def test_s6_main_starts_the_budget_before_reading_stdin(self):
        self._owe()

        class SlowStdin:
            def read(self, *a):
                time.sleep(0.3)
                return json.dumps({"session_id": "s1"})
        with mock.patch.object(handoff_owed, "READ_DEADLINE_SECONDS", 0.2), \
             mock.patch.object(hook.sys, "stdin", SlowStdin()), \
             mock.patch.object(handoff_owed, "read_issue",
                               return_value=(_issue(state="closed"), "")) as reader, \
             mock.patch("sys.stdout"):
            hook.main()
        reader.assert_not_called()

    # Survivor 7: the guard checks the resolved destination and the clear log.
    def test_s7_an_absolute_session_key_never_writes_the_real_store(self):
        real = Path(self._tmp.name) / "real_owed"
        real.mkdir()
        with mock.patch.object(handoff_owed, "REAL_OWED_DIR", real):
            self.assertFalse(handoff_owed.record(REPO, 1, "u", key=str(real / "operator")))
            self.assertFalse(handoff_owed._write(real / "x.json", [{"repo": REPO, "issue": 1}]))
        self.assertEqual(list(real.iterdir()), [])

    def test_s7_a_sibling_redirect_never_appends_to_the_production_log(self):
        root = Path(self._tmp.name)
        with mock.patch.object(handoff_owed, "REAL_OWED_DIR", root / "handoff_owed_real"), \
             mock.patch.object(handoff_owed, "OWED_DIR", root / "handoff_owed_sibling"):
            self.assertFalse(handoff_owed._log({"verdict": "x"}))
            handoff_owed.clear(f"{REPO}#1", "stale", read=lambda r, i, t: (_issue(), ""))
        self.assertFalse((root / "handoff_owed.log").exists())


class IssueNumberParsing(unittest.TestCase):
    def test_the_number_comes_out_of_the_url_create_issue_returns(self):
        import gh_issue
        self.assertEqual(
            gh_issue._issue_number("https://github.com/vitalharmony/hrse/issues/1919"),
            1919)

    def test_an_unparseable_url_records_nothing(self):
        import gh_issue
        for bad in ("", "not a url", "https://github.com/o/r/pull/12"):
            self.assertIsNone(gh_issue._issue_number(bad))


def _stdin(payload: dict):
    import io
    return io.StringIO(json.dumps(payload))


if __name__ == "__main__":
    unittest.main()
