#!/usr/bin/env python3
"""The command lint (harmonic-forge#1292): the precheck design's first layer.

Seven rules over one Bash command string, read with the repo's own shell
parser (`tools/hooks/shell_parse.py`, operator ruling Q11(a)), never with
regular expressions on the raw text:

1. a write, `rm` or `mv` target built from a variable that is neither
   assigned earlier in the same string nor in the environment, or a relative
   write target after a directory change that cannot be resolved (the retired
   unresolved-cwd guard of `block_lane1_status_claims.py`, kept in meaning);
2. a `while`/`until`/`for` loop that sleeps, with no `timeout` (the retired
   `block_unbounded_poll.py`, plus `for`, harmonic-forge#1289 ruling 2);
3. backticks or `$()` inside a double-quoted or unquoted argument of a
   `git commit` or of a call at `external-publish` or above;
4. a multi-line `git commit -m`;
5. a registered tool's call at `shared-state` or above piped into `tail`/`head`;
6. two or more state-changing steps chained in one string (`&&`, `;`, `||`,
   a newline; a pipe is one step);
7. a `timeout` below the mode's expected duration (`duration_s` in
   `tools/registry/effects.toml`; `timeout 0` disables the limit and is never
   below it).

Destructive shapes refuse at any effect level (decision 1): rule 1, rule 2,
rule 3's `git commit` form and rule 4 (`DESTRUCTIVE`; `git commit` has no
outside family, operator ruling Q13). Every other rule refuses only when the
string's level is `shared-state` or above.

Parse failure is allowed and logged, never refused (decision 5), and is
scoped per lexer: a lexer that raises skips only the rules built on it.
`shell_parse.command_segments` carries rules 1 and 2;
`shell_parse.simple_commands` carries the level and rules 3 to 7; the
quote-preserving `shlex` pass (posix=False) carries rule 3 alone. Any other
fault in rules 3 to 7 (an effect registry that fails validation) skips them
the same way, keeps rules 1 and 2, and logs a `lint-error` row naming it.

`refuses(command, cwd, env_names)` is the replay harness's layer function (no
log, no store). `decide(payload)` is the PreToolUse hook's entry
(`tools/hooks/precheck_lint.py`): it adds the session's env names to the
harness's fixed list and logs each refusal and parse failure to
`<precheck store>/lint.jsonl` as a `decision_row` row, never command text.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shlex
import sys
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
FORGE_ROOT = HERE.parents[1]
for _extra in (HERE, FORGE_ROOT / "tools" / "hooks", FORGE_ROOT / "tools" / "registry"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

import block_lane1_status_claims as guard  # noqa: E402
import decision_row  # noqa: E402
import deny_advisory_subagent_gh_writes as gh_hook  # noqa: E402
import effects  # noqa: E402
import gate  # noqa: E402
import gate_receipt as receipts  # noqa: E402
import shell_parse  # noqa: E402

PREFIX = "precheck lint (harmonic-forge#1292) rule {n}: "
RULES = {1: "rule1-write-target", 2: "rule2-unbounded-poll", 3: "rule3-publish-substitution",
         4: "rule4-multiline-commit", 5: "rule5-truncated-output", 6: "rule6-chained-steps",
         7: "rule7-short-timeout"}
#: Decision 1's closed list: these refuse at any effect level.
DESTRUCTIVE = ("rule1-write-target", "rule2-unbounded-poll", "rule3-commit-substitution",
               "rule4-multiline-commit")
#: The level at and above which the other rules refuse.
FLOOR = effects.RANK["shared-state"]
PUBLISH = effects.RANK["external-publish"]
LOG_NAME = "lint.jsonl"


class ParseFailure(Exception):
    """A lexer could not read the string; `rules` names the rules it skips."""


# --------------------------------------------------------------------------
# The registry and the level of a call.

def _registry() -> dict:
    """The effect registry lint reads (tests patch this)."""
    return receipts.registry()


def _tool_for(token: str, registry: dict) -> dict | None:
    """The registered tool a program word names (aliases resolved), whatever
    its modes: `gate._tool_for_program`'s match without its precheck filter."""
    home = str(Path.home())
    text = os.path.expanduser(token.replace("${HOME}", home).replace("$HOME", home))
    name = Path(text).name
    for tool in registry["tools"]:
        path = tool["path"]
        if text == path or text.endswith("/" + path) or (
                not path.endswith(".py") and "/" not in text and name == Path(path).name):
            try:
                return effects.find_tool(registry, path)
            except KeyError:
                return None
    return None


def _registered(argv: list[str], registry: dict) -> tuple[dict, list[str]] | None:
    """(tool, the tool's own argv) for a mise task, a python script or a direct
    call, as `gate._mise_call`/`gate._direct_call` find them."""
    if len(argv) >= 3 and Path(argv[0]).name == "mise" and argv[1] in ("run", "r"):
        task, rest = argv[2], argv[3:]
        if rest[:1] == ["--"]:
            rest = rest[1:]
        for tool in registry["tools"]:
            for entry in tool.get("mise_tasks", []):
                if entry["task"] == task:
                    return effects.find_tool(registry, tool["path"]), [*entry["prefix"], *rest]
        return None
    if gate.PYTHONS.match(Path(argv[0]).name):
        index = 1
        while index < len(argv) and argv[index].startswith("-"):
            index += 1
        if index < len(argv):
            tool = _tool_for(argv[index], registry)
            if tool is not None:
                return tool, argv[index + 1:]
    tool = _tool_for(argv[0], registry)
    return (tool, argv[1:]) if tool is not None else None


class Call(NamedTuple):
    klass: str
    #: The registered tool, or None for an outside or unknown program.
    tool: dict | None
    #: `gate_receipt.classify`'s (mode, real), when a precheck mode applies.
    found: tuple[dict, bool] | None


def _outside_programs(registry: dict) -> set[str]:
    return {p for entry in registry["outside"] for p in entry["programs"]}


def classify(argv: list[str], depth: int = 0) -> Call:
    """The class of one normalized simple command."""
    if not argv:
        return Call("read", None, None)
    registry = _registry()
    program = Path(argv[0]).name
    if program in gate.SHELLS and len(argv) > 2 and argv[1] in ("-c", "-lc", "--command") and depth < 3:
        return Call(string_level(argv[2], depth + 1), None, None)
    hit = _registered(argv, registry)
    if hit is not None:
        tool, targv = hit
        found = receipts.classify(tool, targv)
        if found is not None:
            mode, real = found
            if real:
                return Call(mode["class"], tool, found)
            precheck = next(m for m in tool["modes"] if m["name"] == mode["precheck"])
            return Call(precheck["class"], tool, found)
        return Call(effects.resolve_mode(registry, tool["path"], targv)["class"], tool, None)
    # Only a leading family, gh-alias or shell-escape program reaches
    # classify_outside: behind any other program it ranks a path basename
    # (`ls tools/gh`) as a family (Load-Bearing Assumption 14).
    name = effects._program_name(argv[0])
    if (name in _outside_programs(registry) or name in effects.GH_ALIASES
            or name in gh_hook._SHELL_ESCAPE_COMMANDS):
        outside = effects.classify_outside(argv, registry)
        return Call(outside.klass if outside is not None else "read", None, None)
    return Call("read", None, None)


def normalized(item: shell_parse.SimpleCommand) -> list[str]:
    """`gate._calls_in`'s reading: descriptor words dropped, then `_normalize`."""
    drop = set(item.fd_candidates)
    return gate._normalize([w for i, w in enumerate(item.argv) if i not in drop])


def _simple(command: str) -> list[shell_parse.SimpleCommand]:
    try:
        items = shell_parse.simple_commands(command)
    except (ValueError, shell_parse.NotOrdinary) as exc:
        raise ParseFailure(3, 4, 5, 6, 7) from exc
    return [item for item in items if isinstance(item, shell_parse.SimpleCommand)]


def string_level(command: str, depth: int = 0) -> str:
    """The highest class over the string's simple commands (`read` when none)."""
    top = "read"
    for item in _simple(command):
        klass = classify(normalized(item), depth).klass
        if effects.RANK[klass] > effects.RANK[top]:
            top = klass
    return top


# --------------------------------------------------------------------------
# Rule 1: write targets.

_VARIABLE = re.compile(r"\$(?:\{(?P<b>[A-Za-z_][A-Za-z0-9_]*)(?P<op>:?[-=?+])?|(?P<n>[A-Za-z_][A-Za-z0-9_]*))")
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\+?=")
_DECLARERS = ("export", "local", "declare", "readonly", "typeset")
_LEADERS = frozenset(guard.COMPOUND_KEYWORDS | {"while", "until", "if", "{", "}"})


def _assigned_names(segment: list[str]) -> set[str]:
    """The names one segment assigns: `NAME=…` words before the program,
    `export|local|declare|readonly|typeset NAME[=…]`, `for NAME in`, `read NAME`."""
    tokens = list(segment)
    while tokens and tokens[0] in _LEADERS:
        tokens = tokens[1:]
    names: set[str] = set()
    index = 0
    while index < len(tokens) and (match := _ASSIGN.match(tokens[index])):
        names.add(match.group(1))
        index += 1
    rest = tokens[index:]
    if not rest:
        return names
    head = rest[0]
    if head in _DECLARERS:
        for word in rest[1:]:
            if word.startswith("-"):
                continue
            match = _ASSIGN.match(word)
            if match:
                names.add(match.group(1))
            elif _NAME.match(word):
                names.add(word)
    elif head == "for" and len(rest) > 1 and _NAME.match(rest[1]):
        names.add(rest[1])
    elif head == "read":
        skip = False
        for word in rest[1:]:
            if skip:
                skip = False
            elif word in ("-p", "-d", "-n", "-N", "-t", "-u", "-a", "-i"):
                skip = True
            elif not word.startswith("-") and _NAME.match(word):
                names.add(word)
    return names


def unresolved_name(target: str, assigned: set[str], env_names) -> str | None:
    """The first `$NAME`/`${NAME}` in a write target that is neither assigned
    earlier in the string nor in `env_names`. A `${NAME:-…}` default resolves."""
    for match in _VARIABLE.finditer(target):
        name = match.group("b") or match.group("n")
        if match.group("op"):
            continue
        if name not in assigned and name not in env_names:
            return name
    return None


def _rm_operands(segment: list[str]) -> list[str]:
    tokens = shell_parse.strip_invocation_prefix(list(segment))
    if not tokens or Path(tokens[0]).name != "rm":
        return []
    out, options = [], True
    for token in tokens[1:]:
        if options and token == "--":
            options = False
        elif options and token.startswith("-"):
            continue
        elif not guard.ignorable_write_target(token):
            out.append(token)
    return out


def _is_relative(target: str) -> bool:
    try:
        return not Path(target).expanduser().is_absolute()
    except (OSError, ValueError, RuntimeError):
        return True


def _relative_after_unresolved(targets: list[str]) -> str | None:
    for target in targets:
        if not guard.ignorable_write_target(target) and _is_relative(target):
            return target
    return None


def _unresolved_cd_reason(target: str, variable: str | None) -> str:
    """The retired harmonic-forge#529 denial's text, kept in meaning."""
    named = f"The variable `${variable}` could not be resolved. " if variable else ""
    return (named + "this command changes directory to somewhere the lint cannot resolve "
            "statically (a variable, a bare `cd`/`pushd`, or a nested `bash -c`), and then "
            f"writes to the RELATIVE path {target!r} (harmonic-forge#529). Where that lands "
            "depends on the unresolved directory, so no guard can tell whether it is a protected "
            "checkout, and guessing would fail open. The rule that failed: after a directory "
            "change that cannot be followed, a write target must be absolute, and `$name/...` "
            "does not count even when `name` is assigned in this command. Pass an absolute path "
            "for the write target, spelled out literally.")


def rule1(segments: list[list[str]], command: str, env_names) -> str | None:
    """The retired unresolved-cwd guard's directory tracking (`decision()` in
    `block_lane1_status_claims.py`), plus the variable-target check."""
    allowed = guard.allowlisted_variable_cd(command)
    if allowed is not None and (len(segments) != len(allowed.segments)
                                or segments[allowed.cd_index][:1] != ["cd"]):
        allowed = None
    cwd_unresolved = False
    variable: str | None = None
    assigned: set[str] = set()
    for position, segment in enumerate(segments):
        assigned |= _assigned_names(segment)
        if allowed is not None and position == allowed.cd_index:
            continue
        change = guard.directory_change(segment)
        if change is not None:
            target, resolvable = change
            if not resolvable or target is None:
                cwd_unresolved = True
                variable = variable or guard.unresolved_variable(segment)
                continue
            try:
                Path(target).expanduser()
            except RuntimeError:
                cwd_unresolved = True
            continue
        nested = guard.nested_shell_script(segment)
        if nested is not None and guard.NESTED_DIR_CHANGE.search(nested):
            cwd_unresolved = True
            hit = _relative_after_unresolved(guard.nested_shell_write_targets(nested))
            if hit is not None:
                return _unresolved_cd_reason(hit, None)
        targets = (guard.bash_write_targets(segment)
                   + [t for _construct, t in guard.interpreter_write_targets(segment, command)]
                   + _rm_operands(segment))
        if cwd_unresolved:
            hit = _relative_after_unresolved(targets)
            if hit is not None:
                return _unresolved_cd_reason(hit, variable)
        for target in targets:
            name = unresolved_name(target, assigned, env_names)
            if name is not None:
                return (f"the write target {target!r} is built from `${name}`, which is not assigned "
                        "earlier in this command and is not set in the environment, so it may "
                        "expand to an empty or unintended path. Spell the target as an absolute "
                        "literal path, or assign the variable in the same command first.")
    return None


# --------------------------------------------------------------------------
# Rule 2: an unbounded poll (ported from block_unbounded_poll.py).

LOOP_WORDS = ("until", "while", "for")
SHELLS = ("bash", "sh", "zsh", "dash")
LEADERS = ("do", "then", "else", "elif", "{", "!", "command", "exec")


def _is_sleep(tokens: list[str]) -> bool:
    return bool(tokens) and Path(tokens[0]).name == "sleep"


def _shell_payload_polls(tokens: list[str]) -> bool:
    """`<shell> [flags] -c [flags] 'payload'`: once a short-option cluster holds
    `c`, the first non-flag argument after it is the payload, as bash reads it."""
    seen_c = False
    for token in tokens[1:]:
        if token == "--":
            continue
        if token.startswith("-") and not token.startswith("--"):
            seen_c = seen_c or "c" in token[1:]
            continue
        if token.startswith("--"):
            continue
        if not seen_c:
            return False
        try:
            return unbounded_poll(shell_parse.command_segments(token))
        except ValueError:
            return False
    return False


def unbounded_poll(segments: list[list[str]]) -> bool:
    """Whether the segments hold a sleeping loop with no timeout. A segment led
    by `timeout <N>` around a shell payload is bounded: its first word is
    `timeout`, never a shell, so the payload is not read."""
    loop = sleeps = False
    for tokens in segments:
        while tokens and tokens[0] in LEADERS:
            tokens = tokens[1:]
        if not tokens:
            continue
        if tokens[0] in LOOP_WORDS:
            loop = True
            sleeps = sleeps or _is_sleep(tokens[1:])
        elif _is_sleep(tokens):
            sleeps = True
        elif Path(tokens[0]).name in SHELLS and _shell_payload_polls(tokens):
            return True
    return loop and sleeps


# --------------------------------------------------------------------------
# Rule 3: substitution in a double-quoted or unquoted argument (the quote-preserving pass).

_RULE3_PUNCTUATION = ";&|()<>\n"
_REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>", "<", "<<", "<<<", "<&", ">&", "<>"})
#: A backslash pair whose escaped character bash reads literally in double
#: quotes (`\"`, `\\`, `` \` ``, `\$`); the posix=False lexer honors no escape.
_ESCAPED = re.compile(r"\\(.)", re.DOTALL)
#: A flag glued to its quoted value, `--body="…"` or `--body='…'`: the
#: posix=False lexer opens a quote only at the start of a word.
_GLUED_FLAG = re.compile(r"(?<=\s)(-{1,2}[A-Za-z][A-Za-z0-9_-]*=)([\"'])")


def rule3_tokens(command: str) -> list[str]:
    """The raw words and operators of `command`, quotes kept (posix=False).

    Preclose pass 1 S4/S5: each escaped `"`, `\\`, `` ` `` or `$` becomes a
    plain `_` first, so an escaped quote neither closes the argument nor hides
    a substitution after it, and `--flag="…"` (or `--flag='…'`) is read as
    `--flag=` then the quoted value."""
    text = _ESCAPED.sub(lambda m: "_" if m.group(1) in '"\\`$' else m.group(0),
                        shell_parse.mask_heredoc_bodies(command))
    lexer = shlex.shlex(_GLUED_FLAG.sub(r"\1 \2", text), posix=False,
                        punctuation_chars=_RULE3_PUNCTUATION)
    lexer.whitespace_split = True
    lexer.whitespace = lexer.whitespace.replace("\n", "")
    lexer.commenters = ""
    return list(lexer)


def _dequote(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        return token[1:-1]
    return token


def rule3_segments(tokens: list[str]) -> list[list[str]]:
    """Each segment's raw words, split at separators and groups. A redirect
    operator and its target word are dropped.

    The lexer splits an unquoted `$(` into a word ending in `$` and a `(`
    (harmonic-forge#1292 Q7): that word is closed as `$()` so rule 3 sees the
    substitution, and the body becomes its own segment, as a group does."""
    segments: list[list[str]] = [[]]
    skip_target = False
    for token in tokens:
        if token and all(char in _RULE3_PUNCTUATION for char in token):
            if (token.startswith("(") and not token.startswith("((") and segments[-1]
                    and segments[-1][-1].endswith("$")
                    and not segments[-1][-1].startswith(("'", '"'))):
                segments[-1][-1] += "()"
            for op in shell_parse._split_operators(token):
                if op in _REDIRECTS:
                    skip_target = True
                elif segments[-1]:
                    segments.append([])
            continue
        if skip_target:
            skip_target = False
            continue
        segments[-1].append(token)
    return [segment for segment in segments if segment]


def git_subcommand(argv: list[str]) -> tuple[str, int] | None:
    """(subcommand, its index) of a `git` call: the first non-option word
    after `git`, skipping `-C <v>`, `-c <v>`, `--git-dir`, `--work-tree`."""
    if not argv or Path(argv[0]).name != "git":
        return None
    index = 1
    while index < len(argv):
        token = argv[index]
        if token in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
            index += 2
        elif token.startswith("-"):
            index += 1
        else:
            return token, index
    return None


def _is_commit(argv: list[str]) -> bool:
    found = git_subcommand(argv)
    return found is not None and found[0] == "commit"


def _unquoted_substitution(token: str) -> bool:
    """A backtick or `$(` in a word that is not quoted (harmonic-forge#1292 Q7).
    An escaped one was made `_` by `rule3_tokens`; a single-quoted word is literal."""
    return not token.startswith(("'", '"')) and ("`" in token or "$(" in token)


def rule3(tokens: list[str]) -> tuple[str, str] | None:
    """(form, reason) for a double-quoted or unquoted substitution in a commit
    or a publish call."""
    for raw in rule3_segments(tokens):
        quoted = False
        for token in raw:
            if token.startswith('"') and shell_parse.substitution_bodies(token):
                quoted = True
            elif _unquoted_substitution(token):
                quoted = True
        if not quoted:
            continue
        argv = gate._normalize([_dequote(t) for t in raw if t not in shell_parse.RESERVED_WORDS])
        if _is_commit(argv):
            return "rule3-commit-substitution", (
                "this `git commit` has a backtick or `$( )` in an argument that is not single-quoted, which "
                "bash runs and substitutes into the message. Write the message to a file and use "
                "`git commit -F <file>`.")
        if effects.RANK[classify(argv).klass] >= PUBLISH:
            return "rule3-publish-substitution", (
                "this publish call has a backtick or `$( )` in an argument that is not single-quoted, which "
                "bash runs and substitutes into what is published. Write the text to a file and pass "
                "it with `--body-file`/`--file`.")
    return None


# --------------------------------------------------------------------------
# Rules 4 to 7: over shell_parse.simple_commands.

def commit_message(argv: list[str]) -> str | None:
    """A multi-line `-m`/`--message` value of a `git commit` (separate or
    glued), or None."""
    found = git_subcommand(argv)
    if found is None or found[0] != "commit":
        return None
    args = argv[found[1] + 1:]
    values: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token in ("-m", "--message"):
            if index + 1 < len(args):
                values.append(args[index + 1])
            index += 2
            continue
        if token.startswith("--message="):
            values.append(token.split("=", 1)[1])
        elif token.startswith("-") and not token.startswith("--") and "m" in token[1:]:
            at = token.index("m", 1)
            if not any(c in "FCct" for c in token[1:at]):
                if at + 1 < len(token):
                    values.append(token[at + 1:])
                elif index + 1 < len(args):
                    values.append(args[index + 1])
                    index += 1
        index += 1
    return next((v for v in values if "\n" in v), None)


_DURATION = re.compile(r"^(\d+(?:\.\d*)?|\.\d+)([smhd]?)$")
_UNIT = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def timeout_seconds(raw: list[str]) -> float | None:
    """The DURATION of a leading `timeout [opts] DURATION`, in seconds, or
    None when the command does not start with `timeout`. Raises ValueError on
    a DURATION GNU would not read."""
    index = 0
    while index < len(raw) and _ASSIGN.match(raw[index]):
        index += 1
    if index >= len(raw) or Path(raw[index]).name != "timeout":
        return None
    index += 1
    while index < len(raw) and raw[index].startswith("-") and raw[index] != "-":
        option = raw[index]
        index += 1
        if option == "--":
            break
        if timeout_option_takes_value(option):
            index += 1
    if index >= len(raw):
        raise ValueError("timeout without a duration")
    match = _DURATION.match(raw[index])
    if match is None:
        raise ValueError("unreadable timeout duration")
    return float(match.group(1)) * _UNIT[match.group(2)]


def timeout_option_takes_value(option: str) -> bool:
    """`-k`/`-s`/`--kill-after`/`--signal` consume the next word; the glued
    forms (`-k5`, `--kill-after=5`) and the flags take none."""
    return option in ("-k", "-s", "--kill-after", "--signal")


class Step(NamedTuple):
    item: shell_parse.SimpleCommand
    argv: list[str]
    call: Call


def _steps(command: str) -> list[Step]:
    return [Step(item, argv, classify(argv)) for item in _simple(command) for argv in [normalized(item)]]


def _writes_file(item: shell_parse.SimpleCommand) -> bool:
    for op, target in item.redirects:
        if op in ("<", "<<", "<<<", "<&") or target is None:
            continue
        if not target.startswith("/dev/"):
            return True
    return False


def rule4(steps: list[Step]) -> str | None:
    for step in steps:
        if commit_message(step.argv) is not None:
            return ("this `git commit -m` message is multi-line. Write it to a file and use "
                    "`git commit -F <file>`.")
    return None


def rule5(steps: list[Step]) -> str | None:
    for index, step in enumerate(steps[:-1]):
        if step.call.tool is None or effects.RANK[step.call.klass] < FLOOR:
            continue
        if step.item.sep_after not in ("|", "|&"):
            continue
        following = steps[index + 1].argv
        if following and Path(following[0]).name in TRUNCATING_READERS:
            return (f"{step.call.tool['path']} is a {step.call.klass} call piped into "
                    f"`{Path(following[0]).name}`, so its exit code is lost and the cut output can "
                    "hide the failure. Run it alone and redirect its output to a file, then read the file.")
    return None


TRUNCATING_READERS = ("tail", "head")


def chained_state_changes(steps: list[Step]) -> int:
    """State-changing steps joined by `&&`, `;`, `||`, `&` or a newline; a
    pipeline is one step, which changes state when any member does."""
    count, pipeline_changes = 0, False
    for step in steps:
        pipeline_changes = pipeline_changes or (effects.RANK[step.call.klass] > effects.RANK["read"]
                                                or _writes_file(step.item))
        if step.item.sep_after in ("|", "|&"):
            continue
        count += pipeline_changes
        pipeline_changes = False
    return count


def rule6(steps: list[Step]) -> str | None:
    if chained_state_changes(steps) >= 2:
        return ("this command chains two or more state-changing steps, so a failure part-way "
                "leaves the work half done and the output hard to attribute. Run one call per step.")
    return None


def rule7(steps: list[Step]) -> tuple[str | None, bool]:
    """(reason, parse_failed)."""
    failed = False
    for step in steps:
        try:
            seconds = timeout_seconds(step.item.argv)
        except ValueError:
            failed = True
            continue
        if seconds is None or seconds == 0 or step.call.found is None:
            continue
        mode, real = step.call.found
        expected = mode.get("duration_s")
        if real and expected and seconds < expected:
            return (f"`timeout {seconds:g}` is below the {expected} s expected duration of "
                    f"{step.call.tool['path']} mode `{mode['name']}`, so the run is killed before "
                    f"it can finish. Use `timeout <N>` with N >= {expected}, or no timeout."), failed
    return None, failed


# --------------------------------------------------------------------------
# The entry points.

class Verdict(NamedTuple):
    #: (rule number, form, reason) of the first rule that refused, or None.
    refusal: tuple[int, str, str] | None
    #: The rule numbers a parse failure skipped, in order.
    skipped: tuple[int, ...]
    #: The error that skipped rules 3 to 7 when it was not a parse failure (a
    #: registry that fails validation, any fault in `classify`), or None.
    error: str | None = None


def evaluate(command: str, cwd: str | None, env_names) -> Verdict:
    """Every rule over `command`; the first refusal by rule number, and the
    rules a parse failure skipped. Any other fault reading rules 3 to 7
    (preclose pass 1 S3) skips them the same way and keeps rules 1 and 2."""
    env_names = frozenset(env_names or ())
    found: list[tuple[int, str, str]] = []
    skipped: list[int] = []
    error: str | None = None
    try:
        segments = shell_parse.command_segments(shell_parse.mask_heredoc_bodies(command))
    except ValueError:
        segments = None
        skipped += [1, 2]
    if segments is not None:
        reason = rule1(segments, command, env_names)
        if reason:
            found.append((1, "rule1-write-target", reason))
        if unbounded_poll(segments):
            found.append((2, "rule2-unbounded-poll", (
                "a polling loop (`until`/`while`/`for` with `sleep`) with no `timeout` can spin "
                "forever if what it waits for never happens (harmonic-forge#948). Wrap it, e.g. "
                "`timeout 1800 bash -c 'until ...; do sleep 10; done'`, or run the command in the "
                "background and rely on its completion notice.")))
    try:
        steps = _steps(command)
        level = max((effects.RANK[s.call.klass] for s in steps), default=0)
    except ParseFailure as exc:
        steps, level = None, 0
        skipped += list(exc.args)
    except Exception as exc:  # noqa: BLE001 - logged, never raised past rules 1 and 2
        steps, level = None, 0
        skipped += [3, 4, 5, 6, 7]
        # The class names the fault; a registry error's message describes
        # effects.toml, never the command, so only it is kept.
        error = type(exc).__name__ + (f": {exc}" if isinstance(exc, effects.RegistryError) else "")
    if steps is not None:
        try:
            hit = rule3(rule3_tokens(command))
        except (ValueError, ParseFailure):
            hit = None
            skipped.append(3)
        except Exception as exc:  # noqa: BLE001 - rule 3's classify, as above
            hit = None
            skipped.append(3)
            error = type(exc).__name__
        if hit is not None:
            found.append((3, hit[0], hit[1]))
        reason = rule4(steps)
        if reason:
            found.append((4, RULES[4], reason))
        if level >= FLOOR:
            reason = rule5(steps)
            if reason:
                found.append((5, RULES[5], reason))
            reason = rule6(steps)
            if reason:
                found.append((6, RULES[6], reason))
            reason, failed = rule7(steps)
            if failed:
                skipped.append(7)
            if reason:
                found.append((7, RULES[7], reason))
    for number, form, reason in sorted(found):
        if form in DESTRUCTIVE or level >= FLOOR:
            return Verdict((number, form, PREFIX.format(n=number) + reason), tuple(sorted(set(skipped))),
                           error)
    return Verdict(None, tuple(sorted(set(skipped))), error)


def refuses(command: str, cwd: str | None, env_names) -> str | None:
    """The replay harness's layer function: no log, no store."""
    refusal = evaluate(command, cwd, env_names).refusal
    return refusal[2] if refusal else None


def log(outcome: str, rule: str, command: str, sid: str, tuid: str | None,
        reason: str | None = None) -> None:
    """One `lint.jsonl` row: the outcome, the rule, the command's sha256 and the
    hashed session and tool-use id, and the fault's name for `lint-error`.
    Never command text."""
    fp = hashlib.sha256(command.encode("utf-8", "surrogatepass")).hexdigest()
    with contextlib.suppress(Exception):
        decision_row.append(receipts.store_dir() / LOG_NAME,
                            decision_row.row(outcome, tool=rule, fp=fp, sid=sid, tuid=tuid, reason=reason))


def decide(payload: dict) -> str | None:
    """The PreToolUse hook entry: Bash only; the deny reason, or None."""
    if not isinstance(payload, dict) or payload.get("tool_name") not in ("Bash", None):
        return None
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not command.strip():
        return None
    from replay_harness import HARNESS_ENV_NAMES  # noqa: PLC0415 - the one copy (harmonic-forge#1292 step 5)
    cwd = str(payload.get("cwd") or os.getcwd())
    env_names = frozenset(os.environ) | HARNESS_ENV_NAMES
    sid = str(payload.get("session_id") or "").strip() or receipts.NO_SESSION
    tuid = payload.get("tool_use_id")
    tuid = tuid if isinstance(tuid, str) and tuid else None
    verdict = evaluate(command, cwd, env_names)
    if verdict.skipped:
        log("lint-error" if verdict.error else "lint-parse-failure",
            ",".join(f"rule{n}" for n in verdict.skipped), command, sid, tuid, verdict.error)
    if verdict.refusal is None:
        return None
    log("lint-refused", verdict.refusal[1], command, sid, tuid)
    return verdict.refusal[2]
