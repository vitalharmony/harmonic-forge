"""Hook-outcome extraction from a transcript segment (harmonic-forge#1644).

Deny shapes read (Scenario Trace hop 6, and the live transcripts of CLI
2.1.337-2.1.353):
- PreToolUse deny: a `tool_result` with `is_error` whose text carries
  `hook error:`, or a record whose `permissionDecision.source` is `hook`.
  Code Mode's inner calls are virtual (`isVirtual`, `repl_` ids) records of
  the same shape.
- REPL `refusedCalls`: the REPL `toolUseResult.refusedCalls` list (Code Mode
  docs, "Redact code output"); every string inside an entry is its text.
- REPL async dispatch (CLI 2.1.353): the REPL `tool_result` is only
  `(dispatched #N)` (`toolUseResult.asyncDispatched`), and the inner calls'
  refusals arrive later in an `attachment` of type `poll_events`, as a
  `<event kind="repl-eval" eval="N" status="settled">` envelope whose
  `<refused>` block lists `- "<Tool>", refused: "<text>"` lines (operator
  ruling 2, issuecomment-7876019482). Each is read as `refusedCalls` is.
- Stop block: an `attachment` of type `hook_blocking_error` (and the
  `stop_hook_summary` system record's `hookErrors`).
- UserPromptSubmit block: a `system` record whose
  `promptSubmitEnding.ending.kind` is `blocked_by_hook`.
- systemMessage: an `attachment` of type `hook_system_message`. The backstop
  (`tier_model_stop_backstop.py:767`) reports only this way.
A REPL's own `tool_result` text is never read as a deny: a script can print
anything.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_EVENT_RE = re.compile(r"<event\b([^>]*)>(.*?)</event>", re.S)
_REFUSED_RE = re.compile(r"<refused>(.*?)</refused>", re.S)
_REFUSED_LINE_RE = re.compile(r'^- "([^"\n]+)", refused: "(.*?)"\s*(?=^- "|\Z)', re.S | re.M)


@dataclass
class Event:
    """One hook outcome found in a transcript segment."""
    shape: str          # deny | refused | block | message | error
    text: str
    virtual: bool = False
    tool: str | None = None


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for item in value.values() for s in _strings(item)]
    if isinstance(value, list):
        return [s for item in value for s in _strings(item)]
    return []


def _block_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    return "\n".join(_strings(content))


def _tool_names(records: list[dict]) -> dict[str, str]:
    names: dict[str, str] = {}
    for record in records:
        if record.get("type") != "assistant":
            continue
        for block in (record.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                names[str(block.get("id"))] = str(block.get("name"))
    return names


def poll_refusals(attachment: dict) -> list[Event]:
    """One `refused` Event per refused call in a `poll_events` attachment's
    `repl-eval` envelopes. The envelope's `<result>` is script output and is
    never read."""
    found: list[Event] = []
    for envelope in attachment.get("envelopes") or []:
        for attrs, body in _EVENT_RE.findall(envelope if isinstance(envelope, str) else ""):
            if 'kind="repl-eval"' not in attrs:
                continue
            for block in _REFUSED_RE.findall(body):
                for tool, text in _REFUSED_LINE_RE.findall(block):
                    found.append(Event("refused", text, True, tool))
    return found


def events(records: list[dict]) -> list[Event]:
    """Every hook outcome and errored tool result in `records`."""
    names = _tool_names(records)
    found: list[Event] = []
    for record in records:
        kind = record.get("type")
        virtual = record.get("isVirtual") is True
        if kind == "user":
            content = (record.get("message") or {}).get("content")
            hook_denied = (record.get("permissionDecision") or {}).get("source") == "hook"
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    tool = names.get(str(block.get("tool_use_id")))
                    if not block.get("is_error"):
                        continue
                    text = _block_text(block)
                    shape = "deny" if (hook_denied or "hook error:" in text) else "error"
                    script = virtual or str(block.get("tool_use_id")).startswith("repl_")
                    found.append(Event(shape, text, script, tool))
            tool_result = record.get("toolUseResult")
            if isinstance(tool_result, dict) and isinstance(tool_result.get("refusedCalls"), list):
                for entry in tool_result["refusedCalls"]:
                    tool = entry.get("tool") or entry.get("name") if isinstance(entry, dict) else None
                    found.append(Event("refused", "\n".join(_strings(entry)), True,
                                       str(tool) if tool else None))
        elif kind == "attachment":
            attachment = record.get("attachment") or {}
            if not isinstance(attachment, dict):
                continue
            if attachment.get("type") == "hook_blocking_error":
                found.append(Event("block", "\n".join(_strings(attachment.get("blockingError")))))
            elif attachment.get("type") == "hook_system_message":
                found.append(Event("message", str(attachment.get("content") or "")))
            elif attachment.get("type") == "poll_events":
                found += poll_refusals(attachment)
        elif kind == "system":
            ending = (record.get("promptSubmitEnding") or {}).get("ending") or {}
            if isinstance(ending, dict) and ending.get("kind") == "blocked_by_hook":
                found.append(Event("block", str(ending.get("reason") or "")))
            if record.get("subtype") == "stop_hook_summary":
                for text in record.get("hookErrors") or []:
                    found.append(Event("block", str(text)))
    return found


def identify(text: str, guards: dict) -> str | None:
    """The guard whose known reason text appears in `text`, or None."""
    for name, spec in guards.items():
        if any(reason in text for reason in spec.get("reasons", [])):
            return name
    return None


def has_script(records: list[dict]) -> bool:
    """True when the segment holds a REPL call."""
    return "REPL" in _tool_names(records).values()
