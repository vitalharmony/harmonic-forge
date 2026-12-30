"""The release review's measurements (harmonic-forge#1788)."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from review_fixtures import FORGE, NOW, Fixture, git  # noqa: E402
import measure  # noqa: E402


def by_id(rows: list[dict]) -> dict[str, dict]:
    return {row["id"]: row["measurements"] for row in rows}


class MeasureTests(Fixture):
    def test_issues_carry_age_milestone_and_labels(self):
        rows = by_id(measure.issues(FORGE, self.snapshot(FORGE, "open-issues"), NOW))
        self.assertEqual(rows, {f"issue:{FORGE}#7": {
            "days_since_update": 10, "milestone": "0.5", "labels": ["tooling"]}})

    def test_areas_count_text_lines_two_levels_under_tools(self):
        self.write(self.forge, "tools/rules/deep/more.txt", "a\nb\n")
        (self.forge / "tools/rules/blob.bin").write_bytes(b"\0\n\n")
        self.write(self.forge, "docs/a/b.md", "x\n")
        self.write(self.forge, "untracked/no.md", "x\n")
        git(self.forge, "add", "tools", "docs")
        rows = by_id(measure.areas(FORGE, self.forge))
        self.assertEqual(rows[f"area:{FORGE}:docs"], {"files": 1, "lines": 1})
        lines = sum(len((self.forge / "tools/rules" / n).read_text().splitlines())
                    for n in ("registry.toml", "check_rule_drift.py", "deep/more.txt"))
        self.assertEqual(rows[f"area:{FORGE}:tools/rules"], {"files": 3, "lines": lines})
        self.assertNotIn(f"area:{FORGE}:untracked", rows)

    def test_rules_join_their_hooks_to_the_settings_files_and_the_store(self):
        rows = by_id(measure.rules(FORGE, self.forge))
        self.assertEqual(rows["rule:R-0001"]["hooks"], ["guard.py", "loose.py"])
        self.assertEqual(rows["rule:R-0001"]["not_in_settings"], ["loose.py"])
        self.assertEqual(rows["rule:R-0001"]["wired_in"], ["forge"])
        self.assertEqual(rows["rule:R-0002"]["wired_in"], ["a/b.json", "project settings"])
        self.assertIn("unavailable", rows["rule:R-0001"]["fires"])
        self.assertIn("unavailable", rows["rule:R-0003"])
        events = [{"actor": "hook:guard"}, {"actor": "hook:guard"}, {"actor": "hook:other"}]
        self.write(self.top / "store", "events/a/b/hook/2026-12.jsonl", "\n".join(map(json.dumps, events)))
        self.assertEqual(by_id(measure.rules(FORGE, self.forge))["rule:R-0001"]["fires"], 2)
        (self.home / ".claude/settings.json").unlink()
        self.assertIn("unavailable", by_id(measure.rules(FORGE, self.forge))["rule:R-0001"]["not_in_settings"])

    def test_state_counts_expired_records_and_leaves_one_folders_contents_unread(self):
        closed = measure.CONTENTS_NOT_READ
        self.write(self.state, "scan/s/a.json", '{"expires_at": "2026-12-29T11:00:00Z"}')
        self.write(self.state, "scan/s/b.json", '{"expires": 4102444800}')
        self.write(self.state, "batch.json", '{"F1": {"expires_at": "2026-12-01T00:00:00+00:00"}, "F2": {"expires": 5}}')
        self.write(self.state, "torn.json", "{")
        self.write(self.state, f"{closed}/x.json", "{")
        rows = by_id(measure.state(NOW))
        self.assertEqual((rows["state:scan"]["files"], rows["state:scan"]["expired"]), (2, 1))
        self.assertEqual(rows["state:batch.json"]["expired"], 2)
        self.assertEqual(rows["state:torn.json"]["unread"], 1)
        self.assertEqual(rows[f"state:{closed}"]["unread"], 0)  # torn too, and never opened
        self.assertIn("unavailable", rows[f"state:{closed}"]["expired"])

    def test_every_removed_input_is_unavailable_with_a_reason_and_never_a_zero(self):
        for name in ("tools/rules/registry.toml", "mise.toml", "tools/lane/cli_update.toml"):
            (self.forge / name).unlink()
        self.snapshot(FORGE, "open-issues").unlink()
        self.state.rmdir()
        found = [measure.rules(FORGE, self.forge), measure.pins(FORGE, self.forge), measure.clis(self.forge),
                 measure.issues(FORGE, self.snapshot(FORGE, "open-issues"), NOW), measure.state(NOW),
                 measure.areas(FORGE, self.top / "home")]
        self.assertEqual([rows[0]["id"] for rows in found], [
            f"rule:{FORGE}", f"dependency:{FORGE}", "dependency:host", f"issue:{FORGE}", "state:host", f"area:{FORGE}"])
        for rows in found:
            self.assertEqual((len(rows), list(rows[0]["measurements"])), (1, ["unavailable"]))
            self.assertTrue(rows[0]["measurements"]["unavailable"])


class ScriptTests(Fixture):
    def scripts(self) -> dict[str, dict]:
        return by_id(measure.scripts(FORGE, self.forge, self.top))

    def test_a_drift_scripts_exit_1_is_a_result(self):
        self.assertEqual(self.scripts()["script:check_rule_drift"], {"exit": 1, "count": 2})

    def test_a_crash_a_missing_script_and_a_run_with_no_measure_are_unavailable(self):
        self.write(self.forge, "tools/rules/check_rule_drift.py", "raise SystemError('boom')\n")
        self.write(self.forge, "tools/gh/orphan_report.py", "print('declares no such task; skipped')\n")
        self.write(self.forge, "tools/memory/memory_lint.py", "print('nothing to say')\n")
        self.write(self.forge, "tools/registry/effects.py", "import sys\nsys.exit(2)\n")
        rows = self.scripts()
        for name, reason in (("check_rule_drift", "boom"), ("orphan_report", "did not measure"),
                             ("memory_lint", "no count"), ("effects", "exit 2"),
                             ("sync_rules", "missing"), ("repo_hygiene", "network")):
            with self.subTest(name):
                self.assertEqual(list(rows[f"script:{name}"]), ["unavailable"])
                self.assertIn(reason, rows[f"script:{name}"]["unavailable"])

    def test_a_script_that_hangs_is_unavailable(self):
        self.write(self.forge, "tools/rules/check_rule_drift.py", "import time\ntime.sleep(60)\n")
        with mock.patch.object(measure, "TIMEOUT_SECONDS", 0.5):
            self.assertIn("no answer", self.scripts()["script:check_rule_drift"]["unavailable"])

    def test_every_listed_script_exists_in_this_checkout(self):
        for name, (arguments, *_) in measure.SCRIPTS.items():
            self.assertTrue((measure.FORGE / arguments[0]).is_file(), name)


if __name__ == "__main__":
    unittest.main()
