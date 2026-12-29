#!/usr/bin/env python3
"""The README install test: one real run on this host, and each fault it must catch (harmonic-forge#1534)."""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import adopter_test as at  # noqa: E402

ROOT = HERE.parents[1]
DENIER = "block_lane2_status_claims.py"
README = """# Forge

## Quickstart

```bash
git clone https://github.com/example/platform.git ~/platform
cd /path/to/your-project
echo --prefix PREFIX
```

**Onboarding a repo for Lane 3.** Later.
"""
DENY = 'echo \'{"hookSpecificOutput": {"permissionDecision": "deny"}}\''
ON_PUSH = 'grep -q "git push" && '


def hook(command: str) -> dict:
    return {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": command}]}]}}


class RealInstall(unittest.TestCase):
    """This checkout's own README, as its working tree has it."""

    @classmethod
    def setUpClass(cls) -> None:
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.caller, machine = Path(folder.name) / "caller", Path(folder.name) / "machine"
        cls.caller.mkdir()
        machine.mkdir()
        # A caller with a home, a lane and a login: none of them may reach the install.
        with mock.patch.dict(os.environ, {"HOME": str(cls.caller), "LANE": "2", "GH_TOKEN": "not-a-token"}):
            cls.scratch, cls.settings = at.adopt(ROOT, machine)

    def test_a_set_without_the_lane_2_push_guard_fails(self) -> None:
        settings, dropped = copy.deepcopy(self.settings), 0
        for group in settings["hooks"]["PreToolUse"]:
            kept = [row for row in group["hooks"] if DENIER not in row["command"]]
            dropped += len(group["hooks"]) - len(kept)
            group["hooks"] = kept
        self.assertEqual(dropped, 1)
        with self.assertRaisesRegex(at.Failed, "no hook denies"):
            at.judge_hooks(self.scratch, settings)

    def test_the_install_is_in_the_scratch_home_only(self) -> None:
        self.assertTrue((self.scratch.home / ".local" / "bin" / "lane2").is_symlink())
        self.assertTrue(self.scratch.forge.is_dir())
        self.assertEqual(list(self.caller.rglob("*")), [])

    def test_nothing_of_the_callers_but_path(self) -> None:
        self.assertEqual(set(self.scratch.env), {"HOME", "LANG", "PATH", "GIT_ALLOW_PROTOCOL", "GIT_CONFIG_NOSYSTEM",
                                                 "DBUS_SESSION_BUS_ADDRESS"})
        # An address nothing listens on: with none, gh finds the caller's keyring by user id.
        bus = self.scratch.env["DBUS_SESSION_BUS_ADDRESS"].removeprefix("unix:path=")
        self.assertTrue(Path(bus).is_relative_to(self.scratch.folder))
        self.assertFalse(Path(bus).exists())

    def test_no_child_process_gets_the_callers_environment(self) -> None:
        unset = '[ -z "${GH_TOKEN+x}" ]'
        with mock.patch.dict(os.environ, {"GH_TOKEN": "not-a-token"}):
            at.install(self.scratch, unset + "\n")
            self.assertEqual(at.denials(self.scratch, hook(unset), "2", at.PUSH), [])
            self.assertEqual(self.scratch.run(["bash", "-c", unset]).returncode, 0)


class Faults(unittest.TestCase):
    """A small platform repo, so that each fault costs no real install."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()
        self.source = self.tmp / "source"
        self.source.mkdir()
        self.readme(README)
        # No background maintenance: its lock file comes and goes while a test compares the folder.
        for args in (("init", "-q", "-b", "main"), ("config", "gc.auto", "0"), ("config", "maintenance.auto", "false"),
                     ("add", "."),
                     ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "seed")):
            subprocess.run(["git", *args], cwd=self.source, check=True, capture_output=True)

    def readme(self, text: str) -> None:
        (self.source / "README.md").write_text(text, encoding="utf-8")

    def scratch(self) -> at.Scratch:
        folder = self.tmp / "scratch"
        folder.mkdir()
        return at.Scratch(self.source, folder)

    def test_a_wrong_command_fails_wherever_it_is(self) -> None:
        scratch = self.scratch()
        at.install(scratch, scratch.steps)
        for block in ("true\nfalse\n", "false\ntrue\n"):
            with self.subTest(block), self.assertRaisesRegex(at.Failed, "stopped with exit 1"):
                at.install(scratch, block)

    def platform(self, *warned: str, hooks: dict) -> None:
        """Give the small platform a doctor and a hook builder, each with one fixed answer."""
        report = {"errors": [], "warnings": [{"check": name} for name in warned]}
        for name, answer in (("onboard/doctor.py", report), ("lane/lane_hookset.py", hooks)):
            path = self.source / "tools" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"print({json.dumps(answer)!r})\n", encoding="utf-8")

    def test_the_exit_status_is_the_verdict(self) -> None:
        """The CI jobs read nothing else, so each fault goes through the script itself."""
        good = hook(f'if [ "$LANE" = 2 ]; then {ON_PUSH}{DENY} || true; fi')
        for name, warned, hooks, readme, inhibitor, status, says in (
                ("a good platform", ("gh_login",), good, README, "works", 0, "adopter-test: passed"),
                ("a broken step", ("gh_login",), good, README.replace("cd /path", "false\ncd /path"), "works", 1,
                 "stopped with exit 1"),
                ("doctor", (), good, README, "works", 1, "not logged in"),
                ("the inhibitor", ("gh_login",), good, README, "missing", 1, "here it is missing"),
                ("the hooks", ("gh_login",), hook("true"), README, "works", 1, "no hook denies")):
            with self.subTest(name):
                self.readme(readme)
                self.platform(*warned, hooks=hooks)
                done = subprocess.run([sys.executable, "-B", str(HERE / "adopter_test.py"), "--source",
                                       str(self.source), "--inhibitor", inhibitor],
                                      capture_output=True, text=True, timeout=120)
                self.assertEqual(done.returncode, status, done.stderr)
                self.assertIn(says, done.stdout + done.stderr)

    def test_the_commands_come_from_the_working_tree(self) -> None:
        self.readme(README.replace("echo --prefix", "echo edited --prefix"))
        self.assertIn("echo edited --prefix Z", self.scratch().steps)

    def test_the_source_is_not_written_to(self) -> None:
        self.readme(README + "\nnot committed\n")
        (self.source / "new.txt").write_text("not tracked\n", encoding="utf-8")

        def files() -> dict[str, bytes]:
            return {str(p): p.read_bytes() for p in self.source.rglob("*") if p.is_file()}
        before = files()
        self.scratch()
        self.assertEqual(files(), before)

    def test_each_placeholder_must_be_there_once(self) -> None:
        for text in (README.replace("/path/to/your-project", "/x"), README.replace("PREFIX", "PREFIX --prefix PREFIX")):
            with self.subTest(text), self.assertRaisesRegex(at.Failed, "times, not once"):
                at.fill(at.steps(text), self.tmp)

    def test_a_readme_with_no_quickstart_or_no_block_fails(self) -> None:
        for text in ("# Forge\n", README.replace("```bash", "```text")):
            with self.subTest(text), self.assertRaises(at.Failed):
                at.steps(text)

    def test_no_git_command_can_reach_the_network(self) -> None:
        """An address with no local copy behind it is refused before any connection."""
        scratch = self.scratch()
        for args in (("ls-remote", "https://unlisted.invalid/x.git"), ("archive", "--remote=ssh://unlisted.invalid/x")):
            with self.subTest(args):
                done = scratch.run(["git", *args])
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("not allowed", done.stderr)

    def test_the_apps_address_is_left_as_it_is(self) -> None:
        self.assertEqual(self.scratch().git("remote", "get-url", "origin", cwd=self.tmp / "scratch" / "app").strip(),
                         at.APP_URL)

    def test_the_hook_verdicts(self) -> None:
        scratch = self.scratch()
        at.judge_hooks(scratch, hook(f'if [ "$LANE" = 2 ]; then {ON_PUSH}{DENY} || true; fi'))
        for name, command, why in (
                ("nothing denies", "true", "no hook denies"),
                ("a hook crashes", "exit 3", "exits 3"),
                ("a crash behind || true", "python3 -c 'import no_such_module' || true", "no_such_module"),
                ("a push is denied in every lane", f"{ON_PUSH}{DENY} || true", "Lane 1 is denied"),
                ("Lane 2 is denied everything", f'if [ "$LANE" = 2 ]; then {DENY}; fi', "Lane 2 is denied 'ls'")):
            with self.subTest(name), self.assertRaisesRegex(at.Failed, why):
                at.judge_hooks(scratch, hook(command))

    def test_the_doctor_verdicts(self) -> None:
        def report(*warned: str, errors: tuple = ()) -> dict:
            return {"errors": list(errors), "warnings": [{"check": name} for name in warned]}
        at.judge_doctor(report("gh_login"), "works")
        at.judge_doctor(report("gh_login", "inhibitor"), "missing")
        for given, inhibitor in ((report("gh_login", errors=({"check": "x"},)), None), (report(), None),
                                 (report("gh_login", "origin"), None),
                                 (report("gh_login"), "missing"), (report("gh_login", "inhibitor"), "works")):
            with self.subTest(given, inhibitor=inhibitor), self.assertRaises(at.Failed):
                at.judge_doctor(given, inhibitor)


if __name__ == "__main__":
    unittest.main()
