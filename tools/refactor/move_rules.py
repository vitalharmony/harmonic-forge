"""The rules `check_move.py` does not have (harmonic-forge#2286).

`check_move.run_check` calls `apply` once, after it has paired the definitions.

On every run:
- A test patch that follows a moved definition is listed `re-aimed`, not failed.
- A protection list that gains the new path is listed `protection-list`.
- A comment that disappeared is listed `lost-comment`. It never fails.

Only on a commit marked move-only, where each of these fails:
- a top-level statement that left its file, changed or moved in the order, and
  anything in a new file beyond what a move needs;
- a module-level name that now means something else, or cannot be followed;
- an added def, class or assignment, a changed class base, a method in another
  class, an import hoisted out of a function, and any other changed file.

Names are followed through imports with `ast`. No `sys.path` is known here, so an
import is looked up beside its file, then as the one file whose path ends in its
dotted name. What cannot be followed is refused, never guessed. Not seen: the
order in which moved assignments run, and names built at run time.

Size analysis: one job, which is to say what a move may change. Every rule reads
the same three things (the move map, name origins and statement pairs), so none
of them can be checked without the others.
"""
from __future__ import annotations

import ast
import builtins
import copy
import difflib
import io
import json
import re
import subprocess
import symtable
import sys
import tokenize
import tomllib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Iterator, NamedTuple

DUNDERS = frozenset({"__name__", "__file__", "__doc__", "__spec__", "__package__", "__loader__",
                     "__path__", "__cached__", "__builtins__"})
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_IMPORTS = (ast.Import, ast.ImportFrom)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_SEQUENCES = (ast.List, ast.Tuple, ast.Set)
#: A `with` block always runs, so it is not a condition.
_CONDITIONAL = (ast.If, ast.Try, ast.TryStar, ast.For, ast.AsyncFor, ast.While, ast.Match)
#: A list so named lets things through, or holds patterns, so a path in it is no protection.
_NOT_PROTECTION = re.compile(r"allow|exempt|skip|regex", re.IGNORECASE)


class Unresolved(Exception):
    """This name's origin cannot be read from the source."""


@dataclass
class Findings:
    """What the rules here found. Only `broken` fails a run."""

    reaimed: list[str] = field(default_factory=list)
    protected: list[str] = field(default_factory=list)
    lost_comments: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    broken: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        named = (("re-aimed", self.reaimed), ("protection-list", self.protected),
                 ("lost-comment", self.lost_comments), ("not accepted", self.refused),
                 ("NOT A PURE MOVE", self.broken))
        return [f"{name}: {row}" for name, rows in named for row in rows]


def _git(repo: str, *args: str) -> str:
    done = subprocess.run(["git", "-C", repo, *args], capture_output=True, check=False)
    if done.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout.decode("utf-8", "surrogateescape")


# ---------------------------------------------------------------- names


class Binding(NamedTuple):
    kind: str  # "import", "from", "star", "item" or "del"
    node: ast.AST
    alias: ast.alias | None
    conditional: bool


def _own_nodes(stmt: ast.AST) -> Iterator[ast.AST]:
    """The statement's own expressions, not those of the statements or scopes inside it."""
    todo = [child for child in ast.iter_child_nodes(stmt) if not isinstance(child, ast.stmt)]
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, (ast.Lambda, ast.ExceptHandler, ast.match_case, *_COMPREHENSIONS)):
            todo += [child for child in ast.iter_child_nodes(node) if not isinstance(child, ast.stmt)]


def _blocks(stmt: ast.stmt) -> list[list[ast.stmt]]:
    blocks = [getattr(stmt, name, []) for name in ("body", "orelse", "finalbody")]
    return blocks + [part.body for part in [*getattr(stmt, "handlers", []), *getattr(stmt, "cases", [])]]


def _bindings(body: list[ast.stmt], conditional: bool = False) -> Iterator[tuple[str, Binding]]:
    """Each module-level name these statements bind, in source order; `*` for a star import."""
    for stmt in body:
        if isinstance(stmt, _IMPORTS):
            for alias in stmt.names:
                plain = isinstance(stmt, ast.Import)
                kind = "import" if plain else "star" if alias.name == "*" else "from"
                name = alias.asname or (alias.name.split(".")[0] if plain else alias.name)
                yield name, Binding(kind, stmt, alias, conditional)
        elif isinstance(stmt, _DEFS):
            yield stmt.name, Binding("item", stmt, None, conditional)
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is None:
            continue  # an annotation alone binds nothing
        else:
            inside = conditional or isinstance(stmt, _CONDITIONAL)
            for part in [stmt, *getattr(stmt, "cases", [])]:
                for node in _own_nodes(part):
                    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                        kind = "item" if isinstance(node.ctx, ast.Store) else "del"
                        yield node.id, Binding(kind, stmt, None, conditional)
                    elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
                        yield node.name, Binding("item", stmt, None, inside)
                    elif isinstance(node, ast.MatchMapping) and node.rest:
                        yield node.rest, Binding("item", stmt, None, inside)
            for handler in getattr(stmt, "handlers", []):
                if handler.name:
                    yield handler.name, Binding("item", stmt, None, True)
            for block in _blocks(stmt):
                yield from _bindings(block, inside)


def bound_by(stmt: ast.stmt) -> set[str]:
    return {name for name, _ in _bindings([stmt])}


def free_names(node: ast.stmt) -> set[str]:
    """Every name one top-level statement reads or rebinds in its module, builtins included."""
    top = symtable.symtable(ast.unparse(node), "<statement>", "exec")
    names = {s.get_name() for s in top.get_symbols() if s.is_referenced()}
    todo = list(top.get_children())
    while todo:
        table = todo.pop()
        # A class body reads the module's name until it has bound its own.
        body = str(table.get_type()) == "class"
        names |= {s.get_name() for s in table.get_symbols()
                  if s.is_global() or (body and s.is_referenced() and not s.is_free())}
        todo += table.get_children()
    return names


class Tree:
    """The repo's Python modules at one commit. `changed` names the files the commit touches."""

    def __init__(self, repo: str, ref: str, changed: frozenset[str]):
        self.repo, self.ref, self.changed = repo, ref, changed
        rows = (row.partition("\t") for row in _git(repo, "ls-tree", "-r", "-z", ref).split("\0") if row)
        self.modes = {path: meta.split()[0] for meta, _, path in rows}
        self._by_stem: dict[str, list[str]] = defaultdict(list)
        for path in self.modes:
            if path.endswith(".py") and self.parts(path):
                self._by_stem[self.parts(path)[-1]].append(path)
        self._texts: dict[str, str] = {}
        self._modules: dict[str, ast.Module] = {}
        self._bound: dict[str, dict[str, list[Binding]]] = {}

    @staticmethod
    def parts(path: str) -> tuple[str, ...]:
        """The dotted name's parts: `a/b.py` and `a/b/__init__.py` are both (a, b)."""
        parts = PurePosixPath(path).with_suffix("").parts
        return parts[:-1] if parts[-1] == "__init__" else parts

    def text(self, path: str) -> str:
        if path not in self._texts:
            self._texts[path] = _git(self.repo, "show", f"{self.ref}:{path}") if path in self.modes else ""
        return self._texts[path]

    def module(self, path: str) -> ast.Module:
        if path not in self._modules:
            try:
                self._modules[path] = ast.parse(self.text(path), filename=path)
            except SyntaxError as why:
                raise RuntimeError(f"cannot parse {path}: {why}") from why
        return self._modules[path]

    def bindings(self, path: str) -> dict[str, list[Binding]]:
        if path not in self._bound:
            found: dict[str, list[Binding]] = defaultdict(list)
            for name, binding in _bindings(self.module(path).body):
                found[name].append(binding)
            for name in self.rebound(path):
                if name not in found:
                    found[name].append(Binding("item", self.module(path), None, False))
            self._bound[path] = dict(found)
        return self._bound[path]

    def rebound(self, path: str) -> set[str]:
        """The names a function here declares `global`."""
        return {name for node in ast.walk(self.module(path)) if isinstance(node, ast.Global)
                for name in node.names}

    def find(self, importer: str, dotted: str, level: int = 0) -> tuple:
        """("file", path), ("one of", paths) or ("outside", name) for what an import names."""
        parts = tuple(part for part in dotted.split(".") if part)
        here = PurePosixPath(importer).parent
        if level:
            for _ in range(level - 1):
                here = here.parent
            return self._at(here, parts) or ("outside", f"{here}:{dotted}")
        near = self._at(here, parts) if parts else None
        if near:
            return near
        if not parts or parts[0] in sys.stdlib_module_names:
            return ("outside", dotted)
        found = sorted(p for p in self._by_stem.get(parts[-1], []) if self.parts(p)[-len(parts):] == parts)
        if len(found) > 1:
            return ("one of", tuple(found))
        return ("file", found[0]) if found else ("outside", dotted)

    def _at(self, folder: PurePosixPath, parts: tuple[str, ...]) -> tuple | None:
        base = folder.joinpath(*parts)
        for path in ([f"{base}.py"] if parts else []) + [str(base / "__init__.py")]:
            if path in self.modes:
                return ("file", path)
        return None

    def imported(self, importer: str, node: ast.Import | ast.ImportFrom) -> list[tuple]:
        """What each alias of an import names: a module, or (module, name)."""
        if isinstance(node, ast.Import):
            return [self.find(importer, alias.name) for alias in node.names]
        out = []
        for alias in node.names:
            outer = self.find(importer, node.module or "", node.level)
            inner = self.find(importer, f"{node.module or ''}.{alias.name}", node.level)
            held = outer[0] == "file" and alias.name in self.bindings(outer[1])
            out.append(inner if inner[0] == "file" and not held else (*outer, alias.name))
        return out

    def origin(self, path: str, name: str, seen: frozenset = frozenset()) -> tuple:
        """What `name` is in the module at `path` once the module has loaded."""
        if (path, name) in seen:
            raise Unresolved("it is imported in a circle")
        found = self.bindings(path)
        # A star import may bind any name.
        every = sorted([*found.get(name, []), *found.get("*", [])], key=lambda b: getattr(b.node, "lineno", 0))
        if not every:
            if name in DUNDERS:
                return ("module's own", path, name)
            return ("builtin", name) if hasattr(builtins, name) and not seen else ("unbound", name)
        last = every[-1]
        if last.kind == "star":
            raise Unresolved(f"it may come from the star import on line {last.node.lineno} of {path}")
        if len(every) > 1 and any(binding.conditional for binding in every):
            raise Unresolved(f"{path} binds it more than once, under a condition")
        if last.kind == "del":
            return ("unbound", name)
        if last.kind == "item":
            return ("item", path, name)
        if last.kind == "import":
            if last.alias.asname:
                return ("module", self.find(path, last.alias.name))
            # `import a.b` binds `a` and loads `a.b`: both are part of what `a` offers.
            loaded = {(b.alias.name, self.find(path, b.alias.name))
                      for b in every if b.kind == "import" and not b.alias.asname}
            whole = (name, self.find(path, name))
            return ("module", whole[1]) if loaded == {whole} else ("modules", name, frozenset(loaded))
        if last.node.module == "__future__":
            return ("future", last.alias.name)
        target = self.imported(path, ast.ImportFrom(last.node.module, [last.alias], last.node.level))[0]
        if target[0] == "one of" and self.changed & set(target[1]):
            raise Unresolved(f"{path} may import it from any of {', '.join(target[1])}")
        if target[0] == "file" and len(target) == 3:
            return self.origin(target[1], target[2], seen | {(path, name)})
        return ("module", target) if target[0] == "file" else target


# ---------------------------------------------------------------- lists


class _Object(list):
    """A JSON object, TOML table or dict literal, as its (key, value) pairs in order."""


def _shape(value) -> object:
    """A parsed TOML value, with its tables as ordered pairs."""
    if isinstance(value, dict):
        return _Object((key, _shape(inner)) for key, inner in value.items())
    return [_shape(inner) for inner in value] if isinstance(value, list) else value


def _literal(node: ast.expr) -> object:
    """A literal in the same form. Anything not a string or a container stays opaque code."""
    if isinstance(node, _SEQUENCES):
        # The first element names the type, so a list never equals a tuple.
        return [("type", type(node).__name__), *map(_literal, node.elts)]
    if isinstance(node, ast.Dict):
        return _Object((_literal(key) if key else ("code", "**"), _literal(value))
                       for key, value in zip(node.keys, node.values))
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ("code", ast.dump(node))


def _swapped(entry: str, old: str, new: str) -> str | None:
    """`entry` with the path `old` replaced, or None if it does not hold that path."""
    text, count = re.subn(rf"(?<![\w.-]){re.escape(old)}(?![\w.-])", lambda _: new, entry)
    return text if count else None


def _grown(before: object, after: object, keys: tuple[str, ...], moves: set[tuple[str, str]],
           found: list[tuple[str, str]]) -> str | None:
    """Why `after` is not `before` plus new paths beside their old ones, or None. Fills `found`."""
    where = ".".join(keys) or "the top level"
    if repr(before) == repr(after):  # repr, so that 1, 1.0 and true stay apart
        return None
    if type(before) is not type(after) or not isinstance(before, list):
        return f"{where} changed"
    if isinstance(before, _Object):
        if [repr(key) for key, _ in before] != [repr(key) for key, _ in after]:
            return f"{where} gained, lost or moved a key"
        pairs = [(old, new, (*keys, str(key))) for (key, old), (_, new) in zip(before, after)]
    elif len(before) == len(after):
        pairs = [(old, new, (*keys, str(at))) for at, (old, new) in enumerate(zip(before, after))]
    else:
        kept, added = 0, []
        for entry in after:
            if kept < len(before) and repr(entry) == repr(before[kept]):
                kept += 1
            else:
                added.append(entry)
        if kept < len(before):
            return f"{where} lost, changed or reordered an entry"
        if any(_NOT_PROTECTION.search(key) for key in keys):
            return f"{where} is not a protection list, by its name"
        wanted = {_swapped(entry, *move) for entry in before if isinstance(entry, str) for move in moves}
        for entry in added:
            if not isinstance(entry, str) or entry not in wanted:
                return f"{where} gained {entry!r}, which is no entry of that list with the moved path swapped in"
            found.append((where, entry))
        return None
    for old, new, inner in pairs:
        why = _grown(old, new, inner, moves, found)
        if why:
            return why
    return None


# ---------------------------------------------------------------- the rules


class Rules:
    """One comparison: `report` holds the original's pairs, `base` and `head` the two trees."""

    def __init__(self, report, base: Tree, head: Tree):
        self.report, self.base, self.head = report, base, head
        self.out = report.rules
        self.files: set[tuple[str, str]] = set()  # (old file, new file) of a proven moved item
        self.names: dict[tuple[str, str], str] = {}  # (old file, name) -> new file
        self.gone: dict[tuple[str, int, int], tuple[ast.stmt, str, ast.stmt]] = {}
        self.came: set[tuple[str, int, int]] = set()
        self.defs: list[tuple[str, str, ast.stmt]] = []
        tops = [{(path, stmt.lineno, stmt.col_offset): stmt for path in paths for stmt in tree.module(path).body}
                for tree, paths in ((base, {b.file for b, _ in report.matched_pairs()}),
                                    (head, {h.file for _, h in report.matched_pairs()}))]
        for b, h in report.moved_identical + report.logger_name:
            if b.file == h.file:
                continue
            self.files.add((b.file, h.file))
            if isinstance(h.node, _DEFS):
                self.defs.append((b.file, h.file, h.node))
            at_b, at_h = ((i.file, i.node.lineno, i.node.col_offset) for i in (b, h))
            if at_b in tops[0] and at_h in tops[1]:
                self.gone[at_b] = (tops[0][at_b], h.file, tops[1][at_h])
                self.came.add(at_h)
                self.names.update({(b.file, name): h.file for name in bound_by(tops[0][at_b])})

    def moved(self, origin: tuple) -> tuple:
        """Where that origin is after the move."""
        if origin[0] != "item":
            return origin
        return ("item", self.names.get(origin[1:], origin[1]), origin[2])

    # -------------------------------------------- re-aimed patches

    def _module_named(self, tree: Tree, path: str, node: ast.expr, scope: ast.stmt) -> str | None:
        """The file of the module that the name `node` stands for inside `scope`, if that is certain."""
        if not isinstance(node, ast.Name):
            return None
        if node.id in free_names(scope):
            try:
                target = tree.origin(path, node.id)
            except Unresolved:
                return None
            target = target[1] if target[0] == "module" else ()
        else:
            inner = [(stmt, at) for stmt in ast.walk(scope) if isinstance(stmt, _IMPORTS)
                     for at, alias in enumerate(stmt.names) if (alias.asname or alias.name) == node.id]
            others = [n for n in ast.walk(scope) if (isinstance(n, ast.arg) and n.arg == node.id)
                      or (isinstance(n, ast.Name) and n.id == node.id and not isinstance(n.ctx, ast.Load))]
            if len(inner) != 1 or others:
                return None
            target = tree.imported(path, inner[0][0])[inner[0][1]]
        return target[1] if len(target) == 2 and target[0] == "file" else None

    def _aim(self, tree: Tree, path: str, call: ast.Call, scope: ast.stmt) -> tuple[str, str] | None:
        """(module file, name) that a patching call replaces, or None."""
        first, *rest = call.args
        if isinstance(first, ast.Constant) and isinstance(first.value, str) and "." in first.value:
            dotted, _, name = first.value.rpartition(".")
            target = tree.find(path, dotted)
            return (target[1], name) if target[0] == "file" else None
        if rest and isinstance(rest[0], ast.Constant) and isinstance(rest[0].value, str):
            module = self._module_named(tree, path, first, scope)
            return (module, rest[0].value) if module else None
        return None

    def _reaim(self, b_path: str, h_path: str, b: ast.Call, h: ast.Call, b_top: ast.stmt,
               h_top: ast.stmt) -> str | None:
        """Why this changed patch target does not follow the move, or None if it does."""
        was = self._aim(self.base, b_path, b, b_top)
        now = self._aim(self.head, h_path, h, h_top)
        if not was or not now or was[1] != now[1]:
            return "its target cannot be followed to one module and the same name"
        (old, name), (new, _) = was, now
        if not any((was_in, now_in) == (old, new) and name in free_names(node)
                   for was_in, now_in, node in self.defs):
            return f"no moved definition in {new} reads `{name}`"
        try:
            if self.moved(self.base.origin(old, name)) != self.head.origin(new, name):
                return f"`{name}` in {new} is not what it was in {old}"
        except Unresolved as why:
            return f"`{name}` cannot be followed: {why}"
        if (old, name) in self.names and any(
                name in free_names(stmt) for stmt in self.head.module(old).body if not isinstance(stmt, _IMPORTS)):
            return f"{old} still uses `{name}`, so the patch would stop reaching it"
        return None

    @staticmethod
    def _patches(call: ast.Call) -> bool:
        func = call.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if name == "object" and isinstance(func, ast.Attribute):
            owner = func.value
            name = owner.id if isinstance(owner, ast.Name) else getattr(owner, "attr", "")
        return name in ("patch", "setattr") and bool(call.args)

    def _changed_targets(self, b: object, h: object, found: list[tuple[ast.Call, ast.Call]]) -> bool:
        """Do the two trees differ only in the first argument of patching calls? Fills `found`."""
        if type(b) is not type(h):
            return False
        if isinstance(b, list):
            return len(b) == len(h) and all(self._changed_targets(x, y, found) for x, y in zip(b, h))
        if not isinstance(b, ast.AST):
            return b == h
        skip = None
        if isinstance(b, ast.Call) and self._patches(b) and self._patches(h) \
                and ast.dump(b.args[0]) != ast.dump(h.args[0]):
            found.append((b, h))
            skip = "args"
            if not self._changed_targets(b.args[1:], h.args[1:], found):
                return False
        return all(self._changed_targets(getattr(b, name, None), getattr(h, name, None), found)
                   for name in b._fields if name != skip)

    def explained(self, b_path: str, h_path: str, b: ast.stmt, h: ast.stmt, b_top: ast.stmt,
                  h_top: ast.stmt) -> bool:
        """Is this difference a re-aimed patch or a grown protection list? Lists it if so."""
        calls: list[tuple[ast.Call, ast.Call]] = []
        if PurePosixPath(h_path).name.startswith(("test_", "conftest")) \
                and self._changed_targets(b, h, calls) and calls:
            whys = [self._reaim(b_path, h_path, *pair, b_top, h_top) for pair in calls]
            if any(whys):
                self.out.refused += [f"{h_path}:{new.lineno} {why}"
                                     for (_, new), why in zip(calls, whys) if why]
                return False
            self.out.reaimed += [f"{h_path}:{new.lineno} {ast.unparse(old)} -> {ast.unparse(new)}"
                                 for old, new in calls]
            return True
        if type(b) is type(h) and isinstance(b, (ast.Assign, ast.AnnAssign)) and b.value and h.value \
                and isinstance(b.value, (*_SEQUENCES, ast.Dict)):
            shells = [copy.copy(node) for node in (b, h)]
            for shell in shells:
                shell.value = ast.Constant(None)
            if ast.dump(shells[0]) != ast.dump(shells[1]):
                return False
            found: list[tuple[str, str]] = []
            targets = b.targets if isinstance(b, ast.Assign) else [b.target]
            why = _grown(_literal(b.value), _literal(h.value), tuple(map(ast.unparse, targets)), self.files, found)
            if why is None:
                self.out.protected += [f"{h_path}: {key}: {entry}" for key, entry in found]
                return True
            self.out.refused.append(f"{h_path}: {why}")
        return False

    def explain_pairs(self) -> None:
        """Take the explained pairs out of `moved-with-diff`."""
        left = []
        for b, h in self.report.moved_with_diff:
            nodes = []
            for item in (b, h):
                node = copy.copy(item.node)
                if isinstance(node, ast.ClassDef):  # as the original compares it: no bases, no members
                    node.bases = []
                    node.body = [s for s in node.body if not isinstance(s, (*_DEFS, ast.Assign, ast.AnnAssign))]
                nodes.append(node)
            tops = [next((s for s in tree.module(item.file).body if s.lineno <= item.node.lineno
                          <= (s.end_lineno or s.lineno)), item.node)
                    for tree, item in ((self.base, b), (self.head, h))]
            if b.qual != h.qual or not self.explained(b.file, h.file, *nodes, *tops):
                left.append((b, h))
        self.report.moved_with_diff = left

    def data_file(self, path: str) -> bool:
        """Is this changed JSON or TOML file a protection list that grew, and nothing else?"""
        parse = {".json": lambda text: json.loads(text, object_pairs_hook=_Object),
                 ".toml": lambda text: _shape(tomllib.loads(text))}.get(PurePosixPath(path).suffix)
        found: list[tuple[str, str]] = []
        if not parse or path not in self.base.modes or path not in self.head.modes:
            return False
        try:
            before, after = parse(self.base.text(path)), parse(self.head.text(path))
        except ValueError as why:
            raise RuntimeError(f"cannot parse {path}: {why}") from why
        keys = () if isinstance(before, _Object) else (PurePosixPath(path).name,)
        why = _grown(before, after, keys, self.files, found)
        if why or not found:
            self.out.refused.append(f"{path}: {why or 'no list in it gained a path'}")
            return False
        self.out.protected += [f"{path}: {key}: {entry}" for key, entry in found]
        return True

    def names_a_new_path(self, path: str) -> bool:
        """Does this JSON or TOML file name a new file more often than before, in any spelling?"""
        if PurePosixPath(path).suffix not in (".json", ".toml"):
            return False
        return any(len(re.findall(spelling, self.head.text(path))) > len(re.findall(spelling, self.base.text(path)))
                   for spelling in {re.escape(PurePosixPath(new).stem) + r"\\*\.py" for _, new in self.files})

    # -------------------------------------------- lost comments

    def comments(self, paths: list[str]) -> None:
        kept = []
        for tree in (self.base, self.head):
            rows = defaultdict(list)
            for path in paths:
                try:
                    for token in tokenize.generate_tokens(io.StringIO(tree.text(path)).readline):
                        if token.type == tokenize.COMMENT:
                            rows[token.string.strip()].append((path, token.start[0]))
                except (tokenize.TokenError, SyntaxError) as why:
                    raise RuntimeError(f"cannot read the comments of {path}: {why}") from why
            kept.append(rows)
        for text, places in kept[0].items():
            still = Counter(path for path, _ in kept[1].get(text, []))
            elsewhere = []
            for path, line in places:  # one that stayed in its file is not the lost one
                if still[path]:
                    still[path] -= 1
                else:
                    elsewhere.append((path, line))
            self.out.lost_comments += [f"{path}:{line} {text}" for path, line in elsewhere[still.total():]]

    # -------------------------------------------- a marked commit only

    def fail(self, rule: str, text: str) -> None:
        self.out.broken.append(f"{rule}: {text}")

    def marked(self, python: list[str], other: list[str]) -> None:
        for path in other:
            if not self.data_file(path):
                self.fail("other-file", f"{path} changed; put it in an unmarked commit")
        for path in {*python, *other}:
            modes = {tree.modes.get(path) for tree in (self.base, self.head)} - {None}
            if len(modes) > 1 or modes - {"100644", "100755"}:
                self.fail("file-mode", f"{path} changed its mode, or is not a regular file")
        self.definitions()
        for path in python:
            if path not in self.head.modes:
                self.fail("top-level", f"{path} was deleted; keep the old names in it until their callers have moved")
            elif path in self.base.modes:
                self.statements(path)
                self.kept_names(path)
            else:
                self.new_file(path)
        self.moved_names()
        self.shared_globals()

    def definitions(self) -> None:
        report = self.report
        for item in report.added + report.type_checking:
            self.fail("added", f"{item.label} is new code")
        for b, h in report.import_hoisted:
            self.fail("import-hoisted", f"{b.label} lost an import that {h.file} now makes at module level")
        for b, h in report.matched_pairs():
            if b.kind == "class" and list(map(ast.dump, b.node.bases)) != list(map(ast.dump, h.node.bases)):
                self.fail("class-base", f"{b.label} -> {h.label} has other bases")
            if b.qual != h.qual:
                self.fail("class-changed", f"{b.label} -> {h.label} is in another class")
        for (path, line, _), (old, new_path, new) in self.gone.items():
            logger = any((b.file, b.node.lineno) == (path, line) for b, _ in report.logger_name)
            if not logger and ast.dump(old) != ast.dump(new):
                self.fail("moved-item", f"{path}:{line} is not the same in {new_path}")
        for b, h in report.moved_identical + report.logger_name:
            at = (b.file, b.node.lineno, b.node.col_offset)
            if b.file != h.file and "." not in b.qual and at not in self.gone:
                self.fail("top-level", f"{b.label} -> {h.label} stands inside an `if`, `try` or `with` block")

    def statements(self, path: str) -> None:
        """What did not move is still in this file, in the same order."""
        before = [s for s in self.base.module(path).body
                  if not isinstance(s, _IMPORTS) and (path, s.lineno, s.col_offset) not in self.gone]
        after = [s for s in self.head.module(path).body
                 if not isinstance(s, _IMPORTS) and (path, s.lineno, s.col_offset) not in self.came]
        dumps = [list(map(ast.dump, body)) for body in (before, after)]
        for kind, b1, b2, h1, h2 in difflib.SequenceMatcher(None, *dumps, autojunk=False).get_opcodes():
            if kind == "equal":
                continue
            left, right = before[b1:b2], after[h1:h2]
            if len(left) == len(right):
                same = [self.explained(path, path, b, h, b, h) for b, h in zip(left, right)]
                left, right = ([s for s, ok in zip(body, same) if not ok] for body in (left, right))
            for name, body in (("left, changed or moved in", left), ("is new, changed or moved in", right)):
                for stmt in body:
                    first = ast.unparse(stmt).split("\n", 1)[0]
                    self.fail("top-level", f"{path}:{stmt.lineno} `{first}` {name} this file")

    def new_file(self, path: str) -> None:
        """A new file holds the moved items, a docstring, imports and an old `sys.path` line."""
        sources = [old for old, new in sorted(self.files) if new == path]
        beside = [old for old in sources if PurePosixPath(old).parent == PurePosixPath(path).parent]
        paths = {ast.dump(s) for old in beside for s in self.base.module(old).body
                 if isinstance(s, ast.Expr) and isinstance(s.value, ast.Call)
                 and ast.unparse(s.value.func).startswith("sys.path.")}
        for at, stmt in enumerate(self.head.module(path).body):
            docstring = at == 0 and isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) \
                and isinstance(stmt.value.value, str)
            if docstring or isinstance(stmt, _IMPORTS) or (path, stmt.lineno, stmt.col_offset) in self.came:
                continue
            if ast.dump(stmt) not in paths:
                self.fail("top-level", f"{path}:{stmt.lineno} `{ast.unparse(stmt).splitlines()[0]}` "
                                       "does not belong in a new file")
            else:
                for name in sorted(free_names(stmt)):
                    self.same_name(beside[0], path, name)
        if "*" in self.head.bindings(path):
            self.fail("origin", f"{path} has a star import, so its names cannot be followed")

    @staticmethod
    def futures(module: ast.Module) -> set[str]:
        return {alias.name for s in module.body if isinstance(s, ast.ImportFrom) and s.module == "__future__"
                for alias in s.names}

    def same_name(self, old: str, new: str, name: str) -> None:
        """`name` in `new` is what it was in `old`, or where that moved to."""
        if name in DUNDERS and name not in self.base.bindings(old):
            return  # moved_names has its own rule for these
        try:
            was, now = self.moved(self.base.origin(old, name)), self.head.origin(new, name)
        except Unresolved as why:
            self.fail("origin", f"`{name}` in {new} cannot be followed: {why}")
            return
        if was != now:
            self.fail("origin", f"`{name}` in {new} was {_say(was)} and is now {_say(now)}")

    def kept_names(self, path: str) -> None:
        """Every name an existing file bound or read still means the same there."""
        names = set(self.base.bindings(path))
        for stmt in self.base.module(path).body:
            if not isinstance(stmt, _IMPORTS) and (path, stmt.lineno, stmt.col_offset) not in self.gone:
                names |= free_names(stmt)
        if "*" in names or "*" in self.head.bindings(path):
            self.fail("origin", f"{path} has a star import, so its names cannot be followed")
        for name in sorted(names - {"*"}):
            self.same_name(path, path, name)

    def moved_names(self) -> None:
        """Every name a moved item reads means the same in its new file."""
        for old, new in sorted(self.files):
            if any(old in _files(target) for node in ast.walk(self.head.module(new)) if isinstance(node, _IMPORTS)
                   for target in self.head.imported(new, node)):
                self.fail("origin", f"{new} imports from {old}, which its code came from")
        for (old, line, _), (stmt, new, _) in self.gone.items():
            for name in sorted(bound_by(stmt)):
                if len(self.base.bindings(old)[name]) > 1 or len(self.head.bindings(new).get(name, [])) > 1:
                    self.fail("origin", f"`{name}` is bound more than once in {old} or {new}")
            reads = free_names(stmt)
            for name in sorted(reads):
                self.same_name(old, new, name)
            for name in sorted(reads & DUNDERS - set(self.base.bindings(old))):
                self.dunder(old, new, line, stmt, name)
            for node in ast.walk(stmt):
                if isinstance(node, _IMPORTS) and self.base.imported(old, node) != self.head.imported(new, node):
                    self.fail("origin", f"{old}:{node.lineno} `{ast.unparse(node)}` finds another module from {new}")
            was, now = (self.futures(tree.module(path)) for tree, path in ((self.base, old), (self.head, new)))
            annotated = any(getattr(node, "annotation", None) or getattr(node, "returns", None)
                            for node in ast.walk(stmt))
            if now - was or (annotated and was - now):
                self.fail("top-level", f"{new} and {old} do not have the same `__future__` imports")

    def dunder(self, old: str, new: str, line: int, stmt: ast.stmt, name: str) -> None:
        if name == "__name__" and any((b.file, b.node.lineno) == (old, line) for b, _ in self.report.logger_name):
            return
        if name == "__file__" and PurePosixPath(old).parent == PurePosixPath(new).parent:
            parents = {child: node for node in ast.walk(stmt) for child in ast.iter_child_nodes(node)}
            uses = [n for n in ast.walk(stmt) if isinstance(n, ast.Name) and n.id == name]
            if all(_only_the_folder(use, parents) for use in uses):
                return
        self.fail("origin", f"{old}:{line} reads `{name}`, which is another value in {new}")

    def shared_globals(self) -> None:
        """All users of a name rebound with `global` stay in one file."""
        for path in sorted({old for old, _ in self.files}):
            for name in sorted(self.base.rebound(path)):
                homes = {self.gone.get((path, s.lineno, s.col_offset), (s, path))[1]
                         for s in self.base.module(path).body if name in free_names(s) | bound_by(s)}
                if len(homes) > 1:
                    self.fail("global", f"`{name}` is rebound with `global` in {path}, and its users are now in "
                                        f"{', '.join(sorted(homes))}")


def _files(target: tuple) -> tuple[str, ...]:
    return {"file": lambda: (target[1],), "one of": lambda: target[1]}.get(target[0], tuple)()


def _say(origin: tuple) -> str:
    kind, *rest = origin
    if kind == "item":
        return f"{rest[0]}'s own `{rest[1]}`"
    if kind == "module":
        return f"the module {rest[0][1]}"
    if kind in ("unbound", "builtin"):
        return "not bound" if kind == "unbound" else "the builtin"
    return " ".join(str(part) for part in rest)


def _only_the_folder(use: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """Is this `__file__` read only as `Path(__file__)[.resolve()].parent` or `.parents`?"""
    call = parents.get(use)
    if not (isinstance(call, ast.Call) and call.args == [use] and ast.unparse(call.func) in ("Path", "pathlib.Path")):
        return False
    node = parents.get(call)
    while isinstance(node, ast.Attribute) and node.attr in ("resolve", "absolute"):
        node = parents.get(parents.get(node))
    return isinstance(node, ast.Attribute) and node.attr in ("parent", "parents")


def apply(report, repo: str, base: str, head: str, compared: list[str], marked: bool) -> None:
    """Judge one comparison. `compared` is the original's list of changed Python files."""
    listed = _git(repo, "diff", "--name-only", "--no-renames", "-z", base, head).split("\0")
    python = [path for path in listed if path in set(compared)]
    other = [path for path in listed if path and path not in set(compared)]
    trees = [Tree(repo, ref, frozenset(python)) for ref in (base, head)]
    rules = Rules(report, *trees)
    rules.explain_pairs()
    rules.comments(python)
    if marked:
        rules.marked(python, other)
    else:
        for path in other:
            if rules.names_a_new_path(path) and not rules.data_file(path):
                rules.fail("protection-list", f"{path} names a new file in a form that is not accepted")
    # One difference is met twice, as a definition and as part of a statement.
    for name, rows in vars(report.rules).items():
        setattr(report.rules, name, list(dict.fromkeys(rows)))
