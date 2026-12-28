"""Tests for block_gate_and_write_same_command (harmonic-forge#1337)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import block_gate_and_write_same_command as hook  # noqa: E402

HOOK = Path(__file__).resolve().parent / "block_gate_and_write_same_command.py"


class AC1Denied(unittest.TestCase):
    CASES = [
        "mise run check && mise run commit -m x",
        "gh pr checks 1322; gh pr merge 1322",
        "pytest -q | tail -3 && git push",
        "x=$(pytest -q) ; git push",
        'x="$(pytest -q)" ; git push',
        "python3 tools/hooks/preclose_check.py --complete && gh pr merge 1",
        "mise run check-full; mise run restart",
        "gh run watch 5 && git -C /tmp/r commit -m y",
        "python3 -m pytest tests && git push origin main",
        "gh -R o/r pr checks 9 && gh -R o/r pr merge 9",
    ]

    def test_each_is_denied_and_names_both_segments(self):
        for command in self.CASES:
            with self.subTest(command=command):
                reason = hook.decide(command)
                self.assertIsNotNone(reason)
                gate, write = hook.find(command)
                self.assertIn(f"`{gate}`", reason)
                self.assertIn(f"`{write}`", reason)


class AC2Allowed(unittest.TestCase):
    CASES = [
        "mise run check",
        "mise run commit",
        "git commit -m x",
        "mise run check; mise run restart --no-bump --no-git",
        'git commit -m "make pytest pass"',
        'gh issue comment 5 --body "gh pr merge after checks"',
        "git log --grep pytest",
        'echo "x && git push',
        "gh pr checks 5",
        "gh pr merge 5 --squash",
    ]

    def test_each_is_allowed(self):
        for command in self.CASES:
            with self.subTest(command=command):
                self.assertIsNone(hook.decide(command))

    def test_restart_without_no_git_is_a_write(self):
        self.assertEqual(hook.write_of(["mise", "run", "restart"]), "mise run restart")
        self.assertIsNone(hook.write_of(["mise", "run", "restart", "--no-bump", "--no-git"]))


class Pass1Survivors(unittest.TestCase):
    """harmonic-forge#1337 preclose pass 1 (issuecomment-6840160842)."""

    def test_shell_c_and_eval_strings_are_parsed(self):
        for command in ['bash -c "mise run check && git push"',
                        "sh -c 'pytest -q; git commit -m x'",
                        'bash -lc "pytest && git push"',
                        'eval "pytest; git push"']:
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))

    def test_uv_run_prefix_and_mise_alias_and_flags_are_seen_through(self):
        for command in ["uv run pytest && git push", "uv run -- pytest; git push",
                        "mise r check && git push", "mise -C x run check && git push",
                        "mise --cd=x run check; mise r commit"]:
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))

    def test_a_write_before_its_gate_is_allowed(self):
        for command in ["git push -u origin feat/x && gh pr checks 12 --watch",
                        "gh pr merge 5 --squash && gh run watch 9",
                        "git push && gh run view 1"]:
            with self.subTest(command=command):
                self.assertIsNone(hook.decide(command))

    def test_read_only_piped_gates_are_allowed(self):
        """The piped-gate fold is removed (outside the AC; R-0381). A gate piped into
        `tail`/`head` is denied since harmonic-forge#1368 (operator-agreed AC4 amendment)."""
        self.assertIsNone(hook.decide("gh run view 123 --log | grep -i error"))
        self.assertIsNotNone(hook.decide("python3 -m pytest tools/hooks -q | tail -5"))

    def test_here_doc_body_is_a_known_residual(self):
        """Operator ruling 2026-11-12, option A: a here-doc fed to a shell is not parsed."""
        self.assertIsNone(hook.decide("bash <<X\npytest\ngit push\nX"))


class Pass2Survivors(unittest.TestCase):
    """Every pass-2 survivor (issuecomment-6840533545) is denied under word-presence
    classification (sticky-wicket pass-2 REFORGE)."""
    DENIED = [
        "mise run preclose-check -- --repo vitalharmony/harmonic-forge --issue 1337 --complete && gh pr merge 1",
        "python3 -I -m pytest -q && git push",
        "python3 -X dev -m pytest && git push",
        "pytest; git --git-dir .git commit -m x",
        "pytest; git --work-tree /tmp/w commit -m x",
        "pytest && exec git push",
        "sudo pytest; git push",
        "2>/dev/null pytest && git push",
        'env X=1 bash -c "pytest && git push"',
        "uv run --with x pytest && git push",
        "mise --cd /tmp/x run check && mise run commit",
    ]

    def test_each_is_denied(self):
        for command in self.DENIED:
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))

    def test_ordinary_commands_stay_allowed(self):
        for command in ["git log --grep pytest", 'git commit -m "make pytest pass"',
                        "git push && gh pr checks 12 --watch",
                        "gh run view 123 --log | grep -i error",
                        "echo git push"]:
            with self.subTest(command=command):
                self.assertIsNone(hook.decide(command))
        # harmonic-forge#1368 (operator-agreed AC4 amendment): no longer allowed.
        self.assertIsNotNone(hook.decide("pytest -q | tail -5"))


class ReforgePass1Survivors(unittest.TestCase):
    """Reforge pass 1 (issuecomment-6840875026), sticky-wicket PATCH
    (issuecomment-6840890733): the gate is the program, never a data word."""

    def test_a_gate_word_as_data_is_allowed(self):
        for command in ["echo pytest && git push", "pip show pytest; git commit -m x",
                        "gh pr view 12 --json checks && gh pr merge 12",
                        "gh issue view 3 --json title && gh pr merge 3"]:
            with self.subTest(command=command):
                self.assertIsNone(hook.decide(command))

    def test_mise_exec_runs_its_command_as_the_program(self):
        for command in ["mise exec -- pytest -q && git push", "mise x -- pytest && git push",
                        "mise exec python@3.13 -- pytest && git commit -m x"]:
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))

    def test_gh_value_flag_is_skipped(self):
        self.assertIsNotNone(hook.decide("gh --repo o/r pr checks 9 && gh -R o/r pr merge 9"))


class ReforgePass2Survivors(unittest.TestCase):
    """Reforge pass 2 (issuecomment-6840993694), sticky-wicket PATCH
    (issuecomment-6841112555): a write is the subcommand, never a data word."""

    def test_a_write_word_as_data_is_allowed(self):
        for command in ["gh run view 9 --log-failed; git log --oneline --grep push",
                        "pytest -q && git stash push",
                        "gh pr checks 1 && git cat-file commit HEAD",
                        "mise run check && mise run gh-new-issue --title commit",
                        "mise run check && mise run gh-new-issue --title check"]:
            with self.subTest(command=command):
                self.assertIsNone(hook.decide(command))

    def test_uv_value_flags_do_not_hide_pytest(self):
        for command in ["uv run --project backend pytest -q && git push",
                        "uv run --directory backend pytest && git push",
                        "pytest; git -C /tmp/r -c user.name=x commit -m y"]:
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))


class AC3Replay(unittest.TestCase):
    """protocol-failures.jsonl 281 and 287 record the shape, not the literal text:
    281 printed a failing verify result and merged in one command (F1244, PR 1322);
    287 committed the hrse half in the command that printed a failed check (F1319)."""

    def test_281_check_then_merge(self):
        self.assertIsNotNone(hook.decide(
            "gh pr checks 1322 --repo vitalharmony/harmonic-forge; "
            "gh pr merge 1322 --repo vitalharmony/harmonic-forge --squash"))

    def test_287_check_then_commit(self):
        self.assertIsNotNone(hook.decide(
            "mise run check 2>&1 | tail -20; mise run commit --message 'hrse half'"))


class Wire(unittest.TestCase):
    def run_hook(self, payload: dict) -> dict:
        out = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload),
                             capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    def test_deny_shape(self):
        out = self.run_hook({"tool_name": "Bash",
                             "tool_input": {"command": "mise run check && git push"}})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_allow_and_non_bash(self):
        self.assertEqual(self.run_hook({"tool_name": "Bash", "tool_input": {"command": "ls"}}), {})
        self.assertEqual(self.run_hook({"tool_name": "Read", "tool_input": {}}), {})

    def test_1711_an_allowed_command_with_no_cwd_runs_from_a_deleted_directory(self):
        """Post-verdict survivor (D106): with no payload cwd, main never calls
        os.getcwd() for a command decide allows, so a deleted working directory
        cannot crash the hook into its onFailure block."""
        import os  # noqa: PLC0415
        import tempfile  # noqa: PLC0415
        gone = tempfile.mkdtemp()
        script = (f"import os, sys, subprocess; os.chdir({gone!r}); os.rmdir({gone!r}); "
                  f"sys.exit(subprocess.run([sys.executable, {str(HOOK)!r}], "
                  f"input=sys.stdin.read(), text=True).returncode)")
        out = subprocess.run([sys.executable, "-c", script],
                             input=json.dumps({"tool_name": "Bash",
                                               "tool_input": {"command": "ls"}}),
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), {})

    def test_bad_json_allows(self):
        out = subprocess.run([sys.executable, str(HOOK)], input="not json",
                             capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(out.stdout), {})


class L1PostDryRunGate(unittest.TestCase):
    """harmonic-forge#1362: an `l1-post` dry run is a gate and a real post a write."""

    SESSION_CMD = ("mise run l1-post --issue 2674 --kind ready-for-l3 --sha a --branch b --file f "
                   "--dry-run 2>&1 | tail -2 && mise run l1-post --issue 2674 --kind ready-for-l3 "
                   "--sha a --branch b --file f 2>&1 | tail -2")

    def test_the_sessions_dry_run_then_post_is_denied_naming_both(self):
        reason = hook.decide(self.SESSION_CMD)
        self.assertIsNotNone(reason)
        self.assertIn("mise run l1-post --dry-run", reason)
        self.assertIn("`mise run l1-post`", reason)

    def test_a_dry_run_alone_and_a_post_alone_are_allowed(self):
        self.assertIsNone(hook.decide("mise run l1-post --issue 1 --dry-run"))
        self.assertIsNone(hook.decide("mise run l1-post --issue 1"))

    def test_the_script_form_is_denied(self):
        self.assertIsNotNone(hook.decide(
            "python3 tools/gh/l1_post.py --issue 1 --dry-run && python3 tools/gh/l1_post.py --issue 1"))

    def test_a_post_before_a_dry_run_is_allowed(self):
        self.assertIsNone(hook.decide(
            "mise run l1-post --issue 1 && mise run l1-post --issue 2 --dry-run"))

    def test_an_abbreviated_dry_run_flag_is_a_gate(self):
        self.assertIsNotNone(hook.decide(
            "mise run l1-post --issue 1 --dry | tail -2 && mise run l1-post --issue 1"))

    def test_a_path_named_like_the_flag_is_not_a_dry_run(self):
        """Preclose pass 1, survivor 3: `/tmp/--dry-run` is a file path, not the flag."""
        self.assertIsNotNone(hook.decide(
            "mise run l1-post --issue 1 --dry-run && mise run l1-post --issue 1 --file /tmp/--dry-run"))

    def test_a_post_through_mise_exec_is_a_write(self):
        """Pass 2, survivor 5: write_of unwraps `mise exec --` as gate_of does."""
        self.assertIsNotNone(hook.decide(
            "mise run l1-post --issue 1 --dry-run && mise exec -- python3 tools/gh/l1_post.py --issue 1"))

    def test_a_dry_run_gates_every_listed_write(self):
        self.assertIsNotNone(hook.decide("mise run l1-post --issue 1 --dry-run && git push origin x"))



class Linters1366(unittest.TestCase):
    """harmonic-forge#1366: linters, type checkers, test runners and the backend test tasks."""

    def test_ac1_ruff_piped_into_a_commit_is_denied_naming_ruff(self):
        reason = hook.decide("ruff check x.py | tail -3 && mise run commit --message m")
        self.assertIsNotNone(reason)
        self.assertIn("`ruff check`", reason)

    def test_ac2_each_is_denied(self):
        for command in ("mypy app | tail -1 && git push origin HEAD",
                        "uv run ruff check x && git push",
                        "npm --prefix frontend run lint && git commit -m x",
                        "npx tsc -b && git commit -m x",
                        "npx eslint . | tail && git push",
                        "npx vitest run && gh pr merge 1",
                        "npm run lint && git commit -m x",
                        "npm run-script typecheck && git push",
                        "npm test && git push",
                        "ruff && git commit -m x"):
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))

    def test_ac3_each_is_allowed(self):
        for command in ("ruff format x.py && git commit -m x",
                        "echo ruff && git commit -m x",
                        "pip show mypy && git push",
                        'git commit -m "run eslint"',
                        "npm run dev && git commit -m x",
                        "npm install && git push"):
            with self.subTest(command=command):
                self.assertIsNone(hook.decide(command))

    def test_ac4_write_then_gate_is_allowed(self):
        self.assertIsNone(hook.decide("git push && npx tsc -b"))

    def test_ac5_backend_test_tasks_are_gates(self):
        for task in ("test-backend", "test-backend-unit", "test-backend-integration"):
            with self.subTest(task=task):
                self.assertIsNotNone(hook.decide(f"mise run {task} | tail -1 && git push origin HEAD"))


class Preclose1366Pass1(unittest.TestCase):
    """harmonic-forge#1366 preclose pass 1 survivors (issuecomment-6881346638)."""

    def test_s1_npm_option_after_run_keeps_the_gate(self):
        for command, gate in (("npm run --silent lint && git push", "npm run lint"),
                              ("npm run -s test && git push", "npm run test"),
                              ("npm run-script --if-present typecheck && git push",
                               "npm run typecheck")):
            with self.subTest(command=command):
                reason = hook.decide(command)
                self.assertIsNotNone(reason)
                self.assertIn(f"`{gate}`", reason)

    def test_s2_ruff_value_flag_before_the_subcommand(self):
        self.assertIsNotNone(hook.decide("ruff --config r.toml check . && git push"))
        self.assertIsNone(hook.decide("ruff --config check format . && git push"))

    def test_s3_test_as_a_value_or_package_is_not_npm_test(self):
        for command in ("npm --prefix test run dev && git push",
                        "npm --prefix test install && git push",
                        "npm install test && git push"):
            with self.subTest(command=command):
                self.assertIsNone(hook.decide(command))

    def test_s4_uvx_and_npm_exec_are_unwrapped(self):
        for command in ("uvx ruff check x && git push",
                        "npm exec eslint . && git push",
                        "npm exec -- tsc --noEmit && git push",
                        "npm x vitest run && git push"):
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))
        self.assertIsNone(hook.decide("npm exec cowsay hi && git push"))

    def test_s5_npm_run_build_is_a_gate(self):
        reason = hook.decide("npm run build && git commit -m x")
        self.assertIsNotNone(reason)
        self.assertIn("`npm run build`", reason)


class Preclose1366Pass2(unittest.TestCase):
    """harmonic-forge#1366 preclose pass 2 survivors (issuecomment-6881496159) and the
    sticky-wicket PATCH (issuecomment-6881508159)."""

    def test_s1_npm_exec_past_npm_value_flags(self):
        for command in ("npm exec --workspace w eslint && git push",
                        "npm --prefix x x eslint . && git push",
                        "npm --prefix exec exec tsc && git push"):
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))

    def test_s2_wrapper_value_equal_to_the_program(self):
        self.assertIsNotNone(hook.decide("uvx --from ruff ruff check x && git push"))
        self.assertIsNone(hook.decide("uvx --from ruff ruff format x && git push"))

    def test_s3_help_and_version_are_not_gates(self):
        for command in ("ruff --version && git push", "ruff -h && git push",
                        "npx tsc --version && git push", "mypy --help && git push",
                        "eslint -V && git push"):
            with self.subTest(command=command):
                self.assertIsNone(hook.decide(command))

    def test_s3_a_path_named_like_a_help_flag_is_still_a_gate(self):
        self.assertIsNotNone(hook.decide("eslint src/--help && git push"))

    def test_s4_every_ruff_value_flag(self):
        for flag in sorted(hook._RUFF_VALUE_FLAGS):
            with self.subTest(flag=flag):
                self.assertIsNotNone(hook.decide(f"ruff {flag} v check x && git push"))

    def test_s4_every_npm_value_flag(self):
        for flag in sorted(hook._NPM_VALUE_FLAGS):
            with self.subTest(flag=flag):
                self.assertIsNone(hook.decide(f"npm {flag} test run dev && git push"))
                self.assertIsNotNone(hook.decide(f"npm {flag} v run lint && git push"))

    def test_s4_every_npm_alias(self):
        for alias in hook._NPM_TEST:
            with self.subTest(alias=alias):
                self.assertIsNotNone(hook.decide(f"npm {alias} && git push"))
        for alias in hook._NPM_RUN:
            with self.subTest(alias=alias):
                self.assertIsNotNone(hook.decide(f"npm {alias} lint && git push"))
        for alias in hook._NPM_EXEC:
            with self.subTest(alias=alias):
                self.assertIsNotNone(hook.decide(f"npm {alias} eslint && git push"))


class MaskedGate1368(unittest.TestCase):
    """harmonic-forge#1368: a gate piped into tail/head without pipefail."""

    def test_ac1_each_masked_gate_is_denied(self):
        for command, gate in (("mise run check 2>&1 | tail -3", "mise run check"),
                              ("pytest -q | tail -1", "pytest"),
                              ("mise run check | head -20", "mise run check"),
                              ("ruff check x |& tail -5", "ruff check")):
            with self.subTest(command=command):
                reason = hook.decide(command, cwd="/work/tree")
                self.assertIsNotNone(reason)
                self.assertIn(f"`{gate}`", reason)
                self.assertIn("harmonic-forge#1368", reason)
                # harmonic-forge#1711 AC2: the deny names the split form and says
                # the whole call was refused.
                self.assertIn("2>&1", reason)
                self.assertIn("separate call", reason)
                self.assertIn("Nothing in this call ran", reason)
                slug = gate.replace(" ", "-")
                log = f"/work/tree/.claude/cache/{slug}.log"
                # Pass-1 cluster PATCH (mechanism D): the split form is the denied
                # command as written, never the gate's display label as a command;
                # pass-2 PATCH: the log is named by one absolute path from cwd.
                self.assertIn("run `mkdir -p /work/tree/.claude/cache`", reason)
                self.assertIn("the denied gate command exactly as you wrote it, minus "
                              f"the pipe, with `> {log} 2>&1` appended", reason)
                self.assertNotIn(f"&& {gate} …", reason)
                # Mechanism C: no repo-specific gitignore claim; the log is removed
                # before a commit or preclose step in every repo.
                self.assertNotIn("gitignored", reason)
                self.assertIn(f"delete it (`rm {log}`) before any commit or preclose step",
                              reason)

    def test_1711_the_split_form_runs_after_a_cd_into_a_subdirectory(self):
        """Pass-2 sticky-wicket PATCH: following the advice literally, for a denied
        command that cds first, runs the gate, keeps its exit code, writes the log
        named in the deny, and the named rm removes it."""
        import os  # noqa: PLC0415
        import re  # noqa: PLC0415
        import tempfile  # noqa: PLC0415
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, "sub"))
            reason = hook.decide("cd sub && pytest -q | tail -5", cwd=root)
            mkdir = re.search(r"run `(mkdir -p [^`]+)`", reason).group(1)
            redirect = re.search(r"with `(> [^`]+ 2>&1)` appended", reason).group(1)
            remove = re.search(r"delete it \(`(rm [^`]+)`\)", reason).group(1)
            log = os.path.join(root, ".claude", "cache", "pytest.log")
            self.assertIn(log, redirect)
            self.assertIn(log, remove)
            subprocess.run(["sh", "-c", mkdir], cwd=root, check=True)
            ran = subprocess.run(["sh", "-c", f"cd sub && sh -c 'echo ran; exit 3' {redirect}"],
                                 cwd=root)
            self.assertEqual(ran.returncode, 3)
            self.assertIn("ran", Path(log).read_text())
            subprocess.run(["sh", "-c", remove], cwd=root, check=True)
            self.assertFalse(os.path.exists(log))

    def test_1711_a_script_gate_is_never_named_by_its_label_alone(self):
        """Pass-1 cluster PATCH (mechanism D): a gate run through an interpreter
        and a path is never told to run its bare script name, which exits 127."""
        reason = hook.decide("python3 tools/gh/preclose_check.py --complete --findings "
                             "f.json | tail -3")
        self.assertIsNotNone(reason)
        self.assertNotIn("&& preclose_check.py", reason)
        self.assertNotIn("run `preclose_check.py", reason)
        self.assertIn("exactly as you wrote it", reason)

    def test_ac1711_the_named_split_form_is_itself_allowed(self):
        """harmonic-forge#1711: the split form the deny names passes the guard."""
        for command in ("mkdir -p .claude/cache && mise run check > "
                        ".claude/cache/mise-run-check.log 2>&1",
                        "mkdir -p .claude/cache && python3 tools/gh/preclose_check.py "
                        "--complete --findings f.json > .claude/cache/x.log 2>&1",
                        "tail -n 40 .claude/cache/mise-run-check.log"):
            with self.subTest(command=command):
                self.assertIsNone(hook.decide(command))

    def test_ac2_pipefail_does_not_exempt(self):
        """REFORGE (issuecomment-6882876419): there is no pipefail exemption."""
        for command in ("set -o pipefail; mise run check | tail -3",
                        "set -euo pipefail && pytest | tail -1"):
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))

    def test_ac3_each_is_allowed(self):
        for command in ("mise run check > log 2>&1; tail -3 log",
                        "echo check | tail -1",
                        "git log | head -5",
                        "mise run check | tee log"):
            with self.subTest(command=command):
                self.assertIsNone(hook.decide(command))

    def test_a_later_truncator_anywhere_in_the_pipeline(self):
        self.assertIsNotNone(hook.decide("mise run check | tail -3 | cat"))

    def test_a_shell_c_string_is_read(self):
        self.assertIsNotNone(hook.decide('bash -c "pytest | tail -1"'))

    def test_pipefail_after_the_gate_does_not_exempt(self):
        self.assertIsNotNone(hook.decide("mise run check | tail -3; set -o pipefail"))

    def test_a_substitution_body_is_read(self):
        self.assertIsNotNone(hook.decide("x=$(pytest | tail -1); echo $x"))


class MaskedGate1368Pass1(unittest.TestCase):
    """harmonic-forge#1368 preclose pass 1 survivors (issuecomment-6882649150) and the
    sticky-wicket PATCH (issuecomment-6882662014)."""

    def test_s1_pipefail_turned_off_does_not_exempt(self):
        for command in ("set +o pipefail; pytest | tail -1",
                        "set -o pipefail; set +o pipefail; pytest | tail -1"):
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))

    def test_s2_outer_pipefail_is_not_inherited_by_a_child_shell(self):
        self.assertIsNotNone(hook.decide('set -o pipefail; bash -c "pytest | tail -1"'))

    def test_s3_subshell_or_conditional_pipefail_does_not_exempt(self):
        for command in ("(set -o pipefail); pytest | tail -1",
                        "false && set -o pipefail; pytest | tail -1"):
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))

    def test_s4_a_grouped_gate_is_denied(self):
        for command in ("{ pytest; } | tail -1", "(pytest) | tail -1"):
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))

    def test_s5_a_grouped_truncator_is_denied(self):
        self.assertIsNotNone(hook.decide("pytest | (tail -1)"))

    def test_s6_a_tail_after_a_non_pipe_separator_is_not_piped(self):
        """Second REFORGE (issuecomment-6884035774, operator "1 yes"): the rule is
        order-only, so a gate, a later pipe and a later tail deny even when that tail
        reads a file. An accepted, fail-closed over-deny."""
        self.assertIsNotNone(hook.decide("mise run check | tee log; tail -1 log"))
        self.assertIsNone(hook.decide("mise run check > log 2>&1; tail -3 log"))


class MaskedGate1368Reforge(unittest.TestCase):
    """harmonic-forge#1368 REFORGE (issuecomment-6882876419): pass-2 survivors
    (issuecomment-6882868464) and the extended AC1."""

    def test_a_wrapped_gate_piped_into_tail_is_denied(self):
        for command, gate in (('bash -c "pytest" | tail -1', "pytest"),
                              ("eval pytest | tail -1", "pytest"),
                              ('sh -c "mise run check" | tail -3', "mise run check")):
            with self.subTest(command=command):
                reason = hook.decide(command)
                self.assertIsNotNone(reason)
                self.assertIn(f"`{gate}`", reason)

    def test_a_wrapped_truncator_is_denied(self):
        self.assertIsNotNone(hook.decide('pytest | bash -c "tail -1"'))

    def test_a_piped_set_never_exempts(self):
        self.assertIsNotNone(hook.decide("set -o pipefail | cat; pytest -q | tail -1"))

    def test_a_substitution_is_read_whatever_the_outer_shell_set(self):
        self.assertIsNotNone(hook.decide("set -o pipefail; x=$(pytest | tail -1)"))

    def test_a_wrapped_non_gate_is_allowed(self):
        self.assertIsNone(hook.decide('bash -c "echo hi" | tail -1'))

    def test_the_message_offers_no_pipefail_remedy(self):
        self.assertNotIn("pipefail", hook.decide("pytest | tail -1"))


class MaskedGate1368ReforgePass1(unittest.TestCase):
    """harmonic-forge#1368 reforge pass-1 survivors (issuecomment-6883817713) and the
    sticky-wicket PATCH (issuecomment-6883830423)."""

    def test_s1_a_truncator_anywhere_in_a_piped_group_or_script(self):
        for command in ("pytest | { head -5; tail -3; }", "pytest | (cat; tail -1)",
                        "pytest | (sed 1d; tail -1)", 'pytest | bash -c "sed 1d; tail -1"',
                        "pytest | bash -c 'cat | tail -1'"):
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))

    def test_s2_backtick_and_quoted_substitutions_are_read(self):
        for command in ("x=`pytest | tail -1`", 'echo "$(pytest | tail -1)"'):
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))

    def test_s3_a_parse_error_elsewhere_keeps_the_deny(self):
        for command in ("mise run check 2>&1 | tail -3  # don't lose the summary",
                        "pytest | tail -1; bash -c \"'\""):
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))

    def test_s4_the_first_gate_stays_the_gate(self):
        self.assertIsNotNone(hook.decide("pytest | grep -v x | tail -1"))

    def test_a_comment_alone_does_not_deny(self):
        self.assertIsNone(hook.decide("echo don't # fine"))


class MaskedGate1368SecondReforge(unittest.TestCase):
    """harmonic-forge#1368 reforge pass-2 survivors (issuecomment-6884023933) under the
    order-only rule of the second REFORGE (issuecomment-6884035774)."""

    def test_a_line_break_after_the_pipe(self):
        for command in ("pytest |\n tail -1", "mise run check |\ntail -1"):
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))

    def test_if_while_case_bodies(self):
        for command in ("pytest | if true; then tail -1; fi",
                        "pytest | while true; do tail -1; break; done",
                        "pytest | case x in x) tail -1;; esac"):
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))

    def test_an_earlier_comment_that_does_not_parse(self):
        self.assertIsNotNone(hook.decide("# don't lose output\npytest | tail -1"))

    def test_a_pipe_recorded_only_on_the_reader(self):
        self.assertIsNotNone(hook.decide("{ pytest; } | tail -1"))

    def test_order_matters(self):
        for command in ("tail -3 log | grep x; pytest", "pytest > log; tail -3 log",
                        "git log | head -5; pytest",
                        # a pipe BEFORE the gate never counts, even with a tail after it
                        "git log | cat; pytest; tail -3 log"):
            with self.subTest(command=command):
                self.assertIsNone(hook.decide(command))

    def test_an_unparseable_script_is_read_as_raw_text(self):
        self.assertIsNotNone(hook.decide('bash -c "pytest | tail -1 # don\'t"'))


class MaskedGate1368FinalPass1(unittest.TestCase):
    """harmonic-forge#1368 final-reforge pass-1 survivors (issuecomment-6885144464),
    sticky-wicket PATCH (issuecomment-6885150729, correction 6885155066)."""

    def test_f1_a_gate_word_as_an_argument_is_not_a_gate(self):
        for command in ("git log --grep pytest | head -5 # don't",
                        "grep -rn ruff . | head  # it's"):
            with self.subTest(command=command):
                self.assertIsNone(hook.decide(command))
        self.assertIsNotNone(hook.decide("pytest | tail -1 # don't"))

    def test_f2_every_raw_gate_is_recognised(self):
        for gate, script in (("pytest", "pytest"), ("ruff", "ruff check x"),
                             ("mise run check", "mise run check"), ("mypy", "mypy ."),
                             ("tsc", "tsc -b"), ("eslint", "eslint ."), ("vitest", "vitest run"),
                             ("npm test", "npm test"), ("npm run", "npm run lint"),
                             ("gh pr checks", "gh pr checks 1"),
                             ("preclose_check.py", "python3 tools/gh/preclose_check.py --complete"),
                             # The parser gates only an l1-post dry run (final pass 2:
                             # the raw path now agrees with it, not with a regex copy).
                             ("l1-post --dry-run", "mise run l1-post x --dry-run")):
            with self.subTest(gate=gate):
                reason = hook.decide(f'bash -c "{script} | tail -1 # don\'t"')
                self.assertIsNotNone(reason)
                self.assertIn(gate, reason)

    def test_f3_nested_wrappers_are_read(self):
        for command in ("bash -c \"bash -c 'pytest | tail -1'\"",
                        'bash -c "bash -c \'bash -c \\"pytest | tail -1\\"\'"'):
            with self.subTest(command=command):
                self.assertIsNotNone(hook.decide(command))

    def test_f4_the_raw_fallback_needs_a_pipe(self):
        self.assertIsNone(hook.decide('bash -c "mise run check > log; tail -3 log # don\'t"'))
        self.assertIsNotNone(hook.decide('bash -c "mise run check | tail -3 # don\'t"'))


class MaskedGate1368FinalPass2(unittest.TestCase):
    """harmonic-forge#1368 final-reforge pass-2 survivor (issuecomment-6885329896),
    sticky-wicket PATCH (issuecomment-6885466922): the raw fallback runs the parser's
    own classifier, so parsed and unparseable text agree."""

    WRAPPED = (("timeout 600 pytest | tail -1", "pytest"),
               ("FOO=1 pytest | tail -1", "pytest"),
               ("./backend/.venv/bin/pytest | tail -1", "pytest"),
               ("env FOO=1 pytest | tail -1", "pytest"),
               ("nice -n 10 pytest | head -20", "pytest"),
               ("mise -C . run check | tail -1", "mise run check"))

    def test_wrapped_gates_deny_with_and_without_an_unparseable_comment(self):
        for command, gate in self.WRAPPED:
            for suffix in ("", "  # don't"):
                with self.subTest(command=command + suffix):
                    reason = hook.decide(command + suffix)
                    self.assertIsNotNone(reason)
                    self.assertIn(f"`{gate}`", reason)

    def test_an_unparseable_comment_never_changes_the_decision(self):
        commands = [c for c, _ in self.WRAPPED] + [
            "mise run check 2>&1 | tail -3", "pytest -q | tail -1",
            "mise run check | head -20", "ruff check x |& tail -5",
            "{ pytest; } | tail -1", "x=$(pytest | tail -1)",
            "mise run check > log 2>&1; tail -3 log", "echo check | tail -1",
            "git log | head -5", "mise run check | tee log",
            "git log --grep pytest | head -5", "grep -rn ruff . | head"]
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual(hook.decide(command) is None,
                                 hook.decide(command + "  # don't") is None)

    def test_the_fallback_uses_gate_of(self):
        """Mutation guard: the fallback has no gate list of its own."""
        original = hook.gate_of
        hook.gate_of = lambda argv: None
        try:
            self.assertIsNone(hook._raw_masked("timeout 600 pytest | tail -1 # don't"))
        finally:
            hook.gate_of = original
        self.assertEqual(hook._raw_masked("timeout 600 pytest | tail -1 # don't"), "pytest")


class Unpiped2241(unittest.TestCase):
    """harmonic-forge#2241: a gate that only reads or tests, piped straight into a final
    `tail`/`head`, runs without the pipe in Claude Code. Everything else is refused as
    before. Each wire test sets the session's variables itself."""

    EXAMPLE = "pytest -q x.py 2>&1 | tail -5"

    def _wire(self, command, *args, **env):
        base = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "LANE_AGENT")}
        payload = {"tool_name": "Bash", "cwd": "/w",
                   "tool_input": {"command": command, "description": "d", "timeout": 5}}
        done = subprocess.run([sys.executable, str(HOOK), *args], input=json.dumps(payload), text=True,
                              capture_output=True, env={**base, **env}, check=True, timeout=30)
        return json.loads(done.stdout)

    def assert_refused(self, command, *args, **env):
        out = self._wire(command, *args, **env)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(out["systemMessage"], hook.decide(command, cwd="/w"))
        self.assertNotIn("updatedInput", out["hookSpecificOutput"])

    def test_the_example_runs_without_the_pipe(self):
        out = self._wire(self.EXAMPLE, CLAUDECODE="1", LANE_AGENT="claude")["hookSpecificOutput"]
        self.assertEqual(out["updatedInput"],
                         {"command": "pytest -q x.py 2>&1", "description": "d", "timeout": 5})
        self.assertIn("Ran `pytest` without the final `tail`/`head`", out["additionalContext"])

    def test_the_rewrite_decides_no_permission(self):
        out = self._wire(self.EXAMPLE, CLAUDECODE="1")
        self.assertIn("updatedInput", out["hookSpecificOutput"])
        self.assertNotIn("permissionDecision", out["hookSpecificOutput"])

    def test_each_listed_gate_and_count_form(self):
        for gate in ("python3 -m pytest -q", "mise run check", "gh pr checks 12", "gh run view 5 --log",
                     "npm test", "ruff check .", "eslint src"):
            for cut in ("tail", "tail -5", "head -n 5", "tail -n5", "head -c 5", "tail -n +5"):
                with self.subTest(gate=gate, cut=cut):
                    found = hook.unpiped(f"cd /w && {gate} | {cut}")
                    self.assertIsNotNone(found)
                    self.assertEqual(found[0], f"cd /w && {gate}")

    #: One input per condition of `unpiped`: each is refused exactly as before.
    REFUSED = {
        "here-document": "cat <<X\npytest | tail -5",
        "more than a count after tail": "pytest -q | tail -5 > out.txt",
        "or, not a pipe": "pytest a | pytest b || tail -5",
        "a gate that is not listed": "tools/lane/cross_family_call.sh --x; pytest -q | tail -5",
        "the gate is not last": "pytest -q | grep FAILED | tail -5",
        "a script": "bash -c 'pytest -q; true' | tail -5",
        "a failure turned round": "! pytest -q | tail -3",
        "the shorter command is refused too": "mise run check | tail -3; pytest -q | tail -5",
        "in the background": "pytest -q | tail -5 &",
        "tail reads a file": "pytest -q | tail -5 log",
        "tail follows": "pytest -q | tail -f",
        "in a substitution": "x=$(pytest -q | tail -5)",
        "a write after the gate": "pytest -q; git push | tail -5",
        "an unlisted gate": "mise run check-full | tail -5",
        "does not parse": "pytest -q 'x | tail -5",
    }

    def test_every_other_case_is_refused_as_before(self):
        for why, command in self.REFUSED.items():
            with self.subTest(why=why):
                self.assertIsNone(hook.unpiped(command))
                self.assert_refused(command, CLAUDECODE="1")

    CUTS = (" | tail -5", "|tail -5", " |& head\n")
    #: Preclose pass 1: in each, the last command is not the whole command's exit status,
    #: or more than the named gate runs. Each is given a final cut by the test.
    NOT_LONE = (
        "for f in a b; do pytest $f; done", "if pytest a; then pytest b; fi", "(pytest a; pytest b)",
        "{ pytest a; pytest b; }", "f() { pytest -q; }", "pytest a; pytest b", "pytest a && pytest b",
        "pytest a | pytest b", "pytest a || true # && pytest", "{ pytest -q & }", "pytest -q a.py &",
        "!(pytest -q)", "!>/dev/null pytest a", "mise run check ::: check-full", "sudo -b pytest -q",
        "pytest -q\n", 'pytest "$(pytest a)"', "pytest $X", "pytest -q > f", "pytest a\\",
        "A\u00e9=1 pytest", "timeout \u0665 pytest", "env -u X pytest")
    #: Text in a plain shape that this hook refuses for another reason too.
    OTHER_REASON = ("pytest eval 'pytest; git push' | tail -5", "pytest eval cross_family_call.sh | tail -5",
                    "pytest eval 'pytest | tail -3' | tail -5")

    def test_only_a_lone_gate_is_accepted(self):
        for shorter in self.NOT_LONE:
            with self.subTest(shorter=shorter):
                self.assertIsNone(hook.unpiped(shorter + self.CUTS[0]))

    def test_a_command_refused_for_another_reason_keeps_that_refusal(self):
        for command in self.OTHER_REASON:
            with self.subTest(command=command):
                self.assertIsNotNone(hook._LONE_GATE.fullmatch(command.rsplit(" | ", 1)[0]))
                self.assertIsNone(hook.unpiped(command))
                self.assert_refused(command, CLAUDECODE="1")

    def test_a_long_run_of_blanks_is_read_quickly(self):
        started = time.monotonic()
        self.assertIsNone(hook.unpiped("pytest a; git push" + " " * 125000 + "x"))
        self.assertLess(time.monotonic() - started, 2)

    def test_each_plain_shape_around_the_gate(self):
        for shorter in ("cd '/w x' && pytest -q", "A=1 B= pytest -q", "timeout 600 pytest -q",
                        "cd /w && A=1 timeout 5m .venv/bin/python3.12 -m pytest -q 't.py::x[a|b]' 2>&1",
                        '.venv/bin/pytest -k "a or b" 2>/dev/null', "mise run check 2>&1"):
            for cut in self.CUTS:
                with self.subTest(shorter=shorter, cut=cut):
                    self.assertEqual(hook.unpiped(shorter + cut)[0], shorter)
                    self.assertIsNone(hook.decide(shorter))

    def test_a_codex_session_keeps_the_refusal(self):
        self.assert_refused(self.EXAMPLE, "--codex", CLAUDECODE="1")
        self.assert_refused(self.EXAMPLE, CLAUDECODE="1", LANE_AGENT="codex")
        self.assert_refused(self.EXAMPLE)

    def test_the_codex_wiring_passes_the_flag(self):
        wiring = (HOOK.parents[2] / ".codex" / "hooks.json").read_text(encoding="utf-8")
        lines = [line for line in wiring.splitlines() if HOOK.name in line]
        self.assertEqual(len(lines), 1)
        self.assertIn("--codex", lines[0])


class OneShotBudgetCalls1797(unittest.TestCase):
    """harmonic-forge#1797: a budget-spending one-shot call is a gate, so a truncated
    read of its single envelope is denied (TC1-TC7; TC6 is the suite above). Through a
    shell or `source`/`.` the call is found by word presence (sticky-wicket REFORGE).
    Every allow test carries a deny control on the same base command."""

    XF = "tools/lane/cross_family_call.sh --posture verify --cwd X --brief B"
    STICKY = "python3 tools/gh/sticky_receipt.py record --repo R --issue 1"

    def test_tc1_cross_family_piped_into_head_is_denied(self):
        self.assertIsNotNone(hook.decide(self.XF + " | head -c 300"))

    def test_tc1b_cross_family_through_a_shell_is_denied(self):
        """Kill check (a): every one of these fails if the shell-presence branch goes."""
        for opts in ("", "-oe pipefail", "--", "-euo pipefail", "--rcfile x",
                     "-o pipefail", "-O extglob", "+o posix", "--init-file r",
                     "-x --norc", "-x -o pipefail"):
            for shell in ("bash", "sh", "dash", "zsh", "ksh", "/usr/bin/bash"):
                with self.subTest(shell=shell, opts=opts):
                    self.assertIsNotNone(
                        hook.decide(f"{shell} {opts} {self.XF} | tee e.json | head -c 300"))

    def test_tc1b_dashdash_then_odd_path_is_denied(self):
        self.assertIsNotNone(hook.decide("bash -- -d/cross_family_call.sh | head"))

    def test_tc1b_source_and_dot_are_denied(self):
        for runner in ("source", "."):
            with self.subTest(runner=runner):
                self.assertIsNotNone(hook.decide(f"{runner} {self.XF} | head -c 300"))

    def test_shell_running_another_script_is_allowed(self):
        for runner in ("bash -o pipefail", "source", "."):
            with self.subTest(runner=runner):
                self.assertIsNone(hook.decide(f"{runner} other.sh | head"))
                # Deny control: the same runner on the budget call.
                self.assertIsNotNone(hook.decide(f"{runner} {self.XF} | head"))

    def test_tc2_through_tee_is_denied(self):
        self.assertIsNotNone(hook.decide(self.XF + " | tee out.json | head -c 300"))

    def test_tc3_redirected_to_files_is_allowed(self):
        self.assertIsNone(hook.decide(self.XF + " > out.json 2> err.log"))
        self.assertIsNone(hook.decide(f"bash {self.XF} > out.json 2> err.log"))
        # Deny control: the same command piped into head.
        self.assertIsNotNone(hook.decide(self.XF + " 2> err.log | head"))

    def test_tc4_sticky_record_xf_into_tail_is_denied(self):
        self.assertIsNotNone(hook.decide(self.STICKY + " --xf | tail -5"))

    def test_tc4_sticky_record_xf_through_a_shell_is_denied(self):
        self.assertIsNotNone(hook.decide(
            "bash -oe pipefail tools/gh/sticky_receipt.py record --xf | tail -5"))

    def test_tc4b_sticky_record_without_xf_is_allowed(self):
        self.assertIsNone(hook.decide(self.STICKY + " --attach | tail -5"))
        # Deny control.
        self.assertIsNotNone(hook.decide(self.STICKY + " --attach --xf | tail -5"))

    def test_sticky_xf_is_a_raw_word_never_a_basename(self):
        """Kill check (b): basename matching of `--xf` denies the allowed form."""
        for extra in ("--comment-url=https://x/--xf", "--note a/--xf",
                      "--xf-note n"):
            with self.subTest(extra=extra):
                self.assertIsNone(hook.decide(f"{self.STICKY} {extra} | tail -5"))
                # Deny control: the same command with the real flag.
                self.assertIsNotNone(hook.decide(f"{self.STICKY} {extra} --xf | tail -5"))

    def test_sticky_record_is_a_raw_word_never_a_basename(self):
        cmd = "python3 tools/gh/sticky_receipt.py show --file a/record --xf | tail -5"
        self.assertIsNone(hook.decide(cmd))
        # Deny control.
        self.assertIsNotNone(hook.decide(cmd.replace(" show ", " record ")))

    def test_tc5_name_as_data_is_allowed(self):
        self.assertIsNone(hook.decide("echo cross_family_call.sh | head"))
        self.assertIsNone(hook.decide("echo sticky_receipt.py record --xf | head"))
        # Deny control: the same word after a shell is the call.
        self.assertIsNotNone(hook.decide("bash cross_family_call.sh | head"))

    def test_tc7_help_is_denied_accepted_over_deny(self):
        """Accepted over-deny (sticky-wicket REFORGE change 3): there is no help
        exemption, since reading an option value as `--help` let a real call through."""
        self.assertIsNotNone(hook.decide("tools/lane/cross_family_call.sh --help | head"))
        self.assertIsNotNone(hook.decide(self.XF + " --out --version | head"))
        self.assertIsNotNone(hook.decide(self.STICKY + " --xf --help | head"))
        self.assertIsNotNone(hook.decide(f"bash --rcfile --help {self.XF} | head"))

    def test_gate_and_write_in_one_command_is_denied(self):
        """The same classifier feeds the gate-and-write deny (handoff alternative 1)."""
        self.assertIsNotNone(hook.decide(self.XF + " > env.json && git push"))
        self.assertIsNotNone(hook.decide(f"bash {self.XF} > env.json && git push"))

    def test_outer_argv_of_a_c_command_is_classified(self):
        """Kill check (c): removing `_argvs`' pre-`continue` budget yield makes this
        gate-and-write pass unseen (the `-c` is the script's own argument)."""
        cmd = f"bash {self.XF} --out -c y && git push"
        self.assertEqual(hook.find(cmd), ("cross_family_call.sh", "git push"))
        self.assertIsNotNone(hook.decide(cmd))
        # Allow control: no write after it.
        self.assertIsNone(hook.decide(f"bash {self.XF} --out -c y > e.json"))

    def test_xf_a_c_after_the_script_is_denied(self):
        self.assertIsNotNone(hook.decide(f"bash {self.XF} --out -c | head"))
        self.assertIsNotNone(hook.decide(f"bash -x {self.XF} -c | tail -3"))

    def test_bash_c_is_left_to_the_reparse(self):
        self.assertIsNotNone(hook.decide('bash -c "' + self.XF + ' | head"'))
        self.assertIsNotNone(hook.decide("bash -c 'cd /x && ./cross_family_call.sh' | head"))
        # Allow control: the reparsed string holds no gate.
        self.assertIsNone(hook.decide("bash -c 'echo ok' | head"))

    def test_accepted_over_deny_shell_options_that_do_not_run_the_call(self):
        """Accepted over-deny (sticky-wicket REFORGE): the call does not run here, but
        presence is read without the shell's option grammar. Nothing spends budget,
        and the deny names the split form."""
        for cmd in (f"bash -n {self.XF} | head",
                    f"bash -D {self.XF} | head",
                    f"bash --dump-strings {self.XF} | tail -1",
                    "bash -s cross_family_call.sh <<< 'printf ok' | head",
                    "bash -xs cross_family_call.sh < cmds | head",
                    f"bash -ec 'echo ok' {self.XF} | head",
                    f"bash -x -c 'echo ok' {self.XF} | head"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(hook.decide(cmd))

    def test_plain_bash_c_with_the_call_as_dollar_zero_is_denied(self):
        """Accepted over-deny (sticky-wicket PATCH issuecomment-7565387871, change 4):
        the budget scan reads the shell's raw later words, never the `-c` unwrap, so a
        plain `bash -c '…' <xf>` is denied whether or not the string runs `$0`. The
        call does not run when it does not, so nothing spends budget."""
        for flag in ("-c", "-lc", "--command"):
            with self.subTest(flag=flag):
                self.assertIsNotNone(hook.decide(f"bash {flag} 'echo ok' {self.XF} | head"))
                self.assertIsNotNone(
                    hook.decide(f"bash {flag} 'bash \"$0\"' {self.XF} | head"))
        # Allow control: no budget word at all.
        self.assertIsNone(hook.decide("bash -c 'echo ok' other.sh | head"))

    # --- reforge pass-1 survivors (sticky-wicket PATCH issuecomment-7565387871) ---

    def test_s1_c_dashdash_string_is_denied(self):
        """Survivor 1: `_script_arg` reads `--` as the script and the unwrap yields
        `['--', string]`; the raw scan finds the call inside the string."""
        for cmd in (f"bash -c -- '{self.XF}' | head",
                    f"bash -ec -- '{self.XF}' | tail -3",
                    f"sudo bash -c -- '{self.XF}' | tail",
                    f"bash -c \"bash -c -- '{self.XF}'\" | head",
                    f"bash -ec -- '{self.STICKY} --xf' | tail -5"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(hook.decide(cmd))
        # Allow control: the same form redirected to a file.
        self.assertIsNone(hook.decide(f"bash -c -- '{self.XF}' > e.json"))

    def test_s1_c_dashdash_gate_then_write_is_denied(self):
        cmd = f"bash -c -- '{self.XF}' > e.json && gh pr merge 1"
        self.assertEqual(hook.find(cmd), ("cross_family_call.sh", "gh pr merge"))
        self.assertIsNotNone(hook.decide(cmd))

    def test_s3_write_then_gate_inside_c_is_allowed(self):
        """Survivor 3: the outer argv of a `-c` command is not classified again as a
        whole, so the string's write is not counted after its gate (origin/main)."""
        for cmd in ("bash -c 'git push && pytest -q'",
                    "bash -lc 'git commit -m wip; pytest -q'",
                    "bash -c 'git push && gh pr checks 12 --watch'"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(hook.decide(cmd))
                self.assertEqual(hook.find(cmd)[1], None)
        # Deny control: the gate runs first.
        self.assertIsNotNone(hook.decide("bash -c 'pytest -q && git push'"))

    def test_s5_exec_dollar_zero_is_denied(self):
        """Survivor 5: `bash -lc 'exec "$0"' <xf>` unwraps to a `$0` program; the raw
        scan of the shell's later words finds `<xf>`."""
        self.assertIsNotNone(hook.decide(
            "bash -lc 'exec \"$0\"' tools/lane/cross_family_call.sh | tee e.json | tail -5"))
        self.assertIsNotNone(hook.decide(
            "bash -lc 'exec \"$0\" \"$@\"' tools/gh/sticky_receipt.py record --xf | tail -5"))
        # Allow control: `$0` is another script.
        self.assertIsNone(hook.decide("bash -lc 'exec \"$0\"' other.sh | tail -5"))

    def test_s6_unparseable_c_string_is_denied(self):
        """Survivor 6: a `-c` string with a later syntax error hides nothing; bash runs
        the call before reporting the error, and the raw scan needs no parse."""
        self.assertIsNotNone(hook.decide(
            "bash -c 'tools/lane/cross_family_call.sh;\necho \"' | head"))
        # Allow control: the same string with no budget word.
        self.assertIsNone(hook.decide("bash -c 'tools/lane/other.sh;\necho \"' | head"))

    def test_change3_raw_fallback_scans_the_shell_words(self):
        """Change 3: an unparseable command falls to `_raw_masked`, whose segment is
        read with shells NOT unwrapped (else `$0` is the program)."""
        cmd = "bash -lc 'exec \"$0\"' tools/lane/cross_family_call.sh | tail\necho \"x"
        with self.assertRaises(ValueError):
            hook.find(cmd)
        self.assertEqual(hook._raw_masked(cmd), "cross_family_call.sh")
        self.assertIsNotNone(hook.decide(cmd))
        # Allow control.
        self.assertIsNone(hook.decide(cmd.replace("cross_family_call.sh", "other.sh")))
        # With an ordinary gate first, only change 3 finds the call at its own
        # segment: the round-2 survivor-C fallback runs only when no gate is found.
        first = "pytest -q && bash -lc 'exec \"$0\"' tools/lane/cross_family_call.sh | tail  # don't"
        with self.assertRaises(ValueError):
            hook.find(first)
        self.assertEqual(hook._raw_masked(first), "cross_family_call.sh")

    def test_budget_detection_needs_no_script_arg_or_shell_unwrap(self):
        """No budget-detection path depends on `_script_arg` or a shell-unwrapping
        `strip_invocation_prefix`: with both disabled, every budget deny still holds."""
        from unittest import mock  # noqa: PLC0415
        real = hook.shell_parse.strip_invocation_prefix
        cases = [f"bash -c -- '{self.XF}' | head",
                 f"bash -c '{self.XF}' | head",
                 f"bash -lc 'exec \"$0\"' {self.XF} | tail",
                 f"eval '{self.XF}' | head",
                 "bash -c 'tools/lane/cross_family_call.sh;\necho \"' | head",
                 f"bash -c -- '{self.XF}' && git push"]
        with mock.patch.object(hook, "_script_arg", lambda argv: None), \
                mock.patch.object(hook.shell_parse, "strip_invocation_prefix",
                                  lambda tokens, unwrap_shells=True: real(tokens, False)):
            for cmd in cases:
                with self.subTest(cmd=cmd):
                    self.assertIsNotNone(hook.decide(cmd))

    def test_s2_budget_deny_message_keeps_the_envelope(self):
        """Survivor 2: a budget call's split form uses the script's own output flag,
        names no shared gate log, merges no stderr and deletes nothing."""
        xf = hook.decide(self.XF + " | head", cwd="/w")
        self.assertIn("--out <unique path>", xf)
        sticky = hook.decide(self.STICKY + " --xf | tail -5", cwd="/w")
        self.assertIn("without the pipe", sticky)
        # Round-2 survivor G: the sticky_receipt split form's own `--out` instructions.
        self.assertIn("own fresh `--out` file", sticky)
        self.assertIn("in a separate call", sticky)
        for reason in (xf, sticky):
            with self.subTest(reason=reason):
                for banned in ("2>&1", "rm ", "delete", ".claude/cache"):
                    self.assertNotIn(banned, reason)
        # Control: an ordinary gate keeps the gate-log split form.
        self.assertIn("2>&1", hook.decide("pytest -q | head", cwd="/w"))

    def test_s7_budget_deny_through_main(self):
        """Survivor 7: the PreToolUse entry point denies a budget call, and a leading
        `bash -c` whose `$0` is the call."""
        for cmd in (self.XF + " | head -c 300",
                    f"bash -lc 'exec \"$0\"' {self.XF} | tail -5"):
            with self.subTest(cmd=cmd):
                out = subprocess.run(
                    [sys.executable, str(HOOK)],
                    input=json.dumps({"tool_name": "Bash", "cwd": "/w",
                                      "tool_input": {"command": cmd}}),
                    capture_output=True, text=True, check=True)
                data = json.loads(out.stdout)
                self.assertEqual(data["hookSpecificOutput"]["permissionDecision"], "deny")
                self.assertIn("--out <unique path>",
                              data["hookSpecificOutput"]["permissionDecisionReason"])
        out = subprocess.run([sys.executable, str(HOOK)],
                             input=json.dumps({"tool_name": "Bash", "tool_input": {
                                 "command": self.XF + " --out e.json"}}),
                             capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(out.stdout), {})

    def test_accepted_over_denies_of_the_raw_scan(self):
        """Accepted over-denies (PATCH issuecomment-7565387871): none spends budget."""
        for cmd in ("bash -c 'grep cross_family_call.sh f' | head",
                    f"bash -c ': {self.XF}' | head"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(hook.decide(cmd))
        # Allow controls: the same words outside a shell.
        self.assertIsNone(hook.decide("grep -rn cross_family_call.sh tools | head"))
        self.assertIsNone(hook.decide("find . -name cross_family_call.sh | head"))

    def test_documented_residuals(self):
        """Residuals (PATCH issuecomment-7565387871, pass-1 survivor 4): a shell behind
        an unknown wrapper, a gate and write inside one `-c --` string, and a call read
        from stdin. Round-2 survivor B: python's `-u` read as value-taking hides the
        script word, as on main. Pinned so a change to them is deliberate."""
        # harmonic-forge#2073 AC4: `bash -c -- S` now reads S, so the two `-c --`
        # residuals are held (OptionValueReaders2073.test_ac4_c_dashdash_held).
        for cmd in (f"bash <<< '{self.XF}' | head",
                    "python3 -u tools/gh/sticky_receipt.py record --xf | tail -5",
                    "python3 -u tools/hooks/preclose_check.py --complete | tail"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(hook.decide(cmd))

    def test_accepted_over_deny_echo_bash_c(self):
        """Accepted over-deny, pre-existing (`_script_arg` scans for a shell word
        anywhere in argv): the quoted string after `echo bash -c` is re-parsed."""
        self.assertIsNotNone(hook.decide("echo bash -c 'pytest -q' | head"))
        # Allow control: no gate in the string.
        self.assertIsNone(hook.decide("echo bash -c 'ls' | head"))

    # --- reforge round-2 survivors (sticky-wicket PATCH issuecomment-7566551621) ---

    def test_ra_budget_message_when_another_gate_comes_first(self):
        """Survivor A: a budget call anywhere before the truncator names the deny, so
        the envelope is kept, not sent to the shared gate log and deleted."""
        for cmd in (f"pytest -q && {self.XF} | tee e.json | head -c 300",
                    f"pytest -q && {self.XF} | tee e.json | head -c 300  # don't"):
            with self.subTest(cmd=cmd):
                reason = hook.decide(cmd, cwd="/w")
                self.assertIn("harmonic-forge#1797", reason)
                self.assertIn("--out <unique path>", reason)
                for banned in ("2>&1", "rm ", ".claude/cache"):
                    self.assertNotIn(banned, reason)
        # Control: an ordinary gate alone keeps the gate-log form.
        self.assertIn("2>&1", hook.decide("pytest -q | head", cwd="/w"))
        self.assertIn("2>&1", hook.decide("pytest -q | head  # don't", cwd="/w"))

    def test_rc_raw_fallback_reads_a_split_c_string(self):
        """Survivor C: unparseable text whose raw split cuts a quoted `-c` string still
        denies a shell holding the call (accepted over-deny, named in the docstring)."""
        cmd = f"bash -c 'cd /w; exec \"$0\"' {self.XF} | tee e.json | tail -5  # don't"
        with self.assertRaises(ValueError):
            hook.find(cmd)
        self.assertEqual(hook._raw_masked(cmd), "cross_family_call.sh")
        self.assertIn("harmonic-forge#1797", hook.decide(cmd, cwd="/w"))
        # Allow control: another script in the call's place.
        self.assertIsNone(hook.decide(cmd.replace(self.XF, "other.sh")))

    def test_rf_unparseable_nested_c_keeps_the_budget_gate(self):
        """Survivor F: a nested `-c` string that does not parse no longer aborts
        `find()`, so the shell's raw-scan budget gate counts against the write."""
        cmd = "bash -c 'tools/lane/cross_family_call.sh;\necho \"'; git push"
        self.assertEqual(hook.find(cmd), ("cross_family_call.sh", "git push"))
        self.assertIn("harmonic-forge#1337", hook.decide(cmd))
        # Allow control: another script in the call's place.
        self.assertIsNone(hook.decide(cmd.replace("cross_family_call.sh", "other.sh")))

    def test_rd_bash_command_budget_yield_feeds_gate_and_write(self):
        """Survivor D: `bash --command S <xf>` has no `_script_arg`; the post-unwrap
        budget yield in `_argvs` is what counts it against a later write."""
        cmd = f"bash --command 'exec \"$0\" \"$@\"' {self.XF} --out e.json && gh pr merge 1"
        self.assertEqual(hook.find(cmd), ("cross_family_call.sh", "gh pr merge"))
        self.assertIsNotNone(hook.decide(cmd))
        # Allow control: no write after it.
        self.assertIsNone(hook.decide(
            f"bash --command 'exec \"$0\" \"$@\"' {self.XF} --out e.json"))

    def test_re_ksh_c_gate_then_write_is_denied(self):
        """Survivor E: `ksh -c` is unwrapped like the other shells (no pipe involved)."""
        self.assertEqual(hook.find("ksh -c 'pytest -q && git push'"), ("pytest", "git push"))
        self.assertIsNotNone(hook.decide("ksh -c 'pytest -q && git push'"))
        # Allow control: the write runs first.
        self.assertIsNone(hook.decide("ksh -c 'git push && pytest -q'"))


class MergeKindThroughAdapters1622(unittest.TestCase):
    """harmonic-forge#1622: write_of reads the merge kind through gh_argv_adapters."""

    GATE = "mise run check"

    def test_ac1_a_rest_merge_after_a_gate_is_held(self):
        for flag in ("-X", "--method"):
            with self.subTest(flag=flag):
                cmd = f"{self.GATE} && gh api {flag} PUT repos/vitalharmony/harmonic-forge/pulls/5/merge"
                self.assertEqual(hook.find(cmd), (self.GATE, "gh pr merge"))
                self.assertIsNotNone(hook.decide(cmd))

    def test_a_rest_read_of_a_pr_is_not_a_write(self):
        cmd = f"{self.GATE} && gh api repos/vitalharmony/harmonic-forge/pulls/5"
        self.assertEqual(hook.find(cmd), (self.GATE, None))
        self.assertIsNone(hook.decide(cmd))

    def test_the_cli_merge_after_a_gate_is_still_held(self):
        cmd = f"{self.GATE} && gh pr merge 5 --repo vitalharmony/harmonic-forge"
        self.assertEqual(hook.find(cmd), (self.GATE, "gh pr merge"))

    def test_ac1_an_unprovable_call_after_a_gate_is_held(self):
        """Fail-closed: an alias merge_target cannot prove is not a merge
        (test_gh_argv_adapters.py's `unprovable_alias`) is held as a write."""
        cmd = f"{self.GATE} && gh triage-done 12 --repo o/r"
        self.assertEqual(hook.find(cmd), (self.GATE, "gh pr merge"))
        self.assertIsNotNone(hook.decide(cmd))

    def test_an_unloadable_flag_table_holds_a_merge_after_a_gate(self):
        """Fail-closed (preclose pass 1, S1): a corrupt gh_flag_table.json raises a
        ValueError, which decide()'s parse-error catch must not turn into an allow."""
        from unittest import mock  # noqa: PLC0415

        def corrupt():
            raise json.JSONDecodeError("conflict markers", "<<<<<<<", 0)

        cmd = f"{self.GATE} && gh pr merge 5 --repo o/r"
        with mock.patch.object(hook.gh_argv_adapters.gh_argv, "load_table", corrupt):
            self.assertEqual(hook.find(cmd), (self.GATE, "gh pr merge"))
            self.assertIsNotNone(hook.decide(cmd))


#: harmonic-forge#2073's label for an env whose options the hook does not model.
HELD_ENV = "env (opaque options)"


class RunnerMergeHeld2063(unittest.TestCase):
    """harmonic-forge#2063: a gh merge behind a runner this hook does not know, or
    behind a known runner with an unlisted value flag, is held to gate-then-write."""

    GATE = "mise run check"
    REST = "gh api -X PUT repos/o/r/pulls/5/merge"
    CLI = "gh pr merge 5 -R o/r"
    PROBLEM = (
        f"setsid {REST}",
        f"flock /tmp/l {CLI}",
        f"sudo -g staff {CLI}",
        f"echo 5 | xargs {REST}",
        f"ionice -c 3 {CLI}",
        f"watch -n 5 {REST}",
        f"find . -maxdepth 0 -exec {CLI} ';'",
        f"parallel {REST} ::: 1",
        f"env -S '{CLI}'",
        f"script -qc '{REST}' /dev/null",
    )

    def test_ac1_each_problem_command_is_held(self):
        for tail in self.PROBLEM:
            with self.subTest(tail=tail):
                cmd = f"{self.GATE} && {tail}"
                self.assertEqual(hook.find(cmd), (self.GATE, "gh pr merge"))
                message = hook.decide(cmd)
                self.assertIsNotNone(message)
                self.assertIn(self.GATE, message)
                self.assertIn("gh pr merge", message)

    def test_ac1_both_cli_and_rest_forms_are_covered(self):
        self.assertTrue(any(self.CLI in tail for tail in self.PROBLEM))
        self.assertTrue(any(self.REST in tail for tail in self.PROBLEM))

    def test_ac2_a_non_merge_behind_the_same_runners_is_allowed(self):
        for tail in ("setsid ls", "flock /tmp/l ls", "xargs echo"):
            with self.subTest(tail=tail):
                cmd = f"{self.GATE} && {tail}"
                self.assertEqual(hook.find(cmd), (self.GATE, None))
                self.assertIsNone(hook.decide(cmd))

    def test_residual_a_dynamic_command_word_after_a_gate_is_held(self):
        """Pinned accepted residual: narrowing it must fail this test."""
        self.assertIsNotNone(hook.decide(f'{self.GATE} && "$PY" x.py'))

    # Preclose pass 1, survivor S1 (issuecomment-7923317778): an unlisted wrapper
    # flag's value whose basename is git or mise must not skip merge_target.
    S1_REPROS = (
        f"sudo -g git {CLI}",
        f"/usr/bin/time -o /tmp/git {CLI}",
        f"sudo -D /tmp/mise {CLI}",
        f"env -C mise {REST}",
    )

    def test_s1_a_flag_value_read_as_git_or_mise_still_holds_the_merge(self):
        for tail in self.S1_REPROS:
            with self.subTest(tail=tail):
                cmd = f"{self.GATE} && {tail}"
                self.assertEqual(hook.find(cmd), (self.GATE, "gh pr merge"))
                self.assertIsNotNone(hook.decide(cmd))

    def test_s1_git_and_mise_writes_keep_their_own_labels(self):
        for tail, write in (('git commit -m "gh fix"', "git commit"),
                            ("git push origin x", "git push"),
                            ("mise run commit", "mise run commit"),
                            ("mise exec -- gh pr merge 5 -R o/r", "gh pr merge")):
            with self.subTest(tail=tail):
                self.assertEqual(hook.find(f"{self.GATE} && {tail}"), (self.GATE, write))

    def test_s1_git_and_mise_non_writes_without_gh_stay_allowed(self):
        for tail in ("git status", "sudo -g git ls", "mise run lint", "mise exec -- ls"):
            with self.subTest(tail=tail):
                self.assertEqual(hook.find(f"{self.GATE} && {tail}"), (self.GATE, None))

    def test_residual_s1_a_git_read_naming_gh_after_a_gate_is_held(self):
        """Pinned consequence of the S1 fix: git reaches merge_target too."""
        self.assertEqual(hook.find(f"{self.GATE} && git log --grep gh"), (self.GATE, "gh pr merge"))
class ScriptWordAsArgument2070(unittest.TestCase):
    """harmonic-forge#2070: an `eval` or shell word passed as an argument no longer
    hides the command's own write (or gate), and every later runner word's script is
    read, so an option value of `eval` cannot hide a real `bash -c`."""

    def assert_held(self, command: str, gate: str, write: str) -> None:
        self.assertEqual(hook.find(command), (gate, write))
        self.assertIsNotNone(hook.decide(command))

    def test_ac1_the_command_itself_is_classified(self):
        for command, write in (
            ("mise run check && gh pr merge 5 -R o/r -t eval -b ok", "gh pr merge"),
            ("mise run check && git commit -m x -m eval -m ok", "git commit"),
            ("mise run check && git push origin eval ok", "git push"),
            ("mise run check && mise run commit eval x", "mise run commit"),
            ("mise run check && python3 tools/gh/l1_post.py --issue 1 --note eval x",
             "l1_post.py"),
        ):
            with self.subTest(command=command):
                self.assert_held(command, "mise run check", write)

    def test_ac1_a_gate_hidden_the_same_way_is_seen(self):
        self.assert_held("pytest -k eval tests && git push", "pytest", "git push")
        self.assert_held("mise run check -- eval x && git push", "mise run check", "git push")

    def test_ac2_an_option_value_eval_does_not_hide_a_real_bash_c(self):
        for runner in ("env -u eval", "echo a | xargs -I eval", "env -C eval", "sudo -u eval"):
            command = f'mise run check && {runner} bash -c "git push"'
            with self.subTest(command=command):
                self.assert_held(command, "mise run check", "git push")

    def test_ac3_a_runner_before_the_shell_still_reads_its_script(self):
        self.assert_held('mise run check && xargs bash -c "pytest && git push"',
                         "mise run check", "git push")
        self.assert_held('mise run check && sudo bash -c "git push"', "mise run check", "git push")

    def test_ac4_a_script_with_no_write_is_still_allowed(self):
        for tail in ('bash -c "echo hi"', "eval echo hi", 'xargs bash -c "echo hi"',
                     'timeout 5 bash -c "ls"', "echo eval"):
            command = f"mise run check && {tail}"
            with self.subTest(command=command):
                self.assertEqual(hook.find(command), ("mise run check", None))
                self.assertIsNone(hook.decide(command))

    def test_a_runner_in_program_position_is_not_yielded_again(self):
        for command, runner in (("bash -c 'echo hi'", "bash"), ("eval echo hi", "eval")):
            with self.subTest(command=command):
                heads = [argv[0] for argv in hook._argvs(command) if argv]
                self.assertNotIn(runner, heads)

    def test_ac5_accepted_over_deny_the_commit_follows_its_script(self):
        self.assert_held('git commit -m x -m eval -m "mise run check"',
                         "mise run check", "git commit")


class ScriptWordAsArgumentPatch2070(ScriptWordAsArgument2070):
    """harmonic-forge#2070 preclose pass 1 sticky-wicket PATCH
    (issuecomment-7931879392): one extra read, of the first shell after an
    option-value `eval`, before the eval's joined script; no suffix re-read."""

    def test_an_unparseable_script_still_holds_the_write(self):
        for command in ('mise run check && env -u eval bash -c "echo \'x" ; git push',
                        "mise run check && git push origin eval \"a 'b\""):
            with self.subTest(command=command):
                self.assert_held(command, "mise run check", "git push")

    def test_a_shell_with_no_script_after_an_eval_is_skipped(self):
        self.assert_held("mise run check && env -u eval bash x && git push",
                         "mise run check", "git push")

    def test_the_shell_after_an_option_value_eval_runs_first(self):
        command = 'env -u eval bash -c "git push && mise run check"'
        self.assertEqual(hook.find(command), ("mise run check", None))
        self.assertIsNone(hook.decide(command))

    def test_a_prefixed_runner_script_is_read_once(self):
        for command in ('timeout 60 bash -c "git push && mise run check"',
                        'sudo bash -c "git push && mise run check"',
                        'xargs bash -c "git push && mise run check"',
                        'env eval "git push; mise run check"'):
            with self.subTest(command=command):
                self.assertIsNone(hook.decide(command))

    def test_many_eval_words_are_not_re_read(self):
        command = "mise run check && git push origin " + " ".join(["eval"] * 48)
        self.assertLess(len(list(hook._argvs(command))), 10)
        self.assertEqual(hook.find(command), ("mise run check", "git push"))

    def test_the_first_shell_after_the_eval_is_read(self):
        # Pass-2 survivor 1: a later shell word is that script's argument, not a runner.
        self.assert_held('mise run check && env -u eval bash -c "git push" sh',
                         "mise run check", "git push")

    def test_the_extra_read_is_for_an_eval_only(self):
        # Pass-2 survivor 2: the words after a real `-c` string are positional
        # parameters, so the second `bash -c` never runs and its gate is not seen.
        command = 'bash -c "git push" bash -c "mise run check"'
        self.assertIsNone(hook.find(command)[1])
        self.assertIsNone(hook.decide(command))

    def test_accepted_over_deny_an_option_value_eval_reads_both_scripts(self):
        # Pass-2 survivors 3 and 4, accepted fail-closed over-denies: the hook cannot
        # tell an option-value `eval` from one that runs without a program-position
        # model (R-0381), so it reads the shell's script and the eval's joined script.
        # Dropping either read reopens `eval bash -c x "; git push"`, which runs a push.
        self.assert_held('env -u eval bash -c "echo x; git push; mise run check"',
                         "mise run check", "git push")
        self.assert_held("mise run check && bash -c 'echo eval bash -c \"git push\"'",
                         "mise run check", "git push")
        # The same over-approximation main already holds without the eval.
        self.assert_held('mise run check && echo bash -c "git push"',
                         "mise run check", "git push")

    def test_a_real_eval_keeps_its_joined_script(self):
        self.assert_held('mise run check && eval bash -c x "; git push"',
                         "mise run check", "git push")


class OptionValueReaders2073(unittest.TestCase):
    """harmonic-forge#2073: an option value no longer hides the command or script.
    `env` with an option the hook does not model fails closed as an opaque write
    (AC1), and a shell's `-c` reads every later word as a command line (AC3, AC4)."""

    GATE = "mise run check && "
    XF = OneShotBudgetCalls1797.XF

    def held(self, cmd):
        return hook.find(cmd)[1]

    def test_ac1_env_value_option_held(self):
        for tail in ("env -C /tmp git commit -m x",
                     "env -C bash git commit -a -c HEAD",
                     'env -S "git push origin main"',
                     "env -iC /tmp git push",
                     "env --ch /tmp git push",
                     "nohup env -C /tmp git push"):
            with self.subTest(tail=tail):
                self.assertEqual(self.held(self.GATE + tail), "env (opaque options)")

    def test_ac1_every_value_option_is_held(self):
        """Pass 1 survivor 7: one option each, so none can join the no-value set."""
        for option in ("-C", "--chdir", "-a", "--argv0", "-S", "--split-string", "--env0-from"):
            with self.subTest(option=option):
                self.assertEqual(self.held(f"{self.GATE}env {option} /tmp git push"), HELD_ENV)
        self.assertEqual(self.held(self.GATE + "env -S '-C /tmp git push'"), HELD_ENV)

    def test_the_option_walk_goes_on_past_read_options_and_other_envs(self):
        """Pass 1 survivors 2 and 7: neither a read option, `--` nor an earlier env
        ends the scan."""
        for tail in ("env -u X -C /tmp git push",
                     "env -uX -C /tmp git push",
                     "env --unset=X -C /tmp git push",
                     "env -i -C /tmp git push",
                     "env -u X env -C /tmp git push",
                     "env X=1 env -C /tmp git push",
                     "env -- env -C /tmp git push",
                     "env -i -- env -S 'git push'",
                     "env -- nohup env --chdir /tmp git push",
                     "exec -a env -- env -C /tmp git push"):
            with self.subTest(tail=tail):
                self.assertEqual(self.held(self.GATE + tail), HELD_ENV)

    def test_an_env_behind_a_wrapper_this_hook_knows_is_read(self):
        """Pass 1 survivor 3."""
        for tail in ("sudo env -S 'git push'",
                     "sudo -u me env -S 'git push'",
                     "uv run env -iC /tmp git push",
                     "mise exec -- env -S 'git push'",
                     "mise x -- sudo env -S 'git push'",
                     "/usr/bin/env env -S 'git push'",
                     "/usr/bin/nohup env -S 'git push'"):
            with self.subTest(tail=tail):
                self.assertEqual(self.held(self.GATE + tail), HELD_ENV)

    def test_env_is_read_wherever_it_sits(self):
        """Pass 2 survivors 3 and 5 to 7: no wrapper before `env` hides it, whether or
        not this hook knows the wrapper, and a joined option is read."""
        for tail in ("/usr/bin/env -S 'git push'",
                     "timeout 10m /usr/bin/env -S 'git push'",
                     "timeout 5s env -S 'git push'",
                     "timeout 10m sudo env -iC /t git push",
                     "stdbuf -oL /usr/bin/env -S 'git push'",
                     "sudo env '-Sgit push'",
                     "env '--split-string=git push'",
                     "setsid env -S 'git push'",
                     "xargs env -C /t git push",
                     "find . -exec env -S 'git push' ';'",
                     "sudo -g x env -S 'git push'",
                     "coproc env -S 'git push'"):
            with self.subTest(tail=tail):
                self.assertEqual(self.held(self.GATE + tail), HELD_ENV)

    def test_rr2_env_as_data_is_held(self):
        """Ruled residual RR2: word presence, so an `env` that never runs is held."""
        for tail in ("exec -a env -l /usr/bin/true", "echo env -C x", "git log --grep env -n 3"):
            with self.subTest(tail=tail):
                self.assertEqual(self.held(self.GATE + tail), HELD_ENV)

    def test_a_redirect_never_ends_the_env_options(self):
        """Pass 2 survivor 2: the parser leaves a redirect's descriptor in the words."""
        for tail in ("env 2>/dev/null -S 'git push'",
                     "env -i 2>/dev/null -iC /t git push",
                     "env -u 2>/dev/null X -S 'git push'"):
            with self.subTest(tail=tail):
                self.assertEqual(self.held(self.GATE + tail), HELD_ENV)

    def test_a_gate_in_the_env_commands_own_substitution_comes_first(self):
        """Pass 2 survivor 4: bash runs `$(pytest -q)` before the commit."""
        self.assertEqual(hook.find('env -C /repo git commit -m "$(pytest -q)"'), ("pytest", HELD_ENV))

    def test_an_env_inside_a_script_or_substitution_is_read(self):
        """Pass 2 survivor 10."""
        for tail in ("bash -c \"env -S 'git push'\"", "echo \"$(env -S 'git push')\""):
            with self.subTest(tail=tail):
                self.assertEqual(self.held(self.GATE + tail), HELD_ENV)

    def test_every_word_after_an_eval_values_shell_is_read(self):
        """Pass 2 survivor 11: `eval` is `-u`'s value, and `--` precedes the script."""
        self.assertEqual(self.held(self.GATE + "env -u eval bash -c -- 'git push'"), "git push")

    def test_a_named_write_replaces_the_opaque_label(self):
        self.assertEqual(self.held(self.GATE + "env -C eval bash -c 'git push'"), "git push")

    def test_the_env_scan_is_linear(self):
        """Pass 2 survivor 1: each `env` restarted the scan, so 123 KB passed the hook's
        10 s limit. Each word's base name is now read at most once by the scan."""
        words = ["env"] + ["-u", "env"] * 200 + ["-i"] * 400
        with patch.object(hook, "_base", wraps=hook._base) as base:
            self.assertFalse(hook._env_unread(words))
        self.assertLessEqual(base.call_count, len(words))
        self.assertTrue(hook._env_unread(words + ["-S", "x"]))

    def test_a_later_word_never_hides_the_script(self):
        """Pass 1 survivor 1: each word is parsed on its own. Joined, the later word
        closed a here-doc, or unbalanced a quote, and the write was lost."""
        for tail in ("bash -c 'echo \"<<X\"\ngit push' X",
                     "bash -c 'n=$((1<<N)); echo $n\ngit push origin main' N",
                     "bash -c 'git push <<X' '\"a\nX\nb\"'",
                     "bash --rcfile -c --rcfile 'a<<X' -c 'git push' X"):
            with self.subTest(tail=tail):
                self.assertEqual(self.held(self.GATE + tail), "git push")
        # Joined by a newline or by a space, one of these words closes the here-doc and
        # hides the pipe (pass 2 survivor 9).
        for word in ("X", "'\nX'"):
            with self.subTest(word=word):
                self.assertIsNotNone(hook.masked_gate(
                    f"bash -c 'echo \"<<X\"\npytest -q | tail' {word}"))

    def test_a_plus_cluster_runs_the_string_too(self):
        """Pass 1 survivor 4: `bash +c 'echo x'` prints x."""
        for tail in ("bash +c 'git push'", "bash +ec 'git push'", "bash -e +c 'git push'"):
            with self.subTest(tail=tail):
                self.assertEqual(self.held(self.GATE + tail), "git push")

    def test_the_env_deny_names_its_real_cause(self):
        """Pass 1 survivor 5: no write is claimed, and no label is given as a command."""
        message = hook.decide(self.GATE + "env -C /tmp git status")
        self.assertIn("option this hook does not read", message)
        self.assertNotIn(HELD_ENV, message)

    def test_ac2_held_on_main_stays_held(self):
        for tail in ("env -u X git push", 'bash -o pipefail -c "git push"'):
            with self.subTest(tail=tail):
                self.assertEqual(self.held(self.GATE + tail), "git push")

    def test_ac3_shell_value_option_held(self):
        for tail in ('bash -co pipefail "git push"',
                     'bash -oc pipefail "git push"',
                     'bash -Oc extglob "git push"',
                     'bash -c -- "git push"',
                     'bash --rcfile -c -c "git push"',
                     'bash -euo pipefail -c "git push"'):
            with self.subTest(tail=tail):
                self.assertEqual(self.held(self.GATE + tail), "git push")

    def test_ac3_unparseable_later_word_cannot_hide_the_script(self):
        """A later word that does not parse is skipped, not allowed to abort the read."""
        for tail in ("bash -c \"git push\" \"'\"",
                     "bash -co \"'\" 'git push'"):  # before the script (pass 2 survivor 8)
            with self.subTest(tail=tail):
                self.assertEqual(self.held(self.GATE + tail), "git push")

    def test_ac4_c_dashdash_held(self):
        self.assertIsNotNone(hook.decide("bash -c -- 'pytest -q && git push'"))
        self.assertIsNotNone(hook.decide(f"echo x | xargs bash -c -- '{self.XF}' | head"))

    def test_ac5_no_over_deny(self):
        for cmd in ("env -C /tmp git push",
                    "env -u X git status && mise run check",
                    self.GATE + "env -u X ls",
                    self.GATE + "env --unset=X ls",
                    self.GATE + "env --unset X ls",
                    self.GATE + "env -uX ls",
                    # Literals, never read from the set under test (pass 2 survivor 12).
                    *(f"{self.GATE}env {option} ls" for option in (
                        "-i", "-0", "-v", "-", "--ignore-environment", "--null", "--debug")),
                    self.GATE + "env ls -l",
                    self.GATE + "env X=1 ls -l",
                    self.GATE + "env -- ls -l",
                    "env -C /r bash -c 'pytest -q'",
                    "env -u X ls && mise run check",
                    self.GATE + "env -i bash -c \"echo hi\"",
                    self.GATE + "env -- ls",
                    self.GATE + 'bash -c "echo hi"'):
            with self.subTest(cmd=cmd):
                self.assertIsNone(hook.decide(cmd))


class QuotedRedirect1481(unittest.TestCase):
    """harmonic-forge#1481: a quoted `'>'` reads as a redirect here, and every
    case below is denied. The escaped heredoc case is denied for its piped
    gate, not for a redirect."""

    def test_a_quoted_redirect_before_an_exemption_word_is_denied(self):
        command = "mise run check && mise run restart '>' --no-git"
        self.assertEqual(hook.find(command), ("mise run check", "mise run restart"))
        self.assertIsNotNone(hook.decide(command))

    def test_an_ansi_c_quote_before_the_exemption_word_is_denied(self):
        self.assertIsNotNone(hook.decide("mise run check && mise run restart $'\\'' x' '>' --no-git \\'"))

    def test_a_commented_exemption_word_is_denied(self):
        self.assertIsNotNone(hook.decide("mise run check && mise run restart # '>' --no-git"))

    def test_an_escaped_heredoc_opener_is_denied(self):
        self.assertIsNotNone(hook.decide("cat \\<< EOF\npytest -q | tail -3\nEOF"))

    # K2: preclose pass-2 survivors, each denied on main's reading.
    def test_an_empty_delimiter_heredoc_does_not_hide_the_restart(self):
        # Pass 2, fail-direction (b): bash runs `mise run restart` on line 4.
        self.assertIsNotNone(hook.decide("mise run check && cat <<''\n'\n\n>' x\\' mise run restart"))

    def test_a_decoded_substitution_body_does_not_hide_the_redirect(self):
        # Pass 2, second-run: inside `"$( )"` bash reads `\\` then a real `>`.
        for op in (">", "<"):
            with self.subTest(op=op):
                self.assertIsNotNone(hook.decide(f'mise run check; v="$(mise run restart \\\\{op} --no-git)"'))


if __name__ == "__main__":
    unittest.main()
