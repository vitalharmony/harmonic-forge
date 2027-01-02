#!/usr/bin/env python3
"""The sync of hooks and permission rules (harmonic-forge#2218, harmonic-forge#2206),
against throwaway repos and a throwaway HOME.

Size analysis: one responsibility, the tests of `sync_pieces.py`. It is better kept together
because every case builds on the same throwaway forge, repos and registry.
"""
from __future__ import annotations

import contextlib
import copy
import dataclasses
import datetime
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

import sync_pieces as S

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


def pieces_of(*sides: str) -> list[dict]:
    return [p for side in sides for p in S.pieces.load(REAL / f"tools/registry/pieces.{side}.toml")["piece"]]


def listed(*sides: str) -> dict[str, list[dict]]:
    """The hooks of the checked-in lists, as a machine with the usual root has them."""
    events: dict[str, list[dict]] = {}
    for side in sides:
        file = "no_lane_hooks.json" if side == "core" else "no_lane_hooks.operator.json"
        text = (REAL / "tools/registry" / file).read_text().replace("@FORGE_ROOT@", "${HOME}/harmonic-forge")
        for event, blocks in json.loads(text)["hooks"].items():
            events.setdefault(event, []).extend(blocks)
    return events


SCRIPT = r"tools/[\w/]+\.py"
RULES = json.loads((REAL / "tools/registry/no_lane_hooks.json").read_text())["permissions"]
ALL = len(commands({"hooks": listed("core", "operator")}))


class Base(unittest.TestCase):
    """HOME links a stub forge root; projects.toml names it and two repos, `one` and `two`."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.forge = self.make_repo("work/forge")
        for name in ("3-lane-protocol.md", "sync_rules.py",
                     *{p["file"] for p in pieces_of("core", "operator") if p["kind"] == "hook"}):
            (self.forge / name).parent.mkdir(parents=True, exist_ok=True)
            (self.forge / name).write_text("")
        self.commit(self.forge)
        (self.home / "harmonic-forge").symlink_to(self.forge)
        self.one, self.two = self.make_repo("work/one"), self.make_repo("work/two")
        self.registry = self.home / "projects.toml"
        self.register("~/harmonic-forge")
        self.declare("operator")
        for patch in (mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_CONFIG_HOME": "",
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

    def declare(self, overlay: str | None, config: str = ".config") -> None:
        """This machine's `lane_hook_overlay`; None leaves it out."""
        path = self.home / config / "harmonic-forge/instance.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'lane_hook_overlay = "{overlay}"\n' if overlay else "")

    def add_to_one(self, text: str) -> None:
        """More of `one`'s entry in the registry."""
        row = f'path = "{self.one}"\n'
        self.register("~/harmonic-forge")
        self.registry.write_text(self.registry.read_text().replace(row, row + text))

    def manifests(self, change) -> contextlib.AbstractContextManager:
        """The shipped manifests after `change(core, operator)`."""
        held = [copy.deepcopy(S.pieces.load(path)) for path in S.pieces.MANIFESTS]
        change(*held)
        by_name = {path.name: data for path, data in zip(S.pieces.MANIFESTS, held)}
        real = S.pieces.load  # the validator reads projects.toml through it too
        return mock.patch.object(S.pieces, "load", lambda path: (
            copy.deepcopy(by_name[path.name]) if path.name in by_name else real(path)))

    def scripts(self, repo: Path) -> set[str]:
        return {Path(s).name for _e, _m, c in commands(self.got(repo)) for s in re.findall(r"[\w/]+\.py", c)}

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
    def test_every_checkout_gets_every_hook_and_rule_of_the_generated_lists(self) -> None:  # AC1
        lane2 = self.home / "work/one-lane2"
        git("worktree", "add", "-q", "--detach", str(lane2), cwd=self.one)
        code, text = self.run_sync()
        self.assertEqual(code, 0, text)
        for repo in (self.one, lane2, self.two, self.forge):
            self.assertEqual(self.got(repo), {"hooks": listed("core", "operator"), "permissions": RULES}, repo)
            self.assertEqual(git("status", "--short", cwd=repo), "")

    def test_the_text_is_what_forges_own_tracked_settings_say(self) -> None:  # AC1
        """A hook whose text differs between two settings files runs twice."""
        self.run_sync()
        written = {(e, c) for e, _m, c in commands(self.got(self.one))}
        both = 0
        for event, _matcher, command in commands(json.loads((REAL / ".claude/settings.json").read_text())):
            scripts = re.findall(SCRIPT, command)
            if any((event, script) in {(e, s) for e, c in written for s in re.findall(SCRIPT, c)}
                   for script in scripts):
                both += 1
                self.assertIn((event, command), written)
        self.assertGreater(both, 20)

    def test_a_hook_added_to_a_manifest_needs_no_other_edit(self) -> None:  # AC1
        file = "tools/hooks/remind_gate_readiness_sweep.py"  # a real script that no manifest declares
        (self.forge / file).write_text("")
        new = {"name": "brand-new", "kind": "hook", "file": file, "level": "standard", "codex": False,
               "wiring": [{"event": "Stop", "order": 999, "guarded": False}]}
        with self.manifests(lambda core, _operator: core["piece"].append(new)):
            code, text = self.run_sync()
        self.assertEqual(code, 0, text)
        for repo in (self.one, self.two, self.forge):
            self.assertIn(f'python3 "${{HOME}}/harmonic-forge/{file}"', [c for _e, _m, c in commands(self.got(repo))])

    def test_the_overlay_decides_the_operator_hooks(self) -> None:  # AC1
        operator = commands({"hooks": listed("operator")})
        learning = [row for row in operator if "gate_feedback_memory_write" in row[2]]
        belt = [row for row in operator if row not in learning]
        self.assertTrue(learning and belt)
        for overlay, want in (("none", []), ("belt", belt), ("learning", learning), ("operator", operator)):
            with self.subTest(overlay=overlay):
                self.declare(overlay)
                self.assertEqual(self.run_sync()[0], 0)
                self.assertCountEqual(commands(self.got(self.one)), commands({"hooks": listed("core")}) + want)

    def test_only_a_protection_refuses_when_it_fails(self) -> None:  # AC2
        self.run_sync()
        protections = {p["file"] for p in pieces_of("core", "operator") if p["level"] == "protection"}
        seen = {True: 0, False: 0}
        for event, blocks in self.got(self.one)["hooks"].items():
            for handler in (h for b in blocks for h in b["hooks"]):
                refuses = event == "PreToolUse" and re.search(SCRIPT, handler["command"])[0] in protections
                seen[refuses] += 1
                self.assertEqual(handler.get("onFailure"), "block" if refuses else None, handler)
        self.assertTrue(all(seen.values()), seen)

    def test_a_lane_gives_back_every_refusal_the_file_leaves_out(self) -> None:
        """Lanes read the file too, and a later source's `onFailure` wins, so a PreToolUse line
        without the key must be in a lane list, which launch settings put last."""
        lanes = {(block.get("matcher"), handler["command"])
                 for name in ("lane_hooks.json", "lane_hooks.operator.json")
                 for block in json.loads((REAL / "tools/lane" / name).read_text())["hooks"]["PreToolUse"]
                 for handler in block["hooks"] if handler.get("onFailure") == "block"}
        for name in ("no_lane_hooks.json", "no_lane_hooks.operator.json"):
            for block in json.loads((REAL / "tools/registry" / name).read_text())["hooks"]["PreToolUse"]:
                for handler in block["hooks"]:
                    if handler.get("onFailure") != "block":
                        with self.subTest(command=handler["command"]):
                            self.assertIn((block.get("matcher"), handler["command"]), lanes)

    def test_project_writes_that_repo_only(self) -> None:
        code, text = self.run_sync("--project", str(self.two))
        self.assertEqual(code, 0, text)
        self.assertTrue((self.two / S.SETTINGS).exists())
        self.assertFalse((self.one / S.SETTINGS).exists())
        code, text = self.run_sync("--project", str(self.home))
        self.assertEqual(code, 4)
        self.assertIn("is in no registered repo", text)

    def clean(self, folder: Path, *checkouts: Path, code: int = 0) -> None:
        """`--project folder` exits `code` and leaves every one of `checkouts` whole."""
        for checkout in checkouts:
            self.put(checkout, {"hooks": {}})
        got, text = self.run_sync("--project", str(folder))
        self.assertEqual(got, code, text)
        for checkout in checkouts:
            self.assertEqual(len(commands(self.got(checkout))), ALL, checkout)

    def separate(self) -> None:
        """`one`, with its git folder somewhere else."""
        git("init", "-q", "--separate-git-dir", str(self.home / "store/one.git"), cwd=self.one)

    def test_project_takes_any_folder_of_the_repo(self) -> None:  # harmonic-forge#2208 AC1
        lane2, feature = self.home / "work/one-lane2", self.home / "elsewhere/feature"
        for path in (lane2, feature):
            git("worktree", "add", "-q", "--detach", str(path), cwd=self.one)
        (feature / "deep").mkdir()
        for folder in (self.one, lane2, feature, feature / "deep"):
            with self.subTest(folder=folder):
                self.clean(folder, self.one, lane2)
        self.assertFalse((self.two / S.SETTINGS).exists())

    def test_project_takes_a_separate_clone_at_a_lane_path(self) -> None:  # harmonic-forge#2208 AC1
        lane2 = self.home / "work/one-lane2"
        git("clone", "-q", str(self.one), str(lane2), cwd=self.home)
        self.clean(lane2, self.one, lane2)

    def test_project_takes_a_repo_whose_git_folder_is_elsewhere(self) -> None:  # harmonic-forge#2208 AC1
        (self.home / "store").mkdir()
        self.separate()
        lane2, feature = self.home / "work/one-lane2", self.home / "elsewhere/feature"
        for path in (lane2, feature):
            git("worktree", "add", "-q", "--detach", str(path), cwd=self.one)
        for folder in (self.one, lane2):
            with self.subTest(folder=folder):
                self.clean(folder, self.one, lane2)
        code, text = self.run_sync("--project", str(feature))  # git names no main checkout for it
        self.assertEqual(code, 2, text)
        self.assertIn("nothing written", text)

    def test_a_bad_worktree_dir_stops_only_its_own_repo(self) -> None:  # harmonic-forge#2208 AC4
        lane2 = self.home / "work/one-lane2"
        git("worktree", "add", "-q", "--detach", str(lane2), cwd=self.one)
        self.add_to_one('worktree_dir = "~no-such-user/w"\n')
        self.clean(self.two, self.two)
        self.assertEqual(self.run_sync("--project", str(lane2))[0], 1)

    def test_a_clone_that_a_bad_worktree_dir_hides_is_not_called_unregistered(self) -> None:  # harmonic-forge#2208 AC4
        lane2 = self.home / "work/one-lane2"
        git("clone", "-q", str(self.one), str(lane2), cwd=self.home)
        self.add_to_one('worktree_dir = "~no-such-user/w"\n')
        code, text = self.run_sync("--project", str(lane2))
        self.assertEqual(code, 1, text)
        self.assertIn("may be a lane folder of one,", text)

    def test_a_written_file_is_reported_before_the_next_one_starts(self) -> None:  # harmonic-forge#2208 AC1
        """A launch that cuts the sync off still hears of it. git hangs in the second folder."""
        git("worktree", "add", "-q", "--detach", str(self.home / "work/one-lane2"), cwd=self.one)
        stub = self.home / "bin/git"
        stub.parent.mkdir()
        stub.write_text('#!/bin/sh\ncase "$*" in *one-lane2*) exec sleep 15;; esac\n'
                        f'exec {shutil.which("git")} "$@"\n')
        stub.chmod(0o755)
        run = (f"import sys; from pathlib import Path; sys.path.insert(0, {str(HERE)!r}); import sync_pieces as S; "
               f"S.FORGE_ROOT = Path({str(self.forge)!r}); sys.exit(S.main(['--project', {str(self.one)!r}]))")
        with subprocess.Popen([sys.executable, "-c", run], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              env={**os.environ, "PATH": f"{stub.parent}:{os.environ['PATH']}"}) as sync:
            first = sync.stdout.readline()
            sync.kill()
        self.assertEqual(first, f"sync_pieces: {self.one / S.SETTINGS}: written\n")

    def test_a_repo_that_nobody_registered_has_its_own_exit_code(self) -> None:  # harmonic-forge#2208 AC4
        other = self.make_repo("work/other")
        self.assertEqual(self.run_sync("--project", str(other))[0], 4)
        self.assertFalse((other / S.SETTINGS).exists())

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
            # A script that exists and that no list wires.
            {"hooks": [{"type": "command",
                        "command": 'python3 "${HOME}/harmonic-forge/tools/hooks/unlisted.py"'}]},
            # Wired for the user settings only, so the sync would not put it back.
            {"hooks": [{"type": "command",
                        "command": 'python3 "${HOME}/harmonic-forge/tools/hooks/pieces_notice.py"'}]},
            {"hooks": [{"type": "command", "command": DIGEST + " && ./mine.sh"}]},
            {"hooks": [{"type": "command", "command": "./mine.sh && " + DIGEST}]},
            {"hooks": [{"type": "command", "command": DIGEST.replace('"', '"./wrap.py" "', 1)}]},
            {"hooks": []}]
        (self.forge / "tools/hooks/unlisted.py").write_text("")
        path = self.put(self.one, {**SAVED, "hooks": {"SessionStart": others, "Notification": []}})
        path.chmod(0o600)
        self.assertEqual(self.run_sync()[0], 0)
        got = self.got(self.one)
        self.assertEqual({k: v for k, v in got.items() if k != "hooks"},
                         {**SAVED, "permissions": {**SAVED["permissions"], **RULES}})
        self.assertEqual(got["hooks"]["SessionStart"], others + listed("core", "operator")["SessionStart"])
        self.assertEqual(got["hooks"]["Notification"], [])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_a_rule_the_user_saved_stays_and_none_is_doubled(self) -> None:  # AC1
        held = {"deny": ["Bash(mine:*)", RULES["deny"][3]], "ask": ["Mine"]}
        self.put(self.one, {"permissions": held})
        for _ in range(2):
            self.assertEqual(self.run_sync()[0], 0)
            self.assertEqual(self.got(self.one)["permissions"], {
                "deny": held["deny"] + [r for r in RULES["deny"] if r not in held["deny"]],
                "ask": held["ask"] + RULES["ask"]})

    def test_a_repos_own_script_of_the_same_name_stays(self) -> None:
        """Under its own folder; the same script under an old forge root is forge's."""
        lane2 = self.home / "work/one-lane2"
        git("worktree", "add", "-q", "--detach", str(lane2), cwd=self.one)
        mine = [{"hooks": [{"type": "command", "command": DIGEST.replace("${HOME}/harmonic-forge", root)}]}
                for root in ("${CLAUDE_PROJECT_DIR}", "$CLAUDE_PROJECT_DIR", ".", str(self.one), str(lane2),
                             "${HOME}/work/one", "$HOME/work/two")]
        old = [{"hooks": [{"type": "command", "command": DIGEST.replace("${HOME}/harmonic-forge", root)}]}
               for root in ("/old/root", "$HOME/harmonic-forge", "${HOME}/old", str(self.forge))]
        self.put(self.one, {"hooks": {"SessionStart": mine + old}})
        self.assertEqual(self.run_sync()[0], 0)
        self.assertEqual(self.got(self.one)["hooks"]["SessionStart"],
                         mine + listed("core", "operator")["SessionStart"])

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

    def test_a_line_for_a_script_that_is_gone_goes_under_this_root_only(self) -> None:
        def lines(roots, files=("tools/hooks/gone.py", "tools/gh/gone.py")):
            return [{"hooks": [{"type": "command", "command": form.replace("@FORGE_ROOT@", root)
                                .replace("{script}", file)}]}
                    for root in roots for file in files
                    for form in (S.hookset_root.PLAIN_COMMAND, S.hookset_root.GUARDED_COMMAND)]
        gone = lines(("${HOME}/harmonic-forge", "$HOME/harmonic-forge", str(self.forge)))
        mine = lines(("${HOME}/work/one", "${CLAUDE_PROJECT_DIR}", ".", "/not/registered"))
        self.put(self.one, {"hooks": {"SessionStart": mine + gone, "SessionEnd": gone}})
        self.assertEqual(self.run_sync()[0], 0)
        got = self.got(self.one)["hooks"]
        self.assertEqual(got["SessionStart"], mine + listed("core", "operator")["SessionStart"])
        self.assertNotIn("gone.py", json.dumps(got.get("SessionEnd", [])))

    def test_a_registered_repo_that_contains_forge_doubles_nothing(self) -> None:
        git("init", "-q", cwd=self.home / "work")
        self.registry.write_text(self.registry.read_text()
                                 + f'[[project]]\nname = "outer"\nprefix = "Q"\npath = "{self.home}/work"\n')
        for _ in range(2):
            self.run_sync()
            self.assertEqual(len(commands(self.got(self.one))), ALL)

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
        self.assertEqual(self.got(self.one)["permissions"], {**late["permissions"], **RULES})
        self.assertEqual(len(commands(self.got(self.one))), ALL)

    def test_a_file_that_never_stops_changing_is_skipped_as_it_is(self) -> None:
        real, count = S._write_temp, iter(range(99))

        def save_each_time(temp, data, mode):
            real(temp, data, mode)
            self.put(self.one, {"n": next(count)})
        with mock.patch.object(S, "_write_temp", save_each_time):
            code, text = self.run_sync("--project", str(self.one))
        self.assertEqual((code, self.got(self.one)), (1, {"n": S.MERGE_TRIES - 1}), text)
        self.assertFalse((self.one / ".git" / S.TEMP_NAME).exists())


class WhatIsLeftOut(Base):
    """`mypy_cwd_trap` is an optional hook of the shipped manifest."""

    def test_an_optional_piece_with_a_reason_is_left_out_of_that_repo(self) -> None:  # AC3
        self.run_sync()
        self.assertIn("mypy_cwd_trap.py", self.scripts(self.one))
        self.add_to_one('[project.opt_out]\nmypy_cwd_trap = "no Python here"\n')
        code, text = self.run_sync()
        self.assertEqual(code, 0, text)
        self.assertNotIn("mypy_cwd_trap.py", self.scripts(self.one))
        self.assertIn("mypy_cwd_trap.py", self.scripts(self.two))

    def test_any_other_opt_out_is_named_and_its_piece_stays(self) -> None:  # AC3
        def retire(core, _operator):
            core["retired"] = [{"name": "old-piece", "date": datetime.date(2026, 12, 26)}]
        for entry, script, why in (
                ('batch_gate = "x"', "batch_gate.py", "it is protection"),
                ('role_digest = "x"', "role_digest.py", "it is standard"),
                ('old-piece = "x"', None, "it is retired or unknown"),
                ('afk = "x"', None, "this sync does not write it"),  # an optional skill
                ('require_html_gmail_draft = "x"', None, "this sync does not write it"),  # user settings
                ('nope = "x"', None, "it is retired or unknown"),
                ('mypy_cwd_trap = " "', "mypy_cwd_trap.py", "it gives no reason"),
                ("mypy_cwd_trap = true", "mypy_cwd_trap.py", "it gives no reason")):
            with self.subTest(entry=entry), self.manifests(retire):
                self.add_to_one(f"[project.opt_out]\n{entry}\n")
                code, text = self.run_sync()
                self.assertEqual(code, 1, text)
                (line,) = [row for row in text.splitlines() if "opt-out" in row]
                self.assertIn(f"one: opt-out of '{entry.split()[0]}' ignored: {why}", line)
                self.assertEqual(len(commands(self.got(self.one))), ALL)
                if script:
                    self.assertIn(script, self.scripts(self.one))

    def test_every_optional_piece_is_left_out_or_named(self) -> None:  # AC3
        """Over the shipped manifests: no opt-out is accepted and then changes nothing."""
        source = S.Source(S.manifest.load(self.registry))
        (one,) = [p for p in S.manifest.load(self.registry) if p.name == "one"]
        for piece in (p for p in pieces_of("core", "operator") if p["level"] == "optional"):
            with self.subTest(piece=piece["name"]):
                entry = dataclasses.replace(one, opt_out=((piece["name"], "a reason"),))
                changes = source.wanted(entry, self.one) != source.wanted(one, self.one)
                self.assertNotEqual(changes, bool(source.opt_outs(entry)[1]))

    def test_a_bad_opt_out_of_a_repo_without_a_checkout_is_named(self) -> None:
        """Written above `path`, the table takes `path` as one more opt-out."""
        row = f'path = "{self.one}"\n'
        self.registry.write_text(self.registry.read_text().replace(
            row, '[project.opt_out]\nbatch_gate = "x"\n' + row))
        code, text = self.run_sync()
        self.assertEqual(code, 1, text)
        self.assertIn("one: opt-out of 'batch_gate' ignored: it is protection", text)
        self.assertIn("one: opt-out of 'path' ignored: it is retired or unknown", text)
        self.assertEqual(len(commands(self.got(self.two))), ALL)

    def test_the_needed_file_is_looked_for_in_the_checkout_that_is_written(self) -> None:
        lane2 = self.home / "work/one-lane2"
        git("worktree", "add", "-q", "--detach", str(lane2), cwd=self.one)
        (self.one / "only-here.toml").write_text("")
        with self.needing("file:only-here.toml"):
            self.assertEqual(self.run_sync()[0], 0)
        self.assertIn("mypy_cwd_trap.py", self.scripts(self.one))
        self.assertNotIn("mypy_cwd_trap.py", self.scripts(lane2))

    def needing(self, need: str) -> contextlib.AbstractContextManager:
        def change(core, _operator):
            next(p for p in core["piece"] if p["name"] == "mypy_cwd_trap")["needs"] = [need]
        return self.manifests(change)

    def test_a_piece_whose_file_is_absent_waits_for_it(self) -> None:
        with self.needing("file:setup/tool.toml"):
            self.assertEqual(self.run_sync()[0], 0)
            self.assertNotIn("mypy_cwd_trap.py", self.scripts(self.one))
            (self.one / "setup").mkdir()
            (self.one / "setup/tool.toml").write_text("")
            self.assertEqual(self.run_sync()[0], 0)
        self.assertIn("mypy_cwd_trap.py", self.scripts(self.one))
        self.assertNotIn("mypy_cwd_trap.py", self.scripts(self.two))

    def test_a_piece_that_needs_lane_3_goes_where_lane_3_runs(self) -> None:
        for runs in ("true", "false"):
            self.add_to_one("[project.protocol]\n" + "".join(f'{key} = "x"\n' for key in (
                "l1_post_task", "lane_comment_task", "gate_checkout_task", "lane3_begin_task",
                "lane3_end_task", "gate_task")) + f'worktree_name = "{{checkout}}-lane{{lane}}"\nruns_lane3 = {runs}\n')
            with self.subTest(runs=runs), self.needing("fact:lane-3"):
                code, text = self.run_sync()
                self.assertEqual(code, 0, text)
                self.assertEqual("mypy_cwd_trap.py" in self.scripts(self.one), runs == "true")
                self.assertNotIn("mypy_cwd_trap.py", self.scripts(self.two))  # no protocol table

    def test_a_retired_hooks_line_goes_and_its_script_does_nothing(self) -> None:  # AC5
        file = "tools/hooks/remind_gate_readiness_sweep.py"  # a retired hook this repo keeps
        lines = [DIGEST.replace("tools/hooks/role_digest.py", file),
                 f'f="${{HOME}}/harmonic-forge/{file}"; [ -f "$f" ] && python3 "$f" || true']
        held = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": line} for line in lines]}]}}

        def retire(core, _operator):
            core["retired"] = [{"name": "old-hook", "date": datetime.date(2026, 12, 26), "file": file}]
        self.put(self.one, held)
        (self.forge / file).write_text("")
        self.assertEqual(self.run_sync()[0], 0)
        self.assertIn(Path(file).name, self.scripts(self.one))  # not declared: not forge's to remove
        with self.manifests(retire):
            self.assertEqual(self.run_sync()[0], 0)
        self.assertNotIn(Path(file).name, self.scripts(self.one))
        ran = subprocess.run([sys.executable, str(REAL / file)], input='{"tool_name": "Bash"}',
                             capture_output=True, text=True, timeout=20)
        self.assertEqual((ran.returncode, ran.stdout, ran.stderr), (0, "", ""))

    def test_a_hook_made_lane_only_leaves_the_file(self) -> None:
        self.run_sync()

        def change(core, _operator):
            next(p for p in core["piece"] if p["name"] == "mypy_cwd_trap")["lane_only"] = "a reason"
        with self.manifests(change):
            self.assertEqual(self.run_sync()[0], 0)
        self.assertNotIn("mypy_cwd_trap.py", self.scripts(self.one))


class WhatIsRefused(Base):
    def assert_skipped(self, reason: str) -> None:
        """`one` is named with `reason`, and `two` is still written."""
        code, text = self.run_sync()
        self.assertEqual(code, 1, text)
        self.assertRegex(text, re.escape(f"{self.one / S.SETTINGS}: skipped, ") + reason)
        self.assertEqual(len(commands(self.got(self.two))), ALL)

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

    def test_an_overlay_that_is_not_declared_writes_nothing(self) -> None:
        for overlay in (None, "other"):
            with self.subTest(overlay=overlay):
                self.declare(overlay)
                self.assert_nothing_written(2, "lane_hook_overlay")

    def test_a_piece_that_cannot_be_placed_writes_nothing(self) -> None:
        """A fact the sync cannot answer, and a list that cannot be built."""
        def change(**fields):
            def apply(core, _operator):
                next(p for p in core["piece"] if p["name"] == "mypy_cwd_trap").update(fields)
            return self.manifests(apply)
        with change(needs=["fact:frontend"]):
            self.assert_nothing_written(2, "mypy_cwd_trap: the sync cannot tell whether a repo has fact:frontend")
        with change(learning=True):
            self.assert_nothing_written(2, "only an operator list names learning hooks")

    def test_a_worktree_dir_that_names_no_folder_stops_only_its_repo(self) -> None:
        row = f'path = "{self.one}"\n'
        self.registry.write_text(self.registry.read_text().replace(
            row, row + 'worktree_dir = "~no-such-user/w"\n'))
        code, text = self.run_sync()
        self.assertEqual(code, 1, text)
        self.assertIn("one: skipped", text)
        self.assertEqual(len(commands(self.got(self.two))), ALL)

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
        self.declare("operator", "xdg")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "XDG_CONFIG_HOME": str(self.home / "xdg")}):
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
                             ('{"permissions": []}', "`permissions` is not an object"),
                             ('{"permissions": {"deny": "x"}}', "`permissions.deny` is not a list"),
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
            self.assertEqual(len(commands(self.got(self.two))), ALL)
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
