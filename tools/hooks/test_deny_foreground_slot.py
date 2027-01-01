#!/usr/bin/env python3
"""The foreground heavy-slot refusal (harmonic-forge#2140)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ["HARMONIC_FORGE_TESTING"] = "1"  # the guards it starts never write the real refusal log

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import deny_foreground_slot as hook

DENIED = {
    "mise run check": "check",
    "mise run kill-check -- --repo o/r --issue 1": "kill-check",
    "mise run l1-post -- --kind handoff": "l1-post",
    "mise run lane3-begin --issue 7": "lane3-begin",
    "cd /tmp/x && mise run check": "check",
    "(cd /tmp/x && mise run check)": "check",
    "mise run check 2>&1 | tail -5": "check",
    "LANE_X=1 timeout 600 mise run check": "check",
    "bash -c 'mise run check'": "check",
    "mise r check": "check",
    "/usr/bin/mise run check": "check",
    "mise -C /tmp/x run check": "check",
    "mise run --cd /tmp/x -q check": "check",
    "mise run lint ::: check": "check",
    "for i in 1 2; do mise run check; done": "check",
}
ALLOWED = (
    "mise run check --help", "mise run l1-post -- --help", "mise run lint", "mise run check-full",
    "mise run lint check", "mise tasks info check", "mise run --cd check lint",
    "echo mise run check", "git commit -m 'mise run check'", "mise", "mise run", "",
    "cat <<'E'\nmise run check\nE", "echo 'unbalanced",
)


class DenyForegroundSlot(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"LANE": "2"})
        env.start()
        self.addCleanup(env.stop)

    def payload(self, command: str, **tool_input) -> dict:
        return {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                "tool_input": {"command": command, **tool_input}}

    def test_a_foreground_slot_command_is_refused(self):
        for command, task in DENIED.items():
            with self.subTest(command):
                self.assertEqual(hook.denied_task(self.payload(command)), task)
                self.assertEqual(
                    hook.denied_task(self.payload(command, run_in_background=False)), task)

    def test_the_same_command_in_the_background_is_allowed(self):
        for command in DENIED:
            with self.subTest(command):
                self.assertIsNone(hook.denied_task(self.payload(command, run_in_background=True)))

    def test_other_commands_are_allowed(self):
        for command in ALLOWED:
            with self.subTest(command):
                self.assertIsNone(hook.denied_task(self.payload(command)))

    def test_a_subagent_another_tool_and_no_lane_are_allowed(self):
        payload = self.payload("mise run check")
        self.assertIsNone(hook.denied_task(payload | {"agent_id": "a1"}))
        self.assertIsNone(hook.denied_task(payload | {"tool_name": "Monitor"}))
        with mock.patch.dict(os.environ):
            del os.environ["LANE"]
            self.assertIsNone(hook.denied_task(payload))

    def test_the_script_prints_a_deny_that_names_the_background_flag(self):
        def run(text: str) -> str:
            proc = subprocess.run([sys.executable, str(HERE / "deny_foreground_slot.py")],
                                  input=text, capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return proc.stdout

        output = json.loads(run(json.dumps(self.payload("mise run check"))))["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn("run_in_background: true", output["permissionDecisionReason"])
        self.assertEqual(run(json.dumps(self.payload("mise run lint"))), "")
        self.assertEqual(run("not json"), "")


if __name__ == "__main__":
    unittest.main()
