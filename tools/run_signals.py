"""SIGTERM and SIGHUP stop a contained test run cleanly (harmonic-forge#1654).

A `finally` does not run when a Python process dies of an unhandled SIGTERM or
SIGHUP, so a run ended by a Bash-tool timeout, `timeout`, or a closed terminal
left its `hf-test-run-*` root behind. `tools/run_tests.py`'s
`contained_tempdir()` installs `_stop` for its body: the handler stops the
children, removes the root itself, best effort, and ends the process with
`os._exit(128 + signum)`. Nothing is
raised, so no `except` in a test, in unittest or in a nested runner can
swallow the signal, and cleanup does not depend on reaching any `finally`
(the CPython signal docs advise against raising from handlers for exactly
this reason). Rules, from the sticky-wicket reforge:
- the handler ignores both signals first; a repeat landing before that still
  removes the root, and only the exit status then names the second signal;
- a forked child that inherited it dies of the signal as before, never
  touching the parent's live root;
- the main thread's direct children are killed and reaped before the root goes
  (harmonic-forge#2260), so none writes into it or outlives the run. The list
  comes from the kernel: a signal can land after a fork and before `Popen`
  knows the pid;
- a signal inherited as ignored (`nohup`) stays ignored;
- a nested `contained_tempdir()` finds `_stop` installed and leaves it alone;
  its root sits inside the outer one, so the outer cleanup removes both.

A root kept by a test's own permissions or by a still-running process is
left for #1653's reaper or tmpfiles aging (sticky-wicket PATCH).

Stated residual (sticky-wicket, pass 2): CPython runs a Python-level handler
only once the current C call returns, so a run whose main thread is stuck in a
C call that never checks signals is not stopped by SIGTERM or SIGHUP until that
call returns; SIGKILL then ends it and leaves its root for #1653's reaper.
After a SIGKILL the parallel run's children each finish their own file. Where the
kernel has no `/proc/<pid>/task/<tid>/children`, children are not stopped. A process
a child started can outlive it and write the run folder back; #1653's reaper
removes that.

Kept out of `run_tests.py`, which is already over R-0006's 300-line cap.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import threading
from pathlib import Path

SIGNALS = (signal.SIGTERM, signal.SIGHUP)
_OURS = "_hf_run_stop"  # marks a handler installed by install()


def install(root: str, saved: dict) -> None:
    """Install `_stop` for `root`, recording in `saved` each handler it replaces.

    `saved` is the caller's dict, filled one signal at a time before each
    replacement, so the caller's `finally` undoes a partial install (a SIGINT
    or an error between the two `signal.signal` calls) instead of leaving a
    stale `_stop` for a deleted root that a later run would take for an outer
    owner. Nothing is recorded when nested or off the main thread.
    """
    if threading.current_thread() is not threading.main_thread():
        return  # signal.signal works only on the main thread
    owner = os.getpid()

    def _stop(signum, _frame) -> None:
        for each in SIGNALS:
            signal.signal(each, signal.SIG_IGN)
        if os.getpid() != owner:  # a forked child: die of the signal, keep the parent's root
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
            return
        # Best effort, and it claims nothing: a root still held by a test's
        # permissions or written by a live process is left for #1653's reaper
        # or tmpfiles aging. No I/O here, so a full stdout pipe cannot block the
        # exit; a second signal re-entering before SIG_IGN still removes the
        # root, and only the exit status then names that second signal.
        try:
            with contextlib.suppress(OSError):
                listed = Path(f"/proc/self/task/{owner}/children")
                # Read again until it is empty: proc(5) says one read can miss a child.
                while children := [int(pid) for pid in listed.read_text().split()]:
                    for pid in children:
                        os.kill(pid, signal.SIGKILL)
                    for pid in children:
                        os.waitpid(pid, 0)  # never Popen.wait(): we may hold its lock
            shutil.rmtree(root, ignore_errors=True)
        finally:
            os._exit(128 + signum)  # even if the removal raised: never return with both signals ignored

    setattr(_stop, _OURS, True)
    for signum in SIGNALS:
        current = signal.getsignal(signum)
        if current is signal.SIG_IGN or getattr(current, _OURS, False):
            continue  # inherited as ignored, or an outer contained run owns it
        saved[signum] = current  # recorded first: restoring an unreplaced handler is harmless
        signal.signal(signum, _stop)


def restore(saved: dict) -> None:
    """Put back what install() replaced; a nested run replaced nothing."""
    for signum, handler in saved.items():
        # getsignal() returns None for a handler not installed from Python.
        signal.signal(signum, signal.SIG_DFL if handler is None else handler)
