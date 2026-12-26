"""The `External Equivalents` form check (harmonic-forge#1693)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _external_field as E  # noqa: E402

SEARCH = "Search: PyPI, npm, OSS widget registries, hosted feature-flag services"


class FormTests(unittest.TestCase):

    def check(self, section: str) -> str | None:
        return E.external_refusal(section)

    def refused(self, section: str) -> str:
        msg = self.check(section)
        self.assertIsNotNone(msg, section)
        self.assertTrue(msg.startswith("External Equivalents"), msg)
        return msg

    # AC1 form 1 / TC2: each verdict
    def test_each_verdict_with_a_search_passes(self) -> None:
        for verdict in ("adopt", "adopt-and-extend", "reject", "Adopt", "REJECT"):
            with self.subTest(verdict=verdict):
                self.assertIsNone(self.check(f"Candidate: pkg — {verdict} — it fits\n{SEARCH}"))

    def test_several_candidates_pass(self) -> None:
        self.assertIsNone(self.check(
            f"Candidate: a — reject — too heavy\nCandidate: b — adopt — fits\n{SEARCH}"))

    def test_the_ascii_separator_passes(self) -> None:
        self.assertIsNone(self.check(f"Candidate: pkg -- adopt -- fits\n{SEARCH}"))

    def test_a_hyphenated_name_passes(self) -> None:
        # a single hyphen is not the separator; only `—` and `--` are
        self.assertIsNone(self.check(f"Candidate: foo-bar — adopt — fits\n{SEARCH}"))
        self.assertIsNone(self.check(f"Candidate: foo-bar -- adopt-and-extend -- fits\n{SEARCH}"))

    def test_a_reason_carrying_the_separator_passes(self) -> None:
        self.assertIsNone(self.check(f"Candidate: pkg — reject — too heavy — and stale\n{SEARCH}"))

    # preclose pass 1 survivor 2: the FIRST field after the name is the verdict
    def test_the_first_field_after_the_name_is_the_verdict(self) -> None:
        msg = self.refused(f"Candidate: pkg — maybe — reject — too big\n{SEARCH}")
        self.assertIn("`maybe`", msg)
        msg = self.refused(f"Candidate: foo — bar — adopt — fits\n{SEARCH}")
        self.assertIn("`bar`", msg)

    # AC1 form 2
    def test_not_a_build_with_a_reason_passes(self) -> None:
        self.assertIsNone(self.check("Not a build: edits l1_post.py, an existing owner."))

    # AC3 / TC3
    def test_free_prose_refuses_naming_both_forms(self) -> None:
        msg = self.refused("nothing out there does this, we checked")
        self.assertIn("neither accepted form", msg)
        self.assertIn("Candidate:", msg)
        self.assertIn("Not a build:", msg)

    def test_an_empty_section_refuses(self) -> None:
        self.assertIn("neither accepted form", self.refused(""))

    def test_a_bad_verdict_refuses_naming_it(self) -> None:
        msg = self.refused(f"Candidate: pkg — maybe — unsure\n{SEARCH}")
        self.assertIn("`maybe`", msg)
        self.assertIn("adopt-and-extend", msg)

    def test_one_bad_verdict_among_good_refuses(self) -> None:
        msg = self.refused(f"Candidate: a — adopt — fits\nCandidate: b — consider — later\n{SEARCH}")
        self.assertIn("`consider`", msg)
        self.assertNotIn("Candidate: a", msg)

    def test_a_candidate_without_verdict_or_reason_refuses(self) -> None:
        self.assertIn("does not read", self.refused(f"Candidate: pkg\n{SEARCH}"))
        self.assertIn("does not read", self.refused(f"Candidate: pkg — adopt —\n{SEARCH}"))
        self.assertIn("does not read", self.refused(f"Candidate: pkg — adopt\n{SEARCH}"))

    def test_candidates_without_a_search_refuse(self) -> None:
        self.assertIn("Search:", self.refused("Candidate: pkg — reject — too big"))

    def test_an_empty_search_refuses(self) -> None:
        self.assertIn("Search:", self.refused("Candidate: pkg — reject — too big\nSearch:   "))

    def test_a_backtick_only_search_refuses(self) -> None:
        self.assertIn("Search:", self.refused("Candidate: pkg — reject — too big\nSearch: ``"))

    def test_an_empty_not_a_build_refuses(self) -> None:
        self.assertIn("needs a reason", self.refused("Not a build:"))
        self.assertIn("needs a reason", self.refused("Not a build:   "))

    def test_both_forms_refuse(self) -> None:
        msg = self.refused(f"Candidate: pkg — adopt — fits\n{SEARCH}\nNot a build: a fix.")
        self.assertIn("both forms", msg)

    def test_a_search_line_alone_refuses(self) -> None:
        self.assertIn("neither accepted form", self.refused(SEARCH))

    # preclose pass 1 survivor 1: unfilled template spans and punctuation-only values
    def test_the_templates_unfilled_search_refuses(self) -> None:
        msg = self.refused("Candidate: pkg — adopt — fits\nSearch: {the public GitHub repository queries "
                           "run on the web, plus package registries, OSS products and hosted services}")
        self.assertIn("placeholder", msg)

    def test_the_templates_unfilled_not_a_build_refuses(self) -> None:
        msg = self.refused("Not a build: {why: a fix or edit inside an existing owner; no new "
                           "component,\nservice, library-shaped module or UI system}")
        self.assertIn("needs a reason", msg)

    def test_a_brace_mid_value_is_prose_and_passes(self) -> None:
        # only a value OPENING with `{` is the template's placeholder (sticky-wicket PATCH)
        self.assertIsNone(self.check("Candidate: pkg — reject — no\nSearch: PyPI for {config} loaders"))
        self.assertIsNone(self.check("Not a build: edits {owner}."))

    def test_punctuation_only_values_refuse(self) -> None:
        self.assertIn("Search:", self.refused("Candidate: pkg — reject — no\nSearch: ."))
        self.assertIn("Search:", self.refused("Candidate: pkg — reject — no\nSearch: `--`"))
        self.assertIn("needs a reason", self.refused("Not a build: ..."))
        self.assertIn("needs a reason", self.refused("Not a build: **"))

    def test_a_placeholder_or_punctuation_candidate_reason_refuses(self) -> None:
        self.assertIn("no reason", self.refused(f"Candidate: pkg — adopt — {{why}}\n{SEARCH}"))
        self.assertIn("does not read", self.refused(f"Candidate: pkg — adopt — ``\n{SEARCH}"))
        self.assertIn("no reason", self.refused(f"Candidate: pkg — adopt — ?!\n{SEARCH}"))

    def test_one_filled_search_among_unfilled_passes(self) -> None:
        self.assertIsNone(self.check(f"Candidate: pkg — adopt — fits\nSearch: {{x}}\n{SEARCH}"))

    # preclose pass 1 survivor 3: a name is required
    def test_an_empty_candidate_name_refuses(self) -> None:
        self.assertIn("names no candidate", self.refused(f"Candidate:  — reject — nothing fits\n{SEARCH}"))
        self.assertIn("names no candidate", self.refused(f"Candidate: `` — reject — nothing fits\n{SEARCH}"))
        self.assertIn("names no candidate", self.refused(f"Candidate: {{name}} — reject — no\n{SEARCH}"))

    # pinned residual, shared with Consumers and Equivalents (#838/#920): no comment parsing
    def test_a_label_inside_an_html_comment_counts(self) -> None:
        self.assertIsNone(self.check("<!--\nNot a build: edits an existing owner.\n-->"))

    # line reading, as _consumers_field._lines does it
    def test_crlf_lines_are_read(self) -> None:
        self.assertIsNone(self.check(f"Candidate: pkg — adopt — fits\r\n{SEARCH}\r\n"))
        self.assertIsNone(self.check("Not a build: a fix.\r\n"))

    def test_bold_labels_are_read(self) -> None:
        self.assertIsNone(self.check(f"**Candidate:** pkg — **adopt** — fits\n**Search:** PyPI"))
        self.assertIsNone(self.check("**Not a build:** a fix."))

    def test_backticked_labels_are_read(self) -> None:
        self.assertIsNone(self.check("`Candidate: pkg — adopt — fits`\n`Search: PyPI`"))
        self.assertIsNone(self.check("`Not a build: a fix.`"))
        self.assertIsNone(self.check(f"Candidate: pkg — `reject` — too big\n{SEARCH}"))

    def test_bulleted_and_indented_forms_pass(self) -> None:
        self.assertIsNone(self.check(f"- Candidate: pkg — adopt — fits\n  - {SEARCH}"))
        self.assertIsNone(self.check(f"  1. candidate: pkg — reject — no\n* {SEARCH}"))
        self.assertIsNone(self.check("* Not a build: a fix."))



class GitHubSearchTests(unittest.TestCase):
    """Every text that asks for an adopt search names public GitHub repositories (harmonic-forge#2197).

    Each clause is pinned by the words around it, so losing one never hides behind another.
    """

    ROOT = Path(__file__).resolve().parents[2]
    WHERE = "public GitHub repositories (WebSearch limited to `github.com`, never `gh search`)"

    def says(self, name: str, *clauses: str) -> None:
        text = " ".join((self.ROOT / name).read_text(encoding="utf-8").split())
        for clause in clauses:
            with self.subTest(file=name, clause=clause[:50]):
                self.assertEqual(text.count(clause), 1)

    def test_the_rule(self) -> None:
        text = (self.ROOT / "rules/universal-lane1.md").read_text(encoding="utf-8")
        span = " ".join(text.split("<!-- R-0107 -->")[1].split("<!-- /R-0107 -->")[0].split())
        self.assertIn(f"Prior art and every adopt search include a systematic search of {self.WHERE}; "
                      "known names or a general web search do not replace it.", span)

    def test_the_rules_summary(self) -> None:
        self.says("tools/rules/registry.toml",
                  f"prior art and every adopt search include a systematic search of {self.WHERE}")

    def test_pitch_inspection(self) -> None:
        self.says("agents/pitch-inspection.md",
                  f"a field where no `Search:` line names a search of {self.WHERE} is a finding",
                  f"your own search includes {self.WHERE}",
                  f"found by a search that includes {self.WHERE}")

    def test_the_other_agents(self) -> None:
        self.says("agents/product-strategy.md",
                  f"A build-vs-adopt call includes a search of {self.WHERE}, and your answer lists the queries.")
        self.says("agents/sticky-wicket.md", f"A search for prior art includes {self.WHERE}.")

    def test_the_handoff_template(self) -> None:
        self.says("templates/lane1-handoff.md",
                  "Search: {the public GitHub repository queries run on the web, plus",
                  f"Search {self.WHERE}, the package registries")


if __name__ == "__main__":
    unittest.main()
