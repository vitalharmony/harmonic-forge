#!/usr/bin/env python3
"""Report the state and next actor for issues from their live GitHub threads.

The caller names issues or supplies a bounded-scan snapshot. This command
reads neither board Tier, blocked-by links, live sessions, nor local-only
lane state. The shared reader may maintain its response cache and budget.
JSON fields may be added in any release; removing or renaming a field requires
a minor release and an increase in format_version.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import UTC, datetime
from pathlib import Path

import gh_read
import lane_state

# REST costs 3 calls for an empty thread, 2 for 1–99 comments, and 6 for
# 100–199 comments. Eight such threads cost at most 48 calls (R-0242).
# Longer threads and reader fallback may take more calls.
MAX_ISSUES = 8
FORMAT_VERSION = 1


def positive_number(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("issue numbers must be positive")
    return number


def scan_slice(path: Path, repo: str, after: int) -> tuple[list[int], str, bool, bool]:
    """Return the slice, listing time, whether more remain and truncation flag."""
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        if snapshot["repo"].lower() != repo.lower():
            raise ValueError("scan file names another repo")
        if snapshot["scope"] == "open-prs":
            raise ValueError("scan file lists pull requests only")
        fetched_at = snapshot["fetched_at"]
        if type(fetched_at) not in (int, float) or not math.isfinite(fetched_at):
            raise ValueError("scan fetched_at must be a number")
        listed_at = datetime.fromtimestamp(fetched_at, UTC).isoformat()
        numbers = set()
        for page in snapshot["pages"]:
            for item in page["items"]:
                number = item["number"]
                if type(number) is not int or number < 1:
                    raise ValueError("scan items must have positive whole-number numbers")
                numbers.add(number)
        remaining = sorted(number for number in numbers if number > after)
        truncated = snapshot["truncated"]
        if type(truncated) is not bool:
            raise ValueError("scan truncated must be a boolean")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
        raise ValueError(f"refused scan file {path}: {exc}") from exc
    return remaining[:MAX_ISSUES], listed_at, len(remaining) > MAX_ISSUES, truncated


def issue_record(repo: str, number: int) -> dict | None:
    """Return a record, or None if the number denotes a pull request."""
    record = {"number": number, "unreadable": False, "state": None,
              "substate": None, "owner": None, "owes": None, "next_lane": None}
    try:
        answer = gh_read.thread(repo, number)
    except Exception as exc:
        print(f"#{number} unreadable: {type(exc).__name__}: {exc}", file=sys.stderr)
        record["unreadable"] = True
        return record
    if "/pull/" in answer.issue["html_url"]:
        return None
    if answer.issue["state"] == "closed":
        key, subkey = lane_state.KEY_CLOSED, None
    else:
        # This command reads the thread without a board lookup. Supply a Tier
        # placeholder to classify the thread without the board-only blocker.
        state = lane_state.classify({"comments": answer.comments,
                                     "fields": {"Tier": "unknown"}}, [])
        key, subkey = state.key, state.subkey
    vocabulary = lane_state.VOCABULARY[subkey or key]
    record.update(state=key, substate=subkey, owner=vocabulary.owner,
                  owes=vocabulary.owes, next_lane=vocabulary.next_lane)
    return record


def text_line(record: dict) -> str:
    prefix = f"#{record['number']}"
    if record["unreadable"]:
        return f"{prefix} unreadable"
    state = record["state"]
    if record["substate"]:
        state += f" {record['substate']}"
    if record["owner"] is None:
        return f"{prefix} {state}: nothing owed"
    line = f"{prefix} {state}: {record['owner']} owes {record['owes']}"
    if record["next_lane"]:
        line += f", then {record['next_lane']}"
    return line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repo", required=True)
    parser.add_argument("numbers", nargs="*", type=positive_number)
    parser.add_argument("--scan-file", type=Path)
    parser.add_argument("--after", type=positive_number)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if bool(args.numbers) == bool(args.scan_file):
        parser.error("supply issue numbers or --scan-file")
    if args.after is not None and args.scan_file is None:
        parser.error("--after requires --scan-file")
    if len(args.numbers) > MAX_ISSUES:
        parser.error(f"name at most {MAX_ISSUES} issues")

    listed_at, more, truncated = None, False, False
    numbers = list(dict.fromkeys(args.numbers))
    if args.scan_file:
        try:
            numbers, listed_at, more, truncated = scan_slice(
                args.scan_file, args.repo, args.after or 0)
        except ValueError as exc:
            parser.error(str(exc))

    records = []
    for number in numbers:
        record = issue_record(args.repo, number)
        if record is None:
            if args.scan_file is None:
                parser.error(f"#{number} is a pull request")
            continue
        records.append(record)

    if truncated:
        print("scan snapshot was truncated", file=sys.stderr)
    if more:
        print(f"more issues remain; continue with --after {numbers[-1]}", file=sys.stderr)
    if args.json:
        print(json.dumps({"format_version": FORMAT_VERSION, "repo": args.repo,
                          "listed_at": listed_at, "complete": not (more or truncated),
                          "issues": records}))
    else:
        for record in records:
            print(text_line(record))
    return int(any(record["unreadable"] for record in records))


if __name__ == "__main__":
    raise SystemExit(main())
