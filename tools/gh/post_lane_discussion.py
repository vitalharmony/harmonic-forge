#!/usr/bin/env python3
"""Post an attested lane comment through the same safe transport boundary,
tagging the posting session's LANE (harmonic-forge#193).

Originally Lane-1-exclusive (post_lane1_discussion.py); now available to
Lane 2/3 sessions too (post-#190/#191), so the marker records which LANE
actually posted rather than always implying Lane 1 authorship.

harmonic-forge#473 — this is also the emitter for Lane 3's two artifacts.

Every other gate-phase artifact (`ae`, `sweep`, `ready-for-l3`, the
L2S/L2D/L2B family -- L2P was retired at harmonic-forge#583) has an emitter that stamps a `kind=` footer. Lane 3's
Test Spec and Gate Results — the two comments that decide whether a gate
passed — went out through this script, which stamped `kind=discussion` on
everything. So the premise both a private-repo incident and harmonic-forge#472 measured
("no footer") was very slightly wrong in a way that made the fix smaller
than either expected: the footer was there and **misdeclared its kind**.
There was never a missing emitter, only a missing argument.

That is also why this is not a new `l3_post.py`. A second script would
duplicate this transport, this LANE tagging, and this reserved-marker
guard, and the two would drift — the failure a private-repo incident exists to fix, one
protocol concept with two implementations.
"""

import argparse
import hashlib
import json
import os
import re
import shlex
import sys
from pathlib import Path

# harmonic-forge#504's check is PLATFORM work — every repo's Lane 3 posts
# through this path, and a copy per repo is what drifts. Imported from the
# forge checkout rather than vendored, the same way the rules are.
_FORGE_ROOT = Path(__file__).resolve().parents[2]
_FORGE = _FORGE_ROOT / "tools" / "gh"
if _FORGE.is_dir():
    sys.path.insert(0, str(_FORGE))

from gate_ci import check_gate_result, gated_sha, lane3_artifact, looks_like_a_gate_report, may_be_a_gate_report, merged_readonly_lines, verdict_of

# harmonic-forge#791: the one definition of "this round is approved", shared
# with `lane3-begin` so the gate cannot start, and a PASS cannot be posted, on
# different rules.
import check_lane3_ready

# harmonic-forge#947: auto-AE reads the spec's tier with this parser, so the
# poster checks with the same one and the two cannot drift.
from _auto_ae import _P_TOKEN, declared_tier, p_vetoed
import _caller_path
import _preflight  # (harmonic-forge#1920)

# harmonic-forge#1342 (final reforge, operator ruling "2 yes", 2026-11-13): a
# Lane 3 spec carries exactly one fenced `lane3-spec` JSON block, parsed
# strictly. Markdown is never parsed for case structure; the block is the
# contract, and Lane 3 runs what it lists.
_BLOCK_OPEN = "```lane3-spec"
_BLOCK_CLOSE = "```"
_CASE_ID = re.compile(r"TC\d+[a-z]?")
_EXACT_TC_HEAD = re.compile(r"(?m)^###[ \t]+(TC\d+[a-z]?)\b")
#: Graph access is any bolt/neo4j URI, including the `+s` and `+ssc` forms
#: (2026-11-13 ruling).
_GRAPH_URI = re.compile(r"(?i)\b(?:bolt|neo4j)(?:\+ssc|\+s)?://\S+")
_TOP_KEYS = {"graph", "cases"}
_CASE_KEYS = {"id", "run", "helpers"}


def _testplan_root() -> Path | None:
    """Lane 3's write root, derived as `block_lane1_status_claims` derives it."""
    settings = str(_FORGE_ROOT / "tools" / "settings")
    if settings not in sys.path:
        sys.path.insert(0, settings)
    import roots
    return roots.under_projects("testplan", resolved=True)


#: harmonic-forge#2007: a helper path the sweep's unquoted ``Ran: `cat <path>` ``
#: line can run as written (`#` is safe mid-word).
_SHELL_SAFE_PATH = re.compile(r"[A-Za-z0-9_./#@%+=:,-]+")


def _helper_problems(label: str, helpers: object) -> list[str]:
    """harmonic-forge#2007: each declared helper is an absolute path naming an
    existing regular file under the testplan root, so the sweep can be held to
    reading it. The root is looked up only when a helper is declared."""
    if not isinstance(helpers, list) or not all(isinstance(h, str) for h in helpers):
        return [f"{label}: `helpers` must be a list of path strings"]
    if not helpers:
        return []
    root = _testplan_root()
    if root is None:
        return [f"{label}: the testplan root cannot be resolved, so its helpers cannot be checked"]
    problems = []
    for helper in helpers:
        if not os.path.isabs(helper):
            problems.append(f"{label}: helper {helper!r} is not an absolute path")
            continue
        if os.path.normpath(helper) != helper:
            # pathlib normalizes a trailing `/`, `/.`, `..` and `//` away; the sweep's
            # `cat` line uses the path as declared, so it must already be normal.
            problems.append(f"{label}: helper {helper} is not a normalized path "
                            f"(write it as {os.path.normpath(helper)})")
            continue
        if not _SHELL_SAFE_PATH.fullmatch(helper):
            problems.append(f"{label}: helper {helper!r} needs shell quoting; the sweep's "
                            "unquoted `cat` line could not run it")
            continue
        try:
            resolved = Path(helper).resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            problems.append(f"{label}: helper {helper} is not an existing regular file")
            continue
        try:
            resolved.relative_to(root)
        except ValueError:
            problems.append(f"{label}: helper {helper} is not under {root}")
            continue
        if not resolved.is_file():
            problems.append(f"{label}: helper {helper} is not an existing regular file")
    return problems


def _spec_block(body: str) -> tuple[str | None, str | None]:
    """The one `lane3-spec` block's text, or (None, why). Raw line scan: an
    opener is exactly the fence line at column 0, so no comment or other fence
    can hide or fake it."""
    lines = body.split("\n")
    opens = [i for i, line in enumerate(lines) if line.rstrip() == _BLOCK_OPEN]
    if not opens:
        return None, "the spec has no ```lane3-spec block"
    if len(opens) > 1:
        return None, f"the spec has {len(opens)} ```lane3-spec blocks; it needs exactly one"
    start = opens[0] + 1
    close = next((i for i in range(start, len(lines)) if lines[i].rstrip() == _BLOCK_CLOSE), None)
    if close is None:
        return None, f"the ```lane3-spec block opened at line {opens[0] + 1} is never closed"
    return "\n".join(lines[start:close]), None


_MAX_BLOCK = 64 * 1024


def _no_dup(pairs: list) -> dict:
    keys = [k for k, _ in pairs]
    dup = next((k for k in keys if keys.count(k) > 1), None)
    if dup is not None:
        raise ValueError(f"duplicate key {dup!r}")
    return dict(pairs)


def _no_constant(name: str):
    raise ValueError(f"{name} is not allowed")


def _nonblank(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def spec_structure_problems(body: str) -> list[str]:
    """Every structure problem in a Lane 3 spec (harmonic-forge#1342), or []."""
    tier = declared_tier(body)
    text, why = _spec_block(body)
    if why:
        return [why]
    if len(text.encode("utf-8")) > _MAX_BLOCK:
        return [f"the ```lane3-spec block is over {_MAX_BLOCK // 1024} KiB"]
    try:
        spec = json.loads(text, object_pairs_hook=_no_dup, parse_constant=_no_constant)
    except RecursionError:
        return ["the ```lane3-spec block is nested too deeply"]
    except ValueError as exc:
        return [f"the ```lane3-spec block is not valid JSON ({exc})"]
    if not isinstance(spec, dict):
        return ["the ```lane3-spec block must be a JSON object"]
    problems: list[str] = []
    unknown = sorted(set(spec) - _TOP_KEYS)
    if unknown:
        problems.append(f"the ```lane3-spec block has unknown keys: {', '.join(unknown)}")
    cases = spec.get("cases")
    import ae_by_name
    ids: list[str] = []
    canonical_ids: set[str] = set()
    if not isinstance(cases, list) or not cases:
        problems.append("`cases` must be a non-empty list of {\"id\": \"TC<n>\", \"run\": \"<command>\", "
                        "\"helpers\": [<absolute testplan paths>]}")
        cases = []
    for index, case in enumerate(cases, 1):
        label = case.get("id") if isinstance(case, dict) and isinstance(case.get("id"), str) \
            else f"case {index}"
        if not isinstance(case, dict) or set(case) != _CASE_KEYS \
                or not isinstance(case["id"], str) or not isinstance(case["run"], str):
            problems.append(f"{label}: a case is exactly {{\"id\": \"TC<n>\", \"run\": \"<command>\", "
                            "\"helpers\": [<absolute testplan paths>]}, id and run strings; add "
                            "\"helpers\": [] when the case runs no testplan file (harmonic-forge#2007)")
            continue
        problems.extend(_helper_problems(label, case["helpers"]))
        if not _CASE_ID.fullmatch(case["id"]):
            problems.append(f"{label}: the id must read TC<n>")
        if not _nonblank(case["run"]):
            problems.append(f"{label}: `run` must be a non-blank command")
        canonical = ae_by_name.canonical_id(case["id"])
        if case["id"] in ids or canonical in canonical_ids:
            # harmonic-forge#2007: TC1 and TC01 are one case to the sweep.
            problems.append(f"{label}: duplicate case id")
        ids.append(case["id"])
        canonical_ids.add(canonical)
    for head in _EXACT_TC_HEAD.finditer(body):
        if head.group(1) not in ids:
            problems.append(f"the prose heading `### {head.group(1)}` has no case in the "
                            "```lane3-spec block")
    runs = [c["run"] for c in cases if isinstance(c, dict) and _nonblank(c.get("run"))]
    if "graph" not in spec:
        if tier in ("W", "P"):
            problems.append(f"Write tier {tier} needs a `graph` key: {{\"provision\", \"uri\"}}"
                            + (" or {\"none\": \"<reason>\"}" if tier == "W" else ""))
        return problems
    graph = spec["graph"]
    if not isinstance(graph, dict) or set(graph) not in ({"provision", "uri"}, {"none"}):
        problems.append("`graph` is exactly {\"provision\", \"uri\"} or {\"none\": \"<reason>\"}")
        return problems
    if "none" in graph:
        if not _nonblank(graph["none"]):
            problems.append("`graph: none` needs a non-blank reason string")
            return problems
        if tier == "P":
            problems.append("Write tier P refuses `graph: none`: a production case names its graph")
        elif tier == "W":
            if any(_GRAPH_URI.search(r) for r in runs):
                problems.append("`graph: none` is declared but a case's `run` names a graph URI "
                                "(bolt/neo4j)")
        return problems
    if not _nonblank(graph["provision"]):
        problems.append("`graph.provision` must be a non-blank command")
    if not (isinstance(graph["uri"], str) and _GRAPH_URI.fullmatch(graph["uri"].strip())):
        problems.append("`graph.uri` must be a bolt/neo4j URI")
    return problems


def require_spec_structure(body: str) -> None:
    """harmonic-forge#1342: refuse a Lane 3 spec without one well-formed
    `lane3-spec` JSON block."""
    problems = spec_structure_problems(body)
    if problems:
        print("[post-comment] refused: the Lane 3 spec structure is incomplete "
              "(harmonic-forge#1342): " + "; ".join(problems) + ".", file=sys.stderr)
        raise SystemExit(2)


def require_ae_by_name(body: str) -> None:
    """harmonic-forge#1179 AC1: the spec's `**AE by name:**` line parses, with
    the same grammar l1_post re-applies at AE time (`ae_by_name.py`)."""
    import ae_by_name
    try:
        ae_by_name.parse_spec(body)
    except ae_by_name.ByNameError as exc:
        print(f"[post-comment] refused: {exc}; a Lane 3 spec carries at most one line, "
              "`**AE by name:** none` or `**AE by name:** TC1: <what>; TC2: <what>` "
              "(harmonic-forge#1179).", file=sys.stderr)
        raise SystemExit(2)


def require_write_tier(body: str, body_len: int | None = None) -> None:
    """Refuse a Lane 3 spec with no single unfenced `Write tier: R|W|P` line,
    and an R or W spec that auto-AE's Tier P veto would refuse anyway."""
    tier = declared_tier(body)
    if tier is None:
        print("[post-comment] refused: the Lane 3 spec has no single unfenced "
              "`Write tier: R|W|P` declaration (none, or two that disagree). Add one "
              "line, e.g. `Write tier: W`, naming the ceiling of every case's tier "
              "(harmonic-forge#947; auto-AE reads it from the spec).", file=sys.stderr)
        raise SystemExit(2)
    # harmonic-forge#1173: the veto is auto-AE's own predicate, never a list of
    # spellings, so a negation ("No Tier P.") is refused here, where Lane 3 can
    # reword it, instead of silently costing an operator AE later.
    if tier in ("R", "W") and p_vetoed(body):
        match = _P_TOKEN.search(body)
        at = repr(body[max(0, match.start() - 30):match.end() + 10]) if match else "(a quoted --tier p)"
        where = ("the footer (from --tc-classes or --ack-no-pr-required)"
                 if match and body_len is not None and match.start() >= body_len else "the spec")
        print(f"[post-comment] refused: the Lane 3 spec declares Write tier {tier} but "
              f"{where} contains a standalone capital P, near {at}. Auto-AE refuses any such "
              "spec. Remove every standalone P: write \"no production writes\", not "
              "\"No Tier P\" (harmonic-forge#1173).", file=sys.stderr)
        raise SystemExit(2)

# harmonic-forge#691 (AC1'). This is the THIRD marker-posting tool -- the
# one the pre-rescope design missed, despite it being the actual path
# Lane 2's own guard routes `plan` postings through (`reject_plan_as_
# discussion` below refuses a `plan` posted through any OTHER path). The
# writer is core (harmonic-forge#1593), so it is imported unconditionally.
import candidate_store

# harmonic-forge#1103: `lane_comment_grammar` supplies the recognizer both belt
# channels use, so the candidate store records a gate report under the kind
# the belt reads it as. Imported unguarded (preclose pass 2, R-0381): a
# missing module must fail loudly, not silently drop the kind upgrade.
import lane_comment_grammar

def candidate_kind(kind: str, body: str) -> str:
    """The kind to record in the belt candidate store (harmonic-forge#1103).

    `kind` is the footer kind, `discussion` by default, and
    `belt_candidates.read_candidates` drops a `discussion` candidate for every
    lane, so a Lane 3 FAIL posted through `mise run lane-comment` reached no
    lane. A body `watch_lane_posts._is_gate_report` recognizes is recorded as
    `gate-result`; anything else keeps `kind` unchanged. The heading may sit anywhere in the body, below prose,
    as `gate_ci.looks_like_a_gate_report` (the PASS gate's own recognizer)
    accepts it; a quoted or fenced gate heading is not a gate report
    (`_strip_quoted`)."""
    if (lane_comment_grammar._is_gate_report(kind, body)
            or looks_like_a_gate_report(lane_comment_grammar._strip_quoted(body))):
        return "gate-result"
    return kind

from l1_post import (
    comment_body, fail, regular_body, reject_reserved_marker, resolve_repo, run,
    apply_project_identity, validate_lead, _afk_toggle, issue_labels,
)
import pitch_receipt
import post_result  # (harmonic-forge#2183: the JSON line per outcome)

#: The kinds this script may stamp. `discussion` is the default and the
#: pre-harmonic-forge#473 behaviour, so every existing caller — the
#: `lane-comment` mise task, every lane session that invokes it — keeps
#: working unchanged and unrewritten.
KINDS = ("discussion", "plan", "spec", "gate-result")

#: The heading each artifact must carry, as the cross-check. Same posture
#: a private-repo incident established for the other kinds: the footer is the authority
#: because this script only stamps it after validating; the heading is the
#: cross-check, and a disagreement is refused here rather than reported
#: downstream. `l1_post.py`'s `AE_HEADING`/`SWEEP_HEADING` are the pattern.
#:
#: `Lane 3 Gate Results` deliberately does NOT require PASS/FAIL in the
#: heading: `lane_state.py` reads the verdict from it, but a BLOCKED gate
#: is a legitimate third outcome that names neither, and refusing to post
#: one would push Lane 3 back to the untyped `discussion` path — the exact
#: hole this closes.
KIND_HEADING = {
    # harmonic-forge#618. Either spelling: `## Plan — H<N>` is what Lane 2
    # actually writes, `## L2S` is what `l2_post.py` stamps. Both are plans;
    # requiring one would just move the bypass.
    "plan": re.compile(r"(?im)^#{1,4}[ \t]*(?:Plan\b|L2S\b)"),
    "spec": re.compile(r"(?im)^#{1,4}[ \t]*Lane 3 Test Spec\b"),
    "gate-result": re.compile(r"(?im)^#{1,4}[ \t]*Lane 3 Gate Results\b"),
}

#: Marker-shaped headings, mirrored from `lane_state.py`'s own scan rather
#: than invented here — if that module learns to read a new heading, this
#: guard has to learn it in the same commit or the guard is a fiction.
QUOTABLE_MARKERS = re.compile(
    r"(?m)^#{1,4}[ \t]*(?:L[123][PDSFB]\b"
    r"|Lane 3 (?:Test Spec|Gate Results)\b"
    r"|AE\b"
    r"|Gate-readiness sweep\b"
    r"|Handoff\b)")

_FENCE = re.compile(r"```.*?```", re.S)


def resolve_body_path(path: Path) -> Path:
    """Resolve a body path against the invoking repo, never the platform repo."""
    if path.is_file():
        return path
    caller_root = os.environ.get("LANE_TRANSPORT_CALLER_ROOT")
    if caller_root:
        repo_root = Path(caller_root)
    else:
        top = run("git", "rev-parse", "--show-toplevel", cwd=Path.cwd())
        repo_root = (Path(top.stdout.strip()) if top.returncode == 0 and top.stdout.strip()
                     else _FORGE_ROOT)
    candidate = repo_root / path
    if candidate.is_file():
        return candidate
    raise SystemExit(
        f"--file not found: {path}\n"
        f"  tried: {path.resolve()}\n"
        f"     and: {candidate}\n"
        "Pass an absolute path — the working directory is not stable "
        "between tool calls."
    )


def _executable(body: str) -> str:
    """The body as `lane_state.py` will read it: fenced blocks removed.

    a private-repo incident strips fences before every marker scan, so a marker inside a
    fence is already inert. Measuring that rather than assuming it is what
    made this guard's shape obvious — see the docstring on
    `reject_quoted_markers`.
    """
    return _FENCE.sub("", body)


def reject_quoted_markers(kind: str, body: str) -> None:
    """Refuse evidence that quotes a marker-shaped heading unfenced.

    **Measured against the merged a private-repo incident, not assumed.** Four shapes,
    same parser:

        quoted inside a FENCE                -> inert, no transition
        quoted inside <details>, unfenced    -> masked ONLY if the host
                                                comment carries a marker of
                                                the same class already
        quoted inside <details>, blockquoted -> same
        an `## L2B` quoted inside <details>  -> **forges a transition**

    So `<details>` does not hide anything: harmonic-forge#472 requires
    evidence to be retained verbatim inside a collapsed block, and a
    collapsed block is not a fence. The residual hazard is narrower than
    "any quoted marker forges a state" — it is a quoted marker of a class
    the host comment does not itself carry, which is exactly the case a
    gate report quoting a prior round's `L2B` or `L3S` hits.
    A quoted *footer* is already refused outright by
    `reject_reserved_marker`, so only headings need this.

    **Refuse rather than auto-fence.** Rewriting a lane's evidence to make
    it parse is the shape of fix that silently changes what a gate report
    says it observed; `l1_post.py` refuses malformed sweeps rather than
    repairing them, and this follows that. The author fences the quote,
    which is one edit and leaves the evidence verbatim inside the fence.
    """
    if kind == "discussion":
        # Ordinary discussion carries no marker of its own, so a quoted one
        # would forge a transition here too. But `lane-comment` is also how
        # every lane quotes a thread back at itself, and retrofitting a
        # refusal onto the general-purpose path is a scope this issue does
        # not have. Recorded as a known gap rather than half-closed.
        return
    stripped = _executable(body)
    own = KIND_HEADING[kind].search(stripped)
    extra = [m for m in QUOTABLE_MARKERS.finditer(stripped)
             if not (own and m.start() == own.start())]
    if extra:
        quoted = ", ".join(sorted({m.group(0).strip() for m in extra}))
        fail(
            f"--kind {kind} body quotes marker-shaped heading(s) outside a "
            f"fenced block: {quoted} (harmonic-forge#473). `lane_state.py` "
            "strips fences before every marker scan but does NOT strip "
            "`<details>`, so a collapsed evidence block still forges a state "
            "transition. Wrap the quoted heading in a ``` fence — the "
            "evidence stays verbatim and becomes inert."
        )


#: A Lane 2 plan headed `## Plan — H1234`. Anchored to the first line, because
#: a comment that merely DISCUSSES a plan legitimately says the word.
#: Anchored to the first line, because a comment that merely DISCUSSES a plan
#: legitimately says the word. Both spellings, per KIND_HEADING["plan"]:
#: `## Plan — H<N>` is what Lane 2 writes by hand, `## L2S` is what
#: `l2_post.py` stamps. harmonic-forge#618's preclose finding: keying on one
#: of them only moves the bypass rather than closing it.
_PLAN_HEADING_RE = re.compile(r"\A\s*#{1,4}\s*(?:Plan\b|L2S\b)", re.I)

#: A `Next` line that hands the next step to Lane 3 (harmonic-forge#1388).
#: Modelled on `l1_post.LEAD_LABEL` (the repo's own definition of a labelled
#: lead line): case-insensitive, any bold or colon spelling (`**Next:**`,
#: `**Next**:`, `Next:`), an optional bullet, optional indentation and bold
#: around `Lane 3`. Only how the line BEGINS is read, so a phrasing like
#: `**Next:** back to Lane 3.` is not caught, which the issue accepts.
_NEXT_LANE3_RE = re.compile(
    r"(?im)^[ \t]*(?:[-*+][ \t]+)?\**[ \t]*Next[ \t]*\**[ \t]*:[ \t*]*Lane[ \t]+3\b")


def reject_plan_as_discussion(kind: str, body: str) -> None:
    """Refuse a Lane 2 plan posted as `kind=discussion` (harmonic-forge#618).

    Measured live 2026-09-10: four Plan-First plans -- a private-repo incident, #1662, #1663,
    #1771 -- went out through this script headed `## Plan — H####` and stamped
    `kind=discussion; posted-by=LANE2`. All four then sat unactioned until Lane
    2 asked Lane 1 why it kept ignoring them.

    Nothing was going to find them. `discussion` was deliberately removed from
    `QUEUE_KINDS["l2"]` on a measurement of 63 issues whose newest marker was a
    `discussion`, **none actionable** -- so a plan wearing that kind is
    invisible to every bounded queue, by design and for good reason. Lane 1's
    belt is worktrees-first and a Plan-First issue has no worktree until the
    plan is approved. Two correct mechanisms, and the plan fell between them
    because it was mislabelled at the source.

    This is the same defect harmonic-forge#473 fixed for Lane 3: this very
    script stamped `kind=discussion` on Test Specs and Gate Results too, and
    the fix was "there was never a missing emitter, only a missing argument."
    Same again, for Lane 2's plans.

    **Refuse rather than rewrite.** Silently restamping the kind would change
    what the thread records about who declared what -- the shape of fix
    `reject_quoted_markers` above already rejects for the same reason.
    """
    if kind != "discussion" or not _PLAN_HEADING_RE.match(body):
        return
    fail(
        "This looks like a Lane 2 plan (first line is a `## Plan` heading) but "
        "it is being posted as `kind=discussion`.\n\n"
        "  `discussion` is deliberately NOT queue-eligible -- 63 issues were "
        "measured whose newest marker was a discussion and none were "
        "actionable -- so a plan posted this way is invisible to Lane 1's "
        "inbound queue and to the belt. Four plans stalled exactly this way "
        "(harmonic-forge#618).\n\n"
        "  Post it with `--kind plan`, which stamps a queue-eligible marker:\n"
        "    mise run lane-comment --issue <N> --kind plan --file <path>\n\n"
        "  If this genuinely is discussion ABOUT a plan rather than the plan "
        "itself, change the heading -- the check anchors on the first line."
    )


def reject_lane3_next_as_discussion(kind: str, body: str, poster_lane: str | None) -> None:
    """Refuse a `kind=discussion` whose `**Next:**` hands the step to Lane 3
    (harmonic-forge#1388), unless Lane 3 itself is the poster.

    Measured live on hrse#2753: a Lane 1 spec review ended `**Next:** Lane 3
    corrects the two paths ... and reposts the spec` and was posted as a
    discussion. A discussion queues no owed work for Lane 3 (`OWES["l3"]` in
    `watch_lane_posts.py` has no `discussion`, and `discussion` is unowned so
    every belt hears it as noise), so Lane 3 stayed blocked until the operator
    relayed it. The same script already refuses a plan posted this way
    (`reject_plan_as_discussion`, harmonic-forge#618).

    Lane 2 is deliberately not refused: a Plan-First ratification is a Lane 1
    discussion that Lane 2 must hear and act on (hrse#1584).

    **Refuse rather than rewrite**, for the reason `reject_plan_as_discussion`
    gives: restamping the kind would change what the thread records.
    """
    # Visible text only, as `candidate_kind` does: a `**Next:** Lane 3` quoted
    # inside a fenced block or a `>` line is evidence, not the post's own Next,
    # and a refusal would tell the poster to change a line that is not theirs.
    if (kind != "discussion" or poster_lane == "3"
            or not _NEXT_LANE3_RE.search(lane_comment_grammar._strip_quoted(body))):
        return
    fail(
        "This hands the next step to Lane 3 (its `**Next:**` line begins `Lane 3`) "
        "but it is being posted as `kind=discussion`.\n\n"
        "  A discussion queues no owed work for Lane 3: `discussion` is unowned, "
        "so Lane 3's belt hears it as noise and the step it names is never picked "
        "up (harmonic-forge#1388, hrse#2753).\n\n"
        "  Post a queue-visible artifact instead:\n"
        "    mise run l1-post -- --kind ready-for-l3 ...   to (re)write a spec\n"
        "    mise run l1-post -- --kind ae-and-sweep ...   to run a gate on an approved spec\n"
        "  If no belt is armed, give the operator the trigger `Spec H<N>` "
        "(rules/lane-shorthand.md).\n\n"
        "  If this genuinely is discussion, change the `**Next:**` line to name "
        "Lane 1 or the operator."
    )


def validate_kind(kind: str, body: str) -> None:
    heading = KIND_HEADING.get(kind)
    if heading and not heading.search(body):
        fail(
            f"--kind {kind} body must carry its heading — the footer is only "
            f"authority because this script refuses to stamp it without the "
            f"cross-check (e.g. '## Lane 3 Test Spec — H<N>')."
        )
    reject_quoted_markers(kind, body)
    reject_plan_as_discussion(kind, body)


#: harmonic-forge#893: each spec case's class, fixed at approval time, and each
#: gate case's verdict. Bounded so the footer stays one short physical line
#: (`eras._OWN_FOOTER` is line-anchored).
CASE_CLASSES = ("ac", "existing", "live")
CASE_RESULTS = ("pass", "fail", "blocked")
MAX_CASES = 64
MAX_CASE_ID = 12
_CASE_KEY = re.compile(r"^(?:TC[- ]?)?(\w+)$", re.I)


def sidecar(body_path: Path, name: str) -> Path | None:
    """`<body>.<name>.json` beside the body file (gate.md -> gate.results.json),
    when it exists. The documented way to pass a case map: it needs no flag,
    so it survives every repo's lane-comment wrapper."""
    candidate = Path(body_path).with_suffix(f".{name}.json")
    return candidate if candidate.is_file() else None


def warn(message: str) -> None:
    """harmonic-forge#893 reforge (R2): a case map is telemetry, and telemetry
    never refuses a post. A map that cannot be used is reported here and the
    post goes out with the field stamped `absent`."""
    print(f"[post-comment] WARNING: {message}; posting with the case map recorded as absent",
          file=sys.stderr)


def load_case_map(path: Path | None, allowed: tuple[str, ...], flag: str) -> dict[str, str] | None:
    """`{case id: value}` from `path`, or None when there is no usable map.

    The map is the record of what Lane 3 ran (harmonic-forge#893 reforge, R1):
    its keys ARE the case ids. The prose body is never parsed to check them;
    two passes showed no reader of free-form reports both finds every real case
    and nothing else. Only the map's own shape is checked. Whether it agrees with
    the prose is a data-quality question the verification report flags, never a
    reason to refuse a post (R2)."""
    if path is None:
        warn(f"no {flag} was given")
        return None
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        warn(f"{flag}: cannot read a JSON object from {path} ({exc})")
        return None
    if not isinstance(raw, dict):
        warn(f"{flag}: {path} must hold a JSON object of case id to value")
        return None
    if len(raw) > MAX_CASES:
        warn(f"{flag}: {len(raw)} cases; at most {MAX_CASES} are recorded")
        return None
    found: dict[str, str] = {}
    for key, value in raw.items():
        match = _CASE_KEY.match(str(key).strip())
        if not match or len(match.group(1)) > MAX_CASE_ID:
            warn(f"{flag}: {key!r} is not a case id")
            return None
        if match.group(1) in found:
            warn(f"{flag}: {key!r} names case {match.group(1)} a second time")
            return None
        value = str(value).strip().lower()
        if value not in allowed:
            warn(f"{flag}: case {match.group(1)} is {value!r}; allowed: {', '.join(allowed)}")
            return None
        found[match.group(1)] = value
    return found


def _case_order(key: str) -> tuple[int, str]:
    return (int(key), "") if key.isdigit() else (10 ** 9, key)


def case_field(name: str, mapping: dict[str, str] | None) -> str:
    """`name=1:pass,2:fail`; `name=` for an empty map (a BLOCKED gate that ran
    no case); `name=absent` when no usable map was given (R2)."""
    if mapping is None:
        return f"{name}=absent"
    return f"{name}=" + ",".join(f"{k}:{mapping[k]}" for k in sorted(mapping, key=_case_order))


def footer(kind: str, body: str, posted_by: str, ack_no_pr_required: str | None = None,
           case_fields: str = "") -> str:
    """`kind=discussion` keeps its exact pre-harmonic-forge#473 footer.

    Byte-identical on that path on purpose: `lane_state.py`, a private-repo incident's
    handoff-heading fallback and every archived comment already match it,
    and a footer that gained a digest for discussion posts would make every
    one of them look like an attested artifact.
    """
    if kind == "discussion":
        # Byte-identical unless the body is a gate report, which carries its
        # case fields whatever its kind (#893 reforge, R3).
        extra = f"; {case_fields}" if case_fields else ""
        return f"\n\n<!-- l1-post v1; kind=discussion; posted-by={posted_by}{extra} -->\n"
    # Same digest contract as `l1_post.post_kind`: hash the RSTRIPPED body,
    # because that is what gets posted (a private-repo incident — hashing the raw body
    # recorded a digest a verifier could never reconstruct). This is what
    # lets `lane_state.py` report `validated=True` for these two artifacts
    # instead of the `False` they were pinned to by having no digest at all.
    digest = hashlib.sha256(body.rstrip("\n").encode()).hexdigest()
    override = (f"; ack-no-pr-required={ack_no_pr_required}"
                if ack_no_pr_required is not None else "")
    # harmonic-forge#893: the case fields go INSIDE the one-line footer, after
    # every existing key, so every footer reader keeps parsing it. They are not
    # inside the digest: the digest covers the body, as every verifier expects.
    extra = f"; {case_fields}" if case_fields else ""
    return (f"\n\n<!-- l1-post v1; kind={kind}; posted-by={posted_by}; "
            f"body-sha256={digest}{override}{extra} -->\n")


def post_merge_readonly_claim(repo: str, issue: int, body: str) -> str | None:
    """harmonic-forge#1495: the reason the round's AE gave for a post-merge
    read-only PASS, or None when this PASS has no such claim.

    A claim exists only when `resolve_gate_authority` -- the one definition of
    the round's AE and verified sweep (harmonic-forge#791), never a separate
    `latest_by_kind` pair -- returns an `ae` comment whose footer SHA is the
    gated one, that AE carries exactly one `**Post-merge read-only:**` line, and
    the verified sweep's `Write tier` is R. A carry-forward authority (a
    ready-for-l3), a tier-R sweep with no AE, or any refusal from
    `resolve_gate_authority` carries no claim.
    """
    sha = gated_sha(body)
    if sha is None:
        return None
    comments = check_lane3_ready.fetch_comments(repo, issue)
    authority, _message = check_lane3_ready.resolve_gate_authority(comments, sha)
    if authority is None:
        return None
    # harmonic-forge#1728 (sticky-wicket PATCH, issuecomment-7660034949): a
    # claim clears a CI refusal, so the authority's kind and sha come from its
    # OWN footer (`grants`, `_own_sha`), never the first raw match: a carried
    # ready-for-l3 opening with an indented `kind=ae` decoy is no AE here.
    if not lane_comment_grammar.grants(authority, "l1", "ae"):
        return None
    if not check_lane3_ready.same_sha(check_lane3_ready._own_sha(authority), sha):
        return None
    lines = merged_readonly_lines(authority.get("body", ""))
    if len(lines) != 1:
        return None
    sweep = check_lane3_ready.latest_by_kind(comments, "sweep")
    if sweep is None or check_lane3_ready.parse_write_tier(sweep.get("body", "")) != "R":
        return None
    return lines[0]


def require_green_ci(
    kind: str, repo: str, body: str, ack_no_pr_required: str | None = None,
    issue: int | None = None,
) -> bool:
    """Returns whether the no-PR override was the reason this passed.

    `gate_ci.check_gate_result`'s `(ok, message)` return keeps its existing
    2-tuple shape (18 call sites in its own test suite unpack it that way);
    the override marker lives in `message` instead of widening that contract.
    """
    """A Lane 3 PASS may not outrun the PR's own CI (harmonic-forge#504).

    Fires for anything that IS a gate report, not only for what was stamped as
    one.

    2026-09-07: a gate returned PASS at 00:12 and CI failed on the same code at
    00:13, and `main` stayed red for three hours across two merges. The three
    failures read the operator's live `~/.claude/settings.json` — and Lane 3
    runs on the operator's machine, so the gate is structurally incapable of
    seeing that class of failure. `testing-gate.md` could say "also check CI";
    AC1 rejects that outright, because prose compliance degrades under context
    pressure and a long gate run IS that pressure.

    Only PASS is gated. FAIL and BLOCKED are reports of a problem and must
    always be publishable — a check that can silence a failure report is worse
    than none.

    Silent no-op when the platform checkout is absent: this must not make a
    repo unable to post a gate result because a sibling directory moved.
    """
    # Bound at MODULE level, not imported inside this function. A local import
    # shadows the module attribute, so the check could not be patched — which
    # meant the test asserting a red CI is refused passed against a function
    # that never called the checker at all.
    #
    # Keyed on the BODY, not on `kind`. `kind` is the author declaring what
    # they are posting; omitting `--kind gate-result` skipped the check
    # entirely while `lane_state.py` still scored the comment `gate.pass` from
    # its heading. 74 of 98 real `Lane 3 Gate Results` comments across both
    # repos carry no `kind=gate-result` footer, so that was the majority path,
    # not a corner. `kind` is kept as a second trigger for a gate report whose
    # heading is non-standard.
    # `kind` is NOT consulted. It is the author declaring what they are
    # posting, and omitting `--kind gate-result` skipped the check entirely
    # while `lane_state.py` still scored the comment `gate.pass` from its
    # heading — 74 of 98 real gate comments across both repos carry no
    # `kind=gate-result` footer, so that was the majority path, not a corner.
    # `check_gate_result` recognises a gate report by its heading, exactly as
    # `lane_state.py` does, and returns cleanly for anything that is not one;
    # asking it every time means the two can never disagree about what a gate
    # report IS.
    ok, message = check_gate_result(repo, body, ack_no_pr_required=ack_no_pr_required)
    # harmonic-forge#1495: only a refusal that says CI has not completed can be
    # lifted, only when `issue` is known and no acknowledgment was given (the
    # tip-plus-ack route decides alone then), and the AE is read once, on this
    # path only: every other post fetches nothing extra.
    if (not ok and issue is not None and ack_no_pr_required is None
            and "CI has not completed" in message):
        claim = post_merge_readonly_claim(repo, issue, body)
        if claim is not None:
            ok, message = check_gate_result(repo, body, post_merge_readonly=claim)
    if not ok:
        fail(message)
    # Only the acknowledged override is recorded as one in the footer: the
    # post-merge-read-only message carries its own prefix.
    return ok and message.startswith("[GATE] no-pr-override:")


def require_round_approval(repo: str, issue: int, body: str) -> None:
    """A PASS may not be posted for a round nobody approved (harmonic-forge#791).

    `lane3-begin` is the first line; this is the second, at the point a PASS
    becomes real -- via `check_lane3_ready.resolve_gate_authority`, the SAME
    function, not a second definition of "approved" (a preclose refuter found
    exactly this drift when the tier-R body-sha256 check lived only in one of
    two copies; there is now one copy).

    Scoped to genuine gate reports only (preclose finding): `verdict_of`'s
    regex reads a PASS-shaped verdict out of ANY body, including a Lane 1
    `ready-for-l3` whose lead block happens to contain "Result: PASS" prose --
    `looks_like_a_gate_report` is the same recognizer `check_gate_result`
    itself gates on, so a `ready-for-l3`/`rework`/`sweep` is never blocked by
    a check meant only for `## Lane 3 Gate Results`. FAIL and BLOCKED report a
    problem and must always be publishable, at any kind. Fails closed: a
    comments fetch that fails refuses the PASS (`fetch_comments` raises
    SystemExit); a PASS with no parseable Head-SHA also refuses -- there is
    nothing to check authorization against.
    """
    if verdict_of(body) != "PASS" or not may_be_a_gate_report(body):
        return
    sha = gated_sha(body)
    if sha is None:
        fail("[GATE] REFUSED: a PASS must state the head SHA it gated -- cannot check round approval")
    comments = check_lane3_ready.fetch_comments(repo, issue)
    authority, message = check_lane3_ready.resolve_gate_authority(comments, sha)
    if authority is None:
        fail(f"[GATE] REFUSED: a PASS cannot be posted for an unapproved round -- {message}")


def require_amendment_pitch(repo: str, issue: int, kind: str, declared: str | None) -> bool:
    """harmonic-forge#1426: a Lane 1 discussion on a tooling-exception issue that
    already has a posted handoff is an amendment, and a design-changing one needs
    a fresh pitch verdict. Returns True when the post must consume that verdict.
    The footer is untouched (its readers match it byte for byte)."""
    if os.environ.get("LANE") in pitch_receipt.NON_AMENDING_LANES or kind != "discussion":
        return False
    labels = issue_labels(repo, issue)
    if pitch_receipt.LABEL not in labels:
        return False
    comments = check_lane3_ready.fetch_comments(repo, issue)
    reason = pitch_receipt.amendment_refusal(repo, issue, labels, comments, declared)
    if reason is not None:
        fail(reason)
    return declared == "design" and pitch_receipt.amendment_gate_applies(labels, comments)


TOOL_PATH = "tools/gh/post_lane_discussion.py"
MISE_TASK = "lane-comment"


def dry_run_command(argv: list[str]) -> str:
    """The exact `--dry-run` command for the entry point actually used."""
    rest = shlex.join([*argv, "--dry-run"])
    if os.environ.get("MISE_TASK_NAME") == MISE_TASK:
        return f"mise run {MISE_TASK} -- {rest}"
    return f"python3 {Path(__file__).resolve()} {rest}"


def receipt_extra(repo: str, body: str, *sidecars: Path | None) -> str:
    """What the receipt binds that the arguments do not show (harmonic-forge#1920):
    the resolved repo, the body text actually read (`resolve_body_path` can fall
    back to the repo root), and each case map in use, found beside the body or
    named by a flag."""
    parts = [repo, hashlib.sha256(body.encode()).hexdigest()]
    for path in sidecars:
        try:
            parts.append("none" if path is None else hashlib.sha256(path.read_bytes()).hexdigest())
        except OSError:
            parts.append("unreadable")
    return "\n".join(parts)


def main() -> None:
    # harmonic-forge#1293 survivor 3: no abbreviations (`--ki` is never `--kind`).
    parser = argparse.ArgumentParser(description="Post an attested lane comment, tagging the posting session's LANE",
                                     allow_abbrev=False)
    parser.add_argument("--repo")
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument("--file", type=Path, required=True)
    parser.add_argument(
        "--kind", choices=KINDS, default="discussion",
        help="Artifact kind stamped into the footer (harmonic-forge#473). "
             "`spec` and `gate-result` are Lane 3's two artifacts and are "
             "validated against their heading and digested; `discussion` is "
             "the default and unchanged.")
    parser.add_argument(
        "--ack-no-pr-required", default=None, metavar="REASON",
        help="harmonic-forge#788: a `gate-result` PASS whose named SHA is "
             "the current tip of `main` (a data-migration action with no "
             "PR of its own, e.g. hrse#2095's live backfill) never gets a "
             "`verify` run -- that workflow is gated to pull_request events "
             "only. This override is consulted ONLY at that specific "
             "no-PR-possible point; a SHA that belongs to a real PR (open, "
             "pending, or red) is refused exactly as before, regardless of "
             "this flag.")
    parser.add_argument(
        "--tc-classes", type=Path, default=None, metavar="JSON",
        help="harmonic-forge#893: a JSON object mapping each case id in a Lane 3 spec to "
             "ac, existing or live. The map is the record; the body is not parsed for ids.")
    parser.add_argument(
        "--tc-results", type=Path, default=None, metavar="JSON",
        help="harmonic-forge#893: a JSON object mapping each case id a gate report ran to "
             "pass, fail or blocked. Without it a gate report posts with results=absent.")
    parser.add_argument(
        "--amendment", choices=pitch_receipt.AMENDMENTS, default=None,
        help="harmonic-forge#1426: a Lane 1 discussion on a tooling-exception issue with a "
             "posted handoff declares itself `design` (changes Affected Files or the "
             "mechanism; needs a fresh pitch verdict, which the post consumes) or `wording`.")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="harmonic-forge#1920: run every refusal the real post runs before it posts, post "
             "nothing, and record the precheck receipt the real post needs.")
    args = parser.parse_args()
    post_result.bind("lane-comment", args.repo, args.issue, args.kind)
    _caller_path.resolve_args(args, 'file', 'tc_classes', 'tc_results')  # harmonic-forge#1117 AC2
    if args.ack_no_pr_required is not None and not args.ack_no_pr_required.strip():
        fail("--ack-no-pr-required requires a non-empty reason")
    # Preclose finding: the reason is written INSIDE the HTML-comment footer,
    # so `-->` would end the footer early, truncate its fields and leak the
    # rest into the rendered comment. Refused rather than rewritten, the same
    # posture `reject_quoted_markers` takes toward a lane's own text.
    if args.ack_no_pr_required is not None and (
            "-->" in args.ack_no_pr_required or "<!--" in args.ack_no_pr_required
            or "\n" in args.ack_no_pr_required):
        fail("--ack-no-pr-required reason may not contain '-->', '<!--' or a "
             "newline: it is recorded inside the comment's HTML footer")
    args.repo = resolve_repo(args.repo)
    post_result.bind("lane-comment", args.repo, args.issue, args.kind)
    apply_project_identity(args.repo)  # harmonic-forge#804
    # harmonic-forge#266: a relative --file resolves against the CALLER's cwd,
    # which is not stable — mise resets it, and an agent's shell is reset
    # between tool calls. That produced four "task failed" errors in one
    # session, each a generic mise failure that said nothing about the real
    # cause. Resolve against the repo root when the literal path is not there,
    # and fail with a message that names the file if neither resolves.
    path = resolve_body_path(args.file)
    body = regular_body(path)
    reject_reserved_marker(body)
    validate_kind(args.kind, body)
    # a private-repo incident AC2: same lead-block/cap requirement as l1_post.py's own
    # kinds, same function -- not a second implementation. `discussion` has
    # no LEAD_FIELDS entry, so this is a no-op on the pre-existing default
    # path; only `spec`/`gate-result` are newly checked.
    validate_lead(args.kind, body)
    # harmonic-forge#893 reforge (R2, R3): keyed on the BODY, never on --kind,
    # for the reason require_green_ci gives below -- 74 of 98 real gate reports
    # were posted as `discussion`. A gate report always carries its results
    # field; a spec carries its classes field. Neither ever
    # refuses the post: a missing or unusable map is stamped `absent`.
    case_fields = ""
    lane = os.environ.get("LANE")
    # harmonic-forge#1388: ahead of every gh call below; an unset, empty or
    # other LANE is refused, only Lane 3 may hand a step to Lane 3.
    reject_lane3_next_as_discussion(args.kind, body, lane)
    # The same poster identity the footer stamps, LANE-unset included (#893 e1
    # sticky-wicket #6): only Lane 3 posts an artifact.
    artifact = lane3_artifact(body, args.kind if args.kind in ("gate-result", "spec") else None,
                              f"LANE{lane}" if lane else "LANE-unset")
    # The map rides in a sidecar file next to the body, never only in a flag
    # (#893 e1 sticky-wicket #4): a consuming repo's lane-comment wrapper
    # validates argv strictly and rejected an unknown flag before this script
    # ran, so a FAIL could not be posted. The flags still win when given.
    args.tc_results = args.tc_results or sidecar(path, "results")
    args.tc_classes = args.tc_classes or sidecar(path, "classes")
    if artifact == "gate":
        # No gate time (#893 post-verdict check): its derivation produced four
        # distinct defects across five passes, and sticky-wicket's tripwire
        # said to drop it on the fourth rather than patch it again.
        case_fields = case_field("results", load_case_map(args.tc_results, CASE_RESULTS, "--tc-results"))
    elif artifact == "spec":
        case_fields = case_field("classes", load_case_map(args.tc_classes, CASE_CLASSES, "--tc-classes"))
    elif args.tc_results is not None or args.tc_classes is not None:
        print("[post-comment] WARNING: --tc-results/--tc-classes given, but this post is not a "
              "Lane 3 spec or gate report (a Lane 1/2 relay never is); the map was not recorded",
              file=sys.stderr)
    override_used = require_green_ci(args.kind, args.repo, body, args.ack_no_pr_required, args.issue)
    # harmonic-forge#1103: computed BEFORE the post, recorded after it.
    record_kind = candidate_kind(args.kind, body)
    require_round_approval(args.repo, args.issue, body)
    consume_pitch = require_amendment_pitch(args.repo, args.issue, args.kind, args.amendment)
    lane = os.environ.get("LANE")
    posted_by = f"LANE{lane}" if lane else "LANE-unset"
    final = body.rstrip("\n") + footer(
        args.kind, body, posted_by,
        ack_no_pr_required=args.ack_no_pr_required if override_used else None,
        case_fields=case_fields,
    )
    # harmonic-forge#1173 sticky-wicket PATCH: auto-AE reads the posted comment,
    # so the tier and the P veto run on exactly that string, footer and all.
    if artifact == "spec":
        require_write_tier(final, body_len=len(body.rstrip("\n")))
        require_ae_by_name(final)
        require_spec_structure(final)
    # harmonic-forge#1920: every refusal is above this line, every effect below it.
    extra = receipt_extra(args.repo, body, args.tc_results, args.tc_classes)
    if args.dry_run:
        print("[post-comment] dry run: every refusal passed; nothing posted")
        _preflight.record(TOOL_PATH, sys.argv[1:], extra=extra)
        post_result.dry_run_clean()
        return
    refusal = _preflight.require(TOOL_PATH, sys.argv[1:], dry_run_command(sys.argv[1:]), extra=extra)
    if refusal:
        fail(f"[post-comment] REFUSED: {refusal}")
    url, comment_id = comment_body(args.repo, args.issue, final)
    if consume_pitch:
        pitch_receipt.consume(args.repo, args.issue, url)
    if _afk_toggle is not None:
        # harmonic-forge#1398: before the print, which can fail on a closed stdout pipe
        _afk_toggle.record_lane_action(lane)  # the lane the footer above names
    print(f"[post-comment] posted and refetched {url}")
    post_result.posted(comment_id, url)
    #: harmonic-forge#691 (AC1'). `posted_by` here is derived from the SAME
    #: `LANE` env var the footer above already used -- `"l1"`/`"l2"`/`"l3"`
    #: is the belt's own convention (matching `QUEUE_POSTERS`'
    #: keys/values), not the footer's `"LANE1"`/`"LANE-unset"` spelling.
    #: An unset or unrecognized LANE records as `"unknown"`, which
    #: `QUEUE_POSTERS` never lists as an accepted poster for any lane --
    #: so it is simply never eligible, rather than being misattributed.
    candidate_poster = f"l{lane}" if lane in ("1", "2", "3") else "unknown"
    candidate_store.record_candidate(args.repo, args.issue, record_kind, candidate_poster)


if __name__ == "__main__":
    post_result.run("lane-comment", main)
