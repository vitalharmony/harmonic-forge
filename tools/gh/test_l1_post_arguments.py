#!/usr/bin/env python3
"""harmonic-forge#1773: one refusal names every argument problem of the chosen
kind, before any git, gh or manifest read, and prints a dry run to fill in."""
import io
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "onboard"))

import _dry_run_failures as drf  # noqa: E402
import l1_post  # noqa: E402
import manifest  # noqa: E402
import surface_dry_run_failures  # noqa: E402

REPO = "vitalharmony/harmonic-forge"
SHA = "a" * 40
#: Every argument each kind requires, as the refusal names it.
REQUIRED = {
    "handoff": ("--file", "--plan-first"),
    "ready-for-l3": ("--file",),
    "sweep": ("--file", "--spec-comment"),
    "ae": ("--file",),
    "ae-and-sweep": ("--ae-file", "--sweep-file", "--spec-comment"),
    "rework": ("--file", "--rework-kind"),
    "carry-forward": ("--file", "--from-sha", "--pass-comment"),
    "retest": ("--file", "--gate-result"),
}


class PastArguments(Exception):
    """`resolve_repo` was reached: the argument stage let the call through."""


class Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.body = Path(tmp.name) / "body.md"
        self.body.write_text("body\n", encoding="utf-8")
        env = mock.patch.dict(os.environ, {"LANE": "1", "L1_POST_ENTRY": "mise run l1-post --"})
        env.start()
        self.addCleanup(env.stop)

    def refused(self, *argv: str) -> str:
        """The refusal text. Any process, manifest read or identity call fails the test."""
        never = AssertionError("the argument stage went past local checks")
        with mock.patch.object(sys, "argv", ["l1_post.py", *argv]), \
                mock.patch.object(subprocess, "run", side_effect=never), \
                mock.patch.object(subprocess, "Popen", side_effect=never), \
                mock.patch.object(manifest, "raw_entries", side_effect=never), \
                mock.patch.object(l1_post, "resolve_repo", side_effect=never), \
                mock.patch.object(l1_post, "apply_project_identity", side_effect=never), \
                self.assertRaises(SystemExit) as caught:
            l1_post.main()
        return str(caught.exception)

    def passes(self, argv: list[str]) -> None:
        with mock.patch.object(sys, "argv", ["l1_post.py", *argv]), \
                mock.patch.object(l1_post, "resolve_repo", side_effect=PastArguments), \
                self.assertRaises(PastArguments):
            l1_post.main()

    @staticmethod
    def template(refusal: str) -> list[str]:
        entry, command = refusal.splitlines()[-1].strip().split(" -- ", 1)
        assert entry == "mise run l1-post", refusal
        return shlex.split(command)

    def fill(self, argv: list[str]) -> list[str]:
        values = {"--issue": "7", "--sha": SHA, "--branch": "feat/7-x", "--plan-first": "false",
                  "--spec-comment": "11", "--rework-kind": "rebase", "--from-sha": "b" * 40,
                  "--pass-comment": "12", "--gate-result": "13", "--file": str(self.body),
                  "--ae-file": str(self.body), "--sweep-file": str(self.body)}
        return [values[argv[i - 1]] if token.startswith("<") else token for i, token in enumerate(argv)]


class OneRefusal(Case):
    def test_the_issues_example_names_all_five_and_makes_no_call(self) -> None:
        refusal = self.refused("--kind", "handoff", "--repo", REPO, "--dry-run")
        self.assertIn("[l1-post] 5 problems:", refusal)
        for flag in ("--issue is required", "--sha is required", "--branch is required",
                     "must declare --plan-first", "--kind handoff requires --file"):
            self.assertIn(flag, refusal)

    def test_every_kind_names_all_it_requires_and_its_template_passes(self) -> None:
        self.assertEqual(set(REQUIRED), set(l1_post.KIND_FLAGS))
        for kind, flags in REQUIRED.items():
            with self.subTest(kind=kind):
                refusal = self.refused("--kind", kind, "--repo", REPO)
                problems = refusal.split("\nRun this first")[0]
                for flag in ("--issue", "--sha", "--branch", *flags):
                    self.assertIn(flag, problems)
                command = self.template(refusal)
                self.assertEqual(command[-1], "--dry-run")
                self.passes(self.fill(command))

    def test_each_required_argument_is_refused_when_it_alone_is_missing(self) -> None:
        for kind, flags in REQUIRED.items():
            whole = self.fill(self.template(self.refused("--kind", kind, "--repo", REPO)))
            for flag in ("--issue", "--sha", "--branch", *flags):
                with self.subTest(kind=kind, flag=flag):
                    at = whole.index(flag)
                    refusal = self.refused(*whole[:at], *whole[at + 2:])
                    self.assertNotIn(" problems:", refusal)
                    self.assertIn(flag, refusal.split("\nRun this first")[0])

    def test_a_positional_issue_is_named_beside_the_missing_flag(self) -> None:
        refusal = self.refused("1773", "--kind", "ae", "--repo", REPO, "--sha", SHA,
                               "--branch", "b", "--file", str(self.body))
        self.assertIn("2 problems:", refusal)
        self.assertIn("unrecognized arguments: 1773", refusal)
        self.assertIn("--issue is required", refusal)

    def test_an_unknown_flag_never_passes(self) -> None:
        self.assertIn("unrecognized arguments: --ki", self.refused(
            "--kind", "ae", "--issue", "7", "--sha", SHA, "--branch", "b", "--file", str(self.body), "--ki"))

    def test_the_four_faults_of_1452s_replay_are_one_refusal(self) -> None:
        refusal = self.refused("--dry-run", "--repo", "o/r", "--issue", "7", "--kind", "rework", "--sha", "HEAD",
                               "--branch", "b", "--spec-comment", "5", "--ack-overlap", " ")
        self.assertIn("4 problems:", refusal)
        for part in ("--spec-comment is valid only", "--ack-overlap requires a non-empty reason",
                     "--kind rework requires --rework-kind", "--kind rework requires --file"):
            self.assertIn(part, refusal)

    def test_a_body_file_that_is_missing_or_a_symlink_is_named_with_its_flag(self) -> None:
        link = self.body.with_name("link.md")
        link.symlink_to(self.body)
        refusal = self.refused("--kind", "ae-and-sweep", "--issue", "7", "--sha", SHA, "--branch", "b",
                               "--spec-comment", "5", "--ae-file", str(link), "--sweep-file", "/nonexistent.md")
        self.assertIn("2 problems:", refusal)
        self.assertIn(f"regular, non-symlink file (--ae-file {link})", refusal)
        self.assertIn("regular, non-symlink file (--sweep-file /nonexistent.md)", refusal)

    def test_both_retest_faults_and_a_common_one_are_flat_entries(self) -> None:
        with mock.patch.dict(os.environ, {"LANE": "2"}):
            refusal = self.refused("--kind", "retest", "--sha", SHA, "--branch", "b", "--file", str(self.body))
        self.assertIn("3 problems:", refusal)
        self.assertEqual(refusal.count("problems:"), 1)
        for part in ("--issue is required", "is Lane 1's alone", "requires --gate-result"):
            self.assertIn(part, refusal)

    def test_a_marker_in_the_milestone_ack_and_a_bad_prod_run_are_named(self) -> None:
        refusal = self.refused("--kind", "ae", "--issue", "7", "--sha", SHA, "--branch", "b",
                               "--file", str(self.body), "--prod-run", "nonsense",
                               "--milestone-ack", "<!-- l1-post v1; kind=ae -->")
        self.assertIn("3 problems:", refusal)
        self.assertIn("--prod-run: ", refusal)
        self.assertIn("--milestone-ack is valid only", refusal)
        self.assertIn("reserved", refusal)
        self.assertIn("(--milestone-ack)", refusal)

    def test_a_missing_kind_is_a_usage_error_that_names_the_other_three(self) -> None:
        with mock.patch.object(sys, "argv", ["l1_post.py", "--repo", REPO, "--dryrun"]), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr, \
                self.assertRaises(SystemExit) as caught:
            l1_post.main()
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("required: --issue, --kind, --sha, --branch; unrecognized arguments: --dryrun",
                      stderr.getvalue())

    def test_an_unreadable_body_is_one_problem_beside_the_others(self) -> None:
        latin = self.body.with_name("latin.md")
        latin.write_bytes(b"caf\xe9\n")
        for body, reason in ((str(latin), "can't decode byte 0xe9"), ("# A body, not a path " * 150, "too long")):
            with self.subTest(reason=reason):
                refusal = self.refused("--kind", "handoff", "--repo", REPO, "--file", body, "--dry-run")
                self.assertIn("5 problems:", refusal)
                self.assertIn("cannot read body file: ", refusal)
                self.assertIn(reason, refusal)
                self.assertLess(len(refusal), 2000)
                self.assertIn("<path to the body file>", self.template(refusal))

    def test_the_template_keeps_every_flag_the_call_gave(self) -> None:
        cases = {
            "handoff": ["--plan-first", "true", "--mutates-live", "--cross-repo", "--milestone-ack", "why",
                        "--ack-overlap", "why not"],
            "ae": ["--spec-comment", "55", "--prod-run", "count-label=Foo", "--ack-no-pr-required", "why"],
            "rework": ["--rework-kind", "correction", "--amendment", "design"],
        }
        for kind, given in cases.items():
            with self.subTest(kind=kind):
                command = self.template(self.refused("--kind", kind, "--repo", REPO, "--issue", "7", "--sha", SHA,
                                                     "--file", str(self.body), *given))
                self.assertEqual(sorted(command), sorted([
                    "--kind", kind, "--repo", REPO, "--issue", "7", "--sha", SHA, "--branch", "<branch>",
                    "--file", str(self.body), *given, "--dry-run"]))
                self.passes(self.fill(command))

    def test_the_template_drops_a_flag_the_kind_refuses_and_asks_again_for_a_bad_value(self) -> None:
        command = self.template(self.refused(
            "--kind", "rework", "--repo", REPO, "--issue", "7", "--sha", SHA, "--branch", "b",
            "--rework-kind", "rebase", "--file", "/nonexistent.md", "--spec-comment", "5", "--gate-result", "6",
            "--ack-overlap", " "))
        self.assertNotIn("--spec-comment", command)
        self.assertNotIn("--gate-result", command)
        self.assertEqual(command[command.index("--ack-overlap") + 1], "<reason>")
        self.assertEqual(command[command.index("--file") + 1], "<path to the body file>")

    def test_the_printed_command_never_passes_until_it_is_edited(self) -> None:
        whole = ["--kind", "handoff", "--repo", REPO, "--issue", "7", "--sha", SHA, "--branch", "b",
                 "--file", str(self.body), "--plan-first", "false"]
        for extra in (["--ack-overlap", " "], ["--ack-no-pr-required", ""], ["--milestone-ack", " "],
                      ["--mutate-live"], ["--ack-overlap", "moved", "on", "purpose"]):
            with self.subTest(extra=extra):
                command = self.template(self.refused(*whole, *extra))
                self.refused(*command)
        self.assertEqual(command[-2:], ["on", "purpose"])
        self.refused(*self.template(self.refused(
            "--kind", "carry-forward", "--repo", REPO, "--issue", "7", "--sha", SHA, "--branch", "b",
            "--file", str(self.body), "--pass-comment", "1")))

    def test_a_value_starting_with_a_dash_survives_the_template(self) -> None:
        command = self.template(self.refused("--kind", "ae", "--repo", REPO, "--issue", "7", "--sha", SHA,
                                             "--file", str(self.body), "--ack-overlap=-because"))
        self.assertIn("--ack-overlap=-because", command)
        self.passes(self.fill(command))

    def recorded(self, *argv: str) -> list[tuple[str, dict]]:
        """`(slug, data)` of every record a run through the real entry point writes."""
        written = []
        with mock.patch.object(sys, "argv", ["l1_post.py", *argv]), \
                mock.patch.object(drf, "_write", side_effect=lambda slug, data, sid: written.append((slug, data))), \
                mock.patch.object(l1_post, "resolve_repo", side_effect=PastArguments), \
                self.assertRaises(SystemExit):
            drf.run(l1_post.main, lambda value: value)
        return written

    def test_a_real_posts_usage_error_is_recorded_as_unparsed(self) -> None:
        whole = ["--kind", "ae", "--repo", REPO, "--issue", "7", "--sha", SHA, "--branch", "b",
                 "--file", str(self.body)]
        cases = {"--dryrun": [*whole, "--dryrun"], "--branch": [*whole[:8], *whole[10:]], "--kind": whole[2:]}
        for named, argv in cases.items():
            with self.subTest(named=named):
                (slug, data), = self.recorded(*argv)
                self.assertEqual(slug, drf.UNPARSED)
                self.assertIn(named, data["text"])

    def test_a_real_posts_other_refusal_is_not_recorded(self) -> None:
        self.assertEqual(self.recorded("--kind", "ae", "--repo", REPO, "--issue", "7", "--sha", SHA,
                                       "--branch", "b"), [])

    def test_the_next_prompt_notice_names_every_problem(self) -> None:
        (_, data), = self.recorded("--kind", "handoff", "--repo", REPO, "--ack-overlap", " ",
                                   "--file", "/nonexistent.md", "--dry-run", "x" * 600)
        notice = surface_dry_run_failures._line(data)
        for part in ("7 problems:", "--issue is required", "--sha is required", "--branch is required",
                     "must declare --plan-first", "--ack-overlap requires", "--file must name"):
            self.assertIn(part, notice)
        self.assertNotIn("Run this first", notice)

    def test_a_dry_run_with_no_issue_is_recorded_under_none(self) -> None:
        """Accepted (the handoff, step 5): the session is shown `<repo>#None`."""
        recorded = []
        with mock.patch.object(sys, "argv", ["l1_post.py", "--kind", "ae", "--repo", REPO, "--dry-run"]), \
                mock.patch.object(drf, "record", side_effect=lambda *a, **k: recorded.append(a)), \
                self.assertRaises(SystemExit):
            drf.run(l1_post.main, lambda value: value)
        self.assertEqual(recorded[0][:4], (REPO, None, "ae", ""))
        self.assertIn("--issue is required", recorded[0][4])


if __name__ == "__main__":
    unittest.main()
