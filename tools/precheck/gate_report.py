#!/usr/bin/env python3
"""The sanctioned reader of the precheck gate's `decisions.jsonl`
(harmonic-forge#1448 AC3/AC4).

Counts only: `<tool>\\t<mode>\\t<class>\\t<outcome>\\t<count>` over a window,
plus a totals line. Never a command, argv, fp, tuid, session or ts. Tool, mode
and class are printed only when the registry names them (an outside family's
name for a `guarded-elsewhere` row too); anything else prints
`<unregistered>`, so a corrupt or hostile row cannot inject text.

New cases (AC3): every `ran-failed` whose joined gate row (same session and
tuid) is `allowed-receipt`, every `refused-backstop`, every `error`, and every
tool|mode pair never seen before. `--new-cases` prints one `protocol-failure`
capture line per case (AC4); `--mark-seen` records the printed cases and the
pairs in `<store>/report-seen.json` so the next tick does not print them
again. The first run seeds the pairs from all history without flagging them;
every later run judges cases from the last marked run (`last_run`) or the
`--since` window, whichever is older, and marks seen only the pairs in it.

The store is `gate_receipt.store_dir()`, outside forge (AC5); no network.

    python3 ~/harmonic-forge/tools/precheck/gate_report.py [--since 7d|24h] [--new-cases] [--mark-seen]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "tools" / "registry"))

import decision_row  # noqa: E402
import gate_receipt  # noqa: E402

MASK = "<unregistered>"
CAPTURE = "python3 ~/harmonic-forge/tools/memory/capture_failure.py"
WINDOW = re.compile(r"^(\d+)([dh])$")


def window_seconds(text: str) -> int:
    found = WINDOW.match(text)
    if not found:
        raise argparse.ArgumentTypeError(f"--since takes <N>d or <N>h, not {text!r}")
    return int(found.group(1)) * (86400 if found.group(2) == "d" else 3600)


def names() -> tuple[set[str], set[str], set[str]]:
    """Every tool, mode and class name the registry declares."""
    reg = gate_receipt.registry()
    tools, modes, classes = set(), set(), set()
    for tool in reg.get("tools", []):
        tools.add(tool["path"])
        for mode in tool.get("modes", []):
            modes.add(mode.get("name"))
            if mode.get("class"):
                classes.add(mode["class"])
    for family in reg.get("outside", []):
        if isinstance(family, dict):
            for key in ("family", "name"):
                if isinstance(family.get(key), str):
                    tools.add(family[key])
            if isinstance(family.get("class"), str):
                classes.add(family["class"])
    return tools, modes, classes


#: A log line longer than this is skipped unparsed (harmonic-forge#1448 pass 2);
#: the one limit `budget`'s scan applies too (harmonic-forge#1770).
LINE_MAX_BYTES = decision_row.LINE_MAX_BYTES


def _lines(path: Path) -> list[bytes]:
    """Every line of `path` up to LINE_MAX_BYTES; a longer line is consumed in
    bounded chunks and dropped, never held whole."""
    out: list[bytes] = []
    with path.open("rb") as fh:
        while True:
            line = fh.readline(LINE_MAX_BYTES + 1)
            if not line:
                return out
            if len(line) > LINE_MAX_BYTES and not line.endswith(b"\n"):
                while line and not line.endswith(b"\n"):
                    line = fh.readline(LINE_MAX_BYTES + 1)
                continue
            out.append(line)


def rows() -> list[dict]:
    path = gate_receipt.store_dir() / "decisions.jsonl"
    try:
        lines = _lines(path)
    except OSError:
        return []
    out = []
    for line in lines:
        data = decision_row.parse_line(line)  # the parse `budget`'s scan shares (harmonic-forge#1770)
        # A row is untrusted data: a wrong-typed join key (unhashable) or ts
        # is skipped rather than crashing the belt tick.
        if isinstance(data, dict) and isinstance(data.get("ts"), (int, float)) \
                and not isinstance(data.get("ts"), bool) \
                and all(data.get(k) is None or isinstance(data.get(k), str)
                        for k in ("session", "tuid", "tool", "mode", "outcome")):
            # harmonic-forge#1738 AC3: a malformed caller is treated as absent.
            if "caller" in data and not valid_caller(data["caller"]):
                del data["caller"]
            out.append(data)
    return out


#: harmonic-forge#1738 AC3: a printed caller string keeps only these, capped.
_CALLER_CHARS = re.compile(r"[^A-Za-z0-9._-]")
CALLER_STR_MAX = 32
#: A chain longer than this is not one `gate_receipt._caller` writes.
CALLER_CHAIN_MAX = 64


def valid_caller(caller: object) -> bool:
    """The shape `gate_receipt._caller` writes: `chain` (a list of
    {comm: str|None, sid: bool|None}), `orphaned` (bool|None), `lane` and `cwd`
    (str|None), and no other key."""
    if not isinstance(caller, dict) or set(caller) != {"chain", "orphaned", "lane", "cwd"}:
        return False
    chain = caller["chain"]
    if not isinstance(chain, list) or len(chain) > CALLER_CHAIN_MAX:
        return False
    for link in chain:
        if not isinstance(link, dict) or set(link) != {"comm", "sid"}:
            return False
        if not (link["comm"] is None or isinstance(link["comm"], str)):
            return False
        if not (link["sid"] is None or isinstance(link["sid"], bool)):
            return False
    return (caller["orphaned"] is None or isinstance(caller["orphaned"], bool)) \
        and all(caller[k] is None or isinstance(caller[k], str) for k in ("lane", "cwd"))


def _clean(value: object) -> str:
    return _CALLER_CHARS.sub("", str(value))[:CALLER_STR_MAX] or "-"


def caller_text(caller: dict | None) -> str:
    """`caller=comm:yes>comm:no>... orphaned=... lane=... cwd=...`, each
    string reduced to [A-Za-z0-9._-] and 32 characters (AC3)."""
    if not caller:
        return "caller=unknown"
    flag = {True: "yes", False: "no", None: "unknown"}
    chain = ">".join(f"{_clean(link['comm']) if link['comm'] is not None else 'unknown'}:"
                     f"{flag[link['sid']]}" for link in caller["chain"]) or "-"
    orphaned = {True: "true", False: "false", None: "unknown"}[caller["orphaned"]]
    lane = _clean(caller["lane"]) if caller["lane"] is not None else "-"
    cwd = _clean(caller["cwd"]) if caller["cwd"] is not None else "-"
    return f"caller={chain} orphaned={orphaned} lane={lane} cwd={cwd}"


def seen_path() -> Path:
    return gate_receipt.store_dir() / "report-seen.json"


class SeenUnreadable(Exception):
    """report-seen.json exists but cannot be read or parsed."""


def read_seen() -> dict | None:
    """None only when the file is missing (a genuine first run); a present but
    unreadable or corrupt file raises SeenUnreadable, never reads as first run."""
    try:
        text = seen_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise SeenUnreadable(str(exc)) from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise SeenUnreadable(str(exc)) from exc
    if not isinstance(data, dict):
        raise SeenUnreadable("not a JSON object")
    for key in ("pairs", "cases"):
        if key in data and not isinstance(data[key], list):
            raise SeenUnreadable(f"{key} is not a list")
    last = data.get("last_run")
    return {"pairs": [p for p in data.get("pairs", []) if isinstance(p, str)],
            "cases": [c for c in data.get("cases", []) if isinstance(c, str)],
            "last_run": last if isinstance(last, (int, float)) and not isinstance(last, bool) else None}


def write_seen(seen: dict) -> None:
    path = seen_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".report-seen.")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"pairs": sorted(set(seen["pairs"])), "cases": sorted(set(seen["cases"])),
                   "last_run": seen.get("last_run")}, fh)
    os.replace(tmp, path)


def case_key(row: dict) -> str:
    """One case per row, except a sessionless backstop refusal (harmonic-forge#1738
    AC3): keyed by tool, mode and caller (its ancestors' names and LANE), so a
    recurring sessionless caller is one case, not one per fingerprint."""
    if row.get("outcome") == "refused-backstop" and row.get("reason") == "no-session":
        # Sticky-wicket PATCH: the key is the same normalized caller the tick
        # prints, so two callers that print differently are never one case.
        raw = f"no-session|{row.get('tool')}|{row.get('mode')}|{caller_text(row.get('caller'))}"
    else:
        raw = f"{row.get('session')}|{row.get('tuid')}|{row.get('outcome')}|{row.get('ts')!r}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _pair(row: dict) -> str:
    return f"{row.get('tool')}|{row.get('mode')}"


class Masker:
    def __init__(self) -> None:
        self.tools, self.modes, self.classes = names()

    def __call__(self, row: dict) -> tuple[str, str, str]:
        tool, mode, klass = row.get("tool"), row.get("mode"), row.get("class")
        return (tool if isinstance(tool, str) and tool in self.tools else ("-" if tool is None else MASK),
                mode if isinstance(mode, str) and mode in self.modes else ("-" if mode is None else MASK),
                klass if isinstance(klass, str) and klass in self.classes else ("-" if klass is None else MASK))


OUTCOMES = {"precheck", "allowed-receipt", "allowed-override", "refused", "guarded-elsewhere",
            "error", "ran-ok", "ran-failed", "refused-backstop", "prompt", "budget-shadow",
            # harmonic-forge#1293: the provenance step's rows.
            "refused-provenance", "allowed-provenance", "allowed-provenance-override",
            # The value and claim checks' shadow record (amendment item 4): the call proceeded.
            "would-refuse"}
#: harmonic-forge#1770: the shadow denial budget's rows. Never a new case or a
#: pair (the explicit skip in `new_cases`, not membership in OUTCOMES, keeps
#: them out), and `prompt` rows stay out of the default table and its total.
BUDGET_OUTCOMES = frozenset({"prompt", "budget-shadow"})


def _outcome(row: dict) -> str:
    value = row.get("outcome")
    return value if value in OUTCOMES else MASK


def new_cases(all_rows: list[dict], recent: list[dict], seen: dict | None) -> tuple[list[dict], set[str]]:
    """The new-case rows in `recent`, and the pairs to mark seen: all history
    on a first run (silent seeding), otherwise only the pairs in `recent`, the
    same window the cases were judged in, so a pair is never marked seen
    without having been reported."""
    every_pair = {_pair(r) for r in (all_rows if seen is None else recent)
                  if r.get("mode") and r.get("outcome") not in BUDGET_OUTCOMES}
    known_pairs = set(every_pair) if seen is None else set(seen["pairs"])
    known_cases = set() if seen is None else set(seen["cases"])
    # Every gate row counts: one command can log several under one tuid.
    receipted = {(r.get("session"), r.get("tuid")) for r in all_rows
                 if r.get("tuid") and r.get("outcome") == "allowed-receipt"}
    cases, flagged_pairs, added = [], set(), set()
    for r in recent:
        outcome = r.get("outcome")
        if outcome in BUDGET_OUTCOMES:
            continue
        hit = (outcome == "ran-failed" and (r.get("session"), r.get("tuid")) in receipted) \
            or outcome in ("refused-backstop", "error")
        pair = _pair(r)
        if not hit and r.get("mode") and pair not in known_pairs and pair not in flagged_pairs:
            hit = True
            flagged_pairs.add(pair)
        if hit and case_key(r) not in known_cases and case_key(r) not in added:
            cases.append(r)
            added.add(case_key(r))
    return cases, every_pair


_FAILURE_CLASSES = Path(__file__).resolve().parents[1] / "memory" / "failure_classes.json"


def _capture_tool(tool: str) -> str:
    """The name capture_failure.py accepts (harmonic-forge#1461): the registry
    path's stem when it is on the interim tool list, else the `bash-string`
    pseudo-tool."""
    try:
        listed = set(json.loads(_FAILURE_CLASSES.read_text(encoding="utf-8")).get("interim_tools") or [])
    except (OSError, ValueError):
        listed = set()
    stem = Path(tool).stem
    return stem if stem in listed else "bash-string"


def _capture_class(klass: str) -> str:
    """An effect class is not a failure class; capture_failure.py accepts
    `other:<name>` with `[a-z][a-z0-9-]*` (harmonic-forge#1461)."""
    name = re.sub(r"[^a-z0-9-]+", "-", str(klass or "").lower()).strip("-")
    return f"other:{name}" if name and name[0].isalpha() else "other:precheck"


def capture_line(row: dict, mask: Masker) -> str:
    tool, mode, klass = mask(row)
    outcome = _outcome(row)
    # harmonic-forge#1738 AC3: a sessionless refusal prints who made it.
    who = (f" reason=no-session {caller_text(row.get('caller'))}"
           if outcome == "refused-backstop" and row.get("reason") == "no-session" else "")
    return (f"tool={tool} mode={mode} outcome={outcome}{who} -> {CAPTURE} --tool {_capture_tool(tool)} "
            f"--class {_capture_class(klass)} "
            f'--probe "<fill in>" --caught-by hook --rule-existed rule --rule-ref harmonic-forge#1291 '
            f'--expected "<fill in>" --happened "precheck gate {outcome} on {tool} {mode}"')


def print_budget(all_rows: list[dict], cutoff: float, mask: Masker) -> None:
    """Counts only: per masked key, the number of runs, the longest, how many
    reached 3, 5 and 10, and the run-length distribution (`length:count`);
    then two raw window counts side by side, the runs that reached 3 and the
    `budget-shadow` rows, with nothing matched between them (harmonic-forge#1770
    sticky-wicket PATCH, survivor 2: their gap is the online check's misses);
    then the no-session bucket and the sessions with no operator prompt row.
    Never a session, fp, tuid or argv field. Runs are counted over the whole
    log and reported when they end inside the window (harmonic-forge#1770
    pass 1); shadow rows are counted when they were written inside it."""
    import budget  # noqa: PLC0415

    recent = [r for r in all_rows if r["ts"] >= cutoff]
    found = budget.runs(all_rows, since=cutoff)
    print("tool\tmode\tclass\truns\tlongest\treached-3\treached-5\treached-10\tdistribution")
    per_key: dict[tuple, list[int]] = {}
    for key, lengths in found["runs"].items():
        masked = mask({"tool": key[0], "mode": key[1], "class": key[2]})
        per_key.setdefault(masked, []).extend(lengths)
    for masked in sorted(per_key):
        lengths = per_key[masked]
        spread = ",".join(f"{n}:{lengths.count(n)}" for n in sorted(set(lengths)))
        print("\t".join([*masked, str(len(lengths)), str(max(lengths)),
                         *(str(sum(1 for n in lengths if n >= t)) for t in (3, 5, 10)), spread]))
    reached = sum(1 for lengths in found["runs"].values() for n in lengths if n >= budget.THRESHOLD)
    print(f"runs reaching 3\t{reached}")
    print(f"budget-shadow rows\t{sum(1 for r in recent if r.get('outcome') == 'budget-shadow')}")
    print(f"no-session refusals (not counted as runs)\t{found['no_session']}")
    print(f"sessions refusing with no operator prompt row\t{found['sessions_without_prompt']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Counts-only report of the precheck gate's decisions.")
    parser.add_argument("--since", type=window_seconds, default=window_seconds("7d"))
    parser.add_argument("--new-cases", action="store_true", help="print only the new cases")
    parser.add_argument("--mark-seen", action="store_true", help="remember the printed cases")
    parser.add_argument("--budget", action="store_true",
                        help="print the shadow denial budget's run-length counts (harmonic-forge#1770)")
    args = parser.parse_args(argv)
    all_rows = rows()
    started = time.time()
    cutoff = started - args.since
    recent = [r for r in all_rows if r["ts"] >= cutoff]
    mask = Masker()
    if args.budget:
        print_budget(all_rows, cutoff, mask)
        return 0
    notices = []
    try:
        try:
            seen = read_seen()
        except SeenUnreadable:
            raise
        except Exception as exc:  # noqa: BLE001 -- a belt tick never crashes on seen-state
            raise SeenUnreadable(str(exc)) from exc
    except SeenUnreadable:
        # Never re-seed from a corrupt file: treat no pair as seen.
        seen = {"pairs": [], "cases": []}
        notices.append("gate_report: seen-state unreadable (report-seen.json); no pair treated as seen")
    for notice in notices:
        print(notice)
    # Cases are judged since the last marked run when that is older than the
    # --since window, so a gap between ticks never hides a case or a pair.
    last_run = seen.get("last_run") if seen else None
    since_last = recent if last_run is None or last_run >= cutoff \
        else [r for r in all_rows if r["ts"] >= last_run]
    cases, every_pair = new_cases(all_rows, since_last, seen)
    if not args.new_cases:
        tabled = [r for r in recent if r.get("outcome") != "prompt"]
        counts = Counter((*mask(r), _outcome(r)) for r in tabled)
        for key in sorted(counts):
            print("\t".join([*key, str(counts[key])]))
        print(f"total\t{len(tabled)}")
        if cases:
            print(f"new cases\t{len(cases)}")
    for r in cases:
        if args.new_cases:
            print(capture_line(r, mask))
    if args.mark_seen:
        state = seen or {"pairs": [], "cases": []}
        state["pairs"] = sorted(set(state["pairs"]) | every_pair)
        state["cases"] = sorted(set(state["cases"]) | {case_key(r) for r in cases})
        state["last_run"] = started
        try:
            write_seen(state)
        except OSError as exc:
            print(f"gate_report: seen-state not written ({exc.strerror or exc})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
