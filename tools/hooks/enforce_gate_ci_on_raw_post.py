#!/usr/bin/env python3
"""Close the other two routes a Lane 3 PASS can reach an issue uncovered
(harmonic-forge#565, follow-up to #504).

#504 made a Lane 3 PASS unpostable while the PR's own CI is red, pending, or
absent -- but the refusal lives in HRSE2's `scripts/post_lane_discussion.py`,
which calls `gate_ci.check_gate_result()` itself. That is one of at least
three sanctioned routes a gate result can reach an issue:

| Route | Guarded before this issue? |
|---|---|
| `post_lane_discussion.py` (any kind) | yes -- #504, in-script |
| `gh issue comment --body`/`--body-file` | **no** |
| `tools/gh/post_comment.py` / `mise run post-comment` | **no** |

And Lane 3's freedom to use either of the last two is deliberate, not an
oversight -- `block_lane2_status_claims.py`: "Lane 3 has no raw-post
restriction by design"; `deny_lane3_ae_self_post.py`: "raw `gh issue comment`
remains legitimate for LANE=2/3 sessions." So this hook adds a CONTENT check
at the two open routes, never a route restriction (AC4) -- it denies a body
that reads as an unready PASS, the same as #504 already does for the third
route, and does nothing else.

`post_lane_discussion.py` itself is deliberately NOT re-matched here --
#504 already guards it in-script, and re-checking it here would just be a
second network round-trip for the same answer. Body recognition (AC2) means
that exclusion is about avoiding duplicate work, not about which tool gets a
free pass: any OTHER transport carrying the same body is still checked.

## Body extraction, mirroring `deny_lane3_ae_self_post.py`'s established shape

That hook is the working precedent named in #565's own "Likely shape"
section for reading a `--body`/`--body-file` payload at PreToolUse time.
Covered here: `gh issue comment ... --body`/`--body-file` (inline or file),
`tools/gh/post_comment.py --file`/`--body` (bare, `python3 ...`, or via
`mise run post-comment`/`mise r post-comment`). Not covered: `gh api
repos/.../issues/.../comments` raw POST/PATCH calls carrying `-f
body=.../-F body=@file` -- same accepted gap `deny_lane3_ae_self_post.py`
documents, for the same reason: no established parsing convention for that
shape, and the threat model here is catching an accidental unready PASS, not
a deliberately adversarial session using an unusual transport.

**Wrapper forms, not just the bare command (preclose-inspection finding).**
The first draft matched only a bare `gh`/`mise run`, and preclose inspection
live-reproduced two bypasses of the exact class `block_lane2_status_claims.py`
was already written to close for a different guard:

- `gh-as <account> gh issue comment ...` -- `gh-as` (`rules/universal-agent.md`)
  is the MANDATED spelling in this house, not an alternate one; a check
  matching only bare `gh` missed the primary real-world shape entirely.
  Stripped and recursed on, exactly as `block_lane2_status_claims.py`'s
  `_is_push_or_pr_create` already does for its own guard.
- `mise r post-comment ...` -- `r` is mise's own documented alias for `run`;
  `block_lane2_status_claims.py`'s own docstring records this exact bypass
  being live-reproduced once already (`mise restart --push` / `mise r
  restart --push`), for a different check. `_mise_task_and_rest()` here is
  the same fix, reused rather than re-derived.
- `post_comment.py --body "<text>"` (inline, not just `--file`) -- the
  script's own argparse (`tools/gh/post_comment.py`) exposes `--file` and
  `--body` as a required mutually-exclusive pair; the first draft here read
  only the former, so half of this route's real interface was silently
  unreachable.

## Repo resolution

`gh issue comment`/`post_comment.py` both accept an explicit `--repo`; when
it's present, use it -- never guess a repo from cwd for a credential-
isolation-sensitive check (batch_auth.py's own `_repo_flag` makes the
identical choice, for the identical reason). When `--repo` is absent, this
hook does NOT invent one. A PASS gate report with no `--repo` is refused
and told to name it (harmonic-forge#792: skipping it let an unapproved-round
PASS through both checks, via `gh`'s own repo-from-cwd default). Anything
else without a repo is skipped, as before.

## Never denies FAIL or BLOCKED (AC3)

Delegated entirely to `gate_ci.check_gate_result()`, which already refuses
only a PASS. This hook adds no verdict logic of its own -- it is a second
enforcement POINT for the same, single, existing check (AC2: reuse
`gate_ci.looks_like_a_gate_report()`/`check_gate_result()`; do not write a
second definition of what a gate report is or what makes CI green).

## Round approval, the second check at the same point (harmonic-forge#792)

harmonic-forge#791 made a PASS unpostable for a round nobody approved, but
only inside `post_lane_discussion.py`. The two routes this hook covers
skipped it, which left the hrse#2101 defect reachable through them. So a PASS
gate report here also has to clear `round_approval`, which calls
`check_lane3_ready.resolve_gate_authority`: the one function
`post_lane_discussion.require_round_approval` and `lane3-begin` both use.
There is no second definition of "approved".

This check needs the issue number as well as the repo. Both routes require
one (`gh issue comment <N|URL>` takes it as a positional argument,
`post_comment.py` takes `--issue`), so an issue that can't be resolved is
unexpected and refuses the PASS rather than allowing it. A comments fetch that
fails, or a PASS with no head SHA it can be checked against, refuses it too.
That matches `require_round_approval` rather than the fail-open posture above,
because this check decides whether the gate was authorized at all, and a check
that can't run has shown nothing.
"""

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from shell_parse import command_segments  # (harmonic-forge#167)
import refusal_record

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
import check_lane3_ready
import gate_ci


def find_repo_flag(args: list[str]) -> str | None:
    for index, token in enumerate(args):
        if token in ("--repo", "-R") and index + 1 < len(args):
            return args[index + 1]
        if token.startswith("--repo="):
            return token.partition("=")[2]
    return None


def _read_file(file_arg: str, cwd: Path) -> str | None:
    """Resolved against cwd if relative. None (fail-open) if unreadable.
    `-` is stdin, which a PreToolUse hook cannot read; the caller substitutes
    the command text (harmonic-forge#792 cross-family finding)."""
    if file_arg == "-":
        return STDIN
    try:
        path = Path(file_arg).expanduser()
    except RuntimeError:
        # harmonic-forge#1608: bash leaves an unknown `~user` literal, so gh
        # reads it relative to the cwd; so does this check.
        path = Path(file_arg)
    if not path.is_absolute():
        path = cwd / path
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


#: Sentinel body for `--body-file -`/`-F -`/`--file -`.
STDIN = "\0stdin"


def _mise_task_and_rest(args: list[str]) -> tuple[str | None, list[str]]:
    """`(task_name, remaining_args)` for a `mise` invocation, or `(None, [])`
    if `args` isn't one. `mise <task> [args]`, `mise run <task> [args]`, and
    `mise r <task> [args]` ("r" is mise's own documented alias for "run")
    all equally reach the task -- mirrors `block_lane2_status_claims.py`'s
    `_mise_task_and_rest`, which exists precisely because a check that only
    matched the `run` spelling was preclose-found bypassable via `mise r`."""
    if len(args) < 2 or args[0] != "mise":
        return None, []
    if args[1] in ("run", "r") and len(args) >= 3:
        return args[2], args[3:]
    return args[1], args[2:]


def _body_from_flags(args: list[str], cwd: Path) -> str | None:
    """`--body`/`--body=`/`--body-file`/`--body-file=`/`--file`/`--file=`
    from anywhere in `args`. Every route this hook covers accepts one of
    these spellings for the outgoing comment text."""
    for index, token in enumerate(args):
        # `-b`/`-F` are `gh issue comment`'s short spellings (harmonic-forge#792).
        if token in ("--body", "-b", "--file") and index + 1 < len(args):
            value = args[index + 1]
            return _read_file(value, cwd) if token == "--file" else value
        if token == "-F" and index + 1 < len(args):
            return _read_file(args[index + 1], cwd)
        if token.startswith("--body="):
            return token.partition("=")[2]
        if token.startswith("--file="):
            return _read_file(token.partition("=")[2], cwd)
        if token in ("--body-file",) and index + 1 < len(args):
            return _read_file(args[index + 1], cwd)
        if token.startswith("--body-file="):
            return _read_file(token.partition("=")[2], cwd)
    return None


def _find_body_and_repo_inner(args: list[str], cwd: Path) -> tuple[str, str | None] | None:
    """`(body, repo)` for one command segment that posts a comment body via
    one of the two open routes, or None if this segment isn't one of them,
    or the body/repo can't be resolved. Assumes any `gh-as`/mise wrapper has
    already been stripped by the caller.

    `post_lane_discussion.py` is deliberately excluded -- #504 already
    guards it in-script; see module docstring.
    """
    is_post_comment_py = bool(args) and Path(args[0]).name == "post_comment.py"
    is_python_post_comment_py = (
        len(args) >= 2 and Path(args[0]).name.startswith("python")
        and Path(args[1]).name == "post_comment.py"
    )
    if is_post_comment_py or is_python_post_comment_py:
        rest = args[1:] if is_python_post_comment_py else args
        repo = find_repo_flag(rest)
        body = _body_from_flags(rest, cwd)
        return (body, repo) if body is not None else None

    if len(args) >= 3 and args[0] == "gh" and args[1] == "issue" and args[2] == "comment":
        repo = find_repo_flag(args)
        body = _body_from_flags(args, cwd)
        return (body, repo) if body is not None else None

    return None


def find_body_and_repo(args: list[str], cwd: Path) -> tuple[str, str | None] | None:
    """Wraps `_find_body_and_repo_inner` with the two wrapper forms this
    house's `gh`/mise invocations actually use:

    - `gh-as <account> <command...>` (`rules/universal-agent.md`) scopes
      `gh` to a named account for one command -- strip it and recurse,
      mirroring `block_lane2_status_claims.py`'s own established handling
      of the identical wrapper for a different guard (preclose-inspection
      finding on this issue: the bare-`gh`-only check missed the account-
      scoped spelling this repo's own rules mandate).
    - `mise (run|r) post-comment [--] [args]` -- both mise spellings, via
      `_mise_task_and_rest`, matching the same preclose precedent.
    """
    if args and Path(args[0]).name == "gh-as" and len(args) >= 3:
        return find_body_and_repo(args[2:], cwd)

    task, rest = _mise_task_and_rest(args)
    if task == "post-comment":
        rest = [token for token in rest if token != "--"]
        repo = find_repo_flag(rest)
        body = _body_from_flags(rest, cwd)
        return (body, repo) if body is not None else None

    return _find_body_and_repo_inner(args, cwd)


#: `gh issue comment` accepts the issue as a bare number or as its URL.
_ISSUE_POSITIONAL = re.compile(r"^(?:#?|.*/issues/)(\d+)/?$")
_GH_COMMENT_VALUE_FLAGS = {"--body", "-b", "--body-file", "-F", "--repo", "-R"}


def _issue_flag(args: list[str]) -> int | None:
    for index, token in enumerate(args):
        value = None
        if token == "--issue" and index + 1 < len(args):
            value = args[index + 1]
        elif token.startswith("--issue="):
            value = token.partition("=")[2]
        if value is not None:
            return int(value) if value.isdigit() else None
    return None


def find_issue(args: list[str]) -> int | None:
    """The issue number the segment posts to, or None. Handles the same
    routes and wrappers as `find_body_and_repo` (harmonic-forge#792)."""
    if args and Path(args[0]).name == "gh-as" and len(args) >= 3:
        return find_issue(args[2:])
    if len(args) >= 3 and args[0] == "gh" and args[1] == "issue" and args[2] == "comment":
        rest = args[3:]
        index = 0
        while index < len(rest):
            token = rest[index]
            if token.startswith("-"):
                # A value flag spelled with a space carries the next token
                # with it; the rest (`--web`, `--editor`, ...) are booleans.
                index += 2 if token in _GH_COMMENT_VALUE_FLAGS else 1
                continue
            match = _ISSUE_POSITIONAL.match(token)
            return int(match.group(1)) if match else None
        return None
    return _issue_flag(args)


def round_approval(repo: str, issue: int | None, body: str) -> tuple[bool, str]:
    """`(ok, message)`: may this gate report be posted, as far as round
    approval is concerned? Only a PASS is checked; FAIL and BLOCKED are always
    postable. Mirrors `post_lane_discussion.require_round_approval`."""
    if gate_ci.verdict_of(body) != "PASS":
        return True, ""
    if issue is None:
        return False, "[GATE] REFUSED: cannot resolve the issue number -- cannot check round approval"
    sha = gate_ci.gated_sha(body)
    if sha is None:
        return False, "[GATE] REFUSED: a PASS must state the head SHA it gated -- cannot check round approval"
    try:
        comments = check_lane3_ready.fetch_comments(repo, issue)
    except (SystemExit, Exception):  # e.g. no `gh` on the hook's PATH
        return False, f"[GATE] REFUSED: cannot fetch {repo}#{issue}'s comments -- cannot check round approval"
    authority, message = check_lane3_ready.resolve_gate_authority(comments, sha)
    if authority is None:
        return False, f"[GATE] REFUSED: a PASS cannot be posted for an unapproved round -- {message}"
    return True, message


def denial(message: str) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": message,
        },
        "systemMessage": message,
    }


def decision(command: object, cwd: Path, check=None, round_check=None) -> dict:
    """`check` and `round_check` are injected for tests -- avoids a live
    `gh api` call from ever reaching a unit test, mirroring `gate_ci.py`'s own
    `run=` pattern.
    """
    check = check or gate_ci.check_gate_result
    round_check = round_check or round_approval
    if not isinstance(command, str):
        return denial(
            "Blocked: malformed Bash hook payload; refusing to bypass the "
            "gate-CI-coverage guard (harmonic-forge#565)."
        )
    try:
        segments = command_segments(command)
    except (AttributeError, TypeError, ValueError):
        return denial(
            "Blocked: malformed shell command; refusing to bypass the "
            "gate-CI-coverage guard (harmonic-forge#565)."
        )
    for segment in segments:
        found = find_body_and_repo(segment, cwd)
        if found is None:
            continue
        body, repo = found
        if body == STDIN:
            # The body arrives on stdin (a pipe or heredoc), invisible here.
            # The command text carries it for a heredoc or printf pipe; a
            # `cat file |` pipe stays unchecked (accepted gap, like `gh api`).
            # Every token on its own line, so a quoted body's heading starts
            # a line the way `looks_like_a_gate_report` requires.
            body = "\n".join(token for seg in segments for token in seg) + "\n" + command
        if not gate_ci.may_be_a_gate_report(body):
            continue
        if repo is None:
            # harmonic-forge#792/#1103: a body that may be a gate report and
            # cannot be checked is refused, not allowed -- deciding on
            # verdict_of let a fenced PASS (verdict None) through.
            return denial(
                "[GATE] REFUSED: a possible gate report must name its repo with "
                "--repo/-R so CI and round approval can be checked "
                "(harmonic-forge#792, harmonic-forge#1103)."
            )
        ok, message = check(repo, body)
        if not ok:
            return denial(
                f"{message}\n\n(harmonic-forge#565: this check now applies "
                "to every route a gate report can reach an issue by, not "
                "only `post_lane_discussion.py`.)"
            )
        ok, message = round_check(repo, find_issue(segment), body)
        if not ok:
            return denial(
                f"{message}\n\n(harmonic-forge#792: round approval applies to "
                "every route a gate report can reach an issue by, not only "
                "`post_lane_discussion.py`.)"
            )
    return {}


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        print("{}")
        return
    if payload.get("tool_name") != "Bash":
        print("{}")
        return
    command = (payload.get("tool_input") or {}).get("command", "")
    cwd = Path(payload.get("cwd") or Path.cwd())
    refusal_record.emit("enforce_gate_ci_on_raw_post", payload, decision(command, cwd))


if __name__ == "__main__":
    main()
