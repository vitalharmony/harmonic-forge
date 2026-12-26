#!/usr/bin/env python3
"""
harmonic-forge bootstrapper.

Wires a project's .claude/rules/, .claude/agents/, and .claude/skills/ into
this platform repo's universal sources via symlinks, so every project always
reads the current platform content rather than a stale copy. The exception is a
rule with `paths:` frontmatter, which is written as a copy: Claude Code does not
load a linked one whose target is outside the project (harmonic-forge#2199). A
sync refreshes the copy, and `--verify` fails on a stale one.

Usage:
    python3 ~/harmonic-forge/sync_rules.py --project /path/to/project
    python3 ~/harmonic-forge/sync_rules.py --project /path/to/project --skill _stub
    python3 ~/harmonic-forge/sync_rules.py --verify --project /path/to/project
    python3 ~/harmonic-forge/sync_rules.py --pull

The links and copies this writes are gitignored in every consuming repo, so they travel
with no branch, clone, or worktree. That is deliberate -- machine-specific
absolute paths must not be committed -- but it means the linked state is not
recoverable from the repo, and for a long time nothing recorded what SHOULD be
linked either. `--verify`, and the per-project manifest it reads, are that
record (harmonic-forge#540/#541).
"""

import argparse
import os
import re
import subprocess
import sys
import shutil
import tomllib
from pathlib import Path

PLATFORM_ROOT = Path(__file__).resolve().parent
RULES_DIR = PLATFORM_ROOT / "rules"
AGENTS_DIR = PLATFORM_ROOT / "agents"
SKILLS_DIR = PLATFORM_ROOT / "skills"

# Three-valued, matching this repo's own established idiom (`forge-onboard`,
# `batch-preflight`): 0 all green, 1 a check failed, 2 the run could not
# happen. A caller can then tell a finding from a misconfiguration, which a
# bare 0/1 cannot express.
EXIT_OK = 0
EXIT_DRIFT = 1
EXIT_CANNOT_RUN = 2

# Where a consuming repo declares the platform skills it consumes. Tracked in
# the CONSUMING repo -- deliberately not in this repo's projects.toml -- so the
# declaration survives a clone, a branch, and a new worktree. That is precisely
# the property the gitignored symlink lacks, and its absence is the whole of
# harmonic-forge#540.
SKILLS_MANIFEST_RELPATH = Path(".claude") / "platform-skills.toml"
_MANIFEST_KNOWN_KEYS = {"skills"}

# Rule files that are universal across every project's stack.
UNIVERSAL_RULE_FILES = [
    "backend-python.md",
    "frontend-typescript.md",
    # harmonic-forge#289: unlike the two above, this one is deliberately NOT
    # path-scoped -- it carries no `paths:` frontmatter, so it loads in every
    # session rather than when a matching file is opened. Shorthand arrives in
    # the operator's first message, before any file is open, and a table a
    # session has to choose to go read is a table it will guess instead.
    "lane-shorthand.md",
]

# The last line of a rule this script wrote as a copy (harmonic-forge#2199). Only
# a file that ends with it is ever rewritten or replaced.
COPY_TRAILER = "<!-- Written by harmonic-forge sync_rules.py. Edits here are overwritten. -->"
_RULE_MARKER = re.compile(r"<!-- /?R-\d{4} -->")

# hrse#678's precedent (a real vertical package, on disk, inert until
# explicitly switched on) is "on disk, inert by default" — NOT "distributed
# by default." A skill has no activation gate the way a vertical does: its
# description is surfaced in every session's skill listing and is directly
# invocable the moment it's linked. Empty by default, same as
# UNIVERSAL_RULE_FILES was before any rule existed — a project opts a skill
# in explicitly via --skill, never gets one for free just by existing.
# harmonic-forge#207's impl-worktree becomes this list's first real entry.
UNIVERSAL_SKILL_DIRS: list[str] = []

def _universal_agent_files() -> list[str]:
    """Auto-discover every agent in harmonic-forge/agents/.

    No separate list to keep in sync: per harmonic-forge.md's own convention,
    anything placed in agents/ is definitionally meant to be universal and
    project-agnostic (see the note in harmonic-forge.md before adding one) —
    unlike rules/, which mixes universal files with ones a project opts
    into individually.
    """
    if not AGENTS_DIR.is_dir():
        return []
    return sorted(p.name for p in AGENTS_DIR.glob("*.md"))


class ManifestError(RuntimeError):
    """The consuming repo's skills manifest exists but cannot be trusted."""


def manifest_path(project_root: Path) -> Path:
    return project_root / SKILLS_MANIFEST_RELPATH


def load_skill_manifest(project_root: Path) -> list[str] | None:
    """Platform skills the consuming repo declares, or None when it declares none.

    **None is not an empty list, and the distinction is the entire point.**
    `UNIVERSAL_SKILL_DIRS = []` made "nothing declared" indistinguishable from
    "nothing expected," so every unlinked checkout verified clean -- the defect
    harmonic-forge#540 measured across nine checkouts. A caller that collapses
    these two states reinstates it exactly, so this returns a sentinel the type
    checker forces the caller to handle rather than a falsy list it can ignore.

    Raises rather than falling back on a malformed manifest, following
    `tools/onboard/manifest.py` and `tools/rules/check_rule_drift.py`'s
    `load_band()`: a loader that swallowed a parse error would report the same
    green as a correctly-linked repo, which is the failure being fixed.
    """
    target = manifest_path(project_root)
    try:
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ManifestError(f"cannot read {target}: {exc}") from exc

    # A typo in a manifest is the silent drift this file exists to end:
    # `skill = [...]` would parse, load, and declare nothing, with no complaint.
    unknown = set(raw) - _MANIFEST_KNOWN_KEYS
    if unknown:
        raise ManifestError(
            f"{target}: unknown key(s): {', '.join(sorted(unknown))}")

    skills = raw.get("skills")
    if skills is None:
        raise ManifestError(f"{target}: declares no `skills` key")
    if not isinstance(skills, list) or not all(isinstance(s, str) for s in skills):
        raise ManifestError(f"{target}: `skills` must be a list of strings")

    dupes = sorted({s for s in skills if skills.count(s) > 1})
    if dupes:
        raise ManifestError(f"{target}: `skills` repeats {', '.join(dupes)}")

    return skills


def pull_platform() -> bool:
    """Pulls the latest harmonic-forge rules via git."""
    print(f"[SYNC] Pulling latest platform rules in {PLATFORM_ROOT}...")
    result = subprocess.run(
        ["git", "-C", str(PLATFORM_ROOT), "pull", "--ff-only"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(f"[ERROR] git pull failed:\n{result.stderr}", file=sys.stderr)
        return False
    print(result.stdout.strip() or "[SYNC] Already up to date.")
    return True


def _link_dir(source_dir: Path, target_dir: Path, filenames: list[str], label: str) -> bool:
    """Symlinks target_dir/<filename> -> source_dir/<filename> for each filename."""
    target_dir.mkdir(parents=True, exist_ok=True)

    ok = True
    for filename in filenames:
        source = source_dir / filename
        target = target_dir / filename

        if not source.exists():
            print(f"[ERROR] Platform {label} file missing: {source}", file=sys.stderr)
            ok = False
            continue

        if target.is_symlink():
            if target.resolve() == source.resolve():
                print(f"[OK] {target} already linked correctly.")
                continue
            print(f"[FIX] {target} points elsewhere — relinking.")
            target.unlink()
        elif target.exists():
            print(
                f"[SKIP] {target} exists as a real file, not a symlink. "
                f"Remove or back it up manually, then re-run.",
                file=sys.stderr,
            )
            ok = False
            continue

        target.symlink_to(source)
        print(f"[LINK] {target} -> {source}")

    return ok


def _verify_dir(source_dir: Path, target_dir: Path, filenames: list[str]) -> bool:
    """Confirms every expected symlink in target_dir resolves to THIS platform's file.

    Identity, not plausibility. This used to assert only `is_symlink()` and
    `resolve().exists()`, so a rules dir linked to a stale harmonic-forge
    worktree, an old clone, or a hand-rolled copy verified green -- reachable
    today, because `forge_onboard.py` runs this script from `platform_source()`,
    which need not be this checkout. `_verify_skill_dir` has always performed
    the identity check; rules and agents were the two link classes without it.
    """
    all_good = True
    for filename in filenames:
        target = target_dir / filename
        if not target.is_symlink():
            print(f"[BROKEN] {target} is not a symlink.", file=sys.stderr)
            all_good = False
            continue
        resolved = target.resolve()
        expected = (source_dir / filename).resolve()
        if resolved != expected:
            print(
                f"[BROKEN] {target} resolves to {resolved}, expected {expected}.",
                file=sys.stderr,
            )
            all_good = False
            continue
        if not resolved.exists():
            print(f"[BROKEN] {target} points to a missing file.", file=sys.stderr)
            all_good = False
    return all_good


def has_paths(source: Path) -> bool:
    """Whether a rule's frontmatter has a `paths:` key."""
    lines = source.read_text(encoding="utf-8").splitlines() if source.is_file() else []
    if lines[:1] != ["---"] or "---" not in lines[1:]:
        return False
    return any(line.startswith("paths:") for line in lines[1:lines.index("---", 1)])


def _is_copied(source: Path, project_root: Path) -> bool:
    """A rule with `paths:` is a copy, except in a forge checkout, whichever checkout's script runs."""
    return has_paths(source) and not (project_root / "sync_rules.py").is_file()


def rendered_copy(source: Path) -> str:
    """The text a copied rule holds. The `R-` marker lines are left out: a
    project's own rule check reads every real file in its rules folder."""
    lines = [line for line in source.read_text(encoding="utf-8").splitlines()
             if not _RULE_MARKER.fullmatch(line.strip())]
    return "\n".join([*lines, "", COPY_TRAILER, ""])


def _read_copy(target: Path) -> str | None:
    """The text of a copy this script wrote, or None for anything else."""
    try:
        text = None if target.is_symlink() else target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return text if text is not None and text.rstrip("\n").endswith("\n" + COPY_TRAILER) else None


def _link_rules(project_root: Path) -> bool:
    """Delivers every universal rule: a copy when `_is_copied`, a link otherwise."""
    target_dir = project_root / ".claude" / "rules"
    target_dir.mkdir(parents=True, exist_ok=True)
    ok, linked = True, []
    for filename in UNIVERSAL_RULE_FILES:
        source, target = RULES_DIR / filename, target_dir / filename
        written = _read_copy(target)
        if not _is_copied(source, project_root):
            if written is not None and source.exists():
                target.unlink()  # the rule lost its `paths:`; the link replaces the copy
            linked.append(filename)
            continue
        wanted = rendered_copy(source)
        if written == wanted:
            print(f"[OK] {target} is a current copy.")
            continue
        # Read again: another sync may have put its copy here since the first read.
        if target.exists() and not target.is_symlink() and _read_copy(target) is None:
            print(f"[SKIP] {target} exists as a real file this script did not write. "
                  f"Remove or back it up manually, then re-run.", file=sys.stderr)
            ok = False
            continue
        # Renamed into place, so a session never reads half a file. The name does
        # not end in .md, so no rule reader picks up one a crash left behind.
        partial = target_dir / f".{filename}.{os.getpid()}.tmp"
        try:
            partial.write_text(wanted, encoding="utf-8")
            partial.replace(target)
        finally:
            partial.unlink(missing_ok=True)  # a failed write leaves nothing behind
        print(f"[COPY] {target} <- {source}")
    return _link_dir(RULES_DIR, target_dir, linked, "rule") and ok


def _verify_rules(project_root: Path) -> bool:
    """Confirms every universal rule is delivered as `_link_rules` would. Writes nothing."""
    target_dir = project_root / ".claude" / "rules"
    ok, linked = True, []
    for filename in UNIVERSAL_RULE_FILES:
        source, target = RULES_DIR / filename, target_dir / filename
        if not _is_copied(source, project_root):
            linked.append(filename)
            continue
        if target.is_symlink():
            why = "is a symlink, and Claude Code does not load a linked rule that has `paths:`"
        elif not target.exists():
            why = "is missing"
        elif _read_copy(target) != rendered_copy(source):
            why = f"differs from what a sync would write from {source}"
        else:
            continue
        print(f"[BROKEN] {target} {why}. Run sync_rules.py --project {project_root}.", file=sys.stderr)
        ok = False
    return _verify_dir(RULES_DIR, target_dir, linked) and ok


def _only_ignored_leftovers(path: Path) -> bool:
    """True when `path` is a real directory inside a git work tree whose every
    file is git-ignored: nothing tracked, nothing untracked-and-unignored."""
    if not path.is_dir() or path.is_symlink():
        return False
    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(path.parent), *args, "--", path.name],
                              capture_output=True, text=True)
    tracked = git("ls-files")
    status = git("status", "--porcelain", "--untracked-files=all")
    if tracked.returncode or status.returncode:
        return False  # not a git work tree, or git failed: never delete
    return not tracked.stdout.strip() and not status.stdout.strip()


def _platform_skill_roots() -> set[Path]:
    """The `skills/` dir of every checkout of this repository: this one, plus
    each git worktree (harmonic-forge#1887). This checkout's alone when git
    cannot answer."""
    roots = {SKILLS_DIR.resolve()}
    # A git hook exports GIT_DIR, which would make this list the hook's own
    # repository's worktrees and treat its skills/ as the platform's.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        listed = subprocess.run(["git", "-C", str(PLATFORM_ROOT), "worktree", "list", "--porcelain"],
                                env=env, capture_output=True, text=True, check=False)
    except OSError:
        return roots
    if listed.returncode == 0:
        roots |= {(Path(line.removeprefix("worktree ")) / "skills").resolve()
                  for line in listed.stdout.splitlines() if line.startswith("worktree ")}
    return roots


def _link_skill_dir(source_dir: Path, target_dir: Path, skill_names: list[str], label: str) -> bool:
    """Symlinks target_dir/<skill_name> -> source_dir/<skill_name> as whole-directory
    symlinks. Skills are directories (SKILL.md plus optional sibling files like
    agents/openai.yaml), not flat files — _link_dir's per-filename model doesn't apply.

    A stale link pointing elsewhere is only auto-relinked if it currently points
    somewhere *inside the skills dir of any checkout of this repository* (a
    previous, now-renamed platform skill, or a sibling worktree's copy) — never a foreign symlink a project owns for its own reasons
    (live precedent: .claude/skills/ai-review-queue-synthesis is a project-owned
    symlink to Google Drive, not platform-owned; auto-relinking it would silently
    destroy that project's own configuration). A real (non-symlink) directory at
    the target is refused-and-messaged, same as _link_dir's own file-level
    precedent — a directory is a bigger unit than a file, making "never silently
    overwrite" more important here, not less.
    """
    if not skill_names:
        return True  # nothing opted in — don't create an empty .claude/skills/

    target_dir.mkdir(parents=True, exist_ok=True)
    platform_skills_roots = _platform_skill_roots()

    ok = True
    for name in skill_names:
        source = source_dir / name
        target = target_dir / name

        if not source.is_dir():
            print(f"[ERROR] Platform {label} directory missing: {source}", file=sys.stderr)
            ok = False
            continue

        if target.is_symlink():
            resolved = target.resolve()
            if resolved == source.resolve():
                print(f"[OK] {target} already linked correctly.")
                continue
            if platform_skills_roots & set(resolved.parents):
                print(f"[FIX] {target} points elsewhere in the platform skills dir — relinking.")
                target.unlink()
            else:
                print(
                    f"[SKIP] {target} is a symlink to {resolved}, outside the platform "
                    f"skills dir. Remove it manually if you want the platform version.",
                    file=sys.stderr,
                )
                ok = False
                continue
        elif target.exists():
            if _only_ignored_leftovers(target):
                # harmonic-forge#708: a skill that MOVED to the platform leaves
                # its old directory behind on every checkout that pulls the
                # move -- git deletes the tracked files but not ignored ones
                # (__pycache__, caches). Without this, the link was skipped on
                # every existing checkout. Only ever removes content git itself
                # classifies as ignored; anything tracked or untracked-but-not-
                # ignored is someone's work and still refuses.
                print(f"[FIX] {target} holds only git-ignored leftovers — replacing with the platform link.")
                shutil.rmtree(target)
            else:
                print(
                    f"[SKIP] {target} exists as a real directory, not a symlink. "
                    f"Remove or back it up manually, then re-run.",
                    file=sys.stderr,
                )
                ok = False
                continue

        target.symlink_to(source, target_is_directory=True)
        print(f"[LINK] {target} -> {source}")

    return ok


def _verify_skill_dir(target_dir: Path, skill_names: list[str]) -> bool:
    """Confirms every expected skill directory symlink resolves to a real,
    loadable skill (the directory exists, contains SKILL.md, AND actually
    resolves to this platform's own skills dir — not just any directory that
    happens to contain a SKILL.md, which would pass a plausibility check but
    not an identity check)."""
    all_good = True
    for name in skill_names:
        target = target_dir / name
        if not target.is_symlink():
            print(f"[BROKEN] {target} is not a symlink.", file=sys.stderr)
            all_good = False
            continue
        resolved = target.resolve()
        expected = (SKILLS_DIR / name).resolve()
        if resolved != expected:
            print(f"[BROKEN] {target} resolves to {resolved}, expected {expected}.", file=sys.stderr)
            all_good = False
            continue
        if not resolved.is_dir():
            print(f"[BROKEN] {target} points to a missing directory.", file=sys.stderr)
            all_good = False
            continue
        if not (resolved / "SKILL.md").exists():
            print(f"[BROKEN] {target} does not contain SKILL.md.", file=sys.stderr)
            all_good = False
    return all_good


def undeclared_platform_skills(target_dir: Path, declared: list[str]) -> list[str]:
    """Platform skill links present in the project but absent from its declaration.

    `_verify_skill_dir` iterates the DECLARED names, so it can only ever see a
    declaration with no link. The opposite -- a link with no declaration -- is
    equally a mismatch and the more dangerous one: removing a skill from the
    manifest is how an operator revokes it, and without this check every
    session in that repo keeps loading it while --verify reports green. The
    same "absence is invisible" shape as harmonic-forge#540, pointing the other
    way.

    Only symlinks resolving INTO this platform's own skills dir count. A
    project-owned symlink is not ours to have an opinion about (live precedent,
    named in _link_skill_dir: .claude/skills/ai-review-queue-synthesis points at
    Google Drive), and neither is a real directory the project checked in.
    """
    if not target_dir.is_dir():
        return []
    platform_skills_root = SKILLS_DIR.resolve()
    known = set(declared)
    found = []
    for entry in target_dir.iterdir():
        if entry.name in known or not entry.is_symlink():
            continue
        resolved = entry.resolve()
        if resolved == platform_skills_root or platform_skills_root in resolved.parents:
            found.append(entry.name)
    return sorted(found)


def link_project(project_root: Path, skill_names: list[str] | None = None) -> bool:
    """Delivers project .claude/rules/, .claude/agents/, and .claude/skills/
    (opted-in only) from platform sources: links, and copies of the rules with
    `paths:`."""
    rules_ok = _link_rules(project_root)
    agent_files = _universal_agent_files()
    agents_ok = _link_dir(AGENTS_DIR, project_root / ".claude" / "agents", agent_files, "agent")
    skills_ok = _link_skill_dir(
        SKILLS_DIR, project_root / ".claude" / "skills", skill_names or [], "skill"
    )
    return rules_ok and agents_ok and skills_ok


def verify_links(project_root: Path, skill_names: list[str] | None = None) -> bool:
    """Confirms every expected rule, agent, and (opted-in) skill matches the
    platform source."""
    rules_ok = _verify_rules(project_root)
    agents_ok = _verify_dir(
        AGENTS_DIR, project_root / ".claude" / "agents", _universal_agent_files())
    skills_ok = _verify_skill_dir(project_root / ".claude" / "skills", skill_names or [])
    return rules_ok and agents_ok and skills_ok


def expected_skill_names(declared: list[str] | None,
                         extra: list[str] | None = None) -> list[str]:
    """The one expression link mode and verify mode must agree on.

    Written independently in two places they drift, and the drift is silent:
    link mode unioned in UNIVERSAL_SKILL_DIRS and verify mode did not, so the
    moment that list gains its first real entry -- which its own comment
    announces as imminent (harmonic-forge#207's impl-worktree) -- a checkout
    missing the universal skill would have verified green. That is #540's
    measured state reappearing behind the check built to catch it.
    """
    return sorted(set(UNIVERSAL_SKILL_DIRS) | set(declared or []) | set(extra or []))


def unknown_declared_skills(skill_names: list[str]) -> list[str]:
    """Declared names this platform has no skill for.

    Reported separately because the fault is the manifest, not the checkout.
    Without this, a platform-side rename turns every consuming repo red with
    "<path> is not a symlink" -- a message that points the operator at the
    consuming checkout and at a fix that cannot work, since the linker refuses
    to create the link either.
    """
    return sorted(name for name in skill_names if not (SKILLS_DIR / name).is_dir())


def verify_project(project_root: Path, extra_skills: list[str] | None = None) -> int:
    """Read the declaration, compare the links against it, report. Mutates nothing.

    Note the asymmetry with `link_project`: this never calls `mkdir`, so
    verifying a checkout that has no `.claude/` at all reports it rather than
    quietly creating one. Four of the nine checkouts harmonic-forge#540
    measured were in exactly that state.
    """
    try:
        declared = load_skill_manifest(project_root)
    except ManifestError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return EXIT_CANNOT_RUN

    if declared is None:
        print(
            f"[UNDECLARED] {manifest_path(project_root)} does not exist — "
            "nothing states which platform skills this repo consumes.",
            file=sys.stderr,
        )
        print(
            "  This is not a pass, and nothing was compared: an undeclared "
            "repo and a correctly-linked one are indistinguishable without it "
            "(harmonic-forge#540).",
            file=sys.stderr,
        )
        return EXIT_CANNOT_RUN

    # An explicit `skills = []` IS a declaration and verifies green. That is the
    # whole difference between a repo that has decided it consumes no platform
    # skills and one that has never been asked.
    skill_names = expected_skill_names(declared, extra_skills)

    unknown = unknown_declared_skills(skill_names)
    if unknown:
        for name in unknown:
            print(
                f"[BROKEN] manifest declares {name!r}, which this platform does "
                f"not have ({SKILLS_DIR / name} is not a directory). The fault "
                "is the declaration, not the checkout.",
                file=sys.stderr,
            )

    linked_ok = verify_links(project_root, [n for n in skill_names if n not in unknown])

    # A link with no declaration is as much a mismatch as a declaration with no
    # link, and it is the more dangerous direction: removing a name from the
    # manifest is how a skill is revoked, and the link keeps it invocable in
    # every session while nothing reports it.
    undeclared = undeclared_platform_skills(
        project_root / ".claude" / "skills", skill_names)
    for name in undeclared:
        print(
            f"[UNDECLARED-LINK] {project_root / '.claude' / 'skills' / name} is a "
            "platform skill this repo has not declared. It loads in every "
            "session here regardless.",
            file=sys.stderr,
        )

    if unknown or undeclared or not linked_ok:
        print(
            f"[DRIFT] {project_root} does not match its platform declaration.",
            file=sys.stderr,
        )
        return EXIT_DRIFT

    summary = ", ".join(skill_names) if skill_names else "no skills declared"
    print(f"[OK] {project_root} matches its platform declaration ({summary}).")
    return EXIT_OK


def print_remaining_steps(project_root: Path) -> None:
    print("\n[REMAINING STEPS]")
    print(f"  1. Confirm {project_root}/CLAUDE.md points to harmonic-forge/3-lane-protocol.md")
    print(f"  2. Confirm {project_root}/.claude/rules/ only carries project-specific overrides")
    print("  3. Read harmonic-forge/3-lane-protocol.md before pulling a first ticket")
    print("  4. Re-run with --pull whenever platform rules or agents change")


def main(argv: list[str] | None = None) -> int:
    # argv is injectable so the CLI surface itself is testable -- `--verify`
    # existing in --help is one of harmonic-forge#541's acceptance criteria,
    # and the defect it fixes (verify_links reachable only as a side effect of
    # --project) is invisible to any test that calls the functions directly.
    parser = argparse.ArgumentParser(description="harmonic-forge sync bootstrapper")
    parser.add_argument("--project", type=str, help="Path to the project root to link")
    parser.add_argument(
        "--pull", action="store_true", help="Pull latest platform rules via git"
    )
    parser.add_argument(
        "--verify", action="store_true",
        help="Report platform-link drift against the consuming repo's "
             f"{SKILLS_MANIFEST_RELPATH} and exit non-zero on a finding. Links "
             "and mutates nothing. Exit 0 verified, 1 drift, 2 the run could "
             "not happen (no manifest, malformed manifest, bad path) — an "
             "absent manifest is never green.",
    )
    parser.add_argument(
        "--skill", action="append", default=[],
        help="Additionally link this platform skill dir (repeatable). "
             "UNIVERSAL_SKILL_DIRS is empty by default — a skill's description "
             "is surfaced and directly invocable the moment it's linked, unlike "
             "an inert-until-activated vertical, so nothing is distributed for "
             "free just by existing in harmonic-forge/skills/. Prefer declaring "
             f"the skill in the project's {SKILLS_MANIFEST_RELPATH}, which "
             "travels with a clone; this flag does not.",
    )
    args = parser.parse_args(argv)

    if args.verify and not args.project:
        print("[ERROR] --verify needs --project <path>.", file=sys.stderr)
        return EXIT_CANNOT_RUN

    if not args.project and not args.pull:
        parser.print_help()
        return EXIT_CANNOT_RUN

    if args.pull:
        if not pull_platform():
            return EXIT_CANNOT_RUN
        if not args.project:
            return EXIT_OK

    if args.project:
        project_root = Path(args.project).resolve()
        if not project_root.is_dir():
            print(f"[ERROR] Not a directory: {project_root}", file=sys.stderr)
            return EXIT_CANNOT_RUN

        if args.verify:
            return verify_project(project_root, args.skill)

        # A broken skills manifest must NOT cost this checkout its rules and
        # agents. Hoisting this above link_project and returning made a defect
        # in a skills-only file suppress the universal-rules layer no manifest
        # governs: a conflict marker left in .claude/platform-skills.toml after
        # a rebase would hand a freshly-provisioned Lane 2 worktree an empty
        # .claude/rules/, and HRSE2's post-checkout hook discards output while
        # .claude/rules/.gitignore keeps the absence out of git status. Silent
        # non-enforcement of every path-scoped rule. Fail closed on skills, open
        # on rules -- and still exit non-zero so nothing reads it as success.
        declared: list[str] | None = None
        manifest_error: ManifestError | None = None
        try:
            declared = load_skill_manifest(project_root)
        except ManifestError as exc:
            manifest_error = exc
            print(f"[ERROR] {exc}", file=sys.stderr)
            print(
                "  Linking rules and agents anyway; only the manifest's skills "
                "are skipped. A broken skills declaration must not cost a "
                "checkout its rules.",
                file=sys.stderr,
            )

        if manifest_error is None and declared is None:
            print(
                f"[UNDECLARED] no {SKILLS_MANIFEST_RELPATH} in {project_root} — "
                "linking only what --skill names on this invocation. A flag "
                "someone has to remember is what left belt-and-suspenders "
                "inert in nine checkouts; declare the manifest so the opt-in "
                "survives a clone (harmonic-forge#540).",
                file=sys.stderr,
            )

        skill_names = expected_skill_names(declared, args.skill)

        if not link_project(project_root, skill_names):
            return EXIT_DRIFT

        if not verify_links(project_root, skill_names):
            print("[ERROR] Symlink verification failed.", file=sys.stderr)
            return EXIT_DRIFT

        summary = "rules and agents" if not skill_names else f"rules, agents, and skills ({', '.join(skill_names)})"
        print(f"\n[OK] {project_root} is linked to harmonic-forge {summary}.")
        print_remaining_steps(project_root)

        # The links are in place, so this is not EXIT_DRIFT -- but the manifest
        # could not be read, so it is not success either.
        if manifest_error is not None:
            return EXIT_CANNOT_RUN

    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
