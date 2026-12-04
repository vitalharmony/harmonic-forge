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
line per distinct (family, reason) failure that `resolve_model.py` recorded
as a `model-catalog` telemetry event. A key is raised once, and re-armed by a
later successful lookup for that family (its cache's `resolved_at`), so a
second outage after a fix is raised again. The seen state is one file for the
machine, beside the cache, so two Lane 1 sessions raise a failure once.
"""
from __future__ import annotations

import contextlib
import datetime
import fcntl
import json
import os
import sys
import tempfile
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


def _when(value: object) -> datetime.datetime | None:
    try:
        moment = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=datetime.timezone.utc)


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
    return sorted(events, key=lambda e: str(e.get("ts")))


def _seen_path() -> Path:
    return resolve_model.cache_dir() / ".operator-seen.json"


def _event_at(event: dict) -> datetime.datetime | None:
    """The failure's precise time (`attrs.event_at`), else its telemetry ts."""
    return _when(event["attrs"].get("event_at")) or _when(event.get("ts"))


def catalog_lines(events: list[dict], seen: dict, successes: dict) -> tuple[list[str], dict]:
    """The operator lines owed for ``events`` and the seen state after them.
    ``seen`` maps `family|reason` to the precise time it was last raised;
    ``successes`` maps a family to its last good lookup.

    A key never raised is raised on its first failure, whatever came after it:
    a success between the failure and this tick never hides a failure the
    operator was not told about (preclose pass 1, row 1). A raised key is
    raised again only for a failure after a success that itself followed the
    raise, so the outage that was raised stays one line and a second outage
    after a fix is a new one."""
    raised = dict(seen)
    lines = []
    for event in sorted(events, key=lambda e: _event_at(e) or datetime.datetime.min.replace(
            tzinfo=datetime.timezone.utc)):
        attrs, at = event["attrs"], _event_at(event)
        family, reason = str(attrs.get("family") or ""), str(attrs.get("reason") or "")
        if not family or at is None:
            continue
        success = successes.get(family)
        key = f"{family}|{reason}"
        before = _when(raised.get(key))
        if before is not None and not (success is not None and success > before and at > success):
            continue
        raised[key] = at.isoformat()
        used = str(attrs.get("model_used") or "")
        state = (f"cross-family calls run the cached {used}" if used else
                 "no cached model, so cross-family Codex calls refuse")
        lines.append(f"operator-owed: model catalog {family}: {reason} "
                     f"({str(attrs.get('detail') or '')[:120]}); {state}. {CATALOG_FIX}")
    return lines, raised


def raise_catalog_failures() -> list[str]:
    """The tick's model-catalog lines, with the seen state read and written
    under one lock so two sessions raise a failure once. Never raises."""
    try:
        events = catalog_events()
        if not events:
            return []
        root = resolve_model.cache_dir()
        if resolve_model._refuses_real_cache(root):
            return ["tick-scan: test process: model-catalog seen state not read from the real "
                    f"cache (set {resolve_model.CACHE_ENV})"]
        root.mkdir(parents=True, exist_ok=True)
        successes = {}
        for family in {str(e["attrs"].get("family") or "") for e in events}:
            cached = resolve_model.read_cache(family) if family in resolve_model.FAMILIES else None
            moment = _when((cached or {}).get("resolved_at"))
            if moment is not None:
                successes[family] = moment
        with open(root / ".operator-seen.lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                seen = json.loads(_seen_path().read_text(encoding="utf-8")).get("raised") or {}
            except (OSError, ValueError, AttributeError):
                seen = {}
            lines, raised = catalog_lines(events, seen, successes)
            if raised != seen:
                with tempfile.NamedTemporaryFile("w", dir=root, prefix=".operator-seen.",
                                                 delete=False, encoding="utf-8") as handle:
                    json.dump({"raised": raised}, handle)
                os.replace(handle.name, _seen_path())
        return lines
    except Exception as exc:  # noqa: BLE001 -- a tick never crashes
        return [f"tick-scan: model-catalog state unreadable: {exc}"]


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
    for line in scan(store, lane):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
