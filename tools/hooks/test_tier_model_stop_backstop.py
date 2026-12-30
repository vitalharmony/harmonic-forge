#!/usr/bin/env python3
"""Unit tests for tier_model_stop_backstop.py (harmonic-forge#656 AC5).
Synthetic transcripts; Tier lookups and the cwd repo are mocked.
Run: python3 tools/hooks/test_tier_model_stop_backstop.py"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import model_tier_gate
import tier_model_stop_backstop as b

HRSE = "vitalharmony/hrse"
FORGE = "vitalharmony/harmonic-forge"


def targets(command, cwd_repo=HRSE):
    return b.posted_targets(command, lambda: cwd_repo)


class PosterDetectionTests(unittest.TestCase):
    def test_l1_post_resolves_the_invoking_checkout_not_hrse(self):
        """harmonic-forge#843 AC1: was `test_l1_post_defaults_to_hrse`."""
        self.assertEqual(targets("python3 scripts/l1_post.py --issue 1830 --kind handoff "
                                 "--sha abc --branch main --file /tmp/h.md", cwd_repo=FORGE),
                         [(FORGE, 1830)])

    def test_l2_post_post_only(self):
        cmd = ("python3 ~/harmonic-forge/tools/gh/l2_post.py post --kind plan "
               "--issue 650 --repo vitalharmony/harmonic-forge --narrative-file n.md")
        self.assertEqual(targets(cmd), [(FORGE, 650)])
        self.assertEqual(targets("python3 tools/gh/l2_post.py snapshot --repo x/y --issue 1"), [])

    def test_post_comment_with_equals_flags(self):
        self.assertEqual(targets("python3 tools/gh/post_comment.py --repo=vitalharmony/hrse "
                                 "--issue=1810 --body hi"), [(HRSE, 1810)])

    def test_mise_lane_comment(self):
        self.assertEqual(targets("mise run lane-comment --issue 1999 --file /tmp/c.md"),
                         [(HRSE, 1999)])

    def test_gh_issue_comment_number_url_and_cwd_default(self):
        self.assertEqual(targets("gh issue comment 42 --body x", cwd_repo=FORGE), [(FORGE, 42)])
        self.assertEqual(targets("gh issue comment 42 -R vitalharmony/hrse --body-file f"),
                         [(HRSE, 42)])
        self.assertEqual(targets("gh issue comment https://github.com/vitalharmony/hrse/issues/7 -b x"),
                         [(HRSE, 7)])

    def test_gh_api_comments_post(self):
        self.assertEqual(targets("gh api repos/vitalharmony/hrse/issues/1830/comments -X POST "
                                 "-f body=@x"), [(HRSE, 1830)])
        self.assertEqual(targets("gh api repos/vitalharmony/hrse/issues/1830/comments "
                                 "-F body=@f.md"), [(HRSE, 1830)])
        self.assertEqual(targets("gh api repos/{owner}/{repo}/issues/5/comments --method POST "
                                 "--input f.json", cwd_repo=FORGE), [(FORGE, 5)])

    def test_gh_api_comment_reads_are_not_posts(self):
        self.assertEqual(targets("gh api repos/vitalharmony/hrse/issues/1830/comments --paginate"), [])
        self.assertEqual(targets("gh api repos/o/r/issues/1/comments -X GET -f per_page=100"), [])

    def test_heredoc_prose_is_not_a_post(self):
        cmd = "cat > /tmp/n.md <<'EOF'\nthen run gh issue comment 12 --body x\nEOF\n"
        self.assertEqual(targets(cmd), [])

    def test_chained_commands(self):
        cmd = "cd /tmp && gh issue comment 3 --body x && l1_post.py --issue 4 --kind ae --sha s --branch b"
        self.assertEqual(targets(cmd, cwd_repo=FORGE), [(FORGE, 3), (FORGE, 4)])


def tool_use(uid, command, model="claude-sonnet-5"):
    return {"type": "assistant", "message": {"role": "assistant", "model": model, "content": [
        {"type": "tool_use", "id": uid, "name": "Bash", "input": {"command": command}}]}}


def tool_result(uid, is_error=False, content="ok"):
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": uid, "content": content, "is_error": is_error}]}}


def receipt(repo, number, comment=1):
    """What `gh issue comment` prints: the created comment's URL (#843 reforge)."""
    return f"https://github.com/{repo}/issues/{number}#issuecomment-{comment}"


def prompt(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


class TurnTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def transcript(self, *entries):
        path = self.root / "t.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in entries))
        return str(path)

    def run_hook(self, path, tiers, env=None):
        calls = []

        def lookup(repo, number):
            calls.append((repo, number))
            value = tiers.get((repo, number))
            if value == "FAIL":
                return model_tier_gate.LOOKUP_FAILED, "HTTP 403"
            return value, None

        with patch.object(model_tier_gate, "resolve_repo", return_value=HRSE):
            out = b.run({"transcript_path": path, "cwd": "/cwd"},
                        env=env if env is not None else {"LANE": "2"},
                        lookup=lookup, fallback_model="claude-sonnet-5")
        return out, calls

    def test_deep_post_from_sonnet_is_reported(self):
        """TC6 offline."""
        path = self.transcript(
            prompt("Plan H1830"),
            tool_use("a", "python3 tools/gh/l2_post.py post --kind plan --issue 1830 "
                          "--repo vitalharmony/hrse --narrative-file n.md"),
            tool_result("a", content='{"url": "' + receipt("vitalharmony/hrse", 1830) + '"}'),
        )
        out, _ = self.run_hook(path, {(HRSE, 1830): "deep"})
        self.assertEqual(
            out["systemMessage"],
            "Posted on vitalharmony/hrse#1830 (Tier deep) from claude-sonnet-5; this needs "
            "redoing on a high-tier model. (harmonic-forge#656)")
        self.assertNotIn("decision", out, "the backstop never blocks")
        self.assertNotIn("LANE_MODEL", out["systemMessage"])

    # --- harmonic-forge#843 reforge: receipts, with the NC1 must-be-silent reads ---

    def tool(self, uid, name, inp, model="claude-sonnet-5"):
        return {"type": "assistant", "message": {"role": "assistant", "model": model, "content": [
            {"type": "tool_use", "id": uid, "name": name, "input": inp}]}}

    def test_l1_post_receipt_with_command_substitution_is_flagged(self):
        """The cross-family case that killed the text parser: `$(…)` splits the
        command, but the receipt still names the issue."""
        url = receipt("vitalharmony/hrse", 1908)
        path = self.transcript(prompt("x"),
            tool_use("a", "mise run l1-post --issue 1908 --kind ready-for-l3 "
                          "--sha $(git rev-parse HEAD) --branch b --file f.md"),
            tool_result("a", content=f"[l1-post] $ run\n[l1-post] posted and refetched {url}"))
        out, calls = self.run_hook(path, {(HRSE, 1908): "deep"})
        self.assertEqual(calls, [(HRSE, 1908)])
        self.assertIn("vitalharmony/hrse#1908 (Tier deep)", out["systemMessage"])

    def test_lane_comment_receipt_is_flagged(self):
        url = receipt("vitalharmony/harmonic-forge", 843)
        path = self.transcript(prompt("x"),
            tool_use("a", "mise run lane-comment --repo vitalharmony/harmonic-forge --issue 843 --file f"),
            tool_result("a", content=f"[post-comment] posted and refetched {url}"))
        out, calls = self.run_hook(path, {(FORGE, 843): "deep"})
        self.assertEqual(calls, [(FORGE, 843)])

    def test_a_chained_read_before_a_post_is_not_a_receipt(self):
        """Preclose: `gh api …/comments` JSON (html_url) chained before a post."""
        read_url = receipt("vitalharmony/hrse", 1908)
        post_url = receipt("vitalharmony/hrse", 7)
        path = self.transcript(prompt("x"),
            tool_use("a", "gh api repos/vitalharmony/hrse/issues/1908/comments --jq '.[]' "
                          "&& mise run lane-comment --issue 7 --file f"),
            tool_result("a", content=json.dumps({"html_url": read_url, "body": "x"})
                        + f"\n[post-comment] posted and refetched {post_url}"))
        _out, calls = self.run_hook(path, {(HRSE, 1908): "deep", (HRSE, 7): "fast"})
        self.assertEqual(calls, [(HRSE, 7)])

    def test_implicit_post_gh_api_field_form_is_a_receipt(self):
        url = receipt("vitalharmony/hrse", 1908)
        path = self.transcript(prompt("x"),
            tool_use("a", "gh api repos/vitalharmony/hrse/issues/1908/comments -f body=@n.md --jq .html_url"),
            tool_result("a", content=url))
        _out, calls = self.run_hook(path, {(HRSE, 1908): "deep"})
        self.assertEqual(calls, [(HRSE, 1908)])

    def test_a_bare_gh_post_chained_with_a_read_counts_nothing_from_the_read(self):
        path = self.transcript(prompt("x"),
            tool_use("a", "gh issue comment 7 --body x && gh api repos/vitalharmony/hrse/issues/1908/comments "
                          "--jq '.[].html_url'"),
            tool_result("a", content=receipt("vitalharmony/hrse", 7) + "\n"
                        + receipt("vitalharmony/hrse", 1908)))
        _out, calls = self.run_hook(path, {(HRSE, 1908): "deep", (HRSE, 7): "fast"})
        self.assertNotIn((HRSE, 1908), calls)

    def test_chained_bare_gh_posts_still_count(self):
        """Preclose: 151 real chained posts. Bound to the posting segment's issue."""
        path = self.transcript(prompt("x"),
            tool_use("a", "cd /tmp && gh issue comment 1908 --body-file n.md && echo done"),
            tool_result("a", content=receipt("vitalharmony/hrse", 1908) + "\ndone"))
        _out, calls = self.run_hook(path, {(HRSE, 1908): "deep"})
        self.assertEqual(calls, [(HRSE, 1908)])
        path = self.transcript(prompt("x"),
            tool_use("b", "gh api repos/vitalharmony/hrse/issues/1908/comments -F body=@n.md "
                          "--jq .html_url && rm n.md"),
            tool_result("b", content=receipt("vitalharmony/hrse", 1908)))
        _out, calls = self.run_hook(path, {(HRSE, 1908): "deep"})
        self.assertEqual(calls, [(HRSE, 1908)])

    def test_l2_post_json_anchor_is_l2_post_only_and_url_only(self):
        """Pass-2 #7/#8: a chained read's JSON html_url never counts; l2_post's
        own `url` does; an l2_post JSON line with only html_url does not."""
        read_url, post_url = receipt("vitalharmony/hrse", 1908), receipt("vitalharmony/hrse", 7)
        path = self.transcript(prompt("x"),
            tool_use("a", "gh api repos/vitalharmony/hrse/issues/1908/comments --jq '.[]' "
                          "&& mise run l2-post --kind plan --issue 7 --narrative-file n.md"),
            tool_result("a", content=json.dumps({"html_url": read_url}) + "\n"
                        + json.dumps({"url": post_url, "posted": True})))
        _out, calls = self.run_hook(path, {(HRSE, 1908): "deep", (HRSE, 7): "fast"})
        self.assertEqual(calls, [(HRSE, 7)])
        path = self.transcript(prompt("x"),
            tool_use("b", "python3 tools/gh/l2_post.py post --kind plan --issue 1908"),
            tool_result("b", content=json.dumps({"html_url": read_url})))
        _out, calls = self.run_hook(path, {(HRSE, 1908): "deep"})
        self.assertEqual(calls, [])

    def test_a_url_keyed_json_line_from_a_non_l2_post_command_is_not_a_receipt(self):
        """The l2_post-only gate on its own: a `url` key, not from l2_post."""
        url = receipt("vitalharmony/hrse", 1908)
        path = self.transcript(prompt("x"),
            tool_use("a", "mise run lane-comment --issue 7 --file f && cat result.json"),
            tool_result("a", content=json.dumps({"url": url})))
        _out, calls = self.run_hook(path, {(HRSE, 1908): "deep"})
        self.assertEqual(calls, [])

    def test_a_named_poster_chained_with_a_bare_gh_post_keeps_both(self):
        """Pass-2 #9: no short-circuit; the bare post's URL still counts."""
        path = self.transcript(prompt("x"),
            tool_use("a", "mise run lane-comment --issue 7 --file f && gh issue comment 1908 --body x"),
            tool_result("a", content=f"[post-comment] posted and refetched {receipt('vitalharmony/hrse', 7)}\n"
                        + receipt("vitalharmony/hrse", 1908)))
        _out, calls = self.run_hook(path, {(HRSE, 1908): "deep", (HRSE, 7): "fast"})
        self.assertEqual(sorted(calls), [(HRSE, 7), (HRSE, 1908)])

    def test_receipt_shaped_output_without_a_poster_in_the_command_is_silent(self):
        """Pass-2 #10, NC1 condition 2 on its own."""
        url = receipt("vitalharmony/hrse", 1908)
        path = self.transcript(prompt("x"), tool_use("a", "cat /tmp/session.log"),
                               tool_result("a", content=f"[l1-post] posted and refetched {url}"))
        _out, calls = self.run_hook(path, {(HRSE, 1908): "deep"})
        self.assertEqual(calls, [])

    def test_running_a_posters_tests_mints_no_receipt(self):
        """Pass-2 #3: test output carries fixture receipts."""
        url = receipt("vitalharmony/hrse", 1908)
        path = self.transcript(prompt("x"),
            tool_use("a", "python3 -m unittest tools/gh/test_l1_post.py"),
            tool_result("a", content=f"[l1-post] posted and refetched {url}\nOK"))
        _out, calls = self.run_hook(path, {(HRSE, 1908): "deep"})
        self.assertEqual(calls, [])

    def test_post_flag_before_the_path_is_a_receipt(self):
        """Pass-2 #4."""
        url = receipt("vitalharmony/hrse", 1908)
        for cmd in ("gh api -X POST repos/vitalharmony/hrse/issues/1908/comments -f body=x",
                    "gh api --method POST repos/vitalharmony/hrse/issues/1908/comments -f body=x"):
            with self.subTest(cmd=cmd):
                path = self.transcript(prompt("x"), tool_use("a", cmd), tool_result("a", content=url))
                _out, calls = self.run_hook(path, {(HRSE, 1908): "deep"})
                self.assertEqual(calls, [(HRSE, 1908)])

    def test_list_shaped_tool_result_carries_a_receipt(self):
        url = receipt("vitalharmony/hrse", 1908)
        path = self.transcript(prompt("x"),
            tool_use("a", "mise run lane-comment --issue 1908 --file f"),
            tool_result("a", content=[{"type": "text",
                                       "text": f"[post-comment] posted and refetched {url}"}]))
        _out, calls = self.run_hook(path, {(HRSE, 1908): "deep"})
        self.assertEqual(calls, [(HRSE, 1908)])

    def test_forge_receipt_from_an_hrse_session_is_forge(self):
        url = receipt("vitalharmony/harmonic-forge", 843)
        path = self.transcript(prompt("x"),
            tool_use("a", "python3 tools/gh/post_comment.py --issue 843 --body x"),
            tool_result("a", content=f"[POST-COMMENT] Posted: {url}"))
        _out, calls = self.run_hook(path, {})
        self.assertEqual(calls, [(FORGE, 843)])

    def test_command_text_without_a_receipt_is_silent(self):
        path = self.transcript(prompt("x"),
            tool_use("a", "mise run l2-post --kind plan --issue 1908 --narrative-file n.md"),
            tool_result("a", content="Error: network unreachable"))
        out, calls = self.run_hook(path, {(HRSE, 1908): "deep"})
        self.assertEqual(calls, [])
        self.assertIsNone(out)

    def test_reads_that_quote_a_comment_url_are_never_receipts(self):
        """NC5: the four routine reads, each naming a deep issue's comment URL."""
        url = receipt("vitalharmony/hrse", 1908)
        cases = [
            (self.tool("a", "Read", {"file_path": "/tmp/h.md"}), tool_result("a", content=f"see {url}")),
            (tool_use("a", "python3 ~/harmonic-forge/tools/gh/fetch_lane1_context.py --repo vitalharmony/hrse "
                           "--issue 1908"), tool_result("a", content=f"## Handoff\n{url}")),
            (tool_use("a", "gh api repos/vitalharmony/hrse/issues/1908/comments --jq '.[].html_url'"),
             tool_result("a", content=url)),
            (tool_use("a", "mise run l1-post --issue 7 --kind ae --sha s --branch b --file f"),
             tool_result("a", content=(f"[check-lane3-ready] vitalharmony/hrse#1908: AE ({url}) then sweep\n"
                                       "[l1-post] posted and refetched "
                                       + receipt("vitalharmony/hrse", 7)))),
        ]
        for use, result in cases:
            with self.subTest(tool=use["message"]["content"][0]["input"]):
                path = self.transcript(prompt("x"), use, result)
                _out, calls = self.run_hook(path, {(HRSE, 1908): "deep", (HRSE, 7): "fast"})
                self.assertNotIn((HRSE, 1908), calls)

    def test_only_the_current_turn_counts(self):
        path = self.transcript(
            prompt("Plan H1830"),
            tool_use("a", "gh issue comment 1830 --body x"), tool_result("a", content=receipt("vitalharmony/hrse", 1830)),
            prompt("thanks"),
            tool_use("b", "git status"), tool_result("b"),
        )
        out, calls = self.run_hook(path, {(HRSE, 1830): "deep"})
        self.assertIsNone(out)
        self.assertEqual(calls, [])

    def test_failed_post_is_ignored(self):
        path = self.transcript(prompt("x"), tool_use("a", "gh issue comment 1830 --body x"),
                               tool_result("a", is_error=True))
        out, _ = self.run_hook(path, {(HRSE, 1830): "deep"})
        self.assertIsNone(out)

    def test_post_from_opus_is_not_reported_and_not_read(self):
        path = self.transcript(prompt("x"),
                               tool_use("a", "gh issue comment 1830 --body x", model="claude-opus-5"),
                               tool_result("a", content=receipt("vitalharmony/hrse", 1830)))
        out, calls = self.run_hook(path, {(HRSE, 1830): "deep"})
        self.assertIsNone(out)
        self.assertEqual(calls, [])

    def test_non_deep_post_is_silent(self):
        path = self.transcript(prompt("x"), tool_use("a", "gh issue comment 1830 --body x"),
                               tool_result("a", content=receipt("vitalharmony/hrse", 1830)))
        out, _ = self.run_hook(path, {(HRSE, 1830): "standard"})
        self.assertIsNone(out)

    def test_unreadable_tier_is_reported_as_unconfirmed(self):
        path = self.transcript(prompt("x"), tool_use("a", "gh issue comment 1830 --body x"),
                               tool_result("a", content=receipt("vitalharmony/hrse", 1830)))
        out, _ = self.run_hook(path, {(HRSE, 1830): "FAIL"})
        self.assertIn("could not be read (HTTP 403)", out["systemMessage"])

    def test_lane3_is_skipped(self):
        path = self.transcript(prompt("x"), tool_use("a", "gh issue comment 1830 --body x"),
                               tool_result("a", content=receipt("vitalharmony/hrse", 1830)))
        out, calls = self.run_hook(path, {(HRSE, 1830): "deep"}, env={"LANE": "3"})
        self.assertIsNone(out)
        self.assertEqual(calls, [])

    def test_truncated_scan_is_reported(self):
        """Preclose fix 6: a post early in a long turn, then more output than
        the scan bound, used to produce no report at all."""
        filler = [tool_use(f"f{i}", "echo " + "x" * 2000) for i in range(20)]
        path = self.transcript(
            prompt("Plan H1830"),
            tool_use("a", "gh issue comment 1830 --body x"), tool_result("a", content=receipt("vitalharmony/hrse", 1830)),
            *filler,
            tool_use("z", "gh issue comment 1831 --body x"), tool_result("z", content=receipt("vitalharmony/hrse", 1831)),
        )
        with patch.object(b, "_SCAN_MAX_BYTES", 8192), patch.object(b, "_SCAN_CHUNK_BYTES", 4096):
            out, calls = self.run_hook(path, {(HRSE, 1830): "deep", (HRSE, 1831): "deep"})
        self.assertIn("backstop scan truncated; earlier posts in this turn were not checked",
                      out["systemMessage"])
        self.assertIn("vitalharmony/hrse#1831 (Tier deep)", out["systemMessage"])
        self.assertEqual(calls, [(HRSE, 1831)])

    def test_truncated_scan_with_no_posts_found_still_reports(self):
        filler = [tool_use(f"f{i}", "echo " + "x" * 2000) for i in range(20)]
        path = self.transcript(prompt("x"), *filler)
        with patch.object(b, "_SCAN_MAX_BYTES", 8192), patch.object(b, "_SCAN_CHUNK_BYTES", 4096):
            out, _ = self.run_hook(path, {})
        self.assertIn("backstop scan truncated", out["systemMessage"])

    def test_scan_that_reaches_turn_start_is_not_truncated(self):
        filler = [tool_use(f"f{i}", "echo " + "x" * 2000) for i in range(20)]
        path = self.transcript(*filler, prompt("x"), tool_use("a", "git status"))
        with patch.object(b, "_SCAN_MAX_BYTES", 8192), patch.object(b, "_SCAN_CHUNK_BYTES", 4096):
            out, _ = self.run_hook(path, {})
        self.assertIsNone(out)

    def test_whole_short_file_is_not_truncated(self):
        path = self.transcript(tool_use("a", "git status"))
        out, _ = self.run_hook(path, {})
        self.assertIsNone(out)

    def test_mixed_case_repo_flag_is_checked(self):
        path = self.transcript(prompt("x"),
                               tool_use("a", "gh issue comment 1830 -R VitalHarmony/HRSE --body x"),
                               tool_result("a", content=receipt("VitalHarmony/HRSE", 1830)))
        out, calls = self.run_hook(path, {(HRSE, 1830): "deep"})
        self.assertEqual(calls, [(HRSE, 1830)])
        self.assertIn("Tier deep", out["systemMessage"])

    def test_real_lookup_reads_fresh(self):
        """Preclose fix 7: the backstop reads with ttl=0."""
        path = self.transcript(prompt("x"), tool_use("a", "gh issue comment 1830 --body x"),
                               tool_result("a", content=receipt("vitalharmony/hrse", 1830)))
        seen = {}

        def fake_fetch(repo, issue_number, project_number, **kw):
            seen.update(kw)
            return "deep"

        import tier_model_trigger_check
        with patch.object(model_tier_gate._item_list_cache, "fetch_issue_tier", fake_fetch), \
             patch.object(tier_model_trigger_check, "_boards", return_value={HRSE: "1"}), \
             patch.object(model_tier_gate, "resolve_repo", return_value=HRSE):
            out = b.run({"transcript_path": path, "cwd": "/cwd"}, env={"LANE": "2"},
                        fallback_model="claude-sonnet-5")
        self.assertEqual(seen["ttl"], 0)
        self.assertIn("Tier deep", out["systemMessage"])

    def test_missing_transcript_is_silent(self):
        out, _ = self.run_hook(str(self.root / "missing.jsonl"), {})
        self.assertIsNone(out)


FIXTURE = Path(__file__).parent / "testdata" / "code_mode_turn.jsonl"
HAIKU = "claude-haiku-5-5"
OPUS = "claude-opus-5-5"
SONNET = "claude-sonnet-5-5"


def _post_command(issue):
    return (f"python3 tools/gh/l1_post.py --repo {FORGE} --issue {issue} "
            f"--kind discussion --body-file /tmp/x.md")


def _l1_receipt(issue):
    return f"[l1-post] posted and refetched {receipt(FORGE, issue)}"


class CodeModeTurnTests(unittest.TestCase):
    """harmonic-forge#1642: a Code Mode script call's receipt and model.

    Record numbers are 0-based line indices of the fixture, the sanitized
    #1609 capture. Variants are built here from it, so they cannot drift."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.records = [json.loads(line) for line in FIXTURE.read_text().splitlines()]

    # --- building variants ---

    def write(self, records=None):
        path = self.root / "t.jsonl"
        path.write_text("".join(json.dumps(r) + "\n"
                                for r in (self.records if records is None else records)))
        return str(path)

    def set_model(self, index, model):
        self.records[index]["message"]["model"] = model

    def script_post(self):
        """TC1's variant: record 30's `ls` becomes a post to #1609; record 31's
        receipt is only in `toolUseResult.stdout`, `content` stays empty."""
        self.records[30]["message"]["content"][0]["input"]["command"] = _post_command(1609)
        self.records[31]["toolUseResult"]["stdout"] = _l1_receipt(1609)
        self.assertEqual(self.records[31]["message"]["content"][0]["content"], "")

    def second_script_post(self):
        """TC2's variant: record 44 (an Edit) becomes a Bash post to #1642, a
        different issue, so the (repo, issue) dedup keeps both receipts."""
        block = self.records[44]["message"]["content"][0]
        block["name"] = "Bash"
        block["input"] = {"command": _post_command(1642)}
        self.records[45]["toolUseResult"] = {"stdout": _l1_receipt(1642), "stderr": ""}

    def receipts(self, path):
        return b.scan_turn(path, with_receipts=True)[2]

    def run_backstop(self, path):
        def deep(repo, number):
            return "deep", None

        return b.run({"transcript_path": path, "cwd": str(self.root)}, env={}, lookup=deep)

    # --- the fixture's own shape (guards the variants' premises) ---

    def test_fixture_shape(self):
        self.assertEqual(len(self.records), 52)
        for index in (26, 28, 30, 32, 44, 46):
            self.assertIs(self.records[index].get("isVirtual"), True)
            self.assertEqual(self.records[index]["message"]["model"], "<synthetic>")
        self.assertEqual(self.records[24]["message"]["content"][0]["name"], "REPL")
        self.assertEqual(self.records[42]["message"]["content"][0]["name"], "REPL")
        self.assertEqual(self.records[25]["sourceToolAssistantUUID"], self.records[24]["uuid"])
        self.assertEqual(self.records[43]["sourceToolAssistantUUID"], self.records[42]["uuid"])

    # --- TC1 (AC1) ---

    def test_tc1_script_post_receipt_is_read_from_tool_use_result(self):
        self.script_post()
        receipts = self.receipts(self.write())
        self.assertEqual([r[:2] for r in receipts], [(FORGE, 1609)])

    # --- TC2 (AC2) ---

    def test_tc2_receipt_takes_its_own_repl_model(self):
        self.script_post()
        self.second_script_post()
        self.set_model(42, SONNET)
        receipts = self.receipts(self.write())
        self.assertEqual(receipts, [(FORGE, 1609, HAIKU), (FORGE, 1642, SONNET)])

    # --- TC3 (AC3) ---

    def test_tc3_deep_post_reports_the_repl_model(self):
        self.script_post()
        out = self.run_backstop(self.write())
        self.assertIsNotNone(out)
        self.assertIn(f"Posted on {FORGE}#1609 (Tier deep) from {HAIKU};", out["systemMessage"])

    def test_tc3_opus_repl_is_not_reported(self):
        self.script_post()
        self.set_model(24, OPUS)
        self.assertIsNone(self.run_backstop(self.write()))

    def test_tc3_opus_repl_with_a_later_haiku_record_is_not_reported(self):
        self.script_post()
        self.set_model(24, OPUS)
        self.set_model(49, HAIKU)
        self.assertIsNone(self.run_backstop(self.write()))

    def test_tc3_links_take_precedence_when_they_differ_from_file_order(self):
        """An Opus REPL (records 42-43) moved between the script's records in
        file order does not take the call: the links still name record 24.
        This pins the link read only; the harness writes `parentUuid` as the
        chain leaf, so it does not close background scripts (#1644)."""
        self.script_post()
        self.set_model(42, OPUS)
        moved = self.records[42:44]
        rest = self.records[:42] + self.records[44:]
        reordered = rest[:30] + moved + rest[30:]
        self.assertEqual(reordered[32]["uuid"], self.records[30]["uuid"])
        path = self.write(reordered)
        self.assertEqual(self.receipts(path), [(FORGE, 1609, HAIKU)])
        out = self.run_backstop(path)
        self.assertIsNotNone(out)
        self.assertIn(f"from {HAIKU};", out["systemMessage"])

    # --- TC4 (AC4) ---

    def test_tc4_unmodified_fixture_calls_take_the_repl_model(self):
        calls, truncated = b.scan_turn(str(FIXTURE), drop_background=True, require_result=True)
        self.assertEqual(calls, [
            ("ls", HAIKU, self.records[30]["message"]["content"][0]["id"]),
            ("git status", HAIKU, self.records[32]["message"]["content"][0]["id"]),
        ])
        self.assertTrue(all(call[2].startswith("repl_") for call in calls))
        self.assertFalse(truncated)

    # --- TC5 (AC5): every other record is read as before ---

    def test_tc5_i_non_virtual_result_record_has_no_fallback(self):
        self.script_post()
        del self.records[31]["isVirtual"]
        self.assertEqual(self.receipts(self.write()), [])

    def test_tc5_ii_non_repl_id_has_no_fallback(self):
        self.script_post()
        self.records[30]["message"]["content"][0]["id"] = "toolu_x"
        self.records[31]["message"]["content"][0]["tool_use_id"] = "toolu_x"
        self.assertEqual(self.receipts(self.write()), [])

    def test_v207_non_repl_id_call_keeps_synthetic_and_reports(self):
        """TC5(ii) with the receipt in `content` under an Opus REPL: a
        `toolu_` id is not a script pair, so the call keeps `<synthetic>`."""
        self.script_post()
        self.set_model(24, OPUS)
        self.records[30]["message"]["content"][0]["id"] = "toolu_x"
        self.records[31]["message"]["content"][0]["tool_use_id"] = "toolu_x"
        self.records[31]["message"]["content"][0]["content"] = _l1_receipt(1609)
        self.assert_reported(self.write(), 1609, "<synthetic>")

    def test_tc5_iii_non_virtual_synthetic_call_keeps_synthetic(self):
        """Record 30 non-virtual: it is not a script pair, and it is also the
        first non-virtual parent of call 32, a failed anchor, so call 32 keeps
        `<synthetic>` too (the pass-1 PATCH: nothing walks past an anchor)."""
        del self.records[30]["isVirtual"]
        calls, _ = b.scan_turn(self.write())
        self.assertEqual(calls[0][:2], ("ls", "<synthetic>"))
        self.assertEqual(calls[1][:2], ("git status", "<synthetic>"))

    def test_tc5_iv_non_virtual_call_with_virtual_result_has_no_fallback(self):
        self.script_post()
        del self.records[30]["isVirtual"]
        self.assertIs(self.records[31]["isVirtual"], True)
        self.assertEqual(self.receipts(self.write()), [])

    # --- TC7 (AC2/AC3): an unresolved call stays in the reporting direction ---

    def assert_unresolved_is_reported(self, records):
        path = self.write(records)
        self.assertEqual(self.receipts(path), [(FORGE, 1609, "<synthetic>")])
        out = self.run_backstop(path)
        self.assertIsNotNone(out)
        self.assertIn("from <synthetic>;", out["systemMessage"])

    def test_tc7_i_missing_source_link_keeps_synthetic_and_reports(self):
        self.script_post()
        self.set_model(49, OPUS)
        del self.records[25]["sourceToolAssistantUUID"]
        self.assert_unresolved_is_reported(self.records)

    def test_tc7_ii_repl_record_outside_the_file_keeps_synthetic_and_reports(self):
        self.script_post()
        self.set_model(49, OPUS)
        self.assert_unresolved_is_reported(self.records[:24] + self.records[26:])


    # --- pass-1 PATCH variants (sticky-wicket verdict, one per survivor) ---

    def assert_reported(self, path, issue, model):
        self.assertEqual(self.receipts(path), [(FORGE, issue, model)])
        out = self.run_backstop(path)
        self.assertIsNotNone(out)
        self.assertIn(f"Posted on {FORGE}#{issue} (Tier deep) from {model};",
                      out["systemMessage"])

    def test_v206_non_synthetic_call_keeps_its_own_model_and_reports(self):
        self.script_post()
        self.set_model(24, OPUS)
        self.set_model(30, HAIKU)
        self.records[31]["message"]["content"][0]["content"] = _l1_receipt(1609)
        self.assert_reported(self.write(), 1609, HAIKU)

    def test_v219_receipt_in_content_is_read_when_stdout_is_empty(self):
        self.script_post()
        self.records[31]["message"]["content"][0]["content"] = _l1_receipt(1609)
        self.records[31]["toolUseResult"]["stdout"] = ""
        self.assertEqual(self.receipts(self.write()), [(FORGE, 1609, HAIKU)])

    def test_v263_anchor_source_that_is_not_a_repl_call_keeps_synthetic(self):
        self.script_post()
        self.set_model(24, OPUS)
        self.records[24]["message"]["content"][0]["name"] = "Bash"
        self.assert_reported(self.write(), 1609, "<synthetic>")

    def test_v266_anchor_answering_another_id_keeps_synthetic(self):
        """Record 43 answers an id record 42 never made: the anchor fails and
        the walk stops there, never reaching record 24's Opus REPL."""
        self.second_script_post()
        self.set_model(24, OPUS)
        self.set_model(42, HAIKU)
        self.records[43]["message"]["content"][0]["tool_use_id"] = "toolu_other"
        self.assert_reported(self.write(), 1642, "<synthetic>")

    def test_v247a_non_virtual_record_without_source_link_is_not_walked_past(self):
        self.second_script_post()
        self.set_model(24, OPUS)
        self.set_model(42, SONNET)
        del self.records[43]["sourceToolAssistantUUID"]
        self.assert_reported(self.write(), 1642, "<synthetic>")

    def test_v247b_non_virtual_record_without_source_link_is_not_walked_past(self):
        self.second_script_post()
        self.set_model(24, SONNET)
        self.set_model(42, OPUS)
        del self.records[43]["sourceToolAssistantUUID"]
        self.assert_reported(self.write(), 1642, "<synthetic>")

    def test_v405_non_virtual_result_record_blocks_model_borrowing(self):
        self.script_post()
        self.set_model(24, OPUS)
        del self.records[31]["isVirtual"]
        path = self.write()
        self.assertEqual(self.receipts(path), [])
        calls, _ = b.scan_turn(path)
        self.assertEqual([call[1] for call in calls], ["<synthetic>", "<synthetic>"])

    def test_v405b_non_virtual_result_record_blocks_only_its_own_call(self):
        """Record 33 (call 32's result) non-virtual, record 31 virtual: call 32
        is not a script pair and keeps `<synthetic>`; call 30 still borrows."""
        self.assertEqual(self.records[33]["message"]["content"][0]["content"], "")
        del self.records[33]["isVirtual"]
        calls, _ = b.scan_turn(self.write())
        self.assertEqual([call[:2] for call in calls],
                         [("ls", HAIKU), ("git status", "<synthetic>")])

    def test_v_tur_not_a_dict_has_no_fallback(self):
        self.script_post()
        self.records[31]["toolUseResult"] = _l1_receipt(1609)
        self.assertEqual(self.receipts(self.write()), [])

    def test_script_call_without_a_result_record_keeps_synthetic(self):
        """Record 33 (call 32's result) absent: no pair, so no borrowing."""
        calls, _ = b.scan_turn(self.write(self.records[:33] + self.records[34:]))
        self.assertEqual([call[:2] for call in calls],
                         [("ls", HAIKU), ("git status", "<synthetic>")])

    def test_ordinary_duplicate_result_keeps_oldest_text(self):
        """Two-pass PATCH P1: a non-virtual Haiku post with two non-error
        results for one `toolu_` id, the receipt only in the earlier. As on
        main, the oldest result text is read, so the receipt is found."""
        path = self.write([
            tool_use("toolu_dup", _post_command(1609), model=HAIKU),
            tool_result("toolu_dup", content=_l1_receipt(1609)),
            tool_result("toolu_dup", content="ok"),
        ])
        self.assertEqual(self.receipts(path), [(FORGE, 1609, HAIKU)])
        out = self.run_backstop(path)
        self.assertIsNotNone(out)
        self.assertIn(f"Posted on {FORGE}#1609 (Tier deep) from {HAIKU};", out["systemMessage"])

    def test_kw_synthetic_source_model_is_not_borrowed(self):
        """An anchor source whose model is `<synthetic>` resolves to None. At
        scan level that is indistinguishable from borrowing `<synthetic>`; the
        unit row in AnchorModelTests is what pins the condition."""
        self.script_post()
        self.set_model(24, "<synthetic>")
        self.assert_reported(self.write(), 1609, "<synthetic>")


def _pair_records(tool_use_id="repl_1"):
    call = {"isVirtual": True, "message": {"model": "<synthetic>"}}
    result = {"isVirtual": True, "message": {"content": [
        {"type": "tool_result", "tool_use_id": tool_use_id, "content": ""}]}}
    return call, result


class ScriptPairTruthTableTests(unittest.TestCase):
    """harmonic-forge#1642 pass-1 PATCH: `_is_script_pair`, one row per
    condition, each flipping exactly one of (a)-(e). Row (e) is the only test
    that can see (e): inside `scan_turn` calls and results pair by id."""

    def test_all_conditions_hold(self):
        call, result = _pair_records()
        self.assertTrue(b._is_script_pair(call, result, "repl_1"))

    def test_a_call_not_virtual(self):
        call, result = _pair_records()
        del call["isVirtual"]
        self.assertFalse(b._is_script_pair(call, result, "repl_1"))

    def test_b_call_model_not_synthetic(self):
        call, result = _pair_records()
        call["message"]["model"] = HAIKU
        self.assertFalse(b._is_script_pair(call, result, "repl_1"))

    def test_c_id_not_repl(self):
        call, result = _pair_records("toolu_1")
        self.assertFalse(b._is_script_pair(call, result, "toolu_1"))

    def test_d_result_not_virtual(self):
        call, result = _pair_records()
        del result["isVirtual"]
        self.assertFalse(b._is_script_pair(call, result, "repl_1"))

    def test_e_result_answers_another_id(self):
        call, result = _pair_records("repl_2")
        self.assertFalse(b._is_script_pair(call, result, "repl_1"))


class AnchorModelTests(unittest.TestCase):
    """harmonic-forge#1642 pass-1 PATCH: `_anchor_model`, one row per anchor
    condition."""

    def setUp(self):
        self.anchor = {"type": "user", "sourceToolAssistantUUID": "src",
                       "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_r"}]}}
        self.source = {"type": "assistant", "uuid": "src", "message": {
            "model": OPUS, "content": [{"type": "tool_use", "name": "REPL", "id": "toolu_r"}]}}

    def model(self):
        return b._anchor_model(self.anchor, {"src": self.source})

    def test_valid_anchor_names_the_repl_model(self):
        self.assertEqual(self.model(), OPUS)

    def test_anchor_not_a_user_record(self):
        self.anchor["type"] = "assistant"
        self.assertIsNone(self.model())

    def test_anchor_on_a_sidechain(self):
        self.anchor["isSidechain"] = True
        self.assertIsNone(self.model())

    def test_anchor_without_source_link(self):
        del self.anchor["sourceToolAssistantUUID"]
        self.assertIsNone(self.model())

    def test_anchor_source_link_not_a_string(self):
        self.anchor["sourceToolAssistantUUID"] = ["src"]
        self.assertIsNone(self.model())

    def test_anchor_content_not_a_list(self):
        self.anchor["message"]["content"] = None
        self.assertIsNone(self.model())

    def test_source_content_not_a_list(self):
        self.source["message"]["content"] = None
        self.assertIsNone(self.model())

    def test_anchor_without_tool_result(self):
        self.anchor["message"]["content"] = [{"type": "text", "text": "x"}]
        self.assertIsNone(self.model())

    def test_source_missing(self):
        self.assertIsNone(b._anchor_model(self.anchor, {}))

    def test_source_not_an_assistant_record(self):
        self.source["type"] = "user"
        self.assertIsNone(self.model())

    def test_source_on_a_sidechain(self):
        self.source["isSidechain"] = True
        self.assertIsNone(self.model())

    def test_source_model_empty(self):
        self.source["message"]["model"] = ""
        self.assertIsNone(self.model())

    def test_source_model_synthetic(self):
        self.source["message"]["model"] = "<synthetic>"
        self.assertIsNone(self.model())

    def test_source_tool_use_not_repl(self):
        self.source["message"]["content"][0]["name"] = "Bash"
        self.assertIsNone(self.model())

    def test_source_tool_use_id_does_not_match(self):
        self.source["message"]["content"][0]["id"] = "toolu_other"
        self.assertIsNone(self.model())


class EveryReceiptChecked(unittest.TestCase):
    """harmonic-forge#1647: every post's model is checked, so a later lower-tier
    post to an issue is not hidden by an earlier one, and the read cap counts
    Tier reads made."""

    LOW = "claude-haiku-4-5"
    HIGH = "claude-opus-5-5"

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.uid = 0

    def post(self, issue, model):
        self.uid += 1
        uid = f"p{self.uid}"
        return [tool_use(uid, f"gh issue comment {issue} --body x", model=model),
                tool_result(uid, content=receipt(FORGE, issue, comment=self.uid))]

    def run_posts(self, *posts):
        entries = [prompt("x")]
        for issue, model in posts:
            entries += self.post(issue, model)
        path = self.root / "t.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in entries))
        calls = []

        def lookup(repo, number):
            calls.append((repo, number))
            return "deep", None

        out = b.run({"transcript_path": str(path), "cwd": str(self.root)},
                    env={"LANE": "1"}, lookup=lookup)
        return out, calls

    def assert_reported_once(self, out, issue):
        self.assertIsNotNone(out)
        message = out["systemMessage"]
        self.assertEqual(message.count(f"{FORGE}#{issue} "), 1)
        self.assertIn(f"Posted on {FORGE}#{issue} (Tier deep) from {self.LOW};", message)

    def test_tc1_high_then_low_is_reported(self):
        out, calls = self.run_posts((999, self.HIGH), (999, self.LOW))
        self.assertEqual(calls, [(FORGE, 999)])
        self.assert_reported_once(out, 999)

    def test_tc1_low_then_high_is_reported(self):
        out, calls = self.run_posts((999, self.LOW), (999, self.HIGH))
        self.assertEqual(calls, [(FORGE, 999)])
        self.assert_reported_once(out, 999)

    def test_tc2_all_high_issue_makes_no_read(self):
        out, calls = self.run_posts((999, self.HIGH), (999, self.HIGH))
        self.assertIsNone(out)
        self.assertEqual(calls, [])

    def test_tc3_cap_counts_distinct_issues_read(self):
        posts = [(101, self.LOW), (101, self.LOW)] + [(n, self.LOW) for n in range(102, 108)]
        _out, calls = self.run_posts(*posts)
        self.assertEqual(calls, [(FORGE, n) for n in range(101, 107)])

    def test_tc3b_all_high_issues_do_not_spend_the_cap(self):
        posts = [(n, self.HIGH) for n in range(201, 207)] + [(207, self.LOW)]
        out, calls = self.run_posts(*posts)
        self.assertEqual(calls, [(FORGE, 207)])
        self.assert_reported_once(out, 207)


class PassOneSurvivors(unittest.TestCase):
    """harmonic-forge#1647 pass-1 survivors (operator D20): the read cap names
    what it could not check, an errored call's receipt is still checked, and
    resolve()'s session-model and unresolved paths are pinned."""

    LOW = "claude-haiku-4-5"
    HIGH = "claude-opus-5-5"

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def run_entries(self, entries, tiers=None, session=None):
        path = self.root / "t.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in [prompt("x")] + entries))
        calls = []

        def lookup(repo, number):
            calls.append((repo, number))
            return (tiers or {}).get(number, "deep"), None

        with patch.object(b.session_model, "current_model", return_value=session):
            out = b.run({"transcript_path": str(path), "cwd": str(self.root)},
                        env={"LANE": "1"}, lookup=lookup)
        return out, calls

    @staticmethod
    def post(uid, issue, model, is_error=False, command=None):
        command = command or f"gh issue comment {issue} --body x"
        content = receipt(FORGE, issue, comment=issue)
        if is_error:  # the live errored-Bash shape: "Exit code N\n<stdout>"
            content = "Exit code 1\n" + content
        return [tool_use(uid, command, model=model),
                tool_result(uid, is_error=is_error, content=content)]

    # A1 (survivor 1): the read cap fails closed, naming every unread issue.
    def test_tc6_issues_past_the_cap_are_named(self):
        entries = []
        for n in range(101, 108):
            entries += self.post(f"p{n}", n, self.LOW)
        out, calls = self.run_entries(entries)
        self.assertEqual(calls, [(FORGE, n) for n in range(101, 107)])
        self.assertIsNotNone(out)
        self.assertIn(f"Tier not checked for posts from a model that is not high-tier "
                      f"(read cap of 6 reached): {FORGE}#107 ({self.LOW}); "
                      f"check whether any is deep.", out["systemMessage"])

    def test_tc6b_deep_issue_after_six_light_reads_is_not_silent(self):
        entries = []
        for n in range(101, 107):
            entries += self.post(f"p{n}", n, self.LOW)
        entries += self.post("p999", 999, self.LOW)
        out, calls = self.run_entries(entries, tiers={n: "light" for n in range(101, 107)})
        self.assertNotIn((FORGE, 999), calls)
        self.assertIsNotNone(out)
        self.assertIn(f"{FORGE}#999 ({self.LOW})", out["systemMessage"])

    # A2 (survivor 2): a post whose call exited non-zero is still receipted.
    def test_tc7_errored_post_with_receipt_is_checked(self):
        out, calls = self.run_entries(self.post(
            "a", 999, self.LOW, is_error=True, command="gh issue comment 999 --body x; exit 1"))
        self.assertEqual(calls, [(FORGE, 999)])
        self.assertIsNotNone(out)
        self.assertIn(f"Posted on {FORGE}#999 (Tier deep) from {self.LOW};", out["systemMessage"])

    def test_tc7_errored_non_post_printing_a_url_is_silent(self):
        out, calls = self.run_entries(self.post(
            "a", 999, self.LOW, is_error=True, command="gh issue view 999 --comments"))
        self.assertIsNone(out)
        self.assertEqual(calls, [])

    def test_tc7_errored_call_stays_out_of_turn_posts(self):
        path = self.root / "t.jsonl"
        entries = [prompt("x")] + self.post("a", 999, self.LOW, is_error=True,
                                            command="gh issue comment 999 --body x; exit 1")
        path.write_text("".join(json.dumps(e) + "\n" for e in entries))
        kept, _truncated, receipts = b.scan_turn(str(path), with_receipts=True)
        self.assertEqual(kept, [])
        self.assertEqual(receipts, [(FORGE, 999, self.LOW)])

    # A3 (survivor 3): no call model and no fallback -> the session model.
    def test_tc8a_session_model_low_is_reported(self):
        out, calls = self.run_entries(self.post("a", 999, None), session=self.LOW)
        self.assertEqual(calls, [(FORGE, 999)])
        self.assertIsNotNone(out)
        self.assertIn(f"Posted on {FORGE}#999 (Tier deep) from {self.LOW};", out["systemMessage"])

    def test_tc8b_session_model_high_is_silent(self):
        out, calls = self.run_entries(self.post("a", 999, None), session=self.HIGH)
        self.assertIsNone(out)
        self.assertEqual(calls, [])

    def test_tc8c_unresolved_model_is_reported(self):
        out, calls = self.run_entries(self.post("a", 999, None), session=None)
        self.assertEqual(calls, [(FORGE, 999)])
        self.assertIsNotNone(out)
        self.assertIn(f"Posted on {FORGE}#999 (Tier deep) from an unresolved model;",
                      out["systemMessage"])


class PassTwoSurvivors(unittest.TestCase):
    """harmonic-forge#1647 pass-2 survivors 1, 3 and 4 (sticky-wicket PATCH)."""

    LOW = PassOneSurvivors.LOW
    setUp = PassOneSurvivors.setUp
    run_entries = PassOneSurvivors.run_entries
    post = staticmethod(PassOneSurvivors.post)
    HUGE = "9" * 4301  # one digit past int()'s default str-conversion limit

    def errored(self, uid, command, content):
        return [tool_use(uid, command, model=self.LOW),
                tool_result(uid, is_error=True, content="Exit code 1\n" + content)]

    # Survivor 3: the cap message names EVERY unread issue, not just the first.
    def test_tc6c_cap_names_every_unread_issue(self):
        entries = []
        for n in range(101, 109):
            entries += self.post(f"p{n}", n, self.LOW)
        out, _calls = self.run_entries(entries)
        self.assertIsNotNone(out)
        self.assertIn(f"{FORGE}#107 ({self.LOW}), {FORGE}#108 ({self.LOW});",
                      out["systemMessage"])

    # Survivor 1: an errored call's same-issue READ URL is not a post receipt.
    def test_tc7b_errored_read_then_failed_post_is_reported_d69(self):
        command = (f"gh api repos/{FORGE}/issues/999/comments --jq '.[-1].html_url'; "
                   f"gh issue comment 999 --body-file /nonexistent")
        out, calls = self.run_entries(self.errored(
            "a", command, receipt(FORGE, 999, comment=5) + "\nopen /nonexistent: no such file"))
        # D69: an errored call's bare receipt always counts; fails toward a report.
        self.assertEqual(calls, [(FORGE, 999)])
        self.assertIsNotNone(out)

    def test_tc7b_errored_explicit_get_with_fields_is_reported_d69(self):
        # path first, so the field flag alone makes the segment read as a POST
        command = (f"gh api repos/{FORGE}/issues/999/comments -X GET -f per_page=100 "
                   f"--jq '.[].html_url'; exit 1")
        self.assertEqual(b._bare_gh_post_numbers(command), {999})
        out, calls = self.run_entries(self.errored("a", command, receipt(FORGE, 999, comment=5)))
        self.assertEqual(calls, [(FORGE, 999)])
        self.assertIsNotNone(out)

    def test_tc7b_errored_named_poster_receipt_still_counts(self):
        command = f"python3 tools/gh/post_comment.py --repo {FORGE} --issue 999 --file x; exit 1"
        out, calls = self.run_entries(self.errored(
            "a", command, f"[POST-COMMENT] Posted: {receipt(FORGE, 999, comment=5)}"))
        self.assertEqual(calls, [(FORGE, 999)])
        self.assertIsNotNone(out)

    def test_tc7b_same_read_and_post_exit_zero_still_counts(self):
        """The narrowing is errored-only: an exit-0 call keeps main's behavior."""
        command = (f"gh api repos/{FORGE}/issues/999/comments --jq '.[-1].html_url'; "
                   f"gh issue comment 999 --body x")
        out, calls = self.run_entries(self.post("a", 999, self.LOW, command=command))
        self.assertEqual(calls, [(FORGE, 999)])
        self.assertIsNotNone(out)

    # Survivor 4: a huge issue number in one call never drops the others.
    def test_tc9_huge_issue_number_in_errored_call_keeps_other_receipts(self):
        entries = self.post("a", 999, self.LOW)
        entries += self.errored("b", f"gh issue comment {self.HUGE} --body x", "no such issue")
        out, calls = self.run_entries(entries)
        self.assertEqual(calls, [(FORGE, 999)])
        self.assertIsNotNone(out)
        self.assertIn(f"Posted on {FORGE}#999 (Tier deep) from {self.LOW};", out["systemMessage"])

    def test_tc9_receipt_urls_does_not_raise_on_huge_numbers(self):
        for command in (f"gh issue comment {self.HUGE} --body x",
                        f"gh api repos/{FORGE}/issues/{self.HUGE}/comments -f body=x",
                        f"gh issue view {self.HUGE}; gh issue comment 1 --body x"):
            for errored in (False, True):
                self.assertEqual(b._receipt_urls(command, "", errored=errored), [])

    def test_tc9_posted_targets_does_not_raise_on_huge_numbers(self):
        self.assertEqual(targets(f"gh issue comment {self.HUGE} --body x"), [])
        self.assertEqual(targets(f"python3 tools/gh/l1_post.py --issue {self.HUGE} --kind x"), [])

    def test_tc9_one_raising_call_does_not_drop_the_others(self):
        real = b._receipt_urls

        def flaky(command, text, errored=False):
            if "BOOM" in command:
                raise ValueError("unparseable")
            return real(command, text, errored=errored)

        entries = self.post("a", 999, self.LOW)
        entries += self.errored("b", "gh issue comment 1 --body BOOM", "x")
        with patch.object(b, "_receipt_urls", side_effect=flaky):
            out, calls = self.run_entries(entries)
        self.assertEqual(calls, [(FORGE, 999)])
        self.assertIsNotNone(out)


class PostVerdictSurvivors(unittest.TestCase):
    """harmonic-forge#1647 post-verdict survivors 1-4 (operator D55)."""

    LOW = PassOneSurvivors.LOW
    setUp = PassOneSurvivors.setUp
    run_entries = PassOneSurvivors.run_entries
    errored = PassTwoSurvivors.errored
    HUGE = PassTwoSurvivors.HUGE

    def scan_raw(self, entries, extra_lines):
        path = self.root / "raw.jsonl"
        lines = [json.dumps(e) for e in [prompt("x")] + entries[:1]] + extra_lines \
            + [json.dumps(e) for e in entries[1:]]
        path.write_text("\n".join(lines) + "\n")
        return b.scan_turn(str(path), with_receipts=True)

    # Survivor 1: a read that never runs (after `exit`) does not explain a receipt.
    def test_pv1_read_after_exit_does_not_suppress_the_post(self):
        command = "gh issue comment 999 --body x; exit 1; gh issue view 999"
        out, calls = self.run_entries(self.errored("a", command, receipt(FORGE, 999, comment=5)))
        self.assertEqual(calls, [(FORGE, 999)])
        self.assertIsNotNone(out)

    # Survivor 1: a same-number read of ANOTHER repo does not explain a receipt.
    def test_pv1_read_of_another_repo_does_not_suppress_the_post(self):
        command = "gh issue comment 999 --body x; gh issue view 999 -R other/repo"
        out, calls = self.run_entries(self.errored("a", command, receipt(FORGE, 999, comment=5)))
        self.assertEqual(calls, [(FORGE, 999)])
        self.assertIsNotNone(out)

    def test_pv1_api_read_of_another_repo_does_not_suppress_the_post(self):
        command = ("gh issue comment 999 --body x; "
                   "gh api repos/other/repo/issues/999/comments --jq '.[].html_url'")
        out, calls = self.run_entries(self.errored("a", command, receipt(FORGE, 999, comment=5)))
        self.assertEqual(calls, [(FORGE, 999)])

    def test_pv1_same_cwd_read_no_longer_suppresses_d69(self):
        """D69: no read suppresses a bare receipt, a same-cwd one included."""
        command = "gh issue view 999 --comments; gh issue comment 999 --body-file /nope"
        out, calls = self.run_entries(self.errored("a", command, receipt(FORGE, 999, comment=5)))
        self.assertEqual(calls, [(FORGE, 999)])
        self.assertIsNotNone(out)

    # Survivor 2: a shell-quoted GET is still an explicit GET.
    def test_pv3_huge_integer_line_after_l2_post_receipt_keeps_it(self):
        command = f"python3 tools/gh/l2_post.py post --repo {FORGE} --issue 999 --kind done"
        text = json.dumps({"url": receipt(FORGE, 999, comment=5)}) + "\n" \
            + '{"n": ' + self.HUGE + "}"
        self.assertEqual(b._receipt_urls(command, text), [(FORGE, 999)])

    def test_pv3_huge_integer_record_does_not_abort_the_scan(self):
        entries = PassOneSurvivors.post("a", 999, self.LOW)
        _kept, _truncated, receipts = self.scan_raw(entries, ['{"n": ' + self.HUGE + "}"])
        self.assertEqual(receipts, [(FORGE, 999, self.LOW)])

    # Survivor 4: deep nesting is caught per line and per call, never aborts the scan.
    def test_pv4_deep_nesting_in_receipt_keeps_the_receipt(self):
        command = f"python3 tools/gh/l2_post.py post --repo {FORGE} --issue 999 --kind done"
        text = json.dumps({"url": receipt(FORGE, 999, comment=5)}) + "\n" \
            + '{"a":' * 200000 + "1" + "}" * 200000  # valid JSON, too deep to parse
        self.assertEqual(b._receipt_urls(command, text), [(FORGE, 999)])

    def test_pv4_deep_nesting_record_does_not_abort_the_scan(self):
        entries = PassOneSurvivors.post("a", 999, self.LOW)
        _kept, _truncated, receipts = self.scan_raw(entries, ["[" * 200000 + "]" * 200000])
        self.assertEqual(receipts, [(FORGE, 999, self.LOW)])

    def test_pv4_recursion_in_one_call_does_not_drop_the_others(self):
        real = b._receipt_urls

        def deep(command, text, errored=False):
            if "BOOM" in command:
                raise RecursionError("deep")
            return real(command, text, errored=errored)

        entries = PassOneSurvivors.post("a", 999, self.LOW)
        entries += self.errored("b", "gh issue comment 1 --body BOOM", "x")
        with patch.object(b, "_receipt_urls", side_effect=deep):
            out, calls = self.run_entries(entries)
        self.assertEqual(calls, [(FORGE, 999)])


    # D69 (post-verdict 2 survivors 1-4): shell control flow is never parsed;
    # the post's receipt counts whatever the read segments around it do.
    def test_d69_shell_flow_never_hides_a_post(self):
        for command in ("gh issue comment 999 --body x; builtin exit 1; gh issue view 999",
                        "gh issue comment 999 --body x; false && gh issue view 999; exit 1",
                        "gh issue comment 999 --body x; cd ../hrse; gh issue view 999; exit 1",
                        "(exit 0); gh issue view 999; gh issue comment 999 --body x; exit 1"):
            out, calls = self.run_entries(self.errored("a", command, receipt(FORGE, 999, comment=5)))
            self.assertEqual(calls, [(FORGE, 999)], command)
            self.assertIsNotNone(out, command)

    # D69 survivor 6: a non-ASCII digit token never drops the call's receipt.
    def test_d69_unicode_digit_read_keeps_the_receipt(self):
        command = "gh issue comment 999 --body x; gh issue view \u00b2; exit 1"
        self.assertEqual(b._receipt_urls(command, receipt(FORGE, 999, comment=5), errored=True),
                         [(FORGE, 999)])

    # D69 survivor 7: a parsed record of the wrong shape is skipped, never fatal.
    def test_d69_malformed_record_shapes_do_not_abort_the_scan(self):
        entries = PassOneSurvivors.post("a", 999, self.LOW)
        for bad in ('{"type":"assistant","message":["bad"]}',
                    '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Bash","input":["bad"]}]}}',
                    '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":[]}]}}'):
            _kept, _truncated, receipts = self.scan_raw(entries, [bad])
            self.assertEqual(receipts, [(FORGE, 999, self.LOW)], bad)


class D71Survivors(unittest.TestCase):
    """harmonic-forge#1647 post-verdict 3 survivors 1, 3, 4 and 6 (operator D71)."""

    LOW = PassOneSurvivors.LOW
    setUp = PassOneSurvivors.setUp
    run_entries = PassOneSurvivors.run_entries
    scan_raw = PostVerdictSurvivors.scan_raw

    # Survivor 1: leading zeros are not counted against the 10-digit cap.
    def test_d71_1_leading_zeros_keep_the_receipt(self):
        command = "gh issue comment 00000000999 --body x"
        self.assertEqual(b._receipt_urls(command, receipt(FORGE, 999, comment=5)),
                         [(FORGE, 999)])
        # the cap itself is unchanged: 11 significant digits are still out of range
        self.assertEqual(b._receipt_urls("gh issue comment 12345678901 --body x",
                                         receipt(FORGE, 12345678901, comment=5)), [])

    # Survivor 3: a user record with a list message is skipped at turn-start detection.
    def test_d71_3_list_message_user_record_does_not_abort_the_scan(self):
        entries = PassOneSurvivors.post("a", 999, self.LOW)
        _kept, _truncated, receipts = self.scan_raw(entries, ['{"type":"user","message":["bad"]}'])
        self.assertEqual(receipts, [(FORGE, 999, self.LOW)])

    # Survivor 4: a Code Mode record of a bad shape skips only its own attribution.
    def test_d71_4_bad_code_mode_record_keeps_the_other_post(self):
        def list_uuid(records):
            records[30]["uuid"] = ["bad"]

        def unhashable_repl_id(records):
            records[24]["message"]["content"][0]["id"] = ["bad"]

        def list_source_message(records):
            records[24]["message"] = ["bad"]

        for mutate in (list_uuid, unhashable_repl_id, list_source_message):
            case = CodeModeTurnTests(methodName="test_fixture_shape")
            case.setUp()
            self.addCleanup(case.doCleanups)
            case.script_post()
            case.second_script_post()
            mutate(case.records)
            receipts = case.receipts(case.write())
            self.assertIn((FORGE, 1642, HAIKU), receipts, mutate.__name__)
            self.assertEqual([r[:2] for r in receipts], [(FORGE, 1609), (FORGE, 1642)],
                             mutate.__name__)

    # Survivor 6: a list-valued model on one post never suppresses the others.
    def test_d71_6_list_model_post_keeps_the_valid_post_reported(self):
        entries = PassOneSurvivors.post("a", 999, self.LOW)
        entries += PassOneSurvivors.post("b", 1000, ["bad"])
        out, calls = self.run_entries(entries)
        self.assertIn((FORGE, 999), calls)
        self.assertIsNotNone(out)
        self.assertIn(f"Posted on {FORGE}#999 (Tier deep) from {self.LOW};", out["systemMessage"])
        # harmonic-forge#1719 survivor 8: the non-string model's post is skipped,
        # so #1000 is neither read nor named.
        self.assertNotIn((FORGE, 1000), calls)
        self.assertNotIn("#1000", out["systemMessage"])


class Issue1719Survivors(unittest.TestCase):
    """harmonic-forge#1719: #1647 survivors 2, 5 and 7 (operator D71), the
    `gh api` digit cap, and the D80 survivors 1, 2, 3(b) and 4."""

    LOW = PassOneSurvivors.LOW
    setUp = PassOneSurvivors.setUp
    run_entries = PassOneSurvivors.run_entries
    URL = receipt(FORGE, 999, comment=5)

    def scan(self, entries):
        path = self.root / "t1719.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in [prompt("x")] + entries))
        return b.scan_turn(str(path), with_receipts=True)[2]

    # AC1: a chained test run and a quoted or zero-padded number keep the receipt.
    def test_ac1_bare_post_chained_with_a_test_run_keeps_the_receipt(self):
        command = "gh issue comment 999 --body x; python3 -m unittest; exit 1"
        self.assertEqual(b._receipt_urls(command, self.URL, errored=True), [(FORGE, 999)])

    def test_ac1_quoted_numbers_keep_the_receipt(self):
        for number in ("'999'", '"999"'):
            with self.subTest(number=number):
                self.assertEqual(b._receipt_urls(f"gh issue comment {number} --body x", self.URL),
                                 [(FORGE, 999)])

    def test_ac1_quoted_zero_padded_numbers_keep_the_receipt(self):
        for number in ("'00000000999'", '"00000000999"'):
            with self.subTest(number=number):
                self.assertEqual(b._receipt_urls(f"gh issue comment {number} --body x", self.URL),
                                 [(FORGE, 999)])

    # AC2: every duplicate result's text is read.
    def test_ac2_older_malformed_duplicate_keeps_the_newer_receipt(self):
        entries = [tool_use("a", "gh issue comment 999 --body x", model=self.LOW),
                   tool_result("a", content=[{"bad": 1}]),
                   tool_result("a", content=self.URL)]
        self.assertEqual(self.scan(entries), [(FORGE, 999, self.LOW)])

    def test_ac2_two_duplicates_with_one_receipt_give_one_receipt(self):
        entries = [tool_use("a", "gh issue comment 999 --body x", model=self.LOW),
                   tool_result("a", content=self.URL),
                   tool_result("a", content=self.URL)]
        self.assertEqual(self.scan(entries), [(FORGE, 999, self.LOW)])

    # AC3: an id that is not a non-empty string pairs with nothing.
    def test_ac3_falsy_call_id_does_not_pair_with_an_empty_result_id(self):
        for call_id in (False, 0, []):
            with self.subTest(call_id=call_id):
                entries = [tool_use(call_id, "gh issue comment 999 --body x", model=self.LOW),
                           tool_result("", content=self.URL)]
                self.assertEqual(self.scan(entries), [])

    def test_ac3_missing_call_id_does_not_pair_with_an_empty_result_id(self):
        call = tool_use("x", "gh issue comment 999 --body x", model=self.LOW)
        del call["message"]["content"][0]["id"]
        self.assertEqual(self.scan([call, tool_result("", content=self.URL)]), [])

    def test_ac3_call_with_its_own_result_keeps_the_receipt(self):
        entries = [tool_use("x", "gh issue comment 999 --body x", model=self.LOW),
                   tool_result("x", content=self.URL)]
        self.assertEqual(self.scan(entries), [(FORGE, 999, self.LOW)])

    # AC4: leading zeros are outside the `gh api` 10-digit cap too.
    def test_ac4_zero_padded_api_path_field_form_keeps_the_receipt(self):
        command = f"gh api repos/{FORGE}/issues/00000000999/comments -f body=x"
        self.assertEqual(b._receipt_urls(command, self.URL), [(FORGE, 999)])

    def test_ac4_zero_padded_api_path_method_first_form_keeps_the_receipt(self):
        command = f"gh api -X POST repos/{FORGE}/issues/00000000999/comments -f body=x"
        self.assertEqual(b._receipt_urls(command, self.URL), [(FORGE, 999)])

    def test_ac4_eleven_significant_digits_stay_out_of_range(self):
        command = f"gh api repos/{FORGE}/issues/12345678901/comments -f body=x"
        self.assertEqual(b._receipt_urls(command, receipt(FORGE, 12345678901, comment=5)), [])

    # AC5: a list holding a non-dict element is not a turn start.
    def test_ac5_malformed_list_record_does_not_end_the_scan(self):
        for content in ([[]], [1], ["x"], [None]):
            with self.subTest(content=content):
                entries = PassOneSurvivors.post("a", 999, self.LOW)
                entries.append({"type": "user", "message": {"content": content}})
                self.assertEqual(self.scan(entries), [(FORGE, 999, self.LOW)])

    def test_ac5_real_prompts_still_end_the_scan(self):
        for record in (prompt("go"), {"type": "user", "message": {"content": [
                {"type": "text", "text": "go"}]}}, {"type": "user", "message": {"content": [
                    {"type": "image", "source": {"type": "base64", "data": ""}},
                    {"type": "text", "text": "see this"}]}},
                # D96: an unknown but well-formed block type is still a prompt
                {"type": "user", "message": {"content": [
                    {"type": "document", "source": {"type": "base64", "data": ""}},
                    {"type": "text", "text": "read this"}]}}):
            with self.subTest(record=record):
                entries = PassOneSurvivors.post("a", 999, self.LOW) + [record]
                self.assertEqual(self.scan(entries), [])

    # AC5 (D94, survivors 6 and 12): only a non-empty list of prompt-shaped
    # blocks is a turn start; the scan reads past anything else.
    def test_ac5_non_prompt_shaped_list_does_not_end_the_scan(self):
        for content in ([], [{}], [{"type": 1}], [{"bad": 1}],
                        [{"type": "text", "text": None}], [{"type": "image"}],
                        [{"type": "text", "text": "go"}, {"type": "tool_result"}]):
            with self.subTest(content=content):
                entries = PassOneSurvivors.post("a", 999, self.LOW)
                entries.append({"type": "user", "message": {"content": content}})
                self.assertEqual(self.scan(entries), [(FORGE, 999, self.LOW)])

    # AC2 (survivors 5 and 11): a Code Mode call reads every duplicate result.
    def test_ac2_code_mode_older_receipt_with_a_newer_empty_duplicate_keeps_it(self):
        for newer_tur in ({"stdout": "", "stderr": ""}, [1]):
            with self.subTest(newer_tur=newer_tur):
                case = CodeModeTurnTests(methodName="test_fixture_shape")
                case.setUp()
                self.addCleanup(case.doCleanups)
                case.script_post()
                duplicate = json.loads(json.dumps(case.records[31]))
                duplicate["uuid"] = "dup-" + str(duplicate.get("uuid"))
                duplicate["toolUseResult"] = newer_tur
                case.records.insert(32, duplicate)
                self.assertEqual(case.receipts(case.write()), [(FORGE, 1609, HAIKU)])

    # AC1 (survivor 7): a test run's l2_post fixture JSON is not a receipt.
    # harmonic-forge#1690 (operator Q9, comment 7720273909): beside a real
    # l2_post post in command position it is read, the accepted residual.
    def test_ac1_test_run_l2_post_json_is_not_a_receipt(self):
        command = "python3 -m pytest tools/gh/test_l2_post.py  # l2_post"
        self.assertEqual(b._receipt_urls(command, json.dumps({"url": self.URL})), [])
        beside_a_post = (f"python3 tools/gh/l2_post.py post --repo {FORGE} --issue 999 --kind done; "
                         f"python3 -m pytest tools/gh/test_l2_post.py")
        self.assertEqual(b._receipt_urls(beside_a_post, json.dumps({"url": self.URL})),
                         [(FORGE, 999)])
        out, calls = self.run_entries([tool_use("a", command, model=self.LOW),
                                       tool_result("a", content=json.dumps({"url": self.URL}))])
        self.assertEqual(calls, [])
        self.assertIsNone(out)

    # AC6 (D94): only the positive half stands. An explicit-method read is an
    # accepted false report (like D81's) and is deliberately not pinned.
    def test_ac6_repeated_method_flag_post_keeps_the_receipt(self):
        """Survivor 2: gh keeps the last -X, so this is a POST."""
        command = f"gh api repos/{FORGE}/issues/999/comments -X GET -X POST -f body=x"
        self.assertEqual(b._receipt_urls(command, self.URL), [(FORGE, 999)])

    def test_ac6_method_inside_a_command_substitution_keeps_the_receipt(self):
        """Survivor 3: the -X GET belongs to curl, not to the gh call."""
        command = (f"gh api repos/{FORGE}/issues/999/comments "
                   f"-f body=$(curl -s -X GET https://example.invalid/b) -f t=1")
        self.assertEqual(b._receipt_urls(command, self.URL), [(FORGE, 999)])

    def test_ac6_leading_equals_method_and_attached_field_keep_the_receipt(self):
        """Survivor 9: `--method=POST` before the path and an attached `-f`
        field, each chained with a test run and an exit."""
        path = f"repos/{FORGE}/issues/999/comments"
        for post in (f"gh api --method=POST {path} -f body=x",
                     f"gh api {path} -fbody=x",
                     f"gh api -fbody=x {path}",
                     f"gh api -X=post {path}",
                     f"gh api {path} -XPOST",
                     f"gh api {path} --method='Post'"):
            command = post + "; python3 -m unittest; exit 1"
            with self.subTest(command=command):
                self.assertEqual(b._receipt_urls(command, self.URL, errored=True),
                                 [(FORGE, 999)])
                out, calls = self.run_entries(
                    [tool_use("a", command, model=self.LOW),
                     tool_result("a", is_error=True, content="Exit code 1\n" + self.URL)])
                self.assertEqual(calls, [(FORGE, 999)])
                self.assertIsNotNone(out)

    def test_ac6_posts_keep_the_receipt(self):
        path = f"repos/{FORGE}/issues/999/comments"
        for flags in ("-X POST -f body=x", "-X 'POST' -f body=x", '-X "POST" -f body=x',
                      "--method post -f body=x", "-f body=x", "-X \"'POST'\" -f body=x"):
            with self.subTest(flags=flags):
                self.assertEqual(b._receipt_urls(f"gh api {path} {flags}", self.URL),
                                 [(FORGE, 999)])

    def test_ac6_method_in_a_quoted_field_value_is_not_a_method(self):
        command = f'gh api repos/{FORGE}/issues/999/comments -f body="use gh api -X GET for reads"'
        self.assertEqual(b._receipt_urls(command, self.URL), [(FORGE, 999)])

    def test_ac6_errored_bare_post_keeps_the_receipt_d69(self):
        self.assertEqual(b._receipt_urls("gh issue comment 999 --body x; exit 1", self.URL,
                                         errored=True), [(FORGE, 999)])

    # AC7: a classifier failure on a valid model reports.
    def test_ac7_classifier_failure_counts_the_post_as_not_high(self):
        entries = PassOneSurvivors.post("a", 999, "claude-haiku-4")
        with patch.object(model_tier_gate, "claude_model_is_high",
                          side_effect=RuntimeError("boom")):
            out, calls = self.run_entries(entries)
        self.assertEqual(calls, [(FORGE, 999)])
        self.assertIsNotNone(out)
        self.assertIn(f"Posted on {FORGE}#999 (Tier deep) from claude-haiku-4; this needs "
                      f"redoing on a high-tier model.", out["systemMessage"])

    # --- pass-2 sticky-wicket PATCH (operator D99) ---

    # AC2 (pass-2 survivors 1-3): a newer non-virtual duplicate never hides
    # the older virtual record's stdout.
    def test_ac2_code_mode_newer_non_virtual_duplicate_keeps_the_receipt(self):
        for is_virtual in ("missing", False):
            with self.subTest(is_virtual=is_virtual):
                case = CodeModeTurnTests(methodName="test_fixture_shape")
                case.setUp()
                self.addCleanup(case.doCleanups)
                case.script_post()
                duplicate = json.loads(json.dumps(case.records[31]))
                duplicate["uuid"] = "dup-" + str(duplicate.get("uuid"))
                duplicate["toolUseResult"] = {"stdout": "", "stderr": ""}
                if is_virtual == "missing":
                    duplicate.pop("isVirtual", None)
                else:
                    duplicate["isVirtual"] = False
                case.records.insert(32, duplicate)
                path = case.write()
                self.assertEqual([r[:2] for r in case.receipts(path)], [(FORGE, 1609)])
                out = case.run_backstop(path)
                self.assertIsNotNone(out)
                self.assertIn(f"Posted on {FORGE}#1609 (Tier deep)", out["systemMessage"])

    # AC6 (pass-2 survivors 4, 5): the path may follow other flags.
    def test_ac6_path_after_other_flags_keeps_the_receipt(self):
        path = f"repos/{FORGE}/issues/999/comments"
        for command in (f"gh api -H 'Accept: x' {path} -f body=x",
                        f"gh api --hostname github.com {path} -f body=x"):
            with self.subTest(command=command):
                self.assertEqual(b._receipt_urls(command, self.URL), [(FORGE, 999)])

    def test_ac6_path_after_other_flags_read_is_not_a_receipt(self):
        command = f"gh api -H 'Accept: x' repos/{FORGE}/issues/999/comments --jq ."
        self.assertEqual(b._receipt_urls(command, self.URL), [])

    # AC1 (pass-2 survivor 6): a bare post whose text contains `l2_post` keeps
    # the `html_url` of its JSON output.
    def test_ac1_bare_post_naming_l2_post_keeps_the_json_receipt(self):
        command = f"gh api repos/{FORGE}/issues/999/comments -f body=l2_post"
        output = json.dumps({"url": f"https://api.github.com/repos/{FORGE}/issues/comments/5",
                             "html_url": self.URL})
        self.assertEqual(b._receipt_urls(command, output), [(FORGE, 999)])

    # AC6 (pass-2 survivor 7): a quoted method with no field flag is a POST.
    def test_ac6_quoted_method_without_a_field_keeps_the_receipt(self):
        path = f"repos/{FORGE}/issues/999/comments"
        for command in (f"gh api -X 'POST' {path}", f'gh api --method "post" {path}'):
            with self.subTest(command=command):
                self.assertEqual(b._receipt_urls(command, self.URL), [(FORGE, 999)])

    # AC5 (pass-2 survivors 8, 9): an empty-string block type is not a prompt.
    def test_ac5_empty_type_block_does_not_end_the_scan(self):
        entries = PassOneSurvivors.post("a", 999, self.LOW)
        entries.append({"type": "user", "message": {"content": [{"type": ""}]}})
        self.assertEqual(self.scan(entries), [(FORGE, 999, self.LOW)])

    # AC6 (pass-2 survivor 10): `--raw-field` alone is a POST signal.
    def test_ac6_raw_field_alone_keeps_the_receipt(self):
        command = f"gh api repos/{FORGE}/issues/999/comments --raw-field body=x"
        self.assertEqual(b._receipt_urls(command, self.URL), [(FORGE, 999)])


class Issue1690NamedPoster(unittest.TestCase):
    """harmonic-forge#1690 (operator Q9, comment 7720273909): a named poster in
    command position keeps its receipt line beside a test word; main's
    whole-command test-run match still silences every other call."""

    LINE = f"[l1-post] posted and refetched {receipt(FORGE, 999, comment=5)}"
    FIXTURE = f"[l1-post] AE posted {receipt(FORGE, 999, comment=5)}"

    def test_ac3_a_test_word_in_a_poster_argument_keeps_the_receipt(self):
        for command in (
                "python3 tools/gh/l1_post.py --repo x --issue 999 --summary 'unittest notes'",
                "python3 tools/gh/l1_post.py --repo x --issue 999  # pytest",
                "pytest -q; python3 tools/gh/l1_post.py --repo x --issue 999",
                "tools/gh/post_comment.py --issue 999 --body 'pytest passed'",
                "pytest -q && mise run l1-post -- --repo x --issue 999",
                "bash -c 'python3 tools/gh/l1_post.py --issue 999 --summary pytest'",
                "python3.13 tools/gh/l2_post.py post --issue 999 --body 'see pytest'",
                # reforge pass 1 R1-1: mise and `run` options, the `r` alias, a task list
                "mise run -f post-comment -- --issue 999 --file pytest-summary.md",
                "mise -C ~/harmonic-forge run l1-post -- --issue 999 --summary 'pytest green'",
                "mise r l1-post -- --issue 999 --summary pytest",
                "mise run check ::: l1-post -- --issue 999",
                # reforge pass 1 R1-2: a backslash-newline continuation before the word
                "pytest -q && \\\npython3 tools/gh/l1_post.py --repo x --issue 999",
                "pytest -q && \\\nmise run l1-post -- --repo x --issue 999",
                # preclose pass 2 P2-4: the lane-comment script itself
                "python3 tools/gh/post_lane_discussion.py --issue 999 --file pytest-notes.md",
                # P2-6 / P2-7: a skipped segment before the poster does not end the scan
                "pytest -q; python3 tools/gh/l2_post.py snapshot --issue 999; "
                "python3 tools/gh/l1_post.py --issue 999",
                "pytest -q; env; python3 tools/gh/l1_post.py --issue 999"):
            with self.subTest(command=command):
                self.assertTrue(b._runs_named_poster(command))
                self.assertEqual(b._receipt_urls(command, self.LINE), [(FORGE, 999)])

    def test_the_json_result_line_changes_no_receipt(self):
        """harmonic-forge#2183: the posting tools print one JSON line after the sentence,
        and `l2_post.py` prints only that line."""
        def line(tool):
            return json.dumps({"result": "posted", "tool": tool, "repo": FORGE, "issue": 999,
                               "kind": "plan", "comment_id": 5, "url": receipt(FORGE, 999, comment=5),
                               "body_sha256": "0" * 64, "exit": 0, "reason": None})
        for command, sentences in (
                ("python3 tools/gh/l1_post.py --issue 999", [self.LINE]),
                ("python3 tools/gh/l1_post.py --issue 999 --kind ae-and-sweep",
                 [self.FIXTURE, self.FIXTURE.replace("AE posted", "sweep posted")]),
                ("python3 tools/gh/post_lane_discussion.py --issue 999",
                 [self.LINE.replace("[l1-post]", "[post-comment]")])):
            with self.subTest(command=command):
                before = b._receipt_urls(command, "\n".join(sentences))
                after = b._receipt_urls(command, "\n".join(f"{s}\n{line('x')}" for s in sentences))
                self.assertEqual(before, [(FORGE, 999)])
                self.assertEqual(after, before)
        self.assertEqual(b._receipt_urls("python3 tools/gh/l2_post.py post --issue 999", line("l2-post")),
                         [(FORGE, 999)])

    def test_ac2_a_test_run_with_no_poster_in_command_position_stays_silent(self):
        for command in (
                "python3 -m unittest tools.gh.test_l1_post_ae_and_sweep",
                "git diff tools/gh/l1_post.py; pytest -q tools/gh/test_l1_post.py",
                "uv run --frozen pytest tools/gh/test_l1_post.py",
                "xargs python3 -m pytest < files  # l1_post",
                "bash -ec 'pytest -q tools/gh/test_l1_post.py'",
                "mise run check  # l1_post",
                "pytest -q; python3 tools/gh/l2_post.py snapshot --issue 999",
                # preclose pass 2 P2-5: a mise subcommand that runs no task
                "mise tasks info l1-post; mise run check",
                # preclose pass 2 XF-2: help output posts nothing
                "pytest -q; python3 tools/gh/l2_post.py --help post"):
            with self.subTest(command=command):
                self.assertFalse(b._runs_named_poster(command))
                self.assertEqual(b._receipt_urls(command, self.FIXTURE), [])

    def test_ac4_an_unparseable_command_keeps_mains_behavior(self):
        command = "python3 tools/gh/l1_post.py --issue 999 --summary 'unbalanced pytest"
        self.assertFalse(b._runs_named_poster(command))
        self.assertEqual(b._receipt_urls(command, self.LINE), [])


if __name__ == "__main__":
    unittest.main()
