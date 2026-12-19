"""Transcript loading, row segmentation and model attribution for the Code Mode
acceptance table (harmonic-forge#1644).

The backstop and background rows' model attribution is `scan_turn` from
`tools/hooks/tier_model_stop_backstop.py`, imported, not copied, so the table
measures the scanner the backstop really runs.
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOOKS_DIR = HERE.parents[1] / "hooks"
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))
import tier_model_stop_backstop as backstop  # noqa: E402

MARKER_RE = re.compile(r"\[f1644-row:([a-z0-9_]+)\]")


def load_jsonl(path: Path) -> list[dict]:
    """Every JSON object line of `path`; a bad line is skipped, a missing file is []."""
    records: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return records
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


def _prompt_text(record: dict) -> str | None:
    """A driver prompt's text: a non-meta user record's string or text blocks,
    or a blocked prompt's system record. None for anything else."""
    if record.get("type") == "user" and not record.get("isMeta"):
        content = (record.get("message") or {}).get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list) and content and all(
                isinstance(b, dict) and b.get("type") == "text" for b in content):
            return "\n".join(str(b.get("text") or "") for b in content)
        return None
    if record.get("type") == "system" and isinstance(record.get("promptSubmitEnding"), dict):
        return str(record.get("content") or "")
    return None


def segment(records: list[dict]) -> dict[str, list[dict]]:
    """Records grouped by the row whose marked prompt precedes them. A row's
    segment starts at its prompt record and runs to the next marked prompt.
    Only a user (or blocked-prompt system) record can open a segment, so a
    Code Mode `poll_events` attachment, which lands after the REPL's
    `(dispatched #N)` result and before the next prompt, stays with the row
    whose script it settles (`deny_shapes.poll_refusals`)."""
    rows: dict[str, list[dict]] = {}
    current: str | None = None
    for record in records:
        text = _prompt_text(record)
        if text is not None:
            match = MARKER_RE.search(text)
            if match:
                current = match.group(1)
        if current is not None:
            rows.setdefault(current, []).append(record)
    return rows


def _slices(records: list[dict]) -> list[list[dict]]:
    """The transcript cut just before each turn start, and whole: scan_turn
    reads one turn from a file's end, so each cut shows it one turn."""
    cuts = [i for i, r in enumerate(records) if i and backstop._is_turn_start(r)]
    return [records[:i] for i in cuts] + [records]


def scan_cuts(records: list[dict], with_receipts: bool = False) -> list[tuple]:
    """`scan_turn` over every cut: `(calls, truncated[, receipts])` per cut."""
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        for index, part in enumerate(_slices(records)):
            path = Path(tmp) / f"cut{index}.jsonl"
            path.write_text("".join(json.dumps(r) + "\n" for r in part), encoding="utf-8")
            results.append(backstop.scan_turn(str(path), with_receipts=with_receipts))
    return results


def attribute(records: list[dict], token: str) -> str | None:
    """The model scan_turn first attributes to a Bash call naming `token`."""
    for calls, _truncated in scan_cuts(records):
        for command, model, _tool_id in calls:
            if token in command:
                return model
    return None


def turn_start_shaped(records: list[dict]) -> int:
    """String-content user records that scan_turn would read as a turn start
    but the driver never sent: no row marker, not a slash command echo."""
    count = 0
    for record in records:
        if not backstop._is_turn_start(record):
            continue
        text = _prompt_text(record) or ""
        if MARKER_RE.search(text) or "<command-name>" in text or "<local-command" in text:
            continue
        count += 1
    return count
