#!/usr/bin/env python3
"""Tests for require_probed_operator_commands.py (harmonic-forge#1151, epoch-2 reforge)."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import require_probed_operator_commands as hook  # noqa: E402
import tier_model_stop_backstop as backstop  # noqa: E402

FENCE = "````"


def setUpModule() -> None:
    """Who sent the prompt is not under test here. A Claude session's own
    entrypoint would ask for a proof (harmonic-forge#2133)."""
    env = mock.patch.dict(os.environ)
    env.start()
    unittest.addModuleCleanup(env.stop)
    os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)
    # No test reads a real issue: it has no preclose record (harmonic-forge#1869).
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
    for name, value in (("RUNNER", lambda *_a: mock.Mock(returncode=0, stdout="", stderr="")),
                        ("_CACHE", {})):
        patcher = mock.patch(f"preclose_record.{name}", value)
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)


class Transcript:
    """A synthetic transcript: one user turn, Bash calls, a final text."""

    def __init__(self, tmp: Path):
        self.path = tmp / "t.jsonl"
        self.entries = [{"type": "user", "message": {"content": "go"}}]
        self.n = 0

    def bash(self, command: str, error: bool = False, background: bool = False,
             output: str = "ok") -> "Transcript":
        self.n += 1
        tid = f"t{self.n}"
        call = {"command": command}
        if background:
            call["run_in_background"] = True
        self.entries.append({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": tid, "name": "Bash", "input": call}]}})
        self.entries.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": tid, "is_error": error, "content": output}]}})
        return self

    def say(self, text: str) -> str:
        self.entries.append({"type": "assistant", "message": {"content": [
            {"type": "text", "text": text}]}})
        return self.write()

    def write(self) -> str:
        self.path.write_text("\n".join(json.dumps(e) for e in self.entries) + "\n")
        return str(self.path)


def probe_line(number: int, mode: str, repo: str = "vitalharmony/harmonic-forge") -> str:
    return (f"preclose-check: force-probe: {repo}#{number} {mode}: would consume the FORCE "
            f"{mode} grant here; preclose_check would accept the forced call, and its binding "
            "to this head was checked")


def block(*cmds: str) -> str:
    return ("Done.\n\n## YOUR NEXT ACTIONS\n1. Run:\n" + FENCE + "operator-commands\n"
            + "\n".join(cmds) + "\n" + FENCE + "\n")


class Decide(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.t = Transcript(self.tmp)
        self.script = self.tmp / "reset.sh"
        self.script.write_text("#!/usr/bin/env bash\necho hi\n")
        os.chmod(self.script, 0o644)

    def tearDown(self):
        self._tmp.cleanup()

    def decide(self, path):
        return hook.decide({"transcript_path": path})

    def fresh(self) -> Transcript:
        return Transcript(self.tmp)

    def test_unprobed_line_blocks(self):
        verdict, reason = self.decide(self.t.say(block("gh pr merge 12 --squash")))
        self.assertEqual(verdict, "block")
        self.assertIn("gh pr merge 12 --squash", reason)

    def test_the_exact_line_probed_is_allowed(self):
        self.t.bash("  gh pr merge 12 --squash ")
        self.assertEqual(self.decide(self.t.say(block("gh pr merge 12 --squash")))[0], "allow")

    def test_help_or_dry_run_suffix_clears(self):
        for probe in ("python3 x.py --issue 1 --help", "python3 x.py --issue 1 --dry-run"):
            t = self.fresh()
            t.bash(probe)
            with self.subTest(probe=probe):
                self.assertEqual(self.decide(t.say(block("python3 x.py --issue 1")))[0], "allow")

    def test_no_suffix_on_an_and_chain(self):
        self.t.bash("cd /tmp && gh pr view 1 --help")
        self.assertEqual(self.decide(self.t.say(block("cd /tmp && gh pr view 1")))[0], "block")

    def test_any_other_string_does_not_clear(self):
        """No normalization of any kind: a different string is a different command."""
        for probe, line in (("gh pr view 12", "gh pr merge 12"),
                            ("python3 ./run.py --help", "python3 run.py"),
                            ("python3 x.py --issue 1", "python3 x.py --issue 1 --force"),
                            ("MODE=check cmd", "MODE=apply cmd"),
                            ("bash -n /x/reset.sh", "bash /x/reset.sh")):
            t = self.fresh()
            t.bash(probe)
            with self.subTest(line=line):
                self.assertEqual(self.decide(t.say(block(line)))[0], "block")

    def test_errored_probe_does_not_clear(self):
        self.t.bash("gh pr merge 12", error=True)
        self.assertEqual(self.decide(self.t.say(block("gh pr merge 12")))[0], "block")

    def test_backgrounded_probe_does_not_clear(self):
        """Reforge pass 2: a background launch's result says nothing of its exit."""
        self.t.bash("python3 x.py end --key F1", background=True)
        self.assertEqual(self.decide(self.t.say(block("python3 x.py end --key F1")))[0], "block")

    def test_joined_lines_are_refused_and_and_is_allowed(self):
        for line in ("python3 x.py | tail -5", "a || true", "a; b", "a & b", "a > out",
                     "echo $(gh pr merge 1)", "echo `id`"):
            t = self.fresh()
            t.bash(line)
            with self.subTest(line=line):
                verdict, reason = self.decide(t.say(block(line)))
                self.assertEqual(verdict, "block")
                self.assertIn(line, reason)
        t = self.fresh()
        t.bash("cd /tmp && gh pr view 1")
        self.assertEqual(self.decide(t.say(block("cd /tmp && gh pr view 1")))[0], "allow")

    def test_a_quoted_operator_is_not_an_operator(self):
        self.t.bash("gh issue comment 1 --body 'a; b'")
        self.assertEqual(self.decide(self.t.say(block("gh issue comment 1 --body 'a; b'")))[0],
                         "allow")

    def test_nonexecutable_script_blocks_even_when_probed(self):
        self.t.bash(str(self.script))
        verdict, reason = self.decide(self.t.say(block(str(self.script))))
        self.assertEqual(verdict, "block")
        self.assertIn("not executable as written", reason)

    def test_ac2_checks_every_joined_command_past_assignments(self):
        """Epoch 2 pass 1: not only the line's first token."""
        for line in (f"cd /tmp && {self.script}", f"FOO=1 {self.script}"):
            t = self.fresh()
            t.bash(line)
            with self.subTest(line=line):
                verdict, reason = self.decide(t.say(block(line)))
                self.assertEqual(verdict, "block")
                self.assertIn("not executable as written", reason)

    def test_quoted_operators_and_single_quoted_substitution_are_text(self):
        for line in ("gh issue comment 1 --body 'a > b'", "gh issue comment 1 --body '$(x)'"):
            t = self.fresh()
            t.bash(line)
            with self.subTest(line=line):
                self.assertEqual(self.decide(t.say(block(line)))[0], "allow")

    def test_inline_mention_of_the_info_string_is_not_a_second_block(self):
        self.t.bash("gh pr view 1")
        text = block("gh pr view 1") + "\n`operator-commands` above holds the step.\n"
        self.assertEqual(self.decide(self.t.say(text))[0], "allow")

    def test_a_probe_with_no_result_is_no_probe(self):
        """Epoch 2 pass 1: a call that never returned is no evidence."""
        self.t.bash("gh pr merge 12")
        self.t.entries.pop()  # drop its tool_result
        self.assertEqual(self.decide(self.t.say(block("gh pr merge 12")))[0], "block")

    def test_one_lexer_decides_quoting_for_every_check(self):
        """Epoch-2 pass 2 (sticky-wicket PATCH): quoting is read in one place."""
        allowed = [("gh issue comment 1 --body \"a;b\"", "gh issue comment 1 --body \"a;b\""),
                   ("gh x --body 'a && b' --help", "gh x --body 'a && b'"),
                   ("echo ';'", "echo ';'"),
                   ("echo '&&' --help", "echo '&&'"),
                   ("echo '$(x)'", "echo '$(x)'")]
        for probe, line in allowed:
            t = self.fresh()
            t.bash(probe)
            with self.subTest(line=line):
                self.assertEqual(self.decide(t.say(block(line)))[0], "allow")
        for line in ('echo "$(x)"', f"echo 'x && y' && {self.script}"):
            t = self.fresh()
            t.bash(line)
            with self.subTest(line=line):
                self.assertEqual(self.decide(t.say(block(line)))[0], "block")

    def test_ansi_c_quoting_and_comments_are_refused(self):
        """Post-verdict: forms the lexer does not model are refused, not read."""
        for line in ("echo $'it\\'s' # x' && ./s.sh", "echo $'a'", "gh pr view 1 # note",
                     '$"tools/x.sh"'):
            t = self.fresh()
            t.bash(line)
            with self.subTest(line=line):
                verdict, reason = self.decide(t.say(block(line)))
                self.assertEqual(verdict, "block")
                self.assertIn("cannot split it", reason)
        t = self.fresh()
        t.bash("gh pr view 1 --body 'a#b'")
        self.assertEqual(self.decide(t.say(block("gh pr view 1 --body 'a#b'")))[0], "allow")

    def test_substitution_is_named_as_such(self):
        for line in ('echo "$(x)"', "echo `id`", "echo $(id)"):
            t = self.fresh()
            t.bash(line)
            with self.subTest(line=line):
                self.assertIn("command substitution", self.decide(t.say(block(line)))[1])

    def test_ac2_reads_past_a_quoted_and_on_a_question_turn(self):
        line = f"echo 'x && y' && {self.script}"
        tail = "\n## DECISIONS NEEDED\n1. Should I run it? Yes.\n"
        verdict, reason = self.decide(self.t.say(block(line) + tail))
        self.assertEqual(verdict, "block")
        self.assertIn("not executable as written", reason)

    def test_actions_without_a_block_are_refused(self):
        for text in ("**YOUR NEXT ACTIONS**\n1. `gh pr merge 1`\n",
                     "## YOUR NEXT ACTIONS\n> ```\n> rm -rf build\n> ```\n",
                     "## your next actions\nNothing.\n"):
            with self.subTest(text=text):
                verdict, reason = self.decide(self.fresh().say(text))
                self.assertEqual(verdict, "block")
                self.assertIn("operator-commands", reason)

    def test_a_none_block_is_allowed(self):
        self.assertEqual(self.decide(self.t.say(block("# none")))[0], "allow")

    def test_malformed_or_second_declarations_are_refused(self):
        for text in ("## YOUR NEXT ACTIONS\n```operator-commands\ngh pr merge 12\n```\n",
                     block("# none") + "\n" + FENCE + "operator-commands\n# none\n" + FENCE + "\n"):
            with self.subTest(text=text):
                self.assertEqual(self.decide(self.fresh().say(text))[0], "block")

    def test_inner_triple_backticks_do_not_close_the_block(self):
        verdict, reason = self.decide(self.t.say(block("```", "gh pr merge 12 --squash")))
        self.assertEqual(verdict, "block")
        self.assertIn("gh pr merge 12", reason)

    def test_truncated_scan_withholds_only_never_probed(self):
        path = self.t.say(block("gh pr merge 12 --squash"))
        with mock.patch.object(hook, "scan_turn", return_value=([], True)):
            self.assertEqual(self.decide(path)[0], "allow")
        path = self.fresh().say(block(str(self.script)))
        with mock.patch.object(hook, "scan_turn", return_value=([], True)):
            self.assertEqual(self.decide(path)[0], "block")

    def test_no_actions_text_is_allowed(self):
        self.assertEqual(self.decide(self.t.say("All done, nothing owed."))[0], "allow")

    def test_a_question_withholds_only_never_probed(self):
        """Operator-approved 2026-10-22: a question never bypasses the gate."""
        tail = "\n## DECISIONS NEEDED\n1. Should I merge it? Yes.\n"
        self.assertEqual(self.decide(self.fresh().say(block("gh pr merge 12") + tail))[0], "allow")
        for text in (block(str(self.script)) + tail, block("a | b") + tail,
                     "## YOUR NEXT ACTIONS\n`gh pr merge 1`\nProceed?\n"):
            with self.subTest(text=text):
                self.assertEqual(self.decide(self.fresh().say(text))[0], "block")


class ScanTurn(unittest.TestCase):
    def test_drop_background_is_opt_in(self):
        with tempfile.TemporaryDirectory() as raw:
            t = Transcript(Path(raw))
            t.bash("a", background=True).bash("b")
            path = t.say("x")
            self.assertEqual([c[0] for c in backstop.scan_turn(path)[0]], ["a", "b"])
            self.assertEqual([c[0] for c in backstop.scan_turn(path, drop_background=True)[0]],
                             ["b"])


class Main(unittest.TestCase):
    def run_main(self, payload):
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                mock.patch.object(sys, "stdout", out):
            hook.main()
        return out.getvalue()

    def test_stop_hook_active_skips_full_decide(self):
        with mock.patch.object(hook, "decide", return_value=("block", "x")) as d:
            self.assertEqual(self.run_main({"stop_hook_active": True}), "")
        d.assert_not_called()

    def test_block_prints_decision(self):
        with mock.patch.object(hook, "decide", return_value=("block", "why")):
            self.assertEqual(json.loads(self.run_main({}))["decision"], "block")


# --------------------------------------------------------------------------
# harmonic-forge#1639 (sticky-wicket REFORGE, operator D71): directive blocks.

sys.path.insert(0, str(HERE.parent / "gh"))
import batch_auth  # noqa: E402
import expand_lane_shorthand as shorthand  # noqa: E402
import force_grant  # noqa: E402
import imc_waiver  # noqa: E402
import park_grant  # noqa: E402
import scan_grant  # noqa: E402
import ui_grant  # noqa: E402

SESSION = "sess-7"
HEAD = "c" * 40
GATE_ID = "a" * 12


def directive(line: str, fence: str = FENCE, info: str = "operator-directive") -> str:
    return f"{fence}{info}\n{line}\n{fence}\n"


def with_actions(*directives: str, commands: str = "# none") -> str:
    return ("Done.\n\n## YOUR NEXT ACTIONS\n" + "".join(directives)
            + FENCE + "operator-commands\n" + commands + "\n" + FENCE + "\n")


class DirectiveStores(unittest.TestCase):
    """Every grant store, the gate store, the archive and the receipt read
    point at fresh temp dirs; LANE=1 and an interactive entrypoint are pinned.
    One preclose receipt (F1166) and one gate refusal (GATE_ID, F1166, this
    session) are seeded, so every kind has rows the real authorizer grants."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.stores()
        import preclose_check  # noqa: PLC0415
        receipt = {"reviewed_sha": HEAD, "status": "complete",
                   "pass_history": [{"sha": HEAD, "surviving": 0}]}
        for target, attr, value in (
                (preclose_check, "find_receipt",
                 lambda repo, issue: receipt if int(issue) == 1166 else None),
                (preclose_check, "receipt_path",
                 mock.MagicMock(return_value=self.tmp / "no-receipt.json")),
                (preclose_check, "legacy_receipt_dir",
                 mock.MagicMock(return_value=self.tmp / "legacy"))):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        archive = self.tmp / "archive"
        archive.mkdir()
        (archive / ".hf-telemetry-test-root").write_text("")
        env = mock.patch.dict(os.environ, {
            "LANE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli",
            # harmonic-forge#2133: as at Stop, no proof exists for this session.
            "CLAUDE_CODE_SESSION_ID": "no-proof-here",
            "HARMONIC_FORGE_TELEMETRY_ARCHIVE": str(archive),
            "PRECHECK_GATE_DIR": str(self.tmp / "gate")})
        env.start()
        self.addCleanup(env.stop)
        refusals = shorthand._gate_module().refusals_dir()
        refusals.mkdir(parents=True, exist_ok=True)
        (refusals / f"{GATE_ID}.json").write_text(json.dumps({
            "id": GATE_ID, "session": SESSION, "key": "F1166",
            "tool": "tools/gh/preclose_check.py", "mode": "--complete --force",
            "fp": "1" * 64, "canonical": ["--issue", "1166"], "ts": 1.0}))

    def stores(self) -> Path:
        """Fresh grant stores; returns their root."""
        root = Path(tempfile.mkdtemp(dir=self.tmp))
        for module, attr in ((force_grant, "FORCE_STATE_DIR"), (park_grant, "PARK_STATE_DIR"),
                             (scan_grant, "SCAN_STATE_DIR"), (ui_grant, "UI_STATE_DIR"),
                             (imc_waiver, "IMC_STATE_DIR")):
            patcher = mock.patch.object(module, attr, root / attr)
            patcher.start()
            self.addCleanup(patcher.stop)
        # harmonic-forge#1651: BATCH's store is fixed from the real HOME at import,
        # the store tests once rewrote live grants in; it lives under `root` here.
        patcher = mock.patch.object(batch_auth, "STATE_PATH",
                                    root / "batch" / "batch-authorized.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = root
        return root

    def files(self, root: Path | None = None) -> list[Path]:
        return sorted(p for p in (root or self.root).rglob("*") if p.is_file())

    def decide(self, text: str, probed: bool = True):
        """`probed` supplies a matching `--force-probe` for every F1166 FORCE
        mode (harmonic-forge#1974); the grant tests are about the directive parse."""
        calls = [("preclose_check.py --force-probe", probe_line(1166, mode))
                 for mode in hook.PROBED_FORCE_MODES] if probed else []
        return hook.decide({"transcript_path": Transcript(Path(tempfile.mkdtemp(dir=self.tmp)))
                            .say(text), "session_id": SESSION}, probes=calls)


ALLOWED = ("FORCE F1166: both passes clean",
           "FORCE F1166 cluster: one cluster",
           f"FORCE F1166 gate {GATE_ID}: stale receipt",
           "FORCE F1166 reforge 0123456789ab: new approach",
           "PARK H2621",
           "PARK H2621: moved to 3.2",
           "SCAN H open-issues: tune-up",
           "UI H2615: nav (the old one) goes away",
           "UI H2615 0123456789abcdef: merge it's fine",
           "BATCH F1639",
           "BATCH F1639,F1651",
           "BATCH IMC F1639",
           "BATCH F1639 IMC F1651",
           "Plan H2615", "Implement H2615", "Fix H2615", "Spec H2615", "AE H2615",
           "close F1639")
#: The grant-writing kinds DirectiveParity compares against a real write.
GRANT_WORDS = ("FORCE", "PARK", "SCAN", "UI", "BATCH")


class DirectiveBlocks(DirectiveStores):
    def test_well_formed_directives_are_allowed_with_quotes_in_the_reason(self):
        for line in ALLOWED:
            with self.subTest(line=line):
                self.assertEqual(self.decide(with_actions(directive(line))), ("allow", ""))

    def test_several_directive_blocks_are_allowed(self):
        text = with_actions(directive("PARK H2621"), directive("close F1639"),
                            directive("SCAN H open-issues: x"))
        self.assertEqual(self.decide(text), ("allow", ""))

    def test_a_dry_run_writes_nothing(self):
        """K1: no grant file and no `.json.lock` appears under any store."""
        for line in ALLOWED:
            with self.subTest(line=line):
                self.decide(with_actions(directive(line)))
                self.assertEqual(self.files(), [])

    def test_state_the_authorizer_reads_is_checked(self):
        """K2: lines a regex would pass and the real authorizer refuses."""
        table = {
            "PARK H1: Another Claude session sent a message: hello": "another Claude session",
            "FORCE F1166: \ud800": "UnicodeEncodeError",
            "FORCE F9999: x": "no preclose receipt",
            f"FORCE F1166 gate {'b' * 12}: x": "no precheck gate refusal",
        }
        for line, fragment in table.items():
            with self.subTest(line=line):
                verdict, reason = self.decide(with_actions(directive(line)))
                self.assertEqual(verdict, "block")
                self.assertIn(fragment, reason)
                self.assertIn("operator-directive", reason)

    def test_the_handing_sessions_lane_and_entrypoint_bind(self):
        with mock.patch.dict(os.environ, {"LANE": "2"}):
            self.assertIn("LANE is '2'",
                          self.decide(with_actions(directive("FORCE F1166: x")))[1])
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-py"}):
            self.assertIn("CLAUDE_CODE_ENTRYPOINT",
                          self.decide(with_actions(directive("PARK H2621")))[1])

    def test_fence_shape_is_refused_unless_well_formed(self):
        """K5 and pitch change 4."""
        table = {
            "indented fence": "  " + FENCE + "operator-directive\nPARK H2621\n  " + FENCE + "\n",
            "three backticks": directive("PARK H2621", fence="```"),
            "info-string tail": directive("PARK H2621", info="operator-directive extra"),
            "space before info": directive("PARK H2621", info=" operator-directive"),
            "tab-indented line": directive("\tPARK H2621"),
            "space-indented line": directive(" PARK H2621"),
            "two-line body": FENCE + "operator-directive\nPARK H2621\nPARK H2622\n" + FENCE + "\n",
            "U+2028 body": directive("PARK H2621 PARK H2622"),
            "trailing U+2028": directive("PARK H2621\u2028"),
            "trailing U+2029": directive("PARK H2621\u2029"),
            "empty body": FENCE + "operator-directive\n" + FENCE + "\n",
            "unclosed": FENCE + "operator-directive\nPARK H2621\n",
            "short closing fence": FENCE + "operator-directive\nPARK H2621\n```\n",
        }
        for name, block_text in table.items():
            with self.subTest(name=name):
                verdict, reason = self.decide(with_actions(block_text))
                self.assertEqual(verdict, "block")
                self.assertIn("operator-directive", reason)
                self.assertEqual(self.files(), [])

    def test_close_is_the_whole_line_only(self):
        """K6: `close`'s check lives in `trigger_problem`."""
        for line in ("close F1639 now", "close f1639", "Close F1639",
                     "close F1639 && rm -rf x", "close Z1", "close F0", "close F01639",
                     "close F1234567"):
            with self.subTest(line=line):
                verdict, reason = self.decide(with_actions(directive(line)))
                self.assertEqual(verdict, "block")
                self.assertIn("a close line is exactly `close <KEY>`", reason)

    def test_close_spacing_is_the_prompt_hooks_own_parse(self):
        """Post-verdict finding 2: what the prompt hook's close trigger parses
        is accepted; there is no second close grammar."""
        for line in ("close  F1639", "close\tF1639", "close F1639 "):
            with self.subTest(line=line):
                self.assertIsNotNone(shorthand._ATTRIB_TRIGGER_RE.match(line))
                self.assertIsNone(hook.trigger_problem(line))
                self.assertEqual(self.decide(with_actions(directive(line))), ("allow", ""))

    def test_other_lines_are_refused_naming_the_kinds(self):
        for line in ("please merge it", "git status", "Test H2615", "LGTM"):
            with self.subTest(line=line):
                verdict, reason = self.decide(with_actions(directive(line)))
                self.assertEqual(verdict, "block")
                self.assertIn(hook.DIRECTIVE_KINDS, reason)

    def test_the_dispatch_reads_ok_never_the_text(self):
        """A would-grant whose text says REFUSED is still a grant; a refusal
        whose text looks like a grant is still a refusal."""
        yes = [lambda b, s, l: shorthand.DryRun(True, "REFUSED"), lambda b, s, l: None]
        no = [lambda b, s, l: shorthand.DryRun(False, "would grant"), lambda b, s, l: None]
        self.assertIsNone(hook.directive_problem("X", SESSION, "1", yes))
        self.assertEqual(hook.directive_problem("X", SESSION, "1", no), "would grant")
        two = [lambda b, s, l: shorthand.DryRun(True, "a")] * 2
        self.assertIn("more than one directive", hook.directive_problem("X", SESSION, "1", two))

    def test_directives_are_checked_without_next_actions_and_in_a_question_turn(self):
        bad = directive("FORCE F9999: x")
        self.assertEqual(self.decide("Here is the line.\n" + bad)[0], "block")
        self.assertEqual(self.decide(with_actions(bad) + "\nShould I proceed?\n")[0], "block")
        self.assertEqual(self.decide("Here.\n" + directive("PARK H2621")), ("allow", ""))

    def test_authorizers_that_cannot_load_refuse_every_directive(self):
        with mock.patch.dict(sys.modules, {"expand_lane_shorthand": None}):
            verdict, reason = self.decide(with_actions(directive("PARK H2621")))
        self.assertEqual(verdict, "block")
        self.assertIn("could not load", reason)

    def test_every_text_record_of_the_turn_is_read(self):
        """Post-verdict finding 3 (a regression against c0446917): a bad block
        in an earlier text record of the turn blocks, as in the final one."""
        for bad in (directive("FORCE F1166 route abc: x"), directive("FORCE F9999: x"),
                    FENCE + "operator-directive\nPARK H2621\n"):
            with self.subTest(bad=bad):
                t = Transcript(Path(tempfile.mkdtemp(dir=self.tmp)))
                t.say("Here is the line.\n" + bad)
                path = t.bash("true").say("All done.")
                verdict, reason = hook.decide({"transcript_path": path, "session_id": SESSION})
                self.assertEqual(verdict, "block")
                self.assertIn("operator-directive", reason)

    def test_a_bad_directive_does_not_mask_unprobed_commands(self):
        """Two-pass PATCH S3: both refusals are named together."""
        verdict, reason = self.decide(with_actions(directive("FORCE F9999: x"),
                                                   commands="gh pr merge 1"))
        self.assertEqual(verdict, "block")
        self.assertIn("no preclose receipt", reason)
        self.assertIn("no Bash call this turn", reason)

    def test_lane_unset_refuses_at_the_hook(self):
        """Two-pass PATCH S5: an unset LANE reaches the authorizer as unset."""
        with mock.patch.dict(os.environ):
            os.environ.pop("LANE", None)
            verdict, reason = self.decide(with_actions(directive("PARK H2621")))
        self.assertEqual(verdict, "block")
        self.assertIn("LANE is not set", reason)

    def test_lane_unset_reaches_the_authorizer_as_none(self):
        """D8 re-patch, post-verdict finding 5: unset is None, never ''."""
        seen = []

        def spy(body, sid, lane):
            seen.append(lane)
            return None
        with mock.patch.dict(os.environ), \
                mock.patch.object(hook, "_authorizers", return_value=[spy]):
            os.environ.pop("LANE", None)
            self.decide(with_actions(directive("PARK H2621")))
        self.assertEqual(seen, [None])

    def test_a_subagent_text_after_the_final_text_is_skipped(self):
        """D8 re-patch, post-verdict finding 1: an isSidechain record is not
        the turn's final text."""
        t = Transcript(Path(tempfile.mkdtemp(dir=self.tmp)))
        t.say("Here.\n" + directive("FORCE F9999: x"))
        t.entries.append({"type": "assistant", "isSidechain": True, "message": {
            "content": [{"type": "text", "text": "subagent done"}]}})
        path = t.write()
        self.assertEqual(hook.decide({"transcript_path": path, "session_id": SESSION})[0],
                         "block")

    def test_forty_tool_records_after_the_final_text_do_not_hide_it(self):
        """D8 re-patch, post-verdict finding 2: no record-count window."""
        t = Transcript(Path(tempfile.mkdtemp(dir=self.tmp)))
        t.say("Here.\n" + directive("FORCE F9999: x"))
        for _ in range(20):
            t.bash("true")
        path = t.write()
        self.assertEqual(hook.decide({"transcript_path": path, "session_id": SESSION})[0],
                         "block")

    def test_a_textless_turn_does_not_reread_the_previous_turn(self):
        """D8 re-patch, post-verdict finding 3: the read stops at the turn's start."""
        t = Transcript(Path(tempfile.mkdtemp(dir=self.tmp)))
        t.say("Here.\n" + directive("FORCE F9999: x"))
        t.entries.append({"type": "user", "message": {"content": "next"}})
        t.bash("true")
        path = t.write()
        self.assertEqual(hook.decide({"transcript_path": path, "session_id": SESSION}),
                         ("allow", ""))

    def test_a_bad_commands_block_does_not_mask_a_bad_directive(self):
        """Epoch pass 1, survivor 3: the `if directives:` branch of the shape refusal."""
        bad = directive("FORCE F9999: x")
        commands = FENCE + "operator-commands\n# none\n" + FENCE + "\n"
        for text in ("## YOUR NEXT ACTIONS\n" + bad,
                     "## YOUR NEXT ACTIONS\n" + bad + commands + commands):
            with self.subTest(text=text):
                verdict, reason = self.decide(text)
                self.assertEqual(verdict, "block")
                self.assertIn("FORCE F9999: x", reason)
                self.assertIn("no preclose receipt", reason)
                self.assertIn("exactly one `operator-commands` block", reason)

    def test_an_authorizer_raising_system_exit_refuses(self):
        """Epoch pass 1, survivor 7: SystemExit is caught and refuses, at load
        and at the check; KeyboardInterrupt propagates (the operator's interrupt)."""
        def exits(*_):
            raise SystemExit(0)
        text = with_actions(directive("PARK H2621"))
        with mock.patch.object(hook, "_authorizers", return_value=[exits]):
            verdict, reason = self.decide(text)
        self.assertEqual(verdict, "block")
        self.assertIn("the directive check failed (SystemExit)", reason)
        with mock.patch.object(hook, "_authorizers", side_effect=SystemExit(0)):
            verdict, reason = self.decide(text)
        self.assertEqual(verdict, "block")
        self.assertIn("could not load (SystemExit)", reason)
        path = Transcript(Path(tempfile.mkdtemp(dir=self.tmp))).say(text)
        out = io.StringIO()
        with mock.patch.object(hook, "_authorizers", return_value=[exits]), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(
                    {"transcript_path": path, "session_id": SESSION}))), \
                mock.patch.object(sys, "stdout", out):
            hook.main()
        self.assertEqual(json.loads(out.getvalue())["decision"], "block")

        def interrupted(*_):
            raise KeyboardInterrupt
        with mock.patch.object(hook, "_authorizers", return_value=[interrupted]), \
                self.assertRaises(KeyboardInterrupt):
            self.decide(text)

    def test_a_turn_with_no_directive_block_never_loads_the_authorizers(self):
        """Two-pass PATCH S7: a side_effect raising inside `_authorizers` would be
        swallowed by the fail-closed handler, so the call itself is asserted."""
        with mock.patch.object(hook, "_authorizers") as loader:
            self.assertEqual(self.decide("Nothing to do."), ("allow", ""))
            self.assertEqual(self.decide(with_actions())[0], "allow")
        loader.assert_not_called()


class ForceRouteShas(DirectiveStores):
    """Post-verdict finding 5: the parity table cannot see a mutation inside the
    authorizer it compares against, so route SHAs are pinned outright."""

    SHA = "0123456789abcdef0123456789abcdef01234567"

    def test_a_full_route_sha_is_allowed(self):
        for line in (f"FORCE F1166 route {self.SHA}: merge it",
                     f"FORCE F1166 route {self.SHA.upper()}: merge it"):
            with self.subTest(line=line):
                self.assertEqual(self.decide(with_actions(directive(line))), ("allow", ""))

    def test_a_malformed_route_line_is_refused(self):
        not_full = "not a full 40-character hex commit SHA"
        table = {
            "FORCE F1166 route abc: x": not_full,
            f"FORCE F1166 route {'z' * 40}: x": not_full,
            f"FORCE F1166 route {self.SHA[:-1]}g: x": not_full,
            f"FORCE F1166 route {self.SHA[:12]}: x": not_full,
            f"FORCE F1166 route {self.SHA[:39]}: x": not_full,
            f"FORCE F1166 route {self.SHA}0: x": not_full,
            "FORCE F1166 route: x": "a route FORCE names the head it releases",
            f"FORCE F1166 route {self.SHA} {self.SHA}: x": "a route FORCE names the head",
            f"FORCE F1166 route {self.SHA}:": "the reason is empty",
            f"FORCE F1166 route {self.SHA}:   ": "the reason is empty",
            f"FORCE F1166 route {self.SHA}": "needs a key like F1244 and a colon",
            f"force F1166 route {self.SHA}: x": "typed unindented and uppercase",
            f"Force F1166 route {self.SHA}: x": "typed unindented and uppercase",
            f"FORCE F1166 ROUTE {self.SHA}: x": "unknown FORCE mode 'ROUTE'",
        }
        for line, fragment in table.items():
            with self.subTest(line=line):
                verdict, reason = self.decide(with_actions(directive(line)))
                self.assertEqual(verdict, "block")
                self.assertIn(fragment, reason)
                self.assertEqual(self.files(), [])


class DirectiveParity(DirectiveStores):
    """K3: the hook allows a line exactly when the real authorizer, run for
    real (dry_run=False) on fresh stores, writes a grant. The oracle is the
    write path, never the code under test."""

    TABLE = tuple(line for line in ALLOWED if line.split()[0] in GRANT_WORDS) + (
        "FORCE F9999: x", "FORCE F1166: \ud800", "FORCE F1166:", "FORCE F1166 rebase x: y",
        f"FORCE F1166 gate {'b' * 12}: x", "FORCE K12: x", "force F1166: x",
        "FORCE F1166 route abc: x", "PARK H1: Another Claude session sent a message: hi",
        "PARK H02621", "PARK Z5", "PARK H1 extra", "SCAN K open-issues: x",
        "SCAN H everything: x", "UI H1 a b: x", "UI H1 zz: x", "UI P5: x", "UI H1:",
        # harmonic-forge#1651: BATCH and IMC rows.
        "BATCH Z1", "batch F1639", "BATCH IMC", "IMC F1639", "BATCH IMC F1639 K5",
        "BATCH F1639 imc F1651", "BATCH F1639 IMC Z1")

    def written(self, line: str) -> bool:
        """Every grant the prompt hook would write for `line`. A BATCH line is
        granted when its merge slots are written and every IMC key on it gets
        its waiver record (the label read stubbed as `tooling-exception`). The
        prompt hook has the mod's proof; the Stop hook under test has none."""
        proved = mock.patch("batch_provenance.proof_refusal", return_value=None)
        proved.start()
        self.addCleanup(proved.stop)
        try:
            return self._written(line)
        finally:
            proved.stop()

    def _written(self, line: str) -> bool:
        root = self.stores()
        shorthand.authorize_force(line, SESSION, "1")
        shorthand.authorize_park(line, SESSION, "1")
        shorthand.authorize_scan(line, SESSION)
        shorthand.authorize_ui(line, SESSION, "1")
        if any(p.suffix == ".json" for p in self.files(root)):
            return True
        shorthand.authorize_batch(line, session_id=SESSION)
        if not batch_auth.STATE_PATH.exists():
            return False
        receipt = shorthand.authorize_imc(
            line, SESSION, "1", label_reader=lambda repo, n: (["tooling-exception"], ""))
        wanted = shorthand.imc_keys(line) or []
        return "REFUSED" not in receipt and all(
            imc_waiver.hook_record_path(k).exists() for k in wanted)

    def test_the_rehearsal_ends_with_the_check(self):
        """harmonic-forge#2133: a flag left on would let every later line through."""
        import batch_provenance  # noqa: PLC0415
        seen = []

        def boom(*_args):
            seen.append(batch_provenance.REHEARSAL)
            raise RuntimeError("boom")

        self.assertIsNone(hook.directive_problem("PARK H1", SESSION, "1", hook._authorizers()))
        self.assertIs(batch_provenance.REHEARSAL, False)
        with self.assertRaises(RuntimeError):
            hook.directive_problem("PARK H1", SESSION, "1", (boom,))
        self.assertEqual((seen, batch_provenance.REHEARSAL), ([True], False))

    def test_hook_allows_exactly_what_the_authorizer_grants(self):
        kinds_allowed = set()
        for line in self.TABLE:
            with self.subTest(line=line):
                self.stores()
                allowed = self.decide(with_actions(directive(line)))[0] == "allow"
                self.assertEqual(self.files(), [])
                granted = self.written(line)
                self.assertEqual(allowed, granted)
                if granted:
                    kinds_allowed.add(line.split()[0])
        self.assertEqual(kinds_allowed, set(GRANT_WORDS))


class BatchAndTriggerDirectives(DirectiveStores):
    """harmonic-forge#1651 AC1-AC3: BATCH (with or without IMC) and the lane
    triggers are directive lines, each checked by the prompt hook's own parse."""

    def refused(self, line: str, fragment: str, lane: str = "1"):
        with mock.patch.dict(os.environ, {"LANE": lane}):
            verdict, reason = self.decide(with_actions(directive(line)))
        self.assertEqual(verdict, "block", line)
        self.assertIn(fragment, reason)
        self.assertEqual(self.files(), [])

    def test_batch_lines_are_allowed_and_write_nothing(self):
        """AC1 (kill checks 1 and 9)."""
        for line in ("BATCH F1639", "BATCH IMC F1639", "BATCH F1639 IMC F1651",
                     "BATCH IMC F1639 H2615"):
            with self.subTest(line=line):
                self.assertEqual(self.decide(with_actions(directive(line))), ("allow", ""))
                self.assertEqual(self.files(), [])

    def test_the_imc_dry_run_binds_the_lane(self):
        """AC2 (kill check 2): IMC records only in LANE=1; plain BATCH does not care."""
        self.refused("BATCH IMC F1639", "LANE is '2'", lane="2")
        with mock.patch.dict(os.environ, {"LANE": "2"}):
            self.assertEqual(self.decide(with_actions(directive("BATCH F1639"))),
                             ("allow", ""))

    def test_a_line_no_batch_or_imc_authorizer_answers_gets_the_generic_refusal(self):
        """Reforge: the prompt hook gives these no receipt, so the dispatch's own
        refusal naming every kind is the answer."""
        for line in ("BATCH Z1", "batch F1639", "Batch F1639", "BATCH"):
            with self.subTest(line=line):
                self.refused(line, hook.DIRECTIVE_KINDS)

    def test_imc_without_batch_is_imcs_own_refusal(self):
        """AC2 (reforge kill check 3; pass-1 survivor S2)."""
        for line in ("IMC F1639", "BATCH IMC Z1", "BATCH IMC"):
            with self.subTest(line=line):
                self.refused(line, "IMC needs BATCH first")

    def test_a_provenance_refusal_is_batchs_own_receipt(self):
        """AC2 (reforge kill check 2; pass-1 survivor S1)."""
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}):
            verdict, reason = self.decide(with_actions(directive("BATCH F1639")))
        self.assertEqual(verdict, "block")
        self.assertIn("BATCH REFUSED for F1639", reason)
        self.assertIn("CLAUDE_CODE_ENTRYPOINT", reason)

    def test_an_unreadable_projects_toml_is_batchs_own_receipt(self):
        """AC2 (reforge kill check 5b)."""
        with mock.patch.object(batch_auth, "REPO_PREFIXES", {}):
            self.refused("BATCH F1639", "projects.toml could not be read")

    def test_every_imc_key_must_be_recordable(self):
        """AC2/AC3 (reforge kill checks 5, 5a): IMC's own per-key receipt, verbatim."""
        with mock.patch.dict(os.environ, {"LANE": "1"}):
            verdict, reason = self.decide(with_actions(directive("BATCH IMC F1639 K5")))
        self.assertEqual(verdict, "block")
        self.assertIn("IMC REFUSED for K5", reason)
        self.assertIn("cross-account", reason)
        self.assertNotIn("written", reason)  # a dry run never claims a write
        self.assertEqual(self.files(), [])
        with mock.patch("batch_provenance.REHEARSAL", True):
            answer = shorthand.authorize_imc("BATCH IMC F1639 K5", SESSION, "1", dry_run=True)
        self.assertTrue(answer.receipt.startswith(
            "IMC: would check labels and record F1639"), answer.receipt)
        self.assertNotIn("written", answer.receipt)
        self.assertEqual(len(answer.refused), 1)
        self.assertIn(answer.refused[0], answer.receipt)
        # The Stop hook relays that note verbatim, never a rewrite of it.
        self.assertIn(answer.refused[0], reason)
        self.refused("BATCH F1639 imc F1651", "`imc` must be uppercase IMC")

    def test_a_force_reason_mentioning_imc_draws_no_imc_answer(self):
        """Reforge kill check 4: the `batch`/`imc` first-word guard."""
        self.assertEqual(self.decide(with_actions(directive("FORCE F1166: IMC stop ruled"))),
                         ("allow", ""))

    def test_authorize_batch_dry_run_writes_nothing(self):
        """AC1 (reforge kill check 1): the dry run stops before `top_up`."""
        with mock.patch("batch_provenance.REHEARSAL", True):
            answer = shorthand.authorize_batch("BATCH F1639", session_id=SESSION, dry_run=True)
        self.assertIs(answer.ok, True)
        self.assertIn("would authorize F1639", answer.receipt)
        self.assertIsNone(shorthand.authorize_batch("no batch here", dry_run=True))
        self.assertEqual(self.files(), [])

    def test_trigger_lines_are_the_whole_line_only(self):
        """AC3 (kill checks 6, 7, 8)."""
        table = {
            "Fix H1 now": "a Fix line is exactly `Fix <KEY>`",
            "AE H1 please": "a AE line is exactly `AE <KEY>`",
            "Fix H0": "a Fix line is exactly", "Fix H01": "a Fix line is exactly",
            "fix H1": "a Fix line is exactly", "PLAN H1": "a Plan line is exactly",
            "Spec Z1": "a Spec line is exactly", "Implement": "a Implement line is exactly",
            "Blueprint F1": "`Blueprint` is not an operator->lane trigger",
        }
        for line, fragment in table.items():
            with self.subTest(line=line):
                self.refused(line, fragment)

    def test_a_batch_line_in_operator_commands_needs_no_probe(self):
        """Kill check 10: the `_DIRECTIVE_WORDS` exemption covers the new kinds."""
        lines = ["BATCH F1639", "BATCH IMC F1639",
                 *(f"{word} H2615" for word in hook.TRIGGER_WORDS)]
        self.assertEqual(len(lines), 8)  # every trigger word, never a sample
        for line in lines:
            with self.subTest(line=line):
                self.assertEqual(self.decide(with_actions(commands=line)), ("allow", ""))
        for line, fragment in (("BATCH Z1", hook.DIRECTIVE_KINDS),
                               ("IMC F1639", "IMC needs BATCH first")):
            with self.subTest(line=line):
                verdict, reason = self.decide(with_actions(commands=line))
                self.assertEqual(verdict, "block")
                self.assertIn(fragment, reason)
                self.assertIn("own `operator-directive` block", reason)

    def test_punctuation_after_imc_is_still_imcs_refusal(self):
        """Pass 1 survivor 4: `IMC: F1639` gets IMC's own receipt, as typed."""
        self.refused("IMC: F1639", "IMC needs BATCH first")

    def test_a_mixed_case_batch_keyword_still_draws_imcs_receipt(self):
        """Epoch-2 pass 2 survivor 2: the keyword guard folds case."""
        for line in ("batch F1639 IMC F1651", "Batch IMC F1651", "IMC-F1639"):
            with self.subTest(line=line):
                self.refused(line, "IMC needs BATCH first on the same line")

    def test_a_punctuated_keyword_in_operator_commands_is_a_shell_line(self):
        """Post-verdict checks 1 and 2 (R-0381 deletion): only whitespace or the
        line end after a directive word exempts a commands-block line, so every
        punctuated spelling fails closed as an unprobed shell line."""
        for shell in ("BATCH: F1639", "IMC: F1639", "BATCH:tools/report F1639",
                      "fix-perms.sh", "BATCH=F1639 printf hello", "imc.py F1639", "close_all"):
            with self.subTest(shell=shell):
                self.assertIs(hook._DIRECTIVE_WORD_RE.match(shell), None)
                verdict, reason = self.decide(with_actions(commands=shell))
                self.assertEqual(verdict, "block")

    def test_the_imc_label_read_is_skipped_by_design(self):
        """Pins the residual pass 2 named: the dry run stops before the label read,
        so a key whose issue lacks `tooling-exception` passes here (the prompt hook
        still refuses it when typed)."""
        with mock.patch.object(shorthand, "read_issue_labels",
                               side_effect=AssertionError("label read in a dry run")):
            self.assertEqual(self.decide(with_actions(directive("BATCH IMC F1639"))),
                             ("allow", ""))


class DirectiveLinesInCommands(DirectiveStores):
    """Post-verdict finding 1: a directive line in `operator-commands` that the
    prompt hook's own parse accepts as written needs no probe; one it refuses
    is a shell line, and its refusal points at the `operator-directive` block
    and quotes the prompt hook's reason."""

    PARSED = ("FORCE F1166: both passes clean", "FORCE F1166 cluster: one cluster",
              f"FORCE F1166 gate {GATE_ID}: stale receipt",
              "FORCE F1166 reforge 0123456789ab: new approach",
              f"FORCE F1166 route {'a' * 40}: merge", "PARK H2621", "PARK H2621: moved to 3.2",
              "SCAN H open-issues: tune-up", "UI H2615: nav", "close F1639", "close  F1639")
    REFUSED = ("FORCE F9999: x", "FORCE F1166 route abc: x", "force F1166: x", "PARK Z5",
               "  PARK H2621", "SCAN H everything: x", "UI H1 zz: x", "close F0",
               "close F1639 now")

    def commands(self, *lines: str):
        return self.decide(with_actions(commands="\n".join(lines)))

    def test_well_formed_directive_lines_need_no_probe(self):
        for line in self.PARSED:
            with self.subTest(line=line):
                self.assertEqual(self.commands(line), ("allow", ""))
        self.assertEqual(self.commands(*self.PARSED), ("allow", ""))
        self.assertEqual(self.files(), [])

    def test_a_directive_line_does_not_clear_a_shell_line(self):
        verdict, reason = self.commands("PARK H2621", "gh pr merge 1")
        self.assertEqual(verdict, "block")
        self.assertIn("gh pr merge 1", reason)
        self.assertNotIn("`PARK H2621`", reason)

    def test_unparsed_directive_lines_block_with_the_prompt_hooks_reason(self):
        for line in self.REFUSED:
            with self.subTest(line=line):
                verdict, reason = self.commands(line)
                self.assertEqual(verdict, "block")
                self.assertIn("own `operator-directive` block", reason)
                self.assertIn("the prompt hook would refuse it", reason)

    def test_shell_shape_is_never_exempted(self):
        """A parsed directive with a metacharacter or an `&&` tail is a shell line."""
        for line in ("PARK H2621: x && ls", "FORCE F1166: x && ls", "close F1639 && ls",
                     "UI H2615: nav (old)", "FORCE F1166: it's done", "PARK H2621; ls"):
            with self.subTest(line=line):
                verdict, reason = self.commands(line)
                self.assertEqual(verdict, "block")
                self.assertIn("own `operator-directive` block", reason)

    def test_unloadable_authorizers_exempt_nothing(self):
        with mock.patch.dict(sys.modules, {"expand_lane_shorthand": None}):
            verdict, reason = self.commands("PARK H2621")
        self.assertEqual(verdict, "block")
        self.assertIn("no Bash call this turn", reason)


class NullTextItem(Decide):
    def test_a_null_text_item_never_unblocks_an_unprobed_command(self):
        """A text item with `text: null` in an earlier record once raised, and the
        hook's catch-all then allowed the turn."""
        transcript = Transcript(self.tmp)
        transcript.entries.append({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "note"}, {"type": "text", "text": None}]}})
        path = transcript.say(block("git status"))
        self.assertEqual(self.decide(path)[0], "block")


class MalformedRecords(Decide):
    """Post-verdict read 2: no malformed earlier record lets an unprobed command through."""

    def check(self, raw: str):
        transcript = Transcript(self.tmp)
        path = transcript.say(block("git status"))
        lines = Path(path).read_text().splitlines()
        lines.insert(1, raw)
        Path(path).write_text("\n".join(lines) + "\n")
        self.assertEqual(self.decide(path)[0], "block")

    def test_non_object_assistant_message(self):
        self.check(json.dumps({"type": "assistant", "message": ["unexpected"]}))

    def test_non_object_user_message(self):
        self.check(json.dumps({"type": "user", "message": ["unexpected"]}))

    def test_json_too_deep_to_decode(self):
        self.check("[" * 12000 + "]" * 12000)


class CommandsRecordSelection(Decide):
    """harmonic-forge#1418 sticky-wicket PATCH: the commands block is read
    from this turn's final main-thread text, `turn_texts`' last record (it
    was `last_assistant_text` after #1639's finding 4), because the probes it
    is checked against are this turn's."""

    def test_the_commands_text_is_the_turns_final_text(self):
        path = self.t.say("No actions here.")
        with mock.patch.object(hook, "turn_texts",
                               return_value=["No actions here.", block("git status")]):
            verdict, reason = self.decide(path)
        self.assertEqual(verdict, "block")
        self.assertIn("git status", reason)

    def test_forty_tool_records_after_the_text_still_read(self):
        """The final text is found past the 40-record tail of
        `last_assistant_text`, so its unprobed command still blocks."""
        self.t.say(block("git status"))
        for _ in range(40):
            self.t.bash("true")
        verdict, reason = self.decide(self.t.write())
        self.assertEqual(verdict, "block")
        self.assertIn("git status", reason)

    def test_a_newest_sidechain_text_is_not_the_commands_text(self):
        self.t.say("ok")
        self.t.entries.append({"type": "assistant", "isSidechain": True, "message": {
            "content": [{"type": "text", "text": block("git status")}]}})
        self.assertEqual(self.decide(self.t.write())[0], "allow")

    def tick_after_a_probed_commands_turn(self) -> Transcript:
        """A prompt, a turn that probed its command and handed it over under
        YOUR NEXT ACTIONS, then a belt tick record starting a new turn."""
        line = "python3 tools/gh/preclose_check.py --gate F1418"
        t = self.fresh()
        t.entries = [{"type": "user", "message": {"content": "close F1417"}}]
        t.bash(line)
        t.say(block(line))
        t.entries.append({"type": "user", "message": {
            "content": "<task-notification>monitor event</task-notification>"}})
        return t

    def test_a_dot_tick_after_a_probed_commands_turn_allows(self):
        t = self.tick_after_a_probed_commands_turn()
        self.assertEqual(self.decide(t.say("·")), ("allow", ""))

    def test_a_textless_tick_after_a_probed_commands_turn_allows(self):
        t = self.tick_after_a_probed_commands_turn()
        self.assertEqual(self.decide(t.write()), ("allow", ""))

    def test_a_shell_line_gets_no_directive_hint(self):
        self.assertNotIn("operator-directive",
                         self.decide(self.t.say(block("gh pr merge 1")))[1])


class BatchRepeatedKeys(Decide):
    """harmonic-forge#1904 (a): a BATCH line or span naming a key twice."""

    def refused(self, text: str, corrected: str):
        verdict, reason = self.decide(self.fresh().say(text))
        self.assertEqual(verdict, "block")
        self.assertIn(f"hand over `{corrected}`", reason)

    def passes(self, text: str):
        self.assertEqual(self.decide(self.fresh().say(text)), ("allow", ""))

    def test_ac1_imc_repeat_in_prose_without_next_actions(self):
        self.refused("Two options.\nBATCH F1840 IMC F1840\n", "BATCH IMC F1840")

    def test_ac1_f1845_form_in_an_operator_commands_block(self):
        line = "BATCH F1845,F1846,F1847 IMC F1845,F1846,F1847"
        self.t.bash(line)
        verdict, reason = self.decide(self.t.say(block(line)))
        self.assertEqual(verdict, "block")
        self.assertIn("hand over `BATCH IMC F1845,F1846,F1847`", reason)

    def test_ac1_a_key_repeated_before_imc(self):
        self.refused("BATCH F874,F874 IMC F892\n", "BATCH F874 IMC F892")

    def test_ac2_lines_with_no_repeated_key_pass(self):
        for line in ("BATCH IMC F1845,F1846", "BATCH F874 IMC F892,F893", "BATCH F874,F875"):
            with self.subTest(line=line):
                self.passes(f"Hand over:\n{line}\n")

    def test_ac4_a_mid_sentence_batch_outside_a_span_is_not_scanned(self):
        self.passes("We could hand over BATCH F1 IMC F1 here, but will not.\n")

    def test_a_longer_word_starting_with_batch_is_not_a_batch_line(self):
        """harmonic-forge#1904 sticky-wicket PATCH (pass-2 survivor 1): the
        word boundary after `BATCH` is load-bearing; a span or line opening
        with `BATCHED`/`BATCHES` is no BATCH line."""
        for text in ("see `BATCHED F1840 F1840` here\n", "BATCHES F1 F1\n"):
            with self.subTest(text=text):
                self.passes(text)

    def test_span_the_verbatim_0637_line_is_refused(self):
        self.refused("rated Tier deep. The other option, `BATCH F1840 IMC F1840`, would "
                     "skip that review.\n", "BATCH IMC F1840")

    def test_span_double_backticks_are_refused(self):
        self.refused("use ``BATCH F1840 IMC F1840`` now\n", "BATCH IMC F1840")

    def test_span_keys_are_read_from_the_span_only(self):
        self.passes("Hand over `BATCH F1840`, then F1840 closes after review.\n")

    def test_span_nested_and_unclosed_are_not_scanned(self):
        for text in ("`` `BATCH F1 IMC F1` ``\n", "``` `` `BATCH F1 IMC F1` `` ```\n",
                     "see `BATCH F1 IMC F1 here\n"):
            with self.subTest(text=text):
                self.passes(text)

    def test_span_with_no_repeated_key_passes(self):
        self.passes("use `BATCH F874 IMC F892,F893` \n")

    def test_a_span_inside_a_fenced_block_is_not_scanned(self):
        self.passes("```\necho `BATCH F1 IMC F1`\n```\n")

    def test_an_unloadable_parse_refuses_a_batch_line(self):
        with mock.patch.dict(sys.modules, {"expand_lane_shorthand": None}):
            verdict, reason = self.decide(self.t.say("BATCH F874 IMC F892\n"))
        self.assertEqual(verdict, "block")
        self.assertIn("could not load", reason)

    def test_a_line_start_triple_backtick_span_is_no_fence(self):
        """Pass-1 survivor 1: a backtick fence's info string cannot hold a
        backtick (CommonMark), so a line opening with ```x``` is an inline
        span and the spans after it are still scanned."""
        self.refused("```BATCH F1840 IMC F1840```\n", "BATCH IMC F1840")
        self.refused("```x```\nThe other option, `BATCH F1840 IMC F1840`, skips review.\n",
                     "BATCH IMC F1840")

    def test_a_textless_turn_does_not_rescan_an_earlier_turn(self):
        """Pass-1 survivor 2: only this turn's main-thread final text is scanned."""
        self.t.say("Refused as `BATCH F1840 IMC F1840`; rewritten.")
        self.t.entries.append({"type": "user", "message": {"content": "tick"}})
        self.t.bash("true")
        self.assertEqual(self.decide(self.t.write()), ("allow", ""))
        t = self.fresh()
        t.say("ok")
        t.entries.append({"type": "assistant", "isSidechain": True, "message": {
            "content": [{"type": "text", "text": "BATCH F1840 IMC F1840"}]}})
        self.assertEqual(self.decide(t.write()), ("allow", ""))

    def test_a_repeated_key_is_named_with_a_commands_refusal(self):
        """Pass-1 survivor 3: the shape and unprobed-command refusals keep the repeat."""
        for text, other in ((block("gh pr merge 1") + "\nBATCH F1840 IMC F1840\n",
                             "gh pr merge 1"),
                            ("## YOUR NEXT ACTIONS\nBATCH F1840 IMC F1840\n",
                             "exactly one `operator-commands` block")):
            with self.subTest(other=other):
                verdict, reason = self.decide(self.fresh().say(text))
                self.assertEqual(verdict, "block")
                self.assertIn(other, reason)
                self.assertIn("hand over `BATCH IMC F1840`", reason)

    def test_span_closing_run_must_match_the_opener_exactly(self):
        """Pass-1 survivor 5: a closing run longer than the opener closes nothing."""
        self.passes("see `BATCH F1 IMC F1`` here\n")

    def test_keys_without_a_repo_prefix_are_not_counted(self):
        """Pass-1 survivor 6: only `_valid_prefixes()` letters are keys."""
        self.passes("BATCH F1840 then Q4, Q4\n")
        self.refused("BATCH H767,H767\n", "BATCH H767")

    def test_the_correction_lists_each_imc_key_once(self):
        """Pass-1 survivor 7."""
        self.refused("BATCH IMC F1845,F1845\n", "BATCH IMC F1845")


class BatchRepeatedKeysInDirectives(DirectiveStores):
    """harmonic-forge#1904 (a): a directive body in any text record of the turn."""

    def test_ac1_a_directive_body_in_an_earlier_record(self):
        t = Transcript(Path(tempfile.mkdtemp(dir=self.tmp)))
        t.say("Here.\n" + directive("BATCH F1840 IMC F1840"))
        path = t.bash("true").say("All done.")
        verdict, reason = hook.decide({"transcript_path": path, "session_id": SESSION})
        self.assertEqual(verdict, "block")
        self.assertIn("hand over `BATCH IMC F1840`", reason)

    def test_a_directive_repeat_is_named_when_the_final_text_is_empty(self):
        """Pass-1 survivor 4: the `if not text:` return keeps the repeat."""
        t = Transcript(Path(tempfile.mkdtemp(dir=self.tmp)))
        t.say("Here.\n" + directive("BATCH F1840 IMC F1840"))
        t.entries.append({"type": "assistant", "message": {"content": ""}})
        verdict, reason = hook.decide({"transcript_path": t.write(), "session_id": SESSION})
        self.assertEqual(verdict, "block")
        self.assertIn("hand over `BATCH IMC F1840`", reason)

    def test_a_repeated_key_is_named_with_a_directive_refusal(self):
        """Pass-1 survivor 3: both directive branches keep the repeat."""
        bad, repeat = directive("FORCE F9999: x"), "BATCH F1840 IMC F1840\n"
        for text in (with_actions(bad) + repeat, "## YOUR NEXT ACTIONS\n" + bad + repeat):
            with self.subTest(text=text):
                verdict, reason = self.decide(text)
                self.assertEqual(verdict, "block")
                self.assertIn("FORCE F9999: x", reason)
                self.assertIn("hand over `BATCH IMC F1840`", reason)


class BangPrompters(Decide):
    """harmonic-forge#1904 (b): a `!` line that prompts has no TTY."""

    SUDO = "! sudo /usr/local/libexec/hrse-gate grant --issue 1"

    def verdict(self, line: str, probe: bool = True, tail: str = ""):
        t = self.fresh()
        if probe:
            t.bash(line)
        return self.decide(t.say(block(line) + tail))

    def test_ac3_bang_sudo_is_refused_even_when_probed(self):
        verdict, reason = self.verdict(self.SUDO)
        self.assertEqual(verdict, "block")
        self.assertIn("no TTY, so `sudo` cannot prompt", reason)

    def test_ac3_bang_sudo_by_path_is_refused(self):
        verdict, reason = self.verdict("! /usr/bin/sudo zypper install x")
        self.assertEqual(verdict, "block")
        self.assertIn("no TTY", reason)

    def test_ac3_bang_sudo_is_refused_on_a_question_turn(self):
        verdict, reason = self.verdict(self.SUDO, probe=False,
                                       tail="\n## DECISIONS NEEDED\n1. Should I merge it?\n")
        self.assertEqual(verdict, "block")
        self.assertIn("no TTY", reason)

    def test_ac3_other_prompters_and_parts(self):
        for line in ("! passwd", "! su -", "! read x", "! MODE=1 sudo ls",
                     "! git status && sudo ls"):
            with self.subTest(line=line):
                self.assertIn("no TTY", self.verdict(line)[1])

    def test_ac3_the_same_line_without_bang_is_not_refused_by_this_check(self):
        line = self.SUDO[2:]
        self.assertEqual(self.verdict(line), ("allow", ""))
        self.assertNotIn("no TTY", self.verdict(line, probe=False)[1])

    def test_ac3_bang_git_status_passes(self):
        self.assertEqual(self.verdict("! git status"), ("allow", ""))


class GrantWritesDryRun(unittest.TestCase):
    """The dry-run stop sits inside each write function, after its own checks
    and before any lock, mkdir or prune (pitch change 1)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def empty(self):
        self.assertEqual(list(self.root.rglob("*")), [])

    def test_force(self):
        with mock.patch.object(force_grant, "FORCE_STATE_DIR", self.root / "f"):
            grant = force_grant.write_pending("F1", "o/r", 1, HEAD, "x", SESSION, "FORCE F1: x",
                                              dry_run=True)
            self.assertEqual(grant["status"], "pending")
            with self.assertRaises(UnicodeEncodeError):
                force_grant.write_pending("F1", "o/r", 1, HEAD, "\ud800", SESSION, "l",
                                          dry_run=True)
        self.empty()

    def test_park(self):
        with mock.patch.object(park_grant, "PARK_STATE_DIR", self.root / "p"):
            self.assertEqual(park_grant.write("H1", SESSION, "PARK H1", dry_run=True)["key"], "H1")
            with self.assertRaises(ValueError):
                park_grant.write("H1", "bad session", "PARK H1", dry_run=True)
        self.empty()

    def test_scan(self):
        with mock.patch.object(scan_grant, "SCAN_STATE_DIR", self.root / "s"):
            grant = scan_grant.write("H", "open-issues", SESSION, "SCAN H open-issues: x", "x",
                                     dry_run=True)
            self.assertEqual(grant["scope"], "open-issues")
            with self.assertRaises(ValueError):
                scan_grant.write("H", "everything", SESSION, "l", "x", dry_run=True)
        self.empty()

    def test_ui_drop(self):
        """`UI <KEY> drop`'s write is the drop itself: a dry run keeps the grant."""
        with mock.patch.object(ui_grant, "UI_STATE_DIR", self.root / "u"), \
                mock.patch.object(ui_grant, "drop_pending") as drop, \
                mock.patch.object(shorthand, "_provenance_refusal", return_value=None):
            result = shorthand.authorize_ui("UI H2615 drop", SESSION, "1", dry_run=True)
        self.assertTrue(result.ok, result.receipt)
        drop.assert_not_called()
        self.empty()

    def test_ui(self):
        with mock.patch.object(ui_grant, "UI_STATE_DIR", self.root / "u"):
            entry, replaced = ui_grant.write_pending("H1", "o/r", 1, "plan", None, "x", SESSION,
                                                     "UI H1: x", dry_run=True)
            self.assertEqual((entry["mode"], replaced), ("plan", None))
            with self.assertRaises(ValueError):
                ui_grant.write_pending("H1", "o/r", 1, "nope", None, "x", SESSION, "l",
                                       dry_run=True)
        self.empty()

    def test_authorizer_dry_run_is_typed_and_silent_when_not_its_kind(self):
        self.assertIsNone(shorthand.authorize_park("git status", SESSION, "1", dry_run=True))
        refused = shorthand.authorize_park("PARK Z5", SESSION, "1", dry_run=True)
        self.assertIsInstance(refused, shorthand.DryRun)
        self.assertFalse(refused.ok)
        self.assertIn("no repo prefix", refused.receipt)


class ForceNeedsProbe(DirectiveStores):
    """harmonic-forge#1974: a FORCE line is handed over only after a matching
    `--force-probe` ran this turn. Each case builds a real transcript."""

    SHA = "0123456789abcdef0123456789abcdef01234567"
    PROBE = "python3 tools/gh/preclose_check.py --repo vitalharmony/harmonic-forge --issue 1166 --force-probe"

    def run_turn(self, text: str, *calls: dict):
        transcript = Transcript(Path(tempfile.mkdtemp(dir=self.tmp)))
        for call in calls:
            transcript.bash(self.PROBE, **call)
        return hook.decide({"transcript_path": transcript.say(text), "session_id": SESSION})

    def forms(self, line: str):
        return {"directive": with_actions(directive(line)),
                "commands": with_actions(commands=line),
                "question": with_actions(directive(line)) + "\nWhich do you want?\n"}

    def test_no_probe_is_refused_in_each_block_kind(self):
        for kind, text in self.forms("FORCE F1166: both passes clean").items():
            with self.subTest(kind=kind):
                verdict, reason = self.run_turn(text)
                self.assertEqual(verdict, "block")
                self.assertIn("--force-probe", reason)
                self.assertIn("vitalharmony/harmonic-forge --issue 1166", reason)

    def test_a_matching_probe_allows(self):
        for kind, text in self.forms("FORCE F1166: both passes clean").items():
            with self.subTest(kind=kind):
                self.assertEqual(
                    self.run_turn(text, {"output": probe_line(1166, "plain")}), ("allow", ""))

    def loose_forms(self, line: str):
        """harmonic-forge#1449: a FORCE line outside both block kinds."""
        return {"bare": f"Type this:\n\n{line}\n",
                "fence": f"Type this:\n\n```\n{line}\n```\n",
                "list fence": f"1. Type this:\n\n   ```\n   {line}\n   ```\n",
                "marker fence": f"1. ```\n   {line}\n   ```\n",
                "bullet fence": f"- ```\n  {line}\n  ```\n",
                "after a marker fence": f"- ```\n  x\n  ```\n\nType `{line}` next.\n",
                "marker inside a fence": f"```\n- ```\n```\n\nType `{line}` next.\n",
                "shallow line": f"   ```\n {line}\n   ```\n",
                "question": f"Type `{line}`.\nWhich do you want?\n",
                "span": f"Type `{line}` next.\n"}

    def test_no_probe_is_refused_outside_the_blocks(self):
        for kind, text in self.loose_forms("FORCE F1166: both passes clean").items():
            with self.subTest(kind=kind):
                verdict, reason = self.run_turn(text)
                self.assertEqual(verdict, "block")
                self.assertIn("vitalharmony/harmonic-forge --issue 1166", reason)

    def test_a_matching_probe_allows_outside_the_blocks(self):
        for kind, text in self.loose_forms("FORCE F1166: both passes clean").items():
            with self.subTest(kind=kind):
                self.assertEqual(
                    self.run_turn(text, {"output": probe_line(1166, "plain")}), ("allow", ""))

    def test_a_placeholder_reason_is_an_example_only_outside_the_blocks(self):
        line = "FORCE F1166: <reason>"
        for kind, text in self.loose_forms(line).items():
            with self.subTest(kind=kind):
                self.assertEqual(self.run_turn(text), ("allow", ""))
        for kind, text in self.forms(line).items():
            with self.subTest(kind=kind):
                self.assertEqual(self.run_turn(text)[0], "block")

    def test_a_reason_that_only_holds_or_ends_in_angle_brackets_is_no_placeholder(self):
        for reason in ("second pass clean, see: <https://github.com/x/y/issues/1>",
                       "<https://github.com/x/y/issues/1>", "ruling: <Q37>", "fix <Foo> now",
                       "ruled in <Q37>", "<Q37> ruling, second pass clean"):
            for kind, text in self.loose_forms(f"FORCE F1166: {reason}").items():
                with self.subTest(reason=reason, kind=kind):
                    self.assertEqual(self.run_turn(text)[0], "block")

    def test_a_line_the_prompt_hook_refuses_is_allowed_outside_the_blocks(self):
        for kind, text in self.loose_forms("FORCE F9999: no receipt").items():
            with self.subTest(kind=kind):
                self.assertEqual(self.run_turn(text), ("allow", ""))
        with mock.patch.dict(os.environ):
            del os.environ["LANE"]
            for kind, text in self.loose_forms("FORCE F1166: both passes clean").items():
                with self.subTest(kind=kind, lane=None):
                    self.assertEqual(self.run_turn(text), ("allow", ""))

    def test_an_earlier_text_is_checked_outside_the_blocks(self):
        for kind, text in self.loose_forms("FORCE F1166: both passes clean").items():
            transcript = Transcript(Path(tempfile.mkdtemp(dir=self.tmp)))
            transcript.entries.append({"type": "assistant", "message": {"content": [
                {"type": "text", "text": text}]}})
            with self.subTest(kind=kind):
                self.assertEqual(hook.decide({"transcript_path": transcript.say("·"),
                                              "session_id": SESSION})[0], "block")

    def test_an_indented_line_or_a_mode_with_no_probe_is_allowed_outside_the_blocks(self):
        for text in ("Type this:\n\n  FORCE F1166: both passes clean\n",
                     "Type this:\n\n```\n  FORCE F1166: both passes clean\n```\n",
                     "1. A\n\n   ```\n   x\n   ```\n\n   FORCE F1166: both passes clean\n",
                     *self.loose_forms(f"FORCE F1166 route {self.SHA}: merge it").values()):
            with self.subTest(text=text):
                self.assertEqual(self.run_turn(text), ("allow", ""))

    def test_a_probe_that_does_not_match_is_refused(self):
        text = with_actions(directive("FORCE F1166: both passes clean"))
        for name, call in {
                "errored": {"output": probe_line(1166, "plain"), "error": True},
                "background": {"output": probe_line(1166, "plain"), "background": True},
                "other issue": {"output": probe_line(1164, "plain")},
                "other repo": {"output": probe_line(1166, "plain", "vitalharmony/hrse")},
                "reforge mode": {"output": probe_line(1166, "reforge")},
                "cluster mode": {"output": probe_line(1166, "cluster")},
                "no accept line": {"output": "preclose-check: force-probe: "
                                   "vitalharmony/harmonic-forge#1166 plain: refused"},
        }.items():
            with self.subTest(probe=name):
                self.assertEqual(self.run_turn(text, call)[0], "block")

    def test_each_mode_needs_its_own_probe(self):
        for line, mode in ((f"FORCE F1166 reforge {self.SHA[:12]}: new approach", "reforge"),
                           ("FORCE F1166 cluster: one cluster", "cluster")):
            text = with_actions(directive(line))
            with self.subTest(mode=mode):
                self.assertEqual(self.run_turn(text, {"output": probe_line(1166, "plain")})[0],
                                 "block")
                self.assertEqual(self.run_turn(text, {"output": probe_line(1166, mode)}),
                                 ("allow", ""))

    def test_a_rebase_line_needs_an_accepting_probe(self):
        text = with_actions(directive(f"FORCE F1166 rebase {self.SHA}: hand-resolved"))
        no_need = "preclose-check: force-probe: vitalharmony/harmonic-forge#1166 rebase: " \
                  "no FORCE line needed"
        self.assertEqual(self.run_turn(text, {"output": no_need})[0], "block")
        self.assertEqual(self.run_turn(text, {"output": probe_line(1166, "rebase")}),
                         ("allow", ""))

    def test_modes_with_no_probe_behave_as_before(self):
        for line in (f"FORCE F1166 route {self.SHA}: merge it",
                     f"FORCE F1166 gate {GATE_ID}: stale receipt"):
            with self.subTest(line=line):
                self.assertEqual(self.run_turn(with_actions(directive(line))), ("allow", ""))

    def test_other_directives_are_unchanged(self):
        for line in ("PARK H2621", "SCAN H open-issues: tune-up", "UI H2615: nav", "close F1639"):
            with self.subTest(line=line):
                self.assertEqual(self.run_turn(with_actions(directive(line))), ("allow", ""))

    def test_an_earlier_text_of_the_turn_is_checked(self):
        transcript = Transcript(Path(tempfile.mkdtemp(dir=self.tmp)))
        transcript.entries.append({"type": "assistant", "message": {"content": [
            {"type": "text", "text": with_actions(directive("FORCE F1166: x"))}]}})
        verdict, _reason = hook.decide({"transcript_path": transcript.say("·"),
                                        "session_id": SESSION})
        self.assertEqual(verdict, "block")

    def test_a_turn_without_a_force_line_never_reads_output(self):
        with mock.patch.object(hook, "scan_turn", wraps=hook.scan_turn) as scan:
            self.run_turn(with_actions(directive("PARK H2621")))
        for call in scan.call_args_list:
            self.assertFalse(call.kwargs.get("with_output"))

    def test_a_truncated_scan_does_not_refuse(self):
        with mock.patch.object(hook, "scan_turn", return_value=([], True)):
            self.assertEqual(self.run_turn(with_actions(directive("FORCE F1166: x"))),
                             ("allow", ""))


class ScanTurnWithOutput(unittest.TestCase):
    def test_with_output_returns_command_and_result_text_only_for_kept_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Transcript(Path(tmp))
            transcript.bash("a", output="out-a").bash("b", error=True, output="out-b")
            transcript.bash("c", background=True, output="out-c")
            path = transcript.say("done")
            self.assertEqual(backstop.scan_turn(path, drop_background=True, require_result=True,
                                                with_output=True)[0], [("a", "out-a")])
            self.assertEqual(backstop.scan_turn(path, drop_background=True,
                                                require_result=True)[0][0][0], "a")


if __name__ == "__main__":
    unittest.main()
