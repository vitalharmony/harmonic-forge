#!/usr/bin/env python3
"""The piece manifests (harmonic-forge#2217): what validates and what is refused."""
from __future__ import annotations

import contextlib
import copy
import io
import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import pieces as P  # noqa: E402

CORE, OPERATOR = "pieces.core.toml", "pieces.operator.toml"
#: The two hooks piece 3a delivers.
DELIVERED = ("tools/hooks/expand_lane_shorthand.py", "tools/hooks/role_digest.py")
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

    def test_the_entries_match_the_live_wiring_of_each_delivered_hook(self):
        live: dict[str, list] = {}
        forms = {}
        for file in DELIVERED:
            forms[f'python3 "@FORGE_ROOT@/{file}"'] = (file, False)
            forms[f'f="@FORGE_ROOT@/{file}"; [ -f "$f" ] && python3 "$f" || true'] = (file, True)
        hooks = json.loads((P.FORGE_ROOT / "tools/lane/lane_hooks.json").read_text(encoding="utf-8"))["hooks"]
        for event, blocks in hooks.items():
            handlers = [(block, handler) for block in blocks for handler in block["hooks"]]
            for order, (block, handler) in enumerate(handlers, 1):
                if any(file in handler["command"] for file in DELIVERED):
                    live.setdefault(event, []).append(
                        (order, block.get("matcher"), handler.get("timeout"), *forms[handler["command"]]))
        declared: dict[str, list] = {}
        wirings = [(w, p["file"]) for p in _manifests()[CORE]["piece"] if p["file"] in DELIVERED
                   for w in p.get("wiring", [])]
        for wiring, file in sorted(wirings, key=lambda pair: pair[0]["order"]):
            declared.setdefault(wiring["event"], []).append(
                (wiring["order"], wiring.get("matcher"), wiring.get("timeout"), file, wiring["guarded"]))
        self.assertEqual(sum(map(len, live.values())), 3)
        self.assertEqual(declared, live)

    def test_the_start_text_has_an_entry(self):
        entry = next(p for p in _manifests()[CORE]["piece"] if p["kind"] == "start-text")
        self.assertEqual((entry["file"], entry["max_chars"]), ("tools/hooks/role_digest.py", 10000))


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
                ("name", "Bad Name"), ("name", 3), ("kind", "permission"), ("kind", []), ("level", "high"),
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
        self.rule("a hook piece needs `wiring`", kind="hook")
        self.rule("`wiring` is for a hook piece only", wiring=[self.GOOD])
        for value in ([], 3, [3], {}):
            with self.subTest(value=value):
                self.rule("`wiring` must be", kind="hook", wiring=value)

    def test_the_fields_of_a_wiring(self):
        for field in ("event", "order", "guarded"):
            self.hook("wiring 1", f"missing required field `{field}`", drop=field)
        for field, value in (("event", 3), ("order", True), ("order", 0), ("guarded", 1), ("matcher", ""),
                             ("timeout", True), ("timeout", 0)):
            with self.subTest(field=field, value=value):
                self.hook("wiring 1", f"`{field}` must be", **{field: value})
        self.hook("wiring 1", "unknown field(s) crash", crash="block")

    def test_an_order_taken_twice_in_an_event_of_one_side(self):
        manifests = _manifests()
        manifests[CORE]["piece"][1]["wiring"][1]["order"] = 3
        self.one(manifests, CORE, "role_digest", "`order` in SessionStart is taken")

    def test_the_other_side_may_use_the_same_order(self):
        manifests = _manifests()
        manifests[OPERATOR]["piece"] = [
            {**RULE, "kind": "hook", "wiring": [{**self.GOOD, "event": "UserPromptSubmit"}]}]
        self.assertEqual(P.problems(manifests), [])


class Manifest(Case):
    def test_an_empty_core_manifest_is_refused_and_an_empty_operator_one_is_not(self):
        manifests = _manifests()
        self.assertEqual(manifests[OPERATOR]["piece"], [])
        manifests[CORE]["piece"] = []
        self.one(manifests, CORE, "no pieces")

    def test_the_top_level(self):
        for field, value in (("schema", True), ("schema", 2), ("side", "other"), ("side", 3), ("piece", {}),
                             ("piece", [3]), ("retired", {}), ("owner", "x")):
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

    def test_the_fields_of_a_retired_entry(self):
        for text, want in (('name = "x"', "`date`"), ("date = 2026-12-26", "`name`"),
                           ('name = "x"\ndate = "soon"', "`date` must be"),
                           ('name = "x"\ndate = 2026-12-26\nwhy = "y"', "unknown field(s) why")):
            with self.subTest(text=text):
                manifests = _manifests()
                manifests[CORE]["retired"] = [tomllib.loads(text)]
                self.one(manifests, CORE, want)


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
