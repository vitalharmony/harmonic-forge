#!/usr/bin/env python3
"""SessionStart notice at 80% temp-dir inode or space use (harmonic-forge#1656).

`statvfs` the real temp dir and `~/.cache/claude-tmp`. When any target is at
80% or more of its inodes or space, one line names the fullest such target and
the reaper's newest log line (harmonic-forge#1653): its top consumer, or why
that line cannot be trusted (stale or malformed), or the reason the run was
blind. Below 80% on every target, nothing is read and nothing is printed.

Read-only, no subprocess and no network. Any error prints nothing: a
SessionStart hook never fails a session start over a reporting feature.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lane"))
import tmp_sweep  # noqa: E402

THRESHOLD = 80
STALE_AFTER = timedelta(hours=2)
BLIND_MAX = 200
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f  ]")


def targets() -> list[Path]:
    """The real temp dir (never `tempfile.gettempdir()`), then the Claude temp root if present."""
    found = [Path(os.environ.get(tmp_sweep.REAL_TMPDIR_ENV) or os.environ.get("TMPDIR") or "/tmp")]
    claude = tmp_sweep.claude_tmp_root()
    if claude.is_dir():
        found.append(claude)
    return found


def _pct(used: int, total: int) -> int | None:
    return None if total <= 0 else (used * 100) // total


def usage(path: Path) -> tuple[int | None, int | None, bool]:
    """(inode %, space %, at or over the threshold). Integer arithmetic only:
    over when `used * 100 >= total * 80`. No inode figure when `f_files` is 0
    (a filesystem with dynamic inodes)."""
    vfs = os.statvfs(path)
    over = False
    inode = None
    if vfs.f_files > 0:
        used = vfs.f_files - vfs.f_favail
        inode = _pct(used, vfs.f_files)
        over = used * 100 >= vfs.f_files * THRESHOLD
    space = None
    if vfs.f_blocks > 0:
        used = vfs.f_blocks - vfs.f_bavail
        space = _pct(used, vfs.f_blocks)
        over = over or used * 100 >= vfs.f_blocks * THRESHOLD
    return inode, space, over


def _stale(ts: object) -> str:
    # The log is free text any local process can shape (a /tmp entry's name
    # becomes a top path): every log string is cleaned and capped like
    # `blind`, so the notice stays one line (harmonic-forge#1656 pass 1 S1).
    since = _CONTROL.sub(" ", ts)[:BLIND_MAX] if isinstance(ts, str) and ts else "never"
    return f"reaper log stale since {since}"


def consumer(log: Path, now: datetime) -> str | None:
    """The consumer text for the newest log line, or None when the log could
    not be read for a reason other than its absence (print nothing)."""
    try:
        data = log.read_bytes()
    except FileNotFoundError:
        return _stale(None)
    except OSError:
        return None
    lines = data.decode("utf-8", errors="replace").splitlines()
    if lines and not data.endswith(b"\n"):
        # tmp_sweep appends each record with its newline in one write: a last
        # line without one is an append in progress, never a record
        # (harmonic-forge#1656 pass 1 S3).
        lines.pop()
    last = next((line for line in reversed(lines) if line.strip()), None)
    if last is None:
        return _stale(None)
    try:
        record = json.loads(last)
    except ValueError:
        return _stale(None)
    if not isinstance(record, dict):
        return _stale(None)
    ts, top = record.get("ts"), record.get("top")
    try:
        when = datetime.fromisoformat(ts) if isinstance(ts, str) else None
    except ValueError:
        when = None
    if when is None or when.utcoffset() is None or not isinstance(top, list):
        return _stale(ts)
    if now - when > STALE_AFTER:
        return _stale(ts)
    blind = record.get("blind")
    if blind is not None and not isinstance(blind, str):
        return _stale(ts)  # malformed: the same stale text (handoff amendment)
    if blind:
        return f"reaper blind: {_CONTROL.sub(' ', blind)[:BLIND_MAX]}"
    if not top or not isinstance(top[0], list) or len(top[0]) != 2:
        return _stale(ts)
    path, inodes = top[0]
    return f"{_CONTROL.sub(' ', str(path))[:BLIND_MAX]} ({_CONTROL.sub(' ', str(inodes))[:BLIND_MAX]} inodes)"


def notice(now: datetime | None = None) -> str:
    over = []
    for target in targets():
        inode, space, hot = usage(target)
        if hot:
            over.append((target, inode, space))
    if not over:
        return ""
    text = consumer(tmp_sweep.reap_log(), now or datetime.now(timezone.utc))
    if text is None:
        return ""
    target, inode, space = max(over, key=lambda item: max(item[1] or 0, item[2] or 0))
    parts = ([f"{inode}% inodes"] if inode is not None else []) + [f"{space}% space"]
    return f"[TMP] {target} at {', '.join(parts)}; top consumer: {text}."


def handle(now: datetime | None = None) -> dict:
    try:
        text = notice(now)
    except Exception:  # noqa: BLE001 - a reporting hook never fails a session start
        return {}
    if not text:
        return {}
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}


def main() -> int:
    try:
        sys.stdin.read()  # payload unused
    except Exception:  # noqa: BLE001
        pass
    out = handle()
    if out:
        print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
