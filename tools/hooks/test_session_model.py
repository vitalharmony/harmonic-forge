#!/usr/bin/env python3
"""Unit tests for session_model.py and record_session_model.py
(harmonic-forge#656 AC4). Filesystem only, never the operator's real home or
cache. Run: python3 tools/hooks/test_session_model.py"""

import json
import os
import random
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import record_session_model  # noqa: E402
import session_model as sm  # noqa: E402

# Shapes copied from real Claude Code 2.1.270 transcripts (2026-09-14).
ATTACHMENT_OPUS = {
    "isSidechain": False, "type": "attachment",
    "attachment": {"type": "model", "identity": {
        "modelId": "claude-opus-5[1m]", "marketingName": "Opus 5 (1M context)",
        "knowledgeCutoff": "May 2026"}},
}
SET_OPUS = {"type": "user", "message": {"role": "user", "content":
            "<local-command-stdout>Set model to `Opus 5 (1M context)` for this session "
            "only</local-command-stdout>"}}
SET_SONNET_ANSI = {"type": "user", "message": {"role": "user", "content":
                   "<local-command-stdout>Set model to \x1b[1mSonnet 5\x1b[22m and saved "
                   "as your default for new sessions</local-command-stdout>"}}
SET_FABLE = {"type": "user", "message": {"role": "user", "content":
             "<local-command-stdout>Set model to `Fable 5.1` for this session only"
             "</local-command-stdout>"}}


def assistant(model):
    return {"type": "assistant", "message": {"role": "assistant", "model": model,
                                             "content": [{"type": "text", "text": "ok"}]}}


def user(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        (self.home / ".claude").mkdir(parents=True)
        self.records = self.root / "records"
        # harmonic-forge#671: `current_model` calls `launch_model()` with no
        # environ/proc_root, so it reads the real ANTHROPIC_MODEL and the real
        # ancestor `--model` -- every lane session carries one. These fixtures
        # own every source; `LaunchModelTests` covers real resolution explicitly.
        launch = mock.patch.object(sm, "launch_model", return_value=None)
        launch.start()
        self.addCleanup(launch.stop)

    def transcript(self, *entries):
        path = self.root / "t.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in entries))
        return str(path)

    def current(self, transcript, cwd="", session_id=None):
        return sm.current_model(transcript, cwd, session_id,
                                record_dir=self.records, home=self.home)


class TranscriptSources(Base):
    def test_assistant_message_model(self):
        path = self.transcript(user("hi"), assistant("claude-sonnet-5"))
        self.assertEqual(self.current(path), "claude-sonnet-5")

    def test_later_model_command_beats_earlier_assistant(self):
        path = self.transcript(assistant("claude-sonnet-5"), SET_OPUS)
        self.assertEqual(self.current(path), "Opus 5 (1M context)")
        self.assertEqual(sm.family(self.current(path)), "opus")

    def test_later_assistant_beats_earlier_model_command(self):
        path = self.transcript(SET_OPUS, assistant("claude-sonnet-5"))
        self.assertEqual(self.current(path), "claude-sonnet-5")

    def test_attachment_model_id(self):
        path = self.transcript(assistant("claude-sonnet-5"), ATTACHMENT_OPUS)
        self.assertEqual(self.current(path), "claude-opus-5[1m]")

    def test_ansi_bold_display_name_from_older_builds(self):
        path = self.transcript(assistant("claude-opus-5"), SET_SONNET_ANSI)
        self.assertEqual(self.current(path), "Sonnet 5")

    def test_fable_display_name(self):
        self.assertEqual(sm.family(self.current(self.transcript(SET_FABLE))), "fable")

    def test_quoted_set_model_text_is_not_a_command(self):
        """A compaction summary or pasted text quoting the output is not a switch."""
        quoted = user("the operator ran /model: <local-command-stdout>Set model to "
                      "`Opus 5`</local-command-stdout>")
        path = self.transcript(assistant("claude-sonnet-5"), quoted)
        self.assertEqual(self.current(path), "claude-sonnet-5")

    def test_synthetic_and_sidechain_entries_are_skipped(self):
        side = assistant("claude-haiku-4-5")
        side["isSidechain"] = True
        path = self.transcript(assistant("claude-sonnet-5"), assistant("<synthetic>"), side)
        self.assertEqual(self.current(path), "claude-sonnet-5")


class Fallbacks(Base):
    def test_session_start_record_used_when_transcript_has_none(self):
        record_session_model.record({"session_id": "abc-123", "model": "claude-opus-5"},
                                    record_dir=self.records)
        path = self.transcript(user("first prompt"))
        self.assertEqual(self.current(path, session_id="abc-123"), "claude-opus-5")

    def test_transcript_beats_record(self):
        record_session_model.record({"session_id": "abc", "model": "claude-opus-5"},
                                    record_dir=self.records)
        path = self.transcript(assistant("claude-sonnet-5"))
        self.assertEqual(self.current(path, session_id="abc"), "claude-sonnet-5")

    def test_record_rejects_path_like_session_ids(self):
        self.assertIsNone(record_session_model.record(
            {"session_id": "../../etc/x", "model": "opus"}, record_dir=self.records))
        self.assertFalse(self.records.exists())

    def test_settings_order_local_then_project_then_user(self):
        project = self.root / "proj"
        (project / ".git").mkdir(parents=True)
        (project / ".claude").mkdir()
        sub = project / "a" / "b"
        sub.mkdir(parents=True)
        (self.home / ".claude" / "settings.json").write_text(json.dumps({"model": "sonnet"}))
        self.assertEqual(self.current("", cwd=str(sub)), "sonnet")
        (project / ".claude" / "settings.json").write_text(json.dumps({"model": "opus"}))
        self.assertEqual(self.current("", cwd=str(sub)), "opus")
        (project / ".claude" / "settings.local.json").write_text(json.dumps({"model": "fable"}))
        self.assertEqual(self.current("", cwd=str(sub)), "fable")

    def test_nothing_resolves_to_none(self):
        self.assertIsNone(self.current(str(self.root / "missing.jsonl"), cwd=str(self.root)))

    def test_malformed_settings_are_skipped(self):
        (self.home / ".claude" / "settings.json").write_text("{not json")
        self.assertIsNone(self.current("", cwd=str(self.root)))

    def test_isolation_holds_when_the_environment_names_a_model(self):
        """harmonic-forge#671 AC3: fails if `Base.setUp`'s launch_model patch is removed."""
        with mock.patch.dict(os.environ, {"ANTHROPIC_MODEL": "opus"}):
            self.assertIsNone(self.current("", cwd=str(self.root)))


class RecordHookMain(Base):
    def test_main_records_the_payload_model(self):
        """Preclose fix 10: nothing tested that main() writes the record."""
        import io
        from unittest.mock import patch
        payload = {"session_id": "abc-123", "model": "claude-opus-5[1m]",
                   "hook_event_name": "SessionStart", "source": "startup"}
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch.object(sm, "SESSION_MODEL_DIR", self.records):
            record_session_model.main()
        self.assertEqual((self.records / "abc-123").read_text(encoding="utf-8"),
                         "claude-opus-5[1m]\n")
        self.assertEqual(sm.recorded_model("abc-123", self.records), "claude-opus-5[1m]")

    def test_main_never_raises_on_garbage(self):
        import io
        from unittest.mock import patch
        with patch("sys.stdin", io.StringIO("not json")):
            record_session_model.main()


class ClearAfterModelSwitch(Base):
    """harmonic-forge#1211: `/model opus` on a `--model sonnet` launch, then `/clear`."""

    PID = 10

    def setUp(self):
        super().setUp()
        self.proc = self.root / "proc"
        self.set_start("111")
        for patch in (mock.patch.object(sm, "claude_pid", return_value=self.PID),
                      mock.patch.object(sm, "launch_model", return_value="sonnet")):
            patch.start()
            self.addCleanup(patch.stop)

    def set_start(self, start):
        d = self.proc / str(self.PID)
        d.mkdir(parents=True, exist_ok=True)
        fields = ["S", "1"] + ["0"] * 17 + [start, "0"]
        (d / "stat").write_text(f"{self.PID} (claude code) " + " ".join(fields) + "\n")

    def start(self, source, session_id, transcript):
        return record_session_model.record(
            {"session_id": session_id, "source": source, "transcript_path": transcript},
            record_dir=self.records, proc_root=str(self.proc))

    def predecessor(self):
        """The pre-clear session: launched sonnet, switched to opus in-session."""
        path = self.root / "before.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in
                                (assistant("claude-sonnet-5"), ATTACHMENT_OPUS)))
        self.start("startup", "before", str(path))

    def test_first_prompt_after_clear_resolves_the_switched_model(self):
        self.predecessor()
        after = self.transcript(user("first prompt after /clear"))
        self.start("clear", "after", after)
        self.assertEqual(sm.family(self.current(after, session_id="after")), "opus")

    def test_compact_also_carries_the_model(self):
        self.predecessor()
        self.start("compact", "after", self.transcript(user("x")))
        self.assertEqual(sm.family(sm.recorded_model("after", self.records)), "opus")

    def test_startup_records_the_launch_model_as_before(self):
        self.predecessor()
        self.start("startup", "fresh", self.transcript(user("x")))
        self.assertEqual(sm.recorded_model("fresh", self.records), "sonnet")

    def test_resume_ignores_the_pointer(self):
        self.predecessor()
        self.start("resume", "resumed", self.transcript(user("x")))
        self.assertEqual(sm.recorded_model("resumed", self.records), "sonnet")

    def test_reused_pid_falls_back_to_the_launch_model(self):
        self.predecessor()
        self.set_start("999")
        self.start("clear", "after", self.transcript(user("x")))
        self.assertEqual(sm.recorded_model("after", self.records), "sonnet")

    def test_predecessor_model_ignores_a_reused_pid(self):
        """A stale pointer is never deleted, so the start-time guard alone rejects it."""
        self.predecessor()
        self.set_start("999")
        self.assertIsNone(sm.predecessor_model(self.PID, record_dir=self.records,
                                               proc_root=str(self.proc)))

    def test_missing_pointer_falls_back_to_the_launch_model(self):
        self.start("clear", "after", self.transcript(user("x")))
        self.assertEqual(sm.recorded_model("after", self.records), "sonnet")

    def test_each_start_repoints_at_its_own_transcript(self):
        self.predecessor()
        after = self.transcript(user("x"), assistant("claude-haiku-4-5"))
        self.start("clear", "after", after)
        self.assertEqual(sm.predecessor_model(self.PID, record_dir=self.records,
                                              proc_root=str(self.proc)), "claude-haiku-4-5")

    def test_second_clear_before_any_prompt_keeps_the_switched_model(self):
        """Pass 1 survivor 1: the first clear's transcript has no model entry yet."""
        self.predecessor()
        self.start("clear", "after", self.transcript(user("x")))
        second = self.root / "second.jsonl"
        second.write_text(json.dumps(user("y")) + "\n")
        self.start("clear", "after2", str(second))
        self.assertEqual(sm.family(sm.recorded_model("after2", self.records)), "opus")

    def test_pointer_failure_never_costs_the_record(self):
        """Pass 1 survivor 3: a bad by-pid entry or write failure must not skip the record."""
        (self.records / "by-pid" / "notapid").mkdir(parents=True)
        with mock.patch.object(sm, "write_pointer", side_effect=PermissionError):
            self.start("startup", "fresh", self.transcript(user("x")))
        self.assertEqual(sm.recorded_model("fresh", self.records), "sonnet")

    def test_pointer_write_leaves_no_temp_file(self):
        self.predecessor()
        self.assertEqual(sorted(p.name for p in (self.records / "by-pid").iterdir()),
                         [str(self.PID)])

    def test_a_failure_never_escapes_main(self):
        import io
        with mock.patch.object(record_session_model, "_write_record", side_effect=RuntimeError), \
             mock.patch("sys.stdin", io.StringIO(json.dumps(
                 {"session_id": "x", "source": "clear"}))):
            record_session_model.main()


class ProcHelpers(unittest.TestCase):
    def test_claude_pid_matches_argv0_basename(self):
        root = LaunchModelTests._proc(None, {30: (["python3"], 20),
                                             20: (["/home/u/.local/bin/claude", "--model", "x"], 1)})
        self.assertEqual(sm.claude_pid(root, pid=30), 20)

    def test_claude_pid_none_without_a_claude_ancestor(self):
        root = LaunchModelTests._proc(None, {30: (["python3"], 1)})
        self.assertIsNone(sm.claude_pid(root, pid=30))

    def test_process_start_reads_field_22_past_a_spaced_comm(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / "5").mkdir()
        (root / "5" / "stat").write_text("5 (a ) b) S " + " ".join(str(i) for i in range(4, 30)))
        self.assertEqual(sm.process_start(5, str(root)), "22")


class LaunchModelTests(unittest.TestCase):
    """harmonic-forge#656 follow-up: SessionStart carries no model in 2.1.270."""

    def _proc(self, tree):
        import tempfile, os as _os
        root = tempfile.mkdtemp()
        for pid, (argv, ppid) in tree.items():
            d = _os.path.join(root, str(pid))
            _os.makedirs(d)
            with open(_os.path.join(d, "cmdline"), "wb") as fh:
                fh.write(b"\0".join(a.encode() for a in argv) + b"\0")
            with open(_os.path.join(d, "status"), "w") as fh:
                fh.write(f"Name:\tx\nPPid:\t{ppid}\n")
        return root

    def test_env_wins(self):
        self.assertEqual(sm.launch_model({"ANTHROPIC_MODEL": "claude-opus-5"}, proc_root="/nonexistent", pid=1), "claude-opus-5")

    def test_ancestor_model_flag(self):
        root = self._proc({30: (["python3", "hook.py"], 20), 20: (["/bin/sh", "-c", "x"], 10),
                           10: (["claude", "-p", "--model", "opus", "hi"], 1)})
        self.assertEqual(sm.launch_model({}, proc_root=root, pid=30), "opus")

    def test_equals_form(self):
        root = self._proc({30: (["python3"], 10), 10: (["claude", "--model=fable"], 1)})
        self.assertEqual(sm.launch_model({}, proc_root=root, pid=30), "fable")

    def test_no_flag_returns_none(self):
        root = self._proc({30: (["python3"], 10), 10: (["claude", "-p", "hi"], 1)})
        self.assertIsNone(sm.launch_model({}, proc_root=root, pid=30))

    def test_current_model_prefers_launch_over_settings(self):
        import tempfile, os as _os, json as _json
        home = tempfile.mkdtemp(); _os.makedirs(_os.path.join(home, ".claude"))
        with open(_os.path.join(home, ".claude", "settings.json"), "w") as fh:
            _json.dump({"model": "sonnet"}, fh)
        with mock.patch.object(sm, "launch_model", return_value="opus"):
            from pathlib import Path as _P
            self.assertEqual(sm.current_model("", "/nonexistent", None, record_dir=_P(home), home=_P(home)), "opus")


class TailLines(unittest.TestCase):
    """harmonic-forge#2040 pass 2: `_tail_lines` is linear in the bytes it
    reads, and its output is unchanged."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def write(self, data: bytes) -> str:
        path = self.root / "t.jsonl"
        path.write_bytes(data)
        return str(path)

    def test_a_long_line_is_read_in_linear_time(self):
        path = self.write(b"A\n" + b"y" * (2 << 20) + b"\nZ\n")
        started = time.monotonic()
        lines = list(sm._tail_lines(path, chunk_size=64, max_bytes=sys.maxsize))
        elapsed = time.monotonic() - started
        self.assertEqual(lines, ["Z", "y" * (2 << 20), "A"])
        self.assertLess(elapsed, 1.0)

    @staticmethod
    def expected(data: bytes, chunk: int, max_bytes: int) -> list:
        """A forward split of the bytes the reader scans: the last
        ceil(max_bytes / chunk) chunks. When that window starts after the
        file's first byte, its first piece up to a newline may be a
        truncated line and is never returned."""
        scanned = min(len(data), -(-max_bytes // chunk) * chunk)
        start = len(data) - scanned
        if start > 0:
            newline = data.find(b"\n", start)
            data = data[newline + 1:] if newline != -1 else b""
        return [line.decode("utf-8", "replace")
                for line in reversed(data.split(b"\n")) if line.strip()]

    def test_output_matches_a_forward_split(self):
        rng = random.Random(2040)
        pieces = [b"\n", b"\n\n", b"  \n", b"\t", b" ", "é".encode(),
                  b"a", b"bc", b"{\"k\": 1}"]
        for case in range(500):
            data = b"".join(rng.choice(pieces) for _ in range(rng.randint(0, 40)))
            path = self.write(data)
            for chunk in range(1, 18):
                for max_bytes in (1, 5, 16, 50, sys.maxsize):
                    with self.subTest(case=case, chunk=chunk, max_bytes=max_bytes):
                        got = list(sm._tail_lines(path, chunk_size=chunk,
                                                  max_bytes=max_bytes))
                        self.assertEqual(got, self.expected(data, chunk, max_bytes))


if __name__ == "__main__":
    unittest.main()
