"""`doctor`'s checks on the forge checkout and the machine (harmonic-forge#1533).

Each check yields `(level, message, fix)`. Every fact is read through its
existing owner: `forge_onboard_install` for the root, the launcher links and
PATH, `manifest_validate` for the version grammar, `_lane_cleanup.sh` for the
sleep inhibitor. Nothing here writes, and nothing here reads an app repo's config.
"""
from __future__ import annotations

import functools
import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import forge_onboard as fo  # noqa: E402
import forge_onboard_install as foi  # noqa: E402
import instance as instance  # noqa: E402  (re-exported to doctor_repo_checks)
import manifest_git  # noqa: E402
from doctor import MIN_PYTHON  # noqa: E402
from manifest_protocol import ManifestError  # noqa: E402
from manifest_validate import parse_version  # noqa: E402

Rows = Iterator[tuple[str, str, str]]
MIN_BASH = (4, 4)
q = shlex.quote


def run(cmd: list[str], *, timeout: int = 10, quiet: bool = False, **env: str) -> subprocess.CompletedProcess:
    """Never raises: 127 when the command cannot start, 124 when it takes too long.
    `quiet` drops stdout unread. No child prompts, and none writes bytecode."""
    try:
        return subprocess.run(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL if quiet else subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, errors="replace", timeout=timeout, start_new_session=True,
            env={**os.environ, **fo.NON_INTERACTIVE_ENV, "PYTHONDONTWRITEBYTECODE": "1", **env})
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"no answer in {timeout} seconds")


def git(root: Path, *args: str) -> str:
    """git's output, or RuntimeError, which the caller's check reports."""
    proc = fo._git(list(args), root)
    if proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed in {root}: {fo._why(proc)}")
    return proc.stdout


def versions(names: list[str]) -> list[str]:
    """The `vX.Y.Z` names among these, oldest first."""
    found = []
    for name in names:
        try:
            found.append((parse_version(name), name))
        except ManifestError:
            continue
    return [name for _version, name in sorted(found)]


def branch(root: Path) -> str | None:
    """The branch HEAD is on, or None when detached."""
    proc = fo._git(["symbolic-ref", "-q", "--short", "HEAD"], root)
    if proc.returncode not in (0, 1):
        raise RuntimeError(f"git symbolic-ref failed in {root}: {fo._why(proc)}")
    return proc.stdout.strip() or None


class Context:
    """What every check is given. `root` and `repo_root` are None when they could
    not be found; `forge_root` and `config` report why."""

    def __init__(self, repo: Path) -> None:
        base = Path(os.environ.get("MISE_ORIGINAL_CWD", ".")) if under_mise() else Path(".")
        self.repo = Path(os.path.abspath(base / repo))
        self.bin_dir = Path.home() / ".local" / "bin"
        self.root: Path | None = None
        self.root_error = ""
        try:
            self.root = foi.install_source()
        except foi.InstallError as exc:
            self.root_error = str(exc)
        top = fo._git(["rev-parse", "--show-toplevel"], self.repo)
        #: The app's MAIN checkout. `standing_in` is the checkout `--repo` names, when the caller is inside it.
        self.repo_root = Path(top.stdout.rstrip("\n")) if top.returncode == 0 and top.stdout.strip() else None
        try:
            inside = self.repo_root is not None and base.resolve().is_relative_to(self.repo_root)
        except OSError:  # the caller's folder was deleted
            inside = False
        self.standing_in = self.repo_root if inside else None
        try:
            self.repo_root = self.repo_root and manifest_git.main_checkout(self.repo_root)
        except ManifestError:
            pass  # `config` reports it

    @functools.cached_property
    def on_main(self) -> bool:
        """The channel, decided by the branch alone: `main` even when HEAD is also a tag."""
        return branch(self.root) == "main"

    @functools.cached_property
    def head_tag(self) -> str | None:
        return (versions(git(self.root, "tag", "--points-at", "HEAD").split()) or [None])[-1]

    @functools.cached_property
    def current(self) -> str | None:
        """The release this checkout holds: its own tag, else the newest one behind it."""
        return self.head_tag or (versions(git(self.root, "tag", "--merged", "HEAD").split()) or [None])[-1]

    def install(self, *flags: str) -> str:
        repo = ["--repo", str(self.repo_root)] if self.repo_root else []
        return shlex.join(["python3", str(self.root / "tools/onboard/forge_onboard.py"), "--install", *flags, *repo])

    def switch(self, tag: str) -> str:
        at = f"git -C {q(str(self.root))}"
        return f"{at} fetch --tags origin && {at} switch --detach {tag}"


def under_mise() -> bool:
    return os.environ.get("MISE_TASK_NAME") == "doctor"


def published_repo() -> str:
    """`FORGE_REPO` from `tools/gh/_lane3_env.py`, the one place that spells it."""
    spec = importlib.util.spec_from_file_location("_lane3_env", HERE.parent / "gh" / "_lane3_env.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.FORGE_REPO


def on_wsl() -> bool:
    return bool(os.environ.get("WSL_DISTRO_NAME")) or os.path.exists("/proc/sys/fs/binfmt_misc/WSLInterop")


def forge_root(ctx: Context) -> Rows:
    if ctx.root is None:
        yield ("error", ctx.root_error,
               "correct the file the message names, or set forge_root in instance.toml or HARMONIC_FORGE_ROOT "
               "to the main forge checkout")


def checkout_tag(ctx: Context) -> Rows:
    at, described = f"git -C {q(str(ctx.root))}", git(ctx.root, "describe", "--tags", "--always").strip()
    if ctx.on_main:
        yield "info", f"main channel (git describe: {described})", f"{at} pull --ff-only"
    elif ctx.head_tag:
        yield "info", f"on tag {ctx.head_tag}", f"{at} ls-remote --tags origin"
    else:
        known = versions(git(ctx.root, "tag", "--list").split())
        yield ("error", f"checkout is off its tag (git describe: {described})",
               f"{at} switch " + (f"--detach {known[-1]}" if known else "main"))


def checkout_clean(ctx: Context) -> Rows:
    # `--no-optional-locks`: a plain `git status` rewrites .git/index. fsmonitor would start a daemon.
    entries = git(ctx.root, "--no-optional-locks", "-c", "core.fsmonitor=false", "status", "--porcelain", "-z",
                  "--untracked-files=no").split("\0")
    paths, index = [], 0
    while index < len(entries) and entries[index]:
        paths.append(entries[index][3:])
        index += 2 if entries[index][0] in "RC" or entries[index][1] in "RC" else 1  # then the old name
    if paths:
        more = f" and {len(paths) - 5} more" if len(paths) > 5 else ""
        yield ("error", f"uncommitted changes in {ctx.root}: {', '.join(paths[:5])}{more}",
               f"git -C {q(str(ctx.root))} stash  # or commit them")


def launchers(ctx: Context) -> Rows:
    names = foi._checker().LANES
    for name in names:
        target, src = ctx.bin_dir / name, ctx.root / "tools" / "lane" / name
        check, _was = foi._inspect_link(target, src, name, force=False, dry_run=True)
        if check.status == foi.OK and os.path.lexists(target):
            continue
        if check.status == foi.OK:
            yield "error", f"launcher missing: {target}", ctx.install()
        elif target.is_symlink():
            yield "error", f"{target} is a link to {os.readlink(target)}, not {src}", ctx.install("--force")
        else:
            yield "error", check.detail, f"move {q(str(target))} aside, then {ctx.install()}"
    inside = os.path.realpath(ctx.root) + os.sep
    for name in sorted(os.listdir(ctx.bin_dir)) if ctx.bin_dir.is_dir() else ():
        link = ctx.bin_dir / name
        if (name not in names and link.is_symlink() and not os.path.exists(link)
                and os.path.realpath(link).startswith(inside)):
            yield "error", f"left over: {link} points at {os.readlink(link)}, which is gone", f"rm {q(str(link))}"
    for check in foi.path_lines(ctx.bin_dir):
        line = check.detail.partition("add this line yourself: ")[2]
        yield "error", check.detail, line or "remove or reorder the earlier PATH entry"


def platform(ctx: Context) -> Rows:
    want, python = "%d.%d" % MIN_PYTHON, shutil.which("python3")
    if under_mise():
        yield ("info", "python3 not checked: mise run puts its pinned python first on PATH",
               shlex.join(["python3", str(HERE / "doctor.py"), "--repo", str(ctx.repo)]))
    else:
        proc = run([python or "python3", "-I", "-B", "-c",
                    "import sys; print('%d.%d' % sys.version_info[:2]); import tomllib"])
        found = re.fullmatch(r"(\d+)\.(\d+)", proc.stdout.strip())
        version = tuple(map(int, found.groups())) if found else None
        if version is None or version < MIN_PYTHON or proc.returncode != 0:
            why = (f"is {found.group()}" if version and version < MIN_PYTHON
                   else "has no tomllib" if version else f"does not run ({fo._why(proc)})")
            yield ("error", f"the hooks' python3 ({python or 'not on PATH'}) {why}; they need {want} or later "
                            "with tomllib", f"install Python {want}+ ahead on PATH")
    proc = run(["bash", "--noprofile", "--norc", "-c", 'printf %s.%s "${BASH_VERSINFO[0]}" "${BASH_VERSINFO[1]}"'])
    found = re.fullmatch(r"(\d+)\.(\d+)", proc.stdout.strip())
    if found is None or tuple(map(int, found.groups())) < MIN_BASH:
        yield ("error", f"bash is {found.group() if found else 'missing'}; the launchers need "
                        "%d.%d or later" % MIN_BASH, "install bash %d.%d+ ahead on PATH" % MIN_BASH)
    if shutil.which("timeout") is None:
        yield "error", "timeout is not on PATH", "install GNU coreutils ahead on PATH"
    proc = run(["readlink", "-f", "/"])
    if proc.returncode != 0 or proc.stdout.strip() != "/":
        yield "error", "readlink -f does not work", "install GNU coreutils ahead on PATH"


def newer_tag(ctx: Context) -> Rows:
    if ctx.on_main:
        return
    # The empty helper keeps git from storing a credential.
    command = ["git", "-C", str(ctx.root), "-c", "credential.helper=", "ls-remote", "--tags", "--refs", "origin"]
    proc = run(command, timeout=15)
    if proc.returncode != 0:
        yield ("warning", f"cannot tell whether a newer tag exists: {fo._why(proc)}", shlex.join(command))
        return
    known = versions([line.partition("refs/tags/")[2] for line in proc.stdout.splitlines()])
    if known and (ctx.current is None or parse_version(known[-1]) > parse_version(ctx.current)):
        yield "warning", f"{known[-1]} is out; this checkout holds {ctx.current or 'no release'}", ctx.switch(known[-1])


def gh_login(_ctx: Context) -> Rows:
    if shutil.which("gh") is None:
        yield "warning", "gh is not on PATH", "install the GitHub CLI, then gh auth login"
        return
    # `--no-refresh`: without it gh may refresh, and store, an expiring token. The token is never read.
    # Telemetry writes a device-id file on a new HOME.
    proc = run(["gh", "auth", "token", "--no-refresh"], quiet=True, GH_NO_UPDATE_NOTIFIER="1",
               GH_NO_EXTENSION_UPDATE_NOTIFIER="1", GH_PROMPT_DISABLED="1", GH_TELEMETRY="false")
    if proc.returncode != 0:
        yield ("warning", f"gh has no login here: {proc.stderr.strip() or f'exit {proc.returncode}'}",
               "gh auth login  # or upgrade gh, if it does not know --no-refresh")


def inhibitor(ctx: Context) -> Rows:
    proc = run(["bash", "--noprofile", "--norc", "-c",
                'source "$1" && lane_inhibitor doctor probe 2>/dev/null && printf "%s" "${#lane_inhibit[@]}"',
                "doctor", str(ctx.root / "tools" / "lane" / "_lane_cleanup.sh")])
    if proc.returncode != 0 or not proc.stdout.isdigit():
        raise RuntimeError(f"lane_inhibitor did not answer: {fo._why(proc)}")
    if proc.stdout == "0":
        yield ("warning", "no sleep inhibitor works here; the host may sleep during a session",
               "install systemd-inhibit (systemd) or caffeinate (macOS), or keep the host awake")


def wsl_mount(ctx: Context) -> Rows:
    for path in (ctx.root, ctx.repo_root) if on_wsl() else ():
        if path is not None and str(path).startswith("/mnt/"):
            yield "warning", f"{path} is on a Windows drive", "clone under your Linux home (~), not /mnt/<drive>"


def origin(ctx: Context) -> Rows:
    want = published_repo()
    add, fix = (f"git -C {q(str(ctx.root))} remote {verb} origin https://github.com/{want}.git"
                for verb in ("add", "set-url"))
    try:
        found = manifest_git.origin_of(ctx.root)
    except ManifestError as exc:
        yield "warning", str(exc), f"{add} || {fix}"  # no origin, or an odd one
        return
    if found.casefold() != want.casefold():
        yield "warning", f"origin is {found}, not the published {want}", fix


def platform_notes(_ctx: Context) -> Rows:
    name = "WSL" if on_wsl() else "macOS" if sys.platform == "darwin" else None
    if name:
        yield "info", f"notes for {name}", f"https://github.com/{published_repo()}/blob/main/README.md#quickstart"


#: `(check, what it needs, function)`. `doctor_repo_checks.CHECKS` runs between these two.
ROOT_CHECKS = (
    ("forge_root", (), forge_root), ("checkout_tag", ("root",), checkout_tag),
    ("checkout_clean", ("root",), checkout_clean), ("launchers", ("root",), launchers),
    ("platform", (), platform))
CHECKS = (
    ("newer_tag", ("root",), newer_tag), ("gh_login", (), gh_login), ("inhibitor", ("root",), inhibitor),
    ("wsl_mount", (), wsl_mount), ("origin", ("root",), origin), ("platform_notes", (), platform_notes))
