"""harmonic-forge#1777 AC3: remind_gate_readiness_sweep is an exit-0 no-op for any stdin."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "remind_gate_readiness_sweep.py"

SPEC_REVIEW = "Lane 1 test spec review"


def run_hook(stdin: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True,
                          text=True, timeout=30, check=False)


class AC3NoOp(unittest.TestCase):
    def test_any_stdin_exits_zero_with_empty_stdout(self):
        tmp = Path(self.id().replace(".", "_"))  # never created: the hook must not read it
        bodies = {
            "empty": "",
            "invalid json": "{not json",
            "non-bash payload": json.dumps({"tool_name": "Read", "tool_input": {}}),
            "unrelated bash": json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}}),
            "lane-comment, unknown ~user": json.dumps({"tool_name": "Bash", "tool_input": {
                "command": "mise run lane-comment -- --file ~nosuchuser-1777/x"}}),
            "lane-comment, missing file": json.dumps({"tool_name": "Bash", "tool_input": {
                "command": f"mise run lane-comment -- --file {tmp}"}}),
        }
        for label, stdin in bodies.items():
            with self.subTest(label):
                proc = run_hook(stdin)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout, "")

    def test_a_spec_review_comment_prints_nothing(self):
        """The one path that used to print the reminder now prints nothing too."""
        import tempfile  # noqa: PLC0415
        with tempfile.TemporaryDirectory() as tmp:
            body = Path(tmp) / "c.md"
            body.write_text(f"## {SPEC_REVIEW}\n", encoding="utf-8")
            proc = run_hook(json.dumps({"tool_name": "Bash", "tool_input": {
                "command": f"mise run lane-comment -- --file {body}"}}))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")


if __name__ == "__main__":
    unittest.main()
