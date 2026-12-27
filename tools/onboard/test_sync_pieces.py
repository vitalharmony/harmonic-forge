#!/usr/bin/env python3
"""The hook-line sync (harmonic-forge#2218), against throwaway repos and a throwaway HOME."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REAL = HERE.parents[1]
sys.path.insert(0, str(HERE))

import sync_pieces as S  # noqa: E402

SHORTHAND = 'python3 "${HOME}/harmonic-forge/tools/hooks/expand_lane_shorthand.py"'
DIGEST = 'python3 "${HOME}/harmonic-forge/tools/hooks/role_digest.py"'
SAVED = {"permissions": {"allow": ["Bash(ls:*)"]}, "model": "é"}


def git(*args: str, cwd: Path) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd,
                          env=env, capture_output=True, text=True, check=True, timeout=60).stdout


def commands(settings: dict) -> list[tuple[str, str | None, str]]:
    return [(event, block.get("matcher"), handler["command"])
            for event, blocks in settings.get("hooks", {}).items()
            for block in blocks for handler in block["hooks"]]


class Base(unittest.TestCase):
    """HOME links a stub forge root; projects.toml names it and two repos, `one` and `two`."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.forge = self.make_repo("work/forge")
        for name in ("3-lane-protocol.md", "sync_rules.py", "tools/hooks/role_digest.py",
                     "tools/hooks/expand_lane_shorthand.py"):
            (self.forge / name).parent.mkdir(parents=True, exist_ok=True)
            (self.forge / name).write_text("")
        self.commit(self.forge)
        (self.home / "harmonic-forge").symlink_to(self.forge)
        self.one, self.two = self.make_repo("work/one"), self.make_repo("work/two")
        self.registry = self.home / "projects.toml"
        self.register("~/harmonic-forge")
        for patch in (mock.patch.dict(os.environ, {"HOME": str(self.home),
                                                   "FORGE_PROJECTS_MANIFEST": str(self.registry)}),
                      mock.patch.object(S, "FORGE_ROOT", self.forge)):
            patch.start()
            self.addCleanup(patch.stop)

    def register(self, forge: str | None) -> None:
        rows = ([("forge", "F", forge)] if forge else []) + [
            ("one", "A", str(self.one)), ("two", "B", str(self.two)), ("absent", "C", "~/nowhere")]
        self.registry.write_text("".join(
            f'[[project]]\nname = "{n}"\nprefix = "{p}"\npath = "{path}"\n' for n, p, path in rows)
            + '[[project]]\nname = "pathless"\nprefix = "E"\n')

    def make_repo(self, name: str) -> Path:
        repo = self.home / name
        repo.mkdir(parents=True)
        git("init", "-q", "-b", "main", cwd=repo)
        (repo / ".gitignore").write_text(S.SETTINGS + "\n")
        self.commit(repo)
        return repo

    @staticmethod
    def commit(repo: Path) -> None:
        git("add", "-A", cwd=repo)
        git("commit", "-qm", "x", cwd=repo)

    def run_sync(self, *args: str) -> tuple[int, str]:
        text = io.StringIO()
        with contextlib.redirect_stdout(text), contextlib.redirect_stderr(text):
            code = S.main(list(args) or ["--all"])
        return code, text.getvalue()

    def put(self, repo: Path, settings: object) -> Path:
        path = repo / S.SETTINGS
        path.parent.mkdir(exist_ok=True)
        path.write_text(settings if isinstance(settings, str) else json.dumps(settings, ensure_ascii=False))
        return path

    def got(self, repo: Path) -> dict:
        return json.loads((repo / S.SETTINGS).read_text())


class WhatIsWritten(Base):
    def test_every_checkout_gets_both_hooks_on_every_start_event(self) -> None:  # AC1
        lane2 = self.home / "work/one-lane2"
        git("worktree", "add", "-q", "--detach", str(lane2), cwd=self.one)
        code, text = self.run_sync()
        self.assertEqual(code, 0, text)
        for repo in (self.one, lane2, self.two, self.forge):
            self.assertEqual(commands(self.got(repo)), [
                ("UserPromptSubmit", None, SHORTHAND), ("SessionStart", "compact", DIGEST),
                ("SessionStart", "startup|resume|clear|fork", DIGEST)], repo)
            self.assertEqual(git("status", "--short", cwd=repo), "")

    def test_the_text_is_what_forges_own_tracked_settings_say(self) -> None:  # AC1
        """A hook whose text differs between two settings files runs twice."""
        self.run_sync()
        tracked = commands(json.loads((REAL / ".claude/settings.json").read_text()))
        written = commands(self.got(self.one))
        self.assertEqual(len(written), 3)
        for event, _matcher, command in written:
            self.assertIn((event, command), [(e, c) for e, _m, c in tracked])

    def test_each_handler_is_whole(self) -> None:  # AC1
        self.run_sync()
        self.assertEqual(self.got(self.one)["hooks"], {
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": SHORTHAND, "timeout": 25}]}],
            "SessionStart": [
                {"matcher": matcher, "hooks": [{"type": "command", "command": DIGEST, "timeout": 10}]}
                for matcher in ("compact", "startup|resume|clear|fork")]})

    def test_project_writes_that_repo_only(self) -> None:
        code, text = self.run_sync("--project", str(self.two))
        self.assertEqual(code, 0, text)
        self.assertTrue((self.two / S.SETTINGS).exists())
        self.assertFalse((self.one / S.SETTINGS).exists())
        code, text = self.run_sync("--project", str(self.home))
        self.assertEqual(code, 1)
        self.assertIn("is not a registered checkout", text)

    def test_a_second_run_leaves_the_file_alone(self) -> None:  # AC2
        path = self.put(self.one, SAVED)
        self.run_sync()
        os.utime(path, ns=(1, 1))
        before = path.read_bytes()
        code, text = self.run_sync()
        self.assertEqual((code, path.read_bytes(), path.stat().st_mtime_ns), (0, before, 1), text)
        self.assertIn("unchanged", text)


class WhatIsKept(Base):
    def test_permissions_and_other_peoples_hooks_survive(self) -> None:  # AC4
        others = [
            {"hooks": [{"type": "command", "command": "./mine.sh"}]},
            {"matcher": "", "hooks": [{"type": "command",
                                       "command": 'python3 "${HOME}/one/tools/hooks/own_hook.py"'}]},
            {"hooks": [{"type": "command",
                        "command": 'python3 "${HOME}/harmonic-forge/tools/hooks/deny_bare_cd.py"'}]},
            {"hooks": [{"type": "command", "command": DIGEST + " && ./mine.sh"}]},
            {"hooks": [{"type": "command", "command": "./mine.sh && " + DIGEST}]},
            {"hooks": [{"type": "command", "command": DIGEST.replace('"', '"./wrap.py" "', 1)}]},
            {"hooks": []}]
        path = self.put(self.one, {**SAVED, "hooks": {"SessionStart": others, "Stop": []}})
        path.chmod(0o600)
        self.assertEqual(self.run_sync()[0], 0)
        got = self.got(self.one)
        self.assertEqual({k: got[k] for k in SAVED}, SAVED)
        self.assertEqual(got["hooks"]["SessionStart"][:-2], others)
        self.assertEqual(got["hooks"]["Stop"], [])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_a_line_under_an_old_root_or_form_is_replaced(self) -> None:
        old = {"type": "command", "command": DIGEST.replace("${HOME}/harmonic-forge", "/old/root")}
        guarded = {"type": "command", "command":
                   'f="/old/tools/hooks/role_digest.py"; [ -f "$f" ] && python3 "$f" || true'}
        mine = {"type": "command", "command": "./mine.sh"}
        self.put(self.one, {"hooks": {"SessionStart": [{"hooks": [old]}, {"hooks": [mine, guarded]}],
                                      "SessionEnd": [{"hooks": [old]}]}})
        self.run_sync()
        got = self.got(self.one)["hooks"]
        self.assertEqual(got["SessionStart"][0], {"hooks": [mine]})
        self.assertEqual([c for e, _m, c in commands({"hooks": got}) if "role_digest" in c], [DIGEST] * 2)
        self.assertNotIn("SessionEnd", got)

    def test_a_permission_saved_while_the_sync_runs_survives(self) -> None:  # AC4
        self.put(self.one, SAVED)
        late = {"permissions": {"allow": ["Bash(late:*)"]}}
        real, left = S._write_temp, [1]

        def save_late(temp, data, mode):
            real(temp, data, mode)
            if left:
                left.pop()
                self.put(self.one, late)
        with mock.patch.object(S, "_write_temp", save_late):
            code, text = self.run_sync("--project", str(self.one))
        self.assertEqual(code, 0, text)
        self.assertEqual(self.got(self.one)["permissions"], late["permissions"])
        self.assertEqual(len(commands(self.got(self.one))), 3)

    def test_a_file_that_never_stops_changing_is_skipped_as_it_is(self) -> None:
        real, count = S._write_temp, iter(range(99))

        def save_each_time(temp, data, mode):
            real(temp, data, mode)
            self.put(self.one, {"n": next(count)})
        with mock.patch.object(S, "_write_temp", save_each_time):
            code, text = self.run_sync("--project", str(self.one))
        self.assertEqual((code, self.got(self.one)), (1, {"n": S.MERGE_TRIES - 1}), text)
        self.assertFalse((self.one / ".git" / S.TEMP_NAME).exists())


class WhatIsRefused(Base):
    def assert_skipped(self, reason: str) -> None:
        """`one` is named with `reason`, and `two` is still written."""
        code, text = self.run_sync()
        self.assertEqual(code, 1, text)
        self.assertRegex(text, re.escape(f"{self.one / S.SETTINGS}: skipped, ") + reason)
        self.assertEqual(len(commands(self.got(self.two))), 3)

    def assert_nothing_written(self, code: int, reason: str) -> None:
        got, text = self.run_sync()
        self.assertEqual(got, code, text)
        self.assertIn(reason, text)
        for repo in (self.forge, self.one, self.two):
            self.assertFalse((repo / S.SETTINGS).exists(), repo)

    def test_an_invalid_manifest_writes_nothing_anywhere(self) -> None:  # AC3
        core, operator = S.pieces.MANIFESTS
        bad = self.home / operator.name
        for text in ("schema = ", 'schema = 1\nside = "operator"\npiece = []\nextra = 1\n'):
            bad.write_text(text)
            with mock.patch.object(S.pieces, "MANIFESTS", (core, bad)):
                self.assert_nothing_written(2, operator.name)

    def test_a_hook_the_forge_root_lacks_writes_nothing(self) -> None:
        (self.forge / "tools/hooks/role_digest.py").unlink()
        self.assert_nothing_written(2, "role_digest.py")

    def test_a_hook_no_manifest_declares_writes_nothing(self) -> None:
        with mock.patch.object(S, "SYNCED", (*S.SYNCED, "nope")):
            self.assert_nothing_written(2, "no manifest declares nope")

    def test_a_worktree_dir_that_names_no_folder_stops_only_its_repo(self) -> None:
        row = f'path = "{self.one}"\n'
        self.registry.write_text(self.registry.read_text().replace(
            row, row + 'worktree_dir = "~no-such-user/w"\n'))
        code, text = self.run_sync()
        self.assertEqual(code, 1, text)
        self.assertIn("one: skipped", text)
        self.assertEqual(len(commands(self.got(self.two))), 3)

    def test_a_broken_registry_writes_nothing(self) -> None:
        self.registry.write_text("[[project]]\nname = 1\n")
        self.assert_nothing_written(2, "nothing written")

    def test_another_checkout_of_forge_is_refused(self) -> None:  # AC5
        feature = self.home / "work/feature"
        git("worktree", "add", "-q", "--detach", str(feature), cwd=self.forge)
        with mock.patch.object(S, "FORGE_ROOT", feature):
            git("tag", "v1", cwd=self.forge)  # at a tag, so only the root check refuses
            self.assert_nothing_written(3, "is not the forge root that projects.toml registers")

    def test_a_branch_is_refused_and_a_tag_is_not(self) -> None:  # AC5
        git("checkout", "-q", "-b", "feature", cwd=self.forge)
        self.assert_nothing_written(3, "not on main or at a tag")
        git("tag", "v1", cwd=self.forge)
        self.assertEqual(self.run_sync()[0], 0)

    def test_a_branch_past_a_tag_is_refused(self) -> None:  # AC5
        git("tag", "v1", cwd=self.forge)
        git("checkout", "-q", "-b", "feature", cwd=self.forge)
        git("commit", "-q", "--allow-empty", "-m", "y", cwd=self.forge)
        self.assert_nothing_written(3, "not on main or at a tag")

    def test_a_failing_git_is_not_read_as_another_branch(self) -> None:
        """Exit 3 is silent at a merge, so it must mean a real answer."""
        real = S._git_lines
        for question in ("rev-parse", "tag"):
            with mock.patch.object(S, "_git_lines", lambda *a, q=question: None if q in a else real(*a)):
                self.assert_nothing_written(2, "git cannot say")

    def test_an_unregistered_forge_is_refused(self) -> None:
        self.register(None)
        self.assert_nothing_written(3, "is not the forge root that projects.toml registers")

    def test_a_file_git_does_not_ignore_is_skipped(self) -> None:  # AC6
        (self.one / ".gitignore").unlink()
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "XDG_CONFIG_HOME": str(self.home)}):
            self.assert_skipped("git does not ignore it")
        self.assertFalse((self.one / S.SETTINGS).exists())

    def test_a_tracked_file_is_skipped(self) -> None:  # AC6
        self.put(self.one, SAVED)
        git("add", "-f", S.SETTINGS, cwd=self.one)
        self.assert_skipped("git tracks it")
        with mock.patch.dict(os.environ, {"GIT_INDEX_FILE": str(self.two / ".git/index")}):
            self.assert_skipped("git tracks it")
        self.assertEqual(self.got(self.one), SAVED)

    def test_a_claude_folder_that_is_its_own_repo_is_skipped(self) -> None:  # AC6
        self.put(self.one, SAVED)
        git("init", "-q", cwd=self.one / ".claude")
        self.commit(self.one / ".claude")
        self.assert_skipped("the file is not in a git checkout of this folder")
        self.assertEqual(self.got(self.one), SAVED)

    def test_a_folder_that_cannot_be_entered_stops_only_itself(self) -> None:
        self.put(self.one, SAVED)
        inner = self.home / "shut/one"
        inner.parent.mkdir()
        self.one.rename(inner)
        self.one = inner
        self.register("~/harmonic-forge")
        for shut in (inner / S.SETTINGS, inner, inner.parent):
            mode = shut.stat().st_mode
            shut.chmod(0)
            try:
                self.assert_skipped("")
                with mock.patch.object(Path, "exists", os.path.exists):  # as in Python 3.14
                    self.assert_skipped("")
            finally:
                shut.chmod(mode)
        self.assertEqual(self.got(self.one), SAVED)

    def test_a_file_of_an_unusable_shape_is_skipped_as_it_is(self) -> None:
        for text, reason in (("{", "cannot read it as JSON"), ("[]", "it is not a JSON object"),
                             ('{"hooks": []}', "`hooks` is not an object"),
                             ('{"hooks": {"Stop": {}}}', "`hooks.Stop` is not a list"),
                             ('{"a": 1, "a": 2}', "Python cannot write it back"),
                             ('{"a": 1e999}', "Python cannot write it back"),
                             ('{"a": 0.12345678901234567890}', "Python cannot write it back"),
                             ('{"a": ' + "[" * 600 + "]" * 600 + "}", "")):
            path = self.put(self.one, text)
            self.assert_skipped(re.escape(reason))
            self.assertEqual(path.read_text(), text)

    def test_a_linked_file_or_folder_is_skipped(self) -> None:
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "settings.local.json").write_text("{}")
        (self.one / ".claude").symlink_to(elsewhere)
        self.assert_skipped("`.claude` is not a real folder")
        (self.one / ".claude").unlink()
        (self.one / ".claude").mkdir()
        (self.one / S.SETTINGS).symlink_to(elsewhere / "settings.local.json")
        self.assert_skipped("it is not a regular file")
        self.assertEqual((elsewhere / "settings.local.json").read_text(), "{}")

    def test_a_folder_that_is_not_a_checkout_is_skipped(self) -> None:
        """Alone, and inside another repo that ignores the file."""
        folder = self.home / "work/two-lane3"
        folder.mkdir()
        for _ in range(2):
            code, text = self.run_sync()
            self.assertEqual(code, 1)
            self.assertRegex(text, "two-lane3/.*skipped, the file is not in a git checkout of this folder")
            self.assertEqual(len(commands(self.got(self.two))), 3)
            self.assertFalse((folder / S.SETTINGS).exists())
            git("init", "-q", cwd=self.home / "work")
            (self.home / "work/.gitignore").write_text(".claude/\n")


class Interrupted(Base):
    def child(self, before: str) -> subprocess.CompletedProcess:
        """The sync in its own process, with `before` run first."""
        code = (f"import os, sys; from pathlib import Path; sys.path.insert(0, {str(HERE)!r}); "
                f"import sync_pieces as S; S.FORGE_ROOT = Path({str(self.forge)!r}); {before}; "
                f"sys.exit(S.main(['--project', {str(self.one)!r}]))")
        return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)

    def test_a_killed_run_leaves_nothing_in_git_status(self) -> None:
        self.put(self.one, SAVED)
        done = self.child("S.os.replace = lambda *_: os._exit(9)")
        self.assertEqual(done.returncode, 9, done.stderr)
        self.assertEqual(git("status", "--short", cwd=self.one), "")
        self.assertEqual(self.got(self.one), SAVED)
        self.assertEqual(self.run_sync()[0], 0)  # the leftover does not stop the next run
        self.assertFalse((self.one / ".git" / S.TEMP_NAME).exists())

    def test_a_held_lock_ends_the_run(self) -> None:
        """Held as shared, so a sync that asked for a shared lock would get it."""
        state = self.home / ".claude/state"
        state.mkdir(parents=True)
        with open(state / "forge-sync.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_SH)
            done = self.child("S.LOCK_WAIT_S = 0.2")
        self.assertEqual(done.returncode, 1)
        self.assertIn("another sync is running", done.stderr)
        self.assertFalse((self.one / S.SETTINGS).exists())
        self.assertEqual(S.LOCK_WAIT_S, 5.0)  # under the belt's 15 s limit for a pull

    def test_the_lock_is_held_while_files_are_written(self) -> None:
        real, seen = S.sync_checkout, []

        def look(*args):
            with open(self.home / ".claude/state/forge-sync.lock") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except OSError:
                    seen.append("held")
            return real(*args)
        with mock.patch.object(S, "sync_checkout", look):
            self.assertEqual(self.run_sync()[0], 0)
        self.assertEqual(seen, ["held"] * 3)

    def test_a_sync_that_waited_reads_what_is_current(self) -> None:
        """What it read before the wait could be older than what another sync wrote."""
        def lock_after(change):
            @contextlib.contextmanager
            def lock():
                change()
                yield True
            return mock.patch.object(S, "_lock", lock)
        rows = self.registry.read_text()
        with lock_after(lambda: self.registry.write_text(rows.replace(str(self.two), "~/moved"))):
            self.assertEqual(self.run_sync()[0], 0)
        self.assertTrue((self.one / S.SETTINGS).exists())
        self.assertFalse((self.two / S.SETTINGS).exists())
        (self.one / S.SETTINGS).unlink()
        with lock_after((self.forge / "tools/hooks/role_digest.py").unlink):
            self.assertEqual(self.run_sync()[0], 2)
        with lock_after(lambda: git("checkout", "-q", "-b", "feature", cwd=self.forge)):
            self.assertEqual(self.run_sync()[0], 3)
        self.assertFalse((self.one / S.SETTINGS).exists())

    def test_a_lock_freed_during_the_wait_is_taken(self) -> None:
        state = self.home / ".claude/state"
        state.mkdir(parents=True)
        with open(state / "forge-sync.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with mock.patch.object(S.time, "sleep", lambda _s: fcntl.flock(held, fcntl.LOCK_UN)):
                code, text = self.run_sync()
        self.assertEqual(code, 0, text)


class PostMerge(Base):
    def test_the_merge_hook_speaks_only_on_a_failure(self) -> None:
        """Silent on 0 and 3, one line on anything else, and never a failing merge."""
        script = self.forge / "tools/onboard/sync_pieces.py"
        script.parent.mkdir()
        for code, lines in ((0, 0), (3, 0), (1, 1), (2, 1)):
            script.write_text(f"import sys; print('noise'); print('noise', file=sys.stderr); sys.exit({code} if '--all' in sys.argv else 9)")
            done = subprocess.run([str(REAL / ".githooks/post-merge")], cwd=self.forge,
                                  capture_output=True, text=True, timeout=20)
            self.assertEqual((done.returncode, done.stdout), (0, ""))
            self.assertEqual(done.stderr.count("[sync_pieces]"), lines, (code, done.stderr))
            self.assertNotIn("noise", done.stderr)

    def test_a_sync_that_hangs_ends_inside_the_belts_limit(self) -> None:
        """The belt gives its whole fast-forward 15 s. `timeout` is a stand-in that
        takes a limit of 1 to 10 s only (0 means none), then keeps to a shorter one."""
        script = self.forge / "tools/onboard/sync_pieces.py"
        script.parent.mkdir()
        script.write_text("import time; time.sleep(15)")
        real = shutil.which("timeout")
        stub = self.home / "bin/timeout"
        stub.parent.mkdir()
        stub.write_text(f'#!/bin/sh\ncase "$1" in [1-9]|10) ;; *) exit 0;; esac\nshift\nexec {real} 0.5 "$@"\n')
        stub.chmod(0o755)
        done = subprocess.run([str(REAL / ".githooks/post-merge")], cwd=self.forge, timeout=10,
                              env={**os.environ, "PATH": f"{stub.parent}:{os.environ['PATH']}"},
                              capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stderr.count("[sync_pieces]")), (0, 1), done.stderr)

    def test_a_consuming_repo_never_runs_the_sync(self) -> None:
        script = self.forge / "tools/onboard/sync_pieces.py"
        script.parent.mkdir()
        script.write_text("open('ran', 'w')")
        subprocess.run([str(REAL / ".githooks/post-merge")], cwd=self.one, check=True,
                       env={**os.environ, "HARMONIC_FORGE_ROOT": str(self.forge)},
                       capture_output=True, timeout=20)
        self.assertFalse((self.one / "ran").exists())


if __name__ == "__main__":
    unittest.main()
