"""harmonic-forge#1880: `preclose_check.py --complete --dry-run` lists every
defect and records nothing, and a plain `--force-probe` names each finding that
would keep the merge gate closed."""
from __future__ import annotations

import argparse
import ast
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for extra in (HERE, ROOT / "hooks", ROOT / "precheck", ROOT / "lane"):
    sys.path.insert(0, str(extra))

from test_preclose_check import CROSS, FALLBACK, ScratchRepo, bound, git, preclose  # noqa: E402

preclose_passes = preclose.preclose_passes

REPO, ISSUE = "vitalharmony/hrse", 1208
OK_BODY = {"status": "ok", "label": CROSS, "report": {"assumptions": [{"verdict": "confirmed"}]},
           "family": "codex", "posture": "verify", "exit_code": 0, "caller_family": "claude",
           "target_family": "codex", "duration_ms": 5,
           "native": [{"type": "thread.started"},
                      {"type": "item.completed", "item": {"type": "agent_message"}}]}
SHA = "b" * 40


def finding(**over) -> dict:
    out = {"anchor": "tools/x.py:1", "scenario": "it breaks", "mechanism": "m",
           "repro_unavailable": "no harness", "threat": "good-faith"}
    out.update(over)
    return out


class DryRunBase(ScratchRepo):
    def setUp(self) -> None:
        super().setUp()
        self.commit("tools/x.py")
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.work = Path(self.scratch.name)
        env = patch.dict(os.environ, {"PRECHECK_GATE_DIR": str(self.work / "gate"),
                                      "CLAUDE_CODE_SESSION_ID": "dry-run-test"})
        env.start()
        self.addCleanup(env.stop)
        self._n = 0

    def head(self) -> str:
        return subprocess.run(("git", "rev-parse", "HEAD"), cwd=self.repo, check=True,
                              capture_output=True, text=True).stdout.strip()

    def file(self, content, name: str = "f.json") -> str:
        self._n += 1
        path = self.work / f"{self._n}-{name}"
        path.write_text(content if isinstance(content, str) else json.dumps(content))
        return str(path)

    def envelope(self, records=None, **over) -> str:
        if records is None:
            records = [bound({**OK_BODY, **over})]
        return self.file("\n".join(json.dumps(r) for r in records), "envelope.txt")

    def argv(self, *flags: str) -> list[str]:
        return ["--repo", REPO, "--issue", str(ISSUE), "--base", "base", *flags]

    def full(self, findings=None, *extra: str, envelope: str | None = None) -> list[str]:
        """Every input a clean completion needs."""
        return self.argv("--complete", "--own-model", "claude-opus-5", "--threat-model", "good-faith",
                         "--findings", self.file([] if findings is None else findings),
                         "--envelope", envelope or self.envelope(),
                         "--panel-tokens", "10", "--panel-ms", "10", *extra)

    def run_main(self, argv: list[str]) -> tuple[object, str]:
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", [str(preclose.__file__), *argv]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                preclose.main()
            except SystemExit as stop:
                code = stop.code
                extra = code if isinstance(code, str) else ""
                return code, " ".join((out.getvalue() + err.getvalue() + extra).split())
        return None, " ".join((out.getvalue() + err.getvalue()).split())

    def dry(self, argv: list[str]) -> tuple[object, str]:
        return self.run_main([*argv, "--dry-run"])

    def state_files(self) -> set[str]:
        """Every file under the scratch HOME and the precheck store, locks aside."""
        found = set()
        for base in (Path(os.environ["HOME"]), self.work / "gate"):
            found |= {str(p) for p in base.rglob("*") if p.is_file() and p.suffix != ".lock"}
        return found

    def receipt(self, **fields) -> None:
        directory = preclose.receipt_dir()
        directory.mkdir(parents=True, exist_ok=True)
        preclose.receipt_path(REPO, ISSUE).write_text(json.dumps(
            {"repo": REPO, "issue": ISSUE, **fields}))


class DryRunTests(DryRunBase):
    def defects(self, out: str) -> int:
        return out.count("preclose-check: dry-run: defect:")

    def test_every_defect_is_named_in_one_run_and_nothing_is_written(self) -> None:
        before = self.state_files()
        code, out = self.dry(self.argv("--complete"))
        self.assertEqual(code, 1, out)
        for text in ("need --own-model", "needs --findings", "needs --threat-model",
                     "exactly one of --envelope", "needs --panel-tokens and --panel-ms"):
            self.assertIn(text, out)
        self.assertEqual(self.defects(out), 5, out)
        self.assertIn("not checked: cross-family gate", out)
        self.assertEqual(self.state_files(), before)

    def test_two_bad_cost_flags_are_two_lines(self) -> None:
        argv = self.full()
        argv[argv.index("--panel-tokens") + 1] = "0"
        argv[argv.index("--panel-ms") + 1] = "abc"
        code, out = self.dry(argv)
        self.assertEqual((code, self.defects(out)), (1, 2), out)

    def test_a_clean_dry_run_writes_one_precheck_receipt_and_the_real_run_records(self) -> None:
        argv = self.full()
        before = self.state_files()
        code, out = self.dry(argv)
        self.assertEqual(code, 0, out)
        self.assertIn("dry-run: clean", out)
        new = self.state_files() - before
        self.assertEqual(len(new), 1, new)
        self.assertTrue(new.pop().startswith(str(self.work / "gate")))
        code, out = self.run_main(argv)
        self.assertEqual(code, 0, out)
        self.assertIn("recorded pass 1", out)

    def test_the_real_run_without_a_dry_run_is_refused(self) -> None:
        code, out = self.run_main(self.full())
        self.assertIn("no live precheck receipt", str(code))
        self.assertIsNone(preclose.find_receipt(REPO, ISSUE))

    def test_a_changed_findings_file_or_receipt_stales_the_precheck(self) -> None:
        argv = self.full()
        self.assertEqual(self.dry(argv)[0], 0)
        Path(argv[argv.index("--findings") + 1]).write_text("[ ]")
        self.assertIn("no live precheck receipt", str(self.run_main(argv)[0]))
        self.assertEqual(self.dry(argv)[0], 0)
        self.receipt(status="planned", refuters=1, reviewed_sha=self.head())
        self.assertIn("no live precheck receipt", str(self.run_main(argv)[0]))

    def test_entries_for_the_plans_target_are_not_reported_missing(self) -> None:
        target = self.head()
        anchor = "tools/x.py:1"
        self.receipt(status="planned", refuters=1, reviewed_sha=target, pass_history=[
            {"sha": target, "epoch": 0, "surviving": 1,
             "stop_rule_shadow": preclose_passes.shadow_error("x", "good-faith", [anchor])}])
        self.commit("tools/y.py")
        reverify = self.file([{"anchor": anchor, "unavailable": "why", "head": target}])
        _code, out = self.dry(self.full(None, "--reverify", reverify))
        self.assertIn("the plan targeted", out)
        self.assertNotIn("owed anchor", out)
        self.assertIn("not checked: pass cap", out)

    def owing_pass(self, anchor: str) -> str:
        """One completed pass that owes `anchor`, then a new head for pass two."""
        reviewed = self.head()
        self.receipt(status="complete", refuters=1, reviewed_sha=reviewed, pass_history=[
            {"sha": reviewed, "epoch": 0, "surviving": 1,
             "stop_rule_shadow": preclose_passes.shadow_error("x", "good-faith", [anchor])}])
        self.commit("tools/y.py")
        return self.head()

    def test_a_relative_reverify_is_read_from_the_callers_directory(self) -> None:
        anchor = "tools/x.py:1"
        head = self.owing_pass(anchor)
        self.assertIn("owed anchor", self.dry(self.full())[1].replace("anchor(s)", "anchor"))
        path = self.file([{"anchor": anchor, "unavailable": "why", "head": head}], "reverify.json")
        with patch.dict(os.environ, {"HF_CALLER_CWD": str(self.work)}):
            code, out = self.dry(self.full(None, "--reverify", Path(path).name))
        self.assertEqual(code, 0, out)

    def test_the_envelope_is_judged_at_the_plans_target_head(self) -> None:
        target = self.head()
        self.receipt(status="planned", refuters=1, reviewed_sha=target)
        self.commit("tools/y.py")
        envelope = self.envelope([bound(dict(OK_BODY), head=target)])
        _code, out = self.dry(self.full(envelope=envelope))
        self.assertIn("the plan targeted", out)
        self.assertNotIn("was made at head", out)

    def test_a_waiver_appearing_after_the_dry_run_stales_the_precheck(self) -> None:
        argv = self.full()
        with patch.object(preclose.imc_waiver, "waiver_receipt", return_value=None):
            self.assertEqual(self.dry(argv)[0], 0)
        with patch.object(preclose.imc_waiver, "waiver_receipt", return_value={"status": "recorded"}):
            code, _out = self.run_main(argv)
        self.assertIn("no live precheck receipt", str(code))

    def test_the_gate_hint_runs_the_dry_run_first(self) -> None:
        code, out = self.run_main(self.argv("--gate", "--findings", self.file([])))
        self.assertEqual(code, 0, out)
        commands = out.split('python3 "')[1:]
        self.assertEqual(["--dry-run" in c for c in commands], [True, False], out)
        self.assertTrue(all("--complete" in c for c in commands), out)

    def test_dry_run_is_a_usage_error_outside_an_unforced_complete(self) -> None:
        for flags in ((), ("--complete", "--force"), ("--gate", "--findings", "x"),
                      ("--complete", "--gate", "--findings", "x")):
            with self.subTest(flags=flags):
                code, out = self.dry(self.argv(*flags))
                self.assertEqual(code, 2)
                self.assertIn("--force-probe", out)


class ForceProbeBlockerTests(DryRunBase):
    ACCEPT = "would accept the forced call"

    def forced(self, findings: list, *extra: str) -> list[str]:
        self.receipt(status="complete", refuters=1, reviewed_sha=self.head(),
                     pass_history=[{"sha": self.head(), "epoch": 0, "surviving": 1}])
        argv = self.full(findings, "--force", *extra)
        argv[argv.index("good-faith")] = "hostile-author"
        return argv

    def stop_hook(self, out: str) -> str | None:
        import require_probed_operator_commands as stop  # noqa: PLC0415
        command = "python3 tools/gh/preclose_check.py --complete --force --force-probe"
        return stop.force_probe_problem(f"FORCE H{ISSUE}: record the reviewed head", [(command, out)])

    def test_a_plain_probe_with_a_blocker_refuses_and_writes_nothing(self) -> None:
        argv = self.forced([finding(threat="hostile-author")])
        before = self.state_files()
        code, out = self.run_main([*argv, "--force-probe"])
        self.assertIn("would still refuse this head", str(code))
        self.assertIn("blocks the merge: tools/x.py:1", out)
        self.assertNotIn(self.ACCEPT, out)
        self.assertEqual(self.state_files(), before)
        self.assertIsNotNone(self.stop_hook(out))

    def test_a_dismissed_blocker_is_accepted(self) -> None:
        argv = self.forced([finding(threat="hostile-author", dismissed="ruled out")])
        code, out = self.run_main([*argv, "--force-probe"])
        self.assertEqual(code, 0, out)
        self.assertIn(self.ACCEPT, out)
        self.assertIsNone(self.stop_hook(out))

    def test_a_mismatched_residual_citation_is_named_as_blocking(self) -> None:
        url = f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-1"
        record = [{"id": "RR1", "path": "other.py", "mechanism": "m", "ruling": "https://github.com/a/b"}]
        body = f"## Ruled residuals — H{ISSUE}\n```json\n{json.dumps(record)}\n```\n"
        argv = self.forced([finding(threat="hostile-author", residual="RR1")], "--residuals-url", url)
        with patch.object(preclose, "fetch_issue_comment", return_value={"body": body}):
            _code, out = self.run_main([*argv, "--force-probe"])
        self.assertIn("blocks the merge: tools/x.py:1 (cites RR1: other file)", out)

    def test_a_reforge_probe_names_the_blocker_and_still_accepts(self) -> None:
        argv = self.forced([finding(threat="hostile-author")], "--reforge")
        # A reforge reviews a changed diff, with a call made at the new head.
        self.commit("tools/y.py")
        argv[argv.index("--envelope") + 1] = self.envelope()
        code, out = self.run_main([*argv, "--force-probe"])
        self.assertEqual(code, 0, out)
        self.assertIn("blocks the merge: tools/x.py:1", out)
        self.assertIn(self.ACCEPT, out)

    def test_the_real_forced_call_still_records_a_blocker(self) -> None:
        argv = self.forced([finding(threat="hostile-author")])
        self.grant_force()
        code, out = self.run_main(argv)
        self.assertEqual(code, 0, out)
        self.assertIn("hostile-author block: tools/x.py:1", out)

    def test_forced_calls_need_no_precheck_receipt(self) -> None:
        import gate_receipt  # noqa: PLC0415
        tool = gate_receipt.precheck_tool(preclose.TOOL_PATH)
        base = ["--repo", REPO, "--issue", "1", "--complete"]
        for flags in (["--force"], ["--force", "--reforge"], ["--force", "--force-probe"]):
            with self.subTest(flags=flags):
                self.assertIsNone(gate_receipt.classify(tool, base + flags))
                self.assertIsNone(gate_receipt.consume(preclose.TOOL_PATH, base + flags))
        self.assertIsNotNone(gate_receipt.classify(tool, base))


# ---------------------------------------------------------------------------
# Acceptance 3: every refusal `--complete` can make is reachable by the dry run.

#: Modes `_dispatch` hands to another function; their refusals are not --complete's.
OTHER_MODES = {"gate", "post_verdict", "rebase_verdict", "cluster_verdict", "plan"}
ALIASES = {"envelope_digest": "digest", "_envelope_records": "records",
           "require_recorded_envelope": "require_recorded", "_stamp_epoch": "stamp_epoch",
           "_normalized_issue": "normalized_issue"}
ROOTS = ("_dispatch", "complete", "serialized_receipt", "_isolated_mode", "Defects.check",
         "Defects.usage")
REFUSAL_CALLS = ("_refuse", "refuse")


def _functions(source: str) -> dict:
    out = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef):
            out[node.name] = node
        if isinstance(node, ast.ClassDef):
            out.update({f"{node.name}.{sub.name}": sub for sub in node.body
                        if isinstance(sub, ast.FunctionDef)})
    return out


def _text(expr: ast.AST) -> str:
    """The literal parts of the refusal's message, else its source."""
    found = "".join(n.value for n in ast.walk(expr)
                    if isinstance(n, ast.Constant) and isinstance(n.value, str))
    return " ".join(found.split()) or ast.unparse(expr)


def refusal_sites(main_source: str, xf_source: str) -> list[tuple[str, str]]:
    """(function, message) for every raise, parser.error, usage and refuse call
    reachable from `_dispatch` and `complete`."""
    main, xf = _functions(main_source), _functions(xf_source)
    todo, seen = [("m", name) for name in ROOTS], set()
    while todo:
        where, name = todo.pop()
        if (where, name) in seen:
            continue
        seen.add((where, name))
        for node in ast.walk((main if where == "m" else xf)[name]):
            if not isinstance(node, ast.Name):
                continue
            if where == "m" and node.id in ALIASES:
                todo.append(("x", ALIASES[node.id]))
            elif where == "m" and node.id in main and node.id not in OTHER_MODES:
                todo.append(("m", node.id))
            elif where == "x" and node.id in xf:
                todo.append(("x", node.id))
    sites = []
    for where, name in sorted(seen):
        for node in ast.walk((main if where == "m" else xf)[name]):
            if isinstance(node, ast.Raise) and node.exc is not None:
                called = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
                called = ast.unparse(called)
                if called != "ProbeStop" and called not in REFUSAL_CALLS:
                    sites.append((name, _text(node.exc)))
            elif isinstance(node, ast.Call):
                called = ast.unparse(node.func)
                if called.endswith((".error", ".usage")) or called in REFUSAL_CALLS:
                    sites.append((name, _text(node.args[-1])))
    return sites


def exempt(reason: str) -> tuple[None, str]:
    return None, reason


FORCE_ONLY = exempt("only a forced call reaches it, and --dry-run refuses --force")
OTHER_MODE = exempt("an argument refusal of another mode")

#: (function, part of the site's message) -> (fixture, text its dry run prints)
#: or an exemption. A refusal added later matches nothing and fails the test.
COVERAGE = {
    ("Defects.usage", "message"): exempt("the real run's branch; the dry run records the same text"),
    ("_refuse", "SystemExit(message)"): exempt("its callers are the sites"),
    ("_dispatch", "--arm/--arm-reason belong"): ("args", "belong to the plan"),
    ("_dispatch", "need --own-model"): ("bare", "need --own-model"),
    ("_dispatch", "one line of printable text"): ("args", "one line of printable text"),
    ("_dispatch", "--resolved-path applies only"): ("args", "--resolved-path applies only"),
    ("_dispatch", "go together"): ("args", "go together"),
    ("_dispatch", "--brief applies only"): ("args", "--brief applies only"),
    ("_dispatch", "--dry-run applies only"): exempt("the dry run's own usage error"),
    ("_dispatch", "=preclose-check:"): exempt("the receipt check a clean dry run satisfies"),
    ("_dispatch", "--rebase-verdict is its own mode"): OTHER_MODE,
    ("_dispatch", "--rebase-verdict needs "): OTHER_MODE,
    ("_dispatch", "--rebase-verdict is one cross-family"): OTHER_MODE,
    ("_dispatch", "--gate needs --findings"): OTHER_MODE,
    ("_dispatch", "--post-verdict needs --findings"): OTHER_MODE,
    ("_dispatch", "--post-verdict's envelope"): OTHER_MODE,
    ("_dispatch", "--post-verdict is one cross-family"): OTHER_MODE,
    ("_dispatch", "--cluster-verdict needs"): OTHER_MODE,
    ("_isolated_mode", "isolated git could not run"): ("no_git", "isolated git could not run"),
    ("prior_receipt", "Nothing recorded (harmonic-forge#1869)"): ("no_github", "record is down"),
    ("write_receipt", "the step IS recorded on"): exempt("a dry run stops before the write"),
    ("_probe_blockers", "force-probe"): FORCE_ONLY,
    ("require_force_grant", "--force on "): FORCE_ONLY,
    ("require_force_grant", "a FORCE line for "): FORCE_ONLY,
    ("require_force_grant", "a plain FORCE grant"): FORCE_ONLY,
    ("reserve_force_grant", "--force on "): FORCE_ONLY,
    ("_count", "must be a whole number"): ("cost_flags", "must be a whole number"),
    ("_count", "must be at least"): ("cost_flags", "must be at least"),
    ("_count", "cannot be negative"): exempt("no --complete flag has a zero minimum"),
    ("_require_branch_head", "has no diff against"): ("head_is_base", "has no diff against"),
    ("_require_branch_head", "cannot tell whether"): ("bad_base", "cannot tell whether"),
    ("_require_origin", "--repo says"): ("other_origin", "--repo says"),
    ("_resolve_head", "cannot resolve --head"): ("bad_head", "cannot resolve --head"),
    ("_resolve_head", "does not resolve to a commit object"): ("ghost_head", "does not resolve to a commit"),
    ("changed_files", "cannot diff"): ("bad_base_gate", "cannot diff"),
    ("check_pass_cap", "=preclose-check: # at :"): ("capped", "preclose-check: vitalharmony/hrse#1208 at"),
    ("check_provenance", "branch is required"): ("label_required", "branch is required"),
    ("check_provenance", "not-triggered gate"): ("label_unrequired", "not-triggered gate"),
    ("check_provenance", "did not trigger"): ("label_not_triggered", "did not trigger"),
    ("complete", "needs --findings"): ("bare", "needs --findings"),
    ("complete", "needs --threat-model"): ("bare", "needs --threat-model"),
    ("complete", "or --not-triggered."): ("bare", "exactly one of --envelope"),
    ("complete", "the gate is required"): ("both_flags", "the gate is required"),
    ("complete", "need --envelope (the recorded"): ("cross_finding", "need --envelope"),
    ("complete", "need an envelope whose"): ("cross_fallback", "need an envelope whose"),
    ("complete", "the plan targeted"): ("target_moved", "the plan targeted"),
    ("complete", "refuter count"): ("bad_count", "refuter count"),
    ("compute_provenance", "pass exactly one of"): exempt("the envelope check blocks this one"),
    ("compute_provenance", "failed ("): ("provenance_fails", "failed (3)"),
    ("cross_family_ms", "measured its own call"): ("ms_twice", "measured its own call"),
    ("cross_family_ms", "timed its call"): ("clock_step", "recorded no value"),
    ("fetch_issue_comment", "must identify"): ("url_bad", "must identify a GitHub issue comment"),
    ("fetch_issue_comment", "cannot verify"): ("url_fails", "cannot verify --residuals-url"),
    ("fetch_issue_comment", "response: not an object"):
        ("url_list", "not an object"),
    ("fetch_issue_comment", "=preclose-check: invalid GitHub comment response:"):
        ("url_junk", "invalid GitHub comment response:"),
    ("fetch_issue_comment", "a different issue"): ("url_other", "resolves to a different issue"),
    ("imc_refusal", "IMC waiver receipt"): ("imc", "holds an IMC waiver receipt"),
    ("load_findings", "cannot read --findings"): ("findings_missing", "cannot read --findings"),
    ("load_findings", "must be a JSON list"): ("findings_object", "must be a JSON list"),
    ("local_change_identity", "change identity"): ("bad_base", "cannot compute the change identity"),
    ("normalize_repo", "=preclose-check:"): ("repo_shape", "preclose-check:"),
    ("registered_repo", "=preclose-check:"): ("repo_unknown", "preclose-check:"),
    ("parse_residuals", "first line is not"): ("res_heading", "first line is not"),
    ("parse_residuals", "exactly two fence lines"): ("res_fences", "exactly two fence lines"),
    ("parse_residuals", "exactly one fenced json block"): ("res_block", "exactly one fenced json block"),
    ("parse_residuals", "does not parse"): ("res_junk", "does not parse"),
    ("parse_residuals", "is not a list"): ("res_object", "block is not a list"),
    ("parse_residuals", "is not an object"): ("res_entry", "is not an object"),
    ("parse_residuals", "no non-empty string"): ("res_field", "no non-empty string"),
    ("parse_residuals", "ruling is not an https"): ("res_ruling", "ruling is not an https"),
    ("parse_residuals", "not a bare repo path"): ("res_path", "not a bare repo path"),
    ("parse_residuals", "is not RR<n>"): ("res_id", "is not RR<n>"),
    ("parse_residuals", "appears twice"): ("res_twice", "appears twice"),
    ("pass_cost", "needs the reason"): ("cost_blank", "needs the reason"),
    ("pass_cost", "at most 200 characters"): ("cost_long", "at most 200 characters"),
    ("pass_cost", "stands in for --panel-tokens"): ("cost_long", "pass it or them"),
    ("pass_cost", "carries no measured duration_ms"): ("legacy", "carries no measured duration_ms"),
    ("pass_cost", "--cross-family-ms without"): ("ms_alone", "--cross-family-ms without"),
    ("pass_cost", "--complete needs "): ("bare", "needs --panel-tokens and --panel-ms"),
    ("refuse_reused_envelope", "rebase verdict"): ("reused_rebase", "by the rebase verdict"),
    ("refuse_reused_envelope", "recorded on pass"): ("reused_pass", "recorded on pass 1"),
    ("require_bound_envelope", "carries no `binding`"): ("env_unbound", "carries no `binding`"),
    ("require_bound_envelope", "was made at head"): ("env_head", "was made at head"),
    ("require_bound_envelope", "names issue"): ("env_issue", "names issue"),
    ("require_bound_envelope", "no `binding.call_id`"): ("env_no_id", "no `binding.call_id`"),
    ("require_bound_envelope", "an envelope is one cross-family"): ("env_two_ids", "is one cross-family call"),
    ("require_bound_envelope", "was called at"): ("env_old", "which is before the newest"),
    ("require_bound_envelope", "already recorded on this issue"): ("env_reused", "already recorded on this issue"),
    ("require_fresh_findings", "was last written"): ("stale_findings", "was last written"),
    ("require_fresh_findings", "planned_at"): ("bad_planned_at", "cannot read the plan's planned_at"),
    ("require_mechanisms", "non-empty mechanism"): ("no_mechanism", "non-empty mechanism"),
    ("require_shadow_inputs", "shadow's inputs"): ("no_repro", "no repro"),
    ("require_sources", ". Nothing recorded."): ("bad_source", "source"),
    ("require_wellformed_anchors", "Split each"): ("bad_anchor", "not a single `path:line`"),
    ("require_writable", "SystemExit(2)"): ("unwritable", "receipt store refused"),
    ("repo_root", "not inside a git repository"): exempt("find_receipt catches it: no legacy receipt"),
    ("records", "envelope is empty"): ("env_empty", "envelope is empty"),
    ("records", "envelope is unreadable"): ("env_missing", "envelope is unreadable"),
    ("records", "missing or unparsable"): ("env_junk", "missing or unparsable"),
    ("require_recorded", "missing or unparsable"): ("env_unrecorded", "missing or unparsable"),
}


class Fixtures(DryRunBase):
    """One dry run per fixture name in COVERAGE; each returns its output."""

    def out(self, argv: list[str]) -> str:
        return self.dry(argv)[1]

    def swap(self, argv: list[str], flag: str, value: str) -> list[str]:
        argv[argv.index(flag) + 1] = value
        return argv

    def survivor(self, **over):
        return self.out(self.full([finding(**over)]))

    def planned(self, **over) -> None:
        self.receipt(**{"status": "planned", "refuters": 1, "reviewed_sha": self.head(), **over})

    def passed(self, **entry) -> None:
        self.receipt(status="complete", refuters=1, reviewed_sha=self.head(), pass_history=[
            {"sha": self.head(), "epoch": 0, "surviving": 0, **entry}])

    def residuals(self, body) -> str:
        url = f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-1"
        with patch.object(preclose, "fetch_issue_comment", return_value={"body": body}):
            return self.out(self.full(None, "--residuals-url", url))

    def res_entries(self, *entries) -> str:
        return self.residuals(f"## Ruled residuals — H1\n```json\n{json.dumps(list(entries))}\n```\n")

    def comment(self, returncode=0, stdout="", url="https://github.com/o/r/issues/1#issuecomment-1"):
        real = preclose.run

        def run(*args, **kwargs):
            if args[0] == "gh":
                return subprocess.CompletedProcess(args, returncode, stdout, "")
            return real(*args, **kwargs)

        with patch.object(preclose, "run", run):
            return self.out(self.full(None, "--residuals-url", url))

    def fixture(self, name: str) -> str:
        entry = {"id": "RR1", "path": "a.py", "mechanism": "m", "ruling": "https://github.com/a/b"}
        base = lambda *extra: self.out(self.full(None, *extra))  # noqa: E731
        match name:
            case "bare":
                return self.out(self.argv("--complete"))
            case "args":
                return base("--arm", "manual", "--brief", "b.md", "--resolved-path", "x",
                            "--own-model", "a\nb")
            case "cost_flags":
                return self.out(self.swap(self.swap(self.full(), "--panel-tokens", "0"),
                                          "--panel-ms", "abc"))
            case "cost_blank":
                return base("--cost-unavailable", " ")
            case "cost_long":
                return base("--cost-unavailable", "x" * 201)
            case "legacy":
                return self.out(self.full(envelope=self.envelope(
                    [bound({k: v for k, v in OK_BODY.items() if k != "duration_ms"})])))
            case "ms_alone":
                argv = self.full()
                at = argv.index("--envelope")
                del argv[at:at + 2]
                return self.out([*argv, "--not-triggered", "--cross-family-ms", "5"])
            case "ms_twice":
                return base("--cross-family-ms", "5")
            case "clock_step":
                return self.out(self.full(None, "--cross-family-ms", "5",
                                          envelope=self.envelope(duration_ms=None)))
            case "repo_shape":
                return self.out(self.swap(self.full(), "--repo", "nonsense"))
            case "repo_unknown":
                return self.out(self.swap(self.full(), "--repo", "nobody/nothing"))
            case "other_origin":
                git("remote", "set-url", "origin", "https://github.com/vitalharmony/harmonic-forge.git",
                    cwd=self.repo)
                return base()
            case "bad_head":
                return base("--head", "no-such-ref")
            case "ghost_head":
                return base("--head", "0" * 40)
            case "head_is_base":
                return base("--head", "base")
            case "bad_base":
                return self.out(self.swap(self.full(), "--base", "no-such-base"))
            case "bad_base_gate":
                with patch.object(preclose, "_require_branch_head"):
                    return self.out(self.swap(self.full(), "--base", "no-such-base"))
            case "unwritable":
                with patch.object(preclose, "require_writable", side_effect=SystemExit(2)):
                    return base()
            case "no_git":
                with patch.object(preclose_passes, "isolated_git",
                                  side_effect=preclose_passes.GitIsolationError("x")):
                    return base()
            case "no_github":
                record = preclose.preclose_record
                with patch.object(record, "latest", side_effect=record.RecordUnreadable("record is down")):
                    return base()
            case "imc":
                with patch.object(preclose.imc_waiver, "waiver_receipt", return_value={"s": 1}):
                    return base("--allow-dirty")
            case "target_moved":
                self.planned()
                self.commit("tools/y.py")
                return base()
            case "stale_findings":
                self.planned(planned_at="2999-01-01T00:00:00+00:00")
                return base()
            case "bad_planned_at":
                self.planned(planned_at="junk")
                return base()
            case "bad_count":
                self.planned(refuters="x")
                return base()
            case "capped":
                entry_ = {"sha": "a" * 40, "epoch": 0, "surviving": 0}
                self.receipt(status="complete", refuters=1, reviewed_sha="a" * 40,
                             pass_history=[entry_, {**entry_, "sha": SHA}])
                return base()
            case "findings_missing":
                return self.out(self.swap(self.full(), "--findings", str(self.work / "none.json")))
            case "findings_object":
                return self.out(self.full({"not": "a list"}))
            case "no_mechanism":
                return self.survivor(mechanism="")
            case "no_repro":
                return self.survivor(repro_unavailable="")
            case "bad_source":
                return self.survivor(source="elsewhere")
            case "bad_anchor":
                return self.survivor(anchor="tools/x.py:1, tools/y.py:2")
            case "both_flags":
                return base("--not-triggered")
            case "cross_finding":
                argv = self.full([finding(source="cross-family")])
                at = argv.index("--envelope")
                del argv[at:at + 2]
                return self.out([*argv, "--not-triggered"])
            case "cross_fallback":
                return self.out(self.full([finding(source="cross-family")], envelope=self.envelope(
                    [bound({"status": "process-error", "label": FALLBACK, "exit_code": 1,
                            "duration_ms": 5})])))
            case "label_required":
                return self.out(self.full(envelope=self.envelope(label="something else")))
            case "label_unrequired":
                return self.out(self.full([finding()], envelope=self.envelope(label="something else")))
            case "label_not_triggered":
                argv = self.full([finding()])
                at = argv.index("--envelope")
                del argv[at:at + 2]
                with patch.object(preclose, "compute_provenance", return_value="something else"):
                    return self.out([*argv, "--not-triggered"])
            case "provenance_fails":
                tool = Path(self.file("import sys\nsys.exit(3)\n", "p.py"))
                with patch.object(preclose, "PROVENANCE_TOOL", tool):
                    return base()
            case "env_missing":
                return self.out(self.full(envelope=str(self.work / "none.txt")))
            case "env_empty":
                return self.out(self.full(envelope=self.file("", "e.txt")))
            case "env_junk":
                return self.out(self.full(envelope=self.file("{nope", "e.txt")))
            case "env_unrecorded":
                return self.out(self.full(envelope=self.envelope([bound({"label": CROSS})])))
            case "env_unbound":
                return self.out(self.full(envelope=self.envelope([dict(OK_BODY)])))
            case "env_head":
                return self.out(self.full(envelope=self.envelope([bound(dict(OK_BODY), head=SHA)])))
            case "env_issue":
                return self.out(self.full(envelope=self.envelope(
                    [bound(dict(OK_BODY), issue=f"{REPO}#1")])))
            case "env_no_id":
                record = bound(dict(OK_BODY))
                del record["binding"]["call_id"]
                return self.out(self.full(envelope=self.envelope([record])))
            case "env_two_ids":
                return self.out(self.full(envelope=self.envelope(
                    [bound(dict(OK_BODY)), bound(dict(OK_BODY))])))
            case "env_old":
                self.passed(completed_at="2999-01-01T00:00:00Z")
                return base()
            case "env_reused":
                record = bound(dict(OK_BODY))
                self.passed(cross_family_call_id=record["binding"]["call_id"])
                return self.out(self.full(envelope=self.envelope([record])))
            case "reused_pass":
                path = self.envelope()
                self.passed(cross_family_envelope_sha256=preclose.envelope_digest(path))
                return self.out(self.full(envelope=path))
            case "reused_rebase":
                path = self.envelope()
                digest = preclose.envelope_digest(path)
                with patch.object(preclose_passes, "rebase_verdict_calls",
                                  return_value=(set(), {digest})):
                    return self.out(self.full(envelope=path))
            case "url_bad":
                return base("--residuals-url", "https://example.invalid/x")
            case "url_fails":
                return self.comment(returncode=1)
            case "url_list":
                return self.comment(stdout="[]")
            case "url_junk":
                return self.comment(stdout="{")
            case "url_other":
                return self.comment(stdout=json.dumps({"issue_url": "x"}))
            case "res_heading":
                return self.residuals("hello")
            case "res_fences":
                return self.residuals("## Ruled residuals — H1\nno block\n")
            case "res_block":
                return self.residuals("## Ruled residuals — H1\n```\n[]\n```\n")
            case "res_junk":
                return self.residuals("## Ruled residuals — H1\n```json\n{\n```\n")
            case "res_object":
                return self.residuals("## Ruled residuals — H1\n```json\n{}\n```\n")
            case "res_entry":
                return self.res_entries("x")
            case "res_field":
                return self.res_entries({**entry, "mechanism": ""})
            case "res_ruling":
                return self.res_entries({**entry, "ruling": "x"})
            case "res_path":
                return self.res_entries({**entry, "path": "/a"})
            case "res_id":
                return self.res_entries({**entry, "id": "x"})
            case "res_twice":
                return self.res_entries(entry, entry)
        raise AssertionError(f"no fixture {name!r}")


def _sources() -> tuple[str, str]:
    return (Path(preclose.__file__).read_text(encoding="utf-8"),
            (ROOT / "lane" / "xf_envelope.py").read_text(encoding="utf-8"))


def matches(key: tuple[str, str], site: tuple[str, str]) -> bool:
    """A key's text is a part of the site's message, or with a leading `=` all of it."""
    (name, part), (function, text) = key, site
    return name == function and (text == part[1:] if part.startswith("=") else part in text)


def unmapped(sites: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Sites that do not match exactly one COVERAGE entry."""
    return [site for site in sites if len([1 for key in COVERAGE if matches(key, site)]) != 1]


class RefusalSiteTests(unittest.TestCase):
    def test_every_refusal_site_is_covered(self) -> None:
        sites = refusal_sites(*_sources())
        self.assertEqual(unmapped(sites), [])
        stale = [key for key in COVERAGE if not any(matches(key, site) for site in sites)]
        self.assertEqual(stale, [])

    def test_a_new_refusal_is_unmapped(self) -> None:
        """Acceptance 3's test case 15: a refusal added to parse_residuals."""
        source, xf = _sources()
        anchor = '    text = body if isinstance(body, str) else ""\n'
        self.assertIn(anchor, source)
        changed = source.replace(anchor, anchor + '    raise refuse("a brand new refusal here")\n')
        self.assertEqual(unmapped(refusal_sites(changed, xf)),
                         [("parse_residuals", "a brand new refusal here")])

    def test_each_mapped_fixture_prints_its_refusal(self) -> None:
        for key, (name, expected) in COVERAGE.items():
            if name is None:
                continue
            with self.subTest(site=key, fixture=name):
                case = Fixtures("fixture")
                case.setUp()
                try:
                    self.assertIn(expected, case.fixture(name))
                finally:
                    case.doCleanups()


if __name__ == "__main__":
    unittest.main()
