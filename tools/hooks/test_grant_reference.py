#!/usr/bin/env python3
"""Tests for grant_reference.py (harmonic-forge#1775)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import expand_lane_shorthand as els  # noqa: E402
import grant_reference as gr  # noqa: E402

ROOT = HERE.parents[1]
SHORTHAND = ROOT / "rules" / "lane-shorthand.md"
CAP = 10000

#: One first line per keyword, and the section(s) each must return.
LINES = {
    "BATCH F1775, F1776": ["BATCH"],
    "BATCH F874 IMC F892, F893": ["BATCH", "IMC"],
    "FORCE F1765: the panel was cross-family": ["FORCE"],
    "PARK F1: test": ["PARK"],
    "SCAN H open-issues: product tune-up": ["SCAN"],
    "UI H2615: replaces the header": ["UI"],
}


def _heading(key: str) -> str:
    return next(line for line in SHORTHAND.read_text(encoding="utf-8").splitlines()
                if line.startswith(f"## `{key}`"))


class ShorthandKeepsTheGrammar(unittest.TestCase):
    """AC2: every named directive still has its Meaning in the always-loaded file."""

    def test_named_directives_gloss_every_keyword(self):
        directives = els.parse_named_directives(SHORTHAND.read_text(encoding="utf-8"))
        for key in ("EOQ", "NOW", "BATCH", "IMC", "FORCE", "PARK", "SCAN", "UI"):
            with self.subTest(key=key):
                self.assertTrue(directives.get(key), f"{key} has no Meaning paragraph")

    def test_each_grant_section_points_at_its_reference(self):
        text = SHORTHAND.read_text(encoding="utf-8")
        for key in ("BATCH", "IMC", "FORCE", "PARK", "SCAN", "UI"):
            with self.subTest(key=key):
                self.assertIn(f"Mechanism: `rules/lane-tooling-reference.md` § `{key}`, "
                              "returned when you type the line.", text)


class FirstLineReturnsItsSection(unittest.TestCase):
    """AC3: a first line for each keyword returns that section, under the cap."""

    def test_each_keyword_returns_its_section(self):
        for line, keys in LINES.items():
            with self.subTest(line=line):
                context = gr.build_context(line + "\nmore text on line 2")
                self.assertLess(len(context), CAP)
                self.assertLess(len(context), gr.BUDGET)
                for key in keys:
                    self.assertIn(_heading(key), context)
                for other in {"BATCH", "IMC", "FORCE", "PARK", "SCAN", "UI"} - set(keys):
                    self.assertNotIn(_heading(other), context)

    def test_park_returns_its_r_span(self):
        context = gr.build_context("PARK F1: test")
        self.assertIn("<!-- R-0421 -->", context)
        self.assertIn("park_grant.py", context)

    def test_batch_then_imc_order_and_spans(self):
        context = gr.build_context("BATCH F874 IMC F892, F893")
        self.assertLess(context.index(_heading("BATCH")), context.index(_heading("IMC")))
        for rid in ("R-0341", "R-0342", "R-0384"):
            self.assertIn(f"<!-- {rid} -->", context)

    def test_ui_drop_line_returns_ui(self):
        self.assertIn(_heading("UI"), gr.build_context("UI H2615 drop"))

    def test_first_non_blank_line_is_the_first_line(self):
        self.assertIn(_heading("PARK"), gr.build_context("\n\nPARK F1: test"))

    def test_hook_prints_additional_context_and_exits_zero(self):
        with tempfile.TemporaryDirectory() as home:
            env = {**os.environ, "HOME": home, "LANE": "1"}
            result = subprocess.run(
                [sys.executable, str(HERE / "grant_reference.py")],
                input=json.dumps({"prompt": "PARK F1: test", "session_id": "probe"}),
                capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            out = json.loads(result.stdout)["hookSpecificOutput"]
            self.assertEqual(out["hookEventName"], "UserPromptSubmit")
            self.assertIn(_heading("PARK"), out["additionalContext"])
            self.assertLess(len(out["additionalContext"]), CAP)
            self.assertEqual(os.listdir(home), [], "the hook wrote under HOME")


class OtherPromptsReturnNothing(unittest.TestCase):
    """AC4: no keyword, a keyword on line 2, lowercase prose, indented or quoted."""

    def test_nothing_returned(self):
        for prompt in ("Implement F1775", "what is next?",
                       "Please look at this\nPARK F1: test",
                       "first line\nFORCE F1765: reason",
                       "batch F1775, F1776 when ready", "force F1765: lowercase",
                       "  PARK F1: test", "> FORCE F1765: quoted",
                       "the BATCH F1775 line", "BATCH with no keys", "",
                       "```\nBATCH F1775\n```"):
            with self.subTest(prompt=prompt):
                self.assertEqual(gr.build_context(prompt), "")

    def test_hook_prints_nothing_for_line_two(self):
        result = subprocess.run(
            [sys.executable, str(HERE / "grant_reference.py")],
            input=json.dumps({"prompt": "hello\nPARK F1: test"}),
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")


class MissingReferenceFailsSoft(unittest.TestCase):
    """AC5: an absent reference file names itself and the grant is unaffected."""

    def test_absent_file_returns_the_unavailable_line(self):
        missing = Path(tempfile.mkdtemp()) / "absent.md"
        context = gr.build_context("BATCH F1775", reference_path=missing)
        self.assertIn("BATCH mechanism text unavailable (rules/lane-tooling-reference.md: ", context)

    def test_absent_file_hook_exits_zero(self):
        missing = Path(tempfile.mkdtemp()) / "absent.md"
        with mock.patch.object(gr, "REFERENCE_PATH", missing), \
             mock.patch.object(sys, "stdin", _Stdin({"prompt": "BATCH F1775"})), \
             mock.patch("builtins.print") as printed:
            gr.main()
        context = json.loads(printed.call_args.args[0])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("BATCH mechanism text unavailable", context)

    def test_missing_section_names_it(self):
        path = Path(tempfile.mkdtemp()) / "ref.md"
        path.write_text("# ref\n\n## `BATCH` — x\n\nbody\n", encoding="utf-8")
        context = gr.build_context("BATCH F874 IMC F892", reference_path=path)
        self.assertIn("body", context)
        self.assertIn("IMC mechanism text unavailable (rules/lane-tooling-reference.md: "
                      "no ## `IMC` section)", context)

    def test_the_grant_is_still_written(self):
        import batch_auth as ba  # noqa: PLC0415
        missing = Path(tempfile.mkdtemp()) / "absent.md"
        state = Path(tempfile.mkdtemp()) / "state.json"
        with mock.patch.object(gr, "REFERENCE_PATH", missing), \
             mock.patch.object(ba, "STATE_PATH", state):
            gr.build_context("BATCH F1775")
            receipt = els.authorize_batch("BATCH F1775", state_path=state)
        self.assertIn("authorized F1775", receipt)
        self.assertIn("F1775", json.loads(state.read_text()))


class Budget(unittest.TestCase):
    """A section that does not fit becomes one line naming the file and heading."""

    def test_oversize_imc_section_is_named_not_included(self):
        path = Path(tempfile.mkdtemp()) / "ref.md"
        path.write_text("## `BATCH` — batch heading\n\n" + "b" * 6000 + "\n\n"
                        "## `IMC` — imc heading\n\n" + "i" * 6000 + "\n", encoding="utf-8")
        context = gr.build_context("BATCH F874 IMC F892", reference_path=path)
        self.assertLess(len(context), gr.BUDGET)
        self.assertIn("b" * 6000, context)
        self.assertNotIn("i" * 100, context)
        self.assertIn("IMC mechanism text cut for size", context)
        self.assertIn("rules/lane-tooling-reference.md § `IMC` — imc heading", context)

    def test_real_sections_fit_together(self):
        context = gr.build_context("BATCH F874 IMC F892, F893")
        self.assertNotIn("cut for size", context)


class NeverRaises(unittest.TestCase):
    def test_bad_payloads_print_nothing(self):
        for raw in ("not json", "[]", json.dumps({"prompt": 3}), json.dumps({})):
            with self.subTest(raw=raw), mock.patch.object(sys, "stdin", _StdinRaw(raw)), \
                 mock.patch("builtins.print") as printed:
                gr.main()
            printed.assert_not_called()

    def test_recognizer_failure_prints_nothing(self):
        with mock.patch.object(gr, "_recognizers", side_effect=ImportError("gone")), \
             mock.patch.object(sys, "stdin", _Stdin({"prompt": "PARK F1: test"})), \
             mock.patch("builtins.print") as printed:
            gr.main()
        printed.assert_not_called()


class _StdinRaw:
    def __init__(self, raw: str):
        self.raw = raw

    def read(self, *_args):
        raw, self.raw = self.raw, ""
        return raw


def _Stdin(payload: dict) -> _StdinRaw:  # noqa: N802
    return _StdinRaw(json.dumps(payload))


if __name__ == "__main__":
    unittest.main()
