#!/usr/bin/env python3
"""require_probed_operator_commands: the final text comes from the Stop payload,
a re-stop still refuses a repeated BATCH key, and an unexpected error is logged
(harmonic-forge#1983)."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import require_probed_operator_commands as hook  # noqa: E402

DOUBLED = "Grant it with `BATCH F1 IMC F1` when ready."
FENCE = "````"


def write_transcript(folder: Path, *texts: str) -> str:
    """One user turn, then one assistant text record per `texts` entry."""
    entries = [{"type": "user", "message": {"content": "go"}}]
    entries += [{"type": "assistant", "message": {"content": [{"type": "text", "text": t}]}}
                for t in texts]
    path = folder / "t.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
    return str(path)


class FinalText(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_a_lagging_transcript_reads_the_payload_text(self) -> None:
        # The file holds only an earlier text; the payload carries the final one.
        path = write_transcript(self.tmp, "Working on it.")
        verdict, reason = hook.decide({"transcript_path": path,
                                       "last_assistant_message": DOUBLED})
        self.assertEqual(verdict, "block")
        self.assertIn("harmonic-forge#1904", reason)

    def test_no_transcript_path_still_reads_the_payload_text(self) -> None:
        verdict, reason = hook.decide({"last_assistant_message": DOUBLED})
        self.assertEqual(verdict, "block")
        self.assertIn("BATCH IMC F1", reason)

    def test_no_transcript_path_never_claims_a_missing_probe(self) -> None:
        text = ("## YOUR NEXT ACTIONS\n" + FENCE + "operator-commands\nls\n" + FENCE + "\n")
        self.assertEqual(hook.decide({"last_assistant_message": text}), ("allow", ""))

    def test_a_missing_transcript_file_never_claims_a_missing_probe(self) -> None:
        text = ("## YOUR NEXT ACTIONS\n" + FENCE + "operator-commands\nls\n" + FENCE + "\n")
        missing = str(self.tmp / "not-written-yet.jsonl")
        self.assertEqual(hook.decide({"transcript_path": missing,
                                      "last_assistant_message": text}), ("allow", ""))

    def test_an_equal_last_record_is_not_appended_twice(self) -> None:
        path = write_transcript(self.tmp, "first", DOUBLED)
        texts = hook.turn_texts_with_final({"transcript_path": path,
                                            "last_assistant_message": DOUBLED})
        self.assertEqual(texts, ["first", DOUBLED])

    def test_no_payload_text_keeps_the_transcript_reading(self) -> None:
        path = write_transcript(self.tmp, DOUBLED)
        self.assertEqual(hook.turn_texts_with_final({"transcript_path": path}), [DOUBLED])
        self.assertEqual(hook.decide({"transcript_path": path})[0], "block")

    def test_the_reason_says_not_to_quote_the_doubled_form(self) -> None:
        self.assertIn("never quote the doubled form back", hook._repeats_reason(["x"]))


class ReStop(unittest.TestCase):
    def run_main(self, payload: dict) -> str:
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                mock.patch.object(sys, "stdout", out):
            hook.main()
        return out.getvalue()

    def test_a_restop_refuses_a_doubled_key(self) -> None:
        out = self.run_main({"stop_hook_active": True, "last_assistant_message": DOUBLED})
        self.assertEqual(json.loads(out)["decision"], "block")

    def test_a_restop_with_a_clean_text_allows(self) -> None:
        out = self.run_main({"stop_hook_active": True,
                             "last_assistant_message": "Use `BATCH IMC F1`."})
        self.assertEqual(out, "")

    def test_a_restop_after_a_correction_allows(self) -> None:
        # The refused text and the Stop feedback (isMeta, no new turn) stay in
        # the turn; only the corrected final text decides the re-stop.
        with tempfile.TemporaryDirectory() as folder:
            doubled = ("````operator-directive\nBATCH F1 IMC F1\n````\n")
            entries = [
                {"type": "user", "message": {"content": "go"}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": doubled}]}},
                {"type": "user", "isMeta": True,
                 "message": {"content": "Stop hook feedback: repeated key"}},
            ]
            fixed = "Use `BATCH IMC F1`."
            entries.append({"type": "assistant",
                            "message": {"content": [{"type": "text", "text": fixed}]}})
            path = Path(folder) / "t.jsonl"
            path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
            self.assertEqual(len(hook.turn_texts(str(path))), 2)  # the turn holds both
            out = self.run_main({"stop_hook_active": True, "transcript_path": str(path),
                                 "last_assistant_message": fixed})
        self.assertEqual(out, "")

    def test_a_restop_runs_only_the_repeat_check(self) -> None:
        # An unprobed commands block alone would block a first stop (#1151); a
        # re-stop never re-runs that check.
        text = ("## YOUR NEXT ACTIONS\n" + FENCE + "operator-commands\nls\n" + FENCE + "\n")
        with mock.patch.object(hook, "decide", return_value=("block", "probe")) as full:
            out = self.run_main({"stop_hook_active": True, "last_assistant_message": text})
        full.assert_not_called()
        self.assertEqual(out, "")


class ErrorLog(unittest.TestCase):
    def test_an_unexpected_error_is_logged_and_allows(self) -> None:
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.dict(os.environ, {"HOOK_ERROR_LOG_DIR": folder}), \
                mock.patch.object(hook, "decide", side_effect=ValueError("boom")), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"session_id": "s1"}))), \
                mock.patch.object(sys, "stdout", io.StringIO()) as out:
            self.assertEqual(hook.main(), 0)
            log = (Path(folder) / "require_probed_operator_commands.log").read_text()
        self.assertEqual(out.getvalue(), "")
        self.assertIn("ValueError: boom", log)
        self.assertIn("session s1", log)

    def test_a_failing_log_never_raises(self) -> None:
        with mock.patch.dict(os.environ, {"HOOK_ERROR_LOG_DIR": "/proc/nonexistent/x"}):
            hook._log_error(ValueError("boom"), None)


if __name__ == "__main__":
    unittest.main()
