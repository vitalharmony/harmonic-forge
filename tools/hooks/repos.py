"""The repo letters the task-list hooks use, read from `projects.toml` (harmonic-forge#2033).

One reader, so no hook carries its own list of letters: a copied list is how `P`
came to be read as this account's in one hook and as another's in the next.

Every function raises when the manifest cannot be loaded. "No such letter" and
"not another account's" are answers a hook acts on, so an unreadable manifest is
never turned into either.
"""
from __future__ import annotations

import re
import sys
from functools import lru_cache
from pathlib import Path

_ONBOARD = str(Path(__file__).resolve().parents[1] / "onboard")
if _ONBOARD not in sys.path:
    sys.path.insert(0, _ONBOARD)

import manifest  # noqa: E402
from manifest_scope import same_login  # noqa: E402

_KEY_SHAPE = re.compile(r"^([A-Z])(\d+)\b")


@lru_cache(maxsize=None)
def _table(path: Path) -> dict[str, tuple[str | None, str | None]]:
    return {p.prefix.upper(): (p.repo, p.account) for p in manifest.load(path)}


def prefix_table() -> dict[str, tuple[str | None, str | None]]:
    """`{letter: (repo, account)}` for every project, read once per process for
    each manifest path. A reserved letter has no repo."""
    return _table(manifest.manifest_path())


def cross_account(letter: str) -> bool:
    """Whether `letter`'s repo is owned by someone other than its account, so this
    session's own login may not be able to read it. `manifest_scope`'s home-repo
    rule, except that an unreadable manifest raises. KeyError for an unknown letter."""
    repo, account = prefix_table()[letter]
    return bool(repo) and not same_login(repo.split("/")[0], account)


def key_match(text: str) -> re.Match[str] | None:
    """The issue key `text` starts with (group 1 the letter, group 2 the number), or
    None. The manifest is read only for text that has a key's shape."""
    match = _KEY_SHAPE.match(text)
    return match if match and match.group(1) in prefix_table() else None
