#!/usr/bin/env python3
"""harmonic-forge#1396: every board caller sends its board command through
projects_token.projects_env, so in a lane a vitalharmony board call carries the
projects slot's token and another account's board call does not.

Every test here patches only `subprocess.run` and drives a real caller, so a
call site switched back to a plain run (post-verdict survivor: the first version
of these tests stubbed the routing helpers and missed four sites) fails here."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import board_fields  # noqa: E402
import gh_issue  # noqa: E402
import item_list_cache  # noqa: E402
import repo_hygiene  # noqa: E402

PROJECTS = "projtok-routing"
LANE_TOKEN = "lanetok"


class _Lane(unittest.TestCase):
    """A lane-1 session whose projects slot holds PROJECTS; every subprocess
    call is captured with the env it carried."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / "vitalharmony-projects").mkdir()
        (self.home / "vitalharmony-projects" / "token").write_text(PROJECTS)
        (self.home / "vitalharmony-lane1").mkdir()  # harmonic-forge#1463: a granted slot must exist
        (self.home / "vitalharmony-lane1" / "token").write_text(LANE_TOKEN)  # harmonic-forge#1466
        env = mock.patch.dict(os.environ, {"LANE": "1", "GH_ACCT_HOME": str(self.home),
                                           "GH_CONFIG_DIR": str(self.home / "vitalharmony-lane1"),
                                           "GH_TOKEN": LANE_TOKEN})
        env.start()
        self.addCleanup(env.stop)
        self.calls: list[tuple[list[str], dict | None]] = []
        self.answer = "{}"

    def fake_run(self, cmd, *args, **kwargs):
        self.calls.append((list(cmd), kwargs.get("env")))
        return subprocess.CompletedProcess(cmd, 0, stdout=self.answer, stderr="")

    def patch_subprocess(self):
        return mock.patch("subprocess.run", side_effect=self.fake_run)

    def tokens(self) -> list[str | None]:
        return [(env or os.environ).get("GH_TOKEN") for _cmd, env in self.calls]

    def assert_all_projects(self) -> None:
        self.assertTrue(self.calls, "no board call reached subprocess")
        self.assertEqual(set(self.tokens()), {PROJECTS}, self.calls)


class GhIssueCallers(_Lane):
    def test_project_view_and_field_list(self):
        self.answer = json.dumps({"id": "PVT_1", "fields": []})
        with self.patch_subprocess(), mock.patch("sys.stderr"):
            gh_issue._fetch_project_context("vitalharmony", "1", ["Tier"])
        self.assertGreaterEqual(len(self.calls), 2)
        self.assert_all_projects()

    def test_item_edit(self):
        with self.patch_subprocess(), mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            gh_issue._set_single_select("IT_1", "PVT_1", [{"name": "Tier", "id": "F", "options": [
                {"name": "fast", "id": "O"}]}], "Tier", "fast",
                                        owner="vitalharmony")
        self.assert_all_projects()

    def test_existing_item_lookup_keys_on_the_board_owner(self):
        # Post-verdict survivor 1: the issue's repo owner is another account,
        # the board is vitalharmony's.
        self.answer = json.dumps({"data": {}})
        with self.patch_subprocess():
            gh_issue._find_existing_item("https://github.com/otherorg/r/issues/3", "vitalharmony", "1")
        self.assert_all_projects()

    def test_item_add(self):
        self.answer = json.dumps({"id": "IT_1"})
        with self.patch_subprocess(), mock.patch.object(gh_issue, "_fetch_project_context",
                                                        return_value=None), \
                mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            gh_issue.add_to_board("https://github.com/vitalharmony/hrse/issues/1", "vitalharmony", "1",
                                  None)
        adds = [env for cmd, env in self.calls if cmd[1:3] == ["project", "item-add"]]
        self.assertTrue(adds)
        self.assertEqual({(e or {}).get("GH_TOKEN") for e in adds}, {PROJECTS})

    # Sticky-wicket PATCH (harmonic-forge#1681, D41): the single-select write
    # names only a project id, so the board owner decides its token.
    TIER_FIELDS = [{"name": "Tier", "id": "F", "options": [{"name": "fast", "id": "O"}]}]

    def test_item_edit_on_another_accounts_board_keeps_the_lane_token(self):
        with self.patch_subprocess(), mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            gh_issue._set_single_select("IT_1", "PVT_1", self.TIER_FIELDS, "Tier", "fast",
                                        owner="harmonicarchitect")
        self.assertEqual(set(self.tokens()), {LANE_TOKEN})

    def test_set_tier_wrapper_carries_the_board_owner(self):
        with self.patch_subprocess(), mock.patch("sys.stdout"), mock.patch("sys.stderr"), \
                mock.patch.object(gh_issue, "_fetch_project_context",
                                  return_value={"project_id": "PVT_1", "fields": self.TIER_FIELDS}):
            self.assertTrue(gh_issue.set_tier("IT_1", "LeasePAL-ML", "1", "fast"))
        self.assertEqual(set(self.tokens()), {LANE_TOKEN})

    def _add_to_board_edits(self, owner):
        def answer(cmd, *args, **kwargs):
            self.calls.append((list(cmd), kwargs.get("env")))
            out = {"item-add": json.dumps({"id": "IT_1"}), "view": json.dumps({"id": "PVT_1"}),
                   "field-list": json.dumps({"fields": self.TIER_FIELDS})}.get(cmd[2], "{}")
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        with mock.patch("subprocess.run", side_effect=answer), mock.patch("sys.stdout"), \
                mock.patch("sys.stderr"):
            gh_issue.add_to_board("https://github.com/x/r/issues/1", owner, "1", "fast")
        edits = [env for cmd, env in self.calls if cmd[1:3] == ["project", "item-edit"]]
        self.assertTrue(edits, self.calls)
        return {(env or os.environ).get("GH_TOKEN") for env in edits}

    def test_add_to_board_field_writes_on_a_vitalharmony_board_get_the_projects_token(self):
        self.assertEqual(self._add_to_board_edits("vitalharmony"), {PROJECTS})

    def test_add_to_board_field_writes_on_another_accounts_board_keep_the_lane_token(self):
        self.assertEqual(self._add_to_board_edits("LeasePAL-ML"), {LANE_TOKEN})

    def test_another_accounts_board_keeps_the_lane_token(self):
        self.answer = json.dumps({"data": {}})
        with self.patch_subprocess():
            gh_issue._find_existing_item("https://github.com/vitalharmony/hrse/issues/3",
                                         "harmonicarchitect", "1")
        self.assertEqual(set(self.tokens()), {LANE_TOKEN})


class BoardFieldsCallers(_Lane):
    def test_find_item_keys_on_the_board_owner(self):
        self.answer = json.dumps({"data": {"repository": {"issue": {"projectItems": {"nodes": []}}}}})
        with self.patch_subprocess():
            try:
                board_fields.find_item("otherorg/r", 1, "vitalharmony", "1")
            except Exception:  # noqa: BLE001 - the stub answer's parse is not under test
                pass
        self.assert_all_projects()

    def test_the_refetch_runner(self):
        with self.patch_subprocess():
            board_fields.board_runner("vitalharmony")(["gh", "api", "graphql", "-F", "owner=otherorg"])
        self.assert_all_projects()

    # harmonic-forge#1681 AC5: `set --sequence` and `order`, every call through
    # subprocess.run alone, answered by what the command is.
    def board_answer(self, cmd):
        if cmd[1:3] == ["project", "view"]:
            return json.dumps({"id": "PVT_1"})
        if cmd[1:3] == ["project", "field-list"]:
            return json.dumps({"fields": [{"name": "Tier", "id": "F_TIER", "options": [
                {"name": "fast", "id": "O_FAST"}]}]})
        if cmd[1:3] == ["project", "item-edit"]:
            if "--number" in cmd:
                self.written[cmd[cmd.index("--id") + 1]] = float(cmd[cmd.index("--number") + 1])
            return "{}"
        doc = cmd[4]
        if doc == f"query={board_fields._SEQUENCE_FIELD_QUERY}":
            return json.dumps({"data": {"repositoryOwner": {"projectV2": {"field": {
                "id": "F_SEQ", "name": "Sequence", "dataType": "NUMBER"}}}}})
        on_board = {"id": "IT", "project": {"number": 1, "owner": {"login": self.board_login}},
                    "value": {"number": 5.0}}
        if "i0: issue(" in doc:
            pairs = [a.split("=", 1) for a in cmd if a[:1] == "n" and "=" in a]

            def node(issue):
                item = f"IT_{issue}"
                value = {"number": self.written[item]} if item in self.written else {}
                return {**on_board, "id": item, "value": value}
            return json.dumps({"data": {"repository": {
                f"i{k[1:]}": {"projectItems": {"nodes": [node(v)]}} for k, v in pairs}}})
        return json.dumps({"data": {"repository": {"issue": {"projectItems": {"nodes": [on_board]}}}}})

    def fake_board_run(self, cmd, *args, **kwargs):
        self.calls.append((list(cmd), kwargs.get("env")))
        return subprocess.CompletedProcess(cmd, 0, stdout=self.board_answer(cmd), stderr="")

    def run_main(self, argv, board_login="vitalharmony"):
        self.written = {}
        self.board_login = board_login
        with mock.patch("subprocess.run", side_effect=self.fake_board_run), \
                mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            return board_fields.main(argv)

    def test_set_sequence(self):
        code = self.run_main(["set", "--repo", "vitalharmony/hrse", "--issue", "7", "--sequence", "5"])
        self.assertEqual(code, 0)
        self.assertIn(["--number", "5"], [c[i:i + 2] for c, _ in self.calls for i in range(len(c))])
        self.assert_all_projects()

    def test_order(self):
        code = self.run_main(["order", "--repo", "vitalharmony/hrse", "--issues", "7,8"])
        self.assertEqual(code, 0)
        self.assertEqual(sum(c[1:3] == ["project", "item-edit"] for c, _ in self.calls), 2)
        self.assert_all_projects()

    # Sticky-wicket PATCH (harmonic-forge#1681, D41 "token owner leak"):
    # `item-edit` names only a project id, so a write on another account's
    # board must carry that board's owner or it receives the projects token.
    # LeasePAL-ML/LeasePAL-App-Prototype passes the cross-owner refusal (its
    # board owner is its repo owner), so it reaches every write.
    LEASEPAL = "LeasePAL-ML/LeasePAL-App-Prototype"

    def edits(self):
        return [(cmd, env) for cmd, env in self.calls if cmd[1:3] == ["project", "item-edit"]]

    def assert_no_projects_token_on_edits(self, expected_edits):
        edits = self.edits()
        self.assertEqual(len(edits), expected_edits, self.calls)
        self.assertEqual({(env or os.environ).get("GH_TOKEN") for _c, env in edits}, {LANE_TOKEN})
        self.assertNotIn(PROJECTS, self.tokens())

    def test_leasepal_set_tier_withholds_the_projects_token(self):
        self.run_main(["set", "--repo", self.LEASEPAL, "--issue", "7", "--tier", "fast"],
                      board_login="LeasePAL-ML")
        self.assert_no_projects_token_on_edits(1)

    def test_leasepal_set_sequence_withholds_the_projects_token(self):
        code = self.run_main(["set", "--repo", self.LEASEPAL, "--issue", "7", "--sequence", "5"],
                             board_login="LeasePAL-ML")
        self.assertEqual(code, 0)
        self.assert_no_projects_token_on_edits(1)

    def test_leasepal_order_withholds_the_projects_token(self):
        code = self.run_main(["order", "--repo", self.LEASEPAL, "--issues", "7,8"],
                             board_login="LeasePAL-ML")
        self.assertEqual(code, 0)
        self.assert_no_projects_token_on_edits(2)

    def test_vitalharmony_set_tier_still_gets_the_projects_token(self):
        self.run_main(["set", "--repo", "vitalharmony/hrse", "--issue", "7", "--tier", "fast"])
        self.assertEqual(len(self.edits()), 1)
        self.assert_all_projects()

    def test_argv_values_reach_commands_only_as_typed_tokens(self):
        """Every argv value is re-rendered: the issue list as `nK=<int>`, the
        ranks as `--number <number>`, the repo as its owner/name split."""
        self.run_main(["order", "--repo", "vitalharmony/hrse", "--issues", " #8 , 7",
                       "--start", "4100.0", "--step", "5e1"])
        args = [a for c, _ in self.calls for a in c]
        self.assertTrue(self.calls)
        for raw in (" #8 , 7", "#8", "4100.0", "5e1"):
            self.assertFalse([a for a in args if raw in a], raw)
        self.assertIn("n0=8", args)
        self.assertIn("n1=7", args)
        numbers = [c[c.index("--number") + 1] for c, _ in self.calls if "--number" in c]
        self.assertEqual(numbers, ["4100", "4150"])
        for cmd, _env in self.calls:
            if cmd[1:3] == ["api", "graphql"]:
                variables = [cmd[i + 1] for i in range(5, len(cmd), 2)]
                self.assertTrue(all(v in ("owner=vitalharmony", "repo=hrse", "number=1")
                                    or v.split("=", 1)[1].isdigit() for v in variables), cmd)


class OwnerIsRequired(unittest.TestCase):
    """Sticky-wicket PATCH (harmonic-forge#1681, D41): every `item-edit` writer
    takes the board owner as a required keyword-only argument, so a new caller
    cannot silently omit it and fall back to the projects token."""

    def test_signature_pin(self):
        import inspect  # noqa: PLC0415
        for fn in (gh_issue._set_single_select, gh_issue._set_tier, board_fields._set_number):
            param = inspect.signature(fn).parameters.get("owner")
            self.assertIsNotNone(param, fn.__name__)
            self.assertEqual(param.kind, inspect.Parameter.KEYWORD_ONLY, fn.__name__)
            self.assertIs(param.default, inspect.Parameter.empty, fn.__name__)


class ItemListCacheCallers(_Lane):
    def test_full_board_fetch(self):
        self.answer = ""
        with self.patch_subprocess(), tempfile.TemporaryDirectory() as cache:
            try:
                item_list_cache.fetch_full_board("1", owner="vitalharmony", cache_dir=Path(cache),
                                                 force=True)
            except Exception:  # noqa: BLE001
                pass
        self.assert_all_projects()

    def test_targeted_field_read_keys_on_the_board_owner(self):
        self.answer = json.dumps({"data": {}})
        with self.patch_subprocess():
            try:
                item_list_cache._fetch_issue_field_live("otherorg/r", 1, "1", board_owner="vitalharmony")
            except Exception:  # noqa: BLE001
                pass
        self.assert_all_projects()

    def test_board_currency(self):
        self.answer = json.dumps({"data": {}})
        with self.patch_subprocess():
            item_list_cache._board_currency("vitalharmony", "1")
        self.assert_all_projects()

    def test_cross_owner_scan(self):
        self.answer = json.dumps({"data": {"repository": {"issue": {"projectItems": {"nodes": []}}}}})
        with self.patch_subprocess(), tempfile.TemporaryDirectory() as cache, \
                mock.patch.object(item_list_cache, "_scan_issue_field",
                                  side_effect=lambda *a: a[-1](["gh", "project", "item-list", "1"])):
            item_list_cache.fetch_issue_field("otherorg/r", 1, "1", ttl=0, cache_dir=Path(cache),
                                              owner="vitalharmony")
        self.assert_all_projects()


class RepoHygieneCaller(_Lane):
    def test_board_query(self):
        self.answer = json.dumps({"data": {}})
        with self.patch_subprocess():
            repo_hygiene._run_board_query("query { x }", "vitalharmony", "1", None)
        self.assert_all_projects()


if __name__ == "__main__":
    unittest.main()
