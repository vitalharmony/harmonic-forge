"""harmonic-forge#1291: the PreToolUse precheck gate. Synthetic fixtures only:
a temp git repo, a temp store, a temp FORCE grant store."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
FORGE = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(FORGE / "tools" / "gh"))
sys.path.insert(0, str(FORGE / "tools" / "lane"))
import force_grant  # noqa: E402
import gate  # noqa: E402
shell_parse = gate.shell_parse
import gate_receipt as R  # noqa: E402

SESSION = "sess-1291"
#: The sample gated call: kill_check's real run, keyed to an issue. preclose_check's
#: FORCE modes are grant-guarded only (operator ruling 2026-11-19), never gated here.
FORCE_CMD = ("python3 tools/gh/kill_check.py run --repo vitalharmony/harmonic-forge --issue 1291 "
             "--checks checks.json")
PRECHECK = FORCE_CMD + " --validate"
KILL = "tools/gh/kill_check.py"
MODE = "run"


class GateCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        for args in (("init", "-q", "-b", "main"), ("config", "user.name", "t"),
                     ("config", "user.email", "t@example.test"), ("commit", "-q", "--allow-empty", "-m", "a")):
            subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)
        (self.repo / "checks.json").write_text("[]\n")
        env = mock.patch.dict(os.environ, {"PRECHECK_GATE_DIR": str(self.root / "store"),
                                           "CLAUDE_CODE_SESSION_ID": SESSION, "HF_CALLER_CWD": ""})
        env.start()
        self.addCleanup(env.stop)
        grants = mock.patch.object(force_grant, "FORCE_STATE_DIR", self.root / "force")
        grants.start()
        self.addCleanup(grants.stop)

    def decide(self, command: str, session: str = SESSION) -> str | None:
        return gate.decide({"tool_name": "Bash", "tool_input": {"command": command},
                            "session_id": session, "cwd": str(self.repo)})

    def record(self, tool: str, argv: list[str]) -> None:
        R.record(tool, argv, self.repo, _argv0=str(FORGE / tool))

    def rows(self) -> list[dict]:
        path = self.root / "store" / "decisions.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class Decision1(GateCase):
    def test_unreceipted_force_is_refused(self) -> None:
        self.assertIsNotNone(self.decide(FORCE_CMD))

    def test_receipt_allows(self) -> None:
        self.record(KILL, shlex.split(PRECHECK)[2:])
        self.assertIsNone(self.decide(FORCE_CMD))

    def test_the_precheck_form_is_allowed(self) -> None:
        self.assertIsNone(self.decide(PRECHECK))

    def test_a_sessionless_call_is_gated_in_the_no_session_bucket(self) -> None:
        """Operator ruling 2026-11-19: a blank session is never a skip."""
        for session in ("", "   "):
            with self.subTest(session=session):
                self.assertIsNotNone(self.decide(FORCE_CMD, session=session))
        self.assertEqual(self.rows()[-1]["outcome"], "refused")
        # A receipt the session-less precheck wrote releases the session-less call only.
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}):
            self.record(KILL, shlex.split(PRECHECK)[2:])
        self.assertIsNone(self.decide(FORCE_CMD, session=""))
        self.assertIsNotNone(self.decide(FORCE_CMD))

    def test_abbreviated_precheck_token_is_the_precheck(self) -> None:
        self.assertIsNone(self.decide(FORCE_CMD + " --valid"))

    def test_help_is_not_gated(self) -> None:
        self.assertIsNone(self.decide(FORCE_CMD + " --help"))

    def test_chained_and_nested_calls_are_found(self) -> None:
        self.assertIsNotNone(self.decide(f"cd {self.repo} && {FORCE_CMD}"))
        self.assertIsNotNone(self.decide(f"bash -c {shlex.quote(FORCE_CMD)}"))
        self.assertIsNotNone(self.decide(f"timeout 60 {FORCE_CMD}"))
        self.assertIsNotNone(self.decide(FORCE_CMD.replace("tools/gh/", str(FORGE / "tools/gh") + "/")))


class Decision3RefusalText(GateCase):
    def test_refusal_prints_exact_precheck(self) -> None:
        reason = self.decide(FORCE_CMD)
        self.assertIn(f"  {PRECHECK}\n", reason)
        self.assertIn("Argument fingerprint: ", reason)
        self.assertIn(gate.PRECEDENT, reason)

    def test_refusal_prints_force_line_with_id(self) -> None:
        reason = self.decide(FORCE_CMD)
        rid = reason.split("Refusal id: ")[1][:12]
        self.assertIn(f"FORCE F1291 gate {rid}: <reason>", reason)
        record = gate.read_refusal(rid)
        self.assertEqual((record["key"], record["mode"], record["session"]), ("F1291", MODE, SESSION))

    def test_a_call_with_no_issue_prints_the_key_placeholder(self) -> None:
        self.assertIn("FORCE <KEY> gate ", self.decide("python3 tools/gh/repo_hygiene.py --prune-worktrees"))

    def test_refusal_records_are_never_overwritten(self) -> None:
        """Pass 2 (test-honesty): write the SAME id twice with different content;
        the first record must survive (open("x")), or a FORCE line could bind to
        a call the operator never saw."""
        reason = self.decide(FORCE_CMD)
        rid = reason.split("Refusal id: ")[1][:12]
        path = self.root / "store" / "refusals" / f"{rid}.json"
        before = path.read_text()
        other = gate._Call(R.precheck_tool(KILL), ["run", "--repo", "o/x", "--issue", "9", "--checks", "c.json"],
                           ["python3", KILL], None)
        mode = R.classify(other.tool, other.argv)[0]
        gate.write_refusal(rid, "another-session", "F9", other, mode, "f" * 64, 1.0)
        self.assertEqual(path.read_text(), before)

    def test_mise_wrapper_gated(self) -> None:
        reason = self.decide("mise run kill-check -- run --repo vitalharmony/harmonic-forge --issue 1291 "
                             "--checks checks.json")
        self.assertIn("mise run kill-check -- run --repo vitalharmony/harmonic-forge --issue 1291 "
                      "--checks checks.json --validate\n", reason)
        lane3 = self.decide("mise run lane3-begin -- --issue 5")
        self.assertIn("check_lane3_ready.py --issue 5\n", lane3)
        self.assertIsNone(self.decide("mise run lane3-end"))

    def test_mise_and_direct_share_one_receipt(self) -> None:
        self.record(KILL, shlex.split(PRECHECK)[2:])
        self.assertIsNone(self.decide("mise run kill-check -- run --repo vitalharmony/harmonic-forge "
                                      "--issue 1291 --checks checks.json"))

    def test_ambiguous_or_foreign_prefix_not_precheck(self) -> None:
        # A preclose FORCE mode is no precheck mode (harmonic-forge#1880 excludes --force).
        self.assertIsNone(self.decide("python3 tools/gh/preclose_check.py --repo vitalharmony/harmonic-forge "
                                      "--issue 1291 --complete --force"))
        # `--dry` resolves to l1_post's --dry-run, so it is the precheck there.
        self.assertIsNone(self.decide("python3 tools/gh/l1_post.py --issue 1 --kind ae --sha HEAD "
                                      "--branch b --file f --dry"))
        # repo_hygiene has no `--validate`: kill_check's add token is foreign there,
        # and `--dr` is ambiguous with nothing, so --prune-worktrees stays a real run.
        self.assertIsNotNone(self.decide("python3 tools/gh/repo_hygiene.py --prune-worktrees --validate"))
        self.assertIsNone(self.decide("python3 tools/gh/repo_hygiene.py --prune-worktrees --dr"))

    def test_lanes_claude_dry_run_in_value_position_is_launch(self) -> None:
        self.assertIsNotNone(self.decide("lanes-claude --session --dry-run"))
        self.assertIsNotNone(self.decide("lanes-claude --project --dry-run"))
        self.assertIsNone(self.decide("lanes-claude --session x --dry-run"))
        self.assertIsNotNone(self.decide("lanes-claude --dry-run --session"))
        self.assertIsNone(self.decide("lanes-claude --stop-lanes"))
        self.assertIsNotNone(self.decide("lanes-claude --unknown --dry-run"))

    def test_lane1_rebase_precheck_is_flag_first(self) -> None:
        import lane1_rebase  # noqa: PLC0415
        reason = self.decide(f"python3 tools/lane/lane1_rebase.py {self.repo} 1291 main")
        printed = shlex.split(reason.split("\n")[2].strip())
        self.assertEqual(printed[2], "--check")
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err), \
                mock.patch.object(sys, "argv", [str(FORGE / "tools/lane/lane1_rebase.py")]):
            lane1_rebase.main(printed[2:])
        self.assertNotIn("usage:", err.getvalue())  # parsed: never the usage refusal
        via_mise = self.decide(f"mise run lane1-rebase {self.repo} 1291 main")
        self.assertIn(f"lane1_rebase.py --check {self.repo} 1291 main\n", via_mise)


class Decision5Override(GateCase):
    def _grant(self, rid: str) -> None:
        refusal = gate.read_refusal(rid)
        grant = force_grant.write_pending("F1291", "vitalharmony/harmonic-forge", 1291, None, "r", SESSION,
                                          "FORCE line", mode="gate",
                                          gate={"gate_tool": refusal["tool"], "gate_mode": refusal["mode"],
                                                "arg_fp": refusal["fp"], "gate_refusal_id": rid})
        force_grant.imc_waiver.write_json_atomic(force_grant.grant_path("F1291"),
                                                 {**grant, "status": "usable"})

    def test_a_gate_grant_releases_exactly_one_call(self) -> None:
        rid = self.decide(FORCE_CMD).split("Refusal id: ")[1][:12]
        self._grant(rid)
        self.assertIsNone(self.decide(FORCE_CMD))
        self.assertEqual(self.rows()[-1]["outcome"], "allowed-override")
        # The tool spends the grant as its real run starts, once.
        argv = shlex.split(FORCE_CMD)[2:]
        self.assertIsNone(R.consume(KILL, argv, cwd=self.repo))
        self.assertNotEqual(force_grant.read_grant("F1291").get("status"), "usable")
        self.assertIsNotNone(R.consume(KILL, argv, cwd=self.repo))
        self.assertIsNotNone(self.decide(FORCE_CMD))

    def test_the_gate_never_spends_the_grant(self) -> None:
        """Sticky-wicket PATCH (grant spent before the effect is assured): a hook cannot
        know the call runs, so `<FORCE_CMD> && <FORCE_CMD>` and a refused sibling both
        leave the grant usable for the call that does run."""
        rid = self.decide(FORCE_CMD).split("Refusal id: ")[1][:12]
        self._grant(rid)
        self.assertIsNone(self.decide(f"{FORCE_CMD} && {FORCE_CMD}"))
        self.assertIsNotNone(self.decide(f"{FORCE_CMD} && python3 tools/gh/repo_hygiene.py --prune-worktrees"))
        self.assertEqual(force_grant.read_grant("F1291").get("status"), "usable")

    def test_an_abbreviated_bound_flag_is_still_bound(self) -> None:
        """Pass 2 (correctness, silent-bypass, cross-family): `--check` is argparse's
        `--checks`; editing that file after the precheck must kill the receipt."""
        short = FORCE_CMD.replace("--checks", "--check")
        self.record(KILL, shlex.split(short + " --validate")[2:])
        self.assertIsNone(self.decide(short))
        (self.repo / "checks.json").write_text('[{"patch": "x"}]')
        self.assertIsNotNone(self.decide(short))
        self.assertIsNotNone(R.consume(KILL, shlex.split(short)[2:], cwd=self.repo))

    def test_an_unreadable_option_catalog_never_lets_a_real_run_through(self) -> None:
        """Pass 2 cross-family: an unreadable tool_options.json read as `{}`
        made the real run ungated on both sides; now consume() raises."""
        R.tool_options.cache_clear()
        self.addCleanup(R.tool_options.cache_clear)
        with mock.patch.object(R.Path, "read_text", side_effect=OSError("gone")):
            with self.assertRaises(OSError):
                R.consume(KILL, shlex.split(FORCE_CMD)[2:], cwd=self.repo)

    def test_a_repeated_bound_flag_binds_its_last_value(self) -> None:
        """Post-verdict: argparse uses the last --checks; so must the receipt."""
        (self.repo / "effective.json").write_text("[]\n")
        cmd = FORCE_CMD + " --checks effective.json"
        self.record(KILL, shlex.split(cmd + " --validate")[2:])
        self.assertIsNone(self.decide(cmd))
        (self.repo / "effective.json").write_text('[{"patch": "x"}]')
        self.assertIsNotNone(self.decide(cmd))
        self.assertIsNotNone(R.consume(KILL, shlex.split(cmd)[2:], cwd=self.repo))

    def test_a_literal_tilde_path_binds_the_file_the_tool_reads(self) -> None:
        """Post-verdict: a quoted `~/x` reaches the tool as cwd/~/x; the receipt
        must bind that file, not $HOME/x."""
        (self.repo / "~").mkdir()
        (self.repo / "~" / "c.json").write_text("[]\n")
        argv = ["run", "--repo", "vitalharmony/harmonic-forge", "--issue", "1291", "--checks", "~/c.json"]
        self.record(KILL, [*argv, "--validate"])
        self.assertIsNone(R.consume(KILL, argv, cwd=self.repo))
        (self.repo / "~" / "c.json").write_text('[{"patch": "x"}]')
        self.assertIsNotNone(R.consume(KILL, argv, cwd=self.repo))

    def test_an_unkeyable_repo_refuses_and_never_crashes(self) -> None:
        """batch_auth.issue_key returns None for a repo it cannot key: the grant
        lookup falls back to every grant file, never `None.upper()`."""
        cmd = FORCE_CMD.replace("vitalharmony/harmonic-forge", "R")
        self.assertIn("Refusal id: ", self.decide(cmd))
        self.assertIn("no live precheck receipt", R.consume(KILL, shlex.split(cmd)[2:], cwd=self.repo))

    def test_a_gate_grant_never_releases_another_call(self) -> None:
        rid = self.decide(FORCE_CMD).split("Refusal id: ")[1][:12]
        self._grant(rid)
        self.assertIsNotNone(self.decide(FORCE_CMD + " --timeout 5"))
        self.assertIsNotNone(R.consume(KILL, shlex.split(FORCE_CMD + " --timeout 5")[2:], cwd=self.repo))
        self.assertEqual(force_grant.read_grant("F1291").get("status"), "usable")


class Decision6Log(GateCase):
    def test_every_outcome_logged(self) -> None:
        self.decide(FORCE_CMD)
        self.decide(PRECHECK)
        self.record(KILL, shlex.split(PRECHECK)[2:])
        self.decide(FORCE_CMD)
        self.decide("python3 tools/gh/kill_check.py run 'unterminated")
        self.decide("git push origin feat/x")
        outcomes = [row["outcome"] for row in self.rows()]
        self.assertEqual(outcomes, ["refused", "precheck", "allowed-receipt", "error", "guarded-elsewhere"])
        for row in self.rows():
            self.assertEqual(set(row), {"ts", "outcome", "tool", "mode", "class", "fp", "session",
                                        "tuid", "exit", "reason"})

    def test_log_never_holds_argv(self) -> None:
        self.decide(FORCE_CMD + " --base secret-model-name")
        self.decide("mise run lane3-begin -- --issue 424242")
        text = (self.root / "store" / "decisions.jsonl").read_text()
        # The mode column is the registry's mode name, never the call's tokens.
        for token in ("vitalharmony", "secret-model-name", "424242", "--base", "--issue", SESSION):
            self.assertNotIn(token, text)

    def test_outside_families_are_never_refused(self) -> None:
        self.assertIsNone(self.decide("gh pr merge 5 --squash"))
        self.assertIsNone(self.decide("git push origin main"))


class Decision7FailOpen(GateCase):
    """Sticky-wicket PATCH: the gate fails open on its own error; every precheck
    mode's tool runs consume() itself, which still refuses."""

    def test_deadline_bounds_a_slow_resolver(self) -> None:
        """A slow `git rev-parse` hits the internal deadline, never the hook timeout."""
        timeouts = []

        def slow(*args, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            time.sleep(0.05)
            raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout"))
        started = time.monotonic()
        with mock.patch.object(R.subprocess, "run", side_effect=slow):
            self.assertIsNone(self.decide(FORCE_CMD))
        self.assertLess(time.monotonic() - started, R.DEADLINE_S + 1)
        self.assertEqual(self.rows()[-1]["outcome"], "error")
        # The resolver is handed the remaining deadline, never no timeout at all.
        self.assertTrue(timeouts)
        self.assertTrue(all(isinstance(s, (int, float)) and 0 < s <= R.DEADLINE_S for s in timeouts), timeouts)

    def test_an_error_fails_open_and_consume_still_refuses(self) -> None:
        with mock.patch.object(R, "fingerprint", side_effect=RuntimeError("boom")):
            self.assertIsNone(self.decide(FORCE_CMD))
        self.assertEqual(self.rows()[-1]["outcome"], "error")
        self.assertIsNotNone(R.consume(KILL, shlex.split(FORCE_CMD)[2:], cwd=self.repo))

    def test_a_broken_registry_never_denies_unrelated_bash(self) -> None:
        with mock.patch.object(R, "registry", side_effect=RuntimeError("cite drift")):
            for command in ("git status", "echo repo_hygiene", FORCE_CMD):
                self.assertIsNone(self.decide(command), command)

    def test_the_hook_fails_open_when_the_gate_cannot_load(self) -> None:
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "grep repo_hygiene f"},
                              "session_id": SESSION, "cwd": str(self.repo)})
        sys.path.insert(0, str(FORGE / "tools" / "hooks"))
        import precheck_gate  # noqa: PLC0415
        out = io.StringIO()
        with mock.patch.dict(sys.modules, {"gate": None}), contextlib.redirect_stdout(out), \
                mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload.encode()))):
            self.assertEqual(precheck_gate.main(), 0)
        self.assertEqual(out.getvalue(), "")


class ReforgeToolSideBackstop(GateCase):
    """REFORGE (issuecomment-7002756185): the three formerly unbackstopped modes
    refuse their own real run without a receipt, however the command was spelled;
    the gate's spelling recognition is not load-bearing."""

    def test_every_precheck_mode_names_its_backstop(self) -> None:
        # harmonic-forge#1291 sticky-wicket: a mode never declares it has no
        # backstop. harmonic-forge#1771: now each must name it.
        import effects  # noqa: PLC0415
        modes = [m for _, m in effects.precheck_modes(R.registry())]
        self.assertTrue(modes)
        self.assertFalse([m["name"] for m in modes if "backstop" not in m])

    def test_a_blank_session_is_the_no_session_bucket_tool_side(self) -> None:
        """Survivors 2/X2: blanking CLAUDE_CODE_SESSION_ID never skips consume()."""
        argv = shlex.split(FORCE_CMD)[2:]
        for value in ("", "  "):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": value}):
                self.assertIsNotNone(R.consume(KILL, argv, cwd=self.repo))
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_SESSION_ID"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNotNone(R.consume(KILL, argv, cwd=self.repo))

    def test_consume_refuses_each_former_unbackstopped_mode_without_a_receipt(self) -> None:
        for tool, argv in (("tools/gh/repo_hygiene.py", ["--prune-worktrees"]),
                           ("tools/gh/check_lane3_ready.py", ["--mark-active", "--issue", "5"]),
                           ("tools/lane/lanes-claude", ["--session", "x"])):
            with self.subTest(tool=tool):
                self.assertIsNotNone(R.consume(tool, argv, cwd=self.repo))

    def test_repo_hygiene_refuses_a_real_prune_before_any_call(self) -> None:
        import repo_hygiene  # noqa: PLC0415
        with mock.patch.object(sys, "argv", ["repo_hygiene.py", "--prune-worktrees"]), \
                mock.patch.object(repo_hygiene.subprocess, "run", side_effect=AssertionError("no call")), \
                contextlib.redirect_stderr(io.StringIO()) as err, \
                mock.patch.dict(os.environ, {"HF_CALLER_CWD": str(self.repo)}):
            self.assertEqual(repo_hygiene.main(), 2)
        self.assertIn("no live precheck receipt", err.getvalue())

    def test_check_lane3_ready_refuses_mark_active_before_any_read(self) -> None:
        import check_lane3_ready  # noqa: PLC0415
        with mock.patch.object(check_lane3_ready, "fetch_comments", side_effect=AssertionError("no read")), \
                mock.patch.object(check_lane3_ready, "clear_marker"), \
                mock.patch.object(check_lane3_ready, "mark_active", side_effect=AssertionError("no mark")), \
                mock.patch.dict(os.environ, {"HF_CALLER_CWD": str(self.repo)}), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            check_lane3_ready.main(["--mark-active", "--issue", "5"])
        self.assertIn("no live precheck receipt", err.getvalue())

    def test_the_bash_launcher_consumes_through_the_cli(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(R.main(["consume", "--tool", "tools/lane/lanes-claude", "--", "--session", "x"]), 1)
        R.record("tools/lane/lanes-claude", ["--session", "x", "--dry-run"], self.repo,
                 _argv0=str(FORGE / "tools/lane/lanes-claude"))
        with mock.patch.dict(os.environ, {"HF_CALLER_CWD": str(self.repo)}):
            self.assertEqual(R.main(["consume", "--tool", "tools/lane/lanes-claude", "--", "--session", "x"]), 0)

    def test_the_launcher_calls_consume_before_any_tmux_session(self) -> None:
        text = (FORGE / "tools/lane/lanes-claude").read_text()
        self.assertLess(text.index("gate_receipt.py\" consume --tool tools/lane/lanes-claude"),
                        text.index("tmux new-session"))


class CheckForm(GateCase):
    """harmonic-forge#1772: `gate.py check` prints the hook's decision and writes nothing."""

    KEYS = frozenset({"tool", "mode", "class", "run", "fingerprint", "session", "receipt", "decision",
                      "precheck_command"})
    REAL = "python3 tools/gh/kill_check.py run --issue 1"

    def check(self, command: str) -> tuple[int, list[dict]]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = gate.main(["check", "--cwd", str(self.repo), "--", command])
        return code, [json.loads(line) for line in out.getvalue().splitlines()]

    def snapshot(self) -> dict[str, bytes]:
        files = {}
        for top in (self.root / "store", self.root / "force"):
            if top.exists():
                files.update({str(p.relative_to(self.root)): p.read_bytes() for p in top.rglob("*") if p.is_file()})
        return files

    def test_check_prints_one_decision(self) -> None:
        # AC5: the issue's own example.
        code, objects = self.check(self.REAL)
        self.assertEqual(code, 0)
        self.assertEqual(len(objects), 1)
        (obj,) = objects
        self.assertEqual(set(obj), self.KEYS)
        self.assertEqual((obj["tool"], obj["mode"], obj["class"], obj["run"], obj["decision"]),
                         (KILL, MODE, "shared-state", "real", "rewritten-precheck"))
        self.assertEqual((obj["session"], obj["receipt"]), (SESSION, False))
        self.assertRegex(obj["fingerprint"], r"^[0-9a-f]{64}$")
        self.assertTrue(obj["precheck_command"].endswith("run --issue 1 --validate"), obj["precheck_command"])

    def test_check_reports_the_precheck_form_and_ungated_calls(self) -> None:
        code, objects = self.check(PRECHECK + " && python3 tools/gh/kill_check.py --help")
        self.assertEqual(code, 0)
        self.assertEqual([(o["decision"], o.get("run")) for o in objects], [("precheck", "precheck"),
                                                                             ("ungated", None)])

    def test_check_writes_nothing(self) -> None:
        # AC6: a real run, the precheck form and an unparseable command.
        before = self.snapshot()
        self.assertEqual(self.check(self.REAL)[0], 0)
        self.assertEqual(self.check(PRECHECK)[0], 0)
        code, objects = self.check("python3 tools/gh/kill_check.py run 'unterminated")
        self.assertEqual(code, 2)
        self.assertEqual(objects[0], {"decision": "error", "reason": "parse"})
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.rows(), [])

    def hook_decide(self, command: str) -> "str | gate.Rewrite | None":
        """The decision the hook asks for (harmonic-forge#1452)."""
        return gate.decide({"tool_name": "Bash", "tool_input": {"command": command},
                            "session_id": SESSION, "cwd": str(self.repo)}, rewrite=True)

    def assert_agrees(self, command: str, receipted: bool) -> None:
        _code, objects = self.check(command)
        real = [o for o in objects if o.get("run") == "real"]
        self.assertEqual(len(real), 1, objects)
        reason = self.hook_decide(command)
        if receipted:
            self.assertEqual(real[0]["decision"], "allowed-receipt")
            self.assertIsNone(reason)
        else:
            rewritten = isinstance(reason, gate.Rewrite)
            self.assertEqual(real[0]["decision"], "rewritten-precheck" if rewritten else "refused")
            self.assertIsNotNone(reason)
            if rewritten:
                self.assertEqual(real[0]["precheck_command"], reason.command)
                reason = reason.note
            rid = reason.split("Refusal id: ")[1][:12]
            self.assertEqual(gate.read_refusal(rid)["fp"], real[0]["fingerprint"])

    def test_check_agrees_with_the_hook(self) -> None:
        # One call, and a multi-call command after a `cd` elsewhere, where the
        # fingerprint is taken at the session cwd (decide_command's `where`).
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        multi = f"cd {elsewhere} && {FORCE_CMD} && {PRECHECK}"
        for command in (FORCE_CMD, multi):
            with self.subTest(command=command):
                self.assert_agrees(command, receipted=False)
        self.record(KILL, shlex.split(PRECHECK)[2:])
        for command in (FORCE_CMD, multi):
            with self.subTest(command=command):
                self.assert_agrees(command, receipted=True)

    def test_check_writes_nothing_on_the_allowed_and_ungated_branches(self) -> None:
        # Preclose pass 1, S4: AC6 on the branches a receipt or a help run reaches.
        self.record(KILL, shlex.split(PRECHECK)[2:])
        before, rows = self.snapshot(), self.rows()
        code, objects = self.check(f"{FORCE_CMD} && python3 tools/gh/kill_check.py --help")
        self.assertEqual(code, 0)
        self.assertEqual([o["decision"] for o in objects], ["allowed-receipt", "ungated"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.rows(), rows)

    def test_check_agrees_with_the_hook_after_a_cd(self) -> None:
        # Preclose pass 1, S4: one call after `cd` is fingerprinted where it runs
        # (decide_command's `where`), at another commit and another checks file.
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        for args in (("init", "-q", "-b", "main"), ("config", "user.name", "t"),
                     ("config", "user.email", "t@example.test"), ("commit", "-q", "--allow-empty", "-m", "b")):
            subprocess.run(["git", *args], cwd=elsewhere, check=True, capture_output=True)
        (elsewhere / "checks.json").write_text('[{"patch": "elsewhere"}]\n')
        command = f"cd {elsewhere} && {FORCE_CMD}"
        self.assert_agrees(command, receipted=False)
        self.assertNotEqual(self.check(command)[1][0]["fingerprint"], self.check(FORCE_CMD)[1][0]["fingerprint"])

    def test_check_agrees_with_the_hook_under_a_gate_grant(self) -> None:
        # Preclose pass 1, S4: a FORCE gate grant is `allowed-override` in both.
        rid = self.decide(FORCE_CMD).split("Refusal id: ")[1][:12]
        Decision5Override._grant(self, rid)
        rows, files = len(self.rows()), self.snapshot()
        _code, (obj,) = self.check(FORCE_CMD)
        self.assertEqual(obj["decision"], "allowed-override")
        # Pass 2 survivor 3: check writes nothing on the override branch either.
        self.assertEqual((len(self.rows()), self.snapshot()), (rows, files))
        self.assertIsNone(self.decide(FORCE_CMD))
        self.assertEqual(self.rows()[-1]["outcome"], "allowed-override")

    def test_quoted_words_agree_with_the_hook(self) -> None:
        # Preclose pass 1, S1, on the one supported form: a quoted word holding
        # a space or `;` stays one word, in check and in the hook alike.
        (self.repo / "a b.json").write_text("[]\n")
        spaced = FORCE_CMD.replace("checks.json", "'a b.json'")
        semi = shlex.join(["python3", KILL, "--help", "x; python3 tools/gh/kill_check.py run --issue 2"])
        for command in (spaced, semi):
            with self.subTest(command=command):
                code, objects = self.check(command)
                self.assertEqual(code, 0)
                reason = self.decide(command)
                refused = [o for o in objects if o["decision"] in ("refused", "rewritten-precheck")]
                if reason is None:
                    self.assertEqual(([o["decision"] for o in objects], refused), (["ungated"], []))
                    continue
                self.assertEqual(len(objects), 1, objects)
                rid = reason.split("Refusal id: ")[1][:12]
                self.assertEqual(refused[0]["fingerprint"], gate.read_refusal(rid)["fp"])
                self.assertIn(f"  {refused[0]['precheck_command']}\n", reason)

    def test_several_words_after_the_separator_exit_2(self) -> None:
        # Sticky-wicket PATCH after pass 2: argv words cannot recover the shell's
        # quoting, so the multi-word form is refused, never guessed.
        for words in (["python3 tools/gh/kill_check.py run --issue 1", "--cwd", "/tmp"],
                      ["python3", KILL, "run", "--issue", "1"]):
            with self.subTest(words=words), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    gate.main(["check", "--cwd", str(self.repo), "--", *words])
                self.assertEqual(raised.exception.code, 2)

    def test_a_fault_is_an_error_object_not_a_traceback(self) -> None:
        # Pass 2 survivor 1: anything check_command raises is the hook's fault
        # path, so check prints the error object and exits 2.
        for fault in (json.JSONDecodeError("Expecting value", "", 0), RuntimeError("no home")):
            with self.subTest(fault=type(fault).__name__), \
                    mock.patch.object(gate, "check_command", side_effect=fault):
                code, objects = self.check(FORCE_CMD)
                self.assertEqual((code, objects), (2, [{"decision": "error", "reason": "fault"}]))
        # harmonic-forge#1919: only a marked `~/` word is expanded, so the
        # fault comes from the expansion of a marked `cd ~/x` raising.
        real = os.path.expanduser

        def expand(path):
            if path == "~/x":
                raise RuntimeError("no home")
            return real(path)

        with mock.patch.object(gate.os.path, "expanduser", side_effect=expand):
            code, objects = self.check("cd ~/x && " + FORCE_CMD)
        self.assertEqual(code, 2)
        self.assertIn({"decision": "error", "reason": "fault"}, objects)

    def test_a_corrupt_option_catalog_leaves_the_launch_refused(self) -> None:
        # Preclose pass 1, S2: the runtime registry checks no examples, so a
        # corrupt tool_options.json refuses an unreceipted lanes-claude launch
        # as main 4de1d12e did, and the tool-side backstop refuses, not raises.
        R.registry.cache_clear()
        self.addCleanup(R.registry.cache_clear)
        corrupt = json.JSONDecodeError("Expecting property name", "{", 1)
        with mock.patch.object(R, "tool_options", side_effect=corrupt):
            self.assertIsNotNone(self.decide("tools/lane/lanes-claude --session s"))
            self.assertEqual(self.rows()[-1]["outcome"], "refused")
            self.assertIn("no live precheck receipt",
                          R.consume("tools/lane/lanes-claude", ["--session", "s"], cwd=self.repo))


class CommentDryRun(GateCase):
    """harmonic-forge#1905: post-comment is a precheck tool.
    A real post with no receipt is a gate refusal that prints the exact
    --dry-run; after the tool's own dry run the same call is allowed."""

    def _tool_main(self, module, argv: list[str], env: dict) -> None:
        import post_lane1_issue  # noqa: PLC0415
        tool = str(FORGE / "tools" / "gh" / f"{module.__name__}.py")
        with mock.patch.object(sys, "argv", [tool, *argv]), \
                mock.patch.dict(os.environ, {"HF_CALLER_CWD": str(self.repo), "LANE": "1", **env}), \
                mock.patch.object(module, "apply_project_identity"), \
                mock.patch.object(post_lane1_issue, "issue_labels", return_value={"bug"}), \
                mock.patch.object(module, "issue_labels", return_value={"bug"}, create=True), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            if module.__name__ == "post_lane_discussion":
                with mock.patch.object(module, "require_green_ci", return_value=False), \
                        mock.patch.object(module, "require_round_approval"):
                    module.main()
            else:
                self.assertEqual(module.main(), 0)

    def test_post_comment_real_post_is_refused_then_allowed_after_the_mise_dry_run(self) -> None:
        import post_comment  # noqa: PLC0415
        (self.repo / "b.md").write_text("a comment\n")
        call = "mise run post-comment -- --issue 1 --file b.md"
        reason = self.decide(call)
        self.assertIn("mise run post-comment -- --issue 1 --file b.md --dry-run\n", reason)
        # The mise wrapper injects --repo "$GH_REPO" ahead of the caller's arguments.
        self._tool_main(post_comment, ["--repo", "vitalharmony/harmonic-forge", "--issue", "1",
                                       "--file", "b.md", "--dry-run"], {"MISE_TASK_NAME": "post-comment"})
        self.assertIsNone(self.decide(call))

    def test_lane_comment_real_post_is_refused_then_allowed_after_the_mise_dry_run(self) -> None:
        """harmonic-forge#1920: the wrapper passes the caller's arguments through,
        so the tool's receipt is the one the gate looks up."""
        import post_lane_discussion  # noqa: PLC0415
        (self.repo / "b.md").write_text("a comment\n")
        call = "mise run lane-comment -- --issue 1 --kind discussion --file b.md"
        reason = self.decide(call)
        self.assertIn(call + " --dry-run\n", reason)
        self._tool_main(post_lane_discussion, ["--issue", "1", "--kind", "discussion", "--file", "b.md",
                                               "--dry-run"], {"MISE_TASK_NAME": "lane-comment"})
        self.assertIsNone(self.decide(call))
        (self.repo / "b.md").write_text("another comment\n")
        self.assertIsNotNone(self.decide(call))

    def test_post_comment_injected_repo_unstripped_never_meets(self) -> None:
        """Kill check 3's target: the receipt binds the argv the gate fingerprints."""
        import post_comment  # noqa: PLC0415
        (self.repo / "b.md").write_text("a comment\n")
        with mock.patch.object(post_comment, "gate_argv", side_effect=lambda argv=None: list(sys.argv[1:])):
            self._tool_main(post_comment, ["--repo", "vitalharmony/harmonic-forge", "--issue", "1",
                                           "--file", "b.md", "--dry-run"], {"MISE_TASK_NAME": "post-comment"})
        self.assertIsNotNone(self.decide("mise run post-comment -- --issue 1 --file b.md"))

    def test_the_incident_shapes_are_gate_refusals(self) -> None:
        """AC4: the 17:50 and 20:38 shapes, replayed through the harness layer."""
        for command in ("mise run post-comment -- --issue 1890 --file body.md",
                        "mise run post-comment -- --issue 1836 --file body.md"):
            with self.subTest(command=command):
                reason = gate.refuses(command, str(self.repo), frozenset())
                self.assertIsNotNone(reason)
                self.assertIn("precheck gate (harmonic-forge#1291)", reason)
                self.assertIn(f"{command} --dry-run", reason)
                self.assertIsNone(gate.refuses(f"{command} --dry-run", str(self.repo), frozenset()))

    def test_the_registry_validates(self) -> None:
        done = subprocess.run([sys.executable, str(FORGE / "tools" / "registry" / "effects.py"), "validate"],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)


class TildeQuoting(GateCase):
    """harmonic-forge#1919: the gate expands only a tilde the shell expands, so
    its fingerprint matches the argv the tool receives."""

    BASE = "python3 tools/gh/post_comment.py --repo vitalharmony/harmonic-forge --issue 1 --body "

    def argv(self, command: str) -> list[str]:
        calls, _others, ok = gate._calls_in(command)
        self.assertTrue(ok)
        self.assertEqual(len(calls), 1)
        return calls[0].argv

    def test_a_quoted_tilde_argument_is_gated_verbatim(self) -> None:
        # AC1
        for word in ("'~/notes'", '"~/notes"'):
            with self.subTest(word=word):
                self.assertEqual(self.argv(self.BASE + word)[-2:], ["--body", "~/notes"])

    def test_an_unquoted_tilde_argument_is_expanded(self) -> None:
        # AC2
        self.assertEqual(self.argv(self.BASE + "~/notes")[-2:], ["--body", os.path.expanduser("~/notes")])

    def test_a_receipt_for_the_quoted_argv_meets_the_gate(self) -> None:
        # AC1: the tool receives `~/notes` for the quoted form and records that.
        import post_comment  # noqa: PLC0415
        CommentDryRun._tool_main(self, post_comment, ["--repo", "vitalharmony/harmonic-forge", "--issue", "1",
                                                      "--body", "~/notes", "--dry-run"], {"MISE_TASK_NAME": ""})
        for word in ("'~/notes'", '"~/notes"'):
            with self.subTest(word=word):
                self.assertIsNone(self.decide(self.BASE + word))
        self.assertIsNotNone(self.decide(self.BASE + "~/notes"))

    def test_cd_binds_home_only_for_an_unquoted_tilde(self) -> None:
        cwd = str(self.repo)
        quoted = shell_parse.simple_commands("cd '~/w'")[0]
        self.assertEqual(gate._cd_target(quoted, cwd), str(Path(cwd) / "~" / "w"))
        bare = shell_parse.simple_commands("cd ~/w")[0]
        self.assertEqual(gate._cd_target(bare, cwd), str(Path.home() / "w"))

    def test_an_unquoted_tilde_after_a_whitespace_run_is_expanded(self) -> None:
        # AC2, pass 2: shlex consumes one delimiter, so only a run makes
        # `_raw_start` skip whitespace.
        expected = ["--body", os.path.expanduser("~/notes")]
        for gap in ("  ", "   ", "\t\t", " \t "):
            with self.subTest(gap=repr(gap)):
                self.assertEqual(self.argv(self.BASE.rstrip(" ") + gap + "~/notes")[-2:], expected)

    def test_a_tilde_after_a_dropped_or_stripped_word_is_expanded(self) -> None:
        # AC2, pass 2: `tilde_words` indexes the raw argv, so it is applied
        # before the descriptor drop and before the invocation-prefix strip.
        tool = ["python3", "tools/gh/post_comment.py", "--body", os.path.expanduser("~/notes")]
        for command in ("python3 tools/gh/post_comment.py 2>/dev/null --body ~/notes",
                        "python3 tools/gh/post_comment.py 2>/dev/null 1>/dev/null --body ~/notes",
                        "env FOO=1 python3 tools/gh/post_comment.py --body ~/notes",
                        "nohup python3 tools/gh/post_comment.py --body ~/notes"):
            with self.subTest(command=command):
                (item,) = shell_parse.simple_commands(command)
                self.assertEqual(gate.item_argv(item), tool)
                self.assertEqual(self.argv(command)[-2:], tool[-2:])

    def test_cd_lone_tilde_at_the_end_or_before_an_operator_binds_home(self) -> None:
        # AC2, pass 2: `cd ~` binds $HOME, never `<cwd>/~`.
        cwd = str(self.repo)
        for text in ("cd ~", "cd ~;", "cd ~ && ls", "cd ~|cat", "(cd ~)"):
            with self.subTest(text=text):
                item = next(i for i in shell_parse.simple_commands(text) if hasattr(i, "argv"))
                self.assertEqual(gate._cd_target(item, cwd), str(Path.home()))
        self.assertEqual(self.argv(self.BASE + "~")[-2:], ["--body", os.path.expanduser("~")])

    def test_cd_tilde_user_binds_that_users_home_only_unquoted(self) -> None:
        # Sticky-wicket PATCH: `cd ~user/w` is expanded as bash does it.
        import getpass  # noqa: PLC0415
        cwd = str(self.repo)
        user = getpass.getuser()
        bare = shell_parse.simple_commands(f"cd ~{user}/w")[0]
        self.assertEqual(gate._cd_target(bare, cwd), os.path.expanduser(f"~{user}/w"))
        self.assertNotEqual(gate._cd_target(bare, cwd), str(Path(cwd) / f"~{user}" / "w"))
        quoted = shell_parse.simple_commands("cd '~root/w'")[0]
        self.assertEqual(gate._cd_target(quoted, cwd), str(Path(cwd) / "~root" / "w"))

    def test_cd_unknown_tilde_user_binds_the_cwd_path(self) -> None:
        # bash leaves an unknown `~name` literal; expanduser does too.
        cwd = str(self.repo)
        item = shell_parse.simple_commands("cd ~nosuchuser1772/w")[0]
        self.assertEqual(gate._cd_target(item, cwd), str(Path(cwd) / "~nosuchuser1772" / "w"))


class HarnessLayer(unittest.TestCase):
    def test_refuses_a_real_run_and_never_an_ordinary_command(self) -> None:
        self.assertIsNotNone(gate.refuses(FORCE_CMD, "/tmp", frozenset()))
        self.assertIsNone(gate.refuses(PRECHECK, "/tmp", frozenset()))
        for command in ("ls -la", "git status", "rg -n x ~/.claude/state/precheck-gate/decisions.jsonl",
                        "cat ~/.claude/state/precheck-gate/decisions.jsonl", "grep x f", "less f"):
            self.assertIsNone(gate.refuses(command, "/tmp", frozenset()), command)

    def test_refuses_routes_through_the_store_guard(self) -> None:
        self.assertIsNotNone(gate.refuses("echo x > ~/.claude/state/precheck-gate/a.json", "/tmp", frozenset()))

    def test_the_layer_set_names_this_module(self) -> None:
        layers = json.loads((HERE / "layersets" / "registry-v1.json").read_text())["layers"]
        self.assertIn("../gate.py", [layer.get("module") for layer in layers])


class RedirectDescriptorDigit(unittest.TestCase):
    """harmonic-forge#1461: a redirect's descriptor digit is not an argument."""

    BASE = "python3 tools/gh/l1_post.py --repo o/r --issue 7 --kind handoff"

    def argv(self, command: str) -> list[str]:
        calls, _others, ok = gate._calls_in(command)
        self.assertTrue(ok)
        self.assertEqual(len(calls), 1)
        return calls[0].argv

    def test_attached_digit_redirects_fingerprint_like_the_plain_call(self) -> None:
        plain = self.argv(self.BASE)
        for suffix in (" > log 2>&1", " 2>/dev/null", " 2>>err", " 1>out", " 0<in", " &>log"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.argv(self.BASE + suffix), plain)

    def test_a_spaced_digit_before_a_redirect_stays_an_argument(self) -> None:
        """Reforge #3 pass 1 (four lenses + cross-family): a spaced digit is an
        argument to bash, so it stays in the fingerprint."""
        for suffix in (" 2 >f", " 1461 > log 2>&1", " 7 >f"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.argv(self.BASE + suffix)[-1], suffix.split()[0])

    def test_quoted_escaped_and_ampersand_digits_stay_arguments(self) -> None:
        """Epoch 3 pass 2 + cross-family: bash keeps these digits."""
        for suffix in (" '2'>f", " \\2>f", " 2''>f", " 7&>f", " 7&>>f", " 10>f"):
            with self.subTest(suffix=suffix):
                self.assertEqual(len(self.argv(self.BASE + suffix)), len(self.argv(self.BASE)) + 1)

    def test_a_digit_not_directly_before_a_redirect_stays_an_argument(self) -> None:
        for suffix, kept in ((" 2 2>f", "2"), (" v2>f", "v2"), (" ٢>f", "٢"), (" note\\ 2>f", "note 2")):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.argv(self.BASE + suffix)[-1], kept)


class RedirectSingleReading(unittest.TestCase):
    """harmonic-forge#1461, second sticky-wicket REFORGE: shell_parse marks the
    digit words before a redirect; the gate drops them from the raw argv before
    prefix stripping and reads that one argv. Only a digit attached to the
    operator is marked; a spaced digit is an argument."""

    BASE = RedirectDescriptorDigit.BASE
    CORPUS = (
        "", " > log 2>&1", " 2>/dev/null", " 2>>err", " 1>out", " 0<in", " &>log",
        " 2>&1>log", " 2<&0", " 2<>f", " 2>|f", " {fd}>f", " 2>&-", " 1>&2 2>&1",
        " 2>&1 | tee log", " 2>&1; true", " && true 2>&1", " 2>'q f'", ' 2>"$HOME/x"',
        " 2<(true)", " 2 >f", " '2'>f", " v2>f", " ٢>f", " note\\ 2>f",
        " # 2>f", " $((1>2))", " <<EOF\n2>x\nEOF",
    )

    @staticmethod
    def main_reading(command: str):
        """main's behavior: no digit word is ever dropped."""
        real = shell_parse.simple_commands

        def no_candidates(text):
            return [i._replace(fd_candidates=()) if isinstance(i, shell_parse.SimpleCommand) else i
                    for i in real(text)]
        return mock.patch.object(gate.shell_parse, "simple_commands", side_effect=no_candidates)

    def paths(self, command: str) -> list[str]:
        calls, _others, ok = gate._calls_in(command)
        self.assertTrue(ok)
        return [c.tool["path"] for c in calls]

    def test_every_reported_bypass_is_found_and_refused(self) -> None:
        """Epoch-2 survivors and the sticky-wicket's fourth case."""
        for command in (
                "python3 2>f tools/gh/kill_check.py run --issue 1 2>&1>log",
                "bash -c 2>/dev/null '" + FORCE_CMD + "' 2>&1>log",
                "bash -c 2>/dev/null '" + FORCE_CMD + "'",
                "env 2>f python3 tools/gh/kill_check.py run --issue 1 2>&1>x",
                "timeout 30 2>f python3 tools/gh/kill_check.py run --issue 1 2>&1>x",
                "2>f python3 tools/gh/kill_check.py run --issue 1",
                "if python3 2>f tools/gh/kill_check.py run --issue 1; then :; fi",
                FORCE_CMD + """ ; bash -c 2>/dev/null 'x "'"""):
            with self.subTest(command=command):
                # A later part that does not parse may leave ok False; the call
                # found before it is still gated.
                self.assertIn("tools/gh/kill_check.py", [c.tool["path"] for c in gate._calls_in(command)[0]])
                self.assertIsNotNone(gate.refuses(command, "/tmp", frozenset()))

    def test_a_spaced_prefix_argument_is_kept_and_the_call_found(self) -> None:
        """Pitch inspection's case: `timeout 5 >f` keeps its `5`, so the
        prefix stripper never eats `bash` and the inner call is found."""
        command = "timeout 5 >f bash -c '" + FORCE_CMD + "'"
        self.assertIn("tools/gh/kill_check.py", self.paths(command))
        self.assertIsNotNone(gate.refuses(command, "/tmp", frozenset()))

    def test_an_attached_descriptor_before_the_program_fingerprints_the_plain_call(self) -> None:
        """Reforge #3 pass 1 (correctness): these were refused as ambiguous
        even with a receipt; the executed argv is the plain call's."""
        plain = gate._calls_in(FORCE_CMD)[0][0].argv
        for prefix in ("2>f ", "env 2>f ", "x=1 2>f ", "timeout 30 2>f "):
            with self.subTest(prefix=prefix):
                calls = gate._calls_in(prefix + FORCE_CMD)[0]
                self.assertEqual([c.argv for c in calls], [plain])

    def test_a_spaced_digit_never_reuses_a_shorter_receipt(self) -> None:
        """Reforge #3 pass 1 (silent-bypass): `run 1461 7 >f` runs with `7`;
        its fingerprint must carry it, never match a receipt for `run 1461`."""
        calls = gate._calls_in("python3 tools/gh/kill_check.py run 1461 7 >f")[0]
        self.assertEqual(calls[0].argv, ["run", "1461", "7"])

    def test_a_nested_call_survives_a_later_unparseable_part(self) -> None:
        """Reforge #3 pass 1 (test-honesty): a call found inside `bash -c`
        before a part that does not parse is still gated."""
        command = """bash -c "python3 tools/gh/kill_check.py run --issue 1 ; bash -c 'x \\"'" """
        self.assertIn("tools/gh/kill_check.py", [c.tool["path"] for c in gate._calls_in(command)[0]])
        self.assertIsNotNone(gate.refuses(command, "/tmp", frozenset()))

    def test_a_redirected_shell_wrapper_is_one_call(self) -> None:
        plain = gate._calls_in("bash -c '" + FORCE_CMD + "'")[0]
        redirected = gate._calls_in("bash -c '" + FORCE_CMD + "' 2>/dev/null")[0]
        self.assertEqual(len(redirected), 1)
        self.assertEqual(redirected[0].argv, plain[0].argv)

    def test_an_unparseable_command_is_unparsed_as_on_main(self) -> None:
        self.assertFalse(gate._calls_in(self.BASE + " 'unterminated")[2])

    def test_the_corpus_finds_at_least_the_calls_main_finds(self) -> None:
        for suffix in self.CORPUS:
            command = self.BASE + suffix
            with self.subTest(suffix=suffix):
                with self.main_reading(command):
                    main_calls, _o, main_ok = gate._calls_in(command)
                calls, _others, ok = gate._calls_in(command)
                self.assertEqual(ok, main_ok)
                for call in main_calls:
                    self.assertIn(call.tool["path"], [c.tool["path"] for c in calls])

    def test_the_corpus_never_allows_what_main_refuses(self) -> None:
        for suffix in self.CORPUS:
            command = FORCE_CMD + suffix
            with self.subTest(suffix=suffix):
                with self.main_reading(command):
                    main_refused = gate.refuses(command, "/tmp", frozenset()) is not None
                if main_refused:
                    self.assertIsNotNone(gate.refuses(command, "/tmp", frozenset()))

    def test_a_redirect_inserted_anywhere_never_ungates_the_call(self) -> None:
        """Fuzz (sticky-wicket prescription): an attached ` 2>f` or ` 1>&2`
        inserted between any two words of a gated command, alone or with a
        trailing ` 2>&1>log`, is always found and refused."""
        words = shlex.split(FORCE_CMD)
        prefixes = ([], ["env"], ["timeout", "30"], ["nice", "-n", "5"], ["command"])
        for prefix in prefixes:
            base = prefix + words
            for at in range(len(base) + 1):
                for redirect in ("2>f", "1>&2", "0<in"):
                    for tail in ("", " 2>&1>log"):
                        command = " ".join(shlex.quote(w) for w in base[:at]) + " " + redirect \
                            + " " + " ".join(shlex.quote(w) for w in base[at:]) + tail
                        with self.subTest(command=command):
                            self.assertIsNotNone(gate.refuses(command.strip(), "/tmp", frozenset()))


def is_ordered_subsequence(expected: list[str], got: list[str]) -> bool:
    """harmonic-forge#1481: True when every word of `expected` appears in `got`
    in order, so `got` drops no word bash keeps (it may keep extra ones)."""
    remaining = iter(got)
    return all(word in remaining for word in expected)


class OrderedSubsequence(unittest.TestCase):
    def test_equal_and_extra_words_pass(self):
        self.assertTrue(is_ordered_subsequence(["run", "1461", "a"], ["run", "1461", "a"]))
        self.assertTrue(is_ordered_subsequence(["run", "1461", "a"], ["run", "1461", "2", "a"]))

    def test_a_dropped_word_fails_even_when_got_is_longer(self):
        self.assertFalse(is_ordered_subsequence(["run", "1461", "a"], ["run", "1461", "x", "y"]))

    def test_order_matters(self):
        self.assertFalse(is_ordered_subsequence(["run", "1461", "a"], ["1461", "run", "a"]))


class BashOracle(unittest.TestCase):
    """Sticky-wicket PATCH, epoch 3: real bash is the judge. For every spelling
    the gate's argv keeps every word bash passes, in order (harmonic-forge#1481:
    an ordered subsequence, not a length comparison). Extra words mean no receipt
    matches and the call is refused. Dropping a word bash keeps is the only
    divergence that can reuse a receipt, and it fails here, except for the
    quoted redirects pinned in AC3."""

    DIGITS = ("2", "7", "0", "10", "'2'", "\\2", "2''")
    OPERATORS = (">f", ">>f", ">|f", ">&2", "<in", "<>f", "&>f", "&>>f")

    def corpus(self):
        for digit in self.DIGITS:
            for op in self.OPERATORS:
                yield f"{digit}{op}"
                yield f"{digit} {op}"
        yield from ("2>&1", "1>f 2>&1", "{fd}>f", "2\\\n>f", "x;2>f", "2>f 7")
        yield from ("x # '>' y", "x # '<' y")  # harmonic-forge#1481: a comment

    #: harmonic-forge#1481 sticky-wicket PATCH: an ANSI-C `$'…'` before a quoted
    #: redirect. shlex does not decode `$'…'`, so the gate's argv differs from
    #: bash's here on origin/main too (a residual, not a regression). The
    #: default reading must stay main's there, a redirect.
    MAIN_GAP = ("$'\\'' x' '>' y\\'", "$'\\'' '>' y\\'", "$'\\'' x' '<' y\\'")
    #: harmonic-forge#1481 AC3 rows: the gate reads a quoted or escaped redirect
    #: character as a redirect and drops it and the next word. A ruled residual
    #: (operator Q93): the tool's own check reads bash's argv (ToolReadsRealArgv1481).
    AC3 = ("'>' x", "\\> x", '">" x', "'<' x", "\\< x", '"<" x')

    def bash_argv(self, tail: str, tmp: str) -> list[str] | None:
        """bash's argv for `f run 1461 <tail>`, captured in a fresh file per
        case; None when bash exits non-zero or writes no file."""
        out = Path(tempfile.mkdtemp(dir=tmp)) / "argv"
        script = f'f(){{ printf "%s\\0" "$@" > {shlex.quote(str(out))}; }}; f run 1461 {tail}'
        result = subprocess.run(["bash", "-c", script], cwd=tmp, capture_output=True, timeout=10,
                                input="")
        if result.returncode != 0 or not out.exists():
            return None
        return out.read_text().split("\0")[:-1]

    def test_bash_argv_is_none_for_a_failed_or_unwritten_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.bash_argv("a", tmp), ["run", "1461", "a"])
            self.assertIsNone(self.bash_argv("; exit 3", tmp))
            self.assertIsNone(self.bash_argv("<missing", tmp))

    def test_bash_argv_is_fresh_when_bash_exits_zero_without_calling_f(self):
        # Preclose pass 1 (test-honesty): freshness alone. The redirect fails,
        # so f never runs, and `|| true` makes bash exit 0. A capture file
        # shared with the previous case would hand back that case's argv.
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.bash_argv("a", tmp), ["run", "1461", "a"])
            self.assertIsNone(self.bash_argv("<missing || true", tmp))

    def test_the_gate_never_drops_a_word_bash_keeps(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "in").write_text("")
            for tail in self.corpus():
                with self.subTest(tail=tail):
                    expected = self.bash_argv(tail, tmp)
                    self.assertIsNotNone(expected, f"bash did not run {tail!r}")
                    calls, _others, ok = gate._calls_in(f"python3 tools/gh/kill_check.py run 1461 {tail}")
                    if not ok:
                        continue  # unparsed: the gate allows, and the tool's own check decides
                    # A parsed command with no gated call is a dropped call, not a skip.
                    self.assertTrue(calls, f"gate found no call in {tail!r}")
                    got = [call.argv for call in calls]
                    self.assertTrue(self.gate_keeps_bash_words(expected, got),
                                    f"gate {got} vs bash {expected}")

    @staticmethod
    def gate_keeps_bash_words(expected: list[str], got: list[list[str]]) -> bool:
        """Some checked call keeps every word bash passes, in order."""
        return any(is_ordered_subsequence(expected, argv) for argv in got)

    def test_the_oracle_rejects_a_same_length_argv_that_drops_a_word(self):
        """harmonic-forge#1481 preclose pass 1, S4: a length comparison would
        accept these; the oracle must not."""
        expected = ["run", "1461", ">", "x"]
        self.assertFalse(self.gate_keeps_bash_words(expected, [["run", "1461", "x", "y"]]))
        self.assertFalse(self.gate_keeps_bash_words(expected, [["run", "1461", "x", ">", "y"]]))
        self.assertTrue(self.gate_keeps_bash_words(expected, [["run", "1461", ">", "x"]]))

    def test_a_quoted_redirect_is_a_known_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            for tail in self.AC3:
                with self.subTest(tail=tail):
                    calls, _others, ok = gate._calls_in(f"python3 tools/gh/kill_check.py run 1461 {tail}")
                    self.assertTrue(ok)
                    self.assertEqual([c.argv for c in calls], [["run", "1461"]])
                    self.assertEqual(self.bash_argv(tail, tmp), ["run", "1461", "<" if "<" in tail else ">", "x"])

    def test_an_ansi_c_quote_keeps_mains_reading(self):
        for tail in self.MAIN_GAP:
            command = f"python3 tools/gh/kill_check.py run 1461 {tail}"
            with self.subTest(tail=tail):
                got = shell_parse.simple_commands(command)
                self.assertTrue(any(item.redirects for item in got
                                    if isinstance(item, shell_parse.SimpleCommand)), got)


class QuotedRedirectGate1481(unittest.TestCase):
    def test_a_quote_inside_a_comment_does_not_hide_a_gated_run(self):
        # Preclose pass 1, fail-direction: bash runs line 2's real run.
        command = "echo x # '\n>' o\\' python3 tools/gh/kill_check.py run 1461"
        self.assertIsNotNone(gate.refuses(command, "/tmp", frozenset()))

    def test_an_empty_delimiter_heredoc_does_not_hide_a_gated_run(self):
        # Preclose pass 2, fail-direction (a).
        command = "cat <<''\n'\n\n>' o\\' python3 tools/gh/kill_check.py run 1461"
        self.assertIsNotNone(gate.refuses(command, "/tmp", frozenset()))


class ToolReadsRealArgv1481(GateCase):
    """harmonic-forge#1481 (operator Q93): why the gate's quoted-redirect gap is
    accepted. The gate reads `<call> '>' x` as `<call>`, so a receipt for `<call>`
    passes it; the tool's own check reads the argv bash passes and refuses."""

    def test_a_receipt_for_the_shorter_call_never_admits_the_real_run(self):
        self.record(KILL, shlex.split(PRECHECK)[2:])
        argv = shlex.split(FORCE_CMD)[2:]
        self.assertIsNone(self.decide(FORCE_CMD + " '>' x"))
        self.assertIsNone(R.consume(KILL, argv, cwd=self.repo))
        self.assertIn("no live precheck receipt", R.consume(KILL, [*argv, ">", "x"], cwd=self.repo))


class ShellParseFdCandidates(unittest.TestCase):
    def test_a_digit_before_a_redirect_is_a_candidate_and_argv_is_unchanged(self) -> None:
        (item,) = shell_parse.simple_commands("cmd a 2>f b 7 >g")
        self.assertEqual(item.argv, ["cmd", "a", "2", "b", "7"])
        self.assertEqual(item.fd_candidates, (2,))  # the spaced 7 is an argument

    def test_indices_count_from_after_stripped_reserved_words(self) -> None:
        item = shell_parse.simple_commands("if cmd 2>f x; then :; fi")[0]
        self.assertEqual(item.argv, ["cmd", "2", "x"])
        self.assertEqual(item.fd_candidates, (1,))

    def test_only_a_proven_descriptor_is_a_candidate(self) -> None:
        for command in ("cmd 10>f", "cmd '2'>f", "cmd \\2>f", "cmd 2''>f", "cmd 7&>f", "cmd 2 >f", "cmd x2>f"):
            with self.subTest(command=command):
                self.assertEqual(shell_parse.simple_commands(command)[0].fd_candidates, ())
        for command in ("cmd 2>f", "x;2>f", "2>f cmd", "cmd 0<in", "cmd 1>>f"):
            with self.subTest(command=command):
                self.assertTrue(shell_parse.simple_commands(command)[-1].fd_candidates)

    def test_the_field_defaults_to_empty(self) -> None:
        self.assertEqual(shell_parse.SimpleCommand(["a"], [], None, None).fd_candidates, ())


class RewriteToPrecheck(GateCase):
    """harmonic-forge#1452: one plain receipt-less real call runs as its precheck."""

    L1 = ("python3 tools/gh/l1_post.py --repo vitalharmony/harmonic-forge --issue 7 --kind handoff "
          "--sha HEAD --branch b --file f.md")

    def hook(self, command: str, session: str = SESSION, **extra) -> dict | None:
        """The hook's own printed output for one Bash call."""
        sys.path.insert(0, str(FORGE / "tools" / "hooks"))
        import precheck_gate  # noqa: PLC0415
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command, **extra},
                              "session_id": session, "cwd": str(self.repo), "tool_use_id": "tu-1"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload.encode()))):
            self.assertEqual(precheck_gate.main(), 0)
        return json.loads(out.getvalue())["hookSpecificOutput"] if out.getvalue() else None

    def assert_refused(self, command: str, **kwargs) -> None:
        got = self.hook(command, **kwargs)
        self.assertIsNotNone(got, command)
        self.assertEqual(got.get("permissionDecision"), "deny", command)
        self.assertNotIn("updatedInput", got)
        logged = [row["outcome"] for row in self.rows() if row["outcome"] != "budget-shadow"]
        self.assertEqual(logged[-1], "refused")

    def test_a_receiptless_call_runs_as_its_precheck_and_says_so(self) -> None:
        # AC1: no permission decision, the other input fields kept, the note.
        got = self.hook(FORCE_CMD, description="d", timeout=5000)
        self.assertEqual(got["updatedInput"], {"command": PRECHECK, "description": "d", "timeout": 5000})
        self.assertNotIn("permissionDecision", got)
        note = got["additionalContext"]
        for part in ("only the PRECHECK is run", "did NOT run", "nothing was posted", f"  {FORCE_CMD}\n"):
            self.assertIn(part, note)
        rid = note.split("Refusal id: ")[1][:12]
        self.assertIn(f"FORCE F1291 gate {rid}: <reason>", note)
        self.assertEqual(gate.read_refusal(rid)["session"], SESSION)

    def test_every_mode_rewrites_to_its_precheck_and_never_the_real_form(self) -> None:
        # AC2: classified again from the text the hook prints.
        for command in (FORCE_CMD, self.L1,
                        "mise run kill-check -- run --repo vitalharmony/harmonic-forge --issue 1291 "
                        "--checks checks.json",
                        "python3 tools/gh/check_lane3_ready.py --issue 5 --mark-active",
                        "mise run lane3-begin -- --issue 5",
                        "python3 tools/gh/repo_hygiene.py --prune-worktrees",
                        "python3 tools/gh/post_comment.py --repo o/r --issue 1 --file 'a b.md'",
                        f"python3 tools/lane/lane1_rebase.py {self.repo} 1291 main",
                        "tools/lane/lanes-claude --session x"):
            with self.subTest(command=command):
                text = self.hook(command)["updatedInput"]["command"]
                self.assertNotEqual(text, command)
                (call,), _others, ok = gate._calls_in(text)
                self.assertTrue(ok)
                self.assertFalse(R.classify(call.tool, call.argv)[1], text)
                self.assertNotIn("--mark-active", text)

    def test_every_precheck_mode_in_the_registry_is_covered(self) -> None:
        # AC2, from the registry's own examples, so a new mode cannot be missed.
        refused, rewritten = [], []
        for tool in R.registry()["tools"]:
            for mode in R.precheck_tool(tool["path"])["modes"] if R.precheck_tool(tool["path"]) else ():
                if not mode.get("precheck_form"):
                    continue
                program = tool["path"] if not tool["path"].endswith(".py") else f"python3 {tool['path']}"
                argv = mode["examples"]["match"][0]
                command = f"{program} {shlex.join(argv)}"
                with self.subTest(command=command):
                    (call,), _others, _ok = gate._calls_in(command)
                    text = gate.rewrite_for(command, call, mode)
                    if not mode["receipt_writer"]:
                        self.assertIsNone(text)
                        refused.append(mode["name"])
                        continue
                    (again,), _others, ok = gate._calls_in(text)
                    self.assertTrue(ok)
                    self.assertFalse(R.classify(again.tool, again.argv)[1], text)
                    rewritten.append(mode["name"])
        self.assertEqual(refused, ["record --operator-ruling"])
        self.assertGreaterEqual(len(rewritten), 8)

    def test_a_mode_whose_precheck_writes_no_receipt_is_refused(self) -> None:
        # Q46: only a FORCE line releases it, so a rewrite would repeat forever.
        self.assert_refused("python3 tools/gh/sticky_receipt.py record --operator-ruling --repo o/r "
                            "--issue 5 --through 9 --verdict PATCH --comment-url u")

    def test_a_mise_named_by_path_is_refused(self) -> None:
        tail = "mise run kill-check -- run --repo vitalharmony/harmonic-forge --issue 1291 --checks checks.json"
        self.assertIn("updatedInput", self.hook(tail))
        for program in ("/usr/bin/", "./"):
            with self.subTest(program=program):
                self.assert_refused(program + tail)

    def test_a_fault_logging_the_rewrite_refuses(self) -> None:
        real = gate.log

        def log(outcome, **kwargs):
            if outcome == "rewritten-precheck":
                raise RuntimeError("boom")
            return real(outcome, **kwargs)
        with mock.patch.object(gate, "log", side_effect=log):
            self.assert_refused(FORCE_CMD)

    def test_the_rewritten_command_is_allowed_once_as_the_precheck(self) -> None:
        text = self.hook(FORCE_CMD)["updatedInput"]["command"]
        self.assertIsNone(self.hook(text))
        self.assertEqual([r["outcome"] for r in self.rows()], ["rewritten-precheck", "precheck"])

    def test_a_clean_precheck_releases_the_original_call(self) -> None:
        self.hook(FORCE_CMD)
        self.record(KILL, shlex.split(PRECHECK)[2:])
        self.assertIsNone(self.hook(FORCE_CMD))
        self.assertEqual(self.rows()[-1]["outcome"], "allowed-receipt")

    def test_the_rewrite_is_its_own_outcome_and_the_run_joins_it(self) -> None:
        # AC4
        import budget  # noqa: PLC0415
        import gate_report  # noqa: PLC0415
        import record_precheck_outcome  # noqa: PLC0415
        self.hook(FORCE_CMD)
        (row,) = self.rows()
        self.assertEqual((row["outcome"], row["tool"], row["mode"]), ("rewritten-precheck", KILL, MODE))
        self.assertTrue(row["fp"] and row["tuid"])
        self.assertEqual(gate_report._outcome(row), "rewritten-precheck")
        self.assertNotIn("rewritten-precheck", budget.PASSING | budget.REFUSED)
        record_precheck_outcome.record({"tool_name": "Bash", "hook_event_name": "PostToolUse",
                                        "tool_use_id": "tu-1", "session_id": SESSION})
        self.assertEqual((self.rows()[-1]["outcome"], self.rows()[-1]["tuid"]), ("ran-ok", row["tuid"]))

    def test_anything_but_one_plain_call_is_refused(self) -> None:
        # AC5
        for command in (f"cd {self.repo} && {FORCE_CMD}", f"{FORCE_CMD} && echo x", f"{FORCE_CMD}; echo x",
                        f"{FORCE_CMD} &", f"{FORCE_CMD};", f"{FORCE_CMD} | cat", f"{FORCE_CMD} > log",
                        f"{FORCE_CMD} 2>&1", f"{FORCE_CMD}\necho x", f"({FORCE_CMD})",
                        f"bash -c {shlex.quote(FORCE_CMD)}", f"timeout 60 {FORCE_CMD}", f"env X=1 {FORCE_CMD}",
                        f"X=1 {FORCE_CMD}", f"{FORCE_CMD} && {FORCE_CMD}",
                        FORCE_CMD.replace("python3 ", "python3 -I ")):
            with self.subTest(command=command):
                self.assert_refused(command)

    def test_a_second_mise_task_is_refused(self) -> None:
        # AC5: `:::` is plain text to bash, and starts a second task for mise.
        call = "mise run kill-check run --repo o/r --issue 1 --checks c.json"
        self.assertIn("updatedInput", self.hook(call))
        self.assert_refused(f"{call} ::: lane3-end")

    def test_a_word_bash_would_expand_is_refused(self) -> None:
        # AC5: the text must be literal, or the rewrite would quote what bash expands.
        for tail in (" --base $X", ' --base "$X"', " --base $(id)", " --base `id`", " --base ~/x",
                     " --base *.py", " --base {a,b}", " --base a\\ b"):
            with self.subTest(tail=tail):
                self.assert_refused(FORCE_CMD + tail)

    def test_a_fault_while_rewriting_refuses_and_never_allows(self) -> None:
        for name in ("rewrite_for", "rewrite_note", "_plain_call"):
            with self.subTest(name=name), mock.patch.object(gate, name, side_effect=RuntimeError("boom")):
                self.assert_refused(FORCE_CMD)

    def test_a_rewrite_that_is_not_this_calls_precheck_is_refused(self) -> None:
        # AC2: whatever the builder returns is classified again.
        for text in (FORCE_CMD, "python3 tools/gh/repo_hygiene.py --prune-worktrees --dry-run", "echo hi",
                     PRECHECK + " && " + FORCE_CMD):
            with self.subTest(text=text), mock.patch.object(gate, "precheck_command", return_value=text):
                self.assert_refused(FORCE_CMD)

    def test_a_sessionless_call_is_refused(self) -> None:
        self.assert_refused(FORCE_CMD, session="")

    def test_only_the_hook_asks_for_a_rewrite(self) -> None:
        self.assertIn("precheck gate (harmonic-forge#1291)", gate.refuses(FORCE_CMD, "/tmp", frozenset()))
        self.assertIsInstance(self.decide(FORCE_CMD), str)


if __name__ == "__main__":
    unittest.main()
