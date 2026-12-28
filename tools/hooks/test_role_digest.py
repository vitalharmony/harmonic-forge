#!/usr/bin/env python3
"""Tests for role_digest.py (harmonic-forge#1776, reforge epoch 2): the size
limit (AC1), the card and verbatim rendering (AC2), pin drift (AC3), a missing,
unreadable or malformed manifest, a malformed or duplicate registry row, an
escaped id and an import-time failure (AC5), the
overflow id in emitted order, the SessionStart source filter, the lane cross-check (survivor 7)
and per-role selection (survivor 8). The limits are literals here, never read
from the module, so raising the module's idea of a limit cannot pass AC1.

Every hook subprocess runs with a neutral temp-dir `cwd` in its payload and as
its working directory: the forge suite also runs in `harmonic-forge-lane2` and
`-lane3` checkouts, and `resolve_lane` reads a lane from the cwd's name."""
from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SCRIPT = HERE / "role_digest.py"
DIGESTS = ROOT / "rules" / "digests"
REGISTRY = ROOT / "tools" / "rules" / "registry.toml"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tools" / "rules"))
import role_digest as rd  # noqa: E402

CONTEXT_LIMIT = 10_000
CARD_LIMIT = 1_000
LANES = ("1", "2", "3", None)
ROLE_FILES = ("lane1.txt", "lane2.txt", "lane3.txt", "nolane.txt")
NEUTRAL = ""  # set by setUpModule, removed by tearDownModule: no temp dir outlives the run


def setUpModule():
    global NEUTRAL
    NEUTRAL = tempfile.mkdtemp(prefix="role-digest-neutral-")


def tearDownModule():
    shutil.rmtree(NEUTRAL, ignore_errors=True)


def run(lane: str | None, payload: dict | str | None, script: Path = SCRIPT,
        cwd: str | None = None, launched: bool = True) -> subprocess.CompletedProcess:
    """Run the hook. A dict payload gets `cwd` (default NEUTRAL) unless it names one. A
    lane is `launched`, as the launcher exports `LANE_AGENT` with `LANE`, unless told not."""
    env = {k: v for k, v in os.environ.items() if k not in ("LANE", "LANE_AGENT")}
    if lane is not None:
        env["LANE"] = lane
        if launched:
            env["LANE_AGENT"] = "claude"
    if isinstance(payload, dict):
        payload = json.dumps({"cwd": cwd or NEUTRAL, **payload})
    return subprocess.run([sys.executable, str(script)], input=payload or "", capture_output=True,
                          text=True, env=env, cwd=NEUTRAL, timeout=30)


def emitted(proc: subprocess.CompletedProcess) -> str:
    out = json.loads(proc.stdout)
    hook = out["hookSpecificOutput"]
    assert hook["hookEventName"] == "SessionStart", hook
    return hook["additionalContext"]


ROWS = rd.load_registry()


def ids_of(name: str) -> list[str]:
    return [rid for rid, _pin, _n in rd.read_manifest(DIGESTS / name)]


class SizeLimit(unittest.TestCase):
    """TC1 (AC1): valid JSON under 10,000 characters for every role, and no overflow id."""

    def test_every_lane_emits_under_the_limit(self):
        for lane in LANES:
            with self.subTest(lane=lane):
                proc = run(lane, {"source": "startup"})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                text = emitted(proc)
                self.assertLess(len(text), CONTEXT_LIMIT)
                self.assertEqual(text, rd.context(lane, ROWS))

    def test_no_role_overflows(self):
        for lane in LANES:
            with self.subTest(lane=lane):
                self.assertIsNone(rd.overflow(lane, ROWS),
                                  f"{rd.role_file(lane)} reaches {CONTEXT_LIMIT} characters at "
                                  f"{rd.overflow(lane, ROWS)}: drop or move that rule")

    def test_lane_maps_to_its_file(self):
        self.assertEqual([rd.role_file(x) for x in ("1", "2", "3", None, "", "4", "unknown")],
                         ["lane1.txt", "lane2.txt", "lane3.txt", "nolane.txt", "nolane.txt",
                          "nolane.txt", "nolane.txt"])


class Card(unittest.TestCase):
    """TC2 (AC2): every output holds the precheck card, under 1,000 characters."""

    def test_every_output_holds_the_card(self):
        card = rd.card(ROWS)
        self.assertLess(len(card), CARD_LIMIT)
        for lane in LANES:
            with self.subTest(lane=lane):
                text = emitted(run(lane, {"source": "startup"}))
                self.assertIn("\n\n# Precheck card\n", text)
                self.assertTrue(text.endswith("\n\n" + card))
                for rid in ("R-0419", "R-0441"):
                    self.assertIn(rd.render_line(ROWS[rid]), text)


class ListedOnce(unittest.TestCase):
    """harmonic-forge#2196 AC1, AC2: how questions are numbered, and that a failure is
    logged when it is noticed (R-0432), each reach every role exactly once."""

    TEXTS = ("- Questions to the operator are numbered from Q1. A clear or a new session restarts at Q1 "
             "and re-asks open questions under new numbers. Until then, no number is reused or changed.",
             "- The moment a protocol failure is noticed, or the operator names one, ")

    def test_each_is_there_once_for_every_role_and_source(self):
        for lane in LANES:
            for source in ("startup", "clear", "compact"):
                text = emitted(run(lane, {"source": source}))
                for line in self.TEXTS:
                    with self.subTest(lane=lane, source=source, line=line[:40]):
                        self.assertEqual(text.count(line), 1)


class Verbatim(unittest.TestCase):
    """TC3 (AC2): every rule line is the registry statement byte for byte."""

    def test_every_line_is_the_rendered_registry_row(self):
        import query_rules
        loaded = {r["id"] for r in query_rules.load_rules(REGISTRY)}
        for name in ROLE_FILES + ("card.txt",):
            for rid in ids_of(name):
                with self.subTest(name=name, rid=rid):
                    self.assertIn(rid, loaded)
                    row = ROWS[rid]
                    line = rd.render_line(row)
                    self.assertTrue(line.startswith(f"- {row['statement']} ({rid})"))
        for lane in LANES:
            name = rd.role_file(lane)
            lines = emitted(run(lane, {"source": "startup"})).split("\n\n")[0].splitlines()
            lines = lines[lines.index(rd.HEADINGS[name]) + 1:]
            with self.subTest(lane=lane):
                self.assertEqual(lines, [rd.render_line(ROWS[rid]) for rid in ids_of(name)])


class MissingFile(unittest.TestCase):
    """TC5 (AC5): a missing manifest, card or registry exits 0, stdout empty, one stderr line."""

    def _tree(self, drop: str | None = None) -> Path:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (tmp / "tools" / "hooks").mkdir(parents=True)
        (tmp / "tools" / "rules").mkdir(parents=True)
        for name in ("role_digest.py", "compaction_marker.py"):
            shutil.copy(HERE / name, tmp / "tools" / "hooks" / name)
        if drop != "registry":
            shutil.copy(REGISTRY, tmp / "tools" / "rules" / "registry.toml")
        (tmp / "rules" / "digests").mkdir(parents=True)
        for name in ROLE_FILES + ("card.txt",):
            if name != drop:
                shutil.copy(DIGESTS / name, tmp / "rules" / "digests" / name)
        return tmp

    def _one_stderr_line(self, tmp: Path, lane: str | None, names: str) -> str:
        proc = run(lane, {"source": "startup"}, tmp / "tools" / "hooks" / "role_digest.py")
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))
        lines = proc.stderr.splitlines()
        self.assertEqual(len(lines), 1, proc.stderr)
        self.assertIn(names, lines[0])
        return lines[0]

    def test_a_missing_manifest(self):
        tmp = self._tree("lane1.txt")
        self._one_stderr_line(tmp, "1", str(tmp / "rules" / "digests" / "lane1.txt"))

    def test_a_missing_card(self):
        tmp = self._tree("card.txt")
        self._one_stderr_line(tmp, None, str(tmp / "rules" / "digests" / "card.txt"))

    def test_a_missing_registry(self):
        tmp = self._tree("registry")
        self._one_stderr_line(tmp, "2", str(tmp / "tools" / "rules" / "registry.toml"))

    def test_an_unknown_id_names_the_manifest_and_the_id(self):
        tmp = self._tree()
        with (tmp / "rules" / "digests" / "lane3.txt").open("a", encoding="utf-8") as fh:
            fh.write("R-9999 00000000\n")
        line = self._one_stderr_line(tmp, "3", str(tmp / "rules" / "digests" / "lane3.txt"))
        self.assertIn("R-9999", line)

    def test_a_malformed_manifest_line_names_the_manifest(self):
        tmp = self._tree()
        lane1 = tmp / "rules" / "digests" / "lane1.txt"
        with lane1.open("a", encoding="utf-8") as fh:
            fh.write("R-0419 zz\n")
        number = len(lane1.read_text(encoding="utf-8").splitlines())
        line = self._one_stderr_line(tmp, "1", str(lane1))
        self.assertIn(f"line {number}", line)

    def test_an_unreadable_manifest_names_the_manifest(self):
        for how in ("not utf-8", "a directory"):
            with self.subTest(how=how):
                tmp = self._tree()
                lane2 = tmp / "rules" / "digests" / "lane2.txt"
                if how == "not utf-8":
                    lane2.write_bytes(b"R-0419 180983fe\n\xff\xfe\n")
                else:
                    lane2.unlink()
                    lane2.mkdir()
                self._one_stderr_line(tmp, "2", str(lane2))

    def _bad_registry_row(self, old: str, new: str) -> Path:
        """A tree whose registry row R-0091 (cited by lane1.txt) has `old` replaced by `new`."""
        tmp = self._tree()
        registry = tmp / "tools" / "rules" / "registry.toml"
        text = registry.read_text(encoding="utf-8")
        head, row = text.split('id = "R-0091"\n', 1)
        self.assertIn(old, row.split("[[rule]]", 1)[0])
        registry.write_text(head + 'id = "R-0091"\n' + row.replace(old, new, 1), encoding="utf-8")
        return tmp

    def _registry_row_fails(self, tmp: Path, why: str):
        line = self._one_stderr_line(tmp, "1", str(tmp / "tools" / "rules" / "registry.toml"))
        self.assertIn("R-0091", line)
        self.assertIn(why, line)

    def test_a_registry_row_missing_its_statement(self):
        statement = 'statement = "' + ROWS["R-0091"]["statement"] + '"\n'
        self._registry_row_fails(self._bad_registry_row(statement, ""), "statement is missing")

    def test_a_registry_row_with_a_non_string_statement(self):
        statement = 'statement = "' + ROWS["R-0091"]["statement"] + '"\n'
        self._registry_row_fails(self._bad_registry_row(statement, "statement = 42\n"),
                                 "statement is not a string")

    def test_a_registry_row_with_a_non_list_excepted_by(self):
        tmp = self._bad_registry_row('excepted_by = ["R-0351", "R-0415"]\n', "excepted_by = 7\n")
        self._registry_row_fails(tmp, "excepted_by is not a string or a list of strings")

    def test_a_duplicate_registry_id_is_refused(self):
        """A second row for R-0091 is refused naming the id, never kept last-wins."""
        tmp = self._tree()
        registry = tmp / "tools" / "rules" / "registry.toml"
        with registry.open("a", encoding="utf-8") as fh:
            fh.write('\n[[rule]]\nid = "R-0091"\nstatement = "A later row."\ntext_sha = "0"\n')
        self._registry_row_fails(tmp, "duplicate id")

    def test_an_id_with_a_newline_stays_one_stderr_line(self):
        """A row whose id holds a newline and lacks its statement: the echoed id is escaped."""
        statement = 'statement = "' + ROWS["R-0091"]["statement"] + '"\n'
        tmp = self._bad_registry_row(statement, "")
        registry = tmp / "tools" / "rules" / "registry.toml"
        text = registry.read_text(encoding="utf-8")
        registry.write_text(text.replace('id = "R-0091"\n', 'id = "R-0091\\nsecond line"\n', 1),
                            encoding="utf-8")
        line = self._one_stderr_line(tmp, "1", str(registry))
        self.assertIn("R-0091\\nsecond line: statement is missing", line)

    def test_an_import_time_failure_is_one_stderr_line(self):
        """compaction_marker raising at import (no writable temp dir) reaches main's catch-all."""
        import builtins
        import contextlib
        import io
        from unittest import mock
        real_import = builtins.__import__

        def failing_import(name, *args, **kwargs):
            if name == "compaction_marker":
                raise FileNotFoundError("No usable temporary directory found")
            return real_import(name, *args, **kwargs)

        out, err = io.StringIO(), io.StringIO()
        stdin = io.StringIO(json.dumps({"source": "startup", "cwd": NEUTRAL}))
        with mock.patch.object(builtins, "__import__", failing_import), \
                mock.patch.object(sys, "stdin", stdin), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = rd.main()
        self.assertEqual((rc, out.getvalue()), (0, ""))
        self.assertEqual(err.getvalue().splitlines(),
                         ["role_digest: FileNotFoundError: no digest emitted"])


class SourceFilter(unittest.TestCase):
    """TC6: resume and fork emit nothing; startup, clear, compact and empty stdin emit."""

    def test_resume_and_fork_emit_nothing(self):
        for source in ("resume", "fork"):
            with self.subTest(source=source):
                proc = run("1", {"source": source, "session_id": "s"})
                self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))

    def test_startup_clear_compact_and_empty_stdin_emit(self):
        for payload in ({"source": "startup"}, {"source": "clear"}, {"source": "compact"},
                        "", "not json", "[]", {"session_id": "s"}):
            with self.subTest(payload=payload):
                proc = run("1", payload)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("(R-0419)", emitted(proc))


def _fixture(tmp: Path) -> Path:
    digests = tmp / "digests"
    shutil.copytree(DIGESTS, digests)
    return digests


class Drift(unittest.TestCase):
    """TC7/TC7b (AC3): a changed text_sha or statement on a cited row fails, naming the slot."""

    def _assert_drift(self, name: str, field: str):
        rid = ids_of(name)[0]
        number = next(n for r, _p, n in rd.read_manifest(DIGESTS / name) if r == rid)
        old = next(p for r, p, _n in rd.read_manifest(DIGESTS / name) if r == rid)
        rows = copy.deepcopy(ROWS)
        rows[rid][field] = rows[rid][field] + "x"
        problems = [p for p in rd.pin_drift(rows) if p.startswith(f"rules/digests/{name}:")]
        self.assertEqual(len(problems), 1, problems)
        for part in (f"rules/digests/{name}:{number}", rid, old, rd.pin_of(rows[rid]),
                     "re-check the slot"):
            self.assertIn(part, problems[0])

    def test_live_manifests_have_no_drift(self):
        self.assertEqual(rd.pin_drift(ROWS), [])

    def test_a_changed_text_sha(self):
        for name in ("lane1.txt", "card.txt"):
            with self.subTest(name=name):
                self._assert_drift(name, "text_sha")

    def test_a_changed_statement(self):
        for name in ("lane2.txt", "card.txt"):
            with self.subTest(name=name):
                self._assert_drift(name, "statement")

    def test_a_zeroed_pin_in_every_manifest_is_drift(self):
        """Every manifest is scanned: a zeroed pin in each one, lane3 and nolane included."""
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        digests = _fixture(tmp)
        for name in ROLE_FILES + ("card.txt",):
            path = digests / name
            rid, pin, _n = rd.read_manifest(path)[0]
            path.write_text(path.read_text(encoding="utf-8").replace(f"{rid} {pin}\n",
                                                                     f"{rid} 00000000\n", 1),
                            encoding="utf-8")
        problems = rd.pin_drift(ROWS, digests)
        for name in ROLE_FILES + ("card.txt",):
            with self.subTest(name=name):
                self.assertEqual(len([p for p in problems
                                      if p.startswith(f"rules/digests/{name}:")]), 1, problems)


class Exceptions(unittest.TestCase):
    """TC8: excepted_by renders as an Exception suffix, a string or a comma-joined list."""

    def test_string_and_list(self):
        self.assertTrue(rd.render_line(ROWS["R-0386"]).endswith(" Exception: R-0441"))
        self.assertTrue(rd.render_line(ROWS["R-0091"]).endswith(" Exception: R-0351, R-0415"))


class Overflow(unittest.TestCase):
    """TC9: a fixture manifest padded past the cap names the first overflowing id;
    TC9b: at run time the hook still emits it, with one stderr line naming that id."""

    def _padded(self) -> tuple[Path, str]:
        """A fixture digests dir whose lane2.txt overflows; and the first overflowing id."""
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        digests = _fixture(tmp)
        longest = sorted(ROWS.values(), key=lambda r: -len(rd.render_line(r)))
        lane = digests / "lane2.txt"
        text = lane.read_text(encoding="utf-8")
        # Padding lands before the blank line and card, so count only the role block:
        # the padded rule that takes it to the cap holds character 10,000.
        total = len(rd.context("2", ROWS, digests)) - len("\n\n" + rd.card(ROWS, digests))
        first = None
        for row in longest:
            if row["id"] in ids_of("lane2.txt"):
                continue
            text += f"{row['id']} {rd.pin_of(row)}\n"
            total += 1 + len(rd.render_line(row))
            if total >= CONTEXT_LIMIT:
                first = row["id"]
                break
        lane.write_text(text, encoding="utf-8")
        self.assertIsNotNone(first)
        return digests, first

    def test_padding_names_the_first_overflowing_id(self):
        digests, first = self._padded()
        self.assertEqual(rd.overflow("2", ROWS, digests), first)
        self.assertGreaterEqual(len(rd.context("2", ROWS, digests)), CONTEXT_LIMIT)

    def test_a_run_time_overflow_is_emitted_with_one_stderr_line(self):
        """Operator ruling 2026-12-09 ("1 y"): the hook still emits an overflowing
        context, and writes one stderr line naming the role file and the first id."""
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (tmp / "tools" / "hooks").mkdir(parents=True)
        (tmp / "tools" / "rules").mkdir(parents=True)
        for name in ("role_digest.py", "compaction_marker.py"):
            shutil.copy(HERE / name, tmp / "tools" / "hooks" / name)
        shutil.copy(REGISTRY, tmp / "tools" / "rules" / "registry.toml")
        (tmp / "rules").mkdir()
        digests, first = self._padded()
        shutil.copytree(digests, tmp / "rules" / "digests")
        proc = run("2", {"source": "startup"}, tmp / "tools" / "hooks" / "role_digest.py")
        self.assertEqual(proc.returncode, 0)
        self.assertGreaterEqual(len(emitted(proc)), CONTEXT_LIMIT)
        lines = proc.stderr.splitlines()
        self.assertEqual(len(lines), 1, proc.stderr)
        self.assertIn("lane2.txt", lines[0])
        self.assertIn(first, lines[0])

    def _card_overflows(self) -> tuple[Path, str]:
        """A fixture digests dir whose lane1.txt is padded to just under the cap and whose
        card.txt gains one more rule, `last`, whose line holds character 10,000."""
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        digests = _fixture(tmp)
        taken = set(ids_of("lane1.txt")) | set(ids_of("card.txt"))
        spare = sorted((r for r in ROWS.values() if r["id"] not in taken),
                       key=lambda r: -len(rd.render_line(r)))
        last, padding = spare[0], spare[1:]
        room = CONTEXT_LIMIT - (1 + len(rd.render_line(last)))
        lane = digests / "lane1.txt"
        text = lane.read_text(encoding="utf-8")
        total = len(rd.context("1", ROWS, digests))
        for row in padding:
            if total + 1 + len(rd.render_line(row)) <= CONTEXT_LIMIT - 1:
                text += f"{row['id']} {rd.pin_of(row)}\n"
                total += 1 + len(rd.render_line(row))
        lane.write_text(text, encoding="utf-8")
        self.assertGreaterEqual(total, room, "padding left too wide a gap for the card rule")
        self.assertLess(len(rd.context("1", ROWS, digests)), CONTEXT_LIMIT)
        with (digests / "card.txt").open("a", encoding="utf-8") as fh:
            fh.write(f"{last['id']} {rd.pin_of(last)}\n")
        full = rd.context("1", ROWS, digests)
        self.assertTrue(full.endswith("\n" + rd.render_line(last)))
        self.assertGreaterEqual(len(full), CONTEXT_LIMIT)  # character 10,000 is in that line
        return digests, last["id"]

    def test_a_card_rule_that_overflows_is_the_one_named(self):
        """Character 10,000 lies in the card's last line, so that card rule is named,
        not the role manifest's last rule (overflow walks lines in emitted order)."""
        digests, last = self._card_overflows()
        self.assertEqual(rd.overflow("1", ROWS, digests), last)
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (tmp / "tools" / "hooks").mkdir(parents=True)
        (tmp / "tools" / "rules").mkdir(parents=True)
        for name in ("role_digest.py", "compaction_marker.py"):
            shutil.copy(HERE / name, tmp / "tools" / "hooks" / name)
        shutil.copy(REGISTRY, tmp / "tools" / "rules" / "registry.toml")
        (tmp / "rules").mkdir()
        shutil.copytree(digests, tmp / "rules" / "digests")
        proc = run("1", {"source": "startup"}, tmp / "tools" / "hooks" / "role_digest.py")
        self.assertEqual(proc.returncode, 0)
        self.assertGreaterEqual(len(emitted(proc)), CONTEXT_LIMIT)
        lines = proc.stderr.splitlines()
        self.assertEqual(len(lines), 1, proc.stderr)
        self.assertIn(f"at {last}:", lines[0])


class LaneCrossCheck(unittest.TestCase):
    """TC10 (survivor 7): the payload cwd overrides a wrong LANE and fills an unset one."""

    def test_lane2_checkout_gets_the_lane2_digest(self):
        for lane in ("1", None):
            with self.subTest(lane=lane):
                proc = run(lane, {"source": "startup", "cwd": "/x/harmonic-forge-lane2"})
                self.assertTrue(emitted(proc).startswith("# Lane 2 digest"))


class NoLaneOpening(unittest.TestCase):
    """harmonic-forge#2219: a session the launcher did not start is told that forge's
    pieces are loaded and not enforced, and one with `LANE` set to use the launcher."""

    LINE = "No-lane session: forge's pieces are loaded, not enforced."
    WARNING = ("WARNING: LANE is set, but the lane launcher did not start this session, so it is not a "
               "lane session. Start one with lane1, lane2 or lane3.")

    def _stray(self, lane: str, cwd: str | None = None) -> str:
        return emitted(run(lane, {"source": "startup"}, cwd=cwd, launched=False))

    def test_a_no_lane_text_opens_with_the_line(self):
        for source in ("startup", "clear", "compact"):
            with self.subTest(source=source):
                first, second = emitted(run(None, {"source": source})).splitlines()[:2]
                self.assertEqual(first, self.LINE)
                self.assertTrue(second.startswith("# No-lane digest"))
        for source in ("resume", "fork"):
            with self.subTest(source=source):
                self.assertEqual(run(None, {"source": source}).stdout, "")

    def test_a_lane_without_the_launcher_is_warned(self):
        for lane in ("1", "2", "3"):
            with self.subTest(lane=lane):
                lines = self._stray(lane).splitlines()
                self.assertEqual(lines[0], self.LINE)
                self.assertEqual(lines[1], self.WARNING)
                self.assertTrue(lines[2].startswith("# No-lane digest"))
        self.assertNotIn(self.WARNING, emitted(run(None, {"source": "startup"})))

    def test_a_launched_lane_shows_neither(self):
        for lane in ("1", "2", "3"):
            with self.subTest(lane=lane):
                text = emitted(run(lane, {"source": "startup"}))
                self.assertEqual(text, rd.context(lane, ROWS))
                self.assertNotIn(self.LINE, text)
                self.assertNotIn(self.WARNING, text)

    def test_the_folder_does_not_make_it_a_lane(self):
        """No `LANE` in a lane folder keeps that lane's text, as before."""
        self.assertIn(self.WARNING, self._stray("1", cwd="/x/harmonic-forge-lane2"))
        plain = emitted(run(None, {"source": "startup"}, cwd="/x/harmonic-forge-lane2"))
        self.assertTrue(plain.startswith("# Lane 2 digest"))

    def test_the_two_lines_count_toward_the_limit(self):
        self.assertLess(len(rd.context(None, ROWS, stray=True)), CONTEXT_LIMIT)
        self.assertIsNone(rd.overflow(None, ROWS, stray=True))
        digests = _fixture(Path(self.enterContext(tempfile.TemporaryDirectory())))
        rows = copy.deepcopy(ROWS)
        taken = set(ids_of("nolane.txt")) | set(ids_of("card.txt"))
        pad, last = [rid for rid in rows if rid not in taken][:2]
        opening = len(self.LINE) + len(rd.STRAY_LANE_WARNING) + 2
        with (digests / "nolane.txt").open("a", encoding="utf-8") as fh:
            fh.write("".join(f"{rid} {rd.pin_of(rows[rid])}\n" for rid in (pad, last)))
        # The role block, both lines counted, ends 5 characters past the limit, inside `last`.
        rows[pad]["statement"] = rows[last]["statement"] = ""
        block = len(rd.context(None, rows, digests, stray=True)) - len("\n\n" + rd.card(rows, digests))
        rows[last]["statement"] = "l" * opening
        rows[pad]["statement"] = "p" * (CONTEXT_LIMIT + 5 - block - opening)
        self.assertEqual(rd.overflow(None, rows, digests, stray=True), last)


class Selection(unittest.TestCase):
    """TC11 (survivor 8): each role manifest holds at least 15 ids no other role holds."""

    def test_each_manifest_has_its_own_rules(self):
        sets = {name: set(ids_of(name)) for name in ROLE_FILES}
        for name, ids in sets.items():
            others = set().union(*(s for n, s in sets.items() if n != name))
            with self.subTest(name=name):
                self.assertGreaterEqual(len(ids - others), 15)


if __name__ == "__main__":
    unittest.main()
