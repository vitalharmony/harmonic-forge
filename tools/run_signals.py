"""SIGTERM and SIGHUP stop a contained test run cleanly (harmonic-forge#1654).

A `finally` does not run when a Python process dies of an unhandled SIGTERM or
SIGHUP, so a run ended by a Bash-tool timeout, `timeout`, or a closed terminal
left its `hf-test-run-*` root behind. `tools/run_tests.py`'s
`contained_tempdir()` installs `_stop` for its body: the handler removes the
root itself and ends the process with `os._exit(128 + signum)`. Nothing is
raised, so no `except` in a test, in unittest or in a nested runner can
swallow the signal, and cleanup does not depend on reaching any `finally`
(the CPython signal docs advise against raising from handlers for exactly
this reason). Rules, from the sticky-wicket reforge:
- the handler ignores both signals first, so a repeat cannot interrupt it;
- a forked child that inherited it dies of the signal as before, never
  touching the parent's live root;
- a signal inherited as ignored (`nohup`) stays ignored;
- a nested `contained_tempdir()` finds `_stop` installed and leaves it alone;
  its root sits inside the outer one, so the outer cleanup removes both.

Kept out of `run_tests.py`, which is already over R-0006's 300-line cap.
"""

from __future__ import annotations

import os
import shutil
import signal
import sys
import threading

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
        shutil.rmtree(root, ignore_errors=True)
        try:  # the handler never raises: a closed stream must not skip the exit
            sys.stdout.flush()
            print(f"[test] stopped by signal {signum}; per-run root removed", file=sys.stderr, flush=True)
        except Exception:  # noqa: BLE001
            pass
        os._exit(128 + signum)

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
