#!/usr/bin/env python3
"""A lane's task list holds one entry per issue until it closes (harmonic-forge#1126).

This docstring is R-0413's authority: the rule's text in `3-lane-protocol.md`
is a pointer here, and the hooks below quote this shape in every refusal.

## The entry

One entry per held issue, keyed by the issue token at the start of the subject:

    <KEY> — <last action> · waiting on <who> <step>, with metadata.owner set (harmonic-forge#1477)

`metadata.owner` is the entry's owner as a field (harmonic-forge#1477): one of
`lane1`, `lane2`, `lane3`, `operator`, `ci`, `bg` (a `bg` entry also carries
`metadata.bg_ref`, the background job). In a lane session PreToolUse denies a
TaskCreate or TaskUpdate whose resulting open issue entry lacks it; a
TaskUpdate that sends no metadata keeps the stored metadata. The lane tick
(`tools/lane/tick_scan.py`) reads the owner, never the subject's prose.

- `H2463 — L2D posted (a1b2c3d) · waiting on Lane 1 review`
- `F1112 — merged 5a1b2c3, deployed · waiting on YOU: close`
- `F1112 — closed`

`<who>` is a lane, `YOU:` (the operator), CI, or `nothing` when the next step
is this lane's own.

## The rules

1. An issue's entry leaves the list only when the issue closes. While the
   issue is open, its last entry cannot be completed or deleted
   (`pretooluse_decide`). After `gh issue close`, the entry is first updated
   to `<KEY> — closed` (with the merge SHA when there is one), so the operator
   sees the close, and only then completed. Two exceptions. A future issue's
   last entry (rule 8) can be completed or deleted at any time. And the
   operator's `PARK <KEY>` line (`rules/lane-shorthand.md`) lets this session
   remove a current issue's last entry once, within an hour, when no update is
   owed for it.
2. Every lane post, merge, PR or close on an issue owes its entry an update
   naming that action (`tasklist_owed.py` records it; `stop_decide` refuses to
   end the turn while the marker remains). One marker per key, the latest
   wins. Another lane's post is recorded too, by the belt's comment watch
   (`tasklist_owed.record_if_stale`, harmonic-forge#1221), when this session
   holds an open entry for the issue last written before that post. Reforge epoch 4: only a successful TaskCreate or TaskUpdate that
   gives an entry carrying the key its subject clears the marker
   (`posttooluse_decide`). For this rule, Stop compares nothing. On a lane's own
   loop tick, `reconcile_tasklist.py` (harmonic-forge#2141) also records an issue
   that closed, another lane's post, and a completed entry never deleted. That
   last marker names a task, not a key: Stop clears it once the entry has left
   the list or is open again.
3. An entry names a concrete step (read, review, push/PR, post), never only
   the issue.
4. With no active step, nothing is `in_progress`; while working, at most one
   entry is `in_progress`. Stop refuses to end the turn while any entry is
   `in_progress` (harmonic-forge#1445): finish the step, or, if it now waits on
   something outside this turn (another lane, `YOU:`, CI, a running background
   job), set it `pending` with that `waiting on` named. Stop also refuses
   while any open entry is this lane's own ready work, as
   `tools/lane/tick_scan.py`'s `classify` reads it (`owed`, the tick's
   `owed-own-queue`; R-0436, harmonic-forge#1715): start it, or give an entry
   that waits on something outside this turn the owner that acts on it and a
   `waiting on` in its subject.
5. The belt watch is never listed.
6. Only operator-owned items carry a `YOU:` prefix.
7. The list is updated inside the action that changes it.
8. A task entry is never created for a future issue (R-0404,
   harmonic-forge#2301): an open issue in `Later`, or in a milestone that is not
   one of its repo's `active_milestones` in `projects.toml`. TaskCreate, or a
   TaskUpdate that newly names the key, is refused, and that key's owed marker is
   cleared. Stop clears the marker of a future issue that has no open entry, so
   a post on one never asks for an entry. A repo that lists no
   `active_milestones` has only `Later`. The issue gets its entry once its
   release is current.

Rules 3 and 5-7, and rule 4's "at most one", are not enforced by these
hooks; they live here so the rule has one home.

## Scope and failure direction

Claude Code lane sessions only: a session with no `LANE` is not subject to
either hook. Codex lanes keep R-0376's record. In PreToolUse an unreadable
task file, a failed GitHub read, or a sibling lock or pending-removal record
that cannot be used denies, with the reason (reforge epoch 3). The one
exception is `future_milestone` (rule 8). When it cannot tell, the issue is
treated as current: creating an entry is allowed, removing one goes through rule
1, and at Stop the marker stays and blocks. A TaskUpdate
that rewrites a subject to the same text still clears its marker: PostToolUse
sees only the call, not the subject it replaced (epoch 4 residual). A key whose
repo `projects.toml` puts on another account (`repos.cross_account`) is never read
under the ambient credentials: an open entry for it is denied, naming the account
(`rules/lane-shorthand.md`: an empty result is never absence), and a
`<KEY> — closed` entry may be completed on the lane's own word, because its state
cannot be read here. When `projects.toml` cannot be read, any capital letter and
digits count as a key: an open entry for one needs its owner, as every key's does,
and an update that would take the last one off the list is denied, naming the file.

The deny is JSON on stdout with exit 0, because HRSE2 wraps every forge hook
in `|| true` (AC0, probed on Claude Code 2.1.305).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import operator_queue
import repos
import tasklist_owed as owed
from turn_question import asks_a_question, last_assistant_text
import refusal_record

SHAPE = ("<KEY> — <last action> · waiting on <who> <step>, with metadata.owner set "
         "(harmonic-forge#1477)")
#: harmonic-forge#1477: the structured owner every open issue entry carries in a
#: lane session; the tick reads it, never the subject's prose.
OWNERS = owed.OWNERS
OWNER_RULE = ("metadata.owner must be one of " + ", ".join(OWNERS)
              + " (and owner bg needs a non-empty string metadata.bg_ref naming the job)")
# Well under the hooks' 10 s timeout (preclose pass 2, F): a read Claude Code
# kills prints nothing, which would let the update through; a timeout here
# raises and the caller denies.
GH_TIMEOUT = 4
# harmonic-forge#2301: the timeout of each of `future_milestone`'s two reads. A
# rename or a removal can make both and then `issue_closed`'s, so twice this plus
# GH_TIMEOUT is at most 8 s: 2 s of the hooks' 10 s limit are left to the process.
MILESTONE_TIMEOUT = 2
#: harmonic-forge#2301: all of one Stop's milestone reads end within this many seconds.
STOP_READS_SECONDS = 6
#: harmonic-forge#2000 (R-0404): the intake milestone, never current in any repo.
LATER_MILESTONE = "Later"


def _closed_subject(key: str, subject: str) -> bool:
    return re.match(rf"^{re.escape(key)} — closed\b", subject or "") is not None


def _repo_for(prefix: str) -> str | None:
    import batch_auth
    for repo, value in batch_auth.REPO_PREFIXES.items():
        if value.upper() == prefix:
            return repo
    return None


def issue_closed(key: str) -> bool:
    """True when `key`'s issue is closed. Raises RuntimeError when that
    cannot be established; the caller denies. Read live every time, never
    cached (reforge epoch 1 sticky-wicket): a stored closed state is exactly
    the stale evidence a reopen invalidates."""
    return read_issue(key, GH_TIMEOUT)[0]


def read_issue(key: str, timeout: float) -> tuple[bool, str]:
    """`(closed, updated_at)` from one live read, `updated_at` "" when the read
    did not return it. Raises RuntimeError when the state cannot be established."""
    prefix, number = key[0], key[1:]
    if repos.cross_account(prefix):
        account = repos.prefix_table()[prefix][1]
        raise RuntimeError(f"{key} is on the {account} account; its state is "
                           "not read under the ambient credentials")
    repo = _repo_for(prefix)
    if not repo:
        raise RuntimeError(f"no repo maps to prefix {prefix}")
    try:
        done = subprocess.run(["gh", "api", f"repos/{repo}/issues/{number}", "--jq",
                               '.state + "\\t" + .updated_at'],
                              capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"reading {repo}#{number}: {exc}") from exc
    state, _, updated_at = done.stdout.strip().partition("\t")
    if done.returncode or state not in ("open", "closed"):
        raise RuntimeError(f"reading {repo}#{number}: exit {done.returncode} "
                           f"{(done.stderr or state).strip()[:200]}")
    return state == "closed", updated_at


def _gh_read(path: str, jq: str, deadline: float | None) -> str:
    """One `gh api` read's stdout, within MILESTONE_TIMEOUT and `deadline`
    (`time.monotonic`). Raises RuntimeError on any failure."""
    timeout = float(MILESTONE_TIMEOUT)
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise RuntimeError(f"reading {path}: no time left in this hook call")
    try:
        done = subprocess.run(["gh", "api", path, "--jq", jq], capture_output=True,
                              text=True, errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"reading {path}: {exc}") from exc
    if done.returncode:
        raise RuntimeError(f"reading {path}: exit {done.returncode} {done.stderr.strip()[:200]}")
    return done.stdout


def _active_entries(repo: str) -> tuple[str, ...]:
    """`repo`'s `active_milestones` in `projects.toml`, () when it lists none."""
    try:
        import manifest  # (`repos` puts tools/onboard on the path)
        return next((p.active_milestones for p in manifest.load()
                     if p.repo and p.repo.lower() == repo.lower()), ())
    except Exception as exc:  # not every error of the loader's names the file
        raise RuntimeError(f"cannot read projects.toml: {exc}") from exc


def _open_milestones(repo: str, deadline: float | None) -> list[str]:
    """The titles of `repo`'s open milestones, from one read."""
    out = _gh_read(f"repos/{repo}/milestones?state=open&per_page=100", "[.[].title]", deadline)
    try:
        titles = json.loads(out)
    except ValueError as exc:
        raise RuntimeError(f"reading {repo}'s milestones: {exc}") from exc
    if not isinstance(titles, list) or not all(isinstance(t, str) for t in titles):
        raise RuntimeError(f"reading {repo}'s milestones: not a list of titles")
    return titles


def future_milestone(key: str, deadline: float | None = None,
                     milestones: dict[str, list[str] | RuntimeError] | None = None,
                     ) -> tuple[str, str | None] | None:
    """harmonic-forge#2301: `(milestone, current release)` when `key`'s issue is a
    future issue (rule 8), None when it is not. The current release is None when it
    was not read (`Later`) or none is open. Raises RuntimeError when it cannot be
    established; each caller then does what it does for a current issue.
    `milestones` holds each repo's answer, a failed read included, so one Stop
    reads each repo once."""
    prefix, number = key[0], key[1:]
    if repos.cross_account(prefix):
        raise RuntimeError(f"{key} is on another account; its milestone is "
                           "not read under the ambient credentials")
    repo = _repo_for(prefix)
    if not repo:
        raise RuntimeError(f"no repo maps to prefix {prefix}")
    line = _gh_read(f"repos/{repo}/issues/{number}",
                    '.state + "\\t" + (.milestone.title // "")', deadline).rstrip("\n")
    state, sep, title = line.partition("\t")
    if not sep or state not in ("open", "closed"):
        raise RuntimeError(f"reading {repo}#{number}: {line.strip()[:200]}")
    if state == "closed" or not title:
        return None
    if title == LATER_MILESTONE:
        return title, None
    entries = _active_entries(repo)
    if not entries:
        return None
    known = {} if milestones is None else milestones
    if repo not in known:
        try:
            known[repo] = _open_milestones(repo, deadline)
        except RuntimeError as exc:
            known[repo] = exc
    titles = known[repo]
    if isinstance(titles, RuntimeError):
        raise titles
    gh_dir = str(Path(__file__).resolve().parents[1] / "gh")
    if gh_dir not in sys.path:
        sys.path.insert(0, gh_dir)
    import release_milestone  # (only a milestoned issue needs it)
    active = release_milestone.active_titles(entries, titles)
    if active is None:
        raise RuntimeError(f"{repo} has no open release, so which one is current is not known")
    return None if title in active else (title, release_milestone.current_release(titles))


def _future_decide(session: str, key: str | None) -> tuple[str, str]:
    """harmonic-forge#2301 (R-0404): refuse an entry that names a future issue. A
    failed read allows (the hold covers the current case). The refusal clears that
    key's owed marker, or Stop would ask for the entry this refusal forbids, but
    only when the session holds no open entry for the key: an existing entry still
    owes its update (harmonic-forge#2000 pass 1, survivor 1). An unreadable task
    file keeps the marker."""
    if not key:
        return "allow", ""
    try:
        future = future_milestone(key)
    except RuntimeError as exc:
        _note(f"{key}'s milestone could not be read ({exc}); allowing (fail open)")
        return "allow", ""
    if future is None:
        return "allow", ""
    try:
        if not owed.open_entries(owed.read_entries(session), key):
            owed.clear(session, key)
    except OSError:
        pass
    milestone, current = future
    return "deny", (f"{key} is an open issue in {milestone}"
                    + (f", and the current release is {current}" if current else "")
                    + ": an issue outside the current release never appears as a next action or "
                    "as \"waiting on\" (R-0404), so it gets no task-list entry. Report its "
                    "filing link in chat instead (tools/hooks/tasklist_hold.py).")


def _note(text: str) -> None:
    print(f"tasklist_hold: {text}", file=sys.stderr)


def pretooluse_decide(payload: dict) -> tuple[str, str]:
    """AC1/AC3: `("allow", "")` or `("deny", reason)`.

    Reforged after preclose pass 2 (sticky-wicket, issuecomment-6333367330):
    a rule over the task list, not over the one call that completes. It runs
    on every TaskUpdate and compares the list before and after this update.
    When the update takes away the last open entry carrying the key its target
    had BEFORE the update (by completing, deleting, or renaming it away), it
    is allowed only when that issue is closed and the STORED entry already
    reads `<KEY> — closed`, so the close was shown first. Renaming within the
    same key, or any update that leaves another open entry for the key, is
    always allowed. A future issue's last entry may be completed or deleted
    (rule 8, harmonic-forge#2301)."""
    if not os.environ.get("LANE"):
        return "allow", ""
    tool_input = payload.get("tool_input") or {}
    session = payload.get("session_id") or ""
    task_id = str(tool_input.get("taskId") or "")
    # harmonic-forge#1477: the owner check runs before the taskId guard, so a
    # TaskCreate (which has no taskId) is checked too.
    store, why = owed.task_store(session)
    if store is None and owed.SHARED_LIST_ENV in why:
        # Accepted limit (harmonic-forge#1477): a shared or team list is not enforced.
        _note(f"{why}; not enforced")
        return "allow", ""
    if payload.get("tool_name") == "TaskCreate":
        verdict = _owner_decide(dict(tool_input))
        if verdict[0] == "deny":
            return verdict
        if (tool_input.get("status") or "pending") in owed.OPEN_STATUSES:
            return _future_decide(session, owed.entry_key(dict(tool_input)))
        return "allow", ""
    if store is None or not task_id:
        return "allow", ""
    try:
        entries = owed.read_entries(session)
    except OSError as exc:
        return "deny", (f"a task file could not be read ({exc}), so this update cannot be "
                        "checked; retry it (epoch 3: an unreadable task file denies).")
    target = next((e for e in entries if str(e.get("id")) == task_id), None)
    if target is not None:
        verdict = _owner_decide(_applied(target, tool_input))
        if verdict[0] == "deny":
            return verdict
    if target is None:
        _note(f"task {task_id} not readable, allowing")
        return "allow", ""
    # harmonic-forge#2000: here, before the early returns below, so a reopened
    # completed entry and a keyless entry renamed to a key are both read. An open
    # entry that keeps its key is never re-read.
    new_entry = _applied(target, tool_input)
    new_key = owed.entry_key(new_entry)
    if (new_entry.get("status") in owed.OPEN_STATUSES and new_key is not None
            and (target.get("status") not in owed.OPEN_STATUSES
                 or owed.entry_key(target) != new_key)):
        verdict = _future_decide(session, new_key)
        if verdict[0] == "deny":
            return verdict
    if target.get("status") not in owed.OPEN_STATUSES:
        return "allow", ""
    key = owed.entry_key(target)
    if not key:
        return "allow", ""
    stored = str(target.get("subject") or "")
    applied = dict(target)
    if "status" in tool_input and tool_input["status"] is not None:
        applied["status"] = tool_input["status"]
    if tool_input.get("subject") is not None:  # an empty subject applies too
        applied["subject"] = tool_input["subject"]
    if applied.get("status") in owed.OPEN_STATUSES and owed.entry_key(applied) == key:
        return "allow", ""
    if any(str(e.get("id")) != task_id and e.get("status") in owed.OPEN_STATUSES
           and owed.entry_key(e) == key for e in entries):
        return _sibling_decide(session, task_id, key)
    # harmonic-forge#2301: before PARK, so no grant is spent. The owed marker is
    # left: this update may still fail, and Stop drops it once the entry is gone.
    if applied.get("status") in ("completed", "deleted") and _is_future(key):
        return "allow", ""
    parked = _park_decide(session, key, applied.get("status"))
    if parked is not None:
        return parked
    if repos.cross_account(key[0]) and _closed_subject(key, stored):
        return "allow", ""
    try:
        closed = issue_closed(key)
    except RuntimeError as exc:
        reason = (f"{key}'s state could not be read ({exc}), so its last task-list "
                  f"entry stays. Update it to \"{SHAPE}\" instead.")
        if repos.cross_account(key[0]):
            # harmonic-forge#1678 (reforge, operator D74): name the existing way out,
            # the closed-subject allow above, guarded so a real open issue is never
            # closed by inference. Static text only: this deny never predicts what
            # another hook (the PARK parser) will decide about a prompt not yet typed.
            reason += (f" {key}'s state cannot be read here, so rename it to \"{key} — closed\" "
                       "only when the subject was never an issue (an operator decision ID "
                       "shares the `D<N>` shape) or the operator has said "
                       f"{key} is closed, then complete it; never infer the close. Otherwise "
                       "keep the entry updated.")
        return "deny", reason
    if closed and _closed_subject(key, stored):
        return "allow", ""
    if closed:
        return "deny", (f"{key} is closed. Update this entry to \"{key} — closed\" (keeping metadata.owner; with the "
                        "merge SHA when there is one) first, so the close is shown, then "
                        "complete it.")
    return "deny", (f"{key} is still open, and this is its only entry: an issue's entry leaves "
                    f"the list only when the issue closes, and it cannot be renamed away from "
                    f"its key. Update this entry to \"{SHAPE}\" instead "
                    "(tools/hooks/tasklist_hold.py).")


def _applied(target: dict, tool_input: dict) -> dict:
    """The entry this TaskUpdate leaves: status and subject as sent, metadata
    merged over the stored metadata with a null value removing its key (the
    runtime's own merge, probed live 2026-11-20)."""
    applied = dict(target)
    if tool_input.get("status") is not None:
        applied["status"] = tool_input["status"]
    if tool_input.get("subject") is not None:
        applied["subject"] = tool_input["subject"]
    merged = dict(target.get("metadata") or {})
    for name, value in (tool_input.get("metadata") or {}).items():
        if value is None:
            merged.pop(name, None)
        else:
            merged[name] = value
    applied["metadata"] = merged
    return applied


def _owner_decide(entry: dict) -> tuple[str, str]:
    """harmonic-forge#1477: an open issue entry must name its owner as a field."""
    status = entry.get("status") or "pending"
    if status not in owed.OPEN_STATUSES or not owed.entry_key(entry):
        return "allow", ""
    if owed.valid_owner(entry.get("metadata") or {}):
        return "allow", ""
    return "deny", (f"{owed.entry_key(entry)}'s open task-list entry has no valid owner: "
                    f"{OWNER_RULE}. Send it in this call's metadata (harmonic-forge#1477; "
                    "the lane tick reads the owner, never the subject).")


def _park_decide(session: str, key: str, status) -> tuple[str, str] | None:
    """harmonic-forge#1281: the operator's `PARK <KEY>` grant lets this call
    remove `key`'s last open entry once. None falls through to the rule-1 path
    unchanged. Runs after `future_milestone`'s reads and before the state read, so
    a parked removal needs neither to succeed.

    Only a completion or deletion is a removal PARK covers; a rename away
    from the key also reaches here and is left to the existing path, grant
    untouched. While an update is owed for the key (a `tasklist_owed`
    marker), the removal is denied and the grant kept, so Stop and PARK never
    deadlock. Residual, stated and not closed: the grant is consumed here, in
    PreToolUse, so a TaskUpdate that then fails (PostToolUseFailure) has spent
    it and the entry stays; the operator types `PARK <KEY>` again."""
    if status not in ("completed", "deleted"):
        return None
    import park_grant  # (only this branch needs it)
    if not park_grant.usable(session, key):
        return None
    if any(m.get("key") == key for m in owed.markers(session)):
        return "deny", (f"{key} owes an entry update for a post first; update this entry to "
                        f"\"{SHAPE}\", then complete it (the PARK grant is kept).")
    try:
        park_grant.consume(session, key)
    except OSError as exc:
        return "deny", (f"{key}'s PARK grant could not be consumed ({exc}), so its last "
                        f"task-list entry stays. Update it to \"{SHAPE}\" instead.")
    return "allow", ""


def _sibling_decide(session: str, task_id: str, key: str) -> tuple[str, str]:
    """Epoch 3 pass 2 (survivor 1): under the session lock, re-read the list
    and count a sibling as the survivor only when its own removal is not
    pending; an allowed removal is then recorded as pending. Two parallel
    completions of a key's last two entries cannot both pass."""
    try:
        with owed.session_lock(session):
            entries = owed.read_entries(session)
            pending = owed.pending_removals(session)
            if any(str(e.get("id")) not in (task_id, *pending)
                   and e.get("status") in owed.OPEN_STATUSES
                   and owed.entry_key(e) == key for e in entries):
                owed.mark_pending(session, task_id, key)
                return "allow", ""
    except OSError as exc:
        return "deny", (f"{key}'s sibling entries could not be checked ({exc}); retry this "
                        "update.")
    return "deny", (f"{key}'s other entry is being removed by a parallel call, so this is its "
                    f"last entry and the issue is not shown closed. Update it to \"{SHAPE}\" "
                    "instead (tools/hooks/tasklist_hold.py).")


def posttooluse_decide(payload: dict) -> str | None:
    """AC2 (epoch 4): the key whose marker this successful TaskCreate or
    TaskUpdate settles, after clearing it, or None. It settles a marker only
    when the call gives an entry carrying the key its subject."""
    if not os.environ.get("LANE"):
        return None
    if payload.get("tool_name") not in ("TaskCreate", "TaskUpdate"):
        return None
    session = payload.get("session_id") or ""
    tool_input = payload.get("tool_input") or {}
    if (session and payload.get("tool_name") == "TaskUpdate"
            and owed.removal_reported(session, tool_input)):
        # Pass 2: only the removal itself reports back; a parallel non-removing
        # update to the same task must not end its pending record early.
        owed.clear_pending(session, str(tool_input.get("taskId") or ""))
    subject = tool_input.get("subject")
    if not session or not isinstance(subject, str):
        return None
    key = owed.entry_key({"subject": subject})
    if not key or tool_input.get("status") in ("completed", "deleted"):
        return None
    task_id = str(tool_input.get("taskId") or "")
    try:
        entries = owed.read_entries(session)
    except OSError:
        return None
    if payload.get("tool_name") == "TaskUpdate":
        # Pass 1: the call must leave an open entry carrying the key, never
        # settle the marker by renaming an entry that has left the list.
        target = next((e for e in entries if str(e.get("id")) == task_id), None)
        if (target is None or target.get("status") not in owed.OPEN_STATUSES
                or owed.entry_key(target) != key):
            return None
        written = float(target["_mtime"])
    else:
        # TaskCreate carries no taskId: the newest open entry for the key.
        live = owed.open_entries(entries, key)
        if not live:
            return None
        written = max(float(e["_mtime"]) for e in live)
    # Pass 2 (sticky PATCH): settle only a marker recorded at or before this
    # entry write, so a post recorded between the write and this late hook
    # keeps its own obligation.
    marker = next((m for m in owed.markers(session) if m.get("key") == key), None)
    if marker is not None and float(marker.get("ts") or 0) > written:
        return None
    owed.clear(session, key)
    return key


def stop_decide(payload: dict) -> tuple[str, str]:
    """AC2/AC3 (epoch 4): `("allow", "")` or `("block", reason)`. Compares
    nothing for a key's marker: every one left is an update still owed. A
    `completed` marker is compared with the list (harmonic-forge#2141)."""
    if not os.environ.get("LANE"):
        return "allow", ""
    session = payload.get("session_id") or ""
    if not session:
        return "allow", ""
    found = owed.markers(session)
    finished = owed.completed_markers(session)
    listed = owed.task_store(session)[0] is not None  # a shared list is never read
    try:
        entries = owed.read_entries(session)
    except OSError as exc:
        _note(f"task list unreadable at Stop ({exc}); rule 4 not checked")
        entries, finished = [], []  # an unread list never clears a completed marker
        listed = False
    active = [e for e in entries if e.get("status") == "in_progress"]
    # Pass-1 cluster PATCH (mechanism A): the owed section is the only new code on
    # this path, so its fault drops only its own section; the in_progress and
    # marker blocks are built exactly as before.
    try:
        owed_now = _owed_entries(session, entries)
    except Exception as exc:  # the other sections must still block
        _note(f"owed entries not checked at Stop ({type(exc).__name__}: {exc})")
        owed_now = []
    if not found and not finished and not active and not owed_now:
        return "allow", ""
    transcript = payload.get("transcript_path") or ""
    if asks_a_question(last_assistant_text(transcript or None, payload)):
        return "allow", ""
    # harmonic-forge#2140: the operator's waiting input runs only once this turn
    # ends. No marker is cleared, so the next Stop names the same items.
    if operator_queue.yielding(payload):
        return "allow", ""
    undeleted = _undeleted(session, finished, entries)
    if listed:  # without the list, every key looks as if it had no entry
        found = _drop_future(session, found, entries)
    if not found and not undeleted and not active and not owed_now:
        return "allow", ""
    # harmonic-forge#1445 pass 1 (sticky-wicket PATCH): one block names every
    # reason. A stop chain gets one block (stop_hook_active lets the next Stop
    # through), so a marker block that dropped the in_progress list would let
    # the stall end the turn.
    sections = []
    if found or undeleted:
        missing = [f"  - {m['key']}: after `{m.get('kind') or 'post'}`, create or rewrite its entry"
                   for m in found]
        missing += [f"  - {e.get('subject') or e.get('id')}: completed and still on the list, "
                    "delete it" for e in undeleted]
        sections.append("Task-list entries owe an update for this turn's posts:\n"
                        + "\n".join(missing)
                        + (f"\n\nEach entry reads \"{SHAPE}\" (tools/hooks/tasklist_hold.py)."
                           if found else ""))
    if active:
        names = [f"  - {e.get('subject') or e.get('id')}" for e in active]
        sections.append("These task entries are still in_progress, so a step was left mid-way "
                        "(R-0413 rule 4, harmonic-forge#1445):\n" + "\n".join(names)
                        + "\n\nFinish the step now, or, if it waits on something outside this turn "
                        "(another lane, YOU:, CI, a running background job), set it to pending with "
                        "that `waiting on` named.")
    # Mechanism B: every owed entry gets the R-0436 owner guidance (AC2). An owed
    # in_progress entry is already named above, so it is covered by one fixed line
    # here, and each subject is still named once (AC1, AC4).
    ready = [e for e in owed_now if e.get("status") != "in_progress"]
    if owed_now:
        names = [f"  - {e.get('subject') or e.get('id')}" for e in ready]
        if len(ready) < len(owed_now):
            names.append("  - each in_progress entry above that this lane owns")
        sections.append("These task entries are this lane's own ready work (R-0436; tick_scan "
                        "reports them as owed-own-queue):\n" + "\n".join(names)
                        + "\n\nStart the next one now. An entry that waits on something outside "
                        "this turn takes the owner that acts on it (`operator`, `lane2`, `lane3`, "
                        "`ci`, or `bg` with its `bg_ref`) and a `waiting on` in its subject.")
    return "block", "\n\n".join(sections)


def _is_future(key: str, deadline: float | None = None,
               milestones: dict[str, list[str] | RuntimeError] | None = None) -> bool:
    """Whether `key` is a future issue. Not known is False: the caller goes on as
    for a current issue."""
    try:
        return future_milestone(key, deadline, milestones) is not None
    except Exception as exc:  # any fault here leaves today's rule in force
        _note(f"{key}'s milestone could not be read ({exc}); treating it as current")
        return False


def _drop_future(session: str, found: list[dict], entries: list[dict]) -> list[dict]:
    """harmonic-forge#2301: the markers still owed, after clearing each one whose
    key has no open entry and whose issue is a future issue. One deadline covers
    every read; a key not reached, or not read, keeps its marker."""
    deadline = time.monotonic() + STOP_READS_SECONDS
    milestones: dict[str, list[str] | RuntimeError] = {}
    kept = []
    for marker in found:
        key = str(marker.get("key") or "")
        if key and not owed.open_entries(entries, key) and _is_future(key, deadline, milestones):
            owed.clear(session, key)
        else:
            kept.append(marker)
    return kept


def _undeleted(session: str, finished: list[dict], entries: list[dict]) -> list[dict]:
    """harmonic-forge#2141: the completed entries whose marker still stands. A
    marker is cleared once its entry has left the list, or is open again: an
    open issue's last entry cannot be deleted (rule 1)."""
    completed = {str(e.get("id")): e for e in entries if e.get("status") == "completed"}
    for marker in finished:
        if marker["task"] not in completed:
            owed.clear_completed(session, marker["task"])
    return [completed[m["task"]] for m in finished if m["task"] in completed]


def _owed_entries(session: str, entries: list[dict]) -> list[dict]:
    """harmonic-forge#1715 (R-0436): the open entries this lane owns, by
    `tick_scan.classify`, the tick's one ownership reading. A shared or team
    list is skipped, as the tick skips it, so the hook and the tick read the
    same lists."""
    store, why = owed.task_store(session)
    if store is None:
        _note(f"{why}; owed entries not checked at Stop")
        return []
    lane_dir = str(Path(__file__).resolve().parents[1] / "lane")
    if lane_dir not in sys.path:
        sys.path.insert(0, lane_dir)
    import tick_scan  # (only Stop needs it)
    lane = os.environ.get("LANE", "").strip()
    return [e for e in entries
            if e.get("status") in tick_scan.OPEN and tick_scan.classify(e, lane) == "owed"]


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    if not isinstance(payload, dict):
        return 0
    event = payload.get("hook_event_name")
    try:
        if event == "PreToolUse":
            verdict, reason = pretooluse_decide(payload)
            if verdict == "deny":
                refusal_record.emit("tasklist_hold", payload, {"hookSpecificOutput": {
                    "hookEventName": "PreToolUse", "permissionDecision": "deny",
                    "permissionDecisionReason": reason}})
        elif event == "PostToolUse":
            posttooluse_decide(payload)
        elif event == "PostToolUseFailure":
            # A failed TaskUpdate ends its pending removal and settles nothing.
            tool_input = payload.get("tool_input") or {}
            if (os.environ.get("LANE") and payload.get("tool_name") == "TaskUpdate"
                    and owed.removal_reported(payload.get("session_id") or "", tool_input)):
                owed.clear_pending(payload.get("session_id") or "",
                                   str((payload.get("tool_input") or {}).get("taskId") or ""))
        elif event == "Stop":
            if payload.get("stop_hook_active"):
                return 0
            verdict, reason = stop_decide(payload)
            if verdict == "block":
                refusal_record.emit("tasklist_hold", payload, {"decision": "block", "reason": reason})
    except Exception as exc:
        if event == "PreToolUse":
            # Pass 1: an unexpected error never lifts the hold.
            refusal_record.emit("tasklist_hold", payload, {"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny",
                "permissionDecisionReason": f"tasklist_hold could not check this update "
                                            f"({exc}); retry it."}})
            return 0
        _note(f"error, allowing: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
