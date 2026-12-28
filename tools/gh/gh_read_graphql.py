"""The GraphQL side of `gh_read` (harmonic-forge#2166): its queries, and their answers
turned into the REST shape that `gh_read` lists.

Every query names its issues. None searches, and none reads a whole repo's comments.
Values go into the query as numbers or as JSON strings, so the text can always be read
by the hooks and the `gh` shim that check a call.

A failed call raises `Refused`, and something GitHub says is not there raises
`NotFound`. Neither is ever an empty result.
"""
from __future__ import annotations

import json
import re

import _etag_cache
import gh_budget

PAGE_SIZE = 100
MAX_PAGES = 50
#: How long a refusal that the headers do not show keeps reads off GraphQL.
UNAVAILABLE_SECONDS = 600

_RATE_LIMIT = re.compile(r"rate.?limit", re.I)
_REPO = re.compile(r"([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)")
_AUTHOR = "author { __typename login }"
_MILESTONE = "number title state dueOn"
_PAGE_INFO = "pageInfo { hasNextPage endCursor }"
_ISSUE = (f"number title body closed createdAt updatedAt closedAt url {_AUTHOR} "
          f"labels(first: 100) {{ nodes {{ name }} }} milestone {{ {_MILESTONE} }} comments {{ totalCount }}")
_THREAD = "number closed updatedAt comments(last: 100) { totalCount nodes { databaseId updatedAt } }"


class ReadFailed(Exception):
    """A read that gave no answer."""


class Refused(ReadFailed):
    """One side did not answer. The other side may."""


class NotFound(ReadFailed):
    """GitHub says that it is not there, or that this account cannot see it."""


# ------------------------------------------------------------------ the call

def payload_data(account: str, payload: object) -> dict:
    """`data` of one GraphQL answer. An answer with errors is never used, not even in part."""
    if not isinstance(payload, dict):
        raise Refused("GraphQL: the answer is not an object")
    errors = payload.get("errors")
    if errors:
        # A NOT_FOUND quotes the name that was asked for, which may hold the words "rate limit".
        other = [e for e in errors if not (isinstance(e, dict) and e.get("type") == "NOT_FOUND")]
        if not other:
            raise NotFound("; ".join(str(e.get("message")) for e in errors))
        text = json.dumps(other)
        if _RATE_LIMIT.search(text):
            gh_budget.mark_unavailable(account, "graphql", UNAVAILABLE_SECONDS)
            raise Refused("GraphQL: rate limited")
        raise Refused(f"GraphQL: {text[:300]}")
    if not isinstance(payload.get("data"), dict):
        raise Refused("GraphQL: the answer holds no data")
    return payload["data"]


def paired(issue: dict, comments: list[dict]) -> list[dict]:
    """The comments of an issue that was read just before them. Fewer than it counts is not the
    whole thread (harmonic-forge#1830); more is a comment posted between the two reads."""
    if len(comments) < issue["comments"]:
        raise Refused(f"{len(comments)} of {issue['comments']} comments of {issue['html_url']}")
    return comments


def ask(account: str, query: str) -> dict:
    """The answer to one query, its errors included. No answer at all, or a refusal for the
    rate limit, keeps reads off GraphQL for a while."""
    resp = _etag_cache.gh_as_raw(account, ["api", "graphql", "-f", f"query=query {{ {query} }}"])
    if resp.status != 200:
        if resp.status is None or resp.status in (403, 429) and _RATE_LIMIT.search(f"{resp.body}\n{resp.stderr}"):
            gh_budget.mark_unavailable(account, "graphql", UNAVAILABLE_SECONDS)
        raise Refused(f"GraphQL: HTTP {resp.status}: {resp.stderr.strip()[:300]}")
    return json.loads(resp.body)


def _repository(account: str, repo: str, fields: str) -> dict:
    match = _REPO.fullmatch(repo)
    if match is None:
        raise ValueError(f"not an OWNER/REPO name: {repo!r}")
    owner, name = match.groups()
    query = f"repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ {fields} }}"
    return payload_data(account, ask(account, query))["repository"]


def _either(number: int, fields: str, issue_only: str = "") -> str:
    """REST's `issues/N` also answers for a pull request, so both kinds are asked for."""
    return (f"issueOrPullRequest(number: {int(number)}) {{ ... on Issue {{ {issue_only} {fields} }} "
            f"... on PullRequest {{ {fields} }} }}")


# ------------------------------------------------------------------ GraphQL to REST names

def _user(author: dict | None) -> dict:
    """REST adds `[bot]` to a bot's login and names a deleted user `ghost`."""
    if author is None:
        return {"login": "ghost"}
    return {"login": author["login"] + ("[bot]" if author["__typename"] == "Bot" else "")}


def labels(found: list[dict]) -> list[dict]:
    """Sorted: neither side promises an order."""
    return [{"name": name} for name in sorted(label["name"] for label in found)]


def _state(closed: bool) -> str:
    return "closed" if closed else "open"


def _milestone(node: dict | None) -> dict | None:
    return node and {"number": node["number"], "title": node["title"], "state": node["state"].lower(),
                     "due_on": node["dueOn"]}


# ------------------------------------------------------------------ the reads

def issue(account: str, repo: str, number: int) -> dict:
    node = _repository(account, repo, _either(number, _ISSUE, "stateReason(enableDuplicate: true)"))[
        "issueOrPullRequest"]
    reason = node.get("stateReason")
    return {"number": node["number"], "title": node["title"], "state": _state(node["closed"]),
            "state_reason": reason and reason.lower(), "body": node["body"], "user": _user(node["author"]),
            "labels": labels(node["labels"]["nodes"]),
            "milestone": _milestone(node["milestone"]), "comments": node["comments"]["totalCount"],
            "created_at": node["createdAt"], "updated_at": node["updatedAt"], "closed_at": node["closedAt"],
            "html_url": node["url"]}


def comments(account: str, repo: str, number: int) -> list[dict]:
    """The whole thread. A cursor does not shift when a comment is deleted, and the count is
    checked against the total."""
    def fields(after: str) -> str:
        inner = (f"comments(first: {PAGE_SIZE}{after}) {{ totalCount {_PAGE_INFO} nodes "
                 f"{{ databaseId {_AUTHOR} createdAt updatedAt body url }} }}")
        return _either(number, inner)

    out: dict[int, dict] = {}
    total = 0
    for connection in _pages(account, repo, fields, lambda node: node["issueOrPullRequest"]["comments"]):
        total = connection["totalCount"]
        for node in connection["nodes"]:
            out[node["databaseId"]] = {
                "id": node["databaseId"], "user": _user(node["author"]), "created_at": node["createdAt"],
                "updated_at": node["updatedAt"], "body": node["body"], "html_url": node["url"]}
    if len(out) != total:
        raise Refused(f"GraphQL: {len(out)} of {total} comments of {repo}#{number}")
    return list(out.values())


def threads(account: str, repo: str, numbers: list[int]) -> dict[int, dict]:
    node = _repository(account, repo, " ".join(f"t{int(n)}: {_either(n, _THREAD)}" for n in numbers))
    out = {}
    for number in numbers:
        thread = node[f"t{int(number)}"]
        total, found = thread["comments"]["totalCount"], thread["comments"]["nodes"]
        entries = [{"id": c["databaseId"], "updated_at": c["updatedAt"]} for c in found]
        if total > PAGE_SIZE:
            entries = [{"id": c["id"], "updated_at": c["updated_at"]} for c in comments(account, repo, number)]
        if len(entries) != total:
            raise Refused(f"GraphQL: {len(entries)} of {total} comments of {repo}#{number}")
        out[number] = {"number": thread["number"], "state": _state(thread["closed"]),
                       "updated_at": thread["updatedAt"], "comments": total, "thread": entries}
    return out


def milestones(account: str, repo: str) -> list[dict]:
    """Every milestone, checked against the total as in `comments`."""
    def fields(after: str) -> str:
        return f"milestones(first: {PAGE_SIZE}{after}) {{ totalCount {_PAGE_INFO} nodes {{ {_MILESTONE} }} }}"

    pages = list(_pages(account, repo, fields, lambda node: node["milestones"]))
    out = {node["number"]: _milestone(node) for connection in pages for node in connection["nodes"]}
    if len(out) != pages[-1]["totalCount"]:
        raise Refused(f"GraphQL: {len(out)} of {pages[-1]['totalCount']} milestones of {repo}")
    return list(out.values())


def pull(account: str, repo: str, number: int) -> dict:
    node = _repository(account, repo, (
        f"pullRequest(number: {int(number)}) {{ number title body state merged mergedAt isDraft createdAt "
        f"updatedAt closedAt url headRefOid headRefName baseRefName mergeCommit {{ oid }} {_AUTHOR} }}"))[
        "pullRequest"]
    return {"number": node["number"], "title": node["title"], "state": _state(node["state"] != "OPEN"),
            "merged": node["merged"], "draft": node["isDraft"], "body": node["body"],
            "user": _user(node["author"]), "head": {"ref": node["headRefName"], "sha": node["headRefOid"]},
            "base": {"ref": node["baseRefName"]},
            "merge_commit_sha": node["mergeCommit"]["oid"] if node["merged"] else None,
            "created_at": node["createdAt"], "updated_at": node["updatedAt"], "closed_at": node["closedAt"],
            "merged_at": node["mergedAt"], "html_url": node["url"]}


def _pages(account: str, repo: str, fields, connection_of):
    """Each page of one connection, to its end."""
    after = ""
    for _ in range(MAX_PAGES):
        connection = connection_of(_repository(account, repo, fields(after)))
        yield connection
        if not connection["pageInfo"]["hasNextPage"]:
            return
        after = f", after: {json.dumps(connection['pageInfo']['endCursor'])}"
    raise Refused(f"GraphQL: more than {MAX_PAGES} pages")
