#!/usr/bin/env python3
"""The cross-family call ledger (harmonic-forge#1756 operator D13).

`cross_family_call.sh` appends every call's outcome here at call time, after
its family loop and before `--out`: a copy of the call's envelope and of the
brief it read, under `<root>/<owner__repo__N>/<call_id>.{jsonl,brief}`
(`_unkeyed/` when the call named no readable issue). The write never fails or
delays the call: any error is one stderr line and exit 0.

`--rebase-verdict` reads it through `blocking_read`: a ledger record for the
issue (or an unkeyed one) whose head is this head, or whose brief carries this
resolution diff (D30), that ran (`status == "ok"`) and is not all-confirmed
blocks. So a refuter that found something on a resolution cannot be discarded
by calling again and submitting only the clean envelope (preclose review 2 P3).

A record that did not run (process-error, invalid-report, envelope-error) read
nothing, so it is no finding: blocking on it would turn a transient call
failure into a permanent refusal. A call refused at preflight is filed too,
as its process-error envelope (harmonic-forge#2069), with a zero-byte brief
when its brief could not be read. Stated limit: a call whose ledger write
failed (one stderr line) is not in the ledger.

Root: `$XF_LEDGER_ROOT`, else `~/.claude/state/xf-ledger`. A test process
(`HARMONIC_FORGE_TESTING=1` or `unittest` imported) never writes the
operator's real ledger.
"""
from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import sys
from pathlib import Path
from typing import Callable, Iterator, Optional

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

ROOT_ENV = "XF_LEDGER_ROOT"
UNKEYED = "_unkeyed"
#: D14: only these statuses mean the reviewer never ran; every other status,
#: a missing or unknown one included, is read (rerun finding 3).
DID_NOT_RUN = ("process-error", "envelope-error")
_CALL_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_SAFE_DIR = re.compile(r"[^a-z0-9._-]")


def root() -> Path:
    override = os.environ.get(ROOT_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".claude" / "state" / "xf-ledger"


def _real_root() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".claude" / "state" / "xf-ledger"


def _refuses_real_root(target: Path) -> bool:
    under_test = "unittest" in sys.modules or os.environ.get("HARMONIC_FORGE_TESTING") == "1"
    if not under_test:
        return False
    try:
        return target.resolve() == _real_root().resolve()
    except OSError:
        return True


def issue_dir(issue: object) -> str:
    """`owner__repo__N` for a readable issue key, else `_unkeyed`."""
    try:
        from xf_envelope import normalized_issue  # noqa: PLC0415
        key = normalized_issue(issue)
    except Exception:  # noqa: BLE001 -- an unreadable key is unkeyed, never an error
        key = None
    if not key:
        return UNKEYED
    repo, number = key.rsplit("#", 1)
    return _SAFE_DIR.sub("_", f"{repo.replace('/', '__')}__{number}")


def _records(text: str) -> list[dict]:
    decoder = json.JSONDecoder()
    out, index = [], 0
    while index < len(text):
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            break
        value, index = decoder.raw_decode(text, index)
        if isinstance(value, dict):
            out.append(value)
    return out


def record(envelope: Path, brief: Path, issue: str = "") -> Optional[Path]:
    """Copy the envelope and the brief into the ledger. Returns the envelope
    copy's path, or None when the call carries no call id to file it under.
    Raises on any write error; the CLI turns that into one stderr line."""
    target = root()
    if _refuses_real_root(target):
        raise RuntimeError("a test process may not write the real cross-family ledger")
    text = envelope.read_text(encoding="utf-8")
    ids = {((item.get("binding") or {}).get("call_id")) for item in _records(text)}
    ids.discard(None)
    if len(ids) != 1:
        return None
    call_id = str(ids.pop())
    if not _CALL_ID.match(call_id):
        return None
    folder = target / issue_dir(issue)
    folder.mkdir(parents=True, exist_ok=True)
    # harmonic-forge#2069 AC3: a call refused at preflight for a missing or
    # unreadable brief is still filed, with a zero-byte brief `entries` reads.
    try:
        brief_bytes = brief.read_bytes()
    except OSError:
        brief_bytes = b""
    for suffix, data in ((".brief", brief_bytes), (".jsonl", text.encode("utf-8"))):
        tmp = folder / f".{call_id}{suffix}.tmp"
        tmp.write_bytes(data)
        os.replace(tmp, folder / f"{call_id}{suffix}")
    return folder / f"{call_id}.jsonl"


def entries(issue: object) -> Iterator[tuple[Path, list[dict], Optional[bytes]]]:
    """(envelope copy, its records, its brief bytes or None) for every ledger
    entry filed under `issue` or unkeyed. An unreadable entry raises, so a
    caller failing closed refuses."""
    base = root()
    for name in dict.fromkeys((issue_dir(issue), UNKEYED)):
        folder = base / name
        # Post-verdict finding 3: only a missing folder is "no entries"; a
        # denied scan, a non-directory root or component, an entry with no
        # brief, or an envelope with no object record raises.
        try:
            names = sorted(entry.name for entry in os.scandir(folder))
        except FileNotFoundError:
            continue
        for file_name in names:
            if not file_name.endswith(".jsonl"):
                continue
            path = folder / file_name
            # Rerun finding 2: every non-blank line is parsed on its own and must
            # be one JSON object. Split on newline only: JSON text may carry a
            # literal U+2028 inside a string, which str.splitlines() would cut.
            records = []
            try:
                lines = path.read_text(encoding="utf-8").split("\n")
                values = [json.loads(line) for line in lines if line.strip()]
            except Exception as exc:  # noqa: BLE001 -- closes the class, not one type
                # harmonic-forge#2064 AC4: a decode error carries no path, so
                # name the entry it came from. Sticky-wicket patch 1: any
                # failure (a RecursionError from deep nesting, a MemoryError)
                # is named the same way, not just a ValueError.
                raise ValueError(f"ledger entry {path} is unreadable: "
                                 f"{type(exc).__name__}: {exc}") from exc
            for value in values:
                if not isinstance(value, dict):
                    raise ValueError(f"ledger entry {path} holds a non-object record")
                records.append(value)
            if not records:
                raise ValueError(f"ledger entry {path} holds no record")
            yield path, records, path.with_suffix(".brief").read_bytes()


def blocking_read(issue: object, head_sha: str, resolution_diff: bytes,
                  finding: Callable[[list[dict]], Optional[str]]) -> Optional[str]:
    """The first ledger entry that read this head or this resolution diff, ran,
    and is not clean under `finding` (preclose's `envelope_finding`
    semantics), as a reason; None when every such read is clean."""
    for path, records, brief in entries(issue):
        # D14: a call that did not run read nothing. Post-verdict finding 4:
        # an invalid-report call DID run (its reply was malformed), so it is
        # read, and its unreadable report is a finding.
        ran = [item for item in records if item.get("status") not in DID_NOT_RUN]
        if not ran:
            continue
        heads = {(item.get("binding") or {}).get("head_sha") for item in ran}
        carries = bool(resolution_diff) and brief is not None and resolution_diff in brief
        if head_sha not in heads and not carries:
            continue
        what = finding(ran)
        if what:
            why = "read this head" if head_sha in heads else "read this resolution diff"
            return f"cross-family call {path.stem} ({path.parent.name}) {why}: {what}"
    return None


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("record", help="file one call's envelope and brief; never fails")
    rec.add_argument("--envelope", required=True)
    rec.add_argument("--brief", required=True)
    rec.add_argument("--issue", default="")
    args = parser.parse_args(argv)
    try:
        record(Path(args.envelope), Path(args.brief), args.issue)
    except Exception as exc:  # noqa: BLE001 -- the ledger never fails the call
        print(f"cross_family_call: ledger not written ({type(exc).__name__}: {exc})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
