#!/usr/bin/env python3
"""Retired Stop hook, kept as an exit-0 no-op (harmonic-forge#1777).

It reminded a high-tier lane to downshift (`/model sonnet`) after deep work
(F769). The operator retired it in decision 186, and #1777 unwired it from
forge `.claude/settings.json` and `tools/lane/lane_hooks.json`. Nothing wires
it now.

It is kept only because `lane_hookset.py validate` refuses a hook set that
names a script missing under the forge root, and every checkout older than
#1777 (the lane2, lane3 and release checkouts, and any open worktree) still
names it in its set: deleting it first would fail those launches against the
deployed forge root. Deleting this file is a follow-up, once no such checkout
remains.

`main()` reads nothing and prints nothing, whatever its stdin.
"""


def main() -> None:
    return


if __name__ == "__main__":
    main()
