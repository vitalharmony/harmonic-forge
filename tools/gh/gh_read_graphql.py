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
#: `gh` ends its message with `(HTTP 403)`, and GitHub's error body has `"status": "403"`.
_LIMIT_STATUS = re.compile(r'\(HTTP (?:403|429)\)|"status":\s*"(?:403|429)"')
_REPO = re.compile(r"([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)")
_AUTHOR = "author { __typename login }"
_MILESTONE = "number title state dueOn"
_PAGE_INFO = "pageInfo { hasNextPage endCursor }"
_ISSUE = (f"number title body closed createdAt updatedAt closedAt url {_AUTHOR} "
          f"labels(first: 100) {{ nodes {{ name }} }} milestone {{ {_MILESTONE} }} comments {{ totalCount }}")
_THREAD = "number closed updatedAt comments(last: 100) { totalCount nodes { databaseId updatedAt } }"
_VALUE = ("... on ProjectV2ItemFieldSingleSelectValue { name } ... on ProjectV2ItemFieldTextValue { text } "
          "... on ProjectV2ItemFieldNumberValue { number } ... on ProjectV2ItemFieldDateValue { date }")


class ReadFailed(Exception):
    """A read that gave no answer."""


class Refused(ReadFailed):
    """One side did not answer. The other side may."""


class NotFound(ReadFailed):
    """GitHub says that it is not there, or that this account cannot see it."""


# ------------------------------------------------------------------ the call

def note_refusal(account: str, returncode: int, text: str) -> None:
    """Keeps reads off GraphQL after an HTTP 403 or 429 that names a rate limit, for a call
    that shows its status only in `gh`'s text."""
    if returncode != 0 and _LIMIT_STATUS.search(text) and _RATE_LIMIT.search(text):
        gh_budget.mark_unavailable(account, "graphql", UNAVAILABLE_SECONDS)


def payload_data(account: str, payload: object) -> dict:
    """`data` of one GraphQL answer. An answer with errors is never used, not even in part."""
    if not isinstance(payload, dict):
        raise Refused("GraphQL: the answer is not an object")
    errors = payload.get("errors")
    if errors:
        text = json.dumps(errors)
        if _RATE_LIMIT.search(text):
            gh_budget.mark_unavailable(account, "graphql", UNAVAILABLE_SECONDS)
            raise Refused("GraphQL: rate limited")
        if all(isinstance(e, dict) and e.get("type") == "NOT_FOUND" for e in errors):
            raise NotFound("; ".join(str(e.get("message")) for e in errors))
        raise Refused(f"GraphQL: {text[:300]}")
    if not isinstance(payload.get("data"), dict):
        raise Refused("GraphQL: the answer holds no data")
    return payload["data"]


def _repository(account: str, repo: str, fields: str) -> dict:
    match = _REPO.fullmatch(repo)
    if match is None:
        raise ValueError(f"not an OWNER/REPO name: {repo!r}")
    owner, name = match.groups()
    query = f"query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ {fields} }} }}"
    resp = _etag_cache.gh_as_raw(account, ["api", "graphql", "-f", f"query={query}"])
    if resp.status != 200:
        if resp.status in (403, 429) and _RATE_LIMIT.search(f"{resp.body}\n{resp.stderr}"):
            gh_budget.mark_unavailable(account, "graphql", UNAVAILABLE_SECONDS)
        raise Refused(f"GraphQL: HTTP {resp.status}: {resp.stderr.strip()[:300]}")
    return payload_data(account, json.loads(resp.body))["repository"]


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
    def fields(after: str) -> str:
        return f"milestones(first: {PAGE_SIZE}{after}) {{ {_PAGE_INFO} nodes {{ {_MILESTONE} }} }}"

    return [_milestone(node) for connection in _pages(account, repo, fields, lambda node: node["milestones"])
            for node in connection["nodes"]]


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


# ------------------------------------------------------------------ board items

def board_query(repo: str, numbers: list[int], fields: list[str], board_owner: str, board: str) -> str:
    owner, name = _REPO.fullmatch(repo).groups()
    values = " ".join(f"f{i}: fieldValueByName(name: {json.dumps(field)}) {{ {_VALUE} }}"
                      for i, field in enumerate(fields))
    # An unset value and a field that the board lacks both read as null. Asking this board for
    # the field itself makes GitHub answer NOT_FOUND for the second. Another board that the
    # issue is on may lack the field, so it is not asked.
    defined = " ".join(f"f{i}: field(name: {json.dumps(field)}) {{ __typename }}" for i, field in enumerate(fields))
    project = f"projectV2(number: {int(board)}) {{ {defined} }}"
    defines = (f"board: repositoryOwner(login: {json.dumps(board_owner)}) "
               f"{{ ... on User {{ {project} }} ... on Organization {{ {project} }} }}")
    items = ("projectItems(first: 20) { pageInfo { hasNextPage } nodes { id project { number owner "
             f"{{ ... on User {{ login }} ... on Organization {{ login }} }} }} {values} }} }}")
    issues = " ".join(f"t{int(n)}: issue(number: {int(n)}) {{ {items} }}" for n in numbers)
    return f"query {{ {defines} repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ {issues} }} }}"


def _board_value(name: str, value: dict | None):
    """What an item holds in one field, or None when it is unset. A type that the query does
    not select comes back as an empty object: it is set, and this side cannot read it."""
    if value is None:
        return None
    if not value:
        raise Refused(f"GraphQL: the value of {name} is of a type that is not read")
    return next(iter(value.values()))


def board_items(node: dict, owner: str, number: str, issues: list[int], fields: list[str],
                text_of) -> dict[int, dict | None]:
    """Each issue's item on board `owner`#`number`, or None when it is not there."""
    out: dict[int, dict | None] = {}
    for issue_number in issues:
        found = node[f"t{int(issue_number)}"]["projectItems"]
        out[issue_number] = None
        for item in found["nodes"]:
            project = item["project"]
            if str(project["number"]) == str(number) and project["owner"]["login"].lower() == owner.lower():
                out[issue_number] = {"item_id": item["id"], "fields": {
                    name: text_of(name, _board_value(name, item[f"f{i}"])) for i, name in enumerate(fields)}}
        if out[issue_number] is None and found["pageInfo"]["hasNextPage"]:
            raise Refused(f"GraphQL: issue {issue_number} is on more than 20 boards")
    return out
