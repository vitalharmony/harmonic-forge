#!/usr/bin/env python3
"""Report what will halt a batch, before it starts (harmonic-forge#509 AC1).

`#502` made BATCH create its authorization. It did not stop the run halting:
three of the operator's interruptions during the `#493` batch were **hook
denials**, not permission prompts, and every one of them was knowable in
advance.

The worst is `block_missing_preclose_inspection.py`. It arms on the
`tooling-exception` label — which is exactly what every issue in a Tooling
Exception batch carries — and fires on **each close**. A batch of N such issues
is guaranteed to halt N times unless preclose has already run for all N. That
does not make unattended tooling batches fragile; it makes them **structurally
impossible**, and this tool is how that stops being true.

## It reports. It does not satisfy.

Specifically it does **not** run preclose-inspection and tick the box. Preclose
is Lane 1 work with its own output and its own findings — a preflight that
"satisfied" it would be forging a review. AC1 says so explicitly. What this does
is tell you, in one pass, which of N issues still need one, so the answer is
known at the top of the run rather than discovered one denial at a time.

## Exit codes

0 — nothing will halt this batch.
1 — at least one precondition is unmet; the report says which and how to fix it.
2 — the run could not happen (no keys, unreadable state, `gh` unavailable).

Three-valued deliberately: a tool returning non-zero for both "found a problem"
and "could not look" leaves a caller unable to tell a finding from its own
misconfiguration. `memory_lint`'s missing-store case is the local precedent.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from hook_identity import slot_env as _slot_env  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))

# harmonic-forge#1077: loaded at import, so the preclose answer below is the
# merge hook's own even when a later caller's sys.path cannot import it.
try:
    import block_missing_preclose_inspection as _merge_hook  # noqa: E402
except Exception:  # noqa: BLE001
    _merge_hook = None

#: The guard whose precondition is per-issue and therefore the expensive one:
#: it fires once per close, so a batch of N halts N times.
PRECLOSE_LABEL = "tooling-exception"
PRECLOSE_SATISFIED_LABEL = "preclose-inspected"

OK, UNMET, UNKNOWN = "ok", "UNMET", "unknown"


@dataclass
class Finding:
    key: str
    guard: str
    status: str
    detail: str

    def line(self) -> str:
        mark = {OK: "  ok  ", UNMET: " UNMET", UNKNOWN: "  ??  "}[self.status]
        return f"[{mark}] {self.key:<8} {self.guard:<34} {self.detail}"


def _gh(*args: str, repo: str | None = None) -> str | None:
    try:
        # harmonic-forge#964: the shim's sanctioned-caller marker.
        env = {**(_slot_env(repo) or os.environ), "GH_SHIM_CALLER": "batch_preflight"}
        result = subprocess.run(["gh", *args], capture_output=True, text=True,
                                timeout=30, env=env)  # harmonic-forge#804
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def resolve_repo(key: str) -> tuple[str, str] | None:
    """`H1631` -> `("vitalharmony/hrse", "1631")`, via the shorthand prefixes."""
    match = re.fullmatch(r"([A-Za-z])(\d+)", key.strip())
    if not match:
        return None
    try:
        from batch_auth import REPO_PREFIXES  # noqa: PLC0415

        for repo, prefix in REPO_PREFIXES.items():
            if prefix.upper() == match.group(1).upper():
                return repo, match.group(2)
    except Exception:
        return None
    return None


def check_preclose(key: str) -> Finding:
    """Will `block_missing_preclose_inspection.py` halt the close of this issue?

    Mirrors that hook's own condition — labelled `tooling-exception` and NOT
    labelled `preclose-inspected` — rather than reimplementing its judgement.
    It checks label presence only, not whether a lane actually reviewed
    anything, and this deliberately reproduces that same shallowness: a
    preflight that were stricter than the guard would report halts that will
    not happen.
    """
    target = resolve_repo(key)
    if target is None:
        return Finding(key, "preclose-inspection", UNKNOWN,
                       "no shorthand prefix maps this key to a repo")
    repo, number = target
    raw = _gh("issue", "view", number, "--repo", repo, "--json", "labels,state", repo=repo)
    if raw is None:
        return Finding(key, "preclose-inspection", UNKNOWN,
                       f"could not read {repo}#{number}")
    try:
        data = json.loads(raw)
        labels = {label["name"] for label in data.get("labels", [])}
    except (ValueError, KeyError, TypeError):
        return Finding(key, "preclose-inspection", UNKNOWN, "unparseable issue JSON")

    if data.get("state") == "CLOSED":
        return Finding(key, "preclose-inspection", OK, "already closed")
    if PRECLOSE_LABEL not in labels:
        return Finding(key, "preclose-inspection", OK,
                       f"not labelled {PRECLOSE_LABEL}; guard does not arm")
    if PRECLOSE_SATISFIED_LABEL not in labels:
        return Finding(
            key, "preclose-inspection", UNMET,
            f"labelled {PRECLOSE_LABEL} without {PRECLOSE_SATISFIED_LABEL} — "
            f"the close WILL halt. Run preclose-inspection, then: gh issue "
            f"edit {number} --repo {repo} --add-label {PRECLOSE_SATISFIED_LABEL}")

    # harmonic-forge#778 AC4. The label alone says a review happened once,
    # not which diff -- new commits can land on the merging PR after the
    # label was added (harmonic-forge#774's exact failure mode). Mirroring
    # block_missing_preclose_inspection.py's own AC3 SHA-binding check here
    # means a BATCH halts on this ONCE, up front, rather than N times
    # mid-run when the merge-time hook denies each stale item in turn --
    # exactly the "N halts" problem this preflight module exists to prevent
    # (see the module's own docstring).
    stale = _stale_preclose_receipt(repo, number)
    if stale is not None:
        return Finding(key, "preclose-inspection", UNMET, stale)
    return Finding(key, "preclose-inspection", OK,
                   f"{PRECLOSE_SATISFIED_LABEL} present, receipt matches current head")


#: Same branch-naming convention `block_missing_preclose_inspection.py`'s
#: `issues_closed_by_pr` already relies on -- `feat/1476-...`, `fix/1429-...`.
_BRANCH_ISSUE = re.compile(r"^[a-z]+/(\d+)[-/]")


def _stale_preclose_receipt(repo: str, issue: str) -> str | None:
    """`None` when this issue's merging PR (if any) has a completed
    receipt naming its current head, or when no open PR is found for it at
    all (fails open, same as the rest of this module -- an issue with no
    open PR yet has nothing to be stale about). A message otherwise.

    Preclose finding: when TWO open PRs both match this issue's branch
    prefix (an abandoned duplicate alongside the real one -- branch
    hygiene discipline discourages this but nothing here enforces it),
    this picks whichever `gh pr list` returns first, which need not be the
    PR a subsequent `gh pr merge <N>` will actually target. This module's
    own docstring already scopes this: "It reports. It does not satisfy."
    The real merge-time gate (`block_missing_preclose_inspection.py`)
    re-resolves per the ACTUAL PR number in the merge command and is what
    is authoritative -- a preflight miss here means one extra mid-run halt
    in the rare duplicate-branch case, never a wrongly-authorized merge.
    """
    raw = _gh("pr", "list", "--repo", repo, "--state", "open",
             "--json", "number,headRefName,headRefOid", repo=repo)
    if raw is None:
        return None  # fail open: cannot resolve, don't report a false halt
    try:
        prs = json.loads(raw)
    except ValueError:
        return None
    pr_number = head_sha = None
    for pr in prs:
        match = _BRANCH_ISSUE.match(pr.get("headRefName") or "")
        if match and match.group(1) == str(issue):
            pr_number, head_sha = pr.get("number"), pr.get("headRefOid")
            break
    if not pr_number or not head_sha:
        return None
    # harmonic-forge#834: ask the merge hook itself, so the preflight's answer
    # is the merge's answer (change-identity acceptance, last completed pass,
    # and the at-the-cap message that never says "run another pass").
    # harmonic-forge#1077: the hook's acceptance fails closed on every error,
    # so an error here is a halt too -- an exception must never read as
    # "the merge will go through" when the hook would deny it.
    merge_hook = _merge_hook
    why_out: list = []
    try:
        if merge_hook is None:
            import block_missing_preclose_inspection as merge_hook  # noqa: PLC0415
        if merge_hook._preclose_receipt_ok(repo, str(issue), head_sha, str(pr_number),
                                           why_out=why_out):
            return None
    except Exception:
        pass
    try:
        # harmonic-forge#1757 pass-2 PATCH: reuse this decision's reason.
        message = merge_hook._stale_receipt_message(repo, str(issue), str(pr_number), head_sha,
                                                    why_out)
    except Exception:
        message = (f"No completed pre-close receipt could be confirmed to cover PR "
                   f"#{pr_number}'s head {str(head_sha)[:12]} (harmonic-forge#1077).")
    return f"{PRECLOSE_SATISFIED_LABEL} present, but the merge WILL halt. {message}"


def check_authorization(key: str) -> Finding:
    """Is a BATCH authorization actually live for this key?

    Not a deny-surface guard, but the same class of knowable-in-advance halt:
    `#502` made BATCH self-executing, and a key typed with a typo, or one whose
    grant has expired mid-run, still produces a prompt on every merge and close.
    Cheap to check here, invisible until it bites otherwise.
    """
    try:
        from datetime import datetime, timezone  # noqa: PLC0415

        from batch_context import live_batch_keys  # noqa: PLC0415

        live = {k.upper() for k in live_batch_keys(datetime.now(timezone.utc))}
    except Exception:
        return Finding(key, "batch authorization", UNKNOWN,
                       "could not read the authorization state")
    if key.upper() in live:
        return Finding(key, "batch authorization", OK, "live")
    return Finding(key, "batch authorization", UNMET,
                   f"no live authorization — every merge and close for {key} "
                   f"will prompt. Send a chat message containing `BATCH {key}`")


#: Guards whose precondition is not per-issue: they depend on how a command is
#: composed, not on any issue's state, so nothing can be checked in advance.
#: Listed so the report says so rather than silently omitting them.
COMPOSITION_GUARDS = (
    ("block_lane1_status_claims", "denies GitHub auto-close syntax (`Closes #N`) "
     "in a PR body — compose bodies without it"),
    ("block_inline_prose", "denies long/metacharacter-bearing prose in `-m`/"
     "`--body` — use `--body-file`"),
    ("block_irreversible_ops", "owns the merge/close class end to end; "
     "`#502` governs its authorization path"),
)

#: Check names, resolved at CALL time rather than held as references.
#:
#: A tuple of function objects froze its bindings at import, so patching
#: `batch_preflight.check_preclose` had no effect on what `report()` ran —
#: caught by this module's own tests, which appeared to pass a clean fixture
#: while silently exercising the live `gh` path. A frozen reference is also the
#: reason such a tuple silently ignores a later monkeypatch or subclass.
CHECK_NAMES = ("check_authorization", "check_preclose")


def report(keys: list[str]) -> tuple[str, int]:
    checks = [globals()[name] for name in CHECK_NAMES]
    findings = [check(key) for key in keys for check in checks]
    lines = [f"batch preflight — {len(keys)} issue(s): {', '.join(keys)}", ""]
    lines += [f.line() for f in findings]

    unmet = [f for f in findings if f.status == UNMET]
    unknown = [f for f in findings if f.status == UNKNOWN]

    lines += ["", "Guards that CANNOT be pre-satisfied — they depend on how each",
              "command is composed, not on issue state:"]
    lines += [f"  - {name}: {why}" for name, why in COMPOSITION_GUARDS]

    lines += ["", f"{len(unmet)} unmet, {len(unknown)} unknown, "
                  f"{len(findings) - len(unmet) - len(unknown)} ok."]
    if unmet:
        lines += ["", "This batch WILL halt. Clear the UNMET rows above first."]
    elif unknown:
        lines += ["", "No known blocker, but some checks could not run — treat "
                      "this as unverified rather than clear."]
    else:
        lines += ["", "Nothing known will halt this batch."]
    return "\n".join(lines), (1 if unmet else 0)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--key", action="append", default=[], metavar="KEY",
                   help="Issue key, e.g. F509. Repeatable.")
    p.add_argument("--from-state", action="store_true",
                   help="Take the keys from every live BATCH authorization "
                        "instead of --key.")
    args = p.parse_args(argv)

    keys = list(args.key)
    if args.from_state:
        try:
            from datetime import datetime, timezone  # noqa: PLC0415

            from batch_context import live_batch_keys  # noqa: PLC0415

            keys += [k for k in live_batch_keys(datetime.now(timezone.utc))
                     if k not in keys]
        except Exception as exc:  # noqa: BLE001
            print(f"batch-preflight: cannot read the authorization state: {exc}",
                  file=sys.stderr)
            return 2
    if not keys:
        print("batch-preflight: no keys — pass --key or --from-state",
              file=sys.stderr)
        return 2

    text, code = report(keys)
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
