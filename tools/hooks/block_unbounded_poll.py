#!/usr/bin/env python3
"""Retired PreToolUse hook, kept as an exit-0 no-op (harmonic-forge#1292).

It denied a sleeping `until`/`while` loop with no timeout (harmonic-forge#948).
That check now lives in the command lint, `tools/precheck/lint.py` rule 2,
wired through `precheck_lint.py`, and this file is wired nowhere in forge.

It is kept only because HRSE2 `.claude/settings.json:116` (and the HRSE2
lane2/lane3 copies) still call it as a bare `python3` with no `[ -f ]` guard,
and a session launched with the previous lane hook set names it too:
deleting it first would turn every such Bash call into a hook error
(precedent: `remind_gate_readiness_sweep.py`, harmonic-forge#1777). Delete
this file once those callers are gone.

`main()` reads its stdin, prints nothing and exits 0, whatever the stdin.
"""
import sys


def main() -> None:
    sys.stdin.read()


if __name__ == "__main__":
    main()
