"""The preclose receipt, kept on the issue it is about (harmonic-forge#1869).

Each review step posts the whole receipt as a comment on the issue, and counts
as recorded only once that comment is read back. The newest such comment is the
receipt; the local file is written after it and is a cache. So a wiped or stale
state folder neither resets the pass cap nor opens a gate.

Scope: home repos only (`manifest_scope.home_project`). Any other repo's
receipt stays a local file, as before.

Residuals. Every lane posts as one account, so a session that sets out to forge
a record can, as it can write the local file. A receipt written before this
change has no record, so losing its file still reads as no receipt. The receipt
lock is per machine, so two machines that record on one issue at the same moment
can drop a pass. A post that landed can be on the issue twice: the two are equal.
A copy of the tool from before this change writes the local file only, so its step
is not recorded and is run again with the main checkout's copy. An anchor under the
home folder is kept as `~/...`, and `--reverify` names it that way.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "onboard"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import preclose_passes  # noqa: E402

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


def _testing() -> bool:
    return "unittest" in sys.modules or os.environ.get("HARMONIC_FORGE_TESTING") == "1"


def _scratch_home() -> bool:
    """HOME is not this account's own folder, so no real receipt is in reach."""
    try:
        real = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        return False
    return Path.home().resolve() != Path(real).resolve()


def enabled(repo: str) -> bool:
    """Whether this repo's receipts are posted. A manifest that does not load
    raises: it cannot show that the repo keeps no records. Off for a test with
    no stand-in in `RUNNER`, but only in a scratch home folder, so the test
    switch on a real command turns nothing off."""
    import manifest_scope  # noqa: PLC0415
    if RUNNER is None and _testing() and _scratch_home():
        return False
    if manifest_scope.home_project(repo) is not None:
        return True
    error = manifest_scope.manifest_error()
    if error:
        raise RecordUnreadable(f"whether {repo} keeps preclose records is unknown: "
                               f"projects.toml does not load ({error[:200]}).")
    return False


def _runner(repo: str, seconds: int):
    """`subprocess.run`-shaped, for `ui_grant` and `imc_waiver`, on the hooks'
    own `gh` runner: the repo's identity slot, a time limit, and the real
    binary when the gh shim is the caller."""
    def call(argv, **_kwargs):
        args = tuple(argv[1:])
        if RUNNER is not None:
            return RUNNER(args, repo, seconds)
        if _testing():
            raise RuntimeError("a test, or HARMONIC_FORGE_TESTING=1, may not reach GitHub")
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
        return {key: public(item) for key, item in value.items()}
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


_REPAIR = ("Restore its text from the comment's edit history. Delete it only if it was never "
           "edited: its step was then never recorded.")


def _parse(comment: dict, repo: str, issue: int) -> dict:
    where = comment.get("html_url") or f"{repo}#{issue}"
    match = _MARKER.search((comment.get("body") or "").replace("\r\n", "\n"))
    try:
        receipt = json.loads(match.group("json")) if match else None
    except ValueError:
        receipt = None
    if not isinstance(receipt, dict):
        raise RecordMalformed(f"the newest preclose record ({where}) does not parse. {_REPAIR}")
    if (str(receipt.get("repo")).lower() != repo.strip().lower()
            or receipt.get("issue") != int(issue)):
        raise RecordMalformed(f"the newest preclose record ({where}) is for another issue. {_REPAIR}")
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


def publish(repo: str, issue: int, receipt: dict) -> None:
    """Post the receipt and return once the issue shows it as its newest record.
    `SystemExit` if it does not: the caller has then recorded nothing. The issue
    decides, not the post's own answer, so a post that landed and reported a
    failure is accepted, and it is read again before any second post."""
    import imc_waiver  # noqa: PLC0415
    body = render(repo, issue, receipt)
    if len(body) > MAX_BODY:
        raise SystemExit(f"preclose-check: not recorded: the record is {len(body)} characters, over "
                         f"the limit of {MAX_BODY} (harmonic-forge#1869).")
    want = json.loads(json.dumps(public(receipt)))
    why = ""
    for _attempt in range(TRIES):
        try:
            imc_waiver.post_and_confirm(repo, issue, body, _runner(repo, POST_SECONDS))
            why = "the issue does not show it"
        except (Exception, SystemExit) as exc:  # noqa: BLE001 -- it raises SystemExit
            why = str(exc)[:300]
        _CACHE.pop((repo.strip().lower(), int(issue)), None)
        try:
            if latest(repo, issue, tries=TRIES) == want:
                return
        except RecordUnreadable as exc:
            raise SystemExit(f"preclose-check: it is not known whether this step was recorded on "
                             f"{repo}#{issue}: {exc} Open the issue before anything else. If its newest "
                             "`## Preclose record` comment was posted while this step ran, the step is "
                             "recorded: do not run it again, unless it is a plan, which prints its "
                             "panel only when run again (harmonic-forge#1869).") from exc
    raise SystemExit(f"preclose-check: not recorded on {repo}#{issue}: {why}. Run the step again "
                     "(harmonic-forge#1869).")
