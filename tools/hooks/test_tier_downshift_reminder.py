"""harmonic-forge#1777 preclose pass 1, S4: tier_downshift_reminder is an
exit-0 no-op for any stdin, kept so an older checkout's hook set still
validates against the deployed forge root. S2: no doc line still describes
its `/model sonnet` suggestion as live."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "tier_downshift_reminder.py"
ROOT = HOOK.parent.parent.parent


def run_hook(stdin: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True,
                          text=True, timeout=30, check=False)


class NoOp(unittest.TestCase):
    def test_any_stdin_exits_zero_with_empty_stdout(self):
        bodies = {
            "empty": "",
            "invalid json": "{not json",
            "stop payload": json.dumps({"hook_event_name": "Stop", "session_id": "s",
                                        "transcript_path": "/nonexistent-1777/t.jsonl"}),
            "stop payload, active": json.dumps({"hook_event_name": "Stop", "stop_hook_active": True}),
            "non-stop payload": json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}}),
        }
        for label, stdin in bodies.items():
            with self.subTest(label):
                proc = run_hook(stdin)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout, "")


class NoDocCallsTheDownshiftLive(unittest.TestCase):
    def test_the_readme_names_no_model_sonnet_suggestion(self):
        # harmonic-forge#1950: README's hand-kept hook table became a link to the
        # generated docs/reference/hooks.md, so the hook's row lives there now.
        # Neither page may describe the retired suggestion as live.
        hooks = (ROOT / "docs" / "reference" / "hooks.md").read_text(encoding="utf-8")
        self.assertTrue(any("`tier_model_trigger_check.py`" in line
                            for line in hooks.splitlines()), "hooks.md lost the hook's row")
        for page in ("README.md", "docs/reference/hooks.md"):
            with self.subTest(page=page):
                self.assertNotIn("/model sonnet", (ROOT / page).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
