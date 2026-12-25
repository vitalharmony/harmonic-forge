---
name: release
description: "Cut a forge 0.y.0 release in order: clean main, milestone empty (read by number), release branch, notes from the transaction log (with the consumer changes it carried), README/ROADMAP, check, the consumer check over every onboarded repo, PR, merge, annotated tag, the installed check, next milestone, milestone close, the corpus refinement pass, then the proposals that open the next release. Runs two bounded scans, each under its own SCAN line from the operator. Use when the operator says to cut a forge release. Holds the push, merge and tag for the operator's word; never closes an issue."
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
issues: find an issue or a milestone by number or name only. There are exactly
two exceptions, each one `bounded_scan.py` call under its own operator line:
step 4's notes source (`SCAN F milestone=<n>:closed`) and step 16's refinement
pass (`SCAN F open-issues`). Scanning stays forbidden everywhere else in this
skill.

## Steps

1. **Clean and current:** `git switch main`, `git fetch origin`,
   `git merge --ff-only origin/main`; then require `HEAD == origin/main` and
   `git status --short` empty. Stop otherwise.
2. **Milestone empty, read by number:**
   `gh api repos/vitalharmony/harmonic-forge/milestones/<n> --jq '{title,open_issues,closed_issues}'`;
   require `open_issues == 0`. If issues remain open, stop and ask the
   operator. Move only issues the operator names by number,
   `gh issue edit <N> --repo vitalharmony/harmonic-forge --milestone <0.y+1|Later>`,
   then re-read the milestone. `0.<y+1>` is a destination only once it
   exists: if step 15's read finds no `0.<y+1>` milestone, run step 15's
   create command first, then move.
   Then ask the operator for the release's tracking issue `<r>`, and suggest
   the next release's epic. It is an existing issue, never filed or closed by
   this skill. The merge gate denies a PR from a non-bot author whose branch
   and title name no issue (harmonic-forge#1436), and `release/0.y.0` names
   none, so the PR title must. Check it before any release work starts:
   `gh api repos/vitalharmony/harmonic-forge/issues/<r> --jq '{title,state,milestone:.milestone.title,labels:[.labels[].name]}'`
   must show it open, not in the milestone being closed, and without the
   `tooling-exception` label.
3. **Branch, in its own worktree:**
   `git worktree add --no-track ~/Harmonic_Projects/.worktrees/harmonic-forge-release-0.y.0 -b release/0.y.0 main`.
   Cut it from the live `main`, which step 4's log reads, never `origin/main`.
   Every edit, the gate, the commit and the push run in that worktree. The live
   checkout stays on `main` throughout: every lane reads forge from it, and the
   belt watcher stops when it leaves `main`.
4. **Notes source, strictly before the tag:** run the script directly,
   `python3 tools/transaction-log/transaction_log.py --project-root . --boundary version-minor:. --all --out <scratch path>`,
   the view since the prior `v0.y.0` tag. It reads no boundary from
   `mise.toml`, and with no reachable tag it raises rather than printing a
   shorter view. `--all` matters: the default caps at 40 entries, and a capped
   source reads identically to a complete one.
   Then ask the operator for one `SCAN F milestone=<n>:closed: <reason>` line.
   Under it, run exactly one scan:
   `python3 tools/gh/bounded_scan.py --repo F --scope milestone=<n>:closed`.
   It prints the snapshot's path, and exits 0 even when the list was cut off:
   drop every item that carries `pull_request`, and if the snapshot's
   `truncated` is true or no issue is left, stop and ask the operator.
   Reconcile the issues with the log, and name each gap to the operator.
5. **Draft `release-notes/v0.y.0.md`:** a synthesis of that file, not a
   commit-by-commit dump: Highlights, Changes, Fixes, Platform and tooling,
   Migration notes, each item citing its issues, and one issue count for
   each `state_reason` in step 4's snapshot (`completed`, `not_planned`,
   `duplicate`), which must add up to its items that are not pull requests.
   Model it on the previous release's file. Add a
   **Consumer changes** section, printed from the same file by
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
   release. In `docs/ROADMAP.md`, add the shipped line (date, notes path, and
   the same issue counts as the notes) to the release's existing `## 0.y`
   section. Keep the section:
   `skills/sprint-plan/scripts/drift_check.py` reads milestones with
   `state=all` and fails on a milestone with no ROADMAP section. If
   `docs/ROADMAP.md` has no `## 0.<y+1>` section, add it here, so it lands
   with this release's commit before step 15 creates the milestone (a section
   with no milestone is report-only in the drift check).
7. **Gate:** `mise run check`, in the release worktree; it must pass.
8. **Consumer check, from the live checkout:** every onboarded repo in
   `projects.toml` reads forge live, so confirm each still verifies against this release:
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
   then `git commit`, in the release worktree.
10. **HOLD: push.** First prove that the notes cover all of `main`:
   `git fetch origin`, then
   `git merge-base --is-ancestor origin/main release/0.y.0` must exit 0. If it
   does not, correct the notes first and take `main` in last, so a remedy that
   stops partway still fails this check. A resumed session starts the remedy
   again from here: it never takes `<notes sha>` from a `main` it did not log.
   Fast-forward the live checkout, keep its `git rev-parse main` as
   `<notes sha>`, and rerun step 4's log there.
   Read each new issue by number, correct the notes, the counts and the
   ROADMAP line, and commit them as in step 9. Only then, in the release
   worktree, `git merge <notes sha>`, and start again at step 7.
   Ask the operator. Then, in the release worktree,
   `git push -u origin release/0.y.0` and open the PR with no closing keyword
   in the body:
   `gh pr create --repo vitalharmony/harmonic-forge --base main --head release/0.y.0 --title "Release v0.y.0 (harmonic-forge#<r>)" --body-file <file>`.
   Keep the last path segment of the URL it prints as `<pr>`; it is not the
   milestone number `<n>`. In a `LANE=1` session the merge report follows
   (harmonic-forge#2134). Rerun it after CI with
   `python3 tools/hooks/batch_preflight.py --key F<r>`, and clear anything it
   names before the merge hold.
11. **CI:** wait in the background for the PR's runs on its full
    40-character head SHA (the endpoint does not match an abbreviated one),
    `gh api "repos/vitalharmony/harmonic-forge/actions/runs?head_sha=<sha>" --jq '.workflow_runs[] | {name,status,conclusion}'`.
    Require at least one run, and every run `status` `completed` with
    `conclusion` `success`. An empty run list counts as pending: a commit with
    no check runs is not a pass (`rules/testing-gate.md:412-413`). Never merge
    on red or pending.
12. **HOLD: merge.** Ask the operator, and say that nothing else merges to
    forge `main` from that go until step 14 is done. After the go, run
    `git fetch origin` and
    `git merge-base --is-ancestor origin/main <40-hex sha>`, on the PR head
    step 11 checked and never on the local branch. If it does not exit 0, do
    not merge: do what step 10 says for that case; its push updates the open
    PR. Otherwise squash merge, pinning the head so a moved branch cannot
    slip in, alone in its own Bash call:
    `gh pr merge <pr> -R vitalharmony/harmonic-forge --squash --match-head-commit <40-hex sha>`.
    Then read the merge commit:
    `gh pr view <pr> -R vitalharmony/harmonic-forge --json mergeCommit --jq .mergeCommit.oid`.
    A batch-merge authorization is the operator's to mint.
13. **HOLD: tag.** Ask the operator. The merge happened on GitHub, so
    `git fetch origin` first. Then
    `git merge-base --is-ancestor <merge sha>^ <40-hex sha>`, on the head
    step 12 merged, must exit 0. If it does not, something merged just before
    the release: do not tag, and ask the operator. Annotated tag on the full merge SHA:
    `git tag -a v0.y.0 <merge sha> -m "v0.y.0"`, then `git push origin v0.y.0`.
14. **Verify installed, before anything else merges:** in the live checkout,
    `git fetch origin --tags`, then `git merge --ff-only origin/main`. Then
    `git ls-remote --exit-code --tags origin v0.y.0` must exit 0 (exit 2
    means the tag never reached GitHub: go back to step 13's push; on any other
    exit, stop and ask the operator),
    `git describe --tags --exact-match` must print `v0.y.0`,
    `git status --short` must be empty, and
    `python3 tools/lane/check_installed_lane_sources.py --expected-root tools/lane`
    must exit 0. Without that flag the check only shows that the launchers
    agree with each other. Post all four outputs on `<r>` with
    `mise run lane-comment`, first with `--dry-run`, then the same line without
    it. If something merged first, never move the tag: report it and let the
    operator rule on what counts as installed.
15. **Next milestone, then close:** read the next milestone by name,
    `gh api repos/vitalharmony/harmonic-forge/milestones --jq '.[] | select(.title=="0.<y+1>") | .number'`.
    Create it only if absent,
    `gh api repos/vitalharmony/harmonic-forge/milestones -f title=0.<y+1>`;
    its `## 0.<y+1>` ROADMAP section already landed in step 6. Both come
    **before** closing the released one. Immediately before the close,
    re-read the released milestone by number with step 2's command,
    `gh api repos/vitalharmony/harmonic-forge/milestones/<n> --jq '{title,open_issues,closed_issues}'`,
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
    2. It prints the snapshot's path. If the snapshot's `truncated` is true or
       it holds no items, stop this pass and ask the operator. The scan
       overwrites that snapshot in place, so copy it into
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
    5. Review `Later` from the same snapshot (`docs/ROADMAP.md`, Parking):
       list each `Later` item whose trigger has passed or whose reason no
       longer holds, as proposals for the operator to rule on.

    A pass skipped here may run later against the copied snapshot, reported
    as "late", with no rescan.
17. **Open the next release:** two proposals. The operator rules on both, and
    nothing is moved or filed without that.
    1. Committed core: ask the operator for the closed release's
       committed-core issue numbers, and count those with `state_reason`
       `completed` in step 4's snapshot. Propose a core of that size, never
       above 11, for each remaining planned release.
    2. What this close or tag releases. Recorded deferrals: the forge files
       in `~/.claude/state/belt/candidates/deferrals/` name the issue and not
       the trigger, so read each issue's deferral comment by number. Parked
       handoffs: the `0.<y+1>` items in step 16's snapshot, each read by
       number.
18. **Back to main:** in the live checkout, `git fetch origin`,
    `git merge --ff-only origin/main`, and confirm it is on `main` with
    `git status --short` empty. Then
    `git worktree remove ~/Harmonic_Projects/.worktrees/harmonic-forge-release-0.y.0`
    and `git branch -d release/0.y.0`. If git says the branch is not fully
    merged (its remote branch is deleted at the merge), confirm the PR merged,
    then ask the operator for the forced delete or leave the branch.
