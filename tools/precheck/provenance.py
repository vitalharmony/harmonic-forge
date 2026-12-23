#!/usr/bin/env python3
"""The provenance check (harmonic-forge#1293): R-0386's measurement.

A post's cited values and its claims must come from what the session saw. For
every call to an external-publish mode whose registry entry declares an author
body (`provenance = {body = [...]}` in tools/registry/effects.toml, DJC 5),
`decide` reads the body the call would publish.

**It records and never denies** (the R1 reforge: sticky-wicket verdict on
pass 1 at 86563cf8, R-0381), and since epoch 3 (R1 narrowed and relocated,
operator decisions 25 and 26) it runs after the call, in its own
PostToolUse/PostToolUseFailure handler (`tools/hooks/record_provenance.py`,
pitch change 3: not the #1448 recorder, whose `ran-ok`/`ran-failed` row stays
clear of this step's run time), which can never block. So "never denies" holds by where the step runs, not by
a deadline. The body a call posts is decided by the shell, the publisher and
the file at exec time, which a reading of the command text cannot know. So
every finding of this step is a recorded `would-refuse` row: an unreadable
body (`body-unreadable`), a publishing call that shares its command
(`body-unreadable`, "not alone"), an evidence-index failure (`deadline`,
`index`, `shape`), a fault in the step itself (`fault`), and the value and
claim checks below (`unmatched`). Exec-point capture in the posting tools and
the gh shim (R2) is the follow-up's design before any of this enforces.

It records only a call it positively classifies: a registry tool mode, a
mapped `mise` task or an outside family whose registry entry declares a body
(decision 25). A command that names a publisher only in its text, or does not
parse, records nothing.

- **Values** (DJC 2): comment ids, SHAs, URLs, branch names in fixed contexts,
  `path:line` citations and labels presented as generated. Evidence (DJC 3,
  amended to E1W+E2T+E3):
  - the output of an earlier allowlisted Bash call (git, gh, a registry tool,
    directly, through python3 or a mapped mise task; pure filters in a
    pipeline) that exited 0 and was not backgrounded, less any value literal in
    the call's own argv outside a resource position whose exit 0 proves it
    exists (a `gh api` GET path; the object of `git cat-file -e|-t`,
    `git rev-parse --verify`, `git show`, `git log`);
  - a message the operator typed;
  - 3a (E1W): a `Read` result, unless the session wrote a file of that
    basename (a Write, Edit or NotebookEdit target, or a Bash `>`, `>>` or
    `tee` target);
  - 3b (E2T): the output of a git read subcommand or a registry-`read` gh call
    (exit 0, not backgrounded) with no output-shaping or search flag
    (`E2T_FLAGS`), and not `git grep`, `git config`, `gh search` or
    `gh api search/...`, counts for SHAs, argv literals included (except what
    `rev-parse` echoes), and for the file of a `path:line`;
  - 3c (E3): a `path:line` already cited in any of the evidence above;
  - a `path:line` is also covered by a `Read`, by `grep -n`/`git grep -n`/
    `rg -n` output, or by `cat -n`/`sed -n` of the path, covering the line.
- **Claims** (DJC 8, as amended by the operator's Q20 ruling): each sweep or
  ready-for-l3 `n. TCn` item carries a `Ran: \\`<command>\\`` line whose argv
  equals a Bash call that exited 0, or the `carried forward, not re-run: <link>`
  form. The `**Result:**`-line half (AE, L2D, L3P) is deleted under R-0381: no
  publisher composes that line, so lead-line claims move to the follow-up,
  which declares a claim format before `SHADOW` flips.

Evidence produced in the publishing call's own assistant message never counts
(P2: a parallel sibling's result is not written yet), nor anything after that
call's own tool_use, so a publish echoing its body never verifies itself: both
come from a tool_use id -> (pos, msg) map the index never pops (pitch change
1). A backgrounded call is never evidence (P4). Not evidence either: `Write`/`Edit` inputs,
`<task-notification>` text, a subagent's final report.

"Alone in its command" (DJC 5 with the P7 allowance): only `cd`, registry
`read` commands and the companions `head`, `tail`, `sort`, `uniq`, `cut`,
`wc`, `grep`, `sed` without `-i` and `sleep` may share a publishing call's
command; anything else is recorded.

The record: the handler writes one row per classified call to the decision
log (no value, argv or body, like every row; its `exit` is the run's), and `record_shadow` appends a
would-refuse's unmatched values, unbacked claims and cause to `shadow.jsonl`
in the session's index directory, a separate local store, never
`decisions.jsonl`.

The index (`provenance-index/<sha256(session)[:32]>/` inside the precheck
gate's store, `gate_receipt.store_dir()`, or `PROVENANCE_INDEX_DIR`) holds
per-file `{inode, size, offset}` for the main transcript and its
`subagents/*.jsonl`, and digests only: `sha256(kind|value)[:16]` per value,
argv digests per Bash call, written basenames, prompt digests, and
`path digest -> line ranges`. No transcript text. It grows by byte offset; at
the deadline it saves the offsets it reached and raises `IndexWarming`, and the
next call resumes there (P5a). The handler deletes any session's `index.json`
older than `decision_row.CALL_TTL` (`prune_indexes`, operator ruling Q19),
never its `shadow.jsonl`. It sits in the gate's store so that
`precheck_store_guard.py` denies a tool call naming it (pass-1 finding 10): the
floor that guard claims, an audit trail and not proof. Residual (named): the
transcript the index is built from is writable by the same user, so no
transcript-derived index is more trustworthy than the transcript itself.

Residuals (named): a deliberate multi-step launder (post a scratch comment that
holds a value, then fetch it) leaves a transcript trail and passes. A label is
"presented as generated" only as `mechanism X` or a cell under a
`GENERATED_COLUMNS` header. A publisher reached through any wrapper or text
this step does not classify is not recorded (`xargs`, `sudo`, `eval`,
`setsid`, a heredoc-fed shell, `sed .../e`, `GIT_EXTERNAL_DIFF`, a direct
`gh_shim` path, a variable, an unregistered symlink, a quoted name such as
`g''h`, a command that does not parse); R2's shim is the backstop (decision
25). A file the session wrote through a path no `>`, `>>`, `tee` or
Write/Edit names (a script, `cp`, `sed -i`) still counts under 3a. The body
read here is a model of the shell and the publisher, read after the call ran,
and where the model is wrong the record is wrong (pass-1 findings 0-7:
per-family body flags, wrappers, `cd` scope, a companion rewriting the body
file, a tool composing its own body); only R2 removes that class. Reading
after the run adds two of the same class: a body file changed between exec
and the read, and the hook's `cwd`, which already includes the command's own
`cd`, so a relative `cd` before the publisher resolves a relative body path
one level too deep and records `body-unreadable` or reads the wrong file
(epoch-3 probe a, 91 of 5,100 Bash calls moved `cwd`; a residual for R2 by
operator decision 34, since a fix needs a new index field). A publish that
posts and is then cancelled with Esc fires no PostToolUse/PostToolUseFailure
and writes no row.
Exit 0 is credited only to a command `creditable` passes, read over the raw
token stream: its operators are `&&` and redirections alone, with no reserved
word, command substitution, builtin but `cd`, pipe, `;`, newline, `&` or
`eval`, a shell `-c` text held to the same rule (epoch-3 pass-1 survivors 1
and 2). Anything else credits nothing, so a claim citing it is `unbacked`.

Harness: `refuses(command, cwd, env_names)` never refuses, since this layer
denies nothing, so its command-sample bar is 0. The posts sample and its join
(DJC 1(b)) moved to the follow-up (amendment item 6), so this module has no
`refuses_post`.
"""
from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import functools
import glob
import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
FORGE_ROOT = HERE.parents[1]
for _extra in (HERE, FORGE_ROOT / "tools" / "hooks", FORGE_ROOT / "tools" / "registry", FORGE_ROOT / "tools" / "gh"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

import shell_parse  # noqa: E402
from receipt_runner import strip_ansi  # noqa: E402 - as l2_post strips its narrative (survivor 11)

INDEX_ENV = "PROVENANCE_INDEX_DIR"
#: The outcome every finding records; the call proceeds (R1, amendment item 4).
WOULD_REFUSE = "would-refuse"
SHADOW_FILE = "shadow.jsonl"
INDEX_VERSION = 2
BODY_MAX = 1024 * 1024
#: Survivor 6: an index.json larger than this is never loaded or saved; the
#: publish records an `index` would-refuse instead.
INDEX_MAX = 32 * 1024 * 1024
#: DJC 2: a table column whose cells are presented as generated.
GENERATED_COLUMNS = ("Verdict", "Mechanism", "Outcome", "Exit")
REASONS = ("unmatched", "deadline", "shape", "index", "body-unreadable", "fault")
PYTHONS = re.compile(r"^python(?:3(?:\.\d+)?)?$")
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
GH_PROGRAMS = {"gh", "gha", "gh-as"}
#: DJC 3: pure filters, allowed in a pipeline behind an allowlisted program.
EVIDENCE_FILTERS = {"head", "tail", "sort", "uniq", "cut", "wc"}
#: P7 ruling (issuecomment-7568738661): what may share a command with a publish call.
COMPANIONS = EVIDENCE_FILTERS | {"grep", "sleep"}
#: Bodies of these flags are files (`-` reads stdin); every other body flag is a literal.
FILE_FLAGS = {"--file", "--ae-file", "--sweep-file", "--narrative-file", "--real-run", "--body-file", "--input"}
#: gh's `-F/-f/--field/--raw-field` carry a body only as `body=` or `title=`.
FIELD_FLAGS = {"-F", "-f", "--field", "--raw-field"}
CURL_DATA = {"-d", "--data", "--data-raw", "--data-binary"}
#: DJC 3's resource positions: these flags' values are never a resource.
VALUE_FLAGS_GH_API = {"-X", "--method", "-H", "--header", "-f", "-F", "--field", "--raw-field", "--jq", "-q",
                      "-t", "--template", "--input", "-p", "--preview", "--hostname", "--cache"}
#: Static publisher names, used only when the registry cannot load, so a broken
#: registry still records (`fault`) a command that names a body publisher.
FALLBACK_NAMES = ("l1_post.py", "l2_post.py", "post_comment.py", "post_lane_discussion.py", "gh_issue.py",
                  "post_lane1_issue.py", "l1-post", "l2-post", "post-comment", "lane-comment",
                  "gh-new-issue", "l1-issue", "gh", "gha", "gh-as", "curl", "wget")


class ProvenanceError(Exception):
    """A recorded cause; `reason` is one of REASONS."""

    reason = "fault"


class IndexWarming(ProvenanceError):
    reason = "index"


class IndexTooLarge(ProvenanceError):
    reason = "index"


class Deadline(ProvenanceError):
    reason = "deadline"


class Shape(ProvenanceError):
    reason = "shape"


class BodyUnreadable(ProvenanceError):
    reason = "body-unreadable"


class Unparsed(ProvenanceError):
    """Raised by the parse and handled where it is raised; never recorded
    (decision 25)."""

    reason = "parse"


# --------------------------------------------------------------------------
# Digests and the value grammar (DJC 2).

def digest(kind: str, value: str) -> str:
    return hashlib.sha256(f"{kind}|{value}".encode()).hexdigest()[:16]


def _msg_digest(message_id: str | None) -> str:
    return hashlib.sha256((message_id or "").encode("utf-8")).hexdigest()[:16] if message_id else ""


COMMENT_ID = re.compile(r"\b(?:issuecomment-|discussion_r|pullrequestreview-)(\d+)\b")
COMMENT_PATH = re.compile(r"\b(?:issues|pulls)/comments/(\d+)\b")
SHA = re.compile(r"\b[0-9a-f]{7,40}\b")
URL = re.compile(r"https?://\S+")
URL_TRAIL = ".,;:)]>'\"`*"
ISSUE_URL = re.compile(r"^https?://github\.com/[\w.-]+/[\w.-]+/(?:issues|pull)/\d+/?$")
URL_COMMENT = re.compile(r"#(?:issuecomment-|discussion_r|pullrequestreview-)(\d+)$")
BRANCH_CONVENTION = re.compile(r"(?<![\w/.-])(?:feat|fix|chore|docs|refactor|test)/\d+-[\w.-]+")
BRANCH_ORIGIN = re.compile(r"(?<![\w/.-])(?:origin|refs/heads)/([\w./-]+)")
BRANCH_FIELD = re.compile(r"\*\*Branch:\*\*\s*`([^`\s]+)`")
PATH_LINE = re.compile(r"(?<![\w./-])([\w./-]+\.\w+):(\d+)(?:-(\d+))?\b")
MECHANISM = re.compile(r"\bmechanism ([A-Z])\b")
FOOTER = re.compile(r"<!--.*?-->", re.DOTALL)
BRANCH_EXCLUDED = {"main", "HEAD", "master"}


def _trim_url(url: str) -> str:
    while url and url[-1] in URL_TRAIL:
        url = url[:-1]
    return url


def _is_sha(text: str) -> bool:
    return any(c.isdigit() for c in text) and any(c in "abcdef" for c in text)


def _branch(name: str) -> str | None:
    name = name.rstrip(".,;:/")
    return None if not name or name in BRANCH_EXCLUDED else name


def _norm_path(path: str) -> str:
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def _label(text: str) -> str:
    return " ".join(text.strip().strip("*`").strip().split())


def strip_footer(body: str) -> str:
    """The body without its tool-minted `<!-- ... -->` lines (DJC 2)."""
    return FOOTER.sub("", body)


def _table_labels(text: str) -> list[str]:
    """Each cell under a GENERATED_COLUMNS header of a Markdown table."""
    out: list[str] = []
    lines = text.splitlines()
    index = 0
    while index + 1 < len(lines):
        head, rule = lines[index].strip(), lines[index + 1].strip()
        if head.startswith("|") and re.fullmatch(r"\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?", rule):
            names = [_label(c) for c in head.strip("|").split("|")]
            wanted = [i for i, n in enumerate(names) if n in GENERATED_COLUMNS]
            index += 2
            while index < len(lines) and lines[index].strip().startswith("|"):
                cells = [c for c in lines[index].strip().strip("|").split("|")]
                for i in wanted:
                    if i < len(cells):
                        value = _label(cells[i])
                        if value and any(ch.isalnum() for ch in value):
                            out.append(value)
                index += 1
            continue
        index += 1
    return out


@dataclasses.dataclass(frozen=True)
class Value:
    kind: str  # comment, sha, url, branch, path, label
    value: str  # for `path`: "<path>:<start>-<end>"

    def show(self) -> str:
        return f"{self.kind} {self.value}"


def extract_values(body: str) -> list[Value]:
    """The values a post body cites (DJC 2), in order, each once."""
    text = strip_footer(body)
    found: list[Value] = []
    seen: set[Value] = set()  # survivor 5: a set, so dedup is linear

    def add(kind: str, value: str) -> None:
        item = Value(kind, value)
        if item not in seen:
            seen.add(item)
            found.append(item)

    for label in _table_labels(text):
        add("label", label)
    for match in MECHANISM.finditer(text):
        add("label", f"mechanism {match.group(1)}")

    def blank(match: re.Match) -> str:
        return " " * len(match.group(0))

    def on_url(match: re.Match) -> str:
        url = _trim_url(match.group(0))
        comment = URL_COMMENT.search(url)
        if comment:
            add("comment", comment.group(1))
        elif not ISSUE_URL.match(url):
            add("url", url)
        return " " * len(match.group(0))
    text = URL.sub(on_url, text)

    def on_path(match: re.Match) -> str:
        start = int(match.group(2))
        end = int(match.group(3)) if match.group(3) else start
        add("path", f"{_norm_path(match.group(1))}:{start}-{end}")
        return " " * len(match.group(0))
    text = PATH_LINE.sub(on_path, text)
    for pattern in (COMMENT_ID, COMMENT_PATH):
        for match in pattern.finditer(text):
            add("comment", match.group(1))
        text = pattern.sub(blank, text)
    for pattern in (BRANCH_FIELD, BRANCH_ORIGIN):
        for match in pattern.finditer(text):
            name = _branch(match.group(1))
            if name:
                add("branch", name)
        text = pattern.sub(blank, text)
    for match in BRANCH_CONVENTION.finditer(text):
        name = _branch(match.group(0))
        if name:
            add("branch", name)
    text = BRANCH_CONVENTION.sub(blank, text)
    for match in SHA.finditer(text):
        if _is_sha(match.group(0)):
            add("sha", match.group(0))
    return found


LABEL_SCAN_MAX = 200_000
WORD = re.compile(r"[A-Za-z0-9][\w.-]{0,39}")
DIGITS = re.compile(r"(?<!\d)\d{6,}(?!\d)")
HEX_RUN = re.compile(r"\b[0-9a-f]{7,}\b")


def evidence_values(text: str, label_max: int | None = LABEL_SCAN_MAX) -> set[tuple[str, str]]:
    """Every (kind, value) a text can verify: the DJC 2 recognizers read
    liberally (any branch-shaped token, any digit run as a comment id, each
    SHA's 7-12 prefixes) so a body value matches the output that printed it.
    Labels are read from the first `label_max` characters, a cap for tool
    output only: operator text passes None and is read in full (pass-1
    cross-family finding, a false would-refuse being an over-count, R-0423)."""
    out: set[tuple[str, str]] = set()
    for raw in URL.findall(text):
        url = _trim_url(raw)
        out.add(("url", url))
        comment = URL_COMMENT.search(url)
        if comment:
            out.add(("comment", comment.group(1)))
    for pattern in (COMMENT_ID, COMMENT_PATH):
        out.update(("comment", m) for m in pattern.findall(text))
    out.update(("comment", m) for m in DIGITS.findall(text))
    for match in HEX_RUN.finditer(text):
        run = match.group(0)
        if len(run) > 40 or not _is_sha(run):
            continue
        out.add(("sha", run))
        for length in range(7, min(len(run), 13)):
            if _is_sha(run[:length]):
                out.add(("sha", run[:length]))
    for match in BRANCH_CONVENTION.finditer(text):
        name = _branch(match.group(0))
        if name:
            out.add(("branch", name))
    for pattern in (BRANCH_ORIGIN, BRANCH_FIELD):
        for name in pattern.findall(text):
            name = _branch(name)
            if name:
                out.add(("branch", name))
    # 3c (E3): a `path:line` evidence already cites, under every path suffix,
    # so a body citing `x.py:12` or `tools/x.py:12` matches `a/tools/x.py:12`.
    for path, start, end in PATH_LINE.findall(text):
        span = f"{start}-{end or start}"
        out.update(("pathcite", f"{suffix}:{span}") for suffix in _path_suffixes(_norm_path(path)))
    scan = text if label_max is None else text[:label_max]
    out.update(("label", f"mechanism {m}") for m in MECHANISM.findall(scan))
    out.update(("label", w) for w in WORD.findall(scan))
    for line in scan.splitlines():
        label = _label(line)
        if label and len(label) <= 60:
            out.add(("label", label))
        if "|" in line:
            out.update(("label", _label(c)) for c in line.split("|") if _label(c))
    return out


def _path_suffixes(path: str) -> list[str]:
    parts = [p for p in Path(path).parts if p not in ("/", "")]
    return ["/".join(parts[i:]) for i in range(len(parts))]


# --------------------------------------------------------------------------
# The registry's view: which calls publish, and where their body is.

@functools.lru_cache(maxsize=1)
def _registry() -> dict:
    import effects  # noqa: PLC0415
    return effects.load()


def _effects():  # noqa: ANN202 - the module
    import effects  # noqa: PLC0415
    return effects


def _registry_tool(token: str) -> dict | None:
    """Any registry tool `token` names (aliases resolved), as gate.py spells it."""
    reg = _registry()
    text = os.path.expanduser(token.replace("${HOME}", str(Path.home())).replace("$HOME", str(Path.home())))
    name = Path(text).name
    for tool in reg["tools"]:
        path = tool["path"]
        if text == path or text.endswith("/" + path) or (
                not path.endswith(".py") and "/" not in text and name == Path(path).name):
            return _effects().find_tool(reg, path)
    return None


def _mise_tool(argv: list[str]) -> tuple[dict, list[str], list[str]] | None:
    if len(argv) < 3 or Path(argv[0]).name != "mise" or argv[1] not in ("run", "r"):
        return None
    task, rest = argv[2], argv[3:]
    if rest[:1] == ["--"]:
        rest = rest[1:]
    for tool in _registry()["tools"]:
        for entry in tool.get("mise_tasks", []):
            if entry["task"] == task:
                return _effects().find_tool(_registry(), tool["path"]), [*entry["prefix"], *rest], argv[:3]
    return None


def _tool_call(argv: list[str]) -> tuple[dict, list[str]] | None:
    """(registry tool, its argv) for a direct, python3 or mise spelling."""
    if not argv:
        return None
    mise = _mise_tool(argv)
    if mise is not None:
        return mise[0], mise[1]
    if PYTHONS.match(Path(argv[0]).name):
        index = 1
        while index < len(argv) and argv[index].startswith("-"):
            index += 1
        if index < len(argv):
            tool = _registry_tool(argv[index])
            if tool is not None:
                return tool, argv[index + 1:]
        return None
    tool = _registry_tool(argv[0])
    return (tool, argv[1:]) if tool is not None else None


@dataclasses.dataclass
class Call:
    """One simple command, classified."""

    kind: str  # publish-body, publish-other, read, cd, companion, other
    argv: list[str]
    item: shell_parse.SimpleCommand | None = None
    name: str = ""  # tool path or outside family
    mode: str | None = None
    decl: object = None  # the registry's provenance declaration
    rest: list[str] = dataclasses.field(default_factory=list)  # argv after the program
    replay_tools: list[str] = dataclasses.field(default_factory=list)
    index: int = 0  # the item's position among the command's simple commands
    top: int = -1  # its top-level position (heredocs attach there), -1 inside `sh -c`


def _is_help(argv: list[str]) -> bool:
    return any(t in ("-h", "--help") or (t.startswith("--he") and "--help".startswith(t)) for t in argv)


def _classify(argv: list[str]) -> Call:
    effects = _effects()
    reg = _registry()
    if not argv:
        return Call("other", argv)
    program = Path(argv[0]).name
    if program == "cd":
        return Call("cd", argv)
    if program in COMPANIONS:
        return Call("companion", argv)
    if program == "sed" and not any(a.startswith(("-i", "--in-place"))
                                     for a in argv[1:]):
        return Call("companion", argv)
    found = _tool_call(argv)
    if found is not None:
        tool, rest = found
        if _is_help(rest):
            return Call("other", argv, name=tool["path"])
        import gate_receipt  # noqa: PLC0415
        precheck = gate_receipt.precheck_tool(tool["path"])
        if precheck is not None:
            verdict = gate_receipt.classify(precheck, list(rest))
            if verdict is not None and not verdict[1]:
                return Call("other", argv, name=tool["path"])  # the precheck form publishes nothing
        mode = effects.resolve_mode(reg, tool["path"], rest)
        if effects.RANK[mode["class"]] >= effects.RANK["external-publish"]:
            decl = mode.get("provenance")
            return Call("publish-body" if isinstance(decl, dict) else "publish-other", argv, name=tool["path"],
                        mode=mode["name"], decl=decl, rest=rest, replay_tools=tool["replay_tools"])
        return Call("read" if mode["class"] == "read" else "other", argv, name=tool["path"])
    outside = effects.classify_outside(argv, reg)
    if outside is None:
        return Call("other", argv)
    if outside.read:
        return Call("read", argv, name=outside.family)
    if effects.RANK[outside.klass] < effects.RANK["external-publish"]:
        return Call("other", argv, name=outside.family)
    entry = next(o for o in reg["outside"] if o["family"] == outside.family)
    decl = entry.get("provenance")
    programs = set(entry["programs"]) | (GH_PROGRAMS if "gh" in entry["programs"] else set())
    start = next((i for i, t in enumerate(argv) if Path(t).name in programs), 0)
    return Call("publish-body" if isinstance(decl, dict) else "publish-other", argv, name=entry["family"],
                decl=decl, rest=argv[start + 1:], replay_tools=entry["replay_tools"])


def _normalize(argv: list[str]) -> list[str]:
    argv = shell_parse.strip_invocation_prefix(list(argv), unwrap_shells=False)
    return [os.path.expanduser(t) if t == "~" or t.startswith("~/") else t for t in argv]


def _simple(command: str) -> list[shell_parse.SimpleCommand]:
    """The command's simple commands that have an argv, in order."""
    try:
        parsed = shell_parse.simple_commands(command)
    except (ValueError, shell_parse.NotOrdinary) as exc:
        raise Unparsed(str(exc)) from exc
    return [i for i in parsed if isinstance(i, shell_parse.SimpleCommand) and i.argv]


def _items(command: str, depth: int = 0) -> list[tuple[list[str], shell_parse.SimpleCommand, int]]:
    """(normalized argv, its simple command, its top-level position or -1 when
    read through a shell `-c` text) for every simple command. Raises Unparsed
    when any part does not parse."""
    out: list[tuple[list[str], shell_parse.SimpleCommand, int]] = []
    for top, item in enumerate(_simple(command)):
        drop = set(item.fd_candidates)
        argv = _normalize([w for i, w in enumerate(item.argv) if i not in drop])
        if argv and Path(argv[0]).name in SHELLS and len(argv) > 2 and argv[1] in ("-c", "-lc", "--command") \
                and depth < 3:
            out += [(a, i, -1) for a, i, _t in _items(argv[2], depth + 1)]
        else:
            out.append((argv, item, top if depth == 0 else -1))
    return out


@functools.lru_cache(maxsize=1)
def _names_pattern() -> re.Pattern:
    """The publisher names a command must spell for the step to look further."""
    try:
        reg = _registry()
        names: set[str] = set(GH_PROGRAMS)
        for tool in reg["tools"]:
            if any(isinstance(m.get("provenance"), dict) for m in tool["modes"]):
                names.add(Path(tool["path"]).name)
                names.update(e["task"] for e in tool["mise_tasks"])
        for tool in reg["tools"]:
            if tool.get("alias_of") and any(isinstance(m.get("provenance"), dict)
                                            for m in _effects().find_tool(reg, tool["path"])["modes"]):
                names.add(Path(tool["path"]).name)
        for entry in reg["outside"]:
            if isinstance(entry.get("provenance"), dict):
                names.update(entry["programs"])
    except Exception:  # noqa: BLE001 - a broken registry still checks every named publisher
        names = set(FALLBACK_NAMES)
    # A name may follow a `/` (a path to the program) but never precede one
    # (`tools/gh/...` names a directory, not gh).
    return re.compile(r"(?<![\w.-])(" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
                      + r")(?![\w/.-])")


def names_publisher(command: str) -> bool:
    return bool(_names_pattern().search(command))


def publish_calls(command: str) -> list[Call]:
    """Every simple command, classified (Unparsed when it does not parse)."""
    calls = []
    for index, (argv, item, top) in enumerate(_items(command)):
        call = _classify(argv)
        call.item, call.index, call.top = item, index, top
        calls.append(call)
    return calls


def structural(command: str) -> tuple[str, str] | None:
    """(reason, text) when a positively classified publish call breaks DJC 5's
    "alone in its command" rule (with the P7 allowance), else None. Recorded,
    never refused. A command that does not parse classifies nothing, so it
    records nothing (decision 25: its publisher is named only in its text).

    What it guards now that the step runs after the call (operator decisions
    34 and 35): anything that touches the body after the publisher (`POST &&
    echo x > body.md`, `POST; sed -i ... body.md`), whose body read here was
    never posted, and a second publisher in the same command (`POST_A &&
    POST_B`), whose body `decide` never reads, since it reads only the first
    publish call's. A writer before the publisher is recorded here too."""
    if not names_publisher(command):
        return None
    try:
        calls = publish_calls(command)
    except Unparsed:
        return None
    if not any(c.kind == "publish-body" for c in calls):
        return None
    others = [c for c in calls if c.kind not in ("cd", "read", "companion")]
    if len(others) > 1:
        names = sorted({Path(c.argv[0]).name for c in others if c.argv and c.kind != "publish-body"}) or ["another publish"]
        return ("body-unreadable", "the publishing call is not alone in its command (it shares it with "
                + ", ".join(names) + "); only cd, a registry read and head, tail, sort, uniq, cut, wc, grep, "
                "sed without -i or sleep may share it, so the body read here is the body posted")
    return None


# --------------------------------------------------------------------------
# The body (DJC 5).

def _heredocs(command: str) -> list[str]:
    """Every heredoc body in `command`, in order (as shell_parse masks them)."""
    bodies: list[str] = []
    search_from = 0
    while match := shell_parse.HEREDOC_START.search(command, search_from):
        line_end = command.find("\n", match.end())
        if line_end == -1:
            break
        delimiter, strip_tabs = match.group("delimiter"), bool(match.group("strip_tabs"))
        lines: list[str] = []
        cursor = line_end + 1
        while cursor <= len(command):
            nxt = command.find("\n", cursor)
            line = command[cursor:] if nxt == -1 else command[cursor:nxt]
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                search_from = len(command) if nxt == -1 else nxt + 1
                break
            lines.append(line.lstrip("\t") if strip_tabs else line)
            if nxt == -1:
                return bodies
            cursor = nxt + 1
        else:
            return bodies
        bodies.append("\n".join(lines) + "\n")
    return bodies


def _stdin(call: Call, command: str, cwd: Path, heredoc_index: dict) -> str:
    item = call.item
    if item is None:
        raise BodyUnreadable("stdin cannot be located")
    if item.sep_before in ("|", "|&"):
        raise BodyUnreadable("the body is piped into stdin")
    for op, target in item.redirects:
        if op == "<<":
            if call.top not in heredoc_index:
                raise BodyUnreadable("the heredoc feeding stdin cannot be read")
            return heredoc_index[call.top]
        if op == "<<<" and target is not None:
            return target + "\n"
        if op == "<" and target is not None:
            return _read_file(target, cwd)
    raise BodyUnreadable("the body is read from stdin with no heredoc on this command")


def _read_file(value: str, cwd: Path) -> str:
    if any(mark in value for mark in ("$(", "`", "<(")) or value == "$":
        raise BodyUnreadable("a substitution names the body file")
    path = Path(os.path.expanduser(value))
    path = path if path.is_absolute() else cwd / path
    try:
        if not path.is_file():
            raise BodyUnreadable(f"the body file {value} does not exist")
        if path.stat().st_size > BODY_MAX:
            raise BodyUnreadable(f"the body file {value} is over 1 MiB")
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise BodyUnreadable(f"the body file {value} is unreadable") from exc


def _literal(value: str) -> str:
    if any(mark in value for mark in ("$(", "`", "<(")) or value == "$":
        raise BodyUnreadable("a process or command substitution is in a body argument")
    return value


def _flag_values(rest: list[str], flags: list[str]) -> list[tuple[str, str]]:
    """(flag, value) for each body flag in `rest`, an unambiguous `--` prefix
    (argparse's abbreviation) and `--flag=value` included."""
    out: list[tuple[str, str]] = []
    longs = [f for f in flags if f.startswith("--")]
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "--":
            index += 1
            continue
        name, eq, inline = token.partition("=") if token.startswith("--") else (token, "", "")
        flag = name if name in flags else None
        if flag is None and name.startswith("--") and len(name) > 2:
            hits = [f for f in longs if f.startswith(name)]
            flag = hits[0] if len(hits) == 1 else None
        if flag is None and not token.startswith("--") and len(token) > 2 and token[:2] in flags \
                and token[:2] in FIELD_FLAGS | CURL_DATA | {"-b", "-t", "-c"}:
            out.append((token[:2], token[2:]))  # `-fbody=x`, `-dtext`: attached short value
            index += 1
            continue
        if flag is None:
            index += 1
            continue
        if eq:
            out.append((flag, inline))
            index += 1
        elif index + 1 < len(rest):
            out.append((flag, rest[index + 1]))
            index += 2
        else:
            index += 1
    return out


def body_of(call: Call, command: str, cwd: str | Path, heredocs: dict | None = None) -> str:
    """The author body a publish call would post (DJC 5), every body flag's
    text joined. Raises BodyUnreadable on a missing or oversized file, stdin
    from a pipe, or a substitution in a body argument."""
    cwd = Path(cwd)
    heredocs = heredocs if heredocs is not None else _heredoc_map(command)
    pieces: list[str] = []
    flags = list(call.decl["body"]) if isinstance(call.decl, dict) else []
    for flag, value in _flag_values(call.rest, flags):
        if flag in FIELD_FLAGS:
            key, eq, field = value.partition("=")
            if flag == "-F" and call.rest[:1] != ["api"]:
                # Pass-2 survivor 5: outside `gh api`, `-F` is gh's short
                # `--body-file` (pr/issue create and comment), so read its file,
                # whatever its name: `notes=draft.md` is a path there, not a field.
                pieces.append(_stdin(call, command, cwd, heredocs) if value == "-" else _read_file(value, cwd))
                continue
            if not eq or key not in ("body", "title"):
                continue
            if flag in ("-F", "--field") and field.startswith("@"):
                target = field[1:]
                pieces.append(_stdin(call, command, cwd, heredocs) if target == "-" else _read_file(target, cwd))
            else:
                pieces.append(_literal(field))
        elif flag in CURL_DATA:
            if flag != "--data-raw" and value.startswith("@"):
                target = value[1:]
                pieces.append(_stdin(call, command, cwd, heredocs) if target == "-" else _read_file(target, cwd))
            else:
                pieces.append(_literal(value))
        elif flag in FILE_FLAGS:
            text = _stdin(call, command, cwd, heredocs) if value == "-" else _read_file(value, cwd)
            if flag == "--input":
                try:
                    data = json.loads(text)
                except ValueError as exc:
                    raise BodyUnreadable("the --input file is not JSON") from exc
                if isinstance(data, dict):
                    text = "\n".join(str(data[k]) for k in ("title", "body") if isinstance(data.get(k), str))
                else:
                    text = ""
            pieces.append(text)
        else:
            pieces.append(_literal(value))
    return "\n\n".join(pieces)


def _heredoc_map(command: str) -> dict:
    """top-level position -> its heredoc body, in the order shell_parse reads `<<`."""
    bodies = _heredocs(command)
    out: dict = {}
    position = 0
    try:
        parsed = [i for i in shell_parse.simple_commands(command) if isinstance(i, shell_parse.SimpleCommand)]
    except (ValueError, shell_parse.NotOrdinary):
        return out
    top = 0
    for item in parsed:
        for op, _target in item.redirects:
            if op == "<<":
                if position < len(bodies) and item.argv:
                    out[top] = bodies[position]
                position += 1
        if item.argv:
            top += 1
    return out


# --------------------------------------------------------------------------
# The evidence index (step 4).

def index_root() -> Path:
    """Inside the precheck gate's store, under its store guard (pass-1 finding 10)."""
    override = os.environ.get(INDEX_ENV)
    if override:
        return Path(override)
    import gate_receipt  # noqa: PLC0415
    return gate_receipt.store_dir() / "provenance-index"


def index_dir(sid: str) -> Path:
    return index_root() / hashlib.sha256(sid.encode("utf-8")).hexdigest()[:32]


def prune_indexes(now: float | None = None) -> None:
    """Operator ruling Q19 (pass-2 survivor 7): delete every
    `provenance-index/*/index.json` older than `decision_row.CALL_TTL`, as
    `decision_row.prune_calls` prunes call files. `shadow.jsonl` is never
    touched. Every build saves its index, so only a session idle past the TTL
    loses one; resumed, it rebuilds from offset 0 (an `index` row while it
    warms)."""
    import decision_row  # noqa: PLC0415
    cutoff = (time.time() if now is None else now) - decision_row.CALL_TTL
    with contextlib.suppress(OSError), os.scandir(index_root()) as entries:
        for entry in entries:
            with contextlib.suppress(OSError):
                if not entry.is_dir(follow_symlinks=False):
                    continue
                path = os.path.join(entry.path, "index.json")
                if os.lstat(path).st_mtime < cutoff:
                    os.unlink(path)


def _shape_ok(item: dict) -> bool:
    import never_refuse_sample  # noqa: PLC0415
    return never_refuse_sample._shape_ok(item)


def _empty_file() -> dict:
    # `rev`: value digest -> [pos, msg, basename digest] from Read results
    # (3a); `wrote`: basename digests the session wrote (3a); `tu`: tool_use
    # id digest -> [pos, msg], never popped (pitch change 1).
    return {"inode": None, "size": 0, "offset": 0, "head": "", "pending": {}, "ev": {}, "lines": {}, "bash": {},
            "rev": {}, "wrote": {}, "tu": {}}


HEAD_BYTES = 4096


def _head(handle, length: int) -> str:
    """A digest of the first `length` bytes (at most HEAD_BYTES): a file
    truncated and rewritten in place, same inode and no smaller, is still seen."""
    handle.seek(0)
    return hashlib.sha256(handle.read(min(length, HEAD_BYTES))).hexdigest()[:16]


def _note_read(table: dict, key: str, pos: str, msg: str, base: str) -> None:
    """3a: as `_note`, per basename, so one written file never hides another."""
    seen = table.setdefault(key, [])
    mine = [e for e in seen if e[2] == base]
    if len(seen) < 16 and (not mine or (len(mine) == 1 and mine[0][1] != msg)):
        seen.append([pos, msg, base])


def _note(table: dict, key: str, pos: str, msg: str) -> None:
    """Keep the first occurrence and the first from another message (enough
    to answer "seen before `pos`, outside message `m`")."""
    seen = table.setdefault(key, [])
    if not seen or (len(seen) == 1 and seen[0][1] != msg):
        seen.append([pos, msg])


def _argv_digest(argv: list[str]) -> str:
    return digest("argv", json.dumps(argv))


#: bash(1) RESERVED WORDS, the full list.
BASH_RESERVED = frozenset({"!", "case", "coproc", "do", "done", "elif", "else", "esac", "fi", "for", "function",
                           "if", "in", "select", "then", "time", "until", "while", "{", "}", "[[", "]]"})
#: bash(1) SHELL BUILTIN COMMANDS; only `cd` may be credited.
BASH_BUILTINS = frozenset({
    ".", ":", "[", "alias", "bg", "bind", "break", "builtin", "caller", "cd", "command", "compgen", "complete",
    "compopt", "continue", "declare", "dirs", "disown", "echo", "enable", "eval", "exec", "exit", "export",
    "false", "fc", "fg", "getopts", "hash", "help", "history", "jobs", "kill", "let", "local", "logout",
    "mapfile", "popd", "printf", "pushd", "pwd", "read", "readarray", "readonly", "return", "set", "shift",
    "shopt", "source", "suspend", "test", "times", "trap", "true", "type", "typeset", "ulimit", "umask",
    "unalias", "unset", "wait"})
#: The only operators a credited command may hold: `&&` and redirections.
CREDIT_OPERATORS = frozenset({"&&", ">", ">>", ">|", "<", "<<", "<<<", "&>", "&>>", ">&", "<&", "<>"})
_CREDIT_PUNCTUATION = ";&|()<>\n"


def _shell_text(argv: list[str]) -> str | None:
    """A shell's `-c` text (`-c`, `-lc`, `-ec`, `--command`), else None."""
    for index, token in enumerate(argv[1:], 1):
        if token == "--command" or (token.startswith("-") and not token.startswith("--") and "c" in token[1:]):
            return argv[index + 1] if index + 1 < len(argv) else None
        if not token.startswith("-"):
            return None
    return None


def creditable(command: str, depth: int = 0) -> bool:
    """Survivors 1 and 2: whether a Bash call's exit 0 may be credited to it,
    read over the raw token stream, since `simple_commands` strips `!`, `if`
    and `fi`. Its operators are `&&` and redirections alone; no bash reserved
    word, no command substitution, no builtin but `cd`, no pipe, `;`,
    newline, `&` or `eval`. A shell's `-c` text is held to the same rule, and
    a shell with none (a script on stdin or in a file) credits nothing."""
    if depth > 3 or "\n" in command or "$(" in command or "`" in command:
        return False
    lexer = shlex.shlex(command, posix=True, punctuation_chars=_CREDIT_PUNCTUATION)
    lexer.whitespace_split = True
    lexer.commenters = ""
    head, target = True, False
    try:
        for token in lexer:
            if token and all(c in _CREDIT_PUNCTUATION for c in token):
                for op in shell_parse._split_operators(token):  # noqa: SLF001 - the same operator table
                    if op not in CREDIT_OPERATORS:
                        return False
                    head, target = (True, False) if op == "&&" else (head, True)
                continue
            if target:
                target = False
                continue
            if head and not shell_parse._ASSIGNMENT.match(token):  # noqa: SLF001
                if token in BASH_RESERVED or (token in BASH_BUILTINS and token != "cd"):
                    return False
                head = False
        items = _items(command)
        shells = _shell_argvs(command)
    except (ValueError, ProvenanceError):
        return False
    for argv, _item, _top in items:
        # After a wrapper (`env`, `timeout`, `sudo`) is stripped. `_items`
        # opens a plain `-c` text, so a shell still here has none it opened.
        if argv and ((argv[0] in BASH_BUILTINS and argv[0] != "cd") or Path(argv[0]).name in SHELLS):
            return False
    for argv in shells:
        text = _shell_text(argv)
        if text is None or not creditable(text, depth + 1):
            return False
    return True


def _shell_argvs(command: str) -> list[list[str]]:
    """The normalized argv of every top-level simple command that runs a shell."""
    out = []
    for item in _simple(command):
        argv = _normalize(list(item.argv))
        if argv and Path(argv[0]).name in SHELLS:
            out.append(argv)
    return out


def _ran_digests(command: str) -> list[str]:
    """The argv digests a Bash call in history credits (DJC 8): none unless
    `creditable` passes; then the whole command split and each simple
    command, every one of which ran, since `&&` is its only separator."""
    if not creditable(command):
        return []
    out: list[str] = []
    with contextlib.suppress(ValueError):
        out.append(_argv_digest(_normalize(shlex.split(command))))
    with contextlib.suppress(ProvenanceError):
        out += [_argv_digest(argv) for argv, _item, _top in _items(command)]
    return sorted(set(out))


#: 3b (E2T): the git read subcommands whose output counts for SHAs and files.
#: never_refuse_sample.GIT_READ without `grep` (git grep prints the working
#: tree's text, which the session may have written).
E2T_GIT = frozenset({"log", "status", "diff", "show", "rev-parse", "ls-files", "ls-tree", "ls-remote",
                     "cat-file", "blame", "describe", "merge-base", "shortlog", "for-each-ref"})
#: 3b: any of these makes the output the author's, not the repository's: a
#: format or template prints its own text, a search flag matches the author's
#: pattern, `--no-index` diffs any file, and rev-parse's quoting forms echo argv.
E2T_LONG = ("--format", "--pretty", "--jq", "--template", "--grep", "--author", "--committer",
            "--no-index", "--sq-quote", "--sq", "--parseopt")
E2T_SHORT = frozenset("qtSG")
#: A path-shaped token in output: 3b counts it for the file of a `path:line`.
PATH_TOKEN = re.compile(r"(?<![\w./-])([\w./-]+\.\w+)(?![\w/-])")


def _e2t_flag(token: str) -> bool:
    if token.startswith("--"):
        name = token.split("=", 1)[0]
        # git and gh accept an unambiguous prefix of a long option.
        return len(name) > 2 and any(flag.startswith(name) for flag in E2T_LONG)
    if token.startswith("-") and len(token) > 1:
        cluster = token[1:]
        return cluster[0] in E2T_SHORT or (cluster.isalpha() and any(c in E2T_SHORT for c in cluster))
    return False


def _e2t_call(argv: list[str]) -> bool:
    """3b: one git read subcommand or registry-`read` gh call, with no E2T flag."""
    if not argv:
        return False
    program = Path(argv[0]).name
    if program == "git":
        rest = argv[1:]
        while rest[:1] == ["-C"] and len(rest) > 1:
            rest = rest[2:]  # `-c` is not accepted: a config value can set a format
        if not rest or rest[0] not in E2T_GIT:
            return False
        return not any(_e2t_flag(t) for t in rest[1:])
    if program in GH_PROGRAMS:
        args = argv[1:]
        if args[:1] == ["search"]:
            return False
        if args[:1] == ["api"] and any(t.lstrip("/").startswith("search/") for t in args[1:]
                                       if not t.startswith("-")):
            return False
        if any(_e2t_flag(t) for t in args):
            return False
        outside = _effects().classify_outside(argv, _registry())
        return outside is not None and outside.read
    return False


def _e2t_echoes(argv: list[str]) -> bool:
    """`git rev-parse` prints a full-length hex argument back whether or not
    the object exists, so its argv literals never count."""
    rest = argv[1:] if argv and Path(argv[0]).name == "git" else []
    while rest[:1] == ["-C"] and len(rest) > 1:
        rest = rest[2:]
    return rest[:1] == ["rev-parse"]


def _e2t(items: list[tuple]) -> bool:
    """3b: the Bash call is E2T calls, `cd`, and pure filters in a pipeline."""
    found = False
    for argv, item, _top in items:
        program = Path(argv[0]).name if argv else ""
        if program == "cd" or (program in EVIDENCE_FILTERS and item.sep_before in ("|", "|&")):
            continue
        if not _e2t_call(argv):
            return False
        found = True
    return found


#: Bash redirect operators that write their target (3a).
WRITE_REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>", ">&", "<>"})


def _base(path: str) -> str:
    return digest("base", Path(path.rstrip("/")).name)


def _written(items: list[tuple]) -> list[str]:
    """3a: the basename digests a Bash call writes through `>`, `>>` or `tee`."""
    out: list[str] = []
    for argv, item, _top in items:
        for op, target in item.redirects:
            if op in WRITE_REDIRECTS and target and target != "/dev/null":
                out.append(_base(target))
        if argv and Path(argv[0]).name == "tee":
            out += [_base(a) for a in argv[1:] if not a.startswith("-")]
    return out


def _allowlisted(items: list[tuple]) -> bool:
    """DJC 3: every simple command is git, gh, a registry tool (directly,
    python3 or a mapped mise task) or a pure filter in a pipeline. `cd`
    prints nothing, so it never launders a value."""
    if not items:
        return False
    for argv, item, _top in items:
        program = Path(argv[0]).name if argv else ""
        if program in ("git", *GH_PROGRAMS) or program == "cd":
            continue
        if program in EVIDENCE_FILTERS and item.sep_before in ("|", "|&"):
            continue
        if _tool_call(argv) is not None:
            continue
        return False
    return True


def _resource_values(items: list[tuple]) -> set[tuple[str, str]]:
    """DJC 3's exception: values in a resource position whose exit 0 proves they exist."""
    out: set[tuple[str, str]] = set()
    for argv, _item, _top in items:
        if not argv:
            continue
        program = Path(argv[0]).name
        if program in GH_PROGRAMS and len(argv) > 1 and argv[1] == "api":
            rest, path, write = argv[2:], None, False
            index = 0
            while index < len(rest):
                token = rest[index]
                name = token.split("=", 1)[0]
                if name in ("-X", "--method"):
                    method = token.split("=", 1)[1] if "=" in token else (rest[index + 1] if index + 1 < len(rest)
                                                                           else "")
                    write = write or method.upper() != "GET"
                if name in ("-f", "-F", "--field", "--raw-field", "--input"):
                    write = True
                if name in VALUE_FLAGS_GH_API and "=" not in token:
                    index += 2
                    continue
                if not token.startswith("-") and path is None:
                    path = token
                index += 1
            if path and not write:
                out |= {v for v in evidence_values(path) if v[0] != "label"}
        elif program == "git":
            rest = argv[1:]
            while rest[:1] and rest[0] in ("-C", "-c"):
                rest = rest[2:]
            if not rest:
                continue
            sub, args = rest[0], rest[1:]
            if sub == "cat-file" and args[:1] in (["-e"], ["-t"]):
                objects = args[1:]
            elif sub == "rev-parse" and "--verify" in args:
                objects = [a for a in args if not a.startswith("-")]
            elif sub in ("show", "log"):
                objects = []
                for a in args:
                    if a == "--":
                        break
                    if not a.startswith("-"):
                        objects.append(a)
            else:
                continue
            for obj in objects:
                out |= {v for v in evidence_values(obj) if v[0] != "label"}
    return out


SED_RANGE = re.compile(r"^(\d+)(?:,(\d+))?p$")
GREP_LINE = re.compile(r"^([^\s:][^:]*):(\d+)[:-]")
BARE_LINE = re.compile(r"^(\d+)[:-]")
NUMBERED = re.compile(r"^\s*(\d+)[\t→]")


def _path_digests(path: str) -> list[str]:
    return [digest("path", s) for s in _path_suffixes(path)]


def _path_line_plan(items: list[tuple]) -> dict | None:
    """How this Bash call's output covers `path:line` (DJC 3): grep/rg -n
    output, `cat -n`, or `sed -n 'a,bp'`. Path digests only."""
    if len(items) != 1:
        return None
    argv = items[0][0]
    program = Path(argv[0]).name if argv else ""
    args = argv[1:]
    if program == "git" and args[:1] == ["grep"]:
        program, args = "grep", args[1:]
    if program in ("grep", "rg") and any(a == "-n" or (a.startswith("-") and not a.startswith("--") and "n" in a)
                                         or a == "--line-number" for a in args):
        files = [a for a in args if not a.startswith("-")][1:]
        single = files[0] if len(files) == 1 else None
        return {"mode": "grep", "single": _path_digests(single) if single else []}
    if program == "cat" and "-n" in args:
        files = [a for a in args if not a.startswith("-")]
        return {"mode": "numbered", "single": _path_digests(files[0])} if len(files) == 1 else None
    if program == "sed" and "-n" in args:
        rest = [a for a in args if a != "-n"]
        if len(rest) == 2 and SED_RANGE.match(rest[0]):
            m = SED_RANGE.match(rest[0])
            start = int(m.group(1))
            return {"mode": "range", "single": _path_digests(rest[1]),
                    "range": [start, int(m.group(2) or start)]}
    return None


def _add_range(state: dict, keys: list[str], start: int, end: int, pos: str, msg: str) -> None:
    for key in keys:
        ranges = state["lines"].setdefault(key, [])
        entry = [start, end, pos, msg]
        if entry not in ranges:
            ranges.append(entry)


def _result_text(content) -> str:  # noqa: ANN001 - transcript JSON
    if isinstance(content, list):
        return "\n".join(x.get("text", "") for x in content if isinstance(x, dict) and isinstance(x.get("text"), str))
    return content if isinstance(content, str) else ""


def _paths_ranges_from_output(text: str, plan: dict) -> list[tuple[list[str], int, int]]:
    found: dict[tuple, list[int]] = {}
    for line in text.splitlines():
        if plan["mode"] == "grep":
            m = GREP_LINE.match(line)
            if m and not plan["single"]:
                key, number = tuple(_path_digests(m.group(1))), int(m.group(2))
            else:
                m = BARE_LINE.match(line)
                if not m or not plan["single"]:
                    continue
                key, number = tuple(plan["single"]), int(m.group(1))
            found.setdefault(key, []).append(number)
        elif plan["mode"] == "numbered":
            m = NUMBERED.match(line)
            if m:
                found.setdefault(tuple(plan["single"]), []).append(int(m.group(1)))
    out = []
    for key, numbers in found.items():
        if plan["mode"] == "numbered":
            out.append((list(key), min(numbers), max(numbers)))
        else:
            out += [(list(key), n, n) for n in sorted(set(numbers))]
    return out


def _process_record(state: dict, record: dict) -> None:
    """Fold one transcript record into one file's index state."""
    message = record.get("message") if isinstance(record.get("message"), dict) else {}
    content = message.get("content")
    pos = str(record.get("timestamp") or "")
    rtype = record.get("type")
    if rtype == "assistant" and isinstance(content, list):
        msg = _msg_digest(message.get("id"))
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "tool_use" or not item.get("id"):
                continue
            name, data = item.get("name"), item.get("input") if isinstance(item.get("input"), dict) else {}
            tuid = digest("tuid", str(item["id"]))
            # Never popped: the publish's own position and message survive
            # its tool_result being folded (pitch change 1).
            state.setdefault("tu", {})[tuid] = [pos, msg]
            entry: dict = {"m": msg, "n": name}
            if name == "Bash":
                command = data.get("command") if isinstance(data.get("command"), str) else ""
                entry["bg"] = data.get("run_in_background") is True
                entry["a"] = _ran_digests(command)
                try:
                    items = _items(command)
                except ProvenanceError:
                    items = []
                for base in _written(items):
                    state["wrote"][base] = 1
                if items and _allowlisted(items):
                    resource = _resource_values(items)
                    lits = evidence_values(command)
                    entry["allow"] = True
                    entry["res"] = sorted(digest(*v) for v in resource)
                    entry["lit"] = sorted(digest(*v) for v in lits - resource)
                if items and _e2t(items):
                    # 3b: argv literals count, except what rev-parse echoes.
                    echoes = any(_e2t_echoes(argv) for argv, _item, _top in items)
                    entry["e2t"] = sorted(digest(*v) for v in evidence_values(command)
                                          if v[0] == "sha") if echoes else []
                plan = _path_line_plan(items) if items else None
                if plan:
                    entry["pl"] = plan
            elif name == "Read":
                path = data.get("file_path")
                if not isinstance(path, str):
                    continue
                entry["read"] = _path_digests(path)
                entry["base"] = _base(path)
                offset, limit = data.get("offset"), data.get("limit")
                entry["fallback"] = [offset if isinstance(offset, int) else 1,
                                     limit if isinstance(limit, int) else 2000]
            else:
                if name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
                    target = data.get("file_path") if name != "NotebookEdit" else data.get("notebook_path")
                    if isinstance(target, str) and target:
                        state["wrote"][_base(target)] = 1  # 3a
                entry = {"m": msg, "n": "other"}
            state["pending"][tuid] = entry
    elif rtype == "attachment":
        # harmonic-forge#1452: a PreToolUse hook replaced this call's input, so
        # the command recorded above never ran. Nothing is credited for it.
        hook = record.get("attachment")
        if isinstance(hook, dict) and hook.get("hookEvent") == "PreToolUse":
            try:
                reply = json.loads(str(hook.get("stdout") or ""))
            except ValueError:
                return  # not a hook reply, so it replaced nothing
            output = reply.get("hookSpecificOutput") if isinstance(reply, dict) else None
            if isinstance(output, dict) and "updatedInput" in output:
                state["pending"].pop(digest("tuid", str(hook.get("toolUseID") or "")), None)
    elif rtype == "user":
        origin = record.get("origin")
        if isinstance(origin, dict) and origin.get("kind") == "human":
            text = content if isinstance(content, str) else _result_text(content)
            for value in evidence_values(text, None):  # operator text: never capped
                _note(state["ev"], digest(*value), pos, "operator")
        if not isinstance(content, list):
            return
        results = [i for i in content if isinstance(i, dict) and i.get("type") == "tool_result"]
        for item in results:
            tuid = digest("tuid", str(item.get("tool_use_id") or ""))
            entry = state["pending"].pop(tuid, None)
            if entry is None or entry.get("n") == "other":
                continue
            if entry["n"] == "Bash" and not _shape_ok(item):
                raise Shape("a Bash tool result has a shape this index does not read")
            ok = item.get("is_error") is not True
            text = _result_text(item.get("content"))
            if entry["n"] == "Bash":
                for argv_digest in entry.get("a", []):
                    records = state["bash"].setdefault(argv_digest, [])
                    # The first 8 runs, plus the first exit-0 foreground run
                    # whatever the cap: failures that come first never evict
                    # the run a claim cites (pass-1 finding 9, R-0423).
                    if len(records) < 8 or (ok and not entry["bg"] and not any(r[2] and not r[3] for r in records)):
                        records.append([pos, entry["m"], ok, entry["bg"]])
                if not ok or entry["bg"]:
                    continue  # P4: a backgrounded call is never evidence
                if entry.get("allow"):
                    excluded = set(entry.get("lit", []))
                    for value in evidence_values(text):
                        d = digest(*value)
                        if d not in excluded:
                            _note(state["ev"], d, pos, entry["m"])
                    for d in entry.get("res", []):
                        _note(state["ev"], d, pos, entry["m"])
                if "e2t" in entry:
                    echoed = set(entry["e2t"])
                    for value in evidence_values(text):
                        if value[0] == "sha" and digest(*value) not in echoed:
                            _note(state["ev"], digest(*value), pos, entry["m"])
                    for path in set(PATH_TOKEN.findall(text)):
                        for suffix in _path_suffixes(_norm_path(path)):
                            _note(state["ev"], digest("pathfile", suffix), pos, entry["m"])
                plan = entry.get("pl")
                if plan and plan["mode"] == "range":
                    for d in plan["single"]:
                        ranges = state["lines"].setdefault(d, [])
                        ranges.append([plan["range"][0], plan["range"][1], pos, entry["m"]])
                elif plan:
                    for suffixes, start, end in _paths_ranges_from_output(text, plan):
                        _add_range(state, suffixes, start, end, pos, entry["m"])
            elif entry["n"] == "Read" and ok:
                info = record.get("toolUseResult")
                file = info.get("file") if isinstance(info, dict) and isinstance(info.get("file"), dict) else None
                if file and isinstance(file.get("startLine"), int) and isinstance(file.get("numLines"), int):
                    start, count = file["startLine"], file["numLines"]
                else:
                    numbers = [int(m.group(1)) for m in map(NUMBERED.match, text.splitlines()) if m]
                    start, count = (min(numbers), max(numbers) - min(numbers) + 1) if numbers \
                        else tuple(entry["fallback"])
                if count > 0:
                    _add_range(state, entry["read"], start, start + count - 1, pos, entry["m"])
                for value in evidence_values(text):  # 3a (E1W)
                    _note_read(state["rev"], digest(*value), pos, entry["m"], entry["base"])


#: Only lines naming one of these are parsed: nothing else can hold evidence.
#: `updatedInput` is bare: it sits inside a hook record's escaped `stdout`.
_LINE_KEYS = ('"tool_use"', '"tool_result"', '"human"', "updatedInput")


def _scan(path: Path, state: dict, deadline: float | None) -> bool:
    """Fold `path` from `state["offset"]` into `state`. False when the deadline
    stopped it (the offset then names the end of the last line folded)."""
    try:
        info = path.stat()
    except FileNotFoundError:
        return True
    with path.open("rb") as handle:
        if state.get("inode") != info.st_ino or info.st_size < state.get("offset", 0) \
                or (state.get("offset") and _head(handle, state["offset"]) != state.get("head")):
            state.clear()
            state.update(_empty_file())
            state["inode"] = info.st_ino
        handle.seek(state["offset"])
        count = 0
        for raw in handle:
            if not raw.endswith(b"\n"):
                break  # a partial line: the writer is mid-append
            count += 1
            if deadline is not None and count % 256 == 0 and time.monotonic() > deadline:
                return False
            line = raw.decode("utf-8", errors="replace")
            if any(key in line for key in _LINE_KEYS):
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):  # pass-1 finding 9: skip the line, the offset advances
                    record = None
                if isinstance(record, dict):
                    _process_record(state, record)
            state["offset"] += len(raw)
            if state["offset"] - len(raw) < HEAD_BYTES:
                state["head"] = _head(handle, state["offset"])
                handle.seek(state["offset"])
        state["size"] = info.st_size
    return True


def transcript_files(transcript_path: str | Path, agent_id: str | None = None) -> list[Path]:
    """The main transcript and every subagent transcript beside it (P1)."""
    main = Path(transcript_path)
    sub = main.with_suffix("") / "subagents"
    files = [main] + [Path(p) for p in sorted(glob.glob(str(sub / "*.jsonl")))]
    if agent_id:
        own = sub / f"agent-{agent_id}.jsonl"
        if own not in files:
            files.append(own)
    return files


@contextlib.contextmanager
def _locked(directory: Path, deadline: float | None):  # noqa: ANN201 - a context manager
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a+") as handle:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if deadline is not None and time.monotonic() > deadline:
                    raise Deadline("the evidence index is locked by another call") from None
                time.sleep(0.02)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _over_cap(directory: Path) -> bool:
    """Survivor 6: index.json is over INDEX_MAX, by `stat`, before any load."""
    try:
        return (directory / "index.json").stat().st_size > INDEX_MAX
    except OSError:
        return False


def _load(directory: Path) -> dict:
    try:
        data = json.loads((directory / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict) or data.get("v") != INDEX_VERSION or not isinstance(data.get("files"), dict):
        data = {"v": INDEX_VERSION, "files": {}, "prompts": {}}
    data.setdefault("prompts", {})
    return data


def _save(directory: Path, data: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".index-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, separators=(",", ":"))
        os.replace(tmp, directory / "index.json")
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def build_index(sid: str, transcript_path: str | Path, agent_id: str | None, deadline: float | None) -> dict:
    """The session's index, advanced to the end of every transcript file. At
    the deadline it saves the offsets reached and raises IndexWarming (P5a)."""
    directory = index_dir(sid)
    with _locked(directory, deadline):
        if _over_cap(directory):  # skip the load and the save
            raise IndexTooLarge(f"the evidence index is over {INDEX_MAX} bytes")
        data = _load(directory)
        complete = True
        for path in transcript_files(transcript_path, agent_id):
            key = digest("file", str(path))
            state = data["files"].setdefault(key, _empty_file())
            if not _scan(path, state, deadline):
                complete = False
                break
        _save(directory, data)
    if not complete:
        raise IndexWarming("the evidence index is warming")
    return data


def record_prompt(payload: dict) -> bool:
    """Step 9 (UserPromptSubmit): record the digests of the current prompt's
    values under its `prompt_id`, only for a prompt that passes R-0117's
    envelope test (batch_provenance). True when a record was written."""
    import batch_provenance  # noqa: PLC0415
    prompt, sid = payload.get("prompt"), payload.get("session_id")
    if not isinstance(prompt, str) or not prompt.strip() or not isinstance(sid, str) or not sid:
        return False
    if batch_provenance.refusal_reason(prompt, 0) is not None:
        return False
    key = digest("prompt", str(payload.get("prompt_id") or hashlib.sha256(prompt.encode()).hexdigest()))
    directory = index_dir(sid)
    with _locked(directory, time.monotonic() + 3.0):
        if _over_cap(directory):
            return False
        data = _load(directory)
        data["prompts"][key] = sorted({digest(*v) for v in evidence_values(prompt, None)})
        _save(directory, data)
    return True


# --------------------------------------------------------------------------
# The check (step 5).

def _seen(entries: list, exclude: str | None, before: str | None) -> bool:
    for pos, msg in entries:
        if (exclude is None or msg != exclude) and (before is None or pos < before):
            return True
    return False


def _seen_key(key: str, index: dict, message_id: str | None, before: str | None, written: set) -> bool:
    """A digest in operator text, in qualifying tool output, or in a Read of a
    file whose basename the session never wrote (3a)."""
    if any(key in digests for digests in index.get("prompts", {}).values()):
        return True
    for f in index["files"].values():
        if _seen(f["ev"].get(key, []), message_id, before):
            return True
        for pos, msg, base in f.get("rev", {}).get(key, []):
            if base not in written and (message_id is None or msg != message_id) \
                    and (before is None or pos < before):
                return True
    return False


def _verified(value: Value, index: dict, message_id: str | None, before: str | None = None) -> bool:
    files = index["files"].values()
    written = {base for f in files for base in f.get("wrote", {})}
    if value.kind == "path":
        path, _, span = value.value.rpartition(":")
        start, _, end = span.partition("-")
        key = digest("path", path)
        ranges = [r for f in files for r in f["lines"].get(key, [])
                  if (message_id is None or r[3] != message_id) and (before is None or r[2] < before)]
        if all(any(r[0] <= int(line) <= r[1] for r in ranges) for line in (start, end)):
            return True
        # 3c (E3): the same citation in evidence; 3b (E2T): the file in git/gh output.
        return (_seen_key(digest("pathcite", value.value), index, message_id, before, written)
                or _seen_key(digest("pathfile", path), index, message_id, before, written))
    return _seen_key(digest(value.kind, value.value), index, message_id, before, written)


def _seen_in_message(value: Value, index: dict, message_id: str | None) -> bool:
    if not message_id or value.kind == "path":
        return False
    key = digest(value.kind, value.value)
    return any(msg == message_id for f in index["files"].values() for _pos, msg in f["ev"].get(key, []))


def unmatched_values(body: str, index: dict, message_id: str | None, before: str | None = None,
                     values: list[Value] | None = None) -> list[Value]:
    """DJC 2/3: each value the body cites that no evidence outside the
    publishing call's own message (P2) verifies. `values`: the body's values
    already extracted, so they are extracted once (survivor 5)."""
    found = extract_values(body) if values is None else values
    return [v for v in found if not _verified(v, index, message_id, before)]


RAN = re.compile(r"Ran:\s*`([^`]+)`")
#: R-0405 (survivor 4): the form names a URL or a comment id, never a bare token.
CARRIED = re.compile(r"carried forward, not re-run:\s*(?:https?://\S+"
                     r"|(?<![\w-])(?:issuecomment-|discussion_r|pullrequestreview-)?\d{6,}\b)")


def claims(body: str, kind: str | None, tool: str) -> list[tuple[str, str]]:
    """(label, item text) for each DJC 8 claim in the body, read after
    `strip_ansi`, as l2_post strips its narrative before posting (survivor 11)."""
    text = strip_ansi(strip_footer(body))
    lines = text.splitlines()
    out: list[tuple[str, str]] = []
    name = Path(tool).name
    tc = (name == "l1_post.py" and kind in ("sweep", "ready-for-l3", "ae-and-sweep"))
    if tc:
        # Pass-2 survivor 1, post-verdict P2: the publisher's own case reader,
        # imported and never restated: its case-section scoping and its Tier P
        # canonicalization (`P<n>` read as `TC<n>`, keyed on the body's own
        # write-tier ceiling), so every case l1_post accepts is a claim and
        # TC-prefixed prose outside the case section is not.
        from _sweep_tier import parse_write_tier  # noqa: PLC0415
        from l1_post import sweep_case_blocks  # noqa: PLC0415
        tier_p = parse_write_tier(text) == "P"
        for case, block in sweep_case_blocks(text, tier_p).items():
            out.append((f"TC{case}", block.rstrip("\n")))
    return out


def _ran_ok(command: str, index: dict, message_id: str | None, before: str | None) -> bool:
    """Survivor 11: a `Ran:` text matches on its whole-command digest only,
    never on one of its segments."""
    try:
        whole = [_argv_digest(_normalize(shlex.split(command)))]
    except ValueError:
        return False
    for argv_digest in whole:
        for f in index["files"].values():
            for pos, msg, ok, bg in f["bash"].get(argv_digest, []):
                if ok and not bg and (message_id is None or msg != message_id) and (before is None or pos < before):
                    return True
    return False


def unbacked_claims(body: str, kind: str | None, tool: str, index: dict, message_id: str | None,
                    before: str | None = None) -> list[str]:
    """DJC 8: each claim with no `Ran:` line matching a Bash call that exited 0
    and was not backgrounded (P4), and no carried-forward form."""
    out = []
    for label, item in claims(body, kind, tool):
        if CARRIED.search(item):
            continue
        commands = RAN.findall(item)
        if not any(_ran_ok(c, index, message_id, before) for c in commands):
            out.append(label)
    return out


def _own_use(index: dict, tool_use_id: str | None) -> tuple[str | None, str | None]:
    """(pos, msg) of the publishing call's own tool_use, from the map
    `_process_record` never pops (pitch change 1): at PostToolUse the call's
    tool_result may already be folded, so `pending` no longer holds it. (None,
    None) when the tool_use is not in the index yet."""
    if not tool_use_id:
        return None, None
    key = digest("tuid", tool_use_id)
    for f in index["files"].values():
        entry = f.get("tu", {}).get(key)
        if entry is not None:
            return entry[0], entry[1]
    return None, None


def _flag(rest: list[str], flag: str) -> str | None:
    found = None
    for i, token in enumerate(rest):
        if token == flag and i + 1 < len(rest):
            found = rest[i + 1]
        elif token.startswith(flag + "="):
            found = token.split("=", 1)[1]
    return found


@dataclasses.dataclass
class Refusal:
    """One decision's record: its cause (`reason`, "" on an allow), its call,
    and what a would-refuse found. Never a deny: nothing here refuses."""

    reason: str
    call: Call | None = None
    values: list[Value] = dataclasses.field(default_factory=list)
    claims: list[str] = dataclasses.field(default_factory=list)
    detail: str = ""
    same_message: bool = False
    #: Set when the body cites values or makes claims: `shadow_check` runs them.
    pending: Pending | None = None


@dataclasses.dataclass
class Pending:
    """The value and claim checks for one readable body (DJC 3, DJC 8)."""

    call: Call
    body: str
    kind: str | None
    sid: str
    transcript_path: str | None
    agent_id: str | None
    tool_use_id: str | None
    #: The body's values, extracted once in `decide` (survivor 5).
    values: list[Value] | None = None


def decide(command: str, sid: str, cwd: str, transcript_path: str | None, agent_id: str | None,
           tool_use_id: str | None) -> tuple[str | None, str | None, Refusal | None]:
    """(outcome, reason, record): (None, None, None) when no call is
    positively classified as a body publisher (decision 25: a publisher named
    only in the text records nothing); (WOULD_REFUSE, reason, Refusal) for a
    structural or body-location finding; otherwise ("allowed-provenance", None, record),
    with `record.pending` set when the body cites values or makes claims, for
    the caller's `shadow_check`. Nothing here refuses and no evidence index is
    built here."""
    if not names_publisher(command):
        return None, None, None
    problem = structural(command)
    calls = []
    with contextlib.suppress(Unparsed):
        calls = publish_calls(command)
    body_calls = [c for c in calls if c.kind == "publish-body"]
    if problem is not None:
        reason, text = problem
        call = body_calls[0] if body_calls else None
        return WOULD_REFUSE, reason, Refusal(reason, call, detail=text)
    if not body_calls:
        return None, None, None
    call = body_calls[0]
    where = Path(cwd)
    for c in calls[:call.index]:
        if c.kind == "cd" and len(c.argv) == 2 and "$" not in c.argv[1]:
            where = where / Path(c.argv[1]).expanduser()
    try:
        body = body_of(call, command, where)
    except BodyUnreadable as exc:
        return WOULD_REFUSE, "body-unreadable", Refusal("body-unreadable", call, detail=str(exc))
    allowed = Refusal("", call)  # the decision's call, for the row
    kind = _flag(call.rest, "--kind")
    values = extract_values(body)
    if values or claims(body, kind, call.name):
        allowed.pending = Pending(call, body, kind, sid, transcript_path, agent_id, tool_use_id, values)
    return "allowed-provenance", None, allowed


def publishes(command: str) -> list[Call]:
    """Survivors 7 and 8: one entry per publish the command makes, in order:
    each publish call, and `l1_post --kind ae-and-sweep` twice (it posts the
    AE and then the sweep). Empty when the command does not parse."""
    try:
        calls = publish_calls(command)
    except Unparsed:
        return []
    out: list[Call] = []
    for call in calls:
        if call.kind in ("publish-body", "publish-other"):
            out.append(call)
            if Path(call.name).name == "l1_post.py" and _flag(call.rest, "--kind") == "ae-and-sweep":
                out.append(call)
    return out


def shadow_check(pending: Pending, deadline: float) -> tuple[str, str | None, Refusal]:
    """The value and claim checks (DJC 3, DJC 8) against the session's
    evidence index (amendment item 3): ("allowed-provenance", None, record),
    or (WOULD_REFUSE, reason, Refusal) where unmatched values and unbacked
    claims merge, or where the index failed (its cause named). The caller
    records it and the call proceeds."""
    call, body, kind = pending.call, pending.body, pending.kind
    if time.monotonic() > deadline:
        return WOULD_REFUSE, "deadline", Refusal("deadline", call, detail="the deadline passed")
    if not pending.transcript_path:
        return WOULD_REFUSE, "index", Refusal("index", call, detail="the call carries no transcript")
    try:
        index = build_index(pending.sid, pending.transcript_path, pending.agent_id, deadline)
    except ProvenanceError as exc:
        return WOULD_REFUSE, exc.reason, Refusal(exc.reason, call, detail=str(exc))
    # Evidence must come from before the publish call (pitch change 1): its
    # own output, echoing the body, never verifies the body.
    before, message = _own_use(index, pending.tool_use_id)
    if before is None and message is None:
        # Survivor 12: with no resolved tool_use, the ordering and
        # same-message exclusions cannot hold, so nothing is checked without them.
        return WOULD_REFUSE, "fault", Refusal("fault", call, detail="the publishing call's tool_use_id is "
                                              "missing or not in the transcript")
    values = unmatched_values(body, index, message, before, pending.values)
    unbacked = unbacked_claims(body, kind, call.name, index, message, before)
    if not values and not unbacked:
        return "allowed-provenance", None, Refusal("", call)
    same = any(_seen_in_message(v, index, message) for v in values)
    return WOULD_REFUSE, "unmatched", Refusal("unmatched", call, values, unbacked, same_message=same)


def record_shadow(sid: str, refusal: Refusal, tool_use_id: str | None) -> None:
    """Amendment item 4: a would-refuse's unmatched values, unbacked claims
    and cause, appended to the session's `shadow.jsonl` beside its index: a local store,
    never `decisions.jsonl` (whose rows hold no value) and never forge."""
    call = refusal.call
    entry = {"ts": time.time(), "tuid": digest("tuid", tool_use_id) if tool_use_id else None,
             "tool": call.name if call is not None else None, "mode": call.mode if call is not None else None,
             "reason": refusal.reason, "values": [v.show() for v in refusal.values],
             "claims": list(refusal.claims), "same_message": refusal.same_message, "detail": refusal.detail}
    directory = index_dir(sid)
    directory.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8")
    fd = os.open(directory / SHADOW_FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def read_shadow(sid: str) -> list[dict]:
    """The session's shadow records, oldest first."""
    path = index_dir(sid) / SHADOW_FILE
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# --------------------------------------------------------------------------
# The harness (step 8).

def refuses(command: str, cwd: str | None, env_names) -> str | None:  # noqa: ANN001 - harness contract
    """The replay harness's command-sample layer: None, always. This step
    records and never denies (R1), so the sample bar is 0 refusals."""
    return None
