#!/usr/bin/env python3
"""Lane tick: the lane's own task-list entries that this lane owes (harmonic-forge#1477).

The belt's tick used to read only precheck telemetry, so a tick with no belt
event ended in silence even when the lane's own task list held work whose
blocker had cleared or a filing the lane owed. This scan makes that work part
of the tick: one `owed-own-queue <subject>` line per open entry whose
`metadata.owner` is this lane (`lane<LANE>`), nothing for any other owner, and
one `tick-scan: unparsed <subject>` line for an open entry with no or an
unknown owner. Ownership is a structured field the task-list hold hook
enforces at write (`tools/hooks/tasklist_hold.py`), never parsed from the
subject (sticky-wicket REFORGE: no subject grammar survived two preclose
passes). Every failure to read is named on one `tick-scan: …` line; the scan
never exits non-zero, because a tick must not crash.

Model-catalog fallbacks (harmonic-forge#1744): before anything else, and in
every session whether or not LANE is set, one `operator-owed: model catalog …`
line per outage that `resolve_model.py` recorded as `model-catalog` telemetry
events. An outage is keyed `family|reason|since`, where `since` is the
family's last good lookup when the failing lookup began, so it is raised once
per outage, and repeated only alongside a `tick-scan:` diagnostic saying its
marker could not be recorded. Raised outages are marker files beside the
cache, created exclusively, so two Lane 1 sessions raise an outage once.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
from pathlib import Path

_TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_TOOLS / "hooks"))
import tasklist_owed as owed  # noqa: E402

for _sub in ("models", "telemetry"):
    if str(_TOOLS / _sub) not in sys.path:
        sys.path.insert(0, str(_TOOLS / _sub))
import emit as telemetry_emit  # noqa: E402
import resolve_model  # noqa: E402

OPEN = ("pending", "in_progress")
#: The owners `tools/hooks/tasklist_hold.py` enforces as `metadata.owner`.
OWNERS = owed.OWNERS


def classify(entry: dict, lane: str) -> str:
    """`owed`, `other` or `unparsed` for one task-list entry, from its status
    and `metadata.owner` alone (harmonic-forge#1477 sticky-wicket REFORGE):
    the subject's prose is never read, because no subject grammar survived
    two preclose passes. An open issue entry (one whose subject carries an
    issue key, the hold hook's own test) with no or an unknown owner is
    `unparsed`, so the tick names it instead of staying silent. An entry with
    no issue key needs no owner at write (reforge pass 1: the hook and the
    scan must agree on scope), so without one it is never named."""
    if entry.get("status") not in OPEN:
        return "other"
    metadata = entry.get("metadata") or {}
    if not owed.valid_owner(metadata):
        return "unparsed" if owed.entry_key(entry) else "other"
    owner = metadata["owner"]
    return "owed" if owner == f"lane{lane}" else "other"


def scan(store: Path, lane: str) -> list[str]:
    """The tick's output lines for `store`, in entry-id order. A store that
    does not exist yet is an empty list (as `tasklist_owed.py` reads it)."""
    if not store.is_dir():
        return []
    lines: list[str] = []
    for path in sorted(store.glob("*.json"), key=lambda p: (len(p.stem), p.stem)):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(entry, dict) or not isinstance(entry.get("subject"), str) \
                    or not isinstance(entry.get("status"), str) \
                    or not isinstance(entry.get("metadata") or {}, dict):
                raise TypeError("not a task entry")
        except (OSError, ValueError, TypeError):
            lines.append(f"tick-scan: unreadable {path.name}")
            continue
        verdict = classify(entry, lane)
        if verdict == "owed":
            lines.append(f"owed-own-queue {entry['subject']}")
        elif verdict == "unparsed":
            lines.append(f"tick-scan: unparsed {entry['subject']}")
    return lines


CATALOG_SOURCE = "model-catalog"
CATALOG_FIX = ("Fix: update or re-authenticate the codex binary; check with "
               "`codex --version` and `codex debug models`")


def catalog_events() -> list[dict]:
    """Every `model-catalog` event in the telemetry store, oldest first."""
    root = telemetry_emit.store_root() / "events"
    events = []
    for part in sorted(root.glob(f"*/*/{CATALOG_SOURCE}/*.jsonl")):
        for line in part.read_text(encoding="utf-8", errors="replace").splitlines():
            with contextlib.suppress(ValueError):
                event = json.loads(line)
                if isinstance(event, dict) and isinstance(event.get("attrs"), dict):
                    events.append(event)
    return sorted(events, key=lambda e: str(e["attrs"].get("event_at") or e.get("ts")))


def outage_key(attrs: dict) -> str:
    """One outage of a (family, reason): the failure's `since`, the family's
    last good lookup when the failing lookup began (sticky-wicket PATCH)."""
    return f"{attrs.get('family') or ''}|{attrs.get('reason') or ''}|{attrs.get('since') or 'none'}"


def catalog_lines(events: list[dict]) -> list[tuple[str, str]]:
    """``(outage key, operator line)`` for each distinct outage in
    ``events``, oldest first. No times are compared: two failures with no
    good lookup between them share a `since`, so they are one outage, and a
    failure after a good lookup carries a new `since`, so it is a new one."""
    seen: set[str] = set()
    owed = []
    for event in events:
        attrs = event["attrs"]
        family, reason = str(attrs.get("family") or ""), str(attrs.get("reason") or "")
        key = outage_key(attrs)
        if not family or key in seen:
            continue
        seen.add(key)
        used = str(attrs.get("model_used") or "")
        state = (f"cross-family calls run the cached {used}" if used else
                 "no cached model, so cross-family Codex calls refuse")
        owed.append((key, f"operator-owed: model catalog {family}: {reason} "
                          f"({str(attrs.get('detail') or '')[:120]}); {state}. {CATALOG_FIX}"))
    return owed


def _marker_dir() -> Path:
    return resolve_model.cache_dir() / ".raised"


def raise_catalog_failures() -> list[str]:
    """The tick's model-catalog lines. A raised outage is recorded as one
    marker file created exclusively (`O_CREAT|O_EXCL`), so two Lane 1
    sessions raise it once with no lock: an existing marker means already
    raised. Any other error recording it still prints the line, with one
    `tick-scan:` diagnostic, so an unwritable state directory repeats a line
    rather than hiding it. Never raises."""
    try:
        owed = catalog_lines(catalog_events())
    except Exception as exc:  # noqa: BLE001 -- a tick never crashes
        return [f"tick-scan: model-catalog events unreadable: {exc}"]
    if not owed:
        return []
    if resolve_model._refuses_real_cache(resolve_model.cache_dir()):
        # Ahead of every mkdir and marker create (pitch-inspection change 3).
        return ["tick-scan: test process: model-catalog raised state not read from the real "
                f"cache (set {resolve_model.CACHE_ENV})"]
    lines: list[str] = []
    problem: OSError | None = None
    try:
        os.makedirs(_marker_dir(), exist_ok=True)
    except OSError as exc:
        problem = exc
    for key, line in owed:
        # Post-verdict survivor: every outage tries its own marker, so an
        # error on one never lets an outage already raised print again.
        marker = _marker_dir() / hashlib.sha256(key.encode("utf-8")).hexdigest()
        try:
            os.close(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            continue
        except OSError as exc:
            problem = exc
        lines.append(line)
    if problem is not None:
        lines.append(f"tick-scan: model-catalog raised state not recorded ({problem}); "
                     "these lines repeat on every tick until it is")
    return lines


def main(argv: list[str] | None = None) -> int:
    # harmonic-forge#1744 (pitch N5): before every early return, so a session
    # with no LANE or no task list still raises a catalog fallback.
    for line in raise_catalog_failures():
        print(line)
    session = os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip()
    lane = os.environ.get("LANE", "").strip()
    # One resolver with the hold hook (sticky-wicket PATCH): a shared or team
    # list is an accepted limit, named on one line and never scanned.
    store, why = owed.task_store(session)
    if store is None:
        if owed.SHARED_LIST_ENV in why:
            print(f"tick-scan: {why}; not scanned")
        else:
            print("tick-scan: CLAUDE_CODE_SESSION_ID is unset; the task list cannot be read")
        return 0
    if not lane:
        print("tick-scan: LANE is unset; no lane owns this task list")
        return 0
    try:
        lines = scan(store, lane)
    except Exception as exc:  # noqa: BLE001 -- a tick never crashes (harmonic-forge#2033)
        lines = [f"tick-scan: the task list could not be scanned: {type(exc).__name__}: {exc}"]
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
