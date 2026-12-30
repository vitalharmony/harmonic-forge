#!/usr/bin/env python3
"""Set Tier, Theme, Venture or Sequence on an issue already on its board (harmonic-forge#989).

`gh_issue.py` writes these fields only at filing, and its `--title` is
required, so it cannot set one on an existing issue. `l1_post.py` refuses a
handoff missing any of Tier, Theme or Venture and names this command as the fix.

    board_fields.py set --repo R --issue N [--tier T] [--theme X] [--venture Y] [--sequence S]
    board_fields.py order --repo R --issues N1,N2,... [--start 100] [--step 100] [--dry-run]

Sequence is the board's NUMBER field, a stable sparse rank (hrse#809;
harmonic-forge#1681). `set --sequence` writes one rank. `order` writes the
ranks start, start+step, ... to the listed issues in list order (at most
`MAX_ORDER_ISSUES` per call; continue a longer ordering with `--start`),
reading every item and current rank in one batched query before any write,
skipping an issue already at its target (`unchanged`), and verifying every
write in one batched re-read. Sequence's type is read live before any write.
`order --dry-run` makes the same reads and refusals, prints each planned
write as `#N: <current> -> <target>` (an unchanged one marked skip), and
writes nothing.

Writes only the fields it is given, never Status: it deliberately does not
call `gh_issue.add_to_board`, which resets Status to Todo (`gh_issue.py:486`)
and would move an in-progress card. Every written field is re-read fresh and
compared, so a write never fails silently (harmonic-forge#263). Every board
command is built here from typed values and routed by `gh_issue_common._run_board`,
so the token is chosen by `projects_token.projects_env`, never by argv text.

Exit codes: 0 every field written and verified; 1 a query, write or re-read
failed or disagreed; 2 a refusal (bad option, not on the board, cross-owner
board, nothing to set, a Sequence that is missing or not a number field, a
bad `order` list).
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shlex
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import board_rest
import gh_issue
import gh_issue_common
import item_list_cache

#: CLI flag -> board field name, in the order they are written and reported.
FIELD_FLAGS = (("tier", "Tier"), ("theme", "Theme"), ("venture", "Venture"))

#: The NUMBER field `--sequence` and `order` write (harmonic-forge#1681). Kept
#: out of `FIELD_FLAGS`, whose fields are single-selects with live options.
SEQUENCE = "Sequence"

#: The most issues one `order` call writes, so a call stays under 50 network calls.
MAX_ORDER_ISSUES = 40

#: Sequence's id and type on board `$owner`#`$number`. `field-list` gives no
#: dataType, so it cannot tell a NUMBER field from a TEXT one.
_SEQUENCE_FIELD_QUERY = 'query($owner:String!,$number:Int!){ repositoryOwner(login:$owner){ ... on ProjectV2Owner { projectV2(number:$number){ field(name:"Sequence"){ ... on ProjectV2Field { id name dataType } } } } } }'

#: The item lookup, matching owner login plus board number. `_find_existing_item`
#: is not reused: it matches the number but not the owner, and returns None on a
#: query error, which would read a quota blip as "not on board".
_ITEM_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    issue(number: $number) {
      projectItems(first: 20) {
        nodes {
          id
          project { number owner { ... on User { login } ... on Organization { login } } }
        }
      }
    }
  }
}
"""


class ItemQueryError(Exception):
    """The item lookup itself failed. Never the same as "not on the board"."""


class SequenceRefusal(Exception):
    """The board has no Sequence field, or it is not a NUMBER field."""


def board_runner(owner: str):
    """A `run` for item_list_cache reads of board `owner`: every call goes
    through gh_issue_common._run_board, so in a lane it carries the projects token
    for a vitalharmony board (harmonic-forge#1396)."""
    return lambda cmd: gh_issue_common._run_board(cmd, check=False, owner=owner)


def find_item(repo: str, issue: int, board_owner: str, board_number: str) -> str | None:
    """The issue's item id on board `board_owner`#`board_number`, or None if it is not there.

    Only valid for a board owned by the repo's owner: `issue.projectItems` is
    blind to a user-owned board on an organization repo (harmonic-forge#820),
    which is why `main` refuses cross-owner repos before reaching here.
    """
    repo_owner, repo_name = repo.split("/", 1)
    result = gh_issue_common._run_board(
        ["gh", "api", "graphql", "-f", f"query={_ITEM_QUERY}",
         "-F", f"owner={repo_owner}", "-F", f"repo={repo_name}", "-F", f"number={int(issue)}"],
        check=False, owner=board_owner,  # harmonic-forge#1396: the board decides the token
    )
    if result.returncode != 0:
        raise ItemQueryError((result.stderr or "").strip() or "gh api graphql failed")
    try:
        payload = json.loads(result.stdout)
        if payload.get("errors"):
            raise ItemQueryError(json.dumps(payload["errors"]))
        issue_node = payload["data"]["repository"]["issue"]
        if issue_node is None:
            raise ItemQueryError(f"{repo}#{issue} does not exist")
        nodes = issue_node["projectItems"]["nodes"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ItemQueryError(f"unexpected response shape: {exc}") from exc
    for node in nodes or []:
        project = (node or {}).get("project") or {}
        owner = str((project.get("owner") or {}).get("login", ""))
        if str(project.get("number")) == str(board_number) and owner.lower() == board_owner.lower():
            return node.get("id")
    return None


def _rest_item(repo: str, issue: int, owner: str, number: str) -> board_rest.Item | None:
    """The issue's board item over REST (harmonic-forge#2055), or None when
    `find_item` must decide: only GraphQL says "not on the board"."""
    if not board_rest.applies(owner):
        return None
    try:
        return board_rest.find_item(gh_issue.rest_runner, owner, number, repo, issue)
    except board_rest.RestUnavailable as exc:
        board_rest.note_fallback(exc)
        return None


def _sequence_field(owner: str, number: str, fields: list[dict]) -> dict:
    """Sequence's field on board `owner`#`number`, as an entry with its `id`.
    Raises SequenceRefusal when the board has none or it is not a NUMBER field,
    ItemQueryError when the read itself fails. `owner` and `number` come from
    `resolve_board_for_repo`, never argv. `fields` read over REST carry the
    type; any other list, or one without Sequence, is settled by GraphQL."""
    entry = next((f for f in fields if f.get("name") == SEQUENCE and "data_type" in f), None)
    if entry is not None:
        if entry["data_type"] != "number":
            raise SequenceRefusal(f"{SEQUENCE} on board {owner}#{number} is "
                                  f"{entry['data_type']!r}, not a NUMBER field")
        return entry
    result = gh_issue_common._run_board(
        ["gh", "api", "graphql", "-f", f"query={_SEQUENCE_FIELD_QUERY}",
         "-F", f"owner={owner}", "-F", f"number={int(number)}"],
        check=False, owner=owner,
    )
    if result.returncode != 0:
        raise ItemQueryError((result.stderr or "").strip() or "gh api graphql failed")
    try:
        payload = json.loads(result.stdout)
        if payload.get("errors"):
            raise ItemQueryError(json.dumps(payload["errors"]))
        project = payload["data"]["repositoryOwner"]["projectV2"]
        field = project["field"] if project else None
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ItemQueryError(f"unexpected response shape: {exc}") from exc
    if not field or not field.get("id"):
        raise SequenceRefusal(f"board {owner}#{number} defines no {SEQUENCE!r} field")
    if field.get("dataType") != "NUMBER":
        raise SequenceRefusal(f"{SEQUENCE} on board {owner}#{number} is {field.get('dataType')!r}, "
                              "not a NUMBER field")
    return {"id": str(field["id"]), "name": SEQUENCE}


def _fmt(value: float) -> str:
    """A rank as gh and a reader see it: an integral float prints as an int."""
    value = float(value)
    return str(int(value)) if value.is_integer() else repr(value)


def _set_number(item_id: str, project_id: str | None, field: dict, value: float, *,
                owner: str, rest_item: board_rest.Item | None = None,
                resolve_project_id: Callable[[], str | None] | None = None) -> bool:
    """Write one number field value. Every id is read from GitHub and the value
    is a float, so the command is this function's own; `_run_board` picks the
    token from `owner`, the board's owner, which is required because `item-edit`
    names only a project id (sticky-wicket PATCH, harmonic-forge#1681). REST
    first when `rest_item` is given, as `gh_issue._set_single_select` (#2055)."""
    if gh_issue.rest_write(rest_item, field, value):
        return True
    if project_id is None and resolve_project_id is not None:
        project_id = resolve_project_id()
    if project_id is None:
        print(f"[board-fields] Setting {SEQUENCE} failed: the project id could not be read",
              file=sys.stderr)
        return False
    cmd = ["gh", "project", "item-edit", "--project-id", project_id, "--id", item_id,
           "--field-id", field["id"], "--number", _fmt(value)]
    result = gh_issue_common._run_board(cmd, check=False, owner=owner)
    if result.returncode != 0:
        print(f"[board-fields] Setting {SEQUENCE} failed:\n{result.stderr}\n"
              f"[board-fields] Repair by re-running:\n  {shlex.join(cmd)}", file=sys.stderr)
        return False
    return True


def _number_matches(actual, expected: float) -> bool:
    if actual is None or isinstance(actual, bool):
        return False
    try:
        return float(actual) == float(expected)
    except (TypeError, ValueError):
        return False


def _rest_reread(item: board_rest.Item | None, fields: list[dict],
                 names: list[str]) -> dict[str, str | None] | None:
    """The written fields re-read by item id over REST, or None when each must
    be re-read over GraphQL."""
    wanted = [f for f in fields if f.get("name") in names and f.get("rest_id") is not None]
    if item is None or not names or len(wanted) != len(names):
        return None
    try:
        return board_rest.values(gh_issue.rest_runner, item, wanted)
    except board_rest.RestUnavailable as exc:
        board_rest.note_fallback(exc)
        return None


def _cross_owner_refusal(repo: str, owner: str, number: str) -> bool:
    if owner.lower() != repo.split("/", 1)[0].lower():
        # Operator ruling, 2026-10-13: "refuse kenekted". Resolving an item on a
        # user-owned board from an org repo needs the #820 cross-owner resolver.
        print(f"[board-fields] {repo}'s board is {owner}#{number}, owned by a different account "
              "than the repo. Cross-owner boards are not supported yet (harmonic-forge#989); "
              "set the fields in the board UI.", file=sys.stderr)
        return True
    return False


def cmd_set(args: argparse.Namespace) -> int:
    wanted = [(name, getattr(args, flag)) for flag, name in FIELD_FLAGS
              if getattr(args, flag) is not None]
    if not wanted and args.sequence is None:
        print("[board-fields] nothing to set: pass at least one of --tier, --theme, --venture, "
              "--sequence", file=sys.stderr)
        return 2
    repo = args.repo.strip()
    owner, number = gh_issue.resolve_board_for_repo(repo)
    if _cross_owner_refusal(repo, owner, number):
        return 2
    rest_item = _rest_item(repo, args.issue, owner, number)
    try:
        item_id = (rest_item.node_id if rest_item is not None
                   else find_item(repo, args.issue, owner, number))
    except ItemQueryError as exc:
        print(f"[board-fields] cannot look up {repo}#{args.issue}'s board item: {exc}",
              file=sys.stderr)
        return 1
    if item_id is None:
        print(f"[board-fields] {repo}#{args.issue} is not on board {owner}#{number}. Add it first:\n"
              f"  gh project item-add {number} --owner {owner} "
              f"--url https://github.com/{repo}/issues/{args.issue}", file=sys.stderr)
        return 2
    ctx = gh_issue._fetch_project_context(owner, number, [name for name, _ in wanted])
    if ctx is None:
        print(f"[board-fields] cannot read project {owner}#{number}", file=sys.stderr)
        return 1
    # Every option is checked before anything is written, so a typo in one
    # flag never leaves the item half-edited.
    errors = [e for e in (gh_issue.board_option_error(ctx["fields"], name, value) for name, value in wanted) if e]
    if errors:
        for error in errors:
            print(f"[board-fields] {error}", file=sys.stderr)
        return 2
    sequence_field = None
    if args.sequence is not None:
        try:
            sequence_field = _sequence_field(owner, number, ctx["fields"])
        except SequenceRefusal as exc:
            print(f"[board-fields] {exc}; nothing was written", file=sys.stderr)
            return 2
        except ItemQueryError as exc:
            print(f"[board-fields] cannot read {SEQUENCE}'s type on {owner}#{number}: {exc}",
                  file=sys.stderr)
            return 1
    ok = True
    written = []
    rest = {"rest_item": rest_item, "resolve_project_id": ctx.get("resolve_project_id")}
    for name, value in wanted:
        if gh_issue._set_single_select(item_id, ctx["project_id"], ctx["fields"], name, value,
                                       owner=owner, **rest):
            written.append((name, value))
        else:
            ok = False
    sequence_written = False
    if sequence_field is not None:
        sequence_written = _set_number(item_id, ctx["project_id"], sequence_field, args.sequence,
                                       owner=owner, **rest)
        ok = ok and sequence_written
    reread = _rest_reread(rest_item, ctx["fields"],
                          [name for name, _ in written] + [SEQUENCE] * sequence_written)
    for name, value in written:
        try:
            actual = reread[name] if reread is not None else item_list_cache.fetch_issue_field(
                repo, args.issue, number, field=name, run=board_runner(owner),
                ttl=0, owner=owner)
        except item_list_cache.GhItemListError as exc:
            print(f"[board-fields] cannot re-read {name}: {exc}", file=sys.stderr)
            ok = False
            continue
        if not _matches(actual, value):
            print(f"[board-fields] {name} re-read as {actual!r}, expected {value!r}",
                  file=sys.stderr)
            ok = False
        else:
            print(f"[board-fields] verified {name} = {actual}")
    if sequence_written:
        try:
            actual = reread[SEQUENCE] if reread is not None else item_list_cache.fetch_issue_field(
                repo, args.issue, number, field=SEQUENCE, run=board_runner(owner),
                ttl=0, owner=owner)
        except item_list_cache.GhItemListError as exc:
            print(f"[board-fields] cannot re-read {SEQUENCE}: {exc}", file=sys.stderr)
            return 1
        if not _number_matches(actual, args.sequence):
            print(f"[board-fields] {SEQUENCE} re-read as {actual!r}, expected "
                  f"{_fmt(args.sequence)!r}", file=sys.stderr)
            ok = False
        else:
            print(f"[board-fields] verified {SEQUENCE} = {_fmt(args.sequence)}")
    return 0 if ok else 1


def _matches(actual: str | None, expected: str) -> bool:
    return isinstance(actual, str) and actual.strip().lower() == expected.strip().lower()


_ISSUE_TOKEN = re.compile(r"#?[0-9]+", re.ASCII)


def _parse_issues(text: str) -> list[int]:
    """`--issues` as positive ints. Surrounding whitespace and one leading `#`
    are tolerated, nothing else. Raises ValueError naming the problem."""
    issues = []
    for token in text.split(","):
        token = token.strip()
        if not _ISSUE_TOKEN.fullmatch(token) or int(token.lstrip("#")) <= 0:
            raise ValueError(f"{token!r} is not a positive issue number")
        issues.append(int(token.lstrip("#")))
    seen = set()
    for issue in issues:
        if issue in seen:
            raise ValueError(f"#{issue} is listed more than once")
        seen.add(issue)
    return issues


def _batch_query(count: int) -> str:
    """One aliased query reading `count` issues' board items and Sequence values.
    The document varies only by `count`; every issue number is a typed `$nK` variable."""
    params = "".join(f", $n{k}: Int!" for k in range(count))
    aliases = "\n".join(
        f"    i{k}: issue(number: $n{k}) {{ projectItems(first: 20) {{ nodes {{ id "
        "project { number owner { ... on User { login } ... on Organization { login } } } "
        'value: fieldValueByName(name: "Sequence") { ... on ProjectV2ItemFieldNumberValue { number } } '
        "} } }"
        for k in range(count))
    return (f"query($owner: String!, $repo: String!{params}) {{\n"
            f"  repository(owner: $owner, name: $repo) {{\n{aliases}\n  }}\n}}")


def _batch_items(repo: str, issues: list[int], board_owner: str,
                 board_number: str) -> dict[int, tuple[str | None, float | None]]:
    """Each issue's (item id on the board, current Sequence), in one call. The
    item id is None for an issue not on the board. Raises ItemQueryError."""
    repo_owner, repo_name = repo.split("/", 1)
    query = _batch_query(len(issues))
    cmd = ["gh", "api", "graphql", "-f", f"query={query}",
           "-F", f"owner={repo_owner}", "-F", f"repo={repo_name}"]
    for k, issue in enumerate(issues):
        cmd += ["-F", f"n{k}={int(issue)}"]
    result = gh_issue_common._run_board(cmd, check=False, owner=board_owner)
    if result.returncode != 0:
        raise ItemQueryError((result.stderr or "").strip() or "gh api graphql failed")
    out: dict[int, tuple[str | None, float | None]] = {}
    try:
        payload = json.loads(result.stdout)
        if payload.get("errors"):
            raise ItemQueryError(json.dumps(payload["errors"]))
        repository = payload["data"]["repository"]
        for k, issue in enumerate(issues):
            issue_node = repository[f"i{k}"]
            if issue_node is None:
                raise ItemQueryError(f"{repo}#{issue} does not exist")
            found: tuple[str | None, float | None] = (None, None)
            for node in issue_node["projectItems"]["nodes"] or []:
                project = (node or {}).get("project") or {}
                owner = str((project.get("owner") or {}).get("login", ""))
                if str(project.get("number")) == str(board_number) and owner.lower() == board_owner.lower():
                    number = ((node.get("value") or {}).get("number"))
                    found = (node.get("id"), float(number) if number is not None else None)
                    break
            out[issue] = found
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise ItemQueryError(f"unexpected response shape: {exc}") from exc
    return out


def _order_ranks(start: float, step: float, count: int) -> list[float]:
    """The ranks start, start+step, ... for `count` issues. Raises ValueError
    when one is not finite, or when two collide once converted the way the
    write sends them (`_fmt`), e.g. a huge start with a tiny step
    (harmonic-forge#1681 pass 1, survivor 2)."""
    ranks = [start + i * step for i in range(count)]
    for i, rank in enumerate(ranks):
        if not math.isfinite(rank):
            raise ValueError(f"--start {_fmt(start)} --step {_fmt(step)} gives issue {i + 1} "
                             f"a rank that is not a finite number ({rank!r})")
    sent = [float(_fmt(rank)) for rank in ranks]
    if len(set(sent)) != len(sent):
        raise ValueError(f"--start {_fmt(start)} --step {_fmt(step)} gives two issues the same "
                         "rank at float precision; use a smaller --start or a larger --step")
    return ranks


def cmd_order(args: argparse.Namespace) -> int:
    try:
        issues = _parse_issues(args.issues)
    except ValueError as exc:
        print(f"[board-fields] --issues: {exc}; nothing was written", file=sys.stderr)
        return 2
    if len(issues) > MAX_ORDER_ISSUES:
        print(f"[board-fields] --issues lists {len(issues)} issues; one call orders at most "
              f"{MAX_ORDER_ISSUES}. Order the rest in a second call whose --start continues the "
              "ranks.", file=sys.stderr)
        return 2
    if args.step <= 0:
        print(f"[board-fields] --step must be positive, got {_fmt(args.step)}", file=sys.stderr)
        return 2
    try:
        ranks = _order_ranks(args.start, args.step, len(issues))
    except ValueError as exc:
        print(f"[board-fields] {exc}; nothing was written", file=sys.stderr)
        return 2
    repo = args.repo.strip()
    owner, number = gh_issue.resolve_board_for_repo(repo)
    if _cross_owner_refusal(repo, owner, number):
        return 2
    # The `=` form keeps a value such as -1e-07 one token argparse cannot read
    # as an option (harmonic-forge#1681 pass 1, survivor 3); shlex.join quotes it.
    rerun = shlex.join(["python3", str(Path(__file__).resolve()), "order", "--repo", repo,
                        "--issues", ",".join(str(i) for i in issues),
                        f"--start={_fmt(args.start)}", f"--step={_fmt(args.step)}"])
    ctx = gh_issue._fetch_project_context(owner, number, ())
    if ctx is None:
        print(f"[board-fields] cannot read project {owner}#{number}", file=sys.stderr)
        return 1
    try:
        field = _sequence_field(owner, number, ctx["fields"])
    except SequenceRefusal as exc:
        print(f"[board-fields] {exc}; nothing was written", file=sys.stderr)
        return 2
    except ItemQueryError as exc:
        print(f"[board-fields] cannot read {SEQUENCE}'s type on {owner}#{number}: {exc}",
              file=sys.stderr)
        return 1
    try:
        before = _batch_items(repo, issues, owner, number)
    except ItemQueryError as exc:
        print(f"[board-fields] cannot read the listed issues' board items: {exc}", file=sys.stderr)
        return 1
    missing = [issue for issue in issues if before[issue][0] is None]
    if missing:
        for issue in missing:
            print(f"[board-fields] {repo}#{issue} is not on board {owner}#{number}. Add it first:\n"
                  f"  gh project item-add {number} --owner {owner} "
                  f"--url https://github.com/{repo}/issues/{issue}", file=sys.stderr)
        print("[board-fields] nothing was written", file=sys.stderr)
        return 2
    targets = dict(zip(issues, ranks))
    if args.dry_run:
        # Operator ruling D23 (harmonic-forge#1681): every read and refusal above
        # has run; print the plan and stop before the first item-edit.
        planned = 0
        for issue in issues:
            current = before[issue][1]
            shown = "unset" if current is None else _fmt(current)
            if _number_matches(current, targets[issue]):
                print(f"[board-fields] #{issue}: {shown} -> {_fmt(targets[issue])} (skip: unchanged)")
            else:
                planned += 1
                print(f"[board-fields] #{issue}: {shown} -> {_fmt(targets[issue])}")
        print(f"[board-fields] dry run: {planned} write(s) planned; nothing was written")
        return 0
    unchanged, written, failed = set(), [], []
    for issue in issues:
        item_id, current = before[issue]
        if _number_matches(current, targets[issue]):
            unchanged.add(issue)
        # `order` writes over GraphQL, which needs the project id; it is read
        # only here, so a dry run never reads it (harmonic-forge#2055).
        elif _set_number(item_id, ctx["project_id"], field, targets[issue], owner=owner,
                         resolve_project_id=ctx.get("resolve_project_id")):
            written.append(issue)
        else:
            failed.append(issue)
    after: dict = {}
    if written:
        try:
            after = _batch_items(repo, written, owner, number)
        except ItemQueryError as exc:
            print(f"[board-fields] cannot re-read {SEQUENCE}: {exc}", file=sys.stderr)
            failed += written
            written = []
    unverified = list(failed)
    for issue in issues:
        target = _fmt(targets[issue])
        if issue in unchanged:
            print(f"[board-fields] #{issue} unchanged {SEQUENCE} = {target}")
        elif issue in written:
            actual = after.get(issue, (None, None))[1]
            if _number_matches(actual, targets[issue]):
                print(f"[board-fields] #{issue} verified {SEQUENCE} = {target}")
            else:
                shown = None if actual is None else _fmt(actual)
                print(f"[board-fields] #{issue} {SEQUENCE} re-read as {shown!r}, expected {target!r}",
                      file=sys.stderr)
                unverified.append(issue)
        else:
            print(f"[board-fields] #{issue} {SEQUENCE} not verified (write or re-read failed), "
                  f"expected {target!r}", file=sys.stderr)
    if unverified:
        print(f"[board-fields] not verified: {', '.join(f'#{i}' for i in issues if i in unverified)}."
              f" Re-run the order (unchanged ranks are skipped):\n  {rerun}", file=sys.stderr)
        return 1
    return 0


def _finite_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError(f"{text!r} is not a finite number")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    set_parser = sub.add_parser("set", help="set board fields on an existing issue")
    set_parser.add_argument("--repo", required=True, help="owner/name")
    set_parser.add_argument("--issue", required=True, type=int, help="issue number")
    set_parser.add_argument("--tier", help="Tier: fast | standard | deep")
    set_parser.add_argument("--theme", help="Theme; options are read live from the board")
    set_parser.add_argument("--venture", help="Venture; options are read live from the board")
    set_parser.add_argument("--sequence", type=_finite_float,
                            help="Sequence: a number (a sparse rank, e.g. 1200)")
    order_parser = sub.add_parser(
        "order", help="write sparse Sequence ranks to a list of issues, in list order")
    order_parser.add_argument("--repo", required=True, help="owner/name")
    order_parser.add_argument("--issues", required=True,
                              help=f"comma-separated issue numbers, at most {MAX_ORDER_ISSUES}")
    order_parser.add_argument("--start", type=_finite_float, default=100.0,
                              help="rank of the first issue (default 100)")
    order_parser.add_argument("--step", type=_finite_float, default=100.0,
                              help="rank gap between issues (default 100)")
    order_parser.add_argument("--dry-run", action="store_true",
                              help="read and check everything, print the planned writes, write nothing")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return cmd_order(args) if args.command == "order" else cmd_set(args)


if __name__ == "__main__":
    sys.exit(main())
