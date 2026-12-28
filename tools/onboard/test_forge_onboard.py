#!/usr/bin/env python3
"""Tests for `forge_onboard.py` (harmonic-forge#498).

Hermetic: every test builds a synthetic repo tree and a synthetic
`CLAUDE_CONFIG_DIR` under a temp dir. Nothing reads the operator's real
checkouts or settings — harmonic-forge#500's tests did and turned CI red on
`main` (#505).
"""
from __future__ import annotations

import contextlib
import errno
import io
import json
import subprocess
import os
import sys
import tempfile
import textwrap
import tomllib
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import forge_onboard as fo  # noqa: E402
import lane_tasks  # noqa: E402
import manifest as mf  # noqa: E402

#: The shared `lane-comment` as a repo's own task: a stub is not pass-through
#: (harmonic-forge#1920).
LANE_COMMENT = "[tasks.lane-comment]\nusage = '''\n{usage}'''\nrun = '''\n{run}'''\n".format(
    **lane_tasks.shared_tasks()["lane-comment"])

#: The real step, kept before any fixture stubs it, for the isolation test below.
_REAL_APPLY_GLOBAL_HELPER = fo.forge_onboard_identity.apply_global_helper


def _quiet_git_repo(git, *, cwd=None, receiver: bool = False) -> None:
    """Keep git from spawning a detached `gc --auto` in a fixture repo.

    A test that builds dozens of commits on a real temp repo and pushes them to
    a local bare `origin.git` triggers git's auto-maintenance, which detaches and
    keeps writing into the repo while `TemporaryDirectory.cleanup` removes it --
    an intermittent `OSError: Directory not empty`. The receiving side is the one
    that matters: `git push` to a local path runs `receive-pack`, which honors
    `receive.autogc` (default on) and cannot be reached by an environment
    setting, because git strips `GIT_CONFIG_*` when it spawns a local
    `receive-pack` (measured: an env-based first attempt still failed 4 of 8).
    It lost the race in every run through `l1-post`'s pre-flight (whose temp dir
    is on btrfs under `~/.cache`) and none through plain `/tmp`, so a Lane 1
    `ready-for-l3` on harmonic-forge could not be posted (harmonic-forge#802).
    Configured in the repo itself so it also covers the git the code under test runs.
    """
    settings = [("gc.auto", "0"), ("maintenance.auto", "false")]
    if receiver:
        settings.append(("receive.autogc", "false"))
    for key, value in settings:
        git("config", key, value, cwd=cwd)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        (self.home / ".claude").mkdir(parents=True)
        self.store = self.root / "store"
        (self.store / ".git").mkdir(parents=True)
        self.set_settings({"autoMemoryDirectory": str(self.store)})
        # #1525/#1526: the hooks check loads the launch view's set for this fixture's
        # overlay, from the checkout under test (set and root), never the operator's.
        _declare_overlay(self.home, "operator")
        # harmonic-forge#1577 reforge pass 1 fixes, survivor 6: `apply()` writes the
        # `--global` git config (`apply_global_helper`), so HOME, the global git
        # config file and the account root are the fixture's, never the operator's.
        self.global_gitconfig = self.root / "gitconfig-global"
        self.global_gitconfig.write_text("", encoding="utf-8")
        self._env = mock.patch.dict(
            os.environ, {"CLAUDE_CONFIG_DIR": str(self.home / ".claude"), "HARMONIC_FORGE_ROOT": str(fo._THIS_CHECKOUT),
                         "XDG_CONFIG_HOME": str(self.home / ".config"), "HOME": str(self.home),
                         "GIT_CONFIG_GLOBAL": str(self.global_gitconfig),
                         "GH_ACCT_HOME": str(self.home / ".config" / "gh-accounts")})
        for patcher in (self._env, mock.patch.object(fo, "platform_source", return_value=fo._THIS_CHECKOUT)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)
        # The global helper has its own hermetic tests (test_forge_onboard_identity.py's
        # GlobalHelperTests); stubbed here like the other machine-state steps.
        global_helper = mock.patch.object(fo.forge_onboard_identity, "apply_global_helper", return_value=[])
        global_helper.start()
        self.addCleanup(global_helper.stop)
        # harmonic-forge#804: these fixtures use fake `.git` directories and no
        # account slot, so the identity check is covered by its own hermetic file
        # (test_forge_onboard_identity.py) and stubbed here, like the other
        # machine-state checks the fixtures do not reproduce.
        identity = mock.patch.object(
            fo.forge_onboard_identity, "check_identity",
            side_effect=lambda project, check_cls: check_cls("identity", fo.OK, "stubbed"))
        identity.start()
        self.addCleanup(identity.stop)
        # harmonic-forge#917: the skills check verifies links against the real
        # platform checkout, which these fixtures do not reproduce; it has its own
        # hermetic file (test_forge_onboard_skills.py), stubbed here the same way.
        skills = mock.patch.object(
            fo.forge_onboard_skills, "check_skills",
            side_effect=lambda project, check_cls, source: check_cls("skills", fo.OK, "stubbed"))
        skills.start()
        self.addCleanup(skills.stop)
        # harmonic-forge#960: the gh shim check reads the real ~/.local/bin and PATH,
        # which these fixtures do not reproduce (CI has no shim installed); it has its
        # own hermetic file (test_forge_onboard_gh_shim.py), stubbed here the same way.
        gh_shim = mock.patch.object(
            fo.forge_onboard_gh_shim, "check_gh_shim",
            side_effect=lambda check_cls, platform: check_cls("gh shim", fo.OK, "stubbed"))
        gh_shim.start()
        self.addCleanup(gh_shim.stop)

    def set_settings(self, data: dict) -> None:
        (self.home / ".claude" / "settings.json").write_text(
            json.dumps(data), encoding="utf-8")

    def make_repo(self, name: str = "thing", *, git: bool = True,
                  worktrees: bool = True, rules: bool = True,
                  claude_md: bool = True, hooks: bool = True, ci: bool = True,
                  lane_task_names: tuple[str, ...] | None = None) -> Path:
        repo = self.root / name
        repo.mkdir(parents=True, exist_ok=True)
        if git:
            (repo / ".git").mkdir(exist_ok=True)
        # A correctly-onboarded repo by default (harmonic-forge#730): these
        # fixtures exist to exercise the OTHER checks, and a missing task layer
        # would make every one of them report a lane-tasks failure as noise.
        # Pass `lane_task_names` to build a repo that is deliberately short.
        names = (("l1-post", "lane-comment", "gate-checkout", "lane3-begin", "lane3-end", "check")
                 if lane_task_names is None else lane_task_names)
        (repo / "mise.toml").write_text(
            "".join(LANE_COMMENT + "\n" if n == "lane-comment"
                    else f'[tasks.{n}]\nrun = "true"\n\n' for n in names), encoding="utf-8")
        if claude_md:
            (repo / "CLAUDE.md").write_text("x", encoding="utf-8")
        if rules:
            rules_dir = repo / ".claude" / "rules"
            rules_dir.mkdir(parents=True, exist_ok=True)
            with contextlib.redirect_stdout(io.StringIO()):
                fo.forge_onboard_skills.load_sync_rules(fo._THIS_CHECKOUT)._link_rules(repo)
        if hooks:
            settings = repo / ".claude" / "settings.json"
            settings.parent.mkdir(parents=True, exist_ok=True)
            settings.write_text(json.dumps({"hooks": {"PreToolUse": [
                {"matcher": "Edit|Write|MultiEdit|NotebookEdit|Bash",
                 "hooks": [{"command": "python3 require_ci_plan.py"}]}],
                "UserPromptSubmit": [{"hooks": [{"command": "python3 grant_ci_plan_override.py"}]}]}}),
                encoding="utf-8")
        if worktrees:
            for n in (2, 3):
                (repo.parent / f"{name}-lane{n}").mkdir(exist_ok=True)
        if ci:
            # harmonic-forge#802: a correctly-onboarded repo by default, same
            # reasoning as the lane-task layer above -- these fixtures exist
            # to exercise the OTHER checks. Pass ci=False for a repo that is
            # deliberately missing CI.
            workflows_dir = repo / ".github" / "workflows"
            workflows_dir.mkdir(parents=True, exist_ok=True)
            (workflows_dir / "ci.yml").write_text(
                "on: [pull_request]\njobs:\n  verify:\n    steps:\n"
                "      - run: mise run ci-check\n", encoding="utf-8")
        return repo

    def project(self, checkout: Path | None, **kw) -> mf.Project:
        fields = {"name": "thing", "prefix": "H", "repo": "o/thing",
                  "account": "vitalharmony", "path": str(checkout) if checkout else None,
                  "board_owner": "vitalharmony", "board_number": "1",
                  "protocol": mf.Protocol(
                      worktree_name="{checkout}-lane{lane}",
                      l1_post_task="l1-post", lane_comment_task="lane-comment",
                      gate_checkout_task="gate-checkout", lane3_begin_task="lane3-begin",
                      lane3_end_task="lane3-end", gate_task="check", runs_lane3=True,
                      # These synthetic repos have no gate-adapter.json, and
                      # check_gate_adapter now refuses silence -- declare it,
                      # exactly as a real no-graph repo does.
                      needs_gate_adapter=False)}
        fields.update(kw)
        return mf.Project(**fields)

    def statuses(self, project: mf.Project) -> dict[str, str]:
        # harmonic-forge#802: check_branch_protection shells out to `gh api`,
        # which is a live network call -- hermetic per this file's own
        # docstring, so it is faked here rather than reaching the network in
        # every test that doesn't care about it. Anything not `gh` (git,
        # etc.) still runs for real.
        real_run = subprocess.run

        def fake_run(cmd, *args, **kwargs):
            if cmd and cmd[0] == "gh":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not found")
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(fo, "check_prefix_agreement", return_value=[]), \
                mock.patch.object(fo, "prefixes", return_value={"H": "thing"}), \
                mock.patch.object(fo.subprocess, "run", side_effect=fake_run):
            return {c.name: c.status for c in fo.verify(project)}


class VerifyTests(Base):
    def test_a_fully_set_up_repo_is_all_green(self) -> None:
        got = self.statuses(self.project(self.make_repo()))
        self.assertNotIn(fo.FAIL, got.values(), got)

    def test_each_missing_piece_fails_its_own_check_only(self) -> None:
        cases = {
            "lane worktrees": {"worktrees": False},
            "directives": {"rules": False},
            "entrypoint": {"claude_md": False},
            "hooks": {"hooks": False},
            "ci": {"ci": False},
        }
        for name, kwargs in cases.items():
            with self.subTest(check=name):
                repo = self.make_repo(f"r-{name.split()[0]}", **kwargs)
                got = self.statuses(self.project(repo))
                self.assertEqual(got[name], fo.FAIL, got)
                others = [k for k, v in got.items() if v == fo.FAIL and k != name]
                self.assertEqual(others, [], f"{name} leaked into {others}")

    def test_a_projected_repo_skips_rather_than_fails(self) -> None:
        """SKIP exists so "not applicable" never reads as a pass or a failure.
        A projected repo has no checkout, so it has no worktrees to be
        missing — reporting FAIL would make the manifest permanently red."""
        got = self.statuses(self.project(None, repo=None))
        self.assertNotIn(fo.FAIL, got.values(), got)
        for name in ("checkout", "lane worktrees", "directives", "hooks"):
            self.assertEqual(got[name], fo.SKIP)

    def test_missing_protocol_fails_its_own_check(self) -> None:
        got = self.statuses(self.project(self.make_repo("noprotocol"), protocol=None))
        self.assertEqual(got["protocol"], fo.FAIL)

    def test_a_settings_file_with_no_hooks_block_fails(self) -> None:
        """AC2 names hooks DRIFT as the expected real-world gap, and the only
        hooks test exercised the missing-FILE branch. Mutating `if not hooks:`
        to `if 0:` left the suite green: `hooks=None` then fell through the
        `isinstance(..., dict)` guard to `ok — 0 event(s)`. Restored by
        harmonic-forge#1307 pass 2 survivor 3: the Forge set guards lane
        sessions only, so a non-lane session here would run no hook."""
        repo = self.make_repo("nohooks", hooks=False)
        settings = repo / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({"permissions": {}}), encoding="utf-8")
        got = self.statuses(self.project(repo))
        self.assertEqual(got["hooks"], fo.FAIL)

    def test_an_empty_hooks_block_fails(self) -> None:
        repo = self.make_repo("emptyhooks", hooks=False)
        settings = repo / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({"hooks": {}}), encoding="utf-8")
        self.assertEqual(self.statuses(self.project(repo))["hooks"], fo.FAIL)

    def test_a_dangling_rules_symlink_fails(self) -> None:
        repo = self.make_repo("dangle")
        link = repo / ".claude" / "rules" / "lane-shorthand.md"
        link.unlink()
        link.symlink_to(self.root / "gone.md")
        self.assertEqual(self.statuses(self.project(repo))["directives"], fo.FAIL)

    def test_a_dangling_link_of_the_projects_own_fails_and_is_named(self) -> None:
        repo = self.make_repo("own-dangle")
        self.assertEqual(self.statuses(self.project(repo))["directives"], fo.OK)
        (repo / ".claude" / "rules" / "linked.md").symlink_to(self.root / "gone.md")
        got = fo.check_directives(self.project(repo))
        self.assertEqual((got.status, got.detail), (fo.FAIL, "dangling: linked.md"))

    def test_a_stale_or_missing_rule_copy_fails_and_is_named(self) -> None:
        repo = self.make_repo("stale")
        copy = repo / ".claude" / "rules" / "backend-python.md"
        copy.write_text("old " + copy.read_text(encoding="utf-8"), encoding="utf-8")
        for state in ("differs", "is missing"):
            with self.subTest(state):
                got = fo.check_directives(self.project(repo))
                self.assertEqual(got.status, fo.FAIL)
                self.assertIn(f"backend-python.md {state}", got.detail)
                copy.unlink(missing_ok=True)

    def test_an_empty_rules_dir_fails(self) -> None:
        """`sync_rules.py` never ran. A present-but-empty directory read as
        success under a bare `is_dir()` check."""
        repo = self.make_repo("empty", rules=False)
        (repo / ".claude" / "rules").mkdir(parents=True)
        self.assertEqual(self.statuses(self.project(repo))["directives"], fo.FAIL)

    def test_the_platform_repo_skips_the_directives_check(self) -> None:
        """It carries `rules/`, not `.claude/rules/` — it IS the source.
        Detected structurally, because this module runs from whatever worktree
        it was checked out into, so a path comparison against PLATFORM_ROOT
        says "not the platform" every time it is gated."""
        repo = self.make_repo("platform", rules=False)
        (repo / "3-lane-protocol.md").write_text("x", encoding="utf-8")
        (repo / "sync_rules.py").write_text("x", encoding="utf-8")
        self.assertTrue(fo._is_platform(repo))
        self.assertEqual(self.statuses(self.project(repo))["directives"], fo.SKIP)

    def test_a_non_platform_repo_is_not_mistaken_for_one(self) -> None:
        self.assertFalse(fo._is_platform(self.make_repo("ordinary")))


class MemoryCheckTests(Base):
    def test_unset_store_fails(self) -> None:
        self.set_settings({})
        self.assertEqual(fo.check_memory(self.project(None)).status, fo.FAIL)

    def test_missing_store_directory_fails(self) -> None:
        self.set_settings({"autoMemoryDirectory": str(self.root / "nope")})
        self.assertEqual(fo.check_memory(self.project(None)).status, fo.FAIL)

    def test_an_untracked_store_fails(self) -> None:
        """The store is shared across lanes; untracked means unshareable."""
        plain = self.root / "plain"
        plain.mkdir()
        self.set_settings({"autoMemoryDirectory": str(plain)})
        self.assertEqual(fo.check_memory(self.project(None)).status, fo.FAIL)

    def test_unparseable_settings_fails_rather_than_raises(self) -> None:
        (self.home / ".claude" / "settings.json").write_text("{", encoding="utf-8")
        self.assertEqual(fo.check_memory(self.project(None)).status, fo.FAIL)


class BoardCheckTests(Base):
    def test_no_board_by_design_skips(self) -> None:
        """A repo with no board is a decision, not a gap."""
        project = self.project(None, board_owner=None, board_number=None)
        self.assertEqual(fo.check_board(project).status, fo.SKIP)


class ExitCodeTests(Base):
    """0 = green, 1 = a check failed, 2 = could not run. A tool returning
    non-zero for both "found a problem" and "could not look" leaves a gate
    unable to tell a finding from its own misconfiguration."""

    def manifest_for(self, repo: Path | None) -> Path:
        body = textwrap.dedent(f"""
            [[project]]
            name = "thing"
            prefix = "H"
            repo = "o/thing"
            account = "vitalharmony"
            board_owner = "vitalharmony"
            board_number = "1"
            onboarded = true
            workspace = "vh"
        """)
        if repo is not None:
            body += f'path = "{repo}"\n'
        body += textwrap.dedent("""
            [project.protocol]
            worktree_name = "{checkout}-lane{lane}"
            l1_post_task = "l1-post"
            lane_comment_task = "lane-comment"
            gate_checkout_task = "gate-checkout"
            lane3_begin_task = "lane3-begin"
            lane3_end_task = "lane3-end"
            gate_task = "check"
            runs_lane3 = true
            needs_gate_adapter = false
        """)
        path = self.root / "projects.toml"
        path.write_text(body, encoding="utf-8")
        return path

    def run_main(self, argv: list[str]) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out), \
                mock.patch.object(sys, "stderr", io.StringIO()), \
                mock.patch.object(fo, "check_prefix_agreement", return_value=[]):
            code = fo.main(argv)
        return code, out.getvalue()

    def test_green_exits_zero(self) -> None:
        path = self.manifest_for(self.make_repo())
        code, text = self.run_main(["--manifest", str(path)])
        self.assertEqual(code, 0, text)

    def test_a_failing_check_exits_one(self) -> None:
        path = self.manifest_for(self.make_repo("broken", hooks=False))
        code, _ = self.run_main(["--manifest", str(path)])
        self.assertEqual(code, 1)

    def test_a_bad_manifest_exits_two_not_one(self) -> None:
        bad = self.root / "bad.toml"
        bad.write_text("# no entries\n", encoding="utf-8")
        self.assertEqual(self.run_main(["--manifest", str(bad)])[0], 2)

    def test_an_unknown_project_name_exits_two(self) -> None:
        path = self.manifest_for(self.make_repo())
        self.assertEqual(
            self.run_main(["--manifest", str(path), "--project", "nope"])[0], 2)

    def test_project_filters_to_one_entry(self) -> None:
        path = self.manifest_for(self.make_repo())
        _code, text = self.run_main(["--manifest", str(path), "--project", "thing"])
        self.assertIn("1 project(s)", text)


class FixtureIsolationTests(Base):
    """harmonic-forge#1577 reforge pass 1 fixes, survivor 6: the suite ran
    `apply()` against the real HOME and rewrote the operator's global github.com
    credential helper to the checkout under test."""

    def test_the_global_git_config_and_account_root_are_the_fixtures(self) -> None:
        # Asserted before anything writes: with the isolation gone this fails here,
        # and the unstubbed step below never runs against a real HOME.
        for name in ("HOME", "GIT_CONFIG_GLOBAL", "GH_ACCT_HOME"):
            self.assertTrue(Path(os.environ.get(name, "/")).resolve().is_relative_to(self.root.resolve()),
                            f"{name}={os.environ.get(name)!r} is not under the fixture")
        slot = Path(os.environ["GH_ACCT_HOME"]) / "acct"
        slot.mkdir(parents=True)
        (slot / "token").write_text("github_pat_FIXTURE\n", encoding="utf-8")
        with mock.patch.object(fo.forge_onboard_identity, "global_account", return_value="acct"):
            done = _REAL_APPLY_GLOBAL_HELPER(fo.Check)
        self.assertEqual([c.status for c in done], [fo.OK], done)
        self.assertIn("slot_credential_helper acct", self.global_gitconfig.read_text(encoding="utf-8"))


class ApplyTests(Base):
    """`apply()` reaches origin's main only through `fo.resolve_remote_main`
    (harmonic-forge#1650), patched here: these checkouts' `.git` is a bare
    mkdir, so a real resolver would run git against a fake repo."""

    SHA = "a" * 40

    def setUp(self) -> None:
        super().setUp()
        resolver = mock.patch.object(fo, "resolve_remote_main", return_value=(self.SHA, ""))
        self.resolver = resolver.start()
        self.addCleanup(resolver.stop)

    def test_dry_run_changes_nothing(self) -> None:
        repo = self.make_repo("dry", worktrees=False)
        before = sorted(p.name for p in self.root.iterdir())
        with mock.patch.object(fo, "_run", return_value=(0, "")):
            checks = fo.apply(self.project(repo), dry_run=True)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), before)
        self.assertEqual([c.detail for c in checks if c.name.startswith("worktree ")],
                         [f"would create {repo.parent / 'dry-lane2'} at {self.SHA[:12]}",
                          f"would create {repo.parent / 'dry-lane3'} at {self.SHA[:12]}"])
        self.resolver.assert_called_once_with(repo, fetch=False)

    def test_apply_is_idempotent_on_existing_worktrees(self) -> None:
        """A second run must not re-create what is there — the whole point of
        an onboarding command you can run at any time."""
        repo = self.make_repo("idem")
        with mock.patch.object(fo, "_run", return_value=(0, "")) as run:
            checks = fo.apply(self.project(repo), dry_run=True)
        worktree_checks = [c for c in checks if c.name.startswith("worktree")]
        self.assertEqual([c.detail for c in worktree_checks],
                         ["already present", "already present"])
        run.assert_not_called()
        self.resolver.assert_not_called()

    def test_a_failed_worktree_creation_is_reported_not_swallowed(self) -> None:
        """Asserted on the `worktree <name>` checks SPECIFICALLY.

        The old assertion was `any(FAIL and "boom" in detail)` over the whole
        list — satisfied by the `directives` check, because `_run` is patched
        globally and the `sync_rules.py` call returns the same tuple. Making
        the worktree branch unconditionally OK left the suite green.
        """
        repo = self.make_repo("failing", worktrees=False)
        boom = subprocess.CompletedProcess([], 128, "", "fatal: boom")
        with mock.patch.object(fo, "_run", return_value=(128, "fatal: boom")), \
                mock.patch.object(fo, "_git", return_value=boom):
            checks = fo.apply(self.project(repo))
        worktree_checks = [c for c in checks if c.name.startswith("worktree ")]
        self.assertEqual(len(worktree_checks), 2, checks)
        for check in worktree_checks:
            self.assertEqual(check.status, fo.FAIL, check)
            self.assertIn("boom", check.detail)

    def test_a_successful_worktree_creation_says_created(self) -> None:
        """The other side of that branch, so neither outcome is unconstrained."""
        repo = self.make_repo("succeeding", worktrees=False)
        ok = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(fo, "_run", return_value=(0, "")), \
                mock.patch.object(fo, "_git", return_value=ok) as git:
            checks = fo.apply(self.project(repo))
        worktree_checks = [c for c in checks if c.name.startswith("worktree ")]
        self.assertEqual([c.status for c in worktree_checks], [fo.OK, fo.OK])
        self.assertEqual([c.detail for c in worktree_checks],
                         [f"created detached at {self.SHA[:12]} (origin/main)"] * 2)
        self.assertEqual([c.args[0][-1] for c in git.call_args_list], [self.SHA, self.SHA])
        self.resolver.assert_called_once_with(repo, fetch=True)

    def test_apply_syncs_the_session_hooks_and_names_any_refusal(self) -> None:
        """harmonic-forge#2218: run from the registered root, for this repo only;
        exit 3 (this checkout may not sync) is a failure here."""
        repo = self.make_repo("hooked")
        root = self.make_repo("registered")
        for code, status, detail in ((0, fo.OK, "synced"), (3, fo.FAIL, "why not")):
            def run(cmd, code=code):
                return (code, "why not") if "sync_pieces.py" in str(cmd[1]) else (0, "")
            with mock.patch.object(fo, "_run", side_effect=run) as calls, \
                    mock.patch.object(fo, "platform_source", return_value=root):
                checks = fo.apply(self.project(repo))
            [check] = [c for c in checks if c.name == "session hooks"]
            self.assertEqual((check.status, check.detail), (status, detail))
            self.assertEqual([c.args[0][1:] for c in calls.call_args_list
                              if "sync_pieces.py" in str(c.args[0][1])],
                             [[str(root / "tools/onboard/sync_pieces.py"),
                               "--project", str(repo)]])

    def test_apply_skips_a_repo_with_no_checkout(self) -> None:
        checks = fo.apply(self.project(None, repo=None))
        self.assertEqual([c.status for c in checks], [fo.SKIP])


class HookContentTests(unittest.TestCase):
    """harmonic-forge#547 preclose findings 2 and 3.

    `check_hooks` read only the event KEY NAMES and never a `command` string,
    which produced two failures with one root cause:

      * renaming or moving a platform hook script made every session in every
        consuming repo run a command that exits 2 and emits nothing — for
        `SessionStart` that is silent, indistinguishable from the pre-#547
        state the issue was filed about — while this tool reported green;
      * creating a `settings.json` containing a single `SessionStart` entry
        flipped a repo from FAIL to OK while it still carried zero PreToolUse
        guards, extinguishing a real guard-absence signal.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # harmonic-forge#1307: these exercise the project-file logic alone, so
        # the Forge lane hook set contributes nothing here; LaneHookSetCheckTests
        # covers the union.
        no_set = mock.patch.object(fo, "_lane_set", return_value=({}, None))
        no_set.start()
        self.addCleanup(no_set.stop)
        self.root = Path(self._tmp.name)
        self.script = self.root / "harmonic-forge" / "tools" / "hooks" / "belt_wakeup.py"
        self.script.parent.mkdir(parents=True)
        self.script.write_text("#!/usr/bin/env python3\n", encoding="utf-8")

    def _hooks(self, command: str, matcher: str = "startup|resume|clear|fork") -> dict:
        # Default is the FULL source set (harmonic-forge#560). This fixture used
        # to hard-code `startup|resume`, which is the shipped defect itself —
        # so every test built on it was asserting against a settings file that
        # could never wake a `/clear` session.
        # `require_ci_plan.py` is a required platform hook (harmonic-forge#918);
        # named bare so it needs no file on disk, as `_wired` names belt_wakeup.
        return {"SessionStart": [{"matcher": matcher,
                                  "hooks": [{"type": "command", "command": command}]}],
                "PreToolUse": [{"matcher": "Edit|Write|MultiEdit|NotebookEdit|Bash",
                                "hooks": [{"command": "python3 require_ci_plan.py"}]}],
                "UserPromptSubmit": [{"hooks": [{"command": "python3 grant_ci_plan_override.py"}]}]}

    def test_a_missing_required_hook_fails_the_hooks_check(self) -> None:
        """harmonic-forge#918: a repo that registers other hooks but not
        `require_ci_plan.py` lets a lane edit before reading the gate."""
        checkout = self.root / "norequired"
        (checkout / ".claude").mkdir(parents=True)
        hooks = self._hooks("python3 belt_wakeup.py")
        del hooks["PreToolUse"]
        (checkout / ".claude" / "settings.json").write_text(
            json.dumps({"hooks": hooks}), encoding="utf-8")
        check = fo.check_hooks(mf.Project(name="n", prefix="N", path=str(checkout)))
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("require_ci_plan.py", check.detail)

    def test_a_registration_that_leaves_a_guarded_tool_ungated_is_a_gap(self) -> None:
        """The matcher is a regex over tool names, not a substring: `NotebookEdit`
        contains `Edit`, and `Edit|Write` leaves `mise run check` (Bash) ungated."""
        full = self._hooks("python3 belt_wakeup.py")
        for matcher in ("NotebookEdit", "Edit|Write", "Edit|Write|MultiEdit|NotebookEdit",
                        "Read", "Edit(x)"):
            hooks = {**full, "PreToolUse": [{"matcher": matcher, "hooks": [
                {"command": "python3 require_ci_plan.py"}]}]}
            self.assertEqual(len(fo.required_hook_gaps(hooks)), 1, matcher)
        # `NotebookEdit` contains `Edit` as a substring and covers NONE of the
        # guarded tools except itself: the gap must name Edit as uncovered.
        notebook = {**full, "PreToolUse": [{"matcher": "NotebookEdit", "hooks": [
            {"command": "python3 require_ci_plan.py"}]}]}
        self.assertIn("does not cover Edit, Write, MultiEdit, Bash",
                      fo.required_hook_gaps(notebook)[0])
        covered = {**full, "PreToolUse": [
            {"matcher": "Edit|Write|MultiEdit|NotebookEdit",
             "hooks": [{"command": "python3 require_ci_plan.py"}]},
            {"matcher": "Bash", "hooks": [{"command": "python3 require_ci_plan.py"}]}]}
        self.assertEqual(fo.required_hook_gaps(covered), [])
        self.assertEqual(fo.required_hook_gaps({**full, "PreToolUse": [
            {"hooks": [{"command": "python3 require_ci_plan.py"}]}]}), [])  # no matcher = all

    def test_the_guard_registered_under_the_wrong_event_is_a_gap(self) -> None:
        hooks = self._hooks("python3 belt_wakeup.py")
        hooks.pop("PreToolUse")
        hooks["UserPromptSubmit"].append(
            {"hooks": [{"command": "python3 require_ci_plan.py"}]})
        self.assertTrue(any("not registered under PreToolUse" in g
                            for g in fo.required_hook_gaps(hooks)))

    def test_the_override_hook_is_required_alongside_the_guard(self) -> None:
        """A guard whose deny message says 'type ALLOW EDIT' with nothing to record
        the grant is un-liftable, and must not read as installed."""
        hooks = self._hooks("python3 belt_wakeup.py")
        hooks.pop("UserPromptSubmit")
        gaps = fo.required_hook_gaps(hooks)
        self.assertEqual(len(gaps), 1)
        self.assertIn("grant_ci_plan_override.py", gaps[0])

    def test_every_gap_is_reported_together_not_the_first_only(self) -> None:
        checkout = self.root / "manygaps"
        (checkout / ".claude").mkdir(parents=True)
        hooks = self._hooks("python3 belt_wakeup.py", matcher="startup|resume")
        hooks.pop("PreToolUse")
        hooks.pop("UserPromptSubmit")
        (checkout / ".claude" / "settings.json").write_text(
            json.dumps({"hooks": hooks}), encoding="utf-8")
        check = fo.check_hooks(mf.Project(name="m", prefix="M", path=str(checkout)))
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("belt_wakeup.py", check.detail)
        self.assertIn("require_ci_plan.py", check.detail)
        self.assertIn("grant_ci_plan_override.py", check.detail)

    def test_an_older_belt_gap_is_not_shadowed_by_the_required_hook_gap(self) -> None:
        checkout = self.root / "bothgaps"
        (checkout / ".claude").mkdir(parents=True)
        hooks = self._hooks("python3 belt_wakeup.py", matcher="startup|resume")
        del hooks["PreToolUse"]
        (checkout / ".claude" / "settings.json").write_text(
            json.dumps({"hooks": hooks}), encoding="utf-8")
        check = fo.check_hooks(mf.Project(name="b", prefix="B", path=str(checkout)))
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("belt_wakeup.py", check.detail)

    def test_the_shipped_startup_resume_matcher_is_reported_as_a_gap(self) -> None:
        """harmonic-forge#560, stated as the check that would have caught it.

        `clear` is a distinct SessionStart source, so `startup|resume` never
        fired for `lane<N> /clear` — the launch the operator actually uses.
        Nothing errored; the hook simply never ran.
        """
        hooks = self._hooks("python3 belt_wakeup.py", matcher="startup|resume")
        self.assertEqual(fo.sessionstart_source_gaps(hooks), ["clear", "fork"])

    def test_full_coverage_reports_no_gap(self) -> None:
        self.assertEqual(
            fo.sessionstart_source_gaps(self._hooks("python3 belt_wakeup.py")), [])

    def test_a_repo_not_wiring_the_wakeup_at_all_is_not_a_source_gap(self) -> None:
        """Absent is a different finding from mis-matched, and conflating them
        would make this check fire on every repo that legitimately has no
        wake-up hook."""
        hooks = self._hooks("python3 something_else.py", matcher="startup")
        self.assertEqual(fo.sessionstart_source_gaps(hooks), [])

    def test_a_source_gap_fails_the_hooks_check(self) -> None:
        """It must FAIL, not warn. A wake-up that never fires for the launch
        path in daily use reads green while the session is unguarded."""
        checkout = self.root / "gaprepo"
        (checkout / ".claude").mkdir(parents=True)
        (checkout / ".claude" / "settings.json").write_text(
            json.dumps({"hooks": self._hooks(
                f'python3 "{self.root}/harmonic-forge/tools/hooks/belt_wakeup.py"',
                matcher="startup|resume")}),
            encoding="utf-8")
        check = fo.check_hooks(mf.Project(name="g", prefix="G", path=str(checkout)))
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("clear", check.detail)

    def test_resolvable_target_reports_nothing_missing(self) -> None:
        hooks = self._hooks(f'python3 "{self.root}/harmonic-forge/tools/hooks/belt_wakeup.py"')
        self.assertEqual(fo.unresolvable_hook_targets(hooks), [])

    def test_renamed_script_is_reported(self) -> None:
        """The exact scenario: rename the script, every repo silently no-ops."""
        hooks = self._hooks(
            f'python3 "{self.root}/harmonic-forge/tools/hooks/belt_wakeup_RENAMED.py"')
        missing = fo.unresolvable_hook_targets(hooks)
        self.assertEqual(len(missing), 1)
        self.assertIn("belt_wakeup_RENAMED.py", missing[0])

    def test_home_expansion_is_handled(self) -> None:
        with mock.patch.dict(os.environ, {"HOME": str(self.root)}):
            hooks = self._hooks(
                'python3 "${HOME}/harmonic-forge/tools/hooks/belt_wakeup.py"')
            self.assertEqual(fo.unresolvable_hook_targets(hooks), [])
            gone = self._hooks(
                'python3 "${HOME}/harmonic-forge/tools/hooks/nope.py"')
            self.assertEqual(len(fo.unresolvable_hook_targets(gone)), 1)

    def test_non_platform_commands_are_not_inspected(self) -> None:
        """A project's own hook is not this tool's business."""
        hooks = self._hooks("python3 ./scripts/my_own_hook.py")
        self.assertEqual(fo.unresolvable_hook_targets(hooks), [])

    def test_every_event_is_scanned_not_just_the_first(self) -> None:
        hooks = self._hooks(f'python3 "{self.root}/harmonic-forge/tools/hooks/belt_wakeup.py"')
        hooks["PreToolUse"] = [{"matcher": "Bash", "hooks": [
            {"type": "command",
             "command": f'python3 "{self.root}/harmonic-forge/tools/hooks/absent.py"'}]}]
        missing = fo.unresolvable_hook_targets(hooks)
        self.assertEqual(len(missing), 1)
        self.assertIn("absent.py", missing[0])

    def test_malformed_hook_entries_do_not_crash(self) -> None:
        for hooks in ({"SessionStart": "not-a-list"},
                      {"SessionStart": [None]},
                      {"SessionStart": [{"hooks": None}]},
                      {"SessionStart": [{"hooks": [{"command": 3}]}]}):
            with self.subTest(hooks=hooks):
                self.assertEqual(fo.unresolvable_hook_targets(hooks), [])

    def test_guard_count_distinguishes_a_lone_sessionstart(self) -> None:
        """Finding 3: one event must not read the same as a full guard set."""
        checkout = self.root / "repo"
        (checkout / ".claude").mkdir(parents=True)
        (checkout / ".claude" / "settings.json").write_text(
            json.dumps({"hooks": self._hooks(
                f'python3 "{self.root}/harmonic-forge/tools/hooks/belt_wakeup.py"')}),
            encoding="utf-8")
        project = mf.Project(name="x", prefix="X", path=str(checkout))
        check = fo.check_hooks(project)
        self.assertEqual(check.status, fo.OK)
        self.assertIn("1 PreToolUse matcher(s)", check.detail)

    def test_unresolvable_target_fails_the_check(self) -> None:
        checkout = self.root / "repo2"
        (checkout / ".claude").mkdir(parents=True)
        (checkout / ".claude" / "settings.json").write_text(
            json.dumps({"hooks": self._hooks(
                f'python3 "{self.root}/harmonic-forge/tools/hooks/gone.py"')}),
            encoding="utf-8")
        project = mf.Project(name="y", prefix="Y", path=str(checkout))
        check = fo.check_hooks(project)
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("gone.py", check.detail)


def _hermetic_home(case: unittest.TestCase, root: Path) -> Path:
    """A temporary HOME whose `harmonic-forge` is the checkout under test
    (harmonic-forge#1307 CI rework). `unresolvable_hook_targets` resolves
    `${HOME}/harmonic-forge/...` against the host's HOME, which is right in
    production and wrong in a test: on a CI runner there is no
    `~/harmonic-forge`, and locally it is the canonical checkout, not this one.
    Same pattern as `test_home_expansion_is_handled`.

    harmonic-forge#1525: XDG_CONFIG_HOME is pinned to `<home>/.config`, which
    declares `lane_hook_overlay = "operator"`, so `_lane_set` reads the
    fixture's declaration, never the operator's `instance.toml`; the root is pinned too (#1526 B2)."""
    home = root / "home"
    home.mkdir()
    (home / "harmonic-forge").symlink_to(fo._THIS_CHECKOUT)
    _declare_overlay(home, "operator")
    patcher = mock.patch.dict(os.environ, {"HOME": str(home), "HARMONIC_FORGE_ROOT": str(fo._THIS_CHECKOUT),
                                           "XDG_CONFIG_HOME": str(home / ".config")})
    patcher.start()
    case.addCleanup(patcher.stop)
    return home


def _declare_overlay(home: Path, value: str | None) -> None:
    """Write (None: remove) `<home>/.config/harmonic-forge/instance.toml`."""
    path = home / ".config" / "harmonic-forge" / "instance.toml"
    if value is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'lane_hook_overlay = "{value}"\n', encoding="utf-8")


class LaneHookSetCheckTests(unittest.TestCase):
    """harmonic-forge#1307 Part 7: the hooks check judges coverage over the
    Forge lane hook set plus the project's own hooks."""

    SET = Path(__file__).resolve().parents[1] / "lane" / "lane_hooks.json"
    OVERLAY = Path(__file__).resolve().parents[1] / "lane" / "lane_hooks.operator.json"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = _hermetic_home(self, self.root)

    def _project(self, name: str, settings: dict) -> mf.Project:
        checkout = self.root / name
        (checkout / ".claude").mkdir(parents=True)
        (checkout / ".claude" / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        return mf.Project(name=name, prefix="Z", path=str(checkout))

    def _set_entry(self, script: str) -> tuple[str, dict]:
        for path in (self.SET, self.OVERLAY):  # rendered as the operator layout (harmonic-forge#1526)
            data = json.loads(path.read_text(encoding="utf-8").replace("@FORGE_ROOT@", "${HOME}/harmonic-forge"))
            for event, blocks in data["hooks"].items():
                for block in blocks:
                    for handler in block["hooks"]:
                        if script in handler["command"]:
                            return event, {"matcher": block.get("matcher"), "hooks": [dict(handler)]}
        raise AssertionError(script)

    #: A project-only hook, so a hooks block is present but carries no set entry.
    OWN = {"Stop": [{"hooks": [{"type": "command", "command": "true"}]}]}

    def test_a_required_hook_in_the_set_satisfies_the_check(self) -> None:
        """A project that has removed `require_ci_plan.py` (class A, in the set)
        is not reported: the set covers it at every lane launch."""
        check = fo.check_hooks(self._project("noreq", {"hooks": self.OWN}))
        self.assertEqual(check.status, fo.OK, check.detail)
        self.assertNotIn("require_ci_plan.py", check.detail)

    def test_a_project_with_no_hooks_of_its_own_fails(self) -> None:
        """Pass 2 survivor 3: the set guards lane sessions only."""
        for settings in ({"permissions": {}}, {"hooks": {}}):
            with self.subTest(settings=settings):
                check = fo.check_hooks(self._project(f"bare{len(settings)}{id(settings)}", settings))
                self.assertEqual(check.status, fo.FAIL)
                self.assertIn("declares no hooks block", check.detail)

    def test_a_project_hook_counts_as_project_specific(self) -> None:
        check = fo.check_hooks(self._project("own", {"hooks": self.OWN}))
        self.assertEqual(check.status, fo.OK, check.detail)
        self.assertIn("75 from the Forge set, 1 project-specific, 0 removable", check.detail)

    def test_a_byte_identical_class_a_entry_is_counted_removable(self) -> None:
        event, block = self._set_entry("require_ci_plan.py")
        check = fo.check_hooks(self._project("dup", {"hooks": {event: [block]}}))
        self.assertEqual(check.status, fo.OK, check.detail)
        self.assertIn("0 project-specific, 1 removable", check.detail)

    def test_a_doubled_entry_fails_the_hooks_check(self) -> None:
        """Same script, same event, a different command string: it runs twice."""
        event, block = self._set_entry("deny_cross_session_contact.py")
        block["hooks"][0]["command"] = (
            'python3 "${CLAUDE_PROJECT_DIR}/tools/hooks/deny_cross_session_contact.py"')
        check = fo.check_hooks(self._project("doubled", {"hooks": {event: [block]}}))
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("deny_cross_session_contact.py runs twice", check.detail)

    def test_a_different_timeout_is_a_doubled_entry(self) -> None:
        event, block = self._set_entry("block_data_migration_close.py")
        block["hooks"][0]["timeout"] = 5
        check = fo.check_hooks(self._project("timeout", {"hooks": {event: [block]}}))
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("differs from the set's 25", check.detail)

    def test_a_copy_without_on_failure_is_a_doubled_entry(self) -> None:
        """harmonic-forge#1617."""
        event, block = self._set_entry("block_data_migration_close.py")
        self.assertEqual(block["hooks"][0].pop("onFailure"), "block")
        check = fo.check_hooks(self._project("onfailure", {"hooks": {event: [block]}}))
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("onFailure None differs from the set's block", check.detail)

    def test_an_unloadable_set_fails_every_project(self) -> None:
        with mock.patch.object(fo, "platform_source", lambda: self.root):  # no tools/lane set there
            for name in ("a", "b"):
                check = fo.check_hooks(self._project(name, {"hooks": self.OWN}))
                self.assertEqual(check.status, fo.FAIL)
                self.assertIn("lane hook set does not load", check.detail)

    def test_the_set_validates_against_this_checkout(self) -> None:
        data, error = fo._lane_set()
        self.assertIsNone(error)
        self.assertTrue(data["hooks"])

    def test_the_declared_overlay_is_the_set_check_hooks_judges(self) -> None:
        """Test Case 7 (harmonic-forge#1525): with "operator" declared, a
        project entry for an overlay hook whose command string differs from
        the set's is DOUBLED; with no declaration the set does not load."""
        event, block = self._set_entry("enforce_belt_arming.py")
        self.assertEqual((event, block["matcher"]),
                         ("PreToolUse", "Monitor|CronCreate|Skill|Bash|Write|Edit|MultiEdit|NotebookEdit"))
        block["hooks"][0]["command"] = 'python3 "${HOME}/harmonic-forge/tools/hooks/enforce_belt_arming.py"'
        check = fo.check_hooks(self._project("belt", {"hooks": {event: [block]}}))
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("enforce_belt_arming.py runs twice", check.detail)
        _declare_overlay(self.home, None)
        check = fo.check_hooks(self._project("undeclared", {"hooks": self.OWN}))
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("the Forge lane hook set does not load", check.detail)
        self.assertIn("not declared", check.detail)

    def test_a_worktree_with_a_doubled_entry_is_reported(self) -> None:
        repo = self.root / "wtrepo"
        repo.mkdir()

        def run(*args, cwd=None):
            return subprocess.run(["git", "-C", str(cwd or repo), *args],
                                  capture_output=True, text=True, check=True)
        run("init", "-q", "-b", "main")
        _quiet_git_repo(run)
        (repo / "f").write_text("x")
        run("add", "-A")
        run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "one")
        lanes = self.root / "lanes"
        lanes.mkdir()
        lane2 = lanes / "wtrepo-lane2"
        run("worktree", "add", "-q", "--detach", str(lane2), "HEAD")
        event, block = self._set_entry("deny_cross_session_contact.py")
        block["hooks"][0]["command"] = "python3 /x/tools/hooks/deny_cross_session_contact.py"
        (lane2 / ".claude").mkdir()
        (lane2 / ".claude" / "settings.json").write_text(json.dumps({"hooks": {event: [block]}}))
        project = mf.Project(
            name="wtrepo", prefix="W", path=str(repo), worktree_dir=str(lanes),
            protocol=mf.Protocol(
                worktree_name="{checkout}-lane{lane}", l1_post_task="l1-post",
                lane_comment_task="lane-comment", gate_checkout_task="gate-checkout",
                lane3_begin_task="lane3-begin", lane3_end_task="lane3-end", gate_task="check",
                runs_lane3=False))
        self.assertEqual(fo.stale_worktree_hook_gaps(project), [lane2.name])


class SnapshotFloorTests(unittest.TestCase):
    """harmonic-forge#1307 pass 2 survivor 3 (AC3): a project whose settings
    were frozen into a hook snapshot keeps every class-B entry of it, since a
    non-lane session runs only what its own file wires."""

    FORGE = "vitalharmony/harmonic-forge"
    FORGE_SETTINGS = Path(__file__).resolve().parents[2] / ".claude" / "settings.json"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = _hermetic_home(self, self.root)
        self.settings = json.loads(self.FORGE_SETTINGS.read_text(encoding="utf-8"))

    def _check(self, settings: dict, repo: str | None = FORGE) -> fo.Check:
        checkout = self.root / "forge"
        (checkout / ".claude").mkdir(parents=True, exist_ok=True)
        (checkout / ".claude" / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        return fo.check_hooks(mf.Project(name="harmonic-forge", prefix="F",
                                         path=str(checkout), repo=repo))

    def _without(self, script: str) -> dict:
        settings = json.loads(json.dumps(self.settings))
        for event, blocks in settings["hooks"].items():
            for block in blocks:
                block["hooks"] = [h for h in block["hooks"] if script not in h.get("command", "")]
            settings["hooks"][event] = [b for b in blocks if b["hooks"]]
        return settings

    def test_both_snapshotted_repos_have_a_snapshot(self) -> None:
        self.assertIsNotNone(fo.frozen_hook_snapshot(self.FORGE))
        self.assertIsNotNone(fo.frozen_hook_snapshot("vitalharmony/hrse"))
        self.assertIsNone(fo.frozen_hook_snapshot("vitalharmony/cymagraph-infra"))

    def test_forge_settings_as_committed_meet_the_floor(self) -> None:
        check = self._check(self.settings)
        self.assertEqual(check.status, fo.OK, check.detail)

    def test_deleting_batch_gate_from_forge_settings_fails(self) -> None:
        """K-20: `batch_gate.py` acts without LANE (class B)."""
        check = self._check(self._without("batch_gate.py"))
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("batch_gate.py", check.detail)
        self.assertIn("non-lane session", check.detail)

    def test_deleting_a_lane_only_entry_does_not_fail(self) -> None:
        """Class A: the set covers `require_ci_plan.py` in every lane session."""
        check = self._check(self._without("require_ci_plan.py"))
        self.assertNotIn("non-lane session", check.detail)

    def test_a_lane_only_hook_of_a_side_that_is_off_is_not_owed(self) -> None:
        """harmonic-forge#2158: turning a side off does not make its class-A hook class B."""
        for value, script in (("belt", "memory_fold_notice.py"), ("learning", "grant_loop_override.py"),
                              ("none", "memory_fold_notice.py"), ("none", "grant_loop_override.py")):
            with self.subTest(value=value, script=script):
                _declare_overlay(self.home, value)
                check = self._check(self._without(script))
                self.assertNotIn("non-lane session", check.detail)
                self.assertIn("batch_gate.py", self._check(self._without("batch_gate.py")).detail)

    def test_none_needs_no_overlay_file(self) -> None:
        """harmonic-forge#2158: "none" launches the core set without the overlay file."""
        lane = self.root / "launcher" / "tools" / "lane"
        lane.mkdir(parents=True)
        (lane / "lane_hooks.json").write_bytes(
            (fo._THIS_CHECKOUT / "tools" / "lane" / "lane_hooks.json").read_bytes())
        with mock.patch.object(fo, "platform_source", return_value=self.root / "launcher"):
            for value, loads in (("none", True), ("belt", False)):
                with self.subTest(value=value):
                    _declare_overlay(self.home, value)
                    data, error = fo._lane_set()
                    self.assertEqual((bool(data), error is None), (loads, loads), error)

    def test_a_shortened_class_b_timeout_fails(self) -> None:
        settings = json.loads(json.dumps(self.settings))
        for block in settings["hooks"]["Stop"]:
            for handler in block["hooks"]:
                if "block_batch_stop.py" in handler["command"]:
                    handler["timeout"] = 1
        check = self._check(settings)
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("block_batch_stop.py", check.detail)

    def test_a_missing_script_still_fails_under_the_temporary_home(self) -> None:
        """The existence check is not hollowed out by the hermetic HOME: a set
        path to a script the checkout does not have still FAILs."""
        settings = json.loads(json.dumps(self.settings))
        settings["hooks"]["Stop"].append({"hooks": [{
            "type": "command",
            "command": 'python3 "${HOME}/harmonic-forge/tools/hooks/no_such_hook.py"'}]})
        check = self._check(settings)
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn(f"{self.home}/harmonic-forge/tools/hooks/no_such_hook.py", check.detail)
        self.assertIn("do not exist", check.detail)

    def test_a_project_without_a_snapshot_has_no_floor(self) -> None:
        check = self._check(self._without("batch_gate.py"), repo="example/none")
        self.assertNotIn("non-lane session", check.detail)

    def test_the_forge_snapshot_names_its_source(self) -> None:
        snapshot = fo.frozen_hook_snapshot(self.FORGE)
        self.assertEqual(snapshot["source"]["path"], ".claude/settings.json")
        # harmonic-forge#1777: re-frozen from the branch head that unwired the
        # transaction-log and downshift hooks; the two transaction-log
        # project_specific items went with them. Preclose pass 1 S3: a squash
        # merge keeps no branch commit, so the source names the settings.json
        # blob (content-addressed, the same blob the squash commit carries)
        # and claims no commit.
        self.assertNotIn("commit", snapshot["source"])
        self.assertEqual(snapshot["source"]["blob"], "fc484877447ffbfbf54eb81f43766ce9bec2615a")
        self.assertEqual(len(snapshot["entries"]), 63)
        self.assertEqual(len(snapshot["project_specific"]), 5)


class SessionStartMatcherSemanticsTests(unittest.TestCase):
    """harmonic-forge#560 preclose. A matcher is a REGEX, not a pipe list.

    The first draft split on "|" and tested membership, which got the one
    common case right and every other case wrong.
    """

    def _wired(self, *matchers):
        return {"SessionStart": [
            {"matcher": m, "hooks": [{"command": "python3 belt_wakeup.py"}]}
            for m in matchers]}

    def test_coverage_accumulates_across_blocks(self):
        """Returning on the FIRST block naming the hook reported a split
        configuration as covering only half. Not hypothetical: this same change
        establishes the two-block shape by adding a `compact` block."""
        self.assertEqual(
            fo.sessionstart_source_gaps(self._wired("startup|resume", "clear|fork")),
            [])

    def test_an_omitted_matcher_matches_everything(self):
        self.assertEqual(fo.sessionstart_source_gaps(self._wired(None)), [])

    def test_a_catch_all_regex_matches_everything(self):
        self.assertEqual(fo.sessionstart_source_gaps(self._wired(".*")), [])

    def test_matching_is_unanchored_like_the_runtime(self):
        """Claude Code dispatches with `new RegExp(m).test(source)`, which is
        unanchored. A stricter check here would report a gap for a matcher that
        actually fires — a check disagreeing with the thing it checks is worse
        than no check."""
        self.assertEqual(fo.sessionstart_source_gaps(self._wired("start|resum|clea|for")),
                         [])

    def test_an_invalid_regex_covers_nothing(self):
        gaps = fo.sessionstart_source_gaps(self._wired("*[unclosed"))
        self.assertEqual(gaps, list(fo.WAKEUP_SOURCES))

    def test_a_malformed_sessionstart_block_does_not_raise(self):
        """It returned a Check on every other malformed input and raised
        AttributeError on this one, which escaped `main` and aborted every
        remaining project in the manifest."""
        self.assertEqual(fo.sessionstart_source_gaps({"SessionStart": ["oops"]}), [])


class AdvanceStaleWorktreeTests(unittest.TestCase):
    """harmonic-forge#560 preclose follow-up: nothing ever advanced a worktree.

    `apply()` created missing worktrees and stopped there, so a hook fix merged
    to `main` reached the main checkout only — and the lane launchers run in the
    worktrees. Nine lane worktrees kept the broken matcher through the merge.

    The three refusals below are each a lesson, not a precaution.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # harmonic-forge#1307: the worktree checks here are about the project
        # file; the Forge lane hook set's own coverage is tested elsewhere.
        no_set = mock.patch.object(fo, "_lane_set", return_value=({}, None))
        no_set.start()
        self.addCleanup(no_set.stop)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self._git("init", "-q", "-b", "main")
        _quiet_git_repo(self._git)
        (self.repo / "f.txt").write_text("x")
        self._git("add", "-A")
        self._git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "one")

    def _git(self, *args, cwd=None):
        return subprocess.run(["git", "-C", str(cwd or self.repo), *args],
                              capture_output=True, text=True)

    def _worktree(self, name):
        path = self.root / name
        self._git("worktree", "add", "-q", "--detach", str(path), "HEAD")
        return path

    def test_a_clean_detached_worktree_is_safe(self):
        ok, why = fo._worktree_is_safe_to_advance(self._worktree("wt"))
        self.assertTrue(ok, why)

    def test_uncommitted_changes_refuse(self):
        """`git checkout` carries uncommitted tracked changes ACROSS the
        switch rather than isolating them, so advancing would not merely risk
        someone's work — it would silently relocate it."""
        path = self._worktree("dirty")
        (path / "f.txt").write_text("changed")
        ok, why = fo._worktree_is_safe_to_advance(path)
        self.assertFalse(ok)
        self.assertIn("uncommitted", why)

    def test_a_worktree_on_a_branch_refuses(self):
        """A worktree on a branch is a branch OWNER. Advancing it moves that
        ref out from under whoever holds it."""
        path = self.root / "onbranch"
        self._git("worktree", "add", "-q", "-b", "someones-work", str(path), "HEAD")
        ok, why = fo._worktree_is_safe_to_advance(path)
        self.assertFalse(ok)
        self.assertIn("not detached", why)

    def test_a_live_lane3_gate_refuses(self):
        """hrse#1757, exactly. A checkout landing on a worktree mid-gate is the
        incident that issue was filed for — and the Lane 1 session that caused
        it was doing precisely this: advancing lane worktrees after a merge."""
        path = self._worktree("gating")
        git_dir = Path(self._git("rev-parse", "--absolute-git-dir", cwd=path).stdout.strip())
        (git_dir / "LANE3_ACTIVE").write_text(f"owner_pid={os.getpid()}\n")
        ok, why = fo._worktree_is_safe_to_advance(path)
        self.assertFalse(ok)
        self.assertIn("live pid", why)

    def test_a_dead_owner_does_not_block(self):
        """The dead-owner branch is deliberate and must stay: refusing on any
        marker at all would deadlock every worktree whose gate ended without
        cleanup, which is the failure hrse#1757's own file documents."""
        path = self._worktree("stalegate")
        git_dir = Path(self._git("rev-parse", "--absolute-git-dir", cwd=path).stdout.strip())
        (git_dir / "LANE3_ACTIVE").write_text("owner_pid=999999999\n")
        ok, why = fo._worktree_is_safe_to_advance(path)
        self.assertTrue(ok, why)

    def _write_marker_with(self, writer: str, path: Path, owner: int) -> Path:
        """harmonic-forge#1689: a marker written by a real writer, the owner pid
        passed in rather than read from the test runner's process tree."""
        git_dir = Path(self._git("rev-parse", "--absolute-git-dir", cwd=path).stdout.strip())
        marker = git_dir / "LANE3_ACTIVE"
        if writer == "check_lane3_ready":
            import importlib.util  # noqa: PLC0415
            spec = importlib.util.spec_from_file_location(
                "check_lane3_ready_1689", HERE.parent / "gh" / "check_lane3_ready.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            with mock.patch.object(module, "_marker", return_value=marker), \
                 mock.patch("sys.stderr", new_callable=io.StringIO):
                module.mark_active(owner=owner)
        else:
            import test_lane_tasks_marker as floor  # noqa: PLC0415
            forge = self.root / f"forge-{owner}"
            floor.stub_forge(forge, str(owner))
            proc = floor.run_floor_lane3_begin(path, forge, self.root)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(marker.is_file())
        return marker

    def test_ac4_both_writers_markers_engage_the_advance_guard(self):
        live, dead = os.getpid(), 999999999
        for writer in ("check_lane3_ready", "floor"):
            with self.subTest(writer=writer, owner="live"):
                path = self._worktree(f"{writer}-live")
                self._write_marker_with(writer, path, live)
                ok, why = fo._worktree_is_safe_to_advance(path)
                self.assertFalse(ok)
                self.assertIn(f"LANE3_ACTIVE held by live pid {live}", why)
            with self.subTest(writer=writer, owner="dead"):  # control, not a kill
                path = self._worktree(f"{writer}-dead")
                self._write_marker_with(writer, path, dead)
                ok, why = fo._worktree_is_safe_to_advance(path)
                self.assertTrue(ok, why)

    def test_ac5_marker_owner_reads_both_writers(self):
        sys.path.insert(0, str(HERE.parent / "lane"))
        import lane3_marker  # noqa: PLC0415
        for writer, owner in (("check_lane3_ready", 4242), ("floor", 5151)):
            with self.subTest(writer=writer):
                path = self._worktree(f"{writer}-roundtrip")
                marker = self._write_marker_with(writer, path, owner)
                self.assertEqual(lane3_marker.marker_owner(marker), owner)

    def test_a_malformed_marker_does_not_block(self):
        path = self._worktree("badmarker")
        git_dir = Path(self._git("rev-parse", "--absolute-git-dir", cwd=path).stdout.strip())
        (git_dir / "LANE3_ACTIVE").write_text("garbage\n")
        self.assertTrue(fo._worktree_is_safe_to_advance(path)[0])

    # harmonic-forge#1692: the guard ages the marker by mtime against
    # lane3_marker's limit, as lane3_marker.refusal does.

    def _live_marker(self, name):
        path = self._worktree(name)
        git_dir = Path(self._git("rev-parse", "--absolute-git-dir", cwd=path).stdout.strip())
        marker = git_dir / "LANE3_ACTIVE"
        marker.write_text(f"owner_pid={os.getpid()}\n")
        return path, marker

    #: Far from the wall clock, so a guard that ignores `now` reads a
    #: marker this old as stale whatever the injected `now` says.
    _T = 1_000_000_000.0

    def test_a_live_owner_marker_older_than_the_limit_does_not_block(self):
        path, marker = self._live_marker("oldgate")
        os.utime(marker, (self._T, self._T))
        limit = fo._lane3_marker_module().MARKER_MAX_AGE_SECONDS
        ok, why = fo._worktree_is_safe_to_advance(path, now=self._T + limit + 1)
        self.assertTrue(ok, why)
        self.assertIn("stale", why)

    def test_a_live_owner_marker_exactly_at_the_limit_still_refuses(self):
        path, marker = self._live_marker("boundarygate")
        os.utime(marker, (self._T, self._T))
        limit = fo._lane3_marker_module().MARKER_MAX_AGE_SECONDS
        ok, why = fo._worktree_is_safe_to_advance(path, now=self._T + limit)
        self.assertFalse(ok, why)
        self.assertIn(f"live pid {os.getpid()}", why)

    def test_the_limit_is_lane3_markers_not_a_local_copy(self):
        self.assertEqual(fo._lane3_marker_module().MARKER_MAX_AGE_SECONDS, 12 * 3600)
        source = Path(fo.__file__).read_text(encoding="utf-8")
        self.assertNotRegex(source, r"12\s*\*\s*3600|43200|43_200")

    def _guard_with_marker_stat_raising(self, name, exc_type, code):
        """Run the guard with `os.stat` of the marker raising `code`."""
        path, marker = self._live_marker(name)
        real_stat = os.stat
        calls = []

        def fake_stat(target, *args, **kwargs):
            if Path(target) == marker:
                calls.append(target)
                raise exc_type(code, os.strerror(code), str(target))
            return real_stat(target, *args, **kwargs)

        with mock.patch.object(fo.os, "stat", fake_stat):
            result = fo._worktree_is_safe_to_advance(path)
        self.assertEqual(len(calls), 1, "the guard never stat'ed the marker")
        return result

    def test_a_marker_whose_stat_raises_enoent_is_absent(self):
        ok, why = self._guard_with_marker_stat_raising(
            "enoentgate", FileNotFoundError, errno.ENOENT)
        self.assertTrue(ok, why)
        self.assertEqual(why, "clean, detached, no live gate")

    def test_a_marker_whose_stat_raises_eacces_refuses(self):
        ok, why = self._guard_with_marker_stat_raising(
            "eaccesgate", PermissionError, errno.EACCES)
        self.assertFalse(ok, why)
        self.assertIn("EACCES", why)

    def test_a_marker_whose_stat_raises_eloop_refuses(self):
        ok, why = self._guard_with_marker_stat_raising(
            "eloopgate", OSError, errno.ELOOP)
        self.assertFalse(ok, why)
        self.assertIn("ELOOP", why)

    def test_a_marker_path_that_is_a_directory_is_absent(self):
        path = self._worktree("dirgate")
        git_dir = Path(self._git("rev-parse", "--absolute-git-dir", cwd=path).stdout.strip())
        (git_dir / "LANE3_ACTIVE").mkdir()
        ok, why = fo._worktree_is_safe_to_advance(path)
        self.assertTrue(ok, why)
        self.assertEqual(why, "clean, detached, no live gate")

    def test_lane3_marker_loads_once_however_many_worktrees(self):
        gate = str((fo._THIS_CHECKOUT / "tools" / "lane" / "lane3_marker.py")
                   .resolve().parents[1] / "gate")
        saved = list(sys.path)
        self.addCleanup(lambda: sys.path.__setitem__(slice(None), saved))
        fo._lane3_marker_module.cache_clear()
        self.addCleanup(fo._lane3_marker_module.cache_clear)
        before = sys.path.count(gate)
        for name in ("loadone", "loadtwo"):
            path, _ = self._live_marker(name)
            self.assertFalse(fo._worktree_is_safe_to_advance(path)[0])
        self.assertLessEqual(sys.path.count(gate) - before, 1)

    def test_reconciliation_uses_declared_path_and_ignores_disabled_lane3(self):
        lanes = self.root / "lanes"
        lanes.mkdir()
        lane2 = lanes / "lane2-repo"
        lane3 = lanes / "lane3-repo"
        for path in (lane2, lane3):
            self._git("worktree", "add", "-q", "--detach", str(path), "HEAD")
            settings = path / ".claude" / "settings.json"
            settings.parent.mkdir(parents=True)
            settings.write_text(json.dumps({"hooks": {"SessionStart": [{
                "matcher": "startup|resume",
                "hooks": [{"command": "python3 belt_wakeup.py"}],
            }]}}))
        project = mf.Project(
            name="repo", prefix="R", path=str(self.repo), worktree_dir=str(lanes),
            protocol=mf.Protocol(
                worktree_name="lane{lane}-{checkout}", l1_post_task="l1-post",
                lane_comment_task="lane-comment", gate_checkout_task="gate-checkout",
                lane3_begin_task="lane3-begin", lane3_end_task="lane3-end", gate_task="check",
                runs_lane3=False))

        self.assertEqual(fo.stale_worktree_hook_gaps(project), [lane2.name])
        with mock.patch.object(fo, "_worktree_is_safe_to_advance",
                               return_value=(True, "safe")) as safety, \
                mock.patch.object(fo, "resolve_remote_main", return_value=("a" * 40, "")):
            checks = fo.advance_stale_worktrees(project, dry_run=True)
        safety.assert_called_once_with(lane2)
        self.assertEqual([check.name for check in checks], [f"worktree {lane2.name}"])
        self.assertEqual(checks[0].detail, f"would advance to {'a' * 12}")


class WorktreeCommitCurrencyTests(unittest.TestCase):
    """harmonic-forge#746: the existing worktree check measured hook drift,
    not commit drift, so a worktree 90 commits behind origin/main read
    identically to a current one. Each test here is the live incident's own
    state, reproduced hermetically."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self._git("init", "-q", "-b", "main")
        _quiet_git_repo(self._git)
        (self.repo / "f.txt").write_text("x")
        self._git("add", "-A")
        self._git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "one")
        # A real `origin` remote, so `origin/main` exists to compare against
        # -- `worktree_commit_currency` reads that ref directly, never a
        # local `main` branch, matching how `check_worktrees` fetches it.
        self.origin = self.root / "origin.git"
        self._git("init", "-q", "--bare", str(self.origin))
        _quiet_git_repo(self._git, cwd=self.origin, receiver=True)
        self._git("remote", "add", "origin", str(self.origin))
        self._git("push", "-q", "origin", "main")

    def _git(self, *args, cwd=None):
        return subprocess.run(["git", "-C", str(cwd or self.repo), *args],
                              capture_output=True, text=True)

    def _worktree(self, name):
        path = self.root / name
        self._git("worktree", "add", "-q", "--detach", str(path), "HEAD")
        return path

    def _main(self):
        """origin's main, as `check_worktrees` resolves it (harmonic-forge#1650)."""
        return self._git("ls-remote", "origin", "refs/heads/main").stdout.split("\t")[0]

    def _commit_to_main(self, n=1):
        for i in range(n):
            (self.repo / "f.txt").write_text(f"x{i}")
            self._git("add", "-A")
            self._git("-c", "user.email=t@t", "-c", "user.name=t",
                      "commit", "-qm", f"advance {i}")
        self._git("push", "-q", "origin", "main")

    def test_current_worktree_reports_current(self):
        path = self._worktree("wt")
        self._git("fetch", "-q", "origin", "main", cwd=path)
        currency = fo.worktree_commit_currency(path, self._main())
        self.assertEqual(currency.state, "current")
        self.assertFalse(currency.failing)

    def test_worktree_behind_the_threshold_is_not_stale(self):
        path = self._worktree("wt")
        self._commit_to_main(fo.STALE_WORKTREE_BEHIND_THRESHOLD)
        self._git("fetch", "-q", "origin", "main", cwd=path)
        currency = fo.worktree_commit_currency(path, self._main())
        self.assertEqual(currency.state, "current", currency.detail)
        self.assertFalse(currency.failing)

    def test_worktree_past_the_threshold_is_stale(self):
        """The live incident: 90 commits behind, and the existing check read
        `ok` because it only ever compared settings.json."""
        path = self._worktree("wt")
        self._commit_to_main(fo.STALE_WORKTREE_BEHIND_THRESHOLD + 1)
        self._git("fetch", "-q", "origin", "main", cwd=path)
        currency = fo.worktree_commit_currency(path, self._main())
        self.assertEqual(currency.state, "stale")
        self.assertTrue(currency.failing)
        self.assertIn(str(fo.STALE_WORKTREE_BEHIND_THRESHOLD + 1), currency.detail)

    def test_a_worktree_on_an_unmerged_branch_is_reported_as_branch_not_stale(self):
        """AC5: HRSE2-lane3 at 1459ef2c with PR #2022 open was the live
        case -- behind-main is the wrong predicate for an unmerged feature
        branch, and advancing it would discard in-flight Lane 2 work. The
        behind-count is still reported, per AC2's "every lane worktree"."""
        path = self.root / "onbranch"
        self._git("worktree", "add", "-q", "-b", "someones-work", str(path), "HEAD")
        (path / "own.txt").write_text("z")
        self._git("add", "-A", cwd=path)
        self._git("-c", "user.email=t@t", "-c", "user.name=t",
                  "commit", "-qm", "in-flight work", cwd=path)
        self._commit_to_main(fo.STALE_WORKTREE_BEHIND_THRESHOLD + 50)
        self._git("fetch", "-q", "origin", "main", cwd=path)
        currency = fo.worktree_commit_currency(path, self._main())
        self.assertEqual(currency.state, "branch")
        self.assertFalse(currency.failing)
        self.assertIn("someones-work", currency.detail)
        self.assertIn(str(fo.STALE_WORKTREE_BEHIND_THRESHOLD + 50), currency.detail)

    def test_a_worktree_on_a_merged_branch_is_still_scored_as_stale(self):
        """Preclose finding: the original branch short-circuit exempted
        EVERY branch worktree from measurement, not just genuinely unmerged
        ones -- a worktree left on a fully-merged (or never-diverged) local
        branch reported no behind-count and never failed, which is exactly
        the 90-behind-and-green failure mode this issue exists to fix, one
        layer down."""
        path = self.root / "onbranch"
        self._git("worktree", "add", "-q", "-b", "stale-branch", str(path), "HEAD")
        self._commit_to_main(fo.STALE_WORKTREE_BEHIND_THRESHOLD + 1)
        self._git("fetch", "-q", "origin", "main", cwd=path)
        currency = fo.worktree_commit_currency(path, self._main())
        self.assertEqual(currency.state, "stale")
        self.assertTrue(currency.failing)
        self.assertIn(str(fo.STALE_WORKTREE_BEHIND_THRESHOLD + 1), currency.detail)

    def test_a_detached_orphan_commit_is_reported_never_silently_kept(self):
        """AC3: harmonic-forge-lane3 was detached with 2 commits no branch
        contained -- a superseded local copy, not lost work, but the check
        must say so rather than reading it as merely 'ahead'."""
        path = self._worktree("orphan")
        (path / "local.txt").write_text("y")
        self._git("add", "-A", cwd=path)
        self._git("-c", "user.email=t@t", "-c", "user.name=t",
                  "commit", "-qm", "local-only", cwd=path)
        self._git("fetch", "-q", "origin", "main", cwd=path)
        currency = fo.worktree_commit_currency(path, self._main())
        self.assertEqual(currency.state, "detached-orphan")
        self.assertTrue(currency.failing)
        self.assertIn("no branch contains HEAD", currency.detail)

    def test_dirty_worktree_is_reported_and_never_conflated_with_stale(self):
        """AC4: `_worktree_is_safe_to_advance` already refuses to advance a
        dirty worktree; this check must not blur that into a currency verdict
        that would read as 'safe, just old'."""
        path = self._worktree("dirty")
        (path / "f.txt").write_text("changed")
        self._git("fetch", "-q", "origin", "main", cwd=path)
        currency = fo.worktree_commit_currency(path, self._main())
        self.assertEqual(currency.state, "dirty")
        self.assertFalse(currency.failing)
        self.assertIn("uncommitted", currency.detail)

    def test_a_dirty_stale_worktree_still_fails_dirty_does_not_mask_stale(self):
        """Preclose finding, the sharpest one: a first version returned
        `"dirty"` as a TERMINAL state before the stale check ever ran, so
        the live incident's own shape -- a shared lane worktree 90 behind
        with one stray uncommitted edit left in it -- read `ok`."""
        path = self._worktree("dirtystale")
        self._commit_to_main(fo.STALE_WORKTREE_BEHIND_THRESHOLD + 1)
        self._git("fetch", "-q", "origin", "main", cwd=path)
        (path / "f.txt").write_text("changed")
        currency = fo.worktree_commit_currency(path, self._main())
        self.assertEqual(currency.state, "stale")
        self.assertTrue(currency.failing)
        self.assertIn("uncommitted", currency.detail)
        self.assertIn(str(fo.STALE_WORKTREE_BEHIND_THRESHOLD + 1), currency.detail)

    def test_a_non_git_path_is_no_git_and_does_not_fail_the_check(self):
        """The predecessor check only tested existence, and many synthetic
        test fixtures elsewhere in this suite are a bare directory, not a
        real git worktree. This must report "no-git" and never fail --
        `test_a_fully_set_up_repo_is_all_green` depends on it -- and stay
        distinct from "unreadable", which IS a git worktree that broke."""
        path = self.root / "not-a-worktree"
        path.mkdir()
        currency = fo.worktree_commit_currency(path, self._main())
        self.assertEqual(currency.state, "no-git")
        self.assertFalse(currency.failing)

    def test_a_broken_real_worktree_is_unreadable_and_fails(self):
        """Preclose finding: a REAL worktree whose gitdir link is broken
        (pruned while the directory survived, or a `.git` file pointing at a
        removed admin dir) must not read identically to a synthetic
        no-git fixture -- "could not measure" is not "healthy"."""
        path = self._worktree("brokengit")
        git_file = path / ".git"
        self.assertTrue(git_file.is_file())  # a worktree's .git is a gitdir pointer file
        git_file.write_text("gitdir: /nonexistent/path\n")
        currency = fo.worktree_commit_currency(path, self._main())
        self.assertEqual(currency.state, "unreadable")
        self.assertTrue(currency.failing)

    def test_a_failed_fetch_fails_the_check_rather_than_reading_stale_data(self):
        """Preclose finding: the fetch's exit code was discarded, so a
        network/auth failure left every worktree scored against whatever
        `origin/main` ref already happened to be on disk -- in the live
        incident, a ref pinned 90 commits stale computed "0 behind" and
        reported current. `check_worktrees` must fail loudly instead."""
        lane2 = self._worktree("repo-lane2")
        lane3 = self._worktree("repo-lane3")
        project = mf.Project(
            name="repo", prefix="R", path=str(self.repo), worktree_dir=str(self.root),
            protocol=mf.Protocol(
                worktree_name="{checkout}-lane{lane}", l1_post_task="l1-post",
                lane_comment_task="lane-comment", gate_checkout_task="gate-checkout",
                lane3_begin_task="lane3-begin", lane3_end_task="lane3-end", gate_task="check",
                runs_lane3=True))
        self.assertEqual(set(project.worktrees), {lane2, lane3})
        real_git = fo._git

        def failing_fetch(args, cwd):
            if args[:1] == ["fetch"]:
                return subprocess.CompletedProcess(args, 1, "", "fatal: could not read from remote")
            return real_git(args, cwd)

        with mock.patch.object(fo, "_git", side_effect=failing_fetch):
            check = fo.check_worktrees(project)
        self.assertEqual(check.status, fo.FAIL, check.detail)
        self.assertIn("could not fetch", check.detail)

    def test_check_worktrees_fails_on_a_stale_lane_worktree(self):
        lane2 = self._worktree("repo-lane2")
        lane3 = self._worktree("repo-lane3")
        self._commit_to_main(fo.STALE_WORKTREE_BEHIND_THRESHOLD + 1)
        project = mf.Project(
            name="repo", prefix="R", path=str(self.repo), worktree_dir=str(self.root),
            protocol=mf.Protocol(
                worktree_name="{checkout}-lane{lane}", l1_post_task="l1-post",
                lane_comment_task="lane-comment", gate_checkout_task="gate-checkout",
                lane3_begin_task="lane3-begin", lane3_end_task="lane3-end", gate_task="check",
                runs_lane3=True))
        self.assertEqual(set(project.worktrees), {lane2, lane3})
        check = fo.check_worktrees(project)
        self.assertEqual(check.status, fo.FAIL, check.detail)
        self.assertIn(f"{fo.STALE_WORKTREE_BEHIND_THRESHOLD + 1} behind", check.detail)

    def test_check_worktrees_passes_on_current_lane_worktrees(self):
        self._worktree("repo-lane2")
        self._worktree("repo-lane3")
        project = mf.Project(
            name="repo", prefix="R", path=str(self.repo), worktree_dir=str(self.root),
            protocol=mf.Protocol(
                worktree_name="{checkout}-lane{lane}", l1_post_task="l1-post",
                lane_comment_task="lane-comment", gate_checkout_task="gate-checkout",
                lane3_begin_task="lane3-begin", lane3_end_task="lane3-end", gate_task="check",
                runs_lane3=True))
        check = fo.check_worktrees(project)
        self.assertEqual(check.status, fo.OK, check.detail)

    def test_release_worktree_is_out_of_scope_not_measured(self):
        """AC6: a `-release` worktree is not named by `Project.worktrees` at
        all, so it never reaches `worktree_commit_currency` -- excluded by
        construction, not by a silent gap."""
        self._worktree("repo-lane2")
        self._worktree("repo-lane3")
        release = self._worktree("repo-release")
        self._commit_to_main(fo.STALE_WORKTREE_BEHIND_THRESHOLD + 90)
        project = mf.Project(
            name="repo", prefix="R", path=str(self.repo), worktree_dir=str(self.root),
            protocol=mf.Protocol(
                worktree_name="{checkout}-lane{lane}", l1_post_task="l1-post",
                lane_comment_task="lane-comment", gate_checkout_task="gate-checkout",
                lane3_begin_task="lane3-begin", lane3_end_task="lane3-end", gate_task="check",
                runs_lane3=True))
        self.assertNotIn(release, project.worktrees)


class RemoteMainShaTests(Base):
    """harmonic-forge#1650: `apply()` creates and advances lane worktrees at
    the SHA origin's main resolves to, and `--apply`'s verify step counts
    against it, never the local `refs/remotes/origin/main`.

    Real `up` and `clone` repos. Where the clone's refspec leaves out main
    (T1, T2, T4), the resolver's own `fetch origin main` cannot refresh
    `origin/main`, so a stale ref stays stale and fixed is told from broken."""

    def setUp(self) -> None:
        super().setUp()
        self.root = self.root.resolve()
        no_set = mock.patch.object(fo, "_lane_set", return_value=({}, None))
        no_set.start()
        self.addCleanup(no_set.stop)
        identity = mock.patch.object(fo.forge_onboard_identity, "apply_identity", return_value=[])
        identity.start()
        self.addCleanup(identity.stop)
        self.up = self.root / "up"
        self.clone = self.root / "thing"
        self.lane2, self.lane3 = self.root / "thing-lane2", self.root / "thing-lane3"

    def git(self, *args: str, cwd: Path) -> str:
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd,
                              capture_output=True, text=True, check=True).stdout.strip()

    def make_up(self, *, stale_hooks: bool = False) -> None:
        self.up.mkdir()
        self.git("init", "-q", "-b", "main", cwd=self.up)
        _quiet_git_repo(lambda *a, cwd=None: self.git(*a, cwd=self.up))
        (self.up / "f.txt").write_text("one\n", encoding="utf-8")
        if stale_hooks:
            settings = self.up / ".claude" / "settings.json"
            settings.parent.mkdir()
            settings.write_text(json.dumps({"hooks": {"SessionStart": [{
                "matcher": "startup|resume",
                "hooks": [{"command": "python3 belt_wakeup.py"}]}]}}), encoding="utf-8")
        self.git("add", "-A", cwd=self.up)
        self.git("commit", "-qm", "one", cwd=self.up)
        self.git("branch", "dev", cwd=self.up)

    def make_clone(self, *, exclude_main: bool = True) -> str:
        """The clone, with `origin/main` at `up`'s first commit; returns it."""
        self.git("clone", "-q", str(self.up), str(self.clone), cwd=self.root)
        _quiet_git_repo(lambda *a, cwd=None: self.git(*a, cwd=self.clone))
        if exclude_main:
            self.git("config", "remote.origin.fetch", "+refs/heads/dev:refs/remotes/origin/dev",
                     cwd=self.clone)
        return self.origin_main_ref()

    def origin_main_ref(self) -> str:
        return self.git("rev-parse", "refs/remotes/origin/main", cwd=self.clone)

    def advance_up(self) -> str:
        (self.up / "f.txt").write_text(f"{os.urandom(4).hex()}\n", encoding="utf-8")
        self.git("commit", "-qam", "advance", cwd=self.up)
        return self.git("rev-parse", "HEAD", cwd=self.up)

    def head(self, path: Path) -> str:
        return self.git("rev-parse", "HEAD", cwd=path)

    @staticmethod
    def no_sync(real_run):
        """`_run`, except the two sync commands, which are not under test here."""
        return lambda cmd: ((0, "") if any(name in str(c) for c in cmd
                                           for name in ("sync_rules.py", "sync_pieces.py"))
                            else real_run(cmd))

    def apply(self, **kw) -> list:
        with mock.patch.object(fo, "_run", side_effect=self.no_sync(fo._run)):
            return fo.apply(self.project(self.clone), **kw)

    @staticmethod
    def worktree_checks(checks: list) -> dict:
        return {c.name: c for c in checks if c.name.startswith("worktree ")}

    def test_t1_apply_creates_both_worktrees_at_origins_main(self) -> None:  # AC1
        self.make_up()
        stale = self.make_clone()
        fresh = self.advance_up()
        checks = self.worktree_checks(self.apply())
        self.assertEqual([c.status for c in checks.values()], [fo.OK, fo.OK], checks)
        self.assertEqual([self.head(self.lane2), self.head(self.lane3)], [fresh, fresh])
        self.assertEqual(self.origin_main_ref(), stale)  # the fixture still tells fixed from broken
        self.assertEqual(checks["worktree thing-lane2"].detail,
                         f"created detached at {fresh[:12]} (origin/main)")

    def test_t2_advance_moves_a_hook_stale_worktree_to_origins_main(self) -> None:  # AC2
        self.make_up(stale_hooks=True)
        stale = self.make_clone()
        for path in (self.lane2, self.lane3):
            self.git("worktree", "add", "-q", "--detach", str(path), "origin/main", cwd=self.clone)
        fresh = self.advance_up()
        checks = self.worktree_checks(fo.advance_stale_worktrees(self.project(self.clone)))
        self.assertEqual({n: c.status for n, c in checks.items()},
                         {"worktree thing-lane2": fo.OK, "worktree thing-lane3": fo.OK}, checks)
        self.assertEqual([self.head(self.lane2), self.head(self.lane3)], [fresh, fresh])
        self.assertEqual(self.origin_main_ref(), stale)
        self.assertEqual(checks["worktree thing-lane2"].detail,
                         f"advanced to {fresh[:12]} (origin/main)")

    def test_t3_single_branch_clone_of_another_branch_applies_and_verifies_green(self) -> None:  # AC3
        self.make_up()
        fresh = self.advance_up()
        self.git("clone", "-q", "--single-branch", "--branch", "dev", str(self.up), str(self.clone),
                 cwd=self.root)
        self.make_repo("thing", git=False, worktrees=False)  # the rest of a green repo
        checks = self.worktree_checks(self.apply())
        self.assertEqual([c.status for c in checks.values()], [fo.OK, fo.OK], checks)
        self.assertEqual([self.head(self.lane2), self.head(self.lane3)], [fresh, fresh])
        # D76: `--apply`'s own verify step is green too, so the run exits 0.
        real_run = subprocess.run

        def no_gh(cmd, *args, **kwargs):
            if cmd and cmd[0] == "gh":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not found")
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(fo, "check_prefix_agreement", return_value=[]), \
                mock.patch.object(fo, "prefixes", return_value={"H": "thing"}), \
                mock.patch.object(fo.subprocess, "run", side_effect=no_gh), \
                mock.patch.object(fo, "_run", side_effect=self.no_sync(fo._run)):
            text, code = fo.report([self.project(self.clone)], "apply", False)
        self.assertEqual(code, 0, text)
        self.assertIn("thing-lane2: current", text)

    def test_t4_unproved_sha_writes_nothing_and_is_never_re_resolved(self) -> None:  # AC4, K6
        self.make_up(stale_hooks=True)
        self.make_clone()
        self.git("worktree", "add", "-q", "--detach", str(self.lane2), "origin/main", cwd=self.clone)
        before = self.head(self.lane2)
        self.advance_up()
        real_git, calls = fo._git, []

        def fetch_brings_nothing_once(args, cwd):
            calls.append(args)
            if args[:1] == ["fetch"] and [c[:1] for c in calls].count(["fetch"]) == 1:
                return subprocess.CompletedProcess(args, 0, "", "")
            return real_git(args, cwd)

        with mock.patch.object(fo, "_git", side_effect=fetch_brings_nothing_once):
            checks = self.worktree_checks(self.apply())
        reason = r"origin/main [0-9a-f]{40} is not here after git fetch origin main"
        self.assertEqual(checks["worktree thing-lane3"].status, fo.FAIL, checks)
        self.assertRegex(checks["worktree thing-lane3"].detail, rf"^not created: {reason}")
        self.assertEqual(checks["worktree thing-lane2"].status, fo.FAIL, checks)
        self.assertRegex(checks["worktree thing-lane2"].detail, rf"^not advanced: {reason}")
        self.assertFalse([c for c in calls if c[:2] == ["worktree", "add"] or c[:1] == ["checkout"]],
                         calls)
        self.assertFalse(self.lane3.exists())
        self.assertEqual(self.head(self.lane2), before)

    def _t10_pair(self, root: Path):
        """An upstream with commits a then b on main, and a clone holding b."""
        def g(*args, cwd):
            return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
                                  cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()
        up = root / "up"
        up.mkdir()
        g("init", "-q", "-b", "main", cwd=up)
        (up / "f").write_text("1")
        g("add", "-A", cwd=up)
        g("commit", "-qm", "a", cwd=up)
        a = g("rev-parse", "HEAD", cwd=up)
        (up / "f").write_text("2")
        g("commit", "-qam", "b", cwd=up)
        b = g("rev-parse", "HEAD", cwd=up)
        g("clone", "-q", str(up), str(root / "clone"), cwd=root)
        return g, up, root / "clone", a, b

    def _temp_refs(self, g, clone) -> str:
        return g("for-each-ref", "refs/forge-onboard/", cwd=clone)

    def test_t10_a_force_push_between_ls_remote_and_fetch_returns_the_fetched_tip(self) -> None:
        """Reforge epoch 2 (harmonic-forge#1650): the clone already holds b,
        ls-remote reports b, then origin's main is force-pushed back to a
        before the fetch. The SHA returned is the one the fetch read (a), never
        the ls-remote SHA checked against local objects; no temporary ref is
        left behind."""
        with tempfile.TemporaryDirectory() as tmp:
            g, up, clone, a, b = self._t10_pair(Path(tmp))
            real_git = fo._git

            def force_push_during_fetch(args, cwd):
                if args[:1] == ["fetch"]:
                    g("reset", "-q", "--hard", a, cwd=up)
                return real_git(args, cwd)

            with mock.patch.object(fo, "_git", side_effect=force_push_during_fetch):
                self.assertEqual(fo.resolve_remote_main(clone, fetch=True), (a, ""))
            self.assertEqual(self._temp_refs(g, clone), "")

    def test_t11_fetch_head_overwritten_after_the_fetch_does_not_change_the_result(self) -> None:
        """The pass-2 survivor: another fetch overwriting FETCH_HEAD after the
        resolver's fetch, with a ref holding the commit origin dropped, never
        reaches the result, because FETCH_HEAD is never read."""
        with tempfile.TemporaryDirectory() as tmp:
            g, up, clone, a, b = self._t10_pair(Path(tmp))
            g("branch", "keep-b", b, cwd=up)
            g("reset", "-q", "--hard", a, cwd=up)  # origin's main drops b
            real_git = fo._git

            def concurrent_fetch(args, cwd):
                result = real_git(args, cwd)
                if args[:1] == ["fetch"]:
                    g("fetch", "-q", "origin", "refs/heads/keep-b", cwd=clone)  # FETCH_HEAD = b
                return result

            with mock.patch.object(fo, "_git", side_effect=concurrent_fetch):
                self.assertEqual(fo.resolve_remote_main(clone, fetch=True), (a, ""))
            self.assertEqual(g("rev-parse", "FETCH_HEAD", cwd=clone), b)
            self.assertEqual(self._temp_refs(g, clone), "")

    def test_t12_a_failed_fetch_removes_the_temporary_ref(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            g, up, clone, a, b = self._t10_pair(Path(tmp))
            real_git = fo._git

            def fetch_writes_then_fails(args, cwd):
                result = real_git(args, cwd)
                if args[:1] == ["fetch"]:
                    return subprocess.CompletedProcess(args, 1, "", "simulated network drop")
                return result

            with mock.patch.object(fo, "_git", side_effect=fetch_writes_then_fails):
                sha, reason = fo.resolve_remote_main(clone, fetch=True)
            self.assertIsNone(sha)
            self.assertIn("git fetch origin main failed: simulated network drop", reason)
            self.assertEqual(self._temp_refs(g, clone), "")

    def test_t7_a_gate_that_starts_during_the_resolve_is_never_checked_out_under(self) -> None:
        """Preclose pass 1 survivor (hrse#1757 class): the resolve's ls-remote and
        fetch run between the first safety pass and the checkout, so a Lane 3
        gate that starts during them must still stop the write."""
        self.make_up(stale_hooks=True)
        self.make_clone()
        self.git("worktree", "add", "-q", "--detach", str(self.lane2), "origin/main", cwd=self.clone)
        before = self.head(self.lane2)
        self.advance_up()
        marker = Path(self.git("rev-parse", "--absolute-git-dir", cwd=self.lane2)) / "LANE3_ACTIVE"
        real_git, calls = fo._git, []

        def gate_starts_during_fetch(args, cwd):
            calls.append(args)
            if args[:1] == ["fetch"]:
                marker.write_text(f"owner_pid={os.getpid()}\n", encoding="utf-8")
            return real_git(args, cwd)

        with mock.patch.object(fo, "_git", side_effect=gate_starts_during_fetch):
            checks = self.worktree_checks(fo.advance_stale_worktrees(self.project(self.clone)))
        self.assertTrue([c for c in calls if c[:1] == ["fetch"]], calls)  # the resolve did run
        self.assertEqual(checks["worktree thing-lane2"].status, fo.FAIL, checks)
        self.assertEqual(checks["worktree thing-lane2"].detail,
                         f"stale, NOT advanced: LANE3_ACTIVE held by live pid {os.getpid()}")
        self.assertFalse([c for c in calls if c[:1] == ["checkout"]], calls)
        self.assertEqual(self.head(self.lane2), before)

    def test_t8_an_unsafe_only_candidate_never_resolves_and_dry_run_says_not_advanced(self) -> None:
        """The first safety pass (K8): with the only hook-stale worktree holding a
        live gate, nothing is advanceable, so origin is never resolved, and a dry
        run reports the first pass's verdict, never "would advance"."""
        self.make_up(stale_hooks=True)
        self.make_clone()
        self.git("worktree", "add", "-q", "--detach", str(self.lane2), "origin/main", cwd=self.clone)
        before = self.head(self.lane2)
        self.advance_up()
        marker = Path(self.git("rev-parse", "--absolute-git-dir", cwd=self.lane2)) / "LANE3_ACTIVE"
        marker.write_text(f"owner_pid={os.getpid()}\n", encoding="utf-8")
        with mock.patch.object(fo, "resolve_remote_main",
                               side_effect=AssertionError("resolved")) as resolver:
            checks = self.worktree_checks(
                fo.advance_stale_worktrees(self.project(self.clone), dry_run=True))
        resolver.assert_not_called()
        self.assertEqual(list(checks), ["worktree thing-lane2"], checks)
        self.assertEqual(checks["worktree thing-lane2"].status, fo.FAIL, checks)
        self.assertEqual(checks["worktree thing-lane2"].detail,
                         f"stale, NOT advanced: LANE3_ACTIVE held by live pid {os.getpid()}")
        self.assertEqual(self.head(self.lane2), before)

    def test_t9_a_tag_named_main_on_origin_never_stands_in_for_the_branch(self) -> None:  # K10
        """Preclose pass 2 survivor: origin carries a tag `main` at an older
        commit and `refs/heads/main` at B. A bare `fetch origin main` fetches the
        tag, so B never arrives; the resolver must fetch the branch by full name."""
        self.make_up()
        old = self.git("rev-parse", "HEAD", cwd=self.up)
        self.git("tag", "main", old, cwd=self.up)
        self.make_clone()
        fresh = self.advance_up()
        self.assertNotEqual(fresh, old)
        self.assertEqual(fo.resolve_remote_main(self.clone, fetch=True), (fresh, ""))
        checks = self.worktree_checks(self.apply())
        self.assertEqual([c.status for c in checks.values()], [fo.OK, fo.OK], checks)
        self.assertEqual([self.head(self.lane2), self.head(self.lane3)], [fresh, fresh])

    def test_t5_origin_with_no_main_creates_nothing(self) -> None:  # AC4
        self.make_up()
        self.make_clone()
        self.git("branch", "-m", "main", "trunk", cwd=self.up)
        checks = self.worktree_checks(self.apply())
        for name in ("worktree thing-lane2", "worktree thing-lane3"):
            self.assertEqual(checks[name].status, fo.FAIL, checks)
            self.assertEqual(checks[name].detail,
                             "not created: git ls-remote: origin has no main branch")
        self.assertFalse(self.lane2.exists() or self.lane3.exists())


class LaneTaskCheckTests(Base):
    """harmonic-forge#730 — the check that makes the false-claim class unrepeatable.

    `projects.toml` claimed `onboarded = true` / `runs_lane3 = true` for two
    repos with almost no lane task layer. `check_protocol` passed them both: it
    only ever confirmed the block existed, never that the task names inside it
    resolve.
    """

    def test_a_declared_task_missing_from_mise_toml_fails_and_is_named(self) -> None:
        repo = self.make_repo(lane_task_names=("l1-post", "lane-comment", "gate-checkout"))
        check = fo.check_lane_tasks(self.project(repo))
        self.assertEqual(check.status, fo.FAIL)
        # Named, not merely counted -- "some tasks missing" sends the reader
        # back to diff two files by hand.
        self.assertIn("lane3-begin", check.detail)
        self.assertIn("lane3-end", check.detail)
        self.assertIn("lane3_begin_task", check.detail)

    def test_all_five_present_passes(self) -> None:
        check = fo.check_lane_tasks(self.project(self.make_repo()))
        self.assertEqual(check.status, fo.OK)
        self.assertIn("6", check.detail)

    def test_the_check_reads_the_DECLARED_name_not_a_hardcoded_one(self) -> None:
        """A repo free to rename its tasks is why this reads the manifest."""
        repo = self.make_repo(lane_task_names=("l1-post", "lane-comment", "gate-checkout",
                                               "lane3-begin", "session-close", "check"))
        renamed = self.project(repo, protocol=mf.Protocol(
            worktree_name="{checkout}-lane{lane}", l1_post_task="l1-post",
            lane_comment_task="lane-comment", gate_checkout_task="gate-checkout",
            lane3_begin_task="lane3-begin", lane3_end_task="session-close", gate_task="check",
            runs_lane3=True, needs_gate_adapter=False))
        self.assertEqual(fo.check_lane_tasks(renamed).status, fo.OK)
        # ...and the conventional name is then the one that is missing.
        self.assertEqual(fo.check_lane_tasks(self.project(repo)).status, fo.FAIL)

    def test_a_richer_task_body_still_passes(self) -> None:
        """hrse's lane3-begin stamps a pid, runs a port preflight and takes a
        scheduler lease. A body-match check would have failed it on day one."""
        repo = self.make_repo()
        mise = repo / "mise.toml"
        mise.write_text(mise.read_text(encoding="utf-8").replace(
            '[tasks.lane3-begin]\nrun = "true"',
            '[tasks.lane3-begin]\nrun = "echo stamp pid; echo take lease; echo preflight"'),
            encoding="utf-8")
        self.assertEqual(fo.check_lane_tasks(self.project(repo)).status, fo.OK)

    # harmonic-forge#1920: the form every repo merged, and what breaks it.
    USAGE = ('arg "[args]" var=#true help="tools/gh/post_lane_discussion.py arguments verbatim, '
             'e.g. --issue 123 --file body.md --kind discussion"\n')
    SET = 'eval "set -- $usage_args"\n'
    CALL = ('HF_CALLER_CWD="$MISE_ORIGINAL_CWD" python3 '
            '"${HARMONIC_FORGE_ROOT:-$HOME/harmonic-forge}/tools/gh/post_lane_discussion.py" "$@"\n')

    def lane_comment_check(self, repo: Path, usage: str, run: str) -> fo.Check:
        mise = repo / "mise.toml"
        text = mise.read_text(encoding="utf-8")
        generated = LANE_COMMENT
        self.assertIn(generated, text)
        mise.write_text(text.replace(
            generated, f"[tasks.lane-comment]\nusage = '''\n{usage}'''\nrun = '''\n{run}'''\n"),
            encoding="utf-8")
        check = fo.check_lane_tasks(self.project(repo))
        mise.write_text(text, encoding="utf-8")
        return check

    def test_the_merged_lane_comment_form_passes(self) -> None:
        check = self.lane_comment_check(self.make_repo(), self.USAGE, self.SET + self.CALL)
        self.assertEqual(check.status, fo.OK, check.detail)

    def test_harmonic_forges_own_lane_comment_is_the_merged_form(self) -> None:
        own = fo._task_entry((HERE.parents[1] / "mise.toml").read_text(encoding="utf-8"), "lane-comment")
        self.assertEqual(own, {"usage": self.USAGE, "run": self.SET + self.CALL})

    def test_any_other_lane_comment_form_warns(self) -> None:
        repo = self.make_repo()
        call = self.CALL
        flags = 'flag "--issue <issue>" help="n" required=#true\nflag "--file <path>" help="f"\n'
        good = self.SET + call
        root = '"${HARMONIC_FORGE_ROOT:-$HOME/harmonic-forge}/tools/gh/post_lane_discussion.py"'
        self.assertIn(root, call)
        forms = {
            "fixed flags": (flags, call.replace('"$@"', '--issue "$usage_issue" --file "$usage_file"')),
            "flags beside the variadic": (self.USAGE + flags, self.SET + call),
            "two named args": ('arg "<issue>"\narg "<file>"\n', self.SET + call),
            "an arg that is not variadic": ('arg "[args]" help="x"\n', self.SET + call),
            "the repo's own script": (self.USAGE, self.SET + call.replace(
                '"${HARMONIC_FORGE_ROOT:-$HOME/harmonic-forge}/tools/gh/', '"scripts/')),
            "an injected --repo": (self.USAGE, self.SET + call.replace('"$@"', '--repo "$GH_REPO" "$@"')),
            "a trailing --kind": (self.USAGE, self.SET + call.replace('"$@"', '"$@" --kind discussion')),
            "only two arguments": (self.USAGE, self.SET + call.replace('"$@"', '"$1" "$2"')),
            "an unquoted $@": (self.USAGE, self.SET + call.replace('"$@"', "$@")),
            "a shift": (self.USAGE, self.SET + "shift\n" + call),
            "no caller folder": (self.USAGE, self.SET + call.replace('HF_CALLER_CWD="$MISE_ORIGINAL_CWD" ', "")),
            "unquoted $usage_args": (self.USAGE, "eval " + call.replace('"$@"', "$usage_args")),
            "arguments never read": (self.USAGE, call),
            "a --repo added before the read": (self.USAGE, 'usage_args="--repo o/r $usage_args"\n' + good),
            "a prelude that refuses a dry run": (
                self.USAGE, 'case "$usage_args" in *--dry-run*) exit 2;; esac\n' + good),
            "a cap on the arguments": (self.USAGE.replace("var=#true", "var=#true var_max=2"), good),
            "a vendored tool": (self.USAGE, good.replace(root, "./vendored/tools/gh/post_lane_discussion.py")),
            "an unquoted root": (self.USAGE, good.replace(root, "$X/tools/gh/post_lane_discussion.py")),
            "another task key": (self.USAGE, good + "'''\ndir = '''/elsewhere"),
        }
        for name, (usage, run) in forms.items():
            with self.subTest(name):
                check = self.lane_comment_check(repo, usage, run)
                self.assertEqual(check.status, fo.WARN, check.detail)
                self.assertIn("lane-comment: not the standard task text", check.detail)

    def test_a_pasted_copy_warns_and_a_repos_own_tasks_do_not(self) -> None:
        """harmonic-forge#2264: only the markers tell an old copy from hrse's own."""
        repo = self.make_repo()
        self.assertEqual(fo.check_lane_tasks(self.project(repo)).status, fo.OK)
        mise = repo / "mise.toml"
        mise.write_text(f"{lane_tasks.BEGIN_MARKER}\n{mise.read_text(encoding='utf-8')}"
                        f"{lane_tasks.END_MARKER}\n", encoding="utf-8")
        check = fo.check_lane_tasks(self.project(repo))
        self.assertEqual(check.status, fo.WARN)
        self.assertIn("pasted copy", check.detail)

    def test_no_mise_toml_at_all_fails(self) -> None:
        repo = self.make_repo()
        (repo / "mise.toml").unlink()
        self.assertEqual(fo.check_lane_tasks(self.project(repo)).status, fo.FAIL)


class CheckTaskRequiredForLane3Tests(Base):
    """harmonic-forge#800 — a runs_lane3 repo missing `check` reported green

    while `l1-post --kind ready-for-l3`'s unconditional `mise run check`
    preflight (tools/gh/l1_post.py:1549) had nothing to run. Found live on
    openclaw-projects#21.
    """

    def test_missing_check_task_fails_for_a_lane3_repo(self) -> None:
        repo = self.make_repo(lane_task_names=(
            "l1-post", "lane-comment", "gate-checkout", "lane3-begin", "lane3-end"))
        check = fo.check_lane_tasks(self.project(repo))
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("check", check.detail)
        self.assertIn("check_task", check.detail)

    def test_check_task_present_passes(self) -> None:
        self.assertEqual(fo.check_lane_tasks(self.project(self.make_repo())).status, fo.OK)

    def test_a_non_lane3_repo_does_not_require_check(self) -> None:
        repo = self.make_repo(lane_task_names=(
            "l1-post", "lane-comment", "gate-checkout", "lane3-begin", "lane3-end"))
        not_lane3 = self.project(repo, protocol=mf.Protocol(
            worktree_name="{checkout}-lane{lane}", l1_post_task="l1-post",
            lane_comment_task="lane-comment", gate_checkout_task="gate-checkout",
            lane3_begin_task="lane3-begin", lane3_end_task="lane3-end", gate_task="check",
            runs_lane3=False))
        self.assertEqual(fo.check_lane_tasks(not_lane3).status, fo.OK)

    def test_a_declared_lane3_env_task_must_exist(self) -> None:
        """harmonic-forge#875: a declared-but-absent task refuses every lane3
        launch, so it is checked like the required names."""
        import dataclasses
        base = self.project(self.make_repo())
        declared = dataclasses.replace(base, protocol=dataclasses.replace(
            base.protocol, lane3_env_task="lane3-env-provision"))
        check = fo.check_lane_tasks(declared)
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("lane3_env_task", check.detail)

    def test_a_declared_lane3_preflight_task_must_exist(self) -> None:
        """harmonic-forge#1409 AC5: a declared-but-missing preflight is named."""
        import dataclasses
        base = self.project(self.make_repo())
        declared = dataclasses.replace(base, protocol=dataclasses.replace(
            base.protocol, lane3_preflight_task="lane3-preflight"))
        check = fo.check_lane_tasks(declared)
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("lane3-preflight (lane3_preflight_task)", check.detail)


class GateAdapterDeclarationTests(Base):
    """DJC 2: a Lane 3 repo has a manifest or says it needs none. Silence fails."""

    def _protocol(self, **kw):
        base = dict(worktree_name="{checkout}-lane{lane}", l1_post_task="l1-post",
                    lane_comment_task="lane-comment", gate_checkout_task="gate-checkout",
                    lane3_begin_task="lane3-begin", lane3_end_task="lane3-end", gate_task="check",
                    runs_lane3=True)
        base.update(kw)
        return mf.Protocol(**base)

    def test_silence_fails(self) -> None:
        project = self.project(self.make_repo(), protocol=self._protocol())
        check = fo.check_gate_adapter(project)
        self.assertEqual(check.status, fo.FAIL)
        self.assertIn("needs_gate_adapter", check.detail)

    def test_an_explicit_declaration_passes(self) -> None:
        project = self.project(self.make_repo(),
                               protocol=self._protocol(needs_gate_adapter=False))
        self.assertEqual(fo.check_gate_adapter(project).status, fo.OK)

    def test_a_real_manifest_passes_without_any_declaration(self) -> None:
        repo = self.make_repo()
        adapter = repo / ".claude" / "gate-adapter.json"
        adapter.parent.mkdir(parents=True, exist_ok=True)
        project = self.project(repo, protocol=self._protocol())
        adapter.write_text('{"tier_w_message": {"text": "t"}}', encoding="utf-8")
        self.assertEqual(fo.check_gate_adapter(project).status, fo.OK)
        # harmonic-forge#1535: app_install writes a slot holding only `$schema`.
        for silent in ('{"$schema": "s"}', "{}", "{"):
            with self.subTest(silent=silent):
                adapter.write_text(silent, encoding="utf-8")
                self.assertEqual(fo.check_gate_adapter(project).status, fo.FAIL)

    def test_a_non_lane3_repo_is_skipped_not_failed(self) -> None:
        project = self.project(self.make_repo(), protocol=self._protocol(runs_lane3=False))
        self.assertEqual(fo.check_gate_adapter(project).status, fo.SKIP)


class CiCheckTests(Base):
    """harmonic-forge#802: `verify` runs `mise run ci-check`, or the repo
    declares its own drift-checked parity tool."""

    def _write_workflow(self, repo: Path, text: str, name: str = "ci.yml") -> None:
        workflows = repo / ".github" / "workflows"
        workflows.mkdir(parents=True, exist_ok=True)
        (workflows / name).write_text(text, encoding="utf-8")

    def test_verify_running_ci_check_passes(self) -> None:
        repo = self.make_repo()  # make_repo's default fixture already does this
        self.assertEqual(fo.check_ci(self.project(repo)).status, fo.OK)

    def test_verify_running_other_commands_fails(self) -> None:
        repo = self.make_repo(ci=False)
        self._write_workflow(repo, "on: [pull_request]\njobs:\n  verify:\n    steps:\n"
                                    "      - run: python3 tools/run_tests.py\n")
        self.assertEqual(fo.check_ci(self.project(repo)).status, fo.FAIL)

    def test_no_workflow_fails(self) -> None:
        repo = self.make_repo(ci=False)
        self.assertEqual(fo.check_ci(self.project(repo)).status, fo.FAIL)

    def test_ci_parity_task_passes_without_reading_any_workflow(self) -> None:
        import dataclasses
        repo = self.make_repo(ci=False)
        project = self.project(repo)
        project = dataclasses.replace(
            project,
            protocol=dataclasses.replace(project.protocol, ci_parity_task="ci-parity-check-command-sets"))
        check = fo.check_ci(project)
        self.assertEqual(check.status, fo.OK)
        self.assertIn("ci-parity-check-command-sets", check.detail)

    def test_an_anchor_shaped_workflow_warns_not_fails(self) -> None:
        repo = self.make_repo(ci=False)
        self._write_workflow(
            repo,
            "on: [pull_request]\n"
            "jobs:\n"
            "  verify: &base\n"
            "    steps: *shared_steps\n")
        self.assertEqual(fo.check_ci(self.project(repo)).status, fo.WARN)

    def test_a_split_run_block_warns_not_fails(self) -> None:
        """A `run: |` block whose command isn't found verbatim is a shape
        this stdlib scan cannot read confidently -- warn, not a false fail."""
        repo = self.make_repo(ci=False)
        self._write_workflow(
            repo,
            "on: [pull_request]\n"
            "jobs:\n"
            "  verify:\n"
            "    steps:\n"
            "      - run: |\n"
            "          mise run \\\n"
            "            ci-check\n")
        self.assertEqual(fo.check_ci(self.project(repo)).status, fo.WARN)

    def test_an_old_style_run_block_with_no_mise_fails_not_warns(self) -> None:
        """Regression: a verify job with a `run: |` block that names no
        `mise` at all (the actual pre-#802 harmonic-forge shape) must FAIL,
        not read as merely "unclear" the way a split `mise run ci-check`
        does."""
        repo = self.make_repo(ci=False)
        self._write_workflow(
            repo,
            "on: [pull_request]\n"
            "jobs:\n"
            "  verify:\n"
            "    steps:\n"
            "      - run: |\n"
            "          python3 tools/run_tests.py\n")
        self.assertEqual(fo.check_ci(self.project(repo)).status, fo.FAIL)

    def test_a_non_lane3_repo_is_skipped_not_failed(self) -> None:
        project = self.project(self.make_repo(ci=False),
                               protocol=self._protocol_no_lane3())
        self.assertEqual(fo.check_ci(project).status, fo.SKIP)

    def _protocol_no_lane3(self):
        return mf.Protocol(worktree_name="{checkout}-lane{lane}", l1_post_task="l1-post",
                           lane_comment_task="lane-comment", gate_checkout_task="gate-checkout",
                           lane3_begin_task="lane3-begin", lane3_end_task="lane3-end", gate_task="check",
                           runs_lane3=False)


class BranchProtectionCheckTests(Base):
    """harmonic-forge#802: WARN only, never FAIL -- requiring a check on
    `main` is an operator decision, not something onboarding enforces."""

    def test_a_failed_protection_lookup_warns(self) -> None:
        repo = self.make_repo()
        project = self.project(repo)
        with mock.patch.object(
            fo.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="404"),
        ):
            check = fo.check_branch_protection(project)
        self.assertEqual(check.status, fo.WARN)

    def test_the_declared_check_required_passes(self) -> None:
        repo = self.make_repo()
        project = self.project(repo)
        with mock.patch.object(
            fo.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 0, stdout="verify", stderr=""),
        ):
            check = fo.check_branch_protection(project)
        self.assertEqual(check.status, fo.OK)

    def test_a_declared_ci_parity_task_still_requires_verify_on_main(self) -> None:
        """harmonic-forge#802 gate FAIL: hrse declares
        `ci_parity_task="ci-parity-check-command-sets"` for `check_ci`'s
        benefit, but its real required branch-protection context is
        "verify" regardless -- the required-context name must never
        fall back to `ci_parity_task`."""
        import dataclasses
        repo = self.make_repo()
        project = self.project(repo)
        project = dataclasses.replace(
            project,
            protocol=dataclasses.replace(project.protocol, ci_parity_task="ci-parity-check-command-sets"))
        with mock.patch.object(
            fo.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 0, stdout="verify", stderr=""),
        ):
            check = fo.check_branch_protection(project)
        self.assertEqual(check.status, fo.OK)
        self.assertIn("verify", check.detail)


class LaneTaskApplyTests(Base):
    """harmonic-forge#2264: onboarding adds the include, once, and never a task."""

    def text(self, repo: Path) -> str:
        return (repo / "mise.toml").read_text(encoding="utf-8")

    def not_lane3(self, repo: Path, **names: str) -> mf.Project:
        import dataclasses  # noqa: PLC0415
        base = self.project(repo)
        return dataclasses.replace(base, protocol=dataclasses.replace(
            base.protocol, runs_lane3=False, **names))

    def test_apply_adds_the_include_and_keeps_the_rest_of_the_file(self) -> None:
        repo = self.make_repo(lane_task_names=("gate-checkout", "check"))
        before = self.text(repo)
        done = fo.apply_lane_tasks(self.project(repo))
        after = self.text(repo)
        self.assertEqual([c.status for c in done], [fo.OK])
        self.assertTrue(after.startswith(before.rstrip("\n")))
        self.assertTrue(after.endswith(lane_tasks.INCLUDE))
        self.assertEqual(lane_tasks.task_names(after), {"gate-checkout", "check"})
        self.assertTrue(lane_tasks.has_include(tomllib.loads(after)))

    def test_apply_is_idempotent(self) -> None:
        repo = self.make_repo(lane_task_names=("check",))
        fo.apply_lane_tasks(self.project(repo))
        once = self.text(repo)
        second = fo.apply_lane_tasks(self.project(repo))
        self.assertEqual(once, self.text(repo), "a second --apply changed the file")
        self.assertEqual(second[0].detail, "already present")

    def test_a_dry_run_writes_nothing(self) -> None:
        repo = self.make_repo(lane_task_names=("check",))
        before = self.text(repo)
        done = fo.apply_lane_tasks(self.project(repo), dry_run=True)
        self.assertIn("would include", done[0].detail)
        self.assertEqual(self.text(repo), before)

    def test_a_repo_with_its_own_five_is_left_alone(self) -> None:
        repo = self.make_repo()
        before = self.text(repo)
        self.assertEqual(fo.apply_lane_tasks(self.project(repo))[0].detail, "already present")
        self.assertEqual(self.text(repo), before)

    def test_an_existing_task_config_is_never_doubled(self) -> None:
        repo = self.make_repo(lane_task_names=("check",))
        mise = repo / "mise.toml"
        mise.write_text(self.text(repo) + '[task_config]\nincludes = ["mine"]\n', encoding="utf-8")
        before = self.text(repo)
        done = fo.apply_lane_tasks(self.project(repo))
        self.assertEqual([c.status for c in done], [fo.FAIL])
        self.assertIn(lane_tasks.INCLUDE_PATH, done[0].detail)
        self.assertEqual(self.text(repo), before)

    def test_a_task_config_with_no_includes_is_given_the_whole_list(self) -> None:
        """Only the shared path would drop the repo's file tasks."""
        repo = self.make_repo(lane_task_names=("check",))
        mise = repo / "mise.toml"
        mise.write_text(self.text(repo) + '[task_config]\ndir = "."\n', encoding="utf-8")
        line = fo.apply_lane_tasks(self.project(repo))[0].detail.split("add to it: ")[1]
        self.assertEqual(tomllib.loads(line), tomllib.loads(lane_tasks.INCLUDE)["task_config"])

    def test_a_file_that_does_not_parse_is_not_written(self) -> None:
        repo = self.make_repo(lane_task_names=("check",))
        (repo / "mise.toml").write_text("[tasks.check\n", encoding="utf-8")
        done = fo.apply_lane_tasks(self.project(repo))
        self.assertEqual([c.status for c in done], [fo.FAIL])
        self.assertEqual(self.text(repo), "[tasks.check\n")

    def test_a_renamed_task_is_named_and_nothing_is_written(self) -> None:
        repo = self.make_repo(lane_task_names=("check",))
        before = self.text(repo)
        done = fo.apply_lane_tasks(self.not_lane3(repo, lane3_end_task="session-close"))
        self.assertEqual([c.status for c in done], [fo.FAIL])
        self.assertIn("session-close (shared as lane3-end)", done[0].detail)
        self.assertEqual(self.text(repo), before)

    def test_a_renamed_task_the_repo_already_has_does_not_stop_the_include(self) -> None:
        repo = self.make_repo(lane_task_names=("check", "session-close"))
        done = fo.apply_lane_tasks(self.not_lane3(repo, lane3_end_task="session-close"))
        self.assertEqual([c.status for c in done], [fo.OK])
        self.assertTrue(self.text(repo).endswith(lane_tasks.INCLUDE))

    def test_apply_surfaces_the_missing_check_task_rather_than_reporting_ok(self) -> None:
        """harmonic-forge#800 preclose finding: `check` is each repo's own, so
        `apply` must say it is missing, never report "already present"."""
        five = ("l1-post", "lane-comment", "gate-checkout", "lane3-begin", "lane3-end")
        repo = self.make_repo(lane_task_names=five)
        done = fo.apply_lane_tasks(self.project(repo))
        self.assertEqual([c.status for c in done], [fo.FAIL])
        self.assertIn("no `check` task", done[0].detail)
        done = fo.apply_lane_tasks(self.not_lane3(repo))
        self.assertEqual([c.status for c in done], [fo.OK])


if __name__ == "__main__":
    unittest.main()
