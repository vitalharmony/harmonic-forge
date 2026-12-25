"""harmonic-forge#1293: the provenance check. Synthetic fixtures only (AC3):
every transcript here is written by this file into a temp directory, with
made-up values; no real transcript text, sample row or failure data.

The step records and never denies (the R1 reforge): `Case.check` runs
`decide` and then the value and claim checks, so its outcome is what the step
records (`would-refuse` naming a cause, or `allowed-provenance`). `Case.post`
runs the step where it lives since epoch 3, its own PostToolUse handler
(`record_provenance.record`, pitch change 3), where every finding writes its
row after the call ran."""
from __future__ import annotations

import json
import os
import shlex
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
import decision_row  # noqa: E402
import force_grant  # noqa: E402
import gate  # noqa: E402
import provenance as P  # noqa: E402
import record_precheck_outcome as rec  # noqa: E402
import record_provenance as rp  # noqa: E402
from test_batch_provenance import _session  # noqa: E402

WOULD = "would-refuse"

SESSION = "sess-prov-1293"
SHA = "0123456789abcdef0123456789abcdef01234567"
SHA2 = "fedcba9876543210fedcba9876543210fedcba98"
COMMENT = "7000000001"
POST = "python3 tools/gh/post_comment.py --repo vitalharmony/harmonic-forge --issue 1293 --file body.md"
FORCE_CMD = ("python3 tools/gh/kill_check.py run --repo vitalharmony/harmonic-forge --issue 1291 "
             "--checks checks.json")


def setUpModule() -> None:
    """Who sent the prompt is not under test here. A Claude session's own
    entrypoint would ask for a proof (harmonic-forge#2133)."""
    env = mock.patch.dict(os.environ)
    env.start()
    unittest.addModuleCleanup(env.stop)
    os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)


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
             background: bool = False, path: Path | None = None, keep_output: bool = False) -> str:
        """`keep_output`: a backgrounded call whose result still carries
        `output`, so a test of the backgrounded rule keeps the signal it
        tests (pass-2 survivor 13)."""
        data = {"command": command, "description": "synthetic"}
        if background:
            data["run_in_background"] = True
            if not keep_output:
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
        """The structural and body-location decision alone."""
        tuid = self.t.pending(command, msg)
        return P.decide(command, SESSION, str(self.cwd), str(self.t.path), agent, tuid)

    def check(self, command: str, msg: str | None = None, agent: str | None = None) -> tuple:
        """`decide`, then the value and claim checks when `decide` deferred to them."""
        outcome = self.decide(command, msg, agent)
        if outcome[0] == "allowed-provenance" and outcome[2].pending is not None:
            return P.shadow_check(outcome[2].pending, time.monotonic() + 30)
        return outcome

    def post(self, command: str, msg: str | None = None, **extra) -> None:
        """The handler's run of the step at PostToolUse (decision 26): the
        call's tool_use is in the transcript and its result is not yet
        (epoch-3 probe c). It returns nothing, so nothing here can deny."""
        tuid = self.t.pending(command, msg)
        payload = {"tool_name": "Bash", "hook_event_name": "PostToolUse", "tool_input": {"command": command},
                   "session_id": SESSION, "cwd": str(self.cwd), "transcript_path": str(self.t.path),
                   "tool_use_id": tuid, **extra}
        self.assertIsNone(rp.record({k: v for k, v in payload.items() if v is not None}))

    def rows(self) -> list[dict]:
        path = self.root / "store" / "decisions.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def outcomes(self) -> list[tuple]:
        return [(r["outcome"], r["reason"]) for r in self.rows()]


class RewrittenCall(Case):
    """harmonic-forge#1452 (Q45): a call whose input a hook replaced ran another
    command, so neither command text is credited."""

    def ran(self, hook: dict | None, **top) -> bool:
        command = "python3 tools/gh/post_comment.py --issue 5"
        tuid = self.t.use("Bash", {"command": command})
        if hook is not None:
            self.t._append({"type": "attachment", "timestamp": self.t._ts(), "attachment": {
                "type": "hook_success", "hookName": "PreToolUse:Bash", "hookEvent": "PreToolUse",
                "toolUseID": tuid, "exitCode": 0, "stderr": "", "content": "",
                "stdout": json.dumps({"hookSpecificOutput": hook, **top}) + "\n"}})
        self.t.result(tuid, "dry run clean")
        return P._ran_ok(command, P.build_index(SESSION, str(self.t.path), None, None), None, None)

    def test_a_rewritten_call_is_not_credited(self) -> None:
        self.assertFalse(self.ran({"hookEventName": "PreToolUse",
                                   "updatedInput": {"command": "python3 x --dry-run"}}))

    def test_a_call_no_hook_rewrote_is_credited(self) -> None:
        self.assertTrue(self.ran(None))
        self.assertTrue(self.ran({"hookEventName": "PreToolUse", "additionalContext": "a note"}))

    def test_the_word_elsewhere_in_a_hooks_reply_is_no_rewrite(self) -> None:
        note = {"hookEventName": "PreToolUse", "additionalContext": "a note"}
        self.assertTrue(self.ran(note, diagnostic={"updatedInput": False}))


# --------------------------------------------------------------------------
# Kill checks 1, 2, 3, 12, 18: the value check and what counts as evidence.

class ValueCheck(Case):
    def test_kc1_an_unobserved_sha_records_a_would_refuse_and_proceeds(self) -> None:
        self.body(f"Merged at {SHA}.\n")
        self.post(POST)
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
        self.post(POST)
        self.assertEqual(self.outcomes(), [("allowed-provenance", None)])
        self.assertEqual(P.read_shadow(SESSION), [])

    def test_kc2_a_subagents_own_call_reads_its_own_file(self) -> None:
        sub = self.t.subagent("c3d4")
        self.t.bash("git rev-parse HEAD", SHA + "\n", path=sub)
        self.body(f"Merged at {SHA}.\n")
        tuid = self.t.use("Bash", {"command": POST}, path=sub)
        outcome = P.decide(POST, SESSION, str(self.cwd), str(self.t.path), "c3d4", tuid)
        self.assertEqual(P.shadow_check(outcome[2].pending, time.monotonic() + 30)[0], "allowed-provenance")

    def test_kc3_operator_text_counts(self) -> None:
        self.t.prompt(f"post it against {SHA} please")
        self.body(f"Merged at {SHA}.\n")
        self.assertEqual(self.check(POST)[0], "allowed-provenance")

    def test_kc3_a_task_notification_never_counts(self) -> None:
        self.t.prompt(f"<task-notification>the agent saw {SHA}</task-notification>", origin="task-notification")
        self.body(f"Merged at {SHA}.\n")
        self.post(POST)
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])

    def test_kc3_a_non_human_record_whose_line_names_human_never_counts(self) -> None:
        """The line filter admits any line naming "human"; only the origin
        filter keeps a non-human user record's string content out."""
        self.t._append({"type": "user", "timestamp": self.t._ts(), "origin": {"kind": "task-notification"},
                        "relayedFor": "human", "message": {"content": f"the agent saw {SHA}"}})
        self.assertIn('"human"', self.t.path.read_text(encoding="utf-8"))
        self.body(f"Merged at {SHA}.\n")
        self.post(POST)
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])

    def test_kc12_a_value_only_in_its_own_argv_never_counts(self) -> None:
        self.t.bash(f"gh api repos/o/r/commits/main --jq '\"{SHA}\"'", SHA + "\n")
        self.body(f"Merged at {SHA}.\n")
        self.post(POST)
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])

    def test_kc12_echo_and_cat_are_not_evidence(self) -> None:
        self.t.bash(f"echo {SHA}", SHA + "\n")
        self.t.bash("cat notes.txt", SHA + "\n")
        self.body(f"Merged at {SHA}.\n")
        self.post(POST)
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])

    def test_kc12_a_comment_id_in_a_get_path_is_a_resource(self) -> None:
        self.t.bash(f"gh api repos/o/r/issues/comments/{COMMENT} --jq .user.login", "someone\n")
        self.body(f"See issuecomment-{COMMENT}.\n")
        self.assertEqual(self.check(POST)[0], "allowed-provenance")

    def test_a_write_path_is_never_a_resource(self) -> None:
        # Pass-2 survivor 11: `-X DELETE` with no `-f` is a write by its
        # method alone, so the method check is the only guard that holds it.
        for command in (f"gh api -X PATCH repos/o/r/issues/comments/{COMMENT} -f body=x",
                        f"gh api -X DELETE repos/o/r/issues/comments/{COMMENT}"):
            with self.subTest(command=command):
                self.setUp()
                self.t.bash(command, "{}\n")
                self.body(f"See issuecomment-{COMMENT}.\n")
                self.assertEqual(self.check(POST)[1], "unmatched")

    def test_a_failed_or_backgrounded_call_is_not_evidence(self) -> None:
        self.t.bash("git rev-parse HEAD", SHA + "\n", error=True)
        self.body(f"Merged at {SHA}.\n")
        self.assertEqual(self.check(POST)[1], "unmatched")
        # Pass-2 survivor 13: the backgrounded result keeps the SHA in its output.
        self.setUp()
        self.t.bash("git rev-parse HEAD", SHA + "\n", background=True, keep_output=True)
        self.body(f"Merged at {SHA}.\n")
        self.assertEqual(self.check(POST)[1], "unmatched")

    def test_p2_evidence_in_the_publishing_message_never_counts(self) -> None:
        self.t.bash("git rev-parse HEAD", SHA + "\n", msg="msg_same")
        self.body(f"Merged at {SHA}.\n")
        outcome, reason, refusal = self.check(POST, msg="msg_same")
        self.assertEqual((outcome, reason), (WOULD, "unmatched"))
        self.assertTrue(refusal.same_message)
        self.post(POST, msg="msg_same")
        self.assertTrue(P.read_shadow(SESSION)[-1]["same_message"])

    def test_p2_a_read_in_the_publishing_message_never_counts(self) -> None:
        """Pass-2 survivor 12 (a), (b): P2 holds on the Read channel too, for
        a value read from a file and for a path range."""
        tuid = self.t.use("Read", {"file_path": str(self.root / "repo" / "notes.md")}, msg="msg_same")
        self.t.result(tuid, f"1\tmerged at {SHA}", extra={"toolUseResult": {"type": "text", "file": {
            "filePath": "x", "content": "", "startLine": 1, "numLines": 1, "totalLines": 1}}})
        self.body(f"Merged at {SHA}.\n")
        self.assertEqual(self.check(POST, msg="msg_same")[:2], (WOULD, "unmatched"))
        self.setUp()
        tuid = self.t.use("Read", {"file_path": str(self.cwd / "tools" / "x.py")}, msg="msg_same")
        self.t.result(tuid, "1\tx", extra={"toolUseResult": {"type": "text", "file": {
            "filePath": "x", "content": "", "startLine": 300, "numLines": 40, "totalLines": 999}}})
        self.body("Cites tools/x.py:310.\n")
        self.assertEqual(self.check(POST, msg="msg_same")[:2], (WOULD, "unmatched"))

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
                        "git -c core.x=y diff --stat", "gh api search/code -f q=x",
                        # Pass-2 survivor 10: no `-f`, so only the search exclusion holds it.
                        "gh api search/code?q=needle"):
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
                        "python3 tools/gh/post_comment.py --help", "grep -n x tools/gh/post_comment.py"):
            with self.subTest(command=command):
                self.assertEqual(self.check(command), (None, None, None))
                self.post(command)
        self.assertEqual([r for r in self.outcomes() if r[0] in (WOULD, "allowed-provenance")], [])


# --------------------------------------------------------------------------
# Decision 25: only a positively classified call records. A publisher named
# only in the command text, or in a command that does not parse, records
# nothing: a named residual for R2's shim (pass-1 findings 1-6, 10).

class PositiveClassification(Case):
    TEXT_ONLY = ("mise post-comment --issue 5 --file body.md",
                 "mise run -f post-comment -- --issue 5 --file body.md",
                 "git status && mise post-comment --issue 5 --file body.md",
                 "xargs gh issue comment 5 --body hi",
                 "setsid gh issue comment 5 --repo o/r --body abc1234def",
                 "gh pr create --body 'unterminated",
                 'git commit -m "fix the gh shim"',
                 'rg "gh issue comment" tools/',
                 "cat tools/gh/post_comment.py",
                 "git fetch && gh pr view 5")

    def test_a_publisher_named_only_in_text_records_nothing(self) -> None:
        self.body(f"at {SHA}\n")
        for command in self.TEXT_ONLY:
            with self.subTest(command=command):
                self.assertEqual(self.check(command), (None, None, None))
                self.post(command)
        self.assertEqual(self.rows(), [])
        self.assertEqual(P.read_shadow(SESSION), [])
        self.assertNotIn("unclassified", P.REASONS)
        self.assertNotIn("parse", P.REASONS)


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


# --------------------------------------------------------------------------
# Kill checks 6, 7, 8, 11, 14: the step, in its own PostToolUse handler (decision 26).

class GateStep(Case):
    SWEEP = "python3 tools/gh/l1_post.py --issue 1293 --kind sweep --sha HEAD --file body.md"

    def test_kc6_the_shadow_store_lists_every_value_and_claim(self) -> None:
        self.body(f"## Sweep\n\n1. TC1 passes at {SHA} and {SHA2}.\n")
        self.post(self.SWEEP)
        record = P.read_shadow(SESSION)[-1]
        self.assertEqual(record["values"], [f"sha {SHA}", f"sha {SHA2}"])
        self.assertEqual(record["claims"], ["TC1"])
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])

    def test_kc8_every_decision_is_one_row_with_no_value_or_argv(self) -> None:
        self.body(f"at {SHA}\n")
        self.post(POST)
        self.t.bash("git rev-parse HEAD", SHA + "\n")
        self.post(POST)
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched"), ("allowed-provenance", None)])
        text = (self.root / "store" / "decisions.jsonl").read_text()
        for token in (SHA, SHA[:12], "vitalharmony", "body.md", "--issue", SESSION):
            self.assertNotIn(token, text)

    def test_the_step_row_carries_the_exit_and_the_recorder_runs_no_step(self) -> None:
        """Pitch changes 3 and 4: the step runs in its own handler, never in
        the #1448 recorder, so the recorder's `ran-failed`/`ran-ok` row never
        waits on it and its join set holds no provenance outcome; the step's
        own row carries the run's status and exit."""
        command = "gh pr create --title T --body plain"
        tuid = self.t.pending(command)
        decision_row.record_gate(self.root / "store", decision_row.row(
            "precheck", tool="tools/x.py", mode="m", klass="", fp="e" * 64, sid=SESSION, tuid=tuid))
        payload = {"tool_name": "Bash", "hook_event_name": "PostToolUseFailure", "tool_input": {"command": command},
                   "session_id": SESSION, "cwd": str(self.cwd), "transcript_path": str(self.t.path),
                   "tool_use_id": tuid, "error": "Exit code 4\nboom"}
        with mock.patch.object(P, "decide", side_effect=AssertionError("the recorder ran provenance")):
            rec.record(payload)
        self.assertEqual([(r["outcome"], r["exit"]) for r in self.rows()],
                         [("precheck", None), ("ran-failed", 4)])
        rp.record(payload)
        rp.record({**payload, "hook_event_name": "PostToolUse", "tool_use_id": self.t.pending(command)})
        self.assertEqual([(r["outcome"], r["exit"]) for r in self.rows()[2:]],
                         [("allowed-provenance", 4), ("allowed-provenance", 0)])
        for outcome in ("allowed-provenance", "would-refuse"):
            self.assertNotIn(outcome, rec.GATE_OUTCOMES)

    def test_evidence_must_come_from_before_the_publish_call(self) -> None:
        """Pitch change 1: the step reads the publish's own position and
        message from a map the index never pops, so once the publish's own
        tool_result is folded (a `gh api` POST echoing its body), that output
        never verifies the body, and neither does a later message's."""
        self.body(f"Merged at {SHA}.\n")
        tuid = self.t.pending(POST)
        self.t.result(tuid, f"posted: Merged at {SHA}.\n")
        self.t.bash("git rev-parse HEAD", SHA + "\n", msg="msg_later")
        payload = {"tool_name": "Bash", "hook_event_name": "PostToolUse", "tool_input": {"command": POST},
                   "session_id": SESSION, "cwd": str(self.cwd), "transcript_path": str(self.t.path),
                   "tool_use_id": tuid}
        rp.record(payload)
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])
        self.assertEqual(P.read_shadow(SESSION)[-1]["values"], [f"sha {SHA}"])

    def test_evidence_after_the_publish_call_never_counts_on_read_or_ran(self) -> None:
        """Pass-2 survivor 12 (c): the before-the-publish rule on the Read
        channel and on a `Ran:` claim, each evidence in a later message."""
        self.body(f"Merged at {SHA}.\n")
        tuid = self.t.pending(POST)
        later = self.t.use("Read", {"file_path": str(self.root / "repo" / "notes.md")}, msg="msg_later")
        self.t.result(later, f"1\tmerged at {SHA}", extra={"toolUseResult": {"type": "text", "file": {
            "filePath": "x", "content": "", "startLine": 1, "numLines": 1, "totalLines": 1}}})
        rp.record({"tool_name": "Bash", "hook_event_name": "PostToolUse", "tool_input": {"command": POST},
                   "session_id": SESSION, "cwd": str(self.cwd), "transcript_path": str(self.t.path),
                   "tool_use_id": tuid})
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])
        self.setUp()
        sweep = "python3 tools/gh/l1_post.py --issue 1293 --kind sweep --sha HEAD --file body.md"
        self.body("## Sweep\n\n1. TC1 the check holds.\n   Ran: `mise run check`\n")
        tuid = self.t.pending(sweep)
        self.t.bash("mise run check", "ok\n", msg="msg_later")
        rp.record({"tool_name": "Bash", "hook_event_name": "PostToolUse", "tool_input": {"command": sweep},
                   "session_id": SESSION, "cwd": str(self.cwd), "transcript_path": str(self.t.path),
                   "tool_use_id": tuid})
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])
        self.assertEqual(P.read_shadow(SESSION)[-1]["claims"], ["TC1"])

    def test_the_handler_script_records_never_blocks_and_prints_nothing(self) -> None:
        """Pitch change 3: the handler as the hook runs it, with a deadline
        under its 10-second timeout."""
        self.assertLess(rp.PROVENANCE_DEADLINE_S, 10)
        self.body("plain\n")
        tuid = self.t.pending(POST)
        payload = {"tool_name": "Bash", "hook_event_name": "PostToolUse", "tool_input": {"command": POST},
                   "session_id": SESSION, "cwd": str(self.cwd), "transcript_path": str(self.t.path),
                   "tool_use_id": tuid}
        hook = FORGE / "tools" / "hooks" / "record_provenance.py"
        for stdin in (json.dumps(payload), "not json", "[]"):
            done = subprocess.run([sys.executable, str(hook)], input=stdin, capture_output=True, text=True,
                                  timeout=30, check=False)
            self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))
        self.assertEqual(self.outcomes(), [("allowed-provenance", None)])

    def test_kc11_a_deadline_or_shape_drift_is_recorded_naming_the_cause(self) -> None:
        self.body(f"at {SHA}\n")
        with mock.patch.object(P, "build_index", side_effect=P.Deadline("slow")):
            self.post(POST)
        self.t.use("Bash", {"command": "git status"})
        with self.t.path.open("a") as fh:
            fh.write(json.dumps({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": f"toolu_synthetic_{self.t.n}", "content": 42}]}}) + "\n")
        self.post(POST)
        self.assertEqual(self.outcomes(), [(WOULD, "deadline"), (WOULD, "shape")])

    def test_kc11_l1_post_records_too(self) -> None:
        self.body(f"at {SHA}\n")
        command = "python3 tools/gh/l1_post.py --issue 1293 --kind handoff --sha HEAD --file body.md"
        with mock.patch.object(P, "build_index", side_effect=P.IndexWarming("cold")):
            outcome = self.check(command)
        self.assertEqual(outcome[:2], (WOULD, "index"))
        self.assertEqual(outcome[2].detail, "cold")

    def test_kc_index_failure_on_a_values_only_body_never_denies(self) -> None:
        """Amendment item 3, first path: the index is built only by the shadow
        checks, so a warming, deadline, shape or lock failure records and the
        call proceeds."""
        self.body(f"at {SHA}\n")
        for error in (P.IndexWarming("cold"), P.Deadline("locked"), P.Shape("drift")):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(P, "build_index", side_effect=error):
                    self.post(POST)
                self.assertEqual(self.outcomes()[-1], (WOULD, error.reason))

    def test_kc_a_shadow_error_records_and_never_denies(self) -> None:
        """Amendment item 3, second path: the shadow step has its own try."""
        self.body(f"at {SHA}\n")
        with mock.patch.object(P, "shadow_check", side_effect=RuntimeError("boom")):
            self.post(POST)
        self.assertEqual(self.outcomes(), [(WOULD, "fault")])

    def test_kc_the_shadow_record_cannot_deny(self) -> None:
        """Amendment item 3, third path: a failing store or row write is swallowed."""
        self.body(f"at {SHA}\n")
        with mock.patch.object(P, "record_shadow", side_effect=OSError("disk")):
            self.post(POST)
        # Pass-2 survivor 14: the row still names the finding's own cause,
        # never `fault`; the outer suppress alone cannot make this hold.
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])
        with mock.patch.object(decision_row, "append", side_effect=OSError("disk")):
            self.post(POST)
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])

    def test_r1_every_finding_is_recorded_and_never_denied(self) -> None:
        """The R1 reforge: a body-unreadable, not-alone or unmatched finding
        writes its `would-refuse` row and its cause goes to the shadow store."""
        self.body(f"at {SHA}\n")
        for command, why in (("python3 tools/gh/post_comment.py --issue 1 --file missing.md", "body-unreadable"),
                             (f"echo hi > body.md && {POST}", "body-unreadable"),
                             (POST, "unmatched")):
            with self.subTest(command=command):
                self.post(command)
                self.assertEqual(self.outcomes()[-1], (WOULD, why))
                self.assertEqual(P.read_shadow(SESSION)[-1]["reason"], why)

    def test_r1_the_step_has_no_deny_path(self) -> None:
        """R1 deletes the deny: no enforcing switch, no refusal text, no
        provenance refusal record or FORCE release, and no deny outcome."""
        for name in ("SHADOW", "refusal_text", "canonical", "fingerprint", "evidence"):
            self.assertFalse(hasattr(P, name), name)
        self.assertFalse(hasattr(gate, "PROVENANCE_PRECEDENT"))
        for path in (HERE / "provenance.py", HERE / "gate.py", HERE / "gate_report.py",
                     FORGE / "tools" / "hooks" / "record_precheck_outcome.py",
                     FORGE / "tools" / "hooks" / "record_provenance.py"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("refused-provenance", text, path.name)
            self.assertNotIn("allowed-provenance-override", text, path.name)

    def test_kc11_a_fault_is_recorded_and_never_denied(self) -> None:
        self.body(f"at {SHA}\n")
        with mock.patch.object(P, "decide", side_effect=RuntimeError("boom")):
            self.post(POST)
        self.assertEqual(self.outcomes()[-1], (WOULD, "fault"))

    def test_kc20_a_broken_registry_still_records_a_named_publisher(self) -> None:
        """Pass-1 finding 20 (A25): with the registry unloadable, a command
        naming a body publisher is recorded as `fault`, never silent, and an
        unrelated command writes nothing."""
        import effects  # noqa: PLC0415
        P._registry.cache_clear()
        P._names_pattern.cache_clear()
        self.addCleanup(P._registry.cache_clear)
        self.addCleanup(P._names_pattern.cache_clear)
        with mock.patch.object(effects, "load", side_effect=effects.RegistryError("broken")):
            self.post("git status")
            self.assertEqual(self.rows(), [])
            self.post(POST)
        self.assertEqual(self.outcomes(), [(WOULD, "fault")])

    def test_kc11_no_transcript_records_a_body_with_values(self) -> None:
        self.body(f"at {SHA}\n")
        self.post(POST, transcript_path=None)
        self.assertEqual(self.outcomes(), [(WOULD, "index")])

    def test_the_precheck_gate_never_runs_the_step(self) -> None:
        """Decision 26 (pass-1 findings 8 and 11): the PreToolUse gate
        (`timeout: 10`, `onFailure: block`) never runs the step, so no
        measurement there can become a deny; the harness scores it alone."""
        self.body(f"at {SHA}\n")
        with mock.patch.object(P, "decide", side_effect=AssertionError("the gate ran provenance")) as ran:
            for command in (POST, "echo x && gh pr create --title T --body x"):
                # harmonic-forge#1905: POST (post_comment.py) is now a precheck tool, so the
                # gate refuses its real run; that refusal is the precheck gate's, not provenance's.
                reason = gate.refuses(command, str(self.cwd), frozenset())
                self.assertTrue(reason is None or reason.startswith("precheck gate (harmonic-forge#1291)"),
                                reason)
                gate.decide({"tool_name": "Bash", "tool_input": {"command": command}, "session_id": SESSION,
                             "cwd": str(self.cwd), "transcript_path": str(self.t.path), "tool_use_id": "t-g"})
            self.assertEqual(ran.call_count, 0)
            self.post(POST)
            self.assertEqual(ran.call_count, 1)


# --------------------------------------------------------------------------
# Kill check 16 and the structural rules (DJC 4, DJC 5, P7): recorded, never refused.

class BodyLocation(Case):
    def test_kc16_unreadable_bodies_record_their_cause(self) -> None:
        for command in ("python3 tools/gh/post_comment.py --issue 1 --file missing.md",
                        "printf x | mise run gh-new-issue -- --title T --body-file -",
                        "python3 tools/gh/post_comment.py --issue 1 --body \"$(cat body.md)\"",
                        "gh pr create --title T --body-file <(cat body.md)"):
            with self.subTest(command=command):
                outcome, reason, _r = self.check(command)
                self.assertEqual((outcome, reason), (WOULD, "body-unreadable"))

    def test_kc16_a_body_piped_in_from_a_companion_is_recorded(self) -> None:
        """grep is an admitted companion, so the structural rule passes and the
        stdin read itself must record the pipe."""
        command = "grep x f | mise run gh-new-issue -- --title T --body-file -"
        self.assertIsNone(P.structural(command))
        outcome, reason, refusal = self.check(command)
        self.assertEqual((outcome, reason), (WOULD, "body-unreadable"))
        self.assertIn("piped into stdin", refusal.detail)

    def test_kc16_an_oversized_body_is_recorded(self) -> None:
        self.body("x" * (P.BODY_MAX + 1))
        self.assertEqual(self.check(POST)[:2], (WOULD, "body-unreadable"))

    def test_kc16_a_publish_chained_behind_a_writer_is_recorded(self) -> None:
        self.body("plain\n")
        for command in (f"echo hi > body.md && {POST}", f"cat body.md && {POST}", f"{POST}; pgrep x"):
            with self.subTest(command=command):
                outcome, reason, refusal = self.check(command)
                self.assertEqual((outcome, reason), (WOULD, "body-unreadable"))
                self.assertIn("not alone in its command", refusal.detail)

    def test_p7_companions_may_share_the_command(self) -> None:
        self.body("plain\n")
        for suffix in (" | tail -3", " | head -2", " 2>&1 | grep -v x | sed -n 1p", "; sleep 1",
                       " | sort | uniq | cut -c1-9 | wc -l"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.check(f"cd {self.cwd} && {POST}{suffix}")[0], "allowed-provenance")
        self.assertEqual(self.check(f"{POST} | sed -i s/a/b/ f")[1], "body-unreadable")

    def test_a_command_that_does_not_parse_records_nothing(self) -> None:
        """Decision 25: an unparsed command classifies no call."""
        for command in ("gh pr create --body 'unterminated", "grep 'unterminated f"):
            with self.subTest(command=command):
                self.assertIsNone(P.structural(command))
                self.assertEqual(self.check(command), (None, None, None))

    def test_harness_refuses_nothing(self) -> None:
        """The command-sample bar is 0: the layer the harness scores denies nothing."""
        for command in (POST, "git status", f"echo x && {POST}", "gh pr create --body 'x",
                        "mise post-comment --issue 5 --file body.md"):
            with self.subTest(command=command):
                self.assertIsNone(P.refuses(command, None, frozenset()))


# --------------------------------------------------------------------------
# Pass-1 test gaps 10-19 and 21-24 (A-series mutants), retargeted under R1:
# each asserts the recorded outcome, and the call proceeds.

class RecordedBodyShapes(Case):
    def test_gap10_a_publish_inside_sh_c_is_read(self) -> None:
        """A01: the `-c` text is unwrapped, so its body is read."""
        for command in ("bash -c 'python3 tools/gh/post_comment.py --issue 1 --file missing.md'",
                        "sh -c 'echo x > body.md; python3 tools/gh/post_comment.py --issue 1 --file body.md'"):
            with self.subTest(command=command):
                self.assertEqual(self.check(command)[:2], (WOULD, "body-unreadable"))
        self.body(f"at {SHA}\n")
        self.assertEqual(self.check(f"bash -c '{POST}'")[:2], (WOULD, "unmatched"))

    def test_gap11_a_non_help_flag_starting_with_h_is_still_read(self) -> None:
        """A02: only `-h`/`--help` and its prefixes exempt a call."""
        command = ("python3 tools/gh/l1_post.py --issue 1293 --kind handoff --sha HEAD "
                   "--handoff-exception blocked-on-prerequisite --file missing.md")
        self.assertEqual(self.check(command)[:2], (WOULD, "body-unreadable"))

    def test_gap12_a_file_redirected_into_a_dash_body_is_read(self) -> None:
        """A11: `< file` into `-` reads the file."""
        command = "python3 tools/gh/post_comment.py --issue 1 --file - < {}"
        self.assertEqual(self.check(command.format("missing.md"))[:2], (WOULD, "body-unreadable"))
        self.body(f"at {SHA}\n")
        self.assertEqual(self.check(command.format("body.md"))[:2], (WOULD, "unmatched"))

    def test_gap13_a_heredoc_inside_sh_c_is_recorded_unreadable(self) -> None:
        """A13: a heredoc this step cannot locate is recorded, never read as empty."""
        command = "bash -c 'mise run gh-new-issue -- --title T --body-file - <<EOF\nplain\nEOF'"
        self.assertEqual(self.check(command)[:2], (WOULD, "body-unreadable"))

    def test_gap14_an_abbreviated_body_flag_is_read(self) -> None:
        """A14: argparse's unambiguous prefixes of a body flag."""
        for command in ("python3 tools/gh/post_comment.py --issue 1 --fil missing.md",
                        "python3 tools/gh/post_comment.py --issue 1 --bod \"$(cat f)\""):
            with self.subTest(command=command):
                self.assertEqual(self.check(command)[:2], (WOULD, "body-unreadable"))

    def test_gap15_an_inline_flag_value_is_read(self) -> None:
        """A15: `--flag=value`."""
        for command in ("python3 tools/gh/post_comment.py --issue 1 --file=missing.md",
                        "gh pr create --title T --body=\"$(cat f)\""):
            with self.subTest(command=command):
                self.assertEqual(self.check(command)[:2], (WOULD, "body-unreadable"))

    def test_gap16_an_attached_short_value_is_read(self) -> None:
        """A16: `-fbody=...` and `-d@file`."""
        for command in ("gh api repos/o/r/issues/5/comments -fbody=\"$(cat f)\"",
                        "curl -d@missing.md https://example.test/h"):
            with self.subTest(command=command):
                self.assertEqual(self.check(command)[:2], (WOULD, "body-unreadable"))

    def test_gap17_a_title_field_is_read(self) -> None:
        """A17: gh api's `title=` field."""
        self.assertEqual(self.check("gh api repos/o/r/issues -f title=\"$(cat f)\"")[:2],
                         (WOULD, "body-unreadable"))

    def test_gap18_an_input_file_is_read_as_json(self) -> None:
        """A18/A19: `--input` must be JSON, and its body is value-checked."""
        self.body("not json\n", "notjson.txt")
        self.assertEqual(self.check("gh api repos/o/r/issues -X POST --input notjson.txt")[:2],
                         (WOULD, "body-unreadable"))
        self.body(json.dumps({"title": "T", "body": f"at {SHA}"}), "in.json")
        self.assertEqual(self.check("gh api repos/o/r/issues -X POST --input in.json")[:2], (WOULD, "unmatched"))

    def test_gap19_a_dash_body_with_no_redirect_is_unreadable(self) -> None:
        """A30: `-` with nothing on stdin."""
        self.assertEqual(self.check("python3 tools/gh/post_comment.py --issue 1 --file -")[:2],
                         (WOULD, "body-unreadable"))

    def test_gap21_a_read_beside_a_publish_is_admitted(self) -> None:
        """A05-A07: the P7 read allowance."""
        for command in ("gh pr view 5 && gh pr create --title T --body x",
                        "python3 tools/gh/orphan_report.py && gh pr create --title T --body x"):
            with self.subTest(command=command):
                self.assertEqual(self.check(command)[:2], ("allowed-provenance", None))

    def test_gap22_a_cd_before_the_publish_moves_the_body_path(self) -> None:
        """A09: the body file is read from the `cd` target."""
        sub = self.cwd / "sub"
        sub.mkdir()
        (sub / "only-in-sub.md").write_text("plain\n", encoding="utf-8")
        command = "cd sub && python3 tools/gh/post_comment.py --issue 1 --file only-in-sub.md"
        self.assertEqual(self.check(command)[:2], ("allowed-provenance", None))
        (sub / "x.md").write_text(f"at {SHA}\n", encoding="utf-8")
        self.body("plain\n", "x.md")
        command = "cd sub && python3 tools/gh/post_comment.py --issue 1 --file x.md"
        self.assertEqual(self.check(command)[:2], (WOULD, "unmatched"))

    def test_gap23_a_herestring_body_is_read(self) -> None:
        """A10: `<<<` feeds a `-` body."""
        self.assertEqual(self.check("gh pr create --title T --body-file - <<< 'plain text'")[:2],
                         ("allowed-provenance", None))
        self.assertEqual(self.check(f"gh pr create --title T --body-file - <<< 'at {SHA}'")[:2],
                         (WOULD, "unmatched"))

    def test_gap24_data_raw_at_is_a_literal(self) -> None:
        """A20: `curl --data-raw @x` sends the literal, never a file."""
        self.assertEqual(self.check("curl --data-raw @handle https://example.test/h")[:2],
                         ("allowed-provenance", None))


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
# Class B (pass-1 finding 10 and the cross-family index finding): the index
# sits under the precheck store guard.

class IndexUnderStoreGuard(Case):
    def test_the_default_index_is_in_the_gate_store_and_the_guard_denies_writes(self) -> None:
        import gate_receipt  # noqa: PLC0415
        import precheck_store_guard  # noqa: PLC0415
        unset = {k: "" for k in ("PROVENANCE_INDEX_DIR", "PRECHECK_GATE_DIR", "PREFLIGHT_RECEIPT_DIR")}
        with mock.patch.dict(os.environ, unset):
            root = P.index_root()
            self.assertEqual(root, gate_receipt.store_dir() / "provenance-index")
            index = P.index_dir(SESSION) / "index.json"
        for payload in ({"tool_name": "Bash", "tool_input": {"command": f"echo '{{}}' > {index}"}},
                        {"tool_name": "Bash", "tool_input": {"command": f"python3 -c 'open(\"{index}\", \"w\")'"}},
                        {"tool_name": "Write", "tool_input": {"file_path": str(index), "content": "{}"}},
                        {"tool_name": "Edit", "tool_input": {"file_path": str(index), "old_string": "a",
                                                             "new_string": "b"}}):
            with self.subTest(tool=payload["tool_name"]):
                self.assertIsNotNone(precheck_store_guard.guard(payload))
        self.assertIsNone(precheck_store_guard.guard({"tool_name": "Bash", "tool_input": {"command": f"cat {index}"}}))


# --------------------------------------------------------------------------
# Class C (pass-1 finding 9 and the cross-family label-scan finding): a false
# would-refuse is an over-count in the measurement (R-0423).

class OverCount(Case):
    SWEEP = "python3 tools/gh/l1_post.py --issue 1293 --kind sweep --sha HEAD --file body.md"

    def test_c9_an_exit_0_run_after_eight_failures_backs_a_claim(self) -> None:
        for _ in range(8):
            self.t.bash("mise run check", "boom\n", error=True)
        self.t.bash("mise run check", "ok\n")
        self.body("## Sweep\n\n1. TC1 the check holds.\n   Ran: `mise run check`\n")
        self.assertEqual(self.check(self.SWEEP)[:2], ("allowed-provenance", None))

    def test_c9_the_kept_record_keeps_its_message_for_p2(self) -> None:
        for _ in range(8):
            self.t.bash("mise run check", "boom\n", error=True)
        self.t.bash("mise run check", "ok\n", msg="msg_same")
        self.body("## Sweep\n\n1. TC1 the check holds.\n   Ran: `mise run check`\n")
        outcome, reason, record = self.check(self.SWEEP, msg="msg_same")
        self.assertEqual((outcome, reason, record.claims), (WOULD, "unmatched", ["TC1"]))

    def test_c9_a_backgrounded_run_is_never_the_kept_record(self) -> None:
        for _ in range(8):
            self.t.bash("mise run check", "boom\n", error=True)
        self.t.bash("mise run check", "", background=True)
        self.body("## Sweep\n\n1. TC1 the check holds.\n   Ran: `mise run check`\n")
        self.assertEqual(self.check(self.SWEEP)[:2], (WOULD, "unmatched"))

    def kept(self, command: str) -> list:
        index = P.build_index(SESSION, self.t.path, None, None)
        key = P._argv_digest(P._normalize(shlex.split(command)))
        return [r for f in index["files"].values() for r in f["bash"].get(key, [])]

    def test_c7_backgrounded_runs_past_the_cap_are_never_kept(self) -> None:
        """Pass-1 finding 7: past the cap, only a foreground exit-0 run is
        kept, so 20 backgrounded runs after 8 failures leave 8 records."""
        for _ in range(8):
            self.t.bash("mise run check", "boom\n", error=True)
        for _ in range(20):
            self.t.bash("mise run check", "", background=True)
        self.assertEqual(len(self.kept("mise run check")), 8)
        self.t.bash("mise run check", "ok\n")
        self.t.bash("mise run check", "ok\n")
        records = self.kept("mise run check")
        self.assertEqual(len(records), 9)
        self.assertEqual(records[-1][2:], [True, False])

    def test_c12_exit_0_credits_only_segments_that_must_have_run(self) -> None:
        """Pass-1 finding 12: `true || printf S` exits 0 without running
        printf. Since epoch-3 survivors 1 and 2, only an all-`&&` chain
        credits, every segment of it; a `;` or `|` chain credits nothing."""
        for chained in ("true || printf SENTINEL", "(true || printf SENTINEL)", "git log || printf SENTINEL",
                        "false; mise run check", "git log | mise run check"):
            with self.subTest(command=chained):
                self.setUp()
                self.t.bash(chained, "\n")
                self.body("## Sweep\n\n1. TC1 the check holds.\n   Ran: `mise run check`\n")
                self.assertEqual(self.check(self.SWEEP)[2].claims, ["TC1"])
        self.setUp()
        self.t.bash("cd x && mise run check && wc -l out.txt", "\n")
        self.body("## Sweep\n\n1. TC1 the check holds.\n   Ran: `mise run check`\n")
        self.assertEqual(self.check(self.SWEEP)[:2], ("allowed-provenance", None))
        self.setUp()
        self.t.bash("false; printf SENTINEL", "\n")
        self.body("## Sweep\n\n1. TC1 the check holds.\n   Ran: `false`\n")
        self.assertEqual(self.check(self.SWEEP)[2].claims, ["TC1"])

    def test_c9_a_poison_line_is_skipped_and_the_offset_advances(self) -> None:
        """Pass-1 finding 9: a tool_use line nested past the decoder's limit
        raises RecursionError; it is skipped like any undecodable line, so a
        value observed after it still verifies."""
        nest = "[" * 20000 + "]" * 20000
        with self.t.path.open("a", encoding="utf-8") as fh:
            fh.write('{"type":"assistant","message":{"id":"msg_deep","content":[{"type":"tool_use",'
                     '"id":"toolu_deep","name":"mcp__x__w","input":{"data":' + nest + '}}]}}\n')
        self.body(f"Merged at {SHA}.\n")
        self.post(POST)
        self.t.bash("git rev-parse HEAD", SHA + "\n")
        self.post(POST)
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched"), ("allowed-provenance", None)])

    def test_c_label_cap_applies_to_tool_output_never_to_operator_text(self) -> None:
        pad = "x " * (P.LABEL_SCAN_MAX // 2)
        self.body("Found (mechanism Q).\n")
        self.t.prompt(pad + "see mechanism Q")
        self.assertEqual(self.check(POST)[:2], ("allowed-provenance", None))
        self.setUp()
        self.body("Found (mechanism Q).\n")
        self.assertTrue(P.record_prompt({"session_id": SESSION, "prompt_id": "p-9",
                                         "prompt": pad + "see mechanism Q"}))
        self.assertEqual(self.check(POST)[:2], ("allowed-provenance", None))
        self.setUp()
        self.body("Found (mechanism Q).\n")
        self.t.bash("gh issue view 5 --json body --jq .body", pad + "see mechanism Q\n")
        self.assertEqual(self.check(POST)[:2], (WOULD, "unmatched"))


# --------------------------------------------------------------------------
# Step 9: the prompt record.

class PromptRecord(Case):
    def payload(self, prompt: str) -> dict:
        return {"hook_event_name": "UserPromptSubmit", "session_id": SESSION, "prompt_id": "p-1",
                "prompt": prompt, "transcript_path": str(self.t.path), "cwd": str(self.cwd)}

    def test_a_typed_prompt_is_evidence_before_its_record_is_written(self) -> None:
        self.assertTrue(P.record_prompt(self.payload(f"use {SHA}")))
        self.body(f"at {SHA}\n")
        self.assertEqual(self.check(POST)[0], "allowed-provenance")

    def test_an_enveloped_prompt_is_never_recorded(self) -> None:
        """Each prompt has its proof, so only the envelope, then only the
        entrypoint, can keep it out (harmonic-forge#2133)."""
        enveloped, typed = f"<task-notification>{SHA}</task-notification>", f"use {SHA}"
        with _session(enveloped.encode()):
            self.assertFalse(P.record_prompt(self.payload(enveloped)))
        with _session(typed.encode(), entrypoint="sdk-cli"):
            self.assertFalse(P.record_prompt(self.payload(typed)))
        self.body(f"at {SHA}\n")
        self.assertEqual(self.check(POST)[:2], (WOULD, "unmatched"))

    def test_the_hook_never_blocks_and_prints_nothing(self) -> None:
        hook = FORGE / "tools" / "hooks" / "provenance_prompt.py"
        for stdin in (json.dumps(self.payload(f"use {SHA}")), "not json", "[]"):
            done = subprocess.run([sys.executable, str(hook)], input=stdin, capture_output=True, text=True,
                                  env={**os.environ, "CLAUDE_CODE_ENTRYPOINT": "cli"}, timeout=30, check=False)
            self.assertEqual((done.returncode, done.stdout), (0, ""))

    def test_kc26_the_hook_records_the_prompt(self) -> None:
        """Pass-1 finding 26 (A37): the hook itself writes the digests, so a
        no-op hook fails here."""
        hook = FORGE / "tools" / "hooks" / "provenance_prompt.py"
        done = subprocess.run([sys.executable, str(hook)], input=json.dumps(self.payload(f"use {SHA}")),
                              capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual((done.returncode, done.stdout), (0, ""))
        self.body(f"at {SHA}\n")
        self.assertEqual(self.check(POST)[:2], ("allowed-provenance", None))


# --------------------------------------------------------------------------
# The layer set (step 8).

class LayerSet(unittest.TestCase):
    def test_the_layer_set_names_this_module_and_its_bars(self) -> None:
        layers = json.loads((HERE / "layersets" / "registry-v1.json").read_text())["layers"]
        layer = next(lay for lay in layers if lay["name"] == "provenance")
        self.assertEqual(layer["module"], "../provenance.py")
        self.assertEqual(layer["bar"]["sample_max_refusals"], 0)
        # The posts bar and its join moved to the follow-up (amendment item 6).
        self.assertNotIn("posts_max_refusals", layer["bar"])
        self.assertFalse(hasattr(P, "refuses_post"))
        self.assertNotIn("*|provenance", layer["claims"])
        self.assertNotIn("preclose_check|provenance", layer["claims"])
        self.assertEqual(len(layer["bar"]["replay"]["tools"]), 10)

    def test_the_replay_harness_loads_every_registry_v1_layer_module(self) -> None:
        """Pass-2 survivor 15: `score()` loads each layer through
        `load_module`; this module's dataclasses under future annotations
        need it registered in `sys.modules` before exec."""
        import replay_harness  # noqa: PLC0415
        parsed = replay_harness.load_layer_set(HERE / "layersets" / "registry-v1.json")
        modules = [layer["module"] for layer in parsed["layers"] if layer["module"] is not None]
        self.assertIn("provenance.py", [Path(m).name for m in modules])
        for path in modules:
            with self.subTest(module=Path(path).name):
                self.assertTrue(callable(replay_harness.load_module(path).refuses))

    def test_the_handler_is_wired_alike_in_settings_and_the_lane_hookset(self) -> None:
        """Pitch change 2: one PostToolUse and one PostToolUseFailure Bash
        entry for the handler in each file, the same entry but for the forge
        root, so lane sessions outside forge stay measured."""
        def entries(path: Path, root: str) -> list:
            hooks = json.loads(path.read_text(encoding="utf-8"))["hooks"]
            return [(event, block["matcher"], json.dumps({**h, "command": h["command"].replace(root, "<root>")},
                                                          sort_keys=True))
                    for event in ("PostToolUse", "PostToolUseFailure") for block in hooks.get(event, [])
                    for h in block["hooks"] if "tools/hooks/record_provenance.py" in h["command"]]
        settings = entries(FORGE / ".claude" / "settings.json", "${HOME}/harmonic-forge")
        lane = entries(FORGE / "tools" / "lane" / "lane_hooks.json", "@FORGE_ROOT@")
        self.assertEqual([(e, m) for e, m, _h in settings], [("PostToolUse", "Bash"), ("PostToolUseFailure", "Bash")])
        self.assertEqual(settings, lane)


class GateModuleText(Case):
    def test_the_gate_carries_no_step_and_keeps_its_receipt_decision(self) -> None:
        """Decision 26: gate.py is back to main's, with no provenance seam.
        Pass-1 finding 13: the receipt decision is pinned by what it decides,
        so an early return before it fails here (kill check 14)."""
        text = (HERE / "gate.py").read_text(encoding="utf-8")
        for name in ("provenance", "_ROWS_LOGGED", "_log_provenance", "PROVENANCE_DEADLINE_S", "transcript_path"):
            self.assertNotIn(name, text)
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        (repo / "checks.json").write_text("[]\n")
        payload = {"tool_name": "Bash", "tool_input": {"command": FORCE_CMD}, "session_id": SESSION,
                   "cwd": str(repo), "tool_use_id": "t-13"}
        for command in (FORCE_CMD, "python3 tools/gh/repo_hygiene.py --prune-worktrees"):
            with self.subTest(command=command):
                reason = gate.decide({**payload, "tool_input": {"command": command}})
                self.assertIn("real run with no live precheck receipt", reason)
                self.assertEqual(self.rows()[-1]["outcome"], "refused")


# --------------------------------------------------------------------------
# Epoch 3 pass 1 survivors, patched under the handoff amendment
# (issuecomment-7625688335): one test per Patches row, on its kill-check input.

class _Parsed(Exception):
    """Raised right after a publisher's parse_args returned: nothing posts."""


class Epoch3Survivors(Case):
    SWEEP = "python3 tools/gh/l1_post.py --issue 1293 --kind sweep --sha HEAD --file body.md"

    def payload(self, command: str, tuid: str | None) -> dict:
        payload = {"tool_name": "Bash", "hook_event_name": "PostToolUse", "tool_input": {"command": command},
                   "session_id": SESSION, "cwd": str(self.cwd), "transcript_path": str(self.t.path)}
        return {**payload, "tool_use_id": tuid} if tuid else payload

    def test_s1_s2_exit_0_credits_only_and_chains_and_redirections(self) -> None:
        """Rows 1, 2: each of these exits 0 without proving its command ran,
        so a claim citing it is unbacked; a redirected run still credits."""
        for command in ("false | true", "trap 'exit 0' EXIT && false", "bash -c 'false; true'", "! false",
                        "if false; then printf X; fi"):
            with self.subTest(command=command):
                self.setUp()
                self.t.bash(command, "\n")
                self.body(f"## Sweep\n\n1. TC1 the check holds.\n   Ran: `{command}`\n")
                self.assertEqual(self.check(self.SWEEP)[2].claims, ["TC1"])
                self.assertFalse(P.creditable(command))
        self.setUp()
        command = "python3 -m pytest -q t.py > out.txt 2>&1"
        self.t.bash(command, "\n")
        self.body(f"## Sweep\n\n1. TC1 the check holds.\n   Ran: `{command}`\n")
        self.assertEqual(self.check(self.SWEEP)[:2], ("allowed-provenance", None))

    def test_s1_s2_each_guard_holds_on_an_input_no_sibling_guard_catches(self) -> None:
        """Pass-2 survivors 8, 9: `! mise run check` reaches only the reserved
        word rule (no builtin, no operator), and `bash -c '... || ...'` only
        the recursive check of `-c` text. A `Ran:` naming the check stays
        unbacked for each."""
        for command in ("! mise run check", "bash -c 'mise run lint || mise run check'"):
            with self.subTest(command=command):
                self.setUp()
                self.assertFalse(P.creditable(command))
                self.t.bash(command, "\n")
                self.body("## Sweep\n\n1. TC1 the check holds.\n   Ran: `mise run check`\n")
                self.assertEqual(self.check(self.SWEEP)[2].claims, ["TC1"])

    def test_s3_a_publisher_never_reads_an_abbreviated_kind(self) -> None:
        """Row 3: `--ki sweep` and `--kin=sweep` never parse as `--kind`, so
        the publisher refuses them before posting anything."""
        import argparse  # noqa: PLC0415
        import l1_post  # noqa: PLC0415
        import l2_post  # noqa: PLC0415
        import post_lane_discussion  # noqa: PLC0415
        original = argparse.ArgumentParser.parse_args

        def parse_then_stop(parser, args=None, namespace=None):  # noqa: ANN001, ANN202
            original(parser, args, namespace)
            raise _Parsed

        common = {"l1_post": ["--issue", "1293", "--sha", "HEAD", "--branch", "b", "--file", "body.md"],
                  "l2_post": ["post", "--repo", "o/r", "--issue", "1293", "--narrative-file", "body.md"],
                  "post_lane_discussion": ["--issue", "1293", "--file", "body.md"]}
        kinds = {"l1_post": "sweep", "l2_post": "completion", "post_lane_discussion": "gate-result"}
        for module in (l1_post, l2_post, post_lane_discussion):
            name = module.__name__
            for flag in (["--ki", kinds[name]], [f"--kin={kinds[name]}"]):
                with self.subTest(publisher=name, flag=flag):
                    argv = [f"{name}.py", *common[name], *flag]
                    with mock.patch.object(sys, "argv", argv), \
                            mock.patch.object(argparse.ArgumentParser, "parse_args", parse_then_stop), \
                            mock.patch("sys.stderr"), self.assertRaises(SystemExit) as raised:
                        module.main()
                    self.assertEqual(raised.exception.code, 2)

    def test_s4_carried_forward_needs_a_url_or_comment_id(self) -> None:
        """Row 4: `carried forward, not re-run: earlier` names no link."""
        self.body("## Sweep\n\n1. TC1 — carried forward, not re-run: earlier\n")
        self.assertEqual(self.check(self.SWEEP)[2].claims, ["TC1"])
        self.body(f"## Sweep\n\n1. TC1 — carried forward, not re-run: issuecomment-{COMMENT}\n")
        self.t.bash(f"gh api repos/o/r/issues/comments/{COMMENT}", "{}\n")
        self.assertEqual(self.check(self.SWEEP)[0], "allowed-provenance")

    def test_s5_a_body_at_body_max_with_25000_hex_tokens_finishes_under_the_deadline(self) -> None:
        """Row 5: set-based dedup, values extracted once."""
        tokens = " ".join(f"a{i:011d}" for i in range(25_000))
        text = tokens + "\n"
        text += " " * (P.BODY_MAX - len(text.encode()))
        self.assertEqual(len(text.encode()), P.BODY_MAX)
        self.body(text)
        start = time.monotonic()
        self.post(POST)
        self.assertLess(time.monotonic() - start, rp.PROVENANCE_DEADLINE_S)
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])
        self.assertEqual(len(P.read_shadow(SESSION)[-1]["values"]), 25_000)

    def test_s6_an_index_one_byte_over_the_cap_is_never_loaded_or_saved(self) -> None:
        """Row 6: stat before `_load`; over the cap, an `index` would-refuse
        row, and neither the load nor the save."""
        directory = P.index_dir(SESSION)
        directory.mkdir(parents=True)
        junk = b"x" * 1001
        (directory / "index.json").write_bytes(junk)
        self.body(f"Merged at {SHA}.\n")
        with mock.patch.object(P, "INDEX_MAX", 1000):
            self.post(POST)
        self.assertEqual(self.outcomes(), [(WOULD, "index")])
        self.assertEqual((directory / "index.json").read_bytes(), junk)
        self.assertEqual(sorted(p.name for p in directory.glob(".index-*")), [])

    def test_s7_s8_one_ae_and_sweep_call_delivered_twice_writes_exactly_two_rows(self) -> None:
        """Rows 7, 8: one row per publish keyed (session, tool_use_id,
        ordinal); a repeated delivery writes nothing new."""
        self.body("plain ae\n", "ae.md")
        self.body("plain sweep\n", "sweep.md")
        command = ("python3 tools/gh/l1_post.py --issue 1293 --kind ae-and-sweep --sha HEAD "
                   "--ae-file ae.md --sweep-file sweep.md")
        payload = self.payload(command, self.t.pending(command))
        rp.record(payload)
        self.assertEqual(self.outcomes(), [("allowed-provenance", None)] * 2)
        rp.record(payload)
        self.assertEqual(self.outcomes(), [("allowed-provenance", None)] * 2)
        two = "gh pr create --title T --body x && gh pr edit 5 --body y"
        rp.record(self.payload(two, self.t.pending(two)))
        self.assertEqual(self.outcomes()[2:], [(WOULD, "body-unreadable")] * 2)

    def test_q7_a_classification_past_the_budget_leaves_one_deadline_row(self) -> None:
        """Row Q7: the hook as it runs, with `_load` stubbed slow and the
        watchdog at 1 s: one `deadline` row, exit 0, empty stdout."""
        self.body(f"Merged at {SHA}.\n")
        payload = self.payload(POST, self.t.pending(POST))
        driver = ("import sys, time\n"
                  f"sys.path[:0] = [{str(FORGE / 'tools' / 'hooks')!r}, {str(HERE)!r}]\n"
                  "import provenance, record_provenance\n"
                  "record_provenance.WATCHDOG_S = 1.0\n"
                  "provenance._load = lambda directory: time.sleep(20)\n"
                  "record_provenance.main()\n")
        done = subprocess.run([sys.executable, "-c", driver], input=json.dumps(payload), capture_output=True,
                              text=True, timeout=15, check=False)
        self.assertEqual((done.returncode, done.stdout), (0, ""))
        self.assertEqual(self.outcomes(), [(WOULD, "deadline")])

    def test_s11_a_ran_line_matches_its_whole_command_and_ansi_is_stripped(self) -> None:
        """Row 11: `Ran: a && b` with only `a` in history is unbacked, and an
        ANSI-wrapped TC label is still a claim."""
        self.t.bash("mise run check", "ok\n")
        self.body("## Sweep\n\n1. TC1 the check holds.\n   Ran: `mise run check && mise run lint`\n")
        self.assertEqual(self.check(self.SWEEP)[2].claims, ["TC1"])
        self.body("## Sweep\n\n\x1b[1m1. TC1\x1b[0m the check holds.\n")
        outcome, reason, refusal = self.check(self.SWEEP)
        self.assertEqual((outcome, reason, refusal.claims), (WOULD, "unmatched", ["TC1"]))

    def test_s12_a_publish_with_no_tool_use_id_records_a_fault(self) -> None:
        """Row 12: the publish's echo already sits in the transcript, and the
        payload carries no tool_use_id: a `fault` row, never a self-verify."""
        self.body(f"Merged at {SHA}.\n")
        tuid = self.t.pending(POST)
        self.t.result(tuid, f"posted: Merged at {SHA}.\n")
        rp.record(self.payload(POST, None))
        self.assertEqual(self.outcomes(), [(WOULD, "fault")])


class Epoch3Pass2Survivors(Case):
    """The sticky-wicket PATCH rows 1, 4, 5 and 6 of epoch 3 pass 2."""

    SWEEP = "python3 tools/gh/l1_post.py --issue 1293 --kind sweep --sha HEAD --file body.md"

    def test_p2s1_every_case_line_l1_post_accepts_is_a_claim(self) -> None:
        """Row 1: the claim recognizer is l1_post's own case-line grammar."""
        import l1_post  # noqa: PLC0415
        for entry, label in (("1. TC1 — ready", "TC1"), ("- TC1 — ready", "TC1"), ("* TC1: ready", "TC1"),
                             ("1. **TC1** — ready", "TC1"), ("1. TC7b — ready", "TC7b"), ("TC1 — ready", "TC1")):
            with self.subTest(entry=entry):
                self.setUp()
                text = f"## Gate-readiness sweep\n\n{entry}\n   evidence: tests green\n"
                self.assertTrue(l1_post.SWEEP_TC_ENTRY_SUFFIXED.search(text))
                self.body(text)
                outcome, reason, refusal = self.check(self.SWEEP)
                self.assertEqual((outcome, reason, refusal.claims), (WOULD, "unmatched", [label]))

    def test_p2s4_l2_post_lead_flags_are_body(self) -> None:
        """Row 4: `--status`, `--change` and `--next` are published, so their
        values are checked."""
        self.body("Implemented the change.\n")
        command = ("python3 tools/gh/l2_post.py post --kind completion --repo o/r --issue 1293 "
                   f"--narrative-file body.md --status 'done at {SHA}' --change x --next 'see issuecomment-{COMMENT}'")
        outcome, reason, refusal = self.check(command)
        self.assertEqual((outcome, reason), (WOULD, "unmatched"))
        self.assertEqual({v.kind for v in refusal.values}, {"sha", "comment"})

    def test_p2s5_short_body_file_flag_outside_gh_api_reads_the_file(self) -> None:
        """Row 5: `-F body.md` on `gh pr create` is `--body-file`; on `gh api`
        a no-`=` `-F` stays a field and names no file."""
        self.body(f"Merged at {SHA}.\n")
        for command in ("gh pr create --title T -F body.md", "gh issue comment 5 -F body.md",
                        "gh pr create --title T --body-file body.md"):
            with self.subTest(command=command):
                self.assertEqual(self.check(command)[:2], (WOULD, "unmatched"))
        self.assertEqual(self.check("gh api repos/o/r/issues/5/comments -F body.md")[:2],
                         ("allowed-provenance", None))

    def test_pv1_short_body_file_name_with_equals_reads_the_file(self) -> None:
        """Post-verdict P1: outside `gh api`, `-F notes=draft.md` is a path,
        not a `key=value` field, so the file is read and checked."""
        self.body(f"Merged at {SHA}.\n", name="notes=draft.md")
        self.assertEqual(self.check("gh issue comment 5 -F notes=draft.md")[:2], (WOULD, "unmatched"))

    def test_pv2_sweep_claims_follow_the_publishers_case_reader(self) -> None:
        """Post-verdict P2: a Tier P sweep's `P<n>` entries are claims, and a
        TC-prefixed line outside the case section is not."""
        tier_p = "## Gate-readiness sweep\n\nWrite tier: P\n\n### Test cases\n\n1. P1 — ready\n"
        self.assertEqual([label for label, _ in P.claims(tier_p, "sweep", "l1_post.py")], ["TC1"])
        prose = ("## Gate-readiness sweep\n\nTC99 is discussed here.\n\nWrite tier: R\n\n"
                 "### Test cases\n\n- TC1 — ready: x\n")
        self.assertEqual([label for label, _ in P.claims(prose, "sweep", "l1_post.py")], ["TC1"])

    def test_pv3_the_prune_runs_after_the_watchdog_state_is_armed(self) -> None:
        """Post-verdict P3: a watchdog firing during the index prune finds the
        state armed, so its deadline row is written."""
        seen: list = []
        state: dict = {}
        payload = {"tool_name": "Bash", "hook_event_name": "PostToolUse", "tool_use_id": "t1",
                   "session_id": "s1", "tool_input": {"command": "gh issue comment 5 --body review"}}
        with mock.patch.object(P, "prune_indexes", side_effect=lambda: seen.append(bool(state.get("armed")))), \
                mock.patch.object(P, "decide", return_value=(None, None, None)), \
                mock.patch.object(rp, "_write"):
            rp.record(payload, state=state)
        self.assertEqual(seen, [True])

    def test_p2s6_a_repeated_delivery_appends_no_second_shadow_record(self) -> None:
        """Row 6: the shadow record runs only when ordinal 0's row was new."""
        self.body(f"Merged at {SHA}.\n")
        tuid = self.t.pending(POST)
        payload = {"tool_name": "Bash", "hook_event_name": "PostToolUse", "tool_input": {"command": POST},
                   "session_id": SESSION, "cwd": str(self.cwd), "transcript_path": str(self.t.path),
                   "tool_use_id": tuid}
        rp.record(payload)
        rp.record(payload)
        self.assertEqual(self.outcomes(), [(WOULD, "unmatched")])
        self.assertEqual(len(P.read_shadow(SESSION)), 1)


# --------------------------------------------------------------------------
# Operator ruling Q19: the handler prunes per-session indexes older than
# CALL_TTL, never a shadow.jsonl, and a session resumed past the TTL rebuilds.

class IndexPrune(Case):
    def aged(self) -> float:
        return time.time() - decision_row.CALL_TTL - 60

    def test_only_the_stale_index_json_is_deleted_and_every_shadow_stays(self) -> None:
        stale, fresh = P.index_dir("sess-stale"), P.index_dir("sess-fresh")
        for directory in (stale, fresh):
            directory.mkdir(parents=True)
            (directory / "index.json").write_text("{}")
            (directory / P.SHADOW_FILE).write_text("{}\n")
            os.utime(directory / P.SHADOW_FILE, (self.aged(), self.aged()))
        os.utime(stale / "index.json", (self.aged(), self.aged()))
        self.post("git status")
        self.assertFalse((stale / "index.json").exists())
        self.assertTrue((fresh / "index.json").exists())
        self.assertTrue((stale / P.SHADOW_FILE).exists())
        self.assertTrue((fresh / P.SHADOW_FILE).exists())

    def test_a_session_resumed_past_the_ttl_rebuilds_and_records_an_index_row(self) -> None:
        """The build runs with a deadline already passed (a whole-handler
        deadline would stop at `shadow_check`'s own check, before any build):
        a kept index needs only the new lines and finishes; a pruned one
        restarts at offset 0 over ~600 lines and warms."""
        real = P.build_index

        def expired(sid: str, transcript_path: str, agent_id: str | None, deadline: float | None) -> dict:
            return real(sid, transcript_path, agent_id, time.monotonic() - 1.0)
        for i in range(299):
            self.t.bash(f"git log --skip={i} -1", f"{i:040x}\n")
        self.t.bash("git rev-parse HEAD", SHA + "\n")
        self.body(f"Merged at {SHA}.\n")
        self.post(POST)
        self.assertEqual(self.outcomes(), [("allowed-provenance", None)])
        index = P.index_dir(SESSION) / "index.json"
        os.utime(index, (self.aged(), self.aged()))
        with mock.patch.object(P, "build_index", side_effect=expired):
            self.post(POST)
        self.assertEqual(self.outcomes()[-1], (WOULD, "index"))
        self.assertTrue(index.exists())
        self.post(POST)
        self.assertEqual(self.outcomes()[-1], ("allowed-provenance", None))


if __name__ == "__main__":
    unittest.main()
