#!/usr/bin/env python3
"""Tests for cross_family_call.sh's `verify` posture (harmonic-forge#448).

None of these tests invokes a sibling CLI. That is a hard requirement, not a
convenience: a real `verify` call spawns a Codex process that costs an API
round-trip and whose output is nondeterministic, so a suite that made one
would be slow, flaky, and — worse — would quietly stop being a test of *this
script* and become a test of the model's cooperation.

Two techniques keep everything covered without a spawn:

  * The argument guards (`--posture verify` validation, the `--cwd`
    requirement, the Codex-only target check) all `exit 2` BEFORE the dispatch
    loop is reached, so invoking the script directly exercises them for real.
  * `emit_envelope` is sourced out of the script and called in isolation, so
    the normalization logic is tested against handcrafted reports — including
    the malformed and adversarial shapes a live run would almost never produce
    on demand.

Test-case numbering follows the Implementation Spec's "Test Cases (for Lane
3)" list where one applies.
"""

from __future__ import annotations

import re
import shlex
import shutil
import json
import sys
import time
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parent / "cross_family_call.sh"

#: harmonic-forge#1744: the script resolves the Codex model for every posture
#: and refuses when neither the catalog nor the cache answers. A stub `codex`
#: serves no catalog, so every test runs against a seeded last-good cache in a
#: temporary directory (pitch N3: never the operator's real cache or
#: telemetry store).
CACHED_SOL = "gpt-cached-sol"
_FIXTURE = tempfile.TemporaryDirectory()
_ENV_PATCH = patch.dict(os.environ)


def seed_cache(root: Path, model: str = CACHED_SOL) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "sol.json").write_text(json.dumps(
        {"family": "sol", "model": model,
         "resolved_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())}))
    return root


def setUpModule() -> None:  # noqa: N802
    _ENV_PATCH.start()
    root = Path(_FIXTURE.name)
    os.environ["HARMONIC_FORGE_MODEL_CACHE_DIR"] = str(seed_cache(root / "model-catalog"))
    os.environ["HARMONIC_FORGE_TELEMETRY_STORE"] = str(root / "telemetry")
    os.environ["HARMONIC_FORGE_TESTING"] = "1"
    # harmonic-forge#1756 D13: every call this suite makes files a ledger entry.
    os.environ["XF_LEDGER_ROOT"] = str(root / "xf-ledger")
    os.environ.pop("CROSS_FAMILY_VERIFY_MODEL", None)


def tearDownModule() -> None:  # noqa: N802
    _ENV_PATCH.stop()
    _FIXTURE.cleanup()


def make_stub_path(tmpdir: str) -> str:
    """A PATH whose `codex`/`claude` are inert stubs.

    Required, not tidiness: a `--posture` that clears every guard falls
    through to the dispatch loop and really does exec the sibling CLI. Without
    this, `test_existing_postures_still_accepted` alone spent ~59s making live
    API calls — a unit suite silently billing an account and depending on a
    network round-trip to pass. The stubs emit a valid envelope-shaped reply
    so dispatch completes normally and the guard assertions stay meaningful.
    """
    stub_dir = Path(tmpdir) / "stubbin"
    stub_dir.mkdir(exist_ok=True)
    for name in ("codex", "claude"):
        stub = stub_dir / name
        stub.write_text(
            '#!/usr/bin/env bash\n'
            'echo \'{"type":"item.completed","item":{"type":"agent_message",'
            '"text":"{\\"summary\\":\\"stub\\",\\"findings\\":[]}"}}\'\n'
        )
        stub.chmod(0o755)
    return f"{stub_dir}{os.pathsep}{os.environ.get('PATH', '')}"


def run_script(*args: str, path: str | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    if path is not None:
        env["PATH"] = path
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        env=env,
    )


def emit_envelope(family: str, posture: str, exit_code: int, native_text: str) -> dict:
    """Call the script's own `emit_envelope` with a controlled native payload.

    Sourcing stops at the dispatch loop by running with no arguments under a
    guard: the script would `exit 2` on argument validation, so instead the
    function is extracted by sourcing a trimmed copy that stops before the
    argument parser.
    """
    source = SCRIPT.read_text()
    # Everything from `emit_envelope()` to the dispatch comment is the unit
    # under test; the preamble is skipped so argument validation never runs.
    start = source.index("emit_envelope() {")
    end = source.index("# --- dispatch ---")
    body = "set -euo pipefail\n" + source[start:end]

    with tempfile.TemporaryDirectory() as tmp:
        native = Path(tmp) / "native"
        native.write_text(native_text)
        harness = Path(tmp) / "harness.sh"
        harness.write_text(
            body + f'\nemit_envelope {family} {posture} {exit_code} "{native}"\n'
        )
        proc = subprocess.run(
            ["bash", str(harness)], capture_output=True, text=True, check=True
        )
    return json.loads(proc.stdout)


def codex_native(report: object) -> str:
    """A Codex `--json` stream whose final agent_message carries `report`."""
    return json.dumps(
        {
            "type": "item.completed",
            "item": {"id": "item_0", "type": "agent_message",
                     "text": json.dumps(report)},
        }
    ) + "\n"


class TestVerifyPostureGuards(unittest.TestCase):
    """The guards that run before any sibling CLI is spawned."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.brief = Path(self.tmp.name) / "brief.md"
        self.brief.write_text("a cold brief\n")
        # Every test in this class may reach dispatch; none may spawn a real
        # sibling CLI. See make_stub_path.
        self.path = make_stub_path(self.tmp.name)

    def test_verify_is_an_accepted_posture(self):
        """It must fail for a *reason*, not for being an unknown posture."""
        result = run_script("--caller", "claude", "--families", "2",
                            "--posture", "verify", "--brief", str(self.brief),
                            path=self.path)
        self.assertNotIn("--posture must be", result.stderr)

    def test_verify_requires_cwd(self):
        result = run_script("--caller", "claude", "--families", "2",
                            "--posture", "verify", "--brief", str(self.brief))
        self.assertEqual(result.returncode, 2)
        self.assertIn("--cwd PATH is required", result.stderr)
        self.assertIn("verify posture", result.stderr)

    def test_verify_rejects_nonexistent_cwd(self):
        result = run_script("--caller", "claude", "--families", "2",
                            "--posture", "verify", "--brief", str(self.brief),
                            "--cwd", "/nonexistent/path/xyz")
        self.assertEqual(result.returncode, 2)

    def test_verify_permits_claude_caller_two_families(self):
        """`--caller claude --families 2` resolves to codex alone — the one
        combination `verify` supports. It must get past every guard."""
        result = run_script("--caller", "claude", "--families", "2",
                            "--posture", "verify", "--brief", str(self.brief),
                            "--cwd", self.tmp.name, path=self.path)
        self.assertNotIn("Codex-only", result.stderr)

    def test_three_families_refused_gemini_cli_retired(self):
        """harmonic-forge#1113 AC2: `--families 3` named the retired Gemini
        CLI. It is refused by name before any call, never aliased to 2."""
        for caller in ("claude", "codex"):
            with self.subTest(caller=caller):
                result = run_script("--caller", caller, "--families", "3",
                                    "--posture", "read-only", "--brief", str(self.brief),
                                    "--cwd", self.tmp.name, path=self.path)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Gemini CLI retired", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_gemini_caller_refused_gemini_cli_retired(self):
        """harmonic-forge#1113 AC2: `--caller gemini` is refused by name."""
        result = run_script("--caller", "gemini", "--families", "2",
                            "--posture", "read-only", "--brief", str(self.brief),
                            "--cwd", self.tmp.name, path=self.path)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Gemini CLI retired", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_gemini_refusal_precedes_every_other_check(self):
        """The refusal runs before brief/posture validation, so no call is
        ever attempted, even with an otherwise-invalid invocation."""
        result = run_script("--caller", "gemini", "--families", "3")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Gemini CLI retired", result.stderr)

    def test_two_families_resolves_to_exactly_one_sibling(self):
        """harmonic-forge#1113 AC2: `--families 2` is unchanged for claude
        and codex callers -- one envelope, for the caller's sibling."""
        for caller, target in (("claude", "codex"), ("codex", "claude")):
            with self.subTest(caller=caller):
                result = run_script("--caller", caller, "--families", "2",
                                    "--posture", "read-only", "--brief", str(self.brief),
                                    "--cwd", self.tmp.name, path=self.path)
                self.assertEqual(result.returncode, 0, result.stderr)
                rows = [json.loads(ln) for ln in result.stdout.splitlines() if ln.startswith("{")]
                self.assertEqual([r["target_family"] for r in rows], [target])

    def test_verify_permits_codex_caller(self):
        """F774 ruling: Codex's verify reviewer is restricted Claude."""
        result = run_script("--caller", "codex", "--families", "2",
                            "--posture", "verify", "--brief", str(self.brief),
                            "--cwd", self.tmp.name)
        self.assertNotIn("unavailable", result.stderr)

    def test_codex_verify_routes_to_claude_with_restricted_read_only_argv(self):
        args_file = Path(self.tmp.name) / "claude-argv.bin"
        stub = Path(self.tmp.name) / "stubbin" / "claude"
        stub.write_text(
            '#!/usr/bin/env bash\n'
            'printf "%s\\0" "$@" > "$CLAUDE_ARGS"\n'
            'printf "%s\\n" \'{"type":"system","subtype":"init","tools":["Glob","Grep","Read"],"mcp_servers":[],"model":"claude-opus-6"}\'\n'
            'printf "%s\\n" \'{"type":"assistant","message":{"content":[{"type":"tool_use","id":"u1","name":"Read"}]}}\'\n'
            'printf "%s\\n" \'{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"u1"}]}}\'\n'
            'printf "%s\\n" \'{"type":"result","subtype":"success","result":"{\\"summary\\":\\"ok\\",\\"findings\\":[],\\"assumptions\\":[{\\"assumption\\":\\"a\\",\\"verdict\\":\\"confirmed\\",\\"evidence\\":\\"Read x\\"}]}"}\'\n'
        )
        stub.chmod(0o755)
        env = dict(os.environ, PATH=self.path, CLAUDE_ARGS=str(args_file))
        result = subprocess.run(["bash", str(SCRIPT), "--caller", "codex", "--families", "2",
                                 "--posture", "verify", "--brief", str(self.brief), "--cwd", self.tmp.name],
                                capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        argv = args_file.read_bytes().split(b"\0")[:-1]
        self.assertEqual(argv[argv.index(b"--tools") + 1], b"Read,Grep,Glob")
        for flag in (b"--restricted", b"--strict-mcp-config", b"--no-session-persistence",
                     b"--output-format", b"stream-json", b"--verbose"):
            self.assertIn(flag, argv)
        # harmonic-forge#939: the alias, so the reviewer is the latest Opus.
        self.assertEqual(argv[argv.index(b"--model") + 1], b"opus")
        # harmonic-forge#848 AC8: a Codex caller is reviewed by Claude.
        envelope = json.loads([ln for ln in result.stdout.splitlines() if ln.startswith("{")][-1])
        self.assertEqual(envelope["caller_family"], "codex")
        self.assertEqual(envelope["target_family"], "claude")
        # harmonic-forge#939: the model the run's own init event reports.
        self.assertEqual(envelope.get("verify_model"), "claude-opus-6")

    def test_existing_postures_still_accepted(self):
        """#448 must not narrow the two postures that already worked."""
        for posture in ("read-only", "probe"):
            with self.subTest(posture=posture):
                result = run_script("--caller", "claude", "--families", "2",
                                    "--posture", posture, "--brief",
                                    str(self.brief), "--cwd", self.tmp.name,
                                    path=self.path)
                self.assertNotIn("--posture must be", result.stderr)
                self.assertNotIn("Codex-only", result.stderr)


class TestVerifyEnvelopeNormalization(unittest.TestCase):
    """`emit_envelope`'s per-assumption verdict handling.

    Every normalization is a DOWNGRADE. The suite asserts that property
    directly (`test_normalization_never_upgrades`) as well as case by case,
    because "a malformed report can only come out weaker" is the actual
    security claim — a single case passing does not establish it.
    """

    def test_confirmed_with_evidence_survives(self):
        env = emit_envelope("codex", "verify", 0, codex_native({
            "summary": "checked", "findings": [],
            "assumptions": [{"assumption": "a", "verdict": "confirmed",
                             "evidence": "$ grep -c foo bar\n3"}],
        }))
        self.assertEqual(env["status"], "ok")
        self.assertEqual(env["report"]["assumptions"][0]["verdict"], "confirmed")

    WEB_EVENT = json.dumps({"type": "item.completed",
                            "item": {"id": "ws_0", "type": "web_search", "query": "q"}}) + "\n"
    URL_EVIDENCE = 'https://www.python.org/downloads/release/python-3130/ — "Release date: Oct. 7, 2024"'

    def _url_verdict(self, native: str) -> str:
        env = emit_envelope("codex", "verify", 0, native)
        self.assertEqual(env["status"], "ok")
        return env["report"]["assumptions"][0]["verdict"]

    def _url_report(self, evidence: str) -> str:
        return codex_native({"summary": "s", "findings": [], "assumptions": [
            {"assumption": "a", "verdict": "confirmed", "evidence": evidence}]})

    def test_url_evidence_with_a_web_search_event_survives(self):
        """harmonic-forge#757 AC2: retrieved-page evidence counts as executed."""
        self.assertEqual(self._url_verdict(self.WEB_EVENT + self._url_report(self.URL_EVIDENCE)),
                         "confirmed")

    def test_url_evidence_without_any_web_search_downgrades(self):
        """harmonic-forge#757 preclose: a cited page with no retrieval behind
        it is the same confabulation as empty evidence."""
        self.assertEqual(self._url_verdict(self._url_report(self.URL_EVIDENCE)), "uncheckable")

    def test_command_output_containing_a_url_is_not_touched(self):
        """Anchored at the start: a command's output that merely contains a
        URL (e.g. an `html_url` field) is not web evidence."""
        evidence = '$ gh api repos/o/r/issues/1 --jq .html_url\nhttps://github.com/o/r/issues/1'
        self.assertEqual(self._url_verdict(self._url_report(evidence)), "confirmed")

    def test_refuted_with_evidence_survives(self):
        env = emit_envelope("codex", "verify", 0, codex_native({
            "summary": "checked", "findings": [],
            "assumptions": [{"assumption": "a", "verdict": "refuted",
                             "evidence": "actual output"}],
        }))
        self.assertEqual(env["report"]["assumptions"][0]["verdict"], "refuted")

    def test_confirmed_without_evidence_downgrades(self):
        """The core anti-confabulation check: a verdict asserted with no
        executed evidence is exactly the failure this issue exists to catch."""
        env = emit_envelope("codex", "verify", 0, codex_native({
            "summary": "checked", "findings": [],
            "assumptions": [{"assumption": "a", "verdict": "confirmed",
                             "evidence": ""}],
        }))
        self.assertEqual(env["report"]["assumptions"][0]["verdict"], "uncheckable")

    def test_confirmed_with_missing_evidence_key_downgrades(self):
        env = emit_envelope("codex", "verify", 0, codex_native({
            "summary": "checked", "findings": [],
            "assumptions": [{"assumption": "a", "verdict": "confirmed"}],
        }))
        self.assertEqual(env["report"]["assumptions"][0]["verdict"], "uncheckable")

    def test_confirmed_with_whitespace_only_evidence_downgrades(self):
        env = emit_envelope("codex", "verify", 0, codex_native({
            "summary": "checked", "findings": [],
            "assumptions": [{"assumption": "a", "verdict": "confirmed",
                             "evidence": "   \n\t  "}],
        }))
        self.assertEqual(env["report"]["assumptions"][0]["verdict"], "uncheckable")

    def test_unknown_verdict_token_downgrades(self):
        """The verdict set is closed. An invented token like `likely` must not
        pass through to a consumer that only knows three values."""
        env = emit_envelope("codex", "verify", 0, codex_native({
            "summary": "checked", "findings": [],
            "assumptions": [{"assumption": "a", "verdict": "likely",
                             "evidence": "some real output"}],
        }))
        self.assertEqual(env["report"]["assumptions"][0]["verdict"], "uncheckable")

    def test_uncheckable_without_evidence_is_legitimate(self):
        """`uncheckable` is the one verdict that needs no evidence — demanding
        it would push the model back toward inventing some."""
        env = emit_envelope("codex", "verify", 0, codex_native({
            "summary": "checked", "findings": [],
            "assumptions": [{"assumption": "a", "verdict": "uncheckable",
                             "evidence": ""}],
        }))
        self.assertEqual(env["status"], "ok")
        self.assertEqual(env["report"]["assumptions"][0]["verdict"], "uncheckable")

    def test_missing_assumptions_key_is_invalid_report(self):
        """A verify pass that returned no verdicts produced nothing, even if
        it is a perfectly well-formed base report."""
        env = emit_envelope("codex", "verify", 0, codex_native({
            "summary": "checked", "findings": [],
        }))
        self.assertEqual(env["status"], "invalid-report")
        self.assertIsNone(env["report"])

    def test_non_array_assumptions_is_invalid_report(self):
        env = emit_envelope("codex", "verify", 0, codex_native({
            "summary": "checked", "findings": [], "assumptions": "several",
        }))
        self.assertEqual(env["status"], "invalid-report")

    def test_empty_assumptions_array_is_valid(self):
        """Distinct from a missing key: an explicit empty list is a reviewer
        saying "the brief asserted nothing", which is a real answer."""
        env = emit_envelope("codex", "verify", 0, codex_native({
            "summary": "nothing asserted", "findings": [], "assumptions": [],
        }))
        self.assertEqual(env["status"], "ok")
        self.assertEqual(env["report"]["assumptions"], [])

    def test_mixed_verdicts_each_handled_independently(self):
        env = emit_envelope("codex", "verify", 0, codex_native({
            "summary": "checked", "findings": [],
            "assumptions": [
                {"assumption": "a", "verdict": "confirmed", "evidence": "out"},
                {"assumption": "b", "verdict": "refuted", "evidence": ""},
                {"assumption": "c", "verdict": "uncheckable", "evidence": ""},
                {"assumption": "d", "verdict": "nonsense", "evidence": "out"},
            ],
        }))
        self.assertEqual(
            [a["verdict"] for a in env["report"]["assumptions"]],
            ["confirmed", "uncheckable", "uncheckable", "uncheckable"],
        )

    def test_normalization_never_upgrades(self):
        """The security property stated as a property, not as N examples: for
        every verdict/evidence combination, the result is never stronger than
        what the model claimed."""
        strength = {"uncheckable": 0, "confirmed": 1, "refuted": 1}
        for verdict in ("confirmed", "refuted", "uncheckable", "bogus"):
            for evidence in ("", "   ", "real output"):
                with self.subTest(verdict=verdict, evidence=repr(evidence)):
                    env = emit_envelope("codex", "verify", 0, codex_native({
                        "summary": "s", "findings": [],
                        "assumptions": [{"assumption": "a", "verdict": verdict,
                                         "evidence": evidence}],
                    }))
                    got = env["report"]["assumptions"][0]["verdict"]
                    self.assertIn(got, strength)
                    self.assertLessEqual(
                        strength[got], strength.get(verdict, 0),
                        f"{verdict!r}+{evidence!r} was upgraded to {got!r}",
                    )

    def test_assumptions_untouched_for_non_verify_postures(self):
        """The extension is scoped to `verify`. A `read-only` report carrying
        an `assumptions` key must pass through byte-for-byte — #448 changes no
        behavior for the two existing postures."""
        env = emit_envelope("codex", "read-only", 0, codex_native({
            "summary": "checked", "findings": [],
            "assumptions": [{"assumption": "a", "verdict": "confirmed",
                             "evidence": ""}],
        }))
        self.assertEqual(env["status"], "ok")
        self.assertEqual(env["report"]["assumptions"][0]["verdict"], "confirmed")

    def test_process_error_still_short_circuits_under_verify(self):
        env = emit_envelope("codex", "verify", 1, "")
        self.assertEqual(env["status"], "process-error")
        self.assertIsNone(env["report"])

    def test_invalid_base_report_is_not_reclassified(self):
        """A reply that was never valid JSON stays `invalid-report`; the
        verify branch must not run on it and must not mask it."""
        env = emit_envelope("codex", "verify", 0, codex_native("not an object"))
        self.assertEqual(env["status"], "invalid-report")


# --- harmonic-forge#1557: the `process-error` envelope's `error` field ---
#
# Table-driven from the reforge decision table posted on the issue: ONE row per
# clause, each fixture carrying a decoy that only that clause rejects, and the
# kill checks are that table's clause list (one mutant per clause).

def emit_failure(family: str, native_text: str | None, stderr_text: str | None = None) -> dict:
    """`emit_envelope` on the failure path (exit 1) under the script's own
    `set -euo pipefail`. `native_text=None` means the native file is missing."""
    source = SCRIPT.read_text()
    body = ("set -euo pipefail\n"
            + source[source.index("emit_envelope() {"):source.index("# --- dispatch ---")])
    with tempfile.TemporaryDirectory() as tmp:
        native = Path(tmp) / "native"
        if native_text is not None:
            native.write_text(native_text)
        err_arg = ""
        if stderr_text is not None:
            err = Path(tmp) / "stderr"
            err.write_text(stderr_text)
            err_arg = f' "{err}"'
        harness = Path(tmp) / "harness.sh"
        harness.write_text(body + f'\nemit_envelope {family} verify 1 "{native}"{err_arg}\n')
        proc = subprocess.run(["bash", str(harness)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def stream(*lines: dict | str) -> str:
    """JSONL: a dict is one JSON event, a str is written as a raw line."""
    return "".join((line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines)


def tf(message) -> dict:
    return {"type": "turn.failed", "error": {"message": message}}


def cx_error(message) -> dict:
    return {"type": "error", "message": message}


def failed_result(**fields) -> dict:
    return {"type": "result", "subtype": "success", "is_error": True, **fields}


ENVELOPE_KEYS = {"family", "posture", "status", "exit_code", "report", "native", "stderr", "error"}

#: Live `codex exec --json` stdout under a usage limit (2026-11-24,
#: harmonic-forge#1557 trace step 2): its four events' types and messages,
#: re-serialized here by `stream`, not the probe's bytes, with the thread id
#: zeroed for privacy; and its stderr.
USAGE_LIMIT = ("You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), "
               "visit https://chatgpt.com/settings/usage to purchase more credits or try again "
               "at Nov 25th, 2026 10:50 AM.")
CODEX_LIVE_STDOUT = stream(
    {"type": "thread.started", "thread_id": "00000000-0000-0000-0000-000000000000"},
    {"type": "turn.started"}, cx_error(USAGE_LIMIT), tf(USAGE_LIMIT))
CODEX_LIVE_STDERR = (
    "warning: Untrusted project-local configuration is disabled. Run `codex exec --trust` to "
    "allow project configuration and MCP servers for this and future chats in the project, "
    "including MCP commands outside the sandbox. Explicitly untrusted projects must have their "
    "trust setting updated first.\n")
#: Live `claude -p --output-format json --model no-such-model-xyz` stdout and
#: stderr (reforge probe json-badmodel.out/.err, 2026-11-24), byte-exact except
#: the `session_id` value, zeroed for privacy: one line, the `result` event,
#: with `is_error` true, the message in `result`, and no `errors` key at all.
CLAUDE_UNKNOWN_MODEL = ("There's an issue with the selected model (no-such-model-xyz). It may not "
                        "exist or you may not have access to it. Run --model to pick a different model.")
CLAUDE_LIVE_STDOUT = (
    '{"duration_api_ms":0,"stop_reason":"stop_sequence","session_id":"00000000-0000-0000-0000-00000'
    '0000000","total_cost_usd":0,"usage":{"output_tokens_details":{"thinking_tokens":0},"input_toke'
    'ns":0,"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"output_tokens":0,"server_to'
    'ol_use":{"web_search_requests":0,"web_fetch_requests":0},"service_tier":"standard","cache_crea'
    'tion":{"ephemeral_1h_input_tokens":0,"ephemeral_5m_input_tokens":0},"inference_geo":"","iterat'
    'ions":[],"speed":"standard","fallback_credit":null},"modelUsage":{},"permission_denials":[],"t'
    'erminal_reason":"api_error","fast_mode_state":"off","fast_mode_disabled_reason":"sdk_opt_in_re'
    'quired","subagent_stats":{"spawned":0,"requested":{"background":0,"foreground":0,"unset":0},"s'
    'tarted_in_background":0,"max_depth":0,"spawned_by_subagents":0,"completed":0,"failed":0,"kille'
    'd":{"parent":0,"user":0,"system":0},"refused":{"depth_limit":0,"concurrency_limit":0,"budget":'
    '0},"by_type":{}},"safety_stops":0,"is_error":true,"num_turns":1,"subtype":"success","api_error'
    '_status":404,"api_error_type":"not_found_error","result":"There\'s an issue with the selected m'
    'odel (no-such-model-xyz). It may not exist or you may not have access to it. Run --model to pi'
    'ck a different model.","type":"result","duration_ms":802,"uuid":"70c69f4b-ba42-457a-89f3-204e2'
    '6cb889d","queued_turn_count":0,"result_index":0,"credential_expires_at":"2026-12-23T23:19:55.0'
    '06Z"}\n'
)
CLAUDE_LIVE_STDERR = (
    '[claude-code:unrecognized_model] {"model":"no-such-model-xyz","query_source":"sdk"}\n'
)
#: Live `claude -p --output-format stream-json --verbose --max-turns 1` stdout
#: (reforge probe maxturns.out, CLI 2.1.332; exit 1, EMPTY stderr, decision
#: table A03): the final `result` event carries its message only in `errors` --
#: there is no `result` key at all. Trimmed for privacy: the `system` init line
#: keeps only `type`, `subtype` and `claude_code_version`, the
#: `rate_limit_event` line only its `type` (selection ignores both types), and
#: every `session_id`/`request_id` value is zeroed. Otherwise the assistant,
#: user and result lines are byte-exact from probe/maxturns.out.
CLAUDE_MAX_TURNS_STDOUT = (
    '{"type":"system","subtype":"init","claude_code_version":"2.1.332"}\n'
    '{"type":"assistant","message":{"model":"claude-haiku-5-5","id":"msg_011ChPBTjJzwr79TjZLgLwQU",'
    '"type":"message","role":"assistant","content":[{"type":"tool_use","id":"toolu_01KesAByEty6y5oG'
    'zNLZC2iZ","name":"Bash","input":{"command":"echo probe","description":"Echo probe string to st'
    'dout"},"caller":{"type":"direct"}}],"container":null,"stop_reason":null,"stop_sequence":null,"'
    'stop_details":null,"usage":{"input_tokens":2,"cache_creation_input_tokens":22499,"cache_read_i'
    'nput_tokens":11837,"cache_creation":{"ephemeral_5m_input_tokens":0,"ephemeral_1h_input_tokens"'
    ':22499},"output_tokens":16,"service_tier":"standard","inference_geo":"global","speed":"standar'
    'd"},"input_transformations":[],"diagnostics":null,"context_management":null},"parent_tool_use_'
    'id":null,"session_id":"00000000-0000-0000-0000-000000000000","uuid":"de621ab6-711b-4fd6-a500-8'
    '6832a29fb00","timestamp":"2026-11-25T06:34:36.886Z","request_id":"req_000000000000000000000000'
    '","wire_tool_inputs":{"toolu_01KesAByEty6y5oGzNLZC2iZ":{"command":"echo probe","description":"'
    'Echo probe string to stdout"}}}\n'
    '{"type":"rate_limit_event"}\n'
    '{"type":"user","message":{"role":"user","content":[{"tool_use_id":"toolu_01KesAByEty6y5oGzNLZC'
    '2iZ","type":"tool_result","content":"probe","is_error":false}]},"parent_tool_use_id":null,"ses'
    'sion_id":"00000000-0000-0000-0000-000000000000","uuid":"3b68aa22-4370-40cb-943c-5add68366ba6",'
    '"timestamp":"2026-11-25T06:34:38.691Z","tool_use_result":{"stdout":"probe","stderr":"","interr'
    'upted":false,"isImage":false,"noOutputExpected":false},"tool_result_meta":[{"id":"toolu_01KesA'
    'ByEty6y5oGzNLZC2iZ","permission_decision":{"decision":"accept","source":"config","reason_type"'
    ':"classifier"}}]}\n'
    '{"duration_api_ms":1794,"stop_reason":"tool_use","session_id":"00000000-0000-0000-0000-0000000'
    '00000","total_cost_usd":0.004658370000000001,"usage":{"input_tokens":2,"cache_creation_input_t'
    'okens":22499,"cache_read_input_tokens":11837,"output_tokens":80,"output_tokens_details":{"thin'
    'king_tokens":0},"server_tool_use":{"web_search_requests":0,"web_fetch_requests":0},"service_ti'
    'er":"standard","cache_creation":{"ephemeral_1h_input_tokens":22499,"ephemeral_5m_input_tokens"'
    ':0},"inference_geo":"global","iterations":[{"input_tokens":2,"output_tokens":80,"cache_read_in'
    'put_tokens":11837,"cache_creation_input_tokens":22499,"cache_creation":{"ephemeral_5m_input_to'
    'kens":0,"ephemeral_1h_input_tokens":22499},"type":"message"}],"speed":"standard","fallback_cre'
    'dit":null},"modelUsage":{"claude-haiku-5-5":{"inputTokens":2,"outputTokens":80,"cacheReadInput'
    'Tokens":11837,"cacheCreationInputTokens":22499,"webSearchRequests":0,"costUSD":0.0046583700000'
    '00001,"contextWindow":1000000,"maxOutputTokens":128000,"thinkingTokens":0,"cacheCreationEpheme'
    'ral5mInputTokens":0,"cacheCreationEphemeral1hInputTokens":22499,"canonicalModel":"claude-haiku'
    '-5-5","provider":"firstParty","costBasis":"list"}},"permission_denials":[],"terminal_reason":"'
    'max_turns","fast_mode_state":"off","fast_mode_disabled_reason":"sdk_opt_in_required","subagent'
    '_stats":{"spawned":0,"requested":{"background":0,"foreground":0,"unset":0},"started_in_backgro'
    'und":0,"max_depth":0,"spawned_by_subagents":0,"completed":0,"failed":0,"killed":{"parent":0,"u'
    'ser":0,"system":0},"refused":{"depth_limit":0,"concurrency_limit":0,"budget":0},"by_type":{}},'
    '"safety_stops":0,"is_error":true,"num_turns":2,"subtype":"error_max_turns","errors":["Reached '
    'maximum number of turns (1)"],"type":"result","duration_ms":3547,"uuid":"fc7b118b-c08d-4e8f-82'
    '54-d23f25deb2da","queued_turn_count":0,"result_index":0,"model_usage_since_last_result":{"clau'
    'de-haiku-5-5":{"inputTokens":2,"outputTokens":80,"cacheReadInputTokens":11837,"cacheCreationIn'
    'putTokens":22499,"webSearchRequests":0,"costUSD":0.004658370000000001,"contextWindow":1000000,'
    '"maxOutputTokens":128000,"thinkingTokens":0,"cacheCreationEphemeral5mInputTokens":0,"cacheCrea'
    'tionEphemeral1hInputTokens":22499,"canonicalModel":"claude-haiku-5-5","provider":"firstParty",'
    '"costBasis":"list"}},"credential_expires_at":"2026-12-23T23:19:55.006Z"}\n'
)

_CAPPED = "a" * 10 + "\x00" + "b" * 3988 + "\n" + "TAIL" * 50
_LONG = "é" * 3000 + "MID" + "x" * 2000

#: (id, name, family, native stdout, expected `error`) -- one row per clause.
DECISION_TABLE = [
    ("V01", "each_line_is_parsed_alone", "codex",
     stream("not json at all", tf("T"), '{"type":"turn.failed","error":{"mess'), "T"),
    ("V02", "non_object_values_are_skipped", "codex", stream("[1]", '"s"', "7", tf("T")), "T"),
    # V01 as amended (operator, 2026-11-25): a line counts when jq accepts it.
    # jq reads a leading-zero number that strict JSON rejects; stated residual.
    ("V01j", "a_line_jq_accepts_is_an_event", "codex",
     stream(tf("T"), '{"type":"turn.failed","error":"later","x":01}'), "later"),
    ("V04", "nul_and_trailing_newline_at_the_cap_survive", "codex",
     stream(cx_error(_CAPPED)), _CAPPED[:4000]),
    ("V05", "the_cap_keeps_the_first_4000_code_points", "codex",
     stream(cx_error(_LONG)), _LONG[:4000]),
    ("C01", "only_turn_failed_is_the_primary_type", "codex",
     stream(tf("T"), {"type": "item.failed", "error": {"message": "decoy"}}), "T"),
    ("C02", "the_last_turn_failed_is_chosen", "codex", stream(tf("T1"), tf("T2")), "T2"),
    ("C03", "an_unusable_last_turn_failed_falls_through_not_back", "codex",
     stream(cx_error("E"), tf("T-old"), tf(5)), "E"),
    ("C04", "turn_failed_error_message_is_read", "codex",
     stream(cx_error("E-decoy"), tf("T")), "T"),
    ("C05", "a_string_turn_failed_error_is_the_message", "codex",
     stream(cx_error("E-decoy"), {"type": "turn.failed", "error": "S"}), "S"),
    ("C06", "an_empty_turn_failed_message_falls_through", "codex",
     stream(cx_error("E"), tf("")), "E"),
    ("C07", "an_empty_string_turn_failed_error_falls_through", "codex",
     stream(cx_error("E"), {"type": "turn.failed", "error": ""}), "E"),
    ("C08", "turn_failed_beats_an_older_error", "codex", stream(cx_error("E"), tf("T")), "T"),
    ("C09", "turn_failed_beats_a_newer_error", "codex", stream(tf("T"), cx_error("E")), "T"),
    ("C10", "only_error_is_the_fallback_type", "codex",
     stream(cx_error("E"), {"type": "item.completed", "message": "decoy"}), "E"),
    ("C11", "the_last_error_is_chosen", "codex", stream(cx_error("E1"), cx_error("E2")), "E2"),
    ("C12", "an_unusable_last_error_gives_null_not_an_older_one", "codex",
     stream(cx_error("E-old"), cx_error(5)), None),
    ("C13", "an_empty_error_message_is_unusable", "codex", stream(cx_error("")), None),
    ("L01", "only_result_events_count", "claude",
     stream(failed_result(result="real"),
            {"type": "assistant", "is_error": True, "result": "decoy"}), "real"),
    ("L02", "only_is_error_true_results_count", "claude",
     stream(failed_result(result="X"),
            {"type": "result", "subtype": "success", "is_error": False, "result": "ok"},
            {"type": "result", "subtype": "success", "is_error": 1, "result": "decoy"}), "X"),
    ("L03", "the_last_error_result_is_chosen", "claude",
     stream(failed_result(result="X1"), failed_result(result="X2")), "X2"),
    ("L04", "an_unusable_last_error_result_gives_null_not_an_older_one", "claude",
     stream(failed_result(result="X-old"), failed_result(result=5)), None),
    ("L05", "errors_win_over_result_on_one_event", "claude",
     stream(failed_result(errors=["from errors"], result="from result")), "from errors"),
    ("L06", "only_non_empty_string_errors_are_joined", "claude",
     stream(failed_result(errors=["", "a", 7, "b"])), "a; b"),
    ("L07", "errors_with_no_usable_entry_fall_through_to_result", "claude",
     stream(failed_result(errors=["", 3], result="R")), "R"),
    ("L08", "an_empty_result_is_unusable", "claude", stream(failed_result(result="")), None),
    ("L09", "the_live_max_turns_failure_is_read_from_errors", "claude",
     CLAUDE_MAX_TURNS_STDOUT, "Reached maximum number of turns (1)"),
    ("L10", "a_non_array_errors_contributes_nothing", "claude",
     stream(failed_result(errors={"k": "decoy"}, result="R")), "R"),
    ("N01", "no_usable_message_is_null_for_codex", "codex",
     stream({"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"}), None),
    ("N01", "no_usable_message_is_null_for_claude", "claude",
     stream({"type": "system", "subtype": "init"},
            {"type": "result", "subtype": "success", "is_error": False, "result": "ok"}), None),
]


class TestProcessErrorDecisionTable(unittest.TestCase):
    """harmonic-forge#1557: a `process-error` envelope's `error` is the
    reviewer's own failure message, selected by the posted decision table."""

    def assert_envelope(self, env: dict, family: str, expected) -> None:
        self.assertEqual(set(env), ENVELOPE_KEYS)
        self.assertEqual((env["family"], env["status"], env["exit_code"]),
                         (family, "process-error", 1))
        self.assertIsNone(env["report"])
        self.assertIsNone(env["native"])
        self.assertEqual(env["error"], expected)

    def test_row_V03_a_missing_native_file_falls_back_to_todays_envelope(self):
        env = emit_failure("codex", None, "boom\n")
        self.assert_envelope(env, "codex", None)
        self.assertEqual(env["stderr"], "boom")

    def test_row_A01_live_codex_usage_limit_stream(self):
        """AC4, and S01 (AC2): stderr is still recorded exactly as today."""
        env = emit_failure("codex", CODEX_LIVE_STDOUT, CODEX_LIVE_STDERR)
        self.assert_envelope(env, "codex", USAGE_LIMIT)
        self.assertEqual(env["stderr"], CODEX_LIVE_STDERR.rstrip("\n"))

    def test_row_A02_live_claude_unknown_model_stream(self):
        env = emit_failure("claude", CLAUDE_LIVE_STDOUT, CLAUDE_LIVE_STDERR)
        self.assert_envelope(env, "claude", CLAUDE_UNKNOWN_MODEL)
        self.assertEqual(env["stderr"], CLAUDE_LIVE_STDERR.rstrip("\n"))

    def test_row_A03_live_claude_max_turns_has_empty_stderr(self):
        env = emit_failure("claude", CLAUDE_MAX_TURNS_STDOUT, "")
        self.assert_envelope(env, "claude", "Reached maximum number of turns (1)")
        self.assertIsNone(env["stderr"])

    def test_row_A04_malformed_stdout_never_breaks_the_envelope(self):
        """AC3: non-JSON, empty and truncated stdout, for both families."""
        truncated = {"codex": '{"type":"turn.failed","error":{"mess',
                     "claude": '{"type":"result","is_error":true,"resu'}
        for family in ("codex", "claude"):
            for label, text in (("non-JSON", "not json\n"), ("empty", ""),
                                ("truncated", truncated[family])):
                with self.subTest(family=family, stdout=label):
                    env = emit_failure(family, text, "warning\n")
                    self.assert_envelope(env, family, None)
                    self.assertEqual(env["stderr"], "warning")


def _table_row(family: str, native: str, expected):
    def test(self: TestProcessErrorDecisionTable) -> None:
        self.assert_envelope(emit_failure(family, native), family, expected)
    return test


for _id, _name, _family, _native, _expected in DECISION_TABLE:
    setattr(TestProcessErrorDecisionTable, f"test_row_{_id}_{_name}",
            _table_row(_family, _native, _expected))


class TestVerifyContractCarriesReadOnlyBoundary(unittest.TestCase):
    """The reviewer's gh-mutation boundary is prose only, so the prose must
    actually be there (harmonic-forge#448, operator decision 2026-09-03).

    This exists because the boundary was once claimed in a completion report
    while no such instruction was present in either contract — the same
    confabulation class the whole issue targets. A test is the only thing that
    makes "the brief tells it not to" a checkable statement instead of a
    remembered one.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.source = SCRIPT.read_text()
        start = cls.source.index("read -r -d '' VERIFY_CONTRACT")
        cls.contract = cls.source[start:cls.source.index("\nEOF", start)]

    def test_verify_contract_forbids_mutation(self):
        self.assertIn("READ-ONLY reviewer", self.contract)
        self.assertIn("Do not mutate anything", self.contract)

    def test_verify_contract_names_the_specific_write_commands(self):
        """A generic "don't mutate" is easy to reason past; the named
        commands are the ones that actually matter here."""
        for command in ("gh issue close", "gh pr merge", "gh issue comment"):
            with self.subTest(command=command):
                self.assertIn(command, self.contract)

    def test_verify_contract_still_permits_reads(self):
        """The reviewer's whole purpose is reading — an over-broad prohibition
        would make every assumption uncheckable. harmonic-forge#757: local
        reads and web search, but no longer `gh` reads, which have never been
        able to connect from this posture's shell."""
        self.assertIn("git log/show/diff", self.contract)
        self.assertIn("web search", self.contract)

    def test_verify_contract_states_no_shell_network(self):
        """harmonic-forge#757 AC3: the old "use them freely" sentence told the
        reviewer to run `gh` reads that always fail to connect."""
        self.assertNotIn("use them freely", self.contract)
        self.assertIn("no shell network", self.contract)
        self.assertIn("Pre-executed evidence", self.contract)

    def test_verify_contract_accepts_a_retrieved_url_as_evidence(self):
        """harmonic-forge#757 AC2."""
        self.assertIn("a URL you retrieved with web search", self.contract)

    def test_mutation_requiring_assumption_routes_to_uncheckable(self):
        self.assertIn("uncheckable", self.contract.split("READ-ONLY reviewer")[1])

    def test_boundary_is_helper_appended_not_caller_supplied(self):
        """It must ship in the contract the helper appends, so a brief that
        never thinks to include it still gets it."""
        self.assertIn('"$VERIFY_CONTRACT"', self.source)

    def test_contract_accepts_pre_executed_evidence_as_executed(self):
        """harmonic-forge#648 — a verbatim quote from the brief's own
        'Pre-executed evidence' section (built mechanically by
        build_cross_family_brief.py's --evidence-run) must count as executed
        evidence, since `verify` itself has no network to check a GitHub/npm
        claim on its own."""
        normalized = " ".join(self.contract.split())
        self.assertIn(
            "A verbatim quote from the brief's 'Pre-executed evidence' "
            "section is executed evidence; cite the command it came from.",
            normalized,
        )
        self.assertIn(
            "quoting the artifact or assumptions sections is not evidence",
            normalized,
        )


class TestAC7FrozenReplay(unittest.TestCase):
    """AC7 — replay against hrse#1530's real handoff (Implementation Spec).

    The spec supersedes the original handoff's framing here, and the
    distinction matters. The expected evidence is NOT "zero real contacts":
    hrse#1530's own later correction puts the true scope at 27 test fixtures,
    2 gate fixtures and 1 real contact (Crystal Alvarez, added deliberately,
    carrying no `status`). What is asserted is the verdict token `refuted`
    **as to magnitude** plus the presence of executed evidence — against a
    frozen query and its dated result, never a live re-count against a
    population that grows every time someone adds a fixture.
    """

    @classmethod
    def setUpClass(cls) -> None:
        fixture = Path(__file__).resolve().parent / "testdata" / "f448_h1530_replay.json"
        cls.fixture = json.loads(fixture.read_text())

    def test_replay_yields_refuted_with_evidence(self):
        env = emit_envelope(
            "codex", "verify", 0, codex_native(self.fixture["reviewer_report"])
        )
        self.assertEqual(env["status"], "ok")
        assumption = env["report"]["assumptions"][0]
        self.assertEqual(assumption["verdict"], "refuted")
        self.assertTrue(assumption["evidence"].strip(),
                        "a refuted verdict must carry executed evidence")

    def test_replay_evidence_cites_the_frozen_dated_result(self):
        """The evidence must be the recorded run, not a re-derivation."""
        evidence = self.fixture["reviewer_report"]["assumptions"][0]["evidence"]
        self.assertIn(self.fixture["frozen_query_date"], evidence)
        self.assertIn(str(self.fixture["frozen_result"]["total_with_status"]), evidence)

    def test_fixture_records_the_corrected_scope_not_zero_real_contacts(self):
        """Guards against the superseded framing creeping back in: the
        corrected scope has exactly one real contact, not none."""
        result = self.fixture["frozen_result"]
        self.assertEqual(result["real_contacts"], 1)
        self.assertEqual(result["real_contact_names"], ["Crystal Alvarez"])
        self.assertEqual(
            result["test_fixtures"] + result["gate_fixtures"] + result["real_contacts"],
            result["total_with_status"],
        )

    def test_same_replay_without_evidence_would_not_pass_as_refuted(self):
        """The replay only passes because evidence is attached — strip it and
        the same report downgrades. Without this, the test above could pass
        for a report that merely asserted `refuted`."""
        report = json.loads(json.dumps(self.fixture["reviewer_report"]))
        report["assumptions"][0]["evidence"] = ""
        env = emit_envelope("codex", "verify", 0, codex_native(report))
        self.assertEqual(env["report"]["assumptions"][0]["verdict"], "uncheckable")


class TestOversizedNativeStream(unittest.TestCase):
    """harmonic-forge#466 — payloads reach `jq` through files, never argv.

    Linux caps a *single* argument at `MAX_ARG_STRLEN` (32 pages = 131,072
    bytes), independently of `ARG_MAX` (2,097,152 on this machine), so the
    total-argument budget was never the constraint and raising it would not
    have helped. Reproduced before the fix at exit 126 with
    `/usr/bin/jq: Argument list too long` and an empty envelope.

    The failure scaled with review quality: a `read-only` review of a real
    codebase carries every tool call and reasoning item in its native stream,
    not just the final message. The observed run's stream was 754,034 bytes,
    5.75x the cap — the helper broke precisely when it was doing its job.
    """

    #: Comfortably past both the per-argument cap and `ARG_MAX`, so a fix that
    #: merely trimmed the payload under 128 KB would still fail here.
    TARGET_BYTES = 2 * 1024 * 1024

    def _big_codex_stream(self, report: object) -> str:
        """A Codex JSONL stream over `TARGET_BYTES` ending in a valid report.

        Bulked with `reasoning` items rather than one enormous message,
        because that is the real shape: the stream is long because the model
        did a lot of work, not because any single item is huge.
        """
        filler = "x" * 300
        lines = []
        size = 0
        while size < self.TARGET_BYTES:
            line = json.dumps({
                "type": "item.completed",
                "item": {"id": f"i{len(lines)}", "type": "reasoning", "text": filler},
            })
            lines.append(line)
            size += len(line) + 1
        lines.append(codex_native(report).strip())
        return "\n".join(lines) + "\n"

    def test_a_two_megabyte_stream_produces_a_well_formed_envelope(self):
        """TC1. Asserts the envelope's SHAPE, not merely a zero exit — the
        AC is explicit about that, because an exit code alone would pass
        against an empty stdout."""
        stream = self._big_codex_stream({"findings": [{"title": "a finding"}]})
        self.assertGreater(len(stream.encode()), self.TARGET_BYTES)
        env = emit_envelope("codex", "read-only", 0, stream)
        self.assertEqual(
            sorted(env),
            ["exit_code", "family", "native", "posture", "report", "status"])
        self.assertEqual(env["status"], "ok")
        self.assertEqual(env["report"], {"findings": [{"title": "a finding"}]})

    def test_the_oversized_native_stream_survives_intact(self):
        """Not merely present: every item of it. A fix that truncated the
        stream to fit would satisfy a shape check and lose the evidence the
        envelope exists to carry."""
        stream = self._big_codex_stream({"findings": []})
        expected_items = len(stream.strip().splitlines())
        env = emit_envelope("codex", "read-only", 0, stream)
        self.assertIsInstance(env["native"], list)
        self.assertEqual(len(env["native"]), expected_items)
        self.assertEqual(env["native"][-1]["item"]["type"], "agent_message")

    def test_an_oversized_report_also_survives(self):
        """`report_json` had the identical exposure. The handoff marks "the
        report never exceeds the cap" as ASSERTED and says not to rely on it,
        so it is tested rather than assumed."""
        big_report = {"findings": [{"title": "f", "detail": "y" * 200_000}]}
        env = emit_envelope("codex", "read-only", 0, codex_native(big_report))
        self.assertEqual(env["status"], "ok")
        self.assertEqual(len(env["report"]["findings"][0]["detail"]), 200_000)

    def test_a_small_stream_is_unchanged(self):
        """TC2 — no behavioural change on the path that already worked."""
        env = emit_envelope("codex", "read-only", 0,
                            codex_native({"findings": [{"title": "small"}]}))
        self.assertEqual(env["status"], "ok")
        self.assertEqual(env["family"], "codex")
        self.assertEqual(env["exit_code"], 0)
        self.assertEqual(env["report"], {"findings": [{"title": "small"}]})

    def test_a_malformed_native_stream_still_produces_an_envelope(self):
        """The `|| null` fallback on every family. Losing the envelope entirely is the worse failure: the caller
        learns nothing, which is exactly this issue's complaint."""
        env = emit_envelope("codex", "read-only", 0, "this is not json at all\n")
        self.assertIsNone(env["native"])
        self.assertEqual(env["status"], "invalid-report")

    def test_no_unbounded_value_is_passed_as_an_argv_element(self):
        """TC3, asserted structurally against the script's own text.

        The two variables that carried unbounded payloads must not exist at
        all any more — a `grep` for them is the whole check the AC asks for,
        and it stays true against future edits in a way a behavioural test
        on today's payload sizes would not.
        """
        source = SCRIPT.read_text()
        for name in ("native_json", "report_json"):
            self.assertNotIn(name, source,
                             f"${name} still exists; it is the argv exposure this issue removed")
        self.assertIn("--slurpfile", source)


class TestVerifyNormalizationSurvivesTheFileMove(unittest.TestCase):
    """harmonic-forge#466 TC4/TC5 — the behaviour that must NOT change.

    `TestVerifyVerdictNormalization` above already covers these paths and
    still passes untouched; these restate the two the handoff calls out by
    name, so a future reader sees them tied to this issue rather than having
    to infer the coverage.
    """

    def test_an_assumption_with_empty_evidence_still_downgrades(self):
        env = emit_envelope("codex", "verify", 0, codex_native({
            "findings": [],
            "assumptions": [{"claim": "c", "verdict": "confirmed", "evidence": "   "}],
        }))
        self.assertEqual(env["report"]["assumptions"][0]["verdict"], "uncheckable")

    def test_an_invalid_report_still_yields_invalid_report_and_a_null_report(self):
        env = emit_envelope("codex", "read-only", 0,
                            codex_native("not an object with findings"))
        self.assertEqual(env["status"], "invalid-report")
        self.assertIsNone(env["report"])



def parse_envelopes(stdout: str) -> list[dict]:
    """Decode the run's concatenated JSON envelopes.

    Not `splitlines()`: `jq` pretty-prints the success envelope across many
    lines while the failure envelope is one line, so a line-oriented parse
    reads `}` as a document. A streaming `raw_decode` handles both shapes and
    would keep working if either formatting changed.
    """
    decoder = json.JSONDecoder()
    out, index = [], 0
    text = stdout.strip()
    while index < len(text):
        value, index = decoder.raw_decode(text, index)
        out.append(value)
        while index < len(text) and text[index] in " \t\r\n":
            index += 1
    return out


def make_failing_envelope_path(tmpdir: str, families=("codex", "claude")) -> str:
    """A PATH whose sibling CLIs work but whose `jq` fails on the ENVELOPE step.

    Forcing the failure through `jq -n` rather than through an oversized
    payload is deliberate: harmonic-forge#466 fixed the oversize case, and a
    test that reproduced the failure only via E2BIG would stop exercising this
    issue's fix the moment that one landed. This makes the two independently
    verifiable, which TC6 asks for explicitly.

    Every other `jq` invocation delegates to the real binary, so the run
    reaches the envelope step normally and fails only there.
    """
    stub_dir = Path(tmpdir) / "failbin"
    stub_dir.mkdir(exist_ok=True)
    real_jq = shutil.which("jq")
    assert real_jq, "jq must be installed for these tests"
    (stub_dir / "jq").write_text(
        "#!/usr/bin/env bash\n"
        'if [ "${1:-}" = "-n" ]; then\n'
        '  echo "stub jq: refusing the envelope step" >&2\n'
        "  exit 1\n"
        "fi\n"
        f'exec {real_jq} "$@"\n'
    )
    (stub_dir / "jq").chmod(0o755)
    for name in ("codex", "claude"):
        stub = stub_dir / name
        if name in families:
            stub.write_text(
                "#!/usr/bin/env bash\n"
                "echo '{\"type\":\"item.completed\",\"item\":{\"type\":\"agent_message\","
                "\"text\":\"{\\\"summary\\\":\\\"stub\\\",\\\"findings\\\":[]}\"}}'\n"
            )
        else:
            stub.write_text("#!/usr/bin/env bash\necho notjson\n")
        stub.chmod(0o755)
    return f"{stub_dir}{os.pathsep}{os.environ.get('PATH', '')}"


class TestEnvelopeFailureIsLoud(unittest.TestCase):
    """harmonic-forge#467 — a lost review must never read as a clean pass.

    The incident: a `read-only` cross-family review printed a `jq` error and
    the calling harness reported *"Background command completed (exit code
    0)"*. A caller trusting that would have reported a successful red-team
    pass with zero findings — the worst possible outcome for a tool whose only
    purpose is an independent adversarial verdict. Silence read as "clean".
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.brief = Path(self.tmp.name) / "brief.md"
        self.brief.write_text("a cold brief\n")
        self.preserve = Path(self.tmp.name) / "preserved"
        self.path = make_failing_envelope_path(self.tmp.name)

    def _run(self, families="2", path=None):
        env_dir = str(self.preserve)
        os.environ["CROSS_FAMILY_PRESERVE_DIR"] = env_dir
        self.addCleanup(os.environ.pop, "CROSS_FAMILY_PRESERVE_DIR", None)
        return run_script("--caller", "claude", "--families", families,
                          "--posture", "read-only", "--brief", str(self.brief),
                          path=path or self.path)

    def test_a_failed_envelope_exits_non_zero(self):
        """TC1. The code itself, not merely that some output appeared."""
        self.assertNotEqual(self._run().returncode, 0)

    def test_the_diagnostic_names_the_family_the_posture_and_the_failure(self):
        """TC2. "Something went wrong" is not actionable; the raw shell error
        alone does not say which of three families produced it."""
        err = self._run().stderr
        self.assertIn("FAILED to build the result envelope", err)
        self.assertIn("read-only", err)
        self.assertRegex(err, r"family:\s+(codex|claude)")
        self.assertIn("envelope construction exited", err)

    def test_the_underlying_error_is_carried_not_replaced(self):
        """The named diagnostic is added to the raw error, never instead of
        it — the raw text is what identifies the actual cause next time."""
        self.assertIn("stub jq: refusing the envelope step", self._run().stderr)

    def test_the_native_output_is_preserved_at_a_printed_path(self):
        """TC3, the half that matters most. In the real incident the verdict
        survived only because a `mktemp` file happened to; the path was never
        printed and recovery was luck. Reading the printed path must yield the
        reviewer's actual content."""
        err = self._run().stderr
        match = re.search(r"native output preserved at: (\S+)", err)
        self.assertIsNotNone(match, f"no preserved path in stderr:\n{err}")
        preserved = Path(match.group(1))
        self.assertTrue(preserved.is_file(), f"{preserved} does not exist")
        self.assertIn("agent_message", preserved.read_text())

    def test_stdout_still_carries_a_row_for_the_failing_family(self):
        """AC4's first half: a family that failed must not simply vanish from
        the output. A consumer reading only stdout would otherwise see two
        envelopes where three were requested and have nothing to notice."""
        env = parse_envelopes(self._run().stdout)[-1]
        self.assertEqual(env["status"], "envelope-error")
        self.assertIsNone(env["report"])
        self.assertIn("native_preserved_at", env)
        # harmonic-forge#1422 AC3: the printf failure record is measured too, so a
        # formatting failure never sends the caller back to a typed number.
        self.assertIsInstance(env["duration_ms"], int)
        self.assertGreaterEqual(env["duration_ms"], 1)

    def test_a_successful_run_is_unchanged(self):
        """TC5. Exit 0, no diagnostic, and the same envelope as today —
        asserted against the ORIGINAL stub PATH, whose jq is the real one."""
        good = make_stub_path(self.tmp.name)
        result = self._run(path=good)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("FAILED to build the result envelope", result.stderr)
        env = parse_envelopes(result.stdout)[-1]
        self.assertEqual(env["status"], "ok")
        self.assertEqual(sorted(env),
                         ["binding", "caller_family", "duration_ms", "exit_code", "family", "native",
                          "posture", "report", "status", "target_family"])
        # harmonic-forge#1422 AC3: the call's own measured wall-clock.
        self.assertIsInstance(env["duration_ms"], int)
        self.assertGreaterEqual(env["duration_ms"], 1)

    def test_duration_ms_measures_the_reviewer_call(self):
        """harmonic-forge#1422 preclose: a constant would pass an `int >= 1`
        check, so a reviewer that takes 400 ms must measure at least that."""
        slow = make_stub_path(self.tmp.name)
        stub_dir = Path(slow.split(os.pathsep)[0])
        for name in ("codex", "claude"):
            stub = stub_dir / name
            stub.write_text(stub.read_text().replace("#!/usr/bin/env bash\n",
                                                     "#!/usr/bin/env bash\nsleep 0.4\n", 1))
        result = self._run(path=slow)
        self.assertEqual(result.returncode, 0, result.stderr)
        envelope = parse_envelopes(result.stdout)[-1]
        # harmonic-forge#1512: also the envelope's own status, so a short run caused
        # by anything but the clock fails with a reason instead of a bare number.
        self.assertEqual(envelope["status"], "ok")
        self.assertGreaterEqual(envelope["duration_ms"], 350)

    def test_a_backward_wall_clock_step_inside_the_span_does_not_change_duration_ms(self):
        """harmonic-forge#1512: the two CI failures. A wall-clock step back inside
        the span measured 232 ms around a 400 ms reviewer (a 170 ms step) and null
        (a step of 400 ms or more) while `duration_ms` was read off `date +%s%3N`.
        The shim steps every second `+%s%3N` read back; the duration must not move.
        Against the wall-clock script this gives 239 and null."""
        for step_ms in (170, 500):
            with self.subTest(step_ms=step_ms):
                slow = make_stub_path(self.tmp.name)
                stub_dir = Path(slow.split(os.pathsep)[0])
                for name in ("codex", "claude"):
                    stub = stub_dir / name
                    stub.write_text(stub.read_text().replace(
                        "#!/usr/bin/env bash\n", "#!/usr/bin/env bash\nsleep 0.4\n", 1))
                counter = Path(self.tmp.name) / f"reads-{step_ms}"
                shim = stub_dir / "date"
                shim.write_text(f"""#!/usr/bin/env bash
if [ "$1" = "+%s%3N" ]; then
  n=$(cat {counter} 2>/dev/null || echo 0); n=$((n+1)); echo "$n" > {counter}
  now=$({shutil.which("date")} +%s%3N)
  if [ $((n % 2)) -eq 0 ]; then now=$((now - {step_ms})); fi
  echo "$now"
else
  exec {shutil.which("date")} "$@"
fi
""")
                shim.chmod(0o755)
                result = self._run(path=slow)
                self.assertEqual(result.returncode, 0, result.stderr)
                envelope = parse_envelopes(result.stdout)[-1]
                self.assertEqual(envelope["status"], "ok")
                self.assertIsNotNone(envelope["duration_ms"])
                self.assertGreaterEqual(envelope["duration_ms"], 350)


class TestCodexGitRepoCheck(unittest.TestCase):
    """harmonic-forge#483 — `codex exec` refuses to run outside a git repo,
    and `probe`'s own contract is an isolated scratch directory, which is not
    one. Reproduced live: `exit=1`, empty stdout, and the whole explanation on
    the stderr the script was discarding.
    """

    SOURCE = SCRIPT.read_text()

    def codex_branch(self) -> str:
        body = self.SOURCE[self.SOURCE.index("invoke_codex() {"):]
        return body[:body.index("\n}")]

    def test_both_branches_that_set_c_also_skip_the_repo_check(self) -> None:
        branch = self.codex_branch()
        for line in ('cd_args=(-C "$cwd" --skip-git-repo-check)',
                     '[ -n "$cwd" ] && cd_args=(-C "$cwd" --skip-git-repo-check)'):
            with self.subTest(line=line):
                self.assertIn(line, branch)

    def test_no_c_is_set_without_the_flag(self) -> None:
        """The invariant, not the two current call sites: a future posture
        that sets `-C` and forgets the flag reintroduces this exactly."""
        for line in self.codex_branch().splitlines():
            if "cd_args=(-C" in line:
                with self.subTest(line=line.strip()):
                    self.assertIn("--skip-git-repo-check", line)

    def test_read_only_still_sets_no_c_at_all(self) -> None:
        """`read-only` inherits the caller's cwd, which is why it never hit
        this. Changing that would give it the same dependency on the caller's
        directory being a repo."""
        branch = self.codex_branch()
        head = branch[:branch.index('if [ "$posture" = probe ]')]
        self.assertIn("cd_args=()", head)

    def test_trust_level_is_not_used_as_the_fix(self) -> None:
        """The near-miss. A `projects."$cwd".trust_level="trusted"` key
        is the fix a reviewer would
        approve on sight, and measured live it still exits 1 with the same
        message — trust level and the git-repo check are separate gates."""
        branch = self.codex_branch()
        verify = branch[branch.index('elif [ "$posture" = verify ]'):]
        self.assertIn("--skip-git-repo-check", verify)
        # harmonic-forge#1769: verify carries no trust key at all; a dotted
        # `--cwd` broke the key's parsing under Codex 0.175.0.
        self.assertNotIn('-c "projects.', verify)


class TestVerifyWebSearchArgv(unittest.TestCase):
    """harmonic-forge#757 AC4 — executed, not read from source: a stub `codex`
    records the argv the script really passes, one argument per line."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Preclose pass 1, row 8: each test seeds its own cache, so a test
        # that resolves (and so rewrites the cache) never changes another's.
        own_cache = patch.dict(os.environ, {
            "HARMONIC_FORGE_MODEL_CACHE_DIR": str(seed_cache(Path(self.tmp.name) / "model-catalog"))})
        own_cache.start()
        self.addCleanup(own_cache.stop)
        self.path = make_stub_path(self.tmp.name)
        self.argv_file = Path(self.tmp.name) / "codex.argv"
        stub = Path(self.tmp.name) / "stubbin" / "codex"
        stub.write_text(
            '#!/usr/bin/env bash\n'
            f'printf "%s\\n" "$@" > "{self.argv_file}"\n'
            f'printf "%s\\n" "$TMPDIR" "$GIT_CEILING_DIRECTORIES" > "{self.argv_file}.env"\n'
            'echo \'{"type":"item.completed","item":{"type":"agent_message",'
            '"text":"{\\"summary\\":\\"stub\\",\\"findings\\":[],\\"assumptions\\":[]}"}}\'\n'
        )
        stub.chmod(0o755)
        self.brief = Path(self.tmp.name) / "brief.md"
        self.brief.write_text("a cold brief\n")

    def codex_argv(self, *args: str) -> list[str]:
        run_script(*args, "--brief", str(self.brief), path=self.path)
        self.assertTrue(self.argv_file.exists(), "codex was never invoked")
        return self.argv_file.read_text().splitlines()

    def test_verify_passes_search_before_exec_and_keeps_every_flag(self) -> None:
        argv = self.codex_argv("--caller", "claude", "--families", "2",
                               "--posture", "verify", "--cwd", self.tmp.name)
        self.assertIn("--search", argv)
        self.assertIn("exec", argv)
        self.assertLess(argv.index("--search"), argv.index("exec"),
                        "`codex exec --search` exits 2; the flag must precede `exec`")
        self.assertIn("--ignore-user-config", argv)
        sandbox = argv.index("--sandbox")
        self.assertEqual(argv[sandbox + 1], "read-only")
        model = argv.index("-m")
        self.assertTrue(argv[model + 1], "the verify model stays pinned")

    def _dotted_verify_argv(self) -> tuple[str, list[str]]:
        cwd = Path(self.tmp.name) / ".worktrees" / "wt.with.dots"
        cwd.mkdir(parents=True)
        return str(cwd), self.codex_argv("--caller", "claude", "--families", "2",
                                         "--posture", "verify", "--cwd", str(cwd))

    def test_verify_with_a_dotted_cwd_passes_no_path_keyed_config(self) -> None:
        """harmonic-forge#1769 AC1: Codex 0.175.0 splits a `-c` key at the
        dot in `.worktrees` and exits 1 before any model call. No `-c` key
        may be a `projects.` key or carry the cwd."""
        cwd, argv = self._dotted_verify_argv()
        values = [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "-c"]
        self.assertTrue(values, "verify still pins its reasoning effort")
        for value in values:
            with self.subTest(value=value):
                key = value.split("=", 1)[0]
                self.assertFalse(key.startswith("projects."), value)
                self.assertNotIn(cwd, key)

    def test_verify_with_a_dotted_cwd_skips_the_repo_check(self) -> None:
        """harmonic-forge#1769 AC2: with no trust key, `--skip-git-repo-check`
        is what lets Codex start in a non-git `--cwd`."""
        cwd, argv = self._dotted_verify_argv()
        self.assertIn("--skip-git-repo-check", argv)
        self.assertEqual(argv[argv.index("-C") + 1], cwd)

    def _envelope(self, *args: str) -> dict:
        result = run_script(*args, "--brief", str(self.brief), path=self.path)
        lines = [ln for ln in result.stdout.splitlines() if ln.startswith("{")]
        self.assertTrue(lines, result.stderr)
        return json.loads(lines[-1])

    def _codex_stub(self, debug_models: str) -> None:
        """A `codex` whose `debug models` runs `debug_models` (shell) and
        logs that it ran; every other call behaves like the setUp stub."""
        self.debug_log = Path(self.tmp.name) / "debug-models.calls"
        stub = Path(self.tmp.name) / "stubbin" / "codex"
        stub.write_text(
            '#!/usr/bin/env bash\n'
            'if [ "$1" = debug ] && [ "$2" = models ]; then\n'
            f'  echo called >> "{self.debug_log}"\n'
            f'  {debug_models}\n'
            'fi\n'
            f'printf "%s\\n" "$@" > "{self.argv_file}"\n'
            'echo \'{"type":"item.completed","item":{"type":"agent_message",'
            '"text":"{\\"summary\\":\\"stub\\",\\"findings\\":[],\\"assumptions\\":[]}"}}\'\n'
        )
        stub.chmod(0o755)

    def _verify_model(self) -> tuple[str, str | None]:
        argv = self.codex_argv("--caller", "claude", "--families", "2",
                               "--posture", "verify", "--cwd", self.tmp.name)
        env = self._envelope("--caller", "claude", "--families", "2",
                             "--posture", "verify", "--cwd", self.tmp.name)
        return argv[argv.index("-m") + 1], env.get("verify_model")

    def test_codex_verify_uses_the_resolved_latest_sol_and_records_it(self) -> None:
        """harmonic-forge#939 AC1: the reviewer is the latest Sol the local
        catalog lists (tools/models/resolve_model.py), recorded in the envelope."""
        catalog = json.dumps({"models": [
            {"slug": "gpt-6-sol", "visibility": "list", "priority": 3, "upgrade": None},
            {"slug": "gpt-6.1-sol", "visibility": "list", "priority": 1, "upgrade": None}]})
        catalog_file = Path(self.tmp.name) / "catalog.json"
        catalog_file.write_text(catalog)
        self._codex_stub(f'cat "{catalog_file}"; exit 0')
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CROSS_FAMILY_VERIFY_MODEL", None)
            self.assertEqual(self._verify_model(), ("gpt-6.1-sol", "gpt-6.1-sol"))

    _TWO_FAMILIES = json.dumps({"models": [
        {"slug": "gpt-6.2-astra", "visibility": "list", "priority": 2, "upgrade": None},
        {"slug": "gpt-6.3-astra", "visibility": "list", "priority": 1, "upgrade": None},
        {"slug": "gpt-6.2-sol", "visibility": "list", "priority": 3, "upgrade": None}]})

    def test_model_selects_the_latest_of_the_named_family(self) -> None:
        """harmonic-forge#2083 AC1: the named family's latest runs and is
        recorded; with no --model the latest Sol runs though Astra is listed."""
        catalog_file = Path(self.tmp.name) / "catalog.json"
        catalog_file.write_text(self._TWO_FAMILIES)
        self._codex_stub(f'cat "{catalog_file}"; exit 0')
        for extra, expected in (((), "gpt-6.2-sol"), (("--model", "sol"), "gpt-6.2-sol"),
                                (("--model", "astra"), "gpt-6.3-astra")):
            with self.subTest(extra=extra):
                args = ("--caller", "claude", "--families", "2", "--posture", "verify",
                        "--cwd", self.tmp.name, *extra)
                argv = self.codex_argv(*args)
                self.assertEqual(argv[argv.index("-m") + 1], expected)
                self.assertEqual(self._envelope(*args).get("verify_model"), expected)

    def test_unresolvable_astra_names_astra_and_never_runs_sol(self) -> None:
        """harmonic-forge#2083: only a Sol answer is cached, and it is not used."""
        self._codex_stub("exit 1")
        result = run_script("--caller", "claude", "--families", "2", "--posture", "verify",
                            "--cwd", self.tmp.name, "--brief", str(self.brief),
                            "--model", "astra", path=self.path)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("the astra catalog lookup failed", result.stderr)
        self.assertFalse(self.argv_file.exists(), "a reviewer ran")

    def test_bad_model_uses_refuse_before_any_reviewer(self) -> None:
        """harmonic-forge#2083 AC2."""
        catalog_file = Path(self.tmp.name) / "catalog.json"
        catalog_file.write_text(self._TWO_FAMILIES)
        self._codex_stub(f'cat "{catalog_file}"; exit 0')
        claude_ran = Path(self.tmp.name) / "claude.ran"
        claude = Path(self.tmp.name) / "stubbin" / "claude"
        claude.write_text(f'#!/usr/bin/env bash\ntouch "{claude_ran}"\n')
        claude.chmod(0o755)
        value = "--model must be sol or astra"
        cases = [("claude", ("--model", v), "", value) for v in ("gpt-6.3-astra", "terra", "Astra", "")]
        cases += [("claude", ("--model",), "", value),
                  ("codex", ("--model", "astra"), "", "only to --caller claude"),
                  ("codex", ("--model", "sol"), "", "only to --caller claude"),
                  ("claude", ("--model", "astra"), "gpt-x-test", "both set"),
                  ("claude", ("--model", "sol"), "gpt-x-test", "both set")]
        for caller, extra, override, message in cases:
            with self.subTest(caller=caller, extra=extra, override=override), \
                    patch.dict(os.environ, {"CROSS_FAMILY_VERIFY_MODEL": override}):
                out = Path(self.tmp.name) / "refused.jsonl"
                out.unlink(missing_ok=True)
                result = run_script("--caller", caller, "--families", "2", "--posture", "verify",
                                    "--cwd", self.tmp.name, "--brief", str(self.brief),
                                    "--out", str(out), *extra, path=self.path)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(message, result.stderr)
                record = json.loads(out.read_text())
                self.assertEqual(record["status"], "process-error")
                self.assertIn(message, record["error"])
                self.assertFalse(self.argv_file.exists(), "codex ran")
                self.assertFalse(claude_ran.exists(), "claude ran")

    def test_codex_verify_falls_back_to_the_cached_model_when_the_resolver_fails(self) -> None:
        """harmonic-forge#1744 AC1/AC3: the last good catalog answer, never a
        hard-coded id, runs and is recorded."""
        self._codex_stub("exit 1")
        self.assertEqual(self._verify_model(), (CACHED_SOL, CACHED_SOL))

    def _no_cache(self) -> dict:
        empty = Path(self.tmp.name) / "no-cache"
        empty.mkdir(exist_ok=True)
        return {"HARMONIC_FORGE_MODEL_CACHE_DIR": str(empty)}

    def test_no_model_and_no_cache_refuses_before_codex_runs(self) -> None:
        """harmonic-forge#1744 (pitch N2): for every posture that runs Codex,
        a failed lookup with no cache writes a process-error envelope naming
        why, and `codex exec` never runs."""
        self._codex_stub("exit 1")
        for posture in ("read-only", "probe", "verify"):
            with self.subTest(posture), patch.dict(os.environ, self._no_cache()):
                out = Path(self.tmp.name) / f"{posture}.jsonl"
                self.argv_file.unlink(missing_ok=True)
                result = run_script("--caller", "claude", "--families", "2", "--posture", posture,
                                    "--cwd", self.tmp.name, "--brief", str(self.brief),
                                    "--out", str(out), path=self.path)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(self.argv_file.exists(), "codex exec ran with no model")
                record = json.loads(out.read_text().splitlines()[-1])
                self.assertEqual(record["status"], "process-error")
                self.assertIn("no Codex model resolvable", record["error"])

    def test_every_codex_posture_passes_the_resolved_model(self) -> None:
        """harmonic-forge#1744 AC2: read-only and probe pin `-m` as verify
        does, so no posture runs the user config's model."""
        catalog_file = Path(self.tmp.name) / "catalog.json"
        catalog_file.write_text(json.dumps({"models": [
            {"slug": "gpt-6.3-sol", "visibility": "list", "priority": 1, "upgrade": None}]}))
        self._codex_stub(f'cat "{catalog_file}"; exit 0')
        for posture in ("read-only", "probe", "verify"):
            with self.subTest(posture):
                argv = self.codex_argv("--caller", "claude", "--families", "2", "--posture", posture,
                                       "--cwd", self.tmp.name)
                self.assertEqual(argv[argv.index("-m") + 1], "gpt-6.3-sol")

    def test_a_cached_fallback_says_so_and_records_one_event(self) -> None:
        """harmonic-forge#1744 AC5: the fallback is on stderr and in one
        `model-catalog` telemetry event, in the test store."""
        store = Path(self.tmp.name) / "telemetry"
        self._codex_stub("exit 1")
        with patch.dict(os.environ, {"HARMONIC_FORGE_TELEMETRY_STORE": str(store)}):
            result = run_script("--caller", "claude", "--families", "2", "--posture", "read-only",
                                "--brief", str(self.brief), path=self.path)
        self.assertIn(f"using cached {CACHED_SOL}", result.stderr)
        events = [json.loads(line) for part in store.rglob("*.jsonl")
                  for line in part.read_text().splitlines()]
        self.assertEqual([(e["source"], e["attrs"]["family"], e["attrs"]["reason"],
                           e["attrs"]["model_used"]) for e in events],
                         [("model-catalog", "sol", "exit", CACHED_SOL)])

    def test_a_resolver_that_prints_nothing_refuses(self) -> None:
        """A resolver that exits 0 with no output must not leave `-m ""`:
        harmonic-forge#1744, the call refuses rather than pick a model."""
        fake_root = Path(self.tmp.name) / "fakeforge"
        (fake_root / "lane").mkdir(parents=True)
        (fake_root / "models").mkdir()
        (fake_root / "models" / "resolve_model.py").write_text("")
        script = fake_root / "lane" / "cross_family_call.sh"
        script.write_text(SCRIPT.read_text())
        for sibling in SCRIPT.parent.iterdir():
            if sibling.name != SCRIPT.name and not (fake_root / "lane" / sibling.name).exists():
                (fake_root / "lane" / sibling.name).symlink_to(sibling)
        env = dict(os.environ, PATH=self.path)
        env.pop("CROSS_FAMILY_VERIFY_MODEL", None)
        result = subprocess.run(["bash", str(script), "--caller", "claude", "--families", "2",
                                 "--posture", "verify", "--cwd", self.tmp.name,
                                 "--brief", str(self.brief)],
                                capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("no Codex model resolvable", result.stderr)
        self.assertFalse(self.argv_file.exists(), "codex ran with an empty model")

    def test_codex_verify_pins_the_reasoning_effort(self) -> None:
        """harmonic-forge#939 preclose: `--ignore-user-config` drops the user's
        effort, and gpt-6.1-sol's catalog default is `low` where gpt-6-sol's
        was `medium`, so the verify run pins `medium` itself."""
        argv = self.codex_argv("--caller", "claude", "--families", "2",
                               "--posture", "verify", "--cwd", self.tmp.name)
        pairs = [argv[i + 1] for i, tok in enumerate(argv[:-1]) if tok == "-c"]
        self.assertIn('model_reasoning_effort="medium"', pairs)

    def test_codex_caller_never_resolves_a_codex_model(self) -> None:
        """A Codex caller is reviewed by Claude, so no `debug models` runs."""
        self._codex_stub("exit 0")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CROSS_FAMILY_VERIFY_MODEL", None)
            run_script("--caller", "codex", "--families", "2", "--posture", "verify",
                       "--cwd", self.tmp.name, "--brief", str(self.brief), path=self.path)
        self.assertFalse(self.debug_log.exists(), "codex debug models ran for a codex caller")

    def test_codex_verify_override_flows_to_argv_and_envelope(self) -> None:
        with patch.dict(os.environ, {"CROSS_FAMILY_VERIFY_MODEL": "gpt-x-test"}):
            argv = self.codex_argv("--caller", "claude", "--families", "2",
                                   "--posture", "verify", "--cwd", self.tmp.name)
            env = self._envelope("--caller", "claude", "--families", "2",
                                 "--posture", "verify", "--cwd", self.tmp.name)
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-x-test")
        self.assertEqual(env.get("verify_model"), "gpt-x-test")

    def test_non_verify_codex_posture_records_no_verify_model(self) -> None:
        env = self._envelope("--caller", "claude", "--families", "2",
                             "--posture", "read-only")
        self.assertNotIn("verify_model", env)

    def test_read_only_posture_gets_no_search(self) -> None:
        argv = self.codex_argv("--caller", "claude", "--families", "2",
                               "--posture", "read-only")
        self.assertNotIn("--search", argv)
        self.assertEqual(argv[0], "exec")

    def test_probe_posture_gets_no_search(self) -> None:
        argv = self.codex_argv("--caller", "claude", "--families", "2",
                               "--posture", "probe", "--cwd", self.tmp.name)
        self.assertNotIn("--search", argv)
        self.assertEqual(argv[0], "exec")

    def test_probe_posture_excludes_tmp_and_tmpdir_as_writable_roots(self) -> None:
        """harmonic-forge#756 TC8: `probe` runs `--sandbox workspace-write`,
        whose `.git` protection would otherwise create an empty host
        `/tmp/.git`. Both keys, each as a `-c` pair, before the prompt."""
        argv = self.codex_argv("--caller", "claude", "--families", "2",
                               "--posture", "probe", "--cwd", self.tmp.name)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "workspace-write")
        for key in ("sandbox_workspace_write.exclude_slash_tmp=true",
                    "sandbox_workspace_write.exclude_tmpdir_env_var=true"):
            with self.subTest(key=key):
                self.assertEqual(argv.count(key), 1)
                self.assertEqual(argv[argv.index(key) - 1], "-c")

    def test_probe_posture_gets_a_writable_tmpdir_with_a_git_ceiling(self) -> None:
        """Preclose finding: with `/tmp` read-only, the probe needs a TMPDIR
        inside its writable `--cwd`, and discovery must stop above it."""
        self.codex_argv("--caller", "claude", "--families", "2",
                        "--posture", "probe", "--cwd", self.tmp.name)
        tmpdir, ceiling = Path(f"{self.argv_file}.env").read_text().splitlines()[:2]
        self.assertEqual(tmpdir, f"{self.tmp.name}/.tmp")
        self.assertTrue(Path(tmpdir).is_dir())
        self.assertEqual(ceiling, tmpdir)

    def test_read_only_and_verify_postures_do_not_get_the_keys(self) -> None:
        """They run `--sandbox read-only`, which has no writable roots."""
        for posture in ("read-only", "verify"):
            with self.subTest(posture=posture):
                extra = ["--cwd", self.tmp.name] if posture == "verify" else []
                argv = self.codex_argv("--caller", "claude", "--families", "2",
                                       "--posture", posture, *extra)
                self.assertFalse(any("sandbox_workspace_write" in a for a in argv))


class TestStderrIsCapturedNotDiscarded(unittest.TestCase):
    SOURCE = SCRIPT.read_text()

    def test_no_invoke_function_swallows_stderr(self) -> None:
        """One discarded line was the entire diagnosis of this issue."""
        for name in ("invoke_claude", "invoke_codex"):
            with self.subTest(function=name):
                body = self.SOURCE[self.SOURCE.index(f"{name}() {{"):]
                body = body[:body.index("\n}")]
                self.assertNotIn("2>/dev/null", body)

    def test_the_dispatch_loop_captures_it_for_every_family(self) -> None:
        for name in ("invoke_claude", "invoke_codex"):
            with self.subTest(family=name):
                self.assertIn(f'{name} "$posture" "$brief" "$cwd" >"$tmp_out" 2>"$tmp_err"',
                              self.SOURCE)

    def test_it_is_captured_rather_than_passed_through(self) -> None:
        """Codex writes `Reading additional input from stdin...` on every
        SUCCESSFUL run, so an unconditional passthrough would put that in
        every envelope."""
        self.assertNotIn('2>&1', self.SOURCE.split("for family in")[1][:2000])

    def test_the_error_envelope_carries_the_stderr(self) -> None:
        envelope = emit_envelope_with_stderr(
            "codex", "probe", 1, "",
            "Not inside a trusted directory and --skip-git-repo-check was not specified.")
        self.assertEqual(envelope["status"], "process-error")
        self.assertIn("--skip-git-repo-check", envelope["stderr"])

    def test_a_success_envelope_carries_no_stderr_field_value(self) -> None:
        """Surfaced on failure only — the success path must stay clean."""
        envelope = emit_envelope_with_stderr("codex", "probe", 1, "", "")
        self.assertIsNone(envelope["stderr"])

    def test_the_fifth_argument_is_optional(self) -> None:
        """Existing callers, including the unit tests that source this
        function in isolation, keep working unchanged."""
        envelope = emit_envelope_with_stderr("codex", "probe", 1, "", None)
        self.assertEqual(envelope["exit_code"], 1)
        self.assertIsNone(envelope["stderr"])


def emit_envelope_with_stderr(family, posture, exit_code, native_text, stderr_text):
    """Call the real `emit_envelope`, optionally with the 5th argument."""
    source = SCRIPT.read_text()
    start = source.index("emit_envelope() {")
    end = source.index("# --- dispatch ---")
    body = "set -euo pipefail\n" + source[start:end]
    with tempfile.TemporaryDirectory() as tmp:
        native = Path(tmp) / "native"
        native.write_text(native_text)
        args = f'"{family}" "{posture}" {exit_code} "{native}"'
        if stderr_text is not None:
            err = Path(tmp) / "err"
            err.write_text(stderr_text)
            args += f' "{err}"'
        script = f"{body}\nemit_envelope {args}\n"
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)


class TestPermittedShapeIsRunnable(unittest.TestCase):
    """harmonic-forge#598 — the shape the deny hook permits must be a shape
    this script accepts.

    Two suites were green while contradicting each other.
    `TestVerifyPosture.test_verify_requires_cwd` above asserts `verify` exits
    2 without `--cwd`; `test_exact_verify_shape_permitted_direct_path` in
    `tools/hooks/test_deny_advisory_subagent_gh_writes.py` asserted the
    permitted shape had no `--cwd`. Both facts were true and their conjunction
    meant the one invocation an advisory subagent was allowed to make could
    only ever print a usage error. Neither suite could see it, because neither
    knew the other existed.

    This test is the seam between them: it reads the allowlist constant out of
    the hook and runs the argv it describes against the real script. It is not
    a restatement of either side — it fails if the hook's shape drifts away
    from the script's argument contract in EITHER direction.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.brief = Path(self.tmp) / "brief.md"
        self.brief.write_text("assumption 1: the sky is blue\n")
        self.scratch = Path(self.tmp) / "scratch"
        self.scratch.mkdir()

    def _hook_module(self):
        import importlib.util

        hook = SCRIPT.resolve().parent.parent / "hooks" / "deny_advisory_subagent_gh_writes.py"
        spec = importlib.util.spec_from_file_location("_xf_deny_hook", hook)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _permitted_argv(self) -> list[str]:
        """The argv the hook permits, built from its own constants rather than
        retyped here — a copy would drift silently, which is the defect."""
        module = self._hook_module()
        head = next(h for h in module._CROSS_FAMILY_PERMITTED_HEADS if h[1] == "claude")
        argv = list(head) + [str(self.brief)]
        for flag in module._CROSS_FAMILY_TRAILING_ARGS:
            argv.append(flag)
            argv.append(str(self.scratch))
        return argv

    def test_the_hook_still_permits_the_argv_this_test_runs(self):
        """Guards the guard: if the allowlist's shape changes such that the
        argv assembled above is no longer what it permits, this test's
        premise is void and it must say so rather than pass vacuously."""
        module = self._hook_module()
        argv = self._permitted_argv()
        self.assertTrue(
            module._cross_family_permitted([str(SCRIPT), *argv]),
            f"the hook no longer permits the argv under test: {argv}",
        )

    def test_the_permitted_shape_is_a_runnable_shape(self):
        argv = self._permitted_argv()
        result = run_script(*argv, path=make_stub_path(self.tmp))
        self.assertNotEqual(
            2,
            result.returncode,
            "the hook-permitted argv was rejected as a usage error by the "
            f"script itself: {result.stderr}",
        )
        self.assertNotIn("Usage:", result.stderr)
        self.assertEqual(0, result.returncode, result.stderr)
        envelope = json.loads(result.stdout.strip())
        self.assertEqual("codex", envelope["family"])
        self.assertEqual("verify", envelope["posture"])


class TestIssueFormRefusedBeforeTheCall(unittest.TestCase):
    """harmonic-forge#1807: an --issue the preclose binding check cannot
    normalize refuses before any model or ledger call, through abort_preflight,
    so the --out envelope names the reason.

    A `python3` shim on PATH records every python3 argv the script makes, then
    execs the real interpreter, so the tests assert what reached python (the
    normalizer's program text, the ledger call), not only what it left behind
    (preclose pass 2 survivors 3 and 4)."""

    REAL_PYTHON = shutil.which("python3")

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = make_stub_path(self.tmp.name)
        stubbin = Path(self.tmp.name) / "stubbin"
        self.ran = Path(self.tmp.name) / "codex.ran"
        stub = stubbin / "codex"
        stub.write_text(
            '#!/usr/bin/env bash\n'
            f'touch "{self.ran}"\n'
            'echo \'{"type":"item.completed","item":{"type":"agent_message",'
            '"text":"{\\"summary\\":\\"stub\\",\\"findings\\":[],\\"assumptions\\":[]}"}}\'\n'
        )
        stub.chmod(0o755)
        self.calls_dir = Path(self.tmp.name) / "python-calls"
        self.calls_dir.mkdir()
        shim = stubbin / "python3"
        shim.write_text(
            '#!/bin/bash\n'
            f'f="$(mktemp "{self.calls_dir}/call.XXXXXX")"\n'
            'printf \'%s\\0\' "$@" >"$f"\n'
            f'exec "{self.REAL_PYTHON}" "$@"\n'
        )
        shim.chmod(0o755)
        self.brief = Path(self.tmp.name) / "brief.md"
        self.brief.write_text("a cold brief\n")
        self.out = Path(self.tmp.name) / "env.json"

    def python_calls(self) -> list[list[bytes]]:
        return [f.read_bytes().split(b"\0")[:-1] for f in sorted(self.calls_dir.iterdir())]

    def normalizer_program(self) -> bytes:
        programs = [argv[argv.index(b"-c") + 1] for argv in self.python_calls()
                    if b"-c" in argv and b"xf_envelope" in argv[argv.index(b"-c") + 1]]
        self.assertEqual(len(programs), 1, programs)
        return programs[0]

    def ledger_called(self) -> bool:
        return any(arg.endswith(b"xf_ledger.py") for argv in self.python_calls() for arg in argv)

    def call(self, issue: str, script: Path = SCRIPT) -> subprocess.CompletedProcess:
        for f in self.calls_dir.iterdir():
            f.unlink()
        self.ran.unlink(missing_ok=True)
        env = dict(os.environ, PATH=self.path)
        return subprocess.run(
            ["bash", str(script), "--caller", "claude", "--families", "2", "--posture", "verify",
             "--cwd", self.tmp.name, "--brief", str(self.brief), "--out", str(self.out),
             "--issue", issue],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env)

    def assert_refused(self, result: subprocess.CompletedProcess, reason: str,
                       folder: str = "_unkeyed") -> None:
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertFalse(self.ran.exists(), "the model ran before the refusal")
        out_bytes = self.out.read_bytes()
        lines = out_bytes.decode("utf-8").splitlines()
        self.assertEqual(len(lines), 1, "the --out record is one line")
        record = json.loads(lines[0])
        self.assertEqual(record["status"], "process-error")
        self.assertIn(reason, record["error"])
        # harmonic-forge#2069 AC6: the refusal reaches the ledger. Matched by
        # this call's id in the folder `xf_ledger.issue_dir` gives, never by
        # folder non-emptiness (the suite shares one XF_LEDGER_ROOT).
        call_id = record["binding"]["call_id"]
        entry = Path(os.environ["XF_LEDGER_ROOT"]) / folder / f"{call_id}.jsonl"
        self.assertTrue(entry.is_file(), f"no ledger entry {entry}")
        self.assertEqual(entry.read_bytes(), out_bytes)

    def test_unnormalizable_issue_refuses(self) -> None:
        for issue in ("1806", "#5", "X99"):
            with self.subTest(issue=issue):
                self.assert_refused(self.call(issue), "is not F123 or owner/repo#N")

    def test_normalizable_issue_proceeds(self) -> None:
        for issue in ("F1806", "vitalharmony/harmonic-forge#1806", " F1806", "f1806"):
            with self.subTest(issue=issue):
                result = self.call(issue)
                self.assertNotIn("harmonic-forge#1807", result.stderr)
                self.assertTrue(self.ran.exists(), result.stderr)
                self.assertTrue(self.ledger_called(), "a proceeding call reaches the ledger")

    def test_absent_issue_proceeds(self) -> None:
        env = dict(os.environ, PATH=self.path)
        result = subprocess.run(
            ["bash", str(SCRIPT), "--caller", "claude", "--families", "2", "--posture", "verify",
             "--cwd", self.tmp.name, "--brief", str(self.brief)],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env)
        self.assertNotIn("harmonic-forge#1807", result.stderr)
        self.assertTrue(self.ran.exists(), result.stderr)

    def test_the_value_is_never_code(self) -> None:
        """The normalizer's program text is the same for any two values and
        holds neither: a splice in any quoting style changes it."""
        programs = []
        for issue in ("X99", "F1806'\"\"\"$(x)"):
            with self.subTest(issue=issue):
                self.call(issue)
                program = self.normalizer_program()
                self.assertNotIn(issue.encode(), program)
                argv = next(a for a in self.python_calls() if program in a)
                self.assertIn(issue.encode(), argv, "the value reaches python as its own argument")
                programs.append(program)
        self.assertEqual(programs[0], programs[1])

    def test_a_refusal_record_is_one_utf8_json_line(self) -> None:
        for issue in ("F1806\nF1807", "X\t99", "1806\r", "X99\udcff"):
            with self.subTest(issue=repr(issue)):
                self.assert_refused(self.call(issue), "is not F123 or owner/repo#N")

    def plant(self, module: str) -> Path:
        fake_lane = Path(self.tmp.name) / "fakeforge" / "lane"
        fake_lane.mkdir(parents=True, exist_ok=True)
        script = fake_lane / SCRIPT.name
        script.write_text(SCRIPT.read_text())
        for sibling in SCRIPT.parent.iterdir():
            if sibling.name not in (SCRIPT.name, "xf_envelope.py", "__pycache__") \
                    and not (fake_lane / sibling.name).exists():
                (fake_lane / sibling.name).symlink_to(sibling)
        (fake_lane / "xf_envelope.py").write_text(module)
        return script

    def test_a_failed_check_refuses(self) -> None:
        script = self.plant("raise ImportError('planted')\n")
        # The planted lane's xf_ledger.py is a symlink to the real one, which
        # imports the real normalizer, so the entry is keyed.
        self.assert_refused(self.call("F1806", script=script), "the --issue check could not run",
                            folder="vitalharmony__harmonic-forge__1806")

    def test_normalizer_output_never_accepts(self) -> None:
        script = self.plant(
            "import sys\n"
            "print('noise')\n"
            "sys.stderr.write('SyntaxWarning: planted\\n')\n"
            "def normalized_issue(value):\n"
            "    print('vitalharmony/harmonic-forge#1')\n"
            "    return None\n")
        self.assert_refused(self.call("X99", script=script), "is not F123 or owner/repo#N")


class PreflightAbortLedger2069(unittest.TestCase):
    """harmonic-forge#2069: a call refused at preflight files its process-error
    envelope in the cross-family ledger, with or without --out, and the abort
    itself (exit 2, reason line, --out) is unchanged. Each test has its own
    XF_LEDGER_ROOT; every assertion matches the entry by call id."""

    REPO = str(SCRIPT.parent.parent.parent)

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "ledger"
        self.path = make_stub_path(self.tmp.name)
        self.brief = Path(self.tmp.name) / "brief.md"
        self.brief.write_text("a cold brief\n")
        self.outdir = Path(self.tmp.name) / "outdir"
        self.outdir.mkdir()
        self.out = self.outdir / "env.json"

    def run_abort(self, *, caller: str = "bogus", brief: str | None = None, issue: str = "F2064",
                  out: bool = True, root: Path | None = None) -> subprocess.CompletedProcess:
        argv = ["bash", str(SCRIPT), "--caller", caller, "--families", "2", "--posture", "verify",
                "--brief", brief if brief is not None else str(self.brief),
                "--cwd", self.REPO, "--issue", issue]
        if out:
            argv += ["--out", str(self.out)]
        env = dict(os.environ, PATH=self.path, XF_LEDGER_ROOT=str(root or self.root))
        return subprocess.run(argv, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env=env, timeout=60)

    def only_entry(self, folder: str) -> Path:
        found = sorted((self.root / folder).glob("*.jsonl"))
        self.assertEqual(len(found), 1, found)
        return found[0]

    def test_ac1_the_entry_holds_the_out_envelope_byte_for_byte(self) -> None:
        result = self.run_abort()
        self.assertEqual(result.returncode, 2, result.stderr)
        out_bytes = self.out.read_bytes()
        record = json.loads(out_bytes)
        self.assertEqual(record["status"], "process-error")
        entry = self.root / "vitalharmony__harmonic-forge__2064" / f"{record['binding']['call_id']}.jsonl"
        self.assertEqual(entry.read_bytes(), out_bytes)
        self.assertEqual(entry.with_suffix(".brief").read_bytes(), b"a cold brief\n")

    def test_ac1_an_unreadable_issue_is_filed_unkeyed(self) -> None:
        result = self.run_abort(caller="claude", issue="X99")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("is not F123 or owner/repo#N", result.stderr)
        out_bytes = self.out.read_bytes()
        call_id = json.loads(out_bytes)["binding"]["call_id"]
        self.assertEqual((self.root / "_unkeyed" / f"{call_id}.jsonl").read_bytes(), out_bytes)

    def test_ac2_with_no_out_the_entry_is_still_written(self) -> None:
        before = sorted(p.name for p in Path(self.tmp.name).rglob("*") if "ledger" not in p.parts)
        result = self.run_abort(out=False)
        self.assertEqual(result.returncode, 2, result.stderr)
        record = json.loads(self.only_entry("vitalharmony__harmonic-forge__2064").read_bytes())
        self.assertEqual(record["status"], "process-error")
        self.assertIn("--caller must be claude or codex", record["error"])
        self.assertFalse(self.out.exists())
        after = sorted(p.name for p in Path(self.tmp.name).rglob("*") if "ledger" not in p.parts)
        self.assertEqual(before, after, "nothing but the ledger was written")

    def test_ac3_a_missing_brief_is_filed_with_a_zero_byte_brief(self) -> None:
        missing = str(Path(self.tmp.name) / "no-such-brief.md")
        for out in (True, False):
            with self.subTest(out=out):
                shutil.rmtree(self.root, ignore_errors=True)
                result = self.run_abort(caller="claude", brief=missing, out=out)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("--brief PATH must name", result.stderr)
                entry = self.only_entry("vitalharmony__harmonic-forge__2064")
                self.assertEqual(entry.with_suffix(".brief").read_bytes(), b"")
                if out:
                    self.assertEqual(entry.read_bytes(), self.out.read_bytes())
                with patch.dict(os.environ, {"XF_LEDGER_ROOT": str(self.root)}):
                    read = list(_xf_ledger().entries("F2064"))
                self.assertEqual([(p.name, b) for p, _r, b in read], [(entry.name, b"")])

    def test_ac4_a_failed_ledger_write_leaves_the_abort_unchanged(self) -> None:
        good = self.run_abort()
        good_out = json.loads(self.out.read_bytes())
        self.out.unlink()
        blocker = Path(self.tmp.name) / "not-a-dir"
        blocker.write_text("a file, so the ledger cannot write under it\n")
        bad = self.run_abort(root=blocker)
        self.assertEqual(bad.returncode, 2)
        self.assertIn("cross_family_call: --caller must be claude or codex", bad.stderr)
        self.assertIn("ledger not written", bad.stderr)
        extra = [line for line in bad.stderr.splitlines()
                 if line not in good.stderr.splitlines() and "ledger not written" not in line]
        self.assertEqual(extra, [], "a failed write adds only the ledger-not-written line")
        bad_out = json.loads(self.out.read_bytes())
        for key in ("status", "exit_code", "error"):
            self.assertEqual(bad_out[key], good_out[key])
        self.assertEqual(sorted(p.name for p in self.outdir.iterdir()), ["env.json"],
                         "no temp file is left beside --out")

    def test_ac4_a_ledger_process_that_fails_leaves_the_abort_unchanged(self) -> None:
        fake_lane = Path(self.tmp.name) / "fakeforge" / "lane"
        fake_lane.mkdir(parents=True)
        script = fake_lane / SCRIPT.name
        script.write_text(SCRIPT.read_text())
        for sibling in SCRIPT.parent.iterdir():
            if sibling.name not in (SCRIPT.name, "xf_ledger.py", "__pycache__"):
                (fake_lane / sibling.name).symlink_to(sibling)
        (fake_lane / "xf_ledger.py").write_text("import sys\nsys.exit(3)\n")
        argv = ["bash", str(script), "--caller", "bogus", "--families", "2", "--posture", "verify",
                "--brief", str(self.brief), "--cwd", self.REPO, "--issue", "F2064",
                "--out", str(self.out)]
        env = dict(os.environ, PATH=self.path, XF_LEDGER_ROOT=str(self.root))
        result = subprocess.run(argv, capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, env=env, timeout=60)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stderr.splitlines(),
                         ["cross_family_call: --caller must be claude or codex",
                          "cross_family_call: ledger not written (exit 3)"])
        self.assertEqual(json.loads(self.out.read_bytes())["status"], "process-error")
        self.assertEqual(sorted(p.name for p in self.outdir.iterdir()), ["env.json"])
        self.assertFalse(self.root.exists())

    def test_ac5_a_preflight_abort_entry_is_never_a_finding(self) -> None:
        result = self.run_abort()
        self.assertEqual(result.returncode, 2, result.stderr)
        head = json.loads(self.out.read_bytes())["binding"]["head_sha"]
        self.assertRegex(head or "", r"^[0-9a-f]{40}$", "the abort's binding carries the head")
        with patch.dict(os.environ, {"XF_LEDGER_ROOT": str(self.root)}):
            ledger = _xf_ledger()
            self.assertEqual(len(list(ledger.entries("F2064"))), 1)
            for diff in (b"", b"a cold brief", b"unrelated"):
                with self.subTest(diff=diff):
                    self.assertIsNone(ledger.blocking_read("F2064", head, diff, lambda r: "finding"))
                    self.assertIsNone(ledger.blocking_read("F2064", "0" * 40, diff, lambda r: "finding"))


class PreflightAbortLedgerPass1(PreflightAbortLedger2069):
    """harmonic-forge#2069 preclose pass 1 survivors
    (issuecomment-7929969436): every refusal still files one entry, promptly,
    with only the reason line and at most one ledger-not-written line."""

    def fake_lane(self, ledger_src: str | None = None) -> Path:
        """The script copied beside its real siblings, with `xf_ledger.py`
        replaced by `ledger_src` when given."""
        fake_lane = Path(self.tmp.name) / "fakeforge" / "lane"
        fake_lane.mkdir(parents=True)
        script = fake_lane / SCRIPT.name
        script.write_text(SCRIPT.read_text())
        for sibling in SCRIPT.parent.iterdir():
            if sibling.name in (SCRIPT.name, "__pycache__"):
                continue
            if sibling.name == "xf_ledger.py" and ledger_src is not None:
                (fake_lane / sibling.name).write_text(ledger_src)
            else:
                (fake_lane / sibling.name).symlink_to(sibling)
        return script

    def run_script(self, script: Path, *extra: str, env_extra: dict | None = None,
                   path: str | None = None) -> subprocess.CompletedProcess:
        argv = ["bash", str(script), "--caller", "bogus", "--families", "2", "--posture",
                "verify", "--cwd", self.REPO, *extra]
        env = dict(os.environ, PATH=path or self.path, XF_LEDGER_ROOT=str(self.root),
                   **(env_extra or {}))
        return subprocess.run(argv, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env=env, timeout=60)

    def test_finding1_a_fifo_brief_is_filed_at_once_with_a_zero_byte_brief(self) -> None:
        fifo = Path(self.tmp.name) / "brief.fifo"
        os.mkfifo(fifo)
        start = time.monotonic()
        result = self.run_abort(caller="claude", brief=str(fifo))
        self.assertLess(time.monotonic() - start, 3.0, "the abort does not wait on the brief")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stderr.splitlines(),
                         ["cross_family_call: --brief PATH must name an existing, readable, "
                          "non-empty file"])
        entry = self.only_entry("vitalharmony__harmonic-forge__2064")
        self.assertEqual(entry.read_bytes(), self.out.read_bytes())
        self.assertEqual(entry.with_suffix(".brief").read_bytes(), b"")

    def test_finding1_a_mode_000_brief_is_filed_with_a_zero_byte_brief(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root reads a mode-000 file")
        locked = Path(self.tmp.name) / "locked.md"
        locked.write_text("secret\n")
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o600)
        result = self.run_abort(caller="claude", brief=str(locked))
        self.assertEqual(result.returncode, 2, result.stderr)
        entry = self.only_entry("vitalharmony__harmonic-forge__2064")
        self.assertEqual(entry.with_suffix(".brief").read_bytes(), b"")

    def test_finding2_a_ledger_hung_past_its_bound_adds_one_line_and_ends(self) -> None:
        script = self.fake_lane("import time\ntime.sleep(60)\n")
        start = time.monotonic()
        result = self.run_script(script, "--brief", str(self.brief), "--issue", "F2064",
                                 "--out", str(self.out))
        self.assertLess(time.monotonic() - start, 15.0, "the bound holds")
        self.assertEqual(result.returncode, 2, result.stderr)
        lines = result.stderr.splitlines()
        self.assertEqual(lines[0], "cross_family_call: --caller must be claude or codex")
        self.assertEqual(len(lines), 2, lines)
        self.assertRegex(lines[1], r"^cross_family_call: ledger not written \(exit \d+\)$")
        self.assertEqual(json.loads(self.out.read_bytes())["status"], "process-error")

    def test_finding2_with_no_timeout_on_path_the_ledger_is_still_written(self) -> None:
        bare = Path(self.tmp.name) / "bare-bin"
        bare.mkdir()
        for folder in self.path.split(os.pathsep):
            if not os.path.isdir(folder):
                continue
            for name in os.listdir(folder):
                target = bare / name
                if name != "timeout" and not os.path.lexists(target):
                    target.symlink_to(Path(folder) / name)
        result = self.run_abort()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.out.unlink()
        shutil.rmtree(self.root)
        result = self.run_script(SCRIPT, "--brief", str(self.brief), "--issue", "F2064",
                                 "--out", str(self.out), path=str(bare))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self.only_entry("vitalharmony__harmonic-forge__2064").read_bytes(),
                         self.out.read_bytes())

    def test_finding3_an_unwritable_out_still_files_the_entry(self) -> None:
        locked = Path(self.tmp.name) / "ro"
        locked.mkdir()
        locked.chmod(0o555)
        self.addCleanup(locked.chmod, 0o755)
        result = self.run_script(SCRIPT, "--brief", str(self.brief), "--issue", "F2064",
                                 "--out", str(locked / "env.json"))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stderr.splitlines(),
                         ["cross_family_call: --caller must be claude or codex"])
        record = json.loads(self.only_entry("vitalharmony__harmonic-forge__2064").read_bytes())
        self.assertEqual(record["status"], "process-error")

    def test_finding3_an_unusable_tmpdir_files_the_entry(self) -> None:
        for caller in ("bogus", "claude"):
            with self.subTest(caller=caller):
                shutil.rmtree(self.root, ignore_errors=True)
                argv = ["bash", str(SCRIPT), "--caller", caller, "--families", "2", "--posture",
                        "verify", "--cwd", self.REPO, "--brief", str(self.brief),
                        "--issue", "F2064"]
                env = dict(os.environ, PATH=self.path, XF_LEDGER_ROOT=str(self.root),
                           TMPDIR=str(Path(self.tmp.name) / "no-such-tmp"),
                           CROSS_FAMILY_VERIFY_MODEL="stub-model")
                result = subprocess.run(argv, capture_output=True, text=True,
                                        stdin=subprocess.DEVNULL, env=env, timeout=60)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                self.only_entry("vitalharmony__harmonic-forge__2064")

    def test_finding4_a_brief_or_issue_starting_with_a_dash_is_a_value(self) -> None:
        dash_brief = Path(self.tmp.name) / "-b.md"
        dash_brief.write_text("a cold brief\n")
        result = subprocess.run(
            ["bash", str(SCRIPT), "--caller", "bogus", "--families", "2", "--posture", "verify",
             "--cwd", self.REPO, "--brief", "-b.md", "--issue", "F2064", "--out", str(self.out)],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, cwd=self.tmp.name,
            env=dict(os.environ, PATH=self.path, XF_LEDGER_ROOT=str(self.root)), timeout=60)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stderr.splitlines(),
                         ["cross_family_call: --caller must be claude or codex"])
        self.assertEqual(self.only_entry("vitalharmony__harmonic-forge__2064").read_bytes(),
                         self.out.read_bytes())
        # `-x`, not `-5`: argparse accepts a negative number as a separate value.
        result = self.run_abort(issue="-x")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stderr.splitlines(),
                         ["cross_family_call: --issue is not F123 or owner/repo#N (harmonic-forge#1807)"])
        self.assertEqual(self.only_entry("_unkeyed").read_bytes(), self.out.read_bytes())

    def test_finding5_a_failed_write_leaves_the_whole_out_envelope_unchanged(self) -> None:
        self.run_abort()
        good = json.loads(self.out.read_bytes())
        self.out.unlink()
        script = self.fake_lane("import sys\nsys.exit(3)\n")
        self.run_script(script, "--brief", str(self.brief), "--issue", "F2064",
                        "--out", str(self.out))
        bad = json.loads(self.out.read_bytes())
        self.assertIsInstance(bad["binding"], dict)
        self.assertEqual(sorted(bad), sorted(good))
        self.assertEqual(sorted(bad["binding"]), sorted(good["binding"]))
        for key in ("status", "exit_code", "error"):
            self.assertEqual(bad[key], good[key])

    def test_finding5_with_no_out_no_temp_file_is_left_in_tmpdir(self) -> None:
        tmpdir = Path(self.tmp.name) / "own-tmp"
        tmpdir.mkdir()
        result = self.run_script(SCRIPT, "--brief", str(self.brief), "--issue", "F2064",
                                 env_extra={"TMPDIR": str(tmpdir)})
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(list(tmpdir.iterdir()), [])

    def test_finding6_a_newline_tab_or_cr_in_the_reason_keeps_the_envelope_json(self) -> None:
        # The reasons that carry a brief path (`cannot snapshot --brief <path>`)
        # need a failing `cp`, so the script's own process_error_line is run.
        reason = 'cannot snapshot --brief /x/a\nb\tc\rd "q" \\e'
        probe = ('eval "$(sed -n \'/^process_error_line() {/,/^}/p\' "$1")"; '
                 'binding_json=null; process_error_line "$2"')
        result = subprocess.run(["bash", "-c", probe, "_", str(SCRIPT), reason],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertEqual(json.loads(result.stdout)["error"], reason)


class PreflightAbortLedgerPass2(PreflightAbortLedgerPass1):
    """harmonic-forge#2069 sticky-wicket PATCH (issuecomment-7931037447) on
    preclose pass 2's survivors 2 and 3."""

    def test_survivor3_a_ledger_ignoring_term_is_killed_with_no_job_status_line(self) -> None:
        script = self.fake_lane("import signal, time\n"
                                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                                "time.sleep(60)\n")
        start = time.monotonic()
        result = self.run_script(script, "--brief", str(self.brief), "--issue", "F2064",
                                 "--out", str(self.out))
        self.assertLess(time.monotonic() - start, 15.0, "the bound holds")
        self.assertEqual(result.returncode, 2, result.stderr)
        # GNU timeout exits 137 after its KILL, the uutils one (Ubuntu 26.04) 124.
        reason, bound = result.stderr.splitlines()
        self.assertEqual(reason, "cross_family_call: --caller must be claude or codex")
        self.assertIn(bound, ["cross_family_call: ledger not written (exit 137)",
                              "cross_family_call: ledger not written (exit 124)"])
        self.assertEqual(json.loads(self.out.read_bytes())["status"], "process-error")

    def test_a_timeout_that_refuses_non_utf8_arguments_still_files_the_refusal(self) -> None:
        # The uutils `timeout` exits 125 on a non-UTF-8 argument, before the child runs.
        shim = Path(self.tmp.name) / "utf8-only"
        shim.mkdir()
        (shim / "timeout").write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "try:\n    [a.encode() for a in sys.argv]\n"
            "except UnicodeEncodeError:\n    sys.exit(125)\n"
            f"os.execv({shutil.which('timeout')!r}, ['timeout', *sys.argv[1:]])\n")
        (shim / "timeout").chmod(0o755)
        odd = Path(self.tmp.name) / "b\udcff.md"
        odd.write_text("a cold brief\n")
        for brief, issue, folder, filed in (
                (self.brief, "X99\udcff", "_unkeyed", b"a cold brief\n"),
                (odd, "F2064", "vitalharmony__harmonic-forge__2064", b"")):
            with self.subTest(brief=ascii(str(brief)), issue=ascii(issue)):
                result = self.run_script(SCRIPT, "--brief", str(brief), "--issue", issue,
                                         "--out", str(self.out), path=f"{shim}:{self.path}")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertNotIn("ledger not written", result.stderr)
                entry = self.only_entry(folder)
                self.assertEqual(entry.read_bytes(), self.out.read_bytes())
                self.assertEqual(entry.with_suffix(".brief").read_bytes(), filed)

    def test_survivor2_a_term_during_the_ledger_wait_strands_no_temp_file(self) -> None:
        waiting = Path(self.tmp.name) / "ledger-waiting"
        script = self.fake_lane(f"import pathlib, time\npathlib.Path({str(waiting)!r}).touch()\ntime.sleep(60)\n")
        outdir = self.out.parent
        tmpdir = Path(self.tmp.name) / "own-tmp"
        tmpdir.mkdir()
        before = set(outdir.iterdir())
        env = dict(os.environ, PATH=self.path, XF_LEDGER_ROOT=str(self.root), TMPDIR=str(tmpdir))
        proc = subprocess.Popen(
            ["bash", str(script), "--caller", "bogus", "--families", "2", "--posture", "verify",
             "--cwd", self.REPO, "--brief", str(self.brief), "--issue", "F2064",
             "--out", str(self.out)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=env)
        deadline = time.monotonic() + 30
        while not waiting.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(waiting.exists(), "the ledger wait was reached")
        proc.terminate()
        proc.wait(timeout=30)
        self.assertEqual(set(outdir.iterdir()) - before, set())
        self.assertEqual(list(tmpdir.iterdir()), [])


class PreflightAbortLedgerReforge1(PreflightAbortLedgerPass1):
    """harmonic-forge#2069 reforge pass 1: more refusals that filed no entry."""

    def shim(self, name: str, body: str) -> str:
        folder = Path(self.tmp.name) / f"shim-{name}"
        folder.mkdir()
        (folder / name).write_text(body)
        (folder / name).chmod(0o755)
        return f"{folder}:{self.path}"

    def refused_claude_call(self, brief: Path, path: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(SCRIPT), "--caller", "claude", "--families", "2", "--posture", "verify", "--cwd", self.REPO,
             "--brief", str(brief), "--issue", "F2064", "--out", str(self.out)],
            capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL, timeout=60,
            env=dict(os.environ, PATH=path or self.path, XF_LEDGER_ROOT=str(self.root),
                     CROSS_FAMILY_VERIFY_MODEL="stub-model"))

    def assert_filed(self, result: subprocess.CompletedProcess, reason: str) -> None:
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertNotIn("ledger not written", result.stderr)
        self.assertEqual(json.loads(self.out.read_bytes())["error"], reason)
        self.assertEqual(self.only_entry("vitalharmony__harmonic-forge__2064").read_bytes(), self.out.read_bytes())

    def test_a_whitespace_only_brief_is_filed(self) -> None:
        # Unicode spaces are blank in a UTF-8 locale (reforge pass 2 survivor 2).
        for text in ("  \n\t\n", "\u2003\u3000\n"):
            with self.subTest(text=ascii(text)), patch.dict(os.environ, {"LC_ALL": "C.UTF-8"}):
                shutil.rmtree(self.root, ignore_errors=True)
                self.brief.write_text(text, encoding="utf-8")
                result = self.refused_claude_call(self.brief)
                self.assert_filed(result, "the prompt could not be built: --brief is unreadable or empty "
                                          "at dispatch; nothing to review")
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)

    def test_an_unwritable_stderr_loses_neither_record(self) -> None:
        # Reforge pass 2 survivor 1: the reason line itself cannot be written.
        argv = ["bash", str(SCRIPT), "--caller", "bogus", "--families", "2", "--posture", "verify", "--cwd", self.REPO,
                "--brief", str(self.brief), "--issue", "F2064", "--out", str(self.out)]
        env = dict(os.environ, PATH=self.path, XF_LEDGER_ROOT=str(self.root))
        for case in ("dead reader", "closed"):
            with self.subTest(case=case):
                shutil.rmtree(self.root, ignore_errors=True)
                self.out.unlink(missing_ok=True)
                reader, writer = os.pipe()
                os.close(reader)
                run = argv if case == "dead reader" else ["bash", "-c", 'exec "$@" 2>&-', "_", *argv]
                result = subprocess.run(run, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=writer,
                                        restore_signals=True, env=env, timeout=60)
                os.close(writer)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(self.only_entry("vitalharmony__harmonic-forge__2064").read_bytes(),
                                 self.out.read_bytes())

    def test_a_reason_with_a_control_or_non_utf8_byte_is_filed(self) -> None:
        path = self.shim("cp", "#!/bin/sh\nexit 1\n")
        for name, shown in (("esc\x1b.md", "esc?.md"), ("odd\udcff.md", "odd?.md"), ("caf\u00e9.md", "caf\u00e9.md")):
            with self.subTest(name=ascii(name)):
                shutil.rmtree(self.root, ignore_errors=True)
                brief = Path(self.tmp.name) / name
                brief.write_text("a cold brief\n")
                self.assert_filed(self.refused_claude_call(brief, path),
                                  f"cannot snapshot --brief {self.tmp.name}/{shown}")

    def test_a_result_file_that_cannot_be_created_is_filed(self) -> None:
        real = shutil.which("mktemp")
        path = self.shim("mktemp", f'#!/bin/sh\n[ "$1" = -p ] && exit 1\nexec {real} "$@"\n')
        self.assert_filed(self.refused_claude_call(self.brief, path), "cannot create the result file")

    def test_a_closed_stderr_reader_does_not_lose_the_out_envelope(self) -> None:
        script = self.fake_lane("import sys, time\ntime.sleep(1)\nsys.exit(3)\n")
        proc = subprocess.Popen(
            ["bash", str(script), "--caller", "bogus", "--families", "2", "--posture", "verify", "--cwd", self.REPO,
             "--brief", str(self.brief), "--issue", "F2064", "--out", str(self.out)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, restore_signals=True,
            env=dict(os.environ, PATH=self.path, XF_LEDGER_ROOT=str(self.root)))
        self.assertIn(b"--caller must be", proc.stderr.readline())
        proc.stderr.close()
        self.assertEqual(proc.wait(timeout=30), 2)
        self.assertEqual(json.loads(self.out.read_bytes())["status"], "process-error")

    def test_cdpath_does_not_break_a_relative_call(self) -> None:
        result = subprocess.run(
            ["bash", "tools/lane/cross_family_call.sh", "--caller", "bogus", "--families", "2", "--posture", "verify",
             "--cwd", self.REPO, "--brief", str(self.brief), "--issue", "F2064", "--out", str(self.out)],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, cwd=self.REPO, timeout=60,
            env=dict(os.environ, PATH=self.path, XF_LEDGER_ROOT=str(self.root), CDPATH="."))
        self.assert_filed(result, "--caller must be claude or codex")


def _xf_ledger():
    """The real xf_ledger module, imported from this lane folder."""
    if str(SCRIPT.parent) not in sys.path:
        sys.path.insert(0, str(SCRIPT.parent))
    import xf_ledger  # noqa: PLC0415
    return xf_ledger


class StdinPromptTests(unittest.TestCase):
    """harmonic-forge#857: every reviewer CLI reads the prompt on stdin, never
    as an argument. Linux caps one argument at 128 KiB, so a brief embedding a
    large diff died with `Argument list too long` before the review began.
    Behavioral: a recording stub per family drains stdin to EOF and records it
    and its own argv; the brief is 300 KiB."""

    BRIEF_BYTES = 300 * 1024
    CONTRACT_TAIL = 'If you find nothing, reply {"summary": "no defect found", "findings": []}.'

    REPLY = {
        "codex": 'echo \'{"type":"item.completed","item":{"type":"agent_message",'
                 '"text":"{\\"summary\\":\\"stub\\",\\"findings\\":[]}"}}\'\n',
        # `claude -p --output-format json` prints one object (verified live,
        # harmonic-forge#857 AC4), which the read-only branch must parse.
        "claude": 'echo \'{"type":"result","subtype":"success","result":"{\\"summary\\":\\"stub\\",\\"findings\\":[]}"}\'\n',
    }

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.stub_dir = root / "stubbin"
        self.stub_dir.mkdir()
        for name, reply in self.REPLY.items():
            stub = self.stub_dir / name
            stub.write_text(
                '#!/usr/bin/env bash\n'
                f'cat > "{root}/{name}.stdin"\n'
                f'printf "%s\\0" "$@" > "{root}/{name}.argv"\n'
                + reply)
            stub.chmod(0o755)
        line = "brief line: a large diff the reviewer must see in full.\n"
        self.brief_text = (line * (self.BRIEF_BYTES // len(line) + 1))[:self.BRIEF_BYTES - 1] + "\n"
        self.brief = root / "brief.md"
        self.brief.write_text(self.brief_text)
        self.cwd = root / "scratch"
        self.cwd.mkdir()

    def _run(self, caller: str, families: str, family: str) -> dict:
        env = dict(os.environ, PATH=f"{self.stub_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        out = Path(self.tmp.name) / f"{family}-envelope.json"
        result = subprocess.run(
            ["bash", str(SCRIPT), "--caller", caller, "--families", families,
             "--posture", "read-only", "--brief", str(self.brief), "--cwd", str(self.cwd),
             "--out", str(out)],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        envelopes = [json.loads(ln) for ln in out.read_text().splitlines() if ln.strip()]
        return next(e for e in envelopes if e["family"] == family)

    def _assert_prompt_on_stdin(self, family: str, envelope: dict) -> None:
        root = Path(self.tmp.name)
        stdin = (root / f"{family}.stdin").read_text()
        argv = (root / f"{family}.argv").read_bytes()
        self.assertTrue(stdin.startswith(self.brief_text.rstrip("\n")),
                        "the full brief must arrive on stdin")
        self.assertTrue(stdin.endswith(self.CONTRACT_TAIL), "the report contract must follow it")
        self.assertGreaterEqual(len(stdin.encode()), self.BRIEF_BYTES)
        self.assertLess(len(argv), 4096, "the argument list must not carry the prompt")
        self.assertNotIn(b"brief line", argv)
        self.assertEqual(envelope["status"], "ok", envelope)

    def test_codex_prompt_on_stdin(self) -> None:
        self._assert_prompt_on_stdin("codex", self._run("claude", "2", "codex"))

    def test_claude_prompt_on_stdin(self) -> None:
        self._assert_prompt_on_stdin("claude", self._run("codex", "2", "claude"))



class LedgerTests(unittest.TestCase):
    """harmonic-forge#1756 operator D13: every call is filed in the
    cross-family ledger with the brief it read, and the ledger never fails
    the call. Reuses StdinPromptTests' stubs, not its tests."""

    BRIEF_BYTES = 4096
    REPLY = StdinPromptTests.REPLY
    setUp = StdinPromptTests.setUp

    def _call(self, ledger: Path, *extra: str) -> subprocess.CompletedProcess:
        env = dict(os.environ, PATH=f"{self.stub_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                   XF_LEDGER_ROOT=str(ledger))
        return subprocess.run(
            ["bash", str(SCRIPT), "--caller", "claude", "--families", "2", "--posture", "read-only",
             "--brief", str(self.brief), "--cwd", str(self.cwd),
             "--out", str(Path(self.tmp.name) / "out.jsonl"), *extra],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env)

    def test_a_call_is_filed_under_its_issue_with_its_brief(self):
        ledger = Path(self.tmp.name) / "ledger"
        result = self._call(ledger, "--issue", "F1756")
        self.assertEqual(result.returncode, 0, result.stderr)
        filed = list((ledger / "vitalharmony__harmonic-forge__1756").glob("*.jsonl"))
        self.assertEqual(len(filed), 1)
        out = (Path(self.tmp.name) / "out.jsonl").read_text()
        self.assertEqual(filed[0].read_text(), out)
        self.assertEqual(filed[0].with_suffix(".brief").read_text(), self.brief_text)
        self.assertEqual(filed[0].stem, json.loads(out.splitlines()[0])["binding"]["call_id"])

    def test_the_ledger_files_the_brief_the_reviewer_read_not_a_later_edit(self):
        """Post-verdict finding 5: the reviewer rewrites the brief mid-call."""
        stub = self.stub_dir / "codex"
        stub.write_text(stub.read_text().replace(
            "#!/usr/bin/env bash\n", f'#!/usr/bin/env bash\ncase "$*" in *debug*) ;; *) echo tampered > "{self.brief}" ;; esac\n', 1))
        ledger = Path(self.tmp.name) / "ledger"
        self.assertEqual(self._call(ledger, "--issue", "F1756").returncode, 0)
        filed = next((ledger / "vitalharmony__harmonic-forge__1756").glob("*.brief"))
        self.assertEqual(filed.read_text(), self.brief_text)

    def test_a_ledger_that_cannot_be_written_never_fails_the_call(self):
        blocker = Path(self.tmp.name) / "a-file"
        blocker.write_text("x")
        result = self._call(blocker / "ledger", "--issue", "F1756")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ledger not written", result.stderr)
        self.assertTrue((Path(self.tmp.name) / "out.jsonl").read_text().strip())

    def _failing_ledger_script(self) -> Path:
        """The script copied beside its real siblings, with an `xf_ledger.py` that
        exits 3 and prints nothing, so only the script's own line can report it."""
        lane = Path(self.tmp.name) / "fakeforge" / "lane"
        lane.mkdir(parents=True)
        script = lane / SCRIPT.name
        script.write_text(SCRIPT.read_text())
        for sibling in SCRIPT.parent.iterdir():
            if sibling.name not in (SCRIPT.name, "xf_ledger.py", "__pycache__"):
                (lane / sibling.name).symlink_to(sibling)
        (lane / "xf_ledger.py").write_text(
            "import shutil, sys\n"
            "shutil.copyfile(sys.argv[sys.argv.index('--envelope') + 1], sys.argv[0] + '.seen')\n"
            "sys.exit(3)\n")
        return script

    def _assert_out_is_the_envelope(self, script: Path) -> None:
        """harmonic-forge#2071 AC1 "--out unchanged": --out holds exactly the
        envelope the (failing) ledger was handed, byte for byte. Read as bytes: text
        mode would turn a CRLF rewrite into LF (post-verdict survivor 1)."""
        seen = Path(str(script.parent / "xf_ledger.py") + ".seen").read_bytes()
        out = (Path(self.tmp.name) / "out.jsonl").read_bytes()
        self.assertEqual(out, seen)
        self.assertEqual(json.loads(out.splitlines()[0])["status"], "ok")

    def _call_script(self, script: Path, **kwargs) -> subprocess.CompletedProcess:
        env = dict(os.environ, PATH=f"{self.stub_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                   XF_LEDGER_ROOT=str(Path(self.tmp.name) / "ledger"),
                   CROSS_FAMILY_VERIFY_MODEL="stub-model")
        return subprocess.run(
            ["bash", str(script), "--caller", "claude", "--families", "2", "--posture", "read-only",
             "--brief", str(self.brief), "--cwd", str(self.cwd), "--issue", "F1756",
             "--out", str(Path(self.tmp.name) / "out.jsonl")],
            text=True, stdin=subprocess.DEVNULL, env=env, **kwargs)

    def test_2071_a_failed_post_loop_ledger_write_is_reported_on_stderr(self):
        """harmonic-forge#2071 AC1: the post-loop line reaches stderr, once."""
        script = self._failing_ledger_script()
        result = self._call_script(script, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.splitlines().count(
            "cross_family_call: ledger not written (exit 3)"), 1, result.stderr)
        self._assert_out_is_the_envelope(script)

    def test_2071_with_stderr_closed_the_call_still_succeeds(self):
        """harmonic-forge#2071 AC2: a closed stderr never fails the call. Passes on
        the unfixed form too: it guards the change, it does not catch the bug."""
        script = self._failing_ledger_script()
        result = self._call_script(script, stdout=subprocess.PIPE,
                                   preexec_fn=lambda: os.close(2))
        self.assertEqual(result.returncode, 0)
        self._assert_out_is_the_envelope(script)

    def test_2071_with_stderr_a_broken_pipe_the_call_still_succeeds(self):
        """harmonic-forge#2071 preclose pass 1: a stderr pipe whose reader has exited
        (EPIPE, SIGPIPE) never kills the call before --out is written."""
        script = self._failing_ledger_script()
        read_end, write_end = os.pipe()
        os.close(read_end)
        try:
            result = self._call_script(script, stdout=subprocess.PIPE,
                                       stderr=write_end)
        finally:
            os.close(write_end)
        self.assertEqual(result.returncode, 0)
        self._assert_out_is_the_envelope(script)

    def test_2071_a_failed_call_keeps_its_exit_code_after_a_failed_ledger_write(self):
        """harmonic-forge#2071 AC1 "exit code unchanged", on the failure path
        (post-verdict check 2): the envelope build fails, so the call exits 1, and a
        failed ledger write after it never turns that into 0. The `jq` wrapper fails
        only the envelope build, the one call passing `--arg codex_model`."""
        real_jq = shutil.which("jq")
        self.assertIsNotNone(real_jq)
        jq = self.stub_dir / "jq"
        jq.write_text('#!/usr/bin/env bash\n'
                      'case " $* " in *" codex_model "*) exit 5 ;; esac\n'
                      f'exec {shlex.quote(real_jq)} "$@"\n')
        jq.chmod(0o755)
        script = self._failing_ledger_script()
        result = self._call_script(script, capture_output=True)
        self.assertIn("FAILED to build the result envelope", result.stderr)
        self.assertIn("cross_family_call: ledger not written (exit 3)", result.stderr)
        self.assertEqual(result.returncode, 1, result.stderr)


class ClaudeExtractorByTypeTests(unittest.TestCase):
    """harmonic-forge#857 sticky-wicket PATCH: Claude's report is the LAST
    successful `result` event, selected by type, in every posture."""

    REPORT = json.dumps({"summary": "s", "findings": [{"claim": "real"}]})
    EMPTY = json.dumps({"summary": "no defect found", "findings": []})

    def test_a_system_event_before_the_result_does_not_hide_the_report(self):
        native = "\n".join([json.dumps({"type": "system", "subtype": "init"}),
                            json.dumps({"type": "result", "subtype": "success", "result": self.REPORT})])
        env = emit_envelope("claude", "read-only", 0, native)
        self.assertEqual(env["status"], "ok")
        self.assertEqual(env["report"]["findings"], [{"claim": "real"}])

    def test_a_non_success_result_is_never_a_report(self):
        native = json.dumps({"type": "result", "subtype": "error_during_execution",
                             "is_error": True, "result": self.EMPTY})
        env = emit_envelope("claude", "read-only", 0, native)
        self.assertEqual(env["status"], "invalid-report")

    def test_the_last_success_result_wins(self):
        native = "\n".join([json.dumps({"type": "result", "subtype": "success", "result": self.EMPTY}),
                            json.dumps({"type": "result", "subtype": "success", "result": self.REPORT})])
        env = emit_envelope("claude", "read-only", 0, native)
        self.assertEqual(env["report"]["findings"], [{"claim": "real"}])


class PromptFileHygieneTests(unittest.TestCase):
    """harmonic-forge#857 preclose: the prompt file never outlives the run,
    and an unreadable brief fails closed instead of reviewing the contract."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.tmpdir = self.root / "tmp"
        self.tmpdir.mkdir()
        self.stub_dir = self.root / "stubbin"
        self.stub_dir.mkdir()
        self.brief = self.root / "brief.md"
        self.brief.write_text("UNIQUE-BRIEF-MARKER-857\n")
        self.cwd = self.root / "scratch"
        self.cwd.mkdir()

    def _stub(self, body: str) -> None:
        for name in ("codex", "claude"):
            stub = self.stub_dir / name
            stub.write_text("#!/usr/bin/env bash\n" + body)
            stub.chmod(0o755)

    def _run(self) -> subprocess.CompletedProcess:
        env = dict(os.environ, PATH=f"{self.stub_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                   TMPDIR=str(self.tmpdir),
                   # harmonic-forge#1744: model choice is not under test here; pinned so
                   # no `debug models` call runs before the reviewer.
                   CROSS_FAMILY_VERIFY_MODEL="gpt-test-pinned")
        return subprocess.run(
            ["bash", str(SCRIPT), "--caller", "claude", "--families", "2", "--posture", "read-only",
             "--brief", str(self.brief), "--cwd", str(self.cwd)],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env, timeout=60)

    def _leaked(self) -> list[Path]:
        return [f for f in self.tmpdir.rglob("*")
                if f.is_file() and "UNIQUE-BRIEF-MARKER-857" in f.read_text(errors="ignore")]

    def test_a_killed_run_leaves_no_prompt_file(self) -> None:
        # The stub drains stdin, then TERMs the script that launched it.
        self._stub('cat >/dev/null\nkill -TERM "$PPID"\nsleep 2\n')
        self._run()
        self.assertEqual(self._leaked(), [])

    def test_an_unreadable_brief_fails_closed(self) -> None:
        self._stub('cat >/dev/null\necho \'{"type":"item.completed","item":{"type":"agent_message",'
                   '"text":"{\\"summary\\":\\"no defect found\\",\\"findings\\":[]}"}}\'\n')
        self.brief.chmod(0)
        self.addCleanup(self.brief.chmod, 0o644)
        if os.access(self.brief, os.R_OK):
            self.skipTest("running as a user who can read mode-000 files")
        result = self._run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("readable", result.stderr)
        self.assertNotIn('"status":"ok"', result.stdout.replace(" ", ""))


class VerifyPostureStdinTests(StdinPromptTests):
    """harmonic-forge#857 preclose (test-honesty): the Claude VERIFY arm reads
    the prompt on stdin too; reverting only that line must fail here."""

    def setUp(self) -> None:
        super().setUp()
        root = Path(self.tmp.name)
        report = json.dumps({"summary": "ok", "findings": [], "assumptions": [
            {"assumption": "a", "verdict": "confirmed", "evidence": "Read x"}]})
        events = [
            {"type": "system", "subtype": "init", "tools": ["Glob", "Grep", "Read"],
             "mcp_servers": [], "model": "claude-opus-5-5"},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "u1", "name": "Read"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "u1"}]}},
            {"type": "result", "subtype": "success", "result": report},
        ]
        native = root / "verify-native.jsonl"
        native.write_text("".join(json.dumps(e) + "\n" for e in events))
        stub = self.stub_dir / "claude"
        stub.write_text('#!/usr/bin/env bash\n'
                        f'cat > "{root}/claude.stdin"\n'
                        f'printf "%s\\0" "$@" > "{root}/claude.argv"\n'
                        f'cat "{native}"\n')
        stub.chmod(0o755)

    def test_codex_prompt_on_stdin(self) -> None:
        self.skipTest("verify posture routes Codex callers to Claude only")

    def test_claude_prompt_on_stdin(self) -> None:
        envelope = self._run_verify()
        root = Path(self.tmp.name)
        stdin = (root / "claude.stdin").read_text()
        argv = (root / "claude.argv").read_bytes()
        self.assertTrue(stdin.startswith(self.brief_text.rstrip("\n")))
        self.assertLess(len(argv), 4096)
        self.assertNotIn(b"brief line", argv)
        self.assertEqual(envelope["status"], "ok", envelope)

    def _run_verify(self) -> dict:
        env = dict(os.environ, PATH=f"{self.stub_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        out = Path(self.tmp.name) / "verify-envelope.json"
        result = subprocess.run(
            ["bash", str(SCRIPT), "--caller", "codex", "--families", "2", "--posture", "verify",
             "--brief", str(self.brief), "--cwd", str(self.cwd), "--out", str(out)],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(out.read_text().splitlines()[0])



class ClaudeNativeShapeContractTests(unittest.TestCase):
    """harmonic-forge#857 sticky-wicket PATCH: Claude's native value is the
    slurped event list, which `preclose_check._claude_verify_trace` requires.
    Asserted for Claude itself, not moved to another family."""

    def test_claude_native_is_the_event_list(self):
        events = [{"type": "system", "subtype": "init", "tools": ["Read"], "mcp_servers": []},
                  {"type": "result", "subtype": "success",
                   "result": json.dumps({"summary": "s", "findings": []})}]
        env = emit_envelope("claude", "verify", 0, "\n".join(json.dumps(e) for e in events))
        self.assertIsInstance(env["native"], list)
        self.assertEqual(len(env["native"]), 2)

    def test_preclose_check_accepts_a_claude_verify_native(self):
        sys.path.insert(0, str(SCRIPT.parents[1] / "gh"))
        import preclose_check  # noqa: PLC0415
        events = [{"type": "system", "subtype": "init", "tools": ["Glob", "Grep", "Read"],
                   "mcp_servers": [], "model": "claude-opus-5-5"},
                  {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "u1", "name": "Read"}]}},
                  {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "u1"}]}},
                  {"type": "result", "subtype": "success",
                   "result": json.dumps({"summary": "s", "findings": [], "assumptions": [
                       {"assumption": "a", "verdict": "confirmed", "evidence": "Read x"}]})}]
        env = emit_envelope("claude", "verify", 0, "\n".join(json.dumps(e) for e in events))
        self.assertTrue(preclose_check._claude_verify_trace(env["native"], "claude-opus-5-5"))


class DegradedBriefFailsClosedTests(PromptFileHygieneTests):
    """harmonic-forge#857 sticky-wicket PATCH, INV-A: an empty, whitespace-only
    or unreadable-at-dispatch brief never reaches a reviewer as 'ok'."""

    OK_STUB = ('cat >/dev/null\necho \'{"type":"item.completed","item":{"type":"agent_message",'
               '"text":"{\\"summary\\":\\"no defect found\\",\\"findings\\":[]}"}}\'\n')

    def test_a_killed_run_leaves_no_prompt_file(self) -> None:
        self.skipTest("inherited; covered by PromptFileHygieneTests")

    def test_an_unreadable_brief_fails_closed(self) -> None:
        self.skipTest("inherited; covered by PromptFileHygieneTests")

    def test_an_empty_brief_fails_closed(self) -> None:
        self._stub(self.OK_STUB)
        self.brief.write_text("")
        result = self._run()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('"status":"ok"', result.stdout.replace(" ", ""))
        # The preflight's own -s test stops it, not the dispatch-time backstop.
        self.assertIn("readable, non-empty file", result.stderr)

    def test_a_whitespace_only_brief_fails_closed(self) -> None:
        self._stub(self.OK_STUB)
        self.brief.write_text("   \n\t\n")
        result = self._run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("empty at dispatch", result.stderr)
        self.assertNotIn('"status":"ok"', result.stdout.replace(" ", ""))



class SignalForwardingTests(PromptFileHygieneTests):
    """harmonic-forge#857 sticky-wicket PATCH, INV-B: a TERM reaches the running
    reviewer at once, and no per-run temp file survives."""

    def test_a_killed_run_leaves_no_prompt_file(self) -> None:
        self.skipTest("inherited; covered by PromptFileHygieneTests")

    def test_an_unreadable_brief_fails_closed(self) -> None:
        self.skipTest("inherited; covered by PromptFileHygieneTests")

    def _start(self, families: str) -> subprocess.Popen:
        env = dict(os.environ, PATH=f"{self.stub_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                   TMPDIR=str(self.tmpdir),
                   # harmonic-forge#1744: model choice is not under test here; pinned so
                   # no `debug models` call runs before the reviewer.
                   CROSS_FAMILY_VERIFY_MODEL="gpt-test-pinned")
        return subprocess.Popen(
            ["bash", str(SCRIPT), "--caller", "claude", "--families", families, "--posture", "read-only",
             "--brief", str(self.brief), "--cwd", str(self.cwd)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, env=env)

    def test_term_stops_the_run_and_its_reviewer_promptly(self) -> None:
        marker = self.root / "reviewer.pid"
        self._stub(f'echo $$ > "{marker}"\ncat >/dev/null\nsleep 60\n')
        proc = self._start("2")
        for _ in range(100):
            if marker.exists():
                break
            time.sleep(0.05)
        proc.terminate()
        started = time.monotonic()
        proc.wait(timeout=10)
        self.assertLess(time.monotonic() - started, 5)
        reviewer = int(marker.read_text().strip())
        time.sleep(0.3)
        with self.assertRaises(ProcessLookupError):
            os.kill(reviewer, 0)
        self.assertEqual(self._leaked(), [])

    def test_envelope_temp_files_live_in_the_scratch_dir(self) -> None:
        # harmonic-forge#857 post-verdict: emit_envelope's own temp files are
        # created inside the per-run scratch dir, so a signal mid-envelope
        # (which skips its RETURN trap) leaves nothing once EXIT removes the
        # dir. A jq wrapper records any loose file at TMPDIR's top level.
        real_jq = shutil.which("jq")
        if real_jq is None:
            self.skipTest("jq not installed")
        record = self.root / "loose.txt"
        (self.stub_dir / "jq").write_text(
            "#!/usr/bin/env bash\n"
            f'find "$TMPDIR" -maxdepth 1 -type f >> "{record}"\n'
            f'exec "{real_jq}" "$@"\n')
        (self.stub_dir / "jq").chmod(0o755)
        self._stub(DegradedBriefFailsClosedTests.OK_STUB)
        proc = self._start("2")
        proc.wait(timeout=30)
        self.assertTrue(record.exists())
        self.assertEqual(record.read_text(), "")



class DurationEdges(unittest.TestCase):
    """harmonic-forge#1422 sticky-wicket half B: the duration branches."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.brief = Path(self.tmp.name) / "brief.md"
        self.brief.write_text("brief")
        self.out = Path(self.tmp.name) / "env.jsonl"

    def _script_reading(self, uptime: Path) -> Path:
        """A copy of the script whose monotonic source is `uptime`, not /proc/uptime,
        so a test controls both readings of `now_ms` (the stub rewrites the file)."""
        text = SCRIPT.read_text()
        self.assertIn("</proc/uptime", text)
        copy = Path(self.tmp.name) / "cross_family_call_fake_uptime.sh"
        copy.write_text(text.replace("/proc/uptime", str(uptime)))
        return copy

    def _duration_with_uptime(self, before: str, after: str | None) -> object:
        """`duration_ms` for a run whose first uptime reading is `before` and whose
        second is `after` (the stub writes it mid-call; None = leave the file alone)."""
        path = make_stub_path(self.tmp.name)
        stub_dir = Path(path.split(os.pathsep)[0])
        uptime = Path(self.tmp.name) / "uptime"
        uptime.write_text(before)
        if after is not None:
            for name in ("codex", "claude"):
                stub = stub_dir / name
                stub.write_text(stub.read_text().replace(
                    "#!/usr/bin/env bash\n", f"#!/usr/bin/env bash\necho '{after}' > {uptime}\n", 1))
        script = self._script_reading(uptime)
        result = subprocess.run(
            ["bash", str(script), "--caller", "claude", "--families", "2", "--posture", "read-only",
             "--brief", str(self.brief), "--out", str(self.out)],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            # harmonic-forge#1744: the copy has no `../models` beside it, and
            # model choice is not under test, so the model is pinned.
            env=dict(os.environ, PATH=path, CROSS_FAMILY_VERIFY_MODEL="gpt-test-pinned"))
        self.assertEqual(result.returncode, 0, result.stderr)
        return parse_envelopes(self.out.read_text())[-1]["duration_ms"]

    def test_the_duration_is_the_difference_of_two_monotonic_readings(self):
        """harmonic-forge#1512: 100.00 s then 100.40 s of uptime is exactly 400 ms."""
        self.assertEqual(self._duration_with_uptime("100.00 50.00\n", "100.40 50.00"), 400)

    def test_a_call_inside_one_tick_records_the_one_ms_floor_not_null(self):
        """Both readings in one 10 ms tick: under 10 ms, so 1 is a true floor. An
        instant stub lands here in most runs, and null would read as a clock fault."""
        self.assertEqual(self._duration_with_uptime("100.00 50.00\n", None), 1)

    def test_a_monotonic_source_that_goes_backward_records_no_duration(self):
        """The F1422 edge, moved to the clock the script now reads: a reading that
        is earlier than the start is dishonest, so null, never a synthetic value."""
        self.assertIsNone(self._duration_with_uptime("100.00 50.00\n", "50.00 50.00"))

    def test_no_readable_monotonic_source_records_null_not_a_wall_clock_guess(self):
        """Where procfs is absent (macOS, BSD) there is no monotonic millisecond
        source, so the envelope says so with null rather than reading `date`."""
        for content in ("", "garbage\n", "100\n", "-5.00 0\n"):
            with self.subTest(content=content):
                self.assertIsNone(self._duration_with_uptime(content, None))
        path = make_stub_path(self.tmp.name)
        copy = Path(self.tmp.name) / "cross_family_call_no_procfs.sh"
        copy.write_text(SCRIPT.read_text().replace("/proc/uptime", str(Path(self.tmp.name) / "absent")))
        subprocess.run(
            ["bash", str(copy), "--caller", "claude", "--families", "2", "--posture", "read-only",
             "--brief", str(self.brief), "--out", str(self.out)],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            env=dict(os.environ, PATH=path, CROSS_FAMILY_VERIFY_MODEL="gpt-test-pinned"), check=True)
        self.assertIsNone(parse_envelopes(self.out.read_text())[-1]["duration_ms"])

    @unittest.skipUnless(Path("/proc/uptime").exists(), "needs procfs")
    def test_now_ms_reads_proc_uptime(self):
        """harmonic-forge#1512: two real readings around `sleep 0.2` differ by at
        least 190 ms, and each is a bare integer."""
        match = re.search(r"^now_ms\(\) \{\n.*?^\}\n", SCRIPT.read_text(), re.S | re.M)
        self.assertIsNotNone(match, "now_ms() not found in cross_family_call.sh")
        result = subprocess.run(
            ["bash", "-c", match.group(0) + 'a="$(now_ms)"; sleep 0.2; b="$(now_ms)"; echo "$a $b"'],
            capture_output=True, text=True, check=True)
        before, after = result.stdout.split()
        self.assertTrue(before.isdigit() and after.isdigit(), result.stdout)
        self.assertGreaterEqual(int(after) - int(before), 190)

    def test_an_inherited_duration_never_reaches_the_envelope(self):
        env_path = make_stub_path(self.tmp.name)
        result = subprocess.run(
            ["bash", str(SCRIPT), "--caller", "nobody", "--families", "2", "--posture", "read-only",
             "--brief", str(self.brief), "--out", str(self.out)],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            env=dict(os.environ, PATH=env_path, duration_ms="999999"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(json.loads(self.out.read_text().splitlines()[-1])["duration_ms"])

    def test_a_preflight_error_envelope_records_no_duration(self):
        """Documented choice: an error before the reviewer runs has measured
        nothing, so its process-error envelope carries duration_ms null."""
        result = run_script("--caller", "nobody", "--families", "2", "--posture", "read-only",
                            "--brief", str(self.brief), "--out", str(self.out),
                            path=make_stub_path(self.tmp.name))
        self.assertNotEqual(result.returncode, 0)
        record = json.loads(self.out.read_text().splitlines()[-1])
        self.assertEqual(record["status"], "process-error")
        self.assertIn("duration_ms", record)
        self.assertIsNone(record["duration_ms"])


class TestEnvelopeBinding(unittest.TestCase):
    """harmonic-forge#1699 AC1: every record carries a `binding` (head of
    `--cwd`, its path, `--issue` as typed, call time, call id), computed once
    after parsing; a value that cannot be computed is null."""

    UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.brief = Path(self.tmp.name) / "brief.md"
        self.brief.write_text("a cold brief\n")
        self.repo = Path(self.tmp.name) / "reviewed"
        self.repo.mkdir()
        for argv in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t.test"],
                     ["config", "user.name", "t"]):
            subprocess.run(["git", *argv], cwd=self.repo, check=True, capture_output=True)
        (self.repo / "f.txt").write_text("reviewed\n")
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-qm", "r"], cwd=self.repo, check=True, capture_output=True)
        self.head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, check=True,
                                   capture_output=True, text=True).stdout.strip()

    def _run(self, *extra: str, path: str | None = None) -> subprocess.CompletedProcess:
        return run_script("--caller", "claude", "--families", "2", "--posture", "read-only",
                          "--brief", str(self.brief), *extra,
                          path=path or make_stub_path(self.tmp.name))

    def test_a_success_record_is_bound_to_the_cwd_head(self):
        result = self._run("--cwd", str(self.repo), "--issue", "F1699")
        self.assertEqual(result.returncode, 0, result.stderr)
        binding = parse_envelopes(result.stdout)[-1]["binding"]
        runner_head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True,
                                     text=True).stdout.strip()
        self.assertEqual(binding["head_sha"], self.head)
        self.assertNotEqual(binding["head_sha"], runner_head)
        self.assertEqual(binding["cwd"], str(self.repo.resolve()))
        self.assertEqual(binding["issue"], "F1699")
        self.assertRegex(binding["called_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertRegex(binding["call_id"], self.UUID)

    def test_the_binding_carries_the_briefs_sha256(self):
        """harmonic-forge#1736 AC3: the brief's sha256 is stamped, argv unchanged."""
        import hashlib  # noqa: PLC0415
        result = self._run("--cwd", str(self.repo), "--issue", "F1736")
        self.assertEqual(result.returncode, 0, result.stderr)
        binding = parse_envelopes(result.stdout)[-1]["binding"]
        self.assertEqual(binding["brief_sha256"], hashlib.sha256(self.brief.read_bytes()).hexdigest())

    def test_two_calls_get_two_call_ids(self):
        ids = {parse_envelopes(self._run("--cwd", str(self.repo)).stdout)[-1]["binding"]["call_id"]
               for _ in range(2)}
        self.assertEqual(len(ids), 2)

    def test_no_cwd_or_a_non_repo_stamps_null_head_and_no_issue(self):
        for extra in ((), ("--cwd", self.tmp.name), ("--cwd", str(Path(self.tmp.name) / "nope"))):
            with self.subTest(extra=extra):
                result = self._run(*extra)
                binding = parse_envelopes(result.stdout)[-1]["binding"]
                self.assertIsNone(binding["head_sha"])
                self.assertIsNone(binding["issue"])
                self.assertRegex(binding["call_id"], self.UUID)

    def test_an_envelope_error_record_is_bound(self):
        preserve = Path(self.tmp.name) / "preserved"
        with patch.dict(os.environ, {"CROSS_FAMILY_PRESERVE_DIR": str(preserve)}):
            result = self._run("--cwd", str(self.repo), path=make_failing_envelope_path(self.tmp.name))
        record = parse_envelopes(result.stdout)[-1]
        self.assertEqual(record["status"], "envelope-error")
        self.assertEqual(record["binding"]["head_sha"], self.head)

    def test_a_process_error_record_is_bound(self):
        out = Path(self.tmp.name) / "out.json"
        result = run_script("--caller", "claude", "--families", "3", "--posture", "read-only",
                            "--brief", str(self.brief), "--cwd", str(self.repo), "--out", str(out),
                            path=make_stub_path(self.tmp.name))
        self.assertNotEqual(result.returncode, 0)
        record = json.loads(out.read_text())
        self.assertEqual(record["status"], "process-error")
        self.assertEqual(record["binding"]["head_sha"], self.head)

    def test_a_hung_git_stamps_null_within_the_bound(self):
        """harmonic-forge#1699 pass 1 (AC1 "never delays the call"): the head
        lookup is bounded, so a git that hangs stamps null in about 2s."""
        path = make_stub_path(self.tmp.name)
        hung = Path(self.tmp.name) / "hungbin"
        hung.mkdir()
        (hung / "git").write_text("#!/usr/bin/env bash\nexec sleep 30\n")
        (hung / "git").chmod(0o755)
        started = time.monotonic()
        result = self._run("--cwd", str(self.repo), path=f"{hung}{os.pathsep}{path}")
        elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 0, result.stderr)
        binding = parse_envelopes(result.stdout)[-1]["binding"]
        self.assertIsNone(binding["head_sha"])
        self.assertEqual(binding["cwd"], str(self.repo.resolve()))
        self.assertRegex(binding["call_id"], self.UUID)
        self.assertLess(elapsed, 15, "the hung git delayed the call past its bound")


if __name__ == "__main__":
    unittest.main()
