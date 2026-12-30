"""Add an issue to its project board and write its fields."""

import json
import re
import shlex
import sys
from collections.abc import Callable

import board_rest  # harmonic-forge#2055
import gh_issue_common
from gh_issue_board import _fetch_project_context, rest_runner, rest_write
from gh_issue_common import _contained, _repair, STATUS_OPTION_NAME
from gh_issue_route import _ROUTE_STATE


def _set_single_select(item_id: str, project_id: str | None, fields: list[dict],
                        field_name: str, value: str, *, owner: str,
                        rest_item: board_rest.Item | None = None,
                        resolve_project_id: Callable[[], str | None] | None = None) -> bool:
    """Set a project item's single-select field by name, matching the
    option case-insensitively (harmonic-forge#308). Shared by Status/Tier/
    Theme/Venture (harmonic-forge#329 folded the once-separate
    `_set_status_todo` in here -- same shape as `_set_tier`'s, just with a
    literal field name and value instead of both).

    Option lists are read live from `fields` (see `_fetch_project_context`),
    never hardcoded: harmonic-forge#300 established that editing a
    single-select's options wipes every existing assignment, so a
    hardcoded enum here would drift from the real board and a "fix" to
    realign it would be destructive.

    `owner` is the board's owner and is required (harmonic-forge#1681
    sticky-wicket PATCH): `item-edit` names only a project id, so without it
    `projects_env` would hand the vitalharmony projects token to another
    account's board write.

    harmonic-forge#2055: REST first when the caller has the REST item and the
    fields came over REST. `resolve_project_id` is called only when that did
    not write and `project_id` is None.
    """
    value_norm = value.strip().lower()
    field = next((f for f in fields if f.get("name") == field_name), None)
    if field is None:
        print(f"[GH] No {field_name!r} field on the project", file=sys.stderr)
        return False
    option = next(
        (o for o in (field.get("options") or [])
         if str(o.get("name", "")).strip().lower() == value_norm),
        None,
    )
    if option is None:
        available = ", ".join(sorted(o.get("name", "") for o in (field.get("options") or [])))
        print(
            f"[GH] {field_name} field has no option {value!r}. "
            f"Available: {available or '(none)'}",
            file=sys.stderr,
        )
        return False
    if rest_write(rest_item, field, option["id"]):
        print(f"[GH] Set {field_name} = {value.strip()}")
        return True
    if project_id is None and resolve_project_id is not None:
        project_id = resolve_project_id()
    if project_id is None:
        print(f"[GH] Setting {field_name} failed: the project id could not be read", file=sys.stderr)
        return False
    cmd = [
        "gh", "project", "item-edit",
        "--project-id", project_id,
        "--id", item_id,
        "--field-id", field["id"],
        "--single-select-option-id", option["id"],
    ]
    edit_result = gh_issue_common._run_board(cmd, check=False, owner=owner)
    if edit_result.returncode != 0:
        # harmonic-forge#263 AC3: name the exact repair command. Every id
        # is already resolved at this point, so the failing invocation is
        # itself the fix -- the common cause is a transient GraphQL quota
        # blip, where re-running it succeeds immediately.
        print(
            f"[GH] Setting {field_name} failed:\n{edit_result.stderr}\n"
            f"[GH] Repair by re-running:\n  {shlex.join(cmd)}",
            file=sys.stderr,
        )
        return False
    print(f"[GH] Set {field_name} = {value.strip()}")
    return True


def _set_tier(item_id: str, project_id: str | None, fields: list[dict], tier: str, *,
              owner: str, rest_item: board_rest.Item | None = None,
              resolve_project_id: Callable[[], str | None] | None = None) -> bool:
    """Set the project item's Tier field (harmonic-forge#257).

    The legacy numeric `Estimate` fallback is gone. It existed so the rename
    could be non-atomic across two repos and two boards; both boards are
    migrated and the field itself was deleted in hrse#966, so the fallback
    could only ever have written to a field that no longer exists.
    """
    return _set_single_select(item_id, project_id, fields, "Tier", tier, owner=owner,
                              rest_item=rest_item, resolve_project_id=resolve_project_id)


def set_tier(item_id: str, project_owner: str, project_number: str, tier: str) -> bool:
    """Standalone convenience wrapper for ad-hoc/backfill use (fetches its
    own project context) — `add_to_board()` uses the shared-context path
    above instead, since it may also be setting Status in the same call."""
    ctx = _fetch_project_context(project_owner, project_number, ["Tier"])
    if ctx is None:
        return False
    return _set_tier(item_id, ctx["project_id"], ctx["fields"], tier, owner=project_owner,
                     resolve_project_id=ctx.get("resolve_project_id"))


#: harmonic-forge#468: the targeted lookup that replaced a 5000-item scan.
#:
#: Roughly one GraphQL complexity point — it can only ever return this one
#: issue's project items — against hundreds for the board scan this used to do.
_ITEM_ID_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    issue(number: $number) {
      projectItems(first: 10) {
        nodes { id project { number owner { ... on User { login } ... on Organization { login } } } }
      }
    }
  }
}
"""


def _rest_add(issue_url: str, project_owner: str, project_number: str) -> board_rest.Item | None:
    """The issue's board item, added over REST or, when another writer already
    added it, found over REST; None when the caller must use GraphQL."""
    match = re.search(r"github\.com/([^/]+/[^/]+)/issues/(\d+)", issue_url)
    if not match or not board_rest.applies(project_owner):
        return None
    board, issue = (rest_runner, project_owner, project_number), (match[1], int(match[2]))
    try:
        item = board_rest.add_issue(*board, *issue)
        print(f"[GH] Added issue to board #{project_number} (owner: {project_owner})")
        return item
    except board_rest.RestUnavailable as exc:
        board_rest.note_fallback(exc, "looking for an item another writer added")
    try:
        item = board_rest.find_item(*board, *issue)
    except board_rest.RestUnavailable as exc:
        board_rest.note_fallback(exc)
        return None
    if item is not None:
        print(f"[GH] Already on board #{project_number} (added by another writer); setting fields on the existing item")
    return item


def _find_existing_item(issue_url: str, project_owner: str, project_number: str) -> str | None:
    """Project item id for an issue already on the board, or None.

    Only called after `item-add` failed, so this is the rare path — but it used
    to pull **every item on the board** (`--limit 5000`) to find one issue by
    URL, which is precisely the "what is X for issue N" shape harmonic-forge#468
    exists to make cheap. The board scan is gone; this asks the issue directly.

    Derives owner/repo/number from the issue URL rather than taking them as
    parameters, so no caller has to change.
    """
    match = re.search(r"github\.com/([^/]+)/([^/]+)/issues/(\d+)", issue_url)
    if not match:
        return None
    repo_owner, repo_name, issue_number = match.groups()

    result = gh_issue_common._run_board(
        ["gh", "api", "graphql",
         "-f", f"query={_ITEM_ID_QUERY}",
         "-F", f"owner={repo_owner}", "-F", f"repo={repo_name}",
         "-F", f"number={int(issue_number)}"],
        check=False, owner=project_owner,
    )
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout)
        issue = (payload.get("data") or {}).get("repository", {}).get("issue")
        nodes = ((issue or {}).get("projectItems") or {}).get("nodes") or []
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
        return None
    for node in nodes:
        project = node.get("project") or {}
        owner = str((project.get("owner") or {}).get("login") or "")
        # harmonic-forge#992: a board number is unique only within its owner, so
        # another owner's same-numbered item must not receive this board's writes.
        if (str(project.get("number")) == str(project_number)
                and owner.lower() == project_owner.lower()):
            return node.get("id")
    return None


#: Each field's reason after "was requested but not written." Not warnings:
#: each exits non-zero (harmonic-forge#263, #308, #1578).
_FIELD_REASONS = {"Path": "Path is the semantic route's board field (harmonic-forge#1232).",
                  "Status": "The item was added but needs manual triage.",
                  "Tier": "The model-tier gate reads an unset Tier as 'does not escalate'.",
                  "Theme": "Theme is a required reporting-slice field (hrse#966).",
                  "Venture": "Venture is a required reporting-slice field (hrse#966)."}


#: The board fields a filing writes, in write order (harmonic-forge#1578 P3).
_BOARD_FIELDS = ("Path", "Status", "Tier", "Theme", "Venture")


def _requested(route_path: str | None, tier: str | None, theme: str | None,
               venture: str | None) -> dict[str, str]:
    """This filing's board writes, `_BOARD_FIELDS` order: Path only when a route was computed."""
    values = (route_path, STATUS_OPTION_NAME, tier, theme, venture)
    return {name: v for name, v in zip(_BOARD_FIELDS, values, strict=True) if v is not None}


def _not_attempted(requested) -> str:
    """The one "not attempted" text for every board early return (P3)."""
    return "/".join(f for f in _BOARD_FIELDS if f in requested) + " not attempted"


def add_to_board(issue_url: str, project_owner: str, project_number: str, tier: str | None,
                  theme: str | None = None, venture: str | None = None,
                  route_path: str | None = None, failures: list[str] | None = None) -> bool:
    """True when every requested write landed. harmonic-forge#1578: each requested
    field is attempted, and each failure is printed and appended to `failures`."""
    local = failures if failures is not None else []
    fields = _requested(route_path, tier, theme, venture)
    before, skipped = len(local), _not_attempted(fields)
    rest_item = _rest_add(issue_url, project_owner, project_number)  # harmonic-forge#2055
    # --format json returns the item id directly, no item-list scan.
    add_cmd = [
        "gh", "project", "item-add", project_number,
        "--owner", project_owner,
        "--url", issue_url,
        "--format", "json",
    ]
    add_result = None if rest_item is not None else gh_issue_common._run_board(add_cmd, check=False)
    if add_result is None:
        item_id = rest_item.node_id
    elif add_result.returncode != 0:
        # hrse#883: a repo-level auto-add can win the race ("Content already
        # exists"). The item existing is the state wanted; recover its id and
        # carry on to the field writes, never leave it with Tier unset.
        item_id = _find_existing_item(issue_url, project_owner, project_number)
        if item_id is None:
            print(f"[GH] Warning: created issue but failed to add to board:\n{add_result.stderr}", file=sys.stderr)
            local.append(f"board add: not added, so {skipped}; add {issue_url} to board "
                         f"#{project_number} and set them by hand")
            return False
        print(f"[GH] Already on board #{project_number} (added by another writer); setting fields on the existing item")
    else:
        try:
            item_id = json.loads(add_result.stdout)["id"]
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            print(f"[GH] Warning: added to board but could not parse item id: {exc}", file=sys.stderr)
            local.append(f"board add: the item id could not be read, so {skipped}; "
                         "set them on the board by hand")
            return False

        print(f"[GH] Added issue to board #{project_number} (owner: {project_owner})")

    ctx = _contained(local, "board add", f"the item is on board #{project_number} but its fields "
                     f"could not be read, so {skipped}; set them by hand",
                     _fetch_project_context, project_owner, project_number, list(fields))
    if ctx is None:
        if len(local) == before:
            print("[GH] Warning: added to board but could not fetch project context — needs manual triage", file=sys.stderr)
            local.append(f"board add: no project context, so {skipped}; set them on the board by hand")
        return False

    # harmonic-forge#1232: Path runs first, so a later write's failure cannot skip
    # it. harmonic-forge#1578: one failed (or raising) write never skips the next,
    # and each, Path included, is reported with the repair for what stopped it.
    for name, value in fields.items():
        call = ((_set_tier, item_id, ctx["project_id"], ctx["fields"], value) if name == "Tier"
                else (_set_single_select, item_id, ctx["project_id"], ctx["fields"], name, value))
        done = _contained(local, f"{name}={value}", "set it on the board by hand", *call,
                          owner=project_owner, rest_item=rest_item,
                          resolve_project_id=ctx.get("resolve_project_id"))
        if done and name == "Path":
            _ROUTE_STATE["written"] = True
        elif done is False:
            fix = _repair(_field_repair, ctx["fields"], name, value)
            print(f"[GH] ERROR: {name}={value} was requested but not written. "
                  f"{_FIELD_REASONS[name]} Repair: {fix}", file=sys.stderr)
            local.append(f"{name}={value}: not written; {fix}")
    return len(local) == before


def _field_repair(fields: list[dict], name: str, value: str) -> str:
    """harmonic-forge#1578: the repair for an unwritten field, from the check that
    stopped it, in words (P2)."""
    field = next((f for f in fields if f.get("name") == name), None)
    if field is None:
        return f"the board has no {name} field; add it, then set {name}={value} by hand"
    if not any(str(o.get("name", "")).strip().lower() == value.strip().lower()
               for o in field.get("options") or []):
        return f"the {name} field has no {value!r} option (listed above); set {name} by hand"
    return f"the item-edit failed (see the [GH] line); set {name}={value} on the board by hand"
