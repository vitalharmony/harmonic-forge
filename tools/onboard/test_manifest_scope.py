#!/usr/bin/env python3
"""Tests for `manifest_scope.home_project`, the home-repo rule (harmonic-forge#1596).

Scratch manifests are passed as `manifest=`; the partition case reads the
checked-in `projects.toml` on purpose (AC4: the operator's repos are unchanged).
"""
from __future__ import annotations

import ast
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import manifest  # noqa: E402
import manifest_scope as ms  # noqa: E402
from manifest_protocol import ManifestError  # noqa: E402
from test_manifest_overlay import PROTOCOL  # noqa: E402


def entry(prefix: str, repo: str, account: str | None, name: str | None = None) -> str:
    acct = f'account = "{account}"\n' if account is not None else ""
    return f'[[project]]\nname = "{name or prefix}"\nprefix = "{prefix}"\nrepo = "{repo}"\n{acct}'


class Scratch(unittest.TestCase):
    def write(self, text: str) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "projects.toml"
        path.write_text(text, encoding="utf-8")
        return path


class HomeProject(Scratch):
    def test_registered_and_owner_equals_account_is_home(self) -> None:
        path = self.write(entry("Z", "acme/app", "acme") + entry("Q", "Acme/Other", "ACME"))
        self.assertEqual(ms.home_project("acme/app", path).prefix, "Z")
        self.assertEqual(ms.home_project("https://github.com/ACME/App.git", path).prefix, "Z")
        self.assertEqual(ms.home_project("acme/other", path).prefix, "Q")

    def test_owner_other_than_account_unregistered_or_malformed_is_not_home(self) -> None:
        path = self.write(entry("Z", "acme/app", "someone") + entry("Q", "acme/q", "acme"))
        for repo in ("acme/app", "acme/unlisted", "not a repo", "a/b/c", ""):
            with self.subTest(repo=repo):
                self.assertIsNone(ms.home_project(repo, path))

    def test_a_non_ascii_account_is_never_home(self) -> None:
        """Pitch revision 4: `"ſcme".casefold()` is `"scme"`; ASCII lower is not."""
        path = self.write(entry("Z", "scme/app", "ſcme"))
        self.assertIsNone(ms.home_project("scme/app", path))

    def test_an_unreadable_or_invalid_manifest_is_never_home(self) -> None:
        invalid = self.write(entry("Z", "acme/app", "acme") + "onboarded = true\n")
        broken = self.write("[[project\n")
        for path in (invalid, broken, invalid.parent / "absent.toml"):
            with self.subTest(path=path.name):
                self.assertIsNone(ms.home_project("acme/app", path))
                self.assertIn("ManifestError", ms.manifest_error(path))
        self.assertIsNone(ms.manifest_error(self.write(entry("Z", "acme/app", "acme"))))


class RawPostGuarded(Scratch):
    """harmonic-forge#1597: only a registered repo without the key is unguarded."""

    def test_the_key_decides_and_every_doubt_is_guarded(self) -> None:
        path = self.write(entry("Z", "acme/on", "acme") + PROTOCOL + "lane1_raw_post_comment = true\n"
                          + entry("Q", "acme/off", "acme") + PROTOCOL + entry("X", "acme/bare", "acme"))
        self.assertFalse(ms.raw_post_guarded("acme/off", path))
        for repo in ("acme/on", "acme/bare", "acme/unlisted", "not a repo", "$X", "", None):
            with self.subTest(repo=repo):
                self.assertTrue(ms.raw_post_guarded(repo, path))
        self.assertTrue(ms.raw_post_guarded("acme/off", path.parent / "absent.toml"))

    def test_a_non_boolean_key_is_a_manifest_error(self) -> None:
        path = self.write(entry("Z", "acme/on", "acme") + PROTOCOL + 'lane1_raw_post_comment = "yes"\n')
        with self.assertRaisesRegex(ManifestError, "lane1_raw_post_comment must be boolean"):
            manifest.load(path)
        self.assertTrue(ms.raw_post_guarded("acme/on", path))

    def test_the_manifest_is_read_once_however_many_repos_are_asked_about(self) -> None:
        """One command can hold thousands of posts, each to its own repo; a second
        read per post would outrun Codex's 5-second hook limit."""
        good = self.write(entry("Q", "acme/off", "acme") + PROTOCOL)
        for path, guarded in ((good, False), (self.write("[[project\n"), True)):
            with self.subTest(guarded=guarded), \
                    mock.patch.object(manifest, "by_repo", side_effect=manifest.by_repo) as read:
                self.assertEqual({ms.raw_post_guarded("acme/off", path) for _ in range(3)}, {guarded})
                self.assertTrue(all(ms.raw_post_guarded(f"acme/n{n}", path) for n in range(20)))
                self.assertEqual(read.call_count, 1)

    def test_the_live_manifest_guards_hrse_and_not_forge(self) -> None:
        by_prefix = {p.prefix: p.repo for p in manifest.load() if p.repo}
        self.assertEqual([k for k in by_prefix if ms.raw_post_guarded(by_prefix[k])], ["H"])

    def test_the_module_imports_no_path_keyed_or_overlay_module(self) -> None:
        source = Path(ms.__file__).read_text(encoding="utf-8")
        imported = {name for node in ast.walk(ast.parse(source)) for name in (
            [alias.name for alias in node.names] if isinstance(node, ast.Import)
            else [node.module] if isinstance(node, ast.ImportFrom) else [])}
        self.assertEqual(imported & {"manifest_identity", "manifest_overlay"}, set())


class LivePartition(unittest.TestCase):
    """TC4 / AC4: the home rule on the checked-in manifest is today's partition."""

    def test_h_f_i_o_are_home_and_k_y_d_p_are_not(self) -> None:
        by_prefix = {p.prefix: p.repo for p in manifest.load() if p.repo}
        for prefix in "HFIO":
            with self.subTest(prefix=prefix):
                self.assertIsNotNone(ms.home_project(by_prefix[prefix]))
        for prefix in "KYDP":
            with self.subTest(prefix=prefix):
                self.assertIsNone(ms.home_project(by_prefix[prefix]))


class BranchHints(Scratch):
    """harmonic-forge#1598: the Tier gate's hints, and forge's own entry."""

    BOARD = 'board_owner = "acme"\nboard_number = "7"\n'

    def setUp(self) -> None:
        for cached in (ms.branch_hints, ms.forge_project):
            cached.cache_clear()
            self.addCleanup(cached.cache_clear)

    def test_a_home_repo_whose_account_owns_its_board_has_two_hints(self) -> None:
        path = self.write(entry("Z", "acme/app", "acme", "App") + self.BOARD
                          + entry("Q", "acme/no-board", "acme")
                          + entry("X", "acme/odd", "acme") + self.BOARD.replace("acme", "else")
                          + entry("W", "other/w", "acme") + self.BOARD)
        self.assertEqual({k: p.repo for k, p in ms.branch_hints(path).items()},
                         {"app": "acme/app", "z": "acme/app"})

    def test_unreadable_is_none_and_no_such_repo_is_an_empty_dict(self) -> None:
        home = entry("Z", "acme/app", "acme") + self.BOARD
        self.assertEqual(ms.branch_hints(self.write(entry("Z", "acme/app", "acme"))), {})
        latin = self.write("")
        latin.write_bytes(b"\xff\xfe\x00")
        for path in (latin, latin.parent / "absent.toml", self.write("[[project\n"),
                     self.write(home + "path = 5\n"), self.write(home + "path = false\n"),
                     self.write(home.replace('"7"', "7")), self.write(home.replace('"7"', "0")),
                     self.write(home.replace('board_owner = "acme"', "board_owner = 5")),
                     self.write(home.replace('board_owner = "acme"', 'board_owner = ["acme"]'))):
            with self.subTest(path=str(path)):
                self.assertIsNone(ms.branch_hints(path))
                self.assertIsNone(ms.worktree_target("app", path))

    def test_a_worktree_folder_is_looked_up_by_the_checkout_folder_name(self) -> None:
        path = self.write(entry("Z", "acme/app", "acme", "App") + self.BOARD + 'path = "/srv/The App"\n')
        self.assertEqual(ms.worktree_target("the app", path), "app")
        self.assertIsNone(ms.worktree_target("app", path))

    def test_forge_is_the_entry_of_this_checkouts_own_origin(self) -> None:
        path = self.write(entry("Z", "acme/app", "acme"))
        for url, want in (("https://github.com/acme/app.git", "acme/app"),
                          ("git@github.com:acme/app.git", "acme/app"),
                          ("https://github.com/acme/unlisted.git", None)):
            ms.forge_project.cache_clear()
            with self.subTest(url=url), mock.patch.dict("os.environ", FORGE_PROJECTS_MANIFEST=str(path)), \
                    mock.patch.object(subprocess, "run",
                                      return_value=mock.Mock(stdout=url + "\n", returncode=0)):
                found = ms.forge_project()
                self.assertEqual(found and found.repo, want)

    def test_forge_is_none_when_git_cannot_say(self) -> None:
        for error in (OSError("no git"), subprocess.TimeoutExpired("git", 2),
                      subprocess.CalledProcessError(2, "git")):
            ms.forge_project.cache_clear()
            with self.subTest(error=error), mock.patch.object(subprocess, "run", side_effect=error):
                self.assertIsNone(ms.forge_project())

    def test_forge_is_not_the_repo_an_inherited_git_dir_names(self) -> None:
        path = self.write(entry("Z", "acme/app", "acme"))
        other = path.parent / "other"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        subprocess.run(["git", "-C", str(other), "remote", "add", "origin",
                        "https://github.com/acme/app.git"], check=True)
        with mock.patch.dict("os.environ", FORGE_PROJECTS_MANIFEST=str(path), GIT_DIR=str(other / ".git")):
            self.assertIsNone(ms.forge_project())

    def test_tc8_an_overlay_changes_nothing_here(self) -> None:
        """An app repo's own `.claude/forge.toml` is never read (R1)."""
        path = self.write(entry("Z", "acme/app", "acme") + self.BOARD)
        root = path.parent / "app"
        (root / ".claude").mkdir(parents=True)
        (root / ".claude" / "forge.toml").write_text(
            entry("Q", "acme/overlay", "acme", "overlay") + self.BOARD, encoding="utf-8")
        with mock.patch.object(Path, "cwd", return_value=root):
            self.assertEqual(set(ms.branch_hints(path)), {"z"})


class PrefixValidation(Scratch):
    """Operator ruling 2026-11-25 (second round): one ASCII letter, unique in any case."""

    def test_a_lowercase_twin_of_a_prefix_is_refused(self) -> None:
        path = self.write(entry("H", "acme/a", "acme", "a") + entry("h", "acme/b", "acme", "b"))
        with self.assertRaisesRegex(ManifestError, "claimed by both"):
            manifest.load(path)

    def test_a_non_ascii_letter_is_refused(self) -> None:
        path = self.write(entry("ı", "acme/a", "acme"))
        with self.assertRaisesRegex(ManifestError, "single letter"):
            manifest.load(path)


class OverlayStaysOutOfGrantScope(unittest.TestCase):
    """TC8 / R1: only the overlay's consumers and the resolver name it.
    harmonic-forge#1579 adds the posting-side consumer, manifest_invoking
    (imported by l1_post, gate_ci, gh_issue and preclose_check).

    This is a spelling-bound regression tripwire for the naming files, not a
    guard: it sees only these spellings, and a read through any other one
    passes it. That overlay content never changes a grant writer's decision is
    checked by behavior, in tools/hooks/test_manifest_scoping.py
    OverlayContentNeverChangesGrantScope (harmonic-forge#1635 reforge, operator
    D52), which states its own residuals. The static import-edge derivation
    and the literal-import advisory are deleted (D52, D53)."""

    def grep(self, *args: str) -> list[str]:
        found = subprocess.run(["git", "-C", str(HERE.parents[1]), "grep", *args],
                               capture_output=True, text=True, check=False, timeout=60)
        return found.stdout.split()

    def test_only_these_production_files_name_the_overlay_resolver(self) -> None:
        found = self.grep("-l", "-E", "manifest_overlay|path_project|project_for_checkout", "--",
                          "tools/**/*.py", "skills/**/*.py", ":!**/test_*")
        # harmonic-forge#1663: the two grant-writing hooks name the module only to
        # arm its refusal; test_overlay_read_refusal pins what they may use.
        self.assertEqual(found, ["tools/hooks/batch_gate.py",
                                 "tools/hooks/expand_lane_shorthand.py",
                                 "tools/lane/ci_plan.py",
                                 "tools/onboard/doctor_repo_checks.py",
                                 "tools/onboard/manifest_identity.py",
                                 "tools/onboard/manifest_invoking.py",
                                 "tools/onboard/manifest_overlay.py"])
        for hook in ("tools/hooks/batch_gate.py", "tools/hooks/expand_lane_shorthand.py"):
            text = (HERE.parents[1] / hook).read_text(encoding="utf-8")
            self.assertNotIn("path_project", text, hook)
            self.assertNotIn("project_for_checkout", text, hook)


if __name__ == "__main__":
    unittest.main()
