"""Single-use consent tickets for a close or merge through the gh shim
(harmonic-forge#1577 AC5, Scope C; key reforged after preclose pass 2).

`batch_gate` (the PreToolUse hook that allows or asks on every `gh issue
close`/`gh pr merge`) mints one ticket per target it can bind when it allows
or asks; `close_gate.shim_verdict` spends one before a lane's close or merge
runs.

Both sides compute the key from the command's own words and nothing else
(sticky-wicket REFORGE, issuecomment-7557314120): a target binds only when its
argv carries a literal number and an explicit `-R owner/repo`. No side reads
the checkout's remote, a session id, or a directory change, so the two sides
cannot disagree about which target a ticket is for. `-R` overrides the cwd and
`GH_REPO` for gh itself. Any other spelling (a bare number, a URL target,
`--hostname`, a non-home repo, an issue REST mutation, a wrapper) has no
ticket and is refused with the bound retype form.

A ticket is a file `<state>/<owner>__<repo>_<number>_<kind>.json` holding its
expiry (TTL 60 minutes, minted when the hook allows or asks, so the clock runs
while the operator answers) and the digest of the exact gh argv the hook
approved (reforge pass 1 fixes). Spending renames it to a unique `.spent-*`
name first, so two spenders cannot both win, then checks the expiry and the
argv digest. The shim spends at its first decision for the target, before any
other gate, so a call the shim then refuses has used its ticket, and a call
with other flags (`--admin`, no `--match-head-commit`) consumes and voids it.

A ticket lives for one Bash call: on every Bash PreToolUse, batch_gate voids
the tickets that session's earlier calls minted (`void_session`) before it
decides. A ticket minted for a call a sibling hook then denies, or for an ask
the operator declines, is gone before the session's next call runs, so an
unhookable spelling (`G=gh; $G ...`) in a later call finds none. The session id
only scopes that voiding: the shim never reads it, so the key stays the
command's words.

Accepted residuals: a same-user process can write a ticket file (a); a ticket
is live from its ask until the session's next Bash PreToolUse, so a process of
another session, or a tool the Bash hook does not see (Monitor), could spend
it with the identical argv inside that window (b, narrowed from "for its
TTL"); an approval given more than 60 minutes after the ask is refused and
retyped (c, fails closed); a close or merge in a call that runs in the
background, or alongside a parallel Bash call, can find its ticket voided by
the next call's hook and is refused (d, fails closed: retype it in its own Bash
call).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path

TTL_S = 60 * 60
KINDS = ("issue", "pr")


def state_dir() -> Path:
    return Path(os.environ.get("HF_CONSENT_DIR") or Path.home() / ".claude" / "state" / "consent")


class TicketError(ValueError):
    """A ticket key that cannot name a file safely."""


def _path(repo: str, number: int | str, kind: str, root: Path | None = None) -> Path:
    owner, _, name = (repo or "").lower().partition("/")
    if not (re.fullmatch(r"[a-z0-9][a-z0-9-]*", owner) and re.fullmatch(r"[a-z0-9._-]+", name)
            and name not in (".", "..")):
        raise TicketError(f"repo {repo!r} is not owner/name")
    if not re.fullmatch(r"[1-9][0-9]{0,9}", str(number)):
        raise TicketError(f"number {number!r} is not an issue or PR number")
    if kind not in KINDS:
        raise TicketError(f"kind {kind!r} is not one of {KINDS}")
    return (root or state_dir()) / f"{owner}__{name}_{int(number)}_{kind}.json"


def argv_digest(argv) -> str:
    """The digest a ticket binds: the gh argv after the program name, word for
    word (reforge pass 1 fixes). The hook computes it from the approved
    command's words and the shim from the argv gh receives."""
    joined = "\x00".join(str(word) for word in argv)
    return hashlib.sha256(joined.encode("utf-8", "surrogateescape")).hexdigest()


def mint(repo: str, number: int | str, kind: str, argv, *, session: str | None = None,
         now: float | None = None, root: Path | None = None) -> Path:
    """Write (or refresh) the ticket for one target and the exact `argv` approved
    for it; returns its path. `session` only scopes `void_session`."""
    path = _path(repo, number, kind, root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    minted = time.time() if now is None else now
    body = {"repo": repo.lower(), "number": int(number), "kind": kind,
            "argv": argv_digest(argv), "session": session or "",
            "minted": minted, "expires": minted + TTL_S}
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, json.dumps(body).encode())
    finally:
        os.close(fd)
    os.replace(tmp, path)
    return path


def spend(repo: str, number: int | str, kind: str, argv, *, now: float | None = None,
          root: Path | None = None) -> bool:
    """True once for a live ticket for this target minted for exactly `argv`;
    False otherwise (no ticket, an expired one, another argv, or a bad key). Any
    ticket for the target is consumed either way, so a mismatched call voids it."""
    try:
        path = _path(repo, number, kind, root)
    except TicketError:
        return False
    spent = path.with_name(f"{path.name}.spent-{uuid.uuid4().hex}")
    try:
        os.rename(path, spent)
    except OSError:
        return False
    try:
        body = json.loads(spent.read_text())
    except (OSError, ValueError):
        return False
    current = time.time() if now is None else now
    return (isinstance(body, dict) and body.get("repo") == repo.lower() and body.get("number") == int(number)
            and body.get("kind") == kind and body.get("argv") == argv_digest(argv)
            and isinstance(body.get("expires"), (int, float)) and current <= body["expires"])


def void_session(session: str | None, *, root: Path | None = None) -> int:
    """Void every ticket `session`'s earlier Bash calls minted; returns how many.
    batch_gate runs this first on every Bash PreToolUse, so a ticket lives only
    until the session's next call (reforge pass 1 fixes, survivor 1)."""
    directory = root or state_dir()
    want = session or ""
    voided = 0
    try:
        candidates = [p for p in directory.iterdir() if p.name.endswith(".json") and not p.name.startswith(".")]
    except OSError:
        return 0
    for path in candidates:
        try:
            body = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(body, dict) or body.get("session", "") != want:
            continue
        try:
            os.rename(path, path.with_name(f"{path.name}.void-{uuid.uuid4().hex}"))
            voided += 1
        except OSError:
            continue
    return voided


def required(env: dict[str, str]) -> bool:
    """A close or merge through the shim needs a ticket when the process is in a
    lane (LANE 1-3) or names a lane slot (GH_CONFIG_DIR basename
    `<account>-lane<N>`), whether or not GH_TOKEN was already set (AC5)."""
    if env.get("LANE") in ("1", "2", "3"):
        return True
    config_dir = env.get("GH_CONFIG_DIR") or ""
    return re.fullmatch(r".+-lane[123]", os.path.basename(os.path.normpath(config_dir))) is not None


def named_repo(tokens: list[str] | tuple[str, ...], repo: str | None) -> bool:
    """True when the argv names `repo` itself with `-R`/`--repo` (`-R X`,
    `-RX`, `--repo X`, `--repo=X`; an optional `github.com/` host prefix).
    The gate's repo can also come from `GH_REPO`; only a repo written in the
    command binds a ticket (harmonic-forge#1577 reforge)."""
    if not repo:
        return False
    want = repo.lower()
    words = list(tokens)
    for i, word in enumerate(words):
        if word == "--":
            break
        if word in ("-R", "--repo"):
            value = words[i + 1] if i + 1 < len(words) else ""
        elif word.startswith("--repo="):
            value = word[len("--repo="):]
        elif word.startswith("-R") and len(word) > 2:
            value = word[2:]
        else:
            continue
        value = value.lower()
        if value in (want, f"github.com/{want}"):
            return True
    return False


def targets(command: str) -> list[tuple[str, int, str, tuple[str, ...]]]:
    """`(repo, number, kind, argv)` for every close and merge in `command` that the
    shared classifier binds (`gh_argv_adapters.classify`, the grammar the shim's
    gate reads), whose number is written as a literal argument and whose repo is
    named with `-R` in the same argv (`named_repo`), home project or not. `argv`
    is the segment's words after `gh`, the argv the ticket binds.
    Anything else binds nothing: the cwd is never read, so no directory change
    can move a ticket to another repo (harmonic-forge#1577 reforge)."""
    import batch_auth  # noqa: PLC0415
    import gh_argv_adapters  # noqa: PLC0415
    try:
        segments = batch_auth.command_segments(command)
    except ValueError:
        return []
    found: list[tuple[str, int, str, tuple[str, ...]]] = []
    for raw in segments:
        tokens = batch_auth.strip_invocation_prefix(raw)
        result = gh_argv_adapters.classify(list(tokens))
        if result.outcome != gh_argv_adapters.BOUND or result.kind not in ("issue", "pr"):
            continue
        number = str(result.number or "")
        if not number.isdigit() or number not in tokens:
            continue
        repo = result.repo
        if not named_repo(tokens, repo):
            continue
        # Every named repo mints, home project or not: a cross-account repo
        # (K/Y/D/P) is closed and merged under the same consent as a home one
        # (harmonic-forge#1577 reforge pass 1, survivor 4, operator ruling).
        found.append((repo, int(number), result.kind, tuple(tokens[1:])))
    return found
