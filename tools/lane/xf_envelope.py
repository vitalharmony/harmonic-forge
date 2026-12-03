#!/usr/bin/env python3
"""Cross-family envelope validators shared by preclose-check and the
sticky-wicket repeat fire (harmonic-forge#1736 AC3).

Lifted from `tools/gh/preclose_check.py` (harmonic-forge#1641, #1699), whose
behavior is unchanged: it imports these names back. Every refusal names its
caller through ``who`` ("preclose-check" by default, so preclose's messages
read exactly as before).

`require_sticky_envelope` is the repeat-fire check. It is tighter than
preclose's binding check, because a sticky verdict is read from the envelope
and clears a mechanical refusal (R-0371 `review-waiver`): one verify record,
`status: ok`, the Astra model, exactly one assumption verdict, a non-null
issue binding naming this issue, the issue's PR branch head, a call after the
round it covers, a call id never recorded before, and the sha256 of the brief
it read.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "hooks"))
# harmonic-forge#939: the Claude verify reviewer is accepted by the model-tier
# gate's reviewed family allowlist, not a second pin of its own.
from model_tier_gate import claude_model_is_high  # noqa: E402


def records(path: str, who: str = "preclose-check") -> list[dict]:
    """Every JSON object in the envelope file, in order (one per call record).
    Refuses an unreadable, empty or unparsable file."""
    try:
        text = Path(path).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise SystemExit(f"{who}: cross-family envelope is unreadable: {exc}")
    if not text:
        raise SystemExit(f"{who}: cross-family envelope is empty")
    decoder = json.JSONDecoder()
    envelopes = []
    index = 0
    while index < len(text):
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            break
        try:
            value, index = decoder.raw_decode(text, index)
        except ValueError:
            raise SystemExit(f"{who}: cross-family envelope is missing or unparsable")
        if not isinstance(value, dict):
            raise SystemExit(f"{who}: cross-family envelope is missing or unparsable")
        envelopes.append(value)
    return envelopes


def codex_verify_trace(native: object) -> bool:
    return (isinstance(native, list)
            and any(record.get("type") == "thread.started" for record in native if isinstance(record, dict))
            and any(isinstance(record, dict) and record.get("type") == "item.completed"
                    and isinstance(record.get("item"), dict)
                    and record["item"].get("type") == "agent_message" for record in native))


def claude_blocks(event: dict, kind: str) -> list[dict]:
    message = event.get("message")
    blocks = message.get("content") if isinstance(message, dict) else []
    return [block for block in blocks if isinstance(block, dict) and block.get("type") == kind] if isinstance(blocks, list) else []


def claude_verify_trace(native: object, verify_model: object) -> bool:
    # harmonic-forge#939: any high-tier Claude reviewer (Opus or Fable), since
    # the run passes `--model opus` and records the model its init reports.
    if (not isinstance(native, list) or not isinstance(verify_model, str)
            or not verify_model.startswith("claude-") or not claude_model_is_high(verify_model)):
        return False
    inits = [event for event in native if isinstance(event, dict)
             and event.get("type") == "system" and event.get("subtype") == "init"]
    if len(inits) != 1:
        return False
    init = inits[0]
    if (not isinstance(init.get("tools"), list) or init["tools"] != ["Glob", "Grep", "Read"]
            or init.get("mcp_servers") != [] or init.get("model") != verify_model):
        return False
    uses: set[str] = set()
    results: set[str] = set()
    for event in native:
        if not isinstance(event, dict):
            continue
        for block in claude_blocks(event, "tool_use"):
            if block.get("name") in {"Read", "Grep"} and isinstance(block.get("id"), str):
                uses.add(block["id"])
        for block in claude_blocks(event, "tool_result"):
            ident = block.get("tool_use_id")
            if isinstance(ident, str) and not block.get("is_error", False):
                results.add(ident)
    return bool(uses & results) and any(isinstance(event, dict) and event.get("type") == "result"
                                        and event.get("subtype") == "success"
                                        and isinstance(event.get("result"), str) for event in native)


def _verify_record_ok(item: dict) -> bool:
    """An `ok` record is a real verify call by the other family."""
    report = item.get("report")
    if not isinstance(report, dict) or not isinstance(report.get("assumptions"), list) or not report["assumptions"]:
        return False
    native = item.get("native")
    return not (item.get("posture") != "verify" or item.get("exit_code") != 0
                or item.get("caller_family") == item.get("target_family")
                or item.get("target_family") != item.get("family")
                or not ((item.get("family") == "codex" and codex_verify_trace(native))
                        or (item.get("family") == "claude"
                            and claude_verify_trace(native, item.get("verify_model")))))


def require_recorded(path: str, who: str = "preclose-check") -> None:
    """A recorded envelope must match a real call record, a fallback included
    (required, or run though not required: harmonic-forge#1641)."""
    envelopes = records(path, who)
    valid = True
    for item in envelopes:
        status = item.get("status")
        if not isinstance(status, str):
            valid = False
            break
        if status == "ok":
            if not _verify_record_ok(item):
                valid = False
                break
        elif not isinstance(item.get("exit_code"), int):
            valid = False
            break
    if not envelopes or not valid:
        raise SystemExit(f"{who}: cross-family envelope is missing or unparsable")


def digest(path: str, who: str = "preclose-check") -> str:
    """The sha256 of the envelope's canonical form (harmonic-forge#1641; made
    canonical by harmonic-forge#1699 AC4): each record as sorted, compact JSON,
    joined by newlines, so a whitespace-only change does not alter it."""
    canonical = "\n".join(json.dumps(record, sort_keys=True, separators=(",", ":"))
                          for record in records(path, who))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def stamp_epoch(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


_ISSUE_KEY = re.compile(r"^([A-Za-z])(\d{1,9})$")
_ISSUE_QUALIFIED = re.compile(r"^([\w.-]+/[\w.-]+)#(\d{1,9})$")


def normalized_issue(value: object) -> str | None:
    """`owner/repo#N` lowercased, or None: the same forms `attrib.normalize_issue`
    accepts (a qualified ref, or a prefix key resolved through
    `rules/lane-shorthand.md`), read here through the core shorthand parser so
    this core module imports no operator file (harmonic-forge#1524)."""
    if value is None or value == "":
        return None
    text = str(value).strip()
    # The number is compared as an integer, so `F001699` and `...#001699` are
    # issue 1699 (harmonic-forge#1699 pass 1).
    qualified = _ISSUE_QUALIFIED.match(text)
    if qualified:
        return f"{qualified.group(1)}#{int(qualified.group(2))}".lower()
    key = _ISSUE_KEY.match(text)
    if not key:
        return None
    import expand_lane_shorthand as els  # noqa: PLC0415
    doc = _HERE.parents[1] / "rules" / "lane-shorthand.md"
    repo, _account = els.parse_repo_prefixes(doc.read_text(encoding="utf-8")).get(
        key.group(1).upper(), ("", ""))
    repo = els.STRIP_MARKDOWN.sub("", repo).strip()
    return f"{repo}#{int(key.group(2))}".lower() if "/" in repo else None


def file_sha256(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def require_sticky_envelope(path: str, *, repo: str, issue: int, head_sha: str, after: float,
                            known_call_ids: set[str], astra_model: str, brief_sha256: str,
                            who: str = "sticky-receipt") -> dict:
    """harmonic-forge#1736 AC3: the one record a repeat-fire verdict is read
    from. Refuses anything but exactly one verify record with `status: ok`
    whose binding names this issue (never null), ``head_sha``, a call at or
    after ``after`` (epoch seconds of the round it covers), a call id not in
    ``known_call_ids``, and ``brief_sha256``; whose model is ``astra_model``;
    and whose report holds exactly one assumption verdict. A non-`ok` record is
    returned unjudged, so the caller can write AC6's `refused` entry for it."""
    envelopes = records(path, who)
    if len(envelopes) != 1:
        raise SystemExit(f"{who}: the envelope holds {len(envelopes)} records; a repeat-fire "
                         "verdict is one verify call (--families 2). Nothing recorded.")
    item = envelopes[0]
    binding = item.get("binding")
    if not isinstance(binding, dict):
        raise SystemExit(f"{who}: the envelope carries no `binding`; it was not written by "
                         "cross_family_call.sh with --out and --issue. Nothing recorded.")
    bound_issue = binding.get("issue")
    if bound_issue is None or normalized_issue(bound_issue) != normalized_issue(f"{repo}#{issue}"):
        raise SystemExit(f"{who}: the envelope is bound to issue {bound_issue!r}, not {repo}#{issue}; "
                         "run the call with --issue naming this issue. Nothing recorded.")
    if binding.get("head_sha") != head_sha:
        raise SystemExit(f"{who}: the envelope was made at head {str(binding.get('head_sha'))[:12]}, "
                         f"not this issue's PR branch head {head_sha[:12]}. Nothing recorded.")
    call = binding.get("call_id")
    if not isinstance(call, str) or not call.strip():
        raise SystemExit(f"{who}: the envelope carries no `binding.call_id`. Nothing recorded.")
    if call in known_call_ids:
        raise SystemExit(f"{who}: call {call} is already recorded (a sticky invocation or a "
                         "preclose pass); a repeat-fire verdict needs its own call. Nothing recorded.")
    called = stamp_epoch(binding.get("called_at"))
    if called is None or called < after:
        raise SystemExit(f"{who}: the envelope's call time {binding.get('called_at')!r} is missing, "
                         "unparsable, or before the round it covers. Nothing recorded.")
    if binding.get("brief_sha256") != brief_sha256:
        raise SystemExit(f"{who}: the envelope read a brief with sha256 "
                         f"{str(binding.get('brief_sha256'))[:12]}, not the given brief "
                         f"({brief_sha256[:12]}). Nothing recorded.")
    if item.get("status") != "ok":
        if not isinstance(item.get("status"), str) or not isinstance(item.get("exit_code"), int):
            raise SystemExit(f"{who}: cross-family envelope is missing or unparsable")
        return item
    if item.get("caller_family") != "claude" or not _verify_record_ok(item):
        raise SystemExit(f"{who}: the envelope is not a `--posture verify --caller claude` call "
                         "record. Nothing recorded.")
    if item.get("verify_model") != astra_model:
        raise SystemExit(f"{who}: the verdict came from {item.get('verify_model')!r}, not Astra "
                         f"({astra_model}); set CROSS_FAMILY_VERIFY_MODEL from "
                         "`resolve_model.py astra`. Nothing recorded.")
    assumptions = item["report"]["assumptions"]
    if len(assumptions) != 1 or not isinstance(assumptions[0], dict):
        raise SystemExit(f"{who}: the report holds {len(assumptions)} assumption verdicts; the "
                         "repeat-fire brief asks exactly one. Nothing recorded.")
    return item
