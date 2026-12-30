"""`--handoff-file`: check the handoff before the issue exists, then post it."""

import os
import subprocess
import sys
from pathlib import Path

import _caller_path
import handoff_owed
from gh_issue_board import filing_board_field_errors, resolve_board_for_repo
from gh_issue_common import _contained, _post_create_exit

MISE_TASK = "gh-new-issue"


def gate_argv(argv: list[str] | None = None) -> list[str]:
    """The argv the PreToolUse gate fingerprints (F1751 preclose pass 1, the
    harmonic-forge#1905 shape of `post_comment.gate_argv`). Under `mise run
    gh-new-issue` the wrapper writes `--repo "$GH_REPO"` first, which the caller
    never typed, so it is dropped here; the repo is bound through the receipt's
    `extra` instead."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if os.environ.get("MISE_TASK_NAME") == MISE_TASK and len(argv) >= 2 and argv[0] == "--repo":
        return argv[2:]
    return argv


def _handoff_file_flag_errors(refuse, args) -> bool:
    """Refuse a malformed --handoff-file combination from argv alone, before
    any read; True when this is a --handoff-file filing."""
    if args.handoff_file is None:
        used = [flag for flag, given in (
            ("--plan-first", args.plan_first is not None), ("--mutates-live", args.mutates_live),
            ("--cross-repo", args.cross_repo)) if given]
        if used:
            refuse(f"{', '.join(used)}: valid only with --handoff-file (harmonic-forge#1751).")
        return False
    if args.defer_existing is not None:
        refuse("--handoff-file files a new issue; --defer-existing files nothing. "
                     "Pass one (harmonic-forge#1751).")
    if args.plan_first is None:
        refuse("--handoff-file requires --plan-first true|false, the handoff's R-0244 "
                     "declaration that l1-post requires (harmonic-forge#1751).")
    if args.handoff_exception:
        refuse("--handoff-file posts the handoff; --handoff-exception claims none is owed. "
                     "Pass one (harmonic-forge#1751).")
    if args.deferral_trigger or args.deferral_owner:
        refuse("--handoff-file posts the handoff; the deferral pair parks the issue with "
                     "none. Pass one (harmonic-forge#1751).")
    if args.parked_with_handoff is not None:
        refuse("--handoff-file posts the handoff now; --parked-with-handoff keeps it owed "
                     "for a later post. Pass one (harmonic-forge#1751).")
    # F1751 preclose pass 1: l1-post checks the handoff's board fields on the
    # board projects.toml names, so an override board would pass here and refuse
    # after the issue exists. The override is refused in this mode.
    if args.project_owner or args.project_number:
        refuse("--handoff-file uses the board projects.toml maps for the repo, the one "
                     "l1-post checks; --project-owner/--project-number are refused with it. "
                     "Nothing was filed (harmonic-forge#1751).")
    # An R-0109 trigger the handoff declares needs a pitch verdict, which can be
    # recorded only on an existing issue (AC4): file, record it, then post.
    if args.mutates_live:
        refuse("--mutates-live declares an R-0109 pitch-inspection trigger, and its "
                     "verdict can be recorded only once the issue exists. File without "
                     "--handoff-file, record the verdict (tools/gh/pitch_receipt.py record "
                     "--issue <N> --check7 <clear|trip>), then post the handoff with l1-post. "
                     "Nothing was filed (harmonic-forge#1751 AC4).")
    if args.body_file == "-":
        refuse("--handoff-file needs --body-file to name a file, not stdin: the dry-run "
                     "receipt binds its content (harmonic-forge#1751).")
    return True


def _caller_dir() -> Path:
    """The directory the caller ran the filing from (pitch-inspection change 1):
    `HF_CALLER_CWD` as `_caller_path` consumed it, else this process's cwd."""
    return Path(_caller_path.CONSUMED or os.getcwd())


def _read_handoff_file(refuse, args) -> str | None:
    """The handoff, read as l1_post reads a body (regular, non-symlink), with
    its issue-number placeholder required (AC2). Refuses before any network."""
    import l1_post
    path = Path(args.handoff_file)
    if path.is_symlink() or not path.is_file():
        refuse(f"--handoff-file {args.handoff_file} must name a regular, non-symlink file.")
        return None
    try:
        body = path.read_text(encoding="utf-8")
    except OSError as exc:
        refuse(f"cannot read --handoff-file {args.handoff_file}: {exc}")
        return None
    problems = l1_post.issue_placeholder_problems(body, args.repo)
    if problems:
        refuse("--handoff-file: " + "; ".join(problems)
               + ". Nothing was filed (harmonic-forge#1751 AC2).")
        return None
    return body


def _handoff_board(refuse, repo: str) -> tuple[str, str] | None:
    """Pitch-inspection change 2: a --handoff-file filing needs its board,
    since the board write and the handoff's board-field check both follow
    creation. No board, or one that does not resolve, refuses before creation."""
    try:
        board = resolve_board_for_repo(repo)
    except (SystemExit, Exception) as exc:
        why = str(exc) if isinstance(exc, SystemExit) else f"{type(exc).__name__}: {exc}"
        refuse(f"{why}\n--handoff-file: the board for {repo} does not resolve, so the "
               "board write and the handoff's board-field check cannot follow creation. "
               "Nothing was filed; fix the mapping, or file without --handoff-file "
               "(harmonic-forge#1751).")
        return None
    if not board or not board[0] or not board[1]:
        refuse(f"--handoff-file: no project board is configured for {repo}, so the "
               "handoff's board fields cannot be written. Nothing was filed; file without "
               "--handoff-file (harmonic-forge#1751).")
        return None
    return board


def _origin_main_sha(cwd: Path) -> tuple[str | None, str]:
    """origin/main's SHA after `git fetch origin main` in `cwd` (the caller's
    checkout, where the child l1-post resolves it), or (None, why)."""
    try:
        fetch = subprocess.run(["git", "fetch", "--quiet", "origin", "main"], cwd=cwd,
                               capture_output=True, text=True, check=False)
        if fetch.returncode:
            return None, (f"`git fetch origin main` failed in {cwd}: "
                          f"{(fetch.stderr or '').strip() or f'exit {fetch.returncode}'}")
        rev = subprocess.run(["git", "rev-parse", "--verify", "refs/remotes/origin/main^{commit}"],
                             cwd=cwd, capture_output=True, text=True, check=False)
    except OSError as exc:
        return None, f"git could not run in {cwd}: {exc}"
    if rev.returncode or not rev.stdout.strip():
        return None, f"origin/main does not resolve in {cwd}: {(rev.stderr or '').strip()}"
    return rev.stdout.strip(), ""


def _handoff_pre_issue(refuse, args, body: str, labels: list[str], board, milestones,
                       skip: set[str]) -> None:
    """AC1: every l1-post handoff check, run before the issue exists against
    the values this filing sets (`l1_post.pre_issue_steps`), refused together.
    Under --dry-run each refusal is its own defect, and the steps named in
    `skip`, whose input was already refused, do not run (harmonic-forge#1879)."""
    import l1_post
    cwd = _caller_dir()
    sha, why = _origin_main_sha(cwd)
    if sha is None:
        refuse(f"--handoff-file: {why}. Nothing was filed (harmonic-forge#1751).")
        return
    pre = l1_post.PreIssue(
        repo=args.repo, labels=labels, tier=args.tier, theme=args.theme, venture=args.venture,
        milestone=args.milestone if milestones else None, milestone_titles=sorted(milestones or {}),
        board=board, sha=sha, cwd=cwd, board_check=filing_board_field_errors)
    steps = l1_post.pre_issue_steps(
        body, pre, plan_first=args.plan_first, mutates_live=args.mutates_live,
        cross_repo=args.cross_repo, milestone_ack=None)
    groups = [[step] for step in steps if step.name not in skip] if args.dry_run else [steps]
    for group in groups:
        try:
            l1_post._collect(group)
        except SystemExit as exc:
            if args.dry_run and not str(exc).startswith("[l1-post] "):
                raise
            refuse(f"the handoff would be refused, so nothing was filed "
                   f"(harmonic-forge#1751):\n{exc}")


def _filled_path(handoff_file: str, issue: int) -> Path:
    """`<stem>.<N><suffix>` beside the handoff file, absolute."""
    path = Path(handoff_file).resolve()
    return path.with_name(f"{path.stem}.{issue}{path.suffix}")


def _write_filled(path: Path, body: str, issue: int) -> bool:
    """AC2: the handoff with every placeholder outside fenced blocks filled in,
    written to a new file (exclusive create). False when it was not written."""
    import l1_post
    try:
        with open(path, "x", encoding="utf-8") as handle:
            handle.write(l1_post.fill_issue_placeholders(body, issue))
    except OSError as exc:
        print(f"[GH] ERROR: the filled handoff {path} was not written: {exc}", file=sys.stderr)
        return False
    return True


def _handoff_flags(args) -> list[str]:
    # --cross-repo is the one flag left to forward: --mutates-live is refused in
    # this mode (F1751 preclose pass 1) and --milestone-ack was deleted (F1751
    # sticky-wicket PATCH), so no forwarded flag carries a value to re-split.
    return ["--cross-repo"] if args.cross_repo else []


def _handoff_route(args, filled: Path | None) -> dict:
    """AC8: the owed route names the filled file and every l1-post flag. A file
    this run did not write is never named (F1751 preclose pass 1): the route
    then renders the generic `--file <handoff.md>` command."""
    route = {"kind": "handoff", "plan_first": args.plan_first, "flags": _handoff_flags(args)}
    if filled is not None:
        route["file"] = str(filled)
    return route


def _run_l1_post(l1_args: list[str], cwd: Path) -> int:
    """One child `mise run l1-post` from the caller's directory (pitch-inspection
    change 1), so a consuming repo's own entry (HRSE2's tools worktree) runs it.
    Output streams to the caller; the exit code is the only result read."""
    try:
        return subprocess.run(["mise", "run", "l1-post", "--", *l1_args], cwd=cwd,
                              check=False).returncode
    except OSError as exc:
        print(f"[GH] ERROR: `mise run l1-post` could not run in {cwd}: {exc}", file=sys.stderr)
        return 127


def _post_handoff(args, issue_url: str, issue: int, filled: Path, unfinished: list[str]) -> None:
    """AC7: re-resolve origin/main, then l1-post's dry run and, only when it
    is clean, the real post. Each miss is one `unfinished` entry (AC8); the
    obligation is cleared by l1-post's own discharge, never here."""
    repair = handoff_owed.discharge_command(args.repo, issue, _handoff_route(args, filled))
    cwd = _caller_dir()
    # Pitch-inspection change 3: re-fetched immediately before the dry run, so
    # main moving during creation never strands the run.
    sha, why = _origin_main_sha(cwd)
    if sha is None:
        unfinished.append(f"handoff post: {why}, so l1-post was not run; {repair}")
        return
    l1_args = ["--repo", args.repo, "--issue", str(issue), "--kind", "handoff",
               "--file", str(filled), "--sha", sha, "--branch", "main",
               "--plan-first", args.plan_first, *_handoff_flags(args)]
    if _run_l1_post([*l1_args, "--dry-run"], cwd) != 0:
        unfinished.append(f"handoff dry run: `mise run l1-post` refused the filled handoff (see "
                          f"its output above), so nothing was posted; fix {filled}, then {repair}")
        return
    clear = handoff_owed.clear_command(f"{args.repo}#{issue}")
    if _run_l1_post(l1_args, cwd) != 0:
        unfinished.append(f"handoff post: `mise run l1-post` failed after a clean dry run. The "
                          f"handoff may have posted with only its read-back failing, so check "
                          f"{issue_url} first: if it is there, {clear}; if not, {repair}")
        return
    if any(e.get("repo") == args.repo and e.get("issue") == issue
           for e in handoff_owed.outstanding(handoff_owed.session_id())):
        unfinished.append(f"handoff post: l1-post exited 0 but the obligation still stands, so "
                          f"the post is unconfirmed. Check {issue_url} first: if the handoff is "
                          f"there, {clear}; if not, {repair}")
        return
    print(f"[GH] handoff posted on {issue_url}")


def _handoff_then_exit(args, issue_url: str, unfinished: list[str],
                       filed: tuple[int, Path, str] | None) -> int:
    """The post-create exit. A --handoff-file filing writes its filled handoff
    (AC2), so the owed route's file exists whatever else failed, then, with
    every step finished, posts it (AC7); with any step unfinished it posts
    nothing, keeps the obligation and says not to re-run the filing (AC8).
    Without --handoff-file this is `_post_create_exit`, unchanged (AC9)."""
    if filed is not None:
        issue, filled, _body = filed
        repair = handoff_owed.discharge_command(args.repo, issue, _handoff_route(args, filled))
        # The filled handoff was written at creation, before the route was
        # recorded (F1751 preclose pass 1); a failed write is already unfinished.
        if not unfinished and filled is not None:
            _contained(unfinished, "handoff post", repair,
                       _post_handoff, args, issue_url, issue, filled, unfinished)
    code = _post_create_exit(issue_url, unfinished)
    if code and getattr(args, "handoff_file", None) is not None:
        print(f"[GH] Do not re-run this filing command: {issue_url} exists, and a re-run files "
              "a duplicate. Finish the steps above on that issue (harmonic-forge#1751).",
              file=sys.stderr)
    return code
