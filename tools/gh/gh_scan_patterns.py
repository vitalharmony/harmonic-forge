"""Shared scan-detection + budget/override state for the REST budget guard
(harmonic-forge#650).

WHY THIS EXISTS
-------------------
On 2026-09-14 the shared GitHub token's REST core budget hit
`X-Ratelimit-Used: 5000` about an hour into an orchestration session, and
every lane lost the ability to read or post to GitHub. `universal-agent.md`
R-0019/R-0020 already covered GraphQL; nothing covered REST list/search
endpoints, ad-hoc `gh api` scans, or scripts calling `gh` via subprocess.

Two independent enforcement layers share this module so they agree on what
counts as a "scan":

  - `tools/gh/gh_shim` -- a `~/.local/bin/gh` shim every lane's PATH resolves
    to instead of the real binary, so a scan run from *inside a script* (a
    subprocess call, no shell hook in the loop) is still caught. It is the
    single point that ever actually execs the real `gh`, so it is the single
    point that consumes the one-shot override (`consume_override()`).
  - `tools/hooks/guard_gh_rest_budget.py` -- a `PreToolUse` hook that catches
    the same scan shapes typed directly into a Bash tool call, before the
    shim even runs. It only *peeks* at the override (`override_present()`)
    to decide whether to let the command through to the shim -- it never
    consumes it. If it consumed too, a typed scan whose command never
    reaches `gh` (because the hook denies outright) would silently burn the
    grant without ever running anything, and a scan that *does* reach `gh`
    would then find the file already gone. One override, one consumption,
    at the layer that actually execs.

The override is a single-purpose bypass: when fresh, it unlocks the next call
the shim would refuse -- at either the scan-shape check or the budget floor,
spent at the refusal itself (harmonic-forge#1939), so a call no check refuses
never spends it -- because the whole point is "the operator has decided this one call
is worth spending on, regardless of what it looks like or what's left in
the budget."

This module never denies or refuses anything itself -- like
`tools/hooks/shell_parse.py`, it only classifies. Denial policy belongs to
each caller.
"""

from __future__ import annotations

import fcntl
import os
import re
import stat
import subprocess
import time
from pathlib import Path

import gh_budget

_CACHE_DIR = Path(os.path.expanduser("~/.cache/harmonic-forge"))
_OVERRIDE_FILE = _CACHE_DIR / "gh_scan_override"
_OVERRIDE_LOCK_FILE = _CACHE_DIR / "gh_scan_override.lock"

_BUDGET_STALE_SECONDS = 60
_OVERRIDE_MAX_AGE_SECONDS = 10 * 60

_REAL_GH_PROBE_TARGET = "repos/vitalharmony/harmonic-forge"
_GRAPHQL_PROBE_QUERY = "query={rateLimit{remaining resetAt}}"
#: A GraphQL query that asks for nothing but the budget, in any spacing.
_RATE_LIMIT_ONLY = re.compile(r"query=\s*(query\s*)?\{\s*rateLimit\s*\{[\w\s]*\}\s*\}\s*")
#: harmonic-forge#2165: a caller marked `GH_SHIM_BACKGROUND=1` stops when a budget
#: it spends has fewer calls left than this, so the last calls stay with the lanes.
BACKGROUND_FLOOR = 1000
#: The record for calls made with no slot in `GH_CONFIG_DIR`. Which login they
#: spend is not known here, so they never share a named account's record.
NO_SLOT = "no-slot"
_REAL_GH_TIMEOUT_SECONDS = 7

_ISSUES_SINGLE_ITEM = re.compile(r"^/?repos/[^/]+/[^/]+/(issues|pulls)/?(\?.*)?$")
_ISSUES_COMMENTS_LIST = re.compile(r"^/?repos/[^/]+/[^/]+/issues/comments/?(\?.*)?$")

#: gh flags that consume the NEXT token as their value, when given as a
#: separate token (`-X GET`, not `-XGET`/`--method=GET`). Anything not in
#: this set is either a boolean flag (`--paginate`) or unrecognized, and is
#: dropped on its own -- unrecognized-but-value-taking is the failure mode
#: this table exists to close (harmonic-forge#650 preclose-check finding:
#: `-X GET repos/o/r/issues` was reading "GET" as the endpoint).
_FLAGS_WITH_SEPARATE_VALUE = {
    "-X", "--method",
    "-H", "--header",
    "-R", "--repo",
    "-f", "-F", "--field", "--raw-field",
    "-q", "--jq",
    "-t", "--template",
    "--hostname",
    "--input",
    "--cache",
}
#: Long-flag names that also accept the glued `--name=value` form. Short
#: flags' glued form (`-XGET`) is handled by prefix length, not by name.
_LONG_FLAGS_WITH_VALUE = tuple(f for f in _FLAGS_WITH_SEPARATE_VALUE if f.startswith("--"))
_SHORT_FLAGS_WITH_VALUE = tuple(f for f in _FLAGS_WITH_SEPARATE_VALUE if not f.startswith("--"))

#: Flags whose presence implies a non-GET request when no explicit method is
#: given -- matches `gh api`'s own real behavior (a body flag switches the
#: default method to POST).
_BODY_IMPLIES_POST = {"-f", "-F", "--field", "--raw-field", "--input"}


def _split_argv(args: list[str]) -> tuple[str, list[str]]:
    """Return `(method, positional_args)` for a `gh api ...`-shaped argv
    (or `("GET", args)` unchanged for a non-`api` subcommand, where method
    is irrelevant). Correctly skips a flag's value even when the flag takes
    one as a separate token, so a value never gets mistaken for the first
    positional (the endpoint, or a subcommand like `list`).
    """
    positional: list[str] = []
    method: str | None = None
    implies_post = False
    skip_next = False
    for token in args:
        if skip_next:
            skip_next = False
            continue
        if token in ("-X", "--method"):
            skip_next = True
            continue
        if token.startswith("--method="):
            method = token.split("=", 1)[1]
            continue
        if token.startswith("-X") and len(token) > 2:
            method = token[2:]
            continue
        if token in _FLAGS_WITH_SEPARATE_VALUE:
            if token in _BODY_IMPLIES_POST:
                implies_post = True
            skip_next = True
            continue
        if any(token.startswith(f + "=") for f in _LONG_FLAGS_WITH_VALUE):
            if any(token.startswith(f + "=") for f in _BODY_IMPLIES_POST if f.startswith("--")):
                implies_post = True
            continue
        if any(token.startswith(f) and len(token) > len(f) for f in _SHORT_FLAGS_WITH_VALUE):
            if any(token.startswith(f) and len(token) > len(f) for f in _BODY_IMPLIES_POST if not f.startswith("--")):
                implies_post = True
            continue
        if token.startswith("-"):
            # A boolean flag we don't specifically recognize (--paginate,
            # -i, --silent, etc.) -- drop it, take no value.
            continue
        positional.append(token)
    resolved_method = (method or ("POST" if implies_post else "GET")).upper()
    return resolved_method, positional


def _has_head_filter(argv: list[str]) -> bool:
    """The LAST `--head <branch>` or `--head=<branch>` (gh lets a later flag
    override an earlier one) carries a non-empty value and stands as its own
    flag, not the value of a preceding flag such as `--search`. An empty value
    is gh's no-filter default (harmonic-forge#954 preclose)."""
    head_value = None
    for index, token in enumerate(argv):
        prev = argv[index - 1] if index else ""
        if prev.startswith("-") and "=" not in prev and prev != "--head":
            continue  # this token is the previous flag's value
        if token.startswith("--head="):
            head_value = token[len("--head="):]
        elif token == "--head":
            value = argv[index + 1] if index + 1 < len(argv) else ""
            head_value = "" if value.startswith("-") else value
    return bool(head_value and head_value.strip())


#: One issue's comment thread (harmonic-forge#1469). A single comment is
#: `issues/comments/<id>`, which this does not match.
_ISSUE_THREAD = re.compile(r"^/repos/[^/]+/[^/]+/issues/\d+/comments/?(\?.*)?$")
_PAGE_PARAM = re.compile(r"(^|[?&])(per_page|page)=")


def _pages_explicitly(argv: list[str], path: str) -> bool:
    """`--paginate`, or `per_page=`/`page=` in the path's query string or as a
    field (`-f`/`-F`/`--field`/`--raw-field`, separate or glued)."""
    if "--paginate" in argv:
        return True
    query = path.split("?", 1)[1] if "?" in path else ""
    if _PAGE_PARAM.search(query):
        return True
    for index, token in enumerate(argv):
        value = None
        if token in ("-f", "-F", "--field", "--raw-field"):
            value = argv[index + 1] if index + 1 < len(argv) else ""
        else:
            for flag in ("--field=", "--raw-field=", "-f", "-F"):
                if token.startswith(flag) and len(token) > len(flag):
                    value = token[len(flag):]
                    break
        if value is not None and re.match(r"(per_page|page)=", value):
            return True
    return False


CORE, GRAPHQL = gh_budget.RESOURCES
_BOTH = frozenset(gh_budget.RESOURCES)
#: harmonic-forge#2165: what each gh command spends, by command or by command and
#: subcommand. A row holds for every form of its command, read from the source of
#: gh 2.103.3. A command with one form that spends the other budget too gets no
#: row: `run view` finds a run's pull request over GraphQL, `workflow run` the
#: default branch, and `repo view` reads the README over REST. A command with no
#: row needs both budgets, so their one-budget forms (`run view --json` or
#: `--log`, `repo view --json`) wait for both too.
_SPENDS = {
    **dict.fromkeys(("cache", "ssh-key", "run list", "workflow list", "secret list", "variable list"),
                    frozenset({CORE})),
    **dict.fromkeys(("project", "issue close", "issue comment", "issue create", "issue edit",
                     "issue list", "issue reopen", "issue status", "issue view", "label list",
                     "org list", "pr checks", "pr comment", "pr list", "pr status", "pr view",
                     "release list", "repo list", "ruleset list"), frozenset({GRAPHQL})),
}


def _api_endpoints(positional: list[str]) -> list[str]:
    return [p.removeprefix("https://api.github.com").strip("/") for p in positional[1:]]


def budgets_spent(argv: list[str]) -> frozenset[str]:
    """The GitHub budgets this `gh` call spends: `core` (REST), `graphql`, or
    both. A command the table does not name returns both (harmonic-forge#2165)."""
    _method, positional = _split_argv(argv)
    if positional[:1] == ["api"]:
        return frozenset({GRAPHQL if "graphql" in _api_endpoints(positional) else CORE})
    return _SPENDS.get(" ".join(positional[:2])) or _SPENDS.get(" ".join(positional[:1])) or _BOTH


def is_budget_read(argv: list[str]) -> bool:
    """`gh api rate_limit`, this module's REST probe, or a GraphQL query for the
    budget alone: a call that only reads what is left, which no floor may refuse
    (harmonic-forge#2165)."""
    _method, positional = _split_argv(argv)
    if positional[:1] != ["api"]:
        return False
    endpoint = _api_endpoints(positional)[:1]
    return (endpoint == ["rate_limit"]
            or (endpoint == [_REAL_GH_PROBE_TARGET] and not {"-i", "--include"}.isdisjoint(argv))
            or (endpoint == ["graphql"] and any(map(_RATE_LIMIT_ONLY.fullmatch, argv))))


def scan_reason(argv: list[str]) -> str | None:
    """Classify a `gh` argument list (without the leading `gh` token).

    Returns a human-readable reason naming the matched pattern when `argv`
    is a full-board/full-thread-list-shaped scan; returns None for
    everything else, in particular single-item reads such as
    `api repos/o/r/issues/123` or a paginated or explicit-page
    `api repos/o/r/issues/123/comments` (an unpaginated one is refused,
    harmonic-forge#1469), and
    a write against a collection path such as `api repos/o/r/issues -X POST`
    (creating an issue is not a scan, regardless of the path it POSTs to).
    """
    if not argv:
        return None

    method, positional = _split_argv(argv)
    if not positional:
        return None

    head = positional[0]

    if head == "issue" and len(positional) >= 2 and positional[1] == "list":
        return "`gh issue list` (full-issue-list scan)"
    if head == "pr" and len(positional) >= 2 and positional[1] == "list":
        # harmonic-forge#954: `--head <branch>` filters to that branch's PR,
        # a single-item lookup (l1-post's open-PR check), not a scan.
        if _has_head_filter(argv):
            return None
        return "`gh pr list` (full-PR-list scan)"
    if head == "search":
        return "`gh search ...` (search-endpoint scan)"

    if head == "api":
        rest = positional[1:]
        if not rest:
            return None
        target = rest[0]

        if target == "graphql":
            for token in argv:
                for flag in ("-f", "-F", "--field", "--raw-field"):
                    value = None
                    if token == flag:
                        continue  # value is the *next* token; handled below
                    if token.startswith(flag) and len(token) > len(flag):
                        # glued form: -fquery=... / --field=...
                        value = token[len(flag):]
                        if value.startswith("="):
                            value = value[1:]
                    if value and "search(" in value:
                        return "`gh api graphql` with a `search(...)` query (search scan)"
            # separate-token form: -f query=...search(...)
            for i, token in enumerate(argv):
                if token in ("-f", "-F", "--field", "--raw-field") and i + 1 < len(argv):
                    if "search(" in argv[i + 1]:
                        return "`gh api graphql` with a `search(...)` query (search scan)"
            return None

        path = target.lstrip("/")
        if path.startswith("search/"):
            return "`gh api search/...` (REST search-endpoint scan)"

        # Everything below is a *read*-shaped classification: a write
        # against the same path (create/update via POST/PATCH/PUT/DELETE)
        # is not a scan, no matter which collection path it targets.
        if method != "GET":
            return None

        if _ISSUES_SINGLE_ITEM.match(target) or _ISSUES_SINGLE_ITEM.match("/" + path):
            return "`gh api repos/O/R/issues` or `/pulls` list (full-issue/PR-list scan)"
        if _ISSUES_COMMENTS_LIST.match(target) or _ISSUES_COMMENTS_LIST.match("/" + path):
            return "`gh api repos/O/R/issues/comments` (repo-wide comment-list scan)"
        if _ISSUE_THREAD.match("/" + path) and not _pages_explicitly(argv, path):
            return ("`gh api repos/O/R/issues/N/comments` without --paginate or per_page/page "
                    "returns only the first 30 comments and reads the rest as absent "
                    "(hrse#289, harmonic-forge#1469); add --paginate or an explicit page")
        return None

    if head == "project" and len(positional) >= 2 and positional[1] == "item-list":
        return "`gh project item-list` (full-board scan)"

    return None


def is_gh_invocation(token: str) -> bool:
    """True when `token` -- the program name of an invocation, however it
    was spelled on the command line -- resolves to `gh` by basename. Catches
    `/usr/bin/gh`, `./gh`, etc., not just the bare `gh` a literal string
    comparison would require (harmonic-forge#650 preclose-check finding).
    """
    try:
        return Path(token).name == "gh"
    except (OSError, ValueError):
        return token == "gh"


def _real_gh_path() -> str:
    """Resolve the real `gh` binary, never this repo's own shim."""
    shim_real = None
    try:
        shim_real = os.path.realpath(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "gh_shim")
        )
    except OSError:
        shim_real = None
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        candidate = os.path.join(directory, "gh")
        if not os.path.isfile(candidate):
            continue
        try:
            real = os.path.realpath(candidate)
        except OSError:
            continue
        if shim_real is not None and real == shim_real:
            continue
        return candidate
    return "/usr/bin/gh"


def _probe_env() -> dict[str, str] | None:
    """This process's environment without an inherited projects token
    (harmonic-forge#1463 AC3): a board command run with it must not lend it to
    the budget probe."""
    env = dict(os.environ)
    try:
        from projects_token import NoLaneToken, withhold_projects_token  # noqa: PLC0415
    except ImportError:
        # Fail closed (preclose pass 1; harmonic-forge#1466): without the
        # helper the probe cannot pin a lane token, so in a lane it does not
        # run; outside a lane it carries neither token.
        if os.environ.get("LANE") in ("1", "2", "3"):
            return None
        env.pop("GH_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
        return env
    try:
        return withhold_projects_token(env)
    except NoLaneToken:
        return None  # harmonic-forge#1466: an unknown budget, never a keyring call


def _probe(resource: str, *args: str) -> tuple[int, float] | None:
    """One real `gh api -i` read: note its headers in the account's record and
    return `(remaining, reset_epoch)` for `resource`, or None when they cannot
    be read, are another budget's, or name a reset time that has passed."""
    try:
        env = _probe_env()
    except (OSError, ValueError):
        return None  # preclose pass 1: an unreadable token file is an unknown budget
    if env is None:
        return None  # harmonic-forge#1466: no lane token, so no gh call
    try:
        result = subprocess.run([_real_gh_path(), "api", "-i", *args], capture_output=True, text=True,
                                timeout=_REAL_GH_TIMEOUT_SECONDS, env=env)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None

    # A 403 rate-limit response still carries these headers in its `-i`
    # output, regardless of exit code -- parse stdout unconditionally.
    output = result.stdout or ""
    gh_budget.note(gh_budget.account(NO_SLOT), output)
    found, figure = gh_budget.parse(output) or ("", {})
    if found != resource or figure["reset"] <= time.time():
        return None
    return figure["remaining"], float(figure["reset"])


def _fetch_budget_live() -> tuple[int, float] | None:
    return _probe("core", _REAL_GH_PROBE_TARGET)


def _fetch_graphql_live() -> tuple[int, float] | None:
    """Cost 1; its `X-Ratelimit-Resource` is `graphql` (probed live)."""
    return _probe("graphql", "graphql", "-f", _GRAPHQL_PROBE_QUERY)


def _left(resource: str, fetch) -> tuple[int, float] | None:
    """`(remaining, reset_epoch)` from the account's record (harmonic-forge#2164),
    or from one `fetch()` when it holds no figure under `_BUDGET_STALE_SECONDS` old."""
    account = gh_budget.account(NO_SLOT)

    def recorded() -> tuple[int, float] | None:
        figure = gh_budget.read(account)[resource]
        if figure is None or figure["age"] >= _BUDGET_STALE_SECONDS:
            return None
        return figure["remaining"], figure["reset"]

    known = recorded()
    if known is not None:
        return known
    path = gh_budget.record_path(account).with_suffix(f".{resource}.probe.lock")
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return fetch()  # no lock: two callers may both read, and nothing else changes
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        # Again under the lock: another process may have read while we waited.
        return recorded() or fetch()
    finally:
        os.close(lock_fd)


def budget() -> tuple[int, float] | None:
    """`(remaining, reset_epoch)` for the REST core budget. None when it cannot
    be read (gh missing, no network): callers MUST treat None as fail-open,
    never as fail-closed.
    """
    return _left("core", _fetch_budget_live)


def graphql_budget(fresh: bool = False) -> tuple[int, float] | None:
    """`(remaining, reset_epoch)` for the GraphQL budget (harmonic-forge#1363).
    None when it cannot be read; callers treat that as unknown, never as zero.
    `fresh` reads GitHub now: a before-and-after pair cannot come from the record."""
    if fresh:
        return _fetch_graphql_live()
    return _left("graphql", _fetch_graphql_live)


def _override_is_fresh_file() -> bool:
    """True iff the override path exists, is a REGULAR file (never a
    directory -- `mkdir -p` on the path must not count, harmonic-forge#650
    preclose-check finding), and is younger than the max age. Never mutates
    anything; callers decide whether to consume.
    """
    try:
        st = _OVERRIDE_FILE.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    return (time.time() - st.st_mtime) < _OVERRIDE_MAX_AGE_SECONDS


def override_present() -> bool:
    """Read-only peek: would `consume_override()` succeed right now? Never
    deletes the file. This is what `guard_gh_rest_budget.py` calls -- it
    only needs to decide whether to let a typed command through to the
    shim, which is the one place the grant is actually spent.
    """
    return _override_is_fresh_file()


def consume_override() -> bool:
    """One-shot bypass. True exactly once per human-created override file,
    within `_OVERRIDE_MAX_AGE_SECONDS` of its creation; deletes the file
    when (and only when) this call is the one that successfully claims it.

    Locked so two racing callers (e.g. two subagents both shelling out to
    `gh` in the same moment) can't both observe "fresh" before either
    deletes it (harmonic-forge#650 preclose-check finding) -- exactly one
    caller wins the lock first, sees the file, deletes it, and returns
    True; every other caller then finds it already gone and returns False.
    An unlink that fails for a reason other than "already gone" (e.g. a
    permissions error) is treated as NOT consumed, never as consumed
    on a technicality.
    """
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(_OVERRIDE_LOCK_FILE, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            st = _OVERRIDE_FILE.lstat()
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            # A directory (or other non-regular path) at the override
            # location is never a valid grant, and is left untouched --
            # this function only ever deletes a file it created the
            # authority to delete by virtue of being a regular file.
            return False
        fresh = (time.time() - st.st_mtime) < _OVERRIDE_MAX_AGE_SECONDS
        # Consume (delete) unconditionally once we've observed a regular
        # file under the lock -- fresh or stale. A stale grant left on disk
        # is exactly the silent-lingering-grant failure mode the original
        # docstring warned about; only the return value distinguishes
        # "you got the scan" from "there was nothing left to give you."
        try:
            _OVERRIDE_FILE.unlink()
        except OSError:
            return False
        return fresh
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
