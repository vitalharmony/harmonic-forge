"""harmonic-forge#918 -- the read-the-gate guard and the `ALLOW EDIT` override,
driven as real hook processes against a real (temp) git repo registered in a
temp manifest. The kill checks: allowing without a receipt, denying in Lane 3,
failing closed on an unresolvable cwd, and ignoring the grant each fail below."""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "lane"))
import ci_plan  # noqa: E402
import require_ci_plan as guard  # noqa: E402
import grant_ci_plan_override as grant  # noqa: E402

GUARD, GRANT = HERE / "require_ci_plan.py", HERE / "grant_ci_plan_override.py"


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.repo = root / "demo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "tooling/918-x")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                 "--allow-empty", "-m", "base")
        (self.repo / "src").mkdir()
        self.manifest = root / "projects.toml"
        self.manifest.write_text(textwrap.dedent(f"""
            [[project]]
            name = "demo"
            prefix = "D"
            path = "{self.repo}"
        """), encoding="utf-8")
        self.receipts = root / "receipts"
        self.outside = root / "elsewhere"
        self.outside.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)

    def env(self, lane):
        env = {k: v for k, v in os.environ.items() if k != "LANE"}
        env.update({"FORGE_PROJECTS_MANIFEST": str(self.manifest),
                    "HARMONIC_FORGE_CI_PLAN_DIR": str(self.receipts),
                    "CLAUDE_CODE_ENTRYPOINT": "cli"})
        if lane is not None:
            env["LANE"] = lane
        return env

    def call(self, payload, lane="2"):
        done = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(payload),
                              env=self.env(lane), capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return (json.loads(done.stdout) if done.stdout.strip() else None), done.stderr

    def edit(self, session="s1", path=None):
        return {"tool_name": "Edit", "session_id": session, "cwd": str(self.repo),
                "tool_input": {"file_path": str(path or self.repo / "src" / "a.py")}}

    def bash(self, command, session="s1"):
        return {"tool_name": "Bash", "session_id": session, "cwd": str(self.repo),
                "tool_input": {"command": command}}

    def receipt(self, session="s1", suffix=".json", repo=None):
        """`.json`: what ci_plan.py writes for a checkout; `.allow`: the grant."""
        self.receipts.mkdir(exist_ok=True)
        if suffix != ".json":
            (self.receipts / f"{session}{suffix}").write_text("{}\n", encoding="utf-8")
            return
        top, branch = ci_plan.checkout_key(Path(repo or self.repo))
        path = self.receipts / f"{session}.json"
        reads = json.loads(path.read_text())["reads"] if path.is_file() else {}
        reads[top] = {"branch": branch, "head": "x", "created": 0}
        path.write_text(json.dumps({"reads": reads}) + "\n", encoding="utf-8")


def denied(result):
    return bool(result and result["hookSpecificOutput"]["permissionDecision"] == "deny")


class GuardTests(Fixture):
    def test_lane2_edit_is_denied_with_the_exact_command(self):
        result, _ = self.call(self.edit())
        self.assertTrue(denied(result))
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("python3 ~/harmonic-forge/tools/lane/ci_plan.py --session s1", reason)
        self.assertIn("ALLOW EDIT", reason)

    def test_a_receipt_allows_it_and_a_new_session_needs_its_own(self):
        self.receipt("s1")
        self.assertFalse(denied(self.call(self.edit("s1"))[0]))
        self.assertTrue(denied(self.call(self.edit("s2"))[0]))

    def test_write_notebook_and_gate_commands_are_gated(self):
        for tool in ("Write", "MultiEdit", "NotebookEdit"):
            payload = self.edit()
            payload["tool_name"] = tool
            self.assertTrue(denied(self.call(payload)[0]), tool)
        for command in ("mise run check", "mise r ci-check", "mise run check-full --fail-fast",
                        "cd backend && mise run check", "mise check",
                        "timeout 1800 mise run check", "GATE_STEP_RUNNER=1 mise run check",
                        'bash -lc "mise run check"', "nohup mise run check-full",
                        "mise run -C backend check", "mise -C backend run check",
                        "nice -n 5 timeout 60 mise run ci-check"):
            self.assertTrue(denied(self.call(self.bash(command))[0]), command)

    def test_other_tools_and_commands_are_never_denied(self):
        for payload in ({"tool_name": "Read", "session_id": "s1", "tool_input": {}},
                        self.bash("git status"), self.bash("mise run restart"),
                        self.bash("echo mise run check"), self.bash("mise run check-steps"),
                        self.bash("mise run -C check restart"), self.bash("timeout 5 mise run lint")):
            self.assertFalse(denied(self.call(payload)[0]), payload)

    def test_lane3_and_no_lane_are_never_denied(self):
        for lane in ("3", None):
            self.assertFalse(denied(self.call(self.edit(), lane=lane)[0]), lane)

    def test_lane1_is_gated_only_on_a_tooling_branch(self):
        self.assertTrue(denied(self.call(self.edit(), lane="1")[0]))
        self.git("checkout", "-q", "-b", "feat/other")
        self.assertFalse(denied(self.call(self.edit(), lane="1")[0]))

    def test_no_session_id_is_never_denied(self):
        payload = self.edit()
        payload["session_id"] = ""
        self.assertFalse(denied(self.call(payload)[0]))

    def test_an_edit_outside_every_project_fails_open_with_one_line(self):
        result, err = self.call(self.edit(path=self.outside / "note.md"))
        self.assertFalse(denied(result))
        self.assertIn("require_ci_plan: allowed", err)

    def test_an_unresolvable_cwd_fails_open(self):
        payload = self.bash("mise run check")
        payload["cwd"] = str(self.outside)
        result, err = self.call(payload)
        self.assertFalse(denied(result))
        self.assertIn("allowed", err)

    def test_garbage_input_fails_open(self):
        done = subprocess.run([sys.executable, str(GUARD)], input="not json",
                              env=self.env("2"), capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout), (0, ""))

    def test_a_receipt_for_one_checkout_does_not_unlock_another_or_another_branch(self):
        self.receipt("s1")
        self.assertFalse(denied(self.call(self.edit("s1"))[0]))
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        subprocess.run(["git", "-C", str(other), "init", "-q", "-b", "tooling/2-y"], check=True)
        subprocess.run(["git", "-C", str(other), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-q", "--allow-empty", "-m", "b"], check=True)
        with self.manifest.open("a", encoding="utf-8") as handle:
            handle.write(f'\n[[project]]\nname = "other"\nprefix = "O"\npath = "{other}"\n')
        elsewhere = self.edit("s1", path=other / "x.py")
        elsewhere["cwd"] = str(other)
        self.assertTrue(denied(self.call(elsewhere)[0]))
        self.git("checkout", "-q", "-b", "tooling/918-second")
        self.assertTrue(denied(self.call(self.edit("s1"))[0]))
        self.receipt("s1")
        self.assertFalse(denied(self.call(self.edit("s1"))[0]))

    def test_an_unwritable_receipt_dir_fails_open(self):
        blocker = Path(self.tmp.name) / "blocker"
        blocker.write_text("file", encoding="utf-8")
        os.chmod(blocker, 0o444)
        env = self.env("2")
        env["HARMONIC_FORGE_CI_PLAN_DIR"] = str(blocker / "sub")
        done = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(self.edit()),
                              env=env, capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout), (0, ""))
        self.assertIn("not writable", done.stderr)

    def test_the_allow_edit_grant_lifts_the_guard(self):
        self.receipt("s1", ".allow")
        self.assertFalse(denied(self.call(self.edit("s1"))[0]))
        self.assertTrue(denied(self.call(self.edit("s2"))[0]))


class OverrideTests(Fixture):
    def submit(self, prompt, lane="2", session="s1"):
        from batch_provenance import proof_folder  # noqa: PLC0415
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        folder = proof_folder("sess-proof", home=home.name)
        folder.mkdir(parents=True)
        (folder / "1").write_bytes(prompt.encode())
        done = subprocess.run(
            [sys.executable, str(GRANT)],
            input=json.dumps({"prompt": prompt, "session_id": session}),
            env={**self.env(lane), "HOME": home.name, "CLAUDE_CODE_SESSION_ID": "sess-proof"},
            capture_output=True, text=True)
        return json.loads(done.stdout) if done.stdout.strip() else {}

    def test_a_typed_allow_edit_line_records_a_grant_the_guard_honors(self):
        self.assertTrue(denied(self.call(self.edit())[0]))
        out = self.submit("ALLOW EDIT scratch spike")
        self.assertIn("granted", out["systemMessage"])
        self.assertTrue((self.receipts / "s1.allow").is_file())
        self.assertFalse(denied(self.call(self.edit())[0]))

    def test_the_grant_is_session_scoped(self):
        self.submit("ALLOW EDIT", session="s1")
        self.assertTrue(denied(self.call(self.edit("s2"))[0]))

    def test_lane3_and_prose_mentions_record_nothing(self):
        self.submit("ALLOW EDIT", lane="3")
        self.submit("please do not ALLOW EDIT yet")
        self.submit("> ALLOW EDIT quoted")
        self.assertFalse(self.receipts.exists())

    def test_a_bad_session_id_is_refused_out_loud(self):
        out = self.submit("ALLOW EDIT", session="../x")
        self.assertIn("REFUSED", out["systemMessage"])
        self.assertFalse(self.receipts.exists())


class CdTarget(Fixture):
    """harmonic-forge#1343: the session cwd is always judged, and a literal
    `cd`/`mise -C` target is judged in addition, walked as the push hook walks."""

    def setUp(self):
        super().setUp()
        root = Path(self.tmp.name)
        self.main = root / "main"
        self.main.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.main, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                        "--allow-empty", "-m", "b"], cwd=self.main, check=True)
        self.manifest.write_text(self.manifest.read_text() + textwrap.dedent(f"""
            [[project]]
            name = "main"
            prefix = "M"
            path = "{self.main}"
        """), encoding="utf-8")
        self.receipt(session="s1", repo=self.main)

    def at(self, cwd, command):
        return {"tool_name": "Bash", "session_id": "s1", "cwd": str(cwd),
                "tool_input": {"command": command}}

    def test_cd_into_a_receipted_worktree_from_an_inactive_cwd_is_allowed(self):
        self.receipt(session="s1", repo=self.repo)
        result, _ = self.call(self.at(self.main, f"cd {self.repo} && mise run check"), lane="1")
        self.assertFalse(denied(result))

    def test_cd_into_an_active_unreceipted_worktree_from_an_inactive_cwd_is_denied(self):
        result, _ = self.call(self.at(self.main, f"cd {self.repo} && mise run check"), lane="1")
        self.assertTrue(denied(result))

    def test_mise_c_into_an_active_unreceipted_worktree_is_denied(self):
        result, _ = self.call(self.at(self.main, f"mise -C {self.repo} run check"), lane="1")
        self.assertTrue(denied(result))

    def test_a_quoted_argument_never_skips_the_session_cwd(self):
        # preclose pass 2 (cross-family): a quoted token used to make the walk's
        # re-parse raise before the cwd was judged, failing the hook open.
        for command in ["mise run check > 'a\"'", "cd . && mise run check > 'a\"'"]:
            with self.subTest(command=command):
                result, _ = self.call(self.at(self.repo, command), lane="2")
                self.assertTrue(denied(result))

    def test_a_walk_that_raises_still_judges_the_session_cwd(self):
        # preclose pass 2 (sticky-wicket: the try/except is load-bearing): any
        # future way the cd-target walk raises falls back to judging the cwd.
        from unittest import mock  # noqa: PLC0415
        with mock.patch.dict(os.environ, self.env("2"), clear=True), \
                mock.patch.object(guard, "cd_targets", side_effect=ValueError("boom")):
            reason = guard.decide(self.at(self.repo, "mise run check"), "2")
        self.assertIsNotNone(reason)

    def test_a_non_cd_segment_stops_the_walk_so_no_target_is_judged(self):
        # The walk copies block_unchecked_push: any other segment before the gate
        # stops it with no target, so only the (inactive) session cwd is judged.
        for command in [f"echo hi && cd {self.repo} && mise run check",
                        f"pushd {self.main} && cd {self.repo} && mise run check"]:
            with self.subTest(command=command):
                self.assertEqual(guard.cd_targets(command, self.main), [])
                result, _ = self.call(self.at(self.main, command), lane="1")
                self.assertFalse(denied(result))

    def test_every_bypass_form_from_an_active_cwd_is_denied(self):
        for command in [f'cd {self.main} && cd "$W" && mise run check',
                        f"pushd {self.main} && mise run check",
                        f"cd -P {self.main} && mise run check",
                        "cd && mise run check",
                        f"(cd {self.main} && mise run check)",
                        f"cd {self.main} && mise run check"]:
            with self.subTest(command=command):
                result, _ = self.call(self.at(self.repo, command), lane="1")
                self.assertTrue(denied(result))


#: harmonic-forge#1608 P3: `Path.expanduser()` raises RuntimeError on an unknown
#: `~user`, so a reverted guard raises here instead of deciding.
UNKNOWN_HOME = "~nosuchuser-1608/x"


class Issue1608UnknownUserHome(unittest.TestCase):
    def test_target_dir_of_an_unknown_user_home_is_the_cwd(self):
        with tempfile.TemporaryDirectory() as cwd:
            payload = {"tool_name": "Write", "cwd": cwd,
                       "tool_input": {"file_path": UNKNOWN_HOME, "content": "x"}}
            self.assertEqual(guard.target_dir(payload), Path(cwd))

    def test_target_dir_of_an_existing_literal_unknown_user_dir_is_that_dir(self):
        # harmonic-forge#1608 (two-pass K1): the tool writes the literal path
        # under the cwd, so the gate is judged where the file actually lands.
        with tempfile.TemporaryDirectory() as cwd:
            (Path(cwd) / "~nosuchuser-1608").mkdir()
            payload = {"tool_name": "Write", "cwd": cwd,
                       "tool_input": {"file_path": UNKNOWN_HOME, "content": "x"}}
            self.assertEqual(guard.target_dir(payload), Path(cwd) / "~nosuchuser-1608")


if __name__ == "__main__":
    unittest.main()
