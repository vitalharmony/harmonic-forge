#!/usr/bin/env python3
"""`/release X.Y` approves that release's own merge, and nothing else (harmonic-forge#2150)."""
import io
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

HOOKS = Path(__file__).resolve().parent
ROOT = HOOKS.parents[1]
for folder in (HOOKS, ROOT / "tools" / "gh", ROOT / "skills" / "release"):
    sys.path.insert(0, str(folder))
import batch_auth as ba
import batch_preflight as bp
import batch_provenance
import expand_lane_shorthand as shorthand
import release_grant as rg
import release_profile

SHA, OTHER = "a" * 40, "b" * 40
MERGE = f"gh pr merge 77 --repo {rg.REPO} --squash --match-head-commit {SHA}"
DOCS = [["release-notes/v0.5.0.md", "added"], ["README.md", "modified"], ["docs/ROADMAP.md", "modified"],
        ["docs/ide.md", "modified"], ["infographic/machine.html", "modified"]]


class Fixture(unittest.TestCase):
    """A release PR as GitHub reports it, a green CI judge and a private state folder."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name) / "batch-authorized.json"
        self.record = Path(folder.name) / rg.FILE_NAME
        self.pull = {"number": 77, "headRefName": "release/0.5.0", "headRefOid": SHA, "baseRefName": "main",
                     "isCrossRepository": False, "mergedAt": None}
        self.pulls: list[dict] | None = [self.pull]
        self.files = [list(row) for row in DOCS]
        self.calls: list[list[str]] = []
        self.ci = ("green", "verify:success", SHA)
        self.origin = rg.REPO
        self.sent = "/release 0.5"

        def runner(repo, deadline):
            def run(cmd):
                self.calls.append(cmd)
                body = self.pulls if cmd[1] == "pr" else self.files
                return (1, "HTTP 500") if body is None else (0, json.dumps(body))
            return run

        for target, name, value in (
                (ba, "_ci_runner", runner), (ba, "_HOOK_T0", time.monotonic()),
                (ba, "merge_ci_state", lambda *a, **k: self.ci),
                (ba, "_pr_carriers", lambda *a: ("release/0.5.0", "Release v0.5.0 (harmonic-forge#1523)")),
                (ba, "cwd_repo", lambda cwd, **k: self.origin if cwd == "/repo" else None),
                (batch_provenance, "proof_refusal",
                 lambda prompt: None if prompt == self.sent else "not the prompt that was sent")):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        env = mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"})
        env.start()
        self.addCleanup(env.stop)

    def type(self, prompt: str = "/release 0.5") -> str:
        self.sent = prompt
        return rg.authorize(prompt, "/repo", "s1", self.state)

    def decide(self, command: str = MERGE):
        return ba.decide(command, state_path=self.state)

    def age(self, hours: float) -> None:
        """Move the clock, so what is tested is the expiry that was recorded."""
        later = ba._now() + timedelta(hours=hours)
        patch = mock.patch.object(ba, "_now", return_value=later)
        patch.start()
        self.addCleanup(patch.stop)


class WriteTests(Fixture):
    def test_a_typed_line_records_one_approval_for_twelve_hours(self) -> None:
        self.assertIn("recorded the merge approval for release/0.5.0", self.type("  /release 0.5\n"))
        record = json.loads(self.record.read_text())
        self.assertEqual((record["version"], record["session_id"]), ("0.5", "s1"))
        self.age(11.9)
        self.assertEqual(self.decide()[0], "allow")

    def test_the_receipt_says_that_an_earlier_approval_is_replaced(self) -> None:
        self.type()
        self.assertIn("replaces any earlier release approval", self.type("/release 0.6"))
        self.assertEqual(self.decide()[0], "ask")

    def test_a_release_after_zero_nine_is_accepted(self) -> None:
        self.assertIn("release/1.0.0", self.type("/release 1.0"))

    def test_the_version_form_is_the_release_skills_own(self) -> None:
        self.assertEqual(rg.VERSION.pattern, release_profile.VERSION.pattern)

    def test_a_line_that_is_not_alone_records_nothing(self) -> None:
        for prompt in ("/release 0.5 please", "/release 0.5\nand more", "/release", "/release 0.10",
                       "/release 0.5.0", "/release 0.\u0665", "/release 1.\u0665"):
            with self.subTest(prompt):
                self.assertIn("no merge approval recorded", self.type(prompt))
                self.assertFalse(self.record.exists())

    def test_any_other_prompt_is_silent(self) -> None:
        for prompt in ("hello /release 0.5", "please\n/release 0.5", "/releases 0.5"):
            with self.subTest(prompt):
                self.assertEqual(self.type(prompt), "")
                self.assertFalse(self.record.exists())

    def test_without_proof_of_a_person_nothing_is_recorded(self) -> None:
        with mock.patch.object(batch_provenance, "proof_refusal", return_value="no proof"):
            self.assertIn("no proof", self.type())
        self.assertFalse(self.record.exists())

    def test_a_session_without_an_entrypoint_records_nothing(self) -> None:
        with mock.patch.dict(os.environ):
            del os.environ["CLAUDE_CODE_ENTRYPOINT"]
            self.assertIn("no merge approval recorded", self.type())
        self.assertFalse(self.record.exists())

    def test_outside_a_forge_checkout_nothing_is_recorded(self) -> None:
        for origin, says in (("vitalharmony/hrse", "no release approval in this repo"), (None, "could not be read")):
            with self.subTest(origin):
                self.origin = origin
                self.assertIn(says, self.type())
                self.assertFalse(self.record.exists())

    def test_the_prompt_hook_writes_it_and_says_so(self) -> None:
        self.sent = "  /release 0.5\n"  # the proof is of the prompt as it was sent
        payload = json.dumps({"prompt": self.sent, "cwd": "/repo", "session_id": "s1"})
        with mock.patch.object(ba, "STATE_PATH", self.state), \
                mock.patch.object(sys, "stdin", io.StringIO(payload)), \
                mock.patch.object(sys, "stdout", io.StringIO()) as out, \
                mock.patch.object(shorthand.manifest_overlay, "_REFUSED", None), \
                mock.patch.object(shorthand, "record_attribution"), \
                mock.patch.object(shorthand, "record_attention"):
            shorthand.main()
        self.assertEqual(json.loads(self.record.read_text())["session_id"], "s1")
        self.assertIn("recorded the merge approval", out.getvalue())

    def test_a_scheduled_prompt_may_not_carry_the_line(self) -> None:
        """Nor may a line that the writer reads look like something else to the guard."""
        refused = "grant guard"
        self.assertIn(refused, self.schedule("/release 0.5") or "")
        spaces = [chr(n) for n in range(sys.maxunicode + 1) if chr(n).isspace()]
        read = [s for s in spaces if self.type(f"{s}/release 0.5")]
        self.assertIn(" ", read)
        for space in read:
            with self.subTest(repr(space)):
                self.assertIn(refused, self.schedule(f"{space}/release 0.5") or "")

    def schedule(self, prompt: str) -> str | None:
        import auto_ae_toggle
        return auto_ae_toggle.guard({"tool_name": "CronCreate", "tool_input": {"prompt": prompt}})


class DecideTests(Fixture):
    def test_the_release_pr_merges_with_no_batch_line(self) -> None:
        self.type()
        self.assertEqual(self.decide(), ("allow", "Release-authorized (/release 0.5)"))

    def test_the_two_reads_are_exactly_these(self) -> None:
        """The answers above are canned, so the questions are held here."""
        self.type()
        self.decide()
        self.assertEqual(self.calls, [
            ["gh", "pr", "list", "--repo", rg.REPO, "--head", "release/0.5.0", "--state", "all", "--limit",
             "1000", "--json", "number,state,headRefName,headRefOid,baseRefName,isCrossRepository,mergedAt"],
            ["gh", "api", f"repos/{rg.REPO}/compare/main...{SHA}", "--jq", "[.files[] | [.filename, .status]]"]])

    def test_a_merged_pr_from_the_branch_ends_it(self) -> None:
        """Whatever the hook after the merge did: GitHub says it on every read."""
        self.type()
        merged = {**self.pull, "number": 70, "mergedAt": "2026-12-26T00:00:00Z"}
        self.pulls = [self.pull, merged]
        self.assertEqual(self.decide()[0], "ask")
        self.pulls = [{**merged, "number": 77}]
        self.assertEqual(self.decide()[0], "ask")

    def test_prs_like_it_that_never_used_it_leave_it(self) -> None:
        """A closed attempt, a fork's merged branch of that name, and another base."""
        self.type()
        merged = {**self.pull, "number": 70, "mergedAt": "2026-12-26T00:00:00Z"}
        for other in ({**self.pull, "number": 70}, {**merged, "isCrossRepository": True},
                      {**merged, "baseRefName": "release/0.4.0"}):
            with self.subTest(other):
                self.pulls = [other, self.pull]
                self.assertEqual(self.decide()[0], "allow")

    def test_any_other_pr_asks(self) -> None:
        self.type()
        for change in ({"isCrossRepository": True}, {"isCrossRepository": None}, {"baseRefName": "release/0.4.0"},
                       {"headRefName": "release/0.5.0-x"}, {"number": 78}):
            with self.subTest(change), mock.patch.dict(self.pull, change):
                self.assertEqual(self.decide()[0], "ask")

    def test_any_other_change_asks(self) -> None:
        self.type()
        for files in (DOCS + [["tools/x.py", "added"]], [["release-notes/v0.6.0.md", "added"]],
                      [["README.md", "removed"]], [["README.md", "renamed"]], [],
                      DOCS + [["infographic/index.html", "modified"]],
                      DOCS[:-1] + [[rg.PAGE, "removed"]], DOCS[:-1] + [[rg.PAGE, "renamed"]]):
            with self.subTest(files):
                self.files = files
                self.assertEqual(self.decide()[0], "ask")

    def test_a_read_that_fails_asks(self) -> None:
        self.type()
        for name in ("pulls", "files"):
            with self.subTest(name), mock.patch.object(self, name, None):
                self.assertEqual(self.decide()[0], "ask")

    def test_ci_must_be_green(self) -> None:
        self.type()
        for state in ("red", "pending", "absent", "unknown"):
            with self.subTest(state):
                self.ci = (state, "x", SHA)
                self.assertEqual(self.decide()[0], "ask")

    def test_the_judged_commit_must_be_the_one_whose_files_were_read(self) -> None:
        self.type()
        self.ci = ("green", "x", OTHER)
        verdict, reason = self.decide(MERGE.replace(SHA, OTHER))
        self.assertEqual(verdict, "ask")
        self.assertIn("head moved", reason)

    def test_the_merge_must_be_pinned_to_the_judged_commit(self) -> None:
        self.type()
        for command in (MERGE.replace(SHA, OTHER), MERGE.split(" --match")[0], MERGE + " && true"):
            with self.subTest(command):
                self.assertEqual(self.decide(command)[0], "ask")

    def test_it_lapses_after_twelve_hours_and_typing_it_again_renews_it(self) -> None:
        self.type()
        self.age(12.1)
        self.assertEqual(self.decide()[0], "ask")
        self.type()
        self.assertEqual(self.decide()[0], "allow")

    def test_it_grants_no_close(self) -> None:
        self.type()
        self.assertEqual(self.decide(f"gh issue close 1523 --repo {rg.REPO}")[0], "ask")

    def test_no_record_means_no_read_and_todays_answer(self) -> None:
        self.assertEqual(self.decide()[0], "ask")
        ba.authorize(["F1523"], state_path=self.state)
        self.assertEqual(self.decide(), ("allow", "BATCH-authorized (F1523)"))
        self.assertEqual(self.calls, [])

    def test_another_repo_means_no_read(self) -> None:
        self.type()
        self.decide(MERGE.replace(rg.REPO, "vitalharmony/hrse"))
        self.assertEqual(self.calls, [])

    def test_a_pr_it_does_not_cover_can_still_merge_under_batch(self) -> None:
        self.type()
        self.files = DOCS + [["tools/x.py", "added"]]
        ba.authorize(["F1523"], state_path=self.state)
        self.assertEqual(self.decide(), ("allow", "BATCH-authorized (F1523)"))

    def test_a_damaged_record_covers_nothing(self) -> None:
        for text in ("[]", "{}", "x", '{"version": "../x", "expires_at": "2999-01-01T00:00:00+00:00"}',
                     '{"version": "0.5", "expires_at": "2999-01-01T00:00:00"}'):
            with self.subTest(text):
                self.record.write_text(text)
                self.assertEqual(self.decide()[0], "ask")

    def test_it_is_not_a_batch_lease(self) -> None:
        import _auto_ae
        self.type()
        self.assertFalse(self.state.exists())
        with mock.patch.object(ba, "STATE_PATH", self.state):
            self.assertFalse(_auto_ae.live_leases())

    def test_the_fixed_files_are_the_profiles(self) -> None:
        """A page added to the profile needs a decision here too: the approval must not widen unseen."""
        profile = json.loads((ROOT / ".claude" / "release.config.json").read_text())
        expected = {f"{profile['notes_dir']}/v0.5.0.md", *profile["docs"]}
        self.assertEqual(rg.allowed_files("0.5"), expected)


class ReportTests(Fixture):
    def row(self, status: str = bp.UNMET) -> bp.Finding:
        with mock.patch.object(ba, "STATE_PATH", self.state):
            return bp.check_release("F1523", rg.REPO, "77", bp.Finding("F1523", "batch authorization", status, "b"))

    def test_a_covered_pr_says_so(self) -> None:
        self.type()
        for status in (bp.UNMET, bp.OK, bp.UNKNOWN):
            with self.subTest(status):
                self.assertIn("covered by the operator's `/release 0.5`", self.row(status).detail)

    def test_every_row_that_covers_nothing_carries_the_skills_phrase(self) -> None:
        skill = (ROOT / "skills" / "release" / "SKILL.md").read_text()
        self.assertIn(f"`{rg.NOT_COVERED_PHRASE}`", skill)
        self.assertIn(rg.NOT_COVERED_PHRASE, self.row().detail)
        self.type()
        self.files = DOCS + [["tools/x.py", "added"]]
        row = self.row().detail
        self.assertIn(rg.NOT_COVERED_PHRASE, row)
        self.assertIn("tools/x.py", row)

    def test_a_lapsed_approval_offers_a_renewal_only_where_one_would_cover(self) -> None:
        self.type()
        self.age(12.1)
        row = self.row().detail
        self.assertIn(rg.NOT_COVERED_PHRASE, row)
        self.assertIn("typing it again renews it", row)
        self.files = DOCS + [["tools/x.py", "added"]]
        row = self.row().detail
        self.assertIn("tools/x.py", row)
        self.assertNotIn("renews", row)

    def test_a_failed_read_of_a_lapsed_approval_is_could_not_check(self) -> None:
        self.type()
        self.age(12.1)
        for name in ("pulls", "files"):
            with self.subTest(name), mock.patch.object(self, name, None):
                row = self.row()
                self.assertEqual(row.status, bp.UNKNOWN)
                self.assertNotIn("renews", row.detail)

    def test_a_failed_read_is_never_not_covered(self) -> None:
        self.type()
        self.files = None
        row = self.row()
        self.assertEqual(row.status, bp.UNKNOWN)
        self.assertIn("could not check", row.detail)
        self.assertNotIn(rg.NOT_COVERED_PHRASE, row.detail)

    def test_an_old_approval_adds_nothing_to_another_prs_row(self) -> None:
        self.type()
        self.age(12.1)
        self.pulls = []
        self.assertNotIn("/release", self.row().detail)

    def test_a_live_batch_row_stays(self) -> None:
        self.type()
        self.files = None
        row = self.row(bp.OK)
        self.assertEqual((row.status, row.detail), (bp.NOTE, "b"))


if __name__ == "__main__":
    unittest.main()
