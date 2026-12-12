"""Shared shell-command parsing for tools/hooks/ (harmonic-forge#167).

Extracted from block_lane1_status_claims.py, which originally carried this
logic as its own private helpers — mypy_cwd_trap.py needed the same
heredoc-masking + segment-splitting, and a second copy is exactly the drift
risk both hooks exist to avoid: block_lane1_status_claims.py's own
command_segments() already had a real bug (payload cwd never threaded into
decision(), tracked separately, not fixed here) that a duplicated copy would
have silently forked instead of shared.

No fail-open/fail-closed policy lives here — that's each caller's own
decision()/denial() logic. This module only parses; it never denies.
"""

import re
import shlex
import string
from pathlib import Path
from typing import NamedTuple

#: The one closed plain-word character set; `plain_words` and `batch_auth` share it (harmonic-forge#1840).
PLAIN = frozenset(string.ascii_letters + string.digits + "_./:=@%+,-")

HEREDOC_START = re.compile(
    r"<<(?P<strip_tabs>-?)\s*(?P<quote>['\"]?)(?P<delimiter>[A-Za-z_][A-Za-z0-9_]*)(?P=quote)"
)


def mask_heredoc_bodies(command: str) -> str:
    """Replace complete heredoc bodies so their prose is not parsed as shell."""
    masked: list[str] = []
    cursor = 0
    search_from = 0
    while match := HEREDOC_START.search(command, search_from):
        line_end = command.find("\n", match.end())
        if line_end == -1:
            break
        delimiter = match.group("delimiter")
        body_start = line_end + 1
        line_start = body_start
        while line_start < len(command):
            next_line_end = command.find("\n", line_start)
            if next_line_end == -1:
                candidate = command[line_start:]
                next_search_from = len(command)
            else:
                candidate = command[line_start:next_line_end]
                next_search_from = next_line_end + 1
            if (candidate.lstrip("\t") if match.group("strip_tabs") else candidate) == delimiter:
                masked.extend((command[cursor:body_start], "__HEREDOC_BODY__\n"))
                cursor = line_start
                search_from = next_search_from
                break
            if next_line_end == -1:
                return command
            line_start = next_line_end + 1
        else:
            return command
    masked.append(command[cursor:])
    return "".join(masked)


_MASKED = ";&|()\n"
_COMMENT_BOUNDARY = frozenset(" \t\n;&|()<>")


def _mask_quoted_punctuation(text: str, *, delete: bool = True) -> tuple[str, list[str]]:
    """`text` with every quoted or escaped character from `;&|()\\n` replaced by
    `\\x00`, and the replaced characters in order (harmonic-forge#1840).

    `shlex` returns a quoted all-punctuation word (`";"`) as a bare operator
    token, so the lexer reads the masked text and each word's `\\x00`s are put
    back from the list. A `\\x00` already in the text goes on the list as
    itself. The scan mirrors `shlex` posix quoting (single quotes literal; in
    double quotes `\\` escapes only `"` and `\\`; unquoted `\\` escapes the
    next character) and does two things bash does that `shlex` cannot: an
    unquoted word-initial `#` drops the text up to the next newline (bash
    manual §3.1.3), and outside single quotes a backslash-newline is deleted.
    An unbalanced quote ends the scan in its quote; the lexer then raises.

    `delete=False` turns both deletions off and keeps every character
    (harmonic-forge#1840 sticky-wicket PATCH): the scan has no `${...}`,
    `$(...)`, backtick or `$'...'` state, so a `#` it reads as a comment
    start may be text bash runs. `simple_commands` over-reads instead, which
    fails closed."""
    out: list[str] = []
    saved: list[str] = []
    state = "out"
    boundary = True  # the last character kept ends a word unquoted
    index = 0
    while index < len(text):
        char = text[index]
        nxt = text[index + 1] if index + 1 < len(text) else ""
        quoted = state != "out"
        if state == "out":
            if delete and char == "\\" and nxt == "\n":
                index += 2
                continue
            if delete and char == "#" and boundary:
                newline = text.find("\n", index)
                index = len(text) if newline == -1 else newline
                continue
            if not delete and char == "\\" and nxt == "\n":
                # Two-pass sticky-wicket PATCH (Q1, Q2): with no deletion an
                # unquoted backslash-newline passes through unmasked, so the
                # lexer reads it exactly as main's did.
                out.append(char)
                out.append(nxt)
                index += 2
                boundary = True
                continue
            if char in "'\"":
                state = "single" if char == "'" else "double"
            elif char == "\\" and nxt:
                out.append(char)
                char, quoted = nxt, True
                index += 1
            boundary = not quoted and char in _COMMENT_BOUNDARY
        elif state == "single":
            if char == "'":
                state = "out"
        else:
            if delete and char == "\\" and nxt == "\n":
                index += 2
                continue
            if char == "\\" and nxt in ('"', "\\"):
                out.append(char)
                char = nxt
                index += 1
            elif char == '"':
                state = "out"
        index += 1
        if char == "\x00" or (quoted and char in _MASKED):
            saved.append(char)
            out.append("\x00")
        else:
            out.append(char)
    return "".join(out), saved


def command_segments(command: str) -> list[list[str]]:
    """Split shell control operators and bare newlines while retaining quoted text.

    harmonic-forge#1840: the words are bash's for a mid-word `#` and a quoted or
    escaped separator, which never splits a segment.

    Two-pass sticky-wicket PATCH (Q3): where that reading raises, the result
    is main's reading (shlex's own `#` commenter, no pre-pass), so this never
    raises on text main parsed; seven callers allow on `ValueError`. Residual:
    for such input AC1 holds only as far as main's reading does."""
    punctuation = ";&|()\n"
    try:
        lexed, saved = _mask_quoted_punctuation(mask_heredoc_bodies(command))
        restore = iter(saved)
        lexer = shlex.shlex(lexed, posix=True, punctuation_chars=punctuation)
        lexer.whitespace_split = True
        lexer.whitespace = lexer.whitespace.replace("\n", "")
        lexer.commenters = ""
        segments: list[list[str]] = [[]]
        for token in lexer:
            if token and all(char in punctuation for char in token):
                if segments[-1]:
                    segments.append([])
            else:
                segments[-1].append("".join(next(restore) if c == "\x00" else c for c in token))
    except ValueError:
        lexer = shlex.shlex(mask_heredoc_bodies(command), posix=True, punctuation_chars=punctuation)
        lexer.whitespace_split = True
        lexer.whitespace = lexer.whitespace.replace("\n", "")
        segments = [[]]
        for token in lexer:
            if token and all(char in punctuation for char in token):
                if segments[-1]:
                    segments.append([])
            else:
                segments[-1].append(token)
    return [segment for segment in segments if segment]


_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def strip_invocation_prefix(tokens: list[str], unwrap_shells: bool = True) -> list[str]:
    """Remove shell wrappers before the invoked program.

    Also strips both house-mandated account-scoping wrappers for `gh`
    (`reference_two_account_routing`: "Never `gh auth switch` -- use the
    `gha`/`gh-as` wrapper") so `batch_gate.py`'s classifiers -- which
    require the post-strip token to resolve to `gh` -- see the underlying
    `gh` invocation regardless of which wrapper preceded it
    (harmonic-forge#578):

    - `gh-as <account> <command...>` (`~/harmonic-forge/tools/gh/gh-as`)
      already places a literal `gh` token after the account
      (`gh-as vitalharmony gh pr merge ...`) -- stripping the two leading
      tokens is enough, mirroring the identical handling already present
      in `block_lane2_status_claims.py` and `enforce_gate_ci_on_raw_post.py`
      for this same wrapper.
    - `gha <account> <gh-args...>` (`~/.local/bin/gha`) never places a
      literal `gh` token after the account -- `gha vh issue close 395
      --repo ...` passes `issue close 395 --repo ...` straight through its
      own `exec env GH_TOKEN=... gh "$@"` line. A bare prefix-strip would
      therefore leave tokens starting with `issue`, which still doesn't
      resolve to `gh` -- so this branch additionally *synthesizes* the `gh`
      token `gha`'s own exec line supplies, rather than merely skipping
      past it. Without this, `gha vh issue close ...`/`gha vh pr merge ...`
      classify as `None` ("not this hook's business") -- an unconditional,
      unprompted allow with zero BATCH grant, the identical incident shape
      #578 exists to close, and `gha` is independently mandated by the same
      `reference_two_account_routing` memory as `gh-as` (verified live,
      preclose-inspection finding on this issue) -- not a hypothetical
      wrapper nobody reaches for.
    """
    working = list(tokens)
    index = 0
    while index < len(working):
        token = working[index]
        if _ASSIGNMENT.match(token) or token == "nohup":
            index += 1
        # harmonic-forge#1443 pass 1 (sticky-wicket PATCH): exec, time and
        # command take their own options before the program, so each strips
        # them here like env/timeout/nice below.
        elif token == "exec":
            index += 1
            while index < len(working) and working[index].startswith("-"):
                opt = working[index]
                index += 1
                if opt == "--":
                    break
                if opt == "-a" and index < len(working):  # -a NAME
                    index += 1
        elif token == "time":
            index += 1
            while index < len(working) and working[index] in ("-p", "--"):
                index += 1
                if working[index - 1] == "--":
                    break
        elif token == "command":
            # Only -p and -- are consumed: `command -v`/`-V` leave their flag
            # standing as the program, so a lookup is never read as a run.
            index += 1
            while index < len(working) and working[index] in ("-p", "--"):
                index += 1
                if working[index - 1] == "--":
                    break
        # harmonic-forge#1443: a reserved word (`then`, `do`, `!`, `{`, ...) or
        # `exec` leads the segment `command_segments` cuts from a compound
        # command; the program follows it. One branch of this loop, so an
        # interleaved `then time ! gh ...` strips fully.
        elif token in PREFIX_WORDS:
            index += 1
        elif token == "env":
            index += 1
            while index < len(working) and working[index].startswith("-"):
                if working[index] in ("-u", "--unset"):
                    index += 1
                index += 1
        elif Path(token).name == "gh-as" and index + 1 < len(working):
            index += 2
        elif Path(token).name == "gha" and index + 1 < len(working):
            working = working[:index] + ["gh"] + working[index + 2:]
        # harmonic-forge#787: timeout/nice/stdbuf are the same "invocation
        # prefix" class as env/nohup/time above -- they wrap the real
        # command without invoking a shell, and were simply missing here.
        # Each strips its own flags, then its own positional argument
        # (timeout's DURATION; nice's -n/-N adjustment, when given as a
        # separate token), leaving the wrapped command for the next
        # iteration of this same loop (so a stack like `nice timeout 5 tee`
        # unwraps fully).
        elif Path(token).name == "timeout":
            index += 1
            while index < len(working) and working[index].startswith("-"):
                opt = working[index]
                if opt in ("-k", "--kill-after", "-s", "--signal"):
                    index += 1
                    if index < len(working):
                        index += 1
                else:
                    # bare flags (-v, --preserve-status, --foreground) and
                    # the --kill-after=X/--signal=X joined forms both just
                    # consume one token.
                    index += 1
            if index < len(working):  # the DURATION positional
                index += 1
        elif Path(token).name == "nice":
            index += 1
            # Looped, not a single peek: a preclose refuter reproduced
            # `nice -n5 tee <protected>` and `nice -- tee <protected>` both
            # slipping past a single-token check. `-n` (getopt allows the
            # value attached: `-n5`) and the bare `-NUM` short form both fall
            # to the generic branch below, matching timeout/stdbuf's own
            # permissive consume-any-dash-token style -- an unrecognized
            # flag is consumed rather than left standing in front of the
            # write verb, which would otherwise hide it from every rule below.
            while index < len(working) and working[index].startswith("-") and working[index] != "--":
                opt = working[index]
                if opt in ("-n", "--adjustment"):
                    index += 1
                    if index < len(working):
                        index += 1
                else:
                    index += 1
            if index < len(working) and working[index] == "--":
                index += 1
        elif Path(token).name == "stdbuf":
            index += 1
            while index < len(working) and working[index].startswith("-"):
                opt = working[index]
                if opt in ("-i", "-o", "-e"):
                    index += 1
                    if index < len(working):
                        index += 1
                else:
                    # combined -oL/-iL/-eL, and --input=/--output=/--error=
                    index += 1
        # harmonic-forge#785: write guards pass unwrap_shells=False -- they must
        # still see the nested shell, or their nested-shell rules never fire.
        # harmonic-forge#787: dash/ksh join bash/sh/zsh here -- NESTED_SHELLS
        # in block_lane1_status_claims.py already named all five; only this
        # unwrap set had fallen behind.
        elif (unwrap_shells
              and Path(token).name in {"bash", "sh", "zsh", "dash", "ksh"}
              and index + 2 < len(working)
              and working[index + 1] in {"-c", "-lc", "--command"}):
            try:
                nested = shlex.split(working[index + 2])
            except ValueError:
                return []
            working = working[:index] + nested + working[index + 3:]
        else:
            break
    return working[index:]


# harmonic-forge#1289: simple commands with redirects, for the never-refuse
# sample's ordinary classifier. Additive: nothing above changes.
# `command_segments` leaves `>`/`<` inside words, so `2>&1` yields a program
# `1` and loop keywords and heredoc delimiters read as programs; this lexer
# treats `<>` as punctuation and returns each simple command's argv apart from
# its redirects.

_SIMPLE_PUNCTUATION = ";&|()<>\n"
#: Every operator, longest first within a shared prefix: a punctuation token
#: from shlex (`&&(`, `);`, `<(`) is split left to right by longest match.
_OPERATORS = ("&>>", "&>", "<<<", "<<", "<&", "<>", "<(", ">>", ">|", ">&", ">(", "&&", "||",
              "|&", ";;", ";", "&", "|", "(", ")", "\n", "<", ">")
_SEPARATORS = frozenset({";", "&", "|", "&&", "||", "|&", ";;", "\n"})
#: Reserved words stripped from the front of a simple command's argv.
RESERVED_WORDS = frozenset({"if", "then", "else", "elif", "fi", "do", "done", "while", "until",
                            "{", "}", "!"})
#: harmonic-forge#1443: the reserved words `strip_invocation_prefix` drops before
#: the program (`exec`, `time` and `command` have their own option-aware branches).
#: Known residuals, not stripped: `function f { ...; }`, `eval "..."`, `coproc`.
PREFIX_WORDS = RESERVED_WORDS
_HEREDOC_MASK = "__HEREDOC_BODY__"


class NotOrdinary(Exception):
    """A command that parses but is not an ordinary read, probe or scratch
    write; `str(exc)` is the counted reason."""


class SimpleCommand(NamedTuple):
    argv: list[str]
    redirects: list[tuple[str, str | None]]
    sep_before: str | None
    sep_after: str | None
    #: harmonic-forge#1461: argv indices of all-ASCII-digit words that come
    #: directly before a redirect operator. Each may be a descriptor (`2>f`,
    #: which bash removes) or an argument (`2 >f`); the tokenizer cannot tell.
    #: argv itself is unchanged; a consumer chooses how to read them.
    fd_candidates: tuple[int, ...] = ()


class GroupMarker(NamedTuple):
    kind: str  # "open" or "close"


def _split_operators(token: str) -> list[str]:
    out: list[str] = []
    index = 0
    while index < len(token):
        for op in _OPERATORS:
            if token.startswith(op, index):
                out.append(op)
                index += len(op)
                break
        else:
            raise ValueError(f"unrecognized shell operator in {token!r}")
    return out


_DESCRIPTOR_BOUNDARY = frozenset(" \t\n;|&()")


def _proven_descriptor(token: str, lexer: shlex.shlex, lexed: str) -> bool:
    """True only when the raw text proves `token` is a descriptor bash strips:
    one unquoted, unescaped ASCII digit, at a word boundary, attached to an
    operator that starts with `<` or `>` (never `&>`/`&>>`, which take none).
    When shlex ends a word on a punctuation character it has read exactly that
    one character past the word, so the stream position locates it. Anything
    unprovable (quotes, a backslash, `10>`, `{fd}>`, an unknown position) is
    False: the digit stays an argument."""
    # The caller records only all-digit words. A boundary right before the
    # character ahead of the operator means the raw word is exactly that one
    # character, so a quote, a backslash or a second digit cannot be in it.
    if not lexer._pushback_chars:
        return False
    try:
        end = lexer.instream.tell()
    except (AttributeError, OSError, ValueError):
        return False
    if end < 2 or end > len(lexed) or lexed[end - 1] not in "<>":
        return False
    return end == 2 or lexed[end - 3] in _DESCRIPTOR_BOUNDARY


def simple_commands(command: str) -> list[SimpleCommand | GroupMarker]:
    """The simple commands of `command`, in order, with grouping markers.

    Raises `ValueError` when the text does not parse (an unbalanced quote, an
    unknown operator, a redirect with no target) and `NotOrdinary` on an
    output process substitution `>(`."""
    # harmonic-forge#1840: the lexer reads the masked text, so a quoted or
    # escaped `;&|()\n` is a word character and the operator test below sees
    # only unquoted punctuation; `_proven_descriptor` reads the same text.
    # No deletion here (sticky-wicket PATCH): a misread `#` must over-read,
    # never drop a command bash runs.
    lexed, saved = _mask_quoted_punctuation(mask_heredoc_bodies(command), delete=False)
    restore = iter(saved)
    lexer = shlex.shlex(lexed, posix=True, punctuation_chars=_SIMPLE_PUNCTUATION)
    lexer.whitespace_split = True
    lexer.whitespace = lexer.whitespace.replace("\n", "")
    # shlex starts a comment at `#` even mid-word and swallows the newline
    # after it, joining the next line's command to this one; bash does
    # neither. `#` stays an ordinary character here (harmonic-forge#1289 pass 1),
    # and the pre-pass is told not to drop comments (harmonic-forge#1840).
    lexer.commenters = ""
    items: list[tuple[str, str]] = []
    #: harmonic-forge#1461 (sticky-wicket PATCH, epoch 3): indices into `items`
    #: of words the RAW text proves bash reads as a file descriptor. Default is
    #: "an argument" (kept, so a gated call is refused, never allowed).
    attached: set[int] = set()
    while True:
        token = lexer.get_token()
        if token == lexer.eof:
            break
        if token and all(char in _SIMPLE_PUNCTUATION for char in token):
            items.extend(("op", op) for op in _split_operators(token))
        else:
            if _proven_descriptor(token, lexer, lexed):
                attached.add(len(items))
            items.append(("word", "".join(next(restore) if c == "\x00" else c for c in token)))

    out: list[SimpleCommand | GroupMarker] = []
    argv: list[str] = []
    redirects: list[tuple[str, str | None]] = []
    candidates: list[int] = []
    sep_before: str | None = None
    pending: str | None = None
    heredocs: list[str] = []
    closing_delimiter: str | None = None

    def end(sep: str | None) -> None:
        nonlocal argv, redirects, sep_before, candidates
        dropped = 0
        while argv and argv[0] in RESERVED_WORDS:
            argv.pop(0)
            dropped += 1
        if argv or redirects:
            # Indices were recorded before the reserved words were stripped.
            fd = tuple(i - dropped for i in candidates if i >= dropped)
            out.append(SimpleCommand(argv, redirects, sep_before, sep, fd))
        argv, redirects, sep_before, candidates = [], [], sep, []

    last_word_attached = False
    for index, (kind, value) in enumerate(items):
        if kind == "word" and pending is None:
            last_word_attached = index in attached
        if pending is not None:
            op, pending = pending, None
            if kind != "word":
                raise ValueError(f"redirect {op} has no target")
            if op in (">&", "<&") and (value.isdigit() or value == "-"):
                redirects.append((op, None))
            else:
                if op == "<<":
                    heredocs.append(value[1:] if value.startswith("-") else value)
                redirects.append((op, value))
            continue
        if kind == "word":
            if value == _HEREDOC_MASK:
                closing_delimiter = heredocs.pop(0) if heredocs else None
                continue
            if closing_delimiter is not None:
                delimiter, closing_delimiter = closing_delimiter, None
                if value == delimiter and not argv and not redirects:
                    continue
            argv.append(value)
            continue
        if value == ">(":
            raise NotOrdinary("process-substitution-write")
        if value in _SEPARATORS:
            end(value)
        elif value in ("(", ")"):
            end(value)
            out.append(GroupMarker("open" if value == "(" else "close"))
        elif value == "<(":
            end(value)
            out.append(GroupMarker("open"))
        else:
            # A digit word before a redirect stays in argv (harmonic-forge#1289
            # pass 1). When it is attached to the operator (`2>f`, no space)
            # bash reads it as a descriptor, so its index is recorded
            # (harmonic-forge#1461); a spaced digit (`2 >f`) is an argument.
            # Only a digit the raw text proves is a descriptor is recorded
            # (`_proven_descriptor`); `'2'>f`, `\\2>f`, `10>f`, `7&>f` stay arguments.
            if argv and argv[-1] and all(c in "0123456789" for c in argv[-1]) \
                    and last_word_attached and (len(argv) - 1) not in candidates:
                candidates.append(len(argv) - 1)
            pending = value
    if pending is not None:
        raise ValueError(f"redirect {pending} has no target")
    end(None)
    return out


def substitution_bodies(token: str) -> list[str]:
    """Every `$(...)` body (matched by parenthesis depth) and every backtick
    body in one word. Raises `ValueError` when one is unbalanced."""
    bodies: list[str] = []
    index = 0
    while index < len(token):
        if token.startswith("$(", index):
            depth, end = 1, index + 2
            while end < len(token) and depth:
                depth += {"(": 1, ")": -1}.get(token[end], 0)
                end += 1
            if depth:
                raise ValueError("unbalanced $( substitution")
            bodies.append(token[index + 2:end - 1])
            index = end
        elif token[index] == "`":
            end = token.find("`", index + 1)
            if end < 0:
                raise ValueError("unbalanced backtick substitution")
            bodies.append(token[index + 1:end])
            index = end + 1
        else:
            index += 1
    return bodies
