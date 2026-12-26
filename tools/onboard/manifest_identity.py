#!/usr/bin/env python3
"""Per-project GitHub identity for lane tooling (harmonic-forge#804).

`projects.toml` records an `account` per project, but until this module only the
belt read it. Every other tool ran `gh` as whichever login was globally active,
so one account got a `404` on another account's repo and none of the lane
tooling could operate there at all.

**The mechanism is one `GH_CONFIG_DIR` per process, set at the entrypoint.** Every
`gh` child inherits it, so no call site needs wrapping and a new runner cannot
reintroduce the bug. It points at the project's `gh-as` slot
(`${GH_ACCT_HOME:-~/.config/gh-accounts}/<account>`). The global login is never
switched: no `gh auth switch`, no write to `hosts.yml`.

**An inherited `GH_TOKEN` is stripped, not tolerated.** `gh` gives `GH_TOKEN`
precedence over `GH_CONFIG_DIR` (tested 2026-09-28: one account's `GH_TOKEN` plus
another account's slot resolves to the token's account), so leaving one exported
would silently defeat the slot while every check still looked wired.

**Fails loudly on an unknown repo or a wrong login.** An unregistered repo raises
rather than falling back to the global login, and a slot that authenticates as a
different login exits non-zero before any write (R-0015).

Which slot an account runs on (a lane slot or the account slot) is
`manifest_slots.selection`, from `projects.toml`'s `[accounts]` (harmonic-forge#1528).
Hooks import from `tools/onboard/`, never the reverse, and `slot_env` makes no `gh`
call, so a hook can use it without a network probe.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import manifest_slots
from manifest import ManifestError, Project, by_repo, load
from manifest_protocol import normalize_repo, origin_repo

#: Both take precedence over `GH_CONFIG_DIR` in `gh`, so both are removed.
STRIPPED_TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN")

#: slot dir -> login it was verified to authenticate as, per process.
_VERIFIED: dict[str, str] = {}


def slot_dir(account: str) -> Path:
    """The `gh-as` config directory for an account. A relative `GH_ACCT_HOME` is
    refused, as the launcher refuses it (harmonic-forge#1507, #1528)."""
    home = os.environ.get("GH_ACCT_HOME")
    base = Path(home).expanduser() if home else Path.home() / ".config" / "gh-accounts"
    if not base.is_absolute():
        raise ManifestError(f"GH_ACCT_HOME {home!r} is not an absolute path")
    return base / account


def account_for(repo: str, path: Path | None = None) -> str:
    """The account a repo's lane tooling acts as. Never falls back."""
    key = normalize_repo(repo)
    project = by_repo(path).get(key)
    if project is None:
        raise ManifestError(
            f"no [[project]] entry for {key}; refusing to fall back to the "
            "global gh login")
    if not project.account:
        raise ManifestError(
            f"{key} is registered but declares no `account`; its identity "
            "cannot be resolved")
    return project.account


def account_for_origin(url: str, path: Path | None = None, *, checkout: Path | None = None) -> str:
    """The account a lane checkout whose origin is `url` acts as
    (harmonic-forge#1507 reforge). One normalization, one exact refusal rule
    (`manifest_protocol.origin_repo`), one direct lookup: the key is looked up
    directly, never through `account_for`, which would normalize again.

    On a base miss, `checkout`'s main-checkout overlay may register this exact
    key (harmonic-forge#1527). This is the launcher's call, one of the overlay's
    three acting consumers (R1). Here only it and `apply_project_identity` (posting
    entrypoints, harmonic-forge#1579) reach one; no gate, hook or slot does."""
    key = origin_repo(url)
    project = by_repo(path).get(key)
    if project is None and checkout is not None:
        import manifest_overlay  # noqa: PLC0415 -- R1: the overlay is reached from here only
        project = manifest_overlay.path_project(Path(checkout).expanduser().resolve(), None, path)
    if project is None or project.repo != key:
        raise ManifestError(f"no [[project]] entry for {key}; refusing to fall back to the "
                            "global gh login")
    if not project.account:
        raise ManifestError(f"{key} is registered but declares no `account`")
    return project.account


def project_for_path(path: str | Path, manifest: Path | None = None) -> Project:
    """The project whose checkout or lane worktree contains `path`.

    Matches the checkout, any `Project.worktrees` entry, or a subdirectory of
    either, preferring the deepest match. Worktrees are named from the CHECKOUT
    DIRECTORY and may live outside its parent (harmonic-forge's `worktree_dir`),
    which is why this reads `Project.worktrees` rather than guessing a sibling.
    """
    target = Path(path).expanduser().resolve()
    best: tuple[int, Project] | None = None
    for project in load(manifest):
        roots = [r for r in [project.checkout, *project.worktrees] if r is not None]
        for root in roots:
            if target == root or root in target.parents:
                if best is None or len(root.parts) > best[0]:
                    best = (len(root.parts), project)
    if best is None:
        raise ManifestError(f"{target} is not inside any registered checkout or lane worktree")
    return best[1]


def workspaces(manifest: Path | None = None) -> list[str]:
    """Every workspace an onboarded project declares, sorted and distinct (harmonic-forge#917).

    The belt's canonical table is generated from this, one entry per lane per
    workspace. Adding a workspace also adds three belt commands, which
    `watch_lane_posts.py`'s module docstring and `skills/belt-and-suspenders/
    DESIGN.md` list by hand; `test_belt_skill_matches_table.py` fails until both
    show them, by design (harmonic-forge#917 preclose). Here rather than in
    `manifest.py`, which is at R-0006's cap.
    """
    return sorted({p.workspace for p in load(manifest) if p.onboarded and p.workspace})


def workspace_for(path: str | Path | None, manifest: Path | None = None) -> str:
    """The workspace of the onboarded project that owns `path` (harmonic-forge#917).

    A checkout or its `-lane2`/`-lane3` worktree resolves through
    `project_for_path`. A per-issue worktree (`~/Harmonic_Projects/.worktrees/
    <repo>-<issue>-impl`) is registered nowhere, so on a miss this asks git for
    the worktree's common dir, whose parent is the main checkout, and retries
    there. Raises `ManifestError` naming `path` when neither resolves, including
    a stale worktree git no longer recognizes: an unresolved session must never
    read as some default workspace.
    """
    if not path:
        raise ManifestError("no path to resolve a workspace from")
    target = Path(path).expanduser()
    try:
        project = project_for_path(target, manifest)
    except ManifestError:
        try:
            result = subprocess.run(
                ["git", "-C", str(target), "rev-parse", "--path-format=absolute",
                 "--git-common-dir"],
                capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ManifestError(f"{target}: cannot resolve a workspace ({exc})") from exc
        if result.returncode != 0 or not result.stdout.strip():
            raise ManifestError(
                f"{target} is not inside any onboarded checkout, lane worktree, or a "
                "git worktree of one; no workspace") from None
        project = project_for_path(Path(result.stdout.strip()).parent, manifest)
    if not project.onboarded or not project.workspace:
        raise ManifestError(f"{target}: {project.name} declares no workspace")
    return project.workspace


def slot_env(repo: str, path: Path | None = None) -> dict[str, str]:
    """`os.environ` with the repo's slot injected and tokens removed. No probe. For
    hooks and multi-repo sweeps, which pass it as a per-subprocess `env=`."""
    env = {k: v for k, v in os.environ.items() if k not in STRIPPED_TOKEN_VARS}
    slot, token = manifest_slots.selection(account_for(repo, path), os.environ.get("LANE"), path)
    env["GH_CONFIG_DIR"] = str(slot)
    if token is not None:
        # harmonic-forge#1396: a lane child runs on its slot's file token, never the
        # shared keyring; a token-less lane slot gets a sentinel gh cannot use.
        env["GH_TOKEN"] = token or LANE_SLOT_MISSING_TOKEN
    return env


#: harmonic-forge#1396: what a lane child carries as GH_TOKEN when its lane slot
#: has no file token. Not a credential; GitHub rejects it, so the call fails.
LANE_SLOT_MISSING_TOKEN = "lane-slot-has-no-token-harmonic-forge-1396"


def _hosts_file_token(slot: Path) -> str:
    """The slot's file token: its bare `token` file first (harmonic-forge#1577 AC6,
    `projects_token.slot_token` semantics, written by `projects_token.py migrate`),
    else the `oauth_token` a `--insecure-storage` login wrote to its hosts.yml."""
    try:
        bare = (slot / "token").read_text(encoding="utf-8").strip()
        if bare:
            return bare
    except (OSError, ValueError):
        pass
    try:
        for line in (slot / "hosts.yml").read_text(encoding="utf-8").splitlines():
            match = re.match(r"\s*oauth_token:\s*(\S+)", line)
            if match:
                return match.group(1)
    except OSError:
        return ""
    return ""


def slot_env_or_none(repo: str | None, path: Path | None = None) -> dict[str, str] | None:
    """`slot_env`, or None when the repo is missing or unregistered.

    For hooks, which fail open on anything they cannot resolve rather than block
    a session: None means "inherit the caller's environment", exactly what they
    did before this module existed. Never raises and never probes.
    """
    if not repo:
        return None
    try:
        return slot_env(repo, path)
    except ManifestError:
        return None


def repo_for_path_or_none(path: str | Path | None) -> str | None:
    """The registered repo whose checkout or lane worktree contains `path`, else None.

    For hooks: it lets them name the repo (and so its slot) before any `gh`
    call, and never raises, so an unregistered directory just falls back to what
    the hook did before.
    """
    if not path:
        return None
    try:
        return project_for_path(path).repo
    except (ManifestError, OSError):
        return None


class ProbeUnavailable(RuntimeError):
    """`gh api user` failed for a reason that says nothing about the slot's credential."""


#: stderr fragments `gh` prints when the credential itself is missing or rejected.
AUTH_FAILURE_MARKERS = ("401", "not logged in", "bad credentials", "authentication",
                         "gh auth login", "no oauth token")


def _probe_login(env: dict[str, str] | None = None) -> str:
    """The login `gh` authenticates as under `env` (default: the current environment).

    Returns '' when the credential is missing or rejected. Raises `ProbeUnavailable`
    when the probe could not decide (network, 5xx, timeout, budget refusal): that is
    not evidence the slot is broken, and must not send the operator to re-login.
    """
    try:
        result = subprocess.run(["gh", "api", "user", "--jq", ".login"],
                                capture_output=True, text=True, timeout=30,
                                env=os.environ if env is None else env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProbeUnavailable(f"{type(exc).__name__}: {exc}") from exc
    if result.returncode == 0:
        return result.stdout.strip()
    stderr = (result.stderr or "").strip()
    if any(marker in stderr.lower() for marker in AUTH_FAILURE_MARKERS):
        return ""
    raise ProbeUnavailable(stderr.splitlines()[0] if stderr else f"gh exited {result.returncode}")


def apply_project_identity(repo: str, path: Path | None = None) -> str:
    """Point this process's `gh` at the repo's slot, and refuse a wrong login.

    Call once per entrypoint, right after the repo is resolved and before the
    first `gh` call. Returns the account. The probe runs once per slot per
    process; a mismatch exits non-zero before the caller can write anything.

    An overlay-only repo (harmonic-forge#1579, ruling D11 as amended by D14) never
    uses a credential slot. Outside a lane it takes the launcher's `ambient` mode
    (`manifest_slots.launch_identity`), leaving GH_CONFIG_DIR and tokens untouched,
    so the session's current `gh` login posts. That login must equal the account
    or, for an organization owner, have push (`manifest_invoking.org_push`).
    Inside a lane (LANE 1-3) it refuses before any `gh` call: the ambient login
    there is the shared keyring's, which F1466 forbids in lanes (ruling D14).
    """
    import manifest_invoking  # noqa: PLC0415 -- harmonic-forge#1579: posting entrypoints only
    if normalize_repo(repo) not in by_repo(path):
        account = manifest_invoking.project_for_repo(repo, path=path).account
        if not account:
            raise ManifestError(f"{normalize_repo(repo)} is registered but declares no "
                                "`account`; its identity cannot be resolved")
        if os.environ.get("LANE") in manifest_slots.LANES:
            raise SystemExit(
                f"identity: {normalize_repo(repo)} is registered only by its forge.toml; "
                "overlay-only posting is not available inside a lane until "
                "harmonic-forge#1627 (ruling D14 on #1579); post from outside a lane")
        try:
            login = _probe_login()
        except ProbeUnavailable as exc:
            raise SystemExit(
                f"identity: could not verify the ambient gh login for account {account} "
                f"(gh api user failed: {exc}); retry when GitHub is reachable") from exc
        if not login:
            raise SystemExit(f"identity: the ambient gh login is not authenticated; {repo} "
                             "is registered only by its .claude/forge.toml (harmonic-forge#1579)")
        if login.lower() != account.lower() and not manifest_invoking.org_push(repo, path):
            raise SystemExit(
                f"identity mismatch: {repo} needs {account}, the ambient gh login is {login}")
        return account
    account = account_for(repo, path)
    # harmonic-forge#1470: a lane keeps its own slot and token, never the shared one.
    slot, lane_token = manifest_slots.selection(account, os.environ.get("LANE"), path)
    if lane_token == "":
        raise SystemExit(
            f"identity: lane {os.environ.get('LANE')} has no token in {slot} (its token file "
            f"or hosts.yml); refusing to fall back to the shared {account} slot (harmonic-forge#1470)")
    os.environ["GH_CONFIG_DIR"] = str(slot)
    for var in STRIPPED_TOKEN_VARS:
        os.environ.pop(var, None)
    if lane_token:
        os.environ["GH_TOKEN"] = lane_token

    login = _VERIFIED.get(str(slot))
    if login is None:
        try:
            login = _probe_login()
        except ProbeUnavailable as exc:
            raise SystemExit(
                f"identity: could not verify slot {slot} for account {account} "
                f"(gh api user failed: {exc}); this is not evidence the slot is broken, "
                "retry when GitHub is reachable") from exc
        if not login:
            raise SystemExit(
                f"identity: slot {slot} for account {account} is not "
                f"authenticated (repair with: gh-as --init {account})")
        _VERIFIED[str(slot)] = login
    if login.lower() != account.lower():
        raise SystemExit(
            f"identity mismatch: {repo} needs {account}, slot authenticates as {login}")
    return account
