"""The one JSON line each posting tool prints per outcome (harmonic-forge#2183).

`l1_post.py`, `post_lane_discussion.py` (`lane-comment`) and `l2_post.py post` print
it on standard output, after the sentence a person reads. A program reads the line
that starts with `{"result":`. The keys, always all of them and in this order, `null`
where there is no value:

    result       posted, refused, dry-run-clean or unconfirmed
    tool         l1-post, lane-comment or l2-post
    repo         what was asked for; `null` when the arguments were not accepted
    issue        the same
    kind         the same; for `ae-and-sweep`, the half being posted
    comment_id   the comment, for `posted` only
    url          the same
    body_sha256  the same: the hash of the whole text that was sent
    exit         the exit code; 0 for `posted` and `dry-run-clean`
    reason       for `refused` and `unconfirmed`: why, at most 300 characters

A key may be added in any release, and removed or renamed only in a minor one.

`refused` means this comment was not sent. `unconfirmed` means the request to create
it was started and success was not confirmed, so it may be on the issue: look there
before posting again. No line at all means the tool was stopped; look there too.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys

from _dry_run_failures import _Tee

REASON_MAX = 300

_tool = _repo = _issue = _kind = None
_body_sha256: str | None = None
_sending = _reported = False


def bind(tool: str | None, repo: str | None = None, issue: int | None = None,
         kind: str | None = None) -> None:
    """Start a new post, clearing the state of the one before it."""
    global _tool, _repo, _issue, _kind, _body_sha256, _sending, _reported
    _tool, _repo, _issue, _kind = tool, repo, issue, kind
    _body_sha256, _sending, _reported = None, False, False


def sending(body: str) -> None:
    """Call immediately before the request that creates the comment."""
    global _body_sha256, _sending
    _body_sha256, _sending = hashlib.sha256(body.encode()).hexdigest(), True


def posted(comment_id: int | None, url: str | None) -> None:
    _report("posted", 0, comment_id=comment_id, url=url, body_sha256=_body_sha256)


def dry_run_clean() -> None:
    _report("dry-run-clean", 0)


def _report(result: str, code: int, *, comment_id: int | None = None, url: str | None = None,
            body_sha256: str | None = None, reason: str | None = None) -> None:
    global _reported
    _reported = True
    _print_line(json.dumps({
        "result": result, "tool": _tool, "repo": _repo, "issue": _issue, "kind": _kind,
        "comment_id": comment_id, "url": url, "body_sha256": body_sha256,
        "exit": code, "reason": reason}))


def _print_line(line: str) -> None:
    """Never raises, and never changes the exit code: text left in a buffer that
    cannot be written would turn it into 120 when Python shuts down."""
    try:
        sys.stdout.flush()  # what the tool itself printed keeps its own fate
    except Exception:
        return
    try:
        print(line, flush=True)
    except Exception:
        try:
            null = os.open(os.devnull, os.O_WRONLY)
            os.dup2(null, sys.stdout.fileno())
            os.close(null)
        except Exception:
            pass


def _failed(code: int, text: str) -> None:
    if not _reported:  # a failure after `posted` must never look like a refusal
        _report("unconfirmed" if _sending else "refused", code,
                reason=text.strip()[:REASON_MAX] or None)


def _last_line(text: str) -> str:
    return next((line for line in reversed(text.splitlines()) if line.strip()), "")


def run(tool: str, main):
    """Return `main()`; on a failure print the current post's line, then let the same
    exit go on."""
    bind(tool)
    tee = _Tee(sys.stderr)
    sys.stderr = tee
    try:
        code = main()
        if code:
            _failed(code, _last_line(tee.tail))
        return code
    except SystemExit as exc:
        if isinstance(exc.code, int):
            if exc.code:
                _failed(exc.code, _last_line(tee.tail))
        elif exc.code is not None:
            _failed(1, str(exc.code))
        raise
    except BaseException as exc:
        _failed(1, f"{type(exc).__name__}: {exc}")
        raise
    finally:
        sys.stderr = tee._real
