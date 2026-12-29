"""The repo letters the task-list hooks use, read from `projects.toml` (harmonic-forge#2033).

One reader, so no hook carries its own list of letters: a copied list is how `P`
came to be read as this account's in one hook and as another's in the next.

While the manifest cannot be read, `key_match` takes any capital letter: a hook that
only asks whether an entry names an issue goes on working, and nothing named like one
is let go. Which repo and account a letter has cannot be guessed, so `prefix_table`
and `cross_account` raise, naming the file.
"""
from __future__ import annotations

import re
import sys
from functools import lru_cache
from pathlib import Path

_ONBOARD = str(Path(__file__).resolve().parents[1] / "onboard")
if _ONBOARD not in sys.path:
    sys.path.insert(0, _ONBOARD)

_KEY_SHAPE = re.compile(r"^([A-Z])(\d+)\b")


@lru_cache(maxsize=None)
def _table(path: Path) -> tuple[dict[str, tuple[str | None, str | None]], Exception | None]:
    import manifest  # noqa: PLC0415
    try:
        return {p.prefix.upper(): (p.repo, p.account) for p in manifest.load(path)}, None
    except manifest.ManifestError as exc:
        return {}, exc
    except Exception as exc:  # noqa: BLE001 -- a file that is not UTF-8, for one
        return {}, RuntimeError(f"cannot read {path}: {exc}")


def _read() -> tuple[dict[str, tuple[str | None, str | None]], Exception | None]:
    """The table and why it could not be read, once per process for each manifest path."""
    try:
        import manifest  # noqa: PLC0415 -- a hook must load when this module cannot
    except Exception as exc:  # noqa: BLE001
        return {}, RuntimeError(f"cannot read projects.toml: {exc}")
    return _table(manifest.manifest_path())


def prefix_table() -> dict[str, tuple[str | None, str | None]]:
    """`{letter: (repo, account)}` for every project. A reserved letter has no repo."""
    table, error = _read()
    if error:
        raise error
    return table


def cross_account(letter: str) -> bool:
    """Whether `letter`'s repo is owned by someone other than its account, so this
    session's own login may not be able to read it. `manifest_scope`'s home-repo
    rule, except that an unreadable manifest raises. KeyError for an unknown letter."""
    repo, account = prefix_table()[letter]
    from manifest_scope import same_login  # noqa: PLC0415
    return bool(repo) and not same_login(repo.split("/")[0], account)


def key_match(text: str) -> re.Match[str] | None:
    """The issue key `text` starts with (group 1 the letter, group 2 the number), or
    None. The manifest is read only for text that has a key's shape."""
    match = _KEY_SHAPE.match(text)
    if match is None:
        return None
    table, error = _read()
    return match if error or match.group(1) in table else None
