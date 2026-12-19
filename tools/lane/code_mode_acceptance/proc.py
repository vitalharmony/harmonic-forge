"""Subprocess and /proc helpers for the Code Mode acceptance driver (harmonic-forge#1644)."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path


def run(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
    """`subprocess.run`, captured, text, unchecked, with a 120 s default timeout."""
    kwargs.setdefault("capture_output", True)
    kwargs.setdefault("text", True)
    kwargs.setdefault("check", False)
    kwargs.setdefault("timeout", 120)
    return subprocess.run(argv, **kwargs)


def cmdline(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        return ""


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError, TypeError):
        return False


def session_pids(session_ids: list[str]) -> set[int]:
    """Every process whose command line carries `--session-id <uuid>`."""
    me = os.getpid()
    found = set()
    for entry in os.listdir("/proc"):
        if entry.isdigit() and int(entry) != me:
            line = cmdline(int(entry))
            if any(f"--session-id {sid}" in line for sid in session_ids):
                found.add(int(entry))
    return found
