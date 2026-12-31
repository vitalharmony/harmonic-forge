#!/usr/bin/env python3
"""Memory-store lint (harmonic-forge#494), ported from `HRSE2/scripts/memory_lint.py`.

WHY THIS MOVED OUT OF HRSE2
---------------------------
The original derived the store path from its own repo root:

    repo_root = Path(__file__).parent.parent.resolve()
    encoded = str(repo_root).replace("/", "-").replace("_", "-")
    return Path.home() / ".claude" / "projects" / encoded / "memory"

Since `autoMemoryDirectory` landed (harmonic-forge#493 Phase 0) every repo
resolves to one shared store, so that derivation names a directory nothing
reads or writes. The lint ran, reported, and exited 0 against an inert copy.

EXIT-CODE CONTRACT
------------------
Default invocation is REPORT-ONLY and exits 0. `--gate` is what turns the cap
check and Checks 1/4/5/11/12 into exit-1 conditions.

That split is the whole design, and the reason is worth stating: the store is
grown by the harness, not by any branch. A live-pinned exit-1 check is one that
no commit can turn green — `MEMORY.md` rises on its own — so `--gate` runs
against a frozen fixture and the live store is reported on but never gated.

The promotion checks (8 and 9) are learning's, in `memory_promotion.py`, and run
here only while learning is on (harmonic-forge#2158).

Check 10 warns about a long or stacked resume note and never gates: losing a note
is worse than a long one (harmonic-forge#2159).
"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from store_path import MAX_INDEX_BYTES, resolve_store

#: `MEMORY.md` is the index, not a memory; `README.md` documents the store.
#: Neither carries memory frontmatter and neither is linked from the index, so
#: without this every check that iterates memories reports both. harmonic-forge#493's
#: own `README.md` is why the gate would otherwise be red the day it lands.
NON_MEMORY_FILES = frozenset({"MEMORY.md", "README.md"})

#: `MEMORY.md` is loaded into every session's context, so its size is a real
#: budget rather than a style preference.
MAX_INDEX_LINES = 200
WARN_FRACTION = 0.80
#: What R-0489 allows a resume note, in characters.
MAX_RESUME_CHARS = 8000
#: What each `## ` section of `MEMORY.md` may use, in bytes with its heading. The whole-file
#: cap alone lets one section take all of it (harmonic-forge#1786). Every section not named
#: here shares `OTHER_SECTIONS_BUDGET`, so a renamed heading does not escape its budget.
SECTION_BUDGETS = {
    "Session-start reminders": 7000,
    "Feedback — hard stops": 14000,
    "Other groups (read on demand)": 2500,
}
OTHER_SECTIONS_BUDGET = 1000


def memory_files(store: Path) -> list[Path]:
    return sorted(f for f in store.glob("*.md") if f.name not in NON_MEMORY_FILES)


# ---------------------------------------------------------------------------
# Frontmatter parsing (no PyYAML)
# ---------------------------------------------------------------------------

#: Top-level frontmatter keys this lint reads. `first_seen`/`instances`/
#: `promoted` were added by harmonic-forge#500 for the aging check.
_TOP_LEVEL_KEYS = ("name", "description", "first_seen", "instances", "promoted", "rule_check")

#: The marker keys also read directly under `metadata:` (harmonic-forge#1282).
#: The harness moves them there during a memory Write, so the store's newer
#: files carry them nested. They are recorded as `metadata.<key>`, never under
#: the top-level name, and are read through `field()`.
_NESTED_MARKER_KEYS = ("first_seen", "instances", "promoted", "rule_check")


def field(fm: dict[str, str], key: str, default: str = "") -> str:
    """`fm[key]` when the key is at the top level, else `metadata.<key>`.

    A top-level value wins when both exist (harmonic-forge#1282).
    """
    if key in fm:
        return fm[key]
    return fm.get(f"metadata.{key}", default)


def _parse_frontmatter(text: str) -> dict[str, str]:
    """Top-level keys, plus `metadata.type` and the `_NESTED_MARKER_KEYS` from
    the nested block, each as `metadata.<key>` (harmonic-forge#1282).

    **The metadata block is exited on dedent, not held to the end of the
    frontmatter (harmonic-forge#500).** The original set `in_metadata_block`
    and never cleared it, so every line after `metadata:` was treated as one
    of its children. That was harmless while the only keys read were `name`
    and `description` — both conventionally written above `metadata:` — and
    became a real defect the moment #500 appended `first_seen:`/`instances:`
    after it: the backfill wrote them at column 0, the parser read them as
    nested, and `check_aging` reported 144 files as missing fields that were
    sitting in them. Indentation is what distinguishes the two, so
    indentation is what the parser now uses.
    """
    result: dict[str, str] = {}
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return result
    in_metadata_block = False
    for line in lines[1:]:
        if line.strip() == "---":
            break
        stripped = line.strip()
        if not stripped:
            continue
        # A non-indented line ends the nested block, whatever it is.
        if in_metadata_block and line[:1] not in (" ", "\t"):
            in_metadata_block = False
        if stripped == "metadata:":
            in_metadata_block = True
            continue
        if in_metadata_block:
            m = re.match(r"\s+type:\s*(.+)", line)
            if m:
                result["metadata.type"] = m.group(1).strip()
            m = re.match(rf"\s+({'|'.join(_NESTED_MARKER_KEYS)}):\s*(.*)$", line)
            if m:
                value = m.group(2).strip()
                if m.group(1) in ("promoted", "rule_check"):
                    value = value.strip("\"'").strip()
                result[f"metadata.{m.group(1)}"] = value
            continue
        m = re.match(rf"^({'|'.join(_TOP_LEVEL_KEYS)}):\s*(.+)", stripped)
        if m:
            result[m.group(1)] = m.group(2).strip()
    return result


def _body_text(text: str) -> str:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return text
    for i, line in enumerate(lines[1:], 1):
        if line.strip() == "---":
            return "\n".join(lines[i + 1:])
    return text


def _memory_links(text: str) -> list[str]:
    return re.findall(r"\(([^)]+\.md)\)", text)


def _index_text(store: Path) -> str:
    try:
        return (store / "MEMORY.md").read_text(encoding="utf-8")
    except (FileNotFoundError, PermissionError, OSError):
        return ""


_OVERFLOW_INDEX = re.compile(r"^INDEX-[^/]*\.md$")


def _index_texts(store: Path) -> list[tuple[str, str]]:
    """`MEMORY.md`, then each overflow `INDEX-*.md` it links (harmonic-forge#983).

    One level by decision: an `INDEX-*.md` linked only from another overflow
    index is not followed. A dead `INDEX-*.md` link is skipped here; check 2
    reports it from `MEMORY.md`'s row. Check 6 keeps `_index_text`, because
    only `MEMORY.md` is loaded every session.
    """
    root = _index_text(store)
    texts = [("MEMORY.md", root)]
    for target in dict.fromkeys(_memory_links(root)):
        path = store / target
        if _OVERFLOW_INDEX.match(target) and path.is_file():
            try:
                # errors="replace": a stray non-UTF-8 byte must not crash every
                # check; the links around it still parse (preclose pass 1).
                texts.append((target, path.read_text(encoding="utf-8", errors="replace")))
            except OSError:
                continue
    return texts


# ---------------------------------------------------------------------------
# Check 1 — orphan files
# ---------------------------------------------------------------------------

def check_orphans(store: Path) -> list[str]:
    linked = {t for _name, text in _index_texts(store) for t in _memory_links(text)}
    return [f"{f.name}: not linked in MEMORY.md or any linked INDEX-*.md (orphan)"
            for f in memory_files(store) if f.name not in linked]


# ---------------------------------------------------------------------------
# Check 2 — dead index links (MEMORY.md and its linked INDEX-*.md files)
# ---------------------------------------------------------------------------

def check_dead_links(store: Path) -> list[str]:
    return [f"{name} → ({t}): file does not exist"
            for name, text in _index_texts(store)
            for t in _memory_links(text) if not (store / t).exists()]


# ---------------------------------------------------------------------------
# Check 3 — stale project memories
# ---------------------------------------------------------------------------

_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_STALE_KEYWORDS = re.compile(
    r"merge freeze|scheduled for|due|by \d{4}-\d{2}-\d{2}|deadline|expires", re.IGNORECASE)


def check_stale_projects(store: Path) -> list[str]:
    issues: list[str] = []
    today = date.today()
    for f in memory_files(store):
        text = f.read_text(encoding="utf-8")
        if _parse_frontmatter(text).get("metadata.type") != "project":
            continue
        body = _body_text(text)
        for m in _DATE_RE.finditer(body):
            try:
                d = date.fromisoformat(m.group(1))
            except ValueError:
                continue
            if d < today:
                context = body[max(0, m.start() - 120):min(len(body), m.end() + 120)]
                if _STALE_KEYWORDS.search(context):
                    issues.append(f"{f.name}: date {m.group(1)} is in the past (possible stale deadline)")
                    break
    return issues


# ---------------------------------------------------------------------------
# Check 4 — broken [[slug]] references
# ---------------------------------------------------------------------------

_SLUG_RE = re.compile(r"\[\[([^\]]+)\]\]")

#: `[[hrse#1303]]` is a GitHub issue reference, not a memory link. Live example:
#: `user_ethical_employer_exclusions.md`. Reported in its own category and never
#: an exit-1 finding — a gate carrying a permanently unfixable finding is a gate
#: people learn to ignore.
_ISSUE_REF_RE = re.compile(r"^[\w.-]+#\d+$")


def _slug(s: str) -> str:
    """Normalize the two conventions the store actually uses.

    Filenames are `feedback_foo_bar.md`; the harness instructs sessions to write
    `name: <short-kebab-case-slug>`, so `name:` values are `feedback-foo-bar` —
    and sometimes a shortened variant of the stem. Collapsing `-` to `_` makes
    the two comparable.
    """
    return s.strip().lower().replace("-", "_")


def build_slug_index(store: Path) -> tuple[set[str], list[str]]:
    """`(known keys, collision findings)`.

    **This is an existence test against a set union, not a resolution to a
    unique file.** It never selects a file, so it cannot select the wrong one —
    which is what makes normalizing safe here and would not make it safe in a
    resolver. The collision guard exists anyway because the shortened-`name:`
    convention makes a genuine collision reachable, and a silent one would
    quietly weaken the check.
    """
    known: set[str] = set()
    owners: dict[str, list[str]] = {}
    for f in memory_files(store):
        fm = _parse_frontmatter(f.read_text(encoding="utf-8"))
        keys = {f.stem, _slug(f.stem)}
        if "name" in fm:
            keys.add(_slug(fm["name"]))
        known |= keys
        owners.setdefault(_slug(f.stem), []).append(f.name)
    collisions = [
        f"{' and '.join(sorted(names))}: normalize to the same key {key!r}"
        for key, names in sorted(owners.items()) if len(names) > 1
    ]
    return known, collisions


def check_broken_slugs(store: Path) -> tuple[list[str], list[str]]:
    """`(broken links, issue references)` — the second is report-only."""
    known, collisions = build_slug_index(store)
    broken: list[str] = list(collisions)
    issue_refs: list[str] = []
    for f in memory_files(store):
        for slug in _SLUG_RE.findall(_body_text(f.read_text(encoding="utf-8"))):
            if _ISSUE_REF_RE.match(slug.strip()):
                issue_refs.append(f"{f.name}: [[{slug}]] is an issue reference, not a memory link")
                continue
            if slug.strip() not in known and _slug(slug) not in known:
                broken.append(f"{f.name}: [[{slug}]] resolves to no memory file")
    return broken, issue_refs


# ---------------------------------------------------------------------------
# Check 5 — missing frontmatter
# ---------------------------------------------------------------------------

_REQUIRED_FIELDS = ("name", "description", "metadata.type")


def check_missing_frontmatter(store: Path) -> list[str]:
    issues: list[str] = []
    for f in memory_files(store):
        fm = _parse_frontmatter(f.read_text(encoding="utf-8"))
        missing = [x for x in _REQUIRED_FIELDS if x not in fm]
        if missing:
            issues.append(f"{f.name}: missing frontmatter field(s): {', '.join(missing)}")
    return issues


# ---------------------------------------------------------------------------
# Check 6 — index load cap
# ---------------------------------------------------------------------------

def index_size(store: Path) -> tuple[int, int]:
    text = _index_text(store)
    return len(text.splitlines()), len(text.encode("utf-8"))


def check_index_cap(store: Path) -> tuple[list[str], list[str]]:
    """`(over-cap findings, warnings)`. Over cap is exit-1 only under `--gate`."""
    lines, size = index_size(store)
    findings: list[str] = []
    warnings: list[str] = []
    if lines > MAX_INDEX_LINES:
        findings.append(f"MEMORY.md: {lines} lines exceeds the {MAX_INDEX_LINES}-line load cap")
    elif lines >= MAX_INDEX_LINES * WARN_FRACTION:
        warnings.append(f"MEMORY.md: {lines}/{MAX_INDEX_LINES} lines ({lines / MAX_INDEX_LINES:.0%})")
    if size > MAX_INDEX_BYTES:
        findings.append(f"MEMORY.md: {size} bytes exceeds the {MAX_INDEX_BYTES}-byte load cap")
    elif size >= MAX_INDEX_BYTES * WARN_FRACTION:
        warnings.append(f"MEMORY.md: {size}/{MAX_INDEX_BYTES} bytes ({size / MAX_INDEX_BYTES:.0%})")
    return findings, warnings


# ---------------------------------------------------------------------------
# Check 11 — each section's share of MEMORY.md
# ---------------------------------------------------------------------------

def index_sections(text: str) -> dict[str, int]:
    """The bytes under each `## ` heading, the heading included. A heading inside a code fence
    is text. What comes before the first heading is the whole-file cap's alone."""
    sizes: dict[str, int] = {}
    name, fenced = None, False
    for line in text.splitlines(keepends=True):
        if line.startswith("```") and "```" not in line[3:]:  # one that closes on its line is no fence
            fenced = not fenced
        elif line.startswith("## ") and not fenced:
            name = line[3:].strip()
        if name is not None:
            sizes[name] = sizes.get(name, 0) + len(line.encode("utf-8"))
    return sizes


def check_section_budgets(store: Path) -> list[str]:
    sizes = index_sections(_index_text(store))
    others = {name: size for name, size in sizes.items() if name not in SECTION_BUDGETS}
    findings = [f"MEMORY.md § {name}: {sizes[name]} bytes, over its {budget}-byte budget"
                for name, budget in SECTION_BUDGETS.items() if sizes.get(name, 0) > budget]
    if sum(others.values()) > OTHER_SECTIONS_BUDGET:
        findings.append(f"MEMORY.md § {', '.join(others)}: {sum(others.values())} bytes, over the "
                        f"{OTHER_SECTIONS_BUDGET} that sections with no budget of their own share")
    return findings


# ---------------------------------------------------------------------------
# Check 12 — index lines whose lesson is now a rule
# ---------------------------------------------------------------------------

def check_promoted_lines(store: Path) -> list[str]:
    """Only `MEMORY.md`, which every session loads. An `INDEX-*.md` line keeps the memory linked."""
    findings = []
    for name in dict.fromkeys(_memory_links(_index_text(store))):
        try:
            text = (store / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue  # check 2 reports a dead link
        if rule := field(_parse_frontmatter(text), "promoted").strip():
            findings.append(f"{name}: promoted to {rule}; move its line from MEMORY.md to an INDEX-*.md")
    return findings


# ---------------------------------------------------------------------------
# Check 10 — the current resume notes (report-only, never exit 1)
# ---------------------------------------------------------------------------

_CURRENT_STATE_RE = re.compile(r"^## +current state", re.IGNORECASE | re.MULTILINE)


def check_resume_notes(store: Path) -> list[str]:
    """R-0489, for each note that a `MEMORY.md` line calls LATEST, by link or by a path in backticks."""
    warnings: list[str] = []
    for line in _index_text(store).splitlines():
        if not re.search(r"\bLATEST\b", line):
            continue
        name = next((n for n in re.findall(r"[(`]([^()`]+\.md)[)`]", line) if "resume" in n), "")
        try:
            text = (store / name).read_text(encoding="utf-8")  # no name reads the store itself, and fails
        except (OSError, ValueError):
            warnings.append(f"{name or line[:60]}: called LATEST, but no resume note could be read from this line")
            continue
        if len(text) > MAX_RESUME_CHARS:
            warnings.append(f"{name}: {len(text)} characters, over the {MAX_RESUME_CHARS} a resume note gets")
        sections = len(_CURRENT_STATE_RE.findall(text))
        if sections > 1:
            warnings.append(f"{name}: {sections} current-state sections; keep one, rewritten at each save")
    return warnings


# ---------------------------------------------------------------------------
# Check 7 — staleness (report-only, never exit 1)
# ---------------------------------------------------------------------------

_MISE_TASK_RE = re.compile(r"mise run ([a-z0-9][\w-]*)")
_SCRIPT_PATH_RE = re.compile(r"\b((?:scripts|tools)/[\w/-]+\.py)\b")
_RULE_ID_RE = re.compile(r"\bR-\d{4}\b")
#: Both deleted from the boards in hrse#966.
_DEAD_BOARD_FIELDS = ("Estimate", "Priority")


def _repo_roots() -> list[Path]:
    forge = Path(__file__).resolve().parent.parent.parent
    return [forge, Path.home() / "Harmonic_Projects" / "HRSE2"]


def _corpus() -> tuple[str, set[str], list[Path]]:
    roots = _repo_roots()
    mise = "\n".join(
        (r / "mise.toml").read_text(encoding="utf-8", errors="replace")
        for r in roots if (r / "mise.toml").is_file()
    )
    # harmonic-forge#500: this repo's OWN registry is resolved relative to
    # the module, not through `Path.home()`. The absolute paths below exist
    # on the operator's machine and on no CI runner (`.github/workflows`
    # checks out under `/home/runner/work/`), so `rule_ids` came back empty
    # there — and an empty set silently disabled the `promoted:` validation
    # that Check 8 treats as an authorization input, letting any string act
    # as a promotion marker. The sibling paths are kept as a best-effort
    # extra source; the in-repo one is what makes the check work anywhere.
    registries = [Path(__file__).resolve().parents[1] / "rules" / "registry.toml",
                  Path.home() / "harmonic-forge/tools/rules/registry.toml",
                  Path.home() / "Harmonic_Projects/HRSE2/.claude/rules/registry.toml"]
    rule_ids: set[str] = set()
    for reg in registries:
        if reg.is_file():
            rule_ids |= set(_RULE_ID_RE.findall(reg.read_text(encoding="utf-8", errors="replace")))
    return mise, rule_ids, roots


def check_staleness(store: Path) -> list[str]:
    """Four literal shapes only. Best-effort and deliberately not generalized —
    a broader matcher would produce the 119/120 false-positive rate this issue
    exists to fix, in a new place."""
    mise_text, rule_ids, roots = _corpus()
    findings: list[str] = []
    for f in memory_files(store):
        body = _body_text(f.read_text(encoding="utf-8"))
        for task in set(_MISE_TASK_RE.findall(body)):
            if f"[tasks.{task}]" not in mise_text:
                findings.append(f"{f.name}: `mise run {task}` is in no mise.toml")
        for rel in set(_SCRIPT_PATH_RE.findall(body)):
            if not any((r / rel).is_file() for r in roots):
                findings.append(f"{f.name}: `{rel}` exists in neither repo")
        for rid in set(_RULE_ID_RE.findall(body)):
            if rule_ids and rid not in rule_ids:
                findings.append(f"{f.name}: `{rid}` is in neither registry")
        for field in _DEAD_BOARD_FIELDS:
            if re.search(rf"\b{field}\b field", body):
                findings.append(f"{f.name}: names the retired board field `{field}` (hrse#966)")
    return findings


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def _learning_on() -> bool:
    """Whether learning is on (harmonic-forge#2158); any fault reads as on."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "settings"))
        import instance
        return instance.side_on("learning")
    except Exception:
        return True


def run(store: Path, gate: bool, today: date | None = None) -> int:
    print(f"store: {store}")
    if not store.is_dir():
        print(f"ERROR: memory store not found: {store}", file=sys.stderr)
        return 2

    broken, issue_refs = check_broken_slugs(store)
    cap_findings, cap_warnings = check_index_cap(store)
    gating: list[tuple[str, list[str]]] = [
        ("Check 1 — orphan files", check_orphans(store)),
        ("Check 2 — dead index links", check_dead_links(store)),
        ("Check 4 — broken [[slug]] refs", broken),
        ("Check 5 — missing frontmatter", check_missing_frontmatter(store)),
        ("Check 6 — index load cap", cap_findings),
        ("Check 11 — section budgets", check_section_budgets(store)),
        ("Check 12 — promoted lines in the index", check_promoted_lines(store)),
    ]
    advisory: list[tuple[str, list[str]]] = [
        ("Check 3 — stale project memories", check_stale_projects(store)),
        ("Check 6 — index load cap (warning)", cap_warnings),
        ("Check 4 — issue references (report-only)", issue_refs),
        ("Check 7 — staleness (report-only)", check_staleness(store)),
        ("Check 10 — resume notes (report-only)", check_resume_notes(store)),
    ]
    if _learning_on():
        import memory_promotion  # learning's side, loaded only when it is on
        gating.append(("Check 8 — lesson aging and promotion",
                       memory_promotion.check_aging(store, today)))
        advisory.append(("Check 9 — feedback without rule_check (report-only)",
                         memory_promotion.check_rule_check(store)))
    else:
        print("Checks 8 and 9 (promotion) are off: instance.toml's lane_hook_overlay leaves learning out.")

    for tag, group in (("FAIL", gating), ("note", advisory)):
        for label, items in group:
            if not items:
                print(f"  ok   {label}")
                continue
            print(f"  {tag} {label}")
            for item in items:
                print(f"         {item}")
    total = sum(len(items) for _, items in gating)

    lines, size = index_size(store)
    print(f"\nindex: {lines}/{MAX_INDEX_LINES} lines, {size}/{MAX_INDEX_BYTES} bytes"
          f" | memories: {len(memory_files(store))}")
    if total == 0:
        print("no gating findings.")
    else:
        print(f"{total} gating finding(s).")
    return 1 if (gate and total) else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--store", type=Path, default=None,
                   help="Lint this store instead of the resolved one (tests, fixtures).")
    p.add_argument("--today", type=date.fromisoformat, default=None,
                   help="Treat this ISO date as today (harmonic-forge#500). "
                        "Fixture runs MUST pin it: a fixture carrying an "
                        "absolute `first_seen:` silently crosses the 14-day "
                        "threshold on a future date and turns the repo's own "
                        "commit gate red with no code change.")
    p.add_argument("--gate", action="store_true",
                   help="Exit 1 on gating findings. Without it the run is report-only "
                        "and exits 0 — see the module docstring for why the live store "
                        "is never gated.")
    args = p.parse_args(argv)
    return run(args.store or resolve_store(), args.gate, args.today)


if __name__ == "__main__":
    sys.exit(main())
