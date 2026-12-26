#!/usr/bin/env python3
"""First test harness for sync_rules.py (harmonic-forge#541).

**Why there wasn't one.** sync_rules.py is the oldest tool in the repo and sits
at the root rather than under `tools/`, so `run_tests.py`'s discovery -- which
walks named leaf directories under `tools/` -- never reached it. It has been
the least-tested and most load-bearing script here: every project's rules,
agents, and skills arrive through it.

**Why the tests live here rather than beside their subject.** `run_tests.py`
collects `tools/<leaf>/test_*.py` and nothing else, and its own docstring warns
that a file present on disk but absent from the suite "looks exactly like all
tests pass". A `test_sync_rules.py` at the repo root would be exactly that
file. `onboard/` is the right leaf: `forge_onboard.py` already owns "bring a
repo under the protocol", which is what sync_rules.py does to a checkout.

The subject is imported by path, since the repo root is not on sys.path for a
test discovered two directories down.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("sync_rules", _ROOT / "sync_rules.py")
assert _spec and _spec.loader
sync_rules = importlib.util.module_from_spec(_spec)
sys.modules["sync_rules"] = sync_rules
_spec.loader.exec_module(sync_rules)


class ManifestLoadTests(unittest.TestCase):
    """`load_skill_manifest` — the absent/declared/malformed three-way split."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.project = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _write(self, text: str) -> None:
        target = sync_rules.manifest_path(self.project)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def test_absent_manifest_returns_none_not_empty_list(self) -> None:
        """The distinction this whole issue exists to preserve.

        `[]` and `None` are both falsy; a caller testing truthiness treats an
        undeclared repo as one declaring nothing, which is the #540 defect.
        """
        result = sync_rules.load_skill_manifest(self.project)
        self.assertIsNone(result)
        self.assertIsNot(result, [])

    def test_declared_skills_are_returned(self) -> None:
        self._write('skills = ["belt-and-suspenders", "impl-worktree"]\n')
        self.assertEqual(
            sync_rules.load_skill_manifest(self.project),
            ["belt-and-suspenders", "impl-worktree"],
        )

    def test_explicit_empty_list_is_a_declaration_not_an_absence(self) -> None:
        self._write("skills = []\n")
        self.assertEqual(sync_rules.load_skill_manifest(self.project), [])

    def test_malformed_toml_raises_rather_than_falling_back(self) -> None:
        self._write("skills = [unclosed\n")
        with self.assertRaises(sync_rules.ManifestError):
            sync_rules.load_skill_manifest(self.project)

    def test_unknown_key_raises(self) -> None:
        """`skill = [...]` parses fine and declares nothing — the typo trap."""
        self._write('skill = ["belt-and-suspenders"]\n')
        with self.assertRaises(sync_rules.ManifestError):
            sync_rules.load_skill_manifest(self.project)

    def test_missing_skills_key_raises(self) -> None:
        self._write("# nothing here\n")
        with self.assertRaises(sync_rules.ManifestError):
            sync_rules.load_skill_manifest(self.project)

    def test_non_string_entries_raise(self) -> None:
        self._write("skills = [3]\n")
        with self.assertRaises(sync_rules.ManifestError):
            sync_rules.load_skill_manifest(self.project)

    def test_duplicate_entries_raise(self) -> None:
        self._write('skills = ["impl-worktree", "impl-worktree"]\n')
        with self.assertRaises(sync_rules.ManifestError):
            sync_rules.load_skill_manifest(self.project)


class VerifyProjectTests(unittest.TestCase):
    """`verify_project` — manifest present/absent x link present/missing/wrong."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.project = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.claude = self.project / ".claude"

    def _declare(self, skills: list[str]) -> None:
        target = sync_rules.manifest_path(self.project)
        target.parent.mkdir(parents=True, exist_ok=True)
        rendered = ", ".join(f'"{s}"' for s in skills)
        target.write_text(f"skills = [{rendered}]\n", encoding="utf-8")

    def _link_rules_and_agents(self) -> None:
        """Everything except skills, so a skill finding is isolated."""
        with contextlib.redirect_stdout(io.StringIO()):
            sync_rules._link_rules(self.project)
        for name in sync_rules._universal_agent_files():
            target = self.claude / "agents" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(sync_rules.AGENTS_DIR / name)

    def _link_skill(self, name: str) -> None:
        target = self.claude / "skills" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(sync_rules.SKILLS_DIR / name, target_is_directory=True)

    def test_absent_manifest_is_never_green(self) -> None:
        """A fully-linked checkout still fails, because nothing declares intent.

        This is the load-bearing assertion of harmonic-forge#541: were the
        absent case to return EXIT_OK, `--verify` would report green in
        precisely the nine checkouts #540 measured broken.
        """
        self._link_rules_and_agents()
        self.assertEqual(
            sync_rules.verify_project(self.project), sync_rules.EXIT_CANNOT_RUN
        )

    def test_absent_manifest_is_distinct_from_drift(self) -> None:
        """Undeclared and broken are different STATES, not just different ints.

        This asserted only that three constants differ, calling nothing — it
        would have passed against an implementation that returned EXIT_OK for
        the absent case, the exact regression it is named for. Compare the two
        situations through the function instead.
        """
        self._link_rules_and_agents()
        absent = sync_rules.verify_project(self.project)

        self._declare(["_stub"])  # declared, but the link is missing
        drift = sync_rules.verify_project(self.project)

        self.assertEqual(absent, sync_rules.EXIT_CANNOT_RUN)
        self.assertEqual(drift, sync_rules.EXIT_DRIFT)
        self.assertNotEqual(absent, drift)

    def test_declared_and_linked_verifies(self) -> None:
        self._declare(["_stub"])
        self._link_rules_and_agents()
        self._link_skill("_stub")
        self.assertEqual(sync_rules.verify_project(self.project), sync_rules.EXIT_OK)

    def test_declared_but_missing_link_reports_drift(self) -> None:
        self._declare(["_stub"])
        self._link_rules_and_agents()
        self.assertEqual(sync_rules.verify_project(self.project), sync_rules.EXIT_DRIFT)

    def test_link_pointing_at_the_wrong_target_reports_drift(self) -> None:
        """Identity, not plausibility — a foreign dir with a SKILL.md is not the skill."""
        self._declare(["_stub"])
        self._link_rules_and_agents()
        decoy = self.project / "decoy"
        decoy.mkdir()
        (decoy / "SKILL.md").write_text("not the platform's\n", encoding="utf-8")
        target = self.claude / "skills" / "_stub"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(decoy, target_is_directory=True)
        self.assertEqual(sync_rules.verify_project(self.project), sync_rules.EXIT_DRIFT)

    def test_missing_rule_link_reports_drift_even_with_skills_correct(self) -> None:
        self._declare(["_stub"])
        self._link_rules_and_agents()
        self._link_skill("_stub")
        (self.claude / "rules" / sync_rules.UNIVERSAL_RULE_FILES[0]).unlink()
        self.assertEqual(sync_rules.verify_project(self.project), sync_rules.EXIT_DRIFT)

    def test_empty_declaration_with_links_verifies(self) -> None:
        self._declare([])
        self._link_rules_and_agents()
        self.assertEqual(sync_rules.verify_project(self.project), sync_rules.EXIT_OK)

    def test_malformed_manifest_cannot_run(self) -> None:
        target = sync_rules.manifest_path(self.project)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("skills = [oops\n", encoding="utf-8")
        self._link_rules_and_agents()
        self.assertEqual(
            sync_rules.verify_project(self.project), sync_rules.EXIT_CANNOT_RUN
        )

    def test_verify_creates_nothing(self) -> None:
        """AC1's 'without linking or mutating anything'.

        The project MUST declare a manifest here. Without one, verify_project
        returns EXIT_CANNOT_RUN before reaching verify_links, so this passed
        while asserting nothing about the code it names — add a
        mkdir(parents=True) to _verify_dir, the copy-paste that is live in both
        _link_dir and _link_skill_dir, and the earlier version stayed green.
        """
        self._declare(["_stub"])
        manifest = sync_rules.manifest_path(self.project)
        before = {
            p: p.stat().st_mtime_ns
            for p in self.project.rglob("*")
        }
        self.assertEqual(sync_rules.verify_project(self.project), sync_rules.EXIT_DRIFT)
        after = {p: p.stat().st_mtime_ns for p in self.project.rglob("*")}
        self.assertEqual(after, before)
        # The three dirs link mode would have created.
        self.assertFalse((self.claude / "rules").exists())
        self.assertFalse((self.claude / "agents").exists())
        self.assertFalse((self.claude / "skills").exists())
        self.assertTrue(manifest.exists())

    def test_verify_creates_nothing_when_undeclared(self) -> None:
        before = sorted(p.name for p in self.project.iterdir())
        sync_rules.verify_project(self.project)
        self.assertEqual(sorted(p.name for p in self.project.iterdir()), before)
        self.assertFalse(self.claude.exists())

    def test_rule_link_to_a_foreign_source_reports_drift(self) -> None:
        """Identity, not plausibility — for rules, not only for skills.

        A rules dir linked at a stale forge worktree or an old clone resolves
        and exists, so the pre-fix `_verify_dir` called it green. Reachable
        today: forge_onboard.py runs this script from platform_source(), which
        need not be this checkout.
        """
        self._declare([])
        self._link_rules_and_agents()
        decoy_root = self.project / "decoy-platform"
        decoy_root.mkdir()
        name = sync_rules.UNIVERSAL_RULE_FILES[0]
        (decoy_root / name).write_text("stale copy\n", encoding="utf-8")
        target = self.claude / "rules" / name
        target.unlink()
        target.symlink_to(decoy_root / name)
        self.assertEqual(sync_rules.verify_project(self.project), sync_rules.EXIT_DRIFT)

    def test_agent_link_to_a_foreign_source_reports_drift(self) -> None:
        agents = sync_rules._universal_agent_files()
        if not agents:
            self.skipTest("platform declares no agents")
        self._declare([])
        self._link_rules_and_agents()
        decoy_root = self.project / "decoy-agents"
        decoy_root.mkdir()
        (decoy_root / agents[0]).write_text("stale copy\n", encoding="utf-8")
        target = self.claude / "agents" / agents[0]
        target.unlink()
        target.symlink_to(decoy_root / agents[0])
        self.assertEqual(sync_rules.verify_project(self.project), sync_rules.EXIT_DRIFT)

    def test_linked_but_undeclared_platform_skill_reports_drift(self) -> None:
        """Revoking a skill by removing it from the manifest must be visible.

        The link keeps it invocable in every session in the repo; verify
        reported OK. #540's blindness, pointing the other way.
        """
        self._declare([])
        self._link_rules_and_agents()
        self._link_skill("_stub")
        self.assertEqual(sync_rules.verify_project(self.project), sync_rules.EXIT_DRIFT)

    def test_project_owned_symlink_is_not_flagged_as_undeclared(self) -> None:
        """A project's own symlink out of .claude/skills/ is not ours to judge.

        Live precedent named in _link_skill_dir: ai-review-queue-synthesis
        points at Google Drive.
        """
        self._declare([])
        self._link_rules_and_agents()
        foreign = self.project / "project-owned-skill"
        foreign.mkdir()
        (foreign / "SKILL.md").write_text("project's own\n", encoding="utf-8")
        target = self.claude / "skills" / "project-owned-skill"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(foreign, target_is_directory=True)
        self.assertEqual(sync_rules.verify_project(self.project), sync_rules.EXIT_OK)

    def test_declared_skill_absent_from_the_platform_names_the_manifest(self) -> None:
        """The fault is the declaration; the message must not blame the checkout."""
        self._declare(["belt-and-suspender"])  # typo / platform-side rename
        self._link_rules_and_agents()
        import contextlib
        import io

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = sync_rules.verify_project(self.project)
        self.assertEqual(code, sync_rules.EXIT_DRIFT)
        self.assertIn("this platform does not have", err.getvalue())
        self.assertIn("the declaration, not the checkout", err.getvalue())

    def test_expected_skill_set_is_shared_by_link_and_verify(self) -> None:
        """Both modes must read UNIVERSAL_SKILL_DIRS the same way.

        They were two independently-written expressions that agreed only while
        UNIVERSAL_SKILL_DIRS was empty — and its own comment announces the
        first real entry as imminent. With one, the old verify would have
        called a checkout missing the universal skill green.
        """
        original = sync_rules.UNIVERSAL_SKILL_DIRS
        try:
            sync_rules.UNIVERSAL_SKILL_DIRS = ["_stub"]
            self._declare([])
            self._link_rules_and_agents()
            self.assertEqual(
                sync_rules.verify_project(self.project), sync_rules.EXIT_DRIFT
            )
            self.assertEqual(sync_rules.expected_skill_names([]), ["_stub"])
        finally:
            sync_rules.UNIVERSAL_SKILL_DIRS = original


class CliSurfaceTests(unittest.TestCase):
    """`--verify` is reachable and documented; `--pull` is untouched."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.project = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_verify_appears_in_help(self) -> None:
        """The regression that hid verify_links() for its whole life: the
        functions existed and were reachable only as a side effect of --project,
        so `--verify` appeared zero times in --help."""
        import contextlib
        import io

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            with self.assertRaises(SystemExit):
                sync_rules.main(["--help"])
        self.assertIn("--verify", buffer.getvalue())

    def test_verify_without_project_cannot_run(self) -> None:
        self.assertEqual(
            sync_rules.main(["--verify"]), sync_rules.EXIT_CANNOT_RUN
        )

    def test_verify_on_nonexistent_path_cannot_run(self) -> None:
        self.assertEqual(
            sync_rules.main(
                ["--verify", "--project", str(self.project / "nope")]
            ),
            sync_rules.EXIT_CANNOT_RUN,
        )

    def test_verify_via_cli_does_not_link(self) -> None:
        code = sync_rules.main(["--verify", "--project", str(self.project)])
        self.assertEqual(code, sync_rules.EXIT_CANNOT_RUN)
        self.assertFalse((self.project / ".claude").exists())

    def test_broken_manifest_still_links_rules_and_agents(self) -> None:
        """The manifest is skills-only; a defect in it must not suppress rules.

        Concrete scenario: a rebase leaves conflict markers in
        .claude/platform-skills.toml (a tracked one-line list several lane
        branches edit — exactly the shape that conflicts). HRSE2's
        post-checkout hook fires on `git worktree add`, discards this script's
        output, and .claude/rules/.gitignore's `*` keeps the absence out of
        `git status`. The Lane 2 session then runs with the path-scoped and
        universal rules simply not present, and nothing says so.
        """
        manifest = sync_rules.manifest_path(self.project)
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(
            '<<<<<<< HEAD\nskills = ["_stub"]\n=======\nskills = []\n>>>>>>> main\n',
            encoding="utf-8",
        )
        code = sync_rules.main(["--project", str(self.project)])

        # Non-zero, because the manifest genuinely could not be read...
        self.assertEqual(code, sync_rules.EXIT_CANNOT_RUN)
        # ...but the rules and agents are linked regardless.
        self.assertTrue(sync_rules._verify_rules(self.project))
        for name in sync_rules._universal_agent_files():
            self.assertTrue((self.project / ".claude" / "agents" / name).is_symlink())

    def test_broken_manifest_still_honors_explicit_skill_flag(self) -> None:
        manifest = sync_rules.manifest_path(self.project)
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("skills = [oops\n", encoding="utf-8")
        code = sync_rules.main(
            ["--project", str(self.project), "--skill", "_stub"])
        self.assertEqual(code, sync_rules.EXIT_CANNOT_RUN)
        self.assertTrue((self.project / ".claude" / "skills" / "_stub").is_symlink())

    def test_no_arguments_cannot_run(self) -> None:
        import contextlib
        import io

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sync_rules.main([]), sync_rules.EXIT_CANNOT_RUN)


class StaleSkillDirTests(unittest.TestCase):
    """harmonic-forge#708: a skill that moved to the platform leaves an old
    directory holding only git-ignored files on every checkout that pulls
    the move. That, and only that, is replaced with the platform link."""

    def setUp(self) -> None:
        import subprocess
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.project = Path(self._tmp.name)
        self.run_git = lambda *a: subprocess.run(["git", "-C", str(self.project), *a],
                                                 check=True, capture_output=True)
        self.run_git("init", "-q")
        (self.project / ".gitignore").write_text("__pycache__/\n")
        self.skills = self.project / ".claude" / "skills"
        self.name = sorted(p.name for p in sync_rules.SKILLS_DIR.iterdir()
                           if (p / "SKILL.md").is_file())[0]
        self.stale = self.skills / self.name
        (self.stale / "__pycache__").mkdir(parents=True)
        (self.stale / "__pycache__" / "x.pyc").write_bytes(b"\0")

    def _link(self) -> bool:
        return sync_rules._link_skill_dir(sync_rules.SKILLS_DIR, self.skills, [self.name], "skill")

    def test_ignored_only_leftover_is_replaced_with_the_link(self) -> None:
        self.assertTrue(self._link())
        self.assertTrue(self.stale.is_symlink())
        self.assertEqual(self.stale.resolve(), (sync_rules.SKILLS_DIR / self.name).resolve())

    def test_untracked_unignored_file_is_refused(self) -> None:
        (self.stale / "notes.md").write_text("mine")
        self.assertFalse(self._link())
        self.assertTrue((self.stale / "notes.md").is_file())

    def test_tracked_file_is_refused(self) -> None:
        (self.stale / "SKILL.md").write_text("local")
        self.run_git("add", "-f", str(self.stale / "SKILL.md"))
        self.assertFalse(self._link())
        self.assertTrue((self.stale / "SKILL.md").is_file())

    def test_outside_a_git_work_tree_is_refused(self) -> None:
        import shutil
        shutil.rmtree(self.project / ".git")
        self.assertFalse(self._link())
        self.assertTrue(self.stale.is_dir() and not self.stale.is_symlink())


class SiblingCheckoutLinkTests(unittest.TestCase):
    """harmonic-forge#1887: a link into another checkout of this repository is
    relinked; a link anywhere else is left alone. Every repository here is
    temporary, with a real `git worktree add`."""

    NAME = "a-skill"

    def setUp(self) -> None:
        import contextlib
        import io
        from unittest.mock import patch

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.platform = self._repo("platform")
        self.sibling = self.tmp / "sibling"
        self._git(self.platform, "worktree", "add", "-q", str(self.sibling))
        self.target_dir = self.tmp / "consumer" / ".claude" / "skills"
        self.target_dir.mkdir(parents=True)
        self.target = self.target_dir / self.NAME
        self.err = io.StringIO()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(sync_rules, "PLATFORM_ROOT", self.platform))
        stack.enter_context(patch.object(sync_rules, "SKILLS_DIR", self.platform / "skills"))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(self.err))

    def _git(self, repo: Path, *args: str) -> None:
        import os
        import subprocess
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.invalid",
                        *args], check=True, capture_output=True, env=env)

    def _repo(self, name: str) -> Path:
        repo = self.tmp / name
        skill = repo / "skills" / self.NAME
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("skill")
        self._git(repo, "init", "-q")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-qm", "one")
        return repo

    def _link(self) -> bool:
        return sync_rules._link_skill_dir(sync_rules.SKILLS_DIR, self.target_dir, [self.NAME], "skill")

    def _point_at(self, checkout: Path) -> None:
        self.target.symlink_to(checkout / "skills" / self.NAME, target_is_directory=True)

    def _points_into(self, checkout: Path) -> bool:
        return self.target.resolve() == (checkout / "skills" / self.NAME).resolve()

    def test_a_sibling_checkout_link_is_relinked_and_verifies(self) -> None:
        self._point_at(self.sibling)
        self.assertTrue(self._link())
        self.assertTrue(self._points_into(self.platform))
        self.assertTrue(sync_rules._verify_skill_dir(self.target_dir, [self.NAME]))

    def test_a_link_outside_every_checkout_is_left_and_reported(self) -> None:
        foreign = self.tmp / "drive"
        (foreign / "skills" / self.NAME).mkdir(parents=True)
        self._point_at(foreign)
        self.assertFalse(self._link())
        self.assertTrue(self._points_into(foreign))
        self.assertIn("[SKIP]", self.err.getvalue())

    def test_an_inherited_git_dir_does_not_adopt_another_repository(self) -> None:
        import os
        from unittest.mock import patch
        other = self._repo("other")
        self._point_at(other)
        with patch.dict(os.environ, {"GIT_DIR": str(other / ".git")}):
            self.assertFalse(self._link())
        self.assertTrue(self._points_into(other))

    def test_without_git_only_this_checkout_counts(self) -> None:
        from unittest.mock import patch
        with patch.object(sync_rules.subprocess, "run", side_effect=FileNotFoundError("git")):
            self._point_at(self.sibling)
            self.assertFalse(self._link())
            self.assertTrue(self._points_into(self.sibling))
            self.target.unlink()
            renamed = self.platform / "skills" / "renamed"
            renamed.mkdir()
            self.target.symlink_to(renamed, target_is_directory=True)
            self.assertTrue(self._link())
        self.assertTrue(self._points_into(self.platform))


class RuleDeliveryTests(unittest.TestCase):
    """harmonic-forge#2199: a rule with `paths:` is a copy, so Claude Code loads it."""

    COPIED = ("backend-python.md", "frontend-typescript.md")

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.project = Path(self._tmp.name) / "app"
        self.rules = self.project / ".claude" / "rules"
        self.rules.mkdir(parents=True)

    def _sync(self) -> tuple[bool, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            ok = sync_rules._link_rules(self.project)
        return ok, out.getvalue()

    def _verify(self) -> tuple[bool, str]:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            ok = sync_rules._verify_rules(self.project)
        return ok, err.getvalue()

    def _platform(self, root: Path, text: str) -> None:
        """Point the script at a platform whose one rule holds `text`."""
        from unittest.mock import patch
        (root / "rules").mkdir(parents=True, exist_ok=True)
        (root / "rules" / "r.md").write_text(text, encoding="utf-8")
        for name, value in (("RULES_DIR", root / "rules"), ("UNIVERSAL_RULE_FILES", ["r.md"])):
            patcher = patch.object(sync_rules, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_rule_with_paths_is_a_copy_and_one_without_is_a_link(self) -> None:
        self.assertTrue(self._sync()[0])
        self.assertTrue((self.rules / "lane-shorthand.md").is_symlink())
        for name in self.COPIED:
            with self.subTest(name=name):
                copy = self.rules / name
                self.assertFalse(copy.is_symlink())
                text = copy.read_text(encoding="utf-8")
                self.assertTrue(text.startswith("---\npaths:\n"))
                self.assertTrue(text.endswith("\n<!-- Written by harmonic-forge sync_rules.py. "
                                              "Edits here are overwritten. -->\n"))
                self.assertNotRegex(text, r"R-\d{4}")
        self.assertEqual(sorted(p.name for p in self.rules.iterdir()),
                         sorted(sync_rules.UNIVERSAL_RULE_FILES))
        self.assertTrue(self._verify()[0])

    def test_an_old_link_is_replaced_by_the_copy_and_the_source_is_untouched(self) -> None:
        source = sync_rules.RULES_DIR / "backend-python.md"
        before = source.read_bytes()
        (self.rules / "backend-python.md").symlink_to(source)
        ok, err = self._verify()
        self.assertFalse(ok)
        self.assertIn("backend-python.md is a symlink", err)
        self.assertTrue(self._sync()[0])
        self.assertFalse((self.rules / "backend-python.md").is_symlink())
        self.assertEqual(source.read_bytes(), before)

    def test_a_stale_or_missing_copy_fails_verify_and_a_sync_repairs_it(self) -> None:
        self._sync()
        copy = self.rules / "backend-python.md"
        current = copy.read_text(encoding="utf-8")
        copy.write_text("an old line\n" + current, encoding="utf-8")
        ok, err = self._verify()
        self.assertFalse(ok)
        self.assertIn("backend-python.md differs", err)
        self.assertIn("sync_rules.py --project", err)
        self._sync()
        self.assertEqual(copy.read_text(encoding="utf-8"), current)
        copy.unlink()
        ok, err = self._verify()
        self.assertFalse(ok)
        self.assertIn("backend-python.md is missing", err)
        self.assertFalse(copy.exists())

    def test_a_current_copy_is_not_rewritten(self) -> None:
        self._sync()
        copy = self.rules / "backend-python.md"
        before = copy.stat().st_ino, copy.stat().st_mtime_ns
        self._sync()
        self.assertEqual((copy.stat().st_ino, copy.stat().st_mtime_ns), before)

    def test_a_file_the_project_wrote_is_reported_and_kept(self) -> None:
        mine = self.rules / "backend-python.md"
        mine.write_text("---\npaths:\n---\nmine\n", encoding="utf-8")
        ok, out = self._sync()
        self.assertFalse(ok)
        self.assertIn("backend-python.md exists as a real file", out)
        self.assertEqual(mine.read_text(encoding="utf-8"), "---\npaths:\n---\nmine\n")
        self.assertFalse(self._verify()[0])

    def test_a_copy_that_another_sync_wrote_meanwhile_is_not_foreign(self) -> None:
        from unittest.mock import patch
        self._sync()
        real, first = sync_rules._read_copy, set()

        def read(target: Path) -> str | None:
            if target in first:
                return real(target)
            first.add(target)
            return None  # this sync looked before the other one's copy was in place

        with patch.object(sync_rules, "_read_copy", read):
            ok, out = self._sync()
        self.assertTrue(ok, out)
        self.assertTrue(self._verify()[0])

    def test_the_checkout_that_holds_the_rules_keeps_its_links(self) -> None:
        self._platform(self.project, "---\npaths:\n  - \"*.py\"\n---\nbody\n")
        (self.project / "sync_rules.py").write_text("", encoding="utf-8")
        (self.rules / "r.md").symlink_to("../../rules/r.md")
        self.assertTrue(self._sync()[0])
        self.assertEqual(str((self.rules / "r.md").readlink()), "../../rules/r.md")
        self.assertTrue(self._verify()[0])

    def test_another_checkouts_script_gives_a_forge_worktree_links(self) -> None:
        (self.project / "sync_rules.py").write_text("", encoding="utf-8")
        self.assertTrue(self._sync()[0])
        self.assertTrue(all(p.is_symlink() for p in self.rules.iterdir()))
        self.assertTrue(self._verify()[0])

    def test_a_write_that_fails_leaves_no_file_behind(self) -> None:
        from unittest.mock import patch

        def full(path: Path, *_args, **_kwargs) -> None:
            path.touch()
            raise OSError(28, "No space left on device")

        for method in ("write_text", "replace"):
            with self.subTest(method=method):
                with patch.object(Path, method, full), self.assertRaises(OSError):
                    self._sync()
                self.assertEqual(list(self.rules.iterdir()), [])

    def test_a_rule_that_loses_or_gains_paths_changes_form(self) -> None:
        platform = Path(self._tmp.name) / "platform"
        scoped = "---\npaths:\n  - \"*.py\"\n---\nbody\n"
        self._platform(platform, scoped)
        self._sync()
        self.assertFalse((self.rules / "r.md").is_symlink())
        (platform / "rules" / "r.md").write_text("paths: named in the body only\n", encoding="utf-8")
        self.assertFalse(self._verify()[0])
        self.assertTrue(self._sync()[0])
        self.assertTrue((self.rules / "r.md").is_symlink())
        (platform / "rules" / "r.md").write_text(scoped, encoding="utf-8")
        self._sync()
        self.assertFalse((self.rules / "r.md").is_symlink())

    def test_a_projects_own_rule_check_ignores_the_copies(self) -> None:
        """AC6: `check_rule_drift.py` skips links and reads every real file."""
        sys.path.insert(0, str(_ROOT / "tools" / "rules"))
        self.addCleanup(sys.path.remove, str(_ROOT / "tools" / "rules"))
        import check_rule_drift as drift
        self._sync()
        self.assertEqual(drift.collect_source_spans(self.project, (".claude/rules/*.md",)), {})


if __name__ == "__main__":
    unittest.main()
