"""Tests for move_rules.py and move_only.py, run against tiny temporary git repos (harmonic-forge#2286).

Each repo starts from one clean move, `MOVED`, which every rule accepts. A test
changes one thing in it, so what fails is the rule under test.
"""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import check_move  # noqa: E402
import move_only  # noqa: E402

OLD = '''\
"""Old."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import low

__all__ = ["run"]
LIMIT = 3


def helper(text):
    # keep this note
    return json.loads(text)


def moved(text):
    return low.call(helper(text))


class Base:
    pass


class Kept(Base):
    def one(self):
        return 1


def run(text):
    return moved(text), json.dumps(LIMIT)


if __name__ == "__main__":
    print(run("1"))
'''
HELPER = OLD[OLD.index("def helper"):OLD.index("def moved")]
MOVED_DEF = OLD[OLD.index("def moved"):OLD.index("class Base")]
HEAD = '''\
"""New."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import low


'''
NEW = HEAD + HELPER + MOVED_DEF.rstrip("\n") + "\n"
OLD_AFTER = OLD.replace(HELPER + MOVED_DEF, "").replace("import low\n", "import low\nfrom new import helper, moved\n")
TEST = '''\
from unittest import mock
from unittest.mock import patch

import old


@patch("old.low")
def test_moved(low):
    assert old.moved("1")


def test_object():
    with mock.patch.object(old, "json"):
        pass


def test_other():
    assert old.LIMIT == 3
'''
LOW = "def call(value):\n    return value\n"
BEFORE = {"tools/old.py": OLD, "tools/low.py": LOW, "tools/test_old.py": TEST,
          "deny.json": json.dumps({"deny": ["Edit(./**/tools/old.py)", "x"], "allow": ["tools/old.py"]}, indent=1),
          "lists.toml": '[g]\nglobs = ["./**/tools/old.py"]\nregexes = ["tools/old.py"]\nn = 1\n',
          "tools/lists.py": 'GUARDED = ["tools/old.py", "b"]\nEXEMPT = ("tools/old.py",)\nSKIPS = ["tools/old.py"]\n'}
MOVED = {"tools/old.py": OLD_AFTER, "tools/new.py": NEW}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


class Repo(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        for name, value in (("user.email", "t@example.com"), ("user.name", "t"), ("commit.gpgsign", "false")):
            git(self.repo, "config", name, value)

    def commit(self, files: dict[str, str | None], message: str = "c") -> str:
        for name, body in files.items():
            path = self.repo / name
            if body is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", message)
        return git(self.repo, "rev-parse", "HEAD").strip()

    def start(self, **extra: str) -> None:
        self.commit({**BEFORE, **extra})
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    def report(self, after: dict[str, str | None], marked: bool = True, before: dict[str, str] | None = None):
        self.start(**(before or {}))
        self.commit(after)
        return check_move.run_check(str(self.repo), "HEAD^", "HEAD", {}, marked=marked)

    def assertBroken(self, report, rule: str, text: str) -> None:
        """The run fails, and for this reason."""
        self.assertTrue(check_move.has_failures(report))
        hits = [row for row in report.rules.broken if row.startswith(f"{rule}: ") and text in row]
        self.assertTrue(hits, report.rules.broken)

    def assertPure(self, report) -> None:
        self.assertFalse(check_move.has_failures(report), check_move.render_text(report))


class CleanMove(Repo):
    def test_the_clean_move_passes_both_ways(self):
        report = self.report(MOVED)
        self.assertPure(report)
        self.assertEqual({b.qual for b, h in report.moved_identical}, {"helper", "moved"})
        self.assertEqual(report.rules.lines(), [])
        self.assertPure(check_move.run_check(str(self.repo), "HEAD^", "HEAD", {}))

    def test_one_changed_line_in_a_moved_function_fails_and_names_it(self):
        report = self.report({**MOVED, "tools/new.py": NEW.replace("low.call(helper", "low.call(1, helper")})
        self.assertEqual([h.label for _, h in check_move.failing_diffs(report)], ["tools/new.py:moved"])


class ReaimedPatches(Repo):
    def aimed(self, text: str, marked: bool = True, **more: str):
        return self.report({**MOVED, "tools/test_old.py": text, **more}, marked=marked)

    def test_a_patch_of_a_name_the_moved_function_reads_follows_it(self):
        for marked in (True, False):
            with self.subTest(marked=marked):
                self.setUp()
                report = self.aimed(TEST.replace('"old.low"', '"new.low"'), marked)
                self.assertPure(report)
                self.assertEqual(report.rules.reaimed, ["tools/test_old.py:7 patch('old.low') -> patch('new.low')"])

    def test_the_module_argument_of_patch_object_follows_it(self):
        text = TEST.replace("import old\n", "import new\nimport old\n").replace("object(old,", "object(new,")
        report = self.aimed(text)
        self.assertPure(report)
        self.assertEqual(len(report.rules.reaimed), 1)

    def test_a_module_level_patch_follows_it(self):
        before = TEST + '\nPATCH = patch("old.low")\npatch("old.json").start()\n'
        after = before.replace('PATCH = patch("old', 'PATCH = patch("new').replace('patch("old.json")', 'patch("new.json")')
        report = self.report({**MOVED, "tools/test_old.py": after}, before={"tools/test_old.py": before})
        self.assertPure(report)
        self.assertEqual(len(report.rules.reaimed), 2)

    def test_a_real_change_beside_it_is_not_hidden(self):
        report = self.aimed(TEST.replace('"old.low"', '"new.low"').replace("LIMIT == 3", "LIMIT == 4"), marked=False)
        self.assertEqual([h.qual for _, h in check_move.failing_diffs(report)], ["test_other"])
        self.assertEqual(len(report.rules.reaimed), 1)

    def test_a_real_change_in_the_same_function_is_not_hidden(self):
        report = self.aimed(TEST.replace('"old.low"', '"new.low"').replace('moved("1")', 'moved("2")'), marked=False)
        self.assertEqual([h.qual for _, h in check_move.failing_diffs(report)], ["test_moved"])

    def test_the_moved_functions_own_name_is_refused_while_the_old_file_uses_it(self):
        text = TEST.replace('"old.low"', '"old.{}"')
        for name, why in (("moved", "no moved definition in tools/new.py reads `moved`"),
                          ("helper", "tools/old.py still uses `helper`")):
            with self.subTest(name=name):
                self.setUp()
                users = {"old": OLD.replace("return moved(text)", "return helper(text), moved(text)")}
                after = {"tools/old.py": OLD_AFTER.replace("return moved(text)", "return helper(text), moved(text)"),
                         "tools/new.py": NEW, "tools/test_old.py": text.format(name).replace("old.", "new.", 1)}
                report = self.report(after, marked=False, before={
                    "tools/old.py": users["old"], "tools/test_old.py": text.format(name)})
                self.assertTrue(check_move.has_failures(report))
                self.assertIn(why, "\n".join(report.rules.refused))

    def test_a_name_that_is_something_else_in_the_new_file_is_refused(self):
        other = {"tools/other.py": LOW}
        after = {**MOVED, "tools/new.py": NEW.replace("import low\n", "import other as low\n"),
                 "tools/test_old.py": TEST.replace('"old.low"', '"new.low"')}
        report = self.report(after, marked=False, before=other)
        self.assertTrue(check_move.has_failures(report))
        self.assertIn("is not what it was", "\n".join(report.rules.refused))

    def test_a_patch_of_another_name_is_refused(self):
        report = self.aimed(TEST.replace('"old.low"', '"new.json"'), marked=False)
        self.assertTrue(check_move.has_failures(report))
        self.assertIn("one module and the same name", "\n".join(report.rules.refused))

    def test_an_added_patch_is_not_a_reaim(self):
        report = self.aimed(TEST.replace('@patch("old.low")\n', '@patch("old.low")\n@patch("new.low")\n'))
        self.assertTrue(check_move.has_failures(report))

    def test_outside_a_test_file_nothing_is_reaimed(self):
        user = 'from unittest.mock import patch\n\n\ndef f():\n    return patch("old.low")\n'
        report = self.report({**MOVED, "tools/user.py": user.replace("old.", "new.")}, marked=False,
                             before={"tools/user.py": user})
        self.assertEqual([h.qual for _, h in check_move.failing_diffs(report)], ["f"])


class ProtectionLists(Repo):
    def changed(self, name: str, old: str, new: str, marked: bool = True):
        self.assertIn(old, BEFORE[name])
        return self.report({**MOVED, name: BEFORE[name].replace(old, new, 1)}, marked=marked)

    def test_the_new_path_beside_the_old_one_passes_and_is_listed(self):
        for name, old, new, listed in (
                ("deny.json", '"x"', '"Edit(./**/tools/new.py)",\n  "x"', "deny.json: deny: Edit(./**/tools/new.py)"),
                ("lists.toml", 'globs = [', 'globs = ["./**/tools/new.py", ', "lists.toml: g.globs: ./**/tools/new.py"),
                ("tools/lists.py", '"b"]', '"b", "tools/new.py"]', "tools/lists.py: GUARDED: tools/new.py")):
            for marked in (True, False):
                with self.subTest(name=name, marked=marked):
                    self.setUp()
                    report = self.changed(name, old, new, marked)
                    self.assertPure(report)
                    self.assertEqual(report.rules.protected, [listed])

    def test_every_other_change_to_such_a_file_fails(self):
        for name, old, new in (
                ("deny.json", '"tools/old.py"', '"tools/old.py", "tools/new.py"'),  # a list named allow
                ("tools/lists.py", '("tools/old.py",)', '("tools/old.py", "tools/new.py")'),  # named exempt
                ("tools/lists.py", 'SKIPS = [', 'SKIPS = ["tools/new.py", '),  # named skip
                ("lists.toml", 'regexes = [', 'regexes = ["tools/new.py", '),  # a regex list
                ("deny.json", '"x"', '"tools/new.py", "x"'),  # not an existing entry's form
                ("deny.json", '"x"', '"Edit(./**/tools/new.py)", "y"'),  # another entry changed
                ("deny.json", '"x"', '"Edit(./**/tools/new.py)", "Edit(./**/tools/new.py)"'),  # another entry lost
                ("deny.json", '"x"\n ],\n "allow"', '"Edit(./**/tools/new.py)",\n  "x"\n ],\n "permit"'),  # a renamed key
                ("deny.json", '"x"', '"Edit(./**/tools/other.py)", "x"'),  # not a file that received code
                ("deny.json", '"Edit(./**/tools/old.py)"', '"Edit(./**/tools/new.py)"'),  # replaced
                ("lists.toml", 'n = 1\n', 'n = 1\npath = "tools/new.py"\n'),  # a registry entry
                ("lists.toml", 'globs = ["./**/tools/old.py"]\nregexes = ["tools/old.py"]\nn = 1',
                 'globs = ["./**/tools/old.py", "./**/tools/new.py"]\nregexes = ["tools/old.py"]\nn = true')):
            with self.subTest(name=name, new=new):
                self.setUp()
                self.assertTrue(check_move.has_failures(self.changed(name, old, new)))

    def test_a_marked_commit_that_grows_a_list_named_allow_names_the_list(self):
        report = self.changed("deny.json", '"tools/old.py"', '"tools/old.py", "tools/new.py"')
        self.assertBroken(report, "other-file", "deny.json")
        self.assertIn("deny.json: allow is not a protection list, by its name", report.rules.refused)

    def test_an_unmarked_run_fails_a_data_file_that_names_the_new_file_otherwise(self):
        report = self.changed("lists.toml", "n = 1\n", 'n = 1\npath = "tools/new.py"\n', marked=False)
        self.assertBroken(report, "protection-list", "lists.toml")

    def test_an_unmarked_run_leaves_other_data_files_alone(self):
        self.assertPure(self.changed("lists.toml", "n = 1", "n = 2", marked=False))


class LostComments(Repo):
    def test_a_dropped_comment_is_flagged_and_does_not_fail(self):
        for marked in (True, False):
            with self.subTest(marked=marked):
                self.setUp()
                report = self.report({**MOVED, "tools/new.py": NEW.replace("    # keep this note\n", "")}, marked)
                self.assertPure(report)
                self.assertEqual(report.rules.lost_comments, ["tools/old.py:16 # keep this note"])
                self.assertIn("lost-comment: tools/old.py:16 # keep this note", check_move.render_text(report))
                self.assertIn("# keep this note", check_move.render_markdown(report))

    def test_one_of_two_equal_comments_is_counted(self):
        twice = {"tools/low.py": LOW + "# same\n", "tools/more.py": "# same\n"}
        report = self.report({"tools/low.py": LOW, "tools/more.py": "# same\n\n"}, False, before=twice)
        self.assertEqual(report.rules.lost_comments, ["tools/low.py:3 # same"])


class TopLevelStatements(Repo):
    def old(self, old: str, new: str) -> dict[str, str]:
        self.assertIn(old, OLD_AFTER)
        return {**MOVED, "tools/old.py": OLD_AFTER.replace(old, new)}

    def test_a_statement_that_did_not_move_stays_the_same_and_in_order(self):
        main = OLD[OLD.index("if __name__"):]
        for name, after, text in (
                ("__all__", self.old('["run"]', '["run", "moved"]'), "__all__ = ['run', 'moved']"),
                ("sys.path", self.old("sys.path.insert(0,", "sys.path.insert(1,"), "sys.path.insert(1,"),
                ("condition", self.old('if __name__ == "__main__"', 'if __name__ != "__main__"'), "if __name__ !="),
                ("gone", self.old(main, ""), "if __name__ =="),
                ("order", self.old("LIMIT = 3\n", "").copy() | {"tools/old.py": OLD_AFTER.replace(
                    "LIMIT = 3\n", "").replace("class Base:", "LIMIT = 3\n\n\nclass Base:").replace(
                    '__all__ = ["run"]\n', "").replace("class Kept", '__all__ = ["run"]\n\n\nclass Kept')},
                 "changed or moved in this file")):
            with self.subTest(name):
                self.setUp()
                self.assertBroken(self.report(after), "top-level", text)

    def test_the_main_block_may_not_go_to_the_new_file(self):
        main = OLD[OLD.index("if __name__"):]
        report = self.report({"tools/old.py": OLD_AFTER.replace(main, ""), "tools/new.py": NEW + "\n\n" + main})
        self.assertBroken(report, "top-level", "does not belong in a new file")
        self.assertBroken(report, "top-level", "tools/old.py:37")

    def test_a_new_file_may_not_hold_a_new_statement(self):
        for line in ("__all__ = ['moved']\n", "print(1)\n", "sys.path.insert(0, '/x')\n"):
            with self.subTest(line):
                self.setUp()
                self.assertBroken(self.report({**MOVED, "tools/new.py": NEW + line}), "top-level", "in a new file")

    def test_the_sys_path_line_is_refused_in_another_folder(self):
        after = {"tools/old.py": OLD_AFTER, "other/new.py": NEW}
        self.assertBroken(self.report(after), "top-level", "sys.path.insert(0, str(Path(__file__)")

    def test_a_new_file_may_not_add_a_future_import(self):
        future = "from __future__ import annotations\n"
        report = self.report({"tools/old.py": OLD_AFTER.replace(future, ""), "tools/new.py": NEW},
                             before={"tools/old.py": OLD.replace(future, "")})
        self.assertBroken(report, "top-level", "`__future__`")

    def test_annotated_code_keeps_the_future_import(self):
        before = OLD.replace("def moved(text):", "def moved(text: str):")
        after = NEW.replace("from __future__ import annotations\n", "").replace("def moved(text):", "def moved(text: str):")
        report = self.report({**MOVED, "tools/new.py": after}, before={"tools/old.py": before})
        self.assertBroken(report, "top-level", "`__future__`")

    def test_a_def_inside_a_condition_may_not_move(self):
        extra = "\n\ndef extra():\n    return 1\n"
        guarded = "\n\nif LIMIT:" + extra.replace("\n\n", "\n", 1).replace("def", "    def").replace("return", "    return")
        report = self.report({**MOVED, "tools/new.py": NEW + extra}, before={"tools/old.py": OLD + guarded})
        self.assertBroken(report, "top-level", "stands inside an `if`, `try` or `with` block")

    def test_a_moved_class_keeps_the_order_of_its_members(self):
        one, two = "    def one(self):\n        return 1\n", "\n    def two(self):\n        return 2\n"
        after = {"tools/low.py": "from new import C\n" + LOW, "tools/new.py": "class C:" + two + "\n" + one}
        report = self.report(after, before={"tools/low.py": "class C:\n" + one + two + "\n\n" + LOW})
        self.assertBroken(report, "moved-item", "tools/low.py:1")

    def test_the_condition_around_a_def_may_not_change(self):
        guarded = OLD + "\n\nif LIMIT:\n    def extra():\n        return 1\n"
        after = OLD_AFTER + "\n\nif not LIMIT:\n    def extra():\n        return 1\n"
        report = self.report({**MOVED, "tools/old.py": after}, before={"tools/old.py": guarded})
        self.assertBroken(report, "top-level", "if not LIMIT:")

    def test_a_deleted_file_is_refused(self):
        self.assertBroken(self.report({"tools/low.py": None}), "top-level", "tools/low.py was deleted")


class NameOrigins(Repo):
    def test_an_import_rebound_under_a_function_that_stayed_fails(self):
        after = OLD_AFTER.replace("import json\n", "import pickle as json\n")
        self.assertBroken(self.report({**MOVED, "tools/old.py": after}), "origin", "`json` in tools/old.py")

    def test_an_import_rebound_under_a_moved_function_fails(self):
        after = NEW.replace("import json\n", "import pickle as json\n")
        self.assertBroken(self.report({**MOVED, "tools/new.py": after}), "origin", "`json` in tools/new.py")

    def test_a_builtin_that_a_new_import_hides_fails(self):
        after = OLD_AFTER.replace("import json\n", "import json\nfrom pprint import pprint as print\n")
        self.assertBroken(self.report({**MOVED, "tools/old.py": after}), "origin", "`print` in tools/old.py")

    def test_the_old_file_keeps_the_moved_name(self):
        after = OLD_AFTER.replace("import helper, moved", "import moved")
        self.assertBroken(self.report({**MOVED, "tools/old.py": after}), "origin", "`helper` in tools/old.py")

    def test_a_name_is_followed_through_a_reexport(self):
        hub = "from low import call\n"
        before = {"tools/hub.py": hub, "tools/user.py": "from hub import call\n\n\ndef f():\n    return call(1)\n"}
        good = {"tools/user.py": "from g import f\nfrom hub import call\n",
                "tools/g.py": "from low import call\n\n\ndef f():\n    return call(1)\n"}
        self.assertPure(self.report(good, before=before))
        self.setUp()
        bad = {**good, "tools/hub.py": "from json import loads as call\n"}
        self.assertBroken(self.report(bad, before=before), "origin", "`call` in tools/user.py")

    def test_a_star_import_or_a_conditional_rebinding_is_named(self):
        for extra, text in (("from low import *\n", "tools/old.py has a star import"),
                            ("try:\n    import yaml\nexcept ImportError:\n    yaml = None\n", "`yaml`")):
            with self.subTest(text):
                self.setUp()
                old, new = (body.replace("import low\n", "import low\n" + extra, 1) for body in (OLD, OLD_AFTER))
                report = self.report({**MOVED, "tools/old.py": new}, before={"tools/old.py": old})
                self.assertBroken(report, "origin", text)

    def test_a_star_import_in_the_new_file_or_on_the_way_is_named(self):
        report = self.report({**MOVED, "tools/new.py": NEW.replace("import low\n", "import low\nfrom low import *\n")})
        self.assertBroken(report, "origin", "tools/new.py has a star import")
        self.setUp()
        old, new = (body.replace("import low\n", "import low\nfrom hub import call\n", 1) for body in (OLD, OLD_AFTER))
        report = self.report({**MOVED, "tools/old.py": new},
                             before={"tools/old.py": old, "tools/hub.py": "from low import *\n"})
        self.assertBroken(report, "origin", "the star import on line 1 of tools/hub.py")

    def test_a_moved_name_is_bound_once(self):
        after = NEW.replace("import low\n", "import low\nfrom low import call as helper\n")
        self.assertBroken(self.report({**MOVED, "tools/new.py": after}), "origin", "`helper` is bound more than once")

    def test_an_import_inside_a_moved_function_finds_the_same_module(self):
        body = "def f():\n    import helper_mod\n    return helper_mod\n"
        before = {"tools/low.py": body + "\n\n" + LOW, "tools/helper_mod.py": "x = 1\n", "other/helper_mod.py": "x = 2\n"}
        report = self.report({"tools/low.py": "from other.w import f\n" + LOW, "other/w.py": body}, before=before)
        self.assertBroken(report, "origin", "`import helper_mod` finds another module from other/w.py")

    def test_the_new_file_may_not_import_from_the_old_one(self):
        after = {"tools/old.py": OLD.replace(MOVED_DEF, "").replace("import low\n", "import low\nfrom new import moved\n"),
                 "tools/new.py": HEAD.replace("import low\n", "import low\nfrom old import helper\n")
                 + MOVED_DEF.rstrip("\n") + "\n"}
        self.assertBroken(self.report(after), "origin", "tools/new.py imports from tools/old.py")

    def test_users_of_a_global_stay_together(self):
        state = "\n\nSTATE = None\n\n\ndef put(v):\n    global STATE\n    STATE = v\n\n\ndef get():\n    return STATE\n"
        get = "\n\ndef get():\n    return STATE\n"
        back = "from new import STATE, get, put\n"
        split = {"tools/low.py": "from new import get\n" + LOW + state.replace(get, ""), "tools/new.py": get.strip("\n") + "\n"}
        report = self.report(split, before={"tools/low.py": LOW + state})
        self.assertBroken(report, "global", "`STATE` is rebound with `global`")
        self.setUp()
        whole = {"tools/low.py": back + LOW, "tools/new.py": state.strip("\n") + "\n"}
        self.assertPure(self.report(whole, before={"tools/low.py": LOW + state}))

    def test_file_is_read_only_through_its_folder_and_in_the_same_folder(self):
        for code, folder, good in (("Path(__file__).resolve().parents[1]", "tools", True),
                                   ("Path(__file__).parent", "other", False),
                                   ("Path(__file__).name", "tools", False),
                                   ("__name__", "tools", False)):
            with self.subTest(code=code, folder=folder):
                self.setUp()
                body = f"from pathlib import Path\n\n\ndef where():\n    return {code}\n"
                report = self.report({"tools/low.py": f"from {folder}.w import where\nfrom pathlib import Path\n" + LOW,
                                      f"{folder}/w.py": body},
                                     before={"tools/low.py": body + LOW})
                if good:
                    self.assertPure(report)
                else:
                    self.assertBroken(report, "origin", "which is another value in")

    def test_the_originals_logger_case_passes(self):
        log = "import logging\n\nlogger = logging.getLogger(__name__)\n"
        after = {"tools/low.py": "import logging\nfrom log import logger\n" + LOW,
                 "tools/log.py": log.replace("__name__", '"tools.low"')}
        report = self.report(after, before={"tools/low.py": log + LOW})
        self.assertPure(report)
        self.assertEqual(len(report.logger_name), 1)


class OtherFailures(Repo):
    def test_added_code_fails(self):
        for code, name in (("def wrap(t):\n    return moved(t)\n", "wrap"), ("class W:\n    pass\n", "W"), ("W = 1\n", "W")):
            with self.subTest(code):
                self.setUp()
                report = self.report({**MOVED, "tools/new.py": NEW + "\n\n" + code})
                self.assertBroken(report, "added", f"tools/new.py:{name} is new code")

    def test_a_changed_class_base_fails(self):
        after = OLD_AFTER.replace("class Kept(Base)", "class Kept(dict)")
        self.assertBroken(self.report({**MOVED, "tools/old.py": after}), "class-base", "tools/old.py:Kept")

    def test_a_method_in_another_class_fails(self):
        one = "    def one(self):\n        return 1\n"
        after = OLD_AFTER.replace(one, "    pass\n").replace("class Base:\n    pass\n", "class Base:\n" + one)
        self.assertBroken(self.report({**MOVED, "tools/old.py": after}), "class-changed", "Kept.one")

    def test_a_hoisted_import_fails(self):
        before = LOW + "\n\ndef g():\n    import math\n    return math.pi\n"
        after = "import math\n" + before.replace("    import math\n", "")
        self.assertBroken(self.report({"tools/low.py": after}, before={"tools/low.py": before}), "import-hoisted", "low.py:g")

    def test_another_changed_file_fails(self):
        self.assertBroken(self.report({**MOVED, "README.md": "x\n"}), "other-file", "README.md")

    def test_a_vendored_or_oddly_named_python_file_is_not_skipped(self):
        for name in ("a/_vendor/v.py", "caf\u00e9.py"):
            with self.subTest(name):
                self.setUp()
                self.assertBroken(self.report({**MOVED, name: "x = 2\n"}, before={name: "x = 1\n"}), "other-file", name)

    def test_a_changed_mode_fails(self):
        self.start()
        (self.repo / "tools/low.py").chmod(0o755)
        self.commit({})
        report = check_move.run_check(str(self.repo), "HEAD^", "HEAD", {}, marked=True)
        self.assertBroken(report, "file-mode", "tools/low.py")


class TheMark(Repo):
    BAD = {**MOVED, "tools/new.py": NEW.replace("low.call(helper", "low.call(1, helper")}

    def run_it(self) -> tuple[int, str]:
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            code = move_only.main(["--repo", str(self.repo)])
        return code, printed.getvalue()

    def test_only_a_marked_commit_is_judged(self):
        for message, expected in (("move\n\nMove-only: yes", 1), ("move", 0), ("move\n\nsays Move-only: yes", 0),
                                  # git's own trailer parser would miss this mark
                                  ("move\n\nMove-only: yes\n\nCo-Authored-By: a <a@example.com>", 1)):
            with self.subTest(message):
                self.setUp()
                self.start()
                sha = self.commit(self.BAD, message)
                code, text = self.run_it()
                self.assertEqual(code, expected, text)
                if expected:
                    self.assertIn(sha[:12], text)
                    self.assertIn("tools/new.py:moved", text)
                    self.assertIn("git fetch origin main", text)

    def test_a_marked_pure_move_passes_under_a_later_commit(self):
        self.start()
        sha = self.commit(MOVED, "move\n\nMove-only: yes")
        self.commit({"README.md": "x\n"}, "follow-up")
        code, text = self.run_it()
        self.assertEqual((code, f"commit {sha[:12]} is a pure move" in text), (0, True), text)

    def test_a_marked_commit_gets_the_stricter_rules(self):
        self.start()
        self.commit({**MOVED, "tools/new.py": NEW + "\nEXTRA = 1\n"}, "move\n\nMove-only: yes")
        code, text = self.run_it()
        self.assertEqual(code, 1)
        self.assertIn("tools/new.py:EXTRA is new code", text)

    def test_a_misspelled_mark_stops_the_run(self):
        for line in ("move-only: true", "Move-only: Yes", "MOVE-ONLY:yes", "Move-only: yes, mostly"):
            with self.subTest(line):
                self.setUp()
                self.start()
                self.commit(self.BAD, f"move\n\n{line}")
                code, text = self.run_it()
                self.assertEqual(code, 2, text)
                self.assertIn(line, text)

    def test_a_commit_already_on_main_is_not_judged(self):
        self.start()
        self.commit(self.BAD, "move\n\nMove-only: yes")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertEqual(self.run_it()[0], 0)

    def test_a_marked_merge_commit_is_refused(self):
        self.start()
        git(self.repo, "checkout", "-q", "-b", "side")
        self.commit({"a.txt": "a\n"})
        git(self.repo, "checkout", "-q", "main")
        self.commit({"b.txt": "b\n"})
        git(self.repo, "merge", "-q", "--no-ff", "-m", "merge\n\nMove-only: yes", "side")
        code, text = self.run_it()
        self.assertEqual(code, 1)
        self.assertIn("has 2 parents", text)

    def test_no_origin_main_or_a_shallow_clone_cannot_tell(self):
        self.commit(BEFORE)
        code, text = self.run_it()
        self.assertEqual(code, 2)
        self.assertIn("git fetch origin main", text)
        self.commit(MOVED)
        git(self.repo.parent, "clone", "-q", "--depth", "1", f"file://{self.repo}", "shallow")
        self.repo = self.repo.parent / "shallow"
        code, text = self.run_it()
        self.assertEqual(code, 2)
        self.assertIn("shallow clone", text)

    def test_a_marked_file_that_does_not_parse_cannot_tell(self):
        self.start()
        self.commit({"tools/new.py": "def (\n"}, "move\n\nMove-only: yes")
        code, text = self.run_it()
        self.assertEqual(code, 2)
        self.assertIn("cannot parse tools/new.py", text)


if __name__ == "__main__":
    unittest.main()
