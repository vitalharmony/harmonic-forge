#!/usr/bin/env python3
"""Tests for REST-first board access (harmonic-forge#2055).

One fake board answers `gh` at the `subprocess.run` level and can refuse either
API: "GraphQL refused" is exit 1 for every `gh project` and `gh api graphql`
call, "REST refused" is exit 1 with `"status": "403"` for every `projectsV2`
call. The tools' own code runs unpatched above it.
"""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import board_fields  # noqa: E402
import board_rest  # noqa: E402
import gh_issue  # noqa: E402
import item_list_cache  # noqa: E402
import l1_post  # noqa: E402

VH, REPO, ISSUE = "vitalharmony", "vitalharmony/harmonic-forge", 7
BOARD = f"users/{VH}/projectsV2/3"
URL = f"https://github.com/{REPO}/issues/{ISSUE}"

#: name -> (GraphQL id, REST id, REST data type, {option name: option id})
FIELDS = {
    "Title": ("G_TITLE", 1, "title", {}),
    "Status": ("G_STATUS", 2, "single_select", {"Todo": "o_todo"}),
    "Path": ("G_PATH", 3, "single_select", {"1": "o_1", "2": "o_2", "3": "o_3"}),
    "Tier": ("G_TIER", 4, "single_select", {"fast": "o_fast", "standard": "o_std", "deep": "o_deep"}),
    "Theme": ("G_THEME", 5, "single_select", {"Tooling": "o_tool"}),
    "Venture": ("G_VENTURE", 6, "single_select", {"Platform": "o_plat"}),
    "Sequence": ("G_SEQ", 8, "number", {}),
}


def _done(payload="", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    stdout = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def _after(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


class FakeBoard:
    def __init__(self, rest: bool = True, graphql: bool = True, on_board: bool = True,
                 listed: bool = True) -> None:
        self.rest, self.graphql, self.on_board, self.listed = rest, graphql, on_board, listed
        self.values: dict[str, object] = {}
        self.calls: list[list[str]] = []
        self.data_types = {name: spec[2] for name, spec in FIELDS.items()}
        self.bodies: list[dict] = []
        self.refuse = ""  # one kind of REST call to refuse: "PATCH", or "values" (the re-read)
        self.unlisted: set[str] = set()  # fields the REST list leaves out
        self.optionless: set[str] = set()  # fields the REST list gives no `options`

    # -- the runner ---------------------------------------------------------
    def __call__(self, cmd, *args, **kwargs):
        cmd = list(cmd)
        self.calls.append(cmd)
        if any("/projectsV2/" in arg for arg in cmd):
            kind = "PATCH" if "PATCH" in cmd else "values" if "?fields=" in cmd[-1] else "other"
            return self._rest(cmd) if self.rest and kind != self.refuse else self._refused(cmd)
        if cmd[1] == "project" or cmd[1:3] == ["api", "graphql"]:
            return self._graphql(cmd) if self.graphql else _done(returncode=1, stderr="rate limited")
        raise AssertionError(f"unexpected call: {cmd}")

    @staticmethod
    def _refused(cmd):
        error = {"message": "refused", "status": "403"}
        return _done([error] if "--slurp" in cmd else error, 1, "gh: refused (HTTP 403)")

    def _rest(self, cmd):
        path = next(arg for arg in cmd if "/projectsV2/" in arg)
        if path.split("?")[0] not in (f"{BOARD}/fields", f"{BOARD}/items", f"{BOARD}/items/99"):
            raise AssertionError(f"wrong REST address: {path}")
        if "/fields?" in path:
            return _done([[{"id": rid, "node_id": gid, "name": name, "data_type": self.data_types[name],
                            **({"options": [{"id": oid, "name": {"raw": o, "html": o}}
                                            for o, oid in options.items()]}
                               if options and name not in self.optionless else {})}
                           for name, (gid, rid, _type, options) in FIELDS.items()
                           if name not in self.unlisted]])
        if "POST" in cmd:
            if cmd[cmd.index(path):] != [f"{BOARD}/items", "-f", "type=Issue", "-f", f"owner={VH}",
                                         "-f", "repo=harmonic-forge", "-F", f"number={ISSUE}"]:
                raise AssertionError(f"wrong add: {cmd}")
            if self.on_board:
                return _done({"message": "Content already exists in this project", "status": "422"}, 1)
            self.on_board = True
            return _done({"id": 99, "node_id": "IT_7"})
        if "PATCH" in cmd:
            if path != f"{BOARD}/items/99":
                raise AssertionError(f"wrong REST address: {path}")
            body = json.loads(Path(_after(cmd, "--input")).read_text(encoding="utf-8"))
            self.bodies.append(body)
            for write in body["fields"]:
                name = next(n for n, spec in FIELDS.items() if spec[1] == write["id"])
                self.values[name] = next((o for o, oid in FIELDS[name][3].items()
                                          if oid == write["value"]), write["value"])
            return _done({"id": 99, "node_id": "IT_7"})
        if "/items?" in path:
            other = {"id": 1, "node_id": "IT_X", "content": {"html_url": URL + "1"}}
            mine = {"id": 99, "node_id": "IT_7", "content": {"html_url": URL}}
            return _done([[other, {"id": 2, "content": None}],
                          [mine] if self.on_board and self.listed else []])
        wanted = {int(i) for i in path.split("fields=")[1].split(",")}
        return _done({"id": 99, "node_id": "IT_7", "fields": [
            {"id": rid, "name": name, "data_type": dt, "value": self._rest_value(name)}
            for name, (_g, rid, dt, _o) in FIELDS.items() if rid in wanted]})

    def _rest_value(self, name):
        value = self.values.get(name)
        options = FIELDS[name][3]
        return {"id": options[value], "name": {"raw": value, "html": value}} if value in options else value

    def _graphql(self, cmd):
        if cmd[1:3] == ["project", "view"]:
            if cmd[3] != ("3" if _after(cmd, "--owner") == VH else "1"):
                raise AssertionError(f"wrong board: {cmd}")
            return _done({"id": "PROJ"})
        if cmd[1:3] == ["project", "field-list"]:
            return _done({"fields": [{"id": gid, "name": name, "options": [
                {"id": oid, "name": o} for o, oid in options.items()]}
                for name, (gid, _r, _t, options) in FIELDS.items()]})
        if cmd[1:3] == ["project", "item-add"]:
            return _done({"id": "IT_7"})
        if cmd[1:3] == ["project", "item-edit"]:
            if (_after(cmd, "--project-id"), _after(cmd, "--id")) != ("PROJ", "IT_7"):
                raise AssertionError(f"wrong item or project: {cmd}")
            name = next(n for n, spec in FIELDS.items() if spec[0] == _after(cmd, "--field-id"))
            self.values[name] = (float(_after(cmd, "--number")) if "--number" in cmd else next(
                o for o, oid in FIELDS[name][3].items()
                if oid == _after(cmd, "--single-select-option-id")))
            return _done()
        if any(board_fields._SEQUENCE_FIELD_QUERY in arg for arg in cmd):
            return _done({"data": {"repositoryOwner": {"projectV2": {"field": {
                "id": "G_SEQ", "name": "Sequence", "dataType": "NUMBER"}}}}})
        node = {"id": "IT_7", "project": {"number": 3, "owner": {"login": VH}},
                "value": {"number": self.values.get("Sequence")}}
        issue = {"projectItems": {"nodes": [node] if self.on_board else []}}
        return _done({"data": {"repository": {"issue": issue, "i0": issue}}})

    # -- item_list_cache's per-issue GraphQL read ---------------------------
    def fetch_issue_field(self, repo, issue, number, field="Tier", **kwargs):
        self.calls.append(["fetch_issue_field", field])
        if not self.graphql:
            raise item_list_cache.GhItemListError("rate limited")
        value = self.values.get(field)
        return None if value is None else str(value)

    # -- what was called ----------------------------------------------------
    def rest_calls(self) -> list[list[str]]:
        return [c for c in self.calls if any("/projectsV2/" in arg for arg in c)]

    def graphql_calls(self) -> list[list[str]]:
        return [c for c in self.calls if c not in self.rest_calls()]

    def views(self) -> int:
        return sum(c[1:3] == ["project", "view"] for c in self.calls)


def short_lists(*names: str):
    """A board per way its REST list can leave out what a caller needs."""
    for name in names:
        for attribute in ("unlisted", "optionless"):
            yield f"{name} {attribute}", attribute, {name}
    yield "all unlisted", "unlisted", set(names)


class _Case(unittest.TestCase):
    @contextlib.contextmanager
    def using(self, board: FakeBoard):
        self.out, self.err = io.StringIO(), io.StringIO()
        with mock.patch("subprocess.run", board), \
                mock.patch.dict("os.environ", {"LANE": ""}), \
                mock.patch.object(item_list_cache, "fetch_issue_field", board.fetch_issue_field), \
                contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            yield board

    def fallback_lines(self) -> int:
        return self.err.getvalue().count("[board-rest]")


class Module(_Case):
    def run_with(self, *results):
        answers = iter(results)
        seen = []

        def run(cmd, owner):
            seen.append((cmd, owner))
            return next(answers)
        return run, seen

    def test_fields_carry_both_ids_and_plain_option_names(self):
        board = FakeBoard()
        with self.using(board):
            fields = board_rest.fields(lambda cmd, owner: board(cmd), VH, "3", ["Tier"])
        tier = next(f for f in fields if f["name"] == "Tier")
        self.assertEqual((tier["id"], tier["rest_id"], tier["data_type"]), ("G_TIER", 4, "single_select"))
        self.assertIn({"id": "o_deep", "name": "deep"}, tier["options"])

    def test_a_refusal_carries_the_exit_status_and_the_http_status(self):
        for payload in ([{"status": "403"}], {"status": "403"}):
            run, _ = self.run_with(_done(payload, 1))
            with self.subTest(payload=payload), self.assertRaises(board_rest.RestUnavailable) as raised:
                board_rest.fields(run, VH, "3", ())
            self.assertEqual((raised.exception.returncode, raised.exception.status), (1, "403"))

    def test_an_answer_in_an_unknown_shape_is_unavailable(self):
        """Exit 0 is not enough: none of these may read as an empty board."""
        good = {"id": 1, "node_id": "G", "name": "Tier", "data_type": "text"}
        for payload in ("", "not json", {}, [], [[]], [{}], [[1]], [[{**good, "id": "1"}]],
                        [[{**good, "node_id": None}]], [[{**good, "options": [{"id": "x"}]}]],
                        [[{**good, "options": 7}]], [[{**good, "options": 0}]]):
            run, _ = self.run_with(_done(payload))
            with self.subTest(payload=payload), self.assertRaises(board_rest.RestUnavailable):
                board_rest.fields(run, VH, "3", ())

    def test_the_item_is_matched_on_its_whole_url_ignoring_case(self):
        board = FakeBoard()
        item = board_rest.find_item(lambda cmd, owner: board(cmd), VH, "3", REPO.upper(), ISSUE)
        self.assertEqual((item.rest_id, item.node_id), (99, "IT_7"))
        self.assertIn("q=repo%3AVITALHARMONY%2FHARMONIC-FORGE%20is%3Aopen", board.calls[0][-1])

    def test_value_shapes(self):
        item = board_rest.Item(VH, "3", 99, "IT_7")
        field = {"name": "F", "rest_id": 4}
        for value, expected in ((None, None), ("text", "text"), ({"raw": "t", "html": "t"}, "t"),
                                ({"id": "o", "name": {"raw": "deep"}}, "deep"), (1200, "1200"),
                                (1200.0, "1200"), (1.5, "1.5")):
            run, _ = self.run_with(_done({"fields": [{"id": 4, "value": value}]}))
            with self.subTest(value=value):
                self.assertEqual(board_rest.values(run, item, [field]), {"F": expected})

    def test_a_value_that_cannot_be_read_is_never_unset(self):
        item = board_rest.Item(VH, "3", 99, "IT_7")
        for entry in ({"id": 5, "value": "x"}, {"id": [4], "value": "x"}, {"id": 4},
                      {"id": 4, "value": True},
                      {"id": 4, "value": {"title": "x"}}, {"id": 4, "value": {"name": {}}}):
            run, _ = self.run_with(_done({"fields": [entry]}))
            with self.subTest(entry=entry), self.assertRaises(board_rest.RestUnavailable):
                board_rest.values(run, item, [{"name": "F", "rest_id": 4}])

    def test_every_call_passes_the_board_owner(self):
        board, owners = FakeBoard(on_board=False), []

        def run(cmd, owner):
            owners.append(owner)
            return board(cmd)
        item = board_rest.add_issue(run, VH, "3", REPO, ISSUE)
        tier = next(f for f in board_rest.fields(run, VH, "3", ()) if f["name"] == "Tier")
        board_rest.set_field(run, item, tier, "o_deep")
        board_rest.values(run, item, [tier])
        board_rest.find_item(run, VH, "3", REPO, ISSUE)
        self.assertEqual(owners, [VH] * 5)

    def test_a_write_answered_for_another_item_is_unavailable(self):
        for payload in ({"id": 1}, {}, []):
            run, _ = self.run_with(_done(payload))
            with self.subTest(payload=payload), self.assertRaises(board_rest.RestUnavailable):
                board_rest.set_field(run, board_rest.Item(VH, "3", 99, "IT_7"),
                                     {"name": "Tier", "rest_id": 4}, "o_deep")

    def test_a_number_is_sent_as_a_number(self):
        board = FakeBoard()
        for value, sent in ((1200.0, "1200"), (1.5, "1.5")):
            board_rest.set_field(lambda cmd, owner: board(cmd), board_rest.Item(VH, "3", 99, "IT_7"),
                                 {"name": "Sequence", "rest_id": 8}, value)
            self.assertEqual(json.dumps(board.bodies[-1]["fields"][0]["value"]), sent)


class Handoff(_Case):
    """`l1_post`'s reads (AC2, AC4)."""

    def read(self, board):
        board.values = {"Tier": "Deep", "Theme": "Tooling"}
        with self.using(board):
            return (l1_post.board_field_names(VH, "3"),
                    l1_post.resolve_board_tier(REPO, VH, "3", ISSUE),
                    l1_post.read_board_fields(REPO, VH, "3", ISSUE, ["Theme", "Venture"]))

    def setUp(self):
        # "Deep" has no option: the reads must carry a value, not match one.
        patcher = mock.patch.dict(FIELDS, {"Tier": ("G_TIER", 4, "single_select", {"Deep": "o_deep"})})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.expected = (set(FIELDS), "deep", {"Theme": "Tooling", "Venture": None})

    def test_graphql_refused_reads_over_rest(self):
        board = FakeBoard(graphql=False)
        self.assertEqual(self.read(board), self.expected)
        self.assertEqual((board.graphql_calls(), self.fallback_lines()), ([], 0))

    def test_rest_refused_falls_back_to_graphql_and_says_so(self):
        self.assertEqual(self.read(FakeBoard(rest=False)), self.expected)
        self.assertEqual(self.fallback_lines(), 3)
        self.assertIn("exit 1, HTTP 403; using GraphQL", self.err.getvalue())

    def test_an_issue_missing_from_the_list_goes_to_graphql_not_unset(self):
        self.assertEqual(self.read(FakeBoard(listed=False)), self.expected)

    def test_a_field_the_rest_list_lacks_goes_to_graphql(self):
        board = FakeBoard()
        with self.using(board):
            l1_post.read_board_fields(REPO, VH, "3", ISSUE, ["Tier", "Nope"])
        self.assertIn(["fetch_issue_field", "Nope"], board.calls)

    def test_a_gated_field_the_rest_list_lacks_is_still_gated(self):
        """A short REST list must not read as a board without the field."""
        for label, attribute, names in short_lists(*l1_post.BOARD_FIELDS_REQUIRED):
            for graphql in (True, False):
                board = FakeBoard(graphql=graphql)
                setattr(board, attribute, names)
                with self.subTest(label, graphql=graphql), self.using(board), mock.patch.object(
                        l1_post, "resolve_project_board", return_value=(VH, "3")):
                    if graphql:
                        self.assertEqual(l1_post.board_field_names(VH, "3"), set(FIELDS))
                        self.assertEqual(self.fallback_lines(), 1)
                    with self.assertRaises(SystemExit):
                        l1_post.validate_board_fields_set(REPO, ISSUE)

    def test_both_refused_fails_the_post(self):
        with self.using(FakeBoard(rest=False, graphql=False)):
            with self.assertRaises(SystemExit):
                l1_post.board_field_names(VH, "3")
            with self.assertRaises(SystemExit):
                l1_post.resolve_board_tier(REPO, VH, "3", ISSUE)

    def test_another_accounts_board_makes_no_rest_call(self):
        for owner in ("harmonicarchitect", "LeasePAL-ML"):
            board = FakeBoard()
            with self.subTest(owner=owner), self.using(board):
                l1_post.board_field_names(owner, "1")
                l1_post.read_board_fields(f"{owner}/x", owner, "1", ISSUE, ["Tier"])
                gh_issue.filing_board_field_errors(owner, "1", {})
                gh_issue.add_to_board(URL, owner, "1", "deep")
                board_fields._rest_item(REPO, ISSUE, owner, "1")
                self.assertEqual(board.rest_calls(), [])
                self.assertTrue(board.graphql_calls())


class Filing(_Case):
    """`gh_issue.py` (AC3, AC4)."""

    WANTED = {"Path": "2", "Status": "Todo", "Tier": "deep", "Theme": "Tooling", "Venture": "Platform"}

    def file(self, board):
        with self.using(board):
            errors = gh_issue.filing_board_field_errors(
                VH, "3", {"tier": "deep", "theme": "Tooling", "venture": "Platform"})
            return errors, gh_issue.add_to_board(URL, VH, "3", "deep", "Tooling", "Platform", "2")

    def test_graphql_refused_adds_the_issue_and_sets_its_fields(self):
        board = FakeBoard(graphql=False, on_board=False)
        self.assertEqual(self.file(board), ([], True))
        self.assertEqual((board.values, board.on_board), (self.WANTED, True))
        self.assertEqual((board.graphql_calls(), self.fallback_lines()), ([], 0))

    def test_graphql_refused_uses_the_item_another_writer_added(self):
        board = FakeBoard(graphql=False, on_board=True)
        self.assertEqual(self.file(board), ([], True))
        self.assertEqual(board.values, self.WANTED)
        self.assertIn("Already on board #3", self.out.getvalue())

    def test_rest_refused_falls_back_to_graphql(self):
        board = FakeBoard(rest=False, on_board=False)
        self.assertEqual(self.file(board), ([], True))
        self.assertEqual((board.values, board.views()), (self.WANTED, 1))

    def test_a_refused_write_after_a_rest_read_falls_back(self):
        board = FakeBoard(on_board=False)
        board.refuse = "PATCH"
        self.assertEqual(self.file(board), ([], True))
        self.assertEqual((board.values, board.views()), (self.WANTED, 1))

    def test_a_field_the_rest_list_lacks_is_still_required_and_written(self):
        for label, attribute, names in short_lists(*self.WANTED):
            board = FakeBoard(on_board=False)
            setattr(board, attribute, names)
            with self.subTest(label):
                with self.using(board):
                    self.assertEqual(len(gh_issue.filing_board_field_errors(VH, "3", {})), 3)
                self.assertEqual(self.file(board), ([], True))
                self.assertEqual(board.values, self.WANTED)

    def test_a_bad_option_still_refuses_the_filing_over_rest(self):
        with self.using(FakeBoard(graphql=False)):
            errors = gh_issue.filing_board_field_errors(VH, "3", {"tier": "huge", "theme": "Tooling"})
        self.assertEqual(len(errors), 2, errors)

    def test_a_write_rest_refuses_resolves_the_project_id_and_writes(self):
        board = FakeBoard()
        with self.using(board):
            ctx = gh_issue._fetch_project_context(VH, "3", ["Tier", "Theme"])
            board.rest = False
            item = board_rest.Item(VH, "3", 99, "IT_7")
            for name, value in (("Tier", "deep"), ("Theme", "Tooling")):
                self.assertTrue(gh_issue._set_single_select(
                    "IT_7", ctx["project_id"], ctx["fields"], name, value, owner=VH, rest_item=item,
                    resolve_project_id=ctx["resolve_project_id"]))
        self.assertEqual((board.values, board.views()), ({"Tier": "deep", "Theme": "Tooling"}, 1))

    def test_with_both_refused_no_unusable_repair_command_is_printed(self):
        board = FakeBoard()
        with self.using(board):
            ctx = gh_issue._fetch_project_context(VH, "3", ["Tier", "Theme"])
            board.rest = board.graphql = False
            item = board_rest.Item(VH, "3", 99, "IT_7")
            rest = {"owner": VH, "rest_item": item, "resolve_project_id": ctx["resolve_project_id"]}
            self.assertFalse(gh_issue._set_single_select("IT_7", None, ctx["fields"], "Tier", "deep", **rest))
            sequence = next(f for f in ctx["fields"] if f["name"] == "Sequence")
            self.assertFalse(board_fields._set_number("IT_7", None, sequence, 5.0, **rest))
        self.assertEqual(board.views(), 1)
        self.assertNotIn("item-edit", self.err.getvalue())


class SetAndOrder(_Case):
    """`board_fields.py` (AC3, AC4)."""

    def main(self, board, *argv):
        with self.using(board):
            return board_fields.main([*argv[:1], "--repo", REPO, *argv[1:]])

    def set(self, board):
        return self.main(board, "set", "--issue", str(ISSUE), "--tier", "deep", "--sequence", "1.5")

    def test_graphql_refused_sets_and_verifies_over_rest(self):
        board = FakeBoard(graphql=False)
        self.assertEqual(self.set(board), 0, "set must succeed on REST alone")
        self.assertEqual(board.values, {"Tier": "deep", "Sequence": 1.5})
        self.assertEqual((board.graphql_calls(), self.fallback_lines()), ([], 0))
        self.assertIn("verified Sequence = 1.5", self.out.getvalue())

    def test_rest_refused_falls_back_to_graphql(self):
        board = FakeBoard(rest=False)
        self.assertEqual(self.set(board), 0, self.err)
        self.assertEqual(board.values, {"Tier": "deep", "Sequence": 1.5})

    def test_a_refused_write_or_reread_after_a_rest_read_falls_back(self):
        for kind, views in (("PATCH", 1), ("values", 0)):
            board = FakeBoard()
            board.refuse = kind
            with self.subTest(kind=kind):
                self.assertEqual(self.set(board), 0, self.err)
                self.assertEqual((board.values, board.views()),
                                 ({"Tier": "deep", "Sequence": 1.5}, views))
                self.assertTrue(self.fallback_lines())

    def test_a_field_the_rest_list_lacks_is_still_set(self):
        for label, attribute, names in short_lists("Tier"):
            board = FakeBoard()
            setattr(board, attribute, names)
            with self.subTest(label):
                self.assertEqual(self.set(board), 0, self.err)
                self.assertEqual(board.values, {"Tier": "deep", "Sequence": 1.5})

    def test_a_sequence_the_rest_list_lacks_is_settled_by_graphql(self):
        for argv, values in ((("set", "--issue", str(ISSUE), "--sequence", "1.5"), {"Sequence": 1.5}),
                             (("order", "--issues", str(ISSUE)), {"Sequence": 100.0})):
            board = FakeBoard()
            board.unlisted = {"Sequence"}
            with self.subTest(argv[0]):
                self.assertEqual(self.main(board, *argv), 0, self.err)
                self.assertEqual(board.values, values)

    def test_a_reread_that_disagrees_fails(self):
        board = FakeBoard(graphql=False)
        with mock.patch.object(board_rest, "values", return_value={"Tier": "fast", "Sequence": "9"}):
            self.assertEqual(self.set(board), 1)

    def test_only_graphql_says_not_on_the_board(self):
        board = FakeBoard(on_board=False)
        self.assertEqual(self.set(board), 2)
        self.assertIn("is not on board", self.err.getvalue())
        self.assertEqual(self.set(FakeBoard(on_board=False, graphql=False)), 1)

    def test_a_sequence_that_is_not_a_number_field_refuses_over_rest(self):
        board = FakeBoard(graphql=False)
        board.data_types["Sequence"] = "text"
        self.assertEqual(self.set(board), 2)
        self.assertEqual(board.values, {})

    def test_order_writes_over_graphql_and_resolves_the_project_id_once(self):
        board = FakeBoard()
        self.assertEqual(self.main(board, "order", "--issues", str(ISSUE)), 0, self.err)
        self.assertEqual((board.values, board.views()), ({"Sequence": 100.0}, 1))
        self.assertEqual(board.bodies, [])

    def test_order_reads_the_project_id_only_before_a_write(self):
        board = FakeBoard()
        self.assertEqual(self.main(board, "order", "--issues", str(ISSUE), "--dry-run"), 0, self.err)
        self.assertEqual((board.values, board.views()), ({}, 0))
        board.values = {"Sequence": 100.0}
        self.assertEqual(self.main(board, "order", "--issues", str(ISSUE)), 0, self.err)
        self.assertEqual(board.views(), 0)
        self.assertIn("unchanged Sequence", self.out.getvalue())

    def test_order_without_a_project_id_writes_nothing(self):
        board = FakeBoard()
        with mock.patch.object(gh_issue, "_project_id", return_value=None) as read:
            self.assertEqual(self.main(board, "order", "--issues", str(ISSUE)), 1)
        self.assertEqual((read.call_count, board.values), (1, {}))
        self.assertIn("the project id could not be read", self.err.getvalue())


if __name__ == "__main__":
    unittest.main()
