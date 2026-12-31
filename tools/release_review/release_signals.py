"""What a release's work and its code checks left in the telemetry store (harmonic-forge#2285).

Every number here is a signal, not proof. The range is the one `measure.reviews`
gets: after `start` and up to `end`.

How far the store was collected is the thread collector's own watermark for the
repo. It covers gates, labels and check logs, and moves only after a run that
worked. The newest stored event would be the wrong sign: a quiet repo has old
events and a fresh watermark.

The collector skips an issue that has no comments, so a bug nobody commented on is
not in `bugs_filed`.

A check that catches nothing in three releases goes to the operator, to keep or
drop. Security checks are exempt from that, and none of the four checks in
`check_log.CHECKS` is one, so nothing is left out here.
"""
from __future__ import annotations

import datetime
import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import measure  # it puts tools/rules and tools/telemetry on the path
import check_file_size as size
import check_log
import emit
import thread_extract_job

GATES, LABELS = "gh-thread", "gh-timeline"
#: harmonic-forge#2284's commit, eafd6cc8: before it the check log did not hold all four checks.
CHECK_LOG_BEGINS = datetime.datetime.fromisoformat("2026-12-30T16:16:33-08:00")


class Unread(Exception):
    """The store cannot answer; the message says why."""


@dataclass
class Range:
    repo: str
    start: datetime.datetime
    end: datetime.datetime

    def holds(self, when: datetime.datetime) -> bool:
        return self.start < when <= self.end


def _events(source: str, repo: str) -> Iterator[tuple[datetime.datetime, dict]]:
    """Every stored event of one source for one repo, whenever it happened."""
    root = emit.store_root() / "events"
    parts = sorted(root.glob(f"*/*/{source}/*.jsonl"))
    if not parts and (source != check_log.SOURCE or not root.is_dir()):  # no catch yet is a result
        raise Unread(f"the store holds no {source} events")
    for part in parts:
        try:
            stored = [json.loads(line) for line in part.read_text(encoding="utf-8").splitlines() if line.strip()]
            mine = [(measure.parse_time(event["ts"]), event) for event in stored
                    if (event["repo"] or "").lower() == repo.lower()]
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise Unread(f"{source} events {part}: {type(exc).__name__}: {exc}") from None
        if any(when is None for when, _ in mine):
            raise Unread(f"{source} events {part}: a time that does not read")
        yield from mine


def _collected(span: Range) -> datetime.datetime:
    """How far the store was collected for this repo."""
    mark = thread_extract_job.read_watermark(thread_extract_job.watermark_path(span.repo.lower()))
    if mark is None:
        raise Unread("the thread collector has no watermark for this repo")
    if mark <= span.start:
        raise Unread(f"the thread collector last ran on {mark.isoformat()}, not after this range's start")
    return mark


def _firsts(source: str, repo: str, wanted: dict[str, str | None]) -> dict[int, tuple[datetime.datetime, str]]:
    """Each issue's first event ever of a `wanted` type, given as `{type: label or None}`."""
    found: dict[int, tuple[datetime.datetime, str]] = {}
    for when, event in _events(source, repo):
        kind = event.get("event_type")
        if kind not in wanted or wanted[kind] not in (None, (event.get("attrs") or {}).get("label")):
            continue
        issue = event.get("issue")
        if issue is not None and (issue not in found or when < found[issue][0]):
            found[issue] = (when, kind)
    return found


def work(span: Range) -> list[dict]:
    """The issues first gated in the range, how many of those failed, and the bugs filed in it."""
    names = ("first_gates", "failed_first_time", "bugs_filed")
    try:
        mark = _collected(span)
        gates = [kind for when, kind in _firsts(GATES, span.repo, {"gate.pass": None, "gate.fail": None}).values()
                 if span.holds(when)]
        bugs = [when for when, _ in _firsts(LABELS, span.repo, {"label.added": "bug"}).values() if span.holds(when)]
        found: dict = dict(zip(names, (len(gates), gates.count("gate.fail"), len(bugs))))
        if mark < span.end:
            found["collected_through"] = mark.isoformat()
    except Unread as exc:
        found = {name: measure.unavailable(str(exc)) for name in names}
    return [measure.row("work", span.repo, span.repo, found)]


def _runs(root: Path, commit: str) -> str:
    """The lines of the repo's mise.toml at `commit` that are not comments."""
    done = size.git(root, "show", f"{commit}:mise.toml")
    if done.returncode:
        raise Unread(f"{commit[:12]} has no mise.toml, so it names no check")
    return "\n".join(line for line in done.stdout.decode("utf-8", "replace").splitlines()
                     if not line.lstrip().startswith("#"))


def _caught(name: str, span: Range, root: Path, commit: str) -> int:
    script = f"check_{name.replace('-', '_')}.py"
    if script not in _runs(root, commit):
        raise Unread(f"the repo's mise.toml does not name {script}")
    if span.start < CHECK_LOG_BEGINS:
        raise Unread(f"the check log begins on {CHECK_LOG_BEGINS.isoformat()}, after this range's start")
    mark = _collected(span)
    caught = sum(span.holds(when) and (event.get("attrs") or {}).get("check") == name
                 for when, event in _events(check_log.SOURCE, span.repo))
    if not caught and mark < span.end:
        raise Unread(f"none so far, and the thread collector last ran on {mark.isoformat()}, "
                     "before this range's end")
    return caught


def checks(span: Range, root: Path, commit: str, earlier: dict[str, dict], new_release: bool) -> list[dict]:
    """What each check caught, and for how many releases in a row it caught nothing.
    `new_release`: this run names a release of the repo that is higher than every recorded one."""
    rows = []
    for name in check_log.CHECKS:
        before = earlier.get(f"check:{span.repo}:{name}")
        quiet = before["measurements"].get("quiet_releases", 0) if before else 0
        try:
            caught: int | dict = _caught(name, span, root, commit)
        except Unread as exc:
            caught = measure.unavailable(str(exc))
        if caught == 0:
            quiet += new_release
        elif isinstance(caught, int):
            quiet = 0
        rows.append(measure.row("check", f"{span.repo}:{name}", span.repo,
                                {"caught": caught, "quiet_releases": quiet}))
    return rows
