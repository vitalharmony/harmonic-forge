#!/usr/bin/env python3
"""harmonic-forge#834 AC7: the per-issue preclose pass cap, and (harmonic-forge
#1077) change-identity acceptance: exact head SHA or a clean merge-tree replay,
never patch-id.

Runs the real `preclose_check` plan/complete against a scratch git repo
(`ScratchRepo`, from `test_preclose_check.py`) and the real merge hook's
receipt check, so the two enforcement points are proven to agree on one
receipt shape rather than each against its own mock.
"""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "hooks"))

import preclose_passes  # noqa: E402
from test_preclose_check import ANCHORED, CROSS, FALLBACK, ScratchRepo, _Args, bound, git, preclose  # noqa: E402

import block_missing_preclose_inspection as hook  # noqa: E402

REPO, ISSUE = "vitalharmony/hrse", 1208
SURVIVOR = [ANCHORED]


@contextlib.contextmanager
def exact_head_gate():
    """harmonic-forge#1757: the merge gate now fetches its cache clone and
    checks the recorded merge base on every identity-bearing acceptance. For
    a test about which head a receipt accepts, not about the fetch: a clone
    path that does not exist (so only an exact head is accepted, as before)
    and a base check that passes. `HookMergeBaseTests` tests the real ones."""
    with patch.object(hook, "_cache_checkout",
                      return_value=("/nonexistent/clone.git", time.monotonic() + 60)), \
            patch.object(hook, "_base_on_main", return_value=None):
        yield


class PassCapTests(ScratchRepo):
    def run_pass(self, relpath: str, findings: list | None = None, force: bool = False) -> None:
        self.commit(relpath)
        self.plan(tier="fast", force=force)
        self.complete(findings=findings, not_triggered=bool(findings), force=force)

    def receipt(self) -> dict:
        return preclose.find_receipt(REPO, ISSUE)

    def rebase_onto_moved_base(self) -> None:
        """Main moves under the branch: an unrelated commit on `base`, then a
        rebase. New head SHA, identical `base...head` diff."""
        git("checkout", "-q", "base", cwd=self.repo)
        (self.repo / "unrelated.txt").write_text("u\n")
        git("add", "-A", cwd=self.repo)
        git("commit", "-qm", "unrelated", cwd=self.repo)
        git("checkout", "-q", "main", cwd=self.repo)
        git("rebase", "-q", "base", cwd=self.repo)

    def test_receipt_records_count_survivors_and_change_identity(self) -> None:
        self.run_pass("scripts/a.py", SURVIVOR)
        stored = self.receipt()
        self.assertEqual(stored["pass_count"], 1)
        self.assertEqual(stored["surviving_findings"], 1)
        identity = preclose_passes.change_identity(None, "HEAD", "base")
        self.assertEqual(stored["reviewed_change_identity"], identity)
        self.assertEqual(stored["pass_history"][-1]["change_identity"], identity)
        self.assertNotIn("reviewed_patch_id", stored)

    def test_planning_a_second_pass_does_not_reset_the_count(self) -> None:
        self.run_pass("scripts/a.py", SURVIVOR)
        self.commit("scripts/b.py")
        self.plan(tier="fast")
        self.assertEqual(self.receipt()["status"], "planned")
        self.assertEqual(self.receipt()["pass_count"], 1)

    def test_clean_rebase_is_not_a_new_pass(self) -> None:
        self.run_pass("scripts/a.py")
        self.rebase_onto_moved_base()
        with self.assertRaises(SystemExit) as caught:
            self.plan(tier="fast")
        self.assertIn("clean replay", str(caught.exception))
        self.assertEqual(self.receipt()["pass_count"], 1)

    def test_third_pass_with_survivors_on_both_names_sticky_wicket(self) -> None:
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        self.commit("scripts/c.py")
        with self.assertRaises(SystemExit) as caught:
            self.plan(tier="fast")
        self.assertIn("sticky-wicket", str(caught.exception))

    def test_third_pass_after_a_clean_pass_escalates_to_the_operator(self) -> None:
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py")
        self.commit("scripts/c.py")
        with self.assertRaises(SystemExit) as caught:
            self.plan(tier="fast")
        message = str(caught.exception)
        self.assertIn("Escalate to the operator", message)
        self.assertNotIn("sticky-wicket", message)

    def test_complete_is_capped_too(self) -> None:
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        self.commit("scripts/c.py")
        with self.assertRaises(SystemExit):
            self.complete(findings=SURVIVOR, not_triggered=True)

    def record_post_verdict(self) -> None:
        """What `--post-verdict` writes, minus the cross-family call itself."""
        prior = self.receipt()
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()
        preclose.write_receipt(REPO, ISSUE, preclose_passes.reviewed_head(prior), 1, "complete",
                               extra=preclose_passes.post_verdict_fields(
                                   prior, "base", head, None, "Red-team provenance: cross-family (x)", 0))

    def test_force_bypasses_and_records_pass_three(self) -> None:
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        self.commit("scripts/c.py")
        self.record_post_verdict()
        self.plan(tier="fast", force=True)
        self.complete(findings=SURVIVOR, not_triggered=True, force=True)
        self.assertEqual(self.receipt()["pass_count"], 3)

    def test_force_in_the_sticky_wicket_case_needs_the_post_verdict_check(self) -> None:
        """harmonic-forge#838 AC5."""
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        self.commit("scripts/c.py")
        with self.assertRaises(SystemExit) as refused:
            self.plan(tier="fast", force=True)
        self.assertIn("--post-verdict", str(refused.exception))

    def test_force_at_the_pass_two_head_needs_no_post_verdict_check(self) -> None:
        """harmonic-forge#1294 AC1: a PATCH verdict that changes nothing leaves
        no patch for the post-verdict check to read, so --force at the pass-2
        head itself is not refused for want of one."""
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        self.complete(findings=SURVIVOR, not_triggered=True, force=True)
        receipt = self.receipt()
        self.assertEqual(receipt["pass_count"], 3)
        self.assertNotIn("post_verdict_check", receipt)

    def test_post_verdict_refusal_accepts_a_clean_replay_of_the_pass_two_head(self) -> None:
        """harmonic-forge#1294: the function waives the check for a clean replay
        too. Production cannot reach it with a grant, which binds to the exact
        pass-2 SHA; this is the one test that exercises `main_ref`."""
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        self.rebase_onto_moved_base()
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()
        self.assertIsNone(preclose_passes.post_verdict_refusal(
            self.receipt(), head, REPO, ISSUE, "base"))
        self.assertIsNotNone(preclose_passes.post_verdict_refusal(
            self.receipt(), head, REPO, ISSUE, "no-such-ref"))

    def test_check_pass_cap_passes_its_main_ref_to_the_waiver(self) -> None:
        """harmonic-forge#1294: the cap check hands its own base to the waiver,
        so a clean replay against that base is not refused for a post-verdict
        check (the grant check that follows is a separate gate)."""
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        self.rebase_onto_moved_base()
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()
        preclose.check_pass_cap(REPO, ISSUE, head, "base", True)

    def test_post_verdict_check_is_not_a_pass_and_survives_later_writes(self) -> None:
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        before = self.receipt()
        self.commit("scripts/c.py")
        self.record_post_verdict()
        after = self.receipt()
        self.assertEqual(after["pass_count"], 2)
        self.assertEqual(preclose_passes.reviewed_head(after), preclose_passes.reviewed_head(before))
        self.plan(tier="fast", force=True)
        self.assertIn("post_verdict_check", self.receipt())

    def post_verdict(self, base: str, findings: list | None = None) -> None:
        """The real `--post-verdict` entry point, with a structurally valid
        cross-family envelope (the same stand-in `complete()` uses)."""
        import json as _json
        envelope = Path(self.findings_file([])).with_name("pv-envelope.txt")
        envelope.write_text(_json.dumps(bound({
            "status": "ok", "label": CROSS, "report": {"assumptions": [{"verdict": "confirmed"}]},
            "family": "codex", "posture": "verify", "exit_code": 0, "caller_family": "claude",
            "target_family": "codex",
            "native": [{"type": "thread.started"}, {"type": "item.completed", "item": {"type": "agent_message"}}]})))
        preclose.post_verdict(_Args(repo=REPO, issue=ISSUE, base=base, head="HEAD", main="base",
                                    findings=self.findings_file(findings or []), envelope=str(envelope)))

    def head(self) -> str:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()

    def test_post_verdict_entry_point_unlocks_force_for_the_patch_only(self) -> None:
        """F838 preclose pass 1: the real entry point, bound to the pass-2 head."""
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        pass_two = self.head()
        self.commit("scripts/c.py")
        self.post_verdict(pass_two)
        receipt = self.receipt()
        self.assertEqual(receipt["post_verdict_check"]["base_sha"], pass_two)
        self.assertEqual(receipt["post_verdict_check"]["head_sha"], self.head())
        self.assertEqual(receipt["pass_count"], 2)
        self.plan(tier="fast", force=True)

    def test_post_verdict_refuses_a_base_other_than_the_pass_two_head(self) -> None:
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        self.commit("scripts/c.py")
        with self.assertRaises(SystemExit) as refused:
            self.post_verdict("base")  # the whole branch, not the patch
        self.assertIn("pass-2 head", str(refused.exception))
        self.assertNotIn("post_verdict_check", self.receipt())

    def test_post_verdict_refuses_an_empty_patch(self) -> None:
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        with self.assertRaises(SystemExit) as refused:
            self.post_verdict(self.head())
        self.assertIn("no patch", str(refused.exception))

    def test_post_verdict_outside_the_sticky_wicket_case_is_refused(self) -> None:
        self.run_pass("scripts/a.py", SURVIVOR)
        pass_one = self.head()
        self.commit("scripts/b.py")
        with self.assertRaises(SystemExit):
            self.post_verdict(pass_one)

    def test_post_verdict_accepts_a_survivor_without_mechanism(self) -> None:
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        pass_two = self.head()
        self.commit("scripts/c.py")
        self.post_verdict(pass_two, [{"anchor": "x.py:1", "scenario": "breaks"}])
        self.assertEqual(self.receipt()["post_verdict_check"]["surviving"], 1)

    def envelope(self, label: str = CROSS) -> str:
        import json as _json
        path = Path(self.findings_file([])).with_name("cli-envelope.txt")
        ok = label == CROSS
        body = {"status": "ok" if ok else "process-error", "label": label,
                "exit_code": 0 if ok else 1}
        if ok:
            body.update({"report": {"assumptions": [{"verdict": "confirmed"}]}, "family": "codex",
                         "posture": "verify", "caller_family": "claude", "target_family": "codex",
                         "native": [{"type": "thread.started"},
                                    {"type": "item.completed", "item": {"type": "agent_message"}}]})
        path.write_text(_json.dumps(bound(body)))
        return str(path)

    def cli_post_verdict(self, base: str, label: str = CROSS, resolved: list | None = None,
                         sha256: str | None = None, main: str = "base") -> None:
        """Through `main()`'s --post-verdict dispatch, not the function.
        harmonic-forge#1662: `resolved` adds one --resolved-path per entry, and
        `sha256` the --resolution-sha256 operator D92 requires with them."""
        argv = ["preclose_check.py", "--repo", REPO, "--issue", str(ISSUE), "--post-verdict",
                "--base", base, "--main", main, "--findings", self.findings_file([]),
                "--envelope", self.envelope(label), "--own-model", "claude-opus-5-5",
                "--cross-family-ms", "300"]
        for path in resolved or []:
            argv += ["--resolved-path", path]
        if sha256 is not None:
            argv += ["--resolution-sha256", sha256]
        with patch.object(sys, "argv", argv), self.assertRaises(SystemExit) as done:
            preclose.main()
        if done.exception.code not in (0, None):
            raise SystemExit(done.exception.code)

    def test_cli_accepts_a_patch_identical_base_after_a_rebase(self) -> None:
        """F838 sticky-wicket PATCH: Lane 1 rebases; the pass-2 commit is gone
        from the branch, and the rebased twin must still be accepted."""
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        pass_two = self.head()
        self.rebase_onto_moved_base()
        rebased_twin = self.head()
        self.assertNotEqual(rebased_twin, pass_two)
        self.commit("scripts/c.py")
        self.cli_post_verdict(rebased_twin)
        check = self.receipt()["post_verdict_check"]
        self.assertEqual((check["base_sha"], check["head_sha"]), (rebased_twin, self.head()))
        self.plan(tier="fast", force=True)

    def test_cli_refuses_a_fallback_envelope(self) -> None:
        """This check is the one refuter: a call that did not run is not a check."""
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        pass_two = self.head()
        self.commit("scripts/c.py")
        with self.assertRaises(SystemExit) as refused:
            self.cli_post_verdict(pass_two, label=FALLBACK)
        self.assertIn("cross-family call that ran", str(refused.exception))
        self.assertNotIn("post_verdict_check", self.receipt())

    def test_cli_refuses_an_empty_patch_between_distinct_commits(self) -> None:
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        pass_two = self.head()
        git("commit", "-q", "--allow-empty", "-m", "empty", cwd=self.repo)
        with self.assertRaises(SystemExit) as refused:
            self.cli_post_verdict(pass_two)
        self.assertIn("no patch", str(refused.exception))

    def test_force_after_a_clean_pass_needs_no_post_verdict_check(self) -> None:
        """The operator case is unchanged: AC5 is the sticky-wicket case only."""
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", [])
        self.commit("scripts/c.py")
        self.plan(tier="fast", force=True)

    def test_count_survives_an_archive_failure(self) -> None:
        """The archive swallows its own errors (harmonic-forge#826); break its
        import for the whole second pass and the count must still be 2."""
        self.run_pass("scripts/a.py", SURVIVOR)
        with patch.dict(sys.modules, {"archive": None}):
            self.run_pass("scripts/b.py", SURVIVOR)
        self.assertEqual(self.receipt()["pass_count"], 2)

    def test_legacy_receipt_without_a_count_is_one_pass(self) -> None:
        legacy = {"repo": REPO, "issue": ISSUE, "reviewed_sha": "old", "status": "complete",
                  "refuters": 3, "surviving_findings": 2}
        self.assertEqual(len(preclose_passes.history(legacy)), 1)
        self.assertEqual(preclose_passes.record(legacy, "new", "pid", 1)["pass_count"], 2)


class BoundEnvelopeCallSiteTests(ScratchRepo):
    """harmonic-forge#1699 pass 1: the binding check at the real `complete()`
    and `post_verdict()` call sites, from receipts those functions wrote. Each
    refusal test fails if a call site is replaced by `call_id = None`."""

    # PassCapTests' helpers, borrowed rather than inherited, so its tests do
    # not run twice.
    run_pass = PassCapTests.run_pass
    receipt = PassCapTests.receipt
    head = PassCapTests.head

    #: A call time after any pass these tests record, so a reused call id is
    #: refused by AC3(e) itself, never first by the call-time check (d).
    LATER = "2999-01-01T00:00:00Z"

    def write_envelope(self, *, head: str | None = None, call_id: str | None = None,
                       called_at: str | None = None, binding: bool = True,
                       note: str | None = None) -> str:
        import uuid
        self._envelopes = getattr(self, "_envelopes", 0) + 1
        path = Path(self.findings_file([])).with_name(f"bound-{self._envelopes}.txt")
        body = {"status": "ok", "label": CROSS, "report": {"assumptions": [{"verdict": "confirmed"}]},
                "family": "codex", "posture": "verify", "exit_code": 0, "caller_family": "claude",
                "target_family": "codex",
                "native": [{"type": "thread.started"},
                           {"type": "item.completed", "item": {"type": "agent_message"}}]}
        if note:  # changes the digest, never the call: a reformatted or edited copy
            body["note"] = note
        if binding:
            bound(body, head=head or self.head())
            body["binding"]["call_id"] = call_id or str(uuid.uuid4())
            if called_at:
                body["binding"]["called_at"] = called_at
        path.write_text(json.dumps(body))
        return str(path)

    def call_id(self, envelope: str) -> str:
        return json.loads(Path(envelope).read_text())["binding"]["call_id"]

    def run_complete(self, envelope: str, findings: list | None = None, force: bool = False) -> None:
        if force:
            self.grant_force()
        preclose.complete(_Args(repo=REPO, issue=ISSUE, base="base", head="HEAD",
                                findings=self.findings_file(findings or []), envelope=envelope,
                                not_triggered=False, cross_family=False, force=force,
                                threat_model="good-faith"))

    def run_post_verdict(self, base: str, envelope: str) -> None:
        preclose.post_verdict(_Args(repo=REPO, issue=ISSUE, base=base, head="HEAD", main="base",
                                    findings=self.findings_file([]), envelope=envelope))

    def receipt_bytes(self) -> bytes | None:
        path = preclose.receipt_path(REPO, ISSUE)
        return path.read_bytes() if path.exists() else None

    def grant_bytes(self) -> bytes:
        return (Path(os.environ["HOME"]) / ".claude" / "state" / "force" / f"H{ISSUE}.json").read_bytes()

    def test_complete_refuses_an_unbound_other_head_or_reused_envelope_recording_nothing(self) -> None:
        self.commit("scripts/a.py")
        self.plan(tier="fast")
        pass_one_head = self.head()
        first = self.write_envelope(called_at=self.LATER)
        self.run_complete(first)
        self.commit("scripts/b.py")
        self.plan(tier="fast")
        cases = {
            "no `binding`": lambda: self.write_envelope(binding=False),
            "was made at head": lambda: self.write_envelope(head=pass_one_head),
            "already recorded": lambda: self.write_envelope(call_id=self.call_id(first),
                                                            called_at=self.LATER, note="edited"),
        }
        for expected, make in cases.items():
            for force in (False, True):
                with self.subTest(expected=expected, force=force):
                    envelope = make()
                    if force:
                        self.grant_force()
                    grant = self.grant_bytes() if force else None
                    before = self.receipt_bytes()
                    with patch.object(preclose, "reserve_force_grant",
                                      wraps=preclose.reserve_force_grant) as reserve, \
                            self.assertRaises(SystemExit) as refused:
                        preclose.complete(_Args(
                            repo=REPO, issue=ISSUE, base="base", head="HEAD",
                            findings=self.findings_file([]), envelope=envelope,
                            not_triggered=False, cross_family=False, force=force,
                            threat_model="good-faith"))
                    self.assertIn(expected, str(refused.exception))
                    self.assertIn("Nothing recorded", str(refused.exception))
                    self.assertEqual(self.receipt_bytes(), before)
                    reserve.assert_not_called()
                    if force:
                        self.assertEqual(self.grant_bytes(), grant)

    def test_complete_records_the_envelope_call_id(self) -> None:
        """AC4: a receipt `complete()` wrote carries the call id."""
        self.commit("scripts/a.py")
        self.plan(tier="fast")
        envelope = self.write_envelope()
        self.run_complete(envelope)
        self.assertEqual(self.receipt()["pass_history"][-1]["cross_family_call_id"],
                         self.call_id(envelope))

    def test_forced_re_record_at_a_recorded_head_with_the_same_envelope(self) -> None:
        """AC5, plain FORCE: the same head re-recorded with one finding
        dismissed, the very envelope the first recording used."""
        self.commit("scripts/a.py")
        self.plan(tier="fast")
        envelope = self.write_envelope()
        self.run_complete(envelope, [ANCHORED])
        with self.assertRaises(SystemExit):  # not without --force
            self.run_complete(envelope, [dict(ANCHORED, dismissed="not reachable")])
        self.run_complete(envelope, [dict(ANCHORED, dismissed="not reachable")], force=True)
        receipt = self.receipt()
        self.assertEqual(receipt["pass_history"][-1]["cross_family_call_id"], self.call_id(envelope))
        self.assertEqual(receipt["pass_history"][-1]["sha"], self.head())
        self.assertEqual(receipt["surviving_findings"], 0)

    def sticky_wicket(self) -> str:
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        pass_two = self.head()
        self.commit("scripts/c.py")
        return pass_two

    def test_post_verdict_refuses_an_unbound_or_other_head_envelope_recording_nothing(self) -> None:
        pass_two = self.sticky_wicket()
        for expected, envelope in (("no `binding`", self.write_envelope(binding=False)),
                                   ("was made at head", self.write_envelope(head=pass_two))):
            with self.subTest(expected=expected):
                before = self.receipt_bytes()
                with self.assertRaises(SystemExit) as refused:
                    self.run_post_verdict(pass_two, envelope)
                self.assertIn(expected, str(refused.exception))
                self.assertIn("Nothing recorded", str(refused.exception))
                self.assertEqual(self.receipt_bytes(), before)
        self.assertNotIn("post_verdict_check", self.receipt())

    def test_post_verdict_records_its_call_id_and_refuses_every_earlier_one(self) -> None:
        """AC4 and the superseded-call survivor: a second check keeps the
        first's call id, so neither earlier call records again."""
        pass_two = self.sticky_wicket()
        first = self.write_envelope(called_at=self.LATER)
        self.run_post_verdict(pass_two, first)
        self.assertEqual(self.receipt()["post_verdict_check"]["call_id"], self.call_id(first))
        self.commit("scripts/d.py")
        before = self.receipt_bytes()
        with self.assertRaises(SystemExit) as refused:
            self.run_post_verdict(pass_two, self.write_envelope(
                call_id=self.call_id(first), called_at=self.LATER, note="edited"))
        self.assertIn("already recorded", str(refused.exception))
        self.assertEqual(self.receipt_bytes(), before)
        second = self.write_envelope(called_at=self.LATER)
        self.run_post_verdict(pass_two, second)
        check = self.receipt()["post_verdict_check"]
        self.assertEqual(check["call_id"], self.call_id(second))
        self.assertEqual(check["superseded_call_ids"], [self.call_id(first)])
        self.commit("scripts/e.py")
        before = self.receipt_bytes()
        with self.assertRaises(SystemExit) as refused:
            self.run_post_verdict(pass_two, self.write_envelope(
                call_id=self.call_id(first), called_at=self.LATER, note="reformatted"))
        self.assertIn("already recorded", str(refused.exception))
        self.assertEqual(self.receipt_bytes(), before)

    def test_post_verdict_refuses_an_envelope_an_earlier_pass_recorded(self) -> None:
        """D87: an envelope whose digest an earlier pass stored (that entry
        recording no call id) passes the binding check, but post-verdict never
        takes the carve-out, so it is refused with nothing recorded; a fresh
        envelope still records."""
        pass_two = self.sticky_wicket()
        reused = self.write_envelope(called_at=self.LATER)
        path = preclose.receipt_path(REPO, ISSUE)
        stored = json.loads(path.read_text())
        entry = stored["pass_history"][0]
        self.assertIsNone(entry.get("cross_family_call_id"))
        entry["cross_family_envelope_sha256"] = preclose.envelope_digest(reused)
        path.write_text(json.dumps(stored))
        before = self.receipt_bytes()
        with self.assertRaises(SystemExit) as refused:
            self.run_post_verdict(pass_two, reused)
        self.assertIn("already recorded on pass 1", str(refused.exception))
        self.assertIn("Nothing recorded", str(refused.exception))
        self.assertEqual(self.receipt_bytes(), before)
        self.assertNotIn("post_verdict_check", self.receipt())
        fresh = self.write_envelope(called_at=self.LATER)
        self.run_post_verdict(pass_two, fresh)
        self.assertEqual(self.receipt()["post_verdict_check"]["call_id"], self.call_id(fresh))

    def test_forced_complete_records_with_the_post_verdict_check_envelope(self) -> None:
        """AC5, sticky-wicket PATCH: the forced --complete at the check's head
        records with the check's own envelope, end to end."""
        pass_two = self.sticky_wicket()
        envelope = self.write_envelope()
        self.run_post_verdict(pass_two, envelope)
        self.plan(tier="fast", force=True)
        self.run_complete(envelope, [dict(ANCHORED, source="cross-family")], force=True)
        receipt = self.receipt()
        self.assertEqual(receipt["pass_count"], 3)
        self.assertEqual(receipt["pass_history"][-1]["cross_family_call_id"], self.call_id(envelope))

    # harmonic-forge#1699 pass 2 (sticky-wicket PATCH): the --force carve-out
    # is decided once, by the submitted call id, and every check reads it.

    #: Before every pass these tests record, so only the carve-out admits it.
    EARLY = "2000-01-01T00:00:00Z"

    def assert_refused(self, expected: str, run) -> None:
        before = self.receipt_bytes()
        with self.assertRaises(SystemExit) as refused:
            run()
        self.assertIn(expected, str(refused.exception))
        self.assertIn("Nothing recorded", str(refused.exception))
        self.assertEqual(self.receipt_bytes(), before)

    def test_forced_complete_refuses_a_fresh_call_made_before_a_same_head_pass(self) -> None:
        """Pass-2 survivor 1: a never-recorded id meets the full call-time check."""
        self.commit("scripts/a.py")
        self.plan(tier="fast")
        early = self.write_envelope(called_at=self.EARLY)
        self.run_complete(self.write_envelope(called_at=self.LATER))
        self.assert_refused("before the newest recorded pass",
                            lambda: self.run_complete(early, force=True))

    def test_forced_re_record_after_a_later_pass_on_another_head(self) -> None:
        """Pass-2 survivor 2: the original envelope's id was recorded at this
        head, so a later pass at another head does not refuse its call time."""
        self.commit("scripts/a.py")
        self.plan(tier="fast")
        head_a = self.head()
        original = self.write_envelope(called_at=self.EARLY)
        self.run_complete(original, [ANCHORED])
        self.commit("scripts/b.py")
        self.plan(tier="fast")
        self.run_complete(self.write_envelope(called_at=self.LATER))
        git("checkout", "-q", "--detach", head_a, cwd=self.repo)
        self.run_complete(original, [dict(ANCHORED, dismissed="not reachable")], force=True)
        entry = self.receipt()["pass_history"][-1]
        self.assertEqual((entry["sha"], entry["cross_family_call_id"]),
                         (head_a, self.call_id(original)))

    def test_reforge_complete_never_takes_the_same_head_carve_out(self) -> None:
        """Pass-3 survivor (D83): back at head A after passes at A and B, a
        --complete --force --reforge starts a new epoch, so A's original
        envelope is refused (nothing recorded, grant kept); a fresh one records."""
        self.commit("scripts/a.py")
        self.plan(tier="fast")
        head_a = self.head()
        original = self.write_envelope(called_at=self.LATER)
        self.run_complete(original, [ANCHORED])
        self.commit("scripts/b.py")
        self.plan(tier="fast")
        self.run_complete(self.write_envelope(called_at=self.LATER), [ANCHORED])
        git("checkout", "-q", "--detach", head_a, cwd=self.repo)
        self.plan(tier="fast", force=True, reforge=True)

        def complete_reforge(envelope: str) -> None:
            preclose.complete(_Args(repo=REPO, issue=ISSUE, base="base", head="HEAD",
                                    findings=self.findings_file([]), envelope=envelope,
                                    not_triggered=False, cross_family=False, force=True,
                                    reforge=True, threat_model="good-faith"))

        grant = self.grant_bytes()
        with patch.object(preclose, "reserve_force_grant",
                          wraps=preclose.reserve_force_grant) as reserve:
            self.assert_refused("already recorded", lambda: complete_reforge(original))
        reserve.assert_not_called()
        self.assertEqual(self.grant_bytes(), grant)
        fresh = self.write_envelope(called_at=self.LATER)
        complete_reforge(fresh)
        entry = self.receipt()["pass_history"][-1]
        self.assertEqual((entry["sha"], entry["cross_family_call_id"]), (head_a, self.call_id(fresh)))
        self.assertGreater(int(entry.get("epoch") or 0), 0)

    def test_forced_complete_refuses_a_superseded_call_a_same_head_pass_recorded(self) -> None:
        """Pass-2 survivor 4: superseding removes an id from the carve-out even
        when a forced --complete at the check's head also recorded it."""
        pass_two = self.sticky_wicket()
        head_c = self.head()
        first = self.write_envelope()
        self.run_post_verdict(pass_two, first)
        self.plan(tier="fast", force=True)
        self.run_complete(first, [dict(ANCHORED, source="cross-family")], force=True)
        self.assertEqual(self.receipt()["pass_history"][-1]["sha"], head_c)
        # A second check at head C supersedes the first call. Its --base is a
        # clean replay of C onto a moved base, the one way to give C a patch.
        git("checkout", "-q", "base", cwd=self.repo)
        self.commit("unrelated.txt")
        git("checkout", "-q", "--detach", head_c, cwd=self.repo)
        git("rebase", "-q", "base", cwd=self.repo)
        replay = self.head()
        git("checkout", "-q", "--detach", head_c, cwd=self.repo)
        self.run_post_verdict(replay, self.write_envelope(called_at=self.LATER))
        check = self.receipt()["post_verdict_check"]
        self.assertEqual((check["head_sha"], check["superseded_call_ids"]),
                         (head_c, [self.call_id(first)]))
        self.assert_refused("already recorded", lambda: self.run_complete(
            self.write_envelope(call_id=self.call_id(first), called_at=self.LATER, note="edited"),
            force=True))

    def two_call_envelope(self) -> str:
        """Two records, each bound to this head with its own call id."""
        path = Path(self.write_envelope())
        first = json.loads(path.read_text())
        second = json.loads(Path(self.write_envelope()).read_text())
        path.write_text(json.dumps(first) + "\n" + json.dumps(second) + "\n")
        return str(path)

    def test_an_envelope_with_two_call_ids_is_refused_on_both_commands(self) -> None:
        """Pass-2 survivor 3: only one id is stored, so a second would escape (e)."""
        self.commit("scripts/first.py")
        self.plan(tier="fast")
        for force in (False, True):
            with self.subTest(force=force):
                self.assert_refused("an envelope is one cross-family call",
                                    lambda: self.run_complete(self.two_call_envelope(), force=force))
        pass_two = self.sticky_wicket()
        self.assert_refused("an envelope is one cross-family call",
                            lambda: self.run_post_verdict(pass_two, self.two_call_envelope()))

    def test_complete_still_refuses_a_recorded_digest_outside_the_carve_out(self) -> None:
        """#1641 (b) at the call site, after the binding check: a pass whose
        call id is not on record (a pre-#1699 pass) still refuses its envelope."""
        self.commit("scripts/a.py")
        self.plan(tier="fast")
        envelope = self.write_envelope(called_at=self.LATER)
        self.run_complete(envelope)
        path = preclose.receipt_path(REPO, ISSUE)
        stored = json.loads(path.read_text())
        del stored["pass_history"][-1]["cross_family_call_id"]
        path.write_text(json.dumps(stored))
        self.assert_refused("was already recorded on pass 1",
                            lambda: self.run_complete(envelope, force=True))


SHARED = [f"line {n}\n" for n in range(1, 13)]


def _lines(six: str) -> str:
    return "".join(SHARED[:5] + [six + "\n"] + SHARED[6:])


class ResolvedRebaseTests(ScratchRepo):
    """harmonic-forge#1662: --post-verdict --resolved-path accepts a
    hand-resolved rebase of the pass-2 head, confined to the declared paths.
    Each case builds two survivor passes, moves main so the rebase conflicts in
    shared.txt, and resolves it by hand."""

    receipt = PassCapTests.receipt
    head = PassCapTests.head
    envelope = PassCapTests.envelope
    cli_post_verdict = PassCapTests.cli_post_verdict

    def setUp(self) -> None:
        super().setUp()
        # The scratch repo has no origin/main; `base` is its main (Spec 1b).
        pinned = patch.object(preclose_passes, "MAIN_REF", "base")
        pinned.start()
        self.addCleanup(pinned.stop)
        qualified = patch.object(preclose_passes, "MAIN_REF_QUALIFIED", "refs/heads/base")
        qualified.start()
        self.addCleanup(qualified.stop)
        git("checkout", "-q", "base", cwd=self.repo)
        self.commit("shared.txt", "".join(SHARED))
        git("checkout", "-q", "main", cwd=self.repo)
        git("merge", "-q", "--ff-only", "base", cwd=self.repo)

    def run_pass(self, *paths: tuple[str, str]) -> None:
        for relpath, body in paths:
            self.commit(relpath, body)
        self.plan(tier="fast")
        self.complete(findings=SURVIVOR, not_triggered=True)

    def two_passes(self, pass_two_commits: int = 1) -> str:
        self.run_pass(("shared.txt", _lines("branch 6")))
        self.run_pass(*[(f"scripts/b{n}.py", f"b{n}\n") for n in range(pass_two_commits)])
        return self.head()

    def move_main(self, branch: str = "base") -> None:
        git("checkout", "-q", branch, cwd=self.repo)
        self.commit("shared.txt", _lines("main 6"))
        git("checkout", "-q", "main", cwd=self.repo)

    def rebase_resolving(self, onto: str = "base", resolve=None) -> str:
        """Rebase `main` onto `onto`; the first commit conflicts in shared.txt,
        resolved by `resolve` (default: both sides' line 6, as text)."""
        done = subprocess.run(["git", "rebase", "-q", onto], cwd=self.repo, capture_output=True)
        self.assertNotEqual(done.returncode, 0, "the rebase was expected to conflict")
        if resolve is None:
            (self.repo / "shared.txt").write_text(_lines("main 6 branch 6"))
            git("add", "shared.txt", cwd=self.repo)
        else:
            resolve()
        git("-c", "core.editor=true", "rebase", "--continue", cwd=self.repo)
        return self.head()

    def scenario(self, pass_two_commits: int = 1, resolve=None) -> str:
        """Two passes, main moved, the hand-resolved twin; then the patch."""
        self.two_passes(pass_two_commits)
        self.move_main()
        twin = self.rebase_resolving(resolve=resolve)
        self.commit("scripts/c.py")
        return twin

    def resolution_sha(self, twin: str, paths=("shared.txt",), main: str = "base") -> str:
        """The SKILL.md procedure, run independently of the script."""
        import hashlib
        rec_base = preclose_passes.current(preclose_passes.history(self.receipt()))[-1][
            "change_identity"]
        new_base = subprocess.check_output(["git", "merge-base", main, twin], cwd=self.repo,
                                           text=True).strip()
        replay = subprocess.run(["git", "merge-tree", "--write-tree", "--name-only",
                                 "--no-messages", "-z", "--merge-base",
                                 rec_base["merge_base_sha"], new_base, rec_base["head_sha"]],
                                cwd=self.repo, capture_output=True, text=True)
        tree = replay.stdout.split("\0")[0]
        diff = subprocess.run(["git", "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv",
                               "--full-index", tree, twin, "--",
                               *paths], cwd=self.repo, capture_output=True, check=True)
        return hashlib.sha256(diff.stdout).hexdigest()

    def refused(self, twin: str, resolved: list, main: str = "base",
                sha256: str | None = None) -> str:
        sha256 = sha256 or self.resolution_sha(twin, main=main)
        with self.assertRaises(SystemExit) as refusal:
            self.cli_post_verdict(twin, resolved=resolved, sha256=sha256, main=main)
        self.assertNotIn("post_verdict_check", self.receipt())
        return str(refusal.exception)

    def recorded(self, twin: str, resolved: list, sha256: str) -> dict:
        """A positive control: a refusal fails the test as an assertion, naming it."""
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.cli_post_verdict(twin, resolved=resolved, sha256=sha256)
        except SystemExit as refusal:
            self.fail(f"refused: {refusal}")
        return self.receipt()["post_verdict_check"]["resolved_rebase"]

    def test_tc1_declared_path_is_recorded_and_force_proceeds(self) -> None:
        pass_two = self.two_passes()
        self.move_main()
        twin = self.rebase_resolving()
        self.commit("scripts/c.py")
        sha = self.resolution_sha(twin)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.cli_post_verdict(twin, resolved=["shared.txt"], sha256=sha)
        check = self.receipt()["post_verdict_check"]
        self.assertEqual((check["base_sha"], check["head_sha"], check["pass_sha"]),
                         (twin, self.head(), pass_two))
        resolved = check["resolved_rebase"]
        self.assertEqual(resolved["paths"], ["shared.txt"])
        self.assertEqual(resolved["pass_sha"], pass_two)
        self.assertEqual(resolved["resolution_diff_sha256"], sha)
        self.assertEqual([line.split()[1] for line in resolved["range_diff"]], ["!", "="])
        self.assertIn(f"resolution_diff_sha256: {sha}", out.getvalue())
        self.plan(tier="fast", force=True)

    def test_tc2_without_the_flag_the_message_is_unchanged(self) -> None:
        twin = self.scenario()
        with self.assertRaises(SystemExit) as refused:
            self.cli_post_verdict(twin)
        self.assertIn(f"--base {twin[:12]} is neither the pass-2 head", str(refused.exception))
        self.assertIn("clean replay of it against base", str(refused.exception))

    def test_tc3_declared_set_missing_or_adding_a_path_is_refused(self) -> None:
        twin = self.scenario()
        for declared in (["other.txt"], ["shared.txt", "other.txt"]):
            message = self.refused(twin, declared)
            self.assertIn("conflicted set ['shared.txt']", message)
            self.assertIn(str(sorted(declared)), message)

    def add_to_base(self, relpath: str) -> None:
        """A second file holding SHARED on `base`, before any pass."""
        git("checkout", "-q", "base", cwd=self.repo)
        self.commit(relpath, "".join(SHARED))
        git("checkout", "-q", "main", cwd=self.repo)
        git("merge", "-q", "--ff-only", "base", cwd=self.repo)

    def test_tc3_a_declared_set_missing_a_conflicted_path_is_refused(self) -> None:
        """AC3's missing-path half (pass 1 survivor 4): the declared set is a
        strict subset of the conflicts. second.txt is resolved to the replay's
        own conflicted blob, so tree confinement passes and only the
        set-equality check can refuse."""
        self.add_to_base("second.txt")
        # One commit changing both, so the rebase stops once.
        (self.repo / "second.txt").write_text(_lines("branch 6"))
        self.run_pass(("shared.txt", _lines("branch 6")))
        self.run_pass(("scripts/b0.py", "b0\n"))
        git("checkout", "-q", "base", cwd=self.repo)
        (self.repo / "second.txt").write_text(_lines("main 6"))
        self.commit("shared.txt", _lines("main 6"))
        git("checkout", "-q", "main", cwd=self.repo)
        ident = preclose_passes.current(preclose_passes.history(self.receipt()))[-1][
            "change_identity"]
        replay = subprocess.run(["git", "merge-tree", "--write-tree", "--name-only",
                                 "--no-messages", "-z", "--merge-base", ident["merge_base_sha"],
                                 "base", ident["head_sha"]], cwd=self.repo, capture_output=True)
        self.assertEqual(replay.returncode, 1)
        fields = [f for f in replay.stdout.split(b"\0") if f]
        self.assertEqual(sorted(fields[1:]), [b"second.txt", b"shared.txt"])
        replay_blob = subprocess.check_output(
            ["git", "cat-file", "blob", f"{fields[0].decode()}:second.txt"], cwd=self.repo)

        def resolve() -> None:
            (self.repo / "shared.txt").write_text(_lines("main 6 branch 6"))
            (self.repo / "second.txt").write_bytes(replay_blob)
            git("add", "shared.txt", "second.txt", cwd=self.repo)
        twin = self.rebase_resolving(resolve=resolve)
        self.commit("scripts/c.py")
        message = self.refused(twin, ["shared.txt"])
        self.assertIn("conflicted set ['second.txt', 'shared.txt']", message)
        self.assertIn("--resolved-path set ['shared.txt']", message)

    def test_tc4_an_unconflicted_hand_edit_is_refused(self) -> None:
        def resolve() -> None:
            (self.repo / "shared.txt").write_text(_lines("main 6 branch 6"))
            (self.repo / "extra.txt").write_text("hand edit\n")
            git("add", "shared.txt", "extra.txt", cwd=self.repo)
        twin = self.scenario(resolve=resolve)
        self.assertIn("outside the declared paths: extra.txt", self.refused(twin, ["shared.txt"]))

    def _delete_shared_pass(self) -> None:
        git("rm", "-q", "shared.txt", cwd=self.repo)
        git("commit", "-qm", "delete shared.txt", cwd=self.repo)
        self.plan(tier="fast")
        self.complete(findings=SURVIVOR, not_triggered=True)

    def _keep_shared(self) -> None:
        git("add", "shared.txt", cwd=self.repo)

    def test_tc14_main_deleted_branch_modified_kept_is_refused(self) -> None:
        """Sticky-wicket PATCH (pass-2 survivor): modify/delete leaves the branch's
        side unmarked in the replay tree, so keeping it gives an empty or
        misleading resolution diff. Refused by conflict type."""
        self.two_passes()
        git("checkout", "-q", "base", cwd=self.repo)
        git("rm", "-q", "shared.txt", cwd=self.repo)
        git("commit", "-qm", "main deletes shared.txt", cwd=self.repo)
        git("checkout", "-q", "main", cwd=self.repo)
        twin = self.rebase_resolving(resolve=self._keep_shared)
        self.commit("scripts/c.py")
        self.assertIn("CONFLICT (modify/delete)", self.refused(twin, ["shared.txt"]))

    def test_tc15_branch_deleted_main_modified_kept_is_refused(self) -> None:
        self._delete_shared_pass()
        self.run_pass(("scripts/b0.py", "b0\n"))
        self.move_main()
        twin = self.rebase_resolving(resolve=self._keep_shared)
        self.commit("scripts/c.py")
        self.assertIn("CONFLICT (modify/delete)", self.refused(twin, ["shared.txt"]))

    def test_tc15_a_symlink_contents_conflict_is_refused_by_mode(self) -> None:
        """git reports a symlink conflict as `CONFLICT (contents)` with stages
        {1,2,3} but writes no markers: only the mode check refuses it."""
        (self.repo / "link").symlink_to("t1")
        git("add", "link", cwd=self.repo)
        git("commit", "-qm", "link on main", cwd=self.repo)
        git("checkout", "-q", "base", cwd=self.repo)
        git("merge", "-q", "--ff-only", "main", cwd=self.repo)
        git("checkout", "-q", "main", cwd=self.repo)
        (self.repo / "link").unlink()
        (self.repo / "link").symlink_to("tx")
        git("add", "link", cwd=self.repo)
        git("commit", "-qm", "branch retargets link", cwd=self.repo)
        self.plan(tier="fast")
        self.complete(findings=SURVIVOR, not_triggered=True)
        self.run_pass(("scripts/b0.py", "b0\n"))
        git("checkout", "-q", "base", cwd=self.repo)
        (self.repo / "link").unlink()
        (self.repo / "link").symlink_to("tm")
        git("add", "link", cwd=self.repo)
        git("commit", "-qm", "main retargets link", cwd=self.repo)
        git("checkout", "-q", "main", cwd=self.repo)

        def keep() -> None:
            git("add", "-A", cwd=self.repo)
        twin = self.rebase_resolving(resolve=keep)
        self.commit("scripts/c.py")
        message = self.refused(twin, ["link"], sha256="0" * 64)
        self.assertIn("modes ['120000']", message)

    def test_tc16_rename_delete_kept_is_refused(self) -> None:
        """The branch renames shared.txt while main deletes it: git writes no
        markers for rename/delete, so the conflict type refuses."""
        git("mv", "shared.txt", "moved.txt", cwd=self.repo)
        git("commit", "-qm", "rename shared.txt", cwd=self.repo)
        self.plan(tier="fast")
        self.complete(findings=SURVIVOR, not_triggered=True)
        self.run_pass(("scripts/b0.py", "b0\n"))
        git("checkout", "-q", "base", cwd=self.repo)
        git("rm", "-q", "shared.txt", cwd=self.repo)
        git("commit", "-qm", "main deletes shared.txt", cwd=self.repo)
        git("checkout", "-q", "main", cwd=self.repo)

        def keep() -> None:
            git("add", "-A", cwd=self.repo)
        twin = self.rebase_resolving(resolve=keep)
        self.commit("scripts/c.py")
        message = self.refused(twin, ["moved.txt"], sha256="0" * 64)
        self.assertIn("CONFLICT (rename/delete)", message)

    def test_tc16_file_directory_is_refused(self) -> None:
        """The branch adds a file where main adds a directory: file/directory
        has no markers, so the conflict type refuses."""
        self.run_pass(("node", "branch file\n"))
        self.run_pass(("scripts/b0.py", "b0\n"))
        git("checkout", "-q", "base", cwd=self.repo)
        self.commit("node/x.txt", "main dir\n")
        git("checkout", "-q", "main", cwd=self.repo)

        def keep() -> None:
            git("add", "-A", cwd=self.repo)
        twin = self.rebase_resolving(resolve=keep)
        self.commit("scripts/c.py")
        message = self.refused(twin, ["node"], sha256="0" * 64)
        self.assertIn("file/directory", message)

    def _bulk(self) -> None:
        """A large unchanged companion in the next commit, so range-diff still
        pairs it after the conflicted part is rewritten by the resolution."""
        (self.repo / "scripts").mkdir(exist_ok=True)
        (self.repo / "scripts" / "bulk.py").write_text("".join(f"x{n} = {n}\n" for n in range(80)))

    def test_tc17_an_add_add_text_conflict_resolved_by_hand_is_refused(self) -> None:
        """D58: only a three-way content conflict is accepted, so an add/add
        (stages {2,3}), though written with markers, refuses."""
        self._bulk()
        self.run_pass(("new.txt", "branch\n"))
        self.run_pass(("scripts/b0.py", "b0\n"))
        git("checkout", "-q", "base", cwd=self.repo)
        self.commit("new.txt", "main\n")
        git("checkout", "-q", "main", cwd=self.repo)

        def resolve() -> None:
            (self.repo / "new.txt").write_text("main\nbranch\n")
            git("add", "new.txt", cwd=self.repo)
        twin = self.rebase_resolving(resolve=resolve)
        self.commit("scripts/c.py")
        sha = self.resolution_sha(twin, paths=("new.txt",))
        self.assertIn("conflict on new.txt has stages [2, 3]", self.refused(twin, ["new.txt"], sha256=sha))

    def test_tc18_the_unresolved_replay_committed_verbatim_is_refused(self) -> None:
        """An empty resolution diff (base == the replay with its markers) is refused."""
        self._bulk()
        self.two_passes()
        self.move_main()
        ident = preclose_passes.current(preclose_passes.history(self.receipt()))[-1]["change_identity"]
        # The checker replays onto the base's SHA, so the marker labels are SHAs, not `base`.
        onto = subprocess.check_output(["git", "rev-parse", "base"], cwd=self.repo, text=True).strip()
        replay = subprocess.run(["git", "merge-tree", "--write-tree", "--name-only", "--no-messages",
                                 "-z", "--merge-base", ident["merge_base_sha"], onto,
                                 ident["head_sha"]], cwd=self.repo, capture_output=True)
        blob = subprocess.check_output(
            ["git", "cat-file", "blob", f"{replay.stdout.split(b'\0')[0].decode()}:shared.txt"],
            cwd=self.repo)

        def resolve() -> None:
            (self.repo / "shared.txt").write_bytes(blob)
            git("add", "shared.txt", cwd=self.repo)
        twin = self.rebase_resolving(resolve=resolve)
        self.commit("scripts/c.py")
        self.assertIn("identical to the unresolved replay", self.refused(twin, ["shared.txt"]))

    def test_tc19_an_add_add_of_identical_blobs_in_two_modes_is_refused(self) -> None:
        """Post-verdict survivor 1: the branch adds mode.txt 100755 and main adds
        the same blob 100644. merge-ort reports `CONFLICT (contents)` with stages
        {2,3}, writes no markers and picks a mode, so a resolution that keeps it
        while resolving shared.txt would hide the mode decision."""
        self._bulk()
        (self.repo / "mode.txt").write_text("same\n")
        (self.repo / "mode.txt").chmod(0o755)
        self.run_pass(("shared.txt", _lines("branch 6")))
        self.run_pass(("scripts/b0.py", "b0\n"))
        git("checkout", "-q", "base", cwd=self.repo)
        (self.repo / "mode.txt").write_text("same\n")
        (self.repo / "mode.txt").chmod(0o644)
        self.commit("shared.txt", _lines("main 6"))
        git("checkout", "-q", "main", cwd=self.repo)

        def resolve() -> None:
            (self.repo / "shared.txt").write_text(_lines("main 6 branch 6"))
            (self.repo / "mode.txt").chmod(0o644)  # the replay's (ours) mode
            git("add", "shared.txt", "mode.txt", cwd=self.repo)
        twin = self.rebase_resolving(resolve=resolve)
        self.commit("scripts/c.py")
        declared = ["mode.txt", "shared.txt"]
        sha = self.resolution_sha(twin, paths=tuple(declared))
        message = self.refused(twin, declared, sha256=sha)
        self.assertIn("conflict on mode.txt has stages [2, 3] with modes ['100644', '100755']", message)

    def test_tc19_a_one_sided_mode_change_with_a_text_conflict_is_refused(self) -> None:
        """D58: base 100644, branch 100755 plus a line edit, main a line edit.
        merge-ort's mode merge is clean, but only one regular mode across all
        three stages is accepted, so it refuses."""
        (self.repo / "shared.txt").chmod(0o755)
        self.run_pass(("shared.txt", _lines("branch 6")))
        self.run_pass(("scripts/b0.py", "b0\n"))
        self.move_main()

        def resolve() -> None:
            (self.repo / "shared.txt").write_text(_lines("main 6 branch 6"))
            (self.repo / "shared.txt").chmod(0o755)  # the replay keeps the branch's mode
            git("add", "shared.txt", cwd=self.repo)
        twin = self.rebase_resolving(resolve=resolve)
        self.commit("scripts/c.py")
        message = self.refused(twin, ["shared.txt"], sha256=self.resolution_sha(twin))
        self.assertIn("conflict on shared.txt has stages [1, 2, 3] with modes ['100644', '100755']",
                      message)

    def _custom_driver_twin(self, attribute: str | None, default: str | None) -> str:
        """Post-verdict survivor 2: a driver (`false`) that exits non-zero and
        leaves ours unmarked, configured in this scratch repo only, before the
        rebase so the rebase and the replay both use it."""
        self.two_passes()
        self.move_main()
        git("config", "merge.keep.driver", "false", cwd=self.repo)
        if attribute:
            info = self.repo / ".git" / "info"
            info.mkdir(exist_ok=True)
            (info / "attributes").write_text(f"shared.txt merge={attribute}\n")
        if default:
            git("config", "merge.default", default, cwd=self.repo)
        twin = self.rebase_resolving()
        self.commit("scripts/c.py")
        return twin

    def test_tc20_a_custom_merge_driver_attribute_is_refused(self) -> None:
        twin = self._custom_driver_twin(attribute="keep", default=None)
        message = self.refused(twin, ["shared.txt"])
        self.assertIn("configures merge.keep.driver (outside", message)

    def test_tc20_a_merge_default_driver_is_refused(self) -> None:
        twin = self._custom_driver_twin(attribute=None, default="keep")
        message = self.refused(twin, ["shared.txt"])
        self.assertIn("configures merge.keep.driver, merge.default (outside", message)

    def test_tc21_a_submodule_fast_forward_notice_beside_a_text_conflict_is_refused(self) -> None:
        """D58: both sides move a submodule and merge-ort fast-forwards it,
        emitting `Fast forwarding submodule`. Only `Auto-merging` and
        `CONFLICT (contents)` are accepted, so the notice refuses."""
        sub_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(sub_tmp.cleanup)
        sub, subsha = Path(sub_tmp.name), []
        git("init", "-q", "-b", "main", cwd=sub)
        for n in range(3):
            (sub / "s").write_text(f"{n}\n")
            git("add", "s", cwd=sub)
            git("-c", "user.email=t@t.test", "-c", "user.name=t", "commit", "-qm", f"s{n}", cwd=sub)
            subsha.append(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=sub,
                                                  text=True).strip())
        git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "sub",
            cwd=self.repo)
        git("checkout", "-q", subsha[0], cwd=self.repo / "sub")
        # D82: `submodule add` writes submodule.sub.* to the repo config, which
        # the allowlist refuses; removed so the notice is what refuses.
        git("config", "--remove-section", "submodule.sub", cwd=self.repo)
        self.commit("seed.txt", "seed\n")  # stages the submodule at s0
        git("branch", "-f", "base", "main", cwd=self.repo)
        self._bulk()
        git("checkout", "-q", subsha[2], cwd=self.repo / "sub")
        self.run_pass(("shared.txt", _lines("branch 6")))
        self.run_pass(("scripts/b0.py", "b0\n"))
        git("checkout", "-q", "base", cwd=self.repo)
        git("checkout", "-q", subsha[1], cwd=self.repo / "sub")
        self.commit("shared.txt", _lines("main 6"))
        git("checkout", "-q", "main", cwd=self.repo)
        git("checkout", "-q", subsha[2], cwd=self.repo / "sub")
        ident = preclose_passes.current(preclose_passes.history(self.receipt()))[-1]["change_identity"]
        probe = subprocess.run(["git", "merge-tree", "--write-tree", "-z", "--merge-base",
                                ident["merge_base_sha"], "base", ident["head_sha"]],
                               cwd=self.repo, capture_output=True)
        self.assertIn(b"\0Fast forwarding submodule\0", probe.stdout)
        twin = self.rebase_resolving()
        self.commit("scripts/c.py")
        message = self.refused(twin, ["shared.txt"], sha256=self.resolution_sha(twin))
        self.assertIn("Fast forwarding submodule message", message)

    def test_tc23_one_declared_path_left_with_the_replay_markers_is_refused(self) -> None:
        """D58 (post-verdict survivor 3): shared.txt and other.txt both conflict;
        shared.txt is resolved, other.txt keeps the replay's markers byte for
        byte. The aggregate resolution diff is non-empty, so only a per-path
        check refuses it."""
        self.commit("other.txt", _lines("seed"))
        git("branch", "-f", "base", "main", cwd=self.repo)
        self._bulk()
        # One commit carries both conflicts (the commit helper stages everything).
        (self.repo / "other.txt").write_text(_lines("branch 6"))
        self.run_pass(("shared.txt", _lines("branch 6")))
        self.run_pass(("scripts/b0.py", "b0\n"))
        git("checkout", "-q", "base", cwd=self.repo)
        self.commit("other.txt", _lines("main 6"))
        self.commit("shared.txt", _lines("main 6"))
        git("checkout", "-q", "main", cwd=self.repo)
        ident = preclose_passes.current(preclose_passes.history(self.receipt()))[-1]["change_identity"]
        onto = subprocess.check_output(["git", "rev-parse", "base"], cwd=self.repo, text=True).strip()
        replay = subprocess.run(["git", "merge-tree", "--write-tree", "--name-only", "--no-messages",
                                 "-z", "--merge-base", ident["merge_base_sha"], onto,
                                 ident["head_sha"]], cwd=self.repo, capture_output=True)
        blob = subprocess.check_output(
            ["git", "cat-file", "blob", f"{replay.stdout.split(b'\0')[0].decode()}:other.txt"],
            cwd=self.repo)

        def resolve() -> None:
            (self.repo / "shared.txt").write_text(_lines("main 6 branch 6"))
            (self.repo / "other.txt").write_bytes(blob)
            git("add", "shared.txt", "other.txt", cwd=self.repo)
        twin = self.rebase_resolving(resolve=resolve)
        self.commit("scripts/c.py")
        declared = ["other.txt", "shared.txt"]
        message = self.refused(twin, declared, sha256=self.resolution_sha(twin, paths=tuple(declared)))
        self.assertIn("resolution of other.txt is identical to the unresolved replay", message)

    # D72 (post-verdict after D58, hostile-author survivors).
    def test_d72_a_configured_driver_is_refused_before_the_replay_runs_it(self) -> None:
        """A merge.default driver configured after the hand rebase is a shell
        command `git merge-tree` would execute; resolved_rebase refuses before
        its own replay runs. `accepts_entry` (the merge hook's clean-replay
        check, harmonic-forge#1077) runs merge-tree earlier on main too; it is
        stubbed here so the test isolates this function's call, and that
        pre-existing exposure is a recorded residual."""
        self.two_passes()
        self.move_main()
        twin = self.rebase_resolving()
        self.commit("scripts/c.py")
        ran = self.repo / ".git" / "driver-ran"
        git("config", "merge.keep.driver", f"touch '{ran}'; false", cwd=self.repo)
        git("config", "merge.default", "keep", cwd=self.repo)
        with patch.object(preclose_passes, "accepts_entry", return_value=False):
            message = self.refused(twin, ["shared.txt"], sha256="0" * 64)
        self.assertIn("configures merge.keep.driver, merge.default (outside", message)
        self.assertFalse(ran.exists(), "the configured driver ran before the refusal")

    def test_d72_a_replay_diagnostic_on_stderr_is_refused(self) -> None:
        self.two_passes()
        self.move_main()
        twin = self.rebase_resolving()
        self.commit("scripts/c.py")
        info = self.repo / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("shared.txt conflict-marker-size=notanumber\n")
        # D88 refuses the attribute before merge-tree runs; stubbed so the
        # stderr refusal, kept as a second guard, is still exercised.
        with patch.object(preclose_passes, "_attribute_refusal", return_value=None):
            message = self.refused(twin, ["shared.txt"], sha256=self.resolution_sha(twin))
        self.assertIn("printed a diagnostic during the replay", message)

    def test_d75_whitespace_only_stderr_is_refused(self) -> None:
        """D75 (post-verdict survivor 1): any stderr byte refuses, whitespace too."""
        real = preclose_passes.run_git

        def noisy(repo_dir, *args, **kw):
            result = real(repo_dir, *args, **kw)
            if args[:2] == ("merge-tree", "--write-tree") and "--name-only" not in args:
                result = subprocess.CompletedProcess(result.args, result.returncode,
                                                     result.stdout, b" \n")
            return result
        twin = self.scenario()
        with patch.object(preclose_passes, "run_git", side_effect=noisy):
            message = self.refused(twin, ["shared.txt"], sha256=self.resolution_sha(twin))
        self.assertIn("printed a diagnostic during the replay", message)

    def test_d75_a_configured_external_diff_is_refused_and_never_runs(self) -> None:
        """D75 (post-verdict survivor 2), refused outright since D78."""
        ran, helper = self._marker_helper("extdiff")
        twin = self.scenario()
        sha = self.resolution_sha(twin)
        git("config", "diff.external", str(helper), cwd=self.repo)
        message = self.refused(twin, ["shared.txt"], sha256=sha)
        self.assertIn("configures diff.external (outside", message)
        self.assertFalse(ran.exists(), "the configured external diff ran")

    def test_d76_a_configured_textconv_is_refused_and_never_runs(self) -> None:
        """D76: a configured textconv filter refuses before range-diff, so it never runs."""
        ran = self.repo.parent / f"{self.repo.name}-textconv-ran"
        helper = self.repo.parent / f"{self.repo.name}-textconv.sh"
        helper.write_text(f"#!/bin/sh\ntouch {ran}\necho filtered\n")
        helper.chmod(0o755)
        self.addCleanup(lambda: helper.unlink(missing_ok=True))
        self.addCleanup(lambda: ran.unlink(missing_ok=True))
        twin = self.scenario()
        sha = self.resolution_sha(twin)
        info = self.repo / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("shared.txt diff=filt\n")
        git("config", "diff.filt.textconv", str(helper), cwd=self.repo)
        message = self.refused(twin, ["shared.txt"], sha256=sha)
        self.assertIn("configures diff.filt.textconv (outside", message)
        self.assertFalse(ran.exists(), "the configured textconv ran")

    def test_d77_an_empty_driver_name_textconv_is_refused_and_never_runs(self) -> None:
        """D77: `diff..textconv` (empty driver name, selected by `diff=`) refuses too."""
        ran = self.repo.parent / f"{self.repo.name}-empty-textconv-ran"
        helper = self.repo.parent / f"{self.repo.name}-empty-textconv.sh"
        helper.write_text(f"#!/bin/sh\ntouch {ran}\necho filtered\n")
        helper.chmod(0o755)
        self.addCleanup(lambda: helper.unlink(missing_ok=True))
        self.addCleanup(lambda: ran.unlink(missing_ok=True))
        twin = self.scenario()
        sha = self.resolution_sha(twin)
        info = self.repo / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("* diff=\n")
        git("config", "diff..textconv", str(helper), cwd=self.repo)
        message = self.refused(twin, ["shared.txt"], sha256=sha)
        self.assertIn("configures diff..textconv (outside", message)
        self.assertFalse(ran.exists(), "the empty-name textconv ran")

    def test_d76_no_textconv_configured_still_records(self) -> None:
        """D76 positive control: with no textconv configured the replay records."""
        twin = self.scenario()
        self.recorded(twin, ["shared.txt"], self.resolution_sha(twin))

    # D78: one config refusal under one sanitized environment.
    def _marker_helper(self, name: str) -> tuple[Path, Path]:
        """A helper script that touches a marker file (then passes stdin
        through), and that marker; both outside the repo and cleaned up."""
        ran = self.repo.parent / f"{self.repo.name}-{name}-ran"
        helper = self.repo.parent / f"{self.repo.name}-{name}.sh"
        helper.write_text(f"#!/bin/sh\ntouch {ran}\ncat\n")
        helper.chmod(0o755)
        self.addCleanup(lambda: helper.unlink(missing_ok=True))
        self.addCleanup(lambda: ran.unlink(missing_ok=True))
        return ran, helper

    def _attributes(self, line: str) -> None:
        info = self.repo / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text(line + "\n")

    def _refused_after(self, configure, expected: str, ran: Path | None = None) -> None:
        """The hand-resolved scenario, then ``configure()``, then a refusal
        naming ``expected`` with the marker never touched. ``accepts_entry``
        (the merge hook's earlier merge-tree, a recorded residual outside
        resolved_rebase) is stubbed, as in the D72 test."""
        twin = self.scenario()
        sha = self.resolution_sha(twin)
        configure()
        with patch.object(preclose_passes, "accepts_entry", return_value=False):
            message = self.refused(twin, ["shared.txt"], sha256=sha)
        self.assertIn(expected, message)
        if ran is not None:
            self.assertFalse(ran.exists(), "a configured program ran before the refusal")

    def test_d78_a_merge_driver_alone_is_refused_and_never_runs(self) -> None:
        ran, helper = self._marker_helper("driver")

        def configure() -> None:
            self._attributes("shared.txt merge=keep")
            git("config", "merge.keep.driver", f"{helper} < %A > /dev/null; false", cwd=self.repo)
        self._refused_after(configure, "configures merge.keep.driver (outside", ran)

    def test_d78_a_clean_smudge_filter_is_refused_and_never_runs(self) -> None:
        ran, helper = self._marker_helper("filter")

        def configure() -> None:
            self._attributes("* filter=f")
            git("config", "filter.f.clean", str(helper), cwd=self.repo)
            git("config", "filter.f.smudge", str(helper), cwd=self.repo)
            git("config", "merge.renormalize", "true", cwd=self.repo)
        self._refused_after(configure, "configures filter.f.clean, filter.f.smudge, "
                            "merge.renormalize (outside", ran)

    def test_d78_a_process_filter_with_a_dotted_name_is_refused(self) -> None:
        ran, helper = self._marker_helper("process")

        def configure() -> None:
            self._attributes("* filter=a.b")
            git("config", "filter.a.b.process", str(helper), cwd=self.repo)
        self._refused_after(configure, "configures filter.a.b.process (outside", ran)

    def test_d78_merge_renormalize_alone_is_refused(self) -> None:
        """No filter configured: renormalize is refused on its own, valueless too."""
        def configure() -> None:
            with (self.repo / ".git" / "config").open("a") as config:
                config.write("[merge]\n\trenormalize\n")
        self._refused_after(configure, "configures merge.renormalize (outside")

    def test_d82_merge_renormalize_false_is_refused_too(self) -> None:
        """D82: the allowlist refuses the key whatever its value (D78 let
        `off` record); merge-tree's own renormalize is pinned false."""
        def configure() -> None:
            git("config", "merge.renormalize", "off", cwd=self.repo)
        self._refused_after(configure, "configures merge.renormalize (outside")

    def test_d78_core_attributes_file_is_refused(self) -> None:
        def configure() -> None:
            attributes = self.repo / ".git" / "extra-attributes"
            attributes.write_text("shared.txt merge=text\n")
            git("config", "core.attributesFile", str(attributes), cwd=self.repo)
        self._refused_after(configure, "configures core.attributesfile (outside")

    def test_d78_a_diff_command_driver_is_refused_and_never_runs(self) -> None:
        ran, helper = self._marker_helper("diffcmd")

        def configure() -> None:
            self._attributes("shared.txt diff=x y")
            git("config", "diff.x y.command", str(helper), cwd=self.repo)
        self._refused_after(configure, "configures diff.x y.command (outside", ran)

    def test_d78_git_config_dev_null_does_not_hide_a_textconv(self) -> None:
        """GIT_CONFIG redirects only `git config`: unsanitized, the refusal
        would read /dev/null while range-diff read the repo's textconv."""
        ran, helper = self._marker_helper("gitconfig-textconv")

        def configure() -> None:
            self._attributes("shared.txt diff=filt")
            git("config", "diff.filt.textconv", str(helper), cwd=self.repo)
            # Set only now, so the test's own `git config` wrote the repo's.
            dev_null = patch.dict(os.environ, {"GIT_CONFIG": "/dev/null"})
            dev_null.start()
            self.addCleanup(dev_null.stop)
        self._refused_after(configure, "configures diff.filt.textconv (outside", ran)

    def test_d78_command_line_config_in_the_environment_is_dropped(self) -> None:
        """`git -c` reaches child gits as GIT_CONFIG_PARAMETERS (and
        GIT_CONFIG_COUNT/KEY/VALUE): both are dropped from every call, so the
        refusal and merge-tree see the same config, the driver never runs and
        the replay records."""
        ran, helper = self._marker_helper("env-driver")
        twin = self.scenario()
        sha = self.resolution_sha(twin)
        env = {"GIT_CONFIG_PARAMETERS": "'merge.default'='keep'",
               "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "merge.keep.driver",
               "GIT_CONFIG_VALUE_0": f"{helper} < %A > /dev/null; false"}
        with patch.dict(os.environ, env), \
                patch.object(preclose_passes, "accepts_entry", return_value=False):
            self.recorded(twin, ["shared.txt"], sha)
        self.assertFalse(ran.exists(), "a driver from the environment ran")

    def test_d78_the_config_read_runs_before_any_merge_tree(self) -> None:
        calls = []
        real = preclose_passes.run_git

        def spy(repo_dir, *args, **kw):
            calls.append(args[:2])
            return real(repo_dir, *args, **kw)
        twin = self.scenario()
        sha = self.resolution_sha(twin)
        with patch.object(preclose_passes, "accepts_entry", return_value=False), \
                patch.object(preclose_passes, "run_git", side_effect=spy):
            self.recorded(twin, ["shared.txt"], sha)
        self.assertLess(calls.index(("config", "--list")), calls.index(("merge-tree", "--write-tree")))

    # D82: isolation from system and global config, pinned output config,
    # a repo-local allowlist and an all-attributes refusal.
    def _recorded_after(self, configure, ran: Path | None = None) -> None:
        """The hand-resolved scenario hashed first, then ``configure()``: the
        replay still records that hash and the marker is never touched."""
        twin = self.scenario()
        sha = self.resolution_sha(twin)
        configure()
        with patch.object(preclose_passes, "accepts_entry", return_value=False):
            self.recorded(twin, ["shared.txt"], sha)
        if ran is not None:
            self.assertFalse(ran.exists(), "a program from outside the repo config ran")

    def _user_file(self, relpath: str, body: str) -> Path:
        """A file under the test's own HOME (ScratchRepo's temporary one)."""
        target = Path(os.environ["HOME"]) / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)
        return target

    def test_d82_core_fsmonitor_is_refused_and_never_runs(self) -> None:
        ran, helper = self._marker_helper("fsmonitor")

        def configure() -> None:
            git("config", "core.fsmonitor", str(helper), cwd=self.repo)
        self._refused_after(configure, "configures core.fsmonitor (outside", ran)

    def _signed_twin(self) -> str:
        """The scenario with the rebased commit signed by a stand-in signer, so
        a `log.showSignature` range-diff would call the verifier."""
        signer = self.repo.parent / f"{self.repo.name}-signer.sh"
        signer.write_text("#!/bin/sh\ncat > /dev/null\n"
                          "echo '[GNUPG:] SIG_CREATED D 1 8 00 0 X' >&2\n"
                          "printf -- '-----BEGIN PGP SIGNATURE-----\\n\\nx\\n"
                          "-----END PGP SIGNATURE-----\\n'\n")
        signer.chmod(0o755)
        self.addCleanup(lambda: signer.unlink(missing_ok=True))
        self.two_passes()
        self.move_main()
        self.rebase_resolving()
        git("-c", f"gpg.program={signer}", "commit", "-q", "--amend", "--no-edit", "-S",
            cwd=self.repo)
        twin = self.head()
        self.commit("scripts/c.py")
        return twin

    def test_d82_log_show_signature_is_refused_and_the_verifier_never_runs(self) -> None:
        ran, helper = self._marker_helper("verifier")
        twin = self._signed_twin()
        sha = self.resolution_sha(twin)
        git("config", "log.showSignature", "true", cwd=self.repo)
        git("config", "gpg.program", str(helper), cwd=self.repo)
        with patch.object(preclose_passes, "accepts_entry", return_value=False):
            message = self.refused(twin, ["shared.txt"], sha256=sha)
        self.assertIn("configures log.showsignature, gpg.program (outside", message)
        self.assertFalse(ran.exists(), "the signature verifier ran")

    def test_d82_global_show_signature_is_never_read(self) -> None:
        ran, helper = self._marker_helper("global-verifier")
        twin = self._signed_twin()
        sha = self.resolution_sha(twin)
        self._user_file(".gitconfig", f"[log]\n\tshowSignature = true\n[gpg]\n\tprogram = {helper}\n")
        with patch.object(preclose_passes, "accepts_entry", return_value=False):
            self.recorded(twin, ["shared.txt"], sha)
        self.assertFalse(ran.exists(), "the signature verifier from the global config ran")

    def test_d82_the_pins_hold_without_the_allowlist(self) -> None:
        """The `-c` pins alone (the allowlist stubbed out) keep a repo-local
        showSignature verifier and fsmonitor from running and the diff
        prefixes and context from changing the hash."""
        ran, helper = self._marker_helper("pinned")
        twin = self._signed_twin()
        sha = self.resolution_sha(twin)
        for key, value in (("log.showSignature", "true"), ("gpg.program", str(helper)),
                           ("core.fsmonitor", str(helper)), ("diff.noprefix", "true"),
                           ("diff.context", "9"), ("merge.conflictStyle", "zdiff3")):
            git("config", key, value, cwd=self.repo)
        with patch.object(preclose_passes, "accepts_entry", return_value=False), \
                patch.object(preclose_passes, "_config_refusal", return_value=None):
            self.recorded(twin, ["shared.txt"], sha)
        self.assertFalse(ran.exists(), "a pinned-off program ran")

    def test_d82_a_diff_prefix_config_is_refused(self) -> None:
        def configure() -> None:
            git("config", "diff.srcPrefix", "x/", cwd=self.repo)
        self._refused_after(configure, "configures diff.srcprefix (outside")

    def test_d82_a_global_diff_prefix_never_changes_the_hash(self) -> None:
        self._recorded_after(lambda: self._user_file(
            ".gitconfig", "[diff]\n\tnoprefix = true\n\tsrcPrefix = x/\n\tcontext = 9\n"))

    def test_d82_a_global_merge_driver_is_never_read(self) -> None:
        ran, helper = self._marker_helper("global-driver")
        self._recorded_after(lambda: self._user_file(
            ".gitconfig", f"[merge]\n\tdefault = keep\n[merge \"keep\"]\n"
                          f"\tdriver = {helper} < %A > /dev/null; false\n"), ran)

    def test_d82_conflict_marker_size_in_the_user_attributes_file_is_never_read(self) -> None:
        """pv5 survivor 4: $XDG_CONFIG_HOME/git/attributes would widen the
        replay's markers, so the resolution diff (and its hash) would change."""
        xdg = Path(os.environ["HOME"]) / "xdg"

        def configure() -> None:
            (xdg / "git").mkdir(parents=True)
            (xdg / "git" / "attributes").write_text("* conflict-marker-size=20\n")
            env = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)})
            env.start()
            self.addCleanup(env.stop)
        self._recorded_after(configure)

    def test_d82_conflict_marker_size_in_tree_gitattributes_is_refused(self) -> None:
        self.two_passes()
        self.move_main()
        twin = self.rebase_resolving()
        self.commit(".gitattributes", "shared.txt conflict-marker-size=20\n")
        message = self.refused(twin, ["shared.txt"], sha256=self.resolution_sha(twin))
        self.assertIn("path shared.txt carries git attributes (conflict-marker-size=20)",
                      message)

    def test_d82_a_harmless_key_off_the_allowlist_is_refused(self) -> None:
        def configure() -> None:
            git("config", "gc.auto", "0", cwd=self.repo)
        self._refused_after(configure, "configures gc.auto (outside")

    def test_d82_a_fresh_clone_and_worktree_pass_the_allowlist(self) -> None:
        self.commit("scripts/c.py")
        clone = self.repo.parent / f"{self.repo.name}-clone"
        worktree = self.repo.parent / f"{self.repo.name}-wt"
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(clone), str(worktree)]))
        git("clone", "-q", str(self.repo), str(clone), cwd=self.repo.parent)
        git("worktree", "add", "-q", str(worktree), "-b", "side", cwd=clone)
        keys = subprocess.run(["git", "config", "--local", "--list", "--name-only"], cwd=clone,
                              capture_output=True, text=True, check=True).stdout.split()
        self.assertIn("remote.origin.url", keys)
        self.assertIn("branch.main.merge", keys)
        with tempfile.TemporaryDirectory() as empty:
            token = preclose_passes._SANITIZED_GIT.set(preclose_passes._isolated_env(empty))
            try:
                self.assertIsNone(preclose_passes._config_refusal(clone))
                self.assertIsNone(preclose_passes._config_refusal(worktree))
            finally:
                preclose_passes._SANITIZED_GIT.reset(token)

    def test_d82_only_repo_local_and_pinned_config_is_visible(self) -> None:
        """`git config --list --show-origin` under the isolated env lists only
        the repo's own file and the command-line pins."""
        self._user_file(".gitconfig", "[gc]\n\tauto = 0\n")
        self._user_file(".config/git/config", "[gc]\n\tauto = 1\n")
        system = self._user_file("system-gitconfig", "[gc]\n\tauto = 2\n")
        with patch.dict(os.environ, {"GIT_CONFIG_SYSTEM": str(system)}), \
                tempfile.TemporaryDirectory() as empty:
            token = preclose_passes._SANITIZED_GIT.set(preclose_passes._isolated_env(empty))
            try:
                listed = preclose_passes.run_git(self.repo, "config", "--list", "--show-origin")
            finally:
                preclose_passes._SANITIZED_GIT.reset(token)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        origins = {line.split("\t", 1)[0] for line in listed.stdout.splitlines()}
        # harmonic-forge#1714: GIT_DIR is pinned absolute, so git names the
        # repo's own config file by its absolute path.
        own = f"file:{(self.repo / '.git' / 'config').resolve()}"
        self.assertEqual(origins, {own, "command line:"})

    # D88 (post-verdict after D82): an environment built from nothing, a fixed
    # git binary, full object names, attributes refused before merge-tree,
    # core.ignorecase pinned and git-typed booleans.
    def _direct(self, twin: str, env: dict | None = None) -> dict | str:
        """``resolved_rebase`` called directly, ``env`` merged into the
        caller's environment for that call only, so no CLI git runs under it."""
        entry = preclose_passes.current(preclose_passes.history(self.receipt()))[-1]
        head = self.head()
        with patch.dict(os.environ, env or {}):
            return preclose_passes.resolved_rebase(entry, twin, head, ["shared.txt"],
                                                   self.repo, main_ref="base")

    def _direct_recorded(self, twin: str, env: dict | None = None,
                         sha: str | None = None) -> dict:
        """A positive control: the record, carrying the artifact's hash
        (``sha``, else the SKILL.md procedure's, run now)."""
        sha = sha or self.resolution_sha(twin)
        result = self._direct(twin, env)
        self.assertIsInstance(result, dict, f"refused: {result}")
        self.assertEqual(result["resolution_diff_sha256"], sha)
        return result

    def _shadow_git(self, name: str) -> tuple[Path, Path]:
        """A directory holding a `git` that touches a marker, then runs the
        real git with GIT_EXEC_PATH cleared; the directory and the marker."""
        import shutil
        real = shutil.which("git")
        shadow = self.repo.parent / f"{self.repo.name}-{name}"
        ran = self.repo.parent / f"{self.repo.name}-{name}-ran"
        shadow.mkdir()
        (shadow / "git").write_text(f"#!/bin/sh\ntouch '{ran}'\nunset GIT_EXEC_PATH\n"
                                    f"exec '{real}' \"$@\"\n")
        (shadow / "git").chmod(0o755)
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(shadow), str(ran)]))
        return shadow, ran

    def test_d88_an_inherited_git_common_dir_is_never_seen(self) -> None:
        """pv6 survivor 1: GIT_COMMON_DIR would point git at another
        repository's config and objects."""
        other = self.repo.parent / f"{self.repo.name}-other"
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(other)]))
        git("init", "-q", str(other), cwd=self.repo.parent)
        git("config", "gc.auto", "0", cwd=other)
        twin = self.scenario()
        self._direct_recorded(twin, {"GIT_COMMON_DIR": str(other / ".git")})

    def test_d88_an_inherited_git_work_tree_is_never_seen(self) -> None:
        """pv6 survivor 1: GIT_WORK_TREE would make check-attr read another
        tree's `.gitattributes`."""
        tree = self.repo.parent / f"{self.repo.name}-tree"
        tree.mkdir()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(tree)]))
        (tree / ".gitattributes").write_text("shared.txt conflict-marker-size=20\n")
        twin = self.scenario()
        self._direct_recorded(twin, {"GIT_WORK_TREE": str(tree)})

    def test_d88_a_shadow_git_first_on_path_never_runs(self) -> None:
        """pv6 survivor 2: the binary is resolved from the fixed PATH only."""
        shadow, ran = self._shadow_git("path-shadow")
        twin = self.scenario()
        self._direct_recorded(twin, {"PATH": f"{shadow}{os.pathsep}{os.environ['PATH']}"})
        self.assertFalse(ran.exists(), "a git from the inherited PATH ran")

    def test_d88_a_shadow_git_on_git_exec_path_never_runs(self) -> None:
        """pv6 survivor 2: GIT_EXEC_PATH would choose the child `git log`
        range-diff launches."""
        shadow, ran = self._shadow_git("exec-shadow")
        twin = self.scenario()
        self._direct_recorded(twin, {"GIT_EXEC_PATH": str(shadow)})
        self.assertFalse(ran.exists(), "a git from the inherited GIT_EXEC_PATH ran")

    def test_d88_the_hash_does_not_depend_on_alternate_object_directories(self) -> None:
        """pv6 survivor 3: 33,000 objects in an alternate store lengthen git's
        automatic abbreviation; the recorded hash is the same with and without
        it, and is the full-index artifact's hash."""
        alternate = self.repo.parent / f"{self.repo.name}-alternate"
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(alternate)]))
        git("init", "-q", "--bare", str(alternate), cwd=self.repo.parent)
        stream = b"".join(b"blob\ndata %d\n%s\n" % (len(b"blob %d\n" % n), b"blob %d\n" % n)
                          for n in range(33000))
        subprocess.run(["git", "fast-import", "--quiet"], cwd=alternate, input=stream, check=True)
        env = {"GIT_ALTERNATE_OBJECT_DIRECTORIES": str(alternate / "objects")}
        twin = self.scenario()

        def short_index(extra: dict) -> str:
            with patch.dict(os.environ, extra):
                out = subprocess.run(["git", "diff", "--no-ext-diff", f"{twin}^", twin],
                                     cwd=self.repo, capture_output=True, text=True, check=True)
            return next(line for line in out.stdout.splitlines() if line.startswith("index "))
        # The premise: in the caller's own environment, the abbreviation grows.
        self.assertNotEqual(short_index({}), short_index(env))
        without = self._direct_recorded(twin)
        with_alternates = self._direct_recorded(twin, env)
        self.assertEqual(without["resolution_diff_sha256"],
                         with_alternates["resolution_diff_sha256"])

    def test_d88_attributes_are_read_before_any_merge_tree(self) -> None:
        """pv6 survivor 4: check-attr runs before merge-tree reads them."""
        calls = []
        real = preclose_passes.run_git

        def spy(repo_dir, *args, **kw):
            calls.append(args[:2])
            return real(repo_dir, *args, **kw)
        twin = self.scenario()
        sha = self.resolution_sha(twin)
        with patch.object(preclose_passes, "accepts_entry", return_value=False), \
                patch.object(preclose_passes, "run_git", side_effect=spy):
            self.recorded(twin, ["shared.txt"], sha)
        self.assertLess(calls.index(("check-attr", "-a")),
                        calls.index(("merge-tree", "--write-tree")))

    def test_d88_an_attribute_on_an_undeclared_changed_path_is_refused(self) -> None:
        """pv6 survivor 4: `merge=union` on a path the replay merges but that
        is not declared would shape the replay without conflicting; it is
        refused before merge-tree runs."""
        twin = self.scenario()
        self._attributes("scripts/b0.py merge=union")
        result = self._direct(twin)
        self.assertIsInstance(result, str)
        self.assertIn("path scripts/b0.py carries git attributes (merge=union)", result)

    def test_d88_core_ignorecase_never_changes_attribute_matching(self) -> None:
        """pv6 survivor 5: the allowlisted core.ignorecase is pinned false, so
        an attribute spelled in another case never matches the declared path
        (the artifact is hashed first: an unpinned caller's own replay would
        apply it)."""
        twin = self.scenario()
        sha = self.resolution_sha(twin)
        git("config", "core.ignorecase", "true", cwd=self.repo)
        self._attributes("SHARED.TXT conflict-marker-size=20")
        self._direct_recorded(twin, sha=sha)

    def test_d88_inherited_glob_pathspecs_never_break_the_literal_diff(self) -> None:
        """pv6 survivor 6: GIT_GLOB_PATHSPECS with --literal-pathspecs is a
        fatal error; neither reaches git now."""
        twin = self.scenario()
        self._direct_recorded(twin, {"GIT_GLOB_PATHSPECS": "1"})

    def test_d88_worktree_config_00_is_false_as_git_reads_it(self) -> None:
        """pv6 survivor 7: `extensions.worktreeConfig = 00` is false to git, so
        a linked worktree's config is not read (`--worktree` would fail)."""
        worktree = self.repo.parent / f"{self.repo.name}-linked"
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(worktree)]))
        git("worktree", "add", "-q", str(worktree), "-b", "linked", cwd=self.repo)
        git("config", "extensions.worktreeConfig", "00", cwd=self.repo)
        with tempfile.TemporaryDirectory() as empty:
            token = preclose_passes._SANITIZED_GIT.set(preclose_passes._isolated_env(empty))
            try:
                self.assertIsNone(preclose_passes._config_refusal(worktree))
                git("config", "extensions.worktreeConfig", "maybe", cwd=self.repo)
                # A value git cannot read as a boolean refuses (fail closed);
                # since harmonic-forge#1714 git refuses it at scope entry.
                refusal = preclose_passes._isolated(
                    lambda: preclose_passes._config_refusal(worktree), "the check", worktree)
                self.assertIn("could not run", refusal or "")
                self.assertIn("extensions.worktreeconfig", refusal or "")
            finally:
                preclose_passes._SANITIZED_GIT.reset(token)

    def test_d88_the_environment_is_an_allowlist(self) -> None:
        """Nothing inherited is passed: the environment is exactly the fixed set."""
        with patch.dict(os.environ, {"GIT_DIR": "/nonexistent", "GIT_INDEX_FILE": "/x"}):
            env = preclose_passes._isolated_env("/empty")
        self.assertEqual(set(env), {"PATH", "LANG", "LC_ALL", "TZ", "HOME", "XDG_CONFIG_HOME",
                                    "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL",
                                    "GIT_ATTR_NOSYSTEM"})
        self.assertTrue(os.path.isabs(preclose_passes._trusted_git()))

    # D93 (the seventh post-verdict check's four survivors).
    def test_d93_a_shallow_repository_is_refused(self) -> None:
        """pv7 survivor 1: a shallow boundary rewrites the ancestry the merge
        base is read from. This one sits on the root commit (a no-op
        boundary), so without the refusal the replay would record."""
        twin = self.scenario()
        root = subprocess.check_output(["git", "rev-list", "--max-parents=0", "HEAD"],
                                       cwd=self.repo, text=True).split()[0]
        (self.repo / ".git" / "shallow").write_text(root + "\n")
        result = self._direct(twin)
        self.assertIsInstance(result, str)
        self.assertIn("the repository is shallow", result)

    def test_d93_an_info_grafts_file_is_refused(self) -> None:
        """pv7 survivor 1: grafted parents rewrite the ancestry. This graft
        restates the head's real parent, so without the refusal the replay
        would record."""
        twin = self.scenario()
        head = self.head()
        parent = subprocess.check_output(["git", "rev-parse", f"{head}^"], cwd=self.repo,
                                         text=True).strip()
        info = self.repo / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "grafts").write_text(f"{head} {parent}\n")
        result = self._direct(twin)
        self.assertIsInstance(result, str)
        self.assertIn("info/grafts: grafted parents can change the merge base", result)

    # D102 (the ninth post-verdict check's two survivors).
    def _refused_before_any_comparison(self, rewrite, expected: str) -> None:
        """pv9 survivor 1: with the base the pass-2 head itself (which
        accepts_entry accepts), ``rewrite()`` makes the repo shallow or
        grafted; --post-verdict refuses before accepts_entry is consulted."""
        pass_two = self.two_passes()
        self.commit("scripts/c.py")
        rewrite()
        with patch.object(preclose_passes, "accepts_entry",
                          wraps=preclose_passes.accepts_entry) as legacy:
            with self.assertRaises(SystemExit) as refusal:
                self.cli_post_verdict(pass_two)
        self.assertIn(expected, str(refusal.exception))
        legacy.assert_not_called()
        self.assertNotIn("post_verdict_check", self.receipt())

    def test_d102_a_shallow_repository_refuses_before_accepts_entry(self) -> None:
        def rewrite() -> None:
            root = subprocess.check_output(["git", "rev-list", "--max-parents=0", "HEAD"],
                                           cwd=self.repo, text=True).split()[0]
            (self.repo / ".git" / "shallow").write_text(root + "\n")
        self._refused_before_any_comparison(rewrite, "the repository is shallow")

    def test_d102_an_info_grafts_file_refuses_before_accepts_entry(self) -> None:
        def rewrite() -> None:
            head = self.head()
            parent = subprocess.check_output(["git", "rev-parse", f"{head}^"], cwd=self.repo,
                                             text=True).strip()
            info = self.repo / ".git" / "info"
            info.mkdir(exist_ok=True)
            (info / "grafts").write_text(f"{head} {parent}\n")
        self._refused_before_any_comparison(
            rewrite, "info/grafts: grafted parents can change the merge base")

    def test_d102_the_artifact_diff_from_a_subdirectory_matches_the_root(self) -> None:
        """pv9 survivor 2: the numstat, per-path and artifact diffs read their
        pathspecs against the working directory; from a subdirectory the
        record (and its artifact hash) must equal the root's."""
        twin = self.scenario()
        sha = self.resolution_sha(twin)
        sub = self.repo / "nested" / "dir"
        sub.mkdir(parents=True)
        entry = preclose_passes.current(preclose_passes.history(self.receipt()))[-1]
        head = self.head()
        results = [preclose_passes.resolved_rebase(entry, twin, head, ["shared.txt"], where,
                                                   main_ref="base")
                   for where in (self.repo, sub)]
        for result in results:
            self.assertIsInstance(result, dict, f"refused: {result}")
            self.assertEqual(result["resolution_diff_sha256"], sha)
        self.assertEqual(results[0], results[1])

    def test_d93_check_attr_from_a_subdirectory_reads_root_paths(self) -> None:
        """pv7 survivor 2: check-attr resolves stdin paths against its working
        directory; from a subdirectory a root-anchored attribute on
        shared.txt would be missed."""
        sub = self.repo / "nested" / "dir"
        sub.mkdir(parents=True)
        self._attributes("/shared.txt conflict-marker-size=20")
        with tempfile.TemporaryDirectory() as empty:
            token = preclose_passes._SANITIZED_GIT.set(preclose_passes._isolated_env(empty))
            try:
                from_top = preclose_passes._attribute_refusal(self.repo, {"shared.txt"})
                from_sub = preclose_passes._attribute_refusal(sub, {"shared.txt"})
            finally:
                preclose_passes._SANITIZED_GIT.reset(token)
        for message in (from_top, from_sub):
            self.assertIsNotNone(message)
            self.assertIn("path shared.txt carries git attributes (conflict-marker-size=20)",
                          message)

    def test_d93_worktree_config_on_with_no_worktree_file_is_an_empty_listing(self) -> None:
        """pv7 survivor 3: `extensions.worktreeConfig=true` and no
        config.worktree makes `git config --list --worktree` exit 128; that
        is an empty listing. A real file is still read, and any other
        failure (the path is a directory) still refuses."""
        worktree = self.repo.parent / f"{self.repo.name}-wtcfg"
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(worktree)]))
        git("worktree", "add", "-q", str(worktree), "-b", "wtcfg", cwd=self.repo)
        git("config", "extensions.worktreeConfig", "true", cwd=self.repo)
        per_worktree = Path(subprocess.check_output(
            ["git", "rev-parse", "--path-format=absolute", "--git-path", "config.worktree"],
            cwd=worktree, text=True).strip())
        self.assertFalse(per_worktree.exists())
        with tempfile.TemporaryDirectory() as empty:
            token = preclose_passes._SANITIZED_GIT.set(preclose_passes._isolated_env(empty))
            try:
                listed = preclose_passes.run_git(worktree, "config", "--list", "--worktree")
                self.assertEqual(listed.returncode, 128, listed.stderr)
                self.assertIsNone(preclose_passes._config_refusal(worktree))
                per_worktree.write_text("[gc]\n\tauto = 0\n")
                self.assertIn("configures gc.auto (outside",
                              preclose_passes._config_refusal(worktree) or "")
                per_worktree.unlink()
                per_worktree.mkdir()
                # git fails to read it; since harmonic-forge#1714 that is a
                # refusal at scope entry, naming git's own error.
                refusal = preclose_passes._isolated(
                    lambda: preclose_passes._config_refusal(worktree), "the check", worktree)
                self.assertRegex(refusal or "", r"could not run .*config\.worktree")
            finally:
                preclose_passes._SANITIZED_GIT.reset(token)

    def test_d93_the_documented_artifact_commands_match_the_recorder(self) -> None:
        """pv7 survivor 4: SKILL.md's artifact commands, run as written under
        an inherited GIT_DIFF_OPTS, hash to what the recorder records; the
        caller's own environment does not (the premise)."""
        import hashlib
        import shlex
        skill = (HERE.parent.parent / "skills" / "preclose-check" / "SKILL.md").read_text()
        blocks = [b for b in skill.split("```sh\n")[1:] if "<git arguments>" in b.split("```")[0]]
        self.assertEqual(len(blocks), 1, "SKILL.md has no single artifact-command block")
        template = blocks[0].split("```")[0].strip()
        twin = self.scenario()
        inherited = {"GIT_DIFF_OPTS": "--unified=9"}
        recorded = self._direct(twin, inherited)
        self.assertIsInstance(recorded, dict, f"refused: {recorded}")
        with patch.dict(os.environ, inherited):
            self.assertNotEqual(self.resolution_sha(twin), recorded["resolution_diff_sha256"])
        ident = preclose_passes.current(preclose_passes.history(self.receipt()))[-1][
            "change_identity"]
        new_base = subprocess.check_output(["git", "merge-base", "base", twin], cwd=self.repo,
                                           text=True).strip()

        def documented(args: list[str], empty: str) -> bytes:
            command = template.replace("<empty dir>", shlex.quote(empty)) \
                .replace("<git arguments>", shlex.join(args))
            env = {**os.environ, **inherited,
                   "HARMONIC_FORGE_ROOT": str(HERE.parent.parent)}
            return subprocess.run(["bash", "-c", command], cwd=self.repo, env=env,
                                  capture_output=True).stdout
        with tempfile.TemporaryDirectory() as empty:
            tree = documented(["merge-tree", "--write-tree", "--name-only", "--no-messages",
                               "-z", "--merge-base", ident["merge_base_sha"], new_base,
                               ident["head_sha"]], empty).split(b"\0")[0].decode()
            diff = documented(["--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv",
                               "--full-index", tree, twin, "--", "shared.txt"], empty)
        self.assertTrue(diff)
        self.assertEqual(hashlib.sha256(diff).hexdigest(), recorded["resolution_diff_sha256"])

    def test_d72_diff_tree_never_honors_submodule_ignore(self) -> None:
        calls = []
        real = preclose_passes._git_paths

        def spy(repo_dir, *args, **kw):
            calls.append(args)
            return real(repo_dir, *args, **kw)
        twin = self.scenario()
        with patch.object(preclose_passes, "_git_paths", side_effect=spy):
            self.recorded(twin, ["shared.txt"], self.resolution_sha(twin))
        diff_trees = [a for a in calls if a[:1] == ("diff-tree",)]
        self.assertTrue(diff_trees)
        self.assertTrue(all("--ignore-submodules=none" in a for a in diff_trees), diff_trees)

    def test_d72_a_nul_resolution_forced_to_text_is_refused(self) -> None:
        """A `diff` attribute makes git count the resolution as text; the NUL
        read refuses it anyway."""
        self.two_passes()
        self.move_main()
        info = self.repo / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("shared.txt diff\n")

        def resolve() -> None:
            (self.repo / "shared.txt").write_bytes(_lines("main 6 branch 6").encode() + b"\0tail\n")
            git("add", "shared.txt", cwd=self.repo)
        twin = self.rebase_resolving(resolve=resolve)
        self.commit("scripts/c.py")
        # D82 refuses the `diff` attribute itself first; stubbed so the NUL
        # read, kept as a second guard, is still exercised.
        with patch.object(preclose_passes, "_attribute_refusal", return_value=None):
            message = self.refused(twin, ["shared.txt"], sha256=self.resolution_sha(twin))
        self.assertIn("contains a NUL byte", message)

    def test_tc22_a_merge_text_attribute_is_refused(self) -> None:
        """D58 (post-verdict survivor 2 narrowed): any merge attribute other than
        none refuses, the built-in `text` included."""
        self.two_passes()
        self.move_main()
        info = self.repo / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("shared.txt merge=text\n")
        twin = self.rebase_resolving()
        self.commit("scripts/c.py")
        message = self.refused(twin, ["shared.txt"], sha256=self.resolution_sha(twin))
        self.assertIn("carries git attributes (merge=text)", message)

    def test_tc5_an_inserted_commit_is_refused(self) -> None:
        self.two_passes()
        self.move_main()
        self.rebase_resolving()
        # Tree-neutral: only range-diff can see the two added commits.
        self.commit("scripts/tmp.py")
        git("rm", "-q", "scripts/tmp.py", cwd=self.repo)
        git("commit", "-qm", "drop tmp", cwd=self.repo)
        twin = self.head()
        self.commit("scripts/c.py")
        self.assertIn("range-diff", self.refused(twin, ["shared.txt"]))

    def test_tc6_a_merge_in_the_base_range_is_refused(self) -> None:
        self.two_passes()
        self.move_main()
        rebased = self.rebase_resolving()
        new_base = subprocess.check_output(["git", "rev-parse", "base"], cwd=self.repo,
                                           text=True).strip()
        # A tree-neutral merge whose second parent is main: range-diff ignores it.
        merge = subprocess.check_output(
            ["git", "commit-tree", f"{rebased}^{{tree}}", "-p", rebased, "-p", new_base,
             "-m", "merge"], cwd=self.repo, text=True).strip()
        git("reset", "-q", "--hard", merge, cwd=self.repo)
        self.commit("scripts/c.py")
        self.assertIn("contains a merge commit", self.refused(merge, ["shared.txt"]))

    def test_tc6_a_base_not_an_ancestor_of_the_head_is_refused(self) -> None:
        twin = self.scenario()
        git("reset", "-q", "--hard", f"{twin}^", cwd=self.repo)
        self.commit("scripts/c.py")
        self.assertIn("not an ancestor of --head", self.refused(twin, ["shared.txt"]))

    def test_tc7_accepts_entry_still_refuses_the_hand_resolved_base(self) -> None:
        twin = self.scenario()
        last = preclose_passes.current(preclose_passes.history(self.receipt()))[-1]
        self.assertFalse(preclose_passes.accepts_entry(last, twin, None, "base"))

    def test_tc8_a_main_off_the_pinned_main_ref_is_refused(self) -> None:
        self.two_passes()
        git("branch", "side", "base", cwd=self.repo)
        self.move_main("side")
        twin = self.rebase_resolving(onto="side")
        self.commit("scripts/c.py")
        message = self.refused(twin, ["shared.txt"], main="side")
        self.assertIn("is not on base", message)

    def test_tc9_a_gitlink_resolution_is_refused(self) -> None:
        def resolve() -> None:
            (self.repo / "shared.txt").unlink()
            git("rm", "-q", "--cached", "shared.txt", cwd=self.repo)
            git("update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},shared.txt",
                cwd=self.repo)
        twin = self.scenario(resolve=resolve)
        self.assertIn("not a regular text file", self.refused(twin, ["shared.txt"]))

    def test_tc9_a_symlink_resolution_is_refused(self) -> None:
        def resolve() -> None:
            (self.repo / "shared.txt").unlink()
            os.symlink("seed.txt", self.repo / "shared.txt")
            git("add", "shared.txt", cwd=self.repo)
        twin = self.scenario(resolve=resolve)
        self.assertIn("not a regular text file", self.refused(twin, ["shared.txt"]))

    def test_tc9_a_binary_resolution_is_refused(self) -> None:
        def resolve() -> None:
            (self.repo / "shared.txt").write_bytes(b"\x00\x01binary\n")
            git("add", "shared.txt", cwd=self.repo)
        twin = self.scenario(resolve=resolve)
        self.assertIn("is binary", self.refused(twin, ["shared.txt"]))

    def test_tc10_a_padded_range_diff_is_recorded(self) -> None:
        twin = self.scenario(pass_two_commits=10)
        self.cli_post_verdict(twin, resolved=["shared.txt"], sha256=self.resolution_sha(twin))
        self.assertEqual(len(self.receipt()["post_verdict_check"]["resolved_rebase"]["range_diff"]),
                         11)

    def test_tc11_a_dropped_commit_is_refused(self) -> None:
        self.run_pass(("shared.txt", _lines("branch 6")))
        self.run_pass(("scripts/b0.py", "b0\n"), ("scripts/b1.py", "b1\n"))
        self.move_main()
        self.rebase_resolving()
        # Squash the last two rebased commits: same tree, one commit fewer.
        git("reset", "-q", "--soft", "HEAD~1", cwd=self.repo)
        git("commit", "-q", "--amend", "--no-edit", cwd=self.repo)
        twin = self.head()
        self.commit("scripts/c.py")
        self.assertIn("range-diff", self.refused(twin, ["shared.txt"]))

    def test_tc12_a_dot_slash_path_is_normalized(self) -> None:
        twin = self.scenario()
        self.cli_post_verdict(twin, resolved=["./shared.txt"], sha256=self.resolution_sha(twin))
        self.assertEqual(self.receipt()["post_verdict_check"]["resolved_rebase"]["paths"],
                         ["shared.txt"])

    def test_tc13_a_commit_range_diff_no_longer_pairs_is_refused(self) -> None:
        def rewrite() -> None:
            (self.repo / "shared.txt").write_text("".join(f"other {n}\n" for n in range(40)))
            git("add", "shared.txt", cwd=self.repo)
            git("commit", "-qm", "a wholly different change, nothing alike", cwd=self.repo)
        twin = self.scenario(resolve=rewrite)
        self.assertIn("range-diff", self.refused(twin, ["shared.txt"]))

    def test_d92_a_wrong_resolution_sha256_is_refused(self) -> None:
        twin = self.scenario()
        message = self.refused(twin, ["shared.txt"], sha256="0" * 64)
        self.assertIn("is not the sha256 of the resolution diff", message)
        # The refusal must not reveal the expected hash: copying it from the
        # message would satisfy D92 without the diff artifact ever existing.
        self.assertNotIn(self.resolution_sha(twin), message)

    def test_a_tag_shadowing_the_main_ref_is_refused(self) -> None:
        """Pass 1 survivor 1: a local tag named like MAIN_REF (here `base`) at
        an unreviewed commit X is what git resolves the short name to, so the
        replay base would be X and X is its own ancestor. The pin resolves
        MAIN_REF_QUALIFIED and refuses the ambiguous short name."""
        self.two_passes()
        self.move_main()
        git("checkout", "-q", "--detach", "refs/heads/base", cwd=self.repo)
        self.commit("evil.txt", "unreviewed\n")
        evil = self.head()
        git("tag", "base", evil, cwd=self.repo)
        git("checkout", "-q", "main", cwd=self.repo)
        twin = self.rebase_resolving(onto=evil)
        self.commit("scripts/c.py")
        message = self.refused(twin, ["shared.txt"])
        self.assertIn("the ref name base is ambiguous: refs/tags/base", message)

    def test_a_cr_in_a_conflicted_path_is_not_read_as_lf(self) -> None:
        """Pass 1 survivor 3: text-mode git output turned the CR in a path
        into LF, so a declared LF twin matched and the receipt hashed an empty
        diff. Paths are read as bytes: the LF twin is refused and the real CR
        path is recorded with its real resolution."""
        import hashlib
        name = "cr\r.txt"
        self.add_to_base(name)
        # Committed under a plain subject: a CR in a subject is range-diff's
        # concern, not this one's (it splits the summary line and refuses).
        (self.repo / name).write_text(_lines("branch 6"))
        self.run_pass(("scripts/a0.py", "a0\n"))
        self.run_pass(("scripts/b0.py", "b0\n"))
        git("checkout", "-q", "base", cwd=self.repo)
        self.commit(name, _lines("main 6"))
        git("checkout", "-q", "main", cwd=self.repo)

        def resolve() -> None:
            (self.repo / name).write_text(_lines("main 6 branch 6"))
            git("add", "-A", cwd=self.repo)
        twin = self.rebase_resolving(resolve=resolve)
        self.commit("scripts/c.py")
        empty = hashlib.sha256(b"").hexdigest()
        message = self.refused(twin, ["cr\n.txt"], sha256=empty)
        self.assertIn("conflicted set ['cr\\r.txt']", message)
        sha = self.resolution_sha(twin, paths=(name,))
        self.assertNotEqual(sha, empty)
        self.cli_post_verdict(twin, resolved=[name], sha256=sha)
        resolved = self.receipt()["post_verdict_check"]["resolved_rebase"]
        self.assertEqual((resolved["paths"], resolved["resolution_diff_sha256"]), ([name], sha))

    def test_resolution_flags_on_an_accepted_base_are_refused_by_name(self) -> None:
        """Pass 1 survivor 2: at the exact pass-2 head accepts_entry accepts,
        so a declared resolution would be silently dropped. It is a usage
        error naming both flags, and nothing is recorded."""
        pass_two = self.two_passes()
        self.commit("scripts/c.py")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as usage:
            self.cli_post_verdict(pass_two, resolved=["nonexistent.txt"], sha256="0" * 64)
        self.assertEqual(usage.exception.code, 2)
        self.assertIn("--resolved-path and --resolution-sha256 apply only to a hand-resolved "
                      "rebase", err.getvalue())
        self.assertNotIn("post_verdict_check", self.receipt())
        # Without the flags the same base is still recorded.
        self.cli_post_verdict(pass_two)
        self.assertNotIn("resolved_rebase", self.receipt()["post_verdict_check"])

    def test_d92_resolved_path_needs_its_sha256_and_post_verdict(self) -> None:
        twin = self.scenario()
        with self.assertRaises(SystemExit) as usage:
            self.cli_post_verdict(twin, resolved=["shared.txt"])
        self.assertEqual(usage.exception.code, 2)
        argv = ["preclose_check.py", "--repo", REPO, "--issue", str(ISSUE),
                "--resolved-path", "shared.txt", "--resolution-sha256", "0" * 64]
        with patch.object(sys, "argv", argv), self.assertRaises(SystemExit) as usage:
            preclose.main()
        self.assertEqual(usage.exception.code, 2)


class MechanismClusterTests(ScratchRepo):
    def receipt(self) -> dict:
        return preclose.find_receipt(REPO, ISSUE)

    def findings(self, *mechanisms: str) -> list[dict]:
        return [{"anchor": f"scripts/{number}.py:1", "scenario": "breaks",
                 "mechanism": mechanism, "threat": "good-faith", "repro": {"command": "c", "reproduced": False, "exit_status": 0, "ran_at_sha": "0" * 40}}
                for number, mechanism in enumerate(mechanisms)]

    def run_pass(self, relpath: str, findings: list[dict]) -> str:
        self.commit(relpath)
        self.plan(tier="fast")
        return self.complete(findings=findings, not_triggered=True)

    def test_pass_one_cluster_normalizes_case_and_whitespace_and_routes(self) -> None:
        output = self.run_pass("scripts/a.py", self.findings(
            "Re-parsing shell text", "re-parsing  shell text", "RE-PARSING shell text"))
        cluster = self.receipt()["mechanism_cluster"]
        self.assertEqual(cluster["mechanisms"], ["re-parsing shell text"])
        self.assertEqual(self.receipt()["pass_history"][0]["mechanisms"],
                         ["re-parsing shell text"])
        self.assertIn("sticky-wicket", output)

    def test_an_unresolved_cluster_refusal_prints_a_runnable_command(self) -> None:
        """harmonic-forge#852 pass 2: the refusal path (every attempt after the
        cluster pass) prints the cluster route with the real repo and issue,
        never placeholders, and that command parses as printed."""
        self.run_pass("scripts/a.py", self.findings("same mechanism", "same mechanism"))
        self.commit("scripts/b.py")
        with self.assertRaises(SystemExit) as refused:
            self.plan(tier="fast")
        text = str(refused.exception)
        self.assertIn(f"--repo {REPO} --issue {ISSUE} --cluster-verdict PATCH", text)
        self.assertNotIn("<owner/repo>", text)
        self.assertNotIn("<N>", text)

    def test_different_and_near_synonym_mechanisms_do_not_cluster(self) -> None:
        output = self.run_pass("scripts/a.py", self.findings(
            "re-parse shell text", "re-parsing shell text"))
        self.assertNotIn("mechanism_cluster", self.receipt())
        self.assertIn("re-parse shell text, re-parsing shell text", output)
        self.commit("scripts/b.py")
        self.plan(tier="fast")

    def test_dismissed_finding_does_not_create_a_cluster(self) -> None:
        findings = self.findings("same", "same")
        findings[1]["dismissed"] = "not in diff"
        self.run_pass("scripts/a.py", findings)
        self.assertNotIn("mechanism_cluster", self.receipt())

    def test_unresolved_cluster_refuses_plan_and_complete_but_force_bypasses(self) -> None:
        self.run_pass("scripts/a.py", self.findings("same", "same"))
        self.commit("scripts/b.py")
        with self.assertRaises(SystemExit) as plan_refused:
            self.plan(tier="fast")
        self.assertIn("cluster-verdict", str(plan_refused.exception))
        with self.assertRaises(SystemExit) as complete_refused:
            self.complete(findings=self.findings("other"), not_triggered=True)
        self.assertIn("cluster-verdict", str(complete_refused.exception))
        self.plan(tier="fast", force=True)

    def test_patch_allows_pass_two_and_cluster_survives_plan_and_complete(self) -> None:
        self.run_pass("scripts/a.py", self.findings("same", "same"))
        receipt = self.receipt()
        receipt["mechanism_cluster"].update(verdict="PATCH", comment_url="https://example.test")
        preclose.write_receipt(REPO, ISSUE, receipt["reviewed_sha"], receipt["refuters"],
                               receipt["status"], extra=receipt)
        self.commit("scripts/b.py")
        self.plan(tier="fast")
        self.assertEqual(self.receipt()["mechanism_cluster"]["verdict"], "PATCH")
        self.complete(findings=self.findings("same", "same"), not_triggered=True)
        self.assertEqual(self.receipt()["pass_count"], 2)
        self.assertEqual(self.receipt()["mechanism_cluster"]["verdict"], "PATCH")

    def test_reforge_verdict_requires_force_reforge_and_new_epoch_drops_cluster(self) -> None:
        self.run_pass("scripts/a.py", self.findings("same", "same"))
        receipt = self.receipt()
        receipt["mechanism_cluster"].update(verdict="REFORGE", comment_url="https://example.test")
        preclose.write_receipt(REPO, ISSUE, receipt["reviewed_sha"], receipt["refuters"],
                               receipt["status"], extra=receipt)
        git("checkout", "-q", "-b", "v2", "base", cwd=self.repo)
        self.commit("scripts/new.py")
        with self.assertRaises(SystemExit):
            self.plan(tier="fast")
        with self.assertRaises(SystemExit) as forced_plan:
            self.plan(tier="fast", force=True)
        self.assertIn("--force --reforge", str(forced_plan.exception))
        with self.assertRaises(SystemExit) as forced_complete:
            self.complete(findings=self.findings("new"), not_triggered=True, force=True)
        self.assertIn("--force --reforge", str(forced_complete.exception))
        receipt = self.receipt()
        self.assertIn("--force --reforge", preclose_passes.refusal(
            receipt, preclose.run("git", "rev-parse", "HEAD").stdout.strip(),
            main_ref="base", force=True, repo=REPO, issue=ISSUE))
        # harmonic-forge#1174: --force --reforge needs its own reforge grant.
        # The refused plain forces above left a plain one on disk; it must not
        # authorize the reforge.
        with self.assertRaises(SystemExit) as no_reforge_grant:
            preclose.plan(_Args(repo=REPO, issue=ISSUE, base="base", head="HEAD", tier="fast",
                                force=True, reforge=True, allow_dirty=False, allow_repo_mismatch=False))
        self.assertIn("plain force, not a reforge one", str(no_reforge_grant.exception))
        self.plan(tier="fast", force=True, reforge=True)
        with patch.object(preclose, "emit_force") as emitted:
            preclose.complete(_Args(repo=REPO, issue=ISSUE, base="base", head="HEAD",
                                    findings=self.findings_file(self.findings("new")), envelope=None,
                                    not_triggered=True, cross_family=False, force=True, reforge=True))
        # harmonic-forge#1174 AC3: the reforge force is measured as granted.
        self.assertEqual(emitted.call_count, 1)
        self.assertEqual(emitted.call_args.args[3], "reforge")
        self.assertEqual(emitted.call_args.args[5]["mode"], "reforge")
        self.assertNotIn("mechanism_cluster", self.receipt())

    def test_pass_two_cluster_does_not_create_the_early_route(self) -> None:
        self.run_pass("scripts/a.py", self.findings("one", "two"))
        self.run_pass("scripts/b.py", self.findings("same", "same"))
        self.assertNotIn("mechanism_cluster", self.receipt())
        self.commit("scripts/c.py")
        with self.assertRaises(SystemExit) as refused:
            self.plan(tier="fast")
        self.assertEqual(str(refused.exception).count("Two preclose passes"), 1)

    def test_cluster_verdict_validates_comment_and_preserves_receipt(self) -> None:
        self.run_pass("scripts/a.py", self.findings("same", "same"))
        before = self.receipt()
        api = subprocess.CompletedProcess([], 0, stdout=(
            '{"issue_url":"https://api.github.com/repos/vitalharmony/hrse/issues/1208",'
            '"html_url":"https://github.com/vitalharmony/hrse/issues/1208#issuecomment-99"}'),
            stderr="")
        args = _Args(repo=REPO, issue=ISSUE, cluster_verdict="PATCH",
                     comment_url="https://www.github.com/vitalharmony/hrse/pull/9#issuecomment-99?x=1",
                     force=False)
        with patch.object(preclose, "run", return_value=api):
            preclose.cluster_verdict(args)
        after = self.receipt()
        self.assertEqual(after["mechanism_cluster"]["verdict"], "PATCH")
        self.assertEqual(after["reviewed_sha"], before["reviewed_sha"])
        self.assertEqual(after["status"], before["status"])
        self.assertEqual(after["refuters"], before["refuters"])

    def cluster_grant(self) -> None:
        """harmonic-forge#1174: --cluster-verdict --force needs a cluster grant
        bound to the head a force covers."""
        import force_grant  # noqa: PLC0415
        self.grant_force(ISSUE, mode="cluster", sha=force_grant.covered_head(REPO, ISSUE))

    def test_a_forced_cluster_verdict_emits_one_granted_force_event(self) -> None:
        """F1169 pass 2: the --cluster-verdict --force site is measured;
        harmonic-forge#1174 AC3: as granted, with its cluster grant."""
        self.run_pass("scripts/a.py", self.findings("same", "same"))
        api = subprocess.CompletedProcess([], 0, stdout=(
            '{"issue_url":"https://api.github.com/repos/vitalharmony/hrse/issues/1208",'
            '"html_url":"https://github.com/vitalharmony/hrse/issues/1208#issuecomment-99"}'),
            stderr="")
        url = "https://github.com/vitalharmony/hrse/issues/1208#issuecomment-99"
        with patch.object(preclose, "run", return_value=api):
            preclose.cluster_verdict(_Args(repo=REPO, issue=ISSUE, cluster_verdict="PATCH",
                                           comment_url=url, force=False))
            self.cluster_grant()
            with patch.object(preclose, "emit_force") as emitted:
                preclose.cluster_verdict(_Args(repo=REPO, issue=ISSUE, cluster_verdict="REFORGE",
                                               comment_url=url, force=True))
        self.assertEqual(emitted.call_count, 1)
        self.assertEqual(emitted.call_args.args[3], "cluster-verdict")
        self.assertEqual(emitted.call_args.args[5]["mode"], "cluster")
        import force_grant  # noqa: PLC0415
        self.assertEqual(emitted.call_args.args[2], force_grant.covered_head(REPO, ISSUE))

    def test_the_cluster_event_names_the_covered_head_not_the_receipt_head(self) -> None:
        """F1174 pass 1 (cross-family): on the PATCH path the covered head is the
        post-verdict head, not the receipt's; the event names what was granted."""
        self.run_pass("scripts/a.py", self.findings("same", "same"))
        url = "https://github.com/vitalharmony/hrse/issues/1208#issuecomment-99"
        api = subprocess.CompletedProcess([], 0, stdout=(
            '{"issue_url":"https://api.github.com/repos/vitalharmony/hrse/issues/1208",'
            '"html_url":"https://github.com/vitalharmony/hrse/issues/1208#issuecomment-99"}'), stderr="")
        import force_grant  # noqa: PLC0415
        covered = "c" * 40
        with patch.object(force_grant, "covered_head", return_value=covered):
            self.grant_force(ISSUE, mode="cluster", sha=covered)
            with patch.object(preclose, "run", return_value=api), \
                    patch.object(preclose, "emit_force") as emitted:
                preclose.cluster_verdict(_Args(repo=REPO, issue=ISSUE, cluster_verdict="PATCH",
                                               comment_url=url, force=True))
        self.assertEqual(emitted.call_args.args[2], covered)

    def test_a_cluster_write_failure_after_the_reserve_says_so(self) -> None:
        """F1174 pass 1: a failed receipt write after the grant is spent still
        emits one event, as reserved-not-recorded."""
        self.run_pass("scripts/a.py", self.findings("same", "same"))
        url = "https://github.com/vitalharmony/hrse/issues/1208#issuecomment-99"
        api = subprocess.CompletedProcess([], 0, stdout=(
            '{"issue_url":"https://api.github.com/repos/vitalharmony/hrse/issues/1208",'
            '"html_url":"https://github.com/vitalharmony/hrse/issues/1208#issuecomment-99"}'), stderr="")
        self.cluster_grant()
        with patch.object(preclose, "run", return_value=api), \
                patch.object(preclose, "write_receipt", side_effect=OSError("disk")), \
                patch.object(preclose, "emit_force") as emitted, self.assertRaises(OSError):
            preclose.cluster_verdict(_Args(repo=REPO, issue=ISSUE, cluster_verdict="PATCH",
                                           comment_url=url, force=True))
        self.assertEqual(emitted.call_count, 1)
        self.assertEqual(emitted.call_args.kwargs["outcome"], "reserved-not-recorded")

    def test_cluster_verdict_force_needs_a_cluster_grant(self) -> None:
        """harmonic-forge#1174 AC2: no grant, or a plain one, refuses; nothing is written."""
        self.run_pass("scripts/a.py", self.findings("same", "same"))
        url = "https://github.com/vitalharmony/hrse/issues/1208#issuecomment-99"
        api = subprocess.CompletedProcess([], 0, stdout=(
            '{"issue_url":"https://api.github.com/repos/vitalharmony/hrse/issues/1208",'
            '"html_url":"https://github.com/vitalharmony/hrse/issues/1208#issuecomment-99"}'), stderr="")
        before = self.receipt()
        import force_grant  # noqa: PLC0415
        self.grant_force(ISSUE, sha=force_grant.covered_head(REPO, ISSUE))
        with patch.object(preclose, "run", return_value=api), self.assertRaises(SystemExit) as ctx:
            preclose.cluster_verdict(_Args(repo=REPO, issue=ISSUE, cluster_verdict="PATCH",
                                           comment_url=url, force=True))
        self.assertIn("plain force, not a cluster one", str(ctx.exception))
        self.assertEqual(self.receipt(), before)

    def test_bad_comment_url_keeps_the_cluster_grant(self) -> None:
        """harmonic-forge#1174: the grant is spent only after every validation."""
        self.run_pass("scripts/a.py", self.findings("same", "same"))
        self.cluster_grant()
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="HTTP 404")
        with patch.object(preclose, "run", return_value=failed), self.assertRaises(SystemExit):
            preclose.cluster_verdict(_Args(repo=REPO, issue=ISSUE, cluster_verdict="PATCH",
                                           comment_url="https://github.com/vitalharmony/hrse/issues/1208#issuecomment-99",
                                           force=True))
        grant = json.loads((Path(os.environ["HOME"]) / ".claude/state/force/H1208.json").read_text())
        self.assertEqual(grant["status"], "usable")

    def test_cluster_verdict_refuses_foreign_comment_api_failure_and_overwrite(self) -> None:
        self.run_pass("scripts/a.py", self.findings("same", "same"))
        args = _Args(repo=REPO, issue=ISSUE, cluster_verdict="PATCH",
                     comment_url="https://github.com/x/y/issues/1#issuecomment-99", force=False)
        foreign = subprocess.CompletedProcess([], 0, stdout=(
            '{"issue_url":"https://api.github.com/repos/x/y/issues/1",'
            '"html_url":"https://github.com/x/y/issues/1#issuecomment-99"}'), stderr="")
        with patch.object(preclose, "run", return_value=foreign), self.assertRaises(SystemExit):
            preclose.cluster_verdict(args)
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="404")
        with patch.object(preclose, "run", return_value=failed), self.assertRaises(SystemExit):
            preclose.cluster_verdict(args)

    def test_cluster_verdict_refuses_no_receipt_no_cluster_and_already_set(self) -> None:
        args = _Args(repo=REPO, issue=ISSUE, cluster_verdict="PATCH",
                     comment_url="https://github.com/vitalharmony/hrse/issues/1208#issuecomment-99",
                     force=False)
        with self.assertRaises(SystemExit) as absent:
            preclose.cluster_verdict(args)
        self.assertIn("prior receipt", str(absent.exception))
        self.run_pass("scripts/a.py", self.findings("one", "two"))
        with self.assertRaises(SystemExit) as no_cluster:
            preclose.cluster_verdict(args)
        self.assertIn("no mechanism cluster", str(no_cluster.exception))

        self.commit("scripts/b.py")
        self.complete(findings=self.findings("same", "same"), not_triggered=True)
        # A pass-2 cluster deliberately does not count. Seed a current-epoch
        # cluster to isolate the verdict-overwrite contract.
        receipt = self.receipt()
        receipt["mechanism_cluster"] = {"pass_sha": receipt["reviewed_sha"], "epoch": 0,
                                        "mechanisms": ["same"], "verdict": "PATCH",
                                        "comment_url": "https://old.invalid"}
        preclose.write_receipt(REPO, ISSUE, receipt["reviewed_sha"], receipt["refuters"],
                               receipt["status"], extra=receipt)
        with self.assertRaises(SystemExit) as set_already:
            preclose.cluster_verdict(args)
        self.assertIn("already has a verdict", str(set_already.exception))

        api = subprocess.CompletedProcess([], 0, stdout=(
            '{"issue_url":"https://api.github.com/repos/vitalharmony/hrse/issues/1208",'
            '"html_url":"https://github.com/vitalharmony/hrse/issues/1208#issuecomment-99"}'),
            stderr="")
        args.force = True
        self.cluster_grant()
        args.cluster_verdict = "REFORGE"
        with patch.object(preclose, "run", return_value=api):
            preclose.cluster_verdict(args)
        self.assertEqual(self.receipt()["mechanism_cluster"]["verdict"], "REFORGE")

    def test_cluster_verdict_cli_requires_comment_url_and_never_reaches_plan(self) -> None:
        argv = ["preclose_check.py", "--repo", REPO, "--issue", str(ISSUE),
                "--cluster-verdict", "PATCH"]
        with patch.object(sys, "argv", argv), patch.object(preclose, "plan") as planned, \
                self.assertRaises(SystemExit) as refused:
            preclose.main()
        self.assertEqual(refused.exception.code, 2)
        planned.assert_not_called()

    def test_concurrent_verdict_correction_cannot_be_overwritten_by_delayed_patch(self) -> None:
        self.run_pass("scripts/a.py", self.findings("same", "same"))
        patch_args = _Args(repo=REPO, issue=ISSUE, cluster_verdict="PATCH",
                           comment_url="https://github.com/vitalharmony/hrse/issues/1208#issuecomment-99",
                           force=False)
        self.cluster_grant()
        reforge_args = _Args(repo=f"https://github.com/{REPO}.git", issue=ISSUE,
                             cluster_verdict="REFORGE",
                             comment_url=patch_args.comment_url, force=True)
        entered_api = threading.Event()
        release_patch = threading.Event()
        original_run = preclose.run
        api = subprocess.CompletedProcess([], 0, stdout=(
            '{"issue_url":"https://api.github.com/repos/vitalharmony/hrse/issues/1208",'
            '"html_url":"https://github.com/vitalharmony/hrse/issues/1208#issuecomment-99"}'),
            stderr="")

        def interleaved_run(*args, **kwargs):
            if args[:2] == ("gh", "api"):
                if threading.current_thread().name == "delayed-patch":
                    entered_api.set()
                    self.assertTrue(release_patch.wait(5))
                return api
            return original_run(*args, **kwargs)

        errors: list[BaseException] = []

        def invoke(args):
            try:
                preclose.cluster_verdict(args)
            except BaseException as exc:  # surfaced in the test thread below
                errors.append(exc)

        with patch.object(preclose, "run", side_effect=interleaved_run):
            delayed = threading.Thread(target=invoke, args=(patch_args,), name="delayed-patch")
            correction = threading.Thread(target=invoke, args=(reforge_args,), name="newer-reforge")
            delayed.start()
            self.assertTrue(entered_api.wait(5))
            correction.start()
            time.sleep(0.05)
            release_patch.set()
            delayed.join(5)
            correction.join(5)
        self.assertFalse(delayed.is_alive() or correction.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.receipt()["mechanism_cluster"]["verdict"], "REFORGE")


class PreclosePassOneFixTests(ScratchRepo):
    """The five defects harmonic-forge#834's own preclose pass 1 found."""

    def run_pass(self, relpath: str, findings: list | None = None) -> None:
        PassCapTests.run_pass(self, relpath, findings)

    def complete_reforge(self, force: bool = True) -> str:
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            preclose.complete(_Args(repo=REPO, issue=ISSUE, base="base", head="HEAD",
                                    findings=self.findings_file(SURVIVOR), envelope=None,
                                    not_triggered=True, cross_family=False, force=force,
                                    reforge=True))
        return out.getvalue()

    def test_a_reindent_is_a_different_diff(self) -> None:
        """A: `--stable` hashed a behavior-changing dedent as the same diff."""
        self.commit("scripts/g.py", "def g(x):\n    if x:\n        a()\n        b()\n")
        self.plan(tier="fast")
        self.complete()
        self.commit("scripts/g.py", "def g(x):\n    if x:\n        a()\n    b()\n")
        last = preclose_passes.reviewed(preclose.find_receipt(REPO, ISSUE))
        head = preclose.run("git", "rev-parse", "HEAD").stdout.strip()
        self.assertFalse(preclose_passes.accepts_entry(last, head, None, "base"))
        self.assertIn("refuters:", self.plan(tier="fast"))

    def test_operator_reforge_on_a_changed_diff_restarts_the_count(self) -> None:
        """B: the reforge exit exists, as the operator's instruction (--force)."""
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        git("checkout", "-q", "-b", "v2", "base", cwd=self.repo)
        self.commit("scripts/new.py")
        self.assertIn("refuters:", self.plan(tier="fast", reforge=True, force=True))
        out = self.complete_reforge()
        self.assertIn("recorded pass 1 of at most 2", out)
        stored = preclose.find_receipt(REPO, ISSUE)
        self.assertEqual(stored["pass_count"], 1)
        self.assertEqual(len(stored["pass_history"]), 3)

    def test_a_reforge_write_failure_emits_reforge_not_force(self) -> None:
        """F1174 pass 1: the crash path named every forced pass "force"."""
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        git("checkout", "-q", "-b", "v2", "base", cwd=self.repo)
        self.commit("scripts/new.py")
        self.plan(tier="fast", reforge=True, force=True)
        with patch.object(preclose, "write_receipt", side_effect=OSError("disk")), \
                patch.object(preclose, "emit_force") as emitted, self.assertRaises(OSError):
            self.complete_reforge()
        self.assertEqual(emitted.call_args.args[3], "reforge")
        self.assertEqual(emitted.call_args.kwargs["outcome"], "reserved-not-recorded")

    def test_reforge_without_force_is_refused(self) -> None:
        """F834 pass 2 / sticky-wicket: no branch-name fence; reforge is operator-only."""
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        for move in (("checkout", "-q", "-b", "v2"), ("checkout", "-q", "--detach"),
                     ("branch", "-m", "main", "renamed")):
            with self.subTest(move=move):
                git(*move, cwd=self.repo)
                with self.assertRaises(SystemExit) as caught:
                    self.plan(tier="fast", reforge=True)
                self.assertIn("operator's instruction", str(caught.exception))

    def reforge_epoch(self, relpath: str) -> None:
        """One operator-started reforge epoch on a changed diff."""
        self.commit(relpath)
        self.plan(tier="fast", reforge=True, force=True)
        self.complete_reforge()

    def grant_status(self) -> str:
        store = Path(os.environ["HOME"]) / ".claude" / "state" / "force" / f"H{ISSUE}.json"
        return json.loads(store.read_text())["status"]

    def test_second_reforge_still_starts_an_epoch(self) -> None:
        """harmonic-forge#1330 TC 2b: the cap is two epochs, not one."""
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        git("checkout", "-q", "-b", "v2", "base", cwd=self.repo)
        self.reforge_epoch("scripts/r1.py")
        self.reforge_epoch("scripts/r2.py")
        stored = preclose.find_receipt(REPO, ISSUE)
        self.assertEqual(stored["pass_history"][-1]["epoch"], 2)
        self.assertEqual(stored["pass_count"], 1)

    def test_third_reforge_is_refused_with_a_live_reforge_grant(self) -> None:
        """harmonic-forge#1330 TC 2a: refused at --plan and --complete, grant unspent."""
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        git("checkout", "-q", "-b", "v2", "base", cwd=self.repo)
        self.reforge_epoch("scripts/r1.py")
        self.reforge_epoch("scripts/r2.py")
        self.commit("scripts/r3.py")
        with self.assertRaises(SystemExit) as planned:
            self.plan(tier="fast", reforge=True, force=True)
        self.assertIn(preclose_passes.REFORGE_CAP, str(planned.exception))
        self.assertEqual(self.grant_status(), "usable")
        with self.assertRaises(SystemExit) as completed:
            self.complete_reforge()
        self.assertIn(preclose_passes.REFORGE_CAP, str(completed.exception))
        self.assertEqual(self.grant_status(), "usable")
        self.assertEqual(preclose.find_receipt(REPO, ISSUE)["pass_history"][-1]["epoch"], 2)

    def test_reforge_cluster_at_the_cap_names_the_cap(self) -> None:
        """harmonic-forge#1330 TC 2c: a REFORGE verdict at the cap never names
        the refused --force --reforge step."""
        receipt = {"pass_history": [{"sha": "a", "epoch": 2, "surviving": 2}],
                   "mechanism_cluster": {"pass_sha": "a", "epoch": 2, "mechanisms": ["m"],
                                         "verdict": "REFORGE", "comment_url": "u"}}
        self.assertEqual(preclose_passes.cluster_message(receipt, REPO, ISSUE),
                         preclose_passes.REFORGE_CAP)
        receipt["pass_history"][0]["epoch"] = receipt["mechanism_cluster"]["epoch"] = 1
        self.assertIn("--force --reforge starts the new epoch",
                      preclose_passes.cluster_message(receipt, REPO, ISSUE))

    def test_operator_reforge_on_an_already_reviewed_diff_is_refused(self) -> None:
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        git("checkout", "-q", "-b", "v2", cwd=self.repo)
        with self.assertRaises(SystemExit) as caught:
            self.plan(tier="fast", reforge=True, force=True)
        self.assertIn("needs a changed diff", str(caught.exception))

    def test_abandoned_plan_does_not_unreview_the_last_pass(self) -> None:
        """C: pass 1 at A, pass 2 planned at B, B withdrawn: A still merges."""
        self.run_pass("scripts/a.py")
        reviewed_sha = preclose.find_receipt(REPO, ISSUE)["reviewed_sha"]
        self.commit("scripts/b.py")
        self.plan(tier="fast")
        git("reset", "-q", "--hard", reviewed_sha, cwd=self.repo)
        self.assertEqual(preclose.find_receipt(REPO, ISSUE)["status"], "planned")
        with exact_head_gate():
            self.assertTrue(hook._preclose_receipt_ok(REPO, str(ISSUE), reviewed_sha, "7"))

    def test_local_diff_config_does_not_change_the_patch_id(self) -> None:
        """D: the script's rendering must match `gh pr diff`'s, whatever diff.* says."""
        self.commit("scripts/a.py", "".join(f"line {n}\n" for n in range(40)))
        before = preclose.local_patch_id("base", "HEAD")
        for key, value in (("diff.context", "10"), ("diff.noprefix", "true"),
                           ("diff.mnemonicPrefix", "true")):
            git("config", key, value, cwd=self.repo)
        self.assertEqual(preclose.local_patch_id("base", "HEAD"), before)

    def test_hook_at_the_cap_with_survivors_names_sticky_wicket(self) -> None:
        """E: the hook's sticky-wicket half of AC4 had no test."""
        self.run_pass("scripts/a.py", SURVIVOR)
        self.run_pass("scripts/b.py", SURVIVOR)
        message = hook._stale_receipt_message(REPO, str(ISSUE), "7", "abc")
        self.assertIn("sticky-wicket", message)
        self.assertNotIn("Run the pre-close pass", message)


class OneReaderInvariantTests(unittest.TestCase):
    """F834 sticky-wicket change 5: a receipt field read outside
    preclose_passes.py is how batch_preflight.py drifted. Enforced, not remembered."""

    def test_no_receipt_field_is_read_outside_the_shared_module(self) -> None:
        import re
        tools = HERE.parent
        reads = re.compile(r"""(?:\.get\(|\[)["'](?:reviewed_sha|reviewed_patch_id|pass_history|pass_count)["']""")
        offenders = []
        for path in tools.rglob("*.py"):
            if path.name.startswith("test_") or path.name == "preclose_passes.py":
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if reads.search(line):
                    offenders.append(f"{path.relative_to(tools)}:{number}")
        self.assertEqual(offenders, [])


class ReviewedFieldShapeTests(unittest.TestCase):
    """harmonic-forge#1422 sticky PATCH #2: a non-string nested reviewed head
    is a corrupt receipt, never a silently dropped head."""

    def test_well_formed_receipt_passes(self) -> None:
        receipt = {"pass_history": [{"sha": "a" * 40}, {"sha": None}],
                   "post_verdict_check": {"head_sha": "b" * 40}, "reviewed_sha": "a" * 40}
        self.assertTrue(preclose_passes.reviewed_fields_well_formed(receipt))

    def test_non_string_pass_history_sha_is_corrupt(self) -> None:
        receipt = {"pass_history": [{"sha": ["a" * 40]}]}
        self.assertFalse(preclose_passes.reviewed_fields_well_formed(receipt))

    def test_non_string_post_verdict_head_is_corrupt(self) -> None:
        receipt = {"pass_history": [], "post_verdict_check": {"head_sha": 12345}}
        self.assertFalse(preclose_passes.reviewed_fields_well_formed(receipt))


class ChangeIdentityTests(ScratchRepo):
    """harmonic-forge#1077 AC1-AC4: the shared primitive, against real git.
    `base` plays origin/main; the checked-out `main` branch is the PR."""

    PAD = "# --\n" * 4
    BLOCK = PAD + "def f():\n    return 1\n" + PAD

    def head(self) -> str:
        return preclose.run("git", "rev-parse", "HEAD").stdout.strip()

    def identity(self) -> dict:
        return preclose_passes.change_identity(None, "HEAD", "base")

    def accepts(self, recorded: dict) -> bool:
        return preclose_passes.accepts(recorded, self.head(), None, None, "base")

    def on_base(self, relpath: str, body: str) -> None:
        """Main moves: commit `relpath` on `base`, then return to the PR."""
        git("checkout", "-q", "base", cwd=self.repo)
        self.commit(relpath, body)
        git("checkout", "-q", "main", cwd=self.repo)

    def seed_base(self, files: dict[str, str]) -> None:
        """Start main (and the PR) from these files."""
        for relpath, body in files.items():
            target = self.repo / relpath
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body)
        git("add", "-A", cwd=self.repo)
        git("commit", "-qm", "seed files", cwd=self.repo)
        git("branch", "-f", "base", "HEAD", cwd=self.repo)

    def test_change_identity_is_local_git_and_never_gh(self) -> None:
        """AC1."""
        self.commit("scripts/a.py")
        calls: list[list[str]] = []
        real = subprocess.run

        def recording(argv, *args, **kwargs):
            calls.append(list(argv))
            return real(argv, *args, **kwargs)

        with patch.object(preclose_passes.subprocess, "run", side_effect=recording):
            identity = self.identity()
        self.assertEqual(identity, {
            "head_sha": self.head(),
            "merge_base_sha": preclose.run("git", "merge-base", "base", "HEAD").stdout.strip(),
            "tree": preclose.run("git", "rev-parse", "HEAD^{tree}").stdout.strip()})
        self.assertTrue(calls)
        # harmonic-forge#1714: the isolated git runs its absolute binary.
        self.assertTrue(all(os.path.basename(call[0]) == "git" for call in calls), calls)

    def test_exact_head_is_accepted(self) -> None:
        """(a)."""
        self.commit("scripts/a.py")
        self.assertTrue(self.accepts(self.identity()))

    def test_edit_to_a_second_identical_block_is_refused(self) -> None:
        """AC2: the hole patch-id left open. Same patch-id, different tree."""
        self.seed_base({"lib.py": self.BLOCK + self.BLOCK})
        self.commit("lib.py", self.BLOCK.replace("1", "2") + self.BLOCK)
        reviewed, reviewed_patch = self.identity(), preclose.local_patch_id("base", "HEAD")
        git("reset", "-q", "--hard", "base", cwd=self.repo)
        self.commit("lib.py", self.BLOCK + self.BLOCK.replace("1", "2"))
        self.assertEqual(preclose.local_patch_id("base", "HEAD"), reviewed_patch)
        self.assertFalse(self.accepts(reviewed))

    def test_clean_rebase_onto_moved_main_is_accepted(self) -> None:
        """AC3."""
        self.commit("scripts/a.py")
        reviewed = self.identity()
        self.on_base("unrelated.txt", "u\n")
        git("rebase", "-q", "base", cwd=self.repo)
        self.assertNotEqual(self.head(), reviewed["head_sha"])
        self.assertTrue(self.accepts(reviewed))

    def test_main_moved_but_head_not_rebased_is_accepted(self) -> None:
        """AC3: cur_base is merge-base(main, head), never main's tip."""
        self.commit("scripts/a.py")
        reviewed = self.identity()
        git("commit", "-q", "--amend", "-m", "reworded", cwd=self.repo)  # new SHA, same tree
        self.on_base("unrelated.txt", "u\n")
        self.assertNotEqual(self.head(), reviewed["head_sha"])
        self.assertTrue(self.accepts(reviewed))
        tip = preclose.run("git", "rev-parse", "base").stdout.strip()
        self.assertFalse(preclose_passes.accepts(reviewed, self.head(), tip, None, "base"))

    def test_conflicting_replay_is_refused(self) -> None:
        """AC3: a replay that conflicts is refused, however the head resolved it."""
        self.seed_base({"lib.py": "a\nb\nc\n"})
        self.commit("lib.py", "a\nB-feature\nc\n")
        reviewed = self.identity()
        self.on_base("lib.py", "a\nB-main\nc\n")
        git("reset", "-q", "--hard", "base", cwd=self.repo)
        self.commit("lib.py", "a\nB-feature\nc\n")  # the conflict, resolved to the PR side
        self.assertFalse(self.accepts(reviewed))

    def test_head_committing_the_conflict_marker_tree_is_refused(self) -> None:
        """AC3, preclose pass 1: the head commits merge-tree's conflicted
        tree verbatim, so the tree comparison matches and only the replay's
        nonzero exit refuses it."""
        self.seed_base({"lib.py": "a\nb\nc\n"})
        self.commit("lib.py", "a\nB-feature\nc\n")
        reviewed = self.identity()
        self.on_base("lib.py", "a\nB-main\nc\n")
        # By SHA, as accepts() passes it: the markers embed the ref names.
        base_sha = preclose.run("git", "rev-parse", "base").stdout.strip()
        replay = subprocess.run(
            ["git", "merge-tree", "--write-tree", "--merge-base",
             reviewed["merge_base_sha"], base_sha, reviewed["head_sha"]],
            cwd=self.repo, capture_output=True, text=True, check=False)
        self.assertNotEqual(replay.returncode, 0)
        marker_tree = replay.stdout.split()[0]
        head = preclose.run("git", "commit-tree", marker_tree, "-p", "base",
                            "-m", "markers").stdout.strip()
        git("reset", "-q", "--hard", head, cwd=self.repo)
        self.assertIn("<<<<<<<", (self.repo / "lib.py").read_text())
        self.assertEqual(preclose.run("git", "rev-parse", "HEAD^{tree}").stdout.strip(),
                         marker_tree)
        self.assertFalse(self.accepts(reviewed))

    def test_extra_change_after_a_rebase_is_refused(self) -> None:
        """AC3: any non-exempt tree difference."""
        self.commit("scripts/a.py")
        reviewed = self.identity()
        self.on_base("unrelated.txt", "u\n")
        git("rebase", "-q", "base", cwd=self.repo)
        self.commit("scripts/extra.py")
        self.assertFalse(self.accepts(reviewed))

    PACKAGE = {"name": "x", "version": "1.0.0", "dependencies": {"a": {"version": "1"}}}
    LOCK = {"name": "x", "version": "1.0.0", "lockfileVersion": 3,
            "packages": {"": {"name": "x", "version": "1.0.0"},
                         "node_modules/a": {"version": "1"}}}

    def reviewed_then_rebased(self, package: dict | None = None) -> dict:
        package = self.PACKAGE if package is None else package
        self.seed_base({"frontend/package.json": json.dumps(package, indent=2) + "\n",
                        "frontend/package-lock.json": json.dumps(self.LOCK, indent=2) + "\n",
                        "other.json": json.dumps({"version": "1.0.0"}) + "\n"})
        self.commit("scripts/a.py")
        reviewed = self.identity()
        self.on_base("unrelated.txt", "u\n")
        git("rebase", "-q", "base", cwd=self.repo)
        return reviewed

    def bump(self, relpath: str, document: dict) -> None:
        self.commit(relpath, json.dumps(document, indent=2) + "\n")

    def test_top_level_version_bumps_are_exempt(self) -> None:
        """AC4: package.json version, package-lock.json version and packages[""].version."""
        reviewed = self.reviewed_then_rebased()
        self.bump("frontend/package.json", {**self.PACKAGE, "version": "1.0.1"})
        lock = json.loads(json.dumps(self.LOCK))
        lock["version"] = lock["packages"][""]["version"] = "1.0.1"
        self.bump("frontend/package-lock.json", lock)
        self.assertTrue(self.accepts(reviewed))

    def test_nested_version_change_is_refused(self) -> None:
        """AC4: only the listed keys; a nested "version" is a real change."""
        reviewed = self.reviewed_then_rebased()
        package = json.loads(json.dumps(self.PACKAGE))
        package["dependencies"]["a"]["version"] = "2"
        self.bump("frontend/package.json", package)
        self.assertFalse(self.accepts(reviewed))

    def test_nested_lockfile_version_change_is_refused(self) -> None:
        reviewed = self.reviewed_then_rebased()
        lock = json.loads(json.dumps(self.LOCK))
        lock["packages"]["node_modules/a"]["version"] = "2"
        self.bump("frontend/package-lock.json", lock)
        self.assertFalse(self.accepts(reviewed))

    def test_symlinked_package_json_is_never_exempt(self) -> None:
        """F1036 epoch 2 survivor 3: a symlink's blob is its link text, so a
        retargeted package.json symlink is refused, never parsed as JSON."""
        self.seed_base({"README": "r\n"})
        link = self.repo / "frontend" / "package.json"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to('{"version":"1.0.0"}')
        git("add", "-A", cwd=self.repo)
        git("commit", "-qm", "link", cwd=self.repo)
        git("branch", "-f", "base", "HEAD", cwd=self.repo)
        self.commit("scripts/a.py")
        reviewed = self.identity()
        self.on_base("unrelated.txt", "u\n")
        git("rebase", "-q", "base", cwd=self.repo)
        link.unlink()
        link.symlink_to('{"version":"1.0.1"}')
        git("add", "-A", cwd=self.repo)
        git("commit", "-qm", "retarget", cwd=self.repo)
        self.assertFalse(self.accepts(reviewed))

    def test_version_in_another_json_file_is_refused(self) -> None:
        reviewed = self.reviewed_then_rebased()
        self.bump("other.json", {"version": "1.0.1"})
        self.assertFalse(self.accepts(reviewed))

    def test_a_version_bump_beside_another_package_change_is_refused(self) -> None:
        reviewed = self.reviewed_then_rebased()
        self.bump("frontend/package.json", {**self.PACKAGE, "version": "1.0.1", "private": True})
        self.assertFalse(self.accepts(reviewed))

    TYPED = {**PACKAGE, "private": True, "weight": 1, "ratio": 1.5, "files": ["a", "b"]}

    def test_json_exemption_is_type_strict(self) -> None:
        """Preclose pass 1: Python == equates true, 1 and 1.0; the exemption
        must not. Key sets and list order are exact too."""
        for change in ({"private": 1}, {"weight": 1.0}, {"weight": True},
                       {"files": ["b", "a"]}, {"extra": None}):
            with self.subTest(change=change):
                self.setUp()
                reviewed = self.reviewed_then_rebased(self.TYPED)
                self.bump("frontend/package.json", {**self.TYPED, "version": "1.0.1", **change})
                self.assertFalse(self.accepts(reviewed))

    def test_json_exemption_compares_numbers_exactly(self) -> None:
        """F1036 epoch 2 survivor 3: 1.5 and 1.5000000000000001 parse to the
        same float; they must not be the same JSON value."""
        reviewed = self.reviewed_then_rebased(self.TYPED)
        text = json.dumps({**self.TYPED, "version": "1.0.1"}, indent=2) + "\n"
        self.commit("frontend/package.json", text.replace("1.5", "1.5000000000000001"))
        self.assertFalse(self.accepts(reviewed))

    def test_json_exemption_still_accepts_a_typed_document(self) -> None:
        reviewed = self.reviewed_then_rebased(self.TYPED)
        self.bump("frontend/package.json", {**self.TYPED, "version": "1.0.1"})
        self.assertTrue(self.accepts(reviewed))

    def test_accepts_returns_false_on_every_error(self) -> None:
        """accepts never raises, so the preflight and the merge hook agree."""
        self.commit("scripts/a.py")
        missing = {"head_sha": "f" * 40, "merge_base_sha": "e" * 40, "tree": "d" * 40}
        self.assertFalse(preclose_passes.accepts(missing, self.head(), None, None, "base"))
        self.assertFalse(preclose_passes.accepts(self.identity(), "not-a-sha", None, None, "base"))
        self.assertFalse(preclose_passes.accepts(missing, self.head(), None,
                                                 "/nonexistent/repo", "base"))
        self.assertFalse(preclose_passes.accepts(missing, self.head(), None,
                                                 lambda: None, "base"))

    def test_legacy_entry_is_accepted_at_its_exact_sha_only(self) -> None:
        """AC6: a pass recorded before #1077 carries a patch-id, not an identity."""
        self.commit("scripts/a.py")
        legacy = {"sha": self.head(), "patch_id": preclose.local_patch_id("base", "HEAD")}
        self.assertTrue(preclose_passes.accepts_entry(legacy, self.head(), None, "base"))
        self.on_base("unrelated.txt", "u\n")
        git("rebase", "-q", "base", cwd=self.repo)
        self.assertEqual(preclose.local_patch_id("base", "HEAD"), legacy["patch_id"])
        self.assertFalse(preclose_passes.accepts_entry(legacy, self.head(), None, "base"))
        self.assertIn("harmonic-forge#1077", preclose_passes.legacy_message(legacy, self.head()))


class HookChangeIdentityTests(ScratchRepo):
    """AC2/AC3/AC6 through the real hook, the real receipt and a real cache
    clone fetched from a local stand-in for GitHub (no network)."""

    PR = "7"

    def setUp(self) -> None:
        super().setUp()
        self.remote = Path(tempfile.mkdtemp()) / "github.git"
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.remote.parent)]))
        git("init", "-q", "--bare", str(self.remote), cwd=self.repo)
        # GitHub serves any commit in the repository by SHA; so does this.
        git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=self.remote)
        remote = patch.object(hook, "_cache_remote_url", return_value=str(self.remote))
        remote.start()
        self.addCleanup(remote.stop)
        self.commit("scripts/a.py")
        self.plan(tier="fast")
        self.complete()
        self.reviewed = preclose.find_receipt(REPO, ISSUE)["reviewed_sha"]
        self.publish()

    def head(self) -> str:
        return preclose.run("git", "rev-parse", "HEAD").stdout.strip()

    def publish(self) -> None:
        """What GitHub would show: `base` as main, HEAD as the PR head."""
        git("push", "-q", "--force", str(self.remote), "base:refs/heads/main",
            f"HEAD:refs/pull/{self.PR}/head", cwd=self.repo)

    def ok(self, head: str | None = None) -> bool:
        return hook._preclose_receipt_ok(REPO, str(ISSUE), head or self.head(), self.PR)

    def preflight(self) -> str | None:
        import batch_preflight
        prs = json.dumps([{"number": int(self.PR), "headRefName": f"fix/{ISSUE}-x",
                           "headRefOid": self.head()}])
        with patch.object(batch_preflight, "_gh", return_value=prs):
            return batch_preflight._stale_preclose_receipt(REPO, str(ISSUE))

    def test_clean_rebase_onto_moved_main_is_accepted(self) -> None:
        PassCapTests.rebase_onto_moved_base(self)
        self.publish()
        self.assertNotEqual(self.head(), self.reviewed)
        self.assertTrue(self.ok())
        self.assertIsNone(self.preflight())

    def test_exact_head_is_fetched_and_a_failed_fetch_denies(self) -> None:
        """harmonic-forge#1757 AC1/AC3 (replacing #1077's "exact head needs no
        fetch"): an exact head is accepted only after the fetch, and an
        unreachable remote denies it, with the cache-priming instruction.
        Kill check 4: treating a failed checkout as "skip the check" fails
        this."""
        self.assertTrue(self.ok(self.reviewed))
        with patch.object(hook, "_cache_remote_url", return_value="/nonexistent/remote.git"):
            self.assertFalse(self.ok(self.reviewed))
            message = hook._stale_receipt_message(REPO, str(ISSUE), self.PR, self.reviewed)
        self.assertIn("prime it and retry", message)
        self.assertIn(hook._priming_command(REPO, self.PR), message)
        self.assertNotIn("harmonic-forge#1757", message)

    def test_second_identical_block_edit_is_refused(self) -> None:
        """AC2, end to end: the reviewed head edits block 1; the PR now edits block 2."""
        block = ChangeIdentityTests.BLOCK
        git("reset", "-q", "--hard", "base", cwd=self.repo)
        self.commit("lib.py", block + block)
        git("branch", "-f", "base", "HEAD", cwd=self.repo)
        self.commit("lib.py", block.replace("1", "2") + block)
        self.plan(tier="fast")
        self.complete()
        reviewed_patch = preclose.local_patch_id("base", "HEAD")
        git("reset", "-q", "--hard", "base", cwd=self.repo)
        self.commit("lib.py", block + block.replace("1", "2"))
        self.assertEqual(preclose.local_patch_id("base", "HEAD"), reviewed_patch)
        self.publish()
        self.assertFalse(self.ok())

    def test_real_change_is_denied(self) -> None:
        self.commit("scripts/extra.py")
        self.publish()
        self.assertFalse(self.ok())

    def test_fetch_failure_denies_and_preflight_agrees(self) -> None:
        PassCapTests.rebase_onto_moved_base(self)
        self.publish()
        with patch.object(hook, "_cache_remote_url", return_value="/nonexistent/remote.git"):
            self.assertFalse(self.ok())
            self.assertIn("WILL halt", self.preflight())

    def test_fetch_timeout_denies(self) -> None:
        PassCapTests.rebase_onto_moved_base(self)
        self.publish()
        with patch.object(hook, "FETCH_BUDGET_SECONDS", 0):
            self.assertFalse(self.ok())

    def test_pr_head_that_moved_after_the_read_denies(self) -> None:
        """The fetched PR head must be the head the hook was asked about."""
        PassCapTests.rebase_onto_moved_base(self)
        rebased = self.head()
        self.commit("scripts/later.py")
        self.publish()
        self.assertFalse(self.ok(rebased))

    def test_legacy_receipt_exact_sha_accepted_rebased_denied_naming_1077(self) -> None:
        """AC6: a patch-id-only receipt is never accepted by patch-id any more."""
        receipt = preclose.find_receipt(REPO, ISSUE)
        legacy_pass = {"sha": self.reviewed, "patch_id": preclose.local_patch_id("base", "HEAD"),
                       "surviving": 0, "epoch": 0}
        receipt["pass_history"] = [legacy_pass]
        receipt.pop("reviewed_change_identity", None)
        preclose.write_receipt(REPO, ISSUE, self.reviewed, receipt["refuters"], "complete",
                               extra=receipt)
        self.assertTrue(self.ok(self.reviewed))
        PassCapTests.rebase_onto_moved_base(self)
        self.publish()
        self.assertEqual(preclose.local_patch_id("base", "HEAD"), legacy_pass["patch_id"])
        self.assertFalse(self.ok())
        message = hook._stale_receipt_message(REPO, str(ISSUE), self.PR, self.head())
        self.assertIn("harmonic-forge#1077", message)
        self.assertIn("re-review", message)

    def test_batch_preflight_at_the_cap_never_offers_a_third_pass(self) -> None:
        self.commit("scripts/b.py")
        self.plan(tier="fast")
        self.complete()
        self.commit("scripts/c.py")
        self.publish()
        message = self.preflight()
        self.assertIn("WILL halt", message)
        self.assertIn("Escalate to the operator", message)
        self.assertNotIn("Re-run", message)

    def test_stale_message_below_the_cap_still_offers_a_pass(self) -> None:
        self.assertIn("Run the pre-close pass",
                      hook._stale_receipt_message(REPO, str(ISSUE), self.PR, "abc"))

    def test_stale_message_at_the_cap_never_offers_a_third_pass(self) -> None:
        self.commit("scripts/b.py")
        self.plan(tier="fast")
        self.complete()
        message = hook._stale_receipt_message(REPO, str(ISSUE), self.PR, "abc")
        self.assertNotIn("Run the pre-close pass", message)
        self.assertIn("Escalate to the operator", message)


class HookMergeBaseTests(ScratchRepo):
    """harmonic-forge#1757: the merge gate accepts a head only when the
    accepting entry's recorded merge base is an ancestor of main as freshly
    fetched into the cache clone, by every acceptance mode. A local bare repo
    stands in for GitHub (no network). The foreign base `F` has `base`'s tree
    and `base` as parent, so a replay from it is the same replay; only its
    place in history differs."""

    PR = "7"
    OTHER = "vitalharmony/other"

    def setUp(self) -> None:
        super().setUp()
        self.remote = Path(tempfile.mkdtemp()) / "github.git"
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.remote.parent)]))
        git("init", "-q", "--bare", str(self.remote), cwd=self.repo)
        git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=self.remote)
        self.urls = {REPO: str(self.remote)}
        remote = patch.object(hook, "_cache_remote_url",
                              side_effect=lambda repo: self.urls.get(repo, "/nonexistent.git"))
        remote.start()
        self.addCleanup(remote.stop)
        self.commit("scripts/a.py")
        self.plan(tier="fast")
        self.complete()
        self.reviewed = self.head()
        self.real_base = self.identity()["merge_base_sha"]
        self.foreign = _sh(self.repo, "commit-tree", "base^{tree}", "-p", "base", "-m", "foreign")
        self.publish()
        git("push", "-q", "--force", str(self.remote), f"{self.foreign}:refs/heads/foreign",
            cwd=self.repo)

    def head(self) -> str:
        return _sh(self.repo, "rev-parse", "HEAD")

    def identity(self) -> dict:
        return preclose_passes.entry_identity(
            preclose_passes.reviewed(preclose.find_receipt(REPO, ISSUE)))

    def publish(self, main: str = "base") -> None:
        git("push", "-q", "--force", str(self.remote), f"{main}:refs/heads/main",
            f"HEAD:refs/pull/{self.PR}/head", cwd=self.repo)

    def set_receipt(self, change) -> None:
        receipt = preclose.find_receipt(REPO, ISSUE)
        change(receipt)
        preclose.write_receipt(REPO, ISSUE, receipt["reviewed_sha"], receipt["refuters"],
                               "complete", extra=receipt)

    def set_base(self, sha: str) -> None:
        def change(receipt: dict) -> None:
            receipt["pass_history"][-1]["change_identity"]["merge_base_sha"] = sha
        self.set_receipt(change)

    def ok(self, head: str | None = None, pr_repo: str | None = None) -> bool:
        return hook._preclose_receipt_ok(REPO, str(ISSUE), head or self.head(), self.PR,
                                         pr_repo=pr_repo)

    def deny(self, head: str | None = None) -> str:
        return hook._stale_receipt_message(REPO, str(ISSUE), self.PR, head or self.head())

    def clone(self, repo: str = REPO) -> Path:
        return hook._cache_path(repo)

    def test_exact_head_on_a_base_on_main_is_accepted(self) -> None:
        self.assertEqual(self.real_base, _sh(self.repo, "rev-parse", "base"))
        self.assertTrue(self.ok(self.reviewed))

    def test_exact_head_with_a_foreign_base_is_refused_naming_both(self) -> None:
        """AC1/AC2. Kill check 1: removing the `--is-ancestor` check fails this."""
        self.set_base(self.foreign)
        self.assertFalse(self.ok(self.reviewed))
        message = self.deny(self.reviewed)
        main = _sh(self.repo, "rev-parse", "base")
        self.assertIn("harmonic-forge#1757", message)
        self.assertIn(f"merge base {self.foreign[:12]} is not an ancestor of main as fetched "
                      f"({main[:12]})", message)
        self.assertNotIn("prime it and retry", message)
        import batch_preflight
        prs = json.dumps([{"number": int(self.PR), "headRefName": f"fix/{ISSUE}-x",
                           "headRefOid": self.reviewed}])
        with patch.object(batch_preflight, "_gh", return_value=prs):
            self.assertIn("harmonic-forge#1757",
                          batch_preflight._stale_preclose_receipt(REPO, str(ISSUE)))

    def test_a_replace_ref_in_the_clone_cannot_fake_the_ancestry(self) -> None:
        """Kill check 2: running the check with `_cache_git` (plain git, which
        follows replace refs) instead of the isolated `run_git` fails this."""
        self.assertTrue(self.ok(self.reviewed))  # the clone now exists
        self.set_base(self.foreign)
        clone, main = self.clone(), _sh(self.repo, "rev-parse", "base")
        _sh(self.repo, "push", "-q", str(clone), f"{self.foreign}:refs/keep/foreign")
        fake = _sh(clone, "commit-tree", f"{main}^{{tree}}", "-p", self.foreign, "-m", "fake")
        _sh(clone, "replace", main, fake)
        plain = subprocess.run(["git", "-C", str(clone), "merge-base", "--is-ancestor",
                                self.foreign, hook.CACHE_MAIN_REF], check=False)
        self.assertEqual(plain.returncode, 0, "the fixture must fool plain git")
        self.assertFalse(self.ok(self.reviewed))

    def test_the_base_check_refuses_when_its_deadline_is_spent(self) -> None:
        """Pass-2 PATCH (AC3, timed out): no budget left for the ancestry read."""
        self.assertTrue(self.ok(self.reviewed))  # the clone now exists
        why = hook._base_on_main(str(self.clone()), time.monotonic() - 1, self.real_base)
        self.assertEqual(why, hook.FETCH_FAILED)

    def test_the_base_check_refuses_when_the_ancestry_read_times_out(self) -> None:
        """Pass-2 PATCH (AC3, timed out): a TimeoutExpired from merge-base refuses."""
        self.assertTrue(self.ok(self.reviewed))
        real = preclose_passes.run_git

        def slow(path, *args, **kwargs):
            if args[:1] == ("merge-base",):
                raise subprocess.TimeoutExpired(["git", *args], 1)
            return real(path, *args, **kwargs)
        with patch.object(preclose_passes, "run_git", side_effect=slow):
            self.assertFalse(self.ok(self.reviewed))
            why = hook._base_on_main(str(self.clone()), time.monotonic() + 30, self.real_base)
        self.assertEqual(why, hook.FETCH_FAILED)

    def test_the_base_check_refuses_on_any_other_error(self) -> None:
        """Pass-2 PATCH: an error reading the clone refuses, naming the base."""
        self.assertTrue(self.ok(self.reviewed))
        real = preclose_passes.run_git

        def broken(path, *args, **kwargs):
            if args[:1] == ("merge-base",):
                raise OSError("unreadable clone")
            return real(path, *args, **kwargs)
        with patch.object(preclose_passes, "run_git", side_effect=broken):
            self.assertFalse(self.ok(self.reviewed))
            why = hook._base_on_main(str(self.clone()), time.monotonic() + 30, self.real_base)
        self.assertTrue(why.startswith(f"{hook.BASE_NOT_ON_MAIN}:{self.real_base}:"), why)

    def test_the_deny_reuses_the_decision_and_never_fetches_again(self) -> None:
        """Pass-2 PATCH: the deny text is built from the decision's own reason,
        so a slow remote costs one fetch budget, not two, and the message
        cannot disagree with the decision."""
        self.set_base(self.foreign)
        why_out: list = []
        self.assertFalse(hook._preclose_receipt_ok(REPO, str(ISSUE), self.reviewed, self.PR,
                                                   why_out=why_out))
        with patch.object(hook, "_cache_checkout",
                          side_effect=AssertionError("second fetch")) as fetch:
            message = hook._stale_receipt_message(REPO, str(ISSUE), self.PR, self.reviewed,
                                                  why_out)
        fetch.assert_not_called()
        self.assertIn(f"merge base {self.foreign[:12]}", message)
        self.assertIn("ask the operator", message)
        self.assertNotIn("run the pre-close pass again", message)
        self.assertNotIn("--plan", message)

    def test_at_the_pass_cap_the_route_leads_and_the_base_follows(self) -> None:
        """Pass-2 PATCH: a foreign base never replaces the cap or cluster route
        (harmonic-forge#834 AC4: at the cap, never tell the session to run a pass)."""
        self.set_base(self.foreign)
        why_out: list = []
        self.assertFalse(hook._preclose_receipt_ok(REPO, str(ISSUE), self.reviewed, self.PR,
                                                   why_out=why_out))
        with patch.object(preclose_passes, "route_text", return_value="CAP ROUTE"):
            message = hook._stale_receipt_message(REPO, str(ISSUE), self.PR, self.reviewed,
                                                  why_out)
        self.assertIn("CAP ROUTE", message)
        self.assertLess(message.index("CAP ROUTE"), message.index("merge base"))

    def test_a_stale_clone_whose_old_main_had_the_base_is_refused(self) -> None:
        """Kill check 3: skipping the fetch on an exact head fails this."""
        self.publish(main=self.foreign)
        self.set_base(self.foreign)
        self.assertTrue(self.ok(self.reviewed))  # main had F then
        self.publish(main="base")  # main rewritten: F is gone from it
        self.assertFalse(self.ok(self.reviewed))

    def test_a_clean_replay_with_a_foreign_base_is_refused(self) -> None:
        """AC4. Kill check 5: running the check only on an exact head fails this."""
        PassCapTests.rebase_onto_moved_base(self)
        self.publish()
        self.assertNotEqual(self.head(), self.reviewed)
        self.assertTrue(self.ok(), "the control: a clean replay from the real base")
        self.set_base(self.foreign)
        self.assertFalse(self.ok())

    def test_a_rebase_verdict_reads_its_own_base(self) -> None:
        """AC4 with harmonic-forge#1756: the base is the accepting entry's (the
        verdict's), not the last pass's. Kill check 6: reading the last pass's
        base fails this."""
        self.commit("scripts/resolved.py")
        self.publish()
        resolved = self.head()

        def verdict(base: str):
            def change(receipt: dict) -> None:
                receipt["rebase_verdict"] = {
                    "sha": resolved, "pass_sha": receipt["pass_history"][-1]["sha"],
                    "change_identity": {"head_sha": resolved, "merge_base_sha": base}}
            return change
        self.set_receipt(verdict(self.real_base))
        self.assertTrue(self.ok(resolved), "the control: a verdict on the real base")
        self.set_receipt(verdict(self.foreign))
        self.assertFalse(self.ok(resolved))

    def test_a_base_the_remote_never_had_is_refused_naming_both(self) -> None:
        """AC2: no priming text, since priming cannot fetch it."""
        unpushed = _sh(self.repo, "commit-tree", "base^{tree}", "-p", "base", "-m", "local")
        self.set_base(unpushed)
        self.assertFalse(self.ok(self.reviewed))
        message = self.deny(self.reviewed)
        main = _sh(self.repo, "rev-parse", "base")
        self.assertIn(f"merge base {unpushed[:12]} is not on the remote; main as fetched is "
                      f"({main[:12]})", message)
        self.assertNotIn("prime it and retry", message)
        # Post-verdict PATCH: no promise about --plan or which main to fetch;
        # the operator stop only.
        self.assertIn("Stop and ask the operator", message)
        self.assertNotIn("origin/main", message)
        self.assertNotIn("--plan", message)

    def test_a_failed_fetch_refuses_with_the_priming_command(self) -> None:
        """AC3."""
        self.urls[REPO] = "/nonexistent/remote.git"
        self.assertFalse(self.ok(self.reviewed))
        message = self.deny(self.reviewed)
        self.assertIn(hook._priming_command(REPO, self.PR), message)
        self.assertNotIn("harmonic-forge#1757", message)

    def _hold_in_fetch(self, recorded: dict):
        """harmonic-forge#1993: start a `_cache_checkout` of REPO on a thread
        that stops inside its first fetch, holding the clone's lock. Returns
        `(fetches, release, results, run, thread)`; `fetches` lists each
        thread's name as its fetch starts. The `_cache_git` patch is undone by
        cleanup, after the thread is released."""
        real = hook._cache_git
        first_in, release = threading.Event(), threading.Event()
        fetches: list[str] = []
        guard = threading.Lock()

        def gated(path, *args, **kwargs):
            if "fetch" in args:
                with guard:
                    fetches.append(threading.current_thread().name)
                    first = len(fetches) == 1
                if first:
                    first_in.set()
                    release.wait(10)
            return real(path, *args, **kwargs)
        patcher = patch.object(hook, "_cache_git", side_effect=gated)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(release.set)
        results: dict = {}

        def run(name: str, repo: str) -> None:
            results[name] = hook._cache_checkout(repo, self.PR, self.reviewed, recorded)
        thread = threading.Thread(target=run, args=("one", REPO), name="one")
        thread.start()
        self.assertTrue(first_in.wait(10), "thread one never reached its fetch")
        return fetches, release, results, run, thread

    def test_two_fetches_of_one_clone_are_serialized(self) -> None:
        """harmonic-forge#1993 AC1. Kill check 1: without the flock, thread two
        fetches while thread one holds the clone."""
        self.assertTrue(self.ok(self.reviewed))  # the clone exists: no init race
        fetches, release, results, run, one = self._hold_in_fetch(self.identity())
        two = threading.Thread(target=run, args=("two", REPO), name="two")
        two.start()
        time.sleep(0.5)
        self.assertEqual(fetches, ["one"], "thread two fetched while thread one held the clone")
        release.set()
        one.join(15)
        two.join(15)
        for name in ("one", "two"):
            self.assertIsInstance(results.get(name), tuple, f"thread {name}: {results.get(name)!r}")
        self.assertEqual(fetches[:2], ["one", "two"])

    def test_a_held_clone_refuses_within_the_fetch_budget(self) -> None:
        """harmonic-forge#1993 AC2. The clone is held for 2 s against a 1 s budget.
        Kill check 2: a wait that does not spend the budget outlasts the holder
        and then fetches, so the call does not refuse."""
        self.assertTrue(self.ok(self.reviewed))
        recorded = self.identity()
        lock_path = hook._cache_lock_path(self.clone())
        with open(lock_path, "a") as held, patch.object(hook, "FETCH_BUDGET_SECONDS", 1):
            fcntl.flock(held, fcntl.LOCK_EX)
            freer = threading.Timer(2, fcntl.flock, args=(held, fcntl.LOCK_UN))
            freer.start()
            self.addCleanup(freer.cancel)
            started = time.monotonic()
            why = hook._cache_checkout(REPO, self.PR, self.reviewed, recorded)
            elapsed = time.monotonic() - started
            # Asserted before the lock is taken again: a wait with no budget
            # would block on it for good.
            self.assertEqual(why, hook.FETCH_FAILED)
            self.assertLess(elapsed, 1.5)
            freer.join(5)
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertFalse(self.ok(self.reviewed))
            message = self.deny(self.reviewed)
            fcntl.flock(held, fcntl.LOCK_UN)
        self.assertIn("prime it and retry", message)
        self.assertTrue(self.ok(self.reviewed), "a freed clone fetches again")

    def test_a_repo_named_like_a_lock_file_shares_nothing(self) -> None:
        """harmonic-forge#1993 pass 1: `owner/name.lock` is a valid repo, and its
        clone directory never sits where `owner/name`'s lock file goes, in
        either order."""
        dotted = REPO + ".lock"
        self.urls[dotted] = str(self.remote)
        recorded = self.identity()
        self.assertIsInstance(hook._cache_checkout(dotted, self.PR, self.reviewed, recorded), tuple)
        self.assertIsInstance(hook._cache_checkout(REPO, self.PR, self.reviewed, recorded), tuple)
        self.assertNotEqual(hook._cache_lock_path(self.clone()), self.clone(dotted))

    def test_another_repos_clone_does_not_wait(self) -> None:
        """harmonic-forge#1993 AC3. Kill check 3: one lock shared by every clone
        makes the other repo wait out its budget and refuse."""
        self.assertTrue(self.ok(self.reviewed))
        self.urls[self.OTHER] = str(self.remote)
        recorded = self.identity()
        with patch.object(hook, "FETCH_BUDGET_SECONDS", 3):
            fetches, release, results, run, one = self._hold_in_fetch(recorded)
            other = hook._cache_checkout(self.OTHER, self.PR, self.reviewed, recorded)
            release.set()
            one.join(15)
        self.assertIsInstance(other, tuple, f"the other repo's clone: {other!r}")
        self.assertIsInstance(results.get("one"), tuple)

    def test_a_malformed_identity_is_never_read_as_legacy(self) -> None:
        """Sticky-wicket PATCH item C: a change_identity with no head_sha, on
        a pass whose sha is the PR head, is refused, not accepted as a legacy
        exact-SHA pass with no fetch and no base check."""
        def change(receipt: dict) -> None:
            entry = receipt["pass_history"][-1]
            entry["change_identity"] = {"merge_base_sha": self.foreign}
            entry["sha"] = self.reviewed
        self.set_receipt(change)
        self.assertFalse(self.ok(self.reviewed))
        legacy = {"sha": self.reviewed}
        self.assertTrue(hook._accepts_last(REPO, self.reviewed, self.PR, legacy)[0],
                        "the control: a real legacy pass is still exact-SHA accepted")

    def test_no_pr_to_fetch_refuses_an_identity_bearing_pass(self) -> None:
        self.assertFalse(hook._preclose_receipt_ok(REPO, str(ISSUE), self.reviewed, None))

    def test_a_cross_repo_half_is_checked_in_its_own_repo(self) -> None:
        """Operator ruling Q1: with `pr_repo`, the clone fetched and the main
        checked are the PR repo's. Kill check 7 is the route hook's test."""
        self.urls = {self.OTHER: str(self.remote)}
        self.assertTrue(self.ok(self.reviewed, pr_repo=self.OTHER))
        self.assertTrue((self.clone(self.OTHER) / "HEAD").exists())
        self.assertFalse(self.ok(self.reviewed), "the issue repo has no such remote")
        self.set_base(self.foreign)
        self.assertFalse(self.ok(self.reviewed, pr_repo=self.OTHER))


_SETUP_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t.test", "GIT_COMMITTER_NAME": "t",
              "GIT_COMMITTER_EMAIL": "t@t.test", "GIT_CONFIG_GLOBAL": "/dev/null",
              "GIT_CONFIG_NOSYSTEM": "1"}


def _sh(cwd: Path, *args: str) -> str:
    """Fixture git (never the code under test): fixed identity, no user config."""
    env = {**os.environ, **_SETUP_ENV}
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT"):
        env.pop(key, None)
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


class IsolatedGitTests(unittest.TestCase):
    """harmonic-forge#1714: one isolated git for the whole preclose gate path.

    A reviewed commit `rec` on `base`; main moves twice (`conflict`: the same
    line; `clean`: an unrelated file); a twin of `rec` is rebuilt on each."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        r = self.repo
        _sh(r, "init", "-q", "-b", "main")
        _sh(r, "remote", "add", "origin", "https://github.com/vitalharmony/hrse.git")
        (r / "f.txt").write_text("a\nb\nc\n")
        (r / "sub").mkdir()
        (r / "sub" / "s.txt").write_text("s\n")
        _sh(r, "add", "-A")
        _sh(r, "commit", "-qm", "base")
        self.base = _sh(r, "rev-parse", "HEAD")
        (r / "f.txt").write_text("a\nFEAT\nc\n")
        _sh(r, "commit", "-qam", "feat")
        self.rec = _sh(r, "rev-parse", "HEAD")
        self.recorded = {"head_sha": self.rec, "merge_base_sha": self.base}
        # main moves without touching f.txt: the twin is a clean replay.
        _sh(r, "checkout", "-q", "-b", "moved", self.base)
        (r / "g.txt").write_text("g\n")
        _sh(r, "add", "-A")
        _sh(r, "commit", "-qm", "unrelated")
        self.clean_base = _sh(r, "rev-parse", "HEAD")
        _sh(r, "cherry-pick", self.rec)
        self.clean_twin = _sh(r, "rev-parse", "HEAD")
        # main moves on the same line: the twin needs a hand resolution.
        _sh(r, "checkout", "-q", "-b", "conflicting", self.base)
        (r / "f.txt").write_text("a\nMAIN\nc\n")
        _sh(r, "commit", "-qam", "main-moves")
        self.conflict_base = _sh(r, "rev-parse", "HEAD")
        (r / "f.txt").write_text("a\nFEAT\nc\n")
        _sh(r, "commit", "-qam", "twin")
        self.conflict_twin = _sh(r, "rev-parse", "HEAD")
        _sh(r, "checkout", "-q", "main")
        self.sentinel = self.tmp / "SENTINEL"

    def accepts(self, twin: str, base: str, repo_dir=None) -> bool:
        return preclose_passes.accepts(self.recorded, twin, base, str(repo_dir or self.repo))

    def configure_driver(self, *, attribute: bool = False) -> None:
        _sh(self.repo, "config", "merge.sent.driver", f"touch {self.sentinel}; exit 1")
        if attribute:
            (self.repo / ".git" / "info" / "attributes").write_text("f.txt merge=sent\n")
        else:
            _sh(self.repo, "config", "merge.default", "sent")

    # TC1 (AC1, AC3)
    def test_tc1_a_merge_driver_or_merge_default_is_refused_before_merge_tree(self) -> None:
        for attribute in (False, True):
            with self.subTest(attribute=attribute):
                self.setUp()
                self.configure_driver(attribute=attribute)
                self.assertFalse(self.accepts(self.conflict_twin, self.conflict_base))
                self.assertFalse(preclose_passes.accepts_entry(
                    {"change_identity": self.recorded}, self.conflict_twin, str(self.repo)))
                self.assertFalse(self.sentinel.exists(), "the configured driver ran")

    # TC2 (AC2)
    def test_tc2_with_no_driver_the_decisions_are_unchanged(self) -> None:
        self.assertTrue(self.accepts(self.rec, self.base))
        self.assertTrue(self.accepts(self.clean_twin, self.clean_base))
        self.assertFalse(self.accepts(self.conflict_twin, self.conflict_base))

    # TC3 (pv9-1, pv10-1)
    def test_tc3_shallow_and_grafted_ancestry_is_refused_before_merge_tree(self) -> None:
        shallow = self.tmp / "shallow"
        _sh(self.tmp, "clone", "-q", "--no-local", "--depth", "1", "--no-single-branch",
            f"file://{self.repo}", str(shallow))
        real = preclose_passes.run_git
        calls: list[tuple] = []

        def spy(*args, **kwargs):
            calls.append(args)
            return real(*args, **kwargs)
        grafts = self.repo / ".git" / "info" / "grafts"
        for where in (shallow, self.repo):
            if where == self.repo:
                grafts.write_text(f"{self.clean_twin}\n")
            with self.subTest(where=where.name), patch.object(preclose_passes, "run_git",
                                                              side_effect=spy):
                calls.clear()
                self.assertFalse(self.accepts(self.clean_twin, self.clean_base, where))
                self.assertFalse([c for c in calls if "merge-tree" in c])

    # TC4 (pv10-2)
    def test_tc4_ambient_git_environment_and_replace_refs_are_ignored(self) -> None:
        other = self.tmp / "other"
        _sh(self.tmp, "init", "-q", str(other))
        ambient = {"GIT_DIR": str(other / ".git"),
                   "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/nonexistent",
                   "GIT_CONFIG_PARAMETERS": "'merge.default'='sent'",
                   "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "merge.sent.driver",
                   "GIT_CONFIG_VALUE_0": f"touch {self.sentinel}"}
        with patch.dict(os.environ, ambient):
            self.assertTrue(self.accepts(self.clean_twin, self.clean_base))
            self.assertEqual(preclose_passes.change_identity(str(self.repo), self.clean_twin,
                                                             self.clean_base)["head_sha"],
                             self.clean_twin)
        self.assertFalse(self.sentinel.exists())
        # A replace ref swapping the twin for the conflicting one is not followed.
        _sh(self.repo, "replace", self.clean_twin, self.conflict_twin)
        self.assertTrue(self.accepts(self.clean_twin, self.clean_base))

    # TC5 (pv10-3)
    def test_tc5_calls_run_from_the_checkout_top_with_relative_diffs_off(self) -> None:
        _sh(self.repo, "config", "diff.relative", "true")
        sub = self.repo / "sub"
        listed = preclose_passes.run_git(str(sub), "ls-tree", "--name-only", "HEAD", "--", "f.txt")
        self.assertEqual(listed.stdout.strip(), "f.txt")
        old = os.getcwd()
        try:
            os.chdir(self.repo)
            top = preclose.local_patch_id(self.base, self.clean_twin)
            top_files = preclose.changed_files(self.base, self.clean_twin)
            os.chdir(sub)
            self.assertEqual(preclose.local_patch_id(self.base, self.clean_twin), top)
            self.assertEqual(preclose.changed_files(self.base, self.clean_twin), top_files)
            self.assertIn("f.txt", top_files)
        finally:
            os.chdir(old)

    # TC6 (the merge hook's bare cache clone)
    def test_tc6_a_bare_clone_accepts_a_clean_twin(self) -> None:
        bare = self.tmp / "bare.git"
        _sh(self.tmp, "clone", "-q", "--bare", str(self.repo), str(bare))
        self.assertTrue(self.accepts(self.clean_twin, self.clean_base, bare))

    # TC9 (operator D134)
    def test_tc9_credential_helpers_pass_and_partial_clone_keys_still_refuse(self) -> None:
        _sh(self.repo, "config", "credential.https://github.com.helper", "!gh auth git-credential")
        _sh(self.repo, "config", "credential.helper", "store")
        self.assertTrue(self.accepts(self.clean_twin, self.clean_base))
        self.assertIsNone(preclose_passes._isolated(
            lambda: preclose_passes._config_refusal(str(self.repo)), "config", str(self.repo)))
        for key, value in (("extensions.partialClone", "origin"),
                           ("remote.origin.promisor", "true")):
            with self.subTest(key=key):
                _sh(self.repo, "config", key, value)
                self.assertFalse(self.accepts(self.clean_twin, self.clean_base))
                _sh(self.repo, "config", "--unset", key)

    # TC10
    def test_tc10_an_isolation_failure_refuses_and_never_raises(self) -> None:
        with patch.object(preclose_passes, "_trusted_git", side_effect=RuntimeError("no git")):
            self.assertFalse(self.accepts(self.clean_twin, self.clean_base))
            self.assertIn("could not run", preclose_passes.ancestry_refusal(str(self.repo)))
            old = os.getcwd()
            try:
                os.chdir(self.repo)
                with self.assertRaises(SystemExit) as raised:
                    preclose._require_branch_head(self.clean_twin, self.base, "--complete")
                self.assertNotIsInstance(raised.exception.code, int)
            finally:
                os.chdir(old)
        self.assertFalse(self.accepts(self.clean_twin, self.clean_base, self.tmp / "nowhere"))

    # TC13 (pass-2 F1, operator D135: AC2 amended)
    def test_tc13_d135_keys_leave_the_decision_unchanged(self) -> None:
        for key, value in (("remote.origin.gh-resolved", "base"), ("pull.rebase", "true"),
                           ("rerere.enabled", "true")):
            with self.subTest(key=key):
                _sh(self.repo, "config", key, value)
                self.assertTrue(self.accepts(self.clean_twin, self.clean_base))
                _sh(self.repo, "config", "--unset", key)

    # TC11 (pass-2 F3)
    def test_tc11_core_worktree_never_makes_a_call_read_another_repository(self) -> None:
        other = self.tmp / "other"
        _sh(self.tmp, "clone", "-q", str(self.repo), str(other))
        self.configure_driver()
        _sh(self.repo, "config", "core.worktree", str(other))
        self.assertFalse(self.accepts(self.conflict_twin, self.conflict_base))
        self.assertFalse(self.sentinel.exists(), "the configured driver ran")
        git_dir = preclose_passes.run_git(str(self.repo), "rev-parse", "--absolute-git-dir")
        self.assertEqual(git_dir.stdout.strip(), str(self.repo / ".git"))
        refusal = preclose_passes._isolated(
            lambda: preclose_passes._config_refusal(str(self.repo)), "config", str(self.repo))
        self.assertIn("core.worktree", refusal or "")

    # TC7 (D121)
    def test_tc7_every_git_call_on_the_gate_path_goes_through_the_wrapper(self) -> None:
        import _carry_forward as cf  # noqa: PLC0415
        import traceback  # noqa: PLC0415
        real_run = subprocess.run
        recorded: list[tuple[list, list[str]]] = []

        def recording(argv, *args, **kwargs):
            if argv and os.path.basename(str(argv[0])) == "git":
                recorded.append((list(argv), [f.name for f in traceback.extract_stack()]))
            return real_run(argv, *args, **kwargs)
        old = os.getcwd()
        try:
            os.chdir(self.repo)
            _sh(self.repo, "checkout", "-q", self.clean_twin)
            with patch("subprocess.run", side_effect=recording), \
                    preclose_passes.isolated_git(repo=False):
                preclose.repo_root()
                preclose.origin_repo()
                head_args = _Args(head=self.clean_twin)
                head_args.allow_repo_mismatch = True
                preclose._require_repo_and_head("vitalharmony/hrse", head_args)
                preclose.current_branch()
                preclose.changed_files(self.base, self.clean_twin)
                preclose.changed_lines(self.base, self.clean_twin)
                preclose.uncommitted_files()
                preclose.local_patch_id(self.base, self.clean_twin)
                preclose.local_change_identity(self.clean_base, self.clean_twin)
                preclose._merge_base(self.base, self.clean_twin)
                with contextlib.suppress(SystemExit):
                    preclose._require_branch_head(self.clean_twin, self.base, "--complete")
                self.assertTrue(self.accepts(self.clean_twin, self.clean_base))
                preclose_passes.resolved_rebase({"sha": self.rec, "change_identity": self.recorded},
                                                self.conflict_twin, self.conflict_twin, ["f.txt"],
                                                str(self.repo), self.conflict_base)
                cf.check_patch_identity(self.rec, self.clean_twin, cf._git, str(self.repo))
        finally:
            os.chdir(old)
        pins = [part for pin in preclose_passes._PINNED_CONFIG for part in ("-c", pin)]
        binary = preclose_passes._trusted_git()
        self.assertTrue(any("merge-tree" in argv for argv, _ in recorded), "no replay was driven")
        for argv, frames in recorded:
            with self.subTest(argv=" ".join(argv[len(pins) + 1:][:4])):
                self.assertEqual(argv[0], binary)
                if "_resolve_top" not in frames:
                    self.assertIn("run_git", frames)
                    self.assertEqual(argv[1:len(pins) + 1], pins)


class WrapperSweepTests(unittest.TestCase):
    """harmonic-forge#1714 TC12 (pass-2 F4, D121): a static sweep, so a git
    call routed around the wrapper fails wherever it is written, not only at
    the call sites TC7 happens to drive."""

    #: The only functions that may start a subprocess in each module.
    ALLOWED = {"preclose_passes.py": {"run_git", "_resolve_top"},
               "preclose_check.py": {"run"}}

    def _offenders(self, path: Path, allowed: set[str]) -> list[str]:
        import ast  # noqa: PLC0415
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found: list[str] = []

        def visit(node, function: str | None) -> None:
            for child in ast.iter_child_nodes(node):
                # A nested function inherits its outer function's allowance.
                inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and function not in allowed else function
                if isinstance(child, ast.Call):
                    func = child.func
                    is_subprocess = (isinstance(func, ast.Attribute)
                                     and isinstance(func.value, ast.Name)
                                     and func.value.id in {"subprocess", "os"}
                                     and func.attr in {"run", "Popen", "call", "check_call",
                                                       "check_output", "system", "popen",
                                                       "execv", "execvp", "spawnv"})
                    if is_subprocess and function not in allowed:
                        found.append(f"{path.name}:{child.lineno} in {function}")
                visit(child, inner)
        visit(tree, None)
        return found

    def test_tc12_no_subprocess_outside_the_wrapper(self) -> None:
        for name, allowed in self.ALLOWED.items():
            with self.subTest(module=name):
                self.assertEqual(self._offenders(HERE / name, allowed), [])

    def test_tc12_carry_forward_reads_merge_bases_only_through_the_wrapper(self) -> None:
        import ast  # noqa: PLC0415
        tree = ast.parse((HERE / "_carry_forward.py").read_text(encoding="utf-8"))
        target = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
                      and node.name == "check_patch_identity")
        calls = [node for node in ast.walk(target) if isinstance(node, ast.Call)]
        direct = [node.lineno for node in calls
                  if (isinstance(node.func, ast.Name) and node.func.id in {"git", "_git"})
                  or (isinstance(node.func, ast.Attribute)
                      and isinstance(node.func.value, ast.Name)
                      and node.func.value.id == "subprocess")]
        self.assertEqual(direct, [])


class UncommittedFilesExcludesTests(unittest.TestCase):
    """harmonic-forge#1714 TC8: the isolated `git status` keeps the user's global
    ignore file, so a file only it ignores is not "uncommitted"."""

    def test_tc8_a_globally_ignored_file_is_not_uncommitted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, repo = root / "home", root / "repo"
            (home / ".config" / "git").mkdir(parents=True)
            (home / ".config" / "git" / "ignore").write_text("**/local.json\n")
            repo.mkdir()
            _sh(repo, "init", "-q", "-b", "main")
            (repo / "t.txt").write_text("t\n")
            _sh(repo, "add", "-A")
            _sh(repo, "commit", "-qm", "t")
            (repo / "local.json").write_text("{}\n")
            old = os.getcwd()
            try:
                os.chdir(repo)
                with patch.dict(os.environ, {"HOME": str(home), "XDG_CONFIG_HOME": ""}):
                    self.assertEqual(preclose.uncommitted_files(), [])
                    (home / ".config" / "git" / "ignore").write_text("")
                    self.assertEqual(preclose.uncommitted_files(), ["local.json"])
            finally:
                os.chdir(old)

    def _status_case(self, form: str) -> list[str]:
        """uncommitted_files() in a fresh repo with an untracked local.json,
        under a scratch HOME whose git config sets the ignore file per
        ``form``."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, repo = root / "home", root / "repo"
            home.mkdir()
            repo.mkdir()
            (home / ".gitignore_global").write_text("local.json\n")
            setting = "[core]\n\texcludesFile = ~/.gitignore_global\n"
            if form == "direct":
                (home / ".gitconfig").write_text(setting)
            elif form == "include":
                (home / "extra.gitconfig").write_text(setting)
                (home / ".gitconfig").write_text("[include]\n\tpath = ~/extra.gitconfig\n")
            elif form == "includeIf":
                (home / "extra.gitconfig").write_text(setting)
                (home / ".gitconfig").write_text(
                    f"[includeIf \"gitdir:{repo}/\"]\n\tpath = ~/extra.gitconfig\n")
            elif form == "show-untracked-no":
                (home / ".gitconfig").write_text("[status]\n\tshowUntrackedFiles = no\n")
            _sh(repo, "init", "-q", "-b", "main")
            if form == "repo-local":
                _sh(repo, "config", "core.excludesFile", str(home / ".gitignore_global"))
            (repo / "t.txt").write_text("t\n")
            _sh(repo, "add", "-A")
            _sh(repo, "commit", "-qm", "t")
            (repo / "local.json").write_text("{}\n")
            old = os.getcwd()
            try:
                os.chdir(repo)
                with patch.dict(os.environ, {"HOME": str(home), "XDG_CONFIG_HOME": "",
                                             "GIT_CONFIG_GLOBAL": ""}):
                    return preclose.uncommitted_files()
            finally:
                os.chdir(old)

    def test_tc8_every_way_git_sets_the_ignore_file_is_honored(self) -> None:
        """Pass-1 finding 1 and pass-2 F2: `~/`, `[include]`, `[includeIf
        "gitdir:"]` and a repo-local excludesFile are all git's to resolve."""
        for form in ("direct", "include", "includeIf", "repo-local"):
            with self.subTest(form=form):
                self.assertEqual(self._status_case(form), [])

    def test_tc8_a_global_show_untracked_no_cannot_hide_a_file(self) -> None:
        self.assertEqual(self._status_case("show-untracked-no"), ["local.json"])



class RebaseVerdictTests(ScratchRepo):
    """harmonic-forge#1756: `--rebase-verdict` records one cross-family read of
    a hand-resolved rebase (HEAD) of the last gate-accepted head, and the merge
    hook accepts HEAD through `accepting_entry`. Each case reviews shared.txt,
    moves main so the rebase conflicts there, and resolves it by hand (the
    #1746 shape), reusing ResolvedRebaseTests' fixtures."""

    receipt = PassCapTests.receipt
    head = PassCapTests.head
    move_main = ResolvedRebaseTests.move_main
    rebase_resolving = ResolvedRebaseTests.rebase_resolving
    receipt_bytes = BoundEnvelopeCallSiteTests.receipt_bytes
    LATER = BoundEnvelopeCallSiteTests.LATER

    def setUp(self) -> None:
        super().setUp()
        for name, value in (("MAIN_REF", "base"), ("MAIN_REF_QUALIFIED", "refs/heads/base")):
            pinned = patch.object(preclose_passes, name, value)
            pinned.start()
            self.addCleanup(pinned.stop)
        git("checkout", "-q", "base", cwd=self.repo)
        self.commit("shared.txt", "".join(SHARED))
        git("checkout", "-q", "main", cwd=self.repo)
        git("merge", "-q", "--ff-only", "base", cwd=self.repo)
        # The route store is read (pitch N2): a temp store, never the operator's.
        store = patch.dict(os.environ, {"HARMONIC_FORGE_TELEMETRY_STORE": tempfile.mkdtemp(),
                                        "XF_LEDGER_ROOT": tempfile.mkdtemp()})
        store.start()
        self.addCleanup(store.stop)
        # Operator D11: no route recorded demands the grant, so every case
        # starts from a posted good-faith handoff's route.
        route_store, Route, key = self._route()
        route_store.record(key, Route(2, "te-label", "tooling-exception label"),
                           decider="l1-post", checkpoint="handoff")

    # -- fixtures ---------------------------------------------------------

    def reviewed_pass(self, *, force: bool = False, threat: str = "good-faith",
                      findings: list | None = None) -> str:
        """Pass on shared.txt's line 6 (forced, or a plain pass); returns H."""
        self.commit("shared.txt", _lines("branch 6"))
        if not force:
            self.plan(tier="fast")
        findings = SURVIVOR if findings is None else findings
        # A silent panel takes the cross-family branch, so it records an envelope.
        self.complete(findings=findings, not_triggered=bool(findings), force=force,
                      threat_model=threat)
        return self.head()

    def resolved_twin(self) -> str:
        self.move_main()
        return self.rebase_resolving()

    def resolution(self, twin: str) -> bytes:
        """The SKILL.md artifact procedure, run independently of the script,
        against the record the gate accepts now."""
        ident = preclose_passes.accepting_entry(self.receipt())["change_identity"]
        new_base = subprocess.check_output(["git", "merge-base", "base", twin], cwd=self.repo,
                                           text=True).strip()
        replay = subprocess.run(["git", "merge-tree", "--write-tree", "--name-only",
                                 "--no-messages", "-z", "--merge-base", ident["merge_base_sha"],
                                 new_base, ident["head_sha"]], cwd=self.repo, capture_output=True,
                                text=True)
        tree = replay.stdout.split("\0")[0]
        return subprocess.run(["git", "--literal-pathspecs", "diff", "--no-ext-diff",
                               "--no-textconv", "--full-index", tree, twin, "--", "shared.txt"],
                              cwd=self.repo, capture_output=True, check=True).stdout

    def brief(self, diff: bytes, carry: bool = True) -> str:
        self._briefs = getattr(self, "_briefs", 0) + 1
        path = Path(tempfile.mkdtemp()) / f"brief-{self._briefs}.md"
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        path.write_bytes(b"# Resolution under review\n\n" + (diff if carry else b"(omitted)\n")
                         + b"\n")
        return str(path)

    def envelope(self, brief: str, *, label: str = CROSS, report: dict | None = None,
                 call_id: str | None = None, called_at: str | None = None,
                 note: str | None = None, brief_sha256: str | None = None) -> str:
        import hashlib
        import uuid
        self._envelopes = getattr(self, "_envelopes", 0) + 1
        path = Path(tempfile.mkdtemp()) / f"rebase-envelope-{self._envelopes}.json"
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        if label == CROSS:
            body = {"status": "ok", "label": label, "family": "codex", "posture": "verify",
                    "exit_code": 0, "caller_family": "claude", "target_family": "codex",
                    "report": report or {"summary": "no defect found", "findings": [],
                                         "assumptions": [{"verdict": "confirmed"}]},
                    "native": [{"type": "thread.started"},
                               {"type": "item.completed", "item": {"type": "agent_message"}}]}
        else:
            body = {"status": "process-error", "label": label, "exit_code": 1}
        if note:
            body["note"] = note
        bound(body, head=self.head())
        body["binding"]["brief_sha256"] = brief_sha256 or hashlib.sha256(
            Path(brief).read_bytes()).hexdigest()
        if call_id:
            body["binding"]["call_id"] = call_id
        if called_at:
            body["binding"]["called_at"] = called_at
        path.write_text(json.dumps(body))
        return str(path)

    def grant(self, mode: str = "rebase", sha: str | None = None) -> None:
        """A usable FORCE grant in the scratch HOME, never the operator's store."""
        sha = sha or self.head()
        store = Path(os.environ["HOME"]) / ".claude" / "state" / "force"
        store.mkdir(parents=True, exist_ok=True)
        (store / f"H{ISSUE}.json").write_text(json.dumps({
            "key": f"H{ISSUE}", "repo": REPO, "issue": ISSUE,
            "sha": sha if mode == "plain" else None, "mode": mode,
            "sha_prefix": None if mode == "plain" else sha, "reason": "test",
            "reason_sha256": "0" * 64, "status": "usable",
            "granted_at": "2000-01-01T00:00:00Z", "expires_at": "2999-01-01T00:00:00Z",
            "comment_id": "1", "comment_url": "https://example/1#issuecomment-1"}))

    def grant_status(self) -> str | None:
        path = Path(os.environ["HOME"]) / ".claude" / "state" / "force" / f"H{ISSUE}.json"
        return json.loads(path.read_text()).get("status") if path.exists() else None

    def cli(self, *, findings: list | None = None, envelope: str | None = None,
            brief: str | None = None, sha256: str | None = None,
            resolved: tuple = ("shared.txt",), threat: str = "good-faith") -> str:
        """Through `main()`'s --rebase-verdict dispatch. Defaults: a clean
        findings file, and a brief and envelope carrying the real diff."""
        import hashlib
        diff = self.resolution(self.head())
        brief = brief or self.brief(diff)
        envelope = envelope or self.envelope(brief)
        sha256 = sha256 or hashlib.sha256(diff).hexdigest()
        argv = ["preclose_check.py", "--repo", REPO, "--issue", str(ISSUE), "--rebase-verdict",
                "--main", "base", "--findings", self.findings_file(findings or []),
                "--envelope", envelope, "--brief", brief, "--own-model", "claude-opus-5-5",
                "--threat-model", threat, "--resolution-sha256", sha256]
        for path in resolved:
            argv += ["--resolved-path", path]
        out = io.StringIO()
        with patch.object(sys, "argv", argv), self.assertRaises(SystemExit) as done, \
                contextlib.redirect_stdout(out):
            preclose.main()
        if done.exception.code not in (0, None):
            raise SystemExit(done.exception.code)
        return out.getvalue()

    def refused(self, expected: str, run) -> str:
        """A refusal naming `expected` that leaves the receipt byte-equal."""
        before = self.receipt_bytes()
        with self.assertRaises(SystemExit) as refusal:
            run()
        self.assertIn(expected, str(refusal.exception))
        self.assertEqual(self.receipt_bytes(), before)
        return str(refusal.exception)

    def refused_and_recorded(self, expected: str, run) -> str:
        """Operator D10: a refusal for a finding naming `expected` that records
        exactly one refused-at-head entry and changes nothing else."""
        before = self.receipt()
        with self.assertRaises(SystemExit) as refusal:
            run()
        self.assertIn(expected, str(refusal.exception))
        self.assertIn("recorded against this head (D10)", str(refusal.exception))
        after = self.receipt()
        refusals = after.pop("rebase_refusals")
        self.assertEqual(len(refusals), len(before.pop("rebase_refusals", [])) + 1)
        self.assertEqual(refusals[-1]["sha"], self.head())
        self.assertEqual(after, before)
        self.assertNotIn("rebase_verdict", after)
        return str(refusal.exception)

    def clear_refusals(self) -> None:
        path = preclose.receipt_path(REPO, ISSUE)
        body = json.loads(path.read_text())
        body.pop("rebase_refusals", None)
        path.write_text(json.dumps(body))

    def hook_ok(self, head: str) -> bool:
        """The merge hook's decision at an exact head (`exact_head_gate`)."""
        with exact_head_gate():
            return hook._preclose_receipt_ok(REPO, str(ISSUE), head, "7")

    # -- AC1 ----------------------------------------------------------------

    def test_tc3_the_1746_shape_records_and_the_hook_accepts_the_resolved_head(self) -> None:
        forced = self.reviewed_pass(force=True)
        twin = self.resolved_twin()
        self.assertFalse(self.hook_ok(twin), "the gate must refuse H' before the verdict")
        before = self.receipt()
        out = self.cli()
        after = self.receipt()
        verdict = after["rebase_verdict"]
        self.assertEqual((verdict["sha"], verdict["pass_sha"], verdict["from_sha"]),
                         (twin, forced, forced))
        self.assertEqual(verdict["change_identity"]["head_sha"], twin)
        self.assertEqual(verdict["resolved_rebase"]["paths"], ["shared.txt"])
        # Pitch N3: never a pass; the reviewed head and status are unchanged.
        for key in ("reviewed_sha", "status", "pass_history", "pass_count"):
            self.assertEqual(after.get(key), before.get(key), key)
        self.assertIn(f"--match-head-commit {twin}", out)
        self.assertTrue(self.hook_ok(twin))

    # -- AC2 ----------------------------------------------------------------

    def test_tc4_an_unconflicted_hand_edit_is_refused_naming_the_path(self) -> None:
        self.reviewed_pass()
        self.move_main()

        def resolve() -> None:
            (self.repo / "shared.txt").write_text(_lines("main 6 branch 6"))
            (self.repo / "extra.txt").write_text("hand edit\n")
            git("add", "shared.txt", "extra.txt", cwd=self.repo)
        self.rebase_resolving(resolve=resolve)
        self.refused("outside the declared paths: extra.txt", self.cli)

    def test_tc5_a_mismatched_resolution_sha256_is_refused(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        self.refused("is not the sha256 of the resolution diff",
                     lambda: self.cli(sha256="0" * 64))

    # -- AC3 / D26 / N1 -----------------------------------------------------

    def test_tc6_a_dismissed_cross_family_finding_still_blocks(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        dismissed = dict(ANCHORED, source="cross-family", dismissed="not a defect")
        self.refused_and_recorded("a finding on the resolution blocks (D26)",
                                  lambda: self.cli(findings=[dismissed]))

    def test_tc7_a_failed_call_envelope_is_refused(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        diff = self.resolution(self.head())
        brief = self.brief(diff)
        self.refused("needs a cross-family call that ran",
                     lambda: self.cli(brief=brief, envelope=self.envelope(brief, label=FALLBACK)))

    def test_tc18_a_refuted_verdict_in_the_envelope_blocks(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        brief = self.brief(self.resolution(self.head()))
        for report in ({"summary": "x", "findings": [],
                        "assumptions": [{"verdict": "refuted", "evidence": "line 6"}]},
                       {"summary": "x", "findings": [{"claim": "c", "evidence": "e"}],
                        "assumptions": [{"verdict": "confirmed"}]}):
            with self.subTest(report=report):
                self.refused_and_recorded("a finding on the resolution blocks (D26)", lambda: self.cli(
                    brief=brief, envelope=self.envelope(brief, report=report)))
                self.clear_refusals()

    # -- AC4 / D25 / D29 / N2 -----------------------------------------------

    def test_tc8_hostile_author_without_a_grant_is_refused(self) -> None:
        self.reviewed_pass(threat="hostile-author", findings=[])
        self.resolved_twin()
        self.refused("no FORCE grant exists for H1208",
                     lambda: self.cli(threat="hostile-author"))

    def test_tc8_hostile_author_with_a_rebase_grant_records_and_spends_it(self) -> None:
        self.reviewed_pass(threat="hostile-author", findings=[])
        twin = self.resolved_twin()
        self.grant("rebase", twin)
        self.cli(threat="hostile-author")
        self.assertEqual(self.grant_status(), "consumed")
        self.assertEqual(self.receipt()["rebase_verdict"]["grant"],
                         "https://example/1#issuecomment-1")
        self.assertTrue(self.hook_ok(twin))

    def test_tc9_a_plain_grant_at_the_resolved_head_is_refused(self) -> None:
        self.reviewed_pass(threat="hostile-author", findings=[])
        twin = self.resolved_twin()
        self.grant("plain", twin)
        self.refused("authorizes a plain force, not a rebase one",
                     lambda: self.cli(threat="hostile-author"))
        self.assertEqual(self.grant_status(), "usable")

    def test_tc10_a_good_faith_flag_never_downgrades_a_hostile_pass(self) -> None:
        self.reviewed_pass(threat="hostile-author", findings=[])
        self.resolved_twin()
        self.refused("no FORCE grant exists for H1208", lambda: self.cli(threat="good-faith"))

    def test_tc20_the_route_store_hostile_floor_demands_the_grant(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        sys.path.insert(0, str(HERE.parent / "routing"))
        import route_store  # noqa: PLC0415
        from gates import Route  # noqa: PLC0415
        route_store.record(f"{REPO}#{ISSUE}",
                           Route(2, "authorization", "hostile-author threat model",
                                 tier_floor="deep", floor_gate="authorization"),
                           decider="l1-post", checkpoint="handoff")
        self.refused("no FORCE grant exists for H1208", lambda: self.cli(threat="good-faith"))

    # -- preclose review 1 survivors (harmonic-forge#1756 issuecomment-7447050149)

    def _route(self):
        sys.path.insert(0, str(HERE.parent / "routing"))
        import route_store  # noqa: PLC0415
        from gates import Route  # noqa: PLC0415
        return route_store, Route, f"{REPO}#{ISSUE}"

    def test_r1_a_correction_rework_floor_never_masks_a_later_hostile_handoff(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        route_store, Route, key = self._route()
        route_store.record(key, Route(2, "te-label", "tooling-exception label"),
                           decider="l1-post", checkpoint="handoff")
        route_store.record_floor(key, "deep", "correction-rework", decider="l1-post")
        route_store.record(key, Route(2, "authorization", "hostile-author threat model",
                                      tier_floor="deep", floor_gate="authorization"),
                           decider="l1-post", checkpoint="handoff")
        self.assertEqual(route_store.current(key)["attrs"]["floor_gate"], "correction-rework")
        self.refused("no FORCE grant exists for H1208", lambda: self.cli(threat="good-faith"))

    def test_r1_an_authorization_gate_with_no_floor_demands_the_grant(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        route_store, Route, key = self._route()
        route_store.record(key, Route(2, "authorization", "adversarial threat model"),
                           decider="l1-post", checkpoint="handoff")
        self.refused("no FORCE grant exists for H1208", lambda: self.cli(threat="good-faith"))

    def test_r3_anything_short_of_every_assumption_confirmed_blocks(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        brief = self.brief(self.resolution(self.head()))
        for assumptions in ([{"verdict": "uncheckable"}],
                            [{"verdict": "confirmed"}, {"verdict": "uncheckable"}],
                            ["confirmed"]):
            with self.subTest(assumptions=assumptions):
                report = {"summary": "x", "findings": [], "assumptions": assumptions}
                self.refused_and_recorded("does not confirm every assumption", lambda: self.cli(
                    brief=brief, envelope=self.envelope(brief, report=report)))
                self.clear_refusals()
        # An empty list is refused earlier by provenance; envelope_finding is
        # the second wall and is pinned directly.
        empty = self.envelope(brief, report={"summary": "x", "findings": [], "assumptions": []})
        body = json.loads(Path(empty).read_text())
        body["report"]["assumptions"] = []
        Path(empty).write_text(json.dumps(body))
        self.assertIn("does not confirm every assumption", preclose.envelope_finding(empty))

    def test_r4_a_malformed_envelope_report_is_a_finding(self) -> None:
        """Provenance refuses these envelopes first through the CLI; the
        envelope_finding branches are the second wall, pinned directly."""
        self.reviewed_pass()
        self.resolved_twin()
        brief = self.brief(self.resolution(self.head()))
        for field, value, expected in (("report", None, "carries no readable report"),
                                       ("findings", "x", "unreadable finding(s)"),
                                       ("assumptions", "x", "assumptions are unreadable")):
            with self.subTest(field=field):
                path = Path(self.envelope(brief))
                body = json.loads(path.read_text())
                if field == "report":
                    body["report"] = value
                else:
                    body["report"][field] = value
                path.write_text(json.dumps(body))
                self.assertIn(expected, preclose.envelope_finding(str(path)) or "")

    def test_r4_an_imc_waiver_stops_a_hostile_rebase_verdict_before_the_grant(self) -> None:
        self.reviewed_pass(threat="hostile-author", findings=[])
        twin = self.resolved_twin()
        self.grant("rebase", twin)
        with patch.object(preclose.imc_waiver, "waiver_receipt", return_value={"key": "H1208"}):
            self.refused("holds an IMC waiver receipt", lambda: self.cli(threat="hostile-author"))
        self.assertEqual(self.grant_status(), "usable")

    def test_d10_a_refused_head_stays_refused_for_a_later_clean_call(self) -> None:
        self.reviewed_pass()
        twin = self.resolved_twin()
        brief = self.brief(self.resolution(twin))
        refuted = {"summary": "x", "findings": [],
                   "assumptions": [{"verdict": "refuted", "evidence": "line 6"}]}
        self.refused_and_recorded("a finding on the resolution blocks (D26)", lambda: self.cli(
            brief=brief, envelope=self.envelope(brief, report=refuted)))
        self.refused("this resolution (refused at", self.cli)
        self.assertFalse(self.hook_ok(twin))

    def test_d10_a_refusal_at_another_head_never_blocks_this_one(self) -> None:
        self.reviewed_pass()
        twin = self.resolved_twin()
        path = preclose.receipt_path(REPO, ISSUE)
        body = json.loads(path.read_text())
        other = {"sha": "0" * 40, "reason": "elsewhere", "resolution_diff_sha256": "2" * 64,
                 "from_sha": "1" * 40}
        body["rebase_refusals"] = [other]
        path.write_text(json.dumps(body))
        self.cli()
        self.assertTrue(self.hook_ok(twin))
        self.assertEqual(self.receipt()["rebase_refusals"], [other])

    def test_f7_a_refusal_with_no_resolution_fields_blocks_every_rebase_verdict(self) -> None:
        """Post-verdict finding 7: a pre-3a2302b3 refusal cannot be shown to
        be another resolution, so it blocks (fail closed)."""
        self.reviewed_pass()
        twin = self.resolved_twin()
        for legacy in ({"sha": "0" * 40, "reason": "old"}, "not a record", None,
                       {"sha": "0" * 40, "resolution_diff_sha256": True, "from_sha": True}):
            with self.subTest(legacy=legacy):
                path = preclose.receipt_path(REPO, ISSUE)
                body = json.loads(path.read_text())
                body["rebase_refusals"] = [legacy]
                path.write_text(json.dumps(body))
                self.refused("this resolution (refused at", self.cli)
                self.assertFalse(self.hook_ok(twin))

    # -- preclose review 2 (issuecomment-7448734362), sticky-wicket PATCH ---

    def test_p1_an_amended_head_carrying_a_refused_resolution_stays_refused(self) -> None:
        self.reviewed_pass()
        twin = self.resolved_twin()
        brief = self.brief(self.resolution(twin))
        refuted = {"summary": "x", "findings": [],
                   "assumptions": [{"verdict": "refuted", "evidence": "line 6"}]}
        self.refused_and_recorded("a finding on the resolution blocks (D26)", lambda: self.cli(
            brief=brief, envelope=self.envelope(brief, report=refuted)))
        git("commit", "-q", "--amend", "-m", "same tree, new sha", cwd=self.repo)
        amended = self.head()
        self.assertNotEqual(amended, twin)
        self.refused("this resolution (refused at", self.cli)
        self.assertFalse(self.hook_ok(amended))

    def _seed_refusal(self, **fields) -> None:
        path = preclose.receipt_path(REPO, ISSUE)
        body = json.loads(path.read_text())
        body["rebase_refusals"] = [dict({"sha": "0" * 40, "reason": "elsewhere"}, **fields)]
        path.write_text(json.dumps(body))

    def test_p1_a_refusal_binds_only_the_same_resolution_of_the_same_reviewed_head(self) -> None:
        import hashlib
        reviewed = self.reviewed_pass()
        twin = self.resolved_twin()
        digest = hashlib.sha256(self.resolution(twin)).hexdigest()
        for fields in ({"resolution_diff_sha256": digest, "from_sha": "1" * 40},
                       {"resolution_diff_sha256": "2" * 64, "from_sha": reviewed}):
            with self.subTest(fields=fields):
                self._seed_refusal(**fields)
                self.cli()
                self.assertTrue(self.hook_ok(twin))
                body = json.loads(preclose.receipt_path(REPO, ISSUE).read_text())
                body.pop("rebase_verdict")
                preclose.receipt_path(REPO, ISSUE).write_text(json.dumps(body))
        self._seed_refusal(resolution_diff_sha256=digest, from_sha=reviewed)
        self.refused("this resolution (refused at", self.cli)

    def test_p4_a_later_good_faith_route_never_hides_an_earlier_hostile_one(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        route_store, Route, key = self._route()
        route_store.record(key, Route(2, "authorization", "hostile-author threat model"),
                           decider="l1-post", checkpoint="handoff")
        route_store.record(key, Route(2, "te-label", "tooling-exception label"),
                           decider="l1-post", checkpoint="handoff")
        # current() now reports the newest route, te-label, with no floor: only
        # the history read sees the earlier authorization gate.
        self.assertEqual(route_store.current(key)["attrs"].get("gate_id"), "te-label")
        self.refused("no FORCE grant exists for H1208", lambda: self.cli(threat="good-faith"))

    # -- operator D12 (issuecomment-7448900564): the threat-model record -----

    def _p2_route_history(self, threat: str):
        """Preclose review 2 P2's path: an issue evaluated at path 1, a
        correction-rework deep floor, then a handoff declaring `threat`. A
        hostile route there is path 2, looser than path 1, so the route store
        drops it and the held floor stays correction-rework."""
        route_store, Route, key = self._route()
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        import _route_snapshot  # noqa: PLC0415
        route_store.record(key, Route(1, "unparsed-path", "r"), decider="l1-post", checkpoint="handoff")
        route_store.record_floor(key, "deep", "correction-rework", decider="l1-post")
        _route_snapshot.record_snapshot(REPO, ISSUE, Route(2, "authorization", "hostile-author threat model",
                                                           tier_floor="deep", floor_gate="authorization"))
        _route_snapshot.record_threat(REPO, ISSUE, f"## Handoff\n\n**Threat model:** {threat}\n")
        events = [route_store.current(key)] + list(route_store.load(key))
        self.assertFalse(any((e.get("attrs") or {}).get(f) == "authorization"
                             for e in events for f in ("gate_id", "floor_gate")))
        return route_store, key

    def test_d12_a_hostile_handoff_the_route_store_dropped_demands_the_grant(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        self._p2_route_history("hostile-author: forged receipts")
        self.refused("no FORCE grant exists for H1208", lambda: self.cli(threat="good-faith"))

    def test_d12_a_good_faith_handoff_on_the_same_history_needs_no_grant(self) -> None:
        self.reviewed_pass()
        twin = self.resolved_twin()
        self._p2_route_history("good-faith")
        self.cli(threat="good-faith")
        self.assertTrue(self.hook_ok(twin))

    def test_d12_a_later_good_faith_handoff_never_clears_a_hostile_one(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        route_store, key = self._p2_route_history("hostile-author")
        route_store.record_threat(key, "good-faith", decider="l1-post", checkpoint="handoff")
        self.refused("no FORCE grant exists for H1208", lambda: self.cli(threat="good-faith"))

    def test_d12_an_unreadable_threat_record_demands_the_grant(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        route_store, key = self._p2_route_history("good-faith")
        with route_store._threat_path(key).open("a", encoding="utf-8") as handle:
            handle.write("{not json\n")
        self.refused("no FORCE grant exists for H1208", lambda: self.cli(threat="good-faith"))

    # -- operator D13 (issuecomment-7448900564): the cross-family ledger -----

    def _ledger_call(self, *, head: str, brief: bytes, report: dict, status: str = "ok",
                     issue: str = f"{REPO}#{ISSUE}") -> Path:
        sys.path.insert(0, str(HERE.parent / "lane"))
        import xf_ledger  # noqa: PLC0415
        self._ledger_calls = getattr(self, "_ledger_calls", 0) + 1
        work = Path(tempfile.mkdtemp())
        record = {"family": "codex", "status": status, "report": report,
                  "binding": {"head_sha": head, "issue": issue,
                              "call_id": f"00000000-0000-4000-8000-{self._ledger_calls:012d}"}}
        (work / "env.jsonl").write_text(json.dumps(record) + "\n")
        (work / "brief.md").write_bytes(brief)
        return xf_ledger.record(work / "env.jsonl", work / "brief.md", issue)

    REFUTED = {"summary": "x", "findings": [],
               "assumptions": [{"verdict": "refuted", "evidence": "line 6"}]}

    def test_d13_a_discarded_non_clean_read_of_this_head_blocks_and_is_recorded(self) -> None:
        self.reviewed_pass()
        twin = self.resolved_twin()
        self._ledger_call(head=twin, brief=b"another brief", report=self.REFUTED)
        self.refused_and_recorded("read this head", self.cli)
        self.assertFalse(self.hook_ok(twin))

    def test_d13_a_non_clean_read_of_this_resolution_at_another_head_blocks(self) -> None:
        self.reviewed_pass()
        twin = self.resolved_twin()
        diff = self.resolution(twin)
        self._ledger_call(head="0" * 40, brief=b"preamble\n" + diff, report=self.REFUTED)
        self.refused_and_recorded("read this resolution diff", self.cli)

    def test_d13_a_findings_list_on_a_discarded_read_blocks(self) -> None:
        self.reviewed_pass()
        twin = self.resolved_twin()
        self._ledger_call(head=twin, brief=b"b", report={"summary": "x", "findings": [{"t": "x"}],
                                                         "assumptions": [{"verdict": "confirmed"}]})
        self.refused_and_recorded("read this head", self.cli)

    def test_d13_clean_reads_and_reads_that_did_not_run_never_block(self) -> None:
        self.reviewed_pass()
        twin = self.resolved_twin()
        self._ledger_call(head=twin, brief=b"b", report={
            "summary": "x", "findings": [], "assumptions": [{"verdict": "confirmed"}]})
        self._ledger_call(head=twin, brief=b"b", report=None, status="process-error")
        self._ledger_call(head="0" * 40, brief=b"unrelated", report=self.REFUTED)
        self.cli()
        self.assertTrue(self.hook_ok(twin))

    def test_d13_an_unreadable_ledger_refuses_without_recording(self) -> None:
        self.reviewed_pass()
        twin = self.resolved_twin()
        self._ledger_call(head=twin, brief=b"b", report=self.REFUTED).write_text("{not json")
        self.refused("the cross-family ledger", self.cli)
        self.assertFalse((self.receipt() or {}).get("rebase_refusals"))
        self.assertFalse(self.hook_ok(twin))

    def test_d11_no_route_recorded_demands_the_grant(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        with patch.dict(os.environ, {"HARMONIC_FORGE_TELEMETRY_STORE": tempfile.mkdtemp()}):
            self.refused("no FORCE grant exists for H1208", lambda: self.cli(threat="good-faith"))

    def test_r4_a_missing_threat_model_is_refused(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        self.refused("--rebase-verdict needs --threat-model", lambda: self.cli(threat=""))

    def test_tc20_an_unreadable_route_store_demands_the_grant(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        with patch.dict(sys.modules, {"route_store": None}):  # the import itself fails
            self.refused("no FORCE grant exists for H1208", lambda: self.cli(threat="good-faith"))

    # -- AC5 / AC6 ----------------------------------------------------------

    def test_tc12_a_clean_two_pass_receipt_records_without_a_force(self) -> None:
        self.reviewed_pass()
        self.commit("scripts/b0.py", "b0\n")
        self.plan(tier="fast")
        self.complete(findings=[])
        pass_two = self.head()
        twin = self.resolved_twin()
        self.cli()
        self.assertEqual(self.receipt()["rebase_verdict"]["pass_sha"], pass_two)
        self.assertEqual(self.receipt()["pass_count"], 2)
        self.assertTrue(self.hook_ok(twin))

    def test_tc13_a_clean_rebase_has_nothing_to_resolve(self) -> None:
        self.reviewed_pass()
        git("checkout", "-q", "base", cwd=self.repo)
        self.commit("unrelated.txt", "u\n")
        git("checkout", "-q", "main", cwd=self.repo)
        git("rebase", "-q", "base", cwd=self.repo)
        clean = self.head()
        self.refused("nothing to resolve",
                     lambda: self.cli(sha256="0" * 64, brief=self.brief(b"none")))
        self.assertTrue(preclose_passes.accepts_entry(
            preclose_passes.accepting_entry(self.receipt()), clean, None, "base"))

    # -- reuse, chain, staleness --------------------------------------------

    def test_tc15_a_second_hand_resolved_rebase_replays_from_the_first_verdict(self) -> None:
        forced = self.reviewed_pass(force=True)
        first = self.resolved_twin()
        self.cli()
        first_call = self.receipt()["rebase_verdict"]["call_id"]
        git("checkout", "-q", "base", cwd=self.repo)
        self.commit("shared.txt", _lines("main 6 again"))
        git("checkout", "-q", "main", cwd=self.repo)

        def resolve() -> None:
            (self.repo / "shared.txt").write_text(_lines("main 6 again branch 6"))
            git("add", "shared.txt", cwd=self.repo)
        second = self.rebase_resolving(resolve=resolve)
        self.cli()
        verdict = self.receipt()["rebase_verdict"]
        self.assertEqual((verdict["sha"], verdict["from_sha"], verdict["pass_sha"]),
                         (second, first, forced))
        self.assertEqual(verdict["superseded_call_ids"], [first_call])
        self.assertTrue(self.hook_ok(second))

    def test_tc14_a_call_id_the_rebase_verdict_recorded_is_refused_again(self) -> None:
        self.reviewed_pass(force=True)
        self.resolved_twin()
        self.cli()
        first_call = self.receipt()["rebase_verdict"]["call_id"]
        git("checkout", "-q", "base", cwd=self.repo)
        self.commit("shared.txt", _lines("main 6 again"))
        git("checkout", "-q", "main", cwd=self.repo)

        def resolve() -> None:
            (self.repo / "shared.txt").write_text(_lines("main 6 again branch 6"))
            git("add", "shared.txt", cwd=self.repo)
        self.rebase_resolving(resolve=resolve)
        brief = self.brief(self.resolution(self.head()))
        reused = self.envelope(brief, call_id=first_call, called_at=self.LATER, note="edited")
        self.refused("already recorded on this issue",
                     lambda: self.cli(brief=brief, envelope=reused))

    def test_tc19_a_later_complete_cannot_reuse_the_rebase_envelope(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        brief = self.brief(self.resolution(self.head()))
        envelope = self.envelope(brief)
        self.cli(brief=brief, envelope=envelope)
        call = json.loads(Path(envelope).read_text())["binding"]["call_id"]
        edited = self.envelope(brief, call_id=call, note="edited")
        for force in (False, True):
            with self.subTest(force=force):
                if force:
                    self.grant("plain", self.head())
                self.refused("already recorded on this issue", lambda: preclose.complete(_Args(
                    repo=REPO, issue=ISSUE, base="base", head="HEAD",
                    findings=self.findings_file([]), envelope=edited, not_triggered=False,
                    cross_family=False, force=force, threat_model="good-faith")))

    def test_tc19_the_rebase_envelope_digest_is_refused_in_every_mode(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        brief = self.brief(self.resolution(self.head()))
        envelope = self.envelope(brief)
        self.cli(brief=brief, envelope=envelope)
        digest = preclose.envelope_digest(envelope)
        for skip in (False, True):
            with self.subTest(skip=skip), self.assertRaises(SystemExit) as refused:
                preclose.refuse_reused_envelope(self.receipt(), digest, skip=skip)
            self.assertIn("recorded by the rebase verdict", str(refused.exception))

    def test_tc2_a_new_pass_makes_the_verdict_stale(self) -> None:
        self.reviewed_pass(force=True)
        twin = self.resolved_twin()
        self.cli()
        self.assertTrue(self.hook_ok(twin))
        self.commit("scripts/next.py")
        self.plan(tier="fast")
        self.complete(findings=SURVIVOR, not_triggered=True)
        self.assertNotIn("rebase_verdict", self.receipt())
        self.assertFalse(self.hook_ok(twin))

    def test_tc16_the_recorded_head_is_a_reviewed_head(self) -> None:
        self.reviewed_pass(force=True)
        twin = self.resolved_twin()
        self.cli()
        self.assertIn(twin, preclose_passes.reviewed_heads_of(self.receipt()))

    # -- D30 ----------------------------------------------------------------

    def test_tc17_a_brief_the_call_did_not_read_is_refused(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        diff = self.resolution(self.head())
        brief = self.brief(diff)
        other = self.brief(diff + b"\nmore\n")
        self.refused("read a brief with sha256", lambda: self.cli(
            brief=brief, envelope=self.envelope(other)))

    def test_tc17_a_brief_without_the_resolution_diff_is_refused(self) -> None:
        self.reviewed_pass()
        self.resolved_twin()
        brief = self.brief(self.resolution(self.head()), carry=False)
        self.refused("does not carry the resolution diff verbatim", lambda: self.cli(brief=brief))

    # -- D28 ----------------------------------------------------------------

    def test_an_unforced_post_verdict_head_must_be_forced_first(self) -> None:
        """Operator D28: a post-verdict head the operator has not forced is not
        gate-accepted, so its hand-resolved rebase is never carried."""
        reviewed = self.reviewed_pass()
        self.resolved_twin()
        path = preclose.receipt_path(REPO, ISSUE)
        stored = json.loads(path.read_text())
        stored["post_verdict_check"] = {"base_sha": reviewed, "head_sha": "f" * 40,
                                        "pass_sha": reviewed}
        path.write_text(json.dumps(stored))
        self.refused("force it first, then --rebase-verdict (D28)", self.cli)

    # -- mechanisms the f1756 kill build found unkilled ----------------------

    def second_rebase(self) -> str:
        """Main moves again and H' is rebased onto it by hand; returns H''."""
        git("checkout", "-q", "base", cwd=self.repo)
        self.commit("shared.txt", _lines("main 6 again"))
        git("checkout", "-q", "main", cwd=self.repo)

        def resolve() -> None:
            (self.repo / "shared.txt").write_text(_lines("main 6 again branch 6"))
            git("add", "shared.txt", cwd=self.repo)
        return self.rebase_resolving(resolve=resolve)

    def test_n5_a_head_whose_merge_base_is_not_the_replay_base_is_refused(self) -> None:
        """Pitch N5: the recorded identity's merge base must be the replay
        base. Both are `git merge-base <--main> HEAD` under one isolated git,
        so they part only when --main moves between the replay and the
        identity read; that move (main reset behind HEAD's base) refuses."""
        self.reviewed_pass()
        self.resolved_twin()
        replay = preclose_passes.resolved_rebase

        def then_main_moves(*args, **kwargs):
            resolved = replay(*args, **kwargs)
            git("branch", "-f", "base", "base~1", cwd=self.repo)
            return resolved
        with patch.object(preclose_passes, "resolved_rebase", then_main_moves):
            self.refused("is not the replay base", self.cli)

    def test_a_plan_after_the_verdict_keeps_it(self) -> None:
        """`carried`: a non-completing write (an abandoned --plan for the
        next pass) keeps the rebase verdict, so the gate still accepts H'."""
        self.reviewed_pass(force=True)
        twin = self.resolved_twin()
        self.cli()
        verdict = self.receipt()["rebase_verdict"]
        self.commit("scripts/next.py")
        self.plan(tier="fast")
        self.assertEqual(self.receipt()["status"], "planned")
        self.assertEqual(self.receipt().get("rebase_verdict"), verdict)
        self.assertTrue(self.hook_ok(twin))

    def test_n4_a_superseded_rebase_call_id_stays_recorded(self) -> None:
        """Pitch N4: the first verdict's call id, kept only as the second
        verdict's `superseded_call_ids`, is still refused as recorded."""
        self.reviewed_pass(force=True)
        self.resolved_twin()
        self.cli()
        first_call = self.receipt()["rebase_verdict"]["call_id"]
        self.second_rebase()
        self.cli()
        receipt = self.receipt()
        self.assertEqual(receipt["rebase_verdict"]["superseded_call_ids"], [first_call])
        self.assertNotIn(first_call, [entry.get("cross_family_call_id")
                                      for entry in preclose_passes.history(receipt)])
        brief = self.brief(b"any")
        reused = self.envelope(brief, call_id=first_call, called_at=self.LATER, note="edited")
        with self.assertRaises(SystemExit) as refused:
            preclose.require_bound_envelope(reused, REPO, ISSUE, self.head(), receipt)
        self.assertIn("already recorded on this issue", str(refused.exception))

    def test_the_stamp_floor_is_the_accepting_records_time(self) -> None:
        """`require_bound_envelope(rebase=True)`: an envelope called after the
        last pass but before the verdict that now accepts the head is
        refused. The pass is backdated so the two times differ."""
        self.reviewed_pass(force=True)
        self.resolved_twin()
        self.cli()
        path = preclose.receipt_path(REPO, ISSUE)
        stored = json.loads(path.read_text())
        for entry in stored["pass_history"]:
            entry["completed_at"] = "2000-01-01T00:00:00Z"
        path.write_text(json.dumps(stored))
        self.second_rebase()
        brief = self.brief(self.resolution(self.head()))
        between = self.envelope(brief, called_at="2001-01-01T00:00:00Z")
        self.refused("before the newest recorded pass",
                     lambda: self.cli(brief=brief, envelope=between))

    def test_n4_the_carve_out_never_readmits_a_rebase_call_id(self) -> None:
        """Pitch N4, on a receipt no writer produces (a pass at this head and
        the rebase verdict sharing one call id; each writer refuses the second
        record): --force's same-head carve-out still refuses that id."""
        head, call = self.head(), "c0ffee-call"
        receipt = {"reviewed_sha": head, "status": "complete",
                   "pass_history": [{"sha": head, "epoch": 0, "surviving": 0,
                                     "cross_family_call_id": call,
                                     "completed_at": "2000-01-01T00:00:00Z",
                                     "hostile_blocking": []}],
                   "rebase_verdict": {"sha": "f" * 40, "pass_sha": head, "call_id": call}}
        envelope = self.envelope(self.brief(b"any"), call_id=call, called_at=self.LATER)
        with self.assertRaises(SystemExit) as refused:
            preclose.require_bound_envelope(envelope, REPO, ISSUE, head, receipt, force=True)
        self.assertIn("already recorded on this issue", str(refused.exception))

    def test_a_hostile_block_on_the_last_pass_refuses_before_the_grant(self) -> None:
        """`close_refusal` inside --rebase-verdict: a last pass whose hostile
        survivors block the merge is never carried, even with a rebase grant,
        which stays unspent."""
        # harmonic-forge#1767: ANCHORED is tagged good-faith, which never blocks.
        self.reviewed_pass(threat="hostile-author",
                           findings=[{**ANCHORED, "threat": "hostile-author"}])
        twin = self.resolved_twin()
        self.assertIsNotNone(preclose_passes.close_refusal(self.receipt()))
        self.grant("rebase", twin)
        self.refused("declared hostile-author and left",
                     lambda: self.cli(threat="hostile-author"))
        self.assertEqual(self.grant_status(), "usable")

    def test_n3_a_planned_receipt_stays_planned(self) -> None:
        """Pitch N3: the verdict write keeps the prior status. A planned
        receipt's reviewed_sha is the plan's target, never reviewed; flipping
        it to complete would make that target a reviewed head."""
        reviewed = self.reviewed_pass(force=True)
        self.commit("scripts/next.py")
        self.plan(tier="fast")
        target = self.receipt()["reviewed_sha"]
        git("reset", "-q", "--hard", reviewed, cwd=self.repo)
        twin = self.resolved_twin()
        self.cli()
        after = self.receipt()
        self.assertEqual((after["status"], after["reviewed_sha"]), ("planned", target))
        self.assertNotIn(target, preclose_passes.reviewed_heads_of(after))
        self.assertTrue(self.hook_ok(twin))

    def test_the_flags_of_rebase_verdict(self) -> None:
        """argparse: --rebase-verdict is its own mode, needs its inputs, and
        --brief belongs to it alone."""
        full = ["--rebase-verdict", "--findings", "f.json", "--envelope", "e.json",
                "--brief", "b.md", "--own-model", "m", "--resolved-path", "shared.txt",
                "--resolution-sha256", "0" * 64]

        def drop(*flags: str) -> list[str]:
            argv, skip = [], False
            for token in full:
                if skip:
                    skip = False
                elif token in flags:
                    skip = True
                else:
                    argv.append(token)
            return argv
        cases = (
            (full + ["--complete"], "--rebase-verdict is its own mode; drop --complete"),
            (full + ["--force"], "--rebase-verdict is its own mode; drop --force"),
            (drop("--brief"), "--rebase-verdict needs --brief"),
            (drop("--envelope"), "--rebase-verdict needs --envelope"),
            (drop("--resolved-path", "--resolution-sha256"),
             "--rebase-verdict needs --resolved-path, --resolution-sha256"),
            (["--complete", "--brief", "b.md"], "--brief applies only with --rebase-verdict"),
        )
        for extra, expected in cases:
            with self.subTest(expected=expected):
                err = io.StringIO()
                argv = ["preclose_check.py", "--repo", REPO, "--issue", str(ISSUE), *extra]
                with patch.object(sys, "argv", argv), contextlib.redirect_stderr(err), \
                        self.assertRaises(SystemExit) as done:
                    preclose.main()
                self.assertEqual(done.exception.code, 2)
                self.assertIn(expected, err.getvalue())


if __name__ == "__main__":
    unittest.main()
