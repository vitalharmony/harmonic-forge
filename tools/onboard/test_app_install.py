#!/usr/bin/env python3
"""Tests for `app_install` (harmonic-forge#1535), on the scratch install `test_doctor.py` uses.

No case prints the environment, and none reaches the network.
"""
from __future__ import annotations

import json
import re
import resource
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import app_install
import manifest
import manifest_overlay
from _scratch_doctor import DoctorCase
from test_quickstart_text import SETTINGS

SCHEMA = ROOT / "schemas" / "gate-adapter.schema.json"
POINTER = "rules/universal-agent.md"
#: Spelled out, never read from the code: a key dropped there must fail here.
LEFT_BEHIND = ("path", "worktree_dir", "token_exception", "board_path", "audience", "opt_out")


class InstallCase(DoctorCase):
    def setUp(self) -> None:
        super().setUp()
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"  # `tree` covers the code copy too
        self.config = self.app / ".claude" / "forge.toml"
        self.adapter = self.app / ".claude" / "gate-adapter.json"
        # A fresh app repo: nothing registers it, no lane worktree, no launcher linked.
        self.config.unlink()
        self.config.parent.rmdir()
        self.register(lane_slots=None)
        for lane in (self.lane2, self.lane3):
            self.git("worktree", "remove", str(lane), cwd=self.app)
        for link in self.bin.iterdir():
            link.unlink()

    def run_it(self, *args: str | bytes, cwd: Path | None = None, largest: int | None = None,
               **env: str) -> subprocess.CompletedProcess:
        """`largest`: a write past this many bytes in one file fails, as a full disk's does."""
        def limit() -> None:
            resource.setrlimit(resource.RLIMIT_FSIZE, (largest, resource.getrlimit(resource.RLIMIT_FSIZE)[1]))
        return subprocess.run([sys.executable, str(self.code / "tools/onboard/app_install.py"), *args],
                              cwd=cwd or self.app, env={**self.env, **env}, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, check=False,
                              preexec_fn=None if largest is None else limit)

    def installs(self, *args: str, **kwargs) -> str:
        proc = self.run_it(*args, **kwargs)
        self.assertEqual((proc.returncode, proc.stderr), (0, ""), proc.stdout)
        return proc.stdout

    def refuses(self, *args: str | bytes, says: str, **kwargs) -> None:
        """Exit 2, one line naming why, and not one byte changed."""
        before = self.tree()
        proc = self.run_it(*args, **kwargs)
        self.assertEqual((proc.returncode, proc.stdout), (2, ""), proc.stderr)
        self.assertIn(says, proc.stderr)
        self.assertEqual(self.tree(), before)

    def app_entry(self, extra: str = "", protocol: str = "", path: Path | None = None) -> dict:
        """Register the app in projects.toml with these extra keys; the parsed entry."""
        with self.manifest.open("a", encoding="utf-8") as handle:
            handle.write(f'[[project]]\nname = "app"\nprefix = "Z"\nrepo = "acme/app"\naccount = "acme"\n'
                         f'path = "{path or self.app}"\n{extra}{protocol}[accounts.acme]\nlane_slots = false\n')
        return manifest.raw_entries(self.manifest)[-1]


class Fresh(InstallCase):
    def test_a_fresh_repo_ends_installed_and_doctor_is_clean(self) -> None:
        out = self.installs("--prefix", "Z")
        self.assertIn("Errors (0)", out)
        self.assertEqual(self.doctor()[0], 0)
        self.assertEqual(tomllib.loads(self.config.read_text(encoding="utf-8")),
                         {"project": {"name": "app", "prefix": "Z", "repo": "acme/app", "account": "acme"}})
        loaded = manifest_overlay.project_for_checkout(self.app, self.manifest)
        self.assertEqual((loaded.repo, loaded.prefix, loaded.checkout), ("acme/app", "Z", self.app))
        self.assertIn(POINTER, (self.app / "CLAUDE.md").read_text(encoding="utf-8"))
        self.assertFalse((self.app / "AGENTS.md").exists())
        self.assertEqual(json.loads(self.adapter.read_text(encoding="utf-8")),
                         {"$schema": json.loads(SCHEMA.read_text(encoding="utf-8"))["$id"]})
        self.assertTrue(self.lane2.is_dir() and self.lane3.is_dir())
        self.assertIn("Commit these to the repo: .claude/forge.toml .claude/gate-adapter.json CLAUDE.md\n", out)
        self.assertNotIn("Keep this repo's entry", out)

    def test_a_second_run_changes_nothing(self) -> None:
        self.installs("--prefix", "Z")
        before = self.tree()
        out = self.installs()  # no --prefix: the repo is registered now
        self.assertEqual(self.tree(), before)
        self.assertNotIn("Commit these", out)

    def test_a_second_run_with_other_values_leaves_the_file_and_says_so(self) -> None:
        self.installs("--prefix", "Z")
        before = self.tree()
        for flags in (("--prefix", "Z", "--name", "app"), ("--prefix", "Q"), ("--prefix", "Z", "--name", "other")):
            with self.subTest(flags=flags):
                self.assertIn("already there, not read or changed", self.installs(*flags))
                self.assertEqual(self.tree(), before)
        self.refuses("--migrate", says="no entry for acme/app to migrate")

    def test_from_a_lane_worktree_it_writes_to_the_main_checkout(self) -> None:
        self.git("worktree", "add", "-q", "--detach", str(self.lane2), cwd=self.app)
        self.installs("--prefix", "Z", cwd=self.lane2, LANE="2")
        self.assertTrue(self.config.is_file())
        self.assertFalse((self.lane2 / ".claude").exists())

    def test_the_callers_own_manifest_and_git_variables_are_ignored(self) -> None:
        stale = self.tmp / "callers-own.toml"
        stale.write_text('[[project]]\nname = "app"\nprefix = "Z"\nrepo = "acme/app"\naccount = "acme"\n'
                         f'path = "{self.app}"\n', encoding="utf-8")
        self.installs("--prefix", "Z", GIT_DIR=str(self.forge / ".git"), GIT_INDEX_FILE=str(self.tmp / "none"))
        self.assertTrue(self.config.is_file())
        self.assertFalse((self.tmp / "none").exists())
        for lane in (self.lane2, self.lane3):  # a leaked index leaves every file staged as deleted
            self.assertEqual(self.git("status", "--short", cwd=lane), "")

    def test_a_failed_doctor_is_exit_1_with_the_files_in_place(self) -> None:
        self.instance("", overlay="")
        proc = self.run_it("--prefix", "Z")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertTrue(self.config.is_file())

    def test_the_quickstarts_settings_lines_let_the_install_pass(self) -> None:
        settings = self.conf / "harmonic-forge" / "instance.toml"
        settings.unlink()
        settings.parent.rmdir()
        self.assertEqual(self.run_it("--prefix", "Z").returncode, 1)  # the gap the lines close
        for text in ('lane_hook_overlay = "none"\n', 'lane_hook_overlay = "none"\n# mine\n'):
            subprocess.run(["bash", "-ec", "\n".join(SETTINGS)], cwd=self.app, env=self.env, check=True)
            self.installs()
            settings.write_text(settings.read_text(encoding="utf-8") + "# mine\n", encoding="utf-8")
        self.assertEqual(settings.read_text(encoding="utf-8"), 'lane_hook_overlay = "none"\n# mine\n# mine\n')

    def test_a_failed_install_step_is_exit_1_though_doctor_passes(self) -> None:
        self.installs("--prefix", "Z")
        # The installer refuses a launcher linked elsewhere; a stub doctor isolates its exit code.
        (self.code / "tools/onboard/doctor.py").write_text(
            "MIN_PYTHON = (3, 12)\n", encoding="utf-8")
        (self.bin / "lane1").unlink()
        (self.bin / "lane1").write_text("mine\n", encoding="utf-8")
        self.assertEqual(self.run_it().returncode, 1)

    def test_a_failed_fetch_does_not_claim_nothing_was_written(self) -> None:
        stub = self.stubs / "git"  # `ls-remote` still answers, so the dry run passes
        text = stub.read_text(encoding="utf-8")
        self.assertEqual(text.count('case "$*" in'), 1)
        stub.write_text(text.replace('case "$*" in', 'case "$*" in\n*"fetch "*) echo early EOF >&2; exit 128;;'),
                        encoding="utf-8")
        proc = self.run_it("--prefix", "Z")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("launchers and worktrees: FAILED: git fetch", proc.stdout)
        self.assertNotIn("nothing was written", proc.stdout)


class FailedWrites(InstallCase):
    """A write that fails leaves whole files only, and a rerun finishes the job."""

    def fails(self, largest: int, committed: str) -> None:
        proc = self.run_it("--prefix", "Z", largest=largest)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn(f"Commit these to the repo: {committed}\n", proc.stdout)
        self.assertIn("FAILED: ", proc.stdout)

    def test_the_first_write_failing_is_exit_2_with_no_file(self) -> None:
        proc = self.run_it("--prefix", "Z", largest=10)
        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertFalse(self.config.exists())

    def test_a_cut_off_slot_is_removed_and_the_rerun_writes_it(self) -> None:
        self.fails(80, ".claude/forge.toml")
        self.assertFalse(self.adapter.exists())
        self.installs()
        self.assertIn("$schema", json.loads(self.adapter.read_text(encoding="utf-8")))

    def test_a_cut_off_pointer_leaves_the_entrypoint_as_it_was(self) -> None:
        entry = self.app / "CLAUDE.md"
        entry.write_text("# Mine\n" * 20, encoding="utf-8")
        self.fails(300, ".claude/forge.toml .claude/gate-adapter.json")
        self.assertEqual(entry.read_text(encoding="utf-8"), "# Mine\n" * 20)
        self.installs()
        self.assertEqual(entry.read_text(encoding="utf-8").count("## Harmonic Forge"), 1)


class Refusals(InstallCase):
    def test_a_new_repo_needs_a_prefix(self) -> None:
        self.refuses(says="pass --prefix")
        self.refuses("--prefix", "ZZ", says="single letter")
        for letter in "Ll":
            self.refuses("--prefix", letter, says="never L")

    def test_a_taken_prefix_or_name_is_refused_in_any_case(self) -> None:
        self.refuses("--prefix", "f", says="already uses the prefix 'f'")
        self.refuses("--prefix", "Z", "--name", "Filler", says="already uses the name 'Filler'")

    def test_an_owner_projects_toml_names_must_register_there(self) -> None:
        with self.manifest.open("a", encoding="utf-8") as handle:
            handle.write('[accounts.Acme]\nlane_slots = false\n')
        self.refuses("--prefix", "Z", says="already names the account acme")

    def test_an_origin_with_no_main_is_refused_before_any_write(self) -> None:
        self.git("branch", "-m", "main", "trunk", cwd=self.app_origin)
        self.refuses("--prefix", "Z", says="origin has no main branch")

    def test_no_checkout_no_origin_and_no_main_worktree(self) -> None:
        self.refuses("--prefix", "Z", "--repo", str(self.home), says="not a folder inside a git checkout")
        (self.app / "README.md").write_text("# App\n", encoding="utf-8")
        for wrong in ("other-app", "README.md"):  # never the repo around it
            self.refuses("--prefix", "Z", "--repo", wrong, says="not a folder inside a git checkout")
        bare = self.tmp / "bare-tree"
        self.git("worktree", "add", "-q", "--detach", str(bare), cwd=self.app_origin)
        self.refuses("--prefix", "Z", "--repo", str(bare), says="names no main worktree")
        self.git("remote", "remove", "origin", cwd=self.app)
        self.refuses("--prefix", "Z", says="no origin remote")

    def test_a_linked_claude_folder_is_refused(self) -> None:
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (self.app / ".claude").symlink_to(elsewhere)
        self.refuses("--prefix", "Z", says="is not a real folder")

    def test_a_folder_projects_toml_gives_to_another_repo(self) -> None:
        self.manifest.write_text(self.manifest.read_text(encoding="utf-8").replace("/filler", str(self.app), 2)
                                 .replace(f"filler{self.app}", "filler/filler"), encoding="utf-8")
        self.refuses("--prefix", "Z", says="registers filler/filler at")

    def test_a_value_toml_cannot_hold_is_refused(self) -> None:
        for name in ("a\x7fb", b"a\xffb"):
            self.refuses("--prefix", "Z", "--name", name, says="cannot write these values as TOML")
        deep: dict = {}
        for _ in range(1100):
            deep = {"n": deep}
        for value in (1 << 16000, deep):
            with self.assertRaises(app_install.Refused):
                app_install.render({"name": "app", "value": value})

    def test_a_read_only_entrypoint_is_refused_before_any_write(self) -> None:
        (self.app / "CLAUDE.md").write_text("# Mine\n", encoding="utf-8")
        (self.app / "CLAUDE.md").chmod(0o444)
        self.refuses("--prefix", "Z", says="is read-only")

    def test_a_slot_that_is_a_link_to_nothing_is_refused(self) -> None:
        self.adapter.parent.mkdir()
        self.adapter.symlink_to("gone.json")
        self.refuses("--prefix", "Z", says="a link to nothing")
        self.adapter.unlink()
        self.adapter.write_text('{"residue_sweep": ', encoding="utf-8")
        self.refuses("--prefix", "Z", says="is not valid JSON")


class Entrypoints(InstallCase):
    def test_the_pointer_names_every_place_a_forge_root_comes_from(self) -> None:
        for place in (b"$HARMONIC_FORGE_ROOT", b"`forge_root`", b"instance.toml", b"`lane1`"):
            self.assertIn(place, app_install.SECTION)

    def test_a_pointer_already_there_is_not_repeated(self) -> None:
        text = f"# Mine\n\nSee `harmonic-forge/{POINTER}`."
        (self.app / "CLAUDE.md").write_text(text, encoding="utf-8")
        self.assertIn("CLAUDE.md: rules pointer already there", self.installs("--prefix", "Z"))
        self.assertEqual((self.app / "CLAUDE.md").read_text(encoding="utf-8"), text)

    def test_a_pointer_that_another_run_just_added_is_not_repeated(self) -> None:
        entry = self.app / "CLAUDE.md"
        entry.write_bytes(b"# Mine\n")
        for _ in range(2):  # two runs that both planned before either wrote
            app_install.append(entry, b"\n" + app_install.SECTION)
        self.assertEqual(entry.read_bytes(), b"# Mine\n\n" + app_install.SECTION)

    def test_each_entrypoint_keeps_its_text_and_gains_one_section(self) -> None:
        (self.app / "CLAUDE.md").write_bytes(b"# Mine\nno newline \xff")  # not UTF-8, and still kept
        (self.app / "AGENTS.md").write_bytes(b"# Agents\n")
        self.installs("--prefix", "Z")
        for name, start in (("CLAUDE.md", b"# Mine\nno newline \xff\n\n## "), ("AGENTS.md", b"# Agents\n\n## ")):
            data = (self.app / name).read_bytes()
            self.assertTrue(data.startswith(start), data)
            self.assertEqual(data.count(POINTER.encode()), 1)

    def test_the_entrypoints_in_the_claude_folder_are_found(self) -> None:
        (self.app / ".claude").mkdir()
        (self.app / ".claude/AGENTS.md").write_text("# Agents\n", encoding="utf-8")
        self.installs("--prefix", "Z")
        # A new CLAUDE.md at the root would stop Claude Code reading the repo's own file.
        self.assertFalse((self.app / "CLAUDE.md").exists())
        for name in (".claude/CLAUDE.md", "AGENTS.md"):
            (self.app / name).write_text("# Mine\n", encoding="utf-8")
        self.installs()
        for name in (".claude/CLAUDE.md", "AGENTS.md", ".claude/AGENTS.md"):
            self.assertEqual((self.app / name).read_text(encoding="utf-8").count(POINTER), 1, name)

    def test_two_names_for_one_file_are_edited_once(self) -> None:
        (self.app / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
        (self.app / "CLAUDE.md").symlink_to("AGENTS.md")
        self.git("add", "-A", cwd=self.app)
        out = self.installs("--prefix", "Z")
        self.assertTrue((self.app / "CLAUDE.md").is_symlink())
        # Adding exactly the files the command names leaves nothing changed behind.
        named = re.search(r"^Commit these to the repo: (.+)$", out, re.MULTILINE).group(1).split()
        self.assertEqual(len(named), len(set(named)), named)
        self.git("add", *named, cwd=self.app)
        self.assertEqual(self.git("diff", "--name-only", cwd=self.app).strip(), "")
        self.assertEqual((self.app / "AGENTS.md").read_text(encoding="utf-8").count("## Harmonic Forge"), 1)

    def test_a_link_out_of_the_repo_is_refused(self) -> None:
        outside = self.tmp / "shared.md"
        outside.write_text("shared\n", encoding="utf-8")
        (self.app / "AGENTS.md").symlink_to(outside)
        self.refuses("--prefix", "Z", says="outside this repo")


class Migration(InstallCase):
    LANE_KEYS = "".join(f'{key} = "{key}"\n' for key in (
        "l1_post_task", "lane_comment_task", "gate_checkout_task", "lane3_begin_task", "lane3_end_task", "gate_task"))

    def test_every_real_entry_keeps_every_value(self) -> None:
        """The parsed file against the raw entry: the loader fills a missing key
        from projects.toml, so "loads equal" alone could not fail."""
        for entry in manifest.raw_entries(ROOT / "projects.toml"):
            with self.subTest(repo=entry["repo"]):
                project = {k: v for k, v in entry.items() if k not in LEFT_BEHIND}
                self.assertEqual(tomllib.loads(app_install.render(project).decode("utf-8")), {"project": project})

    def test_migration_writes_the_entry_and_it_loads_to_the_same_project(self) -> None:
        entry = self.app_entry(
            extra='workspace = "w"\nmilestones = true\nactive_milestones = ["@current-release", "Later"]\n'
                  f'onboarded = true\ntoken_exception = "a \\"reason\\""\nworktree_dir = "{self.app.parent}"\n'
                  'board_path = "/app"\naudience = "client"\nopt_out = { mypy_cwd_trap = "no Python" }\n',
            protocol='[project.protocol]\nworktree_name = "{checkout}-lane{lane}"\n' + self.LANE_KEYS
                     + 'runs_lane3 = true\nrebase_regenerate = { "docs/a b.md" = "docs" }\n'
                       'rebase_provision_task = "provision"\n')
        self.assertLessEqual(set(LEFT_BEHIND), set(entry))  # each key left behind is tried
        base = manifest.by_repo(self.manifest)["acme/app"]
        before = self.manifest.read_bytes()
        out = self.run_it("--migrate").stdout
        self.assertIn("Keep this repo's entry in projects.toml", out)
        self.assertEqual(self.manifest.read_bytes(), before)
        self.assertEqual(tomllib.loads(self.config.read_text(encoding="utf-8")),
                         {"project": {k: v for k, v in entry.items() if k not in LEFT_BEHIND}})
        self.assertEqual(manifest_overlay.project_for_checkout(self.app, self.manifest), base)
        self.assertFalse(self.adapter.exists())  # it runs Lane 3
        self.assertIn("it must declare its own adapter", out)

    def test_a_registered_repo_is_left_to_projects_toml_without_the_flag(self) -> None:
        self.app_entry()
        out = self.run_it().stdout
        self.assertIn("projects.toml registers this repo", out)
        self.assertFalse(self.config.exists())
        self.assertTrue(self.adapter.is_file())  # its entry does not run Lane 3

    def test_nothing_to_migrate_and_another_folders_entry_are_refused(self) -> None:
        self.refuses("--migrate", says="no entry for acme/app to migrate")
        self.app_entry(path=self.tmp / "other")
        for there in (False, True):  # a clone of a migrated repo brings its forge.toml along
            if there:
                self.config.parent.mkdir(exist_ok=True)
                self.config.write_text('[project]\nrepo = "acme/app"\n', encoding="utf-8")
            for flags in (("--migrate",), (), ("--prefix", "Z")):  # forge covers only the folder the entry names
                with self.subTest(there=there, flags=flags):
                    self.refuses(*flags, says="registers acme/app at")

    def test_a_file_that_is_there_is_never_changed_or_vouched_for(self) -> None:
        self.app_entry(extra="milestones = true\n")
        self.config.parent.mkdir(exist_ok=True)
        for content, code in (('[project]\nrepo = "acme/app"\nmin_version = "v0.4.0"\n', 0),  # the loader fills the rest
                              ('[project]\nprefix = "Q\n', 1)):  # not TOML: `doctor` names the file
            for flags in ((), ("--prefix", "Z"), ("--migrate",)):
                with self.subTest(content=content, flags=flags):
                    self.config.write_text(content, encoding="utf-8")
                    proc = self.run_it(*flags)
                    out = proc.stdout
                    self.assertEqual((proc.returncode, proc.stderr), (code, ""), out)
                    self.assertEqual(self.config.read_text(encoding="utf-8"), content)
                    self.assertIn("already there, not read or changed", out)
                    self.assertNotIn("every value", out)
                    if code:
                        self.assertIn(f"cannot read {self.config}", out)

    def test_a_flag_that_differs_from_the_entry_is_refused(self) -> None:
        self.app_entry()
        for flags, says in ((("--prefix", "Q"), "the prefix 'Z', not 'Q'"), (("--name", "other"), ", not 'other'")):
            for migrate in ((), ("--migrate",)):
                with self.subTest(flags=flags, migrate=migrate):
                    self.refuses(*flags, *migrate, says=says)
        self.run_it("--migrate", "--prefix", "Z")
        self.refuses("--migrate", "--prefix", "Q", says="the prefix 'Z', not 'Q'")

    def test_the_keys_left_behind_are_the_ones_the_loader_refuses(self) -> None:
        self.assertEqual(sorted(LEFT_BEHIND),
                         sorted((*manifest_overlay.MACHINE_LOCAL_KEYS, *manifest_overlay.OPERATOR_KEYS)))


class Docs(unittest.TestCase):
    def test_the_quickstart_names_the_command_once(self) -> None:
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"^python3 ~/harmonic-forge/tools/onboard/app_install\.py --prefix ", text, re.MULTILINE)), 1)


if __name__ == "__main__":
    unittest.main()
