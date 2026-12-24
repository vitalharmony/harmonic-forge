#!/usr/bin/env python3
"""harmonic-forge#691 (rescoped), AC1'/AC5'. `post_lane_discussion.py` is
the THIRD marker-posting tool -- the one the pre-rescope design missed,
despite it being the actual path Lane 2's own guard (`reject_plan_as_
discussion` in this same module) routes `plan` postings through. This
covers: `main()` actually calls the core recorder (`candidate_store`,
harmonic-forge#1593) on a successful post
(AC5'), `posted_by` is derived from `LANE` using the belt's own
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


# harmonic-forge#1920: a real lane-comment post now needs a precheck receipt
# (`_preflight.require`, the tool-side backstop). These tests exercise what runs
# after it, so it is stubbed here; test_post_lane_discussion_dry_run.py tests it.
import _preflight  # noqa: E402
_BACKSTOP = unittest.mock.patch.object(_preflight, "require", return_value=None)


def setUpModule():
    _BACKSTOP.start()


def tearDownModule():
    _BACKSTOP.stop()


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
                 unittest.mock.patch.object(P, "candidate_store") as recorder:
                P.main()
        return recorder

    def test_a_plan_posted_by_lane2_records_kind_plan_posted_by_l2(self) -> None:
        recorder = self._post("plan", PLAN_BODY, lane="2")
        recorder.record_candidate.assert_called_once_with(
            "vitalharmony/harmonic-forge", 618, "plan", "l2")

    def test_lane3_posting_a_spec_records_posted_by_l3(self) -> None:
        spec = ("## Lane 3 Test Spec — H618\n\n"
                "**Cases:** 1.\nWrite tier: R\n**Next:** submit for HITL approval.\n\n"
                "### TC1 — a thing.\n```lane3-spec\n{\"cases\": [{\"id\": \"TC1\", \"run\": \"true\", \"helpers\": []}]}\n```\n")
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


if __name__ == "__main__":
    unittest.main()
