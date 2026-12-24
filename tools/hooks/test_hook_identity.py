#!/usr/bin/env python3
"""Tests for `hook_identity.py` and the hooks that use it (harmonic-forge#804).

Every hook here fails open, so the properties that matter are: a registered repo's
`gh` call carries that repo's slot and no inherited token; an unregistered repo
(or no repo) changes nothing; and no hook mutates `os.environ`.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "onboard"))

import batch_preflight as bp  # noqa: E402
import block_data_migration_close as dmc  # noqa: E402
import block_missing_preclose_inspection as mpi  # noqa: E402
import block_undetermined_phase_close as upc  # noqa: E402
import hook_identity as hi  # noqa: E402
import manifest_identity as mi  # noqa: E402
import report_red_main as rrm  # noqa: E402

REGISTERED = "vitalharmony/hrse"

_slots_tmp = None
_slots_patch = None


def setUpModule() -> None:
    """Slots exist for the module's tests, wherever they run: without this the outcome depends
    on whether the machine happens to hold a real `~/.config/gh-accounts/vitalharmony`."""
    import tempfile
    global _slots_tmp, _slots_patch
    _slots_tmp = tempfile.TemporaryDirectory()
    for account in ("vitalharmony", "harmonicarchitect"):
        (Path(_slots_tmp.name) / account).mkdir()
    _slots_patch = mock.patch.dict(os.environ, {"GH_ACCT_HOME": _slots_tmp.name})
    _slots_patch.start()


def tearDownModule() -> None:
    _slots_patch.stop()
    _slots_tmp.cleanup()


def _ok(stdout: str = "x") -> mock.Mock:
    return mock.Mock(returncode=0, stdout=stdout, stderr="")


class HookIdentityTests(unittest.TestCase):
    def test_a_registered_repo_gets_its_slot_and_no_tokens(self) -> None:
        with mock.patch.dict(os.environ, {"GH_TOKEN": "t", "GITHUB_TOKEN": "u"}):
            env = hi.slot_env(REGISTERED)
        self.assertEqual(env["GH_CONFIG_DIR"], str(mi.slot_dir("vitalharmony")))
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("GITHUB_TOKEN", env)

    def test_an_unregistered_or_missing_repo_inherits(self) -> None:
        self.assertIsNone(hi.slot_env("someone/else"))
        self.assertIsNone(hi.slot_env(None))

    def test_slot_env_does_not_mutate_os_environ(self) -> None:
        with mock.patch.dict(os.environ, {"GH_TOKEN": "t"}, clear=False):
            before = dict(os.environ)
            hi.slot_env(REGISTERED)
            self.assertEqual(dict(os.environ), before)

    def test_it_makes_no_probe(self) -> None:
        with mock.patch.object(mi, "_probe_login") as probe:
            hi.slot_env(REGISTERED)
        probe.assert_not_called()

    def test_repo_from_checkout_resolves_a_registered_checkout(self) -> None:
        forge = Path.home() / "harmonic-forge"
        if not forge.exists():
            self.skipTest("no ~/harmonic-forge on this machine")
        self.assertEqual(hi.repo_from_checkout(forge), "vitalharmony/harmonic-forge")

    def test_repo_from_checkout_is_none_for_an_unregistered_path(self) -> None:
        self.assertIsNone(hi.repo_from_checkout("/tmp"))


class EachHookPassesItsReposSlot(unittest.TestCase):
    """One assertion per hook: the `gh` subprocess gets the slot for `repo`."""

    def _env_used(self, call) -> dict | None:
        with mock.patch("subprocess.run", return_value=_ok()) as run, \
             mock.patch("shutil.which", return_value="/usr/bin/gh"):
            call()
        return run.call_args.kwargs.get("env")

    def test_the_three_close_gating_hooks(self) -> None:
        for module in (mpi, upc, dmc):
            with self.subTest(hook=module.__name__):
                env = self._env_used(lambda m=module: m._gh("api", "x", repo=REGISTERED))
                self.assertEqual(env["GH_CONFIG_DIR"], str(mi.slot_dir("vitalharmony")))

    def test_without_a_repo_the_three_hooks_inherit(self) -> None:
        for module in (mpi, upc, dmc):
            with self.subTest(hook=module.__name__):
                self.assertIsNone(self._env_used(lambda m=module: m._gh("api", "x")))

    def test_labels_for_threads_the_repo_through(self) -> None:
        for module in (mpi, upc, dmc):
            with self.subTest(hook=module.__name__):
                env = self._env_used(lambda m=module: m.labels_for(REGISTERED, "5"))
                self.assertEqual(env["GH_CONFIG_DIR"], str(mi.slot_dir("vitalharmony")))

    def test_batch_preflight(self) -> None:
        with mock.patch("subprocess.run", return_value=_ok("{}")) as run:
            bp._gh("issue", "view", "1", repo=REGISTERED)
        self.assertEqual(run.call_args.kwargs["env"]["GH_CONFIG_DIR"],
                         str(mi.slot_dir("vitalharmony")))

    def test_report_red_main_gives_each_repo_its_own_env(self) -> None:
        seen = []
        with mock.patch.object(rrm, "_run", side_effect=lambda cmd, env=None: (seen.append(env), (1, ""))[1]):
            rrm._main_sha(REGISTERED)
            rrm._main_sha("someone/else")
        self.assertEqual(seen[0]["GH_CONFIG_DIR"], str(mi.slot_dir("vitalharmony")))
        self.assertIsNone(seen[1])


class DeadSlotNeverFallsBackToTheCaller(unittest.TestCase):
    """harmonic-forge#804 cross-family finding: a failed slot call must never be
    retried as the caller, because that authenticates as another account. One retry
    is allowed, on the SAME slot environment, for a transient failure."""

    def test_a_failed_slot_call_is_retried_once_on_the_same_slot(self) -> None:
        fail = mock.Mock(returncode=4, stdout="", stderr="connection reset")
        with mock.patch("subprocess.run", side_effect=[fail, _ok("labels")]) as run:
            result = hi.run_gh(("api", "x"), repo=REGISTERED)
        self.assertEqual(result.stdout, "labels")
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["env"]["GH_CONFIG_DIR"], str(mi.slot_dir("vitalharmony")))

    def test_no_call_ever_runs_with_the_callers_environment(self) -> None:
        fail = mock.Mock(returncode=4, stdout="", stderr="gh auth login")
        with mock.patch("subprocess.run", return_value=fail) as run:
            hi.run_gh(("api", "x"), repo=REGISTERED)
        self.assertTrue(all(c.kwargs["env"] is not None for c in run.call_args_list))

    def test_a_404_is_an_answer_and_is_not_retried(self) -> None:
        fail = mock.Mock(returncode=1, stdout="", stderr="gh: Not Found (HTTP 404)")
        with mock.patch("subprocess.run", return_value=fail) as run:
            hi.run_gh(("api", "x"), repo=REGISTERED)
        self.assertEqual(run.call_count, 1)

    def test_a_working_slot_is_called_once(self) -> None:
        with mock.patch("subprocess.run", return_value=_ok()) as run:
            hi.run_gh(("api", "x"), repo=REGISTERED)
        self.assertEqual(run.call_count, 1)

    def test_a_repo_with_no_slot_is_not_retried(self) -> None:
        fail = mock.Mock(returncode=1, stdout="", stderr="")
        with mock.patch("subprocess.run", return_value=fail) as run:
            hi.run_gh(("api", "x"), repo="someone/else")
        self.assertEqual(run.call_count, 1)

    def test_a_timeout_is_not_retried(self) -> None:
        import subprocess
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("gh", 7)) as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                hi.run_gh(("api", "x"), repo=REGISTERED)
        self.assertEqual(run.call_count, 1)


class DeadSlotIsSignalledNotSilent(unittest.TestCase):
    """harmonic-forge#804 second preclose: a registered repo whose slot directory does not
    exist used to run `gh` unauthenticated twice and let every close-gating hook fail open
    without a word. It now skips the doomed call and says so on stderr."""

    def test_a_missing_slot_runs_no_gh_and_warns_on_stderr(self) -> None:
        import io
        import tempfile
        with tempfile.TemporaryDirectory() as empty, \
                mock.patch.dict(os.environ, {"GH_ACCT_HOME": empty}), \
                mock.patch("subprocess.run") as run, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            result = hi.run_gh(("api", "x"), repo=REGISTERED)
        run.assert_not_called()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("NOT enforcing", err.getvalue())
        self.assertIn("gh-as --init", err.getvalue())

    def test_an_auth_failure_is_not_retried_on_the_same_dead_environment(self) -> None:
        fail = mock.Mock(returncode=1, stdout="", stderr="To get started with GitHub CLI, please run: gh auth login")
        with mock.patch("subprocess.run", return_value=fail) as run:
            hi.run_gh(("api", "x"), repo=REGISTERED)
        self.assertEqual(run.call_count, 1)


class RealBinaryCallsCarryTheSlotsOwnToken(unittest.TestCase):
    """harmonic-forge#2123: the shim's gate passes the real gh, which skips the shim that
    supplies an account slot's token, so every ke'nekted merge was refused on a 401."""

    REPO = "kenekted/kenekted-platform"

    def _env_used(self, repo: str | None = REPO, **kwargs) -> dict | None:
        with mock.patch.dict(os.environ, {"GH_TOKEN": "callers", "GITHUB_TOKEN": "callers"}), \
                mock.patch("subprocess.run", return_value=_ok()) as run:
            before = dict(os.environ)
            hi.run_gh(("api", "x"), repo=repo, **kwargs)
            # A failing assertion prints its operands, and this environment holds live keys:
            # compare without printing, and return only the names under test, read before the
            # patched os.environ is restored.
            self.assertTrue(dict(os.environ) == before, "run_gh changed os.environ")
            env = run.call_args.kwargs["env"]
            return None if env is None else {
                k: env[k] for k in ("GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR") if k in env}

    def _write(self, name: str, content: bytes) -> None:
        path = mi.slot_dir("harmonicarchitect") / name
        path.write_bytes(content)
        self.addCleanup(path.unlink)

    def test_the_slots_token_replaces_the_callers(self) -> None:
        self._write("token", b"slots\n")
        env = self._env_used(gh_bin="/usr/bin/gh")
        self.assertEqual(env["GH_TOKEN"], "slots")
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertEqual(env["GH_CONFIG_DIR"], str(mi.slot_dir("harmonicarchitect")))

    def test_a_slot_with_no_token_never_gets_the_callers(self) -> None:
        self.assertNotIn("GH_TOKEN", self._env_used(gh_bin="/usr/bin/gh"))

    def test_an_unreadable_token_file_leaves_the_call_without_one(self) -> None:
        self._write("hosts.yml", b"\xff\xfe oauth_token")
        self.assertNotIn("GH_TOKEN", self._env_used(gh_bin="/usr/bin/gh"))

    def test_a_call_through_the_shim_is_unchanged(self) -> None:
        self._write("token", b"slots\n")
        self.assertNotIn("GH_TOKEN", self._env_used())

    def test_a_lane_slot_keeps_the_token_slot_env_chose(self) -> None:
        slot = mi.slot_dir("vitalharmony-lane1")
        slot.mkdir()
        self.addCleanup(slot.rmdir)
        with mock.patch.dict(os.environ, {"LANE": "1"}):
            env = self._env_used(repo=REGISTERED, gh_bin="/usr/bin/gh")
            self.assertEqual(env["GH_TOKEN"], mi.LANE_SLOT_MISSING_TOKEN)
            (slot / "token").write_text("lanes", encoding="utf-8")
            self.addCleanup((slot / "token").unlink)
            env = self._env_used(repo=REGISTERED, gh_bin="/usr/bin/gh")
        self.assertEqual(env["GH_TOKEN"], "lanes")
        self.assertEqual(env["GH_CONFIG_DIR"], str(slot))

    def test_a_repo_with_no_slot_is_unchanged(self) -> None:
        for repo in ("someone/else", None):
            with self.subTest(repo=repo):
                self.assertIsNone(self._env_used(repo=repo, gh_bin="/usr/bin/gh"))


class NoHookMutatesTheEnvironment(unittest.TestCase):
    def test_gh_calls_leave_os_environ_untouched(self) -> None:
        with mock.patch.dict(os.environ, {"GH_TOKEN": "t"}):
            before = dict(os.environ)
            with mock.patch("subprocess.run", return_value=_ok()), \
                 mock.patch("shutil.which", return_value="/usr/bin/gh"):
                mpi._gh("api", "x", repo=REGISTERED)
                upc._gh("api", "x", repo=REGISTERED)
                dmc._gh("api", "x", repo=REGISTERED)
            self.assertEqual(dict(os.environ), before)


if __name__ == "__main__":
    unittest.main()
