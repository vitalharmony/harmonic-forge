#!/usr/bin/env python3
"""Every CLI-surface rule ships with generated short, `=` and URL adversarial
cases, not only the form its author had in mind (harmonic-forge#328).

One table. Each row is a command, the LANE it runs under, the hook entry point
it runs through (the hook's real `main`, fed a PreToolUse stdin payload) and
the decision that hook must reach. The rows are generated: every gh rule is
spelled long, short, glued, `--flag=value`, through an alias (`pr new`,
`issue ls`), with a persistent flag before the subcommand (`issue -R o/r
comment`) and with a full URL where the flag or operand takes one, and every
gh row is repeated under each shell prefix the one gh shell gate recognizes
(`GH_REPO=o/r`, `env`, `gh-as <acct> gh`, `gha <acct>`; Q6). Negative
controls and fail-direction rows (a flag the pinned grammar does not know,
which falls back to the pre-#328 scan) sit in the same table.

Rows by acceptance id:
  A1/A2  deny_lane3_ae_self_post  inline / file AE body under LANE=3
  A3     block_irreversible_ops   any forced `git clean`; an unforced `-n`
         is never asked
  A3-forced  every dry-run, `-e`, `--`, `--no-dry-run` and abbreviated
         long-option spelling beside a forced clean still asks (no dry-run
         exemption: sticky-wicket REFORGE)
  A4     block_lane1_status_claims and gate_codex_tool, LANE=3 bulk comment reads
  A5/A6  block_lane1_status_claims  PR body (inline or file) with a closing keyword
  A7     is_direct_transport via Lane 1, Lane 2 and Codex entry points
  A4b    every gh row above under every prefix
  S3     pass 2: a body file that is not UTF-8 fails closed, never crashes
  S5     pass 2: every `-b`/`-F` occurrence of a PR body is read
  S2     pass 2: a gh word in an argument value (body, title, --jq) is read
         by the parsed path (gh_segment's by_command_word opt-in)
  S6     reforge pass 2: so is one in a backtick code span (operator Q97)
  allow  reforge pass 2: ordinary commands that post and read nothing guarded

Run: python3 tools/hooks/test_cli_surface_forms.py
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import NamedTuple
from unittest.mock import patch

HOOKS = Path(__file__).resolve().parent
sys.path.insert(0, str(HOOKS))
import block_irreversible_ops  # noqa: E402
import block_lane1_status_claims  # noqa: E402
import block_lane2_status_claims  # noqa: E402
import deny_lane3_ae_self_post  # noqa: E402

_CODEX_SPEC = importlib.util.spec_from_file_location("gate_codex_tool", HOOKS / "gate_codex_tool.py")
assert _CODEX_SPEC and _CODEX_SPEC.loader
gate_codex_tool = importlib.util.module_from_spec(_CODEX_SPEC)
_CODEX_SPEC.loader.exec_module(gate_codex_tool)

ENTRY_POINTS = {
    "ae": deny_lane3_ae_self_post.main,
    "irrev": block_irreversible_ops.main,
    "l1": block_lane1_status_claims.main,
    "l2": block_lane2_status_claims.main,
    "codex": gate_codex_tool.main,
}

AE_BODY = "## AE H5 — approved, execute"
FILES = {
    "ae.md": AE_BODY + "\n\nOperator approved.\n",
    "plain.md": "## Lane 3 gate status — H5\n\nBLOCKED.\n",
    "closes.md": "Implements the change.\n\nCloses #5\n",
    "closes-colon.md": "Implements the change.\n\nCloses: #5\n",
    "closes-url.md": "Implements the change.\n\nCloses https://github.com/o/r/issues/5\n",
    "partof.md": "Implements the change.\n\nPart of #5\n",
}
#: S3: bodies that are not valid UTF-8 (one cp1252 byte, 0x92).
BAD_FILES = {
    "ae-bad.md": AE_BODY.encode("utf-8") + b"\n\nOperator\x92s go.\n",
    "closes-bad.md": b"Implements the change\x92s fix.\n\nCloses #5\n",
}

#: Q6: each shell shape `gh_segment` reads as a gh call. `{}` is the gh argv.
PREFIXES = (
    "gh {}",
    "GH_REPO=o/r gh {}",
    "env gh {}",
    "env GH_REPO=o/r gh {}",
    "gh-as vitalharmony gh {}",
    "gha vh {}",
)


class Row(NamedTuple):
    rule: str
    hook: str
    lane: str | None
    command: str
    expected: str  # "deny", "ask" or "allow"


def _gh_rows(rule: str, hooks: tuple[str, ...], lane: str | None,
             argvs: tuple[str, ...], expected: str) -> list[Row]:
    return [Row(rule, hook, lane, prefix.format(argv), expected)
            for argv in argvs for prefix in PREFIXES for hook in hooks]


def _rows() -> list[Row]:
    rows: list[Row] = []
    # A1: inline AE body under LANE=3.
    rows += _gh_rows("A1", ("ae",), "3", (
        f"issue comment 5 --body '{AE_BODY}'",
        f"issue comment 5 --body='{AE_BODY}'",
        f"issue comment 5 -b '{AE_BODY}'",
        f"issue comment 5 -b'{AE_BODY}'",
        f"issue -R o/r comment 5 -b '{AE_BODY}'",
        f"issue comment https://github.com/o/r/issues/5 -b '{AE_BODY}'",
    ), "deny")
    # A2: AE body from a file under LANE=3.
    rows += _gh_rows("A2", ("ae",), "3", (
        "issue comment 5 --body-file ae.md",
        "issue comment 5 --body-file=ae.md",
        "issue comment 5 -F ae.md",
        "issue comment 5 -Fae.md",
        "issue --repo=o/r comment 5 -F ae.md",
    ), "deny")
    rows += _gh_rows("A1-neg", ("ae",), "3", (
        "issue comment 5 -b 'ordinary progress note'",
        "issue comment 5 -F plain.md",
        f"issue view 5 --json body -q '{AE_BODY}'",
    ), "allow")
    rows += _gh_rows("A1-lane", ("ae",), "2", (f"issue comment 5 -b '{AE_BODY}'",), "allow")
    # A3: any forced git clean asks.
    rows += [Row("A3", "irrev", None, command, "ask") for command in (
        "git clean -f", "git clean --force", "git clean -xf", "git clean -fx",
        "git clean -ff", "git -C /tmp/x clean -f", "git -C /tmp/x clean --force",
        "git clean -fd", "git clean -xfd", "env git clean -f",
    )]
    # A3-forced: a forced clean asks whatever dry-run spelling rides with it.
    # No dry-run exemption exists (sticky-wicket REFORGE), so every pass-1 and
    # pass-2 spelling that once read as a dry run asks: `-e` values, `--`,
    # `--no-dry-run` negation and abbreviated long options.
    rows += [Row("A3-forced", "irrev", None, command, "ask") for command in (
        "git clean -fn", "git clean -nf", "git clean -f -n",
        "git clean --force --dry-run", "git clean -fd --dry-run",
        "git clean -f -e x -n", "git clean -fe x -n", "git clean -fe.env --dry-run",
        "git clean -fdx -e.env", "git clean -fd -enode_modules", "git clean -fen",
        "git clean -fdxenode_modules", "git clean -fdxe -n", "git clean -f -e -n",
        "git clean -f --exclude -n",
        "git clean -f -- -n", "git clean -fd -- -n", "git clean -f -- --dry-run",
        "git clean -fX", "git clean -xdf",
        "git clean -fd -n --no-dry-run", "git clean -nfd --no-dry",
        "git clean -fd --exc -n", "git clean -fd --excl -nfoo",
    )]
    rows += [Row("A3-neg", "irrev", None, command, "allow") for command in (
        "git clean -n", "git clean", "git -C /tmp/x clean -n",
    )]
    # A4: bulk comment reads under LANE=3, Claude Code and Codex hooks.
    rows += _gh_rows("A4", ("l1", "codex"), "3", (
        "issue view 5 --comments",
        "issue view 5 -c",
        "issue view 5 --comments=true",
        "issue view 5 --json comments",
        "issue view 5 --json=comments",
        "issue view 5 --json body,comments",
        "issue -R o/r view 5 -c",
        "issue view https://github.com/o/r/issues/5 -c",
        "issue list --json comments",
        "issue ls --json=number,comments",
        "issue -R o/r list -L 5 --json comments",
    ), "deny")
    rows += _gh_rows("A4-neg", ("l1", "codex"), "3", (
        "issue view 5",
        "issue view 5 --json body,title",
        "issue list --json number,title",
    ), "allow")
    # A5/A6: PR body with a closing keyword (inline or file), Lane 1 hook.
    pr_file_argvs = ("pr create --title t --body-file {f}", "pr create --title t --body-file={f}",
                     "pr create -t t -F {f}", "pr create -t t -F{f}", "pr new -t t -F {f}",
                     "pr -R o/r create -t t -F {f}", "pr edit 7 -F {f}",
                     "pr edit https://github.com/o/r/pull/7 --body-file {f}")
    rows += _gh_rows("A5", ("l1",), "1", tuple(a.format(f="closes.md") for a in pr_file_argvs)
                     + tuple(a.format(f="closes-colon.md") for a in pr_file_argvs) + (
        "pr create -t t -b 'Closes #5'",
        "pr create -t t -b'Closes #5'",
        "pr create -t t --body='Closes: #5'",
        "pr new -t t -b 'fixes o/r#5'",
    ), "deny")
    rows += _gh_rows("A6", ("l1",), "1", tuple(a.format(f="closes-url.md") for a in pr_file_argvs) + (
        "pr create -t t -b 'Closes https://github.com/o/r/issues/5'",
    ), "deny")
    rows += _gh_rows("A5-neg", ("l1",), "1", (
        "pr create -t t -F partof.md",
        "pr create -t t -b 'Part of #5'",
        "pr create -t t -F missing.md",
    ), "allow")
    # S5: an earlier body flag is read, not only the last (main denied it).
    rows += _gh_rows("A5-every", ("l1",), "1", (
        "pr create -t t -b 'Closes #5' -b x",
        "pr create -t t --body='Closes #5' -b x",
        "pr edit 7 -F closes.md -F partof.md",
    ), "deny")
    # S3: a body file that is not UTF-8 is denied as a matching body would be.
    rows += _gh_rows("S3", ("ae",), "3", (
        "issue comment 5 -F ae-bad.md",
        "issue comment 5 --body-file=ae-bad.md",
    ), "deny")
    rows += _gh_rows("S3", ("l1",), "1", (
        "pr create -t t -F closes-bad.md",
        "pr edit 7 --body-file closes-bad.md",
    ), "deny")
    # S2 (Q30): a gh word in an argument value no longer makes the segment
    # unprovable for these readers, so the parsed path reads each one; the
    # word scan they fell back to allowed every row.
    rows += _gh_rows("S2", ("ae",), "3", (f"issue comment 5 -b '{AE_BODY} (posted with gh)'",), "deny")
    rows += _gh_rows("S2", ("l1",), "1", ("pr create -t 'Route gh calls' -F closes.md",), "deny")
    s2_transport = (
        "issue -R o/r comment 5 -b 'run gh api'",
        "api https://api.github.com/repos/o/r/issues/5/comments -f body='use gh'",
    )
    rows += _gh_rows("S2", ("l1", "codex"), "1", s2_transport, "deny")
    rows += _gh_rows("S2", ("l2",), "2", s2_transport, "deny")
    rows += _gh_rows("S2", ("l1", "codex"), "3", ("issue view 5 -c --jq 'gh'",), "deny")
    # S6 (Q97): a backticked gh command in a title, body or filter is read by
    # the parsed path too, in every spelling.
    rows += _gh_rows("S6", ("l1",), "1", (
        "pr create -t 'Route `gh` calls' -F closes.md",
        "pr new -t 'Route `gh` calls' -b 'Closes #5'",
        "issue edit 5 -b 'run `gh pr view`'",
        "api repos/o/r/issues/5/comments -fbody='see `gh pr view`'",
        "api https://api.github.com/repos/o/r/issues/5/comments -f body='see `gh pr view`'",
    ), "deny")
    rows += _gh_rows("S6", ("l1", "codex"), "3", (
        "issue view 5 --comments --jq '`gh`'",
        "issue list --json=comments --jq '`gh`'",
    ), "deny")
    rows += _gh_rows("S6", ("ae",), "3", (f"issue comment 5 -b '{AE_BODY}. Then run `gh issue view 5`.'",), "deny")
    # Reforge pass 2 survivors 1-4: ordinary commands stay allowed.
    rows += [Row("allow", hook, "1", command, "allow") for hook in ("l1", "codex") for command in (
        "gh help issue comment", "gh label create issue -R o/r", "echo gh issue create",
        "git grep -n gh issue comment", "timeout 30 gh issue list --search comment",
        "gh pr create -t t -l issue -b 'see `gh pr checks`'",
        "gh api graphql -f query='mutation{updateIssue(input:{id:\"x\",milestoneId:\"y\"}){issue{id}}}'",
        "gh api repos/o/r/issues -f title=T -F body=@plain.md -f 'labels[]=bug'",
    )]
    rows += [Row("allow", hook, "3", "gh api graphql -f query='{repository(owner:\"o\",name:\"r\"){pullRequest(number:7)"
                 "{reviewThreads(first:9){nodes{isResolved comments(first:1){nodes{path}}}}}}}'", "allow")
             for hook in ("l1", "codex")]
    # A7: raw issue-comment transport, through all three entry points.
    transport = (
        "api repos/o/r/issues/5/comments -f body=hi",
        "api https://api.github.com/repos/o/r/issues/5/comments -f body=hi",
        "api /repos/o/r/issues/5/comments -fbody=hi",
        "api repos/o/r/issues/5/comments --field=body=hi",
        "api repos/o/r/issues/5/comments --raw-field=body=hi",
        "api -XPOST repos/o/r/issues/5/comments",
        "api --method=POST https://api.github.com/repos/o/r/issues/5/comments",
        "api -X PATCH repos/o/r/issues/comments/9 -f body=x",
        "api -XPATCH https://api.github.com/repos/o/r/issues/comments/9 -fbody=x",
        "issue comment 5 -b x",
        "issue -R o/r comment 5 -b x",
        "issue comment https://github.com/o/r/issues/5 --body=x",
        "issue edit 5 -b x",
        "issue edit 5 --body=x",
        "issue edit 5 -F plain.md",
    )
    rows += _gh_rows("A7", ("l1", "codex"), "1", transport, "deny")
    rows += _gh_rows("A7", ("l2",), "2", transport, "deny")
    transport_neg = (
        "api repos/o/r/issues/5/comments",
        "api -X GET repos/o/r/issues/5/comments -f per_page=5",
        "api https://api.github.com/repos/o/r/issues/5",
        "issue edit 5 --title t",
        "issue view 5",
    )
    rows += _gh_rows("A7-neg", ("l1", "codex"), "1", transport_neg, "allow")
    rows += _gh_rows("A7-neg", ("l2",), "2", transport_neg, "allow")
    # Fail direction: a flag the pinned grammar does not know falls back to
    # the pre-#328 scan, which still denies these long spellings.
    rows += [
        Row("fail-dir", "ae", "3", f"gh issue comment 5 --no-such-flag --body '{AE_BODY}'", "deny"),
        Row("fail-dir", "l1", "3", "gh issue view 5 --no-such-flag --comments", "deny"),
        Row("fail-dir", "codex", "3", "gh issue view 5 --no-such-flag --comments", "deny"),
        Row("fail-dir", "l1", "1", "gh pr create --no-such-flag --body 'Closes #5'", "deny"),
        Row("fail-dir", "l1", "1", "gh issue comment 5 --no-such-flag --body x", "deny"),
        Row("fail-dir", "l2", "2", "gh issue comment 5 --no-such-flag --body x", "deny"),
        Row("fail-dir", "codex", "1", "gh issue comment 5 --no-such-flag --body x", "deny"),
        # Reforge pass 2 survivor 14: each other branch of the fallback scans.
        Row("fail-dir", "l1", "1", "gh issue edit 5 --no-such-flag --body x", "deny"),
        Row("fail-dir", "l1", "1", "gh api --no-such-flag repos/o/r/issues/5/comments -f body=x", "deny"),
        Row("fail-dir", "l1", "3", "gh api --no-such-flag repos/o/r/issues/5/comments", "deny"),
        Row("fail-dir", "l1", "1", "gh pr create --no-such-flag --body-file closes.md", "deny"),
        Row("fail-dir", "ae", "3", "gh issue comment 5 --no-such-flag --body-file ae.md", "deny"),
        Row("S3-fail-dir", "ae", "3", "gh issue comment 5 --no-such-flag --body-file ae-bad.md", "deny"),
        Row("S3-fail-dir", "l1", "1", "gh pr create --no-such-flag --body-file closes-bad.md", "deny"),
        Row("S3-fail-dir", "l1", "1", "gh pr create --no-such-flag --body-file=closes-bad.md", "deny"),
    ]
    return rows


ROWS = _rows()


def run_hook(hook: str, lane: str | None, command: str, cwd: Path) -> str:
    """The decision one hook's real `main` reaches for a Bash payload."""
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}
    env = {k: v for k, v in os.environ.items() if k not in ("LANE", "GH_REPO")}
    if lane is not None:
        env["LANE"] = lane
    stdout = io.StringIO()
    with patch.dict(os.environ, env, clear=True), \
            patch("sys.stdin", io.StringIO(json.dumps(payload))), patch("sys.stdout", stdout):
        try:
            ENTRY_POINTS[hook]()
        except SystemExit:
            pass
    text = stdout.getvalue().strip()
    if not text:
        return "allow"
    return json.loads(text).get("hookSpecificOutput", {}).get("permissionDecision", "allow")


class CliSurfaceFormsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cwd = Path(self._tmp.name)
        for name, text in FILES.items():
            (self.cwd / name).write_text(text, encoding="utf-8")
        for name, data in BAD_FILES.items():
            (self.cwd / name).write_bytes(data)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _check(self, rule: str) -> None:
        rows = [row for row in ROWS if row.rule == rule]
        self.assertTrue(rows, rule)
        for row in rows:
            with self.subTest(hook=row.hook, lane=row.lane, command=row.command):
                self.assertEqual(run_hook(row.hook, row.lane, row.command, self.cwd), row.expected)

    def test_a1_inline_ae_body(self) -> None:
        self._check("A1")

    def test_a2_file_ae_body(self) -> None:
        self._check("A2")

    def test_a1_negative_controls(self) -> None:
        self._check("A1-neg")
        self._check("A1-lane")

    def test_a3_forced_git_clean(self) -> None:
        self._check("A3")

    def test_a3_negative_controls(self) -> None:
        self._check("A3-neg")

    def test_a3_forced_clean_asks_with_any_dry_run_spelling(self) -> None:
        self._check("A3-forced")

    def test_s5_every_pr_body_occurrence(self) -> None:
        self._check("A5-every")

    def _expect(self, hook: str, lane: str, expected: str, commands) -> None:
        for command in commands:
            with self.subTest(hook=hook, lane=lane, command=command):
                self.assertEqual(run_hook(hook, lane, command, self.cwd), expected)

    def test_reforge1_s5_s6_backtick_span_keeps_every_spelling(self) -> None:
        # Reforge pass 1 survivors 5 and 6: a backticked gh word in a body or
        # filter does not hide the outer gh call.
        self._expect("ae", "3", "deny", (f"gh issue comment 5 -b '{AE_BODY}. Then run `gh issue view 5`.'",
                                         f"gh issue comment 5 -b'{AE_BODY} `gh x`'"))
        self._expect("l1", "1", "deny", (
            "gh issue -R vitalharmony/hrse comment 5 --body 'status: done, see `gh pr checks 7`'",))
        self._expect("l1", "3", "deny", (
            "gh issue view 5 -R vitalharmony/hrse --json comments --jq "
            "'.comments[] | select(.body | contains(\"`gh pr merge`\")) | .body'",))
        self._expect("ae", "3", "allow", ("gh issue comment 5 -b 'plain `gh issue view 5`'",))

    def test_s2_gh_word_in_an_argument_value(self) -> None:
        self._check("S2")

    def test_s6_gh_code_span_in_an_argument(self) -> None:
        self._check("S6")

    def test_ordinary_commands_stay_allowed(self) -> None:
        self._check("allow")

    def test_s3_non_utf8_body_file_fails_closed(self) -> None:
        self._check("S3")

    def test_s3_non_utf8_body_file_fallback_scan(self) -> None:
        self._check("S3-fail-dir")

    def test_a4_bulk_comment_reads(self) -> None:
        self._check("A4")

    def test_a4_negative_controls(self) -> None:
        self._check("A4-neg")

    def test_a5_pr_body_closing_keyword(self) -> None:
        self._check("A5")

    def test_a6_pr_body_closing_url(self) -> None:
        self._check("A6")

    def test_a5_negative_controls(self) -> None:
        self._check("A5-neg")

    def test_a7_direct_transport(self) -> None:
        self._check("A7")

    def test_a7_negative_controls(self) -> None:
        self._check("A7-neg")

    def test_fail_direction_unknown_flag_keeps_scan(self) -> None:
        self._check("fail-dir")

    def test_every_gh_row_has_every_prefix(self) -> None:
        """A4b: the generator, not the author, supplies the prefixed forms."""
        # The six shapes, stated here and not read from PREFIXES.
        self.assertEqual(set(PREFIXES), {"gh {}", "GH_REPO=o/r gh {}", "env gh {}", "env GH_REPO=o/r gh {}",
                                         "gh-as vitalharmony gh {}", "gha vh {}"})
        gh_rows = [row for row in ROWS if row.hook != "irrev" and row.rule != "allow" and not row.rule.endswith("fail-dir")]
        bare = {row.command[3:] for row in gh_rows if row.command.startswith("gh ")}
        for argv in bare:
            for prefix in PREFIXES:
                self.assertIn(prefix.format(argv), {row.command for row in gh_rows})


if __name__ == "__main__":
    unittest.main()
