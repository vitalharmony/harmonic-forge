#!/usr/bin/env python3
"""`/release X.Y`, typed by a person, approves that release's own merge (harmonic-forge#2150).

One record, for one merge: the PR from forge's own branch `release/X.Y.0` into `main`,
and only while it changes nothing but the release documents. `expand_lane_shorthand`
writes it and `batch_auth.decide` reads it. Nothing marks it used: once a PR from that
branch has merged, GitHub says so on every read, so a missed write cannot leave it live.

It is not a BATCH lease and lives in its own file: auto-AE, the Stop hold and the belt
view all read `batch-authorized.json` as BATCH leases. It grants no close. Everything
else a BATCH merge must pass (green CI on the merged SHA, the one bound command form)
still applies in `decide()`.

Every doubt is a prompt: a read that fails, a deadline that runs out or a record that
does not parse never covers a merge.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

HOOKS = Path(__file__).resolve().parent
sys.path[:0] = [str(HOOKS), str(HOOKS.parent / "gh")]
import batch_auth
import batch_provenance
#: The one repo whose release this approves.
from _lane3_env import FORGE_REPO as REPO

FILE_NAME = "release-merge-grant.json"
TTL_HOURS = 12
#: `release_profile.VERSION`, held here because a hook does not import from `skills/`.
VERSION = re.compile(r"(?:0\.[1-9]|[1-9]\d*\.\d)")
LINE = re.compile("/release (" + VERSION.pattern + ")", re.ASCII)
#: The public infographic page. `merge_record` frees it only under this approval.
PAGE = "infographic/machine.html"
#: Fixed here and not read from the release profile, which a PR could edit.
DOCS = ("README.md", "docs/ROADMAP.md", "docs/ide.md", PAGE)
#: Every merge-report row that covers nothing carries this; the release skill looks for it.
NOT_COVERED_PHRASE = "nothing covers this merge"

NONE, LAPSED, COVERED, NOT_COVERED, UNCHECKED = "none", "lapsed", "covered", "not covered", "unchecked"


@dataclass(frozen=True)
class Outcome:
    state: str
    detail: str = ""
    version: str = ""
    sha: str = ""


def record_path(state_path: Path | None = None) -> Path:
    """Beside the BATCH state file, resolved at call time, so a caller with its own
    `state_path` never reads the operator's real record."""
    return (batch_auth.STATE_PATH if state_path is None else state_path).with_name(FILE_NAME)


def allowed_files(version: str) -> frozenset[str]:
    return frozenset({f"release-notes/v{version}.0.md", *DOCS})


def authorize(prompt: str, cwd: str | None, session_id: str | None,
              state_path: Path | None = None) -> str:
    """Record the approval a typed `/release X.Y` line gives, and return the one line
    that says what happened. Empty for any other prompt."""
    # Only the space that the scheduling guard skips too: a line it cannot see is not read here.
    typed = prompt.strip(" \t\r\n")
    if not re.match(r"/release(?:\s|$)", typed):
        return ""
    repo = batch_auth.cwd_repo(cwd)
    if repo is None:
        return "RELEASE: no merge approval recorded: this folder's repo could not be read."
    if repo.lower() != REPO:
        return "RELEASE: no release approval in this repo; the merge uses the `BATCH` line."
    match = LINE.fullmatch(typed)
    if match is None:
        return ("RELEASE: no merge approval recorded: it takes `/release X.Y` alone in the "
                "message, such as `/release 0.5`.")
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT") is None:
        return "RELEASE: no merge approval recorded: nothing shows that a person can type in this session."
    refusal = batch_provenance.refusal_reason(prompt, 0)
    if refusal is not None:
        return f"RELEASE: no merge approval recorded: {refusal}."
    version, now = match.group(1), batch_auth._now()
    expires = now + timedelta(hours=TTL_HOURS)
    path = record_path(state_path)
    with batch_auth._locked_state(path):
        batch_auth._save({"version": version, "authorized_at": now.isoformat(),
                          "expires_at": expires.isoformat(), "session_id": session_id}, path)
    return (f"RELEASE: recorded the merge approval for release/{version}.0, for one merge, until "
            f"{batch_auth._local_time(expires.isoformat())}. It covers that PR only while it changes "
            "nothing but the release documents, and it replaces any earlier release approval; typing "
            "the line again renews it (harmonic-forge#2150).")


def _record(state_path: Path | None) -> tuple[dict, bool] | None:
    """The record and whether it is still in date, or None."""
    record = batch_auth._load(record_path(state_path))
    if not isinstance(record, dict):
        return None
    version = record.get("version")
    if not isinstance(version, str) or not re.fullmatch(VERSION.pattern, version, re.ASCII):
        return None
    try:
        return record, batch_auth._now() < datetime.fromisoformat(record["expires_at"])
    except (KeyError, TypeError, ValueError):
        return None


def _read(run, *arguments: str):
    code, out = run(["gh", *arguments])
    if code != 0:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def own_pulls(run, version: str) -> list[dict] | None:
    """Every PR, open or not, from forge's own branch for this release into `main`.
    None when they could not be read."""
    branch = f"release/{version}.0"
    pulls = _read(run, "pr", "list", "--repo", REPO, "--head", branch, "--state", "all", "--limit", "1000",
                  "--json", "number,state,headRefName,headRefOid,baseRefName,isCrossRepository,mergedAt")
    if not isinstance(pulls, list):
        return None
    # `--head` matches the name only, so a fork's branch is listed too.
    return [pull for pull in pulls if pull["isCrossRepository"] is False
            and pull["headRefName"] == branch and pull["baseRefName"] == "main"]


def _judge(run, number, version: str) -> Outcome:
    """Is this PR the release's own, unmerged and only documents? The answer carries the
    PR's `sha` once it is known to be the release's own."""
    branch = f"release/{version}.0"
    own = own_pulls(run, version)
    if own is None:
        return Outcome(UNCHECKED, f"the PRs from {branch} could not be read", version)
    merged = [pull["number"] for pull in own if pull["mergedAt"]]
    if merged:
        return Outcome(NOT_COVERED, f"{branch} already merged, in PR #{merged[0]}", version)
    sha = next((pull["headRefOid"] for pull in own if str(pull["number"]) == str(number)), None)
    if sha is None:
        return Outcome(NOT_COVERED, f"it does not merge {REPO}'s own {branch} into main", version)
    # From the merge base, so commits on `main` are not counted. A list cut at GitHub's
    # 300 files still holds more names than the allowed ones.
    files = _read(run, "api", f"repos/{REPO}/compare/main...{sha}", "--jq",
                  "[.files[] | [.filename, .status]]")
    if not isinstance(files, list):
        return Outcome(UNCHECKED, "its file list could not be read", version, sha)
    if not files:
        return Outcome(NOT_COVERED, "it changes no file", version, sha)
    allowed = allowed_files(version)
    for name, status in files:
        if name not in allowed:
            return Outcome(NOT_COVERED, f"it changes {name}, which is not a release document", version, sha)
        if status not in ("added", "modified"):
            return Outcome(NOT_COVERED, f"{name} is {status}, not added or modified", version, sha)
    return Outcome(COVERED, "", version, sha)


def match(repo: str | None, number, deadline: float, state_path: Path | None = None,
          even_lapsed: bool = False) -> Outcome:
    """Does the recorded approval cover this PR as it is now? No GitHub read unless a
    live record exists and the PR is in the one repo it can cover."""
    if (repo or "").lower() != REPO or not number:
        return Outcome(NONE)
    found = _record(state_path)
    if found is None:
        return Outcome(NONE)
    record, in_date = found
    version = record["version"]
    lapsed = Outcome(LAPSED, f"it lapsed at {batch_auth._local_time(record['expires_at'])}", version)
    if not in_date and not even_lapsed:
        return lapsed
    judged = _judge(batch_auth._ci_runner(REPO, deadline), number, version)
    if in_date or judged.state == UNCHECKED:
        return judged
    if judged.state == COVERED:
        return lapsed
    return judged if judged.sha else Outcome(NONE)


def report_row(repo: str, number, seconds: float, state_path: Path | None = None) -> Outcome:
    """`match` for the merge report. A lapsed approval is still judged, so the report offers
    a renewal only where one would cover the PR, and says nothing on any other PR."""
    return match(repo, number, time.monotonic() + seconds, state_path, even_lapsed=True)
