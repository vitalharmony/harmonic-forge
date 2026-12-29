#!/usr/bin/env python3
"""The task-list hooks' repo letters come from `projects.toml` (harmonic-forge#2033).

Each manifest fixture is a scratch file named by `FORGE_PROJECTS_MANIFEST`; the
checked-in manifest is read only where a test says so.

Size analysis: one responsibility, `repos.py` and what each hook does with its answer.
It belongs together because every case swaps the manifest and task store through `Case`.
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
import time
import unittest
from pathlib import Path
from unittest import mock

HOOKS = Path(__file__).resolve().parent
sys.path.insert(0, str(HOOKS))
sys.path.insert(0, str(HOOKS.parent / "lane"))

import batch_auth  # noqa: E402
import expand_lane_shorthand as shorthand  # noqa: E402
import operator_queue  # noqa: E402
import park_grant  # noqa: E402
import reconcile_tasklist  # noqa: E402
import record_tasklist_post  # noqa: E402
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

    def entry(self, task_id: int, subject: str, owner: str | None = "lane1",
              status: str = "pending") -> None:
        folder = self.tmp / "tasks" / SESSION
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{task_id}.json").write_text(json.dumps({
            "id": str(task_id), "subject": subject, "status": status,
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

    def reconcile(self) -> tuple[list[str], str]:
        """The idle tick's findings, and what it wrote to stderr."""
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            found = reconcile_tasklist.findings(
                {"prompt": operator_queue.loop_prompt(), "session_id": SESSION})
        return found, err.getvalue()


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


class AnotherAccountsNewLetter(Case):
    """AC1: a letter added to the manifest is left unread by every read, so a list
    copied back into any of them fails here, however it is written."""

    def setUp(self) -> None:
        super().setUp()
        self.manifest(project("Z", "acme/app", "someone"))
        patcher = mock.patch.object(batch_auth, "REPO_PREFIXES", {"acme/app": "Z"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.entry(1, "Z4 — drafting")

    def test_its_state_and_milestone_are_not_read(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "Z4 is on the someone account"):
            hold.read_issue("Z4", 1)
        with self.assertRaisesRegex(RuntimeError, "Z4 is on another account"):
            hold.issue_in_later("Z4")

    def test_the_refusal_names_the_rename_way_out(self) -> None:
        refusal = self.update(1, status="completed") or ""
        self.assertIn("Z4 is on the someone account", refusal)
        self.assertIn('rename it to "Z4 — closed"', refusal)
        self.reads.assert_not_called()

    def test_another_lanes_post_records_nothing(self) -> None:
        self.assertFalse(owed.record_if_stale("acme/app", 4, "handoff", "2099-01-01T00:00:00Z", SESSION))
        self.assertEqual(owed.markers(SESSION), [])

    def test_the_idle_tick_does_not_read_it(self) -> None:
        self.assertEqual(self.reconcile(), ([], ""))
        self.reads.assert_not_called()


class LowercaseLetter(Case):
    def test_it_names_the_same_repo_and_key_everywhere(self) -> None:
        """The validator accepts `prefix = "z"`; a task entry is always written `Z4`."""
        self.manifest(project("z", "acme/app", "acme"))
        with mock.patch.object(batch_auth, "REPO_PREFIXES", {"acme/app": "z"}):
            self.assertEqual(owed.entry_key({"subject": "Z4 — x"}), "Z4")
            self.assertEqual(hold._repo_for("Z"), "acme/app")
            self.assertEqual(owed.key_for("acme/app", 4), "Z4")

    def test_rewriting_the_entry_settles_what_a_gh_command_owes(self) -> None:
        self.manifest(project("z", "acme/app", "acme"))
        self.entry(1, "Z4 — closed", owner="operator")
        rewrite = {"tool_name": "TaskUpdate", "session_id": SESSION,
                   "tool_input": {"taskId": "1", "subject": "Z4 — closed"}}
        for command in ("gh issue close 4 --repo acme/app",
                        "gh pr create --repo acme/app --title 'x (#4)' --body b"):
            posted = {"tool_name": "Bash", "session_id": SESSION, "tool_input": {"command": command}}
            with self.subTest(command=command), \
                    mock.patch.object(batch_auth, "REPO_PREFIXES", {"acme/app": "z"}), \
                    mock.patch.object(sys, "stdin", io.StringIO(json.dumps(posted))):
                record_tasklist_post.main()
                self.assertEqual([m["key"] for m in owed.markers(SESSION)], ["Z4"])
                later = time.time() + 60
                os.utime(self.tmp / "tasks" / SESSION / "1.json", (later, later))
                self.assertEqual(hold.posttooluse_decide(rewrite), "Z4")
                self.assertEqual(owed.markers(SESSION), [])


class UnreadableManifest(Case):
    """A hook that only needs to know an entry names an issue works as it did before
    the manifest was read; what depends on the account is refused, naming the file."""

    #: How the file can be unusable. None: there is no file.
    BAD = {"missing": None, "malformed": b"[[project\n", "not utf-8": b"# caf\xe9\n",
           "invalid": project("Z", "acme/app", "a").encode() * 2,
           "no owner in repo": project("Z", "app", "a").encode()}

    def broken(self):
        for name, content in self.BAD.items():
            with self.subTest(manifest=name):
                path = self.tmp / f"projects-{name.replace(' ', '-')}.toml"
                if content is not None:
                    path.write_bytes(content)
                os.environ["FORGE_PROJECTS_MANIFEST"] = str(path)
                yield path.name

    def test_a_key_is_known_by_its_shape_and_its_account_is_not_guessed(self) -> None:
        for name in self.broken():
            self.assertEqual(owed.entry_key({"subject": "Q2 — x"}), "Q2")
            self.assertIsNone(owed.entry_key({"subject": "memory fold"}))
            for ask in (repos.prefix_table, lambda: repos.cross_account("F")):
                with self.assertRaisesRegex(RuntimeError, re.escape(name)):
                    ask()

    def test_the_same_holds_when_the_manifest_module_cannot_load(self) -> None:
        with mock.patch.dict(sys.modules, {"manifest": None}):
            self.assertEqual(owed.entry_key({"subject": "Q2 — x"}), "Q2")
            self.assertFalse(tier._only_a_park_line("PARK F1\nImplement F1169"))
            for ask in (repos.prefix_table, lambda: repos.cross_account("F")):
                with self.assertRaisesRegex(RuntimeError, "cannot read projects.toml"):
                    ask()

    def test_the_last_entry_for_a_key_stays_and_the_refusal_names_the_file(self) -> None:
        self.entry(1, "F1 — closed")
        for name in self.broken():
            for change in ({"status": "completed"}, {"status": "deleted"}, {"subject": "memory fold"}):
                self.assertIn(name, self.update(1, **change) or "")

    def test_every_other_update_is_allowed(self) -> None:
        self.entry(1, "F1 — drafting")
        self.entry(2, "memory fold")
        self.entry(3, "F3 — closed", status="completed")
        for _ in self.broken():
            self.assertIsNone(self.update(1, subject="F1 — posted"))
            self.assertIsNone(self.update(2, status="completed"))
            self.assertIsNone(self.update(3, status="deleted"))

    def test_a_new_entry_for_any_letter_needs_only_an_owner(self) -> None:
        for _ in self.broken():
            for owner, verdict in (({}, "deny"), ({"owner": "operator"}, "allow")):
                got, reason = hold.pretooluse_decide({
                    "tool_name": "TaskCreate", "session_id": SESSION,
                    "tool_input": {"subject": "Q2 — draft the answer", "metadata": owner}})
                self.assertEqual(got, verdict)
                self.assertEqual("metadata.owner must be one of" in reason, verdict == "deny")

    def test_park_still_grants(self) -> None:
        """The operator's own line is the way past the hold while the file is broken."""
        for _ in self.broken():
            self.assertIn("PARK: F1's open", shorthand.authorize_park("PARK F1", SESSION, "1"))

    def test_work_under_a_park_line_is_still_checked(self) -> None:
        for _ in self.broken():
            self.assertTrue(tier._only_a_park_line("PARK F1"))
            self.assertFalse(tier._only_a_park_line("PARK F1\nImplement F1169"))

    def test_an_entry_with_no_owner_hides_no_ready_work(self) -> None:
        self.entry(1, "F1 — next: review")
        self.entry(2, "F2 — x", owner=None)
        for _ in self.broken():
            with mock.patch.object(hold.operator_queue, "yielding", return_value=False):
                verdict, reason = hold.stop_decide({"hook_event_name": "Stop", "session_id": SESSION})
            self.assertEqual(verdict, "block")
            self.assertIn("F1 — next: review", reason)
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": SESSION}), \
                    mock.patch.object(tick_scan, "raise_catalog_failures", return_value=[]), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(tick_scan.main(), 0)
            self.assertIn("owed-own-queue F1", out.getvalue())

    def test_the_idle_tick_still_names_a_completed_entry(self) -> None:
        self.entry(1, "F3 — closed", status="completed")
        self.entry(2, "F4 — x")
        for name in self.broken():
            found, noted = self.reconcile()
            self.assertEqual(len(found), 1, found)
            self.assertIn("F3 — closed — completed and still on the list", found[0])
            self.assertIn(name, noted)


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
