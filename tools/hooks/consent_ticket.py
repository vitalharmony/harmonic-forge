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
while the operator answers). Spending renames it to a unique `.spent-*` name
first, so two spenders cannot both win, then checks the expiry. Accepted
residuals: a same-user process can write a ticket file (a); a declined ask
leaves its ticket live for its TTL (b); an approval given more than 60 minutes
after the ask is refused and retyped (c, fails closed). With no session in the
key, (b)'s ticket is spendable by any session of the same user, which (a)
already allows.
"""
from __future__ import annotations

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


def mint(repo: str, number: int | str, kind: str, *, now: float | None = None,
         root: Path | None = None) -> Path:
    """Write (or refresh) the ticket for one target; returns its path."""
    path = _path(repo, number, kind, root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    minted = time.time() if now is None else now
    body = {"repo": repo.lower(), "number": int(number), "kind": kind,
            "minted": minted, "expires": minted + TTL_S}
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, json.dumps(body).encode())
    finally:
        os.close(fd)
    os.replace(tmp, path)
    return path


def spend(repo: str, number: int | str, kind: str, *, now: float | None = None,
          root: Path | None = None) -> bool:
    """True once for a live matching ticket, which is consumed; False otherwise
    (no ticket, an expired one, or a bad key)."""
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
            and body.get("kind") == kind and isinstance(body.get("expires"), (int, float))
            and current <= body["expires"])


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


def targets(command: str) -> list[tuple[str, int, str]]:
    """`(repo, number, kind)` for every close and merge in `command` that the
    shared classifier binds (`gh_argv_adapters.classify`, the grammar the shim's
    gate reads), whose number is written as a literal argument and whose repo is
    named with `-R` in the same argv (`named_repo`) and is a home project.
    Anything else binds nothing: the cwd is never read, so no directory change
    can move a ticket to another repo (harmonic-forge#1577 reforge)."""
    import batch_auth  # noqa: PLC0415
    import gh_argv_adapters  # noqa: PLC0415
    import manifest_scope  # noqa: PLC0415 - tools/onboard, on the path batch_auth sets
    try:
        segments = batch_auth.command_segments(command)
    except ValueError:
        return []
    found: list[tuple[str, int, str]] = []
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
        if manifest_scope.home_project(repo) is not None:
            found.append((repo, int(number), result.kind))
    return found
