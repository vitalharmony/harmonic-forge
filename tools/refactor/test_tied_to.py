"""Tests for tied_to.py (harmonic-forge#2286): one tie of each kind in a tiny repo, and this repo's own."""
from __future__ import annotations

import contextlib
import io
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import tied_to  # noqa: E402

FILES = {
    "tools/big.py": "def f():\n    return 1\n",
    "tools/user.py": "import big\n\n\ndef g():\n    from big import f\n    return f()\n",
    "tools/run.sh": "python3 -c 'from big import f'\npython3 tools/big.py\n",
    "tools/test_big.py": '''\
import inspect
from pathlib import Path
from unittest import mock

import big as b

NAMES = ("f", "g")


@mock.patch("big.f")
def test_direct(_):
    pass


def test_others(monkeypatch):
    for name in NAMES:
        mock.patch.object(b, name)
        mock.patch(f"big.{name}")
    monkeypatch.setattr(b, "f", None)
    b.f = None


def test_source():
    assert "x" not in inspect.getsource(b.f)
    assert "x" not in Path("tools/big.py").read_text()
''',
    "tools/checks.py": '''\
import re

GUARDED = ("tools/big.py", "tools/other.py")
SKIPPED = ["tools/big.py"]
PATTERN = re.compile(r"(^|/)tools/(small|big)\\.py$")
COMMAND = ["tools/big.py", "--all"]


def check(path):
    """Not a tie: tools/big.py in a docstring."""
    return path == "tools/big.py"
''',
    "deny.json": '{\n "deny": [\n  "Edit(./**/tools/big.py)"\n ],\n "regexes": ["tools/big\\\\.py"]\n}\n',
    "registry.toml": '[[tool]]\npath = "tools/big.py"\ncite = "tools/big.py:2"\n',
    "docs/x.md": "Run `big.py`.\nSee bigger.py and not-big.py.\n",
}


def listing(repo: Path, file: str) -> tuple[int, dict[str, list[str]], str]:
    printed, errors = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(errors):
        code = tied_to.main([file, "--repo", str(repo)])
    sections: dict[str, list[str]] = {}
    for line in printed.getvalue().split("\n"):
        head = re.fullmatch(r"(\S.*): (none|\d+)", line)
        if head:
            sections[head[1]] = []
        elif line.startswith("  "):
            sections[list(sections)[-1]].append(line.split("  ")[1])
    return code, sections, printed.getvalue() + errors.getvalue()


class TiedToTests(unittest.TestCase):
    def make(self, files: dict[str, str]) -> Path:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        repo = Path(folder.name)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        for name, body in files.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(body)
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        return repo

    def test_each_kind_of_tie_is_in_its_own_section(self):
        code, sections, _ = listing(self.make(FILES), "tools/big.py")
        self.assertEqual(code, 0)
        self.assertEqual(sections, {
            "importers": ["tools/run.sh:1", "tools/test_big.py:5", "tools/user.py:1"],
            "imports made inside a function": ["tools/user.py:5"],
            "test patches": [f"tools/test_big.py:{n}" for n in (10, 17, 18, 19, 20)],
            "tests that read the source": ["tools/test_big.py:24", "tools/test_big.py:25"],
            "code holding the path (path-keyed checks)": ["tools/checks.py:6", "tools/checks.py:11", "tools/run.sh:2"],
            "protection lists": ["deny.json:3", "tools/checks.py:3", "tools/checks.py:4"],
            "regex protection": ["deny.json:5", "tools/checks.py:5"],
            "registries and data files": ["registry.toml:2"],
            "line citations": ["registry.toml:3"],
            "docs": ["docs/x.md:1"],
        })

    def test_a_list_that_lets_things_through_says_so(self):
        text = listing(self.make(FILES), "tools/big.py")[2]
        self.assertIn('SKIPPED: SKIPPED = ["tools/big.py"] (by its name this list lets things through)', text)

    def test_a_kind_with_no_example_says_none_and_the_blind_spots_end_the_list(self):
        code, sections, text = listing(self.make({"a.py": "x = 1\n"}), "a.py")
        self.assertEqual((code, set(map(len, sections.values()))), (0, {0}))
        self.assertEqual(text.count(": none"), len(tied_to.SECTIONS))
        self.assertTrue(text.rstrip().endswith(tied_to.BLIND))
        for blind in ("built from parts", "by path through a variable", "other repos", "untracked", "by its folder"):
            self.assertIn(blind, text)

    def test_an_untracked_file_is_refused(self):
        repo = self.make({"a.py": "x = 1\n"})
        (repo / "b.py").write_text("y = 1\n")
        code, _, text = listing(repo, "b.py")
        self.assertEqual(code, 2)
        self.assertIn("git add", text)

    def test_a_file_that_does_not_parse_is_named(self):
        repo = self.make({"a.py": "x = 1\n", "b.py": "import a\ndef (\n", "c.py": "def (\n"})
        self.assertEqual(listing(repo, "a.py")[1]["importers"], ["b.py:1"])

    def test_this_repos_own_filing_script(self):
        code, sections, _ = listing(HERE.parents[1], "tools/gh/gh_issue.py")
        self.assertEqual(code, 0)
        lists = {row.rsplit(":", 1)[0] for row in sections["protection lists"]}
        self.assertLessEqual({"tools/runner/deny_manifest.json", "tools/runner/te-runner.settings.json"}, lists)
        self.assertTrue(any(row.startswith("tools/gh/preclose_check.py:") for row in sections["regex protection"]))
        for section in ("importers", "imports made inside a function", "test patches"):
            self.assertTrue(sections[section], section)


if __name__ == "__main__":
    unittest.main()
