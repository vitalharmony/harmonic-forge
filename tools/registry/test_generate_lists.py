"""The generated hook lists and `wired_in` (harmonic-forge#2204), on a small scratch root, and the shipped files."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import generate_lists as G

CORE, OPERATOR = "tools/registry/pieces.core.toml", "tools/registry/pieces.operator.toml"
PLAIN = 'python3 "@FORGE_ROOT@/tools/hooks/{}.py"'
GUARDED = 'f="@FORGE_ROOT@/tools/hooks/{}.py"; [ -f "$f" ] && python3 "$f" || true'


def hook(name: str, *wirings: str, level: str = "standard", codex: bool = False, extra: str = "") -> str:
    return (f'[[piece]]\nname = "{name}"\nkind = "hook"\nfile = "tools/hooks/{name}.py"\nlevel = "{level}"\n'
            f"codex = {str(codex).lower()}\n{extra}" + "".join(f"[[piece.wiring]]\n{w}\n" for w in wirings))


def on(event: str, order: int, extra: str = "", guarded: bool = False) -> str:
    return f'event = "{event}"\norder = {order}\nguarded = {str(guarded).lower()}\n{extra}'


def permission(name: str, field: str, rule: str) -> str:
    return (f'[[piece]]\nname = "{name}"\nkind = "permission"\nfile = "tools/hooks/plain.py"\n'
            f'level = "protection"\ncodex = false\n{field} = ["{rule}"]\n')


BASH = 'matcher = "Bash"\n'
CORE_ROWS = (
    hook("late", on("PreToolUse", 3, BASH + "timeout = 7\n")),
    hook("guard", on("PreToolUse", 1, BASH), level="protection", codex=True),
    hook("crashes", on("PreToolUse", 2, BASH, guarded=True), level="protection", extra='allows_on_crash = "why"\n'),
    hook("edits", on("PreToolUse", 4, 'matcher = "Edit"\n')),
    hook("again", on("PreToolUse", 5, BASH)),
    hook("laneonly", on("Stop", 1), extra='lane_only = "why"\n'),
    hook("plain", on("SessionStart", 1), on("PostToolUse", 1, BASH)),
    hook("repo", on("PreToolUse", 1, BASH + 'list = "repo"\n')),
    hook("inagent", on("PreToolUse", 1, BASH + 'list = "agent"\n')),
    hook("codexonly", on("PreToolUse", 1, 'list = "codex"\n'), codex=True, extra='lane_only = "why"\n'),
    hook("unwired", codex=True),
    permission("asks", "ask", "REPL"),
    permission("denies", "deny", "Bash(rm -rf /)"),
    '[[not_piece]]\nfiles = "tools/hooks/helper.py"\nreason = "imported"\n')
OPERATOR_ROWS = (hook("learns", on("PreToolUse", 1), extra="learning = true\n"),
                 hook("everywhere", on("Stop", 1, 'list = "user"\n'), extra="learning = true\n"),
                 hook("learnsrepo", on("Stop", 1, 'list = "repo"\n'), extra="learning = true\n"))
NAMES = ("late", "guard", "crashes", "edits", "again", "laneonly", "plain", "repo", "inagent", "codexonly",
         "unwired", "learns", "everywhere", "learnsrepo")


def table(script: str, value: str = '"old"') -> str:
    return f'{{ script = "{script}", events = ["PreToolUse"], wired_in = {value} }}'


RULES = "".join(f'[[rule]]\nid = "R-{n:04}"\nhooks = [{table(script)}]\n' for n, script in enumerate(
    ("guard.py", "tools/hooks/late.py", "repo.py", "inagent.py", "codexonly.py", "unwired.py", "everywhere.py",
     "helper.py", "scripts/elsewhere.py", "learns.py"), 1))


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in NAMES:
            self.put(f"tools/hooks/{name}.py", "")
        self.put("projects.toml", "")
        self.put(G.REGISTRY, RULES)
        self.put("tools/lane/keep", "")
        self.core(*CORE_ROWS)
        self.put(OPERATOR, 'schema = 1\nside = "operator"\n' + "".join(OPERATOR_ROWS))

    def put(self, file: str, text: str) -> None:
        (self.root / file).parent.mkdir(parents=True, exist_ok=True)
        (self.root / file).write_text(text, encoding="utf-8")

    def core(self, *rows: str) -> None:
        self.put(CORE, 'schema = 1\nside = "core"\n' + "".join(rows))

    def run_main(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = G.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def built(self, file: str) -> dict:
        return json.loads(G.build(self.root)[file])

    def files(self) -> dict[str, bytes]:
        return {p.relative_to(self.root).as_posix(): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}


def scripts(data: dict, event: str) -> list[list[str]]:
    """The hook names of each block of an event."""
    return [[h["command"].split("/tools/hooks/")[1].split(".py")[0] for h in block["hooks"]]
            for block in data["hooks"].get(event, [])]


class LaneListTests(Base):
    def test_rows_follow_order_and_neighbors_with_one_matcher_share_a_block(self):
        data = self.built(G.LANE["core"])
        self.assertEqual(scripts(data, "PreToolUse"), [["guard", "crashes", "late"], ["edits"], ["again"]])
        self.assertEqual([b["matcher"] for b in data["hooks"]["PreToolUse"]], ["Bash", "Edit", "Bash"])
        self.assertNotIn("matcher", data["hooks"]["Stop"][0])

    def test_a_handler_is_the_manifest_row_with_the_placeholder_kept(self):
        handlers = self.built(G.LANE["core"])["hooks"]["PreToolUse"][0]["hooks"]
        self.assertEqual(handlers, [
            {"type": "command", "command": PLAIN.format("guard"), "onFailure": "block"},
            {"type": "command", "command": GUARDED.format("crashes"), "onFailure": "block"},
            {"type": "command", "command": PLAIN.format("late"), "timeout": 7, "onFailure": "block"}])

    def test_only_a_pretooluse_handler_refuses_on_failure(self):
        for file in G.LANE.values():
            for event, blocks in self.built(file)["hooks"].items():
                for handler in (h for b in blocks for h in b["hooks"]):
                    self.assertEqual(handler.get("onFailure"), "block" if event == "PreToolUse" else None)

    def test_the_other_keys_of_each_side(self):
        core, operator = (self.built(G.LANE[side]) for side in ("core", "operator"))
        self.assertEqual({k: v for k, v in core.items() if k != "hooks"},
                         {"schema": 1, "disableAllHooks": False, "permissions": {"ask": ["REPL"]},
                          "lane_only": ["laneonly.py"]})
        self.assertEqual({k: v for k, v in operator.items() if k != "hooks"},
                         {"schema": 1, "lane_only": [], "learning": ["learns.py"]})

    def test_the_events_come_in_the_fixed_order(self):
        self.assertEqual(list(self.built(G.LANE["core"])["hooks"]), ["PreToolUse", "PostToolUse", "Stop", "SessionStart"])


class NoLaneListTests(Base):
    def test_the_repo_rows_follow_the_lane_rows_and_a_lane_only_hook_is_left_out(self):
        data = self.built(G.NO_LANE["core"])
        self.assertEqual(scripts(data, "PreToolUse"), [["guard", "crashes", "late"], ["edits"], ["again", "repo"]])
        self.assertNotIn("Stop", data["hooks"])

    def test_only_a_protection_refuses_on_failure(self):
        handlers = [h for b in self.built(G.NO_LANE["core"])["hooks"]["PreToolUse"] for h in b["hooks"]]
        self.assertEqual([h.get("onFailure") for h in handlers], ["block", "block", None, None, None, None])

    def test_the_permission_rules_and_the_learning_hooks(self):
        self.assertEqual(self.built(G.NO_LANE["core"])["permissions"], {"ask": ["REPL"], "deny": ["Bash(rm -rf /)"]})
        self.assertEqual(self.built(G.NO_LANE["operator"])["learning"], ["learns.py", "learnsrepo.py"])

    def test_a_hook_of_another_list_is_in_neither(self):
        text = "".join(G.build(self.root)[f] for f in G.NO_LANE.values())
        for name in ("inagent", "codexonly", "unwired", "everywhere"):
            self.assertNotIn(name, text)


class NothingDroppedTests(Base):
    """A piece no list could carry is refused; before, it was left out without a word."""

    def refused(self, said: str) -> None:
        before = self.files()
        for args in ((), ("--check",)):
            code, _out, err = self.run_main(*args)
            self.assertEqual(code, 1)
            self.assertIn(said, err)
        self.assertEqual(self.files(), before)

    def test_a_permission_rule_outside_the_core_manifest(self):
        for field in ("ask", "deny"):
            with self.subTest(field):
                self.put(OPERATOR, 'schema = 1\nside = "operator"\n' + permission("mine", field, "Bash(shred *)"))
                self.refused("mine: only a core list holds permission rules")

    def test_a_permission_rule_for_some_sessions_only(self):
        for field in ("ask", "deny"):
            for extra in ('lane_only = "why"\n', "learning = true\n"):
                with self.subTest(field=field, extra=extra):
                    self.core(*CORE_ROWS[:5], permission("mine", field, "Bash(shred *)") + extra)
                    self.refused("mine: only a core list holds permission rules, and for every session")

    def test_a_second_piece_of_one_script_or_another_spelling_of_it(self):
        second = hook("late", on("Stop", 9)).replace('name = "late"', 'name = "late-too"')
        for row, said in ((second, "late-too: another hook piece has tools/hooks/late.py"),
                          (second.replace("hooks/late", "hooks/./late"), "does not name a forge hook script")):
            with self.subTest(said):
                self.core(*CORE_ROWS[:5], row)
                self.refused(said)

    def test_two_manifests_of_one_side(self):
        self.put(CORE, 'schema = 1\nside = "operator"\n' + hook("late", on("PreToolUse", 9)))
        self.refused("one of each side")

    def test_a_lane_only_hook_registered_in_the_repo_list(self):
        repo = on("Stop", 9, 'list = "repo"\n')
        for name, wirings in {"repo only": (repo,), "lane and repo": (on("Stop", 9), repo)}.items():
            with self.subTest(name):
                self.core(*CORE_ROWS[:5], hook("repo", *wirings, extra='lane_only = "why"\n'))
                self.refused("repo: `lane_only`")

    def test_a_learning_hook_in_the_core_manifest(self):
        self.core(*CORE_ROWS[:5], hook("repo", on("Stop", 9), extra="learning = true\n"))
        self.refused("repo: only an operator list names learning hooks")


class WiredInTests(Base):
    def values(self) -> dict[str, object]:
        rules = tomllib.loads(G.build(self.root)[G.REGISTRY])["rule"]
        return {Path(h["script"]).stem: h["wired_in"] for r in rules for h in r["hooks"]}

    def test_each_place_comes_from_the_registrations(self):
        core, codex = G.LANE["core"], G.CODEX
        self.assertEqual(self.values(), {
            "guard": [codex, core], "late": [core], "repo": [".claude/settings.json"],
            "inagent": ["agent-frontmatter"], "codexonly": [codex], "unwired": [], "everywhere": ["user settings"],
            "helper": [], "elsewhere": "old", "learns": [G.LANE["operator"]]})

    def rule(self, hooks: str, more: str = "") -> str:
        text = f'[[rule]]\nid = "R-0001"\nhooks = [{hooks}]\n{more}'
        self.put(G.REGISTRY, text)
        return text

    def refused(self, said: str) -> None:
        before = self.files()
        for args in ((), ("--check",)):
            code, _out, err = self.run_main(*args)
            self.assertEqual(code, 1)
            self.assertIn(f"R-0001: {said}", err)
        self.assertEqual(self.files(), before)

    def test_only_the_values_change(self):
        text = self.rule(f'{table("late.py")}, {table("scripts/elsewhere.py")}', "# a comment\nhard = true\n")
        new = json.dumps([G.LANE["core"]])
        self.assertEqual(G.build(self.root)[G.REGISTRY], text.replace('"old"', new, 1))

    def test_a_table_in_a_comment_is_left_alone(self):
        fresh = table("late.py", json.dumps([G.LANE["core"]]))
        text = self.rule(fresh, f'# Example: {table("guard.py")}\nhard = true  # not {table("guard.py")}\n'
                         f'note = "{{"  # nor script = "guard.py", wired_in = "old"\n')
        self.assertEqual(G.build(self.root)[G.REGISTRY], text)

    def test_a_comment_inside_a_value_is_never_lost(self):
        lines = '{ script = "late.py", wired_in = [\n  "%s",  # why\n] }'
        text = self.rule(lines % G.LANE["core"])
        self.assertEqual(G.build(self.root)[G.REGISTRY], text)
        self.rule(lines % "old")
        self.refused("put each hook table on a line of its own")

    def test_a_layout_the_pattern_misreads_is_refused(self):
        for name, hooks, more in (("keys reversed", '{ wired_in = "old", script = "guard.py" }', ""),
                                  ("a table in a text", table("scripts/elsewhere.py"),
                                   f"statement = '''\n{table('guard.py')}\n'''\n")):
            with self.subTest(name):
                self.rule(hooks, more)
                self.refused("put each hook table on a line of its own")

    def test_a_missing_value_is_refused_and_the_next_table_keeps_its_own(self):
        bare = '{ script = "guard.py", events = ["PreToolUse"] }'
        for hooks in (bare, f'{bare}, {table("scripts/elsewhere.py")}'):
            with self.subTest(hooks):
                self.rule(hooks)
                self.refused("guard.py: no `wired_in`. Add `wired_in = []`")

    def test_a_list_or_no_value_for_a_script_no_manifest_knows_is_refused(self):
        for hooks in (table("gone.py", f'["{G.LANE["core"]}"]'), table("gone.py", "[]"), '{ script = "gone.py" }'):
            with self.subTest(hooks):
                self.rule(hooks)
                self.refused("gone.py: no manifest declares this script as a hook")

    def test_another_repos_script_with_a_known_file_name_keeps_its_value(self):
        text = self.rule(table("other/tools/hooks/guard.py"))
        self.assertEqual(G.build(self.root)[G.REGISTRY], text)


class MainTests(Base):
    def test_a_write_then_a_check_is_clean_and_a_second_write_changes_nothing(self):
        self.assertEqual(self.run_main()[0], 0)
        before = self.files()
        self.assertEqual(self.run_main("--check"), (0, "", ""))
        self.assertEqual(self.run_main(), (0, "", ""))
        self.assertEqual(self.files(), before)

    def check_names_only(self, file: str, edited: bytes) -> None:
        fresh = (self.root / file).read_bytes()
        (self.root / file).write_bytes(edited)
        before = self.files()
        self.assertEqual(self.run_main("--check")[:2], (1, f"stale: {file}\n"))
        self.assertEqual(self.files(), before)
        (self.root / file).write_bytes(fresh)

    def test_check_names_a_hand_edited_list_and_writes_nothing(self):
        self.run_main()
        for file in (*G.LANE.values(), *G.NO_LANE.values()):
            with self.subTest(file=file):
                self.check_names_only(file, (self.root / file).read_bytes() + b"\n")

    def test_check_names_a_wrong_wired_in_and_writes_nothing(self):
        self.run_main()
        self.check_names_only(G.REGISTRY, RULES.encode())

    def test_a_manifest_change_makes_both_lists_stale(self):
        self.run_main()
        self.put(CORE, (self.root / CORE).read_text().replace("timeout = 7", "timeout = 8"))
        self.assertEqual(self.run_main("--check")[:2],
                         (1, f"stale: {G.LANE['core']}\nstale: {G.NO_LANE['core']}\n"))

    def test_a_missing_list_is_stale(self):
        self.run_main()
        (self.root / G.NO_LANE["core"]).unlink()
        self.assertEqual(self.run_main("--check")[:2], (1, f"stale: {G.NO_LANE['core']}\n"))

    def test_a_bad_manifest_writes_nothing(self):
        for name, rows in {"two hooks with one order": (*CORE_ROWS, hook("twin", on("Stop", 1))),
                           "an unknown event": (hook("plain", on("Sometimes", 1)),)}.items():
            with self.subTest(name):
                self.put("tools/hooks/twin.py", "")
                self.core(*rows)
                before = self.files()
                for args in ((), ("--check",)):
                    self.assertEqual(self.run_main(*args)[0], 1)
                self.assertEqual(self.files(), before)


class ShippedTests(unittest.TestCase):
    def test_the_committed_files_are_a_fresh_build(self):
        root = G.pieces.FORGE_ROOT
        for file, text in G.build(root).items():
            with self.subTest(file=file):
                self.assertEqual((root / file).read_text(encoding="utf-8"), text)

    def test_no_list_holds_a_machine_path(self):
        root = G.pieces.FORGE_ROOT
        for file in (*G.LANE.values(), *G.NO_LANE.values()):
            hooks = json.loads((root / file).read_text(encoding="utf-8"))["hooks"]
            commands = [h["command"] for blocks in hooks.values() for b in blocks for h in b["hooks"]]
            self.assertTrue(commands)
            for command in commands:
                self.assertIn('"@FORGE_ROOT@/tools/', command)


if __name__ == "__main__":
    unittest.main()
