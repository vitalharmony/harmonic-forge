---
name: release
description: "Cut a forge 0.y.0 release in order: clean main, milestone empty (read by number), release branch, notes from the transaction log (with the consumer changes it carried), README/ROADMAP, check, the consumer check over every onboarded repo, PR, merge, annotated tag, the installed check, next milestone, milestone close, the corpus refinement pass, then the proposals that open the next release. Runs two bounded scans, each under its own SCAN line from the operator. Use when the operator says to cut a forge release. Typing `/release 0.y` approves the push, merge and tag; the skill asks for what it needs once, at the start, can resume after a clear, and never closes an issue."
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

**`/release 0.y`, typed by the operator, is the go for the push, the merge and
the tag**, also in a session that resumes the release. Never ask for any of them
again. The skill stops only where a step says to stop and ask: the notes review,
a failed check, or a ruling a step needs.
Nothing in this skill closes an issue: the milestone closes, issues do not. Never scan
issues: find an issue or a milestone by number or name only. There are exactly
two exceptions, each one `bounded_scan.py` call under its own operator line:
step 4's notes source (`SCAN F milestone=<n>:closed`) and step 16's refinement
pass (`SCAN F open-issues`). Scanning stays forbidden everywhere else in this
skill.

## Record and resuming

The release's record is
`~/Harmonic_Projects/reports/release-reviews/forge-v0.y.0/release.md` (create the
folder). After every step, write the last step finished, the operator's
`/release` line, and each value it produced: `<n>`, `<r>`, the closed count, the
worktree, `<notes sha>`, `<pr>`, the head SHA and the merge SHA. Keep the
transaction log and a copy of each snapshot in the same folder.

To resume after a clear, read the record, then check the worktree, the PR, the
tag on `origin` and the milestone live, and continue at the first step not done.
Live state wins over the record, but a closed milestone does not finish its step:
that step is done only when the record shows no open publish. A check or CI result counts only for the head
SHA it ran on. The push step's remedy for a moved `main` always starts again from
its beginning. Ask again only for a `SCAN` or `BATCH` line that has lapsed, or for
a `SCAN` line typed in another session.

## Steps

1. **Clean and current:** `git switch main`, `git fetch origin`,
   `git merge --ff-only origin/main`; then require `HEAD == origin/main` and
   `git status --short` empty. Stop otherwise. From here until step 14 is done,
   merge nothing else to forge `main`, or the live checkout ends up past the tag.
2. **Milestone empty, read by number:**
   `gh api repos/vitalharmony/harmonic-forge/milestones/<n> --jq '{title,open_issues,closed_issues}'`;
   require `open_issues == 0`. If issues remain open, stop and ask the
   operator. Move only issues the operator names by number,
   `gh issue edit <N> --repo vitalharmony/harmonic-forge --milestone <0.y+1|Later>`,
   then re-read the milestone. `0.<y+1>` is a destination only once it
   exists: if step 15's read finds no `0.<y+1>` milestone, run step 15's
   create command first, then move.
   Then choose the release's tracking issue `<r>`: suggest the next release's
   epic. It is an existing issue, never filed or closed by this skill. The merge
   gate denies a PR from a non-bot author whose branch and title name no issue
   (harmonic-forge#1436), and `release/0.y.0` names none, so the PR title must.
   Check it before any release work starts:
   `gh api repos/vitalharmony/harmonic-forge/issues/<r> --jq '{title,state,milestone:.milestone.title,labels:[.labels[].name]}'`
   must show it open, not in the milestone being closed, and without the
   `tooling-exception` label. The route guard can also refuse the merge, so
   `python3 -c 'import sys; sys.path.insert(0,"tools/routing"); import route_store as s; print(sorted({int(e["attrs"]["path"]) for e in s.load("vitalharmony/harmonic-forge#<r>")}))'`
   must print `[]` or `[1]`. It lists every route recorded for the issue: the guard
   can compare against an older one that `route show` does not print. If either
   read fails, suggest another issue.
   Then ask the operator for everything at once, in one message, each line in its
   own block because each counts only as the first line of its own message:
   - `SCAN F milestone=<n>:closed: <reason>`
   - `SCAN F open-issues: <reason>`
   - `BATCH F<r>`, filled in with the checked issue

   The merge gate does not read chat: without the `BATCH` line the merge waits on
   a prompt. If the operator names another issue, check it the same way before
   showing its `BATCH` line. A `SCAN` line lasts two hours and only in the session
   it was typed in; a `BATCH` line lasts twelve hours. Ask again only for one that
   has lapsed.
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
   Read the milestone again and keep its `closed_issues` as the closed count.
   Then, under the operator's `SCAN F milestone=<n>:closed` line, run exactly one
   scan:
   `python3 tools/gh/bounded_scan.py --repo F --scope milestone=<n>:closed`.
   It prints the snapshot's path, and exits 0 even when the list was cut off.
   The issues are in `pages[].items[]`; there is no top-level `items`:
   drop every item that carries `pull_request`, and if the snapshot's
   `truncated` is true or no issue is left, stop and ask the operator.
   All its items, pull requests included, must number the closed count. If they do
   not, the script served a saved snapshot, which it does for 15 minutes: once
   those have passed, read the count and scan again. If they still differ, stop and
   ask the operator.
   Reconcile the issues with the log. If there is a gap, stop and ask the
   operator about each one.
5. **Draft `release-notes/v0.y.0.md`:** a synthesis of that file, not a
   commit-by-commit dump: Highlights, Changes, Fixes, Platform and tooling,
   Migration notes, each item citing its issues, and one issue count for
   each `state_reason` in step 4's snapshot (`completed`, `not_planned`,
   `duplicate`), which must add up to its items that are not pull requests.
   Model it on the previous release's file. Add a
   **Consumer changes** section, printed from the same file by
   `python3 skills/release/consumer_check.py notes --log <scratch path>`, run in
   the background with its output to a file (it can outlast the default command
   limit): it reads each `harmonic-forge#N` the log names, by number, and lists the
   consumer issues (`hrse#3049`) that issue's body and comments reference.
   It reads nothing else: check every closed issue by number for other
   reference forms (`H3049`, an issue URL), and read each step-4 gap issue
   (in the milestone, not named by the log) the same way; add what you find
   by hand.
   Keep the section's "Unlinked entries" visible to the operator, and trim a
   listed issue only on the operator's word. Then stop and ask: the operator
   reads the draft before step 9.
6. **README and ROADMAP:** review `README.md` for accuracy against the
   release. In `docs/ROADMAP.md`, add the shipped line (date, notes path, and
   the same issue counts as the notes) to the release's existing `## 0.y`
   section. Keep the section:
   `skills/sprint-plan/scripts/drift_check.py` reads milestones with
   `state=all` and fails on a milestone with no ROADMAP section. If
   `docs/ROADMAP.md` has no `## 0.<y+1>` section, add it here, so it lands
   with this release's commit before step 15 creates the milestone (a section
   with no milestone is report-only in the drift check).
7. **Gate:** in the release worktree, in the background with its output to a
   file; it must pass. Edit nothing in the worktree while it runs.
   Run `mise run local-check` only when both hold: `git status --short` and
   `git diff --name-only origin/main...HEAD` together list nothing but
   `release-notes/v0.y.0.md`, `README.md` and `docs/ROADMAP.md`; and main's CI,
   read as in step 11 on the SHA `git merge-base HEAD origin/main` prints, is
   green. Otherwise run `mise run check`.
8. **Consumer check, from the live checkout:** every onboarded repo in
   `projects.toml` reads forge live, so confirm each still verifies against this release:
   `python3 skills/release/consumer_check.py table`. It runs
   `sync_rules.py --verify --project <path>` and, where `.claude/effects.toml`
   exists, `tools/registry/effects.py validate --repo-root <path>` per repo,
   plus `tools/lane/check_installed_lane_sources.py` once, and prints one
   repo × check table of pass / fail / unreachable / n.a. A missing or
   unreadable checkout reads `unreachable`, never pass. Show every `fail` or
   `unreachable` row to the operator as a numbered finding, then stop and ask for
   a ruling on each. If it exits 2 or prints no table, it checked nothing: stop and
   ask the operator. The check edits no consumer repo and
   makes no network call, so a cross-account repo is read through its local
   checkout only. It runs only from the manifest's forge checkout (the one
   step 1 cleaned) and exits 2 from any other checkout or worktree.
9. **Commit:** `git add release-notes/v0.y.0.md README.md docs/ROADMAP.md`,
   then write the message to a file and run `git commit -F <file>`, in the release
   worktree. A multi-line `-m` is refused. If a restart from the gate leaves
   nothing to commit, go on to the push.
10. **Push.** First prove that the notes cover all of `main`:
   `git fetch origin`, then
   `git merge-base --is-ancestor origin/main release/0.y.0` must exit 0. If it
   does not, correct the notes first and take `main` in last, so a remedy that
   stops partway still fails this check. A resumed session starts the remedy
   again from here: it never takes `<notes sha>` from a `main` it did not log.
   Fast-forward the live checkout, keep its `git rev-parse main` as
   `<notes sha>`, and rerun step 4's log there.
   Read each new issue by number, correct the notes, the counts and the
   ROADMAP line, stop and ask the operator to read what changed, and commit them as
   in step 9. Only then, in the release
   worktree, `git merge <notes sha>`, and start again at step 7.
   Then re-read the milestone. If `closed_issues` is no longer the closed count,
   stop and ask the operator which issue it was, correct the notes, the counts and
   the ROADMAP line, stop and ask the operator to read what changed, commit them, keep the new count, and run the gate again.
   Then, in the release worktree,
   `git push -u origin release/0.y.0` and open the PR with no closing keyword
   in the body:
   `gh pr create --repo vitalharmony/harmonic-forge --base main --head release/0.y.0 --title "Release v0.y.0 (harmonic-forge#<r>)" --body-file <file>`.
   Keep the last path segment of the URL it prints as `<pr>`; it is not the
   milestone number `<n>`. In a `LANE=1` session a merge report follows
   (harmonic-forge#2134), but it has no line about `BATCH`. Right after the PR opens,
   and again after CI, run
   `python3 tools/hooks/batch_preflight.py --key F<r>`, and clear anything it
   names before the merge. If it says `no live BATCH` or `no live authorization`,
   tell the operator at once, with the filled-in `BATCH F<r>` line; never wait for
   the merge.
11. **CI:** wait in the background with
    `timeout 2400 gh pr checks <pr> --repo vitalharmony/harmonic-forge --watch --interval 30`
    (a bare polling loop is refused). Then read the PR's runs on its full
    40-character head SHA (the endpoint does not match an abbreviated one),
    `gh api "repos/vitalharmony/harmonic-forge/actions/runs?head_sha=<sha>" --jq '.workflow_runs[] | {name,status,conclusion}'`.
    Require at least one run, and every run `status` `completed` with
    `conclusion` `success`. An empty run list counts as pending: a commit with
    no check runs is not a pass (`rules/testing-gate.md:412-413`). Never merge
    on red or pending.
12. **Merge.** Re-read the milestone. If `closed_issues` is no longer the closed
    count, do not merge: correct the notes as the push step says, push again, and
    go back to the CI step for the new head. Otherwise run `git fetch origin` and
    `git merge-base --is-ancestor origin/main <40-hex sha>`, on the PR head
    step 11 checked and never on the local branch. If it does not exit 0, do
    not merge: do what step 10 says for that case; its push updates the open
    PR. Otherwise squash merge, pinning the head so a moved branch cannot
    slip in, alone in its own Bash call:
    `gh pr merge <pr> --repo vitalharmony/harmonic-forge --squash --match-head-commit <40-hex sha>`.
    Keep `--repo`: the merge gate does not accept `-R` under a `BATCH` line. If the
    gate still prompts, the operator approves within 60 minutes of the prompt;
    after that, run the same line again.
    Then read the merge commit:
    `gh pr view <pr> -R vitalharmony/harmonic-forge --json mergeCommit --jq .mergeCommit.oid`.
    A batch-merge authorization is the operator's to mint.
13. **Tag.** The merge happened on GitHub, so
    `git fetch origin` first. Then
    `git merge-base --is-ancestor <merge sha>^ <40-hex sha>`, on the head
    step 12 merged, must exit 0. If it does not, something merged just before
    the release: do not tag, and ask the operator. If
    `git rev-parse -q --verify "v0.y.0^{commit}"` prints the merge SHA, a cleared
    session already made the tag: only push it. If it prints another SHA, stop and
    ask the operator. Annotated tag on the full merge SHA:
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
    Then compare the ship date in the notes and `docs/ROADMAP.md` with the tag's
    own, `git for-each-ref refs/tags/v0.y.0 --format='%(taggerdate:short)'`. If they
    differ, correct both files in the next PR; never move or remake the tag.
15. **Next milestone, then close:** start only once the installed-check comment is
    posted and read back. Read the next milestone by name,
    `gh api repos/vitalharmony/harmonic-forge/milestones --jq '.[] | select(.title=="0.<y+1>") | .number'`.
    Create it only if absent,
    `gh api repos/vitalharmony/harmonic-forge/milestones -f title=0.<y+1>`;
    its `## 0.<y+1>` ROADMAP section already landed in step 6. Both come
    **before** closing the released one. Immediately before the close,
    re-read the released milestone by number with step 2's command,
    `gh api repos/vitalharmony/harmonic-forge/milestones/<n> --jq '{title,open_issues,closed_issues}'`,
    and require `open_issues == 0`; if an issue arrived since step 2, stop and
    ask the operator. If only `closed_issues` changed since the merge, tell the
    operator that the published count is out of date, and go on. Write the board
    publish in the record as an open step, so a clear cannot lose it. Then close it:
    `gh api -X PATCH repos/vitalharmony/harmonic-forge/milestones/<n> -f state=closed`.
    Then confirm the lanes' current release moved: forge's
    `active_milestones` is `["@current-release"]`, the lowest open release
    milestone, so
    `gh api repos/vitalharmony/harmonic-forge/milestones --jq '[.[].title]' | python3 -c 'import sys,json; sys.path.insert(0,"tools/gh"); import release_milestone as r; print(r.current_release(json.load(sys.stdin)))'`
    must print `0.<y+1>`.
    Then **publish the board**, or it goes on showing the closed release as open:
    in `~/Harmonic_Projects/HRSE2`, in the background,
    `mise run sprint-summary-publish`. It needs no extra environment. If it
    prints `using the latest capture`, it published nothing, because the last
    publish was under 30 minutes ago: run it again once they have passed. Exit 0
    is not proof. Require all four, reading the capture after
    `git -C ~/Harmonic_Projects/HRSE2 fetch origin metrics/board-snapshots`:
    - `git -C ~/Harmonic_Projects/HRSE2 show FETCH_HEAD:docs/metrics/board-snapshots/captured_at.txt`
      is later than
      `gh api repos/vitalharmony/harmonic-forge/milestones/<n> --jq .closed_at`;
    - in that folder's `<UTC date of the capture>.csv`, every
      `vitalharmony/harmonic-forge` row whose `milestone` is `0.y` has `state`
      and `milestone_state` both `CLOSED`, and there is at least one such row;
    - the newest run in
      `gh run list -R vitalharmony/hrse --workflow board-dashboard.yml -L 3 --json createdAt,status,conclusion`
      that started after the capture finished with `success`;
    - on `board.cymagraph.ai`, the Forge tab shows `0.y` at 100% done and
      `0.<y+1>` as current. If the browser is not signed in, ask the operator to
      look; never enter a credential.

    If the publish or a proof fails, the tag and the close stand: tell the
    operator at once, and leave it open in the record, so a resumed session retries
    it. Clear it only when all four pass.
16. **Refinement pass (after the milestone close; never blocks the tag):**
    the tag and the milestone close are already done, so nothing here can
    hold the release. One pass measures the corpus and proposes reductions
    and justified adoptions, so the measures trend to zero. Until the
    follow-on skill ships it is this by-hand checklist:
    1. Under the operator's `SCAN F open-issues` line, run exactly one
       unprojected scan:
       `python3 tools/gh/bounded_scan.py --repo F --scope open-issues`.
    2. It prints the snapshot's path; the issues are in `pages[].items[]`. If
       the snapshot's `truncated` is true or it holds no items, stop this pass and ask the operator. The scan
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
       adopt; at most 10 reductions. The pass's results go into neither the
       release notes nor the board; step 15's publish is separate.
    5. Review `Later` from the same snapshot (`docs/ROADMAP.md`, Parking):
       list each `Later` item whose trigger has passed or whose reason no
       longer holds, as proposals for the operator to rule on.

    A pass skipped here may run later against the copied snapshot, reported
    as "late", with no rescan.
17. **Open the next release:** two proposals. The operator rules on both, and
    nothing is moved or filed without that.
    1. Committed core: read the closed release's committed-core issue numbers
       from its `docs/ROADMAP.md` section, and ask the operator only if they are
       missing there. Count those with `state_reason`
       `completed` in step 4's snapshot, and read by number any that it lacks. Propose a core of that size, never
       above 11, for each remaining planned release. Once the operator approves
       a release's core, record its size and issue numbers in that release's
       ROADMAP section, in the next PR.
    2. What this close or tag releases. Recorded deferrals: the forge files
       in `~/.claude/state/belt/candidates/deferrals/` name the issue and not
       the trigger, so read each issue's deferral comment by number. Parked
       handoffs: the `0.<y+1>` items in step 16's snapshot, each read by
       number.

    After the operator's rulings have moved issues, write a second publish in the
    record as an open step and publish the board once more
    with step 15's command, at least 30 minutes after the last publish, so the
    next release's counts are right. Require its first and third proofs again,
    against the time of the last move, and that every moved issue's row in the
    capture shows its new `milestone`: a capture can start before a move and be
    stamped after it. Clear it only when all three pass. The skill reports done only when no
    publish is still open in the record.
18. **Back to main:** in the live checkout, `git fetch origin`,
    `git merge --ff-only origin/main`, and confirm it is on `main` with
    `git status --short` empty. Then
    `git worktree remove ~/Harmonic_Projects/.worktrees/harmonic-forge-release-0.y.0`
    and `git branch -d release/0.y.0`. If git says the branch is not fully
    merged (its remote branch is deleted at the merge), confirm the PR merged,
    then ask the operator for the forced delete or leave the branch.
