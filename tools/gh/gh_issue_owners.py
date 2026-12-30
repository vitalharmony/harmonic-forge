"""R-0397 for gh_issue.py: which existing issue may already own a new title."""

import json
import os
import re
from typing import Any

import gh_issue_common

#: harmonic-forge#1032 (R-0397). Words too common in issue titles to identify
#: an artifact's owner. Kept short on purpose: the AND-joined query already
#: does most of the precision work.
PRIOR_OWNER_STOPWORDS = frozenset({
    "about", "after", "before", "from", "have", "into", "never", "only",
    "over", "prints", "that", "then", "there", "this", "when", "with",
    "without", "should", "must", "does", "each", "every", "make", "makes",
})
_PRIOR_OWNER_MAX_KEYWORDS = 5
_TITLE_TOKEN_RE = re.compile(r"[\w.\-]+")


def title_keywords(title: str, limit: int | None = _PRIOR_OWNER_MAX_KEYWORDS) -> list[str]:
    """Up to `limit` distinctive lowercase title tokens, in title order.

    harmonic-forge#1825: `limit=None` returns every keyword (the follow-up
    overlap filter); the default keeps R-0397's five-keyword query unchanged."""
    seen: list[str] = []
    for token in _TITLE_TOKEN_RE.findall(title.lower()):
        token = token.strip(".-_")
        if len(token) < 4 or token in PRIOR_OWNER_STOPWORDS or token in seen:
            continue
        seen.append(token)
        if limit is not None and len(seen) == limit:
            break
    return seen


_SEARCH_JQ = ('"incomplete\\t\\(.incomplete_results)", '
              '(.items[] | [.number, .state, .title] | @tsv)')


def _search_refusal(repo: str, why: str) -> SystemExit:
    return SystemExit(
        f"[GH] prior-owner search failed for {repo}: {why}\n"
        "[GH] refusing to file -- R-0397 needs that search (harmonic-forge#1032). "
        "GitHub's REST search limit is 30 requests/minute and resets within "
        "60 seconds; retry then, or pass "
        '--no-prior-owner "search unavailable: <why>".'
    )


def _search_titles(repo: str, query: str) -> list[tuple[int, str, str]]:
    """Exactly one REST call. Any result that cannot be trusted -- a non-zero
    exit, `incomplete_results` true, or output that does not parse -- fails
    closed, never reads as "no owner" (preclose passes 1-2, sticky-wicket)."""
    result = gh_issue_common._run(
        ["gh", "api", "-X", "GET", "search/issues",
         "-f", f"q=repo:{repo} is:issue in:title {query}", "-f", "per_page=5",
         "--jq", _SEARCH_JQ],
        check=False,
        env={**os.environ, "GH_SHIM_CALLER": "gh_issue"},
    )
    if result.returncode != 0:
        raise _search_refusal(repo, result.stderr.strip())
    lines = result.stdout.splitlines()
    if not lines or lines[0] not in ("incomplete\tfalse", "incomplete\ttrue"):
        raise _search_refusal(repo, "unparseable search output")
    if lines[0] == "incomplete\ttrue":
        raise _search_refusal(repo, "GitHub returned incomplete_results (search timed out)")
    found: list[tuple[int, str, str]] = []
    for line in lines[1:]:
        parts = line.split("\t", 2)
        if len(parts) != 3 or not parts[0].isdigit():
            raise _search_refusal(repo, f"unparseable search row: {line!r}")
        found.append((int(parts[0]), parts[1], parts[2]))
    return found


def find_prior_owners(repo: str, title: str) -> list[tuple[int, str, str]] | None:
    """Open or closed issues whose titles share this title's keywords (R-0397).

    harmonic-forge#1032. One AND-joined query (GitHub search's default) --
    an OR query matched nearly every filing (pitch-inspection finding 2),
    and an OR retry would be a second call (AC3). A failed search fails
    LOUD, like fetch_milestones: a query error must not read as "no owner".
    Returns None when the title has no searchable keyword: no search ran,
    which main() treats like a candidate, never as "no owner".
    """
    keywords = title_keywords(title)
    if not keywords:
        return None
    return _search_titles(repo, " ".join(keywords))


#: harmonic-forge#1825. A follow-up title ends `(follow-up to <name>#N)` or
#: `(follow-up to <owner>/<name>#N)`; the guard reads only that shape.
_FOLLOWUP_SUFFIX = re.compile(
    r"\s*\(follow-up to (?:(?P<owner>[\w.-]+)/)?(?P<name>[\w.-]+)#(?P<number>\d+)\)\s*$",
    re.IGNORECASE)
#: Shared title keywords (suffix stripped from both) that make an open
#: cross-referencing issue a duplicate candidate rather than a sibling.
_FOLLOWUP_MIN_SHARED = 3


def _followup_refusal(repo: str, why: str) -> SystemExit:
    return SystemExit(
        f"[GH] follow-up read failed for {repo}: {why}\n"
        "[GH] refusing to file -- the follow-up duplicate check (harmonic-forge#1825) "
        "needs the parent's timeline; retry, or pass "
        '--no-prior-owner "follow-up read unavailable: <why>".'
    )


def _strip_followup(title: str) -> str:
    return _FOLLOWUP_SUFFIX.sub("", title)


def find_open_followups(repo: str, title: str) -> list[tuple[int, str]]:
    """Open same-repo issues cross-referencing this follow-up's parent whose
    titles share at least `_FOLLOWUP_MIN_SHARED` keywords with it.

    harmonic-forge#1825. R-0397's AND search misses a twin worded differently
    (#1817 against #1808); both referenced the parent, so one paginated read
    of the parent's timeline finds it. No suffix, or a parent in another
    repo: `[]` and no call. Never None; a read that fails or does not parse
    raises (fail closed), never reads as "no follow-ups". GH_SHIM_CALLER is
    deliberately unset, so the shim's scan check sees this read.

    The timeline is decoded as JSON, never projected to delimited text: a
    title is an opaque string, so no character in it can change the row set
    (pass-1 sticky-wicket PATCH). `--paginate --slurp` wraps the pages in one
    array, decoded strictly (NaN/Infinity refuse; pass-2 F5). Zero pages,
    invalid JSON, a page that is not a list, an event that is not an object
    or has no string `event`, or a cross-referenced event whose fields
    (`pull_request` included; pass-2 F4) break GitHub's schema all refuse.
    """
    match = _FOLLOWUP_SUFFIX.search(title)
    if match is None:
        return []
    owner, name = repo.lower().split("/", 1) if "/" in repo else ("", repo.lower())
    if match["name"].lower() != name or (match["owner"] and match["owner"].lower() != owner):
        return []
    parent = int(match["number"])
    result = gh_issue_common._run(
        ["gh", "api", "--paginate", "--slurp",
         f"repos/{repo}/issues/{parent}/timeline?per_page=100"],
        check=False,
    )
    if result.returncode != 0:
        raise _followup_refusal(repo, (result.stderr or "").strip() or f"exit {result.returncode}")

    def _no_constant(name: str) -> Any:
        raise ValueError(f"non-JSON constant {name}")
    try:
        pages = json.loads(result.stdout or "", parse_constant=_no_constant)
    except ValueError as exc:
        raise _followup_refusal(repo, f"timeline is not JSON: {exc}") from None
    if not isinstance(pages, list):
        raise _followup_refusal(repo, f"timeline pages are not a list: {type(pages).__name__}")
    if not pages:
        raise _followup_refusal(repo, "empty timeline output")
    mine = set(title_keywords(_strip_followup(title), None))
    found: list[tuple[int, str]] = []
    for page in pages:
        if not isinstance(page, list):
            raise _followup_refusal(repo, f"timeline page is not a list: {type(page).__name__}")
        for event in page:
            if not isinstance(event, dict):
                raise _followup_refusal(repo, f"timeline event is not an object: {event!r}")
            if not isinstance(event.get("event"), str):
                raise _followup_refusal(
                    repo, f"timeline event name is not a string: {json.dumps(event)[:300]}")
            if event["event"] != "cross-referenced":
                continue
            source = event.get("source")
            issue = source.get("issue") if isinstance(source, dict) else None
            if not isinstance(issue, dict):
                issue = {}
            repository = issue.get("repository")
            full_name = repository.get("full_name") if isinstance(repository, dict) else None
            number, state, row_title = issue.get("number"), issue.get("state"), issue.get("title")
            if (not isinstance(number, int) or isinstance(number, bool)
                    or state not in ("open", "closed")
                    or not isinstance(full_name, str) or not full_name
                    or not isinstance(row_title, str)
                    or not (issue.get("pull_request") is None
                            or isinstance(issue.get("pull_request"), dict))):
                raise _followup_refusal(
                    repo, f"unexpected timeline event shape: {json.dumps(source)[:300]}")
            if (state != "open" or issue.get("pull_request") is not None
                    or full_name.lower() != repo.lower() or number == parent):
                continue
            shared = mine & set(title_keywords(_strip_followup(row_title), None))
            if len(shared) >= _FOLLOWUP_MIN_SHARED:
                found.append((number, row_title))
    return found
