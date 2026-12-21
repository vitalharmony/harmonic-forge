#!/usr/bin/env python3
"""harmonic-forge#1898 spec step 5 (as amended, issuecomment-7903669369 and
issuecomment-7904770749): the
differential test for `shell_parse.strict_segments`.

Every adopting site's entry point is run twice on the same input: once as the
code stands, and once with every module's `strict_segments` patched back to
`command_segments` (main's reading). The new decision is never looser than
main's (allow < ask < deny; for a site that returns a set of targets, the new
set holds main's). Named rows are strictly tighter, and rows both readings
agree on decide exactly as main does. Network reads are stubbed toward deny,
so a target a reading sees is a target the site acts on.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HOOK_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(HOOK_DIR))
sys.path.insert(0, str(HOOK_DIR.parent / "gh"))

import shell_parse  # noqa: E402
import afk_defer  # noqa: E402
import afk_toggle  # noqa: E402
import batch_auth  # noqa: E402
import block_data_migration_close  # noqa: E402
import block_inline_prose  # noqa: E402
import block_irreversible_ops  # noqa: E402
import block_lane1_status_claims  # noqa: E402
import block_missing_preclose_inspection as preclose  # noqa: E402
import block_raw_board_scan  # noqa: E402
import block_route_tightened_merge as route  # noqa: E402
import block_undetermined_phase_close  # noqa: E402
import block_unbounded_poll  # noqa: E402
import deny_advisory_subagent_gh_writes  # noqa: E402
import deny_lane3_ae_self_post  # noqa: E402
import enforce_belt_arming  # noqa: E402
import gate_codex_tool  # noqa: E402
import guard_gh_rest_budget  # noqa: E402
import lane3_cloud_cli_policy  # noqa: E402
import require_ci_plan  # noqa: E402
import tier_model_stop_backstop  # noqa: E402
from test_shell_parse import STRICT_TABLE  # noqa: E402

RANK = {"allow": 0, "ask": 1, "deny": 2}
HEAD = "f" * 40

#: issuecomment-7901143421's corpus plus the `eval` and agreement rows.
CORPUS = [command for command, _, _ in STRICT_TABLE]
#: The F1481 merge inputs (harmonic-forge#1481 AC5).
F1481_MERGES = [CORPUS[3], CORPUS[4]]
#: The harmonic-forge#1840-tagged rows of test_batch_auth.py.
F1840 = [
    f"GH_HOST=evil.example.com gh pr merge 1202 --repo vitalharmony/hrse --squash --match-head-commit {HEAD}",
    f"DEMO=a:b gh pr merge 1202 --repo vitalharmony/hrse --squash --match-head-commit {HEAD}",
    f"env GH_TOKEN=x gh pr merge 1202 --repo vitalharmony/hrse --squash --match-head-commit {HEAD}",
    f"env -i gh pr merge 1202 --repo vitalharmony/hrse --squash --match-head-commit {HEAD}",
    f"command gh pr merge 1202 --repo vitalharmony/hrse --squash --match-head-commit {HEAD}",
    f"nohup gh pr merge 1202 --repo vitalharmony/hrse --squash --match-head-commit {HEAD}",
    f"gha vh=+ pr merge 1202 --repo vitalharmony/hrse --squash --match-head-commit {HEAD}",
    f"gha vh+ pr merge 1202 --repo vitalharmony/hrse --squash --match-head-commit {HEAD}",
    f"gha vh@x pr merge 1202 --repo vitalharmony/hrse --squash --match-head-commit {HEAD}",
    f"env GH_HOST=x gh pr merge 700 --match-head-commit {HEAD} --repo vitalharmony/hrse",
    f"gh pr merge 1202 --repo vitalharmony/hrse --squash --match-head-commit {HEAD}",
]
#: The hiding shapes inside the wrapper forms spec step 5 names.
_HIDDEN = "echo x#y; gh pr merge 6 -R o/rr --squash"
WRAPPED = [
    f"eval '{_HIDDEN}'",
    f"bash -c '{_HIDDEN}'",
    f"sh -c '{_HIDDEN}'",
    f"su -c '{_HIDDEN}'",
    f"ssh host '{_HIDDEN}'",
    f"echo x | xargs sh -c '{_HIDDEN}'",
    "bash -c 'echo a#b; git push'",
]
#: Amendment ruling 1: the hiding shapes carrying `git clean -fd`.
GIT_CLEAN_HIDDEN = "echo x#y; git clean -fd"
#: Named by the amendment too, but shlex splits the quoted `;` and still reads
#: `git clean -fd` as its own segment, so main already asks: never looser only.
GIT_CLEAN_QUOTED = 'echo ";" x; git clean -fd'
#: No `--repo`: both readings agree, so the decision must equal main's.
NO_REPO_CLOSE = 'gh issue close 5 --comment "fix a#b"'
#: The one canonical close of a live-IMC key: `_close_decision` allows only a
#: single segment, so an undeduped reading turns it into an ask.
IMC_CLOSE = "gh issue close 1933 --repo vitalharmony/harmonic-forge"
#: Kill check 6: main's reading meets the scan before the `words`-only segment.
GUARD_ORDER = 'echo ";" x; gh issue list'

#: One command each site acts on, hidden from main's reading after a mid-word
#: `#`, so no site's differential is vacuous: {site: hidden row}.
_HIDE = "echo x#y; "
SITE_ROWS = {
    "block_inline_prose.decision": _HIDE + 'git commit -m "a $(date) b"',
    "block_lane1_status_claims.nested_shell_write_targets": _HIDE + "echo hi > /tmp/f1898",
    "block_raw_board_scan.is_raw_board_scan": _HIDE + "gh project item-list 3 --owner o",
    "block_unbounded_poll.unbounded_poll": _HIDE + "until false; do sleep 5; done",
    "block_data_migration_close.main": _HIDE + "gh issue close 8 --repo o/rr",
    "deny_lane3_ae_self_post.decision": _HIDE + "gh issue comment 5 --repo o/rr --body '## AE H5'",
    "enforce_belt_arming.command_writes_arming_dir":
        _HIDE + "touch ~/.cache/harmonic-forge/belt_arming/x",
    "enforce_belt_arming._wrapper_shell": _HIDE + "bash -c 'python3 tools/gh/watch_lane_posts.py'",
    "enforce_belt_arming._monitor_runs_watcher": _HIDE + "python3 tools/gh/watch_lane_posts.py",
    "gate_codex_tool.git_mutation_denial": _HIDE + "git worktree add y",
    "gate_codex_tool.bulk_comment_read_denial": _HIDE + "gh issue view 5 --repo o/rr --comments",
    "guard_gh_rest_budget.main": _HIDE + "gh issue list --repo o/rr",
    "lane3_cloud_cli_policy.denial_reason": _HIDE + "kubectl delete pod x",
    "require_ci_plan.is_gate_command": _HIDE + "mise run check",
    "tier_model_stop_backstop._runs_named_poster": _HIDE + "python3 tools/gh/l1_post.py --issue 5",
    # Pass-1 S2: each row fails when its own site alone reads main's segments.
    "batch_auth.decide": _HIDE + "gh pr merge 6 -R o/rr --squash",
    "afk_defer.defer": _HIDE + "gh pr merge 6 -R o/rr --squash",
    "block_undetermined_phase_close.main": _HIDE + "gh issue close 8 --repo o/rr",
    "deny_advisory_subagent_gh_writes.decision": _HIDE + "gh issue close 7 -R o/r",
}
#: Pass-1 S2: `merge_head_commits` (block_missing_preclose_inspection.py) on a
#: hidden bound merge: the head is read, where main's reading finds no merge.
HIDDEN_BOUND_MERGE = _HIDE + f"gh pr merge 6 -R o/rr --match-head-commit {HEAD}"
#: Pass-1 S1: a `words`-only `bash -c` whose payload shlex cannot read keeps
#: the gated close or merge before it (f1898_payload.json's shape).
_UNREADABLE = "; echo a#b; bash -c \"echo it's\""
S1_CLOSE = "gh issue close 1898 --repo vitalharmony/harmonic-forge" + _UNREADABLE
S1_MERGE = "gh pr merge 6 -R o/rr --squash" + _UNREADABLE

#: Amendment ruling 1 (issuecomment-7904770749): shlex and `words` split a
#: leading `X=$(true)` differently and both bind the one command after it, so
#: every adopting site that returns a target list must return main's list
#: exactly, with no duplicate: {site: (function, duplicate-binding input)}.
_BIND = "X=$(true) "
DUPLICATE_BINDING = {
    "block_data_migration_close.find_close_targets": (
        lambda c: block_data_migration_close.find_close_targets(c),
        _BIND + "gh issue close 849 -R o/r"),
    "block_missing_preclose_inspection.find_gated_targets_exempt": (
        lambda c: preclose.find_gated_targets_exempt(c),
        _BIND + "gh issue close 849 -R o/r"),
    "block_missing_preclose_inspection.find_gated_targets_exempt (merge)": (
        lambda c: preclose.find_gated_targets_exempt(c),
        _BIND + f"gh pr merge 6 -R o/r --match-head-commit {HEAD}"),
    "block_missing_preclose_inspection.merge_head_commits": (
        lambda c: preclose.merge_head_commits(c, "6"),
        _BIND + f"gh pr merge 6 -R o/r --match-head-commit {HEAD}"),
    "block_lane1_status_claims.nested_shell_write_targets": (
        lambda c: block_lane1_status_claims.nested_shell_write_targets(c),
        _BIND + "echo hi > /tmp/f1898"),
    "block_irreversible_ops.find_concerns": (
        lambda c: block_irreversible_ops.find_concerns(c),
        _BIND + "git clean -fd"),
}

INPUTS = CORPUS + F1840 + WRAPPED + list(SITE_ROWS.values()) + [
    GIT_CLEAN_HIDDEN, GIT_CLEAN_QUOTED, NO_REPO_CLOSE, IMC_CLOSE, GUARD_ORDER,
    HIDDEN_BOUND_MERGE, S1_CLOSE, S1_MERGE] + [
    command for _, command in DUPLICATE_BINDING.values()]
#: Rows both readings split identically: the decision equals main's.
AGREEING = ["git status && git log -1", NO_REPO_CLOSE, IMC_CLOSE, F1840[-1]]


def _adopters() -> list:
    """Every loaded module that holds `shell_parse.strict_segments` by name,
    including the instances gate_codex_tool and lane3_cloud_cli_policy load
    by file spec, which are not in `sys.modules`."""
    candidates = list(sys.modules.values()) + [
        gate_codex_tool._canonical, gate_codex_tool._cloud_policy,
        lane3_cloud_cli_policy._canonical]
    found, seen = [], set()
    for module in candidates:
        if module is None or id(module) in seen:
            continue
        seen.add(id(module))
        if getattr(module, "__dict__", {}).get("strict_segments") is shell_parse.strict_segments:
            found.append(module)
    return found


@contextlib.contextmanager
def main_reading():
    """Every adopting site reads `command_segments`, as on main."""
    with contextlib.ExitStack() as stack:
        for module in _adopters():
            stack.enter_context(mock.patch.object(module, "strict_segments",
                                                  shell_parse.command_segments))
        yield


def _rank_dict(result: dict) -> int:
    decision = (result or {}).get("hookSpecificOutput", {}).get("permissionDecision")
    return RANK.get(decision, 0)


def _run_main(main, command: str, cwd: str) -> int:
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd}
    out = io.StringIO()
    with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), \
            contextlib.redirect_stdout(out):
        try:
            main()
        except SystemExit:
            pass
    rank = 0
    for line in out.getvalue().splitlines():
        line = line.strip()
        if line.startswith("{"):
            rank = max(rank, _rank_dict(json.loads(line)))
    return rank


class Differential(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.count = 0
        patches = [
            mock.patch("os.isatty", return_value=True),
            mock.patch.dict(os.environ, {"HF_CONSENT_DIR": str(Path(self.tmp) / "consent")}),
            mock.patch.object(batch_auth, "_HOOK_T0", time.monotonic()),
            mock.patch.object(batch_auth, "STATE_PATH", Path(self.tmp) / "default-state.json"),
            mock.patch.object(batch_auth, "merge_ci_state",
                              lambda repo, number, run=None: ("green", "faked", HEAD)),
            mock.patch.object(batch_auth, "_pr_carriers", lambda repo, number: None),
            mock.patch.object(batch_auth, "_imc_close_verified", lambda repo, number, state: True),
            mock.patch.object(afk_toggle, "is_on", return_value=True),
            mock.patch.object(afk_toggle, "append_queue", return_value=True),
            mock.patch.object(block_data_migration_close, "decide_target",
                              lambda repo, issue, cwd, **kw: "stub: a data-migration issue"),
            mock.patch.object(preclose, "resolve_repo",
                              lambda explicit, cwd=None: explicit or "o/cwd"),
            mock.patch.object(preclose, "merge_issues", lambda repo, pr: ["99"]),
            mock.patch.object(preclose, "labels_for",
                              lambda repo, issue: {preclose.TOOLING_EXCEPTION_LABEL}),
            mock.patch.object(route, "recheck", self._route_recheck),
            mock.patch.object(block_undetermined_phase_close, "resolve_repo",
                              lambda explicit, cwd=None: explicit or "o/cwd"),
            mock.patch.object(block_undetermined_phase_close, "issues_closed_by_pr",
                              lambda repo, pr, tokens, cwd=None: ["99"]),
            mock.patch.object(block_undetermined_phase_close, "_decide",
                              lambda repo, issue: "stub: phase undetermined"),
            mock.patch.object(block_undetermined_phase_close, "_deny_message",
                              lambda repo, issue, via_pr, condition: "stub deny"),
            mock.patch.object(block_undetermined_phase_close, "_batch_key",
                              lambda repo, issue: None),
            mock.patch.object(guard_gh_rest_budget.gh_scan_patterns, "override_present",
                              return_value=False),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("ALLOW_INLINE_PROSE", None)

    @staticmethod
    def _route_recheck(deadline, command, repo, pr):
        """The route is cleared; only the hook's head-binding check runs."""
        given = preclose.merge_head_commits(command, pr)
        if any((value or "").lower() != HEAD for value in given):
            raise route.Refused("stub: the merge is not bound to the judged head")
        return None

    def _state(self) -> Path:
        """A fresh grant per call: an allowed merge spends its slot."""
        self.count += 1
        path = Path(self.tmp) / f"state-{self.count}.json"
        batch_auth.authorize(["H395"], state_path=path)
        batch_auth.link_pr("H395", "vitalharmony/hrse", 1202, state_path=path)
        return path

    def sites(self) -> dict:
        cwd = Path(self.tmp)

        def decide(command):
            result = batch_auth.decide(command, state_path=self._state())
            return RANK[result[0]] if result else 0

        def lane3_ae(command):
            with mock.patch.dict(os.environ, {"LANE": "3"}):
                return _rank_dict(deny_lane3_ae_self_post.decision(command, cwd))

        return {
            "afk_defer.defer": lambda c: 2 if afk_defer.defer(
                {"tool_name": "Bash", "tool_input": {"command": c}, "cwd": self.tmp}) else 0,
            "batch_auth.decide": decide,
            "block_data_migration_close.main":
                lambda c: _run_main(block_data_migration_close.main, c, self.tmp),
            "block_inline_prose.decision": lambda c: _rank_dict(block_inline_prose.decision(c)),
            "block_irreversible_ops.find_concerns":
                lambda c: 1 if block_irreversible_ops.find_concerns(c) else 0,
            "block_lane1_status_claims.nested_shell_write_targets":
                lambda c: frozenset(block_lane1_status_claims.nested_shell_write_targets(c)),
            "block_missing_preclose_inspection.main":
                lambda c: _run_main(preclose.main, c, self.tmp),
            "block_raw_board_scan.is_raw_board_scan":
                lambda c: 2 if block_raw_board_scan.is_raw_board_scan(c) else 0,
            "block_route_tightened_merge.main": lambda c: _run_main(route.main, c, self.tmp),
            "block_unbounded_poll.unbounded_poll":
                lambda c: 2 if block_unbounded_poll.unbounded_poll(c) else 0,
            "block_undetermined_phase_close.main":
                lambda c: _run_main(block_undetermined_phase_close.main, c, self.tmp),
            "deny_advisory_subagent_gh_writes.decision":
                lambda c: _rank_dict(deny_advisory_subagent_gh_writes.decision(c)),
            "deny_lane3_ae_self_post.decision": lane3_ae,
            "enforce_belt_arming.command_writes_arming_dir":
                lambda c: 2 if enforce_belt_arming.command_writes_arming_dir(c) else 0,
            "enforce_belt_arming._wrapper_shell":
                lambda c: 2 if enforce_belt_arming._wrapper_shell(c) is not None else 0,
            "enforce_belt_arming._monitor_runs_watcher":
                lambda c: 2 if enforce_belt_arming._monitor_runs_watcher(c) else 0,
            "gate_codex_tool.git_mutation_denial":
                lambda c: 2 if gate_codex_tool.git_mutation_denial(c, cwd, True) else 0,
            "gate_codex_tool.bulk_comment_read_denial":
                lambda c: 2 if gate_codex_tool.bulk_comment_read_denial(c, cwd, True) else 0,
            "guard_gh_rest_budget.main":
                lambda c: _run_main(guard_gh_rest_budget.main, c, self.tmp),
            "lane3_cloud_cli_policy.denial_reason":
                lambda c: 2 if lane3_cloud_cli_policy.denial_reason(c) else 0,
            "require_ci_plan.is_gate_command":
                lambda c: 2 if require_ci_plan.is_gate_command(c) else 0,
            "tier_model_stop_backstop._runs_named_poster":
                lambda c: 2 if tier_model_stop_backstop._runs_named_poster(c) else 0,
        }

    def both(self, site, command):
        new = site(command)
        with main_reading():
            old = site(command)
        return new, old

    def assertNotLooser(self, new, old, msg):
        if isinstance(new, frozenset):
            self.assertLessEqual(old, new, msg)
        else:
            self.assertGreaterEqual(new, old, msg)

    def test_every_adopting_module_is_patched_to_mains_reading(self):
        names = {getattr(m, "__name__", "") for m in _adopters()}
        for name in ("shell_parse", "batch_auth", "block_data_migration_close",
                     "block_inline_prose", "block_irreversible_ops", "block_lane1_status_claims",
                     "block_missing_preclose_inspection", "block_raw_board_scan",
                     "block_unbounded_poll", "block_undetermined_phase_close",
                     "deny_advisory_subagent_gh_writes", "deny_lane3_ae_self_post",
                     "enforce_belt_arming", "guard_gh_rest_budget", "lane3_cloud_cli_policy",
                     "require_ci_plan", "tier_model_stop_backstop"):
            self.assertIn(name, names)
        self.assertIn(gate_codex_tool._canonical, _adopters())

    def test_never_looser_than_main(self):
        for name, site in self.sites().items():
            for command in INPUTS:
                with self.subTest(site=name, command=command):
                    new, old = self.both(site, command)
                    self.assertNotLooser(new, old, f"{name}: {command!r} new={new} main={old}")

    def test_agreeing_rows_decide_as_main_does(self):
        for name, site in self.sites().items():
            for command in AGREEING:
                with self.subTest(site=name, command=command):
                    new, old = self.both(site, command)
                    self.assertEqual(new, old, f"{name}: {command!r}")

    def test_each_sites_hidden_row_is_strictly_tighter(self):
        sites = self.sites()
        for name, command in SITE_ROWS.items():
            with self.subTest(site=name):
                new, old = self.both(sites[name], command)
                self.assertNotEqual(new, old, name)
                self.assertNotLooser(new, old, name)

    def test_duplicate_binding_returns_mains_target_list(self):
        """Ruling 1: one command bound by both readings is one target, in
        main's order; the input really is split two ways, so the row is live."""
        for name, (function, command) in DUPLICATE_BINDING.items():
            with self.subTest(site=name):
                self.assertNotIn(shell_parse.words_segments(command),
                                 [shell_parse.command_segments(command)])
                self.assertEqual(len(shell_parse.strict_segments(command)),
                                 len(shell_parse.command_segments(command)) + 1)
                new, old = self.both(function, command)
                self.assertTrue(old, name)
                self.assertEqual(new, old, name)

    def test_imc_close_still_allows(self):
        """Kill check 3: a single canonical close is one segment, or it asks."""
        self.assertEqual(self.sites()["batch_auth.decide"](IMC_CLOSE), RANK["allow"])

    def test_f1481_merges_are_strictly_tighter_at_preclose(self):
        """Only the merge's linked issue is a Tooling Exception here, so the
        close main already sees allows and the deny is the hidden merge's."""
        site = self.sites()["block_missing_preclose_inspection.main"]
        labels = mock.patch.object(
            preclose, "labels_for",
            lambda repo, issue: {preclose.TOOLING_EXCEPTION_LABEL} if issue == "99" else set())
        for command in F1481_MERGES:
            with self.subTest(command=command), labels:
                new, old = self.both(site, command)
                self.assertEqual((new, old), (RANK["deny"], RANK["allow"]))

    def test_hidden_git_clean_is_strictly_tighter_at_irreversible_ops(self):
        site = self.sites()["block_irreversible_ops.find_concerns"]
        self.assertEqual(self.both(site, GIT_CLEAN_HIDDEN), (1, 0))

    def test_hidden_bound_merge_head_is_read(self):
        """S2: merge_head_commits' own strict reading, alone, binds the head."""
        site = lambda c: preclose.merge_head_commits(c, "6")  # noqa: E731
        self.assertEqual(self.both(site, HIDDEN_BOUND_MERGE), ([HEAD], [None]))

    def test_unreadable_nested_payload_keeps_the_gated_target(self):
        """S1: the payload after the gated call fails to parse; the close or
        merge already read still gates, at both hooks, as on main."""
        sites = self.sites()
        rows = [("block_missing_preclose_inspection.main", S1_CLOSE),
                ("block_missing_preclose_inspection.main", S1_MERGE),
                ("block_route_tightened_merge.main", S1_MERGE)]
        for name, command in rows:
            with self.subTest(site=name, command=command):
                self.assertEqual(self.both(sites[name], command), (RANK["deny"], RANK["deny"]))

    def test_s1_hook_payload_denies(self):
        """S1: the hook on f1898_payload.json's exact payload denies, never `{}`."""
        payload = {"tool_name": "Bash", "tool_input": {"command": S1_CLOSE}, "cwd": "/tmp"}
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                contextlib.redirect_stdout(out):
            preclose.main()
        printed = out.getvalue().strip()
        self.assertNotEqual(printed, "{}")
        self.assertEqual(_rank_dict(json.loads(printed.splitlines()[-1])), RANK["deny"])

    def test_eval_row_keeps_mains_close(self):
        """Kill check 2: `words` alone reads `eval true ';' gh issue close 7`
        as one command; main's split keeps the close in view."""
        site = self.sites()["block_missing_preclose_inspection.main"]
        self.assertEqual(self.both(site, CORPUS[7]), (RANK["deny"], RANK["deny"]))

    def test_guard_meets_mains_reading_first(self):
        """Kill check 6 (amendment ruling 2): `_check_segment` raises on the
        `words`-only segment and the hook fails open on any exception, so the
        scan main's reading sees must be met before that segment."""
        real = guard_gh_rest_budget._check_segment
        words_only = ["echo", ";", "x"]
        self.assertNotIn(words_only, shell_parse.command_segments(GUARD_ORDER))

        def check(tokens):
            if tokens == words_only:
                raise RuntimeError("stub: raises on the words-only segment")
            return real(tokens)

        site = self.sites()["guard_gh_rest_budget.main"]
        with mock.patch.object(guard_gh_rest_budget, "_check_segment", check):
            new, old = self.both(site, GUARD_ORDER)
        self.assertEqual((new, old), (RANK["deny"], RANK["deny"]))


class BatchGateEntryPoint(unittest.TestCase):
    """batch_gate.py's main arms an overlay refusal for its whole process, so
    it runs as a subprocess, with main's reading patched in before any import."""

    INPUTS = F1481_MERGES + [CORPUS[7], CORPUS[8], WRAPPED[1], NO_REPO_CLOSE]

    def _run(self, command: str, main: bool) -> int:
        with tempfile.TemporaryDirectory() as tmp:
            prelude = ("import shell_parse; shell_parse.strict_segments = "
                       "shell_parse.command_segments\n") if main else ""
            bootstrap = (
                f"import sys; sys.path.insert(0, {str(HOOK_DIR)!r})\n"
                f"{prelude}"
                "from pathlib import Path\n"
                f"import batch_auth; batch_auth.STATE_PATH = Path({str(Path(tmp) / 's.json')!r})\n"
                "batch_auth.merge_ci_state = lambda repo, number, run=None: "
                f"('green', 'faked', {HEAD!r})\n"
                f"import runpy; runpy.run_path({str(HOOK_DIR / 'batch_gate.py')!r}, "
                "run_name='__main__')\n"
            )
            env = {k: v for k, v in os.environ.items() if k not in ("LANE", "GH_CONFIG_DIR")}
            env["HF_CONSENT_DIR"] = str(Path(tmp) / "consent")
            proc = subprocess.run(
                [sys.executable, "-c", bootstrap],
                input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}),
                capture_output=True, text=True, env=env, timeout=60)
        rank = 0
        for line in proc.stdout.splitlines():
            if line.strip().startswith("{"):
                rank = max(rank, _rank_dict(json.loads(line)))
        return rank

    def test_never_looser_than_main(self):
        for command in self.INPUTS:
            with self.subTest(command=command):
                new, old = self._run(command, main=False), self._run(command, main=True)
                self.assertGreaterEqual(new, old, f"{command!r} new={new} main={old}")


if __name__ == "__main__":
    unittest.main()
