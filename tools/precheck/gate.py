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
- else, for one plain call (`rewrite_for`) from the hook, run its precheck
  form in the call's place and say so (`rewritten-precheck`,
  harmonic-forge#1452): the real call never runs on this path;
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
(`ungated`, `precheck`, `allowed-receipt`, `allowed-override`,
`rewritten-precheck`, `refused`, or `error`) and the precheck command it would print. Exit 0, or 2 on an error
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
from typing import NamedTuple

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
    # Only the invocation-prefix strip. Tilde expansion needs the raw quoting,
    # so it happens in `item_argv`, before this (harmonic-forge#1919).
    return shell_parse.strip_invocation_prefix(list(argv), unwrap_shells=False)


def item_argv(item: shell_parse.SimpleCommand) -> list[str]:
    """The argv the gate reads for one simple command (harmonic-forge#1919).
    The shell expands an unquoted leading `~` before the tool sees it, so the
    gate expands exactly the words `shell_parse` proved unquoted
    (`tilde_words`); a quoted `'~/x'` reaches the tool as `~/x` and stays.
    Then descriptor words are dropped (`fd_candidates`), then `_normalize`."""
    tilde = set(item.tilde_words)
    drop = set(item.fd_candidates)
    expanded = [os.path.expanduser(w) if i in tilde else w for i, w in enumerate(item.argv)]
    return _normalize([w for i, w in enumerate(expanded) if i not in drop])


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
        found, rest, ok = _detect(item_argv(item), depth)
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
# The rewrite (harmonic-forge#1452).

class Rewrite(NamedTuple):
    """The hook runs `command` (the precheck form) in the real call's place and
    shows `note` beside its output. Never a permission decision."""
    command: str
    note: str


def _plain_call(command: str) -> _Call | None:
    """The gated call `command` makes, when the whole text is that one call and
    nothing else: one simple command, no redirect, no separator on either side,
    only words bash passes on literally (`consent_ticket.plain_words`), no
    prefix (`env X=1`, `timeout 60`, `bash -c`) and no interpreter flag."""
    import consent_ticket  # noqa: PLC0415
    items = shell_parse.simple_commands(command)
    if len(items) != 1 or not isinstance(items[0], shell_parse.SimpleCommand):
        return None
    item = items[0]
    if item.redirects or item.sep_before or item.sep_after:
        return None
    words = consent_ticket.plain_words(command)
    if not words or len(words) != 1 or words[0] != item.argv:
        return None
    call = _direct_call(words[0])
    if call is None or any(token.startswith("-") for token in call.spelling[:-1]):
        return None
    if call.via_mise is not None and (words[0][0] != "mise" or ":::" in words[0]):
        return None  # the rebuilt text says `mise`, maybe another program; `:::` starts a second task
    return call


def rewrite_for(command: str, call: _Call, mode: dict) -> str | None:
    """The precheck command that may run in place of `command`, or None to
    refuse as before. The rewritten text passes the same plain-call test and is
    classified again: it must be the precheck form of the same tool and mode. A
    mode whose precheck writes no receipt is refused: only a FORCE line releases
    it, so its rewrite would repeat on every resend."""
    if not mode["receipt_writer"]:
        return None
    plain = _plain_call(command)
    if plain is None or plain.tool["path"] != call.tool["path"] or plain.argv != call.argv:
        return None
    rewritten = precheck_command(plain, mode)
    again = _plain_call(rewritten)
    if again is None or again.tool["path"] != call.tool["path"]:
        return None
    found = receipts.classify(again.tool, again.argv)
    if found is None or found[1] or found[0]["name"] != mode["name"]:
        return None
    return rewritten


def rewrite_note(command: str, call: _Call, mode: dict, fp: str, rid: str) -> str:
    key = _issue_key(call.argv) or "<KEY>"
    return "\n".join([
        f"precheck gate (harmonic-forge#1452): only the PRECHECK is run. {call.tool['path']} {mode['name']} did "
        "NOT run, and nothing was posted or written by it: the call had no live precheck receipt, so its "
        "precheck form is run in its place.",
        "If the output shows a clean precheck, send the original call again, unchanged:",
        f"  {command}",
        "If it shows problems, fix all of them first.",
        f"Argument fingerprint: {fp[:12]}.",
        f"Refusal id: {rid}. Only the operator can release this one call without a clean precheck, by typing "
        f"as a prompt's first line: FORCE {key} gate {rid}: <reason>"])


# --------------------------------------------------------------------------
# The store: decisions and refusal records.

def refusals_dir() -> Path:
    return receipts.store_dir() / "refusals"


def log(outcome: str, *, tool: str | None = None, mode: str | None = None, klass: str | None = None,
        fp: str | None = None, sid: str = "", now: float | None = None, tuid: str | None = None,
        exit: int | None = None, reason: str | None = None) -> int | None:
    """Record one gate row; the end offset of its line in `decisions.jsonl`
    (harmonic-forge#1770), or None when it was not written whole."""
    return decision_row.record_gate(receipts.store_dir(), decision_row.row(
        outcome, tool=tool, mode=mode, klass=klass, fp=fp, sid=sid, tuid=tuid, exit=exit,
        reason=reason, now=now))


def write_refusal(rid: str, sid: str, key: str | None, call: _Call, mode: dict, fp: str, ts: float) -> None:
    """Never overwritten: a later refusal never changes what an earlier id names."""
    path = refusals_dir() / f"{rid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"id": rid, "session": sid, "key": key, "tool": call.tool["path"], "mode": mode["name"],
              "fp": fp, "canonical": receipts.canonical(call.tool, mode, call.argv), "ts": ts}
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
                 tuid: str | None = None, rewrite: str | None = None) -> str | Rewrite | None:
    """`rewrite`: the whole Bash command, when the caller can run a rewrite."""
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
    if rewrite is not None and sid != receipts.NO_SESSION:
        # A fault while building the rewrite falls through to the refusal below,
        # not to the outer `except`, which would allow the call.
        built = None
        with contextlib.suppress(Exception):
            text = rewrite_for(rewrite, call, mode)
            if text is not None:
                ready = Rewrite(text, rewrite_note(rewrite, call, mode, fp, rid))
                log("rewritten-precheck", tool=call.tool["path"], mode=mode["name"], klass=mode["class"], fp=fp,
                    sid=sid, tuid=tuid)
                built = ready  # last, so a fault in the log refuses too
        if built is not None:
            return built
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


def _cd_target(item: shell_parse.SimpleCommand, cwd: str) -> str | None:
    argv = list(item.argv)
    if argv[:1] != ["cd"] or len(argv) != 2 or "$" in argv[1]:
        return None
    # harmonic-forge#1919: only an unquoted `~` is the home directory.
    target = os.path.expanduser(argv[1]) if 1 in item.tilde_words else argv[1]
    return str(Path(cwd) / target)


def decide_command(command: str, sid: str, cwd: str, *, store: bool = True,
                   tuid: str | None = None, rewrite: bool = False) -> str | Rewrite | None:
    """The deny reason for one Bash command, a Rewrite (only with `rewrite`),
    or None."""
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
                target = _cd_target(item, current)
                if target:
                    current = target
        where = current if len(calls) == 1 else cwd
        for call in calls:
            reason = _decide_call(call, sid, where, deadline, store=store, tuid=tuid,
                                  rewrite=command if rewrite and store and len(calls) == 1 else None)
            if reason:
                return reason
        return None
    except Exception:  # noqa: BLE001 - fail open: the tool's own consume() still refuses
        if store:
            with contextlib.suppress(Exception):
                log("error", sid=sid, tuid=tuid, reason="fault")
        return None


def decide(payload: dict, *, rewrite: bool = False) -> str | Rewrite | None:
    """The hook's decision. Only a caller that can run a Rewrite asks for one."""
    if not isinstance(payload, dict) or payload.get("tool_name") not in ("Bash", None):
        return None
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not command.strip():
        return None
    sid = str(payload.get("session_id") or "").strip() or receipts.NO_SESSION
    cwd = str(payload.get("cwd") or os.getcwd())
    tuid = payload.get("tool_use_id")
    return decide_command(command, sid, cwd, tuid=tuid if isinstance(tuid, str) and tuid else None,
                          rewrite=rewrite)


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
            target = _cd_target(item, current)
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
                if len(calls) == 1 and sid != receipts.NO_SESSION:
                    with contextlib.suppress(Exception):
                        if rewrite_for(command, call, mode) is not None:
                            entry["decision"] = "rewritten-precheck"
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
