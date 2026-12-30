"""R-0039 exceptions to the handoff obligation: the blocker link, the comment, the discharge."""

import re
import shlex
import sys
from pathlib import Path

import deferral_store  # harmonic-forge#1564
import gh_issue_common
import handoff_owed
from gh_issue_common import _contained, _posted_login, _repair

BLOCKED_ON_PREREQUISITE = "blocked-on-prerequisite"
_BLOCKER = re.compile(r"^([\w.-]+/[\w.-]+)#(\d+)$")


def _parse_blocker(text: str) -> tuple[str, int] | None:
    """`OWNER/REPO#N` as (repo, number), or None (harmonic-forge#1381)."""
    match = _BLOCKER.match((text or "").strip())
    return (match.group(1), int(match.group(2))) if match else None


def _link_blocker(repo: str, issue: int, blocker: str) -> bool:
    """Write `issue` blocked_by `blocker` and confirm it by re-reading. True on OK.

    harmonic-forge#1381 AC2. The write takes the blocker's numeric REST `id`
    (sent with `-F`, so it is an integer). A duplicate returns 422 ("already
    been taken"), so the status code is never the verdict: the link counts
    only when a re-read of `blocked_by` lists the blocker."""
    blocker_repo, blocker_number = _parse_blocker(blocker)
    looked_up = gh_issue_common._run(["gh", "api", f"repos/{blocker_repo}/issues/{blocker_number}",
                                      "--jq", ".id"], check=False)
    blocker_id = (looked_up.stdout or "").strip()
    if looked_up.returncode != 0 or not blocker_id.isdigit():
        print(f"[GH] ERROR: --blocked-by {blocker} could not be read:\n"
              f"{looked_up.stderr}", file=sys.stderr)
        return False
    gh_issue_common._run(["gh", "api", "-X", "POST",
                          f"repos/{repo}/issues/{issue}/dependencies/blocked_by",
                          "-F", f"issue_id={blocker_id}"], check=False)
    listed = gh_issue_common._run(["gh", "api", f"repos/{repo}/issues/{issue}/dependencies/blocked_by",
                                   "--jq", ".[].id"], check=False)
    if listed.returncode != 0 or blocker_id not in (listed.stdout or "").split():
        print(f"[GH] ERROR: the blocked_by link to {blocker} is not listed on "
              f"{repo}#{issue} after the write.", file=sys.stderr)
        return False
    return True


def _discharge_repair(repo: str, issue: int) -> str:
    """harmonic-forge#1578: the exception path's literal discharge call
    (`discharge_command()` there names a handoff that is not owed)."""
    return (f"python3 -c 'import sys; sys.path.insert(0, \"{Path(__file__).resolve().parents[1] / 'hooks'}\"); "
            f"import handoff_owed; sys.exit(handoff_owed.discharge(\"{repo}\", {issue}) < 0)'")


def _discharged(repo: str, issue: int, repair: str) -> bool:
    """Clear the obligation; False, `repair` printed, on a failed store write (#1578 AC1)."""
    if handoff_owed.discharge(repo, issue) >= 0:
        return True
    print("[GH] ERROR: the comment is posted but the handoff obligation could not "
          f"be cleared from the store. Clear it with:\n  {repair}", file=sys.stderr)
    return False


def _refuse_awaiting_ui_grant(repo: str, issue: int, comments=None) -> str | None:
    """harmonic-forge#1680: why `awaiting-ui-grant` does not apply to `repo#issue`, or
    None. Off a home repo no UI line is owed; once the plan grant is recorded the
    handoff is owed now. A comment read that fails refuses (fail closed). `comments`
    is a thread already read by `ui_grant.issue_comments`. Lazy import, as
    `is_parking_milestone` does with `l1_post`."""
    import ui_grant
    if not ui_grant.imc_waiver.is_home_repo(repo):
        return f"no UI line is owed in {repo}; this exception does not apply"
    key = ui_grant.imc_waiver.issue_key(repo, issue) or f"{repo}#{issue}"
    try:
        thread = comments if comments is not None else ui_grant.issue_comments(repo, issue)
    # Sticky-wicket PATCH M1: any read error fails closed, gh failing to
    # start (an OSError) included.
    except (ui_grant.RecordRefused, OSError) as exc:
        return f"cannot read {repo}#{issue}'s comments to check for a UI plan grant: {exc}"
    recorded = ui_grant.find_record(thread, key, "plan")
    if recorded is not None:
        return (f"the UI plan grant is already recorded on {recorded.get('html_url') or repo}; "
                "post the handoff")
    return None


def ui_change_refusal(reason: str | None) -> str | None:
    """Why `reason` does not declare a UI change, or None (harmonic-forge#1680,
    operator D60, good faith). Sticky-wicket PATCH M2: one classifier, l1_post's.
    The line is extracted and read exactly as `l1_post.validate_ui_brand` reads a
    handoff's, so a value this claims as a UI change is one the handoff check
    sends to the plan grant, and `none` here is `none` there. Lazy import, as
    `is_parking_milestone` does with `l1_post`."""
    import l1_post
    import ui_grant
    match = ui_grant.UI_CHANGE_RE.search(reason or "")
    value = match.group("text").strip().strip("*").strip() if match else ""
    if not value or not l1_post.is_substantive(value) or re.fullmatch(r"<[^<>]*>", value):
        return ("--handoff-exception-reason must carry the draft handoff's filled "
                "`**UI change:** <what is replaced and what goes away>` line")
    if l1_post._UI_NONE.match(value):
        return ("the reason's `**UI change:**` is `none`; a handoff with no UI change "
                "is not waiting on a UI plan grant, so post it")
    return None


def _discharge_exception(args, issue: int, issue_url: str, unfinished: list | None = None):
    """Apply an R-0039 filing-bar exception, if one was claimed. True on OK.

    AC3: the reason is posted to the ISSUE and only then is the obligation
    cleared -- never to local state alone. The ordering is the point. If the
    comment fails to post, the obligation deliberately stands, so a claimed
    exception that left no public trace still blocks the turn.

    `argparse` already refuses `--handoff-exception` without a reason, so by
    the time this runs the pair is either both-absent or both-present.
    harmonic-forge#1578: each step runs in `_contained`, and a step that does not
    finish appends one `<step>: <what did not happen>; <repair>` entry (P2).
    """
    if not getattr(args, "handoff_exception", None):
        return True
    u, step = (unfinished if unfinished is not None else []), "R-0039 exception record"
    awaiting_ui = args.handoff_exception == handoff_owed.AWAITING_UI_GRANT
    if awaiting_ui and (refusal := _refuse_awaiting_ui_grant(args.repo, issue)) is not None:
        # harmonic-forge#1680: the issue exists, so the obligation standing is correct.
        print(f"[GH] ERROR: --handoff-exception {args.handoff_exception} refused: {refusal}\n"
              f"[GH] The handoff obligation on {issue_url} therefore STANDS.", file=sys.stderr)
        u.append(f"{step}: {args.handoff_exception} refused ({refusal}), so the obligation "
                 "stands; post the handoff")
        return False
    clear = _repair(lambda: _discharge_repair(args.repo, issue))
    watch_words = (f"run record_deferral.py --repo {args.repo} --issue {issue} --operator-login "
                   "with the login that posted the comment")
    recorded_kind = args.handoff_exception in deferral_store.RECORDED_EXCEPTIONS
    rest = (f"post the exception comment on {issue_url} by hand, "
            + (f"{watch_words}, " if recorded_kind else "") + f"then {clear}")
    # harmonic-forge#1381 AC2: the link before the reason comment; a failed
    # link leaves the obligation standing and posts no discharge.
    blocker = getattr(args, "blocked_by", None)
    if args.handoff_exception == BLOCKED_ON_PREREQUISITE:
        link = f"confirm or add it, then {rest}"
        linked = _contained(u, f"blocked_by link to {blocker}", link, _link_blocker, args.repo, issue, blocker)
        if not linked:
            print(f"[GH] The handoff obligation on {issue_url} therefore STANDS.",
                  file=sys.stderr)
            if linked is False:
                u.append(f"{step}: the blocked_by link to {blocker} is not confirmed on the issue "
                         "(lookup, write or re-read failed, see the [GH] line), so the exception "
                         f"comment and the obligation clear were not attempted; {link}")
            return False
    reason = args.handoff_exception_reason
    comment = (
        f"{deferral_store.DEFERRAL_HEADING} `{args.handoff_exception}`\n\n"
        f"No Lane 1 handoff accompanies this filing. R-0039 permits that for "
        f"this case, and requires the claim to be recorded rather than "
        f"assumed — this comment is that record (R-0352's deferral shape).\n\n"
        + ("**Reason given:** " if getattr(args, "defer_existing", None) is not None
           else "**Reason given at filing time:** ") + f"{reason}\n"
    )
    if awaiting_ui:
        # harmonic-forge#1680 step 4a: R-0352's trigger and owner, fixed.
        import ui_grant  # the guard above already imported it
        ui_key = ui_grant.imc_waiver.issue_key(args.repo, issue) or f"{args.repo}#{issue}"
        comment += (
            f"**Trigger:** the operator's UI plan grant recorded on this issue "
            f"(`## UI plan grant — {ui_key}`), after which the handoff is owed again\n"
            f"**Owner:** the operator (the `UI {ui_key}` line), then Lane 1 (the handoff)\n"
        )
    if recorded_kind:
        # harmonic-forge#1564: the release grammar, where the operator reads it.
        comment += f"\n{deferral_store.RELEASE_SENTENCE}\n"
    result = _contained(u, f"{step} comment", rest, gh_issue_common._post_comment, args.repo, issue, comment)
    if result is None:
        return False
    if result.returncode != 0:
        print(f"[GH] ERROR: --handoff-exception was claimed but its reason "
              f"could not be posted to {issue_url}:\n{result.stderr}\n"
              f"[GH] The handoff obligation therefore STANDS. Re-run the "
              f"comment, or post the handoff.", file=sys.stderr)
        u.append(f"{step}: the comment was not posted, so the obligation stands; {rest}")
        return False
    if recorded_kind:
        # harmonic-forge#1564: Lane 1's belt watches this deferral for the
        # operator's `go`. The POST above carries no --jq, so its stdout is the
        # whole comment JSON, and its `user.login` is the filing login.
        login = _posted_login(result.stdout)
        # harmonic-forge#1578 P2: a command only when the login was read, else words.
        watch = (f"python3 tools/gh/record_deferral.py --repo {args.repo} --issue {issue} "
                 f"--operator-login {shlex.quote(login)}" if login else watch_words)
        recorded = _contained(u, "deferral watch record", watch, deferral_store.record_deferral,
                              args.repo, issue, "filing", operator_login=login)
        if recorded is False or (login is None and recorded is not None):
            what = ("the comment's login could not be read" if login is None
                    else "the watch entry was not written")
            print(f"[GH] ERROR: {what}; the belt will not watch {args.repo}#{issue} for a "
                  f"release until you {watch if login is None else 'run: ' + watch}", file=sys.stderr)
            u.append(f"deferral watch record: {what}, so the belt does not watch it; {watch}")
    # Operator D139 (sticky-wicket PATCH, epoch-1 pass 2): no reread after the
    # clear. The guard read above is the check; a grant recorded between it and
    # the clear in another session is the accepted race, and `ui_grant.py
    # record` re-owes the handoff when it lands after the clear.
    cleared = _contained(u, "obligation clear", clear, _discharged, args.repo, issue, clear)
    if not cleared:
        if cleared is False:
            u.append(f"{step}: the comment is posted but the obligation was not cleared; {clear}")
        return False
    print(f"[GH] R-0039 exception '{args.handoff_exception}' recorded on "
          f"{issue_url}; no handoff owed.")
    return True
