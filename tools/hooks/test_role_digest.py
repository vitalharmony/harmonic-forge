#!/usr/bin/env python3
"""Tests for role_digest.py (harmonic-forge#1776): the size limit (AC1), the card
and the R-id pins (AC2), pin drift (AC3), a missing file (AC5) and the
SessionStart source filter. The limits are literals here, never read from the
module, so raising the module's idea of a limit cannot pass AC1."""
from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SCRIPT = HERE / "role_digest.py"
DIGESTS = ROOT / "rules" / "digests"
REGISTRY = ROOT / "tools" / "rules" / "registry.toml"
sys.path.insert(0, str(HERE))
import role_digest as rd  # noqa: E402

CONTEXT_LIMIT = 10_000
CARD_LIMIT = 1_000
LANES = ("1", "2", "3", None)


def run(lane: str | None, stdin: str, script: Path = SCRIPT) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "LANE"}
    if lane is not None:
        env["LANE"] = lane
    return subprocess.run([sys.executable, str(script)], input=stdin, capture_output=True,
                          text=True, env=env, timeout=30)


def emitted(proc: subprocess.CompletedProcess) -> str:
    out = json.loads(proc.stdout)
    hook = out["hookSpecificOutput"]
    assert hook["hookEventName"] == "SessionStart", hook
    return hook["additionalContext"]


def card() -> str:
    return (DIGESTS / "precheck-card.md").read_text(encoding="utf-8").rstrip("\n")


class SizeLimit(unittest.TestCase):
    """AC1: valid JSON, digest + separator + card, under 10,000 characters."""

    def test_every_lane_emits_under_the_limit(self):
        for lane in LANES:
            with self.subTest(lane=lane):
                proc = run(lane, '{"source":"startup"}')
                self.assertEqual(proc.returncode, 0, proc.stderr)
                text = emitted(proc)
                self.assertLess(len(text), CONTEXT_LIMIT)
                digest = (DIGESTS / rd.digest_file(lane)).read_text(encoding="utf-8").rstrip("\n")
                self.assertEqual(text, digest + "\n\n" + card())

    def test_the_card_is_under_its_limit(self):
        self.assertLess(len(card()), CARD_LIMIT)

    def test_lane_maps_to_its_file(self):
        self.assertEqual([rd.digest_file(x) for x in ("1", "2", "3", None, "", "4", "lane1")],
                         ["lane1.md", "lane2.md", "lane3.md", "nolane.md", "nolane.md",
                          "nolane.md", "nolane.md"])


class CardAndPins(unittest.TestCase):
    """AC2: every output holds the precheck card, and every digest line's R-id resolves."""

    def test_every_output_holds_the_card(self):
        for lane in LANES:
            with self.subTest(lane=lane):
                text = emitted(run(lane, ""))
                self.assertTrue(text.endswith("\n\n" + card()))
                self.assertIn("R-0419", text)

    def test_every_digest_line_is_a_pinned_rule_that_resolves(self):
        registry = tomllib.loads(REGISTRY.read_text(encoding="utf-8"))
        self.assertEqual(rd.pin_drift(registry), [])
        ids = {row["id"] for row in registry["rule"]}
        for name in ("lane1.md", "lane2.md", "lane3.md", "nolane.md"):
            with self.subTest(name=name):
                cited = [rd.RULE_LINE.match(line).group(1)
                         for line in (DIGESTS / name).read_text(encoding="utf-8").splitlines()
                         if line.startswith("- ")]
                self.assertTrue(cited)
                self.assertLessEqual(set(cited), ids)

    def test_a_line_without_a_pin_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "lane1.md").write_text("# head\n- a rule with no pin (R-0419)\n", encoding="utf-8")
            problems = rd.pin_drift({"rule": [{"id": "R-0419", "text_sha": "0" * 64}]}, Path(tmp))
        self.assertEqual(len(problems), 1)
        self.assertIn("not a rule line", problems[0])

    def test_an_unknown_rule_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "lane1.md").write_text("- a rule (R-9999 @ 00000000)\n", encoding="utf-8")
            problems = rd.pin_drift({"rule": []}, Path(tmp))
        self.assertEqual(problems, ["rules/digests/lane1.md:1: R-9999 is not in the registry"])


class Drift(unittest.TestCase):
    """AC3: a changed text_sha for one cited rule fails until the line is re-pinned."""

    def test_a_changed_text_sha_names_file_rule_both_pins_and_the_fix(self):
        registry = tomllib.loads(REGISTRY.read_text(encoding="utf-8"))
        line = next(line for line in (DIGESTS / "lane1.md").read_text(encoding="utf-8").splitlines()
                    if line.startswith("- "))
        rid, old = rd.RULE_LINE.match(line).groups()
        fixture = copy.deepcopy(registry)
        row = next(r for r in fixture["rule"] if r["id"] == rid)
        new = "f" * 64 if not old.startswith("f") else "e" * 64
        row["text_sha"] = new
        problems = [p for p in rd.pin_drift(fixture) if "lane1.md" in p]
        self.assertEqual(len(problems), 1, problems)
        for part in ("rules/digests/lane1.md", rid, old, new[:8],
                     "re-read the rule and update the line"):
            self.assertIn(part, problems[0])


class MissingFile(unittest.TestCase):
    """AC5: a missing digest exits 0, prints nothing on stdout, one stderr line naming the file."""

    def _tree(self, keep: tuple[str, ...]) -> Path:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (tmp / "tools" / "hooks").mkdir(parents=True)
        shutil.copy(SCRIPT, tmp / "tools" / "hooks" / "role_digest.py")
        (tmp / "rules" / "digests").mkdir(parents=True)
        for name in keep:
            shutil.copy(DIGESTS / name, tmp / "rules" / "digests" / name)
        return tmp

    def test_a_missing_digest_prints_one_stderr_line(self):
        tmp = self._tree(("precheck-card.md", "lane2.md", "lane3.md", "nolane.md"))
        proc = run("1", '{"source":"startup"}', tmp / "tools" / "hooks" / "role_digest.py")
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        lines = proc.stderr.splitlines()
        self.assertEqual(len(lines), 1, proc.stderr)
        self.assertIn(str(tmp / "rules" / "digests" / "lane1.md"), lines[0])

    def test_a_missing_card_prints_one_stderr_line(self):
        tmp = self._tree(("nolane.md",))
        proc = run(None, "", tmp / "tools" / "hooks" / "role_digest.py")
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))
        lines = proc.stderr.splitlines()
        self.assertEqual(len(lines), 1, proc.stderr)
        self.assertIn(str(tmp / "rules" / "digests" / "precheck-card.md"), lines[0])


class SourceFilter(unittest.TestCase):
    """Resume and fork emit nothing; startup, clear, compact and an empty or unparseable stdin emit."""

    def test_resume_and_fork_emit_nothing(self):
        for source in ("resume", "fork"):
            with self.subTest(source=source):
                proc = run("1", json.dumps({"source": source, "session_id": "s"}))
                self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))

    def test_startup_clear_compact_and_empty_stdin_emit(self):
        for stdin in ('{"source":"startup"}', '{"source":"clear"}', '{"source":"compact"}',
                      "", "not json", "[]", '{"session_id":"s"}'):
            with self.subTest(stdin=stdin):
                proc = run("1", stdin)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("(R-0419 @ ", emitted(proc))


if __name__ == "__main__":
    unittest.main()
