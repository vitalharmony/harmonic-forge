"""Per-issue preclose pass accounting (harmonic-forge#834).

Operator ruling, 2026-09-30: **at most two preclose passes per issue.** A
rebase, or any head change whose diff is patch-identical to a reviewed one,
is not a new pass. A third pass is never run:

- both passes left surviving findings: the sticky-wicket agent decides patch
  (the operator's ``--force`` covers the final head) or reforge (a new branch,
  and the count restarts);
- anything else goes to the operator.

**Reforge is the operator's instruction, never Lane 1's own** (F834 pass 2,
sticky-wicket PATCH verdict): "sticky-wicket ruled reforge" is an off-machine
authorization no local check can establish, and branch names are renameable
and absent under a detached HEAD, so a branch-name fence was self-service.
``--reforge`` therefore requires ``--force``, and even then refuses a diff a
completed pass already covers. It starts a new epoch; the old passes stay in
``pass_history`` as the record.

The count rides in the receipt itself (``pass_history``), carried forward by
every receipt write, planned or complete. It never depends on the telemetry
archive (harmonic-forge#826), which is best-effort and swallows every error.
Shared by ``preclose_check.py`` and ``block_missing_preclose_inspection.py``
so both enforcement points say exactly the same thing (AC4).

Issue #845 adds an earlier circuit breaker: when pass 1 has two surviving
findings with the same author-declared mechanism, sticky-wicket rules on the
approach before Lane 1 fixes either symptom.

**Change identity, not patch-id (harmonic-forge#1077).** Every acceptance --
``covered`` here, the merge hook, the kill-check receipt and
``--post-verdict``'s base tie -- goes through ``change_identity``/``accepts``:
a head is the reviewed change when (a) it is the reviewed head SHA, or (b) a
``git merge-tree`` replay of the reviewed commit onto the head's own base is
clean and yields exactly the head's tree (only package.json ``version`` and
package-lock.json ``version``/``packages[""].version`` are exempt, and only
in (b)). patch-id discarded hunk position, so the same edit to a second
identical block hashed as reviewed.

Migration note: a pass recorded before #1077 carries no ``change_identity``.
It is accepted only at its exact recorded SHA; a rebased head under such a
receipt needs a new pass (or the operator's ``--force``), and the merge hook
says so naming #1077.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone

MAX_PASSES = 2
#: harmonic-forge#1330 ruling 2: at most two reforge epochs per issue (epochs 1
#: and 2; epoch 0 is the original approach). A third goes to the operator.
MAX_REFORGE_EPOCHS = 2
REFORGE_CAP = (
    "Two reforge epochs are complete for this issue. A third --force --reforge is refused, "
    "with or without a FORCE grant (harmonic-forge#1330): take it to the operator as a "
    "re-scope decision."
)

#: harmonic-forge#1189: the stop rule, recorded in shadow beside the cap and
#: FORCE and never consulted by them. Bump on any change to its classification.
SHADOW_RULE_VERSION = 2  # harmonic-forge#1767: repro-unavailable, reverify-unavailable
#: Which finding threat tags each declared threat model contains.
THREAT_MODELS = {"good-faith": {"good-faith"}, "hostile-author": {"good-faith", "hostile-author"}}

STICKY_WICKET = (
    "Two preclose passes are complete, and both left surviving findings. Do not run a "
    "third. Invoke the sticky-wicket agent on this issue: 'patch' means one cross-family "
    "post-verdict check reads just the patch (preclose_check.py's --post-verdict), then the "
    "operator --forces the final head; 'reforge' means a new branch, and the pass count "
    "restarts."
)
#: harmonic-forge#1330 sticky-wicket PATCH: the sticky-wicket case once the
#: reforge cap is reached. A separate string, never a change to STICKY_WICKET:
#: imc_waiver, post_verdict_refusal and preclose_check compare against it.
STICKY_WICKET_AT_CAP = (
    "Two preclose passes are complete, and both left surviving findings. Do not run a "
    "third. Invoke the sticky-wicket agent on this issue: 'patch' means one cross-family "
    "post-verdict check reads just the patch (the post-verdict mode of preclose_check.py), "
    "then the operator --forces the final head. Two reforge epochs are already complete, so "
    "a 'reforge' verdict no longer starts a new branch: REFORGE now goes to the operator as "
    "a re-scope decision (harmonic-forge#1330)."
)
OPERATOR = (
    "Two preclose passes are complete. Do not run a third. Escalate to the operator; "
    "--force is their instruction, not yours."
)
CLUSTER_ROUTE = (
    "Pass 1 has multiple surviving findings from the same mechanism: {mechanisms}. "
    "Invoke the sticky-wicket agent now, before fixing anything, then record its "
    "verdict with preclose_check.py --repo {repo} --issue {issue} --cluster-verdict "
    "PATCH --comment-url <url> (or REFORGE, which proceeds only with the operator's "
    "--force --reforge). The operator may bypass an unresolved cluster with --force."
)
#: harmonic-forge#1330 post-verdict check: the reforge clause CLUSTER_ROUTE carries,
#: and what replaces it once two reforge epochs are complete. cluster_message swaps
#: one for the other, so the route never offers a reforge the cap would refuse.
CLUSTER_ROUTE_REFORGE = ("(or REFORGE, which proceeds only with the operator's "
                         "--force --reforge)")
CLUSTER_ROUTE_REFORGE_AT_CAP = ("(two reforge epochs are complete, so a REFORGE verdict "
                                "goes to the operator as a re-scope decision)")


def normalize_mechanism(mechanism: str) -> str:
    """The deliberately narrow comparison promised by F845.

    This is not inference over prose: it only casefolds and collapses
    whitespace in the author-declared key. Near-synonyms remain distinct.
    """
    return " ".join(mechanism.casefold().split())


def patch_id(diff_text: str | None) -> str | None:
    """``git patch-id --verbatim`` of a unified diff, or None when it cannot be
    computed. Since harmonic-forge#1077 it is never an acceptance basis; it
    only labels the post-verdict check's patch.

    ``--verbatim``, never ``--stable``: ``--stable`` strips whitespace, so a
    Python or YAML re-indent that changes behavior hashed as "the same diff"
    and merged unreviewed (harmonic-forge#834 preclose, three refuters)."""
    if not diff_text:
        return None
    try:
        # harmonic-forge#1714: through the isolated wrapper; patch-id reads
        # no repository, so it needs no checkout top.
        result = run_git(None, "patch-id", "--verbatim", stdin=diff_text, repo=False)
    except (OSError, subprocess.SubprocessError):
        return None
    fields = result.stdout.split()
    return fields[0] if result.returncode == 0 and fields else None


#: The ref ``change_identity`` takes its merge base against by default.
MAIN_REF = "origin/main"
#: ``MAIN_REF`` fully qualified: ``resolved_rebase``'s main pin resolves this,
#: never the short name a local tag or branch can shadow (harmonic-forge#1662).
MAIN_REF_QUALIFIED = "refs/remotes/origin/main"
#: (b)'s only exemption: these JSON keys, in these files (by basename), and
#: nothing else -- never a nested ``"version"`` (harmonic-forge#1077 AC4).
VERSION_EXEMPT = {
    "package.json": (("version",),),
    "package-lock.json": (("version",), ("packages", "", "version")),
}
LEGACY_RECEIPT = (
    "This receipt predates harmonic-forge#1077: its pass records no change identity, "
    "only a patch-id, and patch-id is no longer an acceptance basis. It is accepted "
    "only at its exact reviewed head {reviewed}. A re-review of this head is required "
    "(a new pass, or the operator's --force)."
)


#: harmonic-forge#1662 D88: the only PATH the isolated git sees, and the only
#: place its binary is resolved from. D78's and D82's block list of inherited
#: variables is gone: the environment is built from nothing (``_isolated_env``),
#: so no inherited GIT_* (GIT_DIR, GIT_COMMON_DIR, GIT_WORK_TREE, GIT_EXEC_PATH,
#: GIT_ALTERNATE_OBJECT_DIRECTORIES, GIT_GLOB_PATHSPECS, GIT_CONFIG_*, ...) and
#: no inherited PATH ever reaches git or the child gits range-diff runs.
_TRUSTED_PATH = "/usr/bin:/bin"
#: Set for the duration of ``resolved_rebase`` to its isolated environment
#: (D82): ``run_git`` then runs every call with it and ``_PINNED_CONFIG``.
_SANITIZED_GIT = contextvars.ContextVar("preclose_passes_sanitized_git", default=None)
#: D88: the absolute git binary ``resolved_rebase`` resolved once from
#: ``_TRUSTED_PATH``; ``run_git`` invokes it, never a bare ``git``.
_ISOLATED_GIT = contextvars.ContextVar("preclose_passes_isolated_git", default=None)
#: harmonic-forge#1662 D82: every config that shapes the bytes of the replay,
#: the range-diff pairing or the hashed resolution diff, or that runs a program
#: on this path, pinned on each call to git's default (diff.renames aside:
#: false, which cannot change a diff of the declared paths, since each must
#: exist in the replay so none is an add, and merge.renames is pinned to its
#: own default, true, so the replay is unchanged). `-c` reaches the child gits
#: range-diff runs. D88: core.abbrev=no (full object names), so no id in the
#: output depends on how many objects the store holds, and
#: core.ignorecase=false, so attribute matching (check-attr and merge-tree
#: alike) never follows the repo's allowlisted value.
_PINNED_CONFIG = (
    "core.fsmonitor=false", "core.untrackedCache=false", "core.attributesFile=/dev/null",
    "core.autocrlf=false", "core.bigFileThreshold=512m", "core.quotePath=true",
    "core.abbrev=no", "core.ignorecase=false", "core.useReplaceRefs=false",
    "core.hooksPath=/dev/null",
    "diff.noprefix=false", "diff.mnemonicPrefix=false", "diff.srcPrefix=a/",
    "diff.dstPrefix=b/", "diff.relative=false", "diff.renames=false",
    "diff.renameLimit=1000", "diff.context=3", "diff.interHunkContext=0",
    "diff.algorithm=myers", "diff.indentHeuristic=true", "diff.suppressBlankEmpty=false",
    "diff.orderFile=/dev/null", "diff.ignoreSubmodules=none", "diff.submodule=short",
    "diff.colorMoved=false", "color.ui=false", "color.diff=false",
    "log.showSignature=false", "log.showRoot=true", "i18n.logOutputEncoding=UTF-8",
    "merge.renormalize=false", "merge.conflictStyle=merge", "merge.renames=true",
    "merge.directoryRenames=conflict", "merge.renameLimit=7000",
)


def _trusted_git() -> str:
    """D88: the git binary on ``_TRUSTED_PATH``, as an absolute path; raises
    when there is none, so the check refuses rather than run another git."""
    found = shutil.which("git", path=_TRUSTED_PATH)
    if not found or not os.path.isabs(found):
        raise RuntimeError(f"no git binary on the fixed PATH {_TRUSTED_PATH}")
    return found


def _isolated_env(empty_dir: str) -> dict[str, str]:
    """D88 (completing D82): the whole environment of every git call in
    ``resolved_rebase``, built from nothing -- an allowlist, never a scrub of
    ``os.environ``. System and global config and attributes are cut off, and
    ``empty_dir`` (an empty directory made for the call) stands in for
    ``XDG_CONFIG_HOME`` and ``HOME``, so the default user attributes, ignore
    and config files are never read; only repo-local (and `-c`) config is."""
    return {"PATH": _TRUSTED_PATH, "LANG": "C", "LC_ALL": "C", "TZ": "UTC",
            "HOME": empty_dir, "XDG_CONFIG_HOME": empty_dir, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_ATTR_NOSYSTEM": "1"}


#: harmonic-forge#1714: the checkout top (or, for a bare repo, its git dir) of
#: the active ``isolated_git`` scope, keyed by the directory the scope was
#: entered with; ``run_git`` runs every repo call from it.
_GIT_TOP = contextvars.ContextVar("preclose_passes_git_top", default=None)
#: The empty directory of the active scope; the cwd of a call that reads no repo.
_EMPTY_DIR = contextvars.ContextVar("preclose_passes_empty_dir", default=None)


class GitIsolationError(subprocess.SubprocessError):
    """harmonic-forge#1714: the isolated git could not be set up (no trusted
    binary, no repository) or a call named a repository other than its
    scope's. A ``SubprocessError``, so every caller that already turns a git
    failure into a refusal does so here too; never a synthesized return code,
    since ``merge-base --is-ancestor`` reads exit 1 as an answer."""


def _resolve_top(binary: str, env: dict[str, str],
                 where: str | os.PathLike | None) -> tuple[str, str, bool]:
    """(top, git dir, bare) of the repository found at ``where`` (None: the
    process cwd). ``top`` is the checkout top, or the git dir itself for a
    bare repo (the merge hook's cache clone). Runs ``subprocess.run``
    directly, never ``run_git``, which tests replace.

    harmonic-forge#1714 pass-2 F3: every later call pins this git dir
    (``GIT_DIR``) and top (``GIT_WORK_TREE``), so a repo-local
    ``core.worktree`` can move the work tree but never make a call read
    another repository; ``_config_refusal`` then reads the named repo's own
    config. Raises ``GitIsolationError`` when git cannot read the repository,
    naming git's own error, rather than guessing a stand-in directory."""
    if where is not None and not os.path.isdir(where):
        raise GitIsolationError(f"{where} is not a directory")

    def ask(*args: str) -> str:
        done = subprocess.run([binary, *args], cwd=where, capture_output=True, text=True,
                              timeout=60, check=False, env=env)
        if done.returncode or not done.stdout.strip():
            raise GitIsolationError(f"git {' '.join(args)} failed in "
                                    f"{where if where is not None else os.getcwd()}: "
                                    f"{done.stderr.strip() or 'no output'}")
        return done.stdout.removesuffix("\n")
    git_dir = ask("rev-parse", "--absolute-git-dir")
    bare = ask("rev-parse", "--is-bare-repository") == "true"
    return (git_dir if bare else ask("rev-parse", "--show-toplevel")), git_dir, bare


@contextlib.contextmanager
def isolated_git(repo_dir: str | os.PathLike | None = None, *, repo: bool = True):
    """harmonic-forge#1714 (D121): the one isolated git of the preclose gate
    path. Inside it, every ``run_git`` call runs the ``_trusted_git`` binary
    with ``_isolated_env`` and ``_PINNED_CONFIG``, from the checkout top.
    Re-entrant: an inner scope reuses the outer one's binary and environment,
    and resolves (once) the top of any other repository it is entered with.
    ``repo=False`` sets up the environment only, for a call that reads no
    repository. Raises ``GitIsolationError`` when it cannot be set up."""
    active, tops = _SANITIZED_GIT.get(), _GIT_TOP.get()
    # A scope is active only when this function set it up whole; an
    # environment set some other way gets a full scope of its own.
    if active is not None and tops is not None:
        key = os.fspath(repo_dir) if repo_dir is not None else None
        if not repo or key in (tops or {}):
            yield
            return
        # The outermost scope owns this dict, so a top resolved here is kept
        # for the rest of that scope and resolved once per repository.
        tops[key] = _resolve_top(_ISOLATED_GIT.get(), active, repo_dir)
        yield
        return
    try:
        binary = _trusted_git()
    except RuntimeError as error:
        raise GitIsolationError(str(error)) from None
    with tempfile.TemporaryDirectory(prefix="preclose-git-env-") as empty_dir:
        env = _isolated_env(empty_dir)
        tops = {}
        if repo:
            key = os.fspath(repo_dir) if repo_dir is not None else None
            tops[key] = _resolve_top(binary, env, repo_dir)
        tokens = (_SANITIZED_GIT.set(env), _ISOLATED_GIT.set(binary), _GIT_TOP.set(tops),
                  _EMPTY_DIR.set(empty_dir))
        try:
            yield
        finally:
            for var, token in zip((_SANITIZED_GIT, _ISOLATED_GIT, _GIT_TOP, _EMPTY_DIR),
                                  tokens):
                var.reset(token)


def _user_config_env(env: dict[str, str]) -> dict[str, str]:
    """harmonic-forge#1714 (sticky-wicket PATCH, pass-2 F2): ``env`` with the
    user's own global config visible again -- the real HOME and
    XDG_CONFIG_HOME, and GIT_CONFIG_GLOBAL when the user sets one -- so git
    itself resolves ``core.excludesFile`` (``~``, includes and conditional
    includes alike). Everything else stays isolated: the binary, PATH, no
    system config, the pins."""
    env = dict(env)
    env["HOME"] = os.path.expanduser("~")
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        env["XDG_CONFIG_HOME"] = xdg
    else:
        env.pop("XDG_CONFIG_HOME", None)
    if os.environ.get("GIT_CONFIG_GLOBAL"):
        env["GIT_CONFIG_GLOBAL"] = os.environ["GIT_CONFIG_GLOBAL"]
    else:
        env.pop("GIT_CONFIG_GLOBAL", None)
    return env


def run_git(repo_dir: str | os.PathLike | None, *args: str, timeout: float | None = 60,
            text: bool = True, stdin: bytes | str | None = None,
            repo: bool = True, user_config: bool = False) -> subprocess.CompletedProcess:
    """Every git call on the preclose gate path (harmonic-forge#1714, D121).
    Module-level so a test can replace it. ``text=False`` returns raw bytes,
    for a hash that must match ``sha256sum`` of the same command's output
    (harmonic-forge#1662). Every call runs the fixed binary (D88) with the
    isolated environment and ``_PINNED_CONFIG`` (D78, D82), inside the active
    ``isolated_git`` scope or a one-call scope of its own, against the
    repository found at ``repo_dir`` (None: the process cwd): its git dir
    and work tree are pinned (``GIT_DIR``, ``GIT_WORK_TREE``) and the call runs
    from its top. ``repo=False``: a call that reads no repository, run from
    the scope's empty directory. ``user_config=True`` (``git status`` alone):
    the user's global config is visible, see ``_user_config_env``."""
    with isolated_git(repo_dir, repo=repo):
        env, binary = dict(_SANITIZED_GIT.get()), _ISOLATED_GIT.get()
        if repo:
            key = os.fspath(repo_dir) if repo_dir is not None else None
            resolved = (_GIT_TOP.get() or {}).get(key)
            if resolved is None:
                raise GitIsolationError(f"no checkout top resolved for {key!r}")
            cwd, git_dir, bare = resolved
            env["GIT_DIR"] = git_dir
            if not bare:
                env["GIT_WORK_TREE"] = cwd
        else:
            cwd = _EMPTY_DIR.get()
        if user_config:
            env = _user_config_env(env)
        pins = [part for pin in _PINNED_CONFIG for part in ("-c", pin)]
        return subprocess.run([binary, *pins, *args], cwd=cwd, capture_output=True, text=text,
                              timeout=timeout, check=False, env=env, input=stdin)


def _git_out(repo_dir, *args: str) -> str:
    """Stdout of a git call that must succeed; raises otherwise."""
    result = run_git(repo_dir, *args)
    if result.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _git_paths(repo_dir, *args: str, stdin: bytes | None = None) -> str:
    """Stdout of a git call that prints paths and must succeed, read as bytes
    and decoded without newline translation: text mode would turn a CR in a
    path into LF, so a declared path could match a different real one
    (harmonic-forge#1662). Decoded as ``sys.argv`` is, so they compare."""
    result = run_git(repo_dir, *args, text=False) if stdin is None \
        else run_git(repo_dir, *args, text=False, stdin=stdin)
    if result.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {os.fsdecode(result.stderr).strip()}")
    return os.fsdecode(result.stdout)


def _main_pin(repo_dir) -> str:
    """The commit ``MAIN_REF_QUALIFIED`` names. Raises when the short
    ``MAIN_REF`` is ambiguous (a tag, branch or other ref of that name, which
    git would resolve first), since ``--main`` and the merge base read the
    short name (harmonic-forge#1662)."""
    others = [ref for ref in (f"refs/{MAIN_REF}", f"refs/tags/{MAIN_REF}",
                              f"refs/heads/{MAIN_REF}", f"refs/remotes/{MAIN_REF}")
              if ref != MAIN_REF_QUALIFIED
              and run_git(repo_dir, "show-ref", "--verify", "--quiet", ref).returncode == 0]
    chosen = run_git(repo_dir, "rev-parse", "--symbolic-full-name", MAIN_REF)
    if others or chosen.returncode or chosen.stdout.strip() != MAIN_REF_QUALIFIED:
        raise RuntimeError(f"the ref name {MAIN_REF} is ambiguous: "
                           f"{', '.join(others) or chosen.stdout.strip() or 'unresolved'} "
                           f"shadows or replaces {MAIN_REF_QUALIFIED}")
    return _git_out(repo_dir, "rev-parse", "--verify", f"{MAIN_REF_QUALIFIED}^{{commit}}")


def merge_base(repo_dir, main_ref: str, head_sha: str) -> str:
    return _git_out(repo_dir, "merge-base", main_ref, head_sha)


def change_identity(repo_dir, head_sha: str, main_ref: str = MAIN_REF) -> dict:
    """harmonic-forge#1077 AC1: ``{head_sha, merge_base_sha, tree}`` of the
    commit ``head_sha`` from local git -- never from ``gh pr diff``. Raises
    when git cannot resolve it."""
    head = _git_out(repo_dir, "rev-parse", "--verify", f"{head_sha}^{{commit}}")
    return {"head_sha": head, "merge_base_sha": merge_base(repo_dir, main_ref, head),
            "tree": _git_out(repo_dir, "rev-parse", "--verify", f"{head}^{{tree}}")}


def _strict_json(text: str):
    def pairs(items):
        keys = [key for key, _ in items]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate JSON key")
        return dict(items)
    # F1036 epoch 2 survivor 3: a number compares by its type and literal text,
    # never as a float, so two distinct large values cannot compare equal and
    # 1 never equals 1.0 (the type-strict exemption above).
    return json.loads(text, object_pairs_hook=pairs, parse_float=lambda s: ("float", s),
                      parse_int=lambda s: ("int", s))


def _without_exempt(document, paths: tuple[tuple[str, ...], ...]):
    for path in paths:
        node = document
        for key in path[:-1]:
            node = node.get(key) if isinstance(node, dict) else None
        if isinstance(node, dict):
            node.pop(path[-1], None)
    return document


def _strict_equal(a, b) -> bool:
    """JSON equality with exact types (harmonic-forge#1077 preclose pass 1):
    Python ``==`` equates ``true``, ``1`` and ``1.0``; this does not. Key
    sets and list order must match exactly."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_strict_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_strict_equal(x, y) for x, y in zip(a, b))
    return a == b


def _equal_but_exempt(repo_dir, replay_tree: str, head_tree: str,
                      skip: set[str] = frozenset()) -> bool:
    """True when the two trees differ only in the exempt JSON keys. Paths in
    ``skip`` (a version-only conflict, harmonic-forge#1086) are not compared."""
    raw = _git_out(repo_dir, "diff-tree", "-r", "-z", "--no-renames", replay_tree, head_tree)
    fields = [field for field in raw.split("\0") if field != ""] if raw else []
    if len(fields) % 2:
        return False
    for meta, path in zip(fields[0::2], fields[1::2]):
        if path in skip:
            continue
        old_mode, new_mode, _old, _new, status = meta.lstrip(":").split()
        exempt = VERSION_EXEMPT.get(os.path.basename(path))
        # F1036 epoch 2 survivor 3: a symlink's blob is its link text, never JSON.
        if status != "M" or old_mode != new_mode or old_mode != "100644" or exempt is None:
            return False
        before = _strict_json(_git_out(repo_dir, "cat-file", "blob", f"{replay_tree}:{path}"))
        after = _strict_json(_git_out(repo_dir, "cat-file", "blob", f"{head_tree}:{path}"))
        if not _strict_equal(_without_exempt(before, exempt), _without_exempt(after, exempt)):
            return False
    return True


def accepts(recorded: dict | None, cur_head: str, cur_base: str | None = None,
            repo_dir=None, main_ref: str = MAIN_REF) -> bool:
    """harmonic-forge#1077: is ``cur_head`` the change ``recorded`` (a
    ``change_identity``) identifies?

    (a) ``cur_head`` is the recorded head; else (b) replaying the recorded
    commit onto ``cur_base`` -- merge-base(main, cur_head), never main's tip,
    so an unrebased PR still matches when main moves -- is clean and gives
    exactly ``cur_head``'s tree, the JSON version exemption aside.

    ``repo_dir`` may be a zero-argument callable returning the directory (or
    None), so the merge hook fetches its cache clone only when (a) fails.
    Every error returns False: the preflight and the merge hook must agree,
    and an error must never read as acceptance."""
    try:
        if not isinstance(recorded, dict) or not cur_head:
            return False
        if cur_head == recorded.get("head_sha"):
            return True
        directory = repo_dir() if callable(repo_dir) else repo_dir
        if callable(repo_dir) and directory is None:
            return False
        rec_head, rec_base = recorded.get("head_sha"), recorded.get("merge_base_sha")
        if not rec_head or not rec_base:
            return False
        with isolated_git(directory):
            return _accepts_replay(rec_head, rec_base, cur_head, cur_base, directory, main_ref)
    except Exception:  # noqa: BLE001 -- fail closed, see the docstring
        return False


def _accepts_replay(rec_head: str, rec_base: str, cur_head: str, cur_base: str | None,
                    directory, main_ref: str) -> bool:
    """``accepts``' (b), inside the isolated git (harmonic-forge#1714).
    harmonic-forge#1714 AC1: the repo-local config is read against
    ``resolved_rebase``'s allowlist before any git command that could run a
    configured program (a merge driver, ``merge.default``), and a shallow or
    grafted ancestry is refused before any merge base (pv9-1, pv10-1)."""
    if _config_refusal(directory) or _ancestry_refusal(directory):
        return False
    try:
        base = cur_base or merge_base(directory, main_ref, cur_head)
        replay = run_git(directory, "merge-tree", "--write-tree", "--name-only", "--no-messages",
                         "-z", "--merge-base", rec_base, base, rec_head)
        if replay.returncode not in (0, 1):
            return False
        # -z: NUL-separated; field 1 is the tree, the rest exactly the conflicted paths.
        fields = [f for f in os.fsdecode(replay.stdout).split("\0") if f]
        if not fields:
            return False
        replay_tree, conflicted = fields[0], fields[1:]
        head_tree = _git_out(directory, "rev-parse", "--verify", f"{cur_head}^{{tree}}")
        if replay.returncode == 0:
            return replay_tree == head_tree or _equal_but_exempt(directory, replay_tree, head_tree)
        # harmonic-forge#1086: a conflict is accepted only when it is version-only,
        # and then only the conflicted paths are skipped in the tree comparison.
        import _exempt_conflict  # noqa: PLC0415 -- it imports this module
        if not _exempt_conflict.version_only_conflict(directory, conflicted, rec_base, rec_head,
                                                      base, cur_head):
            return False
        return _equal_but_exempt(directory, replay_tree, head_tree, skip=set(conflicted))
    except Exception:  # noqa: BLE001 -- fail closed, see the docstring
        return False


def entry_identity(entry: dict | None) -> dict | None:
    """The change identity a pass entry (or kill receipt) recorded, or None
    for a legacy one."""
    ident = (entry or {}).get("change_identity")
    return ident if isinstance(ident, dict) and ident.get("head_sha") else None


def accepts_entry(entry: dict | None, cur_head: str, repo_dir=None,
                  main_ref: str = MAIN_REF, sha_key: str = "sha") -> bool:
    """``accepts`` against a recorded pass. A legacy entry (no identity) is
    accepted only at its exact recorded SHA (harmonic-forge#1077 AC6)."""
    try:
        if not entry or not cur_head:
            return False
        ident = entry_identity(entry)
        if ident is None:
            return bool(entry.get(sha_key)) and entry.get(sha_key) == cur_head
        return accepts(ident, cur_head, None, repo_dir, main_ref)
    except Exception:  # noqa: BLE001
        return False


#: harmonic-forge#1662: a declared path's blob modes on either side of the
#: resolution. A gitlink, symlink or mode change is refused.
_RESOLVED_MODES = {"100644", "100755"}
#: One `git range-diff -s` line that pairs two commits (`=` or `!`). `<`/`>`
#: (a dropped or added commit) never match.
_RANGE_PAIR = re.compile(r"^\s*\d+:\s+([0-9a-f]+) ([=!]) \s*\d+:\s+([0-9a-f]+) ")


def _resolved_modes_ok(meta: str) -> bool:
    """A diff-tree raw record for a declared path: both sides a regular blob of
    the same mode, or a plain add/delete of one."""
    old_mode, new_mode, _old, _new, status = meta.lstrip(":").split()
    if status == "M":
        return old_mode == new_mode and old_mode in _RESOLVED_MODES
    if status == "A":
        return old_mode == "000000" and new_mode in _RESOLVED_MODES
    if status == "D":
        return new_mode == "000000" and old_mode in _RESOLVED_MODES
    return False


#: harmonic-forge#1662 sticky-wicket PATCH: the only merge-ort message types whose
#: conflicts git writes as conflict markers. An add/add text conflict reports
#: `CONFLICT (contents)` (git 2.56, probed), so its allowance is the {2,3}
#: stage set below, not a type. A symlink conflict also reports
#: `CONFLICT (contents)` and is refused by its 120000 mode. Any other type
#: (modify/delete, rename/delete, file/directory, binary, submodule, ...) leaves
#: an unmarked side in the replay tree, so a resolution diff against it would
#: hide a decision. Fail closed.
_MARKER_CONFLICT_TYPES = {"CONFLICT (contents)"}
#: harmonic-forge#1662 D58 (narrowed to F1529's shape): the one merge-ort
#: informational message allowed beside `CONFLICT (contents)`. git prints
#: `Auto-merging <path>` before every content merge, conflicted or clean. Every
#: other message, a directory-rename or submodule notice included, refuses: a
#: notice records a merge decision the replay may make differently from the
#: hand rebase (its merge.directoryRenames, for one, is not pinned).
_ALLOWED_NOTICE_TYPES = {"Auto-merging"}


#: harmonic-forge#1662 D82: the only repo-local (and worktree) config keys
#: ``resolved_rebase`` accepts, lowercased as `git config --list` prints
#: section and variable. A fresh `git clone` writes exactly the core.* four,
#: remote.origin.url/fetch and branch.main.remote/merge; `git worktree add`
#: writes none (probed on git 2.56.1). core.ignorecase stays allowed (a clone
#: on a case-insensitive filesystem writes it true) but is pinned false in
#: ``_PINNED_CONFIG`` (D88), so its value never reaches attribute matching.
_ALLOWED_CONFIG = frozenset({
    "core.repositoryformatversion", "core.filemode", "core.bare", "core.logallrefupdates",
    "core.ignorecase", "core.precomposeunicode", "core.symlinks",
    "extensions.worktreeconfig", "extensions.objectformat", "user.name", "user.email",
    # The lane checkouts' shared config (probed on harmonic-forge and HRSE2):
    # neither runs or reshapes anything on this path. Hooks never fire for the
    # plumbing commands resolved_rebase runs, and core.hooksPath is pinned to
    # /dev/null anyway; push.* only affects `git push`.
    "core.hookspath", "push.autosetupremote",
    # harmonic-forge#1714 (operator D134): the LeasePAL, cymagraph-infra and
    # kenekted checkouts each set a repo-local credential helper (probed). A
    # helper runs only on network access, and nothing on this path reaches the
    # network: a lazy fetch needs a promisor remote or extensions.partialClone,
    # both refused here (remote.* admits only url, fetch and pushurl).
    "credential.helper", "credential.username", "credential.usehttppath",
    # harmonic-forge#1714 (operator D135, AC2 amended): pull.rebase only
    # shapes `git pull`, never a plumbing command on this path.
    # rerere.enabled: probed (git 2.56) -- a conflicting `merge-tree
    # --write-tree` replay prints the same bytes with it on and writes no
    # rr-cache; only porcelain merges record or replay resolutions.
    "pull.rebase", "rerere.enabled",
})
#: (section, variables) allowed under any subsection name. branch.<name>.* also
#: admits an editor's vscode-merge-base: a branch's metadata never reaches
#: merge-tree, diff, range-diff, check-attr or cat-file output.
#: harmonic-forge#1714 (operator D135): remote.<name>.gh-resolved is what
#: `gh repo set-default` writes; only the gh CLI reads it.
_ALLOWED_SUBSECTION_CONFIG = {"remote": {"url", "fetch", "pushurl", "gh-resolved"},
                              "branch": {"remote", "merge", "rebase", "vscode-merge-base"},
                              "credential": {"helper", "username", "usehttppath"}}


def _config_allowed(key: str) -> bool:
    """A key is `section[.subsection].var`: section and var never hold a dot,
    the subsection may hold anything (dots, spaces) or be empty (D77), so the
    key is split at its first and last dot, never naively."""
    first, last = key.find("."), key.rfind(".")
    if first < 0:
        return False
    section, var = key[:first].lower(), key[last + 1:].lower()
    if first == last:
        return f"{section}.{var}" in _ALLOWED_CONFIG
    return var in _ALLOWED_SUBSECTION_CONFIG.get(section, ())


def _config_entries(repo_dir, scope: str) -> list[tuple[str, str | None]] | str:
    """`git config --list --<scope> -z` as (key, value or None), else a refusal."""
    listed = run_git(repo_dir, "config", "--list", f"--{scope}", "-z", text=False)
    if listed.returncode != 0:
        return f"git config --list --{scope} failed."
    entries = []
    for entry in listed.stdout.split(b"\0")[:-1] if listed.stdout else []:
        key, sep, value = os.fsdecode(entry).partition("\n")
        entries.append((key, value if sep else None))
    if listed.stdout and not listed.stdout.endswith(b"\0"):
        return "git config --list output did not parse."
    return entries


def _worktree_config_missing(repo_dir) -> bool:
    """harmonic-forge#1662 D93: True when the per-worktree config file
    (`git rev-parse --git-path config.worktree`) does not exist. A dangling
    symlink there exists, so its failed read still refuses."""
    path = _git_paths(repo_dir, "rev-parse", "--path-format=absolute", "--git-path",
                      "config.worktree").removesuffix("\n")
    return not os.path.lexists(path)


def _ancestry_refusal(repo_dir) -> str | None:
    """harmonic-forge#1662 D93: None when git reads the real parent links,
    else a refusal. A shallow boundary or an `info/grafts` file rewrites the
    ancestry git walks, so the merge base the replay starts from (and the
    range range-diff pairs) could differ from the real history's."""
    shallow = _git_out(repo_dir, "rev-parse", "--is-shallow-repository")
    if shallow != "false":
        return ("the repository is shallow (git rev-parse --is-shallow-repository: "
                f"{shallow}): its ancestry can change the merge base, so this needs a full "
                "clone or the operator's call (D93).")
    common = _git_paths(repo_dir, "rev-parse", "--path-format=absolute",
                        "--git-common-dir").removesuffix("\n")
    grafts = os.path.join(common, "info", "grafts")
    if os.path.lexists(grafts):
        return (f"the repository has {grafts}: grafted parents can change the merge base, "
                "so this needs the file removed or the operator's call (D93).")
    return None


def _config_refusal(repo_dir) -> str | None:
    """harmonic-forge#1662 D82 (replacing D78's block list): one read of the
    repo-local config, and of the worktree config when
    `extensions.worktreeConfig` is on, under the isolated environment every
    other git call in ``resolved_rebase`` uses, so system and global config
    are never read. Any key outside ``_ALLOWED_CONFIG`` refuses, merge
    drivers, `merge.default` (D58, D72), `diff.external` (D75), textconv
    (D76, D77), filters, `core.fsmonitor` and `log.showSignature` among them.
    Run before the first git command that could execute a program. Every
    refused key is named."""
    entries = _config_entries(repo_dir, "local")
    if isinstance(entries, str):
        return entries
    # D88: git reads the boolean itself (`00` is false to git); exit 1 is
    # unset, any other failure (a value git cannot read as a bool) refuses.
    worktree_config = run_git(repo_dir, "config", "--local", "--type=bool", "--get",
                              "extensions.worktreeConfig")
    if worktree_config.returncode not in (0, 1):
        return "git config could not read extensions.worktreeConfig as a boolean."
    if worktree_config.returncode == 0 and worktree_config.stdout.strip() != "false":
        worktree = _config_entries(repo_dir, "worktree")
        # D93: with the extension on and no per-worktree file, the listing
        # exits 128; that is an empty listing. Any other failure refuses.
        if isinstance(worktree, str) and _worktree_config_missing(repo_dir):
            worktree = []
        if isinstance(worktree, str):
            return worktree
        entries += worktree
    refused: list[str] = []
    for key, _value in entries:
        if not _config_allowed(key) and key not in refused:
            refused.append(key)
    if not refused:
        return None
    return (f"the repo configures {', '.join(refused)} (outside the resolved-rebase config "
            "allowlist, D82): git could run a configured program or reshape the replay, "
            "range-diff or resolution diff, so this needs the setting unset or the "
            "operator's call.")


def _attribute_refusal(repo_dir, paths) -> str | None:
    """None when no path in ``paths`` carries any git attribute, else a
    refusal naming them (harmonic-forge#1662 D58, widened by D82 from
    `merge` to every attribute: a `conflict-marker-size`, for one, reshapes
    the replay). Read with `git check-attr -a` under the isolated
    environment, so only the in-tree `.gitattributes` and `info/attributes`
    are consulted; `-a` prints only the attributes a path actually has.
    D88: the paths go on stdin, so a large changed set never meets an argv
    limit. D93: check-attr reads stdin paths relative to its working
    directory, so it runs from the worktree top, where the paths are rooted."""
    top = _git_paths(repo_dir, "rev-parse", "--show-toplevel").removesuffix("\n")
    raw = _git_paths(top, "check-attr", "-a", "-z", "--stdin",
                     stdin=b"".join(os.fsencode(p) + b"\0" for p in sorted(paths)))
    fields = raw.split("\0")[:-1] if raw else []
    if len(fields) % 3:
        return "git check-attr output did not parse."
    found: dict[str, list[str]] = {}
    for path, attr, value in zip(fields[0::3], fields[1::3], fields[2::3]):
        found.setdefault(path, []).append(f"{attr}={value}")
    if not found:
        return None
    path = sorted(found)[0]
    return (f"the replay path {path} carries git attributes "
            f"({', '.join(found[path])}): only attribute-free conflicts are accepted (D58, "
            "D82), so this needs a new pass or the operator's call.")


def _parse_merge_tree(out: bytes):
    """``git merge-tree --write-tree -z`` output (no --name-only, messages on):
    (tree, {path: [(stage, mode), ...]}, [(type, paths), ...]), else a refusal."""
    tokens = out.split(b"\0")
    if not tokens or not tokens[0]:
        return "git merge-tree printed no tree."
    tree, i, stages = os.fsdecode(tokens[0]), 1, {}
    while i < len(tokens) and tokens[i]:
        head, sep, raw_path = tokens[i].partition(b"\t")
        fields = head.split(b" ")
        if not sep or len(fields) != 3:
            return "git merge-tree conflict records did not parse."
        stages.setdefault(os.fsdecode(raw_path), []).append((int(fields[2]), fields[0].decode()))
        i += 1
    i += 1  # the empty separator before the informational messages
    messages = []
    while i < len(tokens) and tokens[i]:
        count = int(tokens[i])
        if i + count + 2 >= len(tokens):
            return "git merge-tree messages did not parse."
        paths = [os.fsdecode(p) for p in tokens[i + 1:i + 1 + count]]
        messages.append((tokens[i + 1 + count].decode(errors="replace"), paths))
        i += count + 3
    return tree, stages, messages


def resolved_rebase(entry: dict | None, base: str, head: str, declared, repo_dir=None,
                    main_ref: str = MAIN_REF) -> dict | str:
    """``_resolved_rebase`` with every git call it makes, helpers included,
    run under ``_isolated_env`` with ``_PINNED_CONFIG`` (harmonic-forge#1662
    D78, D82), so the config ``_config_refusal`` reads is the only config
    every later command sees besides the pins. D88: the binary is the one
    ``_trusted_git`` resolves, once, and nothing inherited reaches it."""
    return _isolated(lambda: _resolved_rebase(entry, base, head, declared, repo_dir, main_ref),
                     "the resolved-rebase check", repo_dir)


def _isolated(call, what: str, repo_dir=None):
    """``call()`` inside ``isolated_git(repo_dir)`` (harmonic-forge#1714);
    a refusal string when the isolated git cannot be set up."""
    try:
        with isolated_git(repo_dir):
            return call()
    except GitIsolationError as error:
        return f"{what} could not run ({error})."


def ancestry_refusal(repo_dir=None) -> str | None:
    """harmonic-forge#1662 D102 (post-verdict survivor 1): the shallow and
    graft refusal, for ``--post-verdict`` to run before any comparison --
    the ancestry check, the ``accepts_entry`` replay and ``resolved_rebase``
    -- under the same isolated git. Fails closed: a git error refuses."""
    def check() -> str | None:
        try:
            return _ancestry_refusal(repo_dir)
        except Exception as error:  # noqa: BLE001 -- fail closed
            return f"the ancestry check could not run ({error})."
    return _isolated(check, "the ancestry check", repo_dir)


def _resolved_rebase(entry: dict | None, base: str, head: str, declared, repo_dir=None,
                     main_ref: str = MAIN_REF) -> dict | str:
    """harmonic-forge#1662: accept ``base`` as a hand-resolved rebase of the
    pass ``entry`` reviewed, when ``accepts_entry`` has refused it.

    Accepted only when replaying the reviewed commit onto ``base``'s own base
    conflicts on exactly the ``declared`` paths, ``base``'s tree differs from
    that replay only there (regular text blobs, no mode change), range-diff
    pairs every reviewed commit one-to-one with a rebased one, the rebased
    range has no merge, its base is on the real ``MAIN_REF`` whatever
    ``main_ref`` is, and ``base`` is an ancestor of ``head``. Returns the
    resolution record, else a refusal string. Fails closed on any git error.
    ``accepts``/``accepts_entry`` are untouched: the merge hook still refuses
    this base."""
    try:
        ident = entry_identity(entry)
        if ident is None:
            return ("--resolved-path needs a pass that recorded a change identity; this pass "
                    "predates harmonic-forge#1077.")
        rec_head, rec_base = ident.get("head_sha"), ident.get("merge_base_sha")
        if not rec_head or not rec_base:
            return "the pass's change identity has no head or merge base."
        paths = {str(p).removeprefix("./") for p in (declared or [])}
        if not paths or "" in paths:
            return "--resolved-path names no path."
        # D78/D82: one repo-local config read against the allowlist, before
        # any git command that could run a configured program; merge-tree is
        # the first (D72).
        config_refusal = _config_refusal(repo_dir)
        if config_refusal:
            return config_refusal
        # D93: before any merge base is computed.
        ancestry_refusal = _ancestry_refusal(repo_dir)
        if ancestry_refusal:
            return ancestry_refusal
        # D102 (post-verdict survivor 2): every later call runs from the
        # worktree top, so the pathspecs of the numstat, per-path and artifact
        # diffs are read against the root, never the caller's directory.
        repo_dir = _git_paths(repo_dir, "rev-parse", "--show-toplevel").removesuffix("\n")
        try:
            main_sha = _main_pin(repo_dir)
        except RuntimeError as error:
            return f"{error}; refusing to pin the replay base."
        new_base = merge_base(repo_dir, main_ref, base)
        # Pinned to the real main, whatever --main is (precedent: _carry_forward).
        if run_git(repo_dir, "merge-base", "--is-ancestor", new_base, main_sha).returncode != 0:
            return (f"the replay base {new_base[:12]} (merge-base of {main_ref} and --base) is "
                    f"not on {MAIN_REF}.")
        merges = run_git(repo_dir, "rev-list", "--merges", f"{new_base}..{base}")
        if merges.returncode != 0:
            return f"git rev-list --merges {new_base[:12]}..{base[:12]} failed."
        if merges.stdout.strip():
            return (f"the rebased range {new_base[:12]}..{base[:12]} contains a merge commit "
                    f"({merges.stdout.split()[0][:12]}).")
        if run_git(repo_dir, "merge-base", "--is-ancestor", base, head).returncode != 0:
            return f"--base {base[:12]} is not an ancestor of --head {head[:12]}."
        # D88: attributes are refused before merge-tree reads them. The
        # conflicted set is only known from merge-tree, so this covers every
        # path either side of the replay changes (any path merge-ort can merge,
        # a superset of the conflicted set) and the declared paths; the check
        # after merge-tree stays as the conflicted-set re-check.
        changed: set[str] = set()
        for side in (rec_head, new_base):
            names = _git_paths(repo_dir, "diff-tree", "-r", "-z", "--no-renames", "--name-only",
                               "--ignore-submodules=none", rec_base, side)
            changed.update(name for name in names.split("\0") if name)
        attribute_refusal = _attribute_refusal(repo_dir, changed | paths)
        if attribute_refusal:
            return attribute_refusal
        replay = run_git(repo_dir, "merge-tree", "--write-tree", "-z", "--merge-base", rec_base,
                         new_base, rec_head, text=False)
        # D72: any diagnostic (an invalid marker-size, a driver warning) means
        # the replay is not the plain marker-written baseline D58 accepts.
        # D75: any byte at all, whitespace included (post-verdict survivor 1).
        if replay.stderr:
            return ("git merge-tree printed a diagnostic during the replay ("
                    f"{replay.stderr.decode(errors='replace').strip()[:200]}): only a "
                    "diagnostic-free replay is accepted, so this needs a new pass or the "
                    "operator's call.")
        if replay.returncode == 0:
            return ("the replay of the pass head onto the rebased base is clean, so there is no "
                    "conflict to resolve: a different tree is an unconflicted hand edit.")
        if replay.returncode != 1:
            return f"git merge-tree failed (exit {replay.returncode})."
        parsed = _parse_merge_tree(replay.stdout)
        if isinstance(parsed, str):
            return parsed
        replay_tree, stages, messages = parsed
        conflicted = set(stages)
        for conflict_type, message_paths in messages:
            if conflict_type in _ALLOWED_NOTICE_TYPES:
                continue
            if conflict_type not in _MARKER_CONFLICT_TYPES:
                return (f"the replay has a {conflict_type} message on {sorted(message_paths)}; only "
                        "content conflicts on regular files are accepted (D58), so the replay "
                        "tree is not an unresolved baseline: this needs a new pass or the "
                        "operator's call.")
        for path, entries in sorted(stages.items()):
            stage_set = {stage for stage, _mode in entries}
            modes = {m for _s, m in entries}
            # D58: a three-way content conflict on one regular mode, nothing
            # else; an add/add ({2,3}) or any mode difference refuses.
            if stage_set != {1, 2, 3} or len(entries) != 3 or len(modes) != 1 \
                    or not modes <= _RESOLVED_MODES:
                return (f"the replay's conflict on {path} has stages {sorted(stage_set)} with modes "
                        f"{sorted(modes)}: only a three-way content conflict on one regular file "
                        "mode is accepted (D58).")
        attribute_refusal = _attribute_refusal(repo_dir, conflicted | paths)
        if attribute_refusal:
            return attribute_refusal
        if conflicted != paths:
            return (f"the declared --resolved-path set {sorted(paths)} is not the replay's "
                    f"conflicted set {sorted(conflicted)}.")
        # D72: --ignore-submodules=none, so a submodule configured as ignored
        # cannot hide an undeclared gitlink change.
        raw = _git_paths(repo_dir, "diff-tree", "-r", "-z", "--no-renames",
                         "--ignore-submodules=none", replay_tree, f"{base}^{{tree}}")
        records = [f for f in raw.split("\0") if f] if raw else []
        if len(records) % 2:
            return "git diff-tree output did not parse."
        for meta, path in zip(records[0::2], records[1::2]):
            if path not in paths:
                return (f"--base differs from the replay outside the declared paths: {path} "
                        "(an unconflicted hand edit).")
            if not _resolved_modes_ok(meta):
                return (f"the resolution of {path} is not a regular text file of unchanged mode "
                        "(a gitlink, symlink or mode change).")
        numstat = _git_paths(repo_dir, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", "--numstat", "-z",
                             "--no-renames", replay_tree, base, "--", *sorted(paths))
        for record in (f for f in numstat.split("\0") if f):
            if record.startswith("-\t"):
                return f"the resolution of {record.split(chr(9), 2)[-1]} is binary."
        # D72: a `diff` attribute can make git classify a binary file as text,
        # so the resolved blobs are also read for a NUL byte directly.
        for path in sorted(paths):
            blob = run_git(repo_dir, "cat-file", "blob", f"{base}:{path}", text=False)
            if blob.returncode != 0:
                return f"git cat-file of the resolution of {path} failed."
            if b"\0" in blob.stdout:
                return f"the resolution of {path} is binary (it contains a NUL byte)."
        # D76: the pairing compares git's own patches, never a filter's output.
        # range-diff's internal `git log -p` runs a configured textconv even
        # with --no-textconv (probed on git 2.56.1); _config_refusal has
        # already refused one (D78, D82).
        pairs = run_git(repo_dir, "range-diff", "--no-color", "--no-ext-diff", "--no-textconv", "-s", f"{rec_base}..{rec_head}",
                        f"{new_base}..{base}")
        if pairs.returncode != 0:
            return "git range-diff failed."
        summary = []
        for line in pairs.stdout.splitlines():
            matched = _RANGE_PAIR.match(line)
            if not matched:
                return f"range-diff does not pair every commit one-to-one: {line.strip()!r}."
            summary.append(" ".join(matched.groups()))
        expected = int(_git_out(repo_dir, "rev-list", "--count", f"{rec_base}..{rec_head}"))
        if len(summary) != expected:
            return (f"range-diff paired {len(summary)} commit(s); the reviewed range has "
                    f"{expected}.")
        # D58: every declared path is resolved, not just one; an aggregate
        # non-empty diff would accept a path still carrying the replay's markers.
        for path in sorted(paths):
            one = run_git(repo_dir, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", "--quiet", replay_tree, base,
                          "--", path)
            if one.returncode == 0:
                return (f"the resolution of {path} is identical to the unresolved replay "
                        "(its conflict markers were kept).")
            if one.returncode != 1:
                return f"git diff --quiet of {path} failed."
        # D75/D76: git's own diff of the resolved bytes: never a configured external
        # helper (D75 survivor 2) nor a textconv filter (D76).
        # D88: --full-index, so the hashed bytes carry full blob ids that never
        # depend on the object store (core.abbrev is pinned to `no` as well).
        diff = run_git(repo_dir, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv",
                       "--full-index", replay_tree, base, "--", *sorted(paths), text=False)
        if diff.returncode != 0:
            return "git diff of the resolution failed."
        if not diff.stdout:
            return "the resolution is identical to the unresolved replay."
        return {"pass_sha": (entry or {}).get("sha"), "replay_base": new_base,
                "replay_tree": replay_tree, "paths": sorted(paths),
                "resolution_diff_sha256": hashlib.sha256(diff.stdout).hexdigest(),
                "range_diff": summary}
    except Exception as error:  # noqa: BLE001 -- fail closed, see the docstring
        return f"the resolved-rebase check could not run ({error})."


def legacy_message(entry: dict | None, cur_head: str) -> str | None:
    """AC6's re-review message when ``entry`` is a legacy pass that does not
    name ``cur_head`` exactly, else None."""
    if not entry or entry_identity(entry) is not None or entry.get("sha") == cur_head:
        return None
    return LEGACY_RECEIPT.format(reviewed=str(entry.get("sha"))[:12])


def history(receipt: dict | None) -> list[dict]:
    """The completed passes on record, oldest first. A legacy complete receipt
    written before #834 carries no history and counts as one pass."""
    if not receipt:
        return []
    carried = receipt.get("pass_history")
    if isinstance(carried, list):
        return [entry for entry in carried if isinstance(entry, dict)]
    if receipt.get("status") == "complete":
        return [{"sha": receipt.get("reviewed_sha"),
                 "surviving": int(receipt.get("surviving_findings") or 0)}]
    return []


def current(passes: list[dict]) -> list[dict]:
    """The passes of the latest reforge epoch -- the ones the cap counts."""
    if not passes:
        return []
    epoch = max(int(p.get("epoch") or 0) for p in passes)
    return [p for p in passes if int(p.get("epoch") or 0) == epoch]


def reviewed(receipt: dict | None) -> dict | None:
    """The last completed pass of the current epoch, whatever the receipt's
    own status: an abandoned ``--plan`` for the next pass must not un-review
    the diff the last pass covered (harmonic-forge#834 preclose)."""
    passes = current(history(receipt))
    return passes[-1] if passes else None


def accepting_entry(receipt: dict | None) -> dict | None:
    """harmonic-forge#1756: the record the merge gate accepts a head through.
    The receipt's ``rebase_verdict`` when it carries a change identity and is
    bound (``pass_sha``) to the current epoch's last completed pass, else that
    pass (``reviewed``). A new pass makes a rebase verdict stale on its own.
    Every error returns the last pass."""
    last = reviewed(receipt)
    try:
        verdict = (receipt or {}).get("rebase_verdict")
        if (isinstance(verdict, dict) and entry_identity(verdict) is not None and last
                and verdict.get("pass_sha") and verdict.get("pass_sha") == last.get("sha")):
            return verdict
    except Exception:  # noqa: BLE001 -- fail to the last pass, never to acceptance
        pass
    return last


def rebase_reviewed_entry(receipt: dict | None) -> dict | None:
    """harmonic-forge#1756: the record ``--rebase-verdict`` replays from: the
    last gate-accepted record only (operator D28: never a bare post-verdict
    head, which the operator has not forced)."""
    return accepting_entry(receipt)


def cap_message(passes: list[dict]) -> str:
    """AC2/AC4's case split, read from the last two completed passes."""
    last_two = passes[-MAX_PASSES:]
    if len(last_two) == MAX_PASSES and all(int(p.get("surviving") or 0) > 0 for p in last_two):
        return STICKY_WICKET
    return OPERATOR


def covered(passes: list[dict], sha: str, repo_dir=None, main_ref: str = MAIN_REF) -> bool:
    """True when the last completed pass already reviewed this change: the
    same head, or a clean replay of it (a rebase) -- harmonic-forge#1077."""
    if not passes:
        return False
    return accepts_entry(passes[-1], sha, repo_dir, main_ref)


def reforge_capped(receipt: dict | None) -> bool:
    """harmonic-forge#1330: True once the highest recorded epoch has reached
    MAX_REFORGE_EPOCHS, so another --reforge would start one past the cap."""
    return max((int(p.get("epoch") or 0) for p in history(receipt)),
               default=0) >= MAX_REFORGE_EPOCHS


def refusal(receipt: dict | None, sha: str, repo_dir=None, main_ref: str = MAIN_REF,
            reforge: bool = False, force: bool = False, *, repo: str,
            issue: int | str) -> str | None:
    """Why a new pass must not run, or None when it may. ``repo``/``issue``
    are required: the cluster route it may return is a runnable command."""
    passes = current(history(receipt))
    if reforge and not force:
        return ("--reforge is the operator's instruction, never Lane 1's own: it runs only "
                "with --force, after sticky-wicket's reforge verdict.")
    if reforge and reforge_capped(receipt):
        return REFORGE_CAP
    cluster = cluster_message(receipt, repo, issue)
    if force and not reforge:
        if (cluster
                and (receipt or {}).get("mechanism_cluster", {}).get("verdict") == "REFORGE"):
            return cluster
        return None
    if covered(passes, sha, repo_dir, main_ref):
        if reforge:
            return "--reforge needs a changed diff; a completed pass already reviewed this one."
        return ("A completed pass already covers this change (same head, or a clean replay "
                "of it: a rebase is not a pass). Nothing new to review. If a finding is disputed, "
                "escalate to the operator rather than re-running.")
    if force:
        return None
    return route_text(receipt, repo, issue)


def route_text(receipt: dict | None, repo: str, issue: int | str) -> str | None:
    """harmonic-forge#1330 sticky-wicket PATCH: the one route a session is
    sent down instead of another pass, or None. Pure. A cluster route wins;
    otherwise, at the pass cap, the cap text -- with the sticky-wicket case
    swapped for STICKY_WICKET_AT_CAP once the reforge cap is reached.
    ``cap_message`` itself is left alone: three callers compare it to
    STICKY_WICKET."""
    cluster = cluster_message(receipt, repo, issue)
    if cluster:
        return cluster
    passes = current(history(receipt))
    if len(passes) < MAX_PASSES:
        return None
    capped = cap_message(passes)
    if capped == STICKY_WICKET and reforge_capped(receipt):
        return STICKY_WICKET_AT_CAP
    return capped


def _wellformed_repro(repro: object) -> bool:
    """{command, reproduced, exit_status, ran_at_sha}, all four present
    (harmonic-forge#1767 pass 1: two of them were never checked)."""
    return (isinstance(repro, dict) and isinstance(repro.get("reproduced"), bool)
            and isinstance(repro.get("exit_status"), int)
            and not isinstance(repro.get("exit_status"), bool)
            and isinstance(repro.get("command"), str) and bool(repro["command"].strip())
            and isinstance(repro.get("ran_at_sha"), str) and bool(repro["ran_at_sha"].strip()))


def repro_unavailable(finding: dict) -> bool:
    """harmonic-forge#1767: the finding states why it carries no repro."""
    reason = finding.get("repro_unavailable")
    return isinstance(reason, str) and bool(reason.strip())


def reverify_status(reverify: list | None, head: str) -> dict[str, str]:
    """harmonic-forge#1767: per anchor, what `--reverify` says at `head`:
    'passed' (a command exiting 0), 'failed' (a command exiting non-zero) or
    'unavailable' (a stated reason). An entry for another head, or of neither
    shape, says nothing. A later entry for the same anchor wins only over an
    earlier one of lower standing (passed > failed > unavailable). The one
    matcher both the --complete refusal and the shadow use."""
    rank = {"unavailable": 0, "failed": 1, "passed": 2}
    status: dict[str, str] = {}
    for entry in reverify or []:
        if not isinstance(entry, dict) or entry.get("head") != head:
            continue
        anchor = entry.get("anchor")
        if not isinstance(anchor, str):
            continue
        code = entry.get("exit_status")
        if (isinstance(entry.get("command"), str) and entry["command"].strip()
                and isinstance(code, int) and not isinstance(code, bool)):
            got = "passed" if code == 0 else "failed"
        elif isinstance(entry.get("unavailable"), str) and entry["unavailable"].strip():
            got = "unavailable"
        else:
            continue
        if rank[got] >= rank.get(status.get(anchor, ""), -1):
            status[anchor] = got
    return status


def _classify(finding: dict, model: set[str] | None) -> tuple[str, str]:
    """(class, why) for one surviving finding: blocking, non-blocking or unknown.
    `reproduced` decides; `exit_status` is recorded and never interpreted (a
    test that expects failure exits 0 when it reproduces)."""
    repro, threat = finding.get("repro"), finding.get("threat")
    if threat is not None and threat not in THREAT_MODELS["hostile-author"]:
        return "unknown", f"unknown-threat-tag:{threat}"
    if model is not None and threat is not None and threat not in model:
        return "non-blocking", "threat-outside-model"
    if not _wellformed_repro(repro):
        if repro_unavailable(finding):
            return "unknown", "repro-unavailable"
        return "unknown", "no-repro" if repro is None else "malformed-repro"
    if not repro["reproduced"]:
        return "non-blocking", "not-reproduced"
    if threat is None:
        return "unknown", "no-threat-tag"
    if model is None:
        return "unknown", "no-threat-model"
    return "blocking", "reproduced-within-model"


def stop_rule_shadow(findings: list, threat_model: str | None, prior_blocking: list[str],
                     reverify: list | None, head: str) -> dict:
    """harmonic-forge#1189 AC1: what "zero blocking findings" would decide for
    the newest pass. Pure. ACCEPT only when every surviving finding is
    non-blocking, a threat model is declared, and every prior blocking finding
    has a passing re-verification on this head; CONTINUE when any finding is
    blocking; UNKNOWN otherwise. Missing or malformed input never ACCEPTs."""
    model = THREAT_MODELS.get(threat_model) if threat_model else None
    reasons = []
    for finding in findings:
        cls, why = _classify(finding, model)
        reasons.append({"anchor": finding.get("anchor"), "class": cls, "why": why})
    status = reverify_status(reverify, head)
    for anchor in prior_blocking:
        got = status.get(anchor)
        if got == "passed":
            reasons.append({"anchor": anchor, "class": "reverified", "why": "passing-reverify"})
        elif got == "unavailable":
            reasons.append({"anchor": anchor, "class": "unknown", "why": "reverify-unavailable"})
        else:
            reasons.append({"anchor": anchor, "class": "unknown", "why": "no-passing-reverify"})
    if threat_model is not None and model is None:
        reasons.append({"anchor": None, "class": "unknown", "why": f"unknown-threat-model:{threat_model}"})
    if threat_model is None:
        reasons.append({"anchor": None, "class": "unknown", "why": "no-threat-model"})
    classes = {r["class"] for r in reasons}
    decision = ("CONTINUE" if "blocking" in classes
                else "UNKNOWN" if "unknown" in classes else "ACCEPT")
    return {"decision": decision, "reasons": reasons, "threat_model": threat_model,
            "threat_model_source": "flag" if threat_model is not None else None,
            "rule_version": SHADOW_RULE_VERSION}


def shadow_error(why: str, threat_model: str | None = None, anchors: list | None = None) -> dict:
    """An UNKNOWN shadow for an input or code failure; the pass still records (AC3).
    ``anchors`` (the pass's survivors and owed anchors) are each kept as an
    unknown reason, so ``prior_blocking`` still owes them (harmonic-forge#1767)."""
    named = list(dict.fromkeys(a for a in (anchors or []) if a))
    reasons = ([{"anchor": a, "class": "unknown", "why": why} for a in named]
               or [{"anchor": None, "class": "unknown", "why": why}])
    return {"decision": "UNKNOWN", "reasons": reasons,
            "threat_model": threat_model,
            "threat_model_source": "flag" if threat_model is not None else None,
            "rule_version": SHADOW_RULE_VERSION}


def hostile_block(survivors: list, threat_model: str | None) -> list[str]:
    """harmonic-forge#1330 ruling 1: on a pass declared ``hostile-author``, the
    anchors of every survivor not tagged exactly ``good-faith`` -- a
    ``hostile-author`` tag, an unrecognized tag and a missing tag all block,
    so omitting the tag never clears it. A ``good-faith`` pass blocks nothing.
    Pure; ``survivors`` is already filtered (dismissed findings are out)."""
    if threat_model != "hostile-author":
        return []
    return [str(finding.get("anchor")) for finding in survivors
            if isinstance(finding, dict) and finding.get("threat") != "good-faith"]


def close_refusal(receipt: dict | None) -> str | None:
    """harmonic-forge#1330: why the merge gate refuses the head the last
    completed pass of the current epoch covers, or None. Only that pass is
    read, so a later pass that no longer carries the block clears it. An entry
    without ``hostile_blocking`` is a legacy pass and never blocks."""
    last = reviewed(receipt)
    blocking = (last or {}).get("hostile_blocking")
    if not isinstance(blocking, list) or not blocking:
        return None
    return (f"Blocked: the last preclose pass was declared hostile-author and left "
            f"{len(blocking)} surviving finding(s) not tagged good-faith: "
            f"{', '.join(str(a) for a in blocking)}. The merge gate refuses this head until a "
            "later pass no longer carries them: fix them on a new head, or the operator's plain "
            "FORCE line re-records this head with each finding dismissed and its reason posted "
            "verbatim (harmonic-forge#1330).")


def prior_blocking(receipt: dict | None, reforge: bool = False) -> list[str]:
    """Every anchor any record of this epoch classed blocking or unknown, on a
    pass or on the post-verdict check. Never cleared from history: a clear is
    valid only for the head it ran on, and an anchor does not identify a
    finding, so each decision re-verifies them all through its own --reverify
    (sticky-wicket PATCH, harmonic-forge#1189). Missing input is UNKNOWN."""
    passes = [] if reforge else current(history(receipt))
    records = [entry.get("stop_rule_shadow") for entry in passes]
    check = (receipt or {}).get("post_verdict_check")
    # A check whose pass is not in this epoch belongs to an earlier one
    # (harmonic-forge#1767 pass 1); one with no pass_sha predates #1346 and
    # is kept, which can only owe more.
    if not reforge and isinstance(check, dict) and (
            not check.get("pass_sha") or check["pass_sha"] in {p.get("sha") for p in passes}):
        records.append(check.get("stop_rule_shadow"))
    outstanding: dict[str, None] = {}
    for shadow in records:
        # A malformed stored shadow or reason is skipped, never raised on: the
        # refusal must not crash where main records (harmonic-forge#1767 pass 2).
        if not isinstance(shadow, dict) or not isinstance(shadow.get("reasons"), list):
            continue
        for reason in shadow["reasons"]:
            if not isinstance(reason, dict):
                continue
            if (isinstance(reason.get("anchor"), str) and reason["anchor"]
                    and reason.get("class") in ("blocking", "unknown")):
                outstanding[reason["anchor"]] = None
    return list(outstanding)


def record(receipt: dict | None, sha: str, identity: dict | None, surviving: int,
           mechanisms: list[str] | None = None, branch: str | None = None,
           reforge: bool = False, cost: dict | None = None, shadow: dict | None = None,
           hostile_blocking: list[str] | None = None) -> dict:
    """The receipt fields for a newly completed pass (AC1). ``cost`` is the
    pass's measured cost and counts (harmonic-forge#889), merged into its
    ``pass_history`` entry. ``hostile_blocking`` (harmonic-forge#1330) is
    always written on the new entry, empty when nothing blocks."""
    everything = history(receipt)
    passes = current(everything)
    epoch = max((int(p.get("epoch") or 0) for p in everything), default=0) + (1 if reforge else 0)
    prior_surviving = int(passes[-1].get("surviving") or 0) if passes and not reforge else None
    distinct = sorted(set(mechanisms or []))
    everything = everything + [{"sha": sha, "change_identity": identity, "surviving": int(surviving),
                                "mechanisms": distinct, "branch": branch, "epoch": epoch,
                                **(cost or {}),
                                **({"stop_rule_shadow": shadow} if shadow is not None else {}),
                                "hostile_blocking": list(hostile_blocking or [])}]
    extra = _post_verdict(receipt)
    existing = _mechanism_cluster(receipt, epoch)
    if existing:
        extra["mechanism_cluster"] = existing
    elif len(current(everything)) == 1:
        clustered = sorted({mechanism for mechanism in distinct
                            if (mechanisms or []).count(mechanism) >= 2})
        if clustered:
            extra["mechanism_cluster"] = {"pass_sha": sha, "mechanisms": clustered,
                                          "verdict": None, "comment_url": None,
                                          "epoch": epoch}
    return {"pass_history": everything, "pass_count": len(current(everything)),
            "surviving_findings": int(surviving), "prior_surviving_findings": prior_surviving,
            "reviewed_change_identity": identity, **extra}


def pass_cost_view(entry: dict) -> dict:
    """The one reading of a pass entry's cost (harmonic-forge#889 sticky-wicket
    PATCH). Every reader -- the stdout line, the telemetry event, the report --
    goes through here, so no reader re-invents the tri-state.

    `panel` is `measured` (both figures recorded), `unavailable` (the runtime
    reported no usage; `--cost-unavailable` recorded why) or `unknown` (a pass
    recorded before #889). `codex` is `ran`, `fallback` (the call ran and spent
    its time but returned no verdict), `not-run` or `unknown`. A figure is set
    only when its state says it was measured."""
    tokens, ms = entry.get("panel_tokens"), entry.get("panel_ms")
    if isinstance(tokens, int) and isinstance(ms, int):
        panel = "measured"
    elif entry.get("cost_unavailable"):
        panel = "unavailable"
    else:
        panel = "unknown"
    ran = entry.get("cross_family_ran")
    if ran is True:
        codex = "fallback" if entry.get("cross_family_fallback") else "ran"
    elif ran is False:
        codex = "not-run"
    else:
        codex = "unknown"
    return {"panel": panel,
            "tokens": tokens if panel == "measured" else None,
            "ms": ms if panel == "measured" else None,
            "unavailable": entry.get("cost_unavailable") if panel == "unavailable" else None,
            "codex": codex,
            # A call run on a not-triggered gate (harmonic-forge#1641): it ran
            # and spent its time, but the gate never triggered it.
            "unrequired": codex in ("ran", "fallback") and bool(entry.get("cross_family_unrequired")),
            "codex_ms": entry.get("cross_family_ms") if codex in ("ran", "fallback") else None}


def last_tier(receipt: dict | None) -> str | None:
    """The tier the newest recorded pass was sized at, carried on the pass
    entry itself, so a later re-plan without --tier cannot lose it."""
    for entry in reversed(history(receipt)):
        if entry.get("tier") and entry.get("tier") != "unset":
            return entry["tier"]
    return None


def carried(receipt: dict | None) -> dict:
    """The fields a non-completing write (``plan``) must preserve."""
    passes = history(receipt)
    fields = {"pass_history": passes, "pass_count": len(current(passes))} if passes else {}
    epoch = max((int(p.get("epoch") or 0) for p in passes), default=0)
    cluster = _mechanism_cluster(receipt, epoch)
    # harmonic-forge#1711 (pass-1 cluster PATCH): a planned receipt's plan time
    # survives every rewrite that keeps it planned (cluster and post verdicts),
    # or --complete would read it as a pre-#1711 receipt and skip the check.
    planned_at = (receipt or {}).get("planned_at")
    keep = (receipt or {}).get("status") == "planned" and isinstance(planned_at, str)
    # harmonic-forge#1756: a rebase verdict survives every non-completing
    # write; ``record`` (a new pass) drops it. So do the refused-at-head
    # records (operator D10), so a later verdict never erases a refusal.
    refusals = (receipt or {}).get("rebase_refusals")
    return {**fields, **_post_verdict(receipt), **_rebase_verdict(receipt),
            **({"rebase_refusals": refusals} if isinstance(refusals, list) and refusals else {}),
            **({"mechanism_cluster": cluster} if cluster else {}),
            **({"planned_at": planned_at} if keep else {})}


def _mechanism_cluster(receipt: dict | None, epoch: int) -> dict | None:
    cluster = (receipt or {}).get("mechanism_cluster")
    if isinstance(cluster, dict) and int(cluster.get("epoch") or 0) == epoch:
        return cluster
    return None


def cluster_message(receipt: dict | None, repo: str, issue: int | str) -> str | None:
    """Route an unresolved/current-epoch cluster, or enforce its REFORGE verdict."""
    passes = history(receipt)
    epoch = max((int(p.get("epoch") or 0) for p in passes), default=0)
    cluster = _mechanism_cluster(receipt, epoch)
    if not cluster:
        return None
    mechanisms = ", ".join(cluster.get("mechanisms") or [])
    verdict = cluster.get("verdict")
    if verdict == "PATCH":
        return None
    if verdict == "REFORGE":
        if reforge_capped(receipt):
            return REFORGE_CAP
        return (f"Sticky-wicket ruled REFORGE for the pass 1 mechanism cluster ({mechanisms}). "
                "Only the operator's --force --reforge starts the new epoch.")
    route = CLUSTER_ROUTE.format(mechanisms=mechanisms, repo=repo, issue=issue)
    if reforge_capped(receipt):
        route = route.replace(CLUSTER_ROUTE_REFORGE, CLUSTER_ROUTE_REFORGE_AT_CAP)
    return route


# harmonic-forge#838 AC5: after a sticky-wicket PATCH verdict, one cross-family
# refuter reads just the patch (pass-2 head...final head) before the operator's
# --force. It is recorded beside the passes, never in ``pass_history``, so it
# never counts toward the cap. Both receipt writers rebuild the payload from
# ``record``/``carried``, so a field neither carries would vanish on the next
# write -- which is why both carry it.
POST_VERDICT_REQUIRED = (
    "Two passes both left surviving findings (the sticky-wicket case). Before the "
    "operator's --force covers this head, one cross-family refuter must read the patch "
    "since pass 2: preclose_check.py --repo {repo} --issue {issue} --post-verdict "
    "--base <pass-2 head> --envelope <path> --findings <file> "
    "--own-model <your session's model>. It never counts as a pass "
    "(harmonic-forge#838). Add --cross-family-ms only for a legacy envelope with no "
    "duration_ms (harmonic-forge#1422)."
)

#: Every printed hint that is a runnable preclose_check.py command. Each is
#: formatted with the real repo and issue before printing, and
#: test_preclose_check asserts every member parses exactly as printed and
#: that no other module-level string here carries such a command
#: (harmonic-forge#852 preclose, the class of the #848 follow-up).
COMMAND_HINTS = (CLUSTER_ROUTE, POST_VERDICT_REQUIRED)


def _post_verdict(receipt: dict | None) -> dict:
    check = (receipt or {}).get("post_verdict_check")
    return {"post_verdict_check": check} if isinstance(check, dict) else {}


def _rebase_verdict(receipt: dict | None) -> dict:
    verdict = (receipt or {}).get("rebase_verdict")
    return {"rebase_verdict": verdict} if isinstance(verdict, dict) else {}


def recorded_hostile(receipt: dict | None) -> bool:
    """harmonic-forge#1756 (operator D29): True when any recorded pass, in any
    epoch, was declared ``hostile-author`` (its stop-rule shadow's threat
    model), so a later ``good-faith`` flag never downgrades the issue."""
    return any(isinstance(entry.get("stop_rule_shadow"), dict)
               and entry["stop_rule_shadow"].get("threat_model") == "hostile-author"
               for entry in history(receipt))


def rebase_verdict_calls(receipt: dict | None) -> tuple[set[str], set[str]]:
    """harmonic-forge#1756 pitch N4: the cross-family call ids (superseded ones
    included) and envelope digests the receipt's rebase verdict recorded, so
    every mode refuses that envelope as already recorded."""
    verdict = (receipt or {}).get("rebase_verdict")
    if not isinstance(verdict, dict):
        return set(), set()
    superseded = verdict.get("superseded_call_ids")
    calls = [verdict.get("call_id"), *(superseded if isinstance(superseded, list) else [])]
    digests = [verdict.get("envelope_sha256")]
    return ({c for c in calls if isinstance(c, str) and c},
            {d for d in digests if isinstance(d, str) and d})


def post_verdict_refusal(receipt: dict | None, sha: str, repo: str, issue: int,
                         main_ref: str = MAIN_REF) -> str | None:
    """Why a forced receipt at ``sha`` must not be written yet, or None.
    Only the sticky-wicket case needs the check; the operator case (not both
    passes with survivors) is unchanged. A head the latest pass already
    accepts has no patch for a post-verdict check to read (harmonic-forge#1294)."""
    passes = current(history(receipt))
    if len(passes) < MAX_PASSES or cap_message(passes) != STICKY_WICKET:
        return None
    if accepts_entry(passes[-1], sha, None, main_ref):
        return None
    check = _post_verdict(receipt).get("post_verdict_check") or {}
    if check.get("head_sha") == sha:
        return None
    # The hint is a runnable command, so it names this repo and issue
    # (harmonic-forge#848 follow-up, folded into #852).
    return POST_VERDICT_REQUIRED.format(repo=repo, issue=issue)


def _check_names_pass(check: dict, last: dict) -> bool:
    """True when a post-verdict check was taken against this pass
    (harmonic-forge#1346): its base is the pass SHA, or the writer recorded
    this pass as `pass_sha` after its `accepts_entry` gate proved the base a
    rebased twin of it. No git runs here, so the answer never depends on the
    process cwd. A legacy check (no `pass_sha`) whose base is a rebased twin
    does not count: it fails closed to the pass head, and re-recording the
    check with this writer adds `pass_sha`."""
    sha = last.get("sha")
    return bool(sha) and sha in (check.get("base_sha"), check.get("pass_sha"))


def reviewed_fields_well_formed(receipt: dict) -> bool:
    """The reviewed-head fields have the shapes the writer gives them; any other
    shape is a corrupt receipt (harmonic-forge#1422 reforge pass 1)."""
    history = receipt.get("pass_history", [])
    check = receipt.get("post_verdict_check")
    head_types = (str, type(None))
    return (isinstance(history, list)
            and all(isinstance(entry, dict) and isinstance(entry.get("sha"), head_types)
                    for entry in history)
            and (check is None or (isinstance(check, dict)
                                   and isinstance(check.get("head_sha"), head_types)))
            and isinstance(receipt.get("reviewed_sha", ""), head_types))


def reviewed_heads_of(receipt: dict | None) -> set[str]:
    """Every head one receipt records as reviewed: each pass head and the
    post-verdict check's head (harmonic-forge#1422). The one reader of those
    fields, per the one-reader invariant."""
    if not isinstance(receipt, dict):
        return set()
    heads = {entry.get("sha") for entry in receipt.get("pass_history") or []
             if isinstance(entry, dict)}
    if receipt.get("status") != "planned":
        # A pre-#834 receipt's one pass; a plan writes its TARGET here, which
        # was never reviewed (harmonic-forge#1422 reforge pass 1).
        heads.add(receipt.get("reviewed_sha"))
    check = receipt.get("post_verdict_check")
    if isinstance(check, dict):
        heads.add(check.get("head_sha"))
    verdict = receipt.get("rebase_verdict")
    if isinstance(verdict, dict):  # harmonic-forge#1756: the hand-resolved head it records
        heads.add(verdict.get("sha"))
    return {head for head in heads if isinstance(head, str) and head}


def force_head(receipt: dict | None) -> str | None:
    """The head an operator --force covers (harmonic-forge#1169): the latest
    post-verdict check's head when one exists (the PATCH path, where --force is
    what covers the final head), else the latest pass's head, else the
    reviewed head. None for no receipt."""
    if not receipt:
        return None
    check = receipt.get("post_verdict_check")
    latest = current(history(receipt))
    # Only a check on the current epoch's latest pass counts: one carried
    # across a reforge names an old head (F1169 preclose pass 2).
    if (isinstance(check, dict) and check.get("head_sha") and latest
            and _check_names_pass(check, latest[-1])):
        return str(check["head_sha"])
    passes = history(receipt)
    if passes and passes[-1].get("sha"):
        return str(passes[-1]["sha"])
    return reviewed_head(receipt)


def reviewed_head(receipt: dict | None) -> str | None:
    """The head the receipt currently vouches for. The post-verdict write keeps
    it unchanged, so recording the check never lets the merge hook accept the
    final head on its own: the operator's --force still has to."""
    return (receipt or {}).get("reviewed_sha")


def reviewed_identity(receipt: dict | None) -> dict | None:
    """The change identity of the head the receipt vouches for, or None for a
    legacy receipt (harmonic-forge#1077; replaces ``reviewed_patch_id``)."""
    ident = (receipt or {}).get("reviewed_change_identity")
    return ident if isinstance(ident, dict) and ident.get("head_sha") else None


def post_verdict_fields(receipt: dict | None, base_sha: str, head_sha: str,
                        current_patch_id: str | None, provenance: str, surviving: int,
                        cross_family_ms: int | None = None, shadow: dict | None = None,
                        pass_sha: str | None = None, call_id: str | None = None,
                        resolved: dict | None = None) -> dict:
    """The receipt with the check added and every pass left exactly as it was.
    The check is one cross-family refuter, so its only cost figure is that
    call's wall-clock (harmonic-forge#889); Codex reports no tokens."""
    check = {"base_sha": base_sha, "head_sha": head_sha, "patch_id": current_patch_id,
             "provenance": provenance, "surviving": int(surviving)}
    if pass_sha:  # harmonic-forge#1346: the pass this check's base was accepted against
        check["pass_sha"] = pass_sha
    if call_id:  # harmonic-forge#1699 AC4: the cross-family call this check recorded
        check["call_id"] = call_id
    # harmonic-forge#1699 pass 1: a later check replaces this one, so every
    # earlier check's call id is kept here, or a superseded call's envelope
    # would no longer read as reused.
    earlier = (receipt or {}).get("post_verdict_check")
    superseded: list[str] = []
    if isinstance(earlier, dict):
        for call in [*(earlier.get("superseded_call_ids") or []), earlier.get("call_id")]:
            if isinstance(call, str) and call and call != call_id and call not in superseded:
                superseded.append(call)
    if superseded:
        check["superseded_call_ids"] = superseded
    if cross_family_ms is not None:
        check.update({"cross_family_ms": int(cross_family_ms),
                      "cross_family_tokens": "unavailable"})
    if shadow is not None:  # harmonic-forge#1189 AC2
        check["stop_rule_shadow"] = shadow
    if resolved is not None:  # harmonic-forge#1662: the hand-resolved rebase it was taken across
        check["resolved_rebase"] = resolved
    return {**carried(receipt), "post_verdict_check": check}


def rebase_verdict_fields(receipt: dict | None, *, pass_sha: str, from_entry: dict,
                          identity: dict, resolved: dict, provenance: str, call_id: str,
                          cross_family_ms: int | None = None,
                          grant_comment_url: str | None = None,
                          envelope_sha256: str | None = None) -> dict:
    """harmonic-forge#1756: the receipt with a ``rebase_verdict`` recorded and
    every pass left exactly as it was. ``identity`` is the hand-resolved
    head's own change identity (pitch N5); the reviewed record's acceptance
    carries to it, never its identity. ``pass_sha`` binds the verdict to the
    current epoch's last pass, so ``record`` (a new pass) makes it stale.
    An earlier verdict's call ids are kept as ``superseded_call_ids``, so its
    envelope still reads as recorded (pitch N4)."""
    earlier = (receipt or {}).get("rebase_verdict")
    superseded: list[str] = []
    if isinstance(earlier, dict):
        listed = earlier.get("superseded_call_ids")
        for call in [*(listed if isinstance(listed, list) else []), earlier.get("call_id")]:
            if isinstance(call, str) and call and call != call_id and call not in superseded:
                superseded.append(call)
    verdict = {"sha": identity["head_sha"], "change_identity": identity, "pass_sha": pass_sha,
               "from_sha": from_entry.get("sha"),
               "from_change_identity": from_entry.get("change_identity"),
               "resolved_rebase": resolved, "provenance": provenance, "call_id": call_id,
               "superseded_call_ids": superseded,
               "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "grant": grant_comment_url or None}
    if envelope_sha256:
        verdict["envelope_sha256"] = envelope_sha256
    if cross_family_ms is not None:
        verdict.update({"cross_family_ms": int(cross_family_ms),
                        "cross_family_tokens": "unavailable"})
    return {**carried(receipt), "rebase_verdict": verdict, "reviewed_change_identity": identity}


def resolution_diff(resolved: dict, head: str, repo_dir=None) -> bytes | str:
    """harmonic-forge#1756 (operator D30): the resolution diff's bytes for a
    ``resolved_rebase`` record, rebuilt with the same isolated git and the same
    argv ``_resolved_rebase`` hashed, from the worktree top. A refusal string
    unless the bytes hash to the recorded ``resolution_diff_sha256``."""
    def build() -> bytes | str:
        try:
            top = _git_paths(repo_dir, "rev-parse", "--show-toplevel").removesuffix("\n")
            diff = run_git(top, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv",
                           "--full-index", resolved["replay_tree"], head, "--",
                           *sorted(resolved["paths"]), text=False)
            if diff.returncode != 0 or not diff.stdout:
                return "git diff of the resolution failed."
            if hashlib.sha256(diff.stdout).hexdigest() != resolved["resolution_diff_sha256"]:
                return "the rebuilt resolution diff does not hash to the recorded one."
            return diff.stdout
        except Exception as error:  # noqa: BLE001 -- fail closed
            return f"the resolution diff could not be rebuilt ({error})."
    return _isolated(build, "the resolution diff", repo_dir)
