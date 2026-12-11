"""harmonic-forge#1448 AC3/AC4/AC5: the counts-only reader and its new cases.
Synthetic store only."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
FORGE = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(FORGE / "tools" / "hooks"))
import decision_row  # noqa: E402
import gate_receipt  # noqa: E402
import gate_report  # noqa: E402
import precheck_store_guard  # noqa: E402

L1 = "tools/gh/l1_post.py"


def _first_mode(path: str) -> dict:
    return gate_receipt.precheck_tool(path)["modes"][0]


class Report(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "store"
        env = mock.patch.dict(os.environ, {"PRECHECK_GATE_DIR": str(self.store)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PREFLIGHT_RECEIPT_DIR", None)
        self.log = self.store / "decisions.jsonl"
        mode = _first_mode(L1)
        self.mode, self.klass = mode["name"], mode["class"]
        self.now = time.time()

    def add(self, outcome, *, tool=L1, mode=None, klass=None, sid="s1", tuid="t1", ts=None, **kw) -> None:
        decision_row.append(self.log, decision_row.row(
            outcome, tool=tool, mode=self.mode if mode is None else mode,
            klass=self.klass if klass is None else klass, fp="SENTINELFP0123456789", sid=sid, tuid=tuid,
            now=self.now if ts is None else ts, **kw))

    def run_report(self, *argv) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(gate_report.main(list(argv)), 0)
        return out.getvalue()

    def seed(self) -> None:
        """A first, marked run, so later pairs are judged against history."""
        self.add("allowed-receipt", sid="seed", tuid="seed", ts=self.now - 100)
        self.run_report("--new-cases", "--mark-seen")

    def test_counts_only_output(self) -> None:
        self.add("allowed-receipt", sid="SENTINELSESSION", tuid="SENTINELTUID")
        self.add("ran-ok", sid="SENTINELSESSION", tuid="SENTINELTUID", exit=0)
        text = self.run_report()
        self.assertIn(f"{L1}\t{self.mode}\t{self.klass}\tallowed-receipt\t1", text)
        self.assertIn("total\t2", text)
        for sentinel in ("SENTINEL", "SENTINELFP"[:8], decision_row.digest("SENTINELTUID"),
                         decision_row.digest("SENTINELSESSION"), str(self.now)[:8]):
            self.assertNotIn(sentinel, text)

    def test_provenance_rows_print_unmasked(self) -> None:
        """harmonic-forge#1293 kill check 17: the provenance step's outcomes, its
        shadow `would-refuse` included, are known to the report, never masked."""
        post = "tools/gh/post_comment.py"
        outcomes = ("refused-provenance", "allowed-provenance", "allowed-provenance-override", "would-refuse")
        for outcome in outcomes:
            self.add(outcome, tool=post, mode="post", klass="external-publish", reason="unmatched")
        text = self.run_report()
        for outcome in outcomes:
            self.assertIn(f"{post}\tpost\texternal-publish\t{outcome}\t1", text)

    def test_unregistered_names_masked(self) -> None:
        self.add("ran-ok", tool="evil\ttool; rm -rf", mode="$(x)", klass="bad\nline")
        decision_row.append(self.log, {**decision_row.row("weird\toutcome", now=self.now)})
        text = self.run_report()
        self.assertNotIn("rm -rf", text)
        self.assertNotIn("$(x)", text)
        self.assertNotIn("weird", text)
        self.assertIn("<unregistered>\t<unregistered>\t<unregistered>\tran-ok\t1", text)

    def test_window(self) -> None:
        self.add("ran-ok", ts=self.now - 3 * 3600)
        self.assertIn("total\t0", self.run_report("--since", "1h"))
        self.assertIn("total\t1", self.run_report("--since", "7d"))

    def test_flag_ran_failed_after_allowed_receipt(self) -> None:
        self.seed()
        self.add("allowed-receipt", sid="a", tuid="x")
        self.add("ran-failed", sid="a", tuid="x", exit=1)
        self.add("allowed-override", sid="b", tuid="y")
        self.add("ran-failed", sid="b", tuid="y", exit=1)
        lines = self.run_report("--new-cases").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("outcome=ran-failed", lines[0])

    def test_flag_ran_failed_with_several_gate_rows(self) -> None:
        """One command, two gate rows under one tuid: allowed-receipt then precheck."""
        self.seed()
        self.add("allowed-receipt", sid="a", tuid="x")
        self.add("precheck", sid="a", tuid="x", mode="precheck-form", klass="")
        self.add("ran-failed", sid="a", tuid="x", exit=1)
        lines = [l for l in self.run_report("--new-cases").splitlines() if "outcome=ran-failed" in l]
        self.assertEqual(len(lines), 1)
        self.assertIn(f"tool={L1} mode={self.mode} outcome=ran-failed", lines[0])

    def test_corrupt_seen_does_not_seed(self) -> None:
        self.add("allowed-receipt")
        self.store.mkdir(parents=True, exist_ok=True)
        gate_report.seen_path().write_text("{not json")
        text = self.run_report("--new-cases")
        self.assertIn("seen-state unreadable", text)
        self.assertIn(f"tool={L1} mode={self.mode}", text)

    def test_wrong_typed_seen_field_does_not_crash(self) -> None:
        """Sticky-wicket C: a parseable seen-file with a wrong-typed field is
        unreadable, never a crash and never a seed."""
        self.add("allowed-receipt")
        self.store.mkdir(parents=True, exist_ok=True)
        for body in ('{"pairs": null}', '{"cases": 5}'):
            gate_report.seen_path().write_text(body)
            with self.assertRaises(gate_report.SeenUnreadable):
                gate_report.read_seen()
            text = self.run_report("--new-cases")
            self.assertIn("seen-state unreadable", text)
            self.assertIn(f"tool={L1} mode={self.mode}", text)
        with mock.patch.object(gate_report, "read_seen", side_effect=RuntimeError("boom")):
            text = self.run_report("--new-cases")
        self.assertIn("seen-state unreadable", text)

    def test_wrong_typed_log_row_is_skipped(self) -> None:
        """Audit: a log row with an unhashable join key never crashes the tick."""
        self.add("allowed-receipt")
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": self.now, "outcome": "ran-failed", "session": ["x"], "tuid": {}}) + "\n")
        self.assertIn("total\t1", self.run_report())

    def test_non_object_seen_does_not_seed(self) -> None:
        self.add("allowed-receipt")
        self.store.mkdir(parents=True, exist_ok=True)
        gate_report.seen_path().write_text("[1, 2]")
        text = self.run_report("--new-cases")
        self.assertIn("seen-state unreadable", text)
        self.assertIn(f"tool={L1} mode={self.mode}", text)

    def test_unreadable_seen_does_not_seed(self) -> None:
        """Present but unreadable (here a directory: an OSError that is not
        FileNotFoundError) is never a first run."""
        self.add("allowed-receipt")
        gate_report.seen_path().mkdir(parents=True)
        text = self.run_report("--new-cases")
        self.assertIn("seen-state unreadable", text)
        self.assertIn(f"tool={L1} mode={self.mode}", text)

    def test_missing_seen_seeds_silently(self) -> None:
        self.add("allowed-receipt")
        self.assertEqual(self.run_report("--new-cases"), "")

    def test_unwritable_seen_is_visible(self) -> None:
        self.add("allowed-receipt")
        with mock.patch.object(gate_report, "write_seen", side_effect=PermissionError(13, "Permission denied")):
            text = self.run_report("--new-cases", "--mark-seen")
        self.assertIn("seen-state not written", text)

    def test_flag_backstop(self) -> None:
        self.seed()
        self.add("refused-backstop", tuid=None, reason="no-receipt")
        self.assertIn("outcome=refused-backstop", self.run_report("--new-cases"))

    def test_flag_error(self) -> None:
        self.seed()
        self.add("error", tool=None, mode="", klass="", reason="fault")
        self.assertIn("outcome=error", self.run_report("--new-cases"))

    def test_flag_new_pair(self) -> None:
        self.seed()
        other = "tools/gh/kill_check.py"
        mode = _first_mode(other)
        self.add("allowed-receipt", tool=other, mode=mode["name"], klass=mode["class"])
        text = self.run_report("--new-cases")
        self.assertIn(f"tool={other} mode={mode['name']}", text)

    def test_gap_since_last_run_reports_old_cases(self) -> None:
        """Pass 2: a tick after a gap longer than --since still reports the new
        pair and the cases since the last marked run, and only then marks them."""
        self.seed()
        seen = json.loads(gate_report.seen_path().read_text())
        seen["last_run"] = self.now - 9 * 86400
        gate_report.seen_path().write_text(json.dumps(seen))
        other = "tools/gh/kill_check.py"
        mode = _first_mode(other)
        self.add("allowed-receipt", tool=other, mode=mode["name"], klass=mode["class"],
                 sid="old", tuid="old", ts=self.now - 8 * 86400)
        self.add("error", sid="olderr", tuid="olderr", ts=self.now - 8 * 86400)
        text = self.run_report("--new-cases", "--mark-seen")
        self.assertIn(f"tool={other} mode={mode['name']}", text)
        self.assertIn("outcome=error", text)
        self.assertEqual(self.run_report("--new-cases", "--mark-seen"), "")

    def test_bad_log_lines_skipped(self) -> None:
        self.log.parent.mkdir(parents=True, exist_ok=True)
        with self.log.open("a") as fh:
            fh.write("[" * 10000 + "]" * 10000 + "\n")
            fh.write(json.dumps({"ts": self.now, "outcome": "error", "pad": "x" * (gate_report.LINE_MAX_BYTES + 5)}) + "\n")
        self.add("allowed-receipt")
        self.assertEqual(len(gate_report.rows()), 1)
        self.assertIn("total\t1", self.run_report())

    def test_first_run_seeds_pairs(self) -> None:
        self.add("allowed-receipt")
        self.assertEqual(self.run_report("--new-cases", "--mark-seen"), "")
        seen = json.loads((self.store / "report-seen.json").read_text())
        self.assertIn(f"{L1}|{self.mode}", seen["pairs"])

    # harmonic-forge#1738 AC3 ---------------------------------------------------
    CALLER = {"chain": [{"comm": "python3", "sid": False}, {"comm": "bash", "sid": False}],
              "orphaned": True, "lane": None, "cwd": "harmonic-forge"}

    def sessionless(self, fp: str, caller=None, ts=None) -> None:
        decision_row.append(self.log, decision_row.row(
            "refused-backstop", tool=L1, mode=self.mode, klass=self.klass, fp=fp, sid="no-session",
            reason="no-session", now=self.now if ts is None else ts,
            caller=self.CALLER if caller is None else caller))

    def test_one_sessionless_caller_is_one_case(self) -> None:
        """Kill check 5: two fingerprints from one caller print once, naming it."""
        self.seed()
        self.sessionless("a98843d7e6ef0000")
        self.sessionless("ef7418d1050e0000", ts=self.now + 60)
        lines = self.run_report("--new-cases", "--mark-seen").splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("reason=no-session caller=python3:no>bash:no orphaned=true lane=- "
                      "cwd=harmonic-forge", lines[0])
        self.sessionless("1111111111110000", ts=self.now + 120)
        self.assertEqual(self.run_report("--new-cases", "--mark-seen"), "")

    def test_another_sessionless_caller_is_another_case(self) -> None:
        self.seed()
        self.sessionless("a98843d7e6ef0000")
        self.sessionless("ef7418d1050e0000", caller={**self.CALLER, "lane": "2"})
        self.assertEqual(len(self.run_report("--new-cases").splitlines()), 2)

    def test_callers_that_print_differently_are_different_cases(self) -> None:
        """Sticky-wicket PATCH (AC3): the key is the printed caller, so a
        caller differing only in a sid flag, cwd or orphaned is its own case
        and is never hidden by another being marked seen."""
        variants = [
            {**self.CALLER, "chain": [{"comm": "python3", "sid": False}, {"comm": "bash", "sid": True}]},
            {**self.CALLER, "cwd": "hrse"},
            {**self.CALLER, "orphaned": False},
        ]
        for variant in variants:
            self.store_reset()
            self.seed()
            self.sessionless("a98843d7e6ef0000")
            self.run_report("--new-cases", "--mark-seen")
            self.sessionless("b98843d7e6ef0000", caller=variant, ts=self.now + 60)
            self.assertEqual(len(self.run_report("--new-cases").splitlines()), 1, variant)

    def store_reset(self) -> None:
        import shutil  # noqa: PLC0415
        shutil.rmtree(self.store, ignore_errors=True)

    def test_a_malformed_caller_is_absent_and_never_crashes(self) -> None:
        """Kill check 6."""
        self.seed()
        for bad in ("x", {"chain": "x", "orphaned": None, "lane": None, "cwd": None},
                    {**self.CALLER, "argv": ["secret"]},
                    {**self.CALLER, "chain": [{"comm": 5, "sid": False}]}):
            self.sessionless("a98843d7e6ef0000", caller=bad, ts=self.now + len(str(bad)))
        found = [r for r in gate_report.rows() if r.get("reason") == "no-session"]
        self.assertEqual(len(found), 4)
        self.assertTrue(all("caller" not in r for r in found))
        self.assertIn("caller=unknown", self.run_report("--new-cases"))

    def test_printed_caller_strings_are_sanitized_and_capped(self) -> None:
        """Kill check 7."""
        self.seed()
        comm = "evil/name;" + "x" * 40
        self.sessionless("a98843d7e6ef0000", caller={**self.CALLER, "chain": [
            {"comm": comm, "sid": None}], "cwd": "a b/c"})
        line = self.run_report("--new-cases")
        cleaned = ("evilname" + "x" * 40)[:32]
        self.assertIn(f"caller={cleaned}:unknown ", line)
        self.assertNotIn("evil/", line)
        self.assertIn("cwd=abc", line)

    def test_mark_seen_prints_once(self) -> None:
        self.seed()
        self.add("refused-backstop", tuid=None, reason="no-receipt")
        self.assertNotEqual(self.run_report("--new-cases", "--mark-seen"), "")
        self.assertEqual(self.run_report("--new-cases", "--mark-seen"), "")

    def test_capture_line_shape(self) -> None:
        self.seed()
        self.add("refused-backstop", tuid=None, reason="no-receipt")
        line = self.run_report("--new-cases").strip()
        self.assertIn("capture_failure.py", line)
        self.assertNotIn("gate_receipt", line)
        self.assertNotIn("SENTINEL", line)
        command = line.split("-> ", 1)[1]
        self.assertIsNone(precheck_store_guard.guard({"tool_name": "Bash", "tool_input": {"command": command}}))

    def test_capture_line_is_accepted_by_capture_failure(self) -> None:
        """harmonic-forge#1461 AC4: the printed command, run as printed, is accepted."""
        import shlex  # noqa: PLC0415
        import subprocess  # noqa: PLC0415
        self.seed()
        self.add("refused-backstop", tuid=None, reason="no-receipt")
        line = self.run_report("--new-cases").strip().splitlines()[0]
        argv = shlex.split(line.split("-> ", 1)[1])
        # The printed path is the deployed checkout (~/harmonic-forge); a CI
        # runner has none, so run the same file from this checkout.
        repo = Path(__file__).resolve().parents[2]
        argv[1] = str(repo / os.path.expanduser(argv[1]).split("harmonic-forge/", 1)[1])
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "protocol-failures.jsonl"
            # A live belt tick resolves its session and turn from Claude Code;
            # the test runner clears the session (harmonic-forge#1076), so pass
            # both as a non-Claude caller does.
            result = subprocess.run([*argv, "--path", str(log), "--session", "test-session-1461",
                                     "--turn", "test-turn-1"], capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(log.exists())

    def test_capture_tool_and_class_mapping(self) -> None:
        self.assertEqual(gate_report._capture_tool("tools/gh/l1_post.py"), "l1_post")
        self.assertEqual(gate_report._capture_tool("tools/gh/not_listed_xyz.py"), "bash-string")
        self.assertEqual(gate_report._capture_class("external-publish"), "other:external-publish")
        self.assertEqual(gate_report._capture_class(""), "other:precheck")

    def test_guard_allows_report_command(self) -> None:
        sys.path.insert(0, str(FORGE / "tools" / "lane"))
        import belt_plan  # noqa: PLC0415
        self.assertIsNone(precheck_store_guard.guard(
            {"tool_name": "Bash", "tool_input": {"command": belt_plan.TICK_COMMAND}}))

    def test_report_state_outside_forge(self) -> None:
        self.add("allowed-receipt")
        self.run_report("--new-cases", "--mark-seen")
        for path in (gate_report.seen_path(), self.log):
            self.assertTrue(path.exists())
            self.assertFalse(str(path.resolve()).startswith(str(FORGE)))
        with mock.patch.dict(os.environ, {"PRECHECK_GATE_DIR": "", "PREFLIGHT_RECEIPT_DIR": ""}):
            self.assertFalse(str(gate_report.seen_path()).startswith(str(FORGE)))


if __name__ == "__main__":
    unittest.main()
