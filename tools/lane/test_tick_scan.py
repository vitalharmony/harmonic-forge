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
                  event_at: str | None = None) -> dict:
    attrs = {"family": family, "reason": reason, "model_used": used, "detail": "exited 3"}
    if event_at is not None:
        attrs["event_at"] = event_at
    return {"source": "model-catalog", "ts": ts, "event_type": "model-catalog.fallback", "attrs": attrs}


class ModelCatalog(unittest.TestCase):
    """harmonic-forge#1744 AC5: one operator line per distinct failure,
    re-armed by a later success, printed before main's early returns."""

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

    def succeed(self, at: str) -> None:
        (self.root / "cache").mkdir(exist_ok=True)
        (self.root / "cache" / "sol.json").write_text(
            json.dumps({"family": "sol", "model": "gpt-c", "resolved_at": at}))

    def tick(self) -> list[str]:
        return [ln for ln in tick_scan.raise_catalog_failures() if ln.startswith("operator-owed:")]

    def test_a_failure_is_raised_once_with_its_fix(self) -> None:
        self.record(catalog_event("2026-12-04T01:00:00Z"))
        lines = self.tick()
        self.assertEqual(len(lines), 1)
        self.assertIn("model catalog sol: exit", lines[0])
        self.assertIn("codex --version", lines[0])
        self.assertIn("cached gpt-c", lines[0])
        self.record(catalog_event("2026-12-04T01:05:00Z"))
        self.assertEqual(self.tick(), [], "a repeated identical failure is not raised again")

    def test_a_distinct_reason_is_raised_on_its_own(self) -> None:
        self.record(catalog_event("2026-12-04T01:00:00Z"),
                    catalog_event("2026-12-04T01:01:00Z", reason="hung"))
        self.assertEqual(len(self.tick()), 2)

    def test_a_success_rearms_the_key(self) -> None:
        self.record(catalog_event("2026-12-04T01:00:00Z"))
        self.assertEqual(len(self.tick()), 1)
        self.succeed("2026-12-04T02:00:00+00:00")
        self.assertEqual(self.tick(), [], "the success itself raises nothing")
        self.record(catalog_event("2026-12-04T03:00:00Z"))
        self.assertEqual(len(self.tick()), 1, "a later outage is raised again")

    def test_an_unraised_failure_followed_by_a_success_is_still_raised(self) -> None:
        """Preclose pass 1, row 1: an intermittent failure whose next lookup
        succeeds before the tick is raised; a success never hides a failure
        the operator was not told about."""
        self.record(catalog_event("2026-12-04T01:00:00Z"))
        self.succeed("2026-12-04T02:00:00+00:00")
        self.assertEqual(len(self.tick()), 1)

    def test_a_failure_inside_the_raised_outage_is_not_raised_again(self) -> None:
        """A second failure after the raise, before any success, is the same
        outage."""
        self.record(catalog_event("2026-12-04T01:00:00Z"))
        self.assertEqual(len(self.tick()), 1)
        self.record(catalog_event("2026-12-04T01:30:00Z"))
        self.succeed("2026-12-04T02:00:00+00:00")
        self.assertEqual(self.tick(), [], "a failure before the re-arming success is the raised outage")

    def test_a_same_second_failure_after_a_success_rearms_by_precise_time(self) -> None:
        """Preclose pass 1, row 2: event_at keeps microseconds, so a failure
        in the same second as, but after, a success re-arms the key."""
        self.record(catalog_event("2026-12-04T01:00:00Z", event_at="2026-12-04T01:00:00.100000+00:00"))
        self.assertEqual(len(self.tick()), 1)
        self.succeed("2026-12-04T01:00:08.248406+00:00")
        self.record(catalog_event("2026-12-04T01:00:08Z", event_at="2026-12-04T01:00:08.600000+00:00"))
        self.assertEqual(len(self.tick()), 1)

    def test_two_ticks_at_once_raise_one_line(self) -> None:
        """Preclose pass 1, row 7: the seen state is read and written under
        one lock, so a tick waits while another holds it."""
        import fcntl  # noqa: PLC0415
        import threading  # noqa: PLC0415
        import time  # noqa: PLC0415
        self.record(catalog_event("2026-12-04T01:00:00Z"))
        cache = self.root / "cache"
        cache.mkdir(exist_ok=True)
        result = []
        with open(cache / ".operator-seen.lock", "a", encoding="utf-8") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            worker = threading.Thread(target=lambda: result.append(self.tick()))
            worker.start()
            time.sleep(0.3)
            self.assertTrue(worker.is_alive(), "the tick did not wait for the lock")
            fcntl.flock(held, fcntl.LOCK_UN)
        worker.join(5)
        self.assertEqual(len(result[0]), 1)

    def test_no_cached_model_says_calls_refuse(self) -> None:
        self.record(catalog_event("2026-12-04T01:00:00Z", reason="codex-missing", used=""))
        self.assertIn("cross-family Codex calls refuse", self.tick()[0])

    def test_n5_the_line_prints_with_lane_unset(self) -> None:
        self.record(catalog_event("2026-12-04T01:00:00Z"))
        out = io.StringIO()
        with mock.patch.dict(os.environ), contextlib.redirect_stdout(out):
            os.environ.pop("LANE", None)
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            self.assertEqual(tick_scan.main([]), 0)
        self.assertTrue(out.getvalue().startswith("operator-owed: model catalog sol"), out.getvalue())

    def test_a_test_process_never_reads_or_writes_the_real_seen_state(self) -> None:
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
                             ["tick-scan: model-catalog state unreadable: denied"])


if __name__ == "__main__":
    unittest.main()
