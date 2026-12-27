#!/usr/bin/env python3
"""The raw post-comment guard scopes by a projects.toml key, and a repo nobody
named is refused (harmonic-forge#1597). TC numbers are the handoff amendment's.

Each case runs in this process against a scratch manifest named by
`FORGE_PROJECTS_MANIFEST`. These are hook decisions: nothing is posted.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "onboard")]

import block_lane1_status_claims as lane1  # noqa: E402
import block_lane2_status_claims as lane2  # noqa: E402
import gate_codex_tool as codex  # noqa: E402
import manifest_overlay  # noqa: E402
from test_manifest_overlay import PROTOCOL, overlay_text, write_overlay  # noqa: E402

POST = "mise run post-comment --issue 5 --file b.md"
SCRIPT = "python3 tools/gh/post_comment.py --issue 5 --file b.md"


class Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.guarded = self.checkout("guarded")
        self.app = self.checkout("app")
        self.outside = self.root / "outside"
        self.outside.mkdir()
        manifest = self.root / "projects.toml"
        manifest.write_text(
            self.entry("Z", "guarded") + "lane1_raw_post_comment = true\n" + self.entry("Q", "app")
            # Forge's own entry has no key, as in the live file: a hook that takes it as
            # the default repo allows the post, and TC1 sees it.
            + self.entry("X", "harmonic-forge").replace("acme", "vitalharmony"),
            encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in ("GH_REPO", "LANE")}
        env.update(FORGE_PROJECTS_MANIFEST=str(manifest), LANE="1")
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def checkout(self, name: str) -> Path:
        path = self.root / name
        self.git("init", "-q", str(path))
        return path

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       check=True, capture_output=True, timeout=30)

    def entry(self, prefix: str, name: str) -> str:
        return (f'\n[[project]]\nname = "{name}"\nprefix = "{prefix}"\nrepo = "acme/{name}"\n'
                f'account = "acme"\npath = "{self.root / name}"\n{PROTOCOL}')

    def denied(self, command: str, cwd: Path) -> bool:
        return bool(lane1.decision(command, cwd))

    def all_gates(self, command: str, cwd: Path) -> dict[str, bool]:
        with mock.patch.dict(os.environ, {"LANE": "2"}):
            second = lane2.raw_post_denial(command, cwd) is not None
        return {"lane 1": self.denied(command, cwd), "lane 2": second,
                "codex": codex.direct_post_denial(command, cwd) is not None}


class UnresolvedRepo(Case):
    def test_tc1_outside_every_checkout_both_forms_are_denied(self) -> None:
        for command in (POST, SCRIPT):
            with self.subTest(command=command):
                self.assertTrue(self.denied(command, self.outside))

    def test_tc3_no_repo_named_is_denied_in_a_registered_checkout_and_its_worktree(self) -> None:
        self.git("-C", str(self.app), "commit", "-q", "--allow-empty", "-m", "x")
        worktree = self.root / "app-5-impl"
        self.git("-C", str(self.app), "worktree", "add", "-q", "--detach", str(worktree))
        for cwd in (self.app, worktree):
            with self.subTest(cwd=cwd.name):
                self.assertTrue(self.denied(POST, cwd))

    def test_tc10_a_cd_the_hooks_cannot_follow_is_denied_by_every_gate(self) -> None:
        """Run from a checkout without the key: resolving that cwd would allow a
        post that really runs in the guarded checkout."""
        target = self.guarded
        for command in (f'D={target}; cd "$D"; {POST}', f"cd -- {target} && {POST}",
                        f"builtin cd {target} && {POST}", f"pushd {target} && {POST}"):
            with self.subTest(command=command):
                self.assertEqual(self.all_gates(command, self.app),
                                 {"lane 1": True, "lane 2": True, "codex": True})

    def test_tc11_an_abbreviated_repo_flag_is_denied(self) -> None:
        self.assertEqual(self.all_gates(f"{SCRIPT} --rep acme/guarded", self.app),
                         {"lane 1": True, "lane 2": True, "codex": True})


class NamedRepo(Case):
    def test_tc2_tc3_the_key_decides_for_a_repo_named_by_the_environment(self) -> None:
        for repo, expected in (("acme/guarded", True), ("acme/app", False), ("acme/unlisted", True)):
            with self.subTest(repo=repo), mock.patch.dict(os.environ, {"GH_REPO": repo}):
                self.assertEqual(self.denied(POST, self.outside), expected)

    def test_tc3_the_key_decides_for_a_repo_named_by_mise_toml(self) -> None:
        for path, expected in ((self.guarded, True), (self.app, False)):
            (path / "mise.toml").write_text(f'[env]\nGH_REPO = "acme/{path.name}"\n', encoding="utf-8")
            with self.subTest(repo=path.name):
                self.assertEqual(self.denied(POST, path), expected)

    def test_tc2_the_key_decides_for_a_repo_named_by_the_flag(self) -> None:
        for repo, expected in (("acme/guarded", True), ("acme/app", False)):
            with self.subTest(repo=repo):
                self.assertEqual(self.denied(f"{SCRIPT} --repo {repo}", self.outside), expected)

    def test_tc4_an_overlay_cannot_switch_the_guard_off(self) -> None:
        self.git("-C", str(self.guarded), "remote", "add", "origin",
                 "https://github.com/acme/guarded.git")
        write_overlay(self.guarded, overlay_text("guarded", "Z", "acme/guarded")
                      + "[project.protocol]\nlane1_raw_post_comment = false\n")
        read = manifest_overlay.path_project(self.guarded, None)
        self.assertFalse(read.protocol.lane1_raw_post_comment)  # the overlay is valid and says off
        with mock.patch.dict(os.environ, {"GH_REPO": "acme/guarded"}):
            self.assertTrue(self.denied(POST, self.guarded))


class FailsClosed(Case):
    def test_tc9_a_failed_import_denies_the_post_and_nothing_else(self) -> None:
        with mock.patch.dict(sys.modules, {"manifest_scope": None}), \
             mock.patch.dict(os.environ, {"GH_REPO": "acme/app"}):
            self.assertTrue(self.denied(POST, self.outside))
            self.assertFalse(self.denied("git status", self.outside))

    def test_an_unreadable_manifest_denies(self) -> None:
        Path(os.environ["FORGE_PROJECTS_MANIFEST"]).write_text("[[project\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"GH_REPO": "acme/app"}):
            self.assertTrue(self.denied(POST, self.outside))


if __name__ == "__main__":
    unittest.main()
