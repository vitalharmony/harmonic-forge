#!/usr/bin/env python3
"""The stop rule, recorded in shadow (harmonic-forge#1189)."""
import argparse
import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import preclose_passes as passes  # noqa: E402
import preclose_pass_report as report  # noqa: E402
from test_preclose_check import CROSS, ScratchRepo, _Args, bound, preclose  # noqa: E402

FINDING = {"anchor": "tools/x.py:1", "scenario": "s", "mechanism": "m"}


def finding(repro=None, threat=None, anchor="tools/x.py:1"):
    out = {**FINDING, "anchor": anchor}
    if repro is not None:
        out["repro"] = repro
    if threat is not None:
        out["threat"] = threat
    return out


def recordable(f: dict) -> dict:
    """harmonic-forge#1767: --complete needs a repro or a stated reason."""
    return f if "repro" in f else {**f, "repro_unavailable": "not runnable in the test"}


REPRODUCED = {"command": "t", "reproduced": True, "exit_status": 1, "ran_at_sha": "a"}
NOT_REPRODUCED = {"command": "t", "reproduced": False, "exit_status": 1, "ran_at_sha": "a"}


class DecisionTests(unittest.TestCase):  # AC1, AC6
    def decide(self, findings, model="good-faith", prior=(), reverify=None, head="h"):
        return passes.stop_rule_shadow(findings, model, list(prior), reverify, head)["decision"]

    def test_missing_repro_is_unknown(self):
        self.assertEqual(self.decide([finding(threat="good-faith")]), "UNKNOWN")

    def test_malformed_repro_is_unknown(self):
        for repro in ({"reproduced": "yes", "exit_status": 1}, {"reproduced": True},
                      {"reproduced": False, "exit_status": True}, "ran it"):
            with self.subTest(repro=repro):
                self.assertEqual(self.decide([finding(repro, "good-faith")]), "UNKNOWN")

    def test_not_reproduced_everywhere_accepts(self):
        self.assertEqual(self.decide([finding(NOT_REPRODUCED, "good-faith")]), "ACCEPT")
        self.assertEqual(self.decide([]), "ACCEPT")

    def test_reproduced_within_model_continues(self):
        self.assertEqual(self.decide([finding(REPRODUCED, "good-faith"),
                                      finding(NOT_REPRODUCED, "good-faith", "b:2")]), "CONTINUE")

    def test_exit0_expected_failure_repro_is_blocking(self):
        """`reproduced` decides; an exit status of 0 says nothing about it."""
        repro = {**REPRODUCED, "exit_status": 0}
        self.assertEqual(self.decide([finding(repro, "good-faith")]), "CONTINUE")
        nope = {**NOT_REPRODUCED, "exit_status": 1}
        self.assertEqual(self.decide([finding(nope, "good-faith")]), "ACCEPT")

    def test_hostile_tag_outside_good_faith_model(self):
        self.assertEqual(self.decide([finding(REPRODUCED, "hostile-author")], "good-faith"), "ACCEPT")
        self.assertEqual(self.decide([finding(REPRODUCED, "hostile-author")], "hostile-author"),
                         "CONTINUE")
        self.assertEqual(self.decide([finding(REPRODUCED, "good-faith")], "hostile-author"),
                         "CONTINUE")

    def test_missing_or_unknown_threat_tag_is_unknown(self):
        self.assertEqual(self.decide([finding(REPRODUCED)]), "UNKNOWN")
        self.assertEqual(self.decide([finding(REPRODUCED, "nation-state")]), "UNKNOWN")

    def test_absent_threat_model_is_unknown(self):
        shadow = passes.stop_rule_shadow([finding(NOT_REPRODUCED, "good-faith")], None, [], None, "h")
        self.assertEqual(shadow["decision"], "UNKNOWN")
        self.assertIn("no-threat-model", [r["why"] for r in shadow["reasons"]])
        self.assertIsNone(shadow["threat_model_source"])

    def test_prior_blocking_needs_passing_reverify_on_this_head(self):
        clean = [finding(NOT_REPRODUCED, "good-faith")]
        self.assertEqual(self.decide(clean, prior=["p:1"]), "UNKNOWN")
        self.assertEqual(self.decide(clean, prior=["p:1"], reverify=[
            {"anchor": "p:1", "command": "t", "exit_status": 0, "head": "old"}]), "UNKNOWN")
        self.assertEqual(self.decide(clean, prior=["p:1"], reverify=[
            {"anchor": "p:1", "command": "t", "exit_status": 1, "head": "h"}]), "UNKNOWN")
        self.assertEqual(self.decide(clean, prior=["p:1"], reverify=[
            {"anchor": "p:1", "command": "t", "exit_status": 0, "head": "h"}]), "ACCEPT")

    def test_dismissed_findings_are_not_classified(self):
        """Through the caller's own filter: a dismissed reproduced finding must
        not turn ACCEPT into CONTINUE."""
        dismissed = {**finding(REPRODUCED, "good-faith"), "dismissed": "no scenario"}
        args = mock.Mock(threat_model="good-faith", reverify=None)
        shadow = preclose.stop_rule_shadow(args, [dismissed, finding(NOT_REPRODUCED, "good-faith", "b:2")],
                                           None, "h")
        self.assertEqual(shadow["decision"], "ACCEPT")
        self.assertNotIn("tools/x.py:1", [r["anchor"] for r in shadow["reasons"]])

    def test_reverify_entry_needs_its_command(self):
        clean = [finding(NOT_REPRODUCED, "good-faith")]
        for entry in ({"anchor": "p:1", "exit_status": 0, "head": "h"},
                      {"anchor": "p:1", "command": "  ", "exit_status": 0, "head": "h"}):
            with self.subTest(entry=entry):
                self.assertEqual(self.decide(clean, prior=["p:1"], reverify=[entry]), "UNKNOWN")

    def test_an_unknown_reproduced_finding_is_carried_forward(self):
        """Pass 1 without a threat model: its reproduced finding is unknown, and
        pass 2 with a model still owes its re-verification."""
        pass1 = passes.stop_rule_shadow([finding(REPRODUCED, "good-faith", "p:1")], None, [], None, "h1")
        receipt = {"pass_history": [{"sha": "h1", "epoch": 0, "stop_rule_shadow": pass1}]}
        owed = passes.prior_blocking(receipt)
        self.assertEqual(owed, ["p:1"])
        self.assertEqual(self.decide([finding(NOT_REPRODUCED, "good-faith", "q:2")], prior=owed,
                                     head="h2"), "UNKNOWN")

    def test_an_unknown_pass_never_drops_an_earlier_obligation(self):
        pass1 = passes.stop_rule_shadow([finding(REPRODUCED, "good-faith", "p:1")], "good-faith",
                                        [], None, "h1")
        pass2 = passes.shadow_error("shadow-error:RuntimeError", "good-faith")
        receipt = {"pass_history": [{"sha": "h1", "epoch": 0, "stop_rule_shadow": pass1},
                                    {"sha": "h2", "epoch": 0, "stop_rule_shadow": pass2}]}
        self.assertEqual(passes.prior_blocking(receipt), ["p:1"])

    def test_a_reverify_holds_for_its_own_head_only(self):
        """Sticky-wicket PATCH: a reverify on h2 clears nothing for h3."""
        pass1 = passes.stop_rule_shadow([finding(REPRODUCED, "good-faith", "p:1")], "good-faith",
                                        [], None, "h1")
        pass2 = passes.stop_rule_shadow([], "good-faith", ["p:1"], [
            {"anchor": "p:1", "command": "t", "exit_status": 0, "head": "h2"}], "h2")
        self.assertEqual(pass2["decision"], "ACCEPT")
        receipt = {"pass_history": [{"sha": "h1", "epoch": 0, "stop_rule_shadow": pass1},
                                    {"sha": "h2", "epoch": 0, "stop_rule_shadow": pass2}]}
        self.assertEqual(passes.prior_blocking(receipt), ["p:1"])
        self.assertEqual(self.decide([], prior=passes.prior_blocking(receipt), head="h3"), "UNKNOWN")

    def test_a_non_blocking_finding_at_the_same_anchor_clears_nothing(self):
        pass1 = passes.stop_rule_shadow([finding(REPRODUCED, "good-faith", "x.py:10")], "good-faith",
                                        [], None, "h1")
        # Pass 2's only record of the anchor is the non-blocking finding (no
        # carried obligation re-listed), so nothing else can keep it open.
        pass2 = passes.stop_rule_shadow([finding(NOT_REPRODUCED, "good-faith", "x.py:10")],
                                        "good-faith", [], None, "h2")
        receipt = {"pass_history": [{"sha": "h1", "epoch": 0, "stop_rule_shadow": pass1},
                                    {"sha": "h2", "epoch": 0, "stop_rule_shadow": pass2}]}
        self.assertEqual(passes.prior_blocking(receipt), ["x.py:10"])
        self.assertEqual(self.decide([], prior=passes.prior_blocking(receipt), head="h3"), "UNKNOWN")

    def test_obligations_on_the_post_verdict_check_are_read(self):
        check = passes.stop_rule_shadow([finding(REPRODUCED, "good-faith", "pv:1")], "good-faith",
                                        [], None, "h3")
        receipt = {"pass_history": [{"sha": "h1", "epoch": 0}],
                   "post_verdict_check": {"head_sha": "h3", "stop_rule_shadow": check}}
        self.assertEqual(passes.prior_blocking(receipt), ["pv:1"])
        self.assertEqual(self.decide([], prior=passes.prior_blocking(receipt), head="h4"), "UNKNOWN")


class RecordedTests(ScratchRepo):  # AC2, AC3, AC4, AC6
    def setUp(self):
        super().setUp()
        # harmonic-forge#1646: --complete refuses a head with no diff against
        # the base, so the branch carries one commit past `base`.
        self.commit("tools/x.py")

    def complete_with(self, findings, *, force=False, threat_model="good-faith", reverify=None,
                      grant=True):
        # A pass with survivors does not take the cross-family branch, so it
        # records the not-triggered label (preclose_check.cross_family_gate).
        not_triggered = bool(preclose.surviving_findings(findings))
        path = Path(tempfile.mkdtemp()) / "findings.json"
        path.write_text(json.dumps(findings))
        envelope = path.with_name("envelope.txt")
        envelope.write_text(json.dumps(bound({  # as test_preclose_check's own complete() helper
            "status": "ok", "label": CROSS, "report": {"assumptions": [{"verdict": "confirmed"}]},
            "family": "codex", "posture": "verify", "exit_code": 0, "caller_family": "claude",
            "target_family": "codex",
            "native": [{"type": "thread.started"},
                       {"type": "item.completed", "item": {"type": "agent_message"}}]})))
        if force and grant:
            self.grant_force()
        args = _Args(repo="vitalharmony/hrse", issue=1208, base="base", head="HEAD",
                     findings=str(path), envelope=None if not_triggered else str(envelope),
                     not_triggered=not_triggered,
                     cross_family=False, force=force, threat_model=threat_model,
                     reverify=reverify)
        out = io.StringIO()
        code = None
        with contextlib.redirect_stdout(out):
            try:
                code = preclose.complete(args)
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue()

    def receipt(self):
        return preclose.find_receipt("vitalharmony/hrse", 1208) or {}

    def last_shadow(self):
        return passes.current(passes.history(self.receipt()))[-1].get("stop_rule_shadow")

    def test_completion_records_shadow(self):
        self.complete_with([])
        shadow = self.last_shadow()
        self.assertEqual(shadow["decision"], "ACCEPT")
        self.assertEqual(shadow["threat_model"], "good-faith")
        self.assertEqual(shadow["rule_version"], passes.SHADOW_RULE_VERSION)

    def test_flag_threat_model_records_source(self):
        self.complete_with([])
        self.assertEqual(self.last_shadow()["threat_model_source"], "flag")

    def test_forced_completion_records_shadow(self):
        with mock.patch.object(preclose, "emit_force"):
            code, _out = self.complete_with([], force=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.last_shadow()["decision"], "ACCEPT")

    def _observed(self, code, out):
        """Exit code, stdout (temp paths masked) and pass_count."""
        masked = re.sub(r"\b[0-9a-f]{12}\b", "<sha>", re.sub(r"(?:/tmp|" + re.escape(tempfile.gettempdir()) + r")/\S*", "<tmp>", out))
        return code, masked, self.receipt().get("pass_count")

    def _reference(self, **kwargs):
        """The same, with the shadow disabled."""
        with mock.patch.object(preclose, "stop_rule_shadow", return_value=None):
            code, out = self.complete_with([], **kwargs)
        return self._observed(code, out)

    def test_shadow_error_never_changes_exit_or_count(self):
        reference = self._reference()
        self.setUp()
        with mock.patch.object(passes, "stop_rule_shadow", side_effect=RuntimeError("boom")):
            code, out = self.complete_with([])
        self.assertEqual(self._observed(code, out), reference)
        self.assertEqual(self.last_shadow()["decision"], "UNKNOWN")
        self.assertIn("shadow-error:RuntimeError", self.last_shadow()["reasons"][0]["why"])

    def test_malformed_reverify_is_unknown_never_exits(self):
        with mock.patch.object(preclose, "emit_force"):
            reference = self._reference(force=True)
        for content in ("{not json", '{"a": 1}', None):
            with self.subTest(content=content):
                self.setUp()
                bad = Path(tempfile.mkdtemp()) / "reverify.json"
                if content is not None:  # None: a path that does not exist
                    bad.write_text(content)
                with mock.patch.object(preclose, "emit_force"):
                    code, out = self.complete_with([], force=True, reverify=str(bad))
                self.assertEqual(self._observed(code, out), reference)
                self.assertEqual(self.last_shadow()["reasons"][0]["why"], "reverify-unparseable")

    # harmonic-forge#1330 TC 1a: was test_absent_threat_model_is_recorded_unknown.
    # An absent model no longer records an UNKNOWN shadow; --complete refuses.
    def test_complete_refuses_an_undeclared_threat_model(self):
        for force in (False, True):
            with self.subTest(force=force):
                self.setUp()
                with mock.patch.object(preclose, "reserve_force_grant") as reserved:
                    code, _out = self.complete_with([], force=force, threat_model=None)
                self.assertIn("--threat-model", str(code))
                self.assertEqual(self.receipt(), {})
                self.assertEqual(reserved.call_count, 0)

    def test_complete_refuses_an_unknown_threat_model(self):  # TC 1b
        for value in ("hostile", "X", "", "HOSTILE-AUTHOR"):
            with self.subTest(value=value):
                self.setUp()
                code, _out = self.complete_with([], threat_model=value)
                self.assertIn("--threat-model", str(code))
                self.assertEqual(self.receipt(), {})

    def last_entry(self):
        return passes.current(passes.history(self.receipt()))[-1]

    def test_hostile_survivor_is_recorded_as_blocking(self):  # TC 1c
        code, out = self.complete_with([recordable(finding(threat="hostile-author"))],
                                       threat_model="hostile-author")
        self.assertEqual(code, 0)
        self.assertEqual(self.last_entry()["hostile_blocking"], ["tools/x.py:1"])
        self.assertEqual(self.receipt()["pass_count"], 1)
        self.assertIn("hostile-author block: tools/x.py:1", out)
        self.assertIn("tools/x.py:1", passes.close_refusal(self.receipt()))

    def test_untagged_survivor_blocks_on_a_hostile_pass(self):  # TC 1d
        # harmonic-forge#1767: --complete now refuses an untagged or unknown tag
        # before recording, naming each; hostile_block still blocks them.
        found = [recordable(finding(anchor="a.py:1")),
                 recordable(finding(threat="mystery", anchor="b.py:2")),
                 recordable(finding(threat="good-faith", anchor="c.py:3"))]
        code, _out = self.complete_with(found, threat_model="hostile-author")
        self.assertIn("a.py:1: threat is None", str(code))
        self.assertIn("b.py:2: threat is 'mystery'", str(code))
        self.assertNotIn("c.py:3", str(code))
        self.assertEqual(self.receipt(), {})
        self.assertEqual(passes.hostile_block(found, "hostile-author"), ["a.py:1", "b.py:2"])

    def test_good_faith_pass_never_blocks(self):  # TC 1e
        self.complete_with([recordable(finding(threat="hostile-author")),
                            recordable(finding(threat="good-faith", anchor="b.py:2"))],
                           threat_model="good-faith")
        self.assertEqual(self.last_entry()["hostile_blocking"], [])
        self.assertIsNone(passes.close_refusal(self.receipt()))
        self.setUp()
        dismissed = {**finding(threat="hostile-author"), "dismissed": "not reachable"}
        self.complete_with([dismissed], threat_model="hostile-author")
        self.assertEqual(self.last_entry()["hostile_blocking"], [])
        self.assertIsNone(passes.close_refusal(self.receipt()))

    def test_forced_rerecord_with_dismissal_clears_the_block(self):  # TC 1j
        survivor = recordable(finding(threat="hostile-author"))
        self.complete_with([survivor], threat_model="hostile-author")
        self.assertIsNotNone(passes.close_refusal(self.receipt()))
        dismissed = {**survivor, "dismissed": "operator ruled: not reachable"}
        # Without the operator's grant the same-head re-record is refused, unforced or forced.
        code, _out = self.complete_with([dismissed], threat_model="hostile-author")
        self.assertNotEqual(code, 0)
        code, _out = self.complete_with([dismissed], force=True, grant=False,
                                        threat_model="hostile-author")
        self.assertNotEqual(code, 0)
        self.assertIsNotNone(passes.close_refusal(self.receipt()))
        # harmonic-forge#1767: the first pass left the anchor UNKNOWN (no repro),
        # so the re-record owes a --reverify entry for it at this head.
        reverify = Path(tempfile.mkdtemp()) / "reverify.json"
        reverify.write_text(json.dumps([{"anchor": "tools/x.py:1", "head": self.head(),
                                         "unavailable": "dismissed by operator ruling"}]))
        with mock.patch.object(preclose, "emit_force"):
            code, _out = self.complete_with([dismissed], force=True, threat_model="hostile-author",
                                            reverify=str(reverify))
        self.assertEqual(code, 0)
        self.assertIsNone(passes.close_refusal(self.receipt()))

    # ---- harmonic-forge#1767: the shadow's inputs are required at --complete

    def head(self) -> str:
        import subprocess  # noqa: PLC0415
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()

    def test_tc1_survivor_without_repro_refuses_and_records_nothing(self):
        code, _out = self.complete_with([finding(threat="good-faith")])
        self.assertIn("tools/x.py:1: no repro", str(code))
        self.assertEqual(self.receipt(), {})

    def test_tc1_dismissed_survivor_needs_neither(self):
        code, _out = self.complete_with([{**FINDING, "dismissed": "duplicate"}])
        self.assertEqual(code, 0)

    def test_tc3_repro_unavailable_records_unknown_with_its_reason(self):
        code, _out = self.complete_with([recordable(finding(threat="good-faith"))])
        self.assertEqual(code, 0)
        shadow = self.last_shadow()
        self.assertEqual(shadow["rule_version"], 2)
        self.assertIn({"anchor": "tools/x.py:1", "class": "unknown", "why": "repro-unavailable"},
                      shadow["reasons"])

    def _blocking_first_pass(self):
        code, _out = self.complete_with([finding(threat="good-faith", repro=REPRODUCED)])
        self.assertEqual(code, 0)
        self.commit("tools/y.py")

    def test_tc2_pass_two_owes_reverify_for_each_prior_anchor(self):
        self._blocking_first_pass()
        code, _out = self.complete_with([])
        self.assertIn("'tools/x.py:1'", str(code))
        self.assertEqual(self.receipt()["pass_count"], 1)

    def test_tc2_an_entry_for_another_head_does_not_count(self):
        self._blocking_first_pass()
        path = Path(tempfile.mkdtemp()) / "reverify.json"
        path.write_text(json.dumps([{"anchor": "tools/x.py:1", "command": "t", "exit_status": 0,
                                     "head": "f" * 40}]))
        code, _out = self.complete_with([], reverify=str(path))
        self.assertIn("'tools/x.py:1'", str(code))

    def test_tc2_an_entry_at_this_head_records_and_reverifies(self):
        self._blocking_first_pass()
        path = Path(tempfile.mkdtemp()) / "reverify.json"
        path.write_text(json.dumps([{"anchor": "tools/x.py:1", "command": "t", "exit_status": 0,
                                     "head": self.head()}]))
        code, _out = self.complete_with([], reverify=str(path))
        self.assertEqual(code, 0)
        self.assertEqual(self.last_shadow()["decision"], "ACCEPT")

    def test_tc3_an_unavailable_reverify_records_unknown(self):
        self._blocking_first_pass()
        path = Path(tempfile.mkdtemp()) / "reverify.json"
        path.write_text(json.dumps([{"anchor": "tools/x.py:1", "unavailable": "no runner",
                                     "head": self.head()}]))
        code, _out = self.complete_with([], reverify=str(path))
        self.assertEqual(code, 0)
        self.assertIn({"anchor": "tools/x.py:1", "class": "unknown", "why": "reverify-unavailable"},
                      self.last_shadow()["reasons"])

    def test_tc2_unparseable_reverify_refuses_when_anchors_are_owed(self):
        self._blocking_first_pass()
        path = Path(tempfile.mkdtemp()) / "reverify.json"
        path.write_text("{not json")
        code, _out = self.complete_with([], reverify=str(path))
        self.assertIn("is unreadable", str(code))

    def test_one_shadow_event_per_decision(self):
        with mock.patch.object(preclose, "emit_shadow") as emitted:
            self.complete_with([])
        self.assertEqual(emitted.call_count, 1)
        _repo, _issue, _sha, shadow, labels, _ts = emitted.call_args.args
        self.assertEqual(shadow["decision"], "ACCEPT")
        self.assertEqual(labels["site"], "pass")

    def test_shadow_event_carries_ids_and_counts_only(self):
        sent = []
        fake_emit = mock.MagicMock()
        fake_emit.emit.side_effect = lambda events: sent.extend(events) or {"written": 1}
        with mock.patch.dict(sys.modules, {"emit": fake_emit}):
            preclose.emit_shadow("vitalharmony/hrse", 1208, "a" * 40,
                                 passes.stop_rule_shadow([finding(REPRODUCED, "good-faith")],
                                                         "good-faith", [], None, "h"),
                                 {"site": "pass", "pass": 1, "forced": False}, "2026-10-27T00:00:00Z")
        (event,) = sent
        self.assertEqual(event["event_type"], "preclose.stoprule.shadow")
        self.assertEqual(event["attrs"]["decision"], "CONTINUE")
        self.assertEqual(event["attrs"]["n_blocking"], 1)
        self.assertNotIn("reasons", event["attrs"])

    def test_store_failure_never_fails_the_pass(self):
        broken = mock.MagicMock()
        broken.emit.side_effect = OSError("store")
        err = io.StringIO()
        with mock.patch.dict(sys.modules, {"emit": broken}), contextlib.redirect_stderr(err):
            preclose.emit_shadow("vitalharmony/hrse", 1208, "a" * 40,
                                 passes.shadow_error("x"), {"site": "pass"}, "2026-10-27T00:00:00Z")
        self.assertIn("shadow telemetry not written", err.getvalue())

    def test_post_verdict_counts_cross_family_survivors(self):
        """harmonic-forge#1419 AC3 (reforge pass 1, test-honesty): the post-verdict
        count reads every source, so a cross-family survivor counts."""
        findings = Path(tempfile.mkdtemp()) / "pv.json"
        findings.write_text(json.dumps([{"anchor": "tools/x.py:3", "scenario": "input Z loses the write",
                                         "mechanism": "unlocked rename", "source": "cross-family"}]))
        args = mock.Mock(resolved_path=None, resolution_sha256=None,
                         repo="vitalharmony/harmonic-forge", issue=1189, base="b", head="HEAD",
                         main="origin/main", envelope="e.jsonl", own_model="claude-opus-5-5",
                         findings=str(findings), cross_family_ms="300", threat_model="good-faith",
                         reverify=None)
        out = io.StringIO()
        with mock.patch.object(preclose, "require_writable"), \
                mock.patch.object(preclose, "receipt_lock", return_value=contextlib.nullcontext()), \
                mock.patch.object(preclose, "registered_repo", return_value=args.repo), \
                mock.patch.object(preclose, "_require_repo_and_head", return_value="a" * 40), \
                mock.patch.object(preclose, "_require_branch_head"), \
                mock.patch.object(preclose, "run", return_value=mock.MagicMock(stdout="b" * 40)), \
                mock.patch.object(preclose, "find_receipt", return_value={"pass_history": [
                    {"sha": "b" * 40, "epoch": 0}]}), \
                mock.patch.object(passes, "cap_message", return_value=passes.STICKY_WICKET), \
                mock.patch.object(passes, "current", side_effect=lambda h: h * 2 if len(h) == 1 else h), \
                mock.patch.object(passes, "accepts_entry", return_value=True), \
                mock.patch.object(preclose, "local_patch_id", return_value="p"), \
                mock.patch.object(preclose, "require_recorded_envelope"), \
                mock.patch.object(preclose, "require_bound_envelope", return_value=(None, False)), \
                mock.patch.object(preclose, "envelope_digest", return_value="0" * 64), \
                mock.patch.object(preclose, "compute_provenance",
                                  return_value=preclose.PROVENANCE_TRIGGERED[0] + " (codex)"), \
                mock.patch.object(preclose, "check_provenance"), \
                mock.patch.object(preclose, "write_receipt", return_value=Path("r")), \
                mock.patch.object(preclose, "emit_shadow"), \
                contextlib.redirect_stdout(out):
            preclose.post_verdict(args)
        self.assertIn("(1 surviving finding(s))", out.getvalue())

    def test_post_verdict_records_and_emits_the_shadow(self):
        """The decision point itself: post_verdict() writes the shadow on the
        check and emits one event, with prior obligations carried in."""
        findings = Path(tempfile.mkdtemp()) / "pv.json"
        findings.write_text("[]")
        prior = {"pass_history": [{"sha": "b" * 40, "epoch": 0, "stop_rule_shadow":
                                   passes.stop_rule_shadow([finding(REPRODUCED, "good-faith", "p:1")],
                                                           "good-faith", [], None, "b" * 40)}]}
        args = mock.Mock(resolved_path=None, resolution_sha256=None,
                         repo="vitalharmony/harmonic-forge", issue=1189, base="b", head="HEAD",
                         main="origin/main", envelope="e.jsonl", own_model="claude-opus-5-5",
                         findings=str(findings), cross_family_ms="300", threat_model="good-faith",
                         reverify=None)
        written = {}
        with mock.patch.object(preclose, "require_writable"), \
                mock.patch.object(preclose, "receipt_lock", return_value=contextlib.nullcontext()), \
                mock.patch.object(preclose, "registered_repo", return_value=args.repo), \
                mock.patch.object(preclose, "_require_repo_and_head", return_value="a" * 40), \
                mock.patch.object(preclose, "_require_branch_head"), \
                mock.patch.object(preclose, "run", return_value=mock.MagicMock(stdout="b" * 40)), \
                mock.patch.object(preclose, "find_receipt", return_value=prior), \
                mock.patch.object(passes, "cap_message", return_value=passes.STICKY_WICKET), \
                mock.patch.object(passes, "current", side_effect=lambda h: h * 2 if len(h) == 1 else h), \
                mock.patch.object(passes, "accepts_entry", return_value=True), \
                mock.patch.object(preclose, "local_patch_id", return_value="p"), \
                mock.patch.object(preclose, "require_recorded_envelope"), \
                mock.patch.object(preclose, "require_bound_envelope", return_value=(None, False)), \
                mock.patch.object(preclose, "envelope_digest", return_value="0" * 64), \
                mock.patch.object(preclose, "compute_provenance",
                                  return_value=preclose.PROVENANCE_TRIGGERED[0] + " (codex)"), \
                mock.patch.object(preclose, "check_provenance"), \
                mock.patch.object(preclose, "write_receipt",
                                  side_effect=lambda *a, **k: written.update(k["extra"]) or Path("r")), \
                mock.patch.object(preclose, "emit_shadow") as emitted, \
                contextlib.redirect_stdout(io.StringIO()):
            preclose.post_verdict(args)
        shadow = written["post_verdict_check"]["stop_rule_shadow"]
        self.assertEqual(shadow["decision"], "UNKNOWN")  # p:1 owed, no --reverify
        self.assertIn("no-passing-reverify", [r["why"] for r in shadow["reasons"]])
        self.assertEqual(emitted.call_count, 1)
        self.assertEqual(emitted.call_args.args[4]["site"], "post-verdict")

    def test_post_verdict_stamps_the_pass_it_accepted_and_force_binds_its_head(self):
        """harmonic-forge#1346: the only production writer of pass_sha. A rebased
        twin base (c) accepted against pass b is stamped pass_sha=b, so force_head
        binds the post-verdict head with no git."""
        findings = Path(tempfile.mkdtemp()) / "pv.json"
        findings.write_text("[]")
        prior = {"pass_history": [{"sha": "b" * 40, "epoch": 0}]}
        args = mock.Mock(resolved_path=None, resolution_sha256=None,
                         repo="vitalharmony/harmonic-forge", issue=1346, base="c", head="HEAD",
                         main="origin/main", envelope="e.jsonl", own_model="claude-opus-5-5",
                         findings=str(findings), cross_family_ms="300", threat_model="good-faith",
                         reverify=None)
        written = {}
        with mock.patch.object(preclose, "require_writable"), \
                mock.patch.object(preclose, "receipt_lock", return_value=contextlib.nullcontext()), \
                mock.patch.object(preclose, "registered_repo", return_value=args.repo), \
                mock.patch.object(preclose, "_require_repo_and_head", return_value="a" * 40), \
                mock.patch.object(preclose, "_require_branch_head"), \
                mock.patch.object(preclose, "run", return_value=mock.MagicMock(stdout="c" * 40)), \
                mock.patch.object(preclose, "find_receipt", return_value=prior), \
                mock.patch.object(passes, "cap_message", return_value=passes.STICKY_WICKET), \
                mock.patch.object(passes, "current", side_effect=lambda h: h * 2 if len(h) == 1 else h), \
                mock.patch.object(passes, "accepts_entry", return_value=True), \
                mock.patch.object(preclose, "local_patch_id", return_value="p"), \
                mock.patch.object(preclose, "require_recorded_envelope"), \
                mock.patch.object(preclose, "require_bound_envelope", return_value=(None, False)), \
                mock.patch.object(preclose, "envelope_digest", return_value="0" * 64), \
                mock.patch.object(preclose, "compute_provenance",
                                  return_value=preclose.PROVENANCE_TRIGGERED[0] + " (codex)"), \
                mock.patch.object(preclose, "check_provenance"), \
                mock.patch.object(preclose, "write_receipt",
                                  side_effect=lambda *a, **k: written.update(k["extra"]) or Path("r")), \
                mock.patch.object(preclose, "emit_shadow"), \
                contextlib.redirect_stdout(io.StringIO()):
            preclose.post_verdict(args)
        check = written["post_verdict_check"]
        self.assertEqual(check["base_sha"], "c" * 40)
        self.assertEqual(check["pass_sha"], "b" * 40)
        receipt = {**prior, "post_verdict_check": check}
        self.assertEqual(passes.force_head(receipt), "a" * 40)

    def _post_verdict_with_envelope(self, typed):
        """harmonic-forge#1422 AC4, the --post-verdict half: the real
        cross_family_ms() reads a measured envelope."""
        findings = Path(tempfile.mkdtemp()) / "pv.json"
        findings.write_text("[]")
        envelope = findings.with_name("e.jsonl")
        envelope.write_text(json.dumps({"status": "ok", "duration_ms": 95856}) + "\n")
        prior = {"pass_history": [{"sha": "b" * 40, "epoch": 0}]}
        args = mock.Mock(resolved_path=None, resolution_sha256=None,
                         repo="vitalharmony/harmonic-forge", issue=1422, base="b", head="HEAD",
                         main="origin/main", envelope=str(envelope), own_model="claude-opus-5-5",
                         findings=str(findings), cross_family_ms=typed, threat_model="good-faith",
                         reverify=None)
        written = {}
        with mock.patch.object(preclose, "require_writable"), \
                mock.patch.object(preclose, "receipt_lock", return_value=contextlib.nullcontext()), \
                mock.patch.object(preclose, "registered_repo", return_value=args.repo), \
                mock.patch.object(preclose, "_require_repo_and_head", return_value="a" * 40), \
                mock.patch.object(preclose, "_require_branch_head"), \
                mock.patch.object(preclose, "run", return_value=mock.MagicMock(stdout="b" * 40)), \
                mock.patch.object(preclose, "find_receipt", return_value=prior), \
                mock.patch.object(passes, "cap_message", return_value=passes.STICKY_WICKET), \
                mock.patch.object(passes, "current", side_effect=lambda h: h * 2 if len(h) == 1 else h), \
                mock.patch.object(passes, "accepts_entry", return_value=True), \
                mock.patch.object(preclose, "local_patch_id", return_value="p"), \
                mock.patch.object(preclose, "require_recorded_envelope"), \
                mock.patch.object(preclose, "require_bound_envelope", return_value=(None, False)), \
                mock.patch.object(preclose, "compute_provenance",
                                  return_value=preclose.PROVENANCE_TRIGGERED[0] + " (codex)"), \
                mock.patch.object(preclose, "check_provenance"), \
                mock.patch.object(preclose, "write_receipt",
                                  side_effect=lambda *a, **k: written.update(k["extra"]) or Path("r")), \
                mock.patch.object(preclose, "emit_shadow"), \
                contextlib.redirect_stdout(io.StringIO()):
            preclose.post_verdict(args)
        return written

    def test_post_verdict_records_the_envelope_duration(self):
        written = self._post_verdict_with_envelope(None)
        self.assertEqual(written["post_verdict_check"]["cross_family_ms"], 95856)

    def test_post_verdict_refuses_a_typed_flag_beside_a_measured_envelope(self):
        with self.assertRaises(SystemExit) as refused:
            self._post_verdict_with_envelope("300000")
        self.assertIn("measured its own call (95856 ms)", str(refused.exception))

    def test_post_verdict_fields_carry_shadow(self):
        fields = passes.post_verdict_fields({}, "b" * 40, "c" * 40, "p", CROSS, 0, 300,
                                            passes.shadow_error("x"))
        self.assertEqual(fields["post_verdict_check"]["stop_rule_shadow"]["decision"], "UNKNOWN")


class ReportTests(unittest.TestCase):  # AC5
    def row(self, decisions, times):
        entries = [{"completed_at": t, **({"stop_rule_shadow": {"decision": d}} if d else {})}
                   for d, t in zip(decisions, times)]
        return {"issue": "o/r#1", "passes": len(entries), "forced": len(entries) > 2,
                "entries": entries, "post_verdict_check": False, "post_verdict_shadow": None}

    T = ["2026-10-27T00:00:00Z", "2026-10-27T01:00:00Z", "2026-10-27T02:00:00Z",
         "2026-10-27T05:00:00Z"]

    def test_report_counts_unknown_separately(self):
        stats = report.shadow_stats([self.row(["UNKNOWN", "UNKNOWN", "ACCEPT"], self.T[:3])])
        self.assertEqual(stats["counts"]["UNKNOWN"], 2)
        self.assertEqual(stats["counts"]["ACCEPT"], 1)
        text = report.render_shadow([self.row(["UNKNOWN", "UNKNOWN"], self.T[:2])])
        self.assertIn("0 ACCEPT", text)
        self.assertIn("2 UNKNOWN", text)
        self.assertIn("first shadow ACCEPT: n/a", text)

    def test_baseline_is_pass2_to_last_pass(self):
        stats = report.shadow_stats([self.row(["CONTINUE", "CONTINUE", "ACCEPT", "ACCEPT"], self.T)])
        self.assertEqual(stats["to_last"], [4.0])     # pass 2 (01:00) -> last pass (05:00)
        self.assertEqual(stats["to_accept"], [1.0])   # pass 2 -> first ACCEPT at pass 3 (02:00)
        two = report.shadow_stats([self.row(["CONTINUE", "ACCEPT"], self.T[:2])])
        self.assertEqual(two["to_last"], [])          # fewer than three passes: not in the baseline


class ShadowInputsUnit(unittest.TestCase):
    """harmonic-forge#1767: require_shadow_inputs and its one matcher."""

    def owed(self, anchors, *, post=False):
        reasons = [{"anchor": a, "class": "unknown", "why": "no-repro"} for a in anchors]
        if post:
            return {"pass_history": [], "post_verdict_check": {"stop_rule_shadow": {"reasons": reasons}}}
        return {"pass_history": [{"stop_rule_shadow": {"reasons": reasons}}]}

    def test_tc5_cross_family_survivor_needs_repro_or_reason(self):
        xf = {**FINDING, "source": "cross-family", "threat": "good-faith"}
        with self.assertRaises(SystemExit) as refused:
            preclose.require_shadow_inputs([xf], None, "h" * 40, False, None)
        self.assertIn("no repro", str(refused.exception.code))
        preclose.require_shadow_inputs([{**xf, "repro_unavailable": "brief asks for none"}],
                                       None, "h" * 40, False, None)

    def test_tc5_an_invalid_threat_tag_refuses(self):
        bogus = {**FINDING, "threat": "bogus", "repro_unavailable": "r"}
        with self.assertRaises(SystemExit) as refused:
            preclose.require_shadow_inputs([bogus], None, "h" * 40, False, None)
        self.assertIn("threat is 'bogus'", str(refused.exception.code))

    def test_tc2_reforge_first_pass_owes_nothing(self):
        with mock.patch.object(passes, "current", side_effect=lambda h: h):
            preclose.require_shadow_inputs([], self.owed(["a.py:1"]), "h" * 40, True, None)

    def test_tc2_carried_post_verdict_anchors_are_owed(self):
        with self.assertRaises(SystemExit) as refused:
            preclose.require_shadow_inputs([], self.owed(["p.py:1"], post=True), "h" * 40, False, None)
        self.assertIn("'p.py:1'", str(refused.exception.code))

    def test_tc2_trailing_space_anchor_matches_its_entry(self):
        head = "h" * 40
        path = Path(tempfile.mkdtemp()) / "reverify.json"
        path.write_text(json.dumps([{"anchor": "a.py:1-4 ", "command": "t", "exit_status": 1,
                                     "head": head}]))
        with mock.patch.object(passes, "current", side_effect=lambda h: h):
            preclose.require_shadow_inputs([], self.owed(["a.py:1-4 "]), head, False, str(path))

    def test_reverify_status_ranks_passed_over_failed_over_unavailable(self):
        head = "h" * 40
        entries = [{"anchor": "a", "unavailable": "r", "head": head},
                   {"anchor": "a", "command": "t", "exit_status": 0, "head": head},
                   {"anchor": "a", "command": "t", "exit_status": 1, "head": head},
                   {"anchor": "b", "command": "t", "exit_status": True, "head": head},
                   {"anchor": "c", "command": "t", "exit_status": 0, "head": "other"}]
        self.assertEqual(passes.reverify_status(entries, head), {"a": "passed"})


class UnknownSplitTests(unittest.TestCase):
    def test_tc4_unknown_reasons_split_by_rule_version(self):
        table = [{"entries": [
            {"stop_rule_shadow": {"decision": "UNKNOWN", "reasons": [
                {"anchor": "a", "class": "unknown", "why": "no-repro"},
                {"anchor": None, "class": "unknown", "why": "unknown-threat-model:x"}]}},
            {"stop_rule_shadow": {"decision": "UNKNOWN", "rule_version": 2, "reasons": [
                {"anchor": "a", "class": "unknown", "why": "repro-unavailable"},
                {"anchor": "b", "class": "reverified", "why": "passing-reverify"}]}},
            {"stop_rule_shadow": {"decision": "ACCEPT", "rule_version": 2, "reasons": []}}]}]
        self.assertEqual(report.unknown_reasons(table),
                         {"1": {"no-repro": 1, "unknown-threat-model": 1},
                          "2": {"repro-unavailable": 1}})

    def test_tc4_render_shadow_prints_the_split(self):
        table = [{"issue": "o/r#1", "passes": 1, "forced": False, "post_verdict_check": False,
                  "post_verdict_shadow": None, "entries": [
                      {"stop_rule_shadow": {"decision": "UNKNOWN", "reasons": [
                          {"anchor": "a", "class": "unknown", "why": "no-repro"}]}},
                      {"stop_rule_shadow": {"decision": "UNKNOWN", "rule_version": 2, "reasons": [
                          {"anchor": "a", "class": "unknown", "why": "repro-unavailable"},
                          {"anchor": "b", "class": "unknown", "why": "repro-unavailable"},
                          {"anchor": "c", "class": "unknown", "why": "reverify-unavailable"}]}},
                      {"stop_rule_shadow": {"decision": "ACCEPT", "rule_version": 3, "reasons": []}}]}]
        lines = report.render_shadow(table).splitlines()
        self.assertIn("UNKNOWN reasons, rule version 1: no-repro 1", lines)
        self.assertIn("UNKNOWN reasons, rule version 2: repro-unavailable 2, reverify-unavailable 1",
                      lines)


class PassOneFixes(unittest.TestCase):
    """harmonic-forge#1767 preclose pass 1 survivors."""

    def test_error_shadow_keeps_survivor_and_owed_anchors(self):
        bad = Path(tempfile.mkdtemp()) / "missing.json"
        prior = {"pass_history": [{"sha": "a" * 40, "epoch": 0, "stop_rule_shadow": {
            "reasons": [{"anchor": "old.py:2", "class": "unknown", "why": "no-repro"}]}}]}
        args = argparse.Namespace(threat_model="good-faith", reverify=str(bad))
        shadow = preclose.stop_rule_shadow(args, [{**FINDING, "anchor": "new.py:1"}], prior, "b" * 40)
        self.assertEqual(shadow["decision"], "UNKNOWN")
        self.assertEqual({r["anchor"] for r in shadow["reasons"]}, {"new.py:1", "old.py:2"})
        after = {"pass_history": prior["pass_history"] + [
            {"sha": "b" * 40, "epoch": 0, "stop_rule_shadow": shadow}]}
        self.assertEqual(set(passes.prior_blocking(after, False)), {"new.py:1", "old.py:2"})

    def test_error_shadow_with_no_anchor_keeps_one_anchorless_reason(self):
        self.assertEqual(passes.shadow_error("x")["reasons"],
                         [{"anchor": None, "class": "unknown", "why": "x"}])

    def test_post_verdict_check_of_an_earlier_epoch_is_not_owed(self):
        check = {"pass_sha": "a" * 40, "stop_rule_shadow": {"reasons": [
            {"anchor": "old.py:9", "class": "unknown", "why": "no-repro"}]}}
        receipt = {"pass_history": [{"sha": "a" * 40, "epoch": 0, "stop_rule_shadow": {"reasons": []}},
                                    {"sha": "b" * 40, "epoch": 1, "stop_rule_shadow": {"reasons": []}}],
                   "post_verdict_check": check}
        self.assertEqual(passes.prior_blocking(receipt, False), [])
        same_epoch = {**receipt, "post_verdict_check": {**check, "pass_sha": "b" * 40}}
        self.assertEqual(passes.prior_blocking(same_epoch, False), ["old.py:9"])

    def test_a_repro_missing_command_or_sha_is_not_well_formed(self):
        full = {"command": "t", "reproduced": True, "exit_status": 1, "ran_at_sha": "a" * 12}
        self.assertTrue(passes._wellformed_repro(full))
        for field in ("command", "ran_at_sha"):
            with self.subTest(field=field):
                partial = {k: v for k, v in full.items() if k != field}
                self.assertFalse(passes._wellformed_repro(partial))
                with self.assertRaises(SystemExit) as refused:
                    preclose.require_shadow_inputs(
                        [{**FINDING, "repro": partial, "threat": "good-faith"}],
                        None, "h" * 40, False, None)
                self.assertIn("no repro", str(refused.exception.code))

    def test_an_unavailable_reason_classifies_repro_unavailable_beside_a_malformed_repro(self):
        finding = {**FINDING, "repro": {"reproduced": "yes"}, "repro_unavailable": "no shell",
                   "threat": "good-faith"}
        self.assertEqual(passes._classify(finding, passes.THREAT_MODELS["good-faith"]),
                         ("unknown", "repro-unavailable"))

    def test_refusal_names_the_full_head_an_entry_must_carry(self):
        head = "1234567890abcdef" * 2 + "12345678"
        prior = {"pass_history": [{"sha": "a" * 40, "stop_rule_shadow": {
            "reasons": [{"anchor": "a.py:1", "class": "unknown", "why": "no-repro"}]}}]}
        with self.assertRaises(SystemExit) as refused:
            preclose.require_shadow_inputs([], prior, head, False, None)
        self.assertIn(head, str(refused.exception.code))


class PassTwoFixes(unittest.TestCase):
    """harmonic-forge#1767 preclose pass 2 survivors."""

    def test_a_non_string_threat_is_refused_by_anchor_not_crashed(self):
        for bad in (["good-faith"], {"t": 1}):
            with self.subTest(threat=bad), self.assertRaises(SystemExit) as refused:
                preclose.require_shadow_inputs(
                    [{**FINDING, "anchor": "a.py:1", "repro_unavailable": "r", "threat": bad},
                     {**FINDING, "anchor": "b.py:2", "threat": "good-faith"}],
                    None, "h" * 40, False, None)
            self.assertIn("a.py:1: threat is", str(refused.exception.code))
            self.assertIn("b.py:2: no repro", str(refused.exception.code))

    def test_a_failed_reverify_outranks_an_unavailable_one_in_either_order(self):
        head = "h" * 40
        failed = {"anchor": "a", "command": "t", "exit_status": 1, "head": head}
        unavailable = {"anchor": "a", "unavailable": "r", "head": head}
        for entries in ([failed, unavailable], [unavailable, failed]):
            with self.subTest(order=[e.get("exit_status", "u") for e in entries]):
                self.assertEqual(passes.reverify_status(entries, head), {"a": "failed"})

    def test_a_malformed_prior_reason_neither_crashes_nor_drops_survivors(self):
        prior = {"pass_history": [{"sha": "a" * 40, "epoch": 0, "stop_rule_shadow": {
            "reasons": [None, "x", {"anchor": "old.py:2", "class": "unknown", "why": "no-repro"}]}}]}
        self.assertEqual(passes.prior_blocking(prior, False), ["old.py:2"])
        for shadow in (None, "x", {"reasons": None}, {"reasons": "x"}):
            with self.subTest(shadow=shadow):
                self.assertEqual(passes.prior_blocking(
                    {"pass_history": [{"sha": "a" * 40, "epoch": 0, "stop_rule_shadow": shadow}]},
                    False), [])
        with mock.patch.object(passes, "prior_blocking", side_effect=AttributeError("x")):
            shadow = preclose.stop_rule_shadow(
                argparse.Namespace(threat_model="good-faith", reverify=None),
                [{**FINDING, "anchor": "new.py:1"}], prior, "b" * 40)
        self.assertIn("new.py:1", {r["anchor"] for r in shadow["reasons"]})



class PassTwoOneShotReverify(ScratchRepo):
    """harmonic-forge#1767 pass 2: `complete` reads --reverify once."""

    def setUp(self):
        super().setUp()
        self.commit("tools/x.py")

    complete_with = RecordedTests.complete_with
    receipt = RecordedTests.receipt
    last_shadow = RecordedTests.last_shadow

    def test_a_one_shot_reverify_is_read_once_and_reaches_the_shadow(self):
        survivor = {**FINDING, "anchor": "tools/x.py:1", "repro_unavailable": "r",
                    "threat": "good-faith"}
        self.assertEqual(self.complete_with([survivor])[0], 0)
        self.commit("tools/y.py")
        import subprocess  # noqa: PLC0415
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True,
                              text=True, check=True).stdout.strip()
        path = Path(tempfile.mkdtemp()) / "reverify.json"
        path.write_text(json.dumps([{"anchor": "tools/x.py:1", "command": "t",
                                     "exit_status": 0, "head": head}]))
        real = preclose.read_reverify

        def once(where):
            got = real(where)
            Path(where).unlink()  # a stream: a second read finds nothing
            return got
        with mock.patch.object(preclose, "read_reverify", side_effect=once) as reader:
            code, _out = self.complete_with([], reverify=str(path))
        self.assertEqual(code, 0)
        self.assertEqual(reader.call_count, 1)
        whys = {r["why"] for r in self.last_shadow()["reasons"] if r["anchor"] == "tools/x.py:1"}
        self.assertEqual(whys, {"passing-reverify"})


if __name__ == "__main__":
    unittest.main()
