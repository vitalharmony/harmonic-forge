"""What is left in an account's two GitHub budgets (harmonic-forge#2164).

One small file per account, `~/.claude/state/gh_budget/<account>.json`, holds
`{remaining, limit, reset, seen_at}` for `core` (REST) and `graphql`. The
figures come only from the `X-Ratelimit-*` headers of real responses. `gh api
rate_limit` was wrong by more than 3,000 calls when both were read together, so
nothing here asks it.

    account(default)       -> the account this process's `gh` calls spend
    note(account, headers) -> store one response's figure; never raises
    read(account)          -> {"core": figure | None, "graphql": figure | None}

The newest response wins, whatever its figures say. The belts' logs hold one
stray response with a later reset time and a far lower use than the ones around
it, and a use that falls inside one window, so neither a later reset nor a lower
figure means newer. Out-of-order answers move the figure by a few calls.

None means unknown: no record, an unreadable one, or a figure whose reset time
has passed. It is never zero and never full, and callers go ahead on it. This
module chooses nothing and refuses nothing.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import time
from pathlib import Path

RESOURCES = ("core", "graphql")
_HEADER = re.compile(r"(?im)^X-Ratelimit-(Remaining|Limit|Reset|Resource):[ \t]*(\S+)[ \t]*\r?$")
_LANE_SLOT = re.compile(r"-lane\d+$")
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def account_name(slot: str) -> str:
    """The account a `gh` slot belongs to. The lane slots of one login share its budgets."""
    return _LANE_SLOT.sub("", slot)


def account(default: str) -> str:
    """The account this process's `gh` calls spend: the slot in `GH_CONFIG_DIR`, else `default`,
    which must not be a real account's name."""
    return account_name(Path(os.environ.get("GH_CONFIG_DIR") or default).name)


def record_path(name: str) -> Path:
    safe = _UNSAFE.sub("_", account_name(name)).strip("._") or "x"
    return Path.home() / ".claude" / "state" / "gh_budget" / f"{safe}.json"


def parse(headers: str) -> tuple[str, dict] | None:
    """`(resource, figure)` from one response's headers, or None. A later block
    (a followed redirect) replaces an earlier one."""
    found = {name.lower(): value for name, value in _HEADER.findall(headers)}
    resource = found.get("resource", "").lower()
    try:
        figure = {"remaining": int(found["remaining"]), "reset": int(found["reset"]),
                  "limit": int(found["limit"]) if "limit" in found else None}
    except (KeyError, ValueError):
        return None
    return (resource, figure) if resource in RESOURCES else None


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def note(name: str, headers: str) -> None:
    """Store the figure in one response's headers. A failure costs a later
    reader one request, never the call in hand."""
    try:
        parsed = parse(headers)
        if parsed is None:
            return
        resource, figure = parsed
        path = record_path(name)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(path.with_suffix(".lock"), "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = _load(path)  # the other budget's figure stays
            data[resource] = {**figure, "seen_at": time.time()}
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(data, handle)
                os.replace(tmp, path)
            finally:
                Path(tmp).unlink(missing_ok=True)
    except Exception:  # noqa: BLE001 -- accounting never fails the call it counts
        return


def _current(figure: object, now: float) -> dict | None:
    if not isinstance(figure, dict):
        return None
    try:
        remaining, reset, seen_at = int(figure["remaining"]), float(figure["reset"]), float(figure["seen_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if reset <= now or seen_at > now + 1:
        return None  # the window ended, or the clock moved back
    return {"remaining": remaining, "limit": figure.get("limit"), "reset": reset,
            "seen_at": seen_at, "age": max(0.0, now - seen_at)}


def read(name: str) -> dict[str, dict | None]:
    """What is left in both budgets, each with its `age` in seconds, or None when unknown."""
    data, now = _load(record_path(name)), time.time()
    return {resource: _current(data.get(resource), now) for resource in RESOURCES}
