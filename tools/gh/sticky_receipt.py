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
        return covering[-1].get("family") in XF_FAMILIES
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
    """AC2: the refusal text for a repeat fire names the cross-family step,
    with the tools named from this checkout's own root."""
    tools = Path(__file__).resolve().parents[1]
    sticky = (f"python3 {tools / 'lane' / 'build_cross_family_brief.py'} --sticky --repo {repo} "
              f"--issue {issue} --head <PR head> --through {newer} --repo-dir <checkout> --out <brief>")
    call = (f"CROSS_FAMILY_VERIFY_MODEL=$(python3 {tools / 'models' / 'resolve_model.py'} astra) "
            f"{tools / 'lane' / 'cross_family_call.sh'} --caller claude --families 2 --posture verify "
            f"--brief <brief> --cwd <checkout> --out <envelope> --issue {repo}#{issue}")
    return (f"{repo}#{issue}: two consecutive non-PASS rounds ({rounds_named}) fired sticky-wicket "
            "again on an issue that already holds a verdict, so this repeat is decided by Astra's "
            "binding cross-family verdict, never the same family (harmonic-forge#1736). Run the "
            f"sticky-wicket agent for its verdict, then build the brief:\n  {sticky}\nmake the call:\n"
            f"  {call}\npost Astra's verdict, then:\n  python3 {Path(__file__).resolve()} "
            f"record --repo {repo} --issue {issue} --through {newer} --pr <PR number> --repo-dir <checkout> "
            "--envelope <envelope> --brief <brief> --same-family-verdict <PATCH|REFORGE> "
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
    if is_repeat(read(repo, issue), through):
        # AC1/AC3: a repeat is recorded only from Astra's envelope or the
        # operator's ruling; a same-family record would also rewrite history.
        raise SystemExit(f"sticky-receipt: {repo}#{issue} already holds a sticky-wicket verdict through "
                         f"an earlier round, so issuecomment-{through} is a repeat fire: record it with "
                         "--envelope/--brief (Astra, harmonic-forge#1736), never a same-family --verdict")
    canonical = _verify_comment(repo, issue, comment_url, through, verdict)
    entry = {"verdict": verdict, "through": through, "comment_url": canonical,
             "recorded_at": _now(), "family": "claude"}
    return _write(repo, issue, with_invocation(read(repo, issue), repo, issue, entry))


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
    history = [e for e in history if e.get("comment_url") != entry["comment_url"]] + [entry]
    newest = history[-1]
    payload = {"repo": repo, "issue": issue, "verdict": newest["verdict"],
               "through": newest["through"], "comment_url": newest["comment_url"],
               "recorded_at": newest["recorded_at"], "invocations": history}
    if prior and isinstance(prior.get("refused"), list):
        payload["refused"] = prior["refused"]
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


def _comment_epoch(listed: list[dict], cid: int) -> float:
    for comment in listed:
        if int(comment.get("id") or 0) == cid:
            stamp = str(comment.get("created_at") or "")
            try:
                return datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=datetime.timezone.utc).timestamp()
            except ValueError:
                break
    raise SystemExit(f"sticky-receipt: issuecomment-{cid}'s time cannot be read")


def pr_head(repo: str, issue: int, pr: int) -> str:
    """AC3: the head an envelope must match is the issue's open PR branch head,
    read from the PR itself, never typed: the PR is open on ``repo`` and its
    title or body names the issue."""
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
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise SystemExit(f"sticky-receipt: PR #{pr} has no readable head SHA")
    return head


def _preclose_call_ids(repo: str, issue: int) -> set[str]:
    """Every cross-family call id the preclose ledger holds for this issue."""
    import preclose_check  # noqa: PLC0415
    import preclose_passes  # noqa: PLC0415
    prior = preclose_check.find_receipt(repo, issue) or {}
    ids = {str(e.get("cross_family_call_id")) for e in preclose_passes.history(prior)
           if e.get("cross_family_call_id")}
    check = prior.get("post_verdict_check") if isinstance(prior.get("post_verdict_check"), dict) else {}
    ids |= {str(check.get("call_id"))} if check.get("call_id") else set()
    ids |= {str(c) for c in (check.get("superseded_call_ids") or []) if c}
    return ids


def known_call_ids(receipt: dict | None, repo: str, issue: int) -> set[str]:
    ids = {str(e.get("call_id")) for e in invocations(receipt) if e.get("call_id")}
    ids |= {str(e.get("call_id")) for e in (receipt or {}).get("refused") or []
            if isinstance(e, dict) and e.get("call_id")}
    return ids | _preclose_call_ids(repo, issue)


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
    # Pass-1 finding: one binding verdict per round. Once Astra or the operator
    # has decided through this round, no later call may replace it.
    decided = [e for e in invocations(receipt) if e.get("family") in XF_FAMILIES
               and int(e.get("through") or 0) >= through]
    if decided:
        raise SystemExit(f"sticky-receipt: {repo}#{issue} already holds the {decided[-1].get('family')} "
                         f"verdict {decided[-1].get('verdict')} through issuecomment-"
                         f"{decided[-1].get('through')}; a repeat fire's binding verdict is recorded once")
    return listed, receipt


def _refuse_reused_url(receipt: dict | None, url: str) -> None:
    """Pass-1 finding: a repeat-fire verdict needs its own posted comment, so
    the history's comment_url dedup can never erase an earlier verdict."""
    if any(e.get("comment_url") == url for e in invocations(receipt)):
        raise SystemExit(f"sticky-receipt: {url} already records a verdict on this issue; "
                         "post the repeat fire's verdict as its own comment")


def record_xf(repo: str, issue: int, through: int, *, pr: int, repo_dir: str, envelope: str,
              brief: str, same_family: str, comment_url: str | None) -> tuple[int, str]:
    """AC3/AC4/AC6: record a repeat fire from Astra's envelope. Returns
    (exit status, message): 0 recorded, 2 a `refused` entry written."""
    _lane_path()
    import build_cross_family_brief as builder  # noqa: PLC0415
    import xf_envelope  # noqa: PLC0415
    listed, receipt = _repeat_round(repo, issue, through)
    head = pr_head(repo, issue, pr)
    given = Path(brief).read_bytes()
    try:
        rebuilt = builder.sticky_brief(repo, issue, head, through, repo_dir).encode("utf-8")
    except (ValueError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"sticky-receipt: the brief cannot be rebuilt: {exc}")
    if rebuilt != given:
        raise SystemExit(f"sticky-receipt: {brief} is not the brief build_cross_family_brief.py --sticky "
                         f"builds for {repo}#{issue} at {head[:12]} through issuecomment-{through}")
    models = str(Path(__file__).resolve().parent.parent / "models")
    if models not in sys.path:
        sys.path.insert(0, models)
    import resolve_model  # noqa: PLC0415
    try:
        astra = resolve_model.resolve("astra")
    except (KeyError, LookupError, OSError) as exc:
        raise SystemExit(f"sticky-receipt: the Astra model cannot be resolved: {exc}")
    item = xf_envelope.require_sticky_envelope(
        envelope, repo=repo, issue=issue, head_sha=head, after=_comment_epoch(listed, through),
        known_call_ids=known_call_ids(receipt, repo, issue), astra_model=astra,
        brief_sha256=xf_envelope.file_sha256(brief))
    call = str(item["binding"]["call_id"])
    word = (item.get("report") or {}).get("assumptions", [{}])[0].get("verdict") \
        if item.get("status") == "ok" else None
    verdict = XF_VERDICT.get(str(word or ""))
    if verdict is None:
        return record_refused(repo, issue, through, call, str(item.get("status")), str(word or ""))
    canonical = _verify_comment(repo, issue, str(comment_url), through, verdict)
    _refuse_reused_url(receipt, canonical)
    report = item.get("report") or {}
    entry = {"verdict": verdict, "through": through, "comment_url": canonical,
             "recorded_at": _now(), "family": "astra", "call_id": call,
             "envelope_sha256": xf_envelope.digest(envelope, "sticky-receipt"),
             "verify_model": astra, "same_family_verdict": same_family,
             "summary": str(report.get("summary") or ""),
             "findings": report.get("findings") if isinstance(report.get("findings"), list) else []}
    payload = with_invocation(receipt, repo, issue, entry)
    path = _write(repo, issue, payload)
    n = len(payload["invocations"])
    if same_family != verdict:
        emit_event(repo, issue, "sticky.disagreement", str(n),
                   {"invocation_n": n, "claude_verdict": same_family, "astra_verdict": verdict})
    return 0, (f"sticky-receipt: Astra's {verdict} recorded for {repo}#{issue} through "
               f"issuecomment-{through} (call {call}; same-family {same_family})\n  {path}")


def record_refused(repo: str, issue: int, through: int, call: str, status: str,
                   word: str) -> tuple[int, str]:
    """AC6: the call yielded no usable verdict. Writes a `refused` entry and
    never falls back to a same-family verdict; only the operator passes it."""
    receipt = read(repo, issue) or {"repo": repo, "issue": issue}
    refused = [e for e in receipt.get("refused") or [] if isinstance(e, dict)]
    refused.append({"through": through, "call_id": call, "status": status,
                    "verdict_word": word, "recorded_at": _now()})
    _write(repo, issue, {**receipt, "refused": refused})
    emit_event(repo, issue, "sticky.xf_refused", call,
               {"through": str(through), "call_id": call, "status": status, "verdict_word": word})
    key = f"#{issue}"
    return 2, (f"sticky-receipt: Astra's call {call} gave no usable verdict (status {status!r}, "
               f"assumption verdict {word or 'none'!r}); a refused entry is recorded for {repo}{key} "
               f"through issuecomment-{through}. It never falls back to the same family. The "
               "operator decides it: run `sticky_receipt.py record --operator-ruling --repo "
               f"{repo} --issue {issue} --through {through} --verdict <PATCH|REFORGE> --comment-url "
               "<posted ruling>`; the precheck gate refuses it with a refusal id, which only the "
               "operator's `FORCE <KEY> gate <refusal-id>` line releases (harmonic-forge#1736 AC6).")


def record_operator(repo: str, issue: int, through: int, verdict: str | None,
                    comment_url: str | None, *, dry_run: bool) -> tuple[int, str]:
    """AC6: the operator's ruling on a repeat fire whose call was refused.
    Precheck-gated: the real run proceeds only on the operator's FORCE gate
    grant for this exact call; no precheck form writes a receipt."""
    if not verdict or not comment_url:
        raise SystemExit("sticky-receipt: --operator-ruling needs --verdict and --comment-url")
    _listed, receipt = _repeat_round(repo, issue, through)
    refused = [e for e in (receipt or {}).get("refused") or []
               if isinstance(e, dict) and int(e.get("through") or 0) == through]
    if not refused:
        raise SystemExit(f"sticky-receipt: no refused cross-family call is recorded for {repo}#{issue} "
                         f"through issuecomment-{through}; the operator's ruling follows one (AC6)")
    canonical = _verify_comment(repo, issue, comment_url, through, verdict)
    _refuse_reused_url(receipt, canonical)
    if dry_run:
        return 0, (f"sticky-receipt: --operator-ruling preconditions hold for {repo}#{issue} through "
                   f"issuecomment-{through} ({len(refused)} refused call(s)); nothing written")
    import _preflight  # noqa: PLC0415
    refusal = _preflight.require(TOOL_PATH, sys.argv[1:])
    if refusal:
        raise SystemExit(f"sticky-receipt: {refusal}")
    entry = {"verdict": verdict, "through": through, "comment_url": canonical,
             "recorded_at": _now(), "family": "operator",
             "refused_call_ids": [str(e.get("call_id")) for e in refused]}
    path = _write(repo, issue, with_invocation(receipt, repo, issue, entry))
    return 0, (f"sticky-receipt: the operator's {verdict} recorded for {repo}#{issue} through "
               f"issuecomment-{through}\n  {path}")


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
                     help="The posted sticky-wicket report on the same issue.")
    xf = rec.add_argument_group("repeat fire (harmonic-forge#1736)")
    xf.add_argument("--envelope", help="Astra's cross_family_call.sh envelope (AC3).")
    xf.add_argument("--brief", help="The build_cross_family_brief.py --sticky brief it read.")
    xf.add_argument("--same-family-verdict", choices=VERDICTS,
                    help="The same-family agent's verdict for this repeat (AC4).")
    xf.add_argument("--pr", type=int, help="The issue's open PR, whose head the envelope must match.")
    xf.add_argument("--repo-dir", help="A checkout holding the PR head, to rebuild the brief.")
    xf.add_argument("--operator-ruling", action="store_true",
                    help="AC6: record the operator's ruling after a refused call; released only by "
                         "the operator's FORCE <KEY> gate <refusal-id> line.")
    xf.add_argument("--dry-run", action="store_true",
                    help="With --operator-ruling: check its preconditions and write nothing.")
    args = parser.parse_args()
    if args.operator_ruling:
        status, message = record_operator(args.repo, args.issue, args.through, args.verdict,
                                          args.comment_url, dry_run=args.dry_run)
    elif args.envelope or args.brief:
        if args.verdict:
            raise SystemExit("sticky-receipt: a repeat fire's verdict is read from the envelope, "
                             "never typed; drop --verdict")
        missing = [flag for flag, value in (("--envelope", args.envelope), ("--brief", args.brief),
                                            ("--pr", args.pr), ("--repo-dir", args.repo_dir),
                                            ("--same-family-verdict", args.same_family_verdict),
                                            ("--comment-url", args.comment_url)) if not value]
        if missing:
            raise SystemExit(f"sticky-receipt: a repeat-fire record needs {', '.join(missing)}")
        status, message = record_xf(args.repo, args.issue, args.through, pr=args.pr,
                                    repo_dir=args.repo_dir, envelope=args.envelope, brief=args.brief,
                                    same_family=args.same_family_verdict, comment_url=args.comment_url)
    else:
        if args.dry_run:
            raise SystemExit("sticky-receipt: --dry-run applies only with --operator-ruling")
        if not args.verdict or not args.comment_url:
            raise SystemExit("sticky-receipt: record needs --verdict and --comment-url")
        path = record(args.repo, args.issue, args.verdict, args.through, args.comment_url)
        status, message = 0, (f"sticky-receipt: {args.verdict} recorded for {args.repo}#{args.issue} "
                              f"through issuecomment-{args.through}\n  {path}")
    print(message, file=sys.stderr if status else sys.stdout)
    raise SystemExit(status)


if __name__ == "__main__":
    main()
