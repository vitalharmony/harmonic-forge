"""Core reads of one issue's thread and labels (harmonic-forge#1592).

The core replacement for the belt's `_fetch_all_comments` and
`_read_issue_meta` (`watch_lane_posts.py`, operator-side), so a core caller
never imports the belt. Un-memoized: each call reads through `gh_read`, which picks
REST or GraphQL by what is left and tries the other side once (harmonic-forge#2166).
It gives a whole thread or raises, and any failure is None here. Neither function
raises: a caller holds on None ("cannot read, retry"), never on `[]`, which reads as
no work.

Accepted differences from the belt's readers (operator ruling 2026-11-25): no
confirmed-missing 404 check, and an unregistered repo reads as None rather than
defaulting to an account.
"""
from __future__ import annotations

import sys
from pathlib import Path

_TOOLS = Path(__file__).resolve().parents[1]
for _sub in ("onboard", "gh"):
    if str(_TOOLS / _sub) not in sys.path:
        sys.path.insert(0, str(_TOOLS / _sub))


def comments(repo: str, issue: int) -> list[dict] | None:
    """Every comment on `issue`, once each, or None when the thread cannot be read whole."""
    try:
        import gh_read  # noqa: PLC0415
        return gh_read.comments(repo, issue)
    except Exception:  # noqa: BLE001 -- ManifestError, both sides failed: unreadable
        return None


def labels(repo: str, issue: int) -> set[str] | None:
    """The issue's label names, or None when the issue cannot be read."""
    try:
        import gh_read  # noqa: PLC0415
        return {label["name"] for label in gh_read.issue(repo, issue)["labels"]}
    except Exception:  # noqa: BLE001 -- as in comments
        return None
