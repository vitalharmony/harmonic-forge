"""The preclose receipt, kept on the issue it is about (harmonic-forge#1869).

Each recorded review step posts the whole receipt as one comment on the issue.
The comment is the record and the local file is its cache, so a wiped or stale
state folder neither resets the pass cap nor opens a gate.

Scope: home repos only (`manifest_scope.home_project`). Any other repo's
receipt stays a local file, as before.

Residuals. Every lane posts as one account, so a session that sets out to forge
a record can, as it can write the local file. A receipt written before this
change has no record, so losing its file still reads as no receipt.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "onboard"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import preclose_passes  # noqa: E402

#: Set on a local receipt that its record does not hold yet.
MARK = "record_unposted"
#: One `gh` call's limit. `hook_identity.run_gh` repeats a quick failure once.
READ_SECONDS = 5
POST_SECONDS = 20
#: How often a failed post, and a failed read before a recorded step, is tried.
TRIES = 3
#: GitHub's own limit for a comment is 65,536 characters.
MAX_BODY = 60_000
#: Tests put a stand-in for `gh` here: `(args, repo, timeout) -> CompletedProcess`.
RUNNER = None

_MARKER = re.compile(r"(?m)^<!-- preclose-record v1 (?P<json>\{.*\}) -->[ \t]*$")
_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
#: `<`, `>` and `-` could end the HTML comment, and `@` could notify a stranger.
_ESCAPES = str.maketrans({char: f"\\u{ord(char):04x}" for char in "<>-@"})
#: One read per process and issue: a hook asks several times inside its limit.
_CACHE: dict[tuple[str, int], object] = {}


class RecordUnreadable(Exception):
    """The issue's record could not be read. Never the same as "no record",
    which would mean that no pass has run."""


class RecordMalformed(RecordUnreadable):
    """The newest record is there and is not a receipt for this issue."""


def _under_test() -> bool:
    return "unittest" in sys.modules or os.environ.get("HARMONIC_FORGE_TESTING") == "1"


def enabled(repo: str) -> bool:
    """Whether this repo's receipts are posted. Never under test, unless the
    test put a stand-in in `RUNNER`: no test may reach GitHub."""
    import manifest_scope  # noqa: PLC0415
    if RUNNER is None and _under_test():
        return False
    return manifest_scope.home_project(repo) is not None


def _runner(repo: str, seconds: int):
    """`subprocess.run`-shaped, for `ui_grant` and `imc_waiver`, on the hooks'
    own `gh` runner: the repo's identity slot, a time limit, and the real
    binary when the gh shim is the caller."""
    def call(argv, **_kwargs):
        args = tuple(argv[1:])
        if RUNNER is not None:
            return RUNNER(args, repo, seconds)
        import close_gate  # noqa: PLC0415
        import hook_identity  # noqa: PLC0415
        return hook_identity.run_gh(args, repo=repo, timeout=seconds,
                                    gh_bin=close_gate.STATE.gh_bin)
    return call


def heading(repo: str, issue: int) -> str:
    import imc_waiver  # noqa: PLC0415
    return f"## Preclose record — {imc_waiver.issue_key(repo, issue) or f'{repo}#{issue}'}"


def public(value):
    """`value` as it is posted: this machine's home folder is written `~`."""
    if isinstance(value, str):
        return value.replace(str(Path.home()), "~")
    if isinstance(value, list):
        return [public(item) for item in value]
    if isinstance(value, dict):
        return {key: public(item) for key, item in value.items() if key != MARK}
    return value


def render(repo: str, issue: int, receipt: dict) -> str:
    text = _STRING.sub(lambda match: match.group().translate(_ESCAPES),
                       json.dumps(public(receipt), separators=(",", ":")))
    passes = preclose_passes.current(preclose_passes.history(receipt))
    head = str(preclose_passes.reviewed_head(receipt) or "")[:12]
    return "\n".join([
        heading(repo, issue), "",
        f"Receipt after pass {len(passes)}: status {receipt.get('status')}, head `{head}`, "
        f"{int((passes[-1] if passes else {}).get('surviving') or 0)} surviving finding(s).", "",
        f"<!-- preclose-record v1 {text} -->"])


def _parse(comment: dict, repo: str, issue: int) -> dict:
    where = comment.get("html_url") or f"{repo}#{issue}"
    match = _MARKER.search((comment.get("body") or "").replace("\r\n", "\n"))
    try:
        receipt = json.loads(match.group("json")) if match else None
    except ValueError:
        receipt = None
    if not isinstance(receipt, dict):
        raise RecordMalformed(f"the newest preclose record ({where}) does not parse. "
                              "Delete that comment, then retry.")
    if (str(receipt.get("repo")).lower() != repo.strip().lower()
            or receipt.get("issue") != int(issue)):
        raise RecordMalformed(f"the newest preclose record ({where}) is for another issue. "
                              "Delete that comment, then retry.")
    return receipt


def _read(repo: str, issue: int) -> dict | None:
    import manifest_scope  # noqa: PLC0415
    import ui_grant  # noqa: PLC0415
    project = manifest_scope.home_project(repo)
    try:
        comments = ui_grant.issue_comments(repo, issue, _runner(repo, READ_SECONDS))
    except Exception as exc:  # noqa: BLE001 -- any failed read is "unreadable", never "none"
        raise RecordUnreadable(f"the preclose record on {repo}#{issue} could not be read "
                               f"({type(exc).__name__}: {str(exc)[:200]}).") from exc
    want = heading(repo, issue)
    for comment in reversed(comments):
        if (manifest_scope.same_login(comment.get("login"), project.account)
                and (comment.get("body") or "").split("\n", 1)[0].strip() == want):
            return _parse(comment, repo, issue)
    return None


def latest(repo: str, issue: int, tries: int = 1) -> dict | None:
    """The receipt in the newest record on the issue, or None when there is
    none. Raises `RecordUnreadable`. A failed read is kept for a caller that
    asks once, and read again for one that asks for more tries."""
    if not enabled(repo):
        return None
    key = (repo.strip().lower(), int(issue))
    kept = _CACHE.get(key)
    if isinstance(kept, RecordUnreadable) and tries > 1:
        kept, _ = None, _CACHE.pop(key)
    if key not in _CACHE:
        for _attempt in range(tries):
            try:
                kept = _read(repo, int(issue))
                break
            except RecordUnreadable as exc:
                kept = exc
                if isinstance(exc, RecordMalformed):
                    break
        _CACHE[key] = kept
    if isinstance(kept, RecordUnreadable):
        raise kept
    return json.loads(json.dumps(kept))


def local_wins(local: dict, record: dict) -> bool:
    """The local receipt is newer: it holds every pass of the record, and it
    either has more or is marked as not posted yet."""
    mine = preclose_passes.history(public(local))
    theirs = preclose_passes.history(record)
    return (mine[:len(theirs)] == theirs
            and (bool(local.get(MARK)) or len(mine) > len(theirs)))


def publish(repo: str, issue: int, receipt: dict) -> str | None:
    """Post the receipt and read it back. None, or why it is not on GitHub:
    the step is already recorded locally, so this never raises."""
    import imc_waiver  # noqa: PLC0415
    _CACHE.pop((repo.strip().lower(), int(issue)), None)
    why = "not tried"
    try:
        body = render(repo, issue, receipt)
        if len(body) > MAX_BODY:
            return f"the record is {len(body)} characters, over the limit of {MAX_BODY}"
        for _attempt in range(TRIES):
            try:
                imc_waiver.post_and_confirm(repo, issue, body, _runner(repo, POST_SECONDS))
                return None
            except (Exception, SystemExit) as exc:  # noqa: BLE001 -- it raises SystemExit
                why = str(exc)[:300]
    except Exception as exc:  # noqa: BLE001
        why = f"{type(exc).__name__}: {str(exc)[:300]}"
    return why
