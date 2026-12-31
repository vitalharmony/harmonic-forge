#!/usr/bin/env python3
"""Atomic Lane 1 status posting capability for a private-repo incident."""

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

import _preflight
from _sweep_tier import NO_TIER_MESSAGE, parse_write_tier

PLATFORM_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PLATFORM_ROOT / "tools" / "onboard"))
from manifest_invoking import ManifestError, refuse_board_ci, require_onboarded
from manifest_identity import apply_project_identity, project_for_path
import manifest_scope  # (harmonic-forge#1596: the home-repo rule)

# harmonic-forge#219: shared item-list cache, consolidating 4 previously
# independent duplicate `gh project item-list` fetches. Falls back to a
# direct, uncached fetch if ~/harmonic-forge isn't present -- this script
# has zero prior dependency on that repo existing.
sys.path.insert(0, str(PLATFORM_ROOT / "tools" / "gh"))
try:
    import item_list_cache as _item_list_cache
except ImportError:
    _item_list_cache = None

# harmonic-forge#745 AC1: reuse the same CI-conclusion check harmonic-forge#504's
# gate uses, so the readiness-marker snapshot can never diverge from what
# Lane 3's own CI-outrun guard already considers authoritative.
import gate_ci
import markdown_strip  # (harmonic-forge#1718: the Affected Files table reader)
import _caller_path
sys.path.insert(0, str(PLATFORM_ROOT / "tools" / "telemetry"))
try:
    import eras as _eras  # harmonic-forge#1000: the one reader of a spec's classes= footer
except ImportError:  # pragma: no cover - platform checkout absent
    _eras = None

# harmonic-forge#691 (AC1'). The belt-candidate writer, core since
# harmonic-forge#1593, so it is imported unconditionally.
import candidate_store

# harmonic-forge#1564: a posted handoff discharges the issue's recorded R-0352
# deferral at the writer, so Lane 1's belt stops watching it for a `go`.
# Core (`tools/gh/deferral_store.py`); the same graceful-absence posture.
try:
    import deferral_store as _deferral_store
except ImportError:
    _deferral_store = None

# a private-repo incident: R-0128 (harmonic-forge#496) fixed the READ side
# (check_lane3_ready.py refuses to execute without the exact `<PREFIX><N>` heading)
# but left the write side loose -- AE_HEADING/SWEEP_HEADING below only required the
# leading keyword, not the prefix+number. Reuse batch_auth's manifest-derived table;
# on a broken manifest it maps nothing (harmonic-forge#1596), and only a failed
# import falls back to the table below (a recorded residual), so a missing import
# never blocks a real post over a heading-strictness nicety.
sys.path.insert(0, str(PLATFORM_ROOT / "tools" / "hooks"))
import check_receipt  # (harmonic-forge#1134: reuse a same-SHA scratch receipt)
from blind_repeat import REMOTE_FIX_MARKER  # (harmonic-forge#1750)
try:
    from batch_auth import REPO_PREFIXES as _REPO_PREFIXES
except ImportError:
    _REPO_PREFIXES = {
        "vitalharmony/hrse": "H",
        "vitalharmony/harmonic-forge": "F",
        "vitalharmony/cymagraph-infra": "I",
        "vitalharmony/openclaw-projects": "O",
    }


def _repo_prefix(repo: str) -> str | None:
    return _REPO_PREFIXES.get(repo)

# harmonic-forge#687: a posted handoff discharges the owed-handoff record
# `gh_issue.py` wrote at filing time. Same optional shape as the cache above
# and for the same reason -- this script must keep working with no
# ~/harmonic-forge present, and an absent store is a missed discharge, never
# a failed post.
sys.path.insert(0, str(PLATFORM_ROOT / "tools" / "hooks"))
try:
    import handoff_owed as _handoff_owed
except ImportError:
    _handoff_owed = None
# harmonic-forge#1126 AC2: a verified post owes its task-list entry an update.
try:
    import tasklist_owed as _tasklist_owed
except ImportError:
    _tasklist_owed = None
# harmonic-forge#1398: a verified post is a real lane action, the afk idle clock's input.
try:
    import afk_toggle as _afk_toggle
except ImportError:
    _afk_toggle = None

# harmonic-forge#838: a sibling module, imported by path so the check works
# however this file is loaded (tests load it by file location).
sys.path.insert(0, str(Path(__file__).resolve().parent))
import gh_copy  # (harmonic-forge#2167: never raises)
import pitch_receipt
import sticky_receipt
import orphan_report  # (hrse#2218: report-only, never changes a post)
import _prod_run
import _scenario_trace
import _consumers_field  # (harmonic-forge#1502)
import _external_field  # (harmonic-forge#1693)
import _scratch, _dry_run_failures  # (harmonic-forge#949, harmonic-forge#1544)
import post_result  # (harmonic-forge#2183: the JSON line per outcome)
import _manifest_compare  # (harmonic-forge#1539)
import _carry_forward  # (harmonic-forge#1036)
import _retest  # (harmonic-forge#1694)
import _lane3_env  # (harmonic-forge#1218)
import ui_grant  # (harmonic-forge#1274)
import _route_snapshot  # (harmonic-forge#1231)
import route_store  # (harmonic-forge#1318; on sys.path through _route_snapshot)
import ci_outage  # (harmonic-forge#1565)

HANDOFF_HEADINGS = [
    "Issue", "Lane 3 Gate Variant", "Affected Files", "Root Cause / Entry Point",
    "Scenario Trace", "Design Alternatives Considered", "Load-Bearing Assumptions",
    "Consumers and Equivalents", "External Equivalents", "Live Probe", "Delegated Judgment Calls", "Pre-Flight Preconditions",
    "Implementation Spec",
    "Test Cases (for Lane 3)", "Read-Before-Edit Instruction", "Ambiguity Gate",
]
TC_ID = re.compile(r"\bTC[- ]?(\d+)\b", re.I)

# a private-repo incident (pre-close panel): a sweep entry must be a LINE, must name its own
# case, and must carry text. The deleted TC_STATUS pattern enforced all three
# incidentally, and only its `pass|fail|blocked` vocabulary was ever the defect
# -- dropping the whole pattern also dropped line-anchoring, identifier binding
# and non-emptiness. Measured on the panel's own reproductions: bare ordinals
# ("1.\n2.\n3."), entries naming a case that does not exist, entries about
# something else entirely, and the spec pasted back verbatim as its own sweep
# all validated. `TC_ID` is unanchored by design (it must find mentions in a
# spec's prose), so it can never carry this job; `LIST_ITEM` already anchors,
# which is why the list scheme was never this weak.
SWEEP_TC_ENTRY = re.compile(
    r"(?m)^[ \t]*(?:[-*][ \t]+|\d+\.[ \t]*)\**[ \t]*TC[- ]?(\d+)\b\**[ \t]*[-\u2014:.]?[ \t]*(.*)$",
    re.I,
)
#: harmonic-forge#1000: the same entry with a suffixed case id (`TC7b`). Used only
#: when the spec's `classes=` footer names the cases, so a spec without one is
#: validated exactly as before.
SWEEP_TC_ENTRY_SUFFIXED = re.compile(
    r"(?m)^[ \t]*(?:[-*][ \t]+|\d+\.[ \t]*)?\**[ \t]*TC[- ]?(\d+[a-z]?)\b\**[ \t]*[-\u2014:.]?[ \t]*(.*)$",
    re.I,
)
#: harmonic-forge#1000: the fabricated-outcome check for the footer path, which
#: alone accepts suffixed ids; the shared pattern above stays as it was (AC3).
SWEEP_FABRICATED_OUTCOME_SUFFIXED = re.compile(
    r"(?mi)^[ \t]*(?:[-*][ \t]+|\d+\.[ \t]*)\**[ \t]*TC[- ]?\d+[a-z]?\b\**[ \t]*[-\u2014:.]?[ \t]*(pass|passed|fail|failed)\b"
)
SWEEP_LIST_ENTRY = re.compile(r"(?m)^[ \t]*\d+\.[ \t]*\**[ \t]*(.*)$")
# Only `pass`/`fail` are fabrications at sweep time. `ready` and `blocked` are
# both knowable before execution and stay legal.
SWEEP_FABRICATED_OUTCOME = re.compile(
    r"(?mi)^[ \t]*(?:[-*][ \t]+|\d+\.[ \t]*)\**[ \t]*TC[- ]?\d+\b\**[ \t]*[-\u2014:.]?[ \t]*(pass|passed|fail|failed)\b"
)

# a private-repo incident: Lane 3 specs number their cases as an ordinary markdown list at
# least as often as they use TC<n> -- 3 of the 5 most recent used no TC
# identifier at all. Requiring the identifier made the sweep cross-check
# unrunnable on those, and the workaround (posting via lane-comment) still
# produced an artifact Lane 3 accepts, so the validation silently did not
# happen. Fall back to list numbering, scoped to the spec's own test-case
# section so unrelated numbered lists elsewhere in the body are not counted.
# Matches both real formats: a spec's "### Test cases" and a sweep's
# "### Per-case readiness". Deliberately not a bare "cases?" -- that would
# also catch "### Edge cases" and count the wrong list.
CASE_HEADING = re.compile(
    r"(?im)^#{2,4}\s*.*\b(?:test\s+cases?|per-case|case\s+readiness)\b")
LIST_ITEM = re.compile(r"(?m)^\s*(\d+)\.\s")


#: harmonic-forge#472's lead block, as case-scanning sees it. Stripped before
#: any case identifier is read, because the two features collide by
#: construction the moment both are required:
#:
#:   **Next:** re-gate TC3 after the fix.
#:
#: On a sweep with no `### Per-case readiness` heading, `_case_section` falls
#: back to the WHOLE BODY, so that one line adds a phantom `TC3` and
#: `validate_sweep` rejects a correct sweep with "case IDs must exactly match
#: spec (expected ['1','2'], got ['1','2','3'])". Reproduced live before this
#: line existed; it is the concrete form of the issue's AC5.
#:
#: Line-scoped, and only these labels: a case entry is `1. TC1 — ...` or
#: `- TC1 ...`, so a `**Label:** ...` line can never be one, in a spec or a
#: sweep. A blanket "skip everything before the first heading" would have
#: deleted the whole body of a spec that uses bare TC<n> markers and no
#: heading at all — the shape a private-repo incident exists to keep working.
#: a private-repo incident added five more label names once LEAD_FIELDS grew past
#: sweep/ae. `validate_sweep` runs `case_ids()` over a fetched SPEC body too
#: (not just the sweep being validated), and a spec now carries its own
#: `**Cases:** ...` lead line -- unstripped, it risks nothing today (no
#: label here is a bare digit line `LIST_ITEM` or `TC_ID` could latch onto),
#: but the whole point of this set is "known lead labels, stripped before
#: case-scanning" rather than "labels observed to be safe so far".
LEAD_LINE = re.compile(
    r"(?im)^[ \t]*\**[ \t]*(?:Readiness|Blockers|Next|Authorized|Status|Change"
    r"|Scope|Target|Verified|Finding|Cases|Verdict|Carried)"
    r"[ \t]*\**[ \t]*:.*$")


def _case_section(body: str) -> tuple[str, bool]:
    """Return the case section, or the whole body when no heading exists.

    a private-repo incident: a spec organizing its cases under sub-headings ("### Group A"
    directly beneath a "## Test cases" heading) used to have its section
    cut to empty -- NEXT_HEADING matched the very next line, which was the
    first group sub-heading, not the section's real end. A sub-heading
    nested *under* the case heading is part of the case section; only a
    heading at the same level or shallower (### under ##, or ## itself)
    genuinely exits it. Deeper-still headings (#### under a ### case
    heading) are handled the same way, generalized rather than hardcoded
    to the two-level "## / ###" shape observed live.

    a private-repo incident: CASE_HEADING's "test case" vocabulary also matches a
    per-case heading phrased naturally as "### TC1 -- test case 1: ...".
    Taking the FIRST such match (harmonic-forge#401's spec) picked TC1's
    own heading as if it were the section label, truncating the section
    to TC1's body and silently dropping every other case. A heading that
    itself carries a case identifier (TC_ID) is a per-case heading, not
    the section label -- skip any match with one, and keep looking. If
    every CASE_HEADING match on a spec carries its own TC_ID, there is no
    real section heading at all (only naturally-worded per-case ones),
    and this correctly falls through to has_case_heading=False, the same
    whole-body TC<n> scan already used for a spec with bare TC<n> markers
    and no heading whatsoever.
    """
    body = LEAD_LINE.sub("", body)
    match = None
    for candidate in CASE_HEADING.finditer(body):
        if TC_ID.search(candidate.group(0)):
            continue
        match = candidate
        break
    if not match:
        return body, False
    level = len(re.match(r"#{1,4}", match.group(0)).group(0))
    next_heading = re.compile(rf"(?m)^#{{1,{level}}}\s")
    rest = body[match.end():]
    following = next_heading.search(rest)
    return (rest[:following.start()] if following else rest), True


# harmonic-forge#1022: a Lane 3 Tier P spec numbers its cases P1..Pn in a
# table under a bare "### Cases" heading. That is the TC scheme with another
# letter, so it is rewritten into the TC shape -- heading and line-leading ids,
# inside that one section only -- and then validated by the unchanged TC path.
# Prose P<n> is never rewritten, so it can never become a case.
BARE_CASES_HEADING = re.compile(r"(?im)^(#{2,4})[ \t]*cases[ \t]*$")
LEADING_P_ID = re.compile(
    r"(?m)^([ \t]*(?:[-*][ \t]+|\d+\.[ \t]*|\|[ \t]*)?\**[ \t]*)P(\d+)\b")


def _tier_p_ids(spec_body: str) -> set[str]:
    """The line-leading `P<n>` ids under a spec's bare `Cases` heading, up to
    the next heading of the same or higher level; empty when there are none."""
    # Only a spec that declares Write tier P: a P<n> under a stray "Cases"
    # heading in any other spec is never a case. Other headings do not matter,
    # so an incidental "Test case ..." heading cannot switch the check off.
    if parse_write_tier(spec_body) != "P":
        return set()
    match = BARE_CASES_HEADING.search(spec_body)
    if not match:
        return set()
    rest = spec_body[match.end():]
    following = re.compile(rf"(?m)^#{{1,{len(match.group(1))}}}\s").search(rest)
    section = rest[:following.start()] if following else rest
    return {m.group(2) for m in LEADING_P_ID.finditer(section)}


def _canonicalize_tier_p(body: str, sweep: bool = False) -> tuple[str, bool]:
    """(body, rewritten). A spec is rewritten only under a bare `Cases`
    heading; a sweep under that heading or its usual case heading."""
    match = BARE_CASES_HEADING.search(body)
    if match:
        level = len(match.group(1))
        heading = ("#" * level) + (" Per-case readiness" if sweep else " Test cases")
        start, end = match.start(), match.end()
    elif sweep and (case := CASE_HEADING.search(body)):
        level = len(case.group(0)) - len(case.group(0).lstrip("#"))
        heading, start, end = case.group(0), case.start(), case.end()
    else:
        return body, False
    rest = body[end:]
    following = re.compile(rf"(?m)^#{{1,{level}}}\s").search(rest)
    section, tail = (rest[:following.start()], rest[following.start():]) if following else (rest, "")
    return body[:start] + heading + LEADING_P_ID.sub(r"\1TC\2", section) + tail, True


def _classify_case_ids(body: str) -> tuple[set[str], bool]:
    """Case identifiers plus whether they came from TC<n> markers (vs. a plain
    numbered list) -- both branches return plain digit strings, so the caller
    cannot tell which scheme was used from the ids alone; validate_sweep needs
    that distinction to decide whether the strict "TCn: status" line format
    applies (a private-repo incident follow-up).

    a private-repo incident: TC<n> matching used to run over the whole comment before the
    section-scoped list-numbering fallback got a turn, so a single incidental
    "TC6" in a Basis/precondition paragraph -- outside the actual test-cases
    section -- pre-empted a spec that numbers its cases as a plain 1..N list.
    Scope the TC<n> search to the same section CASE_HEADING already isolates
    for the list path, and only fall back to a whole-body TC<n> search when no
    case-heading exists at all (a spec using bare TC<n> markers with no
    recognizable "### Test cases" heading should still validate).
    """
    section, has_case_heading = _case_section(body)
    if not has_case_heading:
        ids = set(TC_ID.findall(section))
        return ids, bool(ids)
    # a private-repo incident follow-up 2: a numbered-list case (e.g. "12. ... TC4 ...") can
    # cross-reference an earlier case by its number *inside* the section
    # itself, not just in prose outside it -- observed live on a private-repo incident's
    # spec. Prefer the section's own numbered-list structure whenever one
    # exists; only treat TC<n> as the case-numbering scheme when the section
    # has no plain "N. " list at all (the genuine "- TC1: a" shape).
    list_ids = set(LIST_ITEM.findall(section))
    if list_ids:
        return list_ids, False
    return set(TC_ID.findall(section)), bool(TC_ID.findall(section))


def _case_sort_key(case: str) -> tuple[int, str]:
    """`7` before `7b` before `8` (harmonic-forge#1000); `key=int` crashes on `7b`."""
    match = re.match(r"(\d+)(.*)", case)
    return (int(match.group(1)), match.group(2)) if match else (sys.maxsize, case)


def footer_case_ids(spec_body: str) -> set[str]:
    """harmonic-forge#1000: the case ids a Lane 3 spec's footer names in its
    `classes=` field (harmonic-forge#893), or an empty set when the field is
    missing, `absent` or empty. The footer is the spec's own record of its
    cases; a prose mention of another issue's `TC<n>` is never one."""
    lines = [line.strip() for line in (spec_body or "").splitlines() if line.strip()]
    footer = lines[-1] if lines and lines[-1].startswith("<!--") else ""
    return set(_eras.parse_case_map(footer, "classes")) if _eras is not None else set()


def case_ids(body: str) -> set[str]:
    """Case identifiers in a spec or sweep: TC<n> if present, else list numbers."""
    return _classify_case_ids(body)[0]
TEMPLATE_PLACEHOLDER = re.compile(
    r"\{(?:url|labels|quoted line or condition that is the root cause|"
    r"explicit step-by-step instruction for Lane 2 — no ambiguity)\}"
    r"|\{(?:standard \(|none \| )"
)
RESERVED_MARKER = "<!-- l1-post "


def run(*args: str, cwd: Path | None = None,
        env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    # harmonic-forge#1425: a board command (`gh project ...`) in a lane carries
    # the projects slot's token; the lane's own token cannot read a user board.
    if env is None and args[:2] == ("gh", "project"):
        from projects_token import NoLaneToken, projects_env
        try:
            env = projects_env(list(args))
        except NoLaneToken as exc:  # harmonic-forge#1466: never a keyring call
            return subprocess.CompletedProcess(list(args), 1, "", str(exc))
    return subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True, check=False)


def board_run(cmd: Iterable[str], owner: str) -> subprocess.CompletedProcess[str]:
    """A board read handed to item_list_cache (`gh api graphql` or `gh project`):
    in a lane it carries the projects slot's token for `owner`'s board
    (harmonic-forge#1425, projects_token.projects_env)."""
    from projects_token import NoLaneToken, projects_env
    cmd = list(cmd)
    try:
        env = projects_env(cmd, owner=owner)
    except NoLaneToken as exc:  # harmonic-forge#1466: never a keyring call
        return subprocess.CompletedProcess(cmd, 1, "", str(exc))
    return run(*cmd, env=env)


def _pr_lookup_env() -> dict[str, str]:
    """harmonic-forge#964: one branch's open-PR lookup names itself to the gh shim,
    which otherwise refuses `pulls?head=` as a full PR-list scan."""
    return {**os.environ, "GH_SHIM_CALLER": "l1_post"}


# The pre-post check must not inherit the ambient temp root. A transient
# ``.git`` there makes every fixture below it look as though it belongs to an
# unrelated repository and can cause correct SHAs to be refused.
CHECK_TMP_BASE = Path.home() / ".cache" / "l1-post-check"


def _private_check_tmp(base: Path | None = None) -> tuple[Path, dict[str, str]]:
    """Return a fresh private temp directory and an environment using it."""
    base = base or CHECK_TMP_BASE
    base.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="check-", dir=base))
    env = dict(os.environ)
    for name in ("TMPDIR", "TMP", "TEMP"):
        env[name] = str(root)
    return root, env


def fail(message: str) -> None:
    raise SystemExit(f"[l1-post] {message}")


def fail_remote(message: str) -> None:
    """harmonic-forge#1750: a refusal whose fix is GitHub state (a board field,
    a milestone) ends with the blind-repeat guard's marker line, so one
    unchanged rerun after the fix is allowed."""
    fail(f"{message}\n{REMOTE_FIX_MARKER}")


def _strip_remote_marker(text: str) -> str:
    lines = text.splitlines()
    return "\n".join(lines[:-1]) if lines and lines[-1] == REMOTE_FIX_MARKER else text


def _collect(steps: list) -> list:
    """harmonic-forge#1017: run every fast-stage validator and refuse once.

    Each step is a zero-argument callable. A `SystemExit` raised by `fail()`
    (its text starts `[l1-post] `) is caught and the next step still runs; any
    other exception propagates. One failure re-raises that exact exit, so its
    text is byte-identical to before; two or more refuse with a numbered list.
    Returns the step results when every step passed."""
    results, failures = [], []
    for step in steps:
        try:
            results.append(step())
        except SystemExit as exc:
            if not str(exc).startswith("[l1-post] "):
                raise
            failures.append(exc)
    if len(failures) == 1:
        raise failures[0]
    if failures:
        # harmonic-forge#1750: the combined refusal carries the remote-fix
        # marker, once and last, only when every item carried it; each item's
        # own marker line is stripped before numbering.
        texts = [str(exc)[len('[l1-post] '):] for exc in failures]
        remote = all(text.splitlines()[-1:] == [REMOTE_FIX_MARKER] for text in texts)
        message = f"{len(failures)} problems:\n" + "\n".join(
            f"{n}. {_strip_remote_marker(text)}" for n, text in enumerate(texts, 1))
        fail(message + (f"\n{REMOTE_FIX_MARKER}" if remote else ""))
    return results


def _once(fetch):
    """`fetch()` on first call, its result after: one fetch per post. A
    refusal is cached too, so a failed read is not retried by every later
    step `_collect` runs (harmonic-forge#1192 AC7)."""
    cache: list = []

    def get():
        if not cache:
            try:
                cache.append((True, fetch()))
            except SystemExit as exc:
                cache.append((False, exc))
        ok, value = cache[0]
        if not ok:
            raise value
        return value
    return get


def _spec_body(repo: str, spec_comment, issue: int) -> str:
    """The referenced Lane 3 spec's body, or `fail()`. The comment must be on
    this repo's `issue` and carry the Lane 3 spec marker (a `kind=spec`
    footer or a `Lane 3 Test Spec` heading): a `--spec-comment` naming any
    other comment would let its footer decide which cases are live
    (harmonic-forge#1115 sticky-wicket PATCH 2)."""
    spec = run("gh", "api", f"repos/{repo}/issues/comments/{spec_comment}",
               "--jq", "{body: .body, issue_url: .issue_url}")
    if spec.returncode:
        fail("cannot fetch referenced Lane 3 spec")
    try:
        data = json.loads(spec.stdout)
        body, issue_url = data.get("body") or "", data.get("issue_url") or ""
    except (ValueError, AttributeError):
        fail(f"cannot read referenced Lane 3 spec comment {spec_comment}")
    want = f"/repos/{repo}/issues/{issue}".lower()
    if not issue_url.lower().rstrip("/").endswith(want):
        fail(f"--spec-comment {spec_comment} is not a comment on {repo}#{issue} "
             f"(it belongs to {issue_url or 'an unknown issue'}) -- name this issue's Lane 3 spec "
             "(harmonic-forge#1115)")
    import _auto_ae
    if not _auto_ae._is_spec({"body": body}):
        fail(f"--spec-comment {spec_comment} carries no Lane 3 spec marker (a `kind=spec` footer "
             "or a `Lane 3 Test Spec` heading) -- name this issue's Lane 3 spec (harmonic-forge#1115)")
    # harmonic-forge#1179 sticky-wicket PATCH: an older spec would let its
    # flags (or their absence) decide what the AE must answer.
    import check_lane3_ready
    specs = [c for c in check_lane3_ready.fetch_comments(repo, issue) if _auto_ae._is_spec(c)]
    newest = max(specs, key=lambda c: c["id"])["id"] if specs else None
    if newest is None or int(newest) != int(spec_comment):
        fail(f"--spec-comment {spec_comment} is not the newest Lane 3 spec on {repo}#{issue} "
             f"(newest: {newest}) -- name the current spec (harmonic-forge#1179)")
    return body


def resolve_repo(value: str | None, cwd: Path | None = None) -> str:
    """Resolve an explicit repo or the invoking checkout (projects.toml, else its forge.toml)."""
    candidate = value
    if candidate is None:
        origin = run("git", "remote", "get-url", "origin", cwd=cwd or Path.cwd())
        if origin.returncode != 0 or not origin.stdout.strip():
            fail("--repo was omitted and the invoking checkout has no readable origin")
        candidate = origin.stdout.strip()
    try:
        project = require_onboarded(candidate, cwd)
    except ManifestError as exc:
        fail(str(exc))
    assert project.repo is not None
    return project.repo


#: harmonic-forge#691 (AC1'/AC2'). The belt's candidate set for
#: `--queue-for` is worktree-derived plus explicit `--issues` -- neither
#: exists for a FRESH post on an issue with no worktree yet, which is
#: exactly what harmonic-forge#596/#618 (and #686's own removal of the
#: account-wide scan that used to cover this) are about. `l1_post.py` is
#: the one place every `l1-post v1` marker gets written, so it is also the
#: natural place to record that a candidate now exists -- a fact this tool
#: already knows, not something the belt has to go ask GitHub for.
#: `l2_post.py` and `post_lane_discussion.py` are the other two writers,
#: all three calling the same core `candidate_store.record_candidate`
#: (harmonic-forge#1593) rather than each keeping their own copy of this logic.
def record_queue_candidate(repo: str, issue: int, kind: str) -> None:
    """Record `{repo, issue, kind, posted_by="l1"}` for the belt to pick up
    later -- `posted_by` is hardcoded, not derived from `LANE`, because
    this tool IS Lane 1's, unconditionally (unlike `post_lane_discussion.py`,
    which is shared across lanes and derives it from the environment).

    Best-effort: a write failure here must never fail the post itself (the
    comment is already on GitHub by the time this runs) -- the belt is a
    convenience the record feeds, not the other way around. The writer is
    core (harmonic-forge#1593), so there is no belt-absent branch."""
    candidate_store.record_candidate(repo, issue, kind, "l1")


def regular_body(path: Path) -> str:
    try:
        if path.is_symlink() or not path.is_file():
            fail("--file must name a regular, non-symlink file")
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        fail(f"cannot read body file: {getattr(exc, 'strerror', None) or exc}")


def reject_reserved_marker(body: str) -> None:
    if RESERVED_MARKER in body:
        fail("body may not contain the reserved l1-post attestation namespace")


#: harmonic-forge#1504: an issue-number placeholder a template left unfilled
#: (hrse#2860's handoff posted with `#ISSUE` in it).
ISSUE_PLACEHOLDER = re.compile(r"#ISSUE\b|\{ISSUE\}|\bISSUE_[A-Z]+\b")


def reject_unfilled_issue_placeholder(body: str) -> None:
    """Refuse `#ISSUE`, `{ISSUE}` or an all-caps `ISSUE_<WORD>` outside fenced
    blocks, naming the first token; a fenced block may quote one as evidence."""
    import _standing_grant
    match = ISSUE_PLACEHOLDER.search(_standing_grant._unquoted(body))
    if match:
        fail(f"body carries an unfilled issue-number placeholder `{match.group(0)}` (harmonic-forge#1504): "
             "fill it with the issue number, or quote it inside a fenced block")


def _describe_repo(cwd: Path | None) -> str:
    """Which repo `cwd` (or the actual process cwd, if None) is standing in
    -- harmonic-forge#568 AC1. `resolve_sha`'s only diagnostic used to be
    git's own `fatal: Needed a single revision`, which reads as "that SHA is
    wrong" and gives no way to tell it apart from "you are standing in a
    repo that does not contain this commit at all" -- the actual cause on
    every real occurrence measured for this issue (harmonic-forge#567's own
    handoff hit it while being handed off from HRSE2 to a forge-attesting
    invocation). One `git remote get-url origin` -- the same call
    `_source_repo_is_hrse` already makes for an unrelated reason below --
    says which repo this is, independent of and never a substitute for
    `--repo` (that flag names the GitHub issue's repo, not the repo the
    attested commit lives in; see `_source_repo_is_hrse`'s own docstring --
    AC2 protects that independence, and this function does not touch it)."""
    actual_cwd = cwd or Path.cwd()
    remote = run("git", "remote", "get-url", "origin", cwd=actual_cwd)
    if remote.returncode == 0 and remote.stdout.strip():
        return f"{remote.stdout.strip()} (cwd {actual_cwd})"
    return f"cwd {actual_cwd} (no git remote 'origin' found there)"


def resolve_sha(value: str, cwd: Path | None = None) -> str:
    result = run("git", "rev-parse", "--verify", f"{value}^{{commit}}", cwd=cwd)
    if result.returncode:
        fail(
            f"cannot resolve --sha {value!r} in {_describe_repo(cwd)}: "
            f"{result.stderr.strip()}"
        )
    return result.stdout.strip()



def heading_content(body: str, heading: str) -> str:
    match = re.search(rf"(?ms)^### {re.escape(heading)}\s*$\n(.*?)(?=^### |\Z)", body)
    return match.group(1).strip() if match else ""


def section_content(body: str, heading: str) -> str:
    """A handoff heading's content. `Scenario Trace` is located by span (harmonic-forge#920);
    every other heading keeps `heading_content`'s original regex (AC2: unchanged)."""
    if heading == "Scenario Trace":
        return _scenario_trace.trace_section(body)
    return heading_content(body, heading)


def is_substantive(value: str) -> bool:
    # TEMPLATE_PLACEHOLDER's alternatives are literal phrases with no
    # whitespace tolerance -- harmonic-forge#382's preclose review found
    # the canonical template itself hard-wraps one of them across a line
    # break ("Lane 2 —\nno ambiguity"), which let a verbatim-copied
    # placeholder through undetected. Collapse whitespace runs before
    # matching so a line-wrapped placeholder is caught the same as an
    # unwrapped one; this only affects placeholder detection, never the
    # stored/posted body.
    normalized = re.sub(r"\s+", " ", value)
    if not value or TEMPLATE_PLACEHOLDER.search(normalized) or "[Issue #N" in value:
        return False
    # a private-repo incident: a value that is ENTIRELY a single {...} span, once
    # whitespace-collapsed, is unfilled template syntax regardless of its
    # exact wording -- narrower than "contains braces anywhere" (which real
    # content legitimately does: a code snippet, a dict literal, both
    # already asserted substantive above by TEMPLATE_PLACEHOLDER's own
    # test coverage). Matched only when the WHOLE value is the placeholder,
    # never a substring of it. Added when `validate_lead` started routing
    # its captured field text through this function and the handoff
    # template's own `{one line — what this handoff covers, ...}` lead
    # placeholder passed as "present" under the old presence-only check
    # (preclose-inspection finding on this issue).
    stripped = normalized.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        return False
    return True


#: a private-repo incident — the marker that says an Implementation Spec is deliberately
#: withheld, as a pattern over what Lane 1 authors ACTUALLY write rather than
#: one magic phrase.
#:
#: Measured across 333 handoffs on both repos since 2026-08-01: of the 229
#: whose Delegated Judgment Calls read as Plan-First, the idioms in use were
#: `withheld` (108), `this handoff triggers Plan-First` (40), `spec follows`
#: (23), `post the plan` (22) — and 145 matched none of them. Requiring the
#: single phrase the issue proposed would have refused 189 of 229 correct
#: historical handoffs. A validator that reads the language authors already
#: use is not the same thing as a magic token, which is what DJC2 asked for.
WITHHELD_MARKER = re.compile(
    r"\bwithheld\b"
    r"|\bomitted pending\b"
    r"|\bdeferred pending\b"
    r"|\bthis handoff triggers Plan-First\b"
    r"|\bspec follows\b"
    r"|\bpost the plan\b",
    re.I)


def validate_plan_first_spec(body: str, plan_first: bool | None) -> None:
    """A Plan-First handoff may not lead with steps (a private-repo incident, ADR-005).

    **The trigger is the DECLARED `--plan-first`, not `Delegated Judgment
    Calls != none`.** The issue's own scope note said to keep the latter; it
    was written before a private-repo incident and is superseded (Lane 1 confirmed). That
    inference is `plan_first_of`'s single guessing branch and a private-repo incident is the
    recorded case where it read backwards — on a handoff whose own sentence is
    *"this does not need Plan-First. Implement directly."* Building a hard
    REJECTION on it would make the unreliable path load-bearing for a failure
    rather than for a soft misclassification. `--plan-first` is declared by the
    author, refused when absent, and already validated one line away.

    **The rule is: the withheld marker must come before the first step.** Not
    "there are no steps", which is what the issue's text asks for and what the
    live corpus rules out. Two legitimate shapes contain a step list:

    - a **split handoff** — a private-repo incident's Implementation Spec opens *"Half 1
      only. Half 2's spec is withheld pending the Plan-First decision
      above."* Half 1's steps are correct and necessary.
    - a **withheld section that then enumerates what the spec will cover** —
      a private-repo incident's shape.

    Any rule strict enough to satisfy the issue's wording rejects both. This
    one is measurably weaker: an author can put the marker first and paste the
    spec below it. It is also the strongest rule that does not refuse correct
    work, and it still catches the founding incident — a private-repo incident's handoff
    pairs substantive Delegated Judgment Calls with a complete seven-step spec
    beginning `1. Read scripts/gate_scheduler_lease.py in full`, and no
    marker anywhere. Hand-verified on four real handoffs; rule C classified
    all four correctly and the naive step-count rule got two of them wrong.

    `None` — undetermined — does not reach here: `validate_plan_first_declared`
    refuses the post before this runs.
    """
    if not plan_first:
        return
    spec = heading_content(body, "Implementation Spec")
    marker = WITHHELD_MARKER.search(spec)
    first_step = LIST_ITEM.search(spec)
    # `<` not `<=` states the rule; the two are equivalent in practice and
    # mutation testing confirms it. `LIST_ITEM` anchors at a line's leading
    # whitespace and the marker matches a word, so the two can never begin at
    # the same offset. Kept strict because "before" is what the rule means.
    if marker and (first_step is None or marker.start() < first_step.start()):
        return
    if marker is None:
        fail(
            "--plan-first true, but the Implementation Spec carries no "
            "withheld marker (a private-repo incident / ADR-005). A Plan-First handoff "
            "defers its spec until Lane 2's plan is ratified — say so in the "
            "section rather than omitting it, because an absent section is "
            "indistinguishable from a forgotten one. Any of: 'withheld', "
            "'omitted pending', 'deferred pending', 'this handoff triggers "
            "Plan-First', 'spec follows', 'post the plan'."
        )
    fail(
        "--plan-first true, but the Implementation Spec's step list starts "
        "BEFORE its withheld marker (a private-repo incident / ADR-005). Co-delivering the "
        "spec with the plan-first instruction is the a private-repo incident failure ADR-005 "
        "records: it let the plan round be skipped 'even when explicitly, "
        "repeatedly stated'. Move the marker above the first numbered step."
    )


def validate_handoff(body: str, requires_preflight: bool) -> None:
    missing = [heading for heading in HANDOFF_HEADINGS if not section_content(body, heading)]
    if missing:
        fail("handoff missing required headings: " + ", ".join(missing))
    for heading in HANDOFF_HEADINGS:
        if heading == "Implementation Spec":
            spec = heading_content(body, heading)
            # A genuine Plan-First deferral keeps the guidance paragraph and
            # drops (or replaces) the non-Plan-First branch's own placeholder
            # -- the guidance phrase alone is not enough: harmonic-forge#382's
            # preclose review found a template-derived skeleton carries BOTH
            # the guidance paragraph AND the still-unfilled "Otherwise" branch
            # placeholder by construction, which the phrase-only check let
            # straight through on every single generated handoff.
            if ("**If this handoff triggers Plan-First" in spec
                    and "{explicit step-by-step instruction for Lane 2" not in spec):
                continue
        if not is_substantive(section_content(body, heading)):
            fail(f"handoff heading is still a template placeholder: {heading}")
    if requires_preflight and heading_content(body, "Pre-Flight Preconditions").lower() == "none":
        fail("live-mutating/cross-repo handoff requires explicit pre-flight preconditions")
    refusal = _scenario_trace.trace_refusal(section_content(body, "Scenario Trace"))
    if refusal:
        fail(refusal)
    # harmonic-forge#1502: `Consumers and Equivalents` must carry one of two
    # labeled forms (`Contract: <id>` lines resolving in the contract index, or
    # `No index entry applies` plus `Search:`). Only the FORM is checked here.
    # Whether each reader came with the search that found it is still a
    # question about what was run, which is not in the text (harmonic-forge#838
    # AC4: a regex fails both ways), so that stays pitch-inspection's check 6.
    refusal = _consumers_field.consumers_refusal(section_content(body, "Consumers and Equivalents"))
    if refusal:
        fail(refusal)
    # harmonic-forge#1693: `External Equivalents` must carry one of two labeled
    # forms (`Candidate: <name> — <verdict> — <why>` lines plus `Search:`, or
    # `Not a build: <why>`). Only the FORM is checked here, after the consumers
    # check so every earlier refusal keeps its cause. Whether the search ran and
    # no `adopt` candidate was passed over is pitch-inspection's check 6.
    refusal = _external_field.external_refusal(section_content(body, "External Equivalents"))
    if refusal:
        fail(refusal)
    # harmonic-forge#994: `Live Probe` is structure-only for the same reason,
    # and a bare "none" passes `is_substantive` (as it does for `Delegated
    # Judgment Calls`), so "none only with the search" is likewise checked by
    # pitch-inspection (check 6), not here.


#: harmonic-forge#472. Per-artifact lead blocks, NOT one universal
#: verdict/finding/next schema. That universal shape was proposed, red-teamed
#: and rejected on semantic grounds Lane 1 ratified: a gate-readiness sweep is
#: a PRE-execution artifact — `validate_sweep` below says in as many words
#: that neither `pass` nor `fail` is true of it — so it has no verdict and no
#: finding, it has a readiness assessment. An AE is an authorization; it
#: reports nothing at all. Forcing both into one template produces headings
#: that lie, which is a worse failure than the burial this issue fixes.
#:
#: a private-repo incident extends the table past the two shortest artifacts to every
#: kind, reversing the "not in the ratified table" scoping this comment used
#: to state for `ready-for-l3`/`rework`. That scoping was never wrong about
#: the universal-schema rejection above — it is still wrong to force PASS/
#: FAIL onto a sweep — but it was silent on the narrower question this issue
#: answers: a *kind-specific* lead requirement for the long artifacts too.
#: Measured 2026-09-08: the two enforced kinds are the shortest of eight, and
#: the operator's own words were "I only need to know what I need to know to
#: advance the issue" — a requirement the corpus shows unmet on `handoff`,
#: `rework`, and Lane 3's `spec`/`gate-result`, which is most of what a
#: reader actually opens.
#:
#: Fields are chosen per-kind, same discipline as sweep/ae above: `handoff`
#: reports scope, not a verdict it hasn't earned yet; `ready-for-l3` names
#: what it verified, because "ready" alone is the same unearned-verdict
#: shape a sweep already avoids; `rework` names the finding that makes more
#: work necessary; `spec`/`gate-result` (added by `post_lane_discussion.py`,
#: which imports and calls this same function rather than a second
#: implementation) name case count and verdict respectively.
LEAD_FIELDS = {
    "sweep": ("Readiness", "Blockers", "Next"),
    "ae": ("Authorized", "Next"),
    "handoff": ("Scope", "Next"),
    "ready-for-l3": ("Target", "Verified", "Next"),
    "rework": ("Finding", "Next"),
    "spec": ("Cases", "Next"),
    "gate-result": ("Verdict", "Finding", "Next"),
    # harmonic-forge#1036: which SHA now carries which PASS, and what follows.
    "carry-forward": ("Target", "Carried", "Next"),
    # harmonic-forge#1694: the gate report ruled on, the operator's ruling
    # (`Ruling` must begin with `Retest`, R-0222), and what follows.
    "retest": ("Finding", "Ruling", "Next"),
}

#: harmonic-forge#1192: the closed vocabulary of authorization kinds a
#: `hostile-author` threat model may name, one per mechanism R-0371
#: enumerates (`3-lane-protocol.md` R-0371). Eligibility is the declared
#: mechanism, never a file path. The threat models themselves:
#:
#:   actor        | good-faith                        | hostile-author
#:   operator     | trusted                           | trusted
#:   author       | makes mistakes, never evades      | may craft inputs to pass
#:   third party  | untrusted data                    | untrusted data
#:
#: Trusted in both: checked-in code and rules at origin/main, structured
#: GitHub API fields, git objects, and receipts this repo's tools write under
#: ~/.claude/state/. Untrusted in both: free text written by others, fetched
#: pages, third-party CLI stdout. Good-faith never excuses injection through a
#: parser or subprocess; it only excludes the author evading their own guard.
R0371_KINDS = ("ae-or-ready-for-l3", "batch-merge-grant", "preclose-inspected-gate",
               "model-tier-gate", "auto-ae", "review-waiver", "deny-hook-relaxation")


class LeadCtx:
    """What a Tooling Exception lead-field checker may consult: the issue, its
    labels (read once per post) and its board Tier, resolved on first use only."""

    def __init__(self, repo: str, issue: int, labels) -> None:
        self.repo, self.issue, self.labels = repo, issue, frozenset(labels)
        self._tier: list = []

    def tier(self) -> str | None:
        if not self._tier:
            board = resolve_project_board(self.repo, Path.cwd(), "board Tier read")
            self._tier.append(None if board is None
                              else resolve_board_tier(self.repo, board[0], board[1], self.issue))
        return self._tier[0]


def _check_threat_model(value: str, ctx: LeadCtx) -> str | None:
    value = value.strip()
    if value == "good-faith":
        return None
    kind = value[len("hostile-author:"):].strip() if value.startswith("hostile-author:") else None
    if kind not in R0371_KINDS:
        return (f"Threat model `{value}` is not `good-faith` or `hostile-author: <kind>` with "
                f"<kind> one of {', '.join(R0371_KINDS)} (R-0371)")
    if ctx.tier() != "deep":
        return (f"Threat model `hostile-author` needs board Tier `deep` (R-0371: an "
                f"authorization mechanism is Tier deep); {ctx.repo}#{ctx.issue} is {ctx.tier()!r}")
    return None


#: harmonic-forge#1193: pitch check 7 as two declared fields. The values are a
#: finite grammar this repo owns, so this check is not itself a recognizer of
#: open text. Each Recognizer form names the signal kinds it may be paired with.
#: The tool checks the form and the pair; pitch checks whether the payload is true.
SIGNAL_KINDS = ("structured-output", "exit-status", "receipt", "git-object", "api-field")
RECOGNIZER_SIGNALS = {
    "none": SIGNAL_KINDS,
    "schema": ("structured-output", "receipt", "api-field", "git-object"),
    "open-text": ("unavailable",),
}
RECOGNIZER_FORMS = "`none`, `schema: <format>` or `open-text: <grammar>`"
SIGNAL_FORMS = (", ".join(f"`{kind}`" for kind in SIGNAL_KINDS) + " or `unavailable: <reason>`")


def _lead_form(value: str) -> tuple[str, str | None]:
    """`head: payload` split at the first colon; payload None when there is no
    colon, and "" when it is empty or starts with the template's own unfilled
    `<format>`, `<grammar>` or `<reason>`."""
    head, colon, payload = value.partition(":")
    payload = payload.strip()
    if re.match(r"\W*(?:format|grammar|reason)[>}]", payload):
        payload = ""
    return head.strip(), payload if colon else None


def _check_recognizer(value: str, ctx: LeadCtx) -> str | None:
    head, payload = _lead_form(value)
    if (head == "none" and payload is None) or (head in ("schema", "open-text") and payload):
        return None
    return f"Recognizer `{value}` is not {RECOGNIZER_FORMS} (harmonic-forge#1193)"


def _check_signal(value: str, ctx: LeadCtx) -> str | None:
    head, payload = _lead_form(value)
    if (head in SIGNAL_KINDS and payload is None) or (head == "unavailable" and payload):
        return None
    return f"Authoritative signal `{value}` is not {SIGNAL_FORMS} (harmonic-forge#1193)"


def _recognizer_conflict(recognizer: str, signal: str) -> str | None:
    """Why two individually valid values contradict each other, or None."""
    row, kind = _lead_form(recognizer)[0], _lead_form(signal)[0]
    if kind in RECOGNIZER_SIGNALS[row]:
        return None
    return (f"Recognizer row `{row}` allows only the signal {' or '.join(RECOGNIZER_SIGNALS[row])}, "
            f"not `{kind}` (pitch check 7, harmonic-forge#1193)")


#: harmonic-forge#1192 AC6: lead fields a `tooling-exception` handoff must
#: carry, label -> checker(value, ctx) returning a refusal reason or None.
#: Later fields (the redesign check) are rows here.
TE_LEAD_FIELDS = {"Threat model": _check_threat_model, "Recognizer": _check_recognizer,
                  "Authoritative signal": _check_signal}
#: What each label's missing-line refusal says to write.
TE_LEAD_FORMS = {
    "Threat model": "`**Threat model:** good-faith` or `**Threat model:** hostile-author: <R-0371 kind>`",
    "Recognizer": f"`**Recognizer:**` with {RECOGNIZER_FORMS}",
    "Authoritative signal": f"`**Authoritative signal:**` with {SIGNAL_FORMS}",
}


def validate_te_lead_fields(body: str, ctx: LeadCtx) -> None:
    if "tooling-exception" not in ctx.labels:
        return
    region = lead_region(body)
    reasons, valid = [], {}
    for label, checker in TE_LEAD_FIELDS.items():
        match = re.search(LEAD_LABEL.format(label=label), region)
        if not match or not is_substantive(match.group("text")):
            reasons.append(f"the lead has no filled `{label}:` line"
                           + (f" -- write {TE_LEAD_FORMS[label]}" if label in TE_LEAD_FORMS else ""))
            continue
        value = match.group("text").strip().strip("*").strip()
        reason = checker(value, ctx)
        if reason:
            reasons.append(reason)
        else:
            valid[label] = value
    for label in ("Recognizer", "Authoritative signal"):
        if len(re.findall(LEAD_LABEL.format(label=label), region)) > 1:
            reasons.append(f"the lead has more than one `{label}:` line (harmonic-forge#1193)")
    if "Recognizer" in valid and "Authoritative signal" in valid:
        conflict = _recognizer_conflict(valid["Recognizer"], valid["Authoritative signal"])
        if conflict:
            reasons.append(conflict)
    if reasons:
        fail(f"tooling-exception handoff on {ctx.repo}#{ctx.issue} (harmonic-forge#1192): "
             + "; ".join(reasons))

#: Where the lead has to be, and what the cap (below) measures. `<details>`
#: first, because that is the one thing a lead must not sit inside; then the
#: first sub-heading of ANY level, which is where evidence starts in every
#: real report surveyed. Bounded to `#{3,6}` when this covered only
#: sweep/ae, on the reasoning that the artifact's own heading is always `##`
#: and must not self-terminate. a private-repo incident's own preclose-inspection found
#: that reasoning doesn't generalize: `ready-for-l3`/`gate-result` bodies in
#: real use structure themselves with `##` sub-headings ("## Lane 1
#: review", "## Gate variant"), and excluding ALL `##` lines — not just the
#: artifact's own first one — let those bodies' entire content count as
#: "lead". See `lead_region()`: skip past the artifact's own opening line,
#: THEN match any heading level.
#:
#: **A `###`/`##` heading is a fold for this purpose by the issue's own
#: definition (AC3: "below the first `###` section or `<details>` block"),
#: not because GitHub visually collapses it** — it does not; preclose-
#: inspection correctly flagged that a heading placed right after the
#: required labels lets everything past it render fully while still
#: counting as "below the fold" here, and that gap is accepted rather than
#: closed: measured against the real corpus (6,385 comments), the
#: alternative — capping only what `<details>` truly hides — puts real
#: `handoff` bodies at up to 21,848 bytes before the cap would even start
#: counting, because this codebase's own convention almost never folds
#: evidence into `<details>` at all; the organizational heading IS the fold
#: in practice. A heading-based cap trades a narrow, deliberate-authorship
#: gaming vector for one that actually matches how every real artifact here
#: is written. Not revisited without new evidence, per the same discipline
#: `LEAD_CAP_BYTES` asks for below.
LEAD_STOP = re.compile(r"(?im)^\s*<details\b|^#{2,6}[ \t]")
LEAD_LABEL = r"(?im)^[ \t]*\**[ \t]*{label}[ \t]*\**[ \t]*:[ \t]*\**[ \t]*(?P<text>\S.*)$"

#: a private-repo incident AC3. A lead that merely EXISTS can still bury the reader in
#: 8,000 bytes of "summary" — extending LEAD_FIELDS alone guarantees a label
#: exists, not that it is short. **Calibrated against the full real corpus,
#: not a filing-time sample** — the original ~950-byte estimate this
#: constant shipped with was wrong by more than 2x, caught by
#: preclose-inspection replaying all 6,385 `l1-post`-footered comments on
#: `vitalharmony/hrse`. The true maximum `lead_region()` across every kind
#: this validates is 3,758 bytes (a 13-case sweep, issuecomment-5275967223)
#: — `sweep`/`ae` bodies routinely run past 2,000 bytes because they have
#: no `<details>` convention at all; their per-case list sits directly
#: under a `###`/bare heading, which is legitimate content a 13-case gate
#: genuinely needs to report. 4,096 clears that observed maximum with
#: headroom and is the smallest round number that does. Raise it in a
#: follow-up if a legitimate lead is ever refused for size — AC5's replay
#: (`test_l1_post_lead_real_corpus.py` and the corpus measurement in this
#: issue's own closing report) is exactly the check that would show it.
LEAD_CAP_BYTES = 4096


def lead_region(body: str) -> str:
    """The part of a report a reader sees before expanding anything, and
    what `LEAD_CAP_BYTES` is measured against.

    The artifact's own opening heading line is never itself a stop — skip
    past it before searching, rather than excluding an entire hash-count
    class from `LEAD_STOP` (which is what let a real `##`-substructured
    body count as all-lead; a private-repo incident preclose-inspection finding). Every
    kind this validates opens with its own heading line (`## Handoff:
    ...`, `# ready-for-l3 — ...`, etc.), so skipping to the first newline
    is always skipping exactly that line, regardless of its hash count.
    """
    first_newline = body.find("\n")
    search_from = first_newline + 1 if first_newline != -1 else len(body)
    stop = LEAD_STOP.search(body, search_from)
    return body[:stop.start()] if stop else body


def validate_lead(kind: str, body: str) -> None:
    """Refuse a post that buries its outcome under its evidence, or that
    pads the lead itself past the point of being one (a private-repo incident AC3).

    A validator rather than an emitter, deliberately and with the limit
    stated: `l1_post.py` does not compose these bodies, a lane does. AC4 asks
    for the requirement to be mechanical rather than "a convention a lane is
    asked to remember", and a refusal at post time is mechanical — a lane
    cannot land a burying report — even though it is not composition.
    """
    fields = LEAD_FIELDS.get(kind)
    if not fields:
        return
    region = lead_region(body)
    # a private-repo incident preclose-inspection: presence alone accepted an unfilled
    # template placeholder (`**Scope:** {one line — ...}`) as "present" --
    # this file's own `is_substantive()` already exists for exactly this
    # class of defect (`validate_handoff` uses it per-heading) and simply
    # wasn't being called on lead fields. Route the captured text through
    # it here, same as every other required field in this file.
    missing = []
    for label in fields:
        match = re.search(LEAD_LABEL.format(label=label), region)
        if not match or not is_substantive(match.group("text")):
            missing.append(label)
    if missing:
        fail(
            f"--kind {kind} must lead with its summary block before any "
            f"evidence (harmonic-forge#472): missing "
            + ", ".join(f"`**{label}:** ...`" for label in missing)
            + ". Put it directly under the artifact's heading, above the "
            "first `###` section or `<details>` block — a reader who never "
            "expands the evidence still has to know where this stands and "
            "what happens next."
        )
    region_size = len(region.encode())
    if region_size > LEAD_CAP_BYTES:
        fail(
            f"--kind {kind}'s lead region is {region_size} bytes, over the "
            f"{LEAD_CAP_BYTES}-byte cap (a private-repo incident). Move detail below the "
            "first `###` section or `<details>` block — the lead is what a "
            "reader sees before expanding anything."
        )


AE_HEADING = re.compile(r"(?im)^#{1,4}\s*AE\b")


#: a private-repo incident preclose finding: an unanchored `(?m)^...` search only proves the
#: canonical form appears SOMEWHERE at a line start -- including inside a
#: fenced code block quoting what the correct heading looks like, which is
#: exactly the shape the real a private-repo incident incident's own correction
#: comments used. `post_lane_discussion.py`'s `_executable()`/`_FENCE`
#: already solved this for its own marker scan (a private-repo incident); mirrored here
#: rather than re-deriving a second, weaker version.
_FENCE = re.compile(r"```.*?```", re.S)


def _heading_matches_exact(pattern: re.Pattern[str], body: str) -> bool:
    """True only when `pattern` matches the body's actual FIRST line, fenced
    blocks stripped first. `re.match`, not `.search` -- a match anywhere
    later in the stripped text is still not the heading, it is a heading
    mentioned in prose after the real (possibly malformed) one."""
    stripped = _FENCE.sub("", body).lstrip()
    return pattern.match(stripped) is not None


def _exact_heading_pattern(label: str, repo: str, issue: int) -> re.Pattern[str] | None:
    """a private-repo incident: the exact `## <label> — <PREFIX><N>` form
    `harmonic-forge/rules/testing-gate.md` and the `lane3-gate` skill make
    mechanically required on the READ side (Lane 3 refuses to execute
    without it) -- this builds the matching check for the WRITE side, so a
    malformed heading is refused before posting instead of only caught
    downstream. Returns None when `repo` has no known prefix (an
    unrecognized/new repo): callers fall back to the loose keyword-only
    check rather than refusing every post from a repo this table doesn't
    yet know, which would be a worse failure than a loose heading check.

    Anchored at the start of the (fence-stripped) body via
    `_heading_matches_exact`'s `re.match` -- NOT `(?m)^...` -- so a
    correctly-formed heading quoted later in the body (prose explaining
    what the heading should look like, a fenced example, a prior round's
    heading pasted as context) cannot satisfy this check in place of the
    comment's own actual, possibly-malformed, first line."""
    prefix = _repo_prefix(repo)
    if prefix is None:
        return None
    # Case-sensitive on `label`/"Gate-readiness sweep" and the em-dash --
    # these are the exact literals testing-gate.md's own canonical examples
    # use. Trailing content after `<PREFIX><N>` (e.g. "H1925 (respec, ...)")
    # is allowed; `\b` stops the number from silently absorbing a suffix
    # digit of an unrelated, larger issue number.
    return re.compile(rf"#{{1,4}}\s*{re.escape(label)}\s*—\s*{re.escape(prefix)}{issue}\b")


def grant_on_main(body: str, sha: str) -> bool:
    """harmonic-forge#858: an AE citing R-0374 posted at the current
    origin/main tip (the production step after the squash merge). Only the
    tip: an older main commit reached through another branch name is not it."""
    import _standing_grant
    if not _standing_grant.cites_grant(body):
        return False
    tip = run("git", "rev-parse", "origin/main")
    return tip.returncode == 0 and tip.stdout.strip() == sha


#: harmonic-forge#1494: the stated claim a post-merge read-only AE carries.
#: harmonic-forge#1495 moved the one definition into `gate_ci` (the gate-side
#: reader of the same claim cannot import this module back); these are the
#: same objects under the names every use and test here already has.
_MERGED_READONLY = gate_ci.MERGED_READONLY
_merged_readonly_lines = gate_ci.merged_readonly_lines


def merged_readonly_refusal(body: str, sha: str, spec_body: str | None,
                            prod_run: object, ack_no_pr_required: str | None) -> str | None:
    """harmonic-forge#1494: why an AE claiming `**Post-merge read-only:**` does
    not qualify to skip the open-PR check, or None when it does. Every reason
    is checked, so a mistaken claim is refused naming what is wrong instead of
    falling through to the open-PR refusal's unrelated message.

    Qualifies only when: exactly one such line with a reason, outside a fenced
    block; a Lane 3 spec whose write tier is R (the ceiling, so a stray W or P
    mention fails closed); `sha` an ancestor of a freshly fetched origin/main;
    no `--prod-run`; no `--ack-no-pr-required`; no R-0374 citation (a grant AE
    keeps its own path)."""
    import _standing_grant
    lines = _merged_readonly_lines(body)
    reasons: list[str] = []
    if len(lines) != 1:
        reasons.append(f"it needs exactly one `**Post-merge read-only:** <reason>` line outside a "
                       f"fenced block (found {len(lines)})")
    if spec_body is None:
        reasons.append("it needs --spec-comment naming the Lane 3 spec, whose write tier must be R")
    elif parse_write_tier(spec_body) != "R":
        reasons.append(f"the spec's write tier is {parse_write_tier(spec_body) or 'undeclared'}, not R; "
                       "a Tier W or P case keeps the open-PR requirement")
    if prod_run:
        reasons.append("it declares --prod-run; a production step is R-0374's grant path, not this one")
    if ack_no_pr_required is not None:
        reasons.append("it also passes --ack-no-pr-required; the line replaces that acknowledgment, "
                       "never adds to it")
    if _standing_grant.cites_grant(body):
        reasons.append("it also cites R-0374; a grant AE uses the grant path")
    if not reasons:
        try:
            refresh_main()
        except SystemExit as exc:
            reasons.append(f"origin/main could not be fetched ({exc})")
        else:
            if not _sha_on_origin_main(sha):
                reasons.append(f"{sha[:12]} is not on origin/main; before the merge, open a PR instead")
    return "; ".join(reasons) or None


def _sha_on_origin_main(sha: str) -> bool:
    """`sha` is an ancestor of (or equal to) the just-fetched origin/main."""
    return run("git", "merge-base", "--is-ancestor", sha, "origin/main").returncode == 0


def merged_readonly_ae(body: str, sha: str, spec, prod_run: object,
                       ack_no_pr_required: str | None) -> bool:
    """harmonic-forge#1494: an AE for a read-only case deferred to merged main
    (no earlier gate, so R-0374 does not fit) skips the open-PR check.

    `spec` is a zero-argument callable returning the spec body (or None), read
    only when the AE carries the line, so an ordinary AE fetches nothing extra."""
    return bool(_merged_readonly_lines(body)) and merged_readonly_refusal(
        body, sha, spec(), prod_run, ack_no_pr_required) is None


def validate_merged_readonly_ae(body: str, sha: str, spec, prod_run: object,
                                ack_no_pr_required: str | None) -> None:
    """Refuse an AE that carries the line but does not qualify (spec step 4).
    `spec` as in `merged_readonly_ae`."""
    if not _merged_readonly_lines(body):
        return
    reason = merged_readonly_refusal(body, sha, spec(), prod_run, ack_no_pr_required)
    if reason:
        fail(f"post-merge read-only AE (harmonic-forge#1494) refused: {reason}.")


def validate_grant_ae(body: str, repo: str, issue: int, sha: str,
                      ack_no_pr_required: str | None) -> None:
    """harmonic-forge#858: an AE claiming the operator's standing grant
    (R-0374) is checked against the thread before it posts, and never rides
    an operator-attributed no-PR override no operator gave."""
    import _standing_grant
    import check_lane3_ready
    if not _standing_grant.cites_grant(body):
        return
    if ack_no_pr_required is not None:
        fail("--ack-no-pr-required is an operator acknowledgment; an AE under the "
             "operator's standing grant (R-0374) cannot carry one -- post the operator's AE instead")
    reason = _standing_grant.grant_refusal(
        body, repo, issue, sha, check_lane3_ready.fetch_comments(repo, issue))
    if reason:
        fail(reason)


def validate_auto_ae(body: str, sweep_body: str | None, repo: str, issue: int, sha: str,
                     spec_comment: int | None, prod_run: bool,
                     ack_no_pr_required: str | None) -> None:
    """harmonic-forge#874: an AE claiming auto-AE (R-0378) is checked against
    the toggle, the issue's BATCH lease and the thread before it posts."""
    import _auto_ae
    import check_lane3_ready
    if not _auto_ae.cites_auto_ae(body):
        return
    reason = _auto_ae.auto_ae_refusal(
        body, sweep_body, repo, issue, sha, check_lane3_ready.fetch_comments(repo, issue),
        spec_comment=spec_comment, prod_run=prod_run, ack_no_pr_required=ack_no_pr_required)
    if reason:
        fail(reason)


def validate_ae(body: str, repo: str, issue: int) -> None:
    """a private-repo incident: AE previously went out via plain `lane-comment`, with no
    reserved-marker footer and no structural check -- indistinguishable from
    any other discussion comment. `lane3-begin`'s readiness check (a private-repo incident)
    needs to find "the most recent AE" and "the most recent sweep" for an
    issue by scanning comment footers, the same way it already finds sweeps;
    AE needs the same footer to be findable at all."""
    if not AE_HEADING.search(body):
        fail("AE body must contain a heading starting with 'AE' (e.g. '## AE — H<N>')")
    exact = _exact_heading_pattern("AE", repo, issue)
    if exact is not None and not _heading_matches_exact(exact, body):
        fail(
            f"AE heading must be exactly '## AE — {_repo_prefix(repo)}{issue}' "
            "(trailing text after the number is fine) -- Lane 3's own "
            "readiness check refuses anything looser (a private-repo incident)"
        )
    if not is_substantive(body.strip()):
        fail("AE body is a template placeholder")


SWEEP_HEADING = re.compile(r"(?im)^#{1,4}\s*Gate-readiness sweep\b")


def _validate_sweep_against_footer(body: str, expected: set[str], live: set[str] = frozenset()) -> None:
    """harmonic-forge#1000: a spec whose footer names its cases is checked against
    those ids, one line-anchored TC entry each. Same refusals as the body path:
    a fabricated outcome, no write tier, a missing or extra entry, an empty one."""
    sweep_section, _ = _case_section(body)
    if SWEEP_FABRICATED_OUTCOME_SUFFIXED.search(sweep_section):
        fail(
            "sweep states a test outcome (`pass`/`fail`), but a gate-readiness "
            "sweep is posted BEFORE the gate runs -- no case has an outcome yet. "
            "Describe readiness instead (`ready`, or `blocked` and why)."
        )
    if parse_write_tier(body) is None:
        fail(f"sweep {NO_TIER_MESSAGE}")
    entries = SWEEP_TC_ENTRY_SUFFIXED.findall(sweep_section)
    named_list = [number.lower() for number, _ in entries]
    named = set(named_list)
    want = {case.lower() for case in expected}
    repeated = sorted({n for n in named_list if named_list.count(n) > 1}, key=_case_sort_key)
    if repeated:
        fail(f"sweep needs exactly one line per case; repeated: TC{', TC'.join(repeated)}")
    if named != want:
        fail(
            "sweep case IDs must exactly match the spec's classes= footer, one "
            f"`TC<id>` line per case (expected {sorted(want, key=_case_sort_key)}, "
            f"got {sorted(named, key=_case_sort_key) or 'none'})"
        )
    empty = [number for number, text in entries if not is_substantive(text.strip())]
    if empty:
        fail(f"sweep entries carry no text: TC{', TC'.join(sorted(set(empty), key=_case_sort_key))}")
    # A fabricated leading outcome, bold or not (sticky-wicket PATCH, pass 2): the
    # shared pattern does not see `**passed**`.
    claimed = sorted({number for number, text in entries
                      if _OUTCOME_WORD.search(text.replace("*", ""))}, key=_case_sort_key)
    if claimed:
        fail(f"sweep states a test outcome (`pass`/`fail`) for TC{', TC'.join(claimed)}, but a "
             "gate-readiness sweep is posted BEFORE the gate runs. Describe readiness instead.")
    # harmonic-forge#1115 AC9 (reforged): a live case carries exactly one
    # structured `External calls:` line; malformed lines refuse inside the parse.
    per_case = sweep_case_external_calls(body)
    want_live = _canonical_live_ids(live)
    repeated_calls = sorted((n for n, sets in per_case.items() if len(sets) > 1), key=_case_sort_key)
    if repeated_calls:
        fail(f"sweep case(s) TC{', TC'.join(repeated_calls)} carry more than one `External calls:` "
             "line -- exactly one per case (harmonic-forge#1115)")
    unnamed = sorted((n for n in named if n in want_live and not per_case.get(n)), key=_case_sort_key)
    if unnamed:
        fail(f"sweep live case(s) TC{', TC'.join(unnamed)} carry no `External calls:` line -- "
             "add one line `External calls: none` or `External calls: <c1>; <c2>` with tokens "
             "`llm:<provider>`, `paid-api:<name>`, `message:<channel>` (harmonic-forge#1115)")


# harmonic-forge#1115 AC9 (reforged, sticky-wicket 2): external calls are a
# structured field in a closed grammar, never read from prose. One parser
# serves the sweep's per-case `External calls:` line and the AE's
# `External calls authorized:` field; the two sets must be equal.
EXTERNAL_CALL_TOKEN = re.compile(r"(?:llm|paid-api|message):[a-z0-9-]+")
SWEEP_CALLS_LABEL = "External calls"
AE_CALLS_LABEL = "External calls authorized"


def _field_label(label: str) -> str:
    return r"[ \t]+".join(map(re.escape, label.split()))


def parse_external_calls(line: str, label: str = SWEEP_CALLS_LABEL) -> frozenset[str]:
    """The calls one field line names: `<label>: none` or `<label>: <c1>; <c2>`,
    each entry a closed-vocabulary token, trimmed and lowercased. The line
    holds the field and nothing else (an optional list marker and bold on
    the label aside); any other text refuses."""
    match = re.fullmatch(
        rf"[ \t]*(?:[-*][ \t]+)?\**[ \t]*{_field_label(label)}[ \t]*\**[ \t]*:[ \t]*\**[ \t]*(.*?)[ \t]*",
        line, re.I)
    if not match:
        fail(f"`{label}:` must be a line of its own, `{label}: none` or `{label}: <c1>; <c2>`, "
             f"with nothing else on it; got {line.strip()!r} (harmonic-forge#1115)")
    value = match.group(1).lower()
    if value == "none":
        return frozenset()
    entries = [entry.strip() for entry in value.split(";")]
    bad = [entry for entry in entries if not EXTERNAL_CALL_TOKEN.fullmatch(entry)]
    if bad:
        fail(f"`{label}:` entries must be `none` or `;`-separated tokens `llm:<provider>`, "
             f"`paid-api:<name>`, `message:<channel>` ([a-z0-9-]+); refused: "
             f"{', '.join(repr(entry) for entry in bad)} (harmonic-forge#1115)")
    return frozenset(entries)


def _field_sets(text: str, label: str) -> list[frozenset[str]]:
    """Every `<label>:` occurrence in `text`, each parsed from its whole line."""
    lines = text.splitlines()
    pattern = re.compile(rf"{_field_label(label)}[ \t]*\**[ \t]*:", re.I)
    return [parse_external_calls(line, label) for line in lines if pattern.search(line)]


def sweep_case_blocks(sweep_body: str, tier_p: bool = False) -> dict[str, str]:
    """{case id: that case's block}, a block running from its `TC<n>` entry to
    the next one. Only when the spec is Tier P (`spec_is_tier_p`, the detection
    `validate_sweep` uses) are the sweep's `P<n>` entries read as the TC
    entries they canonicalize to; in any other sweep a line-leading `P<n>` is
    ordinary text (harmonic-forge#1115 sticky-wicket PATCH 3). Shared by the
    `External calls:` and `Requires:` (harmonic-forge#1218) readers."""
    body = sweep_body or ""
    if tier_p:
        body, _ = _canonicalize_tier_p(body, sweep=True)
    section, _ = _case_section(body)
    starts = list(SWEEP_TC_ENTRY_SUFFIXED.finditer(section))
    blocks: dict[str, str] = {}
    for index, entry in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(section)
        case = entry.group(1).lower()
        blocks[case] = blocks.get(case, "") + section[entry.start():end]
    return blocks


def sweep_case_external_calls(sweep_body: str, tier_p: bool = False) -> dict[str, list[frozenset[str]]]:
    """{case id: the `External calls:` sets in that case's block}."""
    return {case: _field_sets(block, SWEEP_CALLS_LABEL)
            for case, block in sweep_case_blocks(sweep_body, tier_p).items()}


def validate_lane3_env(sweep_body: str, spec_body: str, repo: str, sha: str | None = None) -> None:
    """harmonic-forge#1218: refuse a sweep until Lane 3's own environment is
    ready, judged from Lane 3's worktree (AC1 links, AC2 `Requires:`, AC5 the
    repo's `lane3-preflight`). Read-only (AC3); runs on `--dry-run` too (AC4).
    A separate step after `validate_sweep`, never inside it, so that
    validator's unit tests stay independent of machine state."""
    try:
        blocks = sweep_case_blocks(sweep_body, spec_is_tier_p(spec_body))
        loose = _lane3_env.REQUIRES_LOOSE
        if len(loose.findall(sweep_body or "")) != sum(len(loose.findall(b)) for b in blocks.values()):
            raise _lane3_env.Lane3EnvError("`Requires:` outside any case block")
        # harmonic-forge#1380: the preflight judges the target, not Lane 3's HEAD.
        reasons = _lane3_env.check(repo, blocks, target_sha=sha)
    except _lane3_env.Lane3EnvError as exc:
        fail(f"sweep refused (harmonic-forge#1218): {exc}")
    if reasons:
        fail("sweep refused: Lane 3's environment is not ready (harmonic-forge#1218, R-0125):\n- "
             + "\n- ".join(reasons))


def spec_live_ids(spec_body: str) -> set[str]:
    """The spec's live case ids, canonicalized onto sweep TC numbers. Refuses
    when they cannot be known (`footer_live_case_ids`)."""
    return _canonical_live_ids(footer_live_case_ids(spec_body))


def spec_is_tier_p(spec_body: str) -> bool:
    """The Tier P detection `validate_sweep` routes on."""
    return bool(_tier_p_ids(spec_body))


def sweep_external_calls(sweep_body: str, live_ids: set[str], tier_p: bool = False) -> frozenset[str]:
    """The union of the LIVE cases' `External calls:` sets (AC9's comparison).
    `live_ids` are canonical (`spec_live_ids`); a non-live case's line is
    never part of the union (harmonic-forge#1115 reforge pass 1)."""
    return frozenset().union(*(s for case, sets in sweep_case_external_calls(sweep_body, tier_p).items()
                               if _canonical_case_id(case) in live_ids for s in sets))


def ae_external_calls(ae_body: str) -> frozenset[str]:
    """The AE's one required `External calls authorized:` set. The prose
    **Authorized:** line is for humans and is never read for calls."""
    sets = _field_sets(ae_body, AE_CALLS_LABEL)
    if len(sets) != 1:
        fail(f"AE needs exactly one `{AE_CALLS_LABEL}: none | <c1>; <c2>` line "
             f"(found {len(sets)}) -- tokens `llm:<provider>`, `paid-api:<name>`, "
             "`message:<channel>` (harmonic-forge#1115)")
    return sets[0]


def validate_external_calls_match(authorized: frozenset[str], swept: frozenset[str]) -> None:
    """Exact set equality, reported in both directions."""
    if authorized == swept:
        return
    missing, extra = sorted(swept - authorized), sorted(authorized - swept)
    fail("AE `External calls authorized:` must equal the sweep's live-case `External calls:` "
         f"union exactly -- not authorized: {', '.join(missing) or 'none'}; authorized but not "
         f"swept: {', '.join(extra) or 'none'} (harmonic-forge#1115)")


def validate_ae_external_calls(ae_body: str, swept: frozenset[str] | None) -> None:
    """harmonic-forge#1115 AC9, the AE side: the field is required; when a
    sweep is on the SHA its union must equal the field's set."""
    authorized = ae_external_calls(ae_body)
    if swept is not None:
        validate_external_calls_match(authorized, swept)


def _newest_in(comments: list[dict], sha: str, kind: str) -> str | None:
    """The body of the newest `kind=` comment on `sha` in `comments`, or None."""
    import check_lane3_ready
    found = [c for c in comments if (m := check_lane3_ready.FOOTER_KIND.search(c.get("body", "")))
             and m.group(1).lower() == kind
             and check_lane3_ready.same_sha(check_lane3_ready.footer_sha(c), sha)]
    return max(found, key=lambda c: c["id"]).get("body", "") if found else None


def _newest_on_sha(repo: str, issue: int, sha: str, kind: str) -> str | None:
    """The body of the newest `kind=` comment on `sha`, or None."""
    import check_lane3_ready
    return _newest_in(check_lane3_ready.fetch_comments(repo, issue), sha, kind)


def _latest_sweep_calls(repo: str, issue: int, sha: str, spec_comment: int | None) -> frozenset[str] | None:
    """The newest sweep's live-case call union on `sha`, for a standalone AE;
    None when no sweep is on that SHA. With a sweep but no `--spec-comment`
    the live ids are unknown, so it refuses rather than guessing."""
    body = _newest_on_sha(repo, issue, sha, "sweep")
    if body is None:
        return None
    if spec_comment is None:
        fail(f"a sweep is posted on {sha[:12]}, so this AE's `{AE_CALLS_LABEL}:` field is compared "
             "with its live cases' calls -- pass --spec-comment <id> naming the Lane 3 spec whose "
             "`classes=` footer says which cases are live (harmonic-forge#1115)")
    spec = _spec_body(repo, spec_comment, issue)
    return sweep_external_calls(body, spec_live_ids(spec), spec_is_tier_p(spec))


def refuse_orphan_ae(repo: str, issue: int, sha: str) -> None:
    """harmonic-forge#1179 AC3: `--kind ae` only, never the shared publish path."""
    if _newest_on_sha(repo, issue, sha, "sweep") is not None:
        fail(f"a sweep is already posted on {sha[:12]}; a standalone AE now would leave it before "
             "the newest AE. Post the new AE with `--kind ae-and-sweep` so a sweep follows it "
             "(R-0208, harmonic-forge#1179). A production run's second AE (R-0377: a dry run and "
             "its `--mode apply` are two AEs) posts the same way, with `--kind ae-and-sweep "
             "--prod-run`, because check_lane3_ready requires a sweep after the newest AE")


def validate_sweep_against_posted_ae(repo: str, issue: int, sha: str, sweep_body: str,
                                     live_ids: set[str], tier_p: bool = False) -> None:
    """harmonic-forge#1115 AC9, the sweep side: R-0208 posts the AE first, so
    the sweep is checked against the newest AE on its own SHA, and refused
    when there is none."""
    swept = sweep_external_calls(sweep_body, live_ids, tier_p)
    ae_body = _newest_on_sha(repo, issue, sha, "ae")
    if ae_body is None:
        fail(f"no AE is posted on {sha[:12]} -- the AE goes first and its `{AE_CALLS_LABEL}:` "
             "field must equal this sweep's external calls (R-0208, harmonic-forge#1115)")
    validate_external_calls_match(ae_external_calls(ae_body), swept)


def validate_prod_run_sweep_tier(sweep_body: str) -> None:
    """harmonic-forge#1640 (R-0377): a production run's sweep is at `Write
    tier: P`. The runner reads the sweep's tier only after the operator's grant
    is spent, so a non-P sweep is refused here, before it posts. Necessary,
    never sufficient: the AE's declaration and the grant stay the authority."""
    tier = parse_write_tier(sweep_body)
    if tier != "P":
        fail("a production run (--prod-run) needs its sweep at `Write tier: P`; this sweep "
             f"declares tier {tier or 'undeclared'} -- post the AE and sweep at `Write tier: P` "
             "(R-0377, harmonic-forge#1640)")


def validate_sweep_after_prod_run_ae(comments: list[dict], sha: str, sweep_body: str) -> None:
    """harmonic-forge#1640, the `--kind sweep` side: tier P is required when
    the newest AE on this SHA, or the newest AE anywhere on the thread (the
    runner's own read, `check_lane3_ready.latest_by_kind`; operator ruling D57),
    carries any `prod-run=` footer field. `raw_field`, not `declared`: a
    malformed declaration still requires P (fails closed)."""
    import check_lane3_ready
    newest = check_lane3_ready.latest_by_kind(comments, "ae")
    for ae in (_newest_in(comments, sha, "ae"), newest.get("body", "") if newest else None):
        if ae is not None and _prod_run.raw_field(ae) is not None:
            validate_prod_run_sweep_tier(sweep_body)
            return


#: harmonic-forge#1179: the `**AE by name:**` grammar lives in one module,
#: `ae_by_name.py`, used here at AE and sweep time and by
#: post_lane_discussion.py at spec-post time, so the two can never disagree
#: (reforged after preclose pass 2: each file once re-matched the line with
#: its own regex). The prose **Authorized:** line is never read for this.
import ae_by_name


def spec_ae_by_name(spec_body: str) -> set[str]:
    """The canonical case ids the spec flags. A line that does not parse
    refuses: it is never read as absent."""
    try:
        return ae_by_name.parse_spec(spec_body)
    except ae_by_name.ByNameError as exc:
        fail(f"{exc}; re-post the spec with `**AE by name:** none` or "
             "`**AE by name:** TC1: <what>; TC2: <what>` (harmonic-forge#1179)")
    return set()  # unreachable: fail() raises


def validate_ae_by_name(spec_body: str, ae_body: str, sweep_body: str | None) -> None:
    """Every flagged case is named on the AE's line or carried forward in the
    sweep (R-0366); anything else is refused, by id.

    `sweep_body=None` is a standalone AE before its sweep exists. The orphan
    guard (AC3) means no sweep is on that SHA yet, so nothing can be carried
    forward: every flagged case must be on the AE's line."""
    flagged = spec_ae_by_name(spec_body)
    if not flagged:
        return
    try:
        answered = ae_by_name.parse_ae(ae_body)
    except ae_by_name.ByNameError as exc:
        fail(f"{exc} (harmonic-forge#1179)")
        return
    if sweep_body is None:
        missing = flagged - (answered or set())
        if missing:
            fail(f"the spec flags {ae_by_name.label(missing)} for the AE by name, and this "
                 "standalone AE does not name them on an `**AE by name:**` line; name them, or "
                 "post `ae-and-sweep` to carry them forward (harmonic-forge#1179)")
        return
    if answered is None:
        fail(f"the spec flags {ae_by_name.label(flagged)} for the AE by name, so the AE needs one "
             "`**AE by name:** TC1, TC2` line (harmonic-forge#1179)")
        return
    missing = flagged - answered - ae_by_name.carried(sweep_body)
    if missing:
        fail(f"the AE does not name the spec's by-name case(s) {ae_by_name.label(missing)} on its "
             "`**AE by name:**` line, and the sweep does not carry them forward (harmonic-forge#1179)")


def _canonical_case_id(case: str) -> str:
    """`P2`, `TC2`, `TC02` and `2` are one case: the footer and Tier P branches
    compare live ids against the sweep's canonical TC numbers. Delegates to the
    one canonicalizer, so the by-name check and the live-case checks agree on
    every id (F1179 reforge pass 1, survivor 2)."""
    return ae_by_name.canonical_id(case)


def _canonical_live_ids(live) -> set[str]:
    return {_canonical_case_id(case) for case in live}


def footer_live_case_ids(spec_body: str) -> set[str]:
    """The case ids a spec's `classes=` footer marks `live`, as written
    (`1`, `P2`); `_canonical_live_ids` maps them onto sweep TC numbers.

    The one live-id resolver (harmonic-forge#1115 sticky-wicket PATCH 1):
    an empty set only ever means "the footer marks no case live". When the
    live ids are unknown -- no `eras` reader, or no `classes=` case map on
    the last non-blank line (missing, misplaced, `absent` or empty) -- it
    refuses through `fail()` rather than read as "no live cases"."""
    if _eras is None:
        fail("cannot tell which Lane 3 cases are live: the telemetry `eras` module that reads a "
             "spec's `classes=` footer is not importable (harmonic-forge#1115)")
    lines = [line.strip() for line in (spec_body or "").splitlines() if line.strip()]
    footer = lines[-1] if lines and lines[-1].startswith("<!--") else ""
    classes = _eras.parse_case_map(footer, "classes")
    if not classes:
        fail("cannot tell which Lane 3 cases are live: the referenced spec's last non-blank line "
             "is not a footer carrying a `classes=` case map (e.g. `classes=1:live,2:ac`) -- "
             "post the spec with its footer and pass that comment (harmonic-forge#1115)")
    return {case for case, cls in classes.items() if cls == "live"}


def validate_sweep_script_reads(sweep_body: str, spec_body: str) -> None:
    """harmonic-forge#2007: each helper a case declares in the spec is read by
    a `Ran:` line in that case's sweep block (`sweep_script_reads`)."""
    import sweep_script_reads
    problems = sweep_script_reads.unread_helpers(sweep_body, spec_body, spec_is_tier_p(spec_body))
    if problems:
        fail("the sweep vouches for a case without reading the Lane 3 helper it declares "
             "(harmonic-forge#2007):\n  " + "\n  ".join(problems))


#: Only a LEADING outcome word, bold stripped: readiness text may say a check
#: "will fail closed" or that "pass/fail assertions" exist (post-verdict check).
_OUTCOME_WORD = re.compile(r"^\W*(pass|passed|fail|failed)\b", re.I)


def validate_sweep(body: str, spec_body: str, repo: str, issue: int) -> None:
    """a private-repo incident: `harmonic-forge/rules/testing-gate.md` (a private-repo incident) makes the
    `## Gate-readiness sweep -- <PREFIX><N>` heading mechanically required --
    Lane 3 refuses to execute without it -- but this validator had no check
    for it at all, so a headerless sweep posted successfully and was only
    caught downstream by manual thread inspection. a private-repo incident tightened this
    from a loose keyword-only match to the exact prefix/issue-number form,
    now that `repo`/`issue` are threaded through (see `_exact_heading_pattern`)."""
    if not SWEEP_HEADING.search(body):
        fail(
            "sweep body must contain a heading starting with 'Gate-readiness "
            "sweep' (e.g. '## Gate-readiness sweep — H<N>', a private-repo incident)"
        )
    exact = _exact_heading_pattern("Gate-readiness sweep", repo, issue)
    if exact is not None and not _heading_matches_exact(exact, body):
        fail(
            f"sweep heading must be exactly '## Gate-readiness sweep — "
            f"{_repo_prefix(repo)}{issue}' (trailing text after the number is "
            "fine) -- Lane 3's own readiness check refuses anything looser "
            "(a private-repo incident)"
        )
    # harmonic-forge#1022: a Tier P spec is detected first, by its own case
    # table, so no footer, numbered list or stray TC<n> can route it elsewhere.
    # Its ids are checked exactly as footer-named ids are: one line-anchored
    # TC entry each, with the same outcome, tier and empty-entry refusals.
    tier_p_ids = _tier_p_ids(spec_body)
    if tier_p_ids:
        body, _ = _canonicalize_tier_p(body, sweep=True)
        _validate_sweep_against_footer(body, tier_p_ids, footer_live_case_ids(spec_body))
        return
    footer_ids = footer_case_ids(spec_body)
    if footer_ids:
        _validate_sweep_against_footer(body, footer_ids, footer_live_case_ids(spec_body))
        return
    expected = case_ids(spec_body)
    actual = case_ids(body)
    if not expected:
        # a private-repo incident: the error used to assert "no identifiable test cases"
        # even when the parser had isolated a real section and simply found
        # nothing in it -- pointing the reader at the spec's contents when
        # the defect was in the parser's section isolation. Name what was
        # actually isolated so the two failure modes are distinguishable.
        section, has_heading = _case_section(spec_body)
        if has_heading:
            fail(
                "referenced Lane 3 spec's isolated test-case section has no "
                "identifiable cases (expected TC<n> identifiers or a "
                f"numbered list). Isolated section starts: {section.strip()[:200]!r}"
            )
        fail(
            "referenced Lane 3 spec has no identifiable test cases: expected "
            "either TC<n> identifiers or a numbered list under a '### Test "
            "cases' heading (see templates/hitl-test-review.md)"
        )
    if expected != actual:
        fail(f"sweep case IDs must exactly match spec (expected {sorted(expected, key=int)}, got {sorted(actual, key=int)})")
    # a private-repo incident: NO per-case *outcome* is required -- a gate-readiness sweep is a
    # PRE-execution artifact (`3-lane-protocol.md`), so no case has run and
    # neither `pass` nor `fail` is true. Requiring one could only be satisfied by
    # fabricating gate results inside the artifact that attests the gate is ready
    # to *start*; a private-repo incident and a private-repo incident were both parked on exactly that.
    #
    # But per-case *structure* is still required, and is enforced below rather
    # than inferred from the ID-set check above. `testing-gate.md` calls for "a
    # structured checklist ... one line per TC ... not a prose paragraph", and
    # the ID-set check cannot deliver that for the TC scheme: `TC_ID` is
    # unanchored, so N mentions in one sentence satisfy it. `LIST_ITEM` is
    # line-anchored, so the list scheme always did carry real entries -- the two
    # schemes are made consistent here, in the strong direction.
    spec_uses_tc_scheme = _classify_case_ids(spec_body)[1]
    sweep_section, _ = _case_section(body)

    fabricated = SWEEP_FABRICATED_OUTCOME.search(sweep_section)
    if fabricated:
        fail(
            "sweep states a test outcome (`pass`/`fail`), but a gate-readiness "
            "sweep is posted BEFORE the gate runs -- no case has an outcome yet. "
            "Describe readiness instead (`ready`, or `blocked` and why)."
        )
    # a private-repo incident: bitten three times -- check_lane3_ready.py already rejects a
    # sweep with no parseable [RWP] tier letter, but only after it is posted.
    # Reject it here too, before the GitHub write, using the same parser so
    # the two checks can never diverge.
    if parse_write_tier(body) is None:
        fail(f"sweep {NO_TIER_MESSAGE}")

    if spec_uses_tc_scheme:
        entries = SWEEP_TC_ENTRY.findall(sweep_section)
        named = {number for number, _ in entries}
        if named != expected:
            fail(
                "sweep needs one line per case, each naming its own TC -- found "
                f"entries for {sorted(named, key=int) or 'none'}, expected "
                f"{sorted(expected, key=int)}. Mentioning the identifiers in prose "
                "is not an entry (testing-gate.md: a structured checklist, not a "
                "prose paragraph)."
            )
        empty = [number for number, text in entries if not is_substantive(text.strip())]
        if empty:
            fail(f"sweep entries carry no text: TC{', TC'.join(sorted(set(empty), key=int))}")
    else:
        empty_list = [
            index for index, text in enumerate(SWEEP_LIST_ENTRY.findall(sweep_section), start=1)
            if not is_substantive(text.strip())
        ]
        if empty_list:
            fail(f"sweep entries carry no text: item(s) {empty_list}")


def resolve_project_board(repo: str, cwd: Path, step: str = "board read") -> tuple[str, str] | None:
    """Resolve the target repo's board from the canonical project manifest.

    `cwd` remains in the signature for compatibility with callers and tests,
    but board identity belongs to the target repo, not to whichever checkout
    launched the transport. Requiring the onboarded manifest entry also makes
    a missing checkout distinguishable from a repo that intentionally has no
    board: checkout location is irrelevant to this decision.

    A repo known only from its forge.toml has no board (harmonic-forge#1579
    ruling D13): `step` is refused by name, and no overlay board field is read.
    """
    del cwd
    try:
        refuse_board_ci(repo, step)
        return require_onboarded(repo).board
    except ManifestError as exc:
        fail(str(exc))


def resolve_board_tier(repo: str, owner: str, number: str, issue_number: int) -> str | None:
    # harmonic-forge#219: this read must see a board write that may have
    # happened moments earlier (the operator/Lane 2 just set Estimate), so it
    # never caches. That requirement is unchanged.
    #
    # a private-repo incident: it used to satisfy it by fetching the ENTIRE board (limit=1000,
    # ttl=0) and linearly scanning for one issue number -- hundreds of GraphQL
    # complexity points to read a single integer, on every `l1-post --kind
    # handoff`. Now a targeted per-issue query, which is still live (a targeted
    # live query is no less live than a live scan) but costs roughly one unit.
    # harmonic-forge#257: reads Tier, the model-routing signal. The shared
    # helper prefers the Tier field and falls back to deriving one from a legacy
    # numeric Estimate, so this is correct against a migrated or unmigrated
    # board, in either order.
    rest = _rest_field_values(repo, owner, number, issue_number, ["Tier"])
    if rest is not None:
        return rest["Tier"].lower() if rest["Tier"] else None
    if _item_list_cache is not None and hasattr(_item_list_cache, "fetch_issue_tier"):
        try:
            tier = _item_list_cache.fetch_issue_tier(
                repo, issue_number, number, run=lambda cmd: board_run(cmd, owner), owner=owner,
            )
        except _item_list_cache.GhItemListError as exc:
            fail(f"cannot read Tier for {repo}#{issue_number} on board {owner}/{number}: {exc}")
        if tier is not None:
            return tier
        if owner.lower() == repo.split("/", 1)[0].lower():
            return None  # the repo's own owner holds its board: the per-issue read saw everything
        # `None` is ambiguous (harmonic-forge#820): the issue has no Tier, or is not on the board,
        # OR the per-issue query is blind to it -- a USER-owned board attached to an issue in an
        # ORGANIZATION repo (the kenekted repos) returns no project items at all, however the
        # issue is boarded. Fall through to the full-board scan, which reads the board itself.
    # Fallback for a checkout whose harmonic-forge sibling predates #802 (or is
    # absent entirely). Deliberately the old full-board scan: correctness first,
    # cost second -- a stale sibling must still gate correctly, just expensively.
    # harmonic-forge#964: through item_list_cache, the gh shim's sanctioned board
    # reader, when it is importable; live (ttl=0, force) as before.
    if _item_list_cache is not None and hasattr(_item_list_cache, "fetch_full_board"):
        try:
            items = _item_list_cache.fetch_full_board(
                number, owner, limit=1000, ttl=0, force=True, run=lambda cmd: board_run(cmd, owner))
        except _item_list_cache.GhItemListError as exc:
            fail(f"cannot fetch project board {owner}/{number} to verify Estimate: {exc}")
    else:
        result = run("gh", "project", "item-list", number, "--owner", owner,
                     "--limit", "1000", "--format", "json")
        if result.returncode != 0:
            fail(f"cannot fetch project board {owner}/{number} to verify Estimate: " + result.stderr.strip())
        try:
            items = json.loads(result.stdout)["items"]
        except (json.JSONDecodeError, KeyError):
            fail(f"unexpected response shape from project board {owner}/{number}")
    for item in items:
        content = item.get("content") or {}
        # A board can carry issues from several repos; match the repo too when it is reported.
        if content.get("repository") and str(content["repository"]).lower() != repo.lower():
            continue
        if content.get("number") == issue_number:
            tier = item.get("tier")
            if isinstance(tier, str) and tier.strip():
                return tier.strip().lower()
            est = item.get("estimate")
            if not isinstance(est, (int, float)):
                return None
            # Same boundary as the retired THRESHOLD=8.
            return "deep" if est >= 8 else "standard" if est >= 5 else "fast"
    return None  # issue not on the board at all -- treat like an unset tier


def validate_plan_first_declared(value: str | None) -> None:
    """a private-repo incident: a handoff must DECLARE Plan-First; it may not be inferred.

    A hard refusal rather than a default, on `validate_board_fields_set`'s precedent
    directly above: an optional field silently falls back to the legacy
    body-parsing path forever, which is the drift this design exists to close.
    Every handoff author answering the question is the intended cost.

    The reason no default is honest: R-0244 has three triggers and only the
    first is in the handoff text. Trigger 2 asks whether the implementation's
    own operation mutates git state or live data; trigger 3 is an operator
    sentence in chat. Defaulting either way asserts an answer to questions the
    defaulting code cannot see, and the expensive direction -- a wrong
    "not Plan-First" -- lets Lane 2 implement without plan review, which is
    ADR-005 / a private-repo incident verbatim.
    """
    if value in ("true", "false"):
        return
    fail(
        "a handoff must declare --plan-first true|false (a private-repo incident). "
        "R-0244: Plan-First is required when Delegated Judgment Calls is "
        "anything other than 'none', OR the implementation's own operation "
        "mutates git state or live data, OR HITL said 'Plan-first #N'. The "
        "last two are not in the handoff body and cannot be recovered from "
        "it later -- which is why this is declared here rather than inferred "
        "downstream."
    )


#: harmonic-forge#989: the board fields a handoff requires. Tier is the
#: model-routing signal (#257); Theme and Venture are "required on every open
#: issue" (hrse docs/BOARD-FIELDS.md) but were only ever written at filing.
#: Order is the order the refusal names them in.
BOARD_FIELDS_REQUIRED = ("Tier", "Theme", "Venture")
#: `gh project field-list` page size. A board at the limit fails the gate.
FIELD_LIST_LIMIT = 100


def _rest_field_values(repo: str, owner: str, number: str, issue: int,
                       names: Iterable[str]) -> dict[str, str | None] | None:
    """Each named field's value read over REST (harmonic-forge#2055), or None
    when the caller must use its GraphQL read: another account's board, a
    refused call, an issue the list does not hold, or a field with no entry."""
    import board_rest
    if not board_rest.applies(owner):
        return None
    try:
        defined = {field["name"]: field
                   for field in board_rest.fields(board_run, owner, number, names)}
        item = board_rest.find_item(board_run, owner, number, repo, issue)
        if item is None:
            return None
        values = board_rest.values(board_run, item, [defined[name] for name in names])
    except board_rest.RestUnavailable as exc:
        board_rest.note_fallback(exc)
        return None
    return {name: (value or "").strip() or None for name, value in values.items()}


def board_field_names(owner: str, number: str) -> set[str]:
    """Every field name the board defines, read live.

    harmonic-forge#989 AC2: a failed read fails the gate. It is never read as
    "this board defines no fields", which would silently pass every handoff.
    """
    import board_rest
    if board_rest.applies(owner):  # harmonic-forge#2055: REST first, every page read
        try:
            return {field["name"] for field in
                    board_rest.fields(board_run, owner, number, BOARD_FIELDS_REQUIRED)}
        except board_rest.RestUnavailable as exc:
            board_rest.note_fallback(exc)
    # --limit: the default page is 30 fields, and a field past it would read as
    # undefined and go ungated (harmonic-forge#989 preclose pass 2).
    result = run("gh", "project", "field-list", number, "--owner", owner, "--format", "json",
                 "--limit", str(FIELD_LIST_LIMIT))
    if result.returncode != 0:
        fail(f"cannot read the field list of project {owner}#{number}: {result.stderr.strip()}")
    try:
        payload = json.loads(result.stdout)
        fields = payload["fields"]
        names = {str(field["name"]) for field in fields}
        total = payload.get("totalCount")
    except (json.JSONDecodeError, KeyError, TypeError):
        fail(f"unexpected field-list response shape from project {owner}#{number}")
    # Every board defines at least Title, so an empty list is a bad read, never
    # "this board defines nothing to gate" (harmonic-forge#989 preclose pass 2).
    if not names:
        fail(f"project {owner}#{number} returned an empty field list")
    # A short page that reports a larger total omitted fields (preclose
    # post-verdict check): refuse it rather than gate on part of the list.
    if total is not None and total != len(fields):
        fail(f"project {owner}#{number} returned {len(fields)} of {total} fields")
    if len(fields) >= FIELD_LIST_LIMIT:
        fail(f"project {owner}#{number} returned {len(fields)} fields, the read limit; "
             "a field past it would go ungated")
    return names


def read_board_fields(repo: str, owner: str, number: str, issue: int,
                      names: Iterable[str]) -> dict[str, str | None]:
    """Each named field's value on the issue's board item, read fresh (`ttl=0`).

    A same-owner board is read per field through the targeted per-issue query.
    A cross-owner board (#820: user-owned board, org repo) is blind to that
    query, so it is read from ONE board scan for every field, never one scan
    per field. Scanned items carry lowercased field keys.
    """
    names = list(names)
    rest = _rest_field_values(repo, owner, number, issue, names)
    if rest is not None:
        return rest
    cross_owner = owner.lower() != repo.split("/", 1)[0].lower()
    if (not cross_owner and _item_list_cache is not None
            and hasattr(_item_list_cache, "fetch_issue_field")):
        values: dict[str, str | None] = {}
        for name in names:
            try:
                value = _item_list_cache.fetch_issue_field(
                    repo, issue, number, field=name, run=lambda cmd: board_run(cmd, owner), ttl=0,
                    owner=owner)
            except _item_list_cache.GhItemListError as exc:
                fail(f"cannot read {name} for {repo}#{issue} on board {owner}/{number}: {exc}")
            values[name] = value.strip() if isinstance(value, str) and value.strip() else None
        return values
    # Cross-owner, or a sibling predating #802: the board scan, through the
    # shim-sanctioned reader when it is importable (#964), as resolve_board_tier does.
    if _item_list_cache is not None and hasattr(_item_list_cache, "fetch_full_board"):
        try:
            items = _item_list_cache.fetch_full_board(
                number, owner, limit=1000, ttl=0, force=True, run=lambda cmd: board_run(cmd, owner))
        except _item_list_cache.GhItemListError as exc:
            fail(f"cannot fetch project board {owner}/{number} to verify board fields: {exc}")
    else:
        result = run("gh", "project", "item-list", number, "--owner", owner,
                     "--limit", "1000", "--format", "json")
        if result.returncode != 0:
            fail(f"cannot fetch project board {owner}/{number} to verify board fields: "
                 + result.stderr.strip())
        try:
            items = json.loads(result.stdout)["items"]
        except (json.JSONDecodeError, KeyError):
            fail(f"unexpected response shape from project board {owner}/{number}")
    item: dict = {}
    for candidate in items:
        content = candidate.get("content") or {}
        if content.get("repository") and str(content["repository"]).lower() != repo.lower():
            continue
        if content.get("number") == issue:
            item = candidate
            break
    values = {}
    for name in names:
        value = item.get(name.lower())
        values[name] = str(value).strip() if value not in (None, "") and str(value).strip() else None
    return values


def validate_board_fields_set(repo: str, issue: int) -> None:
    """a private-repo incident: a handoff must not post if the target issue's board
    Tier field is unset (harmonic-forge#257 — was Estimate) -- HRSE2's planning rules (R-0268–R-0274,
    .claude/skills/lane1-gate/SKILL.md § Estimation and decomposition) already
    require it in prose, but harmonic-forge#202's model-tier gate silently no-ops
    without it (a missing estimate reads identically to "below 8 points").
    Found live 2026-08-09: a private-repo incident and a private-repo incident both had handoffs posted
    with a stated point estimate that was never written to the board.

    harmonic-forge#989 widened it from Tier to Tier, Theme and Venture, and
    its refusal now names a command that works on an existing issue
    (`board_fields.py set`), where the old one named `gh_issue.py`, which
    can only file a new issue. A field the board does not define is not
    gated; a field-list read that errors fails closed.

    No-ops entirely on a repo with no project board configured (e.g.
    vitalharmony/openclaw-projects today) -- this gate only applies where
    a board exists to enforce against."""
    board = resolve_project_board(repo, Path.cwd(), "board field list")
    if board is None:
        return
    owner, number = board
    defined = board_field_names(owner, number)
    gated = [name for name in BOARD_FIELDS_REQUIRED if name in defined]
    if not gated:
        return
    values = read_board_fields(repo, owner, number, issue, gated)
    missing = [name for name in gated if values.get(name) is None]
    if not missing:
        return
    flags = " ".join(f"--{name.lower()} <{name}>" for name in missing)
    fail_remote(
        f"{repo}#{issue} has no board {', '.join(missing)} set on project {owner}#{number} -- "
        "required before a handoff can post (HRSE2's planning rules R-0268–R-0274, .claude/skills/lane1-gate/SKILL.md § Estimation and decomposition; hrse "
        "docs/BOARD-FIELDS.md; harmonic-forge#202's model-tier gate silently "
        "no-ops without a Tier). Set them with:\n"
        f"  python3 ~/harmonic-forge/tools/gh/board_fields.py set --repo {repo} --issue {issue} {flags}\n"
        "Options are read live from the board. Tier: fast = 1-3 pts, "
        "standard = 5, deep = 8+ (deep is the only tier that requires the "
        "high-tier model)."
    )


def repo_milestone_titles(repo: str) -> list[str]:
    """Every open milestone title on `repo`, or [] if it uses none.

    harmonic-forge#283 NC1: a failed query fails LOUD. An auth or network
    error must never be indistinguishable from "this repo genuinely has no
    milestones" -- that would silently turn `validate_milestone_set()` into a
    no-op at exactly the moment the check matters, which is harmonic-forge#263's
    class of defect. Mirrors resolve_board_tier's own fail-on-fetch-error
    behaviour (`:283-284`)."""
    result = run("gh", "api", f"repos/{repo}/milestones",
                 "-X", "GET", "-f", "state=open", "--jq", ".[].title")
    if result.returncode != 0:
        fail(f"cannot read milestones for {repo}: {result.stderr.strip()}")
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def issue_milestone_title(repo: str, issue: int) -> str | None:
    result = run("gh", "api", f"repos/{repo}/issues/{issue}", "--jq", ".milestone.title // \"\"")
    if result.returncode != 0:
        fail(f"cannot read milestone for {repo}#{issue}: {result.stderr.strip()}")
    title = result.stdout.strip()
    return title or None


def validate_milestone_set(repo: str, issue: int) -> None:
    """harmonic-forge#283: a handoff must not post if the target issue has no
    milestone -- the field is release membership, and an unset one is
    indistinguishable from a deliberate "not in any release."

    Structurally mirrors validate_board_fields_set() above, including its graceful
    no-op: a repo with no open milestones at all (openclaw-projects)
    is not gated, because there is nothing to enforce against. Requiredness is
    derived from live state rather than a hardcoded per-repo list.

    Lazy population, not retroactive: only an issue actively entering a lane
    needs this decided, same philosophy as Tier's own documented rule."""
    titles = repo_milestone_titles(repo)
    if not titles:
        return
    if issue_milestone_title(repo, issue) is not None:
        return
    # NC4: because requiredness is derived live, the first milestone created in
    # a previously milestone-less repo switches this gate on for every existing
    # unmilestoned issue at once, with no lazy-population grace period. The fix
    # command is named inline so that is a one-line unblock rather than a
    # surprise mid-handoff.
    fail_remote(
        f"{repo}#{issue} has no milestone set -- required before a handoff can "
        f"post (harmonic-forge#283: the milestone is release membership, and "
        f"unset reads identically to 'deliberately in no release'). "
        f"Set it with: gh api repos/{repo}/issues/{issue} -X PATCH "
        f"-F milestone=<number>, or via the issue UI. "
        f"Open milestones on {repo}: {', '.join(titles)}. "
        f"Every issue goes into a numbered release (R-0485)."
    )


import release_milestone  # (harmonic-forge#1382 C1: the one definition)
_RELEASE_TITLE = release_milestone.RELEASE_TITLE


def current_release_milestone(titles: list[str]) -> str | None:
    """harmonic-forge#1033: the current release is the open milestone with the
    lowest version-shaped title, compared numerically (`3.9` < `3.10`).

    Only a bare number matches: `v3.0`, `3.0-rc` and `3.0 hotfix` are never a
    release. Turnover is closing the milestone; until 3.0 closes, 3.1 is not
    current. None when no open title is version-shaped."""
    return release_milestone.current_release(titles)


def validate_milestone_current(repo: str, issue: int, kind: str, ack: str | None) -> None:
    """harmonic-forge#1033 / R-0404: a handoff or rework posts only for an issue
    in the current release milestone. The belt queues a lane for a posted
    handoff whatever its milestone wherever a repo sets no `active_milestones`,
    and holds one outside them where it does; a parked filing
    (`gh_issue.py --parked-with-handoff`, harmonic-forge#1749) carries the ack.

    Only a repo with no open milestones is exempt (harmonic-forge#2254).
    `--milestone-ack` overrides; `_post_kind` writes the reason into
    the posted body. An unset milestone on a handoff is also
    `validate_milestone_set`'s refusal; on a rework only this one reports it."""
    titles = repo_milestone_titles(repo)
    if not titles:
        return
    if ack:
        return
    milestone = issue_milestone_title(repo, issue)
    current = current_release_milestone(titles)
    if milestone is not None and milestone == current:
        return
    # harmonic-forge#1750 preclose pass 1: an unset milestone on a handoff also
    # trips validate_milestone_set, and both fixes are GitHub state, so this
    # refusal carries the marker too or _collect drops it from the pair.
    (fail_remote if milestone is None else fail)(
        f"{repo}#{issue} is in milestone {milestone or '(none)'}, not the current "
        f"release ({current or 'none version-shaped'}) -- R-0404: a {kind} posts "
        f"only for current-release work; the belt holds an out-of-release candidate "
        f"only where projects.toml sets active_milestones. Move the issue, or "
        f"override with --milestone-ack \"<reason>\" (a parked-with-handoff "
        f"filing's reason, harmonic-forge#1749)."
    )


def issue_is_open(repo: str, issue: int) -> None:
    # harmonic-forge#220: REST migration off GraphQL-backed `gh issue view`.
    # REST's `.state` is lowercase ("open"/"closed"), unlike GraphQL's
    # ("OPEN"/"CLOSED") -- confirmed live, 2026-08-11.
    result = run("gh", "api", f"repos/{repo}/issues/{issue}", "--jq", ".state")
    if result.returncode or result.stdout.strip() != "open":
        fail(f"issue {repo}#{issue} is not open")


#: Same loose match as gh_issue.py's own filing-time check (harmonic-forge
#: #778 AC1) -- a false positive costs one extra `--add-label`, a false
#: negative reproduces #769/#772/#774.
_TOOLING_EXCEPTION_MENTION = re.compile(r"\btooling[\s,-]+exception\b", re.IGNORECASE)


def declares_tooling_exception(body: str) -> bool:
    """Whether the handoff's Next lead line declares Tooling Exception
    (shared with its pre-issue form, harmonic-forge#1751)."""
    match = re.search(LEAD_LABEL.format(label="Next"), lead_region(body))
    return bool(_TOOLING_EXCEPTION_MENTION.search(match.group("text") if match else ""))


def validate_tooling_exception_labelled(body: str, repo: str, issue: int, labels=None) -> None:
    """harmonic-forge#778 AC1, second half: `gh_issue.py` catches this at
    FILING time; this catches the case gh_issue#769/#772/#774 actually were
    -- a Tooling Exception handoff posted onto an issue filed some other way
    (by hand, by a different tool, or before this check existed) that never
    picked up the label. `block_missing_preclose_inspection.py`'s merge-time
    gate is the backstop of last resort; this is the earliest point a lane
    can catch the same gap, before any implementation work starts."""
    if not declares_tooling_exception(body):
        return
    if "tooling-exception" not in (issue_labels(repo, issue) if labels is None else labels):
        fail(
            f"this handoff's Next line declares Tooling Exception but "
            f"{repo}#{issue} does not carry the tooling-exception label "
            f"(harmonic-forge#778) -- that label is what arms the "
            f"pre-close merge gate. Add it first:\n"
            f"  gh issue edit {issue} --repo {repo} --add-label tooling-exception"
        )


def issue_labels(repo: str, issue: int) -> set[str]:
    """The issue's labels, read live. Shared by both label checks
    (harmonic-forge#838)."""
    result = run("gh", "api", f"repos/{repo}/issues/{issue}", "--jq", ".labels[].name")
    if result.returncode:
        fail(f"cannot read labels on {repo}#{issue}")
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


#: harmonic-forge#997: every Lane 1 post that hands work forward after a gate
#: result. A handoff, a ready-for-l3 or an AE starts the next round as surely as
#: a rework does.
STICKY_CHECKED_KINDS = ("rework", "handoff", "ready-for-l3", "ae", "sweep", "ae-and-sweep")


#: harmonic-forge#1247 and #1354. `relay`: a step the handoff planned that only
#: Lane 1 can enable (a push, a CI render), with no change asked of the work. It
#: is no sticky-wicket round and raises no route floor. `rebase` (harmonic-forge#1359)
#: is no sticky-wicket round either (`sticky_receipt.NOT_A_ROUND`).
REWORK_KINDS = ("correction", "rebase", "relay")


#: What a `rebase` rework asks for besides the rebase (harmonic-forge#2303).
_BEYOND_REBASE = re.compile(
    r"(?im)^[ \t]*\**[ \t]*Beyond the rebase[ \t]*\**[ \t]*:[ \t]*\**[ \t]*(?P<text>\S.*)$")
_NO_REASON = re.compile(r"^`?(?:none|n/a|nothing|<[^<>]*>)`?\.?$", re.IGNORECASE)


def rebase_check_command(branch: str, issue: int | None = None) -> str:
    """The `lane1_rebase.py --check` call for `branch`, run by Lane 1 itself.
    The issue is the branch's own number when the caller has none."""
    common = run("git", "rev-parse", "--path-format=absolute", "--git-common-dir")
    folder = str(Path(common.stdout.strip()).parent) if common.returncode == 0 else "<repo folder>"
    numbered = re.match(r"(?:feat|fix)/(\d+)-", branch)
    number = str(issue or (numbered.group(1) if numbered else "<issue>"))
    tool = Path(__file__).resolve().parents[1] / "lane" / "lane1_rebase.py"
    return shlex.join(["python3", str(tool), "--check", folder, number, branch])


def validate_rebase_reason(body: str, issue: int, branch: str) -> None:
    """Lane 1 does its own rebases, conflicts included (R-0390), so a `rebase`
    rework says what the branch needs that only Lane 2 can do."""
    match = _BEYOND_REBASE.search(lead_region(body))
    value = match.group("text").strip().strip("*").strip() if match else ""
    if not is_substantive(value) or _NO_REASON.match(value):
        fail(f"a rebase rework on #{issue} has no filled `**Beyond the rebase:** <what else is needed>` lead "
             "line (harmonic-forge#2303). Lane 1 does the rebase itself, conflicts included:\n  "
             f"{rebase_check_command(branch, issue)}\n"
             "Post this rework only when the branch needs work outside the conflicting files, and say what")


def validate_sticky_wicket(repo: str, issue: int, *, kind: str | None = None,
                           sha: str | None = None, rework_kind: str | None = None) -> None:
    """harmonic-forge#997: a rework after two consecutive non-PASS gate results
    needs a sticky-wicket receipt through the newer one. The thread is read in
    full (paginated); a thread that cannot be read refuses rather than skips."""
    result = run("gh", "api", "--paginate", f"repos/{repo}/issues/{issue}/comments")
    if result.returncode:
        fail(f"cannot read the comments on {repo}#{issue} for the sticky-wicket check")
    try:
        comments = sticky_receipt.parse_pages(result.stdout)
    except ValueError:
        fail(f"unreadable comment thread on {repo}#{issue}")
    reason = sticky_receipt.refusal(repo, issue, comments, kind=kind, attested_sha=sha,
                                    rework_kind=rework_kind)
    if reason:
        fail(reason)


#: A `**UI change:**` value declaring no UI change.
_UI_NONE = re.compile(r"^`?none`?\.?$", re.IGNORECASE)
#: harmonic-forge#1453: keys whose pending plan grant `validate_ui_brand` accepted
#: as "would record"; `settle_ui_plans` records them after every check passes.
_UI_PLAN_TO_SETTLE: set[str] = set()


def ui_change_declared(body: str, repo: str, issue) -> str | None:
    """The handoff's filled `**UI change:**` value, or None for a repo that owes
    no such line; refuses an absent or unfilled one (harmonic-forge#1274, #1596).
    Shared with `validate_ui_brand`'s pre-issue form (harmonic-forge#1751)."""
    if not ui_grant.imc_waiver.is_home_repo(repo):
        if (why := manifest_scope.manifest_error()) is not None:
            fail(f"projects.toml could not be read ({why}), so whether {repo} owes a "
                 "`**UI change:**` line is unknown (harmonic-forge#1596)")
        return None
    match = ui_grant.UI_CHANGE_RE.search(lead_region(body))
    value = match.group("text").strip().strip("*").strip() if match else ""
    if not value or not is_substantive(value) or re.fullmatch(r"<[^<>]*>", value):
        fail(f"handoff on {repo}#{issue} has no filled `**UI change:**` lead line "
             "(harmonic-forge#1274): write `**UI change:** none`, or say in plain words what is "
             "replaced and what goes away")
    return value


def validate_ui_brand(body: str, repo: str, issue: int, globs=None, comments=None) -> None:
    """harmonic-forge#1274 AC6/AC7, reforged (comment 6699562919, step 6): a
    declaration that fails closed, not a recognizer that fails open.

    Every handoff on an issue in a home repo (harmonic-forge#1596; an unreadable
    projects.toml refuses, never skips) carries a `**UI change:**` lead line: `none`, or
    in plain words what is replaced and what goes away. Absent or unfilled: refuse.
    `none` passes on the declaration alone: the Affected Files path scanner that
    cross-checked it was deleted (sticky-wicket 6702216500, operator ruling 2026-11-07),
    because a free-text recognizer failed open on every new row shape. Anything else needs
    the operator's plan grant recorded on the issue (`## UI plan grant — <KEY>`,
    `ui_grant.find_record`). The required `ui-approval` status is the hard stop at merge.
    `globs` (unused, kept for callers) and `comments` (tests) replace the reads."""
    value = ui_change_declared(body, repo, issue)
    if value is None or _UI_NONE.match(value):
        return
    key = ui_grant.imc_waiver.issue_key(repo, issue) or f"{repo}#{issue}"
    try:
        thread = comments if comments is not None else ui_grant.issue_comments(repo, issue)
    except ui_grant.RecordRefused as exc:
        fail(f"cannot read {repo}#{issue}'s comments to find its UI plan grant "
             f"(harmonic-forge#1274): {exc}")
    if ui_grant.find_record(thread, key, "plan") is not None:
        return
    # harmonic-forge#1453 change 1: a pending plan entry passes here with a
    # read-only target check and is recorded only after every check, just before
    # the post (`settle_ui_plans`); a dry run therefore writes nothing.
    plan = (ui_grant.read_grant(key) or {}).get("plan") if comments is None else None
    # Sticky-wicket PATCH P3: an operator-dropped entry authorizes nothing.
    if plan and plan.get("status") != ui_grant.STATUS_DROPPED:
        verdict, detail = ui_grant.read_target(repo, issue)
        if verdict == "open":
            print(f"[l1-post] UI plan grant for {key} is pending: it is recorded just before "
                  "this post (harmonic-forge#1453)")
            _UI_PLAN_TO_SETTLE.add(key)
            return
        fail(f"handoff on {repo}#{issue} declares a UI change; its pending UI plan grant cannot "
             f"be recorded ({detail}) (harmonic-forge#1453)")
    fail(f"handoff on {repo}#{issue} declares a UI change but the issue has no recorded UI "
         f"plan grant (harmonic-forge#1274): the operator types `UI {key}: <reason>` as a "
         f"prompt's first line; the next handoff on {key} or Lane 1's belt records it; "
         f"until then, discharge the owed handoff with `python3 tools/gh/gh_issue.py "
         f"--repo {repo} --defer-existing {issue} --handoff-exception awaiting-ui-grant "
         f"--handoff-exception-reason {shlex.quote('**UI change:** ' + value)}`")


def settle_ui_plans(repo: str, issue: int) -> None:
    """harmonic-forge#1453 change 1: record each pending plan grant the UI check
    accepted, after every check passed and before the handoff posts; then
    refetch and require the record. `refused` and `dropped` refuse at once; any
    other outcome (another session's sweep may have recorded or claimed it,
    preclose pass 1, S3) is judged by the refetch alone."""
    for key in sorted(_UI_PLAN_TO_SETTLE):
        outcome, line = ui_grant.settle_plan(key)
        if outcome in ("refused", "dropped"):
            fail(f"the pending UI plan grant for {key} was not recorded, so the handoff is not "
                 f"posted: {line}")
        try:
            thread = ui_grant.issue_comments(repo, issue)
        except ui_grant.RecordRefused as exc:
            fail(f"cannot refetch {repo}#{issue} to confirm {key}'s UI plan grant: {exc}")
        if ui_grant.find_record(thread, key, "plan") is None:
            fail(f"the pending UI plan grant for {key} was not recorded, so the handoff is not "
                 f"posted: the refetch does not find it on {repo}#{issue} ({line})")
    _UI_PLAN_TO_SETTLE.clear()


def validate_pitch_inspected(repo: str, issue: int, labels=None) -> None:
    """harmonic-forge#838 AC3: R-0238 trigger 4. Unconditional, unlike the
    Next-field check above: the labels are read live at post time, so a label
    added after the draft was written still triggers it, whatever the draft
    says."""
    reason = pitch_receipt.refusal(repo, issue, issue_labels(repo, issue) if labels is None else labels)
    if reason:
        fail(reason)


_TABLE_CELL_SPLIT = re.compile(r"(?<!\\)\|")
_CELL_EMPHASIS = re.compile(r"[*_`]")


def _cell(cell: str) -> str:
    """A table cell as trigger 6 compares it (harmonic-forge#1718 preclose pass 1,
    mechanism A): emphasis and backticks stripped, so `**Create**` and `` `new` ``
    read as `create` and `new`, then whitespace stripped and lowercased."""
    return _CELL_EMPHASIS.sub("", cell).strip().lower()


def _adds_a_file(line: str) -> bool:
    """harmonic-forge#1718: an Affected Files table row whose change type starts
    `Create`, or whose Lines cell is `new` (posted handoffs write a new file as
    `| new | Add — … |`). Split on unescaped pipes only, so `str \\| None` in a
    cell stays one cell; a leading pipe's empty cell is dropped, so the cells
    are File, Lines, Change type. Both cells are normalized by `_cell` before
    either test. Header and separator rows match neither test."""
    row = line.strip()
    cells = _TABLE_CELL_SPLIT.split(row)
    if row.startswith("|"):
        cells = cells[1:]
    if len(cells) < 3:
        return False
    return _cell(cells[2]).startswith("create") or _cell(cells[1]) == "new"


def _affected_table_rows(section: str) -> list[str]:
    """The Affected Files section's table rows (harmonic-forge#1718). The section
    is read through `markdown_strip.visible_text` (#1103's reader), so fenced,
    quoted and indented-code examples are gone; only lines starting with `|`
    count, so prose like `a | b | Create` is not a row. Every such line counts,
    in any table, in any position, under any `####` sub-heading or label line:
    a positional rule ("the first table is the table") fails open on a Create
    row in a later table, and this reader fails toward refusal (#920).
    Several tables: columns are read by position as the template's
    `File | Lines | Change type`. A table with a different column layout is
    read the same way, and a row with fewer than 3 cells never fires; that is
    an accepted good-faith residual, like a bullet-form section. No header
    mapping: it would grow the parsing.
    Commented example rows count. HTML comments are not stripped: a regex
    stripper reads `` `<!--` `` in an inline code span as an unclosed comment
    and blanks every later row (a fail-open); #920 and #1502 ruled against
    comment lexing; and `_route_snapshot.affected_files` reads this section the
    same way, so trigger 6 and the route snapshot agree on what was declared.
    The cost of a commented Create row is one pitch-inspection run."""
    rows: list[str] = []
    for line in markdown_strip.visible_text(section).splitlines():
        if line.strip().startswith("|"):
            rows.append(line)
    return rows


def not_a_build_creates_a_file(body: str) -> bool:
    """R-0238 trigger 6's condition: `Not a build:` while Affected Files create a
    file (harmonic-forge#1718; shared with its pre-issue form, #1751)."""
    if not _external_field.is_not_a_build(section_content(body, "External Equivalents")):
        return False
    return any(_adds_a_file(line)
               for line in _affected_table_rows(section_content(body, "Affected Files")))


def validate_not_a_build_pitch(body: str, repo: str, issue: int) -> None:
    """harmonic-forge#1718: R-0238 trigger 6, whatever the labels. A `Not a build:`
    claim while Affected Files create a file is read by pitch-inspection first."""
    if not not_a_build_creates_a_file(body):
        return
    reason = pitch_receipt.verdict_refusal(
        repo, issue, "R-0238 trigger 6: this handoff claims `Not a build` while Affected Files "
                     "create a file, so pitch-inspection reads the claim first",
        trigger="R-0238 trigger 6: ")
    if reason:
        fail(reason)


# a private-repo incident: files whose presence in two branches carries no information about
# merge risk.
#   - `transaction-log.md` is a GENERATED VIEW, regenerated from `git log` by
#     `scripts/transaction_log.py` on demand (`mise run transaction-log-regen`)
#     -- a private-repo incident. The exclusion still holds, but for a DIFFERENT reason than
#     it did under the old append-on-every-`mise run commit` model, and the
#     distinction is load-bearing: that model was safe because EVERY branch
#     touched the file harmlessly, so co-modification was pure noise. This one
#     is safe because ALMOST NO branch touches it, and the rare one that does
#     writes a deterministic derivation of git history rather than an authorial
#     edit -- so a difference between two branches reflects which commits each
#     branch's HEAD can see, never competing human changes. Conflicts are still
#     resolved by regenerating, not by merging either side.
#   - `frontend/package.json`'s version line is rewritten by
#     `scripts/bump_version.py` on the same flow, resolved by taking the higher
#     value.
# Excluded whole-file rather than line-scoped: safe specifically because
# `bump_version.py` writes only `frontend/package.json` (its PACKAGE_JSON
# constant) and never `frontend/package-lock.json`, so a REAL dependency
# conflict between two branches still co-signals in the lock file and still
# blocks. Never add `frontend/package-lock.json` here -- that is the residual
# guard that makes excluding `package.json` safe at all (a private-repo incident AC5).
_MECHANICAL_PATHS = frozenset({"transaction-log.md", "frontend/package.json"})


def changed_files(base: str, ref: str, cwd: Path | None = None) -> set[str]:
    result = run("git", "diff", "--name-only", base, ref, cwd=cwd)
    if result.returncode:
        fail(f"cannot inspect changed files for {ref!r}")
    return {line for line in result.stdout.splitlines() if line}


def _already_upstream(
    sibling_sha: str, merge_base: str, upstream: str, *, cwd: Path | None = None
) -> bool:
    """Whether a sibling branch's work is already contained in `upstream`,
    including when it landed as a SQUASH commit.

    a private-repo incident: the obvious check -- `git merge-base --is-ancestor` -- is wrong
    for this repo. A squash merge writes a brand-new single-parent commit with
    no ancestry link to the branch it came from, so `--is-ancestor` returns
    false for every branch merged under the standing PR flow. Measured against
    all five of the issue's incident branches: `--is-ancestor` misses every one
    (e.g. `fix/913-delete-activity-mixin`, merged as `3fed649`, whose parent is
    `f4d290e` -- a squash, not a merge).

    Instead, build a throwaway commit of the branch's own tree on its own
    merge-base and ask whether THAT patch is already upstream. `git cherry`
    prefixes `-` when an equivalent patch exists upstream and `+` when it does
    not. Per-commit `git cherry` on the branch itself is not sufficient: a
    multi-commit branch squashed into one has no individual commit whose
    patch-id matches, so it reports `+` for work that is fully merged.

    Fails safe: any git error yields empty stdout, so this returns False and
    the sibling is still compared -- a false block, never a false pass.
    """
    # Merge-commit / fast-forward shape. Kept as a fast path, not as the whole
    # mechanism: for a true ancestor, merge_base == sibling_sha, so the probe
    # below would be an EMPTY commit and `git cherry` reports `+` for it (an
    # empty patch matches nothing upstream). Without this branch the predicate
    # returns False for plainly-merged branches -- harmless in aggregate, since
    # an ancestor's `changed_files()` is empty and cannot overlap anything, but
    # it would make the predicate lie about what it measures and let the
    # merge-commit test pass vacuously.
    if run("git", "merge-base", "--is-ancestor", sibling_sha, upstream, cwd=cwd).returncode == 0:
        return True
    tree = run("git", "rev-parse", f"{sibling_sha}^{{tree}}", cwd=cwd).stdout.strip()
    if not tree:
        return False
    probe = run("git", "commit-tree", tree, "-p", merge_base, "-m", "probe", cwd=cwd).stdout.strip()
    if not probe:
        return False
    return run("git", "cherry", upstream, probe, cwd=cwd).stdout.strip().startswith("-")


def sibling_overlaps(
    target_files: set[str],
    siblings: Iterable[str],
    *,
    upstream: str = "origin/main",
    exclude: frozenset[str] = _MECHANICAL_PATHS,
    cwd: Path | None = None,
) -> list[tuple[str, set[str]]]:
    """(branch, overlapping_paths) for every sibling that genuinely conflicts.

    a private-repo incident: extracted out of `world_checks()` so the overlap comparison is
    testable at all. `world_checks()` calls live GitHub/network state before
    ever reaching this logic, so the comparison could not be exercised
    end-to-end; this function is free of GitHub and network calls (the git
    plumbing runs for real, against a temp repo, in its tests).

    Raises nothing -- the caller decides how to fail, which is what keeps this
    assertable without catching SystemExit.
    """
    conflicts: list[tuple[str, set[str]]] = []
    for sibling in siblings:
        if sibling == "main":
            continue
        sibling_sha = resolve_sha(sibling, cwd=cwd)
        sibling_base = run("git", "merge-base", upstream, sibling_sha, cwd=cwd)
        if sibling_base.returncode:
            continue
        merge_base = sibling_base.stdout.strip()
        if _already_upstream(sibling_sha, merge_base, upstream, cwd=cwd):
            continue
        overlap = (target_files & changed_files(merge_base, sibling_sha, cwd=cwd)) - exclude
        if overlap:
            conflicts.append((sibling, overlap))
    return conflicts


def active_worktree_branches(cwd: Path | None = None) -> set[str]:
    result = run("git", "worktree", "list", "--porcelain", cwd=cwd)
    if result.returncode:
        fail("cannot inspect sibling worktrees")
    return {
        line.removeprefix("branch refs/heads/")
        for line in result.stdout.splitlines()
        if line.startswith("branch refs/heads/")
    }


def validate_comment_target(url: str, repo: str, issue: int) -> int:
    """`repo` here is the manifest's normalized (lowercased) form
    (`resolve_repo` returns `Project.repo`), but GitHub's own API returns
    `html_url` in the repo's real, possibly-mixed-case slug -- confirmed
    canonical-cased, exact-match comparison was never wrong until a
    mixed-case org (LeasePAL-ML, harmonic-forge#800) exposed it. Owner/repo
    is case-insensitive on GitHub, so the path comparison must be too.
    """
    parsed = urlparse(url)
    expected_path = f"/{repo}/issues/{issue}"
    comment = re.search(r"(?:^|&)issuecomment-(\d+)(?:&|$)", parsed.fragment)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "github.com"
        or parsed.path.lower() != expected_path.lower()
        or not comment
    ):
        fail(f"posted comment target {url!r} does not match requested {repo}#{issue}")
    return int(comment.group(1))


def world_checks(
    repo: str, issue: int, sha: str, branch: str, *, ack_overlap: str | None = None,
    acknowledged_out: list[tuple[str, list[str]]] | None = None,
) -> tuple[list[str], list[str]]:
    """Run non-cacheable readiness checks immediately before publication.

    Returns (checks, warnings) -- warnings is durable text the caller appends
    into the posted comment body itself (a private-repo incident: the override must be part
    of the record on the thread, not just a CLI argument that leaves no trace).
    """
    issue_is_open(repo, issue)
    return branch_world_checks(repo, sha, branch, ack_overlap=ack_overlap,
                               acknowledged_out=acknowledged_out)


def branch_world_checks(
    repo: str, sha: str, branch: str, *, ack_overlap: str | None = None,
    acknowledged_out: list[tuple[str, list[str]]] | None = None, cwd: Path | None = None,
) -> tuple[list[str], list[str]]:
    """`world_checks` after `issue_is_open`: the branch, SHA and sibling-overlap
    checks, which need no issue (harmonic-forge#1751). `gh_issue.py
    --handoff-file` runs it before the issue exists, in the caller's checkout
    (`cwd`); `world_checks` runs it in the process cwd, as before."""
    # The cwd keyword only when one is given, so the world_checks path makes
    # exactly the calls it made before the split.
    at = {"cwd": cwd} if cwd is not None else {}
    remote = run("git", "ls-remote", "--heads", "origin", branch, **at)
    if remote.returncode or not remote.stdout.split():
        fail(f"origin does not have branch {branch!r}")
    if remote.stdout.split()[0] != sha:
        fail(f"origin/{branch} no longer matches the attested SHA")
    target_base = run("git", "merge-base", "origin/main", sha, **at)
    if target_base.returncode:
        fail("cannot calculate target merge-base")
    target_files = changed_files(target_base.stdout.strip(), sha, **at)
    warnings: list[str] = []
    rulings = load_overlap_rulings(repo)
    for sibling, overlap in sibling_overlaps(
        target_files, active_worktree_branches(**at) - {branch, "main"}, **at
    ):
        message = f"active sibling branch {sibling!r} overlaps target files: {', '.join(sorted(overlap))}"
        if ack_overlap is not None:
            # harmonic-forge#1457 AC5: an explicit flag wins; the post path
            # records it (with these paths) only after the comment publishes.
            warnings.append(f"- {message} -- acknowledged: {ack_overlap}")
            if acknowledged_out is not None:
                acknowledged_out.append((sibling, sorted(overlap)))
            continue
        ruling = find_overlap_ruling(rulings, branch, sibling)
        if ruling is None or not overlap <= set(ruling["paths"]):
            fail(message)  # AC3: no ruling for the pair, or a path it never covered
        warnings.append(f"- {message} -- acknowledged: stored ruling: {ruling['reason']}")
    return ["issue-open", "origin-branch-sha-match", "active-worktree-overlap"], warnings


# harmonic-forge#1457: an operator's overlap ruling, entered once per branch
# pair. Keyed on repo + the sorted branch pair and the overlapping paths, never
# a SHA, so it survives a rebase (AC4). A coordination warning, not an
# authorization (harmonic-forge#1297): the threat model is good-faith.
OVERLAP_RULINGS_ENV = "L1_POST_OVERLAP_RULINGS_DIR"


def _overlap_rulings_path(repo: str) -> Path:
    root = os.environ.get(OVERLAP_RULINGS_ENV) or str(Path.home() / ".claude/state/overlap-rulings")
    return Path(root) / (repo.lower().replace("/", "__") + ".json")


def load_overlap_rulings(repo: str) -> list[dict]:
    """The repo's stored rulings; a missing or unreadable store is empty."""
    try:
        data = json.loads(_overlap_rulings_path(repo).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    return [r for r in data.get("rulings", []) if isinstance(r, dict)]


def find_overlap_ruling(rulings: list[dict], branch: str, sibling: str) -> dict | None:
    pair = sorted((branch, sibling))
    return next((r for r in rulings if r.get("branches") == pair), None)


def record_overlap_rulings(repo: str, branch: str, reason: str | None,
                           acknowledged: list[tuple[str, list[str]]], active: set[str]) -> None:
    """Write or replace the ruling for each acknowledged pair, and drop every
    ruling of this repo naming a branch that is no longer an active worktree
    branch (AC4). Called only after a comment publishes, so a dry run or a
    refused post records nothing. Atomic replace, as `_etag_cache._store`."""
    rulings = [r for r in load_overlap_rulings(repo)
               if all(b in active for b in r.get("branches", []))]
    for sibling, paths in (acknowledged if reason is not None else []):
        pair = sorted((branch, sibling))
        rulings = [r for r in rulings if r.get("branches") != pair]
        rulings.append({"branches": pair, "reason": reason, "paths": sorted(paths),
                        "recorded_at": datetime.now(UTC).isoformat()})
    path = _overlap_rulings_path(repo)
    if not rulings and not path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "repo": repo.lower(), "rulings": rulings}, handle, indent=2)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


_REMOTE_URL = re.compile(
    r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"(?P<repo>[^/]+/[^/]+?)(?:\.git)?$"
)


def _cwd_repo_from_git(cwd: Path | None) -> str | None:
    """`owner/name` for the repo `cwd` sits in, from git alone -- no API call.

    harmonic-forge#220's REST-first policy applied to this function's own
    repo-resolution half. `gh repo view` is a GraphQL call, and GraphQL
    rate-limits by query POINT COST rather than call count: a session that ran
    a few expensive Projects V2 / `timelineItems` queries can find EVERY
    GraphQL call refused while REST keeps working normally (confirmed live,
    2026-09-22 -- `gh api rate_limit` reported `graphql: used 0, remaining
    5000` while raw `curl` to the GraphQL endpoint returned HTTP 200 with a
    `RATE_LIMIT` error body). That took `l1_post.py` down entirely: this check
    runs before `--ack-no-pr-required` is consulted, so no override reached
    it, and no AE/sweep/handoff could be posted at all while a Lane 3 sat
    blocked waiting for one.

    Git is the right source here anyway, not merely the available one. The
    worktree unreliability the docstring below records is specifically about
    `gh`'s own implicit repo *detection*; `git remote get-url origin` reads
    the worktree's shared config directly and has no such ambiguity
    (confirmed live from two separate worktrees of two different repos).
    Returns None rather than failing, so the caller can fall back.
    """
    remote = run("git", "remote", "get-url", "origin", cwd=cwd)
    if remote.returncode or not remote.stdout.strip():
        return None
    match = _REMOTE_URL.match(remote.stdout.strip())
    return match.group("repo") if match else None


def _open_prs_via_rest(cwd_repo: str, branch: str, cwd: Path | None) -> list[dict] | None:
    """Open PRs for `branch` against main, over REST. None = the call failed.

    `head` is `owner:branch`, and the owner is taken from `cwd_repo` rather
    than assumed: a same-repo branch (every case this protocol produces) has
    the repo's own owner, and passing it explicitly keeps the filter correct
    rather than relying on GitHub's default.
    """
    head = f"{cwd_repo.split('/')[0]}:{branch}"
    result = run("gh", "api",
                 f"repos/{cwd_repo}/pulls?head={head}&base=main&state=open",
                 cwd=cwd, env=_pr_lookup_env())
    if result.returncode:
        return None
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    # REST's `state` is lowercase where GraphQL's is upper; normalise to the
    # caller's existing GraphQL-shaped expectation rather than teaching the
    # caller two vocabularies.
    return [{"number": pr.get("number"), "state": str(pr.get("state", "")).upper()}
            for pr in payload] if isinstance(payload, list) else None


def require_open_pr(
    repo: str, branch: str, *, ack_no_pr_required: str | None = None, cwd: Path | None = None,
    open_missing: bool = False, issue: int | None = None, sha: str | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """a private-repo incident: `ready-for-l3`/`ae` must not be postable for a branch with
    no open PR against `main`.

    Every consuming repo's CI workflow (confirmed live, `harmonic-forge` and
    `HRSE2` both) triggers only on `pull_request` or `push` to `main` -- a
    feature-branch push alone guarantees zero check runs on the attested SHA.
    Lane 3's own R-0354 then mechanically (and correctly) returns BLOCKED on
    that empty check-run list, bouncing back to Lane 1 to open the PR after
    the fact -- confirmed live three times in one session (a private-repo incident, a private-repo incident,
    a private-repo incident) before this closed the gap at its source.

    **`repo` (the GitHub issue's repo) is deliberately NOT what this queries
    against** (preclose finding). A cross-repo attestation (`_source_repo_is_hrse`'s
    own docstring, a private-repo incident) can name `--repo vitalharmony/harmonic-forge`
    for an issue whose attested branch/PR live in `vitalharmony/hrse` -- `gh pr
    list --repo <issue repo>` would then return `[]` for a PR that is genuinely
    open, elsewhere. The actual source-of-truth repo is always the one `cwd`
    sits in, never `--repo`.

    a private-repo incident: `gh pr list --head <branch> --base main` with NO `--repo`
    silently returned `[]` for a real, open, matching PR when run from a git
    *worktree* (confirmed live) -- `gh`'s own implicit repo detection for
    `pr list` is not reliable from a worktree. So the repo is resolved
    explicitly (from the git remote, else from projects.toml by checkout path;
    harmonic-forge#804 replaced the `gh repo view` fallback, which ran before
    any per-project identity was applied) and passed to `pr list` as `--repo`,
    rather than leaving `gh` to infer it.

    Returns (checks, warnings, opened): warnings is durable text the caller
    appends into the posted comment body itself (mirroring `--ack-overlap`'s a
    private-repo incident pattern) so an override leaves a trace on the thread,
    never just a CLI argument that leaves none.

    harmonic-forge#942: with `open_missing` (the caller passes it for
    `ready-for-l3` only), a missing PR is opened here instead of refused,
    over REST against the same `cwd_repo` the lookup used. `opened` is its
    one-line record, rendered under its own heading -- never through
    `warnings`, which renders as an operator acknowledgement. `ae` still
    refuses: it follows a `ready-for-l3` on the same SHA, so a missing PR
    there is an anomaly. `--prod-run` on a `ready-for-l3` is refused only
    after this step (`_post_kind`), which can leave an opened PR behind; that
    PR is wanted, and re-entry finds it open.
    """
    if open_missing and (issue is None or sha is None):
        fail("open_missing needs issue and sha")
    # harmonic-forge#220, REST first, GraphQL only as a fallback. Both halves
    # of this check -- resolving the repo and listing its PRs -- used to be
    # GraphQL-backed (`gh repo view`, `gh pr list`), which made the whole
    # posting transport unusable whenever GraphQL alone was throttled. See
    # `_cwd_repo_from_git` for the incident.
    prs: list[dict] | None = None
    cwd_repo = _cwd_repo_from_git(cwd)
    if cwd_repo is not None:
        prs = _open_prs_via_rest(cwd_repo, branch, cwd)

    if prs is None:
        # Fallback: the original GraphQL path, unchanged. Reached when the
        # remote is not a recognised github.com URL, or REST itself failed --
        # never silently, so a genuinely broken check still fails loudly below.
        # harmonic-forge#804: the checkout's repo comes from projects.toml, not
        # `gh repo view` -- that call ran before any identity was applied, and
        # under the wrong login it cannot see a client account's repo at all.
        # Only when git did NOT already name the repo: this branch is also reached
        # when REST failed for a transient reason with `cwd_repo` in hand, and
        # overwriting that with a manifest lookup would hard-fail in a per-issue
        # `.worktrees/*-impl` worktree, which no `Project.worktrees` entry covers.
        if cwd_repo is None:
            try:
                cwd_repo = project_for_path(cwd or Path.cwd()).repo
            except ManifestError as exc:
                fail("cannot resolve the current repo (git remote unusable, and the "
                     f"checkout is not registered in projects.toml): {exc}")
            if not cwd_repo:
                fail("cannot resolve the current repo: its projects.toml entry "
                     "declares no `repo`")
        result = run("gh", "pr", "list", "--repo", cwd_repo, "--head", branch,
                     "--base", "main", "--json", "number,state", cwd=cwd)
        if result.returncode:
            fail("cannot check for an open PR: " + (result.stderr.strip() or "gh pr list failed"))
        try:
            prs = json.loads(result.stdout)
        except json.JSONDecodeError:
            fail("gh pr list returned unparseable output")
    if any(pr.get("state") == "OPEN" for pr in prs):
        return ["pr-open"], [], []
    if open_missing and ack_no_pr_required is None:
        number = _open_pr(cwd_repo, repo, branch, issue, sha, cwd)
        return ([f"pr-opened #{number}"], [],
                [f"- PR {cwd_repo}#{number} opened by `l1-post` for `{branch}` against `main` "
                 "(no PR was open; harmonic-forge#942)."])
    message = (
        f"no open PR exists for {branch!r} against main -- CI will never run "
        f"on this SHA until one does. Open one first, from the branch's own "
        f"repo checkout (not necessarily {repo!r}, the issue's repo -- see "
        f"this function's own docstring): gh pr create --head {branch} "
        f"--base main --title '...' --body-file <path>"
    )
    if ack_no_pr_required is None:
        fail(message)
    return [ACK_APPLIED_CHECK], [f"- {message} -- acknowledged: {ack_no_pr_required}"], []


def _open_pr(cwd_repo: str, repo: str, branch: str, issue: int, sha: str,
             cwd: Path | None) -> int:
    """Open `branch` -> `main` in `cwd_repo` and return the PR number (harmonic-forge#942).

    The body never carries a closing keyword (harmonic-forge#911): a batched
    issue closes by an explicit close command after its merge."""
    log = run("git", "log", "-1", "--format=%s", sha, cwd=cwd)
    title = (log.stdout.strip() if not log.returncode else "") or f"{branch} ({repo}#{issue})"
    body = (f"Related to {repo}#{issue}.\n\n"
            "Opened by `l1-post --kind ready-for-l3` (harmonic-forge#942).\n")
    result = run("gh", "api", f"repos/{cwd_repo}/pulls", "-f", f"head={branch}",
                 "-f", "base=main", "-f", f"title={title}", "-f", f"body={body}", cwd=cwd)
    try:
        number = json.loads(result.stdout).get("number") if not result.returncode else None
    except (json.JSONDecodeError, AttributeError):
        number = None
    if not isinstance(number, int):
        fail(f"could not open a PR for {branch!r} against main in {cwd_repo}: "
             + (result.stderr.strip() or result.stdout.strip() or "no PR number returned"))
    print(f"[l1-post] opened PR #{number} for {branch} against main", file=sys.stderr)
    return number


def pr_issue_marker(
    repo: str, issue: int, branch: str, sha: str,
    *, local_check: tuple[str, str] | None = None, snapshot_out: dict | None = None,
    local_check_mode: str | None = None, audit_sampled: bool = False,
) -> str:
    """Versioned, pre-merge PR↔issue provenance for every onboarded repo.

    `local_check` is `(started_at, finished_at)` from `static_checks()`,
    additive to the existing `v1` marker shape (AC4): every field that
    existed before harmonic-forge#745 is unchanged, in the same position,
    with the same name. Omitting it leaves the marker exactly as it was
    pre-#745.

    Also takes a single, non-waiting `gate_ci.ci_conclusion()` snapshot of
    the PR's `verify` check-run (harmonic-forge#745 AC1) -- taken here,
    after `source_repo`/the PR are already resolved below, rather than
    re-resolved by the caller. One call site; whatever state comes back
    (`pending`/`green`/`red`/`absent`/`unknown`) is recorded as-is, never
    waited on or retried. `snapshot_out`, when given, receives that same
    state as `ci_state` (harmonic-forge#892), so the attempt record and the
    footer can never disagree."""
    source_repo = _cwd_repo_from_git(None)
    if source_repo is None:
        fail("cannot resolve source repo for PR provenance")
    head = f"{source_repo.split('/')[0]}:{branch}"
    prs = run("gh", "api", f"repos/{source_repo}/pulls?head={head}&base=main&state=open",
              env=_pr_lookup_env())
    if prs.returncode:
        fail("cannot resolve open PR for provenance: " + prs.stderr.strip())
    try:
        matches = json.loads(prs.stdout)
    except json.JSONDecodeError:
        fail("open PR provenance response was unparseable")
    if not isinstance(matches, list) or len(matches) != 1:
        fail("expected exactly one open PR for provenance")
    issue_data = run("gh", "api", f"repos/{repo}/issues/{issue}")
    if issue_data.returncode:
        fail("cannot resolve issue provenance: " + issue_data.stderr.strip())
    try:
        issue_node = json.loads(issue_data.stdout)["node_id"]
    except (json.JSONDecodeError, KeyError, TypeError):
        fail("issue provenance response lacked node_id")
    pr = matches[0]
    if not pr.get("node_id") or not pr.get("number"):
        fail("open PR provenance response lacked identity")
    timing_fields = ""
    if local_check is not None:
        started_at, finished_at = local_check
        timing_fields += f" local-check-start={started_at}; local-check-end={finished_at};"
    # harmonic-forge#745 AC1: one snapshot, no wait -- one call site, with no
    # retry/poll loop. (`ci_conclusion` itself makes 2+N `gh api` calls: a SHA
    # resolve for a short SHA, the runs list, and one jobs call per run.)
    ci_state, _ci_detail = gate_ci.ci_conclusion(source_repo, sha, required={"verify"},
                                                 reader=_ci_reader(source_repo))
    if snapshot_out is not None:
        snapshot_out["ci_state"] = ci_state
    timing_fields += (f" ci-check-name=verify; ci-snapshot-state={ci_state}; "
                      f"ci-snapshot-at={datetime.now(UTC).isoformat()};")
    if local_check_mode is not None:  # harmonic-forge#894 step 3: which check ran
        timing_fields += f" local-check={local_check_mode};"
        if audit_sampled:  # step 6: the full check ran because this post was sampled
            timing_fields += " local-check-audit=sampled;"
    # F745 Lane 3 gate FAIL: `head-sha={sha}{timing_fields}` omitted the `;`
    # separating `head-sha`'s value from the next field -- `timing_fields`
    # starts with a space, not `;`, so `head-sha=<sha> local-check-start=...`
    # parsed as ONE corrupted head-sha value, silently dropping every
    # timing field behind it and feeding a garbage SHA to the reporter's
    # re-query (AC2). The semicolon after `head-sha={sha}` is unconditional
    # -- timing_fields is non-empty on every real call (the CI snapshot
    # always runs), so this is never a cosmetic trailing `;` in practice.
    return (f"<!-- lane-pr-link v1; issue-repo={repo}; issue={issue}; "
            f"issue-node-id={issue_node}; pr-repo={source_repo}; pr={pr['number']}; "
            f"pr-node-id={pr['node_id']}; head-sha={sha};{timing_fields} -->")


HRSE_DEPENDENCY_DIRS = ("frontend/node_modules", "backend/.venv")
# harmonic-forge#795: `frontend/src/runtimeConfig.ts` reads these at module
# load, so any test whose imports reach the real apiClient/authManager chain
# throws in a scratch worktree that has no `frontend/.env`. The same three
# keys HRSE2's `scripts/provision_worktree.py` (FRONTEND_ENV_KEYS) seeds.
HRSE_FRONTEND_ENV_KEYS = ("VITE_KEYCLOAK_URL", "VITE_KEYCLOAK_REALM", "VITE_KEYCLOAK_WEB_CLIENT_ID")
HRSE_FRONTEND_ENV = "frontend/.env"


def _read_env_keys(path: Path) -> dict[str, str]:
    """`KEY=value` pairs of a dotenv file, comments and blanks skipped."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):  # preclose: a stray byte must not abort l1-post
        return {}
    values = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values


def _provision_scratch_frontend_env(repo_root: Path, scratch: Path) -> str | None:
    """COPY the three Keycloak keys from the source worktree's `frontend/.env`
    into the scratch worktree's own, never a symlink: a build writes
    `VITE_APP_VERSION` through `writeFileSync`, which follows a symlink back
    into the source repo (hrse#1356). Best-effort (harmonic-forge#795): a
    missing source file, a missing or empty key (runtimeConfig.ts tests the
    value's truthiness), or an existing scratch file is skipped and never
    fails the check. Returns None when written, else the reason it was not,
    which the caller prints so a false block is never mistaken for the
    branch's own failure (preclose pass 1)."""
    target = scratch / HRSE_FRONTEND_ENV
    if target.exists() or target.is_symlink():
        return f"the scratch {HRSE_FRONTEND_ENV} already exists"
    values = _read_env_keys(repo_root / HRSE_FRONTEND_ENV)
    unset = [key for key in HRSE_FRONTEND_ENV_KEYS if not values.get(key)]
    if unset:
        return f"the source {HRSE_FRONTEND_ENV} has no value for {', '.join(unset)}"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("".join(f"{key}={values[key]}\n" for key in HRSE_FRONTEND_ENV_KEYS))
    except OSError as exc:
        return f"it could not be written ({exc.strerror or exc})"
    return None


def _announce_scratch_frontend_env(repo_root: Path, scratch: Path) -> None:
    """Provision, and say so on stderr when skipped, so a false block is never
    mistaken for the branch's own failure (harmonic-forge#795 preclose pass 1)."""
    skipped = _provision_scratch_frontend_env(repo_root, scratch)
    if skipped:
        print(f"[l1-post] scratch {HRSE_FRONTEND_ENV} not provisioned: {skipped}; a test that "
              "imports the real api client will fail on missing env, not on the branch "
              "(run `mise run worktree-provision` here)", file=sys.stderr)


# harmonic-forge#945 (reforged after sticky-wicket, comment 6070187605): the
# source install is linked only when the manifests beside it are byte-identical
# to the attested commit's; any difference means a real install in the scratch.
# The manifests are read next to the directory that actually holds the install
# (the link resolved), because Lane 1's tools worktree links the main checkout's
# install, which nothing re-installs when main's manifests move.
_DEPENDENCY_MANIFESTS = {
    "frontend/node_modules": ("frontend", ("package.json", "package-lock.json")),
    "backend/.venv": ("backend", ("requirements.txt", "requirements-dev.txt")),
}
_DEPENDENCY_INSTALLS = {
    "frontend/node_modules": [("npm", "ci")],
    "backend/.venv": [("mise", "exec", "--", "python3", "-m", "venv", ".venv"),
                      (".venv/bin/pip", "install", "-r", "requirements.txt", "-r", "requirements-dev.txt")],
}
DEPENDENCY_INSTALL_TIMEOUT_SECONDS = 900


def _manifest_differences(owner: Path, scratch_dir: Path, names: tuple[str, ...]) -> list[str]:
    """Names of the manifests that differ (or exist on one side only), by
    _manifest_compare (harmonic-forge#1539: a version-only bump is equal)."""
    def read(path: Path) -> bytes | None:
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:  # preclose pass 1: a directory or unreadable file
            fail(f"cannot read {path}: {exc}")
            raise AssertionError("unreachable") from exc  # fail() exits
    return [name for name in names if not _manifest_compare.manifests_equal(
        name, read(owner / name), read(scratch_dir / name), _manifest_compare.has_gyp(name, owner, scratch_dir))]


def _install(command: tuple[str, ...], cwd: Path) -> subprocess.CompletedProcess[str]:
    try:
        # errors="replace": a non-UTF-8 byte in install output must not raise
        # past fail() (preclose pass 1).
        return subprocess.run(command, cwd=cwd, text=True, errors="replace", capture_output=True,
                              check=False, timeout=DEPENDENCY_INSTALL_TIMEOUT_SECONDS)
    except OSError as exc:  # missing or non-executable tool (preclose pass 1)
        fail(f"scratch install could not start: {' '.join(command)}: {exc}")
    except subprocess.TimeoutExpired:
        fail(f"scratch install timed out after {DEPENDENCY_INSTALL_TIMEOUT_SECONDS}s: "
             f"{' '.join(command)}")
    raise AssertionError("unreachable")  # fail() exits


STALE_INSTALL_FIX = {
    "frontend/node_modules": "cd {dir} && npm ci",
    "backend/.venv": "cd {dir} && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt",
}
_REQ_SKIP = ("-r", "-e", "-c", "--")


def requirement_lines(text: str) -> list[str]:
    """Requirement specifiers from a requirements file: comments, blank lines
    and `-r`/`-e`/`-c`/option lines dropped, `--hash` stripped. Markers and
    extras are kept; the venv's own `packaging` evaluates them."""
    out = []
    for raw in text.splitlines():
        line = raw.split(" #", 1)[0].split("\t#", 1)[0].strip()
        if not line or line.startswith("#") or line.startswith(_REQ_SKIP):
            continue
        out.append(line.split(" --hash", 1)[0].strip())
    return out


#: Runs inside the source venv (harmonic-forge#970 pass-1 survivors 5/14): version
#: specifier semantics and environment markers, from that venv's own `packaging`.
_VENV_CHECK = """
import json, sys
try:
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
except ImportError:
    from pip._vendor.packaging.requirements import Requirement
    from pip._vendor.packaging.utils import canonicalize_name
import importlib.metadata as m
installed = {}
for d in m.distributions():  # first on sys.path wins, as imports resolve
    if d.metadata.get("Name"):
        installed.setdefault(canonicalize_name(d.metadata["Name"]), d.version)
stale = []
for line in json.load(sys.stdin):
    req = Requirement(line)
    if req.marker is not None and not req.marker.evaluate():
        continue
    have = installed.get(canonicalize_name(req.name))
    if have is None:
        stale.append(f"{req.name} MISSING (wants {req.specifier})")
    elif not req.specifier.contains(have, prereleases=True):
        stale.append(f"{req.name} {have} (wants {req.specifier})")
print(json.dumps(stale))
"""


class StaleProbeError(Exception):
    """The install could not be checked; l1-post refuses rather than link blind."""


def _lockfile_drift(workdir: Path, install: Path) -> list[str]:
    """Top-level packages whose installed version differs from the version
    `package-lock.json` resolved: a lockfile-only bump inside the
    package.json range, which `npm ls` cannot see (pass-2 survivor 3). The
    same equality check as the pip pins; no stored state. A missing or
    unreadable lockfile adds nothing (npm ls still gates)."""
    try:
        packages = json.loads((workdir / "package-lock.json").read_text()).get("packages") or {}
    except (OSError, ValueError):
        return []
    drift = []
    for key, meta in packages.items():
        if not key.startswith("node_modules/") or key.count("node_modules/") != 1:
            continue
        want = (meta or {}).get("version")
        if not want:
            continue
        manifest = install / key[len("node_modules/"):] / "package.json"
        try:
            have = json.loads(manifest.read_text()).get("version")
        except (OSError, ValueError):
            continue  # absent optional or platform package: npm ls reports real misses
        if have != want:
            drift.append(f"{key[len('node_modules/'):]} {have} (lockfile {want})")
    return drift


def install_staleness(dependency_dir: str, install: Path) -> list[str]:
    """What the source install lacks against its own manifest, empty when it
    satisfies it (harmonic-forge#970 AC1). Frontend: `npm ls --depth=0 --json`
    `missing`, or `invalid` direct deps (extraneous is allowed). Backend: each
    requirement checked by the venv's own `packaging` (specifier semantics,
    markers). A probe that cannot run raises StaleProbeError: fail closed."""
    workdir = install.parent
    if dependency_dir == "frontend/node_modules":
        try:
            proc = subprocess.run(["npm", "ls", "--depth=0", "--json"], cwd=workdir, text=True,
                                  errors="replace", capture_output=True, timeout=120, check=False)
            tree = json.loads(proc.stdout or "")
            if not isinstance(tree, dict):
                raise ValueError("npm ls output is not an object")
            deps = tree.get("dependencies") or {}  # npm omits the key for an empty tree
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            raise StaleProbeError(f"`npm ls --depth=0 --json` in {workdir} could not run: {exc}") from exc
        stale = [f"{name} (missing)" if dep.get("missing") else f"{name} (invalid)"
                 for name, dep in deps.items()
                 if isinstance(dep, dict) and (dep.get("missing") or dep.get("invalid"))]
        return sorted(stale + _lockfile_drift(workdir, install))
    if dependency_dir == "backend/.venv":
        lines: list[str] = []
        for name in _DEPENDENCY_MANIFESTS[dependency_dir][1]:
            path = workdir / name
            if path.is_file():
                lines += requirement_lines(path.read_text(errors="replace"))
        if not lines:
            return []
        try:
            proc = subprocess.run([str(install / "bin" / "python"), "-c", _VENV_CHECK],
                                  input=json.dumps(lines), text=True, errors="replace",
                                  capture_output=True, timeout=60, check=False)
            if proc.returncode:
                raise ValueError(proc.stderr.strip()[-300:] or f"exit {proc.returncode}")
            return sorted(json.loads(proc.stdout))
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            raise StaleProbeError(f"the venv check in {install} could not run: {exc}") from exc
    return []


def _provision_scratch_dependency(repo_root: Path, scratch: Path, dependency_dir: str) -> str:
    """Link `dependency_dir` from the source checkout when the manifests beside
    the real install equal the attested commit's byte for byte; otherwise
    install for real in the scratch. Returns "linked" or "installed". A failed
    install fails the check; it never falls back to the link."""
    source = repo_root / dependency_dir
    if not source.is_dir():
        fail(f"source worktree dependency directory is missing: {dependency_dir}")
    workdir, names = _DEPENDENCY_MANIFESTS[dependency_dir]
    # Resolve once and link to exactly what was compared, so retargeting the
    # source link afterward cannot change what the scratch uses (preclose pass 1).
    install = source.resolve()
    differ = _manifest_differences(install.parent, scratch / workdir, names)
    target = scratch / dependency_dir
    if not differ:
        # harmonic-forge#970 AC1: equal manifests are not enough. A source
        # install that does not satisfy its own manifest would be linked and
        # fail the whole check twenty minutes later; refuse it in seconds.
        try:
            stale = install_staleness(dependency_dir, install)
        except StaleProbeError as error:
            fail(f"cannot verify source install {dependency_dir} before linking it: {error}")
        if stale:
            fail(f"source install {dependency_dir} ({install}) does not satisfy its manifest: "
                 f"{', '.join(stale[:12])}{' …' if len(stale) > 12 else ''}\n"
                 f"  fix: {STALE_INSTALL_FIX[dependency_dir].format(dir=install.parent)}\n"
                 f"  (checks direct dependencies against package.json ranges and "
                 f"requirements pins, not the lockfile's transitive pins)")
        target.symlink_to(install, target_is_directory=True)
        return "linked"
    print(f"[l1-post] scratch {dependency_dir}: installing (the linked install's "
          f"{', '.join(differ)} differ from the attested commit's)", file=sys.stderr)
    for command in _DEPENDENCY_INSTALLS[dependency_dir]:
        installed = _install(command, scratch / workdir)
        if installed.returncode:
            tail = "\n".join((installed.stdout + installed.stderr).splitlines()[-40:])
            fail(f"scratch install failed for {dependency_dir}: {' '.join(command)} "
                 f"exited {installed.returncode}\n{tail}")
    return "installed"


def _source_repo_is_hrse(repo_root: Path) -> bool:
    """Whether repo_root's own git remote is vitalharmony/hrse -- independent
    of --repo, which names the GitHub issue's repo, not the repo the
    attested commit actually lives in. a private-repo incident wrongly conflated the
    two: a harmonic-forge issue whose handoff targets HRSE2 code (e.g.
    harmonic-forge#152, fixing HRSE2's scripts/gate_codex_tool.py) has
    --repo=vitalharmony/harmonic-forge while the sha/branch being verified
    are hrse's -- gating the symlink loop on --repo silently skipped it for
    exactly that case, breaking the frontend lint/test/build check with a
    misleading "eslint: command not found" instead of a clear signal."""
    remote = run("git", "remote", "get-url", "origin", cwd=repo_root)
    if remote.returncode != 0:
        return False
    normalized = remote.stdout.strip().rstrip("/").removesuffix(".git")
    # Boundary-aware: matches both HTTPS ("https://github.com/vitalharmony/hrse")
    # and SSH scp-like ("git@github.com:vitalharmony/hrse") remote forms,
    # requiring the GitHub host boundary immediately before "vitalharmony/hrse"
    # so a nested path can't false-positive via a matching suffix.
    return bool(re.search(r"github\.com[:/]vitalharmony/hrse$", normalized))


def _is_ref_lock_collision(stderr: str) -> bool:
    """harmonic-forge#905: git's wording when another process holds a ref lock."""
    text = stderr or ""
    return "cannot lock ref" in text or ".lock': File exists" in text


def refresh_main() -> str:
    """Fetch `origin/main` and return its SHA. Fails closed (a private-repo incident).

    **The race this closes.** `static_checks` below has always asserted that
    the attested SHA is based on current `origin/main` — but it read the LOCAL
    remote-tracking ref, which is only as fresh as whoever last fetched. So a
    merge landing between Lane 2's rebase and Lane 1's `ready-for-l3` was
    invisible: the check passed against a stale ref and authorized a gate on a
    base that was already behind. `l1_post.py` performed no fetch at all
    before this (verified: zero occurrences).

    Fetching immediately before the ancestry test is what makes the gap "no
    more than one atomic check" — the issue's own acceptance criterion. It
    cannot stop `main` moving; it makes a stale base *detected* rather than
    silently accepted, which is the half a tool can actually own.

    **Fails rather than degrading.** A fetch that cannot run leaves currency
    unestablished, and this function exists precisely to stop an
    unestablished base being treated as a verified one. That is the same
    posture every other check in this module takes.
    """
    # harmonic-forge#905 preclose F2: another session's wrapper fetch can hold
    # the same ref lock for a moment. A ref-lock collision is transient, so it
    # is retried; any other fetch failure still fails closed at once.
    fetched = run("git", "fetch", "origin", "main")
    for delay in (0.5, 1.0, 2.0, 4.0):
        if not fetched.returncode or not _is_ref_lock_collision(fetched.stderr):
            break
        time.sleep(delay)
        fetched = run("git", "fetch", "origin", "main")
    if fetched.returncode:
        fail(
            "cannot fetch origin/main, so the attested SHA's base cannot be "
            "confirmed current: " + (fetched.stderr.strip() or "git fetch failed")
        )
    resolved = run("git", "rev-parse", "FETCH_HEAD")
    if resolved.returncode:
        fail("cannot resolve FETCH_HEAD after fetching origin/main")
    return resolved.stdout.strip()


def cheap_static_checks(sha: str, branch: str) -> None:
    """The seconds-long half of `static_checks` (branch SHA, current-main
    ancestry, Render-Pending). `--dry-run` runs it; only `mise run check` is
    skipped there (harmonic-forge#1115 pass 1)."""
    branch_sha = resolve_sha(branch)
    if branch_sha != sha:
        fail(f"branch {branch!r} no longer resolves to the attested SHA")
    # a private-repo incident: fetched HERE, immediately before the ancestry test, so the
    # two are one action. Any merge landing after this point is R-0209's
    # carry-forward case, not this check's.
    main_sha = refresh_main()
    if run("git", "merge-base", "--is-ancestor", main_sha, sha).returncode:
        fail(
            f"attested SHA is not based on current origin/main ({main_sha[:12]}) "
            f"-- main moved since {branch!r} was rebased. Lane 1 rebases it "
            f"itself, conflicts included (R-0390): run\n  {rebase_check_command(branch)}\n"
            f"then the same command without --check, and post ready-for-l3 on "
            f"the `new=` SHA in the same action, so this cannot drift again."
        )
    # harmonic-forge#1066: a head still marked Render-Pending carries main's stale
    # baselines. Head only (`-1`); the raw message goes through gate_ci's one
    # recognizer, never `%(trailers)`, so both readers agree. Fails closed.
    # The raw commit object, not `git log` output: log re-encodes the message
    # per i18n.logOutputEncoding, cat-file does not (cross-family F1066). The
    # message is everything after the header's first blank line.
    message = run("git", "cat-file", "commit", sha)
    if message.returncode:
        fail(f"cannot read {sha[:12]}'s commit message to check "
             f"{gate_ci.RENDER_PENDING}: {message.stderr.strip()[:120]}")
    _header, _sep, raw_message = message.stdout.partition("\n\n")
    try:
        pending = gate_ci.render_pending_from_message(raw_message)
    except gate_ci.RenderPendingUnreadable as exc:
        fail(f"cannot check {sha[:12]} for {gate_ci.RENDER_PENDING}: {exc}")
    if pending:
        fail(gate_ci.render_pending_refusal(sha, pending))


def _ci_reader(source_repo: str):
    """The S0 reader every l1_post CI read goes through (harmonic-forge#894 C3).
    An overlay-only source repo refuses by name (harmonic-forge#1579 ruling D13)."""
    try:
        return gate_ci.s0_reader(source_repo)
    except ManifestError as exc:  # gate_ci raises only OverlayOnlyRefusal here
        fail(str(exc))


#: harmonic-forge#894 step 6: one real ready-for-l3 post in this many runs the
#: full check whatever CI says, so the local path's blind spots stay measured.
AUDIT_RATE = 10


def _audit_sampled() -> bool:
    import secrets
    return secrets.randbelow(AUDIT_RATE) == 0


#: harmonic-forge#894 post-verdict finding 1: `verify` still running beside a
#: visible red job. Not a gate_ci state: `_refuse_if_ci_red` returns it only to
#: `_check_path`, which runs the full check for it.
PENDING_WITH_RED = "pending-with-red"


def _check_path(ci_state: str | None, *, real_post: bool) -> tuple[str, bool]:
    """`(path, audit_sampled)` for a ready-for-l3 (harmonic-forge#894 step 3).

    `green` or `pending` CI takes the local path (`local-check` if declared,
    else none); anything else -- `absent`, `unknown`, or a CI read that failed
    open -- takes the full check. `red` never reaches here (it refuses). The
    audit sample is drawn on the real post only (C1)."""
    if ci_state not in ("green", "pending"):
        return "full", False
    if real_post and _audit_sampled():
        return "full", True
    return "local", False


_LOCAL_CHECK_TASK = re.compile(r'^\[tasks\.(?:local-check|"local-check")\]\s*$', re.M)


def _declares_local_check(sha: str) -> bool:
    """Does the attested SHA's own mise.toml declare a `local-check` task?
    Read from the commit, never the working tree (harmonic-forge#894)."""
    shown = run("git", "show", f"{sha}:mise.toml")
    return shown.returncode == 0 and bool(_LOCAL_CHECK_TASK.search(shown.stdout or ""))


def _receipt_matches(repo_root: Path, sha: str,
                     sources: tuple[str, ...] = (check_receipt.L1_POST_SOURCE,)) -> str | None:
    """The matching receipt's source, only for a receipt l1_post's own scratch
    check wrote for this repo, SHA and current forge HEAD (harmonic-forge#1134
    AC2). `sources` is the labels this path may reuse (harmonic-forge#894 C1):
    the full path reuses `l1-post-scratch` only; the local path also
    `l1-post-scratch-local`. Never `check`, `local-check` or `check-full`."""
    origin = run("git", "remote", "get-url", "origin", cwd=repo_root)
    slug = check_receipt.repo_slug(origin.stdout) if origin.returncode == 0 else None
    if slug is None:
        return False
    data = check_receipt.lookup(slug, sha)
    forge = check_receipt.forge_sha()
    if (data and forge and data.get("repo") == slug and data.get("sha") == sha
            and data.get("forge_sha") == forge and data.get("source") in sources):
        return str(data.get("source"))
    return None


#: Where a failed check's step logs are kept: the scratch worktree is removed.
FAILED_CHECK_LOGS = Path.home() / ".cache" / "harmonic-forge" / "l1-post-failed-checks"


def _keep_gate_logs(scratch: Path, sha: str) -> str | None:
    """Copy the failed check's `logs/gate-steps` out before the worktree goes."""
    src = scratch / "logs" / "gate-steps"
    if not src.is_dir():
        return None
    try:
        FAILED_CHECK_LOGS.mkdir(parents=True, exist_ok=True)
        # A unique directory: two failures of one SHA never share a destination.
        dest = tempfile.mkdtemp(prefix=f"{sha[:12]}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-",
                                dir=FAILED_CHECK_LOGS)
        shutil.copytree(src, dest, dirs_exist_ok=True)
    except OSError as exc:
        print(f"[l1-post] WARNING: failed check's step logs not kept ({exc})", file=sys.stderr)
        return None
    return dest


#: The dry run's CI read, handed from its CI step to its check step (#894 C1).
_DRY_RUN_CI: dict[str, str | None] = {}


def _dry_run_check(sha: str, branch: str) -> None:
    # harmonic-forge#894 C1: the same CI decision the real post makes, from the
    # dry run's own read; the real post re-reads and re-decides.
    path, _ = _check_path(_DRY_RUN_CI.get(sha), real_post=False)
    print(f"[l1-post] dry run: CI reads {_DRY_RUN_CI.get(sha)}; the {path} check path runs")
    if path == "local":
        _checks, _timing, check = static_checks(sha, branch, dry_run=True, mode="local")
    else:
        _checks, _timing, check = static_checks(sha, branch, dry_run=True)
    if check["result"] == "fail":
        logs = check.get("logs")
        task = "local-check" if check.get("mode") == "local-check" else "check"
        fail(f"dry run: mise run {task} failed" + (f"; step logs kept at {logs}" if logs else "")
             + "\n" + check.get("output", "")[-4000:])


def static_checks(sha: str, branch: str, dry_run: bool = False,
                  mode: str = "full") -> tuple[list[str], tuple[str, str] | None, dict]:
    """Returns (check names, (local_check_started_at, local_check_finished_at),
    check) -- the second element brackets the `mise run check` call below in
    UTC ISO-8601, for harmonic-forge#745 AC1's local-pre-flight timing.

    harmonic-forge#892: a failed `mise run check` no longer fails here. It
    returns at once with `check = {"result": "fail", "output": ...}` so the
    caller can record the attempt (with a CI snapshot taken after the check)
    before refusing with the same message as before. The dirty-worktree check
    is skipped on that path, as the old `fail()` never reached it either, so a
    failed check that also wrote files keeps its own output. A passing check
    returns `{"result": "pass"}`. Every other refusal in here is unchanged.

    harmonic-forge#894 step 3: `mode="local"` runs the SHA's `local-check` task
    in the scratch worktree (recorded `l1-post-scratch-local`), or no check at
    all when the SHA declares none. `check["mode"]` names what ran or was
    reused: `full`, `local-check` or `none`."""
    cheap_static_checks(sha, branch)
    local = mode == "local"
    repo_root_result = run("git", "rev-parse", "--show-toplevel")
    if repo_root_result.returncode:
        fail("cannot resolve the source worktree root")
    repo_root = Path(repo_root_result.stdout.strip())
    # harmonic-forge#1134: a passing check this tool's own scratch run recorded
    # for this exact SHA and forge HEAD is reused, never a lane worktree's.
    # No timing and a distinct result: no check ran in this attempt, and only
    # the checks that did run are listed (no scratch worktree, so no clean-worktree).
    sources = ((check_receipt.L1_POST_SOURCE, check_receipt.L1_POST_LOCAL_SOURCE) if local
               else (check_receipt.L1_POST_SOURCE,))
    if (found := _receipt_matches(repo_root, sha, sources)):
        print(f"[l1-post] dry run: check receipt found for {sha[:12]}; the real post reuses it"
              if dry_run else f"[l1-post] check receipt found for {sha[:12]}; reusing it")
        if found == check_receipt.L1_POST_SOURCE:
            return (["mise-check:receipt", "origin-main-ancestor", "branch-sha-match"],
                    None, {"result": "reused"})
        return (["local-check:receipt", "origin-main-ancestor", "branch-sha-match"],
                None, {"result": "reused", "mode": "local-check"})
    if local and not _declares_local_check(sha):
        print(f"[l1-post] CI is green or pending and {sha[:12]} declares no local-check task; "
              "no local check runs")
        return (["local-check:none", "origin-main-ancestor", "branch-sha-match"],
                None, {"result": "skipped", "mode": "none"})
    if (why := check_receipt.forge_unusable_reason()):  # harmonic-forge#1538: never silent
        print(f"[l1-post] receipt will not be reusable: {why}")
    # harmonic-forge#949: the scratch copy and its install live under the
    # disk-backed, locked, reaped root, never the /tmp tmpfs.
    holder_cm = _scratch.scratch_dir(f"l1-post {branch}@{sha[:8]}", prefix="l1-post-")
    try:
        holder = holder_cm.__enter__()
    except _scratch.ScratchError as error:
        fail(str(error))
    scratch = holder / "wt"
    try:
        added = run("git", "worktree", "add", "--detach", str(scratch), sha)
        if added.returncode:
            fail("cannot create detached check worktree: " + added.stderr.strip())
        if resolve_sha("HEAD", cwd=scratch) != sha:
            fail("check worktree HEAD changed before validation")
        if _source_repo_is_hrse(repo_root):
            for dependency_dir in HRSE_DEPENDENCY_DIRS:
                _provision_scratch_dependency(repo_root, scratch, dependency_dir)
            _announce_scratch_frontend_env(repo_root, scratch)
        # a private-repo incident: `git worktree add --detach` never provisions `.claude/`
        # (an untracked, locally-linked directory in every repo this tool
        # runs against) -- a repo whose own `mise run check` self-verifies
        # that linkage (harmonic-forge does; HRSE2 as a consumer does not)
        # then fails unconditionally in this scratch worktree, regardless of
        # the actual code change being attested. Best-effort: some repos may
        # not declare this task at all, and a failure here must not become a
        # NEW way for this function to wrongly refuse a genuinely good SHA --
        # `mise run check` immediately below remains the actual gate either way.
        run("mise", "run", "hooks-install", cwd=scratch)
        # `hooks-install` deliberately refuses to touch a skill symlink that
        # already points somewhere outside its own platform skills dir
        # (correct for a real checkout, where that means a deliberate local
        # override) -- but in a freshly created scratch worktree there is no
        # such override, only a stale link inherited from wherever `git
        # worktree add` happened to leave it. Force-relink any skill symlink
        # still pointing outside `scratch` after the best-effort install above.
        skills_dir = scratch / ".claude" / "skills"
        if skills_dir.is_dir():
            for link in skills_dir.iterdir():
                if not link.is_symlink():
                    continue
                target = link.resolve()
                if scratch not in target.parents and target != scratch:
                    real = scratch / "skills" / link.name
                    if real.exists():
                        link.unlink()
                        link.symlink_to(real, target_is_directory=True)
        _, check_env = _private_check_tmp(holder)
        check_env[check_receipt.SOURCE_ENV] = check_receipt.L1_POST_SOURCE
        check_env[check_receipt.FORGE_SHA_ENV] = check_receipt.forge_sha() or ""
        # harmonic-forge#745 AC1: bracket the local pre-flight in UTC, not
        # wall-clock local time -- the reporter compares this against GitHub
        # API timestamps, which are always UTC.
        local_check_started_at = datetime.now(UTC).isoformat()
        if local:
            checked = run("mise", "run", "local-check", cwd=scratch, env=check_env)
        else:
            checked = run("mise", "run", "check", cwd=scratch, env=check_env)
        local_check_finished_at = datetime.now(UTC).isoformat()
        if checked.returncode:
            return ([], (local_check_started_at, local_check_finished_at),
                    {"result": "fail", "output": checked.stdout + checked.stderr,
                     "logs": _keep_gate_logs(scratch, sha),
                     **({"mode": "local-check"} if local else {})})
        clean = run("git", "status", "--porcelain", cwd=scratch)
        if clean.returncode or clean.stdout.strip():
            fail("verification left the detached worktree dirty")
    finally:
        run("git", "worktree", "remove", "--force", str(scratch))
        holder_cm.__exit__(None, None, None)
        run("git", "worktree", "prune")
    return (["local-check" if local else "mise-check", "origin-main-ancestor",
             "branch-sha-match", "clean-worktree"],
            (local_check_started_at, local_check_finished_at),
            {"result": "pass", **({"mode": "local-check"} if local else {})})


def comment_body(repo: str, issue: int, body: str) -> tuple[str, int]:
    # harmonic-forge#220: REST migration off GraphQL-backed `gh issue
    # comment`. REST's `.html_url` on the created comment resource is
    # confirmed live to match the same `https://github.com/{repo}/issues/
    # {issue}#issuecomment-{id}` shape `validate_comment_target` already
    # parses -- no downstream change needed beyond the fetch itself.
    with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8", delete=False) as handle:
        handle.write(body)
        filename = handle.name
    try:
        post_result.sending(body)
        posted = run("gh", "api", f"repos/{repo}/issues/{issue}/comments",
                     "-F", f"body=@{filename}", "--jq", gh_copy.COMMENT_JQ)
    finally:
        Path(filename).unlink(missing_ok=True)
    url = gh_copy.posted(repo, issue, posted.stdout)  # after a failure too: it may have landed
    if posted.returncode:
        fail("GitHub comment failed: " + posted.stderr.strip())
    comment_id = validate_comment_target(url, repo, issue)
    fetched = run("gh", "api", f"repos/{repo}/issues/comments/{comment_id}", "--jq", ".body")
    if fetched.returncode or fetched.stdout.rstrip("\n") != body.rstrip("\n"):
        fail("posted comment did not match the attested body")
    return url, comment_id


def _ms_between(started: str, finished: str) -> int | None:
    try:
        delta = datetime.fromisoformat(finished) - datetime.fromisoformat(started)
    except (TypeError, ValueError):
        return None
    return int(delta.total_seconds() * 1000)


def _emit_attempt(repo: str, issue: int, sha: str, outcome: str, attempt: dict) -> None:
    """harmonic-forge#892: one `ready-for-l3.attempt` event. Counts and labels
    only. Any failure, raised or returned as `rejected`, goes to stderr and
    never changes this script's outcome."""
    try:
        telemetry = str(Path(__file__).resolve().parent.parent / "telemetry")
        if telemetry not in sys.path:
            sys.path.insert(0, telemetry)
        import archive
        import emit as telemetry_emit
        origin = archive.origin_for_repo(repo)
        result_state = attempt.get("local_check_result", "not-run")
        ci_state = attempt.get("ci_state", "not-taken")
        event = {
            "ts": datetime.now(UTC).isoformat(), "source": "manual", "repo": repo,
            "issue": issue, "sha": sha, "account": origin.account, "org": origin.org,
            "actor": "lane1", "event_type": "ready-for-l3.attempt", "subject_kind": "ready-for-l3",
            "subject_id": f"{repo}#{issue}@{sha[:12]}", "provenance": "manual",
            "attrs": {
                "outcome": outcome, "local_check_ms": attempt.get("local_check_ms"),
                "local_check_result": result_state, "ci_state": ci_state,
                "ci_green_local_red": ci_state == "green" and result_state == "fail",
                "check_path": attempt.get("check_path", "full"),
                "audit_sampled": bool(attempt.get("audit_sampled")),
            },
        }
        counts = telemetry_emit.emit([event])
        if counts.get("rejected"):
            print(f"[l1-post] ready-for-l3 telemetry rejected: {counts['rejected']}", file=sys.stderr)
    except KeyboardInterrupt:
        raise
    except BaseException as exc:  # telemetry never changes the outcome
        # BaseException, not Exception: a SystemExit raised inside the telemetry
        # path must not replace the error l1_post is already propagating
        # (post-verdict cross-family finding).
        print(f"[l1-post] ready-for-l3 telemetry not written: {type(exc).__name__}: {exc}",
              file=sys.stderr)


def _refuse_if_ci_red(repo: str, issue: int, sha: str, attempt: dict | None, *,
                      note_unconcluded: bool = False) -> str | None:
    """harmonic-forge#1016: read the attested SHA's required `verify`
    conclusion once, before the full local check. `red` refuses and records
    one `refused-ci` attempt; every other state proceeds unchanged, and
    nothing waits or polls. Fails open: no source repo, or any error reading
    CI, returns without refusing (as the refused-check snapshot does).

    harmonic-forge#1301: `note_unconcluded` (the dry run's call only) prints
    one stderr line when `verify` is `pending` or `absent`, so a clean dry run
    no longer reads as a prediction about CI it never made. The real post
    keeps the default and is unchanged.

    harmonic-forge#894 step 3: returns the state read (None when the read
    failed open), which decides the check path; the read goes through S0."""
    try:
        source_repo = _cwd_repo_from_git(None)
        if not source_repo:
            return None
        visible_bad: list[str] = []
        state, detail = gate_ci.ci_conclusion(source_repo, sha, required={"verify"},
                                              reader=_ci_reader(source_repo),
                                              visible_bad_out=visible_bad)
    except Exception:  # fail open
        return None
    if state == "pending" and visible_bad:
        # harmonic-forge#894 post-verdict finding 1: a red job beside a running
        # `verify` sends this post to the full check. The label is local to the
        # check-path decision; no gate reader ever sees it.
        state = PENDING_WITH_RED
    if note_unconcluded and state in ("pending", PENDING_WITH_RED, "absent"):
        print(f"[l1-post] dry run: CI on {sha[:12]} has not concluded ({state}: {detail}); "
              "the real post re-reads CI, refuses if it is red, and re-decides its check path",
              file=sys.stderr)
        return state
    if state != "red":
        return state
    if attempt is not None:
        # Set before emitting so post_kind's catch-all does not record a
        # second `refused-other` event.
        attempt["ci_state"] = "red"
        attempt["emitted"] = True
        _emit_attempt(repo, issue, sha, "refused-ci", attempt)
    fail(f"CI on {sha[:12]} is red ({detail}); fix or re-run CI before posting "
         "— the full local check was not started")


#: The check name `require_open_pr` returns when it applied the no-PR override.
ACK_APPLIED_CHECK = "pr-open (acknowledged override)"


def _applied_ack(pr_check_names: list[str] | None, ack_no_pr_required: str | None,
                 branch: str) -> str | None:
    """harmonic-forge#894 PATCH A2: the acknowledgment only when
    `require_open_pr` applied it (no open PR existed). An ack passed while a
    PR is open refuses rather than being ignored, and an unread PR state
    (None) never yields an applied ack."""
    if ack_no_pr_required is None:
        return None
    if pr_check_names is not None and ACK_APPLIED_CHECK in pr_check_names:
        return ack_no_pr_required
    if pr_check_names is not None and "pr-open" in pr_check_names:
        fail(f"--ack-no-pr-required given but an open PR exists for {branch}; drop the "
             "acknowledgment: a pre-merge AE on a PR SHA needs green CI (harmonic-forge#894)")
    return None


def _ae_ci_gate(repo: str, issue: int, sha: str, ack_no_pr_required: str | None, prod_run=None) -> str:
    """harmonic-forge#894 step 4: a pre-merge AE posts only on green CI; returns the footer's
    check name. `pending` waits (`WAIT_EXIT`); any other non-green read, an unresolvable repo,
    an unreadable required set or a reader exception refuses. Two releases: the no-PR ack
    (`gate_ci.no_pr_ack_release`, only when `require_open_pr` applied it, #894 A1/A2), or else a
    ci-outage grant on a pending or absent read beside its check-full receipt, never --prod-run (#1565)."""
    source_repo = _cwd_repo_from_git(None)
    if not source_repo:
        fail(f"cannot resolve the source repo, so CI on {sha[:12]} cannot be read; "
             "a pre-merge AE needs green CI (harmonic-forge#894)")
    try:
        reader = _ci_reader(source_repo)
        required = gate_ci.required_checks(source_repo, bare_404_ok=True)
        if required is None:
            state, detail = "unknown", f"cannot read {source_repo}'s required checks"
        else:
            state, detail = gate_ci.authorizing_conclusion(source_repo, sha, required, reader=reader)
            # harmonic-forge#894 PATCH A1: the one no-PR rule check_gate_result
            # uses (eligible state, main's tip, no open PR containing the SHA).
            if state != "green" and ack_no_pr_required is not None and gate_ci.no_pr_ack_release(
                    source_repo, sha, required, state, reader=reader):
                return "ci-no-pr-acknowledged"
    except Exception as exc:  # fail closed
        state, detail = "unknown", f"the CI read raised {type(exc).__name__}: {exc}"
    if state == "green":
        return "ci-green"
    if ack_no_pr_required is None and (name := ci_outage.ae_release(repo, issue, source_repo, sha, state, prod_run, fail)):
        return name
    if state == "pending":
        print(f"[l1-post] WAIT: CI is {state} on {sha[:12]} ({detail}); re-post when it finishes",
              file=sys.stderr)
        raise SystemExit(_carry_forward.WAIT_EXIT)
    # The ack hint names only what gate_ci._no_pr_state_eligible can release: a red
    # run is never released, so a red read is told to fix or re-run CI and nothing else.
    hint = ("" if state == "red" else
            "; a SHA that is main's tip with no open PR, whose CI is absent or whose "
            "required checks were all skipped, takes `--ack-no-pr-required <reason>`")
    fail(f"CI is {state} on {sha[:12]} ({detail}); a pre-merge AE needs green CI "
         f"(harmonic-forge#894). Fix or re-run CI and re-post{hint}")


def _refuse_script_contract(script: str, sha: str) -> None:
    """harmonic-forge#1026: read the named script at the attested SHA and refuse
    the AE, before anything posts, when it breaks the production runner's
    contract. An unreadable source refuses; it never passes."""
    shown = run("git", "show", f"{sha}:{script}")
    if shown.returncode != 0:
        fail(f"--prod-run: cannot read {script} at {sha[:8]}: {shown.stderr.strip()}")
    violations = _prod_run.script_contract_violations(shown.stdout)
    if violations:
        fail(f"--prod-run: {script} at {sha[:8]} breaks the production runner's contract: "
             f"{'; '.join(violations)}. Read the graph through "
             "`_migration_env.ensure_env()` and accept only `--apply`, as "
             "`scripts/1-2396-reembed-unknown-persons.py` does.")


def _record_attrib(repo: str, issue: int, kind: str, lane: str, comment_url=None) -> None:
    """harmonic-forge#1188 AC8: a sidecar line for the session that posted,
    after the post succeeded, carrying the comment's URL as the audit's
    evidence (AC10). Never fails the post."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "telemetry"))
        import attrib
        attrib.append(os.environ.get("CLAUDE_CODE_SESSION_ID"), f"{repo}#{issue}", lane, None,
                      f"post:{kind}", comment_url=comment_url)
    except BaseException:
        pass


def post_kind(
    repo: str, issue: int, kind: str, body: str, sha: str, branch: str, **kwargs,
) -> tuple[str, int]:
    """Run world_checks, build the footer, post, and write the receipt for
    ONE already-validated claim (see `_post_kind`).

    harmonic-forge#892: a `ready-for-l3` that reaches here is recorded as one
    telemetry event, posted or refused. A refusal the attempt has not already
    recorded (anything but the failed local check) is recorded here as
    `refused-other` before it propagates. `KeyboardInterrupt` is deliberately
    not caught: an operator abort is not a refusal. No other kind ever emits."""
    if kind != "ready-for-l3":
        posted = _post_kind(repo, issue, kind, body, sha, branch, attempt=None, **kwargs)
        _record_attrib(repo, issue, kind, "1", posted[0])
        return posted
    attempt = {"emitted": False, "local_check_result": "not-run", "local_check_ms": None,
               "ci_state": "not-taken"}
    try:
        posted = _post_kind(repo, issue, kind, body, sha, branch, attempt=attempt, **kwargs)
        _record_attrib(repo, issue, kind, "1", posted[0])
        return posted
    except KeyboardInterrupt:
        raise  # an operator abort is not a refusal, and records nothing
    except BaseException:  # re-raised below, so no outcome changes
        # SystemExit (every `fail()`) and any other error, such as an OSError
        # from the receipt write after the comment landed (sticky-wicket PATCH).
        if not attempt["emitted"]:
            attempt["emitted"] = True
            # A failure after the comment landed (the receipt write, say) is
            # still a post, not a refusal (F892 preclose finding).
            outcome = "posted" if attempt.get("posted") else "refused-other"
            _emit_attempt(repo, issue, sha, outcome, attempt)
        raise


#: harmonic-forge#1426 pass 1: set by validate_correction_amendment when the
#: gate applied to this post, so the receipt is consumed only then.
_CORRECTION_GATED: dict[tuple[str, int], bool] = {}


def validate_correction_amendment(repo: str, issue: int, labels: set[str],
                                  declared: str | None) -> None:
    """harmonic-forge#1426: a correction rework is a Lane 1 change to a handed-off
    design. On a tooling-exception issue with a posted handoff it declares design
    or wording, and a design one needs a fresh pitch verdict (rebase and relay
    reworks are never gated)."""
    _CORRECTION_GATED[(repo, issue)] = False
    if pitch_receipt.LABEL not in labels:
        return
    comments = check_lane3_ready_fetch_comments(repo, issue)
    reason = pitch_receipt.amendment_refusal(repo, issue, labels, comments, declared)
    if reason is not None:
        fail(reason)
    _CORRECTION_GATED[(repo, issue)] = pitch_receipt.amendment_gate_applies(labels, comments)


def check_lane3_ready_fetch_comments(repo: str, issue: int) -> list[dict]:
    result = run("gh", "api", f"repos/{repo}/issues/{issue}/comments", "--paginate")
    if result.returncode:
        fail(f"cannot fetch comments for {repo}#{issue}: {result.stderr.strip()}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        fail(f"unexpected response fetching comments for {repo}#{issue}")


def _post_kind(
    repo: str, issue: int, kind: str, body: str, sha: str, branch: str,
    *, ack_overlap: str | None = None, is_handoff_extra_checks: bool = False,
    plan_first: bool | None = None, ack_no_pr_required: str | None = None,
    grant_on_main: bool = False, merged_readonly: bool = False,
    prod_run: dict | None = None, attempt: dict | None = None,
    milestone_ack: str | None = None, carry_forward: tuple[str, int] | None = None,
    labels=None, rework_kind: str | None = None, amendment: str | None = None,
    retest_gate: int | None = None,
) -> tuple[str, int]:
    """Run world_checks, build the footer, post, and write the receipt for
    ONE already-validated claim. Shared by the single-kind path and
    harmonic-forge#381's `ae-and-sweep` (each of its two posts calls this
    once) so the two paths cannot silently diverge in what gets checked or
    recorded."""
    local_check_timing: tuple[str, str] | None = None
    if kind == "ready-for-l3":
        # hrse#2218: name any orphaned test graph before the long check, so the operator sees a
        # killed run's leak at this lane's finish line. Report only; it cannot change the post.
        orphan_report.report()
        # harmonic-forge#905: the same read-only world checks, once as a
        # fail-fast pre-flight, so an overlap or a moved branch refuses in
        # seconds instead of after a full `mise run check`. The call below,
        # immediately before publication, still gates: state can change
        # during the suite. `ack_overlap` must be passed here too, or every
        # acknowledged overlap would refuse at the pre-flight. It is preceded by
        # the same fetch static_checks makes, so it never reads a stale
        # origin/main (an unfetched ref hides an already-merged sibling).
        refresh_main()  # preclose F1: the pre-flight must read a fresh origin/main
        world_checks(repo, issue, sha, branch, ack_overlap=ack_overlap)
        # harmonic-forge#1016: a SHA whose CI is already red refuses here, in
        # seconds, before the ~8 minute `mise run check` below.
        ci_read = _refuse_if_ci_red(repo, issue, sha, attempt)
        # harmonic-forge#894 step 3: green or pending CI runs local-check (or
        # nothing when undeclared); absent or unreadable runs the full check.
        check_path, audit = _check_path(ci_read, real_post=True)
        if check_path == "local":
            checks, local_check_timing, check = static_checks(sha, branch, mode="local")
        else:
            checks, local_check_timing, check = static_checks(sha, branch)
        local_check_mode = check.get("mode", "full")
        if attempt is not None:
            attempt["check_path"] = check_path
            attempt["audit_sampled"] = audit
            attempt["local_check_result"] = check["result"]
            attempt["local_check_ms"] = _ms_between(*local_check_timing) if local_check_timing else None
        if check["result"] == "fail":
            if attempt is not None:
                # The snapshot is taken AFTER the check, from the repo the PR
                # lives in, exactly as `pr_issue_marker()` resolves it.
                try:
                    source_repo = _cwd_repo_from_git(None)
                    ci_state = (gate_ci.ci_conclusion(source_repo, sha, required={"verify"},
                                                      reader=_ci_reader(source_repo))[0]
                                if source_repo else "unknown")
                except Exception:
                    ci_state = "unknown"
                attempt["ci_state"] = ci_state
                attempt["emitted"] = True
                _emit_attempt(repo, issue, sha, "refused-check", attempt)
            fail("static verification failed:\n" + check.get("output", ""))
    else:
        checks = ["body-validation"]
    if is_handoff_extra_checks:
        checks.append("tier-set")
    acknowledged_overlaps: list[tuple[str, list[str]]] = []
    world_check_names, overlap_warnings = world_checks(repo, issue, sha, branch, ack_overlap=ack_overlap,
                                                       acknowledged_out=acknowledged_overlaps)
    checks += world_check_names
    # a private-repo incident: only the two kinds Lane 3 actually gates against CI need a
    # PR to exist first -- `handoff`/`rework` precede any gate, and `sweep`
    # (standalone) always follows an `ae` on the same SHA that already
    # required one.
    pr_warnings: list[str] = []
    pr_opened: list[str] = []
    if kind == "ae" and grant_on_main:
        # harmonic-forge#858: a grant AE for a production step after the squash
        # merge runs at a commit already on origin/main, where CI runs on push;
        # validate_grant_ae has already shown it tree-identical to the gated SHA.
        checks.append("merged-to-main")
    elif kind == "ae" and merged_readonly:
        # harmonic-forge#1494: a read-only case deferred to merged main;
        # merged_readonly_refusal has shown a Tier R spec and the SHA on origin/main.
        checks.append("merged-to-main (read-only)")
    elif kind in ("ready-for-l3", "ae"):
        pr_check_names, pr_warnings, pr_opened = require_open_pr(
            repo, branch, ack_no_pr_required=ack_no_pr_required,
            open_missing=(kind == "ready-for-l3"), issue=issue, sha=sha)
        checks += pr_check_names
        if kind == "ae":  # harmonic-forge#894 step 4: the pre-merge AE needs green CI
            checks.append(_ae_ci_gate(repo, issue, sha,
                                      _applied_ack(pr_check_names, ack_no_pr_required, branch), prod_run))
    # Two distinct override classes, two distinct headings -- a reader
    # auditing the thread for one kind of waiver must not find the other's
    # warning filed under a heading that names something that never
    # happened (preclose finding, a private-repo incident: a no-PR override rendered
    # under "Sibling-overlap override" asserted an overlap that was never
    # acknowledged, or even present).
    if overlap_warnings:
        body = body.rstrip("\n") + "\n\n### Sibling-overlap override (operator-acknowledged)\n" + "\n".join(overlap_warnings) + "\n"
    if pr_warnings:
        body = body.rstrip("\n") + "\n\n### No-open-PR override (operator-acknowledged)\n" + "\n".join(pr_warnings) + "\n"
    if milestone_ack:
        # harmonic-forge#1033: before the digest, so the digest covers it.
        body = (body.rstrip("\n") + "\n\n### Milestone override (operator-acknowledged)\n"
                f"- R-0404 milestone ack: {milestone_ack}\n")
    if pr_opened:
        # harmonic-forge#942: its own heading -- this PR was opened by the
        # transport, not waived by the operator.
        body = body.rstrip("\n") + "\n\n### PR opened by l1-post\n" + "\n".join(pr_opened) + "\n"
    if kind == "ready-for-l3":
        marker = pr_issue_marker(repo, issue, branch, sha, local_check=local_check_timing,
                                 snapshot_out=attempt, local_check_mode=local_check_mode,
                                 audit_sampled=audit)
        body = body.rstrip("\n") + "\n\n" + marker + "\n"
    snapshot_route = None
    if kind == "handoff":
        # harmonic-forge#1231: before the digest, so the digest covers the line.
        # Fail open: the evaluator's error becomes an `unavailable` line.
        # harmonic-forge#1242: the labels `main` already read once (#1192 AC7).
        snapshot_line, snapshot_route = _route_snapshot.snapshot(body, repo, labels or ())
        body = body.rstrip("\n") + "\n\n" + snapshot_line + "\n"
    body = ci_outage.substitute_line(body, sha, checks)  # harmonic-forge#1565: under the digest
    # a private-repo incident: hash the rstripped body, not the raw one -- `comment_body()`
    # below posts `body.rstrip("\n") + footer`, so hashing `body` unstripped
    # recorded a digest that didn't correspond to what was actually posted
    # whenever the source had a different trailing-newline count than
    # exactly one. A verifier re-fetching the comment, stripping the footer,
    # and re-hashing could never reconstruct the original digest correctly --
    # a false tamper-mismatch on a sweep/AE that was never edited. Verified
    # live against a real posted comment before this fix; see a private-repo incident.
    # harmonic-forge#878 sticky-wicket PATCH (C1c): an AE's production-run
    # declaration lives in the footer, so the digest must cover it too, or a
    # PATCHed footer authorizes a different action with the digest intact.
    prod_run_token = None
    if prod_run is not None:
        if kind != "ae":
            fail(f"--prod-run is an AE declaration; it cannot ride a {kind}")
        prod_run_token = _prod_run.footer_field(issue, sha, prod_run)
    digest = hashlib.sha256(_prod_run.covered_text(body, prod_run_token).encode()).hexdigest()
    # a private-repo incident: a handoff DECLARES whether it is Plan-First rather than
    # leaving it to be inferred from prose downstream. `lane_state.py` used to
    # decide with a whole-body `re.compile(r"Plan-First")` search, which
    # matched a private-repo incident's handoff -- a handoff whose own sentence was "this
    # does not need Plan-First. Implement directly."
    #
    # The deeper reason a body search can never be right: R-0244 has THREE
    # triggers and only the first is in the text. Trigger 2 is a fact about
    # the OPERATION (does it mutate git state or live data), trigger 3 lives
    # in operator chat. Both are knowable to the author at post time and to
    # nobody afterwards, so the derivation has to happen here.
    plan_first_field = ""
    if kind == "handoff":
        plan_first_field = f" plan-first={'true' if plan_first else 'false'};"
    # harmonic-forge#878: the one production action this AE authorizes, as a
    # footer field -- the reserved namespace no body may contain, so only this
    # script can mint it (`_prod_run.declared` reads it back from here alone).
    prod_run_field = f" {prod_run_token};" if prod_run_token else ""
    # harmonic-forge#1036: after `sha=`, so every `\bsha=` reader still finds
    # the carried-to SHA first. `_carry_forward.py check` re-validates these.
    if kind == "carry-forward":
        if carry_forward is None:
            fail("--kind carry-forward requires --from-sha and --pass-comment")
        checks.append("carry-forward")
        prod_run_field += f" from-sha={carry_forward[0]}; pass={int(carry_forward[1])};"
    # harmonic-forge#1694 AC2: the gate report this Retest rules on, after
    # `sha=` (the gated SHA, `_retest.validate`) like carry-forward's fields.
    if kind == "retest":
        if retest_gate is None:
            fail("--kind retest requires --gate-result")
        checks.append("retest")
        prod_run_field += f" gate-result={int(retest_gate)};"
    # harmonic-forge#1247: directly after `sha=`, ahead of any prod-run field.
    if kind == "rework":
        if rework_kind not in REWORK_KINDS:
            fail("--kind rework requires --rework-kind correction|rebase|relay (harmonic-forge#1247, #1354)")
        prod_run_field = f" rework={rework_kind};" + prod_run_field
    footer = (f"\n\n<!-- l1-post v1; kind={kind};{plan_first_field} sha={sha};{prod_run_field} "
              f"body-sha256={digest}; checks={','.join(checks)} -->\n")
    if kind in STICKY_CHECKED_KINDS:
        # harmonic-forge#997 sticky-wicket PATCH: re-checked last, after the long
        # world checks, so a gate result that landed meanwhile is seen. A result
        # landing between this read and the post is the same gap every pre-post
        # gate here has; no lock is taken.
        validate_sticky_wicket(repo, issue, kind=kind, sha=sha, rework_kind=rework_kind)
    if kind == "rework" and rework_kind == "correction":
        # harmonic-forge#1318: a correction rework raises the issue's route
        # floor to deep, so Lane 2 works the fix on the high-tier model.
        # Sticky-wicket PATCH (comment 6779901272): written after every
        # pre-post refusal and before the POST, because a local write cannot
        # be atomic with a GitHub POST, and any placement after it leaves a
        # step that can exit between the two. A refused post records nothing
        # (AC3, narrowed by the operator); a POST that then fails leaves a
        # floor, which only makes the gate stricter. A store error or an
        # issue with no route is printed and never raised.
        try:
            route_store.record_floor(f"{repo}#{issue}", "deep", "correction-rework", decider="l1-post")
        except Exception as exc:
            print(f"[route] correction-rework floor not recorded: {type(exc).__name__}: {exc}")
    if kind == "handoff":
        # harmonic-forge#1756 D12, post-verdict finding 1: the declared threat
        # model is written before the POST, like the correction-rework floor
        # above, so no later step can leave a posted handoff unrecorded. A
        # failed write refuses the post; a POST that then fails leaves a
        # record, which only makes --rebase-verdict stricter.
        try:
            _route_snapshot.record_threat(repo, issue, body)
        except Exception as exc:
            fail(f"the handoff's threat model could not be recorded ({type(exc).__name__}: {exc}); "
                 "nothing posted (harmonic-forge#1756 D12)")
    ci_outage.reserve(repo, issue, sha, checks, fail)  # harmonic-forge#1565: consume, then post
    url, comment_id = comment_body(repo, issue, body.rstrip("\n") + footer)
    if attempt is not None:
        attempt["posted"] = True
    # harmonic-forge#1426 sticky-wicket PATCH: spend the pitch verdict right after the
    # confirmed post, before the fallible local receipt write below.
    if kind == "handoff" and _deferral_store is not None:
        # harmonic-forge#1564: right after the confirmed post (never on --dry-run),
        # before the fallible receipt write, so a local failure cannot skip it.
        try:
            _deferral_store.discharge_deferral(repo, issue, reason="handoff posted")
        except Exception as exc:  # a posted handoff never fails here
            print(f"[l1-post] deferral not discharged: {type(exc).__name__}: {exc}")
    if kind == "handoff":
        # harmonic-forge#838 (F838 preclose pass 1): a verdict covers the one
        # handoff it reviewed. R-0239's single revision happens before posting,
        # so consuming it here keeps that, and a later redesigned handoff on
        # the same issue needs a fresh review.
        pitch_receipt.consume(repo, issue, url)
    if (kind == "rework" and rework_kind == "correction" and amendment == "design"
            and _CORRECTION_GATED.get((repo, issue))):
        # harmonic-forge#1426: a design-changing correction spent its fresh verdict.
        pitch_receipt.consume(repo, issue, url)
    if _afk_toggle is not None:
        # harmonic-forge#1398: right after the confirmed post, before the receipt, task-list and
        # route steps, so a failure in any of them cannot leave the idle clock unchanged.
        _afk_toggle.record_lane_action("1")  # l1_post is Lane 1's, whatever LANE says
    write_receipt({"version": 1, "repo": repo, "issue": issue, "kind": kind,
                   **({"plan_first": bool(plan_first)} if kind == "handoff" else {}),
                   **({"rework_kind": rework_kind} if kind == "rework" else {}),  # harmonic-forge#1247
                   **({"prod_run": _prod_run.footer_field(issue, sha, prod_run)} if prod_run else {}),
                   "sha": sha, "branch": branch, "body_sha256": digest, "checks": checks,
                   "created_at": datetime.now(UTC).isoformat(), "comment_id": comment_id, "url": url})
    if _tasklist_owed is not None:
        _tasklist_owed.record_post(repo, issue, kind)
    # harmonic-forge#1457: after the confirmed post, so a dry run or a refused
    # post records nothing; a store error is printed and never raised.
    try:
        record_overlap_rulings(repo, branch, ack_overlap, acknowledged_overlaps,
                               active_worktree_branches())
    except (Exception, SystemExit) as exc:  # active_worktree_branches() exits via fail()
        print(f"[l1-post] overlap ruling not recorded: {type(exc).__name__}: {exc}")
    if snapshot_route is not None:
        # harmonic-forge#1231: after the post, so a refused or failed post
        # records nothing; a store error is printed and never raised.
        try:
            note = _route_snapshot.record_snapshot(repo, issue, snapshot_route)
            if note:
                print(note)
        except Exception as exc:
            print(f"[route] handoff snapshot not recorded: {type(exc).__name__}: {exc}")
    if kind == "handoff":
        _discharge_handoff_owed(repo, issue)
    if attempt is not None:
        attempt["emitted"] = True
        _emit_attempt(repo, issue, sha, "posted", attempt)
    return url, comment_id


def _discharge_handoff_owed(repo: str, issue: int) -> None:
    """Clear harmonic-forge#687's owed-handoff record for this issue.

    AC2: a posted handoff discharges the obligation for that issue **and
    only that issue**, which is why this is keyed on repo and number rather
    than clearing the posting session's whole file -- two issues filed in
    one turn are two independent obligations (AC5).

    Placed after `comment_body()` and `write_receipt()` on purpose: the
    obligation is discharged by a handoff that actually posted, never by an
    attempt. Both of those raise on failure, so reaching this line means the
    comment is live on the issue.

    Silent and optional, following the `item_list_cache` import above: this
    script has no hard dependency on ~/harmonic-forge existing, and a
    missing obligation store must never turn a successful handoff post into
    a failure. The cost of a missed discharge is one stale record that
    prunes itself in 7 days; the cost of raising here would be a handoff
    that posted and then reported an error.
    """
    if _handoff_owed is None:
        return
    try:
        _handoff_owed.discharge(repo, int(issue))
    except Exception:
        pass


#: harmonic-forge#1036: flags a carry-forward never takes -- each one waives or
#: widens something the carry-forward's own live checks must decide alone.
#: harmonic-forge#1297: `--ack-overlap` is not among them. A sibling-worktree
#: overlap is a coordination check between lane worktrees, not part of the
#: carried PASS's authority, so it is the one world check a carry-forward may
#: acknowledge, recorded in the body under the digest as on every other kind.
#: The carried PASS is still verified in full by `_carry_forward.py`.
CARRY_FORWARD_REFUSED_FLAGS = (
    ("ack_no_pr_required", "--ack-no-pr-required"),
    ("prod_run", "--prod-run"), ("mutates_live", "--mutates-live"),
    ("spec_comment", "--spec-comment"), ("cross_repo", "--cross-repo"),
)


def retest_arg_problems(args) -> list[str]:
    """Argument shape for `--kind retest` (harmonic-forge#1694 AC2), one entry
    per problem for `argument_problems`. `--gate-result` is required for it and refused on every
    other kind; it refuses unless `LANE=1`, and refuses the flags a
    carry-forward refuses (`CARRY_FORWARD_REFUSED_FLAGS`)."""
    if args.kind != "retest":
        return [] if args.gate_result is None else ["--gate-result is valid only for --kind retest"]
    problems = []
    lane = os.environ.get("LANE")
    if lane != "1":
        problems.append(f"--kind retest is Lane 1's alone; LANE is {lane!r}, not '1'")
    if args.gate_result is None:
        problems.append("--kind retest requires --gate-result <Lane 3 gate report comment id>")
    for attr, flag in CARRY_FORWARD_REFUSED_FLAGS:
        value = getattr(args, attr, None)
        if value not in (None, False):
            problems.append(f"{flag} is not valid with --kind retest")
    return problems


def validate_retest_ruling(body: str) -> None:
    """harmonic-forge#1694 AC2: the `Ruling:` lead begins with `Retest`."""
    match = re.search(LEAD_LABEL.format(label="Ruling"), lead_region(body))
    refusal = _retest.ruling_refusal(match.group("text").strip().strip("*") if match else None)
    if refusal:
        fail(refusal)


def refuse_retest(repo: str, issue: int, gate_result: int, sha: str) -> None:
    """harmonic-forge#1694 AC2: every live check on the named gate report."""
    import check_lane3_ready
    refusals = _retest.validate(check_lane3_ready.fetch_comments(repo, issue), gate_result, sha)
    if refusals:
        listing = "\n".join(f"{n}. {r}" for n, r in enumerate(refusals, 1))
        fail(f"retest refused ({len(refusals)} failed check(s)):\n{listing}")


def carry_forward_arg_problems(args) -> list[str]:
    """Argument shape for `--kind carry-forward` (harmonic-forge#1036), one
    entry per problem for `argument_problems`. `--from-sha`/`--pass-comment` are required for it
    and refused on every other kind; it refuses unless `LANE=1` (operator
    ruling 6219929298, Q2: the same self-authorization class as
    `deny_lane3_ae_self_post.py`)."""
    if args.kind != "carry-forward":
        if args.from_sha is not None or args.pass_comment is not None:
            return ["--from-sha / --pass-comment are valid only for --kind carry-forward"]
        return []
    problems = []
    lane = os.environ.get("LANE")
    if lane != "1":
        problems.append(f"--kind carry-forward is Lane 1's alone; LANE is {lane!r}, not '1'")
    if _blank(args.from_sha) or args.pass_comment is None:
        problems.append("--kind carry-forward requires --from-sha and --pass-comment")
    for attr, flag in CARRY_FORWARD_REFUSED_FLAGS:
        value = getattr(args, attr, None)
        if value not in (None, False):
            problems.append(f"{flag} is not valid with --kind carry-forward")
    return problems


def _refusal_text(check) -> str | None:
    """What `check()` refuses with, without the `[l1-post] ` prefix, or None."""
    try:
        check()
    except SystemExit as exc:
        return str(exc).removeprefix("[l1-post] ")
    return None


def _blank(value) -> bool:
    return str(value or "").strip() in ("", *PLACEHOLDERS.values())


def _at(flag: str, path: Path) -> str:
    """`(<flag> <path>)`, how a problem names its body file. A body typed in
    place of its path is cut, so it never floods the refusal."""
    shown = str(path)
    return f"({flag} {shown if len(shown) <= 200 else shown[:60] + '...'})"


def _usage_error(args, leftover: list[str]) -> bool:
    """A call argparse itself refused before harmonic-forge#1773."""
    return bool(leftover) or None in (args.issue, args.sha, args.branch)


#: harmonic-forge#1773: what the refusal's dry-run template spells out for each
#: kind, beside `--issue`, `--sha` and `--branch`. `argument_problems` decides;
#: this only writes the command, and a test fills it in for every kind.
KIND_FLAGS = {
    "handoff": ("--file", "--plan-first"),
    "ready-for-l3": ("--file",),
    "sweep": ("--file", "--spec-comment"),
    "ae": ("--file",),
    "ae-and-sweep": ("--ae-file", "--sweep-file", "--spec-comment"),
    "rework": ("--file", "--rework-kind"),
    "carry-forward": ("--file", "--from-sha", "--pass-comment"),
    "retest": ("--file", "--gate-result"),
}
PLACEHOLDERS = {
    "--issue": "<issue number>", "--sha": "<40-hex commit SHA>", "--branch": "<branch>",
    "--file": "<path to the body file>", "--ae-file": "<path to the AE body file>",
    "--sweep-file": "<path to the sweep body file>", "--plan-first": "<true|false>",
    "--spec-comment": "<Lane 3 spec comment id>", "--rework-kind": "<correction|rebase|relay>",
    "--from-sha": "<SHA the Lane 3 PASS gated>", "--pass-comment": "<Lane 3 PASS comment id>",
    "--gate-result": "<Lane 3 gate report comment id>",
    "--prod-run": "<script=scripts/1-NAME.py[,apply] or count-label=LABEL>",
    "--ack-overlap": "<reason>", "--ack-no-pr-required": "<reason>", "--milestone-ack": "<reason>",
}
#: Given flags the template carries as they are.
PLAIN_FLAGS = ("--amendment", "--mutates-live", "--cross-repo")
BODY_FLAGS = ("--file", "--ae-file", "--sweep-file")


def argument_problems(args, leftover: list[str]) -> list[str]:
    """harmonic-forge#1773: every missing or malformed argument of this call,
    each as one refusal text. Local only: no git, no `gh`, no manifest read.
    A value argparse itself rejects (`--issue abc`, an unknown `--kind`) and a
    missing `--kind` are refused before this, as usage errors (exit 2)."""
    problems = []
    if leftover:
        problems.append(f"unrecognized arguments: {' '.join(leftover)} "
                        "(every value needs its flag, e.g. --issue 1773)")
    if args.issue is None:
        problems.append("--issue is required")
    if _blank(args.sha):
        problems.append("--sha is required")
    if _blank(args.branch):
        problems.append("--branch is required")
    if args.kind == "handoff":
        # Also a handoff_steps entry: gh_issue.py --handoff-file runs that list.
        problems.append(_refusal_text(lambda: validate_plan_first_declared(args.plan_first)))
    problems += carry_forward_arg_problems(args)
    problems += retest_arg_problems(args)
    if args.prod_run is not None:
        if args.kind not in ("ae", "ae-and-sweep"):
            problems.append("--prod-run is valid only for --kind ae / ae-and-sweep")
        try:
            _prod_run.parse_spec(args.prod_run)
        except ValueError as exc:
            problems.append(f"--prod-run: {exc}")
    if args.ack_no_pr_required is not None and _blank(args.ack_no_pr_required):
        problems.append("--ack-no-pr-required requires a non-empty reason")
    if args.kind in ("sweep", "ae-and-sweep") and not args.spec_comment:
        problems.append("--spec-comment is required for sweep / ae-and-sweep")
    if args.kind not in ("sweep", "ae", "ae-and-sweep") and args.spec_comment:
        problems.append("--spec-comment is valid only for sweep / ae / ae-and-sweep")
    if args.ack_overlap is not None and _blank(args.ack_overlap):
        problems.append("--ack-overlap requires a non-empty reason")
    if args.kind == "rework" and args.rework_kind is None:
        problems.append("--kind rework requires --rework-kind correction|rebase|relay "
                        "(harmonic-forge#1247, #1354)")
    if args.rework_kind is not None and args.kind != "rework":
        problems.append("--rework-kind is valid only for --kind rework (harmonic-forge#1247)")
    if args.milestone_ack is not None:
        if _blank(args.milestone_ack):
            problems.append("--milestone-ack requires a non-empty reason")
        if args.kind not in ("handoff", "rework"):
            problems.append("--milestone-ack is valid only for --kind handoff / rework")
        # preclose pass 1: the ack is written into the posted body after the
        # body's own reserved-marker check, so it gets the same check.
        marker = _refusal_text(lambda: reject_reserved_marker(args.milestone_ack))
        problems.append(marker and f"{marker} (--milestone-ack)")
    if args.kind == "ae-and-sweep":
        if args.file or not (args.ae_file and args.sweep_file):
            problems.append("--kind ae-and-sweep requires --ae-file and --sweep-file, not --file")
    elif not args.file or args.ae_file or args.sweep_file:
        problems.append(f"--kind {args.kind} requires --file, not --ae-file/--sweep-file")
    for flag, body_file in (("--file", args.file), ("--ae-file", args.ae_file),
                            ("--sweep-file", args.sweep_file)):
        refusal = _refusal_text(lambda: regular_body(body_file)) if body_file else None
        if refusal:
            problems.append(f"{refusal} {_at(flag, body_file)}")
    return [problem for problem in problems if problem]


def dry_run_template(args, problems: list[str], leftover: list[str]) -> str:
    """The complete `--dry-run` command for `args.kind`. Run as printed, it is
    refused again until every `<placeholder>` and every unknown word is dealt
    with. Nothing the call gave is left out, unless the refusal names it as
    invalid for the kind (harmonic-forge#1773, both preclose passes)."""
    import shlex

    def unusable(flag: str, value) -> bool:
        ends = (f"({flag})", _at(flag, value)) if flag in BODY_FLAGS else (f"({flag})",)
        return any(p.startswith(f"{flag}: ") or p.endswith(ends) for p in problems)

    def refused(flag: str) -> bool:
        return any(flag in p and ("valid only for" in p or "is not valid with" in p) for p in problems)

    argv = ["--kind", args.kind]
    if args.repo:
        argv += ["--repo", args.repo]
    needed = ("--issue", "--sha", "--branch", *KIND_FLAGS[args.kind])
    for flag in (*needed, *(f for f in (*PLACEHOLDERS, *PLAIN_FLAGS) if f not in needed)):
        value = getattr(args, flag[2:].replace("-", "_"))
        if flag not in needed and (value in (None, False) or refused(flag) or flag in BODY_FLAGS):
            continue
        if value is True:
            argv.append(flag)
            continue
        text = PLACEHOLDERS[flag] if _blank(value) or unusable(flag, value) else str(value)
        argv += [f"{flag}={text}"] if text.startswith("-") else [flag, text]
    return f"{_entry_command()} {shlex.join([*argv, '--dry-run', *leftover])}"


def refuse_arguments(args, leftover: list[str]) -> None:
    """One refusal naming every argument problem, then the command to run."""
    problems = argument_problems(args, leftover)
    if not problems:
        return
    named = problems[0] if len(problems) == 1 else f"{len(problems)} problems:\n" + "\n".join(
        f"{n}. {problem}" for n, problem in enumerate(problems, 1))
    fail(f"{named}{_dry_run_failures.COMMAND_LEAD}\n  {dry_run_template(args, problems, leftover)}")


def refuse_carry_forward(refusals: list) -> None:
    """Refuse a carry-forward naming every failed check. Only CI-wait
    refusals exit `_carry_forward.WAIT_EXIT` (re-post when CI finishes); any
    substantive one is a plain refusal: the branch goes to Lane 3."""
    if not refusals:
        return
    listing = "\n".join(f"{n}. {r}" for n, r in enumerate(refusals, 1))
    if all(getattr(r, "wait", False) for r in refusals):
        print(f"[l1-post] carry-forward must wait for CI:\n{listing}", file=sys.stderr)
        raise SystemExit(_carry_forward.WAIT_EXIT)
    fail(f"carry-forward refused ({len(refusals)} failed check(s)); the branch goes to Lane 3 "
         f"through ready-for-l3 and a fresh AE:\n{listing}")


def write_receipt(record: dict) -> None:
    root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "harmonic-forge/l1-post"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = root / f"{record['issue']}-{record['comment_id']}.json"
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    temp.chmod(0o600)
    temp.replace(target)


def _body_digest(path: Path | None) -> str | None:
    """sha256 of a body file's bytes, never its path (harmonic-forge#1115)."""
    if path is None:
        return None
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None  # the body read itself refuses later, on both paths


def _post_digest(args: argparse.Namespace, repo: str, sha: str) -> str:
    """harmonic-forge#1115: the identity of one post -- resolved repo and SHA,
    body contents and every flag that changes a check. File paths and argv
    order are deliberately absent, so a run via a wrapper (absolute paths,
    another cwd) and a direct run of the same post produce the same digest."""
    fields = {
        "repo": repo, "issue": args.issue, "kind": args.kind, "sha": sha, "branch": args.branch,
        "file": _body_digest(args.file), "ae_file": _body_digest(args.ae_file),
        "sweep_file": _body_digest(args.sweep_file), "spec_comment": args.spec_comment,
        "prod_run": args.prod_run, "from_sha": args.from_sha, "pass_comment": args.pass_comment,
        "ack_overlap": args.ack_overlap, "ack_no_pr_required": args.ack_no_pr_required,
        "milestone_ack": args.milestone_ack, "plan_first": args.plan_first,
        "mutates_live": args.mutates_live, "cross_repo": args.cross_repo,
    }
    # harmonic-forge#1247: a dry run for one rework kind never clears the other.
    # Added for a rework only, so every other kind's digest is unchanged.
    if args.kind == "rework":
        fields["rework_kind"] = args.rework_kind
        # harmonic-forge#1426 sticky-wicket PATCH: a wording dry run never clears a design post.
        fields["amendment"] = getattr(args, "amendment", None)
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def _entry_command() -> str:
    """The entry point actually used: the wrapper names itself in
    L1_POST_ENTRY (HRSE2's `mise run l1-post`)."""
    return os.environ.get("L1_POST_ENTRY") or f"python3 {Path(__file__).resolve()}"


def _dry_run_command() -> str:
    """The exact --dry-run command of this call."""
    import shlex
    argv = [a for a in sys.argv[1:] if a != "--dry-run"]
    return f"{_entry_command()} {shlex.join([*argv, '--dry-run'])}"


def _publish_checks(repo: str, issue: int, kind: str, sha: str, branch: str, *,
                    ack_overlap: str | None, ack_no_pr_required: str | None,
                    grant_on_main: bool, merged_readonly: bool = False, prod_run=None) -> list:
    """harmonic-forge#1115: `_post_kind`'s refusals as side-effect-free steps
    for `--dry-run`. Posts nothing, opens no PR, emits no attempt; the only
    local write is `refresh_main`'s fetch, which the real post makes too.
    `_post_kind` itself is unchanged."""
    def world() -> None:
        refresh_main()  # world checks always read a fresh origin/main
        world_checks(repo, issue, sha, branch, ack_overlap=ack_overlap)

    steps = [world]
    if kind == "ready-for-l3":
        def ci() -> None:
            _DRY_RUN_CI[sha] = _refuse_if_ci_red(repo, issue, sha, None, note_unconcluded=True)
        steps.append(ci)
    if kind in ("ready-for-l3", "ae") and not (kind == "ae" and (grant_on_main or merged_readonly)):
        seen: dict[str, list[str]] = {}

        def pr() -> None:
            try:
                seen["names"] = require_open_pr(repo, branch, ack_no_pr_required=ack_no_pr_required,
                                                open_missing=False, issue=issue, sha=sha)[0]
            except SystemExit as exc:
                if kind == "ready-for-l3" and str(exc).startswith("[l1-post] no open PR exists for"):
                    print(f"[l1-post] dry run: would open PR for {branch} against main")
                    return
                raise
        steps.append(pr)
        if kind == "ae":  # harmonic-forge#894 step 4, the same decision as the real post
            steps.append(lambda: _ae_ci_gate(
                repo, issue, sha, _applied_ack(seen.get("names"), ack_no_pr_required, branch), prod_run))
    return steps


def _dry_run_clean(kind: str, repo: str, issue: int, sha: str) -> None:
    _dry_run_failures.clean(kind, repo, issue, sha)  # prints the clean line (harmonic-forge#1544)
    # harmonic-forge#1291: gate_receipt's state-bound receipt for this exact
    # call (argv, --sha resolved, every body file by content), the one the
    # PreToolUse gate and the require() below both read.
    _preflight.record("tools/gh/l1_post.py", sys.argv[1:])
    post_result.dry_run_clean()


# --- harmonic-forge#1751: the handoff step table and its pre-issue forms -----

class HandoffStep:
    """One named handoff validator: a zero-argument callable, as `_collect`
    runs it, carrying the validator's name for the `PRE_ISSUE` table."""

    __slots__ = ("name", "fn")

    def __init__(self, name: str, fn) -> None:
        self.name, self.fn = name, fn

    def __call__(self):
        return self.fn()


class PreIssue:
    """What a filing will set, read before the issue exists (harmonic-forge#1751):
    the labels, board Tier/Theme/Venture, milestone and repo, plus the board
    it resolves to, the repo's open milestone titles, the origin/main SHA the
    handoff will attest and the caller's checkout the world checks run in."""

    def __init__(self, *, repo: str, labels, tier: str | None, theme: str | None,
                 venture: str | None, milestone: str | None, milestone_titles,
                 board: tuple[str, str] | None, sha: str, cwd: Path | None,
                 board_check=None) -> None:
        self.repo, self.labels = repo, frozenset(labels)
        self.tier, self.theme, self.venture = tier, theme, venture
        self.milestone, self.milestone_titles = milestone, tuple(milestone_titles)
        self.board, self.sha, self.cwd = board, sha, cwd
        #: `gh_issue.filing_board_field_errors` (harmonic-forge#1748), passed by
        #: the filing so the one check is reused, never written twice.
        self.board_check = board_check


#: How each handoff validator runs before the issue exists (AC1):
#: `same` runs unchanged on the body; `substitute` runs its pre-issue form
#: against the values the filing will set (`PRE_ISSUE_FORMS`); `post-create`
#: needs the issue itself and is left to the post-create `l1_post.py` run.
#: Every name `handoff_step_names()` yields has a row; a test fails otherwise.
PRE_ISSUE = {
    "reject_reserved_marker": "same",
    "reject_unfilled_issue_placeholder": "substitute",
    "validate_handoff": "same",
    "validate_plan_first_declared": "same",
    "validate_plan_first_spec": "same",
    "validate_board_fields_set": "substitute",
    "validate_milestone_set": "substitute",
    "validate_milestone_current": "substitute",
    "validate_tooling_exception_labelled": "substitute",
    "validate_pitch_inspected": "substitute",
    "validate_not_a_build_pitch": "substitute",
    "validate_te_lead_fields": "substitute",
    "validate_ui_brand": "substitute",
    "validate_sticky_wicket": "post-create",
    "validate_lead": "same",
    "issue_is_open": "post-create",
    "branch_world_checks": "substitute",
}
PRE_ISSUE_DISPOSITIONS = ("same", "substitute", "post-create")
#: The steps `main` runs for every kind around the handoff block (before it,
#: after it, and the dry run's world step), named here for the table.
HANDOFF_HEAD = ("reject_reserved_marker", "reject_unfilled_issue_placeholder")
HANDOFF_TAIL = ("validate_sticky_wicket", "validate_lead")
HANDOFF_WORLD = ("issue_is_open", "branch_world_checks")
#: The issue number a pre-issue refusal names, and the sentinel the
#: placeholder check fills in: the issue does not exist yet.
PRE_ISSUE_NUMBER = "{ISSUE}"
_PRE_ISSUE_SENTINEL = 999999999
#: The issue-number placeholders a `--handoff-file` fills in (AC2): the forms
#: `reject_unfilled_issue_placeholder` refuses, less `ISSUE_<WORD>`, which is
#: never filled and so always refuses.
FILLABLE_PLACEHOLDER = re.compile(r"\{ISSUE\}|#ISSUE\b")


def handoff_steps(body: str, repo: str, args, labels_once,
                  pre_issue: PreIssue | None = None) -> list[HandoffStep]:
    """The `--kind handoff` validators, in `main`'s order (harmonic-forge#1751).

    `args` carries `issue`, `kind`, `plan_first`, `mutates_live`, `cross_repo`
    and `milestone_ack`: `main`'s namespace, or `pre_issue_steps`' own.
    `pre_issue=None` is `main`'s list, unchanged. With a `PreIssue`, each step
    runs as `PRE_ISSUE` says: unchanged, as its pre-issue form, or not at all
    (post-create). A step with no `PRE_ISSUE` row refuses in that mode."""
    steps = [
        HandoffStep("validate_handoff",
                    lambda: validate_handoff(body, args.mutates_live or args.cross_repo)),
        # Order matters: `validate_plan_first_declared` refuses a handoff with
        # no declaration at all, so the cross-field rule below can treat
        # `args.plan_first` as a real answer rather than a tri-state.
        HandoffStep("validate_plan_first_declared",
                    lambda: validate_plan_first_declared(args.plan_first)),
        HandoffStep("validate_plan_first_spec",
                    lambda: validate_plan_first_spec(body, args.plan_first == "true")),
        HandoffStep("validate_board_fields_set",
                    lambda: validate_board_fields_set(repo, args.issue)),
        HandoffStep("validate_milestone_set", lambda: validate_milestone_set(repo, args.issue)),
        HandoffStep("validate_milestone_current",
                    lambda: validate_milestone_current(repo, args.issue, args.kind, args.milestone_ack)),
        # harmonic-forge#1192 AC7: one label read per post, shared.
        HandoffStep("validate_tooling_exception_labelled",
                    lambda: validate_tooling_exception_labelled(body, repo, args.issue, labels_once())),
        HandoffStep("validate_pitch_inspected",
                    lambda: validate_pitch_inspected(repo, args.issue, labels_once())),
        HandoffStep("validate_not_a_build_pitch",  # harmonic-forge#1718
                    lambda: validate_not_a_build_pitch(body, repo, args.issue)),
        HandoffStep("validate_te_lead_fields",
                    lambda: validate_te_lead_fields(body, LeadCtx(repo, args.issue, labels_once()))),
        HandoffStep("validate_ui_brand", lambda: validate_ui_brand(body, repo, args.issue)),
    ]
    if pre_issue is None:
        return steps
    return [step for step in (_pre_issue_step(step.name, body, pre_issue,
                                              milestone_ack=args.milestone_ack, fallback=step)
                              for step in steps) if step is not None]


def _handoff_args(*, issue, plan_first: str | None, mutates_live: bool, cross_repo: bool,
                  milestone_ack: str | None) -> argparse.Namespace:
    """The namespace `handoff_steps` reads, outside `main`."""
    return argparse.Namespace(issue=issue, kind="handoff", plan_first=plan_first,
                              mutates_live=mutates_live, cross_repo=cross_repo,
                              milestone_ack=milestone_ack)


def handoff_step_names() -> list[str]:
    """Every validator name a handoff run can emit, in order: `main`'s
    common head, `handoff_steps`, the common tail and the world step."""
    listed = [step.name for step in handoff_steps(
        "", "o/r", _handoff_args(issue=0, plan_first=None, mutates_live=False, cross_repo=False,
                                 milestone_ack=None), lambda: set())]
    return [*HANDOFF_HEAD, *listed, *HANDOFF_TAIL, *HANDOFF_WORLD]


def pre_issue_table_problems() -> list[str]:
    """AC1: each handoff validator without a `PRE_ISSUE` row, each row naming
    no validator, and each unknown disposition."""
    names = handoff_step_names()
    problems = [f"handoff validator {name!r} has no PRE_ISSUE row" for name in names
                if name not in PRE_ISSUE]
    problems += [f"PRE_ISSUE row {name!r} names no handoff validator" for name in PRE_ISSUE
                 if name not in names]
    problems += [f"PRE_ISSUE row {name!r} has unknown disposition {value!r}"
                 for name, value in PRE_ISSUE.items() if value not in PRE_ISSUE_DISPOSITIONS]
    return problems


def _pre_issue_step(name: str, body: str, pre: PreIssue, *, milestone_ack: str | None,
                    fallback) -> HandoffStep | None:
    disposition = PRE_ISSUE.get(name)
    if disposition is None:
        return HandoffStep(name, lambda: fail(
            f"handoff validator {name} has no pre-issue form in PRE_ISSUE, so a "
            "--handoff-file filing cannot check it before creation (harmonic-forge#1751)"))
    if disposition == "post-create":
        return None
    if disposition == "same":
        return fallback
    form = PRE_ISSUE_FORMS.get(name)
    if form is None:
        return HandoffStep(name, lambda: fail(
            f"handoff validator {name} is `substitute` in PRE_ISSUE but has no pre-issue form "
            "(harmonic-forge#1751)"))
    return HandoffStep(name, lambda: form(body, pre, milestone_ack))


def fill_issue_placeholders(body: str, number: int) -> str:
    """AC2: every `{ISSUE}` / `#ISSUE` outside fenced blocks, filled with
    `number`. Fenced blocks are the ones `reject_unfilled_issue_placeholder`
    skips (`_standing_grant._FENCE`), so a quoted placeholder stays quoted."""
    import _standing_grant

    def fill(text: str) -> str:
        return FILLABLE_PLACEHOLDER.sub(
            lambda m: str(number) if m.group(0) == "{ISSUE}" else f"#{number}", text)

    out, at = [], 0
    for fence in _standing_grant._FENCE.finditer(body):
        out += [fill(body[at:fence.start()]), fence.group(0)]
        at = fence.end()
    out.append(fill(body[at:]))
    return "".join(out)


def issue_placeholder_problems(body: str, repo: str) -> list[str]:
    """AC2: why a `--handoff-file` body cannot be filled in after creation:
    no fillable placeholder outside fenced blocks, or an Issue section whose
    GitHub URL does not carry `{ISSUE}`."""
    import _standing_grant
    problems = []
    if not FILLABLE_PLACEHOLDER.search(_standing_grant._unquoted(body)):
        problems.append("the handoff file carries no `{ISSUE}` or `#ISSUE` placeholder outside "
                        "fenced blocks, so the new issue's number cannot be filled in")
    # The repo matches in any case; the placeholder only as the filler fills it,
    # so a lowercase `{issue}` is not taken for one (F1751 preclose pass 1), and
    # ends there, so `{ISSUE}suffix` never fills to another URL (F1751 sticky-wicket).
    url = re.compile(rf"(?i:https://github\.com/{re.escape(repo)}/issues/)\{{ISSUE\}}(?![\w-])")
    if not url.search(_standing_grant._unquoted(section_content(body, "Issue"))):
        problems.append(f"the handoff's `### Issue` section has no GitHub URL "
                        f"`https://github.com/{repo}/issues/{{ISSUE}}` outside fenced blocks")
    return problems


def _pre_placeholder(body: str, pre: PreIssue, ack) -> None:
    # The fillable forms are filled after creation, so only what is left
    # (`ISSUE_<WORD>`) can still reach the post.
    reject_unfilled_issue_placeholder(fill_issue_placeholders(body, _PRE_ISSUE_SENTINEL))


def _pre_board_fields(body: str, pre: PreIssue, ack) -> None:
    """#1748's pre-create check, reused (AC3): each field the board defines is
    required and checked against its live options."""
    if not pre.board:
        fail(f"no project board resolves for {pre.repo}, so its Tier/Theme/Venture cannot be "
             "checked before filing (harmonic-forge#1751)")
    check = pre.board_check
    if check is None:
        from gh_issue import filing_board_field_errors as check
    errors = check(pre.board[0], str(pre.board[1]),
                   {"tier": pre.tier, "theme": pre.theme, "venture": pre.venture})
    if errors:
        fail("\n".join(errors))


def _pre_milestone_set(body: str, pre: PreIssue, ack) -> None:
    if pre.milestone_titles and pre.milestone is None:
        fail(f"--milestone is required: {pre.repo} uses milestones (harmonic-forge#283). Open "
             f"milestones: {', '.join(pre.milestone_titles)}")


def _pre_milestone_current(body: str, pre: PreIssue, ack) -> None:
    """AC5: a parking milestone refuses whatever the ack: the handoff posts at
    once, and the parked routes are separate filings."""
    titles = list(pre.milestone_titles)
    if not titles or pre.milestone is None:
        return
    current = current_release_milestone(titles)
    if pre.milestone == current:
        return
    fail(f"--milestone {pre.milestone!r} is a parking milestone on {pre.repo}, not the current "
         f"release ({current or 'none version-shaped'}); a --handoff-file filing posts its "
         "handoff at once, and R-0404 posts one only for current-release work "
         "(harmonic-forge#1751 AC5). File it without --handoff-file: with --deferral-trigger and "
         "--deferral-owner (the R-0352 deferral filing, which owes no handoff), or with "
         "--parked-with-handoff \"<reason>\" (harmonic-forge#1749), which keeps the handoff owed "
         "for l1-post --milestone-ack.")


def _pre_te_labelled(body: str, pre: PreIssue, ack) -> None:
    if declares_tooling_exception(body) and "tooling-exception" not in pre.labels:
        fail("this handoff's Next line declares Tooling Exception but --labels lacks "
             "tooling-exception (harmonic-forge#778): add it to --labels")


def _pitch_refusal(trigger: str) -> None:
    fail(f"{trigger}, so pitch-inspection must record a verdict on the issue before its handoff "
         "posts, and no verdict can be recorded for an issue that does not exist yet "
         "(harmonic-forge#1751 AC4). Use the two-step path: file it without --handoff-file, "
         "record the verdict (pitch_receipt.py record --issue <N> --check7 <clear|trip>), then "
         "post the handoff with l1-post")


def _pre_pitch_inspected(body: str, pre: PreIssue, ack) -> None:
    if pitch_receipt.LABEL in pre.labels:
        _pitch_refusal(f"--labels carries {pitch_receipt.LABEL} (R-0238 trigger 4)")


def _pre_not_a_build(body: str, pre: PreIssue, ack) -> None:
    if not_a_build_creates_a_file(body):
        _pitch_refusal("this handoff claims `Not a build` while Affected Files create a file "
                       "(R-0238 trigger 6)")


class _PreLeadCtx(LeadCtx):
    """`LeadCtx` before the issue exists: the labels and Tier the filing sets."""

    def __init__(self, pre: PreIssue) -> None:
        super().__init__(pre.repo, PRE_ISSUE_NUMBER, pre.labels)
        self._tier = [pre.tier]


def _pre_te_lead(body: str, pre: PreIssue, ack) -> None:
    validate_te_lead_fields(body, _PreLeadCtx(pre))


def _pre_ui_brand(body: str, pre: PreIssue, ack) -> None:
    """AC5: the UI plan grant is recorded on an existing issue only."""
    value = ui_change_declared(body, pre.repo, PRE_ISSUE_NUMBER)
    if value is None or _UI_NONE.match(value):
        return
    fail(f"this handoff declares a UI change ({value}); its UI plan grant can be recorded "
         "only on an existing issue, so it cannot post in the same pass (harmonic-forge#1751 "
         "AC5). File it without --handoff-file, with --handoff-exception awaiting-ui-grant "
         f"--handoff-exception-reason {shlex.quote('**UI change:** ' + value)}, and post the "
         "handoff once the operator's UI line is recorded")


def _pre_world(body: str, pre: PreIssue, ack) -> None:
    branch_world_checks(pre.repo, pre.sha, "main", cwd=pre.cwd)


PRE_ISSUE_FORMS = {
    "reject_unfilled_issue_placeholder": _pre_placeholder,
    "validate_board_fields_set": _pre_board_fields,
    "validate_milestone_set": _pre_milestone_set,
    "validate_milestone_current": _pre_milestone_current,
    "validate_tooling_exception_labelled": _pre_te_labelled,
    "validate_pitch_inspected": _pre_pitch_inspected,
    "validate_not_a_build_pitch": _pre_not_a_build,
    "validate_te_lead_fields": _pre_te_lead,
    "validate_ui_brand": _pre_ui_brand,
    "branch_world_checks": _pre_world,
}


def pre_issue_steps(body: str, pre: PreIssue, *, plan_first: str | None, mutates_live: bool,
                    cross_repo: bool, milestone_ack: str | None) -> list[HandoffStep]:
    """Every handoff check `l1_post.py --kind handoff --dry-run` would run, in
    its order, as it runs before the issue exists (harmonic-forge#1751 AC1).
    `_collect` them so one refusal names every problem."""
    # F1751 preclose pass 1: every check reads the handoff as the child l1-post
    # will, with its placeholders filled, so substitution cannot introduce a
    # refusal (a line starting `{ISSUE}.` becomes a numbered step) after creation.
    body = fill_issue_placeholders(body, _PRE_ISSUE_SENTINEL)
    common = {
        "reject_reserved_marker": lambda: reject_reserved_marker(body),
        # `substitute` in PRE_ISSUE: `_pre_placeholder` runs, never this form.
        "reject_unfilled_issue_placeholder": lambda: _pre_placeholder(body, pre, milestone_ack),
        "validate_sticky_wicket": lambda: fail("validate_sticky_wicket needs the issue"),
        "validate_lead": lambda: validate_lead("handoff", body),
        "issue_is_open": lambda: fail("issue_is_open needs the issue"),
        "branch_world_checks": lambda: fail("branch_world_checks has a pre-issue form only"),
    }

    def run_common(names) -> list[HandoffStep]:
        steps = (_pre_issue_step(name, body, pre, milestone_ack=milestone_ack,
                                 fallback=HandoffStep(name, common[name])) for name in names)
        return [step for step in steps if step is not None]

    return [*run_common(HANDOFF_HEAD),
            *handoff_steps(body, pre.repo, _handoff_args(
                issue=PRE_ISSUE_NUMBER, plan_first=plan_first, mutates_live=mutates_live,
                cross_repo=cross_repo, milestone_ack=milestone_ack), lambda: pre.labels,
                pre_issue=pre),
            *run_common(HANDOFF_TAIL), *run_common(HANDOFF_WORLD)]


def main() -> None:
    # harmonic-forge#1453: the pending plan keys are per run; a run that stopped
    # before its post must not hand its keys to the next run in this process.
    _UI_PLAN_TO_SETTLE.clear()
    # harmonic-forge#1293 survivor 3: no abbreviations, so `--ki sweep` never
    # posts as `--kind sweep` (the provenance step reads the literal `--kind`).
    parser = argparse.ArgumentParser(description="Validate and atomically post a Lane 1 claim", allow_abbrev=False)
    parser.add_argument("--repo")
    # harmonic-forge#1773: --issue, --sha and --branch are required by
    # `argument_problems`, not by argparse, so one refusal names them all. A
    # missing --kind is refused right after the parse, naming those three too.
    parser.add_argument("--issue", type=int, help="Required")
    # a private-repo incident: `rework` is a first-class kind, not a `discussion` a reader
    # has to interpret. Lane 1 asking Lane 2 for more work on a branch (a
    # rebase, a correction) previously had no kind of its own, so it posted as
    # `discussion` -- which `lane_state._Markers.newest()` excludes by design,
    # leaving the row still naming Lane 3. Inferring it from a discussion
    # instead was measured at 0/63 precision against this repo's own history:
    # every post-`l2.done` discussion on record is a closing note, a merge
    # confirmation, or a gate sign-off, not a request for work.
    #
    # No mandated heading -- that part of the original scoping holds. But it
    # now DOES carry a LEAD_FIELDS entry (a private-repo incident): see that dict's own
    # comment for why the "over-reach" reading this note used to give was
    # narrower than it looked.
    parser.add_argument("--kind", choices=("handoff", "ready-for-l3", "sweep", "ae", "ae-and-sweep", "rework",
                                           "carry-forward", "retest"), help="Required")
    # harmonic-forge#1247: a rework says whether it corrects the work or only rebases it.
    parser.add_argument("--rework-kind", choices=REWORK_KINDS)
    parser.add_argument(
        "--amendment", choices=pitch_receipt.AMENDMENTS, default=None,
        help="harmonic-forge#1426: a `rework --rework-kind correction` on a tooling-exception "
             "issue with a posted handoff declares itself `design` (needs a fresh pitch "
             "verdict, which the post consumes) or `wording`.")
    parser.add_argument("--sha", help="Required")
    parser.add_argument("--branch", help="Required")
    parser.add_argument("--file", type=Path, help="Body file for every --kind except ae-and-sweep")
    parser.add_argument("--ae-file", type=Path, help="AE body file, --kind ae-and-sweep only")
    parser.add_argument("--sweep-file", type=Path, help="Sweep body file, --kind ae-and-sweep only")
    parser.add_argument("--spec-comment", type=int,
                        help="The Lane 3 spec comment id: required for sweep / ae-and-sweep; for a "
                             "standalone ae, required once a sweep is on the SHA (harmonic-forge#1115)")
    # harmonic-forge#1036: the PASS a rebase of the gated change carries forward.
    parser.add_argument("--from-sha", default=None,
                        help="--kind carry-forward only: the SHA the Lane 3 PASS gated")
    parser.add_argument("--pass-comment", type=int, default=None,
                        help="--kind carry-forward only: the Lane 3 PASS comment id")
    # harmonic-forge#1694: the gate report a Retest ruling (R-0222) rules on.
    parser.add_argument("--gate-result", type=int, default=None,
                        help="--kind retest only (required there): the comment id of the issue's "
                             "newest Lane 3 gate report, verdict FAIL or BLOCKED, that the "
                             "operator ruled Retest; --sha must be the SHA it gated")
    parser.add_argument("--mutates-live", action="store_true")
    # a private-repo incident. Deliberately a required tri-state rather than a `store_true`
    # flag: `--plan-first` absent would be indistinguishable from
    # `--plan-first false`, and "the author did not answer" is exactly the
    # state this field exists to make impossible.
    parser.add_argument(
        "--plan-first", choices=("true", "false"), default=None,
        help="REQUIRED on --kind handoff (a private-repo incident). Declares Plan-First per "
             "R-0244's three triggers: Delegated Judgment Calls is non-'none'; "
             "the operation mutates git state or live data; or HITL said "
             "'Plan-first #N'. Only you can answer triggers 2 and 3 -- they "
             "are not in the handoff text and cannot be recovered downstream.",
    )
    parser.add_argument("--cross-repo", action="store_true")
    parser.add_argument(
        "--ack-overlap", default=None, metavar="REASON",
        help="Non-empty human justification to downgrade a genuine sibling-worktree "
             "overlap from a hard fail to a durable warning appended to the posted "
             "comment (a private-repo incident). Never a bare boolean escape hatch -- applies "
             "uniformly across every --kind; the flag itself already requires "
             "explicit human judgment to invoke, so no further per-kind gating.",
    )
    parser.add_argument(
        "--milestone-ack", default=None, metavar="REASON",
        help="Non-empty justification to post a handoff/rework for an issue "
             "outside the current release milestone (R-0404, harmonic-forge#1033). "
             "Written into the posted comment as a durable override.",
    )
    parser.add_argument(
        "--ack-no-pr-required", default=None, metavar="REASON",
        help="Non-empty human justification to downgrade the missing-open-PR "
             "refusal (a private-repo incident) from a hard fail to a durable warning "
             "appended to the posted comment -- for the rare case CI is "
             "deliberately not required before this gate. Never a bare "
             "boolean escape hatch.",
    )
    parser.add_argument(
        "--prod-run", default=None, metavar="SPEC",
        help="harmonic-forge#878 (R-0377): the ONE production run this AE authorizes, "
             "stamped into the AE's footer: script=scripts/1-<name>.py (dry run), "
             "script=scripts/1-<name>.py,apply, or count-label=<Label>. HRSE2's "
             "gate_production_run.py runs only an action an AE at the checked-out "
             "SHA declares this way, once. --kind ae / ae-and-sweep only.",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Run every refusal for this exact post, post nothing; a clean run admits "
             "the matching real post in this session (harmonic-forge#1115).",
    )
    # harmonic-forge#1115: --help is no longer this tool's preflight form (it
    # checked nothing about the post). The gate is a clean --dry-run of the same
    # post, enforced below once the repo and SHA are resolved.
    args, leftover = parser.parse_known_args()
    if args.kind is None:  # every other argument check depends on it
        missing = [f"--{name}" for name in ("issue", "kind", "sha", "branch") if getattr(args, name) is None]
        parser.error(f"the following arguments are required: {', '.join(missing)}"
                     + (f"; unrecognized arguments: {' '.join(leftover)}" if leftover else ""))
    # harmonic-forge#1544: a usage error of a real post stays unbound, so it is
    # recorded as `unparsed`, as when argparse refused it. A mistyped
    # --dry-run is one: the call it was meant to be never ran.
    if args.dry_run or not _usage_error(args, leftover):
        _dry_run_failures.bind(args)
        post_result.bind("l1-post", args.repo, args.issue, args.kind)
    _caller_path.resolve_args(args, 'file', 'ae_file', 'sweep_file')  # harmonic-forge#1117 AC2
    refuse_arguments(args, leftover)  # harmonic-forge#1773
    prod_run = None if args.prod_run is None else _prod_run.parse_spec(args.prod_run)

    # Resolve checkout identity only after the purely local argument-shape
    # guards above. Invalid invocations must fail without consulting git or
    # the onboarding manifest; valid invocations still resolve before any
    # repository-sensitive work.
    args.repo = resolve_repo(args.repo)
    repo = args.repo
    post_result.bind("l1-post", repo, args.issue, args.kind)
    # harmonic-forge#804: act as the repo's own registered account, before the
    # first `gh` call, so a client account's repo is reachable and a wrong
    # login refuses before anything is written.
    apply_project_identity(repo)
    sha = args.sha = resolve_sha(args.sha)
    if prod_run and "script" in prod_run:
        _refuse_script_contract(prod_run["script"], sha)
    if not args.dry_run:
        # harmonic-forge#1115: the real post needs a clean dry run of this exact
        # post in this session. The dry run itself is never gated.
        refusal = _preflight.require("tools/gh/l1_post.py", sys.argv[1:], _dry_run_command())
        if refusal:
            fail(refusal)

    if args.kind == "ae-and-sweep":
        # harmonic-forge#381: AE and the gate-readiness sweep as one atomic
        # action -- four recorded incidents (a private-repo incident, a private-repo incident, H306/H308,
        # H231/H1221) of AE posted with the sweep never landing in the same
        # turn. Both bodies are read and validated BEFORE either is posted
        # (AC3): a malformed sweep must never leave a bare AE standing from
        # a validation failure alone.
        ae_body = regular_body(args.ae_file)
        sweep_body = regular_body(args.sweep_file)
        spec_once = _once(lambda: _spec_body(repo, args.spec_comment, args.issue))
        # harmonic-forge#1017: every fast-stage validator runs and refuses once.
        # harmonic-forge#472 on both halves, before either is posted: the
        # atomic-pair guarantee above is exactly why a lead check on only one
        # of them would be worse than none — a sweep refused after the AE
        # landed leaves the bare AE this branch exists to prevent.
        merged_readonly_once = _once(lambda: merged_readonly_ae(
            ae_body, sha, spec_once, prod_run, args.ack_no_pr_required))
        _collect([
            # Collected, so a reserved marker never hides the other refusals (F1115 AC1).
            lambda: reject_reserved_marker(ae_body),
            lambda: reject_reserved_marker(sweep_body),
            lambda: reject_unfilled_issue_placeholder(ae_body),  # harmonic-forge#1504
            lambda: reject_unfilled_issue_placeholder(sweep_body),
            lambda: validate_sticky_wicket(repo, args.issue, kind=args.kind, sha=sha,
                                       rework_kind=args.rework_kind),  # harmonic-forge#997
            lambda: validate_ae(ae_body, repo, args.issue),
            lambda: validate_grant_ae(ae_body, repo, args.issue, sha, args.ack_no_pr_required),
            # harmonic-forge#1494: a claimed post-merge read-only AE that does not qualify.
            lambda: validate_merged_readonly_ae(ae_body, sha, spec_once, prod_run, args.ack_no_pr_required),
            lambda: validate_auto_ae(ae_body, sweep_body, repo, args.issue, sha, args.spec_comment,
                                     bool(prod_run), args.ack_no_pr_required),
            lambda: validate_lead("ae", ae_body),
            lambda: validate_lead("sweep", sweep_body),
            lambda: validate_sweep(sweep_body, spec_once(), repo, args.issue),
            lambda: validate_sweep_script_reads(sweep_body, spec_once()),  # harmonic-forge#2007
            # harmonic-forge#1640: a production run's sweep is Tier P, refused before either posts.
            *([lambda: validate_prod_run_sweep_tier(sweep_body)] if prod_run else []),
            lambda: validate_lane3_env(sweep_body, spec_once(), repo, sha),  # harmonic-forge#1218/#1380
            lambda: validate_ae_by_name(spec_once(), ae_body, sweep_body),  # harmonic-forge#1179
            lambda: validate_ae_external_calls(  # F1115 AC9: live cases only
                ae_body, sweep_external_calls(sweep_body, spec_live_ids(spec_once()),
                                              spec_is_tier_p(spec_once()))),
            *(_publish_checks(repo, args.issue, "ae", sha, args.branch, ack_overlap=args.ack_overlap,
                              ack_no_pr_required=args.ack_no_pr_required,
                              grant_on_main=grant_on_main(ae_body, sha),
                              merged_readonly=merged_readonly_once(), prod_run=prod_run)
              if args.dry_run else []),
        ])
        if args.dry_run:
            # The sweep half's publish checks (world checks) are the AE half's,
            # same repo/issue/SHA/branch/ack, so they are not run twice.
            _dry_run_clean(args.kind, repo, args.issue, sha)
            return

        post_result.bind("l1-post", repo, args.issue, "ae")
        ae_url, ae_id = post_kind(repo, args.issue, "ae", ae_body, sha, args.branch,
                                  ack_overlap=args.ack_overlap, ack_no_pr_required=args.ack_no_pr_required,
                                  grant_on_main=grant_on_main(ae_body, sha),
                                  merged_readonly=merged_readonly_once(), prod_run=prod_run)
        print(f"[l1-post] AE posted {ae_url}")
        post_result.posted(ae_id, ae_url)
        post_result.bind("l1-post", repo, args.issue, "sweep")
        record_queue_candidate(repo, args.issue, "ae")
        try:
            sweep_url, sweep_id = post_kind(repo, args.issue, "sweep", sweep_body, sha, args.branch, ack_overlap=args.ack_overlap)
        except BaseException:
            # AC2: both bodies already passed validation together, so a
            # failure here is a posting-time fault (network, GitHub API,
            # comment-target mismatch, an interrupt, a full /tmp -- anything,
            # not just fail()'s SystemExit), not a content defect. Rolling
            # back the AE would delete a real, valid attestation from a
            # permanent record purely to paper over a transient failure.
            # Fail loud and explicit instead: the AE stands, the sweep is
            # owed, and this is the one state check_lane3_ready.py cannot
            # see on its own (an AE with no sweep at all looks identical
            # to "sweep not started yet").
            #
            # NOT advised here: resubmitting AE. Preclose review
            # (harmonic-forge#381) found the read-back verification inside
            # comment_body() can independently fail AFTER a successful POST
            # -- so "the sweep failed to post" is not always true; sometimes
            # it posted and only the verification failed. Suggesting a
            # second AE in that case creates a real duplicate that
            # check_lane3_ready.py's strict sweep>ae ordering then blocks on
            # (the new AE postdates the genuine sweep already on the
            # thread). Check the thread before acting, don't guess.
            print(
                f"[l1-post] AE posted ({ae_url}) but the sweep raised an error -- "
                "check the issue thread FIRST: the sweep comment may have "
                "actually posted and only its own verification failed (this "
                "is not always a transport failure). If no sweep comment is "
                "present, post one with `--kind sweep --spec-comment "
                f"{args.spec_comment}`. Do not resubmit the AE without "
                "checking -- a duplicate AE postdating a real sweep blocks "
                "check_lane3_ready.py.",
                file=sys.stderr,
            )
            raise
        print(f"[l1-post] sweep posted {sweep_url}")
        post_result.posted(sweep_id, sweep_url)
        #: The candidate this leaves recorded is "sweep" -- the LAST kind
        #: posted in this atomic pair, and the one both QUEUE_KINDS["l3"]
        #: and a human reading the thread would treat as the current state
        #: of this issue's Lane 3 request. The "ae" record two lines above
        #: is superseded by this one on the same issue's single candidate
        #: file (harmonic-forge#691 AC3') the instant this line runs.
        record_queue_candidate(repo, args.issue, "sweep")
        return

    body = regular_body(args.file)
    # harmonic-forge#1017: the same validators in the same order, every one run,
    # one refusal naming all of them. The reserved-marker check is collected
    # too, so it never hides the others (harmonic-forge#1115 AC1).
    steps = [lambda: reject_reserved_marker(body),
             lambda: reject_unfilled_issue_placeholder(body)]  # harmonic-forge#1504
    labels_once = _once(lambda: issue_labels(repo, args.issue))
    if args.kind == "handoff":
        # harmonic-forge#1751: the one handoff step list, shared with the
        # pre-issue run of `gh_issue.py --handoff-file`.
        steps += handoff_steps(body, repo, args, labels_once)
    if args.kind == "rework":
        steps.append(lambda: validate_milestone_current(repo, args.issue, args.kind, args.milestone_ack))
        if args.rework_kind == "correction":
            steps.append(lambda: validate_correction_amendment(repo, args.issue, labels_once(),
                                                              args.amendment))
        if args.rework_kind == "rebase":
            steps.append(lambda: validate_rebase_reason(body, args.issue, args.branch))
    if args.kind in STICKY_CHECKED_KINDS:
        steps.append(lambda: validate_sticky_wicket(repo, args.issue, kind=args.kind, sha=sha,
                                       rework_kind=args.rework_kind))
    steps.append(lambda: validate_lead(args.kind, body))
    if args.kind == "retest":
        steps.append(lambda: validate_retest_ruling(body))  # harmonic-forge#1694 AC2
        steps.append(lambda: refuse_retest(repo, args.issue, args.gate_result, sha))
    if args.kind == "sweep":
        spec_once = _once(lambda: _spec_body(repo, args.spec_comment, args.issue))
        steps.append(lambda: validate_sweep(body, spec_once(), repo, args.issue))
        steps.append(lambda: validate_sweep_script_reads(body, spec_once()))  # harmonic-forge#2007
        steps.append(lambda: validate_lane3_env(body, spec_once(), repo, sha))  # harmonic-forge#1218/#1380
        # harmonic-forge#1115 AC9: its live cases' calls equal the newest AE's field on this SHA.
        steps.append(lambda: validate_sweep_against_posted_ae(
            repo, args.issue, sha, body, spec_live_ids(spec_once()), spec_is_tier_p(spec_once())))
        # harmonic-forge#1640: one thread read shared by the by-name step and
        # the production-run tier step, so the sweep adds no comments GET.
        import check_lane3_ready
        comments_once = _once(lambda: check_lane3_ready.fetch_comments(repo, args.issue))
        # harmonic-forge#1179: the sweep always has the spec, so a first AE
        # posted without --spec-comment cannot skip the by-name check here.
        steps.append(lambda: validate_ae_by_name(
            spec_once(), _newest_in(comments_once(), sha, "ae") or "", body))
        steps.append(lambda: validate_sweep_after_prod_run_ae(comments_once(), sha, body))
    # harmonic-forge#1494: a standalone AE has the spec only with --spec-comment.
    ae_spec_once = _once(lambda: _spec_body(repo, args.spec_comment, args.issue) if args.spec_comment else None)
    merged_readonly_once = _once(lambda: args.kind == "ae" and merged_readonly_ae(
        body, sha, ae_spec_once, prod_run, args.ack_no_pr_required))
    if args.kind == "ae":
        steps += [
            lambda: validate_ae(body, repo, args.issue),
            lambda: validate_grant_ae(body, repo, args.issue, sha, args.ack_no_pr_required),
            lambda: validate_merged_readonly_ae(body, sha, ae_spec_once, prod_run, args.ack_no_pr_required),
            lambda: validate_auto_ae(body, None, repo, args.issue, sha, args.spec_comment,
                                     bool(prod_run), args.ack_no_pr_required),
            # harmonic-forge#1179 AC3: a standalone AE after a sweep on this SHA
            # would leave the newest sweep before it (R-0208).
            lambda: refuse_orphan_ae(repo, args.issue, sha),
            # harmonic-forge#1115 AC9: the field is required; equals the newest sweep on this SHA.
            lambda: validate_ae_external_calls(
                body, _latest_sweep_calls(repo, args.issue, sha, args.spec_comment)),
        ]
        if args.spec_comment:
            steps.append(lambda: validate_ae_by_name(
                _spec_body(repo, args.spec_comment, args.issue), body, None))
    if args.dry_run:
        if args.kind == "carry-forward":
            steps.append(lambda: refuse_carry_forward(_carry_forward.validate(
                repo, args.issue, args.pass_comment, args.from_sha, sha, args.branch)))
        steps += _publish_checks(
            repo, args.issue, args.kind, sha, args.branch, ack_overlap=args.ack_overlap,
            ack_no_pr_required=args.ack_no_pr_required,
            grant_on_main=(args.kind == "ae" and grant_on_main(body, sha)),
            merged_readonly=merged_readonly_once(), prod_run=prod_run)
        if args.kind == "ready-for-l3":
            # harmonic-forge#1134 AC3: the dry run runs (or reuses) the check
            # the real post runs, so a clean dry run predicts the real post.
            steps.append(lambda: _dry_run_check(sha, args.branch))
    _collect(steps)
    if args.dry_run:
        _dry_run_clean(args.kind, repo, args.issue, sha)
        return
    if args.kind == "carry-forward":
        # harmonic-forge#1036: every live check, all named, before anything posts.
        refuse_carry_forward(_carry_forward.validate(
            repo, args.issue, args.pass_comment, args.from_sha, sha, args.branch))
    if args.kind == "handoff":
        settle_ui_plans(repo, args.issue)  # harmonic-forge#1453 change 1

    url, comment_id = post_kind(
        repo, args.issue, args.kind, body, sha, args.branch,
        ack_overlap=args.ack_overlap, is_handoff_extra_checks=(args.kind == "handoff"),
        plan_first=(args.plan_first == "true"), ack_no_pr_required=args.ack_no_pr_required,
        grant_on_main=(args.kind == "ae" and grant_on_main(body, sha)),
        merged_readonly=merged_readonly_once(), prod_run=prod_run,
        milestone_ack=args.milestone_ack, carry_forward=(
            (args.from_sha, args.pass_comment) if args.kind == "carry-forward" else None),
        labels=(labels_once() if args.kind == "handoff" else None),
        rework_kind=args.rework_kind, amendment=args.amendment,
        retest_gate=(args.gate_result if args.kind == "retest" else None),
    )
    print(f"[l1-post] posted and refetched {url}")
    post_result.posted(comment_id, url)
    record_queue_candidate(repo, args.issue, args.kind)


if __name__ == "__main__":
    post_result.run("l1-post", lambda: _dry_run_failures.run(main, resolve_repo))
