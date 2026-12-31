#!/usr/bin/env python3
"""Unit tests for expand_lane_shorthand.py (harmonic-forge#383)."""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tomllib
import unittest
import unittest.mock
import tempfile
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import expand_lane_shorthand as m
from test_batch_provenance import _session

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "onboard"))
from test_manifest_overlay import overlay_only_fixture, probe_from


def _run(prompt: str) -> dict | None:
    """Run the hook end to end, with the authorization store REDIRECTED.

    `main()` creates real BATCH authorizations (harmonic-forge#502), so a test
    feeding it a BATCH prompt writes to the operator's live store unless the
    path is redirected. This is done in the shared helper rather than in the
    one test that noticed, so every existing and future `main()` test is safe
    by construction — `test_batch_gloss_names_what_it_authorizes` passes
    `BATCH H767,F316` and silently extended two long-expired August grants by
    twelve hours before this guard existed.
    """
    import batch_auth as ba

    payload = {"prompt": prompt}
    out = io.StringIO()
    store = Path(tempfile.mkdtemp()) / "batch-authorized.json"
    with unittest.mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
         unittest.mock.patch.object(ba, "STATE_PATH", store), \
         unittest.mock.patch.object(m.manifest_overlay, "_REFUSED", None), \
         contextlib.redirect_stdout(out):
        m.main()
    text = out.getvalue().strip()
    return json.loads(text) if text else None


def setUpModule() -> None:
    """Who sent the prompt is not under test here. A Claude session's own
    entrypoint would ask for a proof (harmonic-forge#2133)."""
    env = mock.patch.dict(os.environ)
    env.start()
    unittest.addModuleCleanup(env.stop)
    os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)
    # No test reads a real issue: it has no preclose record (harmonic-forge#1869).
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
    for name, value in (("RUNNER", lambda *_a: mock.Mock(returncode=0, stdout="", stderr="")),
                        ("_CACHE", {})):
        patcher = mock.patch(f"preclose_record.{name}", value)
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)


class OverlayArmingDoesNotLeak(unittest.TestCase):
    """harmonic-forge#1663 AC6: `main()` arms `manifest_overlay.refuse_reads`
    for its process; run in-process here, it must leave the flag unset, or every
    later test in the single-process suite reads the overlay armed."""

    def test_main_runs_armed_and_the_helper_restores_the_flag(self) -> None:
        seen: list = []
        real = m.manifest_overlay.refuse_reads

        def spy(reason: str) -> None:
            real(reason)
            seen.append(m.manifest_overlay._REFUSED)

        with unittest.mock.patch.object(m.manifest_overlay, "refuse_reads", spy):
            _run("L2D H1304 please review")
        self.assertEqual(seen, ["expand_lane_shorthand.main"])
        self.assertIsNone(m.manifest_overlay._REFUSED)


class RealDocTests(unittest.TestCase):
    """AC1/AC3/AC4 against the actual rules/lane-shorthand.md, not a fixture --
    proves the parser works against the real doc, not an idealized shape."""

    def test_a_four_space_indented_fence_still_quotes_batch(self) -> None:
        prompt = "Here is the proposal:\n    ```\n    BATCH F1\n    ```"
        self.assertEqual(m.batch_keys(prompt), [])

    def test_lane_token_and_repo_token_both_expand(self) -> None:
        result = _run("L2D H1304 please review")
        self.assertIsNotNone(result)
        expanded = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("L2D [Lane 2 done", expanded)
        self.assertIn("H1304 [vitalharmony/hrse#1304]", expanded)

    def test_blocked_template_token_expands_for_every_lane(self) -> None:
        """AC1: L<N>B is a metavariable row in the doc, not a literal
        token -- L1B/L2B/L3B must each expand, not just the literal
        string 'L<N>B' nobody types."""
        for token in ("L1B", "L2B", "L3B"):
            with self.subTest(token=token):
                expanded = m.annotate(f"{token} status", Path(m.DOC_PATH).read_text())
                self.assertIn(f"{token} [Lane N is **blocked** — it could not run]", expanded)

    def test_original_text_preserved_verbatim(self) -> None:
        """AC3: additive annotation only -- the literal prompt text must
        still be findable, unmutated, inside the expanded output."""
        prompt = "L2D H1304 please review this carefully"
        result = _run(prompt)
        expanded = result["hookSpecificOutput"]["additionalContext"]
        stripped = expanded.split("\n", 1)[1]
        for word in prompt.split():
            self.assertIn(word, stripped)

    def test_token_inside_fenced_code_block_is_not_expanded(self) -> None:
        """AC4. Covers both a lane token AND a repo token inside the fence
        -- a fix that only special-cased one match group would pass a
        weaker version of this test (preclose review, test-honesty lens)."""
        prompt = "before\n```\nL2D H1304\n```\nafter"
        result = _run(prompt)
        if result is None:
            return  # no expansion anywhere outside the fence -- also correct
        expanded = result["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("[Lane 2 done", expanded)
        self.assertNotIn("[vitalharmony/hrse#1304]", expanded)

    def test_single_digit_repo_prefix_in_ordinary_prose_is_not_expanded(self) -> None:
        """AC4: the discrimination the docstring names for the repo-prefix
        branch (2+ digits) must actually hold. H1/H2/F5/P0/P1/O2 are all
        real prose collisions found live in preclose review (all 5 lenses)."""
        for prose in ("bump the H1 heading and the H2 spacing",
                      "press F5 to refresh",
                      "this is a P0 bug, escalate to P1",
                      "the O2 sensor reading"):
            with self.subTest(prose=prose):
                self.assertIsNone(_run(prose), f"{prose!r} should not expand any token")

    def test_two_digit_repo_prefix_still_expands(self) -> None:
        """The 2+-digit floor must not over-correct into never matching
        real issue numbers."""
        result = _run("see H26 for context")
        self.assertIsNotNone(result)
        self.assertIn("H26 [vitalharmony/hrse#26]", result["hookSpecificOutput"]["additionalContext"])

    def test_kenekted_prefix_expands_to_its_repo(self) -> None:
        """harmonic-forge#806: K, Y and D each name a real kenekted repo, so each
        expands to `owner/repo#N` like H and F do. The GitHub lookup is stubbed: the
        expansion is what is under test, not the network."""
        for prefix, repo in (("K", "kenekted/kenekted-platform"), ("Y", "kenekted/kenekted-ai"),
                             ("D", "kenekted/kenekted-docs")):
            with self.subTest(prefix=prefix), unittest.mock.patch.object(
                    m.subprocess, "run") as run:
                result = _run(f"checking {prefix}42 status")
            self.assertIsNotNone(result)
            expanded = result["hookSpecificOutput"]["additionalContext"]
            self.assertIn(f"{prefix}42 [{repo}#42]", expanded)
            # A repo on another account gets the gloss but never a live fetch: this hook has no
            # per-account identity, and `Y2038` / `D30` are ordinary prose.
            run.assert_not_called()

    def test_leasepal_prefix_expands_to_the_real_repo_slug(self) -> None:
        """harmonic-forge#800: LeasePAL-App-Prototype was onboarded, so the P
        row now names a real repo (`owner/repo` in backticks, like H/F/I/O)
        rather than the earlier 'projected, repo does not yet exist' caveat.
        A row shaped like the others produces the same clean `repo#N` gloss."""
        result = _run("track this under P42")
        self.assertIsNotNone(result)
        expanded = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("LeasePAL-ML/LeasePAL-App-Prototype#42", expanded)

    def test_eoq_gloss_is_not_truncated_mid_sentence(self) -> None:
        """The doc's Meaning paragraph hard-wraps; a non-DOTALL capture
        truncates mid-sentence (preclose review, 3 of 5 lenses, live-
        reproduced dangling 'It')."""
        result = _run("EOQ merge the doc fix for #334")
        self.assertIsNotNone(result)
        expanded = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("finish everything currently in flight first, then do this.", expanded)
        self.assertNotRegex(expanded, r"\bIt\]")

    def test_now_gloss_expands_only_at_line_start(self) -> None:
        """harmonic-forge#569 preclose review, live-reproduced: `NOW` is an
        ordinary English word, unlike `EOQ`/`BATCH`, so an unanchored
        `\\bNOW\\b` match injected the interrupt gloss into prose that
        merely discussed or quoted the token -- a docstring reference and a
        blockquoted sentence both got rewritten as a live interrupt
        instruction. Anchoring the directive match to the start of the
        line (its own documented grammar: `NOW` + trailing instruction)
        fixes both without touching the genuine leading-`NOW` case."""
        quoting = (
            "Preclose review. The issue says: requires an explicit `NOW` "
            "token or Esc.\n> I very rarely want to interrupt. NOW is the "
            "marker.\n"
        )
        result = _run(quoting)
        if result is not None:
            expanded = result["hookSpecificOutput"]["additionalContext"]
            self.assertNotIn("Abandon or suspend", expanded)
        else:
            self.assertIsNone(result)

        result = _run("NOW stop and look at this")
        self.assertIsNotNone(result)
        expanded = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Abandon or suspend current work", expanded)

    def test_batch_gloss_names_what_it_authorizes(self) -> None:
        result = _run("BATCH H767,F316")
        self.assertIsNotNone(result)
        expanded = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("issues", expanded)
        self.assertIn("gh pr merge", expanded)

    def test_batch_text_matches_what_batch_auth_mints(self) -> None:
        """harmonic-forge#911: the always-loaded BATCH section drifted from
        batch_auth.py after #612 (a close grant, a 2-hour window, a --ttl
        override). Checks the whole section, not only the injected gloss:
        the stale facts sat outside it."""
        import re
        import batch_auth
        import expand_lane_shorthand as els
        doc = els.DOC_PATH.read_text(encoding="utf-8")
        gloss = els.parse_named_directives(doc)["BATCH"]
        self.assertNotIn("gh issue close", gloss)
        start = doc.index("## `BATCH`")
        end = doc.find("\n## ", start + 1)
        section = doc[start:end if end != -1 else len(doc)]
        self.assertNotIn("gh issue close", section)
        self.assertNotIn("--ttl", section)
        # Every "<word> hour(s)" names the one window; a spelled-out or
        # different number fails (harmonic-forge#911 preclose).
        number = (r"\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|"
                  r"twelve|twenty[\w-]*|thirty[\w-]*|forty[\w-]*|forty-eight")
        windows = re.findall(rf"\b({number})\s*-?\s*(?:hours?|hrs?|h)\b", section, flags=re.I)
        self.assertTrue(windows, "the section states no window")
        self.assertEqual(set(windows), {str(int(batch_auth.DEFAULT_TTL_HOURS))})
        self.assertEqual(batch_auth.DEFAULT_ACTIONS, ("gh pr merge",))

    def test_l_prefix_never_treated_as_repo_prefix(self) -> None:
        """Directly asserts on the parsed prefix set (not on output that,
        when correct, simply doesn't exist) -- the doc reserves `L` and it
        never appears as a row in the Repo prefixes table. The original
        version of this test executed zero assertions when correct
        (preclose review, test-honesty lens)."""
        doc_text = Path(m.DOC_PATH).read_text()
        self.assertNotIn("L", m.parse_repo_prefixes(doc_text))

    def test_plain_prose_with_no_tokens_is_untouched(self) -> None:
        self.assertIsNone(_run("just a normal message with no shorthand at all"))

    def test_malformed_row_with_empty_account_cell_does_not_crash_other_tokens(self) -> None:
        """A doc row shaped like the K row (a repo column with no `/`, so
        `repo_issue_gloss` falls through to the account-fallback branch) but
        with a genuinely empty Account cell must degrade gracefully for its
        own token and must NOT poison expansion of unrelated, well-formed
        tokens in the same prompt (preclose review, correctness lens, live-
        reproduced IndexError swallowed by the outer fail-open, blanking the
        whole prompt). harmonic-forge#800 onboarded LeasePAL, so P's repo
        column now carries a real `owner/repo` slug and no longer exercises
        this branch -- K is the row that does."""
        doc_text = Path(m.DOC_PATH).read_text()
        broken_doc = doc_text.replace(
            "| `K` | `kenekted/kenekted-platform` | **`harmonicarchitect` — separate account, "
            "separate credentials**; board harmonicarchitect #1 |",
            "| `K` | ke'nekted |  |",
        )
        expanded = m.annotate("L2D H26 and K99", broken_doc)
        self.assertIn("L2D [Lane 2 done", expanded)
        self.assertIn("H26 [vitalharmony/hrse#26]", expanded)
        self.assertIn("K99 [ke'nekted issue #99 (account: unknown account)]", expanded)


class ParserFixtureTests(unittest.TestCase):
    """AC2: a row added to the doc expands with no hook change -- proven
    against a synthetic doc fixture the parser has never seen."""

    FIXTURE = """# Lane shorthand

## Lane status tokens

| Token | Meaning | Direction |
|---|---|---|
| `L9Z` | a brand new made-up token | lane -> operator |

## Repo prefixes

| Prefix | Repo | Account |
|---|---|---|
| `Q` | `vitalharmony/quux` | vitalharmony |
"""

    def test_new_row_expands_with_no_code_change(self) -> None:
        expanded = m.annotate("L9Z Q99 test", self.FIXTURE)
        self.assertIn("L9Z [a brand new made-up token]", expanded)
        self.assertIn("Q99 [vitalharmony/quux#99]", expanded)

    def test_malformed_doc_fails_open_on_missing_file(self) -> None:
        """AC2: an unreadable doc must not block the prompt."""
        prompt = "L2D H26 whatever"
        with unittest.mock.patch.object(m, "DOC_PATH", Path("/nonexistent/lane-shorthand.md")):
            result = _run(prompt)
        self.assertIsNone(result, "pass-through: no crash, no output, prompt unmodified downstream")

    def test_malformed_doc_fails_open_on_missing_headings(self) -> None:
        """AC2 names 'malformed', not just 'unreadable' -- a doc that
        exists but has no recognizable table structure at all must also
        fail open, via a genuinely different code path (build_annotator
        returning None) than the missing-file case above (preclose
        review, test-honesty lens: the two cases were previously
        indistinguishable because only the missing-file path was tested)."""
        garbage_doc = "# Not a real lane-shorthand doc\n\njust some prose with no tables.\n"
        self.assertEqual(m.annotate("L2D H26 whatever", garbage_doc), "L2D H26 whatever")

    def test_main_actually_blocks_nothing_with_the_real_doc_restored(self) -> None:
        """Pairs with the fail-open tests above: proves the SAME prompt
        does expand once the doc is healthy again, so 'no output' in the
        fail-open tests is demonstrated to mean 'skipped', not 'hook is
        permanently broken' (preclose review, test-honesty lens)."""
        result = _run("L2D H26 whatever")
        self.assertIsNotNone(result)


def _fake_gh_result(returncode=0, stdout="", stderr=""):
    result = unittest.mock.Mock()
    result.returncode = returncode
    result.stdout = stdout
    result.stderr = stderr
    return result


class LiveIssueReReadTests(unittest.TestCase):
    """harmonic-forge#397: a real repo-prefixed issue reference must
    trigger a live (uncached) `gh issue view` fetch, injected alongside
    the existing inline-gloss expansion."""

    def setUp(self):
        # Unfiltered rendering; see LiveIssueLane3Filter for LANE=3.
        patcher = unittest.mock.patch.dict(m.os.environ, {"LANE": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _issue_json(self, **overrides):
        data = {
            "title": "Some issue title",
            "state": "OPEN",
            "updatedAt": "2026-08-27T00:00:00Z",
            "body": "The full current body.",
            "comments": [
                {"author": {"login": "marcmangus"}, "createdAt": "2026-08-27T01:00:00Z", "body": "A comment."},
            ],
        }
        data.update(overrides)
        return json.dumps(data)

    def test_real_repo_ref_triggers_live_fetch_with_full_body_and_comments(self):
        with unittest.mock.patch.object(
            m.subprocess, "run", return_value=_fake_gh_result(stdout=self._issue_json())
        ) as run:
            result = _run("Implement H1304")
        self.assertIsNotNone(result)
        expanded = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("The full current body.", expanded)
        self.assertIn("A comment.", expanded)
        self.assertIn("marcmangus", expanded)
        run.assert_called_once()
        args = run.call_args[0][0]
        self.assertEqual(args[:3], ["gh", "issue", "view"])
        self.assertIn("1304", args)
        self.assertIn("vitalharmony/hrse", args)

    def test_fires_on_continuation_shaped_trigger_not_just_fresh_implement(self):
        """AC3: 'continue'/'unblocked'-shaped prompts must fetch live too --
        the match is on the token, not the surrounding verb."""
        for prompt in ("continue H1304", "H1304 unblocked", "unblocked, H1304"):
            with self.subTest(prompt=prompt):
                with unittest.mock.patch.object(
                    m.subprocess, "run", return_value=_fake_gh_result(stdout=self._issue_json())
                ) as run:
                    result = _run(prompt)
                self.assertIsNotNone(result)
                run.assert_called_once()

    def test_no_live_fetch_when_no_repo_ref_present(self):
        with unittest.mock.patch.object(m.subprocess, "run") as run:
            result = _run("L2D status update, no issue mentioned")
        self.assertIsNotNone(result)
        run.assert_not_called()

    def test_account_only_prefix_is_not_live_fetched(self):
        """A prefix whose repo cell is not an owner/repo slug has nothing to `gh issue view`.
        K used to be that row; harmonic-forge#806 gave it a real repo, so the property is
        pinned against a doc row that still has the account-only shape."""
        import tempfile
        old_row = ("| `K` | `kenekted/kenekted-platform` | **`harmonicarchitect` — separate account, "
                   "separate credentials**; board harmonicarchitect #1 |")
        doc = Path(m.DOC_PATH).read_text().replace(
            old_row, "| `K` | ke'nekted | **`harmonicarchitect` — separate account** |")
        self.assertNotEqual(doc, Path(m.DOC_PATH).read_text(), "the K row was not found to rewrite")
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "lane-shorthand.md"
            fixture.write_text(doc)
            with unittest.mock.patch.object(m, "DOC_PATH", fixture), \
                    unittest.mock.patch.object(m.subprocess, "run") as run:
                result = _run("checking K42 status")
        self.assertIsNotNone(result)  # inline gloss still fires
        run.assert_not_called()

    def test_fetch_failure_fails_open_with_explicit_marker_not_a_crash(self):
        with unittest.mock.patch.object(
            m.subprocess, "run", return_value=_fake_gh_result(returncode=1, stderr="not found")
        ):
            result = _run("Implement H1304")
        self.assertIsNotNone(result)
        expanded = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("live fetch failed", expanded)

    def test_timeout_fails_open_with_explicit_marker(self):
        with unittest.mock.patch.object(
            m.subprocess, "run", side_effect=m.subprocess.TimeoutExpired(cmd="gh", timeout=8)
        ):
            result = _run("Implement H1304")
        self.assertIsNotNone(result)
        self.assertIn("live fetch failed", result["hookSpecificOutput"]["additionalContext"])

    def test_malformed_json_fails_open_with_explicit_marker(self):
        with unittest.mock.patch.object(
            m.subprocess, "run", return_value=_fake_gh_result(stdout="not json")
        ):
            result = _run("Implement H1304")
        self.assertIsNotNone(result)
        self.assertIn("live fetch failed", result["hookSpecificOutput"]["additionalContext"])

    def test_two_distinct_issue_refs_each_fetched_once(self):
        with unittest.mock.patch.object(
            m.subprocess, "run", return_value=_fake_gh_result(stdout=self._issue_json())
        ) as run:
            result = _run("H1304 and F383 both relevant")
        self.assertIsNotNone(result)
        self.assertEqual(run.call_count, 2)

    def test_repeated_ref_in_same_prompt_fetched_only_once(self):
        with unittest.mock.patch.object(
            m.subprocess, "run", return_value=_fake_gh_result(stdout=self._issue_json())
        ) as run:
            result = _run("H1304, see also H1304 again")
        self.assertIsNotNone(result)
        run.assert_called_once()

    def test_not_cached_across_separate_invocations(self):
        """AC2 'not cached' -- a second, separate hook invocation for the
        same issue must fetch live again, not reuse a prior result."""
        with unittest.mock.patch.object(
            m.subprocess, "run", return_value=_fake_gh_result(stdout=self._issue_json())
        ) as run:
            _run("Implement H1304")
            _run("Implement H1304")
        self.assertEqual(run.call_count, 2)


class LiveIssueContextSizeCaps(unittest.TestCase):
    """harmonic-forge#397/#399 preclose-inspection finding, live-reproduced
    at ~93k characters for one real issue: an unbounded fetch, re-injected
    in full on every continuation trigger, is unbounded context growth."""

    def setUp(self):
        # These assert unfiltered comment rendering; a LANE=3 session running
        # the suite would otherwise get the harmonic-forge#698 Lane 3 view.
        patcher = unittest.mock.patch.dict(m.os.environ, {"LANE": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_long_body_is_truncated_with_explicit_marker(self):
        long_body = "x" * (m._BODY_CHAR_CAP + 500)
        with unittest.mock.patch.object(
            m.subprocess, "run",
            return_value=_fake_gh_result(stdout=json.dumps({
                "title": "t", "state": "OPEN", "updatedAt": "2026-01-01T00:00:00Z",
                "body": long_body, "comments": [],
            })),
        ):
            block = m.fetch_issue_context("vitalharmony/hrse", "1")
        self.assertLess(len(block), len(long_body))
        self.assertIn("truncated", block)

    def test_short_body_is_not_truncated(self):
        with unittest.mock.patch.object(
            m.subprocess, "run",
            return_value=_fake_gh_result(stdout=json.dumps({
                "title": "t", "state": "OPEN", "updatedAt": "2026-01-01T00:00:00Z",
                "body": "short", "comments": [],
            })),
        ):
            block = m.fetch_issue_context("vitalharmony/hrse", "1")
        self.assertIn("short", block)
        self.assertNotIn("truncated", block)

    def test_many_comments_shows_only_most_recent_with_omission_count(self):
        comments = [
            {"author": {"login": "u"}, "createdAt": f"2026-01-{i:02d}T00:00:00Z", "body": f"comment {i}"}
            for i in range(1, 21)
        ]
        with unittest.mock.patch.object(
            m.subprocess, "run",
            return_value=_fake_gh_result(stdout=json.dumps({
                "title": "t", "state": "OPEN", "updatedAt": "2026-01-01T00:00:00Z",
                "body": "b", "comments": comments,
            })),
        ):
            block = m.fetch_issue_context("vitalharmony/hrse", "1")
        # Most recent comments (highest-numbered) must be present...
        self.assertIn("comment 20", block)
        self.assertIn("comment 13", block)  # last 8 of 20 = comments 13-20
        # ...oldest ones must be dropped, not the newest.
        self.assertNotIn("comment 1\n", block)
        self.assertNotIn("comment 12", block)
        self.assertIn("12 earlier omitted", block)

    def test_few_comments_shows_all_with_no_omission_note(self):
        comments = [
            {"author": {"login": "u"}, "createdAt": "2026-01-01T00:00:00Z", "body": "only one"},
        ]
        with unittest.mock.patch.object(
            m.subprocess, "run",
            return_value=_fake_gh_result(stdout=json.dumps({
                "title": "t", "state": "OPEN", "updatedAt": "2026-01-01T00:00:00Z",
                "body": "b", "comments": comments,
            })),
        ):
            block = m.fetch_issue_context("vitalharmony/hrse", "1")
        self.assertIn("only one", block)
        self.assertNotIn("omitted", block)

    def test_long_individual_comment_is_truncated(self):
        long_comment = "y" * (m._COMMENT_CHAR_CAP + 500)
        with unittest.mock.patch.object(
            m.subprocess, "run",
            return_value=_fake_gh_result(stdout=json.dumps({
                "title": "t", "state": "OPEN", "updatedAt": "2026-01-01T00:00:00Z",
                "body": "b",
                "comments": [{"author": {"login": "u"}, "createdAt": "2026-01-01T00:00:00Z", "body": long_comment}],
            })),
        ):
            block = m.fetch_issue_context("vitalharmony/hrse", "1")
        self.assertLess(len(block), len(long_comment))
        self.assertIn("truncated", block)

    def test_end_to_end_injected_block_stays_well_under_the_measured_regression_size(self):
        """The concrete regression this exists to prevent: ~93k chars for
        one real issue. Worst case (max body + max comments, all at cap)
        must stay a small fraction of that."""
        comments = [
            {"author": {"login": "u"}, "createdAt": "2026-01-01T00:00:00Z", "body": "z" * m._COMMENT_CHAR_CAP}
            for _ in range(30)
        ]
        with unittest.mock.patch.object(
            m.subprocess, "run",
            return_value=_fake_gh_result(stdout=json.dumps({
                "title": "t", "state": "OPEN", "updatedAt": "2026-01-01T00:00:00Z",
                "body": "x" * m._BODY_CHAR_CAP, "comments": comments,
            })),
        ):
            block = m.fetch_issue_context("vitalharmony/hrse", "1")
        self.assertLess(len(block), 20000)


class LiveIssueLane3Filter(unittest.TestCase):
    """harmonic-forge#698: the live re-read ran before Lane 3 could use
    `fetch_lane1_context.py`, so every issue-numbered trigger put Lane 2's
    completion comment into Lane 3's context before spec derivation
    (R-0163). Two hrse specs were voided for it."""

    HANDOFF = "## Handoff\nscope\n\n<!-- l1-post v1; kind=handoff; posted-by=LANE1 -->"
    L2D = "## L2D -- receipt-backed status\nLANE2 SECRET RESULT"
    READY = "## Ready for Lane 3\n\n<!-- l1-post v1; kind=ready-for-l3; posted-by=LANE1 -->"
    L2_DISCUSSION = "LANE2 DISCUSSION TEXT\n\n<!-- l1-post v1; kind=discussion; posted-by=LANE2 -->"
    L1_DISCUSSION = "Lane 1 ruling\n\n<!-- l1-post v1; kind=discussion; posted-by=LANE1 -->"

    def _block(self, lane, bodies=None):
        bodies = bodies or [self.HANDOFF, self.L2D, self.L2_DISCUSSION,
                            self.L1_DISCUSSION, self.READY]
        comments = [{"author": {"login": "u"}, "createdAt": "2026-01-01T00:00:00Z", "body": b}
                    for b in bodies]
        with unittest.mock.patch.object(
            m.subprocess, "run",
            return_value=_fake_gh_result(stdout=json.dumps({
                "title": "t", "state": "OPEN", "updatedAt": "2026-01-01T00:00:00Z",
                "body": "ISSUE BODY", "comments": comments,
            })),
        ):
            return m.fetch_issue_context("vitalharmony/hrse", "1", lane=lane)

    def test_lane3_sees_body_and_lane1_comments_only(self):
        block = self._block("3")
        self.assertIn("ISSUE BODY", block)
        self.assertIn("## Handoff", block)
        self.assertIn("Ready for Lane 3", block)
        self.assertIn("Lane 1 ruling", block)
        self.assertNotIn("LANE2 SECRET RESULT", block)
        self.assertNotIn("LANE2 DISCUSSION TEXT", block)
        self.assertIn("3 Lane-1 comment(s) shown, 2 withheld", block)

    def test_lane3_default_reads_LANE_env(self):
        with unittest.mock.patch.dict(m.os.environ, {"LANE": "3"}):
            block = self._block(None)
        self.assertNotIn("LANE2 SECRET RESULT", block)

    def test_other_lanes_unchanged(self):
        for lane in ("1", "2", ""):
            with self.subTest(lane=lane):
                block = self._block(lane)
                self.assertIn("LANE2 SECRET RESULT", block)
                self.assertIn("LANE2 DISCUSSION TEXT", block)
                self.assertNotIn("Lane 3 view", block)

    def test_lane3_stays_filtered_after_its_own_spec_is_posted(self):
        """DJC 1: the filter does not lift on a Lane 3 spec."""
        spec = "## Lane 3 test spec\n\n<!-- l1-post v1; kind=discussion; posted-by=LANE3 -->"
        block = self._block("3", [self.HANDOFF, self.L2D, spec])
        self.assertNotIn("LANE2 SECRET RESULT", block)

    def test_lane3_filter_load_failure_withholds_everything(self):
        with unittest.mock.patch.object(m, "_lane1_comment_filter", return_value=None):
            block = self._block("3")
        self.assertIn("ISSUE BODY", block)
        self.assertNotIn("LANE2 SECRET RESULT", block)
        self.assertNotIn("## Handoff", block)
        self.assertIn("all 5 comment(s) withheld", block)

    def test_lane3_omission_line_never_points_at_the_full_thread(self):
        """preclose finding: more than 8 Lane-1 comments printed the
        `gh issue view --comments` hint, which returns Lane 2's L2D."""
        bodies = [self.L1_DISCUSSION] * 9 + [self.L2D]
        block = self._block("3", bodies)
        self.assertIn("1 earlier omitted -- `fetch_lane1_context.py", block)
        self.assertNotIn("--comments`", block)
        self.assertNotIn("LANE2 SECRET RESULT", block)

    def test_lane3_pull_request_body_and_comments_withheld(self):
        with unittest.mock.patch.object(
            m.subprocess, "run",
            return_value=_fake_gh_result(stdout=json.dumps({
                "title": "t", "state": "OPEN", "updatedAt": "2026-01-01T00:00:00Z",
                "url": "https://github.com/vitalharmony/hrse/pull/7",
                "body": "IMPLEMENTER REPORT",
                "comments": [{"author": {"login": "u"}, "createdAt": "x", "body": self.HANDOFF}],
            })),
        ):
            block = m.fetch_issue_context("vitalharmony/hrse", "7", lane="3")
            unfiltered = m.fetch_issue_context("vitalharmony/hrse", "7", lane="1")
        self.assertNotIn("IMPLEMENTER REPORT", block)
        self.assertNotIn("## Handoff", block)
        self.assertIn("pull request", block)
        self.assertIn("IMPLEMENTER REPORT", unfiltered)

    def test_filter_is_imported_not_copied(self):
        loaded = m._lane1_comment_filter()
        import fetch_lane1_context  # on sys.path via the call above
        self.assertIs(loaded, fetch_lane1_context.is_lane1_comment)


class LiveIssueAggregateFetchCap(unittest.TestCase):
    """harmonic-forge#397/#399 preclose-inspection finding, round 2, live-
    reproduced at 243k characters for 25 refs in one prompt: the per-issue
    cap alone doesn't bound a multi-issue prompt. `_MAX_LIVE_FETCHES`
    bounds both aggregate size and worst-case wall time."""

    def _issue_json(self):
        return json.dumps({
            "title": "t", "state": "OPEN", "updatedAt": "2026-01-01T00:00:00Z",
            "body": "b", "comments": [],
        })

    def test_refs_beyond_the_cap_are_not_fetched(self):
        prompt = " ".join(f"H130{i}" for i in range(9))  # 9 distinct real-shaped refs
        with unittest.mock.patch.object(
            m.subprocess, "run", return_value=_fake_gh_result(stdout=self._issue_json())
        ) as run:
            result = _run(prompt)
        self.assertIsNotNone(result)
        self.assertEqual(run.call_count, m._MAX_LIVE_FETCHES)

    def test_skipped_refs_get_an_explicit_not_fetched_marker(self):
        prompt = " ".join(f"H130{i}" for i in range(9))
        with unittest.mock.patch.object(
            m.subprocess, "run", return_value=_fake_gh_result(stdout=self._issue_json())
        ):
            result = _run(prompt)
        expanded = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("not fetched", expanded)
        self.assertIn(f"more than {m._MAX_LIVE_FETCHES}", expanded)

    def test_refs_at_or_under_the_cap_are_all_fetched(self):
        prompt = " ".join(f"H130{i}" for i in range(m._MAX_LIVE_FETCHES))
        with unittest.mock.patch.object(
            m.subprocess, "run", return_value=_fake_gh_result(stdout=self._issue_json())
        ) as run:
            result = _run(prompt)
        self.assertIsNotNone(result)
        self.assertEqual(run.call_count, m._MAX_LIVE_FETCHES)
        expanded = result["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("not fetched", expanded)

    def test_aggregate_size_stays_bounded_regardless_of_ref_count_named(self):
        """The concrete regression: 25 refs measured at 243k chars live.
        Worst case here (cap-many refs, each at its own per-issue cap)
        must stay a small, predictable multiple of one issue's cap."""
        prompt = " ".join(f"H13{i:02d}" for i in range(25))
        big_issue = json.dumps({
            "title": "t", "state": "OPEN", "updatedAt": "2026-01-01T00:00:00Z",
            "body": "x" * m._BODY_CHAR_CAP,
            "comments": [
                {"author": {"login": "u"}, "createdAt": "2026-01-01T00:00:00Z", "body": "z" * m._COMMENT_CHAR_CAP}
                for _ in range(30)
            ],
        })
        with unittest.mock.patch.object(
            m.subprocess, "run", return_value=_fake_gh_result(stdout=big_issue)
        ):
            result = _run(prompt)
        expanded = result["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(expanded), m._TOTAL_CHAR_CAP)


class MachineTextAndTotalCap(unittest.TestCase):
    """harmonic-forge#1778: nothing is expanded on machine-written text, and the
    whole output stays under the size at which Claude Code cuts it."""

    def _context(self, prompt: str, body: str = "x" * 9000, comments: int = 12, lane: str = "1"):
        """`(output, number of issue fetches)` for one prompt."""
        issue = json.dumps({
            "title": "t", "state": "OPEN", "updatedAt": "2026-01-01T00:00:00Z", "body": body,
            "comments": [{"author": {"login": "u"}, "createdAt": f"2026-01-{i + 1:02d}T00:00:00Z",
                          "body": f"c{i} " + "z" * 1400 + "\n<!-- l1-post v1; kind=discussion; posted-by=LANE1 -->"}
                         for i in range(comments)]})
        with mock.patch.dict(os.environ, {"LANE": lane}), mock.patch.object(
                m.subprocess, "run", return_value=_fake_gh_result(stdout=issue)) as run:
            result = _run(prompt)
        # Only the issue reads: the first call in a process also runs one cached
        # `git remote get-url origin` through the same `subprocess.run`.
        fetches = sum(call.args[0][:3] == ["gh", "issue", "view"] for call in run.call_args_list)
        return (result["hookSpecificOutput"]["additionalContext"] if result else ""), fetches

    def test_a_task_notification_is_not_expanded_or_fetched(self):
        text = "<task-notification>\n<summary>H26 is L3F</summary>\n</task-notification>"
        self.assertEqual(self._context(text), ("", 0))

    def test_a_failed_envelope_test_expands_as_before(self):
        with mock.patch("batch_provenance.injected_envelope", side_effect=RuntimeError):
            output, fetches = self._context("<task-notification>H26</task-notification>")
        self.assertIn("### vitalharmony/hrse#26", output)
        self.assertEqual(fetches, 1)

    def test_an_envelope_naming_batch_still_prints_the_refusal(self):
        output, fetches = self._context("BATCH F1\n<task-notification>H26</task-notification>")
        self.assertIn("BATCH", output)
        self.assertNotIn("Lane-shorthand expansion", output)
        self.assertEqual(fetches, 0)

    def test_four_large_issues_fit_and_each_trim_is_named(self):
        output, fetches = self._context("H26 H27 H28 H29")
        self.assertLessEqual(len(output), 9500)
        self.assertEqual(fetches, 4)
        blocks = output.split("\n### ")[1:]
        self.assertEqual(len(blocks), 4)
        for block in blocks:
            self.assertGreater(block.count("x"), 1500)
            self.assertIn("more characters]", block)
        last = output.splitlines()[-1]
        for number in (26, 27, 28, 29):
            self.assertIn(f"### vitalharmony/hrse#{number} -- t [OPEN]", output)
            self.assertIn(f"`gh api repos/vitalharmony/hrse/issues/{number}/comments --paginate`", last)
            self.assertIn(f"`gh api repos/vitalharmony/hrse/issues/{number} --jq .body`", last)

    def test_the_oldest_comments_go_first_and_the_body_stays_whole(self):
        output, _ = self._context("H26", body="short body", comments=8)
        self.assertLessEqual(len(output), 9500)
        self.assertIn("short body", output)
        self.assertIn("\nc7 ", output)
        self.assertNotIn("\nc0 ", output)
        self.assertNotIn("--jq .body", output.splitlines()[-1])

    def test_lane3_is_pointed_at_the_filtered_fetch_only(self):
        output, _ = self._context("H26 H27", lane="3")
        self.assertLessEqual(len(output), 9500)
        last = output.splitlines()[-1]
        self.assertIn("`fetch_lane1_context.py --repo vitalharmony/hrse --issue 26`", last)
        self.assertNotIn("gh api", last)

    def test_many_unfetched_issues_collapse_to_one_line(self):
        numbers = range(1300, 1384)
        output, fetches = self._context(" ".join(f"H{n}" for n in numbers))
        self.assertLessEqual(len(output), 9500)
        self.assertEqual(fetches, 4)
        line = next(li for li in output.splitlines() if li.startswith("Not fetched"))
        self.assertEqual([n for n in numbers if f"vitalharmony/hrse#{n}" not in line], [1300, 1301, 1302, 1303])

    def _assert_accounted(self, output: str, numbers, repo: str, fetched: int = 4):
        """Every named issue is printed or counted, and the trim note is whole."""
        self.assertLessEqual(len(output), 9500)
        lines = output.splitlines()
        self.assertTrue(lines[-1].startswith("Trimmed to fit this hook's size limit."), lines[-1][:80])
        for number in list(numbers)[:fetched]:
            self.assertIn(f"### {repo}#{number} -- t [OPEN]", lines)
            self.assertIn(f"`gh api repos/{repo}/issues/{number} --jq .body`", lines[-1])
        line = next(li for li in lines if li.startswith("Not fetched"))
        listed = line.count(f"{repo}#")
        missing = len(numbers) - fetched - listed
        if missing:
            self.assertIn(f"; {missing} more named issue(s) are not listed here", line)
        else:
            self.assertNotIn("not listed here", line)
        return listed

    def test_more_issues_than_fit_ends_with_an_exact_count(self):
        numbers = range(1000, 1600)
        output, _ = self._context(" ".join(f"H{n}" for n in numbers))
        self.assertLess(self._assert_accounted(output, numbers, "vitalharmony/hrse"), 596)

    def test_the_trim_note_stays_whole_on_both_sides_of_the_list_limit(self):
        listed = {}
        for total in (*range(100, 134, 2), 184):
            numbers = range(1000, 1000 + total)
            output, _ = self._context("L3F " + " ".join(f"F{n}" for n in numbers) + " word" * 1000)
            listed[total] = self._assert_accounted(output, numbers, "vitalharmony/harmonic-forge")
        self.assertEqual(listed[100], 96)
        self.assertLess(listed[184], 180)

    def test_every_part_survives_the_limit_together(self):
        """Receipt, gloss, large issues, a failed fetch, unfetched issues, trim note."""
        real, receipt = m.fetch_issue_context, "RECEIPT " + "r" * 300
        with mock.patch.object(m, "authorize_batch", return_value=receipt), \
             mock.patch.object(m, "fetch_issue_context",
                               side_effect=lambda r, n: None if n == "27" else real(r, n)):
            output, _ = self._context("L3F H26 H27 H28 H29 H30 H31")
        self.assertLessEqual(len(output), 9500)
        self.assertTrue(output.startswith(receipt + "\n\n" + m._EXPANSION_HEAD + "L3F ["), output[:500])
        self.assertIn("### vitalharmony/hrse#27\n(live fetch failed", output)
        for number in (26, 28, 29):
            self.assertIn(f"### vitalharmony/hrse#{number} -- t [OPEN]", output)
        self.assertIn("before acting: vitalharmony/hrse#30, vitalharmony/hrse#31\n", output)
        last = output.splitlines()[-1]
        self.assertTrue(last.startswith("Trimmed to fit this hook's size limit."))
        self.assertTrue(last.endswith("`gh api repos/vitalharmony/hrse/issues/29 --jq .body`"))

    def test_the_receipt_is_first_and_unchanged(self):
        for blocks, skipped in (([], []), ([(("o/r", "1"), "### o/r#1 -- t\n" + "x" * 9000)], []),
                                ([(("o/r", "1"), None)], [("o/r", str(n)) for n in range(900)])):
            receipt = "R" * 4000
            output = m._fit(receipt, "gloss " + "g" * 9000, blocks, skipped)
            self.assertTrue(output.startswith(receipt + "\n\n" + m._EXPANSION_HEAD + "gloss "))
            self.assertLessEqual(len(output), 9500)

    def test_a_receipt_that_leaves_no_room_still_counts_the_issues(self):
        output = m._fit("R" * 9300, "", [(("o/r", "1"), "### o/r#1 -- t\nbody")], [("o/r", "2")])
        self.assertTrue(output.endswith("\n\n2 named issue(s) are not shown here: re-read them manually."))
        self.assertLessEqual(len(output), 9500)

    def test_space_small_issues_leave_goes_to_the_large_one(self):
        sizes = {"26": ("b" * 3000, 8), "27": ("tiny", 0), "28": ("tiny", 0), "29": ("tiny", 0)}

        def view(argv, **_):
            body, count = sizes.get(argv[3], ("", 0))
            return _fake_gh_result(stdout=json.dumps({
                "title": "t", "state": "OPEN", "updatedAt": "u", "body": body,
                "comments": [{"author": {"login": "u"}, "createdAt": "d", "body": f"c{i} " + "z" * 1400}
                             for i in range(count)]}))
        with mock.patch.dict(os.environ, {"LANE": "1"}), mock.patch.object(m.subprocess, "run", side_effect=view):
            output = _run("H26 H27 H28 H29")["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(output), 9500)
        self.assertIn("b" * 3000, output)
        for kept in ("\nc7 ", "\nc6 "):
            self.assertIn(kept, output)
        self.assertEqual(output.splitlines()[-1].count("gh api"), 1)

    def test_space_small_issues_leave_goes_to_the_prompt(self):
        prompt = "L3F H26 " + "word " * 1650
        output, _ = self._context(prompt, body="b" * 1000, comments=0)
        self.assertLessEqual(len(output), 9500)
        self.assertGreater(output.count("word"), 1400)
        self.assertIn("b" * 1000, output)

    def test_a_body_past_its_own_limit_is_named(self):
        output, _ = self._context("H26")
        self.assertIn("x" * 4000 + "\n...[truncated, 5000 more characters]", output)
        self.assertIn("`gh api repos/vitalharmony/hrse/issues/26 --jq .body`", output.splitlines()[-1])

    def test_a_body_cut_only_at_its_own_limit_is_named(self):
        """H26 fits without a cut; only the 4,000-character body limit trimmed it."""
        def view(argv, **_):
            body, count = {"26": ("x" * 9000, 0)}.get(argv[3], ("short", 8))
            return _fake_gh_result(stdout=json.dumps({
                "title": "t", "state": "OPEN", "updatedAt": "u", "body": body,
                "comments": [{"author": {"login": "u"}, "createdAt": "d", "body": f"c{i} " + "z" * 1400}
                             for i in range(count)]}))
        with mock.patch.dict(os.environ, {"LANE": "1"}), mock.patch.object(m.subprocess, "run", side_effect=view):
            output = _run("H26 H27")["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(output), 9500)
        self.assertIn("x" * 4000 + "\n...[truncated, 5000 more characters]", output)
        self.assertEqual(output.splitlines()[-1], (
            "Trimmed to fit this hook's size limit. Read the rest with -- "
            "vitalharmony/hrse#26: `gh api repos/vitalharmony/hrse/issues/26/comments --paginate`"
            " and `gh api repos/vitalharmony/hrse/issues/26 --jq .body`; "
            "vitalharmony/hrse#27: `gh api repos/vitalharmony/hrse/issues/27/comments --paginate`"))

    def test_every_receipt_length_near_the_limit_accounts_for_each_issue(self):
        block = [(("o/r", "1"), "### o/r#1 -- t\nbody")]
        for size in range(8900, 9390):
            for skipped in ([], [("o/r", "2")]):
                output = m._fit("R" * size, "", block, skipped)
                self.assertLessEqual(len(output), 9500, size)
                if f"{1 + len(skipped)} named issue(s) are not shown" not in output:
                    self.assertIn("### o/r#1 -- t", output, size)
                    self.assertEqual("o/r#2" in output, bool(skipped), size)

    def test_a_long_prompt_beside_a_large_issue_keeps_half_the_space(self):
        output, _ = self._context("L3F H26 " + "word " * 3000)
        self.assertLessEqual(len(output), 9500)
        self.assertGreater(output.count("word"), 850)

    def test_a_subagent_report_is_not_expanded_and_keeps_its_receipt(self):
        text = '<agent-message from="a1">\nH26 is L3F\n</agent-message>'
        self.assertEqual(self._context(text), ("", 0))
        output, fetches = self._context("BATCH F1\n" + text)
        self.assertIn("BATCH", output)
        self.assertNotIn(m._EXPANSION_HEAD, output)
        self.assertEqual(fetches, 0)

    def test_a_long_prompt_naming_no_issue_fits(self):
        output, fetches = self._context("L3F " + "word " * 6000)
        self.assertLessEqual(len(output), 9500)
        self.assertIn("...[truncated, ", output)
        self.assertEqual(fetches, 0)

    def test_a_failed_fetch_keeps_its_notice_beside_large_issues(self):
        real = m.fetch_issue_context
        with mock.patch.object(m, "fetch_issue_context",
                               side_effect=lambda r, n: None if n == "27" else real(r, n)):
            output, _ = self._context("H26 H27 H28")
        self.assertLessEqual(len(output), 9500)
        self.assertIn("### vitalharmony/hrse#27\n(live fetch failed", output)

    def test_an_output_under_the_cap_is_not_rebuilt(self):
        with mock.patch.object(m, "_fit", side_effect=AssertionError("rebuilt")):
            output, fetches = self._context("H26", body="b", comments=1)
        # Recorded from the hook as it was before harmonic-forge#1778.
        self.assertEqual(output, (
            "Lane-shorthand expansion (harmonic-forge#383):\nH26 [vitalharmony/hrse#26]\n\n"
            "Live issue re-read, mechanically enforced on every trigger (harmonic-forge#397, R-0212):\n\n"
            "### vitalharmony/hrse#26 -- t [OPEN]\nUpdated: 2026-01-01T00:00:00Z | Comments: 1\n\n"
            "Body:\nb\n\nComments:\n--- u @ 2026-01-01T00:00:00Z ---\nc0 " + "z" * 1400
            + "\n<!-- l1-post v1; kind=discussion; posted-by=LANE1 -->"))
        self.assertEqual(fetches, 1)


class BatchAuthorizationTests(unittest.TestCase):
    """AC1 — typing BATCH must create the authorization with no session action.

    Before this, `authorize()`'s only caller was its own CLI, so the actor
    that had to notice the keyword was the assistant session, from memory,
    every time. It did not: the state file's newest entry was eleven days
    stale while an unattended batch stalled for hours.
    """

    def test_the_operators_actual_message_yields_all_five_keys(self):
        """The message that filed harmonic-forge#502, verbatim. The first cut
        required keys ADJACENT to the token and returned [] for this —
        five keys, four intervening words, zero authorized."""
        prompt = ("BATCH these tooling issues F495, F497, F498, F500, H1631 - "
                  "implement, merge and close and don't stop or wait for HITL "
                  "as the batch definition allows")
        self.assertEqual(m.batch_keys(prompt),
                         ["F495", "F497", "F498", "F500", "H1631"])

    def test_the_terse_form_still_works(self):
        self.assertEqual(m.batch_keys("BATCH F495, F497 H1631"),
                         ["F495", "F497", "H1631"])

    def test_lowercase_batch_in_prose_authorizes_nothing(self):
        for prompt in ("the word batch in prose about F495",
                       "we should batch F495 and F497 someday"):
            with self.subTest(prompt=prompt):
                self.assertEqual(m.batch_keys(prompt), [])

    def test_the_token_alone_authorizes_nothing(self):
        self.assertEqual(m.batch_keys("BATCH"), [])
        self.assertEqual(m.batch_keys("BATCH is broken"), [])

    def test_keys_are_bounded_to_the_batch_line(self):
        """A later paragraph mentioning an unrelated issue is not swept in."""
        self.assertEqual(m.batch_keys("BATCH F495\n\nSeparately, H999 is open."),
                         ["F495"])

    def test_keys_are_deduplicated_in_order(self):
        self.assertEqual(m.batch_keys("BATCH F497 F495 F497"), ["F497", "F495"])

    def test_a_lane_trigger_is_not_a_batch(self):
        for prompt in ("L2B F496", "L3S H745", "Close F495"):
            with self.subTest(prompt=prompt):
                self.assertEqual(m.batch_keys(prompt), [])

    def test_authorize_batch_writes_two_merge_targets_and_no_close(self):
        """A cross-repo issue needs one merge per repo; harmonic-forge#497
        needed two and the single granted slot made the second prompt.
        harmonic-forge#612: no close target at all any more -- a batched
        issue closes by an explicit close command after its merge
        (harmonic-forge#911), never a direct BATCH grant."""
        import json as _json
        import batch_auth as ba

        tmp = Path(tempfile.mkdtemp()) / "state.json"
        with mock.patch.object(ba, "STATE_PATH", tmp):
            receipt = m.authorize_batch("BATCH F1, F2", state_path=tmp)
        self.assertIn("F1, F2", receipt)
        state = _json.loads(tmp.read_text())
        for key in ("F1", "F2"):
            actions = [t["action"] for t in state[key]["targets"]]
            self.assertEqual(actions.count("gh pr merge"), 2, key)
            self.assertEqual(actions.count("gh issue close"), 0, key)

    def test_a_non_batch_prompt_writes_nothing_and_returns_empty(self):
        import batch_auth as ba

        tmp = Path(tempfile.mkdtemp()) / "state.json"
        with mock.patch.object(ba, "STATE_PATH", tmp):
            self.assertEqual(
                m.authorize_batch("just a normal message", state_path=tmp), "")
        self.assertFalse(tmp.exists())

    def test_a_failure_is_reported_never_raised(self):
        """This runs on EVERY prompt. A failure here must never cost the
        operator their message."""
        import batch_auth as ba

        tmp = Path(tempfile.mkdtemp()) / "state.json"
        with mock.patch.object(ba, "top_up", side_effect=RuntimeError("boom")):
            receipt = m.authorize_batch("BATCH F1", state_path=tmp)
        self.assertIn("FAILED", receipt)
        self.assertIn("boom", receipt)


class BatchRearmTests(unittest.TestCase):
    """harmonic-forge#1145: an operator-typed BATCH line re-arms a key whose
    every target was revoked; a quoted (non-operator) line never does."""

    def _revoked_state(self) -> Path:
        import batch_auth as ba

        tmp = Path(tempfile.mkdtemp()) / "state.json"
        ba.authorize(["F1"], state_path=tmp)
        ba.revoke(["F1"], state_path=tmp)
        return tmp

    def _merges(self, tmp: Path) -> list[dict]:
        return [t for t in json.loads(tmp.read_text())["F1"]["targets"]
                if "merge" in t["action"]]

    def test_k1_operator_line_rearms_and_says_so(self) -> None:
        import batch_auth as ba

        tmp = self._revoked_state()
        with mock.patch.object(ba, "STATE_PATH", tmp):
            receipt = m.authorize_batch("BATCH F1", state_path=tmp)
        self.assertIn("re-armed F1 (nothing was left on the old grant; 2 fresh merge slots each", receipt)
        self.assertNotIn("extended F1", receipt)
        self.assertTrue(all(not t["consumed"] for t in self._merges(tmp)))

    def test_the_receipt_says_who_puts_a_forge_grant_on_github(self) -> None:
        """harmonic-forge#2242: the hook writes a local file, and `sync` posts it."""
        import batch_auth as ba

        command = "`python3 tools/gh/merge_grant.py sync`"
        for line, lane, ends in (("BATCH F1", "1", command), ("BATCH H2, F1", "", command),
                                 ("BATCH F1", "2", "Lane 1's next belt tick posts it."),
                                 ("BATCH F1", "3", "Lane 1's next belt tick posts it."),
                                 ("BATCH H2", "1", "(harmonic-forge#502).")):
            with self.subTest(line=line, lane=lane), mock.patch.dict(os.environ, {"LANE": lane}):
                tmp = Path(tempfile.mkdtemp()) / "state.json"
                with mock.patch.object(ba, "STATE_PATH", tmp):
                    receipt = m.authorize_batch(line, state_path=tmp)
                self.assertTrue(receipt.endswith(ends), receipt)
                self.assertEqual("merge_grant.py" in receipt, ends == command)

    def test_the_receipt_survives_the_live_hooks_own_path(self) -> None:
        """This module's setUpModule puts tools/gh on the path, which the live hook does
        not have at that point, so only a fresh process sees a missing one."""
        state = Path(tempfile.mkdtemp()) / "state.json"
        code = ("import sys, pathlib, expand_lane_shorthand as m; "
                "print(m.authorize_batch('BATCH F1', state_path=pathlib.Path(sys.argv[1])))")
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "CLAUDE_CODE_ENTRYPOINT")}
        done = subprocess.run([sys.executable, "-c", code, str(state)], cwd=Path(m.__file__).parent,
                              env={**env, "LANE": "1"}, capture_output=True, text=True, timeout=60)
        self.assertIn("BATCH: authorized F1", done.stdout, done.stderr)
        self.assertIn("merge_grant.py sync", done.stdout)

    def test_k5_a_non_operator_batch_line_never_rearms(self) -> None:
        import batch_auth as ba

        tmp = self._revoked_state()
        # A line the parser accepts, with its proof, but provenance refuses
        # (an SDK entrypoint).
        with mock.patch.object(ba, "STATE_PATH", tmp), \
                _session(b"BATCH F1", entrypoint="sdk-py"):
            receipt = m.authorize_batch("BATCH F1", state_path=tmp)
        self.assertIn("BATCH REFUSED", receipt)
        self.assertTrue(all(str(t["consumed_by"]).startswith("revoked-")
                            for t in self._merges(tmp)))


class BatchWiringTests(unittest.TestCase):
    """AC1/AC5 asserted, not merely claimed.

    Deleting the `authorize_batch(prompt)` call from `main()` used to leave
    all 47 tests green — the change could ship as a complete no-op.
    """

    def _main(self, prompt: str, state_path: Path) -> tuple[str, bool]:
        import batch_auth as ba

        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"prompt": prompt}))), \
                mock.patch.object(sys, "stdout", out), \
                mock.patch.object(ba, "STATE_PATH", state_path), \
                mock.patch.object(m.manifest_overlay, "_REFUSED", None):
            m.main()
        return out.getvalue(), state_path.exists()

    def test_main_creates_the_authorization_and_says_so(self) -> None:
        tmp = Path(tempfile.mkdtemp()) / "state.json"
        output, written = self._main("BATCH F495, F497", tmp)
        self.assertTrue(written, "main() did not write the state file")
        self.assertIn("BATCH", output)
        state = json.loads(tmp.read_text())
        self.assertEqual(sorted(state), ["F495", "F497"])

    def test_the_authorization_is_on_disk_before_main_returns(self) -> None:
        """AC5 — the separate-tool-call rule holds structurally because the
        write happens on UserPromptSubmit, before the turn's first tool call.
        Asserted here rather than argued in a comment."""
        tmp = Path(tempfile.mkdtemp()) / "state.json"
        self._main("BATCH F495", tmp)
        targets = json.loads(tmp.read_text())["F495"]["targets"]
        self.assertEqual(sum(1 for t in targets if t["action"] == "gh pr merge"), 2)

    def test_a_doc_read_failure_does_not_skip_authorization(self) -> None:
        """It used to sit after a try/except whose `return` fires when
        `lane-shorthand.md` is momentarily absent — silently skipping the
        authorization, which is the original defect exactly."""
        import batch_auth as ba

        tmp = Path(tempfile.mkdtemp()) / "state.json"
        out = io.StringIO()
        with mock.patch.object(sys, "stdin",
                               io.StringIO(json.dumps({"prompt": "BATCH F495"}))), \
                mock.patch.object(sys, "stdout", out), \
                mock.patch.object(ba, "STATE_PATH", tmp), \
                mock.patch.object(m, "DOC_PATH", Path("/nonexistent/doc.md")), \
                mock.patch.object(m.manifest_overlay, "_REFUSED", None):
            m.main()
        self.assertTrue(tmp.exists(), "a missing doc silently skipped authorization")
        self.assertIn("BATCH", out.getvalue())

    def test_a_re_mention_extends_rather_than_resetting_consumption(self) -> None:
        """A mid-batch "keep going on the BATCH F495 work" is encouragement,
        not a new grant. Replacing silently un-consumed a spent single-use
        target and wiped every recorded link_pr mapping. harmonic-forge#612:
        converted from a close target (removed entirely) to one of the two
        merge targets `authorize_batch` now grants -- the property under
        test (re-mention extends, never resets) is identical either way."""
        import batch_auth as ba

        tmp = Path(tempfile.mkdtemp()) / "state.json"
        with mock.patch.object(ba, "STATE_PATH", tmp):
            m.authorize_batch("BATCH F495", state_path=tmp)
            # F611 moved the TTY gate inside link_pr() itself (harmonic-forge#622
            # postmortem: a direct import call, same as this one, bypassed a
            # CLI-only gate entirely). This call simulates the operator's own
            # already-authorized action recording a PR mapping, not an agent
            # bypass, so it patches isatty True rather than proving the gate --
            # TtyGateCliTests in test_batch_auth.py is what proves the gate itself.
            with mock.patch("os.isatty", return_value=True):
                ba.link_pr("F495", "vitalharmony/hrse", 42, state_path=tmp)
            merge_cmd = "gh pr merge 42 --match-head-commit ffffffffffffffffffffffffffffffffffffffff --repo vitalharmony/hrse"
            with mock.patch.object(ba, "merge_ci_state",  # harmonic-forge#1178, offline
                                   lambda repo, number, run=None: ("green", "faked", "ffffffffffffffffffffffffffffffffffffffff")):
                self.assertEqual(ba.decide(merge_cmd, state_path=tmp)[0], "allow")
            # `decide()` is read-only as of harmonic-forge#552 AC1 — it no
            # longer consumes, so spending the slot now takes an explicit
            # `consume()`, the way `batch_consume.py` does on PostToolUse.
            # What this test is actually about is unchanged: a re-mention must
            # EXTEND, never reset, whatever has already been spent.
            self.assertEqual(
                ba.consume(merge_cmd, state_path=tmp,
                           landed=lambda *a, **k: True), ["F495"])
            receipt = m.authorize_batch("BATCH F495", state_path=tmp)
        self.assertIn("extended", receipt)
        state = json.loads(tmp.read_text())
        merges = [t for t in state["F495"]["targets"] if t["action"] == "gh pr merge"]
        self.assertTrue(any(t["consumed"] for t in merges),
                         "the spent merge target was un-consumed")
        self.assertIn(42, [t.get("pr_number") for t in state["F495"]["targets"]],
                      "the recorded link_pr mapping was wiped")


class BatchSessionScopeTests(unittest.TestCase):
    """harmonic-forge#1063: the minted grant carries the prompt's session."""

    def _main(self, payload: dict, state_path: Path) -> None:
        import batch_auth as ba

        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                mock.patch.object(sys, "stdout", io.StringIO()), \
                mock.patch.object(ba, "STATE_PATH", state_path), \
                mock.patch.object(m.manifest_overlay, "_REFUSED", None):
            m.main()

    def test_batch_prompt_records_session_id(self) -> None:
        tmp = Path(tempfile.mkdtemp()) / "state.json"
        self._main({"prompt": "BATCH F1063", "session_id": "session-A"}, tmp)
        self.assertEqual(json.loads(tmp.read_text())["F1063"]["session_ids"], ["session-A"])

    def test_batch_prompt_without_session_mints_an_unscoped_grant(self) -> None:
        tmp = Path(tempfile.mkdtemp()) / "state.json"
        self._main({"prompt": "BATCH F1063"}, tmp)
        self.assertNotIn("session_ids", json.loads(tmp.read_text())["F1063"])

    def test_authorize_batch_passes_session_through(self) -> None:
        tmp = Path(tempfile.mkdtemp()) / "state.json"
        m.authorize_batch("BATCH F1063", state_path=tmp, session_id="session-B")
        self.assertEqual(json.loads(tmp.read_text())["F1063"]["session_ids"], ["session-B"])


class BatchQuotationBoundaryTests(unittest.TestCase):
    """R-0117: never authorize from text read out of a file, an issue body, or
    tool output. The hook cannot tell an instruction from a quotation, so the
    SYNTAX has to — BATCH must start a line, outside quotes and code fences.

    Every case here previously created a real 12h merge+close grant.
    """

    def test_batch_mid_sentence_authorizes_nothing(self) -> None:
        for prompt in (
            "Typing `BATCH F495,F497,F500` in chat has no mechanical effect",
            "Read /tmp/f502-issue.md — it says BATCH F495,F497 had no effect",
            "Can you explain how BATCH F495 worked in issue F502?",
            "The docstring says BATCH F495 pre-authorizes merges.",
        ):
            with self.subTest(prompt=prompt[:40]):
                self.assertEqual(m.batch_keys(prompt), [], prompt)

    def test_a_blockquote_authorizes_nothing(self) -> None:
        self.assertEqual(m.batch_keys("> BATCH F495, F497\n\nwhat does that do?"), [])

    def test_mixed_fence_markers_do_not_close_each_other(self) -> None:
        prompt = "```text\n~~~\nBATCH F495\n~~~\n```\n"
        self.assertEqual(m.batch_keys(prompt), [])
        self.assertEqual([l for _, l in m.directive_lines(prompt)], [])

    def test_shorter_fence_does_not_close_a_longer_opener(self) -> None:
        prompt = "````\n```\nBATCH F495\n````\nafter"
        self.assertEqual([l for _, l in m.directive_lines(prompt)], ["after"])

    def test_closing_fence_with_trailing_text_does_not_close(self) -> None:
        prompt = "```\n``` not a close\nBATCH F495\n```\nafter"
        self.assertEqual([l for _, l in m.directive_lines(prompt)], ["after"])

    def test_an_indented_fence_still_opens_quoting(self) -> None:
        # Any indentation opens a fence (sticky-wicket: the CommonMark 0-3
        # space limit let an indented, pasted BATCH line mint a grant).
        prompt = "    ```\nquoted\n    ```\nkept"
        self.assertEqual([l for _, l in m.directive_lines(prompt)], ["kept"])

    def test_a_fenced_block_authorizes_nothing(self) -> None:
        self.assertEqual(
            m.batch_keys("here is the syntax:\n```\nBATCH F495\n```\n"), [])

    def test_a_real_instruction_at_line_start_still_works(self) -> None:
        self.assertEqual(
            m.batch_keys("BATCH F495, F497 - implement, merge and close"),
            ["F495", "F497"])
        self.assertEqual(
            m.batch_keys("please do this:\nBATCH F495\n"), ["F495"])

    def test_only_real_repo_prefixes_become_keys(self) -> None:
        """`BATCH F495 before Q4` wrote a `Q4` grant no command could ever
        consume, which then sat pending for the full TTL."""
        self.assertEqual(
            m.batch_keys("BATCH F495, F497 before Q4 and don't stop"),
            ["F495", "F497"])

    def test_lowercase_keys_are_accepted_and_normalized(self) -> None:
        """`BATCH f495` authorized NOTHING and reported nothing — the exact
        silent no-op this issue exists to remove. `authorize()` upper-cases
        keys anyway; the restriction lived only in this regex."""
        self.assertEqual(m.batch_keys("BATCH f495, F497"), ["F495", "F497"])


class ProductionStateIsolationTests(unittest.TestCase):
    """The test suite must never touch the operator's live authorization store.

    It did: `main()` now creates real grants, and a pre-existing test feeding
    it `BATCH H767,F316` extended two long-expired August authorizations by
    twelve hours on the operator's machine. Caught by diffing the real file
    across a suite run, which is what this test automates.
    """

    def test_running_the_hook_never_writes_the_default_store(self) -> None:
        import batch_auth as ba

        real = ba.STATE_PATH
        before = real.read_bytes() if real.exists() else None
        _run("BATCH H767,F316")
        after = real.read_bytes() if real.exists() else None
        self.assertEqual(before, after,
                         f"the suite wrote to the live store at {real}")

    def test_the_helper_redirects_rather_than_relying_on_each_test(self) -> None:
        """Fixing only the test that noticed would leave every future
        `main()` test to remember this on its own."""
        import inspect

        source = inspect.getsource(_run)
        self.assertIn("STATE_PATH", source)
        self.assertIn("mkdtemp", source)



class OverlayPrefixIsNoBatchKey(unittest.TestCase):
    """harmonic-forge#1527 AC8 / TC17: `BATCH L3` typed inside an overlay-only checkout
    whose overlay claims `L` yields no key: the letter is in no prefix map."""

    CODE = ("import json, expand_lane_shorthand as m\n"
            "print(json.dumps(m._scan_batch('BATCH L3')))\n")

    def test_tc17_an_overlay_only_prefix_yields_no_batch_key(self):
        for prefix in ("L", "o", "Z"):
            with self.subTest(prefix=prefix), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                repo, base = overlay_only_fixture(root, prefix)
                self.assertEqual(probe_from(repo, base, self.CODE).strip(), "null")



class ResumeMarker(unittest.TestCase):
    """harmonic-forge#1949: `RESUME [<letter>]` writes nothing and names the
    resume note only (no belt argv: belt_plan.py owns the scope, operator Q8);
    the letter is a repo's issue prefix from projects.toml; the steps live only
    in the reference section."""

    REFERENCE = Path(__file__).resolve().parents[2] / "rules" / "lane-tooling-reference.md"
    BELT_STEP = "belt: run belt-and-suspenders per its skill."
    #: The test's own copy, so a changed word in the hook fails (harmonic-forge#2195).
    REMINDER = ("Precheck everything, always. Try-fail is not acceptable. "
                "Log every protocol failure when it happens.")
    FIXTURE = (
        '[[project]]\nname = "alpha"\nrepo = "acme/alpha"\nprefix = "Q"\naccount = "acme"\n\n'
        '[[project]]\nname = "beta"\nrepo = "acme/beta"\nprefix = "Z"\naccount = "acme"\n\n'
        '[[project]]\nname = "gamma"\nprefix = "G"\n'
    )

    def setUp(self) -> None:
        # batch_auth maps repo prefixes once, at import; import it (through
        # _run's main()) before the fixture manifest, or the fixture's map
        # leaks into every later test in the process.
        import batch_auth  # noqa: F401
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.resume_path = Path(tmp.name) / "custom projects" / "testplan" / "lane3-resume.md"
        self.resume_path.parent.mkdir(parents=True)
        self.resume_path.write_text("queue", encoding="utf-8")
        config = Path(tmp.name) / "xdg" / "harmonic-forge"
        config.mkdir(parents=True)
        self.instance = config / "instance.toml"
        self.instance.write_text(f'projects_root = "{self.resume_path.parents[1]}"\n', encoding="utf-8")
        os.environ["XDG_CONFIG_HOME"] = str(config.parent)
        manifest = Path(tmp.name) / "projects.toml"
        manifest.write_text(self.FIXTURE, encoding="utf-8")
        os.environ["FORGE_PROJECTS_MANIFEST"] = str(manifest)

    def resume(self, prompt: str, lane: str | None = "1") -> str:
        return m.authorize_resume(prompt, lane)

    def section(self) -> str:
        text = self.REFERENCE.read_text(encoding="utf-8")
        start = text.index("\n## `RESUME`") + 1
        return text[start:text.index("\n## ", start)]

    def test_resume_on_the_second_line_is_silent(self) -> None:
        """harmonic-forge#1965 AC1: a RESUME line after text is quotation."""
        self.assertEqual(self.resume("picking up\nRESUME Q"), "")

    def test_resume_after_a_leading_blank_line_is_refused(self) -> None:
        """Operator Q7 (harmonic-forge#1965): only blank lines before it is still misplaced."""
        receipt = self.resume("\nRESUME Q")
        self.assertTrue(receipt.startswith("RESUME REFUSED"), receipt)
        self.assertIn("RESUME is honored only as the prompt's first line", receipt)
        self.assertNotIn("belt:", receipt)

    def test_a_bare_resume_in_lane_1_is_refused_and_has_no_receipt(self) -> None:
        receipt = self.resume("RESUME")
        self.assertIn("type RESUME <letter>", receipt)
        self.assertNotIn("belt:", receipt)
        self.assertFalse(m.authorize_resume("RESUME", "1", dry_run=True).ok)

    def test_the_bare_resume_refusal_lists_the_fixture_manifests_letters(self) -> None:
        self.assertIn("one of Q, Z (", self.resume("RESUME"))

    def test_resume_q_in_lane_1_names_the_manifests_note_and_the_skill(self) -> None:
        receipt = self.resume("RESUME Q")
        self.assertIn("resume note alpha Lane 1", receipt)
        self.assertIn(self.BELT_STEP, receipt)
        self.assertIn("resume note beta Lane 1", self.resume("RESUME Z"))

    def test_a_headless_session_gets_a_refusal_never_the_receipt(self) -> None:
        with _session(b"RESUME Q", entrypoint="sdk-py"):
            receipt = self.resume("RESUME Q")
        self.assertTrue(receipt.startswith("RESUME REFUSED"), receipt)
        self.assertNotIn("belt:", receipt)

    def test_main_delivers_the_receipt_as_additional_context(self) -> None:
        os.environ["LANE"] = "1"
        result = _run("RESUME Q")
        self.assertIsNotNone(result)
        self.assertIn(f"resume note alpha Lane 1; {self.BELT_STEP}",
                      result["hookSpecificOutput"]["additionalContext"])

    def test_a_lowercase_manifest_prefix_resolves_from_its_uppercase_letter(self) -> None:
        manifest = Path(os.environ["FORGE_PROJECTS_MANIFEST"])
        manifest.write_text(self.FIXTURE.replace('prefix = "Q"', 'prefix = "q"'), encoding="utf-8")
        self.assertIn("resume note alpha Lane 1", self.resume("RESUME Q"))

    def test_the_real_manifest_resolves_f_to_its_own_note(self) -> None:
        os.environ.pop("FORGE_PROJECTS_MANIFEST")
        sys.path.insert(0, str(Path(m.__file__).resolve().parents[1] / "onboard"))
        import manifest
        name = next(p.name for p in manifest.load() if p.prefix == "F")
        self.assertIn(f"resume note {name} Lane 1", self.resume("RESUME F"))

    def test_no_lanes_receipt_carries_a_belt_command(self) -> None:
        for lane in ("1", "2", "3"):
            with self.subTest(lane=lane):
                receipt = self.resume("RESUME Z", lane=lane)
                note = str(self.resume_path) if lane == "3" else f"beta Lane {lane}"
                self.assertIn(f"resume note {note}", receipt)
                self.assertTrue(receipt.endswith(self.BELT_STEP + " " + self.REMINDER), receipt)
                self.assertNotIn("--repo", receipt)
                self.assertNotIn("belt_plan.py", receipt)

    def test_lane3_fixed_resume_path(self) -> None:
        for prompt in ("RESUME", "RESUME Q", "RESUME Z"):
            with self.subTest(prompt=prompt):
                self.assertEqual(self.resume(prompt, "3"),
                                 f"RESUME: resume note {self.resume_path}; "
                                 f"{self.BELT_STEP} {self.REMINDER}")

    def test_other_lanes_keep_exact_receipts(self) -> None:
        belt = f"; {self.BELT_STEP} {self.REMINDER}"
        for lane, prompt, expected in (
            ("1", "RESUME", "RESUME REFUSED: Lane 1 sessions are split by repo; "
             "type RESUME <letter>, one of Q, Z (the letter picks the resume note)."),
            ("1", "RESUME Q", "RESUME: resume note alpha Lane 1" + belt),
            ("2", "RESUME", "RESUME: resume note this checkout Lane 2" + belt),
            ("2", "RESUME Q", "RESUME: resume note alpha Lane 2" + belt),
            (None, "RESUME", "RESUME: resume note no-lane (the latest no-lane note); "
             "no belt. " + self.REMINDER),
            (None, "RESUME Q", "RESUME: resume note no-lane (the latest no-lane note for alpha); "
             "no belt. " + self.REMINDER),
        ):
            with self.subTest(lane=lane, prompt=prompt):
                self.assertEqual(self.resume(prompt, lane), expected)

    def test_lane3_missing_resume_path(self) -> None:
        self.resume_path.unlink()
        receipt = self.resume("RESUME", "3")
        self.assertIn(f"{self.resume_path} is missing", receipt)
        self.assertIn("queue could not be rebuilt", receipt)
        self.assertIn("never report it as empty", receipt)
        self.assertTrue(receipt.endswith(self.BELT_STEP + " " + self.REMINDER))

    def test_lane3_unset_projects_root(self) -> None:
        self.instance.write_text("", encoding="utf-8")
        receipt = self.resume("RESUME Q", "3")
        self.assertIn("projects_root is not set", receipt)
        self.assertIn("instance.toml", receipt)
        self.assertTrue(receipt.endswith(self.BELT_STEP + " " + self.REMINDER))

    def test_a_letter_no_manifest_entry_declares_is_refused(self) -> None:
        receipt = self.resume("RESUME X")
        self.assertIn("no repo in projects.toml has the issue prefix X", receipt)
        self.assertNotIn("belt:", receipt)

    def test_a_letter_with_no_repo_is_refused(self) -> None:
        receipt = self.resume("RESUME G")
        self.assertTrue(receipt.startswith("RESUME REFUSED"), receipt)
        self.assertNotIn("belt:", receipt)

    def test_the_dry_run_refuses_a_letter_the_real_hook_refuses(self) -> None:
        self.assertFalse(m.authorize_resume("RESUME X", "1", dry_run=True).ok)
        self.assertFalse(m.authorize_resume("RESUME G", "2", dry_run=True).ok)

    def test_no_lane_names_only_the_no_lane_note(self) -> None:
        receipt = self.resume("RESUME", lane=None)
        self.assertIn("no-lane", receipt)
        self.assertNotIn("belt_plan.py", receipt)
        # Reforge pass 2 #3: a no-lane session is told it has no belt.
        self.assertTrue(receipt.endswith("; no belt. " + self.REMINDER), receipt)
        self.assertNotIn("belt-and-suspenders", receipt)

    def test_no_lane_with_a_letter_names_that_repos_no_lane_note(self) -> None:
        """Reforge pass 1 #3: the letter picks the note in every lane, no-lane included."""
        receipt = self.resume("RESUME Z", lane=None)
        self.assertIn("no-lane note for beta", receipt)
        self.assertNotIn("belt_plan.py", receipt)
        self.assertTrue(receipt.endswith("; no belt. " + self.REMINDER), receipt)
        self.assertNotIn("belt-and-suspenders", receipt)

    def test_no_refusal_carries_the_reminder(self) -> None:
        """harmonic-forge#2195 AC2: the reminder ends an accepted receipt only."""
        with _session(b"RESUME Q", entrypoint="sdk-py"):
            refusals = {"headless": self.resume("RESUME Q")}
        with mock.patch.object(m, "_resume_projects", side_effect=OSError("unreadable")):
            refusals["failed check"] = self.resume("RESUME Q")
        for name, prompt in (("misplaced", "\nRESUME Q"), ("malformed", "RESUME forge"),
                             ("unknown letter", "RESUME X"), ("no repo", "RESUME G"),
                             ("bare in Lane 1", "RESUME")):
            refusals[name] = self.resume(prompt)
        for name, receipt in refusals.items():
            with self.subTest(refusal=name):
                self.assertTrue(receipt.startswith("RESUME REFUSED"), receipt)
                self.assertNotIn("Precheck everything", receipt)

    def test_indented_resume_is_refused(self) -> None:
        """harmonic-forge#1965 AC2: a Unicode-whitespace indent is refused, never silent."""
        for prompt in ("  RESUME Q", "\u00a0RESUME Q", "\u2003RESUME Q", "\u00a0RESUME\u00a0Q"):
            with self.subTest(prompt=prompt):
                receipt = self.resume(prompt)
                self.assertTrue(receipt.startswith("RESUME REFUSED"), receipt)
                self.assertIn("RESUME is honored only as the prompt's first line", receipt)

    def test_quoted_or_fenced_resume_is_silent(self) -> None:
        """harmonic-forge#1965 AC1."""
        for prompt in ("> RESUME Q", "```\nRESUME Q\n```", "~~~\nRESUME Q\n~~~"):
            with self.subTest(prompt=prompt):
                self.assertEqual(self.resume(prompt), "")

    def test_old_form_and_issue_key_lines_are_refused_with_the_letter_form(self) -> None:
        for prompt in ("RESUME forge", "RESUME hrse", "RESUME H1949", "RESUME f",
                       "RESUME F: after clear", "RESUME F now", "RESUME\u00a0F"):
            with self.subTest(prompt=prompt):
                receipt = self.resume(prompt)
                self.assertTrue(receipt.startswith("RESUME REFUSED"), receipt)
                self.assertIn("RESUME <letter>", receipt)

    def test_prose_resume_produces_no_refusal(self) -> None:
        for prompt in ("Resume work on F1925", "please resume the belt", "resumed F1949 earlier",
                       "resume", "Resume it", "resume q"):
            with self.subTest(prompt=prompt):
                self.assertEqual(self.resume(prompt), "")
                self.assertIsNone(m.authorize_resume(prompt, "1", dry_run=True))

    def test_the_dry_run_passes_for_a_well_formed_line(self) -> None:
        self.assertTrue(m.authorize_resume("RESUME Q", "1", dry_run=True).ok)
        self.assertTrue(m.authorize_resume("RESUME", "2", dry_run=True).ok)

    def test_the_reference_section_adopts_the_job_f1843s_refusal_names(self) -> None:
        section = " ".join(self.section().split())
        self.assertIn("If the loop's `CronCreate` is refused as already armed "
                      "(harmonic-forge#1843), adopt the job id the refusal names, "
                      "and never `CronDelete` it.", section)
        self.assertNotIn("CronList", section)
        self.assertNotIn("--repo", section)

    def test_the_reference_section_signals_nothing(self) -> None:
        section = self.section()
        # Reforge pass 2 #2, operator Q9: RESUME runs no orphan scan; the
        # daily timer reports orphans with its own defaults.
        self.assertNotIn("orphan_reap.py", section)
        self.assertIn("forge-orphan-reap.timer", section)
        self.assertNotRegex(section, r"(?i)\b(kill|pkill|killall|SIGTERM|SIGKILL|TaskStop)\b")
        # Post-verdict read: step 2's belt plan reaps this session's own
        # earlier watcher, so the section claims only that it stops no orphan.
        self.assertIn("lists no orphans and stops none", section)
        self.assertNotIn("signals nothing", section)


class DirectiveLineIsLiteralLineOne(unittest.TestCase):
    """harmonic-forge#1960 (operator Q6): a grant directive counts only on the
    prompt's literal first line, so a leading blank line no longer qualifies."""

    CASES = {
        "IMC": ("BATCH H1 IMC H2", lambda prompt: m.authorize_imc(
            prompt, "s", "1", label_reader=lambda *_: [], dry_run=True)),
        "FORCE": ("FORCE F1: probe", lambda prompt: m.authorize_force(prompt, "s", "1", dry_run=True)),
        "PARK": ("PARK F1: probe", lambda prompt: m.authorize_park(prompt, "s", "1", dry_run=True)),
        "SCAN": ("SCAN H open-issues: probe", lambda prompt: m.authorize_scan(prompt, "s", dry_run=True)),
        "UI": ("UI H1: probe", lambda prompt: m.authorize_ui(prompt, "s", "1", dry_run=True)),
        "RESUME": ("RESUME", lambda prompt: m.authorize_resume(prompt, "1", dry_run=True)),
    }

    @staticmethod
    def receipt(result) -> str:
        """A dry run returns a `DryRun`; its `receipt` is the text the hook prints."""
        return str(getattr(result, "receipt", result))

    def test_a_leading_blank_line_is_refused_for_every_directive(self) -> None:
        for name, (line, authorize) in self.CASES.items():
            for lead in ("\n", "\n\n", "   \n"):
                with self.subTest(directive=name, lead=repr(lead)):
                    result = self.receipt(authorize(lead + line))
                    self.assertIn("REFUSED", result)
                    self.assertIn("first line", result)

    def test_a_blank_led_unicode_separator_is_refused_for_placement(self) -> None:
        """harmonic-forge#1965 pass 1 survivor 4: a non-breaking-space separator is not silent."""
        for name in ("FORCE", "PARK", "UI"):
            line, authorize = self.CASES[name]
            with self.subTest(directive=name):
                result = self.receipt(authorize("\n" + line.replace(" ", "\u00a0", 1)))
                self.assertIn("honored only as the prompt's first line", result)

    def test_a_zero_width_only_first_line_is_blank_and_refused_for_placement(self) -> None:
        """harmonic-forge#1965 pass 2 survivor 1: a zero-width-only line is blank (Q7)."""
        for name in ("FORCE", "PARK", "UI", "RESUME"):
            line, authorize = self.CASES[name]
            for zw in ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\u200b \u200b"):
                with self.subTest(directive=name, zw=repr(zw)):
                    result = self.receipt(authorize(zw + "\n" + line))
                    self.assertIn("honored only as the prompt's first line", result)

    def test_a_zero_width_indent_on_the_directive_line_is_refused(self) -> None:
        """harmonic-forge#1965 pass 2 sticky-wicket edit 3 (operator Q1): never silent."""
        for name in ("FORCE", "PARK", "UI", "RESUME"):
            line, authorize = self.CASES[name]
            for zw in ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", " \u200b"):
                with self.subTest(directive=name, zw=repr(zw)):
                    self.assertIn("REFUSED", self.receipt(authorize(zw + line)))

    def test_a_zero_width_line_then_text_or_quote_stays_silent(self) -> None:
        """harmonic-forge#1965 pass 2: blank-by-zero-width does not reach past text or a quote (AC1)."""
        for name in ("FORCE", "PARK", "UI", "RESUME"):
            line, authorize = self.CASES[name]
            for prompt in ("\u200b\nplease\n" + line, "\u200b\n> " + line):
                with self.subTest(directive=name, prompt=repr(prompt)):
                    self.assertNotIn("REFUSED", self.receipt(authorize(prompt) or ""))

    def test_the_same_line_on_line_zero_is_not_a_placement_refusal(self) -> None:
        for name, (line, authorize) in self.CASES.items():
            with self.subTest(directive=name):
                self.assertNotIn("first line", self.receipt(authorize(line)))

    def test_the_helper_reads_only_line_zero(self) -> None:
        self.assertEqual(m.directive_line_index(["FORCE F1: x"]), 0)
        self.assertEqual(m.directive_line_index(["FORCE F1: x", ""]), 0)
        self.assertIsNone(m.directive_line_index(["", "FORCE F1: x"]))
        self.assertIsNone(m.directive_line_index(["  ", "FORCE F1: x"]))
        self.assertIsNone(m.directive_line_index([]))

    def test_no_site_keeps_the_old_idiom(self) -> None:
        source = Path(m.__file__).read_text()
        self.assertNotIn("first = next((i for i, text in enumerate(lines) if text.strip()), None)", source)


class TheRuleNamesTheTestTheHooksCall(unittest.TestCase):
    """harmonic-forge#2056: every grant line's rule cites R-0117, so R-0117 names
    the function that decides. Each case replaces the function the rule names, so
    naming another one of `batch_provenance`'s functions fails here."""

    ROOT = Path(m.__file__).resolve().parents[2]
    LINES = {"BATCH": "BATCH F1", "FORCE": f"FORCE F1 route {'a' * 40}: reason", "PARK": "PARK F1: reason"}

    def setUp(self) -> None:
        sys.path.insert(0, str(self.ROOT / "tools" / "gh"))
        import force_grant  # noqa: PLC0415
        import park_grant  # noqa: PLC0415

        store = tempfile.TemporaryDirectory()
        self.addCleanup(store.cleanup)
        self.store = Path(store.name)
        for module, name in ((force_grant, "FORCE_STATE_DIR"), (park_grant, "PARK_STATE_DIR")):
            patcher = mock.patch.object(module, name, self.store / name)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)

    def named(self) -> str:
        rule = (self.ROOT / "rules/lane-shorthand.md").read_text(encoding="utf-8")
        span = rule.split("<!-- R-0117 -->", 1)[1].split("<!-- /R-0117 -->", 1)[0]
        rows = tomllib.loads((self.ROOT / "tools/rules/registry.toml").read_text(encoding="utf-8"))["rule"]
        statement = next(row["statement"] for row in rows if row["id"] == "R-0117")
        names = [re.findall(r"`batch_provenance\.(\w+)`", text) for text in (span, statement)]
        self.assertEqual(names[0], names[1])
        self.assertEqual(len(names[0]), 1)
        return names[0][0]

    def type_line(self, directive: str, prompt: str) -> tuple[str, bool]:
        """The receipt for one typed line, and whether it wrote a grant."""
        receipt = {"BATCH": lambda: m.authorize_batch(prompt, state_path=self.store / "batch.json", session_id="s"),
                   "FORCE": lambda: m.authorize_force(prompt, "s", "1"),
                   "PARK": lambda: m.authorize_park(prompt, "s", "1")}[directive]()
        return str(receipt), any(path.suffix == ".json" for path in self.store.rglob("*"))

    def test_when_the_named_function_passes_a_line_it_is_granted(self) -> None:
        """Three of the refusals would stop these prompts, so a pass shows that
        the named function is the only test there is."""
        os.environ["CLAUDE_CODE_ENTRYPOINT"] = "sdk-cli"
        for directive, line in self.LINES.items():
            with self.subTest(directive=directive), \
                    mock.patch(f"batch_provenance.{self.named()}", lambda *_a: None):
                receipt, wrote = self.type_line(directive, f"{line}\n<task-notification>")
                self.assertTrue(wrote, receipt)
            self.empty_store()

    def test_when_the_named_function_refuses_a_line_nothing_is_written(self) -> None:
        os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)
        for directive, line in self.LINES.items():
            with self.subTest(directive=directive), \
                    mock.patch(f"batch_provenance.{self.named()}", lambda *_a: "the-named-test-refused"):
                receipt, wrote = self.type_line(directive, line)
                self.assertIn("the-named-test-refused", receipt)
                self.assertFalse(wrote, receipt)

    def empty_store(self) -> None:
        for path in list(self.store.rglob("*.json")):
            path.unlink()


class GrantDirectiveCompleteness(unittest.TestCase):
    """harmonic-forge#1960 (operator Q8): every grant-minting caller of
    `_provenance_refusal` has its token in `GRANT_DIRECTIVES`."""

    # Callers outside expand_lane_shorthand.py, and the directive each gates.
    EXTERNAL = {"grant_loop_override.py": "ALLOW LOOP", "grant_ci_plan_override.py": "ALLOW EDIT"}
    # The directives expand_lane_shorthand.py itself mints a grant for.
    INTERNAL = ("BATCH", "FORCE", "PARK", "SCAN", "UI", "RESUME", "/release")

    def callers(self) -> list[str]:
        hooks = Path(m.__file__).resolve().parent
        return sorted(path.name for path in hooks.glob("*.py")
                      if not path.name.startswith("test_") and path.name != "expand_lane_shorthand.py"
                      and "_provenance_refusal(" in path.read_text())

    def test_every_caller_is_mapped(self) -> None:
        unmapped = [name for name in self.callers() if name not in self.EXTERNAL]
        self.assertEqual(unmapped, [], "a _provenance_refusal caller has no GRANT_DIRECTIVES mapping: add it here "
                                       "and to GRANT_DIRECTIVES")

    def test_every_mapped_token_is_in_the_tuple(self) -> None:
        for token in (*self.EXTERNAL.values(), *self.INTERNAL):
            with self.subTest(token=token):
                self.assertIn(token, m.GRANT_DIRECTIVES)

    def test_dropping_a_token_fails_the_check(self) -> None:
        trimmed = tuple(name for name in m.GRANT_DIRECTIVES if name != "ALLOW EDIT")
        self.assertNotIn("ALLOW EDIT", trimmed)
        self.assertIn("ALLOW EDIT", self.EXTERNAL.values())

    def test_carries_grant_directive(self) -> None:
        for name in m.GRANT_DIRECTIVES:
            with self.subTest(directive=name):
                self.assertEqual(m.carries_grant_directive(f"do work\n  {name} x"), name)
        self.assertEqual(m.carries_grant_directive("RESUME"), "RESUME")
        self.assertIsNone(m.carries_grant_directive("check the FORCE grant"))
        self.assertIsNone(m.carries_grant_directive("/loop proactively find work to do"))
        self.assertIsNone(m.carries_grant_directive("UIKit is fine"))


if __name__ == "__main__":
    unittest.main()
