---
name: release
description: "Cut a forge 0.y.0 release in order: clean main, milestone empty (read by number), release branch, notes from the transaction log, README/ROADMAP, check, PR, merge, annotated tag, the one-time boundary switch after the first tag, next milestone, milestone close. Use when the operator says to cut a forge release. Holds the push, merge and tag for the operator's word; never closes an issue."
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
So do the push and the merge of step 13's boundary switch. Nothing in this
skill closes an issue: the milestone closes, issues do not. Never scan
issues: find an issue or a milestone by number or name only.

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
   exists: if step 14's read finds no `0.<y+1>` milestone, run step 14's
   create command first, then move. Keep `created_at` for step 4.
3. **Branch:** edits on `main` are blocked, so cut the branch before editing
   anything: `git switch -c release/0.y.0`.
4. **Notes source, strictly before the boundary moves:** later releases run
   `mise run transaction-log -- --all --out <scratch path>`, the
   `version-minor:.` view since the prior `v0.y.0` tag. `--all` matters: the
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
   exists. The operator reads the draft before step 8.
6. **README and ROADMAP:** review `README.md` for accuracy against the
   release. In `docs/ROADMAP.md`, add the shipped line (date, notes path, issue
   counts) to the release's existing `## 0.y` section. Keep the section:
   `skills/sprint-plan/scripts/drift_check.py` reads milestones with
   `state=all` and fails on a milestone with no ROADMAP section. If
   `docs/ROADMAP.md` has no `## 0.<y+1>` section, add it here, so it lands
   with this release's commit before step 14 creates the milestone (a section
   with no milestone is report-only in the drift check).
7. **Gate:** `mise run check`; it must pass.
8. **Commit:** `git add release-notes/v0.y.0.md README.md docs/ROADMAP.md`,
   then `git commit` on `release/0.y.0`.
9. **HOLD: push.** Ask the operator. Then `git push -u origin release/0.y.0`
   and open the PR with no closing keyword in the body:
   `gh api repos/vitalharmony/harmonic-forge/pulls -f title="Release v0.y.0" -f head=release/0.y.0 -f base=main -f body=<body> --jq .number`.
   Keep the printed number as `<pr>`; it is not the milestone number `<n>`.
10. **CI:** wait in the background for the PR's runs,
    `gh api "repos/vitalharmony/harmonic-forge/actions/runs?head_sha=<sha>" --jq '.workflow_runs[] | {name,status,conclusion}'`.
    Never merge on red or pending.
11. **HOLD: merge.** Ask the operator. Squash merge, pinning the head so a
    moved branch cannot slip in:
    `gh api -X PUT repos/vitalharmony/harmonic-forge/pulls/<pr>/merge -f merge_method=squash -f sha=<head sha>`.
    The response's `.sha` is the merge commit. A batch-merge authorization is
    the operator's to mint.
12. **HOLD: tag.** Ask the operator. The merge happened on GitHub, so
    `git fetch origin` first. Annotated tag on the full merge SHA:
    `git tag -a v0.y.0 <merge sha> -m "v0.y.0"`, then `git push origin v0.y.0`.
13. **One-time boundary switch (first release only, after the tag exists):**
    under harmonic-forge#1913. The tag is on the squash commit on
    `origin/main`, which neither `release/0.y.0` nor the local `main`
    reaches, so branch from it: `git fetch origin`, then
    `git switch -c chore/1913-boundary origin/main`. Change `mise.toml:297`
    from `--boundary recent:30` to `--boundary version-minor:.`, then confirm
    `mise run transaction-log` prints "since the 0.y.0 bump". Commit it:
    `git add mise.toml`, then `git commit` on `chore/1913-boundary`. **HOLD** its push
    and its merge for the operator's word, as in steps 9 and 11, with this
    branch's own commands: `git push -u origin chore/1913-boundary`, open its
    PR with `-f head=chore/1913-boundary` and keep the number as `<pr2>`, wait
    for CI as in step 10, then merge `pulls/<pr2>/merge` pinned to its head
    SHA. Before the
    tag, `version-minor` raises (`tools/transaction-log/transaction_log.py:22-23`),
    so this order is fixed. No settings file carries a boundary since
    harmonic-forge#1777 removed the `transaction_log_context` entries, so
    `mise.toml:297` is the only site.
14. **Next milestone, then close:** read the next milestone by name,
    `gh api repos/vitalharmony/harmonic-forge/milestones --jq '.[] | select(.title=="0.<y+1>") | .number'`.
    Create it only if absent,
    `gh api repos/vitalharmony/harmonic-forge/milestones -f title=0.<y+1>`;
    its `## 0.<y+1>` ROADMAP section already landed in step 6. Both come
    **before** closing the released one:
    `gh api -X PATCH repos/vitalharmony/harmonic-forge/milestones/<n> -f state=closed`.
    Then confirm the lanes' current release moved: forge's
    `active_milestones` is `["@current-release"]`, the lowest open release
    milestone, so
    `gh api repos/vitalharmony/harmonic-forge/milestones --jq '[.[].title]' | python3 -c 'import sys,json; sys.path.insert(0,"tools/gh"); import release_milestone as r; print(r.current_release(json.load(sys.stdin)))'`
    must print `0.<y+1>`.
15. **Back to main:** `git switch main`, `git fetch origin`,
    `git merge --ff-only origin/main`, delete the local release branch
    (`git branch -d release/0.y.0`), and confirm `git status --short` is empty.
