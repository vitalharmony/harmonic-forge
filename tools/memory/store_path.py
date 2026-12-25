#!/usr/bin/env python3
"""Where the memory store is, and the size cap on its index.

Moved out of `memory_lint.py` (harmonic-forge#1570): the context budget needs
both names and is core, while the lint belongs to the operator's memory store.
This file imports nothing from `tools/memory/`.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

#: `MEMORY.md` is loaded into every session's context, so its size is a real
#: budget rather than a style preference.
MAX_INDEX_BYTES = 25_000


def _settings_path() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "settings.json"


def resolve_store(repo_root: Path | None = None) -> Path:
    """`autoMemoryDirectory` if set and present, else the legacy repo-derived path.

    Only the one key is read. The rest of `settings.json` is the operator's and
    must never be printed — see the module's callers, which print the resolved
    path and nothing else from this file.

    Project-level settings files are deliberately NOT consulted. The harness
    itself may merge them; if it ever does so for this key, this resolver will
    disagree with the harness and that disagreement will be silent. It is
    recorded here rather than guarded because no project-level file sets the key
    today, and a guard against a hypothetical is a guard nobody can test.
    """
    try:
        data = json.loads(_settings_path().read_text(encoding="utf-8"))
        configured = data.get("autoMemoryDirectory")
    except (FileNotFoundError, PermissionError, OSError, json.JSONDecodeError, ValueError):
        configured = None
    if configured:
        candidate = Path(str(configured)).expanduser()
        if candidate.is_dir():
            return candidate
    root = (repo_root or Path(__file__).resolve().parent.parent.parent)
    encoded = str(root).replace("/", "-").replace("_", "-")
    return Path.home() / ".claude" / "projects" / encoded / "memory"
