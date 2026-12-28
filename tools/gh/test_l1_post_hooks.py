#!/usr/bin/env python3
"""Focused tests for the Lane 1 transport hook and repo targeting."""

import contextlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).parent


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


CANONICAL_HOOK_PATH = ROOT.parents[1] / "tools" / "hooks" / "block_lane1_status_claims.py"


def load_canonical_hook():
    """Load the canonical platform hook directly from this checkout."""
    spec = importlib.util.spec_from_file_location("block_lane1_status_claims", CANONICAL_HOOK_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


post = load("l1_post")
hook = load_canonical_hook()



def _scan_result(items):
    """What `gh project item-list --format json` returns to `post.run`."""
    from types import SimpleNamespace
    return SimpleNamespace(returncode=0, stdout=json.dumps({"items": items}), stderr="")


class HookTests(unittest.TestCase):
    def setUp(self) -> None:
        """decision() became LANE-aware in harmonic-forge#190/#191 -- most
        tests in this class assume the Lane-1-only deny path (LANE unset),
        which only held incidentally before that change (LANE was
        irrelevant to decision() then). Pin LANE absent by default so
        these tests are hermetic regardless of the ambient LANE of
        whatever session actually runs the suite (harmonic-forge#193 --
        discovered when Lane 2's own LANE=2 session ran this file and
        several denial-path tests broke, since gh issue comment is
        legitimately allowed under LANE=2 now). Tests that need a specific
        LANE value still patch it explicitly within their own body,
        overriding this default for their duration."""
        patcher = patch.dict("os.environ", {}, clear=False)
        patcher.start()
        os.environ.pop("LANE", None)
        self.addCleanup(patcher.stop)

    def test_blocks_raw_issue_comment_without_a_body(self) -> None:
        result = hook.decision("gh issue comment 457", Path.cwd())
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_blocks_raw_issue_create_and_body_edits(self) -> None:
        for command in (
            'gh issue create --title "unsafe" --body "unvalidated"',
            'gh issue edit 483 --body "unvalidated"',
            "gh issue edit 483 --body-file issue.md",
        ):
            result = hook.decision(command, Path.cwd())
            self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_allows_stub_creation_task(self) -> None:
        self.assertEqual(hook.decision("mise run gh-new-issue --title stub", Path.cwd()), {})

    def test_blocks_raw_posting_api_even_with_copied_marker(self) -> None:
        result = hook.decision('gh api repos/vitalharmony/hrse/issues/457/comments -X POST -f body="<!-- l1-post v1 -->"', Path.cwd())
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_allows_unrelated_api_mutation(self) -> None:
        self.assertEqual(hook.decision("gh api repos/vitalharmony/hrse/labels -X POST -f name=bug", Path.cwd()), {})

    def test_blocks_compound_raw_comment(self) -> None:
        result = hook.decision('cd backend && gh issue comment 457 --body "anything"', Path.cwd())
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_allows_only_capability_wrappers(self) -> None:
        self.assertEqual(hook.decision("mise run l1-post --issue 457", Path.cwd()), {})
        self.assertEqual(hook.decision("mise run lane-comment --issue 457 --file body.md", Path.cwd()), {})

    def test_blocks_shared_post_comment_for_lane_one(self) -> None:
        with patch.object(hook, "repo_from_cwd", return_value="vitalharmony/hrse"), \
             patch.dict("os.environ", {}, clear=True):
            result = hook.decision("mise run post-comment --issue 457 --file body.md", Path.cwd())
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_allows_harmonic_forge_post_comment_wrapper(self) -> None:
        command = (
            "mise run post-comment --repo vitalharmony/harmonic-forge "
            "--issue 125 --file body.md"
        )
        self.assertEqual(hook.decision(command, Path.cwd()), {})

    def test_allows_harmonic_forge_post_comment_from_environment(self) -> None:
        with patch.object(hook, "repo_from_cwd", return_value=None), \
             patch.dict("os.environ", {"GH_REPO": "vitalharmony/harmonic-forge"}):
            self.assertEqual(hook.decision("mise run post-comment --issue 125 --file body.md", Path.cwd()), {})

    def test_allows_harmonic_forge_post_comment_from_inline_environment(self) -> None:
        command = (
            "GH_REPO=vitalharmony/harmonic-forge mise run post-comment "
            "--issue 125 --file body.md"
        )
        self.assertEqual(hook.decision(command, Path.cwd()), {})

    def test_allows_harmonic_forge_wrapper_after_cd(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            forge = Path(directory)
            (forge / "mise.toml").write_text(
                'GH_REPO = "vitalharmony/harmonic-forge"\n',
                encoding="utf-8",
            )
            command = (
                f"cd {forge} && mise run post-comment "
                "--issue 125 --file body.md"
            )
            with patch.dict("os.environ", {"GH_REPO": "vitalharmony/hrse"}):
                self.assertEqual(hook.decision(command, Path.cwd()), {})

    def test_allows_forge_wrapper_from_forge_cwd_with_stale_hrse_environment(self) -> None:
        with patch.object(hook, "repo_from_cwd", return_value="vitalharmony/harmonic-forge"), \
             patch.dict("os.environ", {"GH_REPO": "vitalharmony/hrse"}):
            self.assertEqual(
                hook.decision("mise run post-comment --issue 125 --file body.md", Path.cwd()),
                {},
            )

    def test_allows_harmonic_forge_post_comment_script(self) -> None:
        command = (
            "python3 tools/gh/post_comment.py --repo vitalharmony/harmonic-forge "
            "--issue 125 --file body.md"
        )
        self.assertEqual(hook.decision(command, Path.cwd()), {})

    def test_blocks_hrse_post_comment_script(self) -> None:
        command = (
            "python3 tools/gh/post_comment.py --repo vitalharmony/hrse "
            "--issue 509 --file body.md"
        )
        result = hook.decision(command, Path.cwd())
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_raw_transports_remain_blocked_for_harmonic_forge(self) -> None:
        for command in (
            "gh issue comment 125 --repo vitalharmony/harmonic-forge --body unsafe",
            "gh issue create --repo vitalharmony/harmonic-forge --title unsafe",
        ):
            with self.subTest(command=command):
                result = hook.decision(command, Path.cwd())
                self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_ignores_non_comment_commands(self) -> None:
        self.assertEqual(hook.decision('git status', Path.cwd()), {})

    def test_allows_direct_post_for_lane2(self) -> None:
        with patch.dict("os.environ", {"LANE": "2"}, clear=True):
            self.assertEqual(hook.decision('gh issue comment 230 --body "PASS"', Path.cwd()), {})

    def test_allows_direct_post_for_lane3(self) -> None:
        with patch.dict("os.environ", {"LANE": "3"}, clear=True):
            self.assertEqual(hook.decision('gh issue comment 230 --body "PASS"', Path.cwd()), {})

    def test_blocks_direct_post_for_lane1(self) -> None:
        with patch.dict("os.environ", {"LANE": "1"}, clear=True):
            result = hook.decision('gh issue comment 230 --body "PASS"', Path.cwd())
            self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_blocks_direct_post_when_lane_unset(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            result = hook.decision('gh issue comment 230 --body "PASS"', Path.cwd())
            self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_ignores_command_shaped_test_data(self) -> None:
        command = 'python3 scripts/test_l1_post.py --example "gh issue comment 457 --body ready for L3"'
        self.assertEqual(hook.decision(command, Path.cwd()), {})

    def test_rejects_reserved_marker_in_user_body(self) -> None:
        with self.assertRaises(SystemExit):
            post.reject_reserved_marker("<!-- l1-post copied -->")

    def test_malformed_payload_is_denied_without_crashing(self) -> None:
        result = hook.decision(123, Path.cwd())
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_allows_heredoc_commit_message_with_apostrophe(self) -> None:
        command = '''git commit -m "$(cat <<'EOF'
every Lane 3 runtime's standing instructions
EOF
)"'''
        self.assertEqual(hook.decision(command, Path.cwd()), {})

    def test_heredoc_prose_is_not_checked_as_a_transport(self) -> None:
        command = '''git commit -m "$(cat <<'EOF'
gh issue comment 478 --body-file body.md
EOF
)"'''
        self.assertEqual(hook.decision(command, Path.cwd()), {})

    def test_blocks_transport_after_a_heredoc(self) -> None:
        command = '''git commit -m "$(cat <<'EOF'
runtime's standing instructions
EOF
)" && gh issue comment 478 --body-file body.md'''
        result = hook.decision(command, Path.cwd())
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_unterminated_heredoc_still_fails_closed(self) -> None:
        command = '''git commit -m "$(cat <<'EOF'
runtime's standing instructions'''
        result = hook.decision(command, Path.cwd())
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_blocks_transport_on_a_new_physical_line(self) -> None:
        result = hook.decision('echo hi\ngh issue comment 457 --body "ready for L3"', Path.cwd())
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_blocks_transport_after_heredoc_on_a_new_line(self) -> None:
        command = '''cat <<'EOF'
ordinary heredoc prose
EOF
gh issue comment 457 --body "ready for L3"'''
        result = hook.decision(command, Path.cwd())
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")


class AeValidationTests(unittest.TestCase):
    """a private-repo incident: AE gains its own l1-post kind, with a reserved-marker
    footer, so `check_lane3_ready.py` can find it by scanning comments."""

    def test_valid_ae_heading_passes(self) -> None:
        post.validate_ae("## AE — H929\n\nApproved, execute the released spec.", "vitalharmony/hrse", 929)

    def test_missing_ae_heading_fails(self) -> None:
        with self.assertRaises(SystemExit):
            post.validate_ae("Just approving this in prose, no heading.", "vitalharmony/hrse", 929)

    def test_empty_body_fails(self) -> None:
        with self.assertRaises(SystemExit):
            post.validate_ae("", "vitalharmony/hrse", 929)


class AeExactHeadingTests(unittest.TestCase):
    """a private-repo incident: R-0128 (harmonic-forge#496) fixed the READ side
    (check_lane3_ready.py/the lane3-gate skill refuse without the exact
    `<PREFIX><N>` form) but the WRITE side only ever checked the leading
    keyword. Real incident, 2026-09-18 (a private-repo incident): `## AE — Issue
    #1925` passed this validator, then Lane 3 reported L3B on the exact
    heading-format finding this test guards."""

    def test_loose_but_wrong_prefix_form_is_refused(self) -> None:
        with self.assertRaises(SystemExit):
            post.validate_ae("## AE — Issue #1925\n\nApproved.", "vitalharmony/hrse", 1925)

    def test_exact_prefix_form_passes(self) -> None:
        post.validate_ae("## AE — H1925\n\nApproved.", "vitalharmony/hrse", 1925)

    def test_wrong_issue_number_is_refused(self) -> None:
        # A heading naming a DIFFERENT issue's number must not pass just
        # because it's shaped correctly -- the number is load-bearing, not
        # decorative.
        with self.assertRaises(SystemExit):
            post.validate_ae("## AE — H1924\n\nApproved.", "vitalharmony/hrse", 1925)

    def test_trailing_text_after_the_number_is_still_accepted(self) -> None:
        post.validate_ae(
            "## AE — H1925 (approved after correction)\n\nApproved.",
            "vitalharmony/hrse", 1925,
        )

    def test_unrecognized_repo_falls_back_to_the_loose_check_only(self) -> None:
        # `_repo_prefix` returns None for a repo the table doesn't know --
        # refusing every post from an unrecognized repo would be a worse
        # failure than accepting a loosely-shaped heading, matching
        # batch_auth's own fail-open posture this reuses.
        post.validate_ae("## AE — Issue #1", "vitalharmony/some-other-repo", 1)

    def test_correct_heading_quoted_later_does_not_satisfy_a_malformed_actual_heading(self) -> None:
        # a private-repo incident preclose finding: an unanchored search only proved the
        # canonical form appears SOMEWHERE, including inside a fenced
        # example of what the heading SHOULD look like -- exactly the shape
        # the real a private-repo incident correction comments used. The body's own
        # first line is still the malformed one and must still be refused.
        with self.assertRaises(SystemExit):
            post.validate_ae(
                "## AE — Issue #1925\n\n"
                "Note: the required heading form is\n\n"
                "```\n## AE — H1925\n```\n",
                "vitalharmony/hrse", 1925,
            )

    def test_a_sibling_ae_heading_quoted_in_a_details_block_does_not_satisfy_it_either(self) -> None:
        with self.assertRaises(SystemExit):
            post.validate_ae(
                "## AE — Issue #1925\n\n<details>\n## AE — H1925\n</details>",
                "vitalharmony/hrse", 1925,
            )


class SweepExactHeadingTests(unittest.TestCase):
    """a private-repo incident preclose finding: `AeExactHeadingTests` above exercised
    `validate_ae` only -- `validate_sweep`'s independent copy of the exact-
    heading check had zero negative coverage; deleting it left the full
    suite green. R-0128/testing-gate.md's own mandate is specifically the
    SWEEP heading (the AE form is only in R-0336), so this half matters at
    least as much as the AE half above, not less."""

    SPEC = "### Test cases\n- TC1: a\n"

    def _sweep(self, heading_line: str) -> str:
        return f"{heading_line}\n\nWrite tier: R\n\n- TC1 — ready\n"

    def test_loose_but_wrong_prefix_form_is_refused(self) -> None:
        with self.assertRaises(SystemExit):
            post.validate_sweep(
                self._sweep("## Gate-Readiness Sweep — Issue #1925"),
                self.SPEC, "vitalharmony/hrse", 1925,
            )

    def test_exact_prefix_form_passes(self) -> None:
        post.validate_sweep(
            self._sweep("## Gate-readiness sweep — H1925"),
            self.SPEC, "vitalharmony/hrse", 1925,
        )

    def test_wrong_issue_number_is_refused(self) -> None:
        with self.assertRaises(SystemExit):
            post.validate_sweep(
                self._sweep("## Gate-readiness sweep — H1924"),
                self.SPEC, "vitalharmony/hrse", 1925,
            )

    def test_trailing_text_after_the_number_is_still_accepted(self) -> None:
        post.validate_sweep(
            self._sweep("## Gate-readiness sweep — H1925 (respec, targets abc)"),
            self.SPEC, "vitalharmony/hrse", 1925,
        )

    def test_correct_heading_quoted_later_does_not_satisfy_a_malformed_actual_heading(self) -> None:
        with self.assertRaises(SystemExit):
            post.validate_sweep(
                "## Gate-Readiness Sweep — Issue #1925\n\nWrite tier: R\n\n"
                "The required form is:\n```\n## Gate-readiness sweep — H1925\n```\n\n"
                "- TC1 — ready\n",
                self.SPEC, "vitalharmony/hrse", 1925,
            )

    def test_a_larger_issue_number_is_not_absorbed_as_a_suffix(self) -> None:
        # a private-repo incident preclose finding: the `\b` boundary's job -- H1925 must
        # not accept when the real heading names H19255 -- was asserted by
        # no test. This drives the same failure the AE side's
        # `test_wrong_issue_number_is_refused` covers, on the sweep side.
        with self.assertRaises(SystemExit):
            post.validate_sweep(
                self._sweep("## Gate-readiness sweep — H19255"),
                self.SPEC, "vitalharmony/hrse", 1925,
            )


class RepoTargetTests(unittest.TestCase):
    def test_comment_target_accepts_the_requested_repo_and_issue(self) -> None:
        self.assertEqual(
            post.validate_comment_target(
                "https://github.com/vitalharmony/harmonic-forge/issues/123#issuecomment-456",
                "vitalharmony/harmonic-forge",
                123,
            ),
            456,
        )

    def test_comment_target_rejects_a_silent_wrong_repo(self) -> None:
        with self.assertRaises(SystemExit):
            post.validate_comment_target(
                "https://github.com/vitalharmony/hrse/issues/123#issuecomment-456",
                "vitalharmony/harmonic-forge",
                123,
            )

    def test_comment_target_accepts_a_mixed_case_repo(self) -> None:
        """harmonic-forge#800: `repo` here is the manifest's lowercased form
        (`resolve_repo`), but GitHub's own `html_url` returns the repo's real,
        possibly-mixed-case slug (LeasePAL-ML/LeasePAL-App-Prototype). Owner/
        repo is case-insensitive on GitHub, so a case-sensitive path compare
        here was a false rejection waiting on the first mixed-case org."""
        self.assertEqual(
            post.validate_comment_target(
                "https://github.com/LeasePAL-ML/LeasePAL-App-Prototype/issues/2"
                "#issuecomment-789",
                "leasepal-ml/leasepal-app-prototype",
                2,
            ),
            789,
        )

    def test_l1_post_uses_explicit_repo_instead_of_environment(self) -> None:
        # a private-repo incident: a handoff's lead region (before its first `###`) must
        # now carry Scope/Next — incidental to this test's subject (repo
        # targeting), same footnote as the --plan-first flag below.
        body = "**Scope:** repo targeting test.\n**Next:** n/a.\n\n" + "\n".join(
            (f"### {heading}\nNo index entry applies.\nSearch: `git grep -n value`"
             if heading == "Consumers and Equivalents"
             else f"### {heading}\nNot a build: fixture."  # harmonic-forge#1693
             if heading == "External Equivalents"
             else f"### {heading}\nA documented value, per `git grep -n value` (l1_post.py:94), verified-live.")
            for heading in post.HANDOFF_HEADINGS
        )
        with patch.object(post, "regular_body", return_value=body), \
             patch.object(post, "resolve_sha", return_value="a" * 40), \
             patch.object(post, "validate_board_fields_set"), \
             patch.object(post, "validate_milestone_set"), \
             patch.object(post, "validate_milestone_current"), \
             patch.object(post, "issue_labels", return_value=set()), \
             patch.object(post, "validate_ui_brand"), \
             patch.object(post, "world_checks", return_value=(["world"], [])), \
             patch.object(post, "comment_body", return_value=("https://example.test/comment", 1)) as comment, \
             patch.object(post, "write_receipt"), \
             patch.object(post, "validate_sticky_wicket"), \
             patch.object(sys, "argv", [
                 "l1_post.py", "--repo", "vitalharmony/harmonic-forge", "--issue", "123",
                 # a private-repo incident: a handoff must now declare Plan-First. This
                 # test's subject is repo targeting, so the value is
                 # incidental — but omitting the flag makes `main()` refuse
                 # before it reaches the code under test, which would turn a
                 # repo-targeting regression into a silent pass.
                 "--kind", "handoff", "--plan-first", "false",
                 "--sha", "HEAD", "--branch", "test-branch", "--file", "body.md",
             ]):
            post.main()

        self.assertEqual(comment.call_args.args[:2], ("vitalharmony/harmonic-forge", 123))


class EstimateGateTests(unittest.TestCase):
    """a private-repo incident: handoff posting must hard-fail when the target issue's
    board Estimate is unset, and no-op cleanly on a repo with no board."""

    def setUp(self) -> None:
        # harmonic-forge#2055: this class covers the GraphQL reads; the REST-first
        # ones, and the fallback between them, are in test_board_rest.py.
        off = patch("board_rest.applies", return_value=False)
        off.start()
        self.addCleanup(off.stop)

    def test_resolve_project_board_keys_on_repo_not_cwd(self) -> None:
        """A cross-repo post keys board identity on the manifest repo row,
        independent of the checkout that launched the command."""
        cwd = Path("/a/different/checkout")
        self.assertEqual(
            post.resolve_project_board("vitalharmony/harmonic-forge", cwd),
            ("vitalharmony", "3"),
        )
        self.assertEqual(
            post.resolve_project_board("vitalharmony/hrse", cwd),
            ("vitalharmony", "1"),
        )

    # a private-repo incident: `create=True` on these patches is deliberate. `_item_list_cache`
    # resolves to the *installed* ~/harmonic-forge sibling, whose version is not
    # controlled by this repo's checkout — so asserting the attribute exists here
    # would make these tests fail purely on cross-repo merge ordering. What they
    # verify is l1_post's own delegation logic; the case where the sibling really
    # lacks the function has its own test (falls_back_on_stale_sibling), which is
    # where that behaviour belongs.

    def test_resolve_board_tier_finds_a_set_value(self) -> None:
        """a private-repo incident: delegates to the targeted per-issue query, not a board scan."""
        with patch.object(post._item_list_cache, "fetch_issue_tier", create=True) as targeted:
            targeted.return_value = "deep"
            self.assertEqual(post.resolve_board_tier("vitalharmony/hrse", "vitalharmony", "1", 627), "deep")
            targeted.return_value = None
            with patch.object(post, "run", return_value=_scan_result([])):
                self.assertIsNone(post.resolve_board_tier("vitalharmony/hrse", "vitalharmony", "1", 46))
        # repo and project number both reach the targeted query -- an issue on
        # two boards must be read against the right one.
        self.assertEqual(targeted.call_args[0][0], "vitalharmony/hrse")
        self.assertEqual(targeted.call_args[0][2], "1")

    def test_a_blind_per_issue_read_is_confirmed_by_the_board_scan(self) -> None:
        """harmonic-forge#820: a USER-owned board attached to an issue in an ORGANIZATION repo (the
        kenekted repos) makes the per-issue query return no project items at all, however the issue
        is boarded. An empty cheap read must therefore be confirmed against the board itself."""
        boarded = _scan_result([{"content": {"number": 59}, "tier": "standard"}])
        with patch.object(post._item_list_cache, "fetch_issue_tier", return_value=None, create=True), \
             patch.object(post, "run", return_value=boarded) as run_call:
            self.assertEqual(
                post.resolve_board_tier("kenekted/kenekted-platform", "harmonicarchitect", "1", 59),
                "standard")
        argv = run_call.call_args[0]
        self.assertIn("item-list", argv)
        self.assertIn("harmonicarchitect", argv)

    def test_the_board_scan_reads_through_the_shim_sanctioned_cache(self) -> None:
        """harmonic-forge#964 AC3: the Estimate fallback reads the board through item_list_cache,
        never as its own `gh project item-list` call, which the installed shim refuses."""
        items = [{"content": {"number": 59}, "tier": "standard"}]
        with patch.object(post._item_list_cache, "fetch_issue_tier", return_value=None, create=True), \
             patch.object(post._item_list_cache, "fetch_full_board", return_value=items) as board, \
             patch.object(post, "run") as run_call:
            self.assertEqual(
                post.resolve_board_tier("kenekted/kenekted-platform", "harmonicarchitect", "1", 59),
                "standard")
        board.assert_called_once()
        run_call.assert_not_called()

    def test_a_repo_whose_owner_holds_its_board_never_falls_through_to_a_scan(self) -> None:
        """An unset Tier on an ordinary board is one query, not a full-board scan (#820 preclose)."""
        with patch.object(post._item_list_cache, "fetch_issue_tier", return_value=None, create=True), \
             patch.object(post, "run") as run_call:
            self.assertIsNone(post.resolve_board_tier("vitalharmony/hrse", "vitalharmony", "1", 46))
        run_call.assert_not_called()

    def test_an_issue_on_no_board_still_reads_as_no_tier_after_the_scan(self) -> None:
        with patch.object(post._item_list_cache, "fetch_issue_tier", return_value=None, create=True), \
             patch.object(post, "run", return_value=_scan_result([{"content": {"number": 1}}])):
            self.assertIsNone(
                post.resolve_board_tier("kenekted/kenekted-platform", "harmonicarchitect", "1", 59))

    def test_resolve_board_tier_does_not_fetch_the_board(self) -> None:
        """The #802 regression guard: no `project item-list` shell-out."""
        with patch.object(post._item_list_cache, "fetch_issue_tier", return_value="standard", create=True), \
             patch.object(post, "run") as run_call:
            self.assertEqual(post.resolve_board_tier("vitalharmony/hrse", "vitalharmony", "1", 627), "standard")
        run_call.assert_not_called()

    def test_resolve_board_tier_falls_back_on_stale_sibling(self) -> None:
        """A harmonic-forge checkout predating #802 must still gate correctly."""
        payload = json.dumps({"items": [
            {"content": {"number": 627}, "estimate": 8},
            {"content": {"number": 46}, "estimate": None},
        ]})
        stale = SimpleNamespace()  # no fetch_issue_tier attribute
        with patch.object(post, "_item_list_cache", stale), \
             patch.object(post, "run", return_value=SimpleNamespace(returncode=0, stdout=payload, stderr="")):
            self.assertEqual(post.resolve_board_tier("vitalharmony/hrse", "vitalharmony", "1", 627), "deep")
            self.assertIsNone(post.resolve_board_tier("vitalharmony/hrse", "vitalharmony", "1", 46))
            self.assertIsNone(post.resolve_board_tier("vitalharmony/hrse", "vitalharmony", "1", 9999))

    def test_resolve_board_tier_fails_loud_on_query_error(self) -> None:
        """A quota error must abort the post, never read as 'estimate unset'."""
        err = post._item_list_cache.GhItemListError("rate limited")
        with patch.object(post._item_list_cache, "fetch_issue_tier", side_effect=err, create=True):
            with self.assertRaises(SystemExit):
                post.resolve_board_tier("vitalharmony/hrse", "vitalharmony", "1", 627)

    def test_validate_board_fields_set_noops_without_a_board(self) -> None:
        with patch.object(post, "resolve_project_board", return_value=None), \
             patch.object(post, "read_board_fields") as read_call:
            post.validate_board_fields_set("vitalharmony/openclaw-projects", 2)
        read_call.assert_not_called()

    # --- harmonic-forge#989: Tier, Theme and Venture -------------------------

    ALL_FIELDS = {"Tier", "Theme", "Venture", "Status"}

    def _gate(self, values, defined=None, issue=627):
        with patch.object(post, "resolve_project_board", return_value=("vitalharmony", "1")), \
             patch.object(post, "board_field_names",
                          return_value=self.ALL_FIELDS if defined is None else defined), \
             patch.object(post, "read_board_fields", return_value=values) as read_call:
            post.validate_board_fields_set("vitalharmony/hrse", issue)
        return read_call

    def test_all_three_set_posts(self) -> None:
        """AC1: an issue with all three posts as today."""
        self._gate({"Tier": "deep", "Theme": "Ops", "Venture": "CymaGraph"})  # must not raise

    def test_validate_board_fields_set_fails_when_tier_unset(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            self._gate({"Tier": None, "Theme": "Ops", "Venture": "CymaGraph"}, issue=671)
        self.assertIn("--tier <Tier>", str(raised.exception))

    def test_the_tier_unset_refusal_names_the_moved_planning_rules(self) -> None:
        """harmonic-forge#1842 AC2: hrse#2775 deleted HRSE2's planning rules file,
        so the refusal names the planning rules by ID, never the deleted file."""
        with self.assertRaises(SystemExit) as raised:
            self._gate({"Tier": None, "Theme": "Ops", "Venture": "CymaGraph"}, issue=671)
        message = str(raised.exception)
        self.assertIn("R-0268", message)
        self.assertNotIn("planning" + ".md", message)

    def test_a_missing_theme_alone_refuses(self) -> None:
        """AC1, and the AC5 kill check's target: drop Theme from the gate's
        field tuple and this case posts."""
        with self.assertRaises(SystemExit) as raised:
            self._gate({"Tier": "fast", "Theme": None, "Venture": "CymaGraph"})
        message = str(raised.exception)
        self.assertIn("Theme", message)
        self.assertIn("python3 ~/harmonic-forge/tools/gh/board_fields.py set --repo vitalharmony/hrse --issue 627 "
                      "--theme <Theme>", message)
        self.assertNotIn("--tier", message)
        self.assertNotIn("--venture", message)

    def test_one_refusal_names_every_missing_field(self) -> None:
        """AC1: one message, every missing field, the literal command."""
        with self.assertRaises(SystemExit) as raised:
            self._gate({"Tier": None, "Theme": None, "Venture": None})
        message = str(raised.exception)
        self.assertIn("Tier, Theme, Venture", message)
        self.assertIn("python3 ~/harmonic-forge/tools/gh/board_fields.py set --repo vitalharmony/hrse --issue 627 "
                      "--tier <Tier> --theme <Theme> --venture <Venture>", message)
        self.assertNotIn("gh_issue.py --tier", message)  # the fix that never worked

    def test_a_field_the_board_does_not_define_is_not_gated(self) -> None:
        """AC2: a board with no Venture field gates Tier and Theme only."""
        read_call = self._gate({"Tier": "fast", "Theme": "Ops"},
                               defined={"Tier", "Theme", "Status"})
        self.assertEqual(list(read_call.call_args[0][4]), ["Tier", "Theme"])

    def test_a_field_list_read_error_fails_the_gate(self) -> None:
        """AC2: an errored field-list read is never "this board defines no fields"."""
        with patch.object(post, "resolve_project_board", return_value=("vitalharmony", "1")), \
             patch.object(post, "run", return_value=SimpleNamespace(
                 returncode=1, stdout="", stderr="rate limited")), \
             patch.object(post, "read_board_fields") as read_call:
            with self.assertRaises(SystemExit) as raised:
                post.validate_board_fields_set("vitalharmony/hrse", 627)
        self.assertIn("field list", str(raised.exception))
        read_call.assert_not_called()

    def test_the_unset_refusal_ends_with_the_remote_fix_marker(self) -> None:
        """harmonic-forge#1750 AC4 (i): the fix is a board write, so the
        refusal's last line is the blind-repeat marker; a read failure's is not."""
        with self.assertRaises(SystemExit) as raised:
            self._gate({"Tier": None, "Theme": "Ops", "Venture": "CymaGraph"})
        self.assertEqual(str(raised.exception).splitlines()[-1], post.REMOTE_FIX_MARKER)
        with patch.object(post, "resolve_project_board", return_value=("vitalharmony", "1")), \
             patch.object(post, "run", return_value=SimpleNamespace(
                 returncode=1, stdout="", stderr="rate limited")):
            with self.assertRaises(SystemExit) as read_failure:
                post.validate_board_fields_set("vitalharmony/hrse", 627)
        self.assertNotIn(post.REMOTE_FIX_MARKER, str(read_failure.exception))

    def test_board_field_names_parses_the_live_list(self) -> None:
        payload = json.dumps({"fields": [{"name": "Tier"}, {"name": "Theme"}]})
        with patch.object(post, "run", return_value=SimpleNamespace(
                returncode=0, stdout=payload, stderr="")):
            self.assertEqual(post.board_field_names("vitalharmony", "1"), {"Tier", "Theme"})

    def test_board_field_names_reads_past_the_default_page(self) -> None:
        """Preclose pass 2: gh's default page is 30 fields; the read names its limit."""
        payload = json.dumps({"fields": [{"name": "Tier"}]})
        with patch.object(post, "run", return_value=SimpleNamespace(
                returncode=0, stdout=payload, stderr="")) as run_call:
            post.board_field_names("vitalharmony", "1")
        argv = run_call.call_args.args
        self.assertEqual(argv[argv.index("--limit") + 1], str(post.FIELD_LIST_LIMIT))

    def test_an_empty_field_list_fails_the_gate(self) -> None:
        """Preclose pass 2: an empty list is a bad read, never "nothing to gate"."""
        with patch.object(post, "run", return_value=SimpleNamespace(
                returncode=0, stdout=json.dumps({"fields": []}), stderr="")):
            with self.assertRaises(SystemExit) as raised:
                post.board_field_names("vitalharmony", "1")
        self.assertIn("empty field list", str(raised.exception))

    def test_a_field_list_shorter_than_its_total_fails_the_gate(self) -> None:
        """Post-verdict check: a short page that reports a larger totalCount omitted fields."""
        payload = json.dumps({"fields": [{"name": "Tier"}], "totalCount": 3})
        with patch.object(post, "run", return_value=SimpleNamespace(
                returncode=0, stdout=payload, stderr="")):
            with self.assertRaises(SystemExit) as raised:
                post.board_field_names("vitalharmony", "1")
        self.assertIn("1 of 3 fields", str(raised.exception))

    def test_a_field_list_at_the_read_limit_fails_the_gate(self) -> None:
        """A full page may have cut a field off, so it is refused rather than trusted."""
        fields = [{"name": f"F{i}"} for i in range(post.FIELD_LIST_LIMIT)]
        with patch.object(post, "run", return_value=SimpleNamespace(
                returncode=0, stdout=json.dumps({"fields": fields}), stderr="")):
            with self.assertRaises(SystemExit) as raised:
                post.board_field_names("vitalharmony", "1")
        self.assertIn("read limit", str(raised.exception))

    def test_same_owner_board_reads_each_field_fresh(self) -> None:
        values = {"Tier": "deep", "Theme": "Ops", "Venture": None}
        with patch.object(post._item_list_cache, "fetch_issue_field", create=True,
                          side_effect=lambda repo, issue, number, field, run, ttl, owner: values[field]) as read, \
             patch.object(post._item_list_cache, "fetch_full_board", create=True) as board:
            got = post.read_board_fields("vitalharmony/hrse", "vitalharmony", "1", 627,
                                         ["Tier", "Theme", "Venture"])
        self.assertEqual(got, values)
        self.assertEqual({c.kwargs["owner"] for c in read.call_args_list}, {"vitalharmony"})
        self.assertEqual({call.kwargs["ttl"] for call in read.call_args_list}, {0})
        board.assert_not_called()

    def test_a_field_read_error_fails_loud(self) -> None:
        err = post._item_list_cache.GhItemListError("rate limited")
        with patch.object(post._item_list_cache, "fetch_issue_field", side_effect=err, create=True):
            with self.assertRaises(SystemExit):
                post.read_board_fields("vitalharmony/hrse", "vitalharmony", "1", 627, ["Theme"])

    def test_cross_owner_board_is_scanned_once_for_all_fields(self) -> None:
        """#820: a user-owned board on an org repo is read from ONE scan."""
        items = [{"content": {"number": 59}, "tier": "standard", "theme": "Ops"}]
        with patch.object(post._item_list_cache, "fetch_full_board", return_value=items,
                          create=True) as board, \
             patch.object(post._item_list_cache, "fetch_issue_field", create=True) as read:
            got = post.read_board_fields("kenekted/kenekted-platform", "harmonicarchitect", "1", 59,
                                         ["Tier", "Theme", "Venture"])
        self.assertEqual(got, {"Tier": "standard", "Theme": "Ops", "Venture": None})
        board.assert_called_once()
        read.assert_not_called()


class RestMigrationTests(unittest.TestCase):
    """harmonic-forge#220: issue_is_open()/comment_body() must use REST,
    and issue_is_open() must compare against REST's lowercase state value
    (GraphQL's `gh issue view` returned uppercase "OPEN"/"CLOSED"; REST's
    `gh api .../issues/{n}` returns lowercase "open"/"closed" -- confirmed
    live, 2026-08-11 -- a same-string comparison against the old constant
    would silently always fail)."""

    def test_issue_is_open_uses_rest_and_lowercase_state(self) -> None:
        with patch.object(post, "run", return_value=SimpleNamespace(returncode=0, stdout="open\n", stderr="")) as mocked:
            post.issue_is_open("vitalharmony/hrse", 730)  # must not raise
        args = mocked.call_args.args
        self.assertEqual(args[:2], ("gh", "api"))
        self.assertIn("repos/vitalharmony/hrse/issues/730", args)

    def test_issue_is_open_rejects_uppercase_open(self) -> None:
        # The comparison is deliberately case-sensitive against REST's real
        # lowercase value. If `gh api` ever returned the old GraphQL-style
        # uppercase "OPEN" (or a future edit reverted the comparison), this
        # must fail loudly, not silently accept it.
        with patch.object(post, "run", return_value=SimpleNamespace(returncode=0, stdout="OPEN\n", stderr="")):
            with self.assertRaises(SystemExit):
                post.issue_is_open("vitalharmony/hrse", 730)

    def test_comment_body_uses_rest_endpoint(self) -> None:
        responses = [
            SimpleNamespace(returncode=0, stdout="https://github.com/vitalharmony/hrse/issues/730#issuecomment-1\n", stderr=""),
            SimpleNamespace(returncode=0, stdout="hello\n", stderr=""),
        ]
        with patch.object(post, "run", side_effect=responses) as mocked:
            url, comment_id = post.comment_body("vitalharmony/hrse", 730, "hello")
        first_call_args = mocked.call_args_list[0].args
        self.assertEqual(first_call_args[:2], ("gh", "api"))
        self.assertIn("repos/vitalharmony/hrse/issues/730/comments", first_call_args)
        self.assertEqual(comment_id, 1)


class SiblingOverlapTests(unittest.TestCase):
    """a private-repo incident: the sibling-overlap guard fired on mechanically-generated
    files and on worktrees parked on already-merged branches.

    These run real git against a real temp repo with a bare `file://` origin
    -- not mocks. `world_checks()` calls live GitHub state (`issue_is_open`,
    `git ls-remote`) before reaching the overlap logic, so the comparison is
    only reachable through the extracted `sibling_overlaps()`.
    """

    def _git(self, repo: Path, *args: str) -> str:
        result = post.run("git", *args, cwd=repo)
        self.assertEqual(result.returncode, 0, f"git {' '.join(args)} failed: {result.stderr}")
        return result.stdout.strip()

    def _write(self, repo: Path, path: str, content: str) -> None:
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def _commit(self, repo: Path, message: str, files: dict[str, str]) -> str:
        for path, content in files.items():
            self._write(repo, path, content)
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", message)
        return self._git(repo, "rev-parse", "HEAD")

    def _repo(self, stack: contextlib.ExitStack) -> Path:
        """A work repo whose `origin/main` genuinely resolves, via a local bare
        origin. The existing temp-repo tests in this file never fetch, but the
        merged-sibling predicate compares against a real `origin/main` ref."""
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        origin, work = tmp / "origin.git", tmp / "work"
        origin.mkdir()
        work.mkdir()
        self._git(origin, "init", "-q", "--bare", "--initial-branch=main", ".")
        self._git(work, "init", "-q", "--initial-branch=main", ".")
        self._git(work, "config", "user.email", "test@example.invalid")
        self._git(work, "config", "user.name", "Test")
        self._git(work, "remote", "add", "origin", f"file://{origin}")
        self._commit(work, "base", {"src/app.py": "print('base')\n", "transaction-log.md": "# log\n"})
        self._git(work, "push", "-q", "origin", "main")
        self._git(work, "fetch", "-q", "origin")
        return work

    def _branch(self, repo: Path, name: str, files: dict[str, str], *, base: str = "main") -> None:
        self._git(repo, "checkout", "-q", base)
        self._git(repo, "checkout", "-q", "-b", name)
        self._commit(repo, f"work on {name}", files)
        self._git(repo, "checkout", "-q", "main")

    def _target_files(self, repo: Path, branch: str) -> set[str]:
        base = self._git(repo, "merge-base", "origin/main", branch)
        return post.changed_files(base, self._git(repo, "rev-parse", branch), cwd=repo)

    def test_mechanical_paths_alone_do_not_conflict(self):
        """AC1: the guaranteed-collision class. Every lane branch touches both
        of these on every commit, so any two branches always collided."""
        with contextlib.ExitStack() as stack:
            repo = self._repo(stack)
            for name in ("feat/one", "feat/two"):
                self._branch(repo, name, {
                    "transaction-log.md": f"# log\n\n## {name}\n",
                    "frontend/package.json": '{"version": "2.6.%d"}\n' % len(name),
                })
            conflicts = post.sibling_overlaps(
                self._target_files(repo, "feat/one"), ["feat/two"], cwd=repo
            )
        self.assertEqual(conflicts, [])

    def test_genuine_source_overlap_still_conflicts(self):
        """AC4: the regression guard. Do not overcorrect into never blocking."""
        with contextlib.ExitStack() as stack:
            repo = self._repo(stack)
            for name, body in (("feat/one", "one"), ("feat/two", "two")):
                self._branch(repo, name, {
                    "src/app.py": f"print('{body}')\n",
                    "transaction-log.md": f"# log\n\n## {name}\n",
                })
            conflicts = post.sibling_overlaps(
                self._target_files(repo, "feat/one"), ["feat/two"], cwd=repo
            )
        self.assertEqual(conflicts, [("feat/two", {"src/app.py"})])
        self.assertNotIn("transaction-log.md", conflicts[0][1])

    def test_package_lock_is_never_excluded(self):
        """AC5: `package-lock.json` is the residual guard that makes excluding
        `package.json` safe -- `bump_version.py` never writes the lock file, so
        a real dependency conflict still co-signals there."""
        self.assertEqual(post._MECHANICAL_PATHS, {"transaction-log.md", "frontend/package.json"})
        self.assertNotIn("frontend/package-lock.json", post._MECHANICAL_PATHS)

    def test_sibling_merged_by_merge_commit_is_skipped(self):
        """AC2, the shape that `merge-base --is-ancestor` does handle."""
        with contextlib.ExitStack() as stack:
            repo = self._repo(stack)
            self._branch(repo, "feat/merged", {"src/app.py": "print('merged')\n"})
            self._git(repo, "merge", "--no-ff", "-q", "-m", "merge feat/merged", "feat/merged")
            self._git(repo, "push", "-q", "origin", "main")
            self._git(repo, "fetch", "-q", "origin")
            self._branch(repo, "feat/target", {"src/app.py": "print('target')\n"})
            merged_sha = self._git(repo, "rev-parse", "feat/merged")
            merged_base = self._git(repo, "merge-base", "origin/main", merged_sha)
            # Assert the predicate itself, not just the aggregate: a true
            # ancestor has an empty `changed_files()`, so this case would pass
            # vacuously even with a predicate that always returned False.
            predicate = post._already_upstream(merged_sha, merged_base, "origin/main", cwd=repo)
            conflicts = post.sibling_overlaps(
                self._target_files(repo, "feat/target"), ["feat/merged"], cwd=repo
            )
        self.assertTrue(predicate, "_already_upstream must recognise a merge-commit-merged sibling")
        self.assertEqual(conflicts, [])

    def test_sibling_merged_by_squash_is_skipped(self):
        """AC2, the shape this repo actually produces -- and the one the
        original `merge-base --is-ancestor` design silently missed.

        A squash merge writes a new single-parent commit with no ancestry link
        to the branch, so `--is-ancestor` is false for every branch merged
        under the standing PR flow. Required passing assertion, not an
        expected failure: detecting this case is the entire reason the
        predicate is `commit-tree` + `git cherry`.
        """
        with contextlib.ExitStack() as stack:
            repo = self._repo(stack)
            self._branch(repo, "feat/squashed", {
                "src/app.py": "print('squashed')\n",
                "src/extra.py": "print('extra')\n",
            })
            self._git(repo, "merge", "--squash", "-q", "feat/squashed")
            self._git(repo, "commit", "-q", "-m", "squashed feat/squashed (#1)")
            self._git(repo, "push", "-q", "origin", "main")
            self._git(repo, "fetch", "-q", "origin")

            squashed_sha = self._git(repo, "rev-parse", "feat/squashed")
            self.assertNotEqual(
                post.run("git", "merge-base", "--is-ancestor", squashed_sha, "origin/main",
                         cwd=repo).returncode,
                0,
                "fixture invalid: the squashed branch must NOT be an ancestor of origin/main",
            )

            self._branch(repo, "feat/target", {"src/app.py": "print('target')\n"})
            squashed_base = self._git(repo, "merge-base", "origin/main", squashed_sha)
            predicate = post._already_upstream(squashed_sha, squashed_base, "origin/main", cwd=repo)
            conflicts = post.sibling_overlaps(
                self._target_files(repo, "feat/target"), ["feat/squashed"], cwd=repo
            )
        self.assertTrue(predicate, "_already_upstream must recognise a squash-merged sibling")
        self.assertEqual(conflicts, [])

    def test_unmerged_divergent_sibling_still_conflicts(self):
        """AC4 negative control for the merged-sibling skip: a branch whose
        work is genuinely not upstream must still block."""
        with contextlib.ExitStack() as stack:
            repo = self._repo(stack)
            self._branch(repo, "feat/divergent", {"src/app.py": "print('divergent')\n"})
            self._branch(repo, "feat/target", {"src/app.py": "print('target')\n"})
            conflicts = post.sibling_overlaps(
                self._target_files(repo, "feat/target"), ["feat/divergent"], cwd=repo
            )
        self.assertEqual(conflicts, [("feat/divergent", {"src/app.py"})])

    def test_recorded_incident_overlap_sets_no_longer_block(self):
        """AC6: replay the four incidents' recorded overlap sets structurally.
        Every incident's error message named only these paths -- no real
        source file -- so the exclusion alone clears all four."""
        for incident, overlap in (
            (1, {"transaction-log.md"}),
            (2, {"transaction-log.md"}),
            (3, {"transaction-log.md"}),
            (4, {"transaction-log.md", "frontend/package.json"}),
        ):
            with self.subTest(incident=incident):
                self.assertEqual(overlap - post._MECHANICAL_PATHS, set())



class AckOverlapTests(SiblingOverlapTests):
    """a private-repo incident: an explicit, human-supplied override for a genuine sibling
    overlap -- downgrades world_checks()'s hard fail to a durable warning
    appended into the posted comment, without weakening the default (no
    ack) path. Reuses SiblingOverlapTests' git fixture helpers; world_checks()
    itself has no `cwd` parameter (it runs against the process's real repo),
    so these tests chdir into the fixture for the call's duration."""

    def _world_checks_in(
        self, repo: Path, branch: str, *, ack_overlap: str | None, sibling_branches: tuple[str, ...] = ()
    ):
        """world_checks() finds siblings via `git worktree list`, not an
        explicit argument -- unlike sibling_overlaps() -- so any sibling this
        test needs detected must be a real worktree, not just a local branch."""
        sha = self._git(repo, "rev-parse", branch)
        self._git(repo, "push", "-q", "origin", f"{branch}:{branch}")
        worktree_dirs = []
        for sibling in sibling_branches:
            wt_dir = repo.parent / f"wt-{sibling.replace('/', '-')}"
            self._git(repo, "worktree", "add", "-q", str(wt_dir), sibling)
            worktree_dirs.append(wt_dir)
        previous = Path.cwd()
        os.chdir(repo)
        try:
            with patch.object(post, "issue_is_open"):
                return post.world_checks(
                    "vitalharmony/hrse", 1108, sha, branch, ack_overlap=ack_overlap
                )
        finally:
            os.chdir(previous)
            for wt_dir in worktree_dirs:
                self._git(repo, "worktree", "remove", "--force", str(wt_dir))

    def test_no_ack_still_hard_fails_on_genuine_overlap(self):
        """Existing behaviour, unchanged: overlap with no override still fails."""
        with contextlib.ExitStack() as stack:
            repo = self._repo(stack)
            self._branch(repo, "feat/divergent", {"src/app.py": "print('divergent')\n"})
            self._branch(repo, "feat/target", {"src/app.py": "print('target')\n"})
            with self.assertRaises(SystemExit):
                self._world_checks_in(repo, "feat/target", ack_overlap=None, sibling_branches=("feat/divergent",))

    def test_ack_overlap_downgrades_to_a_warning_and_still_posts(self):
        """A genuine overlap with an override must post successfully, and the
        override reason must be present in the returned warning text."""
        with contextlib.ExitStack() as stack:
            repo = self._repo(stack)
            self._branch(repo, "feat/divergent", {"src/app.py": "print('divergent')\n"})
            self._branch(repo, "feat/target", {"src/app.py": "print('target')\n"})
            checks, warnings = self._world_checks_in(
                repo, "feat/target", ack_overlap="reviewed live, safe to proceed (H1108 test)",
                sibling_branches=("feat/divergent",),
            )
        self.assertIn("active-worktree-overlap", checks)
        self.assertEqual(len(warnings), 1)
        self.assertIn("feat/divergent", warnings[0])
        self.assertIn("reviewed live, safe to proceed (H1108 test)", warnings[0])

    def test_ack_overlap_is_a_no_op_when_there_is_no_overlap(self):
        """An override supplied with nothing to override produces no warning --
        this is additive, not a general-purpose bypass."""
        with contextlib.ExitStack() as stack:
            repo = self._repo(stack)
            self._branch(repo, "feat/target", {"src/app.py": "print('target')\n"})
            checks, warnings = self._world_checks_in(
                repo, "feat/target", ack_overlap="not needed here"
            )
        self.assertIn("active-worktree-overlap", checks)
        self.assertEqual(warnings, [])

    def test_empty_ack_overlap_reason_is_rejected_at_the_cli(self):
        """--ack-overlap requires a non-empty human justification -- never a
        bare boolean escape hatch (per the issue's selected approach)."""
        with patch.object(sys, "argv", [
            "l1_post.py", "--repo", "vitalharmony/hrse", "--issue", "1", "--kind", "ae",
            "--sha", "HEAD", "--branch", "x", "--file", "body.md", "--ack-overlap", "   ",
        ]):
            with self.assertRaises(SystemExit):
                post.main()


class MilestoneGateTests(unittest.TestCase):
    """harmonic-forge#283: a handoff must not post without release membership."""

    def test_no_ops_on_a_repo_that_uses_no_milestones(self):
        # AC5: a repo with no open milestones (openclaw-projects) is never
        # gated — nothing to enforce against, and requiredness is derived live.
        with patch.object(post, "repo_milestone_titles", return_value=[]), \
             patch.object(post, "issue_milestone_title") as issue_read:
            post.validate_milestone_set("vitalharmony/openclaw-projects", 283)
        issue_read.assert_not_called()

    def test_passes_when_the_issue_carries_a_milestone(self):
        with patch.object(post, "repo_milestone_titles", return_value=["2.7", "Later"]), \
             patch.object(post, "issue_milestone_title", return_value="2.7"):
            post.validate_milestone_set("vitalharmony/hrse", 950)

    def test_passes_on_the_Later_sentinel(self):
        with patch.object(post, "repo_milestone_titles", return_value=["2.7", "Later"]), \
             patch.object(post, "issue_milestone_title", return_value="Later"):
            post.validate_milestone_set("vitalharmony/hrse", 327)

    def test_refuses_and_names_the_fix_command_when_unset(self):
        with patch.object(post, "repo_milestone_titles", return_value=["2.7", "Later"]), \
             patch.object(post, "issue_milestone_title", return_value=None):
            with self.assertRaises(SystemExit) as caught:
                post.validate_milestone_set("vitalharmony/hrse", 999)
        message = str(caught.exception)
        # NC4: the flip-on moment must be a one-line unblock, not a puzzle.
        self.assertIn("has no milestone set", message)
        self.assertIn("-X PATCH", message)
        # harmonic-forge#2151: the title is listed, never recommended.
        self.assertIn("Every issue goes into a numbered release", message)
        self.assertNotIn("Use `Later`", message)

    def test_repo_milestone_titles_fails_loud_on_query_error(self):
        """NC1: a failed query must not read as "this repo has none"."""
        with patch.object(post, "run", return_value=MagicMock(returncode=1, stdout="", stderr="bad creds")):
            with self.assertRaises(SystemExit) as caught:
                post.repo_milestone_titles("vitalharmony/hrse")
        self.assertIn("cannot read milestones", str(caught.exception))
        self.assertNotIn(post.REMOTE_FIX_MARKER, str(caught.exception))

    def test_the_unset_refusal_ends_with_the_remote_fix_marker(self):
        """harmonic-forge#1750 AC4 (i)."""
        with patch.object(post, "repo_milestone_titles", return_value=["2.7", "Later"]), \
             patch.object(post, "issue_milestone_title", return_value=None):
            with self.assertRaises(SystemExit) as caught:
                post.validate_milestone_set("vitalharmony/hrse", 999)
        self.assertEqual(str(caught.exception).splitlines()[-1], post.REMOTE_FIX_MARKER)

    def test_an_unset_milestone_handoff_keeps_the_marker_through_collect(self):
        """harmonic-forge#1750 preclose pass 1: the handoff's real step pair, run
        through _collect, still ends with the marker."""
        with patch.object(post, "repo_milestone_titles", return_value=["2.7", "Later"]), \
             patch.object(post, "issue_milestone_title", return_value=None):
            with self.assertRaises(SystemExit) as caught:
                post._collect([
                    lambda: post.validate_milestone_set("vitalharmony/hrse", 999),
                    lambda: post.validate_milestone_current("vitalharmony/hrse", 999, "handoff", None),
                ])
        text = str(caught.exception)
        self.assertIn("2 problems", text)
        self.assertEqual(text.splitlines()[-1], post.REMOTE_FIX_MARKER)

    def test_a_wrong_but_set_milestone_carries_no_marker(self):
        with patch.object(post, "repo_milestone_titles", return_value=["2.7", "Later"]), \
             patch.object(post, "issue_milestone_title", return_value="2.6"):
            with self.assertRaises(SystemExit) as caught:
                post.validate_milestone_current("vitalharmony/hrse", 999, "handoff", None)
        self.assertNotIn(post.REMOTE_FIX_MARKER, str(caught.exception))

    def test_an_issue_read_failure_carries_no_marker(self):
        with patch.object(post, "run", return_value=MagicMock(returncode=1, stdout="", stderr="bad creds")):
            with self.assertRaises(SystemExit) as caught:
                post.issue_milestone_title("vitalharmony/hrse", 999)
        self.assertNotIn(post.REMOTE_FIX_MARKER, str(caught.exception))

    def test_repo_milestone_titles_parses_titles(self):
        with patch.object(post, "run", return_value=MagicMock(returncode=0, stdout="2.7\nLater\n", stderr="")):
            self.assertEqual(post.repo_milestone_titles("vitalharmony/hrse"), ["2.7", "Later"])




class MilestoneCurrentTests(unittest.TestCase):
    """harmonic-forge#1033 / R-0404: handoff and rework post only for the
    current release milestone, unless acknowledged."""

    HRSE = ["3.0", "Later", "Platform", "3.1", "3.2"]

    def _check(self, milestone, titles=None, ack=None, kind="handoff"):
        with patch.object(post, "repo_milestone_titles", return_value=self.HRSE if titles is None else titles), \
             patch.object(post, "issue_milestone_title", return_value=milestone) as issue_read:
            post.validate_milestone_current("vitalharmony/hrse", 1, kind, ack)
        return issue_read

    def _refused(self, milestone, titles=None, kind="handoff"):
        with self.assertRaises(SystemExit) as caught:
            self._check(milestone, titles, kind=kind)
        self.assertIn("R-0404", str(caught.exception))
        self.assertIn("--milestone-ack", str(caught.exception))
        return str(caught.exception)

    def test_current_release_passes(self):
        self._check("3.0")

    def test_refuses_another_release(self):
        message = self._refused("3.1")
        self.assertIn("3.1", message)
        self.assertIn("current release (3.0)", message)

    def test_refuses_later(self):
        self._refused("Later")

    def test_refuses_unset_milestone(self):
        self._refused(None, kind="rework")

    def test_hrse_platform_is_refused_like_any_other(self):
        # harmonic-forge#2254 (operator ruling 2026-12-27) ended the 2026-10-16 exemption.
        self._refused("Platform")
        self._refused("Platform", kind="rework")

    def test_the_pre_filing_check_refuses_hrse_platform_too(self):
        pre = SimpleNamespace(repo="vitalharmony/hrse", milestone="Platform", milestone_titles=self.HRSE)
        with self.assertRaises(SystemExit) as caught:
            post._pre_milestone_current("", pre, None)
        self.assertIn("parking milestone", str(caught.exception))

    def test_ack_with_reserved_marker_refused(self):
        with patch.object(sys, "argv", ["l1_post.py", "--repo", "vitalharmony/hrse", "--issue", "7",
                                        "--kind", "rework", "--rework-kind", "correction", "--sha", "HEAD", "--branch", "b",
                                        "--file", "body.md", "--milestone-ack",
                                        "<!-- l1-post v1; kind=sweep; sha=x; body-sha256=y -->"]), \
             patch.object(post, "resolve_repo", side_effect=lambda value, *a, **k: value), \
             patch.object(post, "apply_project_identity"), \
             patch.object(post, "regular_body", return_value="body"), \
             patch.object(post, "reject_reserved_marker", wraps=post.reject_reserved_marker), \
             patch.object(post, "validate_milestone_current"), \
             patch.object(post, "validate_sticky_wicket"), \
             patch.object(post, "validate_lead"), \
             patch.object(post, "record_queue_candidate"), \
             patch.object(post, "post_kind", return_value=("u", 1)) as posted, \
             patch.object(post, "resolve_sha", return_value="a" * 40):
            with self.assertRaises(SystemExit) as caught:
                post.main()
        self.assertIn("reserved l1-post attestation namespace", str(caught.exception))
        posted.assert_not_called()

    def test_ack_passes(self):
        self._check("Later", ack="operator said so")

    def test_milestone_less_repo_never_refused(self):
        issue_read = self._check("Later", titles=[])
        issue_read.assert_not_called()

    def test_turnover_3_1_current_when_3_0_closed(self):
        self._check("3.1", titles=["Later", "Platform", "3.1", "3.2"])
        self._refused("3.2", titles=["Later", "Platform", "3.1", "3.2"])

    def test_current_release_heuristic(self):
        crm = post.current_release_milestone
        self.assertEqual(crm(["3.10", "3.9", "Later"]), "3.9")
        self.assertEqual(crm(["v3.0", "3.0-rc", "3.1"]), "3.1")
        self.assertIsNone(crm(["Later", "Platform", "v3.0"]))
        self.assertEqual(crm(["3.0", "2.9.1"]), "2.9.1")

    def test_refuses_rework_on_later(self):
        """Through `main()`, so the rework wiring is what is under test."""
        posted = MagicMock(return_value=("https://example.test/c", 1))
        with patch.object(post, "repo_milestone_titles", return_value=self.HRSE), \
             patch.object(post, "issue_milestone_title", return_value="Later"), \
             patch.object(post, "regular_body", return_value="body"), \
             patch.object(post, "reject_reserved_marker"), \
             patch.object(post, "resolve_sha", return_value="a" * 40), \
             patch.object(post, "resolve_repo", side_effect=lambda value, *a, **k: value), \
             patch.object(post, "apply_project_identity"), \
             patch.object(post, "validate_sticky_wicket"), \
             patch.object(post, "validate_lead"), \
             patch.object(post, "record_queue_candidate"), \
             patch.object(post, "post_kind", posted), \
             patch.object(sys, "argv", ["l1_post.py", "--repo", "vitalharmony/hrse", "--issue", "7",
                                        "--kind", "rework", "--rework-kind", "correction", "--sha", "HEAD", "--branch", "b",
                                        "--file", "body.md"]):
            with self.assertRaises(SystemExit) as caught:
                post.main()
        self.assertIn("R-0404", str(caught.exception))
        posted.assert_not_called()

    def test_empty_ack_refused(self):
        with patch.object(sys, "argv", ["l1_post.py", "--repo", "vitalharmony/hrse", "--issue", "7",
                                        "--kind", "rework", "--rework-kind", "correction", "--sha", "HEAD", "--branch", "b",
                                        "--file", "body.md", "--milestone-ack", "  "]), \
             patch.object(post, "resolve_repo", side_effect=lambda value, *a, **k: value), \
             patch.object(post, "apply_project_identity"), \
             patch.object(post, "resolve_sha", return_value="a" * 40):
            with self.assertRaises(SystemExit) as caught:
                post.main()
        self.assertIn("--milestone-ack requires a non-empty reason", str(caught.exception))

    def test_ack_line_in_posted_body(self):
        with patch.object(post, "world_checks", return_value=(["world"], [])), \
             patch.object(post, "comment_body", return_value=("https://example.test/c", 1)) as comment, \
             patch.object(post, "write_receipt"), \
             patch.object(post, "validate_sticky_wicket"):
            post._post_kind("vitalharmony/hrse", 7, "rework", "**Finding:** x\n", "a" * 40, "b",
                            milestone_ack="queued by operator", rework_kind="correction")
        posted = comment.call_args.args[2]
        self.assertIn("### Milestone override (operator-acknowledged)", posted)
        self.assertIn("- R-0404 milestone ack: queued by operator", posted)

class ShimMarkerOnPrLookup(unittest.TestCase):
    """harmonic-forge#964: l1_post's single-branch open-PR reads name themselves to the shim."""

    def test_open_prs_via_rest_runs_under_the_marker(self) -> None:
        with patch.object(post, "run", return_value=SimpleNamespace(returncode=0, stdout="[]", stderr="")) as run_call:
            post._open_prs_via_rest("vitalharmony/hrse", "fix/x", None)
        self.assertEqual(run_call.call_args.kwargs["env"]["GH_SHIM_CALLER"], "l1_post")

    def test_pr_issue_marker_lookup_runs_under_the_marker(self) -> None:
        with patch.object(post, "_cwd_repo_from_git", return_value="vitalharmony/hrse"), \
             patch.object(post, "run", return_value=SimpleNamespace(returncode=1, stdout="", stderr="x")) as run_call:
            with self.assertRaises(SystemExit):
                post.pr_issue_marker("vitalharmony/hrse", 1, "fix/x", "abc")
        self.assertEqual(run_call.call_args.kwargs["env"]["GH_SHIM_CALLER"], "l1_post")


# harmonic-forge#1115: these tests drive l1_post, not the dry-run preflight
# gate (test_l1_post_dry_run.py owns that). With no session id the gate does
# not apply, so the outcome cannot depend on the caller's
# CLAUDE_CODE_SESSION_ID (set in any Claude session and in kill_check runs).
# Child processes inherit the stripped environment.
import os as _os  # noqa: E402
from unittest import mock as _session_mock  # noqa: E402

_NO_SESSION_PATCH = _session_mock.patch.dict(_os.environ)
# harmonic-forge#1291 (operator ruling 2026-11-19): a blank session is the
# no-session bucket, never a skip, so removing the session id no longer
# turns the precheck off. Stub the tool-side check for this module instead.
_PREFLIGHT_PATCH = _session_mock.patch("_preflight.require", return_value=None)


def setUpModule():  # noqa: N802
    _NO_SESSION_PATCH.start()
    _os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
    _PREFLIGHT_PATCH.start()


def tearDownModule():  # noqa: N802
    _PREFLIGHT_PATCH.stop()
    _NO_SESSION_PATCH.stop()


if __name__ == "__main__":
    unittest.main()
