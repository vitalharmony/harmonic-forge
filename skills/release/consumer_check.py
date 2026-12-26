"""The release skill's consumer check and its "Consumer changes" notes section
(harmonic-forge#1925).

Consumers read forge live: rules and skills are links into the forge
checkout (a rule with `paths:` is a copy that a sync refreshes), and hooks and tools run from it. So a forge release reaches every
onboarded repo in `projects.toml` at once, and the release close confirms that
each one still verifies against it.

`table` runs three existing read-only checks and prints one repo x check table:

- `sync_rules.py --verify --project <checkout>`, per repo;
- `tools/registry/effects.py validate --repo-root <checkout>`, per repo that has
  a `.claude/effects.toml` (`n.a.` otherwise);
- `tools/lane/check_installed_lane_sources.py`, once: it is machine-level and
  takes no repo.

A missing or unreadable checkout reads `unreachable`, never `pass`. The check
edits nothing and makes no `gh` call, so a cross-account repo is read only
through its local checkout. It refuses (exit 2) to run from any forge checkout
other than the one the manifest names: `sync_rules.py` checks each consumer
link against its own root (`sync_rules.py:30`, `:321-324`), so a run from a
worktree would report every consumer as `fail`.

`notes --log <transaction log>` reads each `harmonic-forge#N` the log's
headings name, by number, from vitalharmony/harmonic-forge only, and lists the
consumer issues its body and comments reference (`hrse#3049`,
`vitalharmony/hrse#3049`). GitHub's timeline does not carry these: a consumer
issue writes `harmonic-forge#N`, which GitHub links only inside its own repo.
The list is what the text references; the operator reads it in the draft. Only
the `<repo>#N` form is read, and only for issues the log names: `H3049`, issue
URLs and milestone issues closed with no logged commit are not. The section
says so on every path (`READ_SCOPE`), so a list never reads as complete.

Exit codes: `table` 0 when no cell is `fail` or `unreachable`, 1 otherwise, 2
when it cannot run. `notes` 0, or 2 when a read fails.
"""
from __future__ import annotations

import argparse
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FORGE_REPO = "vitalharmony/harmonic-forge"
CHECKS = ("sync_rules", "effects", "lane sources")
MACHINE = "(machine)"

Runner = Callable[[list[str]], tuple[int, str]]
Fetch = Callable[[int], list[str]]


def run_check(argv: list[str]) -> tuple[int, str]:
    """Run one check; return its exit code and the last line it printed."""
    result = subprocess.run(argv, capture_output=True, text=True, check=False)
    lines = (result.stdout + "\n" + result.stderr).strip().splitlines()
    return result.returncode, lines[-1] if lines else ""


def _projects(manifest: Path | None) -> list:
    sys.path.insert(0, str(ROOT / "tools" / "onboard"))
    try:
        import manifest as projects_manifest  # noqa: PLC0415
    finally:
        sys.path.pop(0)
    return [p for p in projects_manifest.load(manifest) if p.onboarded]


def _reachable(checkout: Path | None) -> str | None:
    """None when the checkout can be read, else why it cannot."""
    if checkout is None:
        return "no checkout declared"
    try:
        is_dir = checkout.is_dir()
    except OSError as exc:  # an untraversable ancestor raises on Python 3.13
        return f"unreadable: {checkout} ({exc.__class__.__name__})"
    if not is_dir:
        return f"missing: {checkout}"
    if not os.access(checkout, os.R_OK | os.X_OK):
        return f"unreadable: {checkout}"
    return None


def build_table(projects: Iterable, root: Path, run: Runner
                ) -> tuple[list[tuple[str, dict[str, str]]], list[str]]:
    """Rows of (repo, {check: cell}) and the finding lines for every bad cell."""
    rows: list[tuple[str, dict[str, str]]] = []
    findings: list[str] = []
    for project in projects:
        name = project.repo or project.name
        cells = {"lane sources": "n.a."}
        why = _reachable(project.checkout)
        if why:
            cells["sync_rules"] = cells["effects"] = "unreachable"
            findings.append(f"{name}: unreachable ({why})")
            rows.append((name, cells))
            continue
        code, last = run([sys.executable, str(root / "sync_rules.py"), "--verify",
                          "--project", str(project.checkout)])
        cells["sync_rules"] = "pass" if code == 0 else "fail"
        if code:
            findings.append(f"{name}: sync_rules fail (exit {code}): {last}")
        try:
            # os.stat, not Path.is_file(): is_file() reads ELOOP as absent.
            has_effects = stat.S_ISREG(os.stat(project.checkout / ".claude" / "effects.toml").st_mode)
        except (FileNotFoundError, NotADirectoryError):
            has_effects = False
        except OSError as exc:  # an unreadable .claude/ raises on Python 3.13
            cells["effects"] = "unreachable"
            findings.append(f"{name}: effects unreachable ({exc.__class__.__name__}: {exc})")
            rows.append((name, cells))
            continue
        if has_effects:
            code, last = run([sys.executable, str(root / "tools" / "registry" / "effects.py"),
                              "validate", "--repo-root", str(project.checkout)])
            cells["effects"] = "pass" if code == 0 else "fail"
            if code:
                findings.append(f"{name}: effects fail (exit {code}): {last}")
        else:
            cells["effects"] = "n.a."
        rows.append((name, cells))
    # Pinned to this release's root: without it the check infers the root from
    # the installed lane1 launcher and only confirms the launchers agree.
    code, last = run([sys.executable,
                      str(root / "tools" / "lane" / "check_installed_lane_sources.py"),
                      "--expected-root", str(root / "tools" / "lane")])
    rows.append((MACHINE, {"sync_rules": "n.a.", "effects": "n.a.",
                           "lane sources": "pass" if code == 0 else "fail"}))
    if code:
        findings.append(f"{MACHINE}: lane sources fail (exit {code}): {last}")
    return rows, findings


def render_table(rows: list[tuple[str, dict[str, str]]]) -> str:
    out = ["| Repo | " + " | ".join(CHECKS) + " |", "|---|" + "---|" * len(CHECKS)]
    out += [f"| {repo} | " + " | ".join(cells[c] for c in CHECKS) + " |" for repo, cells in rows]
    return "\n".join(out)


def root_refusal(projects: list, root: Path) -> str | None:
    """Why this checkout may not run the check, or None when it is the manifest's forge."""
    forge = [p for p in projects if (p.repo or "").lower() == FORGE_REPO]
    if not forge or forge[0].checkout is None:
        return f"the manifest has no checkout for {FORGE_REPO}"
    if forge[0].checkout.resolve() != root.resolve():
        return (f"this script runs from {root.resolve()}, but the manifest's forge checkout is "
                f"{forge[0].checkout.resolve()}. sync_rules.py --verify checks each consumer "
                "link against its own root (sync_rules.py:30, :321-324), so a run from here "
                "would report every consumer as fail. Run it from the manifest's checkout.")
    return None


def table(projects: list, root: Path, run: Runner) -> int:
    refusal = root_refusal(projects, root)
    if refusal:
        print(f"consumer-check: refused: {refusal}", file=sys.stderr)
        return 2
    rows, findings = build_table(projects, root, run)
    print(render_table(rows))
    for line in findings:
        print(f"FINDING {line}")
    return 1 if findings else 0


# ---- notes ---------------------------------------------------------------

_HEADING_ISSUE = re.compile(r"\bharmonic-forge#(\d+)\b")


def logged_issues(log_text: str) -> tuple[list[int], list[str]]:
    """Forge issue numbers named by the log's `## ` headings, in order, and the
    headings that name none (never dropped)."""
    numbers: list[int] = []
    unlinked: list[str] = []
    for line in log_text.splitlines():
        if not line.startswith("## "):
            continue
        found = [int(n) for n in _HEADING_ISSUE.findall(line)]
        if not found:
            unlinked.append(line[3:].strip())
        numbers += [n for n in found if n not in numbers]
    return numbers, unlinked


def consumer_patterns(projects: Iterable) -> list[tuple[str, re.Pattern]]:
    """(short name, pattern) for every manifest repo that is not forge."""
    out = []
    for project in projects:
        repo = project.repo or ""
        if not repo or repo.lower() == FORGE_REPO or "/" not in repo:
            continue
        owner, short = repo.split("/", 1)
        pattern = re.compile(
            rf"(?<![\w/.-])(?:{re.escape(owner)}/)?{re.escape(short)}#(\d+)\b", re.IGNORECASE)
        out.append((short, pattern))
    return out


def consumer_refs(texts: Iterable[str], patterns: list[tuple[str, re.Pattern]]) -> list[str]:
    refs = {f"{short}#{n}" for text in texts for short, pattern in patterns
            for n in pattern.findall(text)}
    return sorted(refs, key=lambda r: (r.split("#")[0].lower(), int(r.split("#")[1])))


#: Printed on every path: what the section read and what it did not, so neither a
#: non-empty list nor an empty one reads as complete (harmonic-forge#1925 P1-2, P2-2, P2-3).
READ_SCOPE = ("Read: the body and comments of each `harmonic-forge#N` the transaction log's "
              "headings name, for consumer references in the `<repo>#N` form only. Not read: "
              "other forms (`H3049`, an issue URL), so check every closed issue by number for "
              "those; and milestone issues the log does not name, which step 4's gap list names.")


def notes_section(numbers: list[int], unlinked: list[str], fetch: Fetch,
                  patterns: list[tuple[str, re.Pattern]]) -> str:
    lines = ["## Consumer changes", "", READ_SCOPE, ""]
    paired = [(n, consumer_refs(fetch(n), patterns)) for n in numbers]
    paired = [(n, refs) for n, refs in paired if refs]
    if paired:
        lines += [f"- harmonic-forge#{n} → {', '.join(refs)}" for n, refs in paired]
    else:
        lines.append("None of those issues references a consumer issue in that form.")
    if unlinked:
        lines += ["", "Unlinked entries (no `harmonic-forge#N` in the heading):", ""]
        lines += [f"- {heading}" for heading in unlinked]
    return "\n".join(lines)


def gh_fetch(number: int) -> list[str]:
    """One forge issue's body and every comment body, read by number. Bodies are
    read as raw text: a JSON-encoded body escapes a newline to `\\n`, which the
    consumer patterns' lookbehind then rejects. A failed read exits 2."""
    texts: list[str] = []
    for argv in (["gh", "api", f"repos/{FORGE_REPO}/issues/{number}", "--jq", ".body"],
                 ["gh", "api", "--paginate", f"repos/{FORGE_REPO}/issues/{number}/comments",
                  "--jq", ".[].body"]):
        result = subprocess.run(argv, capture_output=True, text=True, check=False)
        if result.returncode:
            print(f"consumer-check: reading harmonic-forge#{number} failed: "
                  f"{result.stderr.strip()}", file=sys.stderr)
            raise SystemExit(2)
        texts.append(result.stdout)
    return texts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    tab = sub.add_parser("table", help="verify every onboarded consumer; one repo x check table")
    tab.add_argument("--manifest", type=Path, default=None)
    notes = sub.add_parser("notes", help="print the release notes' Consumer changes section")
    notes.add_argument("--log", type=Path, required=True, help="the transaction-log file")
    notes.add_argument("--manifest", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        projects = _projects(args.manifest)
    except Exception as exc:  # noqa: BLE001 -- a manifest error stops the step
        print(f"consumer-check: cannot read the manifest: {exc}", file=sys.stderr)
        return 2
    if args.command == "table":
        return table(projects, ROOT, run_check)
    try:
        log_text = args.log.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"consumer-check: cannot read --log: {exc}", file=sys.stderr)
        return 2
    numbers, unlinked = logged_issues(log_text)
    print(notes_section(numbers, unlinked, gh_fetch, consumer_patterns(projects)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
