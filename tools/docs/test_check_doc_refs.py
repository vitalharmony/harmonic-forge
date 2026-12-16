"""Tests for the model-free doc existence check (harmonic-forge#1950 AC4).

Each test builds a small checkout and names one kind of thing that does not
exist, so each check has a test that fails when that check is removed.
"""
from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import check_doc_refs  # noqa: E402

REGISTRY = '[[rule]]\nid = "R-0001"\nfile = "rules/a.md"\nstatement = "s"\n'
MISE = '[tasks.check]\nrun = "true"\n[tasks.ci-check]\nrun = "true"\n'
SYNC = ('parser.add_argument("--pull")\nparser.add_argument("--project")\n'
        '# runs git pull --ff-only\n')


class CheckDocRefsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        for rel, text in (("tools/rules/registry.toml", REGISTRY), ("mise.toml", MISE),
                          ("sync_rules.py", SYNC), ("rules/a.md", "a\n"),
                          ("skills/afk/SKILL.md", "---\nname: afk\n---\n"),
                          ("agents/sticky-wicket.md", "---\nname: sticky-wicket\n---\n"),
                          ("scripts/git_commit.py", "\n")):
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def tearDown(self):
        self._tmp.cleanup()

    def misses(self, text: str, rel: str = "README.md") -> list[str]:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return check_doc_refs.check(self.root)

    def test_a_doc_naming_only_real_things_is_clean(self):
        self.assertEqual(self.misses(
            "R-0001 in [`a.md`](rules/a.md \"A\") and `rules/a.md:3`; see skills/afk/ and\n"
            "agents/sticky-wicket.md. Run `mise run ci-check` and\n"
            "`python3 ~/harmonic-forge/sync_rules.py --project . [--pull]`. A slash\n"
            "command `/no-such-skill` and a pattern `rules/*.md` are not paths;\n"
            "`~/harmonic-forge/sync_rules.py` and `~/harmonic-forge/rules/a.md` are.\n"), [])

    def test_issue_case_3_names_both_the_rule_and_the_path(self):
        misses = self.misses("Cites R-9999 and `tools/no_such_file.py`.\n")
        self.assertTrue(any("README.md:1" in m and "R-9999" in m for m in misses), misses)
        self.assertTrue(any("README.md:1" in m and "tools/no_such_file.py" in m
                            for m in misses), misses)

    def test_an_unknown_rule_id_is_a_miss(self):
        self.assertEqual(self.misses("Cites R-9999.\n"),
                         ["README.md:1: rule R-9999 is not in tools/rules/registry.toml"])

    def test_a_nonexistent_backticked_path_is_a_miss(self):
        self.assertEqual(self.misses("See `rules/no-such.md`.\n"),
                         ["README.md:1: path rules/no-such.md does not exist"])

    def test_a_homed_path_is_this_repos_even_at_the_top_level(self):
        """Grammar item 3: the `~/harmonic-forge/` prefix is stripped, then resolved."""
        self.assertEqual(self.misses("See `~/harmonic-forge/rules/no-such.md` and\n"
                                     "`~/harmonic-forge/NO-SUCH.md`.\n"),
                         ["README.md:1: path rules/no-such.md does not exist",
                          "README.md:2: path NO-SUCH.md does not exist"])

    def test_a_nonexistent_link_target_is_a_miss(self):
        self.assertEqual(self.misses("See [here](docs/no-such.md#x).\n"),
                         ["README.md:1: link target docs/no-such.md#x does not exist"])

    def test_a_nonexistent_link_target_with_a_title_is_a_miss(self):
        self.assertEqual(self.misses('See [here](docs/no-such.md "Title").\n'),
                         ["README.md:1: link target docs/no-such.md does not exist"])

    def test_an_unknown_mise_task_is_a_miss(self):
        self.assertEqual(self.misses("Run mise run no-such-task first.\n"),
                         ["README.md:1: mise task no-such-task is not in mise.toml"])

    def test_an_unknown_script_flag_is_a_miss(self):
        self.assertEqual(self.misses("`~/harmonic-forge/sync_rules.py --no-such-flag`\n"),
                         ["README.md:1: sync_rules.py has no flag --no-such-flag"])

    def test_an_optional_bracketed_flag_is_checked(self):
        """Grammar item 6: `[--flag]` is a flag (tools/precheck/README.md's convention)."""
        self.assertEqual(self.misses("`python3 ~/harmonic-forge/sync_rules.py [--nope]`\n"),
                         ["README.md:1: sync_rules.py has no flag --nope"])

    def test_a_flag_must_be_declared_not_merely_present_in_the_text(self):
        """Operator Q3: a prefix of a real flag, or a string in a comment, is no flag."""
        self.assertEqual(self.misses("`python3 ~/harmonic-forge/sync_rules.py --pul`\n"),
                         ["README.md:1: sync_rules.py has no flag --pul"])
        self.assertEqual(self.misses("`python3 ~/harmonic-forge/sync_rules.py --ff-only`\n"),
                         ["README.md:1: sync_rules.py has no flag --ff-only"])

    def test_a_fenced_command_line_is_checked(self):
        (self.root / "tools" / "x").mkdir(parents=True)
        (self.root / "tools" / "x" / "gen.py").write_text('p.add_argument("--check")\n')
        self.assertEqual(self.misses("```\npython3 tools/x/gen.py --check\n"
                                     "python3 tools/x/gen.py --nope\n```\n"),
                         ["README.md:3: tools/x/gen.py has no flag --nope"])

    def test_a_script_with_no_argparse_flags_is_reported_not_guessed(self):
        (self.root / "tools" / "x").mkdir(parents=True)
        (self.root / "tools" / "x" / "bare.py").write_text("import sys\nprint(sys.argv)\n")
        self.assertEqual(self.misses("`python3 tools/x/bare.py --anything`\n"),
                         ["README.md:1: tools/x/bare.py declares no argparse flags to check "
                          "--anything against"])

    def test_declared_unchecked_forms_are_skipped(self):
        """The docstring's unchecked list: each is silently outside the grammar."""
        for text in ("`$HOME/harmonic-forge/tools/gone.py --nope`\n",
                     "`${HOME}/harmonic-forge/tools/gone.py --nope`\n",
                     "`python3 gone.py --nope`\n",
                     "python3 sync_rules.py --nope\n",
                     "```\npython3 ~/harmonic-forge/sync_rules.py --pull \\\n  --nope\n```\n",
                     "Pass --nope to `~/harmonic-forge/sync_rules.py`.\n",
                     "`.github/no-such.yml` and `.claude/skills/lane3-gate/SKILL.md`\n",
                     "`python3 .github/no-such.py --ghost`\n",
                     "`tool/gh/no-such.py`\n"):
            with self.subTest(text=text):
                (self.root / ".github").mkdir(exist_ok=True)
                self.assertEqual(self.misses(text), [])

    def test_any_length_code_span_and_spaced_mise_run_are_checked(self):
        """Reforge pass 2 #3: a code span of any backtick run, and `mise run` with
        any whitespace, are the declared grammar."""
        self.assertEqual(self.misses("``tools/no-such.py`` and `` `rules/a.md` ``\n"),
                         ["README.md:1: path tools/no-such.py does not exist"])
        self.assertEqual(self.misses("`mise  run   no-such-task`\n"),
                         ["README.md:1: mise task no-such-task is not in mise.toml"])
        self.assertEqual(self.misses("`` rules/a.md `` and `mise run check`\n"), [])

    def test_backticks_inside_a_fenced_block_are_not_spans(self):
        """Post-verdict read: a fenced block's backticks are literal text."""
        self.assertEqual(self.misses("```sh\necho ``tools/no-such.py``\n```\n"), [])
        self.assertEqual(self.misses("```\nx\n```\nthen ``tools/no-such.py``\n"),
                         ["README.md:4: path tools/no-such.py does not exist"])

    def test_main_exits_non_zero_on_a_miss_and_zero_when_clean(self):
        """Pass 2 #1: the gate keys on the exit status, so test it."""
        self.misses("Cites R-9999.\n")
        with mock.patch.object(check_doc_refs.check, "__defaults__", (self.root,)), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(check_doc_refs.main(), 1)
            (self.root / "README.md").write_text("Cites R-0001.\n")
            self.assertEqual(check_doc_refs.main(), 0)

    def test_a_missing_script_named_as_this_repos_is_a_miss(self):
        self.assertEqual(self.misses("`~/harmonic-forge/tools/gh/gone.py --bogus`\n"),
                         ["README.md:1: script tools/gh/gone.py does not exist"])
        self.assertEqual(self.misses("```\npython3 tools/gh/gone.py --bogus\n```\n"),
                         ["README.md:2: script tools/gh/gone.py does not exist"])

    def test_a_script_path_in_prose_may_be_another_repos(self):
        self.assertEqual(self.misses("HRSE2's scripts/preclose_check.py moved here.\n"), [])

    def test_a_missing_angle_bracket_link_target_is_a_miss(self):
        self.assertEqual(self.misses("See [x](<docs/no such.md>).\n"),
                         ["README.md:1: link target docs/no such.md does not exist"])

    def test_an_unknown_skill_or_agent_in_prose_is_a_miss(self):
        self.assertEqual(self.misses("Opt into skills/no-such-skill/ or agents/no-such.md.\n"), [
            "README.md:1: skill skills/no-such-skill/ does not exist",
            "README.md:1: agent agents/no-such.md does not exist"])

    def test_a_forge_qualified_skill_or_agent_is_checked(self):
        """Reforge pass 1 #2: `harmonic-forge/` and `~/harmonic-forge/` name this repo."""
        self.assertEqual(self.misses("See harmonic-forge/agents/no-such-agent.md and "
                                     "~/harmonic-forge/skills/ghost/.\n"), [
            "README.md:1: skill skills/ghost/ does not exist",
            "README.md:1: agent agents/no-such-agent.md does not exist"])
        self.assertEqual(self.misses("See harmonic-forge/agents/sticky-wicket.md.\n"), [])
        self.assertEqual(self.misses("See vitalharmony-harmonic-forge/agents/x.md.\n"), [])

    def test_an_hrse_path_passes_in_an_excluded_doc_and_fails_in_readme(self):
        hrse = "HRSE2 posts with `scripts/l1_post.py`.\n"
        self.assertEqual(self.misses(hrse, "docs/onboarding-kyle.md"), [])
        self.assertEqual(self.misses(hrse, "README.md"),
                         ["README.md:1: path scripts/l1_post.py does not exist"])

    def test_scope_is_the_adopter_docs(self):
        for rel in ("README.md", "CONTRIBUTING.md", "harmonic-forge.md",
                    "docs/agent-foundation.md", "docs/reference/x.md", "tools/gh/README.md",
                    "docs/decisions/ADR-001.md", "docs/CONTRACTS.md", "docs/operator-diffs.md",
                    "docs/reference/rules.md"):
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x\n")
        scoped = {str(p.relative_to(self.root)) for p in check_doc_refs.scope_files(self.root)}
        self.assertEqual(scoped, {"README.md", "CONTRIBUTING.md", "harmonic-forge.md",
                                  "docs/agent-foundation.md", "docs/reference/x.md",
                                  "tools/gh/README.md"})


if __name__ == "__main__":
    unittest.main()
