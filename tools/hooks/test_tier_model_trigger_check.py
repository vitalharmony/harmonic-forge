#!/usr/bin/env python3
"""Unit tests for tier_model_trigger_check.py (harmonic-forge#656 AC1-AC3,
AC7). Tier lookups and the cwd repo are mocked; no gh call is made.
Run: python3 tools/hooks/test_tier_model_trigger_check.py"""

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
import model_tier_gate  # noqa: E402
import tier_model_trigger_check as t  # noqa: E402

HRSE = "vitalharmony/hrse"
FORGE = "vitalharmony/harmonic-forge"


def refs(prompt, cwd_repo=HRSE):
    with patch.object(model_tier_gate, "resolve_repo", return_value=cwd_repo):
        return t.collect_refs(prompt, "/cwd")


class FakeTiers:
    def __init__(self, tiers):
        self.tiers = tiers
        self.calls = []

    def __call__(self, repo, number):
        self.calls.append((repo, number))
        value = self.tiers.get((repo, number))
        if value == "FAIL":
            return model_tier_gate.LOOKUP_FAILED, "HTTP 403: API rate limit exceeded"
        return value, None


def run(prompt, model, tiers, lane="2", extra_env=None, cwd_repo=HRSE):
    env = {"LANE": lane} if lane else {}
    env.update(extra_env or {})
    fake = FakeTiers(tiers)
    with patch.object(model_tier_gate, "resolve_repo", return_value=cwd_repo):
        out = t.run({"prompt": prompt, "cwd": "/cwd"}, env=env, lookup=fake, model=model)
    return out, fake


class ParserTests(unittest.TestCase):
    def test_each_verb_with_prefixed_ref(self):
        for verb in ("Implement", "Plan", "Fix", "Blueprint", "Test", "Verify",
                     "Approve and execute", "Run Lane 2 gate", "Lane 2 execute",
                     "Replan", "Reimplement"):
            with self.subTest(verb=verb):
                self.assertEqual(refs(f"{verb} H1830"), [(HRSE, 1830)])

    def test_each_repo_prefix(self):
        self.assertEqual(refs("Implement F656"), [(FORGE, 656)])
        self.assertEqual(refs("Plan I344"), [("vitalharmony/cymagraph-infra", 344)])
        self.assertEqual(refs("Plan O12"), [("vitalharmony/openclaw-projects", 12)])

    def test_lowercase_prefix_and_verb(self):
        self.assertEqual(refs("plan h1430"), [(HRSE, 1430)])

    def test_then_chain_reads_both(self):
        """Added case (b)."""
        self.assertEqual(refs("Plan H1437 then H1443"), [(HRSE, 1437), (HRSE, 1443)])

    def test_bare_hash_resolves_against_cwd_repo(self):
        """Added case (c): `Plan #794` in an HRSE2 cwd is hrse#794."""
        self.assertEqual(refs("Plan #794"), [(HRSE, 794)])
        self.assertEqual(refs("Plan #794", cwd_repo=FORGE), [(FORGE, 794)])

    def test_verb_and_bare_number_chain(self):
        self.assertEqual(refs("plan 1169"), [(HRSE, 1169)])
        self.assertEqual(refs("Implement 1433, 1434 then 1435"),
                         [(HRSE, 1433), (HRSE, 1434), (HRSE, 1435)])

    def test_owner_repo_ref_and_belt_notification(self):
        """Added case (a)'s prompt shape."""
        self.assertEqual(refs("vitalharmony/hrse#1830 queued-for-l2 kind=handoff"),
                         [(HRSE, 1830)])

    def test_issue_url(self):
        self.assertEqual(refs("see https://github.com/vitalharmony/harmonic-forge/issues/650"),
                         [(FORGE, 650)])

    def test_duplicates_are_collapsed(self):
        self.assertEqual(refs("Plan H1830, vitalharmony/hrse#1830 and #1830"), [(HRSE, 1830)])

    def test_fenced_code_is_ignored(self):
        self.assertEqual(refs("```\nImplement H1830 #12\n```\nthanks"), [])

    def test_bare_number_without_verb_is_not_a_ref(self):
        self.assertEqual(refs("wait 1830 seconds"), [])

    def test_refs_are_in_prompt_order_not_kind_order(self):
        """Preclose fix 1: a bare `#1830` named first used to sort behind every
        prefixed `H` ref, and past the read cap."""
        self.assertEqual(
            refs("Plan #1830 -- follow-up to H1801, H1806, H1807, H1811, H1813 and H1771"),
            [(HRSE, 1830), (HRSE, 1801), (HRSE, 1806), (HRSE, 1807), (HRSE, 1811),
             (HRSE, 1813), (HRSE, 1771)])

    def test_mixed_order_kinds_interleave(self):
        self.assertEqual(
            refs("see vitalharmony/harmonic-forge#650, then Implement H1830 and #12"),
            [(FORGE, 650), (HRSE, 1830), (HRSE, 12)])

    def test_owner_repo_and_url_are_lowercased(self):
        """Preclose fix 2: `VitalHarmony/HRSE#1830` is hrse#1830."""
        self.assertEqual(refs("Implement VitalHarmony/HRSE#1830"), [(HRSE, 1830)])
        self.assertEqual(refs("https://github.com/VitalHarmony/Harmonic-Forge/issues/650"),
                         [(FORGE, 650)])

    def test_no_cwd_repo_drops_bare_refs_only(self):
        self.assertEqual(refs("Plan #794 and H1830", cwd_repo=None), [(HRSE, 1830)])


class DecisionTests(unittest.TestCase):
    def test_deep_on_sonnet_blocks(self):
        """TC1 offline."""
        out, _ = run("Plan H1830", "claude-sonnet-5", {(HRSE, 1830): "deep"})
        self.assertEqual(out["decision"], "block")
        self.assertIn("vitalharmony/hrse#1830 is Tier deep", out["reason"])
        self.assertIn("claude-sonnet-5", out["reason"])
        self.assertIn("/model opus", out["reason"])

    def test_deep_on_opus_display_name_passes(self):
        """TC2 offline: the model string after `/model opus` is a display name."""
        out, _ = run("Plan H1830", "Opus 5 (1M context)", {(HRSE, 1830): "deep"})
        self.assertIsNone(out)

    def test_deep_on_fable_passes(self):
        out, _ = run("Plan H1830", "claude-fable-5", {(HRSE, 1830): "deep"})
        self.assertIsNone(out)

    def test_fast_on_opus_is_silent(self):
        """harmonic-forge#1777 AC4: no downshift suggestion on a high model."""
        for tier in ("fast", "standard"):
            with self.subTest(tier=tier):
                out, _ = run("Implement H1824", "claude-opus-5", {(HRSE, 1824): tier})
                self.assertIsNone(out)

    def test_fast_on_sonnet_is_silent(self):
        out, _ = run("Implement H1824", "claude-sonnet-5", {(HRSE, 1824): "fast"})
        self.assertIsNone(out)

    def test_no_sonnet_suggestion_when_another_ref_is_deep(self):
        out, _ = run("Plan H1830 then H1824", "claude-opus-5",
                     {(HRSE, 1830): "deep", (HRSE, 1824): "standard"})
        self.assertIsNone(out)

    def test_unreadable_tier_on_sonnet_blocks_with_reason(self):
        """TC4 offline / AC2."""
        out, _ = run("Implement H1810", "claude-sonnet-5", {(HRSE, 1810): "FAIL"})
        self.assertEqual(out["decision"], "block")
        self.assertIn("could not be read (HTTP 403: API rate limit exceeded)", out["reason"])
        self.assertIn("LANE_MODEL", out["reason"])
        self.assertIn("/model opus", out["reason"])

    def test_unreadable_tier_on_opus_proceeds_with_note(self):
        """Added case (d)."""
        out, _ = run("Implement H1810", "claude-opus-5", {(HRSE, 1810): "FAIL"})
        self.assertNotIn("decision", out)
        self.assertIn("Tier for vitalharmony/hrse#1810 could not be read", out["systemMessage"])

    def test_unresolved_model_is_not_high(self):
        out, _ = run("Plan H1830", None, {(HRSE, 1830): "deep"})
        self.assertEqual(out["decision"], "block")
        self.assertIn("an unresolved model", out["reason"])

    def test_bare_queue_line_typed_by_operator_still_blocks(self):
        """Added case (a), as operator-typed text: still a block."""
        out, _ = run("vitalharmony/hrse#1830 queued-for-l2 kind=handoff",
                     "claude-sonnet-5", {(HRSE, 1830): "deep"})
        self.assertEqual(out["decision"], "block")

    def test_task_notification_warns_instead_of_blocking(self):
        """Operator ruling 2026-09-14: a belt notification lists the whole
        queue; blocking it erased every belt tick of a Sonnet lane."""
        prompt = ("<task-notification>\n<task-id>b1</task-id>\n"
                  "<summary>Monitor event: \"Lane 2 belt\"</summary>\n"
                  "<event>vitalharmony/hrse#1830 queued-for-l2 kind=handoff</event>\n"
                  "</task-notification>")
        out, _ = run(prompt, "claude-sonnet-5", {(HRSE, 1830): "deep"})
        self.assertNotIn("decision", out)
        self.assertIn("#1830 is Tier deep", out["systemMessage"])
        self.assertIn("Do NOT start", out["hookSpecificOutput"]["additionalContext"])

    def test_task_notification_past_read_cap_warns_not_blocks(self):
        events = "\n".join(f"vitalharmony/hrse#{n} queued-for-l2 kind=handoff"
                           for n in range(1100, 1111))
        prompt = f"<task-notification>\n<event>{events}</event>\n</task-notification>"
        out, _ = run(prompt, "claude-sonnet-5", {})
        self.assertNotIn("decision", out)
        self.assertIn("not checked", out["systemMessage"])

    def test_pasted_notification_plus_typed_trigger_still_blocks(self):
        """Preclose finding: a pasted tick followed by a real trigger is operator
        text, not a notification."""
        prompt = ("<task-notification>\n<event>vitalharmony/hrse#1821 queued-for-l2 "
                  "kind=handoff</event>\n</task-notification>\nImplement H1817")
        out, _ = run(prompt, "claude-sonnet-5",
                     {(HRSE, 1821): "standard", (HRSE, 1817): "deep"})
        self.assertEqual(out["decision"], "block")

    def test_notification_with_leading_bom_is_still_advisory(self):
        prompt = ("\ufeff<task-notification>\n<event>vitalharmony/hrse#1830 queued-for-l2 "
                  "kind=handoff</event>\n</task-notification>")
        out, _ = run(prompt, "claude-sonnet-5", {(HRSE, 1830): "deep"})
        self.assertNotIn("decision", out)

    def test_typed_prompt_mentioning_task_notification_midway_still_blocks(self):
        out, _ = run("Plan H1830 <task-notification>", "claude-sonnet-5",
                     {(HRSE, 1830): "deep"})
        self.assertEqual(out["decision"], "block")

    def test_then_chain_checks_both_and_blocks_on_second(self):
        out, fake = run("Plan H1437 then H1443", "claude-sonnet-5",
                        {(HRSE, 1437): "standard", (HRSE, 1443): "deep"})
        self.assertEqual(fake.calls, [(HRSE, 1437), (HRSE, 1443)])
        self.assertIn("#1443 is Tier deep", out["reason"])

    def test_read_cap_blocks_a_non_high_model(self):
        """Preclose fix 1: a ref past the cap is unchecked, so on a non-high
        model it blocks rather than going through silently."""
        prompt = "Plan " + ", ".join(f"H{n}" for n in range(1100, 1108))
        out, fake = run(prompt, "claude-sonnet-5", {})
        self.assertEqual(len(fake.calls), t._MAX_TIER_READS)
        self.assertEqual(out["decision"], "block")
        self.assertIn("Too many issue references to check -- resend naming fewer issues",
                      out["reason"])
        self.assertIn("vitalharmony/hrse#1106, vitalharmony/hrse#1107", out["reason"])

    def test_read_cap_on_a_high_model_lists_unchecked_without_blocking(self):
        prompt = "Plan " + ", ".join(f"H{n}" for n in range(1100, 1108))
        out, fake = run(prompt, "claude-opus-5", {})
        self.assertEqual(len(fake.calls), t._MAX_TIER_READS)
        self.assertNotIn("decision", out)
        self.assertIn("vitalharmony/hrse#1106, vitalharmony/hrse#1107", out["systemMessage"])

    def test_deep_issue_named_first_among_seven_is_checked(self):
        """The preclose scenario, verbatim."""
        out, fake = run("Plan #1830 -- follow-up to H1801, H1806, H1807, H1811, H1813 and H1771",
                        "claude-sonnet-5", {(HRSE, 1830): "deep"})
        self.assertEqual(fake.calls[0], (HRSE, 1830))
        self.assertEqual(out["decision"], "block")
        self.assertIn("vitalharmony/hrse#1830 is Tier deep", out["reason"])

    def test_mixed_case_owner_repo_deep_blocks(self):
        """Preclose fix 2 through the real board lookup: the manifest's lowercase
        key must match a capitalized ref."""
        with patch.object(model_tier_gate._item_list_cache, "fetch_issue_tier",
                          return_value="deep"), \
             patch.object(t, "_boards", return_value={HRSE: "1"}):
            out = t.run({"prompt": "Implement VitalHarmony/HRSE#1830", "cwd": "/cwd"},
                        env={"LANE": "2"}, model="claude-sonnet-5")
        self.assertEqual(out["decision"], "block")

    def test_unknown_repo_on_sonnet_is_a_note_not_silence(self):
        """Preclose fix 2: a repo with no board is reported, never read as no Tier."""
        with patch.object(t, "_boards", return_value={HRSE: "1"}):
            out = t.run({"prompt": "Implement someone/else#5", "cwd": "/cwd"},
                        env={"LANE": "2"}, model="claude-sonnet-5")
        self.assertNotIn("decision", out)
        self.assertIn("no project board is known for someone/else", out["systemMessage"])

    def test_no_tier_set_is_silent(self):
        out, _ = run("Plan H1830", "claude-sonnet-5", {})
        self.assertIsNone(out)


class ScopeTests(unittest.TestCase):
    def test_lane3_is_exempt(self):
        """TC5 offline / AC7."""
        out, fake = run("Test H1810", "claude-sonnet-5", {(HRSE, 1810): "deep"}, lane="3")
        self.assertIsNone(out)
        self.assertEqual(fake.calls, [])

    def test_no_lane_is_inactive(self):
        out, fake = run("Plan H1830", "claude-sonnet-5", {(HRSE, 1830): "deep"}, lane=None)
        self.assertIsNone(out)
        self.assertEqual(fake.calls, [])

    def test_lane1_is_active(self):
        out, _ = run("Plan H1830", "claude-sonnet-5", {(HRSE, 1830): "deep"}, lane="1")
        self.assertEqual(out["decision"], "block")

    def test_lane_model_override_allows_without_reading(self):
        out, fake = run("Plan H1830", "claude-sonnet-5", {(HRSE, 1830): "deep"},
                        extra_env={"LANE_MODEL": "opus"})
        self.assertNotIn("decision", out)
        self.assertIn("LANE_MODEL=opus", out["systemMessage"])
        self.assertEqual(fake.calls, [])

    def test_prompt_without_refs_reads_nothing(self):
        out, fake = run("continue", "claude-sonnet-5", {})
        self.assertIsNone(out)
        self.assertEqual(fake.calls, [])


class RealLookupPathTests(unittest.TestCase):
    def test_board_reads_are_fresh_and_use_the_manifest_board(self):
        """Preclose fix 7: `ttl=0`, never the edit gate's 120 s cache."""
        seen = {}

        def fake_fetch(repo, issue_number, project_number, **kw):
            seen.update(repo=repo, issue=issue_number, project=project_number, kw=kw)
            return "deep"

        with patch.object(model_tier_gate._item_list_cache, "fetch_issue_tier", fake_fetch):
            tier, error = t.lookup_tier("vitalharmony/cymagraph-infra", 344, t._boards())
        self.assertEqual((tier, error), ("deep", None))
        self.assertEqual(seen["project"], "1")
        self.assertEqual(seen["kw"]["ttl"], 0)

    def test_a_raised_tier_is_seen_despite_a_warm_gate_cache(self):
        """Preclose fix 7 end to end: a cached "no Tier" written by the edit
        gate must not hide a Tier raised since."""
        cache_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, cache_dir, ignore_errors=True)

        def payload(tier):
            node = {"project": {"number": 1, "owner": {"login": "vitalharmony"}}, "value": {"name": tier} if tier else None}
            return subprocess.CompletedProcess([], 0, json.dumps({"data": {"repository": {
                "issue": {"projectItems": {"nodes": [node]}}}}}), "")

        with patch.object(model_tier_gate, "_CACHE_DIR", cache_dir):
            self.assertEqual(model_tier_gate.read_tier(HRSE, 1830, "1", owner="vitalharmony",
                                                       run=lambda cmd: payload(None)), (None, None))
            with patch.object(model_tier_gate, "timed_run", lambda cmd, timeout=None, env=None: payload("deep")):
                self.assertEqual(t.lookup_tier(HRSE, 1830, {HRSE: "1"}), ("deep", None))

    def test_timed_run_passes_a_timeout_to_subprocess(self):
        """Preclose fix 9: the old test raised TimeoutExpired itself and passed
        with the timeout deleted."""
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")) as sp:
            t._timed_run(["gh", "api", "graphql"])
        self.assertEqual(sp.call_args.kwargs.get("timeout"), t._READ_TIMEOUT_SECONDS)

    def test_timeout_is_a_failed_read_not_an_allow(self):
        import subprocess

        def slow(*a, **k):
            raise subprocess.TimeoutExpired(cmd="gh", timeout=4)

        with patch.object(model_tier_gate._item_list_cache, "fetch_issue_tier", slow):
            tier, error = t.lookup_tier(HRSE, 1810, {HRSE: "1"})
        self.assertIs(tier, model_tier_gate.LOOKUP_FAILED)
        self.assertIn("timed out", error)

    def test_an_unresolved_owner_for_a_non_hinted_board_fails_closed(self):
        """harmonic-forge#992 preclose (cross-family): without the manifest's owner, guessing the
        repo's owner is wrong for a cross-owner board, so the lookup fails rather than allowing."""
        with patch.object(t, "_board_owners", return_value={}), \
             patch.object(t.model_tier_gate, "read_tier") as read:
            tier, error = t.lookup_tier("kenekted/kenekted-ai", 7, {"kenekted/kenekted-ai": "1"})
        self.assertIs(tier, t.model_tier_gate.LOOKUP_FAILED)
        self.assertIn("no board owner", error)
        read.assert_not_called()

    def test_an_unresolved_owner_for_a_hinted_board_uses_its_repo_owner(self):
        with patch.object(t, "_board_owners", return_value={}), \
             patch.object(t.model_tier_gate, "read_tier", return_value=("fast", None)) as read:
            self.assertEqual(t.lookup_tier(HRSE, 7, {HRSE: "1"}), ("fast", None))
        self.assertEqual(read.call_args.kwargs["owner"], "vitalharmony")

    def test_unknown_repo_is_not_read(self):
        with patch.object(model_tier_gate._item_list_cache, "fetch_issue_tier") as fetch:
            self.assertEqual(t.lookup_tier("someone/else", 1, t._boards()), (t.NO_BOARD, None))
        fetch.assert_not_called()

    def _run_real(self, prompt, error, model="claude-sonnet-5"):
        def boom(*a, **k):
            raise model_tier_gate._item_list_cache.GhItemListError(error)

        with patch.object(model_tier_gate._item_list_cache, "fetch_issue_tier", boom), \
             patch.object(t, "_boards", return_value={HRSE: "1"}), \
             patch.object(model_tier_gate, "resolve_repo", return_value=HRSE):
            return t.run({"prompt": prompt, "cwd": "/cwd"}, env={"LANE": "2"}, model=model)

    def test_pr_number_is_skipped_with_a_note_not_blocked(self):
        """Preclose fix 3: "Implement H1824, see PR #1833" blocked for good."""
        out = self._run_real(
            "see PR #1833",
            "GraphQL: Could not resolve to an Issue with the number of 1833. (repository.issue)")
        self.assertNotIn("decision", out)
        self.assertIn("vitalharmony/hrse#1833 is not an issue", out["systemMessage"])

    def test_not_found_type_is_not_an_issue(self):
        out = self._run_real("see #1833", "NOT_FOUND: no issue")
        self.assertNotIn("decision", out)

    def test_a_403_is_still_a_failed_read(self):
        out = self._run_real("Implement #1833", "HTTP 403: API rate limit exceeded")
        self.assertEqual(out["decision"], "block")
        self.assertIn("could not be read (HTTP 403", out["reason"])


class TranscriptModelTests(unittest.TestCase):
    """Preclose fix 8: every DecisionTests case passes `model` straight into
    `run`, so `session_model.current_model` in `run()` was untested."""

    def _run(self, model_id):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        transcript = root / "t.jsonl"
        transcript.write_text(json.dumps({
            "isSidechain": False, "type": "attachment",
            "attachment": {"type": "model", "identity": {"modelId": model_id}},
        }) + "\n")
        fake = FakeTiers({(HRSE, 1830): "deep"})
        with patch.object(model_tier_gate, "resolve_repo", return_value=HRSE):
            return t.run({"prompt": "Plan H1830", "cwd": str(root),
                          "transcript_path": str(transcript)},
                         env={"LANE": "2"}, lookup=fake)

    def test_sonnet_transcript_blocks_on_deep(self):
        out = self._run("claude-sonnet-5")
        self.assertEqual(out["decision"], "block")
        self.assertIn("claude-sonnet-5", out["reason"])

    def test_opus_transcript_allows_deep(self):
        self.assertIsNone(self._run("claude-opus-5[1m]"))


class MainTests(unittest.TestCase):
    def test_internal_error_fails_open_with_stderr(self):
        stdin = io.StringIO(json.dumps({"prompt": "Plan H1830"}))
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("sys.stdin", stdin), patch("sys.stdout", stdout), \
             patch("sys.stderr", stderr), patch.dict(os.environ, {"LANE": "2"}), \
             patch.object(t, "collect_refs", side_effect=RuntimeError("boom")):
            t.main()
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("internal error", stderr.getvalue())


class ParkLineTests(unittest.TestCase):
    """harmonic-forge#2170: a prompt that is only a PARK line assigns no work."""

    DEEP = {(HRSE, 3100): "deep"}

    def _blocked(self, prompt):
        out, _ = run(prompt, "claude-sonnet-5", self.DEEP, lane="1")
        return bool(out) and out.get("decision") == "block"

    def test_a_lone_park_line_passes_with_no_tier_read(self):
        def never(repo, number):
            raise AssertionError("a Tier was read")
        for prompt in ("PARK H3100", "PARK h3100", "PARK H3100: moved to 3.2", "PARK H3100\n", "PARK H3100: x\n  \n"):
            for model in ("claude-sonnet-5", "claude-opus-5", None):
                for env in ({"LANE": "1"}, {"LANE": "2"}, {"LANE": "2", "LANE_ROUTE_MOD": "1"}):
                    with self.subTest(prompt=prompt, model=model, env=env), \
                            patch.object(t.route_floor_marker, "exists", return_value=True), \
                            patch.object(t.route_floor_marker, "clear") as clear:
                        out = t.run({"prompt": prompt, "cwd": "/cwd", "session_id": "s"}, env=env,
                                    lookup=never, model=model)
                        self.assertIsNone(out)
                        clear.assert_not_called()

    def test_text_on_another_line_is_checked(self):
        for sep in ("\n", "\n\n", "\r\n", "\u2028", "\x0b"):
            with self.subTest(sep=sep):
                self.assertTrue(self._blocked(f"PARK H3100{sep}Implement H3100"))

    def test_a_line_the_grant_hook_refuses_for_its_place_is_checked(self):
        for prompt in ("\nPARK H3100", "\u200b\nPARK H3100"):
            with self.subTest(prompt=prompt):
                self.assertTrue(self._blocked(prompt))

    def test_a_line_the_grant_hook_refuses_for_its_form_is_checked(self):
        for prompt in (" PARK H3100", "park H3100", "PARK H3100 implement it", "> PARK H3100"):
            with self.subTest(prompt=prompt):
                self.assertTrue(self._blocked(prompt))

    def test_a_line_the_grant_hook_refuses_for_its_key_is_checked(self):
        for prompt in ("PARK H03100", "PARK Z123: note H3100"):
            with self.subTest(prompt=prompt):
                self.assertIn("REFUSED", str(t.expand_lane_shorthand.authorize_park(prompt, "s", "1", dry_run=True)))
                self.assertTrue(self._blocked(prompt))

    def test_every_other_line_is_checked(self):
        for prompt in ("BATCH H3100", "UI H3100: ok", "FORCE H3100: ok", "close H3100", "Implement H3100"):
            with self.subTest(prompt=prompt):
                self.assertTrue(self._blocked(prompt))


class KenektedTierLookupTests(unittest.TestCase):
    """harmonic-forge#820: a `deep` kenekted issue must be gated like a `deep` hrse issue. The
    board map includes the kenekted repos, and the read runs as THEIR slot against THEIR board
    owner; the cheap per-issue read is blind to that board, so the board scan confirms it."""

    KEN = "kenekted/kenekted-platform"

    def test_the_board_map_includes_every_repo_with_a_board(self) -> None:
        boards = t._boards()
        for repo in (self.KEN, "kenekted/kenekted-ai", "kenekted/kenekted-docs",
                     "vitalharmony/hrse", "vitalharmony/harmonic-forge"):
            self.assertIn(repo, boards)
        self.assertEqual(boards["vitalharmony/harmonic-forge"], "3")

    def test_the_board_owner_is_the_repos_own_owner(self) -> None:
        owners = t._board_owners()
        self.assertEqual(owners[self.KEN], "harmonicarchitect")
        self.assertEqual(owners["vitalharmony/hrse"], "vitalharmony")

    def test_a_deep_kenekted_issue_is_read_as_its_own_account_through_the_board_scan(self) -> None:
        seen = {}

        def timed(cmd, timeout=None, env=None):
            seen.setdefault("envs", []).append((env or {}).get("GH_CONFIG_DIR"))
            if cmd[:3] == ["gh", "api", "graphql"]:  # the per-issue read is blind to this board
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"data": {"repository": {
                    "issue": {"projectItems": {"nodes": []}}}}}), "")
            if cmd[:3] == ["gh", "project", "item-list"]:
                seen["owner"] = cmd[cmd.index("--owner") + 1]
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"items": [
                    {"content": {"number": 59, "repository": self.KEN}, "tier": "deep"}]}), "")
            raise AssertionError(cmd)

        with patch.object(model_tier_gate, "timed_run", timed):
            result = t.lookup_tier(self.KEN, 59, {self.KEN: "1"})
        self.assertEqual(result, ("deep", None))
        self.assertEqual(seen["owner"], "harmonicarchitect")
        self.assertTrue(all(e and e.endswith("gh-accounts/harmonicarchitect") for e in seen["envs"]),
                        seen["envs"])


class RouteFloorRaise(unittest.TestCase):
    """harmonic-forge#1250: a Lane 2 session whose launcher loaded the mod is raised, not blocked."""

    SID = "session-1"
    ELIGIBLE = {"LANE_ROUTE_MOD": "1"}

    def setUp(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        patcher = patch.dict(os.environ, {"HOME": home})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, prompt, model, tiers, lane="2", extra_env=ELIGIBLE, session_id=SID):
        fake = FakeTiers(tiers)
        with patch.object(model_tier_gate, "resolve_repo", return_value=HRSE):
            return t.run({"prompt": prompt, "cwd": "/cwd", "session_id": session_id},
                         env={"LANE": lane, **extra_env}, lookup=fake, model=model), fake

    @staticmethod
    def _event(line):
        return f"<task-notification>\n<event>{line}</event>\n</task-notification>"

    def _marked(self):
        return t.route_floor_marker.exists(self.SID)

    def _mark(self):
        self.assertTrue(t.route_floor_marker.write(self.SID))

    def test_ac1_a_typed_deep_prompt_raises_and_proceeds(self):
        out, _ = self._run("Implement H1830", "claude-sonnet-5", {(HRSE, 1830): "deep"})
        self.assertNotIn("decision", out)
        self.assertIn(f"{HRSE}#1830 is Tier deep", out["systemMessage"])
        self.assertIn("raised", out["systemMessage"])
        self.assertTrue(self._marked())

    def test_ac1_a_typed_prompt_with_another_block_blocks_and_writes_nothing(self):
        out, _ = self._run("Plan H1100 then H1101", "claude-sonnet-5", {(HRSE, 1100): "deep", (HRSE, 1101): "FAIL"})
        self.assertEqual(out["decision"], "block")
        self.assertFalse(self._marked())

    def test_ac2_a_queued_line_naming_one_deep_issue_raises(self):
        out, _ = self._run(self._event(f"{HRSE}#1830 queued-for-l2 kind=handoff owes=implement"),
                           "claude-sonnet-5", {(HRSE, 1830): "deep"})
        self.assertIn("raised", out["systemMessage"])
        self.assertTrue(self._marked())

    def test_ac2_two_queued_deep_issues_warn_and_write_nothing(self):
        lines = f"{HRSE}#1100 queued-for-l2 kind=handoff\n{HRSE}#1101 queued-for-l2 kind=handoff"
        out, _ = self._run(self._event(lines), "claude-sonnet-5", {(HRSE, 1100): "deep", (HRSE, 1101): "deep"})
        self.assertIn("Do NOT start", out["systemMessage"])
        self.assertFalse(self._marked())

    def test_ac2_other_notifications_never_raise(self):
        for line in (f"{HRSE}#1830 left-queue-for-l2", f"{HRSE}#1830 l1 — handoff",
                     f"{HRSE}#1830 branch-ahead feat/1830"):
            with self.subTest(line=line):
                out, _ = self._run(self._event(line), "claude-sonnet-5", {(HRSE, 1830): "deep"})
                self.assertIn("Do NOT start", out["systemMessage"])
                self.assertFalse(self._marked())
        # One line, so only the event requirement stands between this text and a raise.
        out, _ = self._run(f"<task-notification><summary>done {HRSE}#1830 queued-for-l2 x</summary>"
                           "</task-notification>", "claude-sonnet-5", {(HRSE, 1830): "deep"})
        self.assertIn("Do NOT start", out["systemMessage"])
        self.assertFalse(self._marked())

    def test_ac2_only_the_exact_l2_token_raises(self):
        for line in (f"{HRSE}#1830 queued-for-l3 kind=ready-for-l3 owes=spec",
                     f"{HRSE}#1830 queued-for-l1 kind=spec owes=spec-review",
                     f"{HRSE}#1830 queued-for-l2-later kind=handoff"):
            with self.subTest(line=line):
                out, _ = self._run(self._event(line), "claude-sonnet-5", {(HRSE, 1830): "deep"})
                self.assertIn("Do NOT start", out["systemMessage"])
                self.assertFalse(self._marked())

    def test_ac2_every_line_of_the_event_must_be_queued_for_l2(self):
        lines = f"{HRSE}#1830 queued-for-l2 kind=handoff\n{HRSE}#1830 left-queue-for-l2"
        out, _ = self._run(self._event(lines), "claude-sonnet-5", {(HRSE, 1830): "deep"})
        self.assertIn("Do NOT start", out["systemMessage"])
        self.assertFalse(self._marked())

    def test_a_session_reading_high_with_no_marker_gets_one(self):
        # After a /clear, or a clearing prompt with no response: opus in history, no marker.
        out, _ = self._run("Plan H1830", "claude-opus-5", {(HRSE, 1830): "deep"})
        self.assertIn(f"{HRSE}#1830 is Tier deep", out["systemMessage"])
        self.assertIn("go out on a high-tier model", out["systemMessage"])
        self.assertNotIn("decision", out)
        self.assertTrue(self._marked())

    def test_an_untrusted_high_reading_raises_on_every_branch_that_would_block(self):
        """Sticky-wicket 6666343012 item 1: one rule, every branch, not one test per scenario."""
        refs = " ".join(f"H{1100 + i}" for i in range(t._MAX_TIER_READS + 1))
        past_cap = {(HRSE, 1100 + i): "fast" for i in range(t._MAX_TIER_READS)}
        cases = (
            ("deep", "Plan H1830", {(HRSE, 1830): "deep"}, f"{HRSE}#1830 is Tier deep"),
            ("unreadable", "Plan H1830", {(HRSE, 1830): "FAIL"}, f"Tier for {HRSE}#1830 could not be read"),
            ("past the cap", f"Plan {refs}", past_cap, "Tier not checked for"),
        )
        for name, prompt, tiers, reason in cases:
            for model in ("claude-opus-5", "claude-fable-5"):
                with self.subTest(case=name, model=model):
                    t.route_floor_marker.clear(self.SID)
                    out, _ = self._run(prompt, model, tiers)
                    self.assertNotIn("decision", out)
                    self.assertIn(reason, out["systemMessage"])
                    self.assertIn("is raised", out["systemMessage"])
                    self.assertNotIn("on opus", out["systemMessage"])
                    self.assertTrue(self._marked())
                    with patch.object(t.route_floor_marker, "write", return_value=False):
                        t.route_floor_marker.clear(self.SID)
                        blocked, _ = self._run(prompt, model, tiers)
                    self.assertEqual(blocked.get("decision"), "block")
                    # harmonic-forge#1573 AC2: the block names the failed write and what clears it.
                    self.assertIn(reason, blocked["reason"])
                    self.assertIn("No marker could be written", blocked["reason"])
                    self.assertIn("LANE_MODEL", blocked["reason"])
                    self.assertNotIn("/model opus", blocked["reason"])

    # harmonic-forge#1573: the unconfirmed-high wording, written out here rather than read from
    # the hook, so any changed sentence fails exact equality.
    UNCONFIRMED_HIGH = ("This hook's model reading is {model}, and no route-floor marker confirms "
                        "that this turn's requests go out on a high-tier model (harmonic-forge#1250).")
    SELF_CHECK = ("Session: read the exact model id in your own system prompt. If it is an Opus or "
                  "Fable model, proceed, and do not ask the operator to run /model. This message "
                  "blocks nothing. If the id is not an Opus or Fable model, do not start these, and "
                  "ask the operator to run /model opus (or /model fable) and resend.")
    UNCONFIRMED_BLOCK = ("No marker could be written, so this prompt is blocked. Resend it. If the "
                         "block repeats, check that the route-floor marker directory is writable, "
                         "or relaunch the lane with LANE_MODEL set. Running /model does not clear "
                         "this block.")
    NOT_A_TRIGGER = "Belt/task notification not blocked (it is not a trigger). "
    WRITE_FAILED = ("Belt event not blocked. No route-floor marker could be written, so this "
                    "turn's requests are not raised. ")
    RAISED = ("{reason}: this session ({model}) is raised, and its requests go out on a "
              "high-tier model. The footer still shows the launch model (harmonic-forge#1250).")

    def _advisory(self, lead, reason, model):
        message = (lead + reason + ". " + self.UNCONFIRMED_HIGH.format(model=model) + "\n"
                   + self.SELF_CHECK + " (harmonic-forge#656)")
        return {"systemMessage": message,
                "hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                       "additionalContext": message}}

    def test_an_untrusted_high_reading_on_a_notification_warns(self):
        """harmonic-forge#1573 AC1: the session is told to read its own model id."""
        for line, reason in (
                (f"{HRSE}#1830 left-queue-for-l2", f"{HRSE}#1830 is Tier deep"),
                (f"{HRSE}#1830 queued-for-l2 kind=handoff\n{HRSE}#1831 queued-for-l2 kind=handoff",
                 f"{HRSE}#1830 is Tier deep; {HRSE}#1831 is Tier deep")):
            for model in ("claude-opus-5", "claude-fable-5"):
                with self.subTest(line=line, model=model):
                    out, _ = self._run(self._event(line), model,
                                       {(HRSE, 1830): "deep", (HRSE, 1831): "deep"})
                    self.assertEqual(out, self._advisory(self.NOT_A_TRIGGER, reason, model))
                    self.assertFalse(self._marked())
        # A lone queued-for-l2 event is a trigger: a raise is tried, and here it fails.
        for model in ("claude-opus-5", "claude-fable-5"):
            with self.subTest(line="lone queued-for-l2, write fails", model=model):
                with patch.object(t.route_floor_marker, "write", return_value=False):
                    out, _ = self._run(
                        self._event(f"{HRSE}#1830 queued-for-l2 kind=handoff owes=implement"),
                        model, {(HRSE, 1830): "deep"})
                self.assertEqual(out, self._advisory(self.WRITE_FAILED, f"{HRSE}#1830 is Tier deep",
                                                     model))
                self.assertFalse(self._marked())

    def test_a_trusted_low_notification_keeps_its_wording(self):
        """harmonic-forge#1573 AC3: an eligible Sonnet session is not told to self-check."""
        out, _ = self._run(self._event(f"{HRSE}#1830 left-queue-for-l2"), "claude-sonnet-5",
                           {(HRSE, 1830): "deep"})
        self.assertNotIn("decision", out)
        self.assertIn("Do NOT start", out["systemMessage"])
        self.assertNotIn("read the exact model id", json.dumps(out))

    def test_no_output_says_read_from_a_raise(self):
        """harmonic-forge#1573 AC4."""
        refs = " ".join(f"H{1100 + i}" for i in range(t._MAX_TIER_READS + 1))
        past_cap = {(HRSE, 1100 + i): "fast" for i in range(t._MAX_TIER_READS)}
        cases = (("deep", "H1830", {(HRSE, 1830): "deep"}),
                 ("unreadable", "H1830", {(HRSE, 1830): "FAIL"}),
                 ("past the cap", refs, past_cap))
        for name, named, tiers in cases:
            for kind in ("typed", "notification"):
                prompt = (f"Plan {named}" if kind == "typed" else self._event(
                    "\n".join(f"{HRSE}#{ref[1:]} queued-for-l2 kind=handoff" for ref in named.split())))
                for write in (True, False):
                    with self.subTest(case=name, kind=kind, write=write):
                        t.route_floor_marker.clear(self.SID)
                        if write:
                            out, _ = self._run(prompt, "claude-opus-5", tiers)
                        else:
                            with patch.object(t.route_floor_marker, "write", return_value=False):
                                out, _ = self._run(prompt, "claude-opus-5", tiers)
                        self.assertIsNotNone(out)
                        self.assertNotIn("read from a raise", json.dumps(out))

    UNTRUSTED = "untrusted_high"
    #: harmonic-forge#1573 AC5: every distinct output 178ba5f gave on a row whose reading is
    #: not untrusted_high, recorded from a `git archive 178ba5f` copy before the change.
    OUTPUTS_AT_178BA5F = (
        {
         'systemMessage': ('vitalharmony/hrse#1830 is Tier deep: this session (claude-sonnet-5) '
                           'is raised, and its requests go out on a high-tier model. The footer '
                           'still shows the launch model (harmonic-forge#1250).'),
        },
        {
         'decision': 'block',
         'reason': ('Tier for vitalharmony/hrse#1830 could not be read (HTTP 403: API rate limit '
                    'exceeded); this session is claude-sonnet-5. Run /model opus (or /model '
                    'fable) and resend, wait for the rate-limit reset and resend, or relaunch '
                    'the lane with LANE_MODEL set. (harmonic-forge#656)'),
        },
        {
         'systemMessage': ("Route floor cleared: this session's requests go back to its launch "
                           'model (harmonic-forge#1250).'),
        },
        {
         'decision': 'block',
         'reason': ('Too many issue references to check -- resend naming fewer issues (at most 6 '
                    'are read; this session is claude-sonnet-5; not checked: '
                    'vitalharmony/hrse#1106). (harmonic-forge#656)'),
        },
        None,
        {
         'decision': 'block',
         'reason': ('vitalharmony/hrse#1830 is Tier deep; this session is claude-sonnet-5. Run '
                    '/model opus (or /model fable) and resend. (harmonic-forge#656)'),
        },
        {
         'systemMessage': ('Tier for vitalharmony/hrse#1830 could not be read (HTTP 403: API '
                           'rate limit exceeded).'),
        },
        {
         'systemMessage': ('Tier not checked (more than 6 issue references in one prompt): '
                           'vitalharmony/hrse#1106.'),
        },
        {
         'systemMessage': ('Belt/task notification not blocked (it is not a trigger). Do NOT '
                           'start these on this model:\nTier for vitalharmony/hrse#1830 could '
                           'not be read (HTTP 403: API rate limit exceeded); this session is '
                           'claude-sonnet-5. Run /model opus (or /model fable) and resend, wait '
                           'for the rate-limit reset and resend, or relaunch the lane with '
                           'LANE_MODEL set. (harmonic-forge#656)'),
         'hookSpecificOutput': {
          'hookEventName': 'UserPromptSubmit',
          'additionalContext': ('Belt/task notification not blocked (it is not a trigger). Do '
                                'NOT start these on this model:\nTier for vitalharmony/hrse#1830 '
                                'could not be read (HTTP 403: API rate limit exceeded); this '
                                'session is claude-sonnet-5. Run /model opus (or /model fable) '
                                'and resend, wait for the rate-limit reset and resend, or '
                                'relaunch the lane with LANE_MODEL set. (harmonic-forge#656)'),
         },
        },
        {
         'systemMessage': ('Belt/task notification not blocked (it is not a trigger). Do NOT '
                           'start these on this model:\nvitalharmony/hrse#1830 is Tier deep; '
                           'this session is claude-sonnet-5. Run /model opus (or /model fable) '
                           'and resend. (harmonic-forge#656)'),
         'hookSpecificOutput': {
          'hookEventName': 'UserPromptSubmit',
          'additionalContext': ('Belt/task notification not blocked (it is not a trigger). Do '
                                'NOT start these on this model:\nvitalharmony/hrse#1830 is Tier '
                                'deep; this session is claude-sonnet-5. Run /model opus (or '
                                '/model fable) and resend. (harmonic-forge#656)'),
         },
        },
    )
    #: (kind, model, marker, tier, output index or UNTRUSTED, route_floor_marker.write calls,
    #: marker after), every value recorded against 178ba5f. An UNTRUSTED row's output is
    #: `_untrusted_expected`'s literal text instead; its write count and marker are 178ba5f's.
    AT_178BA5F = (
        ('typed', 'claude-sonnet-5', 'present', 'deep', 0, 1, True),
        ('typed', 'claude-sonnet-5', 'present', 'unreadable', 1, 0, True),
        ('typed', 'claude-sonnet-5', 'present', 'fast', 2, 0, False),
        ('typed', 'claude-sonnet-5', 'present', 'past-cap', 3, 0, True),
        ('typed', 'claude-sonnet-5', 'absent', 'deep', 0, 1, True),
        ('typed', 'claude-sonnet-5', 'absent', 'unreadable', 1, 0, False),
        ('typed', 'claude-sonnet-5', 'absent', 'fast', 4, 0, False),
        ('typed', 'claude-sonnet-5', 'absent', 'past-cap', 3, 0, False),
        ('typed', 'claude-sonnet-5', 'write-fails', 'deep', 5, 1, False),
        ('typed', 'claude-sonnet-5', 'write-fails', 'unreadable', 1, 0, False),
        ('typed', 'claude-sonnet-5', 'write-fails', 'fast', 4, 0, False),
        ('typed', 'claude-sonnet-5', 'write-fails', 'past-cap', 3, 0, False),
        ('typed', 'claude-opus-5', 'present', 'deep', 4, 0, True),
        ('typed', 'claude-opus-5', 'present', 'unreadable', 6, 0, True),
        ('typed', 'claude-opus-5', 'present', 'fast', 2, 0, False),
        ('typed', 'claude-opus-5', 'present', 'past-cap', 7, 0, True),
        ('typed', 'claude-opus-5', 'absent', 'deep', UNTRUSTED, 1, True),
        ('typed', 'claude-opus-5', 'absent', 'unreadable', UNTRUSTED, 1, True),
        ('typed', 'claude-opus-5', 'absent', 'fast', UNTRUSTED, 0, False),
        ('typed', 'claude-opus-5', 'absent', 'past-cap', UNTRUSTED, 1, True),
        ('typed', 'claude-opus-5', 'write-fails', 'deep', UNTRUSTED, 1, False),
        ('typed', 'claude-opus-5', 'write-fails', 'unreadable', UNTRUSTED, 1, False),
        ('typed', 'claude-opus-5', 'write-fails', 'fast', UNTRUSTED, 0, False),
        ('typed', 'claude-opus-5', 'write-fails', 'past-cap', UNTRUSTED, 1, False),
        ('typed', 'claude-fable-5', 'present', 'deep', 4, 0, True),
        ('typed', 'claude-fable-5', 'present', 'unreadable', 6, 0, True),
        ('typed', 'claude-fable-5', 'present', 'fast', 2, 0, False),
        ('typed', 'claude-fable-5', 'present', 'past-cap', 7, 0, True),
        ('typed', 'claude-fable-5', 'absent', 'deep', UNTRUSTED, 1, True),
        ('typed', 'claude-fable-5', 'absent', 'unreadable', UNTRUSTED, 1, True),
        ('typed', 'claude-fable-5', 'absent', 'fast', UNTRUSTED, 0, False),
        ('typed', 'claude-fable-5', 'absent', 'past-cap', UNTRUSTED, 1, True),
        ('typed', 'claude-fable-5', 'write-fails', 'deep', UNTRUSTED, 1, False),
        ('typed', 'claude-fable-5', 'write-fails', 'unreadable', UNTRUSTED, 1, False),
        ('typed', 'claude-fable-5', 'write-fails', 'fast', UNTRUSTED, 0, False),
        ('typed', 'claude-fable-5', 'write-fails', 'past-cap', UNTRUSTED, 1, False),
        ('lone-queued', 'claude-sonnet-5', 'present', 'deep', 0, 1, True),
        ('lone-queued', 'claude-sonnet-5', 'present', 'unreadable', 8, 0, True),
        ('lone-queued', 'claude-sonnet-5', 'present', 'fast', 2, 0, False),
        ('lone-queued', 'claude-sonnet-5', 'absent', 'deep', 0, 1, True),
        ('lone-queued', 'claude-sonnet-5', 'absent', 'unreadable', 8, 0, False),
        ('lone-queued', 'claude-sonnet-5', 'absent', 'fast', 4, 0, False),
        ('lone-queued', 'claude-sonnet-5', 'write-fails', 'deep', 9, 1, False),
        ('lone-queued', 'claude-sonnet-5', 'write-fails', 'unreadable', 8, 0, False),
        ('lone-queued', 'claude-sonnet-5', 'write-fails', 'fast', 4, 0, False),
        ('lone-queued', 'claude-opus-5', 'present', 'deep', 4, 0, True),
        ('lone-queued', 'claude-opus-5', 'present', 'unreadable', 6, 0, True),
        ('lone-queued', 'claude-opus-5', 'present', 'fast', 2, 0, False),
        ('lone-queued', 'claude-opus-5', 'absent', 'deep', UNTRUSTED, 1, True),
        ('lone-queued', 'claude-opus-5', 'absent', 'unreadable', UNTRUSTED, 1, True),
        ('lone-queued', 'claude-opus-5', 'absent', 'fast', UNTRUSTED, 0, False),
        ('lone-queued', 'claude-opus-5', 'write-fails', 'deep', UNTRUSTED, 1, False),
        ('lone-queued', 'claude-opus-5', 'write-fails', 'unreadable', UNTRUSTED, 1, False),
        ('lone-queued', 'claude-opus-5', 'write-fails', 'fast', UNTRUSTED, 0, False),
        ('lone-queued', 'claude-fable-5', 'present', 'deep', 4, 0, True),
        ('lone-queued', 'claude-fable-5', 'present', 'unreadable', 6, 0, True),
        ('lone-queued', 'claude-fable-5', 'present', 'fast', 2, 0, False),
        ('lone-queued', 'claude-fable-5', 'absent', 'deep', UNTRUSTED, 1, True),
        ('lone-queued', 'claude-fable-5', 'absent', 'unreadable', UNTRUSTED, 1, True),
        ('lone-queued', 'claude-fable-5', 'absent', 'fast', UNTRUSTED, 0, False),
        ('lone-queued', 'claude-fable-5', 'write-fails', 'deep', UNTRUSTED, 1, False),
        ('lone-queued', 'claude-fable-5', 'write-fails', 'unreadable', UNTRUSTED, 1, False),
        ('lone-queued', 'claude-fable-5', 'write-fails', 'fast', UNTRUSTED, 0, False),
        ('other-notification', 'claude-sonnet-5', 'present', 'deep', 9, 0, True),
        ('other-notification', 'claude-sonnet-5', 'present', 'unreadable', 8, 0, True),
        ('other-notification', 'claude-sonnet-5', 'present', 'fast', 4, 0, True),
        ('other-notification', 'claude-sonnet-5', 'absent', 'deep', 9, 0, False),
        ('other-notification', 'claude-sonnet-5', 'absent', 'unreadable', 8, 0, False),
        ('other-notification', 'claude-sonnet-5', 'absent', 'fast', 4, 0, False),
        ('other-notification', 'claude-sonnet-5', 'write-fails', 'deep', 9, 0, False),
        ('other-notification', 'claude-sonnet-5', 'write-fails', 'unreadable', 8, 0, False),
        ('other-notification', 'claude-sonnet-5', 'write-fails', 'fast', 4, 0, False),
        ('other-notification', 'claude-opus-5', 'present', 'deep', 4, 0, True),
        ('other-notification', 'claude-opus-5', 'present', 'unreadable', 6, 0, True),
        ('other-notification', 'claude-opus-5', 'present', 'fast', 4, 0, True),
        ('other-notification', 'claude-opus-5', 'absent', 'deep', UNTRUSTED, 0, False),
        ('other-notification', 'claude-opus-5', 'absent', 'unreadable', UNTRUSTED, 0, False),
        ('other-notification', 'claude-opus-5', 'absent', 'fast', UNTRUSTED, 0, False),
        ('other-notification', 'claude-opus-5', 'write-fails', 'deep', UNTRUSTED, 0, False),
        ('other-notification', 'claude-opus-5', 'write-fails', 'unreadable', UNTRUSTED, 0, False),
        ('other-notification', 'claude-opus-5', 'write-fails', 'fast', UNTRUSTED, 0, False),
        ('other-notification', 'claude-fable-5', 'present', 'deep', 4, 0, True),
        ('other-notification', 'claude-fable-5', 'present', 'unreadable', 6, 0, True),
        ('other-notification', 'claude-fable-5', 'present', 'fast', 4, 0, True),
        ('other-notification', 'claude-fable-5', 'absent', 'deep', UNTRUSTED, 0, False),
        ('other-notification', 'claude-fable-5', 'absent', 'unreadable', UNTRUSTED, 0, False),
        ('other-notification', 'claude-fable-5', 'absent', 'fast', UNTRUSTED, 0, False),
        ('other-notification', 'claude-fable-5', 'write-fails', 'deep', UNTRUSTED, 0, False),
        ('other-notification', 'claude-fable-5', 'write-fails', 'unreadable', UNTRUSTED, 0, False),
        ('other-notification', 'claude-fable-5', 'write-fails', 'fast', UNTRUSTED, 0, False),
    )

    REASONS = {"deep": f"{HRSE}#1830 is Tier deep",
               "unreadable": f"Tier for {HRSE}#1830 could not be read (HTTP 403: API rate limit exceeded)",
               "past-cap": f"Tier not checked for {HRSE}#1106"}

    def _untrusted_expected(self, kind, model, marker, tier):
        """The literal output of an untrusted_high row: an Opus or Fable reading with no marker."""
        if tier == "fast":
            return None
        reason = self.REASONS[tier]
        if kind == "other-notification":
            return self._advisory(self.NOT_A_TRIGGER, reason, model)
        if marker == "absent":
            return {"systemMessage": self.RAISED.format(reason=reason, model=model)}
        if kind == "lone-queued":
            return self._advisory(self.WRITE_FAILED, reason, model)
        return {"decision": "block",
                "reason": f"{reason}. {self.UNCONFIRMED_HIGH.format(model=model)} "
                          f"{self.UNCONFIRMED_BLOCK} (harmonic-forge#656)"}

    def test_decisions_and_marker_state_are_unchanged_from_178ba5f(self):
        """harmonic-forge#1573 AC5: every row's full output, write calls and marker state.

        A row whose reading is not untrusted_high must give 178ba5f's output byte for byte; an
        untrusted_high row gives its literal new wording. Every row makes 178ba5f's number of
        route_floor_marker.write calls and leaves 178ba5f's marker state."""
        cap = t._MAX_TIER_READS
        prompts = {"typed": "Implement H1830",
                   "lone-queued": self._event(f"{HRSE}#1830 queued-for-l2 kind=handoff owes=implement"),
                   "other-notification": self._event(f"{HRSE}#1830 left-queue-for-l2")}
        tiers = {"deep": "deep", "unreadable": "FAIL", "fast": "fast"}
        self.assertEqual(len(self.AT_178BA5F), 3 * 3 * 3 * 3 + 3 * 3)
        real_write = t.route_floor_marker.write
        for kind, model, marker, tier, at_178ba5f, writes, marked in self.AT_178BA5F:
            with self.subTest(kind=kind, model=model, marker=marker, tier=tier):
                untrusted = model != "claude-sonnet-5" and marker != "present"
                self.assertEqual(at_178ba5f == self.UNTRUSTED, untrusted)
                t.route_floor_marker.clear(self.SID)
                if marker == "present":
                    self._mark()
                if tier == "past-cap":
                    prompt = "Implement " + " ".join(f"H{1100 + i}" for i in range(cap + 1))
                    tier_map = {(HRSE, 1100 + i): "fast" for i in range(cap)}
                else:
                    prompt, tier_map = prompts[kind], {(HRSE, 1830): tiers[tier]}
                calls = []

                def counting(session_id, calls=calls, fails=marker == "write-fails"):
                    calls.append(session_id)
                    return False if fails else real_write(session_id)

                with patch.object(t.route_floor_marker, "write", side_effect=counting):
                    out, _ = self._run(prompt, model, tier_map)
                expected = (self._untrusted_expected(kind, model, marker, tier) if untrusted
                            else self.OUTPUTS_AT_178BA5F[at_178ba5f])
                self.assertEqual(out, expected)
                self.assertEqual(len(calls), writes)
                self.assertEqual(self._marked(), marked)

    def test_a_trusted_reading_is_unchanged(self):
        self._mark()
        out, _ = self._run("Plan H1830", "claude-opus-5", {(HRSE, 1830): "FAIL"})
        self.assertNotIn("decision", out)
        self.assertNotIn("is raised", out["systemMessage"])
        out, _ = self._run("Plan H1830", "claude-opus-5", {(HRSE, 1830): "FAIL"}, extra_env={})
        self.assertNotIn("decision", out)

    def test_a_clear_says_so(self):
        self._mark()
        out, _ = self._run("Implement H1830", "claude-opus-5", {(HRSE, 1830): "fast"})
        self.assertFalse(self._marked())
        self.assertIn("Route floor cleared", out["systemMessage"])

    def test_a_line_that_only_mentions_the_token_is_not_an_assignment(self):
        line = f"{HRSE}#1830 l3 — Lane 3 Test Spec: belt showed queued-for-l2 twice"
        out, _ = self._run(self._event(line), "claude-sonnet-5", {(HRSE, 1830): "deep"})
        self.assertIn("Do NOT start", out["systemMessage"])
        self.assertFalse(self._marked())
        self._mark()
        self._run(self._event(line), "claude-opus-5", {(HRSE, 1830): "fast"})
        self.assertTrue(self._marked())

    def test_two_events_or_two_notifications_are_not_one_assignment(self):
        queued = f"<event>{HRSE}#1830 queued-for-l2 kind=handoff</event>"
        for prompt in (
            f"<task-notification>\n{queued}\n<event>{HRSE}#1830 left-queue-for-l2</event>\n</task-notification>",
            f"<task-notification>\n{queued}\n</task-notification>\n"
            f"<task-notification>\n<summary>done {HRSE}#1830</summary>\n</task-notification>",
        ):
            with self.subTest(prompt=prompt[:60]):
                out, _ = self._run(prompt, "claude-sonnet-5", {(HRSE, 1830): "deep"})
                self.assertFalse(self._marked())
                self.assertNotIn("is raised", json.dumps(out))

    def test_a_session_already_raised_writes_and_says_nothing_more(self):
        self._mark()
        with patch.object(t.route_floor_marker, "write") as write:
            out, _ = self._run("Plan H1830", "claude-opus-5", {(HRSE, 1830): "deep"})
        write.assert_not_called()
        self.assertIsNone(out)

    def test_a_high_reading_with_no_signal_or_another_lane_stays_silent(self):
        for lane, extra in (("2", {}), ("1", self.ELIGIBLE)):
            with self.subTest(lane=lane, extra=extra):
                out, _ = self._run("Plan H1830", "claude-opus-5", {(HRSE, 1830): "deep"}, lane=lane, extra_env=extra)
                self.assertIsNone(out)
                self.assertFalse(self._marked())

    def test_a_high_reading_whose_write_fails_blocks(self):
        with patch.object(t.route_floor_marker, "write", return_value=False):
            out, _ = self._run("Plan H1830", "claude-opus-5", {(HRSE, 1830): "deep"})
        self.assertEqual(out["decision"], "block")

    def test_a_high_reading_on_an_other_notification_writes_nothing(self):
        out, _ = self._run(self._event(f"{HRSE}#1830 left-queue-for-l2"), "claude-opus-5", {(HRSE, 1830): "deep"})
        self.assertIn("read the exact model id in your own system prompt", out["systemMessage"])
        self.assertNotIn("Do NOT start", out["systemMessage"])
        self.assertFalse(self._marked())

    def test_ac4_no_signal_or_another_lane_blocks(self):
        for lane, extra in (("2", {}), ("1", self.ELIGIBLE)):
            with self.subTest(lane=lane, extra=extra):
                out, _ = self._run("Implement H1830", "claude-sonnet-5", {(HRSE, 1830): "deep"},
                                   lane=lane, extra_env=extra)
                self.assertEqual(out["decision"], "block")
                self.assertFalse(self._marked())

    def test_ac4_a_failed_write_blocks(self):
        with patch.object(t.route_floor_marker, "write", return_value=False):
            out, _ = self._run("Implement H1830", "claude-sonnet-5", {(HRSE, 1830): "deep"})
        self.assertEqual(out["decision"], "block")

    def test_ac4_no_session_id_blocks(self):
        out, _ = self._run("Implement H1830", "claude-sonnet-5", {(HRSE, 1830): "deep"}, session_id=None)
        self.assertEqual(out["decision"], "block")

    def test_ac4_an_unreadable_tier_blocks(self):
        out, _ = self._run("Implement H1830", "claude-sonnet-5", {(HRSE, 1830): "FAIL"})
        self.assertEqual(out["decision"], "block")
        self.assertFalse(self._marked())

    def test_ac4_refs_past_the_cap_block(self):
        tiers = {(HRSE, n): "deep" for n in range(1100, 1108)}
        out, _ = self._run("Plan " + ", ".join(f"H{n}" for n in range(1100, 1108)), "claude-sonnet-5", tiers)
        self.assertEqual(out["decision"], "block")
        self.assertFalse(self._marked())

    def test_ac4_lane_model_still_skips(self):
        out, _ = self._run("Implement H1830", "claude-sonnet-5", {(HRSE, 1830): "deep"},
                           extra_env={**self.ELIGIBLE, "LANE_MODEL": "sonnet"})
        self.assertIn("LANE_MODEL", out["systemMessage"])
        self.assertFalse(self._marked())

    def test_ac6_a_typed_prompt_clears_on_fast_standard_or_no_tier(self):
        for tier in ("fast", "standard", None):
            with self.subTest(tier=tier):
                self._mark()
                self._run("Implement H1830", "claude-opus-5", {(HRSE, 1830): tier})
                self.assertFalse(self._marked())

    def test_ac6_a_raised_session_reading_high_still_clears(self):
        self._mark()
        self._run("Implement H1830", "claude-opus-5", {(HRSE, 1830): "fast"})
        self.assertFalse(self._marked())

    def test_ac6_a_deep_or_unknown_ref_leaves_it(self):
        for tiers in ({(HRSE, 1100): "deep", (HRSE, 1101): "fast"}, {(HRSE, 1100): "FAIL", (HRSE, 1101): "fast"},
                      {(HRSE, 1100): model_tier_gate.NOT_AN_ISSUE, (HRSE, 1101): "fast"},
                      {(HRSE, 1100): t.NO_BOARD, (HRSE, 1101): "fast"}):
            with self.subTest(tiers=tiers):
                self._mark()
                self._run("Plan H1100 then H1101", "claude-opus-5", tiers)
                self.assertTrue(self._marked())

    def test_ac6_refs_past_the_cap_leave_it(self):
        self._mark()
        tiers = {(HRSE, n): "fast" for n in range(1100, 1108)}
        out, _ = self._run("Plan " + ", ".join(f"H{n}" for n in range(1100, 1108)), "claude-opus-5", tiers)
        self.assertTrue(self._marked())
        # Not cleared and then raised again: the marker was never touched.
        self.assertNotIn("Route floor cleared", json.dumps(out))

    def test_ac6_a_one_issue_queued_line_clears_a_belt_driven_lane(self):
        self._mark()
        self._run(self._event(f"{HRSE}#1830 queued-for-l2 kind=handoff"), "claude-opus-5", {(HRSE, 1830): "fast"})
        self.assertFalse(self._marked())

    def test_ac6_no_other_notification_clears(self):
        for line in (f"{HRSE}#1830 left-queue-for-l2", f"{HRSE}#1100 queued-for-l2 kind=x\n{HRSE}#1101 queued-for-l2 kind=x"):
            with self.subTest(line=line):
                self._mark()
                self._run(self._event(line), "claude-opus-5", {(HRSE, 1830): "fast", (HRSE, 1100): "fast", (HRSE, 1101): "fast"})
                self.assertTrue(self._marked())

    def test_each_tier_is_read_once_for_the_clear_and_the_decision(self):
        self._mark()
        _, fake = self._run("Implement H1830", "claude-opus-5", {(HRSE, 1830): "fast"})
        self.assertEqual(fake.calls, [(HRSE, 1830)])

    def test_ac8_a_raised_session_gets_no_downshift_suggestion(self):
        self._mark()
        out, _ = self._run("Plan H1100 then H1101", "claude-opus-5", {(HRSE, 1100): model_tier_gate.NOT_AN_ISSUE, (HRSE, 1101): "fast"})
        self.assertNotIn("/model sonnet", json.dumps(out))
        clearing, _ = self._run("Implement H1830", "claude-opus-5", {(HRSE, 1830): "fast"})
        self.assertFalse(self._marked())
        self.assertNotIn("/model sonnet", json.dumps(clearing))
        # With the mod and no marker, a high reading is not a high session: nothing to lower.
        out, _ = self._run("Implement H1830", "claude-opus-5", {(HRSE, 1830): "fast"})
        self.assertNotIn("/model sonnet", json.dumps(out))
        # harmonic-forge#1777 AC4: an unmodded high session gets no suggestion either.
        out, _ = self._run("Implement H1830", "claude-opus-5", {(HRSE, 1830): "fast"}, extra_env={})
        self.assertIsNone(out)


if __name__ == "__main__":
    unittest.main()
