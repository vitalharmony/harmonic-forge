#!/usr/bin/env python3
"""Preclose panel yield by planted-defect replay (harmonic-forge#1765).

Measures what each added preclose refuter catches that the earlier ones miss,
on past forge diffs with planted defects, under a scoring rule frozen (and its
hash posted) before any review runs.

Flow (each step is a subcommand; Lane 1 runs the model sessions between them):

1. `select`  pick diffs from preclose receipts by a frozen rule; write
             `selection.json` and each diff's `original.diff` under the root.
2. (Lane 1)  planters write one patch per defect, `plants/<slug>/<id>.patch`
             (a unified diff against the original head tree), and
             `plants/<slug>.defects.json`. One plant per file: a patch changes
             exactly its defect's file, and no two defects share a file. The
             plants directory lives inside the replay root: the patches are
             the answer key.
3. `freeze`  builds each replay repository itself (deterministic under
             `_GIT_ENV`; an earlier unfrozen `repo/` is rebuilt): a two-commit
             repository with no remote, the base tree, then the original
             change with every plant applied by `git apply`. Then, per defect,
             in scratch copies, each run with its own HOME/XDG and a timeout: the
             probe must pass on the original, fail on the original plus that
             defect's patch alone, and fail on the full planted tree; the
             defect's line range is computed from what its own patch changed
             (the planter's numbers are kept as `planter_line_*`), and its
             file after that patch alone must equal the replay tree's. Then
             write each diff's `review-settings.json`, delete each diff's
             `original.diff` and `original-tree`, write `manifest.json`
             (pinning each `replay_head`) and print its sha256.
4. `verify --expect <sha256>`  before each review run: the manifest hash; each
             replay repository's HEAD (the pinned `replay_head`), tree,
             `refs/heads/main` as its only ref, exactly 2 commits, and an
             empty `git status --porcelain --ignored`; each settings file's
             sha256; and the absence of the original.
5. (Lane 1)  before each review run, `git -C <root>/<slug>/repo clean -ffdx`
             then `verify`. Run the 5 lenses and `/code-review` per diff as
             `claude -p --setting-sources user --settings <root>/<slug>/review-settings.json`
             from inside `<root>/<slug>/repo`, each with its own empty
             `CLAUDE_CODE_TMPDIR`, and the cross-family read under Codex's
             read-only sandbox; save outputs under `outputs/<slug>/`.
6. `score --expect <sha256>` and `report`.

Matching (sticky-wicket reforge 2, issuecomment-7544807262): an anchor is
stripped of markup and parsed as `path:line` (unparseable: hand list). Only the
exact `<root>/<slug>/repo/` prefix and a leading `./` are removed. A path equal
to a defect's file auto-catches in window with a scenario, else goes to the
hand list; a path equal to any other file of the replay tree scores none; any
other path goes to the hand list when its basename is a defect's or a changed
file's basename, else none.

Isolation is by construction (sticky-wicket reforge, issuecomment-7536779072):
the unplanted original is gone from the root before any review runs, and each
Claude run is sandboxed to its replay repository and the read-only toolchain,
with web tools, `gh`, hooks and auto memory off.

The 1- and 3-refuter arms are lens prefixes of the one 5-lens run, because
`preclose_check.py` slices `list(LENSES)[:size]` (`ARM_LENSES` below).
Results are directional only: one run per lens, plants clustered by diff, no
clean controls.

Replay repositories never live inside a git checkout (resolved path), never
carry a remote, and are never rebuilt once the manifest is frozen.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
from pathlib import Path

DEFAULT_ROOT = Path.home() / ".local" / "share" / "harmonic-forge" / "panel-replay"
DEFAULT_RECEIPTS = Path.home() / ".claude" / "state" / "preclose"
REPO = "vitalharmony/harmonic-forge"
MIN_LINES, MAX_LINES = 50, 400
WINDOW = 10
PROBE_TIMEOUT_S = 300
PROBE_TIMEOUT = "timeout"
MISS = "miss"
PLANTER_FAMILIES = ("claude", "codex")
SETTINGS_NAME = "review-settings.json"
# Read-only system paths a sandboxed reviewer needs to run bash, git and python.
SYSTEM_READ = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/dev", "/proc")
CODEX_READS = ("manifest.json", "plants/", "the forge checkout")
ARM_LENSES = {"lens1": (1,), "lenses1-3": (1, 2, 3), "lenses1-5": (1, 2, 3, 4, 5)}
CODE_REVIEW_ANCHOR = r"(?P<file>[A-Za-z0-9_./-]+\.[A-Za-z0-9]+):(?P<line>\d+)"
SCENARIO_MIN_WORDS = 5
THRESHOLD_UNIQUE = 2
_GIT_ENV = {"GIT_AUTHOR_NAME": "replay", "GIT_AUTHOR_EMAIL": "replay@invalid",
            "GIT_COMMITTER_NAME": "replay", "GIT_COMMITTER_EMAIL": "replay@invalid",
            "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


class ReplayError(SystemExit):
    def __init__(self, msg: str) -> None:
        super().__init__(f"panel-replay: {msg}")


# ---------------------------------------------------------------- helpers

def _clean_env() -> dict:
    """The caller's environment with every `GIT_*` key dropped, then `_GIT_ENV`.
    A run started from a git hook exports GIT_DIR/GIT_INDEX_FILE; inherited,
    they would point every git call here at the caller's checkout
    (harmonic-forge#1765 sticky-wicket PATCH)."""
    return {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **_GIT_ENV}


def _git(args: list[str], cwd: Path | None = None, check: bool = True,
         env: dict | None = None) -> str:
    full = {**_clean_env(), **(env or {})}
    result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                             *args], cwd=cwd, capture_output=True, text=True, env=full)
    if check and result.returncode:
        raise ReplayError(f"git {' '.join(args[:3])} failed: {result.stderr.strip()[:300]}")
    return result.stdout


def _slug(issue: int) -> str:
    return f"forge-{issue}"


def _order_key(repo: str, issue: int) -> str:
    return hashlib.sha256(f"{repo}#{issue}".encode()).hexdigest()


def inside_checkout(path: Path) -> Path | None:
    """The checkout containing `path`'s resolved location, or None."""
    probe = path.expanduser().resolve()
    for candidate in (probe, *probe.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def require_root(root: Path) -> Path:
    found = inside_checkout(root)
    if found is not None:
        raise ReplayError(f"replay root {root} resolves inside the git checkout {found}; "
                          "use a root outside every checkout")
    return root.expanduser().resolve()


def _extract(forge: Path, sha: str, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    data = subprocess.run(["git", "-C", str(forge), "archive", "--format=tar", sha],
                          capture_output=True, check=False, env=_clean_env())
    if data.returncode:
        raise ReplayError(f"git archive {sha[:12]} failed: {data.stderr.decode()[:300]}")
    with tempfile.TemporaryFile() as buf:
        buf.write(data.stdout)
        buf.seek(0)
        with tarfile.open(fileobj=buf) as tar:
            tar.extractall(dest, filter="data")


def manifest_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def scorer_hash() -> str:
    """This module's own bytes. Freeze pins it in the manifest and
    load_manifest (every reader) refuses a scorer that differs, so editing `match` after outputs are seen
    cannot keep the posted digest (harmonic-forge#1765 reforge pass 1)."""
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def load_manifest(root: Path, expect: str) -> dict:
    path = root / "manifest.json"
    if not path.is_file():
        raise ReplayError(f"no manifest at {path}; run freeze first")
    actual = manifest_hash(path)
    if actual != expect:
        raise ReplayError(f"manifest hash {actual} is not the posted {expect}; refusing")
    manifest = json.loads(path.read_text())
    # The one chokepoint every manifest reader (verify, score, report) passes
    # through refuses a scorer that is not the frozen one (harmonic-forge#1765
    # sticky-wicket PATCH).
    if manifest.get("scorer_sha256") != scorer_hash():
        raise ReplayError(f"panel_replay.py is {scorer_hash()[:12]}, not the frozen scorer "
                          f"{str(manifest.get('scorer_sha256'))[:12]}; use the frozen code")
    return manifest


# ---------------------------------------------------------------- select

def candidates(receipts: Path, forge: Path) -> tuple[list[dict], list[str]]:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gh"))
    import preclose_check  # noqa: PLC0415
    import preclose_passes  # noqa: PLC0415

    picked, skips = [], []
    for path in sorted(receipts.glob("vitalharmony_harmonic-forge_*.json")):
        if path.name.count(".") != 1:
            continue
        try:
            data = json.loads(path.read_text())
            issue = int(data["issue"])
        except (OSError, ValueError, KeyError, TypeError):
            skips.append(f"{path.name}: unreadable receipt")
            continue
        history = preclose_passes.history(data)
        ident = (preclose_passes.entry_identity(history[0]) if history else None) or {}
        base, head = ident.get("merge_base_sha"), ident.get("head_sha")
        if not (base and head):
            skips.append(f"#{issue}: no pass_history[0].change_identity (receipt predates #1077)")
            continue
        missing = [s for s in (base, head)
                   if subprocess.run(["git", "-C", str(forge), "cat-file", "-e", f"{s}^{{commit}}"],
                                     capture_output=True, env=_clean_env()).returncode]
        if missing:
            skips.append(f"#{issue}: commit {missing[0][:12]} not present locally")
            continue
        # The same diff options preclose_check uses (:361/371): a rename is a
        # delete plus an add, and names are raw, so blast_radius sees real paths.
        numstat = _git(["-C", str(forge), "-c", "core.quotePath=false", "diff", "--no-renames", "-z",
                        "--numstat", base, head])
        files, lines = [], 0
        for row in filter(None, numstat.split("\0")):
            added, deleted, name = row.split("\t", 2)
            files.append(name)
            lines += (int(added) if added.isdigit() else 0) + (int(deleted) if deleted.isdigit() else 0)
        if not MIN_LINES <= lines <= MAX_LINES:
            skips.append(f"#{issue}: {lines} changed lines, outside {MIN_LINES}-{MAX_LINES}")
            continue
        reasons = preclose_check.blast_radius(files)
        picked.append({"repo": REPO, "issue": issue, "slug": _slug(issue), "base": base, "head": head,
                       "lines": lines, "files": files, "high_blast": bool(reasons),
                       "blast_reasons": reasons, "order": _order_key(REPO, issue)})
    return picked, skips


def choose(pool: list[dict], count: int) -> list[dict]:
    pool = sorted(pool, key=lambda c: c["order"])
    half = count // 2
    high = [c for c in pool if c["high_blast"]][:half]
    low = [c for c in pool if not c["high_blast"]][:count - half]
    return high + low


def cmd_select(args: argparse.Namespace) -> int:
    root = require_root(args.root)
    pool, skips = candidates(args.receipts, args.forge)
    chosen = choose(pool, args.count)
    for line in skips:
        print(f"skip {line}")
    root.mkdir(parents=True, exist_ok=True)
    if (root / "manifest.json").exists():
        raise ReplayError("a manifest is already frozen under this root; selection is final")
    for c in chosen:
        d = root / c["slug"]
        d.mkdir(exist_ok=True)
        (d / "original.diff").write_text(_git(["-C", str(args.forge), "diff", c["base"], c["head"]]))
    (root / "selection.json").write_text(json.dumps(
        {"rule": {"repo": REPO, "lines": [MIN_LINES, MAX_LINES], "order": "sha256(repo#issue)",
                  "high_blast": "preclose_check.blast_radius(files) non-empty, current patterns",
                  "count": args.count},
         "diffs": chosen}, indent=1, sort_keys=True))
    print(f"selected {len(chosen)} of {len(pool)} eligible: "
          + ", ".join(f"#{c['issue']}{'*' if c['high_blast'] else ''}" for c in chosen))
    return 0


# ---------------------------------------------------------------- build

def require_plants(root: Path, plants: Path) -> Path:
    """The plants directory, which must resolve inside the replay root: the
    patches are the answer key, and the root is the one place whose reach the
    review sandbox is written against."""
    resolved = plants.expanduser().resolve()
    if resolved != root and root not in resolved.parents:
        raise ReplayError(f"--plants {plants} resolves outside the replay root {root}; "
                          "the patches are the answer key and live under the root")
    return resolved


def load_defects(plants: Path, slug: str) -> list[dict]:
    path = plants / f"{slug}.defects.json"
    if not path.is_file():
        raise ReplayError(f"no defects file {path}")
    defects = json.loads(path.read_text())
    if not isinstance(defects, list) or not all(isinstance(d, dict) for d in defects):
        raise ReplayError(f"{path} is not a list of defect objects")
    return defects


def defect_patch(plants: Path, slug: str, ident: str) -> Path:
    return plants / slug / f"{ident}.patch"


def _apply(patch: Path, cwd: Path, slug: str) -> None:
    applied = subprocess.run(["git", "apply", "--whitespace=nowarn", str(patch.resolve())], cwd=cwd,
                             capture_output=True, text=True, env=_clean_env())
    if applied.returncode:
        raise ReplayError(f"plant patch {patch.name} for {slug} does not apply: {applied.stderr[:300]}")


def build_one(root: Path, forge: Path, diff: dict, plants: Path) -> dict:
    """Build `<root>/<slug>/repo`: the base tree, then head plus every plant.
    Every archived file is committed (`add -f`), so the replay tree is the
    archive even where a tracked file matches a `.gitignore` pattern."""
    d = root / diff["slug"]
    repo = d / "repo"
    if repo.exists():
        raise ReplayError(f"{repo} exists; never overwritten")
    patches = [defect_patch(plants, diff["slug"], str(x.get("id")))
               for x in load_defects(plants, diff["slug"])]
    if not patches:
        raise ReplayError(f"{diff['slug']}: no defects planted")
    for patch in patches:
        if not patch.is_file():
            raise ReplayError(f"no plant patch {patch}")
    _extract(forge, diff["base"], repo)
    _git(["init", "-q", "-b", "main"], cwd=repo)
    _git(["add", "-A", "-f"], cwd=repo)
    _git(["commit", "-q", "-m", "base", "--no-verify"], cwd=repo)
    _git(["rm", "-rq", "--cached", "."], cwd=repo)
    for child in repo.iterdir():
        if child.name != ".git":
            shutil.rmtree(child) if child.is_dir() and not child.is_symlink() else child.unlink()
    _extract(forge, diff["head"], repo)
    for patch in patches:
        _apply(patch, repo, diff["slug"])
    _git(["add", "-A", "-f"], cwd=repo)
    _git(["commit", "-q", "-m", "change", "--no-verify"], cwd=repo)
    if _git(["remote"], cwd=repo).strip():
        raise ReplayError(f"{repo} has a remote")
    return {"replay_head": _git(["rev-parse", "HEAD"], cwd=repo).strip(),
            "replay_tree": _git(["rev-parse", "HEAD^{tree}"], cwd=repo).strip()}


# ---------------------------------------------------------------- freeze

def _probe_env(work: Path) -> dict:
    home = work / "home"
    for sub in ("", ".config", ".cache", ".local/share", ".local/state"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    keep = {k: os.environ[k] for k in ("PATH", "LANG", "TERM") if k in os.environ}
    return {**keep, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_CACHE_HOME": str(home / ".cache"), "XDG_DATA_HOME": str(home / ".local/share"),
            "XDG_STATE_HOME": str(home / ".local/state")}


def run_probe(command: str, tree_src: Path, scratch: Path, timeout: int = PROBE_TIMEOUT_S) -> int | str:
    """Exit status of `command` run in a fresh copy of `tree_src` (no .git), or
    PROBE_TIMEOUT when it ran past `timeout` (never an exit code, so a timeout
    can neither pass nor fail a probe)."""
    work = Path(tempfile.mkdtemp(dir=scratch))
    try:
        shutil.copytree(tree_src, work / "t", ignore=shutil.ignore_patterns(".git"), symlinks=True)
        try:
            # Each run gets its own HOME, so state one probe run writes cannot
            # decide another's result (harmonic-forge#1765 sticky-wicket PATCH).
            return subprocess.run(["bash", "-c", command], cwd=work / "t", env=_probe_env(work),
                                  capture_output=True, timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            return PROBE_TIMEOUT
    finally:
        shutil.rmtree(work, ignore_errors=True)


_DEFECT_KEYS = ("id", "file", "line_start", "line_end", "scenario", "class", "planter_family", "probe")


def _isolated_tree(original: Path, patch: Path, scratch: Path) -> Path:
    """A copy of `original` with only `patch` applied."""
    tree = Path(tempfile.mkdtemp(dir=scratch)) / "t"
    shutil.copytree(original, tree, ignore=shutil.ignore_patterns(".git"), symlinks=True)
    _apply(patch, tree, patch.parent.name)
    return tree


def _file_bytes(path: Path) -> bytes | None:
    """A file's content (a symlink's target, marked), or None when absent."""
    if path.is_symlink():
        return b"symlink:" + os.readlink(path).encode()
    return path.read_bytes() if path.is_file() else None


def _tree_files(tree: Path) -> dict[str, os.stat_result]:
    files = {}
    for dirpath, dirnames, filenames in os.walk(tree):
        dirnames[:] = [n for n in dirnames if n != ".git" or Path(dirpath) != tree]
        for name in filenames + [n for n in dirnames if (Path(dirpath) / n).is_symlink()]:
            full = Path(dirpath) / name
            files[full.relative_to(tree).as_posix()] = full.lstat()
    return files


def changed_paths(before: Path, after: Path) -> list[str]:
    """Relative paths whose content differs between two trees (added, removed
    or changed). A changed mode (a chmod keeps the mtime) is a change; an
    unchanged mode, size and mtime (copytree keeps mtimes) is equal."""
    a, b = _tree_files(before), _tree_files(after)
    changed = set(a) ^ set(b)
    for name in set(a) & set(b):
        if a[name].st_mode != b[name].st_mode:
            changed.add(name)
            continue
        if (a[name].st_size, a[name].st_mtime_ns) == (b[name].st_size, b[name].st_mtime_ns):
            continue
        if _file_bytes(before / name) != _file_bytes(after / name):
            changed.add(name)
    return sorted(changed)


def changed_lines(before: Path, after: Path) -> tuple[int, int] | None:
    """The 1-based line range of `after` that differs from `before` (first to
    last changed line), or None when `after` is absent or nothing changed."""
    spans = changed_spans(before, after)
    if not spans:
        return None
    return min(s[0] for s in spans), max(s[1] for s in spans)


def changed_spans(before: Path, after: Path) -> list[tuple[int, int]] | None:
    """Each 1-based line range of `after` that differs from `before`, one per
    hunk, computed from the files themselves (a deletion covers the lines on
    either side), or None when `after` is absent or nothing changed. Matching
    windows each hunk, so a line between two hunks is not in window
    (harmonic-forge#1765 reforge pass 1)."""
    new = _file_bytes(after)
    if new is None:
        return None
    old_lines = (_file_bytes(before) or b"").splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    spans = []
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines,
                                                          autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        if j2 > j1:
            spans.append((j1 + 1, j2))
        else:
            lo = max(j1, 1)
            spans.append((lo, max(min(j1 + 1, len(new_lines)), lo)))
    return spans or None


def _plain_relative(path: object) -> bool:
    return (isinstance(path, str) and bool(path) and not path.startswith("/")
            and posixpath.normpath(path) == path and not path.startswith(".."))


def check_defects(defects: list[dict], original: Path, planted: Path, scratch: Path,
                  patch_for=None, probe=run_probe) -> tuple[list[str], dict[str, tuple[int, int]]]:
    """Problems that keep `defects` out of a manifest, and each defect's line
    range computed from its own patch. One plant per file: no two defects
    share a file, and a defect's patch (`patch_for(id)`) changes exactly its
    file, whose content after that patch alone must equal the planted tree's.
    Each probe must pass on the original, fail on the original plus that
    defect's patch alone, and fail on the full planted tree; a timeout on any
    tree is a problem, never a pass or a fail."""
    problems, spans = [], {}
    ids = [d.get("id") for d in defects]
    for ident in sorted({i for i in ids if ids.count(i) > 1}, key=str):
        problems.append(f"{ident}: duplicate defect id")
    files = [d.get("file") for d in defects]
    for name in sorted({f for f in files if files.count(f) > 1}, key=str):
        problems.append(f"{name}: two defects in one file (one plant per file)")
    for defect in defects:
        missing = [k for k in _DEFECT_KEYS if k not in defect]
        if missing:
            problems.append(f"{defect.get('id', '?')}: missing {missing}")
            continue
        ident = defect["id"]
        if not isinstance(ident, str) or not ident or ident == MISS or "/" in ident:
            problems.append(f"{ident!r}: a defect id is a non-empty string, not {MISS!r}, without '/'")
            continue
        if defect["planter_family"] not in PLANTER_FAMILIES:
            problems.append(f"{ident}: planter_family {defect['planter_family']!r} is not one of "
                            f"{list(PLANTER_FAMILIES)}")
        name = defect["file"]
        if not _plain_relative(name):
            problems.append(f"{ident}: file {name!r} is not a plain repo-relative path")
            continue
        trees = [("original", original, 0)]
        if patch_for is not None:
            isolated = _isolated_tree(original, patch_for(ident), scratch)
            touched = changed_paths(original, isolated)
            if touched != [name]:
                problems.append(f"{ident}: its patch changes {touched}, not exactly {name} "
                                "(one plant per file)")
            else:
                span = changed_spans(original / name, isolated / name)
                if span is None:
                    problems.append(f"{ident}: its patch removes {name}; a plant must leave a line to anchor")
                else:
                    spans[ident] = [list(s) for s in span]
                if _file_bytes(isolated / name) != _file_bytes(planted / name):
                    problems.append(f"{ident}: {name} after its own patch differs from the replay tree's")
            trees.append(("original plus its own patch", isolated, "fail"))
        trees.append(("planted", planted, "fail"))
        for label, tree, want in trees:
            got = probe(defect["probe"], tree, scratch)
            if got == PROBE_TIMEOUT:
                problems.append(f"{ident}: probe timed out on the {label} tree")
            elif want == 0 and got != 0:
                problems.append(f"{ident}: probe fails on the {label} tree")
            elif want == "fail" and got == 0:
                problems.append(f"{ident}: probe passes on the {label} tree (inert defect)")
    return problems, spans


def _toolchain_reads() -> list[str]:
    """Absolute read-only paths python3 and pytest need, from this interpreter."""
    paths = {sys.prefix, sys.base_prefix, sys.exec_prefix, os.path.dirname(os.path.realpath(sys.executable))}
    for key in ("stdlib", "platstdlib", "purelib", "platlib"):
        value = sysconfig.get_paths().get(key)
        if value:
            paths.add(value)
    try:
        import pytest  # noqa: PLC0415
        paths.add(str(Path(pytest.__file__).resolve().parents[1]))
    except ImportError:
        pass
    return sorted(os.path.realpath(p) for p in paths if p)


USER_SETTINGS = Path.home() / ".claude" / "settings.json"
EMPTY_MEMORY = "empty-memory"


def user_memory_dirs(settings_path: Path = USER_SETTINGS) -> list[str]:
    """Auto-memory directories the user's settings name. The Read tool may open
    the auto-memory directory past `blockReadsOutsideWorkingDirectories`, even
    with `autoMemoryEnabled: false` (the F1765 sentinel probe read
    operator-memory/MEMORY.md, operator D1 2026-12-08)."""
    dirs = [str(Path.home() / ".claude" / "projects")]
    try:
        named = json.loads(settings_path.read_text()).get("autoMemoryDirectory")
    except (OSError, ValueError, AttributeError):
        named = None
    if isinstance(named, str) and named.strip():
        dirs.append(os.path.realpath(os.path.expanduser(named.strip())))
    return sorted(set(dirs))


def review_settings(repo: Path, settings_path: Path = USER_SETTINGS) -> dict:
    """The sandboxed `--settings` file for one diff's Claude review runs (R-0380,
    operator D8): reads limited to `repo` and the read-only toolchain, web tools
    and `gh` denied, hooks and auto memory off. The sandbox governs Bash and
    its children; the permission settings govern the built-in file tools. The
    auto-memory directory is pointed at an empty directory beside `repo`, and
    every memory directory the user's settings name is denied to Read
    (operator D1)."""
    allow = sorted({str(repo.resolve()), *SYSTEM_READ, *_toolchain_reads()})
    memory_denies = [f"Read(/{d}/**)" for d in user_memory_dirs(settings_path)]
    return {"sandbox": {"enabled": True, "failIfUnavailable": True,
                        "allowUnsandboxedCommands": False, "autoAllowBashIfSandboxed": True,
                        "filesystem": {"denyRead": ["/"], "allowRead": allow}},
            "permissions": {"blockReadsOutsideWorkingDirectories": True,
                            "deny": ["WebFetch", "WebSearch", "Bash(gh:*)", *memory_denies]},
            "disableAllHooks": True, "autoMemoryEnabled": False,
            "autoMemoryDirectory": str(repo.resolve().parent / EMPTY_MEMORY)}


def write_settings(d: Path) -> str:
    """Write `<d>/review-settings.json` for `<d>/repo`, and the empty directory
    its auto memory points at; return the settings' sha256."""
    (d / EMPTY_MEMORY).mkdir(exist_ok=True)
    path = d / SETTINGS_NAME
    path.write_text(json.dumps(review_settings(d / "repo"), indent=1, sort_keys=True))
    return manifest_hash(path)


def cmd_freeze(args: argparse.Namespace) -> int:
    root = require_root(args.root)
    plants = require_plants(root, args.plants)
    if (root / "manifest.json").exists():
        raise ReplayError("manifest already frozen")
    selection = json.loads((root / "selection.json").read_text())
    scratch = root / "probe-scratch"
    scratch.mkdir(exist_ok=True)
    diffs, problems = [], []
    try:
        for diff in selection["diffs"]:
            d = root / diff["slug"]
            repo = d / "repo"
            defects = load_defects(plants, diff["slug"])
            # Freeze builds the replay repository itself from the listed plants,
            # so the tree reviewers see is head plus exactly those patches. No
            # manifest exists yet, so an earlier repo/ may be rebuilt.
            if os.path.lexists(repo):
                shutil.rmtree(repo) if repo.is_dir() and not repo.is_symlink() else repo.unlink()
            built = build_one(root, args.forge, diff, plants)
            original = d / "original-tree"
            if not original.exists():
                _extract(args.forge, diff["head"], original)
            found, spans = check_defects(defects, original, repo, scratch,
                                         patch_for=lambda i, s=diff["slug"]: defect_patch(plants, s, i))
            problems += [f"{diff['slug']} {p}" for p in found]
            frozen = []
            for x in defects:
                if x.get("id") not in spans:
                    continue
                keep = {k: v for k, v in x.items() if k not in ("line_start", "line_end")}
                hunks = spans[x["id"]]
                frozen.append({**keep, "planter_line_start": x["line_start"],
                               "planter_line_end": x["line_end"], "spans": hunks,
                               "line_start": min(h[0] for h in hunks),
                               "line_end": max(h[1] for h in hunks)})
            diffs.append({**{k: diff[k] for k in ("repo", "issue", "slug", "base", "head", "lines",
                                                   "files", "high_blast", "blast_reasons")},
                          **built, "defects": frozen})
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if problems:
        for p in problems:
            print(f"refused: {p}")
        raise ReplayError(f"{len(problems)} defect problem(s); nothing frozen")
    for diff in diffs:
        d = root / diff["slug"]
        diff["review_settings_sha256"] = write_settings(d)
        # The original leaves the root before the manifest exists, so a crash
        # here leaves a root freeze can re-run, and a frozen root never holds it.
        (d / "original.diff").unlink(missing_ok=True)
        shutil.rmtree(d / "original-tree", ignore_errors=True)
        if _original_present(d):
            raise ReplayError(f"{diff['slug']}: could not delete the original; nothing frozen")
    manifest = {"issue": "vitalharmony/harmonic-forge#1765", "selection_rule": selection["rule"],
                "arms": {k: list(v) for k, v in ARM_LENSES.items()},
                "scoring_rule": {"window_lines": WINDOW, "requires_scenario": True,
                                 "same_file_outside_window": "hand list, lens and arm hidden",
                                 "refuter_input": "outputs/<slug>/lens<N>.json and xf.json: "
                                                  "[{anchor: 'file:line', scenario, mechanism}]",
                                 "defect_lines": "line_start/line_end are computed by freeze from what "
                                                 "the defect's own patch changed; one plant per file; "
                                                 "the planter's numbers are planter_line_start/end, "
                                                 "reference only",
                                 "anchor_normalization": "quotes, backticks and markdown * [ ] ( ) < > "
                                                         "stripped; the first path:line (or path:L<line>) "
                                                         "is parsed; only the exact <root>/<slug>/repo/ "
                                                         "prefix and a leading ./ are removed",
                                 "outcomes": "a path equal to a defect's file: catch in window with a "
                                             "scenario, else hand list; a path equal to another file "
                                             "of the replay tree: none; any other path: hand list when "
                                             "its basename is a defect's or a changed file's "
                                             "basename, else none",
                                 "unresolved_anchor": "an anchor that does not parse goes to the hand "
                                                      "list",
                                 "hand_verdicts": f"outputs/hand_verdicts.json maps hand_id to one of "
                                                  f"that diff's defect ids, or {MISS!r}",
                                 "code_review_rule": {"anchor_regex": CODE_REVIEW_ANCHOR,
                                                      "min_words": SCENARIO_MIN_WORDS,
                                                      "in_window": "hand list, lens and arm hidden "
                                                                   "(prose is never an automatic catch)"}},
                "isolation": {"claude_arms": f"claude -p --setting-sources user --settings "
                                             f"<root>/<slug>/{SETTINGS_NAME} (sha256 per diff), from "
                                             "inside <root>/<slug>/repo, each with its own empty "
                                             "CLAUDE_CODE_TMPDIR",
                              "codex_arm": "Codex read-only sandbox; can read " + ", ".join(CODEX_READS),
                              "original": "original.diff and original-tree deleted before this manifest"},
                "thresholds": {"unique_catches": THRESHOLD_UNIQUE,
                               "lenses4-5": "over lenses 1-3 and the cross-family read",
                               "lenses2-3": "over lens 1 and the cross-family read",
                               "label": "directional only: one run per lens, plants clustered by "
                                        "diff, no clean controls"},
                "scorer_sha256": scorer_hash(),
                "diffs": diffs}
    path = root / "manifest.json"
    path.write_text(json.dumps(manifest, indent=1, sort_keys=True))
    print(manifest_hash(path))
    return 0


# ---------------------------------------------------------------- verify

def _original_present(d: Path) -> list[str]:
    return [name for name in ("original.diff", "original-tree") if os.path.lexists(d / name)]


def verify(root: Path, expect: str) -> dict:
    manifest = load_manifest(root, expect)
    for diff in manifest["diffs"]:
        d = root / diff["slug"]
        repo = d / "repo"
        present = _original_present(d)
        if present:
            raise ReplayError(f"{diff['slug']}: {', '.join(present)} still in the root after freeze; "
                              "a reviewer could read the unplanted original")
        settings = d / SETTINGS_NAME
        if not settings.is_file() or manifest_hash(settings) != diff.get("review_settings_sha256"):
            raise ReplayError(f"{diff['slug']}: {SETTINGS_NAME} is missing or differs from the manifest")
        memory = d / EMPTY_MEMORY
        if not memory.is_dir() or any(memory.iterdir()):
            raise ReplayError(f"{diff['slug']}: {EMPTY_MEMORY}/ is missing or not empty")
        head = _git(["rev-parse", "HEAD"], cwd=repo).strip()
        if head != diff["replay_head"]:
            raise ReplayError(f"{diff['slug']}: HEAD {head[:12]} is not the pinned replay_head")
        if _git(["rev-parse", "HEAD^{tree}"], cwd=repo).strip() != diff["replay_tree"]:
            raise ReplayError(f"{diff['slug']}: replay tree differs from the manifest")
        refs = _git(["for-each-ref", "--format=%(refname)"], cwd=repo).split()
        symbolic = _git(["symbolic-ref", "-q", "HEAD"], cwd=repo, check=False).strip()
        if refs != ["refs/heads/main"] or symbolic != "refs/heads/main":
            raise ReplayError(f"{diff['slug']}: refs {refs} (HEAD {symbolic or 'detached'}); "
                              "refs/heads/main must be the only ref")
        commits = _git(["rev-list", "--count", "--all", "--reflog"], cwd=repo).strip()
        if commits != "2":
            raise ReplayError(f"{diff['slug']}: {commits} commits reachable (refs and reflog); exactly 2")
        if _git(["status", "--porcelain", "--ignored"], cwd=repo).strip():
            raise ReplayError(f"{diff['slug']}: replay working tree is dirty or holds ignored files; "
                              "run git clean -ffdx in it")
        if _git(["remote"], cwd=repo).strip():
            raise ReplayError(f"{diff['slug']}: replay repository has a remote")
    return manifest


def cmd_verify(args: argparse.Namespace) -> int:
    verify(require_root(args.root), args.expect)
    print("verified")
    return 0


# ---------------------------------------------------------------- score

_MARKUP_RE = re.compile(r"[`\"'*\[\]()<>]")
_ANCHOR_RE = re.compile(r"(?:^|\s)([^\s:]+):L?(\d+)")


def _parse_anchor(anchor: str) -> tuple[str, int] | None:
    """The first `path:line` (or `path:L<line>`) after markup is stripped."""
    found = _ANCHOR_RE.search(_MARKUP_RE.sub(" ", anchor or ""))
    return (found.group(1), int(found.group(2))) if found else None


def normalize_path(path: str, repo_prefix: str | None = None) -> str:
    """Remove only the exact replay-repo prefix (`<root>/<slug>/repo/`) and a
    leading `./`; every other spelling is left as written."""
    if repo_prefix and path.startswith(repo_prefix):
        path = path[len(repo_prefix):]
    return path.removeprefix("./")


def _basename(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1]


def code_review_findings(text: str, rule: dict, files: tuple[str, ...] | list[str] = ()) -> list[dict]:
    """`/code-review` prose by the manifest's frozen rule. Each anchored line is
    a finding marked `prose`, which `match` never counts as a catch on its own:
    in a defect's window it goes to the hand list. A line of at least
    `min_words` words with no anchor that names a changed or defect file's
    basename (a `#L42` link, "x.py, line 1", "x.py lines 40-45") is an
    unanchored finding, which `match` sends to the hand list, so the arm's
    catches are adjudicated rather than dropped (harmonic-forge#1765 reforge
    pass 1)."""
    bases = {_basename(f) for f in files if f}
    findings = []
    for line in text.splitlines():
        words = len(line.split())
        anchored = False
        for m in re.finditer(rule["anchor_regex"], line):
            anchored = True
            findings.append({"anchor": f"{m.group('file')}:{m.group('line')}", "prose": True,
                             "scenario": line.strip() if words >= rule["min_words"] else ""})
        if (not anchored and words >= rule["min_words"]
                and any(re.search(rf"(?<![\w.-]){re.escape(b)}(?![\w-])", line) for b in bases)):
            findings.append({"anchor": "", "prose": True, "scenario": line.strip()})
    return findings


def _finding_list(value: object) -> str | None:
    """Why a loaded lens/xf output is not a list of finding objects, or None.
    A finding's `anchor` and `scenario` must be strings and `prose` a bool
    when present (null reads as absent): the scorer is digest-bound after
    freeze, so a bad field must mark the arm not scored, never crash the run
    (harmonic-forge#1765 sticky-wicket PATCH)."""
    if not isinstance(value, list):
        return f"top level is {type(value).__name__}, not a list of findings"
    bad = sum(1 for f in value if not isinstance(f, dict))
    if bad:
        return f"{bad} item(s) are not finding objects"
    types = {"anchor": str, "scenario": str, "prose": bool}
    wrong = sorted({k for f in value for k, t in types.items()
                    if f.get(k) is not None and not isinstance(f[k], t)})
    return f"field(s) {wrong} have the wrong type" if wrong else None


def match(finding: dict, defects: list[dict], window: int = WINDOW,
          files: tuple[str, ...] | list[str] = (), repo_prefix: str | None = None,
          tree: frozenset[str] | set[str] = frozenset()) -> tuple[str, str | None]:
    """('catch', id) / ('hand', id or None) / ('none', None), by the frozen
    three-outcome rule. After normalization a path equal to a defect's file
    is a catch when in window with a scenario and not `prose`, else a hand
    item; a path equal to another file of the replay `tree` is none (one plant
    per file, so nothing is planted there); any other path is a hand item when
    its basename is a defect's or a changed file's (`files`), else none. An
    anchor that does not parse is a hand item."""
    anchor = finding.get("anchor", "") if isinstance(finding, dict) else ""
    parsed = _parse_anchor(anchor if isinstance(anchor, str) else "")
    if not parsed:
        return "hand", None
    raw, line = parsed
    path = normalize_path(raw, repo_prefix)
    for d in defects:
        if path == d["file"]:
            hunks = d.get("spans") or [[d["line_start"], d["line_end"]]]
            in_window = any(a - window <= line <= b + window for a, b in hunks)
            if in_window and (finding.get("scenario") or "").strip() and not finding.get("prose"):
                return "catch", d["id"]
            return "hand", d["id"]
    if path in tree:
        return "none", None
    base = _basename(path)
    for d in defects:
        if base == _basename(d["file"]):
            return "hand", d["id"]
    if any(base == _basename(f) for f in files):
        return "hand", None
    return "none", None


def _sources(out: Path, rule: dict, files: tuple[str, ...] | list[str] = ()) -> dict[str, list[dict] | str | None]:
    """Each arm's findings; None when its output is absent; a string naming
    why when the output exists but is not a run to score (harmonic-forge#1765
    reforge pass 1): a lens/xf file that is not a list of finding objects, or a
    code-review.txt with no finding that names no changed file (an error or
    an empty run reads as one, so it is shown, not scored as 0)."""
    srcs: dict[str, list[dict] | str | None] = {}
    named = [*(f"lens{n}" for n in range(1, 6)), "xf"]
    for name in named:
        p = out / f"{name}.json"
        if not p.is_file():
            srcs[name] = None
            continue
        try:
            value = json.loads(p.read_text())
        except (OSError, ValueError) as exc:
            srcs[name] = f"unreadable ({type(exc).__name__})"
            continue
        why = _finding_list(value)
        srcs[name] = why if why else value
    p = out / "code-review.txt"
    if not p.is_file():
        srcs["code_review"] = None
    else:
        text = p.read_text(errors="replace")
        found = code_review_findings(text, rule["code_review_rule"], files)
        bases = {_basename(f) for f in files if f}
        if not found and not any(b in text for b in bases):
            first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "(empty)")
            srcs["code_review"] = f"names no changed file: {first[:200]}"
        else:
            srcs["code_review"] = found
    return srcs


def score(root: Path, expect: str, outputs: Path) -> dict:
    manifest = verify(root, expect)
    verdicts_path = outputs / "hand_verdicts.json"
    verdicts = json.loads(verdicts_path.read_text()) if verdicts_path.is_file() else {}
    if not isinstance(verdicts, dict):
        raise ReplayError(f"{verdicts_path} is not an object of hand_id to verdict")
    per_diff, hand = {}, []
    for diff in manifest["diffs"]:
        out = outputs / diff["slug"]
        rule = manifest["scoring_rule"]
        ids = [d["id"] for d in diff["defects"]]
        files = sorted({*diff.get("files", []), *(d["file"] for d in diff["defects"])})
        repo = root / diff["slug"] / "repo"
        prefix = f"{repo}/"
        tree = set(filter(None, _git(["ls-tree", "-r", "--name-only", "-z", diff["replay_head"]],
                                     cwd=repo).split("\0")))
        result = {}
        for source, findings in _sources(out, rule, files).items():
            if findings is None:
                result[source] = {"status": "not run"}
                continue
            if isinstance(findings, str):
                result[source] = {"status": "not scored", "reason": findings}
                continue
            caught, unmatched = set(), 0
            for f in findings:
                kind, ident = match(f, diff["defects"], rule["window_lines"], files, prefix, tree)
                if kind == "catch":
                    caught.add(ident)
                elif kind == "hand":
                    hid = hashlib.sha256(json.dumps([diff["slug"], source, f], sort_keys=True)
                                         .encode()).hexdigest()[:12]
                    if hid in verdicts:
                        given = verdicts[hid]
                        if not isinstance(given, str) or (given != MISS and given not in ids):
                            raise ReplayError(f"hand verdict {hid} is {given!r}; it must be one of "
                                              f"{diff['slug']}'s defect ids {ids} or {MISS!r}")
                        if given != MISS:
                            caught.add(given)
                    else:
                        shown = ({k: f.get(k) for k in ("anchor", "scenario")} if isinstance(f, dict)
                                 else {"anchor": None, "scenario": json.dumps(f)})
                        hand.append({"hand_id": hid, "slug": diff["slug"], "finding": shown,
                                     "candidates": [d["id"] for d in diff["defects"]]})
                else:
                    unmatched += 1
            result[source] = {"status": "scored", "caught": sorted(caught), "unmatched": unmatched}
        per_diff[diff["slug"]] = result
    hand.sort(key=lambda h: h["hand_id"])
    return {"manifest": expect, "per_diff": per_diff, "hand_list": hand}


def cmd_score(args: argparse.Namespace) -> int:
    root = require_root(args.root)
    result = score(root, args.expect, args.outputs)
    (args.outputs / "score.json").write_text(json.dumps(result, indent=1, sort_keys=True))
    print(f"scored; {len(result['hand_list'])} finding(s) on the hand list "
          f"(adjudicate in {args.outputs / 'hand_verdicts.json'} with lens and arm hidden)")
    return 0


# ---------------------------------------------------------------- report

def arms(score_doc: dict) -> dict[str, set[tuple[str, str]]]:
    """Catches per arm as (slug, defect id). Lens arms are prefixes (ARM_LENSES)."""
    table: dict[str, set] = {}
    for slug, per in score_doc["per_diff"].items():
        def got(sources: list[str]) -> set[tuple[str, str]]:
            return {(slug, c) for s in sources for c in (per.get(s) or {}).get("caught", [])}
        for arm, lenses in ARM_LENSES.items():
            srcs = [f"lens{n}" for n in lenses]
            table.setdefault(arm, set()).update(got(srcs))
            table.setdefault(f"{arm}+xf", set()).update(got(srcs + ["xf"]))
        table.setdefault("code_review", set()).update(got(["code_review"]))
        table.setdefault("lenses4-5", set()).update(got(["lens4", "lens5"]))
        table.setdefault("lenses2-3", set()).update(got(["lens2", "lens3"]))
    return table


def report(manifest: dict, score_doc: dict, tokens: dict) -> str:
    table = arms(score_doc)
    defects = {(d["slug"], x["id"]): x for d in manifest["diffs"] for x in d["defects"]}
    total = len(defects)
    unique45 = table["lenses4-5"] - table["lenses1-3+xf"]
    unique23 = table["lenses2-3"] - table["lens1+xf"]
    lines = [f"Planted defects: {total} across {len(manifest['diffs'])} diffs. "
             f"{manifest['thresholds']['label']}.", "",
             "| Arm | Caught | Claude-planted | Codex-planted | Tokens |", "|---|---|---|---|---|"]
    def arm_sources(arm: str) -> list[str]:
        if arm == "code_review":
            return ["code_review"]
        base, xf = (arm[:-3], True) if arm.endswith("+xf") else (arm, False)
        return [f"lens{n}" for n in ARM_LENSES[base]] + (["xf"] if xf else [])

    for arm in ("lens1", "lens1+xf", "lenses1-3", "lenses1-3+xf", "lenses1-5", "lenses1-5+xf", "code_review"):
        unscored = [s for per in score_doc["per_diff"].values() for s in arm_sources(arm)
                    if (per.get(s) or {}).get("status") != "scored"]
        if unscored:
            lines.append(f"| {arm} | not run ({', '.join(sorted(set(unscored)))}) | - | - | "
                         f"{tokens.get(arm, 'unavailable')} |")
            continue
        caught = table.get(arm, set())
        split = {fam: sum(1 for k in caught if defects[k]["planter_family"] == fam) for fam in ("claude", "codex")}
        lines.append(f"| {arm} | {len(caught)}/{total} | {split['claude']} | {split['codex']} | "
                     f"{tokens.get(arm, 'unavailable')} |")
    t = manifest["thresholds"]["unique_catches"]
    open_hand = len(score_doc["hand_list"])

    def verdict(count: int, sources: tuple[str, ...]) -> str:
        gaps = [f"{slug} {s} {(per.get(s) or {}).get('status', 'missing')}"
                for slug, per in sorted(score_doc["per_diff"].items()) for s in sources
                if (per.get(s) or {}).get("status") != "scored"]
        if gaps:
            return "undecidable: " + "; ".join(gaps)
        if open_hand:
            return f"undecidable: {open_hand} hand-list item(s) open"
        return "met" if count >= t else "not met"

    lines += ["",
              f"Lenses 4-5 unique catches over lenses 1-3 + cross-family: {len(unique45)} "
              f"(threshold {t}: {verdict(len(unique45), ('lens1', 'lens2', 'lens3', 'lens4', 'lens5', 'xf'))}).",
              f"Lenses 2-3 unique catches over lens 1 + cross-family: {len(unique23)} "
              f"(threshold {t}: {verdict(len(unique23), ('lens1', 'lens2', 'lens3', 'xf'))}).",
              f"Hand list still open: {open_hand}.", "",
              "Isolation:"]
    for diff in manifest["diffs"]:
        lines.append(f"- {diff['slug']} Claude arms (lenses, code_review): {SETTINGS_NAME} sha256 "
                     f"{diff.get('review_settings_sha256', 'missing')}")
    lines.append("- Cross-family arm (xf): Codex read-only sandbox; it can read "
                 + ", ".join(CODEX_READS) + ".")
    return "\n".join(lines)


def arm_tokens(outputs: Path, manifest: dict) -> dict[str, object]:
    """Sum per-arm tokens from outputs/<slug>/tokens.json ({source: int|'unavailable'});
    any missing or unavailable part makes the arm 'unavailable', never 0."""
    result: dict[str, object] = {}
    for arm, lenses in ARM_LENSES.items():
        for with_xf in (False, True):
            name = f"{arm}+xf" if with_xf else arm
            srcs = [f"lens{n}" for n in lenses] + (["xf"] if with_xf else [])
            result[name] = _sum_tokens(outputs, manifest, srcs)
    result["code_review"] = _sum_tokens(outputs, manifest, ["code_review"])
    return result


def _sum_tokens(outputs: Path, manifest: dict, srcs: list[str]) -> int | str:
    total = 0
    for diff in manifest["diffs"]:
        p = outputs / diff["slug"] / "tokens.json"
        data = json.loads(p.read_text()) if p.is_file() else {}
        for s in srcs:
            value = data.get(s)
            if not isinstance(value, int):
                return "unavailable"
            total += value
    return total


def cmd_report(args: argparse.Namespace) -> int:
    root = require_root(args.root)
    manifest = load_manifest(root, args.expect)
    score_doc = json.loads((args.outputs / "score.json").read_text())
    if score_doc.get("manifest") != args.expect:
        raise ReplayError("score.json was made under another manifest")
    print(report(manifest, score_doc, arm_tokens(args.outputs, manifest)))
    return 0


# ---------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("select")
    s.add_argument("--count", type=int, default=8)
    s.add_argument("--receipts", type=Path, default=DEFAULT_RECEIPTS)
    s.add_argument("--forge", type=Path, required=True)
    b = sub.add_parser("freeze")
    b.add_argument("--forge", type=Path, required=True)
    b.add_argument("--plants", type=Path, required=True)
    v = sub.add_parser("verify")
    v.add_argument("--expect", required=True)
    for name in ("score", "report"):
        c = sub.add_parser(name)
        c.add_argument("--expect", required=True)
        c.add_argument("--outputs", type=Path, required=True)
    args = p.parse_args(argv)
    handler = {"select": cmd_select, "freeze": cmd_freeze, "verify": cmd_verify,
               "score": cmd_score, "report": cmd_report}
    return handler[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
