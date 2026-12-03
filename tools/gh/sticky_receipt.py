#!/usr/bin/env python3
"""Sticky-wicket receipts for repeat reworks (harmonic-forge#997).

`3-lane-protocol.md`'s sticky-wicket trigger is countable: two consecutive
non-PASS rounds on one issue. A round is a Lane 3 gate result or, since
harmonic-forge#1060, a Lane 1 rework (a declined completion); a rework that
answers the non-PASS gate result just before it belongs to that round. A PASS,
or a receipt through the newest round, resets the count. Nothing enforced it, so a third
rework could post with no fresh look at the approach (openclaw-projects#35 took
five). `l1_post.py --kind rework` now refuses once the last two gate results on
the issue are both non-PASS, unless this module holds a receipt recording the
sticky-wicket verdict through the newer of them.

A `relay` rework (harmonic-forge#1354) is no round and answers no gate result:
it is a planned step only Lane 1 can enable, with no change asked of the work.
So `record --through` never names one.

A gate result is read with the same two signals the belt uses
(`watch_lane_posts._is_gate_report`, `gate_ci.verdict_of`). It counts as
non-PASS unless its verdict is exactly `PASS`: FAIL, BLOCKED, CONFLICT and an
unreadable verdict all fail closed.

The receipt records the verdict (PATCH or REFORGE), the gate-result comment it
covers (`through`), and the URL of the sticky-wicket report Lane 1 posted,
verified through the API to be a comment on the same issue. PATCH is also the
exit when both results were environment blocks (an outage, say): the receipt
says sticky-wicket looked, not that the approach changed.

One exemption (harmonic-forge#1019): two BLOCKED results at one Head-SHA, with
the third-newest not also BLOCKED there, do not refuse an AE or sweep attesting
that same SHA, and do not wake the belt. Nothing was patched between them, so
there is no approach to judge (hrse#2379). A rework, handoff or ready-for-l3
after the pair still refuses, and a third block at that SHA is owed as before.

    sticky_receipt.py record --repo OWNER/REPO --issue N --verdict PATCH \\
        --through <round comment id> --comment-url <sticky-wicket report URL>
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

VERDICTS = ("PATCH", "REFORGE")

#: harmonic-forge#1354: a `relay` rework is a step the handoff planned that only
#: Lane 1 can enable (a push, a CI render); it asks for no change to the work, so
#: it is no round and answers no gate result. Read from the comment's own
#: `l1-post` footer only, read through the one own-marker reader the classifier
#: uses (`watch_lane_posts._own_marker`), so the kind and the rework kind always
#: come from the same marker (sticky-wicket PATCH on harmonic-forge#1354).
RELAY = "relay"
#: harmonic-forge#1359: a rebase asks for no change to the work either (main moved
#: under a reviewed branch), so it is no round and answers no gate result, like relay.
NOT_A_ROUND = frozenset({RELAY, "rebase"})
_REWORK_KIND = re.compile(r"\brework=(correction|rebase|relay)\b")


def rework_kind(body: str) -> str | None:
    """The `rework=` value of the same marker `_classify` reads
    (`watch_lane_posts._own_marker`), or None. One reader, so a quoted, fenced
    or indented copy can never set the rework kind while the classifier reads
    another footer."""
    import watch_lane_posts as belt  # noqa: PLC0415 -- imports this module; deferred to break the cycle

    marker = belt._own_marker(body or "")
    found = _REWORK_KIND.search(marker) if marker else None
    return found.group(1) if found else None


def _counted_rework(classified: tuple[str, str] | None, body: str) -> bool:
    """A Lane 1 rework that counts as a round or an answer: every kind but relay and rebase.

    harmonic-forge#1358 (operator ruling 2026-11-13): a rework edited after
    posting has no footer that verifies, so it classifies as nothing; it still
    counts, as a correction would, read from its unverified `kind=rework` (an edited relay or rebase still is not)."""
    if classified == ("l1", "rework"):
        return rework_kind(body) not in NOT_A_ROUND
    if classified is None:
        import watch_lane_posts as belt  # noqa: PLC0415 -- deferred, as above

        if belt._own_marker(body or "") is not None:
            return False
        marker = belt.unverified_marker(body or "") or ""
        kind = belt._KIND_RE.search(marker)
        found = _REWORK_KIND.search(marker)
        # harmonic-forge#1358 preclose pass 1: an edited relay or rebase stays no round.
        return bool(kind and kind.group(1) == "rework") and not (found and found.group(1) in NOT_A_ROUND)
    return False


def receipt_dir() -> Path:
    return Path.home() / ".claude" / "state" / "sticky"


def receipt_path(repo: str, issue: int) -> Path:
    return receipt_dir() / f"{repo.replace('/', '_')}_{issue}.json"


def read(repo: str, issue: int) -> dict | None:
    """A receipt that cannot be read, or names another issue, is no receipt."""
    try:
        data = json.loads(receipt_path(repo, issue).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("repo") != repo or data.get("issue") != issue:
        return None
    return data


def _gh_json(path: str) -> object:
    result = subprocess.run(["gh", "api", "--paginate", path], capture_output=True, text=True,
                            check=False)
    if result.returncode != 0:
        raise SystemExit(f"sticky-receipt: cannot read {path}: {result.stderr.strip()}")
    try:
        return json.loads(result.stdout)
    except ValueError:
        # `--paginate` may emit several arrays back to back.
        decoder, index, items = json.JSONDecoder(), 0, []
        text = result.stdout
        while index < len(text):
            while index < len(text) and text[index].isspace():
                index += 1
            if index >= len(text):
                break
            page, index = decoder.raw_decode(text, index)
            items.extend(page if isinstance(page, list) else [page])
        return items


def parse_pages(text: str) -> list[dict]:
    """Every comment from `gh api --paginate` output, which may be several
    concatenated JSON arrays."""
    decoder, index, items = json.JSONDecoder(), 0, []
    text = text or ""
    while index < len(text):
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            break
        page, index = decoder.raw_decode(text, index)
        items.extend(page if isinstance(page, list) else [page])
    return items


def gate_results(comments: list[dict]) -> list[tuple[int, bool]]:
    """`(comment id, is_pass)` for every Lane 3 gate result, oldest first."""
    import gate_ci  # noqa: PLC0415
    import watch_lane_posts as belt  # noqa: PLC0415

    found = []
    for comment in comments:
        body = comment.get("body") or ""
        classified = belt._classify(body)
        detail = classified[1] if classified else ""
        if belt._is_gate_report(detail, body):
            found.append((int(comment["id"]), gate_ci.verdict_of(body) == "PASS"))
    return found


def gate_details(comments: list[dict]) -> list[tuple[int, str | None, str | None]]:
    """`(comment id, verdict, gated SHA)` for every Lane 3 gate result, oldest first.

    The same classification as `gate_results`; `verdict` is `gate_ci.verdict_of`
    and the SHA is `gate_ci.gated_sha` (None when the report names none)."""
    import gate_ci  # noqa: PLC0415
    import watch_lane_posts as belt  # noqa: PLC0415

    found = []
    for comment in comments:
        body = comment.get("body") or ""
        classified = belt._classify(body)
        detail = classified[1] if classified else ""
        if belt._is_gate_report(detail, body):
            found.append((int(comment["id"]), gate_ci.verdict_of(body), gate_ci.gated_sha(body)))
    return found


def rounds(comments: list[dict]) -> list[tuple[int, bool, str]]:
    """harmonic-forge#1060: `(comment id, is_pass, kind)` for every round, oldest
    first. A round is a Lane 3 gate result (kind `gate`) or a Lane 1 rework
    (kind `rework`, a declined completion); a rework that answers the non-PASS
    gate result immediately before it attaches to that round and adds none."""
    import gate_ci  # noqa: PLC0415
    import watch_lane_posts as belt  # noqa: PLC0415

    found: list[tuple[int, bool, str]] = []
    answered = False
    for comment in comments:
        body = comment.get("body") or ""
        classified = belt._classify(body)
        detail = classified[1] if classified else ""
        if belt._is_gate_report(detail, body):
            found.append((int(comment["id"]), gate_ci.verdict_of(body) == "PASS", "gate"))
            answered = False
        elif _counted_rework(classified, body):
            if found and found[-1][2] == "gate" and not found[-1][1] and not answered:
                answered = True
            else:
                found.append((int(comment["id"]), False, "rework"))
    return found


def _open_rounds(comments: list[dict], through: int | None) -> tuple[list[int], bool]:
    """Non-PASS round ids after the later of the last PASS and `through`, and
    whether the newest is a non-PASS gate result no rework has answered yet."""
    found = rounds(comments)
    tail: list[tuple[int, bool, str]] = []
    for entry in found:
        if entry[1]:
            tail = []
        elif through is None or entry[0] > through:
            tail.append(entry)
    unanswered = False
    if tail and tail[-1][2] == "gate":
        newest = tail[-1][0]
        later = [c for c in comments if int(c["id"]) > newest]
        import watch_lane_posts as belt  # noqa: PLC0415
        unanswered = not any(_counted_rework(belt._classify(c.get("body") or ""), c.get("body") or "")
                             for c in later)
    return [entry[0] for entry in tail], unanswered


def _same_sha(a: str, b: str) -> bool:
    """A gate result may carry a short SHA; compare by prefix both ways."""
    return a.startswith(b) or b.startswith(a)


def same_sha_retry(details: list[tuple[int, str | None, str | None]]) -> str | None:
    """harmonic-forge#1019: the SHA when the last two gate results are both BLOCKED
    at one readable Head-SHA and the third-newest is decidably not another block
    there: a PASS or FAIL, or BLOCKED at a readable different SHA. Anything that
    cannot be decided (an unreadable verdict or SHA, CONFLICT) refuses, which is
    sticky-wicket as before (preclose sticky-wicket PATCH)."""
    if len(details) < 2:
        return None
    # A SHA is readable only as 7-40 hex digits, compared in lower case.
    readable = [(v, x if re.fullmatch(r"[0-9a-f]{7,40}", x := (s or "").lower()) else None)
                for _, v, s in details[-3:]]
    (v1, s1), (v2, s2) = readable[-2], readable[-1]
    if v1 != "BLOCKED" or v2 != "BLOCKED" or not s1 or not s2 or not _same_sha(s1, s2):
        return None
    # The longer of the two, so a short SHA cannot bridge two different full ones.
    sha = max(s1, s2, key=len)
    if len(details) >= 3:
        v0, s0 = readable[-3]
        decidably_other = v0 in ("PASS", "FAIL") or (
            v0 == "BLOCKED" and s0 is not None and not _same_sha(s0, sha))
        if not decidably_other:
            return None
    return sha


#: The posts that change no code, so a same-SHA blocked retry may precede them.
RETRY_EXEMPT_KINDS = ("ae", "sweep", "ae-and-sweep")


def owed(comments: list[dict], posting: str | None = None,
         through: int | None = None, posting_rework_kind: str | None = None) -> tuple[int, int] | None:
    """`(older, newer)` round ids when two consecutive non-PASS rounds stand
    after the later of the last PASS and a receipt's `through` (harmonic-forge#1060).
    `posting="rework"` counts the rework about to post as a round of its own,
    unless it answers an unanswered non-PASS gate result; its pair is then
    `(newest, newest)`. A posting `relay` or `rebase` rework (harmonic-forge#1354, #1359) is not counted."""
    ids, unanswered = _open_rounds(comments, through)
    if posting == "rework" and posting_rework_kind not in NOT_A_ROUND and ids and not unanswered:
        return ids[-1], ids[-1]
    if len(ids) < 2:
        return None
    return ids[-2], ids[-1]


def gate_pair(comments: list[dict], pair: tuple[int, int]) -> bool:
    """F1060 preclose: the #1019 same-SHA exemption applies only when both owed
    rounds are gate results, never when a Lane 1 rework is one of them."""
    gates = {cid for cid, _ in gate_results(comments)}
    return pair[0] in gates and pair[1] in gates


def covered(repo: str, issue: int, newer: int) -> bool:
    receipt = read(repo, issue)
    return bool(receipt and receipt.get("verdict") in VERDICTS
                and int(receipt.get("through") or 0) >= newer)


def refusal(repo: str, issue: int, comments: list[dict], *, kind: str | None = None,
            attested_sha: str | None = None, rework_kind: str | None = None) -> str | None:
    """Why a rework on this issue must not post yet, or None."""
    receipt = read(repo, issue)
    through = (int(receipt.get("through") or 0)
               if receipt and receipt.get("verdict") in VERDICTS else None)
    pair = owed(comments, posting=kind, through=through, posting_rework_kind=rework_kind)
    if pair is None or covered(repo, issue, pair[1]):
        return None
    if kind in RETRY_EXEMPT_KINDS and attested_sha and gate_pair(comments, pair):
        retry = same_sha_retry(gate_details(comments))
        if retry and _same_sha(retry, attested_sha.lower()):
            return None
    older, newer = pair
    rounds_named = (f"issuecomment-{older} and this {kind}" if older == newer
                    else f"issuecomment-{older}, issuecomment-{newer}")
    return (f"{repo}#{issue}: two consecutive non-PASS rounds (gate results or Lane 1 "
            f"reworks: {rounds_named}), so sticky-wicket is owed first "
            "(3-lane-protocol.md's countable trigger). Run the sticky-wicket agent, post its "
            "verdict, then:\n  python3 ~/harmonic-forge/tools/gh/sticky_receipt.py record "
            f"--repo {repo} --issue {issue} --verdict <PATCH|REFORGE> --through {newer} "
            "--comment-url <the posted verdict's URL>")


def _verify_comment(repo: str, issue: int, url: str, through: int, verdict: str) -> str:
    """The report must be a comment on this issue, posted after the gate result it
    covers, that names sticky-wicket and states the recorded verdict."""
    match = re.search(r"(?:issuecomment-|/issues/comments/)(\d+)", url or "")
    if not match:
        raise SystemExit("sticky-receipt: --comment-url must name an issue comment")
    data = _gh_json(f"repos/{repo}/issues/comments/{match.group(1)}")
    if not isinstance(data, dict) or not str(data.get("issue_url", "")).endswith(f"/issues/{issue}"):
        raise SystemExit(f"sticky-receipt: {url} is not a comment on {repo}#{issue}")
    if int(data.get("id") or 0) <= through:
        raise SystemExit(f"sticky-receipt: {url} predates round issuecomment-{through}")
    body = str(data.get("body") or "")
    if not re.search(r"sticky[- ]wicket", body, re.I) or not re.search(rf"\b{verdict}\b", body):
        raise SystemExit(f"sticky-receipt: {url} does not name sticky-wicket and the verdict {verdict}")
    return str(data.get("html_url") or url)


def record(repo: str, issue: int, verdict: str, through: int, comment_url: str) -> Path:
    if verdict not in VERDICTS:
        raise SystemExit(f"sticky-receipt: verdict must be one of {', '.join(VERDICTS)}")
    comments = _gh_json(f"repos/{repo}/issues/{issue}/comments")
    listed = comments if isinstance(comments, list) else []
    if through not in {cid for cid, _, _ in rounds(listed)}:
        raise SystemExit(f"sticky-receipt: issuecomment-{through} is not a round (a gate result "
                         f"or a Lane 1 rework) on {repo}#{issue}")
    # F1060 preclose: a receipt resets the count, so it must name the NEWEST open
    # round; one through an older round would silently clear the owed pair (AC3).
    open_ids, _ = _open_rounds(listed, None)
    if open_ids and through != open_ids[-1]:
        raise SystemExit(f"sticky-receipt: --through must be the newest round, "
                         f"issuecomment-{open_ids[-1]}, not issuecomment-{through}")
    canonical = _verify_comment(repo, issue, comment_url, through, verdict)
    directory = receipt_dir()
    directory.mkdir(parents=True, exist_ok=True)
    entry = {"verdict": verdict, "through": through, "comment_url": canonical,
             "recorded_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
             "family": "claude"}
    payload = with_invocation(read(repo, issue), repo, issue, entry)
    handle = tempfile.NamedTemporaryFile("w", dir=directory, delete=False, suffix=".tmp")
    try:
        json.dump(payload, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    finally:
        handle.close()
    path = receipt_path(repo, issue)
    os.replace(handle.name, path)
    emit_verdict(repo, issue, payload["invocations"][-1], len(payload["invocations"]))
    return path


def with_invocation(prior: dict | None, repo: str, issue: int, entry: dict) -> dict:
    """harmonic-forge#1735 AC3: the receipt with `entry` appended to its
    `invocations` history (idempotent on `comment_url`; a legacy receipt with no
    history becomes the first entry), and today's top-level fields written from
    the newest entry, so `covered()`, the belt and `l1_post` read it unchanged."""
    history: list[dict] = []
    if prior:
        listed = prior.get("invocations")
        if isinstance(listed, list):
            history = [e for e in listed if isinstance(e, dict)]
        elif prior.get("comment_url"):
            history = [{key: prior.get(key) for key in
                        ("verdict", "through", "comment_url", "recorded_at")} | {"family": "claude"}]
    # Pass-1 finding: a record for a URL already held replaces that entry (as
    # main's whole-receipt overwrite did), so a corrected --verdict or --through
    # is never dropped while the CLI reports success, and an older, higher
    # through never outlives a newer record. Still one entry per URL.
    history = [e for e in history if e.get("comment_url") != entry["comment_url"]] + [entry]
    newest = history[-1]
    return {"repo": repo, "issue": issue, "verdict": newest["verdict"],
            "through": newest["through"], "comment_url": newest["comment_url"],
            "recorded_at": newest["recorded_at"], "invocations": history}


def emit_verdict(repo: str, issue: int, entry: dict, invocation_n: int) -> None:
    """harmonic-forge#1735 AC3: one `sticky.verdict` (source `advisory`) per
    record, ids only. Best-effort, as `preclose_check.emit_force` is: any
    exception but KeyboardInterrupt is printed and never changes the outcome."""
    try:
        telemetry = str(Path(__file__).resolve().parent.parent / "telemetry")
        if telemetry not in sys.path:
            sys.path.insert(0, telemetry)
        import archive  # noqa: PLC0415
        import emit as telemetry_emit  # noqa: PLC0415
        origin = archive.origin_for_repo(repo)
        found = re.search(r"(?:issuecomment-|/issues/comments/)(\d+)", str(entry.get("comment_url") or ""))
        comment_id = found.group(1) if found else ""
        moment = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        event = {
            "ts": moment, "source": "advisory", "repo": repo, "issue": issue,
            "account": origin.account, "org": origin.org, "actor": "advisory:sticky-wicket",
            "event_type": "sticky.verdict", "subject_kind": "comment",
            "subject_id": f"sticky-receipt:{comment_id}", "provenance": "manual",
            "attrs": {"comment_id": comment_id, "verdict": str(entry.get("verdict") or ""),
                      "through": str(entry.get("through") or ""), "family": "claude",
                      "invocation_n": int(invocation_n)},
        }
        counts = telemetry_emit.emit([event])
        if counts.get("rejected"):
            print(f"sticky-receipt: verdict telemetry rejected: {counts['rejected']}", file=sys.stderr)
    except KeyboardInterrupt:
        raise
    except BaseException as exc:  # noqa: BLE001 - telemetry never changes the outcome
        print(f"sticky-receipt: verdict telemetry not written: {type(exc).__name__}: {exc}",
              file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("record", help="Record the sticky-wicket verdict through a round.")
    rec.add_argument("--repo", required=True)
    rec.add_argument("--issue", type=int, required=True)
    rec.add_argument("--verdict", required=True, choices=VERDICTS)
    rec.add_argument("--through", type=int, required=True,
                     help="The newest round's comment id (a gate result or a Lane 1 rework) the verdict covers.")
    rec.add_argument("--comment-url", required=True,
                     help="The posted sticky-wicket report on the same issue.")
    args = parser.parse_args()
    path = record(args.repo, args.issue, args.verdict, args.through, args.comment_url)
    print(f"sticky-receipt: {args.verdict} recorded for {args.repo}#{args.issue} through "
          f"issuecomment-{args.through}\n  {path}")


if __name__ == "__main__":
    main()
