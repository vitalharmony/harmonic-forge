#!/usr/bin/env python3
"""The provenance check (harmonic-forge#1293): R-0386's enforcer.

A post's cited values and its claims must come from what the session saw. For
every call to an external-publish mode whose registry entry declares an author
body (`provenance = {body = [...]}` in tools/registry/effects.toml, DJC 5),
`decide` reads the body the call would publish and checks it against a
per-session evidence index built from the session's transcripts:

- **Values** (DJC 2): comment ids, SHAs, URLs, branch names in fixed contexts,
  `path:line` citations and labels presented as generated. Each must appear in
  the output of an earlier allowlisted Bash call (git, gh, a registry tool,
  directly, through python3 or a mapped mise task; pure filters in a pipeline)
  that exited 0 and was not backgrounded, or in a message the operator typed
  (DJC 3). A value that is literal in the producing command's own argv does
  not count, except in a resource position whose exit 0 proves it exists (a
  `gh api` GET path; the object of `git cat-file -e|-t`, `git rev-parse
  --verify`, `git show`, `git log`). A `path:line` is covered by a `Read`, by
  `grep -n`/`git grep -n`/`rg -n` output, or by `cat -n`/`sed -n` of the path.
- **Claims** (DJC 8): each sweep or ready-for-l3 `n. TCn` item, and the
  `**Result:**` line of an AE, an L2D (`l2_post --kind completion`) or an L3P
  (`post_lane_discussion --kind gate-result` under a PASS heading), carries a
  `Ran: \\`<command>\\`` line whose argv equals a Bash call that exited 0, or the
  `carried forward, not re-run: <link>` form.

Evidence produced in the publishing call's own assistant message never counts
(P2: a parallel sibling's result is not written yet), and a backgrounded call
is never evidence (P4). Not evidence either: `Write`/`Edit` inputs, `Read`
results for values, `<task-notification>` text, a subagent's final report.

The step fails closed (DJC 4): `deadline`, `shape`, `index`, `body-unreadable`
and `parse` each refuse, naming the cause. The publishing call must be alone
in its command; only `cd`, registry `read` commands and the P7 companions
(`head`, `tail`, `sort`, `uniq`, `cut`, `wc`, `grep`, `sed` without `-i`,
`sleep`) may share it.

The index (`~/.claude/state/provenance-index/<sha256(session)[:32]>/`, or
`PROVENANCE_INDEX_DIR`) holds per-file `{inode, size, offset}` for the main
transcript and its `subagents/*.jsonl`, and digests only: `sha256(kind|value)[:16]`
per value, argv digests per Bash call, and `path digest -> line ranges`. No
transcript text. It grows by byte offset; at the deadline it saves the offsets
it reached and raises `IndexWarming`, and the next call resumes there (P5a).

Residuals (named): a deliberate multi-step launder (post a scratch comment that
holds a value, then fetch it) leaves a transcript trail and passes. A label is
"presented as generated" only as `mechanism X` or a cell under a
`GENERATED_COLUMNS` header. A publisher reached through a name the command
text does not spell (a variable, an unregistered symlink) is not seen.

Harness: `refuses(command, cwd, env_names)` applies the structural rules only
(DJC 1(d)); `refuses_post(body)` joins a sampled post to its publishing
session (DJC 1(b)) under `PROVENANCE_TRANSCRIPTS` (default
`~/.claude/projects`) and value-checks its author input. No join raises.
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
for _extra in (HERE, FORGE_ROOT / "tools" / "hooks", FORGE_ROOT / "tools" / "registry"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

import shell_parse  # noqa: E402

INDEX_ENV = "PROVENANCE_INDEX_DIR"
TRANSCRIPTS_ENV = "PROVENANCE_TRANSCRIPTS"
POSTS_ENV = "PROVENANCE_POSTS_SAMPLE"
INDEX_VERSION = 1
BODY_MAX = 1024 * 1024
#: DJC 2: a table column whose cells are presented as generated.
GENERATED_COLUMNS = ("Verdict", "Mechanism", "Outcome", "Exit")
REASONS = ("unmatched", "deadline", "shape", "index", "body-unreadable", "parse", "fault")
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
#: registry denies only a command that names a body publisher (DJC 4).
FALLBACK_NAMES = ("l1_post.py", "l2_post.py", "post_comment.py", "post_lane_discussion.py", "gh_issue.py",
                  "post_lane1_issue.py", "l1-post", "l2-post", "post-comment", "lane-comment",
                  "gh-new-issue", "l1-issue", "gh", "gha", "gh-as", "curl", "wget")


class ProvenanceError(Exception):
    """A fail-closed cause; `reason` is one of REASONS."""

    reason = "fault"


class IndexWarming(ProvenanceError):
    reason = "index"


class Deadline(ProvenanceError):
    reason = "deadline"


class Shape(ProvenanceError):
    reason = "shape"


class BodyUnreadable(ProvenanceError):
    reason = "body-unreadable"


class Unparsed(ProvenanceError):
    reason = "parse"


class NoJoin(Exception):
    """refuses_post: the post joins no publishing call (DJC 1(b)); never an allow."""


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

    def add(kind: str, value: str) -> None:
        item = Value(kind, value)
        if item not in found:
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


def evidence_values(text: str) -> set[tuple[str, str]]:
    """Every (kind, value) a text can verify: the DJC 2 recognizers read
    liberally (any branch-shaped token, any digit run as a comment id, each
    SHA's 7-12 prefixes) so a body value matches the output that printed it."""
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
    scan = text[:LABEL_SCAN_MAX]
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

    @property
    def record_mode(self) -> str:
        return f"provenance:{self.mode or self.name}"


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
            return Call("other", argv)
        import gate_receipt  # noqa: PLC0415
        precheck = gate_receipt.precheck_tool(tool["path"])
        if precheck is not None:
            verdict = gate_receipt.classify(precheck, list(rest))
            if verdict is not None and not verdict[1]:
                return Call("other", argv)  # the precheck form publishes nothing
        mode = effects.resolve_mode(reg, tool["path"], rest)
        if effects.RANK[mode["class"]] >= effects.RANK["external-publish"]:
            decl = mode.get("provenance")
            return Call("publish-body" if isinstance(decl, dict) else "publish-other", argv, name=tool["path"],
                        mode=mode["name"], decl=decl, rest=rest, replay_tools=tool["replay_tools"])
        return Call("read" if mode["class"] == "read" else "other", argv)
    outside = effects.classify_outside(argv, reg)
    if outside is None:
        return Call("other", argv)
    if outside.read:
        return Call("read", argv)
    if effects.RANK[outside.klass] < effects.RANK["external-publish"]:
        return Call("other", argv)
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
    """(reason, text) when the command breaks DJC 4's parse rule or DJC 5's
    "alone in its command" rule (with the P7 allowance), else None."""
    if not names_publisher(command):
        return None
    try:
        calls = publish_calls(command)
    except Unparsed:
        return "parse", "the command does not parse, and it names a publisher whose body is checked"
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


def canonical(call: Call) -> list[str]:
    """The call's argv with every literal body value stored as its digest (DJC 6)."""
    flags = list(call.decl["body"]) if isinstance(call.decl, dict) else []
    literal_flags = {f for f in flags if f not in FILE_FLAGS}
    out: list[str] = []
    rest = list(call.rest)
    index = 0
    while index < len(rest):
        token = rest[index]
        name = token.split("=", 1)[0]
        if name in literal_flags or (token.startswith("--") and any(f.startswith(name) and len(name) > 2
                                                                    for f in literal_flags)):
            if "=" in token and token.startswith("--"):
                out.append(f"{name}=sha256:{hashlib.sha256(token.split('=', 1)[1].encode()).hexdigest()}")
                index += 1
                continue
            out.append(token)
            if index + 1 < len(rest):
                out.append("sha256:" + hashlib.sha256(rest[index + 1].encode()).hexdigest())
            index += 2
            continue
        out.append(token)
        index += 1
    return out


def fingerprint(call: Call, body: str) -> str:
    """DJC 6: sha256(json([tool path, mode name, canonical argv, sha256(body)]))."""
    blob = json.dumps([call.name, call.record_mode, canonical(call),
                       hashlib.sha256(body.encode("utf-8")).hexdigest()])
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# The evidence index (step 4).

def index_root() -> Path:
    override = os.environ.get(INDEX_ENV)
    return Path(override) if override else Path.home() / ".claude" / "state" / "provenance-index"


def index_dir(sid: str) -> Path:
    return index_root() / hashlib.sha256(sid.encode("utf-8")).hexdigest()[:32]


def _shape_ok(item: dict) -> bool:
    import never_refuse_sample  # noqa: PLC0415
    return never_refuse_sample._shape_ok(item)


def _empty_file() -> dict:
    return {"inode": None, "size": 0, "offset": 0, "head": "", "pending": {}, "ev": {}, "lines": {}, "bash": {}}


HEAD_BYTES = 4096


def _head(handle, length: int) -> str:
    """A digest of the first `length` bytes (at most HEAD_BYTES): a file
    truncated and rewritten in place, same inode and no smaller, is still seen."""
    handle.seek(0)
    return hashlib.sha256(handle.read(min(length, HEAD_BYTES))).hexdigest()[:16]


def _note(table: dict, key: str, pos: str, msg: str) -> None:
    """Keep the first occurrence and the first from another message (enough
    to answer "seen before `pos`, outside message `m`")."""
    seen = table.setdefault(key, [])
    if not seen or (len(seen) == 1 and seen[0][1] != msg):
        seen.append([pos, msg])


def _argv_digest(argv: list[str]) -> str:
    return digest("argv", json.dumps(argv))


def _ran_digests(command: str) -> list[str]:
    """The argv digests a `Ran:` line may match: the whole command split, and
    each simple command (DJC 8)."""
    out: list[str] = []
    with contextlib.suppress(ValueError):
        out.append(_argv_digest(_normalize(shlex.split(command))))
    with contextlib.suppress(ProvenanceError):
        out += [_argv_digest(argv) for argv, _item, _top in _items(command)]
    return sorted(set(out))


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
            entry: dict = {"m": msg, "n": name}
            if name == "Bash":
                command = data.get("command") if isinstance(data.get("command"), str) else ""
                entry["bg"] = data.get("run_in_background") is True
                entry["a"] = _ran_digests(command)
                try:
                    items = _items(command)
                except ProvenanceError:
                    items = []
                if items and _allowlisted(items):
                    resource = _resource_values(items)
                    lits = evidence_values(command)
                    entry["allow"] = True
                    entry["res"] = sorted(digest(*v) for v in resource)
                    entry["lit"] = sorted(digest(*v) for v in lits - resource)
                plan = _path_line_plan(items) if items else None
                if plan:
                    entry["pl"] = plan
            elif name == "Read":
                path = data.get("file_path")
                if not isinstance(path, str):
                    continue
                entry["read"] = _path_digests(path)
                offset, limit = data.get("offset"), data.get("limit")
                entry["fallback"] = [offset if isinstance(offset, int) else 1,
                                     limit if isinstance(limit, int) else 2000]
            else:
                entry = {"m": msg, "n": "other"}
            state["pending"][tuid] = entry
    elif rtype == "user":
        origin = record.get("origin")
        if isinstance(origin, dict) and origin.get("kind") == "human":
            text = content if isinstance(content, str) else _result_text(content)
            for value in evidence_values(text):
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
                    if len(records) < 8:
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


#: Only lines naming one of these are parsed: nothing else can hold evidence.
_LINE_KEYS = ('"tool_use"', '"tool_result"', '"human"')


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
                except ValueError:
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
        data = _load(directory)
        data["prompts"][key] = sorted({digest(*v) for v in evidence_values(prompt)})
        _save(directory, data)
    return True


# --------------------------------------------------------------------------
# The check (step 5).

def _seen(entries: list, exclude: str | None, before: str | None) -> bool:
    for pos, msg in entries:
        if (exclude is None or msg != exclude) and (before is None or pos < before):
            return True
    return False


def _verified(value: Value, index: dict, message_id: str | None, before: str | None = None) -> bool:
    files = index["files"].values()
    if value.kind == "path":
        path, _, span = value.value.rpartition(":")
        start, _, end = span.partition("-")
        key = digest("path", path)
        ranges = [r for f in files for r in f["lines"].get(key, [])
                  if (message_id is None or r[3] != message_id) and (before is None or r[2] < before)]
        return all(any(r[0] <= int(line) <= r[1] for r in ranges) for line in (start, end))
    key = digest(value.kind, value.value)
    if any(key in digests for digests in index.get("prompts", {}).values()):
        return True
    return any(_seen(f["ev"].get(key, []), message_id, before) for f in files)


def _seen_in_message(value: Value, index: dict, message_id: str | None) -> bool:
    if not message_id or value.kind == "path":
        return False
    key = digest(value.kind, value.value)
    return any(msg == message_id for f in index["files"].values() for _pos, msg in f["ev"].get(key, []))


def unmatched_values(body: str, index: dict, message_id: str | None, before: str | None = None) -> list[Value]:
    """DJC 2/3: each value the body cites that no evidence outside the
    publishing call's own message (P2) verifies."""
    return [v for v in extract_values(body) if not _verified(v, index, message_id, before)]


TC_ITEM = re.compile(r"^\s*(\d+)\.\s+(TC\d+)\b")
RESULT_LINE = re.compile(r"^\s*\*\*Result:\*\*")
RAN = re.compile(r"Ran:\s*`([^`]+)`")
CARRIED = re.compile(r"carried forward, not re-run:\s*\S+")


def claims(body: str, kind: str | None, tool: str) -> list[tuple[str, str]]:
    """(label, item text) for each DJC 8 claim in the body."""
    text = strip_footer(body)
    lines = text.splitlines()
    out: list[tuple[str, str]] = []
    name = Path(tool).name
    tc = (name == "l1_post.py" and kind in ("sweep", "ready-for-l3", "ae-and-sweep"))
    result = ((name == "l1_post.py" and kind in ("ae", "ae-and-sweep"))
              or (name == "l2_post.py" and kind == "completion")
              or (name == "post_lane_discussion.py" and kind == "gate-result"
                  and any(re.match(r"^#+ .*\bPASS\b", line) for line in lines)))
    if tc:
        starts = [i for i, line in enumerate(lines) if TC_ITEM.match(line)]
        for n, start in enumerate(starts):
            end = starts[n + 1] if n + 1 < len(starts) else len(lines)
            for i in range(start + 1, end):
                if re.match(r"^\s*(#|\d+\.\s)", lines[i]):
                    end = i
                    break
            out.append((TC_ITEM.match(lines[start]).group(2), "\n".join(lines[start:end])))
    if result:
        for i, line in enumerate(lines):
            if RESULT_LINE.match(line):
                end = i + 1
                while end < len(lines) and lines[end].strip() and not lines[end].lstrip().startswith(("#", "**Next")):
                    end += 1
                out.append(("**Result:** line", "\n".join(lines[i:end])))
                break
    return out


def _ran_ok(command: str, index: dict, message_id: str | None, before: str | None) -> bool:
    for argv_digest in _ran_digests(command):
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


def _own_message(index: dict, tool_use_id: str | None) -> str | None:
    if not tool_use_id:
        return None
    key = digest("tuid", tool_use_id)
    for f in index["files"].values():
        entry = f["pending"].get(key)
        if entry is not None:
            return entry["m"]
    return None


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
    reason: str
    call: Call | None = None
    fp: str | None = None
    values: list[Value] = dataclasses.field(default_factory=list)
    claims: list[str] = dataclasses.field(default_factory=list)
    detail: str = ""
    same_message: bool = False


def decide(command: str, sid: str, cwd: str, transcript_path: str | None, agent_id: str | None,
           tool_use_id: str | None, deadline: float) -> tuple[str | None, str | None, Refusal | None]:
    """(outcome, reason, refusal): (None, None, None) when no checked publish
    call is in the command; ("allowed-provenance", None, <the call's record>)
    when its body passes; ("refused-provenance", reason, Refusal) otherwise."""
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
        return "refused-provenance", reason, Refusal(reason, call, None, detail=text)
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
        return "refused-provenance", "body-unreadable", Refusal("body-unreadable", call, None, detail=str(exc))
    fp = fingerprint(call, body)
    allowed = Refusal("", call, fp)  # the decision's call, for the row
    kind = _flag(call.rest, "--kind")
    if not extract_values(body) and not claims(body, kind, call.name):
        return "allowed-provenance", None, allowed  # nothing cited, nothing claimed: no index needed
    if time.monotonic() > deadline:
        return "refused-provenance", "deadline", Refusal("deadline", call, fp, detail="the deadline passed")
    if not transcript_path:
        return "refused-provenance", "index", Refusal("index", call, fp, detail="the call carries no transcript")
    try:
        index = build_index(sid, transcript_path, agent_id, deadline)
    except ProvenanceError as exc:
        return "refused-provenance", exc.reason, Refusal(exc.reason, call, fp, detail=str(exc))
    message = _own_message(index, tool_use_id)
    values = unmatched_values(body, index, message)
    unbacked = unbacked_claims(body, kind, call.name, index, message)
    if not values and not unbacked:
        return "allowed-provenance", None, allowed
    same = any(_seen_in_message(v, index, message) for v in values)
    return "refused-provenance", "unmatched", Refusal("unmatched", call, fp, values, unbacked, same_message=same)


def refusal_text(refusal: Refusal, rid: str | None, key: str) -> str:
    """The deny text: every unmatched value and unbacked claim, the cause, the
    refusal id and the FORCE line."""
    call = refusal.call
    what = f"{call.name} {call.mode or ''}".strip() if call is not None else "this command"
    lines = [f"provenance check (harmonic-forge#1293, R-0386): {what} refused ({refusal.reason})."]
    if refusal.reason == "unmatched":
        lines.append("The body cites what no earlier tool output (git, gh or a registry tool, exit 0, not "
                     "backgrounded) and no operator message shows:")
        lines += [f"  - unmatched {v.show()}" for v in refusal.values]
        lines += [f"  - unbacked claim {c}: no `Ran: \\`<command>\\`` line names a Bash call that exited 0"
                  for c in refusal.claims]
        if refusal.same_message:
            lines.append("A value above appears only in this call's own assistant message: run the evidence "
                         "command in an earlier message, then post this call unchanged.")
        lines.append("Fetch each value in its own earlier call, then post this call unchanged.")
    elif refusal.reason == "index":
        lines.append(f"Index warming, retry this call unchanged ({refusal.detail}).")
    else:
        lines.append(f"Cause: {refusal.detail or refusal.reason}.")
    if rid:
        lines.append(f"Refusal id: {rid}. Only the operator can release this one call, by typing as a "
                     f"prompt's first line: FORCE {key} gate {rid}: <reason>")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# The harness (step 8).

def refuses(command: str, cwd: str | None, env_names) -> str | None:  # noqa: ANN001 - harness contract
    """The replay harness's command-sample layer: the structural rules only
    (DJC 1(d)); the sample has no files and no session."""
    problem = structural(command)
    return f"provenance {problem[0]}: {problem[1]}" if problem else None


def _transcripts_root() -> Path:
    override = os.environ.get(TRANSCRIPTS_ENV)
    return Path(override) if override else Path.home() / ".claude" / "projects"


def _posts_sample() -> Path:
    override = os.environ.get(POSTS_ENV)
    if override:
        return Path(override)
    import never_refuse_posts  # noqa: PLC0415
    return Path(never_refuse_posts.DEFAULT_OUT)


@functools.lru_cache(maxsize=1)
def _post_rows() -> dict:
    """body sha256 -> (repo, issue, kind) from the frozen posts sample, when present."""
    out: dict = {}
    with contextlib.suppress(OSError, ValueError):
        for line in _posts_sample().read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            out[row["body_digest"]] = (row["repo"], row["issue"], row["kind"])
    return out


@functools.lru_cache(maxsize=1)
def _publish_corpus(root: str) -> list[dict]:
    """Every body publish call in the transcripts: where it is and what it names."""
    pattern = _names_pattern()
    out: list[dict] = []
    files = sorted(glob.glob(str(Path(root) / "*" / "*.jsonl"))
                   + glob.glob(str(Path(root) / "*" / "*" / "subagents" / "*.jsonl")))
    for path in files:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line_no, line in enumerate(handle, 1):
                if '"Bash"' not in line or '"tool_use"' not in line or not pattern.search(line):
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                message = record.get("message") if isinstance(record, dict) else None
                if not isinstance(message, dict) or not isinstance(message.get("content"), list):
                    continue
                for item in message["content"]:
                    if not (isinstance(item, dict) and item.get("type") == "tool_use" and item.get("name") == "Bash"):
                        continue
                    command = (item.get("input") or {}).get("command")
                    if not isinstance(command, str):
                        continue
                    try:
                        calls = [c for c in publish_calls(command) if c.kind == "publish-body"]
                    except Unparsed:
                        continue
                    for call in calls[:1]:
                        out.append({"path": path, "line": line_no, "ts": str(record.get("timestamp") or ""),
                                    "tuid": str(item.get("id") or ""), "cwd": record.get("cwd") or "",
                                    "command": command, "call": call,
                                    "repo": _flag(call.rest, "--repo"), "issue": _flag(call.rest, "--issue"),
                                    "kind": _flag(call.rest, "--kind")})
    return out


def _files_before(path: str, line_no: int) -> dict:
    """path -> content as Write/Edit left it in this transcript before `line_no`."""
    files: dict[str, str] = {}
    with open(path, encoding="utf-8", errors="replace") as handle:
        for number, line in enumerate(handle, 1):
            if number >= line_no:
                break
            if '"Write"' not in line and '"Edit"' not in line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            message = record.get("message") if isinstance(record, dict) else None
            for item in (message or {}).get("content", []) if isinstance(message, dict) else []:
                if not isinstance(item, dict) or item.get("type") != "tool_use":
                    continue
                data = item.get("input") if isinstance(item.get("input"), dict) else {}
                target = data.get("file_path")
                if not isinstance(target, str):
                    continue
                if item.get("name") == "Write" and isinstance(data.get("content"), str):
                    files[target] = data["content"]
                elif item.get("name") == "Edit" and target in files:
                    old, new = data.get("old_string"), data.get("new_string")
                    if isinstance(old, str) and isinstance(new, str) and old:
                        files[target] = (files[target].replace(old, new) if data.get("replace_all")
                                         else files[target].replace(old, new, 1))
    return files


def _author_input(entry: dict) -> str | None:
    """The body the call read, rebuilt from the transcript, or None."""
    call, command, cwd = entry["call"], entry["command"], Path(entry["cwd"] or "/")
    written = None
    pieces: list[str] = []
    flags = list(call.decl["body"])
    heredocs = _heredoc_map(command)
    for flag, value in _flag_values(call.rest, flags):
        target = None
        if flag in FILE_FLAGS and value != "-":
            target = value
        elif flag in FIELD_FLAGS and value.partition("=")[2].startswith("@"):
            if value.partition("=")[0] not in ("body", "title"):
                continue
            target = value.partition("=")[2][1:]
        if target is not None and target != "-":
            if written is None:
                written = _files_before(entry["path"], entry["line"])
            path = Path(os.path.expanduser(target))
            path = path if path.is_absolute() else cwd / path
            if str(path) not in written:
                return None
            pieces.append(written[str(path)])
            continue
        try:
            single = dataclasses.replace(call, rest=[flag, value])
            pieces.append(body_of(single, command, cwd, heredocs))
        except BodyUnreadable:
            return None
    return "\n\n".join(pieces)


def _contained(author: str, posted: str) -> bool:
    def norm(text: str) -> str:
        return "\n".join(line.rstrip() for line in strip_footer(text).strip().splitlines())
    author_text = norm(author)
    return bool(author_text) and author_text in norm(posted)


@functools.lru_cache(maxsize=4)
def _session_index(main_path: str) -> dict:
    """An in-memory index of one session (main plus its subagents), no deadline."""
    data: dict = {"v": INDEX_VERSION, "files": {}, "prompts": {}}
    for path in transcript_files(main_path):
        state = _empty_file()
        _scan(path, state, None)
        data["files"][str(path)] = state
    return data


def _main_of(path: str) -> str:
    p = Path(path)
    if p.parent.name == "subagents":
        return str(p.parent.parent.with_suffix(".jsonl"))
    return path


def refuses_post(body: str) -> str | None:
    """DJC 1(b): join the sampled post to the call that published it (same
    repo and issue, same kind, its author input inside the posted body with the
    footer stripped), then value-check that author input against the evidence
    written before the call. No join raises (NoJoin)."""
    row = _post_rows().get(hashlib.sha256(body.encode("utf-8")).hexdigest())
    import never_refuse_posts  # noqa: PLC0415
    kind = never_refuse_posts.marker_fields(body)[0]
    repo, issue = (row[0], str(row[1])) if row else (None, None)
    for entry in _publish_corpus(str(_transcripts_root())):
        if entry["kind"] is not None and kind is not None and entry["kind"] != kind:
            continue
        if issue is not None and entry["issue"] != issue:
            continue
        if repo is not None and entry["repo"] is not None and entry["repo"].lower() != repo.lower():
            continue
        author = _author_input(entry)
        if author is None or not _contained(author, body):
            continue
        index = _session_index(_main_of(entry["path"]))
        message = _post_message(entry)
        values = unmatched_values(author, index, message, before=entry["ts"] or None)
        if values:
            return "provenance unmatched: " + ", ".join(v.kind for v in values[:5])
        return None
    raise NoJoin("the post joins no publishing call in the transcripts")


def _post_message(entry: dict) -> str | None:
    with open(entry["path"], encoding="utf-8", errors="replace") as handle:
        for number, line in enumerate(handle, 1):
            if number == entry["line"]:
                with contextlib.suppress(ValueError):
                    record = json.loads(line)
                    return _msg_digest((record.get("message") or {}).get("id"))
                return None
    return None
