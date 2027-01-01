#!/usr/bin/env python3
"""Each guard records its own refusals (harmonic-forge#1782).

A refusal names no script: Claude Code's records hold the event and the
matcher, never the guard. So every PreToolUse and Stop guard prints its answer
through `emit()`, which prints it exactly as `print(json.dumps(...))` did and
then, when the answer refuses, appends one row to
`~/.claude/state/refusals/refusals.jsonl`:

    ts, guard, decision, event, repo, lane, tool, session, tuid

`session` and `tuid` are `decision_row.digest()` of the raw ids, the same
scramble the precheck gate's log uses, so a reader joins a row to a transcript
by digesting that transcript's id. A row never holds a command, a prompt, a
tool's input or the refusal's reason.

The answer is always out first, so a record can never change it. Two rows for
one call are correct when two registrations or two guards refuse it: count
calls by `tuid`. Nothing prunes the log. A write cut short, as by a full disk,
also spoils the row after it, so a reader skips a line it cannot parse.
`test_refusal_record.py` fails when a guard prints an answer any other way.

At load this imports only `json` and `sys`: guards that must keep working when
a shared module is broken import it at their refusal.
"""
from __future__ import annotations

import json
import sys


def refusal(output: object) -> str | None:
    """`deny`, `ask` or `block` when this hook answer refuses, else None."""
    if not isinstance(output, dict):
        return None
    inner = output.get("hookSpecificOutput")
    decision = inner.get("permissionDecision") if isinstance(inner, dict) else None
    if decision in ("deny", "ask"):
        return decision
    return "block" if output.get("decision") == "block" else None


def emit(guard: str, payload: object, output: object) -> None:
    """Print a guard's answer; then, if it refuses, record it under `guard`, the
    permanent name of the guard whose rule refused. `payload` is the hook's
    parsed stdin, or None when there is none."""
    print(json.dumps(output))
    try:
        decision = refusal(output)
        if decision is None:
            return
        sys.stdout.flush()
        _record(guard, payload, decision)
    except BaseException:  # the answer is out; a caller that catches one would print a second
        return


def _record(guard: str, payload: object, decision: str) -> None:
    import os
    import time
    from pathlib import Path

    here = Path(__file__).resolve().parent
    for folder in (here, here.parent / "precheck"):
        if str(folder) not in sys.path:
            sys.path.append(str(folder))
    import decision_row

    path = Path.home() / ".claude" / "state" / "refusals" / "refusals.jsonl"
    if _test_targets_real_log(path):
        return
    fields = payload if isinstance(payload, dict) else {}

    def text(key: str) -> str | None:
        value = fields.get(key)
        return value if isinstance(value, str) else None

    decision_row.append(path, {
        "ts": time.time(), "guard": guard, "decision": decision,
        "event": text("hook_event_name"), "repo": _repo(text("cwd")),
        "lane": os.environ.get("LANE") or None, "tool": text("tool_name"),
        "session": decision_row.digest(text("session_id")),
        "tuid": decision_row.digest(text("tool_use_id"))}, regular_only=True)


def _test_targets_real_log(path) -> bool:
    """`gate_receipt._test_targets_real_store`'s rule: a test never appends to
    the account's real log, found from the password database so it does not move
    with `$HOME`. A guard that a test starts is known only by the inherited
    `HARMONIC_FORGE_TESTING=1`, which the test runner sets, and so does each
    test file that starts one when it is run directly."""
    import os
    import pwd
    from pathlib import Path

    if "unittest" not in sys.modules and os.environ.get("HARMONIC_FORGE_TESTING") != "1":
        return False
    real = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".claude" / "state" / "refusals" / "refusals.jsonl"
    try:
        return path.resolve() == real.resolve()
    except OSError:
        return True


def _repo(cwd: str | None) -> str | None:
    """The registered repo the session stands in, or None. Starts no process.

    A per-issue worktree sits outside every registered checkout, so on a miss
    the lookup runs again on the main checkout its `.git` file names."""
    try:
        from pathlib import Path

        import hook_identity

        where = Path(cwd) if cwd else Path.cwd()
        found = hook_identity.repo_from_checkout(where)
        if found:
            return found
        for folder in (where, *where.parents):
            marker = folder / ".git"
            if marker.is_file():
                line = marker.read_text(encoding="utf-8").strip()
                # <main checkout>/.git/worktrees/<name>
                target = (folder / line.removeprefix("gitdir:").strip()).resolve()
                if target.parent.name != "worktrees" or target.parents[1].name != ".git":
                    return None
                return hook_identity.repo_from_checkout(target.parents[2])
            if marker.exists():
                return None
        return None
    except BaseException:  # the repo is one field; its failure never loses the row
        return None
