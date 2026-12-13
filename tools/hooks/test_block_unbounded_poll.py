"""harmonic-forge#1292 preclose pass 1 S1/S2: block_unbounded_poll is an exit-0 no-op for any stdin.

HRSE2's project settings and sessions launched with the previous lane hook set
call it as a bare `python3`, so deleting it would refuse every Bash call there.
Its check moved to tools/precheck/lint.py rule 2 (tools/precheck/test_lint.py).
Precedent: test_remind_gate_readiness_sweep.py (harmonic-forge#1777).
"""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "block_unbounded_poll.py"


def run_hook(stdin: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True,
                          text=True, timeout=30, check=False)


class NoOp(unittest.TestCase):
    def test_any_stdin_exits_zero_with_empty_output(self):
        bodies = {
            "empty": "",
            "invalid json": "{not json",
            "non-bash payload": json.dumps({"tool_name": "Read", "tool_input": {}}),
            "unrelated bash": json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}}),
            "the poll it used to deny": json.dumps({"tool_name": "Bash", "tool_input": {
                "command": 'until grep -q "^exit=" out.log; do sleep 10; done'}}),
        }
        for label, stdin in bodies.items():
            with self.subTest(label):
                proc = run_hook(stdin)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout, "")


class NoRuleClaimsTheNoOp(unittest.TestCase):
    """A no-op enforces nothing, so no registry rule may claim it as its hook."""

    def test_no_registry_rule_binds_the_no_op(self):
        import tomllib
        registry = HOOK.parent.parent / "rules" / "registry.toml"
        with registry.open("rb") as handle:
            rules = tomllib.load(handle)["rule"]
        binders = [rule["id"] for rule in rules
                   for hook in rule.get("hooks") or []
                   if Path(hook["script"] if isinstance(hook, dict) else hook).name == HOOK.name]
        self.assertEqual(binders, [])


if __name__ == "__main__":
    unittest.main()
