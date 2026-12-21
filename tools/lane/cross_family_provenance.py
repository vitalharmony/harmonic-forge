#!/usr/bin/env python3
"""Decide a cross-family review's provenance label from its envelope
(harmonic-forge#598 AC2/AC3, preclose finding 1).

The first version of this mechanism left the label to the agent's own reading
of the result, with three states written out in prose. Preclose inspection
found the state the prose had no name for: the call **runs, exits 0, returns
`status: ok`, and checks nothing** -- every assumption normalized down to
`uncheckable` because the reviewer could not reach the evidence from the `cwd`
it was given. The rule then told the reader `uncheckable` is "a real and
expected answer, not a failed call", and the report went out labelled
`cross-family`. One pass spent, zero cross-family checking, full cross-family
credit. That is exactly AC3's prohibited state, reached by a route AC3 did not
anticipate.

A label an agent derives by reading prose is a label that will sometimes be
derived wrong. So the label is computed here, from the envelope, and pasted.

**`uncheckable` is not failure -- but ALL-`uncheckable` is.** A single
uncheckable verdict beside a confirmed one is the mechanism working: the
reviewer said what it could not reach instead of confabulating. A report where
nothing at all was reached is indistinguishable in content from no call having
been made, so it gets the label that says so.

Receipts are an honesty mechanism against mistakes, not an authentication
boundary: same-account forgery is out of scope (operator ruling 2026-09-27,
F774).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

#: A tuple, not a set: membership by equality, so a non-hashable verdict (a
#: JSON list or object) is simply not checked instead of raising TypeError
#: (harmonic-forge#2064 preclose pass 1 finding 4).
_CHECKED = ("confirmed", "refuted")

#: Substrings that must never appear in a label except where THIS module put
#: them. Found live by the cross-family reviewer on this file's own second
#: invocation (harmonic-forge#598): the failure branch interpolates the
#: envelope's `stderr` -- which is the sibling CLI's output, not ours -- into
#: the reason text, so a process whose error message happened to contain
#: `cross-family (` produced a FALLBACK label carrying the cross-family
#: marker. Every downstream reader of these labels is a human eye or a grep,
#: and both are fooled by that. The reviewer demonstrated it rather than
#: arguing it, which is the difference the mechanism exists to buy.
_RESERVED_MARKERS = ("cross-family", "provenance:", "in-family")


def _redact(text: str) -> str:
    """Untrusted text, made safe to sit inside a label line."""
    flat = " ".join(str(text).split())
    # One case-insensitive substitution on the text itself (harmonic-forge#1561):
    # offsets taken from flat.lower() drift when a character's lowercase changes
    # length (U+0130), redacting the wrong span or never terminating.
    for marker in _RESERVED_MARKERS:
        flat = re.sub(re.escape(marker), "[redacted]", flat, flags=re.IGNORECASE)
    return flat

CROSS_FAMILY = "Red-team provenance: cross-family ({family} / {model})"

def model_family(model: object) -> str | None:
    """The agent family a model id belongs to, or None when unrecognized.

    harmonic-forge#848 AC8: used to refuse a cross-family label when the
    reviewer's family is the calling session's own. Unrecognized is None, and
    `classify` treats None as undecidable: it refuses the cross-family label
    rather than waving it through (sticky-wicket PATCH, preclose pass 2).
    """
    if not isinstance(model, str):
        return None
    m = model.casefold()
    if m.startswith("gpt-") or m.startswith("codex"):
        return "codex"
    if any(token in m for token in ("claude", "opus", "fable", "sonnet", "haiku")):
        return "claude"
    return None
FALLBACK = "Red-team provenance: in-family fallback ({own_model}) — {reason}"
NOT_TRIGGERED = (
    "Red-team provenance: in-family only ({own_model}) — cross-family branch "
    "not triggered"
)


def iter_envelopes(text: str):
    """Each JSON object in the stream, one per invoked family.

    A streaming decode, not `splitlines()`. ADR-007 calls this a "JSON-lines
    envelope" and the dispatch loop does emit one record per family -- but it
    builds them with `jq -n`, which PRETTY-PRINTS by default, so a real
    envelope spans a dozen-odd lines and a line-at-a-time parse reports every
    one of them as malformed. Measured against a live envelope, which is how
    this was found. `raw_decode` handles the pretty-printed form and the
    compact one identically, so this keeps working if the script ever gains
    `jq -c`.
    """
    decoder = json.JSONDecoder()
    index = 0
    length = len(text)
    while index < length:
        while index < length and text[index].isspace():
            index += 1
        if index >= length:
            return
        try:
            value, index = decoder.raw_decode(text, index)
        except ValueError:
            return
        if isinstance(value, dict):
            yield value


class CallerMismatch(Exception):
    """`--caller` named a family other than the calling session's own.

    An invocation error, not a review that could not run: the caller re-runs
    `cross_family_call.sh` with the right `--caller`. So no label is printed
    and nothing downstream can record it as a terminal fallback (sticky-wicket
    PATCH item 3, harmonic-forge#848 preclose pass 2 survivor 3)."""


def call_failure(envelope: dict) -> str | None:
    """Why this call checked nothing (it did not run, returned no verdicts, or
    every verdict is uncheckable), or None when it checked at least one
    assumption. The one owner of those branches: `classify` labels them, and
    `imc_waiver.imc_stop` reads them from the ledger (harmonic-forge#2064).
    No own-model test: whether the call was cross-family is not asked here."""
    status = envelope.get("status")
    if status != "ok" or not isinstance(envelope.get("report"), dict):
        detail = _redact(f"{status or 'no envelope'}, "
                         f"exit {envelope.get('exit_code', '?')}")
        # harmonic-forge#1557: the reviewer's own failure message (read from its
        # JSON stdout) comes first; stderr may hold only an unrelated warning.
        error = envelope.get("error")
        if isinstance(error, str) and error:
            detail += f" -- {_redact(error)[:300]}"
        stderr = envelope.get("stderr")
        if stderr:
            detail += f" -- {_redact(stderr)[:300]}"
        return f"cross-family call did not run: {detail}"

    assumptions = envelope["report"].get("assumptions")
    if not isinstance(assumptions, list) or not assumptions:
        return ("cross-family call returned no verdicts, so it produced "
                "nothing to weigh")

    checked = [a for a in assumptions
               if isinstance(a, dict) and a.get("verdict") in _CHECKED]
    if not checked:
        return (f"cross-family call ran but checked nothing: all "
                f"{len(assumptions)} verdict(s) uncheckable. The reviewer "
                f"could not reach the evidence -- check that --cwd named "
                f"the repository the artifact lives in, not an empty "
                f"scratch directory")
    return None


def classify(envelope: dict, model: str | None, own_model: str) -> str:
    """The provenance line for one envelope."""
    own_family = model_family(own_model)
    caller_family = envelope.get("caller_family")
    if own_family and caller_family and caller_family != own_family:
        raise CallerMismatch(
            f"--caller {caller_family} does not match the calling session's family "
            f"({own_family}, from --own-model {own_model}). Re-run cross_family_call.sh "
            f"with --caller {own_family}; no provenance label was printed, so nothing "
            f"was recorded.")
    if (reason := call_failure(envelope)):
        return FALLBACK.format(own_model=own_model, reason=reason)

    assumptions = envelope["report"]["assumptions"]
    checked = [a for a in assumptions
               if isinstance(a, dict) and a.get("verdict") in _CHECKED]

    family = envelope.get("family")
    # harmonic-forge#848 AC8: a review by the calling session's own family is
    # not cross-family, whatever --caller claimed. The caller is self-declared
    # on the command line, so the label checks the session's model instead.
    # An --own-model this cannot place in a family is undecidable, and
    # undecidable refuses the cross-family label (preclose pass 2 survivor 2).
    if own_family is None:
        return FALLBACK.format(
            own_model=own_model,
            reason=f"--own-model {own_model!r} names no known model family, so "
                   f"whether this review was cross-family cannot be decided -- pass "
                   f"the calling session's real model id",
        )
    if family and own_family == family:
        return FALLBACK.format(
            own_model=own_model,
            reason=f"the reviewer ({family}) is the calling session's own family, "
                   f"so this was not a cross-family check -- --caller must name the "
                   f"family that implemented the diff",
        )
    # harmonic-forge#848: the envelope records the model that actually ran,
    # for every family. `model` is only the caller-named fallback for a Codex
    # envelope written before Codex verify calls carried `verify_model`; it is
    # never put in another family's label, and with none named the label says
    # "unknown" rather than assume a model (harmonic-forge#1744).
    reviewer_model = envelope.get("verify_model") or (
        (model or "unknown") if family == "codex" else "unknown")
    label = CROSS_FAMILY.format(family=family, model=reviewer_model)
    unchecked = len(assumptions) - len(checked)
    return (f"{label} — {len(checked)} of {len(assumptions)} assumption(s) "
            f"checked with executed evidence"
            + (f", {unchecked} uncheckable" if unchecked else ""))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--envelope", required=True,
                        help="path to the JSON-lines envelope cross_family_call.sh wrote")
    parser.add_argument("--model", default=None,
                        help="fallback reviewer model, used only when the envelope "
                             "carries no verify_model (envelopes from before harmonic-forge#848); "
                             "omitted, such a label reads `unknown` (harmonic-forge#1744)")
    # harmonic-forge#848 preclose pass 2 survivor 1: required, never defaulted.
    # A default named one family, so an omitted flag certified that family's
    # self-review as cross-family.
    parser.add_argument("--own-model", required=True,
                        help="the calling session's model id (e.g. claude-opus-5-5, gpt-6-sol)")
    parser.add_argument("--not-triggered", action="store_true",
                        help="print the not-triggered label and exit; --envelope is ignored")
    args = parser.parse_args(argv)

    if args.not_triggered:
        print(NOT_TRIGGERED.format(own_model=args.own_model))
        return 0

    text = Path(args.envelope).read_text().strip()
    if not text:
        print(FALLBACK.format(own_model=args.own_model,
                              reason="cross-family call did not run: empty envelope"))
        return 0
    envelopes = list(iter_envelopes(text))
    if not envelopes:
        print(FALLBACK.format(
            own_model=args.own_model,
            reason="cross-family call did not run: envelope was not JSON"))
        return 0
    try:
        labels = [classify(envelope, args.model, args.own_model) for envelope in envelopes]
    except CallerMismatch as exc:
        print(f"cross_family_provenance: {exc}", file=sys.stderr)
        return 2
    for label in labels:
        print(label)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
