"""One local copy of GitHub threads, shared by every lane (harmonic-forge#2167).

    thread(repo, number, max_age)  -> Answer: the issue, its comments, and their age
    posted(repo, number, answer)   -> put a comment our tools posted into the copy
    filed(repo, answer)            -> put an issue our tools filed into the copy
    mark_stale(repo, number)       -> our tools changed the issue itself, such as its body

Readers call `gh_read.thread(repo, number, max_age=...)`. A gate, a grant check and the
read just before a post give no `max_age`, and never reach this module.

A copy that is young enough costs nothing. An older one first gets the free check: a
conditional REST read, when `_etag_cache` holds an answer for this lane's token. Then
one GraphQL query asks for the state, update time, labels, milestone, count and comment
ids of every watched thread that is due, and only those that differ are read in full.
An edited comment is seen by its own edit time, so nothing here depends on whether an
edit moves the issue's update time.

A close, a merge or a label change is made with plain `gh`, and nothing tells the copy. It
arrives as a browser's change does: at the next refresh, so never later than `max_age`.

One process refreshes at a time. The others wait up to `WAIT_SECONDS`, then take the
result, or the old answer marked stale. A failure never reads as "nothing changed"
(harmonic-forge#579): the old answer comes back marked stale, and with none the read
raises.

A thread's `confirmed_at` is when the request that confirmed it started. An answer to a
request that started before a thread was last written here never replaces it.

One file per thread, `~/.claude/state/gh_copy/<account>/`, mode 700. It holds
what GitHub said and three times, and no token or anything derived from one. A thread
that nobody asked for in 24 hours leaves.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pwd
import re
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Iterator, NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _etag_cache  # noqa: E402
import gh_budget  # noqa: E402
import gh_read  # noqa: E402
import gh_read_graphql as graphql  # noqa: E402

BATCH = 100
WAIT_SECONDS = 10.0
KEEP_SECONDS = 24 * 3600
#: How often a thread's "last asked for" time is written again.
ASKED_STEP_SECONDS = 600
#: GitHub's times are whole seconds. A read this close to the thread's newest time may have missed
#: an edit in the same second, so it is not taken as "unchanged" (harmonic-forge#2167).
SETTLED_SECONDS = 5
#: Why a refresh gave no thread, when GitHub said that there is none.
NOT_FOUND = "not found"

#: What `gh api --jq` keeps of a posted comment, for `posted`.
COMMENT_JQ = "{id, user: {login: .user.login}, created_at, updated_at, body, html_url}"

_FIELDS = (f"number closed updatedAt labels(first: 100) {{ nodes {{ name }} }} "
           f"milestone {{ {graphql._MILESTONE} }} "
           f"comments(last: {graphql.PAGE_SIZE}) {{ totalCount nodes {{ databaseId updatedAt }} }}")
_FILE = re.compile(r"([A-Za-z0-9.-]+)__([A-Za-z0-9._-]+)__(\d+)\.json")


class Answer(NamedTuple):
    issue: dict
    comments: list[dict]
    age: float
    stale: bool
    not_found: bool = False


# ------------------------------------------------------------------ the store

def account_dir(account: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", gh_budget.account_name(account)).strip("._") or "x"
    path = Path.home() / ".claude" / "state" / "gh_copy" / safe
    path.mkdir(parents=True, exist_ok=True)
    if path.stat().st_mode & 0o777 != 0o700:
        path.chmod(0o700)
    return path


def _name(repo: str, number: int) -> str:
    match = graphql._REPO.fullmatch(repo)
    if match is None:
        raise ValueError(f"not an OWNER/REPO name: {repo!r}")
    return f"{match.group(1)}__{match.group(2)}__{int(number)}.json".lower()


def _load(path: Path) -> dict:
    """The stored thread, or {} when there is none or it cannot be read."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


@contextlib.contextmanager
def _writing(path: Path) -> Iterator[dict]:
    """The stored thread, to change in place. It is saved whole when the block ends."""
    with open(path.parent / "store.lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = _load(path)
        before = json.dumps(record)
        yield record
        after = json.dumps(record)
        if after == before:
            return
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(after)
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)


def _confirm(path: Path, started: float, found: dict | None = None) -> None:
    """Take an answer to a request that started at `started`, unless the thread was written
    since. With `found`, its issue and comments are replaced too."""
    with _writing(path) as record:
        if record.get("written_at", 0) >= started:
            return
        record.update(found or {}, confirmed_at=started, not_found=False)


def _missing(path: Path) -> None:
    with _writing(path) as record:
        record["not_found"] = True


def _fresh(record: dict, max_age: float, asked: float) -> bool:
    """Confirmed within `max_age`, or since the caller asked, and not written over since."""
    confirmed, now = record.get("confirmed_at", 0), time.time()
    return (record.get("issue") is not None and not record.get("not_found")
            and record.get("stale_at", 0) < confirmed <= now
            and (now - confirmed <= max_age or confirmed >= asked))


# ------------------------------------------------------------------ the write side

def mark_stale(repo: str, number: int) -> None:
    """The thread changed on GitHub and the new state is not known. A thread that is not in
    the copy is marked too: a first read of it may be on its way with the old state."""
    _write(repo, number, lambda record: record.update(stale_at=time.time()))


def posted(repo: str, number: int, answer: str) -> str:
    """Add a posted comment, from what `gh api ... --jq COMMENT_JQ` printed, and return its
    URL. Any other output is taken as the URL itself, and marks the thread stale."""
    try:
        comment = json.loads(answer)
        comment = {"id": comment["id"], "user": {"login": comment["user"]["login"]},
                   "created_at": comment["created_at"], "updated_at": comment["updated_at"],
                   "body": comment["body"] or "", "html_url": comment["html_url"]}
    except (ValueError, TypeError, KeyError):
        mark_stale(repo, number)
        return answer.strip()

    def add(record: dict) -> None:
        if record.get("issue") is None:
            record["stale_at"] = time.time()  # as in mark_stale
            return
        kept = [c for c in record["comments"] if c["id"] != comment["id"]]
        record["comments"] = sorted([*kept, comment], key=lambda c: c["id"])
        record["issue"]["comments"] = len(record["comments"])
        # Its update time is left as it was: an edit nobody told us about may lie before this
        # comment, and the next refresh sees it by that time.
    _write(repo, number, add)
    return comment["html_url"]


def filed(repo: str, answer: str) -> str:
    """Add a filed issue, from the REST answer that `gh api` printed, and return its URL."""
    now = time.time()
    try:
        raw = json.loads(answer)
        issue, url = gh_read.rest_issue_fields(raw), raw["html_url"]
    except (ValueError, TypeError, KeyError):
        return answer.strip()

    def add(record: dict) -> None:
        if record.get("issue") is None and "written_at" not in record:  # else others know more
            record.update(issue=issue, comments=[], confirmed_at=now, asked_at=now, not_found=False)
    _write(repo, issue["number"], add, wrote=False)
    return url


def _test_on_real_home() -> bool:
    """A test of a posting tool, with its made-up answers, in the operator's own home folder."""
    under_test = "unittest" in sys.modules or os.environ.get("HARMONIC_FORGE_TESTING") == "1"
    return under_test and Path.home() == Path(pwd.getpwuid(os.getuid()).pw_dir)


def _write(repo: str, number: int, change, wrote: bool = True) -> None:
    """Never raises: the post or the close has already happened."""
    if _test_on_real_home():
        return
    try:
        with _writing(account_dir(gh_read._account(repo)) / _name(repo, number)) as record:
            change(record)
            if wrote:
                record["written_at"] = time.time()
    except Exception as exc:  # noqa: BLE001 -- as in the docstring
        print(f"gh-copy: {repo}#{number} not updated: {type(exc).__name__}: {exc}", file=sys.stderr)


# ------------------------------------------------------------------ the read side

def thread(repo: str, number: int, max_age: float) -> Answer:
    """The thread, from a copy confirmed in the last `max_age` seconds, or refreshed. An answer
    that could not be refreshed is marked stale; with nothing to give, `ReadFailed`."""
    asked = time.time()
    account = gh_read._account(repo)
    path = account_dir(account) / _name(repo, number)
    record, why = _load(path), "another process is still refreshing it"
    if not _fresh(record, max_age, asked):
        with _refreshing(path.parent) as held:
            record = _load(path)
            if held and not _fresh(record, max_age, asked):
                why = _refresh(account, repo, int(number), path, max_age, asked)
                record = _load(path)
    if asked - record.get("asked_at", 0) > ASKED_STEP_SECONDS and record.get("issue") is not None:
        with _writing(path) as record:
            record["asked_at"] = asked
    if record.get("issue") is not None:
        return Answer(record["issue"], record["comments"], max(0.0, time.time() - record.get("confirmed_at", 0)),
                      not _fresh(record, max_age, asked), why == NOT_FOUND)
    if why == NOT_FOUND:
        raise graphql.NotFound(f"{repo}#{number}")
    raise graphql.ReadFailed(f"{repo}#{number}: {why}")


@contextlib.contextmanager
def _refreshing(folder: Path) -> Iterator[bool]:
    """Whether this process holds the refresh lock. It waits up to `WAIT_SECONDS` for it."""
    until = time.monotonic() + WAIT_SECONDS
    with open(folder / "refresh.lock", "a", encoding="utf-8") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if time.monotonic() >= until:
                    yield False
                    return
                time.sleep(0.05)
            else:
                yield True
                return


def _refresh(account: str, repo: str, number: int, path: Path, max_age: float, asked: float) -> str:
    """Confirm the asked thread, and every other watched thread that is due when that takes the
    query. Returns why the asked thread could not be read, or ""."""
    _leave(path)
    try:
        if _saved(account, repo, number):
            with contextlib.suppress(graphql.Refused):
                _read_whole(account, repo, number, path, rest=True)
                if _load(path).get("issue") is not None:  # else written here meanwhile, as below
                    return ""
        if _load(path).get("issue") is not None:
            with contextlib.suppress(Exception):  # the thread itself is still read below
                _ask_what_changed(account, _due(path, max_age, asked))
            if _fresh(_load(path), max_age, asked):
                return ""
        _read_whole(account, repo, number, path)
        if _load(path).get("issue") is None:  # written here while the first answer was on its way
            _read_whole(account, repo, number, path)
        return ""
    except graphql.NotFound:
        _missing(path)
        return NOT_FOUND
    except Exception as exc:  # noqa: BLE001 -- no answer: the caller marks the old one stale
        return f"{type(exc).__name__}: {exc}"


def _saved(account: str, repo: str, number: int) -> bool:
    """Whether REST's answers for this thread are saved for this lane's token."""
    first = f"repos/{repo}/issues/{number}"
    return (_etag_cache.saved(account, first)
            and _etag_cache.saved(account, f"{first}/comments?per_page={graphql.PAGE_SIZE}&page=1"))


def _read_whole(account: str, repo: str, number: int, path: Path, rest: bool = False) -> None:
    """The issue first, then its comments: a change between the two pairs a new thread with an
    old update time, and the next refresh sees it."""
    started = time.time()
    if rest:
        issue = gh_read._rest_issue(account, repo, number)
        comments = gh_read._rest_comments(account, repo, number)
    else:
        issue, comments = gh_read.issue(repo, number), gh_read.comments(repo, number)
    _confirm(path, started, {"issue": issue, "comments": comments})


def _due(path: Path, max_age: float, asked: float) -> list[tuple[str, int, Path]]:
    """The asked thread, then every other thread in the copy that is too old for this caller."""
    others = [p for p in sorted(path.parent.glob("*.json")) if p != path]
    out = []
    for file in [path, *others]:
        match, record = _FILE.fullmatch(file.name), _load(file)
        if match and record.get("issue") is not None and not _fresh(record, max_age, asked):
            out.append((f"{match.group(1)}/{match.group(2)}", int(match.group(3)), file))
    return out


def _ask_what_changed(account: str, due: list[tuple[str, int, Path]]) -> None:
    for at in range(0, len(due), BATCH):
        batch, started = due[at:at + BATCH], time.time()
        nodes = _query(account, [(repo, number) for repo, number, _ in batch])
        for repo, number, path in batch:
            node = nodes[repo, number]
            if node is None:
                _missing(path)
            elif node["comments"]["totalCount"] <= graphql.PAGE_SIZE and _same(node, _load(path)):
                _confirm(path, started)
            else:
                # A long thread is read over REST, where an unchanged page is free.
                with contextlib.suppress(Exception):  # it stays unconfirmed; the others go on
                    _read_whole(account, repo, number, path,
                                rest=node["comments"]["totalCount"] > graphql.PAGE_SIZE)


def _query(account: str, threads: list[tuple[str, int]]) -> dict[tuple[str, int], dict | None]:
    """What GitHub says now about each thread, None for one it says is not there. One missing
    thread makes `gh` exit 1 and still give the others, so the body decides, not the exit."""
    repos = list(dict.fromkeys(repo for repo, _ in threads))
    parts = []
    for index, repo in enumerate(repos):
        owner, name = repo.split("/")
        inner = " ".join(f"t{number}: {graphql._either(number, _FIELDS)}" for of, number in threads if of == repo)
        parts.append(f"r{index}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ {inner} }}")
    resp = _etag_cache.gh_as_raw(account, ["api", "graphql", "-f", f"query=query {{ {' '.join(parts)} }}"])
    if resp.status != 200:
        raise graphql.Refused(f"GraphQL: HTTP {resp.status}: {resp.stderr.strip()[:300]}")
    payload = json.loads(resp.body)
    errors = [e for e in payload.get("errors") or [] if e.get("type") != "NOT_FOUND"]
    data = graphql.payload_data(account, {**payload, "errors": errors})
    return {(repo, number): (data[f"r{repos.index(repo)}"] or {}).get(f"t{number}") for repo, number in threads}


def _same(node: dict, record: dict) -> bool:
    issue, seen = record["issue"], node["comments"]
    newest = max([issue["updated_at"], *(c["updated_at"] for c in record["comments"])])
    if record["confirmed_at"] < datetime.fromisoformat(newest).timestamp() + SETTLED_SECONDS:
        return False
    return (graphql._state(node["closed"]) == issue["state"] and node["updatedAt"] == issue["updated_at"]
            and graphql.labels(node["labels"]["nodes"]) == issue["labels"]
            and graphql._milestone(node["milestone"]) == issue["milestone"]
            and seen["totalCount"] == len(record["comments"])
            and {c["databaseId"]: c["updatedAt"] for c in seen["nodes"]}
            == {c["id"]: c["updated_at"] for c in record["comments"]})


def _leave(asked: Path) -> None:
    """Drop what nobody asked for, or wrote, in `KEEP_SECONDS`, except the thread asked for now."""
    cutoff = time.time() - KEEP_SECONDS
    with open(asked.parent / "store.lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for path in set(asked.parent.glob("*.json*")) - {asked}:
            record = _load(path)
            with contextlib.suppress(OSError):
                last = max(record.get("asked_at", 0), record.get("written_at", 0)) or path.stat().st_mtime
                if last < cutoff:
                    path.unlink()
