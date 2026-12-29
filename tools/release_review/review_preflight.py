"""The release review's preflight: eight read-only conditions, one table (harmonic-forge#1788).

Every condition is checked even after a failure. Nothing is written, and the
runner never scans: a missing snapshot prints the command that makes one.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import ledger
import measure

for _name in ("gh", "hooks", "models"):
    sys.path.insert(0, str(measure.FORGE / "tools" / _name))
import bounded_scan  # noqa: E402
import resolve_model  # noqa: E402
import scan_grant  # noqa: E402

SCOPE = "open-issues"
AGENT_CAP = 5
TELEMETRY_MAX_AGE = datetime.timedelta(hours=24)
CROSS_FAMILY = Path("tools") / "lane" / "cross_family_call.sh"
_EVENT_TIME = re.compile(r'"ts": ?"([^"]+)"')


class Failed(Exception):
    """One condition that does not hold; the message says what to do."""


@dataclass
class Facts:
    """What the conditions read. `boundary` holds the resolver's message when
    it could not settle the range."""
    repos: list[tuple[str, Path]]
    root: Path
    out: Path
    family: str
    agents: int
    now: datetime.datetime
    boundary: str
    boundary_failed: bool


def _scan(facts: Facts) -> str:
    problems = []
    session = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    letters = {slug: letter for letter, slug in scan_grant.REPOS.items()}
    for repo, _ in facts.repos:
        letter = letters.get(repo)
        if letter is None:
            problems.append(f"{repo} has no repo letter, so it cannot be scanned")
            continue
        command = f"python3 tools/gh/bounded_scan.py --repo {letter} --scope {SCOPE}"
        if scan_grant.live(repo, SCOPE, session) is None:
            problems.append(f"no live grant for {repo}: the operator types "
                            f"`SCAN {letter} {SCOPE}: <reason>`, then run `{command}`")
            continue
        try:
            snapshot = json.loads(bounded_scan.snapshot_path(repo, SCOPE).read_text(encoding="utf-8"))
            age = facts.now.timestamp() - snapshot["fetched_at"]
            if age >= bounded_scan.STALE_SECONDS:
                problems.append(f"{repo}'s snapshot is {int(age // 60)} minutes old: run `{command}`")
            elif snapshot["truncated"]:
                problems.append(f"{repo}'s snapshot is cut short: run `{command} --max-pages <more>`")
            elif not any(page["items"] for page in snapshot["pages"]):
                problems.append(f"{repo}'s snapshot holds no issues: run `{command}`")
        except (OSError, ValueError, KeyError, TypeError):
            problems.append(f"no readable snapshot of {repo}: run `{command}`")
    if problems:
        raise Failed("; ".join(problems))
    return "a live grant and a fresh, complete snapshot for each repo"


def _range(facts: Facts) -> str:
    if facts.boundary_failed:
        raise Failed(facts.boundary)
    return facts.boundary


def existing_parent(path: Path) -> Path:
    while not path.exists():
        path = path.parent
    return path


def _filesystem(facts: Facts) -> str:
    home = existing_parent(facts.root)
    for repo, source in facts.repos:
        if home.stat().st_dev != source.stat().st_dev:
            raise Failed(f"{facts.root} and {repo}'s checkout are on different filesystems")
    return f"{facts.root} is on the checkouts' filesystem"


def _model(facts: Facts) -> str:
    if resolve_model.FAMILIES.get(facts.family) != "claude":
        raise Failed(f"--family {facts.family!r} is not a Claude model family")
    done = measure.run(["claude", "--version"])
    if done.returncode:
        raise Failed(f"claude --version exited {done.returncode}: {done.stderr.strip()}")
    return f"{done.stdout.strip()}, family {facts.family} is {resolve_model.resolve(facts.family)}"


def _cross_family(facts: Facts) -> str:
    helper = measure.FORGE / CROSS_FAMILY
    if not os.access(helper, os.X_OK):
        raise Failed(f"{helper} is not executable")
    done = measure.run(["codex", "--version"])
    if done.returncode:
        raise Failed(f"codex --version exited {done.returncode}: {done.stderr.strip()}")
    return f"{done.stdout.strip()}, {CROSS_FAMILY.name} is executable"


def _telemetry(facts: Facts) -> str:
    newest = None
    folders = (measure.emit.store_root() / "events").glob("*/*/llm-usage")
    for part in (max(parts) for folder in folders if (parts := list(folder.glob("*.jsonl")))):
        for found in _EVENT_TIME.finditer(part.read_text(encoding="utf-8", errors="replace")):
            when = measure.parse_time(found.group(1))
            newest = max(filter(None, (newest, when)), default=None)
    if newest is None:
        raise Failed("the telemetry store holds no llm-usage event")
    if facts.now - newest > TELEMETRY_MAX_AGE:
        raise Failed(f"the newest llm-usage event is from {newest.isoformat()}")
    return f"newest llm-usage event {newest.isoformat()}"


def _output(facts: Facts) -> str:
    for name in (ledger.LEDGER, ledger.DIFF):
        if (facts.out / name).exists():
            raise Failed(f"{facts.out / name} already exists")
    return f"{facts.out} holds no review"


def _agents(facts: Facts) -> str:
    if not 0 <= facts.agents <= AGENT_CAP:
        raise Failed(f"--agents {facts.agents} is outside 0 to {AGENT_CAP}")
    return f"{facts.agents} of at most {AGENT_CAP}"


CONDITIONS: list[tuple[str, Callable[[Facts], str]]] = [
    ("open-issues snapshot", _scan), ("range and earlier ledgers", _range),
    ("filesystem", _filesystem), ("model", _model), ("cross-family", _cross_family),
    ("telemetry", _telemetry), ("output folder", _output), ("agent count", _agents)]


def table(facts: Facts) -> tuple[list[str], bool]:
    """Every condition's line, and whether all of them hold."""
    lines, passed = ["| Condition | Result | Detail |", "|---|---|---|"], True
    for name, condition in CONDITIONS:
        try:
            result, detail = "PASS", condition(facts)
        except Failed as exc:
            result, detail, passed = "FAIL", str(exc), False
        lines.append(f"| {name} | {result} | {detail} |")
    return lines, passed
