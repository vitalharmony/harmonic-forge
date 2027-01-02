#!/usr/bin/env python3
"""The piece manifests (harmonic-forge#2217): what validates and what is refused, and
that the entries are the approved ones and match the live hook lists (harmonic-forge#2203).

Size analysis: one responsibility, the tests of `pieces.py` and its two manifests. It is
better kept together because every case builds on the same shipped manifests.
"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
for _folder in (HERE, HERE.parent / "lane", HERE.parent / "onboard"):
    sys.path.insert(0, str(_folder))

import hookset_root
import pieces as P
import required_hooks

CORE, OPERATOR = "pieces.core.toml", "pieces.operator.toml"
LANE_LISTS = {"core": "tools/lane/lane_hooks.json", "operator": "tools/lane/lane_hooks.operator.json"}
#: The approved levels (harmonic-forge#2203 and its handoff).
PROTECTIONS = {Path(s).stem for s, _e, _t in required_hooks.LANE_PROTECTIONS} | {
    Path(s).stem for s in required_hooks.NOT_IN_THE_LANE_SET} | {
    "approval-mod", "ci-verify", "lane3-gate-platform", "pre-commit", "repl-ask", "rm-rf-deny"}
OPTIONAL = {
    "mypy_cwd_trap", "afk_defer", "afk_toggle", "report_red_main", "report_red_main-text", "block_batch_stop",
    "report_open_dependents_on_close", "require_html_gmail_draft", "afk", "sprint-plan", "verification-gate",
    "release", "memory-triage", "corpus-review", "ai-review-queue-synthesis", "backend-python",
    "frontend-typescript", "statusline-compaction"}
STANDARD = {
    "auto-ae", "batch_preflight", "belt-and-suspenders", "belt_wakeup", "belt_wakeup-text",
    "block_blind_repeat", "block_inline_prose", "block_raw_board_scan", "block_stale_script_execution",
    "block_unbounded_poll", "block_unchecked_push", "bounded-scan", "check_receipt", "code-standard",
    "compaction_marker", "compaction_marker-text", "compaction_reload_probe", "cross-family-review",
    "deny_foreground_slot", "deny_retired_belt_sweep", "enforce_belt_arming", "enforce_handoff_owed",
    "expand_lane_shorthand", "frontend-ui-golden-path", "gate_feedback_memory_write",
    "grant_ci_plan_override", "grant_loop_override", "grant_reference", "guard_gh_rest_budget",
    "impl-worktree", "lane-shorthand", "lane-tooling-reference", "lane-triggers", "lane_launch_notice",
    "lane_launch_notice-text", "memory_fold_notice", "memory_fold_notice-text", "model_tier_gate",
    "pieces_notice", "pieces_notice-text", "pitch-inspection", "post-checkout", "post-merge", "pre-push",
    "precheck_lint", "preclose-check", "preclose-inspection", "product-strategy", "prompt_marker",
    "protocol-failure", "provenance_prompt", "reconcile_tasklist", "record_failed_command",
    "record_precheck_outcome", "record_provenance", "record_session_model", "record_tasklist_post",
    "require_ci_plan", "require_local_times", "require_probed_operator_commands", "role_digest",
    "route-floor-mod", "split-file", "start-text", "start_gate", "start_gate-text", "status-tokens",
    "sticky-wicket", "surface_dry_run_failures", "task-check", "task-gate-checkout", "task-l1-post",
    "task-lane-comment", "task-lane3-begin", "task-lane3-end", "tasklist_hold", "testing-gate",
    "tier_model_stop_backstop", "tier_model_trigger_check", "tmp_pressure_notice", "tmp_pressure_notice-text",
    "universal-agent", "universal-claude", "universal-lane1", "word-batch", "word-close", "word-eoq",
    "word-force", "word-imc", "word-now", "word-park", "word-resume", "word-scan", "word-ui",
    "worktree_busy_guard", "yield_to_operator"}
OPERATOR_ONLY = {
    "belt_wakeup", "belt_wakeup-text", "deny_retired_belt_sweep", "enforce_belt_arming",
    "gate_feedback_memory_write", "grant_loop_override", "memory_fold_notice", "memory_fold_notice-text",
    "require_html_gmail_draft", "belt-and-suspenders", "corpus-review", "memory-triage",
    "ai-review-queue-synthesis", "statusline-compaction"}
LANE_ONLY = {
    "block_lane2_status_claims", "deny_lane3_ae_self_post", "deny_foreground_slot", "grant_ci_plan_override",
    "grant_loop_override", "lane_launch_notice", "lane_launch_notice-text", "memory_fold_notice",
    "memory_fold_notice-text", "reconcile_tasklist", "record_tasklist_post", "require_ci_plan", "tasklist_hold",
    "tier_model_trigger_check", "yield_to_operator"}
RULE = {"name": "sample-rule", "kind": "rule", "file": "rules/lane-shorthand.md", "level": "standard",
        "codex": True}
MODULE = """
schema = 1
side = "module:sample"

[versions]
module = "1.2.0"
forge_min = "0.6.0"
data = "3"

[[piece]]
name = "sample-rule"
kind = "rule"
file = "rules/lane-shorthand.md"
level = "optional"
codex = true
"""


def _manifests() -> dict[str, dict]:
    return copy.deepcopy({path.name: P.load(path) for path in P.MANIFESTS})


class Case(unittest.TestCase):
    def one(self, manifests: dict[str, dict], *parts: str) -> None:
        """Exactly one problem, on one line, holding each part."""
        found = P.problems(manifests)
        self.assertEqual(len(found), 1, found)
        self.assertNotIn("\n", found[0])
        for part in parts:
            self.assertIn(part, found[0])

    def rule(self, *parts: str, drop: str = "", **fields) -> None:
        """Exactly one problem when the operator manifest holds RULE so changed."""
        manifests = _manifests()
        piece = {k: v for k, v in {**RULE, **fields}.items() if k != drop}
        manifests[OPERATOR]["piece"] = [piece]
        self.one(manifests, OPERATOR, *parts)


class Shipped(unittest.TestCase):
    def test_both_manifests_validate(self):
        manifests = _manifests()
        self.assertEqual({f: m["side"] for f, m in manifests.items()}, {CORE: "core", OPERATOR: "operator"})
        self.assertEqual(P.problems(manifests), [])

    def test_precheck_runs_the_validator_and_check_runs_precheck(self):
        tasks = tomllib.loads((P.FORGE_ROOT / "mise.toml").read_text(encoding="utf-8"))["tasks"]
        lines = [line for line in tasks["precheck"]["run"].splitlines()
                 if line.startswith("test ! -f tools/registry/pieces.py || python3 tools/registry/pieces.py validate ||")]
        self.assertEqual(len(lines), 1)
        self.assertIn("[PRECHECK] FAILED: pieces.py validate; the full check did not run", lines[0])
        run = subprocess.run(["bash", "-c", f"set -e\npython3() {{ return 1; }}\n{lines[0]}\necho went on"],
                             cwd=P.FORGE_ROOT, capture_output=True, text=True)
        self.assertEqual((run.returncode, run.stdout), (1, ""))
        self.assertIn("precheck", tasks["check"]["depends"])

    def test_the_operator_manifest_is_an_operator_path(self):
        globs = tomllib.loads((P.FORGE_ROOT / "tools/rules/operator_paths.toml").read_text(encoding="utf-8"))["globs"]
        self.assertIn(f"tools/registry/{OPERATOR}", globs)

    def test_every_piece_has_its_approved_level_side_and_lane_mark(self):
        manifests = _manifests()
        entries = {p["name"]: p for m in manifests.values() for p in m["piece"]}
        want = {n: level for level, names in (
            ("protection", PROTECTIONS), ("standard", STANDARD), ("optional", OPTIONAL)) for n in names}
        self.assertEqual(len(want), len(PROTECTIONS) + len(STANDARD) + len(OPTIONAL))
        self.assertEqual({n: p["level"] for n, p in entries.items()}, want)
        self.assertEqual({p["name"] for p in manifests[OPERATOR]["piece"]}, OPERATOR_ONLY)
        self.assertEqual({n for n, p in entries.items() if "lane_only" in p}, LANE_ONLY)

    def test_the_start_text_limit_is_the_one_role_digest_keeps(self):
        entry = next(p for p in _manifests()[CORE]["piece"] if p["name"] == "start-text")
        self.assertEqual((entry["file"], entry["max_chars"]), ("tools/hooks/role_digest.py", 10000))


def _json(path: str) -> dict:
    return json.loads((P.FORGE_ROOT / path).read_text(encoding="utf-8"))


def _handlers(hooks: dict) -> list[tuple]:
    """(event, order, matcher, timeout, command) of each registration in one hook list."""
    return [(event, order, block.get("matcher"), handler.get("timeout"), handler["command"])
            for event, blocks in hooks.items()
            for order, (block, handler) in enumerate(((b, h) for b in blocks for h in b["hooks"]), 1)]


class LiveWiring(unittest.TestCase):
    """The entries rebuild each tracked hook list, both ways."""

    def setUp(self):
        self.sides = {m["side"]: m["piece"] for m in _manifests().values()}

    def declared(self, side: str, where: str, root: str) -> list[tuple]:
        rows = []
        for piece in self.sides[side]:
            for w in piece.get("wiring", []):
                if w.get("list", "lane") == where:
                    form = hookset_root.GUARDED_COMMAND if w["guarded"] else hookset_root.PLAIN_COMMAND
                    command = form.replace("{script}", piece["file"]).replace(hookset_root.PLACEHOLDER, root)
                    rows.append((w["event"], w["order"], w.get("matcher"), w.get("timeout"), command))
        return rows

    def test_the_lane_lists(self):
        for side, path in LANE_LISTS.items():
            with self.subTest(side=side):
                live = _json(path)
                self.assertEqual(sorted(self.declared(side, "lane", hookset_root.PLACEHOLDER), key=repr),
                                 sorted(_handlers(live["hooks"]), key=repr))
                hooks = [p for p in self.sides[side] if p["kind"] == "hook"]
                for field in ("lane_only", "learning"):
                    self.assertEqual({Path(p["file"]).name for p in hooks if p.get(field)}, set(live.get(field, [])))

    def test_a_hook_in_no_lane_list_is_declared_where_it_is_wired(self):
        lane = set().union(*({self.script(row) for row in _handlers(_json(path)["hooks"])}
                             for path in LANE_LISTS.values()))
        for where, path in (("repo", ".claude/settings.json"), ("codex", ".codex/hooks.json")):
            with self.subTest(list=where):
                live = [row for row in _handlers(_json(path)["hooks"]) if self.script(row) not in lane]
                declared = [row for side in self.sides for row in self.declared(side, where, "${HOME}/harmonic-forge")]
                self.assertTrue(declared)
                self.assertEqual(sorted((e, m, t, c) for e, _o, m, t, c in self.text(declared)),
                                 sorted((e, m, t, c) for e, _o, m, t, c in self.text(live)))

    def test_the_agents_hook(self):
        ((event, _order, matcher, timeout, command),) = [
            row for side in self.sides for row in self.declared(side, "agent", "$HOME/harmonic-forge")]
        self.assertIsNone(timeout)
        block = (f'hooks:\n  {event}:\n    - matcher: "{matcher}"\n      hooks:\n'
                 f"        - type: command\n          command: {command}\n---\n")
        wired = {p.name: p.read_text(encoding="utf-8") for p in (P.FORGE_ROOT / "agents").glob("*.md")
                 if re.search(r"^hooks:", p.read_text(encoding="utf-8"), re.M)}
        self.assertEqual(len(wired), 4)
        for name, text in wired.items():
            with self.subTest(agent=name):
                self.assertIn(block, text)

    def test_the_permission_rules(self):
        settings = _json(".claude/settings.json")["permissions"]
        self.assertEqual(settings["ask"], _json(LANE_LISTS["core"])["permissions"]["ask"])
        held = [p for side in self.sides.values() for p in side if p["kind"] == "permission"]
        for field in ("ask", "deny"):
            with self.subTest(field=field):
                self.assertEqual(sorted(r for p in held for r in p.get(field, [])), sorted(settings[field]))

    def test_the_codex_marks(self):
        wired = {self.script(row) for row in _handlers(_json(".codex/hooks.json")["hooks"])}
        marked = {Path(p["file"]).name for side in self.sides.values() for p in side
                  if p["kind"] == "hook" and p["codex"]}
        # Recorded for Codex, but this repo has no wrapper for it, so no list here wires it.
        self.assertEqual(marked - {"gate_codex_tool.py"}, wired)

    @staticmethod
    def script(row: tuple) -> str:
        return re.search(r"([a-z0-9_]+\.py)", row[4])[1]

    @staticmethod
    def text(rows: list[tuple]) -> list[tuple]:
        return [(e, o, m or "", t or 0, c) for e, o, m, t, c in rows]


class Complete(unittest.TestCase):
    """harmonic-forge#2203: nothing in a piece folder is undeclared."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.add("rules/a.md")
        self.data = {"piece": [{**RULE, "file": "rules/a.md"}]}

    def test_the_shipped_list_names_each_file_but_the_tests(self):
        globs = [e["files"] for m in _manifests().values() for e in m.get("not_piece", [])]
        self.assertEqual([g for g in globs if set(g) & set("*?[")], ["tools/hooks/test_*.py"])

    def add(self, path: str) -> None:
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_text("x", encoding="utf-8")

    def found(self, *not_pieces: str) -> list[str]:
        self.data["not_piece"] = [{"files": f, "reason": "a reason"} for f in not_pieces]
        return P.undeclared({"m.toml": self.data}, self.root)

    def test_the_shipped_manifests_cover_every_piece_folder(self):
        self.assertEqual(P.undeclared(_manifests()), [])

    def test_an_undeclared_file_in_each_folder_is_named(self):
        self.assertEqual(self.found(), [])
        for path, unit, kind in (
                ("tools/hooks/new.py", "tools/hooks/new.py", "hook"), ("rules/new.md", "rules/new.md", "rule"),
                ("rules/digests/new.txt", "rules/digests/new.txt", None),
                ("skills/new/SKILL.md", "skills/new", "skill"), ("agents/new.md", "agents/new.md", "agent"),
                (".githooks/new", ".githooks/new", "git-hook"),
                (".github/workflows/new.yml", ".github/workflows/new.yml", "ci"),
                ("tools/thing/mod/hooks/register.ts", "tools/thing/mod", "mod")):
            with self.subTest(path=path):
                self.add(path)
                found = self.found()
                self.assertEqual(len(found), 1, found)
                self.assertTrue(found[0].startswith(f"{unit}: undeclared"), found)
                self.assertEqual(self.found(unit), [])
                # Another kind of entry for the same file does not declare it.
                self.data["piece"].append({**RULE, "file": path, "kind": "start-text"})
                self.assertEqual(self.found(), found)
                self.data["piece"].append({**RULE, "file": path, "kind": kind})
                self.assertEqual(self.found(*([] if kind else [unit])), [])
                if not kind:
                    (self.root / path).unlink()

    def test_a_retired_hooks_script_is_declared_by_its_entry(self):
        self.add("tools/hooks/old.py")
        self.assertEqual(len(self.found()), 1)
        self.data["retired"] = [{"name": "old", "file": "tools/hooks/old.py"}]
        self.assertEqual(self.found(), [])

    def test_a_python_cache_is_not_a_piece(self):
        for path in ("tools/hooks/__pycache__/x.pyc", "skills/gone/__pycache__/x.pyc",
                     "tools/gone/mod/hooks/__pycache__/x.pyc"):
            self.add(path)
        self.assertEqual(self.found(), [])

    def test_a_folder_that_holds_only_a_link_is_named(self):
        self.add("elsewhere/hooks.json")
        for link, target, unit in (("tools/thing/mod/hooks", self.root / "elsewhere", "tools/thing/mod"),
                                   ("skills/new/SKILL.md", self.root / "gone.md", "skills/new")):
            with self.subTest(link=link):
                (self.root / link).parent.mkdir(parents=True)
                (self.root / link).symlink_to(target)
                found = self.found()
                self.assertEqual(len(found), 1, found)
                self.assertTrue(found[0].startswith(f"{unit}: undeclared"), found)
                (self.root / link).unlink()

    def test_a_glob_that_matches_nothing(self):
        self.add("docs/b.md")
        for glob in ("rules/gone*", "docs/*"):
            with self.subTest(glob=glob):
                found = self.found(glob)
                self.assertEqual(len(found), 1, found)
                self.assertIn(f"`{glob}` matches nothing", found[0])

    def test_a_glob_that_covers_a_declared_piece(self):
        self.add("rules/b.md")
        found = self.found("rules/*")
        self.assertEqual(len(found), 1, found)
        self.assertIn("matches rules/a.md, which a piece declares", found[0])

    def test_a_stray_file_does_not_stop_a_sync(self):
        manifests = _manifests()
        manifests[CORE]["not_piece"] = []
        self.assertNotEqual(P.undeclared(manifests), [])
        self.assertEqual(P.problems(manifests), [])


class StartTextTotal(unittest.TestCase):
    def over(self, *texts: tuple[int, bool]) -> list[str]:
        pieces = [{"kind": "start-text", "max_chars": size, **({"lane_only": "a reason"} if lane else {})}
                  for size, lane in texts]
        return P.over_total({"a.toml": {"piece": pieces[:1]}, "b.toml": {"piece": pieces[1:]}})

    def test_the_shipped_limits_fit(self):
        self.assertEqual(P.over_total(_manifests()), [])

    def test_each_session_type_has_its_total(self):
        self.assertEqual(P.START_TEXT_TOTAL, {"lane": 20000, "no-lane": 18000})
        self.assertEqual(self.over((18000, False), (2000, True)), [])
        found = self.over((18000, False), (2001, True))
        self.assertEqual(len(found), 1, found)
        self.assertIn("a lane session may reach 20001 characters; the total is 20000", found[0])
        found = self.over((9000, False), (9001, False))
        self.assertEqual(len(found), 1, found)
        self.assertIn("a no-lane session may reach 18001 characters; the total is 18000", found[0])


class Refused(Case):
    """Acceptance 2: one line, naming the entry."""

    def test_the_sample_rule_is_valid(self):
        manifests = _manifests()
        manifests[OPERATOR]["piece"] = [RULE]
        self.assertEqual(P.problems(manifests), [])

    def test_an_unknown_field(self):
        self.rule("sample-rule", "unknown field(s) owner", owner="x")

    def test_a_field_for_a_repo(self):
        self.rule("sample-rule", "unknown field(s) repo", repo="x")

    def test_a_missing_required_field(self):
        for field in ("kind", "file", "level", "codex"):
            with self.subTest(field=field):
                self.rule("sample-rule", f"missing required field `{field}`", drop=field)

    def test_a_missing_name_is_named_by_its_place(self):
        self.rule("piece 1", "missing required field `name`", drop="name")

    def test_one_name_in_both_manifests(self):
        self.rule("role_digest", "duplicate name", CORE, name="role_digest")

    def test_one_name_twice_in_a_manifest(self):
        manifests = _manifests()
        manifests[OPERATOR]["piece"] = [RULE, RULE]
        self.one(manifests, OPERATOR, "sample-rule", "duplicate name")

    def test_a_retired_name_in_the_other_manifest(self):
        manifests = _manifests()
        manifests[CORE]["retired"] = tomllib.loads('[[r]]\nname = "sample-rule"\ndate = 2026-12-26')["r"]
        self.assertEqual(P.problems(manifests), [])
        manifests[OPERATOR]["piece"] = [RULE]
        self.one(manifests, OPERATOR, "sample-rule", "retired name")

    def test_one_name_retired_twice(self):
        manifests = _manifests()
        manifests[CORE]["retired"] = tomllib.loads('[[r]]\nname = "old-rule"\ndate = 2026-12-26')["r"]
        manifests[OPERATOR]["retired"] = tomllib.loads('[[r]]\nname = "old-rule"\ndate = 2026-12-27')["r"]
        self.one(manifests, OPERATOR, "old-rule", "retired twice", CORE)

    def test_a_missing_file(self):
        self.rule("sample-rule", "no_such_rule.md", file="rules/no_such_rule.md")

    def test_a_file_that_is_not_a_plain_path_in_the_repo(self):
        for file in ("/etc/hostname", "../x", "rules", "mise.toml:1", " mise.toml", "a\0b", "a" * 5000):
            with self.subTest(file=file[:20]):
                self.rule("sample-rule", file=file)

    def test_a_lane_only_mark_with_no_reason(self):
        self.rule("sample-rule", "`lane_only`", lane_only="")

    def test_a_name_that_is_a_registered_repo(self):
        project = P.contracts.OWN_PROJECT
        self.rule(project, "registered repo", name=project)

    def test_every_form_of_a_registered_repo(self):
        """From a fixture, so that no legal change to projects.toml can fail this test."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample.md").write_text("x", encoding="utf-8")
            (root / "projects.toml").write_text(
                '[[project]]\nname = "alias"\nrepo = "acme/Own-Name"\n[[project]]\nname = "no-repo"\n', encoding="utf-8")

            def found(**fields) -> list[str]:
                manifest = {"schema": 1, "side": "operator", "piece": [{**RULE, "file": "sample.md", **fields}]}
                return P.problems({OPERATOR: manifest}, root)

            self.assertEqual(found(needs=["fact:other"]), [])
            for value in ("alias", "acme/Own-Name", "Own-Name", "OWN-NAME", "Own-Name ", "no-repo"):
                with self.subTest(need=value):
                    problems = found(needs=[f"fact:{value}"])
                    self.assertEqual(len(problems), 1, problems)
                    self.assertIn("sample-rule: `needs` names a registered repo", problems[0])
            for name in ("alias", "own-name", "no-repo"):
                with self.subTest(name=name):
                    problems = found(name=name)
                    self.assertEqual(len(problems), 1, problems)
                    self.assertIn(f"{name}: `name` names a registered repo", problems[0])

    def test_a_reason_may_mention_a_repo(self):
        manifests = _manifests()
        manifests[OPERATOR]["piece"] = [{**RULE, "lane_only": P.contracts.OWN_PROJECT}]
        self.assertEqual(P.problems(manifests), [])


class Fields(Case):
    def test_a_value_of_the_wrong_type_or_outside_its_list(self):
        for field, value in (
                ("name", "Bad Name"), ("name", 3), ("kind", "plugin"), ("kind", []), ("level", "high"),
                ("file", 3), ("codex", 1), ("lane_only", True), ("needs", "file:x"), ("needs", ["x"]),
                ("needs", [3]), ("machine_wide", "yes"), ("committed", 1), ("learning", 0), ("events", [""]),
                ("approval", "yes")):
            with self.subTest(field=field, value=value):
                self.rule(f"`{field}` must be", **{field: value})

    def test_every_optional_field_with_a_good_value(self):
        manifests = _manifests()
        manifests[OPERATOR]["piece"] = [{
            **RULE, "level": "protection", "lane_only": "a reason", "needs": ["file:forge.toml", "fact:lane-3"],
            "machine_wide": True, "committed": True, "learning": True, "events": ["posted"],
            "allows_on_crash": "a reason", "approval": "some-repo#2202 comment 123"}]
        self.assertEqual(P.problems(manifests), [])

    def test_max_chars_is_for_start_text_and_required_there(self):
        self.rule("`max_chars` is for a start-text piece only", max_chars=5)
        self.rule("a start-text piece needs `max_chars`", kind="start-text")
        self.rule("`max_chars` must be", kind="start-text", max_chars=True)

    def test_a_permission_has_one_list_of_rules_and_nothing_else_has_any(self):
        for rules in ({"ask": ["X"]}, {"deny": ["X"]}):
            manifests = _manifests()
            manifests[OPERATOR]["piece"] = [{**RULE, "kind": "permission", **rules}]
            self.assertEqual(P.problems(manifests), [])
            self.rule(f"`{next(iter(rules))}` is for a permission piece only", **rules)
        self.rule("exactly one of `ask` and `deny`", kind="permission")
        self.rule("exactly one of `ask` and `deny`", kind="permission", ask=["X"], deny=["X"])
        self.rule("`ask` must be", kind="permission", ask=[])

    def test_allows_on_crash_is_for_a_protection(self):
        self.rule("for a protection only", allows_on_crash="a reason")

    def test_a_newline_in_a_name_stays_one_line(self):
        self.rule("bad\\nname", name="bad\nname")


class Wiring(Case):
    GOOD = {"event": "Stop", "order": 1, "guarded": True}

    def hook(self, *parts: str, drop: str = "", **fields) -> None:
        wiring = {k: v for k, v in {**self.GOOD, **fields}.items() if k != drop}
        self.rule("sample-rule", *parts, kind="hook", wiring=[wiring])

    def test_a_hook_needs_wiring_and_nothing_else_has_it(self):
        self.rule("a hook piece needs `wiring`", kind="hook", codex=False)
        manifests = _manifests()
        manifests[OPERATOR]["piece"] = [{**RULE, "kind": "hook"}]  # recorded for Codex only
        self.assertEqual(P.problems(manifests), [])
        self.rule("`wiring` is for a hook piece only", wiring=[self.GOOD])
        for value in ([], 3, [3], {}):
            with self.subTest(value=value):
                self.rule("`wiring` must be", kind="hook", wiring=value)

    def test_the_fields_of_a_wiring(self):
        for field in ("event", "order", "guarded"):
            self.hook("wiring 1", f"missing required field `{field}`", drop=field)
        for field, value in (("event", 3), ("order", True), ("order", 0), ("guarded", 1), ("matcher", ""),
                             ("timeout", True), ("timeout", 0), ("list", "other"), ("list", [])):
            with self.subTest(field=field, value=value):
                self.hook("wiring 1", f"`{field}` must be", **{field: value})
        self.hook("wiring 1", "unknown field(s) crash", crash="block")

    def test_an_order_taken_twice_in_an_event_of_one_side(self):
        manifests = _manifests()
        digest = next(p for p in manifests[CORE]["piece"] if p["name"] == "role_digest")
        digest["wiring"][1]["order"] = 3
        self.one(manifests, CORE, "role_digest", "`order` in SessionStart is taken")

    def test_each_list_of_a_side_counts_its_own_order(self):
        manifests = _manifests()
        manifests[OPERATOR]["piece"] = [
            {**RULE, "kind": "hook", "wiring": [self.GOOD, {**self.GOOD, "list": "repo"}]}]
        self.assertEqual(P.problems(manifests), [])
        self.rule("`order` in Stop is taken", kind="hook", wiring=[{**self.GOOD, "list": "lane"}, self.GOOD])

    def test_the_other_side_may_use_the_same_order(self):
        manifests = _manifests()
        manifests[OPERATOR]["piece"] = [
            {**RULE, "kind": "hook", "wiring": [{**self.GOOD, "event": "UserPromptSubmit"}]}]
        self.assertEqual(P.problems(manifests), [])


class Manifest(Case):
    def test_an_empty_core_manifest_is_refused_and_an_empty_operator_one_is_not(self):
        manifests = _manifests()
        manifests[OPERATOR]["piece"] = []
        self.assertEqual(P.problems(manifests), [])
        manifests[CORE]["piece"] = []
        self.one(manifests, CORE, "no pieces")

    def test_the_top_level(self):
        for field, value in (("schema", True), ("schema", 2), ("side", "other"), ("side", 3), ("piece", {}),
                             ("piece", [3]), ("retired", {}), ("not_piece", {}), ("owner", "x")):
            with self.subTest(field=field, value=value):
                manifests = _manifests()
                manifests[OPERATOR][field] = value
                if field == "side":
                    manifests[OPERATOR]["piece"] = [RULE]
                self.one(manifests, OPERATOR, field)

    def test_a_missing_piece_list(self):
        manifests = _manifests()
        del manifests[OPERATOR]["piece"]
        self.one(manifests, OPERATOR, "`piece` must be")

    def test_the_fields_of_a_not_piece(self):
        for entry, want in (({"files": "x"}, "`reason`"), ({"reason": "x"}, "`files`"),
                            ({"files": "x", "reason": " "}, "`reason` must be"),
                            ({"files": "x", "reason": "y", "why": "z"}, "unknown field(s) why")):
            with self.subTest(entry=entry):
                manifests = _manifests()
                manifests[OPERATOR]["not_piece"] = [entry]
                self.one(manifests, OPERATOR, "not_piece 1", want)

    def test_the_fields_of_a_retired_entry(self):
        for text, want in (('name = "x"', "`date`"), ("date = 2026-12-26", "`name`"),
                           ('name = "x"\ndate = "soon"', "`date` must be"),
                           ('name = "x"\ndate = 2026-12-26\napproval = "yes"', "`approval` must be"),
                           ('name = "x"\ndate = 2026-12-26\nwhy = "y"', "unknown field(s) why")):
            with self.subTest(text=text):
                manifests = _manifests()
                manifests[CORE]["retired"] = [tomllib.loads(text)]
                self.one(manifests, CORE, want)
        manifests = _manifests()
        manifests[CORE]["retired"] = [tomllib.loads(
            'name = "x"\ndate = 2026-12-26\napproval = "harmonic-forge#1 comment 2"')]
        self.assertEqual(P.problems(manifests), [])


    def test_a_retired_hooks_script_must_exist(self):
        for file, want in (("tools/hooks/remind_gate_readiness_sweep.py", None),
                           ("tools/hooks/no_such_hook.py", "no_such_hook.py"), ("../x", "../x")):
            with self.subTest(file=file):
                manifests = _manifests()
                manifests[CORE]["retired"] = [{**tomllib.loads('name = "x"\ndate = 2026-12-26'), "file": file}]
                if want:
                    self.one(manifests, CORE, want)
                else:
                    self.assertEqual(P.problems(manifests), [])


class Module(Case):
    """Acceptance 4: a module manifest in the same format, with three versions."""

    def setUp(self):
        self.data = tomllib.loads(MODULE)

    def all(self) -> dict[str, dict]:
        return {**_manifests(), "sample.toml": self.data}

    def test_a_module_manifest_with_versions_validates(self):
        self.assertEqual(P.problems(self.all()), [])

    def test_a_module_needs_every_version(self):
        for field in ("module", "forge_min", "data"):
            self.data = tomllib.loads(MODULE)
            del self.data["versions"][field]
            self.one(self.all(), "sample.toml", "versions", f"`{field}`")
        for value in (None, 3):
            self.data["versions"] = value
            self.one(self.all(), "sample.toml", "[versions]")
        del self.data["versions"]
        self.one(self.all(), "sample.toml", "[versions]")

    def test_the_other_two_sides_have_no_versions(self):
        for file in (CORE, OPERATOR):
            manifests = _manifests()
            manifests[file]["versions"] = self.data["versions"]
            self.one(manifests, file, "[versions]")


class Command(unittest.TestCase):
    def run_on(self, *contents: bytes | None) -> tuple[int, list[str]]:
        """`validate` over files with these contents (None: no file)."""
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for number, content in enumerate(contents):
                paths.append(Path(tmp) / f"m{number}.toml")
                if content is not None:
                    paths[-1].write_bytes(content)
            err = io.StringIO()
            with mock.patch.object(P, "MANIFESTS", tuple(paths)), contextlib.redirect_stderr(err):
                code = P.main(["validate"])
            return code, err.getvalue().splitlines()

    def test_the_shipped_files_exit_0(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(P.main(["validate"]), 0)

    def test_a_file_that_cannot_be_read_is_one_line(self):
        for content in (None, b"schema = ", b'side = "\xff"', b"schema = " + b"9" * 5000,
                        b"x = " + b"[" * 100000):
            with self.subTest(content=str(content)[:20]):
                code, lines = self.run_on(content)
                self.assertEqual((code, len(lines)), (1, 1), lines)
                self.assertIn("m0.toml: cannot read", lines[0])

    def test_every_problem_in_both_files_is_reported(self):
        code, lines = self.run_on(b"schema = ", MODULE.replace('"optional"', '"high"').encode())
        self.assertEqual((code, len(lines)), (1, 2), lines)
        self.assertIn("m0.toml", lines[0])
        self.assertIn("m1.toml: sample-rule: `level`", lines[1])

    def test_an_undeclared_file_and_a_total_that_is_passed_fail_the_command(self):
        core, operator = (path.read_bytes() for path in P.MANIFESTS)
        stub = b'[[not_piece]]\nfiles = "skills/_stub"\nreason = "a test skill"\n'
        self.assertEqual(core.count(stub), 1)
        code, lines = self.run_on(core.replace(stub, b""), operator)
        self.assertEqual((code, len(lines)), (1, 1), lines)
        self.assertIn("skills/_stub: undeclared", lines[0])
        code, lines = self.run_on(core, operator.replace(b"max_chars = 700", b"max_chars = 5000"))
        self.assertEqual((code, len(lines)), (1, 2), lines)
        self.assertIn("start text for a lane session", lines[0])

    def test_a_projects_file_that_cannot_be_used_is_one_line(self):
        for text in (None, "[project]\nname = 'x'\n", "x ="):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                if text is not None:
                    (Path(tmp) / "projects.toml").write_text(text, encoding="utf-8")
                found = P.problems({}, Path(tmp))
                self.assertEqual(len(found), 1, found)
                self.assertIn("projects.toml", found[0])


if __name__ == "__main__":
    unittest.main()
