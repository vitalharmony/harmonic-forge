#!/usr/bin/env python3
"""UserPromptSubmit: a lane's idle tick compares its own task list with GitHub (harmonic-forge#2141).

On the suspenders loop's prompt, and no other, this hook looks for three faults
in the calling session's list:

  1. the issue is closed and the entry is still open;
  2. the entry is completed and was never deleted;
  3. another lane posted on the issue after the entry was last written.

Each one adds a line to the turn and a `tasklist_owed` marker, which
`tasklist_hold.py`'s Stop hook holds until the entry is fixed. A clean list adds
nothing, so the tick still ends in silence.

It does nothing while operator input is waiting: the lane is about to end its
turn for it, and the next tick does the work. An open key costs one issue read,
plus one page of comments when the issue changed after the entry was written.
A key on another account (`repos.cross_account`) is never read.
All reads share one deadline, and one that fails or runs out of time is a stderr
line, never a finding. Always exits 0.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

#: Every GitHub read of one tick ends inside this, under the registration's 25 s.
DEADLINE_SECONDS = 15
PARALLEL_READS = 8


def _note(text: str) -> None:
    print(f"reconcile_tasklist: {text}", file=sys.stderr)


def _left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise RuntimeError(f"not read within {DEADLINE_SECONDS} s")
    return left


def _newest_other_lane_post(repo: str, number: str, written: float, lane: str,
                            timeout: float) -> tuple[str, str] | None:
    """`(kind, created_at)` of the newest post another lane made, from one page
    of the comments changed since `written`. Raises on any failure. An old post
    edited since is left to `record_if_stale`, which compares its post time."""
    sys.path.insert(0, str(HERE.parent / "gh"))
    from lane_comment_grammar import _classify  # noqa: PLC0415  (the belt's own classifier)
    import tasklist_owed as owed  # noqa: PLC0415

    since = datetime.fromtimestamp(int(written), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    done = subprocess.run(
        ["gh", "api", f"repos/{repo}/issues/{number}/comments?since={since}&per_page=100"],
        capture_output=True, text=True, timeout=timeout)
    if done.returncode:
        raise RuntimeError(f"comments: exit {done.returncode} {done.stderr.strip()[:200]}")
    posts = []
    for comment in json.loads(done.stdout):
        found = _classify(comment.get("body") or "")
        if found and found[0] != f"l{lane}":
            created = comment["created_at"]
            posts.append((owed._epoch(created), found[1], created))
    return max(posts)[1:] if posts else None


def _check_key(session: str, key: str, written: float, lane: str, deadline: float) -> str | None:
    """The finding for one open key, after recording its marker, or None."""
    import repos  # noqa: PLC0415
    import tasklist_hold as hold  # noqa: PLC0415
    import tasklist_owed as owed  # noqa: PLC0415

    try:
        if repos.cross_account(key[0]):
            return None
        closed, updated_at = hold.read_issue(key, _left(deadline))
        if closed:
            if not owed.record(key, "issue closed", session):
                _note(f"{key}: marker write failed")
            return (f"{key} — the issue is closed and this entry is still open: rewrite its "
                    f"subject to \"{key} — closed\", then complete it, then delete it.")
        if owed._epoch(updated_at) <= written:
            return None
        repo = hold._repo_for(key[0])
        post = _newest_other_lane_post(repo, key[1:], written, lane, _left(deadline))
        if post and owed.record_if_stale(repo, key[1:], post[0], post[1], session):
            return (f"{key} — another lane posted `{post[0]}` after this entry was last written: "
                    f"rewrite it as \"{hold.SHAPE.replace('<KEY>', key)}\".")
    except Exception as exc:  # noqa: BLE001 - AC7: a failed read is never a finding
        _note(f"{key}: {exc}")
    return None


def findings(payload: dict, now: float | None = None) -> list[str]:
    """One line per fault, each with its marker recorded."""
    lane = os.environ.get("LANE", "").strip()
    if not lane:
        return []
    import operator_queue  # noqa: PLC0415  (a session with no LANE reads nothing)
    if payload.get("prompt") != operator_queue.loop_prompt():
        return []
    import tasklist_owed as owed  # noqa: PLC0415
    from yield_to_operator import WAIT_SECONDS  # noqa: PLC0415

    session = payload.get("session_id") or ""
    if owed.task_store(session)[0] is None:
        return []
    # At WAIT_SECONDS, not any age: the loop prompt's own queue record is
    # removed only milliseconds before this hook runs.
    if operator_queue.waiting(session, payload.get("transcript_path"), now, WAIT_SECONDS):
        return []
    deadline = time.monotonic() + DEADLINE_SECONDS
    entries = owed.read_entries(session)
    found = []
    for entry in entries:
        if entry.get("status") == "completed":
            task_id = str(entry.get("id"))
            if not owed.record_completed(session, task_id):
                _note(f"task {task_id}: marker write failed")
            subject = " ".join(str(entry.get("subject") or f"task {task_id}").split())
            found.append(f"{subject} — completed and still on the list: delete it "
                         f"(TaskUpdate, taskId {task_id}, status deleted).")
    keys = {owed.entry_key(e) for e in entries if e.get("status") in owed.OPEN_STATUSES}
    # A key's last write is its newest open entry's, as `record_if_stale` reads it.
    written = {key: max(e["_mtime"] for e in owed.open_entries(entries, key))
               for key in sorted(filter(None, keys))}
    if written:
        with ThreadPoolExecutor(PARALLEL_READS) as pool:
            found += filter(None, pool.map(
                lambda item: _check_key(session, *item, lane, deadline), written.items()))
    return found


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        lines = findings(payload) if isinstance(payload, dict) else []
    except Exception as exc:  # noqa: BLE001 - AC7: never block the tick
        _note(f"error, checking nothing: {exc}")
        return 0
    if lines:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": "\n".join(f"Task list (harmonic-forge#2141): {line}"
                                           for line in lines)}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
