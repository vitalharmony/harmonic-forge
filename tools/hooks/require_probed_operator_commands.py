#!/usr/bin/env python3
"""Stop hook: a command handed to the operator was probed this turn (harmonic-forge#1151).

Lane 1 kept handing the operator commands it never ran in any form: a script
given as a bare path that is not executable, and a recovery step that the
tool it named would have refused. Two memories and a rule already said
"probe every command first"; neither held. This makes the probe mechanical.

Epoch-2 reforge (operator-approved 2026-10-22): two earlier designs tried to
rebuild shell meaning from text (which strings are commands, which probe is
"the same"), and every pass found a new gap. This one does not interpret
shell at all.

- **The block is required.** Any final text containing "YOUR NEXT ACTIONS"
  carries exactly one well-formed fenced block whose info string is
  `operator-commands`, opened with 4 or more backticks (so an inner ``` cannot
  close it). `# none` is a valid body. Outside it only the directive checks
  below read the text.
- **One command per line.** A line shlex cannot parse, or one holding `|`,
  `||`, `;`, `&`, a redirect, `$(` or a backtick, is refused. `&&` is
  allowed: a whole-string exit 0 under `&&` means every part succeeded.
- **A probe is the line itself.** A line is probed only when a Bash call this
  turn, not errored and not run in the background, has a command string
  equal to the line after trimming, or to the line plus ` --help` or
  ` --dry-run` (only on a line without `&&`).
- **Runnable (AC2).** A line whose first token, after `os.path.expanduser`,
  is a file with no execute bit is refused whatever was probed.
- **Directive lines (harmonic-forge#1639, #1651).** A FORCE, PARK, SCAN, UI,
  BATCH (with or without IMC) or lane-trigger (Plan, Implement, Fix, Spec,
  AE, close) line in the `operator-commands` block needs no probe when, as
  written (unstripped), it passes `shape_problem`, is one `&&` part, and the
  prompt hook's own parse accepts it (`directive_problem`, below: the
  authorizers' dry runs, or the trigger regex). Any other such line is a
  shell line like any other; its refusal says it goes in its own
  `operator-directive` block and quotes the prompt hook's refusal.
- **A FORCE line needs its probe (harmonic-forge#1974).** A FORCE line the
  prompt hook accepts, in either block kind and in a question turn too, is
  handed over only when a foreground Bash call this turn, not errored, names
  `preclose_check`/`preclose-check` with `--force-probe` and printed
  `preclose-check: force-probe: <repo>#<N> <mode>: ... would accept the forced
  call ...` for the line's own repo, number and mode (`force_probe_problem`).
  Modes `plain`, `reforge`, `cluster` and `rebase` need one; `route`, `gate`
  and `ci-outage` release no preclose refusal and need none. The probe's
  printed line is the receipt: no state file, and the shell text is never
  parsed. A rebase probe that printed "no FORCE line needed" carries no
  "would accept" line and does not count. A truncated scan does not refuse.
  The same check reads a FORCE line written outside both blocks: a bare line,
  a line in any fence, or an inline code span (harmonic-forge#1449). There
  only, a reason that is wholly a `<...>` placeholder is a grammar example and
  is skipped. An indented line is not read: the prompt hook refuses it. A
  fence's own indentation (a fence under a list item) is not the line's.
- **No prompting `!` line (harmonic-forge#1904).** A line starting with `!`
  runs in the session's shell with no TTY. It is refused, before the probe
  check and on a question turn too, when any `&&` part's first word past
  `VAR=value` tokens has a basename in `PROMPTERS` (`sudo`, `passwd`, `su`,
  `read`). Wrappers (`env sudo`, `doas`) are accepted misses.

**Repeated BATCH keys (harmonic-forge#1904).** In the final text, fenced or
bare, every line starting with `BATCH`, and every inline code span (CommonMark:
a run of n backticks closed by a run of exactly n, on one line, outside a
fenced block) whose content starts with `BATCH`, is refused when an issue key
appears more than once, counting the keys before and after `IMC` together.
Span keys come from the span content only. The same check runs on every
`operator-directive` body. The refusal names the corrected line (keys before
`IMC` deduplicated, minus the IMC keys, then `IMC` and its keys). It runs
before the early returns, so a turn without YOUR NEXT ACTIONS is checked. A
`BATCH` token mid-sentence outside a code span, and a span crossing lines, are
not scanned.

**Directive blocks (harmonic-forge#1639, sticky-wicket REFORGE, operator D71).**
A FORCE, PARK, SCAN, UI, BATCH (with or without IMC, harmonic-forge#1651) or
lane-trigger line is typed into the prompt, never run in a shell, so it goes
in its own fenced block whose info string is
`operator-directive`: opened at column 0 with four or more backticks, the
bare info string, exactly one body line (counted with `str.splitlines()`)
starting at column 0, and a closing fence at column 0. Any number of these
blocks may appear, one directive each. Every line that declares the block
(`^[ \t]*`{3,}[ \t]*operator-directive`, at any indent or backtick count)
must open a well-formed one, or the stop is blocked. The body is validated by
running the prompt hook's own authorizers (`expand_lane_shorthand.authorize_
force/park/scan/ui`) with `dry_run=True`, plus the BATCH-line entry
(`_batch_line`: `authorize_batch` and `authorize_imc` with `dry_run=True`,
their own receipts relayed, every IMC key recordable), the body as the prompt, the Stop payload's `session_id` and this
process's `LANE`: exactly one of them must answer, and its answer must be a
would-grant. The authorizers are called directly, never the prompt hook's
`main()`, so nothing is fetched, posted or recorded; the IMC dry run stops
before its label read, so a key whose issue lacks `tooling-exception` passes
here and is refused by the prompt hook when typed. A body no authorizer
answers must be a lane trigger as the prompt hook's own trigger regex
(`_ATTRIB_TRIGGER_RE`) parses it: one of Plan, Implement, Fix, Spec, AE or
close (`Blueprint` refused by name), the trigger's whitespace, a key
`repos.key_match` accepts, written nonzero with no leading zero, and
nothing after it (`trigger_problem`). These blocks
are validated in every main-thread assistant text record of the turn
(`turn_texts`, not only the last), with or without YOUR NEXT ACTIONS, and in
a question turn too. An error while checking them, `SystemExit` included,
refuses the block; only `KeyboardInterrupt` propagates.

Which records are read (post-verdict fixes, harmonic-forge#1639): directive
blocks are read from `turn_texts`: every main-thread text record of this
turn, walked back within `scan_turn`'s byte bound, skipping subagent
(`isSidechain`) records and stopping at the turn's start, so a previous
turn's directive is never re-read. Residual: a text record beyond the byte
bound is not read. The `operator-commands` block is read from this turn's
final main-thread text, `turn_texts`' last record (harmonic-forge#1418
sticky-wicket PATCH), not from the cross-turn `turn_question.
last_assistant_text`: its probes cover only this turn, so a turn with no text
of its own, or a no-op tick ending at `·`, has no commands block to check and
never re-reads the previous turn's probed one. This clears #1639's accepted
textless-turn residual (one false "no Bash call this turn" block).

Accepted residuals: the dry run binds the handing session's `session_id`,
`LANE` and `CLAUDE_CODE_ENTRYPOINT`, and state as it is when the turn ends.
A directive meant for a different session (a no-lane session handing over a
FORCE, PARK or UI line) is refused here although that session could use it,
and so is a FORCE line handed over before its preclose receipt exists. State
that changes after the hand-off (a new head pushed) is refused by the
authorizer at prompt time, which writes nothing.

**The final text comes from the Stop payload (harmonic-forge#1983).** The
transcript file is written asynchronously and can lag the Stop event: on
2026-12-17 the final record was not yet on disk, `turn_texts` returned an
earlier text, and a doubled key passed. `turn_texts_with_final` appends the
payload's `last_assistant_message` when it differs from the transcript's last
text record (an equal one is not appended twice), and reads it with no
`transcript_path` too.

The hook nudges at most once per turn, except for a repeated BATCH key: a
`stop_hook_active` stop (one that follows any Stop hook's block) runs only
`repeat_problems` on the final text and blocks on a repeat. Stop feedback is
an `isMeta` user record that starts no new turn, so an earlier refused text is
still in the turn; reading it would refuse every corrected text. When no
transcript file exists at `transcript_path` (or none is given), the "never
probed" finding is withheld, but a FORCE line is refused as unprobed (no probe
can be seen). A file that exists but cannot be read is scanned as empty. Claude Code overrides a ninth consecutive Stop block, so a doubled key is refused for up to
eight continuations, after which the turn ends with it. A turn that ends at a
genuine question (shared `turn_question`) or a truncated transcript scan
withholds only the "never probed" finding; every other check still runs.

An unexpected error still allows the stop, and is logged with its traceback to
`~/.claude/state/hook-errors/require_probed_operator_commands.log`
(`HOOK_ERROR_LOG_DIR` overrides the directory) through stdlib `logging`.

Documented limit: a relative path whose meaning changed through an earlier `cd`
is out of scope.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import TYPE_CHECKING

sys.path.insert(0, str(Path(__file__).resolve().parent))

import operator_queue  # noqa: E402
import tier_model_stop_backstop as backstop  # noqa: E402
from tier_model_stop_backstop import scan_turn  # noqa: E402
from turn_question import asks_a_question  # noqa: E402

if TYPE_CHECKING:
    from expand_lane_shorthand import DryRun

PROBE_SUFFIXES = (" --help", " --dry-run")
_ACTIONS_RE = re.compile(r"YOUR NEXT ACTIONS", re.I)
_BLOCK_RE = re.compile(r"^[ \t]*(?P<fence>`{4,})[ \t]*operator-commands[ \t]*\n"
                       r"(?P<body>.*?)^[ \t]*(?P=fence)`*[ \t]*$", re.M | re.S)
#: A fence line declaring the block, at any backtick count; never inline code.
_DECLARED_RE = re.compile(r"^[ \t]*`{3,}[ \t]*operator-commands[ \t]*$", re.M)
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

#: harmonic-forge#1639: any line declaring a directive block, at any indent,
#: backtick count or info-string tail. Each must open a well-formed block.
_DIRECTIVE_DECLARED_RE = re.compile(r"^[ \t]*`{3,}[ \t]*operator-directive")
#: The one well-formed opener: column 0, four or more backticks, the bare info string.
_DIRECTIVE_OPEN_RE = re.compile(r"^(?P<fence>`{4,})operator-directive[ \t]*$")
DIRECTIVE_KINDS = ("FORCE, PARK, SCAN, UI, BATCH (with or without IMC) or a lane trigger "
                   "(`Plan`, `Implement`, `Fix`, `Spec`, `AE` or `close` + `<KEY>`)")
#: harmonic-forge#1651: the operator->lane trigger vocabulary (rules/lane-shorthand.md
#: "Operator -> lane triggers"), spelled as the operator types it.
TRIGGER_WORDS = ("Plan", "Implement", "Fix", "Spec", "AE", "close")
_DIRECTIVE_WORDS = ("force", "park", "scan", "ui", "batch", "imc",
                    *(w.lower() for w in TRIGGER_WORDS))
#: harmonic-forge#1651 epoch-2 sticky-wicket: a directive word as the leading
#: word in any case, punctuation after it included (`BATCH: F1639`), but not a
#: word followed by whitespace or the end of the line, never by punctuation:
#: `BATCH=F1639 printf hi` and `BATCH:tools/report F1639` are shell lines
#: (post-verdict checks 1 and 2; R-0381 deleted the colon allowance). A
#: punctuated directive in the commands block fails closed, as a shell line.
_DIRECTIVE_WORD_RE = re.compile(
    rf"\s*(?:{'|'.join(_DIRECTIVE_WORDS)})(?=\s|$)", re.IGNORECASE)
_DIRECTIVE_HINT = ("; a FORCE/PARK/SCAN/UI/BATCH/IMC or lane-trigger line needs no probe here "
                   "only when the prompt hook accepts it as written, otherwise it goes in its "
                   "own `operator-directive` block")
#: harmonic-forge#1904: commands a `!` line cannot run, since it has no TTY.
PROMPTERS = ("sudo", "passwd", "su", "read")
#: harmonic-forge#1651 pass 1: `batch`/`imc` as the leading word in any case,
#: punctuation after it included (`IMC: F1639` is still IMC's to refuse).
#: Inside an operator-directive block only, so it stays wide (`IMC-F1639` still
#: draws IMC's own refusal); it never exempts a commands-block line.
_BATCH_OR_IMC_RE = re.compile(r"\s*(?:batch|imc)\b", re.IGNORECASE)


def blocks(text: str) -> list[str]:
    return [m.group("body") for m in _BLOCK_RE.finditer(text or "")]


def segments(line: str) -> tuple[list[str], set[str]] | None:
    """One quote-aware pass over `line` (epoch-2 sticky-wicket PATCH): the
    `&&`-joined commands and the operators found outside quotes, or None on
    an unterminated quote or a trailing escape. Every check reads quoting from
    here, never from raw text: `$(` and backticks count unquoted or inside
    double quotes (they run there), never inside single quotes."""
    parts, hits, cur = [], set(), []
    quote, i = None, 0
    while i < len(line):
        c = line[i]
        if quote == "'":
            if c == "'":
                quote = None
            cur.append(c)
        elif c == "\\":
            if i + 1 >= len(line):
                return None
            cur.append(line[i:i + 2])
            i += 2
            continue
        elif quote == '"':
            if c == '"':
                quote = None
            elif c == "`" or line.startswith("$(", i):
                hits.add("$(" if c == "$" else "`")
            cur.append(c)
        elif line.startswith("$'", i) or line.startswith('$"', i):
            return None  # ANSI-C or locale quoting: refused, never modelled
        elif c == "#" and (not cur or cur[-1].isspace()):
            return None  # a comment: everything after it is invisible here
        elif c in "'\"":
            quote = c
            cur.append(c)
        elif line.startswith("&&", i):
            parts.append("".join(cur).strip())
            cur = []
            i += 2
            continue
        elif c in ";|&<>()":
            hits.add(c)
            cur.append(c)
        elif c == "`" or line.startswith("$(", i):
            hits.add("$(" if c == "$" else "`")
            cur.append(c)
        else:
            cur.append(c)
        i += 1
    if quote:
        return None
    parts.append("".join(cur).strip())
    return parts, hits


def shape_problem(line: str) -> str | None:
    """Why a line is not one plain command, or None."""
    parsed = segments(line)
    if parsed is None:
        return "the shell cannot split it; split it or simplify it"
    parts, hits = parsed
    if hits & {"$(", "`"}:
        return "holds command substitution; split it or simplify it"
    if hits or any(not p for p in parts):
        bad = " ".join(sorted(hits)) or "an empty command"
        return f"holds {bad}; one command per line (`&&` is allowed)"
    return None


def probed(line: str, probes: set[str]) -> bool:
    if line in probes:
        return True
    parsed = segments(line)
    return parsed is not None and len(parsed[0]) == 1 and any(
        line + s in probes for s in PROBE_SUFFIXES)


def not_runnable(line: str) -> bool:
    """AC2 for each `&&`-joined command, past any `VAR=value` prefix."""
    parsed = segments(line)
    if parsed is None:
        return False  # shape_problem already refuses an unparseable line
    for part in parsed[0]:
        try:
            tokens = shlex.split(part)
        except ValueError:
            return True  # fail closed: the part cannot be read as a command
        while tokens and _ASSIGNMENT_RE.match(tokens[0]):
            tokens.pop(0)
        if not tokens:
            continue
        path = os.path.expanduser(tokens[0])
        if "/" in path and os.path.isfile(path) and not os.access(path, os.X_OK):
            return True
    return False


def trigger_problem(line: str) -> str | None:
    """A lane trigger's whole-line check (harmonic-forge#1639 for `close`,
    generalized by harmonic-forge#1651 to the six trigger words): its only
    home, since no trigger has a prompt authorizer. The line is parsed by the
    prompt hook's own trigger regex (`_ATTRIB_TRIGGER_RE`), never a second
    grammar (post-verdict finding 2: `close  F1639` parses there). None when
    the trigger reads `<word> <KEY>` for a word in `TRIGGER_WORDS` and nothing
    follows the key, else the refusal. `Blueprint` matches the regex but is not
    in rules/lane-shorthand.md's vocabulary, so it is refused by name."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import repos  # noqa: PLC0415
    from expand_lane_shorthand import _ATTRIB_TRIGGER_RE  # noqa: PLC0415

    first = line.split(None, 1)[0] if line.split() else ""
    if first.lower() == "blueprint":
        return ("`Blueprint` is not an operator->lane trigger; the vocabulary is Plan, "
                "Implement, Fix, Spec, AE and close (rules/lane-shorthand.md)")
    word = {w.lower(): w for w in TRIGGER_WORDS}.get(first.lower(), first)
    refusal = (f"a {word} line is exactly `{word} <KEY>`: `{word}` as rules/lane-shorthand.md "
               "spells it, one key, nothing after it")
    trigger = _ATTRIB_TRIGGER_RE.match(line)
    if trigger is None or trigger.group(1) not in TRIGGER_WORDS \
            or line[trigger.end():].strip():
        return refusal
    # The key is one the task list writes (`repos.key_match`), nonzero with no leading
    # zero (PARK's rule; epoch pass 1, survivor 2).
    key = trigger.group(2) + trigger.group(3)
    number = trigger.group(3)
    if not repos.key_match(key) or number != str(int(number)) \
            or int(number) == 0:
        return refusal
    return None


def directive_blocks(text: str) -> tuple[list[str], list[str]]:
    """`(bodies, problems)` for every `operator-directive` declaration in
    `text`. A declaration that does not open a well-formed block (column-0
    fence of four or more backticks, bare info string, one body line at
    column 0, closing fence at column 0) is a problem, never skipped."""
    lines = (text or "").split("\n")
    bodies, problems = [], []
    for index, line in enumerate(lines):
        if not _DIRECTIVE_DECLARED_RE.match(line):
            continue
        opener = _DIRECTIVE_OPEN_RE.match(line)
        if opener is None:
            problems.append(f"  - `{line.strip()}`: an `operator-directive` block opens at "
                            "column 0 with four or more backticks and the bare info string")
            continue
        fence = opener.group("fence")
        body = lines[index + 1] if index + 1 < len(lines) else None
        close = lines[index + 2] if index + 2 < len(lines) else None
        closed = close is not None and re.fullmatch(re.escape(fence) + r"`*[ \t]*", close)
        if body is None or not closed:
            problems.append("  - an `operator-directive` block holds exactly one line and "
                            "closes at column 0 with its own fence on the next line")
        elif not body.strip() or body.splitlines() != [body]:
            # Epoch pass 1, survivor 5: `splitlines()` drops a trailing U+2028 or
            # U+2029, so a count of 1 would pass one; any terminator is refused.
            problems.append(f"  - `{body.strip()}`: an `operator-directive` block holds "
                            "exactly one non-blank line")
        elif body[0] in " \t":
            problems.append(f"  - `{body.strip()}`: a directive line starts at column 0, "
                            "as the operator types it")
        else:
            bodies.append(body)
    return bodies, problems


def _batch_line(body: str, session_id: str | None, lane: str | None) -> "DryRun | None":
    """harmonic-forge#1651 (reforge, issuecomment-7892492957): the BATCH line
    (with or without IMC) as the prompt hook reads it, read-only. It runs the
    prompt hook's own two dry runs, `authorize_batch(dry_run=True)` (stops
    before `top_up`) and `authorize_imc(dry_run=True)` (stops before the label
    read and the write), and relays their receipts, never text of its own.

    The IMC answer counts only when the BATCH dry run answered or the body's
    first word is `batch`/`imc` in any case, so a FORCE reason mentioning IMC
    never draws one. No answer is None (the dispatch's generic refusal). A
    refusal from either is relayed, BATCH first. IMC's `ok` means "any key
    would record"; its `refused` holds the per-key refusals of a partial line,
    relayed verbatim, since every IMC key must record."""
    from expand_lane_shorthand import (  # noqa: PLC0415
        DryRun, authorize_batch, authorize_imc)
    batch = authorize_batch(body, session_id=session_id, dry_run=True)
    imc = authorize_imc(body, session_id, lane, dry_run=True) \
        if batch is not None or _BATCH_OR_IMC_RE.match(body) else None
    answers = [a for a in (batch, imc) if a is not None]
    if not answers:
        return None
    refusals = [a.receipt for a in answers if a.ok is not True]
    if refusals:
        return DryRun(False, " ".join(refusals))
    if imc is not None and imc.refused:
        return DryRun(False, " ".join(imc.refused))
    return DryRun(True, " ".join(a.receipt for a in answers))


def _authorizers():
    """The prompt hook's authorizers, as dry runs: FORCE, PARK, SCAN, UI and
    the BATCH line (harmonic-forge#1651). Import errors raise; the caller
    refuses every directive block (fail closed)."""
    from expand_lane_shorthand import (  # noqa: PLC0415
        authorize_force, authorize_park, authorize_scan, authorize_ui)
    return (lambda b, sid, lane: authorize_force(b, sid, lane, dry_run=True),
            lambda b, sid, lane: authorize_park(b, sid, lane, dry_run=True),
            lambda b, sid, lane: authorize_scan(b, sid, dry_run=True),
            lambda b, sid, lane: authorize_ui(b, sid, lane, dry_run=True),
            _batch_line)


def directive_problem(body: str, session_id: str | None, lane: str | None,
                      authorizers) -> str | None:
    """Why the prompt hook would not honor `body`, or None. Exactly one
    authorizer may answer, and its answer must be a would-grant; a body none
    answers whose first word is a trigger word (or `Blueprint`) must pass
    `trigger_problem`.

    A rehearsal: no prompt is in flight at Stop, so the authorizers are not asked
    for the proof that a person sent the line (harmonic-forge#2133)."""
    import batch_provenance  # noqa: PLC0415
    before, batch_provenance.REHEARSAL = batch_provenance.REHEARSAL, True
    try:
        answers = [run(body, session_id, lane) for run in authorizers]
    finally:
        batch_provenance.REHEARSAL = before
    answers = [a for a in answers if a is not None]
    if len(answers) > 1:
        return "it reads as more than one directive; one directive per block"
    if answers:
        return None if answers[0].ok is True else answers[0].receipt
    first = body.split(None, 1)[0].lower()
    if first in {w.lower() for w in TRIGGER_WORDS} | {"blueprint"}:
        return trigger_problem(body)
    return f"an `operator-directive` block holds only a {DIRECTIVE_KINDS} line"


def directive_problems(texts: list[str], session_id: str | None,
                       lane: str | None) -> list[str]:
    """Every directive block in every one of `texts` (the turn's assistant text
    records), checked once each."""
    bodies, problems = [], []
    for text in texts:
        found, wrong = directive_blocks(text)
        bodies += found
        problems += wrong
    if not bodies:
        return problems
    try:
        authorizers = _authorizers()
    except KeyboardInterrupt:
        raise  # the operator's interrupt, never a verdict
    except BaseException as exc:  # noqa: BLE001 - fail closed, SystemExit included
        return problems + [f"  - `{b}`: the prompt hook's authorizers could not load "
                           f"({type(exc).__name__})" for b in bodies]
    for body in bodies:
        try:
            why = directive_problem(body, session_id, lane, authorizers)
        except KeyboardInterrupt:
            raise
        except BaseException as exc:  # noqa: BLE001 - SystemExit must not end the hook as an allow
            why = f"the directive check failed ({type(exc).__name__})"
        if why:
            problems.append(f"  - `{body}`: the prompt hook would refuse it: {why}")
    return problems


#: harmonic-forge#1974: the FORCE modes whose forced call `--force-probe` can run.
#: route, gate and ci-outage release no preclose refusal (`force_grant._AUTHORIZES`).
PROBED_FORCE_MODES = ("plain", "reforge", "cluster", "rebase")
_PROBE_FLAGS = {"plain": "--complete --force", "reforge": "--complete --force --reforge",
                "cluster": "--cluster-verdict --force", "rebase": "--rebase-verdict"}
_PROBE_OK = "would accept the forced call"


def force_line(body: str) -> tuple[str | None, int, str] | None:
    """`(repo, number, mode)` for a FORCE line whose mode needs a probe, else
    None (not a FORCE line, a mode with no probe, or a parse the directive
    check owns). `repo` is None when the key's letter resolves to no repo. The
    parse is the prompt hook's own: `_FORCE_RE`, `_force_mode`,
    `parse_repo_prefixes` (harmonic-forge#1974); nothing is re-implemented."""
    import expand_lane_shorthand as shorthand  # noqa: PLC0415

    match = shorthand._FORCE_RE.match(body)
    if match is None:
        return None
    parsed = shorthand._force_mode(match.group(2).split())
    if isinstance(parsed, str) or parsed[0] not in PROBED_FORCE_MODES:
        return None
    key = match.group(1)
    prefixes = shorthand.parse_repo_prefixes(shorthand.DOC_PATH.read_text())
    repo = shorthand.STRIP_MARKDOWN.sub("", prefixes.get(key[0].upper(), ("", ""))[0]).strip()
    return (repo if "/" in repo else None), int(key[1:]), parsed[0]


def force_probe_problem(body: str, calls: list[tuple[str, str]]) -> str | None:
    """Why no probe in `calls` (`(command, output)` of this turn's foreground,
    non-errored Bash calls) covers the FORCE line `body`, or None."""
    try:
        parsed = force_line(body)
    except KeyboardInterrupt:
        raise
    except BaseException as exc:  # noqa: BLE001 - fail closed, SystemExit included
        return f"the FORCE parse could not load ({type(exc).__name__}) (harmonic-forge#1974)"
    if parsed is None:
        return None
    repo, number, mode = parsed
    if repo is None:
        return "its key's repo prefix resolves to no repo, so no probe can match (harmonic-forge#1974)"
    wanted = f"preclose-check: force-probe: {repo}#{number} {mode}:"
    for command, output in calls:
        if "--force-probe" not in command or not re.search(r"preclose[_-]check", command):
            continue
        if any(ln.startswith(wanted) and _PROBE_OK in ln for ln in (output or "").splitlines()):
            return None
    return (f"no foreground, non-errored Bash call this turn ran `preclose_check.py --repo {repo} "
            f"--issue {number} {_PROBE_FLAGS[mode]} --force-probe` and printed `{wanted} ... "
            f"{_PROBE_OK}`; run the forced call with --force-probe before handing over this "
            "line (R-0418, harmonic-forge#1974)")


class _ForceProbes:
    """This turn's probe calls, scanned once and only when a FORCE line needs
    them. A truncated scan never refuses (a partial view is not absence)."""

    def __init__(self, transcript: str, given: list[tuple[str, str]] | None):
        self.transcript, self._calls, self._truncated = transcript, given, False

    def problem(self, body: str) -> str | None:
        try:
            needs = force_line(body) is not None
        except KeyboardInterrupt:
            raise
        except BaseException:  # noqa: BLE001 - force_probe_problem fails closed below
            needs = True
        if not needs:
            return None
        if self._calls is None:
            self._calls, self._truncated = scan_turn(
                self.transcript, drop_background=True, require_result=True, with_output=True)[:2]
        return None if self._truncated else force_probe_problem(body, self._calls)


_FORCE_LINE_RE = re.compile(r"^FORCE\b")
#: As `_FENCE_RE`, and a fence may also open after list markers (`1. `, `- `)
#: on its own line. BATCH keeps `_FENCE_RE`, so its decisions do not change.
_FORCE_FENCE_RE = re.compile(r"^[ \t]*(?:(?:[-+*]|\d{1,9}[.)])[ \t]+)*(`{3,}|~{3,})(.*)$")
#: harmonic-forge#1449: a grammar example, `FORCE F1166: <reason>`. Anchored at
#: the first colon, so the whole reason is the placeholder; a `<https://...>`
#: link holds a colon and is a real reason.
_FORCE_PLACEHOLDER_RE = re.compile(r"^[^:]*:[ \t]*<[^<>:]*>[ \t]*$")


def _loose_force_lines(text: str) -> list[str]:
    """FORCE lines of `text` in any form, placeholders skipped
    (harmonic-forge#1449)."""
    if "FORCE" not in text:
        return []
    return [line for line in _line_candidates(text, _FORCE_LINE_RE, _FORCE_FENCE_RE)
            if not _FORCE_PLACEHOLDER_RE.search(line)]


def force_probe_problems(texts: list[str], session_id: str | None, lane: str | None,
                         probes: "_ForceProbes") -> list[str]:
    """A FORCE line, in an `operator-directive` block, an `operator-commands`
    line or any other form (`_loose_force_lines`), of any of the turn's texts,
    that the prompt hook accepts as typed but no probe covers
    (harmonic-forge#1974, #1449)."""
    problems, parse = [], _Directives(session_id, lane)
    for text in texts:
        bodies = list(directive_blocks(text)[0])
        for body in blocks(text):
            bodies += [raw for raw, line in raw_lines_of(body)
                       if shape_problem(line) is None and len(segments(line)[0]) == 1]
        bodies += _loose_force_lines(text)
        for body in bodies:
            # Only a FORCE line the prompt hook accepts as typed: any other is
            # refused already, by the directive check or as a shell line.
            if not body.startswith("FORCE") or parse.problem(body) is not None:
                continue
            why = probes.problem(body)
            if why:
                problems.append(f"  - `{body}`: {why}")
    return list(dict.fromkeys(problems))


def _code_spans(line: str) -> list[str]:
    """The inline code spans on one line, CommonMark style (harmonic-forge#1904,
    operator Q6): a run of n backticks opens, the next run of exactly n closes,
    and one leading and one trailing space are stripped from content that is
    not all spaces. A run with no closer is literal text, never a span."""
    spans, i = [], 0
    while i < len(line):
        if line[i] != "`":
            i += 1
            continue
        n = len(line[i:]) - len(line[i:].lstrip("`"))
        j, close = i + n, None
        while j < len(line):
            if line[j] != "`":
                j += 1
                continue
            m = len(line[j:]) - len(line[j:].lstrip("`"))
            if m == n:
                close = j
                break
            j += m
        if close is None:
            i += n
            continue
        content = line[i + n:close]
        if len(content) >= 2 and content[0] == " " and content[-1] == " " and content.strip(" "):
            content = content[1:-1]
        spans.append(content)
        i = close + n
    return spans


def _line_candidates(text: str, line_re, fence_re) -> list[str]:
    """Every line of `text` that `line_re` matches (fenced or bare), then the
    content of every inline code span that it matches on a line outside a
    fenced block (harmonic-forge#1904 amendment, operator Q6; #1449). A
    backtick run whose info string holds a backtick is no fence (CommonMark),
    as in `turn_question._prose_lines`. A fenced line loses up to its fence's
    own indentation, and only a line with no list marker closes the fence."""
    found, opener, indent = [], None, 0
    for line in (text or "").splitlines():
        if line_re.match(line[min(indent, len(line) - len(line.lstrip(" \t"))):]):
            found.append(line.strip())
        fence = fence_re.match(line)
        if opener is None:
            if fence and not (fence.group(1)[0] == "`" and "`" in fence.group(2)):
                opener, indent = fence.group(1), fence.start(1)
                continue
        else:
            if (fence and fence.group(1)[0] == opener[0] and line.lstrip()[0] == opener[0]
                    and len(fence.group(1)) >= len(opener) and not fence.group(2).strip()):
                opener, indent = None, 0
            continue
        found += [span.strip() for span in _code_spans(line) if line_re.match(span)]
    return found


def batch_repeat_problems(text: str) -> list[str]:
    """A BATCH line or span that names an issue key more than once, counting
    the keys before and after `IMC` together (harmonic-forge#1904). Keys are
    read with the prompt hook's own grammar (`_BATCH_RE`, `_BATCH_KEY_RE`,
    `_IMC_RE`, `_valid_prefixes`) from the raw line, since `_scan_batch` and
    `imc_keys` deduplicate. A parse that cannot load refuses every line
    naming `BATCH` (fail closed)."""
    try:
        from expand_lane_shorthand import (  # noqa: PLC0415
            _BATCH_KEY_RE, _BATCH_RE, _FENCE_RE, _IMC_RE, _valid_prefixes)
    except KeyboardInterrupt:
        raise
    except BaseException as exc:  # noqa: BLE001 - fail closed
        return [f"  - `{ln.strip()}`: the BATCH key parse could not load "
                f"({type(exc).__name__}) (harmonic-forge#1904)"
                for ln in (text or "").splitlines() if re.search(r"\bBATCH\b", ln)]
    valid = _valid_prefixes()
    problems = []
    for line in _line_candidates(text, _BATCH_RE, _FENCE_RE):
        rest = line[_BATCH_RE.match(line).end():]
        imc = _IMC_RE.search(rest)
        head, tail = (rest[:imc.start()], rest[imc.end():]) if imc else (rest, "")

        def keys(part: str) -> list[str]:
            return [k for k in (k.upper() for k in _BATCH_KEY_RE.findall(part)) if k[0] in valid]

        before, after = keys(head), keys(tail)
        every = before + after
        if len(every) == len(set(every)):
            continue
        imc_set = set(after)
        words = ["BATCH"]
        kept = [k for k in dict.fromkeys(before) if k not in imc_set]
        if kept:
            words.append(",".join(kept))
        if after:
            words += ["IMC", ",".join(dict.fromkeys(after))]
        problems.append(f"  - `{line}`: an issue key appears more than once; hand over "
                        f"`{' '.join(words)}` (harmonic-forge#1904)")
    return problems


def bang_prompter(line: str) -> str | None:
    """The prompting command a `!` line runs, or None (harmonic-forge#1904):
    any `&&` part whose first word past `VAR=value` tokens has a basename in
    `PROMPTERS`. A named list, not the real signal: whether a command needs a
    terminal cannot be known before it runs. Wrappers (`env sudo`, `doas`) are
    accepted misses."""
    if not line.startswith("!"):
        return None
    parsed = segments(line[1:])
    if parsed is None:
        return None
    for part in parsed[0]:
        try:
            tokens = shlex.split(part)
        except ValueError:
            continue
        while tokens and _ASSIGNMENT_RE.match(tokens[0]):
            tokens.pop(0)
        if tokens and os.path.basename(tokens[0]) in PROMPTERS:
            return os.path.basename(tokens[0])
    return None


def _repeats_reason(problems: list[str]) -> str:
    return ("A BATCH line names an issue key more than once (harmonic-forge#1904):\n"
            + "\n".join(problems) + "\n\nEvery IMC key is already a BATCH key: list each "
            "key once, with the IMC keys only after `IMC`. Write only the corrected "
            "line; never quote the doubled form back, since a quoted one is flagged "
            "again (harmonic-forge#1983).")


def _with_repeats(verdict: str, reason: str, repeats: list[str]) -> tuple[str, str]:
    if not repeats:
        return verdict, reason
    extra = _repeats_reason(repeats)
    return "block", (reason + "\n\n" + extra) if reason else extra


def _directive_block(problems: list[str]) -> tuple[str, str]:
    return "block", ("An `operator-directive` block would not be honored as typed "
                     "(harmonic-forge#1639):\n" + "\n".join(problems) + "\n\nEach FORCE, PARK, "
                     "SCAN, UI, BATCH (with or without IMC) or lane-trigger (Plan, Implement, "
                     "Fix, Spec, AE, close) line goes alone in its own block, opened at column 0 "
                     "with four backticks and `operator-directive`, and is checked by the prompt "
                     "hook's own parsers as a dry run.")


def _hint(line: str) -> str:
    return _DIRECTIVE_HINT if _DIRECTIVE_WORD_RE.match(line) else ""


def turn_texts(transcript: str) -> list[str]:
    """Every main-thread assistant text record of this turn, oldest first
    (epoch pass 1, survivor 1; restored by post-verdict finding 3): a directive
    block in an earlier record is checked as one in the final record is.
    Bounded like `scan_turn`; a tail that never reaches the turn's start
    yields the records it read."""
    texts = []
    try:
        for raw in backstop.session_model._tail_lines(
                transcript, chunk_size=backstop._SCAN_CHUNK_BYTES,
                max_bytes=backstop._SCAN_MAX_BYTES):
            # Post-verdict read 2: any malformed record (a non-object message,
            # null or non-string text, JSON too deep to decode) is skipped, never
            # raised: a raise here reached main()'s catch-all, which allowed the turn.
            try:
                entry = json.loads(raw)
                if not isinstance(entry, dict):
                    continue
                if backstop._is_turn_start(entry):
                    break
                if entry.get("type") != "assistant" or entry.get("isSidechain"):
                    continue
                message = entry.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, str):
                    texts.append(content)
                elif isinstance(content, list):
                    parts = [b["text"] for b in content
                             if isinstance(b, dict) and b.get("type") == "text"
                             and isinstance(b.get("text"), str)]
                    if any(parts):
                        texts.append("\n".join(parts))
            except Exception:  # noqa: BLE001 - one bad record never ends the scan
                continue
    except OSError:
        return []
    return texts[::-1]


def turn_texts_with_final(payload: dict) -> list[str]:
    """`turn_texts`, plus the Stop payload's `last_assistant_message` when the
    transcript's last text record is not it yet (harmonic-forge#1983: the file
    can lag the Stop event). An equal last record is not appended twice."""
    transcript = payload.get("transcript_path") or ""
    texts = turn_texts(transcript) if transcript else []
    final = payload.get("last_assistant_message")
    if isinstance(final, str) and final.strip() and (not texts or texts[-1] != final):
        texts.append(final)
    return texts


def repeat_problems(texts: list[str]) -> list[str]:
    """harmonic-forge#1904: repeated keys in the final text and in every
    `operator-directive` body of the turn, de-duplicated."""
    repeats = batch_repeat_problems(texts[-1] if texts else "")
    for record in texts:
        for body in directive_blocks(record)[0]:
            repeats += batch_repeat_problems(body)
    return list(dict.fromkeys(repeats))


def raw_lines_of(body: str) -> list[tuple[str, str]]:
    """`(raw, stripped)` for each command line of a block: the raw line is what
    the operator would type, so the directive parse sees its placement."""
    return [(ln, ln.strip()) for ln in body.splitlines()
            if ln.strip() and not ln.strip().startswith("#")]


class _Directives:
    """The directive parse for `operator-commands` lines (post-verdict finding
    1): the authorizers load once, lazily, only for a line whose first word is
    a directive word. A load failure means no line is exempt (the probe rule
    applies), never an allow."""

    def __init__(self, session_id: str | None, lane: str | None):
        self.session_id, self.lane, self._loaded = session_id, lane, None

    def problem(self, raw: str) -> str | None | bool:
        """None when the prompt hook would honor `raw` as typed; its refusal
        text when it would not; False when `raw` is no directive candidate or
        the authorizers cannot load."""
        if not _DIRECTIVE_WORD_RE.match(raw):
            return False
        if self._loaded is None:
            try:
                self._loaded = _authorizers()
            except KeyboardInterrupt:
                raise
            except BaseException:  # noqa: BLE001 - no exemption, never an allow
                self._loaded = False
        if self._loaded is False:
            return False
        try:
            return directive_problem(raw, self.session_id, self.lane, self._loaded)
        except KeyboardInterrupt:
            raise
        except BaseException as exc:  # noqa: BLE001 - SystemExit must not exempt a line
            return f"the directive check failed ({type(exc).__name__})"


def decide(payload: dict,
           probes: list[tuple[str, str]] | None = None) -> tuple[str, str]:
    """`probes` is the test hook: this turn's `(command, output)` probe calls."""
    transcript = payload.get("transcript_path") or ""
    # harmonic-forge#1983: the final text is the payload's when the file lags.
    texts = turn_texts_with_final(payload)
    if not transcript and not texts:
        return "allow", ""
    # harmonic-forge#1418: the commands block is this turn's own final text,
    # as its probes are this turn's; a textless or `·` turn has none.
    text = texts[-1] if texts else ""
    directives = directive_problems(texts, payload.get("session_id"),
                                    os.environ.get("LANE"))
    # harmonic-forge#1974: a FORCE line handed over needs its --force-probe, in
    # either block kind, in any of the turn's texts, a question turn included.
    directives += force_probe_problems(
        texts, payload.get("session_id"), os.environ.get("LANE"),
        _ForceProbes(transcript, probes))
    # harmonic-forge#1904: before the early returns, so prose is checked too.
    # Only this turn's main-thread final text: a textless turn is not scanned.
    repeats = repeat_problems(texts)
    if not text:
        return _with_repeats(*(_directive_block(directives) if directives
                               else ("allow", "")), repeats)
    if not _ACTIONS_RE.search(text):
        return _with_repeats(*(_directive_block(directives) if directives
                               else ("allow", "")), repeats)
    # A question turn withholds only "never probed" (operator-approved
    # 2026-10-22): the block shape and AC2 still run, so a question can end
    # the turn without a probe but never bypass the gate.
    question = asks_a_question(text)
    declared = blocks(text)
    if len(declared) != 1 or len(_DECLARED_RE.findall(text)) != 1:
        shape = ("A response with YOUR NEXT ACTIONS carries exactly one "
                 "`operator-commands` block, opened with four backticks, one command "
                 "per line (`# none` when there is no command) (harmonic-forge#1151).")
        if directives:
            return _with_repeats("block", _directive_block(directives)[1] + "\n\n" + shape,
                                 repeats)
        return _with_repeats("block", shape, repeats)
    complete = not question
    if probes is None and not (transcript and os.path.isfile(transcript)):
        complete = False  # harmonic-forge#1983: no transcript file, so no view of the probes
    if probes is None and complete:
        calls, truncated = scan_turn(transcript, drop_background=True, require_result=True)[:2]
        complete = not truncated  # a partial view is not absence
        probes = [(call[0], "") for call in calls]
    probe_set = {p.strip() for p, _output in probes or []}
    problems = []
    parse = _Directives(payload.get("session_id"), os.environ.get("LANE"))
    for raw, line in raw_lines_of(declared[0]):
        why = shape_problem(line)
        if why:
            problems.append(f"  - `{line}`: {why}{_hint(line)}")
            continue
        prompter = bang_prompter(line)
        if prompter:
            problems.append(f"  - `{line}`: a `!` line runs in the session's shell with no "
                            f"TTY, so `{prompter}` cannot prompt; hand it bare for the "
                            "operator's own terminal (harmonic-forge#1904)")
            continue
        refusal = parse.problem(raw) if len(segments(line)[0]) == 1 else False
        if refusal is None:
            continue  # a well-formed directive as typed: nothing to probe
        hint = _hint(line) + (f" (the prompt hook would refuse it: {refusal})"
                              if isinstance(refusal, str) else "")
        if not_runnable(line):
            problems.append(f"  - `{line}`: not executable as written; prefix it with "
                            "`bash` or `python3`")
        elif complete and not probed(line, probe_set):
            problems.append(f"  - `{line}`: no Bash call this turn ran exactly this line, "
                            f"or this line plus --help or --dry-run{hint}")
    if directives:
        verdict, reason = _directive_block(directives)
        if problems:
            reason += "\n\n" + _commands_reason(problems)
        return _with_repeats(verdict, reason, repeats)
    if not problems:
        return _with_repeats("allow", "", repeats)
    return _with_repeats("block", _commands_reason(problems), repeats)


def _commands_reason(problems: list[str]) -> str:
    return ("The operator-commands block holds commands this turn never probed "
            "(harmonic-forge#1151):\n" + "\n".join(problems) + "\n\nRun each line exactly as "
            "written (or with --help / --dry-run appended) in the foreground before handing it "
            "over. A probe that errored does not count.")


def _log_error(exc: BaseException, payload: object) -> None:
    """harmonic-forge#1983 AC3: an allow on an unexpected error leaves a trace
    Lane 1 can read. Logging's own failure is swallowed: it never blocks."""
    try:
        import logging
        folder = Path(os.environ.get("HOOK_ERROR_LOG_DIR")
                      or Path.home() / ".claude" / "state" / "hook-errors")
        folder.mkdir(parents=True, exist_ok=True)
        logger = logging.getLogger("require_probed_operator_commands")
        logger.propagate = False
        handler = logging.FileHandler(folder / "require_probed_operator_commands.log")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        logger.addHandler(handler)
        try:
            session = payload.get("session_id") if isinstance(payload, dict) else None
            logger.error("allowed on an unexpected error (session %s)", session,
                         exc_info=(type(exc), exc, exc.__traceback__))
        finally:
            logger.removeHandler(handler)
            handler.close()
    except Exception:  # noqa: BLE001 - the log is best-effort; the stop still allows
        pass


def main() -> int:
    payload: object = None
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        if payload.get("stop_hook_active"):
            # harmonic-forge#1983 AC2: a re-stop still refuses a repeated key.
            # Only the final text: Stop feedback starts no new turn, so the
            # turn still holds the refused text the model has since corrected.
            repeats = repeat_problems(turn_texts_with_final(payload)[-1:])
            verdict, reason = ("block", _repeats_reason(repeats)) if repeats else ("allow", "")
        else:
            verdict, reason = decide(payload)
    except Exception as exc:  # noqa: BLE001 - allow, but leave a trace (AC3)
        _log_error(exc, payload)
        return 0
    # harmonic-forge#2140: waiting operator input lets a lane's turn end.
    if verdict == "block" and not operator_queue.yielding(payload):
        print(json.dumps({"decision": "block", "reason": reason}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
