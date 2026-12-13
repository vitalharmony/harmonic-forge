#!/usr/bin/env python3
"""harmonic-forge#691 (rescoped), AC1'/AC5'. `post_lane_discussion.py` is
the THIRD marker-posting tool -- the one the pre-rescope design missed,
despite it being the actual path Lane 2's own guard (`reject_plan_as_
discussion` in this same module) routes `plan` postings through. This
covers: `main()` actually calls the shared recorder on a successful post
(AC5'), `posted_by` is derived from `LANE` using `belt_candidates`'s own
`"l1"`/`"l2"`/`"l3"` convention (not the footer's `"LANE1"` spelling), and
a missing/unrecognized `LANE` records as `"unknown"` rather than being
misattributed to a real lane.
"""
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import post_lane_discussion as P  # noqa: E402

PLAN_BODY = "## Plan — H618\n\nDo the thing.\n"


# harmonic-forge#1905: a real lane-comment/post-comment run now needs a precheck
# receipt before its post (`_preflight.require`, the tool-side backstop). These
# tests exercise what runs after it, so the backstop is stubbed for this module;
# test_post_lane_discussion_dry_run.py and test_post_comment_dry_run.py test it.
import _preflight as _preflight_1905  # noqa: E402
_backstop_1905 = unittest.mock.patch.object(_preflight_1905, "require", return_value=None)


def setUpModule():
    _backstop_1905.start()


def tearDownModule():
    _backstop_1905.stop()


class PostLaneDiscussionBeltCandidateIntegrationTests(unittest.TestCase):
    def _post(self, kind: str, body: str, lane: str | None) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "body.md"
            path.write_text(body)
            argv = ["post_lane_discussion.py", "--repo", "vitalharmony/harmonic-forge",
                    "--issue", "618", "--file", str(path), "--kind", kind]
            # harmonic-forge#1426: a cleared environment has no HOME, so any gh
            # subprocess wrote its state under the cwd (`.local/state/gh`), which
            # left the checkout dirty and blocked the check receipt.
            env = {"LANE": lane} if lane else {"XDG_STATE_HOME": str(Path(tmp) / "state")}
            with unittest.mock.patch.object(sys, "argv", argv), \
                 unittest.mock.patch.dict("os.environ", env, clear=not lane), \
                 unittest.mock.patch.object(P, "apply_project_identity"), \
                 unittest.mock.patch.object(P, "issue_labels", return_value=set()), \
                 unittest.mock.patch.object(
                     P, "comment_body",
                     return_value=("https://example/1", 1)), \
                 unittest.mock.patch.object(P, "belt_candidates") as recorder:
                P.main()
        return recorder

    def test_a_plan_posted_by_lane2_records_kind_plan_posted_by_l2(self) -> None:
        recorder = self._post("plan", PLAN_BODY, lane="2")
        recorder.record_candidate.assert_called_once_with(
            "vitalharmony/harmonic-forge", 618, "plan", "l2")

    def test_lane3_posting_a_spec_records_posted_by_l3(self) -> None:
        spec = ("## Lane 3 Test Spec — H618\n\n"
                "**Cases:** 1.\nWrite tier: R\n**Next:** submit for HITL approval.\n\n"
                "### TC1 — a thing.\n```lane3-spec\n{\"cases\": [{\"id\": \"TC1\", \"run\": \"true\"}]}\n```\n")
        recorder = self._post("spec", spec, lane="3")
        recorder.record_candidate.assert_called_once_with(
            "vitalharmony/harmonic-forge", 618, "spec", "l3")

    def test_an_unset_lane_records_posted_by_unknown_not_a_real_lane(self) -> None:
        recorder = self._post("discussion", "just chatting", lane=None)
        recorder.record_candidate.assert_called_once_with(
            "vitalharmony/harmonic-forge", 618, "discussion", "unknown")

    def test_a_discussion_not_posted_by_lane1_is_still_recorded(self) -> None:
        """harmonic-forge#1891 (Q13): every discussion is recorded, because the
        comment watch (harmonic-forge#1516) and `_offer_superseded`
        (harmonic-forge#1141) read it from the store. Lane 1's queue read, not
        this writer, keeps it from evicting a queued completion or blocked."""
        for lane in ("2", "3"):
            with self.subTest(lane=lane):
                recorder = self._post("discussion", "just chatting", lane=lane)
                recorder.record_candidate.assert_called_once_with(
                    "vitalharmony/harmonic-forge", 618, "discussion", f"l{lane}")

    def test_a_missing_platform_checkout_does_not_break_posting(self) -> None:
        """Same graceful-absence posture as `gate_ci` in this module: a
        sibling directory moving must never make posting fail."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "body.md"
            path.write_text("just chatting")
            argv = ["post_lane_discussion.py", "--issue", "618",
                    "--file", str(path), "--kind", "discussion"]
            with unittest.mock.patch.object(sys, "argv", argv), \
                 unittest.mock.patch.object(P, "belt_candidates", None), \
                 unittest.mock.patch.object(P, "issue_labels", return_value=set()), \
                 unittest.mock.patch.object(
                     P, "comment_body", return_value=("https://example/1", 1)):
                P.main()  # must not raise


class BeltCandidateFailedImportIsVisibleTests(unittest.TestCase):
    """harmonic-forge#691 preclose finding 4. A bare `except ImportError:
    belt_candidates = None` with `record_candidate` never even attempted
    used to be a completely silent no-op -- the `[post-comment] posted...`
    success line still printed, so "recorded" and "silently recorded
    nothing" were indistinguishable. Confirmed live: this repo's branch
    cannot currently import harmonic-forge's `belt_candidates` (it lives
    only on harmonic-forge's `feat/691-belt-candidate-reader` branch, not
    yet `main`), so every post through this path records nothing today,
    with zero indication anything is wrong. The fix does not change
    behavior -- it makes the existing no-op audible on stderr."""

    def test_a_missing_platform_checkout_prints_a_stderr_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "body.md"
            path.write_text("just chatting")
            argv = ["post_lane_discussion.py", "--repo", "vitalharmony/harmonic-forge",
                    "--issue", "618", "--file", str(path), "--kind", "discussion"]
            with unittest.mock.patch.object(sys, "argv", argv), \
                 unittest.mock.patch.object(P, "belt_candidates", None), \
                 unittest.mock.patch.object(P, "issue_labels", return_value=set()), \
                 unittest.mock.patch.object(
                     P, "comment_body", return_value=("https://example/1", 1)), \
                 unittest.mock.patch.object(sys, "stderr", new=__import__("io").StringIO()) as fake_err:
                P.main()  # must not raise -- the marker comment itself still succeeds
            warning = fake_err.getvalue()
        self.assertIn("belt-candidate not recorded", warning)
        self.assertIn("vitalharmony/harmonic-forge#618", warning)

    def test_a_present_platform_checkout_prints_no_warning(self) -> None:
        """The inverse: when recording DOES happen, this specific warning
        must not fire -- a warning on every post would be as useless as
        none at all."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "body.md"
            path.write_text("just chatting")
            argv = ["post_lane_discussion.py", "--repo", "vitalharmony/harmonic-forge",
                    "--issue", "618", "--file", str(path), "--kind", "discussion"]
            with unittest.mock.patch.object(sys, "argv", argv), \
                 unittest.mock.patch.object(P, "belt_candidates") as recorder, \
                 unittest.mock.patch.object(P, "issue_labels", return_value=set()), \
                 unittest.mock.patch.object(
                     P, "comment_body", return_value=("https://example/1", 1)), \
                 unittest.mock.patch.object(sys, "stderr", new=__import__("io").StringIO()) as fake_err:
                P.main()
            warning = fake_err.getvalue()
        recorder.record_candidate.assert_called_once()
        self.assertNotIn("belt-candidate not recorded", warning)


if __name__ == "__main__":
    unittest.main()
