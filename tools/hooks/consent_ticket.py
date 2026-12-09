"""Single-use consent tickets for a close or merge through the gh shim
(harmonic-forge#1577 AC5, Scope C).

`batch_gate` (the PreToolUse hook that allows or asks on every `gh issue
close`/`gh pr merge`) mints one ticket per target it can bind when it allows
or asks; `close_gate.shim_verdict` spends one before a lane's close or merge
runs. A close or merge whose spelling `batch_gate` cannot bind (a URL target,
`--hostname`, a non-home repo, a `cd X &&` prefix that moves the shim's cwd,
an issue REST mutation, a wrapper) therefore has no ticket and is refused
with the bound retype form.

A ticket is a file `<state>/<session>_<owner>__<repo>_<number>_<kind>.json`
holding its expiry (TTL 15 minutes, handoff assumption 5: a ticket minted on
an `ask` exists before the operator answers). Spending renames it to a unique
`.spent-*` name first, so two spenders cannot both win, then checks the
expiry. Accepted residuals (handoff): a same-user process can write a ticket
file (a), and a declined ask leaves its ticket live for its TTL, spendable
only by the same session (b).
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path

TTL_S = 15 * 60
KINDS = ("issue", "pr")


def state_dir() -> Path:
    return Path(os.environ.get("HF_CONSENT_DIR") or Path.home() / ".claude" / "state" / "consent")


class TicketError(ValueError):
    """A ticket key that cannot name a file safely."""


def _path(session: str, repo: str, number: int | str, kind: str, root: Path | None = None) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9-]{1,128}", session or ""):
        raise TicketError(f"session id {session!r} is not a plain id")
    owner, _, name = (repo or "").lower().partition("/")
    if not (re.fullmatch(r"[a-z0-9][a-z0-9-]*", owner) and re.fullmatch(r"[a-z0-9._-]+", name)
            and name not in (".", "..")):
        raise TicketError(f"repo {repo!r} is not owner/name")
    if not re.fullmatch(r"[1-9][0-9]{0,9}", str(number)):
        raise TicketError(f"number {number!r} is not an issue or PR number")
    if kind not in KINDS:
        raise TicketError(f"kind {kind!r} is not one of {KINDS}")
    return (root or state_dir()) / f"{session}_{owner}__{name}_{int(number)}_{kind}.json"


def mint(session: str, repo: str, number: int | str, kind: str, *, now: float | None = None,
         root: Path | None = None) -> Path:
    """Write (or refresh) the ticket for one target; returns its path."""
    path = _path(session, repo, number, kind, root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    minted = time.time() if now is None else now
    body = {"session": session, "repo": repo.lower(), "number": int(number), "kind": kind,
            "minted": minted, "expires": minted + TTL_S}
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, json.dumps(body).encode())
    finally:
        os.close(fd)
    os.replace(tmp, path)
    return path


def spend(session: str, repo: str, number: int | str, kind: str, *, now: float | None = None,
          root: Path | None = None) -> bool:
    """True once for a live matching ticket, which is consumed; False otherwise
    (no ticket, an expired one, another session's, or a bad key)."""
    try:
        path = _path(session, repo, number, kind, root)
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
    return (isinstance(body, dict) and body.get("session") == session
            and body.get("repo") == repo.lower() and body.get("number") == int(number)
            and body.get("kind") == kind and isinstance(body.get("expires"), (int, float))
            and current <= body["expires"])


def required(env: dict[str, str]) -> bool:
    """A close or merge through the shim needs a ticket when the process is in a
    lane (LANE 1-3) or names a lane slot (GH_CONFIG_DIR basename
    `vitalharmony-lane<N>`), whether or not GH_TOKEN was already set (AC5)."""
    if env.get("LANE") in ("1", "2", "3"):
        return True
    config_dir = env.get("GH_CONFIG_DIR") or ""
    return os.path.basename(os.path.normpath(config_dir)) in (
        "vitalharmony-lane1", "vitalharmony-lane2", "vitalharmony-lane3")


def targets(command: str, cwd: str | None) -> list[tuple[str, int, str]]:
    """`(repo, number, kind)` for every close and merge in `command` that
    `batch_gate` binds: `batch_auth.closed_keys`'s issue closes, and each
    `gh pr merge <N>` whose repo is named (`-R`/`--repo`) or resolves from
    `cwd`, in a home repo. Anything else binds nothing."""
    import shlex  # noqa: PLC0415

    import batch_auth  # noqa: PLC0415
    import manifest_scope  # noqa: PLC0415 - tools/onboard, on the path batch_auth sets
    try:
        segments = batch_auth.command_segments(command)
    except ValueError:
        return []
    found: list[tuple[str, int, str]] = []
    resolved: list[str | None] = []
    for raw in segments:
        tokens = batch_auth.strip_invocation_prefix(raw)
        # Only the literal `gh issue close <N>` / `gh pr merge <N>` forms bind: a
        # URL target or an issue REST mutation is retyped (AC5), never ticketed.
        literal = len(tokens) >= 4 and tokens[0] == "gh" and tokens[3].isdigit()
        if not literal:
            continue
        if tokens[1:3] == ["issue", "close"]:
            found += [(repo, number, "issue")
                      for _key, repo, number in batch_auth.closed_keys(shlex.join(raw), cwd)]
            continue
        if tokens[1:3] != ["pr", "merge"]:
            continue
        info = batch_auth.classify_pr_merge(tokens)
        if info is None or not info[1]:
            continue
        named = batch_auth._advisory_repo_target(tokens)
        if named is batch_auth.AMBIGUOUS or any(t.startswith("--hostname") for t in tokens):
            continue
        repo = named
        if repo is None:
            if not resolved:
                resolved.append(batch_auth.cwd_repo(cwd))
            repo = resolved[0]
        if repo and manifest_scope.home_project(repo) is not None:
            found.append((repo, int(info[1]), "pr"))
    return found
