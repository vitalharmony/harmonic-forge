#!/usr/bin/env python3
"""Refuse a new import cycle at load time, and ask about a new one through an
import inside a function (harmonic-forge#2283). Python only.

    python3 tools/rules/check_imports.py [--root DIR] [--scope DIR]... [--package-root DIR]

Only an import that this change adds is judged. The import graph is built twice,
at the base and now, with renamed files mapped to their old paths.

- An added load-time import on a cycle of load-time imports is refused.
- Any other added import on a cycle passes once each of its lines carries
  `# Import cycle: <reason>`, on the line or on the one above. An import inside a
  function that only moved is not asked about.
- A new file whose only importer is the changed file it came from is reported.

An absolute name is looked up as a dotted module under `--package-root`, then as a
file beside the importer, then as the only file of that name in the scope. That
last step leaves out the names of the standard library. Tests are not part of the
graph.

What it cannot see: a module loaded by its path through `importlib`, a name built
at run time, and the `__init__.py` files that a dotted import also loads. An import
under `if TYPE_CHECKING:` is skipped, and one under `if __name__ == "__main__":`
counts as a load-time import.

Exit codes are those of `check_file_size.py`.
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from collections import deque
from pathlib import Path, PurePosixPath
from typing import Iterator, NamedTuple

import check_file_size as size

_REASON = re.compile(r"#\s*Import cycle:[^#]*\w")
_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
_REGULAR = (b"100644", b"100755")

REFUSE = f"""\
  Move the part that both files need into a third file, or pass the value in as an argument.
  A written reason does not answer this one.
{size.STANDARD}"""
ASK = f"""\
  A real fix moves the part that both files need into a third file, or passes the value in as an argument.
  If the cycle has to stay, write `# Import cycle: <reason>` on that line or on the line above it.
{size.STANDARD}"""


class Import(NamedTuple):
    level: int
    module: str
    name: str | None        # the name after `from module import`
    line: int
    owners: tuple[str, ...]  # the bodies of the functions around it; empty at load time
    deferred: bool
    explained: bool


class Module(NamedTuple):
    imports: list[Import]
    names: frozenset[str]  # its own top-level functions and classes


Tree = dict[str, Module | None]           # None: the file does not parse
Graph = dict[tuple[str, str], list[Import]]


def _is_type_checking(node: ast.AST) -> bool:
    test = node.test if isinstance(node, ast.If) else None
    return "TYPE_CHECKING" in (getattr(test, "id", ""), getattr(test, "attr", ""))


def _explained(node: ast.stmt, lines: list[str]) -> bool:
    return any(_REASON.search(line) for line in lines[max(node.lineno - 2, 0):node.end_lineno])


def read_module(text: bytes) -> Module | None:
    tree = size.parsed(text)
    if tree is None:
        return None
    lines = text.decode("utf-8", "replace").split("\n")
    imports: list[Import] = []
    waiting: list[tuple[ast.AST, tuple[ast.AST, ...]]] = [(tree, ())]
    while waiting:
        node, around = waiting.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            level = getattr(node, "level", 0)
            owners = tuple(key for key in map(size.body_key, around) if key is not None)
            for alias in node.names:
                module, name = (node.module or "", alias.name) if isinstance(node, ast.ImportFrom) else (alias.name, None)
                imports.append(Import(level, module, name, node.lineno, owners, bool(around), _explained(node, lines)))
            continue
        if isinstance(node, _FUNCTION):
            around = (*around, node)
        children = node.orelse if _is_type_checking(node) else ast.iter_child_nodes(node)
        waiting += [(child, around) for child in children]
    return Module(imports, frozenset(node.name for node in tree.body if isinstance(node, (*_FUNCTION, ast.ClassDef))))


class Resolver:
    def __init__(self, paths: list[str], package_root: str):
        self.paths = frozenset(paths)
        self.package_root = PurePosixPath(package_root)
        self.only: dict[str, str | None] = {}
        for path in paths:
            at = PurePosixPath(path)
            name = at.parent.name if at.stem == "__init__" else at.stem
            self.only[name] = None if name in self.only else path

    def _at(self, folder: PurePosixPath, dotted: str) -> str | None:
        at = folder.joinpath(*dotted.split("."))
        found = (f"{at}.py", f"{at}/__init__.py") if dotted else (str(at / "__init__.py"),)
        return next((path for path in found if path in self.paths), None)

    def target(self, item: Import, importer: str) -> str | None:
        beside = PurePosixPath(importer).parent
        if item.level:
            above = [beside, *beside.parents]
            folders = above[item.level - 1:item.level]
        else:
            folders = [self.package_root, beside]
        dotted = [item.module]
        if item.name:  # `from a import b`: `b` may be a file of its own
            dotted.insert(0, f"{item.module}.{item.name}".lstrip("."))
        for folder in folders:
            for name in dotted:
                if found := self._at(folder, name):
                    return found
        if item.level or item.module in sys.stdlib_module_names:
            return None
        return self.only.get(item.module)


def graph(tree: Tree, package_root: str) -> Graph:
    resolver, found = Resolver(sorted(tree), package_root), {}
    for path, module in tree.items():
        for item in module.imports if module else ():
            target = resolver.target(item, path)
            if target and target != path:
                found.setdefault((path, target), []).append(item)
    return found


def load_time(edges: Graph) -> Graph:
    kept = {edge: [item for item in items if not item.deferred] for edge, items in edges.items()}
    return {edge: items for edge, items in kept.items() if items}


def cycles(edges: Graph, added: list[tuple[str, str]]) -> Iterator[tuple[tuple[str, str], str]]:
    """Each added edge that lies on a cycle, with the shortest way round."""
    after: dict[str, list[str]] = {}
    for source, target in edges:
        after.setdefault(source, []).append(target)
    for source, target in sorted(added):
        came = {target: source}
        waiting = deque([target])
        while waiting and source not in came:
            here = waiting.popleft()
            for there in after.get(here, []):
                if there not in came:
                    came[there] = here
                    waiting.append(there)
        if source in came:
            way = [source]
            while way[-1] != target:
                way.append(came[way[-1]])
            yield (source, target), " -> ".join([source, *reversed(way)])


def _python(path: str) -> bool:
    return path.endswith(".py") and size.counts(path)


def tree_at(root: Path, commit: str, scopes: list[str], read: dict[bytes, Module | None]) -> Tree:
    listing = size.output(root, "ls-tree", "-r", "-z", commit, "--", *scopes)
    rows = [row.split(b"\t", 1) for row in listing.split(b"\0") if row]
    blobs = {name.decode("utf-8", "surrogateescape"): facts.split()[2]
             for facts, name in rows if facts.split()[0] in _REGULAR}
    blobs = {path: blob for path, blob in blobs.items() if _python(path)}
    texts = size.output(root, "cat-file", "--batch", feed=b"".join(blob + b"\n" for blob in blobs.values()))
    tree, at = {}, 0
    for path in blobs:  # each answer: `<blob> blob <size>`, a newline, the text, a newline
        start = texts.index(b"\n", at) + 1
        at = start + int(texts[at:start].split()[2])
        tree[path] = _module(texts[start:at], read)
        at += 1
    return tree


def tree_now(root: Path, scopes: list[str], read: dict[bytes, Module | None]) -> Tree:
    listing = size.output(root, "ls-files", "-s", "-z", "--", *scopes)
    rows = [row.split(b"\t", 1) for row in listing.split(b"\0") if row]
    paths = {name.decode("utf-8", "surrogateescape") for facts, name in rows if facts.split()[0] in _REGULAR}
    return {path: _module((root / path).read_bytes(), read)
            for path in sorted(paths) if _python(path) and (root / path).is_file()}


def _module(text: bytes, read: dict[bytes, Module | None]) -> Module | None:
    if text not in read:
        read[text] = read_module(text)
    return read[text]


def new_file_notes(files: list[size.File], old: Tree, now: Tree, edges: Graph) -> Iterator[str]:
    changed = {file.path: file for file in files}
    for path in sorted(now):
        file, users = changed.get(path), [source for source, target in edges if target == path]
        if not file or file.was or len(users) != 1:
            continue
        user = changed.get(users[0])
        before = old.get(user.was) if user and user.was else None
        if before and now[path] and before.names & now[path].names:
            yield (f"note: {path} is new, came from {users[0]}, and only {users[0]} uses it. "
                   "A split follows a real seam when each file has one responsibility of its own")


def judge(root: Path, base: str, args: argparse.Namespace) -> size.Verdict:
    verdict = size.Verdict([], [], [])
    scopes = [PurePosixPath(scope).as_posix() for scope in args.scope or ["tools"]]
    files = [file for file in size.changed_files(root, base, args.head) if (file.path or file.was).endswith(".py")]
    if not files:
        return verdict
    read: dict[bytes, Module | None] = {}
    old = tree_at(root, base, scopes, read)
    now = tree_at(root, args.head, scopes, read) if args.head else tree_now(root, scopes, read)
    was = {file.path: file.was for file in files if file.path and file.was}
    verdict.notes.extend(size.unparsed(file.path) for file in files if file.path in now
                         and (now[file.path] is None or old.get(was.get(file.path, ""), now[file.path]) is None))

    def added(edges: Graph, before: Graph) -> list[tuple[str, str]]:
        """What this change adds. Nothing is known about a file that did not parse at the base."""
        renamed = {(source, target): (was.get(source, source), was.get(target, target)) for source, target in edges}
        return [edge for edge, then in renamed.items() if then not in before and old.get(then[0], ()) is not None]

    before, edges = graph(old, args.package_root), graph(now, args.package_root)
    loads = load_time(edges)
    refused = set()
    for edge, way in cycles(loads, added(loads, load_time(before))):
        refused.add(edge)
        verdict.refused.append(f"{edge[0]}:{loads[edge][0].line} imports {edge[1]} at load time, which makes an "
                               f"import cycle: {way}\n{REFUSE}")
    bodies = {body for module in old.values() if module for item in module.imports for body in item.owners}
    for edge, way in cycles(edges, [edge for edge in added(edges, before) if edge not in refused]):
        lines = sorted({item.line for item in edges[edge] if not item.explained and not bodies & set(item.owners)})
        if lines:
            where = ", ".join(f"{edge[0]}:{line}" for line in lines)
            verdict.asked.append(f"{where} imports {edge[1]}, which makes an import cycle: {way}\n{ASK}")
    verdict.notes.extend(new_file_notes(files, old, now, edges))
    return verdict


def options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--scope", action="append", help="a folder whose files are judged (repeatable; default: tools)")
    parser.add_argument("--package-root", default=".", help="the folder that dotted module names start from")


if __name__ == "__main__":
    sys.exit(size.run("imports", __doc__, judge, options))
