"""The release review's command and range (harmonic-forge#1788)."""
from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from review_fixtures import DRIFT, FORGE, HRSE, NOW, Fixture, git
import cuts
import review

sys.path.insert(0, str(review.measure.FORGE / "tools" / "transaction-log"))
import transaction_log

VERSIONS = ("claude --version", "codex --version")


def lines_of(count: int) -> str:
    """Python lines that all differ, so none is a copy."""
    return "".join(f"x_{number} = 1\n" for number in range(count))


class Case(Fixture):
    now = NOW

    def resolve(self, to: str | None, start: str | None = None) -> review.Range:
        return review.resolve(self.forge, FORGE, to, start, review.ledger.load_past(self.root, "none"), self.root)

    def run_review(self, *args: str, repos: tuple[Path, ...] = ()) -> tuple[int, str]:
        argv = ["--root", str(self.root), *args]
        for path in repos or (self.forge,):
            argv += ["--repo", str(path)]
        self.now += datetime.timedelta(seconds=1)
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown), contextlib.redirect_stderr(shown):
            code = review.main(argv, self.now)
        return code, shown.getvalue()

    def read(self, folder: str, name: str = "ledger.json") -> dict:
        return json.loads((self.root / folder / name).read_text(encoding="utf-8"))


class RangeTests(Case):
    def test_a_run_on_the_tagged_commit_reviews_that_release(self):
        found = self.resolve("v0.4.0")
        self.assertEqual((found.start, found.kind), (git(self.forge, "rev-parse", "v0.3.0"), "tag"))
        self.assertEqual(found.commits, 1)
        # The transaction log's own boundary is empty there, which is why this resolver exists.
        boundary, _ = transaction_log.resolve_boundary(self.forge, "version-minor:.")
        self.assertEqual(git(self.forge, "rev-list", "--count", *boundary), "0")

    def test_tags_are_ordered_as_numbers_and_only_exact_ancestors_count(self):
        self.commit(self.forge, "v0.9.0")
        self.commit(self.forge, "v0.10.0")
        self.commit(self.forge, "v0.11.0-rc.0")
        self.commit(self.forge, "v0.12.0")
        self.assertEqual(review.lower_tag(self.forge, "v0.12.0"), "v0.10.0")
        self.assertEqual(review.lower_tag(self.forge, "v0.10.0"), "v0.9.0")
        self.commit(self.forge, "v1.0.0")
        self.commit(self.forge, "v1.1.0")
        self.assertEqual(review.lower_tag(self.forge, "v1.1.0"), "v1.0.0")
        git(self.forge, "checkout", "-q", "-b", "side", "v0.3.0")
        self.commit(self.forge, "v0.13.0")
        self.assertEqual(review.lower_tag(self.forge, "v0.13.0"), "v0.3.0")

    def test_with_no_tag_and_no_ledger_it_refuses_and_names_both_options(self):
        self.fresh_telemetry()
        self.guard_programs(*VERSIONS)
        self.root.rmdir()
        code, shown = self.run_review("--to", "v0.3.0")
        self.assertEqual(code, 2)
        self.assertIn("--from <tag-or-sha>", shown)
        self.assertIn("put a ledger", shown)
        self.assertFalse(self.root.exists())

    def test_an_earlier_ledgers_sha_starts_the_first_release(self):
        first = git(self.forge, "rev-parse", "v0.3.0")
        self.write(self.forge, "x.txt", "x")
        last = self.commit(self.forge)
        for tag in ("v0.3.0", "v0.4.0"):
            git(self.forge, "tag", "-d", tag)
        git(self.forge, "tag", "v0.5.0")
        self.by_hand("forge-one", first[:12])  # shortened, as a person writes it
        found = self.resolve("v0.5.0")
        self.assertEqual((found.start, found.end, found.kind), (first, last, "ledger-sha"))

    def test_the_newest_ledger_wins_and_a_run_beats_a_by_hand_one_of_its_day(self):
        old, new = (git(self.forge, "rev-parse", tag) for tag in ("v0.3.0", "v0.4.0"))
        self.by_hand("forge-v0.10.0", new, review_date="2026-12-01T08:00:00+00:00")
        self.by_hand("forge-v0.9.0", old)
        self.by_hand("forge-v0.11.0", "f" * 40)  # not a commit here
        hit = review._earlier(self.forge, FORGE, new, review.ledger.load_past(self.root, "none"))
        self.assertEqual(hit[0].folder, "forge-v0.10.0")
        self.by_hand("forge-v0.9.0", old, review_date="2026-12-02")
        hit = review._earlier(self.forge, FORGE, new, review.ledger.load_past(self.root, "none"))
        self.assertEqual(hit[0].folder, "forge-v0.9.0")
        git(self.forge, "checkout", "-q", "-b", "side", "v0.3.0")
        self.by_hand("forge-v0.12.0", self.commit(self.forge), review_date="2026-12-03")  # on another branch
        hit = review._earlier(self.forge, FORGE, new, review.ledger.load_past(self.root, "none"))
        self.assertEqual(hit[0].folder, "forge-v0.9.0")

    def test_the_operators_start_wins_and_an_empty_range_is_refused(self):
        self.assertEqual(self.resolve("v0.4.0", "v0.3.0").kind, "operator")
        with self.assertRaisesRegex(review.Refused, "holds no commits"):
            self.resolve("v0.4.0", "v0.4.0")


class CommandTests(Case):
    def setUp(self) -> None:
        super().setUp()
        os.environ["XDG_STATE_HOME"] = str(self.top / "state-home")  # Fixture's patch puts the environment back
        self.fresh_telemetry()
        self.write(self.forge, "tools/lane/cross_family_call.sh", "").chmod(0o755)
        patch = mock.patch.object(review.measure, "FORGE", self.forge)  # whose CLI list is read
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_full_run_starts_no_agent_and_repeats_no_row_id(self):
        started = self.guard_programs(*VERSIONS)
        code, shown = self.run_review("--to", "v0.4.0")
        self.assertEqual(code, 0, shown)
        self.assertEqual([name for name in started if name in ("claude", "codex", "gh")], ["claude", "codex"])
        written = self.read("forge-v0.4.0")
        ids = [row["id"] for row in written["rows"]]
        self.assertTrue(all(ids))
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual({row["kind"] for row in written["rows"]}, set(review.ledger.KINDS))
        self.assertEqual(written["repos"][0]["boundary_kind"], "tag")
        self.assertIsNone(written["repos"][0]["previous"])
        self.assertTrue(self.read("forge-v0.4.0", "diff.json")[FORGE]["baseline"])
        self.assertEqual([p.name for p in self.root.iterdir()], ["forge-v0.4.0"])

    def test_the_next_release_is_compared_with_this_one(self):
        self.guard_programs(*VERSIONS)
        self.assertEqual(self.run_review("--to", "v0.4.0")[0], 0)
        self.by_hand("forge-hand", git(self.forge, "rev-parse", "HEAD"), review_date="2027-01-01")  # newer, no rows
        self.write(self.forge, "docs/new.md", "one\n")
        self.commit(self.forge, "v0.5.0")
        self.assertEqual(self.run_review("--to", "v0.5.0")[0], 0)
        self.assertEqual(self.read("forge-v0.5.0")["repos"][0]["previous"], "forge-v0.4.0")
        self.assertEqual(self.read("forge-v0.5.0", "diff.json")[FORGE]["new"], [f"area:{FORGE}:docs"])

    def test_a_missing_registry_removes_no_rule_and_its_decisions_come_back(self):
        self.guard_programs(*VERSIONS)
        self.assertEqual(self.run_review("--to", "v0.4.0")[0], 0)
        path = self.root / "forge-v0.4.0" / "ledger.json"
        first, made = self.read("forge-v0.4.0"), {"verdict": "cut", "status": "open", "date": "2026-12-29"}
        next(row for row in first["rows"] if row["id"] == "rule:R-0001")["last_decision"] = made
        path.write_text(json.dumps(first), encoding="utf-8")
        registry = self.forge / "tools/rules/registry.toml"
        text = registry.read_text()
        registry.unlink()
        self.commit(self.forge, "v0.5.0")
        self.assertEqual(self.run_review("--to", "v0.5.0")[0], 0)
        compared = self.read("forge-v0.5.0", "diff.json")[FORGE]
        self.assertEqual((compared["removed"], compared["open"]), ([], ["rule:R-0001"]))
        registry.write_text(text)
        self.commit(self.forge, "v0.6.0")
        self.assertEqual(self.run_review("--to", "v0.6.0")[0], 0)
        rows = {row["id"]: row for row in self.read("forge-v0.6.0")["rows"]}
        self.assertEqual(rows["rule:R-0001"]["last_decision"], made)

    def test_each_repo_is_compared_with_its_own_earlier_ledger(self):
        other = self.checkout("hrse", HRSE)
        self.commit(other, "v3.0.0")
        self.commit(other, "v3.1.0")
        self.guard_programs(*VERSIONS)
        self.assertEqual(self.run_review("--to", "v0.4.0")[0], 0)
        self.assertEqual(self.run_review("--to", "v3.1.0", repos=(other,))[0], 0)
        self.commit(other, "v3.2.0")
        code, shown = self.run_review("--to", "v3.2.0", repos=(other, self.forge))
        self.assertEqual(code, 0, shown)
        previous = {entry["repo"]: entry["previous"] for entry in self.read("hrse-v3.2.0")["repos"]}
        self.assertEqual(previous, {HRSE: "hrse-v3.1.0", FORGE: "forge-v0.4.0"})
        compared = self.read("hrse-v3.2.0", "diff.json")
        self.assertEqual([compared[HRSE]["new"], compared[FORGE]["removed"]], [[], []])

    def test_a_review_without_forge_keeps_the_machines_rows_and_their_decisions(self):
        other = self.checkout("hrse", HRSE)
        self.commit(other, "v3.0.0")
        self.commit(other, "v3.1.0")
        self.guard_programs(*VERSIONS)
        self.assertEqual(self.run_review("--to", "v0.4.0")[0], 0)
        path = self.root / "forge-v0.4.0" / "ledger.json"
        first, made = self.read("forge-v0.4.0"), {"verdict": "fix", "status": "open", "date": "2026-12-29"}
        next(row for row in first["rows"] if row["id"] == "dependency:claude")["last_decision"] = made
        path.write_text(json.dumps(first), encoding="utf-8")
        self.assertEqual(self.run_review("--to", "v3.1.0", repos=(other,))[0], 0)
        rows = {row["id"]: row for row in self.read("hrse-v3.1.0")["rows"]}
        self.assertEqual(rows["dependency:claude"]["measurements"]["version"], "2.1")
        compared = self.read("hrse-v3.1.0", "diff.json")[review.ledger.HOST]
        self.assertEqual((compared["removed"], compared["open"]), ([], ["dependency:claude"]))
        self.commit(self.forge, "v0.5.0")
        self.assertEqual(self.run_review("--to", "v0.5.0")[0], 0)
        rows = {row["id"]: row for row in self.read("forge-v0.5.0")["rows"]}
        self.assertEqual(rows["dependency:claude"]["last_decision"], made)

    def test_a_further_repo_no_ledger_covers_is_refused_and_told_the_one_way_out(self):
        other = self.checkout("hrse", HRSE)
        self.commit(other)
        self.guard_programs(*VERSIONS)
        code, shown = self.run_review("--to", "v0.4.0", repos=(self.forge, other))
        self.assertEqual(code, 2)
        self.assertIn(f"put a ledger that covers {HRSE}", shown)
        self.assertNotIn("--from", shown)

    def test_a_by_hand_ledger_bounds_a_range_but_is_no_baseline(self):
        self.guard_programs(*VERSIONS)
        self.by_hand("forge-v0.3.0", git(self.forge, "rev-parse", "v0.3.0"))
        self.assertEqual(self.run_review("--to", "v0.4.0")[0], 0)
        self.assertTrue(self.read("forge-v0.4.0", "diff.json")[FORGE]["baseline"])

    def test_a_root_inside_a_work_tree_is_refused(self):
        code, shown = self.run_review("--to", "v0.4.0", "--root", str(self.forge / "reports" / "x"))
        self.assertEqual(code, 2)
        self.assertIn("inside a git work tree", shown)
        done = subprocess.run([sys.executable, review.__file__, "--to", "v0.4.0", "--root", str(self.forge / "x")],
                              capture_output=True, text=True)
        self.assertEqual((done.returncode, "refused: " in done.stderr), (2, True), done.stderr)

    def test_a_killed_runs_leftovers_do_not_block_the_next(self):
        self.guard_programs(*VERSIONS)
        self.write(self.root, "forge-v0.4.0/detector-report/old.md", "old")
        work = self.top / "work"
        for name in ("detector-report/new.md", "diff.json", "ledger.json"):
            self.write(work, name, "{}")
        review.install(work, self.root / "forge-v0.4.0")
        self.assertEqual([p.name for p in (self.root / "forge-v0.4.0/detector-report").iterdir()], ["new.md"])

    def decide(self, folder: str, row_id: str) -> None:
        written = self.read(folder)
        next(row for row in written["rows"] if row["id"] == row_id)["last_decision"] = {
            "verdict": "cut", "status": "open", "date": "2026-12-29"}
        self.write(self.root, f"{folder}/ledger.json", json.dumps(written))

    def test_a_killed_runs_work_folder_is_not_an_earlier_review(self):
        self.guard_programs(*VERSIONS)
        self.write(self.root, ".forge-v0.4.0-x/ledger.json", "{")
        self.assertEqual(self.run_review("--to", "v0.4.0")[0], 0)

    def test_decisions_survive_two_reviews_on_one_day_and_a_release_reviewed_late(self):
        other = self.checkout("hrse", HRSE)
        self.commit(other, "v3.0.0")
        self.commit(other, "v3.1.0")
        self.commit(self.forge, "v0.5.0")
        self.guard_programs(*VERSIONS)
        self.assertEqual(self.run_review("--to", "v0.5.0")[0], 0)
        self.assertEqual(self.run_review("--to", "v3.1.0", repos=(other, self.forge))[0], 0)
        self.decide("hrse-v3.1.0", "rule:R-0001")
        self.decide("hrse-v3.1.0", "dependency:claude")
        self.assertEqual(self.run_review("--to", "v0.4.0")[0], 0)  # late
        self.commit(self.forge, "v0.6.0")
        self.assertEqual(self.run_review("--to", "v0.6.0")[0], 0)
        self.assertEqual(self.read("forge-v0.6.0")["repos"][0]["previous"], "forge-v0.4.0")
        compared = self.read("forge-v0.6.0", "diff.json")
        self.assertEqual((compared[FORGE]["open"], compared[review.ledger.HOST]["open"]),
                         (["rule:R-0001"], ["dependency:claude"]))

    def test_a_decision_survives_a_release_reviewed_late_on_its_own_tag(self):
        self.guard_programs(*VERSIONS)
        self.write(self.forge, "newdir/x.txt", "1\n")
        self.commit(self.forge, "v0.5.0")
        self.assertEqual(self.run_review("--to", "v0.5.0")[0], 0)
        area = f"area:{FORGE}:newdir"
        self.decide("forge-v0.5.0", area)
        git(self.forge, "checkout", "-q", "v0.4.0")
        self.write(self.forge, "tools/lane/cross_family_call.sh", "").chmod(0o755)
        self.assertEqual(self.run_review("--to", "v0.4.0")[0], 0)
        late = self.read("forge-v0.4.0", "diff.json")[FORGE]
        self.assertEqual((late["removed"], late["open"]), ([area], [area]))
        git(self.forge, "checkout", "-q", "-f", "main")
        self.commit(self.forge, "v0.6.0")
        self.assertEqual(self.run_review("--to", "v0.6.0")[0], 0)
        compared = self.read("forge-v0.6.0", "diff.json")[FORGE]
        self.assertEqual((compared["new"], compared["open"]), ([area], [area]))
        found = next(row for row in self.read("forge-v0.6.0")["rows"] if row["id"] == area)
        self.assertEqual((found["measurements"], found["last_decision"]["status"]), ({"files": 1, "lines": 1}, "open"))

    def test_a_folder_inside_a_checkout_names_the_whole_checkout(self):
        self.guard_programs(*VERSIONS)
        code, shown = self.run_review("--to", "v0.4.0", repos=(self.forge / "tools" / "rules",))
        self.assertEqual(code, 0, shown)
        areas = {row["id"] for row in self.read("forge-v0.4.0")["rows"] if row["kind"] == "area"}
        self.assertIn(f"area:{FORGE}:tools/lane", areas)

    def test_a_ledger_that_does_not_fit_the_schema_is_not_written(self):
        self.guard_programs(*VERSIONS)
        bad = [review.measure.row("planet", "x", FORGE, {})]
        with mock.patch.object(review.measure, "pins", lambda repo, path: bad):
            code, shown = self.run_review("--to", "v0.4.0")
        self.assertEqual((code, list(self.root.iterdir())), (2, []))
        self.assertIn("must be one of", shown)

    def test_a_commit_that_lands_during_the_run_is_not_the_one_named(self):
        self.guard_programs(*VERSIONS)
        before, scripts = git(self.forge, "rev-parse", "HEAD"), review.measure.scripts

        def moved(*args: object) -> list[dict]:
            self.write(self.forge, "newdir/x.txt", "1\n")
            self.commit(self.forge)
            return scripts(*args)

        with mock.patch.object(review.measure, "scripts", moved):
            self.assertEqual(self.run_review("--to", "v0.4.0")[0], 0)
        self.assertNotEqual(git(self.forge, "rev-parse", "HEAD"), before)
        self.assertEqual(self.read("forge-v0.4.0")["repos"][0]["measured_sha"], before)

    def test_a_root_that_cannot_be_written_is_refused_in_one_line(self):
        self.guard_programs(*VERSIONS)
        self.root.chmod(0o500)
        self.addCleanup(self.root.chmod, 0o700)
        code, shown = self.run_review("--to", "v0.4.0")
        self.assertEqual(code, 2)
        self.assertIn("refused: ", shown)

    def test_changing_only_the_thresholds_file_changes_what_crossed(self):
        self.guard_programs(*VERSIONS)
        self.write(self.forge, "tools/rules/check_rule_drift.py", "print('clean')\n")
        self.commit(self.forge, "v0.5.0")
        self.assertEqual(self.run_review("--to", "v0.5.0")[0], 0)
        self.write(self.forge, "tools/rules/check_rule_drift.py", DRIFT)
        self.commit(self.forge, "v0.6.0")
        high = self.write(self.top, "high.toml", "[release_review]\nscript.count = 2\n")
        for extra, crossed in ((("--thresholds", str(high)), []), ((), ["script:check_rule_drift"])):
            with self.subTest(extra):
                self.assertEqual(self.run_review("--to", "v0.6.0", *extra)[0], 0)
                found = self.read("forge-v0.6.0", "diff.json")[FORGE]["crossed"]
                self.assertEqual([one["id"] for one in found], crossed)
                for name in ("ledger.json", "diff.json"):
                    (self.root / "forge-v0.6.0" / name).unlink()

    def test_a_run_counts_the_reviews_between_its_two_tags(self):
        self.guard_programs(*VERSIONS)
        for tag, day in (("v0.5.0", "2026-12-10"), ("v0.6.0", "2026-12-20")):
            with mock.patch.dict("os.environ", {"GIT_COMMITTER_DATE": f"{day}T12:00:00-08:00"}):
                self.commit(self.forge, tag)
        events = [{"event_type": review.measure.REVIEWED, "repo": FORGE, "issue": issue, "ts": ts, "attrs": {}}
                  for issue, ts in ((1, "2026-12-10T19:00:00Z"), (2, "2026-12-10T21:00:00Z"),
                                    (3, "2026-12-20T19:00:00Z"), (4, "2026-12-20T21:00:00Z"))]
        self.write(self.top / "store", "events/a/b/advisory/2026-12.jsonl", "\n".join(map(json.dumps, events)))
        self.assertEqual(self.run_review("--to", "v0.6.0")[0], 0)
        rows = {row["id"]: row["measurements"] for row in self.read("forge-v0.6.0")["rows"]}
        self.assertEqual(rows[f"review:{FORGE}"]["reviewed"], 2)

    def drift(self, folder: str, repo: str = FORGE) -> tuple[int, list[tuple[str, int]]]:
        """`biggest_file`'s rises in a row, and what `rose` lists."""
        rows = {row["id"]: row["measurements"] for row in self.read(folder)["rows"]}
        rose = self.read(folder, "diff.json")[repo].get("rose", [])
        return rows[f"code:{repo}:biggest_file"]["rises_in_a_row"], [
            (one["id"].rpartition(":")[2], one["change"]) for one in rose]

    def test_a_rise_is_listed_until_a_release_without_one(self):
        self.guard_programs(*VERSIONS)
        self.assertEqual(self.run_review("--to", "v0.4.0")[0], 0)
        self.assertEqual(self.drift("forge-v0.4.0"), (0, []))
        self.assertNotIn("rose", self.read("forge-v0.4.0", "diff.json")[FORGE])
        seen = []
        for number, lines in ((5, 20), (6, 25), (7, 25)):
            self.write(self.forge, "tools/grows.py", lines_of(lines))
            self.commit(self.forge, f"v0.{number}.0")
            self.assertEqual(self.run_review("--to", f"v0.{number}.0")[0], 0)
            seen.append(self.drift(f"forge-v0.{number}.0"))
        self.assertEqual(seen, [(1, [("biggest_file", 17)]), (2, [("biggest_file", 5)]), (0, [])])

    def test_the_same_commit_reviewed_again_and_a_ledger_without_code_rows_show_no_rise(self):
        self.guard_programs(*VERSIONS)
        self.assertEqual(self.run_review("--to", "v0.4.0")[0], 0)
        first = self.read("forge-v0.4.0")
        first["rows"] = [row for row in first["rows"] if row["kind"] not in ("code", "work", "check")]
        self.write(self.root, "forge-v0.4.0/ledger.json", json.dumps(first))
        self.write(self.forge, "tools/grows.py", lines_of(20))
        self.commit(self.forge, "v0.5.0")
        self.assertEqual(self.run_review("--to", "v0.5.0")[0], 0)
        self.assertEqual(self.drift("forge-v0.5.0"), (0, []))
        self.write(self.forge, "tools/grows.py", lines_of(25))
        self.commit(self.forge, "v0.6.0")
        git(self.forge, "tag", "v0.7.0", "v0.6.0")
        self.assertEqual(self.run_review("--to", "v0.6.0")[0], 0)
        self.assertEqual(self.drift("forge-v0.6.0"), (1, [("biggest_file", 5)]))
        self.assertEqual(self.run_review("--to", "v0.7.0", "--from", "v0.5.0")[0], 0)
        self.assertEqual(self.drift("forge-v0.7.0"), (1, []))

    def test_only_a_higher_release_of_the_first_repo_makes_a_check_quieter(self):
        self.guard_programs(*VERSIONS)
        other = self.checkout("hrse", HRSE)
        self.commit(other, "v3.0.0")
        self.commit(other, "v3.1.0")
        self.write(self.forge, "mise.toml", '[tools]\npython = "3"\n[tasks.check]\nrun = "check_imports.py"\n')
        self.commit(self.forge, "v0.5.0")
        path = review.release_signals.thread_extract_job.watermark_path(FORGE)
        self.write(path.parent, path.name, "2099-01-01T00:00:00Z")
        name, seen = f"check:{FORGE}:imports", []

        def run(folder: str, *args: str, repos: tuple[Path, ...] = ()) -> None:
            code, shown = self.run_review(*args, repos=repos)
            self.assertEqual(code, 0, shown)
            rows = {row["id"]: row["measurements"] for row in self.read(folder)["rows"]}
            seen.append((rows[name]["caught"], rows[name]["quiet_releases"],
                         name in self.read(folder, "diff.json")[FORGE].get("quiet", [])))

        run("forge-v0.5.0", "--to", "v0.5.0")
        self.commit(self.forge, "v0.6.0")
        run("forge-v0.6.0", "--to", "v0.6.0")
        run("hrse-v3.1.0", "--to", "v3.1.0", repos=(other, self.forge))  # forge as a further repo
        run("forge-v0.4.0", "--to", "v0.4.0")  # late
        self.commit(self.forge, "v0.10.0")
        run("forge-v0.10.0", "--to", "v0.10.0")
        self.assertEqual(seen, [(0, 1, False), (0, 2, False), (0, 2, False), (0, 2, False), (0, 3, True)])

    def test_a_further_repo_names_no_release_even_with_no_machine_ledger(self):
        for tag, new in ((None, False), ("v0.4.0", True)):
            one = review.Range(FORGE, self.forge, tag, "a", "b", "tag", 1)
            self.assertIs(review._new_release(one, [review.ledger.Past("by-hand", [{"repo": FORGE}], None)]), new)

    def test_declined_and_lapsed_targets_come_back_as_open_from_one_file(self) -> None:
        self.guard_programs(*VERSIONS)
        self.assertEqual(self.run_review("--to", "v0.4.0")[0], 0)
        first = self.root / "forge-v0.4.0"
        for repo, target, status, *verdicts in (
                (FORGE, "rule:R-0001", "declined", "fix"), (FORGE, "memory:note.md", "lapsed", "fix"),
                ("host", "state:belt", "declined", "fix"), (HRSE, "rule:R-0002", "declined", "fix"),
                (FORGE, "rule:R-0003", "declined", "fix", "retire")):
            for verdict in verdicts:
                cuts.record(first, status, {"id": target, "repo": repo, "verdict": verdict, "change": "x",
                                            "reason": "y", "signal": None, "revisit": "z"})
        self.commit(self.forge, "v0.5.0")
        self.assertEqual(self.run_review("--to", "v0.5.0")[0], 0)
        compared = self.read("forge-v0.5.0", "diff.json")
        self.assertEqual({repo: one["open"] for repo, one in compared.items()},
                         {FORGE: ["memory:note.md", "rule:R-0001"], "host": ["state:belt"]})
        self.assertEqual([str(p.relative_to(self.root)) for p in self.root.rglob("cuts.json")], ["cuts.json"])
        cuts.settle(self.root / "forge-v0.5.0", "memory:note.md", FORGE, "fix", "closed", "2026-12-31")
        self.commit(self.forge, "v0.6.0")
        self.assertEqual(self.run_review("--to", "v0.6.0")[0], 0)
        self.assertEqual(self.read("forge-v0.6.0", "diff.json")[FORGE]["open"], ["rule:R-0001"])

    def test_a_first_review_of_a_repo_stays_a_baseline_and_a_torn_cuts_file_is_refused(self) -> None:
        other = self.checkout("hrse", HRSE)
        self.commit(other, "v3.0.0")
        self.commit(other, "v3.1.0")
        self.guard_programs(*VERSIONS)
        self.assertEqual(self.run_review("--to", "v0.4.0")[0], 0)
        cuts.record(self.root / "forge-v0.4.0", "declined", {
            "id": "rule:R-1", "repo": HRSE, "verdict": "fix", "change": "x", "reason": "y", "signal": 1, "revisit": "z"})
        self.assertEqual(self.run_review("--to", "v3.1.0", repos=(other,))[0], 0)
        self.assertNotIn("open", self.read("hrse-v3.1.0", "diff.json")[HRSE])
        self.write(self.root, "cuts.json", "{")
        self.commit(self.forge, "v0.5.0")
        code, shown = self.run_review("--to", "v0.5.0")
        self.assertEqual((code, (self.root / "forge-v0.5.0").exists()), (2, False))
        self.assertIn("cuts.json", shown)

    def test_a_missing_thresholds_file_is_refused(self):
        code, shown = self.run_review("--to", "v0.4.0", "--thresholds", str(self.top / "none.toml"))
        self.assertEqual(code, 2)
        self.assertIn("none.toml", shown)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_the_shipped_thresholds_file_reads(self):
        self.assertEqual(review.limits_from(review.THRESHOLDS), {"script.count": 0, "state.expired": 0})

    def test_thresholds_are_read_in_both_toml_forms_and_a_bad_one_is_refused(self):
        good = self.write(self.top, "t.toml", '[release_review]\narea.lines = 5\n"state.files" = 2.5\n')
        self.assertEqual(review.limits_from(good), {"area.lines": 5, "state.files": 2.5})
        for text in ("[other]\n", '[release_review]\narea.lines = "5"\n', "[release_review]\nplanet.size = 1\n"):
            with self.subTest(text), self.assertRaises(review.Refused):
                review.limits_from(self.write(self.top, "bad.toml", text))


if __name__ == "__main__":
    unittest.main()
