#!/usr/bin/env python3
"""Sticky-wicket thread events (harmonic-forge#1735 AC2).

A pure pass: an issue's REST comments in, schema-v1 events out. It counts
with `sticky_receipt`'s own functions (`rounds`, `_open_rounds`, `owed`), never
a second counter, so the view measures what the breaker counts.

- `sticky.round` -- one per round `sticky_receipt.rounds` counts.
- `sticky.invoked` and `sticky.verdict` -- one each per sticky-wicket verdict
  comment in the thread (every one, not only the receipt's newest), numbered
  per issue in id order (`invocation_n`).
- `sticky.due` -- once per verdict epoch: the first round at which
  `owed(prefix, through=T)` returns a pair, T being the previous verdict's
  `through`. A breaker that came due only through an `l1_post` refusal leaves
  nothing in the thread and has no `sticky.due`; the view reports it as
  unmeasured.

**Verdict detection** (handoff amendment issuecomment-7368832356). A comment
is a verdict when any of these holds:
1. the first non-blank line of `eras.clean(body)` matches
   `^#{1,6}\\s*sticky[- ]wicket`;
2. that line is a heading containing `sticky[- ]wicket` and PATCH or REFORGE,
   and its text does not start with `Rework`;
3. its id is a receipt's `comment_url` (any `invocations` entry).
The verdict word is read from that heading, a `**Verdict:**` or
`**Finding:**` lead line, or a bare `Verdict:` line, case-insensitively. A
later comment that quotes such a section is not a verdict: quoted and fenced
text is gone after `eras.clean`, and only the first line is read.

**Epoch `through`.** An earlier verdict's `through` is derived: the newest
round id below that verdict comment. A receipt `invocations` entry that
records a `through` for the same comment wins, and the event says which
(`through_source`).

Payloads carry ids, kinds and counts only (ADR-009 §5).
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Optional

HERE = Path(__file__).resolve().parent
_GH = HERE.parent / "gh"
for _p in (str(HERE), str(_GH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import eras  # noqa: E402
import sticky_receipt  # noqa: E402

_FIRST_RULE = re.compile(r"(?i)^#{1,6}\s*sticky[- ]wicket")
_HEADING = re.compile(r"^#{1,6}\s*(?P<text>.*)$")
_NAMES = re.compile(r"(?i)sticky[- ]wicket")
_WORD = re.compile(r"(?i)\b(PATCH|REFORGE)\b")
#: `**Verdict:** PATCH`, `**Verdict: PATCH.**` (H2819), `**Finding:** PATCH`, a bare `Verdict:`.
_LEAD = re.compile(r"(?im)^[ \t]*(?:\*\*)?(?:Verdict|Finding):(?P<rest>.*)$")
_COMMENT_ID = re.compile(r"(?:issuecomment-|/issues/comments/)(\d+)")


def _first_line(body: str) -> str:
    for line in eras.clean(body).splitlines():
        if line.strip():
            return line.strip()
    return ""


#: A rule-1 verdict that states no word anywhere (H2324 comment 6591937306,
#: reposted with PATCH seconds later). It still ends its epoch.
UNSTATED = "UNSTATED"


def verdict_of(body: str) -> Optional[str]:
    """PATCH, REFORGE or UNSTATED when the comment is a sticky-wicket verdict
    by rule 1 or 2, else None. Rule 1 alone makes a verdict; rule 2 needs the
    word on the heading by its own definition."""
    first = _first_line(body)
    heading = _HEADING.match(first)
    by_rule_1 = bool(_FIRST_RULE.match(first))
    by_rule_2 = bool(heading and _NAMES.search(first) and _WORD.search(first)
                     and not heading.group("text").lstrip().lower().startswith("rework"))
    if not (by_rule_1 or by_rule_2):
        return None
    return word_of(body) or UNSTATED


def word_of(body: str) -> Optional[str]:
    """The verdict word: the first line, then a lead line."""
    found = _WORD.search(_first_line(body))
    if found:
        return found.group(1).upper()
    for lead in _LEAD.finditer(eras.clean(body)):
        found = _WORD.search(lead.group("rest"))
        if found:
            return found.group(1).upper()
    return None


def receipt_index(receipt: Optional[dict]) -> dict[int, dict]:
    """`{comment id: invocation entry}` from a receipt; a legacy receipt with
    no `invocations` is its own single entry."""
    if not isinstance(receipt, dict):
        return {}
    entries = receipt.get("invocations")
    if not isinstance(entries, list):
        entries = [receipt] if receipt.get("comment_url") else []
    out: dict[int, dict] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        found = _COMMENT_ID.search(str(entry.get("comment_url") or ""))
        if found:
            out[int(found.group(1))] = entry
    return out


def verdicts(comments: list[dict], receipt: Optional[dict] = None) -> list[tuple[dict, str, str]]:
    """`(comment, verdict word, how)` for every verdict comment, oldest first.
    `how` is `heading` or `receipt` (rule 3 only)."""
    by_receipt = receipt_index(receipt)
    out = []
    for comment in comments:
        body = comment.get("body") or ""
        word = verdict_of(body)
        how = "heading"
        if word is None and int(comment.get("id") or 0) in by_receipt:
            word = word_of(body) or str(by_receipt[int(comment["id"])].get("verdict") or "").upper() or None
            how = "receipt"
        if word in (*sticky_receipt.VERDICTS, UNSTATED):
            out.append((comment, word, how))
    return out


def _derived_through(round_ids: list[int], verdict_id: int) -> Optional[int]:
    below = [rid for rid in round_ids if rid < verdict_id]
    return below[-1] if below else None


def newest_markers(store: Path) -> dict[tuple[str, int], str]:
    """`{(repo, issue): snapshot}` of each issue's newest sticky.snapshot marker
    at this EXTRACTOR_VERSION, read once per extraction run, so a run whose
    thread is unchanged writes no new marker (a re-run stays byte-identical,
    harmonic-forge#829 AC1). Unreadable lines are skipped."""
    newest: dict[tuple[str, int], tuple[str, str]] = {}
    root = Path(store) / "events"
    for path in sorted(root.rglob("*.jsonl")) if root.is_dir() else []:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if '"sticky.snapshot"' not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            attrs = event.get("attrs") if isinstance(event, dict) else None
            issue = event.get("issue") if isinstance(event, dict) else None
            # Post-verdict finding: a malformed marker (non-integer issue) is
            # skipped, never raised, so one bad line cannot abort extraction.
            if (not isinstance(attrs, dict) or event.get("event_type") != "sticky.snapshot"
                    or event.get("extractor_version") != eras.EXTRACTOR_VERSION
                    or not isinstance(issue, int) or isinstance(issue, bool)):
                continue
            key = (str(event.get("repo")), issue)
            stamp = str(attrs.get("extracted_at") or "")
            if key not in newest or stamp > newest[key][0]:
                newest[key] = (stamp, str(attrs.get("snapshot") or ""))
    return {key: snap for key, (_, snap) in newest.items()}


def thread_events(comments: list[dict], *, account: Optional[str], org: Optional[str],
                  repo: str, issue: int, receipt: Optional[dict] = None,
                  current_snapshot: Optional[str] = None) -> list[dict[str, Any]]:
    """Every sticky event the thread supports. Never includes a body."""
    comments = sorted(comments, key=lambda c: int(c.get("id") or 0))
    by_id = {int(c.get("id") or 0): c for c in comments}
    found_rounds = sticky_receipt.rounds(comments)
    round_ids = [rid for rid, _, _ in found_rounds]
    by_receipt = receipt_index(receipt)
    events: list[dict[str, Any]] = []

    def add(event_type: str, comment: dict, suffix: str, provenance: str, attrs: dict) -> None:
        cid = str(comment.get("id") or "")
        updated = str(comment.get("updated_at") or comment.get("created_at") or "")
        events.append({
            "ts": str(comment.get("created_at") or ""), "source": "gh-thread",
            "account": account, "org": org, "repo": repo, "issue": issue, "actor": "lane1"
            if event_type in ("sticky.invoked", "sticky.verdict") else "unset",
            "event_type": event_type, "subject_kind": "comment",
            "subject_id": f"comment:{cid}@{updated}/{eras.EXTRACTOR_VERSION}/{suffix}",
            "attrs": {"comment_id": cid, **attrs}, "provenance": provenance,
            "validated": False, "extractor_version": eras.EXTRACTOR_VERSION,
        })

    def provenance_of(comment: dict) -> str:
        return "footer" if eras.own_footer(eras.clean(comment.get("body") or "")) else "heading"

    for rid, is_pass, kind in found_rounds:
        add("sticky.round", by_id[rid], "round", provenance_of(by_id[rid]),
            {"round_kind": kind, "is_pass": is_pass})

    found_verdicts = verdicts(comments, receipt)
    # Each epoch: (start after the previous verdict's through, the verdict that
    # ends it or None for the open epoch).
    through: Optional[int] = None
    previous_verdict_id = 0
    epochs = [*found_verdicts, None]
    for n, item in enumerate(epochs, start=1):
        end_id = int(item[0]["id"]) if item else None
        # sticky.due: the first round in this epoch at which the pair stands.
        for rid in round_ids:
            if rid <= previous_verdict_id or (end_id is not None and rid > end_id):
                continue
            prefix = [c for c in comments if int(c.get("id") or 0) <= rid]
            pair = sticky_receipt.owed(prefix, through=through)
            if pair is not None:
                add("sticky.due", by_id[rid], f"due:{n}", provenance_of(by_id[rid]),
                    {"owing_comment_id": str(pair[1]), "invocation_n": n})
                break
        if item is None:
            break
        comment, word, how = item
        vid = int(comment["id"])
        before = [c for c in comments if int(c.get("id") or 0) < vid]
        open_ids, _ = sticky_receipt._open_rounds(before, through)
        derived = _derived_through(round_ids, vid)
        recorded = by_receipt.get(vid, {}).get("through")
        family = str(by_receipt.get(vid, {}).get("family") or "claude")
        attrs = {"invocation_n": n, "family": family, "verdict": word,
                 "round_count_at_invocation": len(open_ids), "detected_by": how,
                 "through": str(recorded if recorded is not None else (derived or "")),
                 "through_source": "receipt" if recorded is not None else "derived"}
        if recorded is not None and derived is not None and int(recorded) != derived:
            attrs["derived_through"] = str(derived)
        provenance = "heading" if how == "heading" else "manual"
        add("sticky.invoked", comment, f"invoked:{n}", provenance, dict(attrs))
        add("sticky.verdict", comment, f"verdict:{n}", provenance, dict(attrs))
        through = int(recorded) if recorded is not None else derived
        previous_verdict_id = vid
    return _snapshot(events, account=account, org=org, repo=repo, issue=issue,
                     current=current_snapshot)


def _snapshot(events: list[dict[str, Any]], *, account: Optional[str], org: Optional[str],
              repo: str, issue: int, current: Optional[str] = None) -> list[dict[str, Any]]:
    """Pass-1 finding: tag one extraction's sticky events with a digest of what
    it found (event types, suffixes, attrs; no clock) and the extraction time.
    An unchanged thread re-extracts to the same subject_ids, so the store
    dedupes it; a thread whose verdicts were deleted, renumbered or edited gets
    a new snapshot, and the view keeps only an issue's newest snapshot, so a
    reading a later extraction no longer emits is never counted."""
    material = sorted(json.dumps([e["event_type"], e["subject_id"].rsplit("/", 1)[-1],
                                  e["attrs"]], sort_keys=True) for e in events)
    digest = hashlib.sha256("\n".join(material).encode()).hexdigest()[:16]
    stamp = eras._now()
    for event in events:
        head, _, suffix = event["subject_id"].rpartition("/")
        event["subject_id"] = f"{head}/snap:{digest}/{suffix}"
        event["attrs"]["snapshot"] = digest
        event["attrs"]["extracted_at"] = stamp
    # Sticky-wicket PATCH (issuecomment-7386741163): one marker per extraction,
    # unique to the run (its ts and subject_id are the extraction time), even
    # when the thread has no sticky events. The view takes the current snapshot
    # from the newest marker, so a thread that returns to an earlier state, or
    # loses every sticky event, reads as it now is. No marker when the store's
    # current marker already names this snapshot (an unchanged re-run writes
    # nothing, harmonic-forge#829 AC1), nor for a thread with no sticky events
    # and no earlier reading to replace.
    if current == digest or (not events and current is None):
        return events
    events.append({
        "ts": stamp, "source": "gh-thread", "account": account, "org": org, "repo": repo,
        "issue": issue, "actor": "unset", "event_type": "sticky.snapshot", "subject_kind": "issue",
        "subject_id": f"snapshot:{repo}#{issue}@{stamp}/{eras.EXTRACTOR_VERSION}",
        "attrs": {"snapshot": digest, "extracted_at": stamp}, "provenance": "manual",
        "validated": False, "extractor_version": eras.EXTRACTOR_VERSION,
    })
    return events
