"""What a release's work and checks left in the store (harmonic-forge#2285)."""
from __future__ import annotations

import datetime
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from review_fixtures import FORGE, HRSE, Fixture
import release_signals

START = datetime.datetime(2027, 1, 10, tzinfo=datetime.UTC)
END = datetime.datetime(2027, 1, 20, tzinfo=datetime.UTC)
ALL = "\n".join(f"python3 tools/rules/check_{name}.py" for name in ("file_size", "imports", "bypasses", "copies"))


def day(number: int) -> str:
    return f"2027-01-{number:02}T12:00:00Z"


class Case(Fixture):
    def setUp(self) -> None:
        super().setUp()
        os.environ["XDG_STATE_HOME"] = str(self.top / "state-home")  # Fixture's patch puts the environment back
        self.span = release_signals.Range(FORGE, START, END)
        self.sha = self.checks_in(ALL)
        self.collected(day(21))
        self.events("gh-thread", ("gate.pass", 1, 12), ("gate.fail", 2, 12))
        self.events("gh-timeline", ("label.added", 1, 12, {"label": "bug"}))

    def checks_in(self, script: str) -> str:
        self.write(self.forge, "mise.toml", f'[tasks.check]\nrun = """\n{script}\n"""\n')
        return self.commit(self.forge)

    def collected(self, when: str | None, repo: str = FORGE) -> None:
        path = release_signals.thread_extract_job.watermark_path(repo)
        path.unlink(missing_ok=True)
        if when:
            self.write(path.parent, path.name, when)

    def events(self, source: str, *made: tuple, repo: str = FORGE) -> None:
        lines = [json.dumps({"event_type": kind, "repo": repo, "issue": issue, "ts": day(when),
                             "attrs": rest[0] if rest else {}}) for kind, issue, when, *rest in made]
        self.write(self.top / "store", f"events/a/b/{source}/2027-01.jsonl", "\n".join(lines))

    def caught(self, *made: tuple[str, int]) -> None:
        self.events("code-check", *(("check.asked", None, when, {"check": name}) for name, when in made))

    def work(self) -> dict:
        return release_signals.work(self.span)[0]["measurements"]

    def check(self, name: str = "copies", quiet: int | None = None, new: bool = True, span=None) -> tuple:
        earlier = {} if quiet is None else {f"check:{FORGE}:{name}": {"measurements": {"quiet_releases": quiet}}}
        rows = release_signals.checks(span or self.span, self.forge, self.sha, earlier, new)
        self.assertEqual([row["id"] for row in rows],
                         [f"check:{FORGE}:{one}" for one in ("file-size", "imports", "bypasses", "copies")])
        found = next(row["measurements"] for row in rows if row["id"] == f"check:{FORGE}:{name}")
        return found["caught"], found["quiet_releases"]


class WorkTests(Case):
    def test_an_issue_counts_in_the_range_of_its_first_gate_ever(self):
        self.events("gh-thread", ("gate.fail", 1, 12), ("gate.pass", 1, 13),  # failed first
                    ("gate.pass", 2, 14), ("gate.fail", 2, 15),  # passed first
                    ("gate.pass", 3, 15), ("gate.fail", 3, 5),  # first gated before the range
                    ("gate.fail", 4, 25), ("gate.other", 5, 12))
        self.assertEqual(self.work(), {"first_gates": 2, "failed_first_time": 1, "bugs_filed": 1})

    def test_a_bug_counts_once_when_it_first_gets_the_label(self):
        bug, other = {"label": "bug"}, {"label": "feature"}
        self.events("gh-timeline", ("label.added", 1, 12, bug), ("label.added", 1, 13, bug),
                    ("label.added", 2, 12, other), ("label.added", 3, 5, bug), ("label.added", 3, 12, bug),
                    ("label.removed", 4, 12, bug), ("label.added", 5, 12, bug))
        self.assertEqual(self.work()["bugs_filed"], 2)

    def test_another_repos_events_are_not_counted(self):
        self.collected(day(21), HRSE)
        self.span.repo = HRSE
        self.assertEqual(self.work(), {"first_gates": 0, "failed_first_time": 0, "bugs_filed": 0})

    def test_a_store_collected_part_way_says_how_far(self):
        self.collected(day(15))
        self.assertEqual(self.work()["collected_through"], "2027-01-15T12:00:00+00:00")
        self.assertEqual(self.work()["first_gates"], 2)

    def test_what_cannot_be_read_is_unavailable_and_never_zero(self):
        def broken() -> None:
            self.write(self.top / "store", "events/a/b/gh-thread/2027-01.jsonl", "{")

        def gone() -> None:
            (self.top / "store/events/a/b/gh-timeline/2027-01.jsonl").unlink()

        for reason, spoil in (("no watermark", lambda: self.collected(None)),
                              ("not after this range's start", lambda: self.collected("2027-01-10T00:00:00Z")),
                              ("no gh-timeline events", gone), ("JSONDecodeError", broken)):
            self.collected(day(21))
            spoil()
            with self.subTest(reason):
                for value in self.work().values():
                    self.assertIn(reason, value["unavailable"])


class CheckTests(Case):
    def test_catches_in_the_range_are_counted_by_check(self):
        self.caught(("copies", 12), ("copies", 20), ("copies", 9), ("copies", 13), ("imports", 12))
        self.assertEqual((self.check(quiet=2), self.check("imports", 2), self.check("bypasses", 2)),
                         ((2, 0), (1, 0), (0, 3)))

    def test_only_a_new_release_adds_a_quiet_one(self):
        self.assertEqual((self.check(), self.check(quiet=2), self.check(quiet=2, new=False)), ((0, 1), (0, 3), (0, 2)))

    def unavailable(self, reason: str, **how: object) -> None:
        caught, quiet = self.check(quiet=2, **how)
        self.assertIn(reason, caught["unavailable"])
        self.assertEqual(quiet, 2)

    def test_what_could_not_be_counted_leaves_the_quiet_releases_alone(self):
        self.collected(day(15))
        self.unavailable("before this range's end")
        self.caught(("copies", 12))
        self.assertEqual(self.check(quiet=2), (1, 0))  # one catch is a catch, however far it was collected
        self.collected(None)
        self.unavailable("no watermark")
        self.collected("2027-01-09T00:00:00Z")
        self.unavailable("not after this range's start")
        self.collected(day(21))
        old = release_signals.CHECK_LOG_BEGINS - datetime.timedelta(seconds=1)
        self.unavailable("the check log begins", span=release_signals.Range(FORGE, old, END))

    def test_a_check_the_repo_does_not_run_is_unavailable(self):
        self.caught(("copies", 12))
        self.sha = self.checks_in(ALL.replace("python3 tools/rules/check_copies.py", "# check_copies.py is off"))
        self.checks_in(ALL)  # the commit given is read, not the folder
        self.unavailable("does not name check_copies.py")
        self.assertEqual(self.check("imports"), (0, 1))
        (self.forge / "mise.toml").unlink()
        self.sha = self.commit(self.forge)
        self.unavailable("has no mise.toml")

    def test_with_no_store_nothing_is_zero(self):
        os.environ["HARMONIC_FORGE_TELEMETRY_STORE"] = str(self.top / "none")
        self.unavailable("no code-check events")


if __name__ == "__main__":
    unittest.main()
