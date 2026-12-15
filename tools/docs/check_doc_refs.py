#!/usr/bin/env python3
"""Fail when an adopter doc names something forge does not have (harmonic-forge#1950).

A model-free existence check. Generating the reference blocks fixes the facts
forge can render; it cannot stop prose naming a rule, path, skill, agent, task
or flag that was renamed or never existed. This reads each in-scope doc and
checks every such name against the checkout:

- `R-NNNN` must be an ID in `tools/rules/registry.toml`;
- a path, being a markdown link target (resolved against the doc's folder) or
  a backticked token starting with one of the checkout's top-level folders,
  must exist; tokens holding `*`, `<`, `{` or `$` are patterns, not paths;
- `skills/<name>/` and `agents/<name>.md` must exist (a bare `/name` is a
  slash command, never read as a forge skill);
- `mise run <task>` must be a task in `mise.toml`;
- a script named as this repo's (`~/harmonic-forge/...`, or run as
  `python3 <top-level folder>/...`) must exist, and `<script>.py --flag` must be an option
  the script declares through argparse's `add_argument`, each command on a
  line judged by its own flags; a bare `name.py` in prose is not resolved.

Scope is the adopter docs: README.md, CONTRIBUTING.md, harmonic-forge.md,
docs/agent-foundation.md, docs/reference/*.md and tools/*/README.md. Left out
on purpose: docs/decisions/ (historical records), docs/onboarding-*.md and
docs/operator-diffs.md (they name hrse paths), docs/CONTRACTS.md (generated
and checked by `contracts.py --check`) and docs/reference/rules.md (generated
from the rule registry, whose statements name hrse rules and tasks on purpose,
e.g. R-0370's "R-0268–R-0274" per harmonic-forge#1842; operator ruling on
harmonic-forge#1950).

    check_doc_refs.py      exit 0 clean, 1 with one `file:line: ...` per miss
"""
from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path

FORGE_ROOT = Path(__file__).resolve().parents[2]
SCOPE = ("README.md", "CONTRIBUTING.md", "harmonic-forge.md", "docs/agent-foundation.md",
         "docs/reference/*.md", "tools/*/README.md")
#: In SCOPE's globs but left out: registry prose, not forge references.
EXCLUDED = ("docs/reference/rules.md",)

RULE_ID = re.compile(r"\bR-\d{4}\b")
LINK = re.compile(r"\]\((?:<([^>\n]+)>|([^)\s]+))\)")
BACKTICK = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
SKILL = re.compile(r"(?<![\w/.~-])skills/([A-Za-z0-9_.-]+)/")
AGENT = re.compile(r"(?<![\w/.~-])agents/([A-Za-z0-9_.-]+)\.md")
MISE_RUN = re.compile(r"\bmise run ([A-Za-z0-9_:.-]+)")
SCRIPT_FLAGS = re.compile(r"((?:[\w.~-]+/)*[\w.-]+\.py)((?:\s+[^\s`|;&#]+)*)")
FLAG = re.compile(r"^(--[A-Za-z0-9][\w-]*)")
PATTERN_CHARS = ("*", "<", "{", "$")
LINE_SUFFIX = re.compile(r":\d+(?:-\d+)?$")


def scope_files(root: Path) -> list[Path]:
    files: set[Path] = set()
    for pattern in SCOPE:
        files.update(p for p in root.glob(pattern) if p.is_file())
    return sorted(files - {root / rel for rel in EXCLUDED})


def _registry_ids(root: Path) -> set[str]:
    with (root / "tools" / "rules" / "registry.toml").open("rb") as fh:
        return {rule["id"] for rule in tomllib.load(fh)["rule"]}


def _mise_tasks(root: Path) -> set[str]:
    with (root / "mise.toml").open("rb") as fh:
        return set(tomllib.load(fh).get("tasks", {}))


def _top_folders(root: Path) -> set[str]:
    return {p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")}


def _clean(path: str) -> str:
    return LINE_SUFFIX.sub("", path.split("#", 1)[0])


def _script(root: Path, doc: Path, token: str, top: set[str], line: str) -> Path | str | None:
    """The checkout file a script token names; a miss message when the token is
    this repo's and names no file; None when it cannot be resolved here. A token
    is this repo's when it starts `~/harmonic-forge/`, or when it is run
    (`python3 <path>`) by a path under one of this checkout's top-level folders.
    A bare name (`foo.py`) or a path in prose may be another repo's."""
    run_here = bool(re.search(rf"\bpython3?\s+(?:\./)?{re.escape(token)}\b", line))
    original = token
    for prefix in ("~/harmonic-forge/", "./"):
        token = token.removeprefix(prefix)
    # The loop's first prefix is this repo's home checkout path.
    homed = token != original and not original.startswith("./")
    ours = homed or run_here
    for base in (root, doc.parent):
        candidate = base / token
        if candidate.is_file():
            return candidate
    if ours and ("/" in token and token.split("/")[0] in top or homed):
        return f"script {token} does not exist"
    return None


def _declared_flags(source: Path) -> set[str] | None:
    """Every `--flag` the script declares through argparse's `add_argument`
    (operator Q3 on harmonic-forge#1950), or None when it declares none, so a
    script that parses its own argv is reported rather than guessed at."""
    flags: set[str] = set()
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_argument"):
            flags.update(arg.value for arg in node.args
                         if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                         and arg.value.startswith("--"))
    return flags or None


def _own_words(rest: str) -> list[str]:
    """The words of one command: `rest` up to the next command on the line
    (another `.py` path, or `python`/`python3`), so a later command's flag is
    never charged to this script."""
    words = []
    for word in rest.split():
        if word.endswith(".py") or word in ("python", "python3"):
            break
        words.append(word)
    return words


def check_file(root: Path, doc: Path, ids: set[str], tasks: set[str],
               top: set[str]) -> list[str]:
    misses: list[str] = []
    rel = doc.relative_to(root)
    for number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
        where = f"{rel}:{number}"
        for rule in RULE_ID.findall(line):
            if rule not in ids:
                misses.append(f"{where}: rule {rule} is not in tools/rules/registry.toml")
        fence = line.lstrip().startswith("```")
        for bracketed, bare in LINK.findall(line):
            target = bracketed or bare
            if re.match(r"^[a-z][a-z0-9+.-]*:", target) or target.startswith("#"):
                continue
            path = _clean(target)
            if path and not (doc.parent / path).exists():
                misses.append(f"{where}: link target {target} does not exist")
        for token in ([] if fence else BACKTICK.findall(line)):
            word = token.split()[0] if token.split() else ""
            if any(c in word for c in PATTERN_CHARS) or word.split("/")[0] not in top:
                continue
            if "/" in word and not (root / _clean(word)).exists():
                misses.append(f"{where}: path {word} does not exist")
        for name in SKILL.findall(line):
            if not (root / "skills" / name).is_dir():
                misses.append(f"{where}: skill skills/{name}/ does not exist")
        for name in AGENT.findall(line):
            if not (root / "agents" / f"{name}.md").is_file():
                misses.append(f"{where}: agent agents/{name}.md does not exist")
        for task in MISE_RUN.findall(line):
            if task not in tasks:
                misses.append(f"{where}: mise task {task} is not in mise.toml")
        for script, rest in SCRIPT_FLAGS.findall(line):
            source = _script(root, doc, script, top, line)
            if source is None:
                continue
            if isinstance(source, str):
                misses.append(f"{where}: {source}")
                continue
            named = [m.group(1) for m in map(FLAG.match, _own_words(rest)) if m]
            if not named:
                continue
            declared = _declared_flags(source)
            if declared is None:
                misses.append(f"{where}: {script} declares no argparse flags to check "
                              f"{', '.join(named)} against")
                continue
            for flag in named:
                if flag not in declared:
                    misses.append(f"{where}: {script} has no flag {flag}")
    return misses


def check(root: Path = FORGE_ROOT) -> list[str]:
    ids, tasks, top = _registry_ids(root), _mise_tasks(root), _top_folders(root)
    misses: list[str] = []
    for doc in scope_files(root):
        misses += check_file(root, doc, ids, tasks, top)
    return misses


def main() -> int:
    misses = check()
    for miss in misses:
        print(miss)
    if misses:
        print(f"check_doc_refs: {len(misses)} reference(s) name nothing in this checkout",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
