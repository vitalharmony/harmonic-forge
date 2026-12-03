#!/usr/bin/env python3
"""Sticky-wicket convergence report (harmonic-forge#1735 AC5).

Derive only: reads the sticky-wicket events `sticky_events.py` writes (the
extractor's thread pass and its per-extraction snapshot marker) from the store
into an in-memory DuckDB and runs `views/s1_sticky_convergence.sql`. It writes nothing.

    python3 tools/telemetry/sticky_report.py [--store DIR] [--repo OWNER/NAME]
                                             [--split-at <sha>]

`--split-at` resolves the commit's time with `git show -s --format=%cI` and
labels each row `before` or `after` it, for the breaker changes' before/after.
No mise task (R-0370: this issue touches one high-blast surface).
"""
from __future__ import annotations

import argparse
import datetime
import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import emit  # noqa: E402

INSTALL_HINT = "pip install --user duckdb==1.5.6"
VIEW = HERE / "views" / "s1_sticky_convergence.sql"
EVENT_TYPES = ("sticky.round", "sticky.due", "sticky.invoked", "sticky.verdict", "sticky.snapshot")
COLUMNS = ("event_type", "source", "repo", "issue", "ts", "version_n", "suffix", "comment_id",
           "round_kind", "is_pass", "invocation_n", "verdict", "round_count_at_invocation",
           "snapshot", "extracted_at")
DDL = ("event_type VARCHAR, source VARCHAR, repo VARCHAR, issue BIGINT, ts VARCHAR, version_n BIGINT, "
       "suffix VARCHAR, comment_id BIGINT, round_kind VARCHAR, is_pass BOOLEAN, invocation_n BIGINT, "
       "verdict VARCHAR, round_count_at_invocation BIGINT, snapshot VARCHAR, extracted_at VARCHAR")
_VERSION_N = re.compile(r"(\d+)$")


def _int(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _row(event: dict) -> tuple:
    attrs = event.get("attrs") if isinstance(event.get("attrs"), dict) else {}
    found = _VERSION_N.search(str(event.get("extractor_version") or ""))
    subject = str(event.get("subject_id") or "")
    return (event.get("event_type"), event.get("source"), event.get("repo"), _int(event.get("issue")),
            event.get("ts"), int(found.group(1)) if found else 0,
            subject.rsplit("/", 1)[-1] if "/" in subject else subject,
            _int(attrs.get("comment_id")), attrs.get("round_kind"),
            attrs.get("is_pass") if isinstance(attrs.get("is_pass"), bool) else None,
            _int(attrs.get("invocation_n")), attrs.get("verdict"),
            _int(attrs.get("round_count_at_invocation")),
            attrs.get("snapshot") if isinstance(attrs.get("snapshot"), str) else None,
            attrs.get("extracted_at") if isinstance(attrs.get("extracted_at"), str) else None)


def read_events(store: Path, repo: str | None = None) -> tuple[list[tuple], int]:
    """`(rows, malformed)` from `<store>/events/**/*.jsonl`, sticky events only."""
    rows, malformed = [], 0
    root = store / "events"
    for path in sorted(root.rglob("*.jsonl")) if root.is_dir() else []:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except ValueError:
                event = None
            if not isinstance(event, dict):
                malformed += 1
                continue
            if event.get("event_type") not in EVENT_TYPES:
                continue
            if repo and event.get("repo") != repo:
                continue
            rows.append(_row(event))
    return rows, malformed


def commit_time(sha: str, cwd: Path | None = None) -> str:
    """The commit's instant in UTC (`...Z`), the form every event ts has, so the
    view's naive TIMESTAMP comparison never drops a committer's offset
    (pass-1 finding)."""
    result = subprocess.run(["git", "show", "-s", "--format=%ct", sha], capture_output=True,
                            text=True, cwd=cwd, check=False)
    if result.returncode != 0 or not result.stdout.strip().isdigit():
        raise SystemExit(f"sticky-report: cannot resolve --split-at {sha}: {result.stderr.strip()}")
    stamp = datetime.datetime.fromtimestamp(int(result.stdout.strip()), tz=datetime.timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def derive(rows: list[tuple], split_ts: str | None = None) -> dict[str, tuple[list[str], list[tuple]]]:
    import duckdb

    con = duckdb.connect(":memory:")
    con.execute(f"CREATE TABLE events ({DDL})")
    if rows:
        con.executemany(f"INSERT INTO events VALUES ({', '.join('?' * len(COLUMNS))})", rows)
    con.execute("CREATE TABLE split (ts VARCHAR)")
    con.execute("INSERT INTO split VALUES (?)", [split_ts])
    con.execute(VIEW.read_text(encoding="utf-8"))
    out = {}
    for name, order in (("s1_sticky_convergence", "repo, issue"),
                        ("s1_sticky_invocations", "repo, issue, invocation_n")):
        cursor = con.execute(f"SELECT * FROM {name} ORDER BY {order}")
        out[name] = ([d[0] for d in cursor.description], cursor.fetchall())
    con.close()
    return out


def _table(columns: list[str], rows: list[tuple]) -> list[str]:
    if not rows:
        return ["No rows."]
    lines = ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    lines += ["| " + " | ".join("" if v is None else str(v) for v in row) + " |" for row in rows]
    return lines


def render(results: dict, malformed: int, split: str | None) -> str:
    out = ["# Sticky-wicket convergence (harmonic-forge#1735)", "",
           f"{malformed} malformed store line(s) skipped."
           + (f" Split at {split}." if split else ""), "", "## Per issue", ""]
    out += _table(*results["s1_sticky_convergence"])
    out += ["", "## Per invocation", ""]
    out += _table(*results["s1_sticky_invocations"])
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--store", type=Path, default=None, help="telemetry store (default: emit.store_root())")
    parser.add_argument("--repo", help="keep one repo's rows")
    parser.add_argument("--split-at", help="a commit SHA; rows are labelled before/after its commit time")
    parser.add_argument("--json", action="store_true", help="print the rows as JSON")
    args = parser.parse_args(argv)
    try:
        import duckdb  # noqa: F401
    except ImportError:
        print(f"sticky-report: duckdb not installed; run: {INSTALL_HINT}", file=sys.stderr)
        return 2
    split = commit_time(args.split_at) if args.split_at else None
    rows, malformed = read_events(args.store or emit.store_root(), args.repo)
    results = derive(rows, split)
    if args.json:
        print(json.dumps({k: [dict(zip(c, r)) for r in rs] for k, (c, rs) in results.items()},
                         default=str, indent=2))
    else:
        print(render(results, malformed, split), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
