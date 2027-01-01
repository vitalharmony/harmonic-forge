#!/usr/bin/env python3
"""Tests for grant_reference.py (harmonic-forge#1775)."""
import builtins
import contextlib
import io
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
import expand_lane_shorthand as els
import grant_reference as gr

ROOT = HERE.parents[1]
SHORTHAND = ROOT / "rules" / "lane-shorthand.md"
REFERENCE = ROOT / "rules" / "lane-tooling-reference.md"
CAP = 10000

#: A session id and LANE every authorizer accepts.
SID, LANE = "probe-session", "1"
#: A route FORCE binds the typed head, so its dry run needs no preclose receipt.
FORCE_LINE = "FORCE F1765 route " + "a" * 40 + ": the panel was cross-family"
KEYS = ("BATCH", "IMC", "FORCE", "PARK", "RESUME", "SCAN", "UI")

#: One first line per keyword, and the section(s) each must return.
LINES = {
    "BATCH F1775, F1776": ["BATCH"],
    "BATCH F874 IMC F892, F893": ["BATCH", "IMC"],
    FORCE_LINE: ["FORCE"],
    "PARK F1: test": ["PARK"],
    "RESUME F": ["RESUME"],
    "SCAN H open-issues: product tune-up": ["SCAN"],
    "UI H2615: replaces the header": ["UI"],
}


def _heading(key: str) -> str:
    return next(line for line in SHORTHAND.read_text(encoding="utf-8").splitlines()
                if line.startswith(f"## `{key}`"))


def _section(key: str) -> str:
    """The whole reference section for `key`, heading and body (round-2
    survivor 3: a heading alone is not the section). Cut from the raw file by
    plain string search, never by `gr._sections`, so a parser regression that
    truncates a section cannot also truncate the expected text (post-verdict
    survivor 1). The live reference has no fenced blocks, which this asserts."""
    text = REFERENCE.read_text(encoding="utf-8")
    assert "```" not in text and "~~~" not in text, "the oracle assumes no fences"
    start = text.index(f"\n## `{key}`") + 1
    end = text.find("\n## ", start)
    section = text[start:end if end != -1 else len(text)].strip()
    assert section.partition("\n")[2].strip(), f"{key} section has no body"
    return section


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


class ShorthandKeepsTheGrammar(unittest.TestCase):
    """AC2: every named directive still has its Meaning in the always-loaded file."""

    def test_named_directives_gloss_every_keyword(self):
        directives = els.parse_named_directives(SHORTHAND.read_text(encoding="utf-8"))
        for key in ("EOQ", "NOW", "BATCH", "IMC", "FORCE", "PARK", "RESUME", "SCAN", "UI"):
            with self.subTest(key=key):
                self.assertTrue(directives.get(key), f"{key} has no Meaning paragraph")

    def test_each_grant_section_keeps_its_direction(self):
        """Each grant keyword has one row, with a direction, in the Grant lines
        table (harmonic-forge#2052), and no kept line points "below" at a span
        that moved out of the file."""
        text = SHORTHAND.read_text(encoding="utf-8")
        start = text.index("\n## Grant lines\n")
        rows = [[cell.strip() for cell in line.strip("|").split("|")]
                for line in text[start:text.index("\n## ", start + 1)].splitlines() if line.startswith("| `")]
        for key in ("BATCH", "IMC", "FORCE", "PARK", "RESUME", "SCAN", "UI"):
            with self.subTest(key=key):
                lead = "`BATCH IMC " if key == "IMC" else f"`{key} "
                mine = [r for r in rows if r[0].startswith(lead) and (key == "IMC" or " IMC " not in r[0])]
                self.assertEqual(len(mine), 1)
                self.assertRegex(mine[0][-1], r"^operator → \S")
        self.assertNotIn("R-0341 below", text)

    def test_the_shortened_lines_keep_their_limits(self):
        """harmonic-forge#2052 review pass 1: each limit was cut with the prose around it."""
        text = SHORTHAND.read_text(encoding="utf-8")
        for limit in ("a `BATCH` line carrying IMC as the prompt's first line, unindented",
                      "except one on the issue the lane is working right now, which is read immediately",
                      "The letter is one of the vitalharmony prefixes below"):
            with self.subTest(limit=limit):
                self.assertIn(limit, text)

    def test_each_injected_meaning_says_when_its_grant_exists(self):
        """harmonic-forge#2052 review pass 2: `Meaning:` is hook input, so the
        condition must be in that paragraph, not only elsewhere in the file."""
        directives = els.parse_named_directives(SHORTHAND.read_text(encoding="utf-8"))
        first = "only for an operator-typed first line passing R-0117"
        for key, limits in {
            "FORCE": (first, "requires and consumes the grant of its own mode"),
            "PARK": (first, "in a LANE-set session, bound to that session and that key"),
            "RESUME": ("on a RESUME: receipt only",),
            "SCAN": (first,),
            "UI": (first + " in Lane 1", "Once recorded"),
        }.items():
            for limit in limits:
                with self.subTest(key=key, limit=limit):
                    self.assertIn(limit, " ".join(directives[key].split()))

    def test_each_grant_section_points_at_its_reference(self):
        text = SHORTHAND.read_text(encoding="utf-8")
        for key in ("BATCH", "IMC", "FORCE", "PARK", "RESUME", "SCAN", "UI"):
            with self.subTest(key=key):
                self.assertIn(_heading(key), text)
                self.assertIn(_heading(key), REFERENCE.read_text(encoding="utf-8"))
        self.assertIn("Mechanism: the section of the same name in `rules/lane-tooling-reference.md`, "
                      "returned when the line is typed.", text)


class FirstLineReturnsItsSection(unittest.TestCase):
    """AC3: a first line for each keyword returns that section, under the cap."""

    def test_each_keyword_returns_its_section(self):
        for line, keys in LINES.items():
            with self.subTest(line=line):
                context = gr.build_context(line + "\nmore text on line 2", SID, LANE)
                self.assertLess(len(context), CAP)
                self.assertLess(len(context), gr.BUDGET)
                for key in keys:
                    self.assertIn(_section(key), context)
                for other in set(KEYS) - set(keys):
                    self.assertNotIn(_heading(other), context)

    def test_park_returns_its_r_span(self):
        context = gr.build_context("PARK F1: test", SID, LANE)
        self.assertIn("<!-- R-0421 -->", context)
        self.assertIn("park_grant.py", context)

    def test_batch_then_imc_order_and_spans(self):
        context = gr.build_context("BATCH F874 IMC F892, F893", SID, LANE)
        self.assertLess(context.index(_heading("BATCH")), context.index(_heading("IMC")))
        for rid in ("R-0341", "R-0342", "R-0384"):
            self.assertIn(f"<!-- {rid} -->", context)

    def test_ui_drop_line_returns_ui(self):
        self.assertIn(_heading("UI"), gr.build_context("UI H2615 drop", SID, LANE))

    def test_a_leading_blank_line_is_not_the_first_line(self):
        """Flipped by design (harmonic-forge#1960, Q6): only literal line 1 counts."""
        self.assertNotIn(_heading("PARK"), gr.build_context("\n\nPARK F1: test", SID, LANE))
        self.assertIn(_heading("PARK"), gr.build_context("PARK F1: test", SID, LANE))

    def test_indented_batch_gets_its_text(self):
        """Survivor 1: `batch_keys()` grants an indented BATCH line, so it gets text."""
        context = gr.build_context("  BATCH F1775", SID, LANE)
        self.assertIn(_heading("BATCH"), context)
        self.assertIn("<!-- R-0341 -->", context)

    def test_batch_on_line_two_gets_its_text(self):
        """Survivor 1: `batch_keys()` grants a BATCH line on any directive line."""
        context = gr.build_context("Merge these\nBATCH F1775, F1776", SID, LANE)
        self.assertIn(_heading("BATCH"), context)
        self.assertIn("<!-- R-0342 -->", context)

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
    """AC4: a line no authorizer would grant returns nothing: no keyword, a
    first-line keyword on line 2, lowercase prose, indented or quoted."""

    def test_wrong_scan_scope_gets_nothing(self):
        """Survivor 2: the SCAN authorizer refuses the scope, so no SCAN text."""
        self.assertEqual(gr.build_context("SCAN H wrong-scope: x", SID, LANE), "")

    def test_imc_with_no_keys_gets_batch_only(self):
        """Survivor 2: IMC with no keys is refused; BATCH on the line still grants."""
        context = gr.build_context("BATCH F1775 IMC", SID, LANE)
        self.assertIn(_heading("BATCH"), context)
        self.assertNotIn(_heading("IMC"), context)

    def test_imc_off_the_first_line_gets_batch_only(self):
        """Round-2 survivor 1: IMC is honored only on the prompt's first line,
        unindented, so an indented or line-2 BATCH ... IMC line gets BATCH's
        text and never IMC's."""
        for prompt in ("  BATCH F1775 IMC F892", "Merge these\nBATCH F1775 IMC F892"):
            with self.subTest(prompt=prompt):
                context = gr.build_context(prompt, SID, LANE)
                self.assertIn(_section("BATCH"), context)
                self.assertNotIn(_heading("IMC"), context)

    def test_park_with_lane_unset_gets_nothing(self):
        """Survivor 2: PARK applies only in a lane session."""
        self.assertEqual(gr.build_context("PARK F1: test", SID, None), "")

    def test_nothing_returned(self):
        for prompt in ("Implement F1775", "what is next?",
                       "Please look at this\nPARK F1: test",
                       "first line\nFORCE F1765: reason",
                       "batch F1775, F1776 when ready", "force F1765: lowercase",
                       "  PARK F1: test", "> FORCE F1765: quoted",
                       "the BATCH F1775 line", "BATCH with no keys", "",
                       "```\nBATCH F1775\n```"):
            with self.subTest(prompt=prompt):
                self.assertEqual(gr.build_context(prompt, SID, LANE), "")

    def test_hook_prints_nothing_for_line_two(self):
        result = subprocess.run(
            [sys.executable, str(HERE / "grant_reference.py")],
            input=json.dumps({"prompt": "hello\nPARK F1: test"}),
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")


class DeliveredExactlyWhenGranted(unittest.TestCase):
    """Survivors 1 and 2 (PATCH verdict): a keyword's text is delivered exactly
    when its authorizer would grant the prompt -- `batch_keys()` for BATCH, the
    `dry_run=True` answer for IMC, FORCE, PARK, SCAN and UI. The oracle calls
    the authorizers themselves, never a copy of the hook's own expression
    (round-2 survivor 1), and compares whole sections (round-2 survivor 3)."""

    PROMPTS = (
        *LINES, "  BATCH F1775", "\tBATCH F1775", "Merge these\nBATCH F1775, F1776",
        "BATCH F1775 IMC", "BATCH F1775 imc F892", "  BATCH F1775 IMC F892",
        "Merge these\nBATCH F1775 IMC F892", "BATCH F1775 IMC K12", "> BATCH F1775", "```\nBATCH F1775\n```",
        "SCAN H wrong-scope: x", "SCAN H open-issues", "  SCAN H open-issues: x",
        "first\nSCAN H open-issues: x", "FORCE F1765: no receipt for this head",
        "FORCE F1765 route abc: short sha", "  " + FORCE_LINE, "PARK F01: zero",
        "PARK F1", "  PARK F1: test", "hello\nPARK F1: test", "UI H2615 drop",
        "UI H2615 zz: bad digest", "UI H2615: ", "ui H2615: lowercase",
        "Implement F1775", "", "BATCH with no keys",
        "RESUME", "resume f", "hello\nRESUME F", "RESUME forge", "RESUME X",
        "Resume work on F1925",
    )
    CONTEXTS = ((SID, "1"), (SID, "2"), (SID, None), (None, "1"))

    @staticmethod
    def _granted(prompt: str, sid, lane) -> set[str]:
        granted = set()
        if els.batch_keys(prompt):
            granted.add("BATCH")
        for key, dry in (("IMC", els.authorize_imc(prompt, sid, lane, dry_run=True)),
                         ("FORCE", els.authorize_force(prompt, sid, lane, dry_run=True)),
                         ("PARK", els.authorize_park(prompt, sid, lane, dry_run=True)),
                         ("RESUME", els.authorize_resume(prompt, lane, dry_run=True)),
                         ("SCAN", els.authorize_scan(prompt, sid, dry_run=True)),
                         ("UI", els.authorize_ui(prompt, sid, lane, dry_run=True))):
            if dry is not None and dry.ok is True:
                granted.add(key)
        return granted

    def test_text_is_delivered_exactly_when_the_authorizer_would_grant(self):
        seen = set()
        for prompt in self.PROMPTS:
            for sid, lane in self.CONTEXTS:
                granted = self._granted(prompt, sid, lane)
                seen |= granted
                context = gr.build_context(prompt, sid, lane)
                for key in KEYS:
                    with self.subTest(prompt=prompt, sid=sid, lane=lane, key=key):
                        self.assertEqual(_heading(key) in context, key in granted)
                        if key in granted:
                            self.assertIn(_section(key), context)
        self.assertEqual(seen, set(KEYS), "the corpus must exercise a grant for every keyword")

    def test_imc_dry_run_agrees_with_the_real_authorizer(self):
        """Post-verdict survivor 2: IMC's dry run is ok exactly when the real
        authorizer, with every key labeled `tooling-exception` and the write
        stubbed, would record a waiver. Checks the dry run against the real
        path, not against itself."""
        imc = els._imc_module()
        labeled = lambda repo, number: ([els._IMC_LABEL], "")
        for prompt in (*self.PROMPTS, "BATCH F1775 IMC K12", "BATCH F1775 IMC K12, F892"):
            for sid, lane in self.CONTEXTS:
                with self.subTest(prompt=prompt, sid=sid, lane=lane), \
                        mock.patch.object(imc, "write_json_atomic") as write:
                    real = els.authorize_imc(prompt, sid, lane, label_reader=labeled)
                    dry = els.authorize_imc(prompt, sid, lane, dry_run=True)
                    self.assertEqual(dry is not None and dry.ok is True, write.called, real)


@contextlib.contextmanager
def _reference_absent():
    """Make the real `rules/lane-tooling-reference.md` absent for every reader in
    this process: `stat` and `open` on that path raise FileNotFoundError, so both
    hooks see the same missing file, not just grant_reference's own path."""
    target = str(gr.REFERENCE_PATH)
    real_stat, real_open, real_os_open = os.stat, builtins.open, os.open

    def hidden(path) -> bool:
        try:
            return os.path.abspath(os.fspath(path)) == target
        except TypeError:
            return False

    def missing(path):
        return FileNotFoundError(2, "No such file or directory", os.fspath(path))

    def fake_stat(path, *args, **kwargs):
        if hidden(path):
            raise missing(path)
        return real_stat(path, *args, **kwargs)

    def fake_open(file, *args, **kwargs):
        if not isinstance(file, int) and hidden(file):
            raise missing(file)
        return real_open(file, *args, **kwargs)

    def fake_os_open(path, *args, **kwargs):
        if hidden(path):
            raise missing(path)
        return real_os_open(path, *args, **kwargs)

    with mock.patch.object(os, "stat", fake_stat), \
         mock.patch.object(builtins, "open", fake_open), \
         mock.patch.object(io, "open", fake_open), \
         mock.patch.object(os, "open", fake_os_open):
        assert not gr.REFERENCE_PATH.exists()
        yield


class MissingReferenceFailsSoft(unittest.TestCase):
    """AC5: an absent reference file names itself and the grant is unaffected."""

    def test_absent_file_returns_the_unavailable_line(self):
        missing = Path(tempfile.mkdtemp()) / "absent.md"
        context = gr.build_context("BATCH F1775", SID, LANE, reference_path=missing)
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
        context = gr.build_context("BATCH F874 IMC F892", SID, LANE, reference_path=path)
        self.assertIn("body", context)
        self.assertIn("IMC mechanism text unavailable (rules/lane-tooling-reference.md: "
                      "no ## `IMC` section)", context)

    def test_empty_section_is_unavailable(self):
        """Survivor 5: a heading with no body is not a found section."""
        path = Path(tempfile.mkdtemp()) / "ref.md"
        path.write_text("# ref\n\n## `BATCH` — x\n\n   \n", encoding="utf-8")
        context = gr.build_context("BATCH F1775", SID, LANE, reference_path=path)
        self.assertIn("BATCH mechanism text unavailable (rules/lane-tooling-reference.md: "
                      "the ## `BATCH` section is empty)", context)
        self.assertNotIn("## `BATCH` — x", context)

    def test_heading_inside_a_fence_is_not_a_section(self):
        """Round-2 survivor 2: an example heading inside a code fence, closed or
        unterminated, is not the section; the marker says it is missing."""
        for body in ("```\n## `BATCH` — example\nInside a code block.\n```\n",
                     "```\n## `BATCH` — example\nInside a code block.\n"):
            with self.subTest(body=body):
                path = Path(tempfile.mkdtemp()) / "ref.md"
                path.write_text("# ref\n\n" + body, encoding="utf-8")
                context = gr.build_context("BATCH F1775", SID, LANE, reference_path=path)
                self.assertIn("BATCH mechanism text unavailable (rules/lane-tooling-reference.md: "
                              "no ## `BATCH` section)", context)
                self.assertNotIn("Inside a code block.", context)

    def test_section_after_a_closed_fence_is_found(self):
        """The fence rule hides only fenced lines: a real heading after a closed
        fence is still the section, and its own fenced example stays in it."""
        path = Path(tempfile.mkdtemp()) / "ref.md"
        path.write_text("# ref\n\n```\n## `BATCH` — example\n```\n\n## `BATCH` — real\n\n"
                        "Body.\n\n```\n## not a heading\n```\n\nMore body.\n\n## `IMC` — next\n\nI.\n",
                        encoding="utf-8")
        context = gr.build_context("BATCH F1775", SID, LANE, reference_path=path)
        self.assertIn("## `BATCH` — real\n\nBody.\n\n```\n## not a heading\n```\n\nMore body.", context)
        self.assertNotIn("— example", context)

    def test_the_grant_is_still_written(self):
        """Survivor 3: both hooks' `main()` on one prompt, the reference file
        absent for both; the grant is written and the marker is returned."""
        import batch_auth as ba
        prompt = json.dumps({"prompt": "BATCH F1775", "session_id": SID})
        state = Path(tempfile.mkdtemp()) / "state.json"
        els_out, gr_out = io.StringIO(), io.StringIO()
        with _reference_absent(), \
             mock.patch.object(ba, "STATE_PATH", state), \
             mock.patch.object(els.manifest_overlay, "_REFUSED", None), \
             mock.patch.object(els, "fetch_issue_context", return_value=None), \
             mock.patch.object(els, "record_attribution", return_value=0), \
             mock.patch.object(els, "record_attention", return_value=False), \
             mock.patch.dict(os.environ, {"LANE": LANE}):
            with mock.patch.object(sys, "stdin", io.StringIO(prompt)), \
                 contextlib.redirect_stdout(els_out):
                els.main()
            with mock.patch.object(sys, "stdin", io.StringIO(prompt)), \
                 contextlib.redirect_stdout(gr_out):
                gr.main()
        self.assertTrue(state.exists(), "the BATCH grant was not written")
        self.assertIn("F1775", json.loads(state.read_text()))
        self.assertIn("authorized F1775", els_out.getvalue())
        context = json.loads(gr_out.getvalue())["hookSpecificOutput"]["additionalContext"]
        self.assertIn("BATCH mechanism text unavailable (rules/lane-tooling-reference.md: "
                      "No such file or directory)", context)


class Budget(unittest.TestCase):
    """A section that does not fit becomes one line naming the file and heading."""

    def test_oversize_imc_section_is_named_not_included(self):
        path = Path(tempfile.mkdtemp()) / "ref.md"
        path.write_text("## `BATCH` — batch heading\n\n" + "b" * 6000 + "\n\n"
                        "## `IMC` — imc heading\n\n" + "i" * 6000 + "\n", encoding="utf-8")
        context = gr.build_context("BATCH F874 IMC F892", SID, LANE, reference_path=path)
        self.assertLess(len(context), gr.BUDGET)
        self.assertIn("b" * 6000, context)
        self.assertNotIn("i" * 100, context)
        self.assertIn("IMC mechanism text cut for size", context)
        self.assertIn("rules/lane-tooling-reference.md § `IMC` — imc heading", context)

    def test_real_sections_fit_together(self):
        context = gr.build_context("BATCH F874 IMC F892, F893", SID, LANE)
        self.assertNotIn("cut for size", context)
        self.assertNotIn("unavailable", context)
        for key in ("BATCH", "IMC"):
            self.assertIn(_heading(key), context)
        for rid in ("R-0341", "R-0342", "R-0384"):
            self.assertIn(f"<!-- {rid} -->", context)
        self.assertLess(len(context), gr.BUDGET)


class NeverRaises(unittest.TestCase):
    def test_bad_payloads_print_nothing(self):
        for raw in ("not json", "[]", json.dumps({"prompt": 3}), json.dumps({})):
            with self.subTest(raw=raw), mock.patch.object(sys, "stdin", _StdinRaw(raw)), \
                 mock.patch("builtins.print") as printed:
                gr.main()
            printed.assert_not_called()

    def test_recognizer_failure_prints_nothing(self):
        with mock.patch.object(gr, "_authorizers", side_effect=ImportError("gone")), \
             mock.patch.object(sys, "stdin", _Stdin({"prompt": "PARK F1: test"})), \
             mock.patch("builtins.print") as printed:
            gr.main()
        printed.assert_not_called()


class RegistrationIsGuarded(unittest.TestCase):
    """Survivor 4: a checkout without grant_reference.py (main before this
    merges) must not block every prompt. Both registrations carry the guard
    and stay byte-identical once rendered (test_lane_hookset.py Doubled)."""

    @staticmethod
    def _command(path: Path) -> str:
        data = json.loads(path.read_text(encoding="utf-8"))
        return next(hook["command"] for group in data["hooks"]["UserPromptSubmit"]
                    for hook in group["hooks"] if "grant_reference.py" in hook["command"])

    def test_both_commands_exit_zero_when_the_file_is_missing(self):
        settings = self._command(ROOT / ".claude" / "settings.json")
        lane = self._command(ROOT / "tools" / "lane" / "lane_hooks.json")
        self.assertEqual(lane.replace("@FORGE_ROOT@", "${HOME}/harmonic-forge"), settings)
        with tempfile.TemporaryDirectory() as home:
            for command in (settings, lane.replace("@FORGE_ROOT@", home + "/absent-root")):
                with self.subTest(command=command):
                    result = subprocess.run(["sh", "-c", command], input="{}",
                                            capture_output=True, text=True, timeout=30,
                                            env={**os.environ, "HOME": home})
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, "")


class _StdinRaw:
    def __init__(self, raw: str):
        self.raw = raw

    def read(self, *_args):
        raw, self.raw = self.raw, ""
        return raw


def _Stdin(payload: dict) -> _StdinRaw:
    return _StdinRaw(json.dumps(payload))


if __name__ == "__main__":
    unittest.main()
