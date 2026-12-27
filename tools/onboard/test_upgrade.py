#!/usr/bin/env python3
"""Tests for `upgrade` (harmonic-forge#1536), on the scratch install `doctor` is tested with.

The forge clone holds two more releases, v0.9.0 and v0.10.0, each with the real
onboarding code. No case touches the real forge checkout or the network.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from _scratch_doctor import CODE, DoctorCase  # noqa: E402

OLD, NEW, BARE = "v0.9.0", "v0.10.0", "v0.4.0"


class UpgradeCase(DoctorCase):
    def setUp(self) -> None:
        super().setUp()
        self.git("switch", "-q", "main", cwd=self.forge)
        for part in CODE:
            shutil.copytree(self.code / part, self.forge / part, symlinks=True, dirs_exist_ok=True)
        self.release(OLD, "first new release")
        self.release(NEW, "a rule was added")
        self.git("switch", "-q", "--detach", OLD, cwd=self.forge)
        self.record = self.forge / ".git" / "forge-previous-tag"

    def release(self, tag: str, subject: str) -> None:
        """A release whose `doctor` first names itself, pushed to origin."""
        path = self.forge / "tools/onboard/doctor.py"
        text = (self.code / "tools/onboard/doctor.py").read_text(encoding="utf-8")
        start = 'if __name__ == "__main__":\n'
        self.assertEqual(text.count(start), 1)
        path.write_text(text.replace(start, f'{start}    print("doctor of {tag}", flush=True)\n'), encoding="utf-8")
        self.git("add", "tools", "schemas", cwd=self.forge)
        self.git("commit", "-qm", subject, cwd=self.forge)
        self.git("tag", tag, cwd=self.forge)
        self.git("push", "-q", str(self.forge_origin), "main", tag, cwd=self.forge)

    def upgrade(self, *args: str, cwd: Path | None = None, script: Path | None = None,
                **env: str) -> subprocess.CompletedProcess:
        script = script or self.forge / "tools/onboard/upgrade.py"
        return subprocess.run([sys.executable, str(script), *args], cwd=cwd or self.app, env={**self.env, **env},
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, check=False)

    def refs(self) -> str:
        """HEAD and the tags: a fetch may move origin's own branch refs."""
        return self.git("rev-parse", "HEAD", cwd=self.forge) + self.git("for-each-ref", "refs/tags", cwd=self.forge)

    def refused(self, *args: str, code: int = 2, **kwargs) -> str:
        """The command fails with `code`, prints nothing to stdout that says it moved, and every file stays."""
        before = self.tree()
        proc = self.upgrade(*args, **kwargs)
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        self.assertNotIn("now at", proc.stdout)
        self.assertEqual(self.tree(), before)
        return proc.stderr

    def at(self) -> str:
        return self.git("describe", "--tags", "--exact-match", cwd=self.forge).strip()


class Moves(UpgradeCase):
    def test_it_goes_to_the_newest_release_and_back(self) -> None:
        proc = self.upgrade()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual((self.at(), self.record.read_text(encoding="utf-8")), (NEW, f"{OLD}\n"))
        self.assertEqual(self.git("branch", "--show-current", cwd=self.forge), "")
        self.assertIn(f"current: {OLD}\ntarget: {NEW}\nadded:\n  a rule was added\nnow at {NEW}\n", proc.stdout)
        self.assertIn(f"doctor of {NEW}\nErrors (0)", proc.stdout)
        self.assertNotIn(f"doctor of {OLD}", proc.stdout)
        last = proc.stdout.splitlines()[-1]
        self.assertEqual(last, f"to go back: python3 {self.forge}/tools/onboard/upgrade.py {OLD} --repo {self.app}")
        back = subprocess.run([sys.executable, *last.split()[4:]], cwd=self.tmp, env=self.env, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, check=False)
        self.assertEqual(back.returncode, 0, back.stdout + back.stderr)
        self.assertEqual((self.at(), self.record.read_text(encoding="utf-8")), (OLD, f"{NEW}\n"))
        self.assertIn("removed:\n  a rule was added\n", back.stdout)
        self.assertIn(f"doctor of {OLD}\n", back.stdout)

    def test_it_relinks_the_launchers(self) -> None:
        link = self.bin / "lane1"
        link.unlink()
        proc = self.upgrade()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(link.resolve(), (self.forge / "tools/lane/lane1").resolve())

    def test_a_failed_doctor_is_exit_1_and_still_names_the_way_back(self) -> None:
        self.overlay(extra='min_version = "v9.0.0"\n')
        proc = self.upgrade()
        self.assertEqual((proc.returncode, self.at()), (1, NEW), proc.stdout + proc.stderr)
        self.assertTrue(proc.stdout.splitlines()[-1].startswith("to go back: "))

    def test_a_release_that_only_origin_has_is_fetched(self) -> None:
        self.git("tag", "-d", NEW, cwd=self.forge)
        proc = self.upgrade(NEW)
        self.assertEqual((proc.returncode, self.at()), (0, NEW), proc.stdout + proc.stderr)

    def test_the_current_release_is_nothing_to_do(self) -> None:
        before = self.tree()
        proc = self.upgrade(OLD, "--verify-only")
        self.assertEqual((proc.returncode, proc.stdout), (0, f"already at {OLD}\n"), proc.stderr)
        self.assertEqual(self.tree(), before)

    def test_a_second_run_finishes_what_the_first_could_not(self) -> None:
        link = self.bin / "lane1"
        link.unlink()
        link.write_text("the adopter's own\n", encoding="utf-8")
        for _ in range(2):  # nothing repaired yet: still a failure the second time
            proc = self.upgrade()
            self.assertEqual((proc.returncode, self.at()), (1, NEW), proc.stdout + proc.stderr)
        link.unlink()
        proc = self.upgrade()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"already at {NEW}\n", proc.stdout)
        self.assertIn(f"doctor of {NEW}\nErrors (0)", proc.stdout)
        self.assertEqual(link.resolve(), (self.forge / "tools/lane/lane1").resolve())

    def test_a_branch_named_like_the_release_is_not_taken(self) -> None:
        self.git("branch", NEW, BARE, cwd=self.forge)
        proc = self.upgrade()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.at(), NEW)

    def test_a_failing_checkout_hook_does_not_hide_the_move(self) -> None:
        hook = self.forge / ".git/hooks/post-checkout"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\necho hook-problem >&2\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        proc = self.upgrade()
        self.assertEqual((self.at(), self.record.read_text(encoding="utf-8")), (NEW, f"{OLD}\n"))
        self.assertIn("hook-problem", proc.stderr)
        self.assertIn(f"the checkout did move to {NEW}", proc.stderr)
        self.assertIn(f"doctor of {NEW}\n", proc.stdout)
        self.assertTrue(proc.stdout.splitlines()[-1].startswith("to go back: "))

    def test_the_record_is_right_from_the_moment_head_moves(self) -> None:
        self.record.write_text(f"{BARE}\n", encoding="utf-8")
        seen = self.tmp / "record-at-the-switch"
        hook = self.forge / ".git/hooks/post-checkout"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ncp '{self.record}' '{seen}'\n", encoding="utf-8")
        hook.chmod(0o755)
        proc = self.upgrade()
        self.assertEqual((proc.returncode, self.at()), (0, NEW), proc.stdout + proc.stderr)
        self.assertEqual(seen.read_text(encoding="utf-8"), f"{OLD}\n")

    def test_a_relative_repo_under_mise_is_the_callers(self) -> None:
        proc = self.upgrade("--repo", "app", cwd=self.forge, MISE_TASK_NAME="upgrade",
                            MISE_ORIGINAL_CWD=str(self.app.parent))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("python3 not checked: mise run puts its pinned python first", proc.stdout)
        self.assertIn(f"--repo {self.app}", proc.stdout.splitlines()[-1])


class VerifyOnly(UpgradeCase):
    def test_it_reports_and_writes_nothing(self) -> None:
        before = self.tree()
        proc = self.upgrade("--verify-only")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, f"current: {OLD}\ntarget: {NEW}\nadded:\n  a rule was added\n")
        self.assertEqual(self.tree(), before)

    def test_a_release_not_fetched_yet_is_named_and_not_fetched(self) -> None:
        self.git("tag", "-d", NEW, cwd=self.forge)
        before = self.tree()
        proc = self.upgrade("--verify-only")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"target: {NEW}\n{NEW} is not in this clone yet", proc.stdout)
        self.assertEqual(self.tree(), before)


class Refusals(UpgradeCase):
    def test_tracked_changes(self) -> None:
        (self.forge / "README.md").write_text("edited\n", encoding="utf-8")
        said = self.refused()
        self.assertIn("uncommitted changes", said)
        self.assertIn("README.md", said)

    def test_a_branch_names_origins_newest_release(self) -> None:
        self.git("switch", "-q", "main", cwd=self.forge)
        self.git("tag", "-d", NEW, cwd=self.forge)  # a stale clone: only origin has it
        said = self.refused()
        self.assertIn("is on branch main", said)
        self.assertIn(f"switch --detach {NEW}", said)

    def test_a_commit_with_no_release_tag(self) -> None:
        self.commit(self.forge, "local work")
        self.assertIn("no release tag", self.refused())
        self.git("tag", "v0.9.1", cwd=self.forge)
        self.assertIn("v0.9.1, which origin has not released", self.refused())

    def test_a_local_tag_that_is_not_origins_release(self) -> None:
        self.commit(self.forge, "local work")
        self.git("tag", "-d", NEW, cwd=self.forge)
        self.git("tag", NEW, cwd=self.forge)
        before = self.refs()
        proc = self.upgrade()
        self.assertEqual((proc.returncode, self.refs(), proc.stdout), (1, before, ""), proc.stderr)
        self.assertIn("git fetch failed", proc.stderr)
        self.assertIn(NEW, proc.stderr)

    def test_a_repo_that_is_not_an_app_checkout(self) -> None:
        plain = self.tmp / "plain"
        plain.mkdir()
        lane = self.tmp / "forge-lane"
        self.git("worktree", "add", "-q", "--detach", str(lane), cwd=self.forge)
        for repo, says in ((plain, "not in a git checkout"), (self.forge, "forge checkout itself"),
                           (self.forge / "tools", "forge checkout itself"), (lane, "forge checkout itself")):
            with self.subTest(repo=repo):
                self.assertIn(says, self.refused("--repo", str(repo)))

    def test_a_name_that_is_no_release(self) -> None:
        self.assertIn("not a release tag of the form", self.refused("main"))
        self.assertIn(f"origin has no release v9.9.9; the newest is {NEW}", self.refused("v9.9.9"))

    def test_a_release_without_this_command(self) -> None:
        for flags in ((), ("--verify-only",)):
            with self.subTest(flags=flags):
                before = self.refs()
                proc = self.upgrade(BARE, *flags)
                self.assertEqual((proc.returncode, self.refs()), (2, before))
                self.assertIn(f"switch --detach {BARE}", proc.stderr)
                self.assertFalse(self.record.exists())

    def test_a_copy_outside_the_installed_checkout(self) -> None:
        said = self.refused(script=self.code / "tools/onboard/upgrade.py")
        self.assertIn(f"run {self.forge}/tools/onboard/upgrade.py", said)

    def test_an_origin_that_cannot_be_read_is_exit_1(self) -> None:
        shutil.rmtree(self.forge_origin)
        self.assertIn("git ls-remote failed", self.refused(code=1))

    def test_a_failed_switch_says_so_and_stays(self) -> None:
        self.git("switch", "-q", "main", cwd=self.forge)
        (self.forge / "blocker").write_text("new in the release\n", encoding="utf-8")
        self.git("add", "blocker", cwd=self.forge)
        self.release("v0.11.0", "adds a file")
        self.git("switch", "-q", "--detach", OLD, cwd=self.forge)
        (self.forge / "blocker").write_text("the adopter's own\n", encoding="utf-8")  # untracked: not seen as dirty
        for before in (None, f"{BARE}\n"):
            with self.subTest(before=before):
                if before:
                    self.record.write_text(before, encoding="utf-8")
                proc = self.upgrade()
                self.assertEqual((proc.returncode, self.at()), (1, OLD), proc.stdout)
                self.assertIn("git switch failed", proc.stderr)
                self.assertIn("blocker", proc.stderr)
                self.assertEqual(self.record.read_text(encoding="utf-8"), f"{OLD}\n")


if __name__ == "__main__":
    unittest.main()
