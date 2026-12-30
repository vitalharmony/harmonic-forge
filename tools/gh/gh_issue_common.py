"""What every gh_issue file shares: run gh, post a comment, report an unfinished step.

gh_issue.py and the gh_issue_* files call it, and board_fields.py makes its board
calls through `_run_board`. Each of them reaches `_run`, `_run_board` and
`_post_comment` as `gh_issue_common.<name>`, so a test replaces each in one place for
all of them. gh_issue.py sets the import path the gh_issue_* files are found on.
"""

import json
import re
import subprocess
import sys
from collections.abc import Callable
from typing import Any

import gh_copy  # harmonic-forge#2167: never raises

STATUS_OPTION_NAME = "Todo"


def _run(cmd: list[str], check: bool = True,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    if env is None:
        return subprocess.run(cmd, capture_output=True, text=True, check=check)
    return subprocess.run(cmd, capture_output=True, text=True, check=check, env=env)


def _run_board(cmd: list[str], check: bool = True,
               owner: str | None = None) -> subprocess.CompletedProcess:
    """A Projects-board call: in a lane it carries the projects slot's token
    (harmonic-forge#1396, projects_token.projects_env), chosen here by the
    caller's own code and never from the command's text."""
    from projects_token import projects_env
    # `owner` names the board when the command names another account
    # (the issue repo owner in _find_existing_item; harmonic-forge#1396 post-verdict).
    from projects_token import NoLaneToken
    try:
        env = projects_env(cmd, owner=owner)
    except NoLaneToken as exc:  # harmonic-forge#1466: never a keyring call
        print(f"[GH] {exc}", file=sys.stderr)
        result = subprocess.CompletedProcess(cmd, 1, "", str(exc))
        if check:
            raise subprocess.CalledProcessError(1, cmd, "", str(exc)) from exc
        return result
    return _run(cmd, check=check, env=env)


_ISSUE_NUMBER = re.compile(r"/issues/(\d+)\s*$")


def _issue_number(issue_url: str) -> int | None:
    """The issue number from the URL `create_issue()` returns, or `None`.

    `create_issue()` already asks REST for `.html_url` and nothing else, so
    the number has to come back out of it. An unparseable URL means no
    obligation is recorded -- the same direction as every other failure in
    this feature, because a record that names no real issue can only produce
    a block nobody can discharge.
    """
    match = _ISSUE_NUMBER.search(issue_url or "")
    return int(match.group(1)) if match else None


def _post_comment(repo: str, issue: str, body: str) -> subprocess.CompletedProcess:
    """POST one issue comment. A gh that cannot be started is a failed post,
    never an exception, so the post-create steps after it still run
    (harmonic-forge#1382 post-verdict finding 0)."""
    try:
        result = _run(["gh", "api", f"repos/{repo}/issues/{issue}/comments",
                       "-X", "POST", "-f", f"body={body}"], check=False)
    except OSError as exc:
        return subprocess.CompletedProcess([], 1, "", f"could not start gh: {exc}")
    gh_copy.posted(repo, int(issue), result.stdout or "")  # after a failure too: it may have landed
    return result


def _posted_login(stdout: str) -> str | None:
    """The `user.login` of a comment POST's JSON response, or None."""
    try:
        login = json.loads(stdout)["user"]["login"]
    except (ValueError, KeyError, TypeError):
        return None
    return login if isinstance(login, str) and login else None


def _repair(build: Callable[..., str], *args: Any) -> str:
    """harmonic-forge#1578: a repair command's text, built so that a build which
    raises still yields an entry instead of an exception past the summary."""
    try:
        return build(*args)
    except Exception as exc:
        return f"(the repair command could not be built: {type(exc).__name__}: {exc}; see the [GH] lines above)"


def _contained(unfinished: list[str], step: str, repair: str, fn: Callable[..., Any],
               *args: Any, **kw: Any) -> Any:
    """harmonic-forge#1578 AC3: run one post-create step; an Exception from it (not
    SystemExit, which keeps its own handler) is one more unfinished step. None if raised."""
    try:
        return fn(*args, **kw)
    except Exception as exc:
        print(f"[GH] ERROR: {step} raised {type(exc).__name__}: {exc}\n  {repair}", file=sys.stderr)
        unfinished.append(f"{step}: raised {type(exc).__name__}; {repair}")
        return None


def _post_create_exit(issue_url: str, unfinished: list[str]) -> int:
    """harmonic-forge#1382 P1: the one exit after the post-create steps. 0, or 1 naming
    each unfinished step and its repair, with no claim about the others (#1578 AC4)."""
    if not unfinished:
        return 0
    print(f"[GH] ERROR: {issue_url} was filed, but {len(unfinished)} post-create "
          "step(s) did not finish:", file=sys.stderr)
    for entry in unfinished:
        print(f"[GH]   - {entry}", file=sys.stderr)
    return 1
