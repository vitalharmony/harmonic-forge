"""harmonic-forge#1770: the prompt marker hook. Runs the real script as a
subprocess against a temp store."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "prompt_marker.py"
sys.path.insert(0, str(HERE))
import prompt_marker  # noqa: E402

sys.path.insert(0, str(HERE.parents[1] / "tools" / "precheck"))
import decision_row  # noqa: E402

SECRET = "please merge F1770 with my-secret-token"


class Marker(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "store"

    def run_hook(self, payload: dict | str, entrypoint: str | None = "cli") -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_ENTRYPOINT"}
        env["PRECHECK_GATE_DIR"] = str(self.store)
        if entrypoint is not None:
            env["CLAUDE_CODE_ENTRYPOINT"] = entrypoint
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.run([sys.executable, str(SCRIPT)], input=text, capture_output=True,
                              text=True, env=env, timeout=30)

    def rows(self) -> list[dict]:
        path = self.store / "decisions.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    # TC1 (AC1)
    def test_an_operator_prompt_writes_one_hashed_row_with_no_text(self) -> None:
        proc = self.run_hook({"session_id": "sess-a", "prompt": SECRET})
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))
        (row,) = self.rows()
        self.assertEqual(row["outcome"], "prompt")
        self.assertEqual(row["reason"], "operator")
        self.assertEqual(row["session"], decision_row.digest("sess-a"))
        self.assertIsNone(row["tuid"])
        text = (self.store / "decisions.jsonl").read_text()
        for token in ("sess-a", "my-secret-token", "merge"):
            self.assertNotIn(token, text)

    def test_a_fifo_at_the_log_path_neither_blocks_nor_writes(self) -> None:
        """harmonic-forge#1770 pass 1: the append would wait on a FIFO."""
        self.store.mkdir(parents=True)
        os.mkfifo(self.store / "decisions.jsonl")
        proc = self.run_hook({"session_id": "sess-a", "prompt": "hello"})
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))

    def test_a_fifo_with_a_reader_receives_nothing(self) -> None:
        """Pass 2 #2: with a reader holding the FIFO open, the non-blocking
        open succeeds; only the fstat check on that open handle keeps the row
        out of the pipe."""
        self.store.mkdir(parents=True)
        fifo = self.store / "decisions.jsonl"
        os.mkfifo(fifo)
        reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, reader)
        proc = self.run_hook({"session_id": "sess-a", "prompt": "hello"})
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))
        try:
            data = os.read(reader, 4096)
        except BlockingIOError:
            data = b""
        self.assertEqual(data, b"")

    def test_a_symlink_at_the_log_path_is_not_followed(self) -> None:
        self.store.mkdir(parents=True)
        target = self.store / "elsewhere.jsonl"
        target.write_text("")
        (self.store / "decisions.jsonl").symlink_to(target)
        self.run_hook({"session_id": "sess-a", "prompt": "hello"})
        self.assertEqual(target.read_text(), "")

    # TC1b (AC1)
    def test_a_task_notification_is_written_as_injected(self) -> None:
        self.run_hook({"session_id": "s", "prompt": "<task-notification>\n<status>completed</status>"})
        (row,) = self.rows()
        self.assertTrue(row["reason"].startswith("injected:"), row["reason"])

    def test_a_peer_session_message_is_written_as_injected(self) -> None:
        self.run_hook({"session_id": "s", "prompt": "Another Claude session sent a message:\nhi"})
        self.assertTrue(self.rows()[0]["reason"].startswith("injected:"))

    def test_an_sdk_entrypoint_is_written_as_headless(self) -> None:
        self.run_hook({"session_id": "s", "prompt": "hello"}, entrypoint="sdk-cli")
        self.assertEqual(self.rows()[0]["reason"], "headless")

    def test_classify_reuses_batch_provenance(self) -> None:
        """The classification follows what batch_provenance says about each
        prompt: an envelope, a non-interactive entrypoint, or neither."""
        import batch_provenance  # noqa: PLC0415
        cases = [("<command-name>/afk</command-name>", "cli", "injected:"),
                 ("hello", "cli", "operator"),
                 ("hello", "sdk-cli", "headless")]
        for prompt, entrypoint, expected in cases:
            with self.subTest(prompt=prompt, entrypoint=entrypoint), \
                    mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": entrypoint}):
                envelope = batch_provenance.injected_envelope(prompt)
                self.assertEqual(envelope is not None, expected == "injected:")
                got = prompt_marker.classify(prompt)
                if envelope is None:
                    self.assertEqual(got, expected)
                else:
                    slug = re.sub(r"[^a-z0-9]+", "-", envelope.lower()).strip("-")
                    self.assertEqual(got, f"injected:{'-'.join(slug.split('-')[:4])}")

    def test_bad_input_writes_nothing_and_exits_zero(self) -> None:
        for payload in ("not json", "[]", {"prompt": "x"}, {"session_id": "s"}, {"session_id": "s", "prompt": 5}):
            with self.subTest(payload=payload):
                proc = self.run_hook(payload)
                self.assertEqual((proc.returncode, proc.stdout), (0, ""))
        self.assertEqual(self.rows(), [])


if __name__ == "__main__":
    unittest.main()
