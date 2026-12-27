#!/usr/bin/env python3
"""Plan an adversarial pre-close check for Tooling Exception work (hrse#1208).

Canonical platform copy (harmonic-forge#704, P2 of #208's portable 3-lane
protocol epic) -- HRSE2's ``scripts/preclose_check.py`` is now a ``runpy``
shim onto this file. ``--repo`` is required here, never defaulted, per
ADR-008 decision 2: a platform script defaulting to one consuming repo is
a two-tier violation in miniature.

The Tooling Exception is the one path where Lane 1 writes code directly and
then closes the loop on it -- the role boundary's whole purpose, a second set
of eyes, is suspended for exactly that class. This computes the panel that
fills the gap, and refuses a second pass on the same diff.

**It is not a gate and it emits no verdict.** A subagent panel whose findings
Lane 1 interprets and summarizes is still self-grading with one level of
indirection. Closure authority is unchanged: only the operator's explicit
`Close H<N>`/`Close F<N>`. Its one write to GitHub is the receipt's record, a comment
on the issue (harmonic-forge#1869).

## Panel size

Blast radius is primary, Tier secondary -- deliberately, because every
incident in this class so far was a small diff: a hook that locked out Bash,
`l1_post.py`'s worktree-overlap check, a stale `harmonic-forge` checkout.
Sizing by diff size would have under-reviewed all three.

Anything touching git state, hooks, hook *wiring*, CI, or live data gets the
full panel regardless of size. Otherwise `Tier` scales it.

## Fail direction

This script is advisory, so most of its surface may fail toward planning a
larger panel -- over-reviewing costs credits, under-reviewing costs a defect.
Its one *enforced* invariant is "one pass, then escalate", and that is a gate
in miniature: an unreadable or corrupt receipt is therefore treated as **no
prior pass** (review again) rather than as a refusal, and never as a crash.
The receipt records completion, not intent -- see `complete_receipt`.

Receipts are an honesty mechanism against mistakes, not an authentication
boundary: same-account forgery is out of scope (operator ruling 2026-09-27,
F774).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import functools
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "onboard"))

from manifest import ManifestError, normalize_repo as normalize_manifest_repo  # noqa: E402
from manifest_invoking import require_onboarded  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import preclose_passes  # noqa: E402  (harmonic-forge#834)
import preclose_enrollment  # noqa: E402  (harmonic-forge#890)
import imc_waiver  # noqa: E402  (harmonic-forge#895)
import preclose_record  # noqa: E402  (harmonic-forge#1869)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "settings"))
from instance import local_time  # noqa: E402  (harmonic-forge#1951: display only)
import _caller_path  # noqa: E402  (harmonic-forge#1117)
import _preflight  # noqa: E402  (harmonic-forge#1880)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
# harmonic-forge#939: the Claude verify reviewer is accepted by the model-tier
# gate's reviewed family allowlist, not a second pin of its own.
from model_tier_gate import claude_model_is_high  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lane"))
# harmonic-forge#1736 AC3: the envelope validators live in one shared module,
# read back here under their old names, so preclose's behavior is unchanged.
from xf_envelope import (  # noqa: E402
    claude_blocks as _claude_blocks,
    claude_verify_trace as _claude_verify_trace,
    codex_verify_trace as _codex_verify_trace,
    digest as envelope_digest,
    normalized_issue as _normalized_issue,
    records as _envelope_records,
    require_recorded as require_recorded_envelope,
    stamp_epoch as _stamp_epoch,
)

# A change under any of these runs on every session, every commit, or every
# gate -- so its failure mode is silent and total rather than local.
HIGH_BLAST_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(^|/)tools/hooks/"), "hook implementations — fire on every tool call"),
    # hrse#1208 review: the patterns originally covered where hooks LIVE but not
    # where they are SWITCHED ON. The module's own motivating incident ("a hook
    # that locked out Bash") edits wiring, not implementation.
    (re.compile(r"(^|/)\.claude/settings(\.local)?\.json$"), "hook wiring — arms/disarms every hook"),
    # harmonic-forge#1307: the Forge lane hook set, passed at every lane launch.
    (re.compile(r"(^|/)tools/lane/lane_hook(s\.json|set\.py)$"),
     "hook wiring — the Forge lane hook set every lane launch passes"),
    # harmonic-forge#1176: after the specific settings entry, so its reason wins.
    (re.compile(r"(^|/)\.claude/"), "Claude Code rules, skills and agents — loaded by every session"),
    (re.compile(r"(^|/)(rules|docs/decisions)/"), "rule and decision text — what every gate enforces"),
    (re.compile(r"(^|/)\.codex/hooks\.json$"), "hook wiring — Codex"),
    (re.compile(r"(^|/)agents/[^/]+\.md$"), "agent definitions — carry executable hooks: frontmatter"),
    (re.compile(r"(^|/)\.githooks/"), "git hooks — core.hooksPath, fire on every commit"),
    (re.compile(r"(^|/)scripts/gate_[^/]+\.py$"), "in-repo gate scripts"),
    (re.compile(r"(^|/)tools/lane/"), "lane launchers — every session in every repo starts here"),
    (re.compile(r"(^|/)\.github/workflows/"), "CI — gates every merge"),
    (re.compile(r"(^|/)(scripts|tools/gh)/l1_post\.py$"), "Lane 1 posting gate"),
    (re.compile(r"(^|/)(scripts|tools/gh)/post_lane1_issue\.py$"), "Lane 1 issue-body write path"),
    # harmonic-forge#1176: R-0371's enumerated authorization surfaces.
    (re.compile(r"(^|/)tools/gh/(_auto_ae|_carry_forward|_standing_grant|imc_waiver|force_grant|"
                r"preclose_check|preclose_passes|preclose_record|preclose_enrollment|kill_check|pitch_receipt|"
                r"sticky_receipt|check_lane3_ready|_prod_run|_exempt_conflict|gate_ci)\.py$"),
     "authorization surface (R-0371) — mints, waives or gates a merge"),
    (re.compile(r"(^|/)tools/runner/"), "unattended runner — decides what is proposed for merge"),
    # harmonic-forge#1319: the semantic router decides each issue's path and Tier
    # floor, so a change to it is lane machinery whatever its label says.
    # harmonic-forge#2132: the mod that says whether a person sent a prompt.
    (re.compile(r"(^|/)tools/approval/"), "approval proof — decides which prompts count as a person's"),
    (re.compile(r"(^|/)tools/routing/"), "semantic router — decides each issue's path and floor"),
    (re.compile(r"(^|/)tools/gh/_route_snapshot\.py$"), "semantic router — the handoff route snapshot"),
    (re.compile(r"(^|/)tools/gh/gh_issue\.py$"), "semantic router — evaluates and records the filing route"),
    (re.compile(r"(^|/)tools/telemetry/emit\.py$"), "semantic router — the route store's location, lock and append"),
    (re.compile(r"(^|/)tools/gate/"), "production gate — mints a production-run grant from the AE"),
    (re.compile(r"(^|/)scripts/.*migrat"), "migration — touches live data"),
    (re.compile(r"(^|/)backend/app/"), "application code — not tooling at all"),
    (re.compile(r"(^|/)frontend/src/"), "application code — not tooling at all"),
    (re.compile(r"(^|/)mise\.toml$"), "task definitions — the operator's command surface"),
)

# One lens per refuter. Diversity beats redundancy: three identical skeptics
# find the same thing three times.
LENSES: tuple[str, ...] = (
    "correctness — what input produces wrong output or a crash",
    "silent-bypass — what reaches the permissive branch that should not",
    "fail-direction — what happens when this cannot decide, and is that safe",
    "second-run — caches, receipts, state, concurrency, crash-midway",
    "test-honesty — would each new test fail if the behavior it names were removed",
)

TIER_PANEL = {"fast": 1, "standard": 3, "deep": 5}

# R-0382 (harmonic-forge#931): a Tier `fast` diff reaches one refuter only under this many
# changed lines. A path on HIGH_BLAST_PATTERNS keeps the full panel at any size.
SMALL_FAST_LINES = 100


# harmonic-forge#701. The file:line anchor a finding must carry to survive the
# filter. `path:line` or `path:line-line`, the shape the plan output demands.
_ANCHOR = re.compile(r"\S+:\d+(-\d+)?")

# Prefixes of the labels `cross_family_provenance.py` prints. The label is
# computed there and pasted here, never composed (rules/cross-family-review.md
# R-0359). These only CLASSIFY a pasted label; nothing here writes one.
PROVENANCE_TRIGGERED = ("Red-team provenance: cross-family (",
                        "Red-team provenance: in-family fallback (")
PROVENANCE_NOT_TRIGGERED = "Red-team provenance: in-family only ("

# preclose finding (three refuters): a prefix check on a TYPED label let a
# hand-written "cross-family (" line record a two-family pass that never ran.
# The label is now computed by running the platform classifier on the
# envelope itself; there is no flag to type one.
# Resolved beside this file, not under $HOME (harmonic-forge#713): the
# planner is platform-owned since #704, and its sibling is the classifier.
PROVENANCE_TOOL = Path(os.environ.get(
    "PRECLOSE_PROVENANCE_TOOL",
    Path(__file__).resolve().parents[1] / "lane" / "cross_family_provenance.py"))

NOT_A_GATE = (
    "This is an adversarial pre-close check, not a Lane 3 gate. It raises the "
    "floor; it does not authorize closure. Closure remains the operator's "
    "explicit call. Under an IMC waiver (R-0384) the closure authority is the "
    "operator's IMC line, never this output."
)


class Defects:
    """harmonic-forge#1880: the checks of one `--complete` run.

    A real run (``dry`` False) is transparent: each check runs and its refusal
    propagates at once, as before. Under ``--dry-run`` a refusal is recorded
    and the run goes on; a check naming a failed one in ``needs`` is reported
    as not checked instead of running on a bad input."""

    def __init__(self, dry: bool = False):
        self.dry = dry
        self.failed: set[str] = set()
        self.found: list[str] = []
        self.skipped: list[str] = []

    def check(self, name, fn, needs=()):
        blockers = [need for need in needs if need in self.failed]
        if blockers:
            self.failed.add(name)
            self._note(self.skipped, f"not checked: {name} (needs {', '.join(blockers)})")
            return None
        if not self.dry:
            return fn()
        try:
            return fn()
        except SystemExit as stop:
            self.fail(name, stop.code if isinstance(stop.code, str)
                      else f"preclose-check: {name} refused (see stderr)")
            return None

    def fail(self, name: str, message: str) -> None:
        self.failed.add(name)
        self._note(self.found, message)

    def usage(self, parser: argparse.ArgumentParser, name: str, bad, message: str) -> None:
        """An argument refusal of `_dispatch`'s own."""
        if not bad:
            return
        if not self.dry:
            parser.error(message)
        self.fail(name, message)

    @staticmethod
    def _note(lines: list[str], message: str) -> None:
        line = " ".join(str(message).split())
        if line not in lines:
            lines.append(line)

    def finish(self) -> int:
        for line in self.found:
            print(f"preclose-check: dry-run: defect: {line}")
        for line in self.skipped:
            print(f"preclose-check: dry-run: {line}")
        if self.found:
            print(f"preclose-check: dry-run: {len(self.found)} defect(s); nothing recorded.")
            return 1
        print("preclose-check: dry-run: clean; nothing recorded. The same arguments without "
              "--dry-run record the pass.")
        return 0


def _defects(args: argparse.Namespace) -> Defects:
    """The run's collector, or a transparent one for a direct caller."""
    found = getattr(args, "defects", None)
    return found if isinstance(found, Defects) else Defects()


def _immediate(name, fn, needs=()):
    """`Defects.check` for a caller that collects nothing."""
    return fn()


def _refuse(message: str) -> None:
    raise SystemExit(message)


def imc_refusal(repo: str, issue: int, what: str) -> None:
    """harmonic-forge#895 AC6: refuse `what` on an issue holding an IMC waiver
    receipt. Keyed on the receipt's PRESENCE, never on the hook record's or the
    BATCH grant's liveness, so the refusal survives their expiry. Under IMC no
    operator sees a sticky-wicket ruling or a forced pass, so each refused
    option is an IMC stop for the operator to decide."""
    if imc_waiver.waiver_receipt(repo, issue) is not None:
        raise SystemExit(
            f"preclose-check: {repo}#{issue} holds an IMC waiver receipt (R-0384), which refuses "
            f"{what}. This is an IMC stop: end the turn with the decision the operator owes.")


class ProbeStop(Exception):
    """harmonic-forge#1938: a `--force-probe` run reached its mode's first
    write, grant consume or panel print. Every refusal before it was real.
    `handover` is False on a path whose real call takes no grant, so no FORCE
    line is handed over for it (pass-1 P1-2)."""

    def __init__(self, message: str, handover: bool = True):
        super().__init__(message)
        self.handover = handover


# What `--force-probe` checks of the grant's own binding to the head, per mode
# (sticky-wicket PATCH, issue comment 7720741851). Whether the FORCE line
# records at all is the hook's question, answered by the Stop hook's dry run of
# every operator-directive FORCE line (harmonic-forge#1639), never here.
_PROBE_BINDING = {"plain": "its binding to this head was checked",
                  "cluster": "its binding to this head was checked",
                  "reforge": "its binding to the head the line types is not checked",
                  "rebase": "its binding to the head the line types is not checked"}


_PROBING = False


def set_force_probe(on: bool) -> None:
    """`main()` sets this for one run and resets it in a `finally`."""
    global _PROBING
    _PROBING = bool(on)


def probing() -> bool:
    return _PROBING


def require_force_grant(repo: str, issue: int, head_sha: str, mode: str = "plain") -> dict:
    """harmonic-forge#1169 AC3: a plain --force needs the operator's usable FORCE
    grant for exactly this head. Called only after `imc_refusal`, so a grant
    can never reach past an IMC receipt, and never for --reforge or
    --cluster-verdict, which take no grant.

    Under `--force-probe` (harmonic-forge#1938) the grant does not exist yet:
    a stub stands in, and no grant is read. A plain grant binds the receipt's
    covered head (`preclose_passes.force_head`), so the probe refuses as the
    FORCE hook and the forced call would when there is none or it is not this
    head (pass-1 P1-1)."""
    if _PROBING:
        if mode == "plain":
            covered = preclose_passes.force_head(prior_receipt(repo, issue))
            if not covered:
                raise SystemExit(
                    f"preclose-check: force-probe: a FORCE line for {repo}#{issue} would be "
                    "refused: it has no preclose receipt, so there is no head to bind the force "
                    "to (harmonic-forge#1938).")
            if covered != head_sha:
                raise SystemExit(
                    f"preclose-check: force-probe: a plain FORCE grant for {repo}#{issue} would "
                    f"cover {covered[:12]}, not {head_sha[:12]}: the head moved after the "
                    "receipt (harmonic-forge#1938).")
        return {"key": None, "granted_at": None, "mode": mode, "probe": True}
    import force_grant  # noqa: PLC0415
    try:
        return force_grant.require(repo, issue, head_sha, mode=mode)
    except force_grant.GrantRefused as exc:
        raise SystemExit(f"preclose-check: --force on {repo}#{issue} refused: {exc} "
                         "(harmonic-forge#1169).") from None


def reserve_force_grant(repo: str, issue: int, head_sha: str, mode: str = "plain") -> dict:
    """Spend the grant BEFORE anything is recorded (F1169 sticky-wicket after
    pass 2): a refused spend writes no forced pass. A crash after this costs
    one retyped FORCE line, the fail-closed trade."""
    if _PROBING:
        # The probe stands in for the consume only, never for a check the real
        # path runs before it (sticky-wicket PATCH, issue comment 7722111743).
        require_force_grant(repo, issue, head_sha, mode)
        raise ProbeStop(f"would consume the FORCE {mode} grant here")
    import force_grant  # noqa: PLC0415
    grant = require_force_grant(repo, issue, head_sha, mode)
    try:
        return force_grant.consume(grant["key"], grant["granted_at"], head_sha, mode=mode)
    except force_grant.GrantRefused as exc:
        raise SystemExit(f"preclose-check: --force on {repo}#{issue} refused: {exc} "
                         "(harmonic-forge#1169).") from None


def emit_force(repo: str, issue: int, head_sha: str, mode: str, surviving: int,
               grant: dict | None, outcome: str = "recorded") -> None:
    """harmonic-forge#1169 AC4: one `preclose.force` event per forced completion.
    Ids and hashes only (ADR-009): the reason is its grant comment's id and its
    sha256, never the text. Never changes the outcome."""
    try:
        telemetry = str(Path(__file__).resolve().parent.parent / "telemetry")
        if telemetry not in sys.path:
            sys.path.insert(0, telemetry)
        import archive  # noqa: PLC0415
        import emit as telemetry_emit  # noqa: PLC0415
        origin = archive.origin_for_repo(repo)
        moment = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        attrs = {"key": imc_waiver.issue_key(repo, issue) or "", "surviving": int(surviving),
                 "granted": grant is not None, "mode": mode, "outcome": outcome}
        if grant is not None:
            attrs["reason_comment_id"] = str(grant.get("comment_id") or "")
            attrs["reason_sha256"] = str(grant.get("reason_sha256") or "")
        event = {
            "ts": moment, "source": "advisory", "repo": repo, "issue": issue, "sha": head_sha,
            "account": origin.account, "org": origin.org,
            "actor": "advisory:preclose-inspection", "event_type": "preclose.force",
            "subject_kind": "preclose-force",
            "subject_id": f"{repo}#{issue}@{head_sha[:12]}#force{moment}", "provenance": "manual",
            "attrs": attrs,
        }
        counts = telemetry_emit.emit([event])
        if counts.get("rejected"):
            print(f"preclose-check: force telemetry rejected: {counts['rejected']}", file=sys.stderr)
    except KeyboardInterrupt:
        raise
    except BaseException as exc:  # noqa: BLE001 - telemetry never changes the outcome
        print(f"preclose-check: force telemetry not written: {type(exc).__name__}: {exc}",
              file=sys.stderr)


def imc_forced(repo: str, issue: int) -> bool:
    return imc_waiver.waiver_receipt(repo, issue) is not None


def run(*args: str, cwd: str | None = None,
        user_config: bool = False) -> subprocess.CompletedProcess[str]:
    """A git argv goes through ``preclose_passes.run_git``, the one isolated
    git of the gate path (harmonic-forge#1714, D121); anything else runs as
    given. A git call whose isolation cannot be set up reads as a failed git
    call (exit 128), as an unreadable repository always has here.
    ``user_config`` is for `git status` alone (``uncommitted_files``)."""
    if args and args[0] == "git":
        try:
            return preclose_passes.run_git(cwd, *args[1:], timeout=None,
                                           user_config=user_config)
        except preclose_passes.GitIsolationError as error:
            return subprocess.CompletedProcess(args, 128, "", str(error))
    return subprocess.run(args, text=True, capture_output=True, check=False, cwd=cwd)


def repo_root() -> Path:
    """Anchor state to the repo, never to the caller's cwd.

    hrse#1208 review, reproduced by four independent refuters: a cwd-relative
    receipt directory made the one-pass rule evadable by `cd scripts`, and it
    vanished entirely with the disposable impl worktree the protocol mandates.
    """
    result = run("git", "rev-parse", "--show-toplevel")
    if result.returncode:
        raise SystemExit("preclose-check: not inside a git repository.")
    return Path(result.stdout.strip())


def receipt_dir() -> Path:
    """User-level, shared across every checkout of every repo -- the same
    model `BATCH_STATE_PATH` already uses (harmonic-forge#778 AC3).

    Before this, the receipt lived under `repo_root()`, usually a disposable
    Lane 1 impl worktree: a merging session (a different worktree, or the
    same one after the review worktree was removed) could not see it at all,
    so `block_missing_preclose_inspection.py` could only check the
    `preclose-inspected` LABEL, which says a review happened once, never
    which diff it covered. Binding the merge-time check to a specific
    `reviewed_sha` (`check_one_pass`'s own key) needs the receipt to
    outlive the worktree that wrote it.
    """
    return Path.home() / ".claude" / "state" / "preclose"


def require_writable(directory: Path) -> None:
    """Fail before review work when this session cannot record its receipt."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=directory):
            pass
    except OSError as exc:
        print(f"preclose-check: receipt dir {directory} is not writable from this session; "
              "add it to the lane sandbox (AGENT_LANE_ADD_DIR, harmonic-forge#783)",
              file=sys.stderr)
        raise SystemExit(2) from exc


def legacy_receipt_dir() -> Path:
    """The pre-#778 repo-anchored location. `read_receipt`'s caller checks
    this only when the user-level store has nothing -- one release's fallback
    for a receipt written just before this change, never a second write
    target (see `find_receipt`)."""
    return repo_root() / ".claude" / "cache" / "preclose"


def normalize_repo(value: str) -> str:
    """`owner/name`, however it was spelled.

    Without this, `vitalharmony/HRSE` and a full URL each mint their own
    receipt for the same work, re-arming the one-pass rule for free.
    """
    try:
        return normalize_manifest_repo(value)
    except ManifestError as exc:
        raise SystemExit(f"preclose-check: {exc}") from exc


def registered_repo(value: str) -> str:
    """Resolve through the closed, onboarded-only registry (+ cwd forge.toml, harmonic-forge#1579)."""
    try:
        project = require_onboarded(value)
    except ManifestError as exc:
        raise SystemExit(f"preclose-check: {exc}") from exc
    assert project.repo is not None
    return project.repo


def origin_repo() -> str | None:
    result = run("git", "remote", "get-url", "origin")
    if result.returncode or not result.stdout.strip():
        return None
    try:
        return normalize_repo(result.stdout.strip())
    except SystemExit:
        return None


def changed_files(base: str, head: str) -> list[str]:
    """Committed changes, with rename and quoting defeats closed off.

    `--no-renames` so removing a guard from `tools/hooks/` is still seen as
    touching `tools/hooks/`; `core.quotePath=false` plus `-z` so a non-ASCII
    filename is not returned wrapped in quotes that defeat every `^` anchor.
    """
    result = run("git", "-c", "core.quotePath=false", "diff", "--name-only",
                 "--no-renames", "-z", f"{base}...{head}")
    if result.returncode:
        raise SystemExit(f"preclose-check: cannot diff {base}...{head}: {result.stderr.strip()}")
    return [path for path in result.stdout.split("\0") if path]


def changed_lines(base: str, head: str) -> int | None:
    """Added plus deleted lines in the committed diff, or None when it cannot be counted
    (a binary entry shows `-`, or git failed). None never shrinks a panel."""
    result = run("git", "-c", "core.quotePath=false", "diff", "--numstat", "--no-renames", "-z",
                 f"{base}...{head}")
    if result.returncode:
        return None
    total = 0
    for entry in (e for e in result.stdout.split("\0") if e):
        added, _, rest = entry.partition("\t")
        deleted = rest.partition("\t")[0]
        if not added.isdigit() or not deleted.isdigit():
            return None
        total += int(added) + int(deleted)
    return total


def uncommitted_files() -> list[str]:
    """Anything the committed diff cannot see -- staged, dirty, or untracked.

    harmonic-forge#1714 (sticky-wicket PATCH, pass-2 F2): the one git call
    that sees the user's global config, so git itself applies their ignore
    file however it is set; `--untracked-files=normal` and
    `--ignore-submodules=none` keep a global `status.*` setting from hiding
    anything."""
    result = run("git", "-c", "core.quotePath=false", "status", "--porcelain", "-z",
                 "--untracked-files=normal", "--ignore-submodules=none", user_config=True)
    if result.returncode:
        # A failed status is not a clean tree: reading it as one let a dirty Tier fast diff plan
        # one refuter (harmonic-forge#931 cross-family finding).
        raise SystemExit(f"preclose-check: `git status` failed (exit {result.returncode}); "
                         "cannot tell whether the tree is clean, so no panel is planned.")
    entries = [entry for entry in result.stdout.split("\0") if entry]
    return [entry[3:] for entry in entries if len(entry) > 3]


def blast_radius(files: list[str]) -> list[str]:
    """Reasons this change is high blast radius. Empty means it is not."""
    reasons = []
    for path in files:
        for pattern, why in HIGH_BLAST_PATTERNS:
            if pattern.search(path):
                reasons.append(f"{path}: {why}")
                break
    return reasons


def panel_size(reasons: list[str], tier: str | None, lines: int | None = None,
               dirty: bool = False) -> tuple[int, str]:
    if reasons:
        return len(LENSES), "high blast radius — full panel regardless of Tier or diff size"
    # R-0382: Tier fast is one refuter only for a counted, committed diff under the ceiling.
    if tier == "fast" and (dirty or lines is None or lines >= SMALL_FAST_LINES):
        return len(LENSES), "Tier fast, but the diff is 100+ lines, uncounted or uncommitted: full panel"
    if tier == "fast":
        return TIER_PANEL["fast"], f"small fast diff ({lines} lines), no flagged path: 1 refuter"
    if tier in TIER_PANEL:
        return TIER_PANEL[tier], f"Tier {tier}"
    # An unset Tier is not an error (population is lazy, per HRSE2's planning
    # rules (R-0268–R-0274)), but
    # it is also not a reason to skip: default to the middle, because the cheap
    # direction to be wrong is one refuter too many.
    return TIER_PANEL["standard"], "Tier unset — defaulting to standard"


def surviving_findings(findings: list, source: str | None = None) -> list[dict]:
    """The findings that survive the filter the plan output states (AC4).

    harmonic-forge#1419: with `source`, only findings from that source
    (`panel` | `cross-family`; a missing key is `panel`). The cross-family
    gate reads panel survivors only; every other consumer reads all sources.

    A survivor carries a `file:line` anchor AND a concrete failure scenario.
    Counted here, in code, because criterion 1 turns on this number: a panel
    that produced ten unanchored guesses has zero survivors, and must trigger
    exactly as a silent panel does.
    """
    kept = []
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        # preclose finding: a finding Lane 1 dismissed is not a survivor, however
        # well anchored -- or a pass that dismissed everything never triggers.
        if str(finding.get("dismissed") or "").strip():
            continue
        anchor = str(finding.get("anchor") or "").strip()
        scenario = str(finding.get("scenario") or "").strip()
        if source is not None and finding.get("source", "panel") != source:
            continue
        if _ANCHOR.fullmatch(anchor) and scenario:
            kept.append(finding)
    return kept


def cross_family_gate(surviving: int, reasons: list[str], requested: bool) -> tuple[bool, str]:
    """Whether this pass takes the cross-family branch (harmonic-forge#701).

    Evaluated AFTER the panel and its filter, never inside `panel_size()`: that
    runs before any refuter exists, and criterion 1 depends on what the panel
    returned.

    **Silence triggers; findings do not.** Counter-intuitive, so stated: a
    unanimous no-defect verdict from one family is indistinguishable from a
    blind spot that family shares with the implementer. When the panel already
    found real defects there is work to do, and a second family only adds
    latency to a decided outcome -- the clean re-run after the fix is where
    criterion 1 fires. Tier and diff size are deliberately not inputs.
    """
    if requested:
        return True, "operator requested"
    if reasons:
        return True, "high blast radius — a deny or permission surface: " + "; ".join(reasons)
    if surviving == 0:
        return True, "zero findings survived the filter — silence is the trigger"
    return False, f"{surviving} finding(s) survived the filter — rework first, not a second family"


def check_provenance(required: bool, label: str, unrequired: bool = False) -> None:
    """The pasted provenance label must agree with the gate (AC5/AC6).

    A required branch accepts `cross-family` or the loud `in-family fallback`
    (the call could not run; rules/cross-family-review.md R-0360). A
    not-required one accepts only the not-triggered label -- unless
    `unrequired` says a cross-family call ran anyway (harmonic-forge#1641),
    when it accepts only a `cross-family` or `in-family fallback` label: the
    envelope must classify. Anything else is a same-family pass being
    recorded as something it was not.
    """
    label = label.strip()
    if required and not label.startswith(PROVENANCE_TRIGGERED):
        raise SystemExit(
            "preclose-check: the cross-family branch is required for this pass, but the provenance "
            f"label is not a cross-family or in-family-fallback label:\n  {label!r}\n"
            "Take the branch per rules/cross-family-review.md and paste the label "
            "cross_family_provenance.py prints for its envelope. If the call could not run, that "
            "label is the in-family fallback one -- never relabel it.")
    if not required and unrequired and not label.startswith(PROVENANCE_TRIGGERED):
        raise SystemExit(
            "preclose-check: a cross-family call recorded on a not-triggered gate (run though not "
            "required) needs an envelope whose label is a cross-family or in-family-fallback one, "
            f"got:\n  {label!r}")
    if not required and not unrequired and not label.startswith(PROVENANCE_NOT_TRIGGERED):
        raise SystemExit(
            "preclose-check: the cross-family branch did not trigger, so the provenance label must "
            f"be the not-triggered one (cross_family_provenance.py --not-triggered), got:\n  {label!r}")


def compute_provenance(envelope: str | None, not_triggered: bool,
                       own_model: str | None = None) -> str:
    """Run `cross_family_provenance.py` and return the label it prints.

    harmonic-forge#848 AC8: `own_model` is the CALLING session's model, so a
    fallback or not-triggered label names the family that actually did the
    work rather than the tool's `claude-opus-5` default.

    harmonic-forge#1641: both flags together are decided by `complete`, once
    the gate is known; it calls here with `not_triggered=False` whenever an
    envelope is given.
    """
    if not not_triggered and not envelope:
        raise SystemExit("preclose-check: pass exactly one of --envelope <path> or --not-triggered.")
    argv = ["python3", str(PROVENANCE_TOOL), "--envelope", envelope or "/dev/null"]
    if own_model:
        argv += ["--own-model", own_model]
    if not_triggered:
        argv.append("--not-triggered")
    result = run(*argv)
    label = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
    if result.returncode or not label:
        raise SystemExit(f"preclose-check: {PROVENANCE_TOOL.name} failed ({result.returncode}): "
                         f"{result.stderr.strip() or 'no label printed'}")
    return label


_BINDING_FIX = "re-run the cross-family call with `--cwd` at the implementation worktree at {head}"


def require_bound_envelope(path: str, repo: str, issue, head_sha: str, prior: dict | None, *,
                           force: bool = False, post_verdict: bool = False,
                           rebase: bool = False, probe=_immediate) -> tuple[str | None, bool]:
    """harmonic-forge#1699 AC3: refuse an envelope any record of which is not
    bound to this pass: (a) no `binding`; (b) another head; (c) another issue;
    (d) a call time before the newest recorded pass (for --post-verdict, pass
    2's; for --rebase-verdict, the reviewed record's, harmonic-forge#1756);
    (e) a call id already recorded. Every record carries the one call id
    (a `--families 3` call stamps one binding on every record).

    AC3(e)'s --complete --force carve-out is decided once, by the submitted
    call id (sticky-wicket PATCH): the id was recorded at this head, by a pass
    or by the current post-verdict check, and never superseded. Only then are
    (d), (e) and #1641's digest check skipped; every other envelope meets all
    three against the whole history. A rebase verdict's call ids count as
    recorded in every mode and are never carved out (harmonic-forge#1756
    pitch N4). Returns (call id, carve-out applies)."""
    records = _envelope_records(path)
    fix = _BINDING_FIX.format(head=(head_sha or "the reviewed head")[:12])
    entries = preclose_passes.history(prior)
    check = (prior or {}).get("post_verdict_check")
    check = check if isinstance(check, dict) else {}
    # Every recorded call id (superseded ones included), and the ones recorded
    # at this head that the carve-out may admit.
    recorded_any: set[str] = set()
    same_head_ids: set[str] = set()
    sources = [(entry.get("cross_family_call_id"), entry.get("sha")) for entry in entries]
    sources.append((check.get("call_id"), check.get("head_sha")))
    for call, sha in sources:
        if isinstance(call, str) and call:
            recorded_any.add(call)
            if sha == head_sha:
                same_head_ids.add(call)
    superseded = check.get("superseded_call_ids")
    superseded = {call for call in (superseded if isinstance(superseded, list) else [])
                  if isinstance(call, str) and call}
    # A superseded post-verdict call is never this check's call, so no
    # carve-out ever admits it, whatever else recorded it (#1699 pass 2).
    recorded_any |= superseded
    same_head_ids -= superseded
    rebase_calls, _digests = preclose_passes.rebase_verdict_calls(prior)
    recorded_any |= rebase_calls
    same_head_ids -= rebase_calls
    if post_verdict:
        current = preclose_passes.current(entries)
        stamps = [current[-1].get("completed_at")] if current else []
    else:
        stamps = [entry.get("completed_at") for entry in entries]
    if rebase:
        # The reviewed record is the last pass or a rebase verdict recorded
        # after it, so its time is the newest of these.
        accepting = preclose_passes.accepting_entry(prior) or {}
        stamps.append(accepting.get("recorded_at"))
    times = [t for t in (_stamp_epoch(s) for s in stamps) if t is not None]
    after = max(times) if times else None
    want_issue = _normalized_issue(f"{repo}#{issue}") if repo else None
    carve = False
    call_ids: list[str] = []
    # harmonic-forge#1880: each condition is its own `probe`, so a --dry-run
    # names every one; a real run refuses at the first, in this order.
    for number, record in enumerate(records, start=1):
        binding = record.get("binding")
        where = f"record {number} of the envelope"
        if not isinstance(binding, dict):
            probe("envelope binding", lambda: _refuse(
                f"preclose-check: {where} carries no `binding` (head, issue, call time, call id); "
                "envelopes are stamped since harmonic-forge#1699, so this one predates that change "
                f"or was not written by cross_family_call.sh. Fix: {fix}. Nothing recorded."))
            continue
        bound_head = binding.get("head_sha")
        if head_sha and bound_head != head_sha:
            probe("envelope head", lambda: _refuse(
                f"preclose-check: {where} was made at head {str(bound_head)[:12]}, not the head "
                f"this command resolved ({head_sha[:12]}). Fix: {fix}. Nothing recorded."),
                needs=("head",))
        bound_issue = binding.get("issue")
        if repo and bound_issue is not None and _normalized_issue(bound_issue) != want_issue:
            probe("envelope issue", lambda: _refuse(
                f"preclose-check: {where} names issue {bound_issue!r}, not {repo}#{issue}. "
                f"Fix: {fix}. Nothing recorded."), needs=("--repo",))
        call = binding.get("call_id")
        if not isinstance(call, str) or not call.strip():
            # Without an id the reuse check (e) cannot see this call again, so
            # an unidentified call is refused, never recorded (#1699 pass 1).
            probe("envelope call id", lambda: _refuse(
                f"preclose-check: {where} carries no `binding.call_id` (got {call!r}), so its "
                f"reuse cannot be detected. Fix: {fix}. Nothing recorded."))
            call = None
        if call is not None and call_ids and call != call_ids[0]:
            # One call stamps one id on every record; only one id is stored,
            # so a second id would escape (e) next time (#1699 pass 2).
            probe("envelope call id", lambda: _refuse(
                f"preclose-check: {where} is call {call}, but record 1 is call {call_ids[0]}; "
                f"an envelope is one cross-family call. Fix: {fix}. Nothing recorded."))
        carve = force and not post_verdict and call in same_head_ids
        called = _stamp_epoch(binding.get("called_at"))
        # Both stamps are whole UTC seconds, so a call in the same second as
        # the newest pass cannot be shown to precede it. AC3(d) refuses a call
        # "earlier than" that pass, so the same second is accepted: refusing it
        # would refuse a real call made right after a pass. The residual (a
        # call started earlier in that second) is still bound to this head by
        # (b), and if that pass recorded it, refused by its call id under (e).
        # The carve-out's call was already recorded at this head, so its time
        # is not compared with passes made since.
        if called is None or (not carve and after is not None and called < after):
            probe("envelope call time", lambda: _refuse(
                f"preclose-check: {where} was called at {local_time(binding.get('called_at'))}, which is "
                + ("missing or unparsable" if called is None else
                   f"before the newest recorded pass ({local_time(datetime.fromtimestamp(after, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))})")
                + f". Fix: {fix}. Nothing recorded."))
        if not carve and call is not None and call in recorded_any:
            probe("envelope call reuse", lambda: _refuse(
                f"preclose-check: {where} is call {call}, already recorded on this issue; "
                f"a pass needs its own cross-family call. Fix: {fix}. Nothing recorded."))
        if call is not None:
            call_ids.append(call)
    return (call_ids[0] if call_ids else None), carve


def refuse_reused_envelope(prior: dict | None, digest: str, skip: bool = False) -> None:
    """Refuse an envelope whose digest an earlier pass already recorded
    (harmonic-forge#1641 sticky-wicket PATCH (b)). Every recorded pass counts,
    across epochs: one call's envelope belongs to one pass. The one exception
    is harmonic-forge#1699 AC3(e)'s carve-out, which `require_bound_envelope`
    decides by call id and the caller passes as ``skip``: the same-head
    re-record the operator's FORCE admits is not a reuse."""
    # harmonic-forge#1756 pitch N4: a rebase verdict's envelope is recorded
    # too, in every mode, and the carve-out never admits it.
    if digest in preclose_passes.rebase_verdict_calls(prior)[1]:
        raise SystemExit(
            f"preclose-check: this cross-family envelope (sha256 {digest[:12]}) was already "
            "recorded by the rebase verdict; a pass needs its own cross-family call. "
            "Nothing recorded.")
    if skip:
        return
    for number, entry in enumerate(preclose_passes.history(prior), start=1):
        if entry.get("cross_family_envelope_sha256") == digest:
            raise SystemExit(
                f"preclose-check: this cross-family envelope (sha256 {digest[:12]}) was already "
                f"recorded on pass {number} at {str(entry.get('sha'))[:12]}; a pass needs its own "
                "cross-family call. Nothing recorded.")


def load_findings(path: str) -> list:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise SystemExit(f"preclose-check: cannot read --findings {path}: {exc}")
    if not isinstance(data, list):
        raise SystemExit("preclose-check: --findings must be a JSON list of {anchor, scenario, mechanism} objects")
    return data


def fetch_issue_comment(repo: str, issue: int, url: str, flag: str = "--comment-url") -> dict:
    """One issue comment, read by URL and checked to belong to `repo#issue`
    (factored from `--cluster-verdict`; harmonic-forge#1836 reads the ruled
    residuals the same way). Refuses rather than returning a partial object."""
    match = re.search(r"(?:issuecomment-|/issues/comments/)(\d+)", url)
    if not match:
        raise SystemExit(f"preclose-check: {flag} must identify a GitHub issue comment")
    result = run("gh", "api", f"repos/{repo}/issues/comments/{match.group(1)}")
    if result.returncode:
        raise SystemExit(f"preclose-check: cannot verify {flag} through the GitHub API")
    try:
        comment = json.loads(result.stdout)
    except ValueError as exc:
        raise SystemExit(f"preclose-check: invalid GitHub comment response: {exc}") from exc
    if not isinstance(comment, dict):
        raise SystemExit("preclose-check: invalid GitHub comment response: not an object")
    expected = f"https://api.github.com/repos/{repo}/issues/{issue}"
    if comment.get("issue_url") != expected:
        raise SystemExit(f"preclose-check: {flag} resolves to a different issue")
    return comment


RESIDUALS_HEADING = "## Ruled residuals"
_RESIDUAL_FIELDS = ("id", "path", "mechanism", "ruling")


def parse_residuals(body: str) -> list[dict]:
    """harmonic-forge#1836 AC1: the `## Ruled residuals — <KEY>` comment's one
    fenced `json` block, a list of {id, path, mechanism, ruling}. Anything
    else refuses: a record that half-parses would set aside the wrong findings."""
    def refuse(what: str) -> SystemExit:
        return SystemExit(f"preclose-check: --residuals-url: {what}. Nothing recorded.")
    text = body if isinstance(body, str) else ""
    lines = [line for line in text.splitlines() if line.strip()]
    # Preclose pass 1 finding 5: the whole first line, not a prefix, and a
    # json block fenced with tildes counts toward exactly-one too.
    if not lines or not re.fullmatch(rf"{RESIDUALS_HEADING} — \S+", lines[0].strip()):
        raise refuse(f"the comment's first line is not `{RESIDUALS_HEADING} — <KEY>`")
    # Sticky-wicket P3 (issuecomment-7666834701): exactly two fence lines in
    # the whole body, so an outer, nested or longer fence of any kind refuses.
    fences = re.findall(r"^[ \t]*(`{3,}|~{3,})", text, re.M)
    if len(fences) != 2:
        raise refuse(f"the comment needs exactly two fence lines (one json block), found {len(fences)}")
    blocks = [body for _, body in re.findall(
        r"^(```|~~~)json[ \t]*\r?\n(.*?)^\1[ \t]*\r?$", text, re.M | re.S)]
    if len(blocks) != 1:
        raise refuse(f"the comment needs exactly one fenced json block, found {len(blocks)}")
    try:
        record = json.loads(blocks[0])
    except ValueError as exc:
        raise refuse(f"the json block does not parse ({exc})") from None
    if not isinstance(record, list):
        raise refuse("the json block is not a list")
    seen: set[str] = set()
    for number, entry in enumerate(record, start=1):
        if not isinstance(entry, dict):
            raise refuse(f"entry {number} is not an object")
        for field in _RESIDUAL_FIELDS:
            value = entry.get(field)
            if not isinstance(value, str) or not value.strip():
                raise refuse(f"entry {number} has no non-empty string {field!r}")
        if not re.fullmatch(r"https://github\.com/\S+", entry["ruling"]):
            raise refuse(f"entry {number}'s ruling is not an https://github.com/ URL")
        path = entry["path"]
        if ":" in path or path.startswith("./") or path.startswith("/"):
            raise refuse(f"entry {number}'s path {path!r} is not a bare repo path "
                         "(no `:`, no leading `./` or `/`)")
        if not re.fullmatch(r"RR\d+", entry["id"]):
            raise refuse(f"entry {number}'s id {entry['id']!r} is not RR<n>")
        if entry["id"] in seen:
            raise refuse(f"id {entry['id']!r} appears twice")
        seen.add(entry["id"])
    return record


def apply_residuals(findings: list, record: list[dict]) -> tuple[list[dict], list[tuple[dict, str]]]:
    """harmonic-forge#1836 AC3: dismiss a finding that cites a ruled residual by
    id AND sits in that residual's file, whatever its source. Anything short of
    both leaves the finding a survivor (failure direction: toward survivor).
    Returns (matched, unmatched citations)."""
    by_id = {entry["id"]: entry for entry in record}
    matched: list[dict] = []
    unmatched: list[tuple[dict, str]] = []
    for finding in findings:
        if not isinstance(finding, dict) or str(finding.get("dismissed") or "").strip():
            continue
        if finding.get("residual") is not None and not isinstance(finding["residual"], str):
            unmatched.append((finding, "non-string id"))
            continue
        cited = str(finding.get("residual") or "").strip()
        if not cited:
            continue
        entry = by_id.get(cited)
        if entry is None:
            unmatched.append((finding, "unknown id"))
            continue
        anchor = str(finding.get("anchor") or "").strip()
        if not _ANCHOR.fullmatch(anchor):
            # Not one `file:line` token: left for require_wellformed_anchors
            # to refuse, never dismissed on the first path it happens to name.
            unmatched.append((finding, "malformed anchor"))
            continue
        # Preclose pass 1 finding 4: the path is everything before the final
        # `:line`, so a comma-joined anchor naming a second file never equals it.
        if anchor.rsplit(":", 1)[0] != entry["path"]:
            unmatched.append((finding, "other file"))
            continue
        finding["dismissed"] = f"ruled residual {cited}: {entry['ruling']}"
        finding["residual_match"] = cited
        matched.append(finding)
    return matched, unmatched


def load_pass_findings(args: argparse.Namespace) -> tuple[list, list[dict], list[tuple[dict, str]]]:
    """The findings a pass counts: `--findings`, with ruled residuals applied
    when `--residuals-url` names the record (harmonic-forge#1836). The one
    place residuals are applied, so `--gate` and `--complete` count the same
    panel survivors."""
    findings = load_findings(args.findings)
    url = getattr(args, "residuals_url", None)
    if not url:
        cited = [str(finding.get("anchor") or "<missing anchor>") for finding in findings
                 if isinstance(finding, dict) and str(finding.get("residual") or "").strip()]
        if cited:
            print(f"residual cited with no --residuals-url: {', '.join(cited)} "
                  "(counted as survivors)")
        return findings, [], []
    comment = fetch_issue_comment(registered_repo(args.repo), args.issue, url, "--residuals-url")
    matched, unmatched = apply_residuals(findings, parse_residuals(comment.get("body")))
    return findings, matched, unmatched


def require_mechanisms(findings: list) -> None:
    """At completion only, every survivor names the approach that failed."""
    missing = [str(finding.get("anchor") or "<missing anchor>")
               for finding in surviving_findings(findings)
               if not isinstance(finding.get("mechanism"), str)
               or not finding["mechanism"].strip()]
    if missing:
        raise SystemExit("preclose-check: surviving findings need a non-empty mechanism: "
                         + ", ".join(missing))


def read_reverify(path: str) -> tuple[str, object]:
    """`("ok", parsed JSON)` or `("error", exception)` for a `--reverify` file.
    `complete` reads it once and hands the result to both the refusal and the
    shadow, so a one-shot stream is never read twice (harmonic-forge#1767 pass 2)."""
    try:
        return "ok", json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        return "error", exc


def require_shadow_inputs(findings: list, prior: dict | None, head_sha: str, reforge: bool,
                          reverify_path: str | None, *, preread: tuple | None = None) -> None:
    """harmonic-forge#1767: at completion, the stop-rule shadow gets the inputs
    it decides on, or a stated reason each one is unavailable. Every survivor,
    panel or cross-family, carries a well-formed `repro` or a non-empty
    `repro_unavailable`, and a `threat` of good-faith or hostile-author. Every
    anchor this epoch still owes (`preclose_passes.prior_blocking`) has a
    `--reverify` entry at this head: a command with its exit status, or
    `unavailable` with a reason. Refuses before anything is recorded."""
    problems = shadow_input_problems(findings, prior, head_sha, reforge, reverify_path,
                                     preread=preread)
    if problems:
        raise SystemExit("preclose-check: --complete: the stop-rule shadow's inputs are missing "
                         "(harmonic-forge#1767). Nothing recorded.\n  "
                         + "\n  ".join(problems))


def shadow_input_problems(findings: list, prior: dict | None, head_sha: str | None, reforge: bool,
                          reverify_path: str | None, *, preread: tuple | None = None) -> list[str]:
    """Each missing shadow input, one line each. With no ``head_sha`` the owed
    anchors are not judged: they are owed at a head."""
    problems = []
    for finding in surviving_findings(findings):
        anchor = str(finding.get("anchor") or "<missing anchor>")
        if not (preclose_passes._wellformed_repro(finding.get("repro"))
                or preclose_passes.repro_unavailable(finding)):
            problems.append(f"{anchor}: no repro {{command, reproduced, exit_status, ran_at_sha}} "
                            "and no repro_unavailable reason")
        threat = finding.get("threat")
        if not isinstance(threat, str) or threat not in preclose_passes.THREAT_MODELS:
            problems.append(f"{anchor}: threat is {finding.get('threat')!r}, not one of "
                            f"{'|'.join(sorted(preclose_passes.THREAT_MODELS))}")
    owed = preclose_passes.prior_blocking(prior, reforge) if head_sha else []
    if owed:
        reverify = None
        if reverify_path:
            kind, value = preread if preread is not None else read_reverify(reverify_path)
            if kind == "ok":
                reverify = value
            else:
                problems.append(f"--reverify {reverify_path} is unreadable: {value}")
            if reverify is not None and not isinstance(reverify, list):
                problems.append(f"--reverify {reverify_path} is not a JSON list")
                reverify = None
        status = preclose_passes.reverify_status(reverify, head_sha)
        missing = [anchor for anchor in owed if anchor not in status]
        if missing:
            problems.append(
                f"--reverify has no entry with head {head_sha} for {len(missing)} owed anchor(s): "
                + ", ".join(repr(a) for a in missing)
                + ". Give each {anchor, command, exit_status, head} (the finding's regression "
                  "test, run at this head) or {anchor, unavailable: <reason>, head}")
    return problems


def require_wellformed_anchors(findings: list) -> None:
    """harmonic-forge#1047: a non-dismissed finding with a scenario and a
    non-empty anchor that is not one `file:line` token would be silently
    dropped by `surviving_findings` (fail-open). Refuse instead, naming each."""
    bad = [anchor for finding in findings if isinstance(finding, dict)
           and not str(finding.get("dismissed") or "").strip()
           and str(finding.get("scenario") or "").strip()
           and (anchor := str(finding.get("anchor") or "").strip())
           and not _ANCHOR.fullmatch(anchor)]
    if bad:
        raise SystemExit(
            "preclose-check: these finding anchors are not a single `path:line` (or "
            "`path:line-line`) token, so the finding would be dropped as unanchored: "
            + "; ".join(repr(a) for a in bad)
            + ". Split each into one finding per anchor, or move the extra locations "
              "into the scenario. Nothing recorded.")


FINDING_SOURCES = ("panel", "cross-family")


def require_sources(findings: list, post_verdict: bool = False) -> None:
    """harmonic-forge#1419: a finding's `source` is exactly `panel` or
    `cross-family` (case-sensitive); a missing key is `panel`. A post-verdict
    finding is the cross-family refuter's by definition, so there `source` is
    optional and, if present, must be `cross-family`. Anything else would move
    a survivor into or out of the gate's count unseen, so it refuses."""
    allowed = ("cross-family",) if post_verdict else FINDING_SOURCES
    bad = [f"{str(finding.get('anchor') or '<missing anchor>')} (source={finding['source']!r})"
           for finding in findings if isinstance(finding, dict) and "source" in finding
           and not (isinstance(finding["source"], str) and finding["source"] in allowed)]
    if bad:
        raise SystemExit(
            "preclose-check: finding `source` must be exactly "
            + " or ".join(repr(a) for a in allowed)
            + (" (or omitted)" if post_verdict else " (omitted means 'panel')")
            + ": " + "; ".join(bad) + ". Nothing recorded.")


def gate_decision(args: argparse.Namespace,
                  findings: list | None = None) -> tuple[bool, str, int, list[str]]:
    # harmonic-forge#1419 sticky-wicket PATCH: --complete passes its one validated
    # load; only the standalone --gate reads the file here. harmonic-forge#1836:
    # through load_pass_findings, so ruled residuals leave the panel count here
    # exactly as they do at --complete.
    if findings is None:
        findings, matched, _ = load_pass_findings(args)
        args.residual_dismissed = len(matched)  # gate() prints it
    require_sources(findings)
    # harmonic-forge#1419: silence of the PANEL is the trigger; a cross-family
    # survivor recorded in the same file must not flip it after the branch ran.
    surviving = len(surviving_findings(findings, "panel"))
    reasons = blast_radius(changed_files(args.base, args.head))
    required, why = cross_family_gate(surviving, reasons, args.cross_family)
    cross = sum(1 for finding in findings
                if isinstance(finding, dict) and finding.get("source") == "cross-family")
    if cross:
        why += f" ({cross} cross-family finding(s) present; they do not affect the gate)"
    if imc_forced(registered_repo(args.repo), args.issue):
        # harmonic-forge#895: forced whenever the receipt exists, not while it
        # is live -- keyed on liveness, it would invert at expiry.
        required, why = True, "IMC waiver receipt exists (R-0384) — cross-family forced"
    return required, why, surviving, reasons


def gate(args: argparse.Namespace) -> int:
    """Print whether this pass takes the cross-family branch. Writes nothing
    beyond the receipt-dir writability probe, which leaves no file."""
    require_writable(receipt_dir())
    repo = registered_repo(args.repo)
    required, why, surviving, _ = gate_decision(args)
    print(f"preclose-check cross-family gate: {'REQUIRED' if required else 'not triggered'}")
    print(f"  surviving panel findings: {surviving}")
    print(f"  residual-dismissed: {getattr(args, 'residual_dismissed', 0)}")
    print(f"  reason: {why}")
    print()
    if required:
        print("Take the branch exactly as rules/cross-family-review.md states -- it is the whole")
        print("mechanism, and nothing here restates it. It is part of this ONE pass, not a second")
        print("round. Then paste the label cross_family_provenance.py prints for its envelope.")
        print("The cross-family command MUST use --out <envelope path>; stdout alone is not a receipt.")
    else:
        print("Record the not-triggered label: cross_family_provenance.py --not-triggered")
        print("(rules/cross-family-review.md, Provenance).")
        print("If a cross-family call ran anyway, record it with --envelope <path> instead (run though not required).")
    print()
    print("Then run the pass with --dry-run added: it names every missing or mismatched input and")
    print("records nothing. The real command needs that clean dry run. The label is computed from")
    print("the envelope, never typed:")
    tail = ("--envelope <envelope path>" if required
            else "--not-triggered") + \
        " --own-model <your session's model> --panel-tokens <sum> --panel-ms <ms>"
    rest = (f"--repo {repo} --issue {args.issue} --complete --findings {shlex.quote(args.findings)} "
            f"--threat-model <good-faith|hostile-author> {tail}"
            + (" --cross-family" if args.cross_family else "")
            # Preclose pass 1 finding 3: --complete must count what --gate counted.
            + (f" --residuals-url {shlex.quote(args.residuals_url)}"
               if getattr(args, "residuals_url", None) else "")
            # Sticky-wicket P6: and the same refs --gate reviewed.
            + (f" --base {shlex.quote(args.base)}"
               if getattr(args, "base", "origin/main") != "origin/main" else "")
            + (f" --head {shlex.quote(args.head)}"
               if getattr(args, "head", "HEAD") != "HEAD" else ""))
    for flag in (" --dry-run", ""):
        if not flag:
            print("Once it is clean, record the pass:")
        print(f'  python3 "${{HARMONIC_FORGE_ROOT:-$HOME/harmonic-forge}}/tools/gh/preclose_check.py" '
              f"{rest}{flag}")
    if required:
        print("  (add --cross-family-ms <ms> only for a legacy envelope with no duration_ms;")
        print("   the measured duration is recorded otherwise, harmonic-forge#1422)")
    print()
    print(NOT_A_GATE)
    return 0


def _repo_key(repo: str) -> str:
    """Normalize `repo` to the SAME filesystem-key form regardless of
    casing. GitHub repo slugs are case-insensitive, but nothing upstream of
    this function guarantees a caller always passes the manifest's
    canonical casing -- `preclose_check.py --repo` goes through
    `registered_repo()`'s fixed casing, but a merge-time reader can resolve
    `repo` from a raw `--repo` flag or `gh repo view`'s own casing.
    Preclose finding: without this, a case mismatch between the write and
    read paths silently keys two different receipt files for the same
    repo, producing a permanent deny loop -- the receipt exists, but never
    under the name the reader looks for."""
    return repo.strip().lower().replace("/", "_")


def receipt_path(repo: str, issue: int) -> Path:
    return receipt_dir() / f"{_repo_key(repo)}_{issue}.json"


def enrollment_path(repo: str, issue: int) -> Path:
    """harmonic-forge#890: the issue's append-only panel-arm decisions."""
    return receipt_dir() / f"{_repo_key(repo)}_{issue}.enrollment.jsonl"


@contextmanager
def receipt_lock(repo: str, issue: int):
    """Serialize an issue's full receipt read-check-write transaction."""
    directory = receipt_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{_repo_key(repo)}_{issue}.lock"
    with path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def serialized_receipt(function):
    @functools.wraps(function)
    def locked(args: argparse.Namespace):
        defects = _defects(args)
        defects.check("receipt store", lambda: require_writable(receipt_dir()))
        repo = defects.check("--repo", lambda: registered_repo(args.repo))
        if repo is None or "receipt store" in defects.failed:
            return function(args)  # only a --dry-run gets here, and it writes nothing
        with receipt_lock(repo, args.issue):
            return function(args)
    return locked


def read_receipt(path: Path) -> dict | None:
    """A receipt that cannot be read is no receipt.

    Deliberately fails toward re-reviewing rather than toward refusing or
    crashing: an unreadable file must never make an issue permanently
    un-checkable, and a corrupt one must never be mistaken for a completed pass.
    """
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def find_receipt(repo: str, issue: int) -> dict | None:
    """The issue's receipt: the record on GitHub first, the local file as its
    cache (harmonic-forge#1869). The local one is used when it is newer than
    the record, when there is no record, and when GitHub cannot be read. With
    neither, an unreadable record raises `preclose_record.RecordUnreadable`,
    because None means that no pass has run. A record that is there and is not
    this issue's receipt always raises."""
    local = local_receipt(repo, issue)
    try:
        record = preclose_record.latest(repo, issue)
    except preclose_record.RecordMalformed:
        raise
    except preclose_record.RecordUnreadable:
        if local is None:
            raise
        return local
    if record is None or (local is not None and preclose_record.local_wins(local, record)):
        return local
    if local is None and not _PROBING:
        _cache_record(receipt_path(repo, issue), record)
    return record


def prior_receipt(repo: str, issue: int) -> dict | None:
    """`find_receipt` for a step that records one: refused whenever GitHub is
    unreadable, a local file or not, because the step posts what it builds on
    and a stale file would become the newest record (harmonic-forge#1869)."""
    try:
        preclose_record.latest(repo, issue, tries=preclose_record.TRIES)
        return find_receipt(repo, issue)
    except preclose_record.RecordUnreadable as exc:
        raise SystemExit(f"preclose-check: {exc} Nothing recorded (harmonic-forge#1869).") from None


def _cache_record(path: Path, record: dict) -> None:
    """Write the local file from the record, only when there is none: a hook
    reads without the receipt lock, so it never replaces a file. Best effort."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=path.parent, suffix=".tmp") as handle:
            json.dump(record, handle, indent=2)
            handle.flush()
            os.link(handle.name, path)
    except OSError:
        return


def local_receipt(repo: str, issue: int) -> dict | None:
    """The user-level receipt for `repo`#`issue`, or the pre-#778
    repo-anchored one if the user-level store has nothing -- one release's
    fallback, never a second write target: every write still goes only to
    `receipt_dir()` (`write_receipt`), so this fallback drains on its own as
    old receipts age out rather than needing a migration step."""
    receipt = read_receipt(receipt_path(repo, issue))
    if receipt is not None:
        return receipt
    try:
        legacy_path = legacy_receipt_dir() / f"{_repo_key(repo)}_{issue}.json"
    except SystemExit:
        return None
    return read_receipt(legacy_path)


def local_patch_id(base: str, head: str, dots: str = "...") -> str | None:
    """`git patch-id --verbatim` of `base...head` (harmonic-forge#834 AC1), or
    of `base..head` when the caller needs exactly base's descendants (#838).

    The rendering is pinned (context, prefixes, external diff and textconv
    off, renames on) so a local `diff.*` setting cannot make it differ from
    the `gh pr diff` rendering the merge hook hashes."""
    diff = run("git", "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "diff",
               "--no-ext-diff", "--no-textconv", "--no-color", "-U3", "-M",
               "--src-prefix=a/", "--dst-prefix=b/", f"{base}{dots}{head}").stdout
    return preclose_passes.patch_id(diff)


def current_branch() -> str | None:
    name = run("git", "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    return name if name and name != "HEAD" else None


def local_change_identity(main_ref: str, head: str) -> dict:
    """harmonic-forge#1077: the change identity of `head` in this checkout,
    its merge base taken against `main_ref` (`--base`, default origin/main)."""
    try:
        return preclose_passes.change_identity(None, head, main_ref)
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"preclose-check: cannot compute the change identity of {head!r} "
                         f"against {main_ref!r}: {exc}") from None


def check_pass_cap(repo: str, issue: int, head_sha: str, main_ref: str, force: bool,
                   reforge: bool = False) -> None:
    """harmonic-forge#834: at most two passes per issue, and a clean replay of
    a reviewed head (a rebase) is not a new pass (#1077: by change identity,
    never patch-id). Replaces the old per-SHA check, which re-armed on every
    head change and so allowed unbounded passes."""
    if force and not reforge:
        receipt = prior_receipt(repo, issue)
        reason = preclose_passes.refusal(receipt, head_sha, None, main_ref, reforge, force,
                                         repo=repo, issue=issue)
        if reason:
            raise SystemExit(f"preclose-check: {repo}#{issue} at {head_sha[:12]}: {reason}")
        # harmonic-forge#838 AC5: the operator's --force still needs the
        # post-verdict check in the sticky-wicket case.
        reason = preclose_passes.post_verdict_refusal(receipt, head_sha, repo, issue, main_ref)
        if reason:
            raise SystemExit(f"preclose-check: {repo}#{issue} at {head_sha[:12]}: {reason}")
        return
    reason = preclose_passes.refusal(prior_receipt(repo, issue), head_sha, None, main_ref, reforge,
                                     force, repo=repo, issue=issue)
    if reason:
        raise SystemExit(f"preclose-check: {repo}#{issue} at {head_sha[:12]}: {reason}")


def kill_receipt_ok(repo: str, issue: int, head_sha: str, main_ref: str) -> bool:
    """The independent kill-check receipt must cover this change (#1077)."""
    import kill_check  # Lazy: kill_check reuses this module's receipt helpers.
    return kill_check.covering_receipt(repo, issue, head_sha, main_ref=main_ref)


#: Why the last recorded step is not on GitHub, or None (harmonic-forge#1869).
_UNPOSTED: str | None = None


def write_receipt(repo: str, issue: int, head_sha: str, size: int, status: str,
                  extra: dict | None = None, post: bool = True) -> Path:
    """Atomic, so an interrupted write cannot leave a half-file behind.

    `extra` carries the cross-family half (harmonic-forge#701) in the SAME
    receipt, under the same key -- one pass is one receipt, whichever families
    it used (AC3).

    On a home repo the local file is written first, marked as not posted, so a
    crash keeps the step. Then the whole receipt is posted on the issue and the
    mark is cleared (harmonic-forge#1869). A failed post never raises, because
    the step is recorded: `main` reports it and exits non-zero. `post=False` is
    the plan's: it records no review, so its mark stays for the next step.
    """
    global _UNPOSTED
    directory = receipt_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = receipt_path(repo, issue)
    # harmonic-forge#826: one receipt per issue is overwritten by each pass,
    # so the previous pass is archived first -- best-effort, because the new
    # receipt is what the merge guard reads and must always be written.
    _archive_previous_receipt(path, repo)
    payload = {"repo": repo, "issue": issue, "reviewed_sha": head_sha,
               "refuters": size, "status": status, **(extra or {})}
    payload.pop(preclose_record.MARK, None)
    if not preclose_record.enabled(repo):
        return _replace_json(path, payload)
    _replace_json(path, {**payload, preclose_record.MARK: True})
    if post:
        _UNPOSTED = preclose_record.publish(repo, issue, payload)
        if _UNPOSTED is None:
            # The mark only makes the local copy win over an equal record.
            with contextlib.suppress(OSError):
                _replace_json(path, payload)
    return path


def _replace_json(path: Path, payload: dict) -> Path:
    handle = tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, suffix=".tmp")
    try:
        json.dump(payload, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    finally:
        handle.close()
    os.replace(handle.name, path)
    return path


def _archive_previous_receipt(path: Path, repo: str) -> None:
    if not path.exists():
        return
    try:
        telemetry = str(Path(__file__).resolve().parent.parent / "telemetry")
        if telemetry not in sys.path:
            sys.path.insert(0, telemetry)
        import archive  # noqa: PLC0415
        archive.archive("preclose-receipts",
                        [json.loads(path.read_text(encoding="utf-8"))],
                        origin=archive.origin_for_repo(repo))
    except Exception:
        return


def _require_repo_and_head(repo: str, args: argparse.Namespace) -> str:
    _require_origin(repo, args)
    return _resolve_head(args)


def _require_origin(repo: str, args: argparse.Namespace) -> None:
    """Shared by plan() and complete() -- harmonic-forge#704 preclose finding:
    complete() originally had neither guard, so a wrong-cwd cross-repo call
    (a receipt minted under the wrong repo's .claude/cache/preclose/, leaving
    the actually-reviewed repo's one-pass rule silently disarmed) or an
    unresolvable --head (a fake sha that no later check could ever match --
    see the returncode check below) both wrote a confident 'status: complete'
    receipt anyway. #704 turns this from a latent single-repo bug into a live
    one by making one script, with --repo required, serve every consuming repo.
    """
    actual = origin_repo()
    # harmonic-forge#704 preclose finding: `if actual and ...` treated "no
    # origin remote at all" (a fork clone using `upstream`, a worktree off a
    # bare/mirror clone, a renamed-remote CI checkout) as "no objection" and
    # skipped the check entirely -- unreachable in practice while --repo
    # defaulted to vitalharmony/hrse and the script lived only inside HRSE2,
    # but AC4's required --repo plus one platform copy invoked from arbitrary
    # repos makes an unrecognized-remote checkout ordinary traffic, not an
    # edge case. Cannot-decide is refused, exactly like a real mismatch --
    # never silently treated as a pass.
    if actual != repo and not args.allow_repo_mismatch:
        reason = (f"this checkout's origin is {actual}" if actual
                   else "this checkout has no `origin` remote to compare against")
        raise SystemExit(
            f"preclose-check: --repo says {repo} but {reason}.\n"
            "The diff would be read from this checkout while the receipt was filed under "
            "another repo -- one issue number, two repos, one receipt. Run from the repo "
            "being reviewed, or pass --allow-repo-mismatch deliberately."
        )


def _resolve_head(args: argparse.Namespace) -> str:
    resolved = run("git", "rev-parse", args.head)
    head_sha = resolved.stdout.strip()
    # `git rev-parse <bad-ref>` echoes the literal argument back to stdout even
    # on failure (exit 128) -- an emptiness check alone never fires, so an
    # unresolvable --head silently passed through as a fake "sha" (harmonic-forge#704
    # preclose finding, second-run/fail-direction lenses).
    if resolved.returncode or not head_sha:
        raise SystemExit(f"preclose-check: cannot resolve --head {args.head!r}")
    # harmonic-forge#778 preclose finding: a string that merely LOOKS like a
    # full 40-hex SHA is a valid `git rev-parse` argument -- it is echoed back
    # verbatim with exit 0 even when no such object exists in this repo. The
    # check above only rejects an unresolvable ref/short-hash; it never
    # confirmed the resolved SHA is a real, reachable commit. `--complete
    # --head <any 40 hex chars>` would otherwise mint a "complete" receipt for
    # a commit that was never read, let alone reviewed -- a merge authorized
    # with zero refuters and no diff.
    verified = run("git", "cat-file", "-e", f"{head_sha}^{{commit}}")
    if verified.returncode:
        raise SystemExit(
            f"preclose-check: {head_sha!r} does not resolve to a commit object "
            f"in this checkout -- refusing to write a receipt for a SHA that "
            f"was never actually read.")
    return head_sha


def _require_branch_head(head_sha: str, base_ref: str, mode: str) -> None:
    """harmonic-forge#1646: refuse a head with no diff against the base.

    F1532's pass 1 was recorded from the main checkout: `--head` defaults to
    `HEAD` in the cwd, so `--complete` stored main's own head as the reviewed
    head. `--plan` refuses an empty diff; `--complete` and `--post-verdict`
    had no such check. A head that is the base or an ancestor of it is that
    wrong-checkout state. Cannot-decide fails closed and records nothing.
    """
    try:
        done = preclose_passes.run_git(None, "merge-base", "--is-ancestor", head_sha, base_ref,
                                       timeout=30)
        code = done.returncode
    except (OSError, subprocess.SubprocessError):
        code = None
    if code == 1:
        return
    if code == 0:
        raise SystemExit(
            f"preclose-check: {mode}: the head {head_sha[:12]} has no diff against {base_ref} "
            "(it is that commit or an ancestor of it). This usually means the command ran from "
            "the wrong checkout; run it from the issue's implementation worktree, or pass "
            "--head <branch head>. Nothing recorded.")
    raise SystemExit(
        f"preclose-check: {mode}: cannot tell whether {head_sha[:12]} has a diff against "
        f"{base_ref} (git merge-base --is-ancestor did not answer). Nothing recorded.")


@serialized_receipt
def plan(args: argparse.Namespace) -> int:
    # F783 preclose finding: plan is the first step and its output is the
    # instruction to spend a panel, so it must refuse before printing any.
    require_writable(receipt_dir())
    repo = registered_repo(args.repo)
    head_sha = _require_repo_and_head(repo, args)
    if args.allow_dirty:
        imc_refusal(repo, args.issue, "--allow-dirty")
    if args.force:
        imc_refusal(repo, args.issue, "--force")
    if getattr(args, "reforge", False):
        imc_refusal(repo, args.issue, "--reforge")
    held = imc_waiver.waiver_receipt(repo, args.issue)
    if held is not None and not imc_waiver.waiver_satisfied(held):
        raise SystemExit(
            f"preclose-check: {repo}#{args.issue} holds an IMC waiver receipt that is not "
            f"recorded (status {held.get('status', 'unreadable')!r}): the waiver comment never "
            "confirmed. Re-run `python3 tools/gh/imc_waiver.py record` under a live IMC line.")
    unmatched = imc_waiver.unmatched_hook_record(repo, args.issue)
    if unmatched is not None:
        raise SystemExit(
            f"preclose-check: {repo}#{args.issue} holds a live IMC hook record (granted "
            f"{local_time(unmatched.get('granted_at'))}) but no matching waiver receipt. Record the waiver "
            f"on the issue first: python3 tools/gh/imc_waiver.py record --key "
            f"{unmatched.get('key')}")
    check_pass_cap(repo, args.issue, head_sha, args.base, args.force,
                   getattr(args, "reforge", False))
    if args.force:
        # After the cap's own refusals, so a force that is wrong for another
        # reason still says so. Plan checks; only complete consumes (#1169).
        # A reforge needs its own reforge grant (harmonic-forge#1174).
        require_force_grant(repo, args.issue, head_sha,
                            "reforge" if getattr(args, "reforge", False) else "plain")
    if not args.force and not kill_receipt_ok(repo, args.issue, head_sha, args.base):
        raise SystemExit(
            f"preclose-check: no passing kill-check receipt covers {repo}#{args.issue} "
            f"at {head_sha[:12]}. Run: mise run kill-check -- run --repo {repo} "
            f"--issue {args.issue} --checks <file>")

    files = changed_files(args.base, args.head)
    dirty = uncommitted_files()
    dirty_blast = blast_radius(dirty)
    if dirty and not args.allow_dirty:
        # Found by three refuters against this very change: the committed range
        # cannot see a working tree, so a partially-committed change is reviewed
        # with the high-blast half invisible, and a wholly-uncommitted one reads
        # as "nothing to review".
        detail = "\n".join(f"    - {reason}" for reason in dirty_blast) or "    (no high-blast paths among them)"
        raise SystemExit(
            f"preclose-check: {len(dirty)} uncommitted/untracked path(s) -- the refuters review a "
            f"committed diff, so these would be invisible to them and to the panel sizing:\n{detail}\n"
            "Commit the work first. --allow-dirty proceeds anyway, reviewing only what is committed."
        )
    if not files:
        raise SystemExit(f"preclose-check: {args.base}...{args.head} changes nothing -- nothing to review.")

    reasons = blast_radius(files)
    # One tier for the size and the label (#889 post-verdict check): a re-plan
    # without --tier sizes the panel at the tier the last pass was sized at,
    # and records that same tier, so the event never names a tier the panel
    # was not sized at.
    prior = prior_receipt(repo, args.issue)
    tier = args.tier or preclose_passes.last_tier(prior)
    size, why = panel_size(reasons, tier, lines=changed_lines(args.base, args.head),
                           dirty=bool(dirty))
    enrollment_file = enrollment_path(repo, args.issue)
    enrollment, new_event = preclose_enrollment.decide(
        enrollment_file, receipt_dir(), repo, args.issue, getattr(args, "arm", None) or "auto",
        getattr(args, "re_enroll", None), str(getattr(args, "arm_reason", None) or "").strip(), head_sha)
    if _PROBING:
        # harmonic-forge#1938: `decide` writes nothing; the panel print is the stop.
        raise ProbeStop(f"plan would print a {size}-refuter panel here")

    print(f"preclose-check plan for {repo}#{args.issue}")
    print(f"  diff:     {args.base}...{args.head} @ {head_sha[:12]} ({len(files)} files)")
    print(f"  refuters: {size} — {why}")
    if reasons:
        print("  blast radius:")
        for reason in reasons:
            print(f"    - {reason}")
    print("  lenses:")
    for lens in list(LENSES)[:size]:
        print(f"    - {lens}")
    arm = enrollment["arm"]
    print(f"  arm:      {preclose_enrollment.label(enrollment)} ({preclose_enrollment.note(enrollment)})")
    if arm == "workflow":
        # Resolved SHAs, never ref names (#890 preclose pass 1): the workflow
        # may run in another checkout, where `origin/main...HEAD` is empty.
        invocation = {"repo": repo, "issue": args.issue,
                      "base": _merge_base(args.base, args.head) or args.base, "head": head_sha,
                      "lenses": list(LENSES)[:size]}
        print(f'  Workflow name: "preclose-panel" args: {json.dumps(invocation)}')
    print()
    print("Spawn one FRESH-CONTEXT preclose-inspection agent per lens. Never a fork:")
    print("a fork inherits the reasoning that produced the defect. Give each only the")
    print("issue's acceptance criteria, the diff, the repo, and the issue's newest")
    print("`## Ruled residuals` comment verbatim (if any).")
    print()
    print("Discard any finding without a file:line-anchored concrete failure scenario.")
    print("Post ALL surviving findings verbatim to the issue, plus every dismissed")
    print("finding with the reason it was dismissed -- that is what makes this")
    print("auditable by the operator instead of another Lane 1 self-report.")
    print()
    print("When the panel has actually run, write its findings to a JSON list of")
    print("{anchor, scenario, mechanism} objects and evaluate the cross-family gate")
    print("(mechanism is required on survivors at --complete only):")
    print(f'  python3 "${{HARMONIC_FORGE_ROOT:-$HOME/harmonic-forge}}/tools/gh/preclose_check.py" '
          f"--repo {repo} --issue {args.issue} --gate --findings <file>")
    print()
    print(NOT_A_GATE)
    # harmonic-forge#834: a planned receipt overwrites the complete one, so
    # it must carry the pass history forward or the count would reset.
    # The tier the panel was sized at, so --complete (which is not given
    # --tier in the documented flow) labels its event with it (#889).
    # harmonic-forge#1711: --complete refuses a findings file older than this.
    # A re-plan at the same head (after a crash or compaction) keeps the first
    # plan's time, so the panel's findings written between the two plans are
    # not refused.
    # A re-plan of a pre-#1711 planned receipt at the same head stays a legacy
    # receipt with no time (pass-1 cluster PATCH, mechanism B): a fresh time
    # there would refuse the findings this pass already wrote.
    planned_at: str | None = datetime.now(timezone.utc).isoformat()
    if (isinstance(prior, dict) and prior.get("status") == "planned"
            and preclose_passes.reviewed_head(prior) == head_sha):
        kept = prior.get("planned_at")
        planned_at = kept if isinstance(kept, str) else None
    extra = {**preclose_passes.carried(prior), "tier": tier or "unset"}
    extra.pop("planned_at", None)
    if planned_at is not None:
        extra["planned_at"] = planned_at
    write_receipt(repo, args.issue, head_sha, size, status="planned", extra=extra, post=False)
    if new_event:
        preclose_enrollment.append(enrollment_file, new_event)
    return 0


def _merge_base(base: str, head: str) -> str | None:
    """The commit the three-dot diff `base...head` is taken from."""
    try:
        done = preclose_passes.run_git(None, "merge-base", base, head, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() or None if done.returncode == 0 else None


def stop_rule_shadow(args: argparse.Namespace, findings: list, prior: dict | None,
                    head_sha: str, reforge: bool = False) -> dict:
    """harmonic-forge#1189 AC3: the stop-rule shadow, computed so that nothing
    in it can change an exit code, a refusal or a printed line. `--reverify` is
    read and parsed only here, after the cap check and the grant reservation."""
    threat_model = getattr(args, "threat_model", None)
    # harmonic-forge#1767 pass 1: an error shadow still names this pass's
    # survivors and the anchors it owed, so a failure here never drops them
    # from the next pass's owed set.
    # Each source is collected on its own (pass 2), so a bad prior receipt
    # never drops this pass's survivors.
    anchors: list = []
    with contextlib.suppress(Exception):
        anchors += [str(f.get("anchor")) for f in surviving_findings(findings) if f.get("anchor")]
    with contextlib.suppress(Exception):
        anchors += preclose_passes.prior_blocking(prior, reforge)
    try:
        reverify = None
        if getattr(args, "reverify", None):
            kind, value = getattr(args, "reverify_read", None) or read_reverify(args.reverify)
            if kind != "ok":
                return preclose_passes.shadow_error("reverify-unparseable", threat_model, anchors)
            reverify = value
            if not isinstance(reverify, list):
                return preclose_passes.shadow_error("reverify-unparseable", threat_model, anchors)
        return preclose_passes.stop_rule_shadow(
            surviving_findings(findings), threat_model,
            preclose_passes.prior_blocking(prior, reforge), reverify, head_sha)
    except Exception as exc:  # noqa: BLE001 - the shadow never decides
        return preclose_passes.shadow_error(f"shadow-error:{type(exc).__name__}", threat_model,
                                            anchors)


def emit_shadow(repo: str, issue: int, head_sha: str, shadow: dict, labels: dict, ts: str) -> None:
    """harmonic-forge#1189 AC4: one ``preclose.stoprule.shadow`` event per
    recorded decision. Ids and counts only (ADR-009). Never fails the pass."""
    try:
        telemetry = str(Path(__file__).resolve().parent.parent / "telemetry")
        if telemetry not in sys.path:
            sys.path.insert(0, telemetry)
        import archive  # noqa: PLC0415
        import emit as telemetry_emit  # noqa: PLC0415
        origin = archive.origin_for_repo(repo)
        counts: dict[str, int] = {}
        for reason in shadow.get("reasons", []):
            key = "n_" + str(reason.get("class")).replace("-", "_")
            counts[key] = counts.get(key, 0) + 1
        attrs = {**labels, "decision": shadow.get("decision"), "rule_version": shadow.get("rule_version"),
                 "threat_model": shadow.get("threat_model") or "none", **counts}
        event = {
            "ts": ts, "source": "advisory", "repo": repo, "issue": issue, "sha": head_sha,
            "account": origin.account, "org": origin.org, "actor": "advisory:preclose-inspection",
            "event_type": "preclose.stoprule.shadow", "subject_kind": "preclose-shadow",
            "subject_id": f"{repo}#{issue}@{head_sha[:12]}#{labels.get('site')}{labels.get('pass', '')}",
            "provenance": "manual", "attrs": attrs,
        }
        result = telemetry_emit.emit([event])
        if result.get("rejected"):
            print(f"preclose-check: shadow telemetry rejected: {result['rejected']}", file=sys.stderr)
    except KeyboardInterrupt:
        raise
    except BaseException as exc:  # noqa: BLE001 - telemetry never changes the outcome
        print(f"preclose-check: shadow telemetry not written: {type(exc).__name__}: {exc}",
              file=sys.stderr)


def _probe_blockers(repo: str, issue: int, head_sha: str, reforge: bool, blocking: list[str],
                    unmatched: list[tuple[dict, str]]) -> None:
    """harmonic-forge#1880: a forced pass that leaves a hostile-author survivor
    records a head the merge gate still refuses (harmonic-forge#1330). The
    grant's head check runs first, so it is still reported. A plain probe then
    refuses, so no FORCE line is handed over; a reforge probe only names them,
    because only a reforge FORCE line can record that first review."""
    require_force_grant(repo, issue, head_sha, "reforge" if reforge else "plain")
    if not blocking:
        return
    missed = {str(finding.get("anchor")): f"cites {str(finding.get('residual')).strip()}: {why}"
              for finding, why in unmatched}
    for anchor in blocking:
        note = f" ({missed[anchor]})" if anchor in missed else ""
        print(f"preclose-check: force-probe: blocks the merge: {anchor}{note}")
    if not reforge:
        raise SystemExit(
            f"preclose-check: force-probe: {repo}#{issue}: the forced pass would leave "
            f"{len(blocking)} hostile-author survivor(s) not tagged good-faith, so the merge gate "
            "would still refuse this head. Fix each on a new head, or dismiss it in --findings "
            "with its reason, then probe again (harmonic-forge#1880). Nothing recorded.")


def require_fresh_findings(args: argparse.Namespace, prior: dict | None) -> None:
    """harmonic-forge#1711: refuse a findings file last written before this
    pass's --plan (record 622: a refused compound call left the previous
    pass's file in place, and the rerun recorded it). Nothing is recorded."""
    # A plain forced --complete records the post-verdict check's findings file,
    # written before the forced --plan (skills/preclose-check/SKILL.md, "A
    # forced `--complete` records..."). --force --reforge runs its panel after
    # its plan, so it is checked.
    if args.force and not getattr(args, "reforge", False):
        return
    # A planned receipt written before harmonic-forge#1711 has no planned_at
    # and gets no check.
    if not (isinstance(prior, dict) and prior.get("status") == "planned"
            and "planned_at" in prior):
        return
    raw = prior["planned_at"]
    try:
        planned_at = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        raise SystemExit(
            f"preclose-check: --complete: cannot read the plan's planned_at {raw!r}; "
            "re-run --plan. Nothing recorded.") from None
    if planned_at.tzinfo is None:
        planned_at = planned_at.replace(tzinfo=timezone.utc)
    try:
        mtime = os.stat(args.findings).st_mtime
    except OSError:
        return  # load_findings refuses a missing file
    written = datetime.fromtimestamp(mtime, timezone.utc)
    if written < planned_at:
        raise SystemExit(
            f"preclose-check: --complete: the findings file {args.findings} was last written "
            f"{local_time(written)}, before this pass's --plan at {local_time(planned_at)}; it is "
            "a previous pass's findings (record 622 shape). Write this pass's findings, then "
            "re-run --complete. Nothing recorded.")


@serialized_receipt
def complete(args: argparse.Namespace) -> int:
    """Mark the pass done -- separate from planning, on purpose.

    The receipt originally recorded planning intent, so an interrupted session
    consumed its one pass without a single refuter running, and the retry was
    then refused with a message asserting a review that never happened.
    """
    # harmonic-forge#1880: every refusal below is a `defects.check`. A real run
    # refuses at the first one, in this order; --dry-run collects them all and
    # returns before the grant and the write.
    defects = _defects(args)
    check = defects.check
    check("receipt store", lambda: require_writable(receipt_dir()))
    repo = check("--repo", lambda: registered_repo(args.repo))
    check("checkout origin", lambda: _require_origin(repo, args), needs=("--repo",))
    head_sha = check("head", lambda: _resolve_head(args))
    check("branch head", lambda: _require_branch_head(head_sha, args.base, "--complete"),
          needs=("head",))
    # harmonic-forge#1646: a planned receipt names the head the panel was
    # sized for and reviewed. A different head is not what the panel read.
    prior = check("prior receipt", lambda: prior_receipt(repo, args.issue), needs=("--repo",))
    target = None
    if head_sha and isinstance(prior, dict) and prior.get("status") == "planned":
        planned = preclose_passes.reviewed_head(prior)
        if isinstance(planned, str) and planned and planned != head_sha:
            target = planned
            check("plan target", lambda: _refuse(
                f"preclose-check: --complete: the plan targeted {target[:12]} but --complete "
                f"resolved {head_sha[:12]}; the panel reviewed the plan's target. Run from that "
                "checkout, or re-run --plan at this head (run kill checks at this head first if "
                "no kill receipt covers it). Nothing recorded."))
    # The envelope and --reverify are judged against what the panel read.
    checked_head = target or head_sha
    check("--findings", lambda: None if args.findings else _refuse(
        "preclose-check: --complete needs --findings (the panel's findings, JSON) and one of "
        "--envelope/--not-triggered -- a pass is not complete until the cross-family gate "
        "has been evaluated (harmonic-forge#701)."))
    check("findings age", lambda: require_fresh_findings(args, prior),
          needs=("--findings", "prior receipt"))
    # harmonic-forge#1330 ruling 1: the declared model decides the merge gate,
    # so it is required here, before the cap check and any grant reservation.
    threat_model = getattr(args, "threat_model", None)
    check("--threat-model", lambda: None if threat_model in preclose_passes.THREAT_MODELS else _refuse(
        f"preclose-check: --complete needs --threat-model "
        f"{'|'.join(sorted(preclose_passes.THREAT_MODELS))} (got {threat_model!r}). Its source is "
        "the handoff's **Threat model:** line (harmonic-forge#1330). Nothing was recorded."))
    for wanted, flag in (
            (args.force, "--force"), (getattr(args, "allow_dirty", False), "--allow-dirty"),
            (getattr(args, "reforge", False), "--reforge"),
            (args.not_triggered, "--not-triggered (the cross-family check is forced)")):
        if wanted:
            check(f"IMC {flag}", lambda: imc_refusal(repo, args.issue, flag), needs=("--repo",))
    cost = pass_cost(args, check)
    # harmonic-forge#701 preclose finding (two refuters): without this, a
    # second --complete on the same SHA overwrote the receipt and could
    # relabel a required two-family pass as in-family only.
    identity = check("change identity", lambda: local_change_identity(args.base, head_sha),
                     needs=("head",))
    reforge = getattr(args, "reforge", False)
    check("pass cap", lambda: check_pass_cap(repo, args.issue, head_sha, args.base, args.force, reforge),
          needs=("--repo", "head", "plan target", "prior receipt"))
    # harmonic-forge#1419 pass 1: validate the findings before a FORCE grant is
    # reserved, so malformed input never spends the operator's single-use grant.
    # harmonic-forge#1836: ruled residuals are applied in this one load, before
    # gate_decision counts panel survivors (never after it: Design Alternative 9).
    loaded = check("findings", lambda: load_pass_findings(args), needs=("--findings",))
    findings, residual_matched, residual_unmatched = loaded or ([], [], [])
    check("anchors", lambda: require_wellformed_anchors(findings), needs=("findings",))
    check("sources", lambda: require_sources(findings), needs=("findings",))
    check("mechanisms", lambda: require_mechanisms(findings), needs=("findings",))
    if getattr(args, "reverify", None):
        args.reverify_read = read_reverify(args.reverify)
    if not defects.dry:
        require_shadow_inputs(findings, prior, head_sha, reforge, getattr(args, "reverify", None),
                              preread=getattr(args, "reverify_read", None))
    elif "findings" in defects.failed:
        check("stop-rule shadow inputs", lambda: None, needs=("findings",))
    else:
        check("owed --reverify anchors", lambda: None, needs=("head", "prior receipt"))
        owed_at = None if "owed --reverify anchors" in defects.failed else checked_head
        for problem in shadow_input_problems(
                findings, prior, owed_at, reforge, getattr(args, "reverify", None),
                preread=getattr(args, "reverify_read", None)):
            defects.fail("stop-rule shadow inputs", f"preclose-check: {problem}")
    # harmonic-forge#1641: the gate is decided before the flag refusals, which
    # depend on it. It writes nothing.
    decided = check("cross-family gate", lambda: gate_decision(args, findings),
                    needs=("--repo", "head", "plan target", "findings", "sources"))
    required, why, _panel, reasons = decided or (None, "", 0, [])
    # harmonic-forge#1419: the gate read panel survivors; the pass outcome
    # (count, mechanisms, shadow, hostile block, cluster) reads every source.
    surviving = len(surviving_findings(findings))
    has_cross_family = any(isinstance(finding, dict) and finding.get("source") == "cross-family"
                           for finding in findings)
    # harmonic-forge#1419 sticky-wicket PATCH: every step that can refuse runs
    # before the grant is reserved, on the one load above; none of them writes.
    if not args.not_triggered and not args.envelope:
        check("envelope or --not-triggered", lambda: _refuse(
            "preclose-check: pass exactly one of --envelope <path> or --not-triggered."))
    if args.not_triggered and args.envelope and required:
        check("--not-triggered", lambda: _refuse(
            "preclose-check: pass exactly one of --envelope <path> or --not-triggered "
            "(the gate is required, so --not-triggered does not apply)."))
    if args.not_triggered and not args.envelope and has_cross_family:
        check("cross-family findings envelope", lambda: _refuse(
            "preclose-check: findings marked source=cross-family need --envelope (the recorded "
            "cross-family call they came from); add --envelope <path>; nothing recorded."
            + ("" if required else " -- the gate is not triggered, so it records as run though "
               "not required")))
    # harmonic-forge#1641: a cross-family call run on a not-triggered gate
    # (--envelope alone, or with --not-triggered) records as run though not
    # required; cross_family_required stays false.
    unrequired = bool(args.envelope) and not required
    envelope_sha, call_id, carve = None, None, False
    if args.envelope:
        check("envelope file", lambda: _envelope_records(args.envelope))
        # harmonic-forge#1419 reforge pass 2: a cross-family finding makes the
        # envelope a trust input whatever the gate decided, so it is checked
        # against the call record whenever one is given.
        check("envelope call record", lambda: require_recorded_envelope(args.envelope),
              needs=("envelope file",))
        envelope_sha = check("envelope digest", lambda: envelope_digest(args.envelope),
                             needs=("envelope file",))
        # harmonic-forge#1699 AC3: the envelope is bound to this head, issue and
        # pass; the --force carve-out is decided there, once, by call id. A
        # --reforge completion starts a new epoch, so it never takes the carve-out
        # (D83): its review is a fresh cross-family call. With `carve` false, the
        # #1641 digest check below runs too.
        bound = check("envelope binding", lambda: require_bound_envelope(
            args.envelope, repo, args.issue, checked_head, prior,
            force=bool(args.force) and not reforge, probe=check), needs=("envelope file",))
        call_id, carve = bound or (None, False)
    # harmonic-forge#1641 sticky-wicket PATCH (b): an envelope already recorded
    # on an earlier pass is not this pass's call. Required or not, refused
    # here, before the grant is reserved; only the carve-out skips it.
    if envelope_sha:
        check("envelope reuse", lambda: refuse_reused_envelope(prior, envelope_sha, skip=carve),
              needs=("prior receipt",))
    provenance = check("provenance", lambda: compute_provenance(
        args.envelope, args.not_triggered and not args.envelope, getattr(args, "own_model", None)),
        needs=("envelope or --not-triggered", "envelope file", "--own-model"))
    check("provenance label", lambda: check_provenance(required, provenance, unrequired=unrequired),
          needs=("provenance", "cross-family gate"))
    if provenance and provenance.startswith(PROVENANCE_TRIGGERED[1]):
        check("IMC in-family fallback", lambda: imc_refusal(
            repo, args.issue, "the in-family fallback label: a cross-family call that "
                              "could not run is an IMC stop, never a pass"), needs=("--repo",))
    # harmonic-forge#1419 reforge pass 1 (cross-family): a finding marked
    # source=cross-family needs a call that ran; a failed-call envelope's
    # in-family fallback label cannot carry one.
    if has_cross_family and provenance and not provenance.startswith(PROVENANCE_TRIGGERED[0]):
        check("cross-family findings provenance", lambda: _refuse(
            "preclose-check: findings marked source=cross-family need an envelope whose "
            "cross-family call ran; this one's provenance is not a cross-family label. "
            "Nothing recorded."))
    size = prior.get("refuters", 0) if prior else 0
    try:
        size = int(size)
    except (TypeError, ValueError):
        bad_size = size
        check("refuter count", lambda: _refuse(
            f"preclose-check: the prior receipt's refuter count {bad_size!r} is not a "
            "whole number; nothing recorded."))
    if defects.found:
        check("pass record", lambda: None, needs=tuple(sorted(defects.failed)))
        return defects.finish()
    mechanisms = [preclose_passes.normalize_mechanism(finding["mechanism"])
                  for finding in surviving_findings(findings)]
    # harmonic-forge#1419 reforge: the plan step. Every read, parse and
    # computation the receipt needs runs here, before the grant is reserved,
    # so nothing after the reservation can refuse on input.
    # The call ran whenever an envelope is recorded, a fallback included: a
    # call that timed out still spent its wall-clock (#889 preclose pass 1).
    ran = bool(args.envelope)
    cost.update({"raised": len(findings), "dismissed": len(findings) - surviving,
                 "residual_dismissed": len(residual_matched),
                 "cross_family_ran": ran,
                 "completed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    if ran:
        cost["cross_family_tokens"] = "unavailable"
        cost["cross_family_fallback"] = not provenance.startswith(PROVENANCE_TRIGGERED[0])
    if unrequired:
        # On the pass entry too: top-level keys do not survive carried().
        cost["cross_family_unrequired"] = True
    if envelope_sha:
        cost["cross_family_envelope_sha256"] = envelope_sha
    if call_id:
        cost["cross_family_call_id"] = call_id  # harmonic-forge#1699 AC4
    # The tier rides on the pass entry, the single carrier every reader uses
    # (#889 sticky-wicket PATCH): --tier, else the planned receipt's, else the
    # last pass's.
    # The planned receipt's tier is the one that sized this panel, so it
    # wins over a --tier given only at --complete (#889 post-verdict check).
    # Whenever a plan sized this panel, its recorded tier is the label, "unset"
    # included: --tier given at --complete can never relabel a planned pass.
    if (prior or {}).get("status") == "planned" and (prior or {}).get("tier"):
        cost["tier"] = prior["tier"]
    else:
        cost["tier"] = getattr(args, "tier", None) or preclose_passes.last_tier(prior) or "unset"
    # harmonic-forge#890: the arm rides on the pass entry, read from the
    # issue's newest enrollment event and nowhere else. No enrollment -> no
    # arm key, never a synthesized value a report would trust.
    try:
        enrolled = preclose_enrollment.current(enrollment_path(repo, args.issue))
    except preclose_enrollment.EnrollmentUnreadable as exc:
        # The panel has already run: record the pass, without an arm, and say
        # why. Never crash here (#890 reforged pass 2, fail-crashed).
        print(f"preclose-check: enrollment record unreadable, pass recorded with no arm: {exc}",
              file=sys.stderr)
        enrolled = None
    if enrolled:
        cost.update({"arm": enrolled["arm"], "arm_enrolled": bool(enrolled.get("enrolled", True)),
                     "arm_assigned": enrolled.get("assigned"),
                     "arm_overridden": preclose_enrollment.overridden(enrolled)})
        if enrolled.get("reason"):
            cost["arm_reason"] = enrolled["reason"]
    def build() -> tuple[dict, dict, list[str]]:
        shadow = stop_rule_shadow(args, findings, prior, head_sha, reforge)
        blocking = preclose_passes.hostile_block(surviving_findings(findings), args.threat_model)
        return {
            **preclose_passes.record(prior, head_sha, identity, surviving, mechanisms,
                                     current_branch(), reforge, cost, shadow, blocking),
            "cross_family_required": required,
            "cross_family_reason": why,
            "provenance": provenance,
            **({"cross_family_unrequired": True} if unrequired else {}),
        }, shadow, blocking

    if defects.dry:
        # harmonic-forge#1880: the record can itself fail on a malformed prior
        # history, so a dry run builds it, then stops before grant and write.
        try:
            build()
        except Exception as exc:  # noqa: BLE001 - named as a defect, never recorded
            defects.fail("pass record", f"preclose-check: the pass record cannot be built from the "
                                        f"prior receipt ({type(exc).__name__}: {exc})")
        return defects.finish()
    payload, shadow, blocking = build()
    if args.force and _PROBING:
        _probe_blockers(repo, args.issue, head_sha, reforge, blocking, residual_unmatched)
    # The commit step: reserve the grant, then write. Only I/O follows.
    grant = (reserve_force_grant(repo, args.issue, head_sha, "reforge" if reforge else "plain")
             if args.force else None)
    try:
        path = write_receipt(repo, args.issue, head_sha, size, status="complete", extra=payload)
    except BaseException:
        if grant is not None:
            emit_force(repo, args.issue, head_sha, "reforge" if reforge else "force", 0, grant,
                       outcome="reserved-not-recorded")
        raise
    # Emitted straight after the durable write, before any output that can
    # fail (F1169 post-verdict check: a broken stdout skipped it).
    if args.force:
        emit_force(repo, args.issue, head_sha, "reforge" if reforge else "force", surviving, grant)
    emit_shadow(repo, args.issue, head_sha, shadow,
                {"site": "pass", "pass": len(preclose_passes.current(preclose_passes.history(
                    read_receipt(path) or {}))), "forced": bool(args.force)}, cost["completed_at"])
    print(f"preclose-check: recorded pass "
          f"{len(preclose_passes.current(preclose_passes.history(read_receipt(path))))} of at most "
          f"{preclose_passes.MAX_PASSES} for {repo}#{args.issue} at {head_sha[:12]}")
    print(f"  receipt: {path}")
    gate_text = ("required" if required else
                 "not triggered (run though not required)" if unrequired else "not triggered")
    print(f"  cross-family: {gate_text} — {why}")
    print(f"  {provenance}")
    print(f"  mechanisms: {', '.join(sorted(set(mechanisms))) or '(none)'}")
    # harmonic-forge#1836 AC4: what was set aside under an earlier ruling, and
    # every citation that did not match, listed apart from the survivors.
    print(f"  residual-dismissed: {len(residual_matched)}")
    for finding in residual_matched:
        cited = finding["residual_match"]
        print(f"    {finding.get('anchor')} — {cited} — {finding['dismissed'][len(f'ruled residual {cited}: '):]}")
    for finding, why_unmatched in residual_unmatched:
        print(f"    {finding.get('anchor')} cites {str(finding.get('residual')).strip()}: "
              f"{why_unmatched} — counted as survivor")
    print(f"  cost: {cost_line(cost)}")
    if blocking:
        print(f"  hostile-author block: {', '.join(blocking)} -- the merge gate refuses this head "
              "until a later pass does not carry them (harmonic-forge#1330)")
    route = preclose_passes.cluster_message(read_receipt(path), repo, args.issue)
    if route:
        print(f"  {route}")
    receipt = read_receipt(path) or {}
    passes = preclose_passes.current(preclose_passes.history(receipt))
    emit_pass(repo, args.issue, head_sha, passes[-1] if passes else {}, {
        "pass": len(passes), "refuters": int(size),
        "high_blast": bool(reasons), "cross_family_required": bool(required)})
    print()
    print(NOT_A_GATE)
    return 0


def _count(flag: str, value: object, minimum: int = 0) -> int | None:
    """An integer flag value of at least `minimum`, or None when the flag was
    not given. Validated here rather than by argparse, so a printed command
    whose placeholder is not yet filled still parses (test_preclose_check)."""
    if value is None:
        return None
    try:
        number = int(str(value), 10)
    except ValueError:
        raise SystemExit(f"preclose-check: {flag} must be a whole number, got {value!r}") from None
    if number < minimum:
        if minimum > 0:
            # A measured cost is never zero (#889): an unmeasured pass says so.
            raise SystemExit(f"preclose-check: {flag} must be at least {minimum}, got {number}. "
                             "A pass whose cost was not measured records --cost-unavailable "
                             "\"<reason>\" instead; a cost is never silent and never zero.")
        raise SystemExit(f"preclose-check: {flag} cannot be negative, got {number}")
    return number


def envelope_unmeasured(path: str | None) -> bool:
    """True when the envelope says it measured its call but recorded no value:
    a record carries the `duration_ms` key with null (a backward clock step).
    Not legacy, so a typed wall-clock is refused for it (harmonic-forge#1422
    reforge pass 1); the pass records no wall-clock instead."""
    if not path or envelope_duration_ms(path) is not None:
        return False
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return False
    decoder, index, last_null = json.JSONDecoder(), 0, False
    while True:
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            return last_null
        try:
            record, index = decoder.raw_decode(text, index)
        except ValueError:
            return last_null
        # The last record carrying the key decides, as in envelope_duration_ms
        # (harmonic-forge#1422 post-verdict survivor 1).
        if isinstance(record, dict) and "duration_ms" in record:
            last_null = record["duration_ms"] is None


def envelope_duration_ms(path: str | None) -> int | None:
    """The cross-family call's wall-clock as cross_family_call.sh measured it
    (harmonic-forge#1422): the `duration_ms` of the envelope's last record that
    carries one. None for a legacy envelope with none, or an unreadable file."""
    if not path:
        return None
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    decoder, index, found = json.JSONDecoder(), 0, None
    while True:  # the same raw_decode walk require_recorded_envelope uses
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            break
        try:
            record, index = decoder.raw_decode(text, index)
        except ValueError:
            break
        # The last record carrying the key wins, null included, so this
        # agrees with envelope_unmeasured (harmonic-forge#1422 sticky PATCH #3).
        if isinstance(record, dict) and "duration_ms" in record:
            value = record["duration_ms"]
            found = (value if isinstance(value, int) and not isinstance(value, bool)
                     and value >= 1 else None)
    return found


def cross_family_ms(args: argparse.Namespace) -> int | None:
    """The wall-clock a pass or post-verdict check records (harmonic-forge#1422):
    the envelope's measured `duration_ms`; `--cross-family-ms` only for a legacy
    envelope that carries none. Both at once refuses: a typed number never
    overrides the measured one (F1393 recorded a placeholder of 300000 for a
    95856 ms call)."""
    typed = _count("--cross-family-ms", getattr(args, "cross_family_ms", None), minimum=1)
    measured = envelope_duration_ms(getattr(args, "envelope", None))
    if measured is not None and typed is not None:
        raise SystemExit(f"preclose-check: --cross-family-ms {typed} with an envelope that measured "
                         f"its own call ({measured} ms): the envelope's value is recorded, so drop "
                         "the flag (harmonic-forge#1422). Nothing recorded.")
    if typed is not None and envelope_unmeasured(getattr(args, "envelope", None)):
        raise SystemExit(f"preclose-check: --cross-family-ms {typed} with an envelope that timed its "
                         "call and recorded no value (a clock step): no typed wall-clock stands in "
                         "for it; drop the flag (harmonic-forge#1422). Nothing recorded.")
    return measured if measured is not None else typed


def pass_cost(args: argparse.Namespace, check=_immediate) -> dict:
    """harmonic-forge#889: what this pass cost. Never silent and never zero:
    the panel's tokens and wall-clock are required, unless the runtime reported
    no usage, which --cost-unavailable records with its reason instead of
    numbers. The cross-family call's wall-clock is required whenever an
    envelope is recorded; Codex reports no tokens, so they are "unavailable".

    Each flag or flag pair is its own `check` (harmonic-forge#1880), so a
    --dry-run names every one. Presence is read from the typed argument, so a
    flag that failed to parse is not reported a second time as missing."""
    typed_tokens = getattr(args, "panel_tokens", None)
    typed_ms = getattr(args, "panel_ms", None)
    envelope = getattr(args, "envelope", None)
    tokens = check("--panel-tokens", lambda: _count("--panel-tokens", typed_tokens, minimum=1))
    ms = check("--panel-ms", lambda: _count("--panel-ms", typed_ms, minimum=1))
    cross_ms = check("--cross-family-ms", lambda: cross_family_ms(args))
    typed_reason = getattr(args, "cost_unavailable", None)
    reason = str(typed_reason or "").strip()
    if typed_reason is not None and not reason:
        check("--cost-unavailable", lambda: _refuse(
            "preclose-check: --cost-unavailable needs the reason the runtime reported no usage."))
    if len(reason) > 200:
        check("--cost-unavailable", lambda: _refuse(
            "preclose-check: --cost-unavailable is a reason, at most 200 characters."))
    if reason and (typed_tokens is not None or typed_ms is not None):
        check("--cost-unavailable", lambda: _refuse(
            "preclose-check: --cost-unavailable stands in for --panel-tokens and "
            "--panel-ms; pass it or them, not both."))
    if not reason:
        missing = [flag for flag, value in (("--panel-tokens", typed_tokens),
                                            ("--panel-ms", typed_ms)) if value is None]
        if missing:
            check("panel cost", lambda: _refuse(
                f"preclose-check: --complete needs {' and '.join(missing)}: the sum of every "
                "refuter's subagent_tokens, and first-spawn-to-last-result wall-clock. When the "
                "runtime reported no usage, pass --cost-unavailable \"<reason>\" instead. A pass's "
                "cost is never silent and never zero (harmonic-forge#889)."))
    if (envelope and cross_ms is None and getattr(args, "cross_family_ms", None) is None
            and not envelope_unmeasured(envelope)):
        check("cross-family wall-clock", lambda: _refuse(
            "preclose-check: --envelope carries no measured duration_ms (a legacy "
            "envelope), so it needs --cross-family-ms <ms>: the wall-clock of the "
            "cross_family_call.sh run, measured around the call (harmonic-forge#889, "
            "#1422)."))
    if cross_ms is not None and not envelope:
        check("cross-family wall-clock", lambda: _refuse(
            "preclose-check: --cross-family-ms without --envelope: no cross-family "
            "call is recorded for this pass."))
    cost: dict = {"cost_unavailable": reason} if reason else {"panel_tokens": tokens, "panel_ms": ms}
    if cross_ms is not None:
        cost["cross_family_ms"] = cross_ms
    return cost


def cost_line(cost: dict) -> str:
    view = preclose_passes.pass_cost_view(cost)
    # Only a measured integer is formatted with `,`; anything else a receipt
    # carries is named, never formatted (harmonic-forge#1422 post-verdict
    # survivor 2: a string or a pre-#889 entry crashed this line).
    def measured(value: object) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    if view["panel"] == "unavailable":
        panel = f"cost unavailable ({view['unavailable']})"
    elif view["panel"] == "measured" and measured(view["tokens"]) and measured(view["ms"]):
        panel = f"{view['tokens']:,} panel tokens, {view['ms']:,} ms"
    else:
        panel = "cost not recorded"
    codex = ""
    wall = (f"{view['codex_ms']:,} ms" if measured(view["codex_ms"])
            else "wall-clock not measured")
    if view["codex"] == "ran":
        codex = f"; cross-family {wall}, tokens unavailable"
    elif view["codex"] == "fallback":
        codex = f"; cross-family call {wall}, fell back (no verdict)"
    return f"{panel}{codex}; {cost['raised']} raised, {cost['dismissed']} dismissed"


def emit_pass(repo: str, issue: int, head_sha: str, entry: dict, labels: dict) -> None:
    """harmonic-forge#889: one ``preclose.pass.completed`` event per completed
    pass. Counts and labels only. Its timestamp is the pass's stored
    ``completed_at``, so emitting the same pass again yields the same event id
    and the store drops it as a duplicate. A store that cannot be written is
    reported on stderr and never fails the pass: the receipt is the record."""
    try:
        telemetry = str(Path(__file__).resolve().parent.parent / "telemetry")
        if telemetry not in sys.path:
            sys.path.insert(0, telemetry)
        import archive  # noqa: PLC0415
        import emit as telemetry_emit  # noqa: PLC0415
        origin = archive.origin_for_repo(repo)
        view = preclose_passes.pass_cost_view(entry)
        attrs = {**labels, "tier": entry.get("tier") or "unset", "raised": entry.get("raised"),
                 "surviving": entry.get("surviving"), "dismissed": entry.get("dismissed"),
                 "cross_family_ran": view["codex"] in ("ran", "fallback")}
        if entry.get("arm"):
            attrs["arm"], attrs["arm_overridden"] = entry["arm"], bool(entry.get("arm_overridden"))
        if view["panel"] == "unavailable":
            attrs["cost_unavailable"] = True
        if view["panel"] == "measured":
            attrs["panel_tokens"], attrs["panel_ms"] = view["tokens"], view["ms"]
        if view["codex"] in ("ran", "fallback"):
            attrs["cross_family_ms"] = view["codex_ms"]
            attrs["cross_family_fallback"] = view["codex"] == "fallback"
        event = {
            "ts": entry["completed_at"], "source": "advisory", "repo": repo, "issue": issue,
            "sha": head_sha, "account": origin.account, "org": origin.org,
            "actor": "advisory:preclose-inspection", "event_type": "preclose.pass.completed",
            "subject_kind": "preclose-pass",
            # Pass and epoch in the id: a --reforge pass at the same SHA is a
            # distinct event, never a duplicate of the pass it replaced.
            "subject_id": f"{repo}#{issue}@{head_sha[:12]}#p{labels.get('pass')}e{entry.get('epoch', 0)}",
            "provenance": "manual", "attrs": attrs,
        }
        counts = telemetry_emit.emit([event])
        if counts.get("rejected"):
            print(f"preclose-check: pass telemetry rejected: {counts['rejected']}", file=sys.stderr)
    except KeyboardInterrupt:
        raise
    except BaseException as exc:  # noqa: BLE001 - telemetry never changes the outcome
        print(f"preclose-check: pass telemetry not written: {type(exc).__name__}: {exc}",
              file=sys.stderr)


def _preclose_mode(args: argparse.Namespace) -> str:
    """The mode `main()` dispatches to, so the preflight key matches it."""
    if args.gate:
        return "gate"
    if args.post_verdict:
        return "post-verdict"
    if getattr(args, "rebase_verdict", False):
        return "rebase-verdict"
    if args.cluster_verdict:
        return "cluster-verdict"
    if args.complete:
        return "complete"
    return "plan+reforge" if args.reforge else "plan"


TOOL_PATH = "tools/gh/preclose_check.py"


def _finish(code) -> None:
    """Exit with `code`. The three `--force` modes are not precheck-gated
    (harmonic-forge#1291, operator ruling 2026-11-19): each FORCE grant is
    already bound to a head or typed SHA, and a precheck receipt written only on
    exit 0 could never exist for a run that needed `--force`.

    harmonic-forge#1869: a step whose record did not reach GitHub is recorded
    locally and still exits non-zero."""
    sys.exit(code or (3 if _UNPOSTED else 0))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Plan an adversarial pre-close check for Tooling Exception work.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--repo", required=True,
                        help="owner/name of the repo under review. Required, never defaulted -- "
                             "a platform script defaulting to one consuming repo is a two-tier "
                             "violation in miniature (harmonic-forge#703 decision 2).")
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--tier", choices=sorted(TIER_PANEL), help="Board Tier; omit to default to standard.")
    parser.add_argument("--arm", choices=("auto", "manual", "workflow"), default="auto",
                        help="With a plan: the panel arm (harmonic-forge#890). auto = the issue's "
                             "assigned arm; another arm is an override and needs --arm-reason.")
    parser.add_argument("--re-enroll", choices=preclose_enrollment.ARMS,
                        help="With a plan: change an enrolled issue's arm, recorded as a new "
                             "enrollment event; needs --arm-reason.")
    parser.add_argument("--arm-reason",
                        help="Why the assigned arm is overridden; the issue leaves the comparison.")
    parser.add_argument("--complete", action="store_true",
                        help="Record that the panel actually ran. Planning alone does not.")
    parser.add_argument("--gate", action="store_true",
                        help="After the panel: evaluate the cross-family gate (harmonic-forge#701).")
    parser.add_argument("--findings",
                        help="JSON list of findings {anchor, scenario, mechanism}; mechanism is required "
                             "on survivors at --complete only.")
    parser.add_argument("--residuals-url",
                        help="With --gate/--complete: the issue's `## Ruled residuals` comment URL. "
                             "A finding citing a residual id there, anchored in that residual's "
                             "file, is dismissed with the ruling as its reason (harmonic-forge#1836). "
                             "Pass the same URL to --gate and --complete.")
    parser.add_argument("--envelope",
                        help="With --complete: the cross-family call's envelope; its label is computed.")
    parser.add_argument("--not-triggered", action="store_true",
                        help="With --complete: the gate did not trigger; records the computed label.")
    parser.add_argument("--own-model",
                        help="The calling session's model (harmonic-forge#848). Required with "
                             "--complete and --post-verdict.")
    parser.add_argument("--threat-model", default=None,
                        help="good-faith|hostile-author: the handoff's declared threat model. "
                             "Required with --complete, where a hostile-author pass's survivors "
                             "not tagged good-faith refuse the merge gate (harmonic-forge#1330); "
                             "optional with --post-verdict, where it feeds only the stop-rule "
                             "shadow (harmonic-forge#1189 AC6). Validated in --complete, not here, "
                             "so a printed command with a placeholder still parses.")
    parser.add_argument("--reverify",
                        help="With --complete/--post-verdict: JSON list of {anchor, command, "
                             "exit_status, head} or {anchor, unavailable, head} re-verifying prior "
                             "blocking or unknown findings. --complete refuses when an owed anchor "
                             "has no entry at this head, or the file is unreadable while anchors "
                             "are owed (harmonic-forge#1767); with --post-verdict it feeds only "
                             "the stop-rule shadow and a bad file never refuses (harmonic-forge#1189).")
    parser.add_argument("--cross-family", action="store_true",
                        help="Operator asked for the cross-family branch (gate criterion 3).")
    parser.add_argument("--force", action="store_true",
                        help="Run despite the per-issue cap (two passes; a patch-identical rebase is not "
                             "a pass) or a pass already covering this diff. Operator instruction only.")
    parser.add_argument("--reforge", action="store_true",
                        help="Operator instruction only, and only with --force: after sticky-wicket "
                             "ruled 'reforge', start a new pass epoch for a changed diff (harmonic-forge#834).")
    parser.add_argument("--main", default="origin/main",
                        help="With --post-verdict: the ref pass 2's patch id was taken against.")
    parser.add_argument("--post-verdict", action="store_true",
                        help="After sticky-wicket's PATCH verdict: record one cross-family refuter's "
                             "read of --base (the pass-2 head)...--head. Not a pass (harmonic-forge#838).")
    parser.add_argument("--rebase-verdict", action="store_true",
                        help="Record one cross-family read of a hand-resolved rebase of the last "
                             "gate-accepted head (HEAD), so the merge gate accepts it; not a pass "
                             "(harmonic-forge#1756). Needs --findings, --envelope, --brief, "
                             "--own-model, --threat-model, --resolved-path and --resolution-sha256.")
    parser.add_argument("--brief",
                        help="With --rebase-verdict (required): the cross-family brief; its sha256 "
                             "must be the envelope's binding.brief_sha256 and it must carry the "
                             "resolution diff verbatim (harmonic-forge#1756, operator D30).")
    parser.add_argument("--resolved-path", action="append",
                        help="With --post-verdict or --rebase-verdict, repeatable: a path whose "
                             "rebase conflict was resolved by hand (harmonic-forge#1662, #1756). "
                             "Needs --resolution-sha256.")
    parser.add_argument("--resolution-sha256",
                        help="With --resolved-path (required): the sha256 of the resolution diff "
                             "the refuter's brief carried; it must equal the computed one "
                             "(harmonic-forge#1662, operator D92).")
    parser.add_argument("--cluster-verdict", choices=("PATCH", "REFORGE"),
                        help="Record sticky-wicket's verdict for a pass 1 mechanism cluster; not a pass.")
    parser.add_argument("--comment-url",
                        help="With --cluster-verdict: the sticky-wicket comment URL. --force corrects it.")
    parser.add_argument("--panel-tokens",
                        help="With --complete (required): the sum of every panel agent's "
                             "subagent_tokens this pass, cross-family call excluded (harmonic-forge#889).")
    parser.add_argument("--panel-ms",
                        help="With --complete (required): wall-clock from the first panel spawn to "
                             "the last result.")
    parser.add_argument("--cost-unavailable",
                        help="With --complete: the reason the runtime reported no usage; stands in "
                             "for --panel-tokens and --panel-ms, recorded, never zero.")
    parser.add_argument("--cross-family-ms",
                        help="With --envelope (required) or --post-verdict (required): wall-clock of "
                             "the cross_family_call.sh run.")
    parser.add_argument("--allow-dirty", action="store_true",
                        help="Plan against the committed diff even with uncommitted changes present.")
    parser.add_argument("--allow-repo-mismatch", action="store_true",
                        help="Permit --repo to differ from this checkout's origin remote.")
    parser.add_argument("--dry-run", action="store_true",
                        help="With an unforced --complete: run every check, print one line per "
                             "defect and record no pass. A clean one is --complete's precheck "
                             "(harmonic-forge#1880).")
    parser.add_argument("--force-probe", action="store_true",
                        help="With --force or --rebase-verdict: run the call's own checks and stop "
                             "at its first write, grant consume or panel print, so every refusal "
                             "a FORCE line would meet shows before it is handed over. Writes "
                             "nothing but the per-issue lock file (harmonic-forge#1938).")
    args = parser.parse_args()
    if args.force_probe:
        if args.gate or args.post_verdict:
            parser.error("--force-probe does not apply to --gate or --post-verdict: they take no "
                         "FORCE grant and they write (harmonic-forge#1938)")
        if not (args.force or args.rebase_verdict):
            parser.error("--force-probe needs --force or --rebase-verdict: it probes the call a "
                         "FORCE line would authorize (harmonic-forge#1938)")
    set_force_probe(args.force_probe)
    global _UNPOSTED
    _UNPOSTED = None
    try:
        _dispatch(parser, args)
    except ProbeStop as stop:
        mode = _probe_mode(args)
        tail = (f"; preclose_check would accept the forced call, and {_PROBE_BINDING[mode]}. "
                "Whether the FORCE line records is checked by its operator-directive dry run "
                "(harmonic-forge#1639)") if stop.handover else ""
        print(f"preclose-check: force-probe: {args.repo}#{args.issue} {mode}: {stop}{tail}")
        _finish(0)
    finally:
        set_force_probe(False)
        if _UNPOSTED:
            print(f"preclose-check: the step is recorded on this machine, but its record is not on "
                  f"{args.repo}#{args.issue}: {_UNPOSTED}. Do not run the step again; the next "
                  "recorded step posts the whole receipt (harmonic-forge#1869).", file=sys.stderr)


def _probe_mode(args: argparse.Namespace) -> str:
    if args.rebase_verdict:
        return "rebase"
    if args.cluster_verdict:
        return "cluster"
    return "reforge" if args.reforge else "plain"


def _dispatch(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    dry = bool(args.dry_run)
    if dry and (not args.complete or args.force or args.gate or args.post_verdict
                or args.cluster_verdict or args.rebase_verdict):
        parser.error("--dry-run applies only with an unforced --complete; to check a forced call "
                     "use --force-probe (harmonic-forge#1880)")
    # harmonic-forge#1117 AC2, #1756; --reverify joins them so the precheck
    # receipt binds the same file the tool reads (harmonic-forge#1880).
    _caller_path.resolve_args(args, 'findings', 'envelope', 'brief', 'reverify')
    args.defects = defects = Defects(dry)
    # harmonic-forge#1076: the preflight receipt is recorded (or required) only
    # once main()'s own argument validation has passed, just before dispatch, so
    # a no-force run this tool rejects never counts as the preflight.
    if args.rebase_verdict:
        # harmonic-forge#1756: its own mode, never combined with another, and
        # never --force: a hostile-author issue's grant is FORCE's `rebase` mode.
        others = [flag for flag, on in (("--complete", args.complete), ("--gate", args.gate),
                                        ("--post-verdict", args.post_verdict),
                                        ("--cluster-verdict", args.cluster_verdict),
                                        ("--force", args.force), ("--reforge", args.reforge))
                  if on]
        if others:
            parser.error(f"--rebase-verdict is its own mode; drop {', '.join(others)} "
                         "(harmonic-forge#1756)")
        missing = [flag for flag, value in (("--findings", args.findings),
                                            ("--envelope", args.envelope),
                                            ("--brief", args.brief),
                                            ("--own-model", args.own_model),
                                            ("--resolved-path", args.resolved_path),
                                            ("--resolution-sha256", args.resolution_sha256))
                   if not value]
        if missing:
            parser.error(f"--rebase-verdict needs {', '.join(missing)} (harmonic-forge#1756)")
    else:
        defects.usage(parser, "--brief", args.brief,
                      "--brief applies only with --rebase-verdict (harmonic-forge#1756)")
    defects.usage(
        parser, "--arm",
        (args.complete or args.gate or args.post_verdict or args.cluster_verdict
         or args.rebase_verdict) and (args.arm != "auto" or args.arm_reason or args.re_enroll),
        "--arm/--arm-reason belong to the plan: the pass records the arm the plan "
        "chose. Re-plan with --arm <arm> --arm-reason \"<why>\" (harmonic-forge#890).")
    defects.usage(
        parser, "--own-model", (args.complete or args.post_verdict) and not args.own_model,
        "--complete/--post-verdict need --own-model <the calling session's model>: "
        "the receipt's label names the family that did the work (harmonic-forge#848)")
    # harmonic-forge#1419 reforge pass 2 (sticky-wicket PATCH #5): the model name
    # is spliced into the provenance label, so a control character could shape a
    # second label line. Refused, not stripped.
    # Post-verdict check: isprintable() also refuses Unicode line separators
    # (U+0085, U+2028, U+2029), which ASCII-only checks let through.
    defects.usage(parser, "--own-model", args.own_model and not args.own_model.isprintable(),
                  "--own-model must be one line of printable text (harmonic-forge#1419)")
    defects.usage(
        parser, "--resolved-path",
        args.resolved_path and not (args.post_verdict or args.rebase_verdict),
        "--resolved-path applies only with --post-verdict or --rebase-verdict "
        "(harmonic-forge#1662, #1756)")
    defects.usage(
        parser, "--resolution-sha256", bool(args.resolved_path) != bool(args.resolution_sha256),
        "--resolved-path and --resolution-sha256 go together: the sha256 is of "
        "the resolution diff the refuter's brief carried (harmonic-forge#1662, D92)")
    if args.gate:
        if not args.findings:
            parser.error("--gate needs --findings")
        _finish(_isolated_mode(gate, args))
    if args.post_verdict:
        if not (args.findings and args.envelope):
            parser.error("--post-verdict needs --findings and --envelope (a cross-family call)")
        if (args.cross_family_ms is None and envelope_duration_ms(args.envelope) is None
                and not envelope_unmeasured(args.envelope)):
            parser.error("--post-verdict's envelope carries no measured duration_ms (a legacy "
                         "envelope), so it needs --cross-family-ms <ms>: the cross-family call's "
                         "wall-clock (harmonic-forge#889, #1422)")
        if args.panel_tokens is not None or args.panel_ms is not None or args.cost_unavailable:
            parser.error("--post-verdict is one cross-family refuter, not a panel: it takes "
                         "--cross-family-ms only")
        _finish(_isolated_mode(post_verdict, args))
    if args.rebase_verdict:
        if args.panel_tokens is not None or args.panel_ms is not None or args.cost_unavailable:
            parser.error("--rebase-verdict is one cross-family refuter, not a panel: it takes "
                         "--cross-family-ms only, for a legacy envelope")
        _finish(_isolated_mode(rebase_verdict, args))
    if args.cluster_verdict:
        if not args.comment_url:
            parser.error("--cluster-verdict needs --comment-url")
        _finish(_isolated_mode(cluster_verdict, args))
    # harmonic-forge#1880: an unforced --complete needs the receipt of a clean
    # --dry-run of the same call. A forced one is guarded by its grant only
    # (operator ruling 2026-11-19, harmonic-forge#1291).
    gated = args.complete and not args.force
    if gated and not dry:
        refusal = _preflight.require(TOOL_PATH, sys.argv[1:], extra=_precheck_state(args))
        if refusal:
            raise SystemExit(f"preclose-check: {refusal}")
    code = _isolated_mode(complete if args.complete else plan, args)
    if gated and dry and code == 0:
        _preflight.record(TOOL_PATH, sys.argv[1:], extra=_precheck_state(args))
    _finish(code)


def _precheck_state(args: argparse.Namespace) -> str:
    """State only the tool reads, bound into the precheck receipt: the issue's
    preclose receipt and whether an IMC waiver exists."""
    try:
        repo = registered_repo(args.repo)
    except SystemExit:
        return "unregistered"
    try:
        receipt = hashlib.sha256(receipt_path(repo, args.issue).read_bytes()).hexdigest()
    except OSError:
        receipt = "absent"
    return f"{receipt} imc={imc_forced(repo, args.issue)}"


def _isolated_mode(mode, args: argparse.Namespace) -> int:
    """harmonic-forge#1714 (D121): one isolated-git scope for the whole run,
    so every git call it makes shares one environment and binary."""
    try:
        with preclose_passes.isolated_git(repo=False):
            return mode(args)
    except preclose_passes.GitIsolationError as error:
        raise SystemExit(f"preclose-check: the isolated git could not run ({error}). "
                         "Nothing recorded.") from None


@serialized_receipt
def cluster_verdict(args: argparse.Namespace) -> int:
    """Record sticky-wicket's ruling without changing the vouched-for head."""
    require_writable(receipt_dir())
    repo = registered_repo(args.repo)
    if args.force:
        imc_refusal(repo, args.issue, "--cluster-verdict with --force")
    prior = prior_receipt(repo, args.issue)
    if not prior:
        raise SystemExit("preclose-check: --cluster-verdict needs a prior receipt")
    passes = preclose_passes.current(preclose_passes.history(prior))
    epoch = max((int(p.get("epoch") or 0) for p in passes), default=0)
    cluster = prior.get("mechanism_cluster")
    if not isinstance(cluster, dict) or int(cluster.get("epoch") or 0) != epoch:
        raise SystemExit("preclose-check: no mechanism cluster exists in the current epoch")
    if cluster.get("verdict") and not args.force:
        raise SystemExit("preclose-check: the mechanism cluster already has a verdict; "
                         "the operator may correct it with --force")
    comment = fetch_issue_comment(repo, args.issue, args.comment_url)
    canonical = comment.get("html_url")
    if not isinstance(canonical, str) or not canonical:
        raise SystemExit("preclose-check: verified comment has no html_url")
    updated = {**cluster, "verdict": args.cluster_verdict, "comment_url": canonical}
    # harmonic-forge#1174: spent after every validation above, immediately
    # before the receipt write, so a bad --comment-url never burns the grant.
    grant = None
    head = ""
    surviving = int((passes[-1] if passes else {}).get("surviving") or 0)
    if args.force:
        import force_grant  # noqa: PLC0415
        # The event names the head the grant covered, never the receipt's key.
        head = force_grant.covered_head(repo, args.issue) or ""
        if not head:
            raise SystemExit(f"preclose-check: --cluster-verdict --force on {repo}#{args.issue} "
                             "refused: no head for the grant to cover (harmonic-forge#1174).")
        grant = reserve_force_grant(repo, args.issue, head, "cluster")
    try:
        path = write_receipt(repo, args.issue, preclose_passes.reviewed_head(prior),
                             prior.get("refuters", 0), status=prior.get("status", "complete"),
                             extra={**preclose_passes.carried(prior), "mechanism_cluster": updated})
    except BaseException:
        if grant is not None:
            emit_force(repo, args.issue, head, "cluster-verdict", surviving, grant,
                       outcome="reserved-not-recorded")
        raise
    if args.force:
        # harmonic-forge#1174 AC3: measured as granted, with its cluster grant.
        emit_force(repo, args.issue, head, "cluster-verdict", surviving, grant)
    print(f"preclose-check: mechanism-cluster verdict {args.cluster_verdict} recorded; not a pass.")
    print(f"  receipt: {path}")
    return 0


@serialized_receipt
def post_verdict(args: argparse.Namespace) -> int:
    """harmonic-forge#838 AC5: record the one cross-family refuter's read of
    the patch applied after a sticky-wicket PATCH verdict. ``--base`` is the
    pass-2 head, so the diff is just the patch. Never appended to the pass
    history, so it never counts toward the cap."""
    require_writable(receipt_dir())
    # harmonic-forge#1419 pass 1: one load, validated once, used for every count below.
    loaded = load_findings(args.findings) if getattr(args, "findings", None) else None
    if loaded is not None:
        require_wellformed_anchors(loaded)
        require_sources(loaded, post_verdict=True)
    repo = registered_repo(args.repo)
    head_sha = _require_repo_and_head(repo, args)
    base_sha = run("git", "rev-parse", "--verify", f"{args.base}^{{commit}}").stdout.strip()
    if not base_sha:
        raise SystemExit(f"preclose-check: --base {args.base!r} does not resolve to a commit")
    # harmonic-forge#1662 D102: a shallow boundary or info/grafts rewrites the
    # ancestry every comparison below reads (the ancestry check, the
    # accepts_entry replay, the hand-resolved replay), so it refuses first.
    ancestry_refusal = preclose_passes.ancestry_refusal()
    if ancestry_refusal:
        raise SystemExit(f"preclose-check: {ancestry_refusal} Nothing recorded.")
    _require_branch_head(head_sha, args.main, "--post-verdict")
    prior = prior_receipt(repo, args.issue) or {}
    passes = preclose_passes.current(preclose_passes.history(prior))
    if (len(passes) < preclose_passes.MAX_PASSES
            or preclose_passes.cap_message(passes) != preclose_passes.STICKY_WICKET):
        raise SystemExit("preclose-check: --post-verdict applies only after two passes that both "
                         "left surviving findings (the sticky-wicket case).")
    # F838 sticky-wicket PATCH: Lane 1 rebases finished branches, after which
    # the pass-2 commit is unreachable, so a commit-id-only binding made
    # --force permanently unreachable. harmonic-forge#1077: the rebased twin
    # is accepted by change identity (exact head, or a clean replay of it onto
    # its own base against --main), never by patch-id.
    pass_two_head = preclose_passes.reviewed_head(prior)
    resolved = None
    if preclose_passes.accepts_entry(passes[-1], base_sha, None, args.main):
        # harmonic-forge#1662: a declared resolution is never dropped. This
        # base needs none, so the flags are a usage error, not ignored.
        if getattr(args, "resolved_path", None) or getattr(args, "resolution_sha256", None):
            print(f"preclose-check: error: --resolved-path and --resolution-sha256 apply only to "
                  f"a hand-resolved rebase; --base {base_sha[:12]} is the pass-2 head or a clean "
                  "replay of it, so it has no resolution. Drop both flags. Nothing recorded "
                  "(harmonic-forge#1662).", file=sys.stderr)
            raise SystemExit(2)
    else:
        if not getattr(args, "resolved_path", None):
            raise SystemExit(f"preclose-check: --base {base_sha[:12]} is neither the pass-2 head "
                             f"{str(pass_two_head)[:12]} nor a clean replay of it against "
                             f"{args.main}. The post-verdict check reads only the patch since "
                             "pass 2."
                             + (f" {preclose_passes.legacy_message(passes[-1], base_sha)}"
                                if preclose_passes.legacy_message(passes[-1], base_sha) else ""))
        # harmonic-forge#1662: a hand-resolved rebase, confined to the declared paths.
        resolved = preclose_passes.resolved_rebase(passes[-1], base_sha, head_sha,
                                                   args.resolved_path, None, args.main)
        if isinstance(resolved, str):
            raise SystemExit("preclose-check: " + resolved)
        # Operator D92: the refuter's brief must have carried this exact diff.
        given = str(getattr(args, "resolution_sha256", None) or "").strip().lower()
        if given != resolved["resolution_diff_sha256"]:
            raise SystemExit(
                f"preclose-check: --resolution-sha256 {given or '(none)'} is not the sha256 of the "
                "resolution diff. Rebuild that diff with the preclose-check skill's hand-resolved "
                "rebase procedure, put it in the refuter's brief and pass the sha256sum of that "
                "file (harmonic-forge#1662, D92). Nothing recorded.")
    # Two-dot: exactly base's descendants. Three-dot would widen to the whole
    # branch whenever a rebase moved the merge base.
    patch = local_patch_id(base_sha, head_sha, dots="..")
    if patch is None:
        raise SystemExit("preclose-check: there is no patch between --base and --head to check.")
    require_recorded_envelope(args.envelope)
    call_id, _carve = require_bound_envelope(args.envelope, repo, args.issue, head_sha, prior,
                                             post_verdict=True)  # harmonic-forge#1699 AC3
    refuse_reused_envelope(prior, envelope_digest(args.envelope), skip=False)  # harmonic-forge#1699 D87
    provenance = compute_provenance(args.envelope, False, getattr(args, "own_model", None))
    check_provenance(True, provenance)
    # This check IS the one refuter, so it has no in-family fallback: a
    # cross-family call that did not run means nobody read the patch.
    if not provenance.startswith(PROVENANCE_TRIGGERED[0]):
        raise SystemExit("preclose-check: the post-verdict check needs a cross-family call that ran; "
                         f"got {provenance!r}. Retry the call; a fallback is not a check.")
    if loaded is None:
        loaded = load_findings(args.findings)
    surviving = len(surviving_findings(loaded))
    cross_ms = cross_family_ms(args)
    shadow = stop_rule_shadow(args, loaded, prior, head_sha)
    # The vouched-for head and status stay exactly as pass 2 left them: this
    # check is not a pass, and the operator's --force is what covers the final
    # head (harmonic-forge#838 plan review).
    path = write_receipt(repo, args.issue, preclose_passes.reviewed_head(prior),
                         prior.get("refuters", 0), status=prior.get("status", "complete"),
                         extra=preclose_passes.post_verdict_fields(
                             prior, base_sha, head_sha, patch, provenance, surviving, cross_ms,
                             shadow, pass_sha=passes[-1].get("sha"), call_id=call_id,
                             resolved=resolved))
    emit_shadow(repo, args.issue, head_sha, shadow, {"site": "post-verdict", "forced": False},
                datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    print(f"preclose-check: post-verdict check recorded for {repo}#{args.issue}, "
          f"{base_sha[:12]}..{head_sha[:12]} ({surviving} surviving finding(s)); not a pass.")
    print(f"  receipt: {path}")
    print(f"  {provenance}")
    if resolved is not None:
        print(f"  resolution_diff_sha256: {resolved['resolution_diff_sha256']} "
              f"({', '.join(resolved['paths'])})")
    return 0


#: harmonic-forge#1756 operator D26: any finding on the resolution blocks.
REBASE_FINDING = ("preclose-check: --rebase-verdict: a finding on the resolution blocks (D26): "
                  "{what}; correct the resolution on a new head and re-run. The refusal "
                  "is recorded against this head (D10).")


def envelope_finding(path: str) -> str | None:
    """harmonic-forge#1756 pitch N1: what in the envelope itself is a finding
    on the resolution -- a non-empty `report.findings` or a `refuted`
    assumption on any record -- or None. A record whose report cannot be read
    as that shape is a finding too: it cannot be shown clean."""
    return records_finding(_envelope_records(path))


def records_finding(records: list[dict]) -> str | None:
    """`envelope_finding` over records already read (the D13 ledger's too)."""
    for number, record in enumerate(records, start=1):
        report = record.get("report")
        if not isinstance(report, dict):
            return f"envelope record {number} carries no readable report"
        findings = report.get("findings", [])
        if not isinstance(findings, list) or findings:
            return f"envelope record {number} reports {len(findings) if isinstance(findings, list) else 'unreadable'} finding(s)"
        assumptions = report.get("assumptions", [])
        if not isinstance(assumptions, list):
            return f"envelope record {number}'s assumptions are unreadable"
        if any(isinstance(item, dict) and item.get("verdict") == "refuted" for item in assumptions):
            return f"envelope record {number} carries a refuted verdict"
        # harmonic-forge#1756 preclose review 1 R3: a resolution is clean only
        # on a positive read. cross_family_call.sh rewrites an unevidenced
        # refuted verdict to uncheckable, so anything short of every
        # assumption confirmed is no read at all, and blocks.
        if not assumptions or any(not isinstance(item, dict) or item.get("verdict") != "confirmed"
                                  for item in assumptions):
            return f"envelope record {number} does not confirm every assumption"
    return None


def route_declares_hostile(repo: str, issue: int) -> bool:
    """harmonic-forge#1756 pitch N2: True when the route store's sticky record
    of the posted handoff carries the hostile-author floor
    (`floor_gate == "authorization"`, tools/routing/gates.py `evaluate`), or
    when the store cannot be read or holds no event for the issue: an unread
    or empty store demands the grant."""
    try:
        routing = str(Path(__file__).resolve().parents[1] / "routing")
        if routing not in sys.path:
            sys.path.insert(0, routing)
        import route_store  # noqa: PLC0415
        key = f"{repo}#{issue}"
        # harmonic-forge#1756 preclose review 1 R1: `current()` keeps the first
        # deep floor's gate, so an earlier correction-rework floor would mask a
        # later hostile-author declaration. Any event whose gate or floor is the
        # authorization gate (gates.py routes every non-good-faith threat
        # there) declares the issue hostile.
        # Operator D12 (preclose review 2 P2): the handoff's declared threat
        # model is its own record, since the route events drop a looser
        # hostile route; any hostile declaration demands the grant.
        if route_store.declared_hostile(key):
            return True
        in_force = route_store.current(key)
        events = ([in_force] if in_force else []) + list(route_store.load(key))
        if not events:
            # Operator D11 (preclose review 1 R1): no route recorded is not a
            # good-faith declaration; it demands the grant like an unread store.
            return True
        return any((event.get("attrs") or {}).get(field) == "authorization"
                   for event in events for field in ("gate_id", "floor_gate"))
    except Exception:  # noqa: BLE001 -- fail closed: the grant is demanded
        return True


def _brief_refusal(args: argparse.Namespace, resolved: dict, head_sha: str) -> str | None:
    """harmonic-forge#1756 operator D30: the brief's sha256 is every envelope
    record's `binding.brief_sha256`, and its bytes carry the computed
    resolution diff verbatim, so the refuter provably read that diff."""
    try:
        brief = Path(args.brief).read_bytes()
    except OSError as exc:
        return f"cannot read --brief {args.brief}: {exc}"
    digest = hashlib.sha256(brief).hexdigest()
    for number, record in enumerate(_envelope_records(args.envelope), start=1):
        bound_brief = (record.get("binding") or {}).get("brief_sha256")
        if bound_brief != digest:
            return (f"envelope record {number} read a brief with sha256 "
                    f"{str(bound_brief)[:12]}, not --brief {args.brief} ({digest[:12]})")
    diff = preclose_passes.resolution_diff(resolved, head_sha)
    if isinstance(diff, str):
        return diff
    if diff not in brief:
        return (f"--brief {args.brief} does not carry the resolution diff verbatim "
                f"(sha256 {resolved['resolution_diff_sha256'][:12]})")
    return None


def _ledger_finding(repo: str, issue: int, resolved: dict, head_sha: str) -> str | None:
    """Operator D13: the cross-family ledger's first non-clean read of this
    head or this resolution diff, or None. An unreadable ledger refuses
    without recording: it is not a finding on the resolution."""
    import xf_ledger  # noqa: PLC0415 -- tools/lane is on sys.path (xf_envelope)
    diff = preclose_passes.resolution_diff(resolved, head_sha)
    if isinstance(diff, str):
        raise SystemExit(f"preclose-check: --rebase-verdict: {diff} Nothing recorded.")
    try:
        return xf_ledger.blocking_read(f"{repo}#{issue}", head_sha, diff, records_finding)
    except Exception as exc:  # noqa: BLE001 -- fail closed
        raise SystemExit(
            f"preclose-check: --rebase-verdict: the cross-family ledger ({xf_ledger.root()}) "
            f"cannot be read: {type(exc).__name__}: {exc} (D13). Nothing recorded.")


def _record_rebase_refusal(repo: str, issue: int, prior: dict | None, head_sha: str,
                           reason: str, call_id: str, resolution_sha256: str,
                           from_sha: str | None) -> None:
    """Operator D10: append a refused-at-head record to the receipt, every
    other field kept exactly as it was."""
    receipt = dict(prior or {})
    refusals = [item for item in (receipt.get("rebase_refusals") or []) if isinstance(item, dict)]
    refusals.append({"sha": head_sha, "resolution_diff_sha256": resolution_sha256,
                     "from_sha": from_sha, "reason": reason, "call_id": call_id,
                     "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    receipt["rebase_refusals"] = refusals
    write_receipt(repo, issue, preclose_passes.reviewed_head(prior),
                  receipt.get("refuters", 0), status=receipt.get("status", "complete"),
                  extra=receipt)


@serialized_receipt
def rebase_verdict(args: argparse.Namespace) -> int:
    """harmonic-forge#1756: record one cross-family read of a hand-resolved
    rebase (HEAD) of the issue's last gate-accepted head, so the merge gate
    accepts HEAD through `preclose_passes.accepting_entry`. Every check runs
    before anything is written; a hostile-author issue spends the operator's
    `FORCE <KEY> rebase <sha>` grant last. Never a pass: the reviewed head,
    status and pass history stay exactly as they were (pitch N3)."""
    # (a)
    require_writable(receipt_dir())
    findings = load_findings(args.findings)
    require_wellformed_anchors(findings)
    require_sources(findings, post_verdict=True)
    repo = registered_repo(args.repo)
    if getattr(args, "threat_model", None) not in preclose_passes.THREAT_MODELS:
        raise SystemExit(
            f"preclose-check: --rebase-verdict needs --threat-model "
            f"{'|'.join(sorted(preclose_passes.THREAT_MODELS))} (got "
            f"{getattr(args, 'threat_model', None)!r}), the handoff's **Threat model:** line "
            "(harmonic-forge#1756, D29). Nothing recorded.")
    head_sha = _require_repo_and_head(repo, args)
    _require_branch_head(head_sha, args.main, "--rebase-verdict")
    ancestry = preclose_passes.ancestry_refusal()
    if ancestry:
        raise SystemExit(f"preclose-check: {ancestry} Nothing recorded.")
    # (b)
    prior = prior_receipt(repo, args.issue)
    entry = preclose_passes.rebase_reviewed_entry(prior)
    if entry is None:
        raise SystemExit(f"preclose-check: --rebase-verdict: {repo}#{args.issue} has no completed "
                         "pass to carry to a rebase. Nothing recorded.")
    if preclose_passes.entry_identity(entry) is None:
        raise SystemExit("preclose-check: --rebase-verdict needs a reviewed record with a change "
                         "identity; this one predates harmonic-forge#1077. Nothing recorded.")
    blocked = preclose_passes.close_refusal(prior)
    if blocked:
        raise SystemExit(f"preclose-check: --rebase-verdict: {blocked} Nothing recorded.")
    last = preclose_passes.reviewed(prior) or {}
    pending = preclose_passes.force_head(prior)
    if pending and pending != last.get("sha") and pending != entry.get("sha"):
        # Operator D28: an unforced post-verdict head is not gate-accepted.
        raise SystemExit(
            f"preclose-check: --rebase-verdict: the post-verdict check's head {pending[:12]} is "
            "not gate-accepted until the operator forces it: force it first, then "
            "--rebase-verdict (D28). Nothing recorded.")
    # (c) AC6
    if preclose_passes.accepts_entry(entry, head_sha, None, args.main):
        raise SystemExit(
            f"preclose-check: --rebase-verdict: {head_sha[:12]} is a clean replay: the merge gate "
            "already accepts this head; nothing to resolve. Nothing recorded.")
    # (d)
    resolved = preclose_passes.resolved_rebase(entry, head_sha, head_sha, args.resolved_path,
                                               None, args.main)
    if isinstance(resolved, str):
        raise SystemExit(f"preclose-check: --rebase-verdict: {resolved} Nothing recorded.")
    given = str(getattr(args, "resolution_sha256", None) or "").strip().lower()
    if given != resolved["resolution_diff_sha256"]:
        raise SystemExit(
            f"preclose-check: --resolution-sha256 {given or '(none)'} is not the sha256 of the "
            "resolution diff. Rebuild that diff with the preclose-check skill's hand-resolved "
            "rebase procedure, put it in the refuter's brief and pass the sha256sum of that "
            "file (harmonic-forge#1662, D92). Nothing recorded.")
    # Post-verdict finding 7: a refusal written before 3a2302b3 carries no
    # resolution digest or reviewed head, so it cannot be shown to be another
    # resolution; it blocks every rebase verdict on the issue (fail closed).
    # Rerun finding 1: a sentinel, not None, marks "no match", so a null entry
    # is a match (unreadable); both fields must be non-empty strings.
    def _blocks(item: object) -> bool:
        if not isinstance(item, dict):
            return True
        digest, from_sha = item.get("resolution_diff_sha256"), item.get("from_sha")
        if not (isinstance(digest, str) and digest and isinstance(from_sha, str) and from_sha):
            return True
        return (item.get("sha") == head_sha
                or (digest == resolved["resolution_diff_sha256"] and from_sha == entry.get("sha")))
    no_match = object()
    refused = next((item for item in ((prior or {}).get("rebase_refusals") or []) if _blocks(item)),
                   no_match)
    if refused is not no_match and not isinstance(refused, dict):
        refused = {"sha": "(unreadable refusal record)", "reason": "unreadable"}
    if refused is not no_match:
        # Operator D10 (preclose review 1 R2): a finding on a resolution sticks
        # to it, so a later clean call cannot record it again, under this head
        # or an amended one carrying the same resolution of the same reviewed
        # head (preclose review 2 P1, sticky-wicket PATCH).
        raise SystemExit(
            f"preclose-check: --rebase-verdict: this resolution (refused at "
            f"{str(refused.get('sha'))[:12]}, {local_time(refused.get('recorded_at'))}) was refused for a "
            f"finding ({refused.get('reason')}); correct the resolution (D10). Nothing recorded.")
    identity = local_change_identity(args.main, head_sha)
    if identity.get("merge_base_sha") != resolved["replay_base"]:
        raise SystemExit(
            f"preclose-check: --rebase-verdict: {head_sha[:12]}'s merge base against {args.main} "
            f"({str(identity.get('merge_base_sha'))[:12]}) is not the replay base "
            f"{resolved['replay_base'][:12]} (pitch N5). Nothing recorded.")
    # (e)
    require_recorded_envelope(args.envelope)
    call_id, _carve = require_bound_envelope(args.envelope, repo, args.issue, head_sha, prior,
                                             rebase=True)
    envelope_sha = envelope_digest(args.envelope)
    refuse_reused_envelope(prior, envelope_sha, skip=False)
    provenance = compute_provenance(args.envelope, False, getattr(args, "own_model", None))
    if not provenance.startswith(PROVENANCE_TRIGGERED[0]):
        raise SystemExit("preclose-check: --rebase-verdict needs a cross-family call that ran; "
                         f"got {provenance!r}. Retry the call; a fallback is not a read. "
                         "Nothing recorded.")
    brief = _brief_refusal(args, resolved, head_sha)
    if brief:
        raise SystemExit(f"preclose-check: --rebase-verdict: {brief} (D30). Nothing recorded.")
    # (f) D26 and pitch N1; D10: the refusal is recorded against this head
    what = (f"the findings file holds {len(findings)} finding(s), dismissed ones included"
            if findings else envelope_finding(args.envelope))
    if not what:
        # Operator D13 (preclose review 2 P3): any other call that read this
        # head or this resolution diff and was not all-confirmed blocks too.
        what = _ledger_finding(repo, args.issue, resolved, head_sha)
    if what and _PROBING:
        # harmonic-forge#1938: the real refusal text, with no sticky record.
        raise SystemExit(REBASE_FINDING.format(what=what))
    if what:
        _record_rebase_refusal(repo, args.issue, prior, head_sha, what, call_id,
                               resolved["resolution_diff_sha256"], entry.get("sha"))
        raise SystemExit(REBASE_FINDING.format(what=what))
    cross_ms = cross_family_ms(args)
    # (g) D25, read per D29 and pitch N2
    hostile = (args.threat_model == "hostile-author" or preclose_passes.recorded_hostile(prior)
               or route_declares_hostile(repo, args.issue))
    fields = None
    grant = None
    if hostile:
        imc_refusal(repo, args.issue, "--rebase-verdict on a hostile-author issue (its FORCE "
                    "rebase grant)")
        require_force_grant(repo, args.issue, head_sha, "rebase")
    fields = preclose_passes.rebase_verdict_fields(
        prior, pass_sha=last.get("sha"), from_entry=entry, identity=identity, resolved=resolved,
        provenance=provenance, call_id=call_id, cross_family_ms=cross_ms,
        envelope_sha256=envelope_sha)
    if hostile:
        grant = reserve_force_grant(repo, args.issue, head_sha, "rebase")
        fields["rebase_verdict"]["grant"] = grant.get("comment_url")
    if _PROBING:
        raise ProbeStop("no FORCE line needed: a good-faith rebase verdict takes no grant",
                        handover=False)
    try:
        path = write_receipt(repo, args.issue, preclose_passes.reviewed_head(prior),
                             (prior or {}).get("refuters", 0),
                             status=(prior or {}).get("status", "complete"), extra=fields)
    except BaseException:
        if grant is not None:
            emit_force(repo, args.issue, head_sha, "rebase", 0, grant,
                       outcome="reserved-not-recorded")
        raise
    if grant is not None:
        emit_force(repo, args.issue, head_sha, "rebase", 0, grant)
    # (h)
    print(f"preclose-check: rebase verdict recorded for {repo}#{args.issue} at {head_sha[:12]} "
          f"(from {str(entry.get('sha'))[:12]}); not a pass.")
    print(f"  receipt: {path}")
    print(f"  {provenance}")
    print(f"  resolution_diff_sha256: {resolved['resolution_diff_sha256']} "
          f"({', '.join(resolved['paths'])})")
    print(f"  merge with: gh pr merge <PR> --match-head-commit {head_sha}")
    return 0


if __name__ == "__main__":
    main()
