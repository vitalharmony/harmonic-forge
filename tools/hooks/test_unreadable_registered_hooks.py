#!/usr/bin/env python3
"""harmonic-forge#2016 AC2: the four close and irreversible-op hooks, run as
`.claude/settings.json` registers them, on a command `shlex` cannot read.

Each hook asks on unreadable text that names its trigger (gh as a command word
for the three gh sites, amendment 2) and gives no decision on
`echo "unterminated` (AC2's literal input, which names none). Under
afk each deny is paired with one queue line owned by that hook. The registered
`batch_gate.py` is the positive control: the harness reads a decision.
"""
from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]

P = 'gh issue close 5 -R o/r; echo "unterminated'
M = 'gh pr merge 7 -R o/r --squash; echo "x'
#: A `bash -c` payload shlex cannot read; recorded by no hook corpus here.
N = "bash -c 'gh issue close 5 -R o/r; echo \"x'"
G = 'git clean -fdx; echo "unterminated'
E = 'echo "unterminated'

#: Each site's hook name and its trigger-bearing input.
SITES = {
    "block_irreversible_ops": G,
    "block_data_migration_close": P,
    "block_missing_preclose_inspection": P,
    "block_undetermined_phase_close": P,
}
_PRECEDENCE = ("deny", "defer", "ask", "allow")
#: Every gh site searches with the one shared gh_argv_adapters constant
#: (amendment 2, operator Q60).
TRIGGERS = {
    "block_missing_preclose_inspection": "UNREADABLE_GH_TRIGGER",
    "block_undetermined_phase_close": "UNREADABLE_GH_TRIGGER",
    "block_data_migration_close": "UNREADABLE_GH_TRIGGER",
}


def _registered(name: str) -> str:
    """The hook's registered PreToolUse Bash command, pointed at this checkout."""
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    for group in settings["hooks"]["PreToolUse"]:
        if group.get("matcher") != "Bash":
            continue
        for hook in group["hooks"]:
            command = hook.get("command", "")
            if f"/tools/hooks/{name}.py" in command:
                return command.replace("${HOME}/harmonic-forge", str(ROOT))
    raise AssertionError(f"{name} is not registered on PreToolUse Bash")


def _order() -> list[str]:
    """The four sites in settings order."""
    settings = (ROOT / ".claude" / "settings.json").read_text(encoding="utf-8")
    return sorted(SITES, key=lambda name: settings.index(f"/tools/hooks/{name}.py"))


def _decision(out: dict) -> str | None:
    return (out.get("hookSpecificOutput") or {}).get("permissionDecision")


def _compose(decisions: list[str | None]) -> str | None:
    """Claude Code's documented precedence: deny > defer > ask > allow."""
    return next((d for d in _PRECEDENCE if d in decisions), None)


class RegisteredHooksCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def run_hook(self, name: str, command: str) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in ("LANE", "GH_CONFIG_DIR")}
        env["HOME"] = str(self.home)
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                   "tool_input": {"command": command}, "session_id": "s-2016",
                   "cwd": str(self.home)}
        proc = subprocess.run(["bash", "-c", _registered(name)], input=json.dumps(payload),
                              env=env, cwd=str(self.home), capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout) if proc.stdout.strip() else {}

    def afk_on(self) -> None:
        state = self.home / ".claude" / "state" / "afk"
        state.mkdir(parents=True, exist_ok=True)
        (state / "state.json").write_text('{"on": true, "since": "2026-12-21T00:00:00Z"}',
                                          encoding="utf-8")

    def queued(self) -> list[dict]:
        path = self.home / ".claude" / "state" / "afk" / "queue.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def test_registered_sites_ask(self) -> None:
        self.assertEqual(_decision(self.run_hook("batch_gate", P)), "ask")  # control
        for name, command in SITES.items():
            with self.subTest(hook=name):
                self.assertEqual(_decision(self.run_hook(name, command)), "ask")
                self.assertEqual(self.run_hook(name, E), {})
        self.assertEqual(self.queued(), [])

    def test_registered_sites_defer(self) -> None:
        self.afk_on()
        for name, command in SITES.items():
            with self.subTest(hook=name):
                before = len(self.queued())
                self.assertEqual(_decision(self.run_hook(name, command)), "deny")
                new = self.queued()[before:]
                self.assertEqual(len(new), 1)
                self.assertEqual(new[0]["gate"], name)
                self.assertEqual(new[0]["command"], command)

    def test_one_command_queues_one_line_per_gate(self) -> None:
        self.afk_on()
        for command, gates in ((P, {"block_missing_preclose_inspection",
                                    "block_undetermined_phase_close",
                                    "block_data_migration_close"}),
                               (M, {"block_missing_preclose_inspection",
                                    "block_undetermined_phase_close",
                                    "block_data_migration_close"})):
            with self.subTest(command=command):
                before = len(self.queued())
                decisions = [_decision(self.run_hook(name, command)) for name in _order()]
                self.assertEqual(_compose(decisions), "deny")
                new = self.queued()[before:]
                self.assertEqual(len(new), len(gates))
                self.assertEqual({entry["gate"] for entry in new}, gates)
                self.assertTrue(all(entry["command"] == command for entry in new))

    def test_both_triggers_queue_four_lines(self) -> None:
        """Reforge pass 1 survivor 6: the gh trigger and the git clean trigger in
        one command queue one line at each of the four asking hooks."""
        self.afk_on()
        command = 'gh issue close 5 -R o/r; git clean -fdx; echo "x'
        decisions = [_decision(self.run_hook(name, command)) for name in _order()]
        self.assertEqual(_compose(decisions), "deny")
        self.assertEqual({entry["gate"] for entry in self.queued()}, set(SITES))
        self.assertEqual(len(self.queued()), 4)

    def test_nested_bash_c_payload_asks(self) -> None:
        self.assertEqual(_decision(self.run_hook("block_missing_preclose_inspection", N)), "ask")

    def test_a_denied_readable_target_beats_an_unreadable_payload(self) -> None:
        """Reforge pass 1 survivor 3: deny comes first. A readable merge that is
        denied before any gh read (it names no PR) stays denied, never downgraded
        to an ask by the unreadable `bash -c` payload after it. Run here, not in
        the hook's own module, whose inputs the main-differential corpus records."""
        command = "gh pr merge; bash -c 'echo \"x'"
        self.assertEqual(_decision(self.run_hook("block_missing_preclose_inspection", command)), "deny")

    def test_repo_flag_between_group_and_verb_asks(self) -> None:
        """Preclose pass 1 survivor 1: gh's persistent `-R`/`--repo` may sit
        between the group and its verb; the trigger still reads the close."""
        close = "gh issue -R o/r close 5 --comment $'won\\'t fix'"
        close_eq = "gh issue --repo=o/r close 5 --comment $'won\\'t fix'"
        merge = "gh pr -R o/r merge 5 --body $'won\\'t'"
        for command, gates in ((close, ("block_missing_preclose_inspection",
                                        "block_undetermined_phase_close",
                                        "block_data_migration_close")),
                               (close_eq, ("block_data_migration_close",)),
                               (merge, ("block_missing_preclose_inspection",
                                        "block_undetermined_phase_close",
                                        "block_data_migration_close"))):
            for name in gates:
                with self.subTest(command=command, hook=name):
                    self.assertEqual(_decision(self.run_hook(name, command)), "ask")


#: Amendment 2 pitch, change 2: spellings of a literal gh word that bash runs,
#: in the shape that actually executes (gh on line 1, the unterminated quote on
#: line 2; a single-line unreadable command is a syntax error bash never runs).
SPELLINGS = ("gh</dev/null", "gh>/dev/stderr", "$'gh'", "gh$''", '$"gh"', "{gh,}")


class LiteralGhSpellingTests(RegisteredHooksCase):
    def test_every_spelling_bash_runs_asks_at_every_gh_site(self) -> None:
        for spelling in SPELLINGS:
            command = f'{spelling} issue close 5 -R o/r\necho "x'
            for name in TRIGGERS:
                with self.subTest(spelling=spelling, hook=name):
                    self.assertEqual(_decision(self.run_hook(name, command)), "ask")

    def test_the_account_wrappers_ask_at_every_gh_site(self) -> None:
        # Reforge pass 1 survivor 4: no test spelled `gha` or `gh-as`.
        for command in ('gha vh issue close 5 -R o/r\necho "x',
                        'gh-as vitalharmony issue close 5 -R o/r\necho "x'):
            for name in TRIGGERS:
                with self.subTest(command=command, hook=name):
                    self.assertEqual(_decision(self.run_hook(name, command)), "ask")

    def test_a_gh_path_segment_or_gh_prefixed_word_stays_silent(self) -> None:
        for command in ('python3 tools/gh/l1_post.py\necho "x', 'ghq get x\necho "x',
                        'gh-foo x\necho "x', 'python3 gh_argv.py\necho "x'):
            for name in TRIGGERS:
                with self.subTest(command=command, hook=name):
                    self.assertEqual(self.run_hook(name, command), {})


class TriggerIdentityTests(unittest.TestCase):
    """TC-A1: each gh site searches with the shared `gh_argv_adapters` constant, so
    `check_gh_recognizers` G1 stays clean within its five-entry CEILING (its TC5)."""

    def test_each_site_uses_its_adapters_constant(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        adapters = importlib.import_module("gh_argv_adapters")
        for name, constant in TRIGGERS.items():
            with self.subTest(hook=name):
                site = importlib.import_module(name)
                seen: list = []

                def record(command, trigger, ask, seen=seen):
                    seen.append(trigger)
                    return None

                stdin = io.StringIO(json.dumps({"tool_name": "Bash",
                                                "tool_input": {"command": P}}))
                with mock.patch.object(site, "raw_trigger_ask", record), \
                        mock.patch("sys.stdin", stdin), \
                        contextlib.redirect_stdout(io.StringIO()):
                    try:
                        site.main()
                    except SystemExit:
                        pass
                self.assertEqual(len(seen), 1)
                self.assertIs(seen[0], getattr(adapters, constant))
                self.assertIs(getattr(site, constant), getattr(adapters, constant))


if __name__ == "__main__":
    unittest.main()
