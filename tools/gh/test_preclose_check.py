#!/usr/bin/env python3
"""Tests for the pre-close check planner (hrse#1208).

Several of these exist because the pre-close panel found the first version's
tests asserting the wrong properties -- notably a no-PASS check that grepped
source text with a syntactic heuristic and could not see an f-string, and a
one-pass suite that patched away the very cwd-dependence that made the guard
evadable. Both now run the real entry point and assert on real output.
"""

import argparse
import contextlib
import importlib.util
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from unittest import mock
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).parent


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


preclose = load("preclose_check")


def git(*args: str, cwd: Path) -> None:
    subprocess.run(("git", *args), cwd=cwd, check=True, capture_output=True)


# harmonic-forge#1767: a survivor carries the shadow's inputs. reproduced=false
# with good-faith classifies non-blocking, so ANCHORED adds nothing to
# prior_blocking and a later pass owes no --reverify for it.
ANCHORED = {"anchor": "scripts/x.py:12", "scenario": "input Y crashes at line 12",
            "mechanism": "re-parsing shell text", "threat": "good-faith",
            "repro": {"command": "python3 scripts/x.py Y", "reproduced": False, "exit_status": 0,
                      "ran_at_sha": "0" * 40}}
CROSS = "Red-team provenance: cross-family (codex / gpt-x) — 2 of 2 assumption(s) checked"
NOT_TRIGGERED = "Red-team provenance: in-family only (claude-opus-5) — cross-family branch not triggered"
FALLBACK = "Red-team provenance: in-family fallback (claude-opus-5) — status process-error"


def bound(body: dict, head: str | None = None, issue=None) -> dict:
    """harmonic-forge#1699: stamp `body` with the binding cross_family_call.sh
    writes, for the repo in the current directory (every ScratchRepo test
    chdirs into its scratch repo): its HEAD, no issue, now, a fresh call id."""
    import uuid  # noqa: PLC0415
    from datetime import datetime, timezone  # noqa: PLC0415
    if head is None:
        head = subprocess.run(("git", "rev-parse", "HEAD"), check=True, capture_output=True,
                              text=True).stdout.strip()
    body["binding"] = {"head_sha": head, "cwd": os.getcwd(), "issue": issue,
                       "called_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "call_id": str(uuid.uuid4())}
    return body


def no_record(case: unittest.TestCase) -> None:
    """The issue has no preclose record: nothing is read (harmonic-forge#1869)."""
    patcher = patch.object(preclose.preclose_record, "latest", return_value=None)
    patcher.start()
    case.addCleanup(patcher.stop)


class ScratchRepo(unittest.TestCase):
    """A real git repo, because the defects found live in git interaction."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        git("init", "-q", "-b", "main", cwd=self.repo)
        git("config", "user.email", "t@t.test", cwd=self.repo)
        git("config", "user.name", "t", cwd=self.repo)
        git("remote", "add", "origin", "https://github.com/vitalharmony/hrse.git", cwd=self.repo)
        # Real repos gitignore this; without it the tool's own receipt
        # dirties the tree and the next run refuses on its own artifact.
        (self.repo / ".gitignore").write_text(".claude/cache/\n")
        (self.repo / "seed.txt").write_text("seed\n")
        git("add", "-A", cwd=self.repo)
        git("commit", "-qm", "seed", cwd=self.repo)
        git("branch", "base", cwd=self.repo)
        self.cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, self.cwd)
        # harmonic-forge#701: labels are computed by the provenance tool, never
        # typed. A stand-in reads a structurally valid envelope.
        tool = self.repo.parent / f"{self.repo.name}-provenance.py"
        tool.write_text(
            "import sys\n"
            "if '--not-triggered' in sys.argv:\n"
            f"    print({NOT_TRIGGERED!r})\n"
            "else:\n"
            "    import json\n"
            "    print(json.load(open(sys.argv[sys.argv.index('--envelope') + 1]))['label'])\n")
        self.addCleanup(lambda: tool.unlink(missing_ok=True))
        patcher = patch.object(preclose, "PROVENANCE_TOOL", tool)
        patcher.start()
        self.addCleanup(patcher.stop)
        # harmonic-forge#778: receipt_dir() is now user-level (Path.home()),
        # not repo-anchored -- point HOME at this scratch repo's own tree
        # (never patch receipt_dir()/Path.home() directly: OnePassTests
        # deliberately runs the real function to prove it does NOT vary with
        # cwd, and a mocked-out home would hide that the same way a mocked
        # repo_root() once hid the pre-#778 cwd bug this class was written
        # against). This still isolates every test from the real operator's
        # ~/.claude/state/preclose/.
        self.home_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.home_tmp.cleanup)
        home_patcher = patch.dict(os.environ, {"HOME": self.home_tmp.name})
        home_patcher.start()
        self.addCleanup(home_patcher.stop)
        # Existing planner tests exercise their own concerns; F846's receipt
        # behavior is tested separately with the real checker.
        kill_patcher = patch.object(preclose, "kill_receipt_ok", return_value=True)
        kill_patcher.start()
        self.addCleanup(kill_patcher.stop)

    def commit(self, relpath: str, body: str = "x\n") -> None:
        target = self.repo / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)
        git("add", "-A", cwd=self.repo)
        git("commit", "-qm", f"add {relpath}", cwd=self.repo)

    def grant_force(self, issue: int = 1208, head: str = "HEAD", mode: str = "plain",
                    sha: str | None = None) -> None:
        """harmonic-forge#1169: an operator --force needs a usable FORCE grant
        for the head; harmonic-forge#1174: of the override's own mode. Tests
        about other concerns get one, in the scratch HOME setUp points at,
        never the operator's real store."""
        sha = sha or subprocess.run(("git", "rev-parse", head), cwd=self.repo, check=True,
                                    capture_output=True, text=True).stdout.strip()
        store = Path(os.environ["HOME"]) / ".claude" / "state" / "force"
        store.mkdir(parents=True, exist_ok=True)
        (store / f"H{issue}.json").write_text(json.dumps({
            "key": f"H{issue}", "repo": "vitalharmony/hrse", "issue": issue,
            "sha": None if mode == "reforge" else sha, "mode": mode,
            "sha_prefix": sha[:12] if mode == "reforge" else None,
            "reason": "test", "reason_sha256": "0" * 64, "status": "usable",
            "granted_at": "2000-01-01T00:00:00Z", "expires_at": "2999-01-01T00:00:00Z",
            "comment_id": "1", "comment_url": "https://example/1#issuecomment-1"}))

    def findings_file(self, findings: list) -> str:
        path = Path(tempfile.mkdtemp()) / "findings.json"
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        path.write_text(json.dumps(findings))
        return str(path)

    def complete(self, findings: list | None = None, envelope_label: str | None = CROSS,
                 not_triggered: bool = False, cross_family: bool = False,
                 force: bool = False, threat_model: str = "good-faith",
                 findings_path: str | None = None, residuals_url: str | None = None) -> str:
        """harmonic-forge#701: a completion carries the panel's findings and an
        envelope (or --not-triggered); the label is computed from it. Default:
        a silent panel, cross-family taken. harmonic-forge#1711: findings_path
        completes with an existing findings file instead of a fresh one."""
        findings = [] if findings is None else findings
        envelope = None
        if not not_triggered:
            envelope = self.findings_file([])[:-len("findings.json")] + "envelope.txt"
            status = "process-error" if envelope_label == FALLBACK else "ok"
            # harmonic-forge#1641: every completion is its own cross-family
            # call, so its envelope's bytes differ (a reused one is refused).
            self._calls = getattr(self, "_calls", 0) + 1
            body = {"status": status, "label": envelope_label or "", "call": self._calls}
            if status == "ok":
                body["report"] = {"assumptions": [{"verdict": "confirmed"}]}
                body.update({"family": "codex", "posture": "verify", "exit_code": 0,
                             "caller_family": "claude", "target_family": "codex",
                             "native": [{"type": "thread.started"}, {"type": "item.completed", "item": {"type": "agent_message"}}]})
            else:
                body["exit_code"] = 1
            Path(envelope).write_text(json.dumps(bound(body)))
        if force:
            self.grant_force()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            preclose.complete(_Args(repo="vitalharmony/hrse", issue=1208, base="base", head="HEAD",
                                    findings=findings_path or self.findings_file(findings),
                                    envelope=envelope,
                                    not_triggered=not_triggered, cross_family=cross_family,
                                    force=force, threat_model=threat_model,
                                    residuals_url=residuals_url))
        return buffer.getvalue()

    def plan(self, **overrides) -> str:
        args = {"repo": "vitalharmony/hrse", "issue": 1208, "base": "base", "head": "HEAD",
                "tier": None, "force": False, "allow_dirty": False, "allow_repo_mismatch": False}
        args.update(overrides)
        if args.get("force"):
            self.grant_force(args["issue"], mode="reforge" if args.get("reforge") else "plain")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            preclose.plan(_Args(**args))
        return buffer.getvalue()


class ForceProbeTests(ScratchRepo):
    """harmonic-forge#1938: `--force-probe` runs a forced call's own checks
    and stops at its first write, grant consume or panel print."""

    REPORT = "preclose-check: force-probe: vitalharmony/hrse#1208 "
    # Literals, never read from the table under test (pass-2 P2-2).
    CHECKED = "its binding to this head was checked"
    NOT_CHECKED = "its binding to the head the line types is not checked"
    BINDING = {"plain": CHECKED, "cluster": CHECKED,
               "reforge": NOT_CHECKED, "rebase": NOT_CHECKED}

    def main(self, *flags: str) -> tuple[object, str]:
        argv = ["preclose_check.py", "--repo", "vitalharmony/hrse", "--issue", "1208",
                "--base", "base", *flags]
        buffer = io.StringIO()
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(buffer), \
                contextlib.redirect_stderr(io.StringIO()):
            try:
                preclose.main()
            except SystemExit as stop:
                return stop.code, buffer.getvalue()
        return None, buffer.getvalue()

    def written(self) -> list[Path]:
        store = preclose.receipt_dir()
        return [p for p in store.rglob("*") if p.is_file() and not p.name.endswith(".lock")] \
            if store.exists() else []

    def test_plan_probe_stops_at_the_panel_print_without_force_grant(self) -> None:
        self.commit("tools/x.py")
        self.plan()  # a plain grant binds the receipt's covered head (P1-1)
        before = sorted(p.read_bytes() for p in self.written())
        with patch.dict(sys.modules, {"force_grant": None}):  # importing it raises
            for flags in (("--force",), ("--force", "--reforge")):
                with self.subTest(flags=flags):
                    code, out = self.main(*flags, "--force-probe")
                    self.assertEqual(code, 0, out)
                    mode = "reforge" if "--reforge" in flags else "plain"
                    self.assertIn(self.REPORT + mode + ": plan would print a", out)
                    self.assertIn("preclose_check would accept the forced call, and "
                                  + self.BINDING[mode], out)
                    self.assertNotIn("refuters:", out)
        self.assertEqual(sorted(p.read_bytes() for p in self.written()), before)

    def test_plain_probe_with_no_receipt_refuses_as_the_hook_would(self) -> None:
        """AC4 and pass-1 P1-1: the F1569 shape, with or without a diff."""
        for diff in (False, True):
            with self.subTest(diff=diff):
                if diff:
                    self.commit("tools/x.py")
                code, out = self.main("--force", "--force-probe")
                self.assertIn("no preclose receipt, so there is no head to bind the force to",
                              str(code))
                self.assertNotIn("force-probe:", out)

    def test_plain_probe_after_the_head_moved_refuses(self) -> None:
        """Pass-1 P1-1: the receipt covers head A and the branch is at B."""
        self.commit("tools/x.py")
        self.plan()
        self.commit("tools/y.py")
        code, out = self.main("--force", "--force-probe")
        self.assertIn("the head moved after the receipt", str(code))
        self.assertNotIn("force-probe:", out)

    def test_complete_probe_stops_at_the_grant_consume(self) -> None:
        self.commit("tools/x.py")
        self.plan()
        before = sorted(p.read_bytes() for p in self.written())
        preclose.set_force_probe(True)
        self.addCleanup(preclose.set_force_probe, False)
        with patch.dict(sys.modules, {"force_grant": None}), \
                self.assertRaisesRegex(preclose.ProbeStop, "would consume the FORCE plain grant"):
            self.complete(force=True)
        self.assertEqual(sorted(p.read_bytes() for p in self.written()), before)

    def complete_probe(self) -> object:
        """`complete --force` under the probe, through the real reserve path."""
        preclose.set_force_probe(True)
        self.addCleanup(preclose.set_force_probe, False)
        with patch.dict(sys.modules, {"force_grant": None}):
            try:
                self.complete(force=True)
            except (SystemExit, preclose.ProbeStop) as stop:
                return stop
        return None

    def test_complete_probe_after_the_head_moved_refuses(self) -> None:
        """Pass-2 P2-1: `complete` reaches the plain binding check too, not only `plan`."""
        self.commit("tools/x.py")
        self.plan()
        covered = preclose.preclose_passes.force_head(
            preclose.find_receipt("vitalharmony/hrse", 1208))
        self.assertTrue(covered)
        self.commit("tools/y.py")
        self.plan()  # `complete` needs a plan at the head it runs on
        # The receipt's covered head stays at A, as after a pass at A and a new commit B.
        with patch.object(preclose.preclose_passes, "force_head", return_value=covered):
            stop = self.complete_probe()
        self.assertIsInstance(stop, SystemExit)
        self.assertIn("the head moved after the receipt", str(stop.code))

    def test_complete_probe_with_no_covered_head_refuses(self) -> None:
        """Pass-2 P2-1: no head to bind the force to refuses on `complete` as on `plan`."""
        self.commit("tools/x.py")
        self.plan()
        with patch.object(preclose.preclose_passes, "force_head", return_value=None):
            stop = self.complete_probe()
        self.assertIsInstance(stop, SystemExit)
        self.assertIn("no head to bind the force to", str(stop.code))

    def test_probe_meets_the_imc_refusal_in_every_force_mode(self) -> None:
        self.commit("tools/x.py")
        with patch.object(preclose.imc_waiver, "waiver_receipt", return_value={"status": "recorded"}):
            for flags in (("--force",), ("--force", "--reforge"),
                          ("--complete", "--force", "--own-model", "claude-opus-5",
                           "--findings", self.findings_file([]), "--not-triggered",
                           "--threat-model", "good-faith"),
                          ("--cluster-verdict", "PATCH", "--comment-url", "https://x/1", "--force")):
                with self.subTest(flags=flags):
                    code, _out = self.main(*flags, "--force-probe")
                    self.assertIn("holds an IMC waiver receipt (R-0384)", str(code))

    def cluster(self, covered: str | None) -> tuple[object, str]:
        prior = {"mechanism_cluster": {"epoch": 0}}
        with patch.object(preclose, "find_receipt", return_value=prior), \
                patch.object(preclose, "fetch_issue_comment", return_value={"html_url": "https://x/1"}), \
                patch.object(preclose, "write_receipt") as write, \
                patch("force_grant.covered_head", return_value=covered):
            result = self.main("--cluster-verdict", "PATCH", "--comment-url", "https://x/1",
                               "--force", "--force-probe")
        self.assertFalse(write.called)
        return result

    def test_cluster_probe_without_a_covered_head_refuses(self) -> None:
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        code, _out = self.cluster(None)
        self.assertIn("no head for the grant to cover", str(code))

    def test_cluster_probe_stops_at_the_grant_consume(self) -> None:
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        code, out = self.cluster("a" * 40)
        self.assertEqual(code, 0, out)
        self.assertIn(self.REPORT + "cluster: would consume the FORCE cluster grant here", out)
        self.assertIn("preclose_check would accept the forced call, and " + self.CHECKED, out)

    def test_usage_errors(self) -> None:
        """Pass-1 P1-3: each row carries every other argument its mode needs, and
        the assertion reads the guard's own text, not only argparse's exit 2."""
        full = ("--own-model", "claude-opus-5", "--envelope", "e", "--threat-model", "good-faith")
        for flags, text in (
                (("--force-probe",), "--force-probe needs --force or --rebase-verdict"),
                (("--complete", "--findings", "x", *full, "--force-probe"),
                 "--force-probe needs --force or --rebase-verdict"),
                (("--gate", "--findings", "x", "--force", "--force-probe"),
                 "does not apply to --gate or --post-verdict"),
                (("--post-verdict", "--head", "h", "--findings", "x", *full, "--force",
                  "--force-probe"), "does not apply to --gate or --post-verdict")):
            with self.subTest(flags=flags), patch.object(
                    argparse.ArgumentParser, "error",
                    lambda _parser, message: (_ for _ in ()).throw(SystemExit("usage: " + message))):
                code, _out = self.main(*flags)
                self.assertIn(text, str(code))

    def test_a_second_main_call_is_not_probing(self) -> None:
        self.commit("tools/x.py")
        self.main("--force", "--force-probe")
        self.assertFalse(preclose.probing())
        self.grant_force()
        code, out = self.main("--force")
        self.assertIn("refuters:", out)
        self.assertNotIn("force-probe:", out)


class RebaseProbeTests(unittest.TestCase):
    """harmonic-forge#1938: `--rebase-verdict --force-probe` stops before its
    sticky refusal record and before its receipt write."""

    def setUp(self) -> None:
        no_record(self)

    def run_probe(self, finding: str, hostile: bool, probing: bool = True, refused=None):
        args = argparse.Namespace(repo="vitalharmony/hrse", issue=1208, findings="f",
                                  threat_model="hostile-author" if hostile else "good-faith",
                                  main="origin/main", resolved_path=["a"], resolution_sha256="d",
                                  envelope="e", own_model="m")
        resolved = {"resolution_diff_sha256": "d", "replay_base": "b"}
        names = {
            "require_writable": None, "load_findings": [], "require_wellformed_anchors": None,
            "require_sources": None, "registered_repo": "vitalharmony/hrse",
            "_require_repo_and_head": "h" * 40, "_require_branch_head": None,
            "find_receipt": {}, "local_change_identity": {"merge_base_sha": "b"},
            "require_recorded_envelope": None, "require_bound_envelope": ("call", None),
            "envelope_digest": "s", "refuse_reused_envelope": None,
            "compute_provenance": preclose.PROVENANCE_TRIGGERED[0], "_brief_refusal": None,
            "envelope_finding": finding, "_ledger_finding": None, "cross_family_ms": None,
            "route_declares_hostile": False, "imc_refusal": None, "receipt_lock": None,
            "_record_rebase_refusal": None, "write_receipt": None}
        passes = {"ancestry_refusal": None, "rebase_reviewed_entry": {"sha": "p"},
                  "entry_identity": {}, "close_refusal": None, "reviewed": {"sha": "p"},
                  "force_head": None, "accepts_entry": False, "resolved_rebase": resolved,
                  "recorded_hostile": False, "rebase_verdict_fields": {"rebase_verdict": {}}}
        with contextlib.ExitStack() as stack:
            mocks = {n: stack.enter_context(patch.object(preclose, n, return_value=v))
                     for n, v in names.items()}
            mocks["receipt_lock"].return_value = contextlib.nullcontext()
            for n, v in passes.items():
                stack.enter_context(patch.object(preclose.preclose_passes, n, return_value=v))
            mocks["_record_rebase_refusal"].side_effect = refused
            preclose.set_force_probe(probing)
            self.addCleanup(preclose.set_force_probe, False)
            try:
                preclose.rebase_verdict(args)
            except (SystemExit, preclose.ProbeStop) as stop:
                return stop, mocks
        return None, mocks

    def test_a_finding_raises_its_text_without_a_refusal_record(self) -> None:
        stop, mocks = self.run_probe("one finding", hostile=False)
        self.assertIsInstance(stop, SystemExit)
        self.assertIn("one finding", str(stop.code))
        self.assertFalse(mocks["_record_rebase_refusal"].called)
        self.assertFalse(mocks["write_receipt"].called)

    def test_a_finding_shows_when_its_record_fails(self) -> None:
        """harmonic-forge#1869: the post of the refusal fails after the finding."""
        stop, _mocks = self.run_probe("one finding", hostile=False, probing=False,
                                      refused=SystemExit("not recorded: down"))
        self.assertRegex(str(stop.code), "(?s)one finding.*not recorded: down")

    def test_a_non_hostile_issue_stops_before_the_receipt_write(self) -> None:
        stop, mocks = self.run_probe("", hostile=False)
        self.assertIsInstance(stop, preclose.ProbeStop)
        self.assertIn("no FORCE line needed", str(stop))
        self.assertFalse(stop.handover)
        self.assertFalse(mocks["write_receipt"].called)

    def test_a_non_hostile_report_never_hands_over_a_line(self) -> None:
        """Pass-1 P1-2: main()'s report for the no-grant stop."""
        argv = ["preclose_check.py", "--repo", "vitalharmony/hrse", "--issue", "1208",
                "--rebase-verdict", "--force-probe"]
        out = io.StringIO()
        stop = preclose.ProbeStop("no FORCE line needed: x", handover=False)
        with patch.object(sys, "argv", argv), patch.object(preclose, "_dispatch", side_effect=stop), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            preclose.main()
        self.assertIn("rebase: no FORCE line needed: x", out.getvalue())
        self.assertNotIn("would accept", out.getvalue())

    def test_a_hostile_report_says_the_binding_is_not_checked(self) -> None:
        """Pass-2 P2-2: main()'s report for the rebase grant stop, as a literal."""
        argv = ["preclose_check.py", "--repo", "vitalharmony/hrse", "--issue", "1208",
                "--rebase-verdict", "--force-probe"]
        out = io.StringIO()
        stop = preclose.ProbeStop("would consume the FORCE rebase grant here")
        with patch.object(sys, "argv", argv), patch.object(preclose, "_dispatch", side_effect=stop), \
                contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
            preclose.main()
        self.assertIn("rebase: would consume the FORCE rebase grant here", out.getvalue())
        self.assertIn("preclose_check would accept the forced call, and "
                      "its binding to the head the line types is not checked", out.getvalue())

    def test_a_hostile_issue_stops_at_the_grant_consume(self) -> None:
        with patch.dict(sys.modules, {"force_grant": None}):
            stop, mocks = self.run_probe("", hostile=True)
        self.assertIsInstance(stop, preclose.ProbeStop)
        self.assertIn("would consume the FORCE rebase grant here", str(stop))
        self.assertTrue(mocks["imc_refusal"].called)
        self.assertFalse(mocks["write_receipt"].called)


class _Args:
    def __init__(self, **kwargs):
        self.allow_repo_mismatch = False  # harmonic-forge#704: complete() now shares plan()'s guard
        # harmonic-forge#889: every pass records its cost; tests that are not
        # about cost get a measured pass, and a cross-family time with an envelope.
        self.panel_tokens, self.panel_ms, self.cost_unavailable = "1000", "2000", None
        self.cross_family_ms = "300" if kwargs.get("envelope") else None
        # harmonic-forge#1330: --complete requires a declared threat model;
        # tests not about it declare good-faith, which never blocks.
        self.threat_model = "good-faith"
        self.__dict__.update(kwargs)


class MechanismContractTests(ScratchRepo):
    def test_complete_names_every_survivor_missing_a_mechanism(self) -> None:
        self.commit("scripts/a.py")
        self.plan(tier="fast")
        missing = [{"anchor": "a.py:1", "scenario": "a"},
                   {"anchor": "b.py:2", "scenario": "b", "mechanism": "   "},
                   {"anchor": "c.py:3", "scenario": "c", "mechanism": []},
                   {"anchor": "d.py:4", "scenario": "d", "mechanism": 0},
                   {"anchor": "e.py:5", "scenario": "e", "mechanism": ["x"]},
                   {"anchor": "f.py:6", "scenario": "f", "mechanism": 1}]
        with self.assertRaises(SystemExit) as refused:
            self.complete(missing, not_triggered=True)
        self.assertIn("a.py:1", str(refused.exception))
        self.assertIn("b.py:2", str(refused.exception))
        self.assertIn("c.py:3", str(refused.exception))
        self.assertIn("d.py:4", str(refused.exception))
        self.assertIn("e.py:5", str(refused.exception))
        self.assertIn("f.py:6", str(refused.exception))

    def test_dismissed_finding_without_a_mechanism_is_accepted(self) -> None:
        self.commit("scripts/a.py")
        self.plan(tier="fast")
        dismissed = {"anchor": "a.py:1", "scenario": "a", "dismissed": "not in diff"}
        self.complete([dismissed])

    def test_gate_does_not_require_a_mechanism(self) -> None:
        path = self.findings_file([{"anchor": "a.py:1", "scenario": "a"}])
        preclose.gate(_Args(repo="vitalharmony/hrse", issue=1208, findings=path,
                            cross_family=False, base="base", head="HEAD"))


class MalformedAnchorTests(ScratchRepo):
    """harmonic-forge#1047: a survivor whose anchor is not one `file:line` token
    is refused at --complete and --post-verdict, never silently dropped."""

    LIVE_SHAPES = ["a.py:113 / b.py:38-41", "gh_issue.py:113-120, 169"]

    def test_both_live_shapes_refuse_and_record_nothing(self) -> None:
        self.commit("scripts/a.py")
        self.plan(tier="fast")
        before = preclose.find_receipt("vitalharmony/hrse", 1208)
        findings = [{"anchor": a, "scenario": "s", "mechanism": "m"} for a in self.LIVE_SHAPES]
        with self.assertRaises(SystemExit) as refused:
            self.complete(findings, not_triggered=True)
        for anchor in self.LIVE_SHAPES:
            self.assertIn(repr(anchor), str(refused.exception))
        self.assertIn("Nothing recorded", str(refused.exception))
        self.assertEqual(preclose.find_receipt("vitalharmony/hrse", 1208), before)

    def test_wellformed_dismissed_and_scenarioless_shapes_pass(self) -> None:
        self.commit("scripts/a.py")
        self.plan(tier="fast")
        self.complete([
            {"anchor": "a.py:1-4", "scenario": "s", "mechanism": "m", "threat": "good-faith", "repro": {"command": "c", "reproduced": False, "exit_status": 0, "ran_at_sha": "0" * 40}},
            {"anchor": "a.py:1-4 ", "scenario": "s", "mechanism": "m", "threat": "good-faith", "repro": {"command": "c", "reproduced": False, "exit_status": 0, "ran_at_sha": "0" * 40}},
            {"anchor": "a.py:1 / b.py:2", "scenario": "s", "dismissed": "duplicate"},
            {"anchor": "a.py:1 / b.py:2", "scenario": ""},
        ], not_triggered=True)

    def test_post_verdict_refuses_a_malformed_anchor(self) -> None:
        args = argparse.Namespace(repo="vitalharmony/harmonic-forge", issue=848, base="b",
                                  head="HEAD", main="origin/main", envelope="e.jsonl",
                                  own_model="claude-opus-5-5",
                                  findings=self.findings_file([{"anchor": self.LIVE_SHAPES[0],
                                                                "scenario": "s"}]))
        with patch.object(preclose, "require_writable"), \
             self.assertRaises(SystemExit) as refused:
            preclose.post_verdict(args)
        self.assertIn(repr(self.LIVE_SHAPES[0]), str(refused.exception))


class PanelSizingTests(unittest.TestCase):
    def test_hook_implementation_is_high_blast(self) -> None:
        self.assertTrue(preclose.blast_radius(["tools/hooks/block_irreversible_ops.py"]))

    def test_hook_wiring_is_high_blast(self) -> None:
        """The motivating incident edits wiring, not implementation."""
        for path in (".claude/settings.json", ".claude/settings.local.json",
                     ".codex/hooks.json", "agents/preclose-inspection.md",
                     ".githooks/pre-commit", "scripts/gate_codex_tool.py"):
            self.assertTrue(preclose.blast_radius([path]), path)

    def test_lane1_posting_gates_are_high_blast(self) -> None:
        for path in ("tools/gh/l1_post.py", "tools/gh/post_lane1_issue.py", "scripts/l1_post.py",
                     "scripts/post_lane1_issue.py", "x/tools/gh/l1_post.py"):
            self.assertTrue(preclose.blast_radius([path]), path)
        for path in ("tools/gh/l1_post.py.bak", "tools/gh/xl1_post.py"):
            self.assertFalse(preclose.blast_radius([path]), path)

    def test_high_blast_beats_tier(self) -> None:
        size, why = preclose.panel_size(preclose.blast_radius(["tools/hooks/x.py"]), "fast")
        self.assertEqual(size, len(preclose.LENSES))
        self.assertIn("blast radius", why)

    def test_ordinary_tooling_is_not_high_blast(self) -> None:
        self.assertFalse(preclose.blast_radius(["docs/ONTOLOGY.md", "scripts/1-one-off.py"]))

    def test_authorization_surfaces_and_rule_text_are_high_blast(self) -> None:
        """harmonic-forge#1176: R-0371's surfaces and the text the gates enforce."""
        for path in ("tools/gh/_auto_ae.py", "tools/gh/_carry_forward.py", "tools/gh/_standing_grant.py",
                     "tools/gh/imc_waiver.py", "tools/gh/force_grant.py", "tools/gh/preclose_check.py",
                     "tools/gh/preclose_passes.py", "tools/gh/preclose_record.py",
                     "tools/gh/preclose_enrollment.py",
                     "tools/gh/kill_check.py", "tools/gh/pitch_receipt.py", "tools/gh/sticky_receipt.py",
                     "tools/gh/check_lane3_ready.py", "tools/gh/_prod_run.py",
                     "tools/gh/_exempt_conflict.py", "tools/gh/gate_ci.py", "tools/runner/verdict.py", "tools/runner/te_queue.py",
                     "tools/gate/hrse_gate_ae.py", "rules/lane-shorthand.md",
                     "docs/decisions/ADR-001.md", "tools/rules/registry.toml",
                     ".claude/skills/x/SKILL.md"):
            self.assertTrue(preclose.blast_radius([path]), path)
        self.assertIn("hook wiring", preclose.blast_radius([".claude/settings.json"])[0])
        # tools/telemetry/emit.py left this list in harmonic-forge#1319: it
        # locates, locks and appends the route store, so it is router code.
        for path in ("tools/telemetry/llm_usage.py", "README.md", "scripts/ordinary.py",
                     "tools/gh/belt_report.py", "tools/gh/test_imc_waiver.py"):
            self.assertFalse(preclose.blast_radius([path]), path)

    def test_tier_scales_an_ordinary_change(self) -> None:
        self.assertEqual(preclose.panel_size([], "fast", lines=5)[0], 1)
        self.assertEqual(preclose.panel_size([], "standard")[0], 3)
        self.assertEqual(preclose.panel_size([], "deep")[0], 5)

    def test_unset_tier_defaults_to_standard_not_to_skipping(self) -> None:
        size, why = preclose.panel_size([], None)
        self.assertEqual(size, 3)
        self.assertIn("unset", why)

    def test_lenses_are_distinct(self) -> None:
        self.assertEqual(len(set(preclose.LENSES)), len(preclose.LENSES))

    # R-0382 (harmonic-forge#931): Tier fast is one refuter only under 100 counted, committed lines.
    def test_a_small_fast_diff_gets_one_refuter_and_says_why(self) -> None:
        size, why = preclose.panel_size([], "fast", lines=99)
        self.assertEqual(size, 1)
        self.assertEqual(why, "small fast diff (99 lines), no flagged path: 1 refuter")

    def test_a_fast_diff_of_100_lines_gets_the_full_panel(self) -> None:
        self.assertEqual(preclose.panel_size([], "fast", lines=100)[0], len(preclose.LENSES))
        self.assertEqual(preclose.panel_size([], "fast", lines=5000)[0], len(preclose.LENSES))

    def test_an_uncounted_or_dirty_fast_diff_gets_the_full_panel(self) -> None:
        self.assertEqual(preclose.panel_size([], "fast", lines=None)[0], len(preclose.LENSES))
        self.assertEqual(preclose.panel_size([], "fast", lines=5, dirty=True)[0], len(preclose.LENSES))

    def test_a_flagged_path_keeps_the_full_panel_however_small(self) -> None:
        for path in ("tools/lane/lane2", "tools/lane/_lane_refresh.sh", "tools/hooks/x.py", "agents/a.md",
                     ".claude/settings.json", ".github/workflows/ci.yml", "mise.toml",
                     ".githooks/pre-commit", "scripts/gate_x.py", "backend/app/x.py"):
            size, _ = preclose.panel_size(preclose.blast_radius([path]), "fast", lines=5)
            self.assertEqual(size, len(preclose.LENSES), path)

    def test_standard_and_deep_ignore_the_line_count(self) -> None:
        self.assertEqual(preclose.panel_size([], "standard", lines=5)[0], 3)
        self.assertEqual(preclose.panel_size([], "deep", lines=5)[0], 5)


class RepoNormalizationTests(unittest.TestCase):
    def test_spellings_collapse_to_one_key(self) -> None:
        """Otherwise every spelling mints its own receipt and re-arms one-pass."""
        for spelling in ("vitalharmony/hrse", "vitalharmony/HRSE",
                         "https://github.com/vitalharmony/hrse",
                         "https://github.com/vitalharmony/hrse.git",
                         "git@github.com:vitalharmony/hrse.git"):
            self.assertEqual(preclose.normalize_repo(spelling), "vitalharmony/hrse", spelling)

    def test_a_bare_name_is_refused(self) -> None:
        with self.assertRaises(SystemExit):
            preclose.normalize_repo("hrse")


class RequiredRepoFlagTests(unittest.TestCase):
    """harmonic-forge#704 preclose finding: every other test bypasses argparse
    by constructing _Args directly, so nothing asserted --repo is required --
    reverting the default entirely left all of them green."""

    def test_missing_repo_is_an_argument_error_not_a_default(self) -> None:
        result = subprocess.run(
            (sys.executable, str(ROOT / "preclose_check.py"), "--issue", "1"),
            text=True, capture_output=True, check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--repo", result.stderr)
        self.assertIn("required", result.stderr.lower())


class DiffReadingTests(ScratchRepo):
    def test_rename_out_of_a_high_blast_directory_is_still_seen(self) -> None:
        """Removing a guard from tools/hooks/ must still read as high blast."""
        self.commit("tools/hooks/guard.py")
        git("branch", "-f", "base", "HEAD", cwd=self.repo)
        git("mv", "tools/hooks/guard.py", "attic_guard.py", cwd=self.repo)
        git("commit", "-qm", "move", cwd=self.repo)
        files = preclose.changed_files("base", "HEAD")
        self.assertIn("tools/hooks/guard.py", files)
        self.assertTrue(preclose.blast_radius(files))

    def test_non_ascii_path_is_not_returned_quoted(self) -> None:
        self.commit("tools/hooks/café.py")
        files = preclose.changed_files("base", "HEAD")
        self.assertIn("tools/hooks/café.py", files)
        self.assertTrue(preclose.blast_radius(files))

    def test_untracked_high_blast_file_blocks_planning(self) -> None:
        self.commit("scripts/ordinary.py")
        (self.repo / "tools" / "hooks").mkdir(parents=True, exist_ok=True)
        (self.repo / "tools" / "hooks" / "sneaky.py").write_text("x\n")
        with self.assertRaises(SystemExit) as caught:
            self.plan(tier="fast")
        self.assertIn("uncommitted", str(caught.exception))

    def test_plan_sizes_a_small_fast_diff_at_one_refuter(self) -> None:
        self.commit("scripts/ordinary.py", "x\n" * 10)
        self.assertIn("refuters: 1 — small fast diff (10 lines)", self.plan(tier="fast"))

    def test_plan_sizes_a_large_fast_diff_at_the_full_panel(self) -> None:
        self.commit("scripts/ordinary.py", "x\n" * 150)
        self.assertIn(f"refuters: {len(preclose.LENSES)}", self.plan(tier="fast"))

    def test_a_binary_entry_cannot_be_counted_so_it_never_shrinks_the_panel(self) -> None:
        target = self.repo / "tools" / "lane"
        target.mkdir(parents=True, exist_ok=True)
        (target / "x.bin").write_bytes(b"\x00\x01\x02")
        git("add", "-A", cwd=self.repo)
        git("commit", "-qm", "binary", cwd=self.repo)
        self.assertIsNone(preclose.changed_lines("base", "HEAD"))

    def test_a_failed_git_status_refuses_to_plan_rather_than_read_as_clean(self) -> None:
        self.commit("scripts/ordinary.py")
        failed = subprocess.CompletedProcess(("git", "status"), 128, "", "fatal")
        with mock.patch.object(preclose, "run", return_value=failed):
            with self.assertRaises(SystemExit) as caught:
                preclose.uncommitted_files()
        self.assertIn("git status", str(caught.exception))

    def test_allow_dirty_proceeds_on_the_committed_diff(self) -> None:
        self.commit("scripts/ordinary.py")
        (self.repo / "stray.txt").write_text("x\n")
        self.assertIn(f"refuters: {len(preclose.LENSES)}", self.plan(tier="fast", allow_dirty=True))


class RepoMismatchTests(ScratchRepo):
    def test_repo_flag_must_match_the_checkout(self) -> None:
        self.commit("scripts/ordinary.py")
        with self.assertRaises(SystemExit) as caught:
            self.plan(repo="vitalharmony/harmonic-forge", tier="fast")
        self.assertIn("origin", str(caught.exception))

    def test_mismatch_is_overridable_deliberately(self) -> None:
        self.commit("scripts/ordinary.py")
        self.assertIn("refuters:", self.plan(repo="vitalharmony/harmonic-forge",
                                             tier="fast", allow_repo_mismatch=True))

    def test_complete_also_refuses_a_mismatched_origin(self) -> None:
        """harmonic-forge#704 preclose finding: complete() originally had no
        origin check at all, so running the printed --complete command from
        the wrong checkout minted a receipt for a repo that was never
        reviewed, leaving the actually-reviewed repo's one-pass rule
        silently disarmed."""
        self.commit("scripts/ordinary.py")
        with self.assertRaises(SystemExit) as caught:
            preclose.complete(_Args(repo="vitalharmony/harmonic-forge", issue=1208, head="HEAD"))
        self.assertIn("origin", str(caught.exception))

    def test_complete_also_refuses_an_unresolvable_head(self) -> None:
        """harmonic-forge#704 preclose finding: an unresolvable --head must
        not mint a 'status: complete' receipt with an empty reviewed_sha
        that no later check_one_pass call could ever match."""
        self.commit("scripts/ordinary.py")
        with self.assertRaises(SystemExit):
            preclose.complete(_Args(repo="vitalharmony/hrse", issue=1208, head="not-a-real-ref"))

    def test_no_origin_remote_is_refused_not_treated_as_no_objection(self) -> None:
        """harmonic-forge#704 preclose finding: `if actual and ...` skipped the
        whole guard when origin_repo() returned None (a fork clone using
        `upstream`, a worktree off a bare/mirror clone, a renamed-remote CI
        checkout) -- unreachable while --repo defaulted to vitalharmony/hrse
        and the script lived only inside HRSE2, but AC4's required --repo
        plus one platform copy invoked from arbitrary repos makes this
        ordinary traffic. Cannot-decide must refuse, not pass."""
        self.commit("scripts/ordinary.py")
        git("remote", "remove", "origin", cwd=self.repo)
        git("remote", "add", "upstream", "https://github.com/vitalharmony/cymagraph-infra.git", cwd=self.repo)
        with self.assertRaises(SystemExit) as caught:
            self.plan(tier="fast")
        self.assertIn("no `origin` remote", str(caught.exception))

    def test_no_origin_remote_is_overridable_deliberately(self) -> None:
        self.commit("scripts/ordinary.py")
        git("remote", "remove", "origin", cwd=self.repo)
        self.assertIn("refuters:", self.plan(tier="fast", allow_repo_mismatch=True))

    def test_unlisted_repo_is_refused_by_the_manifest(self) -> None:
        self.commit("scripts/ordinary.py")
        with self.assertRaises(SystemExit) as caught:
            self.plan(repo="example/unlisted", tier="fast", allow_repo_mismatch=True)
        self.assertIn("projects.toml", str(caught.exception))

    def test_not_onboarded_repo_is_refused_by_the_manifest(self) -> None:
        self.commit("scripts/ordinary.py")
        manifest = self.repo / "projects.toml"
        manifest.write_text("""
[[project]]
name = "future"
prefix = "X"
repo = "example/future"
account = "vitalharmony"
onboarded = false
[project.protocol]
worktree_name = "{checkout}-lane{lane}"
l1_post_task = "l1-post"
lane_comment_task = "lane-comment"
gate_checkout_task = "gate-checkout"
lane3_begin_task = "lane3-begin"
lane3_end_task = "lane3-end"
gate_task = "check"
runs_lane3 = true
""")
        with patch.dict(os.environ, {"FORGE_PROJECTS_MANIFEST": str(manifest)}):
            with self.assertRaises(SystemExit) as caught:
                self.plan(repo="example/future", tier="fast", allow_repo_mismatch=True)
        self.assertIn("onboarded = false", str(caught.exception))

    def test_complete_also_refuses_a_not_onboarded_repo(self) -> None:
        self.commit("scripts/ordinary.py")
        manifest = self.repo / "projects.toml"
        manifest.write_text("""
[[project]]
name = "future"
prefix = "X"
repo = "example/future"
account = "vitalharmony"
onboarded = false
[project.protocol]
worktree_name = "{checkout}-lane{lane}"
l1_post_task = "l1-post"
lane_comment_task = "lane-comment"
gate_checkout_task = "gate-checkout"
lane3_begin_task = "lane3-begin"
lane3_end_task = "lane3-end"
gate_task = "check"
runs_lane3 = true
""")
        args = _Args(repo="example/future", issue=1208, head="HEAD",
                     allow_repo_mismatch=True)
        with patch.dict(os.environ, {"FORGE_PROJECTS_MANIFEST": str(manifest)}):
            with self.assertRaises(SystemExit) as caught:
                preclose.complete(args)
        self.assertIn("onboarded = false", str(caught.exception))


class OnePassTests(ScratchRepo):
    """Deliberately NOT patching `receipt_dir()`/`Path.home()` directly --
    only `HOME` (via `ScratchRepo.setUp`) -- so the real function runs and
    proves what it actually does. Patching it to a fixed tmpdir is what hid
    the cwd-dependence the original panel found; harmonic-forge#778 moved
    the receipt from repo-anchored to user-level for exactly that reason."""

    def head(self) -> str:
        return subprocess.run(("git", "rev-parse", "HEAD"), cwd=self.repo,
                              capture_output=True, text=True).stdout.strip()

    def test_planning_alone_does_not_consume_the_pass(self) -> None:
        """An interrupted session must not record a review that never ran."""
        self.commit("scripts/ordinary.py")
        self.plan(tier="fast")
        self.assertIn("refuters:", self.plan(tier="fast"))

    def test_a_completed_pass_on_the_same_diff_is_refused(self) -> None:
        self.commit("scripts/ordinary.py")
        self.plan(tier="fast")
        self.complete()
        with self.assertRaises(SystemExit) as caught:
            self.plan(tier="fast")
        self.assertIn("escalate", str(caught.exception).lower())

    def test_a_revised_diff_re_arms_the_check(self) -> None:
        """The correct response to a finding must not be gated behind --force."""
        self.commit("scripts/ordinary.py")
        self.plan(tier="fast")
        self.complete()
        self.commit("scripts/revised.py")
        self.assertIn("refuters:", self.plan(tier="fast"))

    def test_receipt_survives_a_change_of_working_directory(self) -> None:
        """Reproduced by four refuters: `cd scripts` defeated the whole guard."""
        self.commit("scripts/ordinary.py")
        self.plan(tier="fast")
        self.complete()
        subdir = self.repo / "scripts"
        os.chdir(subdir)
        with self.assertRaises(SystemExit):
            self.plan(tier="fast")

    def test_force_overrides_a_completed_receipt(self) -> None:
        self.commit("scripts/ordinary.py")
        self.plan(tier="fast")
        self.complete()
        self.assertIn("refuters:", self.plan(tier="fast", force=True))

    def test_a_corrupt_receipt_re_reviews_rather_than_crashing_or_refusing(self) -> None:
        self.commit("scripts/ordinary.py")
        self.plan(tier="fast")
        preclose.receipt_path("vitalharmony/hrse", 1208).write_text("")
        self.assertIn("refuters:", self.plan(tier="fast"))

    def test_receipt_is_written_atomically_with_no_temp_left_behind(self) -> None:
        self.commit("scripts/ordinary.py")
        self.plan(tier="fast")
        self.assertEqual(list(preclose.receipt_dir().glob("*.tmp")), [])

    def _block_receipt_dir(self) -> Path:
        """F783: make the real receipt_dir() unwritable by occupying its
        parent with a file -- HOME only, never patching receipt_dir() (see
        this class's docstring)."""
        state = Path(os.environ["HOME"]) / ".claude" / "state"
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text("blocked\n")
        return preclose.receipt_dir()

    def test_complete_fails_fast_when_receipt_dir_is_unwritable(self) -> None:
        """F783: an inaccessible receipt store must fail before any work."""
        blocked = self._block_receipt_dir()
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            self.complete()
        self.assertEqual(caught.exception.code, 2)
        self.assertIn(str(blocked), err.getvalue())
        self.assertIn("AGENT_LANE_ADD_DIR", err.getvalue())

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory mode bits")
    def test_complete_on_a_present_but_write_denied_dir_leaves_nothing(self) -> None:
        """F783 preclose finding: the Codex sandbox case is a directory that
        exists but refuses writes (EACCES/EROFS), not a missing one. The probe
        must catch it and leave no file of any name behind."""
        store = preclose.receipt_dir()
        store.mkdir(parents=True)
        store.chmod(0o500)
        self.addCleanup(store.chmod, 0o700)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            self.complete()
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(list(store.iterdir()), [])

    def test_plan_refuses_before_printing_a_panel(self) -> None:
        """F783 preclose finding (4 of 5 refuters): plan is the first step,
        and its stdout is the instruction to spawn the panel."""
        self.commit("scripts/ordinary.py")
        self._block_receipt_dir()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as caught:
            preclose.plan(_Args(repo="vitalharmony/hrse", issue=1208, base="base", head="HEAD",
                                tier="fast", force=False, allow_dirty=False))
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(out.getvalue(), "")

    def test_gate_fails_before_processing_when_receipt_dir_is_unwritable(self) -> None:
        """F783: --gate refuses before reading findings or calling a reviewer
        (a missing findings file would otherwise be the first error)."""
        blocked = self._block_receipt_dir()
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            preclose.gate(_Args(repo="not/onboarded", issue=1208, findings="missing.json"))
        self.assertEqual(caught.exception.code, 2)
        self.assertIn(str(blocked), err.getvalue())

    def test_writes_go_to_the_user_level_store_not_the_repo(self) -> None:
        """harmonic-forge#778 AC3: the receipt must outlive the worktree that
        wrote it, so it has to live somewhere a disposable Lane 1 impl
        worktree's own deletion can't take it with it."""
        self.commit("scripts/ordinary.py")
        self.plan(tier="fast")
        self.complete()
        self.assertTrue(
            str(preclose.receipt_dir()).startswith(str(Path(self.home_tmp.name))),
            f"receipt_dir() must resolve under HOME, got {preclose.receipt_dir()}")
        self.assertFalse(
            (self.repo / ".claude" / "cache" / "preclose").exists(),
            "nothing should write to the old repo-anchored location any more")

    def test_a_legacy_repo_anchored_receipt_is_still_found(self) -> None:
        """One release's fallback (harmonic-forge#778): a receipt written
        just before this change, under the old repo-anchored path, must
        still be found -- never a second write target, only a read
        fallback."""
        self.commit("scripts/ordinary.py")
        legacy_dir = preclose.legacy_receipt_dir()
        legacy_dir.mkdir(parents=True, exist_ok=True)
        legacy_path = legacy_dir / "vitalharmony_hrse_1208.json"
        legacy_path.write_text(json.dumps({
            "repo": "vitalharmony/hrse", "issue": 1208,
            "reviewed_sha": self.head(), "refuters": 3, "status": "complete",
        }))
        found = preclose.find_receipt("vitalharmony/hrse", 1208)
        self.assertIsNotNone(found)
        self.assertEqual(found["reviewed_sha"], self.head())

    def test_a_user_level_receipt_is_preferred_over_a_legacy_one(self) -> None:
        self.commit("scripts/ordinary.py")
        legacy_dir = preclose.legacy_receipt_dir()
        legacy_dir.mkdir(parents=True, exist_ok=True)
        (legacy_dir / "vitalharmony_hrse_1208.json").write_text(json.dumps({
            "reviewed_sha": "old-sha", "refuters": 1, "status": "complete"}))
        preclose.receipt_dir().mkdir(parents=True, exist_ok=True)
        preclose.receipt_path("vitalharmony/hrse", 1208).write_text(json.dumps({
            "reviewed_sha": "new-sha", "refuters": 2, "status": "complete"}))
        found = preclose.find_receipt("vitalharmony/hrse", 1208)
        self.assertEqual(found["reviewed_sha"], "new-sha")

    def test_completion_records_the_reviewed_sha_and_status(self) -> None:
        self.commit("scripts/ordinary.py")
        self.plan(tier="fast")
        self.complete()
        stored = json.loads(preclose.receipt_path("vitalharmony/hrse", 1208).read_text())
        self.assertEqual(stored["status"], "complete")
        self.assertEqual(stored["reviewed_sha"], self.head())


class OutputInvariantTests(ScratchRepo):
    """Assert on real captured stdout. The first version grepped source text
    with a startswith() heuristic that an f-string slipped straight past."""

    def test_no_pass_verdict_in_plan_output(self) -> None:
        self.commit("scripts/ordinary.py")
        self.assertNotRegex(self.plan(tier="fast"), r"\bPASS\b")

    def test_no_pass_verdict_in_completion_output(self) -> None:
        self.commit("scripts/ordinary.py")
        self.plan(tier="fast")
        out = self.complete()
        self.assertTrue(out, "the completion output must be captured, or this test is vacuous")
        self.assertNotRegex(out, r"\bPASS\b")

    def test_plan_output_states_it_is_not_a_gate(self) -> None:
        """The half of the AC that carries the design decision."""
        self.commit("scripts/ordinary.py")
        self.assertIn("not a Lane 3 gate", self.plan(tier="fast"))

    def test_completion_output_states_it_is_not_a_gate(self) -> None:
        self.commit("scripts/ordinary.py")
        self.plan(tier="fast")
        self.assertIn("not a Lane 3 gate", self.complete())



class CrossFamilyGateTests(unittest.TestCase):
    """harmonic-forge#701: the gate is evaluated after the panel, and silence
    triggers while findings do not."""

    def test_zero_survivors_triggers(self) -> None:
        required, why = preclose.cross_family_gate(0, [], False)
        self.assertTrue(required)
        self.assertIn("silence", why)

    def test_survivors_present_do_not_trigger(self) -> None:
        self.assertFalse(preclose.cross_family_gate(2, [], False)[0])

    def test_blast_radius_triggers_regardless_of_survivors(self) -> None:
        reasons = preclose.blast_radius(["tools/hooks/x.py"])
        self.assertTrue(preclose.cross_family_gate(5, reasons, False)[0])

    def test_operator_request_triggers(self) -> None:
        self.assertTrue(preclose.cross_family_gate(5, [], True)[0])

    def test_tier_is_not_an_input(self) -> None:
        """The issue forbids Tier as the gate (harmonic-forge#257)."""
        import inspect
        self.assertNotIn("tier", inspect.signature(preclose.cross_family_gate).parameters)

    def test_ten_unanchored_findings_are_zero_survivors_and_trigger(self) -> None:
        """AC4: survivors, not generations."""
        guesses = [{"anchor": "somewhere in the hook", "scenario": "might break"}] * 5 + \
                  [{"anchor": "scripts/x.py:3", "scenario": ""}] * 5
        survivors = preclose.surviving_findings(guesses)
        self.assertEqual(survivors, [])
        self.assertTrue(preclose.cross_family_gate(len(survivors), [], False)[0])

    def test_an_anchored_finding_with_a_scenario_survives(self) -> None:
        self.assertEqual(len(preclose.surviving_findings([ANCHORED, {"anchor": "a.py:1-4", "scenario": "s"}])), 2)


class CrossFamilyReceiptTests(ScratchRepo):
    """AC3/AC5/AC6 on the real entry points."""

    def test_one_pass_with_both_halves_writes_one_receipt_against_one_sha(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        self.complete([])                                  # silent -> cross-family taken
        receipts = list(preclose.receipt_dir().glob("*.json"))
        self.assertEqual(len(receipts), 1)
        stored = json.loads(receipts[0].read_text())
        head = subprocess.run(("git", "rev-parse", "HEAD"), cwd=self.repo, text=True,
                              capture_output=True).stdout.strip()
        self.assertEqual(stored["reviewed_sha"], head)
        self.assertTrue(stored["cross_family_required"])
        self.assertIn("cross-family (", stored["provenance"])
        with self.assertRaises(SystemExit):                # still ONE pass per diff
            self.plan()

    def test_not_triggered_path_still_records_provenance(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        self.complete([ANCHORED], not_triggered=True)
        stored = json.loads(next(preclose.receipt_dir().glob("*.json")).read_text())
        self.assertFalse(stored["cross_family_required"])
        self.assertEqual(stored["provenance"], NOT_TRIGGERED)

    def test_required_branch_refuses_a_same_family_label(self) -> None:
        """AC5: a same-family pass cannot be recorded as two-family, or vice versa."""
        self.commit("scripts/tool.py")
        self.plan()
        with self.assertRaises(SystemExit) as caught:
            self.complete([], not_triggered=True)
        self.assertIn("required", str(caught.exception))

    def test_not_triggered_gate_records_a_cross_family_envelope_as_unrequired(self) -> None:
        # harmonic-forge#1641 AC1: a call run on a not-triggered gate records,
        # and is marked run though not required, never as a satisfied trigger.
        self.commit("scripts/tool.py")
        self.plan()
        out = self.complete([ANCHORED])
        stored = json.loads(next(preclose.receipt_dir().glob("*.json")).read_text())
        self.assertFalse(stored["cross_family_required"])
        self.assertTrue(stored["cross_family_unrequired"])
        self.assertEqual(stored["provenance"], CROSS)
        self.assertIn("not triggered (run though not required)", out)

    def test_receipt_lookup_is_case_insensitive_to_the_repo_slug(self) -> None:
        """Preclose finding: `receipt_path()` keyed the filesystem name on the
        `repo` string verbatim. `preclose_check.py --repo` always goes
        through the manifest's fixed casing, but a merge-time reader can
        resolve `repo` from a raw `--repo` flag or `gh repo view`'s own
        casing -- a mismatch there silently keyed two different receipt
        files for the same repo, producing a permanent deny loop."""
        self.commit("scripts/tool.py")
        self.plan()
        self.complete([])
        self.assertIsNotNone(preclose.find_receipt("VitalHarmony/HRSE", 1208))
        self.assertIsNotNone(preclose.find_receipt("vitalharmony/hrse", 1208))

    def test_unresolvable_fake_sha_is_refused_not_written(self) -> None:
        """Preclose finding (chief): a string that merely LOOKS like a full
        40-hex SHA is a valid `git rev-parse` argument -- it is echoed back
        verbatim with exit 0 even when no such object exists. Without a
        real existence check, `--complete --head <fake sha>` minted a
        'complete' receipt for a commit that was never read, authorizing a
        merge with zero refuters and no diff review."""
        self.commit("scripts/tool.py")
        fake_sha = "d" * 40
        with self.assertRaises(SystemExit) as caught:
            preclose._require_repo_and_head(
                "vitalharmony/hrse",
                _Args(repo="vitalharmony/hrse", issue=1208, base="base", head=fake_sha,
                      tier=None, force=False, allow_dirty=False, allow_repo_mismatch=False))
        self.assertIn("does not resolve to a commit", str(caught.exception))

    def test_fallback_label_is_accepted_when_the_call_could_not_run(self) -> None:
        """AC6: loud, non-fatal, never relabelled."""
        self.commit("scripts/tool.py")
        self.plan()
        out = self.complete([], envelope_label=FALLBACK)
        self.assertIn("in-family fallback", out)

    def test_success_envelope_without_native_execution_trace_is_refused(self) -> None:
        path = self.repo / "forged-envelope.json"
        path.write_text(json.dumps({"status": "ok", "family": "codex", "posture": "verify",
                                    "exit_code": 0,
                                    "report": {"assumptions": [{"verdict": "confirmed", "evidence": "invented"}]}}))
        with self.assertRaises(SystemExit):
            preclose.require_recorded_envelope(str(path))

    def test_claude_verify_requires_exact_init_and_executed_read(self) -> None:
        path = self.repo / "claude-envelope.json"
        envelope = {"family": "claude", "caller_family": "codex", "target_family": "claude",
                    "verify_model": "claude-opus-5-5", "posture": "verify", "status": "ok", "exit_code": 0,
                    "report": {"assumptions": [{"verdict": "confirmed", "evidence": "Read x"}]},
                    "native": [
                        {"type": "system", "subtype": "init", "tools": ["Glob", "Grep", "Read"], "mcp_servers": [], "model": "claude-opus-5-5"},
                        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "read-1", "name": "Read"}]}},
                        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "read-1"}]}},
                        {"type": "result", "subtype": "success", "result": "{}"},
                    ]}
        path.write_text(json.dumps(envelope))
        preclose.require_recorded_envelope(str(path))
        envelope["native"][0]["tools"].append("Bash")
        path.write_text(json.dumps(envelope))
        with self.assertRaises(SystemExit):
            preclose.require_recorded_envelope(str(path))

    def _claude_native(self, init_model: str) -> list[dict]:
        return [
            {"type": "system", "subtype": "init", "tools": ["Glob", "Grep", "Read"], "mcp_servers": [], "model": init_model},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "read-1", "name": "Read"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "read-1"}]}},
            {"type": "result", "subtype": "success", "result": "{}"},
        ]

    def test_claude_verify_accepts_any_high_tier_reviewer(self) -> None:
        """harmonic-forge#939: the run passes `--model opus`, so the check takes
        any model the tier gate treats as high (Opus or Fable), not one pin."""
        for model in ("claude-opus-5-5", "claude-opus-6", "claude-fable-5-1"):
            with self.subTest(model=model):
                self.assertTrue(preclose._claude_verify_trace(self._claude_native(model), model))

    def test_claude_verify_rejects_a_lower_tier_reviewer(self) -> None:
        self.assertFalse(preclose._claude_verify_trace(
            self._claude_native("claude-sonnet-5-5"), "claude-sonnet-5-5"))

    def test_claude_verify_rejects_verify_model_disagreeing_with_its_trace(self) -> None:
        self.assertFalse(preclose._claude_verify_trace(
            self._claude_native("claude-opus-5-5"), "claude-opus-6"))

    def test_same_family_envelope_is_refused(self) -> None:
        path = self.repo / "same-family-envelope.json"
        path.write_text(json.dumps({"status": "ok", "family": "codex", "caller_family": "codex",
                                    "target_family": "codex", "posture": "verify", "exit_code": 0,
                                    "report": {"assumptions": [{"verdict": "confirmed"}]},
                                    "native": [{"type": "thread.started"}, {"type": "item.completed", "item": {"type": "agent_message"}}]}))
        with self.assertRaises(SystemExit):
            preclose.require_recorded_envelope(str(path))

    def test_high_blast_diff_requires_the_branch_even_with_survivors(self) -> None:
        self.commit("tools/hooks/guard.py")
        self.plan()
        with self.assertRaises(SystemExit):
            self.complete([ANCHORED], not_triggered=True)

    def test_complete_without_findings_or_provenance_is_refused(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        with self.assertRaises(SystemExit):
            preclose.complete(_Args(repo="vitalharmony/hrse", issue=1208, base="base", head="HEAD",
                                    findings=None, envelope=None, not_triggered=False,
                                    cross_family=False, force=False))

    def test_the_recorded_label_is_the_tools_output_not_typed(self) -> None:
        """Preclose finding B: there is no flag to type a label; what is recorded
        is exactly what the provenance tool printed for the envelope."""
        self.commit("scripts/tool.py")
        self.plan()
        self.complete([], envelope_label=CROSS + " [from envelope]")
        stored = json.loads(next(preclose.receipt_dir().glob("*.json")).read_text())
        self.assertEqual(stored["provenance"], CROSS + " [from envelope]")
        self.assertFalse(hasattr(preclose, "PROVENANCE_FLAG"))
        import argparse, inspect
        self.assertNotIn("--provenance", inspect.getsource(preclose.main))

    def test_an_envelope_that_classifies_as_in_family_only_cannot_satisfy_a_required_branch(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        with self.assertRaises(SystemExit):
            self.complete([], envelope_label=NOT_TRIGGERED)

    def test_a_second_complete_on_the_same_sha_cannot_relabel_the_pass(self) -> None:
        """Preclose finding C."""
        self.commit("scripts/tool.py")
        self.plan()
        self.complete([])
        with self.assertRaises(SystemExit) as caught:
            self.complete([ANCHORED], not_triggered=True)
        self.assertIn("already covers", str(caught.exception))

    def test_dismissed_findings_are_not_survivors(self) -> None:
        """Preclose finding A: a pass that dismissed every finding is silence."""
        dismissed = dict(ANCHORED, dismissed="predates this change")
        self.assertEqual(preclose.surviving_findings([dismissed] * 3), [])
        self.commit("scripts/tool.py")
        self.plan()
        with self.assertRaises(SystemExit):              # required, so not-triggered is refused
            self.complete([dismissed], not_triggered=True)


class FindingSourceTests(ScratchRepo):
    """harmonic-forge#1419: the gate reads panel survivors; the pass outcome
    reads every source."""

    XF = {"anchor": "scripts/y.py:7", "scenario": "input Z loses the write at line 7",
          "mechanism": "the unlocked rename", "source": "cross-family",
          # harmonic-forge#1767: a cross-family survivor's brief carries no repro.
          "threat": "hostile-author", "repro_unavailable": "the cross-family brief asks for none"}

    def _stored(self) -> dict:
        return json.loads(next(preclose.receipt_dir().glob("*.json")).read_text())

    def test_forced_complete_with_bad_source_refuses_before_reserving_the_grant(self) -> None:
        # Pass 1 survivor: a refusal on the findings must never spend the single-use grant.
        self.commit("scripts/tool.py")
        self.plan()
        with mock.patch.object(preclose, "reserve_force_grant") as reserve:
            with self.assertRaises(SystemExit) as caught:
                self.complete([dict(self.XF, source="Cross-Family")], force=True)
        self.assertIn("source", str(caught.exception))
        reserve.assert_not_called()

    def _forced_complete_refusal(self, findings: list, envelope: str | None, not_triggered: bool):
        """Run complete() with --force and a mocked reserve; return (refusal text, reserve mock)."""
        with mock.patch.object(preclose, "reserve_force_grant") as reserve:
            with self.assertRaises(SystemExit) as caught:
                preclose.complete(_Args(repo="vitalharmony/hrse", issue=1208, base="base", head="HEAD",
                                        findings=self.findings_file(findings), envelope=envelope,
                                        not_triggered=not_triggered, cross_family=False,
                                        force=True, threat_model="good-faith"))
        return str(caught.exception), reserve

    def test_complete_loads_the_findings_once(self) -> None:
        # Sticky-wicket PATCH: the gate decision reads complete()'s one validated load.
        self.commit("scripts/tool.py")
        self.plan()
        real = preclose.load_findings
        with mock.patch.object(preclose, "load_findings", side_effect=real) as load:
            self.complete([self.XF])
        self.assertEqual(load.call_count, 1)

    def test_forced_complete_with_both_envelope_and_not_triggered_does_not_spend_the_grant(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        text, reserve = self._forced_complete_refusal([], "envelope.txt", True)
        self.assertIn("exactly one", text)
        reserve.assert_not_called()

    def test_every_refusal_in_complete_under_force_leaves_the_grant_unspent(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        missing = str(Path(self.findings_file([])).with_name("no-such-envelope.txt"))
        # Reforge pass 2 (test-honesty): each case names the refusal it pins, so a
        # removed guard cannot hide behind an earlier refusal.
        cases = {
            "neither envelope nor not-triggered": ([], None, False, "exactly one"),
            "both envelope and not-triggered": ([], missing, True, "exactly one"),
            # A silent panel on a high-blast change requires the branch.
            "required branch with not-triggered": ([], None, True, "branch is required"),
            "envelope that was never recorded": ([], missing, False, "envelope is unreadable"),
            "cross-family survivor with no envelope": ([self.XF], None, True, "need --envelope"),
            "cross-family survivor with a failed-call envelope":
                ([self.XF], self._fallback_envelope(), False, "cross-family call ran"),
        }
        for name, (findings, envelope, not_triggered, refusal) in cases.items():
            with self.subTest(name):
                text, reserve = self._forced_complete_refusal(findings, envelope, not_triggered)
                self.assertIn(refusal, text)
                reserve.assert_not_called()

    def test_a_forged_envelope_cannot_carry_cross_family_findings_on_a_non_required_gate(self) -> None:
        # Reforge pass 2 (sticky-wicket PATCH #1): a panel survivor leaves the gate
        # not required, and a hand-written envelope must still be checked
        # against the call record before it can vouch for a cross-family finding.
        self.commit("scripts/tool.py")
        self.plan()
        forged = str(Path(self.findings_file([])).with_name("forged-envelope.txt"))
        Path(forged).write_text(json.dumps({"status": "ok", "label": CROSS}))
        with mock.patch.object(preclose, "reserve_force_grant") as reserve:
            with self.assertRaises(SystemExit) as caught:
                preclose.complete(_Args(repo="vitalharmony/hrse", issue=1208, base="base", head="HEAD",
                                        findings=self.findings_file([ANCHORED, self.XF]), envelope=forged,
                                        not_triggered=False, cross_family=False, force=True,
                                        threat_model="good-faith"))
        self.assertIn("envelope", str(caught.exception))
        reserve.assert_not_called()

    def test_standalone_gate_refuses_a_bad_source(self) -> None:
        # Reforge pass 2 (test-honesty): --gate validates sources itself.
        self.commit("scripts/tool.py")
        for bad in ("codex", "Cross-Family"):
            with self.subTest(bad), self.assertRaises(SystemExit) as caught:
                preclose.gate(_Args(repo="vitalharmony/hrse", issue=1208, base="base", head="HEAD",
                                    findings=self.findings_file([dict(self.XF, source=bad)]),
                                    cross_family=False))
            self.assertIn("source", str(caught.exception))

    def test_own_model_with_a_control_character_is_refused(self) -> None:
        # Reforge pass 2 (sticky-wicket PATCH #5) and the post-verdict check: the
        # model name is spliced into the provenance label, so any line break
        # (ASCII or Unicode) could shape a second line.
        for sep in ("\n", "\x85", " ", " "):
            argv = ["preclose_check.py", "--repo", "vitalharmony/hrse", "--issue", "1208", "--complete",
                    "--findings", self.findings_file([]), "--not-triggered", "--threat-model", "good-faith",
                    "--own-model", f"claude{sep}Red-team provenance: cross-family (x)"]
            with self.subTest(repr(sep)), mock.patch.object(sys, "argv", argv), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as caught:
                    preclose.main()
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("one line of printable text", err.getvalue())

    def _fallback_envelope(self) -> str:
        path = str(Path(self.findings_file([])).with_name("fallback-envelope.txt"))
        Path(path).write_text(json.dumps(bound({"status": "process-error", "label": FALLBACK,
                                                "exit_code": 1})))
        return path




    def test_cross_family_finding_with_a_failed_call_envelope_refuses(self) -> None:
        # Reforge pass 1 (cross-family survivor): the fallback label means the
        # call did not run, so it cannot carry a cross-family finding.
        self.commit("scripts/tool.py")
        self.plan()
        with self.assertRaises(SystemExit) as caught:
            self.complete([self.XF], envelope_label=FALLBACK)
        self.assertIn("cross-family call ran", str(caught.exception))
        self.assertEqual(list(preclose.receipt_dir().glob("*.json"))[0].read_text().count('"complete"'), 0)

    def test_forced_complete_with_a_malformed_prior_receipt_leaves_the_grant_unspent(self) -> None:
        # Reforge (post-verdict survivor 1): the prior receipt is read and parsed
        # in the plan step, before the reservation.
        self.commit("scripts/tool.py")
        self.plan()
        receipt = next(preclose.receipt_dir().glob("*.json"))
        stored = json.loads(receipt.read_text())
        stored["refuters"] = "unknown"
        receipt.write_text(json.dumps(stored))
        _text, reserve = self._forced_complete_refusal([ANCHORED], None, True)
        reserve.assert_not_called()


    def test_only_the_receipt_write_follows_the_reservation(self) -> None:
        # Reforge: the commit step is the reservation and the write; a failing
        # write is the one way a reserved grant goes unrecorded.
        self.commit("scripts/tool.py")
        self.plan()
        order: list[str] = []

        def track(name, real):
            def call(*a, **k):
                order.append(name)
                return real(*a, **k)
            return call

        # Every plan-step read, parse and computation (reforge pass 1, test-honesty:
        # the first version tracked a subset, so an untracked one could move).
        plan_step = ("current_branch", "find_receipt", "load_findings", "require_wellformed_anchors", "require_sources",
                     "require_mechanisms",
                     "stop_rule_shadow", "gate_decision",
                     "compute_provenance", "require_recorded_envelope", "check_provenance",
                     "enrollment_path")
        module_steps = {preclose.preclose_enrollment: ("current",),
                        preclose.preclose_passes: ("record", "hostile_block", "last_tier")}
        patches = {name: track(name, getattr(preclose, name)) for name in plan_step + ("write_receipt",)}
        patches["reserve_force_grant"] = lambda *a, **k: order.append("reserve_force_grant") or {"id": "g"}
        with contextlib.ExitStack() as stack:
            for name, fake in patches.items():
                stack.enter_context(mock.patch.object(preclose, name, side_effect=fake))
            for module, names in module_steps.items():
                for name in names:
                    stack.enter_context(mock.patch.object(
                        module, name, side_effect=track(name, getattr(module, name))))
            stack.enter_context(mock.patch.object(preclose, "emit_force"))
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                preclose.complete(_Args(repo="vitalharmony/hrse", issue=1208, base="base", head="HEAD",
                                        findings=self.findings_file([ANCHORED]), envelope=None,
                                        not_triggered=True, cross_family=False, force=True,
                                        threat_model="good-faith"))
        after = order[order.index("reserve_force_grant") + 1:]
        self.assertEqual(after[0], "write_receipt")
        # Only the write follows: no plan-step call may run after the
        # reservation (find_receipt is the post-write receipt read-back's).
        write_done = after[1:]
        for name in plan_step + ("current", "record", "hostile_block", "last_tier"):
            if name == "find_receipt":
                continue
            self.assertNotIn(name, write_done, name)
        self.assertNotIn("find_receipt", after[:1])

    def test_post_verdict_loads_the_findings_once(self) -> None:
        # Pass 1 survivor: the validated load is the one every later count reads.
        self.commit("scripts/tool.py")
        real = preclose.load_findings
        with mock.patch.object(preclose, "load_findings", side_effect=real) as load:
            with self.assertRaises(SystemExit):
                preclose.post_verdict(_Args(repo="vitalharmony/hrse", issue=1208, base="HEAD",
                                            head="HEAD", findings=self.findings_file([self.XF]),
                                            envelope=None, own_model="m", main="origin/main"))
        self.assertEqual(load.call_count, 1)

    def test_clean_panel_plus_cross_family_survivor_records_with_cross_family_label(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        out = self.complete([dict(ANCHORED, dismissed="not in diff"), self.XF])
        stored = self._stored()
        self.assertTrue(stored["cross_family_required"])
        self.assertIn("cross-family (", stored["provenance"])
        self.assertEqual(stored["surviving_findings"], 1)
        self.assertIn("cross-family: required", out)

    def test_receipt_counts_the_cross_family_survivor_and_its_mechanism(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        self.complete([self.XF])
        stored = self._stored()
        self.assertEqual(stored["surviving_findings"], 1)
        self.assertEqual(stored["pass_history"][-1]["surviving"], 1)
        self.assertIn(preclose.preclose_passes.normalize_mechanism(self.XF["mechanism"]),
                      stored["pass_history"][-1]["mechanisms"])

    def test_hostile_author_pass_blocks_on_the_cross_family_survivor(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        out = self.complete([self.XF], threat_model="hostile-author")
        self.assertEqual(self._stored()["pass_history"][-1]["hostile_blocking"], [self.XF["anchor"]])
        self.assertIn("hostile-author block", out)

    def test_gate_on_clean_panel_with_cross_family_survivor_prints_required(self) -> None:
        self.commit("scripts/tool.py")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            preclose.gate(_Args(repo="vitalharmony/hrse", issue=1208,
                                findings=self.findings_file([self.XF]),
                                cross_family=False, base="base", head="HEAD"))
        out = buffer.getvalue()
        self.assertIn("gate: REQUIRED", out)
        self.assertIn("surviving panel findings: 0", out)
        self.assertIn("do not affect the gate", out)

    def test_panel_survivor_still_keeps_the_gate_untriggered(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        self.complete([ANCHORED, self.XF])   # cross-family label on an untriggered gate
        stored = self._stored()
        self.assertFalse(stored["cross_family_required"])
        self.assertTrue(stored["cross_family_unrequired"])

    def _refuses(self, findings: list, needle: str, **kwargs) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        before = preclose.find_receipt("vitalharmony/hrse", 1208)
        with self.assertRaises(SystemExit) as refused:
            self.complete(findings, **kwargs)
        self.assertIn(needle, str(refused.exception))
        self.assertEqual(preclose.find_receipt("vitalharmony/hrse", 1208), before)

    def test_unknown_source_refuses_and_records_nothing(self) -> None:
        self._refuses([dict(ANCHORED, source="codex")], "scripts/x.py:12 (source='codex')")

    def test_empty_source_refuses(self) -> None:
        self._refuses([dict(ANCHORED, source="")], "scripts/x.py:12 (source='')")

    def test_whitespace_source_refuses(self) -> None:
        self._refuses([dict(ANCHORED, source="  ")], "scripts/x.py:12 (source='  ')")

    def test_wrong_case_source_refuses(self) -> None:
        self._refuses([dict(ANCHORED, source="Cross-Family")], "(source='Cross-Family')")

    def test_non_string_source_refuses(self) -> None:
        self._refuses([dict(ANCHORED, source=None)], "(source=None)")

    def test_cross_family_source_without_envelope_refuses(self) -> None:
        self._refuses([ANCHORED, self.XF], "need --envelope", not_triggered=True)

    def test_missing_source_counts_as_panel(self) -> None:
        self.assertEqual(preclose.surviving_findings([ANCHORED], "panel"), [ANCHORED])
        self.assertEqual(preclose.surviving_findings([ANCHORED], "cross-family"), [])
        self.assertEqual(preclose.surviving_findings([dict(ANCHORED, source="panel")], "panel"),
                         [dict(ANCHORED, source="panel")])

    def _post_verdict(self, finding: dict) -> None:
        args = argparse.Namespace(repo="vitalharmony/harmonic-forge", issue=848, base="b",
                                  head="HEAD", main="origin/main", envelope="e.jsonl",
                                  own_model="claude-opus-5-5",
                                  findings=self.findings_file([finding]))
        with patch.object(preclose, "require_writable"):
            preclose.post_verdict(args)

    def test_post_verdict_refuses_a_panel_source(self) -> None:
        with self.assertRaises(SystemExit) as refused:
            self._post_verdict(dict(ANCHORED, source="panel"))
        self.assertIn("(source='panel')", str(refused.exception))

    def test_post_verdict_accepts_missing_and_cross_family_source(self) -> None:
        for finding in (ANCHORED, dict(ANCHORED, source="cross-family")):
            with self.assertRaises(Exception) as later:
                self._post_verdict(finding)
            # Got past require_sources to the next check (no receipt/head here).
            self.assertNotIn("source", str(later.exception))


class UnrequiredCrossFamilyTests(ScratchRepo):
    """harmonic-forge#1641: a cross-family call run on a not-triggered gate
    records as run though not required."""

    XF = FindingSourceTests.XF
    KEYS = ("cross_family_required", "cross_family_unrequired", "provenance", "surviving_findings")
    #: Recorded on the pass entry (the cost), not at the top level.
    ENTRY_KEYS = ("cross_family_ran", "cross_family_fallback", "cross_family_unrequired")

    def _stored(self) -> dict:
        return json.loads(next(preclose.receipt_dir().glob("*.json")).read_text())

    def _envelope(self, body: dict) -> str:
        path = str(Path(self.findings_file([])).with_name("envelope.txt"))
        Path(path).write_text(json.dumps(bound(body)))
        return path

    def _ok_envelope(self) -> str:
        return self._envelope({
            "status": "ok", "label": CROSS, "report": {"assumptions": [{"verdict": "confirmed"}]},
            "family": "codex", "posture": "verify", "exit_code": 0, "caller_family": "claude",
            "target_family": "codex",
            "native": [{"type": "thread.started"}, {"type": "item.completed", "item": {"type": "agent_message"}}]})

    def _fallback_envelope(self) -> str:
        return self._envelope({"status": "process-error", "label": FALLBACK, "exit_code": 1})

    def _run(self, findings: list, envelope: str | None, not_triggered: bool) -> str:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            preclose.complete(_Args(repo="vitalharmony/hrse", issue=1208, base="base", head="HEAD",
                                    findings=self.findings_file(findings), envelope=envelope,
                                    not_triggered=not_triggered, cross_family=False, force=False,
                                    threat_model="good-faith"))
        return buffer.getvalue()

    def _refuses(self, findings: list, envelope: str | None, not_triggered: bool) -> str:
        with self.assertRaises(SystemExit) as caught:
            self._run(findings, envelope, not_triggered)
        self.assertFalse(any(json.loads(p.read_text()).get("status") == "complete"
                             for p in preclose.receipt_dir().glob("*.json")))
        return str(caught.exception)

    def _record(self, not_triggered: bool) -> dict:
        self.commit("scripts/tool.py")
        self.plan()
        self._recorded_envelope = self._ok_envelope()
        self._run([ANCHORED, self.XF], self._recorded_envelope, not_triggered)
        return self._stored()

    def test_tc1_envelope_alone_records_run_though_not_required(self) -> None:
        stored = self._record(False)
        self.assertFalse(stored["cross_family_required"])
        self.assertTrue(stored["cross_family_unrequired"])
        self.assertTrue(stored["pass_history"][-1]["cross_family_ran"])
        self.assertTrue(stored["provenance"].startswith("Red-team provenance: cross-family ("))
        self.assertEqual(stored["surviving_findings"], 2)
        self.assertTrue(stored["pass_history"][-1]["cross_family_unrequired"])
        # The mark rides on the pass entry, so a following --plan keeps it.
        self.commit("scripts/other.py")
        self.plan()
        after = self._stored()
        self.assertNotIn("cross_family_unrequired", after)
        self.assertTrue(after["pass_history"][0]["cross_family_unrequired"])

    #: The only receipt fields allowed to differ between two recordings of
    #: one pass: wall-clock stamps (harmonic-forge#1641 pass 1).
    #: harmonic-forge#1699: each call's envelope carries its own call id, so its
    #: digest and call id differ between two otherwise identical calls.
    VOLATILE = frozenset({"completed_at", "cross_family_envelope_sha256", "cross_family_call_id"})

    def _without_volatile(self, value: object) -> object:
        if isinstance(value, dict):
            return {key: self._without_volatile(item) for key, item in value.items()
                    if key not in self.VOLATILE}
        if isinstance(value, list):
            return [self._without_volatile(item) for item in value]
        return value

    def test_tc2_both_flags_record_the_same_receipt_as_envelope_alone(self) -> None:
        # One planned head, recorded twice from the same planned receipt: once
        # with --envelope alone, once with both flags. The full receipts are
        # compared, minus the named volatile fields (pass 1, survivor 2).
        self.commit("scripts/tool.py")
        self.plan()
        planned = {path: path.read_text() for path in preclose.receipt_dir().glob("*.json")}
        self._run([ANCHORED, self.XF], self._ok_envelope(), False)
        alone = self._stored()
        for path in preclose.receipt_dir().glob("*.json"):
            path.unlink()
        for path, text in planned.items():
            path.write_text(text)
        self._run([ANCHORED, self.XF], self._ok_envelope(), True)
        both = self._stored()
        self.assertTrue(both["cross_family_unrequired"])
        self.assertEqual(self._without_volatile(both), self._without_volatile(alone))

    def test_tc2b_not_triggered_alone_with_a_cross_family_finding_names_envelope(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        text = self._refuses([ANCHORED, self.XF], None, True)
        for needle in ("need --envelope", "add --envelope", "run though not required"):
            self.assertIn(needle, text)

    def test_tc2c_required_gate_message_does_not_claim_not_triggered(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        text = self._refuses([self.XF], None, True)
        self.assertIn("add --envelope", text)
        self.assertNotIn("not triggered", text)

    def test_tc3_required_receipt_has_no_unrequired_key(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        self._run([], self._ok_envelope(), False)
        stored = self._stored()
        self.assertTrue(stored["cross_family_required"])
        self.assertNotIn("cross_family_unrequired", stored)
        self.assertNotIn("cross_family_unrequired", stored["pass_history"][-1])

    def test_tc3_both_flags_on_a_required_gate_still_refuse_exactly_one(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        self.assertIn("exactly one", self._refuses([], self._ok_envelope(), True))

    def test_tc4_bad_envelopes_refuse_on_a_not_required_gate(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        missing = str(Path(self.findings_file([])).with_name("no-such-envelope.txt"))
        unreadable = str(Path(self.findings_file([])).parent)   # a directory cannot be read
        forged = self._envelope({"status": "ok", "label": CROSS})
        cases = {
            "missing": ([ANCHORED, self.XF], missing),
            "unreadable": ([ANCHORED, self.XF], unreadable),
            "forged with a cross-family finding": ([ANCHORED, self.XF], forged),
            "forged with no cross-family finding": ([ANCHORED], forged),
            "fallback with a cross-family finding": ([ANCHORED, self.XF], self._fallback_envelope()),
        }
        for name, (findings, envelope) in cases.items():
            with self.subTest(name):
                self._refuses(findings, envelope, False)

    def test_tc4_fallback_with_a_cross_family_finding_names_the_call_that_ran(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        text = self._refuses([ANCHORED, self.XF], self._fallback_envelope(), False)
        self.assertIn("cross-family call ran", text)

    def test_tc4_forged_envelope_with_panel_findings_only_names_the_envelope(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        text = self._refuses([ANCHORED], self._envelope({"status": "ok", "label": CROSS}), False)
        self.assertIn("envelope is missing or unparsable", text)

    def test_tc4_fallback_envelope_with_panel_findings_records_the_fallback(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        self._run([ANCHORED], self._fallback_envelope(), False)
        stored = self._stored()
        self.assertFalse(stored["cross_family_required"])
        self.assertTrue(stored["cross_family_unrequired"])
        self.assertTrue(stored["pass_history"][-1]["cross_family_fallback"])
        self.assertTrue(stored["pass_history"][-1]["cross_family_unrequired"])
        self.assertTrue(stored["provenance"].startswith("Red-team provenance: in-family fallback ("))

    def test_check_provenance_unrequired_needs_a_classified_label(self) -> None:
        preclose.check_provenance(False, CROSS, unrequired=True)
        preclose.check_provenance(False, FALLBACK, unrequired=True)
        with self.assertRaises(SystemExit):
            preclose.check_provenance(False, NOT_TRIGGERED, unrequired=True)
        with self.assertRaises(SystemExit):
            preclose.check_provenance(False, CROSS)

    # harmonic-forge#1641 sticky-wicket PATCH (b): one call's envelope belongs
    # to one pass. A second pass reusing it is refused on both gate paths.
    def _second_pass_with(self, findings: list, envelope: str, not_triggered: bool) -> str:
        self._heads = getattr(self, "_heads", 0) + 1
        self.commit(f"scripts/other{self._heads}.py")
        self.plan()
        return self._refuses(findings, envelope, not_triggered)

    def test_reused_envelope_is_refused_on_the_not_triggered_path(self) -> None:
        stored = self._record(False)
        envelope = self._recorded_envelope  # the very envelope pass 1 recorded
        self.assertEqual(stored["pass_history"][-1]["cross_family_envelope_sha256"],
                         preclose.envelope_digest(envelope))
        for both in (False, True):
            with self.subTest(both_flags=both):
                text = self._second_pass_with([ANCHORED, self.XF], envelope, both)
                # harmonic-forge#1699: the binding check runs first, and a
                # reused envelope is bound to pass 1's head.
                self.assertIn("was made at head", text)

    def test_reused_envelope_is_refused_on_the_required_path(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        envelope = self._ok_envelope()
        self._run([], envelope, False)
        first = self._stored()
        self.assertTrue(first["cross_family_required"])
        self.assertIn("cross_family_envelope_sha256", first["pass_history"][-1])
        text = self._second_pass_with([], envelope, False)
        self.assertIn("was made at head", text)  # harmonic-forge#1699: the binding runs first
        # The refusal is the reuse, not the gate: a fresh envelope records.
        self._run([], self._envelope({**json.loads(Path(envelope).read_text()), "call": 2}), False)
        self.assertTrue(self._stored()["cross_family_required"])
        self.assertEqual(len(self._stored()["pass_history"]), 2)

    def test_a_fresh_envelope_on_the_second_pass_records(self) -> None:
        self._record(False)
        self.commit("scripts/other.py")
        self.plan()
        fresh = self._envelope({**json.loads(Path(self._ok_envelope()).read_text()), "call": 2})
        self._run([ANCHORED, self.XF], fresh, False)
        passes = self._stored()["pass_history"]
        self.assertEqual(len(passes), 2)
        self.assertNotEqual(passes[0]["cross_family_envelope_sha256"],
                            passes[1]["cross_family_envelope_sha256"])

    def test_gate_hint_names_the_unrequired_form(self) -> None:
        self.commit("scripts/tool.py")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            preclose.gate(_Args(repo="vitalharmony/hrse", issue=1208,
                                findings=self.findings_file([ANCHORED]),
                                cross_family=False, base="base", head="HEAD"))
        self.assertIn("record it with --envelope <path> instead (run though not required)",
                      buffer.getvalue())


class CrossFamilyRanReaderTests(unittest.TestCase):
    """harmonic-forge#1641 sticky-wicket PATCH: both surviving findings (pass-1
    S1, pass-2 S2) were a reader of `cross_family_ran` that did not also read
    `cross_family_unrequired`, so counted a call run on a not-triggered gate as
    the required one. Every non-test function naming `cross_family_ran` must
    also name `cross_family_unrequired`, or be allowlisted here with a reason."""

    #: (repo-relative path, function) -> why it may name only cross_family_ran.
    ALLOWLIST = {
        ("tools/gh/preclose_check.py", "emit_pass"):
            "telemetry attribute name only; its value comes from pass_cost_view, which reads "
            "the unrequired mark, and no reader consumes the event (sticky-wicket verdict, item 2)",
    }

    @staticmethod
    def _names(node) -> set:
        import ast  # noqa: PLC0415
        return {sub.value for sub in ast.walk(node)
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str)}

    def _sites(self) -> dict:
        import ast  # noqa: PLC0415
        repo = ROOT.parent.parent
        listed = subprocess.run(("git", "-C", str(repo), "ls-files", "*.py"), check=True,
                                capture_output=True, text=True).stdout.split()
        sites = {}
        for rel in listed:
            if Path(rel).name.startswith("test_") or not (repo / rel).is_file():
                continue
            text = (repo / rel).read_text(encoding="utf-8", errors="replace")
            if "cross_family_ran" not in text:
                continue
            tree = ast.parse(text)
            functions = [node for node in ast.walk(tree)
                         if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
            for function in functions:
                if "cross_family_ran" not in self._names(function):
                    continue
                # The innermost function naming it is the reader.
                if any(other is not function and "cross_family_ran" in self._names(other)
                       for other in ast.walk(function)
                       if isinstance(other, (ast.FunctionDef, ast.AsyncFunctionDef))):
                    continue
                sites[(rel, function.name)] = "cross_family_unrequired" in self._names(function)
            module_level = [node for node in tree.body
                            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                                     ast.ClassDef))
                            and "cross_family_ran" in self._names(node)]
            if module_level:
                sites[(rel, "<module>")] = False
        return sites

    def test_every_reader_also_reads_the_unrequired_mark(self) -> None:
        sites = self._sites()
        self.assertIn(("tools/gh/imc_waiver.py", "_under_waiver"), sites)
        self.assertIn(("tools/gh/preclose_passes.py", "pass_cost_view"), sites)
        missing = sorted(site for site, reads in sites.items()
                         if not reads and site not in self.ALLOWLIST)
        self.assertEqual(missing, [], "a reader of cross_family_ran must also read "
                         "cross_family_unrequired, or be allowlisted with a reason")

    def test_the_allowlist_names_only_live_sites(self) -> None:
        sites = self._sites()
        self.assertEqual(sorted(set(self.ALLOWLIST) - set(sites)), [])


class OwnModelCallSiteTests(unittest.TestCase):
    """harmonic-forge#848 preclose finding 5: `--own-model` reaches
    `compute_provenance` from both entry points, not just from the helper."""

    def setUp(self) -> None:
        no_record(self)

    class _Stop(Exception):
        pass

    def _capture(self) -> MagicMock:
        return MagicMock(side_effect=self._Stop)

    def test_complete_forwards_own_model(self) -> None:
        fake = self._capture()
        args = argparse.Namespace(repo="vitalharmony/harmonic-forge", issue=848, findings="f.json",
                                  base="origin/main", head="HEAD", force=False, envelope=None,
                                  not_triggered=True, own_model="gpt-6-sol",
                                  panel_tokens="1", panel_ms="1", threat_model="good-faith")
        # receipt_lock is stubbed: the real one flocks the shared per-issue
        # lock, which a concurrent kill-check run on this issue holds.
        with patch.object(preclose, "require_writable"), \
             patch.object(preclose, "receipt_lock", return_value=contextlib.nullcontext()), \
             patch.object(preclose, "registered_repo", return_value=args.repo), \
             patch.object(preclose, "_require_origin"), \
             patch.object(preclose, "_resolve_head", return_value="a" * 40), \
             patch.object(preclose, "_require_branch_head"), \
             patch.object(preclose, "find_receipt", return_value=None), \
             patch.object(preclose, "local_change_identity", return_value={"head_sha": "a" * 40}), \
             patch.object(preclose, "check_pass_cap"), \
             patch.object(preclose, "load_findings", return_value=[]), \
             patch.object(preclose, "require_mechanisms"), \
             patch.object(preclose, "gate_decision", return_value=(False, "", 0, None)), \
             patch.object(preclose, "compute_provenance", fake), \
             self.assertRaises(self._Stop):
            preclose.complete(args)
        self.assertEqual(fake.call_args.args[2], "gpt-6-sol")

    def test_post_verdict_forwards_own_model(self) -> None:
        fake = self._capture()
        args = argparse.Namespace(repo="vitalharmony/harmonic-forge", issue=848, base="b",
                                  head="HEAD", main="origin/main", envelope="e.jsonl",
                                  own_model="claude-opus-5-5")
        passes = preclose.preclose_passes
        with patch.object(preclose, "require_writable"), \
             patch.object(preclose, "receipt_lock", return_value=contextlib.nullcontext()), \
             patch.object(preclose, "registered_repo", return_value=args.repo), \
             patch.object(preclose, "_require_repo_and_head", return_value="a" * 40), \
             patch.object(preclose, "run", return_value=MagicMock(stdout="b" * 40)), \
             patch.object(preclose, "_require_branch_head"), \
             patch.object(preclose, "find_receipt", return_value={}), \
             patch.object(passes, "current", return_value=[{}] * passes.MAX_PASSES), \
             patch.object(passes, "cap_message", return_value=passes.STICKY_WICKET), \
             patch.object(passes, "reviewed_head", return_value="b" * 40), \
             patch.object(passes, "ancestry_refusal", return_value=None), \
             patch.object(passes, "accepts_entry", return_value=True), \
             patch.object(preclose, "local_patch_id", return_value="p"), \
             patch.object(preclose, "require_recorded_envelope"), \
             patch.object(preclose, "require_bound_envelope", return_value=(None, False)), \
             patch.object(preclose, "envelope_digest", return_value="0" * 64), \
             patch.object(preclose, "compute_provenance", fake), \
             self.assertRaises(self._Stop):
            preclose.post_verdict(args)
        self.assertEqual(fake.call_args.args[2], "claude-opus-5-5")


class BoundEnvelopeTests(unittest.TestCase):
    """harmonic-forge#1699 AC3-AC5: an envelope is bound to its head, issue and pass."""

    HEAD = "a" * 40
    OTHER = "b" * 40
    REPO = "vitalharmony/harmonic-forge"
    CALL = "11111111-1111-4111-8111-111111111111"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._n = 0

    def envelope(self, *, head=HEAD, issue=None, called_at="2026-12-01T10:00:00Z",
                 call_id=CALL, binding=True, trailing="") -> str:
        self._n += 1
        path = Path(self.tmp.name) / f"env{self._n}.json"
        body = {"status": "ok", "family": "codex"}
        if binding:
            body["binding"] = {"head_sha": head, "cwd": "/w", "issue": issue,
                               "called_at": called_at, "call_id": call_id}
        path.write_text(json.dumps(body) + trailing)
        return str(path)

    @staticmethod
    def receipt(*passes, check=None) -> dict:
        prior = {"pass_history": list(passes)}
        if check:
            prior["post_verdict_check"] = check
        return prior

    def bound_and_carve(self, path, prior=None, **kw) -> tuple[str, bool]:
        return preclose.require_bound_envelope(path, self.REPO, 1699, kw.pop("head", self.HEAD),
                                               prior, **kw)

    def bound(self, path, prior=None, **kw) -> str:
        return self.bound_and_carve(path, prior, **kw)[0]

    def refused(self, path, prior=None, **kw) -> str:
        with self.assertRaises(SystemExit) as caught:
            self.bound(path, prior, **kw)
        return str(caught.exception)

    def test_a_bound_envelope_returns_its_call_id(self):
        self.assertEqual(self.bound(self.envelope()), self.CALL)

    def test_an_unstamped_envelope_is_refused_naming_the_issue(self):
        text = self.refused(self.envelope(binding=False))
        self.assertIn("no `binding`", text)
        self.assertIn("harmonic-forge#1699", text)

    def test_another_head_is_refused(self):
        text = self.refused(self.envelope(head=self.OTHER))
        self.assertIn(self.OTHER[:12], text)
        self.assertIn(self.HEAD[:12], text)

    def test_another_issue_is_refused_and_a_null_or_same_issue_passes(self):
        self.assertIn("F999", self.refused(self.envelope(issue="F999")))
        for issue in (None, "F1699", "vitalharmony/harmonic-forge#1699",
                      "VitalHarmony/Harmonic-Forge#1699"):
            with self.subTest(issue=issue):
                self.bound(self.envelope(issue=issue))

    def test_a_call_before_the_newest_pass_or_undated_is_refused(self):
        prior = self.receipt({"sha": self.OTHER, "completed_at": "2026-12-01T10:00:01Z"})
        self.assertIn("before the newest recorded pass",
                      self.refused(self.envelope(called_at="2026-12-01T10:00:00Z"), prior))
        self.assertIn("missing or unparsable", self.refused(self.envelope(called_at="yesterday")))
        self.bound(self.envelope(called_at="2026-12-01T10:00:01Z"), prior)

    def test_a_recorded_call_id_is_refused(self):
        prior = self.receipt({"sha": self.OTHER, "completed_at": "2026-12-01T09:00:00Z",
                              "cross_family_call_id": self.CALL})
        self.assertIn("already recorded", self.refused(self.envelope(), prior))
        self.assertIn("already recorded", self.refused(self.envelope(), prior, force=True))

    def test_two_failed_calls_at_one_head_each_record(self):
        """AC5 (#1641 survivor 3): identical records, distinct call ids."""
        self.bound(self.envelope(call_id="22222222-2222-4222-8222-222222222222"))
        prior = self.receipt({"sha": self.OTHER, "completed_at": "2026-12-01T09:00:00Z",
                              "cross_family_call_id": "22222222-2222-4222-8222-222222222222"})
        self.bound(self.envelope(call_id="33333333-3333-4333-8333-333333333333"), prior)

    def test_forced_complete_reuses_the_post_verdict_check_envelope_at_its_head(self):
        """AC5: the sticky-wicket PATCH path."""
        prior = self.receipt({"sha": self.OTHER, "completed_at": "2026-12-01T09:00:00Z"},
                             check={"head_sha": self.HEAD, "call_id": self.CALL})
        self.assertEqual(self.bound(self.envelope(), prior, force=True), self.CALL)
        self.assertIn("already recorded", self.refused(self.envelope(), prior))
        self.assertIn("already recorded", self.refused(self.envelope(), prior, post_verdict=True))

    def test_forced_re_record_at_an_already_forced_head(self):
        """AC5: the plain FORCE re-record, same envelope, a finding dismissed."""
        prior = self.receipt({"sha": self.HEAD, "completed_at": "2026-12-01T10:05:00Z",
                              "cross_family_call_id": self.CALL})
        self.bound(self.envelope(), prior, force=True)
        # Without --force the same envelope is refused (here by the call-time check).
        self.assertIn("Nothing recorded", self.refused(self.envelope(), prior))

    def test_the_carve_out_needs_the_recording_entry_at_this_head(self):
        prior = self.receipt({"sha": self.OTHER, "completed_at": "2026-12-01T09:00:00Z",
                              "cross_family_call_id": self.CALL})
        self.assertIn("already recorded", self.refused(self.envelope(), prior, force=True))

    def test_without_force_a_same_head_call_id_is_refused(self):
        """Carve-out scope: only --force reuses a call id recorded at this head."""
        prior = self.receipt({"sha": self.HEAD, "completed_at": "2026-12-01T09:00:00Z",
                              "cross_family_call_id": self.CALL})
        self.assertIn("already recorded", self.refused(self.envelope(), prior))

    def test_post_verdict_compares_against_pass_two(self):
        prior = self.receipt({"sha": self.OTHER, "completed_at": "2026-12-01T09:00:00Z"},
                             {"sha": self.OTHER, "completed_at": "2026-12-01T11:00:00Z"})
        self.assertIn("before the newest recorded pass",
                      self.refused(self.envelope(), prior, post_verdict=True))

    def test_the_digest_is_canonical(self):
        """AC4 (#1641 survivor 1): whitespace never changes the recorded digest."""
        body = {"b": 1, "a": {"y": 2, "x": [1, 2]}}
        compact = Path(self.tmp.name) / "c.json"
        compact.write_text(json.dumps(body))
        loose = Path(self.tmp.name) / "l.json"
        loose.write_text(json.dumps(body, indent=4) + "\n\n")
        self.assertEqual(preclose.envelope_digest(str(compact)), preclose.envelope_digest(str(loose)))
        other = Path(self.tmp.name) / "o.json"
        other.write_text(json.dumps({**body, "b": 2}))
        self.assertNotEqual(preclose.envelope_digest(str(compact)),
                            preclose.envelope_digest(str(other)))

    def test_a_trailing_newline_copy_of_pass_one_is_refused_at_pass_two(self):
        """AC5 (#1641 survivor 1): the copy is the same call, so its call id is recorded."""
        prior = self.receipt({"sha": self.OTHER, "completed_at": "2026-12-01T09:00:00Z",
                              "cross_family_call_id": self.CALL})
        self.assertIn("already recorded", self.refused(self.envelope(trailing="\n"), prior))

    def test_post_verdict_fields_records_the_call_id(self):
        fields = preclose.preclose_passes.post_verdict_fields(
            {}, "b" * 40, self.HEAD, "p", "label", 0, call_id="cid")
        self.assertEqual(fields["post_verdict_check"]["call_id"], "cid")

    def two_records(self, second: dict) -> str:
        """A `--families 3` envelope: a bound first record, then `second`."""
        self._n += 1
        path = Path(self.tmp.name) / f"env{self._n}.json"
        first = {"status": "ok", "family": "codex",
                 "binding": {"head_sha": self.HEAD, "cwd": "/w", "issue": None,
                             "called_at": "2026-12-01T10:00:00Z", "call_id": self.CALL}}
        path.write_text(json.dumps(first) + "\n" + json.dumps(second) + "\n")
        return str(path)

    def test_every_record_of_a_two_record_envelope_is_checked(self):
        """AC3 "any record" (#1699 pass 1): the second record is checked too."""
        good = {"head_sha": self.HEAD, "cwd": "/w", "issue": None,
                "called_at": "2026-12-01T10:00:00Z", "call_id": self.CALL}
        self.assertEqual(self.bound(self.two_records({"status": "ok", "binding": good})), self.CALL)
        text = self.refused(self.two_records({"status": "ok"}))
        self.assertIn("record 2 of the envelope carries no `binding`", text)
        text = self.refused(self.two_records({"status": "ok",
                                              "binding": {**good, "head_sha": self.OTHER}}))
        self.assertIn("record 2 of the envelope was made at head", text)
        self.assertIn(self.OTHER[:12], text)

    def test_a_null_or_missing_call_id_is_refused(self):
        """#1699 pass 1: an unidentified call would escape the reuse check (e)."""
        for call_id in (None, "", "  "):
            with self.subTest(call_id=call_id):
                self.assertIn("no `binding.call_id`", self.refused(self.envelope(call_id=call_id)))
        path = Path(self.envelope())
        body = json.loads(path.read_text())
        del body["binding"]["call_id"]
        path.write_text(json.dumps(body))
        self.assertIn("no `binding.call_id`", self.refused(str(path)))

    def test_a_call_in_the_same_second_as_the_newest_pass_is_accepted(self):
        """#1699 pass 1: AC3(d) refuses a call *earlier than* the newest pass;
        whole-second stamps cannot show a same-second call is earlier."""
        prior = self.receipt({"sha": self.OTHER, "completed_at": "2026-12-01T10:00:00Z"})
        self.assertEqual(self.bound(self.envelope(called_at="2026-12-01T10:00:00Z"), prior),
                         self.CALL)
        self.assertIn("before the newest recorded pass",
                      self.refused(self.envelope(called_at="2026-12-01T09:59:59Z"), prior))

    def test_leading_zeros_in_the_issue_number_still_name_this_issue(self):
        """#1699 pass 1: the number is compared as an integer."""
        for issue in ("F001699", "vitalharmony/harmonic-forge#001699", "f01699"):
            with self.subTest(issue=issue):
                self.bound(self.envelope(issue=issue))
        self.assertIn("F0016990", self.refused(self.envelope(issue="F0016990")))

    def test_a_superseded_post_verdict_call_is_refused(self):
        """#1699 pass 1: a second --post-verdict keeps the first call's id."""
        first_id, second_id = self.CALL, "55555555-5555-4555-8555-555555555555"
        passes = preclose.preclose_passes
        after_one = passes.post_verdict_fields({}, "b" * 40, self.HEAD, "p", "l", 1,
                                               call_id=first_id)
        after_two = passes.post_verdict_fields(after_one, "b" * 40, self.HEAD, "p", "l", 0,
                                               call_id=second_id)
        check = after_two["post_verdict_check"]
        self.assertEqual(check["call_id"], second_id)
        self.assertEqual(check["superseded_call_ids"], [first_id])
        after_three = passes.post_verdict_fields(after_two, "b" * 40, self.HEAD, "p", "l", 0,
                                                 call_id="66666666-6666-4666-8666-666666666666")
        self.assertEqual(after_three["post_verdict_check"]["superseded_call_ids"],
                         [first_id, second_id])
        # The superseded call, reformatted, is refused on both commands, even
        # forced at the check's own head; the current call keeps its carve-out.
        reformatted = self.envelope(call_id=first_id, trailing="\n\n")
        for kw in ({}, {"post_verdict": True}, {"force": True}):
            with self.subTest(**kw):
                self.assertIn("already recorded", self.refused(reformatted, after_two, **kw))
        self.assertEqual(self.bound(self.envelope(call_id=second_id), after_two, force=True),
                         second_id)

    def test_the_digest_check_is_skipped_only_by_the_carve_out(self):
        """#1699 pass 2: #1641's digest check reads the one carve-out decision
        `require_bound_envelope` returns, never a head of its own."""
        prior = self.receipt({"sha": self.HEAD, "cross_family_envelope_sha256": "d" * 64},
                             {"sha": self.OTHER, "cross_family_envelope_sha256": "e" * 64})
        preclose.refuse_reused_envelope(prior, "d" * 64, skip=True)
        preclose.refuse_reused_envelope(prior, "f" * 64)
        for digest in ("d" * 64, "e" * 64):
            with self.subTest(digest=digest[:1]), self.assertRaises(SystemExit):
                preclose.refuse_reused_envelope(prior, digest)

    def test_the_carve_out_is_decided_by_the_submitted_call_id(self):
        """#1699 pass 2: only a call id recorded at this head, not superseded,
        under --complete --force, carves out; a fresh id meets the full history."""
        prior = self.receipt({"sha": self.HEAD, "completed_at": "2026-12-01T10:05:00Z",
                              "cross_family_call_id": self.CALL})
        self.assertEqual(self.bound_and_carve(self.envelope(), prior, force=True),
                         (self.CALL, True))
        fresh = self.envelope(call_id="77777777-7777-4777-8777-777777777777")
        self.assertIn("before the newest recorded pass", self.refused(fresh, prior, force=True))
        later = self.envelope(call_id="77777777-7777-4777-8777-777777777777",
                              called_at="2026-12-01T10:05:00Z")
        self.assertEqual(self.bound_and_carve(later, prior, force=True)[1], False)


class BranchHeadGuard(ScratchRepo):
    """harmonic-forge#1646: --complete and --post-verdict refuse a head with no
    diff against the base (F1532's pass 1 was recorded from the main
    checkout), and --complete refuses a head the plan did not target."""

    def setUp(self) -> None:
        super().setUp()
        # `base` two commits deep, so it has an ancestor that is not itself.
        self.commit("docs/second.md")
        git("branch", "-f", "base", "HEAD", cwd=self.repo)

    def sha(self, ref: str) -> str:
        return subprocess.run(("git", "rev-parse", ref), cwd=self.repo, check=True,
                              capture_output=True, text=True).stdout.strip()

    def receipt_bytes(self) -> bytes | None:
        path = preclose.receipt_path("vitalharmony/hrse", 1208)
        return path.read_bytes() if path.exists() else None

    def grant_bytes(self) -> bytes:
        return (Path(os.environ["HOME"]) / ".claude" / "state" / "force" / "H1208.json").read_bytes()

    def test_complete_at_the_base_or_an_ancestor_is_refused_and_records_nothing(self) -> None:
        # TC1 (AC1): a planned branch receipt exists; --complete then runs at
        # the base and at an ancestor of it, as from the main checkout.
        self.commit("scripts/tool.py")
        self.plan()
        before = self.receipt_bytes()
        self.assertIsNotNone(before)
        for ref in ("base", "base~1"):
            for force in (False, True):
                with self.subTest(ref=ref, force=force):
                    head = self.sha(ref)
                    git("checkout", "-q", "--detach", head, cwd=self.repo)
                    grant = None
                    if force:
                        self.grant_force()
                        grant = self.grant_bytes()
                    with mock.patch.object(preclose, "reserve_force_grant",
                                           wraps=preclose.reserve_force_grant) as reserve, \
                            self.assertRaises(SystemExit) as refused:
                        self.complete(force=force)
                    text = str(refused.exception)
                    self.assertIn(f"--complete: the head {head[:12]} has no diff against base", text)
                    self.assertIn("wrong checkout", text)
                    self.assertIn("Nothing recorded", text)
                    self.assertEqual(self.receipt_bytes(), before)
                    reserve.assert_not_called()
                    if force:
                        self.assertEqual(self.grant_bytes(), grant)

    def test_complete_with_no_prior_receipt_at_the_base_is_refused(self) -> None:
        # Design Alternative 2: the ancestor check needs no prior state.
        with self.assertRaises(SystemExit) as refused:
            self.complete()
        self.assertIn("has no diff against base", str(refused.exception))
        self.assertIsNone(self.receipt_bytes())

    def test_a_branch_head_passes_the_guard(self) -> None:
        self.commit("scripts/tool.py")
        self.assertIsNone(preclose._require_branch_head(self.sha("HEAD"), "base", "--complete"))

    def test_an_unanswerable_comparison_fails_closed(self) -> None:
        # TC5 (AC1, fail-closed): an unresolvable base, and git not running.
        self.commit("scripts/tool.py")
        head = self.sha("HEAD")
        with self.assertRaises(SystemExit) as refused:
            preclose._require_branch_head(head, "no-such-ref", "--complete")
        self.assertIn("cannot tell whether", str(refused.exception))
        with mock.patch.object(preclose.subprocess, "run", side_effect=OSError("no git")), \
                self.assertRaises(SystemExit) as refused:
            preclose._require_branch_head(head, "base", "--complete")
        self.assertIn("cannot tell whether", str(refused.exception))
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), self.assertRaises(SystemExit) as refused:
            preclose.complete(_Args(repo="vitalharmony/hrse", issue=1208, base="no-such-ref",
                                    head="HEAD", findings=self.findings_file([]), envelope=None,
                                    not_triggered=True, cross_family=False, force=False))
        self.assertIn("cannot tell whether", str(refused.exception))
        self.assertIsNone(self.receipt_bytes())

    def test_complete_at_a_head_the_plan_did_not_target_is_refused(self) -> None:
        # TC3 (AC3): plan at B, complete at C (a later branch commit).
        self.commit("scripts/tool.py")
        planned = self.sha("HEAD")
        self.plan()
        self.commit("scripts/other.py")
        resolved = self.sha("HEAD")
        before = self.receipt_bytes()
        with self.assertRaises(SystemExit) as refused:
            self.complete()
        text = str(refused.exception)
        self.assertIn(f"the plan targeted {planned[:12]} but --complete resolved {resolved[:12]}", text)
        self.assertIn("run kill checks at this head first", text)
        self.assertEqual(self.receipt_bytes(), before)
        # The plan's own target still records.
        git("checkout", "-q", "--detach", planned, cwd=self.repo)
        self.assertIn("recorded pass 1", self.complete())
        self.assertEqual(preclose.preclose_passes.reviewed_head(
            preclose.find_receipt("vitalharmony/hrse", 1208)), planned)

    def test_a_clean_rebase_of_the_planned_head_is_still_refused(self) -> None:
        # TC3 hard case (a): same change identity, different commit. Design
        # Alternative 3 (accept by identity) is rejected.
        self.commit("scripts/tool.py")
        planned = self.sha("HEAD")
        self.plan()
        git("commit", "-q", "--amend", "-m", "replayed", cwd=self.repo)
        replay = self.sha("HEAD")
        self.assertNotEqual(replay, planned)
        old = preclose.local_change_identity("base", planned)
        new = preclose.local_change_identity("base", replay)
        self.assertEqual((old["merge_base_sha"], old["tree"]), (new["merge_base_sha"], new["tree"]))
        with self.assertRaises(SystemExit) as refused:
            self.complete()
        self.assertIn(f"the plan targeted {planned[:12]}", str(refused.exception))

    def test_a_completed_receipt_at_another_head_does_not_fire_the_plan_check(self) -> None:
        # TC3 hard case (b): pass 2 without a re-plan reads a complete receipt.
        self.commit("scripts/tool.py")
        self.plan()
        self.complete()
        self.commit("scripts/other.py")
        try:
            self.complete()
        except SystemExit as exc:
            self.assertNotIn("the plan targeted", str(exc))

    # harmonic-forge#1711 AC1: a findings file older than the pass's --plan.

    def planned_at(self) -> str:
        return json.loads(self.receipt_bytes())["planned_at"]

    def complete_with(self, path: str) -> str:
        return self.complete(findings_path=path)

    def rewrite_receipt(self, **changes) -> None:
        path = preclose.receipt_path("vitalharmony/hrse", 1208)
        receipt = json.loads(path.read_text())
        for key, value in changes.items():
            if value is None:
                receipt.pop(key, None)
            else:
                receipt[key] = value
        path.write_text(json.dumps(receipt))

    def test_1711_record_622_shape_stale_findings_are_refused_and_record_nothing(self) -> None:
        # A previous pass's findings file left in place (the refused compound
        # write never rewrote it), then --complete after this pass's --plan.
        self.commit("scripts/tool.py")
        stale = self.findings_file([{"anchor": "a.py:1", "scenario": "s", "mechanism": "m"}])
        old = time.time() - 60
        os.utime(stale, (old, old))
        self.plan()
        before = self.receipt_bytes()
        with self.assertRaises(SystemExit) as refused:
            self.complete_with(stale)
        text = str(refused.exception)
        self.assertIn(stale, text)
        self.assertIn("before this pass's --plan", text)
        # harmonic-forge#1951: the refusal shows the plan time in the operator's zone.
        self.assertIn(preclose.local_time(self.planned_at()), text)
        self.assertNotIn(self.planned_at(), text)
        self.assertIn("Nothing recorded", text)
        self.assertEqual(self.receipt_bytes(), before)

    def test_1711_findings_written_after_the_plan_record(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        fresh = self.findings_file([])
        later = datetime.fromisoformat(self.planned_at()).timestamp() + 1
        os.utime(fresh, (later, later))
        self.assertIn("recorded pass 1", self.complete_with(fresh))

    def test_1711_same_head_replan_keeps_the_first_plan_time(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        first = self.planned_at()
        between = self.findings_file([])
        stamp = datetime.fromisoformat(first).timestamp() + 1
        os.utime(between, (stamp, stamp))
        time.sleep(0.01)
        self.plan()
        self.assertEqual(self.planned_at(), first)
        self.assertIn("recorded pass 1", self.complete_with(between))

    def test_1711_a_plan_at_another_head_writes_a_fresh_time(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        first = self.planned_at()
        self.commit("scripts/other.py")
        time.sleep(0.01)
        self.plan()
        self.assertNotEqual(self.planned_at(), first)
        self.assertGreater(datetime.fromisoformat(self.planned_at()),
                           datetime.fromisoformat(first))

    def test_1711_a_legacy_planned_receipt_has_no_staleness_check(self) -> None:
        self.commit("scripts/tool.py")
        stale = self.findings_file([])
        old = time.time() - 60
        os.utime(stale, (old, old))
        self.plan()
        self.rewrite_receipt(planned_at=None)
        self.assertNotIn("planned_at", json.loads(self.receipt_bytes()))
        self.assertIn("recorded pass 1", self.complete_with(stale))

    def rewrite_as_verdict_writers_do(self) -> None:
        """What --cluster-verdict and --post-verdict do to a planned receipt:
        keep its status and rebuild the rest from carried() (pass-1 cluster
        PATCH, mechanism A)."""
        prior = json.loads(self.receipt_bytes())
        preclose.write_receipt("vitalharmony/hrse", 1208, preclose.preclose_passes.reviewed_head(prior),
                               prior.get("refuters", 0), status=prior["status"],
                               extra=preclose.preclose_passes.carried(prior))

    def test_1711_a_verdict_rewrite_keeps_planned_at_so_stale_findings_stay_refused(self) -> None:
        self.commit("scripts/tool.py")
        stale = self.findings_file([{"anchor": "a.py:1", "scenario": "s", "mechanism": "m"}])
        old = time.time() - 60
        os.utime(stale, (old, old))
        self.plan()
        first = self.planned_at()
        self.rewrite_as_verdict_writers_do()
        self.assertEqual(self.planned_at(), first)
        with self.assertRaises(SystemExit) as refused:
            self.complete_with(stale)
        self.assertIn("before this pass's --plan", str(refused.exception))

    def test_1711_carried_keeps_planned_at_only_on_a_planned_receipt(self) -> None:
        carried = preclose.preclose_passes.carried
        stamp = "2026-12-01T00:00:00+00:00"
        self.assertEqual(carried({"status": "planned", "planned_at": stamp}).get("planned_at"), stamp)
        self.assertNotIn("planned_at", carried({"status": "complete", "planned_at": stamp}))
        self.assertNotIn("planned_at", carried({"status": "planned"}))

    def test_1711_a_legacy_replan_at_the_same_head_stays_legacy(self) -> None:
        """Pass-1 cluster PATCH, mechanism B: a pre-#1711 planned receipt re-planned
        at the same head gets no fresh time, so this pass's findings record."""
        self.commit("scripts/tool.py")
        self.plan()
        self.rewrite_receipt(planned_at=None)
        written = self.findings_file([])
        time.sleep(0.01)
        self.plan()
        self.assertNotIn("planned_at", json.loads(self.receipt_bytes()))
        self.assertIn("recorded pass 1", self.complete_with(written))

    def test_1711_an_unreadable_planned_at_is_refused_and_records_nothing(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        self.rewrite_receipt(planned_at="garbage")
        before = self.receipt_bytes()
        with self.assertRaises(SystemExit) as refused:
            self.complete_with(self.findings_file([]))
        text = str(refused.exception)
        self.assertIn("cannot read the plan's planned_at", text)
        self.assertIn("Nothing recorded", text)
        self.assertEqual(self.receipt_bytes(), before)

    def post_verdict_args(self) -> argparse.Namespace:
        return argparse.Namespace(repo="vitalharmony/hrse", issue=1208, base="HEAD", head="HEAD",
                                  main="base", envelope="e.jsonl", own_model="claude-opus-5-5",
                                  findings=None, allow_repo_mismatch=False)

    def test_post_verdict_at_the_base_is_refused_before_any_read_of_the_patch(self) -> None:
        # TC2 (AC2): --head equal to --main.
        git("checkout", "-q", "--detach", "base", cwd=self.repo)
        with mock.patch.object(preclose, "local_patch_id") as patch_id, \
                mock.patch.object(preclose, "require_recorded_envelope") as envelope, \
                mock.patch.object(preclose, "find_receipt") as found, \
                self.assertRaises(SystemExit) as refused:
            preclose.post_verdict(self.post_verdict_args())
        self.assertIn(f"--post-verdict: the head {self.sha('base')[:12]} has no diff against base",
                      str(refused.exception))
        patch_id.assert_not_called()
        envelope.assert_not_called()
        found.assert_not_called()
        self.assertIsNone(self.receipt_bytes())

    def test_post_verdict_at_a_branch_head_passes_the_guard(self) -> None:
        # Control for TC2: a branch head reaches the sticky-wicket check.
        self.commit("scripts/tool.py")
        with self.assertRaises(SystemExit) as refused:
            preclose.post_verdict(self.post_verdict_args())
        self.assertIn("sticky-wicket", str(refused.exception))


class OwnModelTests(unittest.TestCase):
    """harmonic-forge#848 AC8: the calling session's model reaches the label."""

    def test_compute_provenance_forwards_own_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tool = Path(tmp) / "prov.py"
            tool.write_text("import sys\nprint(' '.join(sys.argv[1:]))\n")
            with patch.object(preclose, "PROVENANCE_TOOL", tool):
                label = preclose.compute_provenance(None, True, "gpt-6-sol")
        self.assertIn("--own-model gpt-6-sol", label)

    def test_compute_provenance_omits_own_model_when_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tool = Path(tmp) / "prov.py"
            tool.write_text("import sys\nprint(' '.join(sys.argv[1:]) or 'x')\n")
            with patch.object(preclose, "PROVENANCE_TOOL", tool):
                label = preclose.compute_provenance(None, True)
        self.assertNotIn("--own-model", label)

    def test_not_triggered_without_own_model_is_a_parser_error(self) -> None:
        """Preclose finding 2: the label names the session's family on the
        not-triggered branch too, so --own-model is required there as well."""
        argv = ["preclose_check.py", "--repo", "vitalharmony/harmonic-forge", "--issue", "848",
                "--complete", "--findings", "/dev/null", "--not-triggered"]
        # complete() is stubbed so a parser that wrongly lets this through
        # fails fast here instead of running a real pass.
        with patch.object(sys, "argv", argv), \
             patch.object(preclose, "complete", return_value=0), \
             patch("sys.stderr", new_callable=io.StringIO) as err, \
             self.assertRaises(SystemExit) as done:
            preclose.main()
        self.assertEqual(done.exception.code, 2)
        self.assertIn("--own-model", err.getvalue())

    @staticmethod
    def _parses(command: str) -> int:
        """Feed a printed preclose_check.py command through main()'s own parser
        with every `<placeholder>` filled in; complete/post_verdict/cluster_verdict are stubbed,
        so the exit code is the parser's verdict alone."""
        import re as _re
        import shlex
        filled = _re.sub(r"<[^>]*>", "X", command)
        tokens = shlex.split(filled)
        argv = ["preclose_check.py"] + tokens[tokens.index(next(t for t in tokens
                                                                if t.endswith("preclose_check.py"))) + 1:]
        with patch.object(sys, "argv", argv), \
             patch.object(preclose, "complete", return_value=0), \
             patch.object(preclose, "post_verdict", return_value=0), \
             patch.object(preclose, "cluster_verdict", return_value=0), \
             patch.object(preclose, "envelope_duration_ms", return_value=1000), \
             patch.object(preclose._preflight, "require", return_value=None), \
             patch.object(preclose._preflight, "record"), \
             patch("sys.stderr", new_callable=io.StringIO), \
             patch("sys.stdout", new_callable=io.StringIO):
            try:
                preclose.main()
            except SystemExit as done:
                return done.code or 0
        return 0

    def test_gate_hint_carries_own_model(self) -> None:
        """Pass-2 survivor 5: the command --gate actually PRINTS must parse --
        captured from stdout, never read from the source text."""
        for required in (True, False):
            with self.subTest(required=required):
                out = io.StringIO()
                with patch.object(preclose, "require_writable"), \
                     patch.object(preclose, "registered_repo", return_value="vitalharmony/harmonic-forge"), \
                     patch.object(preclose, "gate_decision", return_value=(required, "why", 1, [])), \
                     patch("sys.stdout", out):
                    preclose.gate(_Args(repo="vitalharmony/harmonic-forge", issue=848,
                                        findings="f.json", cross_family=False))
                line = next(l for l in out.getvalue().splitlines() if "--complete" in l)
                self.assertIn("--own-model", line)
                self.assertEqual(self._parses(line), 0, line)

    def test_gate_hint_never_requires_a_typed_wall_clock(self) -> None:
        """harmonic-forge#1422 reforge pass 1: the required branch's printed
        command names no --cross-family-ms, and quotes a findings path with a space."""
        out = io.StringIO()
        with patch.object(preclose, "require_writable"), \
             patch.object(preclose, "registered_repo", return_value="vitalharmony/harmonic-forge"), \
             patch.object(preclose, "gate_decision", return_value=(True, "why", 1, [])), \
             patch("sys.stdout", out):
            preclose.gate(_Args(repo="vitalharmony/harmonic-forge", issue=1422,
                                findings="my findings.json", cross_family=False))
        line = next(l for l in out.getvalue().splitlines() if "--complete" in l)
        self.assertNotIn("--cross-family-ms", line)
        self.assertIn("'my findings.json'", line)
        self.assertEqual(self._parses(line), 0, line)

    def test_gate_hint_carries_threat_model(self) -> None:
        """harmonic-forge#1330 TC 1i: the printed --complete names the
        now-required --threat-model, and still parses as printed."""
        for required in (True, False):
            with self.subTest(required=required):
                out = io.StringIO()
                with patch.object(preclose, "require_writable"), \
                     patch.object(preclose, "registered_repo", return_value="vitalharmony/harmonic-forge"), \
                     patch.object(preclose, "gate_decision", return_value=(required, "why", 1, [])), \
                     patch("sys.stdout", out):
                    preclose.gate(_Args(repo="vitalharmony/harmonic-forge", issue=1330,
                                        findings="f.json", cross_family=False))
                line = next(l for l in out.getvalue().splitlines() if "--complete" in l)
                self.assertIn("--threat-model", line)
                self.assertEqual(self._parses(line), 0, line)

    def test_printed_hints_never_require_a_typed_wall_clock(self) -> None:
        """harmonic-forge#1422 half B: the measured duration is recorded; a
        printed command names --cross-family-ms only as the legacy fallback."""
        import preclose_passes
        text = preclose_passes.POST_VERDICT_REQUIRED.format(repo="o/r", issue=1)
        command = text[text.index("preclose_check.py --repo"):text.index(". It never")]
        self.assertNotIn("--cross-family-ms", command)
        self.assertIn("only for a legacy envelope", text)

    def test_an_explicit_null_duration_refuses_a_typed_wall_clock(self) -> None:
        """Reforge pass 1: a timed call that recorded null is not legacy."""
        import tempfile as _tf
        with _tf.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as handle:
            handle.write('{"status":"ok","duration_ms":null}\n')
        args = argparse.Namespace(envelope=handle.name, cross_family_ms=5000)
        with self.assertRaises(SystemExit) as raised:
            preclose.cross_family_ms(args)
        self.assertIn("clock step", str(raised.exception))
        self.assertTrue(preclose.envelope_unmeasured(handle.name))
        os.unlink(handle.name)

    @staticmethod
    def _envelope(text: str) -> str:
        import tempfile as _tf
        with _tf.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as handle:
            handle.write(text)
        return handle.name

    def test_cost_line_names_an_unmeasured_cross_family_call(self) -> None:
        """Sticky PATCH #1: a ran or fell-back call with no wall-clock prints
        that, never a TypeError on None."""
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                cost = {"cost_unavailable": "r", "cross_family_ran": True,
                        "cross_family_fallback": fallback, "raised": 1, "dismissed": 0}
                line = preclose.cost_line(cost)
                self.assertIn("wall-clock not measured", line)

    def test_cost_line_never_formats_a_non_integer(self) -> None:
        """Post-verdict survivor 2: a string wall-clock and a pre-#889 entry
        with no panel usage are named, not formatted."""
        cases = (
            ({"cost_unavailable": "r", "cross_family_ran": True, "cross_family_ms": "1000",
              "raised": 0, "dismissed": 0}, "wall-clock not measured"),
            ({"cost_unavailable": "r", "cross_family_ran": True, "cross_family_fallback": True,
              "cross_family_ms": "1000", "raised": 0, "dismissed": 0}, "wall-clock not measured"),
            ({"raised": 0, "dismissed": 0}, "cost not recorded"),
        )
        for cost, expected in cases:
            with self.subTest(cost=cost):
                self.assertIn(expected, preclose.cost_line(cost))

    def test_readers_agree_when_the_last_duration_is_zero(self) -> None:
        """Post-verdict survivor 1: an earlier null then a final 0 is neither
        measured nor unmeasured-by-null; both readers say so."""
        path = self._envelope('{"duration_ms":null}\n{"status":"ok","duration_ms":0}\n')
        try:
            self.assertIsNone(preclose.envelope_duration_ms(path))
            self.assertFalse(preclose.envelope_unmeasured(path))
        finally:
            os.unlink(path)

    def test_last_record_wins_when_it_is_null(self) -> None:
        """Sticky PATCH #3: a valid duration then a null one is unmeasured,
        and envelope_duration_ms agrees with envelope_unmeasured."""
        path = self._envelope('{"duration_ms":5000}\n{"status":"ok","duration_ms":null}\n')
        try:
            self.assertIsNone(preclose.envelope_duration_ms(path))
            self.assertTrue(preclose.envelope_unmeasured(path))
        finally:
            os.unlink(path)

    def test_complete_records_no_wall_clock_for_a_null_envelope(self) -> None:
        """Sticky PATCH #4: --complete with a null-duration envelope and no
        typed wall-clock records the pass with no cross_family_ms. Fails if the
        `and not envelope_unmeasured(...)` clause in pass_cost is removed."""
        path = self._envelope('{"status":"ok","duration_ms":null}\n')
        try:
            args = argparse.Namespace(envelope=path, cross_family_ms=None, panel_tokens=None,
                                      panel_ms=None, cost_unavailable="no usage reported")
            cost = preclose.pass_cost(args)
            self.assertNotIn("cross_family_ms", cost)
        finally:
            os.unlink(path)

    def test_post_verdict_accepts_a_null_envelope_without_a_typed_wall_clock(self) -> None:
        """Sticky PATCH #5: main() --post-verdict's own argument check admits a
        null-duration envelope with no --cross-family-ms. Fails if its
        `and not envelope_unmeasured(...)` clause is removed."""
        path = self._envelope('{"status":"ok","duration_ms":null}\n')
        argv = ["preclose_check.py", "--repo", "vitalharmony/harmonic-forge", "--issue", "1422",
                "--post-verdict", "--base", "X", "--envelope", path, "--findings", "f.json",
                "--own-model", "m"]
        try:
            with patch.object(sys, "argv", argv), \
                 patch.object(preclose, "post_verdict", return_value=0), \
                 patch("sys.stderr", new_callable=io.StringIO) as err, \
                 patch("sys.stdout", new_callable=io.StringIO):
                try:
                    preclose.main()
                    code = 0
                except SystemExit as done:
                    code = done.code or 0
            self.assertEqual(code, 0, err.getvalue())
        finally:
            os.unlink(path)

    def test_post_verdict_hint_parses(self) -> None:
        """Pass-2 survivor 4: the sticky-wicket remediation command must run."""
        import preclose_passes
        text = preclose_passes.POST_VERDICT_REQUIRED.format(repo="vitalharmony/harmonic-forge", issue=848)
        # Parsed exactly as printed: the hint must name --repo and --issue itself.
        command = text[text.index("preclose_check.py --repo"):text.index(". It never")]
        self.assertEqual(self._parses("python3 " + command), 0, command)

    def test_every_command_hint_parses_as_printed(self) -> None:
        """harmonic-forge#852 preclose: every runnable hint, not only the one
        a test happened to cover, parses exactly as printed; and no other
        module-level string in preclose_passes carries a runnable command."""
        import preclose_passes
        for hint in preclose_passes.COMMAND_HINTS:
            text = hint.format(repo="vitalharmony/harmonic-forge", issue=848, mechanisms="m")
            start = text.index("preclose_check.py --")
            end = min(i for i in (text.find(" (", start), text.find(". ", start)) if i != -1)
            with self.subTest(hint=text[:60]):
                self.assertEqual(self._parses("python3 " + text[start:end]), 0, text[start:end])
        # Scope: module-level constants of preclose_passes only. An inline
        # f-string hint built elsewhere (e.g. preclose_check.py's own prints)
        # is not seen here; those are covered by their own printed-output
        # tests (test_gate_hint_carries_own_model). Known gap, not widened in #852.
        strays = [name for name, value in vars(preclose_passes).items()
                  if isinstance(value, str) and "preclose_check.py --" in value
                  and value not in preclose_passes.COMMAND_HINTS]
        self.assertEqual(strays, [])

    def test_envelope_without_own_model_is_a_parser_error(self) -> None:
        argv = ["preclose_check.py", "--repo", "vitalharmony/harmonic-forge", "--issue", "848",
                "--complete", "--findings", "/dev/null", "--envelope", "/dev/null"]
        with patch.object(sys, "argv", argv), \
             patch.object(preclose, "complete", return_value=0), \
             patch("sys.stderr", new_callable=io.StringIO) as err, \
             self.assertRaises(SystemExit) as done:
            preclose.main()
        self.assertEqual(done.exception.code, 2)
        self.assertIn("--own-model", err.getvalue())


RULING = "https://github.com/vitalharmony/hrse/issues/1208#issuecomment-1"
RESIDUALS_URL = "https://github.com/vitalharmony/hrse/issues/1208#issuecomment-2"


def residuals_body(entries: list) -> str:
    return ("## Ruled residuals \u2014 H1208\n\nRuled by the operator.\n\n```json\n"
            + json.dumps(entries) + "\n```\n")


RECORD = [{"id": "RR1", "path": "scripts/x.py", "mechanism": "re-parsing shell text",
           "ruling": RULING}]


class RuledResidualTests(ScratchRepo):
    """harmonic-forge#1836: a finding that cites a ruled residual by id, in that
    residual's file, is dismissed with the ruling's link; anything else stays
    a survivor."""

    def setUp(self) -> None:
        super().setUp()
        fetch = patch.object(preclose, "fetch_issue_comment",
                             return_value={"body": residuals_body(RECORD)})
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)

    def _stored(self) -> dict:
        return json.loads(next(preclose.receipt_dir().glob("*.json")).read_text())

    def _gate(self, findings: list) -> str:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            preclose.gate(_Args(repo="vitalharmony/hrse", issue=1208,
                                findings=self.findings_file(findings), cross_family=False,
                                base="base", head="HEAD", residuals_url=RESIDUALS_URL))
        return buffer.getvalue()

    def test_residual_match_is_dismissed_with_its_ruling(self) -> None:
        findings = [dict(ANCHORED, residual="RR1")]
        matched, unmatched = preclose.apply_residuals(findings, preclose.parse_residuals(
            residuals_body(RECORD)))
        self.assertEqual(unmatched, [])
        self.assertEqual(len(matched), 1)
        self.assertIn(RULING, findings[0]["dismissed"])
        self.assertEqual(preclose.surviving_findings(findings), [])
        # And end to end: the pass records no survivor.
        self.commit("scripts/tool.py")
        self.plan()
        self.complete([dict(ANCHORED, residual="RR1")], residuals_url=RESIDUALS_URL)
        self.assertEqual(self._stored()["pass_history"][-1]["surviving"], 0)
        self.assertEqual(self._stored()["pass_history"][-1]["residual_dismissed"], 1)

    def test_cross_family_residual_match_is_dismissed(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        finding = dict(ANCHORED, source="cross-family", threat="hostile-author", residual="RR1")
        out = self.complete([finding], threat_model="hostile-author", residuals_url=RESIDUALS_URL)
        entry = self._stored()["pass_history"][-1]
        self.assertEqual(entry["surviving"], 0)
        self.assertEqual(entry["hostile_blocking"], [])
        self.assertNotIn("hostile-author block", out)

    def test_residual_other_file_stays_a_survivor(self) -> None:
        findings = [dict(ANCHORED, anchor="scripts/y.py:3", residual="RR1")]
        matched, unmatched = preclose.apply_residuals(findings, RECORD)
        self.assertEqual(matched, [])
        self.assertEqual([why for _, why in unmatched], ["other file"])
        self.assertEqual(len(preclose.surviving_findings(findings)), 1)

    def test_residual_unknown_id_stays_a_survivor(self) -> None:
        findings = [dict(ANCHORED, residual="RR9")]
        matched, unmatched = preclose.apply_residuals(findings, RECORD)
        self.assertEqual(matched, [])
        self.assertEqual([why for _, why in unmatched], ["unknown id"])
        self.assertEqual(len(preclose.surviving_findings(findings)), 1)

    def test_uncited_lookalike_stays_a_survivor(self) -> None:
        # Same file, same mechanism text, no `residual`: it only resembles RR1.
        findings = [dict(ANCHORED, mechanism=RECORD[0]["mechanism"])]
        matched, unmatched = preclose.apply_residuals(findings, RECORD)
        self.assertEqual((matched, unmatched), ([], []))
        self.assertEqual(len(preclose.surviving_findings(findings)), 1)

    def test_malformed_anchor_citing_a_residual_is_not_dismissed(self) -> None:
        findings = [dict(ANCHORED, anchor="scripts/x.py:12, scripts/z.py:4", residual="RR1")]
        matched, _ = preclose.apply_residuals(findings, RECORD)
        self.assertEqual(matched, [])
        self.assertNotIn("dismissed", findings[0])
        # Sticky-wicket P1/P4: an anchor whose path is RR1's but that is not
        # one `file:line` token is not dismissed, and is listed as unmatched.
        findings = [dict(ANCHORED, anchor="scripts/x.py:L12", residual="RR1")]
        matched, unmatched = preclose.apply_residuals(findings, RECORD)
        self.assertEqual(matched, [])
        self.assertNotIn("dismissed", findings[0])
        self.assertEqual([why for _, why in unmatched], ["malformed anchor"])

    def test_residual_id_must_be_rr_form_and_a_string(self) -> None:
        """Sticky-wicket P5: a record id outside RR<n> refuses, and a non-string
        citation is never coerced into a match."""
        for bad in ("42", "rr1", "RR1a", "RR"):
            with self.subTest(bad), self.assertRaises(SystemExit) as refused:
                preclose.parse_residuals(residuals_body([dict(RECORD[0], id=bad)]))
            self.assertIn("is not RR<n>", str(refused.exception))
        record = [dict(RECORD[0], id="RR42")]
        findings = [dict(ANCHORED, residual=42), dict(ANCHORED, residual=["RR42"])]
        matched, unmatched = preclose.apply_residuals(findings, record)
        self.assertEqual(matched, [])
        self.assertEqual([why for _, why in unmatched], ["non-string id", "non-string id"])
        self.assertEqual(len(preclose.surviving_findings(findings)), 2)

    def test_residual_match_never_blocks_hostile_author(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        finding = dict(ANCHORED, threat="hostile-author", residual="RR1")
        out = self.complete([finding], threat_model="hostile-author", residuals_url=RESIDUALS_URL)
        self.assertEqual(self._stored()["pass_history"][-1]["hostile_blocking"], [])
        self.assertNotIn("hostile-author block", out)

    def test_complete_prints_residual_dismissed_lines(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        out = self.complete([dict(ANCHORED, residual="RR1")], residuals_url=RESIDUALS_URL)
        self.assertIn("residual-dismissed: 1", out)
        self.assertIn(f"scripts/x.py:12 \u2014 RR1 \u2014 {RULING}", out)

    def test_complete_prints_unmatched_residual_citations(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        out = self.complete([dict(ANCHORED, residual="RR9"),
                             dict(ANCHORED, anchor="scripts/y.py:3", residual="RR1")],
                            residuals_url=RESIDUALS_URL)
        self.assertIn("residual-dismissed: 0", out)
        self.assertIn("scripts/x.py:12 cites RR9: unknown id \u2014 counted as survivor", out)
        self.assertIn("scripts/y.py:3 cites RR1: other file \u2014 counted as survivor", out)
        self.assertEqual(self._stored()["pass_history"][-1]["surviving"], 2)

    def test_residual_cited_without_a_url_is_counted_and_warned(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        out = self.complete([dict(ANCHORED, residual="RR1")])
        self.assertIn("residual cited with no --residuals-url: scripts/x.py:12", out)
        self.assertEqual(self._stored()["pass_history"][-1]["surviving"], 1)
        self.fetch.assert_not_called()

    def test_parse_residuals_refuses_malformed_records(self) -> None:
        good = dict(RECORD[0])
        bodies = {
            "no heading": "```json\n" + json.dumps(RECORD) + "\n```\n",
            "wrong heading": "## Ruled verdicts\n```json\n" + json.dumps(RECORD) + "\n```\n",
            "no block": "## Ruled residuals \u2014 H1\n\nnone\n",
            "two blocks": residuals_body(RECORD) + "```json\n[]\n```\n",
            "bad json": "## Ruled residuals \u2014 H1\n```json\n[{\n```\n",
            "not a list": "## Ruled residuals \u2014 H1\n```json\n{}\n```\n",
            "entry not an object": residuals_body(["RR1"]),
            "missing field": residuals_body([{k: v for k, v in good.items() if k != "mechanism"}]),
            "empty field": residuals_body([dict(good, id="  ")]),
            "non-string field": residuals_body([dict(good, path=3)]),
            "ruling not github": residuals_body([dict(good, ruling="https://example.com/x")]),
            "duplicate id": residuals_body([good, dict(good, path="scripts/y.py")]),
        }
        for name, body in bodies.items():
            with self.subTest(name), self.assertRaises(SystemExit) as refused:
                preclose.parse_residuals(body)
            self.assertIn("--residuals-url", str(refused.exception))
        self.assertEqual(preclose.parse_residuals(residuals_body(RECORD)), RECORD)

    def test_parse_residuals_refuses_anchor_shaped_paths(self) -> None:
        for path in ("x.py:870", "./x.py", "/x.py"):
            with self.subTest(path), self.assertRaises(SystemExit) as refused:
                preclose.parse_residuals(residuals_body([dict(RECORD[0], path=path)]))
            self.assertIn("not a bare repo path", str(refused.exception))

    def test_gate_and_complete_agree_on_residual_only_panel(self) -> None:
        self.commit("scripts/tool.py")
        self.plan()
        findings = [dict(ANCHORED, residual="RR1")]
        out = self._gate(findings)
        self.assertIn("gate: REQUIRED", out)
        self.assertIn("surviving panel findings: 0", out)
        self.assertIn("residual-dismissed: 1", out)
        before = preclose.find_receipt("vitalharmony/hrse", 1208)
        with self.assertRaises(SystemExit):
            self.complete(findings, not_triggered=True, residuals_url=RESIDUALS_URL)
        self.assertEqual(preclose.find_receipt("vitalharmony/hrse", 1208), before)

    def test_gate_prints_complete_with_the_residuals_url(self) -> None:
        """Preclose pass 1 finding 3: the printed --complete counts what --gate
        counted, so it carries the same --residuals-url."""
        self.commit("scripts/tool.py")
        self.plan()
        out = self._gate([dict(ANCHORED, residual="RR1")])
        complete_line = next(line for line in out.splitlines() if "--complete" in line)
        self.assertIn(f"--residuals-url {shlex.quote(RESIDUALS_URL)}", complete_line)
        # Sticky-wicket P6: the non-default --base --gate ran with is carried;
        # the default --head is not.
        self.assertIn(" --base base", complete_line)
        self.assertNotIn("--head", complete_line)

    def test_comma_joined_anchor_naming_another_file_stays_a_survivor(self) -> None:
        """Preclose pass 1 finding 4: `_ANCHOR` takes the comma-joined anchor as
        one token; its path is not RR1's, so it is not dismissed."""
        findings = [dict(ANCHORED, anchor="scripts/x.py:12,scripts/y.py:4", residual="RR1")]
        matched, unmatched = preclose.apply_residuals(findings, RECORD)
        self.assertEqual(matched, [])
        self.assertEqual([why for _, why in unmatched], ["other file"])
        self.assertEqual(len(preclose.surviving_findings(findings)), 1)
        ranged = [dict(ANCHORED, anchor="scripts/x.py:12-14", residual="RR1")]
        self.assertEqual(len(preclose.apply_residuals(ranged, RECORD)[0]), 1)

    def test_parse_residuals_refuses_lookalike_heading_tilde_block_and_spaced_ruling(self) -> None:
        """Preclose pass 1 finding 5."""
        good = dict(RECORD[0])
        bodies = {
            "heading suffix": residuals_body(RECORD).replace(
                "## Ruled residuals \u2014 H1208", "## Ruled residualsXYZ"),
            "second block in tildes": residuals_body(RECORD) + "~~~json\n[]\n~~~\n",
            "ruling with spaces": residuals_body([dict(good, ruling=RULING + " and more")]),
            # Sticky-wicket P2: the whole heading line, not a prefix of it.
            "heading with trailing words": residuals_body(RECORD).replace(
                "## Ruled residuals \u2014 H1208", "## Ruled residuals \u2014 F1 (draft, not ruled)"),
            # Sticky-wicket P3: the pass-2 fence shapes.
            "json inside an outer text fence": residuals_body(RECORD).replace(
                "Ruled by the operator.\n", "Ruled by the operator.\n\n````text\n") + "````\n",
            "second json block under a longer fence":
                residuals_body(RECORD) + "````json\n[]\n````\n",
            "nested fence inside the json block": residuals_body(RECORD).replace(
                "```json\n", "```json\n```\n"),
            "indented stray fence": residuals_body(RECORD) + "   ~~~\n",
        }
        for name, body in bodies.items():
            with self.subTest(name):
                with self.assertRaises(SystemExit) as refused:
                    preclose.parse_residuals(body)
                self.assertIn("--residuals-url", str(refused.exception))
        tilde = residuals_body(RECORD).replace("```", "~~~")
        self.assertEqual(preclose.parse_residuals(tilde), RECORD)


class FetchIssueCommentTests(unittest.TestCase):
    """harmonic-forge#1836: the comment read factored out of --cluster-verdict
    keeps its refusals; the flag named in them is the caller's."""

    def _fetch(self, returncode: int = 0, stdout: str = "", url: str = RESIDUALS_URL,
               flag: str = "--residuals-url"):
        done = subprocess.CompletedProcess(("gh",), returncode, stdout, "")
        with patch.object(preclose, "run", return_value=done):
            return preclose.fetch_issue_comment("vitalharmony/hrse", 1208, url, flag)

    def test_refusals_name_the_flag(self) -> None:
        cases = (({"url": "https://example.com/nope"}, "--residuals-url must identify"),
                 ({"returncode": 1}, "cannot verify --residuals-url"),
                 ({"stdout": "not json"}, "invalid GitHub comment response"),
                 ({"stdout": "[]"}, "invalid GitHub comment response"),
                 ({"stdout": json.dumps({"issue_url": "https://api.github.com/repos/vitalharmony/hrse/issues/9"})},
                  "--residuals-url resolves to a different issue"))
        for kwargs, needle in cases:
            with self.subTest(needle), self.assertRaises(SystemExit) as refused:
                self._fetch(**kwargs)
            self.assertIn(needle, str(refused.exception))

    def test_returns_the_comment_of_this_issue(self) -> None:
        comment = {"issue_url": "https://api.github.com/repos/vitalharmony/hrse/issues/1208",
                   "body": "b"}
        self.assertEqual(self._fetch(stdout=json.dumps(comment)), comment)


if __name__ == "__main__":
    unittest.main()
