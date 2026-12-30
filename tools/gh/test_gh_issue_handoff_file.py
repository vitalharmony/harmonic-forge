"""harmonic-forge#1751: `gh_issue.py --handoff-file` checks the handoff before
filing, then files and posts it in one pass.

Every test sets HARMONIC_FORGE_TESTING and redirects the owed store, the pitch
receipts and the precheck gate store to a temp directory (precondition 2). No
test makes a live gh or git call: the board read, the milestone read, the
prior-owner search, creation, the board write, origin/main's resolution, the
world checks and the child `mise run l1-post` are all stubbed.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["HARMONIC_FORGE_TESTING"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _caller_path
import gh_issue
import l1_post
import pitch_receipt
from test_gh_call_guard import setUpModule  # noqa: F401

FORGE = "vitalharmony/harmonic-forge"
HRSE = "vitalharmony/hrse"
NUMBER = 4242
SCRIPT = str(Path(gh_issue.__file__).resolve())
SHA_PRE, SHA_POST = "a" * 40, "b" * 40
FIELDS = json.dumps({"totalCount": 4, "fields": [
    {"name": "Title"},
    {"name": "Tier", "options": [{"name": "fast"}, {"name": "standard"}, {"name": "deep"}]},
    {"name": "Theme", "options": [{"name": "Tooling"}, {"name": "Product"}]},
    {"name": "Venture", "options": [{"name": "Platform"}, {"name": "Other"}]},
]})
FILLER = "A documented value, per `git grep -n value` (l1_post.py:94), verified-live."
SECTIONS = {
    "Consumers and Equivalents": "No index entry applies: none of these readers is indexed.\n"
                                 "Search: `git grep -n value`",
    "External Equivalents": "Not a build: fixture.",
}


def handoff(repo: str = FORGE, *, ui: str = "none", issue_url: str | None = None,
            extra: str = "", affected: str | None = None) -> str:
    url = issue_url if issue_url is not None else f"https://github.com/{repo}/issues/{{ISSUE}}"
    sections = {**SECTIONS, "Issue": f"- GitHub: {url}\n- Labels: tooling"}
    if affected is not None:
        sections["Affected Files"] = affected
    body = "\n\n".join(f"### {h}\n{sections.get(h, FILLER)}" for h in l1_post.HANDOFF_HEADINGS)
    return ("## Handoff: [Issue #ISSUE — a fixture]\n\n**Scope:** a fixture scope.\n"
            "**Next:** Lane 2 implements.\n**Threat model:** good-faith\n"
            f"**UI change:** {ui}\n{extra}\n{body}\n")


def _completed(stdout: str = "", returncode: int = 0):
    class R:
        pass
    r = R()
    r.stdout, r.stderr, r.returncode = stdout, "", returncode
    return r


class Harness(unittest.TestCase):
    """Drives `gh_issue.main()` with every external edge stubbed."""

    REPO = FORGE
    MILESTONES = {"0.3": 1, "Later": 2}

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.handoff_path = self.tmp / "handoff.md"
        self.handoff_path.write_text(handoff(self.REPO), encoding="utf-8")
        self.body_path = self.tmp / "body.md"
        self.body_path.write_text("An issue body.\n", encoding="utf-8")
        self.l1_calls: list[tuple[list[str], Path]] = []
        self.l1_codes = {"dry": 0, "real": 0}
        self.discharge_on_post = True
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        # Precondition 2: every store this mode writes is a temp directory.
        stack.enter_context(patch.dict(os.environ, {
            "HARMONIC_FORGE_TESTING": "1", "CLAUDE_CODE_SESSION_ID": "sess-1751",
            "PRECHECK_GATE_DIR": str(self.tmp / "gate")}))
        stack.enter_context(patch.object(gh_issue.handoff_owed, "OWED_DIR", self.tmp / "owed"))
        stack.enter_context(patch.object(pitch_receipt, "receipt_dir", lambda: self.tmp / "pitch"))
        stack.enter_context(patch.object(_caller_path, "CONSUMED", None))
        self.mocks = {}
        targets = {
            "gh_issue.refuse_overlay_only_board": {},
            "gh_issue.apply_project_identity": {},
            "gh_issue.fetch_milestones": {"return_value": dict(self.MILESTONES)},
            "gh_issue.release_lines": {"return_value": "0.3: a fixture release"},
            "gh_issue.find_prior_owners": {"return_value": []},
            "gh_issue.find_open_followups": {"return_value": []},
            "gh_issue.resolve_board_for_repo": {"return_value": ("o", "1")},
            "gh_issue_common._run_board": {"return_value": _completed(FIELDS)},
            "gh_issue.create_issue": {"return_value": f"https://github.com/{self.REPO}/issues/{NUMBER}"},
            "gh_issue._route_at_filing": {"return_value": None},
            "gh_issue.add_to_board": {"return_value": True},
            "gh_issue_handoff._origin_main_sha": {"side_effect": [(SHA_PRE, ""), (SHA_POST, "")] * 4},
            "gh_issue_handoff._run_l1_post": {"side_effect": self._fake_l1_post},
        }
        for target, kw in targets.items():
            self.mocks[target.rpartition(".")[2]] = stack.enter_context(patch(target, **kw))
        # `_handoff_board` looks the board up from its own file; both see one mock.
        stack.enter_context(patch("gh_issue_handoff.resolve_board_for_repo",
                                  self.mocks["resolve_board_for_repo"]))
        self.mocks["world"] = stack.enter_context(patch.object(l1_post, "branch_world_checks"))
        self.mocks["home"] = stack.enter_context(
            patch.object(l1_post.ui_grant.imc_waiver, "is_home_repo", return_value=False))
        self._stack = stack

    def _fake_l1_post(self, l1_args: list[str], cwd: Path) -> int:
        """The child `mise run l1-post`: a clean real post discharges the
        obligation, as `l1_post._discharge_handoff_owed` does."""
        self.l1_calls.append((list(l1_args), cwd))
        if "--dry-run" in l1_args:
            return self.l1_codes["dry"]
        code = self.l1_codes["real"]
        if code == 0 and self.discharge_on_post:
            gh_issue.handoff_owed.discharge(self.REPO, NUMBER)
        return code

    def argv(self, *extra: str, drop: tuple[str, ...] = ()) -> list[str]:
        pairs = [("--repo", self.REPO), ("--title", "One pass filing fixture title"),
                 ("--body-file", str(self.body_path)), ("--labels", "tooling"),
                 ("--milestone", "0.3"), ("--tier", "fast"), ("--theme", "Tooling"),
                 ("--venture", "Platform"), ("--handoff-file", str(self.handoff_path)),
                 ("--plan-first", "false")]
        out: list[str] = []
        for flag, value in pairs:
            if flag not in drop:
                out += [flag, value]
        return out + list(extra)

    def run_main(self, argv: list[str], *, receipt: bool = False) -> tuple[int, str, str]:
        """One `main()` run. `receipt=False` passes the precheck backstop (its
        own tests use the real one); True runs it for real."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(sys, "argv", [SCRIPT, *argv]))
            if not receipt:
                stack.enter_context(patch.object(gh_issue._preflight, "require", return_value=None))
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            try:
                code = gh_issue.main()
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def owed(self) -> list[dict]:
        return gh_issue.handoff_owed.outstanding("sess-1751")

    @property
    def filled(self) -> Path:
        return self.tmp / f"handoff.{NUMBER}.md"

    def assert_refused_before_creation(self, code, err: str, *needles: str) -> None:
        self.assertEqual(code, 2, err)
        self.mocks["create_issue"].assert_not_called()
        self.assertEqual(self.l1_calls, [])
        self.assertEqual(self.owed(), [])
        for needle in needles:
            self.assertIn(needle, err)


class BoardFieldsBeforeCreation(Harness):
    def test_tc1_missing_theme_refuses_listing_the_live_options(self):
        """TC1 / AC3: no --theme exits 2, creates nothing, lists the options."""
        code, _, err = self.run_main(self.argv(drop=("--theme",)))
        self.assert_refused_before_creation(code, err, "--theme is required",
                                            "Valid options: Product, Tooling")

    def test_ac3_an_invalid_option_refuses_listing_the_live_options(self):
        code, _, err = self.run_main(self.argv("--theme", "Bogus"))
        self.assert_refused_before_creation(code, err, "Theme has no option 'Bogus'",
                                            "Valid options: Product, Tooling")


class PlaceholderBeforeCreation(Harness):
    def test_tc2_no_placeholder_refuses_before_any_read(self):
        self.handoff_path.write_text(
            handoff(issue_url=f"https://github.com/{FORGE}/issues/1").replace("#ISSUE", "#1"),
            encoding="utf-8")
        code, _, err = self.run_main(self.argv())
        self.assert_refused_before_creation(code, err, "no `{ISSUE}` or `#ISSUE` placeholder")
        self.mocks["fetch_milestones"].assert_not_called()

    def test_the_issue_url_must_carry_the_placeholder(self):
        self.handoff_path.write_text(handoff(issue_url=f"https://github.com/{FORGE}/issues/1"),
                                     encoding="utf-8")
        code, _, err = self.run_main(self.argv())
        self.assert_refused_before_creation(code, err, "`### Issue` section has no GitHub URL")

    def test_an_issue_underscore_placeholder_outside_a_fence_refuses(self):
        """Pitch-inspection change 7: `ISSUE_<WORD>` is never filled, so it refuses."""
        self.handoff_path.write_text(handoff(extra="See ISSUE_NUMBER for the follow-up.\n"),
                                     encoding="utf-8")
        code, _, err = self.run_main(self.argv())
        self.assert_refused_before_creation(code, err, "`ISSUE_NUMBER`")

    def test_a_lowercase_issue_url_placeholder_refuses(self):
        """F1751 preclose pass 1: the filler fills `{ISSUE}` only, so a lowercase
        `{issue}` in the Issue URL is not a placeholder and refuses."""
        self.handoff_path.write_text(
            handoff(issue_url=f"https://github.com/{FORGE}/issues/{{issue}}"), encoding="utf-8")
        code, _, err = self.run_main(self.argv())
        self.assert_refused_before_creation(code, err, "`### Issue` section has no GitHub URL")

    def test_a_suffixed_issue_url_placeholder_refuses(self):
        """F1751 sticky-wicket PATCH: `{ISSUE}suffix` would fill to a URL that is
        not the new issue's, so it is not the Issue URL's placeholder."""
        for suffix in ("suffix", "-x", "_x", "0"):
            with self.subTest(suffix=suffix):
                self.handoff_path.write_text(handoff(
                    issue_url=f"https://github.com/{FORGE}/issues/{{ISSUE}}{suffix}"),
                    encoding="utf-8")
                code, _, err = self.run_main(self.argv())
                self.assert_refused_before_creation(code, err,
                                                    "`### Issue` section has no GitHub URL")

    def test_the_pre_issue_checks_read_the_filled_handoff(self):
        """F1751 preclose pass 1: every pre-issue check reads the handoff with
        its placeholders filled, as the child l1-post will."""
        seen: list[str] = []
        real = l1_post.validate_handoff

        def capture(body, *a, **kw):
            seen.append(body)
            return real(body, *a, **kw)
        with patch.object(l1_post, "validate_handoff", side_effect=capture):
            code, _, err = self.run_main(self.argv("--dry-run"))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(seen), 1)
        self.assertNotRegex(seen[0], r"\{ISSUE\}|#ISSUE\b")
        self.assertIn(f"/issues/{l1_post._PRE_ISSUE_SENTINEL}", seen[0])

    def test_fill_leaves_fenced_placeholders_and_fills_the_rest(self):
        body = "Issue #ISSUE at /issues/{ISSUE}\n```\nquoted {ISSUE} and #ISSUE\n```\n"
        self.assertEqual(l1_post.fill_issue_placeholders(body, 7),
                         "Issue #7 at /issues/7\n```\nquoted {ISSUE} and #ISSUE\n```\n")


class PitchVerdictBeforeCreation(Harness):
    def test_ac4_a_tooling_exception_label_refuses_naming_the_two_step_path(self):
        code, _, err = self.run_main(self.argv("--labels", "tooling-exception"))
        self.assert_refused_before_creation(code, err, "R-0238 trigger 4", "two-step path",
                                            "pitch_receipt.py record --issue <N> --check7 <clear|trip>")

    def test_ac4_not_a_build_creating_a_file_refuses(self):
        self.handoff_path.write_text(handoff(affected=(
            "| File | Lines | Change type |\n|---|---|---|\n| tools/x.py | new | Create |")),
            encoding="utf-8")
        code, _, err = self.run_main(self.argv())
        self.assert_refused_before_creation(code, err, "R-0238 trigger 6", "two-step path")


class MilestoneAndUiBeforeCreation(Harness):
    MILESTONES = {"0.3": 1, "0.4": 2, "Later": 3}

    def test_ac5_a_parking_milestone_refuses_naming_both_routes(self):
        code, _, err = self.run_main(self.argv("--milestone", "0.4"))
        self.assert_refused_before_creation(code, err, "parking milestone",
                                            "--deferral-trigger", "--parked-with-handoff")

    def test_a_title_that_is_no_release_prints_one_milestone_refusal(self):
        """harmonic-forge#2254: the parking routes are refused for it too, so none is offered."""
        self.mocks["fetch_milestones"].return_value = {**self.MILESTONES, "Platform": 4}
        code, _, err = self.run_main(self.argv("--milestone", "Platform"))
        self.assert_refused_before_creation(code, err, "it is not a numbered release")
        # A real run stops at its first refusal; only a dry run would print a second.
        code, _, err = self.run_main(self.argv("--dry-run", "--milestone", "Platform"))
        self.assertNotEqual(code, 0)
        self.mocks["create_issue"].assert_not_called()
        self.assertEqual(err.count("[GH] defect: "), 1, err)
        self.assertIn("it is not a numbered release", err)

    def test_ac5_a_ui_change_refuses_naming_awaiting_ui_grant(self):
        self.mocks["home"].return_value = True
        self.handoff_path.write_text(handoff(ui="replaces the queue panel"), encoding="utf-8")
        code, _, err = self.run_main(self.argv())
        self.assert_refused_before_creation(code, err, "--handoff-exception awaiting-ui-grant")


class BoardMustResolve(Harness):
    def test_a_repo_with_no_board_refuses_before_creation(self):
        self.mocks["resolve_board_for_repo"].return_value = ("", "")
        code, _, err = self.run_main(self.argv())
        self.assert_refused_before_creation(code, err, "no project board is configured")

    def test_an_unresolved_board_refuses_before_creation(self):
        self.mocks["resolve_board_for_repo"].side_effect = SystemExit("[GH] No project board mapped")
        code, _, err = self.run_main(self.argv())
        self.assert_refused_before_creation(code, err, "does not resolve")


class FlagShape(Harness):
    def test_handoff_flags_without_handoff_file_refuse(self):
        for extra in (["--plan-first", "true"], ["--mutates-live"]):
            code, _, err = self.run_main(self.argv(*extra, drop=("--handoff-file", "--plan-first")))
            self.assert_refused_before_creation(code, err, "valid only with --handoff-file")

    def test_a_board_override_refuses(self):
        """F1751 preclose pass 1: l1-post checks the projects.toml board, so an
        override board would pass here and refuse after creation."""
        for extra in (["--project-owner", "o2", "--project-number", "9"],
                      ["--project-owner", "o2"], ["--project-number", "9"]):
            code, _, err = self.run_main(self.argv(*extra))
            self.assert_refused_before_creation(code, err, "--project-owner/--project-number "
                                                           "are refused with it")

    def test_milestone_ack_is_not_an_option(self):
        """F1751 sticky-wicket PATCH: --milestone-ack is deleted (R-0381). A
        parking milestone refuses before creation whatever an ack says, so its
        one effect was skipping the child's milestone check."""
        for extra in (["--milestone-ack", "r"], ["--milestone-ack=-late"]):
            with self.subTest(extra=extra):
                code, _, err = self.run_main(self.argv(*extra))
                self.assert_refused_before_creation(code, err, "unrecognized arguments")

    def test_mutates_live_refuses_naming_the_two_step_path(self):
        """F1751 preclose pass 1 / AC4: an R-0109 trigger the handoff declares."""
        code, _, err = self.run_main(self.argv("--mutates-live"))
        self.assert_refused_before_creation(code, err, "R-0109",
                                            "pitch_receipt.py record --issue <N> --check7 <clear|trip>")

    def test_plan_first_is_required(self):
        code, _, err = self.run_main(self.argv(drop=("--plan-first",)))
        self.assert_refused_before_creation(code, err, "requires --plan-first")

    def test_the_other_discharge_routes_refuse(self):
        for extra in (["--handoff-exception", "parent-epic", "--handoff-exception-reason", "r"],
                      ["--deferral-trigger", "t", "--deferral-owner", "o"],
                      ["--parked-with-handoff", "later"]):
            code, _, err = self.run_main(self.argv(*extra))
            self.assert_refused_before_creation(code, err, "Pass one")


class OnePass(Harness):
    def test_tc6_dry_run_then_the_real_run_files_and_posts(self):
        """TC6 / AC6 / AC7, with the real precheck receipt."""
        code, out, err = self.run_main(self.argv("--dry-run"), receipt=True)
        self.assertEqual(code, 0, err)
        self.assertIn("dry run clean", out)
        self.mocks["create_issue"].assert_not_called()
        code, _, err = self.run_main(self.argv(), receipt=True)
        self.assertEqual(code, 0, err)
        self.mocks["create_issue"].assert_called_once()
        self.mocks["add_to_board"].assert_called_once()
        filled = self.filled.read_text(encoding="utf-8")
        self.assertNotRegex(filled, r"\{ISSUE\}|#ISSUE\b")
        self.assertIn(f"https://github.com/{FORGE}/issues/{NUMBER}", filled)
        self.assertIn(f"[Issue #{NUMBER} —", filled)
        # Dry run first, then the identical post without it.
        self.assertEqual(len(self.l1_calls), 2, self.l1_calls)
        (dry, _), (real, _) = self.l1_calls
        self.assertEqual(dry, [*real, "--dry-run"])
        self.assertNotIn("--dry-run", real)
        self.assertEqual(real[real.index("--file") + 1], str(self.filled))
        self.assertEqual(real[real.index("--branch") + 1], "main")
        self.assertEqual(self.owed(), [])

    def test_the_sha_is_re_resolved_immediately_before_the_child_dry_run(self):
        """Pitch-inspection change 3: the child attests the post-create origin/main."""
        code, _, err = self.run_main(self.argv())
        self.assertEqual(code, 0, err)
        self.assertEqual(self.mocks["_origin_main_sha"].call_count, 2)
        self.assertEqual(self.mocks["world"].call_args.args[1], SHA_PRE)
        for l1_args, _ in self.l1_calls:
            self.assertEqual(l1_args[l1_args.index("--sha") + 1], SHA_POST)


class OwedOnFailure(Harness):
    def _assert_owed_on_filled(self, err: str) -> None:
        owed = self.owed()
        self.assertEqual([e["issue"] for e in owed], [NUMBER], err)
        route = owed[0]["route"]
        self.assertEqual(route["file"], str(self.filled))
        command = gh_issue.handoff_owed.discharge_command(FORGE, NUMBER, route)
        self.assertIn(f"--file {self.filled}", command)
        self.assertNotIn("<handoff.md>", command)
        self.assertIn("Do not re-run this filing command", err)

    def test_tc7_a_failed_board_write_posts_nothing_and_stays_owed(self):
        self.mocks["add_to_board"].return_value = False
        code, _, err = self.run_main(self.argv())
        self.assertEqual(code, 1, err)
        self.assertEqual(self.l1_calls, [])
        self.assertTrue(self.filled.is_file())
        self._assert_owed_on_filled(err)

    def test_tc8_a_refused_child_dry_run_posts_nothing_and_stays_owed(self):
        self.l1_codes["dry"] = 1
        code, _, err = self.run_main(self.argv())
        self.assertEqual(code, 1, err)
        self.assertEqual(len(self.l1_calls), 1)
        self.assertIn("--dry-run", self.l1_calls[0][0])
        self.assertIn("handoff dry run", err)
        self._assert_owed_on_filled(err)

    def test_a_failed_post_says_check_the_thread_and_names_the_stale_clear(self):
        self.l1_codes["real"] = 1
        code, _, err = self.run_main(self.argv())
        self.assertEqual(code, 1, err)
        self.assertIn(f"check https://github.com/{FORGE}/issues/{NUMBER} first", err)
        self.assertIn(f"clear --key {FORGE}#{NUMBER} --reason stale", err)
        self._assert_owed_on_filled(err)

    def test_an_existing_filled_file_is_never_named_by_the_route(self):
        """F1751 preclose pass 1: a file already at the filled path (another
        repo's issue N) is left alone, nothing posts, and the owed route names
        no file, so its repair command cannot post that file."""
        self.filled.write_text("another issue's handoff\n", encoding="utf-8")
        code, _, err = self.run_main(self.argv())
        self.assertEqual(code, 1, err)
        self.assertEqual(self.l1_calls, [])
        self.assertEqual(self.filled.read_text(encoding="utf-8"), "another issue's handoff\n")
        owed = self.owed()
        self.assertEqual([e["issue"] for e in owed], [NUMBER], err)
        self.assertNotIn("file", owed[0]["route"])
        command = gh_issue.handoff_owed.discharge_command(FORGE, NUMBER, owed[0]["route"])
        self.assertIn("--file <handoff.md>", command)
        self.assertNotIn(str(self.filled), command)
        self.assertIn("filled handoff", err)

    def test_a_post_that_leaves_the_obligation_is_unconfirmed(self):
        self.discharge_on_post = False
        code, _, err = self.run_main(self.argv())
        self.assertEqual(code, 1, err)
        self.assertIn("unconfirmed", err)
        self._assert_owed_on_filled(err)


class PrecheckReceipt(Harness):
    def test_tc9_the_real_run_without_a_dry_run_receipt_refuses(self):
        code, _, err = self.run_main(self.argv(), receipt=True)
        self.assert_refused_before_creation(code, err, "no live precheck receipt")

    def test_a_mise_run_dry_run_unlocks_the_mise_real_run(self):
        """F1751 preclose pass 1: under `mise run gh-new-issue` the wrapper's
        `--repo` is dropped from the receipt and bound through `extra`."""
        with patch.dict(os.environ, {"MISE_TASK_NAME": "gh-new-issue"}):
            code, _, err = self.run_main(self.argv("--dry-run"), receipt=True)
            self.assertEqual(code, 0, err)
            code, _, err = self.run_main(self.argv(), receipt=True)
        self.assertEqual(code, 0, err)
        self.mocks["create_issue"].assert_called_once()

    def test_main_keys_the_receipt_on_the_typed_args_under_mise(self):
        """F1751 sticky-wicket PATCH: the receipt the gate's typed `mise run
        gh-new-issue -- <args> --dry-run` call records (no --repo) unlocks
        `main()` run with the wrapper's --repo in front, so `main` must key on
        gate_argv(), not raw sys.argv."""
        typed = self.argv(drop=("--repo",))
        with patch.dict(os.environ, {"MISE_TASK_NAME": "gh-new-issue"}):
            code, _, err = self.run_main(self.argv("--dry-run"), receipt=True)
        self.assertEqual(code, 0, err)
        # The receipt main() recorded is the one the typed call (no --repo) consumes.
        self.assertIsNone(gh_issue._preflight.require(
            gh_issue.TOOL_PATH, typed, extra=self.REPO))

    def test_a_mise_refusal_names_the_mise_dry_run(self):
        """F1751 sticky-wicket PATCH: under mise the refusal's repair is the mise
        command, which supplies --repo; the bare script without it exits 2."""
        with patch.dict(os.environ, {"MISE_TASK_NAME": "gh-new-issue"}):
            code, _, err = self.run_main(self.argv(), receipt=True)
        self.assert_refused_before_creation(code, err, "no live precheck receipt",
                                            "mise run gh-new-issue -- --title")
        self.assertNotIn("gh_issue.py --title", err)

    def test_the_receipt_binds_the_repo_through_extra(self):
        # One handoff whose Issue section serves both repos, so only the repo
        # differs between the dry run and the real run.
        self.handoff_path.write_text(handoff(issue_url=(
            f"https://github.com/{FORGE}/issues/{{ISSUE}} "
            "https://github.com/vitalharmony/other/issues/{ISSUE}")), encoding="utf-8")
        with patch.dict(os.environ, {"MISE_TASK_NAME": "gh-new-issue"}):
            code, _, err = self.run_main(self.argv("--dry-run"), receipt=True)
            self.assertEqual(code, 0, err)
            other = self.argv()
            other[other.index("--repo") + 1] = "vitalharmony/other"
            code, _, err = self.run_main(other, receipt=True)
        self.assert_refused_before_creation(code, err, "precheck receipt")

    def test_the_gate_fingerprint_matches_the_receipt_under_mise(self):
        """F1751 preclose pass 1: the PreToolUse gate fingerprints the typed
        `mise run gh-new-issue -- <args>` with no `--repo`; the tool's dry-run
        receipt, after `gate_argv`, carries the same fingerprint."""
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "precheck"))
        import gate
        user = self.argv(drop=("--repo",))
        call = gate._mise_call(["mise", "run", "gh-new-issue", "--", *user])
        mode, real = gate.receipts.classify(call.tool, call.argv)
        self.assertTrue(real)
        with patch.dict(os.environ, {"MISE_TASK_NAME": "gh-new-issue"}):
            tool_argv = gh_issue.gate_argv(["--repo", self.REPO, *user, "--dry-run"])
        dry_mode, dry_real = gate.receipts.classify(call.tool, tool_argv)
        self.assertFalse(dry_real)
        self.assertEqual(gate.receipts.fingerprint(call.tool, dry_mode, tool_argv, self.tmp),
                         gate.receipts.fingerprint(call.tool, mode, call.argv, self.tmp))

    def test_gate_argv_drops_only_the_wrapper_repo(self):
        argv = ["--repo", "o/r", "--title", "t"]
        with patch.dict(os.environ, {"MISE_TASK_NAME": "gh-new-issue"}):
            self.assertEqual(gh_issue.gate_argv(argv), ["--title", "t"])
        with patch.dict(os.environ, {"MISE_TASK_NAME": "post-comment"}):
            self.assertEqual(gh_issue.gate_argv(argv), argv)

    def test_a_receipt_binds_the_handoff_content(self):
        code, _, err = self.run_main(self.argv("--dry-run"), receipt=True)
        self.assertEqual(code, 0, err)
        self.handoff_path.write_text(handoff(extra="An edit after the dry run.\n"),
                                     encoding="utf-8")
        code, _, err = self.run_main(self.argv(), receipt=True)
        self.assert_refused_before_creation(code, err, "no live precheck receipt")


class CallerCheckout(Harness):
    REPO = HRSE
    MILESTONES = {"3.4": 1, "Later": 2}

    def test_an_hrse_filing_runs_every_git_step_and_l1_post_from_the_caller_dir(self):
        """Pitch-inspection change 1: an HRSE2-shaped cwd, as `mise run gh-new-issue`
        passes it in HF_CALLER_CWD."""
        hrse2 = self.tmp / "HRSE2"
        hrse2.mkdir()
        with patch.dict(os.environ, {"HF_CALLER_CWD": str(hrse2)}):
            code, _, err = self.run_main(self.argv("--milestone", "3.4"))
        self.assertEqual(code, 0, err)
        self.assertEqual([c.args[0] for c in self.mocks["_origin_main_sha"].call_args_list],
                         [hrse2, hrse2])
        self.assertEqual(self.mocks["world"].call_args.kwargs["cwd"], hrse2)
        self.assertEqual([cwd for _, cwd in self.l1_calls], [hrse2, hrse2])
        self.assertEqual(self.l1_calls[1][0][:2], ["--repo", HRSE])


class PreIssueTable(unittest.TestCase):
    def test_tc10_every_handoff_validator_has_a_pre_issue_row(self):
        self.assertEqual(l1_post.pre_issue_table_problems(), [])

    def test_tc10_a_validator_added_without_a_row_is_reported(self):
        real = l1_post.handoff_steps

        def with_dummy(*args, **kwargs):
            return [*real(*args, **kwargs), l1_post.HandoffStep("validate_dummy", lambda: None)]
        with patch.object(l1_post, "handoff_steps", with_dummy):
            problems = l1_post.pre_issue_table_problems()
        self.assertEqual(problems, ["handoff validator 'validate_dummy' has no PRE_ISSUE row"])

    def test_tc10_main_collects_exactly_the_named_steps(self):
        """F1751 preclose pass 1: the names `handoff_step_names` reads are
        checked against the step list `main` actually collects for a handoff
        dry run, so a validator added to `main` (head, tail or block) without a
        name fails here. HANDOFF_WORLD's two names are `main`'s one world step.
        F1751 sticky-wicket PATCH: every flag combination a --handoff-file
        filing can forward (--plan-first true/false, --cross-repo on/off) is
        read, so a validator `main` adds only under one flag fails here too."""
        class Collected(Exception):
            pass
        names = l1_post.handoff_step_names()
        for plan_first in ("true", "false"):
            for cross in ([], ["--cross-repo"]):
                with self.subTest(plan_first=plan_first, cross_repo=bool(cross)):
                    seen: list = []

                    def capture(steps, seen=seen):
                        seen.extend(steps)
                        raise Collected
                    argv = ["l1_post.py", "--repo", "o/r", "--issue", "1", "--kind", "handoff",
                            "--file", "h.md", "--sha", "a" * 40, "--branch", "main",
                            "--plan-first", plan_first, *cross, "--dry-run"]
                    with patch.object(sys, "argv", argv), \
                         patch.object(l1_post, "resolve_repo", side_effect=lambda r: r), \
                         patch.object(l1_post, "apply_project_identity"), \
                         patch.object(l1_post, "resolve_sha", side_effect=lambda s: s), \
                         patch.object(l1_post, "regular_body", return_value=""), \
                         patch.object(l1_post, "_collect", side_effect=capture):
                        with self.assertRaises(Collected):
                            l1_post.main()
                    self.assertEqual(len(seen), len(names) - len(l1_post.HANDOFF_WORLD) + 1)

    def test_main_runs_the_handoff_validators_in_their_old_order(self):
        """TC11's shape: `main`'s list is the one it ran before the table."""
        self.assertEqual(
            [s.name for s in l1_post.handoff_steps(
                "", "o/r", l1_post._handoff_args(issue=1, plan_first="false", mutates_live=False,
                                                 cross_repo=False, milestone_ack=None),
                lambda: set())],
            ["validate_handoff", "validate_plan_first_declared", "validate_plan_first_spec",
             "validate_board_fields_set", "validate_milestone_set", "validate_milestone_current",
             "validate_tooling_exception_labelled", "validate_pitch_inspected",
             "validate_not_a_build_pitch", "validate_te_lead_fields", "validate_ui_brand"])

    def test_a_post_create_validator_never_runs_before_creation(self):
        pre = l1_post.PreIssue(repo=FORGE, labels=set(), tier="fast", theme="T", venture="V",
                               milestone="0.3", milestone_titles=["0.3"], board=("o", "1"),
                               sha=SHA_PRE, cwd=None, board_check=lambda *a: [])
        names = [s.name for s in l1_post.pre_issue_steps(
            handoff(), pre, plan_first="false", mutates_live=False, cross_repo=False,
            milestone_ack=None)]
        self.assertNotIn("validate_sticky_wicket", names)
        self.assertNotIn("issue_is_open", names)
        self.assertIn("branch_world_checks", names)


if __name__ == "__main__":
    unittest.main()
