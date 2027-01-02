#!/usr/bin/env python3
"""The forge root at a real lane launch (harmonic-forge#1526): the
launcher-checkout fallback, the rules pull at the resolved root, the root
notice line, and the pin that keeps a launch under test from pulling the
checkout under test.

Uses `test_lane_launchers.py`'s fixture tree (stubbed CLIs, a fixture HOME
declaring the operator overlay). Every launch but the fallback case pins
`HARMONIC_FORGE_ROOT` to a fixture root that holds no real checkout.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import baseline_capture as bc
import test_lane_launchers as tll

WORKTREE = HERE.parent.parent


def _git_state() -> tuple:
    """HEAD, reflog length and FETCH_HEAD mtime of the checkout under test.
    FETCH_HEAD is the proof no pull ran: `git pull --ff-only` fetches before it
    refuses, so HEAD and the reflog alone cannot show it."""
    def git(*args):
        return subprocess.run(["git", "-C", str(WORKTREE), *args], check=True,
                              capture_output=True, text=True).stdout.strip()
    fetch_head = Path(WORKTREE, git("rev-parse", "--git-path", "FETCH_HEAD"))
    return (git("rev-parse", "HEAD"), len(git("reflog").splitlines()),
            fetch_head.stat().st_mtime_ns if fetch_head.exists() else None)


def _roots(cell: dict) -> set[str]:
    """Each `--settings` command's script directory, with the one script outside
    `tools/hooks` (harmonic-forge#2216) counted under the same root."""
    hooks = tll._settings_value(cell)["hooks"]
    return {h["command"].split('"')[1].replace("/tools/gh/block_closing_keywords.py", "/tools/hooks/x").rsplit("/", 1)[0]
            for blocks in hooks.values() for b in blocks for h in b["hooks"]}


def _notices(cell: dict) -> list[str]:
    return [line for line in cell["stderr"].splitlines() if "forge root " in line]


class LauncherCheckoutFallback(unittest.TestCase):
    """Test Case 3 and 10(b): no HARMONIC_FORGE_ROOT, no `forge_root`, and a
    HOME with no `harmonic-forge`: the launcher's own checkout is the root."""

    def test_the_launchers_own_checkout_is_used_and_no_notice_prints(self):
        with tll._FixtureTree() as tree:
            shutil.rmtree(tree.forge)
            tree.lane_dir = tll.RegistryIntegrity._copy_lane_dir(None, tree.root)
            checkout = tree.lane_dir.parent.parent
            self.assertFalse(any((d / "sync_rules.py").exists() for d in (checkout, *checkout.parents)))
            cell = tree.run("1", [], LANE_CLI="claude", HARMONIC_FORGE_ROOT="")
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertEqual(_roots(cell), {f"{checkout}/tools/hooks"})
            self.assertEqual(_notices(cell), [])


class RulesPullAtTheRoot(unittest.TestCase):
    """Test Case 6 and 10(a): the pull runs the resolved root's
    `sync_rules.py`, never `$HOME/harmonic-forge`'s and never the checkout
    under test's; the notice names the root and its source, once."""

    def test_the_pull_runs_at_the_root_and_the_notice_names_it(self):
        with tll._FixtureTree() as tree:
            root = tree.root / "other-forge"
            root.mkdir()
            shutil.copytree(WORKTREE / "tools" / "hooks", root / "tools" / "hooks",
                            ignore=shutil.ignore_patterns("__pycache__"))
            (root / "tools" / "gh").mkdir()
            shutil.copy(WORKTREE / "tools" / "gh" / "block_closing_keywords.py", root / "tools" / "gh")
            (root / "sync_rules.py").write_text(
                "from pathlib import Path\n"
                "Path(__file__).with_name('pulled').write_text('yes')\n")
            before = _git_state()
            cell = tree.run("1", [], LANE_CLI="claude", HARMONIC_FORGE_ROOT=str(root))
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertTrue((root / "pulled").is_file(), cell["stderr"])
            self.assertEqual(_git_state(), before)
            notices = _notices(cell)
            self.assertEqual(len(notices), 1, cell["stderr"])
            self.assertIn(f"forge root {root} (from HARMONIC_FORGE_ROOT)", notices[0])
            self.assertEqual(_roots(cell), {f"{root}/tools/hooks"})


class LaunchFolderRefresh(unittest.TestCase):
    """harmonic-forge#2199 AC7: after the pull, the launch folder's own rules are
    synced from the root; a failure prints one line and the launch goes on."""

    _STUB = ("import sys\nfrom pathlib import Path\n"
             "here = Path(__file__)\n"
             "with here.with_name('calls').open('a') as fh:\n"
             "    fh.write(' '.join(sys.argv[1:]) + ' ' + str(Path.cwd()) + '\\n')\n"
             "print('noise', file=sys.stderr)\n"
             "sys.exit({code} if '--project' in sys.argv else 0)\n")

    def _launch(self, code: int = 0, rules: str = "linked", own: bool = False) -> tuple[dict, list[str], Path]:
        with tll._FixtureTree() as tree:
            root = tree.root / "other-forge"
            shutil.copytree(WORKTREE / "tools" / "hooks", root / "tools" / "hooks",
                            ignore=shutil.ignore_patterns("__pycache__"))
            (root / "tools" / "gh").mkdir()
            shutil.copy(WORKTREE / "tools" / "gh" / "block_closing_keywords.py", root / "tools" / "gh")
            (root / "sync_rules.py").write_text(self._STUB.replace("{code}", str(code)))
            folder = tree.main
            delivered = folder / ".claude" / "rules"
            for base in (root, tree.root / "main-forge"):
                (base / "rules").mkdir(parents=True)
                (base / "rules" / "lane-shorthand.md").write_text("r")
            if rules != "none":
                delivered.mkdir(parents=True, exist_ok=True)
                (delivered / "mine.md").write_text("mine")
            if rules in ("linked", "other root"):
                base = root if rules == "linked" else tree.root / "main-forge"
                (delivered / "lane-shorthand.md").symlink_to(base / "rules" / "lane-shorthand.md")
            if own:
                (folder / "sync_rules.py").write_text("")
            cell = tree.run("1", [], LANE_CLI="claude", HARMONIC_FORGE_ROOT=str(root))
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertEqual(delivered.exists(), rules != "none")
            return cell, (root / "calls").read_text().splitlines(), folder

    def test_the_launch_folder_is_synced_after_the_pull(self):
        cell, calls, folder = self._launch()
        self.assertEqual(calls, [f"--pull {folder}", f"--project . {folder}"])
        self.assertNotIn(f"the platform sync of {folder} did not finish cleanly", cell["stderr"])

    def test_only_a_folder_that_this_root_serves_is_synced(self):
        """Not one with no rules, one that was never synced, one that another
        forge root serves, or a forge checkout."""
        for options in ({"rules": "none"}, {"rules": "never synced"}, {"rules": "other root"}, {"own": True}):
            with self.subTest(options):
                _cell, calls, folder = self._launch(**options)
                self.assertEqual(calls, [f"--pull {folder}"])

    def test_a_failed_refresh_prints_a_line_and_the_launch_goes_on(self):
        cell, calls, folder = self._launch(code=1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(cell["stderr"].count(f"the platform sync of {folder} did not finish cleanly"), 1)
        self.assertEqual(cell["stderr"].count("noise"), 1)  # the pull's; the sync's own output is silenced


SETTINGS = ".claude/settings.local.json"
NEW = "tools/hooks/remind_gate_readiness_sweep.py"  # a real script that no manifest declares
BROUGHT = "were brought up to date"
NOT_CLEAN = "the sync of forge's hooks and permission rules did not finish cleanly"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


class RepoSync(unittest.TestCase):
    """harmonic-forge#2208 AC2 and AC4: one sync of this repo before the pull and one after it,
    whatever the pull does; a failure is one line and never stops the launch. The sync is a stub:
    `code` and `said` are its first call's, and `then` is the second call's exit code."""

    def _launch(self, lane: str = "2", code: int = 0, said: str = "unchanged", pull: str = "", sync: str = "",
                limited: str = "", then: int | None = None) -> tuple[str, list[str], Path]:
        with tll._FixtureTree() as tree:
            root = tree.root / "other-forge"
            for name in ("hooks", "gh"):
                shutil.copytree(WORKTREE / "tools" / name, root / "tools" / name,
                                ignore=shutil.ignore_patterns("__pycache__"))
            (root / "tools/onboard").mkdir()
            note = f"import sys, time\nwith open({str(root / 'calls')!r}, 'a') as fh:\n    fh.write(%s + '\\n')\n"
            (root / "sync_rules.py").write_text(note % "'pull'" + pull)
            (root / "tools/onboard/sync_pieces.py").write_text(
                note % "' '.join(sys.argv[1:])" + sync
                + f"first = open({str(root / 'calls')!r}).read().count('--project') == 1\n"
                + f"for n in 'abc':\n    print(f'sync_pieces: /{{n}}/{SETTINGS}:', {said!r} if first else 'unchanged')\n"
                + f"print('noise', file=sys.stderr)\nsys.exit({code} if first else {code if then is None else then})\n")
            if limited:  # a stand-in `timeout` that shortens the limit of this one call
                stub = tree.stub_bin / "timeout"
                stub.write_text('#!/bin/sh\ncase "$*" in *"' + limited
                                + f'"*) shift; set -- 0.5 "$@";; esac\nexec {shutil.which("timeout")} "$@"\n')
                stub.chmod(0o755)
            cell = tree.run(lane, [], LANE_CLI="claude", HARMONIC_FORGE_ROOT=str(root))
            self.assertTrue(cell["launched"], cell.get("stderr"))
            self.assertNotIn("noise", cell["stderr"])
            return cell["stderr"], (root / "calls").read_text().splitlines(), Path(cell["cwd"])

    def test_the_launch_folder_is_synced_before_the_pull_and_after_it(self):
        for lane in ("1", "2", "3"):
            with self.subTest(lane=lane):
                said, calls, folder = self._launch(lane)
                self.assertEqual(calls, [f"--project {folder}", "pull", f"--project {folder}"])
                self.assertEqual((said.count(BROUGHT), said.count(NOT_CLEAN)), (0, 0), said)

    def test_several_written_files_are_one_line(self):
        said, _calls, folder = self._launch(said="written")
        self.assertEqual(said.count(f"lane2: this repo's forge hooks and permission rules {BROUGHT}"), 1, said)
        self.assertEqual(said.count(BROUGHT), 1, said)

    def test_a_pull_that_fails_stops_neither_sync(self):
        said, calls, folder = self._launch(pull="sys.exit(2)\n")
        self.assertIn("--pull failed or timed out", said)
        self.assertEqual(calls, [f"--project {folder}", "pull", f"--project {folder}"])

    def test_a_pull_that_reaches_its_limit_cuts_no_sync_short(self):
        said, calls, folder = self._launch(pull="time.sleep(60)\n", limited="sync_rules.py --pull", said="written")
        self.assertIn("--pull failed or timed out", said)
        self.assertEqual(calls, [f"--project {folder}", "pull", f"--project {folder}"])
        self.assertEqual((said.count(BROUGHT), said.count(NOT_CLEAN)), (1, 0), said)

    def test_a_sync_that_hangs_ends_at_its_own_limit(self):
        said, calls, folder = self._launch(sync="time.sleep(60)\n", limited="sync_pieces.py")
        self.assertEqual(calls, [f"--project {folder}", "pull", f"--project {folder}"])
        self.assertEqual((said.count(BROUGHT), said.count(NOT_CLEAN)), (0, 1), said)

    def test_a_failed_sync_is_one_line_and_the_launch_goes_on(self):
        """3 included: a forge checkout that may not sync has repaired nothing."""
        for code, lines in ((1, 1), (2, 1), (3, 1), (4, 0)):
            with self.subTest(code=code):
                said, _calls, folder = self._launch(code=code)
                self.assertEqual(said.count(NOT_CLEAN), lines, said)
                self.assertEqual(said.count(f"tools/onboard/sync_pieces.py --project {folder}"), lines, said)

    def test_a_failure_of_either_sync_is_one_line(self):
        """The first one's too: git's silent sync, in the pull, can repair what it left."""
        for code, then in ((1, 0), (0, 1)):
            with self.subTest(code=code, then=then):
                said, _calls, _folder = self._launch(code=code, then=then)
                self.assertEqual(said.count(NOT_CLEAN), 1, said)


class RepoSyncForReal(unittest.TestCase):
    """harmonic-forge#2208 AC1 and AC3, with the real pull and the real sync: the forge root
    is a git repo of its own, made of this checkout's tracked files and registered."""

    def setUp(self):
        self.tree = self.enterContext(tll._FixtureTree())
        self.root = self.tree.root / "other-forge"
        names = _git(WORKTREE, "ls-files", "-z").split("\0")
        for name in filter(None, names):
            if (WORKTREE / name).is_file():
                (self.root / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(WORKTREE / name, self.root / name)
        self.register(self.tree.main)
        origin = self.tree.root / "forge-origin.git"
        _git(self.tree.root, "init", "-q", "--bare", "-b", "main", str(origin))
        _git(self.root, "init", "-q", "-b", "main")
        self.commit()
        _git(self.root, "remote", "add", "origin", str(origin))
        _git(self.root, "push", "-q", "-u", "origin", "main")
        with (self.tree.main / ".git/info/exclude").open("a") as fh:
            fh.write(SETTINGS + "\n")
        self.files = [checkout / SETTINGS for checkout in (self.tree.main, self.tree.lane2, self.tree.lane3)]

    def register(self, main: Path) -> None:
        self.tree.write_manifest(at=self.root / "projects.toml")
        text = (self.root / "projects.toml").read_text().replace(f'path = "{self.tree.main}"', f'path = "{main}"')
        (self.root / "projects.toml").write_text(
            f'[[project]]\nname = "forge"\nprefix = "F"\npath = "{self.root}"\n\n' + text)

    def commit(self) -> None:
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "--no-verify", "-m", "x")

    def launch(self, lane: str = "2") -> str:
        cell = self.tree.run(lane, [], LANE_CLI="claude", HARMONIC_FORGE_ROOT=str(self.root))
        self.assertTrue(cell["launched"], cell.get("stderr"))
        self.assertNotIn(NOT_CLEAN, cell["stderr"])
        return cell["stderr"]

    @staticmethod
    def add_a_piece(forge: Path) -> None:
        with (forge / "tools/registry/pieces.core.toml").open("a") as fh:
            fh.write(f'\n[[piece]]\nname = "brand-new"\nkind = "hook"\nfile = "{NEW}"\nlevel = "standard"\n'
                     'codex = false\nwiring = [{event = "Stop", order = 999, guarded = false}]\n')

    def lose_a_line(self) -> list[str]:
        """Take the first PreToolUse block out of the main checkout's file; what every file held."""
        whole = [path.read_text() for path in self.files]
        data = json.loads(whole[0])
        del data["hooks"]["PreToolUse"][0]
        self.files[0].write_text(json.dumps(data))
        return whole

    def test_a_lost_line_is_back_and_the_launch_says_so_once(self):
        self.assertEqual(self.launch().count(BROUGHT), 1)
        whole = self.lose_a_line()
        self.assertEqual(self.launch().count(BROUGHT), 1)
        self.assertEqual([path.read_text() for path in self.files], whole)
        self.assertNotIn(BROUGHT, self.launch())

    def test_a_launch_at_a_tag_stays_there_and_brings_in_nothing_new(self):
        _git(self.root, "tag", "v1")
        tagged = _git(self.root, "rev-parse", "HEAD")
        self.add_a_piece(self.root)
        self.commit()
        _git(self.root, "push", "-q", "origin", "main")
        _git(self.root, "checkout", "-q", "v1")
        self.launch()
        whole = self.lose_a_line()
        self.assertEqual(self.launch().count(BROUGHT), 1)
        self.assertEqual(_git(self.root, "rev-parse", "HEAD"), tagged)
        self.assertEqual([path.read_text() for path in self.files], whole)
        self.assertNotIn(NEW, whole[0])
        _git(self.root, "checkout", "-q", "main")  # the newer piece is real: main does bring it in
        self.launch()
        self.assertIn(NEW, self.files[0].read_text())

    def test_a_lane_folder_that_is_a_separate_clone_is_repaired(self):
        _git(self.tree.main, "worktree", "remove", "--force", str(self.tree.lane2))
        _git(self.tree.root, "clone", "-q", _git(self.tree.main, "remote", "get-url", "origin"), str(self.tree.lane2))
        with (self.tree.lane2 / ".git/info/exclude").open("a") as fh:
            fh.write(SETTINGS + "\n")
        bc.write_codex_hooks(self.tree.lane2)
        self.files.insert(0, self.files.pop(1))  # the line is lost in the clone
        self.launch()
        whole = self.lose_a_line()
        self.assertEqual(self.launch().count(BROUGHT), 1)
        self.assertEqual([path.read_text() for path in self.files], whole)

    def test_a_line_that_the_pull_would_repair_is_announced_once(self):
        """The pull moves `main`, and git then runs forge's own silent sync."""
        _git(self.root, "config", "core.hooksPath", ".githooks")
        self.launch()
        self.commit_upstream()
        whole = self.lose_a_line()
        before = _git(self.root, "rev-parse", "HEAD")
        self.assertEqual(self.launch().count(BROUGHT), 1)
        self.assertNotEqual(_git(self.root, "rev-parse", "HEAD"), before)
        self.assertEqual([path.read_text() for path in self.files], whole)

    def test_what_the_pull_brings_is_in_the_settings_at_the_same_launch(self):
        """With no git hooks in the forge checkout, the pull syncs nothing itself."""
        self.launch()
        self.commit_upstream(self.add_a_piece)
        self.assertNotIn(NEW, self.files[0].read_text())
        self.assertEqual(self.launch().count(BROUGHT), 1)
        for path in self.files:
            self.assertIn(NEW, path.read_text())

    def lane1_in_the_forge_checkout(self) -> None:
        """Forge itself becomes the launch folder, one commit behind its origin, git hooks on."""
        origin = self.tree.root / "github.com/vitalharmony/forge.git"  # the launcher reads the account from it
        (self.tree.root / "forge-origin.git").rename(origin)
        (self.tree.root / "forge-origin.git").symlink_to(origin)
        _git(self.root, "remote", "set-url", "origin", str(origin))
        text = (self.root / "projects.toml").read_text()
        (self.root / "projects.toml").write_text(text.replace(
            'name = "forge"\n', 'name = "forge"\nrepo = "vitalharmony/forge"\naccount = "vitalharmony"\n', 1))
        with (self.root / ".git/info/exclude").open("a") as fh:
            fh.write(SETTINGS + "\n")
        bc.write_codex_hooks(self.root)
        self.commit()
        _git(self.root, "push", "-q", "origin", "main")
        _git(self.root, "config", "core.hooksPath", ".githooks")
        self.tree.main, self.tree.lane_dir = self.root, self.root / "tools/lane"
        self.files = [self.root / SETTINGS]

    def test_lane_1_in_the_forge_checkout_says_what_its_own_update_would_repair(self):
        self.lane1_in_the_forge_checkout()
        self.launch("1")
        self.commit_upstream()
        whole = self.lose_a_line()
        before = _git(self.root, "rev-parse", "HEAD")
        said = self.launch("1")
        self.assertEqual(said.count(BROUGHT), 1, said)
        self.assertNotEqual(_git(self.root, "rev-parse", "HEAD"), before)
        self.assertEqual([path.read_text() for path in self.files], whole)
        self.assertNotIn(BROUGHT, self.launch("1"))

    def test_lane_1_in_a_forge_checkout_that_may_not_sync_launches_with_one_line(self):
        self.lane1_in_the_forge_checkout()
        _git(self.root, "checkout", "-q", "-b", "feature")
        cell = self.tree.run("1", [], LANE_CLI="claude", HARMONIC_FORGE_ROOT=str(self.root))
        self.assertTrue(cell["launched"], cell.get("stderr"))
        self.assertEqual(cell["stderr"].count(NOT_CLEAN), 1, cell["stderr"])

    def commit_upstream(self, change=lambda checkout: None) -> None:
        """One more commit on the origin's `main`, which the forge root does not have."""
        other = self.tree.root / "upstream"
        _git(self.tree.root, "clone", "-q", str(self.tree.root / "forge-origin.git"), str(other))
        change(other)
        _git(other, "commit", "-q", "--allow-empty", "-a", "--no-verify", "-m", "newer")
        _git(other, "push", "-q", "origin", "main")

    def test_an_unregistered_repo_launches_with_no_line(self):
        self.register(self.tree.root / "elsewhere")
        self.commit()
        self.assertNotIn(BROUGHT, self.launch())
        self.assertFalse(self.files[0].exists())


class RootRefusalLaunch(unittest.TestCase):
    """Round 1 survivor 3: a root that does not resolve refuses the launch at
    `_lane_forge_root.sh`'s own refusal line, before the pull or the build."""

    def test_a_root_with_no_tools_hooks_launches_nothing(self):
        with tll._FixtureTree() as tree:
            for name in ("missing", "bare"):
                root = tree.root / name
                if name == "bare":
                    root.mkdir()
                with self.subTest(root=name):
                    cell = tree.run("1", [], LANE_CLI="claude", HARMONIC_FORGE_ROOT=str(root))
                    self.assertFalse(cell["launched"], cell["stderr"])
                    self.assertNotEqual(cell["returncode"], 0)
                    self.assertIn("the forge root could not be resolved", cell["stderr"])
                    self.assertIn(f"forge root {str(root)!r} (from HARMONIC_FORGE_ROOT", cell["stderr"])
                    self.assertNotIn("sync_rules.py --pull failed", cell["stderr"])


class EmptyRootFieldsRefuse(unittest.TestCase):
    """Post-verdict check 2, survivor 2: a `root` producer that exits 0 with an
    empty field refuses the launch at `_lane_forge_root.sh`, naming the value
    as written where there is one, before the pull or any other hookset call."""

    _STUB = ("import sys\nfrom pathlib import Path\n"
             "if sys.argv[1:2] != ['root']:\n"
             "    Path(__file__).with_name('called-past-root').write_text(' '.join(sys.argv[1:]))\n"
             "    sys.exit(1)\n"
             "sys.stdout.write(''.join(f'{f}\\0' for f in {fields!r}))\n")

    def _launch(self, fields: list[str]) -> tuple[dict, Path]:
        with tll._FixtureTree() as tree:
            tree.lane_dir = tll.RegistryIntegrity._copy_lane_dir(None, tree.root)
            # A real root whose rules pull leaves a marker, so a pull that would
            # succeed is seen, not only one that fails (post-verdict check 4).
            root = tree.root / "fx-root"
            root.mkdir()
            (root / "sync_rules.py").write_text(
                "from pathlib import Path\n"
                "Path(__file__).with_name('pulled').write_text('yes')\n")
            fields = [str(root) if f == "@ROOT@" else f for f in fields]
            stub = tree.lane_dir / "lane_hookset.py"
            stub.unlink()
            stub.write_text(self._STUB.replace("{fields!r}", repr(fields)))
            cell = tree.run("1", [], LANE_CLI="claude", HARMONIC_FORGE_ROOT="")
            self.assertFalse((root / "pulled").exists(), cell["stderr"])
            return cell, (tree.lane_dir / "called-past-root").exists()

    def test_four_empty_fields_refuse(self):
        cell, past = self._launch(["", "", "", ""])
        self.assertFalse(cell["launched"], cell["stderr"])
        self.assertNotEqual(cell["returncode"], 0)
        self.assertIn("the root producer exited 0 with empty field(s): set root source as-written",
                      cell["stderr"])
        self.assertNotIn("sync_rules.py --pull failed", cell["stderr"])
        self.assertFalse(past, cell["stderr"])

    def test_an_empty_root_names_the_value_as_written(self):
        cell, past = self._launch(["/fx/lane_hooks.json", "", "HARMONIC_FORGE_ROOT", "/fx/as-written"])
        self.assertFalse(cell["launched"], cell["stderr"])
        self.assertIn("forge root '/fx/as-written' (from HARMONIC_FORGE_ROOT): the root producer "
                      "exited 0 with empty field(s): root", cell["stderr"])
        self.assertNotIn("forge root  (from", cell["stderr"])
        self.assertFalse(past, cell["stderr"])

    # Operator ruling D35: each field alone, so a guard narrowed to skip any one
    # field (or to check only the resolved root) fails the test for that field.
    _FULL = {"set": "/fx/lane_hooks.json", "root": "@ROOT@",
             "source": "HARMONIC_FORGE_ROOT", "as-written": "/fx/as-written"}

    def _only_empty_refuses(self, field: str, named: str):
        fields = dict(self._FULL, **{field: ""})
        cell, past = self._launch(list(fields.values()))
        self.assertFalse(cell["launched"], cell["stderr"])
        self.assertNotEqual(cell["returncode"], 0)
        self.assertIn(f"{named}: the root producer exited 0 with empty field(s): {field} -- "
                      "refusing to launch", cell["stderr"])
        self.assertNotIn("sync_rules.py --pull failed", cell["stderr"])
        self.assertFalse(past, cell["stderr"])

    def test_only_an_empty_set_refuses(self):
        self._only_empty_refuses("set", "forge root '/fx/as-written' (from HARMONIC_FORGE_ROOT)")

    def test_only_an_empty_root_refuses(self):
        self._only_empty_refuses("root", "forge root '/fx/as-written' (from HARMONIC_FORGE_ROOT)")

    def test_only_an_empty_source_refuses(self):
        self._only_empty_refuses("source", "forge root '/fx/as-written' (from an empty source)")

    def test_only_an_empty_as_written_refuses(self):
        self._only_empty_refuses("as-written", "the forge root (its value as written is empty too)")


class BuildRefusalNamesTheValueAsWritten(unittest.TestCase):
    """Sticky-wicket C1 (and D1's build refusal under a non-default source): a
    root that resolves but lacks a target refuses at the build, naming the
    `forge_root` value exactly as written, then its source, then its
    resolved form."""

    def test_a_home_relative_forge_root_is_named_as_written(self):
        with tll._FixtureTree() as tree:
            tree.lane_dir = tll.RegistryIntegrity._copy_lane_dir(None, tree.root)
            (tree.home / "fx").mkdir()
            fx2 = tree.home / "fx2"
            shutil.copytree(WORKTREE / "tools" / "hooks", fx2 / "tools" / "hooks",
                            ignore=shutil.ignore_patterns("__pycache__"))
            (fx2 / "tools" / "gh").mkdir()
            shutil.copy(WORKTREE / "tools" / "gh" / "block_closing_keywords.py", fx2 / "tools" / "gh")
            (fx2 / "tools" / "hooks" / "block_blind_repeat.py").unlink()
            with tree.instance_toml.open("a", encoding="utf-8") as fh:
                fh.write('forge_root = "~/fx/../fx2"\n')
            cell = tree.run("1", [], LANE_CLI="claude", HARMONIC_FORGE_ROOT="")
            self.assertFalse(cell["launched"], cell["stderr"])
            self.assertIn("could not be built", cell["stderr"])
            self.assertIn(f"forge root '~/fx/../fx2' (from {tree.instance_toml} forge_root; "
                          f"resolves to {str(fx2)!r})", cell["stderr"])
            self.assertIn("block_blind_repeat.py", cell["stderr"])

    def test_a_tab_in_the_instance_toml_path_keeps_every_field(self):
        """Post-verdict survivor 2: the launch view crosses into the launcher
        NUL-ended, so a tab in the source's instance.toml path (under a HOME
        holding one) cannot shift the value as written into the source."""
        with tll._FixtureTree() as tree:
            tree.lane_dir = tll.RegistryIntegrity._copy_lane_dir(None, tree.root)
            fx2 = tree.root / "fx2"
            shutil.copytree(WORKTREE / "tools" / "hooks", fx2 / "tools" / "hooks",
                            ignore=shutil.ignore_patterns("__pycache__"))
            (fx2 / "tools" / "gh").mkdir()
            shutil.copy(WORKTREE / "tools" / "gh" / "block_closing_keywords.py", fx2 / "tools" / "gh")
            (fx2 / "tools" / "hooks" / "block_blind_repeat.py").unlink()
            home = tree.root / "ho\tme"
            shutil.copytree(tree.home, home, symlinks=True)
            toml = home / ".config" / "harmonic-forge" / "instance.toml"
            written = f"{fx2}/tools/.."
            with toml.open("a", encoding="utf-8") as fh:
                fh.write(f'forge_root = "{written}"\n')
            cell = tree.run("1", [], LANE_CLI="claude", HARMONIC_FORGE_ROOT="", HOME=str(home))
            self.assertFalse(cell["launched"], cell["stderr"])
            self.assertIn("could not be built", cell["stderr"])
            self.assertIn(f"forge root {written!r} (from {toml} forge_root; resolves to {str(fx2)!r})",
                          cell["stderr"])


class ForgeRootPin(unittest.TestCase):
    """Test Case 8: an empty root over a lane dir inside a checkout holding
    `sync_rules.py` raises before any subprocess, at both launch helpers."""

    def test_capture_cell_raises_before_any_subprocess(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(bc.subprocess, "run", side_effect=AssertionError("launched")):
            with self.assertRaises(RuntimeError) as raised:
                bc.capture_cell(tll.LANE_DIR, Path(tmp), Path(tmp), "1", [],
                                env_overrides={"HOME": tmp, "HARMONIC_FORGE_ROOT": ""})
        self.assertIn(str(tll.LANE_DIR), str(raised.exception))
        self.assertIn("git pull --ff-only", str(raised.exception))

    def test_run_script_raises_too(self):
        with tll._FixtureTree() as tree, \
                mock.patch.object(subprocess, "run", side_effect=AssertionError("launched")):
            with self.assertRaisesRegex(RuntimeError, "HARMONIC_FORGE_ROOT is empty"):
                tree.run_script("lane1", HARMONIC_FORGE_ROOT="")

    def test_a_set_root_passes_and_xdg_defaults_to_the_home(self):
        env = {"HOME": "/h", "HARMONIC_FORGE_ROOT": "/r"}
        bc.pin_forge_root(env, tll.LANE_DIR)
        self.assertEqual(env, {"HOME": "/h", "HARMONIC_FORGE_ROOT": "/r", "XDG_CONFIG_HOME": "/h/.config"})


if __name__ == "__main__":
    unittest.main()
