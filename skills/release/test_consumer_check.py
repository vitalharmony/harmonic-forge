"""harmonic-forge#1925: the release consumer check and its notes section."""
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import consumer_check as cc  # noqa: E402


@dataclass
class _Project:
    name: str
    repo: str | None
    path: Path | None
    onboarded: bool = True

    @property
    def checkout(self) -> Path | None:
        return self.path


class _Runner:
    """Records every argv; sync_rules exits by checkout name, other checks pass."""

    def __init__(self, failing: set[str] = frozenset()):
        self.calls: list[list[str]] = []
        self.failing = failing

    def __call__(self, argv: list[str]) -> tuple[int, str]:
        self.calls.append(argv)
        if "--verify" in argv and Path(argv[-1]).name in self.failing:
            return 1, "[DRIFT] does not match its platform declaration."
        return 0, "ok"


class TableTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / "forge"
        for name in ("forge", "good", "drift", "plain"):
            (base / name / ".claude").mkdir(parents=True)
        (base / "good" / ".claude" / "effects.toml").write_text("")
        (base / "drift" / ".claude" / "effects.toml").write_text("")
        self.locked = base / "locked"
        self.locked.mkdir()
        os.chmod(self.locked, 0)
        self.addCleanup(os.chmod, self.locked, 0o755)
        self.projects = [
            _Project("forge", "vitalharmony/harmonic-forge", self.root),
            _Project("good", "o/good", base / "good"),
            _Project("drift", "o/drift", base / "drift"),
            _Project("gone", "o/gone", base / "gone"),
            _Project("locked", "o/locked", self.locked),
            _Project("plain", "o/plain", base / "plain"),
        ]

    def cells(self, runner: _Runner) -> dict[str, dict[str, str]]:
        rows, _findings = cc.build_table(self.projects, self.root, runner)
        return dict(rows)

    def test_pass_fail_unreachable_and_na(self) -> None:
        """Issue test case 1, plus AC2's unreadable path."""
        cells = self.cells(_Runner(failing={"drift"}))
        self.assertEqual(cells["o/good"], {"sync_rules": "pass", "effects": "pass",
                                           "lane sources": "n.a."})
        self.assertEqual(cells["o/drift"]["sync_rules"], "fail")
        self.assertEqual(cells["o/gone"]["sync_rules"], "unreachable")
        self.assertEqual(cells["o/gone"]["effects"], "unreachable")
        self.assertEqual(cells["o/plain"]["effects"], "n.a.")
        self.assertEqual(cells["(machine)"]["lane sources"], "pass")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads any directory")
    def test_an_unreadable_checkout_is_unreachable(self) -> None:
        cells = self.cells(_Runner())
        self.assertEqual(cells["o/locked"]["sync_rules"], "unreachable")
        self.assertEqual(cells["o/locked"]["effects"], "unreachable")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads any directory")
    def test_an_unreadable_claude_dir_is_unreachable_not_a_crash(self) -> None:
        # harmonic-forge#1925 P2-1: a readable checkout whose .claude/ is mode 000.
        claude = self.projects[1].checkout / ".claude"
        os.chmod(claude, 0)
        self.addCleanup(os.chmod, claude, 0o755)
        rows, findings = cc.build_table(self.projects, self.root, _Runner())
        cells = dict(rows)
        self.assertEqual(cells["o/good"]["effects"], "unreachable")
        self.assertEqual(cells["o/plain"]["effects"], "n.a.")
        self.assertTrue(any(f.startswith("o/good: effects unreachable") for f in findings))

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads any directory")
    def test_a_checkout_under_an_untraversable_dir_is_unreachable(self) -> None:
        # harmonic-forge#1925 post-verdict PV-1: is_dir() itself raises.
        fence = self.root.parent / "fence"
        (fence / "inner" / ".claude").mkdir(parents=True)
        os.chmod(fence, 0)
        self.addCleanup(os.chmod, fence, 0o755)
        projects = self.projects + [_Project("inner", "o/inner", fence / "inner")]
        rows, findings = cc.build_table(projects, self.root, _Runner())
        self.assertEqual(dict(rows)["o/inner"]["sync_rules"], "unreachable")
        self.assertTrue(any(f.startswith("o/inner: unreachable") for f in findings))

    def test_an_effects_symlink_loop_is_unreachable_not_na(self) -> None:
        # harmonic-forge#1925 post-verdict PV-2: Path.is_file() reads ELOOP as absent.
        effects = self.projects[5].checkout / ".claude" / "effects.toml"
        os.symlink(effects, effects)
        cells = self.cells(_Runner())
        self.assertEqual(cells["o/plain"]["effects"], "unreachable")

    def test_a_bad_cell_fails_the_table(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            code = cc.table(self.projects, self.root, _Runner(failing={"drift"}))
        self.assertEqual(code, 1)
        self.assertIn("FINDING o/drift: sync_rules fail (exit 1)", out.getvalue())
        self.assertIn("FINDING o/gone: unreachable (missing:", out.getvalue())

    def test_an_all_green_table_exits_zero(self) -> None:
        self.projects = [p for p in self.projects if p.name in ("forge", "good", "plain")]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cc.table(self.projects, self.root, _Runner()), 0)

    def test_an_off_root_run_refuses_before_any_check(self) -> None:
        runner = _Runner()
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = cc.table(self.projects, self.root.parent / "good", runner)
        self.assertEqual(code, 2)
        self.assertEqual(runner.calls, [])
        self.assertIn("sync_rules.py --verify checks each consumer link against its own root",
                      err.getvalue())

    def test_table_never_calls_gh(self) -> None:
        """AC3: the check reads checkouts only."""
        runner = _Runner()
        self.cells(runner)
        self.assertTrue(runner.calls)
        for argv in runner.calls:
            self.assertNotIn("gh", [os.path.basename(a) for a in argv])
            self.assertEqual(argv[0], sys.executable)

    def test_the_verify_call_targets_each_checkout(self) -> None:
        runner = _Runner()
        self.cells(runner)
        verified = [argv[-1] for argv in runner.calls if "--verify" in argv]
        self.assertIn(str(self.projects[1].path), verified)
        self.assertNotIn(str(self.projects[3].path), verified)

    def test_lane_sources_is_pinned_to_the_release_root(self) -> None:
        """Preclose P1-3: without --expected-root the check infers its root from
        the launcher it is checking, so a stale worktree reads as pass."""
        runner = _Runner()
        self.cells(runner)
        [argv] = [a for a in runner.calls if a[1].endswith("check_installed_lane_sources.py")]
        self.assertEqual(argv[2:], ["--expected-root", str(self.root / "tools" / "lane")])


LOG = """# Transaction log

## Consumer effect-registry provenance (harmonic-forge#1293) (#1300)
- 3 files changed
## Bounded scan reads closed issues (harmonic-forge#1939) (#1946)
- 9 files changed
## Release v0.3.0: notes (#1937)
- 4 files changed
"""

TEXTS = {
    1293: ["The consumer half is separate.",
           "Paired with hrse#3049 (HRSE2 side).\nSee vitalharmony/hrse#3049 again.\n"],
    1939: ["No consumer here; harmonic-forge#1938 and P10 are not consumer issues.", ""],
}


class NotesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.patterns = cc.consumer_patterns([
            _Project("hrse", "vitalharmony/hrse", None),
            _Project("forge", "vitalharmony/harmonic-forge", None),
            _Project("lp", "LeasePAL-ML/LeasePAL-App-Prototype", None),
        ])

    def section(self, fetch=lambda n: TEXTS[n]) -> str:
        numbers, unlinked = cc.logged_issues(LOG)
        return cc.notes_section(numbers, unlinked, fetch, self.patterns)

    def test_a_paired_consumer_issue_is_listed(self) -> None:
        """Issue test case 3: the pairing comes from the issue's comments."""
        self.assertIn("- harmonic-forge#1293 → hrse#3049", self.section())

    def test_an_issue_with_no_consumer_reference_is_not_listed(self) -> None:
        self.assertNotIn("harmonic-forge#1939 →", self.section())

    def test_a_heading_with_no_issue_is_kept_as_unlinked(self) -> None:
        self.assertIn("- Release v0.3.0: notes (#1937)", self.section())

    def test_no_reference_at_all_says_so(self) -> None:
        text = self.section(fetch=lambda n: ["nothing"])
        self.assertIn(cc.READ_SCOPE, text)
        self.assertIn("None of those issues references a consumer issue", text)

    def test_the_read_scope_is_stated_when_some_issue_matched(self) -> None:
        # harmonic-forge#1925 P2-3: one match must not drop the unread-forms caveat.
        refs = {1: ["paired with hrse#3049"], 2: ["consumer half is H3055"]}
        text = cc.notes_section([1, 2], [], lambda n: refs[n], self.patterns)
        self.assertIn("harmonic-forge#1 → hrse#3049", text)
        self.assertIn(cc.READ_SCOPE, text)
        self.assertIn("`H3049`", text)
        self.assertIn("milestone issues the log does not name", text)
        # post-verdict PV-3: other forms are checked on every closed issue, not the gap list.
        self.assertIn("check every closed issue by number", text)

    def test_forge_itself_is_not_a_consumer(self) -> None:
        self.assertEqual([short for short, _ in self.patterns],
                         ["hrse", "LeasePAL-App-Prototype"])

    def test_a_longer_repo_name_is_not_read_as_a_shorter_one(self) -> None:
        self.assertEqual(cc.consumer_refs(["see my-hrse#7 and x/hrse#8"], self.patterns), [])


class GhFetchTests(unittest.TestCase):
    def fetch(self, outputs: list[tuple[int, str]]) -> tuple[list[str], list[list[str]]]:
        calls: list[list[str]] = []
        results = iter(outputs)

        def run(argv, **_kw):
            calls.append(argv)
            code, out = next(results)
            return mock.Mock(returncode=code, stdout=out, stderr="boom")
        with mock.patch.object(cc.subprocess, "run", run):
            return cc.gh_fetch(1293), calls

    def test_comments_are_read_as_raw_text(self) -> None:
        """Preclose P1-1: a JSON-encoded body escapes a newline to `\\n`, and
        the lookbehind then rejects a reference that starts a line."""
        texts, calls = self.fetch([(0, "body\n"), (0, "Paired:\nhrse#3049\nx\thrse#3051\n")])
        self.assertEqual(calls[1][-2:], ["--jq", ".[].body"])
        patterns = cc.consumer_patterns([_Project("hrse", "vitalharmony/hrse", None)])
        self.assertEqual(cc.consumer_refs(texts, patterns), ["hrse#3049", "hrse#3051"])

    def test_a_failed_read_exits_2(self) -> None:
        """Preclose P1-4: the docstring's exit code for a failed read."""
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as stop:
            self.fetch([(1, "")])
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("reading harmonic-forge#1293 failed: boom", err.getvalue())


if __name__ == "__main__":
    unittest.main()
