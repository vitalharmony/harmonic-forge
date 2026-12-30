"""harmonic-forge#1216: a lane cannot blindly repeat a command that just failed.

Shared by `record_failed_command.py` (PostToolUseFailure, Bash) and
`block_blind_repeat.py` (PreToolUse, Bash).

The key is a digest of the literal command string plus the state it ran
against: cwd, git HEAD, the working tree's content (`git diff HEAD` plus
untracked file contents), and the files the command names, inside the repo or
not. Those are found by splitting the command on spaces, with no shell grammar.
A wrong split can only allow: it adds to the key, and a longer key never makes
two different states equal. This replaces the ruling in harmonic-forge#1216
comment 6460596406, which the operator reversed on 2026-12-30
(harmonic-forge#2323). The only command it can refuse is still a byte-identical
repeat inside the TTL. It is a speed bump, not enforcement: changing one byte
clears it.

Size analysis: one responsibility, what makes a retry the same as the failure
before it. It is better kept together than split because `record` and `refusal`
must build the same key, and most of this header states the guard's limits.

Limits of the named files, by design (harmonic-forge#2323):
- A path is not seen when it has a space in it, comes from a variable, or is
  joined to shell punctuation or an assignment (`>path`, `path;`, `@path`,
  `NAME=path`, `(tool path)`).
- A relative path after a `cd` inside the command is not seen: words are joined
  to the folder the call started in.
- A file edited while the failing command was still running is recorded in its
  edited state.
- A read that hangs in the kernel, on a stalled network mount for example, is
  not stopped by the time budget. Untracked-file hashing has the same limit.

`git status --porcelain` is deliberately not the tree key: re-editing an
already-modified file does not change it, so a real fix would be refused.

Fail-open everywhere (AC6): any store, git or parse error allows. A cwd
outside a git repo is neither recorded nor refused. No session id, no effect.

harmonic-forge#1608 P1: the PreToolUse handler carries `onFailure: "block"`,
so a hook timeout is a refusal. `refusal()` therefore does no git work unless
it has to: records outside the TTL are dropped first, then a live record must
match a cheap key (`ck`, a digest of command and cwd) before the slow tree
digest runs, and the tree digest itself stops inside `STATE_BUDGET_SECONDS`
(under the handler's 5 s timeout) and allows on overrun. Untracked files are
hashed in `HASH_CHUNK_BYTES` chunks with the deadline checked on each chunk,
so one large file cannot run past the budget either.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

TTL_SECONDS = 300
STALE_FILE_SECONDS = 24 * 60 * 60
#: AC3: one unchanged retry, matched by exact whole-string equality only.
FLAKY_COMMANDS = ("mise run check", "mise run check-full")
#: harmonic-forge#1750: a whole-line marker a failing tool prints as its last
#: line when the refusal's fix is GitHub state this guard cannot see (a board
#: field, a milestone). A failure whose output carries it as a whole line earns
#: one identical rerun, the same bound as a flaky command's. Never read from
#: the incoming command text.
REMOTE_FIX_MARKER = ("[remote-state fix] The fix for this refusal is GitHub state the repeat "
                     "guard cannot see; one unchanged rerun is allowed (harmonic-forge#1750).")
STORE_ENV = "BLIND_REPEAT_DIR"
#: harmonic-forge#1608 P1: total wall clock for one state_key, under the 5 s handler timeout.
STATE_BUDGET_SECONDS = 3.5
#: harmonic-forge#1608 P1: untracked files are hashed in chunks of this size, deadline checked per chunk.
HASH_CHUNK_BYTES = 1 << 20


def store_dir() -> Path:
    override = os.environ.get(STORE_ENV)
    return Path(override) if override else Path.home() / ".claude" / "state" / "blind-repeat"


def session_file(session: str) -> Path:
    return store_dir() / f"{hashlib.sha256(session.encode()).hexdigest()[:32]}.jsonl"


def cheap_key(command: str, cwd: str) -> str:
    """harmonic-forge#1608 P1: command plus resolved cwd, no git and no tree read."""
    return hashlib.sha256(command.encode() + b"\0" + os.path.realpath(cwd).encode()).hexdigest()


def _git(cwd: str, *args: str, timeout: float = 3) -> bytes | None:
    if timeout <= 0:
        return None
    try:
        done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _open_for_hash(path: Path):
    """The binary stream `_hash_file` reads; a seam so a test can make it slow."""
    return path.open("rb")


def _hash_file(path: Path, deadline: float) -> bytes | None:
    """sha256 of one file, read in chunks; None on a read error or once the
    shared deadline passes (harmonic-forge#1608 pitch change 2: one large
    untracked file must not run past the budget)."""
    digest = hashlib.sha256()
    try:
        with _open_for_hash(path) as stream:
            while True:
                if time.monotonic() >= deadline:
                    return None
                chunk = stream.read(HASH_CHUNK_BYTES)
                if not chunk:
                    return digest.digest()
                digest.update(chunk)
    except OSError:
        return None


def _named_words(command: str) -> list[str]:
    """The words of a command that may name a file, split on whitespace only
    (harmonic-forge#2323). `--option=value` gives the value."""
    words = []
    for word in command.split():
        word = word.strip("'\"")
        if word.startswith("-") and "=" in word:
            word = word.split("=", 1)[1].strip("'\"")
        if word:
            words.append(os.path.expanduser(word))
    return words


def state_key(command: str, cwd: str, budget: float = STATE_BUDGET_SECONDS) -> str | None:
    """The digest of command, repo state and the files the command names, or
    None outside a git repo.

    harmonic-forge#1608 P1: every git read and file hash shares one wall-clock
    budget; running out of it means the tree is undecidable, so None (allow).
    """
    deadline = time.monotonic() + budget

    def git(where: str, *args: str) -> bytes | None:
        return _git(where, *args, timeout=deadline - time.monotonic())

    head = git(cwd, "rev-parse", "HEAD")
    if head is None:
        return None
    digest = hashlib.sha256()
    for part in (command.encode(), os.path.realpath(cwd).encode(), head.strip()):
        digest.update(part + b"\0")
    # pass 1 survivor 2: a git read that fails or times out means the tree is
    # undecidable, so there is no key (allow), never an empty-digest key.
    toplevel = git(cwd, "rev-parse", "--show-toplevel")
    if toplevel is None or not toplevel.strip():
        return None
    root = toplevel.strip().decode()
    # pass 2 survivor 1: both reads run from the repo top, so untracked paths
    # are top-relative and cover the whole tree, whatever the cwd.
    diff = git(root, "diff", "HEAD", "--binary")
    if diff is None:
        return None
    untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    if untracked is None:
        return None
    digest.update(diff)
    for name in sorted(n for n in untracked.split(b"\0") if n):
        if time.monotonic() >= deadline:
            return None  # harmonic-forge#1608 P1: out of budget, undecidable tree
        digest.update(name + b"\0")
        # pass 2 survivor 1: an unreadable file is an undecidable tree; #1608
        # pitch change 2: so is one whose hash would run past the deadline.
        file_digest = _hash_file(Path(root) / name.decode(), deadline)
        if file_digest is None:
            return None
        digest.update(file_digest)
    for word in _named_words(command):  # harmonic-forge#2323
        if time.monotonic() >= deadline:
            return None
        named = os.path.join(cwd, word)
        if os.path.isfile(named):
            file_digest = _hash_file(Path(named), deadline)
            if file_digest is None:
                return None
            digest.update(os.fsencode(named) + b"\0" + file_digest)
        elif "/" in word and not os.path.exists(named):
            digest.update(os.fsencode(named) + b"\0absent\0")  # shorter than any file digest
    return digest.hexdigest()


def _first_failure_line(payload: dict) -> str:
    response = payload.get("tool_response")
    candidates = [payload.get("error"),
                  response.get("stderr") if isinstance(response, dict) else response]
    # The documented PostToolUseFailure payload carries `error`, e.g.
    # "Exit code 1\nError: Cannot find module 'express'": the exit-code line
    # says nothing the refusal does not already, so the first other line wins.
    for text in candidates:
        if isinstance(text, str) and text.strip():
            lines = [ln for ln in text.strip().splitlines() if ln.strip()]
            useful = [ln for ln in lines if not ln.startswith("Exit code ")]
            return (useful or lines)[0][:200]
    return ""


def _declares_remote_fix(payload: dict) -> bool:
    """harmonic-forge#1750: True only when the failure's output (the same two
    candidates `_first_failure_line` reads) has a line equal to
    `REMOTE_FIX_MARKER` after rstrip(); an indented echo, such as a diff
    line, never counts. Stdout and stderr interleave and later output may
    follow it, so any whole line counts; a substring never does.
    Any fault reads as False (no rerun earned)."""
    try:
        response = payload.get("tool_response")
        candidates = [payload.get("error"),
                      response.get("stderr") if isinstance(response, dict) else response]
        return any(isinstance(text, str)
                   and any(line.rstrip() == REMOTE_FIX_MARKER for line in text.splitlines())
                   for text in candidates)
    except Exception:  # a fault grants nothing (AC5)
        return False


def _live(records: list[dict], now: float) -> list[dict]:
    return [r for r in records
            if isinstance(r, dict) and isinstance(r.get("t", 0), (int, float))
            and now - r.get("t", 0) < TTL_SECONDS]


def _read(path: Path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def record(payload: dict, now: float | None = None) -> None:
    session = payload.get("session_id") or ""
    command = (payload.get("tool_input") or {}).get("command") or ""
    cwd = payload.get("cwd") or ""
    if not session or not command or not cwd:
        return
    key = state_key(command, cwd)
    if key is None:
        return
    now = time.time() if now is None else now
    path = session_file(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    # harmonic-forge#1750 pitch change 1: the rerun bound does not slide. A
    # remote-fix failure earns its rerun only when no live record has this
    # key, so an allowed rerun that fails again never re-arms another one
    # when the first record expires.
    # Preclose pass 1: every earlier remote grant in the session file counts,
    # live or expired, so a rerun that fails after the first record's TTL (or
    # a command that runs longer than the TTL) never re-arms another rerun.
    # Preclose pass 2 (sticky-wicket PATCH): only a record that itself earned
    # the rerun counts; an earlier unmarked failure of the key does not.
    # Residual: a marked failure that expired unused still spends the key's
    # rerun for the session (telling it apart would need new state, R-0381).
    remote = _declares_remote_fix(payload) and not any(
        isinstance(r, dict) and r.get("key") == key and r.get("remote") is True
        for r in _read(path))
    # pass 1 survivor 3: one O_APPEND write per record, never a
    # read-modify-replace, so concurrent failures cannot overwrite each other.
    # Expired records are filtered at read time (refusal); a session's file is
    # removed by the stale-file prune below once the session has ended.
    line = json.dumps({"key": key, "ck": cheap_key(command, cwd), "t": now,
                       "line": _first_failure_line(payload),
                       "flaky": command in FLAKY_COMMANDS, "remote": remote}) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)
    for other in store_dir().glob("*.jsonl"):  # AC7: other sessions' stale files
        try:
            if other != path and now - other.stat().st_mtime > STALE_FILE_SECONDS:
                other.unlink()
        except OSError:
            pass


def refusal(payload: dict, now: float | None = None) -> str | None:
    session = payload.get("session_id") or ""
    command = (payload.get("tool_input") or {}).get("command") or ""
    cwd = payload.get("cwd") or ""
    if not session or not command or not cwd:
        return None
    now = time.time() if now is None else now
    # harmonic-forge#1608 P1: the TTL filter and the cheap-key match run before
    # any git call; a record with no `ck` (written before #1608) never matches.
    ck = cheap_key(command, cwd)
    live = [r for r in _live(_read(session_file(session)), now) if r.get("ck") == ck]
    if not live:
        return None
    key = state_key(command, cwd)
    if key is None:
        return None
    hits = [r for r in live if r.get("key") == key]
    if not hits:
        return None
    # AC3 (#1216): one unchanged retry of a declared flaky command; #1750: one
    # of a failure that declared a GitHub-state fix. One rerun either way, never
    # two: the bound is the single hit. `is True` so a malformed value grants nothing.
    if len(hits) == 1 and (command in FLAKY_COMMANDS or hits[0].get("remote") is True):
        return None
    last = hits[-1]
    ago = int(now - last.get("t", now))
    why = f": {last['line']}" if last.get("line") else ""
    return (f"This exact command failed {ago}s ago against the same HEAD and tree{why}. "
            "Read what it requires and change something (the command, the code, or the state) "
            f"before running it again; an unchanged repeat is refused for {TTL_SECONDS}s "
            "(harmonic-forge#1216, R-0419).")
