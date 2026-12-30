"""harmonic-forge#989 AC3: `board_fields.py set`; harmonic-forge#1681: `set --sequence`
and `order`. Every gh call is stubbed."""

from __future__ import annotations

import contextlib
import io
import json
import shlex
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import board_fields
from test_gh_call_guard import setUpModule  # noqa: F401

FIELDS = [
    {"id": "F_STATUS", "name": "Status", "options": [{"id": "s1", "name": "Todo"}]},
    {"id": "F_TIER", "name": "Tier", "options": [
        {"id": "t1", "name": "fast"}, {"id": "t2", "name": "standard"}, {"id": "t3", "name": "deep"}]},
    {"id": "F_THEME", "name": "Theme", "options": [{"id": "h1", "name": "Ops"}]},
    {"id": "F_VENTURE", "name": "Venture", "options": [{"id": "v1", "name": "CymaGraph"}]},
]


def _done(stdout: str = "", returncode: int = 0, stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _items(*nodes) -> str:
    return json.dumps({"data": {"repository": {"issue": {"projectItems": {"nodes": list(nodes)}}}}})


def _node(item_id: str, number: int, owner: str) -> dict:
    return {"id": item_id, "project": {"number": number, "owner": {"login": owner}}}


def _sequence(data_type: str | None = "NUMBER") -> str:
    field = None if data_type is None else {"id": "F_SEQ", "name": "Sequence", "dataType": data_type}
    return json.dumps({"data": {"repositoryOwner": {"projectV2": {"field": field}}}})


class FakeGh:
    """Routes each gh argv to a canned response and records every call.

    `board` maps an issue number to its current Sequence on board
    vitalharmony#1 (None: on the board, no rank); an issue absent from it is
    not on the board. `item-edit --number` writes into it, so a re-read sees
    only what a real write stored."""

    def __init__(self, items: str | SimpleNamespace = None, edit_rc: int = 0,
                 sequence: str | None = None, board: dict | None = None,
                 batch_fail_on: int | None = None, edit_fail_items: tuple = ()) -> None:
        self.calls: list[list[str]] = []
        self.items = items if items is not None else _items(_node("ITEM", 1, "vitalharmony"))
        self.edit_rc = edit_rc
        self.sequence = sequence if sequence is not None else _sequence()
        self.board = dict(board or {})
        self.numbers: dict[str, float] = {}
        self.batch_calls = 0
        self.batch_fail_on = batch_fail_on
        self.edit_fail_items = edit_fail_items

    def _batch(self, cmd) -> SimpleNamespace:
        self.batch_calls += 1
        if self.batch_fail_on == self.batch_calls:
            return _done(returncode=1, stderr="quota")
        values = {a.split("=", 1)[0]: a.split("=", 1)[1] for a in cmd if "=" in a and a[:1] == "n"}
        repository = {}
        for key, value in values.items():
            issue = int(value)
            nodes = [] if issue not in self.board else [{
                "id": f"IT_{issue}", "project": {"number": 1, "owner": {"login": "vitalharmony"}},
                "value": {} if self.board[issue] is None else {"number": float(self.board[issue])}}]
            repository[f"i{key[1:]}"] = {"projectItems": {"nodes": nodes}}
        return _done(json.dumps({"data": {"repository": repository}}))

    def __call__(self, cmd, check=False, env=None):
        self.calls.append(list(cmd))
        if any("/projectsV2/" in arg for arg in cmd):  # REST refused: these tests cover the fallback
            return _done(json.dumps([{"status": "403"}]), returncode=1, stderr="gh: refused")
        if cmd[:3] == ["gh", "api", "graphql"]:
            if cmd[4] == f"query={board_fields._SEQUENCE_FIELD_QUERY}":
                return _done(self.sequence)
            if "i0: issue(" in cmd[4]:
                return self._batch(cmd)
            return self.items if isinstance(self.items, SimpleNamespace) else _done(self.items)
        if cmd[:3] == ["gh", "project", "view"]:
            return _done(json.dumps({"id": "PROJ"}))
        if cmd[:3] == ["gh", "project", "field-list"]:
            return _done(json.dumps({"fields": FIELDS}))
        if cmd[:3] == ["gh", "project", "item-edit"]:
            item = cmd[cmd.index("--id") + 1]
            if self.edit_rc or item in self.edit_fail_items:
                return _done(returncode=1, stderr="boom")
            if "--number" in cmd:
                value = float(cmd[cmd.index("--number") + 1])
                self.numbers[item] = value
                if item.startswith("IT_"):
                    self.board[int(item[3:])] = value
            return _done()
        raise AssertionError(f"unexpected gh call: {cmd}")

    def edited_field_ids(self) -> list[str]:
        return [c[c.index("--field-id") + 1] for c in self.calls if c[:3] == ["gh", "project", "item-edit"]]

    def number_writes(self) -> list[tuple[str, str]]:
        return [(c[c.index("--id") + 1], c[c.index("--number") + 1]) for c in self.calls
                if c[:3] == ["gh", "project", "item-edit"] and "--number" in c]


class _SetHarness(unittest.TestCase):
    def run_set(self, argv, gh=None, board=("vitalharmony", "1"), reread=None):
        gh = gh or FakeGh()
        stored = {}
        self.reads = []
        # The item the fake board holds is the one find_item was asked for:
        # the repo and issue on the command line, on the resolved board.
        written_repo = argv[argv.index("--repo") + 1] if "--repo" in argv else None
        written_issue = int(argv[argv.index("--issue") + 1]) if "--issue" in argv else None

        def fake_read(repo, issue, number, field, run, ttl, owner):
            self.reads.append((field, repo, int(issue), str(number)))
            self.assertEqual(ttl, 0)
            self.assertEqual(owner, board[0], "the re-read must name the resolved board owner")
            if reread:
                return reread(field)
            if (repo, int(issue), str(number)) != (written_repo, written_issue, board[1]):
                return None  # another issue's item: the write never reached it
            if field == "Sequence":
                value = gh.numbers.get("ITEM")
                return None if value is None else board_fields._fmt(value)
            return stored.get(field)

        def record_write(item_id, project_id, fields, name, value, **kwargs):
            ok = original(item_id, project_id, fields, name, value, **kwargs)
            if ok:
                stored[name] = value
            return ok

        original = board_fields.gh_issue._set_single_select
        err, out = io.StringIO(), io.StringIO()
        with patch.object(board_fields.gh_issue, "_run", gh), \
             patch.object(board_fields.gh_issue, "resolve_board_for_repo", return_value=board), \
             patch.object(board_fields.gh_issue, "_set_single_select", side_effect=record_write), \
             patch.object(board_fields.item_list_cache, "fetch_issue_field", side_effect=fake_read), \
             contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = board_fields.main(["set", *argv])
        return code, gh, err.getvalue() + out.getvalue()


class SetTests(_SetHarness):
    def test_writes_only_the_named_fields_and_never_status(self) -> None:
        code, gh, _ = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5", "--theme", "Ops"])
        self.assertEqual(code, 0)
        self.assertEqual(gh.edited_field_ids(), ["F_THEME"])

    def test_writes_all_three_and_verifies_each(self) -> None:
        code, gh, text = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5",
                                       "--tier", "deep", "--theme", "ops", "--venture", "CymaGraph"])
        self.assertEqual(code, 0)
        self.assertEqual(gh.edited_field_ids(), ["F_TIER", "F_THEME", "F_VENTURE"])
        for name in ("Tier", "Theme", "Venture"):
            self.assertIn(f"verified {name}", text)

    def test_a_reread_mismatch_exits_nonzero(self) -> None:
        """AC5's second kill check targets this: make the re-read always match and it passes."""
        code, _, text = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5", "--tier", "deep"],
                                     reread=lambda field: "fast")
        self.assertEqual(code, 1)
        self.assertIn("re-read as 'fast'", text)

    def test_an_unset_reread_exits_nonzero(self) -> None:
        code, _, _ = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5", "--tier", "deep"],
                                  reread=lambda field: None)
        self.assertEqual(code, 1)

    def test_a_failed_write_exits_nonzero(self) -> None:
        code, _, _ = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5", "--tier", "deep"],
                                  gh=FakeGh(edit_rc=1))
        self.assertEqual(code, 1)

    def test_an_unknown_option_names_the_valid_ones_and_writes_nothing(self) -> None:
        code, gh, text = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5",
                                       "--tier", "deep", "--theme", "Nope"])
        self.assertEqual(code, 2)
        self.assertIn("Valid options: Ops", text)
        self.assertEqual(gh.edited_field_ids(), [])

    def test_not_on_the_board_names_item_add(self) -> None:
        gh = FakeGh(items=_items(_node("OTHER", 3, "vitalharmony")))
        code, gh, text = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5", "--tier", "deep"],
                                      gh=gh)
        self.assertEqual(code, 2)
        self.assertIn("gh project item-add 1 --owner vitalharmony", text)
        self.assertEqual(gh.edited_field_ids(), [])

    def test_the_item_match_requires_the_owner_too(self) -> None:
        """Board number 1 under another account is a different board."""
        gh = FakeGh(items=_items(_node("ELSEWHERE", 1, "someone-else")))
        code, _, text = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5", "--tier", "deep"],
                                     gh=gh)
        self.assertEqual(code, 2)
        self.assertIn("item-add", text)

    def test_a_failed_item_query_is_never_not_on_board(self) -> None:
        for items in (_done(returncode=1, stderr="rate limited"),
                      _done(json.dumps({"errors": [{"message": "quota"}]})),
                      _done("not json")):
            with self.subTest(items=items):
                code, gh, text = self.run_set(
                    ["--repo", "vitalharmony/hrse", "--issue", "5", "--tier", "deep"], gh=FakeGh(items=items))
                self.assertEqual(code, 1)
                self.assertNotIn("item-add", text)
                self.assertEqual(gh.edited_field_ids(), [])

    def test_a_cross_owner_board_is_refused(self) -> None:
        """Operator ruling 2026-10-13: "refuse kenekted"."""
        code, gh, text = self.run_set(["--repo", "kenekted/kenekted-platform", "--issue", "5",
                                       "--tier", "deep"], board=("harmonicarchitect", "1"))
        self.assertEqual(code, 2)
        self.assertIn("Cross-owner boards are not supported", text)
        self.assertEqual(gh.calls, [])

    def test_nothing_to_set_is_refused(self) -> None:
        code, gh, _ = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5"])
        self.assertEqual(code, 2)
        self.assertEqual(gh.calls, [])


class SetSequenceTests(_SetHarness):
    """harmonic-forge#1681 AC1-AC3, AC6 for `set --sequence`."""

    def test_sequence_alone_writes_and_verifies_only_sequence(self) -> None:
        """AC1. Kill check 1: a `_set_number` that never runs leaves nothing to re-read."""
        code, gh, text = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5",
                                       "--sequence", "1200"])
        self.assertEqual(code, 0, text)
        self.assertIn("verified Sequence = 1200", text)
        self.assertEqual(gh.edited_field_ids(), ["F_SEQ"])
        self.assertEqual(gh.number_writes(), [("ITEM", "1200")])

    def test_the_sequence_reread_names_the_written_repo_and_issue(self) -> None:
        """Pass 1 survivor 1. Kill check 12 re-reads `args.issue + 1`: the
        fake board then holds nothing for that issue, and this pin fails."""
        code, gh, text = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5",
                                       "--sequence", "1200"])
        self.assertEqual(code, 0, text)
        lookup = next(c for c in gh.calls if c[:3] == ["gh", "api", "graphql"]
                      and c[4] == f"query={board_fields._ITEM_QUERY}")
        self.assertIn("number=5", lookup)
        self.assertEqual(self.reads, [("Sequence", "vitalharmony/hrse", 5, "1")])

    def test_a_fractional_rank_is_written_as_given(self) -> None:
        code, gh, text = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5",
                                       "--sequence", "150.5"])
        self.assertEqual(code, 0, text)
        self.assertEqual(gh.number_writes(), [("ITEM", "150.5")])

    def test_a_sequence_reread_mismatch_exits_nonzero(self) -> None:
        code, _, text = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5",
                                      "--sequence", "1200"], reread=lambda field: "1100")
        self.assertEqual(code, 1)
        self.assertIn("re-read as '1100'", text)

    def test_a_failed_sequence_write_exits_nonzero_with_the_repair_command(self) -> None:
        code, _, text = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5",
                                      "--sequence", "1200"], gh=FakeGh(edit_rc=1))
        self.assertEqual(code, 1)
        self.assertIn("gh project item-edit", text)

    def test_a_non_number_is_an_argparse_error_with_no_calls(self) -> None:
        """AC2."""
        for value in ("abc", "12x", "nan", "inf", "-inf", ""):
            with self.subTest(value=value):
                gh = FakeGh()
                with self.assertRaises(SystemExit) as raised:
                    self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5", "--sequence", value],
                                 gh=gh)
                self.assertEqual(raised.exception.code, 2)
                self.assertEqual(gh.calls, [])

    def test_sequence_not_a_number_field_refuses_before_any_write(self) -> None:
        """AC2. Kill check 2 removes the dataType check."""
        code, gh, text = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5",
                                       "--sequence", "1200"], gh=FakeGh(sequence=_sequence("TEXT")))
        self.assertEqual(code, 2)
        self.assertIn("Sequence on board vitalharmony#1 is 'TEXT', not a NUMBER field", text)
        self.assertEqual(gh.edited_field_ids(), [])

    def test_no_sequence_field_refuses_before_any_write(self) -> None:
        code, gh, text = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5",
                                       "--sequence", "1200"], gh=FakeGh(sequence=_sequence(None)))
        self.assertEqual(code, 2)
        self.assertIn("defines no 'Sequence' field", text)
        self.assertEqual(gh.edited_field_ids(), [])

    def test_a_failed_type_read_exits_one_and_writes_nothing(self) -> None:
        gh = FakeGh(sequence=json.dumps({"errors": [{"message": "quota"}]}))
        code, gh, _ = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5", "--tier", "fast",
                                    "--sequence", "5"], gh=gh)
        self.assertEqual(code, 1)
        self.assertEqual(gh.edited_field_ids(), [])

    def test_sequence_combines_with_the_single_selects(self) -> None:
        """AC3."""
        code, gh, text = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5", "--tier", "fast",
                                       "--theme", "Ops", "--sequence", "5"])
        self.assertEqual(code, 0, text)
        self.assertEqual(gh.edited_field_ids(), ["F_TIER", "F_THEME", "F_SEQ"])
        self.assertIn("verified Tier = fast", text)
        self.assertIn("verified Sequence = 5", text)

    def test_a_text_sequence_with_a_tier_writes_nothing(self) -> None:
        """AC3. Kill check 7 moves the Sequence lookup after the single-select writes."""
        code, gh, _ = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5", "--tier", "fast",
                                    "--sequence", "5"], gh=FakeGh(sequence=_sequence("TEXT")))
        self.assertEqual(code, 2)
        self.assertEqual([c for c in gh.calls if c[:3] == ["gh", "project", "item-edit"]], [])

    def test_a_bad_option_with_a_sequence_writes_nothing(self) -> None:
        code, gh, _ = self.run_set(["--repo", "vitalharmony/hrse", "--issue", "5", "--theme", "Nope",
                                    "--sequence", "5"])
        self.assertEqual(code, 2)
        self.assertEqual(gh.edited_field_ids(), [])

    def test_a_cross_owner_board_is_refused_for_sequence(self) -> None:
        """AC6."""
        code, gh, text = self.run_set(["--repo", "kenekted/kenekted-platform", "--issue", "5",
                                       "--sequence", "5"], board=("harmonicarchitect", "1"))
        self.assertEqual(code, 2)
        self.assertIn("Cross-owner boards are not supported", text)
        self.assertEqual(gh.calls, [])


class OrderTests(unittest.TestCase):
    """harmonic-forge#1681 AC4 and AC6: `order`."""

    def run_order(self, argv, gh=None, board=("vitalharmony", "1")):
        gh = gh if gh is not None else FakeGh(board={12: None, 13: None, 14: None})
        err, out = io.StringIO(), io.StringIO()
        with patch.object(board_fields.gh_issue, "_run", gh), \
             patch.object(board_fields.gh_issue, "resolve_board_for_repo", return_value=board), \
             contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = board_fields.main(["order", *argv])
        return code, gh, err.getvalue() + out.getvalue()

    def test_default_ranks_are_100_200_300_in_list_order(self) -> None:
        """AC4. Kill check 4 computes ranks as `i`."""
        code, gh, text = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "14,12,13"])
        self.assertEqual(code, 0, text)
        self.assertEqual(gh.number_writes(), [("IT_14", "100"), ("IT_12", "200"), ("IT_13", "300")])
        for line in ("#14 verified Sequence = 100", "#12 verified Sequence = 200",
                     "#13 verified Sequence = 300"):
            self.assertIn(line, text)
        self.assertEqual(gh.batch_calls, 2, "one batched read before, one re-read after")

    def test_start_and_step(self) -> None:
        """AC4."""
        code, gh, text = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "12, #13 ,14",
                                         "--start", "4100", "--step", "50"])
        self.assertEqual(code, 0, text)
        self.assertEqual(gh.number_writes(), [("IT_12", "4100"), ("IT_13", "4150"), ("IT_14", "4200")])

    def test_an_issue_already_at_its_rank_is_unchanged_and_not_written(self) -> None:
        """AC4. Kill check 8 removes the skip."""
        gh = FakeGh(board={12: 100, 13: 250, 14: None})
        code, gh, text = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "12,13,14"], gh=gh)
        self.assertEqual(code, 0, text)
        self.assertEqual(gh.number_writes(), [("IT_13", "200"), ("IT_14", "300")])
        self.assertIn("#12 unchanged Sequence = 100", text)

    def test_all_unchanged_writes_nothing(self) -> None:
        gh = FakeGh(board={12: 100, 13: 200})
        code, gh, text = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "12,13"], gh=gh)
        self.assertEqual(code, 0, text)
        self.assertEqual(gh.number_writes(), [])

    def test_an_issue_missing_from_the_board_refuses_the_whole_call(self) -> None:
        """AC4. Kill check 3 drops the pre-write membership refusal."""
        gh = FakeGh(board={12: None, 14: None})
        code, gh, text = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "12,13,14"], gh=gh)
        self.assertEqual(code, 2)
        self.assertIn("vitalharmony/hrse#13 is not on board vitalharmony#1", text)
        self.assertEqual(gh.number_writes(), [])

    def test_list_refusals_make_no_calls(self) -> None:
        """AC4: empty, duplicates (after stripping and int conversion), junk, over 40.
        Kill check 9 removes the duplicate check or the cap."""
        for issues in ("", " ", "12,#12", "12, 12", "12,012", "12,,13", "12,abc", "0", "-3", "12;13",
                       "##12", "1 2", ",".join(str(n) for n in range(1, 42))):
            with self.subTest(issues=issues):
                code, gh, _ = self.run_order(["--repo", "vitalharmony/hrse", "--issues", issues])
                self.assertEqual(code, 2)
                self.assertEqual(gh.calls, [])

    def test_forty_issues_is_allowed(self) -> None:
        board = {n: None for n in range(1, 41)}
        code, gh, text = self.run_order(["--repo", "vitalharmony/hrse", "--issues",
                                         ",".join(str(n) for n in range(1, 41))], gh=FakeGh(board=board))
        self.assertEqual(code, 0, text)
        self.assertEqual(len(gh.number_writes()), 40)

    def test_a_non_positive_step_refuses(self) -> None:
        for step in ("0", "-50"):
            with self.subTest(step=step):
                code, gh, _ = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "12,13",
                                              "--step", step])
                self.assertEqual(code, 2)
                self.assertEqual(gh.calls, [])

    def test_a_non_number_start_or_step_is_an_argparse_error(self) -> None:
        for flag, value in (("--start", "abc"), ("--step", "nan"), ("--start", "inf")):
            with self.subTest(flag=flag, value=value):
                with self.assertRaises(SystemExit) as raised:
                    self.run_order(["--repo", "vitalharmony/hrse", "--issues", "12", flag, value])
                self.assertEqual(raised.exception.code, 2)

    def test_a_text_sequence_refuses_before_any_write(self) -> None:
        gh = FakeGh(board={12: None}, sequence=_sequence("TEXT"))
        code, gh, text = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "12"], gh=gh)
        self.assertEqual(code, 2)
        self.assertIn("not a NUMBER field", text)
        self.assertEqual(gh.number_writes(), [])

    def test_a_failed_write_exits_one_naming_the_issue_and_the_rerun(self) -> None:
        """AC4."""
        gh = FakeGh(board={12: None, 13: None, 14: None}, edit_fail_items=("IT_13",))
        code, gh, text = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "12,13,14"], gh=gh)
        self.assertEqual(code, 1)
        self.assertIn("not verified: #13.", text)
        self.assertIn("order --repo vitalharmony/hrse --issues 12,13,14 --start=100 --step=100", text)
        self.assertIn("#12 verified Sequence = 100", text)
        self.assertIn("#14 verified Sequence = 300", text)

    def test_the_rerun_command_parses_back_for_a_negative_exponent_start(self) -> None:
        """Pass 1 survivor 3. Kill check 14 prints `--start <value>` as two tokens:
        `-1e-07` then reads as an option and the parse below fails."""
        gh = FakeGh(board={12: None, 13: None}, edit_fail_items=("IT_13",))
        code, gh, text = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "12,13",
                                         "--start=-1e-7", "--step", "100"], gh=gh)
        self.assertEqual(code, 1, text)
        line = next(l.strip() for l in text.splitlines() if " order --repo " in l)
        argv = shlex.split(line)
        self.assertEqual(argv[:2], ["python3", str(Path(board_fields.__file__).resolve())])
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                args = board_fields.build_parser().parse_args(argv[2:])
        except SystemExit:
            self.fail(f"the printed rerun command does not parse: {line}\n{err.getvalue()}")
        self.assertEqual((args.command, args.repo, args.issues, args.start, args.step, args.dry_run),
                         ("order", "vitalharmony/hrse", "12,13", -1e-7, 100.0, False))

    def test_a_non_finite_rank_refuses_before_any_read(self) -> None:
        """Pass 1 survivor 2: 1e308 + 1e308 is inf. Kill check 13 drops the rank check."""
        for extra in ([], ["--dry-run"]):
            with self.subTest(extra=extra):
                code, gh, text = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "12,13",
                                                 "--start", "1e308", "--step", "1e308", *extra])
                self.assertEqual(code, 2, text)
                self.assertIn("not a finite number", text)
                self.assertEqual(gh.calls, [])
                self.assertNotIn("dry run:", text)

    def test_colliding_ranks_refuse_before_any_read(self) -> None:
        """Pass 1 survivor 2: at 2**53 a step of 1 is lost to float precision,
        and 1e20 + 1e-3 is 1e20. Kill check 13 drops the rank check."""
        for start, step in (("9007199254740992", "1"), ("1e20", "0.001")):
            for extra in ([], ["--dry-run"]):
                with self.subTest(start=start, step=step, extra=extra):
                    code, gh, text = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "12,13",
                                                     "--start", start, "--step", step, *extra])
                    self.assertEqual(code, 2, text)
                    self.assertIn("the same rank", text)
                    self.assertEqual(gh.calls, [])
                    self.assertNotIn("dry run:", text)

    def test_distinct_finite_ranks_near_the_limit_are_allowed(self) -> None:
        code, gh, text = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "12,13",
                                         "--start", "9007199254740992", "--step", "2", "--dry-run"],
                                        gh=FakeGh(board={12: None, 13: None}))
        self.assertEqual(code, 0, text)
        self.assertIn("#13: unset -> 9007199254740994", text)

    def test_a_failed_reread_exits_one_naming_every_written_issue(self) -> None:
        gh = FakeGh(board={12: None, 13: 200}, batch_fail_on=2)
        code, gh, text = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "12,13"], gh=gh)
        self.assertEqual(code, 1)
        self.assertIn("not verified: #12.", text)
        self.assertIn("#13 unchanged", text)

    def test_a_reread_mismatch_exits_one(self) -> None:
        gh = FakeGh(board={12: None})
        original = gh._batch

        def stale_reread(cmd):
            if gh.batch_calls == 1:
                gh.board[12] = 999
            return original(cmd)

        gh._batch = stale_reread
        code, _, text = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "12"], gh=gh)
        self.assertEqual(code, 1)
        self.assertIn("#12 Sequence re-read as '999', expected '100'", text)

    def test_a_failed_batched_read_writes_nothing(self) -> None:
        gh = FakeGh(board={12: None}, batch_fail_on=1)
        code, gh, _ = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "12"], gh=gh)
        self.assertEqual(code, 1)
        self.assertEqual(gh.number_writes(), [])

    def test_a_cross_owner_board_is_refused(self) -> None:
        """AC6. Kill check 6 removes the refusal."""
        code, gh, text = self.run_order(["--repo", "kenekted/kenekted-platform", "--issues", "12"],
                                        board=("harmonicarchitect", "1"))
        self.assertEqual(code, 2)
        self.assertIn("Cross-owner boards are not supported", text)
        self.assertEqual(gh.calls, [])

    def test_a_dry_run_prints_the_plan_and_makes_no_item_edit(self) -> None:
        """D23. Kill check 10 makes --dry-run write anyway."""
        gh = FakeGh(board={12: 100, 13: 250, 14: None})
        code, gh, text = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "12,13,14",
                                         "--dry-run"], gh=gh)
        self.assertEqual(code, 0, text)
        self.assertEqual([c for c in gh.calls if c[:3] == ["gh", "project", "item-edit"]], [])
        self.assertEqual(gh.batch_calls, 1, "the same batched read, no re-read")
        for line in ("#12: 100 -> 100 (skip: unchanged)", "#13: 250 -> 200", "#14: unset -> 300",
                     "dry run: 2 write(s) planned; nothing was written"):
            self.assertIn(line, text)
        self.assertNotIn("verified", text)

    def test_a_refusal_under_dry_run_still_exits_nonzero(self) -> None:
        """D23: every refusal check runs under --dry-run, with its own exit code."""
        cases = (
            ("missing item", "12,13", FakeGh(board={12: None}), 2),
            ("duplicate", "12,#12", FakeGh(board={12: None}), 2),
            ("over the cap", ",".join(str(n) for n in range(1, 42)), FakeGh(board={}), 2),
            ("TEXT Sequence", "12", FakeGh(board={12: None}, sequence=_sequence("TEXT")), 2),
            ("failed batched read", "12", FakeGh(board={12: None}, batch_fail_on=1), 1),
        )
        for name, issues, gh, expected in cases:
            with self.subTest(name):
                code, gh, text = self.run_order(["--repo", "vitalharmony/hrse", "--issues", issues,
                                                 "--dry-run"], gh=gh)
                self.assertEqual(code, expected, text)
                self.assertEqual([c for c in gh.calls if c[:3] == ["gh", "project", "item-edit"]], [])
                self.assertNotIn("dry run:", text)

    def test_a_cross_owner_board_is_refused_under_dry_run(self) -> None:
        code, gh, _ = self.run_order(["--repo", "kenekted/kenekted-platform", "--issues", "12",
                                      "--dry-run"], board=("harmonicarchitect", "1"))
        self.assertEqual(code, 2)
        self.assertEqual(gh.calls, [])

    def test_issue_numbers_reach_the_query_only_as_typed_variables(self) -> None:
        """AC5's injection half: the document is fixed by the list's length."""
        code, gh, _ = self.run_order(["--repo", "vitalharmony/hrse", "--issues", "#14, 12"],
                                     gh=FakeGh(board={12: None, 14: None}))
        self.assertEqual(code, 0)
        batch = next(c for c in gh.calls if c[:3] == ["gh", "api", "graphql"] and "i0: issue(" in c[4])
        self.assertEqual(batch[4], f"query={board_fields._batch_query(2)}")
        self.assertEqual(batch[5:], ["-F", "owner=vitalharmony", "-F", "repo=hrse",
                                     "-F", "n0=14", "-F", "n1=12"])


if __name__ == "__main__":
    unittest.main()
