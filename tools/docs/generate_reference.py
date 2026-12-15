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
paraphrase by design, so no rule text is copied.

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
import manifest  # noqa: E402
import sync_rules  # noqa: E402

END_MARKER = "<!-- /generated -->"
HOOK_SOURCES = ("tools/lane/lane_hooks.json", "tools/lane/lane_hooks.operator.json",
                ".claude/settings.json")
HOOK_SCRIPT = re.compile(r"tools/hooks/([A-Za-z0-9_]+\.py)")
STATUS_LINE = re.compile(r"^\*\*Status:\*\*\s*(.*)$")
FIELD_LINE = re.compile(r"^\*\*[^*]+:\*\*")


def start_marker(name: str) -> str:
    return f"<!-- generated:{name} -->"


def replace_block(text: str, name: str, body: str, where: str) -> str:
    """`text` with block `name`'s body replaced; exits non-zero on a missing marker."""
    start = start_marker(name)
    begin = text.find(start)
    if begin < 0:
        sys.exit(f"generate_reference: {where}: block {name!r}: missing marker {start}")
    end = text.find(END_MARKER, begin + len(start))
    if end < 0:
        sys.exit(f"generate_reference: {where}: block {name!r}: missing marker {END_MARKER}")
    return text[:begin] + f"{start}\n{body.rstrip()}\n" + text[end:]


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
                        rows.add((found.group(1), event, group.get("matcher") or "", source))
    return table(("Script", "Event", "Matcher", "Wired in", "Rules"), [
        (f"[`{script}`](../../tools/hooks/{script})", event, f"`{matcher}`" if matcher else "",
         f"`{source}`", ", ".join(sorted(rules_by_script.get(script, ()))))
        for script, event, matcher, source in sorted(rows)])


def _frontmatter(path: Path) -> dict[str, str]:
    """`name` and `description` from a markdown file's leading `---` block."""
    lines = path.read_text(encoding="utf-8").splitlines()
    fields: dict[str, str] = {}
    if not lines or lines[0].strip() != "---":
        return fields
    for line in lines[1:]:
        if line.strip() == "---":
            break
        key, sep, value = line.partition(":")
        if sep and key in ("name", "description"):
            value = value.strip()
            if value.startswith('"'):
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
        f"### Agents ({len(agents)})", table(("Agent", "Description"), agents),
        f"### Skills ({len(skills)})", table(("Skill", "Description"), skills)])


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
    return f"{len(paths)} Python files, tests excluded.\n\n" + table(
        ("File", "Summary"),
        [(f"[`{p.name}`](../../tools/gh/{p.name})", _summary(p)) for p in paths])


def block_rule_files() -> str:
    names = sync_rules.UNIVERSAL_RULE_FILES
    listed = ", ".join(f"[`{n}`](rules/{n})" for n in names)
    return (f"`sync_rules.py` links {len(names)} universal rule files from `rules/` into "
            f"every project's `.claude/rules/`: {listed}.")


def block_agents() -> str:
    names = sync_rules._universal_agent_files()
    listed = "\n".join(f"- [`{n.removesuffix('.md')}`](agents/{n})" for n in names)
    return (f"{len(names)} universal subagents in `agents/`, every one linked into each "
            f"project's `.claude/agents/` (full descriptions in "
            f"[the agent and skill catalogue](docs/reference/agents-and-skills.md)):\n\n{listed}")


def block_sync_pull() -> str:
    tree = ast.parse((FORGE_ROOT / "sync_rules.py").read_text(encoding="utf-8"))
    func = next(n for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name == "pull_platform")
    call = next(n for n in ast.walk(func) if isinstance(n, ast.List))
    words = [e.value if isinstance(e, ast.Constant) else "<its own checkout>" for e in call.elts]
    return (f"`sync_rules.py --pull` runs `{' '.join(words)}` in the checkout it runs from. "
            f"It never clones.")


TARGETS: dict[str, tuple[tuple[str, object], ...]] = {
    "README.md": (("rule-files", block_rule_files), ("agents", block_agents)),
    "harmonic-forge.md": (("sync-pull", block_sync_pull),),
    "docs/reference/rules.md": (("rules", block_rules),),
    "docs/reference/hooks.md": (("hooks", block_hooks),),
    "docs/reference/agents-and-skills.md": (("agents-and-skills", block_agents_and_skills),),
    "docs/reference/tasks.md": (("tasks", block_tasks),),
    "docs/reference/adrs.md": (("adrs", block_adrs),),
    "docs/reference/repos.md": (("repos", block_repos),),
    "docs/reference/tools-gh.md": (("tools-gh", block_tools_gh),),
}


def generate(root: Path) -> None:
    for relpath, blocks in TARGETS.items():
        target = root / relpath
        text = target.read_text(encoding="utf-8")
        for name, render in blocks:
            text = replace_block(text, name, render(), relpath)
        target.write_text(text, encoding="utf-8")


def check(root: Path) -> int:
    """Regenerate a scratch copy of `root`'s targets and compare: 1 and one
    `stale: <file>` line per differing target, else 0. Never writes `root`."""
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp)
        for relpath in TARGETS:
            (scratch / relpath).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / relpath, scratch / relpath)
        generate(scratch)
        stale = [relpath for relpath in TARGETS
                 if (root / relpath).read_bytes() != (scratch / relpath).read_bytes()]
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
