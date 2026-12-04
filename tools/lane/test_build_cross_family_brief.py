"""harmonic-forge#598 AC4 — the brief handed to a cross-family reviewer is
reusable and self-contained by construction, not by the caller remembering.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import tempfile
import unittest
import unittest.mock
from pathlib import Path

_MODULE_PATH = Path(__file__).resolve().parent / "build_cross_family_brief.py"
_spec = importlib.util.spec_from_file_location("build_cross_family_brief", _MODULE_PATH)
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)


class TestRequiredSections(unittest.TestCase):
    def test_every_missing_section_is_named_at_once(self):
        """Not one at a time: a caller who fills in the first and re-runs to
        discover the second has spent two round trips on one mistake."""
        with self.assertRaises(ValueError) as caught:
            m.build([], "", "", [])
        message = str(caught.exception)
        for expected in ("--artifact", "--intent", "--question", "--assumption",
                         "--evidence"):
            self.assertIn(expected, message)

    def test_whitespace_only_is_not_a_filled_section(self):
        with self.assertRaises(ValueError) as caught:
            m.build([("a.md", "x")], "   ", "\n\t ", ["  "], ["p"])
        message = str(caught.exception)
        self.assertIn("--intent", message)
        self.assertIn("--question", message)
        self.assertIn("--assumption", message)

    def test_zero_assumptions_is_refused_because_verify_produces_nothing(self):
        with self.assertRaises(ValueError) as caught:
            m.build([("a.md", "x")], "intent", "question", [], ["p"])
        self.assertIn("--assumption", str(caught.exception))
        self.assertNotIn("--intent", str(caught.exception))


class TestRenderedBrief(unittest.TestCase):
    def _brief(self) -> str:
        return m.build(
            [("tools/x.py", "def f():\n    return 1\n")],
            "make f return the count, not a constant",
            "does f actually read the count from anywhere?",
            ["f reads the count from the manifest"],
            ["tools/x.py"],
        )

    def test_artifact_contents_are_embedded_not_merely_cited(self):
        """The self-containment property AC4 asks for. A brief that names a
        path degrades to 'go find out what I meant' the moment the path
        moves."""
        brief = self._brief()
        self.assertIn("def f():", brief)
        self.assertIn("return 1", brief)

    def test_all_four_sections_are_present_and_labelled(self):
        brief = self._brief()
        self.assertIn("## Design intent", brief)
        self.assertIn("## The question", brief)
        self.assertIn("## Asserted assumptions", brief)
        self.assertIn("## The artifact", brief)

    def test_assumptions_are_numbered_in_the_order_given(self):
        """`verify`'s envelope returns one entry per assumption 'in the same
        order' — the numbering is what makes that mapping checkable."""
        brief = m.build([("a.md", "x")], "i", "q", ["first claim", "second claim"], ["p"])
        self.assertLess(brief.index("1. first claim"), brief.index("2. second claim"))

    def test_the_brief_states_the_reviewer_is_cold(self):
        self.assertIn("cold", self._brief())


class TestCli(unittest.TestCase):
    def test_missing_artifact_file_is_a_usage_error_not_an_empty_brief(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "brief.md"
            code = m.main([
                "--artifact", str(Path(tmp) / "nope.md"),
                "--intent", "i", "--question", "q", "--assumption", "a",
                "--evidence", "p",
                "--out", str(out),
            ])
            self.assertEqual(2, code)
            self.assertFalse(out.exists(), "a refused build must not leave a partial brief")

    def test_a_complete_invocation_writes_the_brief(self):
        with tempfile.TemporaryDirectory() as tmp:
            art = Path(tmp) / "a.md"
            art.write_text("ARTIFACT BODY\n")
            out = Path(tmp) / "brief.md"
            with contextlib.redirect_stdout(io.StringIO()) as captured:
                code = m.main([
                    "--artifact", str(art),
                    "--intent", "i", "--question", "q", "--assumption", "a",
                "--evidence", "p",
                    "--out", str(out),
                ])
            self.assertEqual(0, code)
            self.assertEqual(str(out), captured.getvalue().strip(),
                             "the written path is the CLI's stdout contract")
            self.assertIn("ARTIFACT BODY", out.read_text())



class TestEmptyArtifactBody(unittest.TestCase):
    """harmonic-forge#598 — found live by the cross-family reviewer on this
    mechanism's first real invocation, not by its author. An artifact file
    that exists but holds nothing is the same failure as supplying no
    artifact: the reviewer receives a labelled empty code fence and has to
    grade against nothing."""

    def test_empty_artifact_body_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            m.build([("a.md", "")], "intent", "question", ["claim"], ["p"])
        self.assertIn("a.md", str(caught.exception))
        self.assertIn("empty", str(caught.exception))

    def test_whitespace_only_artifact_body_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            m.build([("a.md", "  \n\t\n")], "intent", "question", ["claim"], ["p"])
        self.assertIn("a.md", str(caught.exception))

    def test_the_offending_artifact_is_named_not_just_counted(self):
        """Two artifacts, one empty: the message must say which."""
        with self.assertRaises(ValueError) as caught:
            m.build([("full.md", "body"), ("hollow.md", "")], "i", "q", ["c"], ["p"])
        message = str(caught.exception)
        self.assertIn("hollow.md", message)
        self.assertNotIn("full.md", message)

    def test_a_nonempty_artifact_still_builds(self):
        self.assertIn("body", m.build([("a.md", "body")], "i", "q", ["c"], ["p"]))

class TestEvidencePaths(unittest.TestCase):
    """harmonic-forge#598 preclose finding 1. Embedding the artifact makes the
    brief readable cold; it does not make the assumptions checkable. Without
    an evidence anchor the reviewer has nothing to run, every verdict comes
    back `uncheckable`, and the call exits 0 with `status: ok` having checked
    nothing — a success-shaped envelope carrying no cross-family review."""

    def test_a_brief_with_no_evidence_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            m.build([("a.md", "x")], "i", "q", ["claim"], [])
        self.assertIn("--evidence", str(caught.exception))

    def test_whitespace_only_evidence_is_not_evidence(self):
        with self.assertRaises(ValueError) as caught:
            m.build([("a.md", "x")], "i", "q", ["claim"], ["   "])
        self.assertIn("--evidence", str(caught.exception))

    def test_the_evidence_section_is_rendered_with_its_entries(self):
        brief = m.build([("a.md", "x")], "i", "q", ["claim"],
                        ["tools/hooks/deny.py", "git log -1"])
        self.assertIn("## Where the evidence is", brief)
        self.assertIn("tools/hooks/deny.py", brief)
        self.assertIn("git log -1", brief)

    def test_the_evidence_section_says_a_bare_verdict_is_discarded(self):
        """Mirrors what `emit_envelope` actually does, so the brief does not
        promise the reviewer something the helper will overrule."""
        brief = m.build([("a.md", "x")], "i", "q", ["c"], ["path"])
        self.assertIn("discarded", brief)


class TestEvidenceRunAllowlist(unittest.TestCase):
    """harmonic-forge#648 — `--evidence-run` is gated by a POSITIVE
    allowlist, never a denylist, because `gh` accepts glued/`=` flag forms a
    denylist scoped to space-separated tokens would miss."""

    def _refused(self, cmd: str) -> None:
        with self.assertRaises(ValueError) as caught:
            m.run_evidence(cmd)
        self.assertEqual(
            f"refused --evidence-run (not allowlisted): {cmd}",
            str(caught.exception),
        )

    def test_post_method_is_refused(self):
        self._refused("gh api -X POST repos/o/r/issues")

    def test_field_flag_is_refused(self):
        self._refused("gh api repos/o/r/issues -f a=b")

    def test_curl_is_refused(self):
        self._refused("curl https://example.com")

    def test_graphql_endpoint_is_refused_even_with_a_query_document(self):
        self._refused("gh api graphql -f query='query{viewer{login}}'")

    def test_glued_field_flag_is_refused(self):
        self._refused("gh api repos/o/r -fx=y")

    def test_input_flag_glued_form_is_refused(self):
        self._refused("gh api repos/o/r --input=f")

    def test_field_long_form_glued_is_refused(self):
        self._refused("gh api repos/o/r --field=a=b")

    def test_glued_method_override_is_refused(self):
        self._refused("gh api repos/o/r -iXPOST")

    def test_non_accept_header_is_refused(self):
        self._refused("gh api repos/o/r -H 'X-HTTP-Method-Override: POST'")

    def test_bare_gh_api_endpoint_is_accepted(self):
        self.assertTrue(m._evidence_run_allowlisted(["gh", "api", "repos/o/r"]))

    def test_npm_view_with_positional_args_is_accepted(self):
        self.assertTrue(m._evidence_run_allowlisted(["npm", "view", "x", "version"]))

    def test_npm_view_with_any_flag_is_refused(self):
        self.assertFalse(m._evidence_run_allowlisted(["npm", "view", "x", "--json"]))

    def test_accept_header_spaced_form_is_accepted(self):
        self.assertTrue(m._evidence_run_allowlisted(
            ["gh", "api", "repos/o/r", "-H", "Accept: application/vnd.github+json"]))

    def test_get_method_is_accepted(self):
        self.assertTrue(m._evidence_run_allowlisted(["gh", "api", "repos/o/r", "-X", "GET"]))


class TestEvidenceRunExecution(unittest.TestCase):
    """Mocked-subprocess coverage: the embedded section, truncation, and
    timeout handling, none of which should ever shell out for real in this
    suite."""

    def test_embeds_command_exit_stdout_stderr(self):
        captured = {}

        def fake_run(argv, capture_output, text, timeout):
            captured["argv"] = argv
            return _FakeCompletedProcess(0, "hello stdout", "some stderr")

        with unittest.mock.patch.object(m.subprocess, "run", fake_run):
            result = m.run_evidence("gh api repos/o/r")
        self.assertEqual(result["cmd"], "gh api repos/o/r")
        self.assertEqual(result["exit"], 0)
        self.assertEqual(result["stdout"], "hello stdout")
        self.assertEqual(result["stderr"], "some stderr")
        self.assertEqual(captured["argv"], ["gh", "api", "repos/o/r"])

        section = m.render_evidence_run_section([result])
        self.assertIn("## Pre-executed evidence (captured by the brief builder)", section)
        self.assertIn("gh api repos/o/r", section)
        self.assertIn("exit: 0", section)
        self.assertIn("hello stdout", section)
        self.assertIn("some stderr", section)

    def test_nonzero_exit_is_still_embedded_and_brief_still_written(self):
        def fake_run(argv, capture_output, text, timeout):
            return _FakeCompletedProcess(1, "", "HTTP 403: rate limited")

        with unittest.mock.patch.object(m.subprocess, "run", fake_run):
            result = m.run_evidence("gh api repos/o/r")
        self.assertEqual(result["exit"], 1)
        self.assertIn("rate limited", result["stderr"])

        with tempfile.TemporaryDirectory() as tmp:
            art = Path(tmp) / "a.md"
            art.write_text("ARTIFACT\n")
            out = Path(tmp) / "brief.md"
            with unittest.mock.patch.object(m.subprocess, "run", fake_run):
                code = m.main([
                    "--artifact", str(art), "--intent", "i", "--question", "q",
                    "--assumption", "a", "--evidence", "p",
                    "--evidence-run", "gh api repos/o/r",
                    "--out", str(out),
                ])
            self.assertEqual(code, 0)
            self.assertTrue(out.exists())
            self.assertIn("exit: 1", out.read_text())

    def test_truncates_long_output_at_8000_chars(self):
        def fake_run(argv, capture_output, text, timeout):
            return _FakeCompletedProcess(0, "x" * 9000, "")

        with unittest.mock.patch.object(m.subprocess, "run", fake_run):
            result = m.run_evidence("gh api repos/o/r")
        self.assertEqual(len(result["stdout"]), 8000 + len("[truncated]"))
        self.assertTrue(result["stdout"].endswith("[truncated]"))

    def test_timeout_is_recorded_and_brief_still_written(self):
        def fake_run(argv, capture_output, text, timeout):
            raise m.subprocess.TimeoutExpired(cmd=argv, timeout=timeout,
                                               output="partial", stderr="")

        with unittest.mock.patch.object(m.subprocess, "run", fake_run):
            result = m.run_evidence("gh api repos/o/r")
        self.assertEqual(result["exit"], "timeout")

        section = m.render_evidence_run_section([result])
        self.assertIn("exit: timeout", section)

    def test_a_refused_command_writes_no_brief(self):
        with tempfile.TemporaryDirectory() as tmp:
            art = Path(tmp) / "a.md"
            art.write_text("ARTIFACT\n")
            out = Path(tmp) / "brief.md"
            code = m.main([
                "--artifact", str(art), "--intent", "i", "--question", "q",
                "--assumption", "a", "--evidence", "p",
                "--evidence-run", "gh api -X POST repos/o/r",
                "--out", str(out),
            ])
            self.assertNotEqual(code, 0)
            self.assertFalse(out.exists())


class _FakeCompletedProcess:
    def __init__(self, returncode, stdout, stderr):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _gate(cid, verdict, finding="x"):
    return {"id": cid, "body": (f"## Lane 3 Gate Results — O35\n\n**Verdict:** {verdict} at `abc1234`.\n"
                                f"**Finding:** {finding}\n**Next:** y\n\nHead-SHA: abc1234\n\n"
                                "| TC1 | AC1 | FAIL | detail |\n| TC2 | AC2 | PASS | ok |\n\n"
                                "Long narrative that must never be carried.\n\n"
                                "<!-- l1-post v1; kind=gate-result; posted-by=LANE3 -->")}


class TestStickyBrief(unittest.TestCase):
    """harmonic-forge#1736 AC3/AC5: the repeat-fire brief."""

    PREVIOUS = {"verdict": "PATCH", "through": 3,
                "comment_url": "https://github.com/vitalharmony/x/issues/7#issuecomment-4"}

    def _build(self, comments, **kw):
        args = {"repo": "vitalharmony/x", "issue": 7, "head": "a" * 40, "through": 70,
                "previous": self.PREVIOUS, "paths": ["tools/a.py"], "base": "b" * 40} | kw
        return m.build_sticky(comments, **args)

    def _thread(self):
        return [_gate(1, "FAIL"), _gate(3, "FAIL"),
                {"id": 4, "body": "## Sticky-wicket verdict\n\n**Verdict:** PATCH.\nnarrative"},
                _gate(60, "FAIL"), _gate(70, "FAIL")]

    def test_it_carries_lead_fields_and_failing_rows_only(self):
        brief = self._build(self._thread())
        self.assertIn(m.STICKY_ASSUMPTION, brief)
        self.assertIn("**Finding:** x", brief)
        self.assertIn("| TC1 | AC1 | FAIL | detail |", brief)
        self.assertNotIn("| TC2 |", brief)
        self.assertNotIn("Long narrative", brief)
        self.assertIn("**Verdict:** PATCH.", brief)
        self.assertIn("| 70 | gate | FAIL", brief)

    def test_it_is_deterministic_and_stops_at_through(self):
        later = self._thread() + [_gate(90, "FAIL", finding="later")]
        self.assertEqual(self._build(self._thread()), self._build(list(reversed(later))))

    def test_kc6_an_email_phone_or_foreign_url_refuses_the_brief(self):
        for leak in ("someone@example.com", "call 503-555-0142", "https://example.com/x"):
            with self.subTest(leak=leak), self.assertRaises(ValueError) as raised:
                self._build(self._thread()[:-1] + [_gate(70, "FAIL", finding=leak)])
            self.assertIn("line ", str(raised.exception))

    def test_dates_ids_and_vitalharmony_urls_are_clean(self):
        clean = ("on 2026-12-03 see issuecomment-7386741163 at "
                 "https://github.com/vitalharmony/harmonic-forge/issues/1736")
        self.assertEqual(m.redaction_matches(clean, "vitalharmony"), [])
        self.assertEqual([k for _n, k, _m in m.redaction_matches(clean, "someone-else")], ["url"])

    #: Reforge epoch 1 (AC5 amended): every shape the two passes raised.
    MUST_REFUSE = ("1https://evil.example.com/x", "_https://pastebin.example.com/raw/abc_",
                   "https://github.com/vitalharmony/x#https://evil.example.com/s",
                   "docs.google.com/document/d/abc", "ftp://h/x", "see www.example.com/b",
                   "at_https://evil.example.com/p?sig=a", "a [doc](https://evil.example.com/d) here",
                   # Reforge pass-1 finding 5.
                   "docs.google.com:443/document/d/abc", "x_pastebin.com/raw/abc", "pastebin.com./raw/abc",
                   "10.0.0.5/admin", "https://github.com/vitalharmony/x?next=pastebin.com/raw/abc",
                   "github.com/vitalharmony/r?u=www.evil.example.com/s", "//service.example/x")
    MUST_PASS = ("tools/lane/build_cross_family_brief.py:277", "a" * 40, "issuecomment-7386741163",
                 "on 2026-12-03", "github.com/vitalharmony/harmonic-forge/issues/1736",
                 "[issuecomment-1](https://github.com/vitalharmony/harmonic-forge/issues/1#issuecomment-1)",
                 "<https://github.com/vitalharmony/x>", "(https://github.com/vitalharmony/x).",
                 "**Finding:** `tools/gh/sticky_receipt.py:613` fails", ".github/workflows/ci.yml",
                 "version 1.2.3.4 of x", "sticky_receipt.py", "AC1/AC3 hold", "vitalharmony/hrse#12",
                 "R-0381/D164")
    #: Epoch-1 sticky PATCH: the allowlist reads the repository's own paths
    #: at the PR base and head (`git ls-tree`); a path not in it is refused.
    KNOWN = frozenset({"tools/lane/build_cross_family_brief.py", "tools/gh/sticky_receipt.py",
                       ".github/workflows/ci.yml"})
    #: Reforge epoch 1 pass 2, rows 3 and 4: every shape the denylist missed.
    MUST_REFUSE_PASS_2 = ("example.xn--p1ai/share", "[2001:db8::5]/admin", "https:\\\\evil.example.com\\raw",
                          "https://github.com/vitalharmony/x?u=evil.example.com%2Fs",
                          "github.com/vitalharmony/../evil/x", "github.com/vitalharmony/x//evil.example.com/s",
                          "evil.example.com?q=1", "user@host", "tools/not/in/the/tree.py",
                          "tools/gh/sticky_receipt.py/../../etc/passwd")
    PHONES = ("+44 20 7946 0958", "+49 30 901820", "+33(1)42.68.53.00")

    def test_the_refuse_corpus_is_refused(self):
        for text in self.MUST_REFUSE + self.MUST_REFUSE_PASS_2:
            with self.subTest(text=text):
                found = m.redaction_matches(text, "vitalharmony", self.KNOWN)
                self.assertTrue({"url", "email"} & {k for _n, k, _m in found}, found)

    def test_international_phones_are_refused(self):
        for text in self.PHONES:
            with self.subTest(text=text):
                self.assertIn("phone", [k for _n, k, _m in m.redaction_matches(f"call {text}", "vitalharmony")])
        # Post-verdict row 3: a + number joined to a word is refused too.
        self.assertIn("phone", [k for _n, k, _m in m.redaction_matches("call+1234567", "vitalharmony")])

    def test_the_pass_corpus_passes(self):
        for text in self.MUST_PASS:
            with self.subTest(text=text):
                self.assertEqual(m.redaction_matches(text, "vitalharmony", self.KNOWN), [])

    def test_a_repository_path_passes_only_when_known(self):
        text = "`tools/gh/sticky_receipt.py:613` fails"
        self.assertEqual(m.redaction_matches(text, "vitalharmony", self.KNOWN), [])
        self.assertEqual([k for _n, k, _m in m.redaction_matches(text, "vitalharmony")], ["url"])

    def test_build_sticky_allows_its_own_changed_paths(self):
        """The changed paths it lists are always known, with or without ls-tree."""
        text = m.build_sticky([], repo="vitalharmony/harmonic-forge", issue=1, head="a" * 40, through=0,
                              previous=None, paths=["tools/new/file.py"], base="b" * 40)
        self.assertIn("tools/new/file.py", text)


if __name__ == "__main__":
    unittest.main()
