"""Executable F846 kill-check contracts; every fixture is a throwaway repo."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kill_check as kill  # noqa: E402
import preclose_check as preclose  # noqa: E402

REPO = "vitalharmony/hrse"
ISSUE = 1208


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, check=True)
    return result.stdout.strip()


class _RepoFixture(unittest.TestCase):
    """The throwaway repo, checks file and helpers (shared with ProbeTests)."""

    def setUp(self) -> None:
        # harmonic-forge#1215: these exercise `run`, not its preflight gate, so
        # an inherited session id must not make them depend on live receipts.
        session = patch.dict(os.environ)
        session.start()
        self.addCleanup(session.stop)
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        # harmonic-forge#1291 (operator ruling 2026-11-19): a blank session is the
        # no-session bucket, never a skip, so removing the session id no longer
        # turns the precheck off. Stub the tool-side check for this scope instead.
        import unittest.mock as _pf_mock  # noqa: PLC0415
        _pf = _pf_mock.patch("_preflight.require", return_value=None)
        _pf.start()
        self.addCleanup(_pf.stop)
        self._preflight_stub = _pf  # the precheck's own tests stop it
        # Under the real ~/.cache, not /tmp: the scratch root (here HOME/.cache)
        # is refused under /tmp (harmonic-forge#949).
        (Path.home() / ".cache").mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=Path.home() / ".cache", prefix="kill-check-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.cwd = Path.cwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, self.cwd)
        home = patch.dict(os.environ, {"HOME": str(self.root / "home"),
                                       # harmonic-forge#949: its own scratch root and lock, so a
                                       # suite run inside a locked l1_post check never waits on it.
                                       "HRSE_SCRATCH_ROOT": str(self.root / "scratch")})
        home.start()
        self.addCleanup(home.stop)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "test")
        git(self.repo, "config", "user.email", "test@example.test")
        git(self.repo, "remote", "add", "origin", "https://github.com/vitalharmony/hrse.git")
        (self.repo / "f.py").write_text("def f():\n    return 1\n")
        (self.repo / "check.py").write_text(
            "from f import f\nfrom pathlib import Path\n"
            "assert not Path('__pycache__').exists()\nassert f() == 1\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        (self.repo / "seed.txt").write_text("change\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "subject")
        self.patch_file = self.root / "stub.patch"
        self.patch_file.write_text("--- a/f.py\n+++ b/f.py\n@@ -1,2 +1,2 @@\n def f():\n-    return 1\n+    return 2\n")
        self.checks_file = self.root / "checks.json"
        self.write_checks()

    def write_checks(self, *, test: list[str] | None = None, patch_path: str | None = None) -> None:
        self.checks_file.write_text(json.dumps([{
            "ac": "AC1", "mechanism": "f returns 1", "patch": patch_path or str(self.patch_file),
            "test": test or ["python3", "check.py"]}]))

    def _argv(self, *, validate: bool = False, base: str = "origin/main", checks: str | None = None,
              timeout: int = 300):
        """harmonic-forge#1291: the receipt binds the tool's own argv, so the
        command line a Namespace stands for is patched in as sys.argv."""
        argv = [str(Path(kill.__file__).resolve()), "run", "--repo", REPO, "--issue", str(ISSUE),
                "--base", base, "--head", "HEAD", "--checks", checks or str(self.checks_file),
                "--timeout", str(timeout), *(["--validate"] if validate else [])]
        return patch.object(sys, "argv", argv)

    def execute(self, *, timeout: int = 300, checks: str | None = None) -> int:
        with contextlib.redirect_stdout(io.StringIO()), self._argv(checks=checks, timeout=timeout):
            return kill.run(argparse.Namespace(repo=REPO, issue=ISSUE, base="origin/main",
                                               head="HEAD", checks=checks or str(self.checks_file),
                                               timeout=timeout))

    def receipt(self) -> dict:
        return kill.read_receipt(REPO, ISSUE)

    # --- harmonic-forge#1215 AC2: `run --validate` is run's read-only preflight ---

    def _validate(self, checks: str | None = None) -> int:
        with contextlib.redirect_stdout(io.StringIO()), self._argv(validate=True, checks=checks):
            try:
                return kill.validate(argparse.Namespace(repo=REPO, issue=ISSUE, base="origin/main",
                                                        head="HEAD", checks=checks or str(self.checks_file),
                                                        timeout=300))
            except SystemExit as exc:
                return 1 if exc.code else 0

    def _in_session(self):
        session = patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "test-1215",
                                          "PREFLIGHT_RECEIPT_DIR": str(self.root / "receipts")})
        session.start()
        self.addCleanup(session.stop)
        self._preflight_stub.stop()  # these test the precheck itself


class KillCheckTests(_RepoFixture):
    def test_run_needs_validate_in_a_session(self) -> None:
        self._in_session()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.execute(), 1)
        self.assertIn("--validate", err.getvalue())
        self.assertIsNone(self.receipt())
        self.assertEqual(self._validate(), 0)
        self.assertEqual(self.execute(), 0)

    def test_changed_checks_need_a_new_validate(self) -> None:
        self._in_session()
        self.assertEqual(self._validate(), 0)
        self.write_checks(test=["python3", "-c", "import check"])
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.execute(), 1)

    def test_an_edited_patch_needs_a_new_validate(self) -> None:
        """pass 1 survivor 1: patch contents are in the digest."""
        self._in_session()
        self.assertEqual(self._validate(), 0)
        self.patch_file.write_text(self.patch_file.read_text().replace("return 2", "return 3"))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.execute(), 1)

    def test_a_changed_base_needs_a_new_validate(self) -> None:
        self._in_session()
        self.assertEqual(self._validate(), 0)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                self._argv(base="HEAD~1"):
            code = kill.run(argparse.Namespace(repo=REPO, issue=ISSUE, base="HEAD~1", head="HEAD",
                                               checks=str(self.checks_file), timeout=300))
        self.assertEqual(code, 1)

    def test_validate_refuses_a_malformed_checks_file(self) -> None:
        self._in_session()
        self.checks_file.write_text(json.dumps([{"ac": "AC1", "mechanism": "m",
                                                 "patch": str(self.patch_file), "test": "python3 check.py"}]))
        self.assertEqual(self._validate(), 1)
        self.assertFalse((self.root / "receipts").exists())

    def test_validate_refuses_a_patch_that_does_not_apply(self) -> None:
        self._in_session()
        bad = self.root / "bad.patch"
        bad.write_text("--- a/f.py\n+++ b/f.py\n@@ -1,2 +1,2 @@\n def f():\n-    return 9\n+    return 2\n")
        self.write_checks(patch_path=str(bad))
        self.assertEqual(self._validate(), 1)
        self.assertFalse((self.root / "receipts").exists())

    def test_validate_names_every_problem_in_one_run(self) -> None:
        """harmonic-forge#1452 AC3: bad entries, a patch that does not apply and
        a bad timeout are one refusal, numbered as in the file."""
        self._in_session()
        bad = self.root / "bad.patch"
        bad.write_text("--- a/f.py\n+++ b/f.py\n@@ -1,2 +1,2 @@\n def f():\n-    return 9\n+    return 2\n")
        good = {"ac": "AC1", "mechanism": "m", "patch": str(self.patch_file), "test": ["true"]}
        self.checks_file.write_text(json.dumps([
            "not an object", {**good, "ac": "", "test": "true", "patch": str(self.root / "gone.patch")},
            good, {**good, "patch": str(bad)}]))
        with self._argv(validate=True), self.assertRaises(SystemExit) as raised:
            kill.validate(argparse.Namespace(repo=REPO, issue=ISSUE, base="origin/main", head="HEAD",
                                             checks=str(self.checks_file), timeout=0))
        text = str(raised.exception)
        for part in ("6 problems:", "check 1 must be an object", "check 2 needs non-empty ac",
                     "check 2 needs a non-empty argv", "gone.patch", "--timeout must be positive",
                     "check 4's patch does not apply"):
            self.assertIn(part, text)
        self.assertNotIn("check 3", text)
        self.assertFalse((self.root / "receipts").exists())

    def _refusal(self, **changed) -> str:
        self._in_session()
        args = {"repo": REPO, "issue": ISSUE, "base": "origin/main", "head": "HEAD",
                "checks": str(self.checks_file), "timeout": 0, **changed}
        with self._argv(validate=True), self.assertRaises(SystemExit) as raised:
            kill.validate(argparse.Namespace(**args))
        self.assertFalse((self.root / "receipts").exists())
        return str(raised.exception)

    def test_an_empty_or_unreadable_checks_file_does_not_hide_the_timeout(self) -> None:
        for content, part in (("[]", "non-empty JSON list"), ("{", "cannot read checks")):
            with self.subTest(content=content):
                self.checks_file.write_text(content)
                text = self._refusal()
                self.assertIn(part, text)
                self.assertIn("--timeout must be positive", text)

    def test_a_wrong_repo_does_not_hide_the_head_the_base_or_the_patches(self) -> None:
        bad = self.root / "bad.patch"
        bad.write_text("not a patch\n")
        entry = {"ac": "AC1", "mechanism": "m", "patch": str(bad), "test": ["true"]}
        self.checks_file.write_text(json.dumps([entry]))
        for repo, part in (("o/not-registered", "no [[project]] entry"),
                           ("vitalharmony/harmonic-forge", "does not match this checkout's origin")):
            for changed, other in (({}, "check 1's patch does not apply"), ({"head": "no-such-ref"}, "rev-parse"),
                                   ({"base": "no-such-base"}, "no-such-base")):
                with self.subTest(repo=repo, changed=changed):
                    text = self._refusal(repo=repo, **changed)
                    self.assertIn(part, text)
                    self.assertIn(other, text)

    def test_a_bad_head_or_base_does_not_hide_the_checks_file(self) -> None:
        bad = self.root / "bad.patch"
        bad.write_text("not a patch\n")
        entry = {"ac": "", "mechanism": "m", "patch": str(bad), "test": ["true"]}
        self.checks_file.write_text(json.dumps([entry]))
        text = self._refusal(head="no-such-ref")
        self.assertIn("rev-parse", text)
        self.assertIn("check 1 needs non-empty ac", text)
        self.assertNotIn("does not apply", text)  # no head to apply it at
        text = self._refusal(base="no-such-base")
        self.assertIn("no-such-base", text)
        self.assertIn("check 1's patch does not apply", text)

    def test_an_entry_with_a_fault_still_has_its_patch_tried(self) -> None:
        bad = self.root / "bad.patch"
        bad.write_text("not a patch\n")
        self.checks_file.write_text(json.dumps(
            [{"ac": "", "mechanism": "m", "patch": str(bad), "test": ["true"]}]))
        text = self._refusal(timeout=300)
        self.assertIn("check 1 needs non-empty ac", text)
        self.assertIn("check 1's patch does not apply", text)

    def test_a_patch_that_is_not_utf8_is_one_problem_among_the_rest(self) -> None:
        bad = self.root / "bad.patch"
        bad.write_bytes(b"\xff\xfe")
        self.checks_file.write_text(json.dumps(
            [{"ac": "AC1", "mechanism": "m", "patch": str(bad), "test": ["true"]}, "not an object"]))
        text = self._refusal()
        for part in ("cannot read patch", "check 2 must be an object", "--timeout must be positive"):
            self.assertIn(part, text)

    def test_validate_runs_no_test(self) -> None:
        with patch.object(kill, "one_check", side_effect=AssertionError("ran a test")):
            self.assertEqual(self._validate(), 0)

    def test_killed_same_length_stub_and_receipt(self) -> None:
        leftovers = self.record_leftovers()
        self.assertEqual(self.execute(), 0)
        item = self.receipt()["checks"][0]
        self.assertEqual(item["baseline_rcs"], [0, 0])
        self.assertNotEqual(item["mutated_rc"], 0)
        self.assertEqual(item["verdict"], "killed")
        self.assertEqual(self.receipt()["status"], "pass")
        self.assertEqual(self.receipt()["head_sha"], git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(item["patch_text"], self.patch_file.read_text())
        self.assertEqual(item["patch_sha256"],
                         hashlib.sha256(item["patch_text"].encode()).hexdigest())
        self.assertEqual(leftovers, [])

    def record_leftovers(self) -> list:
        """Wrap the run's scratch dir and record every kill-check-* dir still in it
        just before it is removed, so per-check cleanup is what the assertion sees
        (harmonic-forge#949: the dir's own removal would otherwise hide a leak)."""
        leftovers: list = []
        real = kill._scratch.scratch_dir

        @contextlib.contextmanager
        def recording(*args, **kwargs):
            with real(*args, **kwargs) as parent:
                try:
                    yield parent
                finally:
                    leftovers.extend(sorted(p.name for p in parent.glob("kill-check-*")))
        recorder = patch.object(kill._scratch, "scratch_dir", recording)
        recorder.start()
        self.addCleanup(recorder.stop)
        return leftovers

    def test_vacuous_test_is_not_a_kill(self) -> None:
        (self.repo / "check.py").write_text("assert True\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "vacuous")
        self.assertEqual(self.execute(), 1)
        self.assertEqual(self.receipt()["checks"][0]["verdict"], "vacuous")

    def test_relative_patch_path_and_nonapplying_patch(self) -> None:
        relative = os.path.relpath(self.patch_file, self.repo)
        self.write_checks(patch_path=relative)
        self.assertEqual(self.execute(), 0)
        self.assertEqual(self.receipt()["checks"][0]["patch_path"], str(self.patch_file))
        self.patch_file.write_text(self.patch_file.read_text().replace("return 1", "return 9"))
        self.assertEqual(self.execute(), 1)
        self.assertEqual(self.receipt()["checks"][0]["verdict"], "patch-failed")

    def test_broken_and_flaky_baselines(self) -> None:
        leftovers = self.record_leftovers()
        self.write_checks(test=["python3", "-c", "raise AssertionError('broken')"])
        self.assertEqual(self.execute(), 1)
        self.assertEqual(self.receipt()["checks"][0]["verdict"], "broken-test")
        self.assertEqual(leftovers, [])
        (self.repo / "flaky.py").write_text(
            "from pathlib import Path\n"
            "p = Path('ran')\n"
            "assert not p.exists()\n"
            "p.write_text('x')\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "flaky")
        self.write_checks(test=["python3", "flaky.py"])
        self.assertEqual(self.execute(), 1)
        self.assertEqual(self.receipt()["checks"][0]["verdict"], "flaky")

    def test_third_run_state_failure_is_not_a_kill(self) -> None:
        (self.repo / "third.py").write_text(
            "from pathlib import Path\n"
            "p = Path('count')\n"
            "n = int(p.read_text()) + 1 if p.exists() else 1\n"
            "p.write_text(str(n))\n"
            "assert n < 3\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "third")
        self.write_checks(test=["python3", "third.py"])
        self.assertEqual(self.execute(), 1)
        self.assertEqual(self.receipt()["checks"][0]["verdict"], "flaky")

    def test_origin_main_available_and_timeout(self) -> None:
        self.write_checks(test=["python3", "-c", "import subprocess; "
                                "assert subprocess.check_output(['git','remote','get-url','origin']); "
                                "assert subprocess.check_output(['git','rev-parse','origin/main'])"])
        self.assertEqual(self.execute(), 1)  # Baseline works; it does not assert f().
        self.assertEqual(self.receipt()["checks"][0]["baseline_rcs"], [0, 0])
        self.write_checks(test=["python3", "-c", "import time; time.sleep(2)"])
        self.assertEqual(self.execute(timeout=1), 1)
        self.assertEqual(self.receipt()["checks"][0]["verdict"], "timeout")
        (self.repo / "sleep_on_stub.py").write_text(
            "from f import f\nimport time\n"
            "if f() != 1:\n    time.sleep(2)\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "mutated timeout")
        self.write_checks(test=["python3", "sleep_on_stub.py"])
        self.assertEqual(self.execute(timeout=1), 1)
        self.assertEqual(self.receipt()["checks"][0]["baseline_rcs"], [0, 0])
        self.assertEqual(self.receipt()["checks"][0]["control_rc"], 0)
        self.assertEqual(self.receipt()["checks"][0]["verdict"], "timeout")

    def test_repo_state_unchanged_and_tmpdir_ignored(self) -> None:
        (self.repo / "uncommitted.txt").write_text("keep\n")
        before = (git(self.repo, "status", "--porcelain"),
                  git(self.repo, "worktree", "list"), git(self.repo, "rev-parse", "HEAD"))
        with patch.dict(os.environ, {"TMPDIR": "/tmp/claude-x"}):
            self.assertEqual(self.execute(), 0)
        after = (git(self.repo, "status", "--porcelain"),
                 git(self.repo, "worktree", "list"), git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(after, before)
        # harmonic-forge#949: the run's parent is a scratch dir under the shared root, removed on exit.
        recorded = Path(self.receipt()["scratch_parent"])
        self.assertEqual(recorded.parent, kill._scratch.root())
        self.assertFalse(recorded.exists())

    def leaky_check(self) -> None:
        """A check whose test leaks a `mkdtemp()` dir, mode 000 on the mutated run."""
        (self.repo / "leak.py").write_text(
            "import os, tempfile\nfrom pathlib import Path\nfrom f import f\n"
            "d = tempfile.mkdtemp()\n"
            "if f() != 1:\n"
            "    Path(d, 'state.json').write_text('{}')\n"
            "    os.chmod(d, 0)\n"
            "    raise SystemExit(1)\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "leaky check")
        self.write_checks(test=["python3", "leak.py"])

    def test_leaked_temp_dirs_stay_out_of_the_real_temp_dir(self) -> None:
        """harmonic-forge#1600 AC1: a test that leaks `mkdtemp()` dirs, including a
        mode-000 one on the mutated run, leaves the real temp dir empty."""
        real = self.root / "realtmp"
        real.mkdir()
        self.leaky_check()
        env = {name: str(real) for name in ("TMPDIR", "TMP", "TEMP", "HF_REAL_TMPDIR")}
        with patch.dict(os.environ, env), patch.object(tempfile, "tempdir", str(real)):
            self.assertEqual(self.execute(), 0)
        self.assertEqual(self.receipt()["checks"][0]["verdict"], "killed")
        self.assertEqual(sorted(os.listdir(real)), [])

    def test_the_per_check_temp_dir_is_removed(self) -> None:
        """harmonic-forge#1600 round-1 survivor 2: one_check's own finally removes
        its per-check temp dir, mode-000 leak and all; the scratch exit's
        rmtree(ignore_errors=True) is no substitute."""
        self.leaky_check()
        removed: list[tuple[str, bool]] = []
        real_remove = kill.remove_tree

        def recording(directory: Path) -> str | None:
            error = real_remove(directory)
            removed.append((directory.name, directory.exists()))
            return error

        with patch.object(kill, "remove_tree", side_effect=recording):
            self.assertEqual(self.execute(), 0)
        self.assertEqual(self.receipt()["checks"][0]["verdict"], "killed")
        tmp = [exists for name, exists in removed if name.startswith("kill-check-tmp-")]
        self.assertEqual(tmp, [False])

    def test_reaper_removes_only_old_scratch(self) -> None:
        parent = kill.scratch_parent()
        old, fresh = parent / "kill-check-old", parent / "kill-check-fresh"
        old.mkdir()
        fresh.mkdir()
        ancient = time.time() - kill.SCRATCH_AGE_SECONDS - 10
        os.utime(old, (ancient, ancient))
        kill.reap_old(parent)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_reaper_repairs_protected_old_scratch_and_skips_active_lease(self) -> None:
        parent = kill.scratch_parent()
        old, active = parent / "kill-check-old", parent / "kill-check-active"
        (old / "locked").mkdir(parents=True)
        (old / "locked" / "file").write_text("x")
        (old / "locked").chmod(0)
        active.mkdir()
        ancient = time.time() - kill.SCRATCH_AGE_SECONDS - 10
        os.utime(old, (ancient, ancient))
        os.utime(active, (ancient, ancient))
        with kill.scratch_lease(active), patch.object(kill, "remove_tree", wraps=kill.remove_tree) as removed:
            kill.reap_old(parent)
            self.assertTrue(active.exists())
            self.assertFalse(old.exists())
            self.assertTrue(any(call.args[0] == old for call in removed.call_args_list))

    def test_timeout_kills_descendants_holding_capture_pipes(self) -> None:
        script = ("import subprocess,time; "
                  "subprocess.Popen(['sleep','30']); time.sleep(30)")
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            kill.run_command(["python3", "-c", script], timeout=1)
        self.assertLess(time.monotonic() - started, 5)

    def test_interrupt_kills_test_process_group(self) -> None:
        process = Mock(pid=4242, returncode=-9)
        process.communicate.side_effect = [KeyboardInterrupt(), (b"", b"")]
        with patch.object(kill.subprocess, "Popen", return_value=process), \
                patch.object(kill.os, "killpg") as killed:
            with self.assertRaises(KeyboardInterrupt):
                kill.run_command(["python3", "check.py"])
        killed.assert_called_once_with(4242, kill.signal.SIGKILL)

    def test_atomic_replace_preserves_prior_receipt_on_error(self) -> None:
        self.assertEqual(self.execute(), 0)
        before = kill.receipt_path(REPO, ISSUE).read_bytes()
        with patch.object(kill.os, "replace", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                kill.write_receipt(REPO, ISSUE, {"status": "fail"})
        self.assertEqual(kill.receipt_path(REPO, ISSUE).read_bytes(), before)

    def test_materialize_exception_and_cleanup_failure(self) -> None:
        leftovers = self.record_leftovers()
        with patch.object(kill, "materialize", side_effect=RuntimeError("unpack failed")):
            self.assertEqual(self.execute(), 1)
        self.assertEqual(self.receipt()["checks"][0]["verdict"], "error")
        self.assertEqual(leftovers, [])
        with patch.object(kill, "remove_tree", return_value="permission denied"):
            self.assertEqual(self.execute(), 1)
        self.assertEqual(self.receipt()["checks"][0]["verdict"], "cleanup-failed")

    def test_patch_file_change_does_not_change_applied_bytes(self) -> None:
        original = self.patch_file.read_text()
        real_command = kill.run_command
        calls = 0

        def change_after_baselines(argv, **kwargs):
            nonlocal calls
            result = real_command(argv, **kwargs)
            if argv == ["python3", "check.py"]:
                calls += 1
                if calls == 2:
                    self.patch_file.write_text("not a diff\n")
            return result

        with patch.object(kill, "run_command", side_effect=change_after_baselines):
            self.assertEqual(self.execute(), 0)
        self.assertEqual(self.receipt()["checks"][0]["patch_text"], original)
        self.assertEqual(self.receipt()["checks"][0]["verdict"], "killed")

    def test_interrupted_recheck_invalidates_prior_pass(self) -> None:
        self.assertEqual(self.execute(), 0)
        self.assertEqual(self.receipt()["status"], "pass")
        with patch.object(kill, "one_check", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.execute()
        self.assertEqual(self.receipt()["status"], "running")
        self.assertFalse(kill.covering_receipt(REPO, ISSUE, git(self.repo, "rev-parse", "HEAD")))

    def test_invalid_recheck_records_fail_not_running(self) -> None:
        self.assertEqual(self.execute(), 0)
        self.checks_file.write_text("{invalid json")
        with self.assertRaises(SystemExit):
            self.execute()
        self.assertEqual(self.receipt()["status"], "fail")
        self.assertIn("cannot read checks", self.receipt()["error"])

    def test_every_check_must_be_killed(self) -> None:
        checks = json.loads(self.checks_file.read_text())
        checks.append({**checks[0], "ac": "AC2", "test": ["python3", "-c", "assert True"]})
        self.checks_file.write_text(json.dumps(checks))
        self.assertEqual(self.execute(), 1)
        self.assertEqual([item["verdict"] for item in self.receipt()["checks"]],
                         ["killed", "vacuous"])

    def test_forge_import_root_points_to_mutated_scratch(self) -> None:
        git(self.repo, "remote", "set-url", "origin",
            "https://github.com/vitalharmony/harmonic-forge.git")
        (self.repo / "forge_check.py").write_text(
            "import os\nfrom f import f\n"
            "assert os.environ['HARMONIC_FORGE_ROOT'] == os.getcwd()\n"
            "assert f() == 1\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "forge check")
        self.write_checks(test=["python3", "forge_check.py"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(kill.run(argparse.Namespace(
                repo="vitalharmony/harmonic-forge", issue=846, base="origin/main",
                head="HEAD", checks=str(self.checks_file), timeout=300)), 0)
        self.assertEqual(kill.read_receipt("vitalharmony/harmonic-forge", 846)["status"], "pass")

    def test_only_forge_gets_the_import_root(self) -> None:
        """harmonic-forge#1598: forge is the repo this checkout's own `origin` names."""
        (self.repo / "root_check.py").write_text(
            "import os\nfrom f import f\n"
            "assert os.environ.get('HARMONIC_FORGE_ROOT') != os.getcwd()\n"
            "assert f() == 1\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "root check")
        self.write_checks(test=["python3", "root_check.py"])
        self.assertEqual(self.execute(), 0)

    def test_unrelated_head_does_not_inherit_passing_receipt(self) -> None:
        self.assertEqual(self.execute(), 0)
        (self.repo / "other.txt").write_text("unrelated\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "unrelated")
        args = argparse.Namespace(repo=REPO, issue=ISSUE, base="origin/main", head="HEAD",
                                  tier="fast", force=False, reforge=False,
                                  allow_dirty=False, allow_repo_mismatch=False)
        with self.assertRaises(SystemExit) as refused:
            preclose.plan(args)
        self.assertIn("kill-check", str(refused.exception))

    def test_plan_receipt_waiver_and_force(self) -> None:
        args = argparse.Namespace(repo=REPO, issue=ISSUE, base="origin/main", head="HEAD",
                                  tier="fast", force=False, reforge=False,
                                  allow_dirty=False, allow_repo_mismatch=False)
        with self.assertRaises(SystemExit) as missing:
            preclose.plan(args)
        self.assertIn("mise run kill-check", str(missing.exception))
        self.assertEqual(self.execute(), 0)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(preclose.plan(args), 0)
        receipt = self.receipt()
        receipt["status"] = "fail"
        kill.write_receipt(REPO, ISSUE, receipt)
        with self.assertRaises(SystemExit):
            preclose.plan(args)
        args.force = True
        # The operator's FORCE grant (harmonic-forge#1169) is tested in
        # test_preclose_force.py; here only the kill-receipt bypass is.
        with contextlib.redirect_stdout(io.StringIO()), \
                patch.object(preclose, "require_force_grant", return_value={}):
            self.assertEqual(preclose.plan(args), 0)
        args.force = False
        with self.assertRaises(SystemExit):
            kill.waive(argparse.Namespace(repo=REPO, issue=ISSUE, base="origin/main",
                                          head="HEAD", reason=" "))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(kill.waive(argparse.Namespace(
                repo=REPO, issue=ISSUE, base="origin/main", head="HEAD",
                reason="operator: waive these checks")), 0)
            self.assertEqual(preclose.plan(args), 0)

    def test_clean_rebase_receipt(self) -> None:
        """harmonic-forge#1077: a clean replay of the checked head is covered."""
        self.assertEqual(self.execute(), 0)
        first = self.receipt()
        git(self.repo, "checkout", "-q", "--detach", "origin/main")
        (self.repo / "unrelated.txt").write_text("u\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "unrelated")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "rebase", "-q", "origin/main")
        self.assertNotEqual(first["head_sha"], git(self.repo, "rev-parse", "HEAD"))
        self.assertTrue(kill.covering_receipt(REPO, ISSUE, git(self.repo, "rev-parse", "HEAD")))
        args = argparse.Namespace(repo=REPO, issue=ISSUE, base="origin/main", head="HEAD",
                                  tier="fast", force=False, reforge=False,
                                  allow_dirty=False, allow_repo_mismatch=False)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(preclose.plan(args), 0)


class ProbeTests(_RepoFixture):
    """harmonic-forge#1737: `probe` reuses `one_check`, writes no receipt."""

    def probe(self, *, only: str | None = None, worktree: bool = False) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = kill.probe(argparse.Namespace(checks=str(self.checks_file), only=only,
                                                 worktree=worktree, timeout=300))
        return code, out.getvalue()

    def two_checks(self) -> None:
        checks = json.loads(self.checks_file.read_text())
        checks.append({**checks[0], "ac": "AC2", "mechanism": "second: vacuous",
                       "test": ["python3", "-c", "assert True"]})
        self.checks_file.write_text(json.dumps(checks))

    def test_only_runs_the_named_checks(self) -> None:
        """Kill check 1."""
        self.two_checks()
        code, out = self.probe(only="f returns")
        self.assertEqual(code, 0)
        self.assertIn("AC1 | f returns 1 | killed", out)
        self.assertNotIn("second", out)

    def test_an_unmatched_prefix_refuses(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            self.probe(only="nope")
        self.assertIn("--only names no check: nope", str(caught.exception))

    def test_every_selected_check_must_kill(self) -> None:
        self.two_checks()
        code, out = self.probe()
        self.assertEqual(code, 1)
        self.assertIn("AC2 | second: vacuous | vacuous", out)

    def test_worktree_includes_an_untracked_test_file(self) -> None:
        """Kill check 2: an untracked check file exists only in the working
        tree; without the snapshot (or with `git stash create`) the baseline
        cannot find it."""
        (self.repo / "new_check.py").write_text("from f import f\nassert f() == 1\n")
        self.write_checks(test=["python3", "new_check.py"])
        code, out = self.probe(worktree=True)
        self.assertEqual(code, 0, out)
        self.assertIn("working tree", out)
        code, out = self.probe(worktree=False)
        self.assertEqual(code, 1)
        self.assertIn("broken-test", out)

    def test_worktree_snapshot_leaves_the_repo_untouched(self) -> None:
        """Kill check 3: index, status, refs and stash list are unchanged."""
        (self.repo / "seed.txt").write_text("staged\n")
        git(self.repo, "add", "seed.txt")
        (self.repo / "untracked.py").write_text("x = 1\n")
        (self.repo / "f.py").write_text("def f():\n    return 1\n# dirty\n")
        git(self.repo, "stash", "create")  # no-op on the stash list, but exercises it
        before = [git(self.repo, *argv) for argv in (["status", "--porcelain"], ["for-each-ref"],
                                                       ["stash", "list"], ["diff", "--cached"])]
        self.probe(worktree=True)
        after = [git(self.repo, *argv) for argv in (["status", "--porcelain"], ["for-each-ref"],
                                                      ["stash", "list"], ["diff", "--cached"])]
        self.assertEqual(before, after)

    def test_the_probed_sha_is_printed_in_full(self) -> None:
        head = git(self.repo, "rev-parse", "HEAD")
        self.assertIn(f"probe at {head} (HEAD)", self.probe()[1])
        snap = self.probe(worktree=True)[1]
        self.assertRegex(snap, r"probe at [0-9a-f]{40} \(working tree\)")

    def test_no_receipt_and_no_preflight_call(self) -> None:
        """Kill check 4: a prior receipt's bytes survive; neither precheck
        call runs."""
        self.assertEqual(self.execute(), 0)
        path = kill.receipt_path(REPO, ISSUE)
        before = path.read_bytes()
        with patch("_preflight.record") as record, patch("_preflight.require") as require:
            self.probe()
        self.assertEqual(path.read_bytes(), before)
        record.assert_not_called()
        require.assert_not_called()

    def test_the_notice_is_printed_every_run(self) -> None:
        """Kill check 5."""
        self.assertIn(kill.PROBE_NOTICE, self.probe()[1])
        self.two_checks()
        self.assertIn(kill.PROBE_NOTICE, self.probe()[1])

    def test_an_only_that_names_no_prefix_refuses(self) -> None:
        """Pass-1 finding (three lenses and cross-family): `,`, blanks or an
        empty variable never select nothing and exit 0."""
        for only in (",", "   ", " , ", ""):
            with self.assertRaises(SystemExit) as caught:
                self.probe(only=only)
            self.assertIn("names no mechanism prefix", str(caught.exception))

    def test_an_unresolvable_origin_refuses(self) -> None:
        """Pass-1 finding (AC5): probe refuses where `run`'s identity() would,
        and never runs with repo=None."""
        git(self.repo, "remote", "set-url", "origin", "/x/not/a/github/remote")
        with self.assertRaises(SystemExit) as caught:
            self.probe()
        self.assertIn("cannot resolve this checkout's origin", str(caught.exception))

    def test_an_inherited_index_file_is_never_written(self) -> None:
        """Pass-1 cross-family finding: a caller's GIT_INDEX_FILE (a git hook)
        never reaches the snapshot or the scratch repos."""
        index = self.root / "caller-index"
        with patch.dict(os.environ, {"GIT_INDEX_FILE": str(index)}):
            code, out = self.probe(worktree=True)
        self.assertEqual(code, 0, out)
        self.assertFalse(index.exists())

    def test_a_hook_env_in_a_linked_worktree_never_touches_the_caller(self) -> None:
        """Pass-2 finding and sticky-wicket PATCH: a hook in a linked worktree
        exports GIT_DIR and GIT_INDEX_FILE. Scratch git must never reach the
        caller: its branch, refs, index, status and shared config are
        unchanged. Clearing only GIT_INDEX_FILE commits onto the lane branch,
        renames it to main and writes gc.auto into the shared config."""
        wt = self.root / "wt"
        git(self.repo, "worktree", "add", "-q", "-b", "feat", str(wt))
        (wt / "untracked.txt").write_text("x\n")
        gitdir = git(wt, "rev-parse", "--absolute-git-dir")
        hook_env = {"GIT_DIR": gitdir, "GIT_INDEX_FILE": str(Path(gitdir) / "index")}

        def state() -> list[str]:
            return [git(wt, "branch", "--show-current"), git(self.repo, "for-each-ref"),
                    git(wt, "status", "--porcelain"),
                    git(self.repo, "config", "--list", "--local")]
        before = state()
        os.chdir(wt)
        with patch.dict(os.environ, hook_env):
            code, out = self.probe(worktree=True)
            self.assertNotIn("GIT_DIR", os.environ)
        os.chdir(self.repo)
        self.assertEqual(code, 0, out)
        self.assertEqual(state(), before)

    def test_probe_refuses_when_git_cannot_list_its_local_variables(self) -> None:
        real = kill.run_command
        def fake(argv, **kw):
            if argv[:3] == ["git", "rev-parse", "--local-env-vars"]:
                return subprocess.CompletedProcess(argv, 1, b"", b"no")
            return real(argv, **kw)
        with patch.object(kill, "run_command", side_effect=fake), self.assertRaises(SystemExit) as caught:
            self.probe()
        self.assertIn("--local-env-vars", str(caught.exception))

    def test_the_snapshot_commits_as_kill_check_with_no_identity_configured(self) -> None:
        """Pass-1 test-honesty finding (AC2): commit-tree carries the
        kill-check identity, so a checkout with no user identity (and
        useConfigOnly) still snapshots. Dropping the -c pairs fails here."""
        git(self.repo, "config", "--unset", "user.name")
        git(self.repo, "config", "--unset", "user.email")
        git(self.repo, "config", "user.useConfigOnly", "true")
        (self.repo / "dirty.txt").write_text("x\n")
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}):
            for var in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME",
                        "GIT_COMMITTER_EMAIL", "EMAIL"):
                os.environ.pop(var, None)
            sha = kill.snapshot_sha(True)
            committer = git(self.repo, "log", "-1", "--format=%cn <%ce>", sha)
        self.assertEqual(committer, "kill-check <kill-check@localhost>")

    def test_forge_root_is_the_scratch_tree(self) -> None:
        """Kill check 6 (mirrors test_forge_import_root_points_to_mutated_scratch)."""
        git(self.repo, "remote", "set-url", "origin",
            "https://github.com/vitalharmony/harmonic-forge.git")
        (self.repo / "forge_check.py").write_text(
            "import os\nfrom f import f\n"
            "assert os.environ['HARMONIC_FORGE_ROOT'] == os.getcwd()\n"
            "assert f() == 1\n")
        self.write_checks(test=["python3", "forge_check.py"])
        code, out = self.probe(worktree=True)
        self.assertEqual(code, 0, out)


class MaterializeDisablesMaintenanceTests(unittest.TestCase):
    """harmonic-forge#871: `materialize()`'s commit must not start git's
    detached auto-maintenance, whose `repack --cruft` deleted the scratch
    repo's loose objects while `one_check` copied the tree. The fixture needs
    600+ files: on git 2.55.0, 20 and 100 never repack and 300 and 600 do, and
    `gc.auto` samples one `objects/NN` directory, so stay well above the line.
    Same cwd/HOME isolation as `_RepoFixture.setUp`, without inheriting its
    tests: `materialize()` runs `git archive` in the process cwd. The keys are
    read with `--local`: an effective-value read is satisfied by a system or
    XDG git config that already disables maintenance, which would pass the
    unfixed code (harmonic-forge#871 preclose pass 1)."""

    FILES = 700

    def setUp(self) -> None:
        # harmonic-forge#1215: these exercise `run`, not its preflight gate, so
        # an inherited session id must not make them depend on live receipts.
        session = patch.dict(os.environ)
        session.start()
        self.addCleanup(session.stop)
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        # harmonic-forge#1291 (operator ruling 2026-11-19): a blank session is the
        # no-session bucket, never a skip, so removing the session id no longer
        # turns the precheck off. Stub the tool-side check for this scope instead.
        import unittest.mock as _pf_mock  # noqa: PLC0415
        _pf = _pf_mock.patch("_preflight.require", return_value=None)
        _pf.start()
        self.addCleanup(_pf.stop)
        self._preflight_stub = _pf  # the precheck's own tests stop it
        # Under the real ~/.cache, not /tmp: the scratch root (here HOME/.cache)
        # is refused under /tmp (harmonic-forge#949).
        (Path.home() / ".cache").mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=Path.home() / ".cache", prefix="kill-check-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        cwd = Path.cwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)
        home = patch.dict(os.environ, {"HOME": str(self.root / "home"),
                                       # harmonic-forge#949: its own scratch root and lock, so a
                                       # suite run inside a locked l1_post check never waits on it.
                                       "HRSE_SCRATCH_ROOT": str(self.root / "scratch")})
        home.start()
        self.addCleanup(home.stop)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "test")
        git(self.repo, "config", "user.email", "test@example.test")
        for i in range(self.FILES):
            (self.repo / f"f{i}.txt").write_text(f"{i}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")

    def loose(self, repo: Path) -> tuple[int, int]:
        stats = dict(line.split(": ", 1) for line in git(repo, "count-objects", "-v").splitlines())
        return int(stats["count"]), int(stats["packs"])

    def test_scratch_repo_keeps_its_loose_objects(self) -> None:
        scratch = self.root / "scratch"
        scratch.mkdir()
        kill.materialize(scratch, git(self.repo, "rev-parse", "HEAD"), "https://example.invalid/r.git")
        self.assertEqual(git(scratch, "config", "--local", "--get", "gc.auto"), "0")
        self.assertEqual(git(scratch, "config", "--local", "--get", "maintenance.auto"), "false")
        start, _ = self.loose(scratch)
        self.assertGreater(start, self.FILES)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            count, packs = self.loose(scratch)
            self.assertEqual((count, packs), (start, 0), "a detached repack emptied the scratch repo")
            time.sleep(0.25)


if __name__ == "__main__":
    unittest.main()
