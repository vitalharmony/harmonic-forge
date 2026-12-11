"""harmonic-forge#1293: the provenance check. Synthetic fixtures only (AC3):
every transcript here is written by this file into a temp directory, with
made-up values; no real transcript text, sample row or failure data.

The value check (DJC 3) and the claim check (DJC 8) run in shadow (handoff
amendment items 1-5): `Case.check` runs `decide` and then the shadow step, so
its outcome is what the evidence checks reach (`would-refuse` where the
enforcing form would refuse). `Case.gate` runs the whole hook decision, where
a would-refuse writes its row and the call proceeds. `enforcing()` flips the
code constant for the tests of the enforcing form the follow-up switches on."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
FORGE = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(FORGE / "tools" / "gh"))
sys.path.insert(0, str(FORGE / "tools" / "hooks"))
import force_grant  # noqa: E402
import gate  # noqa: E402
import provenance as P  # noqa: E402

WOULD = "would-refuse"

SESSION = "sess-prov-1293"
SHA = "0123456789abcdef0123456789abcdef01234567"
SHA2 = "fedcba9876543210fedcba9876543210fedcba98"
COMMENT = "7000000001"
POST = "python3 tools/gh/post_comment.py --repo vitalharmony/harmonic-forge --issue 1293 --file body.md"
FORCE_CMD = ("python3 tools/gh/kill_check.py run --repo vitalharmony/harmonic-forge --issue 1291 "
             "--checks checks.json")


class Transcript:
    """A synthetic session transcript: assistant tool_use records, their
    results, and user records, appended as the harness would."""

    def __init__(self, root: Path, session: str = SESSION) -> None:
        self.dir = root / "projects" / "-synthetic"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / f"{session}.jsonl"
        self.path.touch()
        self.n = 0
        self.clock = 0

    def _ts(self) -> str:
        self.clock += 1
        return f"2026-01-01T00:{self.clock // 60:02d}:{self.clock % 60:02d}.000Z"

    def _append(self, record: dict, path: Path | None = None) -> None:
        with (path or self.path).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")

    def use(self, name: str, data: dict, msg: str | None = None, path: Path | None = None) -> str:
        self.n += 1
        tuid = f"toolu_synthetic_{self.n}"
        self._append({"type": "assistant", "timestamp": self._ts(),
                      "message": {"id": msg or f"msg_synthetic_{self.n}",
                                  "content": [{"type": "tool_use", "id": tuid, "name": name, "input": data}]}},
                     path)
        return tuid

    def result(self, tuid: str, text: str, error: bool = False, extra: dict | None = None,
               path: Path | None = None) -> None:
        record = {"type": "user", "timestamp": self._ts(),
                  "message": {"content": [{"type": "tool_result", "tool_use_id": tuid, "content": text,
                                           "is_error": error}]}}
        record.update(extra or {})
        self._append(record, path)

    def bash(self, command: str, output: str, error: bool = False, msg: str | None = None,
             background: bool = False, path: Path | None = None) -> str:
        data = {"command": command, "description": "synthetic"}
        if background:
            data["run_in_background"] = True
            output = "Command running in background with ID: synthetic"
        tuid = self.use("Bash", data, msg, path)
        self.result(tuid, ("Exit code 1\n" + output) if error else output, error, path=path)
        return tuid

    def read(self, file_path: str, start: int, count: int, lines: list[str] | None = None) -> None:
        tuid = self.use("Read", {"file_path": file_path})
        texts = lines if lines is not None else ["line"] * count
        body = "\n".join(f"{start + i}\t{text}" for i, text in enumerate(texts))
        self.result(tuid, body, extra={"toolUseResult": {"type": "text", "file": {
            "filePath": file_path, "content": "", "startLine": start, "numLines": len(texts),
            "totalLines": 999}}})

    def write(self, file_path: str, content: str, tool: str = "Write") -> None:
        data = {"file_path": file_path, "content": content} if tool == "Write" else \
            {"file_path": file_path, "old_string": "a", "new_string": content}
        self.result(self.use(tool, data), "written")

    def prompt(self, text: str, origin: str = "human") -> None:
        record = {"type": "user", "timestamp": self._ts(), "origin": {"kind": origin},
                  "promptSource": "typed" if origin == "human" else "system", "message": {"content": text}}
        self._append(record)

    def subagent(self, agent: str) -> Path:
        path = self.path.with_suffix("") / "subagents" / f"agent-{agent}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def pending(self, command: str, msg: str | None = None) -> str:
        """The publish call itself: its tool_use is written, its result is not."""
        return self.use("Bash", {"command": command, "description": "synthetic"}, msg)


class Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cwd = self.root / "work"
        self.cwd.mkdir()
        env = mock.patch.dict(os.environ, {"PRECHECK_GATE_DIR": str(self.root / "store"),
                                           "PROVENANCE_INDEX_DIR": str(self.root / "index"),
                                           "CLAUDE_CODE_SESSION_ID": SESSION, "HF_CALLER_CWD": ""})
        env.start()
        self.addCleanup(env.stop)
        grants = mock.patch.object(force_grant, "FORCE_STATE_DIR", self.root / "force")
        grants.start()
        self.addCleanup(grants.stop)
        self.t = Transcript(self.root)

    def body(self, text: str, name: str = "body.md") -> Path:
        path = self.cwd / name
        path.write_text(text, encoding="utf-8")
        return path

    def decide(self, command: str, msg: str | None = None, agent: str | None = None) -> tuple:
        """The enforcing decision alone: what the hook allows or denies."""
        tuid = self.t.pending(command, msg)
        return P.decide(command, SESSION, str(self.cwd), str(self.t.path), agent, tuid, time.monotonic() + 30)

    def check(self, command: str, msg: str | None = None, agent: str | None = None) -> tuple:
        """`decide`, then the shadow step when `decide` deferred to it."""
        outcome = self.decide(command, msg, agent)
        if outcome[0] == "allowed-provenance" and outcome[2].pending is not None:
            return P.shadow_check(outcome[2].pending, time.monotonic() + 30)
        return outcome

    def gate(self, command: str, msg: str | None = None) -> str | None:
        tuid = self.t.pending(command, msg)
        return gate.decide({"tool_name": "Bash", "tool_input": {"command": command}, "session_id": SESSION,
                            "cwd": str(self.cwd), "transcript_path": str(self.t.path), "tool_use_id": tuid})

    def rows(self) -> list[dict]:
        path = self.root / "store" / "decisions.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def outcomes(self) -> list[tuple]:
        return [(r["outcome"], r["reason"]) for r in self.rows()]


def enforcing():  # noqa: ANN201 - a patcher
    """The enforcing form (SHADOW off), as the follow-up will switch it on."""
    return mock.patch.object(P, "SHADOW", False)


# --------------------------------------------------------------------------
# Kill checks 1, 2, 3, 12, 18: the value check and what counts as evidence.

class ValueCheck(Case):
    def test_kc1_an_unobserved_sha_records_a_would_refuse_and_proceeds(self) -> None:
        self.body(f"Merged at {SHA}.\n")
        self.assertIsNone(self.gate(POST))
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])
        self.assertIn(f"sha {SHA}", P.read_shadow(SESSION)[-1]["values"])
        outcome, reason, refusal = self.check(POST)
        self.assertEqual((outcome, reason), (WOULD, "unmatched"))
        self.assertIn(P.Value("sha", SHA), refusal.values)

    def test_a_sha_from_git_output_is_allowed(self) -> None:
        self.t.bash("git rev-parse HEAD", SHA + "\n")
        self.body(f"Merged at {SHA}.\n")
        self.assertEqual(self.check(POST)[0], "allowed-provenance")

    def test_a_short_sha_matches_a_full_one_in_output(self) -> None:
        self.t.bash("git log -1 --format=%H", SHA + "\n")
        self.body(f"At `{SHA[:9]}`.\n")
        self.assertEqual(self.check(POST)[0], "allowed-provenance")

    def test_kc2_subagent_evidence_counts(self) -> None:
        sub = self.t.subagent("a1b2")
        self.t.bash("git rev-parse HEAD", SHA + "\n", path=sub)
        self.body(f"Merged at {SHA}.\n")
        self.assertIsNone(self.gate(POST))
        self.assertEqual(self.outcomes(), [("allowed-provenance", None)])
        self.assertEqual(P.read_shadow(SESSION), [])

    def test_kc2_a_subagents_own_call_reads_its_own_file(self) -> None:
        sub = self.t.subagent("c3d4")
        self.t.bash("git rev-parse HEAD", SHA + "\n", path=sub)
        self.body(f"Merged at {SHA}.\n")
        tuid = self.t.use("Bash", {"command": POST}, path=sub)
        outcome = P.decide(POST, SESSION, str(self.cwd), str(self.t.path), "c3d4", tuid, time.monotonic() + 30)
        self.assertEqual(P.shadow_check(outcome[2].pending, time.monotonic() + 30)[0], "allowed-provenance")

    def test_kc3_operator_text_counts(self) -> None:
        self.t.prompt(f"post it against {SHA} please")
        self.body(f"Merged at {SHA}.\n")
        self.assertEqual(self.check(POST)[0], "allowed-provenance")

    def test_kc3_a_task_notification_never_counts(self) -> None:
        self.t.prompt(f"<task-notification>the agent saw {SHA}</task-notification>", origin="task-notification")
        self.body(f"Merged at {SHA}.\n")
        self.assertIsNone(self.gate(POST))
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])

    def test_kc3_a_non_human_record_whose_line_names_human_never_counts(self) -> None:
        """The line filter admits any line naming "human"; only the origin
        filter keeps a non-human user record's string content out."""
        self.t._append({"type": "user", "timestamp": self.t._ts(), "origin": {"kind": "task-notification"},
                        "relayedFor": "human", "message": {"content": f"the agent saw {SHA}"}})
        self.assertIn('"human"', self.t.path.read_text(encoding="utf-8"))
        self.body(f"Merged at {SHA}.\n")
        self.assertIsNone(self.gate(POST))
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])

    def test_kc12_a_value_only_in_its_own_argv_never_counts(self) -> None:
        self.t.bash(f"gh api repos/o/r/commits/main --jq '\"{SHA}\"'", SHA + "\n")
        self.body(f"Merged at {SHA}.\n")
        self.assertIsNone(self.gate(POST))
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])

    def test_kc12_echo_and_cat_are_not_evidence(self) -> None:
        self.t.bash(f"echo {SHA}", SHA + "\n")
        self.t.bash("cat notes.txt", SHA + "\n")
        self.body(f"Merged at {SHA}.\n")
        self.assertIsNone(self.gate(POST))
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])

    def test_kc12_a_comment_id_in_a_get_path_is_a_resource(self) -> None:
        self.t.bash(f"gh api repos/o/r/issues/comments/{COMMENT} --jq .user.login", "someone\n")
        self.body(f"See issuecomment-{COMMENT}.\n")
        self.assertEqual(self.check(POST)[0], "allowed-provenance")

    def test_a_write_path_is_never_a_resource(self) -> None:
        self.t.bash(f"gh api -X PATCH repos/o/r/issues/comments/{COMMENT} -f body=x", "{}\n")
        self.body(f"See issuecomment-{COMMENT}.\n")
        self.assertEqual(self.check(POST)[1], "unmatched")

    def test_a_failed_or_backgrounded_call_is_not_evidence(self) -> None:
        self.t.bash("git rev-parse HEAD", SHA + "\n", error=True)
        self.t.bash("git rev-parse HEAD", SHA + "\n", background=True)
        self.body(f"Merged at {SHA}.\n")
        self.assertEqual(self.check(POST)[1], "unmatched")

    def test_p2_evidence_in_the_publishing_message_never_counts(self) -> None:
        self.t.bash("git rev-parse HEAD", SHA + "\n", msg="msg_same")
        self.body(f"Merged at {SHA}.\n")
        outcome, reason, refusal = self.check(POST, msg="msg_same")
        self.assertEqual((outcome, reason), (WOULD, "unmatched"))
        self.assertTrue(refusal.same_message)
        self.assertIn("earlier message", P.refusal_text(refusal, "abcdef012345", "F1293"))

    def test_p2_the_same_evidence_one_message_earlier_counts(self) -> None:
        self.t.bash("git rev-parse HEAD", SHA + "\n", msg="msg_before")
        self.body(f"Merged at {SHA}.\n")
        self.assertEqual(self.check(POST, msg="msg_after")[0], "allowed-provenance")

    def test_path_line_needs_a_read_covering_both_ends(self) -> None:
        self.t.read(str(self.cwd / "tools" / "x.py"), 300, 40)
        self.body("Cites tools/x.py:310-339.\n")
        self.assertEqual(self.check(POST)[0], "allowed-provenance")
        self.body("Cites tools/x.py:310-345.\n")
        self.assertEqual(self.check(POST)[:2], (WOULD, "unmatched"))

    def test_path_line_from_grep_n(self) -> None:
        self.t.bash("grep -n needle tools/y.py", "12:needle here\n")
        self.body("Cites tools/y.py:12.\n")
        self.assertEqual(self.check(POST)[0], "allowed-provenance")

    def test_urls_branches_and_labels(self) -> None:
        self.t.bash("gh pr view 5 --json url,headRefName",
                    "https://example.test/pr/5 feat/1293-synthetic-branch\n| Verdict |\n| killed |\n")
        self.body("PR https://example.test/pr/5 on origin/feat/1293-synthetic-branch.\n\n"
                  "| Case | Verdict |\n|---|---|\n| 1 | killed |\n")
        self.assertEqual(self.check(POST)[0], "allowed-provenance")
        self.body("PR https://example.test/pr/6, (mechanism Q).\n")
        refused = self.check(POST)[2]
        self.assertEqual({v.kind for v in refused.values}, {"url", "label"})

    def test_a_failed_call_is_not_evidence_and_rows_say_so(self) -> None:
        self.t.bash("git rev-parse HEAD", SHA + "\n", error=True)
        self.body(f"Merged at {SHA}.\n")
        self.assertEqual(self.check(POST)[:2], (WOULD, "unmatched"))

    def test_issue_references_and_footers_are_never_checked(self) -> None:
        self.body("Fixes #12 and https://github.com/o/r/issues/7, H123 too.\n"
                  "<!-- l1-post v1; kind=ae; body-sha256=" + "ab" * 32 + " -->\n")
        self.assertEqual(self.check(POST)[0], "allowed-provenance")


# --------------------------------------------------------------------------
# Amendment item 1: DJC 3's rules E1W (3a), E2T (3b) and E3 (3c).

class AmendedEvidence(Case):
    def test_3a_a_read_counts_for_values(self) -> None:
        self.t.read(str(self.root / "repo" / "notes.md"), 1, 0, [f"merged at {SHA}"])
        self.body(f"Merged at {SHA}.\n")
        self.assertEqual(self.check(POST)[0], "allowed-provenance")

    def test_3a_a_read_of_a_file_the_session_wrote_never_counts(self) -> None:
        for name, write in (("w.md", lambda p: self.t.write(p, f"at {SHA}")),
                            ("e.md", lambda p: self.t.write(p, f"at {SHA}", tool="Edit")),
                            ("r.md", lambda p: self.t.bash(f"echo {SHA} > {p}", "")),
                            ("a.md", lambda p: self.t.bash(f"echo {SHA} >> {p}", "")),
                            ("t.md", lambda p: self.t.bash(f"echo {SHA} | tee -a {p}", SHA + "\n"))):
            with self.subTest(write=name):
                self.setUp()
                elsewhere = str(self.root / "other" / name)
                write(elsewhere)  # by basename: another directory's file of the same name
                self.t.read(str(self.root / "repo" / name), 1, 0, [f"merged at {SHA}"])
                self.body(f"Merged at {SHA}.\n")
                self.assertEqual(self.check(POST)[:2], (WOULD, "unmatched"))

    def test_3b_git_read_output_counts_for_an_argv_sha(self) -> None:
        # Not a resource position, so the argv-literal rule alone refused it.
        self.t.bash(f"git merge-base {SHA} HEAD", SHA + "\n")
        self.body(f"Based on {SHA}.\n")
        self.assertEqual(self.check(POST)[0], "allowed-provenance")

    def test_3b_rev_parse_and_output_shaping_flags_never_count_an_argv_sha(self) -> None:
        for command in (f"git rev-parse {SHA}", f"git merge-base --format=x {SHA} HEAD",
                        f"gh pr view 5 --jq '\"{SHA}\"'"):
            with self.subTest(command=command):
                self.setUp()
                self.t.bash(command, SHA + "\n")
                self.body(f"Based on {SHA}.\n")
                self.assertEqual(self.check(POST)[:2], (WOULD, "unmatched"))

    def test_3b_a_file_in_git_output_counts_for_its_path_line(self) -> None:
        self.t.bash("git diff --stat HEAD~1", " tools/z.py | 3 +-\n 1 file changed\n")
        self.body("Cites tools/z.py:40.\n")
        self.assertEqual(self.check(POST)[0], "allowed-provenance")

    def test_3b_excluded_calls_never_count_a_file(self) -> None:
        for command in ("git log --format=tools/z.py -1", "git grep -l needle", "gh search code needle",
                        "git -c core.x=y diff --stat", "gh api search/code -f q=x"):
            with self.subTest(command=command):
                self.setUp()
                self.t.bash(command, "tools/z.py\n")
                self.body("Cites tools/z.py:40.\n")
                self.assertEqual(self.check(POST)[:2], (WOULD, "unmatched"))

    def test_3c_a_path_line_already_cited_in_evidence_counts(self) -> None:
        # `--jq` keeps the file-level rule (3b) out, so only the citation counts.
        self.t.bash("gh issue view 5 --json body --jq .body", "the bug is at tools/w.py:77 per the report\n")
        self.body("Cites tools/w.py:77.\n")
        self.assertEqual(self.check(POST)[0], "allowed-provenance")
        self.body("Cites tools/w.py:78.\n")
        self.assertEqual(self.check(POST)[:2], (WOULD, "unmatched"))


# --------------------------------------------------------------------------
# Kill check 4: one fixture per DJC 5 row with an author body.

class Coverage(Case):
    ROWS = (
        ("l1_post", ("python3 tools/gh/l1_post.py --repo vitalharmony/harmonic-forge --issue 1293 "
                     "--kind handoff --sha HEAD --file body.md")),
        ("l2_post", "mise run l2-post -- --kind completion --issue 1293 --narrative-file body.md"),
        ("post_comment file", "mise run post-comment -- --issue 1293 --file body.md"),
        ("post_comment literal", f"python3 tools/gh/post_comment.py --issue 1293 --body 'at {SHA}'"),
        ("post_lane_discussion", "mise run lane-comment -- --issue 1293 --kind discussion --file body.md"),
        ("gh_issue create", "mise run gh-new-issue -- --title T --body-file body.md"),
        ("gh_issue heredoc", f"mise run gh-new-issue -- --title T --body-file - <<'EOF'\nat {SHA}\nEOF"),
        ("post_lane1_issue", "mise run l1-issue -- --issue 1293 --body-file body.md"),
        ("gh pr create", f"gh pr create --title T --body 'at {SHA}'"),
        ("gh pr edit", "gh pr edit 5 --body-file body.md"),
        ("gh issue comment", f"gh issue comment 5 -b 'at {SHA}'"),
        ("gh api field", f"gh api repos/o/r/issues/5/comments -f body='at {SHA}'"),
        ("gh api file", "gh api repos/o/r/issues/5/comments -F body=@body.md"),
        ("gh issue close", f"gh issue close 5 --comment 'at {SHA}'"),
        ("curl", "curl -s -d @body.md https://example.test/hook"),
    )
    NEVER = ("python3 tools/gh/force_grant.py record --key F1293", "git push origin feat/x",
             "python3 tools/lane/ntfy.py push --key k --text t", "gh pr merge 5 --squash")

    def test_kc4_every_body_row_records_a_would_refuse_and_proceeds(self) -> None:
        self.body(f"at {SHA}\n")
        for name, command in self.ROWS:
            with self.subTest(row=name):
                self.assertEqual(self.decide(command)[:2], ("allowed-provenance", None))
                outcome, reason, refusal = self.check(command)
                self.assertEqual((outcome, reason), (WOULD, "unmatched"))
                self.assertIn(P.Value("sha", SHA), refusal.values)

    def test_kc4_minted_no_body_and_operator_chat_are_never_checked(self) -> None:
        for command in self.NEVER:
            with self.subTest(command=command):
                self.assertEqual(self.check(command), (None, None, None))

    def test_reads_and_precheck_forms_are_never_checked(self) -> None:
        for command in ("gh pr view 5", "gh api repos/o/r/issues/5", "git log -1",
                        "python3 tools/gh/l1_post.py --issue 1 --kind ae --sha HEAD --file body.md --dry-run",
                        "python3 tools/gh/post_comment.py --help", "cat tools/gh/post_comment.py"):
            with self.subTest(command=command):
                self.assertEqual(self.check(command), (None, None, None))


# --------------------------------------------------------------------------
# Kill check 5: claims (DJC 8), in shadow.

class ClaimCheck(Case):
    SWEEP = "python3 tools/gh/l1_post.py --issue 1293 --kind sweep --sha HEAD --file body.md"

    def sweep(self, ran: str) -> None:
        self.body(f"## Sweep\n\n1. TC1 the check holds.\n   Ran: `{ran}`\n")

    def test_kc5_a_claim_backed_by_an_exit_0_call_is_allowed(self) -> None:
        self.t.bash("python3 -m pytest -q tools/x_test.py", "3 passed\n")
        self.sweep("python3 -m pytest -q tools/x_test.py")
        self.assertEqual(self.check(self.SWEEP)[0], "allowed-provenance")

    def test_kc5_a_claim_naming_an_exit_1_call_would_refuse(self) -> None:
        self.t.bash("python3 -m pytest -q tools/x_test.py", "1 failed\n", error=True)
        self.sweep("python3 -m pytest -q tools/x_test.py")
        outcome, reason, refusal = self.check(self.SWEEP)
        self.assertEqual((outcome, reason, refusal.claims), (WOULD, "unmatched", ["TC1"]))

    def test_kc5_a_claim_naming_no_call_refuses(self) -> None:
        self.sweep("python3 -m pytest -q tools/x_test.py")
        self.assertEqual(self.check(self.SWEEP)[2].claims, ["TC1"])

    def test_kc5_a_backgrounded_call_is_not_evidence(self) -> None:
        self.t.bash("python3 -m pytest -q tools/x_test.py", "", background=True)
        self.sweep("python3 -m pytest -q tools/x_test.py")
        self.assertEqual(self.check(self.SWEEP)[2].claims, ["TC1"])

    def test_a_simple_command_of_a_chained_call_matches(self) -> None:
        self.t.bash("cd /tmp && python3 -m pytest -q tools/x_test.py", "3 passed\n")
        self.sweep("python3 -m pytest -q tools/x_test.py")
        self.assertEqual(self.check(self.SWEEP)[0], "allowed-provenance")

    def test_carried_forward_is_value_checked_not_ran_checked(self) -> None:
        self.t.bash(f"gh api repos/o/r/issues/comments/{COMMENT}", "{}\n")
        self.body(f"1. TC1 — carried forward, not re-run: https://github.com/o/r/issues/5#issuecomment-{COMMENT}\n")
        self.assertEqual(self.check(self.SWEEP)[0], "allowed-provenance")

    def test_the_result_line_of_an_l2d_and_an_l3p(self) -> None:
        self.t.bash("mise run check", "ok\n")
        self.body("## L2D\n**Result:** all green.\nRan: `mise run check`\n")
        command = "mise run l2-post -- --kind completion --issue 1293 --narrative-file body.md"
        self.assertEqual(self.check(command)[0], "allowed-provenance")
        self.body("## Gate PASS\n**Result:** passes.\n")
        lane3 = "mise run lane-comment -- --issue 1293 --kind gate-result --file body.md"
        self.assertEqual(self.check(lane3)[2].claims, ["**Result:** line"])


# --------------------------------------------------------------------------
# Kill checks 6, 7, 8, 11, 14: the gate step.

class GateStep(Case):
    LANE3 = "mise run lane-comment -- --issue 1293 --kind gate-result --file body.md"

    def test_kc6_the_shadow_store_lists_every_value_and_claim(self) -> None:
        self.body(f"## Gate PASS\n**Result:** passes at {SHA} and {SHA2}.\n")
        self.assertIsNone(self.gate(self.LANE3))
        record = P.read_shadow(SESSION)[-1]
        self.assertEqual(record["values"], [f"sha {SHA}", f"sha {SHA2}"])
        self.assertEqual(record["claims"], ["**Result:** line"])
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])

    def test_the_enforcing_refusal_text_lists_every_value_and_claim(self) -> None:
        self.body(f"## Sweep\n\nat {SHA} and {SHA2}\n\n1. TC1 holds.\n   Ran: `true`\n")
        with enforcing():
            reason = self.gate("python3 tools/gh/post_comment.py --repo vitalharmony/harmonic-forge "
                               "--issue 1293 --file body.md")
        for needle in (SHA, SHA2, "Refusal id: ", "FORCE F1293 gate "):
            self.assertIn(needle, reason)
        sweep = "python3 tools/gh/l1_post.py --repo vitalharmony/harmonic-forge --issue 1293 --kind sweep " \
                "--sha HEAD --file body.md"
        refusal = self.check(sweep)[2]
        text = P.refusal_text(refusal, "abcdef012345", "F1293")
        for needle in (SHA, SHA2, "unbacked claim TC1", "FORCE F1293 gate abcdef012345:"):
            self.assertIn(needle, text)

    def _grant(self, rid: str) -> None:
        refusal = gate.read_refusal(rid)
        grant = force_grant.write_pending("F1293", "vitalharmony/harmonic-forge", 1293, None, "r", SESSION,
                                          "FORCE line", mode="gate",
                                          gate={"gate_tool": refusal["tool"], "gate_mode": refusal["mode"],
                                                "arg_fp": refusal["fp"], "gate_refusal_id": rid})
        force_grant.imc_waiver.write_json_atomic(force_grant.grant_path("F1293"), {**grant, "status": "usable"})

    # DJC 6's FORCE binding (old kill check 7) is vacuous in shadow: no value
    # refusal is printed. These keep the enforcing form tested for the follow-up.
    @enforcing()
    def test_enforcing_a_grant_releases_one_call_and_never_an_edited_body(self) -> None:
        self.body(f"at {SHA}\n")
        rid = self.gate(POST).split("Refusal id: ")[1][:12]
        record = gate.read_refusal(rid)
        self.assertEqual(record["mode"], "provenance:post")
        self.assertNotIn(SHA, json.dumps(record))
        self._grant(rid)
        self.body(f"at {SHA} edited\n")
        self.assertIsNotNone(self.gate(POST))
        self.assertEqual(force_grant.read_grant("F1293")["status"], "usable")
        self.body(f"at {SHA}\n")
        self.assertIsNone(self.gate(POST))
        self.assertEqual(self.rows()[-1]["outcome"], "allowed-provenance-override")
        self.assertEqual(force_grant.read_grant("F1293")["status"], "consumed")
        self.assertIsNotNone(self.gate(POST))

    @enforcing()
    def test_enforcing_a_precheck_fingerprint_never_releases_a_provenance_refusal(self) -> None:
        self.body(f"at {SHA}\n")
        rid = self.gate(POST).split("Refusal id: ")[1][:12]
        self._grant(rid)
        grant = force_grant.read_grant("F1293")
        precheck_fp = "9" * 64
        force_grant.imc_waiver.write_json_atomic(force_grant.grant_path("F1293"), {**grant, "arg_fp": precheck_fp})
        self.assertIsNotNone(self.gate(POST))

    @enforcing()
    def test_enforcing_a_literal_body_is_stored_as_its_digest(self) -> None:
        command = f"gh pr create --title T --body 'at {SHA}'"
        rid = self.gate(command).split("Refusal id: ")[1][:12]
        text = json.dumps(gate.read_refusal(rid))
        self.assertNotIn(SHA, text)
        self.assertIn("sha256:", text)

    def test_kc8_every_decision_is_one_row_with_no_value_or_argv(self) -> None:
        self.body(f"at {SHA}\n")
        self.gate(POST)
        self.t.bash("git rev-parse HEAD", SHA + "\n")
        self.gate(POST)
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched"), ("allowed-provenance", None)])
        text = (self.root / "store" / "decisions.jsonl").read_text()
        for token in (SHA, SHA[:12], "vitalharmony", "body.md", "--issue", SESSION):
            self.assertNotIn(token, text)

    def test_the_join_file_is_the_precheck_rows_when_there_is_one(self) -> None:
        import decision_row  # noqa: PLC0415
        command = "gh pr create --title T --body plain"
        with mock.patch.object(gate, "_precheck_decide", return_value=None):
            gate.decide_command(command, SESSION, str(self.cwd), tuid="t-none", transcript_path=str(self.t.path))
        path = decision_row.call_path(self.root / "store", decision_row.digest(SESSION), decision_row.digest("t-none"))
        self.assertEqual(json.loads(path.read_text())["outcome"], "allowed-provenance")
        with mock.patch.object(gate, "_precheck_decide", side_effect=lambda *a, **k: (gate.log(
                "error", sid=SESSION, tuid="t-pre", reason="fault"), None)[1]):
            gate.decide_command(command, SESSION, str(self.cwd), tuid="t-pre", transcript_path=str(self.t.path))
        path = decision_row.call_path(self.root / "store", decision_row.digest(SESSION), decision_row.digest("t-pre"))
        self.assertEqual(json.loads(path.read_text())["outcome"], "error")
        self.assertEqual(self.rows()[-1]["outcome"], "allowed-provenance")

    def test_kc11_a_deadline_or_shape_drift_is_recorded_naming_the_cause(self) -> None:
        self.body(f"at {SHA}\n")
        with mock.patch.object(P, "build_index", side_effect=P.Deadline("slow")):
            self.assertIsNone(self.gate(POST))
        self.t.use("Bash", {"command": "git status"})
        with self.t.path.open("a") as fh:
            fh.write(json.dumps({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": f"toolu_synthetic_{self.t.n}", "content": 42}]}}) + "\n")
        self.assertIsNone(self.gate(POST))
        self.assertEqual(self.outcomes(), [(WOULD, "deadline"), (WOULD, "shape")])

    def test_kc11_l1_post_records_too(self) -> None:
        self.body(f"at {SHA}\n")
        command = "python3 tools/gh/l1_post.py --issue 1293 --kind handoff --sha HEAD --file body.md"
        with mock.patch.object(P, "build_index", side_effect=P.IndexWarming("cold")):
            outcome = self.check(command)
        self.assertEqual(outcome[:2], (WOULD, "index"))
        self.assertIn("Index warming, retry", P.refusal_text(outcome[2], None, "<KEY>"))

    def test_kc_index_failure_on_a_values_only_body_never_denies(self) -> None:
        """Amendment item 3, first path: the index is built only by the shadow
        checks, so a warming, deadline, shape or lock failure records and the
        call proceeds."""
        self.body(f"at {SHA}\n")
        for error in (P.IndexWarming("cold"), P.Deadline("locked"), P.Shape("drift")):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(P, "build_index", side_effect=error):
                    self.assertIsNone(self.gate(POST))
                self.assertEqual(self.outcomes()[-1], (WOULD, error.reason))

    def test_kc_a_shadow_error_records_and_never_denies(self) -> None:
        """Amendment item 3, second path: the shadow step has its own try."""
        self.body(f"at {SHA}\n")
        with mock.patch.object(P, "shadow_check", side_effect=RuntimeError("boom")):
            self.assertIsNone(self.gate(POST))
        self.assertEqual(self.outcomes(), [(WOULD, "fault")])

    def test_kc_the_shadow_record_cannot_deny(self) -> None:
        """Amendment item 3, third path: a failing store or row write is swallowed."""
        self.body(f"at {SHA}\n")
        with mock.patch.object(P, "record_shadow", side_effect=OSError("disk")):
            self.assertIsNone(self.gate(POST))
        with mock.patch.object(gate, "_log_provenance", side_effect=OSError("disk")):
            self.assertIsNone(self.gate(POST))

    def test_kc_the_shadow_constant_decides_the_outcome(self) -> None:
        """Amendment item 5: flipping the constant changes the outcome."""
        self.body(f"at {SHA}\n")
        self.assertIs(P.SHADOW, True)
        self.assertIsNone(self.gate(POST))
        with enforcing():
            reason = self.gate(POST)
        self.assertIn("refused (unmatched)", reason)
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched"), ("refused-provenance", "unmatched")])

    def test_the_shadow_switch_is_no_env_var_or_config(self) -> None:
        self.body(f"at {SHA}\n")
        names = {k: "0" for k in ("PROVENANCE_SHADOW", "PROVENANCE_ENFORCE", "SHADOW", "HF_PROVENANCE")}
        with mock.patch.dict(os.environ, names):
            self.assertIsNone(self.gate(POST))
        source = (HERE / "provenance.py").read_text(encoding="utf-8")
        self.assertIn("\nSHADOW = True\n", source)
        self.assertNotIn("SHADOW =", source.replace("\nSHADOW = True\n", ""))

    def test_enforcing_an_index_failure_still_refuses(self) -> None:
        self.body(f"at {SHA}\n")
        with enforcing(), mock.patch.object(P, "build_index", side_effect=P.Deadline("slow")):
            self.assertIn("refused (deadline)", self.gate(POST))

    def test_kc16_a_structural_refusal_denies_under_shadow(self) -> None:
        """Shadow covers only the value and claim checks: a body-unreadable or
        parse refusal denies at the gate with the default SHADOW on."""
        self.assertIs(P.SHADOW, True)
        for command, why in (("python3 tools/gh/post_comment.py --issue 1 --file missing.md", "body-unreadable"),
                             ("gh pr create --body 'unterminated", "parse")):
            with self.subTest(command=command):
                reason = self.gate(command)
                self.assertIsNotNone(reason)
                self.assertIn(f"refused ({why})", reason)
                self.assertEqual(self.outcomes()[-1], ("refused-provenance", why))

    def test_kc11_a_fault_is_a_deny(self) -> None:
        self.body(f"at {SHA}\n")
        with mock.patch.object(P, "decide", side_effect=RuntimeError("boom")):
            self.assertIn("refused (fault)", self.gate(POST))
        self.assertEqual(self.rows()[-1]["reason"], "fault")

    def test_kc11_no_transcript_records_a_body_with_values(self) -> None:
        self.body(f"at {SHA}\n")
        reason = gate.decide({"tool_name": "Bash", "tool_input": {"command": POST}, "session_id": SESSION,
                              "cwd": str(self.cwd)})
        self.assertIsNone(reason)
        self.assertEqual(self.outcomes(), [(WOULD, "index")])

    def test_kc14_precheck_refusals_hold_with_provenance_allowing_all(self) -> None:
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        (repo / "checks.json").write_text("[]\n")
        payload = {"tool_name": "Bash", "tool_input": {"command": FORCE_CMD}, "session_id": SESSION,
                   "cwd": str(repo)}
        with mock.patch.object(P, "decide", return_value=("allowed-provenance", None, None)):
            self.assertIn("real run with no live precheck receipt", gate.decide(payload))
            self.assertIn("real run with no live precheck receipt",
                          gate.decide({**payload, "tool_input": {
                              "command": "python3 tools/gh/repo_hygiene.py --prune-worktrees"}}))

    def test_the_harness_scores_the_precheck_alone(self) -> None:
        self.body(f"at {SHA}\n")
        self.assertIsNone(gate.refuses(POST, str(self.cwd), frozenset()))


# --------------------------------------------------------------------------
# Kill check 16 and the structural rules (DJC 4, DJC 5, P7).

class BodyLocation(Case):
    def test_kc16_unreadable_bodies_refuse_with_their_cause(self) -> None:
        for command in ("python3 tools/gh/post_comment.py --issue 1 --file missing.md",
                        "printf x | mise run gh-new-issue -- --title T --body-file -",
                        "python3 tools/gh/post_comment.py --issue 1 --body \"$(cat body.md)\"",
                        "gh pr create --title T --body-file <(cat body.md)"):
            with self.subTest(command=command):
                outcome, reason, _r = self.check(command)
                self.assertEqual((outcome, reason), ("refused-provenance", "body-unreadable"))

    def test_kc16_a_body_piped_in_from_a_companion_refuses(self) -> None:
        """grep is an admitted companion, so the structural rule passes and the
        stdin read itself must refuse the pipe."""
        command = "grep x f | mise run gh-new-issue -- --title T --body-file -"
        self.assertIsNone(P.structural(command))
        outcome, reason, refusal = self.check(command)
        self.assertEqual((outcome, reason), ("refused-provenance", "body-unreadable"))
        self.assertIn("piped into stdin", refusal.detail)

    def test_kc16_an_oversized_body_refuses(self) -> None:
        self.body("x" * (P.BODY_MAX + 1))
        self.assertEqual(self.check(POST)[1], "body-unreadable")

    def test_kc16_a_publish_chained_behind_a_writer_refuses(self) -> None:
        self.body("plain\n")
        for command in (f"echo hi > body.md && {POST}", f"cat body.md && {POST}", f"{POST}; pgrep x"):
            with self.subTest(command=command):
                outcome, reason, refusal = self.check(command)
                self.assertEqual((outcome, reason), ("refused-provenance", "body-unreadable"))
                self.assertIn("not alone in its command", refusal.detail)

    def test_p7_companions_may_share_the_command(self) -> None:
        self.body("plain\n")
        for suffix in (" | tail -3", " | head -2", " 2>&1 | grep -v x | sed -n 1p", "; sleep 1",
                       " | sort | uniq | cut -c1-9 | wc -l"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.check(f"cd {self.cwd} && {POST}{suffix}")[0], "allowed-provenance")
        self.assertEqual(self.check(f"{POST} | sed -i s/a/b/ f")[1], "body-unreadable")

    def test_a_publisher_that_does_not_parse_refuses_and_nothing_else_does(self) -> None:
        self.assertEqual(self.check("gh pr create --body 'unterminated")[1], "parse")
        self.assertEqual(self.check("grep 'unterminated f"), (None, None, None))

    def test_harness_refuses_is_structural_only(self) -> None:
        self.assertIsNone(P.refuses(POST, None, frozenset()))
        self.assertIsNone(P.refuses("git status", None, frozenset()))
        self.assertIn("not alone", P.refuses(f"echo x && {POST}", None, frozenset()))
        self.assertIn("parse", P.refuses("gh pr create --body 'x", None, frozenset()))


# --------------------------------------------------------------------------
# Kill checks 13 and 19: the index.

class Index(Case):
    def test_kc13_a_second_build_reads_only_new_bytes(self) -> None:
        for i in range(5):
            self.t.bash(f"git log -{i + 1}", f"{SHA}\n")
        P.build_index(SESSION, self.t.path, None, None)
        self.t.bash("git rev-parse HEAD", SHA2 + "\n")
        seen = []
        real = P._process_record
        with mock.patch.object(P, "_process_record", side_effect=lambda s, r: (seen.append(r), real(s, r))):
            index = P.build_index(SESSION, self.t.path, None, None)
        self.assertEqual(len(seen), 2)  # the one new call and its result
        self.assertTrue(P._verified(P.Value("sha", SHA2), index, None))
        self.assertTrue(P._verified(P.Value("sha", SHA), index, None))

    def test_kc19_a_cold_build_warms_across_calls(self) -> None:
        for i in range(3000):
            self.t.bash(f"git log --skip={i} -1", f"{i:040x}\n")
        ticks = iter(range(10 ** 6))

        def clock() -> float:
            return float(next(ticks))
        with mock.patch.object(P.time, "monotonic", side_effect=clock):
            outcomes = []
            for _ in range(6):
                deadline = clock() + 8  # room for 8 deadline checks per call
                try:
                    P.build_index(SESSION, self.t.path, None, deadline)
                    outcomes.append("done")
                    break
                except P.IndexWarming:
                    outcomes.append("warming")
        self.assertEqual(outcomes[0], "warming")
        self.assertEqual(outcomes[-1], "done")

    def test_a_rewritten_transcript_rebuilds_its_file(self) -> None:
        self.t.bash("git rev-parse HEAD", SHA + "\n")
        P.build_index(SESSION, self.t.path, None, None)
        self.t.path.write_text("")
        self.t.bash("git rev-parse HEAD", SHA2 + "\n")
        index = P.build_index(SESSION, self.t.path, None, None)
        self.assertFalse(P._verified(P.Value("sha", SHA), index, None))
        self.assertTrue(P._verified(P.Value("sha", SHA2), index, None))

    def test_the_index_holds_no_transcript_text(self) -> None:
        self.t.prompt(f"operator says {SHA} about secret-word-xyzzy")
        self.t.bash("git log --format='%H %s' -1", f"{SHA2} subject-word-plugh\n")
        self.t.read(str(self.cwd / "private-path-name.py"), 1, 3)
        P.build_index(SESSION, self.t.path, None, None)
        text = (P.index_dir(SESSION) / "index.json").read_text()
        for needle in (SHA, SHA2, "xyzzy", "plugh", "private-path-name", "git log", str(self.cwd)):
            self.assertNotIn(needle, text)


# --------------------------------------------------------------------------
# Step 9: the prompt record.

class PromptRecord(Case):
    def payload(self, prompt: str) -> dict:
        return {"hook_event_name": "UserPromptSubmit", "session_id": SESSION, "prompt_id": "p-1",
                "prompt": prompt, "transcript_path": str(self.t.path), "cwd": str(self.cwd)}

    def test_a_typed_prompt_is_evidence_before_its_record_is_written(self) -> None:
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}):
            self.assertTrue(P.record_prompt(self.payload(f"use {SHA}")))
        self.body(f"at {SHA}\n")
        self.assertEqual(self.check(POST)[0], "allowed-provenance")

    def test_an_enveloped_prompt_is_never_recorded(self) -> None:
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}):
            self.assertFalse(P.record_prompt(self.payload(f"<task-notification>{SHA}</task-notification>")))
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}):
            self.assertFalse(P.record_prompt(self.payload(f"use {SHA}")))
        self.body(f"at {SHA}\n")
        self.assertEqual(self.check(POST)[:2], (WOULD, "unmatched"))

    def test_the_hook_never_blocks_and_prints_nothing(self) -> None:
        hook = FORGE / "tools" / "hooks" / "provenance_prompt.py"
        for stdin in (json.dumps(self.payload(f"use {SHA}")), "not json", "[]"):
            done = subprocess.run([sys.executable, str(hook)], input=stdin, capture_output=True, text=True,
                                  env={**os.environ, "CLAUDE_CODE_ENTRYPOINT": "cli"}, timeout=30, check=False)
            self.assertEqual((done.returncode, done.stdout), (0, ""))


# --------------------------------------------------------------------------
# The layer set (step 8).

class LayerSet(unittest.TestCase):
    def test_the_layer_set_names_this_module_and_its_bars(self) -> None:
        layers = json.loads((HERE / "layersets" / "registry-v1.json").read_text())["layers"]
        layer = next(lay for lay in layers if lay["name"] == "provenance")
        self.assertEqual(layer["module"], "../provenance.py")
        self.assertEqual(layer["bar"]["sample_max_refusals"], 2)
        # The posts bar and its join moved to the follow-up (amendment item 6).
        self.assertNotIn("posts_max_refusals", layer["bar"])
        self.assertFalse(hasattr(P, "refuses_post"))
        self.assertNotIn("*|provenance", layer["claims"])
        self.assertNotIn("preclose_check|provenance", layer["claims"])
        self.assertEqual(len(layer["bar"]["replay"]["tools"]), 10)


class GateModuleText(unittest.TestCase):
    def test_the_gate_wraps_the_precheck_decision_unchanged(self) -> None:
        import inspect
        source = inspect.getsource(gate._precheck_decide)
        self.assertIn("fail open: the tool's own consume() still refuses", source)
        self.assertIn("_precheck_decide(command, sid, cwd, store=store, tuid=tuid)",
                      inspect.getsource(gate.decide_command))


if __name__ == "__main__":
    unittest.main()
