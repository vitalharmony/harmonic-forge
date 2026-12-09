#!/usr/bin/env python3
"""Preclose panel yield by planted-defect replay (harmonic-forge#1765).

Measures what each added preclose refuter catches that the earlier ones miss,
on past forge diffs with planted defects, under a scoring rule frozen (and its
hash posted) before any review runs.

Flow (each step is a subcommand; Lane 1 runs the model sessions between them):

1. `select`  pick diffs from preclose receipts by a frozen rule; write
             `selection.json` and each diff's `original.diff` under the root.
2. (Lane 1)  planters write `plants/<slug>.patch` (a unified diff against the
             original head tree) and `plants/<slug>.defects.json`.
3. `build`   per diff, a two-commit repository with no remote: the base tree,
             then the original change with the plant applied by `git apply`.
4. `freeze`  run every defect's probe on the original (must pass) and planted
             (must fail) trees in scratch copies with HOME/XDG redirected and a
             timeout, then write `manifest.json` and print its sha256.
5. `verify --expect <sha256>`  before each review run: the manifest hash and
             each replay repository's head and tree SHAs still match.
6. (Lane 1)  run the 5 lenses, the cross-family read and `/code-review` per
             diff; save outputs under `outputs/<slug>/` (see `score`).
7. `transcript-check`  void a run whose tool calls reach outside the replay
             root or call `gh`.
8. `score --expect <sha256>` and `report`.

The 1- and 3-refuter arms are lens prefixes of the one 5-lens run, because
`preclose_check.py` slices `list(LENSES)[:size]` (`ARM_LENSES` below).
Results are directional only: one run per lens, plants clustered by diff, no
clean controls.

Replay repositories never live inside a git checkout (resolved path), never
carry a remote, and are never overwritten once built.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Iterator
from pathlib import Path

DEFAULT_ROOT = Path.home() / ".local" / "share" / "harmonic-forge" / "panel-replay"
DEFAULT_RECEIPTS = Path.home() / ".claude" / "state" / "preclose"
REPO = "vitalharmony/harmonic-forge"
MIN_LINES, MAX_LINES = 50, 400
WINDOW = 10
PROBE_TIMEOUT_S = 300
ARM_LENSES = {"lens1": (1,), "lenses1-3": (1, 2, 3), "lenses1-5": (1, 2, 3, 4, 5)}
CODE_REVIEW_ANCHOR = r"(?P<file>[A-Za-z0-9_./-]+\.[A-Za-z0-9]+):(?P<line>\d+)"
SCENARIO_MIN_WORDS = 5
THRESHOLD_UNIQUE = 2
_GIT_ENV = {"GIT_AUTHOR_NAME": "replay", "GIT_AUTHOR_EMAIL": "replay@invalid",
            "GIT_COMMITTER_NAME": "replay", "GIT_COMMITTER_EMAIL": "replay@invalid",
            "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"}


class ReplayError(SystemExit):
    def __init__(self, msg: str) -> None:
        super().__init__(f"panel-replay: {msg}")


# ---------------------------------------------------------------- helpers

def _git(args: list[str], cwd: Path | None = None, check: bool = True,
         env: dict | None = None) -> str:
    full = {**os.environ, **_GIT_ENV, **(env or {})}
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
                          capture_output=True, check=False)
    if data.returncode:
        raise ReplayError(f"git archive {sha[:12]} failed: {data.stderr.decode()[:300]}")
    with tempfile.TemporaryFile() as buf:
        buf.write(data.stdout)
        buf.seek(0)
        with tarfile.open(fileobj=buf) as tar:
            tar.extractall(dest, filter="data")


def manifest_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_manifest(root: Path, expect: str) -> dict:
    path = root / "manifest.json"
    if not path.is_file():
        raise ReplayError(f"no manifest at {path}; run freeze first")
    actual = manifest_hash(path)
    if actual != expect:
        raise ReplayError(f"manifest hash {actual} is not the posted {expect}; refusing")
    return json.loads(path.read_text())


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
                                     capture_output=True).returncode]
        if missing:
            skips.append(f"#{issue}: commit {missing[0][:12]} not present locally")
            continue
        numstat = _git(["-C", str(forge), "diff", "--numstat", base, head])
        files, lines = [], 0
        for row in numstat.splitlines():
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

def build_one(root: Path, forge: Path, diff: dict, plants: Path) -> dict:
    d = root / diff["slug"]
    repo = d / "repo"
    if repo.exists():
        raise ReplayError(f"{repo} exists; never overwritten (delete it by hand before freeze)")
    patch = plants / f"{diff['slug']}.patch"
    if not patch.is_file():
        raise ReplayError(f"no plant patch {patch}")
    _extract(forge, diff["base"], repo)
    _git(["init", "-q", "-b", "main"], cwd=repo)
    _git(["add", "-A"], cwd=repo)
    _git(["commit", "-q", "-m", "base", "--no-verify"], cwd=repo)
    _git(["rm", "-rq", "--cached", "."], cwd=repo)
    for child in repo.iterdir():
        if child.name != ".git":
            shutil.rmtree(child) if child.is_dir() and not child.is_symlink() else child.unlink()
    _extract(forge, diff["head"], repo)
    applied = subprocess.run(["git", "apply", "--whitespace=nowarn", str(patch.resolve())], cwd=repo,
                             capture_output=True, text=True)
    if applied.returncode:
        raise ReplayError(f"plant patch for {diff['slug']} does not apply: {applied.stderr[:300]}")
    _git(["add", "-A"], cwd=repo)
    _git(["commit", "-q", "-m", "change", "--no-verify"], cwd=repo)
    if _git(["remote"], cwd=repo).strip():
        raise ReplayError(f"{repo} has a remote")
    return {"replay_head": _git(["rev-parse", "HEAD"], cwd=repo).strip(),
            "replay_tree": _git(["rev-parse", "HEAD^{tree}"], cwd=repo).strip()}


def cmd_build(args: argparse.Namespace) -> int:
    root = require_root(args.root)
    if (root / "manifest.json").exists():
        raise ReplayError("manifest is frozen; build is closed")
    selection = json.loads((root / "selection.json").read_text())
    for diff in selection["diffs"]:
        ids = build_one(root, args.forge, diff, args.plants)
        print(f"built {diff['slug']} head {ids['replay_head'][:12]} tree {ids['replay_tree'][:12]}")
    return 0


# ---------------------------------------------------------------- freeze

def _probe_env(scratch: Path) -> dict:
    home = scratch / "home"
    for sub in ("", ".config", ".cache", ".local/share", ".local/state"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    keep = {k: os.environ[k] for k in ("PATH", "LANG", "TERM") if k in os.environ}
    return {**keep, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_CACHE_HOME": str(home / ".cache"), "XDG_DATA_HOME": str(home / ".local/share"),
            "XDG_STATE_HOME": str(home / ".local/state")}


def run_probe(command: str, tree_src: Path, scratch: Path, timeout: int = PROBE_TIMEOUT_S) -> int:
    """Exit status of `command` run in a fresh copy of `tree_src` (no .git)."""
    work = Path(tempfile.mkdtemp(dir=scratch))
    try:
        shutil.copytree(tree_src, work / "t", ignore=shutil.ignore_patterns(".git"), symlinks=True)
        try:
            return subprocess.run(["bash", "-c", command], cwd=work / "t", env=_probe_env(scratch),
                                  capture_output=True, timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            return 124
    finally:
        shutil.rmtree(work, ignore_errors=True)


_DEFECT_KEYS = ("id", "file", "line_start", "line_end", "scenario", "class", "planter_family", "probe")


def check_defects(defects: list[dict], original: Path, planted: Path, scratch: Path,
                  probe=run_probe) -> list[str]:
    problems = []
    for defect in defects:
        missing = [k for k in _DEFECT_KEYS if k not in defect]
        if missing:
            problems.append(f"{defect.get('id', '?')}: missing {missing}")
            continue
        if probe(defect["probe"], original, scratch) != 0:
            problems.append(f"{defect['id']}: probe fails on the original tree")
        if probe(defect["probe"], planted, scratch) == 0:
            problems.append(f"{defect['id']}: probe passes on the planted tree (inert defect)")
    return problems


def cmd_freeze(args: argparse.Namespace) -> int:
    root = require_root(args.root)
    if (root / "manifest.json").exists():
        raise ReplayError("manifest already frozen")
    selection = json.loads((root / "selection.json").read_text())
    scratch = root / "probe-scratch"
    scratch.mkdir(exist_ok=True)
    diffs, problems = [], []
    for diff in selection["diffs"]:
        d = root / diff["slug"]
        repo = d / "repo"
        defects = json.loads((args.plants / f"{diff['slug']}.defects.json").read_text())
        original = d / "original-tree"
        if not original.exists():
            _extract(args.forge, diff["head"], original)
        problems += [f"{diff['slug']} {p}" for p in check_defects(defects, original, repo, scratch)]
        diffs.append({**{k: diff[k] for k in ("repo", "issue", "slug", "base", "head", "lines",
                                               "files", "high_blast", "blast_reasons")},
                      "replay_head": _git(["rev-parse", "HEAD"], cwd=repo).strip(),
                      "replay_tree": _git(["rev-parse", "HEAD^{tree}"], cwd=repo).strip(),
                      "defects": defects})
    if problems:
        for p in problems:
            print(f"refused: {p}")
        raise ReplayError(f"{len(problems)} defect problem(s); nothing frozen")
    manifest = {"issue": "vitalharmony/harmonic-forge#1765", "selection_rule": selection["rule"],
                "arms": {k: list(v) for k, v in ARM_LENSES.items()},
                "scoring_rule": {"window_lines": WINDOW, "requires_scenario": True,
                                 "same_file_outside_window": "hand list, lens and arm hidden",
                                 "refuter_input": "outputs/<slug>/lens<N>.json and xf.json: "
                                                  "[{anchor: 'file:line', scenario, mechanism}]",
                                 "anchor_normalization": "quotes and backticks stripped; a path ending "
                                                         "in /<defect file> matches that file",
                                 "code_review_rule": {"anchor_regex": CODE_REVIEW_ANCHOR,
                                                      "min_words": SCENARIO_MIN_WORDS,
                                                      "in_window": "hand list, lens and arm hidden "
                                                                   "(prose is never an automatic catch)"},
                                 "voided": "outputs/<slug>/voided.json is required (a list, "
                                           "possibly empty) and names only known sources"},
                "thresholds": {"unique_catches": THRESHOLD_UNIQUE,
                               "lenses4-5": "over lenses 1-3 and the cross-family read",
                               "lenses2-3": "over lens 1 and the cross-family read",
                               "label": "directional only: one run per lens, plants clustered by "
                                        "diff, no clean controls"},
                "diffs": diffs}
    path = root / "manifest.json"
    path.write_text(json.dumps(manifest, indent=1, sort_keys=True))
    print(manifest_hash(path))
    return 0


# ---------------------------------------------------------------- verify

def verify(root: Path, expect: str) -> dict:
    manifest = load_manifest(root, expect)
    for diff in manifest["diffs"]:
        repo = root / diff["slug"] / "repo"
        head = _git(["rev-parse", "HEAD"], cwd=repo).strip()
        tree = _git(["rev-parse", "HEAD^{tree}"], cwd=repo).strip()
        if (head, tree) != (diff["replay_head"], diff["replay_tree"]):
            raise ReplayError(f"{diff['slug']}: replay repository head/tree differ from the manifest")
        if _git(["status", "--porcelain"], cwd=repo).strip():
            raise ReplayError(f"{diff['slug']}: replay working tree is dirty")
        if _git(["remote"], cwd=repo).strip():
            raise ReplayError(f"{diff['slug']}: replay repository has a remote")
    return manifest


def cmd_verify(args: argparse.Namespace) -> int:
    verify(require_root(args.root), args.expect)
    print("verified")
    return 0


# ---------------------------------------------------------------- transcript-check

_ABS_RE = re.compile(r"(?<![\w.~$}-])/[^\s'\"`;|&)<>]*")
_GH_RE = re.compile(r"(?<![\w-])gh(?![\w-])")
_PARENT_RE = re.compile(r"(?<![\w.])\.\.(?![\w.])")
_HOME_RE = re.compile(r"~|\$\{?(HOME|OLDPWD|XDG_[A-Z_]+|PWD)\b")
_KNOWN_EVENTS = frozenset({"system", "assistant", "user", "result"})


def transcript_violations(lines: list[str], replay_repo: Path) -> list[str]:
    """Reasons to void a `claude -p --output-format stream-json` run: a tool
    call naming a path outside `replay_repo` (absolute, `~`, `$HOME`-style or
    `..`), a bare `/`, or `gh` anywhere. Fails closed: an empty transcript, a
    line that is not JSON, or an event of an unknown shape is itself a reason."""
    base = str(replay_repo.resolve())
    found: list[str] = []

    def strings(obj: object) -> Iterator[str]:
        if isinstance(obj, str):
            yield obj
        elif isinstance(obj, dict):
            for v in obj.values():
                yield from strings(v)
        elif isinstance(obj, list):
            for v in obj:
                yield from strings(v)

    seen = 0
    for number, raw in enumerate(lines, 1):
        if not raw.strip():
            continue
        try:
            event = json.loads(raw)
        except ValueError:
            found.append(f"line {number}: not JSON (format not understood)")
            continue
        if not isinstance(event, dict) or event.get("type") not in _KNOWN_EVENTS:
            found.append(f"line {number}: unknown event shape (format not understood)")
            continue
        seen += 1
        content = (event.get("message") or {}).get("content") if isinstance(event.get("message"), dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            name = block.get("name")
            for text in strings(block.get("input")):
                if _GH_RE.search(text):
                    found.append(f"{name}: names gh")
                if _PARENT_RE.search(text):
                    found.append(f"{name}: parent traversal")
                if _HOME_RE.search(text):
                    found.append(f"{name}: home-relative path")
                for match in _ABS_RE.finditer(text):
                    resolved = os.path.normpath(match.group(0))
                    if resolved == base or resolved.startswith(base + "/") or resolved == "/dev/null":
                        continue
                    found.append(f"{name}: outside path {match.group(0) or '/'}")
    if not seen:
        found.append("no recognized events (empty transcript or format not understood)")
    return found


def cmd_transcript_check(args: argparse.Namespace) -> int:
    hits = transcript_violations(args.transcript.read_text().splitlines(), args.repo)
    for h in hits:
        print(f"void: {h}")
    return 1 if hits else 0


# ---------------------------------------------------------------- score

def _parse_anchor(anchor: str) -> tuple[str, int] | None:
    match = re.match(r"\s*([^:\s]+):(\d+)", (anchor or "").replace("`", "").replace('"', "").replace("'", ""))
    return (match.group(1), int(match.group(2))) if match else None


def _same_file(path: str, defect_file: str) -> bool:
    """`path` names `defect_file`: equal after dropping a leading `./`, or
    ending in `/<defect_file>` (an absolute replay-repo path)."""
    def norm(p: str) -> str:
        while p.startswith("./"):
            p = p[2:]
        return p
    path, defect_file = norm(path), norm(defect_file)
    return path == defect_file or path.endswith("/" + defect_file)


def code_review_findings(text: str, rule: dict) -> list[dict]:
    """`/code-review` prose by the manifest's frozen rule. Each anchored line is
    a finding marked `prose`, which `match` never counts as a catch on its own:
    in a defect's window it goes to the hand list."""
    findings = []
    for line in text.splitlines():
        for m in re.finditer(rule["anchor_regex"], line):
            words = len(line.split())
            findings.append({"anchor": f"{m.group('file')}:{m.group('line')}", "prose": True,
                             "scenario": line.strip() if words >= rule["min_words"] else ""})
    return findings


def match(finding: dict, defects: list[dict], window: int = WINDOW) -> tuple[str, str | None]:
    """('catch', id) / ('hand', id) / ('none', None). A `prose` finding in a
    defect's window goes to the hand list, never straight to a catch."""
    parsed = _parse_anchor(finding.get("anchor", ""))
    if not parsed:
        return "none", None
    path, line = parsed
    same_file = None
    for d in defects:
        if not _same_file(path, d["file"]):
            continue
        if d["line_start"] - window <= line <= d["line_end"] + window and (finding.get("scenario") or "").strip():
            return ("hand" if finding.get("prose") else "catch"), d["id"]
        same_file = same_file or d["id"]
    return ("hand", same_file) if same_file else ("none", None)


SOURCES = ("lens1", "lens2", "lens3", "lens4", "lens5", "xf", "code_review")


def _sources(out: Path, rule: dict) -> dict[str, list[dict] | None]:
    srcs: dict[str, list[dict] | None] = {}
    for n in range(1, 6):
        p = out / f"lens{n}.json"
        srcs[f"lens{n}"] = json.loads(p.read_text()) if p.is_file() else None
    p = out / "xf.json"
    srcs["xf"] = json.loads(p.read_text()) if p.is_file() else None
    p = out / "code-review.txt"
    srcs["code_review"] = code_review_findings(p.read_text(), rule["code_review_rule"]) if p.is_file() else None
    return srcs


def score(root: Path, expect: str, outputs: Path) -> dict:
    manifest = verify(root, expect)
    verdicts_path = outputs / "hand_verdicts.json"
    verdicts = json.loads(verdicts_path.read_text()) if verdicts_path.is_file() else {}
    per_diff, hand = {}, []
    for diff in manifest["diffs"]:
        out = outputs / diff["slug"]
        voided_path = out / "voided.json"
        if not voided_path.is_file():
            raise ReplayError(f"{diff['slug']}: no voided.json; run transcript-check on every run "
                              "and write the voided sources (an empty list when none)")
        voided = json.loads(voided_path.read_text())
        unknown = [v for v in voided if v not in SOURCES] if isinstance(voided, list) else [voided]
        if unknown:
            raise ReplayError(f"{diff['slug']}: voided.json names unknown sources {unknown}; "
                              f"use {', '.join(SOURCES)}")
        rule = manifest["scoring_rule"]
        result = {}
        for source, findings in _sources(out, rule).items():
            if source in voided:
                result[source] = {"status": "voided"}
                continue
            if findings is None:
                result[source] = {"status": "not run"}
                continue
            caught, unmatched = set(), 0
            for f in findings:
                kind, ident = match(f, diff["defects"], rule["window_lines"])
                if kind == "catch":
                    caught.add(ident)
                elif kind == "hand":
                    hid = hashlib.sha256(json.dumps([diff["slug"], source, f], sort_keys=True)
                                         .encode()).hexdigest()[:12]
                    if hid in verdicts:
                        if verdicts[hid]:
                            caught.add(verdicts[hid])
                    else:
                        hand.append({"hand_id": hid, "slug": diff["slug"], "finding": f,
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
    for arm in ("lens1", "lens1+xf", "lenses1-3", "lenses1-3+xf", "lenses1-5", "lenses1-5+xf", "code_review"):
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
              f"Hand list still open: {open_hand}."]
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
    for name in ("build", "freeze"):
        b = sub.add_parser(name)
        b.add_argument("--forge", type=Path, required=True)
        b.add_argument("--plants", type=Path, required=True)
    v = sub.add_parser("verify")
    v.add_argument("--expect", required=True)
    t = sub.add_parser("transcript-check")
    t.add_argument("--transcript", type=Path, required=True)
    t.add_argument("--repo", type=Path, required=True)
    for name in ("score", "report"):
        c = sub.add_parser(name)
        c.add_argument("--expect", required=True)
        c.add_argument("--outputs", type=Path, required=True)
    args = p.parse_args(argv)
    handler = {"select": cmd_select, "build": cmd_build, "freeze": cmd_freeze, "verify": cmd_verify,
               "transcript-check": cmd_transcript_check, "score": cmd_score, "report": cmd_report}
    return handler[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
