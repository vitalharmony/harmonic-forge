"""gh_issue.py's milestone reads: open milestones, release lines, what counts as parking."""

import gh_issue_common


def fetch_milestones(repo: str) -> dict[str, int]:
    """{title: number} for every open milestone on `repo`, or {} if it uses none.

    harmonic-forge#283 NC1: a failed query fails LOUD (SystemExit), never
    silently as an empty dict. An auth/network error must not be
    indistinguishable from "this repo genuinely has no milestones" — that
    would quietly make --milestone optional exactly when the check matters.
    """
    result = gh_issue_common._run(
        ["gh", "api", f"repos/{repo}/milestones", "-X", "GET", "-f", "state=open",
         "--jq", ".[] | [.title, .number] | @tsv"],
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(
            f"[GH] cannot read milestones for {repo}: {result.stderr.strip()}\n"
            "[GH] refusing to file — a milestone query failure must not be "
            "mistaken for a repo that has none (harmonic-forge#283)."
        )
    milestones: dict[str, int] = {}
    for line in result.stdout.splitlines():
        if "\t" not in line:
            continue
        title, number = line.rsplit("\t", 1)
        milestones[title.strip()] = int(number)
    return milestones


def release_lines(repo: str, titles) -> str:
    """The open releases of `repo`, lowest first, one `title: thesis` per line
    (harmonic-forge#2151). The thesis is the milestone's own description. If it
    cannot be read, the title stands alone: this only words a refusal."""
    from release_milestone import is_release_title, release_key
    result = gh_issue_common._run(
        ["gh", "api", f"repos/{repo}/milestones", "-X", "GET", "-f", "state=open",
         "--jq", '.[] | [.title, .description // ""] | @tsv'],
        check=False,
    )
    # Only a newline ends a line: a description may hold U+2028, which `splitlines` also splits at.
    lines = result.stdout.split("\n") if result.returncode == 0 else []
    theses = dict(line.split("\t", 1) for line in lines if "\t" in line)
    return "\n".join(
        f"{title}: {theses[title]}" if theses.get(title) else title
        for title in sorted(filter(is_release_title, titles), key=release_key))


def repo_filters_milestones(repo: str) -> bool:
    """harmonic-forge#1749: True when the belt filters `repo`'s candidates by
    milestone, i.e. its projects.toml entry carries a non-empty
    `active_milestones` (`watch_lane_posts._active_milestones`). Without it a
    posted handoff is queued at once, so a parked handoff is refused. An
    unreadable manifest is False: refuse rather than assume a filter."""
    from manifest import load
    try:
        projects = load()
    except Exception:
        return False
    return any(p.repo and p.repo.lower() == repo.strip().lower() and p.active_milestones
               for p in projects)


def parked_reason_refusal(reason: str) -> str | None:
    """Why `--parked-with-handoff REASON` cannot become the handoff's
    `--milestone-ack`, or None (harmonic-forge#1749): blank, a newline, or the
    reserved l1-post marker `l1_post.py` refuses in a milestone ack."""
    from l1_post import RESERVED_MARKER
    if not reason.strip():
        return "--parked-with-handoff needs a non-empty reason"
    if "\n" in reason or "\r" in reason:
        return "--parked-with-handoff takes a one-line reason"
    if RESERVED_MARKER in reason:
        return "--parked-with-handoff may not carry the reserved l1-post marker"
    return None


def is_parking_milestone(milestone: str, titles) -> bool:
    """harmonic-forge#1382: a parking milestone is an open one that is not
    the current release -- R-0404 refuses a handoff for it, so a filing into it
    may not owe one. Only called inside the `if milestones:` branch: a repo with
    no open milestones has no parking one. Lazy import: l1_post owns the
    current-release definition."""
    from l1_post import current_release_milestone
    return milestone != current_release_milestone(list(titles))
