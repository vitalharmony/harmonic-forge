#!/usr/bin/env python3
"""One log line each time a code check asks or refuses (harmonic-forge#2283).

`check_file_size.py`, `check_imports.py`, `check_bypasses.py` and
`check_copies.py` each call `record()` at most once a run. A line holds which
check, which repo, when, and the outcome. It never holds code, and it never
enters a repo.

- `CODE_CHECK_LOG` names a file: the line is appended there as JSON. CI sets it
  and uploads the file, and `tools/telemetry/check_log_fetch.py` brings the line
  back to the telemetry store.
- In GitHub Actions without that file: nothing is stored, and one line says so.
- Anywhere else: the line goes to the telemetry store as an event.

A line that cannot be written is reported on stderr and never changes the
check's answer.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

LOG_ENV = "CODE_CHECK_LOG"
SOURCE = "code-check"
CHECKS = ("file-size", "imports", "bypasses", "copies")
OUTCOMES = ("asked", "refused")
FIELDS = ("check", "repo", "date", "outcome")
_TOOLS = Path(__file__).resolve().parents[1]


def _reach(folder: str) -> None:
    if str(_TOOLS / folder) not in sys.path:
        sys.path.append(str(_TOOLS / folder))


def repo_name(root: Path) -> str:
    """`owner/name`, or `unresolved`. The checkout's path is never used: a CI
    checkout and a scratch clone sit at paths no registry names."""
    named = os.environ.get("GITHUB_REPOSITORY")
    if named:
        return named.lower()
    _reach("hooks")
    import check_receipt

    origin = subprocess.run(["git", "-C", str(root), "remote", "get-url", "origin"],
                            capture_output=True, text=True, check=False)
    slug = check_receipt.repo_slug(origin.stdout)
    return slug.replace("__", "/", 1) if slug else "unresolved"


def event(line: dict[str, str], subject: str) -> dict:
    """The telemetry event for one line."""
    _reach("telemetry")
    import archive

    origin = archive.origin_for_repo(line["repo"])
    return {"ts": line["date"], "source": SOURCE, "account": origin.account, "org": origin.org,
            "repo": line["repo"], "event_type": f"check.{line['outcome']}", "subject_kind": "check",
            "subject_id": subject, "validated": True, "extractor_version": "check-log-1",
            "attrs": {"check": line["check"], "outcome": line["outcome"]}}


def record(check: str, root: Path, outcome: str) -> None:
    try:
        log = os.environ.get(LOG_ENV)
        if not log and os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"[{check}] not logged: {LOG_ENV} is not set in this workflow", file=sys.stderr)
            return
        line = {"check": check, "repo": repo_name(root),
                "date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "outcome": outcome}
        if log:
            with open(log, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(line) + "\n")
            return
        _reach("telemetry")
        import emit

        for _, _, reason in emit.emit([event(line, check)])["rejected"]:
            print(f"[{check}] not logged: {reason}", file=sys.stderr)
    except Exception as exc:  # the log never changes a check's answer
        print(f"[{check}] not logged: {type(exc).__name__}: {exc}", file=sys.stderr)
