"""Evaluate and record the route of a new issue, and the escape it names."""

import re
import shlex
import sys
from datetime import datetime, timezone
from pathlib import Path

from gh_issue_common import _repair

#: harmonic-forge#1232 (sticky-wicket): what the filing computed and whether the board
#: took it. One check in `main_with_route_check`'s `finally` prints `route: unavailable` for every exit
#: that skips the Path write, including exits nobody has written yet.
_ROUTE_STATE: dict = {"path": None, "written": False}


def _print_route_unwritten() -> None:
    if _ROUTE_STATE["path"] is not None and not _ROUTE_STATE["written"]:
        print(f"[GH] route: unavailable — Path={_ROUTE_STATE['path']} was not written "
              f"(the filing stopped before the board took it; see the messages above)", file=sys.stderr)


def _escape_of_repo(key: str) -> str | None:
    """The repo a repo-prefixed key (`F1230`) names, from batch_auth's prefix
    map (the one the BATCH keys already use), or None when it is not one.
    Uppercase only: a lowercase prefix is refused, never guessed, and so is a
    zero number (`F0`), which names no issue (harmonic-forge#1256)."""
    match = re.fullmatch(r"([A-Z])([1-9]\d*)", key or "")
    if not match:
        return None
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
    import batch_auth
    return batch_auth._PREFIX_TO_REPO.get(match.group(1))


def _record_escape(repo: str, issue_number: int, key: str) -> None:
    """harmonic-forge#1248: one `escape.filed` event for the new issue. Fail-open,
    the route record's contract: a telemetry failure prints one line and never
    fails the filing."""
    try:
        telemetry = str(Path(__file__).resolve().parents[1] / "telemetry")
        if telemetry not in sys.path:
            sys.path.insert(0, telemetry)
        import archive
        import emit as telemetry_emit
        origin = archive.origin_for_repo(repo)
        event = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "manual", "repo": repo, "issue": issue_number,
            "account": origin.account, "org": origin.org,
            "actor": "lane1:gh-issue", "event_type": "escape.filed",
            "subject_kind": "escape", "subject_id": f"{repo}#{issue_number}:escape-of:{key}",
            "provenance": "manual", "attrs": {"escape_of_key": key},
        }
        counts = telemetry_emit.emit([event])
        if counts.get("rejected"):
            raise RuntimeError(f"rejected: {counts['rejected']}")
    except Exception as exc:
        print(f"[GH] escape-of: not recorded — {type(exc).__name__}: {" ".join(str(exc).split())}",
              file=sys.stderr)  # one line, whatever the message holds (harmonic-forge#1256)


def _route_at_filing(repo: str, body: str, labels: list[str], issue_number: int,
                     unfinished: list[str] | None = None) -> str | None:
    """harmonic-forge#1232: the filing checkpoint of semantic routing.

    Evaluates the route from the body's backticked paths and the filing's labels,
    records one `checkpoint=filing` event, and returns the Path option ("1", "2"
    or "3") for the board write. Shadow only, and fail-open: a routing error
    prints `route: unavailable` and the issue is filed and boarded as before.
    The imports live here so even a broken routing module cannot stop a filing.
    harmonic-forge#1578: a computed route whose record fails is an unfinished step.
    """
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "routing"))
        import gates
        import route_store
        import scope
        _ROUTE_STATE.update(path=None, written=False)
        unparsed = scope.unparsed_spans(body)
        if unparsed:
            # Fail closed: a path-like span that cannot be read must never lower the route.
            route = gates.Route(1, "unparsed-path", f"path-like span could not be read: {unparsed[0]}")
        else:
            route = gates.evaluate(scope.scope_for_filing(repo, body, labels))
    except Exception as exc:
        print(f"[GH] route: unavailable — {type(exc).__name__}: {exc}", file=sys.stderr)
        return None
    try:
        route_store.record(f"{repo}#{issue_number}", route, decider=route.gate_id, checkpoint="filing")
    except Exception as exc:
        # P2: tighten-only, so a stricter route recorded since is never loosened.
        rerun = _repair(lambda: "python3 -c " + shlex.quote(
            f"import sys; sys.path.insert(0, {str(Path(gates.__file__).parent)!r}); import gates, "
            f"route_store; route_store.record_if_not_looser({f'{repo}#{issue_number}'!r}, "
            f"gates.{route!r}, decider={route.gate_id!r}, checkpoint='filing')"))
        print(f"[GH] route: not recorded — {type(exc).__name__}: {exc}\n  {rerun}", file=sys.stderr)
        if unfinished is not None:
            unfinished.append(f"route filing checkpoint: not recorded; {rerun}")
    _ROUTE_STATE["path"] = str(route.path)
    return str(route.path)
