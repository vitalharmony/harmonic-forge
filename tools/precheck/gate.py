#!/usr/bin/env python3
"""One gate (harmonic-forge#1291): the PreToolUse precheck gate on the effect
registry.

`decide(payload)` reads a Bash call, finds every simple command that runs a
registry tool with a precheck mode (directly, through `python3`, a shell `-c`
string, or a `mise run <task>` the registry maps in `mise_tasks`), and decides
each real run of a precheck mode:

- allow on a live, state-bound receipt for this exact call (`allowed-receipt`);
- allow on a usable `FORCE <KEY> gate <refusal-id>` grant bound to this tool,
  mode and argument fingerprint (`allowed-override`). The gate never spends
  it: the tool's own `consume()` does, as the real run starts;
- else deny, printing the exact precheck command, the fingerprint, a refusal
  id and the FORCE line that would release this one call (`refused`).

The precheck form itself is logged `precheck` and allowed. A session-less call
is decided in the fixed `no-session` bucket, never skipped. An outside family (`git push`, `gh pr merge`, ...) is logged
`guarded-elsewhere` and never refused here: its own hook decides it.

On the gate's own error, its internal 5 s deadline, or a command that does
not parse, the gate fails open and logs `error`: every precheck mode's tool
runs `consume()` itself, which still refuses (harmonic-forge#1291
sticky-wicket PATCH; the fail-closed paths guarded modes that no longer exist).

Every decision is one row of `decisions.jsonl` in the store: ts, outcome,
tool, mode, class, fp, session, tuid (the hashed `tool_use_id`, the join key
for the post-run outcome row, harmonic-forge#1448), exit, reason (`parse` or
`fault` on an `error` row). Never an argv token. A refusal also writes a
refusal record keyed by its id (never overwritten), which the FORCE gate line
binds to; that record holds the canonical argv so the FORCE receipt can echo
what the grant releases.

`refuses(command, cwd, env_names)` is the replay harness's layer function: the
store guard first, then the same classification with no session and no
store, so any real run of a precheck mode refuses.

The check form (harmonic-forge#1772) shows the hook's decision without being
the hook:

    gate.py check [--cwd DIR] -- '<bash command>'

prints one JSON object per gated simple command: tool, mode, class, run
(`real` or `precheck`), fingerprint, session (`CLAUDE_CODE_SESSION_ID` or
`no-session`), receipt (whether that session holds a live one), decision
(`ungated`, `precheck`, `allowed-receipt`, `allowed-override`, `refused`, or
`error`) and the precheck command it would print. Exit 0, or 2 on an error
object. It writes nothing: no decisions.jsonl row, no refusal record, no receipt.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
FORGE_ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(FORGE_ROOT / "tools" / "hooks"))
sys.path.insert(0, str(FORGE_ROOT / "tools" / "gh"))
sys.path.insert(0, str(FORGE_ROOT / "tools" / "registry"))

import decision_row  # noqa: E402
import gate_receipt as receipts  # noqa: E402
import shell_parse  # noqa: E402

PRECEDENT = ("Precedent: F1279 fold 2: H2529's refusal was right; its cost was a refusal "
             "that did not print this command.")
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
PYTHONS = re.compile(r"^python(?:3(?:\.\d+)?)?$")
REFUSAL_ID = re.compile(r"^[0-9a-f]{12}$")

class _Call:
    """One gated simple command: the registry tool, its argv, how it was spelled."""

    def __init__(self, tool: dict, argv: list[str], spelling: list[str], via_mise: dict | None):
        self.tool, self.argv, self.spelling, self.via_mise = tool, argv, spelling, via_mise


# --------------------------------------------------------------------------
# Finding the calls.

def _tool_for_program(token: str) -> dict | None:
    reg = receipts.registry()
    text = token.replace("${HOME}", str(Path.home())).replace("$HOME", str(Path.home()))
    text = os.path.expanduser(text)
    name = Path(text).name
    for tool in reg["tools"]:
        path = tool["path"]
        if text == path or text.endswith("/" + path) or (
                not path.endswith(".py") and "/" not in text and name == Path(path).name):
            return receipts.precheck_tool(path)
    return None


def _mise_call(argv: list[str]) -> _Call | None:
    if len(argv) < 3 or Path(argv[0]).name != "mise" or argv[1] not in ("run", "r"):
        return None
    task, rest = argv[2], argv[3:]
    if rest[:1] == ["--"]:
        rest = rest[1:]
    for tool in receipts.registry()["tools"]:
        for entry in tool.get("mise_tasks", []):
            if entry["task"] == task:
                found = receipts.precheck_tool(tool["path"])
                if found is None:
                    return None
                return _Call(found, [*entry["prefix"], *rest], ["mise", "run", task, "--"], entry)
    return None


def _normalize(argv: list[str]) -> list[str]:
    argv = shell_parse.strip_invocation_prefix(list(argv), unwrap_shells=False)
    # The shell expands a leading `~` before the tool sees it; so does the gate,
    # or the two would fingerprint different argv.
    return [os.path.expanduser(t) if t == "~" or t.startswith("~/") else t for t in argv]


def _direct_call(argv: list[str]) -> "_Call | None":
    """The gated call `argv` invokes directly (mise task, python script, or the
    tool itself), or None. Never a shell wrapper: that is recursion, below."""
    if not argv:
        return None
    mise = _mise_call(argv)
    if mise is not None:
        return mise
    program = Path(argv[0]).name
    if PYTHONS.match(program):
        index = 1
        while index < len(argv) and argv[index].startswith("-"):
            index += 1
        if index < len(argv):
            tool = _tool_for_program(argv[index])
            if tool is not None:
                return _Call(tool, argv[index + 1:], argv[:index + 1], None)
    tool = _tool_for_program(argv[0])
    if tool is not None:
        return _Call(tool, argv[1:], argv[:1], None)
    return None


def _detect(argv: list[str], depth: int) -> tuple[list[_Call], list[list[str]], bool]:
    """The gated calls one normalized argv makes (directly, or through a
    `sh -c` text), the non-gated argvs it holds, and whether it parsed."""
    if not argv:
        return [], [], True
    program = Path(argv[0]).name
    if program in SHELLS and len(argv) > 2 and argv[1] in ("-c", "-lc", "--command") and depth < 3:
        return _calls_in(argv[2], depth + 1)
    call = _direct_call(argv)
    return ([call], [], True) if call is not None else ([], [argv], True)


def _calls_in(command: str, depth: int = 0) -> tuple[list[_Call], list[list[str]], bool]:
    """(gated calls, other argvs, parsed).

    harmonic-forge#1461, second sticky-wicket REFORGE, refined at its pass 1:
    `shell_parse` marks each digit word ATTACHED to a following redirect
    operator (`2>f`, no whitespace; `fd_candidates`), which bash always reads
    as a file descriptor and removes before the program sees argv. The gate
    drops those words from the raw argv BEFORE invocation-prefix stripping, at
    any position, and that one reading is both detection and fingerprint. A
    spaced digit (`--issue 1461 > log`) is an argument and stays. Residual:
    shlex strips quotes, so a quoted `'2'>f` (an argument to bash) is also
    dropped; under the good-faith threat model that spelling is deliberate.
    A part that does not parse never discards a gated call found before it.
    """
    try:
        items = shell_parse.simple_commands(command)
    except (ValueError, shell_parse.NotOrdinary):
        return [], [], False
    calls: list[_Call] = []
    others: list[list[str]] = []
    for item in items:
        if not isinstance(item, shell_parse.SimpleCommand) or not item.argv:
            continue
        drop = set(item.fd_candidates)
        dropped = [w for i, w in enumerate(item.argv) if i not in drop]
        found, rest, ok = _detect(_normalize(dropped), depth)
        if not ok:
            return calls + found, others + rest, False
        calls += found
        others += rest
    return calls, others, True


# --------------------------------------------------------------------------
# The refusal text.

def _issue_key(argv: list[str]) -> str | None:
    repo = receipts._flag_value(argv, "--repo")
    issue = receipts._flag_value(argv, "--issue")
    if not repo or not issue or not issue.isdigit():
        return None
    try:
        import batch_auth  # noqa: PLC0415
        return batch_auth.issue_key(repo, int(issue))
    except Exception:  # noqa: BLE001 - no key is the placeholder, never an error
        return None


def precheck_command(call: _Call, mode: dict) -> str:
    """The exact precheck call, in the call's own spelling. A mise task that
    cannot carry the precheck form (its fixed prefix is a strip token, or the
    add token has a fixed position the task cannot reach) prints the python3
    form instead."""
    argv = receipts.precheck_argv(call.tool, mode, call.argv)
    form = mode["precheck_form"]
    spelling = call.spelling
    if call.via_mise is not None:
        fixed = call.via_mise["prefix"]
        if "add_at" in form or set(fixed) & set(form["strip"]):
            spelling = ["python3", str(FORGE_ROOT / call.tool["path"])]
        else:
            argv = argv[len(fixed):] if argv[:len(fixed)] == fixed else argv
    if not call.tool["path"].endswith(".py") and call.via_mise is not None:
        spelling = [str(FORGE_ROOT / call.tool["path"])]
    return shlex.join([*spelling, *argv])


def refusal_id(sid: str, tool: dict, mode: dict, fp: str, ts: float) -> str:
    return hashlib.sha256(f"{sid}|{tool['path']}|{mode['name']}|{fp}|{ts!r}".encode()).hexdigest()[:12]


def refusal_text(call: _Call, mode: dict, fp: str, rid: str | None, why: str = "") -> str:
    key = _issue_key(call.argv) or "<KEY>"
    lines = [f"precheck gate (harmonic-forge#1291): {call.tool['path']} {mode['name']} is a real "
             f"run with no live precheck receipt for these exact arguments at this state{why}.",
             "Run its precheck form first, then this call unchanged:",
             f"  {precheck_command(call, mode)}",
             f"Argument fingerprint: {fp[:12]}."]
    if rid:
        lines.append(f"Refusal id: {rid}. Only the operator can release this one call, by typing "
                     f"as a prompt's first line: FORCE {key} gate {rid}: <reason>")
    lines.append(PRECEDENT)
    return "\n".join(lines)


# --------------------------------------------------------------------------
# The store: decisions and refusal records.

def refusals_dir() -> Path:
    return receipts.store_dir() / "refusals"


def log(outcome: str, *, tool: str | None = None, mode: str | None = None, klass: str | None = None,
        fp: str | None = None, sid: str = "", now: float | None = None, tuid: str | None = None,
        exit: int | None = None, reason: str | None = None) -> int | None:
    """Record one gate row; the end offset of its line in `decisions.jsonl`
    (harmonic-forge#1770), or None when it was not written whole."""
    global _ROWS_LOGGED  # noqa: PLW0603 - counts rows only; harmonic-forge#1293
    _ROWS_LOGGED += 1
    return decision_row.record_gate(receipts.store_dir(), decision_row.row(
        outcome, tool=tool, mode=mode, klass=klass, fp=fp, sid=sid, tuid=tuid, exit=exit,
        reason=reason, now=now))


#: Rows `log` has written in this process. The provenance step reads it to
#: tell whether the precheck decision already wrote this call's join row.
_ROWS_LOGGED = 0


def _log_provenance(outcome: str, *, join: bool, **fields: object) -> None:
    """A provenance row (harmonic-forge#1293 ruling 4). It writes the call's
    join file only when the precheck decision wrote no row for this call, so
    the recorder keeps joining a precheck-gated run to the precheck's row."""
    row = decision_row.row(outcome, **fields)
    if join:
        decision_row.record_gate(receipts.store_dir(), row)
    else:
        decision_row.append(receipts.store_dir() / "decisions.jsonl", row)


def write_refusal(rid: str, sid: str, key: str | None, call: _Call, mode: dict, fp: str, ts: float) -> None:
    """Never overwritten: a later refusal never changes what an earlier id names."""
    _write_record(rid, {"id": rid, "session": sid, "key": key, "tool": call.tool["path"], "mode": mode["name"],
                        "fp": fp, "canonical": receipts.canonical(call.tool, mode, call.argv), "ts": ts})


def _write_record(rid: str, record: dict) -> None:
    """One refusal record, created once. The provenance step's record names
    its mode `provenance:<mode>` and its body fingerprint (harmonic-forge#1293
    DJC 6), so the FORCE gate line binds the same way for both layers."""
    path = refusals_dir() / f"{rid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileExistsError):
        with path.open("x", encoding="utf-8") as fh:
            json.dump(record, fh)


def read_refusal(rid: str) -> dict | None:
    if not REFUSAL_ID.match(rid or ""):
        return None
    try:
        data = json.loads((refusals_dir() / f"{rid}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("id") == rid else None


# --------------------------------------------------------------------------
# The decision.

def _decide_call(call: _Call, sid: str, cwd: str, deadline: float, *, store: bool,
                 tuid: str | None = None) -> str | None:
    found = receipts.classify(call.tool, call.argv)
    if found is None:
        return None
    mode, real = found
    if not real:
        if store:
            log("precheck", tool=call.tool["path"], mode=mode["name"], klass=mode["class"], sid=sid, tuid=tuid)
        return None
    if not store:
        # The harness has no store and no state: the fingerprint is the argv's alone.
        canon = json.dumps(receipts.canonical(call.tool, mode, call.argv))
        return refusal_text(call, mode, hashlib.sha256(canon.encode()).hexdigest(), None)
    fp = receipts.fingerprint(call.tool, mode, call.argv, cwd, deadline)
    if receipts.live_receipt(sid, fp) is not None:
        log("allowed-receipt", tool=call.tool["path"], mode=mode["name"], klass=mode["class"], fp=fp, sid=sid,
            tuid=tuid)
        return None
    if receipts.gate_grant_usable(call.tool, mode, call.argv, fp):
        log("allowed-override", tool=call.tool["path"], mode=mode["name"], klass=mode["class"], fp=fp, sid=sid,
            tuid=tuid)
        return None
    ts = time.time()
    rid = refusal_id(sid, call.tool, mode, fp, ts)
    write_refusal(rid, sid, _issue_key(call.argv), call, mode, fp, ts)
    end = log("refused", tool=call.tool["path"], mode=mode["name"], klass=mode["class"], fp=fp, sid=sid,
              tuid=tuid)
    # harmonic-forge#1770: shadow denial budget, read back from this refusal's
    # own row. Never changes the refusal: a raise reaching the outer `except`
    # below would turn it into an allow.
    with contextlib.suppress(Exception):
        import budget  # noqa: PLC0415
        budget.shadow_check(receipts.store_dir(), sid, call.tool["path"], mode["name"], mode["class"],
                            end=end)
    return refusal_text(call, mode, fp, rid)


def _cd_target(argv: list[str], cwd: str) -> str | None:
    if argv[:1] != ["cd"] or len(argv) != 2 or "$" in argv[1]:
        return None
    return str(Path(cwd) / Path(argv[1]).expanduser())


def _precheck_decide(command: str, sid: str, cwd: str, *, store: bool = True,
                     tuid: str | None = None) -> str | None:
    """The precheck gate's deny reason for one Bash command, or None
    (harmonic-forge#1291; moved here unchanged by harmonic-forge#1293)."""
    deadline = time.monotonic() + receipts.DEADLINE_S
    try:
        calls, others, parsed = _calls_in(command)
        if not parsed:
            if store:
                log("error", sid=sid, tuid=tuid, reason="parse")
            # harmonic-forge#1461: a later part that does not parse never
            # discards a gated call already found before it.
            if not calls:
                return None
        if store:
            import effects  # noqa: PLC0415
            for argv in others:
                found = effects.classify_outside(argv, receipts.registry())
                if found is not None and not found.read:
                    log("guarded-elsewhere", tool=found.family, klass=found.klass, sid=sid, tuid=tuid)
        current = cwd
        for item in shell_parse.simple_commands(command):
            if isinstance(item, shell_parse.SimpleCommand):
                target = _cd_target(list(item.argv), current)
                if target:
                    current = target
        where = current if len(calls) == 1 else cwd
        for call in calls:
            reason = _decide_call(call, sid, where, deadline, store=store, tuid=tuid)
            if reason:
                return reason
        return None
    except Exception:  # noqa: BLE001 - fail open: the tool's own consume() still refuses
        if store:
            with contextlib.suppress(Exception):
                log("error", sid=sid, tuid=tuid, reason="fault")
        return None


def decide_command(command: str, sid: str, cwd: str, *, store: bool = True,
                   tuid: str | None = None, transcript_path: str | None = None,
                   agent_id: str | None = None) -> str | None:
    """The deny reason for one Bash command, or None: the precheck decision,
    unchanged, then the provenance step (harmonic-forge#1293), which can only
    add a deny. The harness (`store=False`) scores the provenance layer
    through its own module, so it runs the precheck decision alone."""
    before = _ROWS_LOGGED
    reason = _precheck_decide(command, sid, cwd, store=store, tuid=tuid)
    if reason or not store:
        return reason
    return _provenance_decide(command, sid, cwd, tuid=tuid, transcript_path=transcript_path, agent_id=agent_id,
                              join=_ROWS_LOGGED == before)


# --------------------------------------------------------------------------
# The provenance step (harmonic-forge#1293).

PROVENANCE_DEADLINE_S = 3.0
PROVENANCE_PRECEDENT = ("Precedent: R-0386: two invented comment IDs (2026-10-10) and one wrong SHA "
                        "(2026-10-13) were posted from memory.")


def _provenance_decide(command: str, sid: str, cwd: str, *, tuid: str | None, transcript_path: str | None,
                       agent_id: str | None, join: bool = True) -> str | None:
    """Fails closed (DJC 4): any exception in the enforcing checks is a
    `refused-provenance` row with reason `fault`, and a deny. A refusal bound
    to a call may be released by a `FORCE <KEY> gate <id>` grant on its tool,
    `provenance:<mode>` and body fingerprint, which this step spends itself
    (DJC 6). The value and claim checks run in shadow (`provenance.SHADOW`):
    `_provenance_shadow` records what they would refuse and never denies."""
    deadline = time.monotonic() + PROVENANCE_DEADLINE_S
    try:
        import provenance  # noqa: PLC0415
        outcome, why, refusal = provenance.decide(command, sid, cwd, transcript_path, agent_id, tuid, deadline)
        if outcome is None:
            return None
        call = refusal.call if refusal is not None else None
        tool_name = call.name if call is not None else None
        mode = call.mode if call is not None else None
        if outcome == "allowed-provenance":
            if refusal is not None and refusal.pending is not None:
                _provenance_shadow(provenance, refusal, join=join, sid=sid, tuid=tuid, deadline=deadline)
                return None
            _log_provenance("allowed-provenance", join=join, tool=tool_name, mode=mode, klass="external-publish",
                            sid=sid, tuid=tuid)
            return None
        fp = refusal.fp
        if call is not None and fp is not None:
            tool_ref, mode_ref = {"path": call.name}, {"name": call.record_mode}
            if receipts.spend_gate_grant(tool_ref, mode_ref, call.rest, fp):
                _log_provenance("allowed-provenance-override", join=join, tool=tool_name, mode=mode,
                                klass="external-publish", fp=fp, sid=sid, tuid=tuid, reason=why)
                return None
            ts = time.time()
            rid = refusal_id(sid, tool_ref, mode_ref, fp, ts)
            key = _issue_key(call.rest)
            _write_record(rid, {"id": rid, "session": sid, "key": key, "tool": call.name,
                                "mode": call.record_mode, "fp": fp, "canonical": provenance.canonical(call),
                                "ts": ts})
            _log_provenance("refused-provenance", join=join, tool=tool_name, mode=mode, klass="external-publish",
                            fp=fp, sid=sid, tuid=tuid, reason=why)
            return provenance.refusal_text(refusal, rid, key or "<KEY>") + "\n" + PROVENANCE_PRECEDENT
        _log_provenance("refused-provenance", join=join, tool=tool_name, mode=mode, klass="external-publish",
                        sid=sid, tuid=tuid, reason=why)
        return provenance.refusal_text(refusal, None, "<KEY>") + "\n" + PROVENANCE_PRECEDENT
    except Exception:  # noqa: BLE001 - fail closed: a publish call with no check never runs
        with contextlib.suppress(Exception):
            _log_provenance("refused-provenance", join=join, sid=sid, tuid=tuid, reason="fault")
        return ("provenance check (harmonic-forge#1293, R-0386): refused (fault): the check itself failed, "
                "so this call is denied rather than posted unchecked. Retry it; if it repeats, the check "
                "needs a fix.")


def _provenance_shadow(provenance, allowed, *, join: bool, sid: str, tuid: str | None,  # noqa: ANN001
                       deadline: float) -> None:
    """Amendment item 3: the value and claim checks in shadow, in their own
    `try`. The call proceeds whatever happens here: a would-refuse writes one
    `would-refuse` row (no value, like every row) and puts its values in the
    shadow store; an error records a `would-refuse` row with reason `fault`;
    and a failure to record is swallowed, so the shadow record cannot deny."""
    call = allowed.call
    fields = {"tool": call.name if call is not None else None, "mode": call.mode if call is not None else None,
              "klass": "external-publish", "sid": sid, "tuid": tuid}
    try:
        outcome, why, found = provenance.shadow_check(allowed.pending, deadline)
    except Exception:  # noqa: BLE001 - shadow: an error is recorded, never a deny
        outcome, why, found = provenance.WOULD_REFUSE, "fault", None
    if outcome == provenance.WOULD_REFUSE:
        with contextlib.suppress(Exception):
            if found is not None:
                provenance.record_shadow(sid, found, tuid)
        with contextlib.suppress(Exception):
            _log_provenance(provenance.WOULD_REFUSE, join=join, fp=found.fp if found is not None else None,
                            reason=why, **fields)
        return
    with contextlib.suppress(Exception):
        _log_provenance("allowed-provenance", join=join, **fields)


def decide(payload: dict) -> str | None:
    if not isinstance(payload, dict) or payload.get("tool_name") not in ("Bash", None):
        return None
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not command.strip():
        return None
    sid = str(payload.get("session_id") or "").strip() or receipts.NO_SESSION
    cwd = str(payload.get("cwd") or os.getcwd())
    tuid = payload.get("tool_use_id")
    transcript = payload.get("transcript_path")
    agent = payload.get("agent_id")
    return decide_command(command, sid, cwd, tuid=tuid if isinstance(tuid, str) and tuid else None,
                          transcript_path=transcript if isinstance(transcript, str) and transcript else None,
                          agent_id=agent if isinstance(agent, str) and agent else None)


def refuses(command: str, cwd: str | None, env_names) -> str | None:
    """The replay harness's layer function: the store guard, then the gate
    with no session and no store (every real run of a precheck mode refuses)."""
    import precheck_store_guard  # noqa: PLC0415
    reason = precheck_store_guard.guard({"tool_name": "Bash", "tool_input": {"command": command}})
    if reason:
        return reason
    return decide_command(command, "", cwd or str(FORGE_ROOT), store=False)


# --------------------------------------------------------------------------
# The check form (harmonic-forge#1772): read-only.

def check_command(command: str, sid: str, cwd: str) -> list[dict]:
    """What `decide_command` would decide for each gated call, with none of
    its writes: no `log`, no `write_refusal`, no budget, no spend. The cwd
    rule is decide_command's, so the fingerprints agree."""
    deadline = time.monotonic() + receipts.DEADLINE_S
    out: list[dict] = []
    calls, _others, parsed = _calls_in(command)
    if not parsed:
        out.append({"decision": "error", "reason": "parse"})
        if not calls:
            return out
    current = cwd
    try:
        items = shell_parse.simple_commands(command)
    except (ValueError, shell_parse.NotOrdinary):
        # decide_command's cd scan raises here too: the hook records a fault and
        # fails open, so this reports that fault (sticky-wicket PATCH, pass 2).
        out.append({"decision": "error", "reason": "fault"})
        return out
    for item in items:
        if isinstance(item, shell_parse.SimpleCommand):
            target = _cd_target(list(item.argv), current)
            if target:
                current = target
    where = current if len(calls) == 1 else cwd
    for call in calls:
        found = receipts.classify(call.tool, call.argv)
        if found is None:
            out.append({"tool": call.tool["path"], "mode": None, "decision": "ungated"})
            continue
        mode, real = found
        entry = {"tool": call.tool["path"], "mode": mode["name"], "class": mode["class"],
                 "run": "real" if real else "precheck", "fingerprint": None, "session": sid,
                 "receipt": False, "decision": "precheck", "precheck_command": precheck_command(call, mode)}
        if real:
            try:
                fp = receipts.fingerprint(call.tool, mode, call.argv, where, deadline)
            except receipts.Deadline:
                out.append({"decision": "error", "reason": "deadline"})
                continue
            entry["fingerprint"] = fp
            entry["receipt"] = receipts.live_receipt(sid, fp) is not None
            if entry["receipt"]:
                entry["decision"] = "allowed-receipt"
            elif receipts.gate_grant_usable(call.tool, mode, call.argv, fp):
                entry["decision"] = "allowed-override"
            else:
                entry["decision"] = "refused"
        out.append(entry)
    return out


def main(argv: list[str] | None = None) -> int:
    import argparse  # noqa: PLC0415
    parser = argparse.ArgumentParser(description="The precheck gate's read-only check form (harmonic-forge#1772).")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="print the hook's decision for a Bash command as JSON; writes nothing")
    check.add_argument("--cwd", default=None, help="the directory the command would run in (default: here)")
    check.add_argument("bash", nargs=argparse.REMAINDER, help="-- '<bash command>'")
    args = parser.parse_args(argv)
    words = args.bash[1:] if args.bash[:1] == ["--"] else args.bash
    if not words:
        parser.error("check needs the command after --")
    # Exactly one word: the quoted command string. Rebuilding a command from
    # several argv words cannot recover the shell's quoting, so that form is
    # refused rather than guessed (sticky-wicket PATCH after pass 2, R-0381).
    if len(words) != 1:
        parser.error("check takes the command as one quoted word after --")
    try:
        objects = check_command(words[0], receipts.session(), args.cwd or os.getcwd())
    except Exception:  # noqa: BLE001 - mirrors decide_command's catch-all, which records a fault
        objects = [{"decision": "error", "reason": "fault"}]
    for obj in objects:
        print(json.dumps(obj, sort_keys=True))
    return 2 if any(obj.get("decision") == "error" for obj in objects) else 0


if __name__ == "__main__":
    raise SystemExit(main())
