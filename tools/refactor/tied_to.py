#!/usr/bin/env python3
"""List everything in this repo that is tied to one file, before it is split (harmonic-forge#2286).

    python3 tools/refactor/tied_to.py FILE [--repo DIR]

FILE is a tracked file. Each section lists `path:line  what is there`, or "none".
The list ends with what this script cannot see. It reads tracked files only and
changes nothing. Exit codes: 0 listed, 2 FILE is not a tracked file.

Size analysis: one job, a list of the ties to one file. Each kind is a few lines
over the same reading of the repo, so splitting them would only pass that around.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import tomllib
import warnings
from collections import defaultdict
from pathlib import Path, PurePosixPath
from typing import Iterator

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gate"))
import touched_tests  # noqa: E402

SECTIONS = (
    "importers",
    "imports made inside a function",
    "test patches",
    "tests that read the source",
    "code holding the path (path-keyed checks)",
    "protection lists",
    "regex protection",
    "registries and data files",
    "line citations",
    "docs",
)
BLIND = """\
What this list cannot see:
- a module name or path built from parts, such as f"{name}.py" or a patch target held in a variable
- a script run by path through a variable
- a glob or a pattern that covers the file by its folder and does not name it
- a comment or docstring that names the file without a line number
- other repos, and untracked files (run `git add` first)"""
_PATCHERS = {"patch", "object", "multiple", "dict", "setattr", "delattr"}
_READERS = {"read_text", "read_bytes", "open", "parse"}
_SOURCE = {"getsource", "getsourcelines", "getsourcefile", "getfile"}
_DOCS = {".md", ".rst", ".txt"}
_LETS_THROUGH = re.compile(r"allow|exempt|skip", re.IGNORECASE)


def _name(func: ast.expr) -> str:
    return func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")


def _root(node: ast.expr) -> str:
    """The first name of `a.b.c`, or an empty string."""
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else ""


def _strings(value: object, key: str = "") -> Iterator[tuple[str, str, bool]]:
    """(key path, string, is it an entry of a list) for each string in parsed JSON or TOML."""
    if isinstance(value, dict):
        for name, inner in value.items():
            yield f"{key}.{name}".strip("."), name, False
            yield from _strings(inner, f"{key}.{name}".strip("."))
    elif isinstance(value, list):
        for at, inner in enumerate(value):
            if isinstance(inner, str):
                yield key, inner, True
            else:
                yield from _strings(inner, f"{key}[{at}]")
    elif isinstance(value, str):
        yield key, value, False


class Ties:
    def __init__(self, file: str):
        self.file = file
        self.stem = PurePosixPath(file).stem
        name = PurePosixPath(file).name
        # In a pattern the dot is written `\.`, so a backslash before it is accepted.
        self.named = re.compile(rf"(?<![\w-]){re.escape(self.stem)}\\*{re.escape(name[len(self.stem):])}(?![\w-])")
        self.cited = re.compile(self.named.pattern + r":\d+")
        self.word = re.compile(rf"(?<![\w-]){re.escape(self.stem)}(?![\w-])")
        # Python inside a shell script or a mise task.
        stem = re.escape(self.stem)
        self.inline = re.compile(rf"\bfrom\s+[\w.]*\b{stem}\s+import\b|\bimport\s+[\w., ]*\b{stem}\b")
        self.found: dict[str, dict[tuple[str, int], str]] = defaultdict(dict)

    def add(self, section: str, path: str, line: int, text: str) -> None:
        self.found[section].setdefault((path, line), " ".join(text.split())[:140])

    def read(self, path: str, source: bytes) -> None:
        text = source.decode("utf-8", "replace")
        for number, line in enumerate(text.split("\n"), 1):
            if self.cited.search(line):
                self.add("line citations", path, number, line)
        suffix = PurePosixPath(path).suffix
        python = suffix == ".py" or (source.startswith(b"#!") and b"python" in source.split(b"\n", 1)[0])
        if not python and suffix not in _DOCS:
            for number, line in enumerate(text.split("\n"), 1):
                if self.inline.search(line):
                    self.add("importers", path, number, line)
        if suffix in (".json", ".toml"):
            self.data(path, text, suffix)
        elif suffix in _DOCS:
            self.lines("docs", path, text)
        elif python:
            self.python(path, source, text)
        else:
            self.lines("code holding the path (path-keyed checks)", path, text)

    def lines(self, section: str, path: str, text: str) -> None:
        for number, line in enumerate(text.split("\n"), 1):
            if self.named.search(line) and not self.cited.search(line):
                self.add(section, path, number, line)

    def data(self, path: str, text: str, suffix: str) -> None:
        try:
            parsed = json.loads(text) if suffix == ".json" else tomllib.loads(text)
        except ValueError:
            self.lines("registries and data files", path, text)
            return
        lists = {entry: key for key, entry, listed in _strings(parsed) if listed and self.named.search(entry)}
        for number, line in enumerate(text.split("\n"), 1):
            if not self.named.search(line) or self.cited.search(line):
                continue
            key = next((key for entry, key in lists.items()
                        if entry in line or json.dumps(entry)[1:-1] in line), None)
            if key is None:
                self.add("registries and data files", path, number, line)
            elif "regex" in key.lower():
                self.add("regex protection", path, number, f"{key}: {line}")
            else:
                self.listed(path, number, key, line)

    def listed(self, path: str, number: int, key: str, line: str) -> None:
        note = "  (by its name this list lets things through)" if _LETS_THROUGH.search(key) else ""
        self.add("protection lists", path, number, f"{key}: {line.strip()}{note}")

    # ------------------------------------------------------------ Python

    def python(self, path: str, source: bytes, text: str) -> None:
        imports = path != self.file and touched_tests.imports(source, self.file)
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            if self.word.search(text):
                self.add("importers", path, 1, "does not parse, and names the file: read it by hand")
            return
        test = touched_tests.is_test(path) or PurePosixPath(path).name == "conftest.py"
        lines = [*text.split("\n"), ""]
        aliases = self.imports(path, tree, lines) if imports else set()
        if imports and not aliases:
            self.add("importers", path, 1, "uses importlib and holds its name")
        docstrings = {id(node.value) for node in ast.walk(tree)
                      if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)}
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for node in ast.walk(tree):
            line = getattr(node, "lineno", 0)
            if isinstance(node, ast.Call):
                self.call(path, node, aliases, test, lines[line - 1])
            elif test and isinstance(node, ast.Attribute) and node.value.__class__ is ast.Name \
                    and node.value.id in aliases:
                if isinstance(node.ctx, (ast.Store, ast.Del)):
                    self.add("test patches", path, line, lines[line - 1])
                elif node.attr == "__file__":
                    self.add("tests that read the source", path, line, lines[line - 1])
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings \
                    and self.named.search(node.value) and not self.cited.search(node.value):
                # A long string starts above the line that names the file.
                span = range(line, (node.end_lineno or line) + 1)
                at = next((n for n in span if self.named.search(lines[n - 1])), line)
                self.path_text(path, node, parents, test, at, lines[at - 1])

    def imports(self, path: str, tree: ast.Module, lines: list[str]) -> set[str]:
        """Lists each import of the module, and returns the names it is bound to."""
        aliases = set()

        def visit(node: ast.AST, inside: bool) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.Import, ast.ImportFrom)):
                    module = getattr(child, "module", None) or ""
                    whole = module.rsplit(".", 1)[-1] == self.stem
                    named = [a for a in child.names if a.name.rsplit(".", 1)[-1] == self.stem]
                    if whole or named:
                        aliases.update(a.asname or a.name.split(".")[0] for a in named or child.names)
                        section = SECTIONS[1] if inside else SECTIONS[0]
                        self.add(section, path, child.lineno, lines[child.lineno - 1])
                visit(child, inside or isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)))

        visit(tree, False)
        return aliases

    def call(self, path: str, node: ast.Call, aliases: set[str], test: bool, line: str) -> None:
        name = _name(node.func)
        if not node.args:
            return
        first = node.args[0]
        if isinstance(first, ast.JoinedStr) and first.values:  # an f-string: its fixed first part
            first = first.values[0]
        text = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else ""
        if test and name in _PATCHERS and (_root(first) in aliases or self.stem in text.split(".")[:-1]):
            self.add("test patches", path, node.lineno, line)
        elif test and name in _SOURCE and _root(first) in aliases:
            self.add("tests that read the source", path, node.lineno, line)
        elif isinstance(node.func, ast.Attribute) and _root(node.func) == "re" and self.word.search(text):
            self.add("regex protection", path, node.lineno, line)

    def path_text(self, path: str, node: ast.Constant, parents: dict, test: bool, at: int,
                  line: str) -> None:
        above, chain = node, []
        while (above := parents.get(above)) is not None and not isinstance(above, ast.stmt):
            chain.append(above)
        if any(isinstance(up, ast.Call) and isinstance(up.func, ast.Attribute) and _root(up.func) == "re"
               for up in chain):
            return  # `call` lists it as a regex
        whole = above if isinstance(above, (ast.Assign, ast.AnnAssign, ast.Expr, ast.Return)) else node
        if test and any(isinstance(n, ast.Call) and _name(n.func) in _READERS
                        for n in [*ast.walk(whole), *chain]):
            self.add("tests that read the source", path, at, line)
        elif chain and isinstance(chain[0], (ast.List, ast.Tuple, ast.Set)) and not self.command(chain[0]) \
                and isinstance(above, (ast.Assign, ast.AnnAssign)) \
                and not any(isinstance(up, ast.Call) and _name(up.func) not in ("frozenset", "set", "tuple", "list")
                            for up in chain):
            target = above.targets[0] if isinstance(above, ast.Assign) else above.target
            self.listed(path, at, ast.unparse(target), line)
        else:
            self.add("code holding the path (path-keyed checks)", path, at, line)

    @staticmethod
    def command(node: ast.AST) -> bool:
        """Is this list a command line? One of its entries is an option then."""
        return any(isinstance(entry, ast.Constant) and str(entry.value).startswith("-")
                   for entry in getattr(node, "elts", []))

    def render(self) -> str:
        out = [f"Tied to {self.file}"]
        for section in SECTIONS:
            rows = sorted(self.found[section].items())
            out.append(f"\n{section}: {len(rows) or 'none'}")
            out += [f"  {path}:{line}  {text}" for (path, line), text in rows]
        return "\n".join([*out, "", BLIND])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("file", help="a tracked file, by its path in the repo")
    parser.add_argument("--repo", default=".", help="repository directory")
    args = parser.parse_args(argv)
    git = ["git", "-C", args.repo]
    listed = subprocess.run([*git, "ls-files", "-z", "--full-name", ":/"], capture_output=True, check=False)
    top = subprocess.run([*git, "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
    tracked = [name for name in listed.stdout.decode("utf-8", "surrogateescape").split("\0") if name]
    file = PurePosixPath(args.file).as_posix()
    if file not in tracked:
        print(f"tied-to: {file} is not a tracked file of this repo; give its path from the repo's root, "
              "and `git add` a new file first", file=sys.stderr)
        return 2
    warnings.simplefilter("ignore")  # what `ast` says about another file's strings is not this list's business
    ties = Ties(file)
    for name in tracked:
        path = Path(top.stdout.strip()) / name
        if path.is_file() and not path.is_symlink():
            source = path.read_bytes()
            if b"\0" not in source:
                ties.read(name, source)
    print(ties.render())
    return 0


if __name__ == "__main__":
    sys.exit(main())
