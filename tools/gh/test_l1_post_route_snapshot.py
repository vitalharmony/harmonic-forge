#!/usr/bin/env python3
"""Tests for the handoff route snapshot (harmonic-forge#1231, semantic routing A3)."""
import hashlib
import importlib.util
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / "routing"))


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


post = load("l1_post")
snap = post._route_snapshot  # the module object l1_post itself calls, so patches reach it
sys.path.insert(0, str(ROOT.parent / "telemetry"))
import emit  # noqa: E402
import gates  # noqa: E402
import route_store  # noqa: E402

REPO = "vitalharmony/harmonic-forge"
KEY = f"{REPO}#1231"
SHA = "a" * 40


def _handoff(files: list[str], threat: str | None = "good-faith") -> str:
    rows = "\n".join(f"| {f} | 10 | Modify |" for f in files)
    lead = "## Handoff: [Issue #1231 — test]\n\n**Scope:** s.\n**Next:** n.\n"
    if threat:
        lead += f"**Threat model:** {threat}\n"
    return (lead + "\n### Affected Files\n| File | Lines | Change type |\n|---|---|---|\n" + rows
            + "\n\n### Root Cause / Entry Point\n> x\n")


class Snapshot(unittest.TestCase):
    def test_lane_machinery_is_path_2(self):
        line, route = snap.snapshot(_handoff(["tools/gh/l1_post.py"]), REPO)
        self.assertEqual((route.path, route.gate_id), (2, "lane-machinery"))
        self.assertTrue(line.startswith("Route (snapshot): path 2 — gate lane-machinery — "))

    def test_the_router_is_lane_machinery(self):
        """harmonic-forge#1319 AC1."""
        for path in ("tools/routing/gates.py", "tools/gh/_route_snapshot.py", "tools/gh/gh_issue.py",
                     "tools/telemetry/emit.py"):
            with self.subTest(path=path):
                _line, route = snap.snapshot(_handoff([path]), REPO)
                self.assertEqual((route.path, route.gate_id), (2, "lane-machinery"))

    def test_hrse_product_is_path_1(self):
        line, route = snap.snapshot(_handoff(["`backend/app/x.py`"]), "vitalharmony/hrse")
        self.assertEqual((route.path, route.gate_id), (1, "hrse-product"))
        self.assertIn("path 1 — gate hrse-product", line)

    def test_header_divider_and_new_rows_add_no_paths(self):
        halves = snap.affected_files(_handoff(["tools/a.py"]), REPO)
        self.assertEqual(halves, {REPO: ["tools/a.py"]})

    def test_annotated_cell_keeps_its_path_and_gate(self):
        """Pass 1: `x.py` (new) was dropped for its space, loosening the route."""
        body = _handoff(["`tools/hooks/batch_auth.py` (new)", "docs/notes.md"])
        self.assertEqual(snap.affected_files(body, REPO), {REPO: ["tools/hooks/batch_auth.py", "docs/notes.md"]})
        self.assertEqual(snap.snapshot(body, REPO)[1].gate_id, "lane-machinery")

    def test_plain_annotated_cell_keeps_its_path(self):
        self.assertEqual(snap.affected_files(_handoff(["tools/a.py (new)"]), REPO), {REPO: ["tools/a.py"]})

    def test_cell_with_two_paths_contributes_both(self):
        body = _handoff(["`docs/a.md`, `tools/hooks/x.py`"])
        self.assertEqual(snap.affected_files(body, REPO), {REPO: ["docs/a.md", "tools/hooks/x.py"]})

    def test_plain_comma_cell_contributes_each_piece(self):
        self.assertEqual(snap.affected_files(_handoff(["docs/a.md, tools/hooks/x.py"]), REPO),
                         {REPO: ["docs/a.md", "tools/hooks/x.py"]})

    def test_path_containing_a_space_is_kept_and_gates(self):
        """Pass 1 (cross-family): a spaced hrse product path must not vanish."""
        body = _handoff(["tools/gh/l1_post.py", "`vitalharmony/hrse:backend/my file.py`"])
        self.assertEqual(snap.affected_files(body, REPO)["vitalharmony/hrse"], ["backend/my file.py"])
        route = snap.snapshot(body, REPO)[1]
        self.assertEqual((route.path, route.gate_id), (1, "hrse-product"))

    def test_all_rows_annotated_is_not_no_scope(self):
        route = snap.snapshot(_handoff(["`tools/hooks/x.py` (new)"]), REPO)[1]
        self.assertEqual(route.gate_id, "lane-machinery")

    def test_no_declared_path_is_ever_dropped_from_a_cell(self):
        """Sticky-wicket's invariant: whatever mix of quoting, commas, notes and
        spaces a cell uses, every path it declares reaches the scope."""
        cells = {
            "`tools/hooks/a.py`, backend/app/services/foo.py": ["tools/hooks/a.py", "backend/app/services/foo.py"],
            "backend/app/x.py, `tools/hooks/a.py` (new)": ["tools/hooks/a.py", "backend/app/x.py"],
            "`a.py`, `b.py`, c.py": ["a.py", "b.py", "c.py"],
            "`my file.py`, docs/n.md": ["my file.py", "docs/n.md"],
            "docs/n.md (new, big)": ["docs/n.md"],
            "tools/a.py": ["tools/a.py"],
            "`tools/hooks/x.py` (new) backend/app/services/foo.py": ["tools/hooks/x.py", "backend/app/services/foo.py"],
            "`backend/app/foo (copy)`": ["backend/app/foo"],
            "backend/my file.py, docs/n.md (a, b)": ["backend/my", "docs/n.md"],
        }
        for cell, declared in cells.items():
            with self.subTest(cell=cell):
                got = snap._cell_paths(cell)
                for path in declared:
                    self.assertTrue(any(path in token for token in got), f"{path!r} lost from {got!r}")

    def test_a_note_before_a_plain_path_keeps_the_stricter_gate(self):
        """Final-head read: `x.py` (new) backend/... must still reach hrse-product."""
        body = _handoff(["`tools/hooks/x.py` (new) backend/app/services/foo.py"])
        route = snap.snapshot(body, "vitalharmony/hrse")[1]
        self.assertEqual((route.path, route.gate_id), (1, "hrse-product"))

    def test_mixed_cell_keeps_the_stricter_gate(self):
        body = _handoff(["`tools/hooks/x.py`, backend/app/services/foo.py"])
        route = snap.snapshot(body, "vitalharmony/hrse")[1]
        self.assertEqual((route.path, route.gate_id), (1, "hrse-product"))

    def test_qualified_path_is_its_own_half(self):
        halves = snap.affected_files(_handoff(["vitalharmony/hrse:backend/x.py", "tools/a.py"]), REPO)
        self.assertEqual(halves, {"vitalharmony/hrse": ["backend/x.py"], REPO: ["tools/a.py"]})

    def test_hostile_threat_model_is_read_from_the_lead(self):
        body = _handoff(["tools/hooks/x.py"], threat="hostile-author: batch-merge-grant")
        self.assertEqual(snap.threat_model(body), "hostile-author: batch-merge-grant")
        self.assertEqual(snap.snapshot(body, REPO)[1].gate_id, "authorization")

    def test_evaluator_error_is_an_unavailable_line(self):
        """AC5."""
        with patch.object(gates, "evaluate", side_effect=KeyError("x")):
            line, route = snap.snapshot(_handoff(["tools/a.py"]), REPO)
        self.assertIsNone(route)
        self.assertEqual(line, "Route (snapshot): unavailable — KeyError")


class TempStore(unittest.TestCase):
    """Route events go to a temp store, never the live telemetry store."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.dict(os.environ, {emit.STORE_ENV: str(Path(self.tmp.name) / "store")})
        patcher.start()
        self.addCleanup(patcher.stop)


class Recording(TempStore):

    def _events(self):
        return route_store.load(KEY)

    def test_first_route_is_recorded_at_the_handoff_checkpoint(self):
        snap.record_snapshot(REPO, 1231, gates.Route(2, "lane-machinery", "r"))
        events = self._events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["attrs"]["checkpoint"], "handoff")

    def test_looser_result_is_not_recorded_in_force(self):
        """AC4."""
        snap.record_snapshot(REPO, 1231, gates.Route(1, "hrse-product", "r"))
        note = snap.record_snapshot(REPO, 1231, gates.Route(2, "lane-machinery", "r"))
        self.assertIn("looser than path 1", note)
        self.assertEqual(route_store.current(KEY)["attrs"]["path"], 1)
        self.assertEqual(len(self._events()), 1)

    def test_f1267_a_looser_floored_route_says_its_floor_is_held(self):
        snap.record_snapshot(REPO, 1231, gates.Route(1, "unparsed-path", "r"))
        note = snap.record_snapshot(REPO, 1231, gates.Route(
            2, "authorization", "r", tier_floor="deep", floor_gate="authorization"))
        self.assertIn("path not recorded, Tier floor deep held", note)
        self.assertEqual(route_store.current(KEY)["attrs"]["tier_floor"], "deep")

    def test_a_tightening_of_the_evaluated_route_is_recorded_beneath_an_override(self):
        """Pass 2: evaluated path 3, override path 1, a handoff evaluating to path 2.
        It is stricter than the evaluated route, so it is recorded (the override
        floor holds meanwhile), not dropped as 'looser than path 1'."""
        route_store.record(KEY, gates.Route(3, "runner", "r"), "runner", "filing")
        route_store.record(KEY, gates.Route(1, "override", "r"), "override", "override")
        self.assertIsNone(snap.record_snapshot(REPO, 1231, gates.Route(2, "lane-machinery", "r")))
        self.assertEqual(route_store.evaluated_path(KEY), 2)
        self.assertEqual(route_store.current(KEY)["attrs"]["path"], 1)

    def test_a_route_looser_than_the_evaluated_one_is_still_refused_beneath_an_override(self):
        route_store.record(KEY, gates.Route(2, "lane-machinery", "r"), "lane-machinery", "filing")
        route_store.record(KEY, gates.Route(1, "override", "r"), "override", "override")
        note = snap.record_snapshot(REPO, 1231, gates.Route(3, "runner", "r"))
        self.assertIn("looser than path 2", note)
        self.assertEqual(route_store.evaluated_path(KEY), 2)

    def test_only_an_override_on_record_is_not_a_baseline(self):
        route_store.record(KEY, gates.Route(1, "override", "r"), "override", "override")
        self.assertIsNone(snap.record_snapshot(REPO, 1231, gates.Route(2, "lane-machinery", "r")))
        self.assertEqual(route_store.evaluated_path(KEY), 2)

    def test_stricter_result_becomes_the_route_in_force(self):
        snap.record_snapshot(REPO, 1231, gates.Route(2, "lane-machinery", "r"))
        self.assertIsNone(snap.record_snapshot(REPO, 1231, gates.Route(1, "hrse-product", "r")))
        self.assertEqual(route_store.current(KEY)["attrs"]["path"], 1)


class ThreatRecord(TempStore):
    """harmonic-forge#1756 operator D12: the declared threat model, its own record."""

    def test_no_record_is_not_hostile(self):
        self.assertFalse(route_store.declared_hostile(KEY))

    def test_good_faith_in_any_spelling_is_not_hostile(self):
        for model in ("good-faith", "Good Faith", "good_faith"):
            route_store.record_threat(KEY, model, decider="l1-post", checkpoint="handoff")
        self.assertFalse(route_store.declared_hostile(KEY))

    def test_a_missing_threat_model_is_recorded_and_not_hostile(self):
        record = route_store.record_threat(KEY, None, decider="l1-post", checkpoint="handoff")
        self.assertEqual((record["threat_model"], record["hostile"]), (None, False))
        self.assertFalse(route_store.declared_hostile(KEY))

    def test_any_hostile_record_is_sticky(self):
        route_store.record_threat(KEY, "hostile-author: x", decider="l1-post", checkpoint="handoff")
        route_store.record_threat(KEY, "good-faith", decider="l1-post", checkpoint="handoff")
        self.assertTrue(route_store.declared_hostile(KEY))
        lines = route_store._threat_path(KEY).read_text().splitlines()
        self.assertEqual(len(lines), 2)

    def test_a_record_is_per_issue(self):
        route_store.record_threat(KEY, "hostile-author", decider="l1-post", checkpoint="handoff")
        self.assertFalse(route_store.declared_hostile(f"{REPO}#1232"))

    def test_an_unreadable_or_malformed_line_raises(self):
        for line in ("{not json\n", '["x"]\n', '{"hostile": "yes"}\n'):
            with self.subTest(line=line):
                path = route_store._threat_path(KEY)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(line)
                with self.assertRaises(RuntimeError):
                    route_store.declared_hostile(KEY)

    def test_an_empty_threat_file_raises(self):
        """Rerun finding 8: a truncated record is unreadable, not good-faith."""
        path = route_store._threat_path(KEY)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
        with self.assertRaises(RuntimeError):
            route_store.declared_hostile(KEY)

    def test_a_non_directory_component_raises_not_absent(self):
        """Post-verdict finding 2."""
        path = route_store._threat_path(KEY)
        path.parent.parent.mkdir(parents=True, exist_ok=True)
        path.parent.write_text("a file where the folder belongs")
        with self.assertRaises(OSError):
            route_store.declared_hostile(KEY)

    def test_the_real_store_is_refused_to_a_test_process(self):
        with patch.object(emit, "_refuses_real_store", return_value=True):
            with self.assertRaises(RuntimeError):
                route_store.record_threat(KEY, "good-faith", decider="l1-post", checkpoint="handoff")
        self.assertFalse(route_store._threat_path(KEY).exists())


class PostedHandoff(TempStore):
    """AC2 and AC3 through `_post_kind`, with the world mocked out."""

    def setUp(self):
        super().setUp()
        for name in ("world_checks", "write_receipt", "validate_sticky_wicket", "_discharge_handoff_owed"):
            patcher = patch.object(post, name, return_value=(["w"], []) if name == "world_checks" else None)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(post.pitch_receipt, "consume")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _post(self, body, comment, labels=None):
        with patch.object(post, "comment_body", comment):
            return post._post_kind(REPO, 1231, "handoff", body, SHA, "b", labels=labels)

    def _posted_path(self, labels):
        posted = {}

        def comment(repo, issue, text):
            posted["text"] = text
            return "https://example.test/c", 1

        self._post(_handoff(["tools/memory/capture_failure.py"]), comment, labels=labels)
        self.line = next(l for l in posted["text"].splitlines() if l.startswith("Route (snapshot):"))
        return route_store.current(KEY)["attrs"]["path"]

    def test_a_te_labelled_handoff_records_path_2(self):
        """harmonic-forge#1242 AC1: `tools/memory/` is not lane machinery, so
        only the `te-label` gate can give path 2 (the router became lane
        machinery in harmonic-forge#1319)."""
        self.assertEqual(self._posted_path({"tooling-exception"}), 2)
        self.assertIn("gate te-label", self.line)

    def test_an_unlabelled_handoff_with_the_same_files_records_path_1(self):
        """harmonic-forge#1242 AC2."""
        self.assertEqual(self._posted_path(set()), 1)

    def test_no_labels_passed_still_posts_and_records_path_1(self):
        """harmonic-forge#1242 AC3: `labels=None` is evaluated without labels."""
        self.assertEqual(self._posted_path(None), 1)

    def test_line_is_inside_the_digest_and_an_event_is_written(self):
        posted = {}

        def comment(repo, issue, text):
            posted["text"] = text
            return "https://example.test/c", 1

        self._post(_handoff(["tools/gh/l1_post.py"]), comment)
        text = posted["text"]
        self.assertIn("Route (snapshot): path 2 — gate lane-machinery", text)
        covered = text.split("<!-- l1-post")[0].rstrip("\n")
        digest = re.search(r"body-sha256=([0-9a-f]{64})", text)[1]
        self.assertEqual(hashlib.sha256(covered.encode()).hexdigest(), digest)
        self.assertEqual(route_store.current(KEY)["attrs"]["checkpoint"], "handoff")

    def test_failed_post_records_nothing(self):
        def comment(*_):
            raise SystemExit("post failed")

        with self.assertRaises(SystemExit):
            self._post(_handoff(["tools/gh/l1_post.py"]), comment)
        self.assertEqual(route_store.load(KEY), [])

    def test_record_error_after_the_post_never_raises(self):
        """AC5."""
        with patch.object(snap, "record_snapshot", side_effect=RuntimeError("store down")):
            url, _ = self._post(_handoff(["tools/gh/l1_post.py"]), lambda *a: ("https://example.test/c", 1))
        self.assertEqual(url, "https://example.test/c")

    def test_d12_a_hostile_handoff_dropped_as_looser_is_still_recorded(self):
        """Preclose review 2 P2 through the post: path 1 in force, so the
        hostile route (path 2) is not recorded, but its threat model is."""
        route_store.record(KEY, gates.Route(1, "unparsed-path", "r"), "l1-post", "handoff")
        body = _handoff(["tools/hooks/x.py"], threat="hostile-author: forged grants")
        self._post(body, lambda *a: ("https://example.test/c", 1))
        self.assertEqual(route_store.current(KEY)["attrs"]["path"], 1)
        self.assertTrue(route_store.declared_hostile(KEY))

    def test_d12_every_handoff_writes_one_threat_record(self):
        self._post(_handoff(["tools/gh/l1_post.py"]), lambda *a: ("https://example.test/c", 1))
        self._post(_handoff(["tools/gh/l1_post.py"], threat=None), lambda *a: ("https://example.test/c", 1))
        lines = route_store._threat_path(KEY).read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertFalse(route_store.declared_hostile(KEY))

    def test_d12_a_threat_record_error_refuses_the_post(self):
        """Post-verdict finding 1: the record is written before the POST, and
        a failed write posts nothing."""
        posted = []
        with patch.object(snap, "record_threat", side_effect=RuntimeError("store down")):
            with self.assertRaises(SystemExit):
                self._post(_handoff(["tools/gh/l1_post.py"]), lambda *a: posted.append(a) or ("u", 1))
        self.assertEqual(posted, [])

    def test_d12_a_later_step_failing_after_the_post_still_leaves_the_record(self):
        with patch.object(post, "write_receipt", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self._post(_handoff(["tools/gh/l1_post.py"], threat="hostile-author"),
                           lambda *a: ("https://example.test/c", 1))
        self.assertTrue(route_store.declared_hostile(KEY))

    def test_d12_a_failed_post_leaves_a_stricter_record(self):
        def comment(*_):
            raise SystemExit("post failed")

        with self.assertRaises(SystemExit):
            self._post(_handoff(["tools/gh/l1_post.py"], threat="hostile-author"), comment)
        self.assertTrue(route_store.declared_hostile(KEY))

    def test_only_a_handoff_carries_the_line(self):
        posted = {}

        def comment(repo, issue, text):
            posted["text"] = text
            return "https://example.test/c", 1

        with patch.object(post, "comment_body", comment):
            post._post_kind(REPO, 1231, "rework", "**Finding:** x\n", SHA, "b", rework_kind="correction")
        self.assertNotIn("Route (snapshot)", posted["text"])
        self.assertEqual(route_store.load(KEY), [])



class CorrectionRework(TempStore):
    """harmonic-forge#1318: a correction rework raises the route floor."""

    def _rework(self, kind="correction", comment=None):
        with patch.object(post, "comment_body", comment or (lambda *a: ("https://example.test/c", 1))):
            return post._post_kind(REPO, 1231, "rework", "**Finding:** x\n", SHA, "b", rework_kind=kind)

    def setUp(self):
        super().setUp()
        for name in ("world_checks", "write_receipt", "validate_sticky_wicket", "_discharge_handoff_owed"):
            patcher = patch.object(post, name, return_value=(["w"], []) if name == "world_checks" else None)
            patcher.start()
            self.addCleanup(patcher.stop)
        route_store.record(KEY, gates.Route(2, "te-label", "labelled"), "l1-post", "handoff")

    def test_a_correction_rework_records_the_floor(self):
        """AC1."""
        self._rework()
        attrs = route_store.current(KEY)["attrs"]
        self.assertEqual((attrs["path"], attrs["gate_id"], attrs["tier_floor"], attrs["floor_gate"]),
                         (2, "te-label", "deep", "correction-rework"))

    def test_a_rebase_rework_records_nothing(self):
        """AC2."""
        self._rework(kind="rebase")
        self.assertEqual(len(route_store.load(KEY)), 1)

    def test_a_refused_post_records_nothing(self):
        """AC3, narrowed by the operator: a refused post records nothing."""
        with patch.object(post, "validate_sticky_wicket", side_effect=SystemExit("refused")):
            with self.assertRaises(SystemExit):
                self._rework()
        self.assertEqual(len(route_store.load(KEY)), 1)

    def test_a_post_whose_read_back_fails_keeps_its_floor(self):
        """harmonic-forge#1318 pass 2 survivor: the floor is written before the POST,
        so a POST that lands and whose read-back then fails still has its floor."""
        def comment(*_):
            raise SystemExit("posted comment did not match the attested body")

        with self.assertRaises(SystemExit):
            self._rework(comment=comment)
        self.assertEqual(route_store.current(KEY)["attrs"]["floor_gate"], "correction-rework")

    def test_a_landed_rework_keeps_its_floor_when_a_later_step_fails(self):
        """harmonic-forge#1318 pass 1: the floor is written before the receipt."""
        with patch.object(post, "write_receipt", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                self._rework()
        self.assertEqual(route_store.current(KEY)["attrs"]["floor_gate"], "correction-rework")

    def test_a_store_error_prints_one_line_and_the_post_succeeds(self):
        """AC4."""
        with patch.object(post.route_store, "record_floor", side_effect=RuntimeError("store down")), \
                patch("builtins.print") as printed:
            url, _ = self._rework()
        self.assertEqual(url, "https://example.test/c")
        lines = [c.args[0] for c in printed.call_args_list if "correction-rework" in str(c.args[0])]
        self.assertEqual(lines, ["[route] correction-rework floor not recorded: RuntimeError: store down"])

    def test_an_issue_with_no_route_prints_the_line(self):
        """AC4, pitch inspection change 1."""
        with patch("builtins.print") as printed, \
                patch.object(post, "comment_body", lambda *a: ("https://example.test/c", 1)):
            post._post_kind(REPO, 1232, "rework", "**Finding:** x\n", SHA, "b", rework_kind="correction")
        self.assertTrue(any("correction-rework floor not recorded: ValueError" in str(c.args[0])
                            for c in printed.call_args_list))


if __name__ == "__main__":
    unittest.main()
