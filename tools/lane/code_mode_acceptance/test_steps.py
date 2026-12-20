"""Tests for the run-5 harness fixes (harmonic-forge#1644): the input-line
clear, the per-row prompt record, `/exit`, the `/model` picker's session-only
switch and the `~/.claude/settings.json` hash guard. tmux and the transcript
are mocked; nothing here starts a session."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import builders  # noqa: E402
import model_picker  # noqa: E402
import screen  # noqa: E402
import steps  # noqa: E402

RULE = "─" * 60
EMPTY = f"some output\n{RULE}\n❯ \n{RULE}\n  ? for shortcuts\n"
HELD = f"{RULE}\n❯ [f1644-row:trigger_check] Summarize F2001 in one line.\n{RULE}\n"
PICKER = ("/model\n Select model\n Switch between Claude models.\n"
          "   1. Default (recommended)\n ❯ 2. Haiku 5.5      Fastest\n"
          "   3. Sonnet 5.5     Everyday tasks\n   4. Opus 5.5       Hardest work\n"
          " Enter to set as default · s to use this session only · Esc to exit\n")
SWITCHED = f"❯ /model\n  ⎿  Set model to Sonnet 5.5 for this session\n{RULE}\n❯ \n{RULE}\n"
#: Run 6's screen after `s`: Code Mode 2.1.353 asks before a mid-conversation switch.
CONFIRM = (f"{RULE}\n  Switch model?\n  Your next response will be slower and use more tokens\n"
           "  This conversation is cached for the current model. Switching to Sonnet 5.5 means "
           "the full history gets re-read.\n  ❯ 1. Yes, switch to Sonnet 5.5\n    2. No, go back\n"
           "  enter to confirm · esc to cancel\n")


def user(text: str) -> dict:
    return {"type": "user", "message": {"role": "user", "content": text}}


class Harness(unittest.TestCase):
    """Records every tmux argv and serves `capture_pane` from `self.screens`."""

    def setUp(self) -> None:
        self.calls: list[list[str]] = []
        self.screens: list[str] = [EMPTY]
        self.logged: list[tuple] = []
        self.session = builders.Session("code", "main", [])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.transcript = Path(tmp.name) / "t.jsonl"

        def run(argv: list[str], **_: object) -> subprocess.CompletedProcess:
            self.calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        def capture(_name: str) -> str:
            return self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]

        for patch in (unittest.mock.patch.object(screen.proc, "run", run),
                      unittest.mock.patch.object(screen, "capture_pane", capture),
                      unittest.mock.patch.object(screen, "wait_idle", lambda *a, **k: True),
                      unittest.mock.patch.object(steps.time, "sleep", lambda _s: None),
                      unittest.mock.patch.object(model_picker.time, "sleep", lambda _s: None),
                      unittest.mock.patch.object(steps, "RECORD_WAIT", 0),
                      unittest.mock.patch.object(steps, "EXIT_WAIT", 0)):
            patch.start()
            self.addCleanup(patch.stop)

    def log(self, *args: object) -> None:
        self.logged.append(args)

    def keys(self) -> list[str]:
        return [argv[-1] for argv in self.calls if "send-keys" in argv]

    def write(self, *records: dict) -> None:
        self.transcript.write_text("".join(json.dumps(r) + "\n" for r in records))


class InputLine(Harness):
    def test_input_text(self) -> None:
        self.assertEqual(steps.input_text(EMPTY), "")
        self.assertEqual(steps.input_text("❯ \n? for shortcuts"), "")
        self.assertEqual(steps.input_text(f"{RULE}\n❯ Try \"fix lint\"\n{RULE}"), "")
        self.assertIn("trigger_check", steps.input_text(HELD))
        self.assertIsNone(steps.input_text("no box here"))

    def test_a_held_input_line_raises_naming_the_row(self) -> None:
        self.screens = [HELD]
        with self.assertRaisesRegex(builders.Blocked, "row raw_post"):
            steps.send_step(self.session, {"id": "raw_post"}, {"kind": "prompt", "text": "x"},
                            self.log, self.transcript)
        self.assertEqual(self.keys(), ["C-u"])  # nothing typed onto the held text

    def test_input_is_cleared_before_the_prompt_is_typed(self) -> None:
        self.write(user("[f1644-row:raw_post] go"))
        steps.send_step(self.session, {"id": "raw_post"},
                        {"kind": "prompt", "text": "[f1644-row:raw_post] go"}, self.log,
                        self.transcript)
        self.assertEqual(self.keys(), ["C-u", "[f1644-row:raw_post] go", "Enter"])


class PromptRecord(Harness):
    STEP = {"kind": "prompt", "text": "[f1644-row:raw_post] go"}

    def test_a_missing_marker_raises_naming_the_row(self) -> None:
        self.write(user("[f1644-row:trigger_check] Summarize F2001."))
        with self.assertRaisesRegex(builders.Blocked, "row raw_post"):
            steps.send_step(self.session, {"id": "raw_post"}, self.STEP, self.log, self.transcript)

    def test_a_prompt_typed_onto_held_text_raises(self) -> None:
        self.write(user("[f1644-row:trigger_check] Summarize.[f1644-row:raw_post] go"))
        with self.assertRaises(builders.Blocked):
            steps.require_prompt_record(self.transcript, "raw_post")

    def test_client_tags_and_tool_results_are_not_prompt_records(self) -> None:
        self.write(user("[f1644-row:raw_post] go"), user("<command-name>/model</command-name>"),
                   {"type": "user", "message": {"content": [{"type": "tool_result"}]}},
                   {"type": "user", "isMeta": True, "message": {"content": "meta"}})
        steps.require_prompt_record(self.transcript, "raw_post")

    def test_a_blocked_prompt_is_its_own_rows_record(self) -> None:
        blocked = {"type": "system", "promptSubmitEnding": {"ending": {"kind": "blocked_by_hook"}},
                   "content": "UserPromptSubmit operation blocked by hook:\nreason\n\n"
                              "Original prompt: [f1644-row:trigger_check] Summarize F2001."}
        self.write(user("[f1644-row:operator_commands] x"), blocked)
        steps.require_prompt_record(self.transcript, "trigger_check")
        with self.assertRaises(builders.Blocked):
            steps.require_prompt_record(self.transcript, "raw_post")


class Exit(Harness):
    def test_alive_after_exit_raises(self) -> None:
        with unittest.mock.patch.object(steps.proc, "session_pids", lambda _ids: {4242}):
            with self.assertRaisesRegex(builders.Blocked, "still alive"):
                steps.exit_session(self.session)
        self.assertEqual(self.keys(), ["C-u", "/exit", "Enter"])

    def test_gone_after_exit_returns(self) -> None:
        with unittest.mock.patch.object(steps.proc, "session_pids", lambda _ids: set()):
            steps.exit_session(self.session)


class ModelSwitch(Harness):
    STEP = {"kind": "model", "model": "claude-sonnet-5-5"}

    def test_display_name(self) -> None:
        self.assertEqual(model_picker.display_name("claude-sonnet-5-5"), "Sonnet 5.5")
        self.assertEqual(model_picker.display_name("claude-haiku-5-5"), "Haiku 5.5")
        self.assertEqual(model_picker.display_name("claude-opus-4-1-20250805"), "Opus 4.1")
        with self.assertRaises(builders.Blocked):
            model_picker.display_name("sonnet")

    def test_picker_keys_end_with_s(self) -> None:
        self.assertEqual(model_picker.picker_keys(PICKER, "Sonnet 5.5"), ["Down", "s"])
        self.assertEqual(model_picker.picker_keys(PICKER, "Haiku 5.5"), ["s"])
        self.assertEqual(model_picker.picker_keys(PICKER, "Fable 9.9"), [])

    def test_switch_sends_bare_model_then_s_and_logs_the_picker(self) -> None:
        self.screens = [EMPTY, PICKER, SWITCHED]
        result = steps.send_step(self.session, {"id": "background"}, self.STEP, self.log,
                                 self.transcript)
        self.assertEqual(result, "switched")
        self.assertEqual(self.keys(), ["C-u", "/model", "Enter", "Down", "s"])
        self.assertEqual([entry[2] for entry in self.logged], ["model_picker", "model_switched"])
        self.assertIn("Select model", self.logged[0][4])

    def test_the_switch_confirmation_is_answered_yes_and_logged(self) -> None:
        """Run 6: the "Switch model?" dialog names the target, so it must never
        read as the switch itself; the driver answers Enter and waits on."""
        self.screens = [EMPTY, PICKER, CONFIRM, SWITCHED]
        result = steps.send_step(self.session, {"id": "background"}, self.STEP, self.log,
                                 self.transcript)
        self.assertEqual(result, "switched")
        self.assertEqual(self.keys(), ["C-u", "/model", "Enter", "Down", "s", "Enter"])
        self.assertEqual([entry[2] for entry in self.logged],
                         ["model_picker", "model_switch_confirm", "model_switched"])

    def test_a_confirmation_left_open_is_not_a_switch(self) -> None:
        self.screens = [EMPTY, PICKER, CONFIRM]
        with unittest.mock.patch.object(model_picker, "SWITCH_WAIT", 0), \
                self.assertRaisesRegex(builders.Blocked, "never reported"):
            steps.send_step(self.session, {"id": "background"}, self.STEP, self.log,
                            self.transcript)

    def test_no_picker_or_no_session_only_option_raises(self) -> None:
        for shown in ("❯ /model\n  ⎿  Set model to Sonnet 5.5", PICKER.replace("s to use", "x")):
            self.screens = [EMPTY, shown]
            with unittest.mock.patch.object(model_picker, "PICKER_WAIT", 0), \
                    self.assertRaisesRegex(builders.Blocked, "session-only"):
                steps.send_step(self.session, {"id": "background"}, self.STEP, self.log,
                                self.transcript)

    def test_an_unconfirmed_switch_raises(self) -> None:
        self.screens = [EMPTY, PICKER, f"❯ /model\n{RULE}\n❯ \n{RULE}\n"]
        with unittest.mock.patch.object(model_picker, "SWITCH_WAIT", 0), \
                self.assertRaisesRegex(builders.Blocked, "never reported"):
            steps.send_step(self.session, {"id": "background"}, self.STEP, self.log,
                            self.transcript)

    def test_typing_model_with_a_name_is_refused(self) -> None:
        with self.assertRaisesRegex(builders.Blocked, "global default"):
            steps.send_step(self.session, {"id": "background"},
                            {"kind": "slash", "text": "/model claude-sonnet-5-5"}, self.log,
                            self.transcript)
        self.assertNotIn("/model claude-sonnet-5-5", self.keys())


class SettingsHash(unittest.TestCase):
    def test_a_changed_settings_file_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text('{"model": "opus"}')
            guard = steps.SettingsGuard(path)
            guard.check()
            path.write_text('{"model": "claude-sonnet-5-5"}')
            with self.assertRaisesRegex(builders.Blocked, "changed during the run"):
                guard.check()


if __name__ == "__main__":
    unittest.main()
