#!/usr/bin/env python3
"""Every guard records its own refusals (harmonic-forge#1782).

Two halves. The behavior tests run `refusal_record.emit` and real guards as
child processes under a throwaway HOME and read the log they leave. The source
check (`source_problems`) reads every PreToolUse and Stop guard in the piece
lists and fails when one answers any way that `emit` cannot see.

The source check is a mistake-detector. An exit must be seen to be 0. It reads
the plain spellings of a stdout write, and the name a payload is passed under,
never where that value came from.

Run: `python3 tools/hooks/test_refusal_record.py`."""
from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "precheck"))

import decision_row  # noqa: E402

FIELDS = {"ts", "guard", "decision", "event", "repo", "lane", "tool", "session", "tuid"}
PAYLOAD = {"session_id": "sid-1782", "tool_use_id": "toolu_1782", "hook_event_name": "PreToolUse",
           "tool_name": "Bash", "tool_input": {"command": "ls"}}


def _hook(decision: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                   "permissionDecisionReason": "r"}}


#: argv: JSON of [guard, payload, output]; an optional prelude breaks something first.
_EMIT = """
import json, sys
sys.path.insert(0, {hooks!r})
import refusal_record
guard, payload, output = json.loads(sys.argv[1])
{prelude}
refusal_record.emit(guard, payload, output)
"""
_PRINT = "import json, sys; print(json.dumps(json.loads(sys.argv[1])[2]))"


class Child(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.home = self.tmp / "home"
        self.cwd = self.tmp / "cwd"
        self.home.mkdir()
        self.cwd.mkdir()
        self.log = self.home / ".claude" / "state" / "refusals" / "refusals.jsonl"

    def env(self, **extra: str) -> dict:
        """Built from nothing: a failing assertion never prints a credential."""
        return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.home),
                "GIT_CONFIG_GLOBAL": "/dev/null", "HARMONIC_FORGE_TESTING": "1", **extra}

    def child(self, argv: list[str], stdin: str = "", cwd: Path | None = None,
              **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, *argv], input=stdin, capture_output=True, text=True,
                              env=self.env(**extra), cwd=cwd or self.cwd, timeout=60, check=False)

    def emit(self, output: dict, payload: object = PAYLOAD, guard: str = "g", prelude: str = "",
             **extra: str) -> subprocess.CompletedProcess:
        return self.child(["-c", _EMIT.format(hooks=str(HERE), prelude=prelude),
                           json.dumps([guard, payload, output])], **extra)

    def guard(self, name: str, payload: dict, **extra: str) -> subprocess.CompletedProcess:
        return self.child([str(HERE / f"{name}.py")], json.dumps({"cwd": str(self.cwd), **payload}), **extra)

    def rows(self) -> list[dict]:
        if not self.log.is_file():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]


class TheRecord(Child):
    def test_a_deny_an_ask_and_a_block_each_add_one_full_row(self) -> None:
        for output, decision in ((_hook("deny"), "deny"), (_hook("ask"), "ask"),
                                 ({"decision": "block", "reason": "r"}, "block")):
            with self.subTest(decision=decision):
                before, started = len(self.rows()), time.time()
                done = self.emit(output, LANE="1")
                self.assertEqual(json.loads(done.stdout), output)
                rows = self.rows()
                self.assertEqual(len(rows), before + 1)
                self.assertEqual(set(rows[-1]), FIELDS)
                self.assertTrue(started <= rows[-1]["ts"] <= time.time(), rows[-1]["ts"])
                self.assertEqual({k: rows[-1][k] for k in ("guard", "decision", "event", "lane", "tool")},
                                 {"guard": "g", "decision": decision, "event": "PreToolUse",
                                  "lane": "1", "tool": "Bash"})

    def test_an_answer_that_does_not_refuse_adds_none(self) -> None:
        for output in ({}, _hook("allow"), {"systemMessage": "note"}, {"decision": "approve"}):
            with self.subTest(output=output):
                self.assertEqual(json.loads(self.emit(output).stdout), output)
                self.assertEqual(self.rows(), [])

    def test_ids_are_the_gate_logs_digests(self) -> None:
        self.emit(_hook("deny"))
        self.emit(_hook("deny"))
        first, second = self.rows()
        for row in (first, second):
            self.assertEqual(row["session"], decision_row.digest("sid-1782"))
            self.assertEqual(row["tuid"], decision_row.digest("toolu_1782"))

    def test_nothing_the_call_said_is_in_the_log(self) -> None:
        plant = "PLANTED-1782"
        output = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                         "permissionDecisionReason": plant}, "systemMessage": plant}
        self.emit(output, {**PAYLOAD, "prompt": plant, "session_id": plant,
                           "tool_input": {"command": plant, "other": plant}})
        # A named field that is not a string is dropped, never copied.
        self.emit(output, {**PAYLOAD, "tool_name": {"x": plant}, "hook_event_name": [plant]})
        self.assertEqual(len(self.rows()), 2)
        self.assertNotIn(plant, self.log.read_text(encoding="utf-8"))

    def test_a_payload_that_is_not_a_dictionary_still_records(self) -> None:
        for payload in (None, [], "x"):
            self.emit(_hook("deny"), payload)
        rows = self.rows()
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertEqual([row[k] for k in ("event", "tool", "session", "tuid")], [None] * 4)

    def test_a_record_starts_no_process_and_opens_no_connection(self) -> None:
        prelude = ("import os\n"
                   "def saw(event, args):\n"
                   "    if event.startswith(('subprocess.', 'os.system', 'os.fork', 'os.posix_spawn', 'os.exec',\n"
                   "                         'os.spawn', 'pty.', 'socket.')):\n"
                   "        os.write(2, event.encode())\n"
                   "sys.addaudithook(saw)")
        repo, manifest = self.repo_with_worktree()
        done = self.emit(_hook("deny"), {**PAYLOAD, "cwd": str(self.tmp / "wt")}, prelude=prelude,
                         FORGE_PROJECTS_MANIFEST=str(manifest))
        self.assertEqual(done.stderr, "")
        self.assertEqual([r["repo"] for r in self.rows()], ["acme/app"])

    def repo_with_worktree(self) -> tuple[Path, Path]:
        """A registered main checkout, and a worktree outside it."""
        repo = self.tmp / "app"
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo)]
        repo.mkdir()
        for args in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "x"],
                     ["worktree", "add", "-q", str(self.tmp / "wt")]):
            subprocess.run([*git, *args], check=True, capture_output=True, env=self.env())
        manifest = self.tmp / "projects.toml"
        manifest.write_text(f'[[project]]\nname = "app"\nprefix = "Z"\nrepo = "acme/app"\n'
                            f'account = "acme"\npath = "{repo}"\n',
                            encoding="utf-8")
        return repo, manifest

    def test_a_worktree_gives_the_repo_of_its_main_checkout(self) -> None:
        repo, manifest = self.repo_with_worktree()
        inside = self.tmp / "wt" / "deep"
        inside.mkdir()
        for cwd in (repo, self.tmp / "wt", inside, self.cwd):
            self.emit(_hook("deny"), {**PAYLOAD, "cwd": str(cwd)}, FORGE_PROJECTS_MANIFEST=str(manifest))
        self.assertEqual([r["repo"] for r in self.rows()], ["acme/app"] * 3 + [None])

    def test_no_cwd_in_a_deleted_folder_still_records(self) -> None:
        prelude = "import os, tempfile\nd = tempfile.mkdtemp(); os.chdir(d); os.rmdir(d)"
        done = self.emit(_hook("deny"), prelude=prelude)
        self.assertEqual(json.loads(done.stdout), _hook("deny"))
        self.assertEqual([r["repo"] for r in self.rows()], [None])


class ARecordNeverChangesTheAnswer(Child):
    def same(self, prelude: str = "") -> None:
        output = _hook("deny")
        plain = self.child(["-c", _PRINT, json.dumps(["g", PAYLOAD, output])])
        done = self.emit(output, prelude=prelude)
        self.assertEqual((done.stdout, done.stderr, done.returncode),
                         (plain.stdout, plain.stderr, plain.returncode))

    def test_the_state_folder_is_a_file(self) -> None:
        self.log.parent.parent.mkdir(parents=True)
        self.log.parent.write_text("", encoding="utf-8")
        self.same()

    def test_the_log_is_a_fifo(self) -> None:
        self.log.parent.mkdir(parents=True)
        os.mkfifo(self.log)
        self.same()

    def test_the_recording_half_raises(self) -> None:
        for error in ("ValueError('x')", "SystemExit(3)", "KeyboardInterrupt()"):
            with self.subTest(error=error):
                self.same(f"def boom(*a):\n    raise {error}\nrefusal_record._record = boom")

    def test_the_answer_is_out_before_the_record_starts(self) -> None:
        self.same("import os\nrefusal_record._record = lambda *a: os._exit(0)")

    def test_a_test_process_never_writes_the_accounts_own_log(self) -> None:
        """The child's account home is pointed at its scratch HOME, so the log it
        would write is the account's own: under test nothing may be written."""
        prelude = ("import os, pwd, types\n"
                   "pwd.getpwuid = lambda uid: types.SimpleNamespace(pw_dir=os.environ['HOME'])")
        self.emit(_hook("deny"), prelude=prelude)
        self.emit(_hook("deny"), prelude=prelude + "\nimport unittest", HARMONIC_FORGE_TESTING="0")
        self.assertEqual(self.rows(), [])
        self.emit(_hook("deny"), prelude=prelude, HARMONIC_FORGE_TESTING="0")
        self.assertEqual(len(self.rows()), 1)


class TheRightName(Child):
    def test_real_guards_record_their_own_names(self) -> None:
        for name, payload, decision in (
                ("deny_cross_session_contact", {"tool_name": "SendMessage", "tool_input": {}}, "deny"),
                ("block_irreversible_ops", {"tool_input": {"command": "git clean -fd"}}, "ask")):
            with self.subTest(guard=name):
                self.guard(name, {**PAYLOAD, **payload})
                row = self.rows()[-1]
                self.assertEqual((row["guard"], row["decision"], row["tuid"]),
                                 (name, decision, decision_row.digest("toolu_1782")))

    def test_a_refused_merge_is_the_route_rechecks(self) -> None:
        """It prints through the preclose guard's helper."""
        driver = ("import sys; sys.path.insert(0, {!r})\n"
                  "import block_route_tightened_merge as hook\n"
                  "def recheck(*a): raise {}\n"
                  "hook.pre.resolve_repo = lambda *a: 'acme/app'\n"
                  "hook.recheck = recheck\nhook.main()")
        payload = {**PAYLOAD, "tool_input": {"command": "gh pr merge 9 --repo acme/app --squash"}}
        for error in ("hook.Refused('Blocked: x')", "ValueError('x')"):
            with self.subTest(error=error):
                done = self.child(["-c", driver.format(str(HERE), error)], json.dumps(payload))
                self.assertIn('"deny"', done.stdout)
                self.assertEqual(self.rows()[-1]["guard"], "block_route_tightened_merge")

    def test_the_preclose_guard_names_itself(self) -> None:
        driver = ("import sys; sys.path.insert(0, {!r})\n"
                  "import block_missing_preclose_inspection as hook\n"
                  "hook.decide_targets = lambda *a, **k: ('Blocked: x', None)\nhook.main()")
        payload = {**PAYLOAD, "tool_input": {"command": "gh pr merge 9 --repo acme/app --squash"}}
        done = self.child(["-c", driver.format(str(HERE))], json.dumps(payload))
        self.assertIn('"deny"', done.stdout, done.stderr)
        self.assertEqual(self.rows()[-1]["guard"], "block_missing_preclose_inspection")

    def test_the_codex_gate_names_the_rule_that_refused(self) -> None:
        for command, name in (
                ("npm install x", "gate_codex_tool"),
                ("true && kubectl delete ns/foo", "lane3_cloud_cli_policy"),
                ("gh issue comment 1 --repo acme/app --body '## AE — F1'", "deny_lane3_ae_self_post")):
            with self.subTest(command=command):
                self.guard("gate_codex_tool", {**PAYLOAD, "tool_input": {"command": command}}, LANE="3")
                self.assertEqual(self.rows()[-1]["guard"], name)


#: Guards that must keep allowing an ordinary call when a shared module is broken.
IMPORT_AT_REFUSAL = (
    "auto_ae_toggle", "block_blind_repeat", "block_closing_keywords", "block_unchecked_push",
    "deny_cross_session_contact", "deny_foreground_slot", "deny_retired_belt_sweep", "precheck_gate",
    "precheck_lint", "precheck_store_guard", "require_html_gmail_draft", "worktree_busy_guard")


class TheModuleIsMissing(Child):
    def test_twelve_guards_still_allow_an_ordinary_call(self) -> None:
        tools = self.tmp / "forge" / "tools"
        shutil.copytree(ROOT / "tools", tools, ignore=shutil.ignore_patterns("__pycache__", "test_*"))
        (tools / "hooks" / "refusal_record.py").unlink()
        files = {p["name"]: p["file"] for p in guards()}
        for name in IMPORT_AT_REFUSAL:
            with self.subTest(guard=name):
                done = self.child([str(tools.parent / files[name])],
                                  json.dumps({**PAYLOAD, "cwd": str(self.cwd)}), LANE="1")
                self.assertEqual((done.returncode, done.stderr), (0, ""))
                self.assertNotIn('"deny"', done.stdout)


# ---------------------------------------------------------------------------
# The source check.

def guards() -> list[dict]:
    """Every hook piece wired to PreToolUse or Stop, or with no wiring listed
    (`gate_codex_tool`, which Codex starts)."""
    found = []
    for side in ("core", "operator"):
        with open(ROOT / "tools" / "registry" / f"pieces.{side}.toml", "rb") as handle:
            for piece in tomllib.load(handle)["piece"]:
                events = {w["event"] for w in piece.get("wiring", [])}
                if piece["kind"] == "hook" and (not events or events & {"PreToolUse", "Stop"}):
                    found.append(piece)
    return found


#: The one script that applies other guards' rules, and whose names it uses.
NAMES = {"gate_codex_tool": {"gate_codex_tool", "lane3_cloud_cli_policy", "deny_lane3_ae_self_post"}}
EMPTY = {"print('{}')", "print(json.dumps({}))"}
#: What a guard may hand `emit` as the call it answered: its parsed stdin.
PAYLOADS = {"payload", "data", "watchdog.payload", "self.payload", "seen.get('payload')"}
#: Guards with one answer given before stdin parsed, so with no payload to pass.
NO_PAYLOAD = {"block_raw_board_scan": 1, "block_stale_script_execution": 1,
              "deny_advisory_subagent_gh_writes": 1, "enforce_belt_arming": 1, "guard_gh_rest_budget": 1,
              "lane3_codex_write_guard": 2}


def _is_emit(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and ast.unparse(node.func) == "refusal_record.emit"


def _exits_zero(value: ast.AST | None, functions: dict[str, ast.AST]) -> bool:
    """Nothing, a literal 0, or a call of this file's function that returns only those."""
    if value is None or isinstance(value, ast.Constant) and value.value in (0, None):
        return True
    called = functions.get(ast.unparse(value.func)) if isinstance(value, ast.Call) else None
    if called is None:
        return False
    rest = {k: v for k, v in functions.items() if v is not called}
    nested = {id(n) for f in ast.walk(called) if isinstance(f, ast.FunctionDef) and f is not called
              for n in ast.walk(f)}
    return all(_exits_zero(r.value, rest) for r in ast.walk(called)
               if isinstance(r, ast.Return) and id(r) not in nested)


def printing_helpers(tree: ast.AST) -> dict[str, tuple[int | None, int | None]]:
    """Each function that calls `emit`, and which of its parameters it passes on
    as the guard and as the payload."""
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            names = [a.arg for a in node.args.args]
            for call in ast.walk(node):
                if _is_emit(call):
                    given = [ast.unparse(a) for a in call.args[:2]] + ["", ""]
                    found[node.name] = tuple(names.index(g) if g in names else None for g in given[:2])
    return found


def _helper_calls(tree: ast.AST, helpers: dict, own: dict) -> dict[str, tuple]:
    """Every spelling under which this file can call a printing helper, and where
    that helper takes the guard and the payload. Another guard's helper with no
    guard parameter gives -1: it can only record the other guard's name."""
    def other(at: tuple) -> tuple:
        return (-1 if at[0] is None else at[0], at[1])
    names = {"refusal_record.emit": (0, 1), **own}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names |= {f"{alias.asname or alias.name}.{h}": other(at)
                          for h, at in helpers.get(alias.name, {}).items()}
        elif isinstance(node, ast.ImportFrom):
            theirs = helpers.get(node.module or "", {})
            names |= {a.asname or a.name: other(theirs[a.name]) for a in node.names if a.name in theirs}
    return names


def source_problems(source: str, piece: str, helpers: dict[str, set[str]]) -> list[str]:
    """Each way this guard could answer without a record, or under a wrong name."""
    tree = ast.parse(source)
    own = printing_helpers(tree)
    callers = _helper_calls(tree, helpers, own)
    allowed = NAMES.get(piece, {piece})
    out: list[str] = []
    called = {id(n.func): n for n in ast.walk(tree) if isinstance(n, ast.Call)}
    helper_params: set[int] = set()
    functions = {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    unparsed = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and own.get(node.name, (None,))[0] is not None:
            first = node.args.args[own[node.name][0]].arg
            helper_params |= {id(c.args[0]) for c in ast.walk(node)
                              if _is_emit(c) and c.args and ast.unparse(c.args[0]) == first}

    def name_ok(arg: ast.AST | None) -> bool:
        if isinstance(arg, ast.Constant):
            return arg.value in allowed
        return id(arg) in helper_params

    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        text = ast.unparse(node) if isinstance(node, (ast.Name, ast.Attribute, ast.Call)) else ""
        if isinstance(node, ast.Name) and node.id == "print":
            call = called.get(id(node))
            to_stderr = call is not None and any(
                k.arg == "file" and ast.unparse(k.value) == "sys.stderr" for k in call.keywords)
            if not to_stderr and (call is None or ast.unparse(call) not in EMPTY):
                out.append(f"{line}: prints an answer without refusal_record.emit")
        elif text in ("sys.stdout", "sys.__stdout__", "os.write"):
            out.append(f"{line}: uses {text}")
        elif isinstance(node, ast.ImportFrom) and (
                node.module == "refusal_record"
                or node.module == "sys" and any(a.name == "stdout" for a in node.names)):
            out.append(f"{line}: imports from {node.module}")
        elif isinstance(node, ast.Import) and any(a.name == "refusal_record" and a.asname for a in node.names):
            out.append(f"{line}: renames refusal_record")
        elif text.startswith("refusal_record.") and isinstance(node, ast.Attribute):
            if text != "refusal_record.emit" or id(node) not in called:
                out.append(f"{line}: uses {text} other than by calling emit")
        if isinstance(node, ast.Call):
            func = ast.unparse(node.func)
            if func.split(".")[-1] in ("exit", "_exit", "quit", "SystemExit") and not all(
                    _exits_zero(a, functions) for a in node.args):
                out.append(f"{line}: exits with something other than 0")
            guard_at, payload_at = callers.get(func, (None, None))
            if payload_at is not None:
                given = ast.unparse(node.args[payload_at]) if len(node.args) > payload_at else ""
                unparsed += given == "None"
                if given not in PAYLOADS and not (given == "None" and piece in NO_PAYLOAD):
                    out.append(f"{line}: {func} is not given the call's payload")
            if guard_at is not None and (guard_at < 0 or not name_ok(
                    node.args[guard_at] if len(node.args) > guard_at else None)):
                out.append(f"{line}: {func} does not record this guard's own name")
            if func.split(".")[-1] == "Watchdog" and not name_ok(
                    next((k.value for k in node.keywords if k.arg == "guard"), None)):
                out.append(f"{line}: Watchdog is not given this guard's own name")
    if unparsed > NO_PAYLOAD.get(piece, 0):
        out.append(f"{unparsed} answers are given no payload")
    return out


class EveryGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.sources = {p["name"]: (ROOT / p["file"]).read_text(encoding="utf-8") for p in guards()}
        self.helpers = {name: printing_helpers(ast.parse(s)) for name, s in self.sources.items()}

    def test_every_guard_answers_through_emit_under_its_own_name(self) -> None:
        self.assertGreaterEqual(len(self.sources), 45)
        for name, source in self.sources.items():
            with self.subTest(guard=name):
                self.assertEqual(source_problems(source, name, self.helpers), [])
                self.assertIn("refusal_record.emit(", source)

    def test_a_guard_is_named_after_its_file(self) -> None:
        for piece in guards():
            self.assertEqual(piece["name"], Path(piece["file"]).stem)

    def test_a_planted_guard_is_refused(self) -> None:
        for body in (
                'print(json.dumps({"decision": "block"}))',
                "say = print",
                "json.dump({}, sys.stdout)",
                'sys.stdout.write("{}")',
                'os.write(1, b"{}")',
                "from sys import stdout",
                "sys.exit(2)",
                "raise SystemExit(2)",
                "return 2",
                "return 2 if payload else 0",
                "sys.exit(2 if payload else 0)",
                "rc = 2; return rc",
                "BLOCK = 2; sys.exit(BLOCK)",
                "return deny()\ndef deny():\n    return 2",
                "return deny(2)\ndef deny(rc):\n    return rc",
                "BLOCK: int = 2; sys.exit(BLOCK)",
                "quit(2)",
                'gate._emit(payload, "deny", "r")',
                '_deny(None, "r")\ndef _deny(payload, r):\n    refusal_record.emit("planted", payload, r)',
                'refusal_record.emit("planted", None, out)',
                'refusal_record.emit("planted", other, out)',
                'pre._deny("planted", None, "r")',
                "from refusal_record import emit",
                "import refusal_record as r",
                "say = refusal_record.emit",
                'refusal_record.emit("batch_gate", payload, out)',
                "refusal_record.emit(name, payload, out)",
                "refusal_record._record(1, 2, 3)",
                'pre._deny("block_missing_preclose_inspection", payload, "r")',
                'preclose_deny("batch_gate", payload, "r")',
                "hook_watchdog.Watchdog(1, f)",
                'hook_watchdog.Watchdog(1, f, guard="batch_gate")'):
            with self.subTest(body=body):
                self.assertNotEqual(source_problems(self.planted(body), "planted", self.helpers), [])

    def test_a_planted_guard_that_answers_through_emit_passes(self) -> None:
        for body in ('refusal_record.emit("planted", payload, out)', 'print("{}")',
                     "print(json.dumps({}))", 'print("note", file=sys.stderr)', "sys.exit(0)", "return 0",
                     "return deny()\ndef deny():\n    return 0",
                     'pre._deny("planted", payload, "r")',
                     'hook_watchdog.Watchdog(1, f, guard="planted")'):
            with self.subTest(body=body):
                self.assertEqual(source_problems(self.planted(body), "planted", self.helpers), [])

    @staticmethod
    def planted(body: str) -> str:
        return ("import batch_gate as gate\nimport block_missing_preclose_inspection as pre\n"
                "from block_missing_preclose_inspection import _deny as preclose_deny\n"
                f"def main():\n    {body}\nsys.exit(main())\n")


if __name__ == "__main__":
    unittest.main()
