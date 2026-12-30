# Code standard

What good code is in every repo that uses this forge. The file-size check and the
handoff template point here; no session loads this page at its start.

## Goals

Every design meets every minimum. The order only decides between designs that
meet them all.

1. **Trustworthy.** The required behavior works. There is no known unacceptable
   security, privacy or data-loss risk. Any change to stored data can be undone
   or recovered.
2. **Verifiable.** Every behavior that matters has an automated test proven to
   fail when the behavior breaks, and a failure says what went wrong. A design
   never replaces a visible failure with a hidden one: if it can fail without
   anyone seeing, it needs a check that reports it, or another design.
3. **Easy to understand and change.** One responsibility per file. No new
   circular dependencies. Comments say why, and stay true. Types are declared
   where parts meet. A competent newcomer can follow it. Within this goal, low
   coupling comes first, then clarity, then simplicity, then consistency. Once
   the minimum is met, a simpler design beats further splitting.
4. **Efficient.** Page loads and hook waits stay inside the time budget the
   operator has set. None is set yet (harmonic-forge#2026).

## Consequence levels

| Level | What it covers | Proof it needs |
|---|---|---|
| High | security, data loss, writes to stored data, hooks that guard lanes: always high | tested against the real thing, and proven to fail |
| Normal | features people use | a behavior test proven to fail once, when it is written |
| Low | wording, layout, one-off scripts | a check or a look |

One-time work (a migration, a cutover, a throwaway script) needs a recorded
before-and-after comparison instead of a lasting test.

Coverage is a hint about changed lines. It is not proof, and it never blocks.

## Reading GitHub

<!-- R-0487 -->
New forge code that needs a read `tools/gh/gh_read.py` offers uses it. Gates and
grant checks still read live.
<!-- /R-0487 -->

## Checks

These rules are for the code checks built under harmonic-forge#2275. The
file-size check is the first; the others are not built yet.

Each check has one of three strengths. **Refuse** is for a plain fact with no
good excuse. **Ask** passes once a written reason is there, and a reviewer
judges the reason. **Report** is shown and never stops work. Each of them
compares the branch with `main`, runs from the same script in CI and in the local check,
and says what a real fix looks like, not only the number.

## Who may change this

<!-- R-0488 -->
A reviewer may accept a written reason on one piece of code. Only the operator
changes a goal, a threshold, a check's strength or the repos a check covers, and
each such change is recorded in the table below with its date and reason.
<!-- /R-0488 -->

| Date | Change | Reason |
|---|---|---|
| 2026-12-28 | First version. It replaces the 80% line-coverage rule. | Coverage does not show that a test would catch a break. |
