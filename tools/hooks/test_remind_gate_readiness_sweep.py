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
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            body = Path(tmp) / "c.md"
            body.write_text(f"## {SPEC_REVIEW}\n", encoding="utf-8")
            proc = run_hook(json.dumps({"tool_name": "Bash", "tool_input": {
                "command": f"mise run lane-comment -- --file {body}"}}))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")


class NoRuleClaimsTheNoOp(unittest.TestCase):
    """harmonic-forge#1777 preclose pass 1, S1: a no-op enforces nothing, so no
    registry rule may claim it as its hook. R-0125 reads as prose-enforced."""

    def test_no_registry_rule_binds_the_no_op(self):
        import tomllib
        registry = HOOK.parent.parent / "rules" / "registry.toml"
        with registry.open("rb") as handle:
            rules = tomllib.load(handle)["rule"]
        binders = [rule["id"] for rule in rules
                   for hook in rule.get("hooks") or []
                   if Path(hook["script"] if isinstance(hook, dict) else hook).name == HOOK.name]
        self.assertEqual(binders, [])
        r0125 = next(rule for rule in rules if rule["id"] == "R-0125")
        self.assertEqual(r0125.get("hooks"), [])


class NoDocCallsTheSweepReminderLive(unittest.TestCase):
    """harmonic-forge#1777 preclose pass 1, S2: no doc line still describes
    the retired sweep reminder as acting."""

    def test_the_ae_guard_docstring_names_it_retired(self):
        import ast
        source = (HOOK.parent / "deny_lane3_ae_self_post.py").read_text(encoding="utf-8")
        doc = " ".join(ast.get_docstring(ast.parse(source)).split())
        self.assertNotIn("itself instructs", doc)
        self.assertNotIn("remind_gate_readiness_sweep.py`'s", doc)

    def test_the_adr_capability_row_names_it_retired(self):
        adr = (HOOK.parent.parent.parent / "docs" / "decisions"
               / "ADR-007-multi-agent-adapter-contract-and-capability-tiers.md").read_text(encoding="utf-8")
        row = next(line for line in adr.splitlines()
                   if line.startswith(f"| `{HOOK.name}`"))
        self.assertIn("no-op", row)
        self.assertNotIn("not yet designed", row)


if __name__ == "__main__":
    unittest.main()
