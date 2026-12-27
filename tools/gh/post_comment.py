#!/usr/bin/env python3
"""Post a GitHub issue comment via REST, then self-check by refetching.

Mechanizes ADR-004's GitHub Comment Formatting rule (write to a file, post,
refetch and confirm it rendered legibly) so it doesn't depend on a lane
remembering it at the moment of a routine action. This exact failure class
recurred three times on HRSE2 (#234, #235, #236) despite the rule being
written down twice.

Generalized from HRSE2's original `scripts/post_comment.py` (harmonic-forge#53)
after a hardcoded `REPO = "vitalharmony/hrse"` default caused a real mis-post:
this tool was invoked for an harmonic-forge issue out of HRSE2 habit and silently
posted to an unrelated HRSE2 issue instead. Fix: `--repo` is now required,
with no default, and a banner prints the resolved target before acting so a
misconfigured `--repo` is visible immediately, not discovered after the fact.

Posts via `gh api --method POST .../issues/{n}/comments` (pure REST) rather
than `gh issue comment`, which uses GraphQL internally (harmonic-forge#225) —
GraphQL has a much lower effective budget in practice, and a single heavy
verification pass elsewhere (e.g. an agent doing live sub-issue-linkage
checks) can exhaust it and block ordinary comment-posting for up to an hour
for a reason unrelated to posting itself. The self-check step below was
already pure REST and is unchanged.

harmonic-forge#1905: `--dry-run` runs every refusal the real post runs before
its POST (the repo override, the `--body` refusal, the #1426 amendment route,
the file check), posts nothing, and records the precheck receipt the
PreToolUse gate reads. A real post needs that receipt (`_preflight.require`,
the tool-side backstop). The post-POST self-check runs on the real post only.
"""

import argparse
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _preflight  # noqa: E402  (harmonic-forge#1905)
import gh_copy  # noqa: E402  (harmonic-forge#2167: never raises)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "onboard"))
from manifest_identity import apply_project_identity  # noqa: E402
import _caller_path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
import tasklist_owed  # noqa: E402  (harmonic-forge#1126: never raises)


def post_comment(repo: str, issue: int, body_file: Path, source_content: str) -> int:
    print(f"[POST-COMMENT] Posting to {repo}#{issue}")

    result = subprocess.run(
        [
            "gh", "api", "--method", "POST",
            f"repos/{repo}/issues/{issue}/comments",
            "-F", f"body=@{body_file}",
            "--jq", gh_copy.COMMENT_JQ,
        ],
        capture_output=True,
        text=True,
    )
    comment_url = gh_copy.posted(repo, issue, result.stdout)  # after a failure too: it may have landed
    if result.returncode != 0:
        print(f"[POST-COMMENT] gh api POST failed:\n{result.stderr}", file=sys.stderr)
        return 1

    print(f"[POST-COMMENT] Posted: {comment_url}")

    # The URL ends with #issuecomment-<id> — fetch that exact comment back,
    # not just "the last one" (which could race with a concurrent poster).
    if "#issuecomment-" not in comment_url:
        print(f"[POST-COMMENT] Warning: could not parse comment id from '{comment_url}', skipping self-check", file=sys.stderr)
        return 1
    comment_id = comment_url.rsplit("#issuecomment-", 1)[1]

    fetch = subprocess.run(
        ["gh", "api", f"repos/{repo}/issues/comments/{comment_id}", "-q", ".body"],
        capture_output=True,
        text=True,
    )
    if fetch.returncode != 0:
        print(f"[POST-COMMENT] Self-check fetch failed:\n{fetch.stderr}", file=sys.stderr)
        return 1

    posted_content = fetch.stdout
    # gh api -q ".body" appends a trailing newline; the source may or may
    # not have one. Compare with trailing whitespace normalized only.
    if posted_content.rstrip("\n") != source_content.rstrip("\n"):
        print(
            "[POST-COMMENT] SELF-CHECK FAILED: posted comment does not match source content "
            "(likely stripped/mangled formatting). Compare manually before trusting this comment:\n"
            f"  {comment_url}",
            file=sys.stderr,
        )
        return 1

    print("[POST-COMMENT] Self-check passed: posted content matches source exactly.")
    tasklist_owed.record_post(repo, issue, "comment")
    return 0


def refuse_amendment_route(repo: str, issue: int) -> None:
    """harmonic-forge#1426 sticky-wicket PATCH: a Lane 1 (or LANE-unset) comment on a
    tooling-exception issue with a posted handoff is an amendment, so it goes through
    the route that declares it. A redirect, not a second gate: the same helper the
    gated routes use (`pitch_receipt.amendment_gate_applies`) decides."""
    import pitch_receipt  # noqa: PLC0415
    if os.environ.get("LANE") in pitch_receipt.NON_AMENDING_LANES:
        return
    import post_lane1_issue  # noqa: PLC0415  (its label and comment reads, reused)
    labels = post_lane1_issue.issue_labels(repo, issue)
    if pitch_receipt.LABEL not in labels:
        return
    comments = post_lane1_issue.issue_comments(repo, issue)
    if pitch_receipt.amendment_gate_applies(labels, comments):
        raise SystemExit(
            f"[POST-COMMENT] REFUSED: {repo}#{issue} is labeled {pitch_receipt.LABEL} and has a "
            "posted handoff, so a Lane 1 comment on it is an amendment. Post it with\n"
            "  mise run lane-comment -- --kind discussion --amendment {design,wording} "
            f"--issue {issue} --file <body> (harmonic-forge#1426)")


TOOL_PATH = "tools/gh/post_comment.py"
MISE_TASK = "post-comment"


def gate_argv(argv: list[str] | None = None) -> list[str]:
    """harmonic-forge#1905: the argv the PreToolUse gate fingerprints. Under
    `mise run post-comment` the wrapper writes `--repo "$GH_REPO"` first, which
    the caller never typed, so it is dropped here; the repo is bound through
    the receipt's `extra` instead."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if os.environ.get("MISE_TASK_NAME") == MISE_TASK and len(argv) >= 2 and argv[0] == "--repo":
        return argv[2:]
    return argv


def dry_run_command(argv: list[str]) -> str:
    """The exact `--dry-run` command for the entry point actually used."""
    rest = [a for a in argv if a != "--dry-run"] + ["--dry-run"]
    if os.environ.get("MISE_TASK_NAME") == MISE_TASK:
        return f"mise run {MISE_TASK} -- {shlex.join(rest)}"
    return f"python3 {Path(__file__).resolve()} {shlex.join(rest)}"


def _file_text(path: Path) -> str | None:
    """The body file's text, or None with its fault printed."""
    if not path.exists():
        print(f"[POST-COMMENT] File not found: {path}", file=sys.stderr)
        return None
    try:
        return path.read_text()
    except (OSError, UnicodeDecodeError) as exc:
        print(f"[POST-COMMENT] Cannot read {path}: {exc}", file=sys.stderr)
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Post a GitHub issue comment with a mandatory self-check")
    parser.add_argument("--repo", required=True, help="Target repo, e.g. vitalharmony/hrse (no default — must be explicit)")
    parser.add_argument("--issue", type=int, required=True, help="Issue number")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", type=Path, help="Path to a file containing the comment body")
    group.add_argument("--body", type=str, help="Comment body as a literal string (written to a tempfile internally)")
    parser.add_argument("--dry-run", action="store_true",
                        help="run every pre-POST refusal, post nothing, and record the precheck "
                             "receipt the real post needs (harmonic-forge#1905)")
    args = parser.parse_args()
    _caller_path.resolve_args(args, 'file')  # harmonic-forge#1117 AC2
    # harmonic-forge#1452 AC3: a fault the later checks do not depend on is
    # printed and they still run, so one run names every fault.
    content = _file_text(args.file) if args.file is not None else args.body
    # harmonic-forge#266, moved here from the wrapper by harmonic-forge#1117
    # (operator ruling): a body passed as a shell argument is corrupted by
    # backticks, printf specifiers and dropped apostrophes, so the mise task
    # refuses it. Direct callers keep --body for short literal bodies.
    body_refused = args.body is not None and os.environ.get("MISE_TASK_NAME") == MISE_TASK
    if body_refused:
        print("[POST-COMMENT] --body is refused through `mise run post-comment`; write the body "
              "to a file and pass --file (harmonic-forge#266)", file=sys.stderr)
    try:
        _caller_path.refuse_repo_override(parser, 'post-comment')
        apply_project_identity(args.repo)  # harmonic-forge#804
        refuse_amendment_route(args.repo, args.issue)  # harmonic-forge#1426
    except SystemExit as exc:
        if not body_refused:
            raise
        if isinstance(exc.code, str):
            print(exc.code, file=sys.stderr)
    if body_refused:
        return 2  # a usage error, whatever else was refused
    if content is None:
        return 1

    tmp_path: Path | None = None
    if args.file:
        body_file = args.file
    else:
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False)
        tmp.write(args.body)
        tmp.close()
        tmp_path = Path(tmp.name)
        body_file = tmp_path

    try:
        argv = gate_argv()
        if args.dry_run:
            # harmonic-forge#1905: every pre-POST refusal above has passed.
            print("[POST-COMMENT] dry run: every refusal passed; nothing posted")
            _preflight.record(TOOL_PATH, argv, extra=args.repo)
            return 0
        refusal = _preflight.require(TOOL_PATH, argv, dry_run_command(argv), extra=args.repo)
        if refusal:
            print(f"[POST-COMMENT] REFUSED: {refusal}", file=sys.stderr)
            return 1
        return post_comment(args.repo, args.issue, body_file, content)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
