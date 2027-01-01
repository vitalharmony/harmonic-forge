"""The review's briefs, decision list and stop rule (harmonic-forge#1789)."""
from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_cuts import FORGE, RULE, Case as CutsCase, review_folder
import cuts
import judge
import ledger
import measure

SKILL = Path(__file__).resolve().parents[2] / "skills" / "corpus-review" / "SKILL.md"
IDS = {kind: f"{kind}:{FORGE}:{kind}-one" for kind in ledger.KINDS} | {"memory": "memory:a_note.md"}
DIFF = {FORGE: {"new": [IDS[kind] for kind in ("issue", "area", "rule", "dependency", "memory")],
                "removed": [IDS["review"]],
                "crossed": [{"id": IDS["script"], "measurement": "count", "previous": 0, "current": 2, "limit": 0}],
                "open": [IDS["work"], IDS["rule"]],
                "rose": [{"id": IDS["code"], "count": 5, "change": 2, "rises_in_a_row": 1, "files": ["tools/big.py"]}],
                "quiet": [IDS["check"]]},
        "host": {"new": [IDS["state"]], "removed": [], "crossed": [], "open": [], "rose": [], "quiet": []}}
BASELINE = {FORGE: {"baseline": True, "reason": "none"}, "host": {"baseline": True, "reason": "none"}}
REPRO = {"command": "x", "reproduced": True, "exit_status": 0, "ran_at_sha": "a"}
BLOCKING = {"repro": REPRO, "threat": "good-faith"}
TRIVIAL = {"repro": {**REPRO, "reproduced": False}, "threat": "good-faith"}


class Case(CutsCase):
    def setUp(self) -> None:
        super().setUp()
        rows = [measure.row(row_id.partition(":")[0], row_id.partition(":")[2], "host" if kind == "state" else FORGE,
                            {"lines": 3, "files": ["tools/old.py"]} if kind == "work" else {})
                for kind, row_id in IDS.items() if kind not in ("memory", "review")]
        self.folder = review_folder(self.root, "forge-v0.3.0", 3, rows)
        self.new = self.folder  # where the inherited helpers write
        self.out = self.root / "briefs"
        self.diff(DIFF)
        self.denied = self.file("denied.txt", "Bash(gh issue list)\n")

    def file(self, name: str, text: str) -> Path:
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path

    def diff(self, content: dict) -> None:
        (self.folder / ledger.DIFF).write_text(json.dumps(content), encoding="utf-8")

    def judge(self, *args: str) -> tuple[int, str]:
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown), contextlib.redirect_stderr(shown):
            try:
                code = judge.main(list(args))
            except SystemExit as exc:
                code = exc.code
        return code, shown.getvalue()

    def briefs(self, *extra: str) -> tuple[int, str]:
        return self.judge("briefs", "--folder", str(self.folder), "--denied", str(self.denied),
                          "--out", str(self.out), *extra)

    def written(self) -> dict[str, str]:
        found = {path.stem: path.read_text(encoding="utf-8") for path in self.out.glob("*.md")}
        for path in self.out.glob("*"):
            path.unlink()
        return found


class BriefTests(Case):
    def test_no_brief_carries_another_judges_rows(self) -> None:
        platform = {"dependency", "state", "script", "review", "memory"}
        for modules, rules_go_to in (((), "platform"), (("--module", "harness"), "harness")):
            with self.subTest(modules):
                self.assertEqual(self.briefs(*modules)[0], 0)
                measured = {path.name.partition("-")[0]: json.loads(path.read_text(encoding="utf-8"))["rows"]
                            for path in self.out.glob("*-measurements.json")}
                texts, want = self.written(), {"backlog": {"issue"}, "code": {"area", "code", "work"},
                                               "platform": set(platform)}
                want.setdefault(rules_go_to, set()).update({"rule", "check"})
                self.assertEqual({name: {kind for kind, row_id in IDS.items() if row_id in text}
                                  for name, text in texts.items()}, want)
                self.assertEqual({name: {row["kind"] for row in rows} for name, rows in measured.items()},
                                 {name: kinds - {"memory", "review"} for name, kinds in want.items()})

    def test_a_brief_holds_the_denied_tools_its_files_and_its_measurements_path(self) -> None:
        self.briefs()
        text = self.written()["code"]
        for part in ("Bash(gh issue list)", "- tools/big.py\n- tools/old.py", str(self.out / "code-measurements.json"),
                     "keep, fix, adopt, borrow or retire"):
            self.assertIn(part, text)

    def test_an_earlier_decline_is_shown_to_the_judge_of_its_target(self) -> None:
        self.call("decline", "--id", IDS["work"], "--repo", FORGE, "--verdict", "fix", "--change", "x")
        self.briefs()
        declined = {path.name: len(json.loads(path.read_text(encoding="utf-8"))["declined"])
                    for path in self.out.glob("*.json")}
        self.assertEqual((declined.pop("code-measurements.json"), set(declined.values())), (1, {0}))

    def test_a_judge_sees_a_decline_in_a_newer_review_of_another_repo(self) -> None:
        self.new = review_folder(self.root, "hrse-v3.0.0", 4, [], "vitalharmony/hrse")
        self.call("decline", "--id", IDS["work"], "--repo", FORGE, "--verdict", "fix", "--change", "x")
        self.briefs()
        shown = json.loads((self.out / "code-measurements.json").read_text(encoding="utf-8"))["declined"]
        self.assertEqual([entry["id"] for entry in shown], [IDS["work"]])

    def test_a_module_gets_a_brief_on_a_baseline_and_without_one_nothing_is_written(self) -> None:
        self.diff(BASELINE)
        code, shown = self.briefs()
        self.assertEqual((code, len(shown.splitlines()), self.out.exists()), (0, 1, False))
        self.assertEqual(self.briefs("--module", "memory")[0], 0)
        texts = self.written()
        self.assertEqual(list(texts), ["memory"])
        for part in ("`memory-triage`", "--counts", "index budget"):
            self.assertIn(part, texts["memory"])

    def test_the_harness_brief_counts_the_registry_when_it_runs(self) -> None:
        forge = self.root / "checkout"
        registry = forge / "tools" / "rules" / "registry.toml"
        registry.parent.mkdir(parents=True)
        seen = []
        with mock.patch.object(measure, "FORGE", forge):
            for text in ('[[rule]]\nid = "R-1"\nhooks = ["a.py"]\n[[rule]]\nid = "R-2"\nhooks = []\n',
                         '[[rule]]\nid = "R-1"\n'):
                registry.write_text(text, encoding="utf-8")
                self.assertEqual(self.briefs("--module", "harness")[0], 0)
                brief = self.written()["harness"]
                seen.append(re.search(r"holds (\d+) rules, and (\d+) of them", brief).groups())
            registry.write_text("rule = 3\n", encoding="utf-8")
            self.assertEqual((self.briefs("--module", "harness")[0], list(self.out.iterdir())), (2, []))
        self.assertEqual(seen, [("2", "1"), ("1", "0")])
        for part in ("enforce it in a tool", "load it by role digest", "delete it", "guards to remove"):
            self.assertIn(part, brief)

    def test_a_run_above_a_cap_names_it_and_writes_nothing(self) -> None:
        for extra, name in ((("--judges", "6"), "judges"), (("--synthesis", "2"), "synthesis"),
                            (("--cross-family", "2"), "cross-family"), (("--decisions", "11"), "decisions"),
                            (("--module", "memory", "--module", "harness", "--module", "memory"), "modules"),
                            (("--judges", "2"), "judges")):
            with self.subTest(extra):
                code, shown = self.briefs(*extra)
                self.assertEqual((code, self.out.exists()), (2, False))
                self.assertIn(f"{name}: ", shown)

    def test_both_modules_fit_the_judge_cap(self) -> None:
        self.assertEqual(self.briefs("--module", "memory", "--module", "harness")[0], 0)
        self.assertEqual(len(self.written()), judge.CAPS["judges"])

    def test_a_folder_with_other_briefs_and_a_missing_denied_list_are_refused(self) -> None:
        self.briefs()
        self.assertEqual(self.briefs()[0], 2)
        self.written()
        self.denied.unlink()
        self.assertEqual((self.briefs()[0], list(self.out.iterdir())), (2, []))


class DecideTests(Case):
    def item(self, row_id: str, **change: object) -> dict:
        return {"id": row_id, "repo": FORGE, "change": f"change {row_id}", "signal": 10, "verdict": "fix",
                "when": "NOW", "recommendation": "do it", "routine": False, **change}

    def decide(self, items: list[dict], *extra: str) -> tuple[int, str]:
        path = self.file("items.json", json.dumps(items))
        return self.judge("decide", "--folder", str(self.folder), "--items", str(path), *extra)

    def test_twelve_decisions_print_ten_and_one_line_that_names_the_others(self) -> None:
        code, shown = self.decide([self.item(f"rule:R-{number}") for number in range(12)])
        lines = shown.splitlines()
        self.assertEqual((code, len(lines)), (0, 11))
        self.assertTrue(lines[9].startswith("10. ") and "rule:R-9 " in lines[9])
        self.assertEqual(lines[10], f"held: 2: rule:R-10 ({FORGE}), rule:R-11 ({FORGE})")
        self.assertEqual(self.decide([], "--decisions", "11")[0], 2)

    def test_a_rise_goes_first_and_the_order_given_is_kept(self) -> None:
        shown = self.decide([self.item("rule:R-1"), self.item("rule:R-2"), self.item(IDS["code"])])[1]
        self.assertEqual([re.search(r"fix (\S+)", line).group(1) for line in shown.splitlines()],
                         [IDS["code"], "rule:R-1", "rule:R-2"])

    def test_anything_but_now_is_deferred(self) -> None:
        unmarked = self.item("rule:R-1")
        del unmarked["when"]
        shown = self.decide([unmarked, self.item("rule:R-2", when="soon"), self.item("rule:R-3")])[1]
        self.assertEqual(re.findall(r"\[(\w+)\]", shown), ["DEFERRED", "DEFERRED", "NOW"])

    def test_routine_items_are_one_answer_and_take_no_decision(self) -> None:
        items = [self.item(f"rule:R-{number}") for number in range(10)] + [self.item("rule:R-10", routine=True)]
        shown = self.decide(items)[1]
        self.assertNotIn("held", shown)
        self.assertIn("routine, one answer for all 1:\n- [NOW] fix rule:R-10", shown)

    def test_a_declined_item_is_suppressed_with_its_date_until_it_is_admitted(self) -> None:
        self.propose("decline")
        day = self.entry()["date"][:10]
        for change, asked in (({"signal": 19}, False), ({"signal": 20}, True), ({"verdict": "retire"}, True)):
            with self.subTest(change):
                shown = self.decide([self.item(RULE, change="other words", **change)])[1]
                self.assertEqual(shown.startswith("1. "), asked)
                self.assertIn(f"declined on {day} as fix: {cuts.NO_REASON}" if asked else f"fix, declined {day}", shown)

    def test_a_decline_in_a_newer_review_of_another_repo_is_read(self) -> None:
        self.new = review_folder(self.root, "hrse-v3.0.0", 4, [], "vitalharmony/hrse")
        self.propose("decline")
        self.assertTrue(self.decide([self.item(RULE)])[1].startswith("suppressed"))

    def test_items_that_do_not_fit_are_refused(self) -> None:
        for items in ([self.item(RULE, verdict="cut")], [self.item("R-0001")], [self.item(RULE, repo="harmonic-forge")], [{"id": RULE}], {"id": RULE}):
            with self.subTest(items):
                self.assertEqual(self.decide(items)[0], 2)
        self.assertEqual(self.decide([self.item(RULE, evidence="a.py:3")])[0], 0)


def outside(findings: int = 0, *verdicts: str, status: str = "ok") -> str:
    return json.dumps({"status": status, "report": {"findings": [{"claim": "x"}] * findings, "assumptions": [
        {"verdict": verdict} for verdict in verdicts or ("confirmed",)]}}) + "\n"


class StopTests(Case):
    def stop(self, findings: object, number: int = 1, envelope: str | None = outside()) -> tuple[int, str]:
        path = self.file("findings.json", json.dumps(findings))
        extra = [] if envelope is None or number > 1 else ["--envelope", str(self.file("envelope.jsonl", envelope))]
        code, shown = self.judge("stop", "--findings", str(path), "--round", str(number), *extra)
        return code, shown.splitlines()[0]

    def test_a_round_ends_on_trivial_findings_or_the_count(self) -> None:
        for findings, number, first in (
                ([], 1, "stopped: trivial-only"), ([TRIVIAL, TRIVIAL], 1, "stopped: trivial-only"),
                ([TRIVIAL, BLOCKING], 1, "continue"), ([BLOCKING], 2, "stopped: count-cap"),
                ([{"claim": "no repro"}], 1, "continue"), ([{"claim": "no repro"}], 2, "stopped: count-cap"),
                ([{"repro": REPRO, "threat": "hostile-author"}], 1, "stopped: trivial-only")):
            with self.subTest(findings=findings, number=number):
                self.assertEqual(self.stop(findings, number), (0, first))

    def test_the_classes_are_preclose_passes_own(self) -> None:
        with mock.patch.object(judge.preclose_passes, "_classify", return_value=("non-blocking", "x")) as called:
            self.assertEqual(self.stop([BLOCKING])[1], "stopped: trivial-only")
        called.assert_called_once_with(BLOCKING, {"good-faith"})

    def test_a_failed_outside_call_is_not_an_empty_round(self) -> None:
        for text, code in ((outside(), 0), (outside(status="invalid-report"), 2), ("", 2), ('{"status": "ok"}', 2),
                           (outside() + outside(status="process-error"), 2), (None, 2),
                           ("[]", 2), (outside(0, "uncheckable", "uncheckable"), 2),
                           (outside(0, "uncheckable", "confirmed"), 0),
                           ('{"status": "ok", "report": {"findings": [], "assumptions": []}}', 2)):
            with self.subTest(text):
                self.assertEqual(self.stop([], 1, text)[0], code)
        for bad in ({"status": "process-error"}, ["x"], [{"threat": []}]):
            self.assertEqual(self.stop(bad)[0], 2)
        self.assertEqual(self.stop([], 0, None)[0], 2)

    def test_a_list_shorter_than_what_the_outside_review_raised_is_refused(self) -> None:
        for raised in (outside(2), outside(1, "confirmed", "refuted"), outside(0, "refuted", "uncheckable", "refuted")):
            with self.subTest(raised):
                self.assertEqual([self.stop([TRIVIAL] * count, 1, raised)[0] for count in (0, 1, 2, 3)], [2, 2, 0, 0])

    def test_the_envelope_belongs_to_round_one(self) -> None:
        path, envelope = self.file("findings.json", "[]"), self.file("envelope.jsonl", outside())
        self.assertEqual(self.judge("stop", "--findings", str(path), "--round", "2", "--envelope", str(envelope))[0], 2)


class SkillTests(unittest.TestCase):
    def test_the_skill_names_its_phases_its_caps_and_the_marking_rule(self) -> None:
        text = SKILL.read_text(encoding="utf-8")
        self.assertIn("\ndisable-model-invocation: true\n", text.split("---")[1])
        flat = " ".join(text.split())
        for part in ("## Phase 3", "## Phase 4", "## Phase 5", "An item that is not marked `NOW` is `DEFERRED`"):
            self.assertIn(part, flat)
        for name, cap in (("judge agents", "judges"), ("synthesis agent", "synthesis"),
                          ("cross-family call", "cross-family"), ("modules", "modules"), ("decisions", "decisions")):
            self.assertIn(f"| {name} | {judge.CAPS[cap]} |", flat)


if __name__ == "__main__":
    unittest.main()
