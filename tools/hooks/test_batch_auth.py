#!/usr/bin/env python3
"""Tests for batch_auth.py (harmonic-forge#336, reforged design;
multi-target state shape from harmonic-forge#356 gap 2).

`decide()` is the sole gate for `gh issue close`/`gh pr merge`, so these
tests cover all three outcomes -- allow, ask, and silent (not a covered
command) -- plus the fail-toward-ask contract on anything unparseable or
unclassifiable, plus the two independently-consumable targets per key.
"""

from __future__ import annotations

import fcntl
import os
import re
import shlex
import subprocess
import shutil
import sys
import json
import tempfile
import threading
import time
import io
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HOOK_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(HOOK_DIR))
import batch_auth as ba  # noqa: E402

sys.path.insert(0, str(HOOK_DIR.parent / "onboard"))
from test_manifest_overlay import overlay_only_fixture, probe_from  # noqa: E402
sys.path.insert(0, str(HOOK_DIR.parents[1] / "skills" / "release"))
import release_profile  # noqa: E402


def consume_ok(command, state_path):
    """Consume as `batch_consume.py` does after a command actually ran.

    `landed` is injected: hrse tests must not reach the network, and the
    point under test is the bookkeeping, not the GitHub query.
    """
    return ba.consume(command, state_path=state_path, landed=lambda *a, **k: True)


def consumed_one(command, state_path):
    """`consume_ok` for the single-action case: assert exactly one key, return it."""
    keys = consume_ok(command, state_path)
    assert len(keys) <= 1, f"expected at most one key, got {keys}"
    return keys[0] if keys else None


# F611: link_pr() now refuses when stdin is not a real TTY, same as
# authorize()/top_up() (harmonic-forge#589). A test runner's own stdin is
# not a TTY either, so every pre-existing direct `ba.link_pr(...)` call in
# this file -- simulating the operator's own already-authorized action, not
# an agent bypassing the gate -- needs isatty to read True by default.
# `TtyGateCliTests` exercises the gate itself and applies its own per-call
# `mock.patch("os.isatty", ...)`, which takes precedence over this module
# default for the duration of that `with` block.
_isatty_patcher = mock.patch("os.isatty", return_value=True)


#: harmonic-forge#1178: a merge re-reads CI live. Every test module-wide gets
#: a green fake so the allow tests stay network-free; BatchMergeCiTests drives
#: the real function with a faked `run`, and DecideCiGuardTests sets CI_FAKE.
_REAL_MERGE_CI_STATE = ba.merge_ci_state
#: The SHA the green fake judged; an allow test pins its merge to it (F1178 survivor 2).
JUDGED = "f" * 40
CI_FAKE = {"state": ("green", "faked", JUDGED)}


def setUpModule():
    _isatty_patcher.start()
    ba.merge_ci_state = lambda repo, number, run=None: CI_FAKE["state"]


def tearDownModule():
    _isatty_patcher.stop()
    ba.merge_ci_state = _REAL_MERGE_CI_STATE



def _fresh_hook_deadline(case) -> None:
    """batch_auth's subprocess deadline is `_HOOK_T0 + CI_READ_BUDGET_S`, with
    `_HOOK_T0` taken at import: right for a hook, one process per call, but in a
    long test run the budget is spent before these tests start, so every gh call
    is skipped (F1178: the gate's full suite). Restart the clock per test."""
    patcher = mock.patch.object(ba, "_HOOK_T0", time.monotonic())
    patcher.start()
    case.addCleanup(patcher.stop)

class StateFixture(unittest.TestCase):
    def setUp(self):
        _fresh_hook_deadline(self)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmpdir.name) / "batch-authorized.json"
        # AC5 derivation shells out to `gh` on the no-link path, which most of
        # this suite now reaches. Stub it to "unreadable" by default: a unit
        # suite that makes network calls is slow, flaky, and — worse — would
        # pass or fail on the state of live PRs. Tests that exercise derivation
        # set `self.carriers` explicitly.
        self.carriers = None
        self._real_carriers = ba._pr_carriers
        ba._pr_carriers = lambda repo, number: self.carriers

    def tearDown(self):
        ba._pr_carriers = self._real_carriers
        self.tmpdir.cleanup()


class AuthorizeTests(StateFixture):
    def test_default_authorizes_merge_only(self):
        """harmonic-forge#612: BATCH no longer grants `gh issue close` at
        all, default or otherwise -- a batched issue closes by an explicit
        close command after its merge (harmonic-forge#911), never a second
        direct target here."""
        ba.authorize(["H395"], state_path=self.state_path)
        state = ba._load(self.state_path)
        actions = {t["action"] for t in state["H395"]["targets"]}
        self.assertEqual(actions, {"gh pr merge"})

    def test_writes_one_entry_per_key(self):
        ba.authorize(["h395", "f334"], state_path=self.state_path)
        state = ba._load(self.state_path)
        self.assertIn("H395", state)
        self.assertIn("F334", state)
        self.assertTrue(all(not t["consumed"] for t in state["H395"]["targets"]))

    def test_gh_issue_close_action_is_refused_outright(self):
        """harmonic-forge#612 AC1: no code path in this module authorizes
        `gh issue close` -- not merely absent from the default, refused even
        when explicitly requested. The H767 case (an issue closed without
        ever having a PR) this action list used to serve no longer applies:
        closing is an explicit close command after the merge
        (harmonic-forge#911); there is no close-only shape."""
        with self.assertRaises(ValueError):
            ba.authorize(["H767"], ["gh issue close"], state_path=self.state_path)

    def test_empty_actions_list_rejected(self):
        with self.assertRaises(ValueError):
            ba.authorize(["H395"], [], state_path=self.state_path)

    def test_rejects_a_malformed_key(self):
        with self.assertRaises(ValueError):
            ba.authorize(["not-a-key"], state_path=self.state_path)

    def test_repeat_authorize_replaces_not_merges(self):
        """A fresh BATCH grant is a new grant -- prior consumption on that
        key must not survive a re-authorize."""
        ba.authorize(["H395"], state_path=self.state_path)
        state = ba._load(self.state_path)
        state["H395"]["targets"][0]["consumed"] = True
        ba._save(state, self.state_path)
        ba.authorize(["H395"], state_path=self.state_path)
        state = ba._load(self.state_path)
        self.assertTrue(all(not t["consumed"] for t in state["H395"]["targets"]))

    def test_link_pr_requires_prior_authorization(self):
        with self.assertRaises(ValueError):
            ba.link_pr("H999", "vitalharmony/hrse", 1202, state_path=self.state_path)

    def test_link_pr_requires_a_merge_target(self):
        """harmonic-forge#612: authorize() can no longer construct a
        targetless key through public API (the only authorizable action is
        `gh pr merge`, so every authorized key has one) -- hand-craft the
        state directly to confirm `link_pr`'s own defensive check still
        holds against a malformed/legacy entry with no merge target."""
        state = {"H767": {"authorized_at": ba._now().isoformat(),
                           "expires_at": (ba._now() + ba.timedelta(hours=1)).isoformat(),
                           "targets": []}}
        ba._save(state, self.state_path)
        with self.assertRaises(ValueError):
            ba.link_pr("H767", "vitalharmony/hrse", 1202, state_path=self.state_path)

    def test_link_pr_records_repo_and_number_on_the_merge_target(self):
        ba.authorize(["H395"], state_path=self.state_path)
        ba.link_pr("h395", "vitalharmony/hrse", 1202, state_path=self.state_path)
        state = ba._load(self.state_path)
        merge_target = next(t for t in state["H395"]["targets"] if t["action"] == "gh pr merge")
        self.assertEqual(merge_target["repo"], "vitalharmony/hrse")
        self.assertEqual(merge_target["pr_number"], 1202)


class SessionScopeTests(StateFixture):
    """harmonic-forge#1063: the grant records its authorizing session(s)."""

    def _entry(self, key):
        return json.loads(self.state_path.read_text())[key]

    def test_authorize_records_the_session(self):
        ba.authorize(["F1063"], state_path=self.state_path, session_id="session-A")
        self.assertEqual(self._entry("F1063")["session_ids"], ["session-A"])

    def test_entry_minted_without_session_has_no_session_ids(self):
        for session in (None, ""):
            with self.subTest(session=session):
                ba.authorize(["F1063"], state_path=self.state_path, session_id=session)
                self.assertNotIn("session_ids", self._entry("F1063"))

    def test_top_up_fresh_key_records_the_session(self):
        fresh = ba.top_up(["F1063"], state_path=self.state_path, session_id="session-A")
        self.assertEqual(fresh, ["F1063"])
        self.assertEqual(self._entry("F1063")["session_ids"], ["session-A"])

    def test_remention_from_second_session_adds_it(self):
        ba.top_up(["F1063"], state_path=self.state_path, session_id="session-A")
        ba.top_up(["F1063"], state_path=self.state_path, session_id="session-B")
        ba.top_up(["F1063"], state_path=self.state_path, session_id="session-A")
        self.assertEqual(self._entry("F1063")["session_ids"], ["session-A", "session-B"])

    def test_remention_preserves_consumption_and_links(self):
        ba.top_up(["F1063"], state_path=self.state_path, session_id="session-A")
        ba.link_pr("F1063", "vitalharmony/harmonic-forge", 1064, state_path=self.state_path)
        ba.top_up(["F1063"], state_path=self.state_path, session_id="session-B")
        linked = [t for t in self._entry("F1063")["targets"] if t.get("pr_number") == 1064]
        self.assertEqual(len(linked), 1)

    def test_legacy_entry_remention_stays_global(self):
        ba.authorize(["F1063"], state_path=self.state_path)
        ba.top_up(["F1063"], state_path=self.state_path, session_id="session-B")
        self.assertNotIn("session_ids", self._entry("F1063"))

    def test_concurrent_fresh_mints_keep_both_sessions(self):
        """Preclose pass 1 (harmonic-forge#1063): two sessions mint the same
        new key. The fresh entry is written under the lock that found it
        fresh, so the second mint sees a live entry and appends; it never
        replaces the first session's grant."""
        real_authorize = ba.authorize
        b_ran = []

        def interleave(*args, **kwargs):  # B mints between A's decide and write
            ba.authorize = real_authorize
            ba.top_up(["F1063"], state_path=self.state_path, session_id="session-B")
            b_ran.append(True)
            return real_authorize(*args, **kwargs)

        ba.authorize = interleave
        try:
            ba.top_up(["F1063"], state_path=self.state_path, session_id="session-A")
        finally:
            ba.authorize = real_authorize
        if not b_ran:  # no decide/write gap to interleave into: B simply follows
            ba.top_up(["F1063"], state_path=self.state_path, session_id="session-B")
        self.assertEqual(sorted(self._entry("F1063")["session_ids"]), ["session-A", "session-B"])

    def test_fresh_mint_does_not_call_authorize(self):
        """The structural half of the race fix: `top_up` never hands a fresh
        key to a second, separately locked `authorize()` call."""
        calls = []
        real = ba.authorize
        ba.authorize = lambda *a, **k: calls.append(a) or real(*a, **k)
        try:
            ba.top_up(["F1063"], state_path=self.state_path, session_id="session-A")
        finally:
            ba.authorize = real
        self.assertEqual(calls, [])
        self.assertEqual(self._entry("F1063")["session_ids"], ["session-A"])

    def test_top_up_still_validates_keys_and_actions(self):
        with self.assertRaises(ValueError):
            ba.top_up(["not-a-key"], state_path=self.state_path)
        with self.assertRaises(ValueError):
            ba.top_up(["F1063"], ["gh issue close"], state_path=self.state_path)
        with self.assertRaises(TypeError):
            ba.top_up(["F1063"], "gh pr merge", state_path=self.state_path)

    def test_new_session_readopts_a_live_grant_by_remention(self):
        """Sticky-wicket PATCH (#1063 pass 2): after /clear the lane has a new
        session id; re-typing BATCH adds it, and the old id stays listed."""
        ba.top_up(["F1063"], state_path=self.state_path, session_id="session-old")
        ba.link_pr("F1063", "vitalharmony/harmonic-forge", 1064, state_path=self.state_path)
        ba.top_up(["F1063"], state_path=self.state_path, session_id="session-new")
        entry = self._entry("F1063")
        self.assertEqual(entry["session_ids"], ["session-old", "session-new"])
        import block_batch_stop as bbs
        now = ba._now()
        self.assertEqual(bbs.live_pending({"F1063": entry}, now, "session-new"), ["F1063"])

    def test_remention_without_session_adds_nothing(self):
        ba.top_up(["F1063"], state_path=self.state_path, session_id="session-A")
        ba.top_up(["F1063"], state_path=self.state_path, session_id=None)
        self.assertEqual(self._entry("F1063")["session_ids"], ["session-A"])


class RearmUsedUpTests(StateFixture):
    """harmonic-forge#1145, #2242: a key's merge targets can all be revoked or
    spent before its grant expires, and a re-typed BATCH line used to only extend
    that dead entry. Only the operator-prompt path (`rearm_used_up=True`) replaces it."""

    def _merges(self, key="F1"):
        return [t for t in ba._load(self.state_path)[key]["targets"]
                if "merge" in t["action"]]

    def _spend(self, key="F1", by="real-merge-hash", count=None):
        state = ba._load(self.state_path)
        merges = [t for t in state[key]["targets"] if "merge" in t["action"]]
        for target in merges[:count]:
            target.update(consumed=True, consumed_by=by)
        ba._save(state, self.state_path)

    def _grant(self):
        # Two merge slots, as the hook mints, so a mixed entry is possible.
        ba.authorize(["F1"], actions=["gh pr merge", "gh pr merge"],
                     state_path=self.state_path)

    def test_k1_rearm_replaces_an_all_revoked_entry(self):
        self._grant()
        ba.revoke(["F1"], state_path=self.state_path)
        rearmed: list[str] = []
        ba.top_up(["F1"], state_path=self.state_path,
                  rearm_used_up=True, rearmed=rearmed)
        self.assertEqual(rearmed, ["F1"])
        self.assertTrue(self._merges())
        self.assertTrue(all(not t["consumed"] for t in self._merges()))

    def _rearm(self, session_id=None, now=None):
        rearmed: list[str] = []
        with mock.patch.object(ba, "_now", return_value=now or datetime.now(timezone.utc)):
            fresh = ba.top_up(["F1"], state_path=self.state_path, session_id=session_id,
                              rearm_used_up=True, rearmed=rearmed)
        return fresh, rearmed, ba._load(self.state_path)["F1"]

    def test_k1a_rearmed_targets_are_fresh_and_nothing_is_newly_authorized(self):
        self._grant()
        ba.revoke(["F1"], state_path=self.state_path)
        fresh, rearmed, entry = self._rearm()
        self.assertEqual((fresh, rearmed), ([], ["F1"]))
        for target in entry["targets"]:
            self.assertFalse(target["consumed"])
            self.assertIsNone(target.get("consumed_by"))

    def test_k1b_session_ids_carry_over_and_dedupe(self):
        ba.authorize(["F1"], actions=["gh pr merge", "gh pr merge"],
                     state_path=self.state_path, session_id="session-A")
        ba.revoke(["F1"], state_path=self.state_path)
        _, _, entry = self._rearm(session_id="session-B")
        self.assertEqual(entry["session_ids"], ["session-A", "session-B"])
        ba.revoke(["F1"], state_path=self.state_path)
        _, _, entry = self._rearm(session_id="session-A")
        self.assertEqual(entry["session_ids"], ["session-A", "session-B"])

    def test_k1c_rearm_sets_a_fresh_expiry_and_grant_time(self):
        self._grant()
        old = ba._load(self.state_path)["F1"]["expires_at"]
        ba.revoke(["F1"], state_path=self.state_path)
        later = datetime.now(timezone.utc) + timedelta(hours=1)
        _, _, entry = self._rearm(now=later)
        self.assertEqual(entry["expires_at"],
                         (later + timedelta(hours=ba.DEFAULT_TTL_HOURS)).isoformat())
        self.assertEqual(entry["authorized_at"], later.isoformat())
        self.assertGreater(entry["expires_at"], old)

    def test_k1d_a_legacy_entry_without_sessions_takes_the_new_session(self):
        self._grant()
        ba.revoke(["F1"], state_path=self.state_path)
        _, _, entry = self._rearm(session_id="session-B")
        self.assertEqual(entry["session_ids"], ["session-B"])

    def test_k2_plain_top_up_cli_never_rearms(self):
        self._grant()
        ba.revoke(["F1"], state_path=self.state_path)
        with mock.patch.object(ba, "STATE_PATH", self.state_path), \
                mock.patch.object(sys, "argv", ["batch_auth.py", "top-up", "F1"]), \
                mock.patch("sys.stdout", io.StringIO()):
            ba._cli()
        self.assertTrue(all(t["consumed"] for t in self._merges()))
        self.assertTrue(all(str(t["consumed_by"]).startswith("revoked-")
                            for t in self._merges()))

    def test_k3_one_unconsumed_target_is_extended_not_rearmed(self):
        # One slot revoked, one still unconsumed (AC2: any unconsumed slot
        # means extend, never re-arm).
        self._grant()
        self._spend(count=1, by="revoked-2026-10-22T00:00:00+00:00")
        rearmed: list[str] = []
        ba.top_up(["F1"], state_path=self.state_path,
                  rearm_used_up=True, rearmed=rearmed)
        self.assertEqual(rearmed, [])
        self.assertEqual([t["consumed"] for t in self._merges()], [True, False])

    def _assert_two_fresh_slots(self):
        fresh, rearmed, _entry = self._rearm()
        self.assertEqual((fresh, rearmed), ([], ["F1"]))
        self.assertTrue(self._merges())
        self.assertEqual([(t["consumed"], t["consumed_by"]) for t in self._merges()],
                         [(False, None)] * len(self._merges()))

    def test_k4_all_merged_is_rearmed(self):
        self._grant()
        self._spend()
        self._assert_two_fresh_slots()

    def test_k4b_mixed_merged_and_revoked_is_rearmed(self):
        self._grant()
        self._spend(count=1)
        ba.revoke(["F1"], state_path=self.state_path)
        self._assert_two_fresh_slots()

    def test_k4c_one_merged_and_one_left_is_extended_not_rearmed(self):
        self._grant()
        self._spend(count=1)
        _fresh, rearmed, _entry = self._rearm()
        self.assertEqual(rearmed, [])
        self.assertEqual([t["consumed"] for t in self._merges()], [True, False])

    def test_k4d_an_entry_with_no_merge_target_is_not_rearmed(self):
        self._grant()
        state = ba._load(self.state_path)
        state["F1"]["targets"] = []
        ba._save(state, self.state_path)
        self.assertEqual(self._rearm()[1], [])


class TopUpCliTests(StateFixture):
    """harmonic-forge#549 AC6 — `top_up` is reachable, and it is the safe default.

    Third instance of this epic's own class, in the same module: the safe
    function was written and tested by its callers, and `batch_auth.py --help`
    listed only `{authorize, link-pr}`. So "add an issue to a running batch" —
    the ordinary operator need — had a correct implementation and no way to
    invoke it, and the workaround was `authorize <new keys only>` plus the
    operator remembering never to re-list a live key. A destructive default
    with a memorised guard rail is the shape this epic exists to remove.
    """

    def _targets(self, key="F1"):
        return ba._load(self.state_path)[key]["targets"]

    def test_top_up_on_a_live_key_preserves_consumption_and_links(self):
        """The AC's named assertion, and exactly what `authorize` destroys."""
        ba.authorize(["F1"], state_path=self.state_path)
        ba.link_pr("F1", "o/a", 7, state_path=self.state_path)
        state = ba._load(self.state_path)
        target = next(t for t in state["F1"]["targets"] if "merge" in t["action"])
        target.update(consumed=True, consumed_by="some-hash")
        ba._save(state, self.state_path)

        ba.top_up(["F1"], state_path=self.state_path)

        after = next(t for t in self._targets() if "merge" in t["action"])
        self.assertTrue(after["consumed"], "top_up must not un-consume")
        self.assertEqual(after["consumed_by"], "some-hash")
        self.assertEqual(after["repo"], "o/a")
        self.assertEqual(after["pr_number"], 7)

    def test_authorize_by_contrast_destroys_both(self):
        """States the difference the AC exists to protect, so it cannot rot."""
        ba.authorize(["F1"], state_path=self.state_path)
        ba.link_pr("F1", "o/a", 7, state_path=self.state_path)
        state = ba._load(self.state_path)
        target = next(t for t in state["F1"]["targets"] if "merge" in t["action"])
        target.update(consumed=True, consumed_by="h", repo="o/a", pr_number=7)
        ba._save(state, self.state_path)

        ba.authorize(["F1"], state_path=self.state_path)

        after = next(t for t in self._targets() if "merge" in t["action"])
        self.assertFalse(after["consumed"])
        self.assertIsNone(after["pr_number"])

    def test_top_up_returns_only_the_newly_authorized_keys(self):
        ba.authorize(["F1"], state_path=self.state_path)
        fresh = ba.top_up(["F1", "F2"], state_path=self.state_path)
        self.assertEqual([k.upper() for k in fresh], ["F2"])

    def test_top_up_extends_a_live_expiry(self):
        ba.authorize(["F1"], ttl_hours=1.0, state_path=self.state_path)
        before = ba._load(self.state_path)["F1"]["expires_at"]
        ba.top_up(["F1"], ttl_hours=12.0, state_path=self.state_path)
        after = ba._load(self.state_path)["F1"]["expires_at"]
        self.assertGreater(after, before)

    def test_top_up_authorizes_an_expired_key_fresh(self):
        ba.authorize(["F1"], state_path=self.state_path)
        state = ba._load(self.state_path)
        state["F1"]["expires_at"] = (
            datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        ba._save(state, self.state_path)
        fresh = ba.top_up(["F1"], state_path=self.state_path)
        self.assertEqual([k.upper() for k in fresh], ["F1"])

    def test_cli_exposes_top_up(self):
        """The defect itself: the subcommand was absent from --help."""
        import contextlib
        import io

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            with self.assertRaises(SystemExit):
                with mock.patch("sys.argv", ["batch_auth.py", "--help"]):
                    ba._cli()
        self.assertIn("top-up", buffer.getvalue())


class ClassifyTests(unittest.TestCase):
    """classify_issue_close / classify_pr_merge recognize the command class
    independent of any authorization state -- these are what makes decide()
    ask (rather than stay silent) on an uncovered/unauthorized command."""

    def test_issue_close_rest_form(self):
        tokens = "gh api repos/vitalharmony/hrse/issues/395 -X PATCH -f state=closed".split()
        self.assertEqual(ba.classify_issue_close(tokens), ("vitalharmony/hrse", "395"))

    def test_issue_close_cli_form_with_repo(self):
        tokens = "gh issue close 395 --repo vitalharmony/hrse".split()
        self.assertEqual(ba.classify_issue_close(tokens), ("vitalharmony/hrse", "395"))

    def test_issue_close_with_a_reason_keeps_its_repo(self):
        """harmonic-forge#1381 (folded close-guard fix): the denial's own
        canonical `--repo` advice must be followable with `--reason`."""
        for tail in ("--reason completed", "--reason 'not planned'", "--reason duplicate --duplicate-of 12"):
            tokens = ["gh", "issue", "close", "395", "--repo", "vitalharmony/hrse", *shlex.split(tail)]
            self.assertEqual(ba.classify_issue_close(tokens), ("vitalharmony/hrse", "395"), tail)

    def test_a_numeric_flag_value_before_the_number_is_not_the_number(self):
        """harmonic-forge#1381 pass 1 (silent-bypass): `--duplicate-of 1290 1291`
        closes 1291, never 1290."""
        for head in ("--duplicate-of 1290", "-c 12", "--comment 7", "-r completed"):
            tokens = ["gh", "issue", "close", *shlex.split(head), "1291"]
            self.assertEqual(ba.classify_issue_close(tokens)[1], "1291", head)

    def test_issue_close_with_an_unknown_or_repeated_flag_stays_unbound(self):
        for tail in ("--reason bogus", "--reason completed --reason completed", "--comment hi",
                     "--reason", "--duplicate-of abc", "--duplicate-of ²"):
            tokens = ["gh", "issue", "close", "395", "--repo", "vitalharmony/hrse", *shlex.split(tail)]
            # harmonic-forge#1497: gh_argv_adapters_corpus.json@920a90e `batch` row
            # 'gh issue close 395 --repo vitalharmony/hrse --reason', classified
            # intended by F1496's differential: unparseable, so no close this
            # reader can name (`decide()` asks on it as undecided).
            want = None if tail == "--reason" else (None, "395")
            self.assertEqual(ba.classify_issue_close(tokens), want, tail)

    def test_issue_close_cli_form_without_repo_still_classified(self):
        """Recognized as issue-close even though repo is unresolvable --
        decide() must ask, not silently ignore it."""
        tokens = "gh issue close 395".split()
        self.assertEqual(ba.classify_issue_close(tokens), (None, "395"))

    def test_pr_merge_rest_form(self):
        tokens = "gh api -X PUT repos/vitalharmony/hrse/pulls/1202/merge".split()
        self.assertEqual(ba.classify_pr_merge(tokens), ("vitalharmony/hrse", 1202))

    def test_pr_merge_cli_form_without_delete_branch(self):
        """Every `gh pr merge`, not just --delete-branch, is now covered."""
        tokens = "gh pr merge 993 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse --squash".split()
        self.assertEqual(ba.classify_pr_merge(tokens), ("vitalharmony/hrse", 993))

    def test_pr_merge_with_match_head_commit_keeps_its_target(self):
        """harmonic-forge#1077: the gated merge carries `--match-head-commit`;
        an all-digit SHA value is never read as the PR number."""
        self.assertEqual(ba.classify_pr_merge(
            "gh pr merge 993 --repo vitalharmony/hrse --squash --match-head-commit abc123".split()),
            ("vitalharmony/hrse", 993))
        # harmonic-forge#1339 reforge: off the canonical shape the number is
        # still read, but no repo binds.
        for cmd in ("gh pr merge --match-head-commit 1234567 993 --repo vitalharmony/hrse",
                    "gh pr merge --match-head-commit=1234567 993 --repo vitalharmony/hrse"):
            with self.subTest(cmd=cmd):
                self.assertEqual(ba.classify_pr_merge(cmd.split()), (None, 993))

    def test_unrelated_commands_are_not_classified(self):
        for cmd in ("git status", "gh issue list --repo vitalharmony/hrse", "git clean -fd"):
            with self.subTest(cmd=cmd):
                tokens = cmd.split()
                self.assertIsNone(ba.classify_issue_close(tokens))
                self.assertIsNone(ba.classify_pr_merge(tokens))

    def test_issue_close_via_gh_as_wrapper_is_classified(self):
        """harmonic-forge#578: the house-mandated `gh-as <account>` wrapper
        must not hide `gh issue close` from classification -- this is what
        let F570/F571 merge/close with no live BATCH grant."""
        tokens = "gh-as vitalharmony gh issue close 395 --repo vitalharmony/hrse".split()
        self.assertEqual(ba.classify_issue_close(tokens), ("vitalharmony/hrse", "395"))

    def test_pr_merge_via_gh_as_wrapper_is_classified(self):
        tokens = "gh-as vitalharmony gh pr merge 993 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse --squash".split()
        self.assertEqual(ba.classify_pr_merge(tokens), ("vitalharmony/hrse", 993))

    def test_issue_close_via_gha_wrapper_is_classified(self):
        """harmonic-forge#578 preclose finding: `gha` (the sibling
        account-scoping wrapper `reference_two_account_routing` also
        mandates, `~/.local/bin/gha`) never places a literal `gh` token
        after the account -- `gha vh issue close ...` passes `issue close
        ...` straight through. Must classify identically to `gh-as`."""
        tokens = "gha vh issue close 395 --repo vitalharmony/hrse".split()
        self.assertEqual(ba.classify_issue_close(tokens), ("vitalharmony/hrse", "395"))

    def test_pr_merge_via_gha_wrapper_is_classified(self):
        tokens = "gha vitalharmony pr merge 993 --repo vitalharmony/hrse --squash".split()
        self.assertEqual(ba.classify_pr_merge(tokens), ("vitalharmony/hrse", 993))

    def test_issue_close_via_timeout_nice_prefixes_is_classified(self):
        """harmonic-forge#787: before strip_invocation_prefix recognized
        timeout/nice/stdbuf, a classifier saw the prefix as tokens[0] and
        never resolved to `gh` -- an unconditional, unprompted allow with
        zero BATCH grant, the same incident shape #578 closed for gh-as/gha."""
        tokens = "timeout 30 gh issue close 395 --repo vitalharmony/hrse".split()
        self.assertEqual(ba.classify_issue_close(tokens), ("vitalharmony/hrse", "395"))

    def test_pr_merge_via_nice_prefix_is_classified(self):
        tokens = "nice gh pr merge 993 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse --squash".split()
        self.assertEqual(ba.classify_pr_merge(tokens), ("vitalharmony/hrse", 993))


class DecideAllowTests(StateFixture):
    def test_pr_merge_allowed_under_live_authorization_and_link(self):
        ba.authorize(["H395"], state_path=self.state_path)
        ba.link_pr("H395", "vitalharmony/hrse", 1202, state_path=self.state_path)
        result = ba.decide(
            "gh pr merge 1202 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse --squash", state_path=self.state_path
        )
        self.assertEqual(result[0], "allow")
        self.assertIn("H395", result[1])

    def test_merge_allows_but_close_never_does_from_the_same_authorize_call(self):
        """harmonic-forge#612: one authorize() call now only ever grants
        merge. Closing that same issue is unaffected by the merge grant --
        it always asks, whether or not the merge is live, consumed, or
        never touched at all."""
        ba.authorize(["H395"], state_path=self.state_path)
        ba.link_pr("H395", "vitalharmony/hrse", 1202, state_path=self.state_path)
        merge_result = ba.decide(
            "gh pr merge 1202 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse --squash", state_path=self.state_path
        )
        close_result = ba.decide(
            "gh api repos/vitalharmony/hrse/issues/395 -X PATCH -f state=closed",
            state_path=self.state_path,
        )
        self.assertEqual(merge_result[0], "allow")
        self.assertEqual(close_result[0], "ask")


SHA = "e" * 40


def _fake_run(*, pulls=(0, SHA), protection=(1, "gh: Branch not protected (HTTP 404)"),
              runs=(0, '{"id": 7, "name": "CI", "status": "completed", "conclusion": "success"}'),
              jobs=(0, '{"name": "verify", "status": "completed", "conclusion": "success"}')):
    """gate_ci's `run` contract, keyed on the endpoint each call names."""
    def run(cmd):
        url = next(part for part in cmd if part.startswith("repos/"))
        if "/pulls/" in url:
            return pulls
        if "/protection" in url:
            return protection
        if "/jobs" in url:
            return jobs
        return runs
    return run


class BatchMergeCiTests(unittest.TestCase):
    """harmonic-forge#1178: the merge-time CI judge, with `gh` faked."""

    def state(self, **kw):
        return _REAL_MERGE_CI_STATE("vitalharmony/harmonic-forge", 12, run=_fake_run(**kw))[0]

    def test_a_concluded_green_head_is_green(self):
        self.assertEqual(self.state(), "green")

    def test_a_merge_waits_for_merge_record(self):
        """harmonic-forge#1870: a merge is the one place `merge-record` is due."""
        for state, expected in (("success", "green"), ("pending", "pending"), ("failure", "red")):
            status = {"context": "merge-record", "state": state, "creator": "github-actions[bot]",
                      "updated_at": "2026-12-27T00:00:00Z"}
            answer = _fake_run(protection=(0, '["verify", "merge-record"]'))

            def run(cmd, status=status, answer=answer):
                return (0, json.dumps(status)) if any("/statuses" in part for part in cmd) else answer(cmd)

            with self.subTest(state=state):
                self.assertEqual(_REAL_MERGE_CI_STATE("vitalharmony/harmonic-forge", 12, run=run)[0], expected)

    def test_a_pending_head_is_not_green(self):
        self.assertEqual(self.state(jobs=(0, '{"name": "verify", "status": "in_progress", '
                                             '"conclusion": null}')), "pending")

    def test_a_failed_head_is_red(self):
        self.assertEqual(self.state(jobs=(0, '{"name": "verify", "status": "completed", '
                                             '"conclusion": "failure"}')), "red")

    def test_a_head_with_no_checks_is_not_green(self):
        self.assertNotEqual(self.state(runs=(0, "")), "green")

    def test_an_unreadable_head_or_protection_is_unknown(self):
        self.assertEqual(self.state(pulls=(1, "HTTP 502")), "unknown")
        self.assertEqual(self.state(protection=(1, "HTTP 500")), "unknown")

    def test_the_budget_counts_from_hook_start(self):
        """F1178 survivor 1: time spent before the CI read counts against it."""
        with mock.patch.object(ba, "_HOOK_T0", time.monotonic() - ba.CI_READ_BUDGET_S - 1):
            state, detail, judged = _REAL_MERGE_CI_STATE("vitalharmony/harmonic-forge", 12)
        self.assertEqual((state, judged), ("unknown", None))
        self.assertIn("budget", detail)

    def test_the_budget_sits_under_every_host_batch_gate_timeout(self):
        """F1178 survivor 1: a hook that times out does not block, so the CI
        budget must end before the smallest host timeout, with room to spare."""
        hooks = json.loads((Path(ba.__file__).resolve().parents[2] / ".codex" / "hooks.json").read_text())
        timeouts = [h.get("timeout") for group in hooks.get("hooks", {}).values() for entry in group
                    for h in entry.get("hooks", []) if "batch_gate" in h.get("command", "")]
        self.assertTrue(timeouts, "no batch_gate hook found in .codex/hooks.json")
        self.assertLess(ba.CI_READ_BUDGET_S + 2, min(timeouts))

    def test_the_carrier_and_cwd_reads_draw_on_the_hook_budget(self):
        """F1178 pass 2, survivor 2: no PreToolUse read outlives the one budget."""
        spent = time.monotonic() - ba.CI_READ_BUDGET_S - 1
        with mock.patch.object(ba, "_HOOK_T0", spent), \
             mock.patch.object(ba.subprocess, "run", side_effect=AssertionError("ran past the budget")):
            self.assertIsNone(ba._pr_carriers("vitalharmony/hrse", 1202,
                                              cache_path=Path(tempfile.mkdtemp()) / "c.json"))
            self.assertIsNone(ba.cwd_repo("/tmp", runner=mock.Mock(side_effect=AssertionError("ran"))))

    def test_the_carrier_read_timeout_is_what_is_left_of_the_budget(self):
        seen = {}
        def fake_run(argv, **kw):
            seen["timeout"] = kw.get("timeout")
            return subprocess.CompletedProcess(argv, 1, "", "")
        with mock.patch.object(ba, "_HOOK_T0", time.monotonic()), \
             mock.patch.object(ba.subprocess, "run", side_effect=fake_run):
            ba._pr_carriers("vitalharmony/hrse", 1202, cache_path=Path(tempfile.mkdtemp()) / "c.json")
        self.assertLessEqual(seen["timeout"], ba.CI_READ_BUDGET_S)

    def test_an_exhausted_budget_reads_unknown(self):
        expired = ba._ci_runner("vitalharmony/harmonic-forge", deadline=0.0)
        # `true` would succeed; only the spent budget makes it fail.
        self.assertEqual(expired(["true"]), (1, "the merge-time CI read ran out of its budget"))


class DecideCiGuardTests(StateFixture):
    """harmonic-forge#1178: a live, linked BATCH grant still asks unless CI is green."""

    def tearDown(self):
        CI_FAKE["state"] = ("green", "faked", JUDGED)
        super().tearDown()

    def test_a_non_green_ci_asks_and_names_it(self):
        ba.authorize(["H395"], state_path=self.state_path)
        ba.link_pr("H395", "vitalharmony/hrse", 1202, state_path=self.state_path)
        for state in ("pending", "red", "absent", "unknown"):
            CI_FAKE["state"] = (state, "e" * 12 + ": detail", "e" * 40)
            with self.subTest(state=state):
                result = ba.decide("gh pr merge 1202 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse --squash",
                                   state_path=self.state_path)
                self.assertEqual(result[0], "ask")
                self.assertIn(f"CI on PR #1202 is {state}", result[1])

    def _grant(self):
        ba.authorize(["H395"], state_path=self.state_path)
        ba.link_pr("H395", "vitalharmony/hrse", 1202, state_path=self.state_path)

    def test_green_ci_still_asks_for_an_unpinned_merge(self):
        """F1178 survivor 2: green is a fact about one SHA."""
        self._grant()
        result = ba.decide("gh pr merge 1202 --repo vitalharmony/hrse --squash",
                           state_path=self.state_path)
        self.assertEqual(result[0], "ask")
        self.assertIn(f"--match-head-commit {JUDGED}", result[1])

    def test_green_ci_asks_for_a_merge_pinned_to_another_sha(self):
        self._grant()
        result = ba.decide("gh pr merge 1202 --repo vitalharmony/hrse --match-head-commit " + "a" * 40,
                           state_path=self.state_path)
        self.assertEqual(result[0], "ask")
        self.assertIn("pinned to `aaaaaaaaaaaa`", result[1])

    def test_green_ci_allows_a_merge_pinned_to_the_judged_sha(self):
        self._grant()
        for cmd in (f"gh pr merge 1202 --repo vitalharmony/hrse --squash --match-head-commit {JUDGED}",
                    f"gh pr merge 1202 --match-head-commit {JUDGED} --repo vitalharmony/hrse",
                    f"gh pr merge 1202 --repo vitalharmony/hrse --rebase --delete-branch "
                    f"--match-head-commit {JUDGED}"):
            with self.subTest(cmd=cmd):
                self.assertEqual(ba.decide(cmd, state_path=self.state_path)[0], "allow")

    def test_leading_short_repo_flag_asks_with_canonical_form(self):
        """harmonic-forge#1339 ruling 2026-11-12: with a live grant and green CI,
        a leading `-R` is not the one bound form, so the merge asks and names it."""
        self._grant()
        result = ba.decide(f"gh -R vitalharmony/hrse pr merge 1202 --match-head-commit {JUDGED}",
                           state_path=self.state_path)
        self.assertEqual(result[0], "ask")
        self.assertIn(ba.CANONICAL_MERGE, result[1])

    def test_only_the_canonical_form_binds(self):
        """F1178, operator ruling 2026-10-26 (option a): the hook never models
        gh's flag grammar; anything outside the one closed form asks. Each case
        here is a spelling a preclose round found the scanner reading differently
        from gh: a repeat, an `=` form, another flag's value, a short-flag
        cluster, `--`, an unknown flag."""
        self._grant()
        other = "a" * 40
        base = "gh pr merge 1202 --repo vitalharmony/hrse --squash"
        for tail in (f"--match-head-commit {JUDGED} --match-head-commit {other}",
                     f"--match-head-commit {other} --match-head-commit {JUDGED}",
                     f"--match-head-commit={JUDGED}",
                     f"--body --match-head-commit={JUDGED}",
                     f"-b done --match-head-commit {JUDGED}",
                     f"-sb --match-head-commit {JUDGED}",
                     f"-sd --match-head-commit {JUDGED}",
                     f"-- --match-head-commit {JUDGED}",
                     f"--auto --match-head-commit {JUDGED}",
                     f"--match-head-commit {JUDGED[:12]}",
                     f"--merge --match-head-commit {JUDGED}",
                     f"--match-head-commit {JUDGED}#x --match-head-commit {other}",
                     f"--match-head-commit {JUDGED} \\\n--match-head-commit {other}",
                     f"--match-head-commit '{JUDGED}'"):
            with self.subTest(tail=tail):
                result = ba.decide(f"{base} {tail}", state_path=self.state_path)
                self.assertEqual(result[0], "ask")
                self.assertIn("one bound form", result[1])

    def test_a_leading_env_assignment_never_binds(self):
        """harmonic-forge#1840 sticky-wicket PATCH (survivor B1): bash drops a
        leading assignment from argv but it sets the merge's environment, so a
        bound merge carrying one asks, never allows."""
        self._grant()
        tail = f"gh pr merge 1202 --repo vitalharmony/hrse --squash --match-head-commit {JUDGED}"
        # Two-pass PATCH (Q4): an allow-list on `gh` itself, so env's options
        # and every other wrapper ask too.
        for prefix in ("GH_HOST=evil.example.com ", "DEMO=a:b ", "env GH_TOKEN=x ",
                       "env -i ", "command ", "nohup "):
            with self.subTest(prefix=prefix):
                self.assertEqual(ba.decide(prefix + tail, state_path=self.state_path)[0], "ask")
        # Control: the bare bound form still allows.
        self.assertEqual(ba.decide(tail, state_path=self.state_path)[0], "allow")

    def test_an_equals_sign_anywhere_asks_as_on_main(self):
        """harmonic-forge#1840 post-verdict P2: the shared plain-word set admits
        `=`, so the plain test refuses it by name; `gha vh=+ pr …` (an account
        the wrapper rejects) asks, as it did on main."""
        self._grant()
        command = f"gha vh=+ pr merge 1202 --repo vitalharmony/hrse --squash --match-head-commit {JUDGED}"
        self.assertEqual(ba.decide(command, state_path=self.state_path)[0], "ask")

    def test_a_character_main_did_not_allow_asks_as_on_main(self):
        """harmonic-forge#1840 re-scope post-verdict check: the shared plain set
        adds `%+,:@` to main's class; a bound merge carrying one asks."""
        self._grant()
        for account in ("vh+", "vh@x", "vh:x", "vh,x", "vh%x"):
            with self.subTest(account=account):
                command = (f"gha {account} pr merge 1202 --repo vitalharmony/hrse --squash "
                           f"--match-head-commit {JUDGED}")
                self.assertEqual(ba.decide(command, state_path=self.state_path)[0], "ask")
        # Every character the shared set adds to main's class is refused.
        import re
        import shell_parse
        mains = {c for c in map(chr, range(256)) if re.fullmatch(r"[A-Za-z0-9_./=-]", c)}
        self.assertLessEqual(set(shell_parse.PLAIN) - mains, ba._NOT_IN_A_BOUND_MERGE)

    def test_a_hidden_tail_after_a_mid_word_hash_asks(self):
        """harmonic-forge#1814 TC12 (guard): the BATCH allow path is not exposed to
        the shlex/bash `#` divergence; a separator or `#` asks, never allows."""
        self._grant()
        command = (f"gh pr merge 1202 --repo vitalharmony/hrse --squash --match-head-commit {JUDGED}"
                   "; echo x#y; gh pr merge 6 --repo vitalharmony/hrse --squash")
        self.assertEqual(ba.decide(command, state_path=self.state_path)[0], "ask")

    def test_the_rest_merge_form_is_never_bound_so_it_asks(self):
        self._grant()
        result = ba.decide(f"gh api repos/vitalharmony/hrse/pulls/1202/merge -X PUT -f sha={JUDGED}",
                           state_path=self.state_path)
        self.assertEqual(result[0], "ask")


class DecideAskTests(StateFixture):
    def test_issue_close_with_no_authorization_asks(self):
        result = ba.decide(
            "gh api repos/vitalharmony/hrse/issues/395 -X PATCH -f state=closed",
            state_path=self.state_path,
        )
        self.assertEqual(result[0], "ask")

    def test_pr_merge_with_no_authorization_asks(self):
        result = ba.decide(
            "gh pr merge 993 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse --squash", state_path=self.state_path
        )
        self.assertEqual(result[0], "ask")

    def test_pr_merge_delete_branch_reason_mentions_stacked_child(self):
        result = ba.decide(
            "gh pr merge 993 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse --delete-branch",
            state_path=self.state_path,
        )
        self.assertEqual(result[0], "ask")
        self.assertIn("stacked child", result[1])

    def test_gh_as_wrapped_issue_close_with_no_authorization_asks(self):
        """harmonic-forge#578 reproduction: previously this returned None
        (silent allow) because strip_invocation_prefix() didn't recognize
        `gh-as <account>`, so classify_issue_close() never saw the
        underlying `gh` invocation at all."""
        result = ba.decide(
            "gh-as vitalharmony gh issue close 999999 --repo vitalharmony/harmonic-forge",
            state_path=self.state_path,
        )
        self.assertEqual(result[0], "ask")

    def test_gh_as_wrapped_pr_merge_with_no_authorization_asks(self):
        result = ba.decide(
            "gh-as vitalharmony gh pr merge 993 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse --squash",
            state_path=self.state_path,
        )
        self.assertEqual(result[0], "ask")

    def test_gh_as_wrapped_pr_merge_allowed_under_live_authorization(self):
        """Same wrapper, this time matching a genuine `allow` result once a
        real BATCH grant exists (AC2/AC4: no change to decide()'s
        fail-toward-ask direction or existing BATCH semantics). harmonic-
        forge#612: `gh issue close` can never allow any more (its own
        dedicated coverage in `AskDiagnosticTests`), so wrapper-stripping
        for an `allow` result is exercised through merge instead."""
        ba.authorize(["H395"], state_path=self.state_path)
        ba.link_pr("H395", "vitalharmony/hrse", 1202, state_path=self.state_path)
        result = ba.decide(
            "gh-as vitalharmony gh pr merge 1202 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse",
            state_path=self.state_path,
        )
        self.assertEqual(result[0], "allow")
        self.assertIn("H395", result[1])

    def test_gha_wrapped_issue_close_with_no_authorization_asks(self):
        """harmonic-forge#578 preclose finding reproduction: `gha vh issue
        close ...` previously returned None (silent allow) — the identical
        incident shape this issue exists to close, and `gha` is
        independently mandated by the same memory as `gh-as`."""
        result = ba.decide(
            "gha vh issue close 999999 --repo vitalharmony/harmonic-forge",
            state_path=self.state_path,
        )
        self.assertEqual(result[0], "ask")

    def test_gha_wrapped_pr_merge_with_no_authorization_asks(self):
        result = ba.decide(
            "gha vitalharmony pr merge 993 --repo vitalharmony/hrse --squash",
            state_path=self.state_path,
        )
        self.assertEqual(result[0], "ask")

    def test_gha_wrapped_pr_merge_allowed_under_live_authorization(self):
        """harmonic-forge#612: converted from `gh issue close` to `gh pr
        merge` -- see the sibling `gh-as` test above for why."""
        ba.authorize(["H395"], state_path=self.state_path)
        ba.link_pr("H395", "vitalharmony/hrse", 1202, state_path=self.state_path)
        result = ba.decide(
            "gha vh pr merge 1202 --repo vitalharmony/hrse --match-head-commit ffffffffffffffffffffffffffffffffffffffff",
            state_path=self.state_path,
        )
        self.assertEqual(result[0], "allow")
        self.assertIn("H395", result[1])

    def test_unresolvable_repo_asks_rather_than_silently_allowing(self):
        ba.authorize(["H395"], state_path=self.state_path)
        result = ba.decide("gh issue close 395", state_path=self.state_path)  # no --repo
        self.assertEqual(result[0], "ask")

    def test_unlinked_pr_asks(self):
        """The PR-number gap: without link_pr(), no PR merge ever allows."""
        ba.authorize(["F334"], state_path=self.state_path)
        result = ba.decide(
            "gh pr merge 5001 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/harmonic-forge", state_path=self.state_path
        )
        self.assertEqual(result[0], "ask")

    def test_expired_authorization_asks(self):
        ba.authorize(["H395"], ttl_hours=2, state_path=self.state_path)
        state = ba._load(self.state_path)
        state["H395"]["expires_at"] = (
            datetime.now(timezone.utc) - timedelta(hours=1)
        ).isoformat()
        ba._save(state, self.state_path)
        result = ba.decide(
            "gh api repos/vitalharmony/hrse/issues/395 -X PATCH -f state=closed",
            state_path=self.state_path,
        )
        self.assertEqual(result[0], "ask")

    def test_expiry_applies_to_both_targets_together(self):
        """One expires_at per key, shared by all its targets -- an expired
        entry asks for merge and close alike."""
        ba.authorize(["H395"], state_path=self.state_path)
        ba.link_pr("H395", "vitalharmony/hrse", 1202, state_path=self.state_path)
        state = ba._load(self.state_path)
        state["H395"]["expires_at"] = (
            datetime.now(timezone.utc) - timedelta(hours=1)
        ).isoformat()
        ba._save(state, self.state_path)
        merge_result = ba.decide(
            "gh pr merge 1202 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse", state_path=self.state_path
        )
        close_result = ba.decide(
            "gh api repos/vitalharmony/hrse/issues/395 -X PATCH -f state=closed",
            state_path=self.state_path,
        )
        self.assertEqual(merge_result[0], "ask")
        self.assertEqual(close_result[0], "ask")

    def test_wrong_issue_number_asks_not_silent(self):
        ba.authorize(["H395"], state_path=self.state_path)
        result = ba.decide(
            "gh api repos/vitalharmony/hrse/issues/999 -X PATCH -f state=closed",
            state_path=self.state_path,
        )
        self.assertEqual(result[0], "ask")

    def test_an_entry_authorized_for_merge_only_does_not_cover_close(self):
        ba.authorize(["H400"], ["gh pr merge"], state_path=self.state_path)
        result = ba.decide(
            "gh api repos/vitalharmony/hrse/issues/400 -X PATCH -f state=closed",
            state_path=self.state_path,
        )
        self.assertEqual(result[0], "ask")

    def test_unparseable_command_asks(self):
        result = ba.decide("echo 'unbalanced", state_path=self.state_path)
        self.assertEqual(result[0], "ask")
        self.assertIn("Could not safely parse", result[1])


class UnreadableNestedPayloadTests(StateFixture):
    """harmonic-forge#2022: a nested `-c` payload shlex cannot read asks,
    whatever its text names."""

    def _decide(self, command):
        return ba.decide(command, state_path=self.state_path)

    def test_unreadable_nested_payload_asks(self):
        for command in ("bash -c 'gh pr merge 5 --squash; echo \"x'",
                        "bash -c 'gh issue close 5 -R o/r; echo \"x'",
                        "sh -lc 'gh pr merge 5; echo \"x'",
                        "dash -c 'gh pr merge 5; echo \"x'"):
            with self.subTest(command=command):
                self.assertEqual(self._decide(command), ("ask", ba.ASK_UNREADABLE_PAYLOAD))

    def test_unreadable_payload_ask_is_not_trigger_gated(self):
        self.assertEqual(self._decide("bash -c 'echo \"x'"), ("ask", ba.ASK_UNREADABLE_PAYLOAD))

    def test_readable_nested_payload_unchanged(self):
        decision, reason = self._decide("bash -c 'gh pr merge 5 --squash'")
        self.assertEqual(decision, "ask")
        self.assertTrue(reason.startswith("Merging a pull request requires"), reason)
        self.assertIsNone(self._decide("bash -c 'echo hi'"))

    def test_authorized_merge_still_allows_with_payload_check(self):
        ba.authorize(["H395"], state_path=self.state_path)
        ba.link_pr("H395", "vitalharmony/hrse", 1202, state_path=self.state_path)
        self.assertEqual(self._decide(
            "gh pr merge 1202 --match-head-commit ffffffffffffffffffffffffffffffffffffffff "
            "--repo vitalharmony/hrse --squash")[0], "allow")

    def test_top_level_parse_ask_unchanged(self):
        decision, reason = self._decide('echo "unterminated')
        self.assertEqual(decision, "ask")
        self.assertIn("Could not safely parse", reason)


class DecideSilentTests(StateFixture):
    def test_unrelated_commands_return_none(self):
        for cmd in ("git status", "git clean -fd", "gh issue list --repo vitalharmony/hrse", "ls -la"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(ba.decide(cmd, state_path=self.state_path))

    def test_a_quoted_mention_is_not_an_invocation(self):
        result = ba.decide("echo 'gh issue close 395' > notes.md", state_path=self.state_path)
        self.assertIsNone(result)

    def test_a_command_that_only_mentions_gh_is_silent(self):
        """harmonic-forge#1497 sticky-wicket PATCH (survivor 1): only a literal gh
        call is read; a command naming a gh word anywhere else is not undecided."""
        for cmd in ("ls tools/gh", "echo gh", "which gh", "grep -rn gh tools",
                    "git commit -m 'gh pr merge 5 lands it'"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(ba.undecided(shlex.split(cmd)))
                self.assertIsNone(ba.decide(cmd, state_path=self.state_path))

    def test_empty_state_file_still_asks_for_a_covered_command(self):
        """No BATCH entries at all is not the same as 'not covered' -- an
        empty state file must still produce an ask for a covered command,
        never a silent pass."""
        empty = Path(self.tmpdir.name) / "empty.json"
        result = ba.decide(
            "gh api repos/vitalharmony/hrse/issues/395 -X PATCH -f state=closed",
            state_path=empty,
        )
        self.assertEqual(result[0], "ask")


class ConsumptionTests(StateFixture):
    """harmonic-forge#612: `gh pr merge` throughout -- `gh issue close` is
    always `ask` now (see `DecideAskTests`), so it can no longer carry the
    generic allow/consume/re-ask behavior this class exists to cover."""

    def setUp(self):
        super().setUp()
        ba.authorize(["H395"], state_path=self.state_path)
        ba.link_pr("H395", "vitalharmony/hrse", 1202, state_path=self.state_path)
        self.command = "gh pr merge 1202 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse"

    def test_a_second_identical_command_still_allows(self):
        """Idempotent per command hash -- hook order independence."""
        first = ba.decide(self.command, state_path=self.state_path)
        second = ba.decide(self.command, state_path=self.state_path)
        self.assertEqual(first[0], "allow")
        self.assertEqual(second[0], "allow")

    def test_a_different_command_after_consumption_asks(self):
        """harmonic-forge#552: decide() no longer consumes, so the slot is
        spent by consume() -- the PostToolUse half -- and only then does a
        DIFFERENT command find nothing left."""
        self.assertEqual(ba.decide(self.command, state_path=self.state_path)[0],
                         "allow")
        consume_ok(self.command, self.state_path)
        other_command = self.command.replace("--repo", " --repo")
        result = ba.decide(other_command, state_path=self.state_path)
        self.assertEqual(result[0], "ask")

    def test_a_gh_issue_close_command_is_never_consumable(self):
        """harmonic-forge#612: no target exists for `decide()` to have ever
        allowed, so `consume()` -- which only spends what `decide()` already
        allowed -- finds nothing to spend either. Confirms the two halves
        agree, not just `decide()` in isolation."""
        close_command = "gh api repos/vitalharmony/hrse/issues/395 -X PATCH -f state=closed"
        self.assertEqual(ba.decide(close_command, state_path=self.state_path)[0], "ask")
        self.assertEqual(consume_ok(close_command, self.state_path), [])


class GraphQLProtectionTests(StateFixture):
    """harmonic-forge#369, AC1/item 1: a GraphQL close/merge mutation is
    ALWAYS `ask`, never `allow` -- Lane 1's settled decision 1, dropping the
    node-ID linking design entirely. Opacity (an uninspectable document) is
    itself the signal, independent of any specific mutation name."""

    def test_protected_mutations_always_ask(self):
        for mutation in (
            "closeIssue", "mergePullRequest", "updateIssue",
            "enablePullRequestAutoMerge", "enqueuePullRequest", "closePullRequest",
        ):
            with self.subTest(mutation=mutation):
                cmd = f"gh api graphql -f query='mutation {{ {mutation}(input: {{}}) {{ clientMutationId }} }}'"
                result = ba.decide(cmd, state_path=self.state_path)
                self.assertEqual(result[0], "ask", cmd)

    def test_opaque_at_file_query_asks(self):
        result = ba.decide("gh api graphql -F query=@close.graphql", state_path=self.state_path)
        self.assertEqual(result[0], "ask")

    def test_opaque_unresolved_variable_asks_even_with_no_protected_name(self):
        """Opacity itself is the signal (Lane 1 spec) -- not conditioned on
        also matching a known mutation name."""
        cmd = "gh api graphql -f query='mutation { someOtherMutation(input: $input) { clientMutationId } }'"
        result = ba.decide(cmd, state_path=self.state_path)
        self.assertEqual(result[0], "ask")

    def test_missing_query_document_asks(self):
        result = ba.decide("gh api graphql", state_path=self.state_path)
        self.assertEqual(result[0], "ask")

    def test_routine_board_write_query_is_not_classified(self):
        """A normal, inspectable, unprotected GraphQL board write must stay
        silent (`None`) -- the fix must not turn routine work into a prompt."""
        cmd = "gh api graphql -f query='mutation { updateProjectV2ItemFieldValue(input: {}) { clientMutationId } }'"
        # harmonic-forge#1497: gh_argv_adapters_corpus.json@920a90e `batch` row "gh api graphql
        # -f 'query=mutation { updateProjectV2ItemFieldValue(input: {}) { clientMutationId } }'",
        # classified intended by F1496's differential: off gh_argv's non-closing allowlist, it asks.
        self.assertEqual(ba.decide(cmd, state_path=self.state_path)[0], "ask")

    def test_case_sensitive_match_does_not_false_positive_on_close_references(self):
        """addCloseIssueReferences/removeCloseIssueReferences are real,
        benign mutations distinct from closeIssue -- word-boundary + case
        sensitivity must not treat them as protected."""
        cmd = "gh api graphql -f query='mutation { addCloseIssueReferences(input: {}) { clientMutationId } }'"
        # harmonic-forge#1497: gh_argv_adapters_corpus.json@920a90e `batch` row "gh api graphql
        # -f 'query=mutation { addCloseIssueReferences(input: {}) { clientMutationId } }'",
        # classified intended by F1496's differential: still not protected (no GraphQL
        # message), but off gh_argv's non-closing allowlist, so it asks as undecided.
        result = ba.decide(cmd, state_path=self.state_path)
        self.assertEqual(result[0], "ask")
        self.assertNotIn("GraphQL mutation is protected", result[1])


class InvocationPrefixTests(StateFixture):
    """harmonic-forge#369, item 2: `env`/leading-assignment/`command`/
    `nohup` prefixed `gh` forms must not bypass classification."""

    def test_prefixed_close_and_merge_ask_without_a_grant(self):
        for cmd in (
            "env GH_HOST=x gh issue close 700 --repo vitalharmony/hrse",
            "env -i gh issue close 700 --repo vitalharmony/hrse",
            "env -u FOO gh issue close 700 --repo vitalharmony/hrse",
            "command gh issue close 700 --repo vitalharmony/hrse",
            "nohup gh issue close 700 --repo vitalharmony/hrse",
            "VAR=x gh pr merge 993 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse",
        ):
            with self.subTest(cmd=cmd):
                result = ba.decide(cmd, state_path=self.state_path)
                self.assertEqual(result[0], "ask", cmd)

    def test_prefixed_merge_allows_with_a_grant(self):
        """harmonic-forge#612: `gh issue close` is never `allow`, prefixed
        or not (see `AskDiagnosticTests`'s dedicated coverage) -- this
        prefix-stripping behavior is exercised through merge instead, the
        only command class it can still apply to."""
        # harmonic-forge#1840 two-pass sticky-wicket PATCH: a prefixed merge
        # no longer binds (a wrapper can change the merge's environment), so
        # it asks; the bare form still allows. See
        # test_a_leading_env_assignment_never_binds.
        for cmd, want in (
            ("env GH_HOST=x gh pr merge 700 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse", "ask"),
            ("command gh pr merge 700 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse", "ask"),
            ("nohup gh pr merge 700 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse", "ask"),
            ("gh pr merge 700 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse", "allow"),
        ):
            with self.subTest(cmd=cmd):
                ba.authorize(["H700"], state_path=self.state_path)
                ba.link_pr("H700", "vitalharmony/hrse", 700, state_path=self.state_path)
                result = ba.decide(cmd, state_path=self.state_path)
                self.assertEqual(result[0], want, cmd)


class LockingTests(StateFixture):
    """harmonic-forge#369: the read -> live-entry-check -> consume/write
    sequence is now guarded by a non-blocking, sub-second file lock. Both
    the fail-closed-on-contention behavior and the race it closes are
    asserted directly, not just the mechanism's presence."""

    def test_a_held_lock_does_not_affect_decide_at_all(self):
        """`decide()` is read-only (AC1), so it takes no lock and a held one is
        none of its business.

        This replaces a test asserting the opposite — that a held lock made
        `decide()` ask. That WAS the contract while `decide()` wrote. Once AC5
        put a `gh` call on the decision path, keeping the lock meant one
        session's ~0.7s network round trip blew another session's 0.4s budget
        and produced an unexplained prompt on a fully valid grant: the exact
        symptom #552 exists to remove, reintroduced by its own fix. `_save` is
        a temp-file + atomic `os.replace`, so a lockless read sees the state
        before or after a write, never during.
        """
        ba.authorize(["H600"], state_path=self.state_path)
        ba.link_pr("H600", "vitalharmony/hrse", 1600, state_path=self.state_path)
        lock_path = self.state_path.with_name(self.state_path.name + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        holder_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        fcntl.flock(holder_fd, fcntl.LOCK_EX)
        try:
            start = time.monotonic()
            result = ba.decide(
                "gh pr merge 1600 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse",
                state_path=self.state_path,
            )
            elapsed = time.monotonic() - start
        finally:
            fcntl.flock(holder_fd, fcntl.LOCK_UN)
            os.close(holder_fd)

        self.assertEqual(result[0], "allow",
                         "a lock held by another session must not turn a live "
                         "authorization into a prompt")
        self.assertLess(elapsed, 1.0, "decide() must never wait on the lock")

    def test_two_commands_racing_to_consume_one_target_do_not_both_win(self):
        """The same hazard this issue was filed for, moved with the write.

        harmonic-forge#552 made `decide()` read-only, so the read-modify-write
        that could double-spend a one-shot grant now lives in `consume()`. The
        property is unchanged and so is the method: gate the in-lock write on a
        second thread actually starting, so the race is forced rather than
        hoped for. Two DIFFERENT command strings target the same slot —
        identical strings are deliberately idempotent and would prove nothing.
        """
        ba.authorize(["H500"], state_path=self.state_path)
        ba.link_pr("H500", "vitalharmony/hrse", 1500, state_path=self.state_path)
        base_cmd = "gh pr merge 1500 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse"
        cmd_a, cmd_b = base_cmd, base_cmd + " "  # distinct hashes, same target

        entered_save = threading.Event()
        release_save = threading.Event()
        real_save = ba._save

        def gated_save(state, state_path=None):
            entered_save.set()
            release_save.wait(timeout=2)
            real_save(state, state_path)

        results: dict[str, object] = {}
        landed = lambda *a, **k: True  # noqa: E731

        def run_a():
            with mock.patch.object(ba, "_save", gated_save):
                results["a"] = ba.consume(cmd_a, state_path=self.state_path,
                                          landed=landed)

        def run_b():
            results["b"] = ba.consume(cmd_b, state_path=self.state_path,
                                      landed=landed)

        thread_a = threading.Thread(target=run_a)
        thread_a.start()
        self.assertTrue(entered_save.wait(timeout=2), "thread A never reached its write")

        thread_b = threading.Thread(target=run_b)
        thread_b.start()
        time.sleep(0.1)  # a real window for B to race in if the lock did nothing
        release_save.set()
        thread_a.join(timeout=2)
        thread_b.join(timeout=2)

        winners = [k for k, v in results.items() if v]
        self.assertEqual(
            len(winners), 1,
            f"exactly one racing command may consume the one-shot target: {results}",
        )

        state = ba._load(self.state_path)
        merge_targets = [t for t in state["H500"]["targets"]
                         if "merge" in t["action"].lower()]
        self.assertEqual([t["consumed"] for t in merge_targets], [True],
                         "the one-shot merge target is consumed exactly once")


class CrossAccountKeysTests(unittest.TestCase):
    """harmonic-forge#820: `BATCH K12` used to authorize nothing and say nothing, because the
    prefix map excluded every prefix not on the default account."""

    def test_the_prefix_map_includes_every_onboarded_repo(self) -> None:
        for repo, prefix in (("kenekted/kenekted-platform", "K"), ("kenekted/kenekted-ai", "Y"),
                             ("kenekted/kenekted-docs", "D"), ("vitalharmony/hrse", "H")):
            with self.subTest(repo=repo):
                self.assertEqual(ba.REPO_PREFIXES.get(repo), prefix)

    def test_an_account_restricted_map_is_still_available(self) -> None:
        self.assertNotIn("kenekted/kenekted-platform", ba._repo_prefixes("vitalharmony"))
        self.assertIn("kenekted/kenekted-platform", ba._repo_prefixes("harmonicarchitect"))


class CrossRepoMergeArityTests(unittest.TestCase):
    """AC7/AC8 — a cross-repo issue needs one merge target per repo.

    harmonic-forge#497 needed two (the forge tool and the hrse mise wiring).
    `authorize` granted one, the first merge consumed it, and the second
    correctly fell closed to Ask. Of the five issues in that batch two were
    two-repo, which is the standard shape for a forge tool called from hrse's
    mise.toml.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()) / "state.json"

    def _merge_targets(self, key="F1"):
        state = json.loads(self.tmp.read_text())
        return [t for t in state[key]["targets"]
                if "merge" in t["action"].lower()]

    def test_link_pr_allocates_beyond_the_granted_targets(self):
        ba.authorize(["F1"], actions=["gh pr merge"], state_path=self.tmp)
        self.assertEqual(len(self._merge_targets()), 1)
        ba.link_pr("F1", "o/a", 1, state_path=self.tmp)
        ba.link_pr("F1", "o/b", 2, state_path=self.tmp)
        ba.link_pr("F1", "o/c", 3, state_path=self.tmp)
        self.assertEqual(len(self._merge_targets()), 3)

    def test_each_allocated_target_authorizes_its_own_merge(self):
        ba.authorize(["F1"], actions=["gh pr merge"], state_path=self.tmp)
        for repo, pr in (("o/a", 1), ("o/b", 2), ("o/c", 3)):
            ba.link_pr("F1", repo, pr, state_path=self.tmp)
            verdict, _ = ba.decide(f"gh pr merge {pr} --repo {repo} --match-head-commit ffffffffffffffffffffffffffffffffffffffff",
                                state_path=self.tmp)
            self.assertEqual(verdict, "allow", f"{repo}#{pr}")

    def test_link_pr_is_idempotent(self):
        ba.authorize(["F1"], actions=["gh pr merge"], state_path=self.tmp)
        ba.link_pr("F1", "o/a", 1, state_path=self.tmp)
        ba.link_pr("F1", "o/a", 1, state_path=self.tmp)
        self.assertEqual(len(self._merge_targets()), 1)

    def test_a_close_target_is_never_allocated_a_second_time(self):
        """harmonic-forge#612: a close target can never exist at all now --
        `link_pr()` allocating merge targets must never create one as a
        side effect either."""
        ba.authorize(["F1"], actions=["gh pr merge"], state_path=self.tmp)
        ba.link_pr("F1", "o/a", 1, state_path=self.tmp)
        ba.link_pr("F1", "o/b", 2, state_path=self.tmp)
        state = json.loads(self.tmp.read_text())
        closes = [t for t in state["F1"]["targets"]
                  if "close" in t["action"].lower()]
        self.assertEqual(len(closes), 0)

    def test_link_pr_still_refuses_a_key_with_no_merge_action(self):
        """harmonic-forge#612: authorize() can no longer construct a
        no-merge-action key through public API -- hand-craft the state
        directly, same as `test_link_pr_requires_a_merge_target` above."""
        state = {"F1": {"authorized_at": ba._now().isoformat(),
                         "expires_at": (ba._now() + ba.timedelta(hours=1)).isoformat(),
                         "targets": []}}
        ba._save(state, self.tmp)
        with self.assertRaises(ValueError):
            ba.link_pr("F1", "o/a", 1, state_path=self.tmp)


class NoExecutionPathTests(StateFixture):
    """harmonic-forge#552's named regression: three ways a command matches and
    never runs, each asserting the slot is **NOT** consumed.

    None of these was expressible against the old design, which is why #552 is
    a design fix rather than a patch: `decide()` wrote the state itself, so any
    test of "matched but did not run" would have had to assert that a
    PreToolUse function had not done the thing it unconditionally did.

    Measured cost of the old behaviour, 2026-09-09: F544 held FOUR consumed
    merge targets, every one pointing at PR 1753, which was still unmerged.
    Four match events, zero executions.
    """

    def setUp(self):
        super().setUp()
        ba.authorize(["H395"], state_path=self.state_path)
        ba.link_pr("H395", "vitalharmony/hrse", 1202, state_path=self.state_path)
        self.command = "gh pr merge 1202 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse --squash"

    def _merge_target(self):
        state = ba._load(self.state_path)
        return next(t for t in state["H395"]["targets"]
                    if t["action"] == "gh pr merge")

    def test_denied_by_a_sibling_hook_does_not_consume(self):
        """PreToolUse hooks compose under strongest-decision-wins, so another
        hook's `deny` lands AFTER this one has already returned allow. The
        command never runs; nothing may have been spent."""
        self.assertEqual(ba.decide(self.command, state_path=self.state_path)[0],
                         "allow")
        # A sibling hook denies. `consume()` is never reached, because
        # PostToolUse does not fire for a command that did not execute.
        self.assertFalse(self._merge_target()["consumed"])
        self.assertEqual(
            ba.decide(self.command, state_path=self.state_path)[0], "allow",
            "the grant must survive a denial by another hook")

    def test_declined_at_the_prompt_does_not_consume(self):
        """The operator says no. Same shape: allow was returned, nothing ran.

        This is the path that made every retry start worse off than the last —
        six prompts, six spent slots, zero merges."""
        for _ in range(3):
            self.assertEqual(
                ba.decide(self.command, state_path=self.state_path)[0], "allow")
            self.assertFalse(self._merge_target()["consumed"])

    def test_a_merge_that_ran_and_failed_does_not_consume(self):
        """PostToolUse DOES fire here, so this is the path `consume()` itself
        must get right: it confirms the PR actually merged before marking.
        Consuming unconditionally on PostToolUse would just move the
        over-count rather than fix it."""
        ba.decide(self.command, state_path=self.state_path)
        # `gh pr merge` exited non-zero (not mergeable, conflict, network).
        self.assertEqual(ba.consume(self.command, state_path=self.state_path,
                                    landed=lambda *a, **k: False), [])
        self.assertFalse(self._merge_target()["consumed"])
        self.assertEqual(
            ba.decide(self.command, state_path=self.state_path)[0], "allow",
            "a failed merge must leave the grant usable")

    def test_an_unresolvable_outcome_does_not_consume(self):
        """`action_landed` returns None when it cannot establish the answer.

        An unconsumed live grant costs one extra prompt; a wrongly-consumed one
        costs a stuck batch. The asymmetry decides the default."""
        ba.decide(self.command, state_path=self.state_path)
        self.assertEqual(ba.consume(self.command, state_path=self.state_path,
                                    landed=lambda *a, **k: None), [])
        self.assertFalse(self._merge_target()["consumed"])

    def test_a_merge_that_actually_landed_does_consume(self):
        """The positive case, so the four above cannot pass by never consuming."""
        ba.decide(self.command, state_path=self.state_path)
        self.assertEqual(
            ba.consume(self.command, state_path=self.state_path,
                       landed=lambda *a, **k: True), ["H395"])
        self.assertTrue(self._merge_target()["consumed"])


class AllocationKeyedOnRepoAndPrTests(unittest.TestCase):
    """harmonic-forge#552 AC4 — at most one merge target per (repo, pr_number).

    This class replaces #549's `ConsumedSlotRecoveryTests`, which was written
    against a design where a slot could be consumed WITHOUT the merge having
    happened. #552 removes that state at the root, so "recover from a poisoned
    slot" is no longer a thing to test — and the workaround it needed (skipping
    consumed slots when re-linking) is now actively harmful, because `consumed`
    truthfully means the merge landed and skipping it allocates a duplicate.

    Allocation itself stays. #502 AC8 added it because a cross-repo issue needs
    one merge target per repo and the repo count is not knowable when the
    operator types BATCH. What changed is the trigger: a NEW pair allocates, a
    REPEAT of a known pair reuses, regardless of `consumed`.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()) / "state.json"

    def _merge_targets(self, key="F1"):
        state = json.loads(self.tmp.read_text())
        return [t for t in state[key]["targets"]
                if "merge" in t["action"].lower()]

    def test_relinking_a_merged_pr_does_not_allocate_a_duplicate(self):
        """AC4's named regression, and why the #549 clause had to go with it."""
        ba.authorize(["F1"], actions=["gh pr merge"], state_path=self.tmp)
        ba.link_pr("F1", "o/a", 1, state_path=self.tmp)
        consume_ok("gh pr merge 1 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo o/a", self.tmp)
        self.assertTrue(self._merge_targets()[0]["consumed"])

        ba.link_pr("F1", "o/a", 1, state_path=self.tmp)
        ba.link_pr("F1", "o/a", 1, state_path=self.tmp)
        self.assertEqual(len(self._merge_targets()), 1,
                         "a known (repo, pr) pair must reuse, never allocate")

    def test_a_new_repo_pr_pair_still_allocates(self):
        """#502 AC8's cross-repo reason is sound and is preserved."""
        ba.authorize(["F1"], actions=["gh pr merge"], state_path=self.tmp)
        for repo, pr in (("o/a", 1), ("o/b", 2), ("o/c", 3)):
            ba.link_pr("F1", repo, pr, state_path=self.tmp)
        self.assertEqual(len(self._merge_targets()), 3)

    def test_never_two_live_targets_for_one_pair(self):
        """The tell F544 showed: four targets, all for PR 1753."""
        ba.authorize(["F1"], actions=["gh pr merge"], state_path=self.tmp)
        for _ in range(5):
            ba.link_pr("F1", "o/a", 1, state_path=self.tmp)
        pairs = [(t["repo"], t["pr_number"]) for t in self._merge_targets()]
        self.assertEqual(len(pairs), len(set(pairs)))

    def test_a_live_slot_is_not_shadowed_by_a_consumed_one(self):
        """_match_pr_merge prefers an unconsumed target for the same pair."""
        ba.authorize(["F1"], actions=["gh pr merge"], state_path=self.tmp)
        state = json.loads(self.tmp.read_text())
        merges = [t for t in state["F1"]["targets"] if "merge" in t["action"].lower()]
        merges[0].update(repo="o/a", pr_number=1, consumed=True,
                         consumed_by="an-earlier-merge")
        state["F1"]["targets"].append({"action": "gh pr merge", "consumed": False,
                                       "consumed_by": None, "pr_number": 1,
                                       "repo": "o/a"})
        self.tmp.write_text(json.dumps(state))
        verdict, reason = ba.decide("gh pr merge 1 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo o/a", state_path=self.tmp)
        self.assertEqual(verdict, "allow", reason)

    def test_all_slots_consumed_asks(self):
        """Not a widening: spent is still spent for a different command."""
        ba.authorize(["F1"], actions=["gh pr merge"], state_path=self.tmp)
        ba.link_pr("F1", "o/a", 1, state_path=self.tmp)
        consume_ok("gh pr merge 1 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo o/a", self.tmp)
        verdict, reason = ba.decide("gh pr merge 1 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo o/a --squash",
                                    state_path=self.tmp)
        self.assertEqual(verdict, "ask", reason)

    def test_an_identical_retry_is_still_idempotent(self):
        ba.authorize(["F1"], actions=["gh pr merge"], state_path=self.tmp)
        ba.link_pr("F1", "o/a", 1, state_path=self.tmp)
        cmd = "gh pr merge 1 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo o/a"
        self.assertEqual(ba.decide(cmd, state_path=self.tmp)[0], "allow")
        consume_ok(cmd, self.tmp)
        self.assertEqual(ba.decide(cmd, state_path=self.tmp)[0], "allow")

    def test_relink_does_not_touch_an_unrelated_key(self):
        ba.authorize(["F1", "F2"], actions=["gh pr merge"], state_path=self.tmp)
        ba.link_pr("F1", "o/a", 1, state_path=self.tmp)
        consume_ok("gh pr merge 1 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo o/a", self.tmp)
        ba.link_pr("F1", "o/a", 1, state_path=self.tmp)
        self.assertEqual(len(self._merge_targets("F2")), 1)
        self.assertFalse(self._merge_targets("F2")[0]["consumed"])


class AskDiagnosticTests(unittest.TestCase):
    """AC4 — the four states must be tellable apart from the prompt alone.

    Operator's own words on the incident: "waiting for my ok to merge/close
    OR SOMETHING I COULDN'T TELL WHAT."
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()) / "state.json"
        self.tmp.write_text("{}")

    def _reason(self, command):
        verdict, reason = ba.decide(command, state_path=self.tmp)
        self.assertEqual(verdict, "ask")
        return reason

    def test_gh_issue_close_always_gives_the_fixed_batch_612_reason(self):
        """harmonic-forge#612: closing has exactly one reason now, regardless
        of any authorization state -- no diagnosis is computed at all, since
        no code path in this module can ever authorize a close directly."""
        reason = self._reason("gh issue close 9 --repo vitalharmony/hrse")
        self.assertEqual(reason, ba.ASK_ISSUE_CLOSE)

    def test_a_live_merge_grant_for_the_same_issue_does_not_change_the_close_reason(self):
        ba.authorize(["H9"], state_path=self.tmp)
        reason = self._reason("gh issue close 9 --repo vitalharmony/hrse")
        self.assertEqual(reason, ba.ASK_ISSUE_CLOSE)

    def test_no_authorization_says_so(self):
        """harmonic-forge#612: `_diagnose()`'s issue-shorthand-keyed messaging
        (`issue_key`/repo-prefix lookup) was `gh issue close`-only and is now
        dead code, removed along with the rest of that branch -- a merge
        with no live grant at all gets the merge-specific no-grant message."""
        reason = self._reason("gh pr merge 42 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse")
        self.assertIn("No live authorization has a merge target at all", reason)

    def test_expired_names_the_expiry_time(self):
        ba.authorize(["H9"], actions=["gh pr merge"], ttl_hours=-1,
                  state_path=self.tmp)
        ba.link_pr("H9", "vitalharmony/hrse", 42, state_path=self.tmp)
        reason = self._reason("gh pr merge 42 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse")
        self.assertIn("EXPIRED", reason)
        # harmonic-forge#1951: the expiry shows local time, never the raw UTC value.
        self.assertRegex(reason, r"EXPIRED at [^\n]*\(\d{2}:\d{2}Z\)\. Re-issue")

    def test_an_unlinked_pr_names_link_pr_and_tells_the_session_not_to_run_it(self):
        """F611: link-pr is TTY-gated, same as authorize/top-up. The
        diagnostic must not hand a session a runnable command -- that was
        the confused-deputy remediation loop the finding named."""
        ba.authorize(["H9"], actions=["gh pr merge"], state_path=self.tmp)
        reason = self._reason("gh pr merge 42 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse")
        self.assertIn("not linked", reason)
        self.assertIn("link-pr", reason)
        self.assertIn("ask the operator", reason.lower())
        self.assertNotIn("--pr 42", reason)

    def test_a_consumed_target_says_consumed_not_missing(self):
        ba.authorize(["H9"], actions=["gh pr merge"], state_path=self.tmp)
        ba.link_pr("H9", "vitalharmony/hrse", 42, state_path=self.tmp)
        self.assertEqual(ba.decide("gh pr merge 42 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse",
                                state_path=self.tmp)[0], "allow")
        consume_ok("gh pr merge 42 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse", self.tmp)
        reason = self._reason("gh pr merge 42 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse --squash")
        self.assertIn("CONSUMED", reason)

    def test_an_unmapped_repo_no_longer_applies_to_merge_diagnosis(self):
        """harmonic-forge#612: `issue_key`/repo-shorthand resolution was
        close-only. Merge diagnosis never calls `issue_key` at all (it keys
        on linked (repo, pr_number) pairs, not a repo-prefix table), so an
        unmapped repo produces the ordinary no-live-grant message, not a
        shorthand-specific one -- and never a bare `None`."""
        reason = self._reason("gh pr merge 9 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo someorg/unmapped")
        self.assertIn("No live authorization has a merge target at all", reason)
        self.assertNotIn("None", reason)

    def test_the_four_merge_diagnostics_are_mutually_distinguishable(self):
        """The point of AC4: no two states produce the same guidance.
        harmonic-forge#612: all four are merge-diagnostic states now --
        `gh issue close` produces exactly one fixed reason regardless of
        state (its own dedicated test above), so it no longer contributes a
        distinguishable state to this set."""
        seen = set()
        self.tmp.write_text("{}")
        seen.add(self._reason("gh pr merge 9 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse"))
        ba.authorize(["H9"], actions=["gh pr merge"], state_path=self.tmp)
        seen.add(self._reason("gh pr merge 42 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse"))
        ba.link_pr("H9", "vitalharmony/hrse", 42, state_path=self.tmp)
        consume_ok("gh pr merge 42 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse", self.tmp)
        seen.add(self._reason("gh pr merge 42 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse --squash"))
        ba.authorize(["H8"], actions=["gh pr merge"], ttl_hours=-1,
                  state_path=self.tmp)
        ba.link_pr("H8", "vitalharmony/hrse", 43, state_path=self.tmp)
        seen.add(self._reason("gh pr merge 43 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse"))
        self.assertEqual(len(seen), 4, seen)


class TtlTests(unittest.TestCase):
    def test_the_default_ttl_suits_an_unattended_run(self):
        """2.0 was a supervised-run TTL on a feature whose reason for existing
        is running while nobody is watching; the operator stepped away 'a few
        hours' and even a correct authorization would have expired mid-run."""
        self.assertGreaterEqual(ba.DEFAULT_TTL_HOURS, 8.0)


class ReleaseMergeTests(StateFixture):
    """harmonic-forge#2149: `BATCH F<r>` lets the release skill's own merge line through.

    The line is read from the skill, so the skill and the gate cannot drift apart:
    with `-R` instead of `--repo` the gate asks even under a live grant.
    """

    def setUp(self):
        super().setUp()
        text = release_profile.join(HOOK_DIR.parents[1], "0.5")  # as a session reads it
        lines = re.findall(r"`(gh pr merge <pr> [^`]*)`", text)
        self.assertEqual(len(lines), 1, lines)
        self.command = lines[0].replace("<pr>", "2200").replace("<40-hex sha>", JUDGED)
        self.assertNotIn("<", self.command)
        self.carriers = ("release/0.5.0", "Release v0.5.0 (harmonic-forge#1523)")

    def decide(self):
        return ba.decide(self.command, state_path=self.state_path)[0]

    def test_a_live_grant_on_the_tracking_issue_allows_it(self):
        ba.authorize(["F1523"], state_path=self.state_path)
        self.assertEqual(self.decide(), "allow")

    def test_no_grant_or_another_issues_grant_asks(self):
        self.assertEqual(self.decide(), "ask")
        ba.authorize(["F1524"], state_path=self.state_path)
        self.assertEqual(self.decide(), "ask")

    def test_an_expired_grant_asks(self):
        ba.authorize(["F1523"], ttl_hours=-1, state_path=self.state_path)
        self.assertEqual(self.decide(), "ask")


class DerivationTests(StateFixture):
    """AC5 (harmonic-forge#552, carried from #549): resolve a PR to its issue
    from the head branch and title when no `link_pr` record exists.

    Every fail-closed direction gets its own test, because the one way this
    feature could do harm is by widening authorization rather than by failing
    to help.
    """

    def setUp(self):
        super().setUp()
        ba.authorize(["F552"], state_path=self.state_path)
        self.command = ("gh pr merge 561 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/harmonic-forge "
                        "--squash")

    def decide(self):
        return ba.decide(self.command, state_path=self.state_path)

    def test_branch_and_title_agreeing_resolves_without_link_pr(self):
        self.carriers = ("l1/f552-consumption-correctness",
                         "fix(batch): consumption correctness (harmonic-forge#552)")
        self.assertEqual(self.decide()[0], "allow")

    def test_branch_alone_is_enough(self):
        """`feat/1754-...` — no prefix letter, so the PR's own repo supplies it."""
        ba.authorize(["H1754"], state_path=self.state_path)
        self.carriers = ("feat/1754-prompt-cache-parity", "no issue reference here")
        self.assertEqual(
            ba.decide("gh pr merge 1758 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse --squash",
                      state_path=self.state_path)[0], "allow")

    def test_a_cross_repo_title_reference_wins_over_the_prs_own_repo(self):
        """An hrse PR whose title names `(harmonic-forge#552)` derives F552.

        Real shape: hrse#1752's title is `... (harmonic-forge#521) (#1752)`.
        Reading the number without its slug would have produced H552 — an
        authorization for a different issue in a different repo.
        """
        self.carriers = ("l2/f552-hrse-wiring",
                         "feat(batch): hrse wiring (harmonic-forge#552)")
        self.assertEqual(
            ba.decide("gh pr merge 1799 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse --squash",
                      state_path=self.state_path)[0], "allow")

    def test_neither_carrier_parses_asks(self):
        self.carriers = ("scratch", "a title with no issue reference")
        self.assertEqual(self.decide()[0], "ask")

    def test_the_pr_could_not_be_read_asks(self):
        self.carriers = None
        self.assertEqual(self.decide()[0], "ask")

    def test_carriers_disagreeing_asks(self):
        """Disagreement is not a tie to be broken — it is evidence that at
        least one reading is wrong, and picking either would be a guess."""
        self.carriers = ("l1/f552-consumption-correctness",
                         "fix(batch): something else (harmonic-forge#549)")
        self.assertEqual(self.decide()[0], "ask")

    def test_a_derived_key_with_no_authorization_asks(self):
        """Derivation resolves the mapping; it does not create the grant."""
        self.carriers = ("l1/f999-never-authorized",
                         "chore: unrelated (harmonic-forge#999)")
        self.assertEqual(self.decide()[0], "ask")

    def test_a_derived_key_whose_grant_expired_asks(self):
        state = ba._load(self.state_path)
        state["F552"]["expires_at"] = (
            datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        ba._save(state, self.state_path)
        self.carriers = ("l1/f552-consumption-correctness",
                         "fix(batch): consumption correctness (harmonic-forge#552)")
        self.assertEqual(self.decide()[0], "ask")

    def test_an_unknown_prefix_letter_does_not_fall_back_to_the_prs_repo(self):
        """`z552` names no repo this module knows. Falling back to the PR's own
        repo would be the single way derivation could widen authorization."""
        self.carriers = ("l1/z552-unknown-prefix", "chore: unknown prefix")
        self.assertEqual(self.decide()[0], "ask")

    def test_the_prs_own_number_is_not_a_candidate(self):
        """`gh` appends `(#561)` to a squashed title. A PR is not an
        authorization for itself, and leaving it in would make every squashed
        title disagree with its own branch."""
        self.carriers = ("l1/f552-consumption-correctness",
                         "fix(batch): consumption correctness "
                         "(harmonic-forge#552) (#561)")
        self.assertEqual(self.decide()[0], "allow")

    def test_a_lane_segment_is_not_read_as_an_issue_number(self):
        """`l1/` and `l2/` prefix nearly every branch here. Reading `l1` as
        issue 1 would attach a grant to whatever `H1`/`F1` happened to hold."""
        self.assertEqual(
            ba._BRANCH_ISSUE.findall("l1/f552-consumption-correctness"),
            [("f", "552")])

    def test_link_pr_still_overrides_derivation(self):
        """AC5: `link_pr` remains the explicit record. A PR linked to one key
        must not be re-resolved to another by its branch name."""
        ba.authorize(["F549"], state_path=self.state_path)
        ba.link_pr("F549", "vitalharmony/harmonic-forge", 561,
                   state_path=self.state_path)
        self.carriers = ("l1/f552-consumption-correctness",
                         "fix(batch): consumption correctness (harmonic-forge#552)")
        self.assertEqual(self.decide()[0], "allow")
        consume_ok(self.command, self.state_path)
        state = ba._load(self.state_path)
        self.assertTrue(any(t.get("consumed") for t in state["F549"]["targets"]))
        self.assertFalse(any(t.get("consumed") for t in state["F552"]["targets"]))

    def test_a_derived_merge_is_consumable_and_records_the_mapping(self):
        """The slot carries no `pr_number` on this path. Reading it from the
        slot rather than the command would have left every derived merge
        permanently unconsumed."""
        self.carriers = ("l1/f552-consumption-correctness",
                         "fix(batch): consumption correctness (harmonic-forge#552)")
        self.assertEqual(consume_ok(self.command, self.state_path), ["F552"])
        merge = next(t for t in ba._load(self.state_path)["F552"]["targets"]
                     if t["action"] == "gh pr merge")
        self.assertTrue(merge["consumed"])
        self.assertEqual((merge["repo"], merge["pr_number"]),
                         ("vitalharmony/harmonic-forge", 561))


class CarrierCacheTests(unittest.TestCase):
    """The derivation lookup runs inside a PreToolUse hook, so it is cached.

    Every hook invocation is its own process, which is why the cache is on
    disk: an in-process one would never record a hit. These tests drive the
    REAL `_pr_carriers` (the StateFixture stub is deliberately not used) with
    `subprocess.run` faked, so what is under test is the caching, not `gh`.
    """

    def setUp(self):
        _fresh_hook_deadline(self)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self.tmpdir.name) / "pr-carriers.json"
        self.calls = []

    def tearDown(self):
        self.tmpdir.cleanup()

    def _run(self, returncode=0, stdout="l1/f552-x\nfix: x (harmonic-forge#552)\n"):
        def fake(args, **kwargs):
            self.calls.append(args)
            return type("R", (), {"returncode": returncode, "stdout": stdout})()
        return fake

    def test_a_second_lookup_does_not_re_hit_github(self):
        with mock.patch.object(ba.subprocess, "run", self._run()):
            first = ba._pr_carriers("vitalharmony/harmonic-forge", 561,
                                    cache_path=self.cache_path)
            second = ba._pr_carriers("vitalharmony/harmonic-forge", 561,
                                     cache_path=self.cache_path)
        self.assertEqual(first, ("l1/f552-x", "fix: x (harmonic-forge#552)"))
        self.assertEqual(second, first)
        self.assertEqual(len(self.calls), 1)

    def test_the_lookup_is_rest_not_graphql(self):
        """R-0083: `gh api repos/.../pulls/N` is REST. `gh pr view` answers the
        same question through GraphQL and is deliberately not used."""
        with mock.patch.object(ba.subprocess, "run", self._run()):
            ba._pr_carriers("vitalharmony/harmonic-forge", 561,
                            cache_path=self.cache_path)
        self.assertEqual(self.calls[0][:3], ["gh", "api",
                                             "repos/vitalharmony/harmonic-forge/pulls/561"])

    def test_a_different_pr_is_a_separate_entry(self):
        with mock.patch.object(ba.subprocess, "run", self._run()):
            ba._pr_carriers("vitalharmony/harmonic-forge", 561,
                            cache_path=self.cache_path)
            ba._pr_carriers("vitalharmony/harmonic-forge", 562,
                            cache_path=self.cache_path)
        self.assertEqual(len(self.calls), 2)

    def test_a_stale_entry_is_re_fetched(self):
        with mock.patch.object(ba.subprocess, "run", self._run()):
            ba._pr_carriers("vitalharmony/harmonic-forge", 561,
                            cache_path=self.cache_path)
            cache = json.loads(self.cache_path.read_text())
            cache["vitalharmony/harmonic-forge#561"]["at"] = (
                time.time() - ba.CARRIER_CACHE_TTL_SECONDS - 1)
            self.cache_path.write_text(json.dumps(cache))
            ba._pr_carriers("vitalharmony/harmonic-forge", 561,
                            cache_path=self.cache_path)
        self.assertEqual(len(self.calls), 2)

    def test_a_failed_lookup_is_not_cached(self):
        """Caching "unreadable" would turn one transient network failure into
        six hours of prompts."""
        with mock.patch.object(ba.subprocess, "run", self._run(returncode=1)):
            self.assertIsNone(ba._pr_carriers("vitalharmony/harmonic-forge", 561,
                                              cache_path=self.cache_path))
        self.assertFalse(self.cache_path.exists())

    def test_a_corrupt_cache_file_is_survived_not_raised(self):
        self.cache_path.write_text("{not json")
        with mock.patch.object(ba.subprocess, "run", self._run()):
            self.assertIsNotNone(ba._pr_carriers("vitalharmony/harmonic-forge", 561,
                                                 cache_path=self.cache_path))

    def test_the_cache_is_bounded(self):
        with mock.patch.object(ba.subprocess, "run", self._run()):
            for n in range(ba.CARRIER_CACHE_MAX + 25):
                ba._pr_carriers("vitalharmony/harmonic-forge", n,
                                cache_path=self.cache_path)
        self.assertLessEqual(len(json.loads(self.cache_path.read_text())),
                             ba.CARRIER_CACHE_MAX)

    def test_the_cache_path_follows_a_patched_state_path(self):
        """A path bound at import time would silently write the real cache
        from inside a test — the trap `_load`'s docstring names."""
        original = ba.STATE_PATH
        try:
            ba.STATE_PATH = Path(self.tmpdir.name) / "state.json"
            with mock.patch.object(ba.subprocess, "run", self._run()):
                ba._pr_carriers("vitalharmony/harmonic-forge", 561)
            self.assertTrue((Path(self.tmpdir.name) / ba.CARRIER_CACHE_NAME).exists())
        finally:
            ba.STATE_PATH = original


class PrecloseRegressionTests(StateFixture):
    """The defects the harmonic-forge#552 preclose panel found, each with the
    test whose absence let 90 green tests miss it.

    Every one of these was invisible to the suite as it stood: the panel's own
    finding, repeatedly, was not "this code is wrong" but "no test could tell."
    """

    def test_every_authorized_segment_of_a_bundled_command_is_consumed(self):
        """`merge A && merge B` is the normal shape of a BATCH run.

        `consume()` returned on the first success, so B landed while its slot
        still said the merge had never happened — a live grant any later
        command could spend, and (because `block_batch_stop.py` keys on the
        close target) a wedge on every turn-end for the rest of the 12h TTL.
        """
        ba.authorize(["F273", "F274"], state_path=self.state_path)
        ba.link_pr("F273", "vitalharmony/harmonic-forge", 273,
                   state_path=self.state_path)
        ba.link_pr("F274", "vitalharmony/harmonic-forge", 274,
                   state_path=self.state_path)
        command = ("gh pr merge 273 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/harmonic-forge --squash "
                   "&& gh pr merge 274 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/harmonic-forge --squash")
        self.assertEqual(sorted(consume_ok(command, self.state_path)),
                         ["F273", "F274"])
        state = ba._load(self.state_path)
        for key in ("F273", "F274"):
            merge = next(s for s in state[key]["targets"]
                         if s["action"] == "gh pr merge")
            self.assertTrue(merge["consumed"], f"{key} merged but not consumed")

    def test_a_merge_and_a_close_in_one_call_consumes_only_the_merge_half(self):
        """harmonic-forge#612: the close half of a bundled command is never
        authorized, so it is never consumed either -- only the merge half's
        own single target is spent."""
        ba.authorize(["F552"], state_path=self.state_path)
        ba.link_pr("F552", "vitalharmony/harmonic-forge", 561,
                   state_path=self.state_path)
        command = ("gh pr merge 561 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/harmonic-forge --squash "
                   "&& gh issue close 552 --repo vitalharmony/harmonic-forge")
        self.assertEqual(consume_ok(command, self.state_path), ["F552"])
        state = ba._load(self.state_path)
        self.assertTrue(all(s["consumed"] for s in state["F552"]["targets"]))

    def test_consume_takes_no_lock_for_an_unrelated_command(self):
        """`consume()` runs on EVERY Bash tool call. Taking the exclusive lock
        before classifying made every `ls` a contender for the 0.4s budget the
        real merges share."""
        lock_path = self.state_path.with_name(self.state_path.name + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        holder = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        fcntl.flock(holder, fcntl.LOCK_EX)
        try:
            start = time.monotonic()
            self.assertEqual(consume_ok("ls -la", self.state_path), [])
            self.assertLess(time.monotonic() - start, 0.2)
        finally:
            fcntl.flock(holder, fcntl.LOCK_UN)
            os.close(holder)

    def test_the_carrier_lookup_asks_for_the_field_rest_actually_returns(self):
        """`.headRefName` is the GraphQL / `gh pr view --json` spelling. Against
        this REST endpoint it resolves to null, and because the title still
        occupied line 2 the function returned `("", title)` rather than failing
        — so derivation was silently TITLE-ONLY and the carriers-disagree guard
        could never fire live. 90 tests were green over it, because the one test
        touching the real function asserted only `argv[:3]`.
        """
        calls = []

        def fake(args, **kwargs):
            calls.append(args)
            return type("R", (), {"returncode": 0, "stdout": "b\nt\n"})()

        # `self._real_carriers`, not `ba._pr_carriers` — StateFixture stubs the
        # latter, and driving the stub is exactly how the wrong field name
        # stayed invisible.
        with mock.patch.object(ba.subprocess, "run", fake):
            self._real_carriers("vitalharmony/hrse", 1753,
                                cache_path=self.state_path.with_name("c.json"))
        self.assertIn("--jq", calls[0])
        jq = calls[0][calls[0].index("--jq") + 1]
        self.assertIn(".head.ref", jq)
        self.assertNotIn("headRefName", jq)

    def test_a_title_that_merely_cites_an_issue_does_not_fulfil_it(self):
        """`fix(hooks): supersedes #549` on a branch with no number derived
        F549 and merged an unauthorized PR against F549's grant."""
        ba.authorize(["F549"], state_path=self.state_path)
        self.carriers = ("fix/batch-auth", "fix(hooks): supersedes #549")
        self.assertEqual(
            ba.decide("gh pr merge 900 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/harmonic-forge --squash",
                      state_path=self.state_path)[0], "ask")

    def test_the_documented_trailing_parenthetical_still_resolves(self):
        """The positive control: tightening the regex must not break the shape
        every PR in this house actually uses."""
        ba.authorize(["F544"], state_path=self.state_path)
        self.carriers = ("l1/f544-platform-skills-manifest",
                         "feat(platform): declare the platform skills HRSE2 "
                         "consumes, in a tracked manifest (harmonic-forge#544)")
        self.assertEqual(
            ba.decide("gh pr merge 1753 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse --squash",
                      state_path=self.state_path)[0], "allow")

    def test_derivation_never_crosses_the_account_boundary(self):
        """REPO_PREFIXES is a credential-isolation boundary, not a shorthand
        table. A PR in an unmapped repo on another account, branch
        `l2/h395-port`, derived H395 and merged with no prompt."""
        ba.authorize(["H395"], state_path=self.state_path)
        self.carriers = ("l2/h395-port", "chore: port the fix (hrse#395)")
        self.assertEqual(
            ba.decide("gh pr merge 7 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo kenekted/mve --squash",
                      state_path=self.state_path)[0], "ask")

    def test_a_corrected_title_takes_effect_within_the_cache_ttl(self):
        """Editing the title is the only remedy an author has when their PR
        derives to the wrong issue. A 6h TTL ignored the correction for 6h."""
        self.assertLessEqual(ba.CARRIER_CACHE_TTL_SECONDS, 900)


class RegistrationScopeTests(unittest.TestCase):
    """The gate and its consumer must share a scope (harmonic-forge#552
    preclose, refuters A/B/C — all three found it independently).

    `batch_gate.py` is registered in the USER settings, so `decide()` runs in
    every project. Registering the consumer per-project meant cymagraph-infra
    and openclaw-projects — both BATCH-eligible — gated but never consumed.
    """

    def setUp(self):
        _fresh_hook_deadline(self)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.path = Path(self.tmpdir.name) / "settings.json"

    def tearDown(self):
        self.tmpdir.cleanup()

    def _write(self, pre, post):
        self.path.write_text(json.dumps({"hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks":
                            [{"command": f"python3 {c}"} for c in pre]}],
            "PostToolUse": [{"matcher": "Bash", "hooks":
                             [{"command": f"python3 {c}"} for c in post]}],
        }}))

    def test_both_registered_is_ok(self):
        self._write(["batch_gate.py"], ["batch_consume.py"])
        self.assertTrue(ba.verify_registration(self.path)[0])

    def test_neither_registered_is_ok(self):
        self._write(["other.py"], ["other.py"])
        self.assertTrue(ba.verify_registration(self.path)[0])

    def test_a_gate_with_no_consumer_is_drift(self):
        """The shipped state before this fix. A merge is allowed and never
        marked spent, so a single-use close target becomes multi-use."""
        self._write(["batch_gate.py"], ["other.py"])
        ok, message = ba.verify_registration(self.path)
        self.assertFalse(ok)
        self.assertIn("batch_consume.py", message)

    def test_a_consumer_with_no_gate_is_drift(self):
        self._write(["other.py"], ["batch_consume.py"])
        ok, message = ba.verify_registration(self.path)
        self.assertFalse(ok)
        self.assertIn("batch_gate.py", message)

    def test_an_unreadable_settings_file_is_drift_not_a_pass(self):
        ok, _ = ba.verify_registration(self.path / "nope.json")
        self.assertFalse(ok)

    def test_the_live_user_settings_are_consistent(self):
        """The distribution step itself, asserted rather than described
        (R-0353: the authoring repo is not the shipping surface).

        SKIPPED where the operator's settings file does not exist, which on a
        CI runner is always. Written without that guard first, and CI caught it
        red — a new instance of exactly the class harmonic-forge#504 exists to
        prevent: a test that reads operator-local state, passes on the
        operator's machine, and cannot pass anywhere else. #504's own body
        names `~/.claude/settings.json` as the file that did it last time.

        The assertion is still worth making where it CAN be made: this is a
        machine-configuration property, not a property of the repo, so absence
        of the file is "not applicable", not "broken".
        """
        settings = Path.home() / ".claude" / "settings.json"
        if not settings.is_file():
            self.skipTest(f"no operator settings at {settings}")
        ok, message = ba.verify_registration()
        self.assertTrue(ok, message)


class PruneTests(StateFixture):
    """harmonic-forge#567 AC1/AC2/AC3: `_prune` runs only from `authorize()`/
    `top_up()`, inside their existing lock, and never removes a live entry."""

    def setUp(self):
        super().setUp()
        # harmonic-forge#826: pruned entries are archived; keep tests out of
        # the real archive under ~/.local/share.
        self._archive_tmp = tempfile.TemporaryDirectory()
        self.archive_root = Path(self._archive_tmp.name)
        (self.archive_root / ".hf-telemetry-test-root").write_text("t", encoding="utf-8")
        env = mock.patch.dict(os.environ, {"HARMONIC_FORGE_TELEMETRY_ARCHIVE": str(self.archive_root)})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._archive_tmp.cleanup)

    def _archived_keys(self) -> list[str]:
        import gzip
        keys = []
        for part in self.archive_root.rglob("batch-authorized/*.jsonl.gz"):
            with gzip.open(part, "rt", encoding="utf-8") as handle:
                keys.extend(json.loads(line)["record"]["key"] for line in handle if line.strip())
        return keys

    def test_a_pruned_entry_is_archived_before_removal(self):
        """harmonic-forge#826 AC2: the pruned entry exists in the archive."""
        ba.authorize(["F1"], state_path=self.state_path)
        self._expire("F1", hours_ago=ba.PRUNE_GRACE_HOURS + 1)
        ba.authorize(["F2"], state_path=self.state_path)
        self.assertNotIn("F1", ba._load(self.state_path))
        self.assertEqual(self._archived_keys(), ["F1"])

    def test_a_failed_archive_keeps_the_entry(self):
        """AC6: never lose an entry to a telemetry failure."""
        ba.authorize(["F1"], state_path=self.state_path)
        self._expire("F1", hours_ago=ba.PRUNE_GRACE_HOURS + 1)
        with mock.patch.object(ba, "_archive_pruned", return_value=0):
            ba.authorize(["F2"], state_path=self.state_path)
        self.assertIn("F1", ba._load(self.state_path))

    def test_archiving_keeps_the_lock_hold_under_budget(self):
        """harmonic-forge#826 R5: `_prune` runs inside `_locked_state` on every
        merge path. Archiving 60 stale entries adds under 50 ms to it."""
        import time
        now = datetime.now(timezone.utc)
        stale = (now - timedelta(hours=ba.PRUNE_GRACE_HOURS + 1)).isoformat()
        state = {f"F{i}": {"expires_at": stale, "targets": []} for i in range(60)}
        ba._archive_pruned([{"key": "F0", "expires_at": stale}])  # warm the memo
        with mock.patch.object(ba, "_entry_live", return_value=False):
            started = time.perf_counter()
            kept = ba._prune(state, now)
            elapsed = time.perf_counter() - started
        self.assertEqual(kept, {})
        self.assertLess(elapsed, 0.05)

    def _expire(self, key: str, hours_ago: float) -> None:
        state = ba._load(self.state_path)
        state[key]["expires_at"] = (
            datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
        ba._save(state, self.state_path)

    def test_a_live_entry_survives_pruning_via_authorize(self):
        """TC1 (partial): authorize() itself must never drop a live key."""
        ba.authorize(["F1"], state_path=self.state_path)
        ba.authorize(["F2"], state_path=self.state_path)
        state = ba._load(self.state_path)
        self.assertIn("F1", state)

    def test_a_live_entry_survives_pruning_via_top_up(self):
        """TC1: one live key, one expired key -- top_up() must keep the live
        one. The expired key here is inside the grace window, so it is kept
        too; the point under test is AC3, not the boundary."""
        ba.authorize(["F1"], state_path=self.state_path)
        ba.authorize(["F2"], state_path=self.state_path)
        self._expire("F2", hours_ago=1)
        ba.top_up(["F3"], state_path=self.state_path)
        state = ba._load(self.state_path)
        self.assertIn("F1", state)

    def test_an_entry_expired_within_the_grace_window_is_kept(self):
        ba.authorize(["F1"], state_path=self.state_path)
        self._expire("F1", hours_ago=1)
        ba.authorize(["F2"], state_path=self.state_path)
        state = ba._load(self.state_path)
        self.assertIn("F1", state)

    def test_an_entry_expired_past_the_grace_window_is_pruned(self):
        ba.authorize(["F1"], state_path=self.state_path)
        self._expire("F1", hours_ago=ba.PRUNE_GRACE_HOURS + 1)
        ba.authorize(["F2"], state_path=self.state_path)
        state = ba._load(self.state_path)
        self.assertNotIn("F1", state)
        self.assertIn("F2", state)

    def test_pruning_via_top_up_also_respects_the_grace_window(self):
        ba.authorize(["F1"], state_path=self.state_path)
        self._expire("F1", hours_ago=ba.PRUNE_GRACE_HOURS + 1)
        ba.top_up(["F2"], state_path=self.state_path)
        state = ba._load(self.state_path)
        self.assertNotIn("F1", state)

    def test_ac3_one_live_and_one_stale_expired_key_in_the_same_call(self):
        """AC3, exercised as the acceptance criterion literally states it:
        one live key and one expired key, in the SAME prune-triggering call
        -- the live key must survive and the stale one must be dropped.
        Preclose inspection found the other tests here each isolate the two
        cases into separate calls, so a mutated/deleted liveness guard in
        `_prune` would pass the whole suite undetected."""
        ba.authorize(["F1"], state_path=self.state_path)  # will stay live
        ba.authorize(["F2"], state_path=self.state_path)
        self._expire("F2", hours_ago=ba.PRUNE_GRACE_HOURS + 1)  # stale
        ba.authorize(["F3"], state_path=self.state_path)  # triggers the prune
        state = ba._load(self.state_path)
        self.assertIn("F1", state)
        self.assertNotIn("F2", state)
        self.assertIn("F3", state)

    def test_a_timezone_naive_expiry_does_not_crash_authorize(self):
        """Preclose inspection: a hand-written or legacy entry (the issue's
        own measurement found ten zero-target entries produced by scripted
        out-of-module writes) can carry a timezone-NAIVE `expires_at`, which
        parses but raised TypeError comparing against `now` (aware) --
        escaping uncaught from `_prune` inside `authorize()`'s lock, so a
        single such entry broke every subsequent `BATCH` grant until the
        file was hand-edited. `_entry_live` must treat this the same as any
        other unparseable-for-comparison shape: not live, not fatal."""
        state = ba._load(self.state_path)
        state["F1"] = {
            "expires_at": "2099-01-01T00:00:00",  # naive, far future
            "targets": [],
        }
        ba._save(state, self.state_path)
        # Must not raise.
        ba.authorize(["F2"], state_path=self.state_path)
        result = ba._load(self.state_path)
        self.assertIn("F2", result)

    def test_an_unparseable_expiry_is_kept_not_dropped(self):
        """_prune fails toward retention, the same fail-closed posture as the
        rest of this module -- it must never guess an entry is safe to drop."""
        state = {"F1": {"expires_at": "not-a-date", "targets": []}}
        pruned = ba._prune(state, datetime.now(timezone.utc))
        self.assertIn("F1", pruned)

    def test_the_expired_diagnostic_still_fires_within_the_grace_window(self):
        """TC3: pruning must not make a recently-expired key look never
        authorized -- the EXPIRED diagnostic is the whole reason AC1 forbids
        zero retention."""
        ba.authorize(["H9"], actions=["gh pr merge"], ttl_hours=-1,
                     state_path=self.state_path)
        ba.link_pr("H9", "vitalharmony/hrse", 9, state_path=self.state_path)
        # authorize() prunes BEFORE writing the new entry, so an entry that
        # expires the instant it's created (ttl_hours=-1) is never a
        # candidate for its own creating call's prune.
        state = ba._load(self.state_path)
        self.assertIn("H9", state)
        reason, message = ba.decide(
            "gh pr merge 9 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse", state_path=self.state_path)
        self.assertEqual(reason, "ask")
        self.assertIn("EXPIRED", message)


class RevokeTests(StateFixture):
    """harmonic-forge#567 AC4/AC5/AC6."""

    def test_revoke_marks_rather_than_deletes(self):
        """AC4: entry present, targets marked consumed with a revocation
        marker distinguishable from a real consumption."""
        ba.authorize(["F1"], state_path=self.state_path)
        changed = ba.revoke(["F1"], state_path=self.state_path)
        self.assertEqual(changed, ["F1"])
        state = ba._load(self.state_path)
        self.assertIn("F1", state)
        for target in state["F1"]["targets"]:
            self.assertTrue(target["consumed"])
            self.assertTrue(target["consumed_by"].startswith("revoked-"))

    def test_revoke_is_case_insensitive(self):
        ba.authorize(["F1"], state_path=self.state_path)
        changed = ba.revoke(["f1"], state_path=self.state_path)
        self.assertEqual(changed, ["F1"])

    def test_revoke_on_an_already_consumed_key_is_a_noop(self):
        """AC5: standing down a batch that mostly landed is the normal case."""
        ba.authorize(["F1"], state_path=self.state_path)
        ba.link_pr("F1", "vitalharmony/harmonic-forge", 1, state_path=self.state_path)
        consumed_one("gh pr merge 1 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/harmonic-forge",
                      self.state_path)
        before = ba._load(self.state_path)
        changed = ba.revoke(["F1"], state_path=self.state_path)
        after = ba._load(self.state_path)
        self.assertEqual(changed, [])
        self.assertEqual(before, after)

    def test_revoke_on_a_nonexistent_key_does_not_create_one(self):
        """TC6."""
        changed = ba.revoke(["F999"], state_path=self.state_path)
        self.assertEqual(changed, [])
        state = ba._load(self.state_path)
        self.assertNotIn("F999", state)

    def test_a_revoked_target_then_asks_on_a_linked_merge(self):
        """TC7: a `gh pr merge` that previously matched a now-revoked key
        must return ask -- stubbed off the network path per TC7's caveat, so
        this is exercised through the `link_pr` mapping, not derivation."""
        ba.authorize(["F1"], state_path=self.state_path)
        ba.link_pr("F1", "vitalharmony/harmonic-forge", 42, state_path=self.state_path)
        ba.revoke(["F1"], state_path=self.state_path)
        reason, _ = ba.decide(
            "gh pr merge 42 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/harmonic-forge",
            state_path=self.state_path)
        self.assertEqual(reason, "ask")

    def test_a_revoked_markers_survives_an_unrelated_authorize(self):
        """AC6: the marker must still be readable after a subsequent
        unrelated write, for as long as AC1's grace window retains it."""
        ba.authorize(["F1"], state_path=self.state_path)
        ba.revoke(["F1"], state_path=self.state_path)
        ba.authorize(["F2"], state_path=self.state_path)
        state = ba._load(self.state_path)
        self.assertIn("F1", state)
        for target in state["F1"]["targets"]:
            self.assertTrue(target["consumed_by"].startswith("revoked-"))

    def test_cli_exposes_revoke(self):
        import contextlib
        import io

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            with self.assertRaises(SystemExit):
                with mock.patch("sys.argv", ["batch_auth.py", "--help"]):
                    ba._cli()
        self.assertIn("revoke", buffer.getvalue())


class TtyGateCliTests(StateFixture):
    """harmonic-forge#589, part (b) -- `authorize`/`top-up`'s CLI dispatch
    refuses to run unless stdin is a real TTY. An agent's Bash tool call has
    no TTY on stdin regardless of what `CLAUDE_CODE_ENTRYPOINT` reports for
    the session.

    **Corrected framing (F589 ruling, round 3):** this is a second, separate
    mint path with no text-parsing surface at all -- it does NOT close the
    entrypoint allowlist's own residual gap on `expand_lane_shorthand.py`'s
    prompt-triggered mint, which stays exactly as live and exactly as
    exposed as before. Both provenance checks in this module are accident
    prevention against injected text reaching a prompt path, not a security
    boundary against a hostile or confused agent -- that requires a separate,
    operator-gated identity, tracked as its own follow-up rather than
    fabricated out of either of these checks.

    `ba.STATE_PATH` is patched (not just `state_path=`) because `_cli()`'s
    dispatch to `authorize()`/`top_up()` passes no `state_path` at all -- it
    always writes through the module-global default. Leaving it unpatched
    would make a refused-mint test pass by accident and a genuinely-minted
    one write to the operator's real state file.
    """

    def setUp(self):
        super().setUp()
        self._real_state_path = ba.STATE_PATH
        ba.STATE_PATH = self.state_path

    def tearDown(self):
        ba.STATE_PATH = self._real_state_path
        super().tearDown()

    def _run_cli(self, argv, isatty):
        import contextlib
        import io

        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.argv", ["batch_auth.py", *argv]), \
             mock.patch("os.isatty", return_value=isatty), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                ba._cli()
        return ctx.exception.code, out.getvalue(), err.getvalue()

    def test_authorize_without_a_tty_is_refused_and_mints_nothing(self):
        code, out, err = self._run_cli(["authorize", "F999"], isatty=False)
        self.assertEqual(code, 1)
        self.assertIn("not a TTY", err)
        self.assertNotIn("F999", ba._load(self.state_path))

    def test_authorize_with_a_real_tty_proceeds_normally(self):
        with mock.patch("sys.argv", ["batch_auth.py", "authorize", "F999"]), \
             mock.patch("os.isatty", return_value=True):
            ba._cli()  # exits normally (argparse success path, no SystemExit)
        self.assertIn("F999", ba._load(self.state_path))

    def test_top_up_without_a_tty_is_refused_and_mints_nothing(self):
        """top_up() mints identically to authorize() for a key with no live
        entry -- an ungated `top-up` would be a one-flag bypass of the gate
        just added to `authorize`."""
        code, out, err = self._run_cli(["top-up", "F999"], isatty=False)
        self.assertEqual(code, 1)
        self.assertIn("not a TTY", err)
        self.assertNotIn("F999", ba._load(self.state_path))

    def test_top_up_without_a_tty_is_refused_even_when_extending_a_live_key(self):
        """The gate fires before top_up() can even check whether the key is
        already live -- refusal must not depend on what the state file
        currently holds."""
        ba.authorize(["F1"], state_path=self.state_path)
        before = ba._load(self.state_path)["F1"]["expires_at"]
        code, out, err = self._run_cli(["top-up", "F1"], isatty=False)
        self.assertEqual(code, 1)
        after = ba._load(self.state_path)["F1"]["expires_at"]
        self.assertEqual(before, after, "a refused top-up must not extend anything")

    def test_top_up_with_a_real_tty_proceeds_normally(self):
        with mock.patch("sys.argv", ["batch_auth.py", "top-up", "F999"]), \
             mock.patch("os.isatty", return_value=True):
            ba._cli()
        self.assertIn("F999", ba._load(self.state_path))

    def test_revoke_is_not_gated(self):
        """revoke() never mints -- it only marks existing targets consumed --
        so it must remain usable without a TTY (an agent standing down a
        batch on the operator's explicit instruction is the normal case)."""
        ba.authorize(["F1"], state_path=self.state_path)
        with mock.patch("sys.argv", ["batch_auth.py", "revoke", "F1"]), \
             mock.patch("os.isatty", return_value=False):
            ba._cli()  # must not raise SystemExit(1) from the TTY gate
        state = ba._load(self.state_path)
        self.assertTrue(all(t["consumed"] for t in state["F1"]["targets"]))

    def test_authorize_refusal_message_names_the_chat_alternative(self):
        """The operator's own complaint on the incident that filed the
        parent issue was not knowing what to do next -- the refusal must
        say what path IS available for an agent-driven session."""
        _, _, err = self._run_cli(["authorize", "F999"], isatty=False)
        self.assertIn("BATCH", err)

    def test_link_pr_without_a_tty_is_refused_and_binds_nothing(self):
        """F611: link_pr() binds a live grant to an arbitrary (repo,
        pr_number) pair with no relation check between the two -- the
        tool's own _diagnose() text used to instruct a session to run this
        exact command. Gated identically to authorize/top-up."""
        ba.authorize(["F1"], actions=["gh pr merge"], state_path=self.state_path)
        code, out, err = self._run_cli(
            ["link-pr", "F1", "--repo", "o/a", "--pr", "9"], isatty=False)
        self.assertEqual(code, 1)
        self.assertIn("not a TTY", err)
        target = ba._load(self.state_path)["F1"]["targets"][0]
        self.assertIsNone(target["pr_number"])
        self.assertIsNone(target["repo"])

    def test_link_pr_with_a_real_tty_proceeds_normally(self):
        ba.authorize(["F1"], actions=["gh pr merge"], state_path=self.state_path)
        with mock.patch("sys.argv",
                         ["batch_auth.py", "link-pr", "F1", "--repo", "o/a", "--pr", "9"]), \
             mock.patch("os.isatty", return_value=True):
            ba._cli()
        target = ba._load(self.state_path)["F1"]["targets"][0]
        self.assertEqual(target["pr_number"], 9)
        self.assertEqual(target["repo"], "o/a")


class MixedCaseRepoTests(unittest.TestCase):
    """harmonic-forge#800: LeasePAL-ML is the first onboarded repo with a
    mixed-case GitHub owner. `REPO_PREFIXES` keys are lowercased
    (`manifest.normalize_repo`), but a repo string arriving from a CLI flag
    or `git remote`/`gh pr` output keeps its real casing -- an exact-match
    lookup against the lowercased table falsely denied the P prefix for the
    real, correctly-cased slug."""

    def test_issue_key_resolves_a_mixed_case_repo(self):
        if "leasepal-ml/leasepal-app-prototype" not in ba.REPO_PREFIXES:
            self.skipTest("leasepal not present in this manifest")
        self.assertEqual(
            ba.issue_key("LeasePAL-ML/LeasePAL-App-Prototype", 3), "P3")

    def test_derived_merge_match_recognizes_a_mixed_case_repo(self):
        if "leasepal-ml/leasepal-app-prototype" not in ba.REPO_PREFIXES:
            self.skipTest("leasepal not present in this manifest")
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            ba.authorize(["P3"], state_path=state_path)
            state = ba._load(state_path)
            with mock.patch.object(ba, "derive_issue_key", return_value="P3"):
                match = ba._derived_merge_match(
                    "LeasePAL-ML/LeasePAL-App-Prototype", 3, state)
            self.assertIsNotNone(match)



class ImcLifecycleTests(unittest.TestCase):
    """harmonic-forge#1124 AC2/AC4/AC5 (hook half). Every path is a temp dir:
    `imc_waiver.IMC_STATE_DIR` and `ba.STATE_PATH` are patched."""

    def setUp(self):
        _fresh_hook_deadline(self)
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
        import imc_waiver
        import batch_consume
        self.imc, self.consume_hook = imc_waiver, batch_consume
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        root = Path(self.tmpdir.name)
        self.state_path = root / "batch-authorized.json"
        self.store = root / "imc"
        self.store.mkdir()
        archive_root = root / "telemetry"
        archive_root.mkdir()
        (archive_root / ".hf-telemetry-test-root").write_text("t", encoding="utf-8")
        for patcher in (mock.patch.object(imc_waiver, "IMC_STATE_DIR", self.store),
                        mock.patch.object(ba, "STATE_PATH", self.state_path),
                        mock.patch.object(ba, "_pr_carriers", lambda repo, number: None),
                        mock.patch.dict(os.environ, {"HARMONIC_FORGE_TELEMETRY_ARCHIVE":
                                                     str(archive_root)})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.now = datetime.now(timezone.utc)

    def files(self, key="F900", granted=None, receipt=True, where=None):
        where = where or self.store
        where.mkdir(parents=True, exist_ok=True)
        (where / f"{key}.json").write_text(json.dumps(
            {"key": key, "granted_at": self.imc._iso(granted or self.now)}))
        if receipt:
            (where / f"{key}.waiver.json").write_text(json.dumps(
                {"key": key, "status": "recorded"}))

    def run_hook(self, command, cwd=None):
        body = {"tool_name": "Bash", "tool_input": {"command": command}}
        if cwd is not None:
            body["cwd"] = str(cwd)
        payload = json.dumps(body)
        err = __import__("io").StringIO()
        with mock.patch("sys.stdin", __import__("io").StringIO(payload)), \
                mock.patch("sys.stderr", err):
            self.consume_hook.main()
        return err.getvalue()

    def live(self, key="F900"):
        return (self.store / f"{key}.waiver.json").exists()

    def test_close_payload_retires_receipt(self):
        for command in ("gh issue close 900 --repo vitalharmony/harmonic-forge",
                        "gh api repos/vitalharmony/harmonic-forge/issues/900 -X PATCH "
                        "-f state=closed"):
            with self.subTest(command=command):
                self.files()
                with mock.patch.object(ba, "action_landed", return_value=True) as landed:
                    self.run_hook(command)
                landed.assert_called_with("close", "vitalharmony/harmonic-forge", 900)
                self.assertFalse(self.live())
                self.assertFalse((self.store / "F900.json").exists())
                self.assertTrue(list((self.store / "archive").glob("F900.waiver.*.json")))

    def test_ordinary_close_costs_no_api_call(self):
        with mock.patch.object(ba, "action_landed") as landed:
            self.run_hook("gh issue close 901 --repo vitalharmony/harmonic-forge")
        landed.assert_not_called()

    def test_failed_close_retires_nothing(self):
        for answer in (False, None):
            with self.subTest(answer=answer):
                self.files()
                with mock.patch.object(ba, "action_landed", return_value=answer):
                    self.run_hook("gh issue close 900 --repo vitalharmony/harmonic-forge")
                self.assertTrue(self.live())

    def test_retire_error_never_fails_hook(self):
        self.files()
        with mock.patch.object(ba, "action_landed", return_value=True), \
                mock.patch.object(self.imc, "retire", side_effect=RuntimeError("boom")):
            err = self.run_hook("gh issue close 900 --repo vitalharmony/harmonic-forge")
        lines = [line for line in err.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, err)
        self.assertIn("F900", lines[0])
        self.assertTrue(self.live())

    def test_prune_keeps_hook_record_with_receipt(self):
        self.files(granted=self.now - timedelta(hours=13))
        ba.prune_now(state_path=self.state_path)
        self.assertTrue((self.store / "F900.json").exists())
        self.assertTrue(self.live())

    def test_prune_leaves_expired_orphan_hook_record_in_place(self):
        """AC4 as amended (sticky-wicket REFORGE): nothing moves a hook
        record; an expired one is inert through `live_hook_record()`."""
        for prune in (lambda: ba.authorize(["F1"], state_path=self.state_path),
                      lambda: ba.top_up(["F1"], state_path=self.state_path),
                      lambda: ba.prune_now(state_path=self.state_path)):
            with self.subTest(prune=prune):
                self.files("F901", granted=self.now - timedelta(hours=13), receipt=False)
                prune()
                self.assertTrue((self.store / "F901.json").exists())
                self.assertFalse((self.store / "archive").exists())
                self.assertIsNone(self.imc.live_hook_record("F901"))

    def checkout(self, name, origin):
        path = Path(self.tmpdir.name) / name
        path.mkdir()
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        if origin:
            subprocess.run(["git", "-C", str(path), "remote", "add", "origin", origin],
                           check=True)
        return path

    def test_bare_close_resolves_repo_from_vitalharmony_cwd(self):
        for index, origin in enumerate(("git@github.com:vitalharmony/harmonic-forge.git",
                                        "https://github.com/vitalharmony/harmonic-forge")):
            with self.subTest(origin=origin):
                forge = self.checkout(f"forge-{index}", origin)
                self.files()
                with mock.patch.object(ba, "action_landed", return_value=True) as landed:
                    self.run_hook("gh issue close 900", cwd=forge)
                landed.assert_called_with("close", "vitalharmony/harmonic-forge", 900)
                self.assertFalse(self.live())

    def test_bare_close_from_other_or_unresolvable_cwd_retires_nothing(self):
        cwds = {"other": self.checkout("other", "git@github.com:someone/harmonic-forge.git"),
                "no-origin": self.checkout("bare", None),
                "not-git": Path(self.tmpdir.name)}
        for label, cwd in list(cwds.items()) + [("no-cwd", None)]:
            with self.subTest(cwd=label):
                self.files()
                with mock.patch.object(ba, "action_landed", return_value=True) as landed:
                    self.run_hook("gh issue close 900", cwd=cwd)
                landed.assert_not_called()
                self.assertTrue(self.live())

    def test_short_repo_flag_is_never_guessed_from_cwd(self):
        forge = self.checkout("forge", "git@github.com:vitalharmony/harmonic-forge.git")
        self.files()
        with mock.patch.object(ba, "action_landed", return_value=True) as landed:
            self.run_hook("gh issue close -R vitalharmony/hrse 900", cwd=forge)
        landed.assert_not_called()
        self.assertTrue(self.live())

    def test_authorize_never_touches_real_imc_dir(self):
        sentinel = Path(self.tmpdir.name) / "sentinel"
        self.files("F903", granted=self.now - timedelta(hours=13), receipt=False,
                   where=sentinel)
        other = Path(self.tmpdir.name) / "elsewhere" / "batch-authorized.json"
        other.parent.mkdir()
        with mock.patch.object(self.imc, "IMC_STATE_DIR", sentinel):
            ba.authorize(["F1"], state_path=other)
        self.assertTrue((sentinel / "F903.json").exists())
        self.assertFalse((sentinel / "archive").exists())

    def test_entry_8_days_expired_pruned_without_batch_line(self):
        ba.authorize(["F10", "F11"], state_path=self.state_path)
        state = ba._load(self.state_path)
        state["F10"]["expires_at"] = (self.now - timedelta(days=8)).isoformat()
        state["F11"]["expires_at"] = (self.now - timedelta(days=6)).isoformat()
        ba._save(state, self.state_path)
        with mock.patch.object(ba, "action_landed", return_value=False):
            self.run_hook("gh pr merge 5 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/harmonic-forge --squash")
        state = ba._load(self.state_path)
        self.assertNotIn("F10", state)
        self.assertIn("F11", state)




class RepoFlagAnywhereTests(unittest.TestCase):
    """harmonic-forge#1339: a repo or host flag before or inside the
    subcommand no longer hides `gh issue close` / `gh pr merge` from
    classification. Merges in these spellings ask (F1178: only the one
    canonical form binds); they are never silent."""

    CLOSE_FORMS = ("gh -R o/r issue close 5", "gh issue -R o/r close 5",
                   "gh --repo o/r issue close 5", "gh --repo=o/r issue close 5",
                   "gh -Ro/r issue close 5")

    def test_repo_flag_before_issue_close_asks(self):
        for cmd in self.CLOSE_FORMS:
            with self.subTest(cmd=cmd):
                self.assertEqual(ba.decide(cmd)[0], "ask")

    def test_hostname_before_issue_close_asks(self):
        self.assertEqual(ba.decide("gh --hostname h issue close 5")[0], "ask")

    def test_repo_flag_before_pr_merge_is_classified(self):
        # harmonic-forge#1497: gh_argv_adapters_corpus.json@920a90e `batch` rows
        # 'gh -R o/r pr merge 5' and 'gh --repo o/r pr merge 5', classified
        # intended by F1496's differential: a flag before the root is
        # undecided: no merge this reader can name, and `decide()` asks
        # (sticky-wicket PATCH, issuecomment-7182907859).
        for cmd, want in (("gh -R o/r pr merge 5", None), ("gh pr -R o/r merge 5", ("o/r", 5)),
                          ("gh --repo o/r pr merge 5", None)):
            with self.subTest(cmd=cmd):
                self.assertEqual(ba.classify_pr_merge(cmd.split()), want)
                self.assertEqual(ba.decide(cmd)[0], "ask")

    def test_batched_merge_with_leading_repo_flag_asks(self):
        """AC2 as amended by F1178: a leading-flag merge is classified to its
        target (so a grant can be matched and named), and it asks rather than
        binding, because it is not the one canonical form."""
        cmd = "gh -R vitalharmony/hrse pr merge 1202 --match-head-commit " + "f" * 40
        # harmonic-forge#1497: gh_argv_adapters_corpus.json@920a90e `batch` row (this
        # command), classified intended by F1496's differential: undecided, so no
        # merge this reader can name; `decide()` alone asks on it.
        self.assertIsNone(ba.classify_pr_merge(cmd.split()))
        self.assertEqual(ba.decide(cmd)[0], "ask")

    def test_repo_flag_before_a_read_path_is_no_decision(self):
        # harmonic-forge#1605: a leading repo flag before an issue/pr read path is
        # classified as the read (was undecided and asked, harmonic-forge#1497), so
        # BATCH makes no decision on it; a leading-flag close or merge still asks.
        for cmd in ("gh -R o/r issue view 5", "gh -R o/r pr list", "gh --repo o/r pr checks 5"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(ba.decide(cmd))
        self.assertEqual(ba.decide("gh -R o/r issue close 5")[0], "ask")

    def test_repo_value_is_never_the_issue_number(self):
        # harmonic-forge#1497: gh_argv_adapters_corpus.json@920a90e `batch` row
        # 'gh issue close --repo 5 7', classified intended by F1496's differential:
        # unparseable, so neither the value nor 7 is the number.
        self.assertEqual(ba.classify_issue_close("gh issue close --repo 5 7".split()), (None, None))

    def test_short_repo_flag_resolves_repo(self):
        # harmonic-forge#1497: gh_argv_adapters_corpus.json@920a90e `batch` rows
        # 'gh -R o/r issue close 5' and 'gh -Ro/r issue close 5', classified
        # intended by F1496's differential: a flag before the root is undecided,
        # so no close this reader can name; `decide()` alone asks on it.
        self.assertIsNone(ba.classify_issue_close("gh -R o/r issue close 5".split()))
        self.assertIsNone(ba.classify_issue_close("gh -Ro/r issue close 5".split()))
        self.assertEqual(ba.decide("gh -R o/r issue close 5")[0], "ask")

    def test_non_canonical_repo_spellings_bind_no_repo(self):
        """harmonic-forge#1339 reforge: a repo token where another flag's value
        belongs, a repeated repo flag, or an `=` form binds no repo."""
        merge = ba.classify_pr_merge("gh pr merge 5 --body -Rvitalharmony/hrse --repo o/r".split())
        self.assertIsNone(merge[0])
        # harmonic-forge#1497: a flag before the root is undecided, so no target at all.
        self.assertIsNone(ba.classify_issue_close("gh -R a/b -R c/d issue close 5".split()))
        self.assertIsNone(ba.classify_issue_close("gh issue close 5 -R=o/r".split())[0])
        runner = lambda *a, **k: self.fail("cwd must not be read")  # noqa: E731
        for cmd in ("gh -R vitalharmony/a -R vitalharmony/b issue close 5",
                    "gh issue close 5 -R=vitalharmony/hrse"):
            with self.subTest(cmd=cmd):
                self.assertEqual(ba.closed_keys(cmd, cwd="/tmp", runner=runner), [])

    def test_advisory_repo_target_has_no_flag_grammar(self):
        """harmonic-forge#1339 operator ruling: canonical CLI or bare REST path
        resolves; any other repo/host flag is AMBIGUOUS; none at all is None."""
        sha = "a" * 40
        cases = (("gh pr merge 5 --repo o/r --squash --match-head-commit " + sha, "o/r"),
                 ("gh api repos/o/r/issues/5 -X PATCH -f state=closed", "o/r"),
                 ("gh pr merge 5 -r -R other/repo", ba.AMBIGUOUS),
                 ("gh api repos/vitalharmony/hrse/issues/5 -X PATCH -f state=closed "
                  "--template -Rvitalharmony/harmonic-forge", ba.AMBIGUOUS),
                 # harmonic-forge#1497: the adapter cannot decide these two (another
                 # host; a flag before the root), so no reader names a target;
                 # `decide()` asks and F1499's preclose hook denies them.
                 ("gh api repos/o/r/issues/5 -X PATCH -f state=closed --hostname h", None),
                 ("gh issue close 5 --repo o/r --comment x", ba.AMBIGUOUS),
                 ("gh pr merge 7 --body -Rx --repo o/r", ba.AMBIGUOUS),
                 ("gh -R a/b issue close 5 --repo c/d", None),
                 ("gh issue close 5 --comment x", None))
        for cmd, want in cases:
            with self.subTest(cmd=cmd):
                self.assertEqual(ba._advisory_repo_target(cmd.split()), want)

    def test_closed_keys_skips_ambiguous_close_without_reading_cwd(self):
        runner = lambda *a, **k: self.fail("cwd must not be read")  # noqa: E731
        # harmonic-forge#1381: `--reason completed` is a closed shape now, so it
        # resolves (asserted below) instead of being skipped as ambiguous.
        self.assertEqual(ba.closed_keys("gh issue close 5 --repo vitalharmony/hrse --reason completed",
                                        cwd="/tmp", runner=runner),
                         [("H5", "vitalharmony/hrse", 5)])
        for cmd in ("gh issue close 5 --repo vitalharmony/hrse --comment x",
                    "gh issue close 5 --repo vitalharmony/hrse --reason bogus",
                    "gh api repos/vitalharmony/hrse/issues/5 -X PATCH -f state=closed "
                    "--template -Rvitalharmony/harmonic-forge"):
            with self.subTest(cmd=cmd):
                seen = []
                real = ba.issue_key
                with mock.patch.object(ba, "issue_key",
                                       side_effect=lambda r, n: seen.append(r) or real(r, n)):
                    self.assertEqual(ba.closed_keys(cmd, cwd="/tmp", runner=runner), [])
                # Fails if closed_keys' explicit AMBIGUOUS skip is removed: the
                # sentinel would then reach issue_key.
                self.assertNotIn(ba.AMBIGUOUS, seen)
        self.assertEqual(
            ba.closed_keys("gh api repos/vitalharmony/hrse/issues/5 -X PATCH -f state=closed",
                           cwd="/tmp", runner=runner),
            [("H5", "vitalharmony/hrse", 5)])

    def test_canonical_merge_still_resolves_repo(self):
        cmd = "gh pr merge 7 --repo o/r --squash --delete-branch --match-head-commit " + "a" * 40
        self.assertEqual(ba.classify_pr_merge(cmd.split()), ("o/r", 7))
        self.assertEqual(ba.classify_issue_close("gh issue close 5 --repo o/r".split()), ("o/r", "5"))

    def test_leading_flag_close_never_guesses_repo_from_cwd(self):
        calls = []
        runner = lambda *a, **k: calls.append(a) or None  # noqa: E731
        for cmd in ("gh --hostname h issue close 5", "gh issue --hostname h close 5"):
            with self.subTest(cmd=cmd):
                self.assertEqual(ba.closed_keys(cmd, cwd="/tmp", runner=runner), [])
        self.assertEqual(calls, [])


class GhArgvAdoptionTests(StateFixture):
    """harmonic-forge#1497: kind and number come from gh_argv through
    gh_argv_adapters; a call it cannot decide asks, never passes."""

    def setUp(self):
        super().setUp()
        ba.authorize(["H395"], state_path=self.state_path)
        ba.link_pr("H395", "vitalharmony/hrse", 1202, state_path=self.state_path)

    def test_an_unexpanded_close_target_asks(self):
        cmd = "gh issue close $N --repo vitalharmony/hrse"
        self.assertEqual(ba.classify_issue_close(shlex.split(cmd)), (None, None))
        self.assertEqual(ba.decide(cmd, state_path=self.state_path)[0], "ask")

    def test_a_close_or_merge_the_old_reader_missed_asks(self):
        close = "gh api repos/vitalharmony/hrse/issues/5 -X PATCH --raw-field=state=closed"
        self.assertEqual(ba.classify_issue_close(close.split()), ("vitalharmony/hrse", "5"))
        self.assertEqual(ba.decide(close, state_path=self.state_path), ("ask", ba.ASK_ISSUE_CLOSE))
        merge = "gh api -iXPUT repos/vitalharmony/hrse/pulls/1202/merge"
        self.assertEqual(ba.classify_pr_merge(merge.split()), ("vitalharmony/hrse", 1202))
        self.assertEqual(ba.decide(merge, state_path=self.state_path)[0], "ask")

    def test_a_swallowed_method_flag_is_undecided_and_asks(self):
        """AC4: a flag-table drift (`-X` read as `-H`'s value) never reads not-a-close.
        The readers name no target for it (main's None contract); `decide()` asks."""
        cmd = "gh api repos/vitalharmony/hrse/pulls/1202/merge -H -X PUT"
        self.assertIsNone(ba.classify_pr_merge(cmd.split()))
        self.assertIsNone(ba.classify_issue_close(cmd.split()))
        self.assertTrue(ba.undecided(cmd.split()))
        result = ba.decide(cmd, state_path=self.state_path)
        self.assertEqual(result[0], "ask")
        self.assertIn("Cannot prove", result[1])

    def test_a_leading_repo_flag_merge_never_allows_on_a_grant(self):
        cmd = f"gh -R vitalharmony/hrse pr merge 1202 --match-head-commit {JUDGED}"
        result = ba.decide(cmd, state_path=self.state_path)
        self.assertEqual(result[0], "ask")
        self.assertIn("Cannot prove", result[1])
        self.assertNotIn(ba.ASK_ISSUE_CLOSE, result[1])

    def test_an_undecided_literal_gh_call_asks_only_in_decide(self):
        """Sticky-wicket PATCH (issuecomment-7182907859) step 8: an undecided
        literal gh call asks in `decide()`; every other reader sees None; a
        non-gh command that mentions gh gets None from `decide()`."""
        for cmd in ("gh triage-done 12 --repo o/r", "gh -R o/r pr merge 5", "gh -R o/r issue close 5"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(ba.classify_pr_merge(cmd.split()))
                self.assertIsNone(ba.classify_issue_close(cmd.split()))
                self.assertIsNone(ba._advisory_repo_target(cmd.split()))
                result = ba.decide(cmd, state_path=self.state_path)
                self.assertEqual(result[0], "ask")
                self.assertIn("Cannot prove", result[1])
        self.assertIsNone(ba.decide("echo gh triage-done 12", state_path=self.state_path))

    def test_every_gated_rest_issue_patch_is_a_close_and_asks(self):
        """TC3 (sticky-wicket round 2, issuecomment-7184370067, survivor (a)): a
        gated REST issue PATCH is a close whatever its `state` value, a reopen
        and a shell-expanded value included, as the F1447 shim gates it. Main's
        literal `state=closed` predicate read each of these as not-a-close."""
        for cmd in ("gh api repos/vitalharmony/hrse/issues/5 -X PATCH -f state=open",
                    "gh api repos/vitalharmony/hrse/issues/5 -X PATCH --raw-field=state=open",
                    "gh api repos/vitalharmony/hrse/issues/5 -X PATCH -f state=$S",
                    "gh api repos/vitalharmony/hrse/issues/5 -X PATCH -f state=$'closed'",
                    'gh api repos/vitalharmony/hrse/issues/5 -X PATCH -f "state=${S}"',
                    "gh api repos/vitalharmony/hrse/issues/5 -X PATCH -f state=clos?d",
                    "gh api repos/vitalharmony/hrse/issues/5 -X PATCH --input body.json",
                    "gh api repos/vitalharmony/hrse/issues/5 -X PATCH -F state=@s.txt"):
            with self.subTest(cmd=cmd):
                self.assertEqual(ba.classify_issue_close(shlex.split(cmd)), ("vitalharmony/hrse", "5"))
                self.assertEqual(ba.decide(cmd, state_path=self.state_path), ("ask", ba.ASK_ISSUE_CLOSE))

    def test_a_url_target_with_a_matching_repo_flag_names_no_number(self):
        """Survivor (b): a CLI number counts only when gh_argv's parsed
        positional is a bare number (main's rule, read from the parser), so a
        URL target plus `--repo`/`-R` is `(None, None)` as on main and the phase
        hook's URL fallback names it; pflag, not a token scan, picks the
        positional, so a flag value never supplies it."""
        for flag in ("--repo", "-R"):
            with self.subTest(flag=flag):
                self.assertEqual(ba.classify_issue_close(
                    f"gh issue close https://github.com/vitalharmony/hrse/issues/12 {flag} vitalharmony/hrse".split()),
                    (None, None))
                self.assertEqual(ba.classify_pr_merge(
                    f"gh pr merge https://github.com/vitalharmony/hrse/pull/12 {flag} vitalharmony/hrse".split()),
                    (None, None))
        # The number is the parsed positional, never the `-c` value; the repo is
        # `_bound_repo`'s closed shape, which a `-c` flag leaves unbound.
        self.assertEqual(ba.classify_issue_close("gh issue close -c 13 12 --repo vitalharmony/hrse".split()),
                         (None, "12"))

    def test_a_url_target_is_never_rebound_by_an_equal_flag_value(self):
        """Survivor 2: a URL target plus a flag value equal to its number."""
        for cmd in ("gh issue close https://github.com/vitalharmony/hrse/issues/12 -c 12",
                    "gh pr merge https://github.com/vitalharmony/hrse/pull/12 --body 12"):
            with self.subTest(cmd=cmd):
                reader = ba.classify_issue_close if " issue " in cmd else ba.classify_pr_merge
                self.assertEqual(reader(cmd.split()), (None, None))

    def test_d13_a_leading_repo_flag_merge_or_close_is_denied_before_any_reader(self):
        """Operator ruling D13 (issuecomment-7183241518): survivors 3 and 4 are
        accepted as unreachable while F1499's undecided deny stands. These
        readers see no target for a leading `-R` merge or close, so `consume()`
        would leave the slot live and `record_tasklist_post` would record no
        marker; that holds only because block_missing_preclose_inspection denies
        the call at PreToolUse (deny beats batch_gate's ask, and PostToolUse
        never fires for a denied call). If this test fails, that deny is gone
        and both survivors are live again."""
        import block_missing_preclose_inspection as preclose  # noqa: PLC0415
        import record_tasklist_post  # noqa: PLC0415
        for cmd in (f"gh -R vitalharmony/hrse pr merge 1202 --squash --match-head-commit {JUDGED}",
                    "gh -R vitalharmony/hrse issue close 395"):
            with self.subTest(cmd=cmd):
                targets = preclose.find_gated_targets_exempt(cmd)
                self.assertEqual(targets, [preclose._UNDECIDED])
                with mock.patch.object(preclose, "_gh", side_effect=AssertionError("no read before the deny")):
                    verdict = preclose.decide_targets(targets, "/tmp", lambda number: [JUDGED])
                self.assertIsNotNone(verdict)
                self.assertIn("cannot name or prove", verdict[0])
                # The residual this deny makes unreachable:
                self.assertIsNone(ba.classify_pr_merge(cmd.split()))
                self.assertIsNone(ba.classify_issue_close(cmd.split()))
                self.assertEqual(ba.consume(cmd, state_path=self.state_path, landed=lambda *a: True), [])
                self.assertEqual(record_tasklist_post.events(
                    {"tool_input": {"command": cmd}, "cwd": "/tmp", "tool_response": {}}), [])

    def test_a_close_whose_comment_is_gh_keeps_its_target(self):
        """Survivor 10: no containment front end, so a `gh` value is just a value."""
        cmd = "gh issue close 5 --repo vitalharmony/hrse -c gh"
        self.assertEqual(ba.classify_issue_close(cmd.split()), (None, "5"))

    def test_pr_merge_number_is_an_int(self):
        for cmd in (f"gh pr merge 1202 --repo vitalharmony/hrse --match-head-commit {JUDGED}",
                    "gh api -X PUT repos/vitalharmony/hrse/pulls/1202/merge"):
            with self.subTest(cmd=cmd):
                self.assertIsInstance(ba.classify_pr_merge(cmd.split())[1], int)

    def test_a_url_target_never_pairs_a_number_with_no_repo(self):
        """A URL's number is not an argv word, so cwd never supplies its repo."""
        cmd = "gh issue close https://github.com/other/repo/issues/5"
        self.assertEqual(ba.classify_issue_close(cmd.split()), (None, None))
        runner = lambda *a, **k: self.fail("cwd must not be read")  # noqa: E731
        self.assertEqual(ba.closed_keys(cmd, cwd="/tmp", runner=runner), [])


class OverlayNeverReachesBatchPrefixes(unittest.TestCase):
    """harmonic-forge#1527 AC8 / TC17: an overlay-only repo's prefix is display-only.
    From inside its checkout, the BATCH prefix map and `prefix_repos()` equal the
    no-overlay map, whatever letter the overlay claims."""

    CODE = ("import json, batch_auth, manifest\n"
            "print(json.dumps([batch_auth._repo_prefixes(), manifest.prefix_repos()]))\n")

    def test_tc17_prefix_maps_ignore_the_cwd_checkouts_overlay(self):
        for prefix in ("L", "o", "Z"):
            with self.subTest(prefix=prefix), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                repo, base = overlay_only_fixture(root, prefix)
                (root / "outside").mkdir()
                inside = probe_from(repo, base, self.CODE)
                self.assertEqual(inside, probe_from(root / "outside", base, self.CODE))
                self.assertNotIn("acme/app", inside)


class DeployTargetTests(unittest.TestCase):
    """harmonic-forge#1933: the IMC close's deploy repo and checkout are read
    from instance.toml's `forge_root` and the manifest row whose checkout it
    is, never written into the hook."""

    def setUp(self):
        ba._deploy_target()  # puts tools/settings and tools/onboard on sys.path
        import instance  # noqa: PLC0415
        import manifest  # noqa: PLC0415
        self.instance, self.manifest = instance, manifest
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "forge"
        self.root.mkdir()

    def rows(self, *rows):
        return [mock.Mock(repo=repo, checkout=checkout) for repo, checkout in rows]

    def target(self, root, rows):
        with mock.patch.object(self.instance, "forge_root", return_value=root), \
                mock.patch.object(self.manifest, "load", return_value=rows):
            return ba._deploy_target()

    def test_the_row_whose_checkout_is_the_forge_root_names_the_repo(self):
        rows = self.rows(("Acme/Other", Path(self.tmp.name) / "other"), ("Acme/Forge", self.root))
        self.assertEqual(self.target(self.root, rows), ("acme/forge", self.root))

    def test_no_root_no_row_or_a_read_error_is_none(self):
        self.assertIsNone(self.target(None, self.rows(("acme/forge", self.root))))
        self.assertIsNone(self.target(self.root, self.rows(("acme/other", Path(self.tmp.name)))))
        with mock.patch.object(self.instance, "forge_root", side_effect=OSError("x")):
            self.assertIsNone(ba._deploy_target())


class ImcCloseTests(StateFixture):
    """harmonic-forge#1933: the canonical close of a live-IMC key whose R-0415
    preconditions all verify is allowed; every other close asks with exactly
    `ASK_ISSUE_CLOSE`, and nothing denies. IMC state, BATCH state, the deploy
    checkout and every GitHub read are isolated."""

    REPO = "vitalharmony/harmonic-forge"
    CLOSE = "gh issue close 1933 --repo vitalharmony/harmonic-forge"
    ASK = ("ask", ba.ASK_ISSUE_CLOSE)
    PR = 1950

    def setUp(self):
        super().setUp()
        sys.path.insert(0, str(HOOK_DIR.parent / "gh"))
        import gate_ci  # noqa: PLC0415
        import imc_waiver  # noqa: PLC0415
        self.imc = imc_waiver
        base = Path(self.tmpdir.name)
        for name, value in (("IMC_STATE_DIR", base / "imc"),):
            patcher = mock.patch.object(imc_waiver, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        (base / "imc").mkdir()
        imc_waiver.receipt_path("F1933").write_text(json.dumps({"status": "recorded"}))
        # The deploy checkout: a clean `main` whose origin/main is its HEAD.
        self.root = base / "harmonic-forge"
        self.root.mkdir()
        for args in (("init", "-q", "-b", "main"), ("config", "user.email", "t@t.test"),
                     ("config", "user.name", "t"), ("commit", "-q", "--allow-empty", "-m", "m")):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)
        self.sha = subprocess.run(["git", "-C", str(self.root), "rev-parse", "HEAD"], check=True,
                                  capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "-C", str(self.root), "update-ref", "refs/remotes/origin/main",
                        self.sha], check=True, capture_output=True)
        root = mock.patch.object(ba, "_deploy_target", return_value=(self.REPO, self.root))
        root.start()
        self.addCleanup(root.stop)
        lane = mock.patch.dict(os.environ, {"LANE": "1"})
        lane.start()
        self.addCleanup(lane.stop)
        # BATCH: one merge slot, linked to the PR and consumed by its merge.
        ba.authorize(["F1933"], state_path=self.state_path)
        ba.link_pr("F1933", self.REPO, self.PR, state_path=self.state_path)
        self.reset()
        runner = mock.patch.object(ba, "_ci_runner", side_effect=lambda repo, deadline: self.gh_read)
        runner.start()
        self.addCleanup(runner.stop)
        self.asked_at: list[str] = []

        def required(repo, run=None, at="gate"):
            self.asked_at.append(at)
            return ["verify"]

        for name, fn in (("required_checks", required),
                         ("authorizing_conclusion", lambda repo, sha, req, run=None: (self.ci, "x"))):
            patcher = mock.patch.object(gate_ci, name, side_effect=fn)
            patcher.start()
            self.addCleanup(patcher.stop)

    def reset(self) -> None:
        """Every precondition true: the fixture a row then spoils."""
        self.imc.receipt_path("F1933").write_text(json.dumps({"status": "recorded"}))
        git_dir = self.root / ".git"
        (git_dir / "MERGE_HEAD").unlink(missing_ok=True)
        shutil.rmtree(git_dir / "rebase-merge", ignore_errors=True)
        for args in (("checkout", "-q", "-f", "main"), ("reset", "-q", "--hard", self.sha)):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)
        self.state_path.write_text(self.state_path.read_text().replace("revoked-x", "h")
                                   .replace('"repo": "vitalharmony/hrse"', f'"repo": "{self.REPO}"'))
        state = json.loads(self.state_path.read_text())
        state["F1933"]["targets"] = [t for t in state["F1933"]["targets"]
                                     if t.get("pr_number") != self.PR + 1]
        self.state_path.write_text(json.dumps(state))
        self.set_slots(consumed=True)
        self.pull = {"merged_at": "2026-12-14T00:00:00Z", "merge_commit_sha": self.sha,
                     "base": "main", "head": "feat/1933-impl", "head_repo": self.REPO}
        self.labels = ["tooling-exception", "preclose-inspected"]
        self.comments = [{"association": "OWNER",
                          "body": f"## Closed — F1933 (R-0415)\n\nmerged {self.sha[:12]}"}]
        self.ci = "green"
        self.fail_read = None

    def set_slots(self, consumed: bool, extra: list | None = None) -> None:
        state = json.loads(self.state_path.read_text())
        for target in state["F1933"]["targets"]:
            if "merge" in target["action"]:
                target["consumed"], target["consumed_by"] = consumed, "h" if consumed else None
        state["F1933"]["targets"] += extra or []
        self.state_path.write_text(json.dumps(state))

    def gh_read(self, cmd):
        path = next(t for t in cmd if t.startswith("repos/"))
        if self.fail_read and self.fail_read in path:
            return 1, "HTTP 502"
        if "/pulls/" in path:
            return 0, json.dumps(self.pull)
        if path.endswith("/comments?per_page=100"):
            return 0, "\n".join(json.dumps(c) for c in self.comments)
        return 0, json.dumps(self.labels)

    def decide(self, command=None):
        return ba.decide(command or self.CLOSE, state_path=self.state_path)

    def test_ac1_all_preconditions_allow(self):
        for command in (self.CLOSE, self.CLOSE + " --reason completed"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command), ("allow", ba.ALLOW_IMC_CLOSE))
        # harmonic-forge#1870: it judges the merge commit, which is on main.
        self.assertEqual(set(self.asked_at), {"main"})

    def test_a_merge_grant_record_after_the_close_comment_changes_nothing(self):
        """harmonic-forge#2242: a belt tick can post one between the close comment and the close."""
        import merge_grant  # noqa: PLC0415
        for body in (merge_grant.ended_body("F1933", "batch", "A", "B"),
                     merge_grant.grant_body("F1933", "batch", "A", "B")):
            self.comments.append({"association": "OWNER", "body": body})
            self.assertEqual(self.decide(), ("allow", ba.ALLOW_IMC_CLOSE))
        self.comments.append({"association": "OWNER", "body": "a later note"})
        self.assertEqual(self.decide(), self.ASK)

    def test_ac2_each_precondition_false_asks(self):
        def no_waiver():
            self.imc.receipt_path("F1933").unlink()

        def pending_waiver():
            self.imc.receipt_path("F1933").write_text(json.dumps({"status": "pending"}))

        def dirty_deploy():
            subprocess.run(["git", "-C", str(self.root), "commit", "-q", "--allow-empty", "-m", "x"],
                           check=True, capture_output=True)  # HEAD ahead of origin/main

        def undeployed():
            # The close comment names the SHA, so only b's ancestor read can ask.
            self.pull["merge_commit_sha"] = "f" * 40
            self.comments[0]["body"] += f" {'f' * 12}"

        def git(*args):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)

        def merge_in_progress():
            (self.root / ".git" / "MERGE_HEAD").write_text(self.sha + "\n")

        def rebase_in_progress():
            (self.root / ".git" / "rebase-merge").mkdir()

        def tracked_change():
            (self.root / "f").write_text("x")
            git("add", "f")

        def slot_in_another_repo():
            # The PR is that repo's own branch, so only the repo match can ask.
            self.state_path.write_text(self.state_path.read_text().replace(
                f'"repo": "{self.REPO}"', '"repo": "vitalharmony/hrse"'))
            self.pull.update(head_repo="vitalharmony/hrse")

        rows = {
            "a: no waiver (ended, archived)": no_waiver,
            "a: pending waiver": pending_waiver,
            "b: deploy checkout diverged": dirty_deploy,
            "b: merge SHA not deployed": undeployed,
            "b: merge in progress": merge_in_progress,
            "b: rebase in progress": rebase_in_progress,
            "b: tracked change in the deploy checkout": tracked_change,
            "b: deploy checkout on another branch": lambda: git("checkout", "-q", "-b", "other"),
            "b: deploy checkout detached": lambda: git("checkout", "-q", "--detach"),
            "c: a fork's same-named branch": lambda: self.pull.update(head_repo="evil/harmonic-forge"),
            "c: not merged": lambda: self.pull.update(merged_at=None),
            "c: base not main": lambda: self.pull.update(base="dev"),
            "c: another issue's branch": lambda: self.pull.update(head="feat/1934-x"),
            "c: CI not green": lambda: setattr(self, "ci", "pending"),
            "c: linked slot unconsumed": lambda: self.set_slots(consumed=False),
            "c: revoked-only slots": lambda: self.set_slots(consumed=True) or self.state_path.write_text(
                self.state_path.read_text().replace('"consumed_by": "h"', '"consumed_by": "revoked-x"')),
            "d: no preclose-inspected": lambda: setattr(self, "labels", ["tooling-exception"]),
            "e: newest trusted comment is not the close comment": lambda: self.comments.append(
                {"association": "OWNER", "body": "later note"}),
            "e: close comment omits the merge SHA": lambda: self.comments.__setitem__(
                0, {"association": "OWNER", "body": "## Closed — F1933 (R-0415)"}),
            "e: only an untrusted close comment": lambda: setattr(self, "comments", [
                {"association": "NONE", "body": f"## Closed — F1933 (R-0415) {self.sha}"}]),
            "read error": lambda: setattr(self, "fail_read", "/issues/1933"),
            # Sticky-wicket PATCH (issue comment 7720687529): one field each.
            "0: the session is not Lane 1": lambda: os.environ.__setitem__("LANE", "2"),
            "c: a revoked slot still names a linked PR": lambda: self.set_slots(consumed=True, extra=[
                {"action": "gh pr merge", "repo": self.REPO, "pr_number": self.PR + 1,
                 "consumed": False, "consumed_by": "revoked-x"}]),
            "c: a slot in another repo": slot_in_another_repo,
            "d: no tooling-exception label": lambda: setattr(self, "labels", ["preclose-inspected"]),
        }
        for name, spoil in rows.items():
            with self.subTest(row=name):
                self.reset()
                os.environ["LANE"] = "1"
                spoil()
                self.assertEqual(self.decide(), self.ASK)

    def test_ac2_a_zero_padded_number_asks(self):
        """Pass-2 P2-2: `01933` would be allowed as F1933 but retired as F01933."""
        self.assertEqual(self.decide("gh issue close 01933 --repo vitalharmony/harmonic-forge"),
                         self.ASK)

    def test_ac2_a_waiver_ended_during_the_reads_asks(self):
        """Pass-2 P2-8: the receipt is read again after the GitHub reads."""
        original = self.gh_read

        def end_on_comments(cmd):
            if any(t.endswith("/comments?per_page=100") for t in cmd):
                self.imc.receipt_path("F1933").write_text(json.dumps({"status": "ending"}))
            return original(cmd)
        self.gh_read = end_on_comments
        self.assertEqual(self.decide(), self.ASK)

    def test_ac2_a_raised_read_error_asks_with_the_close_text(self):
        with mock.patch.object(ba, "_deploy_checkout_ready", side_effect=RuntimeError("boom")):
            self.assertEqual(self.decide(), self.ASK)

    def test_ac2_an_unreadable_deploy_target_asks(self):
        """The forge's repo and checkout come from instance.toml and the
        manifest; either unreadable means no repo's close is allowed."""
        with mock.patch.object(ba, "_deploy_target", return_value=None):
            self.assertEqual(self.decide(), self.ASK)

    def test_ac2_a_spent_deadline_asks(self):
        with mock.patch.object(ba, "_HOOK_T0", time.monotonic() - ba.CI_READ_BUDGET_S - 1):
            self.assertEqual(self.decide(), self.ASK)

    def test_ac2_a_non_imc_key_and_a_non_forge_repo_ask(self):
        ba.authorize(["H395"], state_path=self.state_path)
        for command in ("gh issue close 395 --repo vitalharmony/hrse",
                        "gh issue close 1934 --repo vitalharmony/harmonic-forge"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command), self.ASK)

    def test_ac2_a_repo_other_than_the_deploy_target_asks(self):
        """Pass-2 P2-3: only the repo comparison differs from the allowed row."""
        with mock.patch.object(ba, "_deploy_target", return_value=("vitalharmony/hrse", self.root)):
            self.assertEqual(self.decide(), self.ASK)

    def test_ac2_non_canonical_spellings_ask(self):
        for command in (self.CLOSE + "; echo done", self.CLOSE + " | cat",
                        "gh issue close 1933 -R vitalharmony/harmonic-forge",
                        "gh api repos/vitalharmony/harmonic-forge/issues/1933 -X PATCH -f state=closed",
                        self.CLOSE + " --comment x", self.CLOSE + " --reason 'not planned'",
                        self.CLOSE + " --duplicate-of 1",
                        "GH_REPO=vitalharmony/harmonic-forge gh issue close 1933"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command), self.ASK)

    def test_ac3_a_batch_grant_alone_never_allows_a_close(self):
        self.imc.receipt_path("F1933").unlink()
        self.assertNotIn("gh issue close", ba.DEFAULT_ACTIONS)
        self.assertEqual(self.decide(), self.ASK)

    def test_ac3_no_close_is_denied(self):
        for spoil in (lambda: None, lambda: setattr(self, "ci", "red")):
            spoil()
            self.assertIn(self.decide()[0], ("allow", "ask"))

    def test_afk_defer_passes_an_allow_through(self):
        import afk_defer  # noqa: PLC0415
        with mock.patch.object(afk_defer.afk_toggle, "is_on", return_value=True), \
                mock.patch.object(ba, "decide", return_value=("allow", ba.ALLOW_IMC_CLOSE)):
            self.assertIsNone(afk_defer.defer({"tool_name": "Bash",
                                               "tool_input": {"command": self.CLOSE}}))


if __name__ == "__main__":
    unittest.main()
