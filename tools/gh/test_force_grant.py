#!/usr/bin/env python3
"""harmonic-forge#1169: the FORCE grant store, its record step, and its use
by preclose_check's plain --force. The store and GitHub are faked; nothing
reaches the operator's ~/.claude/state/force/."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "hooks"))

import force_grant as G  # noqa: E402
import preclose_check as P  # noqa: E402

REPO, ISSUE, KEY = "vitalharmony/harmonic-forge", 1166, "F1166"
SHA, MOVED = "a" * 40, "b" * 40
NOW = datetime(2026, 10, 23, 12, 0, tzinfo=timezone.utc)


def _done(stdout: str = "", code: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, stdout, "")


class Store(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(G, "FORCE_STATE_DIR", Path(tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {"LANE": "1"})
        env.start()
        self.addCleanup(env.stop)

    def pending(self, sha: str = SHA, now: datetime = NOW) -> dict:
        return G.write_pending(KEY, REPO, ISSUE, sha, "both findings fixed", "s1",
                               f"FORCE {KEY}: both findings fixed", now)

    def runner(self, body_holder: dict, fail_refetch: bool = False):
        def run(argv, **_kw):
            if "--method" in argv:
                body_holder["body"] = Path(argv[argv.index("-F") + 1].split("@", 1)[1]).read_text()
                return _done("https://github.com/vitalharmony/harmonic-forge/issues/1166#issuecomment-77")
            return _done("" if fail_refetch else body_holder["body"])
        return run

    def recorded(self) -> dict:
        self.pending()
        return G.record(KEY, now=NOW, runner=self.runner({}))


class RecordTests(Store):
    """AC2: public before usable."""

    def test_record_posts_refetches_and_marks_usable(self):
        grant = self.recorded()
        self.assertEqual(grant["status"], "usable")
        self.assertEqual(grant["comment_id"], "77")

    def test_the_record_receipt_shows_local_time_and_the_store_keeps_utc(self):
        """harmonic-forge#1951: what the operator reads is local; the grant stays UTC."""
        import functools  # noqa: PLC0415
        from zoneinfo import ZoneInfo  # noqa: PLC0415
        import instance  # noqa: PLC0415
        grant = self.recorded()
        out = io.StringIO()
        # Reforge pass 2 #1: the zone and the clock are pinned, so the receipt is
        # the same on every machine and in every year.
        now = datetime.fromisoformat(grant["expires_at"].replace("Z", "+00:00")) - timedelta(hours=1)
        with mock.patch.object(G, "record", return_value=grant), \
                mock.patch.object(instance, "timezone",
                                  return_value=(ZoneInfo(instance.DEFAULT_TIMEZONE), False)), \
                mock.patch.object(G, "local_time", functools.partial(instance.local_time, now=now)), \
                mock.patch.object(sys, "argv", ["force_grant.py", "record", "--key", KEY]), \
                mock.patch("sys.stdout", out):
            self.assertEqual(G.main(), 0)
            expected = instance.local_time(grant["expires_at"], now=now)
        # Preclose reforge pass 1 #9: a local clock time, not a UTC-only display.
        self.assertRegex(expected, r"^\d{1,2}:\d{2} [AP]M P[DS]T \(\d{2}:\d{2}Z\)$")
        self.assertIn(f" until {expected} -- ", out.getvalue())
        self.assertNotIn(grant["expires_at"], out.getvalue())
        stored = json.loads(G.grant_path(KEY).read_text())["expires_at"]
        self.assertRegex(stored, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

    def test_a_refetch_failure_leaves_it_pending_and_a_retry_completes(self):
        self.pending()
        with self.assertRaises(SystemExit):
            G.record(KEY, now=NOW, runner=self.runner({}, fail_refetch=True))
        self.assertEqual(json.loads(G.grant_path(KEY).read_text())["status"], "pending")
        self.assertEqual(G.record(KEY, now=NOW, runner=self.runner({}))["status"], "usable")

    def test_record_refuses_outside_lane_1_and_with_no_grant(self):
        with self.assertRaises(SystemExit):
            G.record(KEY, now=NOW, runner=self.runner({}))
        self.pending()
        with mock.patch.dict(os.environ, {"LANE": "2"}), self.assertRaises(SystemExit):
            G.record(KEY, now=NOW, runner=self.runner({}))


class RequireTests(Store):
    """AC3: bound, single use, narrow."""

    def require(self, sha: str = SHA, now: datetime = NOW):
        return G.require(REPO, ISSUE, sha, now)

    def test_a_usable_grant_for_the_head_is_accepted(self):
        self.recorded()
        self.assertEqual(self.require()["key"], KEY)

    def test_no_grant_pending_expired_consumed_and_moved_head_are_refused(self):
        with self.assertRaisesRegex(G.GrantRefused, "no FORCE grant"):
            self.require()
        self.pending()
        with self.assertRaisesRegex(G.GrantRefused, "pending"):
            self.require()
        G.record(KEY, now=NOW, runner=self.runner({}))
        with self.assertRaisesRegex(G.GrantRefused, "head moved"):
            self.require(MOVED)
        with self.assertRaisesRegex(G.GrantRefused, "expired"):
            self.require(now=NOW + timedelta(hours=G.TTL_HOURS + 1))
        G.consume(KEY, self.require()["granted_at"], SHA, NOW)
        with self.assertRaisesRegex(G.GrantRefused, "consumed"):
            self.require()


class GrantIdentityTests(Store):
    """Preclose pass 1, cluster 1: a grant write never lands on a grant it did not read."""

    def test_consume_refuses_a_grant_replaced_after_require(self):
        """Finding 1: a new FORCE line between require and consume is not spent."""
        self.recorded()
        token = G.require(REPO, ISSUE, SHA, NOW)["granted_at"]
        self.pending(now=NOW + timedelta(minutes=1))
        with self.assertRaises(G.GrantRefused) as caught:
            G.consume(KEY, token, SHA, NOW)
        self.assertIn("replaced", str(caught.exception))
        # harmonic-forge#1951 pass 2: the refusal's times are local, never the raw stored value.
        self.assertNotIn(token, str(caught.exception))
        # Preclose reforge pass 1 #3: the replacement grant's time is local too.
        newer = json.loads(G.grant_path(KEY).read_text())["granted_at"]
        self.assertNotEqual(newer, token)
        self.assertNotIn(newer, str(caught.exception))
        self.assertEqual(json.loads(G.grant_path(KEY).read_text())["status"], "pending")

    def test_record_refuses_when_the_grant_is_replaced_during_the_post(self):
        """Finding 2: a corrected FORCE line during the post is not overwritten."""
        self.pending()

        def run(argv, **_kw):
            if "--method" in argv:
                holder["body"] = Path(argv[argv.index("-F") + 1].split("@", 1)[1]).read_text()
                self.pending(now=NOW + timedelta(minutes=1))  # the operator's corrected line
                return _done("https://github.com/vitalharmony/harmonic-forge/issues/1166#issuecomment-77")
            return _done(holder["body"])

        holder: dict = {}
        with self.assertRaisesRegex(SystemExit, "replaced during the post") as caught:
            G.record(KEY, now=NOW, runner=run)
        newer = json.loads(G.grant_path(KEY).read_text())
        # Preclose reforge pass 1 #8: the newer grant's time is shown local, never raw.
        self.assertNotIn(newer["granted_at"], str(caught.exception))
        self.assertRegex(str(caught.exception), r"now granted [^)]*\(\d{2}:\d{2}Z\)")
        self.assertEqual((newer["status"], newer["granted_at"]), ("pending", "2026-10-23T12:01:00Z"))

    def test_a_late_record_never_revives_a_consumed_grant(self):
        """Finding 5: an overlapping record after consumption leaves it consumed."""
        self.pending()

        def run(argv, **_kw):
            if "--method" in argv:
                holder["body"] = Path(argv[argv.index("-F") + 1].split("@", 1)[1]).read_text()
                return _done("https://github.com/vitalharmony/harmonic-forge/issues/1166#issuecomment-77")
            # While this slow record waits on its refetch, another record and a
            # forced completion run to the end.
            G.record(KEY, now=NOW, runner=self.runner({}))
            G.consume(KEY, G.require(REPO, ISSUE, SHA, NOW)["granted_at"], SHA, NOW)
            return _done(holder["body"])

        holder: dict = {}
        G.record(KEY, now=NOW, runner=run)
        self.assertEqual(json.loads(G.grant_path(KEY).read_text())["status"], "consumed")
        with self.assertRaisesRegex(G.GrantRefused, "consumed"):
            G.require(REPO, ISSUE, SHA, NOW)


class ForceHeadEpochTests(unittest.TestCase):
    """F1169 pass 2: a post-verdict check carried across a reforge never binds."""

    def test_a_carried_post_verdict_check_yields_to_the_current_pass(self):
        import preclose_passes  # noqa: PLC0415
        receipt = {"reviewed_sha": "b" * 40, "status": "complete",
                   "pass_history": [{"sha": "a" * 40, "surviving": 2, "epoch": 0},
                                    {"sha": "a" * 40, "surviving": 2, "epoch": 0},
                                    {"sha": "b" * 40, "surviving": 1, "epoch": 1},
                                    {"sha": "b" * 40, "surviving": 1, "epoch": 1}],
                   "post_verdict_check": {"base_sha": "a" * 40, "head_sha": "c" * 40}}
        self.assertEqual(preclose_passes.force_head(receipt), "b" * 40)
        receipt["post_verdict_check"] = {"base_sha": "b" * 40, "head_sha": "d" * 40}
        self.assertEqual(preclose_passes.force_head(receipt), "d" * 40)


class ForceHeadRebasedTwinTests(unittest.TestCase):
    """harmonic-forge#1346: a post-verdict check whose base is a rebased twin of
    the latest pass binds the post-verdict head."""

    def _receipt(self, check: dict) -> dict:
        return {"reviewed_sha": "a" * 40, "status": "complete",
                "pass_history": [{"sha": "9" * 40, "surviving": 2, "epoch": 0},
                                 {"sha": "a" * 40, "surviving": 2, "epoch": 0}],
                "post_verdict_check": check}

    def test_pass_sha_binds_the_post_verdict_head_with_no_git(self):
        import preclose_passes  # noqa: PLC0415
        receipt = self._receipt({"base_sha": "b" * 40, "head_sha": "c" * 40, "pass_sha": "a" * 40})
        with mock.patch.object(preclose_passes, "accepts_entry",
                               side_effect=AssertionError("no git with pass_sha")):
            self.assertEqual(preclose_passes.force_head(receipt), "c" * 40)

    def test_a_pass_sha_naming_another_pass_falls_back_to_the_pass_head(self):
        import preclose_passes  # noqa: PLC0415
        receipt = self._receipt({"base_sha": "b" * 40, "head_sha": "c" * 40, "pass_sha": "9" * 40})
        with mock.patch.object(preclose_passes, "accepts_entry", return_value=True):
            self.assertEqual(preclose_passes.force_head(receipt), "a" * 40)

    def test_a_legacy_twin_check_fails_closed_without_running_git(self):
        import preclose_passes  # noqa: PLC0415
        receipt = self._receipt({"base_sha": "b" * 40, "head_sha": "c" * 40})
        with mock.patch.object(preclose_passes, "accepts_entry",
                               side_effect=AssertionError("force_head runs no git")):
            self.assertEqual(preclose_passes.force_head(receipt), "a" * 40)

    def test_post_verdict_fields_records_the_pass_sha(self):
        import preclose_passes  # noqa: PLC0415
        out = preclose_passes.post_verdict_fields(self._receipt({}), "b" * 40, "c" * 40, None,
                                                  "prov", 0, pass_sha="a" * 40)
        self.assertEqual(out["post_verdict_check"]["pass_sha"], "a" * 40)

    def test_the_grant_binds_the_post_verdict_head_and_refuses_a_later_one(self):
        import preclose_passes  # noqa: PLC0415
        receipt = self._receipt({"base_sha": "b" * 40, "head_sha": "c" * 40, "pass_sha": "a" * 40})
        with mock.patch("preclose_check.find_receipt", return_value=receipt):
            covered = G.covered_head("o/r", 1)
        self.assertEqual(covered, "c" * 40)
        grant = {"sha": covered, "mode": "plain"}
        self.assertIsNone(G._binding_refusal(grant, "F1", "c" * 40, "plain"))
        self.assertIn("head moved", G._binding_refusal(grant, "F1", "d" * 40, "plain"))


class PrecloseGateTests(Store):
    """AC3/AC4 inside preclose_check: the gate and the event."""

    def test_require_force_grant_refuses_with_no_grant(self):
        with self.assertRaises(SystemExit) as refused:
            P.require_force_grant(REPO, ISSUE, SHA)
        self.assertIn("#1169", str(refused.exception))

    def test_the_force_event_carries_the_comment_id_and_hash_never_the_reason(self):
        grant = self.recorded()
        events: list = []
        fake_emit = mock.MagicMock()
        fake_emit.emit = lambda batch: events.extend(batch) or {}
        fake_archive = mock.MagicMock()
        fake_archive.origin_for_repo.return_value = mock.MagicMock(account="vitalharmony", org="vitalharmony")
        with mock.patch.dict(sys.modules, {"emit": fake_emit, "archive": fake_archive}):
            P.emit_force(REPO, ISSUE, SHA, "force", 2, grant)
            P.emit_force(REPO, ISSUE, SHA, "reforge", 1, None)
        forced, reforged = events
        self.assertEqual(forced["event_type"], "preclose.force")
        self.assertEqual((forced["attrs"]["granted"], forced["attrs"]["reason_comment_id"]), (True, "77"))
        self.assertEqual(forced["attrs"]["reason_sha256"], G.reason_sha256("both findings fixed"))
        self.assertNotIn("both findings fixed", json.dumps(events))
        self.assertEqual((reforged["attrs"]["granted"], reforged["attrs"]["mode"]), (False, "reforge"))



class ModeBindingTests(Store):
    """harmonic-forge#1174 AC2: each override needs a grant of its own mode."""

    def usable(self, mode: str = "plain", sha: str | None = SHA, prefix: str | None = None) -> dict:
        G.write_pending(KEY, REPO, ISSUE, sha, "r", "s1", "FORCE line", NOW, mode=mode, sha_prefix=prefix)
        return G.record(KEY, now=NOW, runner=self.runner({}))

    def test_plain_grant_does_not_authorize_reforge(self):
        self.usable()
        with self.assertRaises(G.GrantRefused) as ctx:
            G.require(REPO, ISSUE, SHA, NOW, mode="reforge")
        self.assertIn("plain force, not a reforge one", str(ctx.exception))

    def test_reforge_grant_does_not_authorize_plain_force(self):
        # The grant also carries the head's full SHA, so only the mode check can
        # refuse: without it the plain branch's SHA match would pass (kill check 2).
        self.usable("reforge", SHA, SHA[:12])
        with self.assertRaises(G.GrantRefused) as ctx:
            G.require(REPO, ISSUE, SHA, NOW)
        self.assertIn("authorizes a reforge force, not a plain one", str(ctx.exception))

    def test_reforge_grant_matches_its_prefix_only(self):
        self.usable("reforge", None, SHA[:12])
        self.assertEqual(G.require(REPO, ISSUE, SHA, NOW, mode="reforge")["mode"], "reforge")

    def test_reforge_grant_for_another_head_is_refused(self):
        self.usable("reforge", None, SHA[:12])
        with self.assertRaises(G.GrantRefused) as ctx:
            G.require(REPO, ISSUE, MOVED, NOW, mode="reforge")
        self.assertIn("names aaaaaaaaaaaa", str(ctx.exception))

    def test_scope_names_what_each_mode_binds(self):
        """F1174 pass 1: the CLI sliced `sha`, None for a reforge grant."""
        self.assertEqual(G._scope({"mode": "reforge", "sha": None, "sha_prefix": SHA[:12]}),
                         f"(reforge) at {SHA[:12]}")
        self.assertEqual(G._scope({"mode": "cluster", "sha": None}), "(cluster)")
        self.assertEqual(G._scope({"sha": SHA}), f"(plain) at {SHA[:12]}")

    def test_cluster_grant_binds_the_full_sha(self):
        self.usable("cluster")
        self.assertEqual(G.require(REPO, ISSUE, SHA, NOW, mode="cluster")["mode"], "cluster")
        with self.assertRaises(G.GrantRefused):
            G.require(REPO, ISSUE, MOVED, NOW, mode="cluster")

    def test_a_grant_with_no_mode_reads_as_plain(self):
        self.usable()
        path = G.grant_path(KEY)
        data = json.loads(path.read_text()); data.pop("mode", None); data.pop("sha_prefix", None)
        path.write_text(json.dumps(data))
        self.assertEqual(G.require(REPO, ISSUE, SHA, NOW)["key"], KEY)
        with self.assertRaises(G.GrantRefused):
            G.require(REPO, ISSUE, SHA, NOW, mode="reforge")

    def test_consume_checks_the_mode_too(self):
        grant = self.usable("cluster")
        with self.assertRaises(G.GrantRefused):
            G.consume(KEY, grant["granted_at"], SHA, NOW, mode="plain")
        self.assertEqual(G.consume(KEY, grant["granted_at"], SHA, NOW, mode="cluster")["status"], "consumed")

    def test_route_grant_authorizes_no_preclose_override(self):
        """harmonic-forge#1244 AC3. The grant carries the full SHA too, so only
        the mode check can refuse (kill check: route read as plain in `_mode`)."""
        self.usable("route", SHA, SHA[:12])
        for mode in ("plain", "reforge", "cluster"):
            with self.subTest(mode=mode), self.assertRaises(G.GrantRefused) as ctx:
                G.require(REPO, ISSUE, SHA, NOW, mode=mode)
            self.assertIn(f"authorizes a route force, not a {mode} one", str(ctx.exception))

    def test_route_grant_binds_its_prefix_and_refuses_another_head(self):
        """harmonic-forge#1244 AC4 (kill check: prefix binding removed for route)."""
        grant = self.usable("route", None, SHA)
        self.assertEqual(G.require(REPO, ISSUE, SHA, NOW, mode="route")["mode"], "route")
        with self.assertRaises(G.GrantRefused) as ctx:
            G.require(REPO, ISSUE, MOVED, NOW, mode="route")
        self.assertIn("the route grant for F1166 names aaaaaaaaaaaa", str(ctx.exception))
        self.assertEqual(G.consume(KEY, grant["granted_at"], SHA, NOW, mode="route")["status"], "consumed")
        self.assertEqual(G._bound({"mode": "route", "sha": None, "sha_prefix": SHA[:12]}), SHA[:12])

    def test_route_grant_with_no_usable_prefix_binds_nothing(self):
        """Survivor 7: `"".startswith` is true, so only the length test stops this."""
        for prefix in (None, "", SHA[:11], SHA[:12], SHA[:39]):
            with self.subTest(prefix=prefix):
                self.usable("route", None, prefix)
                with self.assertRaises(G.GrantRefused):
                    G.require(REPO, ISSUE, SHA, NOW, mode="route")

    def test_route_grant_compares_the_whole_typed_prefix(self):
        """Survivor 7: a full typed SHA, against a head sharing only its first 12."""
        near = SHA[:12] + "b" * 28
        self.usable("route", None, SHA)
        self.assertEqual(G.require(REPO, ISSUE, SHA, NOW, mode="route")["mode"], "route")
        with self.assertRaises(G.GrantRefused):
            G.require(REPO, ISSUE, near, NOW, mode="route")

    def test_no_grant_refusal_names_the_requested_mode(self):
        with self.assertRaises(G.GrantRefused) as ctx:
            G.require(REPO, ISSUE, SHA, NOW, mode="route")
        self.assertIn(f"`FORCE {KEY} route ...: <reason>`", str(ctx.exception))
        with self.assertRaises(G.GrantRefused) as ctx:
            G.require(REPO, ISSUE, SHA, NOW)
        self.assertIn(f"`FORCE {KEY}: <reason>`", str(ctx.exception))

    def test_only_the_route_comment_drops_the_imc_claim(self):
        """Operator ruling on harmonic-forge#1244's handoff: no IMC refusal for route."""
        route = G.comment_body(self.usable("route", None, SHA[:12]))
        self.assertNotIn("IMC", route)
        self.assertIn("only the route recheck's refusal", route)
        self.assertIn("one merge past the route recheck", route)
        self.assertIn("never past an IMC receipt", G.comment_body(self.usable()))

class RebaseModeTests(Store):
    """harmonic-forge#1756 AC4: `FORCE <KEY> rebase <sha>` binds all 40 hex of
    the hand-resolved head and authorizes only `--rebase-verdict`."""

    usable = ModeBindingTests.usable

    def test_a_rebase_grant_binds_the_full_typed_sha(self):
        grant = self.usable("rebase", None, SHA)
        self.assertEqual(G.require(REPO, ISSUE, SHA, NOW, mode="rebase")["mode"], "rebase")
        with self.assertRaises(G.GrantRefused) as ctx:
            G.require(REPO, ISSUE, MOVED, NOW, mode="rebase")
        self.assertIn("the rebase grant for F1166 names aaaaaaaaaaaa", str(ctx.exception))
        self.assertEqual(G.consume(KEY, grant["granted_at"], SHA, NOW, mode="rebase")["status"],
                         "consumed")

    def test_a_rebase_grant_with_a_short_prefix_binds_nothing(self):
        for prefix in (None, SHA[:12], SHA[:39]):
            with self.subTest(prefix=prefix):
                self.usable("rebase", None, prefix)
                with self.assertRaises(G.GrantRefused):
                    G.require(REPO, ISSUE, SHA, NOW, mode="rebase")

    def test_tc9_a_plain_grant_never_authorizes_a_rebase_verdict(self):
        self.usable("plain", SHA)
        with self.assertRaises(G.GrantRefused) as ctx:
            G.require(REPO, ISSUE, SHA, NOW, mode="rebase")
        self.assertIn("authorizes a plain force, not a rebase one", str(ctx.exception))
        self.assertIn(f"`FORCE {KEY} rebase ...: <reason>`", str(ctx.exception))

    def test_a_rebase_grant_authorizes_no_other_override(self):
        self.usable("rebase", SHA, SHA)
        for mode in ("plain", "reforge", "cluster", "route"):
            with self.subTest(mode=mode), self.assertRaises(G.GrantRefused) as ctx:
                G.require(REPO, ISSUE, SHA, NOW, mode=mode)
            self.assertIn(f"authorizes a rebase force, not a {mode} one", str(ctx.exception))

    def test_the_comment_names_what_a_rebase_grant_releases(self):
        body = G.comment_body(self.usable("rebase", None, SHA))
        self.assertIn("one `preclose_check.py --rebase-verdict` at exactly this SHA", body)
        self.assertIn(f"sha={SHA} mode=rebase", body)


class RuleTableTests(unittest.TestCase):
    """harmonic-forge#1756: rules/lane-shorthand.md's FORCE section counts the
    modes force_grant authorizes and gives each a table row. `ci-outage`
    (harmonic-forge#1565) is counted but has never had a row there."""

    COUNTS = {"five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9}
    UNTABLED = {"ci-outage"}

    def test_the_force_table_names_every_grant_mode(self):
        import re  # noqa: PLC0415
        text = (HERE.parent.parent / "rules" / "lane-shorthand.md").read_text(encoding="utf-8")
        # harmonic-forge#1775: R-0418 moved to lane-tooling-reference.md; the
        # table stays here as grammar and ends where the Meaning paragraph starts.
        section = text.split("## `FORCE`", 1)[1].split("\nMeaning:", 1)[0]
        count = re.search(r"\b(\w+) modes:", section)
        self.assertIsNotNone(count, "the FORCE section no longer says how many modes")
        self.assertEqual(self.COUNTS.get(count.group(1).lower()), len(G._AUTHORIZES))
        rows = re.findall(r"^\| `FORCE [^`]*` \| `([a-z-]+)`", section, re.MULTILINE)
        self.assertEqual(len(rows), len(set(rows)), rows)
        self.assertEqual(set(rows) | self.UNTABLED, set(G._AUTHORIZES))
        self.assertTrue(self.UNTABLED.isdisjoint(rows), "ci-outage gained a row: drop UNTABLED")


class StaleFindingsRefusal(unittest.TestCase):
    """harmonic-forge#1951 reforge pass 2 #3: the stale-findings refusal shows
    local times, never a bare `+00:00` value."""

    def test_the_refusal_shows_both_times_local(self):
        import argparse  # noqa: PLC0415
        from zoneinfo import ZoneInfo  # noqa: PLC0415
        import instance  # noqa: PLC0415
        with tempfile.TemporaryDirectory() as tmp:
            findings = Path(tmp) / "f.json"
            findings.write_text("[]")
            written = datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc).timestamp()
            os.utime(findings, (written, written))
            args = argparse.Namespace(findings=str(findings), force=False, reforge=False)
            prior = {"status": "planned", "planned_at": "2026-12-15T17:00:00+00:00"}
            with mock.patch.object(instance, "timezone",
                                   return_value=(ZoneInfo(instance.DEFAULT_TIMEZONE), False)), \
                    self.assertRaises(SystemExit) as caught:
                P.require_fresh_findings(args, prior)
        message = str(caught.exception.code)
        self.assertNotIn("+00:00", message)
        self.assertIn("8:00 AM PST (16:00Z)", message)
        self.assertIn("9:00 AM PST (17:00Z)", message)


class GateGrant(unittest.TestCase):
    """harmonic-forge#1291: a gate grant releases one call whose tool, mode and
    argument fingerprint match the refusal it was typed against."""

    BINDING = {"gate_tool": "tools/gh/preclose_check.py", "gate_mode": "--complete --force",
               "arg_fp": "9" * 64}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(G, "FORCE_STATE_DIR", Path(tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        grant = G.write_pending(KEY, REPO, ISSUE, None, "stale receipt", "s1", "FORCE line",
                                mode="gate", gate={**self.BINDING, "gate_refusal_id": "a" * 12})
        usable = {**grant, "status": "usable", "comment_url": "u#issuecomment-1", "comment_id": "1"}
        G.imc_waiver.write_json_atomic(G.grant_path(KEY), usable)
        self.granted_at = grant["granted_at"]

    def test_gate_grant_bound_to_mode_and_fp(self):
        for field in ("gate_tool", "gate_mode", "arg_fp"):
            with self.subTest(field=field):
                with self.assertRaises(G.GrantRefused):
                    G.require(REPO, ISSUE, "", mode="gate", gate={**self.BINDING, field: "other"})
        self.assertEqual(G.require(REPO, ISSUE, "", mode="gate", gate=self.BINDING)["mode"], "gate")
        with self.assertRaises(G.GrantRefused):
            G.require(REPO, ISSUE, "", mode="plain")

    def test_gate_grant_single_use(self):
        G.consume(KEY, self.granted_at, "", mode="gate", gate=self.BINDING)
        with self.assertRaisesRegex(G.GrantRefused, "consumed|not usable"):
            G.consume(KEY, self.granted_at, "", mode="gate", gate=self.BINDING)

    def test_comment_names_what_a_gate_grant_releases(self):
        body = G.comment_body(G.read_grant(KEY))
        self.assertIn("one call past the precheck gate", body)
        self.assertIn("9" * 12, body)


if __name__ == "__main__":
    unittest.main()
