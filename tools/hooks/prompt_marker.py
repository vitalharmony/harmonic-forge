#!/usr/bin/env python3
"""UserPromptSubmit: one `prompt` row per prompt in the precheck gate's
`decisions.jsonl` (harmonic-forge#1770), the boundary the shadow denial budget
(`tools/precheck/budget.py`) resets on.

`UserPromptSubmit` does NOT fire only on operator-typed text: it also fires on
subagent and background reports, `/loop` and schedule re-fires, peer-session
messages, usage-limit resumes and headless runs (`batch_provenance.py`'s
measured table). The authoritative `promptSource` is not visible to a hook, so
each row carries `reason`:

- `injected:<class>` when `batch_provenance.injected_envelope()` finds an
  envelope in the prompt;
- `headless` when `batch_provenance.non_interactive_entrypoint()` names a
  non-interactive entrypoint;
- `operator` otherwise.

Only an `operator` row resets a run. Stated residual
(`batch_provenance.py`, "a scheduled delivery inside an interactive `cli`
session"): a `/loop` or ScheduleWakeup re-fire there carries no envelope and
is written as `operator`; harmonic-forge#1960 refuses a grant directive in such a
prompt at schedule time (`auto_ae_toggle.guard`), leaving only a cron created
before that guard. Shadow mode denies nothing; the enforcement issue owns that gap.

The row holds the hashed session only: never the prompt text. Prints nothing
and exits 0 on every error.
"""
from __future__ import annotations

import contextlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FORGE_ROOT = HERE.parents[1]


def classify(prompt: str) -> str:
    sys.path.insert(0, str(HERE))
    import batch_provenance  # noqa: PLC0415

    envelope = batch_provenance.injected_envelope(prompt)
    if envelope is not None:
        slug = re.sub(r"[^a-z0-9]+", "-", envelope.lower()).strip("-")
        return f"injected:{'-'.join(slug.split('-')[:4])}"
    if batch_provenance.non_interactive_entrypoint() is not None:
        return "headless"
    return "operator"


def mark(payload: dict) -> None:
    sid = str(payload.get("session_id") or "").strip()
    prompt = payload.get("prompt")
    if not sid or not isinstance(prompt, str):
        return
    sys.path.insert(0, str(FORGE_ROOT / "tools" / "precheck"))
    import decision_row  # noqa: PLC0415
    import gate_receipt  # noqa: PLC0415

    if gate_receipt._test_targets_real_store():  # harmonic-forge#1555: a test never writes the real store
        return
    log = gate_receipt.store_dir() / "decisions.jsonl"
    # A log path that is not a regular file (a FIFO) would block the append,
    # and the prompt with it (harmonic-forge#1770 pass 1). `regular_only`
    # opens non-blocking with no symlink follow and checks the open handle
    # with fstat, so nothing can swap the path between check and write
    # (pass 2 #2).
    decision_row.append(log, decision_row.row("prompt", sid=sid, tuid=None, reason=classify(prompt)),
                        regular_only=True)


def main() -> int:
    with contextlib.suppress(Exception):
        mark(json.loads(sys.stdin.read() or "{}"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
