"""Tests for memory_fold_notice.py (harmonic-forge#982, AC3).

`fold_due` is replaced by a stub line function and the suppression file lives
in a temp directory, so nothing reads the operator's store or cache.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import memory_fold_notice as notice

LINE = "memory-fold owed: 7 days since last fold"


def setUpModule():
    """Read no per-user settings, as under the test runner (harmonic-forge#2158)."""
    patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/nonexistent/test-run-xdg-config"})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class Decide(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.suppress = Path(self._tmp.name) / "notice.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_decide(self, payload: dict, lane: str | None = "1", now: float = 1000.0,
                   line: str = LINE, kinds: str = "fallback", deliver: bool = True) -> dict | None:
        env = {} if lane is None else {"LANE": lane}
        out, key = notice.decide(payload, env, now, line_fn=lambda _cwd: (line, kinds if line else ""),
                                 commit_fn=lambda: "", suppress_path=self.suppress)
        if out and key and deliver:
            notice.mark_sent(key, now, self.suppress)
        return out

    def test_lane1_prompt_gets_additional_context_only(self) -> None:
        out = self.run_decide({"prompt": "proactively find work to do", "cwd": "/x"})
        self.assertIsNotNone(out)
        self.assertNotIn("systemMessage", out)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn(LINE, ctx)
        self.assertIn("/memory-triage", ctx)
        self.assertIn("R-0375", ctx)

    def test_other_lanes_and_no_lane_are_silent(self) -> None:
        for lane in ("2", "3", None):
            self.assertIsNone(self.run_decide({"prompt": "hi"}, lane=lane), lane)

    def test_wrapped_prompt_is_silent(self) -> None:
        wrapped = "<task-notification>\n<task-id>x</task-id>\n</task-notification>"
        self.assertIsNone(self.run_decide({"prompt": wrapped}))

    def test_repeat_within_24h_is_suppressed_then_returns(self) -> None:
        self.assertIsNotNone(self.run_decide({"prompt": "a"}, now=1000.0))
        self.assertIsNone(self.run_decide({"prompt": "b"}, now=1000.0 + 3600))
        self.assertIsNotNone(self.run_decide({"prompt": "c"}, now=1000.0 + 25 * 3600))

    def test_a_changed_count_in_the_same_trigger_stays_suppressed(self) -> None:
        self.assertIsNotNone(self.run_decide({"prompt": "a"}, line="memory-fold owed: 15 new", kinds="volume"))
        self.assertIsNone(self.run_decide({"prompt": "b"}, now=1001.0, line="memory-fold owed: 16 new", kinds="volume"))

    def test_a_different_trigger_set_is_not_suppressed(self) -> None:
        self.assertIsNotNone(self.run_decide({"prompt": "a"}, now=1000.0))
        self.assertIsNotNone(self.run_decide({"prompt": "b"}, now=1001.0, kinds="recurrence,fallback"))

    def test_suppression_spans_sessions(self) -> None:
        self.assertIsNotNone(self.run_decide({"prompt": "a", "session_id": "s1"}))
        self.assertIsNone(self.run_decide({"prompt": "a", "session_id": "s2"}, now=1001.0))

    def test_compaction_start_delivers_despite_suppression(self) -> None:
        self.assertIsNotNone(self.run_decide({"prompt": "a", "session_id": "s1"}))
        out = self.run_decide({"hook_event_name": "SessionStart", "source": "compact",
                               "session_id": "s1"}, now=1001.0)
        self.assertIsNotNone(out)

    def test_undelivered_notice_is_not_suppressed(self) -> None:
        self.assertIsNotNone(self.run_decide({"prompt": "a"}, deliver=False))
        self.assertIsNotNone(self.run_decide({"prompt": "b"}, now=1001.0))

    def test_session_start_always_gets_the_line(self) -> None:
        self.assertIsNotNone(self.run_decide({"prompt": "a"}))
        out = self.run_decide({"hook_event_name": "SessionStart", "source": "clear"}, now=1001.0)
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "SessionStart")

    def test_nothing_owed_is_silent(self) -> None:
        self.assertIsNone(self.run_decide({"prompt": "a"}, line=""))


class FailedCommit(unittest.TestCase):
    """harmonic-forge#1786: a session start says that the store's hourly commit failed."""

    def decide(self, event: str, state: str, line: str = "", lane: str = "1") -> str:
        done = subprocess.CompletedProcess([], 0, state + "\n", "")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(notice.subprocess, "run", return_value=done) as run:
            out, self.key = notice.decide({"hook_event_name": event, "prompt": "hi"}, {"LANE": lane}, 1000.0,
                                          line_fn=lambda _cwd: (line, "k" if line else ""),
                                          suppress_path=Path(tmp, "notice.json"))
        if run.called:
            self.assertEqual(run.call_args.args[0],
                             ["systemctl", "--user", "is-failed", "forge-memory-commit.service"])
            self.assertEqual(run.call_args.kwargs["timeout"], 2)
        return out["hookSpecificOutput"]["additionalContext"] if out else ""

    def test_a_session_start_says_the_last_run_failed(self) -> None:
        self.assertIn("failed on its last run", self.decide("SessionStart", "failed"))
        self.assertIsNone(self.key)

    def test_it_joins_an_owed_fold(self) -> None:
        text = self.decide("SessionStart", "failed", line="memory-fold owed: x")
        self.assertTrue(text.startswith("memory-fold owed: x. "))
        self.assertIn("failed on its last run", text)
        self.assertIsNotNone(self.key)

    def test_it_is_silent_otherwise(self) -> None:
        for event, state, lane in (("SessionStart", "inactive", "1"), ("SessionStart", "active", "1"),
                                   ("UserPromptSubmit", "failed", "1"), ("SessionStart", "failed", "2")):
            with self.subTest(event=event, state=state, lane=lane):
                self.assertEqual(self.decide(event, state, lane=lane), "")

    def test_no_systemd_and_no_answer_are_silent(self) -> None:
        for error in (FileNotFoundError(), subprocess.TimeoutExpired("systemctl", 2)):
            with self.subTest(error=error), mock.patch.object(notice.subprocess, "run", side_effect=error):
                self.assertEqual(notice.commit_line(), "")

    def test_main_prints_it_with_no_fold_owed(self) -> None:
        payload = json.dumps({"hook_event_name": "SessionStart", "cwd": "/"})
        with mock.patch.dict(os.environ, {"LANE": "1"}), \
                mock.patch.object(notice, "_learning_off", return_value=False), \
                mock.patch.object(notice, "decide", return_value=(notice._output("SessionStart", "said"), None)), \
                mock.patch.object(notice.sys, "stdin", io.StringIO(payload)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(notice.main(), 0)
        self.assertIn("said", out.getvalue())


class MainEndToEnd(unittest.TestCase):
    """main() for real: fold_due runs against a temp store and cache, the first
    tick delivers and records, the second is suppressed."""

    def test_second_tick_is_suppressed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store, config, cache = root / "store", root / "config", root / "cache"
            store.mkdir()
            config.mkdir()
            (store / "MEMORY.md").write_text("# Memory Index\n")
            (config / "settings.json").write_text(json.dumps({"autoMemoryDirectory": str(store)}))
            env = {**os.environ, "LANE": "1", "CLAUDE_CONFIG_DIR": str(config),
                   "XDG_CACHE_HOME": str(cache)}
            payload = json.dumps({"prompt": "proactively find work to do", "cwd": tmp})
            outs = [subprocess.run([sys.executable, str(HERE / "memory_fold_notice.py")],
                                   input=payload, capture_output=True, text=True, env=env,
                                   timeout=60).stdout for _ in range(2)]
            self.assertTrue((cache / "harmonic-forge" / "memory_fold" / "notice.json").exists())
        first = json.loads(outs[0])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("memory-fold owed: no marker", first)
        self.assertNotIn("could not be written", first)
        self.assertEqual(outs[1], "")


class Main(unittest.TestCase):
    def test_garbage_input_exits_zero_silently(self) -> None:
        result = subprocess.run([sys.executable, str(HERE / "memory_fold_notice.py")],
                                input="not json", capture_output=True, text=True,
                                env={**os.environ, "LANE": "1"}, timeout=30)
        self.assertEqual((result.returncode, result.stdout), (0, ""))

    def test_not_lane1_exits_zero_silently(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "LANE"}
        result = subprocess.run([sys.executable, str(HERE / "memory_fold_notice.py")],
                                input=json.dumps({"prompt": "hi"}), capture_output=True,
                                text=True, env=env, timeout=30)
        self.assertEqual((result.returncode, result.stdout), (0, ""))


class ObeysTheDeclaredSide(unittest.TestCase):
    """harmonic-forge#2158 AC3: this hook acts while learning is on, and does nothing
    while a valid `lane_hook_overlay` leaves learning out. No file, or one that holds
    no valid value, leaves it on."""

    def test_acts_unless_a_valid_value_leaves_learning_out(self):
        for text, acts in ((None, True), ('lane_hook_overlay = "operator"', True),
                           ('lane_hook_overlay = "learning"', True), ('lane_hook_overlay = "yes"', True),
                           ("lane_hook_overlay = ", True), ('timezone = "UTC"', True),
                           ('lane_hook_overlay = "belt"', False), ('lane_hook_overlay = "none"', False)):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as xdg:
                if text is not None:
                    config = Path(xdg) / "harmonic-forge"
                    config.mkdir()
                    (config / "instance.toml").write_text(text + "\n", encoding="utf-8")
                with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": xdg}):
                    self.assertEqual(self._acts(), acts)

    def _acts(self) -> bool:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "store"
            store.mkdir()
            (store / "MEMORY.md").write_text("# Memory Index\n")
            (Path(tmp) / "settings.json").write_text(json.dumps({"autoMemoryDirectory": str(store)}))
            result = subprocess.run(
                [sys.executable, str(HERE / "memory_fold_notice.py")],
                input=json.dumps({"prompt": "hi", "cwd": tmp}),
                env={**os.environ, "LANE": "1", "CLAUDE_CONFIG_DIR": tmp, "XDG_CACHE_HOME": tmp},
                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return "memory-fold owed" in result.stdout


if __name__ == "__main__":
    unittest.main()
