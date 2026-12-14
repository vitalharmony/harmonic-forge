#!/usr/bin/env python3
"""The belt candidate store's writer, core (harmonic-forge#1593).

The three posters (`l1_post.py`, `l2_post.py`, `post_lane_discussion.py`) call
`record_candidate` on every successful `l1-post v1` post. Posting is core and
never imports an operator-side file (harmonic-forge#1523), so the writer lives
here; the operator `belt_candidates.py` keeps the readers, prune and retire,
and reads this module's `DEFAULT_CANDIDATES_DIR` at call time.

The store helpers and harmonic-forge#865's guard are deferral_store's one copy
(harmonic-forge#1574): this module defines none of its own.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import deferral_store  # noqa: E402
from deferral_store import (  # noqa: E402
    _candidate_path, _refused, _refuses_real_store, _replace, _store_lock,
)

#: The default the writer and every belt reader use, read at call time;
#: `tools/run_tests.py` redirects by rebinding this name (and deferral_store's).
DEFAULT_CANDIDATES_DIR = deferral_store.REAL_CANDIDATES_DIR


def record_candidate(
    repo: str,
    issue: int,
    kind: str,
    posted_by: str,
    *,
    base_dir: Path | None = None,
) -> None:
    """Record that `repo`#`issue` just received an `l1-post v1` marker of
    `kind`, posted by lane `posted_by` (`"l1"`/`"l2"`/`"l3"`, or `"unknown"`
    when the posting session's `LANE` could not be determined).

    Best-effort and non-raising: a write failure here must never fail the
    post itself -- the comment is already on GitHub by the time any writer
    calls this. Atomic: a temp file in the same directory, then
    `os.replace`, so a reader never observes a partially written file
    (two writer processes never touch the same issue's file at the same
    instant in practice, but a crash mid-write must still never corrupt
    it)."""
    base = base_dir or DEFAULT_CANDIDATES_DIR
    if _refuses_real_store(base):
        _refused("writing")
        return
    entry = {
        "repo": repo,
        "issue": issue,
        "kind": kind,
        "posted_by": posted_by,
        "posted_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    path = _candidate_path(base, repo, issue)
    try:
        base.mkdir(parents=True, exist_ok=True)
        with _store_lock(base):
            _replace(path, entry)
    except OSError as exc:
        print(f"[belt-candidates] record failed (non-fatal): {exc}",
              file=sys.stderr)
