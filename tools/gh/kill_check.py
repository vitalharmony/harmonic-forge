#!/usr/bin/env python3
"""Prove an AC-bearing test fails when its named mechanism is stubbed (F846)."""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import preclose_check as preclose  # noqa: E402
import preclose_passes  # noqa: E402  (harmonic-forge#1077)
import _caller_path  # noqa: E402  (harmonic-forge#1117)
import _scratch  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "onboard"))
import manifest_scope  # noqa: E402  (harmonic-forge#1598)

SCRATCH_AGE_SECONDS = 24 * 60 * 60


def run_command(argv: list[str], *, cwd: Path | None = None,
                env: dict[str, str] | None = None, timeout: int | None = None,
                input_bytes: bytes | None = None) -> subprocess.CompletedProcess:
    process = subprocess.Popen(argv, cwd=cwd, env=env, start_new_session=True,
                               stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        stdout, stderr = process.communicate(input=input_bytes, timeout=timeout)
    except BaseException:
        # The test runs in its own session: terminal Ctrl-C reaches this
        # process, not its children. Kill the group on every interruption,
        # not only on timeout, before scratch cleanup can begin.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            process.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            # A descendant that escaped the process group must not hold this
            # runner hostage through inherited capture pipes.
            if process.stdout:
                process.stdout.close()
            if process.stderr:
                process.stderr.close()
        raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def git_value(*args: str) -> str:
    result = run_command(["git", *args])
    if result.returncode:
        raise SystemExit(f"kill-check: git {' '.join(args)} failed: "
                         f"{result.stderr.decode(errors='replace').strip()}")
    return result.stdout.decode().strip()


def own_repo(repo_arg: str) -> str:
    """The registered repo, refusing one that is not this checkout's."""
    repo = preclose.registered_repo(repo_arg)
    actual = preclose.origin_repo()
    if actual != preclose.normalize_repo(repo):
        raise SystemExit(f"kill-check: --repo {repo} does not match this checkout's origin {actual}")
    return repo


def head_commit(head: str) -> str:
    return git_value("rev-parse", "--verify", f"{head}^{{commit}}")


def identity(repo_arg: str, issue: int, base: str, head: str) -> tuple[str, str, dict]:
    """(repo, head sha, change identity) -- harmonic-forge#1077: the receipt
    is keyed by change identity, never patch-id."""
    repo, sha = own_repo(repo_arg), head_commit(head)
    return repo, sha, preclose.local_change_identity(base, sha)


def receipt_path(repo: str, issue: int) -> Path:
    return preclose.receipt_dir() / f"{preclose._repo_key(repo)}_{issue}.kill.json"


def read_receipt(repo: str, issue: int) -> dict | None:
    try:
        data = json.loads(receipt_path(repo, issue).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def covering_receipt(repo: str, issue: int, sha: str, *, repo_dir=None,
                     main_ref: str = "origin/main") -> bool:
    """A pass/waived receipt for this issue whose change identity accepts
    `sha` (exact head, or a clean replay of it). A legacy receipt with only a
    patch-id covers its exact head alone (harmonic-forge#1077)."""
    receipt = read_receipt(repo, issue)
    if not (receipt and receipt.get("repo") == repo and receipt.get("issue") == issue
            and receipt.get("status") in ("pass", "waived")):
        return False
    return preclose_passes.accepts_entry(receipt, sha, repo_dir, main_ref,
                                         sha_key="head_sha")


def write_receipt(repo: str, issue: int, payload: dict) -> Path:
    directory = preclose.receipt_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = receipt_path(repo, issue)
    name: str | None = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=directory, suffix=".tmp", delete=False,
                                         encoding="utf-8") as handle:
            name = handle.name
            json.dump(payload, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if name is not None:
            Path(name).unlink(missing_ok=True)
    return path


def refuse_all(problems: list[str]) -> None:
    """One refusal naming every problem (harmonic-forge#1452 AC3); a single
    problem keeps its own one-line text."""
    if len(problems) == 1:
        raise SystemExit(f"kill-check: {problems[0]}")
    if problems:
        raise SystemExit(f"kill-check: {len(problems)} problems:\n" + "\n".join(
            f"{number}. {problem}" for number, problem in enumerate(problems, 1)))


def _checked_entry(number: int, entry: object) -> tuple[dict | None, Path | None, list[str]]:
    """(the check or None, its patch when that is readable, every problem)."""
    if not isinstance(entry, dict):
        return None, None, [f"check {number} must be an object"]
    problems: list[str] = []
    ac, mechanism, patch_arg, test = (entry.get(key) for key in
                                      ("ac", "mechanism", "patch", "test"))
    if not all(isinstance(value, str) and value.strip()
               for value in (ac, mechanism, patch_arg)):
        problems.append(f"check {number} needs non-empty ac, mechanism, patch")
    if not isinstance(test, list) or not test or not all(
            isinstance(token, str) and token for token in test):
        problems.append(f"check {number} needs a non-empty argv string list")
    patch, patch_text = None, ""
    if isinstance(patch_arg, str) and patch_arg.strip():
        try:
            patch = Path(patch_arg).resolve()
            patch_text = patch.read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:  # ValueError: not UTF-8, or a NUL in the path
            problems.append(f"cannot read patch {patch or patch_arg!r}: {exc}")
            patch = None
    if problems:
        return None, patch, problems
    return {"ac": ac, "mechanism": mechanism, "patch_path": str(patch),
            "patch_text": patch_text,
            "patch_sha256": hashlib.sha256(patch_text.encode()).hexdigest(),
            "test": test}, patch, []


def read_checks(path_arg: str) -> tuple[list[dict], list[tuple[int, Path]], list[str]]:
    """(every sound check, every readable patch with its check's number, every
    problem in the file)."""
    path = Path(path_arg).resolve()
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], [], [f"cannot read checks {path}: {exc}"]
    if not isinstance(entries, list) or not entries:
        return [], [], ["--checks must be a non-empty JSON list"]
    checks: list[dict] = []
    patches: list[tuple[int, Path]] = []
    problems: list[str] = []
    for number, entry in enumerate(entries, 1):
        check, patch, found = _checked_entry(number, entry)
        problems += found
        if check is not None:
            checks.append(check)
        if patch is not None:
            patches.append((number, patch))
    return checks, patches, problems


def checked_inputs(path_arg: str) -> list[dict]:
    checks, _patches, problems = read_checks(path_arg)
    refuse_all(problems)
    return checks


def scratch_parent() -> Path:
    parent = Path.home() / ".cache" / "kill-check"
    parent.mkdir(parents=True, exist_ok=True)
    return parent.resolve()


def lease_path(directory: Path) -> Path:
    return directory.with_name(directory.name + ".lease")


@contextlib.contextmanager
def scratch_lease(directory: Path):
    path = lease_path(directory)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    if not directory.exists():
        path.unlink(missing_ok=True)


def reap_old(parent: Path) -> None:
    cutoff = time.time() - SCRATCH_AGE_SECONDS
    for path in parent.iterdir():
        if (path.name.startswith("kill-check-") and path.is_dir()
                and not path.is_symlink() and path.stat().st_mtime < cutoff):
            lease = lease_path(path)
            fd = os.open(lease, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "a+") as handle:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue  # An active run owns this scratch, regardless of age.
                error = remove_tree(path)
                if error:
                    raise RuntimeError(f"cannot reap {path}: {error}")
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            lease.unlink(missing_ok=True)


def materialize(directory: Path, sha: str, origin: str) -> None:
    archive = run_command(["git", "archive", sha])
    if archive.returncode:
        raise RuntimeError(f"git archive failed: {archive.stderr.decode(errors='replace')}")
    extract = run_command(["tar", "-x", "-C", str(directory)], input_bytes=archive.stdout)
    if extract.returncode:
        raise RuntimeError(f"tar extraction failed: {extract.stderr.decode(errors='replace')}")
    # harmonic-forge#871: without these, the commit below starts a detached
    # `git maintenance run --auto` -> `git repack --cruft` that deletes the
    # loose objects while the checks copy this tree. Repo-level, so it also
    # covers git that a check's own test command runs here.
    for argv in (["git", "init", "-q"],
                 ["git", "config", "gc.auto", "0"],
                 ["git", "config", "maintenance.auto", "false"],
                 ["git", "add", "-A"],
                 ["git", "-c", "user.name=kill-check", "-c", "user.email=kill-check@localhost",
                  "commit", "-q", "-m", "base"],
                 ["git", "branch", "-M", "main"],
                 ["git", "remote", "add", "origin", origin],
                 ["git", "update-ref", "refs/remotes/origin/main", "HEAD"]):
        result = run_command(argv, cwd=directory)
        if result.returncode:
            raise RuntimeError(f"{' '.join(argv)} failed: "
                               f"{result.stderr.decode(errors='replace')}")


def remove_tree(directory: Path) -> str | None:
    """Remove scratch, repairing test-created permissions, or report failure."""
    if not directory.exists():
        return None
    try:
        # Walk top-down so restoring each directory's search bit permits the
        # next level. Never follow or chmod symlinks out of scratch.
        directory.chmod(stat.S_IRWXU)
        for root, dirs, _files in os.walk(directory, topdown=True, followlinks=False):
            for name in dirs:
                child = Path(root) / name
                if not child.is_symlink():
                    child.chmod(stat.S_IRWXU)
        shutil.rmtree(directory)
    except OSError as exc:
        return str(exc)
    return None if not directory.exists() else f"{directory} still exists"


def one_check(check: dict, *, sha: str, origin: str, repo: str,
              parent: Path, timeout: int) -> dict:
    result = {**check, "baseline_rcs": [], "control_rc": None,
              "mutated_rc": None, "verdict": "error"}
    # harmonic-forge#1600: `tmp` is the check's TMPDIR, a sibling of the scratch repo.
    directory, tmp = (Path(tempfile.mkdtemp(prefix=f"kill-check-{p}", dir=parent)) for p in ("", "tmp-"))
    snapshot: Path | None = None
    with contextlib.ExitStack() as leases:
        leases.enter_context(scratch_lease(directory))
        try:
            materialize(directory, sha, origin)
            # harmonic-forge#865: mark the child as a test so belt writers it reaches never touch
            # the real store; #907: its telemetry, and #1600: its temp files, stay out of it too.
            env = {"HF_REAL_TMPDIR": tempfile.gettempdir(), **os.environ, "PYTHONDONTWRITEBYTECODE": "1",
                   "HARMONIC_FORGE_TESTING": "1", **dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(tmp)),
                   "HARMONIC_FORGE_TELEMETRY_STORE": str(directory / ".telemetry-store")}
            forge = manifest_scope.forge_project()
            if forge and manifest_scope.normalize_repo(repo) == forge.repo:
                env["HARMONIC_FORGE_ROOT"] = str(directory)
            for _ in range(2):
                baseline = run_command(check["test"], cwd=directory, env=env, timeout=timeout)
                result["baseline_rcs"].append(baseline.returncode)
                if baseline.returncode:
                    result["verdict"] = "broken-test" if len(result["baseline_rcs"]) == 1 else "flaky"
                    return result
            # Match control and mutant from one post-baseline state and path.
            snapshot = Path(tempfile.mkdtemp(prefix="kill-check-snapshot-", dir=parent))
            leases.enter_context(scratch_lease(snapshot))
            shutil.copytree(directory, snapshot, dirs_exist_ok=True, symlinks=True)
            control = run_command(check["test"], cwd=directory, env=env, timeout=timeout)
            result["control_rc"] = control.returncode
            if control.returncode:
                result["verdict"] = "flaky"
                return result
            removal_error = remove_tree(directory)
            if removal_error:
                raise RuntimeError(f"cannot restore control state: {removal_error}")
            shutil.copytree(snapshot, directory, symlinks=True)
            patch_bytes = check["patch_text"].encode()
            for argv in (["git", "apply", "--check", "-"], ["git", "apply", "-"]):
                applied = run_command(argv, cwd=directory, input_bytes=patch_bytes)
                if applied.returncode:
                    result["verdict"] = "patch-failed"
                    result["detail"] = applied.stderr.decode(errors="replace").strip()
                    return result
            mutated = run_command(check["test"], cwd=directory, env=env, timeout=timeout)
            result["mutated_rc"] = mutated.returncode
            result["verdict"] = "vacuous" if mutated.returncode == 0 else "killed"
        except subprocess.TimeoutExpired:
            result["verdict"] = "timeout"
        except (OSError, RuntimeError) as exc:
            result["detail"] = str(exc)
        finally:
            errors = [error for error in (remove_tree(directory), remove_tree(tmp),
                                          remove_tree(snapshot) if snapshot else None) if error]
            if errors:
                result["verdict"] = "cleanup-failed"
                result["detail"] = "; ".join(errors)
    return result


#: harmonic-forge#1291: the receipt is gate_receipt's state-bound one (the
#: registry binds --head, the --checks file and every patch it names, and the
#: exact arguments); the PreToolUse gate reads the same receipt.
TOOL_PATH = "tools/gh/kill_check.py"


def _unapplied(sha: str, patches: list[tuple[int, Path]]) -> list[str]:
    """Every patch that does not apply at `sha`, tried in a throwaway index."""
    problems = []
    with tempfile.TemporaryDirectory(prefix="kill-check-validate-") as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        subprocess.run(["git", "read-tree", sha], check=True, capture_output=True, env=env)
        for number, patch in patches:
            done = subprocess.run(["git", "apply", "--check", "--cached", str(patch)],
                                  capture_output=True, text=True, env=env)
            if done.returncode != 0:
                problems.append(f"check {number}'s patch does not apply at "
                                f"{sha[:12]}: {done.stderr.strip()}")
    return problems


def validate(args: argparse.Namespace) -> int:
    """harmonic-forge#1215 AC2: the read-only preflight of `run`. Checks the
    checks file's schema and that every patch applies at `--head`, using a
    throwaway index; runs no test and writes nothing to the repo. One run names
    every problem it can check (harmonic-forge#1452 AC3): only the patches need
    the head, only --base reads both refs, and neither reads --repo."""
    import _preflight  # noqa: PLC0415
    problems: list[str] = []
    sha = ""
    try:
        own_repo(args.repo)
    except SystemExit as exc:
        problems.append(str(exc).removeprefix("kill-check: "))
    try:
        sha = head_commit(args.head)
        preclose.local_change_identity(args.base, sha)
    except SystemExit as exc:
        problems.append(str(exc).removeprefix("kill-check: "))
    checks, patches, found = read_checks(args.checks)
    problems += found
    if args.timeout <= 0:
        problems.append("--timeout must be positive")
    if sha:
        problems += _unapplied(sha, patches)
    refuse_all(problems)
    _preflight.record(TOOL_PATH, sys.argv[1:])
    print(f"kill-check --validate: {len(checks)} check(s) valid at {sha[:12]}; "
          f"`run` with the same arguments is unlocked")
    return 0


def run(args: argparse.Namespace) -> int:
    repo, sha, change = identity(args.repo, args.issue, args.base, args.head)
    import _preflight  # noqa: PLC0415
    refusal = _preflight.require(TOOL_PATH, sys.argv[1:])
    if refusal:
        print(f"[kill-check] {refusal}", file=sys.stderr)
        return 1
    payload = {"repo": repo, "issue": args.issue, "head_sha": sha,
               "change_identity": change, "checks": [],
               "recorded_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    with preclose.receipt_lock(repo, args.issue):
        write_receipt(repo, args.issue, {**payload, "status": "running"})
        try:
            checks = checked_inputs(args.checks)  # Resolve before scratch commands.
            if args.timeout <= 0:
                raise ValueError("--timeout must be positive")
            origin = git_value("remote", "get-url", "origin")
            # harmonic-forge#949: under the shared, locked, reaped scratch root.
            with _scratch.scratch_dir(f"kill-check {repo}#{args.issue}", prefix="kill-check-") as parent:
                results = [one_check(check, sha=sha, origin=origin, repo=repo,
                                     parent=parent, timeout=args.timeout) for check in checks]
        except (Exception, SystemExit) as exc:
            # checked_inputs/git_value use SystemExit for invalid input;
            # record failure rather than leaving an ambiguous running receipt.
            # Deliberately leave KeyboardInterrupt uncaught: an interrupted
            # recheck must retain its nonpassing running receipt.
            write_receipt(repo, args.issue, {**payload, "status": "fail", "error": str(exc)})
            raise
        status = "pass" if all(item["verdict"] == "killed" for item in results) else "fail"
        path = write_receipt(repo, args.issue,
                             {**payload, "scratch_parent": str(parent),
                              "checks": results, "status": status})
    print("AC | Mechanism | Verdict")
    for item in results:
        print(f"{item['ac']} | {item['mechanism']} | {item['verdict']}")
    print(f"kill-check: {status}; receipt: {path}")
    return 0 if status == "pass" else 1


#: harmonic-forge#1737 AC3: printed on every probe run.
PROBE_NOTICE = "probe: proves nothing to the preclose gate; commit, then kill_check run"


def snapshot_sha(worktree: bool) -> str:
    """harmonic-forge#1737 AC2: the full SHA of HEAD, or, with `worktree`, of a
    throwaway commit of the working tree, untracked files included. A private
    `GIT_INDEX_FILE` is passed only in each snapshot subprocess's own env, so
    the real index, the working tree, the stash list and every ref are left
    as they were, and `materialize`'s git calls never inherit it."""
    head = git_value("rev-parse", "--verify", "HEAD^{commit}")
    if not worktree:
        return head
    with tempfile.TemporaryDirectory(prefix="kill-check-probe-") as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        steps = (["git", "read-tree", head], ["git", "add", "-A"], ["git", "write-tree"])
        tree = ""
        for argv in steps:
            done = run_command(argv, env=env)
            if done.returncode:
                raise SystemExit(f"kill-check: {' '.join(argv)} failed: "
                                 f"{done.stderr.decode(errors='replace').strip()}")
            tree = done.stdout.decode().strip()
        done = run_command(["git", "-c", "user.name=kill-check", "-c", "user.email=kill-check@localhost",
                            "commit-tree", tree, "-p", head, "-m", "kill-check probe"], env=env)
        if done.returncode:
            raise SystemExit(f"kill-check: commit-tree failed: {done.stderr.decode(errors='replace').strip()}")
        return done.stdout.decode().strip()


def selected(checks: list[dict], only: str | None) -> list[dict]:
    """harmonic-forge#1737 AC1: the checks whose mechanism starts with one of
    the comma-separated prefixes; an unmatched prefix refuses."""
    if only is None:
        return checks
    prefixes = [p.strip() for p in only.split(",") if p.strip()]
    # Pass-1 finding: an --only that names no prefix (`,`, ` `, an empty
    # variable) refuses; it never selects nothing and exits 0.
    if not prefixes:
        raise SystemExit(f"kill-check: --only {only!r} names no mechanism prefix")
    unmatched = [p for p in prefixes if not any(c["mechanism"].startswith(p) for c in checks)]
    if unmatched:
        raise SystemExit(f"kill-check: --only names no check: {', '.join(unmatched)}")
    return [c for c in checks if any(c["mechanism"].startswith(p) for p in prefixes)]


def _clear_local_git_env() -> None:
    """Remove from this process's environment every name git lists as
    repository-local (`git rev-parse --local-env-vars`: GIT_DIR, GIT_WORK_TREE,
    GIT_INDEX_FILE, GIT_COMMON_DIR, ...), so no git run after it can reach the
    caller's repository. A git that cannot list them refuses: probe never runs
    scratch git with an environment it could not clear."""
    done = run_command(["git", "rev-parse", "--local-env-vars"])
    names = done.stdout.decode().split() if done.returncode == 0 else []
    if not names:
        raise SystemExit("kill-check: probe cannot list git's repository-local variables "
                         "(`git rev-parse --local-env-vars`); refusing to run scratch git")
    for name in names:
        os.environ.pop(name, None)


def probe(args: argparse.Namespace) -> int:
    """harmonic-forge#1737: run chosen checks with `run`'s own `one_check`,
    writing no receipt and touching no precheck record (AC3)."""
    checks = selected(checked_inputs(args.checks), args.only)
    if not checks:
        raise SystemExit("kill-check: probe selected no check")
    if args.timeout <= 0:
        raise SystemExit("kill-check: --timeout must be positive")
    # Pass-1 finding (AC5): the repo resolves as `run`'s identity() resolves
    # it, through the onboarded registry; an origin it cannot resolve refuses.
    found = preclose.origin_repo()
    if found is None:
        raise SystemExit("kill-check: probe cannot resolve this checkout's origin to a repo; "
                         "`run` would refuse it too")
    repo = preclose.registered_repo(found)
    sha = snapshot_sha(args.worktree)
    origin = git_value("remote", "get-url", "origin")
    # Sticky-wicket PATCH (issuecomment-7385788255): every read of the caller's
    # repository is done, so drop every repository-local git variable a caller
    # can pass down (a hook in a linked worktree exports GIT_DIR and
    # GIT_INDEX_FILE) before any scratch git, test command or `git apply` runs.
    _clear_local_git_env()
    print(f"kill-check probe at {sha} ({'working tree' if args.worktree else 'HEAD'})")
    with _scratch.scratch_dir(f"kill-check probe {repo}", prefix="kill-check-") as parent:
        results = [one_check(check, sha=sha, origin=origin, repo=repo,
                             parent=parent, timeout=args.timeout) for check in checks]
    print("AC | Mechanism | Verdict")
    for item in results:
        print(f"{item['ac']} | {item['mechanism']} | {item['verdict']}")
    print(PROBE_NOTICE)
    return 0 if all(item["verdict"] == "killed" for item in results) else 1


def waive(args: argparse.Namespace) -> int:
    if not args.reason or not args.reason.strip():
        raise SystemExit("kill-check: waive needs --reason quoting the operator's instruction")
    repo, sha, change = identity(args.repo, args.issue, args.base, args.head)
    with preclose.receipt_lock(repo, args.issue):
        path = write_receipt(repo, args.issue,
                             {"repo": repo, "issue": args.issue, "head_sha": sha,
                              "change_identity": change, "status": "waived", "reason": args.reason,
                              "checks": [], "recorded_at": dt.datetime.now(dt.timezone.utc).isoformat()})
    print(f"kill-check: waiver recorded; receipt: {path}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "waive"):
        command = commands.add_parser(name)
        command.add_argument("--repo", required=True)
        command.add_argument("--issue", type=int, required=True)
        command.add_argument("--base", default="origin/main")
        command.add_argument("--head", default="HEAD")
        if name == "run":
            command.add_argument("--checks", required=True)
            command.add_argument("--timeout", type=int, default=300)
            command.add_argument("--validate", action="store_true",
                                 help="read-only preflight: schema and patch-apply checks, no test run "
                                      "(harmonic-forge#1215); unlocks `run` with the same arguments")
        else:
            command.add_argument("--reason", required=True)
    # harmonic-forge#1737: try chosen checks before a commit; no receipt.
    command = commands.add_parser("probe", help="run chosen checks at HEAD or the working tree; "
                                                "writes no receipt and proves nothing to the gate")
    command.add_argument("--checks", required=True)
    command.add_argument("--only", help="comma-separated mechanism prefixes")
    command.add_argument("--worktree", action="store_true",
                         help="snapshot the working tree, untracked files included")
    command.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()
    _caller_path.resolve_args(args, 'checks')  # harmonic-forge#1117 AC2
    if args.command == "probe":
        raise SystemExit(probe(args))
    if args.command == "run" and args.validate:
        raise SystemExit(validate(args))
    raise SystemExit(run(args) if args.command == "run" else waive(args))


if __name__ == "__main__":
    main()
