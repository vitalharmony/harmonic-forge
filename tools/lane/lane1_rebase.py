#!/usr/bin/env python3
"""Lane 1 rebases a Lane 2 branch itself (harmonic-forge#1018), conflicts
included (harmonic-forge#2303).

When one branch merges, every other open branch falls behind `origin/main`
and `l1_post.py` refuses its `ready-for-l3`:

    if run("git", "merge-base", "--is-ancestor", main_sha, sha).returncode:

(`tools/gh/l1_post.py`, `static_checks`). That check is kept. What this adds
is the cheap answer to it: a rebase no longer costs a `--kind rework` and a
Lane 2 round trip. Lane 1 resolves a conflict in the prep worktree; the branch
goes to Lane 2 only when it needs more than the conflicting files.

Usage: lane1_rebase.py [--check | --keep-conflict | --continue | --abort]
                       <repo-dir> <issue> <branch>

  --check          the read-only preflight a run needs first.
  --keep-conflict  a run that stops at a conflict and keeps it in the prep
                   worktree. Edit only the listed files there.
  --continue       checks the resolution, finishes the rebase, runs the repo's
                   full check (`gate_task`), then pushes. Another conflict
                   stops it again. Run it in the background (R-0376).
  --abort          drops the kept conflict and everything resolved in it.

Exit codes:
  0  `refs/heads/<branch>` (local) and `origin/<branch>` both end at the new
     SHA, printed as `new=<sha>`. Post `ready-for-l3` on it (R-0338).
     `conflict-resolved=<paths>` names the files resolved by hand,
     `carry-forward=no` a head no PASS carries onto (it needs a fresh AE), and
     `main-moved=<sha>` a main that moved meanwhile: run the tool again.
  1  any other failure (fetch, a lease mismatch, a busy stale prep worktree),
     a kept conflict in the way, or a `--continue` that was refused.
  2  the rebase conflicts outside the project's declared generated files and
     visual baselines (a `package.json` version line included), or
     regenerating those files failed: aborted, nothing pushed, conflicting
     paths (or the task output) listed. With `--keep-conflict` or `--continue`:
     kept at a conflict, or the check failed; nothing pushed.

A kept conflict is described by `lane1-rebase-<issue>-conflict.json` in the
git dir (phase `conflict`, `rebased` or `pushing`). While it exists every other
run stops with exit 1. No failed `--continue` drops it; only `--abort` does.

Declared generated files (harmonic-forge#1057): a conflict in a path the
target project lists under `[project.protocol] rebase_regenerate` takes
origin/main's side at every stop; after the rebase the tool runs
`rebase_provision_task` and each declared task once in the prep worktree,
commits only those paths ("regenerate <paths> after rebase onto origin/main
(lane1-rebase)") and prints `regenerated=<paths>`. A failed task, a change
outside the declared paths, or a delete/modify conflict on a declared path is
exit 2. Only files generated in full may be declared: taking main's side drops
the branch's hand edits. A re-run after a crash that followed a regeneration
or a rendered baseline exits 3 (fail-closed); recover by resetting the local
branch to `origin/<branch>`.

  3  the local branch cannot be moved (dirty impl worktree, missing ref, or
     local commits origin does not carry); both SHAs printed.
  4  a precondition failed (the newest lane marker is not one this tool
     admits, a Lane 3 gate is open on the old SHA, or the issue is
     `tooling-exception`). Admitted markers: `l2.done`, a Lane 3 PASS on the
     branch head, `l3.spec` (a Lane 3 spec, with or without Lane 1's AE and
     sweep after it, unless a gate report of any shape, edited or not, other
     than a granting Lane 3 PASS stands since the last granting `l2.done`,
     Lane 1 rework or PASS with no retest naming it), and `l1.retest` (an unedited
     Lane 3 non-PASS gate report followed by an intact, unedited Lane 1
     `retest` naming it, harmonic-forge#1694). Any other gate result exits 4;
     an edited one only a rework answers. A `discussion` is no transition
     unless it is a gate report (`watch_lane_posts.grants`/`may_be`).
  5  the pre-push hook refused the push. Never retried with `--no-verify`.
  6  CI-rendered visual baselines (harmonic-forge#1058, `_baseline_render`):
     pushed, baselines pending (push 1 ends in a `Render-Pending:
     undispatched` marker) -- any failure after push 1, or a
     `Render-Pending:` head on origin at entry (nothing done). Prints the
     pushed SHA, the run id if known and a manual-recovery recipe; a re-run
     does not resume. A rendered rebase prints `render-run=<id>` on exit 0.

Safe to re-run: a stale prep worktree is pruned at start and the prep
worktree is removed in a `finally`, unless a conflict is kept; if `origin/<branch>` already contains
`origin/main` (a crash after the push), it skips straight to the local-ref
step. That holds on the Lane 3 PASS path too (harmonic-forge#1034): before
the push a record `{issue, passed_sha, rebased_shas, resolved_shas}` is
written in the git dir, and the PASS (which names the pre-rebase SHA) is
accepted only when that record names it and `origin/<branch>` is exactly one of
its recorded SHAs; the local branch is left to the cherry check in the
local-ref step (operator ruling amending 6219927415). The record outlives the
run, so a second rebase of the same PASS works (harmonic-forge#2303); a new
PASS replaces it. `resolved_shas` holds the heads made with a hand-resolved
conflict and later rebases of them. The state is recorded, never inferred from
history (sticky-wicket reforge, F1034).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import _baseline_render as baseline_render

_HERE = Path(__file__).resolve().parent
_GH = _HERE.parent / "gh"
_BUSY = _HERE.parent / "worktree" / "check_worktree_busy.py"

sys.path.insert(0, str(_HERE.parent / "settings"))
import roots  # (harmonic-forge#1529)


def worktrees_root() -> Path:
    """`LANE1_REBASE_WORKTREES`, else `<projects root>/.worktrees`. Resolved at
    call time, never at import (`_carry_forward.py` imports this module). Unset
    is exit 4, "a precondition failed" -- never exit 2, which means conflicts."""
    configured = os.environ.get("LANE1_REBASE_WORKTREES") or roots.under_projects(".worktrees")
    if not configured:
        raise Exit(4, f"{roots.UNSET_TEXT} is unset; set it or LANE1_REBASE_WORKTREES")
    return Path(configured)


class Exit(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def git(cwd: str | Path, *args: str, check: bool = True,
        env: dict[str, str] | None = None,
        timeout: float | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", "-C", str(cwd), *args],
                          capture_output=True, text=True, env=env, timeout=timeout)
    if check and proc.returncode:
        raise Exit(1, f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc


def rev(cwd: str | Path, ref: str) -> str | None:
    proc = git(cwd, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    return proc.stdout.strip() or None


# ---------------------------------------------------------------- preconditions

def repo_slug(repo_dir: str) -> str:
    url = git(repo_dir, "remote", "get-url", "origin",
              timeout=baseline_render.CALL_TIMEOUT).stdout.strip()
    match = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/?$", url)
    if not match:
        raise Exit(1, f"cannot derive owner/repo from origin url {url!r}")
    return match.group(1)


def _watch():
    sys.path.insert(0, str(_GH))
    import lane_comment_grammar  # lazy: it imports _carry_forward
    return lane_comment_grammar


def _gate_ci():
    sys.path.insert(0, str(_GH))
    import gate_ci  # lazy, beside watch_lane_posts
    return gate_ci


def _thread():
    sys.path.insert(0, str(_GH))
    import issue_thread  # lazy: the network reader
    return issue_thread


def _protocol(repo_dir: str):
    """The target project's `[project.protocol]`; None when it is absent from
    projects.toml or the manifest cannot be read."""
    sys.path.insert(0, str(_HERE.parent / "onboard"))
    try:
        import manifest  # lazy: only a conflicting rebase needs it
        from manifest_protocol import normalize_repo
        url = git(repo_dir, "remote", "get-url", "origin").stdout.strip()
        project = manifest.by_repo().get(normalize_repo(url))
    except Exception:  # an unreadable manifest declares nothing
        return None
    return getattr(project, "protocol", None)


def regenerate_config(repo_dir: str) -> tuple[dict[str, str], str | None]:
    """harmonic-forge#1057: the target project's declared regenerable files
    (`path -> mise task [args]`) and its prep-worktree provision task. A repo
    absent from the manifest, or a project declaring nothing, yields
    `({}, None)`: today's behavior."""
    protocol = _protocol(repo_dir)
    if protocol is None or not protocol.rebase_regenerate:
        return {}, None
    return dict(protocol.rebase_regenerate), protocol.rebase_provision_task


def gate_task(repo_dir: str) -> str | None:
    """The mise task that is the target project's full check."""
    return getattr(_protocol(repo_dir), "gate_task", None) or None


def run_task(prep: Path, task: str,
             timeout: float | None = None) -> subprocess.CompletedProcess:
    """One declared mise task in the prep worktree (`task` may carry args)."""
    try:
        return subprocess.run(["mise", "run", *shlex.split(task)], cwd=str(prep),
                              capture_output=True, text=True, timeout=timeout)
    except (OSError, ValueError) as exc:
        # F1057 preclose: a task that cannot even launch is a failed task (exit 2).
        return subprocess.CompletedProcess(["mise", "run", task], 127, "", str(exc))


_NO_REPORT = object()  # harmonic-forge#1694: a retest that names no unruled report


def newest_lane_marker(repo_dir: str, issue: int, hidden: list | None = None,
                       newest_report: dict | None = None) -> str | None:
    """`lane.detail` of the issue's newest classified comment, e.g.
    `l2.done`, read with the belt's own classifier so the two cannot drift.
    A Lane 3 gate report (`_classify` == `('l3', 'gate-result')`: footer
    `kind=gate-result` + `posted-by=LANE3`) whose verdict is PASS is
    `l3.pass:<gated sha>` (harmonic-forge#1034), read with gate_ci's own
    `verdict_of`/`gated_sha`.

    harmonic-forge#1694 reforge (operator D146, sticky-wicket
    issuecomment-7368139134): the fold carries a second fact, `unruled` --
    every gate report no ruling has answered (epoch-1 sticky-wicket PATCH:
    a set, not one slot). It is read the way the belt's
    `watch_lane_posts.grants`/`may_be` rule says: a report joins it when
    `may_be` says it might be one (marker, heading or `## L3P`/`## L3F`
    token; any poster; edited or not) unless it grants as a PASS; the set is
    EMPTIED only by comments that `grants`: an `l2` completion, a Lane 1
    rework or an allowlisted PASS. A retest removes only the report it names,
    and only when that report itself `grants` (AC3). While the set is not
    empty the fold returns `l3.gate-result`,
    whatever came after (a Lane 3 spec, a legacy completion heading that does
    not grant), so every admitted marker implies no unruled report. A
    `discussion` is skipped only when it is not a possible gate report.

    `hidden`, when given, receives every unruled report, oldest first, when
    that is why the result is `l3.gate-result`, so the exit-4 message can
    name them. `newest_report`, when given, receives the id of the thread's newest
    possible gate report under `"id"` (post-verdict finding 2: only that one
    can be retested, `_retest.validate`'s newest-report check)."""
    watch = _watch()
    gate_ci = _gate_ci()
    comments = _thread().comments(repo_slug(repo_dir), issue)
    if comments is None:
        raise Exit(4, f"cannot read the comments of #{issue}")
    newest = None
    gated_from = None  # the SHA the newest PASS gated, once a carry-forward moved it
    # harmonic-forge#1694 (epoch-1 sticky-wicket PATCH, survivor U): EVERY
    # gate report no ruling has answered, oldest first, keyed by comment id.
    # One slot let a later report overwrite an un-retestable one.
    unruled: dict = {}
    for comment in comments:
        body = comment.get("body") or ""
        found = watch._classify(body)
        # harmonic-forge#1034 (reforge r2, operator ruling): a PASS is
        # recognized by ALLOWLIST only. harmonic-forge#1694 reforge (D146,
        # cluster PATCH issuecomment-7369233054): the allowlist is `grants` --
        # an own `kind=gate-result` footer, or D147's `kind=discussion` on a
        # gate report, `posted-by=LANE3`, GitHub showing it unedited. A PASS
        # that does not grant (edited, unreadable timestamps) falls through to
        # the `may_be` block below. A granting PASS clears the unruled report.
        if watch.grants(comment, "l3", "gate-result") and gate_ci.verdict_of(body) == "PASS":
            gated_from = None
            unruled.clear()
            newest = f"l3.pass:{gate_ci.gated_sha(body) or ''}"
            continue
        # harmonic-forge#1694 reforge: a block reads the permissive reader. Any
        # possible gate report that did not grant as a PASS above (a FAIL or
        # BLOCKED of any shape; an edited, footerless or non-Lane-3 PASS, which
        # #1034's allowlist never counted) is unruled until a granting comment
        # answers it.
        if watch.may_be(comment, "gate-result"):
            if newest_report is not None:
                newest_report["id"] = comment.get("id")
            gated_from = None
            newest = "l3.gate-result"
            unruled[comment.get("id") if comment.get("id") is not None else id(comment)] = comment
            continue
        if not found:
            continue
        lane, detail = found
        # A discussion that is not a possible gate report is no transition
        # for any lane -- the belt's `KIND_OWNER["discussion"]` is None.
        if detail == "discussion":
            continue
        # harmonic-forge#1036: a carry-forward after the PASS, from the
        # PASS's own gated SHA, moves the PASS onto the SHA it names, so a
        # second rebase of a carried branch is rebaseable. Its checks ran
        # in `l1_post.py`, and `_carry_forward.py check` re-runs them
        # before any merge. Only an unedited one counts (F1036 preclose
        # survivor 2): its body-sha256 marker present and intact.
        if found == ("l1", "carry-forward"):
            if (newest and newest.startswith("l3.pass:") and _carry_forward_intact(comment)):
                fields = _carry_forward_fields(body)
                if fields and (_same_sha(fields["from-sha"], newest.split(":", 1)[1])
                               or _same_sha(fields["from-sha"], gated_from)):
                    gated_from = gated_from or newest.split(":", 1)[1]
                    newest = f"l3.pass:{fields['sha']}"
            continue
        # harmonic-forge#1694 AC3: the operator's Retest ruling, recorded by
        # `l1_post.py --kind retest`, clears the unruled report only when the
        # retest grants (own marker, unedited) with an intact body-sha256 and
        # names that report, and the report itself grants as a gate report
        # (D108, D146, D147). It clears ONLY the report it names (amended
        # AC3); any other unruled report still exits 4. Any other retest
        # changes nothing.
        if found == ("l1", "retest"):
            named = next((key for key, report in unruled.items()
                          if _retest_names(body) == int(report.get("id", -1))), _NO_REPORT)
            if (named is not _NO_REPORT
                    and _carry_forward_intact(comment)
                    and watch.grants(comment, "l1", "retest")
                    and watch.grants(unruled[named], "l3", "gate-result")):
                newest = "l1.retest"
                del unruled[named]
            continue
        # A Lane 3 spec after an unruled report does not hide it (AC1): the
        # fold's return reads `unruled`, not the newest marker.
        # sticky-wicket PATCH (F1018 pass 2): Lane 1's own posts after the
        # L2D (ready-for-l3, AE, sweep, discussion) do not change the
        # branch's state -- an AE on the old SHA carries forward (R-0209,
        # R-0390). Only a Lane 1 rework sends the branch back to Lane 2.
        if lane == "l1" and detail != "rework":
            continue
        # preclose F1018-1: l2_post stamps `kind=completion`, and a legacy
        # heading classifies as `## L2D ...`; both are the belt's own
        # completion test, so the two cannot drift.
        # harmonic-forge#1694 reforge (cluster PATCH, survivor S): `l3.spec` is
        # an admitted marker, so it is set only by a spec that grants.
        if lane == "l3" and detail == "spec" and not watch.grants(comment, "l3", "spec"):
            continue
        completion = watch._is_l2_completion(lane, detail)
        if completion or (lane == "l2" and detail.lstrip("# ").startswith("L2D")):
            detail = "done"
        newest = f"{lane}.{detail}"
        # harmonic-forge#1694 reforge: only a granting Lane 1 rework or Lane 2
        # completion answers the unruled report.
        if ((newest == "l1.rework" and watch.grants(comment, "l1", "rework"))
                or (newest == "l2.done" and completion
                    and watch.grants(comment, "l2", found[1]))):
            unruled.clear()
    if unruled:
        if hidden is not None:
            hidden.extend(unruled.values())
        return "l3.gate-result"
    return newest


def _carry_forward_fields(body: str) -> dict[str, str] | None:
    sys.path.insert(0, str(_GH))
    import _carry_forward
    return _carry_forward.footer_fields(body)


def _retest_names(body: str) -> int | None:
    sys.path.insert(0, str(_GH))
    import _retest
    return _retest.footer_gate_result(body)


def _carry_forward_intact(comment: dict) -> bool:
    sys.path.insert(0, str(_GH))
    import _carry_forward
    body = comment.get("body") or ""
    return bool(_carry_forward._BODY_SHA_MARKER.search(body)) and \
        _carry_forward.clr.verify_body_sha256(comment)


def issue_labels(repo_dir: str, issue: int) -> set[str]:
    labels = _thread().labels(repo_slug(repo_dir), issue)
    if labels is None:
        raise Exit(4, f"cannot read the labels of #{issue}")
    return labels


def worktrees(repo_dir: str) -> list[dict[str, str]]:
    out = git(repo_dir, "worktree", "list", "--porcelain").stdout
    entries, entry = [], {}
    for line in out.splitlines():
        if not line.strip():
            if entry:
                entries.append(entry)
            entry = {}
            continue
        key, _, value = line.partition(" ")
        entry[key] = value
    if entry:
        entries.append(entry)
    return entries


def lane3_open_on(repo_dir: str, sha: str) -> list[str]:
    """Every worktree whose HEAD is `sha` and which carries `lane3-begin`'s
    `LANE3_ACTIVE` marker."""
    found = []
    for entry in worktrees(repo_dir):
        path = entry.get("worktree")
        if entry.get("HEAD") != sha or not path or not Path(path).is_dir():
            continue
        git_dir = git(path, "rev-parse", "--absolute-git-dir", check=False).stdout.strip()
        if git_dir and (Path(git_dir) / "LANE3_ACTIVE").exists():
            found.append(path)
    return found


def _same_sha(a: str | None, b: str | None) -> bool:
    sys.path.insert(0, str(_GH))
    import check_lane3_ready
    return check_lane3_ready.same_sha(a, b)


def receipt_path(repo_dir: str, issue: int) -> Path:
    common = git(repo_dir, "rev-parse", "--git-common-dir",
                 timeout=baseline_render.CALL_TIMEOUT).stdout.strip()
    base = Path(common) if Path(common).is_absolute() else Path(repo_dir) / common
    return base / f"lane1-rebase-{issue}.json"


def read_receipt(repo_dir: str, issue: int) -> dict | None:
    try:
        data = json.loads(receipt_path(repo_dir, issue).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _replace_json(path: Path, data: dict) -> None:
    """Whole or not at all: a kill mid-write leaves the old file."""
    part = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    part.write_text(json.dumps(data))
    os.replace(part, path)


def write_receipt(repo_dir: str, issue: int, passed: str, old: str, rebased: str,
                  resolved: bool = False) -> None:
    """Record `rebased` under the Lane 3 PASS Head-SHA `passed` (never guessed)
    before a push. The earlier SHAs carry forward only when the prior record
    names this same PASS and `old` is one of them; otherwise the record is
    fresh (sticky-wicket PATCH, F1034). A head made with a hand-resolved
    conflict (`resolved`), or by rebasing one, goes to `resolved_shas`."""
    prior = read_receipt(repo_dir, issue) or {}
    known = {"rebased_shas": [], "resolved_shas": []}
    if (prior.get("issue") == issue and _same_sha(passed, prior.get("passed_sha"))
            and old in _recorded(prior)):
        known = {key: list(prior.get(key, [])) for key in known}
    shas = known["resolved_shas" if resolved or old in known["resolved_shas"] else "rebased_shas"]
    if rebased not in shas:
        shas.append(rebased)
    _replace_json(receipt_path(repo_dir, issue), {"issue": issue, "passed_sha": passed, **known})


def _recorded(record: dict) -> list[str]:
    return record.get("rebased_shas", []) + record.get("resolved_shas", [])


def resolved_heads(repo_dir: str, issue: int) -> list[str]:
    """The heads no Lane 3 PASS carries onto (harmonic-forge#2303): made with a
    hand-resolved conflict, or by rebasing such a head."""
    record = read_receipt(repo_dir, issue) or {}
    return record.get("resolved_shas", []) if record.get("issue") == issue else []


def drop_receipt(repo_dir: str, issue: int) -> None:
    receipt_path(repo_dir, issue).unlink(missing_ok=True)


def _extend_resolved(repo_dir: str, issue: int, old: str, new: str) -> bool:
    """With no PASS to record under, a rebase of a hand-resolved head is still
    one. False when `old` is not such a head."""
    if old not in resolved_heads(repo_dir, issue):
        return False
    record = read_receipt(repo_dir, issue) or {}
    if new not in record["resolved_shas"]:
        record["resolved_shas"].append(new)
        _replace_json(receipt_path(repo_dir, issue), record)
    return True


def _record_push(repo_dir: str, issue: int, passed: str | None, old: str, new: str,
                 resolved: bool = False) -> None:
    """sticky-wicket reforge F1034: record the head before the push that
    publishes it, so a re-run never has to infer it from history."""
    if passed:
        write_receipt(repo_dir, issue, passed, old, new, resolved)
    else:
        _extend_resolved(repo_dir, issue, old, new)


def _settle_record(repo_dir: str, issue: int, passed: str | None, old: str, new: str) -> None:
    """After the local move: the record stays while it describes the current
    PASS, or a hand-resolved head that has none."""
    if passed:
        record = read_receipt(repo_dir, issue)
        keep = bool(record) and _same_sha(passed, record.get("passed_sha"))
    else:
        keep = _extend_resolved(repo_dir, issue, old, new)
    if not keep:
        drop_receipt(repo_dir, issue)


def _pass_covers(repo_dir: str, issue: int, old: str, passed: str) -> bool:
    """A PASS covers the branch when it names the head, or (operator ruling
    on #1034) when this tool rebased the head from it -- recorded, never
    inferred (sticky-wicket reforge): this tool's own record names this PASS
    and origin is exactly a SHA it lists. The local branch is not consulted
    (operator ruling amending 6219927415): unpushed local work is guarded by
    move_local_ref's cherry check. Fails closed (exit 4) otherwise."""
    if _same_sha(passed, old):
        return True
    receipt = read_receipt(repo_dir, issue)
    if not receipt or receipt.get("issue") != issue:
        return False
    return _same_sha(passed, receipt.get("passed_sha")) and old in _recorded(receipt)


#: harmonic-forge#1694 AC1/AC3: the markers admitted without a PASS (no
#: receipt is written for them). A Lane 3 spec, with or without Lane 1's AE and
#: sweep after it, and a non-PASS gate report the operator ruled Retest.
ADMITTED = ("l2.done", "l3.spec", "l1.retest")


def _every_exit(*steps) -> list:
    """Run each step; the results. Raise one Exit naming every step's refusal,
    with the first one's code (harmonic-forge#1452 AC3)."""
    results, exits = [], []
    for step in steps:
        try:
            results.append(step())
        except Exit as exc:
            exits.append(exc)
    if exits:
        raise Exit(exits[0].code, "; also: ".join(exc.message for exc in exits))
    return results


def check_preconditions(repo_dir: str, issue: int, branch: str, old: str | None) -> str | None:
    """Return the Lane 3 PASS Head-SHA, or None on an `ADMITTED` path. `old` is
    None only from `check`, which has then already refused on the unresolved
    branch: the two comparisons that read it are skipped."""
    # preclose F1018-2: the checks below read #issue, so the branch pushed
    # must be #issue's own (`feat|fix/<issue>-...`), never another issue's.
    if not re.match(rf"(?:feat|fix)/{issue}-", branch):
        raise Exit(4, f"{branch} is not #{issue}'s branch (expected feat/{issue}-... or fix/{issue}-...)")
    return _every_exit(lambda: _check_marker(repo_dir, issue, old),
                       lambda: _check_label(repo_dir, issue),
                       lambda: _check_open_gate(repo_dir, old))[0]


def _check_label(repo_dir: str, issue: int) -> None:
    if "tooling-exception" in issue_labels(repo_dir, issue):
        raise Exit(4, f"#{issue} is tooling-exception; Lane 2 branches only")


def _check_open_gate(repo_dir: str, old: str | None) -> None:
    if old is None:
        return
    gates = lane3_open_on(repo_dir, old)
    if gates:
        raise Exit(4, f"a Lane 3 gate is open on {old[:12]} in {', '.join(gates)}")


def _check_marker(repo_dir: str, issue: int, old: str | None) -> str | None:
    hidden: list = []
    newest_report: dict = {}
    marker = newest_lane_marker(repo_dir, issue, hidden, newest_report)
    passed = None
    if marker and marker.startswith("l3.pass:"):
        passed = marker.split(":", 1)[1]
        if old is not None and not _pass_covers(repo_dir, issue, old, passed):
            raise Exit(4, f"the Lane 3 PASS on #{issue} names {passed[:12] or 'no SHA'}, "
                          f"not the branch head {old[:12]}")
    elif marker not in ADMITTED and hidden:
        # Pitch-inspection item 2 (and the F1694 reforge): name the unruled
        # report and the ways out. A report that does not grant as a gate
        # report (edited, or a shape no tool writes) cannot be retested (AC3).
        report = hidden[0].get("id")
        others = [str(c.get("id")) for c in hidden[1:]]
        prefix = (f"newest lane marker on #{issue} is 'l3.gate-result': gate report {report} "
                  f"is a non-PASS (or edited) verdict no ruling has answered"
                  + (f" (also unanswered: {', '.join(others)})" if others else "") + ". ")
        # Post-verdict finding 2: offer a Retest only for the one report the
        # validator would accept, the issue's newest possible gate report.
        if not others and newest_report.get("id") == report \
                and _watch().grants(hidden[0], "l3", "gate-result"):
            raise Exit(4, prefix + f"Either record the operator's Retest ruling "
                                   f"(`l1_post.py --kind retest --gate-result {report}`) or send "
                                   f"the branch back to Lane 2 with a Lane 1 rework")
        why = ("only the issue's newest gate report can be retested"
               if _watch().grants(hidden[0], "l3", "gate-result")
               else "it does not read as an unedited Lane 3 gate report")
        raise Exit(4, prefix + f"It cannot be retested ({why}); only a Lane 1 rework or a later "
                               "Lane 2 completion answers it")
    elif marker not in ADMITTED:
        raise Exit(4, f"newest lane marker on #{issue} is {marker!r}, not one of "
                      f"{', '.join(repr(m) for m in ADMITTED)} or a Lane 3 PASS on the branch head")
    return passed


# ---------------------------------------------------------------- git steps

def fetch(repo_dir: str, branch: str) -> None:
    git(repo_dir, "fetch", "origin",
        "+refs/heads/main:refs/remotes/origin/main",
        f"+refs/heads/{branch}:refs/remotes/origin/{branch}")


def prep_path(repo_dir: str, issue: int, root: Path | None = None) -> Path:
    """The prep worktree under `root` (the run's own, read once in run()),
    else under `worktrees_root()` read now."""
    base = root if root is not None else worktrees_root()
    return base / f"{Path(repo_dir).resolve().name}-{issue}-prep"


def remove_prep(repo_dir: str, prep: Path, force: bool = False) -> None:
    # Not forced in the `finally`: an aborted rebase leaves a clean tree, so a
    # removal that fails there means the abort did not happen, and the left
    # prep worktree is the visible signal. The stale-prune at start forces.
    if prep.exists():
        git(repo_dir, "worktree", "remove", *(["--force"] if force else []),
            str(prep), check=False, timeout=baseline_render.CALL_TIMEOUT)
    git(repo_dir, "worktree", "prune", check=False,
        timeout=baseline_render.CALL_TIMEOUT)


def _refuse_busy(prep: Path) -> None:
    if prep.exists() and _BUSY.exists():
        busy = subprocess.run([sys.executable, str(_BUSY), str(prep)],
                              capture_output=True, text=True)
        # harmonic-forge#1531: 3 is "cannot tell" (no /proc); a forced, unlocked
        # removal must not proceed on it.
        if busy.returncode in (1, 3):
            what = "busy" if busy.returncode == 1 else "cannot tell whether busy (no /proc)"
            raise Exit(1, f"stale prep worktree {prep}: {what}:\n{busy.stdout}{busy.stderr}")


def prune_stale_prep(repo_dir: str, prep: Path) -> None:
    _refuse_busy(prep)
    remove_prep(repo_dir, prep, force=True)


def push(prep: Path, branch: str, old: str, timeout: float | None = None) -> None:
    proc = git(prep, "push", f"--force-with-lease={branch}:{old}", "origin",
               f"HEAD:refs/heads/{branch}", check=False, timeout=timeout)
    if proc.returncode == 0:
        return
    err = proc.stderr.strip()
    if "[rejected]" in err or "stale info" in err:
        raise Exit(1, f"push refused (lease: origin/{branch} is no longer {old[:12]}):\n{err}")
    hook = git(prep, "rev-parse", "--git-path", "hooks/pre-push", check=False,
               timeout=baseline_render.CALL_TIMEOUT).stdout.strip()
    hook_path = Path(hook) if Path(hook).is_absolute() else prep / hook
    if hook and os.access(hook_path, os.X_OK):
        raise Exit(5, f"pre-push hook refused the push (never --no-verify):\n{err}")
    raise Exit(1, f"push failed:\n{err}")


def _z(prep: Path, *args: str) -> list[str]:
    """The entries of a git listing run with `-z` in `args`, so no path is
    quoted or split at a space."""
    proc = subprocess.run(["git", "-C", str(prep), *args], capture_output=True)
    if proc.returncode:
        raise Exit(1, f"git {' '.join(args)} failed: {proc.stderr.decode(errors='replace').strip()}")
    return [os.fsdecode(entry) for entry in proc.stdout.split(b"\0") if entry]


def _unmerged(prep: Path) -> dict[str, dict[str, str]]:
    """Each conflicting path and its blobs by stage: 1 the base, 2 origin/main's
    side, 3 the branch's. A side that deleted the path has none."""
    found: dict[str, dict[str, str]] = {}
    for entry in _z(prep, "ls-files", "-u", "-z"):
        head, path = entry.split("\t", 1)
        _mode, blob, stage = head.split(" ")
        found.setdefault(path, {})[stage] = blob
    return found


def _dirty(prep: Path) -> list[str]:
    """`git status` lines, untracked files included; renames as two paths."""
    return _z(prep, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")


def _show_raw(prep: Path, spec: str) -> bytes | None:
    """`git show` as raw bytes: text mode would translate CRLF (F1035)."""
    proc = subprocess.run(["git", "-C", str(prep), "show", spec], capture_output=True)
    return None if proc.returncode else proc.stdout


def _take_upstream(prep: Path, paths: list[str]) -> None:
    """harmonic-forge#1057: resolve each declared generated path to stage :2
    (origin/main plus the commits already replayed); regenerated after."""
    for path in paths:
        # Either side missing is a delete/modify conflict (F1057 preclose: a
        # branch-side delete must not be silently undone by main's copy).
        if _show_raw(prep, f":2:{path}") is None or _show_raw(prep, f":3:{path}") is None:
            raise Exit(2, f"{path}: declared generated file was deleted on one side "
                          "(delete/modify conflict); not regenerated")
        git(prep, "checkout", "--ours", "--", path)
        git(prep, "add", "--", path)


def _regenerate(prep: Path, declared: dict[str, str], provision: str | None,
                paths: list[str]) -> None:
    """Run the provision task, then each declared task once, and commit only the
    declared paths. Any failure resets the prep worktree and exits 2, so nothing
    is pushed and the `finally` removal finds a clean tree."""
    def fail(message: str) -> None:
        git(prep, "reset", "--hard", check=False)
        # A task may create untracked files reset leaves behind, and they would
        # block the prep worktree's removal (found by test r4).
        git(prep, "clean", "-fdq", check=False)
        raise Exit(2, message)

    # One run per task; every declared path whose task ran may change, not only
    # the conflicted ones (harmonic-forge#1950 reforge pass 2 #4).
    ran = list(dict.fromkeys(declared[p] for p in paths))
    allowed = sorted(p for p, task in declared.items() if task in ran)
    for task in ([provision] if provision else []) + ran:
        proc = run_task(prep, task)
        if proc.returncode:
            fail(f"regeneration task `mise run {task}` failed (exit {proc.returncode}); "
                 f"nothing pushed:\n{(proc.stdout + proc.stderr).strip()[-2000:]}")
    # A path the task deleted is staged as a deletion when it was tracked; only
    # a declared path that never existed is left out (post-verdict read).
    tracked = set(_z(prep, "ls-files", "-z", "--", *allowed))
    git(prep, "add", "--", *[p for p in allowed if (prep / p).exists() or p in tracked])
    stray = [line for line in _dirty(prep) if line[3:] not in allowed]
    if stray:
        fail("regeneration left changes outside the declared paths; nothing pushed:\n"
             + "\n".join(f"  {line}" for line in stray))
    if git(prep, "diff", "--cached", "--quiet", check=False).returncode:
        committed = git(prep, "commit", "-q", "--no-verify", "-m",
                        f"regenerate {', '.join(paths)} after rebase onto origin/main (lane1-rebase)",
                        check=False)
        if committed.returncode:
            # F1057 pass 2: a failed commit takes the same reset-and-exit-2 path.
            fail(f"the regeneration commit failed (exit {committed.returncode}); nothing pushed:\n"
                 f"{(committed.stdout + committed.stderr).strip()[-2000:]}")


def _command(flag: str, repo_dir: str, issue: int, branch: str) -> str:
    return shlex.join(["python3", str(Path(__file__).resolve()), flag, repo_dir, str(issue), branch])


#: A recorded resolution from an earlier conflict must never be applied unseen.
_REBASE = ("-c", "rerere.enabled=false", "rebase")


def _continue(prep: Path) -> subprocess.CompletedProcess:
    return git(prep, *_REBASE, "--continue", check=False, env={**os.environ, "GIT_EDITOR": "true"})


def _replay(prep: Path, proc: subprocess.CompletedProcess, branch: str, declared: dict[str, str],
            glob: str | None, taken: dict, keep: bool) -> list[str]:
    """Drive the rebase `proc` started to its end, taking origin/main's side of
    the declared generated files and baselines and noting them in `taken`.
    Returns [] once it is complete, or, with `keep`, the paths of the stop that
    need a hand; without it that stop is exit 2.

    Never `git rebase --skip`: a resolution that empties a commit is dropped by
    --continue itself, so a failed --continue is the next commit's conflict,
    re-read here."""
    while proc.returncode:
        paths = _unmerged(prep)
        # No path at all stops too: a failed rebase is never continued blind.
        if not paths:
            raise Exit(2, f"rebase of {branch} onto origin/main conflicts:\n  (none reported)\n"
                          f"{proc.stderr.strip()}")
        generated = [p for p in paths if p in declared]
        if keep:  # a declared file deleted on one side is decided by hand
            generated = [p for p in generated if {"2", "3"} <= paths[p].keys()]
        pngs = [p for p in paths if p not in declared and baseline_render.is_baseline(p, glob)]
        rest = [p for p in paths if p not in generated and p not in pngs]
        if rest and not keep:
            listed = "\n".join(f"  {p}" for p in paths)
            raise Exit(2, f"rebase of {branch} onto origin/main conflicts:\n{listed}")
        _take_upstream(prep, generated)
        baseline_render.take_baselines(sys.modules[__name__], prep, pngs)
        taken["rebaselined"] = taken["rebaselined"] or bool(pngs)
        taken["generated"] += [p for p in generated if p not in taken["generated"]]
        if rest:
            return rest
        proc = _continue(prep)
    return []


def _mark_pending(prep: Path, rendered: str) -> str:
    """harmonic-forge#1058 preclose 1: push 1 itself ends in an empty
    `Render-Pending: undispatched` marker, so origin's head is marked (F1066's
    readers refuse it, a re-run exits 6) from the first push."""
    git(prep, "commit", "-q", "--no-verify", "--allow-empty", "-m",
        f"visual baselines pending render for {rendered} (lane1-rebase)\n\n"
        f"{_gate_ci().RENDER_PENDING}: undispatched")
    return rev(prep, "HEAD")


def rebase_and_push(repo_dir: str, issue: int, branch: str, old: str,
                    passed: str | None = None, root: Path | None = None,
                    keep: bool = False) -> tuple[str, list[str], str | None]:
    prep = prep_path(repo_dir, issue, root)
    prune_stale_prep(repo_dir, prep)
    prep.parent.mkdir(parents=True, exist_ok=True)
    main = rev(repo_dir, "refs/remotes/origin/main")
    # A branch that shares no history with main stops here (exit 1), before any work.
    git(repo_dir, "merge-base", main, old)
    declared, provision = regenerate_config(repo_dir)
    baselines = baseline_render.config(sys.modules[__name__], repo_dir)
    glob = baselines["glob"] if baselines else None
    git(repo_dir, "worktree", "add", "--detach", str(prep), old)
    taken = {"generated": [], "rebaselined": False}
    kept: Exit | None = None
    failure: BaseException | None = None
    try:
        try:
            proc = git(prep, *_REBASE, main, check=False)
            stop = _replay(prep, proc, branch, declared, glob, taken, keep)
            if stop:
                kept = _keep_stop(repo_dir, issue, prep, stop, {
                    "branch": branch, "old": old, "main": main, "passed": passed,
                    "resolved": [], **taken})
        except BaseException as exc:
            if isinstance(exc, Exit) and exc.code == 2 and _unmerged(prep):
                exc.message += ("\nTo resolve it here, run:\n  "
                                + _command("--keep-conflict", repo_dir, issue, branch))
            git(prep, "rebase", "--abort", check=False)
            raise
        if kept:
            raise kept
        regenerated, rebaselined = taken["generated"], taken["rebaselined"]
        if regenerated:
            _regenerate(prep, declared, provision, sorted(regenerated))
        # Order (F1057 pitch): regenerate and commit, then read `new`, then the
        # record, then push, so a crash record never names an unpushed SHA.
        rendered = rev(prep, "HEAD")
        new = _mark_pending(prep, rendered) if rebaselined else rendered
        _record_push(repo_dir, issue, passed, old, new)
        render_run = None
        if rebaselined:  # harmonic-forge#1058: from push 1 on, one handler (exit 6)
            new, render_run = baseline_render.render(
                sys.modules[__name__], repo_dir, issue, branch, prep, baselines,
                rendered, new, passed, old)
        else:
            push(prep, branch, old)
        return new, sorted(regenerated), render_run
    except BaseException as exc:
        failure = exc
        raise
    finally:
        try:
            if not kept:
                remove_prep(repo_dir, prep)
        except BaseException as cleanup:  # never replaces a failure
            if failure is None:
                raise
            note = f"(prep removal failed: {type(cleanup).__name__}: {cleanup})"
            if isinstance(failure, Exit):
                failure.message += f"\n{note}"
            else:
                print(note, file=sys.stderr)


def _refuse_local_merges(repo_dir: str, branch: str, target: str) -> None:
    # Operator ruling F1034 (option A): `git cherry` skips merge commits, so
    # a local merge carrying unique edits would pass the cherry check and be
    # reset away. Refuse any local merge commit origin lacks.
    merges = git(repo_dir, "rev-list", "--merges",
                 f"refs/remotes/origin/{branch}..refs/heads/{branch}").stdout.split()
    if merges:
        raise Exit(3, f"local {branch} carries merge commit(s) origin lacks: "
                      f"{', '.join(m[:12] for m in merges)}; origin is at {target}. "
                      "The operator finishes the local move by hand.")


def _clean_holder(repo_dir: str, branch: str, local: str, target: str) -> str | None:
    """The worktree that has `branch` checked out, refused while it is dirty."""
    holder = next((e["worktree"] for e in worktrees(repo_dir)
                   if e.get("branch") == f"refs/heads/{branch}"), None)
    if holder and git(holder, "status", "--porcelain").stdout.strip():
        raise Exit(3, f"local {branch} is at {local}; origin is at {target} "
                      f"(impl worktree {holder} is dirty)")
    return holder


def check_local_move(repo_dir: str, branch: str, old: str) -> None:
    """Read-only, before a push: whether the local branch could follow it. A
    hand-resolved head is never patch-equivalent, so local must be at `old`."""
    local = rev(repo_dir, f"refs/heads/{branch}")
    if local is None:
        raise Exit(3, f"local {branch} does not exist; origin is at {old}; nothing pushed")
    _refuse_local_merges(repo_dir, branch, old)
    if local != old:
        raise Exit(3, f"local {branch} is at {local}; origin is at {old}; nothing pushed")
    _clean_holder(repo_dir, branch, local, old)


def move_local_ref(repo_dir: str, branch: str, new: str,
                   rebased_from: str | None = None) -> None:
    local = rev(repo_dir, f"refs/heads/{branch}")
    if local == new:
        return
    if local is None:
        raise Exit(3, f"local {branch} does not exist; origin is at {new}")
    _refuse_local_merges(repo_dir, branch, new)
    # Every local commit origin lacks must be patch-equivalent to one in
    # `new`; otherwise moving the ref would drop unpushed Lane 2 work.
    # A regeneration or a rendered baseline makes the rebased branch
    # non-equivalent, and so does a conflict resolved by hand. `rebased_from`
    # is the pre-rebase origin SHA, passed only when this run did one of those
    # and pushed `new`; a local branch exactly at it carries nothing origin
    # lacked. It is in-process, or read from a kept conflict's state file: a
    # crash re-run of a plain run exits 3 (sticky-wicket PATCH F1035, R-0381).
    if rebased_from and local == rebased_from:
        cherry = []
    else:
        cherry = git(repo_dir, "cherry", new, local).stdout.splitlines()
    if any(line.startswith("+") for line in cherry):
        raise Exit(3, f"local {branch} is at {local}; origin is at {new} "
                      "(local carries commits origin does not)")
    holder = _clean_holder(repo_dir, branch, local, new)
    if holder:
        git(holder, "reset", "--keep", new)
    else:
        git(repo_dir, "update-ref", f"refs/heads/{branch}", new, local)
    if rev(repo_dir, f"refs/heads/{branch}") != new:
        raise Exit(3, f"local {branch} is at {rev(repo_dir, f'refs/heads/{branch}')}; "
                      f"origin is at {new}")


# ---------------------------------------------------------------- a kept conflict (harmonic-forge#2303)

def state_path(repo_dir: str, issue: int) -> Path:
    return receipt_path(repo_dir, issue).with_name(f"lane1-rebase-{issue}-conflict.json")


def _finish_or_drop(repo_dir: str, issue: int, branch: str) -> str:
    return (f"Finish it, in the background (R-0376: it runs the full check):\n"
            f"  {_command('--continue', repo_dir, issue, branch)}\n"
            f"or drop it and every resolution in it:\n"
            f"  {_command('--abort', repo_dir, issue, branch)}")


def refuse_kept(repo_dir: str, issue: int, branch: str) -> None:
    """A run would force-remove the prep worktree that holds the resolution."""
    if state_path(repo_dir, issue).exists():
        raise Exit(1, f"a conflict is kept for #{issue}; nothing done. "
                      + _finish_or_drop(repo_dir, issue, branch))


def _outside(prep: Path, stop) -> dict:
    """What the prep worktree holds outside the stop's paths."""
    return {"index": [e for e in _z(prep, "ls-files", "-s", "-z") if e.split("\t", 1)[1] not in stop],
            "untracked": [p for p in _z(prep, "ls-files", "--others", "--exclude-standard", "-z")
                          if p not in stop]}


def _marker_lines(prep: Path, path: str, blobs: list[str]) -> list[int]:
    """The lines of `path` git reports as a leftover conflict marker, without
    those that are one side's own text (`blobs`)."""
    done = subprocess.run(["git", "-C", str(prep), "--literal-pathspecs", "diff", "--no-color",
                           "--no-ext-diff", "--check", "HEAD", "--", path], capture_output=True)
    found = [int(n) for n in re.findall(rb"^(?!\+).*:(\d+): leftover conflict marker$",
                                        done.stdout, re.M)]
    if not found:
        return []
    own = {line.rstrip(b"\r") for blob in blobs for line in (_show_raw(prep, blob) or b"").split(b"\n")}
    lines = (prep / path).read_bytes().split(b"\n")
    return [n for n in found if lines[n - 1].rstrip(b"\r") not in own]


def _keep_stop(repo_dir: str, issue: int, prep: Path, stop: list[str], state: dict) -> Exit:
    """Record this stop and return the exit 2 that reports it."""
    stages = _unmerged(prep)
    paths = {}
    for path in stop:
        blobs = [stages[path].get(side) for side in ("2", "3")]
        paths[path] = {"blobs": blobs,
                       "marked": bool(_marker_lines(prep, path, [b for b in blobs if b]))}
    _replace_json(state_path(repo_dir, issue), {
        **state, "phase": "conflict", "stop": paths, "head": rev(prep, "HEAD"), **_outside(prep, stop)})
    listed = "\n".join(f"  {p}" + ("" if at["marked"] else f"  ({_decide(p)})")
                       for p, at in paths.items())
    return Exit(2, f"rebase of {state['branch']} onto origin/main conflicts, kept in {prep}:\n{listed}\n"
                   "Resolve only these files there. "
                   + _finish_or_drop(repo_dir, issue, state["branch"]))


def _decide(path: str) -> str:
    name = shlex.quote(path)
    return f"deleted on one side, or binary: decide with `git add {name}` or `git rm {name}`"


def _rebasing(prep: Path) -> bool:
    return any(Path(prep, git(prep, "rev-parse", "--git-path", name).stdout.strip()).exists()
               for name in ("rebase-merge", "rebase-apply"))


def _require_stop(prep: Path, state: dict) -> None:
    """The prep worktree is still at the recorded stop and only its paths changed."""
    head = rev(prep, "HEAD") if prep.is_dir() else None
    if head is None or not _rebasing(prep) or head != state["head"]:
        raise Exit(1, f"the kept rebase is gone: {prep} is at {head or 'nothing (missing)'}, "
                      f"not stopped at {state['head']}")
    stop, now = state["stop"], _outside(prep, state["stop"])
    before = {e.split("\t", 1)[1]: e for e in state["index"]}
    after = {e.split("\t", 1)[1]: e for e in now["index"]}
    changed = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
    changed |= {p for p in _z(prep, "diff", "--name-only", "-z") if p not in stop}
    changed |= set(state["untracked"]) ^ set(now["untracked"])
    if changed:
        listed = "\n".join(f"  {p}" for p in sorted(changed))
        raise Exit(1, f"files outside this conflict changed in {prep}:\n{listed}\n"
                      "Undo them. A resolution that needs them is Lane 2's (a rebase rework)")


def _stage_resolution(prep: Path, stop: dict) -> None:
    unmerged = _unmerged(prep)
    problems = []
    for path, at in stop.items():
        if path in unmerged and not at["marked"]:
            problems.append(f"  {path}: {_decide(path)}")
            continue
        lines = _marker_lines(prep, path, [b for b in at["blobs"] if b])
        if lines:
            problems.append(f"  {path}: conflict marker on line {', '.join(map(str, lines))}")
    if problems:
        raise Exit(1, "not resolved yet:\n" + "\n".join(problems))
    indexed = _z(prep, "--literal-pathspecs", "ls-files", "-z", "--", *stop)
    present = [p for p in stop if p in indexed or os.path.lexists(prep / p)]
    if present:
        git(prep, "--literal-pathspecs", "add", "-A", "--", *present)


def _continue_rebase(repo_dir: str, issue: int, prep: Path, state: dict) -> None:
    """From phase `conflict` to `rebased`, or to the next stop (exit 2)."""
    _require_stop(prep, state)
    _stage_resolution(prep, state["stop"])
    declared, _provision = regenerate_config(repo_dir)
    baselines = baseline_render.config(sys.modules[__name__], repo_dir)
    try:
        stop = _replay(prep, _continue(prep), state["branch"], declared,
                       baselines["glob"] if baselines else None, state, keep=True)
    except Exit as exc:
        raise Exit(1, exc.message) from exc
    state["resolved"] = sorted({*state["resolved"], *state["stop"]})
    if stop:
        raise _keep_stop(repo_dir, issue, prep, stop, state)
    for key in ("stop", "index", "untracked"):
        del state[key]
    # Written before the regeneration, so a failed task can be run again.
    state.update(phase="rebased", head=rev(prep, "HEAD"), regenerate=True)
    _replace_json(state_path(repo_dir, issue), state)


def _require_rebased(prep: Path, head: str) -> None:
    at = rev(prep, "HEAD") if prep.is_dir() else None
    if at is None or at != head or _rebasing(prep):
        raise Exit(1, f"{prep} is at {at or 'nothing (missing)'}, not at the finished rebase {head}")
    dirty = _dirty(prep)
    if dirty:
        raise Exit(1, f"{prep} is not clean; undo these changes:\n"
                      + "\n".join(f"  {line}" for line in dirty))


def _regenerate_all(repo_dir: str, issue: int, prep: Path, state: dict) -> None:
    """After a hand resolution every declared generated file is rebuilt, not
    only those that conflicted: its source may be a file resolved by hand
    (operator ruling, harmonic-forge#2303)."""
    _require_rebased(prep, state["head"])
    declared, provision = regenerate_config(repo_dir)
    if declared:
        _regenerate(prep, declared, provision, sorted(declared))
        state["generated"] = sorted(declared)
    state.update(head=rev(prep, "HEAD"), regenerate=False)
    _replace_json(state_path(repo_dir, issue), state)


def _still_allowed(repo_dir: str, issue: int, branch: str, old: str) -> str | None:
    """`check_preconditions` again, as the exit 1 that keeps the conflict."""
    try:
        return check_preconditions(repo_dir, issue, branch, old)
    except Exit as exc:
        raise Exit(1, f"{exc.message}; nothing pushed") from exc


def _origin_head(repo_dir: str, branch: str, prep: Path, *expected: str) -> str:
    fetch(repo_dir, branch)
    origin = rev(repo_dir, f"refs/remotes/origin/{branch}")
    if origin not in expected:
        raise Exit(1, f"origin/{branch} moved to {origin}, not {' or '.join(expected)}; nothing pushed. "
                      f"Copy the resolution out of {prep} by hand, then --abort")
    return origin


def _run_gate(repo_dir: str, prep: Path) -> None:
    task = gate_task(repo_dir)
    if not task:
        raise Exit(1, "projects.toml names no gate_task for this repo; nothing pushed")
    proc = run_task(prep, task)
    if proc.returncode:
        raise Exit(2, f"the check `mise run {task}` failed in {prep} (exit {proc.returncode}); nothing "
                      f"pushed:\n{(proc.stdout + proc.stderr).strip()[-4000:]}\n"
                      "Run --continue again once its cause is fixed. A wrong resolution starts over "
                      "with --abort")


def _push_kept(repo_dir: str, issue: int, branch: str, prep: Path, state: dict,
               passed: str | None) -> str | None:
    """Push the recorded head; the render run id when baselines were taken."""
    old, new = state["old"], state["new"]
    _require_rebased(prep, new)
    _record_push(repo_dir, issue, passed, old, new, resolved=True)
    if not state["rebaselined"]:
        push(prep, branch, old)
        return None
    with _exit_6_drops(repo_dir, issue, prep):
        final, render_run = baseline_render.render(
            sys.modules[__name__], repo_dir, issue, branch, prep,
            baseline_render.config(sys.modules[__name__], repo_dir), state["head"], new, passed, old)
    state["new"] = final
    _replace_json(state_path(repo_dir, issue), state)
    return render_run


@contextlib.contextmanager
def _exit_6_drops(repo_dir: str, issue: int, prep: Path):
    """Exit 6 means already pushed: there is nothing left to continue."""
    try:
        yield
    except Exit as exc:
        if exc.code == 6:
            _drop_kept(repo_dir, issue, prep)
        raise


def _drop_kept(repo_dir: str, issue: int, prep: Path) -> None:
    """The state file goes last: until then the conflict is still kept."""
    remove_prep(repo_dir, prep, force=True)
    if prep.exists():
        raise Exit(1, f"cannot remove {prep}; the kept conflict stays recorded")
    state_path(repo_dir, issue).unlink(missing_ok=True)


def continue_kept(repo_dir: str, issue: int, branch: str) -> tuple[dict, str | None]:
    """`--continue`: the final state and the render run id. No failure here
    aborts the rebase or removes the prep worktree."""
    with _issue_lock(repo_dir, issue) as root:
        prep = prep_path(repo_dir, issue, root)
        state = _read_state(repo_dir, issue, branch)
        if state is None:
            raise Exit(1, f"no conflict is kept for #{issue}; nothing to continue")
        old, render_run = state["old"], None
        pushed = [state["new"]] if state["phase"] == "pushing" else []
        passed = state["passed"]
        if _origin_head(repo_dir, branch, prep, old, *pushed) == old:
            passed = _still_allowed(repo_dir, issue, branch, old)
            if state["phase"] == "conflict":
                _continue_rebase(repo_dir, issue, prep, state)
            if state["phase"] == "rebased":
                if state["regenerate"]:
                    _regenerate_all(repo_dir, issue, prep, state)
                _require_rebased(prep, state["head"])
                check_local_move(repo_dir, branch, old)
                _run_gate(repo_dir, prep)
                # The check takes minutes: everything it could have outlived is read again.
                _require_rebased(prep, state["head"])
                _origin_head(repo_dir, branch, prep, old)
                passed = _still_allowed(repo_dir, issue, branch, old)
            check_local_move(repo_dir, branch, old)
            if state["phase"] == "rebased":
                new = _mark_pending(prep, state["head"]) if state["rebaselined"] else state["head"]
                state.update(phase="pushing", new=new, passed=passed)
                _replace_json(state_path(repo_dir, issue), state)
            render_run = _push_kept(repo_dir, issue, branch, prep, state, passed)
        else:  # a run killed while its baselines rendered left origin at a marker
            with _exit_6_drops(repo_dir, issue, prep):
                baseline_render.refuse_marked_head(sys.modules[__name__], repo_dir, branch, state["new"])
        move_local_ref(repo_dir, branch, state["new"], rebased_from=old)
        _settle_record(repo_dir, issue, passed, old, state["new"])
        _drop_kept(repo_dir, issue, prep)
        return state, render_run


def abort_kept(repo_dir: str, issue: int, branch: str) -> str:
    """`--abort`: the line that says what was dropped."""
    with _issue_lock(repo_dir, issue) as root:
        if not state_path(repo_dir, issue).exists():
            return f"no conflict is kept for #{issue}; nothing to abort"
        prep = prep_path(repo_dir, issue, root)
        try:
            state = _read_state(repo_dir, issue, branch) or {}
        except _Unreadable:  # nothing in it can be continued
            state = {}
        if state.get("phase") == "pushing":
            origin = remote_sha(repo_dir, f"refs/heads/{branch}")
            if origin is None:
                raise Exit(1, f"cannot read origin/{branch}, so cannot tell whether it was pushed")
            if origin == state["new"]:
                raise Exit(1, f"already pushed at `{origin}`; run --continue:\n  "
                              + _command("--continue", repo_dir, issue, branch))
        _refuse_busy(prep)
        if prep.is_dir():
            git(prep, "rebase", "--abort", check=False)
        _drop_kept(repo_dir, issue, prep)
        return f"dropped the kept conflict for #{issue}"


class _Unreadable(Exit):
    pass


def _read_state(repo_dir: str, issue: int, branch: str) -> dict | None:
    path = state_path(repo_dir, issue)
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text())
        kept = state["branch"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise _Unreadable(1, f"{path} is unreadable ({exc}); only --abort can clear it") from exc
    if kept != branch:
        raise Exit(1, f"the conflict kept for #{issue} is on {kept}, not {branch}")
    return state


@contextlib.contextmanager
def _issue_lock(repo_dir: str, issue: int):
    """Hold the per-issue lock; yields the run's worktrees root."""
    # preclose F1018-3: one run per issue at a time. The stale-prep busy check
    # ignores same-lane processes, so a concurrent Lane 1 run would look stale.
    # harmonic-forge#1529: the worktrees root is read ONCE per run, so the lock
    # and the prep it guards are always siblings even if instance.toml changes
    # mid-run (a second read could put the prep where another run's lock is not).
    root = worktrees_root()
    lock_path = prep_path(repo_dir, issue, root).with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Exit(1, f"another lane1-rebase run holds {lock_path}; nothing done") from None
        yield root


def run(repo_dir: str, issue: int, branch: str,
        checked: str | None = None, checked_main: str | None = None,
        keep: bool = False) -> tuple[str, list[str], str | None]:
    with _issue_lock(repo_dir, issue) as root:
        return _run_locked(repo_dir, issue, branch, checked, checked_main, root=root, keep=keep)


def _run_locked(repo_dir: str, issue: int, branch: str,
                checked: str | None = None,
                checked_main: str | None = None,
                root: Path | None = None,
                keep: bool = False) -> tuple[str, list[str], str | None]:
    refuse_kept(repo_dir, issue, branch)
    fetch(repo_dir, branch)
    old = rev(repo_dir, f"refs/remotes/origin/{branch}")
    main = rev(repo_dir, "refs/remotes/origin/main")
    if not old or not main:
        raise Exit(1, f"origin/{branch} or origin/main did not resolve after fetch")
    # pass 1 survivor 4: the run acts only on the head --check saw.
    if checked and old != checked:
        raise Exit(4, f"origin/{branch} moved to {old[:12]} since --check saw {checked[:12]}; "
                      "run --check again")
    # pass 2 survivor 1: nor onto a main --check did not see.
    if checked_main and main != checked_main:
        raise Exit(4, f"origin/main moved to {main[:12]} since --check saw {checked_main[:12]}; "
                      "run --check again")
    # harmonic-forge#1058: a marked head is exit 6 before any work.
    baseline_render.refuse_marked_head(sys.modules[__name__], repo_dir, branch, old)
    passed = check_preconditions(repo_dir, issue, branch, old)
    if git(repo_dir, "merge-base", "--is-ancestor", main, old, check=False).returncode == 0:
        new, regenerated, render_run = old, [], None  # already on current main (incl. a crash re-run)
    else:
        new, regenerated, render_run = rebase_and_push(
            repo_dir, issue, branch, old, passed, root=root, keep=keep)
    # A regeneration commit (harmonic-forge#1057) or a rendered baseline (#1058)
    # makes the rebase non-patch-equivalent to local.
    move_local_ref(repo_dir, branch, new, old if (regenerated or render_run) else None)
    _settle_record(repo_dir, issue, passed, old, new)
    return new, regenerated, render_run


def remote_sha(repo_dir: str, ref: str) -> str | None:
    """origin's SHA for `ref`, read with `ls-remote`: no fetch, so no ref moves."""
    done = git(repo_dir, "ls-remote", "origin", ref, check=False)
    line = done.stdout.split("\n", 1)[0].split() if done.returncode == 0 else []
    return line[0] if line else None


#: Checks only the rebase itself can reveal; `--check` names them as unchecked.
UNCHECKED_BY_CHECK = ("per-commit conflicts", "baseline regeneration",
                      "the impl-worktree and cherry checks (exit 3)",
                      "the pre-push hook (exit 5)", "a Render-Pending head (exit 6)")


#: harmonic-forge#1291: the receipt is gate_receipt's state-bound one (the
#: registry binds origin/<branch>, origin/main and the exact arguments).
TOOL_PATH = "tools/lane/lane1_rebase.py"
#: The ls-remote SHAs the last clean `check()` saw (pass 2 survivor 1: a push
#: or a moved main after --check needs a new --check). The gate cannot make
#: that network read, so the tool-side backstop binds it as receipt `extra`.
_CHECKED: list[str | None] = [None]


def check(repo_dir: str, issue: int, branch: str) -> tuple[int, list[str]]:
    """harmonic-forge#1215 AC1: the read-only preflight. No fetch, lock or prune."""
    old = remote_sha(repo_dir, f"refs/heads/{branch}")
    main = remote_sha(repo_dir, "refs/heads/main")

    def refs() -> None:
        if not old or not main:
            raise Exit(1, f"origin/{branch} or origin/main did not resolve via ls-remote")

    try:
        refuse_kept(repo_dir, issue, branch)
        # harmonic-forge#1529: refuse on an unset root here exactly as run() would
        _every_exit(refs, worktrees_root, lambda: check_preconditions(repo_dir, issue, branch, old))
    except Exit as exc:
        return exc.code, [f"precondition: {exc.message}"]
    assert old and main  # refs() refused otherwise
    lines = [f"would-rebase {old[:12]} onto {main[:12]}"]
    have = all(git(repo_dir, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0
               for sha in (old, main))
    if not have:
        lines.append("conflicts: not predicted (origin's commits are not local; no fetch is done)")
    else:
        done = git(repo_dir, "merge-tree", "--write-tree", "--name-only", "--no-messages",
                   main, old, check=False)
        if done.returncode > 1:
            # pass 1 survivor 3: an execution error is not a clean prediction.
            return 1, [f"merge-tree failed (exit {done.returncode}): {done.stderr.strip()[:200]}"]
        # pass 1 survivor 2: with --no-messages the output is the tree OID then
        # the conflicted paths; stop at the first blank line regardless.
        body = done.stdout.splitlines()[1:]
        paths = []
        for p in body:
            if not p.strip():
                break
            paths.append(p)
        paths = paths if done.returncode == 1 else []
        lines.append(f"conflicts: {', '.join(paths) or 'none predicted'}")
    lines.append("unchecked: " + "; ".join(UNCHECKED_BY_CHECK))
    _CHECKED[0] = f"{old}|{main}"
    return 0, lines


_FLAGS = ("--check", "--keep-conflict", "--continue", "--abort")


def main(argv: list[str]) -> int:
    sys.path.insert(0, str(_GH))
    import _preflight  # tools/gh, beside watch_lane_posts
    if {"-h", "--help"} & set(argv):
        print(__doc__)
        return 0
    flag = argv[0] if argv[:1] and argv[0] in _FLAGS else ""
    checking = flag == "--check"
    args = argv[1:] if flag else argv
    if len(args) != 3 or not args[1].isdigit():
        print(f"usage: lane1-rebase [{' | '.join(_FLAGS)}] <repo-dir> <issue> <branch>", file=sys.stderr)
        return 1
    if flag in ("--continue", "--abort"):  # the state file is their precondition
        return _finish_kept(flag, args[0], int(args[1]), args[2])
    if checking:
        code, lines = check(args[0], int(args[1]), args[2])
        for line in lines:
            print(f"[lane1-rebase --check] {line}")
        if code == 0:
            _preflight.record(TOOL_PATH, argv, extra=_CHECKED[0])
        return code
    # harmonic-forge#1215 AC1: --help no longer unlocks a run; the preflight is
    # `--check` with the same arguments, bound to origin's branch SHA.
    old = remote_sha(args[0], f"refs/heads/{args[2]}") or ""
    main_sha = remote_sha(args[0], "refs/heads/main") or ""
    refusal = _preflight.require(TOOL_PATH, argv,
                                 f"python3 {Path(__file__).resolve()} --check {' '.join(args)}",
                                 extra=f"{old}|{main_sha}")
    if refusal:
        print(f"[lane1-rebase] {refusal}", file=sys.stderr)
        return 1
    try:
        new, regenerated, render_run = run(args[0], int(args[1]), args[2],
                                           checked=old or None, checked_main=main_sha or None,
                                           keep=flag == "--keep-conflict")
    except Exit as exc:
        print(f"[lane1-rebase] exit {exc.code}: {exc.message}", file=sys.stderr)
        return exc.code
    _report(args[0], int(args[1]), old, new, regenerated, render_run)
    return 0


def _report(repo_dir: str, issue: int, old: str, new: str, regenerated: list[str],
            render_run: str | None) -> None:
    print(f"new={new}")
    if regenerated:
        print(f"regenerated={','.join(regenerated)}")
    if render_run:
        print(f"render-run={render_run}")
    if {old, new} & set(resolved_heads(repo_dir, issue)):
        print("carry-forward=no")


def _finish_kept(flag: str, repo_dir: str, issue: int, branch: str) -> int:
    try:
        if flag == "--abort":
            print(f"[lane1-rebase] {abort_kept(repo_dir, issue, branch)}")
            return 0
        state, render_run = continue_kept(repo_dir, issue, branch)
    except Exit as exc:
        print(f"[lane1-rebase] exit {exc.code}: {exc.message}", file=sys.stderr)
        return exc.code
    _report(repo_dir, issue, state["old"], state["new"], state["generated"], render_run)
    print(f"conflict-resolved={','.join(state['resolved'])}")
    main_now = rev(repo_dir, "refs/remotes/origin/main")
    if main_now != state["main"]:
        print(f"main-moved={main_now}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
