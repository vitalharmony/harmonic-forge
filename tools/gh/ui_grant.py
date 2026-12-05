#!/usr/bin/env python3
"""The UI grant: the operator's typed approval of a change to a project's
rendered UI, its versioned brand asset (harmonic-forge#1274).

A project opts in by checking in `frontend/ui-version.toml` (`UI_VERSION_PATH`)
on `main`: a `version`, one `digest` over the corpus its `corpus` globs name,
the `brand` globs, and the `font` package. The project's own tool (HRSE2
`scripts/ui_version.py`) computes the digest, and its default-branch
`ui-approval` workflow writes the required `ui-approval` commit status on every
PR head: `success` when the PR leaves the corpus alone or carries the
operator's recorded approval of the head's digest, `failure` otherwise. That
status is the gate (reforge, comment 6699562919); nothing here is spent.

This module owns what the operator types and its public record:

- `UI <KEY>: <reason>`, the prompt's first line in a LANE=1 session, writes a
  pending **plan** entry. `record` posts `## UI plan grant — <KEY>` on issue
  KEY. It lets a handoff declare a UI change (`l1_post.py`, AC6/AC7).
- `UI <KEY> <digest>: <reason>` writes a pending **merge** entry bound to that
  12-64 hex prefix, typed after the operator has seen `ui_version.py diff`.
  `record` posts `## UI grant — <KEY>` with the full digest on the single open
  PR, in an opted-in repo under the key's owner, that names KEY (title
  `(<slug>#N)` suffix, else its branch number in the key's own repo) and whose
  head digest starts with the prefix. Zero or several such PRs refuse, writing
  nothing and posting nothing. The comment fires the PR's `issue_comment`
  event, and the workflow recomputes the digest and turns the status green.

The head digest is read from that PR head's `ui-approval` status, written by the
workflow (creator `github-actions[bot]`) with `scope`'s rule at the head; the workflow
re-checks it, so a wrong one here only produces a record that never matches.

`expand_lane_shorthand.py` writes the pending entry with R-0117 provenance,
as it does FORCE (`force_grant.py`, whose shape this copies). Local state is
only that pending entry, one per mode, so each mode is independent; `record`
posts it, refetches it, and moves it to `recorded`. Neither mode's pending
entry blocks the other. A recorded plan entry also carries `reowe`
(harmonic-forge#1680): `pending` until the handoff re-owe has run, so a failed
re-owe exits 1 and the next `record` retries it.

Lifetimes (harmonic-forge#1453). A pending **plan** entry has no expiry. It is
recorded by `settle_plan`: from `l1_post.py`, just before a handoff on its key
posts, or from Lane 1's belt tick (`sweep`, `SWEEP_CAP` keys per tick). One
named-issue read (`read_target`) decides: an open issue opened by the home
repo's account is recorded; a PR at that number, another author's issue, a
closed, deleted or transferred issue drops the entry and posts nothing; a 404
("not filed yet") or any other failed read keeps it pending. The sweep takes the
least recently attempted entries first (`last_attempt_at`), so entries that never
settle rotate through the cap. The operator's `UI <KEY> drop` line
(`drop_pending`) removes pending entries, never a recorded one: it refuses
while a post is in flight, and a plan entry whose record is already on the
thread is moved to `recorded` instead of reported removed. A recorded plan's
handoff re-owe runs only in a session whose checkout is the grant's repo; the
sweep of that repo's Lane 1 retries one left pending elsewhere. A pending
**merge** entry keeps its `MERGE_TTL_DAYS` expiry: its digest binding already
limits it.

Stated residual (operator ruling D21, 2026-11-28): a plan line typed for a
number not yet filed binds only to repo and number, and every lane files as
the home account, so it is recorded onto whatever issue that account files at
that number, an unrelated one included. The merge-time `ui-approval` digest
check bounds what that record can approve. Operator ruling D22: either Lane 1
session's belt posts plan records on any home repo's issue (hrse from the
forge session too); the claim and the thread check in `settle_plan` keep two
sessions on one store from double-posting, and a crashed run from re-posting.

Like FORCE, this trusts the operator-typed line and the session. The grant file and the
public comment are an audit trail, not proof against a session that writes this directory.

Run:
    python3 tools/gh/ui_grant.py record --key H2615
    python3 tools/gh/ui_grant.py status --key H2615
    python3 tools/gh/ui_grant.py sweep            # Lane 1's belt tick
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import imc_waiver  # noqa: E402  (key, time and atomic-write helpers, one copy)
sys.path.insert(0, str(HERE.parent / "hooks"))
import handoff_owed  # noqa: E402  (harmonic-forge#1680: re-owes an awaiting-ui-grant handoff)

#: `None` means `~/.claude/state/ui-grant` at call time: a test patching it or `HOME` never reaches it.
UI_STATE_DIR: Path | None = None
STATE_RELPATH = Path(".claude") / "state" / "ui-grant"
#: A pending merge entry's lifetime; a plan entry has none (harmonic-forge#1453).
MERGE_TTL_DAYS = 7
#: Pending plan entries one `sweep` settles, least recently attempted first.
SWEEP_CAP = 10
#: A `posting` claim older than this belongs to a pass that died.
CLAIM_STALE_SECONDS = 600
HOOK_VERSION = "2"
MODES = ("plan", "merge")
#: Where a project declares its corpus; absent on `main` means not opted in.
UI_VERSION_PATH = "frontend/ui-version.toml"
DIGEST_PREFIX_RE = re.compile(r"^[0-9a-f]{12,64}$")
#: The status context the project's workflow writes, and who may write it.
STATUS_CONTEXT = "ui-approval"
STATUS_CREATOR = "github-actions[bot]"
_STATUS_DIGEST = re.compile(r"\bdigest ([0-9a-f]{64})\b")
#: The handoff lead line AC7 requires, in `l1_post.LEAD_LABEL`'s form.
UI_CHANGE_RE = re.compile(
    r"(?im)^[ \t]*\**[ \t]*UI change[ \t]*\**[ \t]*:[ \t]*\**[ \t]*(?P<text>\S.*)$")
#: A PR's issue: the `(<slug>#N)` title suffix (block_route_tightened_merge.TITLE_ISSUE),
#: else the branch number (block_missing_preclose_inspection.BRANCH_ISSUE).
_TITLE_ISSUE = re.compile(r"\((?P<slug>[A-Za-z0-9_.-]+)#(?P<number>\d+)\)\s*$")
_BRANCH_ISSUE = re.compile(r"^[a-z]+/(\d+)[-/]")


class RecordRefused(Exception):
    """`record` will not post this entry; the message says why."""


def state_dir() -> Path:
    return UI_STATE_DIR if UI_STATE_DIR is not None else Path.home() / STATE_RELPATH


def grant_path(key: str) -> Path:
    return state_dir() / f"{key.upper()}.json"


@contextlib.contextmanager
def grant_lock(key: str):
    """Serialize each read-modify-write of one key's grant file; never held across a post."""
    path = state_dir() / f"{key.upper()}.json.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def ui_change_line(bodies) -> str | None:
    """The newest `**UI change:**` line among comment bodies (oldest first)."""
    for body in reversed(list(bodies or [])):
        match = UI_CHANGE_RE.search(body or "")
        if match:
            return match.group("text").strip().strip("*").strip()
    return None


def _gh_lines(args: list[str], runner, caller: str | None = None) -> list[dict]:
    """A paginated `gh api ... --jq '... | tojson'` read as dicts, else RecordRefused. `caller`
    marks this one call a sanctioned gh-shim scan (harmonic-forge#964, #1356)."""
    extra = {"env": {**os.environ, "GH_SHIM_CALLER": caller}} if caller else {}
    result = runner(["gh", "api", "--paginate", *args], capture_output=True, text=True, check=False,
                    **extra)
    if result.returncode:
        raise RecordRefused(f"`gh api {args[0]}` failed: {(result.stderr or '').strip()[:200]}")
    try:
        return [json.loads(line) for line in (result.stdout or "").splitlines() if line.strip()]
    except ValueError as exc:
        raise RecordRefused(f"`gh api {args[0]}` returned unreadable output ({exc})") from exc


def issue_comments(repo: str, issue: int, runner=None) -> list[dict]:
    """Every comment on an issue or PR, all pages: `{login, body, html_url}`."""
    runner = runner or subprocess.run
    return _gh_lines([f"repos/{repo}/issues/{issue}/comments?per_page=100", "--jq",
                      ".[] | {login: .user.login, body: .body, html_url: .html_url} | tojson"], runner)


def fetch_ui_change(repo: str, issue: int, runner=None) -> str | None:
    """The issue's newest `**UI change:**` line, or None (best effort)."""
    try:
        return ui_change_line(c.get("body") for c in issue_comments(repo, issue, runner))
    except Exception:  # noqa: BLE001
        return None


# --- the public record --------------------------------------------------------

def heading(key: str, mode: str = "merge") -> str:
    return f"## UI grant — {key.upper()}" if mode == "merge" else f"## UI plan grant — {key.upper()}"


def marker(key: str, mode: str, granted_at: str, digest: str = "") -> str:
    """The record's machine line; HRSE2's `scripts/ui_approval.py` reads this shape: change both."""
    return f"<!-- ui-grant key={key.upper()} mode={mode} granted_at={granted_at} digest={digest} -->"


def find_record(comments, key: str, mode: str) -> dict | None:
    """The newest posted `mode` record for `key`: author the `account` of the key's home
    repo (harmonic-forge#1596; an org account cannot comment, so it never records), first
    line exactly the heading, the marker on its own line. None off a home repo."""
    import manifest_scope  # noqa: PLC0415 - tools/onboard, on the path imc_waiver set
    target = imc_waiver.key_target(key)
    if (project := manifest_scope.home_project(target[0]) if target else None) is None:
        return None
    want_heading, key = heading(key, mode), key.upper()
    shape = re.compile(rf"(?m)^<!-- ui-grant key={re.escape(key)} mode={mode} granted_at=\S* "
                       r"digest=[0-9a-f]* -->[ \t]*$")
    for comment in reversed(list(comments or [])):
        body = (comment.get("body") or "").replace("\r\n", "\n")
        if (not manifest_scope.same_login(comment.get("login"), project.account)
                or body.split("\n", 1)[0] != want_heading):
            continue
        if shape.search(body):
            return comment
    return None


_AUTHORIZES = {
    "plan": "a handoff that declares a UI change (`l1_post.py`, harmonic-forge#1274 AC6/AC7); "
            "it approves no merge",
    "merge": "this PR's merge while its head's UI corpus digest is exactly this one: the required "
             "`ui-approval` status passes on it. A new head digest needs a new line",
}


def comment_body(grant: dict, mode: str, ui_change: str | None, *, digest: str = "",
                 pr: str | None = None, head_sha: str | None = None) -> str:
    entry = grant[mode]
    bound = (f" at digest `{digest}` (typed `{entry['digest']}`), PR head `{head_sha}`"
             if mode == "merge" else "")
    lines = [
        heading(grant["key"], mode),
        "",
        f"**UI change:** {ui_change or '(no `**UI change:**` line on the issue yet)'}",
        "",
        f"- **Who:** the operator, through a typed prompt that passed the BATCH provenance "
        f"check (R-0117), in session `{entry.get('session_id') or 'unknown'}`.",
        f"- **When:** `{entry.get('granted_at')}`.",
        f"- **Mode:** {mode}{bound}.",
        f"- **What it approves:** {_AUTHORIZES[mode]}, for {grant['repo']}#{grant['issue']}"
        f"{f' ({pr})' if pr else ''}. BATCH, R-0351, R-0415 and `close` approve none of this.",
        f"- **Reason:** {entry['reason']}",
        "",
        marker(grant["key"], mode, str(entry.get("granted_at")), digest if mode == "merge" else ""),
    ]
    return "\n".join(lines)


# --- the grant store ----------------------------------------------------------

def read_grant(key: str) -> dict | None:
    return imc_waiver.read_json(grant_path(key))


def _expired(entry: dict, now: datetime) -> bool:
    """A merge entry's expiry; never consulted for a plan entry (harmonic-forge#1453)."""
    expiry = imc_waiver._parse_time(entry.get("expires_at"))
    return expiry is None or now >= expiry


def write_pending(key: str, repo: str, issue: int, mode: str, digest: str | None, reason: str,
                  session_id: str | None, line: str,
                  now: datetime | None = None) -> tuple[dict, dict | None]:
    """The hook's write: a pending entry of `mode`, replacing only that mode's
    earlier pending entry. Returns `(entry, replaced entry or None)`."""
    if mode not in MODES:
        raise ValueError(f"unknown UI grant mode {mode!r}")
    moment = now or imc_waiver._now()
    entry = {
        "mode": mode, "digest": digest if mode == "merge" else None, "reason": reason,
        "granted_at": imc_waiver._iso(moment),
        "expires_at": (imc_waiver._iso(moment + timedelta(days=MERGE_TTL_DAYS))
                       if mode == "merge" else None),
        "session_id": session_id or "", "line": line, "status": "pending",
        "hook_version": HOOK_VERSION,
    }
    with grant_lock(key):
        current = read_grant(key) or {}
        if current.get("repo", repo).lower() != repo.lower() or int(current.get("issue") or issue) != issue:
            current = {}
        replaced = current.get(mode)
        grant = {"key": key.upper(), "repo": repo, "issue": issue, "plan": current.get("plan"),
                 "merge": current.get("merge"), "recorded": current.get("recorded") or [],
                 mode: entry}
        imc_waiver.write_json_atomic(grant_path(key), grant)
    return entry, replaced


def _fresh_claim(entry: dict | None, moment: datetime) -> bool:
    """A plan entry some pass is posting right now (a `posting` claim younger than
    `CLAIM_STALE_SECONDS`)."""
    claimed = imc_waiver._parse_time((entry or {}).get("claimed_at"))
    return bool(entry and entry.get("status") == "posting" and claimed is not None
                and (moment - claimed).total_seconds() < CLAIM_STALE_SECONDS)


_POSTING = "a post of its plan grant is in flight; retype the drop after it settles"


def drop_pending(key: str, *, now: datetime | None = None,
                 runner=None) -> tuple[list[str], list[str]]:
    """The operator's `UI <KEY> drop` (harmonic-forge#1453): remove both modes'
    pending entries, never a recorded one. Returns `(modes removed, notes)`.

    Preclose pass 1, S1: a plan entry being posted (a fresh `posting` claim)
    refuses, and the thread is read before a plan entry is reported removed. If
    that entry's record is already there (a post whose refetch failed), the entry
    moves to `recorded` (re-owe marker `pending`, as `settle_plan` leaves it) and
    a note says so: a recorded grant is not revocable by drop. A failed thread
    read refuses. Every refusal raises `RecordRefused` with nothing removed."""
    key, moment = key.strip().upper(), now or imc_waiver._now()
    with grant_lock(key):
        current = read_grant(key)
        if current is None:
            return [], []
        plan = current.get("plan")
        if _fresh_claim(plan, moment):
            raise RecordRefused(_POSTING)
    notes, found = [], None
    if plan:
        repo, issue = str(current.get("repo")), int(current.get("issue") or 0)
        try:
            thread = issue_comments(repo, issue, runner)
        except Exception as exc:  # noqa: BLE001 - fail closed: whether it is recorded is unknown
            raise RecordRefused(f"{repo}#{issue}'s thread could not be read, so whether its plan "
                                f"grant is already recorded is unknown ({exc})") from exc
        found = _record_for(thread, key, str(plan.get("granted_at")))
    if found is not None:
        url = found.get("html_url") or "(already posted)"
        try:
            _finish(key, "plan", plan, moment, url, {"reowe": REOWE_PENDING})
        except SystemExit as exc:
            raise RecordRefused("the plan grant changed during the drop; retype the drop") from exc
        notes.append(f"{key}'s plan grant is already recorded at {url}; a recorded grant is not "
                     "revocable by drop")
    removed = []
    with grant_lock(key):
        current = read_grant(key) or {}
        entry = current.get("plan")
        if plan and found is None:
            if (entry or {}).get("granted_at") != plan.get("granted_at"):
                done = [r for r in current.get("recorded") or []
                        if r.get("mode") == "plan" and r.get("granted_at") == plan.get("granted_at")]
                if not done:
                    raise RecordRefused("the plan grant was replaced during the drop; retype the drop")
                notes.append(f"{key}'s plan grant is already recorded at "
                             f"{done[-1].get('comment_url')}; a recorded grant is not revocable by drop")
            elif _fresh_claim(entry, moment):
                raise RecordRefused(_POSTING)
            else:
                current["plan"] = None
                removed.append("plan")
        if current.get("merge"):
            current["merge"] = None
            removed.append("merge")
        if removed:
            imc_waiver.write_json_atomic(grant_path(key), current)
    return removed, notes


# --- which PR a merge record goes on (reforge step 5) ---------------------------

def opted_in_repos(owner: str, runner=subprocess.run) -> list[str]:
    """Every home repo under `owner` (harmonic-forge#1596) whose `main` carries the version
    file. A 404 is "not opted in"; any other read failure refuses."""
    from batch_auth import REPO_PREFIXES  # noqa: PLC0415
    out = []
    for repo in sorted(r for r in REPO_PREFIXES if r.split("/")[0].lower() == owner.lower()
                       and imc_waiver.is_home_repo(r)):
        result = runner(["gh", "api", f"repos/{repo}/contents/{UI_VERSION_PATH}?ref=main",
                         "--jq", ".sha"], capture_output=True, text=True, check=False)
        if result.returncode == 0:
            out.append(repo)
            continue
        detail = f"{result.stderr} {result.stdout}"
        if "HTTP 404" not in detail and "Not Found" not in detail:
            raise RecordRefused(f"cannot read {UI_VERSION_PATH} on {repo}'s main: {detail.strip()[:160]}")
    return out


def pr_issue(pr_repo: str, title: str, head_ref: str) -> tuple[str, int] | None:
    """The issue a PR is for: its title's `(<slug>#N)` suffix, else its branch
    number in its own repo. A title and branch that disagree raise."""
    title_match = _TITLE_ISSUE.search(title or "")
    branch_match = _BRANCH_ISSUE.match(head_ref or "")
    if title_match:
        number = int(title_match.group("number"))
        if branch_match and int(branch_match.group(1)) != number:
            raise RecordRefused(f"{pr_repo} PR titled {title!r} names #{number} but its branch "
                                f"{head_ref!r} names #{branch_match.group(1)}; fix the title or branch")
        return f"{pr_repo.split('/')[0]}/{title_match.group('slug')}".lower(), number
    return (pr_repo.lower(), int(branch_match.group(1))) if branch_match else None


def head_digest(repo: str, sha: str, runner=subprocess.run) -> str | None:
    """The digest the newest Actions-written `ui-approval` status on `sha`
    names, or None (no status yet, or out of scope)."""
    statuses = _gh_lines([f"repos/{repo}/commits/{sha}/statuses?per_page=100", "--jq",
                          f'.[] | select(.context == "{STATUS_CONTEXT}") | '
                          "{login: .creator.login, description: .description} | tojson"], runner)
    for status in statuses:  # newest first
        if status.get("login") == STATUS_CREATOR:
            match = _STATUS_DIGEST.search(status.get("description") or "")
            return match.group(1) if match else None
    return None


def find_merge_pr(key: str, key_repo: str, number: int, prefix: str,
                  runner=subprocess.run) -> tuple[str, int, str, str]:
    """`(repo, PR number, full digest, head sha)` of the one open PR that names
    the key and whose head digest starts with `prefix`; RecordRefused otherwise."""
    candidates, seen = [], []
    want = (key_repo.lower(), number)
    for repo in opted_in_repos(key_repo.split("/")[0], runner):
        prs = _gh_lines([f"repos/{repo}/pulls?state=open&per_page=100", "--jq",
                         ".[] | {number, title, ref: .head.ref, sha: .head.sha} | tojson"], runner,
                        caller="ui_grant")
        for pr in prs:
            title, ref = pr.get("title") or "", pr.get("ref") or ""
            title_match, branch_match = _TITLE_ISSUE.search(title), _BRANCH_ISSUE.match(ref)
            named = {
                (f"{repo.split('/')[0]}/{title_match.group('slug')}".lower(),
                 int(title_match.group("number"))) if title_match else None,
                (repo.lower(), int(branch_match.group(1))) if branch_match else None,
            }
            if want not in named:
                continue
            # Survivor 12's guard: a PR naming the key whose title and branch
            # disagree cannot be told apart, so it refuses.
            if pr_issue(repo, title, ref) != want:
                continue
            digest = head_digest(repo, pr["sha"], runner)
            seen.append(f"{repo}#{pr['number']} at {pr['sha'][:12]} (digest "
                        f"{digest[:16] if digest else 'not reported'})")
            if digest and digest.startswith(prefix):
                candidates.append((repo, int(pr["number"]), digest, pr["sha"]))
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise RecordRefused(f"no open PR names {key} with a head digest starting {prefix[:16]}; "
                            f"PRs naming {key}: {', '.join(seen) or 'none'}. The digest is the one "
                            "`ui_version.py diff` printed for the PR head")
    raise RecordRefused(f"{len(candidates)} open PRs name {key} at digest {prefix[:16]}: "
                        + ", ".join(f"{r}#{n}" for r, n, _, _ in candidates))


# --- the plan grant's target (harmonic-forge#1453) ------------------------------

#: `read_target` verdicts that drop a pending plan entry, and what each line says.
DROP_VERDICTS = {
    "pr": "the number is a PR; a plan grant goes on an issue",
    "transferred": "the issue was transferred",
    "author": "the issue was opened by another account",
    "closed": "the issue is closed",
    "deleted": "the issue was deleted",
}


def read_target(repo: str, issue: int, runner=None) -> tuple[str, str]:
    """`(verdict, detail)` from one named-issue REST read, under the repo's own
    account and a 30-second timeout (`imc_waiver.issue_state`'s conventions).
    `open` records; a `DROP_VERDICTS` key drops; `missing` (a clean 404: not
    filed yet) and `unreadable` (anything else) keep the entry pending."""
    import manifest_scope  # noqa: PLC0415 - tools/onboard, on the path imc_waiver set
    runner = runner or subprocess.run
    try:
        from hook_identity import slot_env  # noqa: PLC0415
        env = slot_env(repo)
    except Exception:  # noqa: BLE001 - inherit the session's own gh identity
        env = None
    try:
        found = runner(["gh", "api", f"repos/{repo}/issues/{issue}", "--jq",
                        "{state, login: .user.login, is_pr: (.pull_request != null), "
                        "repository_url} | tojson"],
                       capture_output=True, text=True, check=False, timeout=30,
                       **({"env": env} if env else {}))
    except Exception as exc:  # noqa: BLE001
        return "unreadable", f"the issue read failed ({type(exc).__name__}: {exc})"
    detail = f"{getattr(found, 'stderr', '') or ''} {getattr(found, 'stdout', '') or ''}".strip()
    if getattr(found, "returncode", 1) != 0:
        if "HTTP 410" in detail:
            return "deleted", "HTTP 410"
        if "HTTP 404" in detail:
            return "missing", "not filed yet (HTTP 404)"
        return "unreadable", f"the issue read failed: {detail[:200]}"
    try:
        data = json.loads((found.stdout or "").strip())
    except ValueError:
        return "unreadable", f"the issue read returned unreadable output: {detail[:200]}"
    if not isinstance(data, dict):
        return "unreadable", "the issue read returned no object"
    if data.get("is_pr"):
        return "pr", DROP_VERDICTS["pr"]
    where = str(data.get("repository_url") or "")
    if not where.lower().endswith(f"/repos/{repo.lower()}"):
        return "transferred", f"the issue now lives at {where or 'an unknown repo'}"
    project = manifest_scope.home_project(repo)
    if project is None or not manifest_scope.same_login(data.get("login"), project.account):
        return "author", f"the issue was opened by {data.get('login')!r}, not the operator's account"
    state = str(data.get("state") or "").lower()
    if state == "closed":
        return "closed", DROP_VERDICTS["closed"]
    if state == "open":
        return "open", "open"
    return "unreadable", f"the issue read returned state {state!r}"


# --- record ---------------------------------------------------------------------

def _finish(key: str, mode: str, entry: dict, moment: datetime, url: str, extra: dict) -> None:
    with grant_lock(key):
        current = read_grant(key) or {}
        if (current.get(mode) or {}).get("granted_at") != entry.get("granted_at"):
            raise SystemExit(f"ui-grant: the {mode} UI grant for {key} was replaced during the "
                             "post; record the newer grant instead.")
        current[mode] = None
        current["recorded"] = [*(current.get("recorded") or []),
                               {**entry, "status": "recorded", "comment_url": url,
                                "recorded_at": imc_waiver._iso(moment), **extra}]
        imc_waiver.write_json_atomic(grant_path(key), current)


# harmonic-forge#1680: a recorded plan entry carries `reowe` until its handoff
# re-owe has run. `pending` survives a failed or interrupted re-owe, and the
# next `record --key` retries it (preclose pass 1, survivor 1).
REOWE_PENDING, REOWE_DONE = "pending", "done"
REOWE_FAILED = "NOT RE-OWED"  # `main` exits 1 on a line carrying this


def _pending_reowes(grant: dict | None) -> list[str]:
    """The comment URLs of recorded plan entries whose re-owe has not run."""
    return [str(done.get("comment_url")) for done in (grant or {}).get("recorded") or []
            if done.get("mode") == "plan" and done.get("reowe") == REOWE_PENDING]


def _mark_reowe_done(key: str, comment_url: str) -> None:
    with grant_lock(key):
        current = read_grant(key) or {}
        for done in current.get("recorded") or []:
            if done.get("mode") == "plan" and done.get("comment_url") == comment_url:
                done["reowe"] = REOWE_DONE
        imc_waiver.write_json_atomic(grant_path(key), current)


def session_repo() -> str | None:
    """The repo of this session's own checkout, else None (preclose pass 1, S4).
    `manifest_identity.workspace_for`'s resolution, to the repo: the registered
    checkout or lane worktree holding the cwd, else (a per-issue worktree) the
    main checkout git names as its common dir. Never raises."""
    try:
        import manifest_identity  # noqa: PLC0415 - tools/onboard, on the path imc_waiver set
        cwd = Path.cwd()
        repo = manifest_identity.repo_for_path_or_none(cwd)
        if repo is None:
            found = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--path-format=absolute",
                                    "--git-common-dir"], capture_output=True, text=True,
                                   timeout=10, check=False)
            if found.returncode == 0 and found.stdout.strip():
                repo = manifest_identity.repo_for_path_or_none(Path(found.stdout.strip()).parent)
        return repo
    except Exception:  # noqa: BLE001 - unresolvable: the caller re-owes nothing
        return None


def _reowe(key: str, repo: str, issue: int, comment_url: str, runner) -> list[str]:
    """The recorded grant releases an open `awaiting-ui-grant` exception, so
    the handoff is owed again. Open means the newest exception comment exists
    and no `## Handoff:` is newer. A failure never un-records the grant: it
    returns a `NOT RE-OWED` line (exit 1) and leaves the entry's marker
    `pending`, so the next `record --key` retries it.

    Preclose pass 1, S4: the owed-handoff store is per session, so the re-owe
    runs only in a session whose own checkout is the grant's repo. Elsewhere (or
    unresolved) the marker stays `pending` and the owning repo's Lane 1 belt
    sweep (`_sweep_reowes`) discharges it."""
    mine = session_repo()
    if (mine or "").lower() != repo.lower():
        return [f"ui-grant: {key} plan: handoff re-owe for {repo}#{issue} left pending: this "
                f"session's checkout is {mine or 'unresolved'}, so {repo}'s Lane 1 retries it "
                "(its belt sweep)"]
    lines = []
    try:
        exception_heading = f"## R-0039 filing-bar exception: `{handoff_owed.AWAITING_UI_GRANT}`"
        still_open = False
        for comment in issue_comments(repo, issue, runner):
            first = (comment.get("body") or "").replace("\r\n", "\n").split("\n", 1)[0]
            if first == exception_heading:
                still_open = True
            elif first.startswith("## Handoff:"):
                still_open = False
        if still_open:
            # harmonic-forge#1680 (D142): tagged, so #1691's stale clear does not
            # read this deliberately late record as stale.
            if not handoff_owed.record(repo, issue, url=f"https://github.com/{repo}/issues/{issue}",
                                       route={"kind": handoff_owed.REOWE_ROUTE,
                                              "grant": comment_url}):
                raise OSError("the owed-handoff store could not be written")
            lines.append(f"ui-grant: {key} plan: handoff owed again for {repo}#{issue} "
                         "(awaiting-ui-grant released)")
    except Exception as exc:  # noqa: BLE001 - the grant is posted; report and keep the retry
        return [f"ui-grant: {key} plan: handoff for {repo}#{issue} {REOWE_FAILED}: {exc}; "
                f"the grant stays recorded, retry with `python3 tools/gh/ui_grant.py record --key {key}`"]
    try:
        _mark_reowe_done(key, comment_url)
    except (OSError, SystemExit) as exc:  # the re-owe ran; a retry re-records idempotently
        lines.append(f"ui-grant: {key} plan: re-owe marker not cleared ({exc}); "
                     "the next record re-checks the thread")
    return lines


def _record_for(comments, key: str, granted_at: str) -> dict | None:
    """The posted plan record for exactly this entry: `find_record`'s author,
    heading and marker checks, narrowed to the marker's `granted_at`."""
    want = f" granted_at={granted_at} "
    return find_record([c for c in comments or [] if want in (c.get("body") or "")], key, "plan")


def _drop_plan(key: str, granted_at: str) -> bool:
    """Clear the plan entry only if it is still the one read (harmonic-forge#1453 change 4)."""
    with grant_lock(key):
        current = read_grant(key) or {}
        if (current.get("plan") or {}).get("granted_at") != granted_at:
            return False
        current["plan"] = None
        imc_waiver.write_json_atomic(grant_path(key), current)
    return True


def _claim(key: str, granted_at: str, moment: datetime) -> str:
    """`claimed`, `busy` (a fresh claim by another pass), `recorded` (another pass
    finished it) or `replaced`, all under the lock (harmonic-forge#1453 change 3b)."""
    with grant_lock(key):
        current = read_grant(key) or {}
        entry = current.get("plan") or {}
        if entry.get("granted_at") != granted_at:
            done = any(r.get("mode") == "plan" and r.get("granted_at") == granted_at
                       for r in current.get("recorded") or [])
            return "recorded" if done else "replaced"
        if _fresh_claim(entry, moment):
            return "busy"
        current["plan"] = {**entry, "status": "posting", "claimed_at": imc_waiver._iso(moment),
                           "claimed_by": os.environ.get("CLAUDE_CODE_SESSION_ID")
                           or f"pid {os.getpid()}"}
        imc_waiver.write_json_atomic(grant_path(key), current)
    return "claimed"


def _stamp_attempt(key: str, moment: datetime) -> None:
    """Stamp the pending plan entry's `last_attempt_at`, under the lock, so the
    sweep's cap rotates through entries that never settle (preclose pass 1, S2)."""
    with grant_lock(key):
        current = read_grant(key)
        if isinstance(current, dict) and isinstance(current.get("plan"), dict):
            current["plan"]["last_attempt_at"] = imc_waiver._iso(moment)
            imc_waiver.write_json_atomic(grant_path(key), current)


def _release(key: str, granted_at: str) -> None:
    with grant_lock(key):
        current = read_grant(key) or {}
        entry = current.get("plan") or {}
        if entry.get("granted_at") == granted_at and entry.get("status") == "posting":
            current["plan"] = {k: v for k, v in entry.items() if k not in ("claimed_at", "claimed_by")}
            current["plan"]["status"] = "pending"
            imc_waiver.write_json_atomic(grant_path(key), current)


def settle_plan(key: str, *, now: datetime | None = None, runner=None) -> tuple[str, str]:
    """Record, drop or keep the key's pending plan entry (harmonic-forge#1453).
    Returns `(outcome, line)`, outcome one of `recorded`, `dropped`, `pending`,
    `refused`, `none`. Never raises SystemExit: a helper's exit becomes
    `pending` with its text, so `l1_post` and the sweep decide what it means."""
    try:
        return _settle_plan(key.strip().upper(), now or imc_waiver._now(), runner or subprocess.run)
    except SystemExit as exc:
        return "pending", f"ui-grant: {key.upper()} plan: pending, will post ({exc})"
    except Exception as exc:  # noqa: BLE001
        return "pending", (f"ui-grant: {key.upper()} plan: pending, will post (settling failed: "
                           f"{type(exc).__name__}: {exc})")


def _settle_plan(key: str, moment: datetime, runner) -> tuple[str, str]:
    def line(text: str) -> str:
        return f"ui-grant: {key} plan: {text}"

    lane = os.environ.get("LANE", "")
    if lane != "1":
        return "refused", line(f"REFUSED, nothing posted: LANE is {lane!r}; a UI grant is "
                               "recorded only in a LANE=1 session")
    _stamp_attempt(key, moment)  # preclose pass 1, S2: the sweep rotates on this
    target = imc_waiver.key_target(key)
    if target is None:
        return "refused", line("REFUSED, nothing posted: not a repo-prefixed issue key")
    repo, issue = target
    if not imc_waiver.is_home_repo(repo):
        return "refused", line(f"REFUSED, nothing posted: {repo} is not a home repo in projects.toml")
    grant = read_grant(key)
    entry = (grant or {}).get("plan")
    if not entry:
        return "none", line("no pending plan grant")
    stored = (str(grant.get("repo") or "").lower(), int(grant.get("issue") or 0))
    if stored != (repo.lower(), issue):  # harmonic-forge#1453 change 5
        return "refused", line(f"REFUSED, nothing posted: the grant file names "
                               f"{grant.get('repo')}#{grant.get('issue')}, but {key} is {repo}#{issue}")
    granted_at = str(entry.get("granted_at"))
    verdict, detail = read_target(repo, issue, runner)
    if verdict in DROP_VERDICTS:
        if _drop_plan(key, granted_at):
            return "dropped", line(f"DROPPED ({detail}); nothing posted")
        return "pending", line("pending, will post (the entry changed during the read; next pass)")
    if verdict != "open":
        return "pending", line(f"pending, will post ({detail})")
    thread = issue_comments(repo, issue, runner)
    found = _record_for(thread, key, granted_at)
    if found is None:
        claim = _claim(key, granted_at, moment)
        if claim == "recorded":
            return "recorded", line(f"recorded on {repo}#{issue} by another pass")
        if claim == "replaced":
            return "pending", line("pending, will post (replaced by a newer grant; next pass)")
        if claim == "busy":
            return "pending", line("pending, will post (claimed by another pass)")
        ui_change = ui_change_line(c.get("body") for c in thread) or ""
        try:
            url = imc_waiver.post_and_confirm(repo, issue, comment_body(grant, "plan", ui_change),
                                              runner)
        except SystemExit as exc:
            _release(key, granted_at)
            return "pending", line(f"pending, will post (the post failed: {exc})")
    else:
        url = found.get("html_url") or "(already posted)"
    try:
        # harmonic-forge#1680: the re-owe marker lands in the same atomic write
        # that consumes the pending entry, so a failed or interrupted re-owe is
        # retried by the next `record --key`.
        _finish(key, "plan", entry, moment, url, {"reowe": REOWE_PENDING})
    except SystemExit:  # harmonic-forge#1453 change 3c: gone or replaced during the post
        if _record_for(issue_comments(repo, issue, runner), key, granted_at) is None:
            return "pending", line("pending, will post (the entry changed and no record was found)")
        return "recorded", line(f"recorded on {repo}#{issue} -- {url}")
    reowe = _reowe(key, repo, issue, url, runner)
    return "recorded", "\n".join([line(f"recorded on {repo}#{issue} -- {url}"), *reowe])


def record(key: str, *, now: datetime | None = None, runner=None) -> list[str]:
    """Settle the plan entry and post the merge entry for the key; returns one
    line per entry (recorded, dropped, pending or refused). Raises SystemExit
    only for a session that may not record at all."""
    runner = runner or subprocess.run
    key = key.strip().upper()
    lane = os.environ.get("LANE", "")
    if lane != "1":
        raise SystemExit(f"ui-grant: LANE is {lane!r}; a UI grant is recorded only in a "
                         "LANE=1 session.")
    grant = read_grant(key)
    retries = _pending_reowes(grant)
    if grant is None or not (any(grant.get(m) for m in MODES) or retries):
        raise SystemExit(f"ui-grant: no pending UI grant for {key}. Only an operator-typed "
                         f"`UI {key}: <reason>` or `UI {key} <digest>: <reason>` line creates one.")
    moment = now or imc_waiver._now()
    repo, issue = grant["repo"], int(grant["issue"])
    if not imc_waiver.is_home_repo(repo):  # harmonic-forge#1596: re-checked before any post
        raise SystemExit(f"ui-grant: {key} is on {repo}, no longer a home repo in projects.toml.")
    lines = []
    # harmonic-forge#1680: a plan grant already recorded whose handoff re-owe
    # failed is retried first, posting nothing.
    for comment_url in retries:
        lines.append(f"ui-grant: {key} plan: retrying the handoff re-owe for the grant at {comment_url}")
        lines.extend(_reowe(key, repo, issue, comment_url, runner))
    if grant.get("plan"):
        lines.extend(settle_plan(key, now=moment, runner=runner)[1].split("\n"))
    entry = grant.get("merge")
    if not entry:
        return lines
    if _expired(entry, moment):
        with grant_lock(key):
            current = read_grant(key) or {}
            if (current.get("merge") or {}).get("granted_at") == entry.get("granted_at"):
                current["merge"] = None
                imc_waiver.write_json_atomic(grant_path(key), current)
        lines.append(f"ui-grant: {key} merge: DROPPED, expired at {entry.get('expires_at')}; "
                     "the operator types a new UI line")
        return lines
    ui_change = fetch_ui_change(repo, issue, runner) or ""
    try:
        pr_repo, pr, digest, sha = find_merge_pr(key, repo, issue, str(entry["digest"]), runner)
    except RecordRefused as exc:
        lines.append(f"ui-grant: {key} merge: REFUSED, nothing posted: {exc}")
        return lines
    body = comment_body(grant, "merge", ui_change, digest=digest, pr=f"{pr_repo}#{pr}", head_sha=sha)
    url = imc_waiver.post_and_confirm(pr_repo, pr, body, runner)
    _finish(key, "merge", entry, moment, url, {"pr": f"{pr_repo}#{pr}", "full_digest": digest,
                                               "head_sha": sha})
    lines.append(f"ui-grant: {key} merge: recorded on {pr_repo}#{pr} for digest {digest} -- {url}")
    return lines


# --- the belt's sweep (harmonic-forge#1453) ----------------------------------------

#: harmonic-forge#1453 change 5: the real store, named once for the test guard below.
REAL_STATE_DIR = Path.home() / STATE_RELPATH


def _refuses_real_store() -> bool:
    """A test process never settles the operator's real store (`imc_waiver`'s guard)."""
    under_test = "unittest" in sys.modules or os.environ.get("HARMONIC_FORGE_TESTING") == "1"
    if not under_test:
        return False
    try:
        return state_dir().resolve() == REAL_STATE_DIR.resolve()
    except OSError:
        return True


#: `settle_plan` pending reasons the sweep keeps quiet about: nothing is wrong.
_QUIET_PENDING = ("not filed yet", "claimed by another pass", "next pass")


def _sweep_reowes(keys: list[str], runner) -> list[str]:
    """Retry the pending handoff re-owes of grants on this session's own repo
    (preclose pass 1, S4): a grant recorded by another repo's session left its
    marker `pending` for this one. Each grant is re-read, so a re-owe the
    settle pass just ran is not repeated. Silent when nothing is open."""
    mine = (session_repo() or "").lower()
    lines = []
    for key in keys:
        grant = read_grant(key)
        if not isinstance(grant, dict) or not _pending_reowes(grant):
            continue
        repo = str(grant.get("repo") or "")
        if not mine or repo.lower() != mine:
            continue
        for comment_url in _pending_reowes(grant):
            try:
                lines.extend(_reowe(key, repo, int(grant.get("issue") or 0), comment_url, runner))
            except Exception as exc:  # noqa: BLE001 - one key's failure never stops the next
                lines.append(f"ui-grant: {key} plan: handoff re-owe retry failed "
                             f"({type(exc).__name__}: {exc})")
    return lines


def sweep(*, now: datetime | None = None, runner=None) -> list[str]:
    """Settle up to `SWEEP_CAP` pending plan entries, least recently attempted
    first (`last_attempt_at`, missing first, then `granted_at`; preclose pass 1,
    S2), so entries that never settle yield the slots in turn. Then retry the
    pending re-owes of this session's repo's grants (S4). Returns the lines worth
    printing: nothing when idle or when every entry is merely not filed yet
    (R-0395). One key's failure never stops the next."""
    if os.environ.get("LANE", "") != "1" or _refuses_real_store():
        return []
    runner = runner or subprocess.run
    pending, keys = [], []
    for path in state_dir().glob("*.json"):
        if path.name.count(".") != 1:
            continue
        grant = imc_waiver.read_json(path)
        if not isinstance(grant, dict):
            continue
        key = path.name[:-len(".json")].upper()
        keys.append(key)
        entry = grant.get("plan")
        if isinstance(entry, dict) and entry:
            pending.append((str(entry.get("last_attempt_at") or ""),
                            str(entry.get("granted_at") or ""), key))
    pending.sort()
    lines = []
    for _, _, key in pending[:SWEEP_CAP]:
        try:
            outcome, text = settle_plan(key, now=now, runner=runner)
        except Exception as exc:  # noqa: BLE001 - harmonic-forge#1453 change 2
            lines.append(f"ui-grant: {key} plan: pending, will post (settling failed: "
                         f"{type(exc).__name__}: {exc})")
            continue
        if outcome == "pending" and any(q in text for q in _QUIET_PENDING):
            continue
        if outcome != "none":
            lines.append(text)
    if len(pending) > SWEEP_CAP:
        lines.append(f"ui-grant: sweep: {len(pending) - SWEEP_CAP} pending plan entries deferred "
                     f"to the next tick (cap {SWEEP_CAP})")
    lines.extend(_sweep_reowes(keys, runner))
    return lines


def _status_line(key: str) -> str:
    grant = read_grant(key)
    if grant is None:
        return f"ui-grant: {key}: none"
    parts = []
    for mode in MODES:
        entry = grant.get(mode)
        if entry:
            if mode == "merge":
                parts.append(f"merge pending at {str(entry.get('digest'))[:12]}, "
                             f"expires {entry.get('expires_at')}")
            else:
                parts.append("plan pending (no expiry), will post")
    for done in grant.get("recorded") or []:
        retry = " (handoff re-owe pending; run record)" if done.get("reowe") == REOWE_PENDING else ""
        parts.append(f"{done.get('mode')} recorded {done.get('comment_url')}{retry}")
    return f"ui-grant: {key} ({grant.get('repo')}#{grant.get('issue')}): " + ("; ".join(parts) or "none")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="UI grants: the operator's approval of a rendered-UI change (harmonic-forge#1274).")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("record", "status"):
        sub.add_parser(name).add_argument("--key", required=True)
    sub.add_parser("sweep", help="Lane 1's belt tick: settle pending plan grants (harmonic-forge#1453)")
    args = parser.parse_args(argv)
    if args.command == "sweep":
        for line in sweep(runner=subprocess.run):
            print(line)
        return 0
    key = args.key.strip().upper()
    if args.command == "status":
        print(_status_line(key))
        return 0
    lines = record(key, runner=subprocess.run)
    for line in lines:
        print(line)
    return 1 if any(word in line for line in lines
                    for word in ("REFUSED", "DROPPED", REOWE_FAILED)) else 0


if __name__ == "__main__":
    raise SystemExit(main())
