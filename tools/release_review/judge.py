#!/usr/bin/env python3
"""The review's briefs, decision list and stop rule (harmonic-forge#1789).

    judge.py briefs --folder <review> --denied <file> --out <new folder> [--module memory|harness]...
    judge.py decide --folder <review> --items <file>
    judge.py stop   --findings <file> --round <n> [--envelope <file>]

`briefs` writes one file per judge that has rows in `diff.json`, and always one
per module. `decide` turns the synthesis agent's items into what the operator
is asked. `stop` says whether another refute round runs. It starts no program
and no agent, and uses no network.

Exit 0 done, 2 refused: a number above its cap, or an input that does not fit.
"""
from __future__ import annotations

import argparse
import json
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cuts
import ledger
import measure
import review_preflight

sys.path.insert(0, str(measure.FORGE / "tools" / "gh"))
import preclose_passes
sys.path.insert(0, str(measure.FORGE / "tools" / "lane"))
import cross_family_provenance

MODULES = ("memory", "harness")
#: The most one review may use of each.
CAPS = {"judges": review_preflight.AGENT_CAP, "synthesis": 1, "cross-family": 1, "modules": len(MODULES),
        "decisions": 10}
#: A kind no judge names goes to `platform`: a declined memory or adoption item has one.
JUDGES = {"backlog": ("issue",), "code": ("area", "code", "work"),
          "platform": ("dependency", "state", "script", "review", "rule", "check")}
HARNESS = ("rule", "check")
THREAT_MODEL = "good-faith"
_TEXT = {"type": "string"}
_ITEMS = {"type": "array", "items": {
    "type": "object", "required": ["id", "repo", "change", "signal", "verdict", "recommendation"],
    "properties": {"id": cuts._ENTRY["properties"]["id"], "repo": cuts._ENTRY["properties"]["repo"], "change": _TEXT, "signal": {"type": ["number", "null"]},
                   "verdict": {"type": "string", "enum": list(cuts.VERDICTS)}, "recommendation": _TEXT,
                   "when": {}, "routine": {}}, "additionalProperties": {}}}

TASK = """You are one judge of a release review. Judge only the rows below. Run no scan, no count
and no gated command: every number you need is in the files named here. Never try a denied
tool, or another form of a denied command.

Give each row one verdict: keep, fix, adopt, borrow or retire. Each verdict cites a file and
a line that you read. Return one item per row: its id, its repo, the verdict, the change in one
line, the number behind it (its signal, or null), the file and line, and your recommendation."""
MEMORY = """## Module: memory

Method: the `memory-triage` skill, which is read-only. Follow it, and copy nothing from it here.
Its counts are the DUP and FOLD lines of the review's report, from
`python3 tools/memory/memory_triage.py --counts`. The index budget is what
`python3 tools/memory/memory_lint.py` reports for `MEMORY.md`: its lines, its bytes and each
section's share. Say which index lines to remove, not only which to add. Write an item's id
as `memory:<file name>` and its repo as `host`."""
HARNESS_TEXT = """## Module: harness

The registry holds {rules} rules, and {hooked} of them name a hook (`{registry}`).
Sort every rule that names no hook into one of three piles, with a reason:
1. enforce it in a tool;
2. load it by role digest;
3. delete it.

Then list the rules and the guards to remove, not only what to add."""


class Refused(ValueError):
    """The call cannot run as asked (exit 2)."""


def _cap(name: str, asked: int) -> None:
    if not 0 <= asked <= CAPS[name]:
        raise Refused(f"{name}: {asked} is outside 0 to its cap of {CAPS[name]}")


def _json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused(f"cannot read {path}: {exc}") from None


def _diff(folder: Path) -> dict:
    found = _json(folder / ledger.DIFF)
    if not isinstance(found, dict) or not all(isinstance(one, dict) for one in found.values()):
        raise Refused(f"{folder / ledger.DIFF} is not a review's diff")
    return found


def _id(item: str | dict) -> str:
    return item if isinstance(item, str) else item["id"]


def judge_of(row_id: str, modules: list[str]) -> str:
    kind = row_id.partition(":")[0]
    if "harness" in modules and kind in HARNESS:
        return "harness"
    return next((judge for judge, kinds in JUDGES.items() if kind in kinds), "platform")


def slices(diff: dict, modules: list[str]) -> dict[str, dict]:
    """`{judge: {repo: {list name: its items}}}`. A baseline repo has no list."""
    found: dict[str, dict] = {module: {} for module in modules}
    for repo, compared in diff.items():
        for name, items in compared.items():
            for item in items if isinstance(items, list) else ():
                mine = found.setdefault(judge_of(_id(item), modules), {})
                mine.setdefault(repo, {}).setdefault(name, []).append(item)
    return found


def _measured(mine: dict, rows: list[dict], entries: list[dict]) -> dict:
    """What the review holds on one judge's targets, and on no other's."""
    wanted = {(_id(item), repo) for repo, lists in mine.items() for items in lists.values() for item in items}
    return {"rows": [row for row in rows if (row["id"], row["repo"]) in wanted],
            "declined": [entry for entry in entries if (entry["id"], entry["repo"]) in wanted]}


def _files(mine: dict, measured: dict) -> list[str]:
    sources = [item for lists in mine.values() for items in lists.values() for item in items if isinstance(item, dict)]
    named = [one.get("files") for one in [*sources, *(row["measurements"] for row in measured["rows"])]]
    return sorted({name for files in named if isinstance(files, list) for name in files})


def _harness_text() -> str:
    path = measure.FORGE / "tools" / "rules" / "registry.toml"
    try:
        rules = tomllib.loads(path.read_text(encoding="utf-8"))["rule"]
        return HARNESS_TEXT.format(rules=len(rules), hooked=sum(bool(rule.get("hooks")) for rule in rules),
                                   registry=path)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise Refused(f"rule registry {path}: {type(exc).__name__}: {exc}") from None


def _brief(judge: str, mine: dict, files: list[str], denied: str, measurements: Path) -> str:
    parts = [f"# Judge: {judge}", TASK]
    if judge == "memory":
        parts.append(MEMORY)
    if judge == "harness":
        parts.append(_harness_text())
    if mine:
        parts += ["## Rows", "```json\n" + json.dumps(mine, indent=1) + "\n```",
                  "## Files they name", "\n".join(f"- {name}" for name in files) or "none"]
    parts += ["## Denied tools", denied.strip() or "none", "## Measurements",
              f"`{measurements}`: the ledger's row for each id above, and any earlier decline of it. An id "
              "with no row there was not found by this review."]
    return "\n\n".join(parts) + "\n"


def briefs(args: argparse.Namespace) -> list[str]:
    for name, asked in (("judges", args.judges), ("synthesis", args.synthesis), ("cross-family", args.cross_family),
                        ("modules", len(args.module)), ("decisions", args.decisions)):
        _cap(name, asked)
    folder, out = args.folder.expanduser().resolve(), args.out.expanduser().resolve()
    modules = list(dict.fromkeys(args.module))
    found = slices(_diff(folder), modules)
    if not found:
        return ["no brief: this review only records a starting point, or nothing changed, and no module was asked for"]
    if len(found) > args.judges:
        raise Refused(f"judges: {len(found)} have rows ({', '.join(sorted(found))}), and --judges is {args.judges}")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise Refused(f"{out} is not an empty folder")
    try:
        denied = args.denied.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise Refused(f"denied-tool list {args.denied}: {exc}") from None
    written = _json(folder / ledger.LEDGER)
    ledger.check(written)
    entries, texts = cuts.load(folder.parent), {}
    for judge, mine in sorted(found.items()):
        measured = _measured(mine, written["rows"], entries)
        name = f"{judge}-measurements.json"
        texts[name] = json.dumps(measured, indent=1) + "\n"
        texts[f"{judge}.md"] = _brief(judge, mine, _files(mine, measured), denied, out / name)
    out.mkdir(parents=True, exist_ok=True)
    for name, text in texts.items():
        (out / name).write_text(text, encoding="utf-8")
    return [f"wrote {out / judge}.md" for judge in sorted(found)]


def _shown(item: dict, entry: dict | None) -> str:
    when = "NOW" if item.get("when") == "NOW" else "DEFERRED"
    text = (f"[{when}] {item['verdict']} {item['id']} ({item['repo']}): {item['change']}. "
            f"Recommendation: {item['recommendation']}")
    if entry:
        text += f" ({entry['status']} on {entry['date'][:10]} as {entry['verdict']}: {entry['reason']})"
    return cuts.one_line(text)


def decide(args: argparse.Namespace) -> list[str]:
    _cap("decisions", args.decisions)
    folder = args.folder.expanduser().resolve()
    items, entries = _json(args.items), cuts.load(folder.parent)
    if error := ledger.schema_error(items, _ITEMS, "items"):
        raise Refused(error)
    rose = {(_id(one), repo) for repo, compared in _diff(folder).items() for one in compared.get("rose", [])}
    routine, asked, suppressed = [], [], []
    for item in items:
        entry = cuts.find(entries, item["id"], item["repo"])
        if not cuts.admits(entry, item["verdict"], item["signal"]):
            suppressed.append(f"{item['id']} ({item['repo']}), {item['verdict']}, declined {entry['date'][:10]}")
        else:
            (routine if item.get("routine") is True else asked).append((item, _shown(item, entry)))
    asked.sort(key=lambda one: (one[0]["id"], one[0]["repo"]) not in rose)  # stable: the order given is kept
    lines = [f"{number}. {text}" for number, (_, text) in enumerate(asked[:args.decisions], 1)]
    if held := asked[args.decisions:]:
        lines.append(f"held: {len(held)}: " + ", ".join(f"{item['id']} ({item['repo']})" for item, _ in held))
    if routine:
        lines += [f"routine, one answer for all {len(routine)}:", *(f"- {text}" for _, text in routine)]
    if suppressed:
        lines += ["suppressed, already declined:", *(f"- {text}" for text in suppressed)]
    return lines or ["no decision"]


def _raised(path: Path) -> int:
    """How many findings and refuted assumptions the outside review returned. A failed call is refused."""
    try:
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError) as exc:
        raise Refused(f"cannot read {path}: {exc}") from None
    if not records or not all(isinstance(one, dict) for one in records):
        raise Refused(f"{path} holds no outside review")
    if failed := next(filter(None, map(cross_family_provenance.call_failure, records)), None):
        raise Refused(f"{path}: {failed}")
    try:
        return sum(len(one["report"]["findings"])
                   + sum(said["verdict"] == "refuted" for said in one["report"]["assumptions"]) for one in records)
    except (KeyError, TypeError) as exc:
        raise Refused(f"{path} is not a verify report: {type(exc).__name__}: {exc}") from None


def stop(args: argparse.Namespace) -> list[str]:
    if (args.round == 1) != bool(args.envelope):
        raise Refused("round 1 needs the outside review's --envelope, and no later round takes one")
    raised = _raised(args.envelope) if args.envelope else 0
    findings = _json(args.findings)
    if args.round < 1 or not isinstance(findings, list) or not all(
            isinstance(one, dict) and isinstance(one.get("threat"), (str, type(None))) for one in findings):
        raise Refused(f"{args.findings} must be a JSON list of findings, and --round 1 or more")
    if len(findings) < raised:
        raise Refused(f"the outside review raised {raised}, and {args.findings} holds {len(findings)}")
    model = preclose_passes.THREAT_MODELS[THREAT_MODEL]
    classes = [preclose_passes._classify(one, model) for one in findings]
    if all(found == "non-blocking" for found, _ in classes):
        first = "stopped: trivial-only"
    elif args.round >= preclose_passes.MAX_PASSES:
        first = "stopped: count-cap"
    else:
        first = "continue"
    return [first, *(f"- finding {number}: {found} ({why})" for number, (found, why) in enumerate(classes, 1))]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("briefs")
    one.add_argument("--folder", type=Path, required=True, help="the review's folder")
    one.add_argument("--denied", type=Path, required=True, help="a file with the session's denied tools")
    one.add_argument("--out", type=Path, required=True, help="a new or empty folder for the briefs")
    one.add_argument("--module", action="append", default=[], choices=MODULES)
    for name in ("judges", "synthesis", "cross-family", "decisions"):
        one.add_argument(f"--{name}", type=int, default=CAPS[name], help=f"at most {CAPS[name]}")
    one.set_defaults(run=briefs)
    one = commands.add_parser("decide")
    one.add_argument("--folder", type=Path, required=True, help="the review's folder")
    one.add_argument("--items", type=Path, required=True, help="the synthesis agent's items, a JSON list")
    one.add_argument("--decisions", type=int, default=CAPS["decisions"], help=f"at most {CAPS['decisions']}")
    one.set_defaults(run=decide)
    one = commands.add_parser("stop")
    one.add_argument("--findings", type=Path, required=True, help="the round's findings, a JSON list")
    one.add_argument("--round", type=int, required=True)
    one.add_argument("--envelope", type=Path, help="the outside review's own output, whose status is checked")
    one.set_defaults(run=stop)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        lines = args.run(args)
    except (Refused, ledger.LedgerError, OSError) as exc:
        print(f"judge: refused: {exc}", file=sys.stderr)
        return 2
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
