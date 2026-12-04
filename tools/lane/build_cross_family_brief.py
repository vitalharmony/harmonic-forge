#!/usr/bin/env python3
"""Build the cold, self-contained brief a cross-family `verify` call is
handed (harmonic-forge#598 AC4).

Why this exists rather than each agent writing its own brief inline: a brief
assembled by hand per run is a brief whose completeness depends on the caller
remembering what completeness means. Both advisory consumers
(`pitch-inspection`, `product-strategy`) need the same four things in it, and
`cross_family_call.sh`'s `verify` posture will return `invalid-report` for a
brief that carries no assumptions at all -- a failure that surfaces only after
the call has been spent, and the ONE-pass rule means there is no second one.

The four required sections, and why each is required:

  * **artifact** -- the reviewer starts cold. Embedded as text, not cited as
    a path: the brief must stand alone even though the `verify` reviewer
    happens to have read access, because a brief that only names paths
    silently degrades to "go find out what I meant" when a path moves.
  * **intent** -- what the artifact is trying to achieve. Without it the
    reviewer grades against a goal it invented.
  * **question** -- the specific thing being asked. A brief with no question
    gets a general opinion, which is what the calling agent already has.
  * **assumptions** -- at least one, because `verify` produces one verdict per
    asserted assumption and nothing else. Zero assumptions is a call with no
    product.
  * **evidence paths** -- at least one, and this is the section whose absence
    was the defect (harmonic-forge#598 preclose finding 1). Embedding the
    artifact makes the brief READABLE cold; it does not make the assumptions
    CHECKABLE. `verify`'s whole product is a verdict backed by output the
    reviewer actually obtained, and a reviewer with nothing to run returns
    all-`uncheckable` -- a call that spends the one pass, exits 0, reports
    `status: ok`, and checks nothing. The paths are resolved relative to the
    `--cwd` the call is given, which is why that must be the repository the
    artifact lives in and not an empty scratch directory.

What this deliberately does NOT carry: the caller's own reasoning for its
assumptions, and the caller's opinion of the artifact. Supplying either
re-introduces the prior the second family exists to escape (ADR-007). The
builder cannot detect an opinion smuggled into `--intent`, so that remains a
caller obligation stated in the agent prose -- not a guarantee claimed here.
"""

from __future__ import annotations

import argparse
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gh"))

_HEADER = """# Cross-family review brief

You are reviewing this cold. You have no history with this artifact and no
access to the conversation that produced it. Everything you need is below.
"""

# harmonic-forge#648 -- `--evidence-run` lets the BUILDER (not the model)
# execute a read-only `gh api`/`npm view` command and embed its actual output,
# so a `verify` reviewer running under `--sandbox read-only` with no network
# (see cross_family_call.sh) can still be handed real GitHub/npm evidence.
#
# POSITIVE allowlist, never a denylist: `gh` accepts glued (`-fx=y`) and `=`
# (`--input=f`, `--field=a=b`) flag forms that a denylist scoped to space-
# separated tokens would miss entirely. Every token after `gh api <endpoint>`
# must be recognized and read-only, or the whole command is refused.
_GH_API_READ_FLAGS_WITH_VALUE = {"--jq", "-q", "-t", "--template"}
_GH_API_READ_FLAGS_BARE = {"--paginate", "--slurp"}

_EVIDENCE_RUN_TIMEOUT = 30
_TRUNCATE_AT = 8000


def _truncate(text: str) -> str:
    if len(text) > _TRUNCATE_AT:
        return text[:_TRUNCATE_AT] + "[truncated]"
    return text


def _gh_api_token_permitted(token: str, next_token: str | None) -> tuple[bool, bool]:
    """Returns (permitted, consumes_next) for one token of a `gh api` call.

    `consumes_next` is True when this token takes a following value (e.g.
    `--jq <expr>`) that must be skipped rather than independently validated.
    """
    lowered = token.lower()

    if lowered in _GH_API_READ_FLAGS_BARE:
        return True, False
    if lowered in _GH_API_READ_FLAGS_WITH_VALUE:
        return True, True
    # glued/`=` forms: --jq=... , -q=... , --template=...
    for flag in _GH_API_READ_FLAGS_WITH_VALUE:
        if lowered.startswith(flag + "="):
            return True, False
    if lowered == "-h":
        # Only the spaced form `-H 'Accept: ...'` is permitted; a glued
        # `-Hxxx` never reaches this branch (it fails the `== "-h"` test
        # below and falls through to the final refusal).
        if next_token is not None and next_token.lower().startswith("accept:"):
            return True, True
        return False, False
    if lowered in ("-x", "--method"):
        if next_token is not None and next_token.upper() == "GET":
            return True, True
        return False, False
    if lowered.startswith("--method="):
        return lowered[len("--method="):].upper() == "GET", False
    if lowered.startswith("-x") and len(lowered) > 2:
        return lowered[2:].upper() == "GET", False
    return False, False


def _gh_api_allowlisted(tokens: list[str]) -> bool:
    """`tokens` is everything after `gh api`. The endpoint is the first
    non-flag token anywhere in the list (per the spec); every other token
    must be exactly one recognized read-only flag."""
    if not tokens:
        return False
    endpoint_index = next(
        (i for i, t in enumerate(tokens) if not t.startswith("-")), None
    )
    if endpoint_index is None:
        return False
    endpoint = tokens[endpoint_index]
    if endpoint == "graphql":
        return False

    rest = tokens[:endpoint_index] + tokens[endpoint_index + 1:]
    index = 0
    while index < len(rest):
        token = rest[index]
        next_token = rest[index + 1] if index + 1 < len(rest) else None
        permitted, consumes_next = _gh_api_token_permitted(token, next_token)
        if not permitted:
            return False
        index += 2 if consumes_next else 1
    return True


def _npm_view_allowlisted(tokens: list[str]) -> bool:
    """`tokens` is everything after `npm view`. Positional arguments only,
    zero flags of any kind."""
    return all(not token.startswith("-") for token in tokens)


def _evidence_run_allowlisted(argv: list[str]) -> bool:
    if len(argv) >= 2 and argv[0] == "gh" and argv[1] == "api":
        return _gh_api_allowlisted(argv[2:])
    if len(argv) >= 2 and argv[0] == "npm" and argv[1] == "view":
        return _npm_view_allowlisted(argv[2:])
    return False


def run_evidence(cmd: str) -> dict:
    """Parse and, if allowlisted, execute one `--evidence-run` command.

    Returns a dict with keys: cmd, exit (int or the string "timeout"),
    stdout, stderr. Raises ValueError (never runs anything) if the command
    is not allowlisted.
    """
    try:
        argv = shlex.split(cmd)
    except ValueError as exc:
        raise ValueError(f"refused --evidence-run (not allowlisted): {cmd}") from exc

    if not argv or not _evidence_run_allowlisted(argv):
        raise ValueError(f"refused --evidence-run (not allowlisted): {cmd}")

    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                               timeout=_EVIDENCE_RUN_TIMEOUT)
        return {
            "cmd": cmd,
            "exit": proc.returncode,
            "stdout": _truncate(proc.stdout),
            "stderr": _truncate(proc.stderr),
        }
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode(errors="replace")
        stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode(errors="replace")
        return {
            "cmd": cmd,
            "exit": "timeout",
            "stdout": _truncate(stdout),
            "stderr": _truncate(stderr),
        }


def render_evidence_run_section(results: list[dict]) -> str:
    parts = ["\n## Pre-executed evidence (captured by the brief builder)\n"]
    for result in results:
        parts.append(
            f"\n```\n$ {result['cmd']}\nexit: {result['exit']}\n"
            f"--- stdout ---\n{result['stdout']}\n"
            f"--- stderr ---\n{result['stderr']}\n```\n"
        )
    return "".join(parts)


def _clean(text: str) -> str:
    return text.strip()


def build(
    artifacts: list[tuple[str, str]],
    intent: str,
    question: str,
    assumptions: list[str],
    evidence: list[str] | None = None,
    evidence_run_results: list[dict] | None = None,
) -> str:
    """Render the brief. Raises ValueError naming every missing section at
    once -- reporting only the first would make filling one in reveal the
    next, one round trip at a time."""
    missing = []
    if not artifacts:
        missing.append("--artifact (at least one)")
    # An artifact that exists but is empty is the same failure as no artifact
    # at all -- found by the cross-family reviewer on this mechanism's own
    # first live run (harmonic-forge#598), which is a fair demonstration of
    # why the branch exists: the in-family author checked that the FLAG was
    # supplied and never that it carried anything.
    for name, body in artifacts:
        if not _clean(body):
            missing.append(f"--artifact {name} (file is empty)")
    if not _clean(intent):
        missing.append("--intent")
    if not _clean(question):
        missing.append("--question")
    if not [a for a in assumptions if _clean(a)]:
        missing.append("--assumption (at least one)")
    if not [e for e in (evidence or []) if _clean(e)]:
        missing.append("--evidence (at least one path or command)")
    if missing:
        raise ValueError(
            "the brief would not be self-contained; missing: " + ", ".join(missing)
        )

    parts = [_HEADER, "\n## Design intent\n\n" + _clean(intent) + "\n"]
    parts.append("\n## The question\n\n" + _clean(question) + "\n")
    parts.append("\n## Asserted assumptions -- one verdict each\n")
    for index, assumption in enumerate(a for a in assumptions if _clean(a)):
        parts.append(f"\n{index + 1}. {_clean(assumption)}\n")
    parts.append(
        "\n## Where the evidence is\n\nResolve these from your working "
        "directory. Run what you need; a verdict without executed output is "
        "discarded.\n"
    )
    for item in (e for e in (evidence or []) if _clean(e)):
        parts.append(f"\n- `{_clean(item)}`\n")
    parts.append("\n## The artifact\n")
    for name, body in artifacts:
        parts.append(f"\n### `{name}`\n\n```\n{body.rstrip()}\n```\n")
    if evidence_run_results:
        parts.append(render_evidence_run_section(evidence_run_results))
    return "".join(parts)


# --- harmonic-forge#1736: the sticky-wicket repeat-fire brief ------------------

#: The one decisive assumption a repeat-fire call is asked (AC3). `refuted` is
#: PATCH, `confirmed` is REFORGE, `uncheckable` goes to the operator (AC6).
STICKY_ASSUMPTION = ("The non-PASS rounds since the previous sticky-wicket verdict share a root "
                     "cause with the rounds before it.")

_LEAD = re.compile(r"^\s*\*\*(Finding|Summary|Ruling|Verdict)\b[^*\n]*\*\*.*$")
_FAILING_TC = re.compile(r"^\s*\|.*\bFAIL\b.*\|\s*$")
#: AC5 redaction backstop (operator D148, option b): refuse, never redact.
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
#: Date-safe: three-three-four digit groups with separators, so an ISO date
#: (four-two-two) or a bare comment id never matches; or, epoch-1 sticky
#: PATCH, any `+` followed by seven or more digits with separators, wherever
#: it stands (post-verdict row 3: `call+1234567` is refused too).
_PHONE = re.compile(r"(?<![\w-])(?:\+?1[ .-]?)?(?:\(\d{3}\)[ .-]?|\d{3}[ .-])\d{3}[ .-]\d{4}(?![\w-])"
                    r"|\+\d(?:[ .()-]*\d){6,}")
#: Epoch-1 sticky PATCH: an allowlist, not a denylist of host shapes. A line
#: is split on whitespace and markdown link delimiters; a token holding any of
#: `/ \ @ % ?` (or a `www.` host) is refused unless it is a path in the
#: repository at the PR's base or head (with an optional `:line`), a
#: github.com/<owner> link with no `..`, `?`, `%` or second `//`, or plain
#: words joined by `/` (`AC1/AC3`, `owner/repo#12`) with no `.` or `:`, which
#: no host has. Named residual (AC5): a bare host or IP with no path.
_SPLIT = re.compile(r"\s+|\]\(|[()<>]")
_TRIM = "`'\".,;:!?*_[]{}"
_SUSPECT = re.compile(r"[/\\@%?]|www\.", re.I)
_WORDS = re.compile(r"[A-Za-z0-9_#-]+(?:/[A-Za-z0-9_#-]+)+")
_LINE = re.compile(r"(?::\d+(?:-\d+)?)?")


def _owner_link(token: str, owner: str) -> bool:
    found = re.fullmatch(rf"(?:https://)?github\.com/{re.escape(owner)}(/[A-Za-z0-9._/#-]*)?", token, re.I)
    rest = (found.group(1) or "") if found else ""
    return bool(found) and ".." not in rest and "//" not in rest


def _url_tokens(line: str, owner: str, known: frozenset[str]) -> list[str]:
    found = []
    for raw in _SPLIT.split(line):
        # A leading `.` is kept: `.github/...` is a repository path.
        token = raw.lstrip(_TRIM.replace(".", "")).rstrip(_TRIM)
        if not token or not _SUSPECT.search(token):
            continue
        path = re.sub(r":\d+(?:-\d+)?$", "", token)
        if path in known or _owner_link(token, owner) or _WORDS.fullmatch(token):
            continue
        found.append(token)
    return found


def redaction_matches(text: str, owner: str,
                      known: frozenset[str] = frozenset()) -> list[tuple[int, str, str]]:
    """`(line number, kind, match)` for every email, separated phone number,
    or token naming a location that is not a repository path in ``known`` or
    a ``github.com/<owner>`` link (the issue's own account, D148's
    github.com/vitalharmony for every vitalharmony repo); empty means clean."""
    found = []
    for number, line in enumerate(text.splitlines(), start=1):
        for kind, pattern in (("email", _EMAIL), ("phone", _PHONE)):
            found.extend((number, kind, m.group(0)) for m in pattern.finditer(line))
        found.extend((number, "url", token) for token in _url_tokens(line, owner, known))
    return found


def lead_lines(body: str) -> list[str]:
    """A lane post's lead fields (Finding, Summary, Ruling, Verdict) and a gate
    report's failing test-case rows; never the rest of the comment (AC5)."""
    return [line.rstrip() for line in (body or "").splitlines()
            if _LEAD.match(line) or _FAILING_TC.match(line)]


def _comment_id(url: str) -> int | None:
    found = re.search(r"(?:issuecomment-|/issues/comments/)(\d+)", url or "")
    return int(found.group(1)) if found else None


def build_sticky(comments: list[dict], *, repo: str, issue: int, head: str, through: int,
                 previous: dict | None, paths: list[str], base: str,
                 known: frozenset[str] = frozenset()) -> str:
    """The repeat-fire brief, a pure function of its inputs so `record` can
    rebuild it byte for byte (AC3). Only comments up to ``through`` are read.
    Raises ValueError naming every redaction match (AC5); nothing is written."""
    import sticky_receipt  # noqa: PLC0415

    window = sorted((c for c in comments if int(c.get("id") or 0) <= through),
                    key=lambda c: int(c["id"]))
    by_id = {int(c["id"]): c for c in window}
    details = {cid: (verdict, sha) for cid, verdict, sha in sticky_receipt.gate_details(window)}
    prev_through = int(previous.get("through") or 0) if previous else 0
    prev_id = _comment_id(str(previous.get("comment_url") or "")) if previous else None
    lines = ["# Sticky-wicket repeat-fire brief", "",
             f"Issue {repo}#{issue}, PR branch head {head}, rounds through issuecomment-{through}.",
             "You are reviewing this cold. Everything you need is below or in the repository at your",
             "working directory.", "",
             "## Design intent", "",
             "Two consecutive non-PASS rounds fired the sticky-wicket breaker again on an issue that",
             "already drew a sticky-wicket verdict. Decide whether the work keeps failing for the",
             "same underlying reason (the approach is wrong) or for new, unrelated reasons.", "",
             "## The question", "",
             "Is the one assumption below true? Answer `confirmed`, `refuted` or `uncheckable`,",
             "with the round ids and lines that decide it.", "",
             "## Asserted assumptions -- one verdict each", "", f"1. {STICKY_ASSUMPTION}", "",
             "## Rounds (oldest first)", "",
             "| Comment | Kind | Result | Gated SHA | Since the previous verdict |",
             "|---|---|---|---|---|"]
    for cid, is_pass, kind in sticky_receipt.rounds(window):
        verdict, sha = details.get(cid, (None, None))
        result = verdict or ("PASS" if is_pass else "non-PASS")
        lines.append(f"| {cid} | {kind} | {result} | {sha or '-'} | "
                     f"{'yes' if cid > prev_through else 'no'} |")
    lines += ["", "## The previous sticky-wicket verdict", ""]
    if previous:
        lines.append(f"Recorded {previous.get('verdict')} through issuecomment-{prev_through} "
                     f"(issuecomment-{prev_id}).")
        lines += lead_lines(str((by_id.get(prev_id) or {}).get("body") or ""))
    else:
        lines.append("None recorded.")
    lines += ["", "## Lead fields of each round's post", ""]
    for cid, _is_pass, _kind in sticky_receipt.rounds(window):
        lead = lead_lines(str(by_id[cid].get("body") or ""))
        lines += [f"### issuecomment-{cid}", ""] + (lead or ["(no lead fields)"]) + [""]
    lines += ["## Where the evidence is", "",
              "Resolve these from your working directory. A verdict without executed output is",
              "discarded.", "",
              f"- `git diff {base}...{head}`", f"- `git log --oneline {base}..{head}`", "",
              "## Changed files", ""]
    lines += [f"- `{path}`" for path in paths] or ["(none)"]
    text = "\n".join(lines).rstrip() + "\n"
    found = redaction_matches(text, repo.split("/", 1)[0], known | frozenset(paths))
    if found:
        raise ValueError("the sticky brief is not redaction-clean (AC5); nothing written: "
                         + "; ".join(f"line {n}: {kind} {match!r}" for n, kind, match in found))
    return text


def sticky_inputs(repo: str, issue: int, head: str, through: int, repo_dir: str,
                  base: str | None = None) -> dict:
    """Everything `build_sticky` reads, fetched live: the thread, the receipt's
    newest verdict through an earlier round, the merge base, the changed paths
    and every path at the base and head commits. ``base`` is the PR's base
    commit (epoch-1 sticky PATCH: an immutable commit, never the caller's
    mutable ``origin/main`` ref); without it the CLI falls back to that ref."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gh"))
    import sticky_receipt  # noqa: PLC0415

    listed = sticky_receipt._gh_json(f"repos/{repo}/issues/{issue}/comments")
    comments = listed if isinstance(listed, list) else []
    receipt = sticky_receipt.read(repo, issue) or {}
    earlier = [e for e in sticky_receipt.invocations(receipt)
               if int(e.get("through") or 0) < through]
    base = subprocess.run(["git", "-C", repo_dir, "merge-base", base or "origin/main", head],
                          capture_output=True, text=True, check=True).stdout.strip()
    paths = subprocess.run(["git", "-C", repo_dir, "diff", "--name-only", f"{base}...{head}"],
                           capture_output=True, text=True, check=True).stdout.split()
    known: set[str] = set()
    for commit in (base, head):
        known.update(subprocess.run(["git", "-C", repo_dir, "ls-tree", "-r", "--name-only", commit],
                                    capture_output=True, text=True, check=True).stdout.splitlines())
    return {"comments": comments, "previous": earlier[-1] if earlier else None,
            "base": base, "paths": sorted(paths), "known": frozenset(known)}


def sticky_brief(repo: str, issue: int, head: str, through: int, repo_dir: str,
                 base: str | None = None) -> str:
    got = sticky_inputs(repo, issue, head, through, repo_dir, base)
    return build_sticky(got["comments"], repo=repo, issue=issue, head=head, through=through,
                        previous=got["previous"], paths=got["paths"], base=got["base"],
                        known=got["known"])


def _read_artifacts(paths: list[str]) -> list[tuple[str, str]]:
    artifacts = []
    for raw in paths:
        path = Path(raw)
        if not path.is_file():
            raise ValueError(f"--artifact path is not a file: {raw}")
        artifacts.append((raw, path.read_text()))
    return artifacts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact", action="append", default=[],
                        help="path to a file whose CONTENTS are embedded; repeatable")
    parser.add_argument("--intent", default="", help="what the artifact is trying to achieve")
    parser.add_argument("--question", default="", help="the specific question for the reviewer")
    parser.add_argument("--assumption", action="append", default=[],
                        help="an asserted, unverified claim; repeatable, at least one required")
    parser.add_argument("--evidence", action="append", default=[],
                        help="a path or command the reviewer can run to check an "
                             "assumption, resolved from --cwd; repeatable, at least "
                             "one required")
    parser.add_argument("--evidence-run", action="append", default=[],
                        help="a read-only `gh api`/`npm view` command the BUILDER "
                             "executes itself and embeds verbatim (harmonic-forge#648); "
                             "repeatable. Refused if it is not on the positive "
                             "allowlist, in which case no brief is written.")
    parser.add_argument("--out", required=True, help="path to write the brief to")
    parser.add_argument("--sticky", action="store_true",
                        help="build the sticky-wicket repeat-fire brief (harmonic-forge#1736) "
                             "from --repo/--issue/--head/--through instead of the flags above")
    parser.add_argument("--repo", help="--sticky: owner/repo")
    parser.add_argument("--issue", type=int, help="--sticky: the issue number")
    parser.add_argument("--head", help="--sticky: the issue's PR branch head SHA")
    parser.add_argument("--through", type=int, help="--sticky: the newest round's comment id")
    parser.add_argument("--repo-dir", default=".", help="--sticky: a checkout holding --head")
    args = parser.parse_args(argv)

    if args.sticky:
        missing = [flag for flag, value in (("--repo", args.repo), ("--issue", args.issue),
                                            ("--head", args.head), ("--through", args.through))
                   if not value]
        if missing:
            print(f"build_cross_family_brief: --sticky needs {', '.join(missing)}", file=sys.stderr)
            return 2
        try:
            brief = sticky_brief(args.repo, args.issue, args.head, args.through, args.repo_dir)
        except (ValueError, subprocess.CalledProcessError) as exc:
            print(f"build_cross_family_brief: {exc}", file=sys.stderr)
            return 2
        Path(args.out).write_text(brief)
        print(args.out)
        return 0

    evidence_run_results = []
    for cmd in args.evidence_run:
        try:
            evidence_run_results.append(run_evidence(cmd))
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    try:
        artifacts = _read_artifacts(args.artifact)
        brief = build(artifacts, args.intent, args.question, args.assumption,
                      args.evidence, evidence_run_results)
    except ValueError as exc:
        print(f"build_cross_family_brief: {exc}", file=sys.stderr)
        return 2

    Path(args.out).write_text(brief)
    print(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
