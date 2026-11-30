"""One owner for scratch-check disk space (harmonic-forge#949).

Every scratch check (the `l1_post` pre-post check, `kill_check`, HRSE2's
`ci_parity_check`) copies a repo and installs its dependencies, more than 1 GB
each. Under `tempfile.mkdtemp()` that landed on the 16 GB `/tmp` tmpfs, and
three concurrent runs filled it three times in one session (ENOSPC in every
session on the machine). A run killed by SIGKILL also leaked its directory,
because cleanup was a `finally:` that never runs.

`scratch_dir()` is the only way to get one:
- **Root on a real disk:** `~/.cache/hrse-scratch`, overridable by
  `HRSE_SCRATCH_ROOT`. Never `/tmp`.
- **One at a time, machine-wide:** an exclusive `flock` on `<root>/.lock`,
  held for the whole run. A second run waits up to `HRSE_SCRATCH_LOCK_WAIT_S`
  (default 3600 s), then refuses, naming the holder.
- **Leak-proof:** each directory carries an `.owner` file (pid, start time,
  label). While holding the lock, every directory whose owner pid is dead is
  deleted before a new one is made, so a killed run is reclaimed by the next
  run with no sweep job.
- **Capacity first (harmonic-forge#1271):** `tools/lane/heavy_slot.py` admits the run
  from real system load before the disk lock is taken.
- **Space preflight:** refuses when the root's filesystem has less than
  `HRSE_SCRATCH_MIN_FREE_GB` (default 10) free, reporting free space and the
  largest directories under the root.
"""
from __future__ import annotations

import contextlib
import fcntl
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

OWNER = ".owner"
# The prefixes this module creates. Creation and reaping both run under the
# lock, so an ownerless directory with one of these is a half-created one of
# ours whose process died before writing its owner file.
PREFIXES = ("scratch-", "l1-post-", "kill-check-")


class ScratchError(RuntimeError):
    """A scratch directory could not be provided; the message says why."""


def root() -> Path:
    """Resolved per call, so a test (or a caller) that moves HOME is honored.

    Refuses a root that resolves under /tmp or the system temp dir (the tmpfs
    this module exists to keep scratch checks off)."""
    base = Path(os.environ.get("HRSE_SCRATCH_ROOT") or Path.home() / ".cache" / "hrse-scratch").resolve()
    for tmp in {Path("/tmp").resolve(), Path(tempfile.gettempdir()).resolve()}:
        if base == tmp or tmp in base.parents:
            raise ScratchError(f"scratch root {base} is under {tmp}; set HRSE_SCRATCH_ROOT to a disk-backed path")
    return base


def _proc_start(pid: int) -> str | None:
    """Field 22 of /proc/<pid>/stat (start time in clock ticks), or None."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return stat.rsplit(")", 1)[1].split()[19]


def _alive(owner: dict) -> bool:
    """The owner process still runs: its pid exists and, where recorded, its
    start time matches, so a reused pid does not keep a dead run's dir."""
    try:
        pid = int(owner.get("pid", 0))
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    recorded = owner.get("proc_start")
    return recorded is None or _proc_start(pid) == recorded


def _owner(path: Path) -> dict | None:
    try:
        return json.loads((path / OWNER).read_text())
    except (OSError, ValueError):
        return None


def reap(base: Path, ownerless: bool = True) -> list[Path]:
    """Delete every scratch directory under `base` whose owner is dead.

    A directory with no readable owner file is ours only if it carries one of
    `PREFIXES` (a run killed between creating it and writing the owner file);
    any other ownerless directory belongs to a tool that pointed `TMPDIR` here
    and is left alone. `ownerless=False` (an unlocked caller) skips that case:
    without the lock, a half-created directory may belong to a run still in
    progress."""
    removed = []
    for child in sorted(base.iterdir()) if base.is_dir() else []:
        if not child.is_dir() or child.name.startswith("."):
            continue
        owner = _owner(child)
        if owner is None:
            if not ownerless or not child.name.startswith(PREFIXES):
                continue
        elif _alive(owner):
            continue
        shutil.rmtree(child, ignore_errors=True)
        removed.append(child)
    return removed


def _largest(base: Path, n: int = 3) -> str:
    sizes = []
    for child in base.iterdir() if base.is_dir() else []:
        total = 0
        for dirpath, _, files in os.walk(child):
            for name in files:
                with contextlib.suppress(OSError):
                    total += os.lstat(os.path.join(dirpath, name)).st_size
        sizes.append((total, child.name))
    sizes.sort(reverse=True)
    return ", ".join(f"{name} {size / 2**30:.1f} GB" for size, name in sizes[:n]) or "none"


def preflight(base: Path) -> None:
    floor = float(os.environ.get("HRSE_SCRATCH_MIN_FREE_GB", "10"))
    free = shutil.disk_usage(base).free / 2**30
    if free < floor:
        raise ScratchError(
            f"scratch root {base} has {free:.1f} GB free, below the {floor:g} GB floor "
            f"(HRSE_SCRATCH_MIN_FREE_GB); largest under it: {_largest(base)}")


@contextlib.contextmanager
def _lock(base: Path, label: str) -> Iterator[None]:
    wait = float(os.environ.get("HRSE_SCRATCH_LOCK_WAIT_S", "3600"))
    path = base / ".lock"
    with open(path, "a+") as handle:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    handle.seek(0)
                    holder = handle.read().strip() or "unknown"
                    raise ScratchError(
                        f"another scratch check holds {path} ({holder}); waited {wait:g} s")
                time.sleep(2)
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid {os.getpid()} {label}")
        handle.flush()
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _load(name: str, path: Path):
    """The module at `path`, by file path only: never a `sys.path` search."""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve their module through sys.modules
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def _deployed_root() -> Path:
    """The deployed forge root (harmonic-forge#1682 sticky-wicket PATCH): HARMONIC_FORGE_ROOT,
    then instance.toml `forge_root`, then ~/harmonic-forge, read with the stdlib only. When
    the candidate root has `tools/settings/instance.py`, that copy (never this checkout's)
    validates it, as `mise.toml`'s admission lines do.

    Raises ValueError, naming the value, on a relative root from either source and
    on a root that is the checkout under review (post-verdict survivors): this file's
    own checkout, compared by real path before any of its files run. The one
    exception is a main worktree (its `.git` a directory): that checkout is the
    deployed copy itself, so the code running is already the deployed code."""
    import tomllib
    default = Path.home() / "harmonic-forge"
    candidate = os.environ.get("HARMONIC_FORGE_ROOT", "")
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    # The instance.toml directory shares the default root's name (instance.py's CONFIG layout).
    toml = (Path(xdg) if xdg.startswith("/") else Path.home() / ".config") / default.name / "instance.toml"
    declared = "" if candidate or not toml.is_file() else tomllib.loads(toml.read_text()).get("forge_root", "")
    if declared != "" and not (isinstance(declared, str) and declared.startswith(("/", "~/"))):
        raise ValueError(f"{toml} forge_root {declared!r} is not an absolute path")
    candidate = candidate or os.path.expanduser(declared) or str(default)
    if not candidate.startswith("/"):
        raise ValueError(f"forge root {candidate!r} is not absolute")
    checkout = Path(__file__).resolve().parents[2]
    if os.path.realpath(candidate) == str(checkout) and not (checkout / ".git").is_dir():
        raise ValueError(f"forge root {candidate!r} is the checkout under review ({checkout})")
    root = Path(candidate)
    validator = root / "tools" / "settings" / "instance.py"
    if validator.is_file():
        root = _load("_scratch_instance", validator).resolve_forge_root(root, os.environ)[0]
    return root


def _deployed_heavy_slot():
    """The deployed `heavy_slot` module, or None after one named warning.

    harmonic-forge#1682: the deployed root is `_deployed_root()`'s, so no file
    from this checkout runs on the admission path. Both
    `heavy_slot.py` and `heavy_slot_rank.py` load by file path from that root's
    `tools/lane`, so nothing on `sys.path` (a checkout's `tools/lane` included)
    can stand in for a missing deployed copy. `sys.path` and any
    `heavy_slot_rank` already imported are restored afterward."""
    try:
        lane = _deployed_root() / "tools" / "lane"
    except Exception as exc:  # noqa: BLE001 -- an unresolved root runs unmanaged, it never stops the run
        print(f"heavy-slot: WARNING: forge root unresolved, running unmanaged: {exc}", file=sys.stderr)
        return None
    missing = [name for name in ("heavy_slot.py", "heavy_slot_rank.py") if not (lane / name).is_file()]
    if missing:
        print(f"heavy-slot: WARNING: deployed {', '.join(missing)} not found in {lane}, running unmanaged",
              file=sys.stderr)
        return None
    saved_path, saved_rank = list(sys.path), sys.modules.get("heavy_slot_rank")
    try:
        # heavy_slot.py's own `import heavy_slot_rank` finds this one in sys.modules.
        _load("heavy_slot_rank", lane / "heavy_slot_rank.py")
        return _load("_scratch_deployed_heavy_slot", lane / "heavy_slot.py")
    except Exception as exc:  # noqa: BLE001 -- a broken tool runs unmanaged, it never stops the run
        print(f"heavy-slot: WARNING: deployed copy in {lane} not loaded, running unmanaged: {exc!r}",
              file=sys.stderr)
        return None
    finally:
        sys.path[:] = saved_path
        if saved_rank is None:
            sys.modules.pop("heavy_slot_rank", None)
        else:
            sys.modules["heavy_slot_rank"] = saved_rank


def _heavy_slot(prefix: str, label: str):
    """Load-aware admission for this run; absent or broken, the run proceeds as before."""
    heavy_slot = _deployed_heavy_slot()
    if heavy_slot is None:
        return contextlib.nullcontext()
    return heavy_slot.slot("check" if prefix.startswith("l1-post") else "kill", label)


@contextlib.contextmanager
def scratch_dir(label: str, prefix: str = "scratch-", lock: bool = True) -> Iterator[Path]:
    """A fresh scratch directory under the disk-backed root, one run at a time.

    The directory is removed on exit; if the process is killed, the next
    caller reaps it.

    `lock=False` is for a check that runs inside another locked scratch run
    (HRSE2's `ci_parity_check` under `l1_post`'s `mise run check`), which would
    otherwise wait on its own parent's lock. It still gets the root, the
    owned-dir reap and the preflight; only the call site sets it, so nothing
    is inherited (harmonic-forge#949, operator ruling on AC2)."""
    base = root()
    base.mkdir(parents=True, exist_ok=True)
    # harmonic-forge#1271: capacity first, then disk, always in that order, so two
    # waiters can never each hold one. A nested run re-enters its parent's slot.
    with (_heavy_slot(prefix, label) if lock else contextlib.nullcontext()), \
            (_lock(base, label) if lock else contextlib.nullcontext()):
        reap(base, ownerless=lock)
        preflight(base)
        path = Path(tempfile.mkdtemp(prefix=prefix, dir=base))
        try:
            (path / OWNER).write_text(json.dumps({"pid": os.getpid(), "proc_start": _proc_start(os.getpid()),
                                                  "started": time.time(), "label": label}))
            yield path
        finally:
            shutil.rmtree(path, ignore_errors=True)
