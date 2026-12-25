#!/usr/bin/env python3
"""Focused tests for Lane 1 handoff validation."""

import importlib.util
import re
from pathlib import Path
import unittest

ROOT = Path(__file__).parent


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


post = load("l1_post")


class HandoffTests(unittest.TestCase):

    def _body(self, consumers: str) -> str:
        return "\n".join(
            f"### {heading}\n{consumers if heading == 'Consumers and Equivalents' else self.EXTERNAL if heading == 'External Equivalents' else 'A documented value, per `git grep -n value` (l1_post.py:94), verified-live.'}"
            for heading in post.HANDOFF_HEADINGS
        )

    FILLER = "A documented value, per `git grep -n value` (l1_post.py:94), verified-live."
    CONSUMERS = "No index entry applies: none of these readers is indexed.\nSearch: `git grep -n value`"
    EXTERNAL = "Not a build: fixture."  # harmonic-forge#1693

    def _with_trace(self, trace: str | None) -> str:
        """Every heading real, `Scenario Trace` set to `trace` (None drops it)."""
        return "\n".join(
            f"### {h}\n{trace if h == 'Scenario Trace' else self.CONSUMERS if h == 'Consumers and Equivalents' else self.EXTERNAL if h == 'External Equivalents' else self.FILLER}"
            for h in post.HANDOFF_HEADINGS if h != "Scenario Trace" or trace is not None)

    def _with_external(self, external: str | None) -> str:
        """Every heading real, `External Equivalents` set to `external` (None drops it)."""
        return "\n".join(
            f"### {h}\n{external if h == 'External Equivalents' else self.CONSUMERS if h == 'Consumers and Equivalents' else self.FILLER}"
            for h in post.HANDOFF_HEADINGS if h != "External Equivalents" or external is not None)

    def _external_refused(self, external: str | None) -> str:
        with self.assertRaises(SystemExit) as caught:
            post.validate_handoff(self._with_external(external), requires_preflight=False)
        return str(caught.exception)

    # harmonic-forge#1693 AC2 / TC4 / TC6
    def test_external_equivalents_sits_immediately_after_consumers(self) -> None:
        headings = post.HANDOFF_HEADINGS
        self.assertIn("External Equivalents", headings)
        self.assertEqual(headings.index("External Equivalents"),
                         headings.index("Consumers and Equivalents") + 1)

    def test_external_equivalents_is_a_required_heading(self) -> None:
        """TC4 hard case: valid in every other section, the heading absent."""
        self.assertIn("handoff missing required headings: External Equivalents",
                      self._external_refused(None))

    # AC3 wiring, through validate_handoff (each asserts the field by name, so a
    # body refused earlier for another cause cannot pass: kill check 7)
    def test_external_free_prose_is_refused_naming_both_forms(self) -> None:
        msg = self._external_refused("We looked around and found nothing suitable.")
        self.assertIn("External Equivalents", msg)
        self.assertIn("Candidate:", msg)
        self.assertIn("Not a build:", msg)

    def test_external_bad_verdict_is_refused_through_the_validator(self) -> None:
        msg = self._external_refused("Candidate: pkg — maybe — unsure\nSearch: PyPI")
        self.assertIn("External Equivalents", msg)
        self.assertIn("maybe", msg)

    def test_external_candidates_without_search_are_refused_through_the_validator(self) -> None:
        msg = self._external_refused("Candidate: pkg — reject — too big")
        self.assertIn("External Equivalents", msg)
        self.assertIn("Search:", msg)

    def test_external_valid_forms_are_accepted_through_the_validator(self) -> None:
        post.validate_handoff(self._with_external("Candidate: pkg — adopt — fits\nSearch: PyPI, npm"),
                              requires_preflight=False)
        post.validate_handoff(self._with_external("Not a build: edits an existing owner."),
                              requires_preflight=False)

    def test_scenario_trace_is_a_required_heading_after_root_cause(self) -> None:
        """harmonic-forge#920 AC1: absent, and the post is refused."""
        headings = post.HANDOFF_HEADINGS
        self.assertEqual(headings.index("Scenario Trace"),
                         headings.index("Root Cause / Entry Point") + 1)
        with self.assertRaises(SystemExit) as caught:
            post.validate_handoff(self._with_trace(None), requires_preflight=False)
        self.assertIn("Scenario Trace", str(caught.exception))

    def test_scenario_trace_placeholder_is_refused(self) -> None:
        with self.assertRaises(SystemExit):
            post.validate_handoff(self._with_trace("{the issue's own example, hop by hop}"),
                                  requires_preflight=False)

    def test_scenario_trace_without_a_file_line_is_refused(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            post.validate_handoff(
                self._with_trace("1. The user opens the screen, verified-live by reading it."),
                requires_preflight=False)
        self.assertIn("must cite at least one file:line", str(caught.exception))

    def test_scenario_trace_without_verified_live_is_refused(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            post.validate_handoff(
                self._with_trace("1. The user opens the screen: lib/app_router.dart:158."),
                requires_preflight=False)
        self.assertIn("must mark at least one hop verified-live", str(caught.exception))

    def test_the_templates_own_unfilled_scenario_trace_is_refused_as_a_placeholder(self) -> None:
        """The template carries guidance after its placeholder line, so the section
        is more than a single {...} span: the placeholder phrase must still catch it."""
        template = (Path(__file__).resolve().parent.parent.parent / "templates"
                    / "lane1-handoff.md").read_text(encoding="utf-8")
        section = re.search(r"(?ms)^### Scenario Trace\s*$\n(.*?)(?=^### )", template)
        self.assertIsNotNone(section, "templates/lane1-handoff.md has no Scenario Trace section")
        with self.assertRaises(SystemExit) as caught:
            post.validate_handoff(self._with_trace(section.group(1).strip()),
                                  requires_preflight=False)
        self.assertIn("template placeholder: Scenario Trace", str(caught.exception))

    def test_the_template_and_the_validator_list_the_same_headings_in_the_same_order(self) -> None:
        """Parity (harmonic-forge#920 pitch-inspection fixture run): a heading added to
        HANDOFF_HEADINGS without its templated section makes the first real post refuse."""
        template = (Path(__file__).resolve().parent.parent.parent / "templates"
                    / "lane1-handoff.md").read_text(encoding="utf-8")
        in_template = re.findall(r"(?m)^### (.+?)\s*$", template)
        self.assertEqual([h for h in in_template if h in post.HANDOFF_HEADINGS],
                         post.HANDOFF_HEADINGS)

    def test_the_template_asks_for_the_developer_docs_and_l1_post_never_refuses_on_them(self) -> None:
        """harmonic-forge#2139: the section offers both answers, and a handoff posts
        with it, without it, or with it left unfilled."""
        template = (Path(__file__).resolve().parent.parent.parent / "templates"
                    / "lane1-handoff.md").read_text(encoding="utf-8")
        section = re.search(r"(?ms)^### Developer Docs\s*$\n(.*?)(?=^### )", template)
        self.assertIsNotNone(section, "templates/lane1-handoff.md has no Developer Docs section")
        self.assertIn("each developer-doc page", section.group(1))
        self.assertIn("no adopter-facing change", section.group(1))
        without = self._with_trace("1. Entry l1_post.py:94, verified-live (read).")
        self.assertNotIn("Developer Docs", without)
        post.validate_handoff(without, requires_preflight=False)
        # "" and "{...}" are what `is_substantive` calls unfilled; the template's own text is not.
        for answer in ("README.md, Quickstart", "no adopter-facing change", section.group(1),
                       "", "{each developer-doc page | no adopter-facing change}"):
            post.validate_handoff(f"{without}\n### Developer Docs\n{answer}\n",
                                  requires_preflight=False)

    def _refused(self, trace: str) -> str:
        with self.assertRaises(SystemExit) as caught:
            post.validate_handoff(self._with_trace(trace), requires_preflight=False)
        return str(caught.exception)

    def test_host_port_and_version_strings_are_not_file_references(self) -> None:
        """harmonic-forge#920 pass 1: `[\\w./-]+\\.\\w+:\\d+` accepted all three."""
        for trace in ("1. Operator opens http://127.0.0.1:8002/docs, verified-live (curl).",
                      "1. https://app.leasepal.example.com:8443/quote verified-live",
                      "1. Pinned neo4j v5.26:3 image, verified-live."):
            self.assertIn("file:line", self._refused(trace), trace)

    def test_extensionless_tracked_entry_points_are_file_references(self) -> None:
        for ref in ("tools/lane/lane1:42", "Makefile:12", "Dockerfile:30", ".githooks/pre-commit:5",
                    "lib/ui/lp_menu_dock.dart:9-30", "l1_post.py:94"):
            post.validate_handoff(self._with_trace(f"1. Entry {ref}, verified-live (read)."),
                                  requires_preflight=False)

    def test_the_templates_guidance_never_supplies_the_verified_live_marker(self) -> None:
        """Pass 1, five lenses: keep the guidance, replace only the placeholder line with one
        unverified hop. The guidance now lives OUTSIDE the validated section, and prose that
        mentions the marker without a hop on the same line is not evidence anyway."""
        template = (Path(__file__).resolve().parent.parent.parent / "templates"
                    / "lane1-handoff.md").read_text(encoding="utf-8")
        section = re.search(r"(?ms)^### Scenario Trace\s*$\n(.*?)(?=^### )", template).group(1)
        self.assertNotIn("verified-live", re.sub(r"(?m)^\{the issue's own example[^\n]*\}$", "", section)
                         .replace("`verified-live`", ""), "guidance prose is back inside the section")
        filled = re.sub(r"(?m)^\{the issue's own example[^\n]*\}$",
                        "1. Renter taps Quote -> lib/app_router.dart:158 -> LpAppDock.", section)
        self.assertIn("must mark at least one hop verified-live", self._refused(filled))
        guidance = re.search(r"(?s)<!--\nScenario Trace guidance.*?-->", template).group(0)
        self.assertIn("verified-live", guidance)
        self.assertIn("verified-live", self._refused(filled + "\n" + guidance.replace("<!--", "")
                                                      .replace("-->", "")))

    def test_absolute_and_home_relative_paths_are_file_references(self) -> None:
        for ref in ("~/harmonic-forge/tools/gh/l1_post.py:42", "/abs/path/z.py:7", "./lib/a.dart:3",
                    ".gitignore:5", "l1_post.py:94."):
            post.validate_handoff(self._with_trace(f"1. Entry {ref} verified-live (read)."),
                                  requires_preflight=False)

    def test_image_tags_versions_and_glued_tokens_are_not_file_references(self) -> None:
        for trace in ("1. image neo4j/neo4j:5.26 verified-live", "1. ghcr.io/o/i:1.4 verified-live",
                      "1. a@b.py:3 verified-live", "1. x.py:5.26 verified-live"):
            self.assertIn("must cite at least one file:line", self._refused(trace), trace)

    def test_verified_live_is_a_whole_token(self) -> None:
        for marker in ("unverified-live", "verified-live-pending", "preverified-live"):
            self.assertIn("must mark at least one hop verified-live",
                          self._refused(f"1. lib/a.dart:1 {marker}"), marker)
        for marker in ("(verified-live)", "**verified-live**", "verified-live,"):
            post.validate_handoff(self._with_trace(f"1. lib/a.dart:1 {marker}"),
                                  requires_preflight=False)

    def test_every_fence_form_hides_its_hops_and_an_unclosed_one_hides_the_rest(self) -> None:
        hop = "lib/a.dart:1 verified-live"
        for block in (f"~~~\n{hop}\n~~~", f"````\n```\n{hop}\n```\n````",
                      f"```\n{hop}\n```   ", f"```\nx\n```\n```\n{hop}"):
            self.assertIn("file:line", self._refused(block), block)

    def test_comments_hide_hops_never_splice_lines_and_an_unclosed_one_hides_the_rest(self) -> None:
        self.assertIn("must cite", self._refused("<!-- lib/a.dart:1 verified-live -->"))
        self.assertIn("must cite", self._refused("1. no ref\n<!--\nlib/a.dart:1 verified-live"))
        self.assertIn("BOTH", self._refused("1. lib/a.dart:1 (read) <!--\nx\n--> verified-live"))

    def test_an_unpaired_fence_in_another_heading_does_not_hide_later_headings(self) -> None:
        """Pass 2's regression: the original per-heading regex reads such a body unchanged."""
        body = self._with_trace("1. lib/a.dart:1 verified-live (read).")
        body = body.replace("### Affected Files\n", "### Affected Files\n```\none side of a pasted diff\n", 1)
        post.validate_handoff(body, requires_preflight=False)

    def test_the_trace_is_located_between_root_cause_and_design_alternatives(self) -> None:
        real = "1. lib/a.dart:1 verified-live (read)."
        quoted = "```\n### Scenario Trace\n1. quoted: x.py:1 verified-live\n```\n"
        body = self._with_trace(None).replace("### Affected Files\n", "### Affected Files\n" + quoted, 1)
        with self.assertRaises(SystemExit) as caught:
            post.validate_handoff(body, requires_preflight=False)
        self.assertIn("Scenario Trace", str(caught.exception))
        quoted_before = self._with_trace(real).replace("### Affected Files\n", "### Affected Files\n" + quoted, 1)
        post.validate_handoff(quoted_before, requires_preflight=False)

    def test_a_hop_needs_the_file_line_and_the_marker_on_the_same_line(self) -> None:
        message = self._refused("1. Route /quote -> lib/app_router.dart:158 (read).\n"
                                "2. It was verified-live, per the above.")
        self.assertIn("BOTH", message)

    def test_a_quoted_heading_in_a_fence_is_not_the_section(self) -> None:
        body = ("```\n### Scenario Trace\n1. quoted: x.py:1 verified-live\n```\n\n"
                + self._with_trace(None))
        with self.assertRaises(SystemExit) as caught:
            post.validate_handoff(body, requires_preflight=False)
        self.assertIn("Scenario Trace", str(caught.exception))
        quoted_then_real = ("```\n### Scenario Trace\n{TBD}\n```\n\n"
                            + self._with_trace("1. lib/app_router.dart:158, verified-live (read)."))
        post.validate_handoff(quoted_then_real, requires_preflight=False)

    def test_a_heading_line_inside_pasted_output_does_not_truncate_the_trace(self) -> None:
        trace = ("1. Run `mise run check`, output below.\n```\n### Summary\nok\n```\n"
                 "2. Entry lib/app_router.dart:158, verified-live (read).")
        post.validate_handoff(self._with_trace(trace), requires_preflight=False)

    def test_a_hop_hidden_in_an_html_comment_does_not_count(self) -> None:
        message = self._refused("<!-- 1. lib/app_router.dart:158 verified-live -->\n"
                                "1. Route /quote only, no code reference.")
        self.assertIn("must cite at least one file:line", message)

    def test_hops_inside_a_code_fence_do_not_count(self) -> None:
        self.assertIn("file:line", self._refused("```\nlib/app_router.dart:158 verified-live\n```"))

    def test_a_complete_scenario_trace_posts_and_other_headings_are_unchanged(self) -> None:
        post.validate_handoff(
            self._with_trace("1. Route /quote -> lib/app_router.dart:158, **verified-live** "
                             "(read 2026-10-06)."), requires_preflight=False)
        body = self._with_trace("1. lib/app_router.dart:158 verified-live.").replace(
            "### Ambiguity Gate\n" + self.FILLER, "### Ambiguity Gate\n{unfilled}")
        with self.assertRaises(SystemExit):
            post.validate_handoff(body, requires_preflight=False)

    def test_consumers_heading_is_required(self) -> None:
        """harmonic-forge#838 AC4."""
        self.assertIn("Consumers and Equivalents", post.HANDOFF_HEADINGS)
        body = "\n".join(f"### {h}\nA documented value, per `git grep -n value` (l1_post.py:94), verified-live." for h in post.HANDOFF_HEADINGS
                         if h != "Consumers and Equivalents")
        with self.assertRaises(SystemExit):
            post.validate_handoff(body, requires_preflight=False)

    def test_live_probe_heading_is_required(self) -> None:
        """harmonic-forge#994 AC2: a handoff without `### Live Probe` is refused by name."""
        self.assertIn("Live Probe", post.HANDOFF_HEADINGS)
        body = "\n".join(f"### {h}\nA documented value, per `git grep -n value` (l1_post.py:94), verified-live."
                         for h in post.HANDOFF_HEADINGS if h != "Live Probe")
        with self.assertRaises(SystemExit) as caught:
            post.validate_handoff(body, requires_preflight=False)
        self.assertIn("Live Probe", str(caught.exception))

    def test_live_probe_placeholder_is_refused(self) -> None:
        """AC2: the template's own placeholder never posts."""
        body = "\n".join(
            f"### {h}\n{'{none | for each external call this handoff adds or changes}' if h == 'Live Probe' else 'A documented value, per `git grep -n value` (l1_post.py:94), verified-live.'}"
            for h in post.HANDOFF_HEADINGS)
        with self.assertRaises(SystemExit) as caught:
            post.validate_handoff(body, requires_preflight=False)
        self.assertIn("Live Probe", str(caught.exception))

    def test_consumers_placeholder_is_refused(self) -> None:
        """AC4 is structural: the template's own placeholder never posts."""
        with self.assertRaises(SystemExit):
            post.validate_handoff(self._body("{none | for each contract this handoff changes}"),
                                  requires_preflight=False)

    def test_consumers_free_prose_is_refused_naming_both_forms(self) -> None:
        """harmonic-forge#1502 (it supersedes F838's structure-only rule): free prose
        carries neither labeled form, and the refusal names both."""
        with self.assertRaises(SystemExit) as caught:
            post.validate_handoff(self._body("none, per the search recorded in the review"),
                                  requires_preflight=False)
        self.assertIn("Contract: <id>", str(caught.exception))
        self.assertIn("No index entry applies", str(caught.exception))

    def test_none_with_its_search_is_accepted(self) -> None:
        post.validate_handoff(self._body("No index entry applies.\nSearch: `git grep -n HANDOFF_HEADINGS` finds only l1_post.py"),
                              requires_preflight=False)

    def test_none_elsewhere_still_needs_no_search(self) -> None:
        """The rule is scoped to this one heading (plan review change 4)."""
        body = self._body("No index entry applies.\nSearch: `git grep -n HANDOFF_HEADINGS`").replace(
            "### Design Alternatives Considered\nA documented value, per `git grep -n value` (l1_post.py:94), verified-live.",
            "### Design Alternatives Considered\nnone")
        post.validate_handoff(body, requires_preflight=False)
    def test_template_with_real_content_is_accepted(self) -> None:
        body = "\n".join(
            f"### {heading}\n{self.CONSUMERS if heading == 'Consumers and Equivalents' else self.EXTERNAL if heading == 'External Equivalents' else self.FILLER}" for heading in post.HANDOFF_HEADINGS
        )
        post.validate_handoff(body, requires_preflight=False)

    def test_code_snippets_with_braces_are_substantive(self) -> None:
        for snippet in (
            ".button { color: red; }",
            "const config = { enabled: true };",
            'ALLOWED_LABELS = {"bug", "feature"}',
        ):
            with self.subTest(snippet=snippet):
                self.assertTrue(post.is_substantive(snippet))

    def test_literal_template_instruction_is_not_substantive(self) -> None:
        placeholder = (
            "{none | list each plausible design that was weighed and why it was rejected "
            "in favor of the chosen one}"
        )
        self.assertFalse(post.is_substantive(placeholder))

    def test_issue_number_template_remains_not_substantive(self) -> None:
        self.assertFalse(post.is_substantive("[Issue #N — Short Title]"))

    def test_missing_heading_is_rejected(self) -> None:
        body = "\n".join(
            f"### {heading}\nA documented value, per `git grep -n value` (l1_post.py:94), verified-live." for heading in post.HANDOFF_HEADINGS[:-1]
        )
        with self.assertRaises(SystemExit):
            post.validate_handoff(body, requires_preflight=False)

    def test_live_handoff_cannot_say_none_for_preflight(self) -> None:
        body = "\n".join(
            f"### {heading}\n{'none' if heading == 'Pre-Flight Preconditions' else 'A documented value, per `git grep -n value` (l1_post.py:94), verified-live.'}"
            for heading in post.HANDOFF_HEADINGS
        )
        with self.assertRaises(SystemExit):
            post.validate_handoff(body, requires_preflight=True)


class UnfilledIssuePlaceholderTests(unittest.TestCase):
    """harmonic-forge#1504: a body carrying an unfilled issue-number placeholder
    is refused, naming the token; a fenced block may quote one."""

    def refused(self, body: str) -> str:
        with self.assertRaises(SystemExit) as ctx:
            post.reject_unfilled_issue_placeholder(body)
        return str(ctx.exception)

    def test_hash_issue_is_refused_naming_it(self) -> None:  # TC1
        self.assertIn("`#ISSUE`", self.refused("## Handoff\n\nsee #ISSUE for the details\n"))

    def test_issue_word_and_braced_issue_are_refused(self) -> None:  # TC2
        self.assertIn("`ISSUE_NUMBER`", self.refused("Fixes ISSUE_NUMBER here\n"))
        self.assertIn("`{ISSUE}`", self.refused("https://github.com/o/r/issues/{ISSUE}\n"))

    def test_a_fenced_placeholder_passes(self) -> None:  # TC3
        post.reject_unfilled_issue_placeholder("Evidence:\n```\nsee #ISSUE\n```\n")

    def test_real_issue_references_pass(self) -> None:
        post.reject_unfilled_issue_placeholder("see #2860, hrse#2860, H2860 and ISSUE alone\n")

    def test_every_kind_runs_it_beside_the_reserved_marker_check(self) -> None:  # AC3
        source = (ROOT / "l1_post.py").read_text()
        self.assertEqual(source.count("reject_unfilled_issue_placeholder(ae_body)"), 1)
        self.assertEqual(source.count("reject_unfilled_issue_placeholder(sweep_body)"), 1)
        self.assertEqual(source.count("lambda: reject_unfilled_issue_placeholder(body)"), 1)


class UnfilledIssuePlaceholderDryRunTests(unittest.TestCase):
    """TC4 through main(): an ae-and-sweep whose sweep carries `#ISSUE` refuses
    at its dry run, so the precheck receipt a real post needs is never written
    and neither half can post."""

    def test_ae_and_sweep_refuses_before_either_half_posts(self) -> None:
        import sys  # noqa: PLC0415
        sys.path.insert(0, str(ROOT))
        import test_l1_post_dry_run as dry  # noqa: PLC0415

        class Run(dry.Harness):
            def runTest(self) -> None:  # noqa: N802
                pass

        run = Run()
        run.setUp()
        try:
            sweep = ("## Gate-readiness sweep — F1504\n\n**Readiness:** ready\n**Blockers:** none\n"
                     "**Next:** Lane 3 to run #ISSUE\n")
            code, _, _ = run.run_main(
                "--repo", dry.REPO, "--issue", dry.ISSUE, "--kind", "ae-and-sweep", "--sha", dry.SHA_A,
                "--branch", "fix/1504-x", "--ae-file", run.body(dry.AE, "ae.md"),
                "--sweep-file", run.body(sweep, "sweep.md"), "--spec-comment", "5", "--dry-run")
            self.assertIn("`#ISSUE`", code or "")
            run.posted.assert_not_called()
        finally:
            run.doCleanups()


if __name__ == "__main__":
    unittest.main()
