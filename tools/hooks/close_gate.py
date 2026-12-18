"""The close and merge gates as one decision, shared by the PreToolUse hooks
and the gh shim (harmonic-forge#1447).

The hooks read a Bash command's text; the shim reads the real argv `gh`
receives, so no shell spelling (an alias, `xargs`, `$G`, a function, a
comment hiding a reserved word) that reaches `gh` by PATH lookup can hide a
close or merge from it. One naming the real binary through an expansion, or a
runner that resets PATH (`command -p`, `env -i`), skips the shim: a known
residual (harmonic-forge#1498). Both call
the same decisions here: `block_missing_preclose_inspection.decide_targets`
(the preclose label and receipt) and
`block_undetermined_phase_close.segment_verdict` (the shipped-evidence
phase rule) and `block_data_migration_close.decide_target` (the
data-migration label, harmonic-forge#1498 reforge). The hooks stay fail-open;
the shim runs them in strict mode, where any read refuses (`GateReadError`).
An IMC key's close that `batch_auth.decide` allows without a prompt
(harmonic-forge#1933, R-0415) still reaches this strict shim, and its deny wins.
"""
from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


@dataclass
class _State:
    strict: bool = False
    gh_bin: str | None = None


STATE = _State()


class GateReadError(Exception):
    """A read the gate needs could not be made (strict mode only)."""


def unread(args, why: str) -> None:
    """What a hook's `_gh` returns for a failed read: None (fail open) on the
    hook path, a raised `GateReadError` on the shim path."""
    if STATE.strict:
        raise GateReadError(f"could not read `gh {' '.join(map(str, args))}` ({why})")
    return None


@contextlib.contextmanager
def strict(gh_bin: str | None) -> Iterator[None]:
    saved = (STATE.strict, STATE.gh_bin)
    STATE.strict, STATE.gh_bin = True, gh_bin
    try:
        yield
    finally:
        STATE.strict, STATE.gh_bin = saved


PREFIX = "gh-shim: refused (close/merge gate, harmonic-forge#1447): "


def shim_verdict(argv: list[str], *, cwd: str, real_gh: str) -> str | None:
    """None to let the shim run `gh argv`; otherwise the refusal it prints.
    Any exception is the caller's to refuse on (fail closed).

    Deny by default (harmonic-forge#1447 reforge): `gh_argv.decide` allows
    only the calls it can prove cannot close or merge, binds `issue close`,
    `pr merge` and every other issue/PR REST mutation to one target, and
    refuses everything it cannot parse."""
    import gh_argv  # noqa: PLC0415
    BUILTINS = frozenset(gh_argv.load_table()["builtins"])  # noqa: N806
    argv = list(argv)
    if not argv:
        return None
    if argv[0].startswith("-") and len(argv) > 1:
        # harmonic-forge#1605 (operator ruling Q10 a): the shim's argv is the
        # real one, after bash expanded it, so a leading repo flag before a
        # read path is the hooks' same allowed read and runs.
        import gh_argv_adapters  # noqa: PLC0415
        if gh_argv_adapters._leading_repo_read(argv, dict(os.environ)) is not None:
            return None
        # gh dispatches the words after a root flag, so `gh --help issue close 5
        # --help=false` runs the close: a root flag is allowed only alone
        # (harmonic-forge#1447 post-verdict).
        return PREFIX + (f"`gh {argv[0]}` followed by more arguments runs them as a command; "
                         "put the subcommand first")
    if argv[0] not in BUILTINS:
        # Sticky-wicket epoch 2: the gate expands no alias. Every root outside the
        # static, checked-in builtin set (a config alias like `co`, a `!` alias, an
        # extension) refuses, so what is validated is what gh runs.
        return PREFIX + (f"`gh {argv[0]}` is not a gh builtin (gh {gh_argv.load_table()['gh_version']}); "
                         "aliases and extensions are refused through the shim, so spell the builtin "
                         "command (for example `gh pr checkout`, not `gh co`)")
    if argv[0] not in gh_argv.GATED_ROOTS:
        return None
    verdict = gh_argv.decide(argv, dict(os.environ))
    if verdict.action == "allow":
        return None
    if verdict.action == "refuse":
        return PREFIX + verdict.reason
    target = verdict.target
    # harmonic-forge#1577 reforge pass 1 fixes: the consent ticket is spent (or,
    # for another argv, voided) at the shim's first decision for its target,
    # before any other gate, so a call those gates refuse leaves no ticket behind.
    consent = _consent_verdict(target, argv, dict(os.environ))
    if consent:
        return consent
    import block_data_migration_close as migration  # noqa: PLC0415
    import block_missing_preclose_inspection as preclose  # noqa: PLC0415
    import block_undetermined_phase_close as phase  # noqa: PLC0415
    tokens = list(target.tokens)
    try:
        with strict(real_gh):
            decided = preclose.decide_targets(
                [(target.repo, target.number, target.kind, target.exempt)], cwd,
                lambda _number: list(target.heads), strict_repo=True)
            if decided:
                return PREFIX + decided[0]
            decided = phase.segment_verdict(tokens, cwd, {}, strict_repo=True)
            if decided:
                return PREFIX + decided[0]
            if target.kind == "issue":
                # The real argv, cwd and env: no shell spelling or rebinding hides
                # a data-migration close here (harmonic-forge#1498 reforge).
                denied = migration.decide_target(target.repo, target.number, cwd, strict_repo=True)
                if denied:
                    return PREFIX + denied
    except GateReadError as exc:
        return (PREFIX + f"{exc}; a close or merge fails closed when its gate cannot be "
                "evaluated. Retry once GitHub is reachable.")
    return None


def _merge_flags(target, argv: list[str]) -> str:
    """The retype form keeps a merge's method flag and `--match-head-commit` from
    the bound argv, so the printed line is one gh accepts non-interactively
    (harmonic-forge#1577 reforge pass 2, survivor 2). The flags are read by the
    contract owner `gh_argv.parse`, so a short-flag cluster (`-sd`) keeps its
    method; each method is emitted in its canonical long form when its effective
    (last) value is true, in order of first appearance (harmonic-forge#1814). An
    `ArgvError` propagates: `decide` already parsed this argv, and the shim
    refuses on any exception."""
    import gh_argv  # noqa: PLC0415
    if target.kind != "pr":
        return ""
    parsed = gh_argv.parse(list(argv))
    kept: list[str] = []
    for flag, _ in parsed.flags:
        if flag in ("--merge", "--rebase", "--squash") and flag not in kept \
                and parsed.last(flag) == "true":
            kept.append(flag)
    head = parsed.last("--match-head-commit")
    if head is not None:
        kept += ["--match-head-commit", head]
    return "".join(f" {word}" for word in kept)


def _consent_verdict(target, argv: list[str], env: dict[str, str]) -> str | None:
    """harmonic-forge#1577 AC5: in a lane (LANE 1-3, or GH_CONFIG_DIR naming a
    lane slot, whether or not GH_TOKEN was already set) a bound close or merge
    runs only by spending a live consent ticket batch_gate minted for this repo,
    number and kind and for exactly this argv; a ticket for the target minted for
    another argv is consumed and refused (reforge pass 1 fixes). The key is read
    from the real argv alone: a close or merge
    whose argv does not name its repo with `-R` (a bare number, or a repo from
    GH_REPO or the checkout) is refused, never resolved (reforge, pass 2)."""
    import consent_ticket  # noqa: PLC0415
    if not consent_ticket.required(env):
        return None
    verb = "issue close" if target.kind == "issue" else "pr merge"
    repo = target.repo
    retype = f"`gh {verb} {target.number} -R {repo or 'owner/repo'}{_merge_flags(target, argv)}`"
    if not consent_ticket.named_repo(argv, repo):
        return (PREFIX + f"`gh {verb} {target.number}` does not name its repository with -R: "
                "in a lane a close or merge runs only with an explicit `-R owner/repo` "
                f"(harmonic-forge#1577). Retype it as {retype}, in its own Bash call.")
    if str(target.number) in argv and consent_ticket.spend(repo, target.number, target.kind, argv):
        return None
    return (PREFIX + f"no consent ticket for {repo}#{target.number} ({target.kind}) matching this "
            "exact call: a lane's close or merge runs only as the gh call the close/merge hook "
            "approved, word for word, in that same Bash call and within 60 minutes of its ask; "
            "a refused or different call uses the ticket up (harmonic-forge#1577). "
            f"Retype it as {retype}, in its own Bash call.")
