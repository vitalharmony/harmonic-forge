"""`doctor`'s checks on the app repo and its config (harmonic-forge#1533).

The overlay's fourth reader, by operator ruling on harmonic-forge#1533: it reads
an app repo's `.claude/forge.toml` only to report on it, and no gate, hook or
lookup ever sees the answer. Each check yields `(level, message, fix)`.
"""
from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import doctor_forge_checks as forge  # noqa: E402
import forge_onboard_install as foi  # noqa: E402
import manifest  # noqa: E402
import manifest_git  # noqa: E402
import manifest_identity  # noqa: E402
import manifest_overlay  # noqa: E402
import manifest_slots  # noqa: E402
from doctor_forge_checks import Context, Rows, instance, q  # noqa: E402
from manifest_protocol import ManifestError  # noqa: E402
from manifest_validate import parse_version  # noqa: E402

LANES = ("1", "2", "3")


def _project(ctx: Context):
    """The app repo's project, or None: nothing registers it, or its config is
    refused. `config` reports both, so the checks after it stay quiet."""
    try:
        base = manifest.by_repo().get(manifest_git.origin_of(ctx.repo_root))
        return manifest_overlay.path_project(ctx.repo_root, base)
    except (ManifestError, UnicodeDecodeError):
        return None


def _origin(ctx: Context) -> str:
    return forge.git(ctx.repo_root, "remote", "get-url", "origin").strip()


def _instance_rows() -> Rows:
    try:
        instance._read()
    except ValueError as exc:
        yield "error", str(exc), "correct what the message names"
        return
    for reader in (instance.lane_hook_overlay, instance.lane3_policy, instance.codex_hook_paths,
                   instance.projects_root, instance.forge_root, instance.timezone):
        try:
            reader()
        except ValueError as exc:
            yield "error", str(exc), "correct that key in the file the message names, above any [table]"


def config(ctx: Context) -> Rows:
    base = None
    try:
        base = manifest.load()
    except ManifestError as exc:
        yield "error", str(exc), f"correct {q(str(manifest.manifest_path()))}"
    except UnicodeDecodeError as exc:  # caught here, not in the loader: a hook that fails on this file must still block
        yield "error", f"cannot read {manifest.manifest_path()}: {exc}", f"correct {q(str(manifest.manifest_path()))}"
    yield from _instance_rows()
    if ctx.repo_root is None:
        why = f"{ctx.repo} is not inside a git checkout"
        try:
            forge.git(ctx.repo, "rev-parse", "--show-toplevel")
        except RuntimeError as exc:
            why = str(exc)  # git's own reason, and its fix when it has one
        yield ("error", why, "do what git says, or name your app checkout: "
               + shlex.join(["python3", str(HERE / "doctor.py"), "--repo"]) + " <your app checkout>")
        return
    if base is None:
        return  # every lookup below reads projects.toml first
    try:
        manifest_git.main_checkout(ctx.repo_root)
    except ManifestError:
        pass  # no main worktree, as in a bare repo: no forge.toml is read there, and launch_identity decides
    else:
        try:
            manifest_overlay.project_for_checkout(ctx.repo_root)
        except ManifestError as exc:
            yield "error", str(exc), "correct the file the message names, then rerun doctor"
            return
    refusals: dict[str, list[str]] = {}
    for lane in LANES:
        try:
            manifest_slots.launch_identity(_origin(ctx), ctx.repo_root, lane)
        except (ManifestError, RuntimeError) as exc:  # RuntimeError: no origin
            refusals.setdefault(str(exc), []).append(lane)
    for message, lanes in refusals.items():
        yield ("error", f"lane {', '.join(lanes)} would refuse to launch: {message}",
               "correct what the message names; an app no file registers needs .claude/forge.toml in its main "
               "checkout with [project] name, prefix, repo = \"<origin owner/name>\" and account = \"<owner>\", "
               "or a [[project]] entry in projects.toml")


def min_version(ctx: Context) -> Rows:
    project = _project(ctx)
    want = project.min_version if project else None
    if want is None or (ctx.current and parse_version(ctx.current) >= parse_version(want)):
        return
    # On `main`, never `switch`: that would take the checkout off its branch.
    yield ("error", f"{project.repo} needs forge {want} or later; this checkout holds {ctx.current or 'no release'}",
           # The depth fetches a shallow clone's missing history, and changes nothing in a full one.
           f"git -C {q(str(ctx.root))} pull --ff-only --tags" + (" --depth=2147483647" if ctx.current is None else "")
           if ctx.on_main else f"{ctx.switch(want)}  # or any newer release")


def lane_env(ctx: Context) -> Rows:
    name = ctx.standing_in.name
    if foi._LANE_SUFFIX.fullmatch(name) and not os.environ.get("LANE"):
        yield "error", f"inside {name} with LANE unset", f"start the session with lane{name.rpartition('-lane')[2]}"


def worktrees(ctx: Context) -> Rows:
    try:
        plan = foi.plan_worktrees(ctx.repo_root)
    except foi.InstallError as exc:
        yield "error", str(exc), f"correct what the message names, then {ctx.install()}"
        return
    for path, check in plan:
        if check is None:
            yield "error", f"lane worktree missing: {path}", ctx.install()
        elif check.status == foi.FAIL:
            yield "error", check.detail, f"correct what the message names, then {ctx.install()}"


def _only_in_hosts(slot: str) -> bool:
    """The slot's token is in hosts.yml and its `token` file is absent or empty.
    The launcher refuses a lane there (harmonic-forge#1577)."""
    try:
        if (Path(slot) / "token").read_text(encoding="utf-8").strip():
            return False
    except (OSError, ValueError):
        pass
    return bool(manifest_identity._hosts_file_token(Path(slot)))


def lane_tokens(ctx: Context) -> Rows:
    project = _project(ctx)
    if project is None:
        return
    migrate = shlex.join(["python3", str(ctx.root / "tools" / "gh" / "projects_token.py"), "migrate"])
    shared = set()
    for lane in LANES:
        try:
            mode, account, slot, _token = manifest_slots.launch_identity(_origin(ctx), ctx.repo_root, lane)
        except ManifestError:
            continue  # `config` reports it
        if mode != "lane":
            shared.add((mode, account, slot))
        elif not manifest_identity._hosts_file_token(Path(slot)):
            yield ("warning", f"lane {lane} has no gh token in {slot}; its launcher will refuse",
                   f"GH_CONFIG_DIR={q(slot)} gh auth login --with-token --insecure-storage && "
                   f"{migrate} {q(Path(slot).name)}")
        elif _only_in_hosts(slot):
            yield ("warning", f"lane {lane}'s gh token is only in {slot}/hosts.yml; its launcher will refuse",
                   f"{migrate} {q(Path(slot).name)}")
    for mode, account, slot in sorted(shared):
        if mode == "slot" and _only_in_hosts(slot):
            yield ("warning", f"lanes 1-3's gh token is only in {slot}/hosts.yml; their launchers will refuse",
                   f"{migrate} {q(Path(slot).name)}")
        first = f"register {project.repo} in projects.toml with a [[project]] entry, then " if mode == "ambient" else ""
        yield ("warning", f"lanes 1-3 share one gh login ({account})",
               f"{first}declare [accounts.{account}] lane_slots = true in projects.toml and log each lane slot in")


#: `(check, what it needs, function)`, run after the forge root's own checks.
CHECKS = (
    ("config", (), config), ("min_version", ("root", "repo_root"), min_version),
    ("lane_env", ("standing_in",), lane_env), ("worktrees", ("root", "repo_root"), worktrees),
    ("lane_tokens", ("root", "repo_root"), lane_tokens))
