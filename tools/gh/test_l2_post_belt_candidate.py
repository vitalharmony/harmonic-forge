#!/usr/bin/env python3
"""AC5' integration test: l2_post.py's `main()` actually invokes the
shared belt-candidate recorder on a successful post, not merely "the
function exists somewhere in the module."

Run: python3 tools/gh/test_l2_post_belt_candidate.py
"""
import json
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import belt_candidates  # noqa: E402
import l2_post as lp  # noqa: E402


class L2PostBeltCandidateIntegrationTests(unittest.TestCase):
    def test_main_calls_the_recorder_with_repo_issue_kind_and_l2(self):
        argv = [
            "l2_post.py", "post", "--repo", "vitalharmony/hrse", "--issue", "1921",
            "--kind", "plan", "--status", "s", "--change", "c", "--next", "n",
            "--receipts", "[]", "--narrative-file", "/dev/null",
        ]
        with unittest.mock.patch.object(sys, "argv", argv), \
             unittest.mock.patch.object(lp, "lock_blocks", return_value=False), \
             unittest.mock.patch.object(lp, "load_receipts", return_value=[]), \
             unittest.mock.patch.object(lp, "post", return_value={"comment_id": 1, "url": "u"}), \
             unittest.mock.patch.object(lp.belt_candidates, "record_candidate") as recorder:
            lp.main()
        recorder.assert_called_once_with("vitalharmony/hrse", 1921, "plan", "l2")


class L2PostFindingDoesNotRecordTests(unittest.TestCase):
    """harmonic-forge#691 preclose finding 1: `--kind finding` used to call
    `record_candidate` unconditionally, silently overwriting the one file
    per issue and evicting whatever queue-relevant kind (a Lane 1
    `ready-for-l3`, a Lane 2 `handoff`, ...) was recorded there -- the
    issue then vanished from `read_candidates` for every lane, with no
    error. `finding` is never a member of any lane's `QUEUE_KINDS`
    (`watch_lane_posts.py`), so it has nothing to contribute to the
    candidate store and must not touch it at all."""

    def _argv(self, kind: str) -> list[str]:
        return [
            "l2_post.py", "post", "--repo", "vitalharmony/hrse", "--issue", "1921",
            "--kind", kind, "--status", "s", "--change", "c", "--next", "n",
            "--receipts", "[]", "--narrative-file", "/dev/null",
        ]

    def test_main_does_not_call_the_recorder_for_kind_finding(self):
        with unittest.mock.patch.object(sys, "argv", self._argv("finding")), \
             unittest.mock.patch.object(lp, "lock_blocks", return_value=False), \
             unittest.mock.patch.object(lp, "load_receipts", return_value=[]), \
             unittest.mock.patch.object(lp, "post", return_value={"comment_id": 1, "url": "u"}), \
             unittest.mock.patch.object(lp.belt_candidates, "record_candidate") as recorder:
            lp.main()
        recorder.assert_not_called()

    def test_end_to_end_a_finding_does_not_evict_a_queued_ready_for_l3(self):
        """The reporter's exact repro, against the real (temp-dir) store,
        `record_candidate` NOT mocked: a Lane 1 `ready-for-l3` is recorded,
        then Lane 2 posts a `finding` on the same issue via `l2_post.main()`
        -- `read_candidates` must still surface the issue as an l3
        candidate afterward."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with unittest.mock.patch.object(belt_candidates, "DEFAULT_CANDIDATES_DIR", base), \
                 unittest.mock.patch.object(lp.belt_candidates, "DEFAULT_CANDIDATES_DIR", base):
                belt_candidates.record_candidate(
                    "vitalharmony/hrse", 1921, "ready-for-l3", "l1")

                with unittest.mock.patch.object(sys, "argv", self._argv("finding")), \
                     unittest.mock.patch.object(lp, "lock_blocks", return_value=False), \
                     unittest.mock.patch.object(lp, "load_receipts", return_value=[]), \
                     unittest.mock.patch.object(lp, "post", return_value={"comment_id": 1, "url": "u"}):
                    lp.main()

                candidates = belt_candidates.read_candidates(
                    ["vitalharmony/hrse"], "l3",
                    queue_kinds={"l3": ("ready-for-l3", "ae", "sweep", "ae-and-sweep")},
                    queue_posters={"l3": ("l1",)},
                )
            self.assertIn(("vitalharmony/hrse", 1921), candidates,
                           "a finding posted on top of a ready-for-l3 must not "
                           "evict it from the candidate store")


class L2PostBlockedTaskListMarkerTests(unittest.TestCase):
    """harmonic-forge#1828 AC5: an `L2B` on a Lane-1-owned Tooling Exception issue
    records no task-list marker (R-0413 would hold it until the issue closes).
    Every other kind, every other issue, and a failed label read record as before."""

    def _run(self, kind: str, gh_result=None, gh_error=None):
        argv = [
            "l2_post.py", "post", "--repo", "vitalharmony/harmonic-forge", "--issue", "1690",
            "--kind", kind, "--status", "s", "--change", "c", "--next", "n",
            "--receipts", "[]", "--narrative-file", "/dev/null",
        ]
        gh = unittest.mock.Mock(return_value=gh_result, side_effect=gh_error)
        with unittest.mock.patch.object(sys, "argv", argv), \
             unittest.mock.patch.object(lp, "apply_project_identity"), \
             unittest.mock.patch.object(lp, "lock_blocks", return_value=False), \
             unittest.mock.patch.object(lp, "load_receipts", return_value=[]), \
             unittest.mock.patch.object(lp, "post", return_value={"comment_id": 1, "url": "u"}), \
             unittest.mock.patch.object(lp, "_record_attrib"), \
             unittest.mock.patch.object(lp.afk_toggle, "record_lane_action"), \
             unittest.mock.patch.object(lp.belt_candidates, "record_candidate"), \
             unittest.mock.patch.object(lp, "_gh_api", gh), \
             unittest.mock.patch.object(lp.tasklist_owed, "record_post") as record:
            lp.main()
        return record, gh

    @staticmethod
    def _issue(*labels: str, returncode: int = 0):
        body = json.dumps({"labels": [{"name": name} for name in labels]})
        return subprocess.CompletedProcess(["gh"], returncode, stdout=body, stderr="")

    def test_a_blocked_post_on_a_tooling_exception_issue_records_no_marker(self):
        record, gh = self._run("blocked", self._issue("tooling-exception", "tooling"))
        record.assert_not_called()
        gh.assert_called_once_with("repos/vitalharmony/harmonic-forge/issues/1690")

    def test_a_blocked_post_on_an_unlabeled_issue_records_the_marker(self):
        record, _ = self._run("blocked", self._issue("tooling"))
        record.assert_called_once_with("vitalharmony/harmonic-forge", 1690, "blocked")

    def test_a_failed_label_read_records_the_marker(self):
        for name, kwargs in (
                ("nonzero exit", {"gh_result": self._issue("tooling-exception", returncode=1)}),
                ("unparseable", {"gh_result": subprocess.CompletedProcess(["gh"], 0, stdout="{", stderr="")}),
                ("raises", {"gh_error": OSError("gh missing")})):
            with self.subTest(name):
                record, _ = self._run("blocked", **kwargs)
                record.assert_called_once_with("vitalharmony/harmonic-forge", 1690, "blocked")

    def test_other_kinds_record_and_read_no_labels(self):
        for kind in ("plan", "finding"):
            with self.subTest(kind=kind):
                record, gh = self._run(kind, self._issue("tooling-exception"))
                record.assert_called_once_with("vitalharmony/harmonic-forge", 1690, kind)
                gh.assert_not_called()


if __name__ == "__main__":
    unittest.main()
