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

A ticket is a file `<state>/<owner>__<repo>_<number>_<kind>_<argv16>.json`
holding its expiry (TTL 60 minutes, minted when the hook allows or asks, so the
clock runs while the operator answers) and the digest of the exact gh argv the
hook approved (reforge pass 1 fixes). The file name carries the first 16 hex of
that digest, so a second ask for the same target with another argv mints a
second ticket instead of replacing the first (reforge pass 2, survivor 4).
Spending renames every ticket for the target to a unique `.spent-*` name first,
so two spenders cannot both win, then checks the expiry and the argv digest.
The shim spends at its first decision for the target, before any other gate,
so a call the shim then refuses has used its tickets, and a call with other
flags (`--admin`, no `--match-head-commit`) consumes and voids them.

A ticket lives for one Bash call of the thread that minted it: on every Bash
PreToolUse, batch_gate voids tickets the session's earlier calls minted
(`void_session`) before it decides. A ticket records its minting thread: `agent`
is the payload's `agent_id`, empty on the main thread (harmonic-forge#1824). A
main-thread call voids every ticket of the session; a subagent call voids only
the session's subagent-minted tickets, never a main-thread one, so a background
agent's Bash call cannot void a close or merge the operator just approved. A
subagent never closes or merges, in a lane or not: batch_gate denies it and
mints nothing, whatever the hook's own environment, so only the main thread
mints (sticky-wicket PATCH, issuecomment-7610392145). A ticket
minted for a call a sibling hook then denies, or for an ask the operator
declines, is gone before the main thread's next call runs, so an unhookable
spelling (`G=gh; $G ...`) in a later call finds none. The session id and agent only scope that voiding: the shim never
reads them, so the key stays the command's words.

Only `plain_words` text mints (harmonic-forge#1814): the hook reads the command
through that one closed grammar, whose words equal bash's argv because it admits
no character whose meaning depends on an expansion or a shell option, and the
whole command mints nothing when any other character appears. It mints only a
target the hook's shlex reading (`command_segments`, which `closes_and_merges`
uses; `batch_auth.decide` reads `strict_segments`, that reading plus the
`words` one, harmonic-forge#1898) also binds, so the ask never describes a close or
merge other than the one a ticket is minted for. The shell rewrites any other
text before gh sees it, and the shim digests what gh sees (reforge pass 2,
survivor 2). In a lane, batch_gate denies such a close or merge outright instead
of asking.

Accepted residuals: a same-user process can write a ticket file (a); a ticket
is live until the minting session's next Bash call, and for its full TTL when
that session makes none (after `/clear`, an exit or a crash), so a process of
another session, or a tool the Bash hook does not see (Monitor), could spend
it with the identical argv inside that window (b; dominated by (a), operator
ruling PATCH on reforge pass 2, issuecomment-7573280077); an approval given more than 60 minutes after the ask is refused and
retyped (c, fails closed); a close or merge in a call that runs in the
background, or alongside a parallel Bash call, can find its ticket voided by
the next call's hook and is refused (d, fails closed: retype it in its own Bash
call). Between a main-thread mint and the main thread's next Bash call, a
subagent of that session could spend the main thread's ticket through an
unhookable spelling with the identical argv (e; the same class as (a),
harmonic-forge#1824).
"""
from __future__ import annotations

import collections
import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path

from shell_parse import PLAIN  # the one plain-word set (harmonic-forge#1840)

TTL_S = 60 * 60
KINDS = ("issue", "pr")


def state_dir() -> Path:
    return Path(os.environ.get("HF_CONSENT_DIR") or Path.home() / ".claude" / "state" / "consent")


class TicketError(ValueError):
    """A ticket key that cannot name a file safely."""


def _prefix(repo: str, number: int | str, kind: str) -> str:
    owner, _, name = (repo or "").lower().partition("/")
    if not (re.fullmatch(r"[a-z0-9][a-z0-9-]*", owner) and re.fullmatch(r"[a-z0-9._-]+", name)
            and name not in (".", "..")):
        raise TicketError(f"repo {repo!r} is not owner/name")
    if not re.fullmatch(r"[1-9][0-9]{0,9}", str(number)):
        raise TicketError(f"number {number!r} is not an issue or PR number")
    if kind not in KINDS:
        raise TicketError(f"kind {kind!r} is not one of {KINDS}")
    return f"{owner}__{name}_{int(number)}_{kind}_"


def _path(repo: str, number: int | str, kind: str, argv, root: Path | None = None) -> Path:
    return (root or state_dir()) / f"{_prefix(repo, number, kind)}{argv_digest(argv)[:16]}.json"


def argv_digest(argv) -> str:
    """The digest a ticket binds: the gh argv after the program name, word for
    word (reforge pass 1 fixes). The hook computes it from the approved
    command's words and the shim from the argv gh receives."""
    joined = "\x00".join(str(word) for word in argv)
    return hashlib.sha256(joined.encode("utf-8", "surrogateescape")).hexdigest()


def mint(repo: str, number: int | str, kind: str, argv, *, session: str | None = None,
         agent: str | None = None, now: float | None = None, root: Path | None = None) -> Path:
    """Write (or refresh) the ticket for one target and the exact `argv` approved
    for it; returns its path. `session` only scopes `void_session`; `agent` (the
    minting thread's `agent_id`, empty on the main thread) is recorded only."""
    path = _path(repo, number, kind, argv, root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    minted = time.time() if now is None else now
    body = {"repo": repo.lower(), "number": int(number), "kind": kind,
            "argv": argv_digest(argv), "session": session or "", "agent": agent or "",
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
    False otherwise (no ticket, an expired one, another argv, or a bad key). Every
    ticket for the target is consumed either way, so a mismatched call voids them."""
    try:
        prefix = _prefix(repo, number, kind)
    except TicketError:
        return False
    directory = root or state_dir()
    # Exactly `<prefix><16 hex>.json`: a prefix match alone would take a ticket of a
    # repo whose name extends this prefix (post-verdict check, survivor 3).
    own = re.compile(re.escape(prefix) + r"[0-9a-f]{16}\.json")
    try:
        names = [p for p in directory.iterdir() if own.fullmatch(p.name)]
    except OSError:
        return False
    current = time.time() if now is None else now
    want = argv_digest(argv)
    ok = False
    for path in names:
        spent = path.with_name(f"{path.name}.spent-{uuid.uuid4().hex}")
        try:
            os.rename(path, spent)
            body = json.loads(spent.read_text())
        except (OSError, ValueError):
            continue
        if (isinstance(body, dict) and body.get("repo") == repo.lower() and body.get("number") == int(number)
                and body.get("kind") == kind and body.get("argv") == want
                and isinstance(body.get("expires"), (int, float)) and current <= body["expires"]):
            ok = True
    return ok


def void_session(session: str | None, agent: str | None = None, *,
                 root: Path | None = None) -> int:
    """Void the tickets `session`'s earlier Bash calls minted; returns how many.
    batch_gate runs this first on every Bash PreToolUse, so a ticket lives only
    until its thread's next call (reforge pass 1 fixes, survivor 1). A
    main-thread call (`agent` empty) voids every ticket of the session; a
    subagent call voids only the session's tickets whose stored `agent` is
    non-empty and never a main-thread one (harmonic-forge#1824). batch_gate
    denies every subagent close or merge, so none should exist; voiding them is
    defense in depth (sticky-wicket PATCH, issuecomment-7610392145)."""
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
        if agent and not body.get("agent"):
            continue  # a subagent call never voids a main-thread ticket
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


def named_repo(argv: list[str] | tuple[str, ...], repo: str | None) -> bool:
    """True when the gh argv (after `gh`) names `repo` itself with `-R`/`--repo`
    (an optional `github.com/` host prefix). The flag is read by the contract
    owner `gh_argv.parse` (harmonic-forge.gh-argv-parser), the parser the shim's
    gate decides with, so a short-flag cluster such as `-dR X` binds and the last
    `--repo` wins, as in pflag (harmonic-forge#1814). An argv it cannot parse
    names no repo. The gate's repo can also come from `GH_REPO`; only a repo
    written in the command binds a ticket (harmonic-forge#1577 reforge)."""
    import gh_argv  # noqa: PLC0415
    if not repo:
        return False
    try:
        value = gh_argv.parse(list(argv)).last("--repo")
    except gh_argv.ArgvError:
        return False
    if value is None:
        return False
    want = repo.lower()
    return value.lower() in (want, f"github.com/{want}")


def plain_words(command: str) -> list[list[str]] | None:
    """The command's segments as bash's words, or None when the text is outside
    the one closed grammar that mints (harmonic-forge#1814).

    One left-to-right scan builds the words itself; `shlex` is never called. It
    performs bash's quote removal (bash manual §3.1.2, Quoting) and admits no
    character that triggers an expansion (§3.5, Shell Expansions), so every word
    it returns is the word bash passes on:

    - unquoted, only `PLAIN` (`[A-Za-z0-9_./:=@%+,-]`), plus `#` once a word is
      open (a word-initial `#` starts a comment, §3.1.3);
    - `'...'`: any character but a newline, taken literally (§3.1.2.2);
    - `"..."`: any character but `$`, backtick, `\\`, `!` or a newline, the
      ones bash treats specially inside double quotes (§3.1.2.3); `!` is
      refused because a command can turn history expansion on itself
      (`set -H`), and then `"!!"` is not the word bash passes (harmonic-forge#1814
      pass 2, survivor 3);
    - a space or tab ends a word; `;`, `&`, `|` or a newline ends the word and
      the segment; any control character other than tab and newline, DEL, or
      any other unquoted character (including non-ASCII) refuses the command.

    Each expansion's trigger is excluded: brace `{}`; tilde `~`; parameter and
    arithmetic `$`; command substitution `$(` and backtick; process substitution
    `<(` `>(`; filename `*?[`. Word splitting and quote removal act only on
    expansion results and quotes, which the scan performs itself. Unquoted `!`,
    `\\`, `(`, `)`, `<`, `>` and `^` are refused too, so no shell option
    (extglob, history, interactive_comments) changes a word. An alias is the one
    shell-state effect left: it changes the argv, the digests then differ, and
    the call fails closed. tools/hooks/test_consent_ticket.py checks this
    grammar against bash itself (TC6)."""
    segments: list[list[str]] = [[]]
    word: list[str] = []
    is_open = False  # a word is open (a quote opens one, so `''` is an empty word)
    state = "out"
    for ch in command:
        code = ord(ch)
        if (code < 32 and ch not in "\t\n") or code == 127:
            return None
        if state == "sq":
            if ch == "'":
                state = "out"
            elif ch == "\n":
                return None
            else:
                word.append(ch)
            continue
        if state == "dq":
            if ch == '"':
                state = "out"
            elif ch in "$`\\\n!":
                return None
            else:
                word.append(ch)
            continue
        if ch in PLAIN or (ch == "#" and is_open):
            word.append(ch)
            is_open = True
        elif ch in "'\"":
            is_open = True
            state = "sq" if ch == "'" else "dq"
        elif ch in " \t;&|\n":
            if is_open:
                segments[-1].append("".join(word))
                word, is_open = [], False
            if ch not in " \t":
                segments.append([])
        else:
            return None
    if state != "out":
        return None
    if is_open:
        segments[-1].append("".join(word))
    return [segment for segment in segments if segment]


def closes_and_merges(command: str) -> int:
    """How many segments of `command` the shared classifier reads as a close or
    merge (`gh_argv_adapters.classify` gives a kind whether or not it can bind
    the target, so an unbindable spelling still counts and a lane never asks
    about a call that would mint nothing); 0 when the command cannot be split."""
    import batch_auth  # noqa: PLC0415
    import gh_argv_adapters  # noqa: PLC0415
    try:
        segments = batch_auth.command_segments(command)
    except ValueError:
        return 0
    count = 0
    for raw in segments:
        result = gh_argv_adapters.classify(list(batch_auth.strip_invocation_prefix(raw)))
        if result.kind in KINDS and result.outcome not in (gh_argv_adapters.ALLOWED,
                                                           gh_argv_adapters.NOT_GATED):
            count += 1
    return count


def targets(command: str) -> list[tuple[str, int, str, tuple[str, ...]]]:
    """`(repo, number, kind, argv)` for every close and merge in `command` that the
    shared classifier binds (`gh_argv_adapters.classify`, the grammar the shim's
    gate reads), whose number is written as a literal argument and whose repo is
    named with `-R` in the same argv (`named_repo`), home project or not. `argv`
    is the segment's words after `gh`, the argv the ticket binds.
    Anything else binds nothing: the cwd is never read, so no directory change
    can move a ticket to another repo (harmonic-forge#1577 reforge).

    The words are `plain_words`'s, so they equal bash's (harmonic-forge#1814); a
    command outside that grammar mints nothing. A nested shell (`bash -c '...'`)
    is not unwrapped, because its inner text would be a second re-parse. The
    key-agreement guard: a target mints only when the hook's shlex reading
    (`command_segments`, the one `closes_and_merges` uses; `batch_auth.decide`
    now reads `strict_segments`, that reading plus the `words` one,
    harmonic-forge#1898, while this guard still compares against
    `command_segments` alone) binds the same `(repo, number, kind)` (the number normalized, so `007` is
    `7`), compared by count, so a key may mint no more times than the shlex
    reading binds it, and each target's words equal one unused shlex segment's
    words of that key, except that the final word may carry a `#…` tail the shlex
    reading dropped. When any target fails that, or the shlex reading unwraps a
    nested shell that `plain_words` keeps as one word, the command mints nothing
    at all, so `_unmintable` denies it in a lane and no ticket is minted for a
    close or merge the ask never described."""
    import batch_auth  # noqa: PLC0415
    import gh_argv_adapters  # noqa: PLC0415
    segments = plain_words(command)
    if segments is None:
        return []
    try:
        shlex_segments = batch_auth.command_segments(command)
    except ValueError:
        return []
    bound: collections.Counter[tuple[str, str, str]] = collections.Counter()
    # Each bound shlex segment's words, by key, for the per-target word check.
    shlex_words: dict[tuple[str, str, str], list[tuple[str, ...]]] = {}
    for raw in shlex_segments:
        unwrapped = batch_auth.strip_invocation_prefix(raw)
        if unwrapped != batch_auth.strip_invocation_prefix(raw, unwrap_shells=False):
            # harmonic-forge#1814 pass 1, survivor 1: the hook's reading opened a
            # nested shell (`bash -c '...'`) that `plain_words` reads as one word,
            # so the two readings bind different segments; the whole command
            # mints nothing and a lane denies it.
            return []
        result = gh_argv_adapters.classify(list(unwrapped))
        if result.outcome == gh_argv_adapters.BOUND and result.kind in ("issue", "pr"):
            # Survivor 3: keyed by the normalized number, as the minted targets
            # are, so `007` and `7` agree (gh reads both as #7).
            raw_number = str(result.number or "")
            number = str(int(raw_number)) if raw_number.isdigit() else raw_number
            key = ((result.repo or "").lower(), number, result.kind)
            bound[key] += 1
            shlex_words.setdefault(key, []).append(tuple(unwrapped))
    found: list[tuple[str, int, str, tuple[str, ...]]] = []
    for raw in segments:
        tokens = batch_auth.strip_invocation_prefix(raw, unwrap_shells=False)
        result = gh_argv_adapters.classify(list(tokens))
        if result.outcome != gh_argv_adapters.BOUND or result.kind not in ("issue", "pr"):
            continue
        number = str(result.number or "")
        if not number.isdigit() or number not in tokens:
            continue
        repo = result.repo
        if not named_repo(tokens[1:], repo):
            continue
        key = (repo.lower(), str(int(number)), result.kind)
        if key not in bound:
            # harmonic-forge#1814: the hook's two readings disagree, so the whole
            # command mints nothing and a lane denies it (a per-target skip would
            # leave the count equal when shlex hides a segment, as in TC11).
            return []
        # Survivor 2 (operator ruling Q21): the minted words must be the words
        # the ask was built from, except that `plain_words` may extend the
        # final shlex word with a `#…` tail. A word after that tail (`-d` after
        # `fix-issue#12`) is one the ask never saw, so the command mints nothing.
        mine = tuple(tokens)
        candidates = shlex_words.get(key, [])
        match = next((i for i, words in enumerate(candidates)
                      if words == mine
                      or (len(words) == len(mine) and words[:-1] == mine[:-1]
                          and mine[-1].startswith(words[-1] + "#"))), None)
        if match is None:
            return []
        candidates.pop(match)
        # Every named repo mints, home project or not: a cross-account repo
        # (K/Y/D/P) is closed and merged under the same consent as a home one
        # (harmonic-forge#1577 reforge pass 1, survivor 4, operator ruling).
        found.append((repo, int(number), result.kind, tuple(tokens[1:])))
    # Keys are compared by count: a hidden tail that repeats a bound key (two
    # merges of 6 where the shlex reading sees one) mints nothing at all.
    counts = collections.Counter((repo.lower(), str(number), kind) for repo, number, kind, _ in found)
    if any(n > bound[key] for key, n in counts.items()):
        return []
    return found
