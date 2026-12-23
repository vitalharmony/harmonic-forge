#!/usr/bin/env python3
"""The Claude Code session's CURRENT model, shared by the tier hooks.

harmonic-forge#656. Tool-call payloads also carry `model` (seen on 2.1.353
and later), but these readers use the transcript because it records the model
that ran, so every hook that needs "which model is this session on" has to
reconstruct it. Before this module, `model_tier_gate.py` read only the
newest assistant `message.model`, which lags a `/model` switch by one turn:
an operator who runs `/model opus` and immediately resends a trigger would
still be read as Sonnet. The trigger check (`tier_model_trigger_check.py`),
the Stop backstop (`tier_model_stop_backstop.py`) and the edit gate all read
it here, so the three cannot disagree.

Resolution order (AC4):

1. The transcript tail, newest entry wins, among three shapes verified in
   real 2.1.270 transcripts:
   - `{"type":"attachment","attachment":{"type":"model","identity":{"modelId":
     "claude-opus-5[1m]", ...}}}` -- written when the model changes;
   - a user entry whose content is `<local-command-stdout>Set model to
     `Opus 5 (1M context)` for this session only</local-command-stdout>`.
     Older builds wrote the name in ANSI bold (`\\x1b[1m...\\x1b[22m`) instead
     of backticks; both are parsed. This is the only shape present in the
     instant between `/model` and the next prompt;
   - an assistant `message.model` (`claude-sonnet-5`), skipping
     `<synthetic>` and sidechain entries.
2. The model a `SessionStart` hook recorded from its payload
   (`record_session_model.py`), for a fresh session with no model-bearing
   transcript entry yet -- the `--model` launch flag case.
3. The launch model: `ANTHROPIC_MODEL`, then the nearest ancestor process
   argv `--model X` (the SessionStart payload carries no model in 2.1.270).
4. The effective settings `model`: project `.claude/settings.local.json`,
   project `.claude/settings.json`, then `~/.claude/settings.json`.

Returns None when nothing resolves. Claude Code only: Codex lanes
carry their model differently and are not covered by this module.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

SESSION_MODEL_DIR = Path.home() / ".cache" / "harmonic-forge" / "session_model"

_SET_MODEL_RE = re.compile(r"Set model to (?:`([^`]+)`|\x1b\[1m(.+?)\x1b\[22m)")
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_LOCAL_STDOUT = "<local-command-stdout>"


def _tail_lines(path: str, chunk_size: int = 65536, max_bytes: int = 4 << 20):
    """Yield lines from the end of a file backwards, in bounded chunks.

    harmonic-forge#314 (C4): this used `readlines()`, pulling the whole
    transcript into memory on every Edit/Write/MultiEdit call to use only
    the last model-bearing line. Local transcripts reach 107 MB, so that
    cost was paid on every code-writing tool call in a long session.

    Gives up after `max_bytes`. A transcript whose last 4 MB carries no
    model-bearing line then falls through to the caller's next source.

    Moved here from `model_tier_gate.py` (harmonic-forge#656), which imports
    it back, so there is one bounded reader rather than two.

    Linear in the bytes it reads (harmonic-forge#2040 pass 2): only each
    new chunk is split, and a partial line's pieces are held in a list and
    joined once, when the newline before it is found. Concatenating the
    held bytes onto every chunk and re-splitting them made one long line
    quadratic, which a `max_bytes=sys.maxsize` caller pays in full.
    """
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        # The pieces of a line whose head is in a chunk we have not read
        # yet, newest read first. Dropped, not yielded, if `max_bytes` ends
        # the read before that head.
        held: list[bytes] = []
        scanned = 0
        while position > 0 and scanned < max_bytes:
            read_size = min(chunk_size, position)
            position -= read_size
            scanned += read_size
            handle.seek(position)
            chunk = handle.read(read_size)
            if position > 0 and b"\n" not in chunk:
                held.append(chunk)
                continue
            parts = chunk.split(b"\n")
            if held:
                parts[-1] += b"".join(reversed(held))
                held = []
            if position > 0:
                held.append(parts[0])
                parts = parts[1:]
            for line in reversed(parts):
                if line.strip():
                    yield line.decode("utf-8", "replace")


def _text_content(message: dict) -> str | None:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = [b.get("text", "") for b in content
                 if isinstance(b, dict) and b.get("type") == "text"]
        return "".join(texts) if texts else None
    return None


def model_from_entry(entry: dict) -> str | None:
    """The model an individual transcript entry asserts, or None."""
    if not isinstance(entry, dict) or entry.get("isSidechain"):
        return None
    attachment = entry.get("attachment")
    if isinstance(attachment, dict) and attachment.get("type") == "model":
        model_id = (attachment.get("identity") or {}).get("modelId")
        if isinstance(model_id, str) and model_id:
            return model_id
    message = entry.get("message")
    if not isinstance(message, dict):
        return None
    if entry.get("type") == "user" or message.get("role") == "user":
        text = _text_content(message)
        # Anchored to the START of the content: a compaction summary or a
        # pasted transcript quoting "Set model to" is not a /model command.
        if text and text.lstrip().startswith(_LOCAL_STDOUT):
            match = _SET_MODEL_RE.search(text)
            if match:
                return (match.group(1) or match.group(2)).strip()
        return None
    model = message.get("model")
    if isinstance(model, str) and model and model != "<synthetic>":
        return model
    return None


def transcript_model(transcript_path: str) -> str | None:
    """The newest model-bearing transcript entry's model, or None."""
    if not transcript_path:
        return None
    try:
        for line in _tail_lines(transcript_path):
            if "model" not in line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            model = model_from_entry(entry)
            if model:
                return model
    except OSError:
        return None
    return None


_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def subagent_model(transcript_path: str | None, session_id: str | None,
                   agent_id: str | None) -> str | None:
    """The model of a subagent's newest response, from its own transcript, or None.

    A subagent's entries are sidechain entries, which `transcript_model` skips: the main
    transcript says nothing about which model a subagent runs on (harmonic-forge#1250).
    The file is `<project>/<session_id>/subagents/agent-<agent_id>.jsonl`. Never raises."""
    try:
        if not (transcript_path and session_id and agent_id
                and _AGENT_ID_RE.match(agent_id) and _AGENT_ID_RE.match(session_id)):
            return None
        path = Path(transcript_path).parent / session_id / "subagents" / f"agent-{agent_id}.jsonl"
        for line in _tail_lines(str(path)):
            if '"model"' not in line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            message = entry.get("message") if isinstance(entry, dict) else None
            model = message.get("model") if isinstance(message, dict) else None
            if (isinstance(model, str) and model and model != "<synthetic>"
                    and message.get("role") == "assistant"):
                return model
    except Exception:  # noqa: BLE001 -- a model read must never crash a hook
        return None
    return None


def record_path(session_id: str, record_dir: Path | None = None) -> Path | None:
    if not isinstance(session_id, str) or not _SESSION_ID_RE.match(session_id):
        return None
    return (record_dir or SESSION_MODEL_DIR) / session_id


def recorded_model(session_id: str | None, record_dir: Path | None = None) -> str | None:
    path = record_path(session_id or "", record_dir)
    if path is None:
        return None
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def _project_root(cwd: str) -> Path | None:
    if not cwd:
        return None
    current = Path(cwd).resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _settings_model(path: Path) -> str | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    model = data.get("model") if isinstance(data, dict) else None
    return model if isinstance(model, str) and model.strip() else None


def settings_model(cwd: str, home: Path | None = None) -> str | None:
    root = _project_root(cwd)
    candidates = []
    if root is not None:
        candidates += [root / ".claude" / "settings.local.json",
                       root / ".claude" / "settings.json"]
    candidates.append((home or Path.home()) / ".claude" / "settings.json")
    for path in candidates:
        model = _settings_model(path)
        if model:
            return model
    return None


def _proc_argv_parent(proc_root: str, pid: int) -> tuple[list[str], int]:
    with open(f"{proc_root}/{pid}/cmdline", "rb") as fh:
        argv = [a.decode(errors="replace") for a in fh.read().split(b"\0") if a]
    with open(f"{proc_root}/{pid}/status") as fh:
        parent = next((int(line.split()[1]) for line in fh
                       if line.startswith("PPid:")), 0)
    return argv, parent


def claude_pid(proc_root: str = "/proc", pid: int | None = None) -> int | None:
    """The nearest ancestor whose argv[0] basename is `claude`, or None.

    harmonic-forge#1211: argv[0], never `/proc/<pid>/exe`, which resolves to
    `versions/<n>` rather than anything named `claude`.
    """
    current = os.getpid() if pid is None else pid
    for _ in range(12):
        try:
            argv, parent = _proc_argv_parent(proc_root, current)
        except (OSError, ValueError):
            return None
        if argv and os.path.basename(argv[0]) == "claude":
            return current
        if parent <= 1:
            return None
        current = parent
    return None


def process_start(pid: int, proc_root: str = "/proc") -> str | None:
    """Field 22 of `/proc/<pid>/stat` (start time), which tells a reused PID apart."""
    try:
        with open(f"{proc_root}/{pid}/stat") as fh:
            stat = fh.read()
    except OSError:
        return None
    # comm (field 2) may hold spaces; the fields after it start past the last ')'.
    fields = stat[stat.rfind(")") + 2:].split()
    return fields[19] if len(fields) > 19 else None


def pointer_dir(record_dir: Path | None = None) -> Path:
    return (record_dir or SESSION_MODEL_DIR) / "by-pid"


def write_pointer(pid: int, transcript_path: str, model: str | None = None, *,
                  record_dir: Path | None = None, proc_root: str = "/proc") -> Path | None:
    """Record this Claude Code process's current transcript and resolved model.

    `model` is what this start recorded, so a second `/clear` before any
    prompt (a transcript with no model entry yet) still inherits it. Written
    to a temp file and renamed, so a reader never sees it half-written. Pointers are
    never deleted (harmonic-forge#1211 pass 2): a stale one is rejected by the
    start-time check, and deleting safely would need a lock.
    """
    start = process_start(pid, proc_root)
    if start is None or not transcript_path:
        return None
    path = pointer_dir(record_dir) / str(pid)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"transcript": transcript_path, "start": start,
                               "model": model}), encoding="utf-8")
    os.replace(tmp, path)
    return path


def predecessor_model(pid: int | None, *, record_dir: Path | None = None,
                      proc_root: str = "/proc") -> str | None:
    """The model of the transcript this process ran before a `/clear` or compaction.

    harmonic-forge#1211: a new session's model attachment lands after its
    first prompt, so the predecessor's newest entry is the current model.
    A pointer whose recorded start time differs from the live process is a
    reused PID and is ignored.
    """
    if pid is None:
        return None
    try:
        data = json.loads((pointer_dir(record_dir) / str(pid)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("start") != process_start(pid, proc_root):
        return None
    inherited = data.get("model")
    return (transcript_model(data.get("transcript") or "")
            or (inherited if isinstance(inherited, str) and inherited.strip() else None))


def launch_model(environ: dict | None = None, proc_root: str = "/proc",
                 pid: int | None = None) -> str | None:
    """The model a session was launched with, when nothing has recorded it yet.

    Measured 2026-09-14 (claude 2.1.270, `claude -p --model opus`): the
    `SessionStart` payload carries no `model` field, and a fresh session has no
    model-bearing transcript entry when its first `UserPromptSubmit` fires. So a
    lane launched with `--model opus` fell through to settings (`sonnet`) and was
    blocked on its first deep trigger. Read the launch instead: `ANTHROPIC_MODEL`,
    then the nearest ancestor process whose argv carries `--model X`/`--model=X`.
    """
    env = os.environ if environ is None else environ
    value = (env.get("ANTHROPIC_MODEL") or "").strip()
    if value:
        return value
    current = os.getpid() if pid is None else pid
    for _ in range(12):
        try:
            argv, parent = _proc_argv_parent(proc_root, current)
        except (OSError, ValueError):
            return None
        for i, arg in enumerate(argv):
            if arg == "--model" and i + 1 < len(argv) and argv[i + 1].strip():
                return argv[i + 1].strip()
            if arg.startswith("--model=") and arg[8:].strip():
                return arg[8:].strip()
        if parent <= 1:
            return None
        current = parent
    return None


def current_model(transcript_path: str | None, cwd: str | None,
                  session_id: str | None = None, *,
                  record_dir: Path | None = None,
                  home: Path | None = None) -> str | None:
    """See the module docstring for the order. Never raises."""
    try:
        return (transcript_model(transcript_path or "")
                or recorded_model(session_id, record_dir)
                or launch_model()
                or settings_model(cwd or "", home))
    except Exception:  # noqa: BLE001 -- a model read must never crash a hook
        return None


def family(model: str | None) -> str | None:
    """`claude-opus-5[1m]`, `Opus 5 (1M context)` and `opus` all give `opus`."""
    if not model:
        return None
    lowered = model.lower()
    for name in ("fable", "opus", "sonnet", "haiku"):
        if name in lowered:
            return name
    return None
