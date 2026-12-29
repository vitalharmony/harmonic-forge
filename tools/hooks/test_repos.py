#!/usr/bin/env python3
"""The task-list hooks' repo letters come from `projects.toml` (harmonic-forge#2033).

Each manifest fixture is a scratch file named by `FORGE_PROJECTS_MANIFEST`; the
checked-in manifest is read only where a test says so.
"""
from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HOOKS = Path(__file__).resolve().parent
sys.path.insert(0, str(HOOKS))
sys.path.insert(0, str(HOOKS.parent / "lane"))

import expand_lane_shorthand as shorthand  # noqa: E402
import park_grant  # noqa: E402
import repos  # noqa: E402
import require_probed_operator_commands as probed  # noqa: E402
import tasklist_hold as hold  # noqa: E402
import tasklist_owed as owed  # noqa: E402
import tick_scan  # noqa: E402
import tier_model_trigger_check as tier  # noqa: E402

SESSION = "sess-2033"
TASK_LIST_HOOKS = ("tasklist_hold.py", "tasklist_owed.py", "reconcile_tasklist.py")


def project(prefix: str, repo: str, account: str) -> str:
    return (f'[[project]]\nname = "{prefix.lower()}-repo"\nprefix = "{prefix}"\n'
            f'repo = "{repo}"\naccount = "{account}"\n')


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = mock.patch.dict(os.environ, {"LANE": "1"})
        env.start()
        self.addCleanup(env.stop)
        for name in (owed.SHARED_LIST_ENV, "CLAUDE_CODE_ENTRYPOINT"):
            os.environ.pop(name, None)
        for module, name, sub in ((owed, "OWED_DIR", "owed"), (owed, "TASKS_DIR", "tasks"),
                                  (park_grant, "PARK_STATE_DIR", "park")):
            patcher = mock.patch.object(module, name, self.tmp / sub)
            patcher.start()
            self.addCleanup(patcher.stop)
        # No test here may reach GitHub.
        reads = mock.patch.object(hold.subprocess, "run", side_effect=AssertionError("a gh read"))
        self.reads = reads.start()
        self.addCleanup(reads.stop)

    def manifest(self, text: str) -> None:
        path = self.tmp / f"projects-{len(list(self.tmp.iterdir()))}.toml"
        path.write_text(text, encoding="utf-8")
        os.environ["FORGE_PROJECTS_MANIFEST"] = str(path)

    def entry(self, task_id: int, subject: str, owner: str | None = "lane1") -> None:
        folder = self.tmp / "tasks" / SESSION
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{task_id}.json").write_text(json.dumps({
            "id": str(task_id), "subject": subject, "status": "pending",
            "metadata": {"owner": owner} if owner else {}}))

    def update(self, task_id: int, **tool_input) -> str | None:
        """The hook's printed refusal for one TaskUpdate, or None when it allows."""
        payload = {"hook_event_name": "PreToolUse", "tool_name": "TaskUpdate",
                   "session_id": SESSION, "tool_input": {"taskId": str(task_id), **tool_input}}
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                contextlib.redirect_stdout(out):
            self.assertEqual(hold.main(), 0)
        if not out.getvalue():
            return None
        return json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecisionReason"]


class Reader(Case):
    def test_the_checked_in_manifest_splits_by_account(self) -> None:
        os.environ.pop("FORGE_PROJECTS_MANIFEST", None)
        self.assertEqual({c for c in repos.prefix_table() if not repos.cross_account(c)},
                         set("HFIO"))
        self.assertLessEqual(set("KYDP"), {c for c in repos.prefix_table()
                                           if repos.cross_account(c)})

    def test_a_new_letter_needs_no_code_change(self) -> None:
        """AC1."""
        self.manifest(project("Z", "acme/app", "someone") + project("Q", "acme/own", "ACME"))
        self.assertEqual(repos.key_match("Z4 — drafting").groups(), ("Z", "4"))
        self.assertEqual(repos.prefix_table()["Z"], ("acme/app", "someone"))
        self.assertTrue(repos.cross_account("Z"))
        self.assertFalse(repos.cross_account("Q"))
        self.assertEqual(owed.entry_key({"subject": "Z4 — drafting"}), "Z4")
        self.entry(1, "Z4 — closed")
        self.assertIsNone(self.update(1, status="completed"))

    def test_only_a_known_letter_and_digits_at_the_start_are_a_key(self) -> None:
        self.manifest(project("Z", "acme/app", "someone"))
        for text in ("X4 — y", "z4 — y", "Z — y", "Z4a", "see Z4", "ZZ4", ""):
            with self.subTest(text=text):
                self.assertIsNone(repos.key_match(text))
        with self.assertRaises(KeyError):
            repos.cross_account("X")

    def test_the_outside_readers_use_the_same_letters(self) -> None:
        self.manifest(project("Z", "acme/app", "someone"))
        self.assertTrue(tier._only_a_park_line("PARK Z4"))
        self.assertFalse(tier._only_a_park_line("PARK X4"))
        self.assertIsNone(probed.trigger_problem("Fix Z4"))
        self.assertIsNotNone(probed.trigger_problem("Fix X4"))
        self.assertIn("PARK: Z4's open", shorthand.authorize_park("PARK Z4", SESSION, "1"))
        self.assertIn("no repo prefix", shorthand.authorize_park("PARK X4", SESSION, "1"))


class UnreadableManifest(Case):
    def setUp(self) -> None:
        super().setUp()
        self.manifest("[[project\n")

    def test_an_update_to_a_keyed_entry_is_refused_naming_the_error(self) -> None:
        """An unreadable manifest is never read as another account's key, which
        would let any `— closed` entry leave the list unread."""
        self.entry(1, "F1 — closed")
        self.assertIn("could not check this update", self.update(1, status="completed") or "")
        self.assertIn("projects-", self.update(1, status="completed") or "")

    def test_an_entry_with_no_key_still_updates(self) -> None:
        self.entry(2, "memory fold")
        self.assertIsNone(self.update(2, status="completed"))

    def test_park_refuses_and_writes_no_grant(self) -> None:
        receipt = shorthand.authorize_park("PARK F1", SESSION, "1")
        self.assertIn("the PARK check failed", receipt)
        self.assertIn("No grant written", receipt)
        self.assertEqual(list(self.tmp.glob("park/**/*.json")), [])

    def test_the_tick_prints_one_line_and_exits_0(self) -> None:
        self.entry(1, "F1 — drafting", owner=None)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": SESSION}), \
                mock.patch.object(tick_scan, "raise_catalog_failures", return_value=[]), \
                contextlib.redirect_stdout(out):
            self.assertEqual(tick_scan.main(), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("tick-scan: the task list could not be scanned: "),
                        lines)


def copied_lists(source: str, letters: set[str]) -> list[str]:
    """Every literal in `source` that lists two or more repo letters and nothing
    else: a string, a set, tuple or list of them, or a `[...]` class in a string."""
    found = []
    for node in ast.walk(ast.parse(source)):
        groups = []
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            groups = [node.value, *re.findall(r"\[([^\]]*)\]", node.value)]
        elif isinstance(node, (ast.Set, ast.Tuple, ast.List)):
            values = [e.value if isinstance(e, ast.Constant) else None for e in node.elts]
            if all(isinstance(v, str) and len(v) == 1 for v in values):
                groups = ["".join(values)]
        found += [f"line {node.lineno}: {g}" for g in groups if len(g) > 1 and set(g) <= letters]
    return found


class NoCopiedList(unittest.TestCase):
    def test_no_task_list_hook_carries_its_own_letters(self) -> None:
        """AC1."""
        with mock.patch.dict(os.environ):
            os.environ.pop("FORGE_PROJECTS_MANIFEST", None)
            letters = set(repos.prefix_table())
        for name in TASK_LIST_HOOKS:
            with self.subTest(hook=name):
                self.assertEqual(copied_lists((HOOKS / name).read_text(), letters), [])

    def test_the_scan_finds_each_shape_the_hooks_used(self) -> None:
        for source in ('OTHER_ACCOUNT = {"K", "Y", "D"}', 'x = ("K", "P")', 'x = ["K", "P"]',
                       'x = "KYDP"', 'KEY_RE = re.compile(r"^([HFIOPKYD])(\\d+)\\b")',
                       'if key[0] in "KYD": pass'):
            with self.subTest(source=source):
                self.assertEqual(len(copied_lists(source, set("HFIOPKYD"))), 1)
        self.assertEqual(copied_lists('x = ("F", "text", "[a-z]")', set("HFIOPKYD")), [])


if __name__ == "__main__":
    unittest.main()
