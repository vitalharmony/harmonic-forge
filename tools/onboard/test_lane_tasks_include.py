"""harmonic-forge#2264: the shared lane tasks, loaded and run through the real mise."""
from __future__ import annotations

import dataclasses
import itertools
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import forge_onboard as fo  # noqa: E402
import lane_tasks  # noqa: E402
import test_forge_onboard as onboard  # noqa: E402
import test_lane_tasks_root as root_tests  # noqa: E402

FIVE = ["gate-checkout", "l1-post", "lane-comment", "lane3-begin", "lane3-end"]
#: mise's default task folders, written out: not read from the list under test.
FOLDERS = ["mise-tasks", ".mise-tasks", ".mise/tasks", ".config/mise/tasks", "mise/tasks"]


@unittest.skipUnless(shutil.which("mise"), "mise not installed")
class Included(onboard.Base):
    """A repo whose `mise.toml` holds `check` and the include. `Base` points
    HARMONIC_FORGE_ROOT at this checkout and HOME at a folder of its own."""

    def setUp(self) -> None:
        super().setUp()
        # As under a plain shell: `mise run check` passes its own variables down.
        for name in [n for n in os.environ if n.startswith(("MISE_", "__MISE"))]:
            del os.environ[name]  # restored by Base's patch.dict
        os.environ["MISE_TRUSTED_CONFIG_PATHS"] = str(self.root)
        self.repo = self.make_repo(lane_task_names=("check",))
        fo.apply_lane_tasks(self.project(self.repo))

    def forge(self, name: str, text: str | None) -> Path:
        """A folder holding `text` as its shared file, or none."""
        shared = self.root / name / "tools" / "onboard" / "lane-tasks.toml"
        shared.parent.mkdir(parents=True)
        if text is not None:
            shared.write_text(text, encoding="utf-8")
        return self.root / name

    def own(self, task: str, body: str = 'run = "echo own"') -> None:
        with (self.repo / "mise.toml").open("a", encoding="utf-8") as handle:
            handle.write(f"\n[tasks.{task}]\n{body}\n")

    def file_task(self, name: str) -> None:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\necho file {path.name}\n", encoding="utf-8")
        path.chmod(0o755)

    def instance(self, forge: Path) -> None:
        config = self.home / ".config" / "harmonic-forge" / "instance.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(f'forge_root = "{forge}"\n', encoding="utf-8")
        os.environ.pop("HARMONIC_FORGE_ROOT", None)

    def file_sources(self) -> dict[str, str]:
        """Each file task mise finds, and the file it takes it from."""
        listed = json.loads(self.mise("tasks", "ls", "--json").stdout)
        return {t["name"]: t["source"] for t in listed if not t["source"].endswith(".toml")}

    def check(self, **protocol: object) -> fo.Check:
        project = self.project(self.repo)
        return fo.check_lane_tasks(dataclasses.replace(
            project, protocol=dataclasses.replace(project.protocol, **protocol)))

    def mise(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["mise", *args], cwd=self.repo, capture_output=True, text=True, timeout=60)

    def test_mise_loads_the_shared_file_without_a_word(self) -> None:
        """An error or an unknown field in it stops every mise command in every
        repo that includes it, so this must fail before a merge."""
        proc = self.mise("tasks", "ls", "--no-header")
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))
        self.assertEqual(sorted(line.split()[0] for line in proc.stdout.splitlines()), sorted([*FIVE, "check"]))
        self.assertEqual(sorted(lane_tasks.shared_tasks()), FIVE)

    def test_the_shared_file_needs_no_trust(self) -> None:
        text = lane_tasks.SHARED_FILE.read_text(encoding="utf-8")
        for opening in ("{{", "{%", "{#"):
            self.assertNotIn(opening, text)

    def test_a_repo_with_the_include_is_healthy(self) -> None:
        check = self.check()
        self.assertEqual((check.status, check.detail), (fo.OK, "6 declared task(s) resolve"))

    def test_a_change_in_the_shared_file_reaches_the_repo(self) -> None:
        text = lane_tasks.SHARED_FILE.read_text(encoding="utf-8")
        os.environ["HARMONIC_FORGE_ROOT"] = str(
            self.forge("changed", text.replace('echo "lane3-end: $(pwd) cleared"', "echo changed")))
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        proc = self.mise("run", "-q", "lane3-end")
        self.assertEqual((proc.returncode, proc.stdout), (0, "changed\n"), proc.stderr)
        self.assertEqual(self.check().status, fo.OK)

    def test_an_empty_or_unset_root_finds_the_file_under_home(self) -> None:
        """A symlink there, as on a machine that keeps its clones in one folder."""
        clone = self.forge("clone", lane_tasks.SHARED_FILE.read_text(encoding="utf-8"))
        self.home.mkdir(exist_ok=True)
        link = self.home / "harmonic-forge"
        link.symlink_to(clone)
        for declared in (clone, link):
            self.instance(declared)
            for empty in (False, True):
                with self.subTest(declared=declared.name, empty=empty):
                    if empty:
                        os.environ["HARMONIC_FORGE_ROOT"] = ""
                    self.assertEqual(self.check().status, fo.OK, self.check().detail)

    def test_no_forge_root_anywhere_fails_as_the_tasks_do(self) -> None:
        self.forge("home/harmonic-forge", lane_tasks.SHARED_FILE.read_text(encoding="utf-8"))
        del os.environ["HARMONIC_FORGE_ROOT"]
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.assertIn("no forge root", self.mise("run", "-q", "lane3-begin").stderr)
        check = self.check()
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("no forge root is set", check.detail)

    def test_a_root_in_the_repos_own_env_is_named_not_called_a_local_version(self) -> None:
        forge = self.forge("other", lane_tasks.SHARED_FILE.read_text(encoding="utf-8"))
        with (self.repo / "mise.toml").open("a", encoding="utf-8") as handle:
            handle.write(f'\n[env]\nHARMONIC_FORGE_ROOT = "{forge}"\n')
        check = self.check()
        self.assertEqual(check.status, fo.WARN)
        self.assertIn(f"lane3-end (from {forge.resolve()}/tools/onboard/lane-tasks.toml)", check.detail)

    def test_a_missing_shared_file_fails_and_is_named(self) -> None:
        forge = self.forge("no file", None)
        os.environ["HARMONIC_FORGE_ROOT"] = str(forge)
        check = self.check()
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn(f"not there: {forge}/tools/onboard/lane-tasks.toml", check.detail)

    def test_a_missing_shared_file_fails_when_the_repo_has_its_own_five(self) -> None:
        for task in FIVE:
            self.own(task)
        os.environ["HARMONIC_FORGE_ROOT"] = str(self.forge("no file", None))
        for listed in ([], FIVE):
            with self.subTest(listed=bool(listed)):
                check = self.check(lane_task_overrides=listed)
                self.assertEqual(check.status, fo.FAIL)
                self.assertIn("not there", check.detail)

    def test_a_forge_root_the_include_does_not_use_fails_and_is_named(self) -> None:
        """An include reads no instance.toml: the tasks would come from an older
        clone at ~/harmonic-forge, or from nowhere."""
        text = lane_tasks.SHARED_FILE.read_text(encoding="utf-8")
        forge = self.forge("elsewhere", text)
        self.instance(forge)
        for clone in (False, True):
            if clone:
                self.forge("home/harmonic-forge", text)
            with self.subTest(clone=clone):
                check = self.check()
                self.assertEqual(check.status, fo.FAIL)
                self.assertIn(f"is {forge}; set HARMONIC_FORGE_ROOT", check.detail)
        os.environ["HARMONIC_FORGE_ROOT"] = str(forge)
        self.assertEqual(self.check().status, fo.OK)

    def test_a_forge_root_the_include_uses_is_healthy(self) -> None:
        self.instance(self.forge("home/harmonic-forge", lane_tasks.SHARED_FILE.read_text(encoding="utf-8")))
        self.assertEqual(self.check().status, fo.OK, self.check().detail)

    def test_an_untrusted_repo_is_told_to_trust_it(self) -> None:
        # mise trusts every repo when a variable says it runs in CI, so keep only these.
        for name in set(os.environ) - {"PATH", "HOME", "HARMONIC_FORGE_ROOT"}:
            del os.environ[name]  # restored by Base's patch.dict
        check = self.check()
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("mise trust", check.detail)

    def test_a_repos_file_tasks_stay_and_win(self) -> None:
        for n, folder in enumerate(FOLDERS):
            with self.subTest(folder):
                name = f"in-{n}"
                self.file_task(f"{folder}/{name}")
                proc = self.mise("run", "-q", name)
                self.assertEqual(proc.stdout, f"file {name}\n", proc.stderr)
        self.file_task("mise-tasks/lane3-begin")
        proc = self.mise("run", "-q", "lane3-begin")
        self.assertEqual(proc.stdout, "file lane3-begin\n", proc.stderr)
        self.assertIn("shared file: lane3-begin (from ", self.check().detail)

    def test_the_include_changes_no_file_task(self) -> None:
        """One name in two folders: the include keeps mise's own choice."""
        pairs = {f"pair-{n}": pair for n, pair in enumerate(itertools.combinations(FOLDERS, 2))}
        for name, pair in pairs.items():
            for folder in pair:
                self.file_task(f"{folder}/{name}")
        included = self.file_sources()
        mise = self.repo / "mise.toml"
        mise.write_text(mise.read_text(encoding="utf-8").replace(lane_tasks.INCLUDE, ""), encoding="utf-8")
        self.assertEqual(set(included), set(pairs))
        self.assertEqual(included, self.file_sources())

    def test_apply_agrees_with_the_check_about_file_tasks(self) -> None:
        (self.repo / "mise.toml").write_text(lane_tasks.INCLUDE, encoding="utf-8")
        self.file_task("mise-tasks/check")
        self.file_task("mise-tasks/session-close")
        project = self.project(self.repo)
        project = dataclasses.replace(project, protocol=dataclasses.replace(
            project.protocol, lane3_end_task="session-close"))
        self.assertEqual(fo.check_lane_tasks(project).status, fo.OK, fo.check_lane_tasks(project).detail)
        self.assertEqual([c.status for c in fo.apply_lane_tasks(project)], [fo.OK])

    def test_a_shared_file_mise_cannot_read_fails_and_is_named(self) -> None:
        text = lane_tasks.SHARED_FILE.read_text(encoding="utf-8")
        for name, broken in (("syntax", text + "[oops\n"), ("field", text + 'nonsense = "x"\n')):
            with self.subTest(name):
                os.environ["HARMONIC_FORGE_ROOT"] = str(self.forge(name, broken))
                check = self.check()
                self.assertEqual(check.status, fo.FAIL)
                self.assertIn("lane-tasks.toml", check.detail)

    def test_an_unlisted_local_copy_warns_and_a_listed_one_does_not(self) -> None:
        self.own("lane3-begin")
        proc = self.mise("run", "-q", "lane3-begin")
        self.assertEqual(proc.stdout, "own\n", proc.stderr)
        check = self.check()
        self.assertEqual(check.status, fo.WARN)
        self.assertIn(f"shared file: lane3-begin (from {self.repo.resolve()}/mise.toml);", check.detail)
        self.assertEqual(self.check(lane_task_overrides=["lane3-begin"]).status, fo.OK)

    def test_a_local_table_with_no_run_is_a_local_version(self) -> None:
        """mise lays it over the shared task and still names the shared file."""
        self.own("lane-comment", 'usage = \'arg "<file>"\'')
        self.assertEqual(self.mise("run", "-q", "lane-comment", "--", "--issue", "1").returncode, 1)
        for listed in ([], ["lane-comment"]):
            with self.subTest(listed=listed):
                check = self.check(lane_task_overrides=listed)
                self.assertEqual(check.status, fo.WARN)
                self.assertIn("lane-comment", check.detail)

    def test_such_a_table_counts_in_every_config_file_mise_merges(self) -> None:
        for name in ("mise.local.toml", ".mise.toml"):
            with self.subTest(name):
                path = self.repo / name
                path.write_text('[tasks.lane-comment]\nusage = \'arg "<file>"\'\n', encoding="utf-8")
                self.assertEqual(self.mise("run", "-q", "lane-comment", "--", "--issue", "1").returncode, 1)
                check = self.check()
                self.assertEqual(check.status, fo.WARN)
                self.assertIn(str(path.resolve()), check.detail)
                path.unlink()

    def test_a_listed_lane_comment_must_still_pass_arguments_through(self) -> None:
        self.own("lane-comment")
        check = self.check(lane_task_overrides=["lane-comment"])
        self.assertEqual(check.status, fo.WARN)
        self.assertIn("not the standard task text", check.detail)

    def test_a_renamed_task_is_named_not_blamed_on_the_shared_file(self) -> None:
        check = self.check(lane3_end_task="session-close")
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("session-close (shared as lane3-end)", check.detail)
        self.own("session-close")
        self.assertEqual(self.check(lane3_end_task="session-close").status, fo.OK)

    def test_a_missing_check_task_does_not_blame_the_shared_file(self) -> None:
        mise = self.repo / "mise.toml"
        mise.write_text(lane_tasks.INCLUDE, encoding="utf-8")
        check = self.check()
        self.assertEqual((check.status, check.detail), (fo.FAIL, "declared but absent: check (check_task)"))

    def test_mise_not_there_fails_rather_than_passing(self) -> None:
        with mock.patch.object(fo.subprocess, "run", side_effect=FileNotFoundError("mise")):
            check = self.check()
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("could not list", check.detail)

    def test_every_argument_arrives_as_typed(self) -> None:
        helper = root_tests.TC3RunTimeRoot()
        forge = self.forge("stub", lane_tasks.SHARED_FILE.read_text(encoding="utf-8"))
        helper.real_forge(forge)
        os.environ["HARMONIC_FORGE_ROOT"] = str(forge)
        (self.repo / "f1").write_text("", encoding="utf-8")
        typed = ["--file", "it's", 'say "hi"', "*", "f?", "$HOME", "`id`", "$(id)", "a  b", "", "two\nlines",
                 "back\\slash", "--dry-run"]
        for task in ("l1-post", "lane-comment"):
            with self.subTest(task):
                proc = self.mise("run", "-q", task, "--", *typed)
                self.assertIn(f"ARGS {typed}", proc.stdout.splitlines(), proc.stderr)


if __name__ == "__main__":
    unittest.main()
