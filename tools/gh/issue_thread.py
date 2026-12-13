"""Core reads of one issue's thread and labels (harmonic-forge#1592).

The core replacement for the belt's `_fetch_all_comments` and
`_read_issue_meta` (`watch_lane_posts.py`, operator-side), so a core caller
never imports the belt. Un-memoized: one `_etag_cache.conditional_get` per
page, under the account `manifest_identity.account_for(repo)` names, with no
fallback. A failed read follows the belt's `_read_thread_pages` rules: an
exception, a status other than 200/304, a 304 with no cached body, a non-JSON
body or a non-list returns None. Neither function raises: a caller holds on
None ("cannot read, retry"), never on `[]`, which reads as no work.

Accepted differences from the belt's readers (operator ruling 2026-11-25): no
count recheck when the thread moves mid-read, no confirmed-missing 404 check,
and an unregistered repo reads as None rather than defaulting to an account.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_TOOLS = Path(__file__).resolve().parents[1]
for _sub in ("onboard", "gh"):
    if str(_TOOLS / _sub) not in sys.path:
        sys.path.insert(0, str(_TOOLS / _sub))

#: Comments per page, and a ceiling on pages read for one issue (the belt's
#: `_PAGE_SIZE`/`_MAX_PAGES`): a thread longer than the cap reads as None.
_PAGE_SIZE = 100
_MAX_PAGES = 50


def _get(repo: str, path: str):
    """The parsed JSON body of one conditional read, or None on any failure."""
    try:
        import _etag_cache  # noqa: PLC0415
        from manifest_identity import account_for  # noqa: PLC0415 -- raises ManifestError
        resp = _etag_cache.conditional_get(account_for(repo), path)
        if resp.status not in (200, 304) or resp.body is None:
            return None
        return json.loads(resp.body)
    except Exception:  # noqa: BLE001 -- ManifestError, gh failure, bad JSON: unreadable
        return None


def comments(repo: str, issue: int) -> list[dict] | None:
    """Every comment on `issue`, deduplicated by id, or None when any page fails
    or the thread is not whole within `_MAX_PAGES`. Pages of `_PAGE_SIZE`, read
    until the first short page."""
    out: list[dict] = []
    seen: set = set()
    for page in range(1, _MAX_PAGES + 1):
        items = _get(repo, f"repos/{repo}/issues/{issue}/comments"
                           f"?per_page={_PAGE_SIZE}&page={page}")
        if not isinstance(items, list):
            return None
        for item in items:
            # a comment added or deleted between two page reads shifts the
            # page boundary; the id keeps it from being returned twice
            key = item.get("id") if isinstance(item, dict) else None
            if key is not None and key in seen:
                continue
            seen.add(key)
            out.append(item)
        if len(items) < _PAGE_SIZE:
            return out
    # every page up to the cap was full: the thread may go on, so a partial
    # list would hide its newest comments (a FAIL after a carry-forward)
    return None


def labels(repo: str, issue: int) -> set[str] | None:
    """The issue's label names, or None when the issue cannot be read. A body
    with no `state` is not an issue (the belt's `_read_issue_meta` rule)."""
    meta = _get(repo, f"repos/{repo}/issues/{issue}")
    try:
        str(meta["state"])
        return {str(label["name"]) for label in meta["labels"]}
    except Exception:  # noqa: BLE001 -- None, a non-dict or a malformed label list
        return None
