#!/usr/bin/env python3
"""One GitHub reader that picks REST or GraphQL by what is left (harmonic-forge#2166).

    gh_read.py issue      --repo O/R N        one issue (or a pull request read as one)
    gh_read.py comments   --repo O/R N        its whole thread
    gh_read.py threads    --repo O/R N [N...] state, update time and comment ids of up to 100
    gh_read.py milestones --repo O/R
    gh_read.py pull       --repo O/R N
    gh_read.py board      --repo O/R N [N...] [--field NAME]...   board items, by default Status

REST and GraphQL each have their own hourly budget, shared by every session on the
account. A read goes to the side with the larger share left (`gh_budget`), and the
other side is tried once when the first gives no answer. A caller never names a side:
both give the same fields, named as REST names them. When both fail the read raises
`ReadFailed`, and it never returns an empty result for a failure (harmonic-forge#579).

A pull request's `merge_commit_sha` is None until it is merged, since REST's value
before that is a test merge. An empty body is "". Labels are sorted by name.

Reads only. Closes, merges and posts keep the commands that their gates check. Every
call runs through `gh-as` for the repo's account. The command prints JSON on stdout
and the side it used on stderr; it exits 1 when the read failed.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

_TOOLS = Path(__file__).resolve().parents[1]
for _sub in ("onboard", "gh"):
    if str(_TOOLS / _sub) not in sys.path:
        sys.path.insert(0, str(_TOOLS / _sub))

import _etag_cache  # noqa: E402
import gh_budget  # noqa: E402
import gh_read_graphql as graphql  # noqa: E402
from gh_read_graphql import MAX_PAGES, PAGE_SIZE, NotFound, ReadFailed, Refused  # noqa: E402

MAX_THREADS = 100
BOARD_TIMEOUT_SECONDS = 60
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
    raw = _rest(account, f"repos/{repo}/issues/{int(number)}")
    return {"number": raw["number"], "title": raw["title"], "state": raw["state"],
            "state_reason": raw["state_reason"], "body": raw["body"] or "", "user": _user(raw["user"]),
            "labels": graphql.labels(raw["labels"]),
            "milestone": _milestone(raw["milestone"]), "comments": raw["comments"],
            "created_at": raw["created_at"], "updated_at": raw["updated_at"], "closed_at": raw["closed_at"],
            "html_url": raw["html_url"]}


def _rest_comments(account: str, repo: str, number: int) -> list[dict]:
    """The whole thread. The count of a long one must be the issue's own."""
    found = _rest_list(account, f"repos/{repo}/issues/{int(number)}/comments?")
    out = {raw["id"]: {"id": raw["id"], "user": _user(raw["user"]), "created_at": raw["created_at"],
                       "updated_at": raw["updated_at"], "body": raw["body"] or "", "html_url": raw["html_url"]}
           for raw in found}
    if len(found) >= PAGE_SIZE:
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


def _board_run(cmd: list[str], owner: str) -> subprocess.CompletedProcess:
    """One board call with the board's token. A call that hangs raises, so the other side is tried."""
    from projects_token import projects_env  # noqa: PLC0415
    return subprocess.run(cmd, capture_output=True, text=True, env=projects_env(cmd, owner=owner),
                          timeout=BOARD_TIMEOUT_SECONDS)


def _board(repo: str, numbers: list[int], fields: list[str]) -> tuple[str, object]:
    """Only GraphQL can say that an issue is not on the board, so the REST side gives no
    answer when an issue is missing from its list."""
    if not 0 < len(numbers) <= MAX_THREADS or not fields:
        raise ValueError(f"name 1 to {MAX_THREADS} issues and at least one field")
    import board_rest  # noqa: PLC0415
    import gh_issue  # noqa: PLC0415 -- which board is the repo's
    account = _account(repo)
    owner, board = gh_issue.resolve_board_for_repo(repo)
    if owner.lower() != repo.split("/", 1)[0].lower():
        # `issue.projectItems` does not show another owner's board (harmonic-forge#820)
        raise ReadFailed(f"{repo}: its board belongs to {owner}")

    def rest() -> dict:
        if not board_rest.applies(owner):
            raise Refused(f"the board token does not serve {owner}")
        wanted = [f for f in board_rest.fields(_board_run, owner, board, fields) if f["name"] in fields]
        found = board_rest.find_items(_board_run, owner, board, repo, numbers)
        if set(found) != set(numbers):
            raise Refused("an issue is not in the list of open board items")
        out = {}
        for number in numbers:
            values = board_rest.values(_board_run, found[number], wanted)
            out[number] = {"item_id": found[number].node_id, "fields": {name: values[name] for name in fields}}
        return out

    def other() -> dict:
        query = graphql.board_query(repo, numbers, fields, owner, board)
        result = _board_run(["gh", "api", "graphql", "-f", f"query={query}"], owner)
        graphql.note_refusal(account, result.returncode, f"{result.stdout}\n{result.stderr}")
        if not result.stdout.strip():
            raise Refused(f"exit {result.returncode}: {result.stderr.strip()[:300]}")
        node = graphql.payload_data(account, json.loads(result.stdout))["repository"]
        return graphql.board_items(node, owner, board, numbers, fields,
                                   lambda name, value: board_rest._value_text("board items", name, value))

    return _routed(account, {"core": rest, "graphql": other})


def issue(repo: str, number: int) -> dict:
    return _both(repo, _rest_issue, graphql.issue, number)[1]


def comments(repo: str, number: int) -> list[dict]:
    return _both(repo, _rest_comments, graphql.comments, number)[1]


def threads(repo: str, numbers: list[int]) -> dict[int, dict]:
    return _threads(repo, numbers)[1]


def milestones(repo: str) -> list[dict]:
    return _milestones(repo)[1]


def pull(repo: str, number: int) -> dict:
    return _both(repo, _rest_pull, graphql.pull, number)[1]


def board_items(repo: str, numbers: list[int], fields: list[str]) -> dict[int, dict | None]:
    return _board(repo, numbers, fields)[1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="read", required=True)
    for name in ("issue", "comments", "pull", "threads", "board", "milestones"):
        command = sub.add_parser(name)
        command.add_argument("--repo", required=True)
        if name in ("threads", "board"):
            command.add_argument("numbers", type=int, nargs="+")
        elif name != "milestones":
            command.add_argument("number", type=int)
        if name == "board":
            command.add_argument("--field", action="append", dest="fields")
    args = parser.parse_args(argv)
    calls = {"issue": lambda: _both(args.repo, _rest_issue, graphql.issue, args.number),
             "comments": lambda: _both(args.repo, _rest_comments, graphql.comments, args.number),
             "pull": lambda: _both(args.repo, _rest_pull, graphql.pull, args.number),
             "threads": lambda: _threads(args.repo, args.numbers),
             "milestones": lambda: _milestones(args.repo),
             "board": lambda: _board(args.repo, args.numbers, args.fields or ["Status"])}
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
