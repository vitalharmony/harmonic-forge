#!/usr/bin/env python3
"""Run every test in this repo (harmonic-forge#293).

Why this exists: the repo had 14 test files / 336 passing tests and nothing
that ran them. `mise run check` was a `py_compile` syntax pass whose own
description claimed "no test suite exists yet". A regression in
`tools/hooks/` -- the lane-governance layer -- would not fail loudly, it
would quietly stop enforcing something, which is the failure mode least
likely to be noticed by hand.

Deliberately dependency-free (`unittest`, stdlib only), so CI is checkout +
run python with no install step. That was a real choice, not the default:
13 of the 14 files were already plain unittest, and the one exception
(test_wrapper_parity.py) was converted rather than adding pytest as this
repo's first-ever declared dependency. See #293.

`unittest discover` cannot start at `tools/` -- it is not an importable
package -- so each leaf directory is discovered separately, and each is
added to sys.path because the test files import their subjects by bare
module name.

Single source of truth for both `mise run test` and CI: they invoke this
script rather than each spelling out discovery, so the two cannot drift.

Started as a command, it runs one process per test file, several at a time
(`parallel_tests.py`, harmonic-forge#2260). `--one-by-one` runs the suite in
this process, as a call to `main()` does.

Size analysis: this file keeps the setup every run shares; the parallel run,
the signal handling and the untracked-file check are already separate modules.

Temp-file containment (harmonic-forge#1114): `/tmp` is a tmpfs with a fixed
inode cap, and bare `tempfile.mkdtemp()` calls across the suite (and in the
subprocesses tests spawn) leaked 20-35k directories a day into it until the
cap was hit and every write on the machine failed. `main()` therefore runs
the whole suite inside `contained_tempdir()`: one per-run root under the real
temp dir, with `TMPDIR`/`TMP`/`TEMP` (inherited by subprocesses) and
`tempfile.tempdir` (the in-process cache) pointed at it before any test
module is imported, and removed in a `finally` whatever the outcome. Fixing
each test file instead was rejected: the next test written leaks again.

Every gating runner goes through this choke point: `mise run test`,
`mise run check` / `ci-check`, CI, and the te-runner oracle's
`mise run check`; `tools/gh/run_lane1_transport_tests.py` wraps its own run
in the same `contained_tempdir()`. Accepted gaps, not covered:
- the developer-only mise tasks `manifest-test` and `preclose-test`, which
  call `python3 -m unittest` directly and are not part of check/ci-check/CI;
- running a single test file directly (`python3 tools/gh/test_x.py`);
- `tools/hooks/test_user_prompt_tasklist.py`'s empty-env test, whose whole
  point is a subprocess env holding only PATH (it runs `bash -c` and
  writes no temp file);
- non-goal: a run killed by SIGKILL can still leave its per-run root behind;
  harmonic-forge#1653's reaper ages those out.
SIGTERM and SIGHUP are covered (harmonic-forge#1654): inside
`contained_tempdir()` the `run_signals` handler removes the root itself and
exits `128 + signum`.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import parallel_tests  # harmonic-forge#2260: one process per test file
import run_signals  # harmonic-forge#1654: SIGTERM/SIGHUP remove the per-run root
import untracked_snapshot  # harmonic-forge#1518: the untracked-file check, kept out of this over-cap file

ROOT = Path(__file__).resolve().parent
# `rules` was missing until harmonic-forge#447's second pass: the registry
# suite had been shipped and reported as passing while `mise run check` never
# loaded it. A suite the verification gate does not run is the
# `narrative_budget_check.py` failure class this repo has already deleted a
# tool over — passing locally is not passing. Adding a new leaf directory
# under `tools/` means adding it here too; nothing else discovers it.
#
# harmonic-forge#594 preclose finding: entries may reach outside `tools/`.
# `skills/belt-and-suspenders/test_skill_text.py` guards the belt protocol's
# own doc and had been RED since #590 merged, unnoticed, because nothing ran
# it -- which is the condition under which a vacuous assertion in the sibling
# `tools/gh` suite survived review. A doc guard nobody runs is the same
# failure class this comment already describes one level up.
TEST_DIRS = ["approval", "docs", "gate", "gh", "hooks", "lane", "memory", "models", "onboard", "precheck", "refactor", "registry", "release_review", "routing", "rules", "runner", "settings", "telemetry",
             "transaction-log", "worktree",
             "../scripts", "../skills/belt-and-suspenders", "../skills/verification-gate",
             "../skills/sprint-plan", "../skills/sprint-plan/scripts", "../skills/release"]
PATTERN = "test_*.py"


def _test_files() -> list[Path]:
    return sorted(p for d in TEST_DIRS for p in (ROOT / d).glob(PATTERN))


def _loaded_modules(suite: unittest.TestSuite) -> set[str]:
    """Module name of every test case actually in the suite."""
    modules: set[str] = set()
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            modules |= _loaded_modules(item)
        else:
            modules.add(type(item).__module__.rsplit(".", 1)[-1])
    return modules


TMP_ENV_VARS = ("TMPDIR", "TMP", "TEMP")
# harmonic-forge#1114: the real system temp dir, recorded before the redirect,
# for tests whose assertion is that something is NOT under the system tmpfs.
REAL_TMPDIR_ENV = "HF_REAL_TMPDIR"


def real_tmpdir() -> str:
    """The real system temp dir: the recorded one in a contained run, else gettempdir()."""
    return os.environ.get(REAL_TMPDIR_ENV) or tempfile.gettempdir()


# harmonic-forge#1529: a test run reads no instance.toml at all, on every
# machine -- exactly what CI sees. The runner points XDG_CONFIG_HOME at this
# absolute path, which is outside any checkout and is never created, so
# instance.py's reader finds no file. The runner never *supplies* config: a
# runner-written fixture is unreadable wherever TMPDIR has a `.git` ancestor
# (instance.py refuses those), so every variant of that design was a crash, a
# leaked developer root or a missing root. A test that needs a projects root
# declares its own (a monkeypatched module constant, or a per-test XDG fixture
# for a subprocess).
CONFIG_FREE_XDG = "/nonexistent/test-run-xdg-config"


def _config_free_xdg() -> str:
    """The config-free XDG dir, refused loudly if something now exists there."""
    if os.path.lexists(CONFIG_FREE_XDG):
        raise RuntimeError(
            f"run_tests: {CONFIG_FREE_XDG} exists; a test run must read no "
            "instance.toml, so remove it rather than let the suite read it")
    return CONFIG_FREE_XDG


@contextlib.contextmanager
def contained_tempdir(prefix: str = "hf-test-run-"):
    """harmonic-forge#1114: contain every temp file a test run creates.

    Creates one root under the current temp dir, points `TMPDIR`/`TMP`/`TEMP`
    and `tempfile.tempdir` at it, and on exit restores all of them and removes
    the root. Enter it before any test module is imported: several modules
    cache `tempfile.gettempdir()` at import time. On SIGTERM or SIGHUP the
    outermost one's handler removes the root and exits (harmonic-forge#1654).
    """
    real = real_tmpdir()
    config_free = _config_free_xdg()
    root = tempfile.mkdtemp(prefix=prefix)
    # harmonic-forge#1653: a LOCK_SH lease for the run's whole life. The temp
    # reaper (and systemd-tmpfiles) keeps a directory someone has flocked.
    lease = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(lease, fcntl.LOCK_SH)
    old_env = {name: os.environ.get(name) for name in (*TMP_ENV_VARS, REAL_TMPDIR_ENV,
                                                       "XDG_CONFIG_HOME")}
    os.environ["XDG_CONFIG_HOME"] = config_free
    old_cache = tempfile.tempdir
    os.environ[REAL_TMPDIR_ENV] = real
    os.environ["HEAVY_SLOT_DISABLE"] = "1"  # harmonic-forge#1271: tests never sit in the machine's real queue
    for name in TMP_ENV_VARS:
        os.environ[name] = root
    tempfile.tempdir = root
    saved: dict = {}
    try:
        run_signals.install(root, saved)  # filled as it goes: a partial install is undone
        yield Path(root)
    finally:
        try:
            shutil.rmtree(root, ignore_errors=True)  # first: a signal from here on finds nothing left
            for name, value in old_env.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            tempfile.tempdir = old_cache
            os.close(lease)
        finally:
            run_signals.restore(saved)  # only what this frame installed, even if a step above raised


@contextlib.contextmanager
def redirected_belt_candidates_dir(tmp_dir: Path):
    """harmonic-forge#691 preclose finding: `tools/gh/l2_post.py`'s belt-
    candidate recorder call (`candidate_store.record_candidate(...)`, no
    `base_dir`) always targets `candidate_store.DEFAULT_CANDIDATES_DIR` --
    the operator's real `~/.claude/state/belt/candidates/` -- unless a
    caller redirects it. `tools/gh/test_l2_post.py` drives `l2_post.main()`
    end to end through a successful post and does not mock this call, so
    every run of this suite writes a real file into the operator's live
    belt state unless something redirects the module's default first.

    This repo is deliberately pytest-free (harmonic-forge#293 -- see this
    file's own module docstring), so there is no conftest.py
    autouse-fixture choke point the way HRSE2's `scripts/conftest.py`
    provides for its pytest suite (see the companion vitalharmony/hrse#1926,
    `_belt_candidates_real_dir_untouched`). The root `conftest.py`
    (harmonic-forge#1906) carries only the `HARMONIC_FORGE_TESTING=1` export
    for a bare `python3 -m pytest` run, no fixture. `main()` below is this repo's
    actual single choke point instead -- `mise run check` and CI both call only
    this script, never a test file directly, and each process it runs tests in
    (one with `--one-by-one`, one per test file otherwise) comes through here -- so
    patching the one shared `candidate_store` module object for the
    duration of that one run covers every current and future test in the
    suite, whether or not the test itself imports `candidate_store`.

    Known residual gap, accepted rather than fixed here: invoking a single
    test file directly (e.g. `python3 tools/gh/test_l2_post.py`, which
    several files in this suite support via their own
    `if __name__ == "__main__"`) bypasses this script and is NOT covered --
    only runs through `tools/run_tests.py` are. Auditing every test file
    for that case individually is the wrong shape for this fix, the same
    reasoning the hrse#1926 comment gives for not auditing every caller of
    `l1_post`/`post_lane_discussion` instead of patching their one shared
    module.

    Module-attribute patching (not import-time patching of
    `l2_post.candidate_store`) because `l2_post.py` imports the module
    itself (`import candidate_store`), so `l2_post.candidate_store` and
    `sys.modules["candidate_store"]` are the same object -- patching the
    one shared attribute here is visible to every alias automatically.
    """
    forge_gh = Path(__file__).resolve().parent / "gh"
    if str(forge_gh) not in sys.path:
        sys.path.insert(0, str(forge_gh))
    import candidate_store  # harmonic-forge#1593: the writer; the belt reads it too
    import deferral_store
    original = candidate_store.DEFAULT_CANDIDATES_DIR
    original_deferrals = deferral_store.DEFAULT_CANDIDATES_DIR
    candidate_store.DEFAULT_CANDIDATES_DIR = tmp_dir
    #: harmonic-forge#1564: the deferral store's base, its `deferrals/` beside
    #: the candidates in the same redirect.
    deferral_store.DEFAULT_CANDIDATES_DIR = tmp_dir
    try:
        yield
    finally:
        candidate_store.DEFAULT_CANDIDATES_DIR = original
        deferral_store.DEFAULT_CANDIDATES_DIR = original_deferrals


#: A placeholder, never a credential: the identity probe is stubbed, so no
#: test sends it anywhere.
HERMETIC_LANE_TOKEN = "hermetic-lane-token"


@contextlib.contextmanager
def hermetic_lane_token():
    """harmonic-forge#1470: a test that sets LANE and drives an entrypoint's
    `main()` reaches `apply_project_identity`, which in a lane reads the lane
    slot's hosts.yml token and refuses without one. A developer machine has real
    `~/.config/gh-accounts/vitalharmony-lane<N>` slots; a CI runner has none, so
    those tests failed on CI only. Only a lane slot under the DEFAULT slot home
    with no token gets a placeholder here; a test that builds its own slot home
    (GH_ACCT_HOME) sees the real lookup, so its refusal cases still refuse."""
    sys.path.insert(0, str(ROOT / "onboard"))
    import manifest_identity

    real = manifest_identity._hosts_file_token
    default_home = Path.home() / ".config" / "gh-accounts"

    def token(slot: Path) -> str:
        found = real(slot)
        if (not found and Path(slot).parent == default_home
                and re.fullmatch(r"vitalharmony-lane[123]", Path(slot).name)):
            return HERMETIC_LANE_TOKEN
        return found

    manifest_identity._hosts_file_token = token
    try:
        yield
    finally:
        manifest_identity._hosts_file_token = real


@contextlib.contextmanager
def hermetic_identity_probe():
    """harmonic-forge#804: no test may reach a real GitHub for the identity probe.

    Every lane entrypoint now runs `gh api user` once per process (via
    `manifest_identity.apply_project_identity`) to confirm its slot's login. Tests that
    drive an entrypoint's `main()` end to end therefore made a real network call, and
    passed only on a machine that holds a real authenticated slot: on a CI runner (no
    token, no slot) 76 of them failed with "could not verify slot". This is the same
    single-choke-point reasoning as `redirected_belt_candidates_dir` above.

    Only the exact probe argv is answered, with the slot directory's own name (a slot is
    named for its account), so the check still sees "this slot authenticates as its
    account". Every other `subprocess.run` passes through, and a test that mocks
    `subprocess.run` or `_probe_login` itself replaces this stub for its own duration.
    """
    real = subprocess.run
    probe = ["gh", "api", "user", "--jq", ".login"]

    def run(argv, *args, **kwargs):
        if isinstance(argv, (list, tuple)) and list(argv) == probe:
            env = kwargs.get("env") or os.environ
            slot = env.get("GH_CONFIG_DIR", "")
            # harmonic-forge#1470: a lane slot (`<account>-lane<N>`) authenticates as its
            # account, and apply_project_identity now probes it inside a lane.
            login = re.sub(r"-lane[123]$", "", Path(slot).name)
            return subprocess.CompletedProcess(
                argv, 0, stdout=login + "\n", stderr="")
        return real(argv, *args, **kwargs)

    subprocess.run = run
    try:
        yield
    finally:
        subprocess.run = real


def build_suite() -> unittest.TestSuite:
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for name in TEST_DIRS:
        directory = ROOT / name
        if not directory.is_dir():
            continue
        # Tests import their subject by bare module name (`import gh_issue`),
        # so the directory has to be importable before discovery loads them.
        sys.path.insert(0, str(directory))
        suite.addTest(loader.discover(start_dir=str(directory), pattern=PATTERN))
    return suite


def build_module(module: str) -> unittest.TestSuite:
    """One module of the suite, with the imports it finds in a full run (harmonic-forge#2260)."""
    folders = [ROOT / name for name in TEST_DIRS if (ROOT / name).is_dir()]
    own = [f for f in folders if (f / (module.replace(".", "/") + ".py")).is_file()]
    for folder in (*folders, *own):
        sys.path.insert(0, str(folder))
    return unittest.TestLoader().loadTestsFromName(module)


def main(jobs: int = 0, only: str = "", count_file: str = "") -> int:
    """The one-by-one run. `jobs` runs one process per test file, that many at a time;
    `only` runs one module and writes how many tests it ran to `count_file`."""
    # harmonic-forge#1114: first statement, so the redirect precedes every
    # test-module import in build_suite() (module-level gettempdir() calls).
    with contained_tempdir() as root:
        return _run(root, jobs, only, count_file)


def _run(root: Path, jobs: int = 0, only: str = "", count_file: str = "") -> int:
    # harmonic-forge#826: hooks under test now archive what they prune. A test
    # run must never write into the operator's real telemetry archive, so the
    # whole run gets a throwaway root unless a test sets its own.
    # harmonic-forge#1114: a subdirectory of the per-run root, so it is removed
    # with it and no top-level `hf-telemetry-test-*` entry can escape.
    archive_root = root / "hf-telemetry-test"
    archive_root.mkdir()
    (archive_root / ".hf-telemetry-test-root").write_text("test archive root\n", encoding="utf-8")
    os.environ.setdefault("HARMONIC_FORGE_TELEMETRY_ARCHIVE", str(archive_root))
    # harmonic-forge#865: inherited by any writer a test spawns, which cannot
    # see this process's redirect or its loaded `unittest`.
    os.environ["HARMONIC_FORGE_TESTING"] = "1"
    # ... and failures go to a throwaway state dir, never the real failure log.
    # Forced, not setdefault: XDG_STATE_HOME is commonly already exported.
    os.environ["XDG_STATE_HOME"] = str(archive_root / "state")
    # harmonic-forge#1653: a suite calling tmp_sweep.main() never sweeps the real
    # ~/.cache/claude-tmp nor appends to the real reap log. Forced, like the above.
    os.environ["HF_TMP_REAP_LOG"] = str(archive_root / "tmp-reap" / "tmp-reap.jsonl")
    os.environ["HF_CLAUDE_TMP_ROOT"] = str(archive_root / "claude-tmp")
    # harmonic-forge#892: and every emitted event to a throwaway store. Forced,
    # not setdefault: before this, any test reaching `telemetry/emit.py` wrote
    # the operator's real store.
    os.environ["HARMONIC_FORGE_TELEMETRY_STORE"] = str(archive_root / "store")
    # harmonic-forge#2283: a check that a test runs never writes to CI's log file.
    os.environ.pop("CODE_CHECK_LOG", None)
    # harmonic-forge#1076: a suite calling a guarded tool's main() must neither
    # be refused nor write the session's real preflight receipts.
    os.environ["PREFLIGHT_RECEIPT_DIR"] = str(archive_root / "preflight")
    # harmonic-forge#2312: tests must never prune the operator's overlap rulings.
    os.environ["L1_POST_OVERLAP_RULINGS_DIR"] = str(archive_root / "overlap-rulings")
    os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
    # harmonic-forge#1466: the lane is session identity too. A lane's local
    # `mise run check` must judge the suite as CI does (no LANE), or tests that
    # point GH_CONFIG_DIR at a temp slot hit the lane-token rule.
    os.environ.pop("LANE", None)
    if only:
        result = _run_suite(build_module(only))
        Path(count_file).write_text(str(result.testsRun), encoding="utf-8")
        return 0 if result.wasSuccessful() else 1
    files = _test_files()
    if not files:
        print("[test] no test files found — refusing to report success", file=sys.stderr)
        return 2

    suite = build_suite()

    # A file present on disk but absent from the suite contributes nothing and
    # fails nothing -- it looks exactly like "all tests pass". Compare against
    # the modules the loader actually produced, NOT against another glob of
    # the same directory: two counts derived from one source always agree,
    # which is a check that cannot fail.
    missing = {p.stem for p in files} - _loaded_modules(suite)
    if missing:
        print(
            "[test] these test files exist but were not collected: "
            + ", ".join(sorted(missing)),
            file=sys.stderr,
        )
        return 2

    # harmonic-forge#1518: the checkout must come out of the run as it went in.
    untracked_before = untracked_snapshot.snapshot(ROOT.parent)
    if jobs:
        code, ran = parallel_tests.run(Path(__file__).resolve(), suite, root, jobs)
    else:
        result = _run_suite(suite)
        code, ran = 0 if result.wasSuccessful() else 1, result.testsRun
    code = untracked_snapshot.verdict(untracked_before, ROOT.parent, code)
    if code == 0:
        print(f"[test] OK — {ran} tests across {len(files)} files")
    return code


def _run_suite(suite: unittest.TestSuite) -> unittest.TestResult:
    with tempfile.TemporaryDirectory() as tmp:
        with redirected_belt_candidates_dir(Path(tmp) / "belt-candidates"), \
                hermetic_lane_token(), \
                hermetic_identity_probe():
            return unittest.TextTestRunner(verbosity=1).run(suite)


def command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Run every test in this repo, one process per test file.")
    how = parser.add_mutually_exclusive_group()
    how.add_argument("--one-by-one", action="store_true", help="one process, one test at a time")
    how.add_argument("--only", metavar="MODULE", default="", help="one test module; the parallel run starts these")
    parser.add_argument("--count-file", metavar="PATH", default="", help="with --only: where to write the test count")
    args = parser.parse_args(argv)
    if bool(args.only) != bool(args.count_file):
        parser.error("--only and --count-file go together")
    del sys.argv[1:]  # some tests read the arguments of the process they run in
    if args.only:
        return main(only=args.only, count_file=args.count_file)
    return main(jobs=0 if args.one_by_one else parallel_tests.JOBS)


if __name__ == "__main__":
    raise SystemExit(command(sys.argv[1:]))
