#!/usr/bin/env python3
"""A sweep case vouches for the Lane 3 helper files it declares only by
reading them (harmonic-forge#2007, reforged to Option A).

hrse#3078's sweep approved TC4 with a `Ran:` line that named the case's helper
script only in an `ls`, and the gate then failed TC4 on a defect the script
itself carried. Lane 3 declares each case's helper files in the spec's
`lane3-spec` block (`helpers`, checked at spec post by
`post_lane_discussion._helper_problems`), and each declared helper needs its
own line in that case's sweep block reading exactly ``Ran: `cat <path>` ``,
the path as declared.

The helpers are declared, never inferred from `run`: shell-text inference
could not be made complete (preclose pass 1, sticky-wicket REFORGE,
issuecomment-7879861975). The read is one fixed line, compared as a whole
string, never parsed as shell: a reader list parsed from shell text drew five
survivors in the reforge's own pass 1 (operator ruling Q1 (a)). A spec posted
before the field existed carries no `helpers` key; its cases need nothing.

Stated limits: an undeclared helper is not checked; the line proves `cat` was
named, not that it ran (R-0405 records, never refuses); a case carried forward
(`carried forward, not re-run`) has no `Ran:` line and is refused, so a retest
sweep reads its helpers again. Good-faith threat model.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))


def read_line(path: str) -> str:
    """The one line that vouches for reading `path`."""
    return f"Ran: `cat {path}`"


def reads(block: str, path: str) -> bool:
    """True when a line of `block`, stripped, is exactly `read_line(path)`."""
    want = read_line(path)
    return any(line.strip() == want for line in block.splitlines())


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
    """One problem line per case and declared helper whose sweep block has no
    `read_line`. A case with no `helpers` key (a spec posted before
    harmonic-forge#2007) or no parseable block yields none."""
    from l1_post import _canonical_case_id, sweep_case_blocks  # noqa: PLC0415
    blocks = {_canonical_case_id(case): block
              for case, block in sweep_case_blocks(sweep_body, tier_p).items()}
    problems: list[str] = []
    for case in _cases(spec_body):
        case_id, helpers = str(case.get("id", "")), case.get("helpers", [])
        if not isinstance(helpers, list):
            continue
        block = blocks.get(_canonical_case_id(case_id), "")
        for path in (h for h in helpers if isinstance(h, str)):
            if not reads(block, path):
                problems.append(f"{case_id}: no line reads its declared helper; add a line "
                                f"that is exactly {read_line(path)}")
    return problems
