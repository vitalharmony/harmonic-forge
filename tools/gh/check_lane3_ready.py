#!/usr/bin/env python3
"""Refuse to start a Lane 3 gate unless the target issue has a
durable AE comment followed by a gate-readiness sweep.

Before this, `lane3-begin` unlocked `gate-checkout`/`gate-restart`/`gate-e2e`
purely by touching a marker file -- it never checked GitHub for AE or a
sweep. The correctness of the AE-then-sweep ordering depended entirely on
the Lane 1 session remembering to do both in the same turn, which failed
twice in one session before this existed.

Determines which issue is in play from the most recent l1-post receipt for
the current branch (`~/.local/state/harmonic-forge/l1-post/*.json`), then
asks GitHub directly for the AE/sweep comments themselves -- the receipt is
only used to find the issue number, not trusted as evidence that AE/sweep
happened, since a receipt is local and could be stale or absent from a
later run on a different machine or a resumed clone.
"""

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "onboard"))
from manifest_identity import apply_project_identity  # noqa: E402

# harmonic-forge#869: consuming repos load this file through a
# `runpy.run_path` shim, so `sys.path[0]` is the shim's directory, never
# this one -- and carry_forward's `import _standing_grant` crashed every
# HRSE2 `lane3-begin`. Siblings must resolve from here, not from the caller.
# insert(0), not append: the shim's directory carries a same-named
# `check_lane3_ready.py`, and `_standing_grant`'s `import check_lane3_ready`
# must reach this file, not that shim. Placed before the `_sweep_tier`
# import so that sibling resolves here too.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _sweep_tier import NO_TIER_MESSAGE, parse_write_tier  # noqa: E402
import _prod_run  # noqa: E402
import footer_digest  # noqa: E402

FOOTER_KIND = re.compile(r"<!--\s*l1-post\s+v1;\s*kind=(\w[\w-]*)", re.I)
#: harmonic-forge#791: a spec/handoff is recognized by its OWN heading too,
#: not only its `kind=` footer -- `require_green_ci`'s docstring records that
#: 74 of 98 real gate reports carry no matching kind footer, and the same
#: mis-kinding is reachable here (`mise run lane-comment` with no `--kind`
#: stamps `discussion` regardless of what the body says). Headings mirrored
#: from `post_lane_discussion.KIND_HEADING`, not re-derived.
ROUND_HEADING = re.compile(r"(?im)^#{1,4}[ \t]*(?:Lane 3 Test Spec|Handoff)\b")
FOOTER_SHA = re.compile(r"<!--\s*l1-post\s+v1;.*?\bsha=([0-9a-f]{7,40})\b", re.I)
FOOTER_BODY_SHA = re.compile(r"<!--\s*l1-post\s+v1;.*?\bbody-sha256=([0-9a-f]{64})\b", re.I)
FOOTER_MARKER = re.compile(r"\n\n<!--\s*l1-post\s+v1;.*?-->\s*\Z", re.I | re.DOTALL)
#: harmonic-forge#1358: every footer, so the last one can be found and checked.
_ANY_FOOTER = re.compile(r"<!--\s*l1-post\s+v\d+;.*?-->", re.I | re.DOTALL)
RECEIPT_ROOT = Path.home() / ".local" / "state" / "harmonic-forge" / "l1-post"

def run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, text=True, capture_output=True, check=False)


def report(message: str) -> None:
    print(f"[check-lane3-ready] {message}", file=sys.stderr)


def fail(message: str) -> None:
    report(message)
    raise SystemExit(1)


def current_branch() -> str:
    result = run("git", "rev-parse", "--abbrev-ref", "HEAD")
    if result.returncode or result.stdout.strip() in ("", "HEAD"):
        fail("cannot resolve current branch (detached HEAD?) -- lane3-begin needs a named branch")
    return result.stdout.strip()


def current_repo() -> str:
    result = run("git", "remote", "get-url", "origin")
    if result.returncode:
        fail("cannot resolve origin remote")
    normalized = result.stdout.strip().rstrip("/").removesuffix(".git")
    match = re.search(r"github\.com[:/]([^/]+/[^/]+)$", normalized)
    if not match:
        fail(f"cannot parse a GitHub repo from origin remote {result.stdout.strip()!r}")
    return match.group(1)


def issue_for_branch(branch: str) -> int:
    if not RECEIPT_ROOT.is_dir():
        fail(
            f"no l1-post receipts found at {RECEIPT_ROOT} -- post a ready-for-l3 "
            f"claim for {branch!r} via `mise run l1-post --kind ready-for-l3` before "
            "starting a Lane 3 gate"
        )
    candidates = []
    for path in RECEIPT_ROOT.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if record.get("branch") == branch and isinstance(record.get("issue"), int):
            candidates.append(record)
    if not candidates:
        fail(
            f"no l1-post receipt names branch {branch!r} -- post a ready-for-l3 "
            "claim for this branch before starting a Lane 3 gate"
        )
    # Sort by the GitHub-assigned comment_id, not created_at's ISO string --
    # harmonic-forge#381's atomic ae-and-sweep can post two comments inside
    # the same wall-clock second, and comment_id is strictly monotonic where
    # created_at has only one-second resolution.
    candidates.sort(key=lambda r: r.get("comment_id", 0))
    return candidates[-1]["issue"]


def fetch_comments(repo: str, issue: int) -> list[dict]:
    result = run("gh", "api", f"repos/{repo}/issues/{issue}/comments", "--paginate")
    if result.returncode:
        fail(f"cannot fetch comments for {repo}#{issue}: {result.stderr.strip()}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        fail(f"unexpected response fetching comments for {repo}#{issue}")


def latest_by_kind(comments: list[dict], kind: str) -> dict | None:
    """The newest comment that MAY BE a `kind` post (`watch_lane_posts.may_be`:
    any visible marker naming it, verified or not, edited or not).

    harmonic-forge#1728: permissive on purpose (THE RULE in
    `watch_lane_posts.grants`): selection can block, so it reads `may_be`. A
    caller that admits the selected comment must check `grants` itself, as
    `resolve_gate_authority` does."""
    matches = [comment for comment in comments if _watch().may_be(comment, kind)]
    if not matches:
        return None
    # `id`, not `created_at` -- GitHub's REST created_at has one-second
    # resolution, and harmonic-forge#381's atomic ae-and-sweep can post two
    # comments inside the same second. `id` is strictly monotonic.
    return max(matches, key=lambda c: c["id"])


def footer_sha(comment: dict) -> str | None:
    match = FOOTER_SHA.search(comment.get("body", ""))
    return match.group(1) if match else None


def verify_body_sha256(comment: dict) -> bool:
    """Confirm the fetched comment body hasn't been edited
    since it was posted -- comments are mutable, and this is the only check
    standing between an edited sweep and a forged tier-R authorization once
    the sweep itself is the authority. Strips the reserved attestation
    footer, matching exactly what `l1_post.py` hashed before appending it
    (the rstripped pre-footer body). Returns True if
    there is nothing to verify against (no body-sha256 marker) -- absence
    is a missing-marker problem the caller already checks for separately,
    not a mismatch."""
    body = comment.get("body", "") or ""
    if FOOTER_BODY_SHA.search(body) is None:
        return True
    # harmonic-forge#1358: the LAST footer must end the body and verify against
    # the text before it, through the one shared check. `FOOTER_MARKER.sub`
    # would strip from the FIRST footer whose span reaches the end, so a copy
    # appended after the real footer was never examined.
    last = None
    for last in _ANY_FOOTER.finditer(body):
        pass
    if last is None or body[last.end():].strip():
        return False
    # harmonic-forge#1358 preclose pass 1: the body carries a digest, so its last
    # footer must carry one too; a digestless footer appended after the real one
    # would otherwise pass an edited body.
    if FOOTER_BODY_SHA.search(last.group(0)) is None:
        return False
    return footer_digest.marker_verifies(body, last.start(), last.group(0))


def current_head_sha() -> str:
    result = run("git", "rev-parse", "HEAD")
    if result.returncode:
        fail("cannot resolve checked-out HEAD")
    return result.stdout.strip()


#: harmonic-forge#791. A Lane 1 `handoff` is new scope and a Lane 3 `spec` is
#: an unapproved test plan; either one landing BETWEEN an authority and the
#: `ready-for-l3` it would extend to means that `ready-for-l3` covers a round
#: the authority never approved -- exactly hrse#2101's round 2, where the
#: AE at `829f8e54` carried forward to `ready-for-l3` at `21e587db` straight
#: through an intervening handoff and spec for that same round.
#:
#: Scoped to the (authority, candidate) WINDOW, not the whole thread. A
#: preclose refuter reproduced why that scoping matters, live, against
#: hrse#2095's real thread: an unrelated spec for a SEPARATE piece of work
#: (the production-backfill spec, posted while an earlier fix's AE was still
#: carrying forward to its own PASS) is not between that AE and the
#: `ready-for-l3` it authorizes -- so a thread-wide "any newer spec/handoff
#: anywhere" check refused a gate that had no round problem at all. Window
#: scoping is naturally immune: it only looks at what actually sits between
#: the two comments in THIS chain.
#:
#: harmonic-forge#1694 AC6: a Lane 1 `retest` (the operator's Retest ruling,
#: R-0222) is a round boundary too. A Retest sends the work back to Lane 3 for
#: a re-test under a corrected spec, so an AE or sweep posted before it
#: authorizes nothing after it, on its own SHA or a carried one.
ROUND_KINDS = ("handoff", "spec", "retest")

#: harmonic-forge#792 AC3. A Lane 1 `rework` can amend test cases after the
#: AE (operator-memory `feedback_rework_comments_invisible_to_lane3.md`), and
#: an AE carried past it would cover a scope nobody approved. Most reworks
#: don't: FAIL -> rework -> repush is the routine cycle `carry_forward`
#: exists for. Whether a rework changed test cases can't be read from its
#: prose, so it's declared: a rework is a round boundary UNLESS its body
#: states `**Test cases:** unchanged`. Fails closed. A rework that forgets the
#: line costs one extra AE; it can never carry an old AE over new cases.
TC_UNCHANGED = re.compile(r"(?im)^[ \t]*\**[ \t]*Test cases[ \t]*:?[ \t]*\**[ \t]*:?[ \t]*unchanged\.?[ \t]*$")


def same_sha(a: str | None, b: str | None) -> bool:
    """Prefix equality, 7+ hex (harmonic-forge#792 preclose finding): a gate
    report may state an abbreviated SHA while `l1_post`'s footer records it
    in full, and exact equality refused an approved PASS for that alone."""
    if not a or not b or min(len(a), len(b)) < 7:
        return False
    return a.startswith(b) or b.startswith(a)


def _is_round_artifact(comment: dict) -> bool:
    body = comment.get("body", "") or ""
    # harmonic-forge#1728: a round boundary is a block decision, so every kind
    # reads `may_be` (THE RULE), never the first raw match. This covers a
    # possible retest too (harmonic-forge#1694 reforge, D146): a retest is a
    # round boundary whatever its footer's verification state.
    if any(_watch().may_be(comment, kind) for kind in ROUND_KINDS):
        return True
    if _watch().may_be(comment, "rework"):
        # Preclose pass 1 sticky-wicket PATCH (issuecomment-7659598369): the
        # `**Test cases:** unchanged` exemption CLEARS a boundary, so it reads
        # `grants`; any other possible rework stays a boundary (fail-closed).
        # Preclose pass 2 sticky-wicket PATCH (issuecomment-7660034949): the
        # declaration counts only in visible text, never a fenced, indented or
        # quoted copy of another comment's line.
        return not (_watch().grants(comment, "l1", "rework")
                    and TC_UNCHANGED.search(_watch().markdown_strip.visible_text(body)))
    return bool(ROUND_HEADING.search(body))


def _round_artifact_between(comments: list[dict], lo_id: int, hi_id: int) -> dict | None:
    """The oldest round artifact (`handoff`, `spec`, or a test-case-changing
    `rework`) with `lo_id < id < hi_id`, or None."""
    found = [c for c in comments if lo_id < c["id"] < hi_id and _is_round_artifact(c)]
    return min(found, key=lambda c: c["id"]) if found else None


def _round_artifact_after(comments: list[dict], authority: dict) -> dict | None:
    """The oldest test-case-changing `rework` posted after `authority`, or
    None (harmonic-forge#792 preclose finding). The carry window only covers a
    new SHA; a rework amending test cases with no new push reuses the
    authority's own SHA and was never examined. Cross-family finding: a new
    handoff or spec at the same SHA is the same hole, so any round artifact
    counts. hrse#2095's interleaved spec is unaffected -- that gate ran on the
    carry path, which stays window-scoped."""
    found = [c for c in comments if c["id"] > authority["id"] and _is_round_artifact(c)]
    return min(found, key=lambda c: c["id"]) if found else None


def _rework_message(authority: dict, rework: dict) -> str:
    return (f"a new round artifact ({rework['html_url']}) was posted after {authority['html_url']} "
            "-- a fresh AE is required (a rework that changes no test cases can say "
            "`**Test cases:** unchanged`)")


def _watch():
    """The belt's classifier module, imported lazily: it is the network reader.
    Every lane-comment reader in this file classifies through it
    (harmonic-forge#1728)."""
    import lane_comment_grammar  # noqa: PLC0415 -- a sibling (sys.path set above)
    return lane_comment_grammar


def _own_kind(comment: dict) -> tuple[str, str] | None:
    """harmonic-forge#1694 (sticky-wicket PATCH, mechanism C): `(lane, kind)` of
    the comment's OWN footer, read with the belt's classifier
    (`watch_lane_posts._classify`, through `_own_marker`: visible markers only,
    walked back until one verifies). It is the reader `lane1_rebase` admits a
    retest with, so the predicates below can never see a different footer than
    the one admission saw: every retest `lane1_rebase` admits is one the AC6
    guard (`_retest_after`) sees, and a decoy footer quoted, fenced or indented
    after the real one is never read as the comment's kind."""
    return _watch()._classify(comment.get("body", "") or "")


def _own_sha(comment: dict) -> str | None:
    """harmonic-forge#1728: the `sha=` of the comment's OWN marker
    (`watch_lane_posts._own_marker`), the same marker `grants` admits by, so
    an admitted comment never supplies a sha from a decoy footer placed before
    its real one. Modeled on `_carry_forward.footer_fields`. `footer_sha`
    stays first-match for its outside readers."""
    import _carry_forward  # noqa: PLC0415 -- imports this module
    marker = _watch()._own_marker(comment.get("body", "") or "")
    if not marker:
        return None
    match = _carry_forward._FOOTER_FIELD["sha"].search(marker)
    return match.group(1) if match else None


def _is_lane3_gate_report(comment: dict) -> bool:
    """harmonic-forge#1694 AC5: a Lane 3 gate report that can show a gate ran.
    The belt's classifier reads its own footer as `('l3', 'gate-result')`
    (`kind=gate-result` + `posted-by=LANE3`), and its `body-sha256` is present
    and verifies (the body is unedited).

    The one named exception to `watch_lane_posts.grants` (reforge, D146): this
    grant keeps its own stricter reader -- `kind=gate-result` only, digest
    required -- and fails closed (a fresh AE at the head)."""
    body = comment.get("body", "") or ""
    if FOOTER_BODY_SHA.search(body) is None or not verify_body_sha256(comment):
        return False
    return _own_kind(comment) == ("l3", "gate-result")


def _gate_ran_under(comments: list[dict], authority: dict, candidate: dict) -> bool:
    """harmonic-forge#1694 AC5 (as amended by the pass-1 sticky-wicket PATCH,
    mechanism A, operator ruling D109): a valid Lane 3 PASS or FAIL report on a
    SHA gated under the authority sits strictly between `authority` and
    `candidate`. A BLOCKED report (the gate could not run), a report naming no
    SHA, and one naming any other SHA do not count.

    "Gated under the authority" is transitive: the authority's own SHA, or the
    SHA of a Lane 1 `ready-for-l3` that itself carried the authority under this
    rule. Walking the window in id order with `carried = {authority SHA}` and a
    flag `ran`, a `ready-for-l3` adds its SHA to `carried` only once `ran` is
    already set -- and once `ran` is set every later candidate carries anyway.
    So the walk reduces exactly to: a qualifying report gated at the
    authority's own SHA. A `ready-for-l3` posted before any gate ran (one Lane 3
    refused) never supplies a SHA, which is the circular proof pass 1 found:
    AE(X), ready(Y) refused, FAIL at Y, ready(Y) re-posted no longer carries.
    No other comment's SHA (a rework's, a sweep's) is ever a gated-under SHA."""
    import gate_ci  # noqa: PLC0415 -- lazy; a sibling (sys.path set above)
    authority_sha = _own_sha(authority)
    for report in comments:
        if not authority["id"] < report["id"] < candidate["id"]:
            continue
        if not _is_lane3_gate_report(report):
            continue
        body = report.get("body", "") or ""
        if gate_ci.verdict_of(body) not in ("PASS", "FAIL"):
            continue
        if same_sha(gate_ci.gated_sha(body), authority_sha):
            return True
    return False


def _retest_after(comments: list[dict], authority: dict) -> dict | None:
    """harmonic-forge#1694 AC6: the oldest comment that MAY BE a `retest`
    (`watch_lane_posts.may_be`: any visible marker naming it, verified or not,
    edited or not) posted after `authority`, wherever it sits relative to any
    carrying `ready-for-l3`. Reforge (operator D146): ending an authority is a
    block decision, so it reads the permissive reader; an edited or
    decoy-footered retest still ends the authority (fail-closed)."""
    found = [c for c in comments
             if c["id"] > authority["id"] and _watch().may_be(c, "retest")]
    return min(found, key=lambda c: c["id"]) if found else None


def carry_forward(comments: list[dict], authority: dict, head_sha: str) -> dict | None:
    """A Lane 1 `ready-for-l3` posted after the authorizing
    comment, naming the commit actually being gated, extends that
    authorization to a new SHA without requiring a fresh one for the
    routine fix-and-repush cycle -- UNLESS a handoff or spec sits between
    the authority and that `ready-for-l3` (harmonic-forge#791): that means
    new scope or a new, unapproved test plan landed before the carry, and
    the carry must not paper over it.

    harmonic-forge#1694 AC5: only a consumed authority carries. A Lane 3 PASS
    or FAIL report on a SHA gated under the authority (its own SHA, or one a
    `ready-for-l3` that itself carried it names -- which reduces to its own,
    `_gate_ran_under`) must sit between the authority and the carrying
    `ready-for-l3`; an AE no gate has run under does not reach a rebased SHA. AC6: a Lane 1 `retest`
    anywhere after the authority ends it, on the carry path too.

    Generalized from `ae`-only to any authorizing comment --
    parameter rename only, same body (it only ever read `authority["id"]`,
    nothing AE-specific) -- so the identical staleness protection applies
    when a tier-R sweep is the authority instead of an AE.

    harmonic-forge#858: an AE claiming the operator's standing grant (R-0374)
    never carries forward -- a new SHA needs a fresh Tier R PASS.

    harmonic-forge#874: neither does an auto-AE (R-0378). The toggle or the
    BATCH lease can lapse between a FAIL and the carry, and a carry posts
    nothing, so no post-time check would run on it."""
    import _auto_ae  # noqa: PLC0415 -- imports this module
    import _standing_grant  # noqa: PLC0415 -- imports this module
    if _standing_grant.cites_grant(authority.get("body", "")):
        return None
    if _auto_ae.cites_auto_ae(authority.get("body", "")):
        return None
    if _retest_after(comments, authority) is not None:
        return None
    candidates = [
        comment for comment in comments
        if comment["id"] > authority["id"]
        and _watch().grants(comment, "l1", "ready-for-l3")
        and same_sha(_own_sha(comment), head_sha)
        and _round_artifact_between(comments, authority["id"], comment["id"]) is None
        and _gate_ran_under(comments, authority, comment)
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda c: c["id"])


def _no_carry_message(comments: list[dict], authority: dict, name: str, authority_sha: str,
                      head_sha: str) -> str:
    """Why `carry_forward` returned None for `authority` (an AE or a tier-R
    sweep, called `name`). harmonic-forge#1694 AC5: when a `ready-for-l3` at
    the head was posted after the authority but no gate has run under it, say
    so -- re-posting a `ready-for-l3` cannot help; a fresh AE is needed."""
    retest = _retest_after(comments, authority)
    if retest is not None:
        return _rework_message(authority, retest)
    at_head = [c for c in comments if c["id"] > authority["id"]
               and _own_kind(c) == ("l1", "ready-for-l3") and same_sha(_own_sha(c), head_sha)]
    if at_head and not any(_gate_ran_under(comments, authority, c) for c in at_head):
        return (f"{name} ({authority['html_url']}) authorizes sha={authority_sha}, but no gate "
                f"has run under {authority['html_url']}; a ready-for-l3 does not carry it "
                f"(harmonic-forge#1694) -- post a fresh {name} at {head_sha}")
    return (f"{name} ({authority['html_url']}) authorizes sha={authority_sha}, but the target is "
            f"{head_sha} -- post a Lane 1 ready-for-l3 naming {head_sha}, or a fresh {name} "
            "at this commit")


def _sweep_fault(sweep: dict | None) -> str | None:
    """Why the newest sweep cannot back a gate, or None."""
    if sweep is None:
        return "no gate-readiness sweep"
    if parse_write_tier(sweep.get("body", "")) is None:
        return f"sweep ({sweep['html_url']}) {NO_TIER_MESSAGE}"
    if not verify_body_sha256(sweep):
        # harmonic-forge#861: the sweep's text names the cases and the tier the
        # gate runs at, so an edited sweep refuses at every tier, not only where
        # it is itself the authority (tier R).
        return (
            f"sweep ({sweep['html_url']}) body does not match its recorded body-sha256 -- it "
            "may have been edited since posting; a gate cannot start on an "
            "unverifiable sweep"
        )
    # harmonic-forge#1728: `latest_by_kind` selects permissively; admitting
    # the selected sweep reads `grants` (THE RULE).
    if not _watch().grants(sweep, "l1", "sweep"):
        return (
            f"the newest sweep candidate ({sweep['html_url']}) is not a verified Lane 1 sweep "
            "(its own footer is missing, does not verify, names another kind, or GitHub "
            "shows it edited) -- post a fresh sweep"
        )
    return None


def _ae_authority(comments: list[dict], ae: dict, head_sha: str) -> tuple[dict | None, str]:
    """`resolve_gate_authority`'s answer for the AE alone, whatever the sweep says."""
    if not _watch().grants(ae, "l1", "ae"):
        return None, (
            f"the newest AE candidate ({ae['html_url']}) is not a verified Lane 1 AE (its own "
            "footer is missing, does not verify, names another kind, or GitHub shows it "
            f"edited) -- post a fresh AE at {head_sha}"
        )
    ae_sha = _own_sha(ae)
    if ae_sha is None:
        return None, f"AE comment ({ae['html_url']}) has no parseable sha= marker"
    if same_sha(ae_sha, head_sha):
        if (rework := _round_artifact_after(comments, ae)) is not None:
            return None, _rework_message(ae, rework)
        return ae, f"authorized for {head_sha} by {ae['html_url']}"
    carry = carry_forward(comments, ae, head_sha)
    if carry is None:
        return None, _no_carry_message(comments, ae, "AE", ae_sha, head_sha)
    return carry, f"authorized for {head_sha} by {carry['html_url']}"


def resolve_gate_authority(comments: list[dict], head_sha: str) -> tuple[dict | None, str]:
    """Does an AE or tier-R sweep authorize executing `head_sha`? `(authority,
    message)` -- `authority` is None exactly when `message` is a refusal
    reason; otherwise `message` is a human-readable success line.

    The single decision `main()` and `post_lane_discussion.require_round_
    approval` both act on (harmonic-forge#791) -- the gate cannot start, and
    a PASS cannot be posted, on two different definitions of "approved". This
    mirrors `main`'s own AE-then-tier-R-fallback precedence exactly (an AE
    that exists but does not (even via carry-forward) cover `head_sha` is
    still a hard failure -- it does NOT fall through to the tier-R path,
    matching the pre-#791 behaviour this refactor must not change) and
    applies `carry_forward`'s round-window check identically to both the AE
    and the tier-R branch, so a tampered tier-R sweep is caught here exactly
    as `verify_body_sha256` already caught it inline in `main` before this
    was factored out.

    A refusal names the sweep's fault and the AE's fault together
    (harmonic-forge#1452 AC3): a sweep must postdate its AE, so repairing the
    sweep first and only then learning of the AE costs a second sweep.
    """
    sweep = latest_by_kind(comments, "sweep")
    ae = latest_by_kind(comments, "ae")
    faults = [fault] if (fault := _sweep_fault(sweep)) else []
    if ae is not None:
        authority, message = _ae_authority(comments, ae, head_sha)
        if sweep is not None and sweep["id"] <= ae["id"]:
            faults.append(f"no gate-readiness sweep posted after the most recent AE ({ae['html_url']})")
        if authority is None:
            faults.append(message)
        return (None, "; also: ".join(faults)) if faults else (authority, message)
    tier = parse_write_tier(sweep.get("body", "")) if sweep is not None else None
    if tier not in (None, "R"):
        faults.append(f"no AE comment and its sweep declares tier {tier} -- an AE is required above tier R")
    if faults:
        return None, "; also: ".join(faults)

    sweep_sha = _own_sha(sweep)
    if sweep_sha is None:
        return None, f"sweep ({sweep['html_url']}) has no parseable sha= marker"
    if same_sha(sweep_sha, head_sha):
        if (rework := _round_artifact_after(comments, sweep)) is not None:
            return None, _rework_message(sweep, rework)
        return sweep, f"authorized for {head_sha} by {sweep['html_url']}"
    carry = carry_forward(comments, sweep, head_sha)
    if carry is None:
        return None, _no_carry_message(comments, sweep, "sweep", sweep_sha, head_sha)
    return carry, f"authorized for {head_sha} by {carry['html_url']}"


def prod_run_refusal(comments: list[dict], authority: dict, issue: int,
                     head_sha: str, wanted: dict) -> str | None:
    """Why `authority` does not authorize the production run `wanted`
    (harmonic-forge#878, R-0377), or None.

    Three things a gate-readiness authority is not, at Tier P:
      * a carried-forward `ready-for-l3` or a tier-R sweep. A production run is
        irreversible; R-0209's carry path exists for the reversible retest
        cycle, and #858 already excluded standing-grant AEs from it. The
        authority must be the newest AE itself, its footer SHA exactly HEAD.
      * a tier. The sweep's tier is a ceiling -- the most permissive mention
        anywhere in its prose -- built for restricting, so it never grants.
      * any action other than the one the AE declares. Only `l1_post.py
        --prod-run` writes that declaration (`_prod_run`), so prose, a fenced
        quote, or another comment's footer never satisfies it."""
    ae = latest_by_kind(comments, "ae")
    # harmonic-forge#1728: the authority's OWN footer, never the first match.
    own = _own_kind(authority)
    kind = own[1] if own else None
    if (ae is None or kind != "ae" or authority.get("id") != ae.get("id")
            or not _watch().grants(ae, "l1", "ae")):
        return (f"the authority ({authority.get('html_url')}) is a {kind or 'non-l1-post'} comment, "
                "not the newest AE -- a production run is never carried forward or "
                f"sweep-authorized; post an AE with --prod-run at {head_sha}")
    # harmonic-forge#878 sticky-wicket PATCH (C1c): the AE is the record of
    # what was approved, so it must be the record as posted. A missing digest
    # or a mismatch -- including an edited prod-run field -- refuses.
    if FOOTER_BODY_SHA.search(ae.get("body", "")) is None or not verify_body_sha256(ae):
        return (f"AE ({ae['html_url']}) has no body-sha256 or does not match it -- it may have "
                "been edited since posting; re-post the AE with l1-post")
    declaration = _prod_run.declared(ae.get("body", ""))
    if declaration is None:
        return (f"AE ({ae['html_url']}) declares no production run -- post the AE with "
                f"`l1-post --prod-run {_prod_run.describe(wanted)}` at {head_sha}")
    faults = []  # harmonic-forge#1452 AC3: three comparisons on one declaration
    if declaration["issue"] != issue:
        faults.append(f"AE ({ae['html_url']}) declares a production run for issue "
                      f"{declaration['issue']}, not {issue}")
    if declaration["sha"] != head_sha:
        faults.append(f"AE ({ae['html_url']}) declares a production run at {declaration['sha']}, "
                      f"but HEAD is {head_sha} -- a production run is never carried to a new SHA")
    declared_action = _prod_run.action_of(declaration)
    if declared_action != wanted:
        faults.append(f"AE ({ae['html_url']}) authorizes {_prod_run.describe(declared_action)}, "
                      f"not {_prod_run.describe(wanted)}")
    return "; also: ".join(faults) or None


def _tier_fault(sweep: dict | None, required: str | None, head_sha: str) -> str | None:
    """Why the sweep's declared tier is not `required`, or None."""
    tier = parse_write_tier(sweep.get("body", "")) if sweep else None
    if required is None or tier == required:
        return None
    # harmonic-forge#878: an authorization at a different tier is not an
    # authorization at this one -- a Tier W AE never licenses a production run.
    if tier is None:
        # The AE may already be sound: say what the sweep owes, not a fresh AE.
        return (f"tier {required} is required -- the fresh sweep must declare it, "
                f"under an AE that authorizes {head_sha}")
    return (f"sweep ({sweep['html_url']}) declares tier {tier}, but tier {required} is required "
            f"-- post an AE and sweep at tier {required} naming {head_sha}")


def _wanted_run_fault(comments: list[dict], issue: int, head_sha: str, wanted: dict) -> str | None:
    """What a call with no authority still owes the production run it wants, or
    None when the newest AE authorizes this head and declares that run."""
    ae = latest_by_kind(comments, "ae")
    reason = (prod_run_refusal(comments, ae, issue, head_sha, wanted)
              if ae is not None and _watch().grants(ae, "l1", "ae") else None)
    if reason is None and ae is not None and _ae_authority(comments, ae, head_sha)[0] is not None:
        return None
    return reason or (f"a production run is wanted, so a fresh AE must carry "
                      f"`--prod-run {_prod_run.describe(wanted)}` at {head_sha}")


def tier_w_availability() -> str | None:
    """The disposable-graph availability line, from the consuming repo's own
    gate-adapter manifest (`tier_w_message.text`), or None when it declares
    none (harmonic-forge#721).

    It names a container, ports and task names, so it is the repo's data, not
    platform code -- ADR-008 Decision 1 applied to a string. Printed on every
    successful readiness check, which is the last thing a Lane 3 session runs
    before a gate, so it reaches the session at the moment it decides what a
    spec needs rather than waiting to be looked up. A manifest that carried it
    for weeks with nobody finding it is the whole finding: being present
    somewhere is not discoverability.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gate"))
    import adapter  # noqa: PLC0415

    entry = adapter.declared("tier_w_message")
    return entry.get("text") if entry else None


def _marker() -> Path:
    git_dir = subprocess.run(["git", "rev-parse", "--absolute-git-dir"],
                             capture_output=True, text=True, check=True).stdout.strip()
    return Path(git_dir) / "LANE3_ACTIVE"


def clear_marker() -> None:
    """Remove a marker an earlier gate left, so it never survives a refusal
    (harmonic-forge#792). Runs after argument parsing, so `--help` or a usage
    error exits first and a live marker is untouched (harmonic-forge#1117)."""
    _marker().unlink(missing_ok=True)


def _session_owner() -> int | None:
    """`lane3_marker.session_owner()`: the function `--print-owner` and the
    marker's reader use, so writer and reader agree on "who am I"."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lane"))
    import lane3_marker  # noqa: PLC0415
    return lane3_marker.session_owner()


def mark_active(owner: int | None = None) -> None:
    """Write `LANE3_ACTIVE` in this worktree's git dir, unlocking gate-checkout
    (harmonic-forge#138). Called only after every readiness check passed, so
    `--help` or a refusal never leaves a marker (harmonic-forge#1117).

    harmonic-forge#1689: the marker names its owner (`owner_pid=`), or
    `forge_onboard`'s advance guard (hrse#1757) reads it as ownerless and
    advances a worktree mid-gate. `owner` defaults to this session's owner; no
    owner refuses rather than writing a marker that disables the guard. The
    write is a temp file plus rename in the git dir, and a failure between the
    two removes the temp file."""
    if owner is None:
        owner = _session_owner()
    if not owner:
        print("lane3-begin: could not resolve this session's owner pid; refusing to "
              "write a marker that would disable the advance guard", file=sys.stderr)
        sys.exit(1)
    marker = _marker()
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    # harmonic-forge#1689 REFORGE: only writer-generated values, never a path
    # or an environment-derived string, so nothing untrusted reaches the file.
    content = f"owner_pid={owner}\nstarted_at={started_at}\n"
    # Reforge pass-2 sticky-wicket PATCH: a terminating signal between the temp
    # write and the rename would bypass the cleanup below (it is an exception
    # handler), so they are held until the rename or cleanup is done; the
    # restored mask then delivers any held signal. SIGKILL cannot be held.
    held = {signal.SIGTERM, signal.SIGHUP, signal.SIGINT}
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, held)
    try:
        tmp = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=marker.parent,
                                          prefix=".LANE3_ACTIVE.", delete=False)
        try:
            with tmp:
                tmp.write(content)
            os.replace(tmp.name, marker)
        except BaseException:
            Path(tmp.name).unlink(missing_ok=True)
            raise
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)
    print(f"lane3-begin: {Path.cwd()} marked Lane 3-active", file=sys.stderr)


def _record_precheck(argv: list[str]) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "precheck"))
    import gate_receipt  # noqa: PLC0415
    try:
        gate_receipt.record("tools/gh/check_lane3_ready.py", list(argv))
    except (gate_receipt.ReceiptRefused, gate_receipt.Deadline, OSError) as exc:
        print(f"[check-lane3-ready] precheck receipt not written ({exc})", file=sys.stderr)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--issue", type=int, default=None,
        help=(
            "Validate this issue number directly instead of deriving it from "
            "the current branch's l1-post receipt. Required when the worktree "
            "is on a stale/unrelated branch (a prior gate's) or is already "
            "detached (gate-checkout's normal fallback whenever "
            "Lane 2 still holds the target branch leaves no named branch for "
            "issue_for_branch() to resolve at all)."
        ),
    )
    parser.add_argument(
        "--require-tier", choices=("R", "W", "P"), default=None,
        help=(
            "harmonic-forge#878: refuse unless the newest sweep's declared write "
            "tier is exactly this one, on top of every check the default run "
            "makes. HRSE2's scripts/gate_production_run.py passes `P`, so a "
            "production run needs a Tier P authorization for the checked-out SHA. "
            "--require-prod-run implies `P`, and `R` or `W` beside it is a usage "
            "error (harmonic-forge#1640)."
        ),
    )
    parser.add_argument(
        "--require-prod-run", default=None, metavar="SPEC",
        help=(
            "harmonic-forge#878 (R-0377): refuse unless the newest AE, at exactly "
            "the checked-out SHA (never a carried-forward ready-for-l3 or a sweep), "
            "declares this production run in its l1-post footer: "
            "script=scripts/1-<name>.py[,apply] or count-label=<Label>. The sweep's "
            "tier never grants one, but it must be P: this flag implies --require-tier P "
            "(harmonic-forge#1640). HRSE2's scripts/gate_production_run.py passes it."
        ),
    )
    parser.add_argument(
        "--mark-active", action="store_true",
        help=(
            "harmonic-forge#1117: on a passed readiness check only, write "
            "<git-dir>/LANE3_ACTIVE naming this session's owner pid "
            "(harmonic-forge#1689; mise run lane3-begin passes this). --help, "
            "a usage error, a refusal or an unresolvable owner exits before "
            "the marker is written."
        ),
    )
    parser.add_argument(
        "--json", action="store_true",
        help=(
            "harmonic-forge#878: on success print exactly one JSON object, "
            "{repo, issue, head_sha, tier, authority_url, authority_id, prod_run}, "
            "and nothing else on stdout. A refusal still exits 1 with its reason "
            "on stderr."
        ),
    )
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    refused = False
    # harmonic-forge#1452 AC3: the precheck form prints an argument fault and
    # checks on; it exits 1 below, before the ready line and the receipt.
    required_tier = args.require_tier or ("P" if args.require_prod_run is not None else None)
    if args.require_prod_run is not None and args.require_tier not in (None, "P"):
        message = (f"--require-prod-run requires tier P; --require-tier {args.require_tier} "
                   "cannot authorize a production run (R-0377)")
        if args.mark_active:
            # harmonic-forge#1640: a usage error, so it exits before --mark-active
            # clears a live marker (clear_marker's docstring, harmonic-forge#1117).
            fail(message)
        report(message)
        refused, required_tier = True, None  # which tier was meant is unknown
    if args.mark_active:
        # harmonic-forge#792: a stale marker never survives a refusal, this one included.
        clear_marker()
        # harmonic-forge#1291 (REFORGE, issuecomment-7002756185): --mark-active's
        # own backstop, before any read or marker write, however it was spelled.
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import _preflight  # noqa: PLC0415
        refusal = _preflight.require("tools/gh/check_lane3_ready.py",
                                     argv if argv is not None else sys.argv[1:])
        if refusal:
            fail(refusal)
    wanted = None
    if args.require_prod_run is not None:
        try:
            wanted = _prod_run.parse_spec(args.require_prod_run)
        except ValueError as exc:
            if args.mark_active:
                fail(f"--require-prod-run: {exc}")
            report(f"--require-prod-run: {exc}")
            refused = True

    repo = current_repo()
    apply_project_identity(repo)  # harmonic-forge#804
    if args.issue is not None:
        issue = args.issue
    else:
        issue = issue_for_branch(current_branch())
    comments = fetch_comments(repo, issue)
    head_sha = current_head_sha()

    authority, message = resolve_gate_authority(comments, head_sha)
    sweep = latest_by_kind(comments, "sweep")
    tier_fault = _tier_fault(sweep, required_tier, head_sha)
    if authority is None:
        faults = [message, tier_fault,
                  _wanted_run_fault(comments, issue, head_sha, wanted) if wanted is not None else None]
        fail(f"{repo}#{issue}: {'; also: '.join(f for f in faults if f)} -- before starting a Lane 3 gate")

    # resolve_gate_authority admitted above, so this sweep already grants.
    tier = parse_write_tier(sweep.get("body", "")) if sweep else None
    faults: list[str] = []  # harmonic-forge#1452 AC3: one refusal names them all
    if tier_fault and args.require_tier is not None:
        faults.append(tier_fault)
    prod_run = None
    if wanted is not None:
        reason = prod_run_refusal(comments, authority, issue, head_sha, wanted)
        if reason is not None:
            faults.append(reason)
        prod_run = _prod_run.declared(authority.get("body", ""))
    if tier_fault and args.require_tier is None:
        # harmonic-forge#1640: --require-prod-run implies tier P, so Lane 3's
        # own readiness run agrees with the runner's before a grant is spent.
        # After prod_run_refusal, so a sweep authority still reads "not the
        # newest AE" first.
        faults.append(tier_fault)
    if faults:
        fail(f"{repo}#{issue}: " + "; also: ".join(faults))
    if refused:
        raise SystemExit(1)
    if args.mark_active:
        mark_active()
    # harmonic-forge#1291 (sticky-wicket PATCH c): a passed readiness run without
    # --mark-active is the precheck form of lane3-begin's --mark-active run. Its
    # receipt is recorded last, after every step that can still fail the run.
    precheck_argv = None if args.mark_active else (argv if argv is not None else sys.argv[1:])
    if args.json:
        print(json.dumps({
            "repo": repo,
            "issue": issue,
            "head_sha": head_sha,
            "tier": tier,
            "authority_url": authority["html_url"],
            "authority_id": authority["id"],
            "prod_run": prod_run,
        }))
        if precheck_argv is not None:
            _record_precheck(precheck_argv)
        return
    print(f"[check-lane3-ready] {repo}#{issue}: sweep ({sweep['html_url']}), tier {tier} "
          f"-- ready, {message}")
    availability = tier_w_availability()
    if availability:
        print(availability)
    if precheck_argv is not None:
        _record_precheck(precheck_argv)


if __name__ == "__main__":
    main()
