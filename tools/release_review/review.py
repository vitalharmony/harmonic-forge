#!/usr/bin/env python3
"""The release-close review's scripts: range, preflight, measurements, ledger, diff (harmonic-forge#1788).

    review.py --to <tag> [--repo <checkout>]... [--from <tag-or-sha>] [--root <folder>]

`--to` names the release in the first repo. Its range starts at the highest
lower `vX.Y.0` tag that is an ancestor of it, so a run on the tagged commit
reviews that release and not nothing. With no such tag it starts at the repo's
SHA in its newest earlier ledger, and with neither the run refuses: it never
falls back to the full history. Every further repo is measured at its HEAD
against its own SHA in its newest ledger, and may have no new commits.

It writes `<root>/<repo>-<tag>/ledger.json` and `diff.json`. It starts no agent
and lists no issues: the operator's `SCAN` line and `bounded_scan.py` come first.

Exit 0 written, 1 a preflight condition failed, 2 refused (usage, range, a
folder that could not be written, or a ledger that does not fit the schema).
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import code_numbers
import cuts
import ledger
import measure
import release_signals
import review_preflight

DEFAULT_ROOT = Path.home() / "Harmonic_Projects" / "reports" / "release-reviews"
THRESHOLDS = measure.FORGE / "tools" / "telemetry" / "views" / "thresholds.toml"
FORGE_NAME = "harmonic-forge"
_TAG = re.compile(r"^v(\d+)\.(\d+)\.0$")
BOOTSTRAP = ("no lower vX.Y.0 tag is an ancestor of {to}, and no earlier ledger covers {repo}: "
             "{start}put a ledger that covers {repo} under {root}")


class Refused(ValueError):
    """The run cannot start as asked (exit 2)."""


class Unresolved(ValueError):
    """A named range end or a ledger that does not read (a preflight FAIL)."""


@dataclass
class Range:
    repo: str
    path: Path
    tag: str | None
    start: str
    end: str
    kind: str
    commits: int


def _git(path: Path, *args: str) -> str | None:
    done = measure.run(["git", "-C", str(path), *args])
    return None if done.returncode else done.stdout.strip()


def _commit(path: Path, name: str) -> str:
    sha = _git(path, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{name}^{{commit}}")
    if not sha:
        raise Unresolved(f"{name} is not a commit in {path}")
    return sha


def slug(path: Path) -> str:
    url = _git(path, "remote", "get-url", "origin") or ""
    match = re.search(r"([^/:]+/[^/]+?)(?:\.git)?/?$", url)
    if not match:
        raise Refused(f"{path} is not a checkout with an origin remote")
    return match.group(1)


def lower_tag(path: Path, to: str) -> str | None:
    """The highest exact vX.Y.0 tag below `to`, in number order, that is its ancestor."""
    top = tuple(map(int, _TAG.match(to).groups()))
    listed = (_git(path, "tag", "--merged", to, "--list", "v*.*.0") or "").split()
    numbered = {tag: tuple(map(int, m.groups())) for tag in listed if (m := _TAG.match(tag))}
    below = {tag: number for tag, number in numbered.items() if number < top}
    return max(below, key=below.__getitem__, default=None)


def _earlier(path: Path, repo: str, end: str, past: list[ledger.Past]):
    """The newest ledger covering `repo` whose SHA is an ancestor of `end`."""
    return ledger.newest(past, repo, lambda entry: _git(
        path, "merge-base", "--is-ancestor", entry["sha"], end) is not None)


def resolve(path: Path, repo: str, to: str | None, start: str | None, past: list[ledger.Past],
            root: Path) -> Range:
    """The commits to review: the first repo's up to `to`, a further one's up to HEAD."""
    if to and not _TAG.match(to):
        raise Unresolved(f"--to {to!r} is not a vX.Y.0 tag")
    end = _commit(path, f"refs/tags/{to}" if to else "HEAD")
    if start:
        kind, first = "operator", _commit(path, start)
    elif to and (tag := lower_tag(path, to)):
        kind, first = "tag", _commit(path, f"refs/tags/{tag}")
    elif hit := _earlier(path, repo, end, past):
        kind, first = "ledger-sha", _commit(path, hit[1]["sha"])
    else:
        raise Refused(BOOTSTRAP.format(
            to=to or "HEAD", repo=repo, root=root, start="pass --from <tag-or-sha>, or " if to else ""))
    commits = int(_git(path, "rev-list", "--count", f"{first}..{end}") or 0)
    if to and not commits:
        raise Refused(f"{first[:12]}..{to} holds no commits: pass an earlier --from")
    return Range(repo, path, to, first, end, kind, commits)


def limits_from(path: Path) -> dict[str, float]:
    try:
        return ledger.flatten_thresholds(tomllib.loads(path.read_text(encoding="utf-8"))
                                         .get("release_review"))
    except (OSError, ValueError) as exc:
        raise Refused(f"thresholds file {path}: {exc}") from None


def _committed(path: Path, sha: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(_git(path, "show", "-s", "--format=%cI", sha))


def _new_release(one: Range, past: list[ledger.Past]) -> bool:
    """Is this the repo's highest release that any machine ledger records?"""
    def number(tag: str | None) -> tuple[int, ...]:
        return tuple(map(int, found.groups())) if (found := _TAG.match(tag or "")) else ()

    return bool(one.tag) and all(number(entry["tag"]) < number(one.tag) for review in past if review.rows is not None
                                 for entry in review.repos if entry["repo"] == one.repo)


def _code_and_checks(one: Range, head: str, hit: tuple[ledger.Past, dict] | None, past: list[ledger.Past],
                     start: datetime.datetime, end: datetime.datetime) -> list[dict]:
    """The rows that build on the repo's last machine ledger, `hit`."""
    earlier = {row["id"]: row for row in ledger.rows_of(hit[0] if hit else None, one.repo) or []}
    span = release_signals.Range(one.repo, start, end)
    return (code_numbers.rows(one.repo, one.path, head, hit[1]["measured_sha"] if hit else None, earlier)
            + release_signals.work(span)
            + release_signals.checks(span, one.path, head, earlier, _new_release(one, past)))


def measurements(ranges: list[Range], heads: dict[str, str], baselines: dict[str, tuple[ledger.Past, dict] | None],
                 past: list[ledger.Past], work: Path, now: datetime.datetime) -> list[dict]:
    rows = measure.state(now) + measure.clis(measure.FORGE)  # one machine, whichever repos are given
    for one in ranges:
        start, end = _committed(one.path, one.start), _committed(one.path, one.end)
        snapshot = review_preflight.bounded_scan.snapshot_path(one.repo, review_preflight.SCOPE)
        rows += (measure.issues(one.repo, snapshot, now) + measure.areas(one.repo, one.path, heads[one.repo])
                 + measure.reviews(one.repo, start, end)
                 + _code_and_checks(one, heads[one.repo], baselines[one.repo], past, start, end))
        if one.repo.endswith(f"/{FORGE_NAME}"):  # its rules, pins and scripts; hrse measures its own
            rows += (measure.rules(one.repo, one.path) + measure.pins(one.repo, one.path)
                     + measure.scripts(one.repo, one.path, work))
    return rows


def build(ranges: list[Range], past: list[ledger.Past], limits: dict[str, float],
          work: Path, now: datetime.datetime) -> None:
    """Measure, then write diff.json and ledger.json into `work`, a folder under the review root."""
    last = ledger.newest(past, None, machine=True)
    declined = cuts.load(work.parent / last[0].folder) if last else []  # the newest review holds them all
    heads = {one.repo: _commit(one.path, "HEAD") for one in ranges}  # read once: it can move during the run
    # Rows are measured now, whatever `--to` names, so the baseline is the last run and not the
    # nearest release: that keeps every decision on one line of ledgers.
    baselines = {one.repo: ledger.newest(past, one.repo, machine=True) for one in ranges}
    rows, repos, kept, compared = measurements(ranges, heads, baselines, past, work, now), [], [], {}
    for one in ranges:
        hit = baselines[one.repo]
        repos.append({"repo": one.repo, "sha": one.end, "measured_sha": heads[one.repo],
                      "tag": one.tag, "from": one.start, "boundary_kind": one.kind,
                      "review_date": now.isoformat(timespec="seconds"),
                      "previous": hit[0].folder if hit else None})
    baselines[ledger.HOST] = last
    for repo, hit in baselines.items():
        mine = [row for row in rows if row["repo"] == repo]
        previous = ledger.rows_of(hit[0] if hit else None, repo)
        ledger.carry(mine, previous)
        compared[repo] = ledger.diff_rows(mine, previous, limits)
        if "open" in compared[repo]:  # a baseline stays one
            compared[repo]["open"] = sorted({*compared[repo]["open"], *cuts.open_ids(declined, repo)})
        kept += mine
    written = {"schema": 1, "repos": repos, "rows": kept}
    ledger.check(written)
    if declined:
        cuts.save(work, declined)
    for name, content in ((ledger.DIFF, compared), (ledger.LEDGER, written)):
        (work / name).write_text(json.dumps(content, indent=1) + "\n", encoding="utf-8")


def install(work: Path, out: Path) -> None:
    """Move the finished files in, the ledger last: until it is there, the
    folder holds no review and a killed run does not block the next."""
    out.mkdir(exist_ok=True)
    names = sorted((p.name for p in work.iterdir()), key=lambda n: (n == ledger.LEDGER, n == ledger.DIFF))
    for name in names:
        if (out / name).is_dir():  # left by a killed run; only this tool makes it
            shutil.rmtree(out / name)
        os.replace(work / name, out / name)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--to", required=True, help="the release tag under review, in the first repo")
    parser.add_argument("--repo", action="append", type=Path, help="a checkout (default: this forge)")
    parser.add_argument("--from", dest="start", help="where the first repo's range starts")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="where the review folders are")
    parser.add_argument("--thresholds", type=Path, default=THRESHOLDS,
                        help="a TOML file with a [release_review] table (default: forge's own)")
    parser.add_argument("--family", default="opus", help="the Claude model family to check")
    parser.add_argument("--agents", type=int, default=0, help="agents the review will use")
    parser.add_argument("--preflight-only", action="store_true")
    return parser


def review(args: argparse.Namespace, now: datetime.datetime) -> int:
    root = args.root.expanduser().absolute()
    if _git(review_preflight.existing_parent(root), "rev-parse", "--is-inside-work-tree") == "true":
        raise Refused(f"--root {root} is inside a git work tree")
    limits = limits_from(args.thresholds)
    repos = [(slug(path), next((top for top in (path.resolve(), *path.resolve().parents)  # as git finds it
                                if (top / ".git").exists()), path.resolve()))
             for path in args.repo or [measure.FORGE]]
    if len(dict(repos)) != len(repos):
        raise Refused("a repo is given twice")
    name = repos[0][0].rpartition("/")[2]
    out = root / f"{'forge' if name == FORGE_NAME else name}-{args.to}"
    ranges, past, refused, failed, note = [], [], None, False, ""
    try:
        past = ledger.load_past(root, out.name)
        for index, (repo, path) in enumerate(repos):
            ranges.append(resolve(path, repo, None if index else args.to,
                                  None if index else args.start, past, root))
        note = "; ".join(f"{r.repo} {r.start[:12]}..{r.tag or r.end[:12]} ({r.kind}, "
                         f"{r.commits} commits)" for r in ranges)
    except Refused as exc:
        refused, failed, note = exc, True, str(exc)
    except (Unresolved, ledger.LedgerError) as exc:
        failed, note = True, str(exc)
    lines, passed = review_preflight.table(review_preflight.Facts(
        repos, root, out, args.family, args.agents, now, note, failed))
    print("\n".join(lines))
    if refused:
        raise refused
    if not passed:
        return 1
    if args.preflight_only:
        return 0
    for one in ranges:
        head = _commit(one.path, "HEAD")
        if head != one.end:
            print(f"note: {one.repo} is measured at {head[:12]}, not at {one.tag} ({one.end[:12]})")
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix=f".{out.name}-") as work:
        build(ranges, past, limits, Path(work), now)
        install(Path(work), out)
    print(f"wrote {out / ledger.LEDGER} and {ledger.DIFF}")
    return 0


def main(argv: list[str] | None = None, now: datetime.datetime | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return review(args, now or datetime.datetime.now(datetime.UTC))
    except (Refused, Unresolved, ledger.LedgerError, OSError) as exc:
        print(f"release-review: refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
