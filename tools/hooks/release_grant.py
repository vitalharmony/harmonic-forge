#!/usr/bin/env python3
"""`/release X.Y`, typed by a person, approves that release's own merge (harmonic-forge#2150).

One record, for one merge: the PR from forge's own branch `release/X.Y.0` into `main`,
and only while it changes nothing but the release documents. `expand_lane_shorthand`
writes it, `batch_auth.decide` reads it and `batch_auth.consume` spends it.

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
import batch_auth  # noqa: E402
import batch_provenance  # noqa: E402
#: The one repo whose release this approves.
from _lane3_env import FORGE_REPO as REPO  # noqa: E402

FILE_NAME = "release-merge-grant.json"
TTL_HOURS = 12
#: `release_profile.VERSION`, held here because a hook does not import from `skills/`.
VERSION = re.compile(r"(?:0\.[1-9]|[1-9]\d*\.\d)")
LINE = re.compile("/release (" + VERSION.pattern + ")", re.ASCII)
#: Fixed here and not read from the release profile, which a PR could edit.
DOCS = ("README.md", "docs/ROADMAP.md", "docs/ide.md")
#: Every merge-report row that covers nothing carries this; the release skill looks for it.
NOT_COVERED_PHRASE = "nothing covers this merge"
SPEND_SECONDS = 20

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
    typed = prompt.strip()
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
                          "expires_at": expires.isoformat(), "session_id": session_id,
                          "consumed": False}, path)
    return (f"RELEASE: recorded the merge approval for release/{version}.0, for one merge, until "
            f"{batch_auth._local_time(expires.isoformat())}. It covers that PR only while it changes "
            "nothing but the release documents; typing the line again renews it (harmonic-forge#2150).")


def _record(state_path: Path | None) -> tuple[dict, bool] | None:
    """The unspent record and whether it is still in date, or None."""
    record = batch_auth._load(record_path(state_path))
    if not isinstance(record, dict) or record.get("consumed") is not False:
        return None
    version = record.get("version")
    if not isinstance(version, str) or not re.fullmatch(VERSION.pattern, version, re.ASCII):
        return None
    try:
        return record, batch_auth._now() < datetime.fromisoformat(record["expires_at"])
    except (KeyError, TypeError, ValueError):
        return None


def _read(run, endpoint: str, query: str):
    code, out = run(["gh", "api", endpoint, "--jq", query])
    if code != 0:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def _identity(run, number, version: str) -> Outcome:
    """Is this PR the release's own? COVERED here means only that it is."""
    pull = _read(run, f"repos/{REPO}/pulls/{number}",
                 "{ref:.head.ref,sha:.head.sha,head:.head.repo.full_name,"
                 "base:.base.ref,repo:.base.repo.full_name}")
    if not isinstance(pull, dict) or not re.fullmatch(r"[0-9a-f]{40}", str(pull.get("sha"))):
        return Outcome(UNCHECKED, f"PR #{number} could not be read", version)
    branch = f"release/{version}.0"
    if pull.get("repo") != REPO or pull.get("head") != REPO:
        return Outcome(NOT_COVERED, f"its branch is not in {REPO}", version)
    if pull.get("base") != "main":
        return Outcome(NOT_COVERED, "it does not merge into main", version)
    if pull.get("ref") != branch:
        return Outcome(NOT_COVERED, f"its branch is not {branch}", version)
    return Outcome(COVERED, "", version, pull["sha"])


def match(repo: str | None, number, deadline: float, state_path: Path | None = None) -> Outcome:
    """Does the recorded approval cover this PR as it is now? No GitHub read unless a
    live record exists and the PR is in the one repo it can cover."""
    if (repo or "").lower() != REPO or not number:
        return Outcome(NONE)
    found = _record(state_path)
    if found is None:
        return Outcome(NONE)
    record, in_date = found
    version = record["version"]
    if not in_date:
        return Outcome(LAPSED, f"it lapsed at {batch_auth._local_time(record['expires_at'])}", version)
    run = batch_auth._ci_runner(REPO, deadline)
    pull = _identity(run, number, version)
    if pull.state != COVERED:
        return pull
    # From the merge base, so commits on `main` are not counted. A list cut at GitHub's
    # 300 files still holds more names than the allowed ones.
    files = _read(run, f"repos/{REPO}/compare/main...{pull.sha}", "[.files[] | [.filename, .status]]")
    if not isinstance(files, list):
        return Outcome(UNCHECKED, "its file list could not be read", version)
    if not files:
        return Outcome(NOT_COVERED, "it changes no file", version)
    allowed = allowed_files(version)
    for name, status in files:
        if name not in allowed:
            return Outcome(NOT_COVERED, f"it changes {name}, which is not a release document", version)
        if status not in ("added", "modified"):
            return Outcome(NOT_COVERED, f"{name} is {status}, not added or modified", version)
    return pull


def report_row(repo: str, number, seconds: float, state_path: Path | None = None) -> Outcome:
    """`match` for the merge report. A lapsed approval is worth a row only on the
    release's own PR, so an old record adds nothing to any other PR's report."""
    deadline = time.monotonic() + seconds
    outcome = match(repo, number, deadline, state_path)
    if outcome.state != LAPSED:
        return outcome
    pull = _identity(batch_auth._ci_runner(REPO, deadline), number, outcome.version)
    return Outcome(NONE) if pull.state == NOT_COVERED else outcome


def spend(repo: str | None, number, landed, state_path: Path | None = None) -> bool:
    """Spend the record once the release's own PR has merged. The file list is not read
    again: a landed merge can leave it empty, and a PR merged by hand still ends it."""
    if (repo or "").lower() != REPO or not number:
        return False
    found = _record(state_path)
    if found is None or not found[1]:
        return False
    version = found[0]["version"]
    run = batch_auth._ci_runner(REPO, time.monotonic() + SPEND_SECONDS)
    if _identity(run, number, version).state != COVERED or landed("merge", REPO, number) is not True:
        return False
    path = record_path(state_path)
    with batch_auth._locked_state(path):
        fresh = _record(state_path)
        if fresh is None or fresh[0]["version"] != version:
            return False
        batch_auth._save({**fresh[0], "consumed": True}, path)
    return True
