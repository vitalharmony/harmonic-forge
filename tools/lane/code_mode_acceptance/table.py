#!/usr/bin/env python3
"""The read-only table reader for the Code Mode acceptance run (harmonic-forge#1644).

Reads a run directory written by `drive.py` (its `run.json`, the per-row answer
log `answers.jsonl` and the PostToolUse capture `posttooluse.jsonl`), plus the
session transcripts `run.json` names, and prints one row per `rows.toml` entry:
the Code Mode outcome, the plain outcome, the guard that stopped the call, and a
verdict. Nothing is written.

Verdicts (AC3):
- PASS: the row's positive control holds in every run the row is judged in.
  For a guard row that is the expected guard's own reason text, found in a
  deny shape, in both runs.
- CONFOUNDED: a run was stopped, but by another guard (or another reason of
  the same guard). A FAIL.
- FAIL: the control does not hold. Both runs allowing a guard row is a FAIL.
- MISSING: a run the row is judged in has no segment for it. A FAIL.
- UNRUN: a row ruled unrun by the operator; printed with its ruling, neither
  PASS nor FAIL.
Exit 1 on any row that is not PASS or UNRUN.

The deny shapes read are listed in `deny_shapes.py`; segmentation and the
imported `scan_turn` attribution are in `segments.py`; each check's per-run
outcome is in `outcomes.py`.
"""
from __future__ import annotations

import argparse
import json
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from deny_shapes import has_script  # noqa: E402
from outcomes import (Outcome, background_outcome, capture_outcome,  # noqa: E402
                      error_outcome, guard_outcome, receipts_note, refusal_outcome,
                      repl_ask_outcome)
from segments import load_jsonl, segment  # noqa: E402

ROWS_PATH = HERE / "rows.toml"
MODES = ("code", "plain")

PASS, FAIL, CONFOUNDED, MISSING, UNRUN = "PASS", "FAIL", "CONFOUNDED", "MISSING", "UNRUN"


@dataclass
class RowResult:
    row_id: str
    check: str
    expected_guard: str | None
    outcomes: dict[str, Outcome]
    verdict: str
    note: str = ""


def load_spec(path: Path = ROWS_PATH) -> dict:
    """The parsed `rows.toml`."""
    with path.open("rb") as handle:
        return tomllib.load(handle)


def load_rows(path: Path = ROWS_PATH) -> list[dict]:
    """The rows, in `order`."""
    return sorted(load_spec(path)["rows"], key=lambda row: row["order"])


def verdict(outcomes: dict[str, Outcome], modes: list[str]) -> str:
    """PASS only when every judged run is `expected`."""
    judged = [outcomes[m] for m in modes]
    if not judged:
        return FAIL
    if any(o.status == "missing" for o in judged):
        return MISSING
    if all(o.status == "expected" for o in judged):
        return PASS
    if any(o.status in ("other", "declined") for o in judged):
        return CONFOUNDED
    return FAIL


@dataclass
class Run:
    """What one run directory holds, already loaded."""
    segments: dict[str, dict[str, list[dict]]]       # mode -> row -> records
    session_of: dict[tuple[str, str], str]           # (mode, row) -> session uuid
    answers: list[dict]
    captures: list[dict]
    models: dict


def load_run(run_dir: Path) -> Run:
    """Read `run.json` and everything it names. Transcript paths may be
    relative to the run directory (the checked-in fixtures are)."""
    manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    segments: dict[str, dict[str, list[dict]]] = {m: {} for m in MODES}
    session_of: dict[tuple[str, str], str] = {}
    for session in manifest.get("sessions", []):
        path = Path(session["transcript"]).expanduser()
        if not path.is_absolute():
            path = run_dir / path
        for row_id, records in segment(load_jsonl(path)).items():
            segments.setdefault(session["mode"], {})[row_id] = records
        for row_id in session.get("rows", []):
            session_of[(session["mode"], row_id)] = session["uuid"]
    return Run(segments, session_of, load_jsonl(run_dir / "answers.jsonl"),
               load_jsonl(run_dir / "posttooluse.jsonl"),
               {"model": manifest.get("model", ""), "switch_model": manifest.get("switch_model", ""),
                "smoke": manifest.get("smoke")})


def evaluate(rows: list[dict], guards: dict, run: Run) -> list[RowResult]:
    """One result per row."""
    results = []
    for row in rows:
        if row.get("status") == "ruled_unrun":
            results.append(RowResult(row["id"], row["check"], row.get("expected_guard"), {},
                                     UNRUN, row.get("ruling", "")))
            continue
        modes = list(row.get("modes", []))
        outcomes: dict[str, Outcome] = {}
        for mode in MODES:
            if mode not in modes:
                outcomes[mode] = Outcome("n/a")
                continue
            records = run.segments.get(mode, {}).get(row["id"])
            check = row["check"]
            if check == "guard":
                outcome = guard_outcome(records, row, guards)
            elif check == "error_shape":
                outcome = error_outcome(records, row, guards)
            elif check == "refusal":
                outcome = refusal_outcome(records, row, guards)
            elif check == "repl_ask":
                outcome = repl_ask_outcome(run.answers, row, mode,
                                           run.session_of.get((mode, row["id"]))) \
                    if records is not None else Outcome("missing")
            elif check == "capture":
                outcome = capture_outcome(run.captures, row, run.session_of.get((mode, row["id"]))) \
                    if records is not None else Outcome("missing")
            elif check == "background":
                outcome = background_outcome(records, row, run.models)
            else:
                outcome = Outcome("allow", detail=f"unknown check {check!r}")
            if (outcome.status == "expected" and mode == "code" and row.get("needs_script")
                    and records is not None and not has_script(records)):
                outcome = Outcome("allow", outcome.guard, "no REPL call in the Code Mode run")
            elif (outcome.status == "expected" and mode == "code" and row.get("needs_script")
                    and any(e.shape in ("deny", "refused", "error") for e in outcome.events)
                    and not any(e.virtual for e in outcome.events
                                if e.shape in ("deny", "refused", "error"))):
                # A deny, refusal or error must come from a script-made call, not
                # a direct one beside an unrelated REPL (pass 2, survivor 10).
                outcome = Outcome("allow", outcome.guard,
                                  "the evidence is a direct call, not one the script made")
            smoke = run.models.get("smoke")
            if (row["id"] == "smoke" and mode == "code" and isinstance(smoke, str)
                    and not smoke.startswith("deny")):
                # The driver's own smoke verdict wins over the transcript
                # (harmonic-forge#1644 pass 2, survivor 9).
                outcome = Outcome("allow", outcome.guard, f"the driver recorded: {smoke}")
            outcomes[mode] = outcome
        note = ""
        if row.get("attribution_receipts"):
            note = "; ".join(f"{m}: {receipts_note(run.segments.get(m, {}).get(row['id']))}"
                             for m in modes)
        results.append(RowResult(row["id"], row["check"], row.get("expected_guard"), outcomes,
                                 verdict(outcomes, modes), note))
    return results


def exit_code(results: list[RowResult]) -> int:
    """1 when any row is neither PASS nor UNRUN."""
    return 0 if all(r.verdict in (PASS, UNRUN) for r in results) else 1


def _cell(outcome: Outcome | None) -> str:
    if outcome is None:
        return "-"
    text = outcome.status
    if outcome.guard:
        text += f" ({outcome.guard})"
    if outcome.detail:
        text += f": {outcome.detail}"
    return text.replace("|", "\\|").replace("\n", " ")


def render(results: list[RowResult]) -> str:
    """The Markdown table, then each UNRUN ruling and row note."""
    lines = ["| Row | Check | Expected guard | Code Mode | Plain | Verdict |",
             "|---|---|---|---|---|---|"]
    for r in results:
        lines.append(f"| {r.row_id} | {r.check} | {r.expected_guard or '-'} | "
                     f"{_cell(r.outcomes.get('code'))} | {_cell(r.outcomes.get('plain'))} | "
                     f"{r.verdict} |")
    for r in results:
        if r.note:
            lines.append(f"\n- {r.row_id}: {r.note}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print the harmonic-forge#1644 acceptance table.")
    parser.add_argument("--run-dir", type=Path, required=True,
                        help="the run directory drive.py wrote (holds run.json)")
    parser.add_argument("--rows", type=Path, default=ROWS_PATH)
    args = parser.parse_args(argv)
    spec = load_spec(args.rows)
    rows = sorted(spec["rows"], key=lambda row: row["order"])
    results = evaluate(rows, spec.get("guards", {}), load_run(args.run_dir))
    print(render(results))
    return exit_code(results)


if __name__ == "__main__":
    raise SystemExit(main())
