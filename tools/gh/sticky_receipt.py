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
import contextlib
import datetime
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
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
    import lane_comment_grammar as belt  # noqa: PLC0415 -- deferred: loaded only when a body is read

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
        import lane_comment_grammar as belt  # noqa: PLC0415 -- deferred, as above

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
    # Epoch-1 sticky PATCH: GitHub repo names are case-insensitive, so the
    # receipt is keyed on the lowercased slug; two spellings share one receipt.
    return receipt_dir() / f"{repo.lower().replace('/', '_')}_{issue}.json"


def read(repo: str, issue: int) -> dict | None:
    """A receipt that cannot be read, or names another issue, is no receipt."""
    try:
        data = json.loads(receipt_path(repo, issue).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # Epoch-1 sticky PATCH: the slug is compared case-insensitively, as the
    # path is keyed, so a mixed-case spelling reads the one receipt.
    if (not isinstance(data, dict) or str(data.get("repo") or "").lower() != repo.lower()
            or data.get("issue") != issue):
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
    import lane_comment_grammar as belt  # noqa: PLC0415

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
    import lane_comment_grammar as belt  # noqa: PLC0415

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
    import lane_comment_grammar as belt  # noqa: PLC0415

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
        import lane_comment_grammar as belt  # noqa: PLC0415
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


#: harmonic-forge#1736 AC2: the families whose verdict clears a repeat fire.
XF_FAMILIES = ("astra", "operator")


def invocations(receipt: dict | None) -> list[dict]:
    """The receipt's recorded verdicts, oldest first (harmonic-forge#1735's
    `invocations`; a legacy single-verdict receipt is one entry)."""
    if not receipt:
        return []
    listed = receipt.get("invocations")
    if isinstance(listed, list):
        return [e for e in listed if isinstance(e, dict) and e.get("verdict") in VERDICTS]
    if receipt.get("verdict") in VERDICTS:
        return [{key: receipt.get(key) for key in
                 ("verdict", "through", "comment_url", "recorded_at")} | {"family": "claude"}]
    return []


def is_repeat(receipt: dict | None, newer: int) -> bool:
    """harmonic-forge#1736 AC1: the pair ending at round ``newer`` is a repeat
    fire when the receipt already holds a verdict recorded through an earlier
    round. A first fire, and the record that answers it, are unchanged."""
    return any(int(e.get("through") or 0) < newer for e in invocations(receipt))


def covered(repo: str, issue: int, newer: int) -> bool:
    """A verdict through ``newer`` exists; on a repeat fire (AC2) the newest
    such verdict must be Astra's or the operator's, never same-family."""
    receipt = read(repo, issue)
    covering = [e for e in invocations(receipt) if int(e.get("through") or 0) >= newer]
    if not covering:
        return False
    if is_repeat(receipt, newer):
        # D160: Astra's verdict covers only once its posted comment is attached.
        newest = covering[-1]
        return newest.get("family") in XF_FAMILIES and bool(newest.get("comment_url"))
    return True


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
    if is_repeat(receipt, newer):
        return repeat_refusal(repo, issue, rounds_named, newer)
    return (f"{repo}#{issue}: two consecutive non-PASS rounds (gate results or Lane 1 "
            f"reworks: {rounds_named}), so sticky-wicket is owed first "
            "(3-lane-protocol.md's countable trigger). Run the sticky-wicket agent, post its "
            "verdict, then:\n  python3 ~/harmonic-forge/tools/gh/sticky_receipt.py record "
            f"--repo {repo} --issue {issue} --verdict <PATCH|REFORGE> --through {newer} "
            "--comment-url <the posted verdict's URL>")


def repeat_refusal(repo: str, issue: int, rounds_named: str, newer: int) -> str:
    """AC2: the refusal text for a repeat fire names the cross-family step."""
    tool = Path(__file__).resolve()
    return (f"{repo}#{issue}: two consecutive non-PASS rounds ({rounds_named}) fired sticky-wicket "
            "again on an issue that already holds a verdict, so this repeat is decided by Astra's "
            "binding cross-family verdict, never the same family (harmonic-forge#1736). Run the "
            "sticky-wicket agent for its verdict, then run Astra's call IN THE BACKGROUND (it takes "
            f"minutes):\n  python3 {tool} record --xf --repo {repo} --issue {issue} --through {newer} "
            "--pr <PR number> --repo-dir <clean checkout at the PR head> --same-family-verdict "
            f"<PATCH|REFORGE>\npost Astra's verdict (naming its call id), then:\n  python3 {tool} record "
            f"--attach --repo {repo} --issue {issue} --through {newer} --comment-url <the posted verdict>")


def _verify_comment(repo: str, issue: int, url: str, through: int, verdict: str,
                    also: str | None = None) -> str:
    """The report must be a comment on this issue, posted after the gate result it
    covers, that names sticky-wicket and states the recorded verdict (and
    ``also``, when given, in the same fetch of the same body)."""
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
    if also is not None and (not also or also not in body):
        raise SystemExit(f"sticky-receipt: {url} does not name {also!r}")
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
    if is_repeat(read(repo, issue), through):
        # AC1/AC3: a repeat is recorded only from Astra's envelope or the
        # operator's ruling; a same-family record would also rewrite history.
        raise SystemExit(f"sticky-receipt: {repo}#{issue} already holds a sticky-wicket verdict through "
                         f"an earlier round, so issuecomment-{through} is a repeat fire: record it with "
                         "`record --xf` (Astra's call, harmonic-forge#1736), never a same-family --verdict")
    canonical = _verify_comment(repo, issue, comment_url, through, verdict)
    entry = {"verdict": verdict, "through": through, "comment_url": canonical,
             "recorded_at": _now(), "family": "claude"}
    with receipt_lock():
        receipt = read(repo, issue)
        if is_repeat(receipt, through):
            raise SystemExit(f"sticky-receipt: issuecomment-{through} became a repeat fire; nothing written")
        # Pass-2 finding: a same-family record can never reuse (and so erase) a
        # recorded verdict's comment.
        if any(e.get("comment_url") == canonical and e.get("family") in XF_FAMILIES
               for e in invocations(receipt)):
            _refuse_reused_url(receipt, canonical)
        return _write(repo, issue, with_invocation(receipt, repo, issue, entry))


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _write(repo: str, issue: int, payload: dict) -> Path:
    directory = receipt_dir()
    directory.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile("w", dir=directory, delete=False, suffix=".tmp")
    try:
        json.dump(payload, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    finally:
        handle.close()
    path = receipt_path(repo, issue)
    os.replace(handle.name, path)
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
    # Pass-2 finding: the dedup never drops an astra or operator entry, and an
    # entry with no URL (an unattached Astra verdict) replaces nothing.
    url = entry.get("comment_url")
    history = [e for e in history if not url or e.get("comment_url") != url
               or e.get("family") in XF_FAMILIES] + [entry]
    return with_history(prior, repo, issue, history)


def with_history(prior: dict | None, repo: str, issue: int, history: list[dict]) -> dict:
    """The receipt with ``history`` as its invocations. Every other key the
    prior receipt holds (`refused`, `xf_history`) is carried, and the
    top-level fields (which `refusal()` and the belt read as the round cutoff)
    come from the newest entry that can cover a round: an Astra verdict not yet
    attached never moves the cutoff, so its round stays owed until --attach
    (reforge pass-1 findings 1 and 4)."""
    payload = {**(prior or {}), "repo": repo.lower(), "issue": issue, "invocations": history}
    standing = [e for e in history if e.get("family") != "astra" or e.get("comment_url")]
    if standing:
        top = standing[-1]
        payload.update(verdict=top["verdict"], through=top["through"],
                       comment_url=top.get("comment_url"), recorded_at=top.get("recorded_at"))
    return payload


#: AC3: the one decisive assumption's verdict maps to the sticky verdict;
#: `uncheckable` (or anything else) is no verdict and goes to AC6.
XF_VERDICT = {"refuted": "PATCH", "confirmed": "REFORGE"}
TOOL_PATH = "tools/gh/sticky_receipt.py"


def _lane_path() -> None:
    lane = str(Path(__file__).resolve().parent.parent / "lane")
    if lane not in sys.path:
        sys.path.insert(0, lane)


def emit_event(repo: str, issue: int, event_type: str, subject: str, attrs: dict) -> None:
    """AC4/AC6: one best-effort telemetry event, ids and words only. Any
    exception but KeyboardInterrupt is printed and never changes the outcome."""
    try:
        telemetry = str(Path(__file__).resolve().parent.parent / "telemetry")
        if telemetry not in sys.path:
            sys.path.insert(0, telemetry)
        import archive  # noqa: PLC0415
        import emit as telemetry_emit  # noqa: PLC0415
        origin = archive.origin_for_repo(repo)
        event = {
            "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "advisory", "repo": repo, "issue": issue,
            "account": origin.account, "org": origin.org, "actor": "advisory:sticky-wicket",
            "event_type": event_type, "subject_kind": "issue",
            "subject_id": f"{event_type}:{repo}#{issue}:{subject}", "provenance": "manual",
            "attrs": attrs,
        }
        counts = telemetry_emit.emit([event])
        if counts.get("rejected"):
            print(f"sticky-receipt: {event_type} telemetry rejected: {counts['rejected']}", file=sys.stderr)
    except KeyboardInterrupt:
        raise
    except BaseException as exc:  # noqa: BLE001 - telemetry never changes the outcome
        print(f"sticky-receipt: {event_type} telemetry not written: {type(exc).__name__}: {exc}",
              file=sys.stderr)


def pr_head(repo: str, issue: int, pr: int) -> tuple[str, str]:
    """AC3: the head the call reads is the issue's open PR branch head, read
    from the PR itself, never typed: the PR is open on ``repo`` and its title
    or body names the issue."""
    data = _gh_json(f"repos/{repo}/pulls/{pr}")
    if not isinstance(data, dict) or data.get("state") != "open":
        raise SystemExit(f"sticky-receipt: {repo} PR #{pr} is not an open pull request")
    base = (data.get("base") or {}).get("repo") or {}
    if str(base.get("full_name") or "").lower() != repo.lower():
        raise SystemExit(f"sticky-receipt: PR #{pr} is not on {repo}")
    name = repo.split("/", 1)[1]
    text = f"{data.get('title') or ''}\n{data.get('body') or ''}"
    if not re.search(rf"(?<![\w/#-])(?:{re.escape(name)})?#{issue}\b", text):
        raise SystemExit(f"sticky-receipt: PR #{pr}'s title and body do not name {repo}#{issue}")
    head = str((data.get("head") or {}).get("sha") or "")
    base_sha = str((data.get("base") or {}).get("sha") or "")
    if not re.fullmatch(r"[0-9a-f]{40}", head) or not re.fullmatch(r"[0-9a-f]{40}", base_sha):
        raise SystemExit(f"sticky-receipt: PR #{pr} has no readable head or base SHA")
    return head, base_sha


@contextlib.contextmanager
def receipt_lock():
    """D159: every read-check-write of a receipt holds this exclusive lock
    (the force_grant.grant_lock pattern), never across a GitHub read or the
    Astra call."""
    directory = receipt_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / ".lock", "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _running(pending: dict) -> bool:
    """The round's call may still be running: until ``recorded_at`` plus the
    call's timeout and its kill grace. Epoch-1 sticky PATCH: no pid is read, so
    no window exists before one is recorded; killing the wrapper only delays
    the round to its deadline, after which the next ``--xf`` finalizes it from
    its recorded envelope (D161) or the operator rules on it."""
    try:
        start = datetime.datetime.fromisoformat(str(pending.get("recorded_at")))
    except ValueError:
        return False
    if start.tzinfo is None:
        start = start.replace(tzinfo=datetime.timezone.utc)
    deadline = start + datetime.timedelta(seconds=XF_TIMEOUT_S + XF_KILL_GRACE_S)
    return datetime.datetime.now(datetime.timezone.utc) < deadline


def _round_state(receipt: dict | None, through: int) -> tuple[str, dict | None]:
    """What the round already holds: ("decided", entry) for an astra or
    operator verdict through it, ("refused", entry), ("pending", entry), or
    ("empty", None). A refusal or pending entry is for this round exactly."""
    decided = [e for e in invocations(receipt) if e.get("family") in XF_FAMILIES
               and int(e.get("through") or 0) >= through]
    if decided:
        return "decided", decided[-1]
    for entry in reversed((receipt or {}).get("refused") or []):
        if isinstance(entry, dict) and int(entry.get("through") or 0) == through:
            return ("pending" if entry.get("status") == "pending" else "refused"), entry
    return "empty", None


def _repeat_round(repo: str, issue: int, through: int) -> tuple[list[dict], dict | None]:
    """The checks every repeat-fire record shares: ``through`` is the newest
    open round, and the receipt holds a verdict through an earlier round."""
    comments = _gh_json(f"repos/{repo}/issues/{issue}/comments")
    listed = comments if isinstance(comments, list) else []
    if through not in {cid for cid, _, _ in rounds(listed)}:
        raise SystemExit(f"sticky-receipt: issuecomment-{through} is not a round on {repo}#{issue}")
    open_ids, _ = _open_rounds(listed, None)
    if open_ids and through != open_ids[-1]:
        raise SystemExit(f"sticky-receipt: --through must be the newest round, "
                         f"issuecomment-{open_ids[-1]}, not issuecomment-{through}")
    receipt = read(repo, issue)
    if not is_repeat(receipt, through):
        raise SystemExit(f"sticky-receipt: issuecomment-{through} is a first sticky-wicket fire on "
                         f"{repo}#{issue}; record it with the same-family --verdict (harmonic-forge#1736 AC1)")
    return listed, receipt


def _refuse_reused_url(receipt: dict | None, url: str) -> None:
    """A verdict needs its own posted comment, so the history's comment_url
    dedup can never erase an earlier verdict."""
    if any(e.get("comment_url") == url for e in invocations(receipt)):
        raise SystemExit(f"sticky-receipt: {url} already records a verdict on this issue; "
                         "post the verdict as its own comment")


def _xf_outcome(out: str, astra: str, head: str | None = None) -> dict:
    """AC3 step 5: the outcome is the envelope at the fresh --out path, never
    the exit code. A failed reviewer exits 0 with process-error; an interrupted
    call leaves no file; the fallback can leave it empty. Only one parseable
    `ok` record from the Astra model with one assumption verdict is a verdict."""
    _lane_path()
    import xf_envelope  # noqa: PLC0415
    try:
        records = xf_envelope.records(out, "sticky-receipt")
    except SystemExit:
        return {"status": "no-envelope", "verdict": None, "word": "", "call_id": None}
    item = records[0] if len(records) == 1 else {}
    call = (item.get("binding") or {}).get("call_id") if isinstance(item.get("binding"), dict) else None
    report = item.get("report") if isinstance(item.get("report"), dict) else {}
    assumptions = report.get("assumptions") if isinstance(report.get("assumptions"), list) else []
    status = str(item.get("status") or "unparseable") if len(records) == 1 else f"{len(records)}-records"
    word = str((assumptions[0] or {}).get("verdict") or "") if len(assumptions) == 1 \
        and isinstance(assumptions[0], dict) else ""
    verdict = XF_VERDICT.get(word) if (status == "ok" and item.get("verify_model") == astra
                                       and len(assumptions) == 1) else None
    bound = (item.get("binding") or {}).get("head_sha") if isinstance(item.get("binding"), dict) else None
    if verdict and head and bound != head:
        # Reforge pass-1 finding 2: the call must have read the PR head.
        verdict, status = None, "head-mismatch"
    return {"status": status, "verdict": verdict, "word": word, "call_id": call, "item": item,
            "sha256": xf_envelope.digest(out, "sticky-receipt") if records else None}


def _finalize(repo: str, issue: int, through: int, nonce: str, out: str, astra: str,
              same_family: str | None, head: str | None = None) -> tuple[int, str]:
    """AC3 step 5, under the lock: replace only this run's pending entry."""
    outcome = _xf_outcome(out, astra, head)
    with receipt_lock():
        receipt = read(repo, issue) or {"repo": repo.lower(), "issue": issue}
        refused = [e for e in receipt.get("refused") or [] if isinstance(e, dict)]
        mine = [e for e in refused if e.get("status") == "pending" and e.get("nonce") == nonce]
        operator = any(e.get("family") == "operator" and int(e.get("through") or 0) >= through
                       for e in invocations(receipt))
        record = {"through": through, "call_id": outcome["call_id"], "status": outcome["status"],
                  "verdict_word": outcome["word"], "verdict": outcome["verdict"],
                  "envelope_sha256": outcome.get("sha256"), "recorded_at": _now(),
                  # Reforge pass-1 finding 3: a refusal keeps where the call writes,
                  # so a late envelope is still shown to the operator.
                  "out": out, "astra": astra}
        if not mine or operator:
            # N4: never append after the operator's ruling for this round.
            history = [e for e in receipt.get("xf_history") or [] if isinstance(e, dict)]
            _write(repo, issue, {**receipt, "xf_history": history + [record]})
            return 1, (f"sticky-receipt: the round's pending entry is gone or the operator has ruled; "
                       f"Astra's outcome ({outcome['verdict'] or outcome['status']}) is kept as "
                       "non-covering history")
        rest = [e for e in refused if e is not mine[0]]
        if outcome["verdict"] is None:
            refusal = {**record, "status": outcome["status"] if outcome["status"] != "ok" else "unusable"}
            _write(repo, issue, {**receipt, "refused": rest + [refusal]})
            result = None
        else:
            report = outcome["item"].get("report") or {}
            entry = {"verdict": outcome["verdict"], "through": through, "comment_url": None,
                     "recorded_at": _now(), "family": "astra", "call_id": outcome["call_id"],
                     "envelope_sha256": outcome["sha256"], "verify_model": astra,
                     "same_family_verdict": same_family, "summary": str(report.get("summary") or ""),
                     "findings": report.get("findings") if isinstance(report.get("findings"), list) else []}
            payload = with_invocation({**receipt, "refused": rest}, repo, issue, entry)
            _write(repo, issue, payload)
            result = (entry, len(payload["invocations"]))
    if result is None:
        emit_event(repo, issue, "sticky.xf_refused", str(outcome["call_id"] or nonce),
                   {"through": str(through), "call_id": str(outcome["call_id"] or ""),
                    "status": outcome["status"], "verdict_word": outcome["word"]})
        return 2, (f"sticky-receipt: Astra's call gave no usable verdict (status {outcome['status']!r}, "
                   f"assumption verdict {outcome['word'] or 'none'!r}); the round is refused and never "
                   "falls back to the same family. The operator decides it: `sticky_receipt.py record "
                   f"--operator-ruling --repo {repo} --issue {issue} --through {through} --verdict "
                   "<PATCH|REFORGE> --comment-url <posted ruling>`; the precheck gate refuses it with a "
                   "refusal id that only the operator's `FORCE <KEY> gate <refusal-id>` line releases.")
    entry, n = result
    if same_family and same_family != entry["verdict"]:
        emit_event(repo, issue, "sticky.disagreement", str(n),
                   {"invocation_n": n, "claude_verdict": same_family, "astra_verdict": entry["verdict"]})
    return 0, (f"sticky-receipt: Astra's {entry['verdict']} recorded for {repo}#{issue} through "
               f"issuecomment-{through} (call {entry['call_id']}). It covers the round once posted and "
               f"attached: post it, then `sticky_receipt.py record --attach --repo {repo} --issue {issue} "
               f"--through {through} --comment-url <the posted verdict>` (D160).")


#: How long `record --xf` lets the Astra call run before SIGTERM (calls on
#: harmonic-forge#1736 took 176 to 180 s), and how long after SIGTERM before
#: SIGKILL. Their sum after a pending entry's recorded_at is its deadline.
XF_TIMEOUT_S = 900
XF_KILL_GRACE_S = 60


def _run_call(script: Path, args: list[str], astra: str) -> None:
    """Run cross_family_call.sh in its own process group. A timeout is SIGTERM
    to the group (the script then kills its reviewer tree, pitch N1); only if
    the group outlives the kill grace is it killed, so finalize never runs
    while the call can still write (reforge pass-1 finding 3)."""
    env = {**os.environ, "CROSS_FAMILY_VERIFY_MODEL": astra}
    proc = subprocess.Popen([str(script), *args], env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        proc.wait(timeout=XF_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=XF_KILL_GRACE_S)
        # Post-verdict row 5: the group is killed after the grace whether or
        # not its leader exited on SIGTERM, so no descendant that ignored the
        # TERM is left able to write the envelope.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def record_xf(repo: str, issue: int, through: int, *, pr: int, repo_dir: str,
              same_family: str) -> tuple[int, str]:
    """AC3 (reforge epoch 1): record a repeat fire by running Astra's call
    here, after a pending entry binds the round to this first call."""
    _listed, receipt = _repeat_round(repo, issue, through)
    state, entry = _round_state(receipt, through)
    if state == "pending" and entry and not _running(entry):
        # D161: a dead writer's round is finalized from the envelope its
        # first call left, never from a new call.
        return _finalize(repo, issue, through, str(entry.get("nonce")), str(entry.get("out") or ""),
                         str(entry.get("astra") or ""), entry.get("same_family_verdict"),
                         head=entry.get("head"))
    if state != "empty":
        raise SystemExit(f"sticky-receipt: issuecomment-{through} already holds a {state} cross-family "
                         "entry; a round takes one Astra call"
                         + (" (call in progress)" if state == "pending" else
                            "; the operator decides a refused round (--operator-ruling)"
                            if state == "refused" else ""))
    head, base = pr_head(repo, issue, pr)
    _lane_path()
    import build_cross_family_brief as builder  # noqa: PLC0415
    try:
        brief = builder.sticky_brief(repo, issue, head, through, repo_dir, base=base)
    except (ValueError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"sticky-receipt: no brief, nothing written: {exc}")
    models = str(Path(__file__).resolve().parent.parent / "models")
    if models not in sys.path:
        sys.path.insert(0, models)
    import resolve_model  # noqa: PLC0415
    try:
        astra = resolve_model.resolve("astra")
    except (KeyError, LookupError, OSError) as exc:
        raise SystemExit(f"sticky-receipt: the Astra model cannot be resolved, nothing written: {exc}")
    work = Path(tempfile.mkdtemp(prefix=f"xf-{issue}-{through}-", dir=_xf_dir()))
    brief_path, out = work / "brief.md", work / "envelope.jsonl"
    nonce = uuid.uuid4().hex
    with receipt_lock():
        receipt = read(repo, issue)
        state, _entry = _round_state(receipt, through)
        if state != "empty" or not is_repeat(receipt, through):
            raise SystemExit(f"sticky-receipt: issuecomment-{through} changed while the brief was built "
                             f"({state}); nothing written")
        refused = [e for e in (receipt or {}).get("refused") or [] if isinstance(e, dict)]
        pending = {"through": through, "status": "pending", "nonce": nonce, "out": str(out),
                   "brief": str(brief_path), "astra": astra, "head": head,
                   "same_family_verdict": same_family, "recorded_at": _now()}
        _write(repo, issue, {**receipt, "refused": refused + [pending]})
    brief_path.write_text(brief, encoding="utf-8")
    # Epoch-1 sticky PATCH (D165): Astra reads a detached worktree of the PR
    # head that this run creates, never the caller's checkout, so nothing the
    # session writes there (tracked, untracked, ignored or skip-worktree)
    # reaches the reviewer. A failed snapshot runs no call; the round is then
    # refused (no envelope) and the operator decides it.
    tree = work / "tree"
    made = _snapshot(repo_dir, tree, head)
    try:
        if made.returncode == 0:
            if not _claim_call(repo, issue, nonce):
                # Post-verdict row 2: the snapshot outlived the deadline and
                # another run finalized this round; no call is made after it.
                return 1, (f"sticky-receipt: issuecomment-{through} was finalized while the snapshot "
                           "was made; no Astra call was run")
            script = Path(__file__).resolve().parents[1] / "lane" / "cross_family_call.sh"
            _run_call(script, ["--caller", "claude", "--families", "2", "--posture", "verify",
                               "--brief", str(brief_path), "--cwd", str(tree), "--out", str(out),
                               "--issue", f"{repo}#{issue}"], astra)
        return _finalize(repo, issue, through, nonce, str(out), astra, same_family, head=head)
    finally:
        if made.returncode == 0:
            _remove_snapshot(repo_dir, tree)


def _snapshot(repo_dir: str, tree: Path, head: str) -> subprocess.CompletedProcess:
    """The detached worktree of the PR head that Astra reads (D165)."""
    return subprocess.run(["git", "-C", repo_dir, "worktree", "add", "--detach", str(tree), head],
                          capture_output=True, text=True)


def _claim_call(repo: str, issue: int, nonce: str) -> bool:
    """Post-verdict row 2: under the lock, confirm this run's pending entry is
    still pending and restart its deadline at the call, so the call's whole
    timeout and kill grace lie inside it. False when another run finalized
    the round while the snapshot was made."""
    with receipt_lock():
        receipt = read(repo, issue) or {}
        for entry in receipt.get("refused") or []:
            if isinstance(entry, dict) and entry.get("nonce") == nonce and entry.get("status") == "pending":
                entry["recorded_at"] = _now()
                _write(repo, issue, receipt)
                return True
    return False


def _remove_snapshot(repo_dir: str, tree: Path) -> None:
    """Post-verdict row 1: a failed `worktree remove` is never ignored. The
    snapshot is this tool's own, so it is removed even when locked (`--force`
    twice); if that still fails the tree is deleted by hand and its
    registration pruned, and anything left is named on stderr."""
    gone = subprocess.run(["git", "-C", repo_dir, "worktree", "remove", "--force", "--force", str(tree)],
                          capture_output=True, text=True)
    if gone.returncode == 0:
        return
    shutil.rmtree(tree, ignore_errors=True)
    subprocess.run(["git", "-C", repo_dir, "worktree", "prune"], capture_output=True, text=True)
    if tree.exists():
        print(f"sticky-receipt: the snapshot {tree} could not be removed "
              f"({gone.stderr.strip() or gone.returncode}); delete it and run `git worktree prune`",
              file=sys.stderr)


def _xf_dir() -> Path:
    path = receipt_dir() / "xf"
    path.mkdir(parents=True, exist_ok=True)
    return path


def record_attach(repo: str, issue: int, through: int, comment_url: str) -> tuple[int, str]:
    """D160: Astra's recorded verdict covers the round only once its posted
    comment, naming sticky-wicket, the verdict word and the call id, is
    attached."""
    receipt = read(repo, issue)
    waiting = [e for e in invocations(receipt) if e.get("family") == "astra"
               and int(e.get("through") or 0) == through and not e.get("comment_url")]
    if not waiting:
        raise SystemExit(f"sticky-receipt: no unattached Astra verdict through issuecomment-{through} "
                         f"on {repo}#{issue}")
    entry = waiting[-1]
    if not entry.get("call_id"):
        raise SystemExit("sticky-receipt: the Astra verdict carries no call id; the operator decides it")
    canonical = _verify_comment(repo, issue, comment_url, through, str(entry["verdict"]),
                                also=str(entry["call_id"]))
    with receipt_lock():
        receipt = read(repo, issue)
        _refuse_reused_url(receipt, canonical)
        history = invocations(receipt)
        for item in history:
            if item.get("family") == "astra" and item.get("call_id") == entry.get("call_id") \
                    and not item.get("comment_url"):
                item["comment_url"], item["attached_at"] = canonical, _now()
                break
        else:
            raise SystemExit("sticky-receipt: the Astra verdict changed while attaching; nothing written")
        path = _write(repo, issue, with_history(receipt, repo, issue, history))
    return 0, (f"sticky-receipt: Astra's {entry['verdict']} for {repo}#{issue} through issuecomment-{through} "
               f"is attached to {canonical} and now covers the round\n  {path}")


def record_operator(repo: str, issue: int, through: int, verdict: str | None,
                    comment_url: str | None, *, dry_run: bool) -> tuple[int, str]:
    """AC6: the operator's ruling on a repeat fire whose call was refused, or
    whose pending writer died. Precheck-gated: the real run proceeds only on
    the operator's FORCE gate grant for this exact call; no precheck form
    writes a receipt."""
    if not verdict or not comment_url:
        raise SystemExit("sticky-receipt: --operator-ruling needs --verdict and --comment-url")
    _listed, receipt = _repeat_round(repo, issue, through)
    state, entry = _round_state(receipt, through)
    if state == "pending" and entry and _running(entry):
        raise SystemExit(f"sticky-receipt: issuecomment-{through} has an Astra call in progress "
                         "until its deadline")
    if state not in ("refused", "pending"):
        raise SystemExit(f"sticky-receipt: no refused cross-family call is recorded for {repo}#{issue} "
                         f"through issuecomment-{through}; the operator's ruling follows one (AC6)")
    shown = ""
    if entry and entry.get("out"):
        seen = _xf_outcome(str(entry["out"]), str(entry.get("astra") or ""), entry.get("head"))
        shown = ("; no envelope yet" if seen["status"] == "no-envelope" else
                 f"; Astra's recorded envelope says {seen['verdict'] or seen['status']}"
                 f" (assumption verdict {seen['word'] or 'none'})")
    canonical = _verify_comment(repo, issue, comment_url, through, verdict)
    if dry_run:
        return 0, (f"sticky-receipt: --operator-ruling preconditions hold for {repo}#{issue} through "
                   f"issuecomment-{through} ({state}{shown}); nothing written")
    import _preflight  # noqa: PLC0415
    refusal = _preflight.require(TOOL_PATH, sys.argv[1:])
    if refusal:
        raise SystemExit(f"sticky-receipt: {refusal}")
    with receipt_lock():
        receipt = read(repo, issue)
        _refuse_reused_url(receipt, canonical)
        state, _entry = _round_state(receipt, through)
        if state not in ("refused", "pending"):
            raise SystemExit(f"sticky-receipt: issuecomment-{through} changed ({state}); nothing written")
        entry = {"verdict": verdict, "through": through, "comment_url": canonical,
                 "recorded_at": _now(), "family": "operator"}
        path = _write(repo, issue, with_invocation(receipt, repo, issue, entry))
    return 0, (f"sticky-receipt: the operator's {verdict} recorded for {repo}#{issue} through "
               f"issuecomment-{through}{shown}\n  {path}")


def main() -> None:
    # Pass-1 finding: no abbreviations. The precheck gate matches the literal
    # `--operator-ruling` token, so `--op` must never parse as it.
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("record", help="Record the sticky-wicket verdict through a round.",
                         allow_abbrev=False)
    rec.add_argument("--repo", required=True)
    rec.add_argument("--issue", type=int, required=True)
    rec.add_argument("--verdict", choices=VERDICTS,
                     help="A first fire's same-family verdict, or the operator's ruling.")
    rec.add_argument("--through", type=int, required=True,
                     help="The newest round's comment id (a gate result or a Lane 1 rework) the verdict covers.")
    rec.add_argument("--comment-url",
                     help="The posted sticky-wicket report (or ruling, or Astra's posted verdict) on the same issue.")
    xf = rec.add_argument_group("repeat fire (harmonic-forge#1736)")
    xf.add_argument("--xf", action="store_true",
                    help="Run Astra's binding cross-family call for a repeat fire and record its "
                         "verdict (AC3). Takes minutes: run it in the background.")
    xf.add_argument("--attach", action="store_true",
                    help="Attach Astra's posted verdict comment, which makes it cover the round (D160).")
    xf.add_argument("--same-family-verdict", choices=VERDICTS,
                    help="With --xf: the same-family agent's verdict for this repeat (AC4).")
    xf.add_argument("--pr", type=int, help="With --xf: the issue's open PR, whose head the call reads.")
    xf.add_argument("--repo-dir", help="With --xf: a clean checkout at the PR head.")
    xf.add_argument("--operator-ruling", action="store_true",
                    help="AC6: record the operator's ruling after a refused call; released only by "
                         "the operator's FORCE <KEY> gate <refusal-id> line.")
    xf.add_argument("--dry-run", action="store_true",
                    help="With --operator-ruling: check its preconditions and write nothing.")
    args = parser.parse_args()
    modes = [m for m in ("xf", "attach", "operator_ruling") if getattr(args, m)]
    if len(modes) > 1:
        raise SystemExit("sticky-receipt: --xf, --attach and --operator-ruling are separate modes")
    if args.dry_run and modes != ["operator_ruling"]:
        raise SystemExit("sticky-receipt: --dry-run applies only with --operator-ruling")
    if args.operator_ruling:
        status, message = record_operator(args.repo, args.issue, args.through, args.verdict,
                                          args.comment_url, dry_run=args.dry_run)
    elif args.xf:
        if args.verdict or args.comment_url:
            raise SystemExit("sticky-receipt: --xf reads Astra's verdict from its own call; drop "
                             "--verdict and --comment-url, and attach the posted verdict with --attach")
        missing = [flag for flag, value in (("--pr", args.pr), ("--repo-dir", args.repo_dir),
                                            ("--same-family-verdict", args.same_family_verdict))
                   if not value]
        if missing:
            raise SystemExit(f"sticky-receipt: --xf needs {', '.join(missing)}")
        status, message = record_xf(args.repo, args.issue, args.through, pr=args.pr,
                                    repo_dir=args.repo_dir, same_family=args.same_family_verdict)
    elif args.attach:
        if args.verdict or not args.comment_url:
            raise SystemExit("sticky-receipt: --attach takes --comment-url and no --verdict")
        status, message = record_attach(args.repo, args.issue, args.through, args.comment_url)
    else:
        if not args.verdict or not args.comment_url:
            raise SystemExit("sticky-receipt: record needs --verdict and --comment-url")
        path = record(args.repo, args.issue, args.verdict, args.through, args.comment_url)
        status, message = 0, (f"sticky-receipt: {args.verdict} recorded for {args.repo}#{args.issue} "
                              f"through issuecomment-{args.through}\n  {path}")
    print(message, file=sys.stderr if status else sys.stdout)
    raise SystemExit(status)


if __name__ == "__main__":
    main()
