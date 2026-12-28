#!/usr/bin/env python3
"""The five universal lane mise tasks, and how a repo gets them (harmonic-forge#730).

The tasks are in `lane-tasks.toml`, once. A repo's committed `mise.toml` includes
that file (`INCLUDE`), so a fix reaches every repo with no edit there. Until
harmonic-forge#2264 onboarding pasted a copy of the tasks into each repo and never
updated it; `has_block` still finds such a copy by its markers.

## What is universal and what is not

These five are required of every onboarded repo regardless of shape.
`gate-restart`, `gate-e2e` and `check-worktree-busy` are NOT here: they restart
and exercise a live running service, and a repo without one does not need them.
A repo that has a live service declares its own.

## The shared tasks are a floor, never a ceiling

A repo may carry a richer version of any of these in its own `mise.toml`, and mise
then uses that one. A file task wins too, when its file has exactly the task's
name: with `lane3-begin.sh`, `mise run lane3-begin` runs the shared one. Such a
repo lists the task in `lane_task_overrides` in
`projects.toml`, so that onboarding can tell it from a copy left behind.
"""
from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path

#: The markers around the text onboarding used to paste into a repo.
BEGIN_MARKER = "# >>> harmonic-forge lane tasks (generated, harmonic-forge#730) >>>"
END_MARKER = "# <<< harmonic-forge lane tasks <<<"

#: Where the include looks when HARMONIC_FORGE_ROOT is unset or empty.
DEFAULT_ROOT = "~/harmonic-forge"
SHARED_FILE = Path(__file__).resolve().with_name("lane-tasks.toml")
_BELOW_ROOT = "/tools/onboard/lane-tasks.toml"
#: The `if` form, not `default()`: `default()` does not apply to a variable that is
#: set but empty, and mise says nothing about an include that is not there. A bare
#: `env.HARMONIC_FORGE_ROOT` stops every mise command in the repo when it is unset.
INCLUDE_PATH = ("{% if env.HARMONIC_FORGE_ROOT %}{{ env.HARMONIC_FORGE_ROOT }}"
                "{% else %}" + DEFAULT_ROOT + "{% endif %}" + _BELOW_ROOT)
#: mise's own default task folders. `includes` replaces them, so the include names
#: them too, in mise's own order. A later entry wins: the shared file is first, and
#: a repo's own file task replaces the shared one.
DEFAULT_FOLDERS = ("mise-tasks", ".mise-tasks", ".mise/tasks", ".config/mise/tasks", "mise/tasks")
INCLUDE = "[task_config]\nincludes = [\n" + "".join(
    f'  "{entry}",\n' for entry in (INCLUDE_PATH, *DEFAULT_FOLDERS)) + "]\n"


def shared_tasks(path: Path = SHARED_FILE) -> dict[str, dict]:
    """The shared tasks by name. Raises OSError or TOMLDecodeError."""
    return tomllib.loads(path.read_text(encoding="utf-8"))


def included_file() -> Path:
    """Where the include finds the shared file from this process's environment."""
    root = os.environ.get("HARMONIC_FORGE_ROOT") or DEFAULT_ROOT
    return Path(root + _BELOW_ROOT).expanduser()


def has_include(mise: dict) -> bool:
    """Whether a parsed `mise.toml` includes the shared file."""
    config = mise.get("task_config")
    includes = config.get("includes") if isinstance(config, dict) else None
    return isinstance(includes, list) and INCLUDE_PATH in includes


def has_block(mise_toml: str) -> bool:
    return BEGIN_MARKER in mise_toml and END_MARKER in mise_toml


def task_names(mise_toml: str) -> set[str]:
    """Every `[tasks.<name>]` declared in a mise.toml."""
    return set(re.findall(r"(?m)^\[tasks\.([A-Za-z0-9_-]+)\]", mise_toml))
