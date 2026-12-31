"""The release review's measurements (harmonic-forge#1788)."""
from __future__ import annotations

import datetime
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from review_fixtures import FORGE, HRSE, NOW, Fixture, git
import measure


def by_id(rows: list[dict]) -> dict[str, dict]:
    return {row["id"]: row["measurements"] for row in rows}


class MeasureTests(Fixture):
    def test_issues_carry_age_milestone_and_labels(self):
        rows = by_id(measure.issues(FORGE, self.snapshot(FORGE, "open-issues"), NOW))
        self.assertEqual(rows, {f"issue:{FORGE}#7": {
            "days_since_update": 10, "milestone": "0.5", "labels": ["tooling"]}})

    def test_an_issue_that_moved_to_the_next_page_is_one_row(self):
        page = json.loads(self.snapshot(FORGE, "open-issues").read_text())["pages"][0]
        self.write_snapshot(FORGE, pages=[page, page])
        self.assertEqual(len(measure.issues(FORGE, self.snapshot(FORGE, "open-issues"), NOW)), 1)

    def test_areas_count_text_lines_two_levels_under_tools(self):
        self.write(self.forge, "tools/rules/deep/more.txt", "a\nb\n")
        (self.forge / "tools/rules/blob.bin").write_bytes(b"\0\n\n")
        self.write(self.forge, "docs/a/b.md", "x\n")
        self.write(self.forge, "untracked/no.md", "x\n")
        (self.forge / "docs/link.md").symlink_to("a/b.md")
        git(self.forge, "add", "tools", "docs")
        git(self.forge, "commit", "-q", "-m", "areas")
        self.write(self.forge, "docs/a/b.md", "x\nnot committed\n")
        (self.forge / "log.txt").unlink()
        rows = by_id(measure.areas(FORGE, self.forge, "HEAD"))
        self.assertEqual(rows[f"area:{FORGE}:."]["files"], 2)  # log.txt and mise.toml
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
        self.write(self.top / "store", "events/a/b/hook/2026-11.jsonl", "{torn\n")
        self.assertIn("2026-11.jsonl", by_id(measure.rules(FORGE, self.forge))["rule:R-0001"]["fires"]["unavailable"])
        for spoil in ("{", "[]", None):
            path = self.write(self.home, ".claude/settings.json", spoil or "")
            if spoil is None:
                path.unlink()
            with self.subTest(spoil):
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
        self.assertIn("unavailable", rows["state:torn.json"]["expired"])
        self.assertEqual(rows[f"state:{closed}"]["unread"], 0)  # torn too, and never opened
        self.assertIn("unavailable", rows[f"state:{closed}"]["expired"])

    def test_every_removed_input_is_unavailable_with_a_reason_and_never_a_zero(self):
        for text in ("[tasks]\n", "[tools]\n"):
            self.write(self.forge, "mise.toml", text)
            self.assertIn("no [tools] pins", measure.pins(FORGE, self.forge)[0]["measurements"]["unavailable"])
        for name in ("tools/rules/registry.toml", "mise.toml", "tools/lane/cli_update.toml"):
            (self.forge / name).unlink()
        self.snapshot(FORGE, "open-issues").unlink()
        self.state.rmdir()
        found = [measure.rules(FORGE, self.forge), measure.pins(FORGE, self.forge), measure.clis(self.forge),
                 measure.issues(FORGE, self.snapshot(FORGE, "open-issues"), NOW), measure.state(NOW),
                 measure.areas(FORGE, self.top / "home", "HEAD")]
        self.assertEqual([rows[0]["id"] for rows in found], [
            f"rule:{FORGE}", f"dependency:{FORGE}", "dependency:host", f"issue:{FORGE}", "state:host", f"area:{FORGE}"])
        for rows in found:
            self.assertEqual((len(rows), list(rows[0]["measurements"])), (1, ["unavailable"]))
            self.assertTrue(rows[0]["measurements"]["unavailable"])


class ReviewTests(Fixture):
    START, END = (datetime.datetime(2026, 12, day, 12, tzinfo=datetime.UTC) for day in (10, 20))

    def event(self, issue: int, mode: str | None = None, ts: str = "2026-12-15T12:00:00Z",
              repo: str = FORGE, outcome: str = "recorded") -> dict:
        """A completed review, or a FORCE when it has a `mode`."""
        return {"event_type": measure.FORCED if mode else measure.REVIEWED, "repo": repo, "issue": issue,
                "ts": ts, "attrs": {"mode": mode, "outcome": outcome} if mode else {"pass": 1}}

    def reviews(self, *events: dict | str, start: datetime.datetime = START, month: str = "2026-12") -> dict:
        lines = [one if isinstance(one, str) else json.dumps(one) for one in events]
        self.write(self.top / "store", f"events/a/b/advisory/{month}.jsonl", "\n".join(lines) + "\n")
        (found,) = measure.reviews(FORGE, start, self.END)
        self.assertEqual((found["id"], found["kind"]), (f"review:{FORGE}", "review"))
        return found["measurements"]

    def test_only_a_recorded_plain_force_counts_and_each_issue_counts_once(self):
        found = self.reviews(
            *(self.event(n) for n in (1, 1, 2, 3, 4, 5, 6)), self.event(1, "force"), self.event(1, "force"),
            self.event(2, "force"), self.event(3, "reforge"), self.event(4, "cluster-verdict"),
            self.event(5, "rebase"), self.event(6, "force", outcome="reserved-not-recorded"),
            self.event(7, "force"), {"event_type": "preclose.stoprule.shadow"} | {"repo": FORGE})
        self.assertEqual(found, {"reviewed": 6, "plain_forced": 2, "plain_force_percent": 33})

    def test_the_window_leaves_out_its_start_and_takes_in_its_end(self):
        outside = ("2026-12-10T12:00:00Z", "2026-12-20T12:00:01Z")
        found = self.reviews(self.event(1, ts="2026-12-20T12:00:00Z"), self.event(1, "force", ts=outside[0]),
                             *(self.event(n, ts=ts) for n, ts in enumerate(outside, 2)))
        self.assertEqual(found, {"reviewed": 1, "plain_forced": 0, "plain_force_percent": 0})

    def test_another_repos_events_do_not_count(self):
        found = self.reviews(self.event(1), self.event(2, repo=FORGE.upper()), self.event(3, repo=HRSE),
                             self.event(1, "force", repo=HRSE))
        self.assertEqual((found["reviewed"], found["plain_forced"]), (2, 0))

    def test_what_cannot_be_read_is_unavailable_and_never_a_zero(self):
        early = datetime.datetime(2026, 10, 23, tzinfo=datetime.UTC)
        (none,) = measure.reviews(FORGE, self.START, self.END)
        for reason, found in (("no advisory events", none["measurements"]),
                              ("JSONDecodeError", self.reviews(self.event(1), "{torn")),
                              ("TypeError", self.reviews(self.event(1, ts="not a time"))),
                              ("no review completed", self.reviews(self.event(1, "force"))),
                              ("begin on 2026-10-24", self.reviews(self.event(1), start=early))):
            with self.subTest(reason):
                self.assertEqual(list(found), ["unavailable"])
                self.assertIn(reason, found["unavailable"])

    def test_a_torn_line_in_a_month_outside_the_window_is_not_read(self):
        self.write(self.top / "store", "events/a/b/advisory/2026-11.jsonl", "{torn\n")
        self.assertEqual(self.reviews(self.event(1))["reviewed"], 1)


class ScriptTests(Fixture):
    def scripts(self) -> dict[str, dict]:
        return by_id(measure.scripts(FORGE, self.forge, self.top))

    def test_a_clean_memory_lint_counts_zero(self):
        for printed, count in (("no gating findings.", 0), ("14 gating finding(s).", 14)):
            self.write(self.forge, "tools/memory/memory_lint.py", f"print('{printed}')\n")
            self.assertEqual(self.scripts()["script:memory_lint"], {"exit": 0, "count": count})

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

    def test_each_scripts_own_output_and_exit_codes_are_read(self):
        """The lines are the ones each script prints today."""
        printed = {
            "detector_report": [(0, "detector-report: wrote x", {"exit": 0}), (2, "no duckdb", None)],
            "llm_usage_report": [(0, "| model |", {"exit": 0}), (1, "x", None)],
            "failure_store": [(0, "failure-store: built x: 12 failures (memory 12)", {"exit": 0, "count": 12}),
                              (3, "failure-store: error", None)],
            "memory_lint": [(0, "14 gating finding(s).", {"exit": 0, "count": 14}), (2, "ERROR", None)],
            "context_budget": [(0, '{"total_bytes": 99, "files": []}', {"exit": 0, "count": 99}), (1, "x", None)],
            "effects": [(0, "effects: valid", {"exit": 0}), (1, "effects: x", {"exit": 1}), (2, "x", None)],
            "check_rule_drift": [(0, "rule registry: clean. 9 rule(s)", {"exit": 0, "count": 0}),
                                 (1, "rule-registry drift: 2 failure(s)", {"exit": 1, "count": 2}), (2, "x", None)],
            "check_cross_registry": [(0, "cross-registry: clean. 4 + 5 ids", {"exit": 0, "count": 0}),
                                     (1, "cross-registry: 3 finding(s)", {"exit": 1, "count": 3}),
                                     (0, "cross-registry check SKIPPED", None), (2, "x", None)],
            "sync_rules": [(0, "[OK]", {"exit": 0}), (1, "[BROKEN]", {"exit": 1}), (2, "x", None)],
            "orphan_report": [(0, "no orphans", {"exit": 0}), (0, "declares no task; skipped", None), (1, "x", None)],
            "replay_harness": [(0, "  UNCOVERED: 6", {"exit": 0, "count": 6}),
                               (4, "  UNCOVERED: 7", {"exit": 4, "count": 7}), (2, "refused", None)]}
        self.assertEqual(printed.keys(), measure.SCRIPTS.keys())
        for name, cases in printed.items():
            for code, line, expected in cases:
                with self.subTest(name, line=line):
                    self.write(self.forge, measure.SCRIPTS[name][0][0], f"print({line!r})\nraise SystemExit({code})\n")
                    found = measure._script(name, self.forge, self.top)
                    self.assertEqual(found if expected else list(found), expected or ["unavailable"])

    def test_a_script_that_hangs_is_unavailable(self):
        self.write(self.forge, "tools/rules/check_rule_drift.py", "import time\ntime.sleep(60)\n")
        with mock.patch.object(measure, "TIMEOUT_SECONDS", 0.5):
            self.assertIn("no answer", self.scripts()["script:check_rule_drift"]["unavailable"])

    def test_every_listed_script_exists_in_this_checkout(self):
        for name, (arguments, *_) in measure.SCRIPTS.items():
            self.assertTrue((measure.FORGE / arguments[0]).is_file(), name)


if __name__ == "__main__":
    unittest.main()
