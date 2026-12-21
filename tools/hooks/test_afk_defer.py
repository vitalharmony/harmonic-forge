"""harmonic-forge#1338: afk_defer turns batch_auth's `ask` into deny plus queue."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import afk_defer
import afk_toggle


def _bash(command, cwd):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
            "session_id": "s-1", "cwd": str(cwd)}


class DeferCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home), "LANE": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def on(self):
        afk_toggle.toggle({"prompt": "/afk on", "cwd": str(self.home)}, "cli")

    def lines(self):
        path = afk_toggle.queue_path()
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

    def test_close_denied_and_queued_when_on(self):
        self.on()
        # The handoff's case set names `gh -R o/r issue close 5`; batch_auth.decide()
        # at 8372c04 returns None for that form (`-R` before the subcommand), so it
        # is not covered here -- reported to Lane 1, not patched in batch_auth.
        cases = ["gh issue close 5", "gh issue close 5 -R o/r", "GH_REPO=x gh issue close 5",
                 "gh api -X PATCH repos/o/r/issues/5 -f state=closed"]
        for command in cases:
            self.assertEqual(afk_defer.defer(_bash(command, self.home)), afk_defer.DENY_MESSAGE, command)
        queued = self.lines()
        self.assertEqual([e["command"] for e in queued], cases)
        for entry in queued:
            self.assertEqual(entry["session"], "s-1")
            self.assertEqual(entry["lane"], "1")
            self.assertEqual(entry["cwd"], str(self.home))
            self.assertTrue(entry["ts"] and entry["workspace"] and entry["reason_head"])

    def test_inert_when_off(self):
        self.assertIsNone(afk_defer.defer(_bash("gh issue close 5", self.home)))
        self.assertEqual(self.lines(), [])

    def test_allowed_gh_command_passes(self):
        self.on()
        for command in ("gh issue view 5", "ls -la", "git status"):
            self.assertIsNone(afk_defer.defer(_bash(command, self.home)), command)
        self.assertEqual(self.lines(), [])

    def test_off_between_check_and_append_allows(self):
        self.on()
        real = afk_toggle.append_queue

        def off_first(entry):
            afk_toggle.toggle({"prompt": "/afk off", "cwd": str(self.home)}, "cli")
            return real(entry)

        with mock.patch.object(afk_toggle, "append_queue", off_first):
            self.assertIsNone(afk_defer.defer(_bash("gh issue close 5", self.home)))
        self.assertEqual(self.lines(), [])

    def test_parse_failure_ask_stays_with_batch_auth(self):
        self.on()
        self.assertIsNone(afk_defer.defer(_bash("echo $'it\\'s ok'", self.home)))
        self.assertEqual(afk_defer.defer(_bash("gh issue close 5 -R o/r", self.home)),
                         afk_defer.DENY_MESSAGE)
        self.assertEqual([e["command"] for e in self.lines()], ["gh issue close 5 -R o/r"])

    def test_deny_text_says_whole_command_not_run(self):
        self.assertEqual(afk_defer.DENY_MESSAGE,
                         "afk: not run; the whole command is queued for the operator's return "
                         "(batch_auth would ask); continue with other work.")



# harmonic-forge#2016: a site's parse-failure ask through `ask_or_defer`.
_P = 'gh issue close 5 -R o/r; echo "unterminated'
_GATE = "block_missing_preclose_inspection"
_HOOKS = Path(__file__).resolve().parent


class UnreadableAskCase(unittest.TestCase):
    REASON = "the site's own reason"

    setUp = DeferCase.setUp
    on = DeferCase.on
    lines = DeferCase.lines

    def call(self, command=_P):
        return afk_defer.ask_or_defer(_bash(command, self.home), _GATE, self.REASON)

    def decision(self, out):
        return (out.get("hookSpecificOutput") or {}).get("permissionDecision")

    def off(self):
        return afk_toggle.toggle({"prompt": "/afk off", "cwd": str(self.home)}, "cli")

    def registered_preclose(self, command):
        env = {k: v for k, v in os.environ.items() if k not in ("LANE", "GH_CONFIG_DIR")}
        proc = subprocess.run([sys.executable, str(_HOOKS / "block_missing_preclose_inspection.py")],
                              input=json.dumps(_bash(command, self.home)), env=env,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout or "{}")

    def test_unreadable_ask_deferred_when_on(self):
        self.on()
        out = self.call()
        self.assertEqual(self.decision(out), "deny")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertEqual(reason, afk_defer.UNREADABLE_DENY.format(gate=_GATE))
        self.assertIn(_GATE, reason)
        [entry] = self.lines()
        self.assertEqual(entry["gate"], _GATE)
        self.assertEqual(entry["command"], _P)
        # The other keys are exactly `defer`'s.
        afk_defer.defer(_bash("gh issue close 5 -R o/r", self.home))
        batch = self.lines()[1]
        self.assertEqual(set(entry) - {"gate"}, set(batch))
        self.assertEqual((entry["session"], entry["lane"], entry["cwd"], entry["workspace"]),
                         (batch["session"], batch["lane"], batch["cwd"], batch["workspace"]))
        self.assertEqual(entry["reason_head"], self.REASON)

    def test_ask_when_off(self):
        out = self.call()
        self.assertEqual(self.decision(out), "ask")
        self.assertEqual(out["hookSpecificOutput"]["permissionDecisionReason"], self.REASON)
        self.assertEqual(self.lines(), [])

    def test_queue_failure_keeps_ask(self):
        self.on()
        for patched in (mock.patch.object(afk_toggle, "append_queue", return_value=False),
                        mock.patch.object(afk_toggle, "append_queue", side_effect=OSError("disk"))):
            with self.subTest(patched=patched), patched:
                out = self.call()
                self.assertEqual(self.decision(out), "ask")
                self.assertEqual(out["hookSpecificOutput"]["permissionDecisionReason"], self.REASON)
        self.assertEqual(self.lines(), [])

    def test_rerun_asks_fresh(self):
        self.on()
        self.assertEqual(self.decision(self.call()), "deny")
        self.off()
        self.assertTrue(list(afk_toggle.state_dir().glob("drained-*.jsonl")))
        self.assertEqual(self.decision(self.call()), "ask")
        self.assertEqual(self.decision(self.registered_preclose(_P)), "ask")

    def test_complete_command_archived(self):
        command = _P + "x" * (afk_toggle.LINE_LIMIT + 100)
        self.on()
        self.assertEqual(self.decision(self.call(command)), "deny")
        message = self.off()
        [archive] = afk_toggle.state_dir().glob("drained-*.jsonl")
        [entry] = [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(entry["command"], command)
        self.assertIn(json.dumps(command), message)


if __name__ == "__main__":
    unittest.main()
