#!/usr/bin/env python3
"""The missing-pieces notice (harmonic-forge#2220), against throwaway repos, a throwaway
registry and a throwaway HOME."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
FORGE = HERE.parents[1]
for _folder in (HERE, FORGE / "tools" / "onboard", FORGE / "tools" / "lane"):
    sys.path.insert(0, str(_folder))

import hookset_root
import pieces_notice as N
import sync_pieces as S
import test_sync_pieces as base

ENTRY = HERE / "user_pieces_notice.json"
MINE = {"hooks": [{"type": "command", "command": "echo mine"}]}


class Base(base.Base):
    """`one`, `two` and the forge root are registered, healthy, and have GitHub origins."""

    def setUp(self) -> None:
        super().setUp()
        rows = (("forge", "F", self.forge), ("one", "A", self.one), ("two", "B", self.two))
        self.registry.write_text("".join(
            f'[[project]]\nname = "{n}"\nprefix = "{p}"\nrepo = "o/{n}"\naccount = "o"\npath = "{path}"\n'
            for n, p, path in rows))
        for name, _prefix, path in rows:
            base.git("remote", "add", "origin", f"https://github.com/o/{name}.git", cwd=path)
        self.lane2 = self.home / "work/one-lane2"
        base.git("worktree", "add", "-q", "--detach", str(self.lane2), cwd=self.one)
        code, text = self.run_sync()
        self.assertEqual(code, 0, text)

    def start(self, cwd: Path | None, source: str = "startup", **env: str) -> tuple[str, str]:
        """(stdout, stderr) of one session start; the exit code is always 0."""
        payload = {"source": source, **({"cwd": str(cwd)} if cwd else {})}
        kept = {k: v for k, v in os.environ.items() if k not in ("LANE", "LANE_AGENT")}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {**kept, **env}, clear=True), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(N.main(), 0)
        return out.getvalue(), err.getvalue()

    def line(self, cwd: Path, **env: str) -> str:
        out, err = self.start(cwd, **env)
        self.assertEqual(err, "")
        said = json.loads(out)
        self.assertEqual(said["systemMessage"], said["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(said["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertNotIn("\n", said["systemMessage"])
        return said["systemMessage"]

    def quiet(self, cwd: Path, source: str = "startup", **env: str) -> None:
        self.assertEqual(self.start(cwd, source, **env), ("", ""))

    def clone(self, name: str, origin: str | None) -> Path:
        repo = self.make_repo(name)
        if origin:
            base.git("remote", "add", "origin", origin, cwd=repo)
        return repo

    def sync(self, repo: Path) -> str:
        return f"run: python3 {self.forge}/tools/onboard/sync_pieces.py --project {repo}"


class LostLines(Base):
    def test_a_registered_repo_without_its_lines_names_the_sync(self) -> None:  # AC1
        command = self.sync(self.one)
        self.put(self.one, base.SAVED)
        self.assertTrue(self.line(self.one).endswith(command))
        (self.one / S.SETTINGS).unlink()
        self.assertTrue(self.line(self.one).endswith(command))
        self.assertTrue(self.line(self.one, LANE="1").endswith(command))
        self.assertTrue(self.line(self.one, LANE_AGENT="claude").endswith(command))
        self.assertNotEqual(self.start(self.one, "clear")[0], "")
        self.quiet(self.two)

    def test_the_script_itself_speaks(self) -> None:
        """Run as the settings entry runs it, with only the paths it finds itself."""
        self.put(self.one, base.SAVED)
        env = {k: v for k, v in os.environ.items() if k not in ("LANE", "LANE_AGENT", "PYTHONPATH")}
        ran = subprocess.run([sys.executable, str(HERE / "pieces_notice.py")], env=env, text=True, timeout=60,
                             input=json.dumps({"source": "startup", "cwd": str(self.one)}), capture_output=True)
        self.assertEqual((ran.returncode, ran.stderr), (0, ""))
        self.assertIn(f"missing or out of date in {self.one}", json.loads(ran.stdout)["systemMessage"])

    def test_a_file_the_sync_skips_is_not_promised_a_fix(self) -> None:
        self.put(self.one, '{"model": "a", "model": "b"}')
        self.assertIn("or see why the sync skips this file", self.line(self.one))
        self.assertEqual(self.run_sync("--project", str(self.one))[0], 1)

    def test_one_lost_event_is_enough(self) -> None:
        settings = self.got(self.one)
        del settings["hooks"]["UserPromptSubmit"]
        self.put(self.one, settings)
        self.assertIn("missing or out of date", self.line(self.one))

    def test_a_changed_block_is_out_of_date(self) -> None:
        settings = self.got(self.one)
        settings["hooks"]["UserPromptSubmit"][0]["hooks"][0]["timeout"] = 999
        self.put(self.one, settings)
        self.assertIn("missing or out of date", self.line(self.one))

    def test_one_lost_permission_rule_is_enough(self) -> None:
        for field in ("ask", "deny"):
            with self.subTest(field=field):
                settings = self.got(self.one)
                settings["permissions"][field].pop()
                self.put(self.one, settings)
                self.assertIn("missing or out of date", self.line(self.one))
                self.assertEqual(self.run_sync()[0], 0)
                self.quiet(self.one)

    def test_an_opted_out_hook_is_not_missed(self) -> None:
        self.add_to_one('repo = "o/one"\naccount = "o"\n[project.opt_out]\nmypy_cwd_trap = "no Python here"\n')
        self.assertIn("missing or out of date", self.line(self.one))  # until the next sync
        self.assertEqual(self.run_sync()[0], 0)
        self.quiet(self.one)

    def test_a_lane_worktree_is_judged_by_its_own_file(self) -> None:
        (self.lane2 / S.SETTINGS).unlink()
        said = self.line(self.lane2)
        self.assertIn(f"in {self.lane2}.", said)
        self.assertTrue(said.endswith(f"--project {self.one}"))
        self.quiet(self.one)

    def test_a_clone_at_a_lane_path_is_judged_by_its_own_file(self) -> None:
        """The sync keeps such a clone, so it is not told to register."""
        base.git("worktree", "remove", "--force", str(self.lane2), cwd=self.one)
        clone = self.clone("work/one-lane2", "https://github.com/o/one.git")
        self.assertEqual(self.run_sync("--project", str(self.one))[0], 0)
        self.quiet(clone)
        (clone / S.SETTINGS).unlink()
        said = self.line(clone)
        self.assertIn(f"missing or out of date in {clone}.", said)
        self.assertTrue(said.endswith(self.sync(self.one)))

    def test_a_linked_settings_file_is_read(self) -> None:
        real = self.home / "dot.json"
        real.write_text('{"model": "x"}', encoding="utf-8")
        (self.one / S.SETTINGS).unlink()
        (self.one / S.SETTINGS).symlink_to(real)
        self.assertIn("missing or out of date", self.line(self.one))

    def test_a_lane_folder_that_cannot_be_named_does_not_silence_the_main_checkout(self) -> None:
        row = f'path = "{self.one}"\n'
        self.registry.write_text(self.registry.read_text().replace(row, row + 'worktree_dir = "~no-such-user/w"\n'))
        (self.one / S.SETTINGS).unlink()
        self.assertIn(f"missing or out of date in {self.one}.", self.line(self.one))


class UnregisteredClone(Base):
    def test_a_second_clone_names_the_registered_checkout(self) -> None:  # AC2
        clone = self.clone("work/again", "git@github.com:O/One.git")
        said = self.line(clone)
        self.assertIn(f"{clone} is a clone of o/one that is not registered", said)
        self.assertIn(f"Work in the registered checkout, {self.one}, or register this one", said)
        self.assertTrue(said.endswith(self.sync(clone)))

    def test_a_path_with_a_space_is_quoted(self) -> None:
        clone = self.clone("work/one more", "https://github.com/o/one.git")
        self.assertTrue(self.line(clone).endswith(f"--project '{clone}'"))
        self.registry.write_text(self.registry.read_text().replace(f'path = "{self.one}"', f'path = "{clone}"'))
        said = self.line(clone)
        self.assertIn("missing or out of date", said)
        self.assertTrue(said.endswith(f"--project '{clone}'"))

    def test_without_a_registered_folder_it_names_only_the_registration(self) -> None:  # AC2
        clone = self.clone("work/again", "https://github.com/o/one.git")
        shutil.rmtree(self.one)
        gone = self.line(clone)
        self.registry.write_text(self.registry.read_text().replace(f'path = "{self.one}"\n', ""))
        for said in (gone, self.line(clone)):
            self.assertNotIn("Work in", said)
            self.assertIn(f". Register this one: set `path` for one in projects.toml to {clone}", said)
            self.assertTrue(said.endswith(self.sync(clone)))

    def test_it_does_not_say_what_is_loaded(self) -> None:
        """A checkout that was registered before still holds forge's lines."""
        clone = self.clone("work/again", "https://github.com/o/one.git")
        self.registry.write_text(self.registry.read_text().replace(f'path = "{self.one}"', f'path = "{clone}"'))
        self.assertEqual(self.line(self.one), (
            f"Forge: {self.one} is a clone of o/one that is not registered, so forge's sync does not keep "
            f"its hook lines here. Work in the registered checkout, {clone}, or register this one: set `path` "
            f"for one in projects.toml to {self.one}, then {self.sync(self.one)}"))

    def test_a_second_clone_of_forge_is_not_told_to_sync(self) -> None:  # AC2
        said = self.line(self.clone("work/forge-again", "https://github.com/o/forge"))
        self.assertTrue(said.endswith(f"Work in the registered checkout, {self.forge}."))
        self.assertNotIn("sync_pieces.py", said)


class Quiet(Base):
    def test_a_healthy_repo_says_nothing(self) -> None:  # AC3
        inside = self.one / "a/b"
        inside.mkdir(parents=True)
        issue = self.home / "work/.worktrees/one-7-impl"
        base.git("worktree", "add", "-q", "--detach", str(issue), cwd=self.one)
        for folder in (self.one, inside, self.lane2, issue, self.forge):
            with self.subTest(folder=folder):
                self.quiet(folder)

    def test_a_users_own_hook_after_forges_is_healthy(self) -> None:  # AC3
        for event in ("UserPromptSubmit", "SessionStart"):
            with self.subTest(event=event):
                settings = self.got(self.one)
                settings["hooks"][event].append(MINE)
                self.put(self.one, settings)
                self.quiet(self.one)

    def test_a_timeout_written_as_a_float_is_healthy(self) -> None:  # AC3
        settings = self.got(self.one)
        handler = settings["hooks"]["UserPromptSubmit"][0]["hooks"][0]
        handler["timeout"] = float(handler["timeout"])
        self.put(self.one, settings)
        self.quiet(self.one)

    def test_a_launched_lane_says_nothing(self) -> None:  # AC3
        (self.one / S.SETTINGS).unlink()
        self.quiet(self.one, LANE="1", LANE_AGENT="claude")

    def test_other_starts_say_nothing(self) -> None:
        (self.one / S.SETTINGS).unlink()
        for source in ("resume", "fork", "compact"):
            with self.subTest(source=source):
                self.quiet(self.one, source)

    def test_a_folder_that_is_not_forges_says_nothing(self) -> None:  # AC3
        plain = self.home / "plain"
        plain.mkdir()
        self.quiet(plain)
        for name, origin in (("none", None), ("local", str(self.one)),
                             ("other", "https://github.com/else/where.git")):
            with self.subTest(name=name):
                self.quiet(self.clone(f"work/{name}", origin))


class NoSync(Base):
    def test_a_machine_whose_sync_writes_nothing_is_told(self) -> None:
        self.declare(None)
        for cwd in (self.one, self.lane2):
            with self.subTest(cwd=cwd):
                said = self.line(cwd)
                self.assertIn(f"Forge cannot keep its hook lines and permission rules up to date in {cwd}", said)
                self.assertIn("lane_hook_overlay", said)


class NeverBlocks(Base):
    """AC4: exit 0, an empty stdout and one line on stderr."""

    def assert_only_stderr(self, cwd: Path | None) -> None:
        out, err = self.start(cwd)
        self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1, err)

    def test_settings_that_are_not_json(self) -> None:
        self.put(self.one, "{not json")
        self.assert_only_stderr(self.one)

    def test_settings_whose_hooks_are_not_an_object(self) -> None:
        self.put(self.one, {"hooks": []})
        self.assert_only_stderr(self.one)

    def test_a_registry_that_does_not_parse(self) -> None:
        self.registry.write_text("[[project")
        self.assert_only_stderr(self.one)

    def test_a_git_that_fails(self) -> None:
        with mock.patch("manifest_git._layout", return_value=None):
            self.assert_only_stderr(self.one)

    def test_a_payload_without_a_folder(self) -> None:
        self.assert_only_stderr(None)

    def test_no_payload(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO("")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(N.main(), 0)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(len(err.getvalue().splitlines()), 1)


class TheEntry(unittest.TestCase):
    def test_it_is_one_guarded_session_start_block_naming_only_this_script(self) -> None:
        hooks = json.loads(ENTRY.read_text(encoding="utf-8"))["hooks"]
        command = hookset_root.GUARDED_COMMAND.replace("{script}", "tools/hooks/pieces_notice.py")
        self.assertEqual(hooks, {"SessionStart": [{"matcher": "startup|clear", "hooks": [
            {"type": "command", "command": command, "timeout": 10}]}]})
        hookset_root.render_checked({"hooks": hooks}, FORGE)


if __name__ == "__main__":
    unittest.main()
