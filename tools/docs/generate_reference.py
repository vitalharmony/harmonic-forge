#!/usr/bin/env python3
"""Rewrite forge's generated reference blocks from their sources (harmonic-forge#1950).

Every hand-kept count or list in forge's adopter docs drifted from the
machine-readable surface it described: README named seven universal rule
files while `sync_rules.py` links three, four subagents while `agents/` holds
five, and a ten-row hook table beside about forty wired hooks. This script
renders those facts from the surface itself, into named blocks:

    <!-- generated:NAME -->
    ...
    <!-- /generated -->

`replace_block` exits non-zero naming the file and the block when either
marker is missing: a generator that skipped a missing marker would leave the
gate green over a block nobody regenerates.

Sources are read from this script's own checkout and nowhere else: never
`~/.claude`, never a sibling checkout, so the output is identical on every
machine and with `HOME` pointed at an empty directory. Rows are sorted and
nothing carries a timestamp. Rule rows render the registry's `statement`, a
paraphrase by design, so no rule text is copied. The four advisory agents' last
section is `tools/docs/advisory_tail.md`, copied into each because an agent file
cannot include another file (harmonic-forge#2057).

    generate_reference.py [--root DIR] [--check]

`--root` (default: this checkout) is where the target files are read and
written. `--check` (`mise run docs-check`, and precheck) regenerates a scratch
copy, prints `stale: <file>` for each target that differs, exits 1 on any, and
writes nothing; `mise run docs-generate` writes in place.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path

FORGE_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(FORGE_ROOT))
sys.path.insert(0, str(FORGE_ROOT / "tools" / "onboard"))
sys.path.insert(0, str(FORGE_ROOT / "tools" / "registry"))
import manifest
import pieces
import sync_rules

END_MARKER = "<!-- /generated -->"
HOOK_SOURCES = ("tools/lane/lane_hooks.json", "tools/lane/lane_hooks.operator.json",
                ".claude/settings.json")
HOOK_SCRIPT = re.compile(r"tools/(?:hooks/[A-Za-z0-9_]+|gh/block_closing_keywords)\.py")
STATUS_LINE = re.compile(r"^\*\*Status:\*\*\s*(.*)$")
FIELD_LINE = re.compile(r"^\*\*[^*]+:\*\*")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def start_marker(name: str) -> str:
    return f"<!-- generated:{name} -->"


def _marker_lines(text: str, marker: str) -> list[int]:
    """Offsets of the lines that are exactly `marker`, outside fenced code, so
    an example marker in a code sample is never taken for a real one."""
    return [offset for offset, line in _outside_fences(text) if line == marker]


def _outside_fences(text: str) -> list[tuple[int, str]]:
    """(offset, stripped line) for each line outside fenced code. A fence closes
    only on its own character at least as long as the opener (CommonMark), so a
    shorter fence-like line inside a longer fence stays code."""
    found, fence, offset = [], None, 0
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        opener = FENCE.match(line)
        if fence is None and opener:
            fence = opener.group(1)
        elif fence is not None:
            if (stripped.startswith(fence[0] * len(fence))
                    and not stripped.strip(fence[0])):
                fence = None
        else:
            found.append((offset, stripped))
        offset += len(line)
    return found


def replace_block(text: str, name: str, body: str, where: str) -> str:
    """`text` with block `name`'s body replaced. Exits non-zero unless the start
    marker appears exactly once outside fenced code and a closing marker follows it."""
    start = start_marker(name)
    starts = _marker_lines(text, start)
    if len(starts) != 1:
        problem = "missing marker" if not starts else f"{len(starts)} copies of marker"
        sys.exit(f"generate_reference: {where}: block {name!r}: {problem} {start}")
    begin = starts[0]
    ends = [o for o in _marker_lines(text, END_MARKER) if o > begin]
    if not ends:
        sys.exit(f"generate_reference: {where}: block {name!r}: missing marker {END_MARKER}")
    later = [o for o, line in _outside_fences(text)
             if o > ends[0] and (line == END_MARKER or line.startswith("<!-- generated:"))]
    if later and text[later[0]:].split("\n", 1)[0].strip() == END_MARKER:
        sys.exit(f"generate_reference: {where}: block {name!r}: a second {END_MARKER} "
                 "before the next block")
    return text[:begin] + f"{start}\n{body.rstrip()}\n" + text[ends[0]:]


def cell(value: str) -> str:
    """One markdown table cell: single line, pipes escaped."""
    return " ".join(str(value).split()).replace("|", "\\|")


def table(header: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(cell(v) for v in row) + " |" for row in rows]
    return "\n".join(lines)


def _hook_script_names(entry) -> list[str]:
    """A registry `hooks` field's script strings (entries are tables or bare paths)."""
    return [h if isinstance(h, str) else h["script"] for h in (entry.get("hooks") or [])]


def _registry() -> list[dict]:
    with (FORGE_ROOT / "tools" / "rules" / "registry.toml").open("rb") as fh:
        return tomllib.load(fh)["rule"]


def block_rules() -> str:
    # Hook scripts render as plain text: a row may name another repo's script
    # (`wired_in = "hrse"`), and a backticked path is read as one of this
    # checkout's by check_doc_refs.py. The hook reference links forge's own.
    rows = [(r["id"], f"`{r['file']}`", r["statement"], ", ".join(_hook_script_names(r)))
            for r in sorted(_registry(), key=lambda r: r["id"])]
    return table(("ID", "File", "Statement", "Hook scripts"), rows)


def block_hooks() -> str:
    rules_by_script: dict[str, set[str]] = {}
    for rule in _registry():
        for script in _hook_script_names(rule):
            rules_by_script.setdefault(Path(script).name, set()).add(rule["id"])
    rows = set()
    for source in HOOK_SOURCES:
        data = json.loads((FORGE_ROOT / source).read_text(encoding="utf-8"))
        for event, groups in data.get("hooks", {}).items():
            for group in groups:
                for hook in group.get("hooks", []):
                    found = HOOK_SCRIPT.search(hook.get("command", ""))
                    if found:
                        rows.add((Path(found.group()).name, event, group.get("matcher") or "", source, found.group()))
    return table(("Script", "Event", "Matcher", "Wired in", "Rules"), [
        (f"[`{script}`](../../{path})", event, f"`{matcher}`" if matcher else "",
         f"`{source}`", ", ".join(sorted(rules_by_script.get(script, ()))))
        for script, event, matcher, source, path in sorted(rows)])


def block_pieces() -> str:
    rows = [(f"`{piece['name']}`", piece["kind"], piece["level"], data["side"],
             "lane only" if "lane_only" in piece else "every session", f"[`{piece['file']}`](../../{piece['file']})")
            for data in map(pieces.load, pieces.MANIFESTS) for piece in data["piece"]]
    return table(("Piece", "Kind", "Level", "Side", "Sessions", "File"), sorted(rows))


def _frontmatter(path: Path) -> dict[str, str]:
    """`name` and `description` from a markdown file's leading `---` block."""
    lines = path.read_text(encoding="utf-8").splitlines()
    fields: dict[str, str] = {}
    if not lines or lines[0].strip() != "---":
        return fields
    body = []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        body.append(line)
    for index, line in enumerate(body):
        key, sep, value = line.partition(":")
        if sep and key in ("name", "description"):
            value = value.strip()
            if value in (">", ">-", "|", "|-"):
                # A folded or literal scalar: its text is the indented lines below.
                rest = []
                for more in body[index + 1:]:
                    if more and not more[0].isspace():
                        break
                    rest.append(more.strip())
                value = " ".join(part for part in rest if part)
            elif value.startswith('"'):
                try:
                    value = json.loads(value)
                except json.JSONDecodeError:
                    value = value.strip('"')
            fields[key] = value
    return fields


def block_agents_and_skills() -> str:
    agents = []
    for name in sync_rules._universal_agent_files():
        meta = _frontmatter(sync_rules.AGENTS_DIR / name)
        stem = name.removesuffix(".md")
        agents.append((f"[`{meta.get('name', stem)}`](../../agents/{name})",
                       meta.get("description", "")))
    skills = []
    for path in sorted(sync_rules.SKILLS_DIR.glob("*/SKILL.md")):
        meta = _frontmatter(path)
        directory = path.parent.name
        skills.append((f"[`{meta.get('name', directory)}`](../../skills/{directory}/SKILL.md)",
                       meta.get("description", "")))
    return "\n\n".join([
        "### Agents", table(("Agent", "Description"), agents),
        "### Skills", table(("Skill", "Description"), skills)])


def block_tasks() -> str:
    with (FORGE_ROOT / "mise.toml").open("rb") as fh:
        tasks = tomllib.load(fh)["tasks"]
    return table(("Task", "Description"), [
        (f"`{name}`", tasks[name].get("description", "")) for name in sorted(tasks)])


def block_adrs() -> str:
    rows = []
    for path in sorted((FORGE_ROOT / "docs" / "decisions").glob("ADR-*.md")):
        lines = path.read_text(encoding="utf-8").splitlines()
        title = next((line[2:] for line in lines if line.startswith("# ")), path.stem)
        status: list[str] = []
        for line in lines:
            if status and (not line.strip() or FIELD_LINE.match(line)):
                break
            if status:
                status.append(line)
            elif (found := STATUS_LINE.match(line)):
                status.append(found.group(1))
        rows.append((f"[{path.stem}](../decisions/{path.name})", title, " ".join(status)))
    return table(("ADR", "Title", "Status"), rows)


def block_repos() -> str:
    projects = manifest.load(FORGE_ROOT / "projects.toml")
    rows = [(f"`{p.prefix}`", p.name, f"`{p.repo}`" if p.repo else "(projected)",
             p.account or "", f"{p.board_owner} #{p.board_number}" if p.board_number else "",
             p.workspace or "", "yes" if p.onboarded else "no")
            for p in sorted(projects, key=lambda p: p.prefix)]
    return table(("Prefix", "Name", "Repo", "Account", "Board", "Workspace", "Onboarded"), rows)


def _summary(path: Path) -> str:
    doc = ast.get_docstring(ast.parse(path.read_text(encoding="utf-8")))
    if not doc:
        return "(no module docstring)"
    return " ".join(doc.strip().split("\n\n")[0].split())


def block_tools_gh() -> str:
    paths = sorted(p for p in (FORGE_ROOT / "tools" / "gh").glob("*.py")
                   if not p.name.startswith("test_"))
    return "Tests excluded.\n\n" + table(
        ("File", "Summary"),
        [(f"[`{p.name}`](../../tools/gh/{p.name})", _summary(p)) for p in paths])


def block_rule_files() -> str:
    names = sync_rules.UNIVERSAL_RULE_FILES
    rules = sync_rules.RULES_DIR.relative_to(sync_rules.PLATFORM_ROOT).as_posix()
    listed = ", ".join(f"[`{n}`]({rules}/{n}) ({'copy' if sync_rules.has_paths(sync_rules.RULES_DIR / n) else 'link'})"
                       for n in names)
    return (f"`sync_rules.py` delivers {len(names)} universal rule files from `{rules}/` into "
            f"every project's `.claude/rules/`: {listed}. A rule with `paths:` is a copy, because "
            "Claude Code does not load a linked one.")


def block_agents() -> str:
    names = sync_rules._universal_agent_files()
    agents = sync_rules.AGENTS_DIR.relative_to(sync_rules.PLATFORM_ROOT).as_posix()
    listed = "\n".join(f"- [`{n.removesuffix('.md')}`]({agents}/{n})" for n in names)
    return (f"{len(names)} universal subagents in `{agents}/`, every one linked into each "
            f"project's `.claude/agents/` (full descriptions in "
            f"[the agent and skill catalogue](docs/reference/agents-and-skills.md)):\n\n{listed}")


def block_sync_pull() -> str:
    tree = ast.parse((FORGE_ROOT / "sync_rules.py").read_text(encoding="utf-8"))
    func = next(n for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name == "pull_platform")
    call = next(n for n in ast.walk(func) if isinstance(n, ast.List))
    words = [e.value if isinstance(e, ast.Constant) else "<its own checkout>" for e in call.elts]
    return f"`sync_rules.py --pull` runs `{' '.join(words)}` in the checkout it runs from."


def block_advisory_tail() -> str:
    return (FORGE_ROOT / "tools" / "docs" / "advisory_tail.md").read_text(encoding="utf-8")


TARGETS: dict[str, tuple[tuple[str, object], ...]] = {
    "README.md": (("rule-files", block_rule_files), ("agents", block_agents)),
    "harmonic-forge.md": (("sync-pull", block_sync_pull),),
    "agents/pitch-inspection.md": (("advisory-tail", block_advisory_tail),),
    "agents/preclose-inspection.md": (("advisory-tail", block_advisory_tail),),
    "agents/product-strategy.md": (("advisory-tail", block_advisory_tail),),
    "agents/sticky-wicket.md": (("advisory-tail", block_advisory_tail),),
    "docs/reference/rules.md": (("rules", block_rules),),
    "docs/reference/hooks.md": (("hooks", block_hooks),),
    "docs/reference/agents-and-skills.md": (("agents-and-skills", block_agents_and_skills),),
    "docs/reference/tasks.md": (("tasks", block_tasks),),
    "docs/reference/adrs.md": (("adrs", block_adrs),),
    "docs/reference/pieces.md": (("pieces", block_pieces),),
    "docs/reference/repos.md": (("repos", block_repos),),
    "docs/reference/tools-gh.md": (("tools-gh", block_tools_gh),),
}


#: The reference pages are generated IN FULL, header included, as
#: projects.toml's `rebase_regenerate` requires: a rebase that regenerates one
#: keeps nothing hand-written (harmonic-forge#1950 preclose pass 1).
HEADERS: dict[str, str] = {
    "docs/reference/adrs.md": (
        '# ADR index\n'
        '\n'
        'Generated by `tools/docs/generate_reference.py` from the title and `**Status:**` line of each `docs/decisions/ADR-*.md`. Do not edit by hand: run `mise run docs-generate`.'
    ),
    "docs/reference/agents-and-skills.md": (
        '# Agent and skill catalogue\n'
        '\n'
        'Generated by `tools/docs/generate_reference.py` from the frontmatter of `agents/*.md` and `skills/*/SKILL.md`. Do not edit by hand: run `mise run docs-generate`.'
    ),
    "docs/reference/hooks.md": (
        '# Hook reference\n'
        '\n'
        'Generated by `tools/docs/generate_reference.py` from '
        + ", ".join(f"`{src}`" for src in HOOK_SOURCES)
        + ', joined to the `hooks` field of `tools/rules/registry.toml`. Wiring differs by checkout, so each row names the file that wires it. Do not edit by hand: run `mise run docs-generate`.'
    ),
    "docs/reference/pieces.md": (
        '# Piece list\n'
        '\n'
        'Generated by `tools/docs/generate_reference.py` from `tools/registry/pieces.core.toml` and `tools/registry/pieces.operator.toml`. A piece is one thing forge puts in a repo or a session. A protection cannot be switched off, a standard piece is on everywhere, and a repo can opt out of an optional one. Do not edit by hand: change the manifest, then run `mise run docs-generate`.'
    ),
    "docs/reference/repos.md": (
        '# Repo and prefix table\n'
        '\n'
        'Generated by `tools/docs/generate_reference.py` from `projects.toml`, through `tools/onboard/manifest.py`. Do not edit by hand: run `mise run docs-generate`.'
    ),
    "docs/reference/rules.md": (
        '# Rule index\n'
        '\n'
        "Generated by `tools/docs/generate_reference.py` from `tools/rules/registry.toml`. Each row's statement is the registry's one-line paraphrase, not the rule text; the rule text is in the named file at its `<!-- R-NNNN -->` marker. Do not edit by hand: run `mise run docs-generate`."
    ),
    "docs/reference/tasks.md": (
        '# Mise task index\n'
        '\n'
        "Generated by `tools/docs/generate_reference.py` from the `description` of every task in `mise.toml`. Do not edit by hand: run `mise run docs-generate`."
    ),
    "docs/reference/tools-gh.md": (
        '# tools/gh reference\n'
        '\n'
        'Generated by `tools/docs/generate_reference.py` from the first paragraph of each module docstring in `tools/gh/`. Do not edit by hand: run `mise run docs-generate`.'
    ),
}


def generate(root: Path) -> None:
    for relpath, blocks in TARGETS.items():
        target = root / relpath
        if relpath in HEADERS:
            (name, render), = blocks
            crlf = False
            if target.exists():
                with target.open(encoding="utf-8", newline="") as fh:
                    current = fh.read()
                # A full page that lost a marker is refused, never silently
                # rebuilt (harmonic-forge#1950 reforge pass 1 #5).
                normal = current.replace("\r\n", "\n")
                for marker in (start_marker(name), END_MARKER):
                    if not _marker_lines(normal, marker):
                        raise SystemExit(f"generate_reference: {relpath} has no `{marker}` "
                                         "line; restore it or delete the file to regenerate")
                crlf = "\r\n" in current
            text = f"{HEADERS[relpath]}\n\n{start_marker(name)}\n{render().rstrip()}\n{END_MARKER}\n"
            # The same line-ending policy as a marker-block file (reforge pass 1 #1).
            if crlf:
                text = text.replace("\n", "\r\n")
        else:
            with target.open(encoding="utf-8", newline="") as fh:
                text = fh.read()
            # One line-ending policy: a file checked out with CRLF is rendered
            # whole in CRLF, so an unchanged checkout is never reported stale.
            crlf = "\r\n" in text
            text = text.replace("\r\n", "\n")
            for name, render in blocks:
                text = replace_block(text, name, render(), relpath)
            if crlf:
                text = text.replace("\n", "\r\n")
        with target.open("w", encoding="utf-8", newline="") as fh:
            fh.write(text)


def check(root: Path) -> int:
    """Regenerate a scratch copy of `root`'s targets and compare: 1 and one
    `stale: <file>` line per differing target, else 0. Never writes `root`."""
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp)
        for relpath in TARGETS:
            (scratch / relpath).parent.mkdir(parents=True, exist_ok=True)
            if (root / relpath).exists() or relpath not in HEADERS:
                shutil.copy2(root / relpath, scratch / relpath)
        generate(scratch)
        stale = [relpath for relpath in TARGETS
                 if not (root / relpath).exists()
                 or (root / relpath).read_bytes() != (scratch / relpath).read_bytes()]
    for relpath in stale:
        print(f"stale: {relpath}")
    if stale:
        print("docs-check: run mise run docs-generate and commit the result", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=FORGE_ROOT,
                        help="where the target files are read and written (default: this checkout)")
    parser.add_argument("--check", action="store_true",
                        help="compare against a scratch regeneration and write nothing (docs-check)")
    args = parser.parse_args(argv)
    if args.check:
        return check(args.root)
    generate(args.root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
