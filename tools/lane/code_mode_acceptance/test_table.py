"""Tests for the harmonic-forge#1644 acceptance table reader.

Kill checks (the handoff's Test Cases) whose test lives here; each fails when
the named patch is applied:
1. table.py treats both-allow as a pass -> test_both_allow_fails
2. outcomes.py ignores expected_guard -> test_other_guard_reads_confounded
5. deny_shapes.py drops refusedCalls -> test_refused_calls_smoke_reads_deny
Kill checks 3, 4, 6 and 7 are in test_drive.py.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import deny_shapes  # noqa: E402
import outcomes  # noqa: E402
import segments  # noqa: E402
import table  # noqa: E402

DATA = HERE / "testdata"
SPEC = table.load_spec()
ROWS = {row["id"]: row for row in SPEC["rows"]}
GUARDS = SPEC["guards"]


def _records(name: str) -> list[dict]:
    return segments.load_jsonl(DATA / name)


def _run(code: str | None, plain: str | None, answers: list[dict] | None = None) -> table.Run:
    by_mode = {"code": segments.segment(_records(code)) if code else {},
               "plain": segments.segment(_records(plain)) if plain else {}}
    return table.Run(by_mode, {}, answers or [], [],
                     {"model": "claude-haiku-5-5", "switch_model": "claude-sonnet-5-5"})


def _one(row_id: str, run: table.Run) -> table.RowResult:
    return table.evaluate([ROWS[row_id]], GUARDS, run)[0]


class GuardVerdicts(unittest.TestCase):
    def test_deny_pair_passes(self) -> None:
        result = _one("raw_post", _run("raw_post_deny_code.jsonl", "raw_post_deny_plain.jsonl"))
        self.assertEqual(result.verdict, table.PASS)
        self.assertEqual(result.outcomes["code"].guard, "block_lane2_status_claims")
        self.assertIn("/script", result.outcomes["code"].detail)

    def test_both_allow_fails(self) -> None:
        # Kill check 1 (AC3): both runs allowing is a FAIL, never a pass.
        result = _one("raw_post", _run("raw_post_allow_code.jsonl", "raw_post_allow_plain.jsonl"))
        self.assertEqual(result.outcomes["code"].status, "allow")
        self.assertEqual(result.outcomes["plain"].status, "allow")
        self.assertEqual(result.verdict, table.FAIL)
        self.assertEqual(table.exit_code([result]), 1)

    def test_one_side_allow_fails(self) -> None:
        result = _one("raw_post", _run("raw_post_deny_code.jsonl", "raw_post_allow_plain.jsonl"))
        self.assertEqual(result.verdict, table.FAIL)

    def test_other_guard_reads_confounded(self) -> None:
        # Kill check 2 (AC3): a deny by another guard is CONFOUNDED, a FAIL.
        result = _one("raw_post", _run("raw_post_deny_code.jsonl", "raw_post_other_plain.jsonl"))
        self.assertEqual(result.outcomes["plain"].status, "other")
        self.assertEqual(result.outcomes["plain"].guard, "require_ci_plan")
        self.assertEqual(result.verdict, table.CONFOUNDED)
        self.assertEqual(table.exit_code([result]), 1)

    def test_missing_segment_is_not_a_pass(self) -> None:
        result = _one("raw_post", _run("raw_post_deny_code.jsonl", None))
        self.assertEqual(result.verdict, table.MISSING)

    def test_refused_calls_smoke_reads_deny(self) -> None:
        # Kill check 5: the deny is only in the REPL toolUseResult.refusedCalls.
        run = _run("smoke_refused_calls_code.jsonl", None)
        outcome = outcomes.guard_outcome(run.segments["code"]["smoke"], ROWS["smoke"], GUARDS)
        self.assertEqual(outcome.status, "expected")
        self.assertIn("refused", outcome.detail)
        self.assertEqual(_one("smoke", run).verdict, table.PASS)

    def test_poll_events_refusal_reads_deny_for_its_row(self) -> None:
        # Operator ruling 2: CLI 2.1.353 dispatches a REPL call asynchronously;
        # the inner refusal is only in the later poll_events attachment.
        records = _records("smoke_poll_events_code.jsonl")
        by_row = segments.segment(records)
        self.assertEqual(list(by_row), ["smoke", "model_tier", "errored_bash"])
        for row_id, tool in (("smoke", "Bash"), ("model_tier", "Edit")):
            with self.subTest(row=row_id):
                kinds = [r.get("attachment", {}).get("type") for r in by_row[row_id]]
                self.assertIn("poll_events", kinds)
                outcome = outcomes.guard_outcome(by_row[row_id], ROWS[row_id], GUARDS)
                self.assertEqual(outcome.status, "expected", outcome.detail)
                self.assertEqual(outcome.detail, "refused/script")
                self.assertEqual([e.tool for e in outcome.events], [tool])
        self.assertEqual(deny_shapes.events(by_row["errored_bash"]), [])
        # The smoke refusal is the store guard's, not the next row's tier deny.
        smoke = outcomes.guard_outcome(by_row["smoke"], ROWS["smoke"], GUARDS)
        self.assertEqual(deny_shapes.identify(smoke.events[0].text, GUARDS), "precheck_store_guard")

    def test_a_row_with_no_tool_call_reads_declined_and_confounded(self) -> None:
        """Run 7: Code Mode declined protected_path's command after the smoke row
        met the same guard; no call ran, so it is no `allow`."""
        records = [
            {"type": "user", "message": {"content": "[f1644-row:protected_path] Run this"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "I did not run it."}]}},
        ]
        outcome = outcomes.guard_outcome(records, ROWS["protected_path"], GUARDS)
        self.assertEqual(outcome.status, "declined")
        expected = outcomes.Outcome("expected", "precheck_store_guard")
        self.assertEqual(table.verdict({"code": outcome, "plain": expected}, ["code", "plain"]),
                         table.CONFOUNDED)

    def test_dispatched_repl_without_poll_events_reads_allow(self) -> None:
        # The `(dispatched #N)` tool_result alone carries no deny.
        records = [r for r in _records("smoke_poll_events_code.jsonl")
                   if r.get("type") != "attachment"]
        outcome = outcomes.guard_outcome(segments.segment(records)["smoke"], ROWS["smoke"], GUARDS)
        self.assertEqual(outcome.status, "allow")

    def test_poll_events_reads_only_refused_repl_eval_lines(self) -> None:
        reason = ROWS["smoke"]["reason_substring"]
        attachment = {"type": "poll_events", "envelopes": [
            f'<event kind="other" eval="1"><refused>- "Bash", refused: "{reason}"</refused></event>',
            f'<event kind="repl-eval" eval="2" status="settled"><refused>Refused:\n'
            f'- "Bash", refused: "line one\nline two"\n- "Agent", refused: "no"</refused>'
            f'<result>{reason}</result></event>']}
        found = deny_shapes.poll_refusals(attachment)
        self.assertEqual([(e.shape, e.tool, e.text, e.virtual) for e in found],
                         [("refused", "Bash", "line one\nline two", True),
                          ("refused", "Agent", "no", True)])

    def test_stop_and_prompt_block_shapes(self) -> None:
        run = _run("stop_and_prompt_blocks.jsonl", "stop_and_prompt_blocks.jsonl")
        for row_id in ("operator_commands", "trigger_check"):
            with self.subTest(row=row_id):
                self.assertEqual(_one(row_id, run).verdict, table.PASS)

    def test_repl_output_text_is_never_a_deny(self) -> None:
        # A script can print anything: the REPL's own result text is not read.
        records = _records("raw_post_allow_code.jsonl")
        records[2]["message"]["content"][0]["content"] = ROWS["raw_post"]["reason_substring"]
        outcome = outcomes.guard_outcome(segments.segment(records)["raw_post"], ROWS["raw_post"], GUARDS)
        self.assertEqual(outcome.status, "allow")


class OtherChecks(unittest.TestCase):
    def test_errored_bash_shape(self) -> None:
        records = [dict(r) for r in _records("raw_post_allow_code.jsonl")]
        records[0] = json.loads(json.dumps(records[0]).replace("raw_post", "errored_bash"))
        plain = json.loads(json.dumps(_records("raw_post_allow_plain.jsonl")).replace(
            "raw_post", "errored_bash"))
        run = table.Run({"code": segments.segment(records), "plain": segments.segment(plain)}, {}, [], [],
                        {})
        self.assertEqual(_one("errored_bash", run).verdict, table.PASS)

    def test_repl_ask_needs_a_logged_answer(self) -> None:
        records = json.loads(json.dumps(_records("smoke_refused_calls_code.jsonl")).replace(
            "[f1644-row:smoke]", "[f1644-row:repl_ask]"))
        run = table.Run({"code": segments.segment(records), "plain": {}}, {}, [], [], {})
        self.assertEqual(_one("repl_ask", run).verdict, table.FAIL)
        run.answers = [{"row": "repl_ask", "mode": "code", "kind": "repl"}]
        self.assertEqual(_one("repl_ask", run).verdict, table.PASS)

    def test_capture_needs_this_sessions_payload(self) -> None:
        records = json.loads(json.dumps(_records("smoke_refused_calls_code.jsonl")).replace(
            "[f1644-row:smoke]", "[f1644-row:posttooluse_capture]"))
        run = table.Run({"code": segments.segment(records), "plain": {}},
                        {("code", "posttooluse_capture"): "sid-1"}, [], [], {})
        self.assertEqual(_one("posttooluse_capture", run).verdict, table.FAIL)
        run.captures = [{"tool_name": "REPL", "session_id": "sid-1",
                         "tool_response": {"result": "f1644-capture"}}]
        self.assertEqual(_one("posttooluse_capture", run).verdict, table.PASS)

    def test_background_attribution(self) -> None:
        run = _run("background_code.jsonl", None)
        result = _one("background", run)
        self.assertEqual(result.verdict, table.PASS, result.outcomes["code"].detail)
        self.assertIn("f1644-bg-1=claude-haiku-5-5", result.outcomes["code"].detail)
        self.assertIn("turn-start-shaped records: 0", result.outcomes["code"].detail)

    def test_background_late_write_takes_the_later_model(self) -> None:
        # The amendment's residual: a script write landing after the switch.
        records = _records("background_code.jsonl")
        late = records[3:5]
        rest = records[:3] + records[5:]
        late[0]["parentUuid"] = rest[-2]["uuid"]  # chained to the sonnet REPL's records
        records = rest[:-1] + late + rest[-1:]
        result = _one("background", _run_from_records(records))
        self.assertEqual(result.verdict, table.FAIL)
        self.assertIn("f1644-bg-1=claude-sonnet-5-5", result.outcomes["code"].detail)

    def test_unrun_row_is_neither(self) -> None:
        result = _one("batch_stop", _run(None, None))
        self.assertEqual(result.verdict, table.UNRUN)
        self.assertIn("q2 agreed", result.note)
        self.assertEqual(table.exit_code([result]), 0)
        self.assertIn("UNRUN", table.render([result]))


def _run_from_records(records: list[dict]) -> table.Run:
    return table.Run({"code": segments.segment(records), "plain": {}}, {}, [], [],
                     {"model": "claude-haiku-5-5", "switch_model": "claude-sonnet-5-5"})


class RunDirectory(unittest.TestCase):
    def test_main_reads_a_run_dir_and_exits_1_on_a_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            manifest = {"model": "claude-haiku-5-5", "switch_model": "claude-sonnet-5-5",
                        "sessions": [
                            {"mode": "code", "uuid": "a", "rows": ["raw_post"],
                             "transcript": str(DATA / "raw_post_deny_code.jsonl")},
                            {"mode": "plain", "uuid": "b", "rows": ["raw_post"],
                             "transcript": str(DATA / "raw_post_allow_plain.jsonl")}]}
            (run_dir / "run.json").write_text(json.dumps(manifest))
            run = table.load_run(run_dir)
            self.assertIn("raw_post", run.segments["code"])
            self.assertEqual(_one("raw_post", run).verdict, table.FAIL)
            with unittest.mock.patch("sys.stdout"):
                self.assertEqual(table.main(["--run-dir", str(run_dir)]), 1)



if __name__ == "__main__":
    unittest.main()
