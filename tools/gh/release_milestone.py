"""The one definition of a repo's current release milestone (harmonic-forge#1382
cluster verdict C1).

R-0404 in `l1_post`, the parking-milestone test in `gh_issue`, the belt's
`@current-release` filter in `watch_lane_posts` and the task-list hold
(`tools/hooks/tasklist_hold.py`, harmonic-forge#2301) all call `current_release`,
so the filing gate, the handoff gate, the lane queue and a lane's task list can
never disagree about which milestone is current. Pure: no I/O.
"""
from __future__ import annotations

import re
from collections.abc import Iterable

#: A release title is a bare dotted number (`0.3`, `3.10`, `3.2.1`). `v3.0`,
#: `3.0-rc` and `3.0 hotfix` are never a release (harmonic-forge#1033).
RELEASE_TITLE = re.compile(r"^\d+(?:\.\d+)*$")

#: The `active_milestones` entry that stands for the repo's current release
#: (harmonic-forge#1489).
CURRENT_RELEASE = "@current-release"


def is_release_title(title: str) -> bool:
    return bool(RELEASE_TITLE.match(title or ""))


def release_key(title: str) -> tuple[int, ...]:
    """A release title as numbers, so `0.9` sorts before `0.10`. Only for a
    title `is_release_title` accepts."""
    return tuple(int(part) for part in title.split("."))


def current_release(titles: list[str]) -> str | None:
    """The open milestone with the lowest version-shaped title, compared
    numerically (`3.9` < `3.10`, `3.2.1` < `3.3`); None when no open title is
    version-shaped. Turnover is closing the milestone."""
    releases = [t for t in titles if is_release_title(t)]
    if not releases:
        return None
    return min(releases, key=release_key)


def active_titles(entries: Iterable[str], open_titles: list[str]) -> frozenset[str] | None:
    """A repo's `active_milestones` entries as milestone titles, with
    `@current-release` replaced by `current_release(open_titles)`. Empty means the
    repo lists none, so nothing is filtered. None means nothing resolved and no
    other entry is left: an empty set there would read as "no filtering"."""
    titles = set(entries)
    if CURRENT_RELEASE not in titles:
        return frozenset(titles)
    titles.discard(CURRENT_RELEASE)
    release = current_release(open_titles)
    if release is not None:
        titles.add(release)
    return frozenset(titles) or None
