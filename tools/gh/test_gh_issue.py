#!/usr/bin/env python3
"""Unit tests for gh_issue.py (harmonic-forge#203) -- all subprocess calls
mocked, no live gh/API calls. Run: python3 tools/gh/test_gh_issue.py"""

import contextlib
import inspect
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import gh_issue
import test_gh_call_guard

#: harmonic-forge#1032: every main()-level test predating the prior-owner
#: search stubs it to "no candidates"; the tests for it use the original.
_ORIGINAL_FIND_PRIOR_OWNERS = gh_issue.find_prior_owners
#: harmonic-forge#1578 P4: an unparseable creation URL is now an unfinished step,
#: so a filing fixture returns a numbered URL, and its obligation record and
#: route checkpoint are stubbed by default (a test's own patch still wins).
NUMBERED_URL = "https://github.com/o/r/issues/1"
#: The functions of gh_issue and the files split out of it, read before `setUpModule` swaps any for a mock.
_GH_ISSUE_FUNCTIONS = frozenset(k for k, v in vars(gh_issue).items() if inspect.isfunction(v)
                                and v.__module__.startswith("gh_issue"))
#: harmonic-forge#1680: the real-store test uses the unstubbed `record`.
_REAL_RECORD = gh_issue.handoff_owed.record
#: harmonic-forge#1748: the pre-create board-field check is stubbed to "no
#: errors" for every main()-level test; its own tests use the original.
_ORIGINAL_FILING_BOARD_FIELD_ERRORS = gh_issue.filing_board_field_errors
_PATCHERS = (patch("gh_issue.find_prior_owners", return_value=[]),
             patch("gh_issue.filing_board_field_errors", return_value=[]),
             patch("gh_issue.handoff_owed.record", return_value=True),
             patch("gh_issue._route_at_filing", return_value=None))


def setUpModule():
    test_gh_call_guard.setUpModule()
    for patcher in _PATCHERS:
        patcher.start()


def tearDownModule():
    for patcher in reversed(_PATCHERS):
        patcher.stop()


def _completed(stdout="", returncode=0):
    class R:
        pass
    r = R()
    r.stdout = stdout
    r.stderr = ""
    r.returncode = returncode
    return r


FIELDS_JSON = json.dumps({"fields": [
    {"name": "Status", "id": "F_status", "options": [{"name": "Todo", "id": "O_todo"}]},
    {"name": "Estimate", "id": "F_estimate"},
    {"name": "Tier", "id": "F_tier", "options": [
        {"name": "fast", "id": "OPT_fast"},
        {"name": "standard", "id": "OPT_standard"},
        {"name": "deep", "id": "OPT_deep"},
    ]},
    {"name": "Theme", "id": "F_theme", "options": [
        {"name": "Career", "id": "OPT_career"},
        {"name": "Cy", "id": "OPT_cy"},
        {"name": "Tooling", "id": "OPT_tooling"},
    ]},
    {"name": "Venture", "id": "F_venture", "options": [
        {"name": "CymaGraph", "id": "OPT_cymagraph"},
        {"name": "Platform", "id": "OPT_platform"},
    ]},
]})
VIEW_JSON = json.dumps({"id": "PVT_project"})


class TestCreateIssueUsesRestNotGraphQL(unittest.TestCase):
    def test_create_issue_calls_gh_api_not_gh_issue_create(self):
        with patch("gh_issue_common._run", return_value=_completed("https://github.com/o/r/issues/1")) as m:
            url = gh_issue.create_issue("o/r", "title", "body", ["bug"])
        self.assertEqual(url, "https://github.com/o/r/issues/1")
        cmd = m.call_args[0][0]
        self.assertEqual(cmd[:2], ["gh", "api"])
        self.assertNotIn("create", cmd)  # i.e. not ["gh", "issue", "create"]
        self.assertIn("-X", cmd)
        self.assertIn("POST", cmd)

    def test_create_issue_passes_each_label_as_separate_field(self):
        with patch("gh_issue_common._run", return_value=_completed("url")) as m:
            gh_issue.create_issue("o/r", "t", "b", ["bug", "urgent"])
        cmd = m.call_args[0][0]
        self.assertIn("labels[]=bug", cmd)
        self.assertIn("labels[]=urgent", cmd)


class TestBoardContextFetchedOnce(unittest.TestCase):
    def test_add_to_board_fetches_project_context_exactly_once(self):
        """The bug this issue exists to fix: Status and Estimate used to
        each independently call `project view` + `field-list`, doubling
        GraphQL cost per add_to_board() call with a tier set."""
        responses = {
            ("gh", "project", "item-add"): _completed(json.dumps({"id": "ITEM1"})),
            ("gh", "project", "view"): _completed(VIEW_JSON),
            ("gh", "project", "field-list"): _completed(FIELDS_JSON),
            ("gh", "project", "item-edit"): _completed(""),
        }

        def fake_run(cmd, check=False, env=None):
            for prefix, resp in responses.items():
                if tuple(cmd[:3]) == prefix:
                    return resp
            raise AssertionError(f"unexpected command: {cmd}")

        view_calls = []
        fieldlist_calls = []

        def counting_run(cmd, check=False, env=None):
            if tuple(cmd[:3]) == ("gh", "project", "view"):
                view_calls.append(cmd)
            if tuple(cmd[:3]) == ("gh", "project", "field-list"):
                fieldlist_calls.append(cmd)
            return fake_run(cmd, check)

        with patch("gh_issue_common._run", side_effect=counting_run):
            ok = gh_issue.add_to_board("https://github.com/o/r/issues/1", "owner", "3", tier="standard")

        self.assertTrue(ok)
        self.assertEqual(len(view_calls), 1, "project view should be called exactly once, not once per field")
        self.assertEqual(len(fieldlist_calls), 1, "field-list should be called exactly once, not once per field")


class TestStandaloneSetTier(unittest.TestCase):
    def test_set_tier_standalone_still_works_for_backfill_use(self):
        calls = []

        def fake_run(cmd, check=False, env=None):
            calls.append(cmd)
            if cmd[:3] == ["gh", "project", "view"]:
                return _completed(VIEW_JSON)
            if cmd[:3] == ["gh", "project", "field-list"]:
                return _completed(FIELDS_JSON)
            if cmd[:3] == ["gh", "project", "item-edit"]:
                return _completed("")
            raise AssertionError(cmd)

        with patch("gh_issue_common._run", side_effect=fake_run):
            ok = gh_issue.set_tier("ITEM1", "owner", "3", "deep")
        self.assertTrue(ok)
        edit_cmd = next(c for c in calls if c[:3] == ["gh", "project", "item-edit"])
        self.assertIn("F_tier", edit_cmd)
        self.assertIn("--single-select-option-id", edit_cmd)
        self.assertIn("OPT_deep", edit_cmd)
        self.assertNotIn("--number", edit_cmd, "must write the Tier select, not the numeric field")


# harmonic-forge#468: the recovery path no longer scans the board. It asks the
# issue for its own project items — ~1 GraphQL point instead of up to 5000 rows
# — so the fixture is the GraphQL response shape, and the "wrong board" row is
# what the board-number filter has to reject.
ITEM_LOOKUP_JSON = json.dumps({"data": {"repository": {"issue": {"projectItems": {"nodes": [
    {"id": "PVTI_other", "project": {"number": 3, "owner": {"login": "o"}}},
    {"id": "PVTI_other_owner", "project": {"number": 1, "owner": {"login": "someone-else"}}},
    {"id": "PVTI_target", "project": {"number": 1, "owner": {"login": "o"}}},
]}}}}})


class TestFindExistingItemMatchesOwner(unittest.TestCase):
    """harmonic-forge#992: board #1 under another owner must never receive this board's writes."""

    def _nodes(self, *nodes):
        return json.dumps({"data": {"repository": {"issue": {"projectItems": {"nodes": list(nodes)}}}}})

    def test_the_target_owners_item_wins_in_either_order(self):
        ours = {"id": "PVTI_ours", "project": {"number": 1, "owner": {"login": "Owner"}}}
        theirs = {"id": "PVTI_theirs", "project": {"number": 1, "owner": {"login": "other"}}}
        for nodes in ((theirs, ours), (ours, theirs)):
            with self.subTest(first=nodes[0]["id"]), \
                    patch("gh_issue_common._run", return_value=_completed(self._nodes(*nodes))):
                self.assertEqual(gh_issue._find_existing_item(
                    "https://github.com/o/r/issues/42", "owner", "1"), "PVTI_ours")

    def test_only_another_owners_item_is_none(self):
        theirs = {"id": "PVTI_theirs", "project": {"number": 1, "owner": {"login": "other"}}}
        with patch("gh_issue_common._run", return_value=_completed(self._nodes(theirs))):
            self.assertIsNone(gh_issue._find_existing_item(
                "https://github.com/o/r/issues/42", "owner", "1"))


class TestMissingTierFieldFailsLoudly(unittest.TestCase):
    """harmonic-forge#257: the legacy Estimate write path is gone. A board
    without a Tier field must fail, not silently write somewhere else."""

    def test_no_tier_field_returns_false(self):
        fields = [{"name": "Status", "id": "F_status",
                   "options": [{"name": "Todo", "id": "O_todo"}]}]
        with patch("gh_issue_common._run") as run:
            self.assertFalse(gh_issue._set_tier("IT_1", "PVT_1", fields, "fast", owner="vitalharmony"))
        run.assert_not_called()

    def test_no_estimate_write_path_remains(self):
        self.assertNotIn("--number", gh_issue._set_tier.__doc__ or "")


class TestAlreadyOnBoardRecovery(unittest.TestCase):
    """hrse#883: a repo auto-add can win the race, GitHub answers the second
    add with 'Content already exists', and bailing there left the item on
    the board with Tier unset — the silent-unset outcome harmonic-forge#263
    exists to prevent."""

    URL = "https://github.com/o/r/issues/42"

    def _responses(self):
        # item-add fails, then item-list, project view, field-list, and the
        # two field mutations succeed.
        return [
            _completed("", returncode=1),   # item-add
            _completed(ITEM_LOOKUP_JSON),    # targeted item-id lookup
            _completed(VIEW_JSON),          # project view
            _completed(FIELDS_JSON),        # field-list
            _completed("{}"),               # set Status
            _completed("{}"),               # set Tier
        ]

    def test_tier_is_still_set_when_the_item_already_exists(self):
        with patch("gh_issue_common._run", side_effect=self._responses()) as m:
            ok = gh_issue.add_to_board(self.URL, "o", "1", "fast")
        self.assertTrue(ok, "add_to_board must succeed via the recovery path")
        edits = [" ".join(c[0][0]) for c in m.call_args_list
                 if "item-edit" in c[0][0]]
        self.assertTrue(
            any("OPT_fast" in cmd for cmd in edits),
            f"Tier was never written on the recovery path; edits={edits}",
        )

    def test_recovered_item_id_is_the_matching_one(self):
        with patch("gh_issue_common._run", side_effect=self._responses()) as m:
            gh_issue.add_to_board(self.URL, "o", "1", "fast")
        joined = " ".join(" ".join(c[0][0]) for c in m.call_args_list)
        self.assertIn("PVTI_target", joined)
        self.assertNotIn("PVTI_other", joined)

    def test_still_fails_when_the_item_genuinely_is_not_there(self):
        """A real add failure must not be laundered into success."""
        responses = [
            _completed("", returncode=1),  # item-add
            _completed(json.dumps({"data": {"repository": {"issue": None}}})),  # nothing to recover
        ]
        with patch("gh_issue_common._run", side_effect=responses):
            self.assertFalse(gh_issue.add_to_board(self.URL, "o", "1", "fast"))

    def test_recovery_never_scans_the_board(self):
        """harmonic-forge#468, and the inverse of the assertion this replaces.

        This used to require an explicit `--limit` on an `item-list` recovery,
        because the default page of 30 could miss a freshly created item on a
        900-row board. The fix removed the scan entirely rather than sizing it:
        finding one issue's item id is the "field X on issue N" shape, about one
        GraphQL point against hundreds. A regression here is a full-board scan
        on a routine filing path.
        """
        with patch("gh_issue_common._run", side_effect=self._responses()) as m:
            gh_issue.add_to_board(self.URL, "o", "1", "fast")
        for call in m.call_args_list:
            self.assertNotIn(
                "item-list", call[0][0],
                f"the recovery path scanned the board: {' '.join(call[0][0])}",
            )

    def test_recovery_asks_the_issue_directly(self):
        """The positive half — it must actually do the targeted lookup, not
        merely avoid the scan."""
        with patch("gh_issue_common._run", side_effect=self._responses()) as m:
            gh_issue.add_to_board(self.URL, "o", "1", "fast")
        lookup = m.call_args_list[1][0][0]
        self.assertEqual(lookup[:3], ["gh", "api", "graphql"])
        joined = " ".join(lookup)
        self.assertIn("projectItems", joined)
        self.assertIn("number=42", joined)

    def test_recovery_is_not_attempted_on_the_happy_path(self):
        """The extra listing cost must be paid only on the rare path."""
        responses = [
            _completed(json.dumps({"id": "PVTI_fresh"})),  # item-add ok
            _completed(VIEW_JSON), _completed(FIELDS_JSON),
            _completed("{}"), _completed("{}"),
        ]
        with patch("gh_issue_common._run", side_effect=responses) as m:
            gh_issue.add_to_board(self.URL, "o", "1", "fast")
        self.assertFalse(
            any("item-list" in c[0][0] for c in m.call_args_list),
            "item-list must not run when item-add succeeded",
        )


class TestMilestoneRequirement(unittest.TestCase):
    """harmonic-forge#283 — the milestone field is release membership, and an
    unset one reads identically to a deliberate "in no release"."""

    def test_fetch_milestones_parses_title_to_number(self):
        with patch("gh_issue_common._run", return_value=_completed("2.7\t1\nLater\t5\n")):
            self.assertEqual(gh_issue.fetch_milestones("o/r"), {"2.7": 1, "Later": 5})

    def test_fetch_milestones_empty_for_a_repo_that_uses_none(self):
        with patch("gh_issue_common._run", return_value=_completed("")):
            self.assertEqual(gh_issue.fetch_milestones("o/r"), {})

    def test_fetch_milestones_fails_loud_on_query_error(self):
        """NC1: an auth/network failure must not be indistinguishable from
        "this repo genuinely has none" — that would silently make --milestone
        optional exactly when the check matters (harmonic-forge#263's class)."""
        with patch("gh_issue_common._run", return_value=_completed("", returncode=1)):
            with self.assertRaises(SystemExit) as caught:
                gh_issue.fetch_milestones("o/r")
        self.assertIn("cannot read milestones", str(caught.exception))

    def test_create_issue_passes_milestone_number_not_title(self):
        """NC3: REST's issue-create takes the milestone NUMBER."""
        with patch("gh_issue_common._run", return_value=_completed("url")) as m:
            gh_issue.create_issue("o/r", "t", "b", ["bug"], 7)
        cmd = m.call_args[0][0]
        self.assertIn("milestone=7", cmd)
        self.assertNotIn("milestone=2.7", cmd)

    def test_create_issue_omits_milestone_when_none(self):
        with patch("gh_issue_common._run", return_value=_completed("url")) as m:
            gh_issue.create_issue("o/r", "t", "b", ["bug"], None)
        self.assertFalse([a for a in m.call_args[0][0] if a.startswith("milestone=")])

    def test_existing_positional_calls_still_work(self):
        """The new parameter is last and defaulted, so callers that predate
        it are unaffected — verified rather than assumed."""
        with patch("gh_issue_common._run", return_value=_completed("url")):
            self.assertEqual(gh_issue.create_issue("o/r", "t", "b", ["bug"]), "url")


class TestMilestoneCliGate(unittest.TestCase):
    def _main(self, argv, milestones):
        with patch.object(sys, "argv", argv), \
             patch("gh_issue.fetch_milestones", return_value=milestones), \
             patch("gh_issue.release_lines", return_value="2.7: a thesis"), \
             patch("gh_issue.create_issue", return_value=None) as created:
            try:
                gh_issue.main()
            except SystemExit as exc:
                return exc, created
        return None, created

    def test_milestone_required_on_a_repo_that_has_them(self):
        exc, _ = self._main(
            ["gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t"],
            {"2.7": 1, "Later": 5},
        )
        self.assertIsNotNone(exc)
        self.assertNotEqual(exc.code, 0)

    def test_milestone_not_required_on_a_repo_with_none(self):
        # AC5 / LBA3: a repo with no open milestones (openclaw-projects) is
        # never gated. harmonic-forge#1382: forge carries `0.y` and `Later`.
        exc, created = self._main(
            ["gh_issue.py", "--repo", "vitalharmony/openclaw-projects", "--title", "t"], {},
        )
        created.assert_called_once()
        self.assertIsNone(created.call_args[0][4])

    def test_unknown_milestone_title_is_rejected(self):
        exc, _ = self._main(
            ["gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t",
             "--milestone", "9.9"],
            {"2.7": 1},
        )
        self.assertIsNotNone(exc)
        self.assertNotEqual(exc.code, 0)

    def test_valid_milestone_resolves_to_its_number(self):
        _, created = self._main(
            ["gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t",
             "--milestone", "2.7"],
            {"2.7": 1, "Later": 5},
        )
        created.assert_called_once()
        self.assertEqual(created.call_args[0][4], 1)

    def test_later_sentinel_is_accepted(self):
        _, created = self._main(
            ["gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t",
             "--milestone", "Later", "--parent", "none", "--deferral-trigger", "3.3 planning",
             "--deferral-owner", "operator"],
            {"2.7": 1, "Later": 5},
        )
        self.assertEqual(created.call_args[0][4], 5)


FORGE = "vitalharmony/harmonic-forge"
FORGE_MILESTONES = {"0.3": 1, "Later": 2}
DEFER = ["--deferral-trigger", "0.4 planning", "--deferral-owner", "operator"]
TO_LATER = ["--milestone", "Later", "--parent", "none"]


class TestDeferExisting(unittest.TestCase):
    """harmonic-forge#1382 cluster verdict C2: `--defer-existing N` retries the
    deferral on the existing issue, never files a second one, and is idempotent."""

    def _defer(self, milestone="Later", comments="", post_rc=0, read_rc=0):
        calls: list[list[str]] = []

        def run(cmd, check=False):
            calls.append(cmd)
            joined = " ".join(cmd)
            if "/comments?" in joined:
                return _completed(comments)
            if "/comments" in joined:
                return _completed("", returncode=post_rc)
            return _completed(f"https://github.com/{FORGE}/issues/42\t{milestone}\n",
                              returncode=read_rc)
        argv = ["gh_issue.py", "--repo", FORGE, "--defer-existing", "42"] + DEFER
        with patch.object(sys, "argv", argv), \
             patch("gh_issue_deferral.fetch_milestones", return_value=FORGE_MILESTONES), \
             patch("gh_issue.apply_project_identity"), \
             patch("gh_issue.create_issue") as created, \
             patch("gh_issue_common._run", side_effect=run), \
             patch("gh_issue.handoff_owed.discharge", return_value=1) as discharge, \
             contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(io.StringIO()):
            try:
                code = gh_issue.main()
            except SystemExit as exc:
                code = exc.code
        posts = [c for c in calls if "-X" in c and "POST" in c]
        return code, created, discharge, posts

    def test_a_retry_posts_the_deferral_and_clears_with_no_second_filing(self):
        code, created, discharge, posts = self._defer()
        self.assertEqual(code, 0)
        created.assert_not_called()
        self.assertEqual(len(posts), 1)
        discharge.assert_called_once_with(FORGE, 42)

    def test_a_deferral_already_present_clears_without_posting(self):
        code, _created, discharge, posts = self._defer(
            comments="## R-0352 deferral: parked in `Later`\n**Trigger:** x\n")
        self.assertEqual(code, 0)
        self.assertEqual(posts, [])
        discharge.assert_called_once_with(FORGE, 42)

    def test_a_current_release_issue_is_refused_and_the_obligation_stands(self):
        for milestone in ("0.3", ""):
            with self.subTest(milestone=milestone):
                code, _created, discharge, posts = self._defer(milestone=milestone)
                self.assertEqual(code, 1)
                self.assertEqual(posts, [])
                discharge.assert_not_called()

    def test_a_title_that_is_no_release_is_refused_and_the_obligation_stands(self):
        """harmonic-forge#2254: a deferral does not open hrse's Platform, open or closed."""
        for titles in ({"Platform": 9}, {}):
            with self.subTest(titles=titles), patch.dict(FORGE_MILESTONES, titles):
                code, _created, discharge, posts = self._defer(milestone="Platform")
                self.assertEqual(code, 1)
                self.assertEqual(posts, [])
                discharge.assert_not_called()

    def test_a_later_release_is_accepted(self):
        code, _created, discharge, _posts = self._defer(milestone="0.4")
        self.assertEqual(code, 0)
        discharge.assert_called_once_with(FORGE, 42)

    def test_a_failed_retry_post_leaves_the_obligation(self):
        code, _created, discharge, posts = self._defer(post_rc=1)
        self.assertEqual(code, 1)
        self.assertEqual(len(posts), 1)
        discharge.assert_not_called()


HRSE = "vitalharmony/hrse"
HRSE_MILESTONES = {"3.3": 1, "3.4": 2, "Later": 3, "Platform": 4}
UI_EXCEPTION_HEADING = "## R-0039 filing-bar exception: `awaiting-ui-grant`"
#: harmonic-forge#1680 (D60): the reason carries the draft handoff's UI-change line.
UI_REASON = "**UI change:** the board header is replaced; the old banner goes away"


def _plan_record(key="H2933", repo=HRSE, issue=2933):
    import ui_grant
    grant = {"key": key, "repo": repo, "issue": issue,
             "plan": {"reason": "r", "granted_at": "t", "session_id": "s", "digest": None}}
    return {"login": "vitalharmony", "body": ui_grant.comment_body(grant, "plan", "x"),
            "html_url": f"https://github.com/{repo}/issues/{issue}#issuecomment-9"}


class TestAwaitingUiGrant(unittest.TestCase):
    """harmonic-forge#1680: the `awaiting-ui-grant` exception, claimable at filing
    or on an existing issue with `--defer-existing`, refused off a home repo or
    once the UI plan grant is recorded."""

    def _defer(self, *, repo=HRSE, milestone="3.3", thread=(), extra=None, read_error=False,
               rereads=None, store=None):
        """`rereads`: the threads later reads return, in order (the read after the
        clear), or a `RecordRefused` to raise. `store`: a temp owed-handoff dir used
        for real, with no discharge stub."""
        import ui_grant
        calls: list[list[str]] = []
        later = list(rereads or [])
        reads = {"n": 0}

        def run(cmd, check=False):
            calls.append(cmd)
            if "/comments" in " ".join(cmd):
                return _completed("{}")
            return _completed(f"https://github.com/{repo}/issues/2933\t{milestone}\n")

        def comments(_repo, _issue, *_a):
            reads["n"] += 1
            if read_error:
                raise ui_grant.RecordRefused("`gh api` failed: 502")
            if reads["n"] > 1 and later:
                nxt = later.pop(0)
                if isinstance(nxt, BaseException):
                    raise nxt
                return list(nxt)
            return list(thread)

        argv = (["gh_issue.py", "--repo", repo, "--defer-existing", "2933"]
                + (extra if extra is not None else
                   ["--handoff-exception", "awaiting-ui-grant",
                    "--handoff-exception-reason", UI_REASON]))
        real = gh_issue.handoff_owed.discharge
        store_patch = (patch.object(gh_issue.handoff_owed, "OWED_DIR", store) if store is not None
                       else contextlib.nullcontext())
        record_patch = (patch.object(gh_issue.handoff_owed, "record", _REAL_RECORD)
                        if store is not None else contextlib.nullcontext())
        with patch.object(sys, "argv", argv), store_patch, record_patch, \
             patch("gh_issue_deferral.fetch_milestones", return_value=HRSE_MILESTONES), \
             patch("gh_issue.apply_project_identity"), \
             patch("gh_issue.create_issue") as created, \
             patch("gh_issue_common._run", side_effect=run), \
             patch.object(ui_grant, "issue_comments", side_effect=comments), \
             patch("gh_issue.handoff_owed.discharge",
                   **({"side_effect": real} if store is not None else {"return_value": 1})) as discharge, \
             contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                code = gh_issue.main()
            except SystemExit as exc:
                code = exc.code
        posts = [c for c in calls if "-X" in c and "POST" in c]
        created.assert_not_called()
        return code, discharge, posts, err.getvalue()

    def test_defer_existing_posts_the_exception_and_clears_the_obligation(self):
        """AC2/AC3 (kill check 2): a current-release issue takes the exception."""
        code, discharge, posts, _ = self._defer()
        self.assertEqual(code, 0)
        self.assertEqual(len(posts), 1)
        body = next(a for a in posts[0] if a.startswith("body="))[len("body="):]
        self.assertEqual(body.split("\n", 1)[0], UI_EXCEPTION_HEADING)
        self.assertIn(f"**Reason given:** {UI_REASON}", body)
        self.assertNotIn("at filing time", body)
        self.assertIn("**Trigger:** the operator's UI plan grant recorded on this issue "
                      "(`## UI plan grant — H2933`)", body)
        self.assertIn("**Owner:** the operator (the `UI H2933` line), then Lane 1", body)
        discharge.assert_called_once_with(HRSE, 2933)

    def test_another_exception_with_defer_existing_is_still_refused(self):
        """AC3 negative (kill checks 3 and 3b). The deferral pair is supplied, so
        the run gets past the missing-pair error and reaches the guard that
        refuses any other exception (preclose pass 1, survivor 4)."""
        code, discharge, posts, err = self._defer(
            extra=["--handoff-exception", "deferred-design-record",
                   "--handoff-exception-reason", "x"] + DEFER)
        self.assertEqual(code, 2)
        self.assertIn("--defer-existing files nothing: drop --title and --handoff-exception.", err)
        self.assertNotIn("requires --deferral-trigger and --deferral-owner", err)
        self.assertEqual(posts, [])
        discharge.assert_not_called()

    def test_awaiting_ui_grant_takes_a_reason_and_no_deferral_pair(self):
        for extra in (["--handoff-exception", "awaiting-ui-grant"],
                      ["--handoff-exception", "awaiting-ui-grant",
                       "--handoff-exception-reason", UI_REASON] + DEFER):
            with self.subTest(extra=extra):
                code, discharge, posts, _ = self._defer(extra=extra)
                self.assertEqual(code, 2)
                self.assertEqual(posts, [])
                discharge.assert_not_called()

    def test_a_non_home_repo_is_refused_and_the_obligation_stands(self):
        """AC4 (kill check 4a)."""
        code, discharge, posts, err = self._defer(repo="kenekted/kenekted-platform")
        self.assertEqual(code, 1)
        self.assertEqual(posts, [])
        discharge.assert_not_called()
        self.assertIn("no UI line is owed", err)

    def test_a_recorded_plan_grant_refuses_naming_the_handoff(self):
        """AC4 (kill check 4b)."""
        code, discharge, posts, err = self._defer(thread=[_plan_record()])
        self.assertEqual(code, 1)
        self.assertEqual(posts, [])
        discharge.assert_not_called()
        self.assertIn("post the handoff", err)

    def test_the_guard_runs_before_the_already_posted_shortcut(self):
        """AC4 guard order (kill check 4b'): once the grant is recorded, a re-run
        refuses rather than clearing the re-owed handoff again."""
        thread = [{"login": "vitalharmony", "body": UI_EXCEPTION_HEADING + "\n\nx"},
                  _plan_record()]
        code, discharge, posts, err = self._defer(thread=thread)
        self.assertEqual(code, 1)
        self.assertEqual(posts, [])
        discharge.assert_not_called()
        self.assertIn("post the handoff", err)

    def test_an_exception_already_posted_clears_without_a_second_post(self):
        thread = [{"login": "vitalharmony", "body": UI_EXCEPTION_HEADING + "\n\nx"}]
        code, discharge, posts, _ = self._defer(thread=thread)
        self.assertEqual(code, 0)
        self.assertEqual(posts, [])
        discharge.assert_called_once_with(HRSE, 2933)

    def test_a_parking_milestone_is_refused(self):
        """AC3 parking (kill check 4c)."""
        code, discharge, posts, err = self._defer(milestone="Later")
        self.assertEqual(code, 1)
        self.assertEqual(posts, [])
        discharge.assert_not_called()
        self.assertIn("parking milestone", err)

    def test_an_unreadable_thread_refuses(self):
        code, discharge, posts, _ = self._defer(read_error=True)
        self.assertEqual(code, 1)
        self.assertEqual(posts, [])
        discharge.assert_not_called()

    def test_filing_path_guard_leaves_the_obligation_standing(self):
        """Step 4: at filing, a recorded plan grant refuses after the issue exists;
        nothing is posted and the obligation stands."""
        import argparse
        import ui_grant
        args = argparse.Namespace(repo=HRSE, handoff_exception="awaiting-ui-grant",
                                  handoff_exception_reason=UI_REASON, blocked_by=None,
                                  defer_existing=None)
        unfinished: list[str] = []
        with patch.object(ui_grant, "issue_comments", return_value=[_plan_record()]), \
             patch("gh_issue_common._run") as run, \
             patch("gh_issue.handoff_owed.discharge", return_value=1) as discharge, \
             contextlib.redirect_stderr(io.StringIO()) as err:
            ok = gh_issue._discharge_exception(
                args, 2933, f"https://github.com/{HRSE}/issues/2933", unfinished)
        self.assertFalse(ok)
        run.assert_not_called()
        discharge.assert_not_called()
        self.assertIn("STANDS", err.getvalue())
        self.assertEqual(len(unfinished), 1)

    def test_filing_off_a_home_repo_is_refused_before_create(self):
        with patch.object(sys, "argv", ["gh_issue.py", "--title", "t", "--repo",
                                        "kenekted/kenekted-platform", "--handoff-exception",
                                        "awaiting-ui-grant", "--handoff-exception-reason",
                                        UI_REASON]), \
             patch("gh_issue.create_issue") as created, \
             patch("gh_issue.fetch_milestones") as milestones, \
             contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as caught:
                gh_issue.main()
        self.assertEqual(caught.exception.code, 2)
        created.assert_not_called()
        milestones.assert_not_called()
        self.assertIn("no UI line is owed", err.getvalue())

    # harmonic-forge#1680 (operator D60): the reason declares the UI change.
    def test_a_reason_with_no_ui_change_line_is_refused(self):
        for reason in ("x", "**UI change:** none", "**UI change:** `none`", "**UI change:**   "):
            with self.subTest(reason=reason):
                code, discharge, posts, err = self._defer(
                    extra=["--handoff-exception", "awaiting-ui-grant",
                           "--handoff-exception-reason", reason])
                self.assertEqual(code, 2)
                self.assertEqual(posts, [])
                discharge.assert_not_called()
                self.assertIn("UI change", err)

    def test_filing_with_no_ui_change_line_is_refused_before_create(self):
        with patch.object(sys, "argv", ["gh_issue.py", "--title", "t", "--repo", HRSE,
                                        "--handoff-exception", "awaiting-ui-grant",
                                        "--handoff-exception-reason", "**UI change:** none"]), \
             patch("gh_issue.create_issue") as created, \
             contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as caught:
                gh_issue.main()
        self.assertEqual(caught.exception.code, 2)
        created.assert_not_called()
        self.assertIn("is `none`", err.getvalue())

    # Operator D139 (sticky-wicket PATCH, epoch-1 pass 2): no reread after the
    # clear. A grant recorded after the guard's read is the accepted race;
    # `ui_grant.py record` re-owes the handoff when it lands.
    def test_d139a_no_comments_read_follows_the_clear(self):
        """D139a: the guard read is the only check. A later read that would show
        the grant (or fail) is never made, on the already-posted shortcut and on
        a first claim: exit 0, one discharge, and no re-owe record."""
        import ui_grant
        posted = [{"login": "vitalharmony", "body": UI_EXCEPTION_HEADING + "\n\nx"}]
        for name, thread, rereads, posts_expected in (
                ("already posted", posted, [[_plan_record()]], 0),
                ("already posted, later read fails", posted,
                 [ui_grant.RecordRefused("`gh api` failed: 502")], 0),
                ("first claim", (), [[], [_plan_record()]], 1),
                ("first claim, later read fails", (),
                 [[], UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")], 1)):
            with self.subTest(path=name), \
                    patch("gh_issue.handoff_owed.record", return_value=True) as record:
                code, discharge, posts, err = self._defer(thread=thread, rereads=rereads)
                self.assertEqual(code, 0, err)
                self.assertEqual(len(posts), posts_expected)
                discharge.assert_called_once_with(HRSE, 2933)
                record.assert_not_called()

    def test_real_store_a_fresh_claim_clears(self):
        """The verdict's real-store test: no store stub."""
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "handoff_owed"
            with patch.object(gh_issue.handoff_owed, "OWED_DIR", store):
                _REAL_RECORD(HRSE, 2933, "u", key="s1")
            code, _d, _p, _e = self._defer(store=store)
            self.assertEqual(code, 0)
            with patch.object(gh_issue.handoff_owed, "OWED_DIR", store):
                self.assertEqual(gh_issue.handoff_owed.outstanding("s1"), [])

    def test_reowed_is_gone(self):
        """D139a: the re-owe result and its exit 3 are deleted, not dormant."""
        self.assertFalse(hasattr(gh_issue, "REOWED"))
        self.assertFalse(hasattr(gh_issue, "_clear_ui_deferral"))

    def test_m2_the_reason_classifier_agrees_with_the_handoff_check(self):
        """Sticky-wicket PATCH M2 parity: a reason value is claimable exactly when
        l1_post's handoff check, with an empty thread, sends it to the plan grant."""
        import l1_post
        corpus = ("none", "None.", "**none**", "`none`.", "<what changes>",
                  "{what is replaced}", "the board header is replaced; the old banner goes away")
        for value in corpus:
            with self.subTest(value=value):
                claimable = gh_issue.ui_change_refusal(f"**UI change:** {value}") is None
                body = f"## Handoff\n\n**UI change:** {value}\n\n### Issue\nx\n"
                with patch.object(l1_post.ui_grant.imc_waiver, "is_home_repo", return_value=True):
                    try:
                        l1_post.validate_ui_brand(body, HRSE, 2933, comments=[])
                        reason = ""
                    except SystemExit as exc:  # l1_post.fail's refusal
                        reason = str(exc.code)
                self.assertEqual(claimable, "no recorded UI plan grant" in reason, reason)

    def test_m3_defer_existing_with_title_is_refused(self):
        """Sticky-wicket PATCH M3: --defer-existing with the awaiting-ui-grant
        exception and --title exits 2 naming `drop --title`, with no gh call."""
        code, discharge, posts, err = self._defer(
            extra=["--title", "t", "--handoff-exception", "awaiting-ui-grant",
                   "--handoff-exception-reason", UI_REASON])
        self.assertEqual(code, 2)
        self.assertIn("drop --title", err)
        self.assertEqual(posts, [])
        discharge.assert_not_called()


class TestParkingMilestoneDeferral(unittest.TestCase):
    """harmonic-forge#1382: a filing into a parking milestone owes no handoff
    and requires an R-0352 deferral, posted before the obligation clears."""

    def _main(self, argv, milestones, post_rc=0):
        posts: list[list[str]] = []

        def run(cmd, check=False):
            posts.append(cmd)
            return _completed("", returncode=post_rc)

        with patch.object(sys, "argv", ["gh_issue.py", "--title", "t"] + argv), \
             patch("gh_issue.fetch_milestones", return_value=milestones), \
             patch("gh_issue.apply_project_identity"), \
             patch("gh_issue.create_issue",
                   return_value="https://github.com/o/r/issues/42") as created, \
             patch("gh_issue._route_at_filing", return_value=None), \
             patch("gh_issue.resolve_board_for_repo", return_value=(None, None)), \
             patch("gh_issue_common._run", side_effect=run), \
             patch("gh_issue.handoff_owed.record") as record, \
             patch("gh_issue.handoff_owed.discharge", return_value=1) as discharge, \
             contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                code = gh_issue.main()
            except SystemExit as exc:
                code = exc.code
        return code, created, record, discharge, posts, err.getvalue()

    def _comments(self, posts):
        return [c for c in posts if "comments" in " ".join(c)]

    def test_later_with_deferral_posts_it_then_clears_the_obligation(self):
        code, created, record, discharge, posts, _ = self._main(
            ["--repo", FORGE, *TO_LATER] + DEFER, FORGE_MILESTONES)
        self.assertEqual(code, 0)
        created.assert_called_once()
        record.assert_called_once()
        discharge.assert_called_once_with(FORGE, 42)
        comment = " ".join(self._comments(posts)[0])
        self.assertIn("R-0352 deferral", comment)
        self.assertIn("**Trigger:** 0.4 planning", comment)
        self.assertIn("**Owner:** operator", comment)

    def test_later_with_override_posts_both_comments(self):
        """Preclose pass 1 survivor 3: a parking filing with --no-prior-owner
        posts the override comment and the deferral comment."""
        code, created, _record, discharge, posts, err = self._main(
            ["--repo", FORGE, *TO_LATER, "--no-prior-owner", "r"] + DEFER,
            FORGE_MILESTONES)
        self.assertEqual(code, 0, err)
        created.assert_called_once()
        discharge.assert_called_once_with(FORGE, 42)
        bodies = [c[-1] for c in self._comments(posts)]
        self.assertEqual(len(bodies), 2, bodies)
        self.assertIn("body=Prior-owner override (R-0397): r", bodies)
        self.assertEqual(sum("R-0352 deferral" in b for b in bodies), 1, bodies)

    def test_later_without_deferral_is_refused_naming_the_flag(self):
        code, created, *_rest, err = self._main(
            ["--repo", FORGE, *TO_LATER], FORGE_MILESTONES)
        self.assertNotEqual(code, 0)
        created.assert_not_called()
        self.assertIn("Pick one route: --deferral-trigger", err)

    def test_a_half_deferral_is_refused(self):
        code, created, *_rest = self._main(
            ["--repo", FORGE, *TO_LATER,
             "--deferral-trigger", "x"], FORGE_MILESTONES)
        self.assertNotEqual(code, 0)
        created.assert_not_called()

    def test_parking_with_handoff_exception_is_refused(self):
        code, created, *_rest, err = self._main(
            ["--repo", FORGE, "--milestone", "0.4", "--handoff-exception",
             "parent-epic", "--handoff-exception-reason", "r"], {**FORGE_MILESTONES, "0.4": 3})
        self.assertNotEqual(code, 0)
        created.assert_not_called()
        self.assertIn("not --handoff-exception", err)

    def test_a_failed_deferral_post_leaves_the_obligation_standing(self):
        code, _created, record, discharge, *_ = self._main(
            ["--repo", FORGE, *TO_LATER] + DEFER,
            FORGE_MILESTONES, post_rc=1)
        self.assertEqual(code, 1)
        record.assert_called_once()
        discharge.assert_not_called()

    def test_a_failed_post_prints_the_retry_and_records_the_route(self):
        """Cluster verdict C2: the obligation carries the deferral route, and the
        failure names the --defer-existing retry, never a second filing."""
        code, _created, record, _discharge, _posts, err = self._main(
            ["--repo", FORGE, *TO_LATER] + DEFER, FORGE_MILESTONES, post_rc=1)
        self.assertEqual(code, 1)
        route = record.call_args.kwargs["route"]
        self.assertEqual((route["kind"], route["milestone"], route["owner"]),
                         ("deferral", "Later", "operator"))
        self.assertIn("--defer-existing 42", err)

    def test_current_release_filing_still_records_an_obligation(self):
        """AC3: `0.3` is the current release, so it owes a handoff as today."""
        code, created, record, discharge, posts, _ = self._main(
            ["--repo", FORGE, "--milestone", "0.3"], FORGE_MILESTONES)
        self.assertEqual(code, 0)
        record.assert_called_once()
        discharge.assert_not_called()
        self.assertEqual(self._comments(posts), [])

    def test_a_deferral_on_the_current_release_is_refused(self):
        code, created, *_rest = self._main(
            ["--repo", FORGE, "--milestone", "0.3"] + DEFER, FORGE_MILESTONES)
        self.assertNotEqual(code, 0)
        created.assert_not_called()

    def test_no_milestone_repo_is_inert(self):
        """AC1: with no open milestone, a filing records the obligation and
        posts nothing, whatever --milestone says."""
        code, created, record, discharge, posts, _ = self._main(
            ["--repo", FORGE, "--milestone", "Later"], {})
        self.assertEqual(code, 0)
        record.assert_called_once()
        discharge.assert_not_called()
        self.assertEqual(self._comments(posts), [])

    def test_a_title_that_is_no_release_is_refused(self):
        """harmonic-forge#2254: hrse's Platform took filings until 2026-12-27. The
        deferral pair does not open it either."""
        for extra in ([], ["--deferral-trigger", "t", "--deferral-owner", "o"]):
            with self.subTest(extra=extra):
                code, created, *_rest, out = self._main(
                    ["--repo", "vitalharmony/hrse", "--milestone", "Platform", *extra],
                    {"3.2": 1, "Platform": 3, "Later": 4})
                self.assertNotEqual(code, 0)
                created.assert_not_called()
                self.assertIn("it is not a numbered release", out)
                self.assertIn("or into 'Later'", out)

    def test_hrse_later_needs_a_deferral_too(self):
        """Operator ruling: the rule applies to every milestone-carrying repo."""
        code, created, *_rest = self._main(
            ["--repo", "vitalharmony/hrse", *TO_LATER],
            {"3.2": 1, "Later": 4})
        self.assertNotEqual(code, 0)
        created.assert_not_called()


class TestLaterIsAnIntakeTray(unittest.TestCase):
    """harmonic-forge#2151 (R-0485): `Later` never takes an epic or a child of one,
    and every refusal lists the open releases with their theses."""

    MILESTONES = {"0.10": 4, "Later": 2, "0.9": 3, "0.3": 1}
    LISTED = "0.3: gates\n0.9: modules\n0.10"

    def _main(self, *argv, milestones=None, descriptions_rc=0):
        def run(cmd, check=False):
            if cmd[2].endswith("/milestones"):
                return _completed("Later\tnot placed\n0.9\tmodules\n0.10\t\n0.3\tgates\n",
                                  returncode=descriptions_rc)
            return _completed("")

        with patch.object(sys, "argv", ["gh_issue.py", "--title", "t", "--repo", FORGE, *argv]), \
             patch("gh_issue.fetch_milestones",
                   return_value=self.MILESTONES if milestones is None else milestones), \
             patch("gh_issue.apply_project_identity"), \
             patch("gh_issue.create_issue",
                   return_value="https://github.com/o/r/issues/42") as created, \
             patch("gh_issue._route_at_filing", return_value=None), \
             patch("gh_issue.resolve_board_for_repo", return_value=(None, None)), \
             patch("gh_issue_common._run", side_effect=run), \
             patch("gh_issue.handoff_owed.record"), \
             patch("gh_issue.handoff_owed.discharge", return_value=1), \
             contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                code = gh_issue.main()
            except SystemExit as exc:
                code = exc.code
        return code, created, err.getvalue()

    def _refused(self, needle, *argv):
        code, created, err = self._main(*argv)
        self.assertEqual(code, 2, err)
        created.assert_not_called()
        self.assertIn(needle, err)
        self.assertIn(self.LISTED, err)
        self.assertNotIn("not placed", err)
        return err

    def test_an_epic_label_is_refused_beside_a_valid_deferral(self):
        for label in ("epic", "tooling,Epic"):
            with self.subTest(label=label):
                self._refused("an epic never goes into 'Later'",
                              *TO_LATER, *DEFER, "--labels", label)

    def test_the_parent_epic_exception_is_refused(self):
        self._refused("an epic never goes into 'Later'", *TO_LATER,
                      "--handoff-exception", "parent-epic", "--handoff-exception-reason", "r")

    def test_a_label_that_only_contains_the_word_is_no_epic(self):
        code, created, err = self._main(*TO_LATER, *DEFER, "--labels", "epicenter")
        self.assertEqual(code, 0, err)
        created.assert_called_once()

    def test_a_child_of_an_epic_is_refused(self):
        self._refused("a child of an epic never goes into 'Later'",
                      "--milestone", "Later", "--parent", "2153", *DEFER)

    def test_later_without_parent_is_refused(self):
        err = self._refused("--parent none", "--milestone", "Later", *DEFER)
        self.assertIn("what is missing", err)
        self.assertIn("who decides", err)

    def test_parent_none_and_the_deferral_pair_file_it(self):
        code, created, err = self._main(*TO_LATER, *DEFER)
        self.assertEqual(code, 0, err)
        self.assertEqual(created.call_args.args[4], 2)

    def test_parent_none_is_read_in_any_case(self):
        code, created, err = self._main("--milestone", "Later", "--parent", " None ", *DEFER)
        self.assertEqual(code, 0, err)
        created.assert_called_once()

    def test_parent_is_ignored_in_a_repo_with_no_milestones(self):
        code, created, err = self._main("--milestone", "0.3", "--parent", "none", milestones={})
        self.assertEqual(code, 0, err)
        created.assert_called_once()

    def test_parent_has_no_use_in_a_numbered_release(self):
        code, created, err = self._main("--milestone", "0.3", "--parent", "2153")
        self.assertEqual(code, 2, err)
        created.assert_not_called()
        self.assertIn("--parent applies only to --milestone Later", err)

    def test_a_repo_with_no_milestones_still_files(self):
        code, created, err = self._main("--milestone", "Later", milestones={})
        self.assertEqual(code, 0, err)
        created.assert_called_once()

    def test_a_missing_or_unknown_milestone_lists_the_releases_and_never_later(self):
        err = self._refused("--milestone is required")
        self.assertNotIn("Later", err)
        self._refused("is not an open milestone", "--milestone", "9.9")

    @unittest.skipUnless(shutil.which("jq"), "needs jq")
    def test_the_thesis_program(self):
        """The jq program itself, on GitHub's own field names."""
        answer = json.dumps([
            {"title": title, "number": 1, "url": "u", "state": "open", "description": thesis}
            for title, thesis in (("Later", "not placed"), ("0.10", None),
                                  ("0.9", "a\u2028b\x85c"), ("0.3", "gates"))])

        def run(cmd, check=False):
            return subprocess.run(["jq", "-r", cmd[-1]], input=answer, text=True, capture_output=True, check=True)

        with patch("gh_issue_common._run", side_effect=run):
            self.assertEqual(gh_issue.release_lines(FORGE, self.MILESTONES),
                             "0.3: gates\n0.9: a\u2028b\x85c\n0.10")

    def test_theses_that_cannot_be_read_leave_the_titles(self):
        code, created, err = self._main(descriptions_rc=1)
        self.assertEqual(code, 2, err)
        created.assert_not_called()
        self.assertIn("Open releases:\n0.3\n0.9\n0.10", err)

    def test_the_help_never_recommends_later(self):
        with patch.object(sys, "argv", ["gh_issue.py", "--help"]), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit):
                gh_issue.main()
        text = " ".join(out.getvalue().split())
        self.assertNotIn("Use 'Later'", text)
        self.assertNotIn("not yet placed", text)
        self.assertIn("Every issue goes into a numbered release", text)


class TestPostCreateFailureTable(unittest.TestCase):
    """harmonic-forge#1382 sticky-wicket tripwire, for the category: each row fails
    ONE post-create step and asserts every other step still ran (`add_to_board`
    with the requested Tier/Theme/Venture), exit 1, and the step's repair in stderr.
    `test_every_post_create_step_has_a_row` fails for a new step with no row."""

    BOARD_ARGS = ["--tier", "fast", "--theme", "Tooling", "--venture", "Platform"]
    PARKING = ["--repo", FORGE, *TO_LATER] + DEFER
    EXCEPTION = ["--repo", FORGE, "--milestone", "0.3", "--handoff-exception",
                 "parent-epic", "--handoff-exception-reason", "children carry it"]
    OVERRIDE = ["--repo", FORGE, "--milestone", "0.3", "--no-prior-owner", "r"]

    #: step -> (call in `main()`, argv, failure, repair text, later steps run: all do, 2026-11-25).
    ROWS = {
        "record": ("handoff_owed.record", PARKING, "record", "--defer-existing 42", True),
        "deferral": ("_post_deferral", PARKING, "post", "--defer-existing 42", True),
        "exception": ("_discharge_exception", EXCEPTION, "post", "Re-run the comment", True),
        # harmonic-forge#1825 (operator decision 38): the R-0397 override comment.
        "override": ("_post_comment", OVERRIDE, "post",
                     "post the R-0397 override reason printed above as a comment on "
                     "https://github.com/o/r/issues/42 by hand",
                     True),
        "board": ("add_to_board", PARKING, "board", "board add or field write", True),
    }
    #: Post-create calls that are fail-open or cannot fail the filing, so they
    #: need no row. A new call belongs in ROWS or here, with the reason.
    NOT_FAILURE_STEPS = {
        "_issue_number",               # pure parse of the URL
        "_route_at_filing",            # fail-open; appends its own unfinished checkpoint entry (#1578)
        "_record_escape",              # fail-open by contract (harmonic-forge#1248)
        "resolve_board_for_repo",      # a lookup; an unmapped repo is a reported unfinished step
        # The single exit. harmonic-forge#1751: it writes and posts a
        # --handoff-file filing's handoff last, each miss one unfinished entry
        # (test_gh_issue_handoff_file.py's OwedOnFailure rows).
        "_handoff_then_exit",
        "_filled_path", "_handoff_route",  # the filled path and its owed route (#1751)
        # F1751 preclose pass 1: the filled handoff is written before the route
        # is recorded; a miss is one unfinished entry and a route naming no file
        # (OwedOnFailure.test_an_existing_filled_file_is_never_named_by_the_route).
        "_write_filled",
        "_contained", "_discharge_repair", "_repair",  # the AC3 wrapper; repair text (#1578)
        "_deferral_retry", "_requested", "_not_attempted",  # repair and summary text (#1578 P2/P3)
        "handoff_owed.discharge_command",  # the parked route's repair text (harmonic-forge#1749)
    }

    def _drive(self, argv, fail, run_error=None, resolve_error=None):
        posts: list[list[str]] = []

        def run(cmd, check=False):
            posts.append(cmd)
            if run_error is not None:
                raise run_error
            return _completed("", returncode=1 if fail == "post" else 0)

        resolve = ({"side_effect": resolve_error} if resolve_error is not None
                   else {"return_value": ("o", "1")})

        with patch.object(sys, "argv", ["gh_issue.py", "--title", "t"] + argv + self.BOARD_ARGS), \
             patch("gh_issue.fetch_milestones", return_value=FORGE_MILESTONES), \
             patch("gh_issue.apply_project_identity"), \
             patch("gh_issue.create_issue", return_value="https://github.com/o/r/issues/42"), \
             patch("gh_issue._route_at_filing", return_value=None) as route, \
             patch("gh_issue.resolve_board_for_repo", **resolve), \
             patch("gh_issue_common._run", side_effect=run), \
             patch("gh_issue.handoff_owed.record", return_value=fail != "record") as record, \
             patch("gh_issue.handoff_owed.discharge", return_value=1) as discharge, \
             patch("gh_issue.add_to_board", return_value=fail != "board") as board, \
             contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(io.StringIO()) as err:
            code = gh_issue.main()
        comments = [c for c in posts if "comments" in " ".join(c)]
        return code, err.getvalue(), {"record": record, "route": route, "board": board,
                                      "discharge": discharge, "comments": comments}

    def test_every_post_create_failure_runs_the_rest(self):
        for step, (_call, argv, fail, repair, later_run) in self.ROWS.items():
            with self.subTest(step=step):
                code, err, ran = self._drive(argv, fail)
                self.assertEqual(code, 1, err)
                lines = err.splitlines()  # harmonic-forge#1578 AC5: on the line after its ERROR
                after = [b for a, b in zip(lines, lines[1:]) if "ERROR: the handoff obligation" in a]
                self.assertIn(repair, after[0] if step == "record" else err)
                ran["record"].assert_called_once()
                ran["route"].assert_called_once()
                self.assertEqual(len(ran["comments"]), 1)  # the deferral/exception post ran
                if later_run:
                    ran["board"].assert_called_once()
                    self.assertEqual(ran["board"].call_args.args[3:6],
                                     ("fast", "Tooling", "Platform"))
                    self.assertIn("post-create step(s) did not finish", err)
                else:
                    ran["board"].assert_not_called()

    def test_a_gh_that_cannot_start_is_a_failed_post_not_a_crash(self):
        """Post-verdict finding 0: an OSError from spawning gh, on either the
        deferral or the exception post, still lets the board run, exit 1."""
        for argv in (self.PARKING, self.EXCEPTION):
            with self.subTest(argv=argv[3]):
                code, err, ran = self._drive(argv, None, run_error=OSError("could not start gh"))
                self.assertEqual(code, 1, err)
                self.assertIn("could not start gh", err)
                ran["board"].assert_called_once()

    def test_an_unmapped_board_is_an_unfinished_step(self):
        """Post-verdict finding 4: an unmapped repo is listed with the earlier
        failures in the one summary, not an exit that hides them."""
        code, err, _ran = self._drive(self.PARKING, "post",
                                      resolve_error=SystemExit("[GH] No project board mapped"))
        self.assertEqual(code, 1, err)
        self.assertIn("2 post-create step(s) did not finish", err)
        self.assertIn("board resolution", err)
        self.assertIn("R-0352 deferral", err)

    def test_every_post_create_step_has_a_row(self):
        """The enumeration: each gh_issue/handoff_owed call made after
        `create_issue` is a row or a named non-failure step, and every row runs
        only as `_contained`'s callable argument (harmonic-forge#1578)."""
        import ast
        import inspect
        steps = (gh_issue._after_create, gh_issue._board_then_exit)
        tree = ast.parse(inspect.getsource(gh_issue.main))
        create_line = next(n.lineno for n in ast.walk(tree) if isinstance(n, ast.Call)
                           and isinstance(n.func, ast.Name) and n.func.id == "create_issue")

        def name(f):
            if isinstance(f, ast.Name) and f.id in _GH_ISSUE_FUNCTIONS:
                return f.id
            if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "gh_issue_common":
                return f.attr
            if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "handoff_owed":
                return f"handoff_owed.{f.attr}"
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and n.lineno > create_line]
        for step in steps:
            calls += [n for n in ast.walk(ast.parse(inspect.getsource(step))) if isinstance(n, ast.Call)]
        found = {name(n.func) for n in calls} - {None} - {step.__name__ for step in steps}
        contained = {name(n.args[3]) for n in calls if name(n.func) == "_contained"}
        rows = {call for call, *_ in self.ROWS.values()}
        self.assertEqual((rows & found, rows - contained), (set(), set()), "a row step runs bare")
        self.assertEqual((found | contained) - rows - self.NOT_FAILURE_STEPS, set(),
                         "a new post-create step needs a row in ROWS (or a reasoned "
                         "entry in NOT_FAILURE_STEPS)")
        self.assertEqual((rows | self.NOT_FAILURE_STEPS) - found - contained, set(),
                         "a listed step is no longer called after create_issue")


class TestTierWriteFailureIsLoud(unittest.TestCase):
    """harmonic-forge#263. A tier that was asked for and not written must not
    exit 0 -- the model-tier gate reads an unset Tier as 'does not escalate',
    so the silent outcome is the unsafe one."""

    def _ctx(self):
        return {"project_id": "PVT_project", "fields": json.loads(FIELDS_JSON)["fields"]}

    def test_failed_tier_write_makes_add_to_board_fail(self):
        """AC1, at the level main() branches on."""
        with patch("gh_issue_common._run", return_value=_completed('{"id":"IT_1"}')), \
             patch("gh_issue_board_write._fetch_project_context", return_value=self._ctx()), \
             patch("gh_issue_board_write._set_single_select", return_value=True), \
             patch("gh_issue_board_write._set_tier", return_value=False):
            self.assertFalse(gh_issue.add_to_board("https://x/1", "o", "1", "fast"))

    def test_successful_tier_write_still_succeeds(self):
        with patch("gh_issue_common._run", return_value=_completed('{"id":"IT_1"}')), \
             patch("gh_issue_board_write._fetch_project_context", return_value=self._ctx()), \
             patch("gh_issue_board_write._set_single_select", return_value=True), \
             patch("gh_issue_board_write._set_tier", return_value=True):
            self.assertTrue(gh_issue.add_to_board("https://x/1", "o", "1", "fast"))

    def test_no_tier_requested_is_unaffected(self):
        """AC4: omitting --tier must still exit 0."""
        with patch("gh_issue_common._run", return_value=_completed('{"id":"IT_1"}')), \
             patch("gh_issue_board_write._fetch_project_context", return_value=self._ctx()), \
             patch("gh_issue_board_write._set_single_select", return_value=True), \
             patch("gh_issue_board_write._set_tier", return_value=False) as tier:
            self.assertTrue(gh_issue.add_to_board("https://x/1", "o", "1", None))
        tier.assert_not_called()

    def test_failure_message_names_the_repair_command(self):
        """AC3. Every id is resolved by the time the write fails, so the
        failing invocation is itself the fix."""
        fields = json.loads(FIELDS_JSON)["fields"]
        with patch("gh_issue_common._run", return_value=_completed("", returncode=1)), \
             patch("sys.stderr") as err:
            ok = gh_issue._set_tier("IT_1", "PVT_project", fields, "fast", owner="vitalharmony")
        self.assertFalse(ok)
        printed = "".join(str(c) for c in err.write.call_args_list)
        self.assertIn("gh project item-edit", printed)
        self.assertIn("OPT_fast", printed)
        self.assertIn("IT_1", printed)


class TestUnmappedRepoFailsLoudly(unittest.TestCase):
    """harmonic-forge#107 supersedes harmonic-forge#263's no-board branch.

    #263 made `--tier` with no board configured exit non-zero, because a
    routing signal was being requested and silently dropped. With an
    exhaustive repo->board map that state is no longer reachable by
    configuration -- an unmapped repo fails before board-add is attempted.
    The invariant #263 established still holds and is asserted here: the
    issue is created first and is never rolled back.
    """

    def _main(self, argv):
        env = {k: v for k, v in os.environ.items()
               if k not in ("GH_PROJECT_OWNER", "GH_PROJECT_NUMBER")}
        with patch.dict(os.environ, env, clear=True), \
             patch.object(sys, "argv", argv), \
             patch("gh_issue.fetch_milestones", return_value={}), \
             patch("gh_issue.apply_project_identity"), \
             patch("gh_issue.create_issue", return_value=NUMBERED_URL) as created:
            try:
                return gh_issue.main(), created
            except SystemExit as exc:
                return exc, created

    def test_unmapped_repo_exits_rather_than_guessing(self):
        """Still loud and non-zero; since the harmonic-forge#1382 post-verdict
        check it is reported with the other unfinished steps, not raised."""
        with contextlib.redirect_stderr(io.StringIO()) as err:
            result, _ = self._main(["gh_issue.py", "--repo", "o/r", "--title", "t"])
        self.assertEqual(result, 1)
        self.assertIn("No project board mapped", err.getvalue())
        self.assertIn("board resolution", err.getvalue())

    def test_issue_is_still_created_before_the_failure(self):
        """harmonic-forge#263 AC2 -- a filed issue with a missing field beats
        a lost issue, and that holds for a missing board too."""
        _, created = self._main(["gh_issue.py", "--repo", "o/r", "--title", "t",
                                 "--tier", "fast"])
        created.assert_called_once()

    def test_mapped_repo_does_not_fail(self):
        with patch("gh_issue.add_to_board", return_value=True):
            result, _ = self._main(["gh_issue.py", "--repo", "vitalharmony/hrse",
                                    "--title", "t"])
        self.assertEqual(result, 0)


class TestIdentityAppliedBeforeAnyGithubCall(unittest.TestCase):
    """harmonic-forge#804: `main` acts as the repo's registered account before the
    first `gh` call, so the issue is filed as that account."""

    def test_identity_is_applied_before_the_issue_is_created(self):
        order = unittest.mock.Mock()
        env = {k: v for k, v in os.environ.items()
               if k not in ("GH_PROJECT_OWNER", "GH_PROJECT_NUMBER")}
        with patch.dict(os.environ, env, clear=True), \
             patch.object(sys, "argv", ["gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t"]), \
             patch("gh_issue.fetch_milestones", return_value={}), \
             patch("gh_issue.add_to_board", return_value=True), \
             patch("gh_issue.apply_project_identity", order.identity), \
             patch("gh_issue.create_issue", order.create) as _:
            order.create.return_value = NUMBERED_URL
            gh_issue.main()
        names = [c[0] for c in order.mock_calls]
        self.assertLess(names.index("identity"), names.index("create"))
        order.identity.assert_called_once_with("vitalharmony/hrse")


class TestUnregisteredRepoRefusedBeforeFiling(unittest.TestCase):
    """harmonic-forge#804: a repo with no `projects.toml` entry has no registered
    account, and the tool never falls back to the global login. Unlike the
    board-mapping failure above (which happens after the issue exists), this one is
    knowable from the manifest alone, so nothing is filed."""

    def test_nothing_is_created(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("GH_PROJECT_OWNER", "GH_PROJECT_NUMBER")}
        with patch.dict(os.environ, env, clear=True), \
             patch.object(sys, "argv", ["gh_issue.py", "--repo", "o/r", "--title", "t"]), \
             patch("gh_issue.fetch_milestones", return_value={}), \
             patch("gh_issue.create_issue", return_value=NUMBERED_URL) as created:
            with self.assertRaises(Exception) as caught:
                gh_issue.main()
        created.assert_not_called()
        self.assertIn("refusing to fall back", str(caught.exception))


class TestHalfOverrideValidatedBeforeCreate(unittest.TestCase):
    """harmonic-forge#329: a half-override (--project-owner without
    --project-number, or vice versa) is knowable from argv alone -- it must
    never let create_issue() run first, unlike an unmapped repo (above),
    which #263 AC2 requires still create the issue."""

    def _main(self, argv):
        """argparse's parser.error() writes to stderr and exits with a bare
        code, unlike resolve_board_for_repo's SystemExit(message) above --
        capture stderr rather than asserting on str(SystemExit)."""
        stderr = io.StringIO()
        with patch.object(sys, "argv", argv), \
             patch("gh_issue.fetch_milestones", return_value={}), \
             patch("gh_issue.create_issue", return_value=NUMBERED_URL) as created, \
             contextlib.redirect_stderr(stderr):
            try:
                return gh_issue.main(), created, stderr.getvalue()
            except SystemExit as exc:
                return exc, created, stderr.getvalue()

    def test_owner_without_number_refuses_before_create_issue(self):
        result, created, stderr = self._main([
            "gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t",
            "--project-owner", "someone",
        ])
        self.assertIsInstance(result, SystemExit)
        self.assertIn("must be given together", stderr)
        created.assert_not_called()

    def test_number_without_owner_refuses_before_create_issue(self):
        result, created, stderr = self._main([
            "gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t",
            "--project-number", "9",
        ])
        self.assertIsInstance(result, SystemExit)
        self.assertIn("must be given together", stderr)
        created.assert_not_called()

    def test_both_together_is_not_a_half_override(self):
        with patch("gh_issue.add_to_board", return_value=True):
            result, created, _ = self._main([
                "gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t",
                "--project-owner", "someone", "--project-number", "9",
            ])
        self.assertEqual(result, 0)
        created.assert_called_once()


class TestRepoBoardMap(unittest.TestCase):
    """harmonic-forge#107: the board follows the repo, not the ambient shell."""

    def test_every_known_repo_maps(self):
        self.assertEqual(gh_issue.resolve_board_for_repo("vitalharmony/hrse"),
                         ("vitalharmony", "1"))
        self.assertEqual(gh_issue.resolve_board_for_repo("vitalharmony/harmonic-forge"),
                         ("vitalharmony", "3"))
        self.assertEqual(gh_issue.resolve_board_for_repo("vitalharmony/cymagraph-infra"),
                         ("vitalharmony", "1"))
        # Board #4, not #1, since 2026-09-10: openclaw is a prototyping ground
        # that feeds the products and ships in none of them, so it is its own
        # venture rather than CymaGraph work. A board is per venture, not per
        # repo -- which is also why cymagraph-infra above legitimately shares
        # hrse's #1.
        self.assertEqual(gh_issue.resolve_board_for_repo("vitalharmony/openclaw-projects"),
                         ("vitalharmony", "4"))

    def test_unmapped_repo_fails_loudly(self):
        """A default would reintroduce the silent misroute this issue fixes."""
        with self.assertRaises(SystemExit) as caught:
            gh_issue.resolve_board_for_repo("vitalharmony/brand-new")
        msg = str(caught.exception)
        self.assertIn("No project board mapped", msg)
        self.assertIn("vitalharmony/brand-new", msg)
        self.assertIn("REPO_BOARDS", msg)

    def test_forge_and_hrse_do_not_share_a_board(self):
        """The actual 2026-07-25 incident: forge issues landed on board #1."""
        self.assertNotEqual(
            gh_issue.resolve_board_for_repo("vitalharmony/hrse")[1],
            gh_issue.resolve_board_for_repo("vitalharmony/harmonic-forge")[1],
        )

    def test_a_mixed_case_repo_still_resolves(self):
        """harmonic-forge#800: REPO_BOARDS keys are lowercased by
        manifest.normalize_repo, but every repo onboarded before LeasePAL
        happened to be all-lowercase already, so an exact-match lookup here
        never surfaced the mismatch. `--repo` is a real GitHub owner/name,
        and GitHub repo names are case-insensitive, so the mixed-case form a
        human actually types must resolve too."""
        self.assertEqual(
            gh_issue.resolve_board_for_repo("LeasePAL-ML/LeasePAL-App-Prototype"),
            ("LeasePAL-ML", "1"))


class TestBoardResolutionIgnoresAmbientEnv(unittest.TestCase):
    """The bug: $GH_PROJECT_* from the invoking shell decided the board."""

    def _main(self, argv, env):
        with patch.dict(os.environ, env, clear=False), \
             patch.object(sys, "argv", argv), \
             patch("gh_issue.fetch_milestones", return_value={}), \
             patch("gh_issue.create_issue", return_value=NUMBERED_URL), \
             patch("gh_issue.add_to_board", return_value=True) as add:
            gh_issue.main()
        return add

    def test_hrse_env_does_not_misroute_a_forge_issue(self):
        add = self._main(
            ["gh_issue.py", "--repo", "vitalharmony/harmonic-forge", "--title", "t"],
            {"GH_PROJECT_OWNER": "vitalharmony", "GH_PROJECT_NUMBER": "1"},
        )
        self.assertEqual(add.call_args[0][2], "3", "must use forge's board, not the shell's")

    def test_explicit_override_still_wins(self):
        add = self._main(
            ["gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t",
             "--project-owner", "someone", "--project-number", "9"],
            {},
        )
        self.assertEqual(add.call_args[0][1:3], ("someone", "9"))

    def test_half_an_override_is_an_error(self):
        with self.assertRaises(SystemExit):
            self._main(
                ["gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t",
                 "--project-number", "9"],
                {},
            )


class TestSetSingleSelectSharedHelper(unittest.TestCase):
    """harmonic-forge#308: _set_tier must delegate to the shared helper, not
    keep its own copy of the match/edit/error shape."""

    def test_set_tier_delegates_to_set_single_select(self):
        fields = json.loads(FIELDS_JSON)["fields"]
        with patch("gh_issue_board_write._set_single_select", return_value=True) as shared:
            ok = gh_issue._set_tier("IT_1", "PVT_1", fields, "fast", owner="vitalharmony")
        self.assertTrue(ok)
        shared.assert_called_once_with("IT_1", "PVT_1", fields, "Tier", "fast", owner="vitalharmony",
                                       rest_item=None, resolve_project_id=None)

    def test_case_insensitive_match_still_works_through_the_shared_path(self):
        fields = json.loads(FIELDS_JSON)["fields"]
        with patch("gh_issue_common._run", return_value=_completed("")) as m:
            ok = gh_issue._set_tier("IT_1", "PVT_1", fields, "FAST", owner="vitalharmony")
        self.assertTrue(ok)
        self.assertIn("OPT_fast", m.call_args[0][0])

    def test_unmatched_value_lists_available_options(self):
        """New AC (harmonic-forge#308): unlike the old _set_tier, an
        unmatched value must print the real options read from the board,
        not just fail silently."""
        fields = json.loads(FIELDS_JSON)["fields"]
        with patch("gh_issue_common._run") as run, patch("sys.stderr") as err:
            ok = gh_issue._set_single_select("IT_1", "PVT_1", fields, "Theme", "Nonexistent", owner="vitalharmony")
        self.assertFalse(ok)
        run.assert_not_called()
        printed = "".join(str(c) for c in err.write.call_args_list)
        self.assertIn("Career", printed)
        self.assertIn("Cy", printed)
        self.assertIn("Tooling", printed)

    def test_missing_field_returns_false_without_calling_run(self):
        fields = [{"name": "Status", "id": "F_status", "options": []}]
        with patch("gh_issue_common._run") as run:
            ok = gh_issue._set_single_select("IT_1", "PVT_1", fields, "Theme", "Career", owner="vitalharmony")
        self.assertFalse(ok)
        run.assert_not_called()

    def test_theme_and_venture_both_write_correctly(self):
        fields = json.loads(FIELDS_JSON)["fields"]
        with patch("gh_issue_common._run", return_value=_completed("")) as m:
            self.assertTrue(gh_issue._set_single_select("IT_1", "PVT_1", fields, "Theme", "Cy", owner="vitalharmony"))
        self.assertIn("OPT_cy", m.call_args[0][0])
        with patch("gh_issue_common._run", return_value=_completed("")) as m:
            self.assertTrue(gh_issue._set_single_select("IT_1", "PVT_1", fields, "Venture", "Platform", owner="vitalharmony"))
        self.assertIn("OPT_platform", m.call_args[0][0])


class TestThemeVentureWriteFailureIsLoud(unittest.TestCase):
    """Same hard-fail shape as TestTierWriteFailureIsLoud, for Theme/Venture
    (harmonic-forge#308) -- an unset required reporting-slice field must not
    exit 0, matching hrse#966's requirement."""

    def _ctx(self):
        return {"project_id": "PVT_project", "fields": json.loads(FIELDS_JSON)["fields"]}

    @staticmethod
    def _status_ok(fail_fields=()):
        """harmonic-forge#329: Status now shares `_set_single_select` with
        Tier/Theme/Venture, so a blanket True/False return would also flip
        the Status call these tests don't intend to exercise. Status always
        succeeds here; only the named field(s) fail."""
        def effect(item_id, project_id, fields, field_name, value, **kwargs):
            return field_name not in fail_fields
        return effect

    def test_failed_theme_write_makes_add_to_board_fail(self):
        with patch("gh_issue_common._run", return_value=_completed('{"id":"IT_1"}')), \
             patch("gh_issue_board_write._fetch_project_context", return_value=self._ctx()), \
             patch("gh_issue_board_write._set_single_select", side_effect=self._status_ok(fail_fields=("Theme",))):
            self.assertFalse(gh_issue.add_to_board("https://x/1", "o", "1", None, theme="Career"))

    def test_failed_venture_write_makes_add_to_board_fail(self):
        with patch("gh_issue_common._run", return_value=_completed('{"id":"IT_1"}')), \
             patch("gh_issue_board_write._fetch_project_context", return_value=self._ctx()), \
             patch("gh_issue_board_write._set_single_select", side_effect=self._status_ok(fail_fields=("Venture",))):
            self.assertFalse(gh_issue.add_to_board("https://x/1", "o", "1", None, venture="CymaGraph"))

    def test_successful_theme_and_venture_write_succeeds(self):
        with patch("gh_issue_common._run", return_value=_completed('{"id":"IT_1"}')), \
             patch("gh_issue_board_write._fetch_project_context", return_value=self._ctx()), \
             patch("gh_issue_board_write._set_single_select", return_value=True):
            self.assertTrue(gh_issue.add_to_board(
                "https://x/1", "o", "1", None, theme="Career", venture="CymaGraph"))

    def test_no_theme_or_venture_requested_is_unaffected(self):
        with patch("gh_issue_common._run", return_value=_completed('{"id":"IT_1"}')), \
             patch("gh_issue_board_write._fetch_project_context", return_value=self._ctx()), \
             patch("gh_issue_board_write._set_single_select", side_effect=self._status_ok()) as shared:
            self.assertTrue(gh_issue.add_to_board("https://x/1", "o", "1", None))
        called_fields = [c.args[3] for c in shared.call_args_list]
        self.assertEqual(called_fields, ["Status"])


class TestNoBoardConfiguredHardFailsForThemeVenture(unittest.TestCase):
    """Same shape as the --tier case in main()'s 'no project board configured'
    branch, generalized: harmonic-forge#308 must not let --theme/--venture
    silently no-op just because --tier is the only one currently checked.

    This branch is reachable only when `resolve_board_for_repo` itself
    returns an empty board (never true for a mapped repo, by design) --
    mocked directly rather than routed through an unmapped repo string,
    which hits `resolve_board_for_repo`'s own SystemExit first and never
    reaches this branch at all (found while writing this test: the branch
    was already untested before this change, for the pre-existing --tier
    case too)."""

    def _main(self, argv):
        env = {k: v for k, v in os.environ.items()
               if k not in ("GH_PROJECT_OWNER", "GH_PROJECT_NUMBER")}
        with patch.dict(os.environ, env, clear=True), \
             patch.object(sys, "argv", argv), \
             patch("gh_issue.fetch_milestones", return_value={}), \
             patch("gh_issue.create_issue", return_value=NUMBERED_URL), \
             patch("gh_issue.resolve_board_for_repo", return_value=("", "")):
            try:
                return gh_issue.main()
            except SystemExit as exc:
                return exc

    def test_theme_requested_with_no_board_exits_nonzero(self):
        result = self._main(["gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t", "--theme", "Career"])
        self.assertNotEqual(result, 0)

    def test_venture_requested_with_no_board_exits_nonzero(self):
        result = self._main(["gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t", "--venture", "CymaGraph"])
        self.assertNotEqual(result, 0)

    def test_neither_requested_with_no_board_exits_zero(self):
        result = self._main(["gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t"])
        self.assertEqual(result, 0)


class TestThemeVentureCliWiring(unittest.TestCase):
    """--theme/--venture must actually reach add_to_board, not just parse."""

    def test_both_flags_flow_through_to_add_to_board(self):
        with patch.object(sys, "argv", ["gh_issue.py", "--repo", "vitalharmony/hrse",
                                        "--title", "t", "--theme", "Career", "--venture", "CymaGraph"]), \
             patch("gh_issue.fetch_milestones", return_value={}), \
             patch("gh_issue.create_issue", return_value=NUMBERED_URL), \
             patch("gh_issue.add_to_board", return_value=True) as add:
            gh_issue.main()
        self.assertEqual(add.call_args[0][4], "Career")
        self.assertEqual(add.call_args[0][5], "CymaGraph")


class TestFindRetiredCitations(unittest.TestCase):
    """harmonic-forge#379. Unit-level: the matcher itself, no gh_issue.main()."""

    def test_backtick_quoted_retired_artifact_is_found(self):
        hits = gh_issue.find_retired_citations(
            "Still references `board_sync.py` for reconciliation."
        )
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0][0], "board_sync.py")
        self.assertIn("hrse#839", hits[0][1])

    def test_retired_gemini_cli_path_is_flagged(self):
        """harmonic-forge#1113 AC4: a body naming the deleted extension
        directory is flagged as the retired Gemini CLI."""
        hits = gh_issue.find_retired_citations(
            "Reinstall the extension under `tools/gemini/` for Lane 3."
        )
        self.assertEqual([h[0] for h in hits], ["tools/gemini/"])
        self.assertIn("harmonic-forge#1113", hits[0][1])

    #: harmonic-forge#1113 AC4. A permanent literal list -- never computed
    #: from git, so it cannot go vacuous after merge (preclose pass 2).
    GEMINI_CLI_DELETED_PATHS = (
        "GEMINI.md",
        "prompts/gemini-gem-harmonic-architect-co-pilot.md",
        "prompts/gemini-gem-harmonic-forge.md",
        "tools/gemini/install-lane3-context-extension",
        "tools/gemini/lane3-context/gemini-extension.json",
        "tools/gemini/lane3-context/lane3_context_mcp.py",
        "tools/lane/gemini-probe-deny.toml",
        "tools/lane/gemini-read-only-deny.toml",
        "tools/lane/policies/canary/run_canary.py",
        "tools/lane/policies/gemini-lane1.toml",
        "tools/lane/policies/gemini-lane2.toml",
        "tools/lane/policies/gemini-lane3.toml",
        "tools/lane/test_lane3_context_mcp.py",
    )
    GEMINI_CLI_DESCENDANT = "tools/gemini/lane3-context/README.md"
    #: Command forms executed against the matcher in preclose passes 1 and 2.
    GEMINI_CLI_COMMAND_FORMS = (
        "lane3 --agent gemini",
        "LANE_CLI=gemini lane3",
        "cross_family_call.sh --caller gemini --families 2",
        "cross_family_call.sh --families 3 --mode verify",
        "lane3 --agent=gemini",
        "lane3 --agent gemini; echo done",
        "cat GEMINI.md",
        "cat tools/gemini/lane3-context/gemini-extension.json",
    )

    def test_gemini_cli_coverage_tuple_is_flagged(self):
        """harmonic-forge#1113 AC4: every deleted path, a descendant, and
        every executed command form is flagged. Never skips."""
        spans = (self.GEMINI_CLI_DELETED_PATHS + (self.GEMINI_CLI_DESCENDANT,)
                 + self.GEMINI_CLI_COMMAND_FORMS)
        for span in spans:
            with self.subTest(span=span):
                hits = gh_issue.find_retired_citations(f"See `{span}`.")
                self.assertTrue(hits)
                self.assertTrue(all("harmonic-forge#1113" in n for _, n in hits))

    def test_gemini_cli_coverage_tuple_names_every_deleted_path(self):
        """The literal tuple is the full deletion set: 13 paths, and every
        Gemini CLI file key in retired_artifacts.py is in it."""
        from retired_artifacts import RETIRED_ARTIFACTS, _GEMINI_CLI_RETIRED
        self.assertEqual(len(set(self.GEMINI_CLI_DELETED_PATHS)), 13)
        file_keys = {k for k, v in RETIRED_ARTIFACTS.items()
                     if v == _GEMINI_CLI_RETIRED and not k.endswith("/")}
        self.assertLessEqual(file_keys, set(self.GEMINI_CLI_DELETED_PATHS))

    #: harmonic-forge#1113 reforge pass 1: the boundary matrix. Every path
    #: key (13 deleted files plus the tools/gemini/ directory key) and every
    #: command fragment, under every prefix, wrapper and quoting form.
    _PATH_PREFIXES = ("", "~/harmonic-forge/", "harmonic-forge/", "./",
                      "../", "/home/x/harmonic-forge/")
    _PATH_WRAPS = ("{}", "cat {}", "ls {}/", '"{}"', "'{}'", "{}:12",
                   "{}, then", "({})", "{}; echo")
    _FRAGMENT_MUST_FLAG = (
        "lane3 --agent gemini", "lane3 --agent=gemini", 'lane3 --agent "gemini"',
        "lane3 --agent='gemini'", "lane3 --agent 'gemini'", "lane3 --agent gemini; x",
        "--caller gemini", '--caller "gemini"', "--caller='gemini'",
        "--families 3", "--families=3", '--families "3"', "--families '3'",
        "--families 3 --mode verify", "LANE_CLI=gemini lane3",
        'LANE_CLI="gemini" lane3', "LANE_CLI='gemini' lane3",
        "(lane3 --agent gemini)", "lane3  --agent  gemini", "LANE_CLI gemini",
        "x;--families 3",
    )
    _MUST_NOT_FLAG = (
        "GEMINI.md.template", "harmonic-forge/GEMINI.md.template",
        "tools/gemini-other/", "tools/gemini-other/x.py", "tools/geminix",
        "tools/lane/policies/gemini-lane1.toml.bak",
        "tools/lane/gemini-probe-deny.tomlx",
        "--agent gemini-embedding-001", '--agent "gemini-embedding-001"',
        "--agent geminix", "--agent gemini.x", "--caller gemini-2.5-pro",
        "--families 3.5", "--families 30", '--families "30"', "--families 2",
        "LANE_CLI=geminix", "gemini", "Gemini API", "gemini-2.5-pro",
        "gemini-embedding-001", "GEMINI_API_KEY", "docs/old_board_sync.py",
        "xtools/gemini/x", "Estimate: 3", "Priority field", "my L2P",
        # Post-verdict check: the value is exactly gemini/3, never a
        # compound value or a quoted string merely starting with it.
        "LANE_CLI gemini/other", "LANE_CLI gemini+other",
        'LANE_CLI "gemini other"', "--agent gemini/other",
        "--agent gemini+other", '--agent "gemini other"',
        "--caller gemini/other", "--caller gemini+other",
        '--caller "gemini other"', "--families 3/4", "--families 3+4",
        '--families "3 4"',
        # Second post-verdict check: a closing quote is not a boundary.
        '--agent "gemini"/other', "--caller 'gemini'+other",
        'LANE_CLI="gemini"/other', '--families "3".5',
        # Third post-verdict check: the flag name is a whole token, and the
        # separator is exactly one "=" or a whitespace run.
        "lane3 --other--agent gemini", "tool --other--caller gemini",
        "tool --x--families 3", "X_LANE_CLI=gemini", "x-LANE_CLI gemini",
        "tool --families==3", "lane3 --agent =gemini", "lane3 --agent= gemini",
        "LANE_CLI==gemini", "--agentx gemini", "LANE_CLIX=gemini",
    )

    def _path_keys(self):
        from retired_artifacts import RETIRED_ARTIFACTS, _GEMINI_CLI_RETIRED
        keys = [k for k, v in RETIRED_ARTIFACTS.items() if v == _GEMINI_CLI_RETIRED]
        return keys + [p for p in self.GEMINI_CLI_DELETED_PATHS if p not in keys]

    def _must_flag_rows(self):
        rows = []
        for key in self._path_keys():
            forms = [key]
            if key.endswith("/"):
                forms += [key.rstrip("/"), key + "lane3-context/README.md"]
            for form in forms:
                for prefix in self._PATH_PREFIXES:
                    for wrap in self._PATH_WRAPS:
                        rows.append(wrap.format(prefix + form))
        return rows + list(self._FRAGMENT_MUST_FLAG)

    def test_boundary_matrix_must_flag(self):
        for span in self._must_flag_rows():
            with self.subTest(span=span):
                hits = gh_issue.find_retired_citations(f"See `{span}`.")
                self.assertTrue(hits)
                self.assertTrue(all("harmonic-forge#1113" in n for _, n in hits))

    def test_boundary_matrix_must_not_flag(self):
        for span in self._MUST_NOT_FLAG:
            with self.subTest(span=span):
                self.assertEqual(
                    gh_issue.find_retired_citations(f"See `{span}`."), [])

    def test_boundary_matrix_row_counts(self):
        """Non-vacuity: the matrix never silently shrinks."""
        self.assertEqual(len(self._path_keys()), 14)  # 13 deleted paths + dir key
        self.assertGreaterEqual(len(self._must_flag_rows()), 800)
        self.assertGreaterEqual(len(self._MUST_NOT_FLAG), 25)

    #: harmonic-forge#1113 AC4 as amended (operator ruling 2026-10-21): the
    #: citation grammar is the oracle. One row per grammar form; every row
    #: must flag inside a backtick span.
    AC4_GRAMMAR_ROWS = (
        ("a-whole-path", "GEMINI.md"),
        ("a-whole-path-nested", "tools/lane/policies/gemini-lane2.toml"),
        ("a-trailing-after-home-forge", "~/harmonic-forge/GEMINI.md"),
        ("a-trailing-after-forge", "harmonic-forge/tools/lane/gemini-probe-deny.toml"),
        ("a-trailing-after-abs", "/srv/x/prompts/gemini-gem-harmonic-forge.md"),
        ("b-descendant", "tools/gemini/lane3-context/README.md"),
        ("b-descendant-prefixed", "~/harmonic-forge/tools/gemini/x/y.json"),
    ) + tuple(
        (f"c-{flag}-{sep_name}", f"{flag}{sep}{q}{value}{q}")
        for flag, value in (("--agent", "gemini"), ("--caller", "gemini"),
                            ("LANE_CLI", "gemini"), ("--families", "3"))
        for sep_name, sep, q in (("space", " ", ""), ("eq", "=", ""),
                                 ("space-dq", " ", '"'), ("eq-sq", "=", "'"))
    )
    #: Declared exclusions: out of scope, NOT asserted either way. Recorded
    #: so the contract is visible rather than silently untested.
    AC4_DECLARED_EXCLUSIONS = (
        ("no-space-shell-operator", "cat<GEMINI.md"),
        ("quoted-flag", '"--agent" gemini'),
        ("substitution", "$(echo --agent) gemini"),
        ("glob", "tools/gemini*/x"),
        ("url", "https://github.com/vitalharmony/harmonic-forge/blob/main/GEMINI.md"),
        ("citation-outside-backticks", "see tools/gemini/ in prose"),
        ("basename-false-positive", "docs/board_sync.py"),
    )

    def test_ac4_grammar_rows_flag(self):
        for name, span in self.AC4_GRAMMAR_ROWS:
            with self.subTest(form=name, span=span):
                hits = gh_issue.find_retired_citations(f"See `{span}`.")
                self.assertTrue(hits)
                self.assertTrue(all("harmonic-forge#1113" in n for _, n in hits))

    def test_ac4_declared_exclusions_recorded(self):
        """Exclusions are a documented list, deliberately unasserted."""
        names = {n for n, _ in self.AC4_DECLARED_EXCLUSIONS}
        self.assertEqual(names, {
            "no-space-shell-operator", "quoted-flag", "substitution", "glob",
            "url", "citation-outside-backticks", "basename-false-positive"})
        self.assertEqual(len(self.AC4_GRAMMAR_ROWS), 23)

    def test_gemini_model_api_spans_not_flagged(self):
        for body in ("`gemini-embedding-001`", "`genai.Client(model=\"gemini-2.5-flash\")`",
                     "`GEMINI_API_KEY`", "`gemini`"):
            with self.subTest(body=body):
                self.assertEqual(gh_issue.find_retired_citations(body), [])

    def test_path_key_needs_left_boundary(self):
        self.assertEqual(gh_issue.find_retired_citations(
            "`docs/old_board_sync.py` and `xtools/gemini/x`"), [])

    def test_bare_gemini_and_gemini_api_not_flagged(self):
        for body in ("gemini", "`gemini`", "Gemini API", "`Gemini API`",
                     "`--families 2`", "`--agent codex`"):
            with self.subTest(body=body):
                self.assertEqual(gh_issue.find_retired_citations(body), [])

    def test_gemini_model_api_prose_is_not_flagged(self):
        """The HRSE2 Gemini model API is out of scope: the bare word, even
        backtick-quoted, is never a key."""
        self.assertEqual(gh_issue.find_retired_citations(
            "HRSE2 embeds with the `gemini` model API (`GEMINI_API_KEY`)."), [])

    def test_bare_word_does_not_match(self):
        # Same name, no backticks -- must not fire.
        hits = gh_issue.find_retired_citations(
            "Still references board_sync.py somewhere in prose."
        )
        self.assertEqual(hits, [])

    def test_estimate_free_text_line_does_not_warn(self):
        # HRSE2's planning rules (R-0268–R-0274) require every issue to state
        # a free-text estimate.
        # That line is never backtick-quoted, so it must be silent by
        # construction, not by a special case in the matcher.
        hits = gh_issue.find_retired_citations(
            "## Estimate\n\n2 points -- small check, most of the work is "
            "deciding where the retired list lives."
        )
        self.assertEqual(hits, [])

    def test_backtick_quoted_estimate_field_name_does_warn(self):
        # Contrast case: the retired *board field* named Estimate, quoted
        # as a field reference, is exactly what this check exists to catch.
        hits = gh_issue.find_retired_citations(
            "The board still writes to the retired `Estimate` field."
        )
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0][0], "Estimate")

    def test_non_retired_backtick_span_does_not_match(self):
        hits = gh_issue.find_retired_citations(
            "See `scripts/gh_issue.py` for the live implementation."
        )
        self.assertEqual(hits, [])

    def test_duplicate_citations_are_deduplicated(self):
        hits = gh_issue.find_retired_citations(
            "`hrse_manager.py` is gone. Also see `hrse_manager.py` again."
        )
        self.assertEqual(len(hits), 1)

    def test_multiple_distinct_citations_are_all_found(self):
        hits = gh_issue.find_retired_citations(
            "Both `board_sync.py` and `hrse_manager.py` are cited here."
        )
        names = {name for name, _ in hits}
        self.assertEqual(names, {"board_sync.py", "hrse_manager.py"})


class TestRetiredCitationWarningNeverBlocksFiling(unittest.TestCase):
    """harmonic-forge#379 AC: warning, never a block. A legitimate cleanup
    issue that names its own target (harmonic-forge#319's shape: "Devin
    scrub, remaining corpus") must still file."""

    def _main_capturing_stderr(self, body):
        stderr = io.StringIO()
        with patch.object(sys, "argv", [
                "gh_issue.py", "--repo", "vitalharmony/harmonic-forge",
                "--title", "t", "--body", body]), \
             patch("gh_issue.fetch_milestones", return_value={}), \
             patch("gh_issue.create_issue", return_value=NUMBERED_URL) as created, \
             patch("gh_issue.resolve_board_for_repo", return_value=("", "")), \
             contextlib.redirect_stderr(stderr):
            result = gh_issue.main()
        return result, created, stderr.getvalue()

    def test_retired_citation_warns_but_still_files(self):
        result, created, stderr = self._main_capturing_stderr(
            "Cleaning up remaining references to `board_sync.py`."
        )
        self.assertEqual(result, 0)
        created.assert_called_once()
        self.assertIn("board_sync.py", stderr)
        self.assertIn("WARNING", stderr)

    def test_no_retired_citation_produces_no_warning(self):
        result, created, stderr = self._main_capturing_stderr(
            "A perfectly ordinary issue body with no retired references."
        )
        self.assertEqual(result, 0)
        created.assert_called_once()
        self.assertNotIn("WARNING", stderr)

    def test_cleanup_issue_naming_its_own_target_still_files(self):
        # Mirrors harmonic-forge#319's shape: the issue's whole point is
        # citing the thing being cleaned up.
        result, created, stderr = self._main_capturing_stderr(
            "Devin scrub, remaining corpus: sweep leftover references to "
            "`hrse_manager.py` and `.devin/hooks.v1.json` across both repos."
        )
        self.assertEqual(result, 0)
        created.assert_called_once()
        self.assertIn("hrse_manager.py", stderr)
        self.assertIn(".devin/hooks.v1.json", stderr)


class ToolingExceptionImpliesToolingTests(unittest.TestCase):
    """harmonic-forge#616. `tooling-exception` says Lane 1 may execute an issue
    alone; `tooling` is what keeps Lane 2 from picking it up. Two halves of one
    decision, applied by hand, so they drifted: 11 issues carried the exception
    without the label. Operator: "this is crucial for avoiding overlap."
    """

    def test_tooling_exception_adds_tooling(self):
        self.assertEqual(gh_issue.normalise_labels(["bug", "tooling-exception"]),
                         ["bug", "tooling-exception", "tooling"])

    def test_it_is_not_duplicated_when_already_present(self):
        self.assertEqual(
            gh_issue.normalise_labels(["bug", "tooling-exception", "tooling"]),
            ["bug", "tooling-exception", "tooling"])

    def test_unrelated_labels_are_untouched(self):
        """Additive only -- it never removes or rewrites what was asked for."""
        self.assertEqual(gh_issue.normalise_labels(["feature", "ui"]),
                         ["feature", "ui"])

    def test_empty_stays_empty(self):
        self.assertEqual(gh_issue.normalise_labels([]), [])

    def test_order_is_preserved(self):
        """The implied label is appended, so an existing order is not shuffled."""
        got = gh_issue.normalise_labels(["tooling-exception", "bug"])
        self.assertEqual(got[:2], ["tooling-exception", "bug"])

    def test_the_implication_is_transitive(self):
        """harmonic-forge#616 preclose finding. The first version iterated the
        CALLER's list, so a label added by an implication was never consulted
        and a chained row silently dropped -- making AC4's "a second implication
        is a data change" false."""
        with patch.dict(gh_issue._IMPLIED_LABELS, {"tooling": "infrastructure"}):
            self.assertEqual(gh_issue.normalise_labels(["tooling-exception"]),
                             ["tooling-exception", "tooling", "infrastructure"])

    def test_a_cyclic_table_terminates(self):
        """A cycle must not hang the filing tool."""
        with patch.dict(gh_issue._IMPLIED_LABELS, {"tooling": "tooling-exception"}):
            got = gh_issue.normalise_labels(["tooling-exception"])
        self.assertEqual(sorted(got), ["tooling", "tooling-exception"])


class TestToolingImplicationCliWiring(unittest.TestCase):
    """harmonic-forge#616 preclose finding: the ONE LINE that reaches the helper
    had no coverage. Reverting the call site to its pre-diff form left all 67
    tests green -- the same shape as the issue itself, a control that exists,
    is correct, and is not reached at the point of use.

    Mirrors `TestThemeVentureCliWiring`, which does this for a different flag."""

    def test_tooling_exception_reaches_create_issue_as_tooling(self):
        with patch.object(sys, "argv", ["gh_issue.py", "--repo", "vitalharmony/hrse",
                                        "--title", "t", "--labels", "bug,tooling-exception"]), \
             patch("gh_issue.fetch_milestones", return_value={}), \
             patch("gh_issue.create_issue", return_value=NUMBERED_URL) as created, \
             patch("gh_issue.add_to_board", return_value=True):
            gh_issue.main()
        labels = created.call_args[0][3]
        self.assertIn("tooling", labels,
                      f"the CLI must apply the implication, got {labels!r}")
        self.assertIn("tooling-exception", labels)

    def test_a_plain_filing_is_unchanged_through_the_cli(self):
        with patch.object(sys, "argv", ["gh_issue.py", "--repo", "vitalharmony/hrse",
                                        "--title", "t", "--labels", "feature"]), \
             patch("gh_issue.fetch_milestones", return_value={}), \
             patch("gh_issue.create_issue", return_value=NUMBERED_URL) as created, \
             patch("gh_issue.add_to_board", return_value=True):
            gh_issue.main()
        self.assertEqual(created.call_args[0][3], ["feature"])


class ToolingExceptionRequiresTheLabelTests(unittest.TestCase):
    """harmonic-forge#778 AC1. #769, #772 and #774 each declared Tooling
    Exception in the body and never carried the arming label -- so
    block_missing_preclose_inspection.py's opt-in gate never armed, and #774
    merged (harmonic-forge#775) with no pre-close pass. Checked before
    create_issue(), like every other parser.error() path -- see
    TestHalfOverrideValidatedBeforeCreate above for the same shape."""

    def _main(self, argv):
        stderr = io.StringIO()
        with patch.object(sys, "argv", argv), \
             patch("gh_issue.fetch_milestones", return_value={}), \
             patch("gh_issue.create_issue", return_value=NUMBERED_URL) as created, \
             contextlib.redirect_stderr(stderr):
            try:
                return gh_issue.main(), created, stderr.getvalue()
            except SystemExit as exc:
                return exc, created, stderr.getvalue()

    def test_tooling_exception_body_without_the_label_is_refused(self):
        result, created, stderr = self._main([
            "gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t",
            "--body", "Tooling, so Lane 1 handles it under the Tooling Exception.",
            "--labels", "bug",
        ])
        self.assertIsInstance(result, SystemExit)
        self.assertIn("tooling-exception", stderr)
        created.assert_not_called()

    def test_tooling_exception_body_with_the_label_succeeds(self):
        with patch("gh_issue.add_to_board", return_value=True):
            result, created, _ = self._main([
                "gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t",
                "--body", "Tooling Exception: Lane 1 implements.",
                "--labels", "bug,tooling-exception",
            ])
        self.assertEqual(result, 0)
        created.assert_called_once()

    def test_case_insensitive_and_comma_phrasing_is_still_caught(self):
        result, created, stderr = self._main([
            "gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t",
            "--body", "TOOLING, EXCEPTION: no Lane 2 trigger.",
            "--labels", "bug",
        ])
        self.assertIsInstance(result, SystemExit)
        created.assert_not_called()

    def test_a_body_with_no_tooling_exception_mention_is_unaffected(self):
        with patch("gh_issue.add_to_board", return_value=True):
            result, created, _ = self._main([
                "gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t",
                "--body", "A plain feature request.", "--labels", "feature",
            ])
        self.assertEqual(result, 0)
        created.assert_called_once()

    def test_body_file_is_checked_too_not_just_inline_body(self):
        """--body-file is the preferred path (harmonic-forge#266); the check
        must run on the resolved body, after the file is read, not on the
        raw --body-file argument."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as fh:
            fh.write("This is filed under the Tooling Exception.")
            path = fh.name
        try:
            result, created, stderr = self._main([
                "gh_issue.py", "--repo", "vitalharmony/hrse", "--title", "t",
                "--body-file", path, "--labels", "bug",
            ])
        finally:
            os.unlink(path)
        self.assertIsInstance(result, SystemExit)
        self.assertIn("tooling-exception", stderr)
        created.assert_not_called()


class TestPriorOwnerSearch(unittest.TestCase):
    """harmonic-forge#1032 (R-0397): one title search before filing."""

    TITLE = "gh_issue.py prints candidate prior owners before filing"
    HIT = "172\topen\tgh_issue.py: support parent/child filing\n"

    def _main(self, extra=(), search=None):
        """Run main() with a scripted search; returns (exit, created, searches, stderr)."""
        searches = []
        self.all_calls = []
        responses = list(search or [""])

        def fake_run(cmd, check=True, env=None):
            self.all_calls.append(cmd)
            if cmd[:5] == ["gh", "api", "-X", "GET", "search/issues"]:
                searches.append((cmd, env))
                out = responses.pop(0)
                if isinstance(out, int):
                    failed = _completed("", returncode=out)
                    failed.stderr = "HTTP 403: API rate limit exceeded"
                    return failed
                if out.startswith("RAW:"):
                    return _completed(out[4:])
                return _completed("incomplete\tfalse\n" + out)
            raise AssertionError(f"unexpected call {cmd}")

        argv = ["gh_issue.py", "--repo", "o/r", "--title", self.TITLE, *extra]
        err = io.StringIO()
        with patch.object(sys, "argv", argv), \
             patch("gh_issue.find_prior_owners", _ORIGINAL_FIND_PRIOR_OWNERS), \
             patch("gh_issue_common._run", side_effect=fake_run), \
             patch("gh_issue.fetch_milestones", return_value={}), \
             patch("gh_issue.apply_project_identity"), \
             patch("gh_issue.create_issue", return_value=None) as created, \
             contextlib.redirect_stderr(err):
            try:
                code = gh_issue.main()
            except SystemExit as exc:
                code = exc.code
        return code, created, searches, err.getvalue()

    def test_candidates_printed_before_create(self):
        _, created, searches, err = self._main(search=[self.HIT])
        self.assertIn("candidate prior owner: o/r#172 (open)", err)
        created.assert_not_called()
        self.assertEqual(searches[0][1]["GH_SHIM_CALLER"], "gh_issue")

    def test_candidates_without_override_refuses_and_files_nothing(self):
        code, created, _, err = self._main(search=[self.HIT])
        self.assertEqual(code, 2)
        self.assertIn("R-0397", err)
        self.assertIn("--no-prior-owner", err)
        created.assert_not_called()

    def test_override_with_reason_files(self):
        _, created, _, err = self._main(
            extra=["--no-prior-owner", "#172 is epic filing, not this"], search=[self.HIT])
        created.assert_called_once()
        self.assertIn("R-0397 override: #172 is epic filing, not this", err)

    def test_override_blank_reason_is_parser_error(self):
        code, created, searches, _ = self._main(extra=["--no-prior-owner", "  "])
        self.assertEqual(code, 2)
        self.assertEqual(searches, [])
        created.assert_not_called()

    def test_none_found_files_without_override(self):
        _, created, _, err = self._main(search=[""])
        created.assert_called_once()
        self.assertNotIn("candidate prior owner", err)

    def test_exactly_one_added_call(self):
        """AC3: exactly one added `_run` call on every path (create is stubbed)."""
        cases = (((), [self.HIT]), (("--no-prior-owner", "r"), [self.HIT]),
                 ((), [""]), (("--no-prior-owner", "r"), [1]),
                 (("--no-prior-owner", "r"), ["RAW:incomplete\ttrue\n"]))
        for extra, search in cases:
            self._main(extra=extra, search=search + [""] * 3)
            self.assertEqual(len(self.all_calls), 1, (extra, search))

    def test_degraded_search_states_fail_closed(self):
        """Each untrusted result refuses without the override and files with it."""
        for bad in (1, "RAW:incomplete\ttrue\n", "RAW:", "RAW:garbage\n",
                    "not-a-row\n"):
            code, created, _, _ = self._main(search=[bad])
            self.assertIn("refusing to file", str(code), bad)
            created.assert_not_called()
            _, created, _, _ = self._main(
                extra=["--no-prior-owner", "search unavailable: x"], search=[bad])
            created.assert_called_once()

    def test_and_query_never_or(self):
        for search in ([self.HIT], [""]):
            _, _, searches, _ = self._main(search=search + [""] * 3)
            q = [a for a in searches[0][0] if a.startswith("q=")][0]
            self.assertNotIn(" OR ", q)
            self.assertIn("in:title gh_issue.py candidate prior owners filing", q)

    def test_novel_title_zero_candidates(self):
        _, created, searches, err = self._main(search=["", ""])
        self.assertEqual(len(searches), 1)
        self.assertNotIn("candidate prior owner", err)
        created.assert_called_once()

    def test_search_failure_override_files(self):
        _, created, _, err = self._main(
            extra=["--no-prior-owner", "search unavailable: rate limit"], search=[1])
        created.assert_called_once()
        self.assertIn("30 requests/minute", err)

    def test_no_keyword_title_refuses_without_override(self):
        self.TITLE = "Fix MCP SSO bug"
        try:
            code, created, searches, err = self._main()
            self.assertEqual(code, 2)
            self.assertEqual(searches, [])
            self.assertIn("no searchable keyword", err)
            created.assert_not_called()
            _, created, _, _ = self._main(extra=["--no-prior-owner", "trivial title"])
            created.assert_called_once()
        finally:
            del self.TITLE

    def test_search_failure_refuses(self):
        code, created, _, _ = self._main(search=[1])
        created.assert_not_called()
        self.assertIn("30 requests/minute", str(code))
        self.assertIn("resets within 60 seconds", str(code))
        self.assertIn("HTTP 403", str(code))
        self.assertIn("search unavailable", str(code))

    def test_title_keywords_drop_short_and_stopwords(self):
        self.assertEqual(gh_issue.title_keywords("Fix the bug in a thing when it breaks"),
                         ["thing", "breaks"])
        self.assertEqual(gh_issue.title_keywords("a b c"), [])

    def test_title_keywords_limit_none_returns_all(self):
        """harmonic-forge#1825: the default stays five; None returns every keyword."""
        title = "alpha bravo charlie delta echoes foxtrot golfs"
        self.assertEqual(len(gh_issue.title_keywords(title)), 5)
        self.assertEqual(len(gh_issue.title_keywords(title, None)), 7)


class TestFollowupDuplicate(unittest.TestCase):
    """harmonic-forge#1825: a follow-up is refused when an open issue that
    cross-references the same parent shares its subject. Fixture events are
    shaped like the live probe of harmonic-forge#1293's timeline, with the
    real titles, and the timeline read returns `--paginate --slurp` JSON."""

    REPO = "vitalharmony/harmonic-forge"
    URL = "https://github.com/vitalharmony/harmonic-forge/issues/77"
    T1817 = ("Provenance value and claim checks leave shadow: J1 join, 200-post "
             "re-measure, and a posts bar ruled by the operator (follow-up to "
             "harmonic-forge#1293)")
    T1808 = ("Promote the provenance value-evidence and claim checks from shadow to "
             "enforce once a rule meets an operator-set bar on a labeled post sample")
    T1450 = ("Never-refuse post sample: a local tool builds 200 past lane posts never "
             "later corrected, through bounded_scan, for the provenance check's pass bar")
    T1806 = ("The effects registry accepts an optional provenance key with "
             "harmonic-forge#1293's grammar, so hrse#3049 can declare it before #1293 "
             "makes it required")
    #: Pass-2 F3: exactly three (`checks`, `claim`, `shadow`) and exactly two
    #: (`claim`, `shadow`) keywords shared with T1817, the threshold's two sides.
    SHARES_3 = "Shadow claim checks get a dashboard widget"
    SHARES_2 = "Shadow claim tally for the weekly digest"
    #: Events that are not cross-references; the read must skip them.
    DECOYS = [
        {"event": "labeled", "label": {"name": "tooling-exception"}},
        {"event": "commented", "body": "see #1808\tand\n#1817"},
        {"event": "referenced", "commit_id": "abc123"},
    ]

    @classmethod
    def event(cls, number, state, pr, repo, title):
        issue = {"number": number, "state": state, "title": title,
                 "repository": {"full_name": repo}}
        if pr:
            issue["pull_request"] = {"url": "https://example/pulls/1"}
        return {"event": "cross-referenced",
                "source": {"type": "issue", "issue": issue}}

    @classmethod
    def slurp(cls, *pages):
        """`gh api --paginate --slurp` stdout: one array holding every page."""
        return json.dumps([list(p) for p in pages])

    @classmethod
    def page(cls, *events):
        """Slurped stdout of a one-page timeline."""
        return cls.slurp(events)

    @classmethod
    def live_events(cls, state_1808="open"):
        r = cls.REPO
        return [cls.DECOYS[0],
                cls.event(1279, "closed", False, r, "older work"),
                cls.DECOYS[1],
                cls.event(1806, "closed", False, r, cls.T1806),
                cls.event(1808, state_1808, False, r, cls.T1808),
                cls.DECOYS[2],
                cls.event(1450, "closed", False, r, cls.T1450)]

    def _fake_run(self, search, timeline):
        self.timeline_calls = []

        def fake_run(cmd, check=True, env=None):
            if cmd[:5] == ["gh", "api", "-X", "GET", "search/issues"]:
                return _completed("incomplete\tfalse\n" + search)
            if cmd[:3] == ["gh", "api", "--paginate"] and "/timeline" in cmd[-1]:
                self.timeline_calls.append((cmd, env))
                if isinstance(timeline, tuple):  # (exit code, stdout)
                    failed = _completed(timeline[1], returncode=timeline[0])
                    failed.stderr = "HTTP 502: Bad Gateway"
                    return failed
                if isinstance(timeline, int):
                    failed = _completed("", returncode=timeline)
                    failed.stderr = "HTTP 502: Bad Gateway"
                    return failed
                return _completed(timeline if timeline is not None
                                  else self.page(*self.live_events()))
            raise AssertionError(f"unexpected call {cmd}")
        return fake_run

    def _main(self, extra=(), title=None, search="", timeline=None):
        """main() with a scripted search and timeline; returns (exit, created, stderr).

        `timeline` is the raw stdout of the timeline read, or an int exit code."""
        argv = ["gh_issue.py", "--repo", self.REPO, "--title",
                self.T1817 if title is None else title, *extra]
        err = io.StringIO()
        with patch.object(sys, "argv", argv), \
             patch("gh_issue.find_prior_owners", _ORIGINAL_FIND_PRIOR_OWNERS), \
             patch("gh_issue_common._run", side_effect=self._fake_run(search, timeline)), \
             patch("gh_issue.fetch_milestones", return_value={}), \
             patch("gh_issue.apply_project_identity"), \
             patch("gh_issue.create_issue", return_value=None) as created, \
             contextlib.redirect_stderr(err):
            try:
                code = gh_issue.main()
            except SystemExit as exc:
                code = exc.code
        return code, created, err.getvalue()

    def _file(self, extra=(), title=None, timeline=None, url=None, post=None):
        """main() through the post-create steps (AC2); returns
        (exit, created, post_comment, add_to_board, stderr)."""
        argv = ["gh_issue.py", "--repo", self.REPO, "--title",
                self.T1817 if title is None else title, *extra]
        err = io.StringIO()
        post_kw = ({"side_effect": post} if callable(post) or isinstance(post, Exception)
                   else {"return_value": post or _completed("{}")})
        with patch.object(sys, "argv", argv), \
             patch("gh_issue.find_prior_owners", _ORIGINAL_FIND_PRIOR_OWNERS), \
             patch("gh_issue_common._run", side_effect=self._fake_run("", timeline)), \
             patch("gh_issue.fetch_milestones", return_value={}), \
             patch("gh_issue.apply_project_identity"), \
             patch("gh_issue.create_issue", return_value=url or self.URL) as created, \
             patch("gh_issue.handoff_owed.record"), \
             patch("gh_issue._route_at_filing", return_value=None), \
             patch("gh_issue._discharge_exception", return_value=True), \
             patch("gh_issue_common._post_comment", **post_kw) as posted, \
             patch("gh_issue.resolve_board_for_repo", return_value=("o", "1")), \
             patch("gh_issue.add_to_board", return_value=True) as added, \
             contextlib.redirect_stderr(err):
            try:
                code = gh_issue.main()
            except SystemExit as exc:
                code = exc.code
        return code, created, posted, added, err.getvalue()

    def assert_refuses_read(self, timeline):
        code, created, _ = self._main(timeline=timeline)
        self.assertIn("follow-up read failed", str(code))
        self.assertIn("--no-prior-owner", str(code))
        created.assert_not_called()
        _, created, err = self._main(
            extra=["--no-prior-owner", "follow-up read unavailable"], timeline=timeline)
        created.assert_called_once()
        self.assertIn("proceeding on --no-prior-owner", err)

    # AC1 / T1: raw events with decoys; the cross-referenced event name is read
    def test_open_twin_refuses_and_names_it(self):
        code, created, err = self._main()
        self.assertEqual(code, 2)
        self.assertIn(f"candidate prior owner: {self.REPO}#1808 (open)", err)
        self.assertIn("--no-prior-owner", err)
        self.assertNotIn(f"{self.REPO}#1806", err)
        created.assert_not_called()
        self.assertEqual(len(self.timeline_calls), 1)
        self.assertIn(f"repos/{self.REPO}/issues/1293/timeline?per_page=100",
                      self.timeline_calls[0][0])

    def test_twin_under_a_decoy_event_name_is_not_read(self):
        """T1: only `cross-referenced` events count; the same issue under
        another event name is skipped, so the event filter is load-bearing."""
        twin = self.event(1808, "open", False, self.REPO, self.T1808)
        for name in ("cross_referenced", "referenced", "connected"):
            with self.subTest(name):
                _, created, err = self._main(timeline=self.page({**twin, "event": name}))
                self.assertNotIn("candidate prior owner", err)
                created.assert_called_once()

    # T2: #1808 on page 2 of two slurped pages
    def test_twin_on_the_second_page_is_named(self):
        first = [e for e in self.live_events() if e.get("source", {}).get("issue", {})
                 .get("number") != 1808]
        second = [self.DECOYS[0], self.event(1808, "open", False, self.REPO, self.T1808)]
        code, created, err = self._main(timeline=self.slurp(first, second))
        self.assertEqual(code, 2)
        self.assertIn(f"candidate prior owner: {self.REPO}#1808 (open)", err)
        created.assert_not_called()

    # T3: line breakers and separators inside titles change nothing
    def test_separators_in_titles_never_change_the_row_set(self):
        r = self.REPO
        for ch in (" ", " ", "\x85", "\x0b", "\x0c", "\x1c", "\x1e", "\t", "\n"):
            with self.subTest(char=repr(ch)):
                closed = self.event(1279, "closed", False, r, f"Old note{ch}second line")
                twin = self.event(1808, "open", False, r, self.T1808)
                code, created, err = self._main(timeline=self.page(closed, twin))
                self.assertEqual(code, 2)
                self.assertNotIn("follow-up read failed", str(code))
                self.assertIn(f"candidate prior owner: {r}#1808", err)
                created.assert_not_called()
                odd_twin = self.event(1808, "open", False, r,
                                      self.T1808.replace(" shadow ", f" shadow{ch}"))
                code, created, err = self._main(timeline=self.page(closed, odd_twin))
                self.assertEqual(code, 2)
                self.assertIn(f"candidate prior owner: {r}#1808", err)
                created.assert_not_called()
                _, created, _ = self._main(timeline=self.page(closed))
                created.assert_called_once()

    # AC2 (amended, operator decision 38): the reason is one post-create comment
    LINE = "Prior-owner override (R-0397): r"

    def test_override_posts_one_comment_with_the_exact_line(self):
        for name, title in (("twin refused without it", None),
                            ("no candidates at all", "gh_issue.py prints candidate prior owners")):
            with self.subTest(name):
                code, created, posted, added, err = self._file(
                    extra=["--no-prior-owner", "r"], title=title)
                self.assertEqual(code, 0, err)
                created.assert_called_once()
                posted.assert_called_once_with(self.REPO, 77, self.LINE)
                added.assert_called_once()

    def test_without_override_no_comment_is_posted(self):
        code, _, posted, _, err = self._file(title="gh_issue.py prints candidate prior owners")
        self.assertEqual(code, 0, err)
        posted.assert_not_called()

    def test_override_leaves_the_body_as_main_files_it(self):
        """The body-line tests are retargeted: the override adds nothing to the body."""
        title = "gh_issue.py prints candidate prior owners"
        for extra in ((), ("--body", "plain body"), ("--escape-of", "F1230"),
                      ("--body", "plain body", "--escape-of", "F1230")):
            with self.subTest(extra=extra), patch("gh_issue._record_escape"):
                _, without, _, _, _ = self._file(extra=list(extra), title=title)
                _, with_it, _, _, _ = self._file(
                    extra=[*extra, "--no-prior-owner", "r"], title=title)
                self.assertEqual(with_it.call_args[0][2], without.call_args[0][2])
                self.assertNotIn("Prior-owner override", str(with_it.call_args[0][2]))

    def test_failed_comment_exits_one_and_the_board_still_runs(self):
        failed = _completed("", returncode=1)
        failed.stderr = "HTTP 502"
        code, created, posted, added, err = self._file(
            extra=["--no-prior-owner", "r"], post=failed)
        self.assertEqual(code, 1)
        created.assert_called_once()
        posted.assert_called_once()
        added.assert_called_once()
        # Sticky-wicket PATCH (AC2 corrected): the repair is plain words, since Lane 1's
        # own hook denies a literal `gh api .../comments -X POST`; the reason is printed above.
        repair = (f"post the R-0397 override reason printed above as a comment on "
                  f"{self.URL} by hand")
        entry = next(line for line in err.splitlines() if "- R-0397 override comment:" in line)
        self.assertTrue(entry.endswith(f"- R-0397 override comment: not posted; {repair}"), entry)
        self.assertIn("[GH] R-0397 override: r", err)
        self.assertNotIn("gh api", entry)

    def test_raising_comment_is_contained(self):
        code, _, _, added, err = self._file(
            extra=["--no-prior-owner", "r"], post=RuntimeError("boom"))
        self.assertEqual(code, 1)
        added.assert_called_once()
        self.assertIn("- R-0397 override comment: raised RuntimeError", err)

    def test_override_reason_is_sanitized_to_one_line(self):
        """Free text adds no heading, no extra line and no backticked path."""
        reason = "see `tools/hooks/x.py`\n## not a heading\t  end"
        _, _, posted, _, _ = self._file(extra=["--no-prior-owner", reason])
        comment = posted.call_args[0][2]
        self.assertEqual(comment, "Prior-owner override (R-0397): see 'tools/hooks/x.py' "
                                  "## not a heading end")
        self.assertEqual(len(comment.splitlines()), 1)

    def test_unread_issue_number_names_the_comment_as_not_attempted(self):
        code, _, posted, _, err = self._file(
            extra=["--no-prior-owner", "r"], url="https://github.com/o/r/pull/7")
        self.assertEqual(code, 1)
        posted.assert_not_called()
        self.assertIn("the obligation record, the route filing checkpoint and the "
                      "R-0397 override comment were not attempted", err)

    # AC3 / T7
    def test_rows_that_do_not_refuse(self):
        r = self.REPO
        suffix_only = "Widget cleanup routine (follow-up to harmonic-forge#1293)"
        cases = {
            "closed": self.event(1808, "closed", False, r, self.T1808),
            "pull request": self.event(1808, "open", True, r, self.T1808),
            "empty pull_request object": {**self.event(1808, "open", False, r, self.T1808),
                                          "source": {"type": "issue", "issue": {
                                              **self.event(1808, "open", False, r,
                                                           self.T1808)["source"]["issue"],
                                              "pull_request": {}}}},
            "other repo": self.event(1808, "open", False, "vitalharmony/hrse", self.T1808),
            "two shared keywords": self.event(1450, "open", False, r, self.T1450),
            "suffix only": self.event(1830, "open", False, r, suffix_only),
        }
        for name, ev in cases.items():
            with self.subTest(name):
                code, created, err = self._main(timeline=self.page(ev))
                self.assertNotIn("candidate prior owner", err)
                created.assert_called_once()

    # Pass-2 F3: both sides of the threshold
    def test_exactly_three_shared_keywords_refuses(self):
        code, created, err = self._main(
            timeline=self.page(self.event(1840, "open", False, self.REPO, self.SHARES_3)))
        self.assertEqual(code, 2)
        self.assertIn(f"candidate prior owner: {self.REPO}#1840 (open)", err)
        created.assert_not_called()

    def test_shared_keywords_after_the_rows_first_five_refuse(self):
        """Pass-2 F2: the twin's title is read whole, never capped at R-0397's
        five keywords; its five leading keywords share nothing with T1817."""
        late = "Widget gadget sprocket flange gizmo: provenance claim shadow"
        self.assertFalse(set(gh_issue.title_keywords(late))
                         & set(gh_issue.title_keywords(gh_issue._strip_followup(self.T1817), None)))
        code, created, err = self._main(
            timeline=self.page(self.event(1842, "open", False, self.REPO, late)))
        self.assertEqual(code, 2)
        self.assertIn(f"candidate prior owner: {self.REPO}#1842 (open)", err)
        created.assert_not_called()

    def test_exactly_two_shared_keywords_files(self):
        code, created, err = self._main(
            timeline=self.page(self.event(1841, "open", False, self.REPO, self.SHARES_2)))
        self.assertNotIn("candidate prior owner", err)
        created.assert_called_once()

    def test_null_pull_request_is_not_a_pr(self):
        ev = self.event(1808, "open", False, self.REPO, self.T1808)
        ev["source"]["issue"]["pull_request"] = None
        code, created, err = self._main(timeline=self.page(ev))
        self.assertEqual(code, 2)
        self.assertIn(f"candidate prior owner: {self.REPO}#1808", err)
        created.assert_not_called()

    def test_repo_match_is_case_insensitive(self):
        ev = self.event(1808, "open", False, "VitalHarmony/Harmonic-Forge", self.T1808)
        code, created, _ = self._main(timeline=self.page(ev))
        self.assertEqual(code, 2)
        created.assert_not_called()

    def test_suffix_repo_match_is_case_insensitive(self):
        """Guard sweep: a mixed-case --repo still reads a lower-case suffix's parent."""
        for title in ("x (follow-up to harmonic-forge#1293)",
                      "x (follow-up to vitalharmony/harmonic-forge#1293)"):
            with self.subTest(title), patch("gh_issue_common._run", return_value=_completed("[[]]")) as run:
                self.assertEqual(
                    gh_issue.find_open_followups("VitalHarmony/Harmonic-Forge", title), [])
                run.assert_called_once()

    def test_twin_cross_referenced_twice_is_listed_once(self):
        """Guard sweep: `known` also dedupes repeated timeline rows."""
        twin = self.event(1808, "open", False, self.REPO, self.T1808)
        code, created, err = self._main(timeline=self.page(twin, twin))
        self.assertEqual(code, 2)
        self.assertEqual(err.count(f"candidate prior owner: {self.REPO}#1808"), 1)
        created.assert_not_called()

    def test_suffix_only_titles_share_nothing_once_stripped(self):
        _, created, _ = self._main(
            title="Gadget polish pass (follow-up to harmonic-forge#1293)",
            timeline=self.page(self.event(
                1830, "open", False, self.REPO,
                "Widget cleanup routine (follow-up to harmonic-forge#1293)")))
        created.assert_called_once()

    def test_candidate_found_by_both_checks_is_listed_once(self):
        code, created, err = self._main(search=f"1808\topen\t{self.T1808}\n")
        self.assertEqual(code, 2)
        self.assertEqual(err.count(f"candidate prior owner: {self.REPO}#1808"), 1)
        created.assert_not_called()

    def test_parent_row_itself_is_skipped(self):
        _, created, _ = self._main(
            timeline=self.page(self.event(1293, "open", False, self.REPO, self.T1817)))
        created.assert_called_once()

    # AC4
    def test_no_suffix_makes_no_timeline_read(self):
        _, created, _ = self._main(title="gh_issue.py prints candidate prior owners")
        self.assertEqual(self.timeline_calls, [])
        created.assert_called_once()

    def test_mid_title_suffix_makes_no_timeline_read(self):
        """Pass-2 F3: the suffix counts only at the end of the title."""
        _, created, _ = self._main(
            title="Provenance claim checks (follow-up to harmonic-forge#1293) leave shadow")
        self.assertEqual(self.timeline_calls, [])
        created.assert_called_once()

    def test_suffix_naming_another_repo_makes_no_timeline_read(self):
        for title in ("Provenance claim checks shadow (follow-up to hrse#1293)",
                      "Provenance claim checks shadow (follow-up to other/harmonic-forge#1293)"):
            with self.subTest(title):
                self._main(title=title)
                self.assertEqual(self.timeline_calls, [])

    def test_owner_qualified_suffix_is_read(self):
        title = self.T1817.replace("harmonic-forge#1293", "vitalharmony/Harmonic-Forge#1293")
        code, _, _ = self._main(title=title)
        self.assertEqual(code, 2)
        self.assertEqual(len(self.timeline_calls), 1)

    # AC5
    def test_failed_read_fails_closed(self):
        self.assert_refuses_read(1)

    def test_failed_read_with_valid_json_still_fails_closed(self):
        """Preclose pass 1 survivor 2: a non-zero exit refuses on its own, even
        when stdout holds a valid empty slurp that would otherwise file."""
        self.assert_refuses_read((1, "[[]]"))

    # T4: a null or missing title refuses, never drops the twin
    def test_null_or_missing_title_refuses(self):
        for name in ("null", "missing"):
            with self.subTest(name):
                ev = self.event(1808, "open", False, self.REPO, None)
                if name == "missing":
                    del ev["source"]["issue"]["title"]
                self.assert_refuses_read(self.page(ev))

    # T5 and pass-2 F5: wrong top-level shapes and non-strict JSON refuse
    def test_unparseable_or_misshapen_timeline_refuses(self):
        one = self.page(*self.live_events())
        bad = {
            "object instead of array": '{"message": "x"}',
            "empty stdout": "",
            "whitespace only": " \n",
            "no pages": "[]",
            "non-list pages": "[1, 2]",
            "non-object events": "[[1, 2]]",
            "not json": "not json",
            "truncated": one[:-1],
            "object as second page": self.slurp(self.live_events(), [])[:-1]
                                     + ', {"message": "x"}]',
            "two documents back to back": one + one,
            "two documents split by U+2028": one + " " + one,
            "NaN in a page": "[[NaN]]",
            "Infinity in a page": '[[{"event": "labeled", "n": Infinity}]]',
            "-Infinity in a page": '[[{"event": "labeled", "n": -Infinity}]]',
        }
        for name, stdout in bad.items():
            with self.subTest(name):
                self.assert_refuses_read(stdout)

    # T6: one sub-case per field check on an event
    def test_each_field_check_refuses(self):
        r = self.REPO

        def mutated(path, value, *, delete=False):
            ev = self.event(1279, "closed", False, r, "older work")
            target = ev
            for key in path[:-1]:
                target = target[key]
            if delete:
                del target[path[-1]]
            else:
                target[path[-1]] = value
            return self.page(ev)
        bad = {
            "source null": mutated(("source",), None),
            "source missing": mutated(("source",), None, delete=True),
            "issue not a dict": mutated(("source", "issue"), [1808]),
            "issue missing": mutated(("source", "issue"), None, delete=True),
            "number as str": mutated(("source", "issue", "number"), "1808"),
            "number as bool": mutated(("source", "issue", "number"), True),
            "number missing": mutated(("source", "issue", "number"), None, delete=True),
            "state OPEN": mutated(("source", "issue", "state"), "OPEN"),
            "state null": mutated(("source", "issue", "state"), None),
            "repository null": mutated(("source", "issue", "repository"), None),
            "repository missing": mutated(("source", "issue", "repository"), None,
                                          delete=True),
            "full_name empty": mutated(("source", "issue", "repository", "full_name"), ""),
            "full_name null": mutated(("source", "issue", "repository", "full_name"), None),
            "title not a str": mutated(("source", "issue", "title"), 7),
            # Pass-2 F4: the event name and the PR marker are shape-checked too.
            "event missing": mutated(("event",), None, delete=True),
            "event null": mutated(("event",), None),
            "event numeric": mutated(("event",), 7),
            "pull_request a string": mutated(("source", "issue", "pull_request"), "yes"),
            "pull_request a list": mutated(("source", "issue", "pull_request"), []),
            "pull_request true": mutated(("source", "issue", "pull_request"), True),
            "pull_request false": mutated(("source", "issue", "pull_request"), False),
        }
        for name, stdout in bad.items():
            with self.subTest(name):
                self.assert_refuses_read(stdout)

    def test_non_string_event_on_a_decoy_refuses(self):
        """Pass-2 F4: a misshapen event refuses even where no twin is present."""
        for value in (None, 7, ["cross-referenced"]):
            with self.subTest(value=value):
                self.assert_refuses_read(self.page({"event": value}, *self.live_events()))

    # T9
    def test_find_open_followups_never_returns_none(self):
        with patch("gh_issue_common._run", return_value=_completed("[[]]")):
            self.assertEqual(gh_issue.find_open_followups(self.REPO, self.T1817), [])
        for stdout in ("", "[]"):
            with self.subTest(stdout=stdout), \
                 patch("gh_issue_common._run", return_value=_completed(stdout)):
                with self.assertRaises(SystemExit) as caught:
                    gh_issue.find_open_followups(self.REPO, self.T1817)
                self.assertIn("follow-up read failed", str(caught.exception.code))
        self.assertEqual(gh_issue.find_open_followups(self.REPO, "no suffix here"), [])

    # AC6 / T8, on the --slurp argv
    def test_timeline_read_is_not_a_scan_and_paginates(self):
        import gh_scan_patterns
        self._main()
        cmd, env = self.timeline_calls[0]
        self.assertEqual(cmd[0], "gh")
        self.assertIsNone(gh_scan_patterns.scan_reason(cmd[1:]))
        self.assertIn("--paginate", cmd)
        self.assertIn("--slurp", cmd)
        self.assertNotIn("--jq", cmd)
        self.assertNotIn("GH_SHIM_CALLER", env or {})
        self.assertFalse(hasattr(gh_issue, "_TIMELINE_JQ"))


class ExceptionRecordsDeferralTests(unittest.TestCase):
    """harmonic-forge#1564 AC1 (amended): a recorded exception whose comment
    posts writes exactly one deferral entry, whose `operator_login` is the
    POST response's `user.login`; `parent-epic`, or a failed post, writes
    none. AC16: the comment ends with the release sentence R-0352 carries."""

    REPO = "vitalharmony/hrse"
    #: Real-shaped: `gh api .../comments -X POST` with no --jq prints the
    #: whole created comment.
    POSTED = json.dumps({
        "id": 7153133999,
        "html_url": "https://github.com/vitalharmony/hrse/issues/2757#issuecomment-7153133999",
        "user": {"login": "vitalharmony", "id": 1, "type": "User"},
        "author_association": "OWNER",
        "performed_via_github_app": None,
        "body": "## R-0039 filing-bar exception: `blocked-on-prerequisite`\n\n...",
    })

    def setUp(self):
        import deferral_store
        self.ds = deferral_store
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        for target in (patch.object(deferral_store, "DEFAULT_CANDIDATES_DIR", self.base),
                       patch.object(gh_issue.handoff_owed, "discharge", return_value=1),
                       patch("gh_issue_exceptions._link_blocker", return_value=True)):
            target.start()
            self.addCleanup(target.stop)

    def _args(self, exception):
        class A:
            pass
        a = A()
        a.repo, a.handoff_exception = self.REPO, exception
        a.handoff_exception_reason, a.blocked_by = "waits on hrse#1810", "vitalharmony/hrse#1810"
        return a

    def _file(self, exception, returncode=0, stdout=None):
        stdout = self.POSTED if stdout is None else stdout
        err = io.StringIO()
        with patch("gh_issue_common._run",
                          return_value=_completed(stdout=stdout, returncode=returncode)) as run, \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            ok = gh_issue._discharge_exception(self._args(exception), 2757, "https://x/2757")
        self.stderr = err.getvalue()
        return ok, run

    def _entries(self):
        directory = self.base / "deferrals"
        return sorted(directory.glob("*.json")) if directory.exists() else []

    def test_blocked_on_prerequisite_records_deferral_with_the_filing_login(self):
        ok, _ = self._file("blocked-on-prerequisite")
        self.assertTrue(ok)
        self.assertEqual([p.name for p in self._entries()], ["vitalharmony__hrse__2757.json"])
        entry = self.ds.deferral_entry(self.REPO, 2757)
        self.assertEqual(entry["source"], "filing")
        self.assertEqual(entry["operator_login"], "vitalharmony")

    def test_deferred_design_record_records_deferral(self):
        ok, _ = self._file("deferred-design-record")
        self.assertTrue(ok)
        self.assertEqual(len(self._entries()), 1)
        self.assertEqual(self.ds.deferral_entry(self.REPO, 2757)["operator_login"], "vitalharmony")

    def test_an_unparseable_response_records_without_a_login_and_names_the_recovery(self):
        for stdout in ("", "not json", json.dumps({"user": None})):
            with self.subTest(stdout=stdout):
                ok, _ = self._file("blocked-on-prerequisite", stdout=stdout)
                self.assertTrue(ok)
                self.assertNotIn("operator_login", self.ds.deferral_entry(self.REPO, 2757))
                lines = [l for l in self.stderr.splitlines() if "record_deferral.py" in l]
                self.assertEqual(len(lines), 1)
                self.assertIn(f"--repo {self.REPO} --issue 2757 --operator-login", lines[0])

    def test_parent_epic_records_nothing(self):
        ok, _ = self._file("parent-epic")
        self.assertTrue(ok)
        self.assertEqual(self._entries(), [])

    def test_a_failed_comment_records_nothing(self):
        ok, _ = self._file("deferred-design-record", returncode=1)
        self.assertFalse(ok)
        self.assertEqual(self._entries(), [])

    def test_the_posted_heading_is_byte_identical(self):
        _, run = self._file("blocked-on-prerequisite")
        body = next(a for a in run.call_args[0][0] if a.startswith("body="))
        self.assertTrue(body.startswith(
            "body=## R-0039 filing-bar exception: `blocked-on-prerequisite`\n\n"))

    def test_the_deferral_comment_ends_with_the_release_sentence(self):
        """AC16."""
        _, run = self._file("blocked-on-prerequisite")
        body = next(a for a in run.call_args[0][0] if a.startswith("body="))
        self.assertTrue(body.rstrip("\n").endswith(self.ds.RELEASE_SENTENCE))

    def test_r_0352_carries_the_release_sentence(self):
        """AC16."""
        text = (Path(__file__).resolve().parents[2] / "rules" / "universal-agent.md").read_text(
            encoding="utf-8")
        span = text[text.index("<!-- R-0352 -->"):text.index("<!-- /R-0352 -->")]
        flat = " ".join(span.replace("**", "").split())
        self.assertIn(" ".join(self.ds.RELEASE_SENTENCE.split()), flat)


def _field_list(*names, total=None, extra=0):
    """A `gh project field-list` payload defining `names` (single-selects with
    the options below) plus Title and `extra` filler fields."""
    options = {"Tier": ["fast", "standard", "deep"],
               "Theme": ["Platform", "Tooling"],
               "Venture": ["Forge", "HRSE"]}
    fields = [{"name": "Title"}] + [
        {"name": n, "options": [{"name": o} for o in options.get(n, [])]} for n in names]
    fields += [{"name": f"F{i}"} for i in range(extra)]
    return json.dumps({"fields": fields,
                       "totalCount": len(fields) if total is None else total})


ALL_FIELDS = ["--tier", "fast", "--theme", "Tooling", "--venture", "Forge"]


class TestFilingBoardFields(unittest.TestCase):
    """harmonic-forge#1748: a filing refuses, before the issue exists, a board
    Tier/Theme/Venture its handoff would later be refused for."""

    def _main(self, argv, payload=None, rc=0, board=("vitalharmony", "3")):
        reads: list[list[str]] = []

        def run_board(cmd, check=True, owner=None):
            reads.append(cmd)
            return _completed(payload if payload is not None else "", returncode=rc)

        with patch.object(sys, "argv", ["gh_issue.py", "--repo", FORGE, "--title", "t",
                                        "--milestone", "0.3"] + argv), \
             patch("gh_issue.filing_board_field_errors", _ORIGINAL_FILING_BOARD_FIELD_ERRORS), \
             patch("gh_issue.fetch_milestones", return_value=FORGE_MILESTONES), \
             patch("gh_issue.apply_project_identity"), \
             patch("gh_issue.resolve_board_for_repo", return_value=board) as resolve, \
             patch("gh_issue_common._run_board", side_effect=run_board), \
             patch("gh_issue.create_issue", return_value=None) as created, \
             contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                code = gh_issue.main()
            except SystemExit as exc:
                code = exc.code
        field_reads = [c for c in reads if "field-list" in c]
        return code, created, field_reads, resolve, err.getvalue()

    def test_a_omitted_theme_and_venture_refuse_naming_every_option(self):
        code, created, _, _, err = self._main(
            ["--tier", "fast"], _field_list("Tier", "Theme", "Venture"))
        self.assertEqual(code, 2)
        created.assert_not_called()
        for text in ("--theme is required", "--venture is required",
                     "Platform", "Tooling", "Forge", "HRSE"):
            self.assertIn(text, err)

    def test_a_omitted_tier_alone_refuses(self):
        code, created, _, _, err = self._main(
            ["--theme", "Tooling", "--venture", "Forge"], _field_list("Tier", "Theme", "Venture"))
        self.assertEqual(code, 2)
        created.assert_not_called()
        self.assertIn("--tier is required", err)
        self.assertNotIn("--theme is required", err)

    def test_b_invalid_value_refuses_and_lowercase_is_accepted(self):
        code, created, _, _, err = self._main(
            ["--tier", "fast", "--theme", "Nope", "--venture", "Forge"],
            _field_list("Tier", "Theme", "Venture"))
        self.assertEqual(code, 2)
        created.assert_not_called()
        self.assertIn("Theme has no option 'Nope'", err)
        self.assertIn("Platform, Tooling", err)
        code, created, _, _, _ = self._main(
            ["--tier", "fast", "--theme", "tooling", "--venture", "forge"],
            _field_list("Tier", "Theme", "Venture"))
        created.assert_called_once()

    def test_b_every_problem_is_reported_in_one_run(self):
        code, created, _, _, err = self._main(
            ["--tier", "fast", "--theme", "Nope"], _field_list("Tier", "Theme", "Venture"))
        self.assertEqual(code, 2)
        self.assertIn("Theme has no option 'Nope'", err)
        self.assertIn("--venture is required", err)

    def test_c_a_field_the_board_does_not_define_is_not_required(self):
        code, created, _, _, _ = self._main([], _field_list("Status"))
        created.assert_called_once()

    def test_c_an_explicit_value_for_an_undefined_field_refuses(self):
        code, created, _, _, err = self._main(
            ["--tier", "fast", "--theme", "Tooling"], _field_list("Tier"))
        self.assertEqual(code, 2)
        created.assert_not_called()
        self.assertIn("defines no 'Theme' field", err)

    def test_post_create_field_read_uses_the_same_limit(self):
        with patch("gh_issue_common._run_board",
                   side_effect=[_completed('{"id": "P"}'), _completed('{"fields": []}')]) as run_board, \
             contextlib.redirect_stderr(io.StringIO()):
            gh_issue._fetch_project_context("o", "3", ["Tier"])
        reads = [c.args[0] for c in run_board.call_args_list if "field-list" in c.args[0]]
        self.assertEqual(reads[0][-2:], ["--limit", str(gh_issue.FILING_FIELD_LIST_LIMIT)])

    def test_c_an_unresolved_board_is_not_gated(self):
        with patch("gh_issue.resolve_board_for_repo", side_effect=SystemExit("unmapped")), \
             patch("gh_issue_common._run_board") as run_board, \
             patch.object(sys, "argv", ["gh_issue.py", "--repo", FORGE, "--title", "t",
                                        "--milestone", "0.3"]), \
             patch("gh_issue.filing_board_field_errors", _ORIGINAL_FILING_BOARD_FIELD_ERRORS), \
             patch("gh_issue.fetch_milestones", return_value=FORGE_MILESTONES), \
             patch("gh_issue.apply_project_identity"), \
             patch("gh_issue.create_issue", return_value=None) as created, \
             contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(io.StringIO()):
            gh_issue.main()
        self.assertFalse([c for c in run_board.call_args_list if "field-list" in c.args[0]])
        created.assert_called_once()

    def test_d_every_failed_read_refuses_before_creation(self):
        cases = {
            "rc 1": ("", 1),
            "bad json": ("{not json", 0),
            "no fields key": (json.dumps({"totalCount": 0}), 0),
            "empty": (json.dumps({"fields": [], "totalCount": 0}), 0),
            "short page": (_field_list("Tier", "Theme", "Venture", total=20), 0),
            "at the limit": (_field_list("Tier", "Theme", "Venture", extra=96), 0),
        }
        for label, (payload, rc) in cases.items():
            with self.subTest(label):
                code, created, _, _, err = self._main(ALL_FIELDS, payload, rc=rc)
                self.assertEqual(code, 2)
                created.assert_not_called()
                self.assertIn("nothing was filed", err)

    def test_e_filing_fields_equal_the_handoff_gate(self):
        import l1_post
        self.assertEqual({name for _, name in gh_issue.FILING_REQUIRED_FIELDS},
                         set(l1_post.BOARD_FIELDS_REQUIRED))
        self.assertEqual(gh_issue.FILING_FIELD_LIST_LIMIT, l1_post.FIELD_LIST_LIMIT)

    def test_f_the_override_pair_is_the_board_read(self):
        code, created, reads, resolve, _ = self._main(
            ALL_FIELDS + ["--project-owner", "X", "--project-number", "9"],
            _field_list("Tier", "Theme", "Venture"))
        created.assert_called_once()
        self.assertEqual(reads[0][3:6], ["9", "--owner", "X"])
        resolve.assert_not_called()

    def test_f_defer_existing_makes_no_field_list_read(self):
        with patch.object(sys, "argv", ["gh_issue.py", "--repo", FORGE,
                                        "--defer-existing", "7"] + DEFER), \
             patch("gh_issue.filing_board_field_errors",
                   wraps=_ORIGINAL_FILING_BOARD_FIELD_ERRORS) as check, \
             patch("gh_issue.apply_project_identity"), \
             patch("gh_issue._defer_existing", return_value=0):
            self.assertEqual(gh_issue.main(), 0)
        check.assert_not_called()

    def test_board_fields_set_shares_the_option_check(self):
        import board_fields
        self.assertFalse(hasattr(board_fields, "_option_error"))
        src = Path(board_fields.__file__).read_text()
        self.assertIn("gh_issue.board_option_error(", src)


PARKING_MILESTONES = {"0.3": 1, "0.5": 3, "Later": 2}


class TestParkedWithHandoff(unittest.TestCase):
    """harmonic-forge#1749: a future-release filing that keeps its handoff owed."""

    def _main(self, argv, milestones=PARKING_MILESTONES, repo=FORGE, filters=True):
        posts: list[list[str]] = []

        def run(cmd, check=False):
            posts.append(cmd)
            return _completed("")

        with patch.object(sys, "argv", ["gh_issue.py", "--repo", repo] + argv), \
             patch("gh_issue.fetch_milestones", return_value=milestones), \
             patch("gh_issue.apply_project_identity"), \
             patch("gh_issue.repo_filters_milestones", return_value=filters), \
             patch("gh_issue.create_issue",
                   return_value="https://github.com/o/r/issues/42") as created, \
             patch("gh_issue._route_at_filing", return_value=None), \
             patch("gh_issue.resolve_board_for_repo", return_value=(None, None)), \
             patch("gh_issue_common._run", side_effect=run), \
             patch("gh_issue.handoff_owed.record") as record, \
             patch("gh_issue.handoff_owed.discharge", return_value=1) as discharge, \
             contextlib.redirect_stdout(io.StringIO()) as out, \
             contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                code = gh_issue.main()
            except SystemExit as exc:
                code = exc.code
        return code, created, record, discharge, posts, out.getvalue() + err.getvalue()

    PARK = ["--title", "t", "--milestone", "0.5", "--parked-with-handoff", "r"]

    def test_a_files_with_no_comment_and_keeps_the_obligation(self):
        code, created, record, discharge, posts, out = self._main(self.PARK)
        self.assertEqual(code, 0)
        created.assert_called_once()
        self.assertFalse([c for c in posts if "comments" in " ".join(c)])
        discharge.assert_not_called()
        self.assertEqual(record.call_args.kwargs["route"],
                         {"kind": "parked-handoff", "milestone": "0.5", "reason": "r"})
        self.assertIn("--milestone-ack=r", out)

    def test_b_body_ends_with_the_parked_line(self):
        _, created, *_ = self._main(self.PARK)
        body = created.call_args.args[2]
        self.assertTrue(body.rstrip().endswith("Parked-with-handoff: 0.5 — r"), body)

    def _refused(self, argv, **kw):
        code, created, _, _, _, out = self._main(argv, **kw)
        self.assertEqual(code, 2, out)
        created.assert_not_called()
        return out

    def test_c_the_current_release_is_refused(self):
        out = self._refused(["--title", "t", "--milestone", "0.3", "--parked-with-handoff", "r"])
        self.assertIn("--parked-with-handoff applies only to a parking milestone", out)

    def test_c_hrse_platform_is_refused(self):
        out = self._refused(["--title", "t", "--milestone", "Platform",
                             "--parked-with-handoff", "r"],
                            milestones=HRSE_MILESTONES, repo=HRSE)
        self.assertIn("--milestone 'Platform': it is not a numbered release", out)

    def test_c_later_is_refused(self):
        out = self._refused(["--title", "t", *TO_LATER, "--parked-with-handoff", "r"])
        self.assertIn("refuses 'Later': it is not a numbered release", out)

    def test_c_a_non_release_title_is_refused(self):
        # F1749 preclose pass 1: the property, not the one title `Later`.
        out = self._refused(["--title", "t", "--milestone", "Icebox",
                             "--parked-with-handoff", "r"],
                            milestones={**PARKING_MILESTONES, "Icebox": 99})
        self.assertIn("--milestone 'Icebox': it is not a numbered release", out)

    def test_c_a_repo_with_no_milestones_is_refused(self):
        # F1749 preclose pass 1: AC4's no-milestones refusal had no test.
        out = self._refused(self.PARK, milestones={})
        self.assertIn("--parked-with-handoff applies only to a parking milestone", out)

    def test_c_a_repo_whose_belt_does_not_filter_milestones_is_refused(self):
        out = self._refused(self.PARK, filters=False)
        self.assertIn("active_milestones", out)

    def test_c_repo_filters_milestones_reads_the_manifest(self):
        # F1749 sticky-wicket PATCH: _main mocks repo_filters_milestones, so
        # exercise the real lookup here with only manifest.load patched.
        import manifest
        projects = [
            manifest.Project(name="hrse", prefix="H", repo="vitalharmony/hrse",
                             active_milestones=("@current-release", "Platform")),
            manifest.Project(name="infra", prefix="I", repo="vitalharmony/cymagraph-infra",
                             active_milestones=()),
        ]
        with patch("manifest.load", return_value=projects):
            self.assertTrue(gh_issue.repo_filters_milestones(" VitalHarmony/HRSE "))
            self.assertFalse(gh_issue.repo_filters_milestones("vitalharmony/cymagraph-infra"))
            self.assertFalse(gh_issue.repo_filters_milestones("vitalharmony/absent"))
        with patch("manifest.load", side_effect=OSError("unreadable")):
            self.assertFalse(gh_issue.repo_filters_milestones("vitalharmony/hrse"))

    def test_c_with_the_deferral_pair_is_refused(self):
        out = self._refused(self.PARK + DEFER)
        self.assertIn("are two parking routes; pass one", out)

    def test_c_with_a_handoff_exception_is_refused(self):
        out = self._refused(self.PARK + ["--handoff-exception", "awaiting-ui-grant",
                                         "--handoff-exception-reason", "**UI change:** x"])
        # The usage line always names --parked-with-handoff, and the parking
        # refusal also rejects this pair, so assert on this refusal's own text.
        self.assertIn("it cannot be filed with --handoff-exception", out)

    def test_c_blank_multiline_and_marker_reasons_are_refused(self):
        for reason, why in (("   ", "needs a non-empty reason"),
                            ("a\nb", "takes a one-line reason"),
                            ("x <!-- l1-post y", "may not carry the reserved l1-post marker")):
            with self.subTest(reason=reason):
                out = self._refused(["--title", "t", "--milestone", "0.5",
                                     "--parked-with-handoff", reason])
                self.assertIn(f"--parked-with-handoff {why}", out)

    def test_c_with_defer_existing_is_refused(self):
        out = self._refused(["--defer-existing", "7", "--parked-with-handoff", "r"] + DEFER)
        self.assertIn("--parked-with-handoff files a new issue; --defer-existing", out)

    def test_d_neither_route_names_both(self):
        out = self._refused(["--title", "t", "--milestone", "0.5"])
        self.assertIn("--parked-with-handoff \"<reason>\", which keeps it owed", out)
        self.assertIn("--deferral-trigger and --deferral-owner (R-0352)", out)

    def test_d_the_deferral_route_is_unchanged(self):
        code, created, record, discharge, posts, _ = self._main(
            ["--title", "t", "--milestone", "0.5"] + DEFER)
        self.assertEqual(code, 0)
        discharge.assert_called_once()
        self.assertEqual(record.call_args.kwargs["route"]["kind"], "deferral")
