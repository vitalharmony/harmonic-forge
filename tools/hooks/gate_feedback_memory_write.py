#!/usr/bin/env python3
"""Refuse a new feedback memory that restates an existing rule (harmonic-forge#981).

PreToolUse on `Write|Edit|MultiEdit`. When a lane breaks protocol and is
corrected, the session tends to write a new `feedback_*.md` restating a rule
that already exists, instead of re-reading the rule and recording why it did
not fire (`tools/memory/capture_failure.py`, harmonic-forge#520). This hook
gates the CREATION of a feedback memory under the configured store on a
`rule_check:` frontmatter declaration:

* `rule_check: R-NNNN` that resolves in a rule registry -> deny, with the
  `capture_failure.py` command and the grep for the memory already pointing at
  that rule. There is no override.
* `rule_check: none (searched: <terms>)` -> allow, unless the file cites an
  R-ID that resolves anywhere but its `rule_check:` line, the description
  included (operator ruling 2, 2026-10-13; widened by the sticky-wicket reforge).
* ambiguous frontmatter (a key twice, a list or commented-out value, a bare
  `none`) in a file that may be a feedback memory (a `feedback_*` name, or the
  word "feedback" in its frontmatter) -> deny. One strict reader, `memory_promotion.GateFrontmatter`, decides
  for both this hook and Check 9.
* a MultiEdit that creates a file is replayed edit by edit, so the text
  checked is the text written.
* missing, or an `R-NNNN` that does not resolve -> deny, naming both forms.

What counts as creation: the path does not exist yet (including an `Edit` whose
`old_string` is empty, which creates the file), or a `Write` replaces an
existing file that was not a feedback memory. Edits of an existing feedback
memory pass, and so do `user`/`project`/`reference` memories. Any parse or
resolution failure exits silently: this hook gates an agent convenience, and a
crash here must never block an unrelated write.

Threat model (operator ruling, option A): good-faith sessions. Deliberate
evasion, such as YAML escapes or tags that spell "feedback" without the word,
is not caught. A Bash heredoc into the store is not seen here. `memory_lint.py`'s rule_check
check (AC6) reports such a file afterwards.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "memory"))

import memory_lint  # noqa: E402
import memory_promotion  # noqa: E402
from capture_failure import PRECHECK_RULES  # noqa: E402

TOOLS = {"Write", "Edit", "MultiEdit"}
_RULE_ID = re.compile(r"\bR-\d{4}\b")

#: The forge registry, resolved next to this file so it works in any checkout,
#: plus HRSE2's sibling registry (a disjoint ID set, `check_cross_registry.py`).
REGISTRIES = (
    _HERE.parent / "rules" / "registry.toml",
    Path.home() / "Harmonic_Projects/HRSE2/.claude/rules/registry.toml",
)


def rule_ids() -> set[str]:
    ids: set[str] = set()
    for reg in REGISTRIES:
        try:
            text = reg.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        ids |= set(re.findall(r'^id\s*=\s*"(R-\d{4})"', text, re.MULTILINE))
    return ids


def is_feedback(path: Path, text: str) -> bool:
    return memory_promotion.is_feedback_memory(path.name, text)


def _in_store(path: Path, store: Path) -> bool:
    try:
        path.resolve().relative_to(store.resolve())
    except (ValueError, OSError):
        return False
    return True


def new_text(tool: str, tool_input: dict, path: Path) -> str | None:
    """The file's text after this call, or None when the call creates nothing."""
    exists = path.exists()
    if tool == "Write":
        content = str(tool_input.get("content", ""))
        if not exists:
            return content
        try:
            old = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return None if is_feedback(path, old) else content
    if exists:
        return None
    if tool == "Edit":
        if tool_input.get("old_string", "") == "":
            return str(tool_input.get("new_string", ""))
        return None
    if tool == "MultiEdit":
        edits = tool_input.get("edits") or []
        if not edits or edits[0].get("old_string", "") != "":
            return None
        # Replay the edits exactly as MultiEdit applies them, so the text
        # checked is the text written. An edit MultiEdit itself would reject
        # (an empty or absent old_string) means nothing is written.
        text = str(edits[0].get("new_string", ""))
        for edit in edits[1:]:
            old_s, new_s = str(edit.get("old_string", "")), str(edit.get("new_string", ""))
            if not old_s or old_s not in text:
                return None
            text = text.replace(old_s, new_s) if edit.get("replace_all") else text.replace(old_s, new_s, 1)
        return text
    return None


def _store_grep(store: Path, rid: str) -> str:
    return f'grep -l "{rid}" {store}/feedback_*.md'


_KEY_FLAGS = '--tool <id> --class <class> --probe "…"'


def _key_flags(rid: str) -> tuple[str, str]:
    """The failure-key flags for the suggested command, and the line saying
    when they are required (harmonic-forge#1288)."""
    if rid in PRECHECK_RULES:
        return (f" {_KEY_FLAGS}",
                f"     The key flags are REQUIRED: {rid} is a precheck rule. One slip per record.\n")
    return (f" [{_KEY_FLAGS}]",
            "     The key flags are REQUIRED with --caught-by hook (or gate); optional otherwise.\n")


def _restates(rid: str, store: Path, why: str) -> str:
    flags, note = _key_flags(rid)
    return (
        f"Blocked (harmonic-forge#981): this new feedback memory {why} {rid}, "
        "an existing rule. A rule that exists and did not fire needs its failure "
        "recorded, not another memory. Instead:\n"
        f"  1. quote the rule: python3 ~/harmonic-forge/tools/rules/query_rules.py --id {rid}\n"
        "  2. record the failure: python3 ~/harmonic-forge/tools/memory/capture_failure.py "
        f'--caught-by <operator|self|hook> --rule-existed rule --rule-ref {rid} '
        f'--expected "…" --happened "…"{flags}\n'
        f"{note}"
        "  3. raise `instances:` on the memory already pointing at that rule "
        f"({_store_grep(store, rid)}) instead of writing a new one.\n"
        "There is no override. Writing the same memory through Bash is a protocol "
        "violation the memory fold reports."
    )


_SEARCH = ('grep -rn -i "<term>" ~/harmonic-forge/rules ~/harmonic-forge/3-lane-protocol.md '
           "~/harmonic-forge/tools/rules/registry.toml")


def _missing(detail: str) -> str:
    return (
        f"Blocked (harmonic-forge#981): a new feedback memory needs a `rule_check:` "
        f"frontmatter line ({detail}). Search the rules first: {_SEARCH}\n"
        "Then declare one of:\n"
        "  rule_check: R-NNNN                  (the rule exists: you will be routed to "
        "capture_failure.py instead)\n"
        "  rule_check: none (searched: <terms>)  (no rule covers it: the write is allowed)"
    )


def decide(tool: str, tool_input: dict, store: Path, ids: set[str]) -> str | None:
    """The deny message, or None to allow."""
    if tool not in TOOLS:
        return None
    raw = tool_input.get("file_path")
    if not raw:
        return None
    try:
        path = Path(str(raw)).expanduser()
    except RuntimeError:
        # harmonic-forge#1608 P3: an unknown `~user` is a literal relative
        # path to the tool, never under the absolute store.
        path = Path(str(raw))
    if not _in_store(path, store):
        return None
    text = new_text(tool, tool_input, path)
    if text is None:
        return None
    gate = memory_promotion.GateFrontmatter(text)
    if gate.errors and memory_promotion.may_be_feedback(path.name, text):
        # A file that may be a feedback memory must be readable by the strict
        # grammar; any other memory's YAML is its own business (AC3).
        return _missing("its frontmatter is ambiguous: " + "; ".join(gate.errors))
    if not is_feedback(path, text):
        return None
    if not gate.rule_check:
        return _missing("none found")
    rid = gate.rule_check.split()[0]
    if rid.upper().startswith("R-"):
        if rid in ids:
            return _restates(rid, store, "declares `rule_check:`")
        return _missing(f"`{rid}` is not a rule ID in any registry")
    # `none (searched: …)`: the whole file except the rule_check line itself
    # must cite no resolving rule (operator ruling 2; sticky-wicket: the
    # description is scanned too).
    # Only the frontmatter's own rule_check line is skipped; a body line that
    # merely starts with `rule_check:` is scanned like any other.
    lines = text.splitlines()
    rest = "\n".join(ln for i, ln in enumerate(lines)
                     if not (i < gate.frontmatter_lines and re.match(r"^rule_check:", ln)))
    cited = [r for r in dict.fromkeys(_RULE_ID.findall(rest)) if r in ids]
    if cited:
        return _restates(cited[0], store, "declares `rule_check: none` but cites")
    return None


def _learning_off() -> bool:
    """Whether instance.toml declares learning off (harmonic-forge#2158). Any fault here
    reads as on, so a broken setting never switches this hook off."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "settings"))
        import instance  # noqa: PLC0415
        return not instance.side_on("learning")
    except Exception:  # noqa: BLE001
        return False


def main() -> int:
    if _learning_off():
        sys.stdin.read()  # the caller is still writing it (harmonic-forge#2158)
        return 0
    try:
        payload = json.load(sys.stdin)
        tool = payload.get("tool_name", "")
        if tool not in TOOLS:
            return 0
        message = decide(tool, payload.get("tool_input") or {},
                         memory_lint.resolve_store(), rule_ids())
    except Exception:  # noqa: BLE001 -- never block an unrelated write on a hook fault
        return 0
    if message:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": message,
        }}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
