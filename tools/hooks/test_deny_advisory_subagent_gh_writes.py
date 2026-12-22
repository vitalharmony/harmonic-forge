#!/usr/bin/env python3
"""Unit tests for deny_advisory_subagent_gh_writes.py (harmonic-forge#237).
Run: python3 tools/hooks/test_deny_advisory_subagent_gh_writes.py"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import deny_advisory_subagent_gh_writes as m


def _is_denied(result: dict) -> bool:
    return result.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


class TestDenyCases(unittest.TestCase):
    def _assert_denied(self, command: str) -> None:
        result = m.decision(command)
        self.assertTrue(_is_denied(result), f"expected denial for: {command}")

    def test_gh_issue_close(self):
        self._assert_denied("gh issue close 1")

    def test_gh_pr_merge(self):
        self._assert_denied("gh pr merge 1")

    def test_gh_api_explicit_post(self):
        self._assert_denied("gh api -X POST repos/o/r/issues/1/comments")

    def test_gh_api_flagless_parameterized_post(self):
        self._assert_denied('gh api repos/o/r/issues/1/comments -f body="hi"')

    def test_gh_api_input_flag(self):
        self._assert_denied("gh api repos/o/r/issues/1/comments --input -")

    def test_gh_api_concatenated_xpost(self):
        self._assert_denied("gh api -XPOST repos/o/r/issues/1/comments")

    def test_gh_api_graphql_mutation_document(self):
        self._assert_denied("gh api graphql -f query='mutation{addComment(input:{})}'")

    def test_gh_api_graphql_query_from_file(self):
        self._assert_denied("gh api graphql -F query=@mutation.graphql")

    def test_bash_c_smuggled_command(self):
        self._assert_denied('bash -c "gh issue close 1"')

    def test_post_comment_wrapper_direct(self):
        self._assert_denied("python3 tools/gh/post_comment.py --repo o/r --issue 1 --file x.md")

    def test_l1_comment_mise_task(self):
        self._assert_denied("mise run l1-comment --issue 1 --file x.md")

    def test_gh_as_wrapped_mutation(self):
        self._assert_denied("gh-as someaccount gh issue close 1")

    def test_gh_issue_comment(self):
        self._assert_denied('gh issue comment 1 --body "hi"')

    def test_gh_issue_create(self):
        self._assert_denied('gh issue create --title "x"')

    def test_gh_pr_create(self):
        self._assert_denied('gh pr create --title "x"')

    def test_gh_project_item_add(self):
        self._assert_denied("gh project item-add 1 --owner o --url http://x")

    def test_gh_release_create(self):
        self._assert_denied("gh release create v1.0.0")

    def test_gh_repo_delete(self):
        self._assert_denied("gh repo delete o/r")

    def test_sh_c_smuggled_command(self):
        self._assert_denied('sh -c "gh pr merge 1"')

    def test_eval_smuggled_command(self):
        self._assert_denied('eval "gh issue close 1"')

    def test_xargs_smuggled_command(self):
        self._assert_denied('echo "1" | xargs gh issue close')

    def test_gh_issue_edit(self):
        self._assert_denied('gh issue edit 1 --add-label bug')

    def test_gh_pr_close(self):
        self._assert_denied("gh pr close 1")

    def test_post_comment_mise_task(self):
        self._assert_denied("mise run post-comment --issue 1 --file x.md")

    def test_gh_new_issue_mise_task(self):
        self._assert_denied('mise run gh-new-issue --title "x"')

    def test_lane_comment_mise_task(self):
        self._assert_denied("mise run lane-comment --issue 1 --file x.md")

    def test_gh_issue_py_wrapper(self):
        self._assert_denied("python3 tools/gh/gh_issue.py --title x")

    def test_second_of_two_chained_commands_denied(self):
        """A benign first command followed by a mutating second must still
        be caught — command_segments() splits on `&&`/`;`/`|`, and every
        segment is classified independently."""
        self._assert_denied("gh issue view 1 && gh issue close 1")


class TestPermitCases(unittest.TestCase):
    def _assert_permitted(self, command: str) -> None:
        result = m.decision(command)
        self.assertFalse(_is_denied(result), f"expected permit for: {command}")

    def test_gh_issue_view(self):
        self._assert_permitted("gh issue view 1")

    def test_gh_issue_list(self):
        self._assert_permitted("gh issue list")

    def test_gh_pr_view(self):
        self._assert_permitted("gh pr view 1")

    def test_gh_api_explicit_get(self):
        self._assert_permitted("gh api -X GET repos/o/r/issues/1")

    def test_gh_api_bare_parameterless(self):
        self._assert_permitted("gh api repos/o/r/issues/1")

    def test_gh_api_graphql_query_document(self):
        self._assert_permitted("gh api graphql -f query='query{viewer{login}}'")

    def test_gh_pr_list(self):
        self._assert_permitted("gh pr list")

    def test_gh_pr_diff(self):
        self._assert_permitted("gh pr diff 1")

    def test_gh_pr_checks(self):
        self._assert_permitted("gh pr checks 1")

    def test_gh_search(self):
        self._assert_permitted("gh search issues --owner o repo:r foo")

    def test_gh_repo_view(self):
        self._assert_permitted("gh repo view o/r")

    def test_gh_label_list(self):
        self._assert_permitted("gh label list")

    def test_gh_release_view(self):
        self._assert_permitted("gh release view v1.0.0")

    def test_gh_release_list(self):
        self._assert_permitted("gh release list")

    def test_unrelated_command(self):
        self._assert_permitted("ls -la")

    def test_git_log_unaffected(self):
        self._assert_permitted("git log --oneline -5")

    def test_gh_as_wrapped_read(self):
        self._assert_permitted("gh-as someaccount gh issue view 1")

    def test_env_prefixed_read(self):
        self._assert_permitted("GH_REPO=o/r gh issue view 1")


class TestFailClosedOnMalformedPayload(unittest.TestCase):
    def test_non_string_command_fails_closed(self):
        result = m.decision(None)
        self.assertTrue(_is_denied(result))

    def test_malformed_stdin_fails_closed(self):
        import io
        from unittest.mock import patch

        with patch("sys.stdin", io.StringIO("not json")):
            with patch("builtins.print") as mock_print:
                m.main()
        printed = mock_print.call_args.args[0]
        import json as _json
        self.assertTrue(_is_denied(_json.loads(printed)))


_XF = "/home/u/harmonic-forge/tools/lane/cross_family_call.sh"
#: harmonic-forge#598 — the correct-arity tail every deny case must carry.
#: Without it the arity check at the top of `_cross_family_permitted` rejects
#: the command before the posture/family/caller value under test is ever
#: compared, and each of those tests silently becomes a duplicate of
#: `test_missing_cwd_denied`. Found by preclose inspection: with the value
#: comparison deleted, `--families 3` was permitted and all 2,086 tests passed.
_TAIL = " --brief /tmp/b.md --cwd /tmp/s"
_OK_ARGS = (
    "--caller claude --families 2 --posture verify "
    "--brief /tmp/brief.md --cwd /tmp/scratch"
)


class TestCrossFamilyPermitBranch(unittest.TestCase):
    """harmonic-forge#448 — argument-exact allowlist for cross_family_call.sh.

    Test Case 10: the branch permits only the exact `verify` shape and denies
    every invocation-form variant.
    """

    def _assert_permitted(self, command: str) -> None:
        self.assertFalse(_is_denied(m.decision(command)), f"expected permit for: {command}")

    def _assert_denied(self, command: str) -> None:
        self.assertTrue(_is_denied(m.decision(command)), f"expected denial for: {command}")

    def test_exact_verify_shape_permitted_direct_path(self):
        self._assert_permitted(f"{_XF} {_OK_ARGS}")

    def test_exact_verify_shape_permitted_relative_path(self):
        self._assert_permitted(f"tools/lane/cross_family_call.sh {_OK_ARGS}")

    def test_exact_verify_shape_permitted_bash_prefixed(self):
        """Change 4: bash-prefixed and direct-path forms are governed
        identically. Before #448 this exact command was denied purely for its
        `bash` head while the direct-path form was permitted for lack of one."""
        self._assert_permitted(f"bash {_XF} {_OK_ARGS}")

    def test_direct_path_probe_posture_denied(self):
        """The hole Change 4 closes: before #448 this fell through
        `head != 'gh'` to a permit, because the basename is neither a
        shell-escape token nor a mutation wrapper."""
        self._assert_denied(
            f"{_XF} --caller claude --families 2 --posture probe --brief /tmp/b.md --cwd /tmp/s"
        )

    def test_read_only_posture_denied(self):
        self._assert_denied(
            f"{_XF} --caller claude --families 2 --posture read-only"
            f"{_TAIL}"
        )

    def test_three_families_denied(self):
        self._assert_denied(
            f"{_XF} --caller claude --families 3 --posture verify{_TAIL}"
        )

    def test_codex_caller_permitted(self):
        """harmonic-forge#848 AC8: a Codex-implemented diff is reviewed by
        Claude, so `--caller codex` is the second permitted shape."""
        self._assert_permitted(
            f"{_XF} --caller codex --families 2 --posture verify "
            f"--brief /tmp/brief.md --cwd /tmp/scratch"
        )

    def test_any_other_caller_denied(self):
        for caller in ("gemini", "Claude", "claude,codex", ""):
            with self.subTest(caller=caller):
                self._assert_denied(
                    f"{_XF} --caller {caller} --families 2 --posture verify "
                    f"--brief /tmp/brief.md --cwd /tmp/scratch"
                )

    def test_reordered_two_family_shape_denied(self):
        self._assert_denied(
            f"{_XF} --families 2 --caller codex --posture verify "
            f"--brief /tmp/brief.md --cwd /tmp/scratch"
        )

    def test_codex_caller_with_three_families_denied(self):
        self._assert_denied(
            f"{_XF} --caller codex --families 3 --posture verify "
            f"--brief /tmp/brief.md --cwd /tmp/scratch"
        )

    def test_extra_trailing_token_denied(self):
        self._assert_denied(f"{_XF} {_OK_ARGS} --sandbox workspace-write")

    def test_astra_ending_permitted_for_the_claude_caller(self):
        """harmonic-forge#2083 AC3."""
        self._assert_permitted(f"{_XF} {_OK_ARGS} --model astra")
        self._assert_permitted(f"bash {_XF} {_OK_ARGS} --model astra")

    def test_every_other_model_use_denied(self):
        """harmonic-forge#2083 AC3: only the exact ending is permitted."""
        claude = "--caller claude --families 2 --posture verify"
        for args in (
            f"{_OK_ARGS.replace('--caller claude', '--caller codex')} --model astra",
            f"{_OK_ARGS} --model sol",
            f"{_OK_ARGS} --model gpt-6.3-astra",
            f"{_OK_ARGS} --model Astra",
            f"{_OK_ARGS} --model",
            f"{_OK_ARGS} --model=astra",
            f"{_OK_ARGS} --model astra --model astra",
            f"{_OK_ARGS} --model astra --out /tmp/o",
            f"{_OK_ARGS} astra --model",
            f"--model astra {_OK_ARGS}",
            f"{claude} --model astra{_TAIL}",
            f"{claude} --brief /tmp/b.md --model astra --cwd /tmp/s",
            f"{claude} --brief /tmp/b.md --model astra",
            f"{claude} --brief /tmp/b.md --cwd --model astra",
            f"{claude.replace('verify', 'probe')}{_TAIL} --model astra",
        ):
            with self.subTest(args=args):
                self._assert_denied(f"{_XF} {args}")

    def test_cwd_value_that_is_a_flag_denied(self):
        self._assert_denied(
            f"{_XF} --caller claude --families 2 --posture verify "
            f"--brief /tmp/b.md --cwd --sandbox"
        )

    def test_missing_cwd_denied(self):
        """harmonic-forge#598 — the six-token shape this allowlist permitted
        before #598 cannot run at all (`verify` requires `--cwd`), so it is a
        permit that only ever produced an exit-2 usage error. It is denied now
        rather than left as a permitted-but-broken shape, which is what let the
        defect survive a green suite."""
        self._assert_denied(
            f"{_XF} --caller claude --families 2 --posture verify --brief /tmp/b.md"
        )

    def test_reordered_args_denied(self):
        self._assert_denied(
            f"{_XF} --posture verify --caller claude --families 2"
            f"{_TAIL}"
        )

    def test_missing_brief_value_denied(self):
        self._assert_denied(f"{_XF} --caller claude --families 2 --posture verify --brief")

    def test_brief_value_that_is_a_flag_denied(self):
        self._assert_denied(f"{_XF} --caller claude --families 2 --posture verify --brief --cwd")

    def test_brief_builder_is_permitted(self):
        """harmonic-forge#598 AC6 — the advisory agents can reach the brief
        builder. It writes one file in a scratch path and mutates nothing on
        GitHub, so it falls through to the default permit; asserted here
        rather than assumed, because adding its basename to
        `_MUTATION_WRAPPER_BASENAMES` (an easy future reflex) would disable
        the cross-family branch entirely and nothing else would notice."""
        self._assert_permitted(
            "python3 /home/u/harmonic-forge/tools/lane/build_cross_family_brief.py "
            "--artifact a.md --intent i --question q --assumption x --out /tmp/b.md"
        )

    def test_bare_invocation_denied(self):
        self._assert_denied(_XF)

    def test_bash_c_opaque_string_still_denied(self):
        """`bash -c '<string>'` must NOT reach the argument-exact test — its
        argv[1] is `-c`, not a path, so it falls through to the shell-escape
        deny. The hook cannot classify an opaque string."""
        self._assert_denied(f"bash -c '{_XF} {_OK_ARGS}'")

    def test_permitted_shape_in_a_pipeline_segment_is_still_classified(self):
        """Each segment is classified independently, so a permitted helper
        call piped into a denied command still denies."""
        self._assert_denied(f"{_XF} {_OK_ARGS} | gh issue close 1")

    def test_env_prefixed_exact_shape_permitted(self):
        """`_resolve_wrapper_prefix` runs before this branch, so a leading
        VAR=value assignment resolves away rather than defeating the match."""
        self._assert_permitted(f"FOO=bar {_XF} {_OK_ARGS}")

    def test_unrelated_shell_script_still_permitted(self):
        """The branch is scoped to this one basename — it must not change the
        verdict for any other script."""
        self._assert_permitted("/home/u/harmonic-forge/tools/lane/some_other.sh --whatever")


class TestNonBashToolIsNoop(unittest.TestCase):
    def test_non_bash_tool_permits(self):
        import io
        import json as _json
        from unittest.mock import patch

        payload = _json.dumps({"tool_name": "Read", "tool_input": {"file_path": "/x"}})
        with patch("sys.stdin", io.StringIO(payload)):
            with patch("builtins.print") as mock_print:
                m.main()
        printed = mock_print.call_args.args[0]
        self.assertFalse(_is_denied(_json.loads(printed)))


if __name__ == "__main__":
    unittest.main()
