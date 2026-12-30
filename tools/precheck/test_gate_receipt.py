"""harmonic-forge#1291 decisions 2-4: state-bound receipts, written only at a
tool's clean point. Synthetic fixtures only: a temp git repo, a temp store."""
from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
FORGE = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(FORGE / "tools" / "gh"))
import gate  # noqa: E402
import gate_receipt as R  # noqa: E402

SESSION = "sess-1291"
PRECLOSE = str(FORGE / "tools" / "gh" / "preclose_check.py")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Store(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "t")
        git(self.repo, "config", "user.email", "t@example.test")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "a")
        (self.repo / "b.md").write_text("body\n")
        env = mock.patch.dict(os.environ, {"PRECHECK_GATE_DIR": str(self.root / "store"),
                                           "CLAUDE_CODE_SESSION_ID": SESSION, "HF_CALLER_CWD": ""})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PREFLIGHT_RECEIPT_DIR", None)

    def record(self, tool: str, argv: list[str], **kw):
        return R.record(tool, argv, self.repo, _argv0=str(FORGE / tool), **kw)

    def gate(self, command: str) -> str | None:
        return gate.decide({"tool_name": "Bash", "tool_input": {"command": command},
                            "session_id": SESSION, "cwd": str(self.repo)})

    def receipts(self) -> list[Path]:
        return list((self.root / "store").rglob("*.json")) if (self.root / "store").exists() else []


#: The sample gated tool: l1_post (precheck `--dry-run`, binds --sha and --file).
L1 = "tools/gh/l1_post.py"
L1_REAL = ["--repo", "vitalharmony/harmonic-forge", "--issue", "1291", "--kind", "ae", "--sha", "HEAD",
           "--file", "b.md"]
L1_ARGS = [*L1_REAL, "--dry-run"]
L1_CMD = "python3 tools/gh/l1_post.py " + " ".join(L1_REAL)


class ReceiptBinding(Store):
    def test_receipt_bound_to_exact_args(self) -> None:
        self.record(L1, L1_ARGS)
        self.assertIsNone(self.gate(L1_CMD))
        self.assertIsNotNone(self.gate(L1_CMD + " --branch x"))
        self.assertIsNotNone(self.gate(L1_CMD.replace("1291", "1292")))
        self.assertIsNotNone(self.gate(L1_CMD.replace("--kind ae", "--kind handoff")))

    def test_receipt_dies_when_head_moves(self) -> None:
        """kill_check's run binds --head (registry bind_args)."""
        checks = self.root / "checks.json"
        checks.write_text("[]")
        argv = ["run", "--repo", "R", "--issue", "1", "--checks", str(checks), "--validate"]
        self.record("tools/gh/kill_check.py", argv)
        real = "python3 tools/gh/kill_check.py " + " ".join(argv[:-1])
        self.assertIsNone(self.gate(real))
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "b")
        self.assertIsNotNone(self.gate(real))

    def test_l1_post_receipt_dies_when_head_or_body_moves(self) -> None:
        self.record(L1, L1_ARGS)
        self.assertIsNone(self.gate(L1_CMD))
        (self.repo / "b.md").write_text("edited\n")
        self.assertIn("real run with no live precheck receipt", self.gate(L1_CMD))
        (self.repo / "b.md").write_text("body\n")
        self.assertIsNone(self.gate(L1_CMD))
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "b")  # HEAD moved, within 30 min
        self.assertIn("real run with no live precheck receipt", self.gate(L1_CMD))

    def test_checks_file_content_is_bound(self) -> None:
        checks = self.root / "checks.json"
        checks.write_text("[]")
        argv = ["run", "--repo", "R", "--issue", "1", "--checks", str(checks), "--validate"]
        self.record("tools/gh/kill_check.py", argv)
        checks.write_text('[{"patch": "x"}]')
        self.assertIsNotNone(self.gate("python3 tools/gh/kill_check.py " + " ".join(argv[:-1])))

    def test_unbound_mode_expires_after_1800s(self) -> None:
        argv = ["--session", "x", "--dry-run"]
        self.record("tools/lane/lanes-claude", argv, now=1000.0)
        tool = R.precheck_tool("tools/lane/lanes-claude")
        mode, real = R.classify(tool, ["--session", "x"])
        self.assertTrue(real)
        self.assertEqual(mode["binds"], [])
        fp = R.fingerprint(tool, mode, ["--session", "x"], self.repo)
        self.assertIsNotNone(R.live_receipt(SESSION, fp, now=1000.0 + 1799))
        self.assertIsNone(R.live_receipt(SESSION, fp, now=1000.0 + 1800))

    def test_the_receipt_never_holds_the_command_text(self) -> None:
        self.record(L1, L1_ARGS)
        (path,) = self.receipts()
        self.assertNotIn("vitalharmony/harmonic-forge", path.read_text())


class ReceiptWriters(Store):
    def test_only_the_tool_itself_records(self) -> None:
        with self.assertRaises(R.ReceiptRefused):
            R.record(L1, L1_ARGS, self.repo, _argv0="/usr/bin/python3")
        with self.assertRaises(R.ReceiptRefused):
            R.record(L1, L1_ARGS, self.repo, _argv0=str(FORGE / "tools" / "gh" / "kill_check.py"))
        self.assertEqual(self.receipts(), [])

    def test_a_real_run_is_never_recorded_as_its_precheck(self) -> None:
        with self.assertRaises(R.ReceiptRefused):
            self.record(L1, L1_REAL)

    def test_the_cli_records_only_for_a_non_python_tool(self) -> None:
        self.assertEqual(R.main(["record", "--tool", L1, "--", *L1_ARGS]), 2)
        with mock.patch.dict(os.environ, {"HF_CALLER_CWD": str(self.repo)}):
            self.assertEqual(R.main(["record", "--tool", "tools/lane/lanes-claude", "--",
                                     "--session", "x", "--dry-run"]), 0)
        self.assertIsNone(self.gate("lanes-claude --session x"))

    def test_the_second_lane1_flags_are_a_precheck_form(self) -> None:
        args = ["--lane1-name", "CymaGraph", "--second-lane1-dir", "/x/harmonic-forge",
                "--second-lane1-name", "Harmonic Forge"]
        self.assertEqual(R._lanes_claude([*args, "--dry-run"])[0], "dry-run")
        self.assertEqual(R._lanes_claude(args)[0], "launch")
        self.assertEqual(R._lanes_claude(["--session", "x", "--stop-second-lane1"])[0], "stop")
        with mock.patch.dict(os.environ, {"HF_CALLER_CWD": str(self.repo)}):
            self.assertEqual(R.main(["record", "--tool", "tools/lane/lanes-claude", "--",
                                     *args, "--dry-run"]), 0)

    def _preclose_main(self, argv: list[str], complete) -> None:
        import preclose_check  # noqa: PLC0415
        with mock.patch.object(sys, "argv", [PRECLOSE, *argv]), \
                mock.patch.object(preclose_check, "complete", complete), \
                mock.patch.dict(os.environ, {"HF_CALLER_CWD": str(self.repo)}), \
                contextlib.redirect_stderr(io.StringIO()):
            with contextlib.suppress(SystemExit):
                preclose_check.main()

    def test_preclose_force_modes_are_grant_guarded_only(self) -> None:
        """Operator ruling 2026-11-19 (finding 8): preclose's FORCE modes are not
        precheck-gated; a non-force run writes no receipt, and the gate never
        refuses a forced run (force_grant.require is its guard)."""
        argv = ["--repo", "vitalharmony/harmonic-forge", "--issue", "1291", "--complete", "--own-model", "m"]
        self._preclose_main(argv, lambda args: 0)
        self.assertEqual(self.receipts(), [])
        cmd = "python3 tools/gh/preclose_check.py " + " ".join(argv)
        for force in (" --force", " --force --reforge", " --cluster-verdict PATCH --force"):
            self.assertIsNone(self.gate(cmd + force), force)

    def test_lane3_readiness_run_unlocks_mark_active(self) -> None:
        """Finding 4: a passed check_lane3_ready run without --mark-active is
        the receipt writer for lane3-begin's --mark-active run."""
        import check_lane3_ready as C  # noqa: PLC0415
        sweep = {"html_url": "u", "body": ""}
        patches = [mock.patch.object(sys, "argv", [str(FORGE / "tools/gh/check_lane3_ready.py")]),
                   mock.patch.object(C, "current_repo", return_value="vitalharmony/harmonic-forge"),
                   mock.patch.object(C, "apply_project_identity"),
                   mock.patch.object(C, "fetch_comments", return_value=[]),
                   mock.patch.object(C, "current_head_sha", return_value="a" * 40),
                   mock.patch.object(C, "resolve_gate_authority", return_value=({"html_url": "u", "id": 1}, "ok")),
                   mock.patch.object(C, "latest_by_kind", return_value=sweep),
                   mock.patch.object(C, "parse_write_tier", return_value="R"),
                   mock.patch.object(C, "tier_w_availability", return_value=""),
                   mock.patch.object(C, "clear_marker"), mock.patch.object(C, "mark_active"),
                   mock.patch.dict(os.environ, {"HF_CALLER_CWD": str(self.repo)}),
                   contextlib.redirect_stdout(io.StringIO())]
        self.assertIsNotNone(self.gate("mise run lane3-begin -- --issue 5"))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            C.main(["--issue", "5"])
        self.assertIsNone(self.gate("mise run lane3-begin -- --issue 5"))

    def test_tool_only_extra_state_is_bound_by_the_backstop(self) -> None:
        argv = ["--check", str(self.repo), "1", "main"]
        self.record("tools/lane/lane1_rebase.py", argv, extra="old|main")
        self.assertIsNone(R.consume("tools/lane/lane1_rebase.py", argv[1:], cwd=self.repo, extra="old|main"))
        self.assertIsNotNone(R.consume("tools/lane/lane1_rebase.py", argv[1:], cwd=self.repo, extra="new|main"))


class RealStoreBackstopGuard(Store):
    """harmonic-forge#1555 AC2: a test process never appends a refused-backstop
    row to the real decision log; the refusal itself is unchanged. The real
    store is patched to this test's temporary store, never the account's. The
    refusal is the extra-moved backstop that
    `test_tool_only_extra_state_is_bound_by_the_backstop` already exercises."""

    TOOL = "tools/lane/lane1_rebase.py"

    def refuse(self, real: Path) -> str | None:
        argv = ["--check", str(self.repo), "1", "main"]
        self.record(self.TOOL, argv, extra="old|main")
        with mock.patch.object(R, "REAL_STORE_DIR", real):
            return R.consume(self.TOOL, argv[1:], cwd=self.repo, extra="new|main")

    def backstops(self) -> list[str]:
        log = self.root / "store" / "decisions.jsonl"
        rows = log.read_text().splitlines() if log.exists() else []
        return [r for r in rows if "refused-backstop" in r]

    def test_tc5_no_backstop_row_at_the_real_store_in_a_test(self) -> None:
        self.assertIsNotNone(self.refuse(self.root / "store"))
        self.assertEqual(self.backstops(), [])

    def test_tc5_a_store_that_is_not_the_real_one_still_logs(self) -> None:
        self.assertIsNotNone(self.refuse(self.root / "elsewhere"))
        self.assertEqual(len(self.backstops()), 1)

    def test_tc6_the_refusal_text_is_the_same_with_the_guard_on(self) -> None:
        unguarded = self.refuse(self.root / "elsewhere")
        guarded = self.refuse(self.root / "store")
        self.assertIsNotNone(guarded)
        self.assertEqual(guarded, unguarded)


class SessionlessBackstop(Store):
    """harmonic-forge#1738 AC1/AC2: a refusal in a process with no session id
    says so, and every backstop row names its caller without arguments or values."""

    TOOL = "tools/lane/lane1_rebase.py"

    def refuse(self, *, session: str | None) -> str | None:
        argv = ["--check", str(self.repo), "1", "main"]
        env = {"CLAUDE_CODE_SESSION_ID": session} if session else {}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(R, "REAL_STORE_DIR", self.root / "elsewhere"):
            if not session:
                os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            return R.consume(self.TOOL, argv[1:], cwd=self.repo, extra="x|main")

    def rows(self) -> list[dict]:
        import json  # noqa: PLC0415
        log = self.root / "store" / "decisions.jsonl"
        return [json.loads(r) for r in log.read_text().splitlines()] if log.exists() else []

    def test_a_sessionless_refusal_is_no_session_and_says_so(self) -> None:
        """Kill checks 1 and 2."""
        text = self.refuse(session=None)
        self.assertIn("CLAUDE_CODE_SESSION_ID is unset in this process", text)
        self.assertIn("shared no-session bucket", text)
        self.assertEqual([r["reason"] for r in self.rows()], ["no-session"])

    def test_a_sessionless_refusal_whose_extra_moved_is_still_no_session(self) -> None:
        """Sticky-wicket PATCH (amended AC1): a no-session receipt whose extra
        binding moved still logs reason no-session."""
        argv = ["--check", str(self.repo), "1", "main"]
        with mock.patch.dict(os.environ, {}), \
                mock.patch.object(R, "REAL_STORE_DIR", self.root / "elsewhere"):
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            self.record(self.TOOL, argv, extra="old|main")
            text = R.consume(self.TOOL, argv[1:], cwd=self.repo, extra="new|main")
        self.assertIn("CLAUDE_CODE_SESSION_ID is unset", text)
        self.assertEqual([r["reason"] for r in self.rows()], ["no-session"])

    def test_an_oversized_lane_never_hides_the_refusal(self) -> None:
        import sys as _sys  # noqa: PLC0415
        _sys.path.insert(0, str(HERE))
        import gate_report  # noqa: PLC0415
        with mock.patch.dict(os.environ, {"LANE": "L" * 70000}):
            self.refuse(session=None)
        self.refuse(session=None)
        found = [r for r in gate_report.rows() if r.get("outcome") == "refused-backstop"]
        self.assertEqual(len(found), 2)

    def test_a_refusal_with_a_session_is_unchanged(self) -> None:
        text = self.refuse(session=SESSION)
        self.assertNotIn("CLAUDE_CODE_SESSION_ID", text)
        self.assertEqual([r["reason"] for r in self.rows()], ["no-receipt"])

    def test_every_backstop_row_names_its_caller_and_nothing_else(self) -> None:
        """Kill checks 3 and 4: the chain, orphaned, lane and cwd keys, and no
        other; each link has only comm and a true/false/null flag."""
        with mock.patch.dict(os.environ, {"LANE": "1"}):
            self.refuse(session=None)
        caller = self.rows()[0]["caller"]
        self.assertEqual(set(caller), {"chain", "orphaned", "lane", "cwd"})
        self.assertEqual(caller["lane"], "1")
        self.assertEqual(caller["cwd"], Path.cwd().name)
        self.assertTrue(caller["chain"])
        for link in caller["chain"]:
            self.assertEqual(set(link), {"comm", "sid"})
            self.assertIn(link["sid"], (True, False, None))


class UnregisteredTool(Store):
    """harmonic-forge#1827 AC1: a tool path the registry does not hold refuses
    at runtime; a registered tool with no precheck mode stays an allow."""

    def rows(self) -> list[dict]:
        import json  # noqa: PLC0415
        log = self.root / "store" / "decisions.jsonl"
        return [json.loads(r) for r in log.read_text().splitlines()] if log.exists() else []

    def test_an_unregistered_path_refuses_in_one_line(self) -> None:
        with mock.patch.object(R, "REAL_STORE_DIR", self.root / "elsewhere"):
            text = R.consume("tools/gh/no_such_tool.py", ["run"], cwd=self.repo)
        self.assertIsNotNone(text)
        self.assertIn("tools/gh/no_such_tool.py", text)
        self.assertNotIn("\n", text)
        rows = self.rows()
        self.assertEqual([(r["outcome"], r["reason"]) for r in rows], [("refused-backstop", "unregistered")])
        self.assertEqual(rows[0]["tool"], "tools/gh/no_such_tool.py")

    def test_a_newline_in_an_unregistered_path_stays_one_line(self) -> None:
        # harmonic-forge#1827 pass 1: the path is interpolated with repr.
        with mock.patch.object(R, "REAL_STORE_DIR", self.root / "elsewhere"):
            text = R.consume("tools/gh/no\nsuch.py", ["run"], cwd=self.repo)
        self.assertIsNotNone(text)
        self.assertEqual(len(text.splitlines()), 1)
        self.assertIn("'tools/gh/no\\nsuch.py'", text)

    def test_a_registered_tool_without_a_precheck_mode_is_allowed(self) -> None:
        with mock.patch.object(R, "REAL_STORE_DIR", self.root / "elsewhere"):
            self.assertIsNone(R.consume("tools/gh/preclose_check.py", ["--gate"], cwd=self.repo))
        self.assertEqual(self.rows(), [])


class CallerWalk(unittest.TestCase):
    """harmonic-forge#1738 AC2 on a fake /proc: depth, unreadable entries,
    orphaned, and never a value (operator D152)."""

    def fake_proc(self, chain: list[tuple[int, int, str, bytes | None]]) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for pid, ppid, comm, environ in chain:
            d = root / str(pid)
            d.mkdir()
            (d / "comm").write_text(comm + "\n")
            (d / "stat").write_text(f"{pid} ({comm} x) S {ppid} 0 0\n")
            if environ is not None:
                (d / "environ").write_bytes(environ)
        return root

    def walk(self, root: Path, first: int) -> dict:
        with mock.patch.object(R, "PROC", root), mock.patch.object(R.os, "getppid", return_value=first):
            return R._caller()

    def test_a_seven_deep_chain_with_a_live_launcher_is_not_orphaned(self) -> None:
        """Kill check 8 as amended (sticky-wicket PATCH): every link recorded,
        an unreadable environ is null, and a chain whose top is parented by
        init but whose first hop is a live launcher is NOT orphaned. Judging
        the flag per hop (the old behavior) makes this True."""
        chain = [(100 + i, 101 + i if i < 6 else 1, f"p{i}", b"A=1\0") for i in range(7)]
        chain[2] = (102, 103, "p2", None)
        found = self.walk(self.fake_proc(chain), 100)
        self.assertEqual([link["comm"] for link in found["chain"]], [f"p{i}" for i in range(7)])
        self.assertEqual(found["chain"][2]["sid"], None)
        self.assertEqual(found["chain"][0]["sid"], False)
        self.assertIs(found["orphaned"], False)

    def test_a_reaper_parent_is_orphaned(self) -> None:
        """A direct parent of pid 1, or a direct parent that is the user's
        systemd manager (a subreaper), is an orphan or a unit launch."""
        self.assertIs(self.walk(self.fake_proc([]), 1)["orphaned"], True)
        found = self.walk(self.fake_proc([(100, 1, "systemd", b"")]), 100)
        self.assertIs(found["orphaned"], True)

    def test_stored_caller_strings_are_capped(self) -> None:
        """Sticky-wicket PATCH: LANE, cwd and comm are capped when stored, so
        an oversized LANE never makes a row the reader drops."""
        with mock.patch.dict(os.environ, {"LANE": "L" * 70000}):
            found = self.walk(self.fake_proc([(100, 1, "c" * 40, b"")]), 100)
        self.assertEqual(found["lane"], "L" * R.CALLER_STR_MAX)
        self.assertEqual(len(found["chain"][0]["comm"]), R.CALLER_STR_MAX)

    def test_the_walk_is_capped(self) -> None:
        chain = [(100 + i, 101 + i, f"p{i}", b"") for i in range(20)]
        found = self.walk(self.fake_proc(chain), 100)
        self.assertEqual(len(found["chain"]), R.CALLER_DEPTH)
        self.assertIs(found["orphaned"], False)

    def test_the_session_flag_never_carries_the_value(self) -> None:
        """Kill check 9 (D152)."""
        import json  # noqa: PLC0415
        chain = [(100, 1, "claude", b"X=1\0CLAUDE_CODE_SESSION_ID=SECRET-SESSION\0")]
        found = self.walk(self.fake_proc(chain), 100)
        self.assertEqual(found["chain"], [{"comm": "claude", "sid": True}])
        self.assertNotIn("SECRET", json.dumps(found))

    def test_a_missing_proc_never_raises(self) -> None:
        found = self.walk(Path("/nonexistent-proc"), 100)
        self.assertEqual(found["chain"], [{"comm": None, "sid": None}])
        self.assertIsNone(found["orphaned"])


if __name__ == "__main__":
    unittest.main()
