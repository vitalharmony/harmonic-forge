#!/usr/bin/env python3
"""PreToolUse(Bash) hook: a gate and the write it gates never share one command (R-0419,
harmonic-forge#1337).

When a check and its write run in one Bash call, the check's result prints but
nothing reads it before the write runs: PR 1322 merged red that way
(protocol-failures.jsonl 281), and a commit landed on a failed check (287).
This hook denies any one command that holds both a gate segment and a write
segment, and names both, so the session runs the gate alone, reads it, then
writes.

Matching is on argv words after `shell_parse.strip_invocation_prefix`, never a
text search, so a gate or write word inside a quoted argument (a commit
message, a comment body, a `--grep` pattern) is not a segment. Every `$(...)`
and backtick body in a word is parsed again, so `x="$(pytest -q)"; git push` is
seen. A command that does not parse is allowed: this hook adds a deny and
never fails closed (good-faith threat model; it mints, relaxes or bypasses no
R-0371 authorization).

Gate: `mise run check` / `check-full` / `test-backend` / `test-backend-unit` /
`test-backend-integration`, `gh pr checks`, `gh run view` / `gh run watch`,
`preclose_check.py --complete`, `pytest`, `ruff check` (and bare `ruff`, never
`ruff format`), `mypy`, `tsc`, `eslint`, `vitest` (directly or through `npx`,
`uvx` or `npm exec`),
`npm test` and `npm run lint|typecheck|test|build` (harmonic-forge#1366), an
`l1-post` / `l1_post.py` dry run (harmonic-forge#1362), and the budget-spending
one-shot calls `cross_family_call.sh` (any posture, any flag, `--help` included)
and `sticky_receipt.py record --xf` (harmonic-forge#1797).

The budget calls through a shell are found by word presence, not position
(harmonic-forge#1797 sticky-wicket REFORGE, then PATCH issuecomment-7565387871):
when the program is `bash`, `sh`, `dash`, `zsh`, `ksh`, `source`, `.` or `eval`,
read with shells NOT unwrapped, every later word is split crudely on whitespace
and shell metacharacters (a regex, never shlex or a parse), and a token whose
basename is `cross_family_call.sh` makes that command the gate, at its own
position; likewise `sticky_receipt.py` with the raw tokens `record` and `--xf`.
The shell's own options are never read and a `-c` string is never parsed for
this, so no `--`, `$0`, option spelling (`-oe pipefail`, `--rcfile x`) or string
that does not parse hides the call. No budget detection depends on `_script_arg`
or on a shell-unwrapping `strip_invocation_prefix`; those still add gates, never
remove one. `echo cross_family_call.sh | head` is allowed: `echo` is not a shell.
`record` and `--xf` are matched as raw tokens, never basenames. A denied budget
call is told its own split form: rerun alone with no pipe (`cross_family_call.sh`
with `--out <unique path>`), read the file, keep it (it is the preclose input).
Accepted over-denies, each spending nothing and each told the split form:
`bash -n|-D|--dump-strings <xf>`, `bash -s <xf>`, any `bash -c '…' <xf>` (plain
or bundled, whether or not the string runs `$0`), `bash -c 'grep
cross_family_call.sh f'`, `bash -c ': <xf>'`, piped into `head`/`tail` (the call
does not run), `cross_family_call.sh --help | head`, and `echo bash -c '<gate>' |
head` (`_script_arg`'s scan, which predates #1797).
Known residuals (#1797): a shell reached through a wrapper this hook does not
know (`xargs bash -c -- '<xf>'`, `find -exec`, `parallel`) is not scanned, since a
shell word is scanned only at the program position (operator ruling: no);
a gate and a write both inside one `bash -c -- '…'` string stay allowed, as on
main; and a budget call read by a shell from stdin (here-doc, here-string,
`echo … | bash`) into `head`/`tail` is allowed, the here-doc residual below
(pass-1 survivor 4, accepted); and python's `-u` is read as a value-taking
wrapper flag (it is in `_VALUE_FLAGS` for `env -u NAME`), so `python3 -u
…/sticky_receipt.py record --xf | tail` hides the script word and is allowed,
as every python-run gate is on main (`python3 -u …/preclose_check.py --complete
| tail`; round-2 survivor B, accepted: the fix changes `_program_index`, which
every gate reads, and gets its own issue).
Round 2 (sticky-wicket PATCH): a budget call anywhere before the truncator names
the deny, even after another gate (survivor A); text that does not parse, with a
shell program, a budget-script word anywhere and a pipe into `head`/`tail`, is
denied, since the raw split cuts inside a quoted `-c` string (survivor C, an
accepted over-deny); and a nested `-c` string that does not parse no longer
aborts the gate-and-write search, so the shell's raw-scan budget gate still
counts against a later write (survivor F).
Write: `mise run commit`, `git commit`, `git push`, `gh pr merge`,
`mise run restart` without `--no-git`, and a real `l1-post` / `l1_post.py` post.

Also denied, with no write at all (harmonic-forge#1368): a gate piped (`|`/`|&`)
into a pipeline that later runs `tail` or `head`, at any level, including through
`bash -c`/`eval`. The pipeline then reports `tail`'s exit code, not the gate's. There
is no `pipefail` exemption (REFORGE): a parse cannot tell whether it is on.
The deny names the split form, the gate alone redirected to a `.claude/cache/`
log and then a separate read, and says nothing in the call ran (harmonic-forge#1711).

One case of that slip runs instead of being refused (harmonic-forge#2241): in Claude
Code, one gate that only reads or tests, in one of `_LONE_GATE`'s shapes, piped straight
into a `tail` or `head` that ends the command, runs without that last step (`unpiped`).
The hook returns the shorter command and a note, and no permission decision, so
permissions judge the shorter command. Every other piped gate is refused as above. So is every one in Codex,
where running a hook's changed command is not proven. The command lint's own refusal
(its rule 5) is unchanged.
Known residuals (#2241): `block_blind_repeat.py` matches exact text, so a failed command
repeated with the pipe added runs once more; and another repo's Codex wiring that does
not pass `--codex`, run from a Claude session's shell, gets the changed command.
`tools/precheck/provenance.py` drops a call whose input a hook changed, so output of a
changed `gh run view` is not credited as evidence there; that check only logs.

An `l1-post` dry run gates every listed write, not only its own post:
`l1-post … --dry-run | tail -2 && l1-post …` let a failed dry run through,
because the pipe returns `tail`'s exit status (harmonic-forge#1362). "Dry run"
is any word that `l1_post.py`'s parser accepts as `--dry-run`, abbreviations
included (`--dr`, `--dry`, `--dry-r`).

`preclose_check.py --complete && gh pr merge` is denied on purpose: preclose is
a gate and its result is read before the merge.

Order matters: the deny fires only when a gate runs BEFORE a write in execution
order. `git push && gh pr checks 12 --watch` (push, then watch CI) is allowed.
The string argument of `bash -c` / `sh -c` / `zsh -c` and of `eval`, anywhere in
a command (after `env`, `uv run`, ...), is parsed again like a `$(...)` body.

Classification is by word presence, not position (sticky-wicket pass-2 REFORGE):
wrappers (`env`, `exec`, `sudo`, `uv run`, interpreters and their flags,
assignments, leading numbers) are skipped only to tell whether the program is
`git`, `gh` or `mise`; everything else is matched by which words it holds. A
quoted argument stays one word, so a commit message or comment body is never a
gate or write.

Known residual (operator ruling 2026-11-12, option A): a here-doc body fed to a
shell (`bash <<X ... X`) is NOT parsed, so a gate and a write inside one are not
seen.

Known residual (sticky-wicket PATCH, issuecomment-6841112555): wrapper value flags
are a fixed list (`_VALUE_FLAGS`). An unlisted value-taking wrapper flag makes its
value read as the program, so that command's gate is not seen (fails open). On
the write side it no longer lets a gh merge through: the write is held via
`merge_target` (harmonic-forge#2063).

Known residual (harmonic-forge#2063, extending harmonic-forge#1622's ruled
residual): after a gate, a command that is not a git commit/push or a mise
write task and that `gh_segment` calls unprovable is held and named `gh pr
merge`: any bounded gh word (path basenames such as `tools/gh` included, and a
git read such as `git log --grep gh`, preclose pass 1 S1) and any dynamic
command word (`"$PY" x.py`), including a second gate such as `pytest tools/gh`.
A gh word that is dynamic behind a runner, or in a git `!` alias, is not yet
seen (ruled residuals, harmonic-forge#2068).

The decision goes to stderr (harmonic-forge#1291's decision log is not on main).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Iterator, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gh_argv_adapters
import shell_parse
import refusal_record

#: How deep `$(...)` bodies are re-parsed; deeper nesting is not read.
MAX_DEPTH = 4


def _base(word: str) -> str:
    return os.path.basename(word)


#: Words that wrap the real program (sticky-wicket pass-2 REFORGE): they, any
#: `NAME=value` assignment, any flag and any bare number before the program are
#: skipped to find which program runs. Interpreters are wrappers too, so
#: `python3 -I -m pytest` is seen through.
_WRAPPERS = frozenset({"env", "exec", "sudo", "command", "nohup", "nice", "time",
                       "timeout", "uv", "run", "--", "python", "python3", "npx",
                       # harmonic-forge#1366 preclose pass 1, survivor 4
                       "uvx"})


#: Wrapper flags whose next word is their value, never the program
#: (`python3 -X dev`, `uv run --with x`, `env -C /x`, `mise -C x`).
_VALUE_FLAGS = frozenset({"-X", "-W", "--with", "--from", "--python", "-C", "--cd",
                          "-u", "--chdir",
                          # uv run's value flags (sticky-wicket PATCH, issuecomment-6841112555)
                          "--project", "--directory", "--package", "--env-file", "--extra",
                          "--group", "--index", "--default-index", "-p",
                          "--with-requirements", "--with-editable"})


def _words(argv: list[str]) -> list[str]:
    return [_base(w) for w in argv]


#: `l1_post.py` builds its parser with argparse's default `allow_abbrev`, so any
#: prefix of `--dry-run` at least this long is the dry-run flag (harmonic-forge#1362).
_DRY_RUN = "--dry-run"
_DRY_RUN_MIN = len("--dr")


def _has_dry_run(argv: list[str]) -> bool:
    """Over the RAW argv words, never their basenames: `--file /tmp/--dry-run`
    is a path, not the flag (preclose pass 1, survivor 3)."""
    return any(len(w) >= _DRY_RUN_MIN and _DRY_RUN.startswith(w) for w in argv)


def _is_l1_post(argv: list[str], program: Optional[str]) -> bool:
    """`mise run l1-post …` or `[python3] …/l1_post.py …`."""
    if program == "mise":
        return _mise_task(argv) == "l1-post"
    return program == "l1_post.py"


def _program_index(argv: list[str]) -> Optional[int]:
    """The position of the program a simple command runs, past wrappers, assignments,
    flags and numbers. Every later reader starts from this position, never from a
    word search, so a wrapper flag's value equal to the program name
    (`uvx --from ruff ruff check`) is never taken for it (harmonic-forge#1366 preclose
    pass 2, sticky-wicket PATCH issuecomment-6881508159)."""
    skip = False
    for index, word in enumerate(_words(argv)):
        if skip:
            skip = False
            continue
        if word in _VALUE_FLAGS:
            skip = True
            continue
        if (word in _WRAPPERS or word.startswith("python") or word.startswith("-")
                or word.isdigit() or ("=" in word and not word.startswith("-"))):
            continue
        return index
    return None


def _program(argv: list[str]) -> Optional[str]:
    """The program a simple command runs (`_program_index`'s word).
    Only `git`, `gh` and `mise` change how the words are read, so a wrong guess for
    any other program changes nothing: those are matched by word presence."""
    index = _program_index(argv)
    return None if index is None else _words(argv)[index]


def gate_of(argv: list[str]) -> Optional[str]:
    """The gate this simple command runs, as display text, or None. Classified by which
    words the command holds, not where they sit (sticky-wicket pass-2 REFORGE): a quoted
    argument is one word, so `git commit -m "make pytest pass"` holds no `pytest` word."""
    words = set(_words(argv))
    program = _program(argv)
    if program == "git":
        return None
    if program == "gh":
        path = _gh_path(argv)
        if path == ["pr", "checks"]:
            return "gh pr checks"
        if path in (["run", "view"], ["run", "watch"]):
            return "gh run " + path[1]
        return None
    if program == "mise":
        rest = _after_mise_exec(argv)
        if rest is not None:
            return gate_of(rest)
        task = _mise_task(argv)
        # harmonic-forge#1366: HRSE2's backend test tasks are gates too.
        if task in ("check-full", "check", "test-backend", "test-backend-unit",
                    "test-backend-integration"):
            return f"mise run {task}"
        if task == "l1-post" and _has_dry_run(argv):
            return "mise run l1-post --dry-run"
        if task == "preclose-check" and "--complete" in words:
            return "mise run preclose-check --complete"
        return None
    # The gate is the PROGRAM, never a data word (sticky-wicket PATCH,
    # issuecomment-6840890733): `echo pytest` and `pip show pytest` are not gates.
    if program in ("pytest", "py.test"):
        return "pytest"
    # harmonic-forge#1366: the standalone linters, type checkers and test runners.
    if program in ("mypy", "tsc", "eslint", "vitest"):
        return None if _asks_for_info(argv) else program
    if program == "ruff":
        path = _subcommand(argv, "ruff", _RUFF_VALUE_FLAGS, 1)
        if path == [] and _asks_for_info(argv):
            return None
        return "ruff check" if path in ([], ["check"]) else None
    if program == "npm":
        return _npm_gate(argv)
    # harmonic-forge#1797: a one-shot cross-family call spends budget and prints the
    # envelope once, so a truncated read of it is a lost gate result. Run through a
    # shell, `source`/`.` or `eval`, the call is found by word presence in the later
    # words' raw tokens, never by reading the shell's option grammar or parsing a `-c`
    # string (sticky-wicket REFORGE, then PATCH issuecomment-7565387871): the
    # over-denies that costs (`bash -n <xf>`, `bash -c '…' <xf>`) spend nothing.
    if program in _RAW_SCAN_PROGRAMS:
        return _budget_call(_raw_tokens(argv[_program_index(argv) + 1:]))
    if program in _BUDGET_SCRIPTS:
        return _budget_call(argv[_program_index(argv):])
    if program == "preclose_check.py" and "--complete" in words:
        return "preclose_check.py --complete"
    if program == "l1_post.py" and _has_dry_run(argv):
        return "l1_post.py --dry-run"
    return None


#: The budget-spending one-shot scripts (harmonic-forge#1797).
_BUDGET_SCRIPTS = frozenset({"cross_family_call.sh", "sticky_receipt.py"})


def _budget_call(words: list[str]) -> Optional[str]:
    """The budget-spending one-shot call these words hold, by presence alone: a word
    whose basename is `cross_family_call.sh`, or one whose basename is
    `sticky_receipt.py` with the RAW words `record` and `--xf` (harmonic-forge#1797
    sticky-wicket REFORGE). `record` and `--xf` are never matched by basename:
    `--comment-url=…/--xf` is a value, not the flag. No help or version exemption:
    denying `cross_family_call.sh --help | head` costs one retry, while reading
    an option value as `--help` let a real call through (accepted over-deny)."""
    names = {_base(w) for w in words}
    if "cross_family_call.sh" in names:
        return "cross_family_call.sh"
    if "sticky_receipt.py" in names and "record" in words and "--xf" in words:
        return "sticky_receipt.py record --xf"
    return None


#: Programs whose later words are scanned as raw tokens for a budget call: the
#: shells, `source`/`.` (which run a script in the current shell) and `eval`
#: (sticky-wicket PATCH issuecomment-7565387871, change 1).
_RAW_SCAN_PROGRAMS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "source", ".", "eval"})

#: The crude raw-word split: whitespace and shell metacharacters. Never shlex and
#: never a parse, so no `--`, `$0`, quoting or syntax error hides a token.
_RAW_TOKEN_SPLIT = re.compile(r"[\s;&|()<>`\"'=]+")


def _raw_tokens(words: list[str]) -> list[str]:
    """Every word split on whitespace and shell metacharacters, empties dropped."""
    return [token for word in words for token in _RAW_TOKEN_SPLIT.split(word) if token]


def _raw_budget_gate(argv: list[str]) -> Optional[str]:
    """The budget call a shell, `source`/`.` or `eval` command holds in any later raw
    word, read from the argv with shells NOT unwrapped, so a `-c` string, `--`, `$0`
    or a string that does not parse never hides it (sticky-wicket PATCH
    issuecomment-7565387871, change 1). Never reads `_script_arg` or a
    shell-unwrapping `strip_invocation_prefix`."""
    outer = shell_parse.strip_invocation_prefix(argv, unwrap_shells=False)
    if _program(outer) not in _RAW_SCAN_PROGRAMS:
        return None
    return gate_of(outer)


#: ruff's global flags that take a value, so `ruff --config r.toml check` reads
#: `check` as the subcommand (harmonic-forge#1366 preclose pass 1, survivor 2).
_RUFF_VALUE_FLAGS = frozenset({"--config", "--cache-dir", "--target-version", "--extend",
                               "--line-length", "--output-format", "--stdin-filename"})

#: npm's flags that take a value, so `npm --prefix test run dev` never reads `test`
#: as the subcommand (harmonic-forge#1366 preclose pass 1, survivors 1 and 3).
_NPM_VALUE_FLAGS = frozenset({"--prefix", "-C", "--workspace", "-w", "--userconfig",
                              "--cache", "--loglevel", "--registry", "--package"})

#: `npm run <script>` scripts that are gates (harmonic-forge#1366).
_NPM_GATE_SCRIPTS = ("lint", "typecheck", "test", "build")
_NPM_TEST = ("test", "t", "tst")
_NPM_RUN = ("run", "run-script", "rum", "urn")
_NPM_EXEC = ("exec", "x")


def _npm_gate(argv: list[str]) -> Optional[str]:
    """`npm test`, `npm run|run-script <lint|typecheck|test|build>`, or a gate run
    through `npm exec`/`npm x`. The subcommand and the script are read by position past
    npm's value flags (`_subcommand`), never as any word in argv: `npm run --silent lint`
    is the lint gate and `npm --prefix test run dev` is not `npm test`
    (harmonic-forge#1366 preclose pass 1, sticky-wicket PATCH issuecomment-6881340964)."""
    found = _subcommand_at(argv, "npm", _NPM_VALUE_FLAGS, 2)
    if not found:
        return None
    path = [word for _, word in found]
    if path[0] in _NPM_TEST:
        return "npm test"
    if path[0] in _NPM_RUN:
        script = path[1] if len(path) == 2 else None
        return f"npm run {script}" if script in _NPM_GATE_SCRIPTS else None
    if path[0] in _NPM_EXEC:
        # The wrapped command starts after the exec word's own position, past npm's
        # value flags (`npm exec --workspace w eslint`), never at a word search.
        rest = _past_flags(argv[found[0][0] + 1:], _NPM_VALUE_FLAGS)
        return gate_of(rest) if _program(rest) in ("mypy", "tsc", "eslint", "vitest",
                                                   "ruff", "pytest") else None
    return None


#: Flags that print help or a version and run nothing: a call made only of flags
#: that includes one is not a gate (harmonic-forge#1366 preclose pass 2, survivor 3).
_INFO_FLAGS = frozenset({"-h", "--help", "-V", "--version"})


def _asks_for_info(argv: list[str]) -> bool:
    index = _program_index(argv)
    # Raw words, never basenames: `eslint src/--help` names a path, not the flag
    # (harmonic-forge#1366 post-verdict check).
    return index is not None and any(w in _INFO_FLAGS for w in argv[index + 1:])


def _past_flags(argv: list[str], value_flags: frozenset[str]) -> list[str]:
    """`argv` from its first word that is not a flag, a flag's value or `--`."""
    skip = False
    for index, word in enumerate(_words(argv)):
        if skip:
            skip = False
            continue
        if word in value_flags:
            skip = True
            continue
        if word.startswith("-"):
            continue
        return argv[index:]
    return []


#: Global flags that take a value, skipped when reading a program's subcommand path.
_GH_VALUE_FLAGS = frozenset({"-R", "--repo", "--hostname"})
_GIT_VALUE_FLAGS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace",
                              "--config-env", "--super-prefix"})


def _subcommand(argv: list[str], program: str, value_flags: frozenset[str],
                count: int) -> list[str]:
    """The first `count` non-flag words after `program`, skipping each value flag's
    value. A data word later in argv (`git log --grep push`) is never the subcommand
    (sticky-wicket PATCHes, issuecomment-6840890733 and issuecomment-6841112555)."""
    return [word for _, word in _subcommand_at(argv, program, value_flags, count)]


def _subcommand_at(argv: list[str], program: str, value_flags: frozenset[str],
                   count: int) -> list[tuple[int, str]]:
    """`_subcommand` with each word's position. Reading starts at `_program_index`,
    and returns nothing unless the program there is `program`."""
    start = _program_index(argv)
    words = _words(argv)
    if start is None or words[start] != program:
        return []
    found: list[tuple[int, str]] = []
    skip = False
    for index in range(start + 1, len(words)):
        word = words[index]
        if skip:
            skip = False
            continue
        if word in value_flags:
            skip = True
            continue
        if word.startswith("-"):
            continue
        found.append((index, word))
        if len(found) == count:
            break
    return found


def _gh_path(argv: list[str]) -> list[str]:
    """`gh pr view 12 --json checks` is `["pr", "view"]`."""
    return _subcommand(argv, "gh", _GH_VALUE_FLAGS, 2)


def _mise_task(argv: list[str]) -> Optional[str]:
    """The task `mise run <task>` / `mise r <task>` runs, or None."""
    path = _subcommand(argv, "mise", _VALUE_FLAGS, 2)
    return path[1] if len(path) == 2 and path[0] in ("run", "r") else None


def _after_mise_exec(argv: list[str]) -> Optional[list[str]]:
    """The command `mise exec`/`mise x` runs (the words after `--`, else after the
    verb), or None when this is not a mise exec."""
    words = _words(argv)
    start = _program_index(argv)
    if start is None or words[start] != "mise":
        return None
    skip = False
    for index in range(start + 1, len(words)):
        word = words[index]
        if skip:
            skip = False
            continue
        if word in _VALUE_FLAGS:
            skip = True
            continue
        if word.startswith("-"):
            continue
        if word not in ("exec", "x"):
            return None
        rest = argv[index + 1:]
        return rest[rest.index("--") + 1:] if "--" in rest else rest
    return None


def write_of(argv: list[str]) -> Optional[str]:
    """The gated write this simple command runs, as display text, or None. Classified
    by word presence after the program (any git or mise global flag in between)."""
    if argv[:2] == _OPAQUE_ENV:
        return _OPAQUE_LABEL
    words = set(_words(argv))
    program = _program(argv)
    if program == "git":
        verb = _subcommand(argv, "git", _GIT_VALUE_FLAGS, 1)
        if verb and verb[0] in ("commit", "push"):
            return f"git {verb[0]}"
    if program == "mise":
        # As gate_of does (preclose pass 2, survivor 5): `mise exec -- <cmd>` runs <cmd>.
        rest = _after_mise_exec(argv)
        if rest is not None:
            return write_of(rest)
        task = _mise_task(argv)
        if task == "commit":
            return "mise run commit"
        if task == "restart" and "--no-git" not in words:
            return "mise run restart"
    # harmonic-forge#1622: the merge kind comes from gh_argv_adapters, so a REST
    # `PUT …/merge`, and any call it cannot prove is not a merge, is a write.
    # harmonic-forge#2063: asked of every program, after git's and mise's own write
    # checks return, so gh behind a runner this hook does not know (`setsid`,
    # `xargs`, `sudo -g staff`), or behind an unlisted flag value that reads as git
    # or mise (`sudo -g git`, preclose pass 1 S1), is held; no gh word gets None.
    try:
        target = gh_argv_adapters.merge_target(argv)
    except Exception:  # fail closed: an unloadable flag table is a write
        return "gh pr merge"
    if target is not None:
        return "gh pr merge"
    if _is_l1_post(argv, program) and not _has_dry_run(argv):
        return "mise run l1-post" if program == "mise" else "l1_post.py"
    return None


#: Shells whose `-c` string argument is a command line.
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
#: Words that run a script string: a command whose program is one of these is the
#: script's runner and is not classified again (harmonic-forge#2070).
_SCRIPT_RUNNERS = _SHELLS | {"eval"}


def _script_arg(argv: list[str]) -> Optional[list[str]]:
    """The command strings a shell `-c` (or combined `-lc`, `-ec`, `+c`…) or `eval`
    may run, each to be parsed ON ITS OWN, or None.

    For a shell this is an over-approximation, like #1797's: after the first short
    cluster holding `c` (`-` or `+`; bash runs the string for either), every later word
    is a candidate. bash runs the first operand after its options, and a value option
    (`-co pipefail`, `--rcfile -c -c S`) or `--` would otherwise be read as the script
    (harmonic-forge#2073). The shell's option grammar is never modeled, so a positional
    parameter after the script is read as a command too (an accepted over-deny). The
    candidates are never joined: joined, a later word closed a here-doc or unbalanced a
    quote in the script and hid its write (preclose pass 1 survivor 1)."""
    for start, word in enumerate(argv):
        head = _base(word)
        if head == "eval":
            return [" ".join(argv[start + 1:])] if argv[start + 1:] else None
        if head in _SHELLS:
            for index in range(start + 1, len(argv)):
                flag = argv[index]
                if flag[:1] in ("-", "+") and not flag.startswith("--") and "c" in flag[1:]:
                    return argv[index + 1:] or None
            return None
    return None


#: The argv `_argvs` yields for an `env` whose options it cannot read
#: (harmonic-forge#2073); `write_of` reads it as a write.
_OPAQUE_ENV = ["env", "--opaque-options"]
#: `write_of`'s label for it; `decide` gives it its own message.
_OPAQUE_LABEL = "env (opaque options)"
#: env options that take no separate value: every other option fails closed.
_ENV_NO_VALUE = frozenset({"-i", "-0", "-v", "-", "--ignore-environment", "--null", "--debug"})


def _env_unread(argv: list[str]) -> bool:
    """True when any word named `env`, wherever it sits, is followed by an option
    outside the no-value set (harmonic-forge#2073). `strip_invocation_prefix` skips a
    separate option value only for `-u`, so `env -C /tmp git push` leaves `/tmp` as the
    program and hides the write.

    Word presence, not position: deciding which `env` runs needs a grammar of the
    wrappers before it, and two preclose passes found gaps in one. An `env` that is
    only data is read too (ruled residual RR2). A digit word may be a redirect's
    descriptor (`env 2>/dev/null -S …`), so it never ends the options."""
    reading = skip = False
    for word in argv:
        if skip:
            if word.isdigit():  # a redirect's descriptor or the value: unknown
                return True
            skip = False
        elif _base(word) == "env":
            reading = True
        elif not reading or word.isdigit():
            continue
        elif word == "--" or not word.startswith("-"):
            reading = False
        elif word in ("-u", "--unset"):
            skip = True
        elif word not in _ENV_NO_VALUE and not word.startswith(("--unset=", "-u")):
            return True
    return False


def _argvs(command: str, depth: int = 0) -> Iterator[list[str]]:
    """Every simple command of `command`, in execution order: a word's `$(...)` bodies
    run before the command holding them, and a `-c`/`eval` string runs where that
    command does. A command with a `-c`/`eval` script is not classified again as a
    whole (its unwrapped words would count the string's write after its gate), but
    its raw-scan budget gate is yielded where it runs: `bash <xf> --out -c y && git
    push` holds a `-c` that is the script's own argument (harmonic-forge#1797
    sticky-wicket PATCH issuecomment-7565387871, change 2). That yield is the shell
    argv with shells NOT unwrapped, which `write_of` never reads as a write.

    A `-c`/`eval` word that is an argument rather than the command's program does not
    hide the command itself (harmonic-forge#2070): `git commit -m x -m eval -m ok`
    yields its own argv (shells not unwrapped) as well as the words read as a script.
    The own argv is yielded AFTER its script, because the script runs where the
    command does; reordering would change which gate precedes which write, and the
    accepted over-deny `git commit -m x -m eval -m "mise run check"` pins the order.
    When the first runner word is an `eval` (an option value: `env -u eval bash -c
    "git push"`), `_script_arg` stops there, so the first shell word after it is read
    as well, before the eval's joined script; no other suffix is re-read, since a
    re-read reorders gates and writes and multiplies the work (sticky-wicket PATCH).
    """
    for item in shell_parse.simple_commands(command):
        if not isinstance(item, shell_parse.SimpleCommand):
            continue
        if depth < MAX_DEPTH:
            for word in item.argv:
                for body in shell_parse.substitution_bodies(word):
                    yield from _argvs(body, depth + 1)
        # After the command's own substitutions, which run first, and before its
        # script, so `env -C /r bash -c 'pytest -q'` alone stays allowed.
        if _env_unread(item.argv):
            yield list(_OPAQUE_ENV)
        if depth < MAX_DEPTH:
            scripts = _script_arg(item.argv)
            if scripts is not None:
                # An `eval` that is an option's value (`env -u eval bash -c "git push"`)
                # stops `_script_arg` before the real shell: the first shell word after
                # it is read too, BEFORE the eval's joined script, because that shell is
                # what runs. Only one read: a later `eval`'s rest is already inside the
                # joined script, and words after a `-c` string never run (harmonic-forge#2070
                # sticky-wicket PATCH, issuecomment-7931879392).
                runner = next(i for i, w in enumerate(item.argv) if _base(w) in _SCRIPT_RUNNERS)
                if _base(item.argv[runner]) == "eval":
                    shell = next((i for i in range(runner + 1, len(item.argv))
                                  if _base(item.argv[i]) in _SHELLS), None)
                    if shell is not None:
                        scripts = (_script_arg(item.argv[shell:]) or []) + scripts
                # A nested string that does not parse no longer aborts `find()`: the
                # raw-scan budget gate below is still recorded against a later write
                # (sticky-wicket PATCH round 2, survivor F; deny-only).
                for script in scripts:
                    try:
                        yield from _argvs(script, depth + 1)
                    except (ValueError, shell_parse.NotOrdinary):
                        pass
                own = shell_parse.strip_invocation_prefix(item.argv, unwrap_shells=False)
                if _raw_budget_gate(item.argv):
                    yield own
                elif own and _base(own[0]) not in _SCRIPT_RUNNERS:
                    yield own
                continue
        yield shell_parse.strip_invocation_prefix(item.argv)
        # `bash --command S <xf>` has no `_script_arg`, but its unwrap still drops the
        # shell: the raw-scan gate is yielded on its own (change 1).
        if _raw_budget_gate(item.argv):
            yield shell_parse.strip_invocation_prefix(item.argv, unwrap_shells=False)


def find(command: str) -> tuple[Optional[str], Optional[str]]:
    """(gate, write): the first gate, and the first write that runs AFTER a gate, in
    execution order. A write that runs before every gate is not this slip. Raises on a
    parse failure of `command` itself; a nested `-c` string that does not parse is
    skipped (survivor F)."""
    gate = write = None
    for argv in _argvs(command):
        # A named write replaces the opaque label, so the deny names the real one.
        if gate and write in (None, _OPAQUE_LABEL):
            write = write_of(argv) or write
        gate = gate or gate_of(argv)
    return gate, write


#: Pipe separators: a `|`/`|&` run of simple commands is one pipeline.
_PIPES = frozenset({"|", "|&"})
#: Programs that keep only part of a gate's output, and whose exit status the
#: pipeline reports in place of the gate's (harmonic-forge#1368).
_TRUNCATORS = frozenset({"tail", "head"})


def _events(command: str, depth: int = 0) -> list[tuple[str, str]]:
    """The command flattened into one ordered stream of ("gate", name), ("pipe", "") and
    ("trunc", "") events, `$(...)`/backtick bodies (read from the raw text) and
    `-c`/`eval` scripts inserted where they run, down to MAX_DEPTH. Raises on a parse
    failure of `command` itself; a nested body that does not parse is read as a raw-text
    match instead (harmonic-forge#1368 second REFORGE, issuecomment-6884035774)."""
    stream: list[tuple[str, str]] = []
    if depth < MAX_DEPTH:
        for body in shell_parse.substitution_bodies(command):
            stream += _events_or_raw(body, depth + 1)
    for item in shell_parse.simple_commands(command):
        if not isinstance(item, shell_parse.SimpleCommand):
            continue
        for script in (_script_arg(item.argv) or []) if depth < MAX_DEPTH else []:
            stream += _events_or_raw(script, depth + 1)
        argv = shell_parse.strip_invocation_prefix(item.argv)
        # A pipe may be recorded only on the reader's side (`{ pytest; } | tail`:
        # the braces are dropped, so the gate's own sep_after is `;`).
        if item.sep_before in _PIPES:
            stream.append(("pipe", ""))
        # The raw-scan budget gate runs at this command's own position (change 1).
        gate = gate_of(argv) or _raw_budget_gate(item.argv)
        if gate:
            stream.append(("gate", gate))
        if _program(argv) in _TRUNCATORS:
            stream.append(("trunc", ""))
        if item.sep_after in _PIPES:
            stream.append(("pipe", ""))
    return stream


def _events_or_raw(command: str, depth: int) -> list[tuple[str, str]]:
    try:
        return _events(command, depth)
    except (ValueError, shell_parse.NotOrdinary):
        gate = _raw_masked(command)
        return [("gate", gate), ("pipe", ""), ("trunc", "")] if gate else []


#: Raw-text fallback for text that does not parse. It has no gate list of its own: the
#: text is split crudely into segments and words, and each segment goes through the
#: parser's own `strip_invocation_prefix` and `gate_of`, so the two paths agree by
#: construction (final-reforge pass 2, sticky-wicket PATCH issuecomment-6885466922).
#: A gate, then a `|`, then a word-bounded `tail`/`head` later denies. It fails closed.
_RAW_SEP = re.compile(r"\$\(|[;&|()\n`]")
_RAW_TAIL = re.compile(r"\|&?[\s\S]*\b(?:tail|head)\b")
#: Grouping and compound-command words the parser drops before argv[0].
_RAW_LEADERS = frozenset({"{", "}", "!", "if", "then", "else", "elif", "while", "until",
                          "do", "time"})


def _raw_segments(command: str) -> Iterator[tuple[list[str], int]]:
    """(words, end offset) per separator-delimited segment; never raises."""
    start = 0
    for sep in [*_RAW_SEP.finditer(command), None]:
        end = sep.start() if sep else len(command)
        words = [w for w in (w.strip("'\"") for w in command[start:end].split()) if w]
        while words and words[0] in _RAW_LEADERS:
            words = words[1:]
        yield words, end
        start = sep.end() if sep else end


def _raw_gate_of(words: list[str]) -> Optional[str]:
    gate = gate_of(shell_parse.strip_invocation_prefix(words))
    if gate:
        return gate
    # A budget call is read from the segment's words with shells NOT unwrapped, as
    # the parsed path does (sticky-wicket PATCH issuecomment-7565387871, change 3):
    # `bash -lc 'exec "$0"' <xf>` unwraps to a `$0` program.
    gate = _raw_budget_gate(words)
    if gate:
        return gate
    # The script of `bash -c '...'`/`eval ...` runs where it sits.
    for i, word in enumerate(words[:-1]):
        if word in ("-c", "eval"):
            gate = gate_of(shell_parse.strip_invocation_prefix(words[i + 1:]))
            if gate:
                return gate
    return None


def _raw_masked(command: str) -> Optional[str]:
    first: Optional[str] = None
    for words, end in _raw_segments(command):
        gate = _raw_gate_of(words) if words else None
        if not gate or not _RAW_TAIL.search(command, end):
            if gate and first is None:
                break
            continue
        if gate in _BUDGET_SPLIT:
            # Survivor A on the raw path: a budget call names the deny.
            return gate
        first = first or gate
    return first or _raw_shell_budget(command)


def _raw_shell_budget(command: str) -> Optional[str]:
    """Survivor C (sticky-wicket PATCH round 2, deny-only): `_raw_segments` splits at
    separators inside a quoted `-c` string, so `bash -c 'cd /w; exec "$0"' <xf>` never
    holds the shell and the call in one segment. When any segment's program (shells
    NOT unwrapped) is a raw-scan program, the call is a raw token anywhere in the text
    and a pipe into `tail`/`head` follows, the budget call is the gate. Runs only on
    text that does not parse. Accepted over-deny: such text with a shell program and a
    budget-script word anywhere, piped into `head`/`tail`."""
    if not _RAW_TAIL.search(command):
        return None
    budget = _budget_call(_raw_tokens([command]))
    if budget is None:
        return None
    for words, _ in _raw_segments(command):
        outer = shell_parse.strip_invocation_prefix(words, unwrap_shells=False) if words else []
        if _program(outer) in _RAW_SCAN_PROGRAMS:
            return budget
    return None


def masked_gate(command: str) -> Optional[str]:
    """The first gate in this command when a `|`/`|&` and then a `tail`/`head` follow it
    anywhere later, or None (harmonic-forge#1368, second REFORGE
    issuecomment-6884035774). Order only: the hook does not prove that this `tail` reads
    this gate's output, so a line break, a group, an if/while/case body or a `-c` script
    between them changes nothing. There is no `pipefail` exemption. A command that does
    not parse is decided by `_raw_masked`, failing closed. Accepted over-denies: a gate
    that never runs, and a gate followed later by an unrelated pipe into `tail`."""
    try:
        stream = _events(command)
    except (ValueError, shell_parse.NotOrdinary):
        return _raw_masked(command)
    gate: Optional[str] = None
    # A budget call seen before the truncator names the deny, even when another gate
    # came first: its split form keeps the envelope (sticky-wicket PATCH round 2,
    # survivor A). This changes only which deny message is shown.
    budget: Optional[str] = None
    piped = False
    for kind, name in stream:
        if kind == "gate":
            gate = gate or name
            if budget is None and name in _BUDGET_SPLIT:
                budget = name
        elif kind == "pipe" and gate:
            piped = True
        elif kind == "trunc" and piped:
            return budget or gate
    return None


#: A budget call's own split form (harmonic-forge#1797 pass-1 survivor 2): its
#: envelope is the preclose input, so it is never sent to the shared gate log, never
#: merged with stderr and never deleted. Each uses the script's own output flag.
_BUDGET_SPLIT = {
    "cross_family_call.sh": (
        "Split it: rerun `cross_family_call.sh` alone, with no pipe, adding `--out "
        "<unique path>` (a new file for this one call, never a path another call "
        "writes), then read that file in a separate call. Keep the file: it is the "
        "envelope preclose reads."),
    "sticky_receipt.py record --xf": (
        "Split it: rerun `sticky_receipt.py record --xf` alone, without the pipe. It "
        "writes the call's envelope to its own fresh `--out` file, so read its output "
        "in a separate call."),
}


def decide(command: str, cwd: Optional[str] = None) -> Optional[str]:
    """The deny reason, or None to allow. `cwd` is the session's working
    directory (the PreToolUse payload's), used to name the split form's log by
    an absolute path (harmonic-forge#1711 pass-2 sticky-wicket PATCH)."""
    try:
        gate, write = find(command)
    except (ValueError, shell_parse.NotOrdinary):
        gate = write = None
    # Never inside find's try: a parse error there must not discard a masked gate;
    # masked_gate decides unparseable text by its raw-text fallback.
    masked = masked_gate(command)
    if gate and write == _OPAQUE_LABEL:
        return (f"Blocked (R-0419, harmonic-forge#2073): this one command runs the gate "
                f"`{gate}` and then holds the word `env` followed by an option this hook "
                f"does not read (`-C`, `-S`, a joined or shortened form), so it cannot rule "
                f"out a write that would run before anyone reads the gate's result. Run "
                f"`{gate}` alone, read its result, then run the rest in a separate call.")
    if gate and write:
        return (f"Blocked (R-0419, harmonic-forge#1337): this one command runs the gate "
                f"`{gate}` and the write `{write}` it gates, so the write would run before "
                f"anyone reads the gate's result. Run `{gate}` alone, read its result, "
                f"then run `{write}` in a separate call.")
    if masked in _BUDGET_SPLIT:
        return (f"Blocked (R-0419, harmonic-forge#1797): `{masked}` is piped into "
                f"`tail`/`head`. It spends budget and prints its result envelope once, so "
                f"a cut read loses the envelope and the pipeline reports `tail`'s exit "
                f"code, not the call's. Nothing in this call ran. "
                + _BUDGET_SPLIT[masked])
    if masked:
        slug = re.sub(r"[^a-z0-9]+", "-", masked.lower()).strip("-")
        # Absolute, from the session's cwd: a relative path would resolve after the
        # denied command's own `cd` (pass-2 survivor), so mkdir, the redirect and rm
        # all name the one file wherever the command runs.
        cache = os.path.join(cwd or os.getcwd(), ".claude", "cache")
        log = shlex.quote(os.path.join(cache, f"{slug}.log"))
        return (f"Blocked (R-0419, harmonic-forge#1368): `{masked}` is piped into "
                f"`tail`/`head`, so the command reports `tail`'s exit code, not the "
                f"gate's, and the cut output can hide the failing step. Nothing in this "
                f"call ran, including any file it would have written. Split it: run "
                f"`mkdir -p {shlex.quote(cache)}`, then the denied gate command exactly as "
                f"you wrote it, minus the pipe, with `> {log} 2>&1` appended, alone, so the "
                f"exit code is the gate's. Then read that log in a separate call, and delete "
                f"it (`rm {log}`) before any commit or preclose step.")
    return None


#: One plain word: no expansion, operator, escape, comment or `!` outside quotes, and no
#: expansion or escape inside double ones.
_PLAIN = r"""(?:[\w./:=@%+,~*?\[\]-]|'[^'\n]*'|"[^"$`\\\n]*")+"""
#: The only commands that run without their pipe (harmonic-forge#2241): an optional
#: `cd <word> &&`, optional `NAME=value` words and `timeout <n>`, then one gate that only
#: reads or tests, its plain words, and `2>&1` or `2>/dev/null`. The mise gate takes no
#: words, since `:::` adds a task. With one gate and no other operator, the shell reports
#: the gate's own exit status.
_LONE_GATE = re.compile(
    rf"(?:cd[ \t]+{_PLAIN}[ \t]*&&[ \t]*)?"
    rf"(?:[A-Za-z_][A-Za-z0-9_]*=(?:{_PLAIN})?[ \t]+)*(?:timeout[ \t]+[0-9]+[smhd]?[ \t]+)?"
    rf"(?:(?P<check>mise[ \t]+run[ \t]+check)"
    rf"|(?:(?:[\w.~/-]*/)?(?:python[\d.]*[ \t]+-m[ \t]+)?(?P<pytest>pytest)"
    rf"|(?P<other>gh[ \t]+pr[ \t]+checks|gh[ \t]+run[ \t]+view|npm[ \t]+test|ruff[ \t]+check|eslint))"
    rf"(?:[ \t]+{_PLAIN})*?)"
    rf"(?:[ \t]+2>(?:&1|/dev/null))?")
#: A pipe into `tail`/`head` with at most one line or byte count, ending the command.
_FINAL_CUT = re.compile(r"\|&?[ \t]*(?:tail|head)(?:[ \t]+(?:-[0-9]+|-[nc][ \t]*\+?[0-9]+))?\s*$")


def unpiped(command: str, cwd: Optional[str] = None) -> Optional[tuple[str, str]]:
    """(the command without its final `tail`/`head`, the gate), or None to refuse as
    before (harmonic-forge#2241). It accepts one closed set of shapes, `_LONE_GATE`, and
    lists no exclusions: text it does not match in full keeps the refusal. So does a
    command this hook refuses for more than that gate's pipe: an argument can read as a
    budget call or as a script that writes."""
    cut = _FINAL_CUT.search(command)
    shorter = command[:cut.start()].rstrip(" \t") if cut else ""
    lone = _LONE_GATE.fullmatch(shorter)
    if lone is None:
        return None
    gate = " ".join((lone["check"] or lone["pytest"] or lone["other"]).split())
    if masked_gate(command) != gate or decide(shorter, cwd) is not None:
        return None
    return shorter, gate


def _claude_code() -> bool:
    """True only in a Claude Code session: a Codex one keeps the refusal."""
    return (os.environ.get("CLAUDECODE") == "1" and "--codex" not in sys.argv[1:]
            and os.environ.get("LANE_AGENT") != "codex")


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        print(json.dumps({}))
        return
    if data.get("tool_name") != "Bash":
        print(json.dumps({}))
        return
    command = (data.get("tool_input") or {}).get("command", "") or ""
    # The cwd fallback stays inside decide's deny branch: evaluated here, it ran
    # on every call and a deleted working directory crashed an allowed command
    # (post-verdict survivor, D106).
    reason = decide(command, cwd=data.get("cwd"))
    if reason is None:
        print(json.dumps({}))
        return
    shorter = unpiped(command, data.get("cwd")) if _claude_code() else None
    if shorter:
        refusal_record.emit("block_gate_and_write_same_command", data, {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "updatedInput": {**data["tool_input"], "command": shorter[0]},
                "additionalContext": (
                    f"Ran `{shorter[1]}` without the final `tail`/`head`, so its exit code and "
                    f"full output are kept (R-0425). Leave the pipe out next time."),
            },
        })
        return
    print(f"block_gate_and_write_same_command: deny: {reason}", file=sys.stderr)
    refusal_record.emit("block_gate_and_write_same_command", data, {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
        "systemMessage": reason,
    })


if __name__ == "__main__":
    main()
