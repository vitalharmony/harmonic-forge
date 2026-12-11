#!/usr/bin/env python3
"""UserPromptSubmit: record the current prompt's values for the provenance
check (harmonic-forge#1293, step 9).

The current prompt's transcript record is not written when the hook runs
(batch_provenance.py's measurement), so a value the operator just typed would
not yet count as operator text at the next PreToolUse. This hook writes the
digests of the prompt's values into the session's provenance index, keyed by
`prompt_id`, and only for a prompt that passes R-0117's envelope test
(`batch_provenance.refusal_reason`): an injected report never becomes
evidence. Digests only, never the prompt's text.

It never blocks and prints nothing: a failure here only means the operator's
value is not yet evidence, which the provenance check then records as a
`would-refuse` (the value check runs in shadow).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "precheck"))


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - an unreadable payload records nothing
        return 0
    if not isinstance(payload, dict):
        return 0
    try:
        import provenance  # noqa: PLC0415
        provenance.record_prompt(payload)
    except Exception:  # noqa: BLE001 - never blocks the prompt
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
