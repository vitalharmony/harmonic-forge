#!/usr/bin/env python3
"""The operator's merge grant, on record on GitHub (harmonic-forge#2242).

`BATCH F<N>` and `/release X.Y` are files on one machine, written by a hook when
the operator types the line. A check that runs on GitHub cannot read them. So
`sync` posts each live one as a comment, and `merge_record.py` turns the required
`merge-record` status green only while `covers` accepts such a comment.

The newest record decides, never an older one: a repeated post changes nothing,
and an ended record stands until the operator types a new line. `batch` and a
release are kept apart, so neither ends the other.

- `BATCH` goes on the issue and names no head, so it covers any head of its PR.
- `/release` goes on the release PR, and covers only the head it was checked at.

`sync` reads the grant files and never writes them, and it posts for this repo's
keys only. Every lane posts as one account, so a record shows that the account
posted it, not that a person typed the line.

    python3 tools/gh/merge_grant.py sync [--key F2242]
    python3 tools/gh/merge_grant.py status

`sync` exits 1 when a record could not be posted.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

_TOOLS = Path(__file__).resolve().parents[1]
for _folder in ("settings", "onboard", "hooks", "gh"):
    sys.path.insert(0, str(_TOOLS / _folder))

import _carry_forward as carry
import batch_auth
import imc_waiver
import release_grant
from _lane3_env import FORGE_REPO as REPO
from hook_identity import slot_env
from instance import local_time

#: `None` means the folder below at call time: a test patching it never reaches the real one.
STATE_DIR: Path | None = None
STATE_RELPATH = Path(".claude") / "state" / "merge-grants"
#: The real folder, named once for the test guard.
REAL_STATE_DIR = Path.home() / STATE_RELPATH
BATCH = "batch"
ANY_HEAD = "any"
SYNC_COMMAND = "python3 tools/gh/merge_grant.py sync"
GH_SECONDS = 60
RELEASE_SECONDS = 20
#: What `covers` answers when the thread holds no record for the key.
NO_RECORD = "no grant is on record"
NOT_POSTED = "NOT POSTED"

_HEADING = re.compile(r"## Merge grant(?: ended)? — [A-Z]\d+")
_MARKER = re.compile(
    r"<!-- merge-grant key=(?P<key>[A-Z]\d+) by=(?P<by>batch|release-\d+\.\d+) granted_at=(?P<granted_at>\S+) "
    r"expires_at=(?P<expires_at>\S+) head=(?P<head>any|[0-9a-f]{40}) -->")
_ENDED_MARKER = re.compile(
    r"<!-- merge-grant-ended key=(?P<key>[A-Z]\d+) by=(?P<by>batch|release-\d+\.\d+) "
    r"granted_at=(?P<granted_at>\S+) ended_at=(?P<ended_at>\S+) -->")


# ---------------------------------------------------------------- the record

def heading(key: str) -> str:
    return f"## Merge grant — {key}"


def ended_heading(key: str) -> str:
    return f"## Merge grant ended — {key}"


def is_record(body: object) -> bool:
    """Is this comment a merge-grant record, for any key?"""
    return bool(_HEADING.fullmatch(str(body or "").replace("\r\n", "\n").split("\n", 1)[0]))


def marker(key: str, by: str, granted_at: str, expires_at: str, head: str = ANY_HEAD) -> str:
    return (f"<!-- merge-grant key={key} by={by} granted_at={granted_at} "
            f"expires_at={expires_at} head={head} -->")


def ended_marker(key: str, by: str, granted_at: str, ended_at: str) -> str:
    return f"<!-- merge-grant-ended key={key} by={by} granted_at={granted_at} ended_at={ended_at} -->"


def _typed_line(key: str, by: str) -> str:
    return f"BATCH {key}" if by == BATCH else f"/release {by.removeprefix('release-')}"


def grant_body(key: str, by: str, granted_at: str, expires_at: str, head: str = ANY_HEAD) -> str:
    allows = (f"It allows merging the PR for {key} into `main`, at any head of that PR."
              if head == ANY_HEAD else f"It allows merging this PR into `main` at head `{head}` only.")
    return "\n".join([
        heading(key), "",
        f"The operator authorized this merge by typing a `{_typed_line(key, by)}` line.",
        f"It holds until {local_time(expires_at)}.",
        f"{allows} Every other required check still applies, and it closes no issue.", "",
        marker(key, by, granted_at, expires_at, head)])


def ended_body(key: str, by: str, granted_at: str, ended_at: str) -> str:
    why = ("Nothing is left on it: each of its merges was used or revoked." if by == BATCH
           else "The operator typed `/release` for another version.")
    return "\n".join([
        ended_heading(key), "",
        f"The merge grant from the operator's `{_typed_line(key, by)}` line ended at {local_time(ended_at)}.",
        f"{why} Only a newly typed line gives a new grant.", "",
        ended_marker(key, by, granted_at, ended_at)])


def _parse(comment: dict, key: str) -> dict | None:
    """One comment as a record for `key`, or None when it is not one. A record whose
    marker does not read has no `by`, so it stands in the way of every older one."""
    lines = str(comment.get("body") or "").replace("\r\n", "\n").rstrip().split("\n")
    if lines[0] not in (heading(key), ended_heading(key)):
        return None
    ended = lines[0] == ended_heading(key)
    found = (_ENDED_MARKER if ended else _MARKER).fullmatch(lines[-1])
    fields = found.groupdict() if found and found["key"] == key else {"by": None}
    return {**fields, "ended": ended, "id": int(comment["id"]), "unedited": carry.unedited(comment)}


def _refusal(record: dict, head: str, now: datetime) -> str | None:
    """Why this record does not cover `head` at `now`, or None when it does."""
    if record["by"] is None:
        return "the newest grant record cannot be read"
    name = f"the {record['by']} grant"
    if not record["unedited"]:
        return f"{name}'s record was edited"
    if record["ended"]:
        return f"{name} ended at {local_time(record['ended_at'])}"
    expires = imc_waiver._parse_time(record["expires_at"])
    if expires is None or imc_waiver._parse_time(record["granted_at"]) is None:
        return f"{name}'s record cannot be read"
    if not now < expires:
        return f"{name} expired at {local_time(expires)}"
    if record["head"] not in (ANY_HEAD, head):
        return f"{name} is for head {record['head'][:12]}"
    return None


def _judge(comments: list[dict], key: str, head: str, now: datetime) -> tuple[dict | None, str]:
    """`(the live record, "")`, or `(None, why there is none)`."""
    records = [record for comment in comments if (record := _parse(comment, key))]
    if not records:
        return None, NO_RECORD
    reasons = []
    for by in sorted({r["by"] for r in records if r["by"]}) or [None]:
        newest = max((r for r in records if r["by"] in (by, None)), key=lambda r: r["id"])
        why = _refusal(newest, head, now)
        if why is None:
            return newest, ""
        reasons.append(why)
    return None, "; ".join(dict.fromkeys(reasons))


def covers(comments: list[dict], key: str, head: str, now: datetime) -> str | None:
    """None when a live grant for `key` covers `head`, else the reason. Reads nothing.
    The caller passes the account's own comments only: anyone can write a record."""
    record, why = _judge(comments, key, head, now)
    return None if record else why


def live_until(comments: list[dict], key: str, head: str, now: datetime) -> str | None:
    """When the grant that `covers` accepts ends, or None when it accepts none."""
    record, _why = _judge(comments, key, head, now)
    return record["expires_at"] if record else None


def release_covers(comments: list[dict], key: str, head: str, now: datetime) -> bool:
    """Does a live `/release` grant for `key` cover `head`? Reads nothing. `covers` cannot
    say which grant it accepted, and a live `batch` one hides a release's."""
    records = [record for comment in comments if (record := _parse(comment, key))]
    return any(
        _refusal(max((r for r in records if r["by"] in (by, None)), key=lambda r: r["id"]), head, now) is None
        for by in {r["by"] for r in records} - {None, BATCH})


# ---------------------------------------------------------------- what was posted

def state_dir() -> Path:
    return STATE_DIR if STATE_DIR is not None else Path.home() / STATE_RELPATH


def posted_path() -> Path:
    return state_dir() / "posted.json"


def _refuses_real_store() -> bool:
    """A test process never syncs the operator's real grants (`ui_grant`'s guard)."""
    if "unittest" not in sys.modules and os.environ.get("HARMONIC_FORGE_TESTING") != "1":
        return False
    try:
        return state_dir().resolve() == REAL_STATE_DIR.resolve()
    except OSError:
        return True


@contextlib.contextmanager
def _locked():
    """One `sync` at a time, its posts included, so two never post the same record."""
    path = posted_path().with_name("posted.json.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _posted() -> dict[str, dict[str, str]]:
    """`{key: {by: the last marker posted}}`."""
    return {key: rows for key, rows in (imc_waiver.read_json(posted_path()) or {}).items()
            if isinstance(rows, dict)}


def _gh(args, **kw) -> subprocess.CompletedProcess:
    """`gh` as this repo's own account, whoever calls: a record by another account counts for nothing."""
    return subprocess.run(args, timeout=GH_SECONDS, env=slot_env(REPO), **kw)


def _post(posted: dict, key: str, by: str, body: str, said: str, runner) -> str:
    """Post one record, then remember its marker. A crash between the two costs one
    repeated comment. Returns the line to print, and never raises for a failed post."""
    try:
        url = imc_waiver.post_and_confirm(REPO, int(key[1:]), body, runner)
        posted.setdefault(key, {})[by] = body.rsplit("\n", 1)[1]
        imc_waiver.write_json_atomic(posted_path(), posted)
    except (Exception, SystemExit) as exc:  # one key never stops the next
        return f"merge-grant: {key} {by}: {NOT_POSTED}: {type(exc).__name__}: {exc}"
    return f"merge-grant: {key} {by}: {said} -- {url}"


# ---------------------------------------------------------------- the live grants

def _live_entries(state_path: Path | None, now: datetime) -> list[tuple[str, dict]]:
    """This repo's BATCH entries that have not expired, used up or not."""
    found = []
    for raw, entry in sorted(batch_auth._load(state_path).items()):
        target = imc_waiver.key_target(str(raw))
        if target and target[0] == REPO and isinstance(entry, dict) and batch_auth._entry_live(entry, now):
            found.append((str(raw).upper(), entry))
    return found


def _batch_marker(key: str, entry: dict) -> str | None:
    """The record a live entry should have, or None when it has no merge left to give."""
    if all(target.get("consumed") for target in batch_auth.merge_targets(entry)):
        return None
    return marker(key, BATCH, entry["authorized_at"], entry["expires_at"])


def _live_release(state_path: Path | None) -> dict | None:
    """The `/release` approval, while it is in date."""
    found = release_grant._record(state_path)
    return found[0] if found and found[1] else None


def _sync_batch(posted: dict, key: str, entry: dict, runner) -> str | None:
    last = str(posted.get(key, {}).get(BATCH) or "")
    want = _batch_marker(key, entry)
    if want is None:
        if _ENDED_MARKER.fullmatch(last):
            return None
        ended = batch_auth._now()
        return _post(posted, key, BATCH, ended_body(key, BATCH, entry["authorized_at"], ended.isoformat()),
                     "ended", runner)
    if last == want:
        return None
    return _post(posted, key, BATCH, grant_body(key, BATCH, entry["authorized_at"], entry["expires_at"]),
                 f"recorded until {local_time(entry['expires_at'])}", runner)


def _sync_release(posted: dict, record: dict, only: str | None, state_path: Path | None, runner) -> list[str]:
    by, now, lines = f"release-{record['version']}", batch_auth._now(), []
    for key, rows in list(posted.items()):
        for other, last in list(rows.items()):
            found = _MARKER.fullmatch(str(last))
            if other in (BATCH, by) or only not in (None, key) or not found:
                continue
            expires = imc_waiver._parse_time(found["expires_at"])
            if expires and now < expires:
                lines.append(_post(posted, key, other, ended_body(key, other, found["granted_at"], now.isoformat()),
                                   "ended", runner))
    deadline = time.monotonic() + RELEASE_SECONDS
    pulls = release_grant.own_pulls(batch_auth._ci_runner(REPO, deadline), record["version"])
    if pulls is None:
        return [*lines, f"merge-grant: {by}: {NOT_POSTED}: the release PR could not be read"]
    for pull in pulls:
        key = batch_auth.issue_key(REPO, pull["number"])
        if pull.get("state") != "OPEN" or only not in (None, key):
            continue
        judged = release_grant.match(REPO, pull["number"], deadline, state_path)
        if judged.state == release_grant.UNCHECKED:
            lines.append(f"merge-grant: {key} {by}: {NOT_POSTED}: {judged.detail}")
        if judged.state != release_grant.COVERED:
            continue
        fields = (key, by, record["authorized_at"], record["expires_at"], judged.sha)
        if posted.get(key, {}).get(by) != marker(*fields):
            lines.append(_post(posted, key, by, grant_body(*fields),
                               f"recorded for head {judged.sha[:12]} until {local_time(record['expires_at'])}", runner))
    return lines


def sync(only: str | None = None, *, state_path: Path | None = None, runner=None) -> list[str]:
    """Make GitHub say what the local grant files say, for every key or for `only`.
    Returns one line for each record posted or not posted, and none when nothing changed."""
    lane = os.environ.get("LANE", "")
    if lane in ("2", "3"):
        raise SystemExit(f"merge-grant: refused, LANE is {lane}: Lane 1 posts merge grants.")
    if _refuses_real_store():
        return []
    only, runner, lines = only.strip().upper() if only else None, runner or _gh, []

    def attempt(what: str, step) -> None:
        try:
            said = step()
        except Exception as exc:  # one unreadable grant never stops the next
            said = f"merge-grant: {what}: {NOT_POSTED}: {type(exc).__name__}: {exc}"
        lines.extend([said] if isinstance(said, str) else said or [])

    with _locked():
        posted = _posted()
        for key, entry in _live_entries(state_path, batch_auth._now()):
            if only in (None, key):
                attempt(f"{key} {BATCH}", lambda key=key, entry=entry: _sync_batch(posted, key, entry, runner))
        record = _live_release(state_path)
        if record:
            attempt("release", lambda: _sync_release(posted, record, only, state_path, runner))
    return lines


def is_posted(key: str, pr: str | int | None = None, state_path: Path | None = None) -> bool | None:
    """Is a live grant for this issue, or for its release PR, posted as it stands now?
    None when no live grant is held. Posts nothing."""
    if _refuses_real_store():
        return None
    key, posted, answers = key.upper(), _posted(), []
    for name, entry in _live_entries(state_path, batch_auth._now()):
        if name == key and (want := _batch_marker(key, entry)):
            answers.append(posted.get(key, {}).get(BATCH) == want)
    record = _live_release(state_path) if pr else None
    if record and not any(answers):
        judged = release_grant.match(REPO, pr, time.monotonic() + RELEASE_SECONDS, state_path)
        if judged.state == release_grant.COVERED:
            pr_key, by = batch_auth.issue_key(REPO, pr), f"release-{record['version']}"
            answers.append(posted.get(pr_key, {}).get(by) == marker(
                pr_key, by, record["authorized_at"], record["expires_at"], judged.sha))
    return any(answers) if answers else None


def status(state_path: Path | None = None) -> list[str]:
    """Each live grant and whether it is posted. Reads local files only."""
    posted, lines = _posted(), []
    for key, entry in _live_entries(state_path, batch_auth._now()):
        want = _batch_marker(key, entry)
        if want:
            said = "posted" if posted.get(key, {}).get(BATCH) == want else "not posted"
            lines.append(f"merge-grant: {key} {BATCH}: live until {local_time(entry['expires_at'])}, {said}")
    record = _live_release(state_path)
    if record:
        by = f"release-{record['version']}"
        heads = [f"posted on {key} for head {found['head'][:12]}" for key, rows in posted.items()
                 if (found := _MARKER.fullmatch(str(rows.get(by)))) and found["expires_at"] == record["expires_at"]]
        lines.append(f"merge-grant: {by}: live until {local_time(record['expires_at'])}, "
                     f"{'; '.join(heads) or 'not posted'}")
    return lines or ["merge-grant: no live merge grant"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("sync", help="post each live grant that is not on record yet").add_argument(
        "--key", help="only this key, such as F2242")
    commands.add_parser("status", help="each live grant, and whether it is posted")
    args = parser.parse_args(argv)
    lines = sync(args.key) if args.command == "sync" else status()
    for line in lines:
        print(line)
    return 1 if any(NOT_POSTED in line for line in lines) else 0


if __name__ == "__main__":
    sys.exit(main())
