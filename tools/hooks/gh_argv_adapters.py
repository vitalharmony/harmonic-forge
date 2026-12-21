"""One classification of a gh close or merge call, over `gh_argv` (harmonic-forge#1496).

`gh_argv` is the pflag-faithful parser behind the real-argv shim. Three more
readers (`batch_auth`, `block_data_migration_close`,
`block_missing_preclose_inspection`) still keep private target and flag
recognizers. This module is the shared wrapper they adopt later (F1497 to
F1499); it changes no consumer and makes no allow or deny decision of its own.

`classify` reports one of six outcomes, so each consumer can map them to its own
policy (BATCH's conservative ask, the text hooks' fail-open, the shim's
fail-closed) without re-deriving grammar:

    bound       a close or merge with a target the gate can name
    unbound     a close or merge whose target cannot be named (no argument, a
                branch name, `$N`, a second argument, a URL on another host)
    unparseable `gh_argv.parse` raised `ArgvError` for the call
    unprovable  a call that cannot be proved not to close or merge: gh in a shape
                `gh_segment` does not allow, a `gh api` call `gh_argv` refuses
                (GraphQL by node id, an unreadable `--input` body, a
                `{owner}/{repo}` placeholder), a flag before the command, an
                alias or extension, or a help flag on a close or merge path
    allowed     a gated root whose call does not close or merge
    not_gated   not `gh`, or a builtin root outside `gh_argv.GATED_ROOTS`

Whether a shell segment is a gh call at all is `gh_segment`'s strict allowlist
(shell grammar); this module reads only gh argv. Inline `NAME=value` assignments
before `gh` are the command's own environment and override the one passed in
(gh reads `GH_REPO`). `close_target`/`merge_target`
return the result for an unparseable or unprovable call too: None means the call
is provably not that kind.

`unprovable` and `unparseable` are kept apart from `unbound` on purpose: the old
text hooks let both through as "not a close", `gh_argv` refuses both, and an
adopter must choose per consumer rather than inherit the shim's answer.

`UNREADABLE_GH_TRIGGER` is a raw-text trigger for a command `shell_parse`
cannot read, not an argv reader: it classifies nothing. It lives here as the
one constant the three gh close/merge sites share (harmonic-forge#2016).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

import gh_argv
import gh_segment
from shell_parse import PLAIN

BOUND = "bound"
UNBOUND = "unbound"
UNPARSEABLE = "unparseable"
UNPROVABLE = "unprovable"
ALLOWED = "allowed"
NOT_GATED = "not_gated"

#: harmonic-forge#2016 (sticky-wicket REFORGE, operator Q60): searched in the
#: raw text (quotes and backslashes deleted) of a command shell_parse cannot
#: read, by each of the three gh close/merge hooks. A trigger only, never a
#: classifier: it names gh (or its `gha`/`gh-as` wrappers) as a command word,
#: not the verb, because a verb grammar over unreadable text cannot converge
#: against a hostile author. A whole word: no word character, `.` or `-` before
#: it, and none of those or `/` after it, so `gh</dev/null`, `$'gh'`, `gh$''`,
#: `$"gh"` and `{gh,}` (all run gh in bash) trigger, while `tools/gh/x.py`,
#: `gh_argv.py`, `ghq` and `gh-foo` do not (amendment 2 pitch, change 1).
#: Measured on 15,000 real lane commands: 9 unreadable, 3 asks (0.020%).
UNREADABLE_GH_TRIGGER = re.compile(r"(?<![\w.-])gh(?:a|-as)?(?![\w./-])")

#: `gh <path>` pairs whose refusal means "the target cannot be named"; any other
#: gated-root refusal is `gh api` (or another path) and is "cannot prove".
_CLI_TARGET_PATHS = (("issue", "close"), ("pr", "merge"))


@dataclass(frozen=True)
class Result:
    outcome: str
    kind: str | None = None  # "issue" or "pr" for bound; None otherwise
    repo: str | None = None
    number: str | None = None
    heads: tuple[str | None, ...] = (None,)
    reason: str = ""
    exempt: bool = False  # gh_argv's not-planned/duplicate close exemption

    @property
    def gated(self) -> bool:
        """A close or merge call the gate can see: bound or unbound."""
        return self.outcome in (BOUND, UNBOUND)


def classify(tokens: list[str], env: dict | None = None) -> Result:
    """Classify one shell command segment. Whether the segment is a gh call at
    all, and with what environment, is `gh_segment`'s decision (shell grammar);
    this module reads only the gh argv it is handed. `env` is the environment the
    command inherits (the hook process's when None)."""
    segment = gh_segment.gh_segment(tokens)
    if segment.kind == gh_segment.NOT_GH:
        return Result(NOT_GATED, reason=segment.reason)
    if segment.kind == gh_segment.UNPROVABLE:
        return Result(UNPROVABLE, reason=segment.reason)
    merged = dict(os.environ if env is None else env)
    merged.update(segment.env)
    return classify_argv(list(segment.argv), merged)


def _raw_method_flags(tokens: list[str]) -> int:
    """How many method flags the raw argv carries: `-X`, `--method`,
    `--method=V`, and `X` inside a short-flag cluster (`-iX`). A count above what
    the parse recorded means one was swallowed as another flag's value."""
    count = 0
    for token in tokens:
        if token == "--":
            break
        if token in ("--method",) or token.startswith("--method="):
            count += 1
        elif token.startswith("-") and not token.startswith("--") and "X" in token[1:]:
            count += 1
    return count


#: The read paths a leading repo flag may precede (harmonic-forge#1605). Only these
#: are classified through a moved flag; any other leading-flag call stays unprovable.
READ_PATHS = frozenset({
    ("issue", "view"), ("issue", "list"), ("issue", "status"),
    ("pr", "view"), ("pr", "list"), ("pr", "status"), ("pr", "checks"), ("pr", "diff"),
})


def _leading_repo_read(argv: list[str], env: dict) -> Result | None:
    """`gh -R X issue view 5` and its `-RX`, `--repo X`, `--repo=X` spellings: the
    flag is moved once to just after the two-word path (no recursion) and the
    call re-classified.
    Returned only when the result is ALLOWED and the parsed path is the literal
    read path the argv names; None otherwise, which leaves today's UNPROVABLE."""
    head = argv[0]
    if head in ("-R", "--repo"):
        if len(argv) < 2:
            return None
        value, rest = argv[1], argv[2:]
    elif head.startswith("--repo="):
        value, rest = head[len("--repo="):], argv[1:]
    elif head.startswith("-R") and len(head) > 2 and not head.startswith("-R="):
        value, rest = head[2:], argv[1:]
    else:
        return None
    if not value or len(rest) < 2 or rest[0] not in ("issue", "pr") \
            or (rest[0], rest[1]) not in READ_PATHS:
        return None
    # Right after the two-word path, never at the end: a trailing dangling
    # flag must stay dangling, not take the moved flag as its value.
    moved = rest[:2] + ["--repo", value] + rest[2:]
    result = _classify_builtin(moved, env)
    if result.outcome != ALLOWED:
        return None
    try:
        path = tuple(gh_argv.parse(moved).path)
    except gh_argv.ArgvError:
        return None
    return result if path in READ_PATHS and path == (rest[0], rest[1]) else None


def _plain_command(raw: str | None) -> bool:
    """The whole command as typed is plain words and single spaces, so bash can
    neither run nor rewrite anything the tokenized argv hides (a substitution in
    a stripped `X="$(…)"` prefix, a word shlex cut at `#`, a heredoc, a second
    segment). harmonic-forge#1605 reforge epoch 2."""
    return bool(raw) and set(raw) <= _PLAIN_COMMAND


_PLAIN_COMMAND = PLAIN | {" "}


def classify_argv(argv: list[str], env: dict, raw: str | None = None) -> Result:
    """Classify one gh argv (the words after `gh`) against the pinned grammar.
    `raw` is the hook's whole command text; a leading repo flag before a read
    path is a read only when it is given and plain (`_plain_command`)."""
    if not argv:
        return Result(NOT_GATED, reason="bare gh")
    if argv[0] not in gh_argv.load_table()["builtins"]:
        # A leading repo flag before a read path is a read (harmonic-forge#1605).
        read = _leading_repo_read(argv, env) if _plain_command(raw) else None
        if read is not None:
            return read
        # An alias or extension the gate does not expand, or a flag before the
        # command (cobra resolves `gh -R o/r issue close 5` to issue close).
        return Result(UNPROVABLE, reason=f"`gh {argv[0]}` is not a builtin command; cannot prove it is not a close")
    return _classify_builtin(argv, env)


def _classify_builtin(argv: list[str], env: dict) -> Result:
    """Classify a gh argv whose first word is a builtin; never hoists a flag."""
    if argv[0] not in gh_argv.load_table()["builtins"]:
        return Result(UNPROVABLE, reason=f"`gh {argv[0]}` is not a builtin command; cannot prove it is not a close")
    if argv[0] not in gh_argv.GATED_ROOTS:
        return Result(NOT_GATED, reason="a gh builtin root outside the gated roots")
    try:
        parsed = gh_argv.parse(argv)
    except gh_argv.ArgvError as exc:
        return Result(UNPARSEABLE, reason=str(exc))
    if tuple(parsed.path[:1]) == ("api",) and _raw_method_flags(argv[1:]) > sum(
            1 for name, _ in parsed.flags if name == "--method"):
        # A method flag the parse did not record was consumed as another flag's
        # value (a drifted API flag table): a merge must not read as a GET
        # (harmonic-forge#1496 re-scope).
        return Result(UNPROVABLE, reason="a gh api method flag the pinned table did not record")
    verdict = gh_argv.decide(argv, env)
    if verdict.action == "allow" and parsed.help and (
            parsed.path in _CLI_TARGET_PATHS or tuple(parsed.path[:1]) == ("api",)):
        # A help call on a close or merge path, or on `gh api` (which can close
        # or merge): a drifted flag table can read a value as `--help`, so this
        # cannot prove the call is not a close (harmonic-forge#1496 reforge pass 1).
        return Result(UNPROVABLE, reason="a help flag on a close or merge path")
    if verdict.action == "gate" and verdict.target is not None:
        target = verdict.target
        if target.number:
            return Result(BOUND, kind=target.kind, repo=target.repo, number=target.number,
                          heads=target.heads, reason=verdict.reason, exempt=target.exempt)
        # `gh pr merge` with no argument yields a gate verdict with an empty number.
        return Result(UNBOUND, kind=target.kind, repo=target.repo, heads=target.heads,
                      reason="no number the gate can bind")
    if verdict.action == "allow":
        return Result(ALLOWED, reason=verdict.reason)
    if parsed.path in _CLI_TARGET_PATHS:
        return Result(UNBOUND, kind="issue" if parsed.path[0] == "issue" else "pr", reason=verdict.reason)
    return Result(UNPROVABLE, reason=verdict.reason)


def _undecided(result: Result) -> bool:
    return result.outcome in (UNPARSEABLE, UNPROVABLE)


def close_target(tokens: list[str], env: dict | None = None) -> Result | None:
    """The result for an issue close, or for a call that cannot be proved not to
    be one (unparseable or unprovable). None only when the segment is provably
    not an issue close."""
    result = classify(tokens, env)
    return result if (result.gated and result.kind == "issue") or _undecided(result) else None


def merge_target(tokens: list[str], env: dict | None = None) -> Result | None:
    """The result for a pull-request merge, or for a call that cannot be proved
    not to be one. None only when the segment is provably not a merge."""
    result = classify(tokens, env)
    return result if (result.gated and result.kind == "pr") or _undecided(result) else None
