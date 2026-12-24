#!/usr/bin/env python3
"""Tests for main_checkout_discard.py (harmonic-forge#303).

Temporary repositories and a temporary manifest naming them; the real
checkouts are never read. Most cases run `decision()`, the wired hook path.

Run: python3 tools/hooks/test_main_checkout_discard.py
"""
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import block_lane1_status_claims as hook  # noqa: E402
import main_checkout_discard as guard  # noqa: E402

DENIED = [
    "git checkout -- file.txt", "git checkout .", "git checkout -- .",
    "git checkout HEAD -- file.txt", "git restore file.txt", "git restore .",
    "git restore --staged --worktree file.txt", "git restore -SW file.txt",
    "git restore --staged --worktr file.txt", "git restore --source HEAD file.txt",
    "git restore -s HEAD file.txt", "git restore -sS file.txt", "git restore -W file.txt",
    "git reset --hard", "git reset --hard HEAD~1", "git reset -q --hard",
    "git stash", "git stash push", "git stash push -m wip", "git stash save",
    "git stash -q", "git stash -- file.txt", "git stash drop", "git stash clear",
    "git -c core.pager=cat reset --hard", "/usr/bin/git reset --hard",
    "env FOO=1 git stash", "bash -c 'git reset --hard'",
    "git status; git stash", "git status\ngit restore file.txt",
]
ALLOWED = [
    "git checkout main", "git checkout -b x", "git checkout file.txt",
    "git checkout -f", "git checkout main --", "git restore --staged file.txt",
    "git restore -S file.txt", "git restore --sta file.txt", "git restore -qS file.txt",
    "git restore --help", "git checkout -h", "git reset", "git reset --soft HEAD~1",
    "git reset --mixed", "git reset --keep HEAD", "git reset -- --hard",
    "git reset --har", "git reset --help", "git stash list", "git stash show -p",
    "git stash create", "git stash store abc", "git stash apply", "git stash pop",
    "git stash branch x", "git stash export", "git stash import abc",
    "git stash -h", "git stash push --help", "git status", "git diff -- file.txt",
    "git clean -fd", "echo git stash", "git commit -m 'git reset --hard'",
    "git --git-dir=.git reset --hard", "git --work-tree . stash",
]


_PROTOCOL = """
[project.protocol]
worktree_name = "{checkout}-lane{lane}"
l1_post_task = "l1-post"
lane_comment_task = "lane-comment"
gate_checkout_task = "gate-checkout"
lane3_begin_task = "lane3-begin"
lane3_end_task = "lane3-end"
gate_task = "check"
runs_lane3 = true
"""


def _git(cwd: Path, *args: str) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t")
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, env=env)


class _Checkouts(unittest.TestCase):
    """`main`: a listed main checkout with a linked worktree. `clone`: a main
    checkout the manifest does not name."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.main = self.home / "main"
        self.worktree = self.home / "worktree"
        self.clone = self.home / "testplan" / "clone"
        self.main.mkdir()
        _git(self.main, "init", "-q", "-b", "main")
        (self.main / "file.txt").write_text("v1\n")
        (self.main / "sub").mkdir()
        (self.main / "sub" / "f").write_text("v1\n")
        _git(self.main, "add", "-A")
        _git(self.main, "commit", "-q", "-m", "seed")
        _git(self.main, "worktree", "add", "-q", "-b", "x", str(self.worktree))
        _git(self.home, "clone", "-q", str(self.main), str(self.clone))
        manifest = self.home / "projects.toml"
        manifest.write_text(
            '[[project]]\nname = "main"\nprefix = "M"\nonboarded = true\n'
            'repo = "example/main"\naccount = "example"\n'
            f'path = "{self.main}"\nworkspace = "w"\n' + _PROTOCOL)
        patcher = unittest.mock.patch.dict(os.environ, {
            "FORGE_PROJECTS_MANIFEST": str(manifest), "HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("LANE", None)

    def refused(self, command: str, cwd: Path) -> bool:
        output = hook.decision(command, cwd).get("hookSpecificOutput", {})
        reason = output.get("permissionDecisionReason", "")
        return output.get("permissionDecision") == "deny" and "harmonic-forge#303" in reason


class MainCheckoutTests(_Checkouts):
    def test_every_denied_form_however_the_checkout_is_named(self) -> None:
        for command in DENIED:
            with self.subTest(command=command):
                self.assertTrue(self.refused(command, self.main))
                self.assertTrue(self.refused(f"cd {self.main} && {command}", self.home))
        for command in (f"git -C {self.main} reset --hard", "git -C ~/main stash",
                        f"git -C {self.home} -C main restore file.txt",
                        "cd sub && git checkout ."):
            with self.subTest(command=command):
                cwd = self.main if command.startswith("cd ") else self.home
                self.assertTrue(self.refused(command, cwd))

    def test_dash_c_decides_the_checkout(self) -> None:
        self.assertTrue(self.refused(f"git -C {self.main} reset --hard", self.worktree))
        self.assertFalse(self.refused(f"git -C {self.worktree} reset --hard", self.main))

    def test_worktree_and_unlisted_clone_are_allowed(self) -> None:
        for cwd in (self.worktree, self.clone):
            for command in DENIED:
                with self.subTest(cwd=cwd.name, command=command):
                    self.assertFalse(self.refused(command, cwd))

    def test_forms_that_discard_nothing_are_allowed(self) -> None:
        for command in ALLOWED:
            with self.subTest(command=command):
                self.assertFalse(self.refused(command, self.main))

    def test_the_outcome_ignores_lane(self) -> None:
        for lane in (None, "1", "2", "3", "bogus"):
            with self.subTest(lane=lane), unittest.mock.patch.dict(os.environ):
                if lane is not None:
                    os.environ["LANE"] = lane
                self.assertTrue(self.refused("git reset --hard", self.main))
                self.assertFalse(self.refused("git reset --hard", self.worktree))

    def test_redirections_are_not_arguments(self) -> None:
        for command in ("git stash > /dev/null", "git stash 2>/dev/null",
                        "git stash>/dev/null", "git stash 2>&1", "git reset --hard >log"):
            with self.subTest(command=command):
                self.assertTrue(self.refused(command, self.main))
        self.assertFalse(self.refused("git checkout main -- 2>/dev/null", self.main))
        self.assertFalse(self.refused("git checkout main -- > /dev/null", self.main))

    def test_unresolved_directories(self) -> None:
        self.assertFalse(self.refused('cd "$D" && git reset --hard', self.main))
        self.assertFalse(self.refused('git -C "$D" reset --hard', self.main))
        self.assertTrue(self.refused(f'd={self.main}; cd "$d" && git reset --hard', self.home))

    def test_the_refusal_names_the_form_checkout_and_remedy(self) -> None:
        reason = guard.discard_refusal(["git", "stash", "-q"], self.main)
        for part in ("`git stash -q`", str(self.main), "git worktree add"):
            self.assertIn(part, reason)

    def test_an_unreadable_manifest_or_a_git_failure_allows(self) -> None:
        self.assertFalse(self.refused("git reset --hard", self.home / "missing"))
        (self.home / "projects.toml").write_text("not = [toml")
        self.assertFalse(self.refused("git reset --hard", self.main))

    def test_the_recorded_commands_are_refused(self) -> None:
        """The seven discards found in session transcripts (the handoff)."""
        for command in (
                "git checkout -- tools/hooks/gh_argv.py",
                "git checkout -- tools/hooks/gh_argv.py tools/hooks/gh_flag_table.json",
                "git checkout -- tools/hooks/gen_gh_flag_table.py",
                "git stash -q",
                "git restore --staged --worktree frontend/package.json"):
            with self.subTest(command=command):
                self.assertTrue(self.refused(command, self.main))


if __name__ == "__main__":
    unittest.main()
