#!/usr/bin/env python3
"""Tests for block_route_tightened_merge.py (harmonic-forge#1243, semantic routing A4a).

GitHub is a fake `_gh` (no network); the route store is a temp directory
(`HARMONIC_FORGE_TELEMETRY_STORE`), never the live one. One class per
acceptance criterion; the kill-check targets are named in each docstring.
Run: `python3 -m unittest tools.hooks.test_block_route_tightened_merge`."""
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

import block_route_tightened_merge as hook
import block_missing_preclose_inspection as pre
import force_grant
import gates
import route_store

HRSE = "vitalharmony/hrse"
FORGE = "vitalharmony/harmonic-forge"
HEAD = "c" * 40
OTHER = "d" * 40


def gate_body(verdict: str, sha: str) -> str:
    """A Lane 3 gate report as l1-post writes it (test_carry_forward's fixture)."""
    prefix = (f"## Lane 3 Gate Results — {verdict}\n\n**Verdict:** {verdict}\n"
              f"Head-SHA: `{sha}`\nCI: green\n\nTCs ran.")
    digest = hashlib.sha256(prefix.encode()).hexdigest()
    return (f"{prefix}\n\n<!-- l1-post v1; kind=gate-result; posted-by=LANE3; sha={sha}; "
            f"body-sha256={digest}; -->\n")


def comment(cid: int, body: str) -> dict:
    return {"id": cid, "body": body, "created_at": "2026-11-01T00:00:00Z",
            "updated_at": "2026-11-01T00:00:00Z"}


def setUpModule() -> None:
    """No test reads a real issue: it has no preclose record (harmonic-forge#1869)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
    for name, value in (("RUNNER", lambda *_a: mock.Mock(returncode=0, stdout="", stderr="")),
                        ("_CACHE", {})):
        patcher = mock.patch(f"preclose_record.{name}", value)
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)


class FakeGitHub:
    """Answers the hook's reads for one PR; `down` names reads that fail."""

    def __init__(self, repo, pr="9", *, title="Change (no suffix)", ref="feat/2600-x",
                 files=("backend/app/x.py",), labels=("tooling-exception",), head=HEAD,
                 comments=(), changed=None, delay=0.0):
        self.repo, self.pr, self.title, self.ref = repo, pr, title, ref
        self.files, self.labels, self.head = list(files), list(labels), head
        self.comments, self.changed = list(comments), changed
        self.down: set[str] = set()
        self.delay = delay
        self.calls: list[tuple] = []

    def __call__(self, *args, cwd=None, repo=None):
        self.calls.append(args)
        time.sleep(self.delay)
        joined = " ".join(args)
        if args[:2] == ("pr", "view"):
            what = "ref" if "headRefName" in args else "head"
            return None if what in self.down else (self.ref if what == "ref" else self.head)
        if "/pulls/" in joined and joined.endswith("{filename, previous_filename}"):
            return None if "files" in self.down else "\n".join(
                json.dumps({"filename": f, "previous_filename": None}) for f in self.files)
        if "/pulls/" in joined:
            changed = len(self.files) if self.changed is None else self.changed
            return None if "pr" in self.down else json.dumps(
                {"title": self.title, "changed_files": changed})
        if joined.endswith("/comments --jq .[]"):
            return None if "comments" in self.down else "\n".join(
                json.dumps(c) for c in self.comments)
        if ".labels[].name" in args:
            return None if "labels" in self.down else "\n".join(self.labels)
        raise AssertionError(f"unexpected gh call {args}")


class _Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"HARMONIC_FORGE_TELEMETRY_STORE": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.store = Path(tmp.name)
        grants = tempfile.TemporaryDirectory()
        self.addCleanup(grants.cleanup)
        patcher = mock.patch.object(force_grant, "FORCE_STATE_DIR", Path(grants.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def seed(self, key, path, gate_id, checkpoint, decider="evaluator"):
        route_store.record(key, gates.Route(path, gate_id, "seed"), decider=decider,
                           checkpoint=checkpoint)

    def run_hook(self, gh, command=None, receipt_ok=False):
        command = command or f"gh pr merge {gh.pr} --repo {gh.repo} --squash --match-head-commit {HEAD}"
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
        out = io.StringIO()
        with mock.patch.object(pre, "_gh", gh), \
                mock.patch.object(pre, "_preclose_receipt_ok", return_value=receipt_ok) as ok, \
                mock.patch("sys.stdin", io.StringIO(payload)), contextlib.redirect_stdout(out):
            hook.main()
        self.receipt_calls = ok.call_args_list
        return json.loads(out.getvalue() or "{}")

    def denied(self, result) -> bool:
        deny = (result.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"
        if deny:
            # A crash reaches the catch-all deny; no case may pass on one.
            self.assertNotIn("the route recheck failed", result.get("systemMessage", ""))
        return deny

    def premerge(self, key):
        return [e for e in route_store.load(key) if e["attrs"]["checkpoint"] == "pre-merge"]


class RefuseStricterDiff(_Case):
    """AC1. Kill check: the comparison always reads "not stricter"."""

    def test_stricter_diff_is_refused_and_recorded(self):
        key = f"{HRSE}#2600"
        self.seed(key, 2, "te-label", "handoff")
        result = self.run_hook(FakeGitHub(HRSE))
        self.assertTrue(self.denied(result))
        self.assertIn("product", result["systemMessage"])
        events = self.premerge(key)
        self.assertEqual([(e["attrs"]["path"], e["attrs"]["gate_id"]) for e in events],
                         [(1, "product")])
        self.assertEqual(events[0]["attrs"]["decider"], "pre-merge-recheck")

    def test_not_stricter_allows_and_records_nothing(self):
        key = f"{FORGE}#2600"
        self.seed(key, 2, "lane-machinery", "handoff")
        result = self.run_hook(FakeGitHub(FORGE, files=["tools/hooks/x.py"]))
        self.assertFalse(self.denied(result))
        self.assertEqual(self.premerge(key), [])


class FirstHandoffIsTheBaseline(_Case):
    """harmonic-forge#1312 criterion 4: a first handoff looser than the route
    before it is recorded, so a diff stricter than that handoff is refused. Kill
    check: `route_store` drops the first-handoff exemption."""

    def setUp(self):
        super().setUp()
        self.key = f"{HRSE}#2600"

    def first_handoff(self):
        route_store.record_if_not_looser(self.key, gates.Route(2, "te-label", "r"),
                                         decider="l1-post", checkpoint="handoff")

    def test_an_under_declared_handoff_is_refused_at_merge(self):
        self.seed(self.key, 1, "unparsed-path", "filing")
        self.first_handoff()
        result = self.run_hook(FakeGitHub(HRSE))
        self.assertTrue(self.denied(result))
        self.assertIn("path 2 (gate te-label)", result["systemMessage"])

    def test_a_first_handoff_after_a_pre_merge_event_is_the_baseline(self):
        self.seed(self.key, 1, "product", "pre-merge")
        self.first_handoff()
        self.assertEqual(route_store.current(self.key)["attrs"]["path"], 2)
        self.assertTrue(self.denied(self.run_hook(FakeGitHub(HRSE))))


class FloorOnlyEventKeepsTheBaseline(_Case):
    """harmonic-forge#1267: a floor-only event copies its checkpoint, so it never
    becomes the baseline a tightening is compared against."""

    def test_a_hostile_handoff_after_pre_merge_leaves_the_merge_refused(self):
        key = f"{HRSE}#2600"
        self.seed(key, 2, "te-label", "handoff")
        gh = FakeGitHub(HRSE)
        self.assertTrue(self.denied(self.run_hook(gh)))
        route_store.record_if_not_looser(
            key, gates.Route(2, "authorization", "r", tier_floor="deep", floor_gate="authorization"),
            decider="evaluator", checkpoint="handoff")
        self.assertEqual(route_store.current(key)["attrs"]["tier_floor"], "deep")
        self.assertTrue(self.denied(self.run_hook(gh)))


class RefusalPersists(_Case):
    """AC2. Kill check: the baseline uses `evaluated_path(K)` (no pre-merge filter)."""

    def test_retry_still_refused_with_no_second_event(self):
        key = f"{HRSE}#2600"
        self.seed(key, 2, "te-label", "handoff")
        for _ in range(2):
            self.assertTrue(self.denied(self.run_hook(FakeGitHub(HRSE))))
        self.assertEqual(len(self.premerge(key)), 1)

    def test_in_force_fallback_without_handoff(self):
        key = f"{HRSE}#2600"
        self.seed(key, 2, "te-label", "filing")
        for _ in range(2):
            self.assertTrue(self.denied(self.run_hook(FakeGitHub(HRSE))))
        self.assertEqual(len(self.premerge(key)), 1)

    def test_a_looser_override_does_not_lower_the_evaluated_baseline(self):
        events = [{"attrs": {"path": 2, "gate_id": "te-label", "checkpoint": "filing",
                             "decider": "evaluator"}},
                  {"attrs": {"path": 3, "gate_id": "runner", "checkpoint": "override",
                             "decider": route_store.OVERRIDE}}]
        # The override floor is looser than the evaluated route: the evaluated route holds.
        self.assertEqual(hook.baseline(events)["attrs"]["path"], 2)


class PassAtExactHead(_Case):
    """AC3. Kill checks: drop the PASS lookup; ignore the PASS's SHA."""

    def setUp(self):
        super().setUp()
        self.key = f"{HRSE}#2600"
        self.seed(self.key, 2, "te-label", "handoff")

    def test_pass_at_head_clears(self):
        gh = FakeGitHub(HRSE, comments=[comment(10, gate_body("PASS", HEAD))])
        self.assertFalse(self.denied(self.run_hook(gh)))

    def test_pass_at_other_sha_is_refused(self):
        gh = FakeGitHub(HRSE, comments=[comment(10, gate_body("PASS", OTHER))])
        self.assertTrue(self.denied(self.run_hook(gh)))

    def test_fail_at_head_is_refused(self):
        gh = FakeGitHub(HRSE, comments=[comment(10, gate_body("FAIL", HEAD))])
        self.assertTrue(self.denied(self.run_hook(gh)))

    def test_pass_at_a_prefix_of_the_head_is_refused(self):
        gh = FakeGitHub(HRSE, comments=[comment(10, gate_body("PASS", HEAD[:12]))])
        self.assertTrue(self.denied(self.run_hook(gh)))

    def test_newer_fail_supersedes_pass(self):
        gh = FakeGitHub(HRSE, comments=[comment(10, gate_body("PASS", HEAD)),
                                        comment(11, gate_body("FAIL", HEAD))])
        self.assertTrue(self.denied(self.run_hook(gh)))

    def test_cleared_merge_must_bind_the_head(self):
        gh = FakeGitHub(HRSE, comments=[comment(10, gate_body("PASS", HEAD))])
        result = self.run_hook(gh, command=f"gh pr merge 9 --repo {HRSE} --squash")
        self.assertTrue(self.denied(result))
        self.assertIn("--match-head-commit", result["systemMessage"])


class PrecloseCoversHead(_Case):
    """AC4 (synthetic path-3 events, pitch change 2). Kill check: skip `_preclose_receipt_ok`."""

    def setUp(self):
        super().setUp()
        self.key = f"{FORGE}#2600"
        self.seed(self.key, 3, "runner", "override", decider=route_store.OVERRIDE)
        self.gh = FakeGitHub(FORGE, files=["tools/hooks/x.py"],
                             labels=["tooling-exception", pre.PRECLOSE_LABEL])

    def test_receipt_at_head_clears(self):
        self.assertFalse(self.denied(self.run_hook(self.gh, receipt_ok=True)))
        self.assertEqual(self.receipt_calls[0].args, (FORGE, "2600", HEAD, "9"))
        self.assertEqual(self.receipt_calls[0].kwargs, {"pr_repo": FORGE})

    def test_receipt_at_other_head_is_refused(self):
        result = self.run_hook(self.gh, receipt_ok=False)
        self.assertTrue(self.denied(result))
        self.assertIn("lane-machinery", result["systemMessage"])

    def test_pr_in_another_repo_is_checked_in_its_own_repo(self):
        """harmonic-forge#1757 (operator ruling Q1): a cross-repo half passes
        its PR and the PR's repo, so its merge base is checked against that
        repo's main. Kill check 7: restoring `pr if pr_repo == repo else None`
        fails this."""
        gh = FakeGitHub(HRSE, title="Wire it (harmonic-forge#2600)", files=["tools/hooks/x.py"],
                        labels=["tooling-exception", pre.PRECLOSE_LABEL])
        self.run_hook(gh, receipt_ok=True)
        self.assertEqual(self.receipt_calls[0].args, (FORGE, "2600", HEAD, "9"))
        self.assertEqual(self.receipt_calls[0].kwargs, {"pr_repo": HRSE})

    def _clear(self, seconds):
        return hook.clearers(hook.Deadline(seconds), FORGE, "2600", FORGE, "9", HEAD,
                             mock.Mock(path=2), 3, {pre.PRECLOSE_LABEL})

    def test_a_record_that_cannot_be_read_is_named(self):
        """harmonic-forge#1869."""
        down = mock.Mock(returncode=1, stdout="", stderr="down")
        with mock.patch("preclose_record.RUNNER", lambda *_a: down), mock.patch("preclose_record._CACHE", {}):
            cleared, why = self._clear(60)
        self.assertFalse(cleared)
        self.assertRegex(why, "could not be read.*No new pass is needed")

    def test_the_record_read_has_its_own_time(self):
        """harmonic-forge#1869: both tries of the read must fit before it starts."""
        with self.assertRaisesRegex(hook.Refused, "before reading the pre-close record"):
            self._clear(9)

    def test_label_missing_is_refused(self):
        self.gh.labels = ["tooling-exception"]
        self.assertTrue(self.denied(self.run_hook(self.gh, receipt_ok=True)))


class NoRouteRecordsAndAllows(_Case):
    """AC5. Kill check: deny when `prior == []`."""

    def test_first_event_recorded_and_allowed_once(self):
        key = f"{HRSE}#2600"
        first = self.run_hook(FakeGitHub(HRSE))
        self.assertFalse(self.denied(first))
        self.assertIn(f"no route recorded for {key}; recorded 1/product at pre-merge",
                      first["systemMessage"])
        second = self.run_hook(FakeGitHub(HRSE))
        self.assertFalse(self.denied(second))
        self.assertEqual(len(self.premerge(key)), 1)

    def test_first_recorded_event_is_the_baseline(self):
        key = f"{HRSE}#2600"
        first = self.run_hook(FakeGitHub(HRSE, files=["docs/x.md"]))
        self.assertFalse(self.denied(first))
        self.assertEqual(self.premerge(key)[0]["attrs"]["path"], 2)
        result = self.run_hook(FakeGitHub(HRSE))
        self.assertTrue(self.denied(result))
        self.assertIn("product", result["systemMessage"])


class RunnerExemption(_Case):
    """AC6 (operator ruling "1 yes"). Kill check: delete the exemption branch."""

    def setUp(self):
        super().setUp()
        self.key = f"{FORGE}#2600"
        self.seed(self.key, 3, "runner", "override", decider=route_store.OVERRIDE)

    def test_te_label_only_is_exempt_and_records_nothing(self):
        result = self.run_hook(FakeGitHub(FORGE, files=["docs/x.md"]))
        self.assertFalse(self.denied(result))
        self.assertIn("runner (path 3) merge exempt", result["systemMessage"])
        self.assertEqual(self.premerge(self.key), [])

    def test_genuine_tightening_is_enforced(self):
        key = f"{HRSE}#2600"
        self.seed(key, 3, "runner", "override", decider=route_store.OVERRIDE)
        self.assertTrue(self.denied(self.run_hook(FakeGitHub(HRSE))))


class FailDirections(_Case):
    """AC7. Kill check: catch the store `RuntimeError` and allow."""

    def test_corrupt_store_denies(self):
        part = self.store / "events" / "2026" / "11" / "route"
        part.mkdir(parents=True)
        (part / "bad.jsonl").write_text("{not json\n")
        result = self.run_hook(FakeGitHub(HRSE))
        self.assertTrue(self.denied(result))
        self.assertIn("route store", result["systemMessage"])

    @unittest.skipIf(os.geteuid() == 0, "root reads a mode-000 directory")
    def test_unreadable_store_directory_denies(self):
        part = self.store / "events" / "2026" / "11"
        part.mkdir(parents=True)
        part.chmod(0)
        try:
            result = self.run_hook(FakeGitHub(HRSE))
        finally:
            part.chmod(0o755)
        self.assertTrue(self.denied(result))
        self.assertIn("route store", result["systemMessage"])
        self.assertEqual(self.premerge(f"{HRSE}#2600"), [])

    @unittest.skipIf(os.geteuid() == 0, "root reads a mode-000 directory")
    def test_unreadable_symlinked_store_directory_denies(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        target = Path(outside.name) / "elsewhere"
        target.mkdir()
        (self.store / "events").mkdir(parents=True)
        (self.store / "events" / "2026").symlink_to(target, target_is_directory=True)
        target.chmod(0)
        try:
            result = self.run_hook(FakeGitHub(HRSE))
        finally:
            target.chmod(0o755)
        self.assertTrue(self.denied(result))
        self.assertIn("route store", result["systemMessage"])

    def test_files_unreadable_denies(self):
        gh = FakeGitHub(HRSE)
        gh.down.add("files")
        self.assertTrue(self.denied(self.run_hook(gh)))

    def test_truncated_file_list_denies(self):
        self.assertTrue(self.denied(self.run_hook(FakeGitHub(HRSE, changed=3001))))

    def test_pr_unreadable_denies(self):
        gh = FakeGitHub(HRSE)
        gh.down.add("pr")
        self.assertTrue(self.denied(self.run_hook(gh)))

    def test_unlinked_pr_allows_with_warning(self):
        result = self.run_hook(FakeGitHub(HRSE, ref="main"))
        self.assertFalse(self.denied(result))
        self.assertEqual(result["systemMessage"], "route recheck skipped: PR #9 maps to no issue")

    def test_link_unreadable_denies(self):
        gh = FakeGitHub(HRSE)
        gh.down.add("ref")
        self.assertTrue(self.denied(self.run_hook(gh)))

    def test_comments_unreadable_denies(self):
        self.seed(f"{HRSE}#2600", 2, "te-label", "handoff")
        gh = FakeGitHub(HRSE)
        gh.down.add("comments")
        self.assertTrue(self.denied(self.run_hook(gh)))

    def test_non_merge_commands_pass_untouched(self):
        gh = FakeGitHub(HRSE)
        self.assertEqual(self.run_hook(gh, command="gh issue view 9"), {})
        self.assertEqual(gh.calls, [])


class Deadline(_Case):
    """Pitch change 3: slow reads deny before the registration timeout."""

    def test_slow_reads_deny(self):
        gh = FakeGitHub(HRSE, delay=0.2)
        with mock.patch.object(hook, "DEADLINE_SECONDS", 0.5), \
                mock.patch.object(hook, "READ_CEILING", 0.2):
            result = self.run_hook(gh)
        self.assertTrue(self.denied(result))
        self.assertIn("ran out of time", result["systemMessage"])
        self.assertEqual(self.premerge(f"{HRSE}#2600"), [])


class TitleMapping(_Case):
    """Pitch change 5 (operator ruling "1 A"): the title's `(slug#N)` wins over the branch."""

    def test_title_suffix_names_the_issue_in_another_repo(self):
        gh = FakeGitHub(HRSE, title="Register the hook (harmonic-forge#1243)", ref="feat/1243-x",
                        files=[".claude/settings.json"])
        result = self.run_hook(gh)
        self.assertIn(f"no route recorded for {FORGE}#1243", result["systemMessage"])
        self.assertEqual(route_store.load(f"{HRSE}#1243"), [])
        self.assertEqual(len(route_store.load(f"{FORGE}#1243")), 1)

    def test_title_and_branch_naming_different_issues_is_refused(self):
        self.seed(f"{FORGE}#1243", 3, "runner", "handoff")
        gh = FakeGitHub(FORGE, title="Wire it (harmonic-forge#1234)", ref="feat/1243-x")
        result = self.run_hook(gh)
        self.assertTrue(self.denied(result))
        self.assertIn("title names #1234 but its branch names #1243", result["systemMessage"])
        self.assertEqual(route_store.load(f"{FORGE}#1234"), [])

    def test_no_suffix_falls_back_to_the_branch(self):
        gh = FakeGitHub(HRSE, title="Register the hook", ref="feat/1243-x",
                        files=[".claude/settings.json"])
        result = self.run_hook(gh)
        self.assertIn(f"no route recorded for {HRSE}#1243", result["systemMessage"])


class RouteGrant(_Case):
    """harmonic-forge#1244 AC2-AC4. Kill checks: no `consume`; no grant fallback;
    consume before the head-binding check; `mode="route"` dropped from `require`."""

    KEY = "H2600"

    def setUp(self):
        super().setUp()
        self.seed(f"{HRSE}#2600", 2, "te-label", "handoff")

    def grant(self, mode="route", sha=None, prefix=HEAD, status="usable", key=None, repo=HRSE):
        key = key or self.KEY
        grant = force_grant.write_pending(key, repo, 2600, sha, "r", "s1", "FORCE line",
                                          mode=mode, sha_prefix=prefix)
        path = force_grant.grant_path(key)
        path.write_text(json.dumps({**grant, "status": status}))

    def gh(self, **kwargs):
        """No tooling-exception label: the preclose hook has no say on this merge."""
        return FakeGitHub(HRSE, labels=(), **kwargs)

    def status(self, key=None):
        return force_grant.read_grant(key or self.KEY)["status"]

    def test_refusal_names_the_line_the_operator_may_type(self):
        result = self.run_hook(self.gh())
        self.assertTrue(self.denied(result))
        self.assertIn(f"FORCE {self.KEY} route {HEAD}: <reason>", result["systemMessage"])
        self.assertIn("no FORCE grant exists", result["systemMessage"])

    def test_a_covering_grant_releases_one_merge_and_is_spent(self):
        self.grant()
        result = self.run_hook(self.gh())
        self.assertFalse(self.denied(result))
        self.assertIn("released by the operator's FORCE route grant", result["systemMessage"])
        self.assertEqual(self.status(), "consumed")
        self.assertTrue(self.denied(self.run_hook(self.gh())))

    def test_a_bad_match_head_commit_leaves_the_grant_usable(self):
        self.grant()
        command = f"gh pr merge 9 --repo {HRSE} --squash --match-head-commit {OTHER}"
        self.assertTrue(self.denied(self.run_hook(self.gh(), command=command)))
        self.assertEqual(self.status(), "usable")

    def test_another_modes_grant_never_clears_the_refusal(self):
        for mode, sha, prefix in (("plain", HEAD, None), ("reforge", HEAD, HEAD[:12]),
                                  ("cluster", HEAD, None)):
            with self.subTest(mode=mode):
                self.grant(mode, sha, prefix)
                self.assertTrue(self.denied(self.run_hook(self.gh())))
                self.assertEqual(self.status(), "usable")

    def test_a_grant_for_another_head_refuses(self):
        self.grant(prefix=OTHER)
        result = self.run_hook(self.gh())
        self.assertTrue(self.denied(result))
        self.assertIn(f"names {OTHER[:12]}", result["systemMessage"])
        self.assertEqual(self.status(), "usable")

    def test_an_unrecorded_grant_refuses(self):
        self.grant(status="pending")
        self.assertTrue(self.denied(self.run_hook(self.gh())))
        self.assertEqual(self.status(), "pending")

    def test_a_cleared_merge_does_not_spend_the_grant(self):
        self.grant()
        gh = FakeGitHub(HRSE, comments=[comment(1, gate_body("PASS", HEAD))])
        self.assertFalse(self.denied(self.run_hook(gh)))
        self.assertEqual(self.status(), "usable")

    def test_preclose_owned_refusal_offers_no_grant(self):
        """A route grant would be spent and the preclose hook would still deny."""
        self.seed(f"{FORGE}#2600", 3, "runner", "override", decider=route_store.OVERRIDE)
        gh = FakeGitHub(FORGE, files=["tools/hooks/x.py"],
                        labels=["tooling-exception", pre.PRECLOSE_LABEL])
        result = self.run_hook(gh)
        self.assertTrue(self.denied(result))
        self.assertNotIn("FORCE", result["systemMessage"])

    def test_path_two_without_the_label_still_offers_the_grant(self):
        self.seed(f"{FORGE}#2600", 3, "runner", "override", decider=route_store.OVERRIDE)
        gh = FakeGitHub(FORGE, files=["tools/hooks/x.py"], labels=[pre.PRECLOSE_LABEL])
        result = self.run_hook(gh)
        self.assertTrue(self.denied(result))
        self.assertIn("FORCE F2600 route", result["systemMessage"])

    def test_a_command_outside_the_bound_form_never_releases(self):
        """Only `BOUND_MERGE` releases: anything else keeps the grant unspent."""
        pin = f"gh pr merge 9 --repo {HRSE} --squash --match-head-commit {HEAD}"
        for command in (f"{pin}#x --match-head-commit {OTHER}", f"{pin} && gh pr merge 10 --repo {HRSE} --squash --match-head-commit {OTHER}",
                        f"{pin} --auto", f"{pin} --disable-auto", f"{pin} --admin", f"{pin} --rebase",
                        f"gh pr merge 9 --repo {HRSE} --merge --match-head-commit {HEAD}",
                        f"gh pr merge 9 --repo {HRSE} --match-head-commit {HEAD}",
                        f"GH_HOST=other.example {pin}"):
            with self.subTest(command=command):
                self.grant()
                result = self.run_hook(self.gh(), command=command)
                self.assertTrue(self.denied(result))
                self.assertEqual(self.status(), "usable")

    def test_a_refused_spend_denies_the_merge(self):
        """The refusal behind AC2's once, for two merges racing one grant."""
        self.grant()
        with mock.patch.object(force_grant, "consume", side_effect=force_grant.GrantRefused("spent")):
            result = self.run_hook(self.gh())
        self.assertTrue(self.denied(result))
        self.assertIn("could not be spent", result["systemMessage"])

    def test_a_grant_is_spent_even_where_preclose_then_denies(self):
        """The handoff's accepted trade (R-0418): a merge another hook stops needs a new line."""
        self.grant()
        result = self.run_hook(FakeGitHub(HRSE, labels=("tooling-exception",)))
        self.assertFalse(self.denied(result))
        self.assertEqual(self.status(), "consumed")

    def test_a_tooling_exception_merge_with_a_receipt_releases(self):
        self.grant()
        gh = FakeGitHub(HRSE, labels=("tooling-exception", pre.PRECLOSE_LABEL))
        self.assertFalse(self.denied(self.run_hook(gh, receipt_ok=True)))
        self.assertEqual(self.status(), "consumed")


if __name__ == "__main__":
    unittest.main()
