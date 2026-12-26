"""Projects v2 board reads and writes over REST (harmonic-forge#2055).

`gh project` and `gh api graphql` share one GraphQL budget; when it is drained,
no handoff posts and no filing is boarded. These calls use the REST budget.
`l1_post.py`, `gh_issue.py` and `board_fields.py` try them first on a
`vitalharmony` board and fall back to their GraphQL code on `RestUnavailable`.

Every function takes the caller's runner, `run(cmd, owner)`, and passes it the
board's owner, so the token is chosen by `projects_token.projects_env` as for
every other board call.

REST never decides that something is missing. An item not found, a field with
no entry or an unexpected shape sends the caller to GraphQL; only an entry
whose value is null means "unset". Refusal is read from the exit status and the
JSON, never from message text.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from typing import NamedTuple
from urllib.parse import quote

from projects_token import PROJECTS_OWNER

Runner = Callable[[list[str], str], subprocess.CompletedProcess]


class RestUnavailable(Exception):
    """A REST board call was refused, or answered in a shape this module does not know."""

    def __init__(self, call: str, returncode: int, status: str | None = None, why: str = ""):
        self.call, self.returncode, self.status = call, returncode, status
        detail = f"exit {returncode}" + (f", HTTP {status}" if status else "")
        super().__init__(f"{call}: {detail}" + (f", {why}" if why else ""))


class Item(NamedTuple):
    """One board item: its REST id, its GraphQL node id, and the board it is on."""

    owner: str
    number: str
    rest_id: int
    node_id: str


def applies(owner: str) -> bool:
    """True for the one account whose board the projects token serves. Other
    accounts' boards keep the GraphQL code: neither token was tested over REST."""
    return owner == PROJECTS_OWNER


def note_fallback(exc: RestUnavailable, then: str = "using GraphQL") -> None:
    print(f"[board-rest] {exc}; {then}", file=sys.stderr)


def _call(run: Runner, owner: str, call: str, args: list[str]):
    """The parsed JSON of one `gh api` call, or RestUnavailable."""
    result = run(["gh", "api", *args], owner)
    try:
        payload = json.loads(result.stdout)
    except (TypeError, ValueError):
        payload = None
    if result.returncode != 0:
        # With --slurp a refusal is a list holding the one error object.
        body = payload[0] if isinstance(payload, list) and payload else payload
        status = body.get("status") if isinstance(body, dict) else None
        raise RestUnavailable(call, result.returncode, str(status) if status else None)
    if payload is None:
        raise RestUnavailable(call, 0, why="the response is not JSON")
    return payload


def _pages(run: Runner, owner: str, call: str, path: str) -> list[dict]:
    """Every entry of a paginated list."""
    pages = _call(run, owner, call, ["--paginate", "--slurp", path])
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        raise RestUnavailable(call, 0, why="unexpected response shape")
    entries = [entry for page in pages for entry in page]
    if not all(isinstance(entry, dict) for entry in entries):
        raise RestUnavailable(call, 0, why="unexpected response shape")
    return entries


def _board(owner: str, number: str) -> str:
    return f"users/{owner}/projectsV2/{int(number)}"


def _is_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _text(value) -> str | None:
    """A plain string, or the `raw` of GitHub's `{raw, html}` text object."""
    if isinstance(value, dict):
        value = value.get("raw")
    return value if isinstance(value, str) else None


def fields(run: Runner, owner: str, number: str, names: Iterable[str]) -> list[dict]:
    """The board's fields in `gh project field-list`'s shape (`name`, `id` as the
    GraphQL id, `options`), plus `rest_id` and `data_type`.

    `names` are the fields the caller needs. One the list lacks, or a single
    select among them with no options, makes the list unavailable: only
    GraphQL says a board does not define a field."""
    call = f"field list of {owner}#{number}"
    out = []
    for entry in _pages(run, owner, call, f"{_board(owner, number)}/fields?per_page=100"):
        options = entry.get("options")
        if options is None:
            options = []
        if not isinstance(options, list):
            raise RestUnavailable(call, 0, why="unexpected field shape")
        options = [{"id": o.get("id"), "name": _text(o.get("name"))} if isinstance(o, dict) else {}
                   for o in options]
        if (not _is_id(entry.get("id"))
                or not all(isinstance(entry.get(key), str) for key in ("node_id", "name", "data_type"))
                or not all(isinstance(o.get("id"), str) and o.get("name") is not None for o in options)):
            raise RestUnavailable(call, 0, why="unexpected field shape")
        out.append({"id": entry["node_id"], "name": entry["name"], "options": options,
                    "rest_id": entry["id"], "data_type": entry["data_type"]})
    if not out:  # every board defines at least Title
        raise RestUnavailable(call, 0, why="empty field list")
    by_name = {field["name"]: field for field in out}
    for name in names:
        if name not in by_name:
            raise RestUnavailable(call, 0, why=f"no {name} field")
        if by_name[name]["data_type"] == "single_select" and not by_name[name]["options"]:
            raise RestUnavailable(call, 0, why=f"no options for {name}")
    return out


def _item(owner: str, number: str, call: str, entry) -> Item:
    if (not isinstance(entry, dict) or not _is_id(entry.get("id"))
            or not isinstance(entry.get("node_id"), str)):
        raise RestUnavailable(call, 0, why="unexpected item shape")
    return Item(owner, str(number), entry["id"], entry["node_id"])


def find_item(run: Runner, owner: str, number: str, repo: str, issue: int) -> Item | None:
    """The open issue's board item, or None when this list does not hold it.
    None is not "not on the board": a closed issue is left out of the list."""
    return find_items(run, owner, number, repo, [issue]).get(int(issue))


def find_items(run: Runner, owner: str, number: str, repo: str, issues: Iterable[int]) -> dict[int, Item]:
    """`find_item` for several named issues with one read of the list. An issue
    that the list does not hold is left out."""
    urls = {f"https://github.com/{repo}/issues/{int(issue)}".lower(): int(issue) for issue in issues}
    call = f"board item of {repo}#{', #'.join(str(issue) for issue in urls.values())}"
    query = quote(f"repo:{repo} is:open", safe="")
    found: dict[int, Item] = {}
    for entry in _pages(run, owner, call, f"{_board(owner, number)}/items?per_page=100&q={query}"):
        content = entry.get("content")
        issue = urls.get(str(content.get("html_url")).lower()) if isinstance(content, dict) else None
        if issue is not None and issue not in found:
            found[issue] = _item(owner, number, call, entry)
    return found


def values(run: Runner, item: Item, wanted: Iterable[dict]) -> dict[str, str | None]:
    """The item's value for each field in `wanted` (entries of `fields`), as text;
    None only where the board says the field is unset."""
    wanted = list(wanted)
    call = f"field values of board item {item.rest_id}"
    ids = ",".join(str(field["rest_id"]) for field in wanted)
    payload = _call(run, item.owner, call,
                    [f"{_board(item.owner, item.number)}/items/{item.rest_id}?fields={ids}"])
    entries = payload.get("fields") if isinstance(payload, dict) else None
    if (not isinstance(entries, list)
            or not all(isinstance(e, dict) and _is_id(e.get("id")) for e in entries)):
        raise RestUnavailable(call, 0, why="unexpected response shape")
    by_id = {entry.get("id"): entry for entry in entries}
    out: dict[str, str | None] = {}
    for field in wanted:
        entry = by_id.get(field["rest_id"])
        if entry is None or "value" not in entry:
            raise RestUnavailable(call, 0, why=f"no {field['name']} entry")
        out[field["name"]] = _value_text(call, field["name"], entry["value"])
    return out


def _value_text(call: str, name: str, value) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(int(value)) if float(value).is_integer() else repr(value)
    # A single select's value is its option, whose own `name` is the text object.
    text = _text(value["name"]) if isinstance(value, dict) and "name" in value else _text(value)
    if text is None:
        raise RestUnavailable(call, 0, why=f"unexpected {name} value shape")
    return text


def add_issue(run: Runner, owner: str, number: str, repo: str, issue: int) -> Item:
    """Add the issue to the board. An issue already there is refused (HTTP 422)."""
    call = f"add {repo}#{issue} to {owner}#{number}"
    repo_owner, repo_name = repo.split("/", 1)
    payload = _call(run, owner, call, [
        "-X", "POST", f"{_board(owner, number)}/items", "-f", "type=Issue",
        "-f", f"owner={repo_owner}", "-f", f"repo={repo_name}", "-F", f"number={int(issue)}"])
    return _item(owner, number, call, payload)


def set_field(run: Runner, item: Item, field: dict, value: str | float) -> None:
    """Write one field: a single select takes its option id, a number field a number."""
    call = f"set {field['name']} on board item {item.rest_id}"
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    # --input, because -F converts integers only and would send 1.5 as text.
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8") as body:
        json.dump({"fields": [{"id": field["rest_id"], "value": value}]}, body)
        body.flush()
        payload = _call(run, item.owner, call, [
            "-X", "PATCH", f"{_board(item.owner, item.number)}/items/{item.rest_id}",
            "--input", body.name])
    if not isinstance(payload, dict) or payload.get("id") != item.rest_id:
        raise RestUnavailable(call, 0, why="unexpected response shape")
