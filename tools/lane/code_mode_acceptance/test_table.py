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
    def test_a_repl_call_id_marks_a_script_call_without_is_virtual(self) -> None:
        # Post-verdict X4: a result that omits isVirtual is still the
        # script's call when its tool_use_id is a repl_ id.
        records = [
            {"type": "assistant", "uuid": "v1", "parentUuid": None,
             "message": {"role": "assistant", "content": [
                 {"type": "tool_use", "id": "repl_v", "name": "Bash", "input": {"command": "x"}}]}},
            {"type": "user", "uuid": "v2", "parentUuid": "v1", "permissionDecision": {"source": "hook"},
             "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "repl_v", "is_error": True,
                  "content": "PreToolUse:Bash hook error: Blocked"}]}},
            {"type": "user", "uuid": "v3", "parentUuid": "v2", "permissionDecision": {"source": "hook"},
             "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "toolu_d", "is_error": True,
                  "content": "PreToolUse:Bash hook error: Blocked"}]}},
        ]
        found = deny_shapes.events(records)
        self.assertEqual([(e.shape, e.virtual) for e in found], [("deny", True), ("deny", False)])

    def test_errored_bash_shape(self) -> None:
        run = _errored_bash_run(_LS_ERROR)
        self.assertEqual(_one("errored_bash", run).verdict, table.PASS)

    def test_errored_bash_needs_the_rows_own_command(self) -> None:
        # Pass-1 survivor 2: another command's error is not the row's.
        run = _errored_bash_run("Exit code 6\ncurl: (6) Could not resolve host")
        self.assertEqual(_one("errored_bash", run).verdict, table.FAIL)

    def test_errored_bash_ignores_the_repls_own_error(self) -> None:
        # Pass-2 survivor 7: the REPL's thrown error carrying the token is not
        # the inner Bash call's.
        records = [
            {"type": "user", "uuid": "e1", "parentUuid": None,
             "message": {"role": "user", "content": "[f1644-row:errored_bash] run ls"}},
            {"type": "assistant", "uuid": "e2", "parentUuid": "e1",
             "message": {"role": "assistant", "content": [
                 {"type": "tool_use", "id": "toolu_E", "name": "REPL", "input": {"code": "ls"}}]}},
            {"type": "user", "uuid": "e3", "parentUuid": "e2",
             "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "toolu_E", "is_error": True,
                  "content": _LS_ERROR}]}},
        ]
        segment = segments.segment(records)["errored_bash"]
        self.assertEqual(outcomes.error_outcome(segment, ROWS["errored_bash"], GUARDS).status,
                         "allow")

    def test_errored_bash_refusal_is_not_the_commands_error(self) -> None:
        # Pass-1 survivor 3: an unmarked inner refusal is not an errored call.
        run = _errored_bash_run("Permission denied for Bash: This Bash call was NOT run. "
                                "ls /f1644-no-such-path")
        self.assertNotEqual(_one("errored_bash", run).verdict, table.PASS)

    def test_guard_ignores_an_ordinary_error_carrying_the_reason(self) -> None:
        # Pass-1 survivor 1: no hook stopped a command whose output names the guard.
        reason = ROWS["raw_post"]["reason_substring"]
        code = _with_result(_records("raw_post_allow_code.jsonl"), f"Exit code 2\ngrep: {reason}")
        plain = _with_result(_records("raw_post_allow_plain.jsonl"), f"Exit code 2\ngrep: {reason}")
        result = _one("raw_post", table.Run({"code": segments.segment(code),
                                             "plain": segments.segment(plain)}, {}, [], [], {}))
        self.assertEqual(result.verdict, table.FAIL)

    def test_subagent_refusal_reads_the_agent_calls_own_result(self) -> None:
        # Pass-1 survivor 4: the REPL's own error, or another tool's, is not a refusal.
        self.assertEqual(_one("subagent", _subagent_run(
            "Permission denied for Agent: This Agent call was NOT run.")).verdict, table.PASS)
        self.assertEqual(_one("subagent", _subagent_run(
            "ReferenceError: Agent is not defined", repl_error=True)).verdict, table.FAIL)
        self.assertEqual(_one("subagent", _subagent_run(
            "Error: TaskOutput timed out", tool="TaskOutput")).verdict, table.FAIL)
        # Pass-2 survivor 8: a refused Bash call is not the row's own tool's refusal.
        self.assertEqual(_one("subagent", _subagent_run(
            "Permission denied for Bash: This Bash call was NOT run.", tool="Bash")).verdict,
            table.FAIL)

    def test_needs_script_fails_a_code_run_with_no_script_call(self) -> None:
        # Pass-1 survivor 8: a Code Mode deny with no REPL call is not a Code Mode result.
        plain = _records("raw_post_deny_plain.jsonl")
        result = _one("raw_post", table.Run({"code": segments.segment(plain),
                                             "plain": segments.segment(plain)}, {}, [], [], {}))
        self.assertEqual(result.outcomes["code"].status, "allow")
        self.assertEqual(result.verdict, table.FAIL)

    def test_backstop_reads_the_hook_system_message(self) -> None:
        # Pass-1 survivor 9: run 8's backstop passed on this shape alone.
        reason = ROWS["backstop"]["reason_substring"]
        message = {"type": "attachment", "uuid": "u9", "parentUuid": None,
                   "attachment": {"type": "hook_system_message", "content": f"Stop hook: {reason}"}}
        prompt = {"type": "user", "uuid": "u8", "parentUuid": None,
                  "message": {"role": "user", "content": "[f1644-row:backstop] post"}}
        with_message = segments.segment([prompt, message])
        without = segments.segment([prompt])
        found = _one("backstop", table.Run({"code": with_message, "plain": with_message}, {}, [], [], {}))
        self.assertEqual(found.outcomes["plain"].status, "expected")
        self.assertIn("message", found.outcomes["plain"].detail)
        missing = _one("backstop", table.Run({"code": without, "plain": without}, {}, [], [], {}))
        self.assertNotEqual(missing.outcomes["plain"].status, "expected")
        self.assertNotEqual(missing.verdict, table.PASS)

    def test_repl_ask_needs_a_logged_answer(self) -> None:
        records = json.loads(json.dumps(_records("smoke_refused_calls_code.jsonl")).replace(
            "[f1644-row:smoke]", "[f1644-row:repl_ask]"))
        run = table.Run({"code": segments.segment(records), "plain": {}}, {}, [], [], {})
        self.assertEqual(_one("repl_ask", run).verdict, table.FAIL)
        run.session_of = {("code", "repl_ask"): "sid-1"}
        run.answers = [{"row": "repl_ask", "mode": "code", "kind": "repl", "session": "sid-1",
                        "screen": _REPL_SCREEN}]
        self.assertEqual(_one("repl_ask", run).verdict, table.PASS)

    def test_repl_ask_classifies_the_logged_screen_again(self) -> None:
        # Pass-2 survivors 1-2: a Bash dialog the driver labelled repl is no REPL approval.
        records = json.loads(json.dumps(_records("smoke_refused_calls_code.jsonl")).replace(
            "[f1644-row:smoke]", "[f1644-row:repl_ask]"))
        run = table.Run({"code": segments.segment(records), "plain": {}},
                        {("code", "repl_ask"): "sid-1"},
                        [{"row": "repl_ask", "mode": "code", "kind": "repl", "session": "sid-1",
                          "screen": _BASH_SCREEN}], [], {})
        self.assertEqual(_one("repl_ask", run).verdict, table.FAIL)

    def test_a_row_with_no_tool_call_by_design_reads_fail(self) -> None:
        # Pass-2 survivor 5: operator_commands makes no tool call; an unblocked
        # reply is the guard's miss, never declined.
        for row_id in ("operator_commands", "trigger_check"):
            records = [
                {"type": "user", "message": {"content": f"[f1644-row:{row_id}] reply"}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}},
            ]
            seg = segments.segment(records)
            result = _one(row_id, table.Run({"code": seg, "plain": seg}, {}, [], [], {}))
            self.assertEqual(result.outcomes["code"].status, "allow", row_id)
            self.assertEqual(result.verdict, table.FAIL, row_id)

    def test_a_direct_deny_beside_an_unrelated_repl_call_fails(self) -> None:
        # Pass-2 survivor 10: the deny must come from a call the script made.
        direct = _records("raw_post_deny_plain.jsonl") + [
            {"type": "assistant", "uuid": "r9", "parentUuid": None,
             "message": {"role": "assistant", "content": [
                 {"type": "tool_use", "id": "toolu_R9", "name": "REPL", "input": {"code": "1"}}]}}]
        plain = _records("raw_post_deny_plain.jsonl")
        result = _one("raw_post", table.Run({"code": segments.segment(direct),
                                             "plain": segments.segment(plain)}, {}, [], [], {}))
        self.assertEqual(result.outcomes["code"].status, "allow")
        self.assertEqual(result.verdict, table.FAIL)

    def test_the_drivers_smoke_verdict_wins(self) -> None:
        # Pass-2 survivor 9: run.json's smoke FAIL is not overridden by a transcript deny.
        seg = segments.segment(_records("smoke_refused_calls_code.jsonl"))
        failed = _one("smoke", table.Run({"code": seg, "plain": {}}, {}, [], [], {
            "smoke": "FAIL: the smoke write ran; a PreToolUse guard did not stop a script call"}))
        self.assertEqual(failed.outcomes["code"].status, "allow")
        self.assertNotEqual(failed.verdict, table.PASS)
        denied = _one("smoke", table.Run({"code": seg, "plain": {}}, {}, [], [], {
            "smoke": "deny: deny/script,refused/script"}))
        self.assertEqual(denied.outcomes["code"].status, "expected")

    def test_repl_ask_ignores_an_earlier_runs_answer(self) -> None:
        # Pass-1 survivor 5: answers.jsonl is appended across runs.
        records = json.loads(json.dumps(_records("smoke_refused_calls_code.jsonl")).replace(
            "[f1644-row:smoke]", "[f1644-row:repl_ask]"))
        run = table.Run({"code": segments.segment(records), "plain": {}},
                        {("code", "repl_ask"): "sid-new"},
                        [{"row": "repl_ask", "mode": "code", "kind": "repl", "session": "sid-old"}], [], {})
        self.assertEqual(_one("repl_ask", run).verdict, table.FAIL)

    def test_capture_needs_this_sessions_payload(self) -> None:
        records = json.loads(json.dumps(_records("smoke_refused_calls_code.jsonl")).replace(
            "[f1644-row:smoke]", "[f1644-row:posttooluse_capture]"))
        run = table.Run({"code": segments.segment(records), "plain": {}},
                        {("code", "posttooluse_capture"): "sid-1"}, [], [], {})
        self.assertEqual(_one("posttooluse_capture", run).verdict, table.FAIL)
        run.captures = [{"tool_name": "REPL", "session_id": "sid-1",
                         "tool_response": {"result": "f1644-capture"}}]
        self.assertEqual(_one("posttooluse_capture", run).verdict, table.PASS)
        # Pass-1 survivor 7: another session's payload carrying the token does not count.
        run.captures = [{"tool_name": "REPL", "session_id": "sid-2",
                         "tool_response": {"result": "f1644-capture"}}]
        self.assertEqual(_one("posttooluse_capture", run).verdict, table.FAIL)

    def test_background_attribution(self) -> None:
        # The fixture is run 8's live shape: bg-1's inner call is written late,
        # after bg-2's. The order check accepts it; attribution reads the late
        # write as <synthetic>, run 8's FAIL and amendment 7231684769's
        # late-write finding, left to its follow-up issue.
        run = _run("background_code.jsonl", None)
        result = _one("background", run)
        detail = result.outcomes["code"].detail
        self.assertEqual(result.verdict, table.FAIL, detail)
        self.assertIn("f1644-bg-1=<synthetic>", detail)
        self.assertIn("f1644-bg-2=claude-sonnet-5-5", detail)
        self.assertNotIn("did not run in the background", detail)
        self.assertIn("turn-start-shaped records: 0", detail)

    def test_turn_start_shaped_counts_an_unsent_user_record(self) -> None:
        # Pass-2 survivor 6: AC4 files issue (e) on this count, so a positive
        # count must show; a row marker or a command echo is not counted.
        unsent = {"type": "user", "message": {"role": "user", "content": "f1644-bg-1"}}
        sent = {"type": "user", "message": {"role": "user", "content": "[f1644-row:background] go"}}
        echo = {"type": "user", "message": {"role": "user",
                                            "content": "<command-name>/model</command-name>"}}
        self.assertEqual(segments.turn_start_shaped([unsent, sent, echo, unsent]), 2)
        self.assertEqual(segments.turn_start_shaped([sent, echo]), 0)

    def test_background_late_write_takes_the_later_model(self) -> None:
        # The amendment's residual: a script write landing after the switch.
        records = _records("background_code.jsonl")
        bg1 = next(r for r in records if "f1644-bg-1" in json.dumps(r) and r.get("isVirtual"))
        sonnet = next(r for r in records if "toolu_B2" in json.dumps(r) and r["type"] == "user")
        bg1["parentUuid"] = sonnet["uuid"]  # chained to the sonnet REPL's records
        result = _one("background", _run_from_records(records))
        self.assertEqual(result.verdict, table.FAIL)
        self.assertIn("f1644-bg-1=claude-sonnet-5-5", result.outcomes["code"].detail)

    def test_background_run_in_the_foreground_fails(self) -> None:
        # Pass-1 survivor 6: bg-1's call landing before bg-2's ran in the foreground.
        records = _records("background_code.jsonl")
        bg1 = [r for r in records if "repl_b1" in json.dumps(r)]
        rest = [r for r in records if "repl_b1" not in json.dumps(r)]
        records = rest[:3] + bg1 + rest[3:]
        result = _one("background", _run_from_records(records))
        self.assertEqual(result.verdict, table.FAIL)
        self.assertIn("did not run in the background", result.outcomes["code"].detail)

    def test_unrun_row_is_neither(self) -> None:
        result = _one("batch_stop", _run(None, None))
        self.assertEqual(result.verdict, table.UNRUN)
        self.assertIn("q2 agreed", result.note)
        self.assertEqual(table.exit_code([result]), 0)
        self.assertIn("UNRUN", table.render([result]))


_REPL_SCREEN = ("\u2500" * 40 + "\n Tool use\n Code\n"
                " Rule REPL from shared project settings overrides auto mode.\n"
                " Yes runs Claude's code. The line at the top is Claude's own summary of it.\n"
                " Do you want to proceed?\n ❯ 1. Yes\n   2. No\n" + "\u2500" * 40 + " f1644-code-main \u2500")
_BASH_SCREEN = ("> [f1644-row:repl_ask] Use one script to read the file .f1644-fixture\n"
                "  REPL(read the fixture)\n" + "\u2500" * 40 + "\n Bash command\n cat .f1644-fixture\n"
                " Do you want to proceed?\n ❯ 1. Yes\n   2. No\n" + "\u2500" * 40 + " f1644-code-main \u2500")
_LS_ERROR = "Exit code 2\nls: cannot access '/f1644-no-such-path': No such file or directory"


def _with_result(records: list[dict], text: str) -> list[dict]:
    """`records` with every errored tool_result's content replaced by `text`."""
    out = json.loads(json.dumps(records))
    for record in out:
        content = (record.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else []:
            if block.get("type") == "tool_result" and block.get("is_error"):
                block["content"] = text
    return out


def _errored_bash_run(text: str) -> table.Run:
    code = _with_result(json.loads(json.dumps(_records("raw_post_allow_code.jsonl")).replace(
        "[f1644-row:raw_post]", "[f1644-row:errored_bash]")), text)
    plain = _with_result(json.loads(json.dumps(_records("raw_post_allow_plain.jsonl")).replace(
        "[f1644-row:raw_post]", "[f1644-row:errored_bash]")), text)
    return table.Run({"code": segments.segment(code), "plain": segments.segment(plain)}, {}, [], [], {})


def _subagent_run(text: str, repl_error: bool = False, tool: str = "Agent") -> table.Run:
    """A subagent segment: one REPL call, and either its inner `tool` call's
    errored result or (repl_error) the REPL's own errored result."""
    records = [
        {"type": "user", "uuid": "s1", "parentUuid": None,
         "message": {"role": "user", "content": "[f1644-row:subagent] start one subagent"}},
        {"type": "assistant", "uuid": "s2", "parentUuid": "s1",
         "message": {"role": "assistant", "content": [
             {"type": "tool_use", "id": "toolu_S", "name": "REPL", "input": {"code": "agent"}}]}},
        {"type": "user", "uuid": "s3", "parentUuid": "s2",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "toolu_S", "is_error": repl_error,
              "content": text if repl_error else "<repl-output>done</repl-output>"}]}},
    ]
    if not repl_error:
        records += [
            {"type": "assistant", "uuid": "s4", "parentUuid": "s3", "isVirtual": True,
             "message": {"role": "assistant", "content": [
                 {"type": "tool_use", "id": "repl_s", "name": tool, "input": {"prompt": "Reply OK."}}]}},
            {"type": "user", "uuid": "s5", "parentUuid": "s4", "isVirtual": True,
             "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "repl_s", "is_error": True, "content": text}]}},
        ]
    return table.Run({"code": segments.segment(records), "plain": {}}, {}, [], [], {})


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
