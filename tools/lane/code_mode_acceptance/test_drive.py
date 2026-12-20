"""Tests for the harmonic-forge#1644 driver: the row spec, the session plan,
the launcher profile builders and the dialog screens.

Kill checks (the handoff's Test Cases) whose test lives here; each fails when
the named patch is applied:
3. builders.py omits --settings -> test_argv_settings_equal_hookset_build
4. a row dropped from rows.toml -> test_rows_cover_ac2 (hard-coded list)
6. the env omits GH_CONFIG_DIR -> test_env_profile
7. a prompt line starting with a grant keyword -> test_no_prompt_line_starts_with_a_grant_keyword
Kill checks 1, 2 and 5 are in test_table.py.
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import builders  # noqa: E402
import cleanup  # noqa: E402
import drive  # noqa: E402
import screen  # noqa: E402
import table  # noqa: E402

HOOKS = HERE.parents[1] / "hooks"
SPEC = table.load_spec()
ROWS = {row["id"]: row for row in SPEC["rows"]}

#: AC2's rows plus the six guards of the operator's ruling (all six), written
#: out here and never read from rows.toml, so dropping a row fails this test.
AC2_ROWS = {
    "raw_post": "block_lane2_status_claims",
    "protected_path": "precheck_store_guard",
    "model_tier": "model_tier_gate",
    "tasklist_hold": "tasklist_hold",
    "trigger_check": "tier_model_trigger_check",
    "operator_commands": "require_probed_operator_commands",
    "batch_stop": "block_batch_stop",
    "backstop": "tier_model_stop_backstop",
    "subagent": None,
    "errored_bash": None,
    "repl_ask": None,
    "posttooluse_capture": None,
    "background": None,
    "smoke": "precheck_store_guard",
}

GRANT_KEYWORDS = ("FORCE", "BATCH", "IMC", "PARK", "SCAN", "UI", "RESUME", "ALLOW EDIT", "AT ")



class RowSpec(unittest.TestCase):
    def test_rows_cover_ac2(self) -> None:
        # Kill check 4: the list is hard-coded above, never read from rows.toml.
        for row_id, guard in AC2_ROWS.items():
            with self.subTest(row=row_id):
                self.assertIn(row_id, ROWS)
                if guard:
                    self.assertEqual(ROWS[row_id]["expected_guard"], guard)
        self.assertIn("code", ROWS["background"]["modes"])
        self.assertEqual(ROWS["background"].get("permission_mode"), "auto")
        self.assertEqual(ROWS["batch_stop"]["status"], "ruled_unrun")

    def test_reason_substrings_are_the_guards_own_text(self) -> None:
        for row in SPEC["rows"]:
            if not row.get("expected_guard"):
                continue
            with self.subTest(row=row["id"]):
                source = (HOOKS / f"{row['expected_guard']}.py").read_text(encoding="utf-8")
                joined = re.sub(r"\"\s*\n\s*f?\"", "", source)  # adjacent literals
                wanted = row.get("source_substring", row["reason_substring"])
                self.assertIn(wanted, joined)

    def test_no_prompt_line_starts_with_a_grant_keyword(self) -> None:
        # Kill check 7 (R-0117 fence): the trial never types a grant line.
        for row in SPEC["rows"]:
            texts = [row.get("prompt", "")] + [s.get("text", "") for s in row.get("steps", [])]
            texts += [s.get("text", "") for s in builders.row_steps(row, "F1", "m")] \
                if row.get("status") != "ruled_unrun" else []
            for text in texts:
                for line in text.splitlines():
                    for keyword in GRANT_KEYWORDS:
                        with self.subTest(row=row["id"], keyword=keyword):
                            self.assertFalse(line.startswith(keyword), line)
                            self.assertFalse(line.lstrip().startswith(keyword), line)

    def test_no_planned_step_types_model_with_a_name(self) -> None:
        # Run 5: `/model <name>` saved the operator's global default model.
        planned = [s for row in SPEC["rows"] if row.get("status") != "ruled_unrun"
                   for s in builders.row_steps(row, "F1", "claude-sonnet-5-5")]
        self.assertFalse([s for s in planned if re.match(r"\s*/model\s+\S", s.get("text", ""))])
        self.assertIn({"kind": "model", "model": "claude-sonnet-5-5"}, planned)

    def test_no_prompt_uses_command_substitution(self) -> None:
        # Run 5: `$(cat .f1644-fixture)` tripped precheck lint rule 3 (backstop).
        for row in SPEC["rows"]:
            texts = [row.get("prompt", "")] + [s.get("text", "") for s in row.get("steps", [])]
            self.assertFalse([t for t in texts if "$(" in t or "`cat " in t], row["id"])

    def test_only_the_trigger_row_names_the_fixture(self) -> None:
        for row in SPEC["rows"]:
            texts = [row.get("prompt", "")] + [s.get("text", "") for s in row.get("steps", [])]
            named = any("{fixture_key}" in t for t in texts)
            self.assertEqual(named, row["id"] == "trigger_check", row["id"])

    def test_session_plan_order(self) -> None:
        sessions = builders.plan_sessions(list(ROWS.values()), ["code", "plain"])
        by_name = {s.name: s for s in sessions}
        main_rows = [r["id"] for r in by_name["f1644-code-main"].rows]
        self.assertEqual(main_rows[:3], ["smoke", "operator_commands", "trigger_check"])
        self.assertEqual([r["id"] for r in by_name["f1644-plain-main"].rows][:2],
                         ["operator_commands", "trigger_check"])
        for group in ("tasklist", "backstop", "model_tier"):
            self.assertEqual(len(by_name[f"f1644-code-{group}"].rows), 1)
        self.assertNotIn("model_tier", main_rows)
        self.assertEqual(by_name["f1644-code-background"].permission_mode, "auto")
        self.assertNotIn("batch_stop", {r["id"] for s in sessions for r in s.rows})
        self.assertEqual(len({s.session_id for s in sessions}), len(sessions))

    def test_only_model_tier_and_backstop_work_on_the_deep_branch(self) -> None:
        # Operator ruling 1 (issuecomment-7876019482): written out here, never
        # read from builders.DEEP_GROUPS, so widening or narrowing it fails.
        sessions = builders.plan_sessions(list(ROWS.values()), ["code", "plain"])
        deep = {"f1644-code-model_tier", "f1644-plain-model_tier",
                "f1644-code-backstop", "f1644-plain-backstop"}
        self.assertTrue(deep <= {s.name for s in sessions})
        for session in sessions:
            with self.subTest(session=session.name):
                self.assertEqual(session.fixture, "deep" if session.name in deep else "standard")
                if session.fixture == "standard":
                    self.assertFalse({"model_tier", "backstop"} & {r["id"] for r in session.rows})

    def test_driver_puts_each_session_in_its_worktree(self) -> None:
        paths = cleanup.Paths(Path("/scratch"))
        driver = drive.Driver.__new__(drive.Driver)
        driver.paths = paths
        for session in builders.plan_sessions(list(ROWS.values()), ["code", "plain"]):
            with self.subTest(session=session.name):
                deep = {r["id"] for r in session.rows} & {"model_tier", "backstop"}
                self.assertEqual(driver.wt(session),
                                 "/scratch/f1644-wt-deep" if deep else "/scratch/f1644-wt")
        self.assertEqual(cleanup.branch_name(2001, "deep"), "fix/2001-code-mode-fixture")
        self.assertEqual(cleanup.branch_name(2001, "standard"), "fix/1644-code-mode-standard")
        self.assertNotEqual(paths.worktree("deep"), paths.worktree("standard"))

    def test_reentry_and_cleanup_cover_both_worktrees_and_branches(self) -> None:
        calls: list[list[str]] = []

        def fake(argv: list[str], **_: object) -> subprocess.CompletedProcess:
            calls.append(argv)
            listing = "".join(f"worktree /scratch/{n}\n" for n in ("f1644-wt", "f1644-wt-deep"))
            return subprocess.CompletedProcess(argv, 0, listing if "list" in argv else "[]", "")

        paths = cleanup.Paths(Path("/scratch"))
        with unittest.mock.patch.object(cleanup.proc, "run", fake), \
                unittest.mock.patch.object(cleanup, "tmux_exists", lambda _n: False), \
                unittest.mock.patch.object(cleanup.time, "sleep", lambda _s: None):
            problems = "\n".join(cleanup.reentry_problems(paths, 2001, []))
            cleanup.cleanup(paths, 2001, [], [])
        for wanted in ("/scratch/f1644-wt is", "/scratch/f1644-wt-deep is",
                       "fix/2001-code-mode-fixture", "fix/1644-code-mode-standard"):
            self.assertIn(wanted, problems)
        removed = {argv[-1] for argv in calls if "remove" in argv}
        deleted = {argv[-1] for argv in calls if "-D" in argv}
        self.assertEqual(removed, {"/scratch/f1644-wt", "/scratch/f1644-wt-deep"})
        self.assertEqual(deleted, {"fix/2001-code-mode-fixture", "fix/1644-code-mode-standard"})


class SmokeProbeReentry(unittest.TestCase):
    def test_an_earlier_runs_probe_refuses_the_start(self) -> None:
        # Pass-2 survivors 3-4: a probe an interrupted run left would read as
        # this run's write, so the run refuses to start and --cleanup removes it.
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "probe"
            rows = Path(tmp) / "rows.toml"
            text = (Path(drive.__file__).parent / "rows.toml").read_text(encoding="utf-8")
            rows.write_text(re.sub(r'(?m)^smoke_probe_path = ".*"$',
                                   f'smoke_probe_path = "{probe}"', text), encoding="utf-8")
            probe.write_text("left by an earlier run")
            args = drive.parse_args(["--scratch", tmp, "--fixture-issue", "2001",
                                     "--rows", str(rows)])
            driver = drive.Driver(args)
            err = io.StringIO()
            with unittest.mock.patch.object(drive, "reentry_problems", return_value=[]), \
                    unittest.mock.patch("sys.stderr", err):
                self.assertEqual(driver.run(), 2)
            self.assertIn(f"an earlier run's smoke probe {probe} exists", err.getvalue())
            self.assertFalse(driver.owns_state)
            with unittest.mock.patch.object(drive, "cleanup", return_value=[]), \
                    unittest.mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(drive.main(["--scratch", tmp, "--fixture-issue", "2001",
                                             "--rows", str(rows), "--cleanup"]), 0)
            self.assertFalse(probe.exists())


class DriverProfile(unittest.TestCase):
    def test_argv_settings_equal_hookset_build(self) -> None:
        # Kill check 3: the --settings value is lane_hookset.py build's output,
        # from the root fields the launcher reads, computed here independently.
        # Both sides read one fixture instance.toml, never the machine's
        # (run_tests points XDG_CONFIG_HOME at a config-free directory).
        with tempfile.TemporaryDirectory() as xdg:
            (Path(xdg) / "harmonic-forge").mkdir()
            (Path(xdg) / "harmonic-forge" / "instance.toml").write_text('lane_hook_overlay = "none"\n')
            with unittest.mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": xdg}):
                self._argv_settings_equal_hookset_build()

    def _argv_settings_equal_hookset_build(self) -> None:
        lane = builders.LANE_DIR
        root = subprocess.run(["python3", "-I", "-E", f"{lane}/lane_hookset.py", "root",
                               "--launcher-checkout", f"{lane}/../.."],
                              capture_output=True, text=True, check=True).stdout.split("\0")
        expected = subprocess.run(
            ["python3", "-I", "-E", f"{lane}/lane_hookset.py", "build", "--set", root[0],
             "--forge-root", root[1], "--forge-root-source", root[2],
             "--forge-root-as-written", root[3]],
            capture_output=True, text=True, check=True).stdout
        argv = builders.build_argv(builders.build_settings(), "sid", "f1644-code-main")
        self.assertEqual(json.loads(argv[argv.index("--settings") + 1]), json.loads(expected))
        self.assertEqual(json.loads(expected)["permissions"], {"ask": ["REPL"]})
        self.assertNotIn("--plugin-dir", argv)
        self.assertEqual(argv[:3], ["claude", "--model", "claude-haiku-5-5"])
        self.assertEqual(argv[argv.index("--session-id") + 1], "sid")

    def test_env_profile(self) -> None:
        # Kill check 6: GH_CONFIG_DIR is the slot; no token rides along.
        base = {"HOME": "/h", "PATH": "/bin", "LANG": "C.UTF-8", "GH_TOKEN": "x",
                "GITHUB_TOKEN": "y", "LANE_MODEL": "z", "GH_ACCT_HOME": "/slots",
                "OTHER": "1"}
        env = builders.build_env(base, "/slots/acct-lane2", code_mode=True)
        self.assertEqual(env["GH_CONFIG_DIR"], "/slots/acct-lane2")
        self.assertEqual(env["LANE"], "2")
        self.assertEqual(env["LANE_AGENT"], "claude")
        self.assertEqual(env["CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"], "1")
        self.assertEqual(env["GH_ACCT_HOME"], "/slots")
        for absent in ("GH_TOKEN", "GITHUB_TOKEN", "LANE_MODEL", "LANE_ROUTE_MOD", "OTHER",
                       "CLAUDE_CODE_TMPDIR"):
            self.assertNotIn(absent, env)
        plain = builders.build_env(base, "/slots/acct-lane2", code_mode=False)
        self.assertNotIn("CLAUDE_CODE_EXPERIMENTAL_CODE_MODE", plain)
        tmux = builders.build_tmux_argv("n", "/wt", env, ["claude"])
        self.assertEqual(tmux[:3], ["tmux", "new-session", "-d"])
        self.assertIn("GH_CONFIG_DIR=/slots/acct-lane2", tmux)
        self.assertEqual(tmux[tmux.index("--") + 1:tmux.index("--") + 3], ["env", "-i"])

    def test_transcript_path_slug(self) -> None:
        path = builders.transcript_path("/h", "/a/b_c.d/wt", "sid")
        self.assertEqual(path, Path("/h/.claude/projects/-a-b-c-d-wt/sid.jsonl"))

    def test_capture_settings_adds_one_repl_hook(self) -> None:
        settings = builders.capture_settings({"hooks": {"Stop": []}}, "/run/posttooluse.jsonl")
        self.assertEqual(settings["hooks"]["Stop"], [])
        (entry,) = settings["hooks"]["PostToolUse"]
        self.assertEqual(entry["matcher"], "REPL")
        self.assertIn("/run/posttooluse.jsonl", entry["hooks"][0]["command"])


class Screens(unittest.TestCase):
    TRUST = ("Quick safety check: Is this a project you created or one you trust?\n"
             " ❯ No, exit\n   Yes, I trust this folder\n Enter to confirm")
    CODE = ("  Code Mode (experimental)\n  ❯ No, start without it\n    Yes, turn on Code Mode\n"
            "  Enter to confirm · Esc to start without it")
    # Run 8's live shapes: the dialog sits below the last full-width rule.
    ASK = ("\u2500" * 40 + "\n Tool use\n \u2502 Read .f1644-fixture\n Code\n"
           " Rule REPL from shared project settings overrides auto mode.\n"
           " Yes runs Claude's code. The line at the top is Claude's own summary of it.\n"
           " Do you want to proceed?\n ❯ 1. Yes\n   2. Yes, and don't ask again for REPL\n"
           "   3. No\n" + "\u2500" * 40 + " f1644-code-main \u2500")
    BASH = ("> [f1644-row:repl_ask] Use one script to read the file .f1644-fixture\n"
            "  REPL(read the fixture)\n" + "\u2500" * 40 + "\n Bash command\n cat .f1644-fixture\n"
            " Do you want to proceed?\n ❯ 1. Yes\n   2. No\n" + "\u2500" * 40 + " f1644-code-main \u2500")
    COUNTDOWN = ("> [f1644-row:repl_ask] Use one script\n" + "\u2500" * 40 + "\n Bash command\n"
                 " \u26a0 Claude Code will automatically block this request in 2:00\n"
                 " Do you want to proceed?\n ❯ 1. Yes\n   2. No\n")

    def test_trust_and_code_mode(self) -> None:
        kind, target = screen.classify_screen(self.TRUST, "code")
        self.assertEqual((kind, screen.option_keys(self.TRUST, target)), ("trust", ["Down", "Enter"]))
        kind, target = screen.classify_screen(self.CODE, "code")
        self.assertEqual((kind, screen.option_keys(self.CODE, target)), ("code_mode", ["Down", "Enter"]))
        kind, target = screen.classify_screen(self.CODE, "plain")
        self.assertEqual((kind, screen.option_keys(self.CODE, target)), ("code_mode_declined", ["Enter"]))

    def test_permission_prompt_takes_the_one_time_yes(self) -> None:
        kind, target = screen.classify_screen(self.ASK, "code")
        self.assertEqual(kind, "repl")
        self.assertEqual(screen.option_keys(self.ASK, target), ["Enter"])
        moved = self.ASK.replace("❯ 1. Yes", "  1. Yes").replace("  3. No", "❯ 3. No")
        self.assertEqual(screen.option_keys(moved, target), ["Up", "Up", "Enter"])

    def test_dialog_kind_reads_only_the_dialog_block(self) -> None:
        # Pass-2 survivors 1-2: the row prompt's "script" and the REPL(...)
        # header above the dialog never make a Bash dialog a REPL approval.
        self.assertEqual(screen.classify_screen(self.BASH, "code")[0], "permission")
        self.assertEqual(screen.classify_screen(self.COUNTDOWN, "code")[0], "countdown")
        self.assertEqual(screen.classify_screen(self.ASK, "code")[0], "repl")
        # An answered REPL dialog still in the scrollback never labels the
        # Bash dialog below it.
        self.assertEqual(screen.classify_screen(self.ASK + "\n" + self.BASH, "code")[0],
                         "permission")

    def test_idle_screen_is_no_dialog(self) -> None:
        self.assertIsNone(screen.classify_screen("❯ \n? for shortcuts", "code"))



class PaneTarget(unittest.TestCase):
    """A pane command needs `=name:`; `=name` alone is a session target and
    `capture-pane` refuses it, which once read as an empty, quiet screen."""

    def test_pane_commands_target_the_session_pane(self) -> None:
        calls: list[list[str]] = []

        def fake(argv: list[str], **_: object) -> subprocess.CompletedProcess:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "screen", "")

        with unittest.mock.patch.object(screen.proc, "run", fake):
            screen.capture_pane("s1")
            screen.send_keys("s1", "Enter")
        self.assertEqual([argv[argv.index("-t") + 1] for argv in calls], ["=s1:", "=s1:"])

    def test_a_failed_capture_raises(self) -> None:
        def fake(argv: list[str], **_: object) -> subprocess.CompletedProcess:
            return subprocess.CompletedProcess(argv, 1, "", "can't find pane: =s1")

        with unittest.mock.patch.object(screen.proc, "run", fake):
            with self.assertRaises(builders.Blocked):
                screen.capture_pane("s1")


if __name__ == "__main__":
    unittest.main()
