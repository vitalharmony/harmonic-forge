#!/usr/bin/env python3
"""harmonic-forge#2183: the three posting tools print one JSON line per outcome.

Every case runs a tool's own `main` under `post_result.run`, or its real entry point
in a subprocess, against a fake `gh` first on PATH. Nothing reaches GitHub."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _dry_run_failures
import l1_post as L
import l2_post as L2
import post_lane_discussion as pld
import post_result

REPO, ISSUE, SHA = "vitalharmony/harmonic-forge", 2183, "a" * 40
KEYS = ["result", "tool", "repo", "issue", "kind", "comment_id", "url", "body_sha256", "exit", "reason"]
TOOLS = ("l1-post", "lane-comment", "l2-post")
SCRIPT = {"l1-post": "l1_post.py", "lane-comment": "post_lane_discussion.py", "l2-post": "l2_post.py"}
ENTRY = {"l1-post": lambda: _dry_run_failures.run(L.main, L.resolve_repo),
         "lane-comment": lambda: pld.main(), "l2-post": lambda: L2.main()}
KIND = {"l1-post": "rework", "lane-comment": "discussion", "l2-post": "plan"}
R4L3 = ("## Ready for Lane 3 — F2183\n\n**Target:** the result line\n"
        "**Verified:** every case\n**Next:** Lane 3 to spec the gate\n")
REWORK = ("## Rework — F2183\n\n**Finding:** the branch needs a rebase onto main\n"
          "**Next:** Lane 2 to rebase the branch\n")
AE = ("## AE — F2183\n\n**Authorized:** the approved Lane 3 spec at this SHA\n"
      "**External calls authorized:** none\n**Next:** Lane 3 to run the gate\n")
SWEEP = "## Gate-readiness sweep — F2183\n\n**Next:** Lane 3 to run the gate\n"

#: Accepts a comment and serves it back. FAKE_GH: `ok`; `mismatch` serves another body;
#: `create-fails` rejects the create call; `sweep-fails` rejects only the sweep's.
FAKE_GH = '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args, root, mode = sys.argv[1:], Path(os.environ["FAKE_GH_DIR"]), os.environ["FAKE_GH"]
path = next((a for a in args if a.startswith("repos/")), "")
body = next((a[5:] for a in args if a.startswith("body=")), None)
if body is None:
    text = (root / path.rsplit("/", 1)[1]).read_bytes().decode()
    text = "another body" if mode == "mismatch" else text
    print(text if "--jq" in args else json.dumps({"body": text}))
    sys.exit(0)
if body.startswith("@"):
    body = Path(body[1:]).read_bytes().decode()
if mode == "create-fails" or (mode == "sweep-fails" and "kind=sweep" in body):
    sys.exit("gh: Validation Failed (HTTP 422)")
number = 1 + len([p for p in root.iterdir() if p.name.isdigit()])
(root / str(number)).write_bytes(body.encode())
print(json.dumps({"id": number, "user": {"login": "x"}, "created_at": "t", "updated_at": "t",
                  "body": body,
                  "html_url": f"https://github.com/{path[6:].replace('/comments', '')}#issuecomment-{number}"}))
'''


def result_lines(out: str) -> list[dict]:
    return [json.loads(line) for line in out.splitlines() if line.startswith('{"result":')]


class Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for name in ("bin", "gh", "home"):
            (self.dir / name).mkdir()
        gh = self.dir / "bin" / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        env = mock.patch.dict(os.environ, {
            "PATH": f"{self.dir / 'bin'}:{os.environ['PATH']}", "HOME": str(self.dir / "home"),
            "FAKE_GH_DIR": str(self.dir / "gh"), "FAKE_GH": "ok", "LANE": "1",
            "HARMONIC_FORGE_TESTING": "1", "PREFLIGHT_RECEIPT_DIR": str(self.dir / "store"),
            "PRECHECK_GATE_DIR": str(self.dir / "store"), "CLAUDE_CODE_SESSION_ID": "sess-2183"})
        env.start()
        self.addCleanup(env.stop)
        for name in ("MISE_TASK_NAME", "HF_CALLER_CWD", "L1_POST_ENTRY", "GH_CONFIG_DIR"):
            os.environ.pop(name, None)
        self.locked = False

    def file(self, name: str, text: str) -> str:
        (self.dir / name).write_text(text, encoding="utf-8")
        return str(self.dir / name)

    def received(self, number: int) -> str:
        """The digest of the body the fake `gh` was sent."""
        return hashlib.sha256((self.dir / "gh" / str(number)).read_bytes()).hexdigest()

    def argv(self, tool: str, *extra: str) -> list[str]:
        common = ["--repo", REPO, "--issue", str(ISSUE)]
        if tool == "l1-post":
            return [*common, "--kind", "rework", "--rework-kind", "correction", "--sha", SHA,
                    "--branch", "x", "--file", self.file("b.md", REWORK), *extra]
        if tool == "lane-comment":
            return [*common, "--file", self.file("b.md", "a plain comment\n"), *extra]
        return ["post", *common, "--kind", "plan", "--status", "s", "--change", "c", "--next", "n",
                "--narrative-file", self.file("b.md", "the plan\n"), *extra]

    def pair_argv(self) -> list[str]:
        return ["--repo", REPO, "--issue", str(ISSUE), "--kind", "ae-and-sweep", "--sha", SHA,
                "--branch", "x", "--ae-file", self.file("ae.md", AE),
                "--sweep-file", self.file("sweep.md", SWEEP), "--spec-comment", "1"]

    def patches(self, tool: str) -> list:
        """Only what reads the world around the post. The post itself is the tool's own."""
        off = mock.patch.object
        if tool == "l2-post":
            return [off(L2, "apply_project_identity"), off(L2, "is_locked", lambda issue: self.locked),
                    off(L2, "lock_path", lambda issue: self.dir / "LOCKED.json"),
                    off(L2.candidate_store, "record_candidate"), off(L2.tasklist_owed, "record_post"),
                    off(L2.afk_toggle, "record_lane_action"), off(L2, "_record_attrib")]
        if tool == "lane-comment":
            return [off(pld, "apply_project_identity"), off(pld, "resolve_repo", lambda repo: repo),
                    off(pld, "require_green_ci", return_value=False), off(pld, "require_round_approval"),
                    off(pld, "require_amendment_pitch", return_value=False),
                    off(pld._preflight, "require", return_value=None),
                    off(pld, "_afk_toggle"), off(pld, "candidate_store")]

        def post_kind(repo, issue, kind, body, *args, **kwargs):
            return L.comment_body(repo, issue, f"{body}\n<!-- l1-post v1; kind={kind}; -->")
        return [off(L, "apply_project_identity"), off(L, "resolve_repo", lambda repo: repo),
                off(L, "resolve_sha", lambda sha: sha), off(L, "post_kind", post_kind),
                off(L._preflight, "require", return_value=None), off(L, "issue_labels", return_value=set()),
                off(L, "_publish_checks", return_value=[]), off(L, "record_queue_candidate"),
                *(off(L, name) for name in (
                    "validate_sticky_wicket", "validate_milestone_current", "validate_correction_amendment",
                    "validate_ae", "validate_grant_ae", "validate_merged_readonly_ae", "validate_auto_ae",
                    "validate_sweep", "validate_sweep_script_reads", "validate_lane3_env",
                    "validate_ae_by_name", "validate_ae_external_calls", "validate_lead")),
                *(off(L, name) for name in ("spec_live_ids", "spec_is_tier_p", "sweep_external_calls")),
                off(L, "_spec_body", return_value=""), off(L, "grant_on_main", return_value=False),
                off(L, "merged_readonly_ae", return_value=False)]

    def call(self, tool: str, argv: list[str], *extra, gh: str = "ok"):
        """(exit code, result lines, stdout, stderr) of the tool's entry point."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            for patch in (mock.patch.object(sys, "argv", [str(HERE / SCRIPT[tool]), *argv]),
                          mock.patch.dict(os.environ, {"FAKE_GH": gh}), *self.patches(tool), *extra,
                          contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
                stack.enter_context(patch)
            try:
                code = post_result.run(tool, ENTRY[tool]) or 0
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, result_lines(out.getvalue()), out.getvalue(), err.getvalue()

    def spawn(self, tool: str, argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        kwargs.setdefault("stdout", subprocess.PIPE)
        return subprocess.run([sys.executable, str(HERE / SCRIPT[tool]), *argv], text=True,
                              stderr=subprocess.PIPE, **kwargs)


class SameShape(Case):
    def test_a_post_prints_one_posted_line_with_the_same_keys(self) -> None:
        for number, tool in enumerate(TOOLS, 1):
            with self.subTest(tool=tool):
                code, lines, out, err = self.call(tool, self.argv(tool))
                self.assertEqual((code, len(lines)), (0, 1), out + err)
                self.assertEqual(list(lines[0]), KEYS)
                self.assertEqual(lines[0], {
                    "result": "posted", "tool": tool, "repo": REPO, "issue": ISSUE, "kind": KIND[tool],
                    "comment_id": number,
                    "url": f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-{number}",
                    "body_sha256": self.received(number), "exit": 0, "reason": None})
                self.assertTrue(out.splitlines()[-1].startswith('{"result":'))

    def test_a_refusal_before_the_post(self) -> None:
        """The exit codes are main's: 1 with a message, 2 for a locked issue."""
        long = SystemExit("[tool] refused: " + "x" * 400)
        for tool, target, code in (("l1-post", mock.patch.object(L, "validate_lead", side_effect=long), 1),
                                   ("lane-comment", mock.patch.object(pld, "validate_lead", side_effect=long), 1),
                                   ("l2-post", mock.patch.object(L2, "load_receipts", side_effect=long), 1),
                                   ("l2-post", contextlib.nullcontext(), 2)):
            with self.subTest(tool=tool, code=code):
                self.locked = code == 2
                got, lines, _out, err = self.call(tool, self.argv(tool), target)
                self.assertEqual((got, len(lines)), (code, 1), err)
                self.assertEqual(list(lines[0]), KEYS)
                self.assertEqual((lines[0]["result"], lines[0]["exit"]), ("refused", code))
                self.assertEqual([lines[0][k] for k in ("repo", "issue", "kind")], [REPO, ISSUE, KIND[tool]])
                self.assertEqual([lines[0][k] for k in ("comment_id", "url", "body_sha256")], [None] * 3)
                self.assertLessEqual(len(lines[0]["reason"]), 300)
                if code == 2:
                    self.assertIn(f"issue {ISSUE} is locked", err)
                    self.assertTrue(lines[0]["reason"].startswith(f"issue {ISSUE} is locked"))
                else:
                    self.assertIn("refused: xxx", lines[0]["reason"])
        self.assertEqual(list((self.dir / "gh").iterdir()), [])

    def test_a_clean_dry_run(self) -> None:
        for tool in ("l1-post", "lane-comment"):
            with self.subTest(tool=tool):
                code, lines, out, err = self.call(tool, self.argv(tool, "--dry-run"))
                self.assertEqual((code, len(lines)), (0, 1), out + err)
                self.assertEqual(list(lines[0]), KEYS)
                self.assertEqual(lines[0], {**dict.fromkeys(KEYS), "result": "dry-run-clean", "tool": tool,
                                            "repo": REPO, "issue": ISSUE, "kind": KIND[tool], "exit": 0})
        self.assertEqual(list((self.dir / "gh").iterdir()), [])

    def test_a_started_post_that_is_not_confirmed(self) -> None:
        for tool in TOOLS:
            for gh in ("mismatch", "create-fails"):
                with self.subTest(tool=tool, gh=gh):
                    code, lines, _out, err = self.call(tool, self.argv(tool), gh=gh)
                    self.assertEqual((code, len(lines)), (1, 1), err)
                    self.assertEqual(list(lines[0]), KEYS)
                    self.assertEqual((lines[0]["result"], lines[0]["exit"]), ("unconfirmed", 1))
                    self.assertTrue(lines[0]["reason"])
                    self.assertIsNone(lines[0]["comment_id"])


class AeAndSweep(Case):
    def test_two_posts_print_two_lines(self) -> None:
        code, lines, _out, err = self.call("l1-post", self.pair_argv())
        self.assertEqual(code, 0, f"{lines}{err}")
        self.assertEqual([(r["result"], r["kind"], r["comment_id"]) for r in lines],
                         [("posted", "ae", 1), ("posted", "sweep", 2)])
        self.assertEqual([r["body_sha256"] for r in lines], [self.received(1), self.received(2)])

    def test_a_sweep_whose_request_fails(self) -> None:
        code, lines, _out, _err = self.call("l1-post", self.pair_argv(), gh="sweep-fails")
        self.assertEqual(code, 1)
        self.assertEqual([(r["result"], r["kind"]) for r in lines], [("posted", "ae"), ("unconfirmed", "sweep")])

    def test_an_error_between_the_two_posts(self) -> None:
        code, lines, _out, _err = self.call(
            "l1-post", self.pair_argv(), mock.patch.object(L, "record_queue_candidate", side_effect=SystemExit(4)))
        self.assertEqual(code, 4)
        self.assertEqual([(r["result"], r["kind"], r["exit"]) for r in lines],
                         [("posted", "ae", 0), ("refused", "sweep", 4)])

    def test_a_refusal_of_both_names_the_pair(self) -> None:
        _code, lines, _out, _err = self.call(
            "l1-post", self.pair_argv(), mock.patch.object(L, "validate_ae", side_effect=SystemExit("no")))
        self.assertEqual([(r["result"], r["kind"]) for r in lines], [("refused", "ae-and-sweep")])


class Failures(Case):
    def test_an_error_after_posted_adds_no_line(self) -> None:
        for tool, target in (("l1-post", mock.patch.object(L, "record_queue_candidate", side_effect=OSError("disk"))),
                             ("lane-comment", mock.patch.object(
                                 pld, "candidate_store", **{"record_candidate.side_effect": OSError("disk")}))):
            with self.subTest(tool=tool):
                raised = []

                def entry(tool=tool, main=ENTRY[tool]):
                    try:
                        return main()
                    except OSError as exc:
                        raised.append(exc)
                        raise
                with mock.patch.dict(ENTRY, {tool: entry}), self.assertRaises(OSError):
                    out = io.StringIO()
                    with mock.patch.object(post_result, "_print_line", side_effect=lambda s: out.write(s + "\n")):
                        self.call(tool, self.argv(tool), target)
                self.assertEqual(len(raised), 1)
                self.assertEqual([r["result"] for r in result_lines(out.getvalue())], ["posted"])

    def test_waiting_for_ci_exits_3(self) -> None:
        def wait(*args, **kwargs):
            L.refuse_carry_forward([L._carry_forward.Refusal("CI is pending", wait=True)])
        code, lines, _out, err = self.call(
            "l1-post", self.argv("l1-post"), mock.patch.object(L, "validate_lead", side_effect=wait))
        self.assertEqual((code, len(lines)), (3, 1), err)
        self.assertEqual((lines[0]["result"], lines[0]["exit"]), ("refused", 3))
        self.assertIn("CI is pending", lines[0]["reason"])

    def test_an_exception_is_reported_and_raised_again(self) -> None:
        for before, result in ((lambda: None, "refused"), (lambda: post_result.sending("b"), "unconfirmed")):
            def main():
                before()
                raise ValueError("boom")
            out = io.StringIO()
            with self.assertRaises(ValueError), contextlib.redirect_stdout(out):
                post_result.run("l1-post", main)
            (line,) = result_lines(out.getvalue())
            self.assertEqual((line["result"], line["exit"], line["reason"]), (result, 1, "ValueError: boom"))

    def test_a_run_starts_clean_and_a_clean_exit_prints_nothing(self) -> None:
        post_result.bind("l1-post", REPO, 1, "ae")
        post_result.sending("an earlier post")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            post_result.run("l2-post", lambda: sys.exit(5))
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            post_result.run("l2-post", lambda: sys.exit(0))
        self.assertIsNone(post_result.run("l2-post", lambda: None))
        (line,) = result_lines(out.getvalue())
        self.assertEqual(line, {**dict.fromkeys(KEYS), "result": "refused", "tool": "l2-post", "exit": 5})

    def test_posted_without_sending_has_a_null_hash(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            post_result.bind("l2-post", REPO, 1, "plan")
            post_result.posted(5, "u")
        self.assertIsNone(result_lines(out.getvalue())[0]["body_sha256"])


class EntryPoints(Case):
    """The scripts as they are really started."""

    def test_an_argument_argparse_rejects(self) -> None:
        for tool in TOOLS:
            with self.subTest(tool=tool):
                argv = self.argv(tool)
                argv[argv.index("--issue") + 1] = "abc"
                proc = self.spawn(tool, argv)
                (line,) = result_lines(proc.stdout)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertEqual(list(line), KEYS)
                self.assertEqual((line["result"], line["tool"], line["exit"]), ("refused", tool, 2))
                self.assertEqual([line[k] for k in ("repo", "issue", "kind")], [None] * 3)
                self.assertIn("invalid int value: 'abc'", line["reason"])
                self.assertNotIn("usage:", line["reason"])
                self.assertIn("usage:", proc.stderr)

    def test_an_unknown_flag(self) -> None:
        for tool, code in (("l1-post", 1), ("lane-comment", 2), ("l2-post", 2)):
            with self.subTest(tool=tool):
                proc = self.spawn(tool, self.argv(tool, "--no-such-flag"))
                (line,) = result_lines(proc.stdout)
                self.assertEqual((proc.returncode, line["exit"], line["result"]), (code, code, "refused"))
                self.assertEqual([line[k] for k in ("repo", "issue", "kind")], [None] * 3)
                self.assertIn("--no-such-flag", line["reason"])
                self.assertIn("--no-such-flag", proc.stderr)

    def test_the_other_l2_actions_print_no_line(self) -> None:
        for action in ("snapshot", "resolve-lock"):
            with self.subTest(action=action):
                proc = self.spawn("l2-post", [action, "--issue", "abc"])
                self.assertEqual((proc.returncode, proc.stdout), (2, ""))

    def test_a_line_that_cannot_be_written_keeps_the_exit_code(self) -> None:
        for tool, code in (("l1-post", 1), ("lane-comment", 2), ("l2-post", 2)):
            with self.subTest(tool=tool), open("/dev/full", "w") as full:
                proc = self.spawn(tool, self.argv(tool, "--no-such-flag"), stdout=full)
                self.assertEqual(proc.returncode, code, proc.stderr)


if __name__ == "__main__":
    unittest.main()
