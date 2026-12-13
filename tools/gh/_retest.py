#!/usr/bin/env python3
"""Lane 1's record of the operator's Retest ruling (harmonic-forge#1694, R-0222).

After a non-PASS gate report, R-0222 has the operator choose between
"Reimplement" (an implementation defect: a Lane 1 `rework` to Lane 2) and
"Retest" (a gate or spec defect: Lane 3 re-tests). Until this, a Retest was
recorded only as prose in a `kind=discussion` comment, which no tool reads
(R-0333: authority is a footer, never a heading).

`l1_post.py --kind retest --gate-result <id>` posts the record. This module
holds its live checks and its footer reader, beside `_carry_forward.py`:

1. the named comment is on this issue;
2. it is the issue's newest Lane 3 gate report, read with the belt's own
   classifier (`watch_lane_posts._classify` == `('l3', 'gate-result')`:
   footer `kind=gate-result` + `posted-by=LANE3`);
3. its `body-sha256` marker is present and intact;
4. its verdict (`gate_ci.verdict_of`) is FAIL or BLOCKED;
5. it names the SHA it gated (`gate_ci.gated_sha`), and that SHA is `--sha`:
   the retest's footer `sha=` is the gated SHA.

A retest grants no gate authority (`check_lane3_ready.ROUND_KINDS`, AC6). It
lets `lane1_rebase.py` rebase the branch (AC3), and nothing else.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

import _carry_forward  # noqa: E402
import check_lane3_ready as clr  # noqa: E402
import gate_ci  # noqa: E402

KIND = "retest"
#: The verdicts a Retest may rule on. A PASS needs no ruling.
RULED_VERDICTS = ("FAIL", "BLOCKED")
#: The `Ruling` lead's required opening word (AC2).
RULING_RE = re.compile(r"(?i)^\s*Retest\b")
_GATE_RESULT_FIELD = re.compile(r"(?<![\w-])gate-result=(\d+)\b")
_KIND_RETEST = re.compile(r"(?<![\w-])kind=retest\b")


def _watch():
    import lane_comment_grammar  # noqa: PLC0415 -- lazy: it imports _carry_forward
    return lane_comment_grammar


def is_lane3_gate_report(comment: dict) -> bool:
    """The named report GRANTS as a Lane 3 gate report (`watch_lane_posts.grants`:
    own marker `kind=gate-result`, or `kind=discussion` with a gate-report body
    (D147), `posted-by=LANE3`, GitHub showing it unedited). harmonic-forge#1694
    reforge (operator D146): an admit decision reads the strict reader."""
    return _watch().grants(comment, "l3", "gate-result")


def newest_gate_report(comments: list[dict]) -> dict | None:
    """The newest comment that MAY BE a gate report (`watch_lane_posts.may_be`),
    so a retest naming an older FAIL is refused while a newer one of any shape
    stands. A block decision reads the permissive reader."""
    found = [c for c in comments if _watch().may_be(c, "gate-result")]
    return max(found, key=lambda c: int(c["id"])) if found else None


def _intact(comment: dict) -> bool:
    """The comment carries a body-sha256 marker and it verifies (the test
    `lane1_rebase` applies to a retest before it clears a report)."""
    body = comment.get("body") or ""
    return bool(_carry_forward._BODY_SHA_MARKER.search(body)) and clr.verify_body_sha256(comment)


def validate(comments: list[dict] | None, gate_result_id: int, sha: str) -> list[str]:
    """Every refusal for a retest naming `gate_result_id` at `sha` (AC2)."""
    if comments is None:
        return ["cannot read the issue's comments (retry)"]
    gate_result_id = int(gate_result_id)
    report = next((c for c in comments if int(c.get("id", -1)) == gate_result_id), None)
    if report is None:
        return [f"comment {gate_result_id} is not a comment on this issue"]
    body = report.get("body") or ""
    out: list[str] = []
    if not is_lane3_gate_report(report):
        out.append(f"comment {gate_result_id} is not an unedited Lane 3 gate report "
                   "(own footer kind=gate-result, or kind=discussion on a gate report, "
                   "posted-by=LANE3)")
    newest = newest_gate_report(comments)
    if newest is not None and int(newest["id"]) != gate_result_id:
        out.append(f"comment {gate_result_id} is not the issue's newest Lane 3 gate report "
                   f"({newest['id']} is)")
    # Epoch-1 sticky-wicket PATCH (survivor D, amended AC2): a report already
    # ruled by an intact, granting Lane 1 retest is not ruled twice; a second
    # one would end an AE approved after the first (AC6).
    earlier = next((c for c in comments
                    if int(c.get("id", -1)) > gate_result_id
                    and footer_gate_result(c.get("body") or "") == gate_result_id
                    and _intact(c) and _watch().grants(c, "l1", KIND)), None)
    if earlier is not None:
        out.append(f"comment {gate_result_id} is already ruled by retest {earlier['id']}")
    # D147: a discussion-footer report carries no digest; one that is present
    # must verify.
    if clr.FOOTER_BODY_SHA.search(body) and not clr.verify_body_sha256(report):
        out.append(f"comment {gate_result_id} was edited after it was posted (body-sha256 mismatch)")
    # Pitch-inspection item 1 (R-0419): the producer checks what the consumer
    # checks. `lane1_rebase` admits a retest only when GitHub shows the named
    # report unedited, so a retest naming an edited one could never admit.
    if not _carry_forward.unedited(report):
        out.append(f"comment {gate_result_id} is not shown unedited by GitHub "
                   f"(updated_at {report.get('updated_at')!r}, created_at "
                   f"{report.get('created_at')!r}), so no retest naming it can admit the branch")
    verdict = gate_ci.verdict_of(body)
    if verdict not in RULED_VERDICTS:
        out.append(f"comment {gate_result_id}'s verdict is {verdict or 'unreadable'}, "
                   "not FAIL or BLOCKED -- a Retest rules on a non-PASS gate report")
    gated = gate_ci.gated_sha(body)
    if gated is None:
        out.append(f"comment {gate_result_id} names no gated SHA, so the retest cannot "
                   "record one (footer sha=)")
    elif not clr.same_sha(gated, sha):
        out.append(f"comment {gate_result_id} gated {gated[:12]}, not --sha {sha[:12]}")
    return out


def ruling_refusal(ruling: str | None) -> str | None:
    """AC2: the `Ruling` lead must begin with `Retest`."""
    if ruling is None or not RULING_RE.match(ruling):
        return (f"--kind retest: the `Ruling:` lead must begin with `Retest` (R-0222), "
                f"not {(ruling or '').strip()[:40]!r}")
    return None


def footer_gate_result(body: str) -> int | None:
    """The `gate-result=` of a comment whose OWN footer is kind=retest, or None."""
    marker = _watch()._own_marker(body or "")
    if not marker or not _KIND_RETEST.search(marker):
        return None
    found = _GATE_RESULT_FIELD.search(marker)
    return int(found.group(1)) if found else None
