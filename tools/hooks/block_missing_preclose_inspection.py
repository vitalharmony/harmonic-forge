#!/usr/bin/env python3
"""PreToolUse hook: a Tooling-Exception merge/close needs preclose-inspection.

hrse#1487. CLAUDE.md requires `preclose-inspection` "AFTER Tooling Exception
work is implemented and BEFORE Lane 1 requests closure" -- but until this
hook, that was prose-only. Every other closure-adjacent rule that has
actually held under pressure in this repo (auto-close keyword syntax,
Lane 1/2 status claims, AE self-post, the data-migration close gate this
hook is modeled on) is enforced by a PreToolUse hook that blocks the Bash
call outright.

Real incident, hrse#1476 (2026-09-01): Lane 1 implemented, verified, and
pushed a Tooling Exception PR, then moved straight to merge/close --
skipping preclose-inspection entirely. It only ran because the operator
asked "isn't preclose inspection required?" after the fact. Re-run for
real, it found 5 issues that would otherwise have merged, including one
(a dead `if:` condition) that would have shipped the whole feature inert
and green forever.

## What this guarantees, stated exactly

**Opt-in, on the `tooling-exception` label.** `gh pr merge`, `gh issue
close`, and `gh api PATCH ... state=closed` are blocked on an issue that
carries `tooling-exception` and does not carry `preclose-inspected`.
Everything else passes untouched.

The first two implementations gated on the *absence* of a signal -- no
Lane 3 gate trail meant "Tooling Exception by elimination." Its own
preclose-inspection review rejected that, and was right: the footprint was
all 192 open hrse issues plus 80 forge issues rather than a marked subset,
so an ordinary "not planned" close (14 on hrse since 2026-08-01) was denied
and told to inspect a diff that does not exist. The only escape was
applying `preclose-inspected`, which falsely asserts a review that never
ran and corrodes the one signal the hook depends on. A gate whose escape
hatch is a lie is worse than no gate.

`block_data_migration_close.py:292` -- the hook this one is modeled on --
is opt-in for exactly this reason (`if LABEL not in labels: continue`), and
the deviation from it was the defect, not the design.

`gh pr merge` is gated, not just the close: preclose-inspection reviews
"the diff that is about to be merged" (`agents/preclose-inspection.md`), so
a gate firing only on the close would enforce the review after the code had
already landed on main. For a PR, the gate resolves the issues that PR
would close and checks their labels -- a PR carries no labels that mean
anything here.

## Why a label, not a comment marker

The first implementation gated on a `## Preclose-inspection` heading in an
issue comment. Its review rejected that too: it reintroduced verbatim the
class `block_data_migration_close.py` spent four review rounds eliminating
-- **a marker whose format must be published is itself a valid credential
wherever it is published.** Concretely, `tools/gh/fetch_lane1_context.py:21`
contains the literal text `kind=ready-for-l3` in prose, and a fenced example
of the required heading matched the heading regex documenting it.

A label ends the class rather than narrowing it: naming `preclose-inspected`
is not applying it, so this docstring, the deny message, and the protocol
docs may all quote the mechanism freely. Label application is also a
timeline event carrying actor and timestamp, which a pasted comment is not.

## A not-planned close needs no label (harmonic-forge#1433)

A bare issue close (`gh issue close`, or the REST `state=closed` PATCH) of a
`tooling-exception` issue without `preclose-inspected` is allowed when that
close is one of an exact allowlist of not-planned / duplicate shapes
(`_canonical_not_planned_close`): `gh issue close <N> [--repo o/r]` with exactly
one of `--reason|-r "not planned"|duplicate` or `--duplicate-of <N>`, or
`gh api -X PATCH repos/o/r/issues/<N> -f state=closed -f
state_reason=not_planned|duplicate`, and nothing else. Any other shape (an
extra flag, a repeated flag, a comment, another spelling) is denied: the
allowlist never searches for tokens, so an ambiguous parse fails closed
(sticky-wicket PATCH, issuecomment-7002145817). Each close carries its own
exempt bit, never one bit for a whole compound command.
A completed close (no reason, `--reason completed`, a REST PATCH with no
`state_reason`) is denied exactly as before, and the deny text names
`--reason "not planned"` for a superseded or abandoned issue. Merges are
unchanged. Nothing is inferred about whether a diff exists: branch names and
commit subjects are author-controlled (pass 1 of this issue's preclose).

Residual: a not-planned close lands no code, so it opens no merge path. A
diff that already landed unreviewed got past the merge gate first.

The merge gate ties a PR to its issue by the branch name, else the PR
title's `(<repo-name>#<N>)` suffix, and denies a non-bot PR that names
neither (harmonic-forge#1436); a title naming the PR's own number names
no issue. A bot-authored PR (`author.is_bot` with a login) and an
unreadable PR merge ungated, as before. The release PR names its tracking
issue in its title (skills/release/SKILL.md step 10), the one issue-less PR
kind the repo's own workflows open (sticky-wicket PATCH, operator ruling). Residual: an author can title an
off-convention PR after a non-Tooling-Exception issue, the same trust the
branch name already carries; `is_bot` trusts GitHub's account type.

**It does not and cannot prevent the merge or close.** Its reads fail open,
as every sibling hook's do, but a literal gh call it reads and cannot name or
prove is not a close or merge is denied before any read (harmonic-forge#1499).
It reads no gh call in a segment holding a `bash|sh|zsh -c` word pair anywhere:
that segment is read only as the shell's payload, so `gh issue close 5 -c sh -c
x` passes, as on main. It sees nothing behind a runner or expansion main's
predicate does not strip (`sudo`, `xargs`, `$G`), heredoc bodies, the web UI,
Python or curl; some of those also skip the gh shim (harmonic-forge#1577). It
never models the shell environment: a call whose argv names no repo, in a command
naming GH_REPO or GH_HOST anywhere, is undecided; setting either without naming
it (BASH_ENV, `source`, `eval`, `cd`) behaves as on main (harmonic-forge#1577).
Its audience is the honest-but-careless agent.
A command it cannot tokenize asks when its raw text, quotes and backslashes
deleted, names gh as a command word (`gh_argv_adapters.UNREADABLE_GH_TRIGGER`), including inside
a `bash|sh|zsh -c` payload, and is deferred under afk (harmonic-forge#2016). A
`dash`/`ksh -c` payload, an alias or an expansion stays silent here; the strict
gh shim is their backstop.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from hook_identity import (  # noqa: E402
    repo_from_checkout as _repo_from_checkout, run_gh as _run_gh, slot_env as _slot_env)

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gh_argv_adapters as A  # noqa: E402
from gh_argv_adapters import UNREADABLE_GH_TRIGGER  # noqa: E402
from shell_parse import command_segments, raw_trigger_ask, strict_segments, strip_invocation_prefix  # noqa: E402

#: harmonic-forge#2016: an unreadable command whose raw text, quotes and
#: backslashes deleted, names gh as a command word asks (amendment 2, Q60).
UNREADABLE_ASK = (
    "This hook could not read this command (shell_parse raised), and the command runs "
    "gh, so it cannot check whether it closes or merges, or check the "
    "'tooling-exception' / 'preclose-inspected' labels (harmonic-forge#2016). Approve only "
    "if no Tooling Exception issue is closed or merged by it; otherwise retype it so it parses.")

#: harmonic-forge#1433 (sticky-wicket PATCH, issuecomment-7002145817): the
#: exemption is a closed-world allowlist of exact close shapes, never a search
#: for tokens. A shape outside it is denied, so an ambiguous parse fails closed.
_CLOSE_REASONS = ("not planned", "duplicate")
_REST_REASONS = ("not_planned", "duplicate")
_NUMBER = re.compile(r"^\d+$")
_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ISSUE_PATH = re.compile(r"^/?repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/issues/\d+$")


def _pairs(rest: list[str]) -> list[tuple[str, str]] | None:
    """`rest` as (flag, value) pairs, or None when it is not exactly that."""
    if len(rest) % 2:
        return None
    pairs = list(zip(rest[0::2], rest[1::2]))
    return None if any(not flag.startswith("-") or "=" in flag for flag, _ in pairs) else pairs


def _canonical_cli_close(tokens: list[str]) -> bool:
    """`gh issue close <N> [--repo|-R o/r] (--reason|-r "not planned"|duplicate | --duplicate-of <N>)`."""
    if tokens[1:3] != ["issue", "close"] or len(tokens) < 4 or not _NUMBER.match(tokens[3]):
        return False
    pairs = _pairs(tokens[4:])
    if pairs is None:
        return False
    flags = [flag for flag, _ in pairs]
    if len(set(flags)) != len(flags):
        return False
    repos = [v for f, v in pairs if f in ("--repo", "-R")]
    reasons = [v for f, v in pairs if f in ("--reason", "-r")]
    dups = [v for f, v in pairs if f == "--duplicate-of"]
    if len(repos) + len(reasons) + len(dups) != len(pairs) or len(repos) > 1:
        return False
    if any(not _SLUG.match(v) for v in repos):
        return False
    if len(reasons) + len(dups) != 1:
        return False
    return reasons[0] in _CLOSE_REASONS if reasons else bool(_NUMBER.match(dups[0]))


def _canonical_rest_close(tokens: list[str]) -> bool:
    """`gh api -X|--method PATCH repos/o/r/issues/N -f state=closed -f state_reason=not_planned|duplicate`."""
    if len(tokens) < 2 or tokens[1] != "api":
        return False
    rest = tokens[2:]
    paths = [t for t in rest if _ISSUE_PATH.match(t)]
    if len(paths) != 1:
        return False
    rest = [t for t in rest if t != paths[0]]
    pairs = _pairs(rest)
    if pairs is None or len(pairs) != 3:
        return False
    methods = [v for f, v in pairs if f in ("-X", "--method")]
    fields = sorted(v for f, v in pairs if f == "-f")
    if methods != ["PATCH"] or len(fields) != 2:
        return False
    return fields[0] == "state=closed" and fields[1] in tuple(f"state_reason={r}" for r in _REST_REASONS)


def _canonical_not_planned_close(tokens: list[str]) -> bool:
    """True only for an exact not-planned or duplicate close shape."""
    return _canonical_cli_close(tokens) or _canonical_rest_close(tokens)

# harmonic-forge#1077: the shared acceptance primitive, loaded once at import
# so every reader below (and batch_preflight, which asks this hook) resolves
# the same module. A failure here leaves the per-call imports to fail closed.
try:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
    import preclose_passes as _preclose_passes  # noqa: E402,F401
except Exception:  # noqa: BLE001
    pass

PRECLOSE_LABEL = "preclose-inspected"
#: The opt-in signal. Only issues explicitly scoped to the Tooling Exception
#: are gated -- see "What this guarantees" above for why gating on the
#: *absence* of a Lane 3 trail was wrong.
TOOLING_EXCEPTION_LABEL = "tooling-exception"
#: harmonic-forge#1499 sticky-wicket PATCH: the hook never models the shell
#: environment. A gated call whose argv names no repo, in a command where any
#: token at any depth names one of these, is undecided (gh may read it).
_GH_ENV = ("GH_REPO", "GH_HOST")
#: gh's own api placeholder grammar (cli/cli pkg/cmd/api/api.go): a path holding
#: one is filled from GH_REPO or the checkout, so it never names the repo. Go's
#: regexp `\b` is ASCII, so re.ASCII: `:repoé` is a placeholder to gh too.
_PLACEHOLDER = re.compile(r":(?:owner|repo|branch)\b|\{[a-z]+\}", re.ASCII)
_UNDECIDED = (None, "", "issue", False)


def _allow() -> None:
    print(json.dumps({}))



def _batch_note(message: str, target_key: str | None = None,
                now: datetime | None = None) -> str:
    """Append the interrupted-batch line (harmonic-forge#509 AC3).

    Message-only. Never softens this hook's verdict — see `batch_context`'s
    docstring for why a hook consulting `batch_auth` to return `allow` would
    reintroduce the `#336` composition failure.
    """
    try:
        from batch_context import annotate  # noqa: PLC0415

        return annotate(message, target_key=target_key, now=now)
    except Exception:
        return message

def _deny(reason: str, target_key: str | None = None) -> None:
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": _batch_note(reason, target_key),
        },
        "systemMessage": _batch_note(reason, target_key),
    }))


def _gh(*args: str, cwd: str | None = None, repo: str | None = None) -> str | None:
    """Return stdout, or None on any failure. Fail-open, see module docstring.

    harmonic-forge#1447: under the gh shim's strict mode (`close_gate.strict`)
    a failure raises `close_gate.GateReadError` instead, so a close or merge
    the shim gates fails closed when any read it needs cannot be made."""
    import close_gate  # noqa: PLC0415
    gh_bin = close_gate.STATE.gh_bin
    if (gh_bin is None and shutil.which("gh") is None) or (gh_bin and not os.path.isfile(gh_bin)):
        return close_gate.unread(args, "no gh binary")
    try:
        result = _run_gh(args, repo=repo, cwd=cwd, timeout=7, gh_bin=gh_bin)
    except (OSError, subprocess.SubprocessError) as exc:
        return close_gate.unread(args, f"{type(exc).__name__}: {exc}")
    if result.returncode:
        return close_gate.unread(args, "gh exited non-zero")
    return result.stdout


def _mentions_gh_env(segments: list[list[str]], depth: int = 0) -> bool:
    """True when any token of `segments`, at any depth, holds GH_REPO or GH_HOST.
    Each token is re-tokenized as a command of its own, so a `-c` payload's
    `export GH_RE""PO=x` is seen after quote removal (harmonic-forge#1499)."""
    for token in (t for tokens in segments for t in tokens):
        if any(name in token for name in _GH_ENV):
            return True
        try:
            inner = command_segments(token)
        except ValueError:
            continue
        if inner != [[token]] and (depth >= 8 or _mentions_gh_env(inner, depth + 1)):
            return True
    return False


def _gh_reading(raw_tokens: list[str], strict: bool = False,
                raw: str | None = None) -> tuple[list[str], A.Result] | None:
    """One segment's literal gh call and the adapter's reading of it; None when
    the segment is not a literal gh call (harmonic-forge#1499).

    Recognition is main's, unchanged: `shell_parse.strip_invocation_prefix` plus
    a basename test (design amendment, F1498's sticky-wicket PATCH). The adapter
    owns only target and flag grammar, and always reads an empty environment:
    the repo is argv's or none (the checkout's, as on main). An api path holding
    a gh placeholder names no repo, so a gated one is undecided. Any fault after
    recognition is undecided: a deny, never a pass. Shared by
    `find_gated_targets_exempt` and `merge_head_commits`.

    `strict` (harmonic-forge#1712, text only) re-raises the fault instead, so
    the redirect-text predicate never reads a fault as a reading.
    """
    tokens = strip_invocation_prefix(raw_tokens)
    if not tokens or os.path.basename(tokens[0]) != "gh":
        return None
    try:
        result = A.classify_argv(tokens[1:], {}, raw)
        if result.gated and tokens[1] == "api" and _PLACEHOLDER.search(A.gh_argv.parse(tokens[1:]).positionals[0]):
            return tokens, A.Result(A.UNPROVABLE, reason="a gh placeholder in the api path names no repo")
        return tokens, result
    except Exception as exc:  # noqa: BLE001 - any parser fault denies, never passes
        if strict:
            raise
        return tokens, A.Result(A.UNPARSEABLE, reason=f"unparseable gh call: {type(exc).__name__}")


def _shell_payload(raw_tokens: list[str]) -> str | None:
    """The command string of a `bash|sh|zsh -c|-lc|--command` segment, else None (main's)."""
    return next((raw_tokens[i + 2] for i, token in enumerate(raw_tokens)
                 if Path(token).name in {"bash", "sh", "zsh"} and i + 2 < len(raw_tokens)
                 and raw_tokens[i + 1] in {"-c", "-lc", "--command"}), None)


def find_gated_targets(command: str) -> list[tuple[str | None, str, str]] | None:
    """All (repo, number, kind) this command would merge or close.

    Returns None when the command cannot be tokenized (fail-open).
    """
    found = find_gated_targets_exempt(command)
    return None if found is None else [t[:3] for t in found]


def find_gated_targets_exempt(command: str,
                              raw: str | None = None, *,
                              unreadable: list[str] | None = None,
                              ) -> list[tuple[str | None, str, str, bool]] | None:
    """`find_gated_targets`, each target carrying its own exempt bit: True
    only for an issue close in an exact not-planned / duplicate shape
    (`_canonical_not_planned_close`). harmonic-forge#1433: never one bit per command.

    Target and flag grammar is `gh_argv`'s, through `gh_argv_adapters`
    (harmonic-forge#1499), read through `VERDICT["preclose"]`: a close or merge
    the adapter cannot name (unbound) or cannot prove is not one (unparseable,
    unprovable) is a target with an empty number, which `decide_targets` denies.
    One undecided segment is exactly one `(None, "", "issue", False)` target, and
    so is a target whose argv names no repo in a command that mentions
    GH_REPO/GH_HOST anywhere (`_mentions_gh_env`).

    `raw` is the hook's whole command text, which a `bash -c` payload's
    recursion carries down unchanged: the leading-repo-flag read is decided on
    the whole command, never on the payload alone (harmonic-forge#1605).

    `unreadable`, when given, receives `UNREADABLE_ASK` if the command (or a
    `bash -c` payload in it) cannot be tokenized and the whole raw text names
    gh as a command word; the return is still None (harmonic-forge#2016)."""
    whole = command if raw is None else raw
    try:
        segments = strict_segments(command)
    except ValueError:
        asked = raw_trigger_ask(whole, UNREADABLE_GH_TRIGGER, UNREADABLE_ASK)
        if asked and unreadable is not None:
            unreadable.append(asked)
        return None

    targets: list[tuple[str | None, str, str, bool]] = []
    for raw_tokens in segments:
        payload = _shell_payload(raw_tokens)
        if payload is not None:
            nested_targets = find_gated_targets_exempt(payload, raw=whole, unreadable=unreadable)
            # An unreadable payload skips its own segment, never the targets
            # already read: None and [] both allow (harmonic-forge#1898 S1).
            if nested_targets is None:
                continue
            targets.extend(nested_targets)
            continue
        reading = _gh_reading(raw_tokens, raw=whole)
        if reading is None:
            continue
        tokens, result = reading
        if result.outcome in (A.UNPARSEABLE, A.UNPROVABLE):
            targets.append(_UNDECIDED)
        elif result.gated and result.kind == "issue":
            exempt = result.exempt and _canonical_not_planned_close(tokens)
            targets.append((result.repo, result.number or "", "issue", exempt))
        elif result.gated and result.kind == "pr":
            targets.append((result.repo, result.number or "", "pr", False))
    if any(target[0] is None for target in targets) and _mentions_gh_env(segments):
        targets = [_UNDECIDED if target[0] is None else target for target in targets]
    # Both strict_segments readings can bind one target: an order-preserving
    # dedupe keeps main's output (harmonic-forge#1898 ruling 1).
    return list(dict.fromkeys(targets))


REDIRECT_DENY = (
    "Blocked: a shell redirect (`>`, `>>`, `2>`) in this `gh` call is read as extra `gh` "
    "arguments, so this hook cannot prove the call is not a close. The call itself reads as "
    "a read: drop the redirect (`>`, `>>` or `2>`); to keep stdout in a file, pipe it "
    "instead: `gh api … | tee <path>` (harmonic-forge#1712).")
#: harmonic-forge#1712 AC1 condition 1: a raw command holding any of these keeps
#: main's text, because the gate's tokens may not be what bash runs. A bare `$`
#: covers `$(`, `${…}`, `$'…'`, `$"…"` and `$[…]`, whose `>` bash can pass as
#: an argument (reforge pass-1 survivors 4, 5).
_REDIRECT_EXCLUDED = ("#", "`", "$", "<(", ">(", "<<", ">&", "<&", ">|", "&>", "\\")
#: Condition 3: the token that starts a segment's tail, and the attached form
#: `[0-9]*>PATH` / `[0-9]*>>PATH` (one token). PATH is a positive allowlist of
#: path characters, never "holds no `>`": a target holding `<`, `;` or any other
#: operator is a tail outside the closed set (reforge pass-2 survivor 1). A
#: space reaches a token only through quoting (`>"/tmp/with space"`, pass-1
#: survivor 7), so it is a path character here.
_REDIRECT_PATH = r"[A-Za-z0-9._/+:@%,= -]+"
_REDIRECT_START = re.compile(r"[0-9]*>", re.ASCII)
_REDIRECT_TARGET = re.compile(_REDIRECT_PATH, re.ASCII)
_ATTACHED_REDIRECT = re.compile(r"[0-9]*>>?" + _REDIRECT_PATH, re.ASCII)
#: Condition 3's "a `gh api` read": the stripped call's method under gh's own
#: rule (reforge pass-2 survivor 2: a non-gated POST is not a read).
_READ_METHODS = ("GET", "HEAD")
_DIGITS = "0123456789"
_BLANKS = " \t\r\n"


def _redirect_tail(raw_tokens: list[str]) -> int | None:
    """Condition 3: the index where `raw_tokens`' redirect tail starts, when the
    tail, to the end of the segment, is only `>`/`>>` + a target token or an
    attached `[0-9]*>PATH`/`[0-9]*>>PATH`; None otherwise (no tail, an operator
    token ending the segment, a target holding `>`, any other tail token)."""
    start = next((i for i, token in enumerate(raw_tokens) if _REDIRECT_START.match(token)), None)
    if start is None:
        return None
    index = start
    while index < len(raw_tokens):
        token = raw_tokens[index]
        if token in (">", ">>"):
            if index + 1 >= len(raw_tokens) or not _REDIRECT_TARGET.fullmatch(raw_tokens[index + 1]):
                return None
            index += 2
        elif _ATTACHED_REDIRECT.fullmatch(token):
            index += 1
        else:
            return None
    return start


def _raw_redirects_plain(command: str) -> bool:
    """Condition 4's character rule, no parser: every raw `>` is preceded by
    whitespace, another `>`, or a run of digits itself preceded by whitespace."""
    for index, char in enumerate(command):
        if char != ">":
            continue
        if index and command[index - 1] == ">":
            continue
        before = index
        while before and command[before - 1] in _DIGITS:
            before -= 1
        if not before or command[before - 1] not in _BLANKS:
            return False
    return True


#: harmonic-forge#1846 AC1 (re-scope, operator Q12 b): a segment that is not a
#: literal gh call is exempt, its own plain `>` accounted, only when its first
#: raw token is literally one of these. A literal match: no path, no env
#: prefix, no wrapper. `git` is exempt only before a literal read-only
#: subcommand, because its other forms can run a program (`rebase --exec`,
#: `-c alias.x=!…`, `bisect run`, `difftool -x`). A leading `-c`/`--config`
#: is not a subcommand, so it is refused already; after the subcommand, an
#: option that runs a configured program (`--ext-diff`, `--textconv`) or
#: writes a file (`--output`, `--output=…`, `-o…`) refuses the segment
#: (reforge pass-1 survivor 3, issuecomment-7665597574). This option list is
#: best-effort narrowing of deny TEXT only: git accepts unambiguous
#: abbreviations (`--ext-dif`), and a configured textconv or diff.external
#: runs on a plain diff/log/show. Both are an accepted text-only residual:
#: every path here is deny, and the suggested `| tee` retry is checked again
#: from scratch (sticky-wicket PATCH, issuecomment-7665903762).
_ALLOWLISTED_FIRST = ("wc", "cat", "echo")
_ALLOWLISTED_GIT = ("diff", "log", "show", "status")
_REFUSED_GIT_OPTIONS = ("--ext-diff", "--textconv", "--output")


def _allowlisted(raw_tokens: list[str]) -> bool:
    """harmonic-forge#1846 AC1: the literal first-word allowlist."""
    if not raw_tokens:
        return False
    if raw_tokens[0] in _ALLOWLISTED_FIRST:
        return True
    return (raw_tokens[0] == "git" and raw_tokens[1:2] != [] and raw_tokens[1] in _ALLOWLISTED_GIT
            and not any(token.split("=", 1)[0] in _REFUSED_GIT_OPTIONS or token.startswith("-o")
                        for token in raw_tokens[2:]))


def _redirect_only_unprovable(command: str, reads_only: bool = False) -> bool:
    """harmonic-forge#1712 AC1 (design amendment, operator D79): True only when
    the deny is about nothing but a plain output redirect on a `gh api` read.
    Text only: never changes a decision. Read over the gate's own
    `command_segments`, never a rebuilt string:

    1. the raw command holds none of `_REDIRECT_EXCLUDED`;
    2. no segment has a shell payload or reads differently with shells left
       wrapped, and nothing mentions GH_REPO/GH_HOST;
    3. every segment the gate leaves undecided is a `gh api` call whose tail is
       only plain redirects (`_redirect_tail`); a gated segment is held to the
       same test, so a decided close or merge beside the read keeps main's text;
    4. the whole raw command passes `_raw_redirects_plain`, and either every
       raw `>` sits in those tails (main's form), or (harmonic-forge#1846 AC1,
       re-scope) every segment is such a read or `_allowlisted` and every raw
       `>` sits in those tails or in an allowlisted segment (the strict form);
    5. with its tail removed, each such segment reads decided and not gated.

    `reads_only` (harmonic-forge#1846 AC2, batch_gate's subagent text) takes
    the strict form only, and also refuses a decided `gh` segment beside the
    reads and any read holding a `graphql` token (`_protected_graphql`'s own
    token test), so batch_auth's segment readers can deny only the reads.

    Each segment is read as `_gh_reading` reads it, minus its `try`: any fault,
    on the original or the stripped reading, is False and main's text stands."""
    try:
        if any(construct in command for construct in _REDIRECT_EXCLUDED):
            return False
        segments = command_segments(command)
        if _mentions_gh_env(segments):
            return False
        undecided = 0
        tail_redirects = 0
        allowlisted_redirects = 0
        foreign = False
        for raw_tokens in segments:
            if (_shell_payload(raw_tokens) is not None
                    or strip_invocation_prefix(raw_tokens) != strip_invocation_prefix(raw_tokens, unwrap_shells=False)):
                return False
            reading = _gh_reading(raw_tokens, strict=True)
            if reading is None:
                if _allowlisted(raw_tokens):
                    allowlisted_redirects += sum(token.count(">") for token in raw_tokens)
                else:
                    foreign = True  # main's skip; the strict form refuses it
                continue
            tokens, result = reading
            if result.outcome not in (A.UNPARSEABLE, A.UNPROVABLE) and not result.gated:
                if reads_only:
                    return False
                continue
            # Undecided, or gated (a decided close or merge holds no plain tail).
            if tokens[1:2] != ["api"]:
                return False
            if reads_only and "graphql" in raw_tokens:
                return False
            start = _redirect_tail(raw_tokens)
            if start is None:
                return False
            stripped = _gh_reading(raw_tokens[:start], strict=True)
            if (stripped is None or stripped[1].gated
                    or stripped[1].outcome in (A.UNPARSEABLE, A.UNPROVABLE)
                    or A.gh_argv.effective_method(A.gh_argv.parse(stripped[0][1:])) not in _READ_METHODS):
                return False
            undecided += 1
            tail_redirects += sum(token.count(">") for token in raw_tokens[start:])
        if undecided == 0 or not _raw_redirects_plain(command):
            return False
        total = command.count(">")
        strict = not foreign and total == tail_redirects + allowlisted_redirects
        return strict if reads_only else (total == tail_redirects or strict)
    except Exception:  # noqa: BLE001 - a fault keeps the existing deny text
        return False


def resolve_repo(explicit: str | None, cwd: str | None = None) -> str | None:
    if explicit:
        return explicit
    known = _repo_from_checkout(cwd)  # harmonic-forge#804: before any gh call
    if known:
        return known
    out = _gh("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner",
              cwd=cwd)
    return out.strip() if out and out.strip() else None


def labels_for(repo: str, issue: str) -> set[str] | None:
    """Label names on the issue, or None when they cannot be read.

    `--jq` emits string scalars raw (like `jq -r`), one label name per line
    -- verified empirically, and the same assumption
    `block_data_migration_close.py:255-258` makes.
    """
    out = _gh("api", f"repos/{repo}/issues/{issue}", "--jq", ".labels[].name", repo=repo)
    if out is None:
        return None
    return {line.strip() for line in out.splitlines() if line.strip()}


#: `feat/1476-...`, `fix/1429-...`, `docs/1367-...`, `spike/1434-...` -- the
#: branch naming this project actually uses. Verified across the 30 most
#: recent merged PRs: every one carries its issue number here.
BRANCH_ISSUE = re.compile(r"^[a-z]+/(\d+)[-/]")


def issues_closed_by_pr(repo: str, pr: str) -> list[str] | None:
    """Issue numbers this PR is for, resolved from its BRANCH NAME.

    A PR carries no labels of its own that mean anything here -- the gate
    lives on the issue -- so a `gh pr merge` has to be mapped back to one.

    Not `closingIssuesReferences`: that edge is populated only by GitHub's
    auto-close keywords ("Closes #N"), and `block_lane1_status_claims.py`
    **blocks that syntax outright** in this project, so the edge is
    structurally always empty here. Measured live across the 30 most recent
    merged hrse PRs: `closes=0` on every single one, while the branch name
    carried the issue number on every single one. Resolving through the
    GraphQL edge produced a gate that could never fire even once its query
    was well-formed.
    """
    out = _gh("pr", "view", pr, "--repo", repo, "--json", "headRefName",
              "--jq", ".headRefName", repo=repo)
    if out is None:
        return None
    if not out.strip():
        import close_gate  # noqa: PLC0415
        # harmonic-forge#1447 pass 1: an empty branch is not an answer.
        return close_gate.unread(("pr", "view", pr), "empty headRefName")
    match = BRANCH_ISSUE.match(out.strip())
    return [match.group(1)] if match else []


#: `... (harmonic-forge#1242)` -- the issue a PR is for, named in its title
#: (the Tooling Exception PR title convention). `block_route_tightened_merge`
#: reads this same pattern.
TITLE_ISSUE = re.compile(r"\((?P<slug>[A-Za-z0-9_.-]+)#(?P<number>\d+)\)\s*$")

#: The merge gate could not tie a non-bot PR to an issue (harmonic-forge#1436).
UNRESOLVED = "unresolved"


def merge_issues(repo: str, pr: str) -> list[str] | str | None:
    """The issues a `gh pr merge` of `pr` is gated on (harmonic-forge#1436).

    The branch name first (`issues_closed_by_pr`, unchanged), else the PR
    title's `(<repo-name>#<N>)` suffix, read only when the slug is this PR's
    own repo (compared case-insensitively, as GitHub names repos). Neither:
    `[]` for a bot-authored PR, which merges ungated as before; `UNRESOLVED`
    for any other PR. A bot is `author.is_bot` true with a login: gh derives
    `is_bot` from a missing User id and prints a missing author as `is_bot:
    true`, login `app/` (cli/cli `Author.MarshalJSON`), so that author is
    not a bot. `None` when a read fails or its output is unparseable: the
    merge fails open, as every unreadable PR did before (a gh outage must not
    block every merge), and under the gh shim's strict mode the read refuses
    (`close_gate.unread`, harmonic-forge#1447)."""
    issues = issues_closed_by_pr(repo, pr)
    if issues is None or issues:
        return issues
    out = _gh("pr", "view", pr, "--repo", repo, "--json", "title,author", repo=repo)
    if out is None:
        return None
    try:
        data = json.loads(out)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        import close_gate  # noqa: PLC0415
        return close_gate.unread(("pr", "view", pr), "unparseable title,author")
    match = TITLE_ISSUE.search(str(data.get("title") or ""))
    if (match and match.group("slug").lower() == repo.split("/")[-1].lower()
            and match.group("number").lstrip("0") != str(pr).lstrip("0")):
        # The PR's own number is not its issue: read through the issues API it
        # is the PR itself, which never carries the label (sticky-wicket PATCH).
        return [match.group("number")]
    author = data.get("author")
    login = author.get("login") if isinstance(author, dict) else None
    if (isinstance(author, dict) and author.get("is_bot") is True and isinstance(login, str)
            and login.removeprefix("app/").strip()):
        return []
    return UNRESOLVED


def _unresolved_message(repo: str, pr: str) -> str:
    return (f"Blocked: PR #{pr} in {repo} names no issue, so this hook cannot check "
            f"its {TOOLING_EXCEPTION_LABEL!r} / {PRECLOSE_LABEL!r} labels "
            f"(harmonic-forge#1436). Name the issue in either place:\n"
            f"  - the branch: <type>/<N>-<slug>, where <N> is the issue number, "
            f"never the PR's own (#{pr})\n"
            f"  - the PR title, ending `({repo.split('/')[-1]}#<N>)`\n"
            f"Only a bot-authored PR (e.g. dependabot) merges without one.")


def _deny_message(repo: str, issue: str, via_pr: str | None) -> str:
    what = (f"PR #{via_pr}, which is for {repo}#{issue}," if via_pr
            else f"{repo}#{issue}")
    tail = ""
    if via_pr is None:
        tail = (f"\n\nIf {repo}#{issue} was superseded or abandoned and lands no "
                f"code, close it as not planned instead (harmonic-forge#1433):\n"
                f"  gh issue close {issue} --repo {repo} --reason \"not planned\"\n"
                f"  (REST: gh api -X PATCH repos/{repo}/issues/{issue} "
                f"-f state=closed -f state_reason=not_planned)\n"
                f"Only these exact shapes are exempt; add nothing else to the command.\n"
                f"If it was completed, it needs the {PRECLOSE_LABEL!r} label above.")
    return (
        f"Blocked: {what} is labelled {TOOLING_EXCEPTION_LABEL!r} and does "
        f"not carry {PRECLOSE_LABEL!r}, so nothing records that "
        f"preclose-inspection ran on the diff (hrse#1487).\n\n"
        f"hrse#1476 merged exactly this way on 2026-09-01: implemented, "
        f"verified, pushed, and headed straight to merge/close, skipping the "
        f"review CLAUDE.md requires. Re-run for real it found 5 defects, one "
        f"of which would have shipped the feature inert and green forever.\n\n"
        f"Run preclose-inspection on the diff, act on its findings, post them "
        f"as a comment, then:\n"
        f"  gh issue edit {issue} --repo {repo} --add-label {PRECLOSE_LABEL}\n\n"
        f"This hook only makes the merge/close require a deliberate labelling "
        f"action -- it cannot prevent one, and does not see graphql "
        f"mutations, heredoc bodies, or web-UI merges and closes."
    ) + tail


def _pr_head_sha(repo: str, pr: str) -> str | None:
    out = _gh("pr", "view", pr, "--repo", repo, "--json", "headRefOid",
              "--jq", ".headRefOid", repo=repo)
    return out.strip() if out and out.strip() else None


def _receipt(repo: str, issue: str) -> dict | None:
    """The issue's preclose receipt, or None on any failure (fail closed)."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
        from preclose_check import find_receipt  # noqa: PLC0415
        return find_receipt(repo, int(issue))
    except Exception as exc:
        import close_gate  # noqa: PLC0415
        return close_gate.unread(("receipt", repo, issue), f"{type(exc).__name__}: {exc}")


#: harmonic-forge#1077: the whole cache fetch (PR head, main, and any
#: recorded commit the clone lacks) must finish inside this many seconds, well
#: under the hook's 25 s registration timeout. A timeout denies.
FETCH_BUDGET_SECONDS = 12
#: The cache clone's main ref, the one `cur_base` is taken against.
CACHE_MAIN_REF = "refs/remotes/origin/main"
API_FIELD_FLAGS = ("-f", "-F", "--field", "--raw-field")
API_FIELD_PREFIXES = ("--field=", "--raw-field=", "-f", "-F")
REPO_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _cache_root() -> Path:
    """Per-user, beside the preclose receipts; one clone per owner/name."""
    return Path.home() / ".claude" / "state" / "preclose-clones"


def _cache_remote_url(repo: str) -> str:
    return f"https://github.com/{repo}.git"


def _cache_git(path: Path, *args: str, timeout: float,
               env: dict | None = None) -> subprocess.CompletedProcess:
    """Every git call against the cache clone. Module-level so tests replace
    the remote with a local repo and never touch the network."""
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True,
                          timeout=max(timeout, 0.1), env=env, check=False)


def _cache_path(repo: str) -> Path | None:
    if not REPO_SLUG.match(repo) or ".." in repo:
        return None
    owner, name = repo.lower().split("/")
    return _cache_root() / owner / name


def _cache_lock_path(path: Path) -> Path:
    """harmonic-forge#1993: the clone's lock file, a sibling whose `@` keeps it
    out of the clone directories' namespace."""
    return path.with_name(path.name + "@lock")


def _priming_command(repo: str, pr: str) -> str:
    path = _cache_path(repo)
    return (f"git -C {path} fetch --no-tags origin +refs/pull/{pr}/head:refs/remotes/origin/pr/{pr} "
            f"+refs/heads/main:{CACHE_MAIN_REF}")


#: harmonic-forge#1757: why `_cache_checkout` has no clone to offer. A reason
#: is returned, never stored, so two hooks in one process cannot mix them up.
#: `BASE_NOT_ON_REMOTE` is followed by `:<base>:<fetched main>`.
FETCH_FAILED = "fetch"
BASE_NOT_ON_REMOTE = "base-not-on-remote"
#: `_base_on_main`'s refusal, followed by `:<base>:<fetched main>`.
BASE_NOT_ON_MAIN = "base"


def _cache_checkout(repo: str, pr: str, head_sha: str,
                    recorded: dict) -> tuple[str, float] | str:
    """harmonic-forge#1077: the per-repo cache clone, freshly fetched, holding
    the PR's head (which must still be `head_sha`), main, and the recorded
    commits (b) replays: `(path, deadline)`, the deadline being the one this
    fetch spent from. Any failure, or the budget running out, returns a reason
    instead (harmonic-forge#1757), which denies, never accepts:
    `BASE_NOT_ON_REMOTE:<base>:<main>` when main fetched but the recorded
    merge base cannot be fetched by SHA, else `FETCH_FAILED`."""
    deadline = time.monotonic() + FETCH_BUDGET_SECONDS

    def left() -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("cache fetch budget exhausted")
        return remaining

    handle = None
    try:
        path = _cache_path(repo)
        if path is None or not re.fullmatch(r"\d+", str(pr)):
            return FETCH_FAILED
        # harmonic-forge#1993: the two merge hooks run in parallel and fetch
        # this one clone, so a concurrent fetch lost the ref lock and denied a
        # covered head. An exclusive lock on a sibling file (per clone, so
        # another repo never waits) serializes everything below; the wait
        # spends from the same budget, so a held clone still denies in time.
        # The name carries `@`, which REPO_SLUG never admits, so no clone
        # directory can share it (pass 1: `foo.lock` is a valid repo name).
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(_cache_lock_path(path), "a")  # noqa: SIM115 -- closed in finally
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(min(0.05, left()))
        env = {**os.environ, **(_slot_env(repo) or {})}
        fetch = ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
                 "fetch", "--no-tags", "--quiet", "origin")
        if not (path / "HEAD").exists():
            path.mkdir(parents=True, exist_ok=True)
            if _cache_git(path, "init", "--bare", "-q", timeout=left()).returncode:
                return FETCH_FAILED
        url = _cache_remote_url(repo)
        if _cache_git(path, "remote", "set-url", "origin", url, timeout=left()).returncode:
            if _cache_git(path, "remote", "add", "origin", url, timeout=left()).returncode:
                return FETCH_FAILED
        if _cache_git(path, *fetch, f"+refs/pull/{pr}/head:refs/remotes/origin/pr/{pr}",
                      f"+refs/heads/main:{CACHE_MAIN_REF}", timeout=left(), env=env).returncode:
            return FETCH_FAILED
        fetched = _cache_git(path, "rev-parse", f"refs/remotes/origin/pr/{pr}", timeout=left())
        if fetched.returncode or fetched.stdout.strip() != head_sha:
            return FETCH_FAILED  # the PR moved between the head read and the fetch
        for key in ("head_sha", "merge_base_sha"):
            sha = recorded.get(key)
            if not sha:
                return FETCH_FAILED
            if _cache_git(path, "cat-file", "-e", f"{sha}^{{commit}}", timeout=left()).returncode:
                if _cache_git(path, *fetch, sha, timeout=left(), env=env).returncode:
                    if key != "merge_base_sha":
                        return FETCH_FAILED
                    main = _cache_git(path, "rev-parse", CACHE_MAIN_REF, timeout=left())
                    return (f"{BASE_NOT_ON_REMOTE}:{sha}:"
                            f"{main.stdout.strip() if not main.returncode else 'unread'}")
        return str(path), deadline
    except Exception:  # noqa: BLE001 -- a fetch that cannot finish denies
        return FETCH_FAILED
    finally:
        if handle is not None:
            try:
                fcntl.flock(handle, fcntl.LOCK_UN)
            except OSError:
                pass  # closing the handle below releases it anyway
            handle.close()


def _base_on_main(path: str, deadline: float, base: str) -> str | None:
    """harmonic-forge#1757 AC1: None when the recorded merge base `base` is an
    ancestor of main as just fetched into the cache clone at `path`, else
    `BASE_NOT_ON_MAIN:<base>:<fetched main>` (AC2), or `FETCH_FAILED` when the
    checkout's deadline has run out. Run through the preclose gate's isolated
    git (`core.useReplaceRefs=false` among its pins, and the clone's config
    and ancestry refused first), never `_cache_git`: a `git replace` in the
    clone would otherwise make a foreign base read as an ancestor."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
    import preclose_passes  # noqa: PLC0415
    main = "unread"
    try:
        with preclose_passes.isolated_git(path):
            read = preclose_passes.run_git(path, "rev-parse", "--verify",
                                           f"{CACHE_MAIN_REF}^{{commit}}")
            if not read.returncode and read.stdout.strip():
                main = read.stdout.strip()
            # The ancestry is checked against the SHA read once here, never the
            # ref again: a ref that moves between the two reads is not checked.
            if (main == "unread" or preclose_passes._config_refusal(path)
                    or preclose_passes._ancestry_refusal(path)):
                return f"{BASE_NOT_ON_MAIN}:{base}:{main}"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return FETCH_FAILED
            done = preclose_passes.run_git(path, "merge-base", "--is-ancestor", base,
                                           main, timeout=remaining)
            return None if done.returncode == 0 else f"{BASE_NOT_ON_MAIN}:{base}:{main}"
    except subprocess.TimeoutExpired:
        return FETCH_FAILED
    except Exception:  # noqa: BLE001 -- an unreadable clone refuses
        return f"{BASE_NOT_ON_MAIN}:{base}:{main}"


def _preclose_receipt_ok(repo: str, issue: str, head_sha: str, via_pr: str | None = None,
                         pr_repo: str | None = None,
                         why_out: list | None = None) -> bool:
    """harmonic-forge#778 AC3. `True` only when the last completed pass on
    `repo`#`issue`'s receipt accepts `head_sha` by change identity
    (harmonic-forge#1077): (a) it is the reviewed head, or (b) a clean
    `git merge-tree` replay of the reviewed commit onto the head's base gives
    the head's exact tree -- computed in the per-repo cache clone, never from
    `gh pr diff`. A legacy pass (no identity) is accepted at its exact SHA
    only. A failed or timed-out fetch denies.

    Fails CLOSED (returns `False`, which denies) on any resolution failure
    -- unlike the rest of this hook's fail-open style. Everywhere else, a
    read failure means "cannot tell if GitHub state warrants a block," and
    the honest answer is "don't block on a guess." Here, "cannot read the
    receipt" and "no reviewed diff is on file for this SHA" are the SAME
    fact, and that fact is exactly what AC3 exists to deny on -- fail-open
    here would let the label alone (already known stale-able, per the
    issue's Cause 3) stand in for a receipt that binds to nothing.

    harmonic-forge#1757: `pr_repo` is the repository `via_pr` lives in, when
    it is not `repo` (a cross-repo half). The receipt is still read under
    `repo`; the cache clone fetched, and the main the recorded merge base is
    checked against, are `pr_repo`'s. When `why_out` is a list, the refusal
    reason this decision reached is appended to it, so the deny text reuses it
    rather than fetching a second time (harmonic-forge#1757 pass-2 PATCH).
    """
    # harmonic-forge#834 preclose: read the last COMPLETED pass from the
    # receipt's history, not the receipt's own status -- an abandoned `--plan`
    # for the next pass rewrites the status to "planned" and must not
    # un-review the diff the last pass covered.
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
        import preclose_passes  # noqa: PLC0415
        receipt = _receipt(repo, issue)
        # harmonic-forge#1756: a rebase verdict bound to that pass accepts its
        # hand-resolved head; close_refusal still reads the last pass.
        last = preclose_passes.accepting_entry(receipt)
        if not last:
            return False
        # harmonic-forge#1330: a hostile-author pass whose survivors are not
        # tagged good-faith refuses the head it covers.
        if preclose_passes.close_refusal(receipt) is not None:
            return False
        ok, why = _accepts_last(repo, head_sha, via_pr, last, pr_repo)
        if why_out is not None:
            why_out.append(why)
        return ok
    except Exception:  # noqa: BLE001 -- fail closed, see above
        return False


def _accepts_last(repo: str, head_sha: str, via_pr: str | None, last: dict | None,
                  clone_repo: str | None = None, *,
                  verify_base: bool = True) -> tuple[bool, str | None]:
    """Does the completed pass `last` (the accepting entry: the last pass, or
    a bound harmonic-forge#1756 rebase verdict) cover `head_sha` by change
    identity (harmonic-forge#1077)? Returns `(ok, reason)`; any failure is
    `(False, ...)`.

    harmonic-forge#1757: for an entry with a change identity, the cache clone
    of `clone_repo` (default `repo`) is fetched first, always, and after
    acceptance by any mode (exact head, clean replay, version-only conflict,
    rebase verdict) the entry's recorded merge base must be an ancestor of
    main as fetched. With no PR to fetch, that cannot be shown, so it
    refuses. `reason` is `_cache_checkout`'s or `_base_on_main`'s, else None.
    A legacy entry stays exact-SHA only. `verify_base=False` is the deny
    text's precedence read: today's lazy checkout, no base check, no fetch on
    an exact head."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
        import preclose_passes  # noqa: PLC0415
        recorded = preclose_passes.entry_identity(last)
        clone = clone_repo or repo
        # A change identity that is present but malformed (no head_sha) is
        # never read as a legacy pass: that would skip the fetch and the base
        # check (sticky-wicket PATCH item C, issuecomment-7858708404).
        if recorded is None and (last or {}).get("change_identity") is not None:
            return False, None
        if recorded is None or not verify_base:
            def checkout() -> str | None:
                if not via_pr or recorded is None:
                    return None
                got = _cache_checkout(clone, via_pr, head_sha, recorded)
                return got[0] if isinstance(got, tuple) else None

            return preclose_passes.accepts_entry(last, head_sha, checkout, CACHE_MAIN_REF), None
        if not via_pr:
            return False, FETCH_FAILED
        got = _cache_checkout(clone, via_pr, head_sha, recorded)
        if not isinstance(got, tuple):
            return False, got
        path, deadline = got
        if not preclose_passes.accepts_entry(last, head_sha, path, CACHE_MAIN_REF):
            return False, None
        why = _base_on_main(path, deadline, recorded["merge_base_sha"])
        return why is None, why
    except Exception:  # noqa: BLE001
        return False, None


#: harmonic-forge#1077 preclose pass 1: the flags of `gh pr merge` and of
#: `gh api` that take a value. A value is never read as a flag, so text in a
#: `--body`/`--subject` value cannot pose as `--match-head-commit`.
PR_MERGE_VALUE_FLAGS = frozenset({"--body", "-b", "--body-file", "-F", "--subject", "-t",
                                  "--match-head-commit", "--author-email", "--repo", "-R"})
PR_MERGE_BOOL_FLAGS = frozenset({"--admin", "--auto", "--delete-branch", "-d",
                                 "--disable-auto", "--merge", "-m", "--rebase", "-r",
                                 "--squash", "-s"})
API_VALUE_FLAGS = frozenset({"-X", "--method", "-H", "--header", "--input", "-q", "--jq",
                             "-t", "--template", "--hostname", "-p", "--preview", "--cache",
                             *API_FIELD_FLAGS})
API_BOOL_FLAGS = frozenset({"-i", "--include", "--paginate", "--silent", "--verbose",
                            "--slurp"})


def _bound_sha(tokens: list[str], cli: bool) -> str | None:
    """The head SHA a `gh pr merge` (cli) or `gh api` PUT merge binds to, read
    only from real flag tokens. Any token this walk cannot classify, a flag
    missing its value, or a `--` end-of-flags marker returns None (deny)."""
    value_flags = PR_MERGE_VALUE_FLAGS if cli else API_VALUE_FLAGS
    bool_flags = PR_MERGE_BOOL_FLAGS if cli else API_BOOL_FLAGS
    value: str | None = None
    i = 3 if cli else 2
    while i < len(tokens):
        token = tokens[i]
        if token == "--":
            return None
        if not token.startswith("-") or token == "-":
            i += 1
            continue
        name, eq, inline = token.partition("=")
        if token.startswith("--") and eq:
            if name not in value_flags:
                return None
            flag_value = inline
            i += 1
        elif token in value_flags:
            if i + 1 >= len(tokens):
                return None
            name, flag_value = token, tokens[i + 1]
            i += 2
        elif token in bool_flags:
            i += 1
            continue
        elif not cli and token[:2] in ("-f", "-F") and len(token) > 2:
            name, flag_value = token[:2], token[2:]
            i += 1
        elif not cli and token.upper().startswith("-X") and len(token) > 2:
            i += 1
            continue
        else:
            return None
        if cli and name == "--match-head-commit":
            value = flag_value
        elif not cli and name in API_FIELD_FLAGS and flag_value.startswith("sha="):
            value = flag_value[len("sha="):]
    return value


def merge_head_commits(command: str, number: str) -> list[str | None]:
    """The `--match-head-commit` value of every `gh pr merge` segment of
    `command` that merges PR `number`; None for a segment that carries none
    (harmonic-forge#1077 AC5). The REST merge form is always None: where gh
    puts its `sha=` field depends on other flags (`--input` moves it to the
    query string), so it is never accepted as bound (pass-2 sticky-wicket)."""
    try:
        segments = strict_segments(command)
    except ValueError:
        return [None]
    found: list[str | None] = []
    for raw_tokens in segments:
        payload = _shell_payload(raw_tokens)
        found.extend(merge_head_commits(payload, number) if payload is not None
                     else _segment_heads(raw_tokens, number))
    # Both strict_segments readings can bind one merge: an order-preserving
    # dedupe keeps main's output (harmonic-forge#1898 ruling 1).
    return list(dict.fromkeys(found)) or [None]


def _segment_heads(raw_tokens: list[str], number: str) -> list[str | None]:
    """The head one segment binds when it is a bound merge of PR `number`:
    `_bound_sha` (the harmonic-forge#1077 allow-list) for a CLI merge, None for
    the REST form; `[]` for any other segment. Recognition and target are
    `_gh_reading`'s, the same reading `find_gated_targets_exempt` acts on."""
    reading = _gh_reading(raw_tokens)
    if reading is None:
        return []
    tokens, result = reading
    if result.outcome != A.BOUND or result.kind != "pr" or result.number != number:
        return []
    return [_bound_sha(tokens, True) if tokens[1:2] != ["api"] else None]


def merge_head_commits_from_tokens(tokens: list[str], number: str) -> list[str | None]:
    """`merge_head_commits` for one already-split argv: a whole segment, `gh`
    and any prefix included (`["gh", "pr", "merge", "7", ...]`), read as the
    shell segment it is (harmonic-forge#1447, #1499)."""
    return _segment_heads(tokens, number) or [None]


def _match_head_message(repo: str, issue: str, pr: str, head_sha: str) -> str:
    return (f"Blocked: PR #{pr}, which is for {repo}#{issue}, is accepted as reviewed only at "
            f"head {head_sha}, and this merge does not bind to it (harmonic-forge#1077 AC5). "
            f"A head that moves after this check would merge unreviewed. Re-run the merge "
            f"with the accepted head, e.g.:\n"
            f"  gh pr merge {pr} --repo {repo} --squash --match-head-commit {head_sha}\n"
            f"(The REST merge form is not accepted for a gated PR.)")


def _stale_receipt_message(repo: str, issue: str, via_pr: str, head_sha: str,
                           why_out: list | None = None) -> str:
    """Why the receipt does not cover this head (harmonic-forge#1330: one composer).
    `why_out` is the list `_preclose_receipt_ok` filled for this decision."""
    return _deny_text(repo, issue, via_pr, head_sha, why_out)


def _stale_receipt_reason(repo: str, issue: str, via_pr: str, head_sha: str) -> str:
    return _deny_text(repo, issue, via_pr, head_sha)


def _deny_text(repo: str, issue: str, via_pr: str, head_sha: str,
               why_out: list | None = None) -> str:
    """harmonic-forge#1330 sticky-wicket PATCH: the one place the merge deny's
    precedence lives. The receipt is read once. The hostile block stands alone
    only when it applies, the head is the one the blocked pass covers, and no
    cluster route or pass cap applies. Otherwise: the route (cluster or cap)
    or the run-a-pass text, then the block if any, then the AC6 legacy or
    cache-clone note last (harmonic-forge#1077)."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
        import preclose_passes  # noqa: PLC0415
        receipt = _receipt(repo, issue)
        blocked = preclose_passes.close_refusal(receipt)
        route = preclose_passes.route_text(receipt, repo, issue)
        # harmonic-forge#1756: a rebase verdict bound to that pass accepts its
        # hand-resolved head; close_refusal still reads the last pass.
        last = preclose_passes.accepting_entry(receipt)
        if blocked and route is None and _accepts_last(repo, head_sha, via_pr, last,
                                                       verify_base=False)[0]:
            return blocked
        identity = preclose_passes.entry_identity(last)
        # harmonic-forge#1757 pass-2 PATCH: the decision's own reason, never a
        # second fetch -- that one could outrun the hook's timeout or disagree.
        if why_out is not None:
            why = why_out[0] if why_out else None
        else:
            why = _accepts_last(repo, head_sha, via_pr, last)[1] if identity is not None else None
        base_lead = _base_text(repo, issue, via_pr, head_sha, why)
        if base_lead and route is None:
            lead = base_lead
        elif route is None:
            lead = _run_pass_text(repo, issue, via_pr, head_sha)
        elif route == preclose_passes.cluster_message(receipt, repo, issue):
            lead = route
        else:
            # harmonic-forge#834 AC4: at the cap, never tell the session to
            # run another pass -- that instruction produced #829's third pass.
            lead = (f"Blocked: PR #{via_pr}, which is for {repo}#{issue}, has no completed "
                    f"pre-close receipt covering its current head {head_sha[:12]} "
                    f"(harmonic-forge#778 AC3).\n\n{route}")
        parts = [lead]
        if base_lead and route is not None:
            parts.append(base_lead)
        if blocked:
            parts.append(blocked)
        legacy = preclose_passes.legacy_message(last, head_sha)
        if legacy:
            parts.append(legacy)
        elif identity is not None and not base_lead:
            parts.append(f"Acceptance replays the reviewed commit in the cache clone "
                         f"({_cache_path(repo)}); a failed or timed-out fetch also lands here. "
                         f"To rule that out, prime it and retry:\n  "
                         f"{_priming_command(repo, via_pr)}")
        return "\n\n".join(parts)
    except Exception:  # noqa: BLE001
        return _run_pass_text(repo, issue, via_pr, head_sha)


def _base_text(repo: str, issue: str, via_pr: str, head_sha: str, why: str | None) -> str | None:
    """harmonic-forge#1757 AC2: the deny lead when the reviewed merge base is
    the reason, naming the base and the fetched main; None for any other
    reason (a failed fetch keeps the cache-priming note, AC3)."""
    kind, _, rest = (why or "").partition(":")
    base, _, main = rest.partition(":")
    if kind not in (BASE_NOT_ON_MAIN, BASE_NOT_ON_REMOTE) or not base:
        return None
    lead = (f"Blocked: PR #{via_pr} for {repo}#{issue}: its reviewed merge base {base[:12]} "
            + ("is not an ancestor of main as fetched" if kind == BASE_NOT_ON_MAIN
               else "is not on the remote; main as fetched is")
            + f" ({main[:12]}) (harmonic-forge#1757). The pre-close pass was recorded "
            f"against a main the remote does not have, so it covers no change on the real "
            f"main. Stop and ask the operator how head {head_sha[:12]} is re-recorded.")
    # Post-verdict PATCH: no promise about what --plan does here. Whether it
    # covers the head depends on the pass cap, a rebase verdict and whether the
    # change was ever compared, so the one instruction that is always true is
    # the operator stop (any cap or cluster route already leads, above).
    return lead


def _close_block(repo: str, issue: str) -> str | None:
    """harmonic-forge#1330 pass 1: the `close_refusal` text for a bare close
    of `repo`#`issue`, or None. An unreadable receipt is None: this path is
    otherwise label-only and stays so."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
        import preclose_passes  # noqa: PLC0415
        return preclose_passes.close_refusal(_receipt(repo, issue))
    except Exception as exc:  # noqa: BLE001
        import close_gate  # noqa: PLC0415
        if isinstance(exc, close_gate.GateReadError):
            raise
        return close_gate.unread(("receipt", repo, issue), f"{type(exc).__name__}: {exc}")


def _run_pass_text(repo: str, issue: str, via_pr: str, head_sha: str) -> str:
    return (
        f"Blocked: PR #{via_pr}, which is for {repo}#{issue}, carries "
        f"{PRECLOSE_LABEL!r} but no completed pre-close receipt names its "
        f"current head {head_sha[:12]} as reviewed (harmonic-forge#778 "
        f"AC3). The label says a review happened once; it says nothing "
        f"about which diff -- new commits can land after the label was "
        f"added, exactly as they did on harmonic-forge#774.\n\n"
        f"Run the pre-close pass against this head and record it:\n"
        f"  python3 ~/harmonic-forge/tools/gh/preclose_check.py "
        f"--repo {repo} --issue {issue} --head {head_sha} --complete ...\n\n"
        f"See preclose_check.py --help for the full plan/complete flow."
    )


def decide_targets(targets, cwd: str | None, heads_for, *, strict_repo: bool = False):
    """The preclose decision for (repo, number, kind, exempt) targets:
    `(deny text, batch key)` or None (harmonic-forge#1447: shared with the gh
    shim). `heads_for(number)` gives the merge's `--match-head-commit` values.
    `strict_repo` refuses a target whose repo cannot be resolved."""
    payload_cwd = cwd
    if any(kind == "pr" and not number for _, number, kind, _exempt in targets):
        return ("Blocked: `gh pr merge` with no PR number merges the current branch's PR, "
              "which this hook cannot bind to a reviewed head (harmonic-forge#1077). Name "
              "the PR explicitly, e.g.:\n"
              "  gh pr merge <N> --repo <owner/repo> --squash --match-head-commit <sha>"), None
    if any(not number for _, number, _kind, _exempt in targets):
        # harmonic-forge#1499: before any repo or label read, whose fail-open
        # paths must not run first.
        return ("Blocked: this hook cannot name or prove the issue this command closes "
                "(an unbound, unparseable or unprovable gh call), so it cannot check the "
                f"{TOOLING_EXCEPTION_LABEL!r} label (harmonic-forge#1499). Name it as:\n"
                "  gh issue close <N> --repo <owner/repo>"), None

    resolved: dict[str | None, str | None] = {}
    for explicit_repo, number, kind, exempt in targets:
        if explicit_repo not in resolved:
            resolved[explicit_repo] = resolve_repo(explicit_repo, payload_cwd)
        repo = resolved[explicit_repo]
        if repo is None:
            if strict_repo:
                return (f"could not resolve the repository for {kind} {number} "
                        f"(no --repo, no GH_REPO, and the checkout is not a registered repo)"), None
            continue

        if kind == "pr":
            issues = merge_issues(repo, number)
            if issues == UNRESOLVED:  # harmonic-forge#1436
                return _unresolved_message(repo, number), None
            if not issues:  # a bot PR, or unreadable -- fail open
                continue
            pairs = [(issue, number) for issue in issues]
        else:
            pairs = [(number, None)]

        for issue, via_pr in pairs:
            labels = labels_for(repo, issue)
            if labels is None:  # fail-open, same rationale as _gh
                continue
            if TOOLING_EXCEPTION_LABEL not in labels:
                continue  # opt-in: not scoped to the Tooling Exception

            # harmonic-forge#509: pass the acting key so the annotation can
            # name THIS issue rather than listing the batch. "stopped on F509"
            # is actionable; "a batch is live" is not — and with more live keys
            # than the elision cap, the acting key may not even appear in the
            # list.
            try:
                from batch_auth import issue_key  # noqa: PLC0415

                _acting = issue_key(repo, issue)
            except Exception:
                _acting = None

            if PRECLOSE_LABEL not in labels:
                # harmonic-forge#1433: this close's own not-planned /
                # duplicate reason exempts it. Merges are unchanged.
                if kind == "issue" and exempt:
                    continue
                return (_deny_message(repo, issue, via_pr)), _acting

            # harmonic-forge#778 AC3/AC5: the label alone says a review
            # happened once, never which diff. Binding to the head SHA is
            # meaningful only for a merge (a PR has a head that can move
            # after labelling) -- a bare `gh issue close` has no SHA to bind
            # to, so it stays label-only, exactly as before, except that
            # harmonic-forge#1330 pass 1: a hostile-author block on the
            # receipt refuses the close as it refuses the merge.
            if kind != "pr":
                blocked = _close_block(repo, issue)
                if blocked:
                    return (blocked), _acting
            if kind == "pr":
                head_sha = _pr_head_sha(repo, number)
                # Preclose finding: this is NOT the same "cannot read GitHub"
                # case the fail-open rationale elsewhere in this file covers.
                # By this point the issue is confirmed tooling-exception AND
                # preclose-inspected labelled -- a SHA-bound receipt is
                # required, and "cannot determine the head SHA" and "the
                # receipt doesn't match" are the same fact for this purpose:
                # nothing proves this diff was reviewed. Fail CLOSED, per the
                # same fail-closed precedent the receipt-match check below
                # already follows.
                if head_sha is None:
                    return (
                        f"Blocked: PR #{via_pr}, which is for {repo}#{issue}, carries "
                        f"{PRECLOSE_LABEL!r}, but this PR's current head SHA could not "
                        f"be determined (harmonic-forge#778 AC3). A SHA-bound receipt is "
                        f"required once an issue is labelled -- cannot verify and not "
                        f"reviewed are the same fact here. Re-run this once GitHub is "
                        f"reachable."), _acting
                why_out: list = []
                if not _preclose_receipt_ok(repo, issue, head_sha, via_pr, why_out=why_out):
                    return (_stale_receipt_message(repo, issue, via_pr, head_sha,
                                                   why_out)), _acting
                # harmonic-forge#1077 AC5: bind the merge to the accepted
                # head, so a head that moves after this check fails at GitHub.
                given = heads_for(number)
                if any((value or "").lower() != head_sha.lower() for value in given):
                    return (_match_head_message(repo, issue, number, head_sha)), _acting

    return None


def _emit_unreadable(data: dict, reason: str) -> None:
    """The parse-failure ask, deferred under afk (harmonic-forge#2016)."""
    try:
        import afk_defer  # noqa: PLC0415
        out = afk_defer.ask_or_defer(data, "block_missing_preclose_inspection", reason)
    except Exception:  # noqa: BLE001 - any failure keeps the plain ask (harmonic-forge#2016)
        out = {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                      "permissionDecision": "ask",
                                      "permissionDecisionReason": reason}}
    print(json.dumps(out))


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        _allow()
        return

    if data.get("tool_name") != "Bash":
        _allow()
        return

    command = (data.get("tool_input") or {}).get("command", "")
    payload_cwd = data.get("cwd") or None

    unreadable: list[str] = []
    targets = find_gated_targets_exempt(command, unreadable=unreadable)
    if targets:
        verdict = decide_targets(targets, payload_cwd,
                                 lambda number: merge_head_commits(command, number))
        if verdict:
            # harmonic-forge#1712: the same deny, naming the redirect when that is all it is.
            text = REDIRECT_DENY if _redirect_only_unprovable(command) else verdict[0]
            _deny(text, target_key=verdict[1])
            return
    # An unreadable part asks whatever its readable siblings yielded: since
    # harmonic-forge#1898 an unreadable `bash -c` payload is skipped, not None.
    if unreadable:
        _emit_unreadable(data, unreadable[0])
        return
    _allow()


if __name__ == "__main__":
    main()
