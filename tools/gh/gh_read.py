#!/usr/bin/env python3
"""One GitHub reader that picks REST or GraphQL by what is left (harmonic-forge#2166).

    gh_read.py issue      --repo O/R N        one issue (or a pull request read as one)
    gh_read.py comments   --repo O/R N        its whole thread
    gh_read.py threads    --repo O/R N [N...] state, update time and comment ids of up to 100
    gh_read.py milestones --repo O/R
    gh_read.py pull       --repo O/R N
    gh_read.py thread     --repo O/R N [--max-age SECONDS]

REST and GraphQL each have their own hourly budget, shared by every session on the
account. A read goes to the side with the larger share left (`gh_budget`), and the
other side is tried once when the first gives no answer. A caller never names a side:
both give the same fields, named as REST names them. When both fail the read raises
`ReadFailed`, and it never returns an empty result for a failure (harmonic-forge#579).

A pull request's `merge_commit_sha` is None until it is merged, since REST's value
before that is a test merge. An empty body is "". Labels are sorted by name.

`thread` gives the issue, its comments and their age. With `max_age` it may answer from
the lanes' shared copy (`gh_copy`, harmonic-forge#2167). It is the only read that can, and
only for a caller that gives a `max_age`: every other read is live. A gate, a grant check
and the read just before a post give none.

Reads only. Closes, merges and posts keep the commands that their gates check. Every
call runs through `gh-as` for the repo's account. The command prints JSON on stdout
and the side it used on stderr; it exits 1 when the read failed.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import gh_copy

_TOOLS = Path(__file__).resolve().parents[1]
for _sub in ("onboard", "gh"):
    if str(_TOOLS / _sub) not in sys.path:
        sys.path.insert(0, str(_TOOLS / _sub))

import _etag_cache  # noqa: E402
import gh_budget  # noqa: E402
import gh_read_graphql as graphql  # noqa: E402
from gh_read_graphql import MAX_PAGES, PAGE_SIZE, NotFound, ReadFailed, Refused  # noqa: E402

MAX_THREADS = 100
SIDES = ("core", "graphql")
_SIDE_NAMES = {"core": "REST", "graphql": "GraphQL"}


# ------------------------------------------------------------------ the choice

def order(account: str) -> tuple[str, str]:
    """Both sides, the one to try first in front. A tie or an unknown figure goes to the
    side not used last, so that its answer brings the missing figure."""
    share = {side: figure["remaining"] / figure["limit"] if figure and figure["limit"] else None
             for side, figure in gh_budget.read(account).items()}
    if None in share.values() or share["core"] == share["graphql"]:
        first = "graphql" if gh_budget.last_used(account) == "core" else "core"
    else:
        first = max(SIDES, key=share.get)
    other = SIDES[1 - SIDES.index(first)]
    if gh_budget.unavailable(account, first) and not gh_budget.unavailable(account, other):
        first, other = other, first
    return first, other


def _routed(account: str, reads: dict) -> tuple[str, object]:
    """`(side, value)` from the first side that answers. NotFound is an answer."""
    failures = []
    for side in order(account):
        try:
            return side, reads[side]()
        except NotFound:
            raise
        except Exception as exc:  # noqa: BLE001 -- a refusal, a timeout or an unknown shape
            failures.append(f"{_SIDE_NAMES[side]}: {type(exc).__name__}: {exc}")
    raise ReadFailed("; ".join(failures))


# ------------------------------------------------------------------ the REST side

def _rest(account: str, path: str):
    resp = _etag_cache.conditional_get(account, path)
    if resp.status in (404, 410):
        raise NotFound(f"{path}: HTTP {resp.status}")
    if resp.status not in (200, 304) or resp.body is None:
        raise Refused(f"{path}: HTTP {resp.status}")
    return json.loads(resp.body)


def _rest_list(account: str, path: str) -> list[dict]:
    """A whole list. One page is one answer. Over several pages, an entry deleted between
    two reads moves another onto a page already read, so a second pass must give the same
    ids. The second pass is returned: it is the newer one."""
    pages = _rest_pages(account, path)
    if len(pages) > 1:
        again = _rest_pages(account, path)
        if [[raw["id"] for raw in page] for page in again] != [[raw["id"] for raw in page] for page in pages]:
            raise Refused(f"{path}: the list changed while it was read")
        pages = again
    return [raw for page in pages for raw in page]


def _rest_pages(account: str, path: str) -> list[list[dict]]:
    """Every page of a list, up to the first short one."""
    pages = []
    for page in range(1, MAX_PAGES + 1):
        items = _rest(account, f"{path}per_page={PAGE_SIZE}&page={page}")
        if not isinstance(items, list):
            raise Refused(f"{path}: not a list")
        pages.append(items)
        if len(items) < PAGE_SIZE:
            return pages
    raise Refused(f"{path}: more than {MAX_PAGES} pages")


def _user(user: dict | None) -> dict:
    return {"login": user["login"] if user else "ghost"}


def _milestone(entry: dict | None) -> dict | None:
    return entry and {key: entry[key] for key in ("number", "title", "state", "due_on")}


def _rest_issue(account: str, repo: str, number: int) -> dict:
    """REST follows an issue that moved to another repo and gives that one. This side then has
    no answer, and GraphQL says what is there under the number that was asked for."""
    raw = _rest(account, f"repos/{repo}/issues/{int(number)}")
    if not re.fullmatch(rf"https://github\.com/{re.escape(repo)}/(issues|pull)/{int(number)}", raw["html_url"], re.I):
        raise Refused(f"{repo}#{number}: REST answered with {raw['html_url']}")
    return rest_issue_fields(raw)


def rest_issue_fields(raw: dict) -> dict:
    """The fields every issue read gives, from one REST issue."""
    return {"number": raw["number"], "title": raw["title"], "state": raw["state"],
            "state_reason": raw["state_reason"], "body": raw["body"] or "", "user": _user(raw["user"]),
            "labels": graphql.labels(raw["labels"]),
            "milestone": _milestone(raw["milestone"]), "comments": raw["comments"],
            "created_at": raw["created_at"], "updated_at": raw["updated_at"], "closed_at": raw["closed_at"],
            "html_url": raw["html_url"]}


def _rest_comments(account: str, repo: str, number: int) -> list[dict]:
    """The whole thread, and of the issue asked for (see `_rest_issue`). The count of a long one must
    be the issue's own. An empty list names no issue, so the issue is read for it too."""
    found = _rest_list(account, f"repos/{repo}/issues/{int(number)}/comments?")
    out = {raw["id"]: {"id": raw["id"], "user": _user(raw["user"]), "created_at": raw["created_at"],
                       "updated_at": raw["updated_at"], "body": raw["body"] or "", "html_url": raw["html_url"]}
           for raw in found}
    asked = re.compile(rf"https://github\.com/{re.escape(repo)}/(issues|pull)/{int(number)}#.*", re.I)
    if not all(asked.fullmatch(c["html_url"]) for c in out.values()):
        raise Refused(f"{repo}#{number}: REST answered with the thread of another issue")
    if not found or len(found) >= PAGE_SIZE:
        total = _rest_issue(account, repo, number)["comments"]
        if len(out) != total:
            raise Refused(f"{len(out)} of {total} comments of {repo}#{number}")
    return list(out.values())


def _rest_threads(account: str, repo: str, numbers: list[int]) -> dict[int, dict]:
    """The issue is read first. A change between the two reads then pairs a new thread with an
    old `updated_at`, and the next read shows it. The other order would hide the change."""
    out = {}
    for number in numbers:
        meta = _rest_issue(account, repo, number)
        found = _rest_comments(account, repo, number)
        if len(found) != meta["comments"]:
            raise Refused(f"{len(found)} of {meta['comments']} comments of {repo}#{number}")
        out[number] = {"number": meta["number"], "state": meta["state"], "updated_at": meta["updated_at"],
                       "comments": len(found),
                       "thread": [{"id": c["id"], "updated_at": c["updated_at"]} for c in found]}
    return out


def _rest_milestones(account: str, repo: str) -> list[dict]:
    return [_milestone(raw) for raw in _rest_list(account, f"repos/{repo}/milestones?state=all&")]


def _rest_pull(account: str, repo: str, number: int) -> dict:
    raw = _rest(account, f"repos/{repo}/pulls/{int(number)}")
    return {"number": raw["number"], "title": raw["title"], "state": raw["state"], "merged": raw["merged"],
            "draft": raw["draft"], "body": raw["body"] or "", "user": _user(raw["user"]),
            "head": {"ref": raw["head"]["ref"], "sha": raw["head"]["sha"]}, "base": {"ref": raw["base"]["ref"]},
            "merge_commit_sha": raw["merge_commit_sha"] if raw["merged"] else None,
            "created_at": raw["created_at"], "updated_at": raw["updated_at"], "closed_at": raw["closed_at"],
            "merged_at": raw["merged_at"], "html_url": raw["html_url"]}


# ------------------------------------------------------------------ the reads

def _account(repo: str) -> str:
    from manifest_identity import account_for  # noqa: PLC0415 -- raises ManifestError
    return account_for(repo)


def _both(repo: str, rest, other, *args) -> tuple[str, object]:
    account = _account(repo)
    return _routed(account, {"core": lambda: rest(account, repo, *args),
                             "graphql": lambda: other(account, repo, *args)})


def _threads(repo: str, numbers: list[int]) -> tuple[str, object]:
    if not 0 < len(numbers) <= MAX_THREADS:
        raise ValueError(f"name 1 to {MAX_THREADS} issues, not {len(numbers)}")
    return _both(repo, _rest_threads, graphql.threads, list(dict.fromkeys(numbers)))


def _milestones(repo: str) -> tuple[str, object]:
    side, found = _both(repo, _rest_milestones, graphql.milestones)
    return side, sorted(found, key=lambda entry: entry["number"])


def issue(repo: str, number: int) -> dict:
    return _both(repo, _rest_issue, graphql.issue, number)[1]


def comments(repo: str, number: int) -> list[dict]:
    return _both(repo, _rest_comments, graphql.comments, number)[1]


def threads(repo: str, numbers: list[int]) -> dict[int, dict]:
    return _threads(repo, numbers)[1]


def milestones(repo: str) -> list[dict]:
    return _milestones(repo)[1]


def thread(repo: str, number: int, *, max_age: float | None = None) -> gh_copy.Answer:
    """The issue, its comments, their age in seconds and whether they are stale. Live unless
    the caller gives a `max_age`."""
    import gh_copy  # noqa: PLC0415 -- it imports this module
    if max_age is not None:
        return gh_copy.thread(repo, number, max_age)
    started = time.time()
    found = issue(repo, number)
    return gh_copy.Answer(found, graphql.paired(found, comments(repo, number)), time.time() - started, False)


def pull(repo: str, number: int) -> dict:
    return _both(repo, _rest_pull, graphql.pull, number)[1]


def _print_thread(args: argparse.Namespace) -> int:
    try:
        answer = thread(args.repo, args.number, max_age=args.max_age)
    except Exception as exc:  # noqa: BLE001 -- as in main
        print(f"gh-read: failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"gh-read: {'STALE, ' if answer.stale else ''}{answer.age:.0f} s old", file=sys.stderr)
    print(json.dumps(answer._asdict(), indent=1))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="read", required=True)
    for name in ("issue", "comments", "pull", "threads", "milestones", "thread"):
        command = sub.add_parser(name)
        command.add_argument("--repo", required=True)
        if name == "threads":
            command.add_argument("numbers", type=int, nargs="+")
        elif name != "milestones":
            command.add_argument("number", type=int)
        if name == "thread":
            command.add_argument("--max-age", type=float, help="seconds; without it the read is live")
    args = parser.parse_args(argv)
    if args.read == "thread":
        return _print_thread(args)
    calls = {"issue": lambda: _both(args.repo, _rest_issue, graphql.issue, args.number),
             "comments": lambda: _both(args.repo, _rest_comments, graphql.comments, args.number),
             "pull": lambda: _both(args.repo, _rest_pull, graphql.pull, args.number),
             "threads": lambda: _threads(args.repo, args.numbers),
             "milestones": lambda: _milestones(args.repo)}
    try:
        side, value = calls[args.read]()
    except Exception as exc:  # noqa: BLE001 -- no answer: say so, and print no JSON
        print(f"gh-read: failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"gh-read: {_SIDE_NAMES[side]}", file=sys.stderr)
    print(json.dumps(value, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
