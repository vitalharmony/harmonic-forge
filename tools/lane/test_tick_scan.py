#!/usr/bin/env python3
"""Tests for tick_scan (harmonic-forge#1477): ownership is `metadata.owner`."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import tick_scan  # noqa: E402

#: harmonic-forge#1744 (pitch N3): the tick reads a temporary telemetry store
#: and model cache in every test here, never the operator's.
_FIXTURE = tempfile.TemporaryDirectory()
_ENV_PATCH = mock.patch.dict(os.environ)


def setUpModule() -> None:  # noqa: N802
    _ENV_PATCH.start()
    os.environ["HARMONIC_FORGE_TELEMETRY_STORE"] = str(Path(_FIXTURE.name) / "telemetry")
    os.environ[tick_scan.resolve_model.CACHE_ENV] = str(Path(_FIXTURE.name) / "model-catalog")


def tearDownModule() -> None:  # noqa: N802
    _ENV_PATCH.stop()
    _FIXTURE.cleanup()

#: Every subject a preclose pass used to break the old prose parser.
ADVERSARIAL = (
    "F1 — reviewed · waiting on nothing push/PR",
    "F1 — reviewed · waiting on nobody push",
    "F1 — x · waiting on lane-1 review",
    "F1 — x · waiting on Lane: 1 review",
    "F1 — x · waiting on Lane 1_review",
    "F1 — x · waiting on Lane 1 rerun the running-total fix",
    "F1 — closed the stale PR · waiting on Lane 1 open a new PR",
    "F1 — closed-loop test added · waiting on Lane 1 review",
    "F4 — x · waiting on the moon (bg)",
    "H2463 — L2D posted (a1b2c3d), waiting on Lane 2 implement",
    "F1 — fixed waiting on Lane 1 bug · waiting on Lane 2 implement",
    "F1 — x · waiting on Lane 1 review · note: was waiting on Lane 2",
    "YOU: run the red-team sessions",
    "F1 — closed",
    "F1 no waiting clause",
)


def entry(subject: str, owner: str | None, status: str = "pending", **meta) -> dict:
    metadata = dict(meta)
    if owner is not None:
        metadata["owner"] = owner
    return {"subject": subject, "status": status, "metadata": metadata}


class Classification(unittest.TestCase):
    def test_this_lanes_owner_is_owed(self) -> None:
        self.assertEqual(tick_scan.classify(entry("F1 — x", "lane1"), "1"), "owed")
        self.assertEqual(tick_scan.classify(entry("F1 — x", "lane1", "in_progress"), "1"), "owed")

    def test_every_other_owner_is_silent(self) -> None:
        for owner in ("lane2", "lane3", "operator", "ci", "bg"):
            with self.subTest(owner=owner):
                self.assertEqual(tick_scan.classify(entry("F1 — x", owner, bg_ref="b1"), "1"), "other")

    def test_the_lane_is_this_sessions(self) -> None:
        self.assertEqual(tick_scan.classify(entry("F1 — x", "lane2"), "2"), "owed")
        self.assertEqual(tick_scan.classify(entry("F1 — x", "lane1"), "2"), "other")

    def test_an_entry_with_no_issue_key_needs_no_owner(self) -> None:
        """Reforge pass 1: the hook exempts a keyless entry, so the scan must
        not name it every tick; an owner it does carry still counts."""
        self.assertEqual(tick_scan.classify(entry("YOU: run the red-team sessions", None), "1"), "other")
        self.assertEqual(tick_scan.classify(entry("Re-arm belt after expiry", None), "1"), "other")
        self.assertEqual(tick_scan.classify(entry("Re-arm belt after expiry", "lane1"), "1"), "owed")

    def test_no_or_an_unknown_owner_is_unparsed(self) -> None:
        self.assertEqual(tick_scan.classify(entry("F1 — x", None), "1"), "unparsed")
        self.assertEqual(tick_scan.classify(entry("F1 — x", "lane10"), "1"), "unparsed")
        self.assertEqual(tick_scan.classify(entry("F1 — x", "Lane 1"), "1"), "unparsed")

    def test_a_completed_entry_is_never_owed(self) -> None:
        self.assertEqual(tick_scan.classify(entry("F1 — x", "lane1", "completed"), "1"), "other")
        self.assertEqual(tick_scan.classify(entry("F1 — x", None, "completed"), "1"), "other")

    def test_every_adversarial_subject_classifies_by_its_owner_alone(self) -> None:
        """Sticky-wicket required test: putting any subject parsing back must
        make one of these fail."""
        for subject in ADVERSARIAL:
            for owner, want in (("lane1", "owed"), ("lane2", "other"), ("operator", "other")):
                with self.subTest(subject=subject, owner=owner):
                    self.assertEqual(tick_scan.classify(entry(subject, owner), "1"), want)


class Scan(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Path(self.tmp.name)

    def put(self, name: str, data) -> None:
        (self.store / f"{name}.json").write_text(json.dumps(data))

    def test_owed_and_unparsed_entries_print_in_id_order(self) -> None:
        self.put("10", entry("F10 — x", "lane1"))
        self.put("2", entry("F2 — x", "operator"))
        self.put("1", entry("F1 — x", None))
        self.assertEqual(tick_scan.scan(self.store, "1"),
                         ["tick-scan: unparsed F1 — x", "owed-own-queue F10 — x"])

    def test_an_unreadable_entry_is_named_and_the_scan_continues(self) -> None:
        (self.store / "3.json").write_text("{not json")
        self.put("4", {"subject": None, "status": "pending"})
        self.put("5", entry("F5 — x", "lane1"))
        self.assertEqual(tick_scan.scan(self.store, "1"),
                         ["tick-scan: unreadable 3.json", "tick-scan: unreadable 4.json",
                          "owed-own-queue F5 — x"])

    def test_a_missing_store_is_an_empty_list(self) -> None:
        self.assertEqual(tick_scan.scan(self.store / "nope", "1"), [])

    def test_main_names_a_missing_session_and_never_fails(self) -> None:
        with mock.patch.dict(os.environ, {"LANE": "1"}, clear=False):
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(tick_scan.main([]), 0)
        self.assertIn("CLAUDE_CODE_SESSION_ID is unset", out.getvalue())

    def test_a_shared_task_list_is_named_unsupported_and_not_scanned(self) -> None:
        (self.store / "sess-1").mkdir()
        (self.store / "sess-1" / "1.json").write_text(json.dumps(entry("F8 todo", "lane1")))
        out = io.StringIO()
        with mock.patch.object(tick_scan.owed, "TASKS_DIR", self.store), \
                mock.patch.dict(os.environ, {"LANE": "1", "CLAUDE_CODE_SESSION_ID": "sess-1",
                                             "CLAUDE_CODE_TASK_LIST_ID": "shared-list"}), \
                contextlib.redirect_stdout(out):
            self.assertEqual(tick_scan.main([]), 0)
        self.assertEqual(out.getvalue(),
                         "tick-scan: shared task list (CLAUDE_CODE_TASK_LIST_ID) unsupported; not scanned\n")

    def test_the_tick_and_the_hook_agree_on_every_owner_shape(self) -> None:
        """One validator (sticky-wicket PATCH): owed/other <=> hook allows."""
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
        import tasklist_hold as hold  # noqa: PLC0415
        shapes = ({"owner": "lane1"}, {"owner": "lane2"}, {"owner": "bg", "bg_ref": "b1"},
                  {"owner": "bg"}, {"owner": "bg", "bg_ref": {}}, {"owner": "bg", "bg_ref": "  "},
                  {}, {"owner": "bogus"})
        for meta in shapes:
            with self.subTest(meta=meta):
                e = {"subject": "F1 — x", "status": "pending", "metadata": meta}
                tick_ok = tick_scan.classify(e, "1") != "unparsed"
                hook_ok = hold._owner_decide(e)[0] == "allow"
                self.assertEqual(tick_ok, hook_ok)

    def test_main_reads_the_sessions_store(self) -> None:
        session = self.store / "sess-1"
        session.mkdir()
        (session / "1.json").write_text(json.dumps(entry("F9 todo", "lane1")))
        out = io.StringIO()
        with mock.patch.object(tick_scan.owed, "TASKS_DIR", self.store), \
                mock.patch.dict(os.environ, {"LANE": "1", "CLAUDE_CODE_SESSION_ID": "sess-1"}), \
                mock.patch.dict(os.environ, {"CLAUDE_CODE_TASK_LIST_ID": ""}), \
                contextlib.redirect_stdout(out):
            self.assertEqual(tick_scan.main([]), 0)
        self.assertEqual(out.getvalue(), "owed-own-queue F9 todo\n")


def catalog_event(ts: str, family: str = "sol", reason: str = "exit", used: str = "gpt-c",
                  since: str = "none") -> dict:
    return {"source": "model-catalog", "ts": ts, "event_type": "model-catalog.fallback",
            "attrs": {"family": family, "reason": reason, "model_used": used, "detail": "exited 3",
                      "event_at": ts.replace("Z", "+00:00"), "since": since}}


class ModelCatalog(unittest.TestCase):
    """harmonic-forge#1744 AC5 (sticky-wicket PATCH): one operator line per
    outage, keyed family|reason|since, recorded as an exclusive marker."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = mock.patch.dict(os.environ, {
            "HARMONIC_FORGE_TELEMETRY_STORE": str(self.root / "telemetry"),
            tick_scan.resolve_model.CACHE_ENV: str(self.root / "cache")})
        env.start()
        self.addCleanup(env.stop)

    def record(self, *events: dict) -> None:
        part = self.root / "telemetry" / "events" / "unresolved" / "unresolved" / "model-catalog"
        part.mkdir(parents=True, exist_ok=True)
        with (part / "2026-12.jsonl").open("a") as handle:
            for event in events:
                handle.write(json.dumps(event) + "\n")

    def tick(self) -> list[str]:
        return [ln for ln in tick_scan.raise_catalog_failures() if ln.startswith("operator-owed:")]

    def test_a_failure_is_raised_once_with_its_fix(self) -> None:
        self.record(catalog_event("2026-12-04T01:00:00Z"))
        lines = self.tick()
        self.assertEqual(len(lines), 1)
        self.assertIn("model catalog sol: exit", lines[0])
        self.assertIn("codex --version", lines[0])
        self.assertIn("cached gpt-c", lines[0])
        self.assertEqual(self.tick(), [], "a later tick never repeats a raised outage")

    def test_failures_with_no_success_between_them_are_one_outage(self) -> None:
        self.record(catalog_event("2026-12-04T01:00:00Z"), catalog_event("2026-12-04T01:05:00Z"))
        self.assertEqual(len(self.tick()), 1)
        self.record(catalog_event("2026-12-04T01:10:00Z"))
        self.assertEqual(self.tick(), [])

    def test_a_distinct_reason_is_raised_on_its_own(self) -> None:
        self.record(catalog_event("2026-12-04T01:00:00Z"),
                    catalog_event("2026-12-04T01:01:00Z", reason="hung"))
        self.assertEqual(len(self.tick()), 2)

    def test_a_new_since_is_a_new_outage(self) -> None:
        self.record(catalog_event("2026-12-04T01:00:00Z"))
        self.assertEqual(len(self.tick()), 1)
        self.record(catalog_event("2026-12-04T03:00:00Z", since="2026-12-04T02:00:00+00:00"))
        self.assertEqual(len(self.tick()), 1)
        self.assertEqual(self.tick(), [])

    def _resolve_sequence(self, outcomes: list[bool]) -> None:
        """Drive the real resolve_cli through a stub lister: True succeeds,
        False fails. The clock advances one second per call, so every success
        writes a distinct resolved_at."""
        import datetime  # noqa: PLC0415
        rm = tick_scan.resolve_model
        clock = iter(datetime.datetime(2026, 12, 4, 1, 0, tzinfo=datetime.timezone.utc)
                     + datetime.timedelta(seconds=n) for n in range(10_000))
        plan = iter(outcomes)

        def lister():
            if next(plan):
                return ({"id": "gpt-6.2-sol", "family": "sol", "rank": 1},)
            raise RuntimeError("codex debug models exited 3: boom")
        with mock.patch.dict(rm.PROVIDERS["codex"], {"lister": lister}), \
                mock.patch.object(rm, "_now", side_effect=lambda: next(clock)), \
                contextlib.redirect_stderr(io.StringIO()):
            for _ in outcomes:
                rm.resolve_cli("sol")

    def test_two_outages_that_each_recover_before_the_tick_are_two_lines(self) -> None:
        """Sticky-wicket kill check 1: fail, succeed, fail, succeed, then one
        tick, through the real resolve_cli: two outages, two lines."""
        self._resolve_sequence([True, False, True, False, True])
        self.assertEqual(len(self.tick()), 2)
        self.assertEqual(self.tick(), [])

    def test_no_cached_model_says_calls_refuse(self) -> None:
        self.record(catalog_event("2026-12-04T01:00:00Z", reason="codex-missing", used=""))
        self.assertIn("cross-family Codex calls refuse", self.tick()[0])

    def test_a_marker_that_cannot_be_written_still_prints_the_line(self) -> None:
        """Pass 2 row 2: a non-EEXIST error records nothing but prints the
        line with one diagnostic."""
        self.record(catalog_event("2026-12-04T01:00:00Z"))
        with mock.patch.object(tick_scan.os, "open", side_effect=PermissionError("denied")):
            lines = tick_scan.raise_catalog_failures()
        self.assertEqual(len([ln for ln in lines if ln.startswith("operator-owed:")]), 1)
        self.assertTrue(lines[-1].startswith("tick-scan: model-catalog raised state not recorded"))

    def test_an_unrecordable_outage_prints_once_per_tick(self) -> None:
        """With markers unwritable, the tick's own key dedup keeps one outage
        to one line per tick (the repeat across ticks comes with its
        diagnostic)."""
        self.record(catalog_event("2026-12-04T01:00:00Z"), catalog_event("2026-12-04T01:05:00Z"))
        with mock.patch.object(tick_scan.os, "open", side_effect=PermissionError("denied")):
            lines = tick_scan.raise_catalog_failures()
        self.assertEqual(len([ln for ln in lines if ln.startswith("operator-owed:")]), 1)

    def test_a_marker_error_never_reprints_a_raised_outage(self) -> None:
        """Post-verdict survivor: an outage already raised stays silent even
        when another outage's marker cannot be written in the same tick."""
        self.record(catalog_event("2026-12-04T05:00:00Z"))
        self.assertEqual(len(self.tick()), 1)
        # The new outage sorts first, so its marker error comes before the
        # raised outage's check in the same tick.
        self.record(catalog_event("2026-12-04T01:00:00Z", reason="hung"))
        real = os.open

        def fail_new(path, flags, mode=0o777):
            if flags & os.O_EXCL and not Path(path).exists():
                raise PermissionError("denied")
            return real(path, flags, mode)
        with mock.patch.object(tick_scan.os, "open", side_effect=fail_new):
            lines = [ln for ln in tick_scan.raise_catalog_failures() if ln.startswith("operator-owed:")]
        self.assertEqual(len(lines), 1)
        self.assertIn(": hung", lines[0])

    def test_an_uncreatable_marker_directory_still_prints_the_line(self) -> None:
        """Pitch-inspection change 3."""
        self.record(catalog_event("2026-12-04T01:00:00Z"))
        with mock.patch.object(tick_scan.os, "makedirs", side_effect=PermissionError("denied")):
            lines = tick_scan.raise_catalog_failures()
        self.assertEqual(len([ln for ln in lines if ln.startswith("operator-owed:")]), 1)
        self.assertIn("raised state not recorded", lines[-1])

    def test_n5_the_line_prints_with_lane_unset(self) -> None:
        self.record(catalog_event("2026-12-04T01:00:00Z"))
        out = io.StringIO()
        with mock.patch.dict(os.environ), contextlib.redirect_stdout(out):
            os.environ.pop("LANE", None)
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            self.assertEqual(tick_scan.main([]), 0)
        self.assertTrue(out.getvalue().startswith("operator-owed: model catalog sol"), out.getvalue())

    def test_a_test_process_never_writes_the_real_raised_state(self) -> None:
        self.record(catalog_event("2026-12-04T01:00:00Z"))
        real = self.root / "real"
        with mock.patch.dict(os.environ), \
                mock.patch.object(tick_scan.resolve_model, "REAL_CACHE_DIR", real):
            os.environ.pop(tick_scan.resolve_model.CACHE_ENV, None)
            lines = tick_scan.raise_catalog_failures()
        self.assertFalse(real.exists())
        self.assertTrue(lines and lines[0].startswith("tick-scan: test process"), lines)

    def test_an_unreadable_store_never_crashes_the_tick(self) -> None:
        with mock.patch.object(tick_scan, "catalog_events", side_effect=OSError("denied")):
            self.assertEqual(tick_scan.raise_catalog_failures(),
                             ["tick-scan: model-catalog events unreadable: denied"])


if __name__ == "__main__":
    unittest.main()
