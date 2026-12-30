"""R-0352 deferrals: post one at filing, or on an issue that already exists."""

import sys

import deferral_store  # harmonic-forge#1564
import gh_issue_common
import handoff_owed
from gh_issue_common import _repair
from gh_issue_exceptions import (
    _discharge_exception, _discharge_repair, _discharged, _refuse_awaiting_ui_grant,
)
from gh_issue_milestones import fetch_milestones, is_parking_milestone


def _deferral_retry(args, issue: int) -> str:
    """The idempotent `--defer-existing` retry for this deferral."""
    return handoff_owed.discharge_command(args.repo, issue, {
        "kind": "deferral", "trigger": args.deferral_trigger, "owner": args.deferral_owner})


def _post_deferral(args, issue: int, issue_url: str) -> bool:
    """harmonic-forge#1382: a filing into a parking milestone posts the R-0352
    deferral comment (trigger, owner, record) and only then clears the
    handoff obligation -- `_discharge_exception`'s order, so a comment that
    fails to post leaves the obligation standing. True on OK."""
    comment = (
        f"## R-0352 deferral: parked in `{args.milestone}`\n\n"
        f"Filed into a parking milestone, so no Lane 1 handoff accompanies "
        f"this filing (R-0404 posts a handoff only for current-release work). "
        f"This comment is the deferral record.\n\n"
        f"**Trigger:** {args.deferral_trigger.strip()}\n"
        f"**Owner:** {args.deferral_owner.strip()}\n"
        f"**Record:** this comment.\n"
    )
    result = gh_issue_common._post_comment(args.repo, issue, comment)
    if result.returncode != 0:
        retry = _repair(lambda: _deferral_retry(args, issue))
        print(f"[GH] ERROR: the R-0352 deferral could not be posted to "
              f"{issue_url}:\n{result.stderr}\n[GH] The handoff obligation "
              f"therefore STANDS. Retry the deferral on the existing issue "
              f"(no second filing):\n  {retry}", file=sys.stderr)
        return False
    if not _discharged(args.repo, issue, _repair(lambda: _deferral_retry(args, issue))):
        return False
    print(f"[GH] R-0352 deferral recorded on {issue_url} (parked in "
          f"{args.milestone}); no handoff owed.")
    return True


DEFERRAL_HEADING = "## R-0352 deferral"


def _defer_existing(args) -> int:
    """harmonic-forge#1382 C2: retry the R-0352 deferral for an issue that
    already exists, with no second filing. Refuses unless the issue's live
    milestone is a later numbered release or `Later`. Idempotent: a deferral comment already on the
    issue (a POST that timed out after the server accepted it) discharges the
    obligation without posting again. 0 on discharge, 1 otherwise."""
    issue = args.defer_existing
    got = gh_issue_common._run(["gh", "api", f"repos/{args.repo}/issues/{issue}", "--jq",
                                "[.html_url, (.milestone.title // \"\")] | @tsv"], check=False)
    if got.returncode != 0 or not got.stdout.strip():
        print(f"[GH] ERROR: cannot read {args.repo}#{issue}: {got.stderr.strip()}",
              file=sys.stderr)
        return 1
    issue_url, _, milestone = got.stdout.strip().partition("\t")
    titles = fetch_milestones(args.repo)
    if not milestone or not is_parking_milestone(milestone, titles):
        print(f"[GH] ERROR: {args.repo}#{issue} is in {milestone or 'no milestone'!r}, not a "
              "parking milestone; a deferral does not discharge it (post its handoff).",
              file=sys.stderr)
        return 1
    from release_milestone import is_release_title
    if milestone != "Later" and not is_release_title(milestone):  # harmonic-forge#2254
        print(f"[GH] ERROR: {args.repo}#{issue} is in {milestone!r}: it is not a numbered "
              "release. Move the issue to a numbered release, or to 'Later', then retry.",
              file=sys.stderr)
        return 1
    comments = gh_issue_common._run(["gh", "api", "--paginate",
                                     f"repos/{args.repo}/issues/{issue}/comments?per_page=100",
                                     "--jq", ".[].body"], check=False)
    if comments.returncode != 0:
        print(f"[GH] ERROR: cannot read the comments of {args.repo}#{issue}: "
              f"{comments.stderr.strip()}", file=sys.stderr)
        return 1
    if any(line.startswith(DEFERRAL_HEADING) for line in comments.stdout.splitlines()):
        if not _discharged(args.repo, issue, _deferral_retry(args, issue)):
            return 1
        print(f"[GH] the R-0352 deferral is already on {issue_url}; obligation cleared.")
        return 0
    args.milestone = milestone
    return 0 if _post_deferral(args, issue, issue_url) else 1


def _defer_existing_ui(args) -> int:
    """harmonic-forge#1680: claim `awaiting-ui-grant` for an issue that already
    exists. Refuses a parking milestone (its route is the R-0352 deferral), then
    runs the guard BEFORE the idempotency shortcut, so a re-run after
    `ui_grant.py record` re-owed the handoff refuses instead of clearing it
    again. An exception comment already on the issue discharges without a
    second post. 0 on discharge, 1 otherwise."""
    import ui_grant
    issue = args.defer_existing
    got = gh_issue_common._run(["gh", "api", f"repos/{args.repo}/issues/{issue}", "--jq",
                                "[.html_url, (.milestone.title // \"\")] | @tsv"], check=False)
    if got.returncode != 0 or not got.stdout.strip():
        print(f"[GH] ERROR: cannot read {args.repo}#{issue}: {got.stderr.strip()}",
              file=sys.stderr)
        return 1
    issue_url, _, milestone = got.stdout.strip().partition("\t")
    titles = fetch_milestones(args.repo)
    if milestone and titles and is_parking_milestone(milestone, titles):
        print(f"[GH] ERROR: {args.repo}#{issue} is in the parking milestone {milestone!r}; "
              "its route is the R-0352 deferral (--deferral-trigger/--deferral-owner), not "
              f"--handoff-exception {args.handoff_exception}.", file=sys.stderr)
        return 1
    try:
        thread = ui_grant.issue_comments(args.repo, issue)
    except (ui_grant.RecordRefused, OSError) as exc:  # M1: gh failing to start refuses too
        thread, read_error = None, exc
    refusal = (_refuse_awaiting_ui_grant(args.repo, issue, thread) if thread is not None
               else f"cannot read {args.repo}#{issue}'s comments: {read_error}")
    if refusal is not None:
        print(f"[GH] ERROR: --handoff-exception {args.handoff_exception} refused: {refusal}\n"
              f"[GH] The handoff obligation on {issue_url}, if any, STANDS.", file=sys.stderr)
        return 1
    heading = f"{deferral_store.DEFERRAL_HEADING} `{args.handoff_exception}`"
    if any((c.get("body") or "").replace("\r\n", "\n").split("\n", 1)[0] == heading
           for c in thread):
        if not _discharged(args.repo, issue, _discharge_repair(args.repo, issue)):
            return 1
        print(f"[GH] the {args.handoff_exception} exception is already on {issue_url}; "
              "obligation cleared.")
        return 0
    return 0 if _discharge_exception(args, issue, issue_url) is True else 1
