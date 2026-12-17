#!/usr/bin/env python3
"""The owed-handoff store: R-0039's second half, made into state (harmonic-forge#687).

R-0039 says filing an issue and posting its handoff are **one atomic
action** -- *"'File it' means 'file it with its artifact,' in one action"*.
forge#516 merged that text and shipped no enforcement, so a session could
satisfy the first half and stop while every mechanical signal it received
said it had succeeded: `gh_issue.py` printed `Created issue: <url>` and
exited 0, and nothing anywhere recorded that a handoff was now owed.

This module is the missing state. `gh_issue.py` calls `record()` the
moment an issue exists; `enforce_handoff_owed.py` (a Stop hook) reads
`outstanding()` and refuses to end the turn; a posted handoff, or a
recorded R-0039 exception, calls `discharge()`.

## Keyed on the session, not on one shared file

Per-session files under `~/.cache/harmonic-forge/handoff_owed/`, following
`session_model.py` and `enforce_belt_arming.py`'s existing convention for
hook state. The key matters more than the format: a Stop hook that cannot
tell this session's obligation from a dead session's would block every
future turn in every lane, with no action available that clears it. That
is the worst failure this module can have, and per-session files make it
structurally impossible rather than merely unlikely.

Both halves can see the same key today: Claude Code sets
`CLAUDE_CODE_SESSION_ID` in the environment (which `gh_issue.py` inherits
as a Bash subprocess) and passes the same identifier to Stop hooks as
`payload["session_id"]`.

## `discharge()` is deliberately NOT session-scoped

`record()` writes to one session's file; `discharge()` sweeps every
session's. A handoff can legitimately be posted by a different session
than the one that filed -- Lane 1 routinely posts for an issue a no-LANE
session filed. Scoping the clear to the caller's own session would leave
the filer's obligation standing forever with the handoff already live on
the issue, which is the "escape hatch is a lie" failure
`block_missing_preclose_inspection.py` was corrected out of.

Keyed on repo AND issue number, never on issue number alone: `hrse#687`
and `harmonic-forge#687` are different issues.

## Stale records

A session that files an issue and then dies leaves its file behind. The
per-session key already bounds the blast radius -- that file can never
block anyone else -- but it would otherwise accumulate forever, so
`record()` prunes files whose mtime is older than `PRUNE_AFTER_DAYS`
(currently 7). Seven days is long past any live session and short enough
that the directory stays readable by a human debugging it.

## A record no session owes (harmonic-forge#1691)

A test process that lost its `OWED_DIR` redirect once wrote a fake record
into the operator's real store, and the Stop hook then blocked every turn on
an issue no session filed, with no sanctioned way out. Three parts close it:
`record()`, `discharge()` and `prune()` refuse a test process pointed at the
real store; `is_stale()` names a record the issue itself contradicts (closed,
handoff already posted, or created well before the record); and `clear` is
the sanctioned command that checks it, logged append-only to
`handoff_owed.log`. The Stop hook makes no network read and drops nothing
itself (the reforge, operator D62): it names `clear` in its route 3.
A read that fails never makes a record stale: only `clear --reason
unreadable`, carrying the operator's quoted words, clears one then.

## Every failure here is silent and non-blocking

A hook that can wedge a session into never ending its turn is worse than
one that misses a stop -- `block_batch_stop.py`'s own contract, and it
applies identically. Every function in this module swallows OSError and
returns the safe value: `record()` gives up rather than raising into the
middle of a successful issue creation, and `outstanding()` returns `[]`
rather than blocking on an unreadable file.
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

#: Hook-state location, matching `session_model.py` and `enforce_belt_arming.py`.
#: `REAL_OWED_DIR` never moves; tests redirect `OWED_DIR` (harmonic-forge#1691).
OWED_DIR = Path.home() / ".cache" / "harmonic-forge" / "handoff_owed"
REAL_OWED_DIR = OWED_DIR
#: `tasklist_owed.TESTING_ENV`'s variable: a test process without unittest loaded.
TESTING_ENV = "HARMONIC_FORGE_TESTING"

#: harmonic-forge#1691 AC1: a genuine filing records within seconds of creation
#: (`gh_issue.py`'s record call; F1692 measured 0 s), so an issue created more
#: than this before its record is one no filing in this store produced.
STALE_TOLERANCE_SECONDS = 15 * 60
#: The `clear` command's budget for its reads (harmonic-forge#1691 reforge: the
#: Stop hook makes no network reads; only a deliberate `clear` reads the issue).
READ_DEADLINE_SECONDS = 7.0
#: AC3b: the clear reasons `main()` accepts.
CLEAR_REASONS = ("stale", "unreadable")

#: See the module docstring. Files older than this are removed on the next
#: `record()`; nothing else sweeps them, on purpose -- a scheduled cleaner
#: would be more moving parts than an mtime comparison deserves.
PRUNE_AFTER_DAYS = 7

#: R-0039's four filing-bar exceptions, verbatim in slug form. An exception
#: outside this set is refused rather than accepted as free text: the point of
#: recording one is that it names a rule, not that it names something.
#: `awaiting-ui-grant` is a deferral released by `ui_grant.py record`, which
#: re-records the obligation once the UI plan grant is posted (harmonic-forge#1680).
AWAITING_UI_GRANT = "awaiting-ui-grant"
EXCEPTIONS = ("parent-epic", "deferred-design-record", "blocked-on-prerequisite",
              AWAITING_UI_GRANT)
#: harmonic-forge#1680 (sticky-wicket PATCH, operator D142): the `route` kind
#: `ui_grant.py record` writes when the plan grant re-owes an awaiting-ui-grant
#: handoff. That record is written long after the issue was created, by design,
#: so `clear` never judges it by the 15-minute tolerance; a closed issue or a
#: posted handoff still clears it.
REOWE_ROUTE = "ui-grant-reowe"


def session_id() -> str:
    """This process's session key, or `""`.

    `gh_issue.py` runs as a Bash subprocess of the session and inherits the
    variable. An empty value is not an error: the record is still written,
    under a key no Stop hook will ever match, so it becomes an audit trail
    rather than a block. Blocking an arbitrary future session because this
    one could not identify itself is the failure this avoids.
    """
    return os.environ.get("CLAUDE_CODE_SESSION_ID", "") or ""


def _refuses_real_store() -> bool:
    """Whether this is a test process pointed at the operator's real store
    (`tasklist_owed._refuses_real_store`'s rule, harmonic-forge#1691 AC5). Both
    globals are read at call time, so a test that patches them is seen; an
    unresolvable path refuses rather than writes."""
    if not _testing():
        return False
    try:
        return Path(OWED_DIR).resolve() == Path(REAL_OWED_DIR).resolve()
    except OSError:
        return True


def _testing() -> bool:
    return "unittest" in sys.modules or os.environ.get(TESTING_ENV) == "1"


def _refuses_dest(path: Path) -> bool:
    """Whether a test process would write `path`, resolved after any session
    key was joined, inside the real store (pass-1 survivor 7: an absolute key
    escapes a redirected `OWED_DIR`). Unresolvable refuses."""
    if not _testing():
        return False
    try:
        real = Path(REAL_OWED_DIR).resolve()
        dest = Path(path).resolve()
    except OSError:
        return True
    return dest == real or real in dest.parents


def _refuses_log(path: Path) -> bool:
    """Whether a test process would append to the production clear log, by any
    route: an unredirected store, a sibling redirect sharing its parent, or a
    redirect nested inside the real store (reforge pass-1 survivor 5)."""
    if not _testing():
        return False
    if _refuses_real_store() or _refuses_dest(path):
        return True
    try:
        return Path(path).resolve() == (Path(REAL_OWED_DIR).parent / "handoff_owed.log").resolve()
    except OSError:
        return True


def _path(key: str) -> Path:
    return OWED_DIR / f"{key or 'no-session'}.json"


def _read(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []


def _write(path: Path, entries: list[dict]) -> bool:
    if _refuses_dest(path):  # harmonic-forge#1691: the resolved destination
        return False
    try:
        OWED_DIR.mkdir(parents=True, exist_ok=True)
        if entries:
            path.write_text(json.dumps(entries, indent=2), encoding="utf-8")
        elif path.exists():
            path.unlink()
        return True
    except OSError:
        return False


def prune(now: float | None = None) -> None:
    """Drop session files older than `PRUNE_AFTER_DAYS`. Never raises.
    A test process pointed at the real store prunes nothing (P2-7)."""
    if _refuses_real_store():
        return
    cutoff = (now if now is not None else time.time()) - PRUNE_AFTER_DAYS * 86400
    try:
        entries = list(OWED_DIR.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_file() and entry.stat().st_mtime < cutoff:
                # harmonic-forge#826: the owed records are archived first, and
                # the file goes only when every one of them was written.
                owed = _read(entry)
                if owed and _is_clean_list(entry, len(owed)):
                    if _archive_owed(owed, entry.stem) != len(owed):
                        continue
                elif _archive_raw(entry) != 1:
                    # Unparseable or non-list: the raw text is the only copy,
                    # so it is archived as-is, and kept when that fails.
                    continue
                entry.unlink()
        except OSError:
            continue


def _is_clean_list(entry: Path, kept: int) -> bool:
    """True only when `_read` dropped nothing, so archiving the parsed records
    archives the whole file. Anything else goes through the raw archive."""
    try:
        data = json.loads(entry.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, list) and len(data) == kept


def _archive_raw(entry: Path) -> int:
    """Archive an owed file that does not parse as a list of records; 0 = keep."""
    try:
        telemetry = str(Path(__file__).resolve().parent.parent / "telemetry")
        if telemetry not in sys.path:
            sys.path.insert(0, telemetry)
        import archive  # noqa: PLC0415
        return archive.archive_file("handoff-owed", entry, reason="unparseable-prune")
    except Exception:
        return 0


def _archive_owed(owed: list[dict], session: str) -> int:
    """Archive one session's owed-handoff records by their repo; 0 = keep."""
    try:
        telemetry = str(Path(__file__).resolve().parent.parent / "telemetry")
        if telemetry not in sys.path:
            sys.path.insert(0, telemetry)
        import archive  # noqa: PLC0415
    except Exception:
        return 0
    records = [{"session": session, **e} for e in owed]
    return archive.archive_by_origin(
        "handoff-owed", records, None,
        origin_of=lambda e: archive.origin_for_repo(e.get("repo")))


def record(repo: str, issue: int, url: str = "", key: str | None = None,
           now: float | None = None, route: dict | None = None) -> bool:
    """Record that `repo#issue` owes a handoff. Idempotent per (repo, issue).

    Called the moment an issue exists and **before** anything that can fail
    -- see `gh_issue.py`'s call site. That ordering is the whole of AC4: the
    observed failure (hrse#1919) created the issue and then exited non-zero
    on a board-field write, and a record written afterwards would have been
    the one thing the incident proves does not happen.
    """
    key = session_id() if key is None else key
    path = _path(key)
    # harmonic-forge#1691 AC5: before any write or prune(), on the store and on
    # the resolved destination alike.
    if _refuses_real_store() or _refuses_dest(path):
        return False
    entries = [e for e in _read(path)
               if not (e.get("repo") == repo and e.get("issue") == issue)]
    entries.append({
        "repo": repo,
        "issue": issue,
        "url": url,
        "recorded_at": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ",
            time.gmtime(now if now is not None else time.time())),
        # harmonic-forge#1382 C2: a parking filing's deferral route, so the
        # owed text names the retry, not a handoff R-0404 would refuse.
        **({"route": route} if route else {}),
    })
    ok = _write(path, entries)
    prune(now)
    return ok


def outstanding(key: str) -> list[dict]:
    """Every unposted handoff owed by session `key`, oldest first."""
    return _read(_path(key))


def discharge(repo: str, issue: int) -> int:
    """Clear `repo#issue` from EVERY session's file. Returns the count cleared.

    Cross-session on purpose -- see the module docstring. Returning a count
    rather than a bool lets a caller stay quiet when there was nothing to
    clear, which is the normal case for a handoff on an issue filed by hand.
    -1 when the store cannot be listed, or when a file that held this
    obligation could not be rewritten: it may still stand (harmonic-forge#1578).
    A missing store is 0. An unreadable or unparseable file is read exactly as
    `outstanding()` reads it, so the filing and the Stop hook agree (R-a).
    A test process pointed at the real store is refused, -1 (harmonic-forge#1691).
    """
    if _refuses_real_store():
        return -1
    try:
        files = [f for f in OWED_DIR.iterdir() if f.is_file()]
    except FileNotFoundError:
        return 0
    except OSError:
        return -1
    cleared, failed = 0, False
    for path in files:
        entries = _read(path)
        kept = [e for e in entries
                if not (e.get("repo") == repo and e.get("issue") == issue)]
        if len(kept) != len(entries):
            if not _write(path, kept):
                failed = True
                continue
            cleared += len(entries) - len(kept)
    return -1 if failed else cleared


def discharge_command(repo: str, issue: int, route: dict | None = None) -> str:
    """The literal command that discharges this obligation: the deferral retry
    for a deferred parking filing (harmonic-forge#1382 C2), else the handoff
    post, carrying the filing's reason as --milestone-ack for a
    parked-with-handoff filing (harmonic-forge#1749), and naming the filled
    handoff file of a --handoff-file filing (harmonic-forge#1751)."""
    if isinstance(route, dict) and route.get("kind") == "deferral":
        import shlex  # noqa: PLC0415
        # The forge script directly: mise's gh-new-issue pins --repo to its
        # own checkout's GH_REPO, and the issue may be another repo's.
        return (f"python3 \"${{HARMONIC_FORGE_ROOT:-$HOME/harmonic-forge}}/tools/gh/gh_issue.py\" "
                f"--repo {repo} --defer-existing {issue} "
                f"--deferral-trigger {shlex.quote(str(route.get('trigger') or '<trigger>'))} "
                f"--deferral-owner {shlex.quote(str(route.get('owner') or '<owner>'))}")
    if isinstance(route, dict) and route.get("kind") == "handoff":
        import shlex  # noqa: PLC0415
        # harmonic-forge#1751 AC8: a --handoff-file filing names its filled
        # handoff and every flag, run from the directory it was filed from;
        # `origin/main` resolves there, as the filing's own post did. A route
        # with no file (the filled write failed, F1751 preclose pass 1) still
        # carries --plan-first and the flags (F1751 sticky-wicket PATCH).
        flags = [str(f) for f in route.get("flags") or []]
        file = shlex.quote(str(route["file"])) if route.get("file") else "<handoff.md>"
        return (f"mise run l1-post -- --repo {repo} --issue {issue} --kind handoff "
                f"--file {file} --sha origin/main --branch main "
                f"--plan-first {shlex.quote(str(route.get('plan_first') or '<true|false>'))}"
                + (f" {shlex.join(flags)}" if flags else ""))
    command = (f"mise run l1-post -- --repo {repo} --issue {issue} "
               f"--kind handoff --file <handoff.md> --sha <sha> --branch main")
    if isinstance(route, dict) and route.get("kind") == "parked-handoff":
        import shlex  # noqa: PLC0415
        # harmonic-forge#1749: the filing's one reason is the handoff's R-0404 ack.
        # One `--opt=value` token: a reason that starts with "-" must not be
        # read by l1-post's argparse as an option (F1749 preclose pass 1).
        command += f" --milestone-ack={shlex.quote(str(route.get('reason') or '<reason>'))}"
    return command


# --- harmonic-forge#1691: staleness, the sanctioned clear, and its log --------

def _script() -> str:
    """This file, resolved: the Stop hook runs from the checkout that holds it."""
    import shlex  # noqa: PLC0415
    return shlex.quote(str(Path(__file__).resolve()))


def clear_command(key: str = "<owner/repo#N>") -> str:
    """AC4: the literal checked clear the Stop hook's route 3 names."""
    return f"python3 {_script()} clear --key {key} --reason stale"


def clear_unreadable_command(key: str = "<owner/repo#N>") -> str:
    """AC3b: the unchecked form, for an issue whose read fails."""
    return (f"python3 {_script()} clear --key {key} --reason unreadable "
            f"--operator-said \"<the operator's words>\"")




def _gh_env(repo: str) -> dict:
    try:
        import hook_identity  # noqa: PLC0415
        env = hook_identity.slot_env(repo)  # harmonic-forge#804
    except Exception:  # noqa: BLE001 - inherit, as a failed slot lookup does elsewhere
        env = None
    return dict(os.environ if env is None else env)


def _gh_json(argv: list[str], repo: str, end: float):
    """One `gh` read through the shim, bounded by the monotonic `end`.
    `(data, "")` or `(None, why)` -- a shim refusal (exit 3) included.
    The identity lookup runs first, so the subprocess gets only what is left."""
    env = _gh_env(repo)
    remaining = end - time.monotonic()
    if remaining <= 0:
        return None, "the read deadline passed"
    try:
        result = subprocess.run(["gh", *argv], capture_output=True, text=True,
                                timeout=remaining, check=False, env=env)
    except subprocess.TimeoutExpired:
        return None, f"`gh {argv[1]}` timed out"
    except OSError as exc:
        return None, f"`gh {argv[1]}` could not run ({exc})"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        return None, (f"`gh {argv[1]}` exited {result.returncode}"
                      + (f" ({detail[0][:160]})" if detail else ""))
    try:
        return json.loads(result.stdout), ""
    except ValueError:
        return None, f"`gh {argv[1]}` returned unparseable output"


def read_issue(repo: str, issue: int, timeout: float = READ_DEADLINE_SECONDS,
               recorded_at=None):
    """The issue's state, `created_at` and comment bodies, read through the gh
    shim (AC1/AC2). `({"state", "created_at", "comments"}, "")`, or
    `(None, why)` on any failure, refusal, timeout or malformed read.

    When the metadata alone makes the record at `recorded_at` stale (closed,
    or created beyond the tolerance before it), the comments are not fetched
    and `comments` is None: a record judged on them is then never stale."""
    end = time.monotonic() + timeout
    data, why = _gh_json(["api", f"repos/{repo}/issues/{issue}"], repo, end)
    if data is None:
        return None, why
    if not _valid_metadata(data):
        return None, "the issue read was empty or malformed"
    meta = {"state": data["state"], "created_at": data["created_at"], "comments": None}
    if judge(meta, recorded_at)[0] == "stale":
        return meta, ""
    pages, why = _gh_json(["api", "--paginate", "--slurp",
                           f"repos/{repo}/issues/{issue}/comments?per_page=100"], repo, end)
    if pages is None:
        return None, why
    bodies = _comment_bodies(pages)
    if bodies is None:
        return None, "the comments read was not a list of comment pages"
    return {**meta, "comments": bodies}, ""


def _comment_bodies(pages) -> list[str] | None:
    """Every body from `--paginate --slurp` output, or None when any page or
    comment is malformed: a partial read is a failed read (pass-1 survivor 4)."""
    if not isinstance(pages, list):
        return None
    bodies: list[str] = []
    for page in pages:
        if not isinstance(page, list):
            return None
        for comment in page:
            if not isinstance(comment, dict) or "body" not in comment:
                return None
            body = comment["body"]
            if body is not None and not isinstance(body, str):
                return None
            bodies.append(body or "")
    return bodies


def _valid_metadata(data) -> bool:
    return (isinstance(data, dict) and str(data.get("state") or "").lower() in ("open", "closed")
            and _epoch(data.get("created_at")) is not None)


def _epoch(stamp) -> float | None:
    try:
        return float(calendar.timegm(time.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ")))
    except (TypeError, ValueError):
        return None


#: The exact footer `l1_post.py --kind handoff` writes (its `footer = ...`):
#: unindented, every field in order, a full body digest. Stricter than
#: `pitch_receipt.is_posted_handoff`, whose lenient prefix match is right for
#: gating an amendment and wrong for discharging an obligation (survivor 3).
_POSTED_HANDOFF_FOOTER = re.compile(
    r"<!-- l1-post v1; kind=handoff; plan-first=(?:true|false); sha=[0-9A-Za-z]+; "
    r"body-sha256=[0-9a-f]{64}; checks=[^\n]*? -->")


def _is_posted_handoff(body: str) -> bool:
    """True only when the comment's last non-empty line is, exactly, that footer
    AND the text above it carries every heading `l1_post` requires of a handoff
    (reforge pass-1 survivor 3: a footer alone is not a posted handoff). The
    heading check is `l1_post`'s own (`HANDOFF_HEADINGS`, `section_content`);
    when it cannot be loaded, nothing counts as posted (the record is kept)."""
    lines = [line for line in (body or "").splitlines() if line.strip()]
    if not lines or _POSTED_HANDOFF_FOOTER.fullmatch(lines[-1].rstrip()) is None:
        return False
    above = body[:body.rfind(lines[-1])]
    try:
        gh_dir = str(Path(__file__).resolve().parent.parent / "gh")
        if gh_dir not in sys.path:
            sys.path.insert(0, gh_dir)
        import l1_post  # noqa: PLC0415
        return all(l1_post.section_content(above, h) for h in l1_post.HANDOFF_HEADINGS)
    except Exception:  # noqa: BLE001 - an unloadable check never discharges
        return False


def judge(data, recorded_at) -> tuple[str, str]:
    """One record's verdict on one read, by its own `recorded_at`:
    `("stale", reason)`, `("fresh", why not)` or `("unreadable", why)`."""
    if not _valid_metadata(data):
        return "unreadable", "the read was empty"
    if str(data["state"]).lower() == "closed":
        return "stale", "the issue is closed"
    created, recorded = _epoch(data["created_at"]), _epoch(recorded_at)
    if created is not None and recorded is not None \
            and recorded - created > STALE_TOLERANCE_SECONDS:
        return "stale", (f"the issue was created {int((recorded - created) // 60)} min "
                         f"before the record (tolerance {STALE_TOLERANCE_SECONDS // 60} min)")
    comments = data.get("comments")
    if not isinstance(comments, list) or not all(isinstance(b, str) for b in comments):
        return "unreadable", "the comments were not read"
    if any(_is_posted_handoff(body) for body in comments):
        return "stale", "the issue already carries a posted handoff"
    return "fresh", ("the issue is open, has no posted handoff, and was created within "
                     f"{STALE_TOLERANCE_SECONDS // 60} min of the record")


def read_and_judge(repo: str, issue: int, recorded_at, read=None,
                   timeout: float = READ_DEADLINE_SECONDS):
    """`(verdict, detail, data)`: one read, judged for the record at `recorded_at`.
    `data` is None unless the read succeeded. A failed read is never stale (AC2)."""
    try:
        if read is None:  # looked up at call time, so a patched reader is seen
            data, why = read_issue(repo, issue, timeout, recorded_at=recorded_at)
        else:
            data, why = read(repo, issue, timeout)
    except Exception as exc:  # noqa: BLE001 - a broken reader keeps the record
        return "unreadable", f"the read raised {type(exc).__name__}", None
    if not _valid_metadata(data):
        return "unreadable", why or "the read was empty", None
    verdict, detail = judge(data, recorded_at)
    return verdict, detail, data


def staleness(repo: str, issue: int, recorded_at, read=None,
              timeout: float = READ_DEADLINE_SECONDS) -> tuple[str, str]:
    """`("stale", reason)`, `("fresh", why not)` or `("unreadable", read failure)`."""
    verdict, detail, _data = read_and_judge(repo, issue, recorded_at, read=read, timeout=timeout)
    return verdict, detail


def is_stale(repo: str, issue: int, recorded_at, read=None,
             timeout: float = READ_DEADLINE_SECONDS) -> str | None:
    """AC1: the reason this record is stale, or None (fresh, or unreadable)."""
    verdict, detail = staleness(repo, issue, recorded_at, read=read, timeout=timeout)
    return detail if verdict == "stale" else None


def _log_path() -> Path:
    """`~/.cache/harmonic-forge/handoff_owed.log`, beside the store, so a test
    that redirects `OWED_DIR` redirects the log with it."""
    return Path(OWED_DIR).parent / "handoff_owed.log"


def _open_log():
    """The clear log, opened for append, or None when it cannot be written."""
    path = _log_path()
    if _refuses_log(path):  # harmonic-forge#1691: never the production log under test
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        return path.open("a", encoding="utf-8")
    except OSError:
        return None


def _append(handle, line: dict) -> bool:
    try:
        handle.write(json.dumps(line, sort_keys=True) + "\n")
        handle.flush()
        return True
    except OSError:
        return False


def _log(line: dict) -> bool:
    """Append one JSON line to the clear log (AC3). False when it was not written."""
    handle = _open_log()
    if handle is None:
        return False
    with handle:
        return _append(handle, line)


_KEY_RE = re.compile(r"^(?:([A-Za-z0-9_.-]+)/)?([A-Za-z0-9_.-]+)#([1-9]\d*)$")


def _full_repo(repo: str) -> str:
    """`owner/repo`, lowercased; a bare repo name resolves through the one
    prefix table (`batch_auth.REPO_PREFIXES`), or stays bare when it cannot."""
    repo = (repo or "").strip().lower()
    if "/" in repo:
        return repo
    try:
        import batch_auth  # noqa: PLC0415
        known = {r.split("/")[-1]: r for r in batch_auth.REPO_PREFIXES}
    except Exception:  # noqa: BLE001 - unresolvable: the bare name matches nothing stored
        return repo
    return known.get(repo, repo)


def parse_key(key: str) -> tuple[str, int] | None:
    """`owner/repo#N`, or `repo#N` for a repo in the prefix table."""
    match = _KEY_RE.match((key or "").strip())
    if match is None:
        return None
    repo = f"{match.group(1)}/{match.group(2)}" if match.group(1) else match.group(2)
    repo = _full_repo(repo)
    return (repo, int(match.group(3))) if "/" in repo else None


def _records_for(repo: str, issue: int) -> list[dict]:
    try:
        files = [f for f in OWED_DIR.iterdir() if f.is_file()]
    except OSError:
        return []
    return [e for path in files for e in _read(path)
            if _full_repo(str(e.get("repo") or "")) == repo and e.get("issue") == issue]


def clear(key: str, reason: str, operator_said: str | None = None,
          read=None) -> tuple[int, str]:
    """AC3/AC3b: the sanctioned clear. `(exit code, message)`; every clear and
    every refusal appends one line to the log."""
    entry = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             "key": key, "reason": reason, "session": session_id()}

    def refuse(message: str, **extra) -> tuple[int, str]:
        _log({**entry, **extra, "verdict": "refused", "detail": message})
        return 1, f"refused: {message}"

    parsed = parse_key(key)
    if parsed is None:
        return refuse(f"--key {key!r} is not owner/repo#N, or repo#N for a repo in the prefix table")
    repo, issue = parsed
    if reason not in CLEAR_REASONS:
        return refuse(f"--reason must be one of {', '.join(CLEAR_REASONS)}")
    said = (operator_said or "").strip()
    if reason == "unreadable" and not said:
        return refuse("--reason unreadable needs the operator's words in --operator-said; "
                      "an empty authorization is not one")
    records = _records_for(repo, issue)
    if not records:
        return refuse(f"no owed-handoff record for {repo}#{issue} in any session file")
    # The earliest record: the one the tolerance is least likely to call stale.
    # harmonic-forge#1680 (D142): a re-owe record is late by design, so while
    # one is held the tolerance does not apply at all (recorded_at None);
    # closed and handoff-posted still clear.
    reowed = any(isinstance(e.get("route"), dict) and e["route"].get("kind") == REOWE_ROUTE
                 for e in records)
    recorded_at = None if reowed else min(
        (str(e.get("recorded_at") or "") for e in records), default="")
    verdict, detail, data = read_and_judge(repo, issue, recorded_at, read=read)
    if reowed and verdict == "fresh":
        detail = ("the handoff was re-owed by the UI plan grant (ui_grant.py record), the "
                  "issue is open and has no posted handoff; the 15-minute tolerance does "
                  "not apply to a re-owe")
    elif data is not None:
        # P2-1 (accepted clock-skew residual): show both stamps to whoever clears.
        detail = (f"{detail} (issue created_at {data.get('created_at')}, "
                  f"record recorded_at {recorded_at})")
    if reason == "stale" and verdict != "stale":
        if verdict == "unreadable":
            return refuse(f"the issue could not be read ({detail}); nothing is cleared on a failed "
                          f"read. If the operator rules it may go, use: "
                          f"{clear_unreadable_command(f'{repo}#{issue}')}", read_error=detail)
        return refuse(f"{repo}#{issue} is not stale: {detail}")
    if reason == "unreadable" and verdict != "unreadable":
        return refuse(f"{repo}#{issue} was read, so the unchecked form does not apply; use the "
                      f"checked form: {clear_command(f'{repo}#{issue}')}")
    # AC3b: under the good-faith threat model the quote is the audit trail, not
    # proof; nothing checks it against an operator message, and the log says so.
    extra = ({"detail": detail} if reason == "stale"
             else {"read_error": detail, "operator_said": said,
                   "operator_said_verified": False})
    # Reforge pass-1 survivor 1: the removal is irreversible and its log line is
    # the audit trail, so the log is opened BEFORE anything is removed; a log
    # that cannot be opened refuses and keeps the record.
    handle = _open_log()
    if handle is None:
        return 1, (f"refused: the clear log {_log_path()} cannot be written, so nothing is "
                   f"cleared; the record for {repo}#{issue} is kept")
    with handle:
        spellings = {str(e.get("repo")) for e in records}
        failed = [s for s in sorted(spellings) if discharge(s, issue) < 0]
        if failed:
            _append(handle, {**entry, **extra, "verdict": "clear-failed",
                             "detail": "a session file could not be rewritten"})
            return 1, f"the record for {repo}#{issue} could not be cleared from every session file"
        # P2-8: `cleared` is logged only after every removal succeeded.
        done = (f"cleared {repo}#{issue}: " + (detail if reason == "stale" else
                f"read failed; operator-authorized by an unverified quote: {said!r}"))
        if not _append(handle, {**entry, **extra, "verdict": "cleared"}):
            return 1, (f"{done}, but the clear log {_log_path()} write failed after it opened; "
                       f"the clear has no audit line")
    return 0, done


def _argv_value(argv: list[str], flag: str) -> str | None:
    """`--flag X` or `--flag=X` from raw argv; None when absent."""
    for i, arg in enumerate(argv):
        if arg == flag and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
    return None


class _LoggingParser(argparse.ArgumentParser):
    """P2-8: an argparse rejection is logged like any other refusal, carrying
    the key and reason from argv (reforge pass-1 survivor 2): argparse rejects
    before `clear()` runs, so this is the only place they can be logged."""

    raw_argv: list[str] = []

    def error(self, message):  # noqa: D401 -- argparse's own hook
        _log({"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "session": session_id(), "verdict": "refused",
              "key": _argv_value(self.raw_argv, "--key"),
              "reason": _argv_value(self.raw_argv, "--reason"),
              "detail": f"usage: {message}"})
        super().error(message)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    _LoggingParser.raw_argv = argv
    parser = _LoggingParser(
        prog="handoff_owed.py",
        description="The owed-handoff store's sanctioned clear (harmonic-forge#1691).")
    sub = parser.add_subparsers(dest="command", required=True)
    clear_p = sub.add_parser("clear", help="clear a record the issue shows is stale")
    clear_p.add_argument("--key", required=True,
                         help="owner/repo#N, or repo#N for a repo in the prefix table")
    clear_p.add_argument("--reason", required=True, choices=CLEAR_REASONS)
    clear_p.add_argument("--operator-said", default=None,
                         help="--reason unreadable only: the operator's words, quoted")
    args = parser.parse_args(argv)
    code, message = clear(args.key, args.reason, args.operator_said)
    print(message, file=sys.stdout if code == 0 else sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
