---
name: release
description: "Cut a release X.Y.0 of this repo in order: clean main, milestone empty (read by number), release branch, notes from the transaction log, README/ROADMAP, gate, PR, merge, annotated tag, next milestone, milestone close, board publish, plus the repo's own added steps from its profile. Use when the operator says to cut a release. Typing `/release X.Y` approves the push, merge and tag; the skill asks for what it needs once, at the start, can resume after a clear, and never closes an issue. Refuses to start in a repo with no release profile."
---

# Release

One skill for every repo (harmonic-forge#2172). The steps below are a template:
**never follow this file directly.** Invocation: `release X.Y` names the release
to cut. First join the template with this repo's profile, with the output sent
to a file:

`python3 ~/harmonic-forge/skills/release/release_profile.py read --project-root <this repo's main checkout> --version <X.Y> > <scratch path>`

If it exits 1, stop and tell the operator what it printed; never fall back to
another repo's profile. If it exits 0, read the whole file and follow it.

**To subscribe a repo:** list `release` in its `.claude/platform-skills.toml`, and
add `.claude/release.config.json`, checked against
`schema/release.config.schema.json`. A step only that repo needs is a file its
profile's `steps` names, at one of six points: `before-gate`, `before-push`,
`before-tag`, `after-tag`, `after-milestone-close`, `at-end`. A profile can add steps and
cannot remove or replace a shared one.

<!-- release-template -->

# Release {{version}} ({{name}})

**Before each state-changing step, check its tool's flags** with `--help` or
`--dry-run`, and never from memory. A flag you cannot check is a step you do
not run.

## Holds

**`/release {{version}}`, typed by the operator, is the go for the push, the merge and
the tag**, also in a session that resumes the release. Never ask for any of them
again. The skill stops only where a step says to stop and ask: the notes review,
a failed check, or a ruling a step needs. This is the same in every repo that uses
this skill, and a shared step wins over anything an added step says.
Nothing in this skill closes an issue: the milestone closes, issues do not. Never scan
issues: find an issue or a milestone by number or name only. The exceptions are
{{step:Notes source}} (`SCAN {{prefix}} milestone=<n>:closed`), and an added step that
names its own `SCAN` line; each is one `bounded_scan.py` call under its own operator
line, and a release that starts again runs it again under the same line. Scanning stays forbidden everywhere else in this skill.

## Record and resuming

The release's record is
`~/Harmonic_Projects/reports/release-reviews/{{name}}-v{{version}}.0/release.md` (create the
folder). After every step, write the last step finished, by its title, the operator's
`/release` line, and each value it produced: `<n>`, `<r>`, the closed count, the
{{workspace}}, `<pr>`, the head SHA and the merge SHA. Keep the
transaction log and a copy of each snapshot in the same folder.

To resume after a clear or a compaction, run the skill's `read` command again and
never reuse an old copy of this file. Read the record, then check the {{workspace}}, the PR, the
tag on `origin` and the milestone live, and continue at the first step not done.
Live state wins over the record, but a closed milestone does not finish its step:
that step is done only when the record shows its own publish is no longer open.
Nor does a tag on `origin` finish {{step:Tag}}: it is done only when the record says so.
If the release PR is merged, {{step:Merge}} and every step before it are finished: read the PR's
head SHA and merge commit if the record lacks them. Until then, if the
record says that the release started again, only the steps it lists since then are
finished: a {{workspace}} or a PR that is there proves nothing.
A check or CI result counts only for the head SHA it ran on. Ask again only for a
`SCAN` or `BATCH` line that has lapsed, or for a `SCAN` line typed in another session.
Where the hook recorded a merge approval for `/release {{version}}`, it lasts twelve hours:
typing the line again renews it.

## Steps

1. **Clean and current:** in the repo's main checkout, `git switch main`,
   `git fetch origin`,
   `git merge --ff-only origin/main`; then require `HEAD == origin/main` and
   `git status --short` empty. Stop otherwise. Then run the skill's `read` command
   again and continue in the new text with the next step. From here until {{step:Next milestone}}
   begins, merge nothing else to the `main` of `{{repo}}`: it would leave the branch,
   the notes and the count out of date.
1. **Milestone empty, read by number:**
   `gh api repos/{{repo}}/milestones/<n> --jq '{title,open_issues,closed_issues}'`;
   require `open_issues == 0`.{{variant:each_milestone}} If issues remain open, stop and ask the
   operator. Move only issues the operator names by number,
   `gh issue edit <N> --repo {{repo}} --milestone {{next}}`,
   or another numbered release the operator names,
   then re-read the milestone. `{{next}}` is a destination only once it
   exists: if the read in {{step:Next milestone}} finds no `{{next}}` milestone, run that
   step's create command first, then move.
   Then choose the release's tracking issue `<r>`: suggest the next release's
   epic. It is an existing issue, never filed or closed by this skill. The merge
   gate denies a PR from a non-bot author whose branch and title name no issue
   (harmonic-forge#1436), and `release/{{version}}.0` names none, so the PR title must.
   Check it before any release work starts:
   `gh api repos/{{repo}}/issues/<r> --jq '{title,state,milestone:.milestone.title,labels:[.labels[].name]}'`
   must show it open, not in the milestone being closed, and without the
   `tooling-exception` label. The route guard can also refuse the merge, so
   `python3 -c 'import os,sys; sys.path.insert(0,os.path.expanduser("~/harmonic-forge/tools/routing")); import route_store as s; print(sorted({int(e["attrs"]["path"]) for e in s.load("{{repo}}#<r>")}))'`
   must print `[]` or `[1]`. It lists every route recorded for the issue: the guard
   can compare against an older one that `route show` does not print. If either
   read fails, suggest another issue.
   Then ask the operator for everything at once, in one message, each line in its
   own block because each counts only as the first line of its own message:
   - `SCAN {{prefix}} milestone=<n>:closed: <reason>`{{variant:each_scan_line}}
   - `BATCH {{prefix}}<r>`, filled in with the checked issue, unless the hook's line for
     this `/release` says that it recorded the merge approval
   - any line that an added step below says to ask for here

   The merge gate does not read chat: without that approval or the `BATCH` line the merge waits on
   a prompt. If the operator names another issue, check it the same way before
   showing its `BATCH` line. A `SCAN` line lasts two hours and only in the session
   it was typed in; a `BATCH` line lasts twelve hours. Ask again only for one that
   has lapsed.
1. **Branch:** {{variant:branch}}
1. **Notes source, strictly before the tag:** run the command directly,
   `{{notes_source}}`,
   the view since the prior release's tag.{{variant:restarted_log}}
   The first line of its output must name the prior release; if it names anything
   else, or the command fails, stop and ask the operator. `--all` matters: the
   default caps at 40 entries, and a capped source reads identically to a complete one.
   Read the milestone again and keep its `closed_issues` as the closed count.
   Then, under the operator's `SCAN {{prefix}} milestone=<n>:closed` line, run exactly one
   scan{{variant:each_scan}}:
   `python3 ~/harmonic-forge/tools/gh/bounded_scan.py --repo {{prefix}} --scope milestone=<n>:closed`.
   It prints the snapshot's path, and exits 0 even when the list was cut off.
   The issues are in `pages[].items[]`; there is no top-level `items`:
   drop every item that carries `pull_request`, and if the snapshot's
   `truncated` is true or no issue is left, stop and ask the operator.
   All its items, pull requests included, must number the closed count. If they do
   not, stop and ask the operator: the script can serve a snapshot saved up to 15
   minutes earlier.
   Reconcile the issues with the log. If there is a gap, stop and ask the
   operator about each one.
<!-- at: before-gate -->
1. **Draft `{{notes_dir}}/v{{version}}.0.md`:** a synthesis of that log, not a
   commit-by-commit dump: Highlights, Changes, Fixes, Platform and tooling,
   Migration notes, each item citing its issues, and one issue count for
   each `state_reason` in the snapshot from {{step:Notes source}} (`completed`, `not_planned`,
   `duplicate`), which must add up to its items that are not pull requests.
   Model it on the previous release's file, and include every section that an
   added step above produced. Then stop and ask: the operator
   reads the draft before {{step:Commit}}.
1. **README and ROADMAP:** review `README.md` for accuracy against the
   release. In `docs/ROADMAP.md`, add the shipped line (date, notes path, and
   the same issue counts as the notes) to the release's existing `## {{version}}`
   section. Keep the section:
   `~/harmonic-forge/skills/sprint-plan/scripts/drift_check.py` reads milestones with
   `state=all` and fails on a milestone with no ROADMAP section. If
   `docs/ROADMAP.md` has no `## {{next}}` section, add it here, so it lands
   with this release's commit before {{step:Next milestone}} creates the milestone (a section
   with no milestone is report-only in the drift check). The documents this
   release may update are {{docs_prose}}.
1. **Commit:** `git add {{notes_dir}}/v{{version}}.0.md {{docs_args}}`,
   then write the message to a file and run `git commit -F <file>`, in the {{workplace}}.
   A multi-line `-m` is refused. If there is
   nothing to commit because the work is already committed, go on to the gate.
1. **Gate:** in the {{workplace}}, in the background with its output to a
   file; it must pass. It reads the commit, so it runs after {{step:Commit}}. If it fails, fix it, commit the fix as in {{step:Commit}}, and run it again on the new head. Edit nothing in the {{workspace}} while it runs.
   {{variant:gate}}
<!-- at: before-push -->
1. **Push.** First prove that the notes cover all of `main`:
   `git fetch origin`, then
   `git merge-base --is-ancestor origin/main release/{{version}}.0` must exit 0. If it
   does not, `main` moved, and the release starts again. Commit, as in {{step:Commit}},
   what the {{workspace}} holds. Write in the record that the release started again and
   that no step is finished; keep `<r>` and `<pr>`. Then go back to {{step:Clean and current}} and do every
   step again in order, the added ones too, whatever an added step says about being
   done already. Correct the notes and the documents that are there; the
   operator reads the notes again, and the push updates an open PR.
   Once it exits 0, re-read the milestone. If `closed_issues` is no longer the closed count,
   stop and ask the operator which issue it was, correct the notes, the counts and
   the ROADMAP line, stop and ask the operator to read what changed, commit them, keep the new count, and run the gate again.
   Then, in the {{workplace}},
   `git push -u origin release/{{version}}.0` and, unless it is already open, open the PR
   with no closing keyword in the body:
   `gh pr create --repo {{repo}} --base main --head release/{{version}}.0 --title "Release v{{version}}.0 ({{repo_name}}#<r>)" --body-file <file>`.
   Keep the last path segment of the URL it prints as `<pr>`; it is not the
   milestone number `<n>`. In a `LANE=1` session a merge report follows
   (harmonic-forge#2134), but it has no line about `BATCH`. Right after the PR opens,
   and again after CI, run
   `python3 ~/harmonic-forge/tools/hooks/batch_preflight.py --key {{prefix}}<r>`, and clear anything it
   names before the merge. Read who approved the merge there, never from the hook's
   line. If it says `nothing covers this merge`,
   tell the operator at once, with the line that fixes it: `/release {{version}}` when
   the row says that typing it again renews it, otherwise the filled-in
   `BATCH {{prefix}}<r>`. Never wait for the merge. If it could not check, run it again.
1. **CI:** in a repo whose `main` requires the `merge-record` status, first put the
   merge approval on GitHub for this head, or that status never turns green:
   `python3 ~/harmonic-forge/tools/gh/merge_grant.py sync`, in its own Bash call.
   Then wait in the background with
   `timeout 2400 gh pr checks <pr> --repo {{repo}} --watch --interval 30`
   (a bare polling loop is refused). Then read the PR's runs on its full
   40-character head SHA (the endpoint does not match an abbreviated one),
   `gh api "repos/{{repo}}/actions/runs?head_sha=<sha>" --jq '.workflow_runs[] | {id,name,status,conclusion}'`.
   Require at least one run, and every run `status` `completed` with
   `conclusion` `success`. An empty run list counts as pending: a commit with
   no check runs is not a pass (`~/harmonic-forge/rules/testing-gate.md:412-413`). Never merge
   on red or pending.
1. **Merge.** Re-read the milestone. If `closed_issues` is no longer the closed
   count, do not merge: correct the notes as the push step says, push again, and
   go back to {{step:CI}} for the new head. Otherwise run `git fetch origin` and
   `git merge-base --is-ancestor origin/main <40-hex sha>`, on the PR head
   {{step:CI}} checked and never on the local branch. If it does not exit 0, do
   not merge: do what {{step:Push}} says for that case; its push updates the open
   PR. Otherwise, in a repo whose `main` requires the `merge-record` status, run
   `python3 ~/harmonic-forge/tools/gh/merge_grant.py sync` again, and if it prints a
   line, wait for that status with the command {{step:CI}} waits with. Then squash
   merge, pinning the head so a moved branch cannot slip in, alone in its own Bash call:
   `gh pr merge <pr> --repo {{repo}} --squash --match-head-commit <40-hex sha>`.
   Keep `--repo`: the merge gate does not accept `-R` under either approval. If the
   gate still prompts, the operator approves within 60 minutes of the prompt;
   after that, run the same line again.
   Then read the merge commit:
   `gh pr view <pr> -R {{repo}} --json mergeCommit --jq .mergeCommit.oid`.
   A batch-merge authorization is the operator's to mint.
<!-- at: before-tag -->
1. **Tag.** The merge happened on GitHub, so
   `git fetch origin` first. Then
   `git merge-base --is-ancestor <merge sha>^ <40-hex sha>`, on the head
   {{step:Merge}} merged, must exit 0. If it does not, something merged just before
   the release: do not tag, and ask the operator. If
   `git rev-parse -q --verify "v{{version}}.0^{commit}"` prints the merge SHA, a cleared
   session already made the tag: only push it. If it prints another SHA, stop and
   ask the operator. Annotated tag on the full merge SHA:
   `git tag -a v{{version}}.0 <merge sha> -m "v{{version}}.0"`, then `git push origin v{{version}}.0`.
   Then compare the ship date in the notes and `docs/ROADMAP.md` with the tag's
   own, `git for-each-ref refs/tags/v{{version}}.0 --format='%(taggerdate:short)'`. If they
   differ, correct both files in the next PR; never move or remake the tag.
<!-- at: after-tag -->
1. **Next milestone, then close:** read the next milestone by name,
   `gh api repos/{{repo}}/milestones --jq '.[] | select(.title=="{{next}}") | .number'`.
   Create it only if absent,
   `gh api repos/{{repo}}/milestones -f title={{next}}`;
   its `## {{next}}` ROADMAP section already landed in {{step:README and ROADMAP}}. Both come
   **before** closing the released one. Immediately before the close,
   re-read the released milestone by number with the command from {{step:Milestone empty}},
   `gh api repos/{{repo}}/milestones/<n> --jq '{title,open_issues,closed_issues}'`,
   and require `open_issues == 0`; if an issue arrived since that step, stop and
   ask the operator. If only `closed_issues` changed since the merge, tell the
   operator that the published count is out of date, and go on. Write the board
   publish in the record as an open step, so a clear cannot lose it. Then close it:
   `gh api -X PATCH repos/{{repo}}/milestones/<n> -f state=closed`.{{variant:each_close}}
   Then confirm the lanes' current release moved: the repo's
   `active_milestones` holds `@current-release`, the lowest open release
   milestone, so
   `gh api repos/{{repo}}/milestones --jq '[.[].title]' | python3 -c 'import os,sys,json; sys.path.insert(0,os.path.expanduser("~/harmonic-forge/tools/gh")); import release_milestone as r; print(r.current_release(json.load(sys.stdin)))'`
   must print `{{next}}`.
   Then **publish the board**, or it goes on showing the closed release as open:
   in `{{board_folder}}`, in the background,
   `{{board_command}}`. It needs no extra environment. If it
   prints `using the latest capture`, it published nothing, because the last
   publish was under 30 minutes ago: run it again once they have passed. Exit 0
   is not proof. Require all four, reading the capture after
   `git -C {{board_folder}} fetch origin metrics/board-snapshots`:
   - `git -C {{board_folder}} show FETCH_HEAD:docs/metrics/board-snapshots/captured_at.txt`
     is later than
     `gh api repos/{{repo}}/milestones/<n> --jq .closed_at`;
   - in that folder's `<UTC date of the capture>.csv`, every
     `{{repo}}` row whose `milestone` is `{{version}}` has `state`
     and `milestone_state` both `CLOSED`, and there is at least one such row;
   - the newest run in
     `gh run list -R vitalharmony/hrse --workflow board-dashboard.yml -L 3 --json createdAt,status,conclusion`
     that started after the capture finished with `success`;
   - on `board.cymagraph.ai`, the {{board_tab}} tab shows `{{version}}` at 100% done and
     `{{next}}` as current. If the browser is not signed in, ask the operator to
     look; never enter a credential.

   If the publish or a proof fails, the tag and the close stand: tell the
   operator at once, and leave it open in the record, so a resumed session retries
   it. Clear it only when all four pass, and report the release done only once it
   is cleared.
<!-- at: after-milestone-close -->
1. **Back to main:** {{variant:back_to_main}} If git says the branch is not fully
   merged (its remote branch is deleted at the merge), confirm the PR merged,
   then ask the operator for the forced delete or leave the branch.
<!-- at: at-end -->
