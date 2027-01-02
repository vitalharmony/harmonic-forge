#!/usr/bin/env python3
"""Tests for the Forge lane hook set and its builder (harmonic-forge#1307).

Hermetic: the set is validated against THIS checkout (`forge_root`) and rendered
under a fixture HOME, never the operator's (harmonic-forge#1526: `OP` is the
operator-layout spelling). Every CLI run pins `XDG_CONFIG_HOME` to the
fixture HOME's `.config`, so the overlay declaration it reads is the fixture's,
never the operator's `instance.toml` (harmonic-forge#1525). The launcher half (the set reaches every Claude
lane as one `--settings`) is `test_lane_launchers.py`'s LaneHookSet class.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "onboard"))
import lane_hookset as hs
import required_hooks as rh

SET_FILE = HERE / "lane_hooks.json"
OVERLAY_FILE = HERE / "lane_hooks.operator.json"
F61AC37 = HERE / "testdata" / "lane_hooks_f61ac37_tuples.json"
# The six operator hooks that left the core set for the overlay (harmonic-forge#1525).
SIX = {"belt_wakeup.py", "enforce_belt_arming.py", "deny_retired_belt_sweep.py",
       "grant_loop_override.py", "gate_feedback_memory_write.py", "memory_fold_notice.py"}
SNAPSHOT = HERE / "testdata" / "hrse2_hooks_snapshot.json"
POLICY = HERE / "policies" / "claude-lane3.json"
# An ask rule no other source carries: a policy fixture holds it beside the
# committed policy's lists, so no test assumes the policy asks for nothing.
EXTRA_ASK = "WebFetch"


def _policy_with_extra_ask() -> dict:
    """The committed Lane 3 policy plus one unrelated ask rule."""
    policy = json.loads(POLICY.read_text(encoding="utf-8"))
    perms = policy.setdefault("permissions", {})
    perms["ask"] = list(perms.get("ask", [])) + [EXTRA_ASK]
    return policy


def _union(set_ask: list[str], policy_perms: dict) -> dict:
    """The permissions `build` emits: the set's ask list, then the policy's
    ask entries it lacks; every other policy key as the policy holds it."""
    ask = set_ask + [e for e in policy_perms.get("ask", []) if e not in set_ask]
    return {**policy_perms, "ask": ask}

# The plan's class A: each returns before deciding when LANE is unset.
CLASS_A = {
    "block_lane2_status_claims.py", "deny_lane3_ae_self_post.py", "require_ci_plan.py",
    "grant_ci_plan_override.py", "grant_loop_override.py", "tasklist_hold.py",
    "record_tasklist_post.py", "tier_model_trigger_check.py",
    "memory_fold_notice.py", "lane_launch_notice.py",
    "deny_foreground_slot.py", "yield_to_operator.py", "reconcile_tasklist.py",
}


OP = "${HOME}/harmonic-forge"


def _set(prefix: str | None = None) -> dict:
    data = json.loads(SET_FILE.read_text(encoding="utf-8"))
    return data if prefix is None else hs.render(data, prefix)


def _effective() -> dict:
    """The operator's lane set (core plus overlay), rendered under a HOME whose
    `harmonic-forge` links this checkout: the operator layout (#1526)."""
    with tempfile.TemporaryDirectory() as home:
        (Path(home) / "harmonic-forge").symlink_to(ROOT)
        with mock.patch.dict(os.environ, {"HOME": home}):
            return hs.load_effective(SET_FILE, "operator", forge_root=ROOT)


def _tuple_key(t: list) -> tuple:
    return t[0], t[1] or "", t[2], t[3] or 0


def _tuples(data: dict) -> list:
    """The (event, matcher, command, timeout) multiset, sorted."""
    return sorted(([e, m, h["command"], h.get("timeout")] for e, m, h in hs.handlers(data["hooks"])),
                  key=_tuple_key)


def _named(data: dict) -> set[str]:
    return {s for _e, _m, h in hs.handlers(data["hooks"]) for s in hs.SCRIPT_RE.findall(h["command"])}


class _Tmp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def write(self, name: str, data) -> Path:
        path = self.tmp / name
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return path

    def fixture_home(self) -> Path:
        home = self.tmp / "home"
        if not (home / "harmonic-forge" / "tools").exists():
            (home / "harmonic-forge").mkdir(parents=True)
            (home / "harmonic-forge" / "tools").symlink_to(ROOT / "tools")
        return home

    def build(self, data, **kw) -> dict:
        path = self.write("set.json", data)
        kw.setdefault("overlay", "none")
        with mock.patch.dict(os.environ, {"HOME": str(self.fixture_home())}):
            return hs.build(path, ROOT, "test", **kw)

    def rendered(self) -> dict:
        """The core set as `build` renders it under the fixture HOME."""
        with mock.patch.dict(os.environ, {"HOME": str(self.fixture_home())}):
            return _set(hs.spelling(ROOT))

    def declare(self, text: str | None) -> Path:
        """Write the fixture HOME's instance.toml (None: no file) and return
        its path. The CLI env from `cli_env` reads exactly this file."""
        path = self.fixture_home() / ".config" / "harmonic-forge" / "instance.toml"
        if path.exists():
            path.unlink()
        if text is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return path

    def cli_env(self) -> dict:
        home = self.fixture_home()
        return dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"))

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        root = ("--forge-root", str(ROOT), "--forge-root-source", "test") if args[0] == "build" else ()
        return subprocess.run([sys.executable, "-I", "-E", str(HERE / "lane_hookset.py"), *args, *root],
                              capture_output=True, text=True, env=self.cli_env(), timeout=60)


class Build(_Tmp):

    def test_the_committed_set_validates_against_this_checkout(self):
        hs.validate(_set(), forge_root=ROOT)

    def test_build_emits_only_the_disable_flag_and_hooks(self):
        value = self.build(_set())
        self.assertEqual(list(value), ["disableAllHooks", "hooks", "permissions"])
        self.assertEqual(value["permissions"], {"ask": ["REPL"]})
        self.assertIs(value["disableAllHooks"], False)
        self.assertEqual(value["hooks"], self.rendered()["hooks"])

    def test_a_missing_set_refuses(self):
        with self.assertRaisesRegex(hs.SetError, "missing"):
            hs.build(self.tmp / "absent.json", ROOT, "test", overlay="none")

    def test_an_empty_set_refuses(self):
        for data in ("", "{}", "[]"):
            with self.subTest(data=data), self.assertRaises(hs.SetError):
                self.build(data)
        empty = {**_set(), "hooks": {}, "lane_only": []}
        with self.assertRaisesRegex(hs.SetError, "empty"):
            self.build(empty)

    def test_a_set_with_no_handler_refuses(self):
        data = {**_set(), "lane_only": [], "hooks": {"Stop": [{"hooks": []}]}}
        with self.assertRaisesRegex(hs.SetError, "no handler"):
            self.build(data)

    def test_each_schema_violation_refuses(self):
        def event_not_a_list(d): d["hooks"]["Stop"] = "oops"
        def block_without_hooks(d): d["hooks"]["Stop"][0].pop("hooks")
        def handler_without_command(d): d["hooks"]["Stop"][0]["hooks"][0].pop("command")
        def type_not_command(d): d["hooks"]["Stop"][0]["hooks"][0]["type"] = "prompt"
        def non_integer_timeout(d): d["hooks"]["Stop"][0]["hooks"][0]["timeout"] = "10"
        def bool_timeout(d): d["hooks"]["Stop"][0]["hooks"][0]["timeout"] = True
        def zero_timeout(d): d["hooks"]["Stop"][0]["hooks"][0]["timeout"] = 0
        def uncompilable_matcher(d): d["hooks"]["PreToolUse"][0]["matcher"] = "Bash("
        def non_string_matcher(d): d["hooks"]["PreToolUse"][0]["matcher"] = 3
        def unknown_event(d): d["hooks"]["Stopp"] = d["hooks"].pop("Stop")
        def unknown_top_level_key(d): d["extra"] = 1
        # harmonic-forge#1643: a set's `permissions` holds only `ask`.
        def permissions_allow(d): d["permissions"] = {"allow": ["Bash(*)"]}
        def permissions_deny(d): d["permissions"] = {"deny": ["X"]}
        def permissions_unknown_key(d): d["permissions"] = {"ask": ["REPL"], "defaultMode": "auto"}
        def unknown_handler_key(d): d["hooks"]["Stop"][0]["hooks"][0]["async"] = True
        def on_failure(value):
            def mutate(d): d["hooks"]["PreToolUse"][0]["hooks"][0]["onFailure"] = value
            mutate.__name__ = f"bad_on_failure_{value!r}"
            return mutate
        def unknown_block_key(d): d["hooks"]["Stop"][0]["extra"] = 1
        def schema_two(d): d["schema"] = 2
        def lane_only_stale(d): d["lane_only"].append("no_such_hook.py")
        # Each violation is pinned to the check that names it, so a check that
        # only a later one happens to back up still shows as removed.
        for mutate, reason in ((event_not_a_list, "must be a non-empty list"),
                               (block_without_hooks, "a block must be"),
                               (handler_without_command, "has no command"),
                               (type_not_command, "type is not"),
                               (non_integer_timeout, "not a positive integer"),
                               (bool_timeout, "not a positive integer"),
                               (zero_timeout, "not a positive integer"),
                               (uncompilable_matcher, "does not compile"),
                               (non_string_matcher, "matcher is not a string"),
                               (unknown_event, "unknown hook event"),
                               (unknown_top_level_key, "unknown top-level"),
                               (permissions_allow, "never carries allow or deny"),
                               (permissions_deny, "never carries allow or deny"),
                               (permissions_unknown_key, "never carries allow or deny"),
                               (unknown_handler_key, "a handler must be"),
                               # harmonic-forge#1608: only "block"; "continue" relaxes a guard.
                               (on_failure("continue"), "onFailure"),
                               (on_failure(""), "onFailure"),
                               (on_failure(True), "onFailure"),
                               (on_failure(None), "onFailure"),
                               (unknown_block_key, "a block must be"),
                               (schema_two, "schema"),
                               (lane_only_stale, "lane_only")):
            with self.subTest(mutate=mutate.__name__):
                data = _set()
                mutate(data)
                with self.assertRaisesRegex(hs.SetError, reason):
                    self.build(data)

    def test_a_pre_tool_use_handler_without_on_failure_refuses(self):
        # harmonic-forge#1608 P5: the key must be present, not only valid when present.
        data = _set()
        handler = data["hooks"]["PreToolUse"][0]["hooks"][0]
        self.assertEqual(handler.pop("onFailure"), "block")
        with self.assertRaisesRegex(hs.SetError, "onFailure"):
            self.build(data)

    def test_a_non_pre_tool_use_handler_needs_no_on_failure(self):
        data = _set()
        self.assertNotIn("onFailure", data["hooks"]["Stop"][0]["hooks"][0])
        self.build(data)

    def test_disable_all_hooks_must_be_declared_false(self):
        for value in ("absent", True, 0, None):
            with self.subTest(value=value):
                data = _set()
                if value == "absent":
                    del data["disableAllHooks"]
                else:
                    data["disableAllHooks"] = value
                with self.assertRaisesRegex(hs.SetError, "disableAllHooks"):
                    self.build(data)

    def test_an_unresolvable_script_refuses(self):
        data = _set()
        data["hooks"]["Stop"][0]["hooks"][0]["command"] = (
            'f="@FORGE_ROOT@/tools/hooks/no_such_hook.py"; [ -f "$f" ] && python3 "$f" || true')
        with self.assertRaisesRegex(hs.SetError, "do not exist under forge root"):
            self.build(data)
        with self.assertRaisesRegex(hs.SetError, "do not exist"):
            hs.validate(data, forge_root=ROOT)

    def test_a_root_without_the_scripts_refuses(self):
        """Each script is checked under the forge root, never under HOME."""
        (self.tmp / "bare" / "tools" / "hooks").mkdir(parents=True)
        with self.assertRaisesRegex(hs.SetError, "from test.*do not exist under forge root"):
            hs.build(self.write("set.json", _set()), self.tmp / "bare", "test", overlay="none")

    def test_build_refuses_an_unmatched_command(self):
        """Change 4: a command the platform-path pattern does not match is never
        existence-checked, and a guarded form then fails open at runtime."""
        for command in ('python3 "${HOME}/harmonic-forge/tools/hooks/batch_gate.py"',
                        'python3 "$HOME/harmonic-forge/tools/hooks/batch_gate.py"',
                        'python3 "${CLAUDE_PROJECT_DIR}/tools/hooks/batch_gate.py"',
                        'python3 "/abs/tools/hooks/batch_gate.py"', "echo hi",
                        'python3 "@FORGE_ROOT@/tools/hooks/batch_gate.py" "$HOME/x"'):
            with self.subTest(command=command):
                data = _set()
                data["hooks"]["PreToolUse"][0]["hooks"][3]["command"] = command
                with self.assertRaisesRegex(hs.SetError, "as @FORGE_ROOT@/tools/hooks/"):
                    self.build(data)

    def test_no_set_command_uses_the_project_dir(self):
        overlay = json.loads(OVERLAY_FILE.read_text(encoding="utf-8"))
        for data in (_set(), overlay):
            for _e, _m, handler in hs.handlers(data["hooks"]):
                self.assertNotIn("HOME", handler["command"])
                self.assertRegex(handler["command"], r"@FORGE_ROOT@/tools/(hooks/|gh/block_closing_keywords\.py)")

    def test_the_core_set_holds_65_entries(self):
        # +1: TaskCreate tasklist_hold (harmonic-forge#1477); +1: UserPromptSubmit
        # surface_dry_run_failures (harmonic-forge#1544); -9: the operator
        # overlay (harmonic-forge#1525); +1: PreToolUse worktree_busy_guard
        # (harmonic-forge#1560); +1: SessionStart tmp_pressure_notice
        # (harmonic-forge#1656); +1: UserPromptSubmit grant_reference
        # (harmonic-forge#1775); +1: UserPromptSubmit prompt_marker (harmonic-forge#1770);
        # +2: SessionStart role_digest on compact and on startup|resume|clear|fork
        # (harmonic-forge#1776); -2: the Stop downshift reminder and the PostToolUse
        # gate-readiness sweep reminder (harmonic-forge#1777); +1: UserPromptSubmit
        # provenance_prompt and +2: PostToolUse and PostToolUseFailure
        # record_provenance (harmonic-forge#1293); +1: PreToolUse precheck_lint
        # (harmonic-forge#1292); +2: UserPromptSubmit and SessionStart start_gate
        # (harmonic-forge#1835); +1: Stop require_local_times (harmonic-forge#1951); +1:
        # PostToolUse batch_preflight (harmonic-forge#2134); +2: PreToolUse
        # deny_foreground_slot and PostToolBatch yield_to_operator (harmonic-forge#2140); +1:
        # UserPromptSubmit reconcile_tasklist (harmonic-forge#2141); +3: block_closing_keywords,
        # enforce_gate_ci_on_raw_post and batch_consume (harmonic-forge#2216); +3: PreToolUse
        # guard_gh_rest_budget, block_unchecked_push and afk_defer (harmonic-forge#2206)
        self.assertEqual(sum(1 for _ in hs.handlers(_set()["hooks"])), 68)

    def test_the_effective_operator_set_holds_78_entries(self):
        # +1: PostToolUse CronList enforce_belt_arming (harmonic-forge#1843); -2: the
        # downshift and gate-readiness sweep reminders (harmonic-forge#1777); +3:
        # provenance_prompt and record_provenance (harmonic-forge#1293); +1:
        # precheck_lint (harmonic-forge#1292); +2: start_gate (harmonic-forge#1835); +1: Stop
        # require_local_times (harmonic-forge#1951); +1: PostToolUse batch_preflight
        # (harmonic-forge#2134); +2: deny_foreground_slot and yield_to_operator
        # (harmonic-forge#2140); +1: reconcile_tasklist (harmonic-forge#2141); +3: the
        # protections of harmonic-forge#2216; +3: the hooks of harmonic-forge#2206
        self.assertEqual(sum(1 for _ in hs.handlers(_effective()["hooks"])), 78)


# harmonic-forge#1613: the only form that lets a crash reach `onFailure`. Matched
# whole, so any wrapper around it (`|| true`, `|| :`, `; exit 0`) counts as guarded.
PLAIN_FORM = re.compile(
    r'python3 "(\$\{HOME\}/harmonic-forge|@FORGE_ROOT@)/tools/(hooks/[A-Za-z0-9_]+|gh/block_closing_keywords)\.py"')
# The PreToolUse hooks still wired as `[ -f … ] && … || true`, with their handler
# count across the three files.
STILL_GUARDED = {
    "precheck_lint.py": 2, "worktree_busy_guard.py": 2, "block_blind_repeat.py": 2,
    "require_ci_plan.py": 2, "gate_feedback_memory_write.py": 2, "afk_defer.py": 2,
    "enforce_belt_arming.py": 2, "auto_ae_toggle.py": 2, "deny_retired_belt_sweep.py": 2,
}
# harmonic-forge#1292: settings.json and the lane set each gain precheck_lint.py,
# in addition to block_unbounded_poll.py (retired only by harmonic-forge#1922).
PRE_TOOL_USE_FILES = {ROOT / ".claude" / "settings.json": 31, SET_FILE: 36, OVERLAY_FILE: 3}  # +1 set, harmonic-forge#2140; +2 set, #2216; +3 set, #2206


class OnFailure(_Tmp):
    """harmonic-forge#1608: every PreToolUse handler forge registers fails
    closed (`"onFailure": "block"`), and the set validator takes no other value."""

    # Test Case 1 (AC1)
    def test_every_tracked_pre_tool_use_handler_blocks_on_failure(self):
        for path, count in PRE_TOOL_USE_FILES.items():
            with self.subTest(path=path.name):
                data = json.loads(path.read_text(encoding="utf-8"))
                handlers = [h for block in data["hooks"]["PreToolUse"] for h in block["hooks"]]
                self.assertEqual(len(handlers), count)
                for handler in handlers:
                    self.assertEqual(handler.get("onFailure"), "block", handler)

    def test_only_the_documented_hooks_hide_a_crash_behind_the_guard(self):
        """harmonic-forge#1613: a command that is not exactly PLAIN_FORM can turn
        a crash into an allow, so each such PreToolUse hook is listed, with its
        reason, in docs/hook-lockout-recovery.md. A new one fails here."""
        found = Counter()
        for path in PRE_TOOL_USE_FILES:
            data = json.loads(path.read_text(encoding="utf-8"))
            for block in data["hooks"]["PreToolUse"]:
                for h in block["hooks"]:
                    if not PLAIN_FORM.fullmatch(h["command"]):
                        found.update(hs.SCRIPT_RE.findall(h["command"]) or [h["command"]])
        self.assertEqual(found, STILL_GUARDED)
        doc = (ROOT / "docs" / "hook-lockout-recovery.md").read_text(encoding="utf-8")
        for script, count in STILL_GUARDED.items():
            with self.subTest(script=script):
                self.assertIn(f"| `{script}` | {count} |", doc)

    def test_no_other_event_carries_on_failure(self):
        for path in PRE_TOOL_USE_FILES:
            data = json.loads(path.read_text(encoding="utf-8"))
            for event, blocks in data["hooks"].items():
                if event == "PreToolUse":
                    continue
                for block in blocks:
                    for handler in block["hooks"]:
                        with self.subTest(path=path.name, event=event):
                            self.assertNotIn("onFailure", handler)

    # Test Case 2 (AC2), accept half; the refusals are in the schema table.
    def test_block_is_accepted_on_any_handler(self):
        data = _set()
        data["hooks"]["Stop"][0]["hooks"][0]["onFailure"] = "block"
        self.build(data)

    # Test Case 3 (AC3)
    def test_the_built_operator_value_blocks_on_failure_on_every_pre_tool_use_handler(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.fixture_home())}):
            value = hs.build(SET_FILE, ROOT, "test", overlay="operator")
        handlers = [h for block in value["hooks"]["PreToolUse"] for h in block["hooks"]]
        self.assertEqual(len(handlers), 36 + 3)  # +1 precheck_lint, harmonic-forge#1292; +1 deny_foreground_slot, harmonic-forge#2140
        for handler in handlers:
            self.assertEqual(handler.get("onFailure"), "block", handler)


class Protections(_Tmp):
    """harmonic-forge#2216: a protection that applies to a lane is in the core
    set itself, whatever a repo's or the user's own settings also wire."""

    @staticmethod
    def _rewire(script: str, event: str, matcher: str | None) -> dict:
        """The core set with `script` taken out of `event`, then registered
        there again under `matcher` unless that is None."""
        hooks = _set()["hooks"]
        moved = []
        for block in hooks[event]:
            moved += [h for h in block["hooks"] if f"/{script}" in h["command"]]
            block["hooks"] = [h for h in block["hooks"] if f"/{script}" not in h["command"]]
        if matcher is not None:
            hooks[event].append({"matcher": matcher, "hooks": moved})
        return hooks

    def test_the_core_set_wires_every_lane_protection(self):
        self.assertGreater(len(rh.LANE_PROTECTIONS), 0)
        self.assertEqual(rh.required_hook_gaps(_set()["hooks"], rh.LANE_PROTECTIONS), [])

    def test_removing_any_protection_is_named(self):
        for script, event, _tools in rh.LANE_PROTECTIONS:
            with self.subTest(script=script, event=event):
                self.assertEqual(
                    rh.required_hook_gaps(self._rewire(script, event, None), rh.LANE_PROTECTIONS),
                    [f"{script} (not registered under {event})"])

    def test_a_protection_whose_matcher_loses_a_tool_is_named(self):
        for script, event, tools in rh.LANE_PROTECTIONS:
            for tool in tools or ():
                with self.subTest(script=script, event=event, tool=tool):
                    kept = "|".join(t for t in tools if t != tool) or "NoSuchTool"
                    self.assertEqual(
                        rh.required_hook_gaps(self._rewire(script, event, kept), rh.LANE_PROTECTIONS),
                        [f"{script} (under {event}, matcher does not cover {tool})"])

    def test_the_two_lists_hold_the_21_approved_protections(self):
        # By name: a count would accept one protection swapped for another hook.
        self.assertEqual({f"{s}/{e}" for s, e, _t in rh.LANE_PROTECTIONS}, {
            "auto_ae_toggle.py/PreToolUse", "auto_ae_toggle.py/UserPromptSubmit",
            "batch_consume.py/PostToolUse", "batch_gate.py/PreToolUse",
            "block_closing_keywords.py/PreToolUse", "block_data_migration_close.py/PreToolUse",
            "block_gate_and_write_same_command.py/PreToolUse", "block_irreversible_ops.py/PreToolUse",
            "block_lane1_status_claims.py/PreToolUse", "block_lane2_status_claims.py/PreToolUse",
            "block_missing_preclose_inspection.py/PreToolUse", "block_route_tightened_merge.py/PreToolUse",
            "block_undetermined_phase_close.py/PreToolUse", "deny_cross_session_contact.py/PreToolUse",
            "deny_lane3_ae_self_post.py/PreToolUse", "enforce_gate_ci_on_raw_post.py/PreToolUse",
            "lane3_cloud_cli_policy.py/PreToolUse", "precheck_gate.py/PreToolUse",
            "precheck_store_guard.py/PreToolUse"})
        self.assertEqual(set(rh.NOT_IN_THE_LANE_SET), {
            "deny_advisory_subagent_gh_writes.py", "gate_codex_tool.py", "lane3_codex_write_guard.py"})

    def test_the_ones_left_out_exist_and_give_a_reason(self):
        for script, reason in rh.NOT_IN_THE_LANE_SET.items():
            with self.subTest(script=script):
                self.assertTrue((ROOT / "tools" / "hooks" / script).is_file())
                self.assertTrue(reason)
                self.assertNotIn(script, _named(_set()))

    def test_only_the_one_script_outside_the_hooks_folder_is_accepted(self):
        name = "tools/gh/block_closing_keywords.py"
        self.assertEqual(hs.stored_paths(f'python3 "@FORGE_ROOT@/{name}"'), [name])
        for other in ("tools/gh/other.py", "tools/gh/gate_ci.py", "tools/gh/block_closing_keywords_py"):
            with self.subTest(other=other), self.assertRaises(hs.SetError):
                hs.stored_paths(f'python3 "@FORGE_ROOT@/{other}"')

    def test_a_missing_script_outside_the_hooks_folder_refuses_the_build(self):
        root = self.tmp / "forge-x"
        shutil.copytree(ROOT / "tools" / "hooks", root / "tools" / "hooks",
                        ignore=shutil.ignore_patterns("__pycache__"))
        with self.assertRaisesRegex(hs.SetError, "block_closing_keywords.py"):
            hs.build(SET_FILE, root, "test", overlay="none")


class Policy(_Tmp):

    def install(self, content: bytes, digest: str | None = None) -> tuple[Path, Path]:
        policy = self.tmp / "claude-lane3.json"
        policy.write_bytes(content)
        manifest = self.write("manifest.json", {
            "policy_sha256": digest or hashlib.sha256(content).hexdigest()})
        return policy, manifest

    def test_the_policy_and_the_set_merge_into_one_object(self):
        policy_data = _policy_with_extra_ask()
        policy, manifest = self.install(json.dumps(policy_data).encode())
        value = self.build(_set(), policy=policy, manifest=manifest)
        self.assertEqual(value["permissions"], _union(["REPL"], policy_data["permissions"]))
        self.assertEqual(value["permissions"]["ask"][0], "REPL")
        self.assertIn(EXTRA_ASK, value["permissions"]["ask"])
        self.assertEqual(value["hooks"], self.rendered()["hooks"])
        self.assertIs(value["disableAllHooks"], False)

    def test_a_key_in_both_sources_refuses(self):
        for key in ("hooks", "disableAllHooks"):
            with self.subTest(key=key):
                policy, manifest = self.install(json.dumps({key: {}, "permissions": {}}).encode())
                with self.assertRaisesRegex(hs.SetError, "only the set may declare"):
                    self.build(_set(), policy=policy, manifest=manifest)
        data = _set()
        data["permissions"] = {"allow": []}
        policy, manifest = self.install(POLICY.read_bytes())
        with self.assertRaisesRegex(hs.SetError, "never carries allow or deny"):
            self.build(data, policy=policy, manifest=manifest)

    def test_a_policy_not_matching_its_manifest_refuses(self):
        policy, manifest = self.install(POLICY.read_bytes(), digest="0" * 64)
        with self.assertRaisesRegex(hs.SetError, "policy_sha256"):
            self.build(_set(), policy=policy, manifest=manifest)

    def test_a_policy_without_its_manifest_refuses(self):
        policy, _manifest = self.install(POLICY.read_bytes())
        with self.assertRaisesRegex(hs.SetError, "manifest"):
            self.build(_set(), policy=policy)

    def test_the_cli_prints_nothing_on_a_refusal(self):
        # The declaration is read before the set, so an undeclared fixture
        # refuses first (harmonic-forge#1525).
        self.declare(None)
        proc = self.cli("build", "--set", str(self.tmp / "absent.json"))
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")
        self.assertIn("not declared", proc.stderr)


class PermissionsUnion(_Tmp):
    """harmonic-forge#1643: every lane asks before each Code Mode `REPL`
    script. The set carries an `ask`-only `permissions`, and the Lane 3
    policy's lists are unioned into it rather than replacing it."""

    def install(self, policy: dict) -> tuple[Path, Path]:
        content = json.dumps(policy).encode()
        path = self.tmp / "claude-lane3.json"
        path.write_bytes(content)
        return path, self.write("manifest.json", {"policy_sha256": hashlib.sha256(content).hexdigest()})

    def assert_asks_for_repl(self, perms) -> None:
        """`perms["ask"]` is a list of rule strings holding `REPL`: a bare
        string `"REPL"` passes a membership check, so the type is asserted."""
        self.assertIsInstance(perms, dict)
        ask = perms.get("ask")
        self.assertIsInstance(ask, list)
        self.assertTrue(all(isinstance(e, str) for e in ask), ask)
        self.assertIn("REPL", ask)

    # TC1
    def test_repl_is_registered_in_the_set_and_the_project_settings(self):
        self.assert_asks_for_repl(json.loads(SET_FILE.read_text(encoding="utf-8"))["permissions"])
        settings = ROOT / ".claude" / "settings.json"
        self.assert_asks_for_repl(json.loads(settings.read_text(encoding="utf-8"))["permissions"])

    def test_tc1_refuses_an_ask_that_is_not_a_list_of_rules(self):
        """Cross-family finding 2: TC1's check fails a malformed ask list."""
        for perms in ({"ask": "REPL"}, {"ask": ["REPL", 3]}, {"ask": {"REPL": 1}}, {}, "REPL"):
            with self.subTest(perms=perms), self.assertRaises(AssertionError):
                self.assert_asks_for_repl(perms)

    # TC2
    def test_the_set_may_carry_only_a_distinct_ask_list(self):
        hs.validate(_set(), forge_root=ROOT)
        for perms in ({"allow": ["Bash(*)"]}, {"deny": ["X"]}, {"ask": ["REPL"], "allow": []},
                      {"ask": []}, {"ask": "REPL"}, {"ask": ["REPL", "REPL"]}, {"ask": [""]},
                      {"ask": [3]}, ["REPL"], None):
            with self.subTest(perms=perms):
                data = {**_set(), "permissions": perms}
                with self.assertRaisesRegex(hs.SetError, "never carries allow or deny"):
                    hs.validate(data, forge_root=ROOT)

    # TC3
    def test_with_no_policy_the_value_carries_only_the_set_ask(self):
        self.assertEqual(self.build(_set())["permissions"], {"ask": ["REPL"]})

    def test_the_committed_policy_keeps_every_entry_and_repl(self):
        """Cross-family finding 3: the fixture carries an unrelated ask rule
        beside the committed policy, and that rule survives the union."""
        policy_data = _policy_with_extra_ask()
        policy, manifest = self.install(policy_data)
        value = self.build(_set(), policy=policy, manifest=manifest)["permissions"]
        self.assertEqual(value, _union(["REPL"], policy_data["permissions"]))
        self.assertEqual(value["ask"][0], "REPL")
        self.assertIn(EXTRA_ASK, value["ask"])
        for name, entries in policy_data["permissions"].items():
            for entry in entries:
                self.assertIn(entry, value[name])

    def test_every_policy_list_is_unioned_set_entries_first(self):
        policy, manifest = self.install({"permissions": {"allow": ["A"], "deny": ["D"],
                                                         "ask": ["X", "REPL"]}})
        value = self.build(_set(), policy=policy, manifest=manifest)["permissions"]
        self.assertEqual(value, {"ask": ["REPL", "X"], "allow": ["A"], "deny": ["D"]})

    def test_a_set_without_permissions_takes_the_policy_lists(self):
        data = _set()
        del data["permissions"]
        policy, manifest = self.install({"permissions": {"allow": ["A"]}})
        self.assertEqual(self.build(data, policy=policy, manifest=manifest)["permissions"],
                         {"allow": ["A"]})
        self.assertNotIn("permissions", self.build(data))

    def test_a_policy_permissions_not_an_object_refuses(self):
        for perms in (["A"], "x", None):
            with self.subTest(perms=perms):
                policy, manifest = self.install({"permissions": perms})
                with self.assertRaisesRegex(hs.SetError, "policy permissions is not an object"):
                    self.build(_set(), policy=policy, manifest=manifest)

    def test_a_policy_ask_the_set_unions_must_be_a_list_of_rules(self):
        for ask in ("REPL", [1], {"REPL": 1}, None):
            with self.subTest(ask=ask):
                policy, manifest = self.install({"permissions": {"ask": ask}})
                with self.assertRaisesRegex(hs.SetError, r"policy permissions\.ask is not a list"):
                    self.build(_set(), policy=policy, manifest=manifest)

    def test_a_scalar_policy_permission_passes_through_untouched(self):
        """Cross-family finding 1: a valid Claude permission setting that is
        not a list, such as `defaultMode`, never stops a Lane 3 launch; it and
        every key the set does not carry pass through as the policy holds them."""
        perms = {"defaultMode": "default", "allow": ["Read"], "ask": [EXTRA_ASK],
                 "additionalDirectories": ["/srv"], "disableBypassPermissionsMode": "disable"}
        policy, manifest = self.install({"permissions": perms})
        self.assertEqual(self.build(_set(), policy=policy, manifest=manifest)["permissions"],
                         {"ask": ["REPL", EXTRA_ASK], "defaultMode": "default", "allow": ["Read"],
                          "additionalDirectories": ["/srv"],
                          "disableBypassPermissionsMode": "disable"})
        data = _set()
        del data["permissions"]
        self.assertEqual(self.build(data, policy=policy, manifest=manifest)["permissions"], perms)

    def test_the_clash_check_runs_before_the_permissions_check(self):
        for key in ("hooks", "disableAllHooks"):
            with self.subTest(key=key):
                policy, manifest = self.install({key: {}, "permissions": "x"})
                with self.assertRaisesRegex(hs.SetError, "only the set may declare"):
                    self.build(_set(), policy=policy, manifest=manifest)

    def test_the_permissions_survive_the_operator_overlay(self):
        self.assertEqual(_effective()["permissions"], {"ask": ["REPL"]})


class Snapshot(unittest.TestCase):
    """AC4: no deny hook lost in the move."""

    def setUp(self):
        self.snapshot = json.loads(SNAPSHOT.read_text(encoding="utf-8"))

    def test_the_snapshot_names_its_source(self):
        self.assertEqual(self.snapshot["source"], {
            "repo": "vitalharmony/hrse",
            "commit": "82f28bf949c21de5bd4633c4c1d05a9c9387a95c",
            "path": ".claude/settings.json",
            "blob": "aaad559c5bc55725c3dc25a86f6bda683c00a321"})
        # harmonic-forge#1777 (sticky-wicket PATCH after pass 2): a historical
        # parity floor, hand-edited from origin/main's freeze, not re-frozen from
        # live HRSE2 (#1307 AC4; precedent f61ac37). Removed: the downshift Stop
        # entry and both transaction_log_context entries with their two
        # project_specific items; added: the unguarded sweep entry as
        # project_specific. harmonic-forge#1613: tasklist_hold's PreToolUse entry
        # takes the plain form. Every other entry, lane-only guards included, stays.
        self.assertEqual(len(self.snapshot["entries"]), 58)
        self.assertEqual(len(self.snapshot["project_specific"]), 9)

    def test_every_snapshot_entry_is_in_the_set_or_named_project_specific(self):
        self.assertEqual(hs.snapshot_gaps(_effective(), self.snapshot), [])

    def _mutated(self, script: str, mutate) -> list[str]:
        data = _effective()
        for _e, _m, handler in hs.handlers(data["hooks"]):
            if script in handler["command"]:
                break
        for event, blocks in data["hooks"].items():
            for block in blocks:
                for handler in block["hooks"]:
                    if script in handler["command"]:
                        mutate(block, handler)
                        return hs.snapshot_gaps(data, self.snapshot)
        raise AssertionError(script)

    def test_a_narrowed_matcher_fails_the_snapshot(self):
        gaps = self._mutated("enforce_belt_arming.py",
                             lambda b, h: b.__setitem__("matcher", "Monitor|CronCreate"))
        self.assertTrue(gaps)

    def test_a_shortened_timeout_fails_the_snapshot(self):
        gaps = self._mutated("block_data_migration_close.py", lambda b, h: h.__setitem__("timeout", 5))
        self.assertTrue(gaps)

    def test_a_longer_timeout_does_not_fail_the_snapshot(self):
        self.assertEqual(self._mutated("block_data_migration_close.py",
                                       lambda b, h: h.__setitem__("timeout", 60)), [])

    def test_a_changed_command_fails_the_snapshot(self):
        gaps = self._mutated("deny_cross_session_contact.py",
                             lambda b, h: h.__setitem__("command", h["command"] + " --x"))
        self.assertTrue(gaps)

    def test_a_dropped_deny_hook_fails_the_snapshot(self):
        data = _effective()
        data["hooks"]["PreToolUse"] = [b for b in data["hooks"]["PreToolUse"]
                                       if b.get("matcher") != "SendMessage"]
        self.assertTrue(any("deny_cross_session_contact.py" in g
                            for g in hs.snapshot_gaps(data, self.snapshot)))

    def test_project_specific_names_only_snapshot_entries(self):
        snapshot = copy.deepcopy(self.snapshot)
        snapshot["project_specific"].append(
            {"event": "Stop", "matcher": None, "command": "python3 gone.py", "reason": "x"})
        self.assertEqual(len(hs.snapshot_gaps(_effective(), snapshot)), 1)

    def test_freeze_reproduces_entries_from_a_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True,
                                            capture_output=True, text=True).stdout
            git("init", "-q", "-b", "main")
            (repo / ".claude").mkdir()
            (repo / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"Stop": [
                {"hooks": [{"type": "command", "command": "python3 a.py", "timeout": 5}]}]}}))
            git("add", "-A")
            git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "one")
            frozen = hs.freeze(repo, "HEAD", [{"event": "Stop", "reason": "r"}])
            self.assertEqual(frozen["entries"], [
                {"event": "Stop", "matcher": None, "command": "python3 a.py", "timeout": 5}])
            self.assertEqual(frozen["source"]["commit"], git("rev-parse", "HEAD").strip())
            self.assertEqual(frozen["project_specific"], [{"event": "Stop", "reason": "r"}])


class LaneOnly(_Tmp):

    def test_lane_only_names_only_set_scripts(self):
        """Every `lane_only` name is a set script, and it is exactly the plan's
        class A: no class B script (one that acts without LANE) is in it."""
        data = _effective()
        self.assertEqual(set(data["lane_only"]), CLASS_A)
        named = {s for _e, _m, h in hs.handlers(data["hooks"])
                 for s in hs.SCRIPT_RE.findall(h["command"])}
        self.assertLessEqual(set(data["lane_only"]), named)

    # What a class A script must never touch with LANE unset: the fixture HOME
    # (state, task files, grants), a subprocess (gh), or the network.
    _PROBE = r'''
import json, os, runpy, sys
home = os.environ["HOME"]
hits = []
def audit(event, args):
    if event in ("open", "os.listdir", "os.scandir", "os.mkdir", "os.remove", "os.rename"):
        path = args[0] if args else None
        if isinstance(path, (str, bytes, os.PathLike)) and os.fsdecode(path).startswith(home):
            hits.append(f"{event} {os.fsdecode(path)}")
    elif event in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn",
                   "socket.connect"):
        hits.append(event)
sys.addaudithook(audit)
script = sys.argv[1]
sys.argv = [script]
code = 0
try:
    runpy.run_path(script, run_name="__main__")
except SystemExit as exc:
    code = exc.code or 0
sys.stdout.flush()
sys.stderr.write("\nPROBE " + json.dumps({"code": code, "hits": hits}) + "\n")
'''

    # Inputs that reach each lane-only hook's gated branch (pass 1 survivor 3):
    # with its LANE gate removed, every one of the 11 then prints, exits
    # non-zero, or touches the fixture HOME, a subprocess or the network.
    _SESSION = "sess-1307"
    _PROMPT = ("H1307 harmonic-forge#1307\n"
               "ALLOW EDIT probe\n"
               "ALLOW LOOP probe\n"
               "/model opus")
    _COMMAND = ("gh issue comment 1307 --repo vitalharmony/harmonic-forge --body 'L2D H1307'"
                " && gh issue comment 1307 --repo vitalharmony/harmonic-forge --body '## AE H1307'"
                " && gh issue close 1307 --repo vitalharmony/harmonic-forge"
                " && mise run check && git commit -m x")
    # What lane_launch_notice.py and tier_model_trigger_check.py read: a lane
    # launch exports them, and with them set only the LANE gate keeps either quiet.
    _LANE_ENV = {"LANE_REFRESH_STATUS": "current", "LANE_REFRESH_FROM": "a" * 40,
                 "LANE_REFRESH_TO": "b" * 40, "LANE_REFRESH_DETAIL": "probe",
                 "LANE_REFRESH_ENV": "relinked", "LANE_MODEL": "opus"}

    def _seed(self, home: Path) -> Path:
        """Fixture state each gated branch reads: an open task entry, an owed
        marker and a pending removal, and a transcript on a high model whose
        last reply asks a question. Returns the transcript path."""
        tasks = home / ".claude" / "tasks" / self._SESSION
        tasks.mkdir(parents=True)
        (tasks / "1.json").write_text(json.dumps(
            {"id": "1", "subject": "H1307 — x", "status": "in_progress"}))
        owed = home / ".cache" / "harmonic-forge" / "tasklist_owed" / self._SESSION
        (owed / ".pending").mkdir(parents=True)
        (owed / "H1307.json").write_text(json.dumps({"key": "H1307", "kind": "post", "ts": 1}))
        (owed / ".pending" / "1").write_text("H1307")
        transcript = home / "transcript.jsonl"
        transcript.write_text(json.dumps({"type": "assistant", "message": {
            "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": "Shall I go on?"}]}}) + "\n")
        return transcript

    def _payload(self, event: str, matcher: str | None, transcript: Path) -> dict:
        # TaskUpdate where a matcher offers it: a TaskCreate carrying a
        # completed status returns before tasklist_hold's PostToolUse branch.
        tools = (matcher or "Bash").split("|")
        tool = "TaskUpdate" if "TaskUpdate" in tools else tools[0]
        return {
            "hook_event_name": event, "session_id": self._SESSION, "cwd": str(self.tmp),
            "transcript_path": str(transcript),
            "tool_name": tool, "source": "startup", "stop_hook_active": False,
            "prompt": self._PROMPT,
            "tool_input": {"command": self._COMMAND,
                           "file_path": str(self.tmp / "x.py"), "content": "x",
                           "taskId": "1", "subject": "H1307 — x", "status": "completed"},
            "tool_response": {"stdout": "https://github.com/vitalharmony/harmonic-forge/issues/1307#issuecomment-1"},
        }

    def test_every_lane_only_hook_is_silent_without_lane(self):
        """Each `lane_only` script, on each event it is wired for, with LANE
        unset: exit 0, nothing on stdout, and nothing touched -- no read of the
        fixture HOME, no subprocess, no network. This is what makes removing it
        from a project's settings safe for a non-lane session."""
        home = self.fixture_home()
        transcript = self._seed(home)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("LANE", "CLAUDE_", "GH_", "XDG_"))}
        env.update(HOME=str(home), CLAUDE_CONFIG_DIR=str(home / ".claude"),
                   XDG_CACHE_HOME=str(home / ".cache"), XDG_STATE_HOME=str(home / ".state"),
                   **self._LANE_ENV)
        seen = set()
        for event, matcher, handler in hs.handlers(_effective()["hooks"]):
            for script in hs.SCRIPT_RE.findall(handler["command"]):
                if script not in CLASS_A or (script, event, matcher) in seen:
                    continue
                seen.add((script, event, matcher))
                with self.subTest(script=script, event=event, matcher=matcher):
                    proc = subprocess.run(
                        [sys.executable, "-c", self._PROBE, str(ROOT / "tools" / "hooks" / script)],
                        input=json.dumps(self._payload(event, matcher, transcript)), env=env,
                        cwd=self.tmp, capture_output=True, text=True, timeout=60)
                    report = json.loads(proc.stderr.rsplit("PROBE ", 1)[1])
                    self.assertEqual(report["code"], 0, proc.stderr[-500:])
                    # An empty object is the hook protocol's explicit no-op.
                    self.assertIn(proc.stdout.strip(), ("", "{}"))
                    self.assertEqual(report["hits"], [])
        self.assertEqual({s for s, _e, _m in seen}, CLASS_A)


def _declare_operator(home: Path) -> None:
    config = home / ".config" / "harmonic-forge"
    config.mkdir(parents=True, exist_ok=True)
    (config / "instance.toml").write_text('lane_hook_overlay = "operator"\n', encoding="utf-8")


class Doubled(unittest.TestCase):

    def _entry(self, script: str) -> tuple[str, str | None, dict]:
        for event, matcher, handler in hs.handlers(_set(OP)["hooks"]):
            if script in handler["command"]:
                return event, matcher, dict(handler)
        raise AssertionError(script)

    def _settings(self, event, matcher, handler) -> dict:
        block = {"hooks": [handler]}
        if matcher is not None:
            block["matcher"] = matcher
        return {"hooks": {event: [block]}}

    def test_forge_settings_double_no_set_script(self):
        settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
        doubles, _removable = hs.doubled(_effective(), {"forge": settings})
        self.assertEqual(doubles, [])

    def test_role_digest_runs_on_each_session_start_matcher(self):
        """harmonic-forge#1776 survivor 9: the doubling check above passes when
        role_digest is absent from both sources, so presence is asserted here:
        exactly one role_digest handler per SessionStart matcher per source."""
        settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
        for name, data in (("lane set", _effective()), ("forge settings", settings)):
            blocks = data["hooks"]["SessionStart"]
            for matcher in ("compact", "startup|resume|clear|fork"):
                with self.subTest(source=name, matcher=matcher):
                    found = [h for b in blocks if b.get("matcher") == matcher
                             for h in b["hooks"] if "tools/hooks/role_digest.py" in h["command"]]
                    self.assertEqual(len(found), 1, found)

    def test_doubled_reports_a_different_string_and_a_different_timeout(self):
        event, matcher, handler = self._entry("block_blind_repeat.py")
        plain = dict(handler, command='python3 "${HOME}/harmonic-forge/tools/hooks/block_blind_repeat.py"')
        doubles, _ = hs.doubled(_set(OP), {"p": self._settings(event, matcher, plain)})
        self.assertEqual(len(doubles), 1)
        self.assertIn("runs twice", doubles[0])
        slow = dict(handler, timeout=60)
        doubles, _ = hs.doubled(_set(OP), {"p": self._settings(event, matcher, slow)})
        self.assertIn("timeout 60 differs", doubles[0])

    def test_doubled_reports_a_copy_without_on_failure(self):
        """harmonic-forge#1617: such a copy fails open in one source while the
        set's fails closed. The script is lane-only, so it must not be called
        removable either."""
        event, matcher, handler = self._entry("require_ci_plan.py")
        self.assertEqual(handler.pop("onFailure"), "block")
        doubles, removable = hs.doubled(_set(OP), {"p": self._settings(event, matcher, handler)})
        self.assertEqual(len(doubles), 1)
        self.assertIn("onFailure None differs from the set's block", doubles[0])
        self.assertEqual(removable, [])
        handler["timeout"] = 61
        doubles, _ = hs.doubled(_set(OP), {"p": self._settings(event, matcher, handler)})
        self.assertEqual([d.split(" -- ")[1].split()[0] for d in doubles], ["timeout", "onFailure"])

    def test_doubled_reports_no_copy_that_matches_on_both_keys(self):
        for event, matcher, handler in hs.handlers(_set(OP)["hooks"]):
            with self.subTest(event=event, command=handler["command"]):
                self.assertEqual(hs.doubled(_set(OP), {"p": self._settings(event, matcher, handler)})[0], [])

    def test_doubled_reports_a_user_level_double(self):
        """Change 6: ~/.claude/settings.json wires three set scripts by absolute
        path, so each runs twice at every lane."""
        user = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": "python3 /home/u/harmonic-forge/tools/hooks/batch_gate.py"},
            {"type": "command", "command": "python3 /home/u/harmonic-forge/tools/hooks/block_irreversible_ops.py"},
            {"type": "command", "command": "python3 /home/u/harmonic-forge/tools/gh/block_closing_keywords.py"},
        ]}]}}
        doubles, _ = hs.doubled(_set(OP), {"user": user})
        self.assertEqual(len(doubles), 3)
        self.assertTrue(any("block_closing_keywords.py" in d for d in doubles))
        self.assertTrue(any("batch_gate.py" in d for d in doubles))
        self.assertTrue(any("block_irreversible_ops.py" in d for d in doubles))

    def test_the_cli_reads_the_user_settings_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            user = Path(tmp) / "settings.json"
            user.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                {"type": "command", "command": "python3 /x/harmonic-forge/tools/hooks/batch_gate.py"}]}]}}))
            env = dict(os.environ, HOME=str(Path(tmp) / "home"),
                       XDG_CONFIG_HOME=str(Path(tmp) / "home" / ".config"))
            (Path(tmp) / "home" / "harmonic-forge").mkdir(parents=True)
            _declare_operator(Path(tmp) / "home")
            (Path(tmp) / "home" / "harmonic-forge" / "tools").symlink_to(ROOT / "tools")
            proc = subprocess.run([sys.executable, "-I", str(HERE / "lane_hookset.py"), "doubled",
                                   "--user-settings", str(user)],
                                  capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 1, proc.stderr)
            self.assertIn("DOUBLED", proc.stdout)
            self.assertIn("batch_gate.py runs twice", proc.stdout)

    def test_the_cli_compares_against_the_declared_effective_set(self):
        """Reforged pass 1 survivor (harmonic-forge#1525): with the operator
        overlay declared, `doubled` reports a double of an OPERATOR script, which
        only the effective set (core plus overlay) names."""
        with tempfile.TemporaryDirectory() as tmp:
            user = Path(tmp) / "settings.json"
            user.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                {"type": "command",
                 "command": "python3 /x/harmonic-forge/tools/hooks/enforce_belt_arming.py"}]}]}}))
            env = dict(os.environ, HOME=str(Path(tmp) / "home"),
                       XDG_CONFIG_HOME=str(Path(tmp) / "home" / ".config"))
            (Path(tmp) / "home" / "harmonic-forge").mkdir(parents=True)
            _declare_operator(Path(tmp) / "home")
            (Path(tmp) / "home" / "harmonic-forge" / "tools").symlink_to(ROOT / "tools")
            proc = subprocess.run([sys.executable, "-I", str(HERE / "lane_hookset.py"), "doubled",
                                   "--user-settings", str(user)],
                                  capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 1, proc.stderr)
            self.assertIn("enforce_belt_arming.py runs twice", proc.stdout)

    def test_the_cli_reads_home_user_settings_by_default(self):
        """Pass 1 survivor 4: with no --user-settings, `doubled` reads
        `~/.claude/settings.json` -- here a temporary HOME's, never the real one."""
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            (home / ".claude").mkdir(parents=True)
            (home / "harmonic-forge").mkdir()
            (home / "harmonic-forge" / "tools").symlink_to(ROOT / "tools")
            user = home / ".claude" / "settings.json"
            user.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                {"type": "command", "command": "python3 /x/harmonic-forge/tools/hooks/batch_gate.py"}]}]}}))
            env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"))
            _declare_operator(home)
            cli = [sys.executable, "-I", str(HERE / "lane_hookset.py"), "doubled"]
            proc = subprocess.run(cli, capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn(f"DOUBLED {user}", proc.stdout)
            self.assertIn("batch_gate.py runs twice", proc.stdout)
            # The control: skipping the user file reports no double, so the one
            # above came from the default path.
            proc = subprocess.run([*cli, "--user-settings", ""], capture_output=True,
                                  text=True, env=env)
            self.assertEqual((proc.returncode, proc.stdout), (0, ""), proc.stderr)

    def test_a_byte_identical_class_a_entry_is_removable_and_class_b_is_not(self):
        settings = {"hooks": {}}
        for script in ("require_ci_plan.py", "deny_cross_session_contact.py"):
            event, matcher, handler = self._entry(script)
            block = {"hooks": [handler], **({"matcher": matcher} if matcher else {})}
            settings["hooks"].setdefault(event, []).append(block)
        doubles, removable = hs.doubled(_set(OP), {"p": settings})
        self.assertEqual(doubles, [])
        self.assertEqual(len(removable), 1)
        self.assertIn("require_ci_plan.py", removable[0])


class Overlay(_Tmp):
    """harmonic-forge#1525: the core set carries none of the six operator
    hooks; the declared overlay merges them back, and nothing builds a
    core-only set without a literal `"none"`."""

    def _pair(self, core: dict, overlay) -> Path:
        """A set and its overlay side by side in the tmp dir; overlay None
        leaves the overlay file absent."""
        path = self.write("lane_hooks.json", core)
        if overlay is not None:
            self.write("lane_hooks.operator.json", overlay)
        return path

    # Test Case 1 (A-AC2, core half)
    def test_core_set_names_no_operator_script(self):
        overlay = json.loads(OVERLAY_FILE.read_text(encoding="utf-8"))
        self.assertEqual(_named(overlay), SIX)
        self.assertEqual(_named(hs.load_set(SET_FILE, forge_root=ROOT)) & _named(overlay), set())
        core = _set()
        moved = next(b for b in overlay["hooks"]["SessionStart"]
                     if any("belt_wakeup.py" in h["command"] for h in b["hooks"]))
        core["hooks"]["SessionStart"].append(
            {"matcher": moved["matcher"],
             "hooks": [h for h in moved["hooks"] if "belt_wakeup.py" in h["command"]]})
        path = self._pair(core, overlay)
        with self.assertRaisesRegex(hs.SetError, "an overlay only adds hooks"):
            hs.load_effective(path, "operator", forge_root=ROOT)

    # Test Case 2 (A-AC2, operator half)
    def test_effective_operator_set_equals_f61ac37(self):
        want = json.loads(F61AC37.read_text(encoding="utf-8"))
        data = _effective()
        # harmonic-forge#1560 adds exactly one PreToolUse row, worktree_busy_guard,
        # harmonic-forge#1656 one SessionStart row, tmp_pressure_notice, and
        # harmonic-forge#1775 one UserPromptSubmit row, grant_reference, and
        # harmonic-forge#1770 one UserPromptSubmit row, prompt_marker, and
        # harmonic-forge#1776 two SessionStart rows, role_digest, and
        # harmonic-forge#1843 one PostToolUse row, enforce_belt_arming on CronList, and
        # harmonic-forge#1293 one UserPromptSubmit row, provenance_prompt, and
        # one PostToolUse and one PostToolUseFailure row, record_provenance, and
        # harmonic-forge#1292 one PreToolUse row, precheck_lint, and
        # harmonic-forge#1835 one UserPromptSubmit and one SessionStart row, start_gate, and
        # harmonic-forge#1951 one Stop row, require_local_times, and
        # harmonic-forge#2134 one PostToolUse row, batch_preflight, and
        # harmonic-forge#2140 one PreToolUse row, deny_foreground_slot, and one
        # PostToolBatch row, yield_to_operator, and
        # harmonic-forge#2141 one UserPromptSubmit row, reconcile_tasklist, and
        # harmonic-forge#2216 two PreToolUse rows, block_closing_keywords and
        # enforce_gate_ci_on_raw_post, and one PostToolUse row, batch_consume, and
        # harmonic-forge#2206 three PreToolUse rows, guard_gh_rest_budget, block_unchecked_push and
        # afk_defer, after f61ac37;
        # every other handler is f61ac37's. The fixture was edited by hand for
        # harmonic-forge#1777: its gate-readiness sweep and downshift reminder
        # rows and lane_only name were dropped with the hooks, so no frozen copy
        # keeps a retired name; and for harmonic-forge#1613: tasklist_hold's two
        # PreToolUse rows take the plain form.
        added = [t for t in _tuples(data) if "worktree_busy_guard.py" in t[2]
                 or "tmp_pressure_notice.py" in t[2] or "grant_reference.py" in t[2]
                 or "prompt_marker.py" in t[2] or "role_digest.py" in t[2]
                 or "provenance_prompt.py" in t[2] or "record_provenance.py" in t[2]
                 or "precheck_lint.py" in t[2] or "start_gate.py" in t[2]
                 or "require_local_times.py" in t[2] or "batch_preflight.py" in t[2]
                 or "deny_foreground_slot.py" in t[2] or "yield_to_operator.py" in t[2]
                 or "reconcile_tasklist.py" in t[2] or "block_closing_keywords.py" in t[2]
                 or "enforce_gate_ci_on_raw_post.py" in t[2] or "batch_consume.py" in t[2]
                 or "guard_gh_rest_budget.py" in t[2] or "block_unchecked_push.py" in t[2]
                 or "afk_defer.py" in t[2]
                 or (t[0], t[1]) == ("PostToolUse", "CronList")]
        self.assertEqual(sorted(t[0] for t in added),
                         ["PostToolBatch", "PostToolUse", "PostToolUse", "PostToolUse", "PostToolUse", "PostToolUseFailure",
                          "PreToolUse", "PreToolUse", "PreToolUse", "PreToolUse", "PreToolUse",
                          "PreToolUse", "PreToolUse", "PreToolUse",
                          "SessionStart", "SessionStart", "SessionStart", "SessionStart", "Stop", "UserPromptSubmit",
                          "UserPromptSubmit", "UserPromptSubmit", "UserPromptSubmit", "UserPromptSubmit"])
        self.assertEqual([t for t in _tuples(data) if t not in added],
                         sorted(want["handlers"], key=_tuple_key))
        self.assertEqual(sorted(data["lane_only"]), want["lane_only"])
        snapshot = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
        self.assertEqual(hs.snapshot_gaps(data, snapshot), [])

    # harmonic-forge#2158 AC3
    def test_each_value_wires_exactly_the_side_it_names(self):
        belt = {"enforce_belt_arming.py", "deny_retired_belt_sweep.py", "grant_loop_override.py",
                "belt_wakeup.py"}
        learning = {"gate_feedback_memory_write.py", "memory_fold_notice.py"}
        self.assertEqual(belt | learning, SIX)
        whole = hs.load_effective(SET_FILE, "operator", forge_root=ROOT)
        # AC2: "operator" is the core's blocks, then the overlay file's, in file order.
        core_set, overlay = (hs.render(json.loads(p.read_text(encoding="utf-8")), hs.spelling(ROOT))
                             for p in (SET_FILE, OVERLAY_FILE))
        self.assertEqual(whole["hooks"], {e: core_set["hooks"].get(e, []) + overlay["hooks"].get(e, [])
                                          for e in {**core_set["hooks"], **overlay["hooks"]}})
        core = _named(_set())
        for value, names in (("operator", SIX), ("belt", belt), ("learning", learning), ("none", set())):
            with self.subTest(value=value):
                data = hs.load_effective(SET_FILE, value, forge_root=ROOT)
                # Every handler of the named side, with its event, matcher and timeout, and no other.
                self.assertEqual(_tuples(data), [t for t in _tuples(whole)
                                                 if set(hs.SCRIPT_RE.findall(t[2])) <= core | names])
                self.assertEqual(_named(data) - core, names)
                self.assertEqual(data["lane_only"], [n for n in whole["lane_only"] if n in core | names])
                self.assertNotIn("learning", data)

    def test_a_hook_that_is_off_still_reads_its_input(self):
        """Unread, a payload larger than the pipe breaks the caller's write."""
        self.declare('lane_hook_overlay = "none"\n')
        payload = json.dumps({"tool_name": "Write", "tool_input": {"content": "x" * 400_000}}).encode()
        for script in sorted(SIX):
            with self.subTest(script=script):
                proc = subprocess.Popen([sys.executable, str(ROOT / "tools" / "hooks" / script)],
                                        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, env=self.cli_env())
                try:
                    proc.stdin.write(payload)
                    proc.stdin.close()
                finally:
                    self.assertEqual(proc.wait(timeout=30), 0)

    def test_the_whole_overlay_is_checked_whichever_side_is_declared(self):
        overlay = json.loads(OVERLAY_FILE.read_text(encoding="utf-8"))
        dropped = copy.deepcopy(overlay)
        dropped["hooks"]["PreToolUse"] = [b for b in dropped["hooks"]["PreToolUse"]
                                          if not any("gate_feedback_memory_write.py" in h["command"]
                                                     for h in b["hooks"])]
        cases = [("a learning hook dropped", dropped, "missing 1 operator handler")]
        for bad in (None, [], "memory_fold_notice.py", [1]):
            cases.append((f"learning={bad!r}", {**overlay, "learning": bad}, "non-empty list"))
        cases.append(("no learning key", {k: v for k, v in overlay.items() if k != "learning"}, "non-empty list"))
        cases.append(("learning names nothing", {**overlay, "learning": ["memory_fold_notice.py", "x.py"]},
                      "names no overlay entry: x.py"))
        for name, data, reason in cases:
            path = self._pair(_set(), data)
            for value in ("operator", "belt", "learning"):
                with self.subTest(case=name, value=value), self.assertRaisesRegex(hs.SetError, reason):
                    hs.load_effective(path, value, forge_root=ROOT)
            self.assertEqual(hs.load_effective(path, "none", forge_root=ROOT), _set(hs.spelling(ROOT)))

    def test_one_side_builds_and_names_the_side_that_is_off(self):
        for value, off in (("belt", "learning"), ("learning", "belt")):
            with self.subTest(value=value):
                config = self.declare(f'lane_hook_overlay = "{value}"\n')
                proc = self.cli("build", "--set", str(SET_FILE))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(f"the {off} hooks are NOT wired", proc.stderr)
                self.assertIn(str(config), proc.stderr)

    def test_none_is_the_core_set_and_unknown_refuses(self):
        self.assertEqual(hs.load_effective(SET_FILE, "none", forge_root=ROOT), _set(hs.spelling(ROOT)))
        for bad in ("yes", "", "Operator", None, True):
            with self.subTest(bad=bad), self.assertRaisesRegex(hs.SetError, "operator, belt, learning, none"):
                hs.load_effective(SET_FILE, bad, forge_root=ROOT)

    def test_merge_appends_overlay_blocks_after_core_blocks(self):
        data = _effective()
        core = _set(OP)
        for event, blocks in core["hooks"].items():
            self.assertEqual(data["hooks"][event][:len(blocks)], blocks)
        self.assertEqual(data["lane_only"][:len(core["lane_only"])], core["lane_only"])

    # Test Case 3 (A-AC3, undeclared)
    def test_an_undeclared_or_unknown_overlay_refuses_the_cli_build(self):
        for text, reason in ((None, "not declared"),
                             ('timezone = "America/Los_Angeles"\n', "not declared"),
                             ('lane_hook_overlay = "yes"\n', "operator, belt, learning, none"),
                             ("lane_hook_overlay = true\n", "operator, belt, learning, none")):
            with self.subTest(text=text):
                config = self.declare(text)
                proc = self.cli("build", "--set", str(SET_FILE))
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn(str(config), proc.stderr)
                self.assertIn(reason, proc.stderr)

    # Test Case 4 (A-AC3, declared but broken overlay)
    def test_a_declared_operator_overlay_that_is_broken_refuses(self):
        overlay = json.loads(OVERLAY_FILE.read_text(encoding="utf-8"))
        missing_script = copy.deepcopy(overlay)
        missing_script["hooks"]["SessionStart"][0]["hooks"][0]["command"] = (
            'f="@FORGE_ROOT@/tools/hooks/no_such_hook.py"; [ -f "$f" ] && python3 "$f" || true')
        self.declare('lane_hook_overlay = "operator"\n')
        for name, data in (("absent", None),
                           ("disableAllHooks", {**overlay, "disableAllHooks": True}),
                           ("unknown key", {**overlay, "permissions": {}}),
                           ("missing script", missing_script)):
            with self.subTest(name=name):
                for stale in self.tmp.glob("lane_hooks*.json"):
                    stale.unlink()
                path = self._pair(_set(), data)
                proc = self.cli("build", "--set", str(path))
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn(str(path.parent / "lane_hooks.operator.json"), proc.stderr)

    # Pass-1 finding (hostile-author): an incomplete overlay refuses.
    def test_an_overlay_missing_any_operator_handler_refuses_naming_it(self):
        overlay = json.loads(OVERLAY_FILE.read_text(encoding="utf-8"))
        frozen = json.loads(F61AC37.read_text(encoding="utf-8"))["handlers"]
        core_named = _named(_set())
        required = [t for t in frozen if not set(hs.SCRIPT_RE.findall(t[2])) & core_named]
        self.assertEqual(len(required), 9)
        self.assertEqual({s for t in required for s in hs.SCRIPT_RE.findall(t[2])}, SIX)
        seen = 0
        for event, blocks in overlay["hooks"].items():
            for bi, block in enumerate(blocks):
                if (event, block.get("matcher")) == ("PostToolUse", "CronList"):
                    # harmonic-forge#1843 added this row after f61ac37, so the frozen required
                    # set does not hold it; test_enforce_belt_arming's Registration pins it.
                    continue
                for hi, handler in enumerate(block["hooks"]):
                    script = hs.SCRIPT_RE.findall(handler["command"])[0]
                    for how in ("dropped", "timeout changed", "command changed"):
                        with self.subTest(event=event, script=script, how=how):
                            data = copy.deepcopy(overlay)
                            entries = data["hooks"][event][bi]["hooks"]
                            if how == "dropped":
                                del entries[hi]
                                if not entries:
                                    del data["hooks"][event][bi]
                                if not data["hooks"][event]:
                                    del data["hooks"][event]
                                # Dropped coherently: `validate`'s lane_only check cannot be what refuses.
                                if script not in _named(data):
                                    data["lane_only"] = [n for n in data["lane_only"] if n != script]
                            elif how == "timeout changed":
                                entries[hi]["timeout"] = entries[hi].get("timeout", 10) + 1
                            else:  # the other stored template (#1526 A1): valid, but not the recorded string
                                rel, c = hs.stored_paths(entries[hi]["command"])[0], entries[hi]["command"]
                                entries[hi]["command"] = (f'python3 "@FORGE_ROOT@/{rel}"' if c.startswith("f=") else f'f="@FORGE_ROOT@/{rel}"; [ -f "$f" ] && python3 "$f" || true')
                            path = self._pair(_set(), data)
                            with self.assertRaises(hs.SetError) as raised:
                                hs.load_effective(path, "operator", forge_root=ROOT)
                            message = str(raised.exception)
                            self.assertIn("missing 1 operator handler", message)
                            self.assertIn(f"{event} ", message)
                            self.assertIn(script, message)
                            self.assertIn(str(path.parent / "lane_hooks.operator.json"), message)
                    seen += 1
        self.assertEqual(seen, 9)
        # Every deny hook dropped at once: all three named, and the CLI refuses.
        data = copy.deepcopy(overlay)
        deny = ("enforce_belt_arming.py", "deny_retired_belt_sweep.py", "gate_feedback_memory_write.py")
        data["hooks"] = {e: kept for e, blocks in data["hooks"].items()
                         if (kept := [{**b, "hooks": hk} for b in blocks
                                      if (hk := [h for h in b["hooks"]
                                                 if not any(d in h["command"] for d in deny)])])}
        self.declare('lane_hook_overlay = "operator"\n')
        for stale in self.tmp.glob("lane_hooks*.json"):
            stale.unlink()
        path = self._pair(_set(), data)
        proc = self.cli("build", "--set", str(path))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        for name in deny:
            self.assertIn(name, proc.stderr)

    def test_an_overlay_narrowing_a_handlers_matcher_refuses_naming_it(self):
        """The matcher is part of a handler's identity (harmonic-forge#1525
        pass-2 survivor 2): enforce_belt_arming.py moved to a block that
        matches only `Monitor` is a missing handler, not the same one."""
        data = json.loads(OVERLAY_FILE.read_text(encoding="utf-8"))
        blocks = data["hooks"]["PreToolUse"]
        (bi, hi), = [(bi, hi) for bi, b in enumerate(blocks) for hi, h in enumerate(b["hooks"])
                     if "enforce_belt_arming.py" in h["command"]]
        self.assertNotEqual(blocks[bi]["matcher"], "Monitor")
        handler = blocks[bi]["hooks"].pop(hi)
        if not blocks[bi]["hooks"]:
            del blocks[bi]
        blocks.append({"matcher": "Monitor", "hooks": [handler]})
        path = self._pair(_set(), data)
        overlay_path = path.parent / "lane_hooks.operator.json"
        for name, load in (("load_overlay", lambda: hs.load_overlay(overlay_path, _set(), forge_root=ROOT)),
                           ("load_effective", lambda: hs.load_effective(path, "operator", forge_root=ROOT))):
            with self.subTest(load=name):
                with self.assertRaises(hs.SetError) as raised:
                    load()
                message = str(raised.exception)
                self.assertIn("missing 1 operator handler", message)
                self.assertIn("PreToolUse ", message)
                self.assertIn("enforce_belt_arming.py", message)
                self.assertNotIn("deny_retired_belt_sweep.py", message)

    # Test Case 5 (A-AC3, "none" is loud)
    def test_none_builds_core_only_and_says_so(self):
        config = self.declare('lane_hook_overlay = "none"\n')
        proc = self.cli("build", "--set", str(SET_FILE))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        value = json.loads(proc.stdout)
        self.assertEqual(_named(value) & SIX, set())
        self.assertIn("NOT wired", proc.stderr)
        self.assertIn(str(config), proc.stderr)
        config = self.declare('lane_hook_overlay = "operator"\n')
        proc = self.cli("build", "--set", str(SET_FILE))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(_named(json.loads(proc.stdout)) & SIX, SIX)
        self.assertIn("68 core + 10 operator", proc.stderr)  # +3, harmonic-forge#2206; +1 reconcile_tasklist, harmonic-forge#2141; +2 deny_foreground_slot/yield_to_operator, harmonic-forge#2140; +1 PostToolUse batch_preflight, harmonic-forge#2134; +1 Stop require_local_times, harmonic-forge#1951; +1 CronList, harmonic-forge#1843; +3 provenance_prompt/record_provenance, harmonic-forge#1293; -2 core, harmonic-forge#1777; +1 precheck_lint, harmonic-forge#1292; +2 start_gate, harmonic-forge#1835
        self.assertIn(str(config), proc.stderr)


class Running(_Tmp):
    """Change 2: a process counts as carrying the set only when its
    `--settings` VALUE is a JSON object with non-empty `hooks`."""

    def proc(self, pid: int, argv: list[str], env: dict, cwd: Path) -> None:
        d = self.tmp / "proc" / str(pid)
        d.mkdir(parents=True)
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        (d / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in env.items()) + b"\0")
        (d / "cwd").symlink_to(cwd)

    def test_running_reports_a_lane3_process_whose_settings_is_only_the_policy(self):
        project = self.tmp / "proj"
        project.mkdir()
        value = json.dumps({"disableAllHooks": False, "hooks": {"Stop": [{"hooks": [{}]}]}})
        self.proc(10, ["claude", "--settings", "/usr/local/share/hrse-gate/claude-lane3.json"],
                  {"LANE": "3"}, project)
        self.proc(11, ["claude", "--settings", value], {"LANE": "1"}, project)
        self.proc(12, ["claude", "-p", "x"], {"LANE": "2"}, project)
        self.proc(13, ["claude"], {}, project)                      # not a lane
        self.proc(14, ["python3", "hook.py"], {"LANE": "2"}, project)  # not claude
        self.proc(15, ["claude", f"--settings={value}"], {"LANE": "2"}, project)
        self.proc(16, ["claude", "--settings", '{"hooks": {}}'], {"LANE": "2"}, project)
        found = hs.running(self.tmp / "proc")
        self.assertEqual([line.split()[0] for line in found], ["10", "12", "16"])
        self.assertIn("LANE=3", found[0])

    def test_running_filters_by_project(self):
        a, b = self.tmp / "a", self.tmp / "b"
        a.mkdir()
        b.mkdir()
        self.proc(20, ["claude"], {"LANE": "1"}, a)
        self.proc(21, ["claude"], {"LANE": "1"}, b)
        self.assertEqual([line.split()[0] for line in hs.running(self.tmp / "proc", a)], ["20"])


# Spelled in two parts so AC2's `grep -rn` over tools/lane finds no retired name.
_TXLOG = "transaction_log" + "_context"
_DOWNSHIFT = "tier_downshift" + "_reminder"
_SWEEP = "remind_gate_readiness" + "_sweep"


class RetiredInjectors(unittest.TestCase):
    """harmonic-forge#1777 AC1/AC2: the retired injectors are wired nowhere in forge."""

    def _commands(self, data: dict) -> list[str]:
        return [h.get("command") or "" for _e, _m, h in hs.handlers(data.get("hooks") or {})]

    def test_forge_settings_wire_no_retired_injector(self):
        settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
        for script in (_TXLOG, _DOWNSHIFT):
            with self.subTest(script=script):
                self.assertEqual([c for c in self._commands(settings) if script in c], [])

    def test_the_lane_set_wires_no_retired_injector(self):
        for name, data in (("core", _set()), ("overlay", json.loads(OVERLAY_FILE.read_text(encoding="utf-8")))):
            for script in (_DOWNSHIFT, _SWEEP):
                with self.subTest(set=name, script=script):
                    self.assertEqual([c for c in self._commands(data) if script in c], [])
                    self.assertNotIn(f"{script}.py", data.get("lane_only") or [])


if __name__ == "__main__":
    unittest.main()
