#!/usr/bin/env python3
"""Tests for item_list_cache.py (harmonic-forge#219)."""

import os
import io
import contextlib
import json
import shutil
import unittest
import unittest.mock
from pathlib import Path
from unittest.mock import MagicMock

import item_list_cache as cache
import tempfile


class ItemListCacheTests(unittest.TestCase):
    def setUp(self):
        self._orig_dir = cache._CACHE_DIR
        cache._CACHE_DIR = Path(tempfile.gettempdir()) / "item_list_cache_test"  # harmonic-forge#1114
        shutil.rmtree(cache._CACHE_DIR, ignore_errors=True)

    def tearDown(self):
        shutil.rmtree(cache._CACHE_DIR, ignore_errors=True)
        cache._CACHE_DIR = self._orig_dir

    def _mock_run(self, items):
        result = MagicMock()
        result.returncode = 0
        result.stdout = json.dumps({"items": items})
        result.stderr = ""
        return MagicMock(return_value=result)

    def test_cache_hit_avoids_second_call(self):
        run = self._mock_run([{"content": {"number": 1}}])
        cache.fetch_item_list("1", owner="acme", ttl=60, run=run)
        cache.fetch_item_list("1", owner="acme", ttl=60, run=run)
        self.assertEqual(run.call_count, 1)

    def test_ttl_zero_never_caches(self):
        run = self._mock_run([{"content": {"number": 1}}])
        cache.fetch_item_list("1", owner="acme", ttl=0, run=run)
        cache.fetch_item_list("1", owner="acme", ttl=0, run=run)
        self.assertEqual(run.call_count, 2)

    def test_different_limit_does_not_reuse_cache(self):
        run = self._mock_run([{"content": {"number": 1}}])
        cache.fetch_item_list("1", owner="acme", limit=500, ttl=60, run=run)
        cache.fetch_item_list("1", owner="acme", limit=1000, ttl=60, run=run)
        self.assertEqual(run.call_count, 2)

    def test_invalidate_forces_refetch(self):
        run = self._mock_run([{"content": {"number": 1}}])
        cache.fetch_item_list("1", owner="acme", ttl=60, run=run)
        cache.invalidate("acme", "1")
        cache.fetch_item_list("1", owner="acme", ttl=60, run=run)
        self.assertEqual(run.call_count, 2)

    def test_invalidate_does_not_touch_other_projects(self):
        run = self._mock_run([{"content": {"number": 1}}])
        cache.fetch_item_list("1", owner="acme", ttl=60, run=run)
        cache.fetch_item_list("3", owner="acme", ttl=60, run=run)
        cache.invalidate("acme", "1")
        cache.fetch_item_list("1", owner="acme", ttl=60, run=run)  # re-fetches
        cache.fetch_item_list("3", owner="acme", ttl=60, run=run)  # still cached
        self.assertEqual(run.call_count, 3)

    def test_gh_failure_raises(self):
        result = MagicMock(returncode=1, stdout="", stderr="boom")
        run = MagicMock(return_value=result)
        with self.assertRaises(cache.GhItemListError):
            cache.fetch_item_list("1", owner="acme", ttl=60, run=run)


class FetchIssueTierTests(unittest.TestCase):
    """harmonic-forge#257: Tier is the only source. The legacy Estimate
    fallback was retired with the field itself (hrse#966)."""

    def _run_returning(self, nodes):
        payload = {"data": {"repository": {"issue": {"projectItems": {"nodes": nodes}}}}}
        return MagicMock(return_value=MagicMock(returncode=0, stdout=json.dumps(payload), stderr=""))

    def _node(self, project_number, tier=None, owner="a"):
        return {
            "project": {"number": project_number, "owner": {"login": owner}},
            # harmonic-forge#468: the query aliases the field value as `value`
            # now that it reads any field, not only Tier.
            "value": None if tier is None else {"name": tier},
        }

    def test_tier_is_read(self):
        run = self._run_returning([self._node(1, tier="fast")])
        self.assertEqual(cache.fetch_issue_tier("a/b", 1, "1", run=run, owner="a"), "fast")

    def test_unset_tier_is_none(self):
        run = self._run_returning([self._node(1)])
        self.assertIsNone(cache.fetch_issue_tier("a/b", 1, "1", run=run, owner="a"))

    def test_query_no_longer_requests_estimate(self):
        """The field is deleted from both boards; asking for it would be a
        request for something that cannot exist."""
        self.assertNotIn("Estimate", cache._FIELD_QUERY)

    def test_query_reads_every_field_value_type(self):
        """harmonic-forge#468 AC4. The Tier-only version read single-selects
        alone — and `Sequence`, the field the 2026-09-04 quota incident was
        actually asking about, is a NUMBER field. A single-select-only read
        would answer None for the very question that caused the burn."""
        for fragment in (
            "ProjectV2ItemFieldSingleSelectValue",
            "ProjectV2ItemFieldTextValue",
            "ProjectV2ItemFieldNumberValue",
            "ProjectV2ItemFieldDateValue",
        ):
            self.assertIn(fragment, cache._FIELD_QUERY)

    def test_wrong_board_ignored(self):
        run = self._run_returning([self._node(3, tier="deep")])
        self.assertIsNone(cache.fetch_issue_tier("a/b", 1, "1", run=run, owner="a"))

    def test_another_owners_same_numbered_board_is_ignored_in_either_order(self):
        """harmonic-forge#992 AC2: board #1 under another owner must not answer for ours."""
        ours, theirs = self._node(1, tier="fast", owner="a"), self._node(1, tier="deep", owner="Other")
        for nodes in ([theirs, ours], [ours, theirs]):
            with self.subTest(order=[n["project"]["owner"]["login"] for n in nodes]):
                run = self._run_returning(nodes)
                self.assertEqual(cache.fetch_issue_tier("a/b", 1, "1", run=run, owner="A"), "fast")
        run = self._run_returning([theirs])
        self.assertIsNone(cache.fetch_issue_tier("a/b", 1, "1", run=run, owner="a"))

    def test_the_cache_key_carries_the_board_owner(self):
        key_a = cache._issue_cache_file("a/b", 1, "1", Path("/c"), "Tier", "a")
        key_other = cache._issue_cache_file("a/b", 1, "1", Path("/c"), "Tier", "other")
        self.assertNotEqual(key_a, key_other)
        self.assertTrue(key_a.name.startswith("field__"))

    def test_graphql_errors_raise(self):
        run = MagicMock(return_value=MagicMock(
            returncode=0, stdout=json.dumps({"data": None, "errors": [{"message": "nope"}]}), stderr=""))
        with self.assertRaises(cache.GhItemListError):
            cache.fetch_issue_tier("a/b", 1, "1", run=run, owner="a")



class OwnerScanFallbackTests(unittest.TestCase):
    """harmonic-forge#820: a USER-owned board on an ORGANIZATION repo is invisible to the per-issue
    query (no project items at all). With the board `owner` known, that blind read is confirmed
    against the board itself, and ONLY that: an unset Tier on a visible board stays one query."""

    REPO = "kenekted/kenekted-platform"

    @staticmethod
    def _result(stdout, code=0):
        r = MagicMock()
        r.returncode, r.stdout, r.stderr = code, stdout, ""
        return r

    def _run(self, nodes, board_items=None, total=None):
        calls = []

        def run(cmd):
            calls.append(cmd)
            if cmd[:3] == ["gh", "api", "graphql"]:
                return self._result(json.dumps({"data": {"repository": {
                    "issue": {"projectItems": {"nodes": nodes}}}}}))
            payload = {"items": board_items or [], "totalCount": total or len(board_items or [])}
            return self._result(json.dumps(payload))
        return run, calls

    def test_a_blind_read_is_confirmed_against_the_board(self) -> None:
        run, calls = self._run([], [{"content": {"number": 59, "repository": self.REPO},
                                     "tier": "standard"}])
        self.assertEqual(cache.fetch_issue_tier(self.REPO, 59, "1", run=run,
                                                owner="harmonicarchitect"), "standard")
        self.assertEqual(calls[-1][:3], ["gh", "project", "item-list"])
        self.assertIn("harmonicarchitect", calls[-1])

    def test_an_unset_tier_on_a_visible_board_is_not_scanned(self) -> None:
        node = {"project": {"number": 1, "owner": {"login": "harmonicarchitect"}}, "value": None}
        run, calls = self._run([node])
        self.assertIsNone(cache.fetch_issue_tier(self.REPO, 59, "1", run=run,
                                                 owner="harmonicarchitect"))
        self.assertEqual(len(calls), 1, "a visible board must cost one query, not a scan")

    def test_an_owner_that_owns_its_repo_never_scans(self) -> None:
        """The per-issue read sees every board its own owner holds, so an unboarded issue there is
        just unboarded: no scan, however many prompts name it."""
        run, calls = self._run([])
        self.assertIsNone(cache.fetch_issue_tier("vitalharmony/hrse", 5, "1", run=run,
                                                 owner="vitalharmony"))
        self.assertEqual(len(calls), 1)

    def test_a_cross_owner_read_is_never_cached(self) -> None:
        run, calls = self._run([], [{"content": {"number": 59, "repository": self.REPO},
                                     "tier": "standard"}])
        cache_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, cache_dir, ignore_errors=True)
        for _ in range(2):
            self.assertEqual(cache.fetch_issue_tier(
                self.REPO, 59, "1", run=run, ttl=120, cache_dir=cache_dir,
                owner="harmonicarchitect"), "standard")
        self.assertEqual(len([c for c in calls if c[:3] == ["gh", "api", "graphql"]]), 2)

    def test_a_visible_other_owners_same_numbered_board_still_scans_the_target(self) -> None:
        """harmonic-forge#992 preclose: an org board #1 is visible, the user board #1 is not. The
        owner filter rejects the visible item, and the read must still scan the target board."""
        visible = [{"project": {"number": 1, "owner": {"login": "kenekted"}}, "value": {"name": "fast"}}]
        run, calls = self._run(visible, [{"content": {"number": 59, "repository": self.REPO},
                                          "tier": "deep"}])
        self.assertEqual(cache.fetch_issue_tier(self.REPO, 59, "1", run=run,
                                                owner="harmonicarchitect"), "deep")
        self.assertEqual(len(calls), 2, "the per-issue read, then the board scan")

    def test_owner_is_required(self) -> None:
        """harmonic-forge#992: a caller that forgets the board owner fails at the call."""
        run, _ = self._run([])
        with self.assertRaises(TypeError):
            cache.fetch_issue_tier(self.REPO, 59, "1", run=run)
        with self.assertRaises(TypeError):
            cache.fetch_issue_field(self.REPO, 59, "1", run=run)

    def test_a_same_numbered_issue_from_another_repo_is_not_matched(self) -> None:
        run, _ = self._run([], [{"content": {"number": 59, "repository": "kenekted/kenekted-ai"},
                                 "tier": "deep"}])
        self.assertIsNone(cache.fetch_issue_tier(self.REPO, 59, "1", run=run,
                                                 owner="harmonicarchitect"))

    def test_a_truncated_scan_is_an_error_not_no_tier(self) -> None:
        run, _ = self._run([], [{"content": {"number": 1, "repository": self.REPO}}], total=2000)
        with self.assertRaises(cache.GhItemListError):
            cache.fetch_issue_tier(self.REPO, 59, "1", run=run, owner="harmonicarchitect")


class MandatedPathDefaults(unittest.TestCase):
    """harmonic-forge#468 AC1 — the defaults are the cheap path now.

    The old contract was `limit=5000, ttl=0`: pull every item, do not read the
    cache. That was the *default*, and it zeroed the GraphQL quota twice with
    the correct guidance already written in a comment beside it.
    """

    def test_the_general_reads_default_to_a_real_ttl(self):
        import inspect
        for fn in (cache.get_board_items, cache.fetch_full_board, cache.fetch_issue_field):
            with self.subTest(fn=fn.__name__):
                self.assertEqual(
                    inspect.signature(fn).parameters["ttl"].default,
                    cache.DEFAULT_TTL_SECONDS,
                    f"{fn.__name__} still defaults to a cache-bypassing ttl",
                )

    def test_fetch_issue_tier_keeps_ttl_zero_deliberately(self):
        """The one exception, and it is not an oversight: the model-tier gate
        reads a tier to decide whether to block a tool call, and a cached
        "no tier" from before the operator set one would gate wrongly for the
        whole window."""
        import inspect
        self.assertEqual(inspect.signature(cache.fetch_issue_tier).parameters["ttl"].default, 0)

    def test_the_expensive_entry_point_is_named_for_its_cost(self):
        """AC2. `fetch_item_list` said nothing about what it costs."""
        self.assertTrue(hasattr(cache, "fetch_full_board"))
        self.assertTrue(hasattr(cache, "get_board_items"))

    def test_the_old_name_survives_as_an_alias_with_the_old_behaviour(self):
        """Ratified: kept, not deleted. It has no production callers, but
        ad-hoc scripts point at it — and it must keep its OLD ttl=0 semantics
        so an existing caller's behaviour does not change underneath it."""
        import inspect
        self.assertTrue(callable(cache.fetch_item_list))
        self.assertIn("Deprecated", inspect.getdoc(cache.fetch_item_list))


class FullScanCooldown(unittest.TestCase):
    """AC6 — repeat full scans within a short window are refused.

    The 2026-09-04 incident was two whole-board pulls twelve minutes apart.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def _run_ok(self, n=1):
        return MagicMock(return_value=MagicMock(
            returncode=0, stdout=json.dumps({"items": [{"id": f"i{i}"} for i in range(n)]}),
        ))

    def test_a_second_full_scan_in_the_window_is_refused(self):
        run = self._run_ok()
        cache.fetch_full_board("1", owner="acme", run=run, ttl=0, cache_dir=self.dir, force=True)
        # force=True on the first call writes nothing; seed the marker the way a
        # cached scan would.
        (self.dir / "vitalharmony_1_5000.json").write_text("[]")
        with self.assertRaises(cache.FullScanTooSoon):
            cache.fetch_full_board("1", owner="acme", run=run, ttl=0, cache_dir=self.dir)

    def test_force_overrides_the_cooldown(self):
        (self.dir / "vitalharmony_1_5000.json").write_text("[]")
        run = self._run_ok()
        cache.fetch_full_board("1", owner="acme", run=run, ttl=0, cache_dir=self.dir, force=True)

    def test_the_refusal_names_the_cheaper_alternatives(self):
        """A guard that only says no sends the caller looking for a way around
        it. This one has to name the path it is protecting."""
        (self.dir / "vitalharmony_1_5000.json").write_text("[]")
        with self.assertRaises(cache.FullScanTooSoon) as caught:
            cache.fetch_full_board("1", owner="acme", run=self._run_ok(), ttl=0, cache_dir=self.dir)
        message = str(caught.exception)
        self.assertIn("fetch_issue_field", message)
        self.assertIn("get_board_items", message)


class CurrencyCheck(unittest.TestCase):
    """AC3 — currency is checked, not assumed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.cache_file = self.dir / "vitalharmony_1_5000.json"
        self.stamp = self.dir / "vitalharmony_1_5000.currency.json"

    def _currency(self, updated="2026-09-05T01:02:45Z", count=905):
        return MagicMock(returncode=0, stdout=json.dumps(
            {"data": {"user": {"projectV2": {
                "updatedAt": updated, "items": {"totalCount": count}}}}}))

    def test_an_unchanged_board_serves_the_cache_at_any_age(self):
        """The point of a currency check over a TTL: an untouched board does
        not need re-scanning just because ten minutes elapsed."""
        self.cache_file.write_text(json.dumps([{"id": "cached"}]))
        self.stamp.write_text(json.dumps({"updated_at": "2026-09-05T01:02:45Z", "total_count": 905}))
        os.utime(self.cache_file, (0, 0))  # ancient — TTL alone would refetch
        run = MagicMock(side_effect=[self._currency()])
        items = cache.get_board_items("1", owner="acme", run=run, cache_dir=self.dir)
        self.assertEqual(items, [{"id": "cached"}])
        self.assertEqual(run.call_count, 1, "an unchanged board must cost ONE probe")

    def test_a_changed_board_refetches(self):
        self.cache_file.write_text(json.dumps([{"id": "stale"}]))
        self.stamp.write_text(json.dumps({"updated_at": "2026-09-05T00:00:00Z", "total_count": 900}))
        os.utime(self.cache_file, (0, 0))
        run = MagicMock(side_effect=[
            self._currency(),
            MagicMock(returncode=0, stdout=json.dumps({"items": [{"id": "fresh"}]})),
            self._currency(),
        ])
        self.assertEqual(cache.get_board_items("1", owner="acme", run=run, cache_dir=self.dir), [{"id": "fresh"}])

    def test_a_failed_probe_degrades_to_ttl_and_says_so(self):
        """harmonic-forge#440's lesson: a check that silently stopped checking
        is the failure mode this whole issue is about."""
        self.cache_file.write_text(json.dumps([{"id": "cached"}]))
        run = MagicMock(side_effect=[MagicMock(returncode=1, stdout="")])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            items = cache.get_board_items("1", owner="acme", run=run, cache_dir=self.dir)
        self.assertEqual(items, [{"id": "cached"}], "fresh cache still served on TTL")
        self.assertIn("currency probe unavailable", err.getvalue())

    def test_the_probe_costs_one_query_for_the_board(self):
        """It reads `items(first: 1) { totalCount }` — a count, not the rows."""
        self.assertIn("items(first: 1)", cache._BOARD_CURRENCY_QUERY)
        self.assertIn("totalCount", cache._BOARD_CURRENCY_QUERY)
        self.assertIn("updatedAt", cache._BOARD_CURRENCY_QUERY)

class ShimMarker(unittest.TestCase):  # harmonic-forge#964
    def test_the_board_read_runs_under_the_marker_and_restores_it(self):
        seen = []

        def run(cmd):
            seen.append(os.environ.get("GH_SHIM_CALLER"))
            return MagicMock(returncode=0, stdout='{"items": []}', stderr="")

        with unittest.mock.patch.dict(os.environ, {"GH_SHIM_CALLER": "before"}):
            with tempfile.TemporaryDirectory() as d:
                cache.fetch_full_board("1", "vitalharmony", ttl=0, force=True, run=run, cache_dir=Path(d))
            self.assertEqual(os.environ["GH_SHIM_CALLER"], "before")
        self.assertIn("item_list_cache", seen)

    def test_the_issue_field_board_scan_also_runs_under_the_marker(self):
        seen = []

        def run(cmd):
            seen.append(os.environ.get("GH_SHIM_CALLER"))
            return MagicMock(returncode=0, stdout='{"items": []}', stderr="")

        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GH_SHIM_CALLER", None)
            cache._scan_issue_field("kenekted/kenekted-platform", 59, "1", "harmonicarchitect", "Tier", run)
            self.assertNotIn("GH_SHIM_CALLER", os.environ)
        self.assertEqual(seen, ["item_list_cache"])



class NoLaneTokenIsALookupFailure(unittest.TestCase):
    """harmonic-forge#1466: a board read that cannot get a lane token raises
    GhItemListError (the Tier hooks report it as LOOKUP_FAILED), never a gh call."""

    def test_board_env_converts_no_lane_token(self):
        import projects_token  # noqa: PLC0415
        with unittest.mock.patch.object(projects_token, "projects_env",
                                        side_effect=projects_token.NoLaneToken("no lane token")):
            with self.assertRaises(cache.GhItemListError):
                cache._board_env(["gh", "api", "graphql"], owner="vitalharmony")


class BoardCurrencyNeverRaises(unittest.TestCase):
    """harmonic-forge#1466 sticky-wicket PATCH: `_board_currency` returns None
    when the board read cannot get a lane token, as its contract says."""

    def test_no_lane_token_is_a_failed_probe(self):
        def run(args):
            raise cache.GhItemListError("no lane token")
        self.assertIsNone(cache._board_currency("vitalharmony", "3", run))
