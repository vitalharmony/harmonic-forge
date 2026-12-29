"""Run the full suite one process per test file, several at a time (harmonic-forge#2260).

`tools/run_tests.py` calls `run()` when it is started as a command. Its `main()` stays the
one-by-one run: tests, `tools/gate/touched_tests.py` and `--one-by-one` all use that.

The work list comes from the suite that discovery built, never from a list of files, so a
subfolder cannot be missed. Each child is `run_tests.py --only <module> --count-file <path>`:
the same setup as a full run, for one module. It writes how many tests it ran to that file,
because some tests print a `Ran N tests` line of their own. Its output is printed whole when
it ends, so two files never mix. `tools/runner/te_run.py` adds up the children's own `Ran N
tests` lines; nothing here prints another one.

Two unittest patterns pass one by one and fail the count check here: `setUpClass` raising
`SkipTest`, and a test class imported into a second test file. The suite uses neither.
"""

from __future__ import annotations

import collections
import contextlib
import ctypes
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

#: The parent, and the git, bash and gh stand-ins the tests start, use the rest of what
#: `heavy_slot.toml` reserves for a check.
JOBS = 4
#: The files that take longest, started first so that none is left running alone at the end.
#: Only the order depends on this; a name that is gone changes nothing. These are the files over
#: 50 seconds in a run of four at a time on 2026-12-29 (harmonic-forge#2260); the next is 26.
SLOW_FIRST: tuple[str, ...] = (
    "test_lane_launchers", "test_hook_crash_contract", "test_cross_family_call",
    "test_preclose_passes", "test_lane1_rebase", "test_te_run",
)
POLL_SECONDS = 0.02


def end_with_parent() -> None:
    """Ask Linux to stop this child when its parent dies, however it dies: the parent's own
    signal handler exits at once and runs no `finally` (`run_signals.py`). Linux only."""
    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL(None).prctl(1, signal.SIGTERM)  # 1 is PR_SET_PDEATHSIG


def tests_by_module(suite: unittest.TestSuite) -> collections.Counter[str]:
    """How many tests discovery found in each module. A module that did not import is
    counted under its own name, so its child fails on the import."""
    counts: collections.Counter[str] = collections.Counter()
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            counts.update(tests_by_module(item))
        elif type(item).__module__ == "unittest.loader":
            counts[item._testMethodName] += 1
        else:
            counts[type(item).__module__] += 1
    return counts


def ordered(modules: list[str]) -> list[str]:
    """The slowest first, then the rest as discovery gave them."""
    rank = {name: index for index, name in enumerate(SLOW_FIRST)}
    return sorted(modules, key=lambda name: rank.get(name, len(rank)))


class Child:
    """One module's process, with its output and its count in files under `folder`."""

    def __init__(self, runner: Path, module: str, folder: Path) -> None:
        self.module = module
        self.count_file = folder / f"{module}.count"
        self.log = (folder / f"{module}.log").open("w+b")
        self.started = time.monotonic()
        self.process = subprocess.Popen(
            [sys.executable, str(runner), "--only", module, "--count-file", str(self.count_file)],
            stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT)

    def show(self) -> None:
        self.log.seek(0)
        output = self.log.read()
        self.log.close()
        sys.stdout.write(output.decode("utf-8", "replace"))
        print(f"[test] {self.module}: {time.monotonic() - self.started:.1f}s", flush=True)

    def ran(self) -> int | None:
        """How many tests it ran, or None when it left no count."""
        try:
            return int(self.count_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def problems(self, expected: int) -> list[str]:
        found = []
        ran = self.ran()
        if ran is None:
            found.append(f"{self.module} left no test count")
        elif ran != expected:
            found.append(f"{self.module} ran {ran} tests, and discovery found {expected}")
        if self.process.returncode:
            found.append(f"{self.module} exited {self.process.returncode}")
        return found


def run(runner: Path, suite: unittest.TestSuite, root: Path, jobs: int = JOBS) -> tuple[bool, int]:
    """Run every module of `suite`. Returns (all passed, tests run)."""
    expected = tests_by_module(suite)
    waiting = collections.deque(ordered(list(expected)))
    running: list[Child] = []
    problems: list[str] = []
    total = 0
    folder = Path(tempfile.mkdtemp(prefix="parallel-", dir=root))
    try:
        while waiting or running:
            while waiting and len(running) < jobs:
                running.append(Child(runner, waiting.popleft(), folder))
            ended = [child for child in running if child.process.poll() is not None]
            if not ended:
                time.sleep(POLL_SECONDS)
            for child in ended:
                running.remove(child)
                child.show()
                total += child.ran() or 0
                problems += child.problems(expected[child.module])
    finally:
        for child in running:
            child.process.terminate()
        for child in running:
            child.process.wait()
            child.log.close()
    # The check above covers the children that were started. This one catches a module that never was.
    if total != sum(expected.values()):
        problems.append(f"{total} tests ran, and discovery found {sum(expected.values())}")
    for line in problems:
        print(f"[test] FAIL: {line}", file=sys.stderr)
    return not problems, total
