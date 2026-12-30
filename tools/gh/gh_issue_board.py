"""Find a repo's project board and read its fields, for gh_issue.py and board_fields.py."""

import functools
import json
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

import board_rest  # harmonic-forge#2055
import gh_issue_common


# harmonic-forge#107: the board a repo's issues belong on is a property of the
# REPO, not of whichever shell happened to invoke this. Resolving it from
# $GH_PROJECT_OWNER/$GH_PROJECT_NUMBER meant a session working out of HRSE2
# filed harmonic-forge issues straight onto board #1 -- silently, because the
# add succeeded, just onto the wrong board.
#
# Exhaustive by design, and unmapped is a hard failure rather than a fallback.
# A default would reintroduce exactly the silent-misroute this fixes: a new
# repo would quietly inherit some other project's board. Adding a repo here is
# a one-line change and a deliberate act.
#
# A board is per VENTURE, not per repo: cymagraph-infra's items live on board #1
# alongside hrse's (hrse#979) because those repos ship one CymaGraph release.
# openclaw-projects has its own #4 (harmonic-forge#605) -- it is its own
# venture, feeding the products while belonging to none.
def _load_repo_boards() -> dict[str, tuple[str, str]]:
    """From `projects.toml` (harmonic-forge#498), not a local copy.

    This dict and `repo_hygiene.py`'s `_REPO_BOARDS` were verbatim duplicates
    -- the latter's own comment said so -- so onboarding a repo meant editing
    two files and forgetting one meant issues filed onto the wrong board,
    silently, which is the failure harmonic-forge#107 fixed once already.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "onboard"))
    from manifest import repo_boards

    return repo_boards()


REPO_BOARDS: dict[str, tuple[str, str]] = _load_repo_boards()


def refuse_overlay_only_board(repo: str, step: str) -> None:
    """`manifest_invoking.refuse_board_ci` as a `[GH]` SystemExit (ruling D13)."""
    import manifest_invoking  # harmonic-forge#1579: the D13 guard only
    try:
        manifest_invoking.refuse_board_ci(repo, step)
    except manifest_invoking.OverlayOnlyRefusal as exc:
        raise SystemExit(f"[GH] {exc}") from None
    except manifest_invoking.ManifestError:
        return  # not overlay-only: the caller's own refusal stands


def resolve_board_for_repo(repo: str) -> tuple[str, str]:
    """Board (owner, number) for a repo. Fails loudly if unmapped.

    Deliberately raises rather than returning None: every caller that reaches
    here has already decided a board is wanted, so a soft failure would just
    reproduce the silent no-board case this issue exists to remove.

    `REPO_BOARDS` keys are lowercased (`manifest.normalize_repo`), because
    `--repo` is a real GitHub owner/name and GitHub repo names are
    case-insensitive. Every repo onboarded so far happened to be all-lowercase
    already, so an exact-match lookup here never surfaced the mismatch until
    LeasePAL-ML/LeasePAL-App-Prototype (harmonic-forge#800) -- the first
    mixed-case one.

    A repo known only from its forge.toml refuses by name (harmonic-forge#1579
    ruling D13, `manifest_invoking.refuse_board_ci`).
    """
    try:
        return REPO_BOARDS[repo.strip().lower()]
    except KeyError:
        refuse_overlay_only_board(repo, "board item-add")
        raise SystemExit(
            f"[GH] No project board mapped for {repo!r}.\n"
            f"[GH] Known repos: {', '.join(sorted(REPO_BOARDS))}.\n"
            f"[GH] Add it to projects.toml in harmonic-forge (NOT to gh_issue.py -- REPO_BOARDS is computed from that manifest since harmonic-forge#498), or pass "
            f"--project-owner/--project-number explicitly to override."
        ) from None


def rest_runner(cmd: list[str], owner: str) -> subprocess.CompletedProcess:
    """`_run_board` in the shape `board_rest` calls (harmonic-forge#2055)."""
    return gh_issue_common._run_board(cmd, check=False, owner=owner)


def _rest_fields(owner: str, number: str, names: Iterable[str]) -> list[dict] | None:
    """The board's fields over REST, or None when the caller must use GraphQL.
    `names` are the fields the caller needs."""
    if not board_rest.applies(owner):
        return None
    try:
        return board_rest.fields(rest_runner, owner, number, names)
    except board_rest.RestUnavailable as exc:
        board_rest.note_fallback(exc)
        return None


def _project_id(project_owner: str, project_number: str) -> str | None:
    """The project's GraphQL id, which only a GraphQL write needs."""
    view_result = gh_issue_common._run_board(
        ["gh", "project", "view", project_number, "--owner", project_owner, "--format", "json"],
        check=False,
    )
    if view_result.returncode != 0:
        print(f"[GH] project view failed:\n{view_result.stderr}", file=sys.stderr)
        return None
    try:
        return json.loads(view_result.stdout)["id"]
    except (json.JSONDecodeError, KeyError) as exc:
        print(f"[GH] Could not parse project id: {exc}", file=sys.stderr)
        return None


def _fetch_project_context(project_owner: str, project_number: str,
                           names: Iterable[str]) -> dict | None:
    """The board's fields and project id, read once and shared by every field
    write in a single `add_to_board()` invocation (harmonic-forge#203).
    `names` are the fields the caller will write.

    Fields read over REST (harmonic-forge#2055) leave `project_id` None:
    `resolve_project_id` reads it on its first call and keeps the answer, a
    failure included."""
    resolve = functools.cache(lambda: _project_id(project_owner, project_number))
    rest_fields = _rest_fields(project_owner, project_number, names)
    if rest_fields is not None:
        return {"project_id": None, "fields": rest_fields, "resolve_project_id": resolve}
    project_id = resolve()
    if project_id is None:
        return None

    fields_result = gh_issue_common._run_board(
        ["gh", "project", "field-list", project_number, "--owner", project_owner, "--format", "json",
         "--limit", str(FILING_FIELD_LIST_LIMIT)],
        check=False,
    )
    if fields_result.returncode != 0:
        print(f"[GH] field-list failed:\n{fields_result.stderr}", file=sys.stderr)
        return None
    try:
        fields = json.loads(fields_result.stdout)["fields"]
    except (json.JSONDecodeError, KeyError) as exc:
        print(f"[GH] Could not parse field list: {exc}", file=sys.stderr)
        return None

    return {"project_id": project_id, "fields": fields, "resolve_project_id": resolve}


#: harmonic-forge#1748: the board fields a filing must carry wherever the
#: target board defines them, as (flag, field name). Equal to
#: `l1_post.BOARD_FIELDS_REQUIRED` (a test asserts it), because the handoff that
#: must follow the filing (R-0039) is refused without each of them.
FILING_REQUIRED_FIELDS = (("tier", "Tier"), ("theme", "Theme"), ("venture", "Venture"))
#: The `gh project field-list` page size, as `l1_post.FIELD_LIST_LIMIT`.
FILING_FIELD_LIST_LIMIT = 100


def board_option_error(fields: list[dict], name: str, value: str) -> str | None:
    """Why `value` cannot be written to field `name`, or None. Read from the
    live field list, never a hardcoded enum (harmonic-forge#300). Shared by the
    pre-create filing check and `board_fields.py set` (harmonic-forge#1748)."""
    field = next((f for f in fields if f.get("name") == name), None)
    if field is None:
        return f"the board defines no {name!r} field"
    options = [str(o.get("name", "")) for o in (field.get("options") or [])]
    if value.strip().lower() not in {o.strip().lower() for o in options}:
        return f"{name} has no option {value!r}. Valid options: {', '.join(sorted(options)) or '(none)'}"
    return None


def _graphql_filing_fields(owner: str, number: str) -> tuple[list[dict] | None, str]:
    """`(fields, "")` from one `field-list` read, or `(None, why)`."""
    result = gh_issue_common._run_board(["gh", "project", "field-list", number, "--owner", owner,
                                         "--format", "json", "--limit", str(FILING_FIELD_LIST_LIMIT)],
                                        check=False, owner=owner)
    if result.returncode != 0:
        return None, (result.stderr or "").strip() or f"exit {result.returncode}"
    try:
        payload = json.loads(result.stdout)
        fields = payload["fields"]
        names = {str(field["name"]) for field in fields}
        total = payload.get("totalCount")
    except (json.JSONDecodeError, KeyError, TypeError):
        return None, "unexpected response shape"
    if not names:
        return None, "empty field list"
    if total is not None and total != len(fields):
        return None, f"{len(fields)} of {total} fields returned"
    if len(fields) >= FILING_FIELD_LIST_LIMIT:
        return None, f"{len(fields)} fields, the read limit"
    return fields, ""


def filing_board_field_errors(owner: str, number: str,
                              values: dict[str, str | None]) -> list[str]:
    """harmonic-forge#1748: every reason this filing's Tier/Theme/Venture would
    later fail the handoff's board-field gate, read before the issue exists.

    `values` maps each flag in FILING_REQUIRED_FIELDS to its value (None when
    omitted). A field the board does not define is not required, as in
    `l1_post.validate_board_fields_set`. A failed field-list read is one error
    and is never read as "the board defines no fields" (AC4).
    """
    board = f"{owner}#{number}"
    fields = _rest_fields(owner, number, [name for _flag, name in FILING_REQUIRED_FIELDS])
    if fields is None:
        fields, why = _graphql_filing_fields(owner, number)
        if fields is None:
            return [f"cannot read the field list of board {board} ({why}), so its required "
                    "Tier/Theme/Venture could not be checked; nothing was filed"]
    names = {str(field["name"]) for field in fields}
    errors: list[str] = []
    for flag, name in FILING_REQUIRED_FIELDS:
        value = values.get(flag)
        if name not in names:
            # Not required here, but a value given for it cannot be written
            # after creation either (preclose pass 1), so it refuses now.
            if value is not None:
                errors.append(f"--{flag}: board {board} defines no {name!r} field; "
                              f"drop --{flag}")
            continue
        if value is None:
            field = next(f for f in fields if str(f.get("name")) == name)
            options = sorted(str(o.get("name", "")) for o in (field.get("options") or []))
            errors.append(f"--{flag} is required: board {board} defines {name}, and l1_post.py "
                          f"refuses a handoff without it. Valid options: "
                          f"{', '.join(options) or '(none)'}")
            continue
        problem = board_option_error(fields, name, value)
        if problem:
            errors.append(f"--{flag}: {problem}")
    return errors


def rest_write(rest_item: board_rest.Item | None, field: dict, value: str | float) -> bool:
    """Write one field over REST; False when the caller must use GraphQL."""
    if rest_item is None or field.get("rest_id") is None:
        return False
    try:
        board_rest.set_field(rest_runner, rest_item, field, value)
    except board_rest.RestUnavailable as exc:
        board_rest.note_fallback(exc)
        return False
    return True
