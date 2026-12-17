---
name: release
description: "Cut a forge 0.y.0 release in order: clean main, milestone empty (read by number), release branch, notes from the transaction log (with the consumer changes it carried), README/ROADMAP, check, the consumer check over every onboarded repo, PR, merge, annotated tag, the one-time boundary switch hand-off after the first tag, next milestone, milestone close, then the corpus refinement pass (one bounded scan under the operator's SCAN line). Use when the operator says to cut a forge release. Holds the push, merge and tag for the operator's word; never closes an issue."
---

# Release (forge)

Forge's variant of HRSE2's `release` skill (harmonic-forge#1768). Forge has no
`package.json` bump, no image publish and no restart, so those steps are
absent. Invocation: `release 0.y` names the release to cut; `<n>` below is its
milestone number and `0.<y+1>` the next release.

**Before each state-changing step, check its tool's flags** with `--help` or
`--dry-run`, and never from memory. A flag you cannot check is a step you do
not run.

## Holds

The **push, the merge and the tag** each stop and ask the operator for a go.
Nothing in this skill closes an issue: the milestone closes, issues do not. Never scan
issues: find an issue or a milestone by number or name only. The one exception
is step 16's refinement pass, which runs one `bounded_scan.py` call under the
operator's `SCAN F open-issues` line; scanning stays forbidden everywhere else
in this skill.

## Steps

1. **Clean and current:** `git switch main`, `git fetch origin`,
   `git merge --ff-only origin/main`; then require `HEAD == origin/main` and
   `git status --short` empty. Stop otherwise.
2. **Milestone empty, read by number:**
   `gh api repos/vitalharmony/harmonic-forge/milestones/<n> --jq '{title,open_issues,closed_issues,created_at}'`;
   require `open_issues == 0`. If issues remain open, stop and ask the
   operator. Move only issues the operator names by number,
   `gh issue edit <N> --repo vitalharmony/harmonic-forge --milestone <0.y+1|Later>`,
   then re-read the milestone. `0.<y+1>` is a destination only once it
   exists: if step 15's read finds no `0.<y+1>` milestone, run step 15's
   create command first, then move. Keep `created_at` for step 4.
3. **Branch:** edits on `main` are blocked, so cut the branch before editing
   anything: `git switch -c release/0.y.0`.
4. **Notes source, strictly before the tag:** later releases run the script
   directly,
   `python3 tools/transaction-log/transaction_log.py --project-root . --boundary version-minor:. --all --out <scratch path>`,
   the view since the prior `v0.y.0` tag. It reads no boundary from
   `mise.toml`, and with no reachable tag it raises rather than printing a
   shorter view. `--all` matters: the
   default caps at 40 entries, and a capped source reads identically to a
   complete one. **First release (no `v0.y.0` tag exists, so `version-minor`
   raises):** `recent:30` does not reach back far enough, so count the
   first-parent commits since the milestone's `created_at` from step 2,
   `N=$(git rev-list --first-parent --count --since=<created_at> HEAD)`, and
   run `python3 tools/transaction-log/transaction_log.py --project-root . --boundary recent:<N> --all --out <scratch path>`.
   Check the entries against the milestone's `closed_issues` and name any gap
   to the operator.
5. **Draft `release-notes/v0.y.0.md`:** a synthesis of that file, not a
   commit-by-commit dump: Highlights, Changes, Fixes, Platform and tooling,
   Migration notes, each item citing its issues, and the milestone's
   closed-issue count. Model it on the previous release's file once one
   exists. Add a **Consumer changes** section, printed from the same file by
   `python3 skills/release/consumer_check.py notes --log <scratch path>`: it
   reads each `harmonic-forge#N` the log names, by number, and lists the
   consumer issues (`hrse#3049`) that issue's body and comments reference.
   It reads nothing else: check every closed issue by number for other
   reference forms (`H3049`, an issue URL), and read each step-4 gap issue
   (in the milestone, not named by the log) the same way; add what you find
   by hand.
   Keep the section's "Unlinked entries" visible to the operator, and trim a
   listed issue only on the operator's word. The operator reads the draft
   before step 9.
6. **README and ROADMAP:** review `README.md` for accuracy against the
   release. In `docs/ROADMAP.md`, add the shipped line (date, notes path, issue
   counts) to the release's existing `## 0.y` section. Keep the section:
   `skills/sprint-plan/scripts/drift_check.py` reads milestones with
   `state=all` and fails on a milestone with no ROADMAP section. If
   `docs/ROADMAP.md` has no `## 0.<y+1>` section, add it here, so it lands
   with this release's commit before step 15 creates the milestone (a section
   with no milestone is report-only in the drift check).
7. **Gate:** `mise run check`; it must pass.
8. **Consumer check:** every onboarded repo in `projects.toml` reads forge
   live, so confirm each still verifies against this release:
   `python3 skills/release/consumer_check.py table`. It runs
   `sync_rules.py --verify --project <path>` and, where `.claude/effects.toml`
   exists, `tools/registry/effects.py validate --repo-root <path>` per repo,
   plus `tools/lane/check_installed_lane_sources.py` once, and prints one
   repo × check table of pass / fail / unreachable / n.a. A missing or
   unreadable checkout reads `unreachable`, never pass. Show every `fail` or
   `unreachable` row to the operator as a numbered finding before the push
   hold; the operator rules on each. The check edits no consumer repo and
   makes no network call, so a cross-account repo is read through its local
   checkout only. It runs only from the manifest's forge checkout (the one
   step 1 cleaned) and exits 2 from any other checkout or worktree.
9. **Commit:** `git add release-notes/v0.y.0.md README.md docs/ROADMAP.md`,
   then `git commit` on `release/0.y.0`.
10. **HOLD: push.** Ask the operator, and ask in the same hold for the number
   `<r>` of the release's tracking issue: an existing issue the operator names,
   never a `tooling-exception` one, never filed or closed by this skill. The
   merge gate denies a PR from a non-bot author whose branch and title name no
   issue (harmonic-forge#1436), and `release/0.y.0` names none, so the title
   must. Then `git push -u origin release/0.y.0` and open the PR with no
   closing keyword in the body:
   `gh api repos/vitalharmony/harmonic-forge/pulls -f title="Release v0.y.0 (harmonic-forge#<r>)" -f head=release/0.y.0 -f base=main -f body=<body> --jq .number`.
   Keep the printed number as `<pr>`; it is not the milestone number `<n>`.
11. **CI:** wait in the background for the PR's runs on its full
    40-character head SHA (the endpoint does not match an abbreviated one),
    `gh api "repos/vitalharmony/harmonic-forge/actions/runs?head_sha=<sha>" --jq '.workflow_runs[] | {name,status,conclusion}'`.
    Require at least one run, and every run `status` `completed` with
    `conclusion` `success`. An empty run list counts as pending: a commit with
    no check runs is not a pass (`rules/testing-gate.md:412-413`). Never merge
    on red or pending.
12. **HOLD: merge.** Ask the operator. Squash merge, pinning the head so a
    moved branch cannot slip in:
    `gh api -X PUT repos/vitalharmony/harmonic-forge/pulls/<pr>/merge -f merge_method=squash -f sha=<head sha>`.
    The response's `.sha` is the merge commit. A batch-merge authorization is
    the operator's to mint.
13. **HOLD: tag.** Ask the operator. The merge happened on GitHub, so
    `git fetch origin` first. Annotated tag on the full merge SHA:
    `git tag -a v0.y.0 <merge sha> -m "v0.y.0"`, then `git push origin v0.y.0`.
14. **One-time boundary switch (first release only, after the tag exists):**
    a hand-off; this skill does not make the change. `mise.toml:297` passes
    `--boundary recent:30`, and from now on it must pass
    `--boundary version-minor:.`. No settings file or its snapshot carries a
    boundary since harmonic-forge#1777 removed the `transaction_log_context`
    entries, so `mise.toml:297` is the only site. Name harmonic-forge#1913 to
    the operator as the issue that lands it, through its own Tooling Exception
    flow. Before the tag, `version-minor` raises
    (`tools/transaction-log/transaction_log.py:22-23`), so #1913 cannot land
    earlier.
15. **Next milestone, then close:** read the next milestone by name,
    `gh api repos/vitalharmony/harmonic-forge/milestones --jq '.[] | select(.title=="0.<y+1>") | .number'`.
    Create it only if absent,
    `gh api repos/vitalharmony/harmonic-forge/milestones -f title=0.<y+1>`;
    its `## 0.<y+1>` ROADMAP section already landed in step 6. Both come
    **before** closing the released one. Immediately before the close,
    re-read the released milestone by number with step 2's command,
    `gh api repos/vitalharmony/harmonic-forge/milestones/<n> --jq '{title,open_issues,closed_issues,created_at}'`,
    and require `open_issues == 0`; if an issue arrived since step 2, stop and
    ask the operator. Then close it:
    `gh api -X PATCH repos/vitalharmony/harmonic-forge/milestones/<n> -f state=closed`.
    Then confirm the lanes' current release moved: forge's
    `active_milestones` is `["@current-release"]`, the lowest open release
    milestone, so
    `gh api repos/vitalharmony/harmonic-forge/milestones --jq '[.[].title]' | python3 -c 'import sys,json; sys.path.insert(0,"tools/gh"); import release_milestone as r; print(r.current_release(json.load(sys.stdin)))'`
    must print `0.<y+1>`.
16. **Refinement pass (after the milestone close; never blocks the tag):**
    the tag and the milestone close are already done, so nothing here can
    hold the release. One pass measures the corpus and proposes reductions
    and justified adoptions, so the measures trend to zero. Until the
    follow-on skill ships it is this by-hand checklist:
    1. Ask the operator for one `SCAN F open-issues: <reason>` line. Under
       it, run exactly one unprojected scan:
       `python3 tools/gh/bounded_scan.py --repo F --scope open-issues`.
    2. It prints the snapshot's path, and it overwrites that snapshot in
       place, so copy it into
       `~/Harmonic_Projects/reports/release-reviews/forge-v0.y.0/` (create
       the folder). Write `ledger.json` there in harmonic-forge#1788's
       shape: `{repo, sha, tag, boundary_kind, review date}`, then one row
       per measure.
    3. Compute the eight measures, each net of the operator's keep rulings:
       duplicate issues; milestone inversions, from native `blocked_by`
       edges; held issues in the **next** release (the closing one is
       empty); issues in the next release with no posted handoff; `Later`
       items older than 3 releases (on forge's first close, report age in
       days, since no earlier tag exists); near-duplicate directive
       sections; restated rules,
       `python3 tools/rules/query_rules.py --duplicates`; and memory
       DUP/FOLD counts, `python3 tools/memory/memory_triage.py --counts`.
       List contradictions and stale text as proposals, never as counts.
    4. Write a short report next to the ledger. In chat, give the operator
       a numbered decision list, any measure that rose since the last close
       first. Allowed proposals: close as duplicate, fold, cut, the smallest
       milestone move that fixes an inversion, merge directive text, or
       adopt; at most 10 reductions. Nothing goes into the release notes or
       onto the board.

    A pass skipped here may run later against the copied snapshot, reported
    as "late", with no rescan.
17. **Back to main:** `git switch main`, `git fetch origin`,
    `git merge --ff-only origin/main`, delete the local release branch
    (`git branch -d release/0.y.0`), and confirm `git status --short` is empty.
