#!/usr/bin/env python3
"""harmonic-forge#1247 — a Lane 1 rework records whether it corrects or only rebases.

`--kind rework` requires `--rework-kind correction|rebase`; the footer carries
`rework=<kind>;` directly after `sha=`; the thread extractor reads it back, and a
legacy footer reads `unclassified`, never a guess.
Run: `python3 -m unittest tools.gh.test_l1_post_rework_kind_flag`."""
import importlib.util
import sys
import unittest
import unittest.mock as mock
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / "telemetry"))
sys.path.insert(0, str(ROOT.parent.parent / "skills" / "sprint-plan" / "scripts"))


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


l1_post = load("l1_post")
import eras
import lane_state

ARGV = ["l1_post.py", "--repo", "o/r", "--issue", "1", "--sha", "abc", "--branch", "br",
        "--file", "/dev/null"]


class ReworkKindFlag(unittest.TestCase):
    def _main(self, *extra):
        def no_network(*a, **k):
            raise AssertionError("a network or git call ran before the refusal")
        with mock.patch.object(sys, "argv", ARGV + list(extra)), \
             mock.patch.object(l1_post, "run", side_effect=no_network), \
             mock.patch.object(l1_post.subprocess, "run", side_effect=no_network):
            with self.assertRaises(SystemExit) as caught:
                l1_post.main()
        return str(caught.exception.code)

    def test_a_rework_without_a_kind_is_refused_before_any_call(self):
        self.assertIn("--rework-kind", self._main("--kind", "rework"))

    def test_a_kind_on_another_post_kind_is_refused(self):
        self.assertIn("valid only for --kind rework",
                      self._main("--kind", "handoff", "--plan-first", "false",
                                 "--rework-kind", "rebase"))


class RebaseReason(unittest.TestCase):
    """harmonic-forge#2303: Lane 1 rebases a branch itself, so a rebase rework
    says what else the branch needs."""

    def _refusal(self, lead, branch="feat/7-thing"):
        body = f"## Rework: F7 — a title\n\n**Finding:** x\n{lead}\n**Next:** Lane 2\n\n### Detail\ntext\n"
        try:
            l1_post.validate_rebase_reason(body, 7, branch)
        except SystemExit as stop:
            return str(stop.code)
        return None

    def test_a_missing_or_empty_reason_is_refused(self):
        for value in ("", "**Beyond the rebase:**", "**Beyond the rebase:** none", "**Beyond the rebase:** N/A",
                      "**Beyond the rebase:** `nothing`.", "**Beyond the rebase:** <what else is needed>",
                      "### Evidence\n**Beyond the rebase:** below the lead"):
            with self.subTest(value=value):
                self.assertIn("Beyond the rebase", self._refusal(value) or "accepted")

    def test_the_refusal_prints_the_filled_in_command(self):
        folder = ROOT.parents[1]
        said = self._refusal("")
        self.assertIn(f"python3 {folder}/tools/lane/lane1_rebase.py --check ", said)
        self.assertIn(" 7 feat/7-thing\n", said)

    def test_a_stated_reason_passes(self):
        self.assertIsNone(self._refusal("**Beyond the rebase:** main renamed the table this branch reads"))

    def test_only_a_rebase_rework_is_asked(self):
        asked = []
        for kind in l1_post.REWORK_KINDS:
            argv = ["l1_post.py", "--repo", "vitalharmony/harmonic-forge", "--issue", "7", "--sha", "a" * 40,
                    "--branch", "feat/7-thing", "--file", __file__, "--kind", "rework",
                    "--rework-kind", kind, "--dry-run"]

            def collect(steps):
                for step in steps:
                    if "validate_rebase_reason" in step.__code__.co_names:
                        asked.append(kind)
                raise SystemExit("collected")
            with mock.patch.object(sys, "argv", argv), mock.patch.object(l1_post, "_collect", collect), \
                 mock.patch.object(l1_post, "resolve_sha", side_effect=lambda sha: sha), \
                 mock.patch.object(l1_post, "run", side_effect=AssertionError("a call ran")):
                with self.assertRaises(SystemExit):
                    l1_post.main()
        self.assertEqual(asked, ["rebase"])

    def test_a_stale_base_names_lane_1s_own_command(self):
        def run(*args, **_kwargs):
            stale = args[:3] == ("git", "merge-base", "--is-ancestor")
            return l1_post.subprocess.CompletedProcess(args, int(stale), "/work/repo/.git\n", "")
        with mock.patch.object(l1_post, "resolve_sha", return_value="a" * 40), \
             mock.patch.object(l1_post, "refresh_main", return_value="b" * 40), \
             mock.patch.object(l1_post, "run", side_effect=run), self.assertRaises(SystemExit) as stop:
            l1_post.cheap_static_checks("a" * 40, "feat/7-thing")
        self.assertIn("lane1_rebase.py --check /work/repo 7 feat/7-thing", str(stop.exception.code))
        self.assertNotIn("Lane 2", str(stop.exception.code))


class ReworkFooter(unittest.TestCase):
    def _body(self, kind, **kwargs):
        captured = {}

        def fake_comment_body(repo, issue, body):
            captured["body"] = body
            return "https://example/1", 1

        with mock.patch.object(l1_post, "comment_body", fake_comment_body), \
             mock.patch.object(l1_post, "static_checks", lambda sha, branch: (
                 ["body-validation"], ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:01+00:00"),
                 {"result": "pass"})), \
             mock.patch.object(l1_post, "world_checks", lambda *a, **k: ([], [])), \
             mock.patch.object(l1_post, "require_open_pr", lambda *a, **k: (["pr-open"], [], [])), \
             mock.patch.object(l1_post, "pr_issue_marker", lambda *a, **k: "<!-- lane-pr-link v1 -->"), \
             mock.patch.object(l1_post, "write_receipt", lambda record: captured.setdefault("receipt", record)), \
             mock.patch.object(l1_post, "validate_sticky_wicket"):
            l1_post.post_kind("o/r", 1, kind, "body", "abc", "br", **kwargs)
        self.receipt = captured.get("receipt")
        return captured["body"]

    def test_the_field_sits_directly_after_sha_and_kind_still_reads(self):
        body = self._body("rework", rework_kind="correction")
        self.assertIn("sha=abc; rework=correction;", body)
        self.assertEqual(lane_state._FOOTER_KIND.search(body).group(1), "rework")

    def test_the_receipt_records_the_kind(self):
        self._body("rework", rework_kind="rebase")
        self.assertEqual(self.receipt["rework_kind"], "rebase")

    def test_f1354_relay_posts_with_its_kind_in_the_footer(self):
        body = self._body("rework", rework_kind="relay")
        self.assertIn("sha=abc; rework=relay;", body)

    def test_f1354_a_relay_records_no_route_floor_and_a_correction_does(self):
        with mock.patch.object(l1_post.route_store, "record_floor") as floor:
            self._body("rework", rework_kind="relay")
            self.assertEqual(floor.call_count, 0)
            self._body("rework", rework_kind="correction")
            self.assertEqual(floor.call_count, 1)

    def test_no_other_kind_carries_the_field(self):
        for kind in ("ready-for-l3", "sweep"):
            with self.subTest(kind=kind):
                self.assertNotIn("rework=", self._body(kind))


class ReworkExtractor(unittest.TestCase):
    def _kinds(self, footer: str) -> list:
        body = f"## Rework: H1 — fix the thing\n\n**Next:** Lane 2.\n\n{footer}\n"
        comment = {"id": 5, "body": body, "created_at": "2026-11-01T00:00:00Z",
                   "updated_at": "2026-11-01T00:00:00Z", "user": {"login": "x"}}
        events = eras.comment_events(comment, account="a", org="o", repo="o/r", issue=1)
        return [e["attrs"].get("rework_kind") for e in events
                if e["event_type"] == lane_state.KEY_REWORK]

    def test_the_footer_kind_is_read(self):
        footer = "<!-- l1-post v1; kind=rework; sha=abc; rework=correction; body-sha256=x; checks=y -->"
        self.assertEqual(self._kinds(footer), ["correction"])

    def test_a_legacy_footer_is_unclassified(self):
        footer = "<!-- l1-post v1; kind=rework; sha=abc; body-sha256=x; checks=y -->"
        self.assertEqual(self._kinds(footer), ["unclassified"])


if __name__ == "__main__":
    unittest.main()
