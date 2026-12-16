#!/usr/bin/env python3
"""Fail when an adopter doc names something forge does not have (harmonic-forge#1950).

A model-free existence check. Generating the reference blocks fixes the facts
forge can render; it cannot stop prose naming a rule, path, skill, agent, task
or flag that was renamed or never existed. A regex pass over free prose can
only be precise on a grammar it defines, so this checks a closed one (operator
Q-A on harmonic-forge#1950) and nothing past it:

1. `R-NNNN` anywhere must be an ID in `tools/rules/registry.toml`.
2. A markdown link target, bare, `<...>` or with a `"title"`, must exist,
   resolved against the doc's folder.
3. A code span (a run of backticks of any length) whose first word is a path
   under a non-dot top-level folder of the checkout, or any path prefixed
   `~/harmonic-forge/` (the prefix is stripped;
   it is how a top-level file is named as this repo's), must exist. A word
   holding `*`, `<`, `{` or `$` is a pattern, not a path.
4. `skills/<name>/` and `agents/<name>.md` must exist, bare or after the
   forge checkout prefix, with or without `~/` (a bare `/name` is a
   slash command, never read as a forge skill).
5. `mise run <task>` must be a task in `mise.toml`.
6. One command per backtick span or per line (a fenced line, in practice)
   that starts `python3 <path>.py` or `~/harmonic-forge/<path>.py`: the
   script must exist when `<path>` is homed or starts with a non-dot
   top-level folder, and every `--flag` (or `[--flag]`) in it must be an option the
   script declares through argparse's `add_argument`.

Unchecked, by declaration: `$HOME/...` and `${HOME}/...` forms, a command's
`\\` continuation lines, a bare `name.py` or `./name.py`, any flag
outside such a span or line, a code span or `mise run` that crosses a line
break (the check reads one line at a time), a span inside a fenced block
(its backticks are literal text; any line opening with three backticks is
read as a fence delimiter, even a four-backtick span), a tilde (`~~~`) fence,
whose content is read as ordinary lines, a fence of more than three backticks
(it is read as a three-backtick delimiter, so a three-backtick line inside it
toggles the block), a backslash-escaped backtick (read as a span delimiter,
so the spans after it on that line pair differently; operator Q12, no
Markdown parser dependency), a path under a top-level folder that does not
exist in the checkout, and a path under a dot folder (`.github/`, `.claude/`,
`.codex/`, `.githooks/`): adopter docs use those to name the consumer's own
files (reforge pass 2 #2, under operator Q-A).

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
LINK = re.compile(r"\]\((?:<([^>\n]+)>|([^)\s]+))(?:\s+\"[^\"\n]*\")?\)")
#: A CommonMark code span: a run of N backticks closed by a run of exactly N
#: (harmonic-forge#1950 reforge pass 2 #3).
BACKTICK = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
MISE_RUN = re.compile(r"\bmise\s+run\s+([A-Za-z0-9_:.-]+)")
HOME = "~/harmonic-forge/"
#: A bare name, or one qualified by the forge checkout (HOME, or HOME without
#: its `~/`): both name this repo (harmonic-forge#1950 reforge pass 1 #2).
_FORGE_NAME = (rf"(?:(?<![\w/.~-])|(?<=(?<![\w/.-]){re.escape(HOME.removeprefix('~/'))})"
               rf"|(?<={re.escape(HOME)}))")
SKILL = re.compile(_FORGE_NAME + r"skills/([A-Za-z0-9_.-]+)/")
AGENT = re.compile(_FORGE_NAME + r"agents/([A-Za-z0-9_.-]+)\.md")
COMMAND = re.compile(rf"^(?=python3\s|{re.escape(HOME)})(?:python3\s+)?({re.escape(HOME)})?"
                     r"((?:[\w.-]+/)*[\w.-]+\.py)(?:\s+(.*))?$")
FLAG = re.compile(r"^\[?(--[A-Za-z0-9][\w-]*)")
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


def _spans(line: str) -> list[str]:
    """Each code span's content, with one leading and trailing space stripped
    when both are present (CommonMark's rule for ``` `` `x` `` ```)."""
    out = []
    for match in BACKTICK.finditer(line):
        text = match.group(2)
        if len(text) > 2 and text.startswith(" ") and text.endswith(" ") and text.strip():
            text = text[1:-1]
        out.append(text)
    return out


def _clean(path: str) -> str:
    return LINE_SUFFIX.sub("", path.split("#", 1)[0])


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


def _script(root: Path, where: str, text: str, top: set[str]) -> list[str] | None:
    """Grammar item 6 on one span or line; None when `text` is not a command."""
    match = COMMAND.match(text.strip())
    if not match:
        return None
    homed, script, rest = match.groups()
    if not homed and script.split("/")[0] not in top:
        return []
    source = root / script
    if not source.is_file():
        return [f"{where}: script {script} does not exist"]
    named = [m.group(1) for m in map(FLAG.match, (rest or "").split()) if m]
    if not named:
        return []
    declared = _declared_flags(source)
    if declared is None:
        return [f"{where}: {script} declares no argparse flags to check "
                f"{', '.join(named)} against"]
    return [f"{where}: {script} has no flag {flag}" for flag in named if flag not in declared]


def check_file(root: Path, doc: Path, ids: set[str], tasks: set[str],
               top: set[str]) -> list[str]:
    misses: list[str] = []
    rel = doc.relative_to(root)
    in_block = False
    for number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
        where = f"{rel}:{number}"
        for rule in RULE_ID.findall(line):
            if rule not in ids:
                misses.append(f"{where}: rule {rule} is not in tools/rules/registry.toml")
        fence = line.lstrip().startswith("```")
        # Backticks inside a fenced block are literal text, not code spans
        # (post-verdict read); the block's lines are still read as commands.
        literal = fence or in_block
        in_block = in_block != fence
        for bracketed, bare in LINK.findall(line):
            target = bracketed or bare
            if re.match(r"^[a-z][a-z0-9+.-]*:", target) or target.startswith("#"):
                continue
            path = _clean(target)
            if path and not (doc.parent / path).exists():
                misses.append(f"{where}: link target {target} does not exist")
        misses += _script(root, where, line, top) or []
        for token in ([] if literal else _spans(line)):
            command = _script(root, where, token, top)
            if command is not None:
                misses += command
                continue
            word = token.split()[0] if token.split() else ""
            homed = word.startswith(HOME)
            word = word.removeprefix(HOME)
            if any(c in word for c in PATTERN_CHARS) or not (homed or word.split("/")[0] in top):
                continue
            if not (root / _clean(word)).exists():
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
