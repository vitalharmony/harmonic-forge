#!/usr/bin/env python3
"""Tests for lane3_codex_write_guard.py (harmonic-forge#644).

Exercises the guard through the real subprocess stdin/stdout contract, the
same way Codex actually calls it, rather than importing its internals --
`main()` reading argv/stdin is the surface Codex depends on."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

os.environ["HARMONIC_FORGE_TESTING"] = "1"  # the guards it starts never write the real refusal log

HOOK_DIR = Path(__file__).resolve().parent
GUARD = HOOK_DIR / "lane3_codex_write_guard.py"
#: harmonic-forge#1529: the guard runs as a subprocess and reads projects_root
#: from instance.toml, so this module declares its own per-run fixture (the
#: test_roots `RootsCase.declare` pattern) and depends on neither the test
#: runner nor the host's config. Set by setUpModule.
TESTPLAN: Path = Path("/nonexistent/testplan")
_XDG: Path | None = None
_FIXTURE: tempfile.TemporaryDirectory | None = None


def setUpModule() -> None:  # unittest's hook name
    global TESTPLAN, _XDG, _FIXTURE
    _FIXTURE = tempfile.TemporaryDirectory()
    base = Path(_FIXTURE.name).resolve()
    _XDG = base / "xdg"
    (_XDG / "harmonic-forge").mkdir(parents=True)
    projects = base / "projects"
    (_XDG / "harmonic-forge" / "instance.toml").write_text(
        f'projects_root = "{projects}"\n', encoding="utf-8")
    TESTPLAN = projects / "testplan"
    TESTPLAN.mkdir(parents=True)


def tearDownModule() -> None:  # unittest's hook name
    if _FIXTURE is not None:
        _FIXTURE.cleanup()


def run_guard(payload: dict, lane: str | None = "3", host: str | None = None) -> str:
    env = {}
    import os
    env.update(os.environ)
    env["XDG_CONFIG_HOME"] = str(_XDG)
    if lane is None:
        env.pop("LANE", None)
    else:
        env["LANE"] = lane
    command = [sys.executable, str(GUARD)]
    if host is not None:
        command += ["--host", host]
    result = subprocess.run(
        command,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    if result.returncode != 0 or result.stderr:
        raise AssertionError(
            f"guard failed: exit={result.returncode}, stderr={result.stderr!r}"
        )
    return result.stdout


def decision(output: str) -> str | None:
    if not output:
        return None
    return json.loads(output)["hookSpecificOutput"]["permissionDecision"]


def apply_patch_payload(body: str, cwd: str = "/tmp") -> dict:
    return {"tool_name": "apply_patch", "cwd": cwd, "tool_input": {"command": body}}


def bash_payload(command: str, cwd: str) -> dict:
    return {"tool_name": "Bash", "cwd": cwd, "tool_input": {"command": command}}


class ApplyPatchTests(unittest.TestCase):
    def test_add_inside_testplan_allowed(self):
        body = (
            "*** Begin Patch\n"
            f"*** Add File: {TESTPLAN}/644-probe/x.md\n+hi\n"
            "*** End Patch"
        )
        self.assertIsNone(decision(run_guard(apply_patch_payload(body))))

    def test_update_outside_testplan_denied(self):
        body = (
            "*** Begin Patch\n"
            "*** Update File: /tmp/some-worktree/x.md\n@@\n-old\n+new\n"
            "*** End Patch"
        )
        for host in (None, "codex", "claude", "CODEX", "other"):
            with self.subTest(host=host):
                output = run_guard(apply_patch_payload(body), host=host)
                payload = json.loads(output)["hookSpecificOutput"]
                self.assertEqual(payload["permissionDecision"], "deny")
                self.assertEqual(
                    payload["permissionDecisionReason"],
                    f"Codex Lane 3 may write only inside {TESTPLAN}/ (harmonic-forge#644).",
                )

    def test_delete_outside_testplan_denied(self):
        body = (
            "*** Begin Patch\n"
            "*** Delete File: /tmp/some-worktree/x.md\n"
            "*** End Patch"
        )
        self.assertEqual(decision(run_guard(apply_patch_payload(body))), "deny")

    def test_move_destination_outside_testplan_denied(self):
        body = (
            "*** Begin Patch\n"
            f"*** Update File: {TESTPLAN}/644-probe/x.md\n"
            "*** Move to: /tmp/some-worktree/x.md\n@@\n-old\n+new\n"
            "*** End Patch"
        )
        self.assertEqual(decision(run_guard(apply_patch_payload(body))), "deny")

    def test_malformed_patch_denied(self):
        self.assertEqual(
            decision(run_guard(apply_patch_payload("not a patch at all"))), "deny"
        )

    def test_no_recognized_targets_denied(self):
        body = "*** Begin Patch\n*** End Patch"
        self.assertEqual(decision(run_guard(apply_patch_payload(body))), "deny")


class BashTests(unittest.TestCase):
    def test_redirect_into_testplan_allowed(self):
        cmd = f"echo hi > {TESTPLAN}/644-probe/y.md"
        self.assertIsNone(decision(run_guard(bash_payload(cmd, "/tmp"))))

    def test_redirect_into_worktree_denied(self):
        with tempfile.TemporaryDirectory() as worktree:
            cmd = "echo hi > f.txt"
            self.assertEqual(decision(run_guard(bash_payload(cmd, worktree))), "deny")

    def test_tee_into_worktree_denied(self):
        with tempfile.TemporaryDirectory() as worktree:
            cmd = "echo hi | tee f.txt"
            self.assertEqual(decision(run_guard(bash_payload(cmd, worktree))), "deny")

    def test_cp_into_testplan_allowed(self):
        cmd = f"cp /etc/hostname {TESTPLAN}/644-probe/z.md"
        self.assertIsNone(decision(run_guard(bash_payload(cmd, "/tmp"))))

    def test_read_only_command_allowed(self):
        self.assertIsNone(decision(run_guard(bash_payload("git status", "/tmp"))))

    def test_cd_then_relative_write_into_testplan_allowed(self):
        cmd = f"cd {TESTPLAN}/644-probe && echo hi > z.md"
        self.assertIsNone(decision(run_guard(bash_payload(cmd, "/tmp"))))

    def test_cd_then_relative_write_outside_testplan_denied(self):
        with tempfile.TemporaryDirectory() as worktree:
            cmd = f"cd {worktree} && echo hi > z.md"
            self.assertEqual(decision(run_guard(bash_payload(cmd, "/tmp"))), "deny")

    def test_unresolvable_cd_then_relative_write_denied(self):
        with tempfile.TemporaryDirectory() as worktree:
            cmd = "cd $SOME_VAR && echo hi > z.md"
            self.assertEqual(decision(run_guard(bash_payload(cmd, worktree))), "deny")

    def test_symlink_inside_testplan_pointing_outside_denied(self):
        with tempfile.TemporaryDirectory() as outside:
            probe = TESTPLAN / "644-probe"
            probe.mkdir(parents=True, exist_ok=True)
            link = probe / "escape-link"
            target = Path(outside) / "escaped.md"
            if link.exists() or link.is_symlink():
                link.unlink()
            link.symlink_to(target)
            try:
                cmd = f"echo hi > {link}"
                self.assertEqual(decision(run_guard(bash_payload(cmd, "/tmp"))), "deny")
            finally:
                link.unlink()

    def test_malformed_shell_denied(self):
        cmd = "echo 'unterminated"
        self.assertEqual(decision(run_guard(bash_payload(cmd, "/tmp"))), "deny")


class LaneGateTests(unittest.TestCase):
    """harmonic-forge#644 rework: this guard's own fail-closed branches
    (unparseable, unresolvable-cd, unrecognized-apply_patch) used to deny
    at every LANE value, because they run before lane3_write_outside_testplan
    is ever called. Every one of them must ALLOW outright at LANE unset/1/2,
    and still DENY, unchanged, at LANE=3."""

    def test_lane2_allows_write_outside_testplan(self):
        with tempfile.TemporaryDirectory() as worktree:
            cmd = "echo hi > f.txt"
            self.assertEqual(
                decision(run_guard(bash_payload(cmd, worktree), lane="2")), None
            )

    def test_claude_host_keeps_explicit_allow(self):
        output = run_guard(bash_payload("git status", "/tmp"), host="claude")
        self.assertEqual(decision(output), "allow")

    def _run_raw(self, raw_stdin: str, lane: str | None) -> str:
        import os
        env = dict(os.environ)
        if lane is None:
            env.pop("LANE", None)
        else:
            env["LANE"] = lane
        result = subprocess.run(
            [sys.executable, str(GUARD)],
            input=raw_stdin,
            text=True,
            capture_output=True,
            env=env,
            check=False,
        )
        return result.stdout

    def test_fail_closed_branches_allow_outside_lane3(self):
        with tempfile.TemporaryDirectory() as worktree:
            cases = {
                "unparseable_json": ("not json at all", None),
                "json_list": ("[]", None),
                "json_null": ("null", None),
                "missing_cwd_and_input": (json.dumps({"tool_name": "Bash"}), None),
                "malformed_shell": (
                    json.dumps(bash_payload("echo 'unterminated", worktree)), None
                ),
                "dynamic_cd_relative_write": (
                    json.dumps(bash_payload(
                        "cd $SOME_VAR && echo hi > z.md", worktree)), None
                ),
                "markerless_apply_patch": (
                    json.dumps(apply_patch_payload(
                        "*** Begin Patch\n*** End Patch", worktree)), None
                ),
            }
            for name, (raw, _) in cases.items():
                for lane in (None, "1", "2"):
                    with self.subTest(case=name, lane=lane):
                        self.assertEqual(
                            decision(self._run_raw(raw, lane)), None)
                with self.subTest(case=name, lane="3"):
                    self.assertEqual(
                        decision(self._run_raw(raw, "3")), "deny")

    def test_mutation_check_removing_early_return_breaks_non_lane3_allow(self):
        """Sanity check on the fix itself, not just the guard's behavior:
        with the LANE!=3 early return commented out, the malformed-shell
        case above must go back to denying at LANE=2 -- proving the new
        tests above actually exercise the fix rather than passing for an
        unrelated reason."""
        source = GUARD.read_text()
        marker = 'if os.environ.get("LANE") != "3":'
        self.assertIn(marker, source)
        start = source.index(marker)
        source.index("\n\n", start)
        mutated = source[:start] + "if False:" + source[start + len(marker):]
        # Written alongside the real guard (not an arbitrary tempdir) so its
        # `sys.path.insert(..., parent)` + `from block_lane1_status_claims
        # import ...` still resolves -- a copy elsewhere would fail that
        # import and produce no stdout at all, which is a crash, not a
        # decision.
        mutated_path = HOOK_DIR / "_mutated_lane3_codex_write_guard_for_test.py"
        mutated_path.write_text(mutated)
        try:
            with tempfile.TemporaryDirectory() as worktree:
                env = {}
                import os
                env.update(os.environ)
                # LANE=1, not 2: since harmonic-forge#840, Lane 2 takes its own
                # main-checkout branch before this early return is reached.
                env["LANE"] = "1"
                result = subprocess.run(
                    [sys.executable, str(mutated_path)],
                    input=json.dumps(bash_payload("echo 'unterminated", worktree)),
                    text=True, capture_output=True, env=env, check=False,
                )
                mutated_decision = result.stdout
            self.assertEqual(
                decision(mutated_decision), "deny",
                "mutating the early return away should restore the bug "
                "(LANE=1 denied) -- if this still allows, the test above "
                "is not exercising the fix",
            )
        finally:
            mutated_path.unlink()


class ImportGraphTests(unittest.TestCase):
    def test_never_imports_protected_write_denial(self):
        tree = ast.parse(GUARD.read_text())
        names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
        self.assertNotIn("protected_write_denial", names)
        # Every call site (not the docstring, which explains the omission
        # in prose) is an ast.Call whose func is a Name/Attribute node --
        # walk those rather than grepping raw source.
        called = {
            node.func.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        self.assertNotIn("protected_write_denial", called)


#: harmonic-forge#1608 P3: `Path.expanduser()` raises RuntimeError on an unknown
#: `~user`, so a reverted guard raises here instead of deciding.
UNKNOWN_HOME = "~nosuchuser-1608/x"


def _load_guard():
    import importlib.util
    spec = importlib.util.spec_from_file_location("lane3_codex_write_guard_1608", GUARD)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Issue1608UnknownUserHome(unittest.TestCase):
    def setUp(self) -> None:
        self.guard = _load_guard()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cwd = Path(self._tmp.name)

    def _denied(self, command: str) -> bool:
        result = self.guard.bash_decision(command, self.cwd, "codex") or {}
        return result.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"

    def test_cd_to_an_unknown_user_home_is_an_unresolved_cwd(self) -> None:  # the `cd` site
        self.assertTrue(self._denied(f"cd {UNKNOWN_HOME} && echo hi > out.txt"))

    def test_an_unknown_user_home_target_is_relative(self) -> None:  # _is_absolute_target
        self.assertFalse(self.guard._is_absolute_target(UNKNOWN_HOME))
        self.assertTrue(self._denied(f'cd "$D" && echo hi > {UNKNOWN_HOME}'))


if __name__ == "__main__":
    unittest.main()
