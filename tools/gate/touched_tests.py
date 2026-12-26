#!/usr/bin/env python3
"""The tests a branch's changed files need before a push (harmonic-forge#2147).

`mise run local-check` runs this first, from the checkout root. It compares
`HEAD` with its merge base on `origin/main` and does one of two things:

- A changed module that other code imports needs the full suite. It names the
  module and one importer, and exits 1, so `local-check` records no receipt.
  It does the same when it cannot tell: no merge base, or a file that does not
  parse, the changed one included.
- Otherwise it runs the tests a change needs, and exits with their result. A
  test is needed if it changed, imports a changed module, holds a changed
  file's name in a string, or holds a string equal to a changed module's name
  without `.py`. Its own tests always run: they check the list of shell
  importers below. A test that no check runs is named.

Imports are read with `ast` from git's own objects, at the merge base and at
`HEAD`, so a deleted module's old importers count.

Not covered, by design: a tool that runs a script by path does not import it,
a test that refers to a script in any other way is not found (an import inside
a code string, for one), and checks that read the whole repo can still fail in
CI. CI runs everything, and a merge needs it green.
"""
from __future__ import annotations

import ast
import functools
import importlib.util
import os
import subprocess
import sys
import unittest
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
#: Modules imported by Python inside a shell script or a mise task, which `ast`
#: cannot read. `test_touched_tests.py` keeps this equal to what they import, in
#: the plain forms it reads: `import a, b`, `from a import b`, `__import__("a")`.
#: It does not see a dotted module, a name after `as`, or a test module.
SHELL_IMPORTS = {
    "emit": "tools/telemetry/transcript_backup.sh",
    "instance": "mise.toml",
    "lane_targets": "tools/lane/lanes-claude",
    "manifest_slots": "tools/lane/_gh_config_dir.sh",
    "xf_envelope": "tools/lane/cross_family_call.sh",
}


class NeedsFullCheck(Exception):
    """The reason only `mise run check` will do."""


def git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    done = subprocess.run(["git", "-C", str(root), *args], input=data, capture_output=True)
    if done.returncode:
        why = done.stderr.decode(errors="replace").strip() or f"exit {done.returncode}"
        raise NeedsFullCheck(f"git {args[0]} failed: {why}")
    return done.stdout


def is_test(path: str) -> bool:
    name = Path(path).name
    return name.startswith("test_") and name.endswith(".py")


def files_at(root: Path, rev: str) -> dict[str, str]:
    """Every regular file at `rev`, and its object id. Not a link or a submodule."""
    entries = git(root, "ls-tree", "-r", "-z", rev).decode(errors="surrogateescape").split("\0")
    rows = (entry.partition("\t") for entry in entries)
    return {path: meta.split()[2] for meta, _, path in rows if path and meta.startswith("100")}


def python_sources(root: Path, rev: str) -> dict[str, bytes]:
    """Every non-test Python file at `rev`: `.py`, or a Python `#!` line and no suffix."""
    wanted = [(path, oid) for path, oid in files_at(root, rev).items()
              if not is_test(path) and Path(path).suffix in ("", ".py")]
    out = git(root, "cat-file", "--batch", data="".join(f"{oid}\n" for _, oid in wanted).encode())
    sources, at = {}, 0
    for path, _ in wanted:
        end = out.index(b"\n", at)
        size = int(out[at:end].split()[2])
        text, at = out[end + 1:end + 1 + size], end + size + 2
        first = text.split(b"\n", 1)[0]
        if path.endswith(".py") or (first.startswith(b"#!") and b"python" in first):
            sources[path] = text
    return sources


@functools.lru_cache(maxsize=None)
def names_and_strings(source: bytes) -> tuple[set[str], set[str], bool] | None:
    """(imported names, string constants, uses importlib), or None if it does not parse."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None
    names: set[str] = set()
    strings: set[str] = set()
    dynamic = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found = [alias.name for alias in node.names]
            if isinstance(node, ast.ImportFrom) and node.module:
                found.append(node.module)
            for name in found:
                names |= {name, name.rsplit(".", 1)[-1]}
                dynamic = dynamic or name.split(".")[0] == "importlib"
        elif isinstance(node, ast.Name) and node.id == "__import__":
            dynamic = True
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            strings.add(node.value)
    return names, strings, dynamic


def imports(source: bytes, module: str) -> bool:
    """Does this non-test file import the module at path `module`? One that does not parse does."""
    read = names_and_strings(source)
    if read is None:
        return True
    names, strings, dynamic = read
    path = Path(module)
    return path.stem in names or (dynamic and any(
        text == path.stem or text.endswith(path.name) for text in strings))


def shared_module(changed: list[str], trees: list[dict[str, bytes]]) -> tuple[str, str] | None:
    """(a changed module, a file that imports it), or None. The module can be a test file."""
    for module in changed:
        if not module.endswith(".py") and not any(module in tree for tree in trees):
            continue  # not a Python file
        if Path(module).stem in SHELL_IMPORTS:
            return module, SHELL_IMPORTS[Path(module).stem]
        for tree in trees:
            for path, source in tree.items():
                if path != module and imports(source, module):
                    return module, path
    return None


def needs(test: Path, changed: list[str], root: Path) -> bool:
    """Is this test file changed, or does it import or name a changed file?"""
    # Built, not written out: the whole name in a string here would read as loading that test.
    if str(test.relative_to(root)) in changed or test.name == f"test_{Path(__file__).name}":
        return True
    read = names_and_strings(test.read_bytes())
    if read is None:
        return True
    names, strings, _ = read
    return any((path.endswith(".py") and Path(path).stem in names | strings)
               or any(Path(path).name in text for text in strings) for path in changed)


def private_runner(root: Path):
    """`tools/run_tests.py` under a private name. Two tests import `run_tests`
    and call its `main()`; limiting the shared module would make them run
    themselves without end."""
    tools = str(root / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)  # its own sibling imports
    spec = importlib.util.spec_from_file_location("_touched_tests_runner", root / "tools" / "run_tests.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    return runner


def limit(runner, tests: list[Path]) -> None:
    """Make the runner see and load only `tests`, each from its own folder, in the runner's order."""
    def build_suite() -> unittest.TestSuite:
        loader, suite = unittest.TestLoader(), unittest.TestSuite()
        for name in runner.TEST_DIRS:
            folder = runner.ROOT / name
            if not folder.is_dir():
                continue
            sys.path.insert(0, str(folder))
            for test in tests:
                if test.parent == folder.resolve():
                    suite.addTest(loader.loadTestsFromName(test.stem))
        return suite

    runner._test_files = lambda: tests
    runner.build_suite = build_suite


def main(root: Path = ROOT) -> int:
    if os.environ.get("HF_CHECK_RECEIPT_SOURCE") == "l1-post-scratch":
        print("touched-tests: skipped in l1-post's scratch check; the PR's CI runs the suite")
        return 0
    try:
        base = git(root, "merge-base", "origin/main", "HEAD").decode().strip()
        listed = git(root, "diff", "--name-only", "--no-renames", "-z", base, "HEAD")
        changed = [path for path in listed.decode(errors="surrogateescape").split("\0") if path]
        head = python_sources(root, "HEAD")
        for path in changed:
            if (path.endswith(".py") or path in head) and (root / path).is_file() \
                    and names_and_strings((root / path).read_bytes()) is None:
                raise NeedsFullCheck(f"{path} does not parse")
        hit = shared_module(changed, [head, python_sources(root, base)])
        if hit:
            raise NeedsFullCheck(f"{hit[0]} changed, and {hit[1]} imports it (or cannot be parsed)")
    except NeedsFullCheck as why:
        print(f"touched-tests: {why}; run `mise run check`", file=sys.stderr)
        return 1
    runner = private_runner(root)
    known = [path.resolve() for path in runner._test_files()]
    found = [test for test in map((root.resolve()).joinpath, filter(is_test, files_at(root, "HEAD")))
             if test.is_file() and needs(test, changed, root.resolve())]
    for test in found:
        if test.resolve() not in known:
            print(f"touched-tests: {test.relative_to(root.resolve())} is not run here, by `mise run check` "
                  "or by CI; run it yourself")
    tests = [test for test in known if needs(test, changed, root.resolve())]
    if not tests:
        print("touched-tests: no test that a check runs names these files")
        return 0
    print(f"touched-tests: running {len(tests)} of {len(known)} test files")
    limit(runner, tests)
    return runner.main()


if __name__ == "__main__":
    raise SystemExit(main())
