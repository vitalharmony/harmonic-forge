"""Shared shell-command parsing for tools/hooks/ (harmonic-forge#167).

Extracted from block_lane1_status_claims.py, which originally carried this
logic as its own private helpers — mypy_cwd_trap.py needed the same
heredoc-masking + segment-splitting, and a second copy is exactly the drift
risk both hooks exist to avoid: block_lane1_status_claims.py's own
command_segments() already had a real bug (payload cwd never threaded into
decision(), tracked separately, not fixed here) that a duplicated copy would
have silently forked instead of shared.

No decision is emitted here. A consumer whose `except` around a parse call
would otherwise let through a command that names its gated action calls
`raw_trigger_ask` in that branch and emits its own ask (harmonic-forge#2016).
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


def command_segments(command: str) -> list[list[str]]:
    """Split shell control operators and bare newlines while retaining quoted text."""
    punctuation = ";&|()\n"
    lexer = shlex.shlex(mask_heredoc_bodies(command), posix=True, punctuation_chars=punctuation)
    lexer.whitespace_split = True
    lexer.whitespace = lexer.whitespace.replace("\n", "")
    segments: list[list[str]] = [[]]
    for token in lexer:
        if token and all(char in punctuation for char in token):
            if segments[-1]:
                segments.append([])
        else:
            segments[-1].append(token)
    return [segment for segment in segments if segment]


#: The `words` op Tokens that end a segment; every other op Token is a redirect.
_SEGMENT_BREAKS = frozenset({";", "&", "&&", "|", "||", "|&", ";;", "(", ")", "\n"})


def words_segments(command: str) -> list[list[str]] | None:
    """`command`'s segments as `words` (harmonic-forge#1292) reads them, or None
    when `words` cannot read it (`NotOrdinary`). Comments are dropped, a
    control operator or separator ends a segment, and a redirect operator
    stays in its segment as its own text (harmonic-forge#1898)."""
    try:
        items = words(command)
    except NotOrdinary:
        return None
    segments: list[list[str]] = [[]]
    for item in items:
        if isinstance(item, Token):
            if item.kind == "comment":
                continue
            if item.text in _SEGMENT_BREAKS:
                if segments[-1]:
                    segments.append([])
                continue
        segments[-1].append(item.text)
    return [segment for segment in segments if segment]


def strict_segments(command: str) -> list[list[str]]:
    """Stricter-of-both segments (harmonic-forge#1898): `command_segments`'
    shlex reading, then each `words_segments` segment not already emitted.

    shlex ends a word at a mid-word `#` and splits on a quoted `;`/`&&`/`|`,
    so a command after either is missing from `command_segments`; `words`
    reads those as bash does, but reads `eval true ';' gh issue close 7` as
    one command where shlex sees the close. The two together are never looser
    than main. Only an ANY-DENY site (deny or ask when any segment matches)
    or an ALL-ALLOW site (allow only when every segment passes) may call
    this: a site that carries cwd or assignments across segments, walks a
    prefix, or counts or indexes segments can get LOOSER from an added
    segment, and keeps `command_segments`.

    Main's segments come FIRST on purpose: a site that stops at its first
    exception (`guard_gh_rest_budget.py` allows on any exception) must meet
    main's reading before the `words` one. Duplicates are dropped through a
    set (list membership is quadratic, and a hook that times out lets the
    command through), so a command both readings agree on returns main's
    list unchanged and a single-segment count still holds. Where `words`
    cannot read the command, main's reading stands alone; a `ValueError`
    from shlex propagates unchanged."""
    base = command_segments(command)
    extra = words_segments(command) or []
    seen = {tuple(segment) for segment in base}
    result = list(base)
    for segment in extra:
        key = tuple(segment)
        if key not in seen:
            seen.add(key)
            result.append(segment)
    return result


#: A backslash-newline (line continuation) goes whole, so a trigger that stops
#: at a newline still reads across a continuation.
#: `$` goes too, so the `$` that opens `$'...'` or `$"..."` quoting cannot split
#: the word (`g$'h'`, reforge pass 1 survivor 2); deleting it elsewhere only
#: joins text, which errs toward asking.
_QUOTING = re.compile(r"\\\n|[\"'\\$]")


def _newline_kept(match: "re.Match[str]") -> str:
    return "\n" if match.group() == "\\\n" else ""


def raw_trigger_ask(command: str, trigger: "re.Pattern[str]", reason: str) -> str | None:
    """`reason` when `command`, which a caller's parse could not read, names the
    caller's gated action in its raw text, else None (harmonic-forge#2016).
    `trigger` is searched with every `'`, `"` and `\\` deleted, so quoting and a
    backslash-newline cannot hide the action word. Decides and emits nothing:
    the caller emits its own ask. Heredoc bodies are searched too, so an
    unreadable command errs toward asking."""
    if not isinstance(command, str):
        return None
    # Two views, and either one triggers (reforge pass 1 survivor 1). Deleting a
    # backslash-newline reads a real continuation (`g\<NL>h`). Keeping it as a
    # newline reads the cases where bash does not continue: a backslash that is
    # itself escaped (`x\\<NL>gh`) or sits in a comment (`# note\<NL>gh`), which
    # deletion would glue onto the next word.
    views = (_QUOTING.sub("", command), _QUOTING.sub(_newline_kept, command))
    return reason if any(trigger.search(view) for view in views) else None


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
    #: harmonic-forge#1919: argv indices of words whose RAW text begins with an
    #: unquoted, unescaped `~/`, or is a lone unquoted `~`, the forms bash
    #: tilde-expands. shlex strips quotes, so argv alone cannot tell `'~/x'`
    #: from `~/x`. A word the raw text cannot prove is not recorded.
    tilde_words: tuple[int, ...] = ()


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


def _raw_start(lexer: shlex.shlex, lexed: str) -> int | None:
    """The raw offset in `lexed` of the next token, read before `get_token`
    (harmonic-forge#1919). shlex may already have read one character past a
    punctuation operator into `_pushback_chars`, so that count is subtracted;
    the whitespace shlex will skip is then skipped. None when unknown."""
    try:
        start = lexer.instream.tell() - len(lexer._pushback_chars)
    except (AttributeError, OSError, ValueError):
        return None
    if start < 0 or start > len(lexed):
        return None
    while start < len(lexed) and lexed[start] in lexer.whitespace:
        start += 1
    return start


def _proven_tilde(start: int | None, lexed: str, lexer: shlex.shlex) -> bool:
    """True only when the raw word at `start` begins with the two raw
    characters `~/`, or is the single raw character `~` followed by
    whitespace, an operator or the end of the text, or is `~name` (raw
    `[A-Za-z_][A-Za-z0-9._-]*` ended the same way or by `/`): the forms bash
    tilde-expands. `'~/x'`, `\\~/x`, `~'/x'`, `~\\/x`, `~''`, `~ro"o"t`,
    `~+`, `~-` and `~1` are False (harmonic-forge#1919)."""
    if start is None or not lexed.startswith("~", start):
        return False
    after = start + 1
    if after < len(lexed) and (lexed[after] == "_" or lexed[after].isascii() and lexed[after].isalpha()):
        after += 1
        while after < len(lexed) and lexed[after].isascii() and (lexed[after].isalnum() or lexed[after] in "._-"):
            after += 1
    if after == len(lexed):
        return True
    nxt = lexed[after]
    return nxt == "/" or nxt in lexer.whitespace or nxt in _SIMPLE_PUNCTUATION


def simple_commands(command: str) -> list[SimpleCommand | GroupMarker]:
    """The simple commands of `command`, in order, with grouping markers.

    Raises `ValueError` when the text does not parse (an unbalanced quote, an
    unknown operator, a redirect with no target) and `NotOrdinary` on an
    output process substitution `>(`."""
    lexed = mask_heredoc_bodies(command)
    lexer = shlex.shlex(lexed, posix=True, punctuation_chars=_SIMPLE_PUNCTUATION)
    lexer.whitespace_split = True
    lexer.whitespace = lexer.whitespace.replace("\n", "")
    # shlex starts a comment at `#` even mid-word and swallows the newline
    # after it, joining the next line's command to this one; bash does
    # neither. `#` stays an ordinary character, so a comment reads as words
    # (harmonic-forge#1289 pass 1).
    lexer.commenters = ""
    items: list[tuple[str, str]] = []
    #: harmonic-forge#1461 (sticky-wicket PATCH, epoch 3): indices into `items`
    #: of words the RAW text proves bash reads as a file descriptor. Default is
    #: "an argument" (kept, so a gated call is refused, never allowed).
    attached: set[int] = set()
    #: harmonic-forge#1919: indices into `items` of words the RAW text proves
    #: begin with an unquoted, unescaped tilde bash expands (`_proven_tilde`).
    tilde: set[int] = set()
    while True:
        start = _raw_start(lexer, lexed)
        token = lexer.get_token()
        if token == lexer.eof:
            break
        if token and all(char in _SIMPLE_PUNCTUATION for char in token):
            items.extend(("op", op) for op in _split_operators(token))
        else:
            if _proven_descriptor(token, lexer, lexed):
                attached.add(len(items))
            if _proven_tilde(start, lexed, lexer):
                tilde.add(len(items))
            items.append(("word", token))

    out: list[SimpleCommand | GroupMarker] = []
    argv: list[str] = []
    redirects: list[tuple[str, str | None]] = []
    candidates: list[int] = []
    tildes: list[int] = []
    sep_before: str | None = None
    pending: str | None = None
    heredocs: list[str] = []
    closing_delimiter: str | None = None

    def end(sep: str | None) -> None:
        nonlocal argv, redirects, sep_before, candidates, tildes
        dropped = 0
        while argv and argv[0] in RESERVED_WORDS:
            argv.pop(0)
            dropped += 1
        if argv or redirects:
            # Indices were recorded before the reserved words were stripped.
            fd = tuple(i - dropped for i in candidates if i >= dropped)
            tw = tuple(i - dropped for i in tildes if i >= dropped)
            out.append(SimpleCommand(argv, redirects, sep_before, sep, fd, tw))
        argv, redirects, sep_before, candidates, tildes = [], [], sep, [], []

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
            if index in tilde:
                tildes.append(len(argv))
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


# --------------------------------------------------------------------------
# harmonic-forge#1292 (operator ruling Q2(a)): one quote-aware word lexer.
#
# Additive: nothing above changes. Stdlib only, and no regular expression
# reads quoting (Q11(a)'s stdlib constraint stands). `words(command)` returns
# the command's tokens in source order, each with its (start, end) offsets in
# the heredoc-masked text: an operator or separator `Token`, a `comment`
# `Token`, or a `Word`. A `Word` is its `Part`s, one per quoting run.
#
# Live substitution and live variables are structural facts on a part, never
# a substring of its text: `Part.substitutions` holds the span of every live
# command substitution (an unescaped `$(` or backtick in a `none` or `double`
# part; `$((…))` is arithmetic and not itself counted, a `$(` inside it is),
# and `Part.variables` every live `$NAME`/`${NAME}`, so `\$X` is literal.
#
# The domain is closed. Supported: the quoting kinds below, backslash escapes
# and line continuations, comments, the operators in `_OPERATORS`, `$(…)` and
# backtick spans (nested quotes and spans inside them included; a backtick
# body is un-escaped and lexed as a `$(…)` body is), `$((…))`,
# and `${…}` with no quotes, whitespace, `$`, backtick, `{` or backslash
# inside. Anything else raises `NotOrdinary` rather than guessing: `case`
# or a heredoc inside `$(…)`, any other `${…}`, `$"…"`, a `<(…)`/`>(…)`
# body, a quote inside `$((…))`, an unbalanced span, an unterminated quote,
# and a `<<WORD` that `mask_heredoc_bodies` matched inside quotes or a comment
# (its regex would have misread it).

#: The quoting kinds a `Part` carries.
QUOTINGS = ("none", "single", "double", "ansi-c")


class Part(NamedTuple):
    """One quoting run of a word. `text` is the run after quote removal, with
    a substitution span kept whole as its source text."""
    text: str
    quoting: str
    #: (start, end) source offsets of each live command substitution.
    substitutions: tuple[tuple[int, int], ...] = ()
    #: The names of the live `$NAME`/`${NAME}` expansions, in order.
    variables: tuple[str, ...] = ()


class Word(NamedTuple):
    parts: tuple[Part, ...]
    start: int
    end: int

    @property
    def text(self) -> str:
        return "".join(part.text for part in self.parts)

    @property
    def substitutions(self) -> tuple[tuple[int, int], ...]:
        return tuple(span for part in self.parts for span in part.substitutions)

    @property
    def variables(self) -> tuple[str, ...]:
        return tuple(name for part in self.parts for name in part.variables)


class Token(NamedTuple):
    """An operator or separator (`kind` "op", `text` one of `_OPERATORS`) or a
    comment (`kind` "comment", `text` from `#` to the end of its line)."""
    kind: str
    text: str
    start: int
    end: int


_WORD_BREAK = frozenset(" \t\n;&|()<>")
_NAME_START = frozenset(string.ascii_letters + "_")
_NAME_CHARS = _NAME_START | frozenset(string.digits)
_SPECIAL_PARAMETERS = frozenset("0123456789@*#?$!-")
_BRACE_FORBIDDEN = frozenset("'\"` \t\n$\\{")
_DOUBLE_ESCAPES = frozenset('$`"\\')
_ANSI_C = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b",
           "f": "\f", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}


class _Lexer:
    def __init__(self, text: str) -> None:
        self.text = text
        self.n = len(text)

    def continued(self, index: int) -> int:
        """`index` past any backslash-newline line continuations."""
        while self.text.startswith("\\\n", index):
            index += 2
        return index

    def tokens(self, index: int, nested: bool) -> tuple[list, int]:
        """Tokens from `index`. Nested (a `$(` body), it stops after the `)`
        that closes the span and returns the index past it."""
        text, out, depth = self.text, [], 0
        while True:
            if index >= self.n:
                if nested:
                    raise NotOrdinary("unbalanced $( ) span")
                return out, index
            char = text[index]
            if text.startswith("\\\n", index):
                index += 2
            elif char in " \t":
                index += 1
            elif char == "#":
                end = text.find("\n", index)
                end = self.n if end < 0 else end
                out.append(Token("comment", text[index:end], index, end))
                index = end
            elif char in _WORD_BREAK:
                op = next(o for o in _OPERATORS if text.startswith(o, index))
                # Reforge pass 1 S13: a `<`/`>` and `(` joined by a line
                # continuation open a process substitution too.
                if op in ("<(", ">(") or (op in ("<", ">")
                                          and text.startswith("(", self.continued(index + 1))):
                    raise NotOrdinary("process substitution")
                if nested:
                    if op == "<<":
                        raise NotOrdinary("heredoc inside $( )")
                    if op == "(":
                        depth += 1
                    elif op == ")":
                        if not depth:
                            return out, index + 1
                        depth -= 1
                out.append(Token("op", op, index, index + len(op)))
                index += len(op)
            else:
                word, index = self.word(index)
                if nested and word.parts == (Part("case", "none"),) and self.command_position(out):
                    raise NotOrdinary("case inside $( )")
                out.append(word)

    @staticmethod
    def command_position(out: list) -> bool:
        if not out:
            return True
        last = out[-1]
        if isinstance(last, Token):
            return last.kind == "comment" or last.text in _SEPARATORS or last.text in ("(", ")")
        return last.text in RESERVED_WORDS and len(last.parts) == 1 and last.parts[0].quoting == "none"

    def word(self, index: int) -> tuple[Word, int]:
        text, start = self.text, index
        parts: list[Part] = []
        buf: list[str] = []
        subs: list[tuple[int, int]] = []
        names: list[str] = []

        def flush() -> None:
            if buf or subs or names:
                parts.append(Part("".join(buf), "none", tuple(subs), tuple(names)))
            buf.clear()
            subs.clear()
            names.clear()

        while index < self.n:
            char = text[index]
            if char == "\\":
                if index + 1 >= self.n:
                    buf.append(char)
                    index += 1
                elif text[index + 1] == "\n":
                    index += 2
                else:
                    buf.append(text[index + 1])
                    index += 2
            elif char in _WORD_BREAK:
                break
            elif char == "'":
                flush()
                end = text.find("'", index + 1)
                if end < 0:
                    raise NotOrdinary("unterminated single quote")
                parts.append(Part(text[index + 1:end], "single"))
                index = end + 1
            elif char == '"':
                flush()
                part, index = self.double(index)
                parts.append(part)
            elif char == "`":
                end = self.backtick(index, names)
                buf.append(text[index:end])
                subs.append((index, end))
                index = end
            elif char == "$":
                after = self.continued(index + 1)
                following = text[after] if after < self.n else ""
                if following == "'":
                    flush()
                    part, index = self.ansi_c(after)
                    parts.append(part)
                elif following == '"':
                    raise NotOrdinary('$"…" locale string')
                else:
                    index = self.dollar(index, buf, subs, names)
            else:
                buf.append(char)
                index += 1
        flush()
        return Word(tuple(parts), start, index), index

    def double(self, index: int) -> tuple[Part, int]:
        """The double-quoted part opening at `index`; only `\\$`, `` \\` ``,
        `\\"`, `\\\\` and backslash-newline are escapes inside it."""
        text = self.text
        buf: list[str] = []
        subs: list[tuple[int, int]] = []
        names: list[str] = []
        index += 1
        while index < self.n:
            char = text[index]
            if char == '"':
                return Part("".join(buf), "double", tuple(subs), tuple(names)), index + 1
            if char == "\\" and index + 1 < self.n and text[index + 1] == "\n":
                index += 2
            elif char == "\\" and index + 1 < self.n and text[index + 1] in _DOUBLE_ESCAPES:
                buf.append(text[index + 1])
                index += 2
            elif char == "`":
                end = self.backtick(index, names, in_double=True)
                buf.append(text[index:end])
                subs.append((index, end))
                index = end
            elif char == "$":
                index = self.dollar(index, buf, subs, names)
            else:
                buf.append(char)
                index += 1
        raise NotOrdinary("unterminated double quote")

    def ansi_c(self, index: int) -> tuple[Part, int]:
        """The `$'…'` part whose quote is at `index`."""
        text = self.text
        buf: list[str] = []
        index += 1
        while index < self.n:
            char = text[index]
            if char == "\\" and index + 1 < self.n:
                buf.append(_ANSI_C.get(text[index + 1], "\\" + text[index + 1]))
                index += 2
            elif char == "'":
                return Part("".join(buf), "ansi-c"), index + 1
            else:
                buf.append(char)
                index += 1
        raise NotOrdinary("unterminated $'…' quote")

    def backtick(self, index: int, names: list[str], in_double: bool = False) -> int:
        """The index past the backtick that closes the span opening at `index`.
        The body, after bash's backtick un-escaping (`\\$`, `` \\` ``, `\\\\`,
        and `\\"` inside double quotes), is lexed as a `$( )` body is, so the
        closed domain holds inside it and its live names go to `names`
        (reforge pass 1 S13, S1)."""
        text = self.text
        start = index + 1
        index = start
        while index < self.n:
            if text[index] == "\\":
                index += 2
            elif text[index] == "`":
                break
            else:
                index += 1
        else:
            raise NotOrdinary("unbalanced backtick span")
        escapes = '$`\\"' if in_double else "$`\\"
        body: list[str] = []
        cursor = start
        while cursor < index:
            if text[cursor] == "\\" and cursor + 1 < index and text[cursor + 1] in escapes:
                body.append(text[cursor + 1])
                cursor += 2
            else:
                body.append(text[cursor])
                cursor += 1
        inner = "".join(body)
        # The newline ends a trailing comment before the `)` closes the body.
        nested, end = _Lexer(inner + "\n)").tokens(0, nested=True)
        if end != len(inner) + 2:
            raise NotOrdinary("unbalanced ( ) inside a backtick span")
        names.extend(name for token in nested if isinstance(token, Word) for name in token.variables)
        return index + 1

    def dollar(self, index: int, buf: list[str], subs: list, names: list[str]) -> int:
        """One `$` expansion at `index` (not `$'` or `$"`): its source text goes
        to `buf`, a live substitution to `subs`, a live name to `names`."""
        text = self.text
        after = self.continued(index + 1)
        following = text[after] if after < self.n else ""
        if following == "(":
            inner = self.continued(after + 1)
            if inner < self.n and text[inner] == "(":
                end = self.arithmetic(inner + 1, subs, names)
            else:
                # Reforge pass 1 S1: a `$NAME` inside the span is live, so the
                # nested words' names join this part's.
                nested, end = self.tokens(after + 1, nested=True)
                subs.append((index, end))
                names.extend(name for token in nested if isinstance(token, Word) for name in token.variables)
            buf.append(text[index:end])
            return end
        if following == "{":
            close = text.find("}", after + 1)
            if close < 0:
                raise NotOrdinary("unbalanced ${ } span")
            body = text[after + 1:close]
            if not body or any(char in _BRACE_FORBIDDEN for char in body):
                raise NotOrdinary("${ } outside the supported domain")
            if body[0] in "#!" and len(body) > 1:
                body = body[1:]
            length = 0
            if body[0] in _NAME_START:
                while length < len(body) and body[length] in _NAME_CHARS:
                    length += 1
                names.append(body[:length])
            buf.append(text[index:close + 1])
            return close + 1
        if following and following in _NAME_START:
            end = after
            while end < self.n and text[end] in _NAME_CHARS:
                end += 1
            names.append(text[after:end])
            buf.append(text[index:end])
            return end
        if following and following in _SPECIAL_PARAMETERS:
            buf.append(text[index:after + 1])
            return after + 1
        buf.append("$")
        return index + 1

    def arithmetic(self, index: int, subs: list, names: list[str]) -> int:
        """The index past the `))` closing the `$((` whose body starts at
        `index`. A `$(` or backtick inside is a live substitution."""
        text, depth, scratch = self.text, 0, []
        while index < self.n:
            char = text[index]
            if char == "\\":
                # A line continuation, or (reforge pass 1 S12) an escape: an
                # escaped `$(` or backtick is literal, never a substitution.
                index += 2
            elif char in "'\"":
                raise NotOrdinary("a quote inside $(( ))")
            elif char == "(":
                depth += 1
                index += 1
            elif char == ")":
                if depth:
                    depth -= 1
                    index += 1
                    continue
                close = self.continued(index + 1)
                if close < self.n and text[close] == ")":
                    return close + 1
                raise NotOrdinary("unbalanced $(( )) span")
            elif char == "`":
                end = self.backtick(index, names)
                subs.append((index, end))
                index = end
            elif char == "$":
                index = self.dollar(index, scratch, subs, names)
            else:
                index += 1
        raise NotOrdinary("unbalanced $(( )) span")


def words(command: str) -> list[Token | Word]:
    """The tokens of `command` in source order, offsets into
    `mask_heredoc_bodies(command)`. Raises `NotOrdinary` outside the closed
    domain described above this function."""
    text = mask_heredoc_bodies(command)
    try:
        tokens, _ = _Lexer(text).tokens(0, nested=False)
    except RecursionError as exc:
        raise NotOrdinary("nesting too deep") from exc
    heredocs = {t.start for t in tokens if isinstance(t, Token) and t.kind == "op" and t.text == "<<"}
    # Reforge pass 1 S3: the regex also matches the last two characters of a
    # `<<<` here-string. That match is harmless when no line follows it, so
    # `mask_heredoc_bodies` hid nothing; with a line after it, it may have.
    here_strings = {t.start + 1 for t in tokens if isinstance(t, Token) and t.kind == "op" and t.text == "<<<"}
    for match in HEREDOC_START.finditer(text):
        if match.start() in here_strings and "\n" not in text[match.end():]:
            continue
        if match.start() not in heredocs:
            raise NotOrdinary("<<WORD inside quotes or a comment")
    return tokens
