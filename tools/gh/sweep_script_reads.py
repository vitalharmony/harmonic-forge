#!/usr/bin/env python3
"""A sweep case vouches for the Lane 3 helper files it declares only by
reading them (harmonic-forge#2007, reforged to Option A).

hrse#3078's sweep approved TC4 with a `Ran:` line that named the case's helper
script only in an `ls`, and the gate then failed TC4 on a defect the script
itself carried. Lane 3 declares each case's helper files in the spec's
`lane3-spec` block (`helpers`, checked at spec post by
`post_lane_discussion._helper_problems`), and each declared helper needs a
`Ran:` line in that case's sweep block giving that exact path to a reader.

The helpers are declared, never inferred from `run`: shell-text inference
could not be made complete (preclose pass 1, sticky-wicket REFORGE,
issuecomment-7879861975). A spec posted before the field existed carries no
`helpers` key; its cases need nothing.

Stated limits: an undeclared helper is not checked; a reader `Ran:` line proves
a reader was named, not that it ran (R-0405 records, never refuses).
Good-faith threat model.
"""
from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent / "precheck"))

#: The commands whose run proves a file was read.
READERS = frozenset({"cat", "sed", "grep", "head", "tail", "nl", "awk"})
_SEPARATORS = frozenset({"&&", "||", ";", "|"})


def _commands(text: str) -> list[list[str]]:
    """The simple commands of a `Ran:` text, split at `&&`, `||`, `;` and
    `|`. A quoting error raises ValueError."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    commands: list[list[str]] = [[]]
    for token in lexer:
        if token in _SEPARATORS:
            commands.append([])
        else:
            commands[-1].append(token)
    return [c for c in commands if c]


def reads(command: str, path: str) -> bool:
    """True when a simple command of `command` runs a reader with `path`,
    exactly as declared, as one of its arguments."""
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


def unread_helpers(sweep_body: str, spec_body: str, tier_p: bool) -> list[str]:
    """One problem line per case and declared helper with no reader `Ran:`
    line in that case's sweep block. A case with no `helpers` key (a spec
    posted before harmonic-forge#2007) or no parseable block yields none."""
    from l1_post import _canonical_case_id, sweep_case_blocks  # noqa: PLC0415
    from provenance import RAN  # noqa: PLC0415
    blocks = {_canonical_case_id(case): block
              for case, block in sweep_case_blocks(sweep_body, tier_p).items()}
    problems: list[str] = []
    for case in _cases(spec_body):
        case_id, helpers = str(case.get("id", "")), case.get("helpers", [])
        if not isinstance(helpers, list):
            continue
        ran = RAN.findall(blocks.get(_canonical_case_id(case_id), ""))
        for path in (h for h in helpers if isinstance(h, str)):
            if not any(reads(command, path) for command in ran):
                problems.append(f"{case_id}: no Ran: line reads its declared helper {path} (cat, sed, "
                                "grep, head, tail, nl or awk with that exact path)")
    return problems
