#!/usr/bin/env python3
"""The `merge-record` commit status: does this PR's issue hold the record its merge needs? (harmonic-forge#1870)

Run by `.github/workflows/merge-record.yml` from the default branch only, so a
PR cannot change the rule that judges it. `main` requires the status, so GitHub
refuses a merge without its record from anywhere, not only from a machine that
runs the local hooks. The hooks keep their decisions and answer sooner.

`decide` holds the rules, in order:

1. the merge would close an issue (GitHub's own list): `failure`;
2. a bot's PR needs no review record;
3. the PR names no issue: `failure`;
4. a `tooling-exception` issue: its newest preclose record must cover this head;
5. any other issue: its newest Lane 3 report must be a PASS for this head, or a
   carry-forward must bring a PASS to it;
6. except that a PR of release documents alone needs no report. The infographic
   page counts as one only while the release's own grant covers this head;
7. whatever passes so far, a bot's PR and a release's included, also needs the
   operator's live merge grant on record (`merge_grant.py`): on the issue as
   `F<issue>`, or on the PR as `F<PR>`. Without one it is `pending`.

A read that fails is `failure` and names the read. `pending` means that the
record is not there yet. Both block a merge.

The PR's code is only ever git objects in the merge guard's bare cache clone:
never checked out, never run. The repo is public, so a comment counts only when
the repo's own account wrote it.

    python3 tools/gh/merge_record.py --repo OWNER/REPO [--pr N]

Without `--pr` it judges every open PR to the default branch. Exit 0 once the
statuses are written, whatever they say; 1 when one could not be written, or
when the open PRs could not be listed, so that no status could be.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

_TOOLS = Path(__file__).resolve().parents[1]
for _folder in ("onboard", "hooks", "gh"):
    sys.path.insert(0, str(_TOOLS / _folder))

import _carry_forward as carry
import block_missing_preclose_inspection as guard
import check_lane3_ready as clr
import gate_ci
import manifest_scope
import merge_grant
import preclose_passes
import preclose_record

CONTEXT = "merge-record"
#: GitHub's limit on a status description.
DESCRIPTION_MAX = 140
#: The hook's own limit is 12 s, and a cold clone alone took 9.3 s.
FETCH_SECONDS = 120
GH_SECONDS = 60
#: Worst first: two PRs on one head share its one status.
WORST = ("failure", "pending", "success")
#: `release_grant.DOCS` without its `PAGE`, which a test holds this to.
RELEASE_DOCS = ("README.md", "docs/ROADMAP.md", "docs/ide.md")
RELEASE_NOTES = "release-notes/"


class ReadFailed(Exception):
    """A read the decision needs did not answer. The text names it."""


@dataclass
class Facts:
    """What was read about one PR. `decide` reads nothing else."""

    repo: str
    number: int
    head: str
    closing: list[str] = field(default_factory=list)
    #: `merge_issues`' answer: a list, `UNRESOLVED`, or None for a failed read.
    issues: list[str] | str | None = None
    labels: set[str] = field(default_factory=set)
    #: A tooling issue: its newest record, and whether that covers this head.
    receipt: dict | None = None
    accepted: bool = False
    refusal: str | None = None
    #: The account's own comments, on the issue and on the PR.
    comments: list[dict] = field(default_factory=list)
    pr_comments: list[dict] = field(default_factory=list)
    #: Any other issue: every path the PR touches, and why the carried change is
    #: not this head's.
    paths: list[str] = field(default_factory=list)
    patch_refusals: list[str] = field(default_factory=list)


def decide(facts: Facts, now: datetime) -> tuple[str, str]:
    """`(state, description)` for one PR at `now`. Reads nothing."""
    state, text = _reviewed(facts, now)
    return _granted(facts, text, now) if state == "success" else (state, text)


def _granted(facts: Facts, text: str, now: datetime) -> tuple[str, str]:
    """The one rule every passing PR still has to meet: a live merge grant."""
    threads = [(merge_grant.batch_auth.issue_key(facts.repo, number), comments)
               for number, comments in [*((issue, facts.comments) for issue in facts.issues[:1]),
                                        (facts.number, facts.pr_comments)]]
    reasons = []
    for key, comments in threads:
        why = merge_grant.covers(comments, key, facts.head, now)
        if why is None:
            until = merge_grant.live_until(comments, key, facts.head, now)
            return "success", f"{text}; merge grant until {merge_grant.local_time(until)}"
        if why != merge_grant.NO_RECORD:
            reasons.append(why)
    why = f" ({'; '.join(reasons)})" if reasons else ""
    return "pending", f"no live merge grant: BATCH {threads[0][0]}{why}"


def _reviewed(facts: Facts, now: datetime) -> tuple[str, str]:
    """The review record's own answer, before the grant is asked about."""
    if facts.closing:
        return "failure", f"the merge would close {', '.join(facts.closing)}: unlink it from the PR"
    if facts.issues is None:
        return "failure", "could not read which issue this PR is for"
    if facts.issues == guard.UNRESOLVED:
        name = facts.repo.split("/")[-1]
        return "failure", f"names no issue: use a <type>/<N>-<slug> branch, or end the title ({name}#<N>)"
    if not facts.issues:
        return "success", "a bot's PR"
    issue = f"#{facts.issues[0]}"
    if guard.TOOLING_EXCEPTION_LABEL in facts.labels:
        return _tooling(facts, issue)
    documents = RELEASE_DOCS
    if merge_grant.release_covers(facts.pr_comments, merge_grant.batch_auth.issue_key(facts.repo, facts.number),
                                  facts.head, now):
        documents += (merge_grant.release_grant.PAGE,)
    if facts.paths and all(path in documents or path.startswith(RELEASE_NOTES)
                           for path in facts.paths):
        return "success", "release documents only"
    return _gated(facts, issue)


def _tooling(facts: Facts, issue: str) -> tuple[str, str]:
    if guard.PRECLOSE_LABEL not in facts.labels:
        return "pending", f"{issue} has no {guard.PRECLOSE_LABEL} label yet"
    if not preclose_passes.accepting_entry(facts.receipt):
        return "pending", f"{issue} has no completed preclose record yet"
    if preclose_passes.close_refusal(facts.receipt) is not None:
        return "failure", f"{issue}'s last preclose pass left blocking findings"
    if not facts.accepted:
        why = f" ({facts.refusal})" if facts.refusal else ""
        return "failure", f"{issue}'s preclose record does not cover this head{why}"
    return "success", f"{issue}'s preclose record covers this head"


def _gated(facts: Facts, issue: str) -> tuple[str, str]:
    reports = [c for c in facts.comments if carry.is_gate_report(c.get("body") or "")]
    newest = max(reports, key=lambda c: int(c["id"]), default=None)
    if newest is not None:
        verdict = gate_ci.verdict_of(newest["body"])
        if verdict != "PASS":
            return "failure", f"{issue}'s newest Lane 3 report is {verdict or 'without a readable verdict'}"
        refusals = carry.check_pass_comment(facts.comments, int(newest["id"]), facts.head)
        if not refusals:
            return "success", f"{issue}'s Lane 3 PASS covers this head"
        if clr.same_sha(gate_ci.gated_sha(newest["body"]), facts.head):
            return "failure", f"{issue}'s PASS does not count: {refusals[0]}"
    fields = carried(facts)
    if fields is None:
        return "pending", f"{issue} has no Lane 3 PASS for this head yet"
    refusals = carried_refusals(facts, fields) or facts.patch_refusals
    if refusals:
        return "failure", f"{issue}'s carry-forward does not count: {refusals[0]}"
    return "success", f"{issue}'s Lane 3 PASS was carried forward to this head"


def carried(facts: Facts) -> dict[str, str] | None:
    """The newest carry-forward's fields when it names this head, else None."""
    fields = carry.newest_carry_forward(facts.comments)
    return fields if fields and clr.same_sha(fields["sha"], facts.head) else None


def carried_refusals(facts: Facts, fields: dict[str, str]) -> list[str]:
    """What the comments alone say against a carried PASS."""
    report = int(fields["pass"])
    return [*carry.check_pass_comment(facts.comments, report, fields["from-sha"]),
            *carry.check_no_newer_gate_report(facts.comments, report)]


# ---------------------------------------------------------------- the reads

def run_gh(args, seconds: int = GH_SECONDS) -> subprocess.CompletedProcess:
    """Plain `gh` with the caller's own `GH_TOKEN`: a runner has no login folder."""
    return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=seconds, check=False)


def read(what: str, *args: str) -> str:
    try:
        result = run_gh(args)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReadFailed(f"{what} ({type(exc).__name__})") from exc
    if result.returncode:
        print(f"[merge-record] {what}: gh exited {result.returncode}: {result.stderr.strip()}", file=sys.stderr)
        raise ReadFailed(what)
    return result.stdout


def read_json(what: str, *args: str):
    try:
        return json.loads(read(what, *args))
    except ValueError as exc:
        raise ReadFailed(f"{what} (not JSON)") from exc


def read_rows(what: str, path: str, shape: str) -> list[dict]:
    """Every page of a REST list, one object per row."""
    out = read(what, "api", "--paginate", path, "--jq", f".[] | {shape} | tojson")
    try:
        return [json.loads(line) for line in out.splitlines() if line.strip()]
    except ValueError as exc:
        raise ReadFailed(f"{what} (not JSON)") from exc


def _hook_gh(*args: str, cwd: str | None = None, repo: str | None = None) -> str | None:
    """The guard's `_gh` on this reader: stdout, or None on any failure."""
    del cwd, repo
    try:
        return read("gh", *args)
    except ReadFailed:
        return None


def use_plain_gh() -> None:
    """Point the reused readers at plain `gh`. Theirs read through a login
    folder, and answer nothing without one."""
    preclose_record.RUNNER = lambda args, _repo, _seconds: run_gh(args)
    guard._gh = _hook_gh
    guard.FETCH_BUDGET_SECONDS = FETCH_SECONDS


def own_comments(comments: list[dict], account: str) -> list[dict]:
    """The comments the repo's own account wrote. Anyone can write one that
    looks like a PASS, or like a FAIL."""
    return [c for c in comments if manifest_scope.same_login(c.get("login"), account)]


def _thread(what: str, repo: str, number: int, account: str) -> list[dict]:
    return own_comments(read_rows(what, f"repos/{repo}/issues/{number}/comments?per_page=100",
                                  "{id, created_at, updated_at, body, login: .user.login}"), account)


def gather(repo: str, number: int, head: str, account: str) -> Facts:
    """Read what `decide` needs for one PR, and no more. Raises on a failed read."""
    facts = Facts(repo, number, head)
    view = read_json("the PR", "pr", "view", str(number), "--repo", repo, "--json",
                     "headRefOid,changedFiles,closingIssuesReferences")
    if view.get("headRefOid") != head:
        raise ReadFailed("the PR's head, which moved during the read")
    closing = view.get("closingIssuesReferences")
    if not isinstance(closing, list):
        raise ReadFailed("the issues this PR will close")
    facts.closing = [f"#{ref.get('number')}" for ref in closing]
    if facts.closing:
        return facts
    facts.issues = guard.merge_issues(repo, str(number))
    if not isinstance(facts.issues, list):
        return facts
    facts.pr_comments = _thread("the PR's comments", repo, number, account)
    if not facts.issues:
        return facts
    issue = int(facts.issues[0])
    data = read_json(f"issue #{issue}", "api", f"repos/{repo}/issues/{issue}")
    facts.labels = {label["name"] for label in data["labels"]}
    facts.comments = _thread(f"#{issue}'s comments", repo, issue, account)
    if guard.TOOLING_EXCEPTION_LABEL in facts.labels:
        _gather_tooling(facts, number, issue)
    else:
        _gather_gated(facts, number, view.get("changedFiles"))
    return facts


def _gather_tooling(facts: Facts, number: int, issue: int) -> None:
    try:
        facts.receipt = preclose_record.latest(facts.repo, issue)
    except preclose_record.RecordUnreadable as exc:
        raise ReadFailed(f"#{issue}'s preclose record: {exc}") from exc
    entry = preclose_passes.accepting_entry(facts.receipt)
    if entry and guard.PRECLOSE_LABEL in facts.labels:
        facts.accepted, facts.refusal = guard._accepts_last(facts.repo, facts.head, str(number), entry)
        if facts.refusal == guard.FETCH_FAILED:
            raise ReadFailed("the PR's commits")


def _gather_gated(facts: Facts, number: int, changed: object) -> None:
    rows = read_rows("the PR's files", f"repos/{facts.repo}/pulls/{number}/files?per_page=100",
                     "{filename, previous_filename}")
    if len(rows) != changed:
        # GitHub lists 3,000 files at most, and a part cannot show "only documents".
        raise ReadFailed(f"the PR's files ({len(rows)} of {changed})")
    facts.paths = [path for row in rows for path in (row["filename"], row["previous_filename"]) if path]
    fields = carried(facts)
    if fields and not carried_refusals(facts, fields):
        # The PR's head stands in for the merge base: it is fetched already, so it adds no fetch.
        got = guard._cache_checkout(facts.repo, str(number), facts.head,
                                    {"head_sha": fields["from-sha"], "merge_base_sha": facts.head})
        if not isinstance(got, tuple):
            raise ReadFailed("the PR's commits")
        facts.patch_refusals = carry.check_patch_identity(fields["from-sha"], facts.head, None, got[0])


def judge(repo: str, number: int, head: str, account: str) -> tuple[str, str]:
    """`decide`, with every failure to read turned into `failure`, so one PR
    never stops the others."""
    try:
        return decide(gather(repo, number, head, account), datetime.now(timezone.utc))
    except ReadFailed as exc:
        return "failure", f"could not read {exc}"
    except (Exception, SystemExit) as exc:  # a fault never reads as a record
        return "failure", f"could not be judged: {type(exc).__name__}: {exc}"


# ---------------------------------------------------------------- the status

def clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= DESCRIPTION_MAX else text[:DESCRIPTION_MAX - 1] + "…"


def combine(results: list[tuple[int, str, str]]) -> tuple[str, str]:
    """One status for the `(PR, state, description)` results on one head: the worst."""
    number, state, text = min(results, key=lambda row: (WORST.index(row[1]), row[0]))
    return state, clip(f"PR #{number}: {text}" if len(results) > 1 else text)


def current_status(repo: str, sha: str) -> tuple[str, str] | None:
    """The newest `merge-record` status on `sha`, or None. In the workflow only a
    status the workflow wrote counts, because only that one satisfies the
    required check: a copy written by hand must not stop the real one."""
    rows = read_rows("the statuses", f"repos/{repo}/commits/{sha}/statuses?per_page=100",
                     "{context, state, description, creator: .creator.login}")
    for row in rows:  # newest first
        if row["context"] == CONTEXT and (row["creator"] == gate_ci.STATUS_CREATOR
                                          or os.environ.get("GITHUB_ACTIONS") != "true"):
            return row["state"], row["description"]
    return None


def write_status(repo: str, sha: str, state: str, description: str) -> bool:
    """Write the status unless it already says this. False when the write fails."""
    try:
        if current_status(repo, sha) == (state, description):
            print(f"[merge-record] {sha[:12]}: {state}, unchanged")
            return True
    except ReadFailed:
        pass  # unknown, so write it
    try:
        read("the write", "api", "-X", "POST", f"repos/{repo}/statuses/{sha}", "-f", f"state={state}",
             "-f", f"context={CONTEXT}", "-f", f"description={description}")
    except ReadFailed as exc:
        print(f"[merge-record] {sha[:12]}: the status was not written: {exc}", file=sys.stderr)
        return False
    print(f"[merge-record] {sha[:12]}: {state} -- {description}")
    return True


def run(repo: str, number: int | None = None) -> int:
    project = manifest_scope.home_project(repo)
    if project is None:
        print(f"[merge-record] {repo} is not one of the account's own repos in projects.toml", file=sys.stderr)
        return 1
    use_plain_gh()
    try:
        branch = read("the default branch", "api", f"repos/{repo}", "--jq", ".default_branch").strip()
        pulls = read_rows("the open PRs", f"repos/{repo}/pulls?state=open&base={branch}&per_page=100",
                          "{number, sha: .head.sha}")
    except ReadFailed as exc:
        print(f"[merge-record] could not read {exc}; no status written", file=sys.stderr)
        return 1
    heads: dict[str, list[int]] = {}
    for pull in pulls:
        heads.setdefault(pull["sha"], []).append(pull["number"])
    if number is not None:
        heads = {sha: numbers for sha, numbers in heads.items() if number in numbers}
        if not heads:
            print(f"[merge-record] #{number} is not an open PR to {branch}: nothing to judge")
    written = [write_status(repo, sha, *combine([(n, *judge(repo, n, sha, project.account))
                                                 for n in numbers]))
               for sha, numbers in heads.items()]
    return 0 if all(written) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--repo", required=True, help="OWNER/REPO")
    parser.add_argument("--pr", type=int, help="judge only the head this open PR is on")
    args = parser.parse_args(argv)
    return run(args.repo, args.pr)


if __name__ == "__main__":
    sys.exit(main())
