#!/usr/bin/env python3
"""PreToolUse guard for the precheck gate's own store (harmonic-forge#1291,
design alternative 8).

Receipts, refusal records, the decision log and the provenance check's
evidence index (`provenance-index/`, harmonic-forge#1293) live in
`~/.claude/state/precheck-gate/`, which the agent could otherwise write. This
hook denies any Bash/Write/Edit/MultiEdit/NotebookEdit call that names that
directory (however spelled: `precheck-gate/`, `precheck_gate/`), or that names
`gate_receipt` together with one of `record`, `write_receipt`, `_write_json`
or `spend_gate_grant` (an inline `python3 -c`, a heredoc, an
`import gate_receipt`): only a gated tool's own precheck form writes a receipt.

What is inspected (harmonic-forge#1666). For Bash (and Monitor, which Claude
Code routes through the Bash matcher) only `tool_input.command` is read; the
`description` and any other key are not. Before the word and store rules run,
the data of a command is removed only when the **whole** command matches one
of four anchored data-write shapes whose target is a plain path
(`[\\w./~-]+`) that does not name the store:

(a) `cat > T <<'W'`, `cat >> T <<'W'`, `cat <<'W' > T` or `tee [-a] T <<'W'`
    (optional `> /dev/null`), with a fully quoted delimiter (`'W'`, `"W"`,
    `\\W`; `<<` or `<<-`), the body, the first line equal to the delimiter and
    nothing after it. The body is the data: a quoted heredoc is not expanded,
    so its text cannot run.
(b) `printf`/`echo` (`-n`/`-e` only) whose every argument is single-quoted,
    then `>` or `>>` T. The quoted arguments are the data.
(c) `git commit` with flags from `-a`, `-q`, `--amend`, `--no-edit`, `-s`
    only, and one or more `-m '<single-quoted>'`. The messages are the data.
(d) `git commit` with (c)'s flags, then exactly one `-m "$(cat <<'W'`, the
    body, the first line equal to the delimiter, then `)"` and nothing after
    it. The body is the data.

Any other command, including one that adds a `;`, `&`, `|`, `$(`, backtick,
`<(`, `>(` or second `<<` outside the data, is inspected in full: an unknown
shape fails closed. A shape adds no capability beyond the Write tool, which
already writes any non-store file by path alone.

Reads are not writes: a Bash command whose whole text is a read (`cat`,
`less`, `grep`/`egrep`/`fgrep`, `jq`, `ls`, or `rg` with no `--pre`/
`--pre-glob`) passes, with no redirection, chaining or substitution. File
tools are judged by the path they write, never by their content, so editing
this hook, the gate or their tests is not denied.

The guard raises the floor and claims nothing more: like the FORCE and IMC
grant stores, the store is an audit trail, not proof against a session that
can write it. Stated residuals: a shell spelling the patterns miss (such as
`gate_"receipt"`), a write-then-run split over two calls or through the Write
tool (both pass, as before harmonic-forge#1666), and a process that edits a
tool file. A write-then-run in one call stays denied.
"""
from __future__ import annotations

import json
import re
import sys

_FILE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
_PATH_KEYS = ("file_path", "notebook_path", "path")
#: The store directory, not the hook file `precheck_gate.py`: a separator,
#: quote, blank or the end must follow the name.
_STORE_PATH = re.compile(r"precheck[-_]gate(?=/|$|[\s'\"`;)|&])", re.I)
_RECORD_CALL = re.compile(r"gate_receipt", re.I)
_RECORD_WORD = re.compile(r"\b(?:record|write_receipt|_write_json|spend_gate_grant)\b", re.I)
_READ_COMMANDS = ("cat", "less", "grep", "egrep", "fgrep", "ls", "jq", "rg")
_NOT_A_READ = re.compile(r"[;&`>]|\$\(|<\(|\btee\b|\n")
_RG_PRE = re.compile(r"(?:^|\s)--pre(?:-glob)?(?:=|\s|$)")

# harmonic-forge#1666: the four anchored data-write shapes. Each header is
# matched with fullmatch against a whole line, never searched.
_TARGET = r"""(?P<target>[\w./~-]+|"\$(?P<var>[A-Za-z_]\w*)")"""
# Operator ruling 2026-12-14 (Q4, AC1 amended): the advisory agents' mandated
# write, `out="$(mktemp "<plain path>")"` then a heredoc header whose target is
# `"$out"`. This exact first line is kept and inspected in full.
# ASCII only: Bash rejects a non-ASCII name as an assignment (post-verdict check).
# The template never starts with `-`: mktemp reads `--tmpdir`/`-p` as an option
# and writes under an inherited TMPDIR the guard cannot see (operator Q1,
# 2026-12-14, third post-verdict check).
_MKTEMP_LINE = re.compile(
    r'(?P<name>[A-Za-z_]\w*)="\$\(mktemp "(?P<target>[\w./~][\w./~-]*)"\)"', re.ASCII)
_DELIM = r"""(?:'(?P<d1>\w+)'|"(?P<d2>\w+)"|\\(?P<d3>\w+))"""
_DEV_NULL = r"(?:[ \t]+>[ \t]*/dev/null)?"
_HEREDOC_HEADERS = (
    re.compile(rf"cat[ \t]+>>?[ \t]*{_TARGET}[ \t]+<<(?P<dash>-?)[ \t]*{_DELIM}[ \t]*"),
    re.compile(rf"cat[ \t]+<<(?P<dash>-?)[ \t]*{_DELIM}[ \t]+>>?[ \t]*{_TARGET}[ \t]*"),
    re.compile(rf"tee[ \t]+(?:-a[ \t]+)?{_TARGET}{_DEV_NULL}[ \t]+<<(?P<dash>-?)[ \t]*{_DELIM}"
               rf"{_DEV_NULL}[ \t]*"),
)
_SINGLE_QUOTED = r"'[^']*'"
# Separators are blanks only: a newline outside quotes ends a shell command.
_PRINT_SHAPE = re.compile(rf"(?:printf|echo)(?:[ \t]+-(?:n|e|ne|en))*"
                          rf"(?P<args>(?:[ \t]+{_SINGLE_QUOTED})+)[ \t]*>>?[ \t]*{_TARGET}")
_QUOTED_OPTION = re.compile(r"(?:^|[ \t])'-")
_COMMIT_FLAG = r"(?:-a|-q|--amend|--no-edit|-s)"
_COMMIT_SHAPE = re.compile(
    rf"git[ \t]+commit(?P<rest>(?:[ \t]+(?:{_COMMIT_FLAG}|-m[ \t]+{_SINGLE_QUOTED}))+)")
_COMMIT_MESSAGE = re.compile(rf"-m[ \t]+{_SINGLE_QUOTED}")
_COMMIT_HEREDOC_HEADER = re.compile(
    rf"git[ \t]+commit(?:[ \t]+{_COMMIT_FLAG})*[ \t]+-m[ \t]+\"\$\(cat[ \t]+<<[ \t]*{_DELIM}[ \t]*")


def _delimiter(match: re.Match) -> str:
    return match.group("d1") or match.group("d2") or match.group("d3")


def _plain_target(match: re.Match, var: str | None = None) -> bool:
    """A literal path that names no store, or `"$NAME"` naming the variable the
    command's own mktemp first line just set; any other variable refuses."""
    if "var" in match.groupdict() and match.group("var") is not None:
        return match.group("var") == var
    return not _STORE_PATH.search(match.group("target"))


def _heredoc_tail(rest: str, delimiter: str, dash: bool) -> str | None:
    """What follows the heredoc's closing line, or None when no line closes it.

    The shell ends a top-level heredoc at the first line equal to the delimiter
    (after leading tabs for `<<-`). Inside `$(...)` bash also ends it at a line
    that only starts with the delimiter (`EOF)`, harmonic-forge#1666 preclose
    pass 1), and that rule varies by version. So any earlier line that starts
    with the delimiter, after leading blanks, refuses the shape: the guard
    never has to know where bash closes, only that it cannot close earlier."""
    lines = rest.split("\n")
    for index, line in enumerate(lines):
        if (line.lstrip("\t") if dash else line) == delimiter:
            return "\n".join(lines[index + 1:])
        if line.lstrip().startswith(delimiter):
            return None
    return None


def _strip_data(command: str) -> str:
    """`command` with its data removed when the whole command is one of the
    four data-write shapes; otherwise `command` unchanged (inspected in full)."""
    whole = command.strip(" \t\n")
    prefix, var = "", None
    first, newline, remainder = whole.partition("\n")
    mktemp = _MKTEMP_LINE.fullmatch(first) if newline else None
    if mktemp and _plain_target(mktemp):
        prefix, var = first + "\n", mktemp.group("name")
        whole = remainder.strip(" \t\n")
    header, newline, rest = whole.partition("\n")
    # A CRLF delimiter line (`EOF\r`, cross-family, preclose pass 1) starts
    # with the delimiter without equaling it, so _heredoc_tail refuses it.
    if newline:
        for pattern in _HEREDOC_HEADERS:
            match = pattern.fullmatch(header)
            # After a mktemp line only its own "$NAME" target is admitted, never
            # a literal path (post-verdict check, cross-family).
            if match and (not prefix or match.group("var") is not None) \
                    and _plain_target(match, var):
                tail = _heredoc_tail(rest, _delimiter(match), bool(match.group("dash")))
                if tail is not None and not tail.strip():
                    return prefix + header
        match = _COMMIT_HEREDOC_HEADER.fullmatch(header) if not prefix else None
        if match:
            tail = _heredoc_tail(rest, _delimiter(match), False)
            if tail is not None and tail.strip() == ')"':
                return header
    if prefix:
        return command  # the mktemp line admits only the heredoc shape (a)
    match = _PRINT_SHAPE.fullmatch(whole)
    # A quoted word that starts with `-` is still an option once bash removes
    # the quotes: `printf '-v' 'a[$(...)]'` evaluates its subscript (preclose
    # pass 2), so such a word refuses the shape.
    if match and _plain_target(match) and not _QUOTED_OPTION.search(match.group("args")):
        return whole[:match.start("args")] + whole[match.end("args"):]
    match = _COMMIT_SHAPE.fullmatch(whole)
    if match and _COMMIT_MESSAGE.search(match.group("rest")):
        # Only the matched messages, never an `-m '...'` outside the shape.
        return (whole[:match.start("rest")]
                + _COMMIT_MESSAGE.sub("-m ''", match.group("rest"))
                + whole[match.end("rest"):])
    return command


def _strings(value: object):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _read_only(command: str) -> bool:
    if _NOT_A_READ.search(command):
        return False
    for segment in (s.strip() for s in command.split("|")):
        program = segment.split(" ", 1)[0] if segment else ""
        if program not in _READ_COMMANDS:
            return False
        if program == "rg" and _RG_PRE.search(segment):
            return False
    return True


def guard(payload: dict) -> str | None:
    """The deny reason, or None."""
    tool = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input")
    if tool in _FILE_TOOLS and isinstance(tool_input, dict):
        text = "\n".join(str(tool_input.get(k) or "") for k in _PATH_KEYS)
        if _STORE_PATH.search(text):
            return _deny()
        return None
    if tool in ("Bash", "Monitor", "shell") and isinstance(tool_input, dict):
        command = str(tool_input.get("command") or "")
        if _read_only(command):
            return None
        text = _strip_data(command)
    else:
        text = "\n".join(_strings(tool_input))
    if _STORE_PATH.search(text) or (_RECORD_CALL.search(text) and _RECORD_WORD.search(text)):
        return _deny()
    return None


def _deny() -> str:
    return ("precheck store guard (harmonic-forge#1291): this call names the precheck gate's "
            "store (~/.claude/state/precheck-gate/) or writes a receipt through gate_receipt. "
            "The only writer of a receipt is the tool's own precheck form: run it. Reads "
            "(cat, less, grep, jq, ls, rg without --pre) are allowed.")


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except Exception:  # an unreadable payload decides nothing
        return 0
    if not isinstance(payload, dict):
        return 0
    try:
        reason = guard(payload)
    except Exception as exc:  # fail closed on the guard
        reason = f"precheck store guard could not inspect this call ({type(exc).__name__}); denied"
    if reason:
        import refusal_record  # at the refusal: this guard loads only the standard library
        refusal_record.emit("precheck_store_guard", payload, {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
