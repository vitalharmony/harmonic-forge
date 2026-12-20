#!/usr/bin/env python3
"""A sweep case vouches for the Lane 3 helper files it runs only by reading
them (harmonic-forge#2007).

hrse#3078's sweep approved TC4 with a `Ran:` line that named the case's helper
script only in an `ls`, and the gate then failed TC4 on a defect the script
itself carried. So: every token of a case's `run` (in the spec's `lane3-spec`
block) that names an existing regular file under the testplan root, Lane 3's
only write root (`block_lane1_status_claims.TESTPLAN_ROOT`), needs a `Ran:`
line in that case's sweep block whose command gives that exact path, as `run`
writes it, to a file reader.

Every case is checked, live or not: the incident's TC4 was an `ac` case.
Repo files a case runs (tests, sources) are not covered (operator ruling,
2026-12-20).

Stated limit: this proves the sweep names a reader command for the file, not
that the command ran (R-0405's call matching records and never refuses) or that
the file was understood. Good-faith threat model.
"""
from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent / "settings"))
sys.path.insert(0, str(_HERE.parent / "precheck"))

import roots  # noqa: E402

#: The commands whose run proves a file was read.
READERS = frozenset({"cat", "sed", "grep", "head", "tail", "nl", "awk"})
_SEPARATORS = frozenset({"&&", "||", ";", "|"})


def testplan_root() -> Path | None:
    """Lane 3's write root, derived as `block_lane1_status_claims` derives it."""
    return roots.under_projects("testplan", resolved=True)


def _commands(text: str) -> list[list[str]]:
    """The simple commands of a shell text, split at `&&`, `||`, `;` and `|`.
    A quoting error raises ValueError."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    commands: list[list[str]] = [[]]
    for token in lexer:
        if token in _SEPARATORS:
            commands.append([])
        else:
            commands[-1].append(token)
    return [c for c in commands if c]


def _candidates(token: str) -> list[str]:
    """The token itself and, for a `NAME=value` token, its value."""
    out = [token]
    name, eq, value = token.partition("=")
    if eq and name and name.replace("_", "a").isalnum() and value:
        out.append(value)
    return out


def _under(path: str, root: Path) -> bool:
    try:
        resolved = Path(os.path.expanduser(path)).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    try:
        resolved.relative_to(root)
    except ValueError:
        return False
    return resolved.is_file()


def testplan_files(run: str, root: Path) -> list[str]:
    """Each `run` token (or `NAME=value` value) naming an existing regular file
    under `root`, as written, in order, once."""
    found: list[str] = []
    for command in _commands(run):
        for token in command:
            for candidate in _candidates(token):
                if candidate not in found and _under(candidate, root):
                    found.append(candidate)
    return found


def reads(command: str, path: str) -> bool:
    """True when a simple command of `command` runs a reader with `path`,
    exactly as written, as an argument."""
    try:
        commands = _commands(command)
    except ValueError:
        return False
    return any(os.path.basename(c[0]) in READERS and path in c[1:] for c in commands)


def _cases(spec_body: str) -> list[dict]:
    from post_lane_discussion import _spec_block  # noqa: PLC0415
    block, _ = _spec_block(spec_body or "")
    if block is None:
        return []
    try:
        data = json.loads(block)
    except ValueError:
        return []
    cases = data.get("cases") if isinstance(data, dict) else None
    return [c for c in cases if isinstance(c, dict)] if isinstance(cases, list) else []


def unread_testplan_files(sweep_body: str, spec_body: str, tier_p: bool,
                          root: Path | None = None) -> list[str]:
    """One problem line per case and testplan file with no reader `Ran:` line.
    A spec with no parseable `lane3-spec` block yields none: its structure is
    refused at spec-post time."""
    from l1_post import _canonical_case_id, sweep_case_blocks  # noqa: PLC0415
    from provenance import RAN  # noqa: PLC0415
    root = testplan_root() if root is None else root
    if root is None:
        return []
    blocks = {_canonical_case_id(case): block
              for case, block in sweep_case_blocks(sweep_body, tier_p).items()}
    problems: list[str] = []
    for case in _cases(spec_body):
        case_id, run = str(case.get("id", "")), case.get("run")
        if not isinstance(run, str):
            continue
        try:
            files = testplan_files(run, root)
        except ValueError:
            problems.append(f"{case_id}: its run cannot be parsed, so its testplan files cannot be checked")
            continue
        ran = RAN.findall(blocks.get(_canonical_case_id(case_id), ""))
        for path in files:
            if not any(reads(command, path) for command in ran):
                problems.append(f"{case_id}: no Ran: line reads {path} (cat, sed, grep, head, tail, nl "
                                "or awk with that exact path)")
    return problems
