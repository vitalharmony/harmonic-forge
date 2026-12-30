#!/usr/bin/env python3
"""Bring CI's code-check log lines back to the telemetry store (harmonic-forge#2283).

A check that asks or refuses in CI writes one line to a file, and the workflow
uploads that file as an artifact named `code-check-log`. The daily collector calls
`fetch()` for each repo, over the same window as its issues.

**What arrives is not trusted.** The repo is public, so a fork's run can upload an
artifact of any name: only a run whose head repository is this repository counts.
Even then a line is stored only when it is exactly the four fields, each with a
value that `check_log.py` can write.

A list that fails, a network error and a spent budget raise, so the collector's
watermark stays and the next run fetches again. One artifact that is gone, too
large or malformed is printed and skipped: raising there would hold the watermark
for good.
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

HERE = Path(__file__).resolve().parent
for _p in (str(HERE), str(HERE.parent / "gh"), str(HERE.parent / "rules"), str(HERE.parent / "settings")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import check_log
import emit
import gh_budget
import gh_scan_patterns
import instance

ARTIFACT = "code-check-log"
MAX_BYTES = 64 * 1024
_STATUS = re.compile(r"HTTP (\d{3})")


class Gone(RuntimeError):
    """GitHub answered 404 or 410 for one artifact."""


class Malformed(ValueError):
    """An artifact or a line that `check_log.py` did not write."""


def download(repo: str, artifact: int) -> bytes:
    """One artifact's zip. The collector's `rest_get` reads text, so it cannot."""
    account = gh_budget.account(gh_scan_patterns.NO_SLOT)
    left = gh_budget.read(account)["core"]
    if (os.environ.get("GH_SHIM_BACKGROUND") == "1" and left
            and left["remaining"] < gh_scan_patterns.BACKGROUND_FLOOR):
        raise RuntimeError(f"REST budget low: {left['remaining']} calls left, under the "
                           f"{gh_scan_patterns.BACKGROUND_FLOOR} kept for interactive work; resets "
                           f"{instance.local_time(datetime.fromtimestamp(left['reset'], timezone.utc))}")
    done = subprocess.run(["gh", "api", f"repos/{repo}/actions/artifacts/{artifact}/zip"],
                          capture_output=True, check=False, env={**os.environ, "GH_SHIM_CALLER": "extract_threads"})
    if done.returncode:
        said = done.stderr.decode("utf-8", "replace").strip()[:200]
        status = _STATUS.search(said)
        if status and status[1] in ("404", "410"):
            raise Gone(said)
        raise RuntimeError(f"gh api artifact {artifact} of {repo}: {said}")
    return done.stdout


def unpack(data: bytes) -> str:
    """The text of the one file in the zip."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.infolist()
            if len(names) != 1:
                raise Malformed(f"it holds {len(names)} files, not one")
            with archive.open(names[0]) as handle:  # read to the limit: the stated size can lie
                text = handle.read(MAX_BYTES + 1)
        if len(text) > MAX_BYTES:
            raise Malformed(f"it is over {MAX_BYTES} bytes unpacked")
        return text.decode("utf-8")
    except Malformed:
        raise
    except Exception as exc:  # zipfile raises many types for a bad zip, and only `data` is read here
        raise Malformed(f"it is not a readable zip: {type(exc).__name__}") from exc


def read_line(text: str, repo: str) -> dict[str, str]:
    try:
        line = json.loads(text)
    except (ValueError, RecursionError):
        raise Malformed("it is not JSON") from None
    if not isinstance(line, dict) or set(line) != set(check_log.FIELDS):
        raise Malformed("it does not have exactly the four fields")
    if not all(isinstance(value, str) for value in line.values()):
        raise Malformed("a field is not text")
    if line["check"] not in check_log.CHECKS or line["outcome"] not in check_log.OUTCOMES:
        raise Malformed("the check or the outcome is unknown")
    if line["repo"].lower() != repo.lower():
        raise Malformed("it names another repo")
    try:
        date = emit.normalize_ts(line["date"])
    except (emit.SchemaError, OverflowError):
        raise Malformed("the date is not valid") from None
    return {**line, "repo": repo, "date": date}


def _when(text: str) -> datetime:
    stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def wanted(pages: list[Any], since: Optional[str]) -> Iterator[tuple[int, int]]:
    """(artifact id, run id) of each artifact this repo's own runs uploaded in the window."""
    for item in (item for page in pages for item in page["artifacts"]):
        run = item.get("workflow_run") or {}
        own = run.get("repository_id") is not None and run.get("head_repository_id") == run["repository_id"]
        if (item.get("name") == ARTIFACT and own and not item.get("expired")
                and (since is None or _when(item["created_at"]) >= _when(since))):
            yield item["id"], run["id"]


def fetch(repo: str, get: Callable[[str], list[Any]], download: Callable[[str, int], bytes],
          since: Optional[str]) -> dict[str, int]:
    """Store every valid line; returns `emit()`'s counts, with `rejected` as a number."""
    events = []
    for artifact, run in wanted(get(f"repos/{repo}/actions/artifacts?name={ARTIFACT}&per_page=100"), since):
        try:
            rows = unpack(download(repo, artifact)).splitlines()
        except (Gone, Malformed) as exc:
            print(f"[check-log] {repo} artifact {artifact} skipped: {exc}", file=sys.stderr)
            continue
        for row in filter(str.strip, rows):
            try:
                line = read_line(row, repo)
            except Malformed as exc:
                print(f"[check-log] {repo} artifact {artifact}: a line skipped: {exc}", file=sys.stderr)
                continue
            events.append(check_log.event(line, f"{line['check']}:run-{run}"))
    counts = emit.emit(events)
    return {"written": counts["written"], "duplicate": counts["duplicate"], "rejected": len(counts["rejected"])}
