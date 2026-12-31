"""harmonic-forge#1768: the forge release skill states its steps in order.

The text under test is the shared template joined with forge's profile
(harmonic-forge#2172), for a release named `0.y`: a version written into the template
cannot pass for a filled-in one.

Every ordering assertion is by numbered-step index, never by the first
occurrence of a word: several steps mention the tag.

Commands are pinned by one table, `REQUIRED`, mapping each step heading to the
command and rule strings its body must contain. Bodies and needles are both
whitespace-collapsed first, so a markdown line wrap neither hides nor breaks a
match. `gh` use is an allowlist, not a denylist: any other subcommand, alias,
flag order or path fails.

A rule is pinned as a whole sentence: its condition, place, command and ask
together (harmonic-forge#2138). That catches a sentence that is removed or
inverted. Over the whole file, an added push, tag, switch, checkout or reset, and an
added scan, PR merge or milestone close, also fail. Nothing else added is caught.
"""
import re
import sys
import tomllib
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skills" / "release" / "SKILL.md"
MANIFEST = ROOT / ".claude" / "platform-skills.toml"
sys.path.insert(0, str(SKILL.parent))
import release_profile
from test_release_profile import OTHER

with mock.patch.multiple(release_profile, VERSION=re.compile("0.y"), next_version=lambda _: "0.<y+1>"):
    TEXT = release_profile.join(ROOT, "0.y")
    with mock.patch.object(release_profile, "load", return_value=OTHER):
        OTHER_TEXT = release_profile.join(ROOT, "0.y")

STEP_HEAD = re.compile(r"^\s*(\d+)\.\s+\*\*(.+?)\*\*", re.M)

ORDER = ["Clean and current", "Milestone empty, read by number", "Branch",
         "Notes source", "Consumer changes", "IDE retest", "Infographic", "Draft", "README and ROADMAP", "Commit",
         "Gate", "Consumer check",
         "Push", "CI", "Merge", "Adopter test green", "Tag",
         "Verify installed", "Later is empty", "Next milestone, then close", "Refinement pass",
         "Open the next release", "Back to main"]

CONSUMER_CHECK = "python3 skills/release/consumer_check.py table"
CONSUMER_NOTES = "python3 skills/release/consumer_check.py notes --log <scratch path>"
LATER_READ = ("gh api repos/vitalharmony/harmonic-forge/milestones "
              "--jq '.[] | select(.title==\"Later\") | {number,open_issues}'")
SCAN = "python3 tools/gh/bounded_scan.py --repo F --scope open-issues"
CLOSED_SCAN = "python3 ~/harmonic-forge/tools/gh/bounded_scan.py --repo F --scope milestone=<n>:closed"
WORKTREE = "~/Harmonic_Projects/.worktrees/harmonic-forge-release-0.y.0"

RECORD = "~/Harmonic_Projects/reports/release-reviews/forge-v0.y.0/release.md"
MERGE_LINE = ("gh pr merge <pr> --repo vitalharmony/harmonic-forge --squash "
              "--match-head-commit <40-hex sha>")
GRANT_SYNC = "python3 ~/harmonic-forge/tools/gh/merge_grant.py sync"
COUNT_MOVED = "Re-read the milestone. If `closed_issues` is no longer the closed count, "
MILESTONE_READ = ("gh api repos/vitalharmony/harmonic-forge/milestones/<n> "
                  "--jq '{title,open_issues,closed_issues}'")
NOTHING_MERGED = "`git merge-base --is-ancestor origin/main release/0.y.0`"
CUT_SCAN = "if the snapshot's `truncated` is true or it holds no items, stop"
MILESTONE_CLOSE = "gh api -X PATCH repos/vitalharmony/harmonic-forge/milestones/<n> -f state=closed"
PUBLISH = "mise run sprint-summary-publish"
ROUTES = ("python3 -c 'import os,sys; sys.path.insert(0,os.path.expanduser(\"~/harmonic-forge/tools/routing\")); "
          "import route_store as s; "
          "print(sorted({int(e[\"attrs\"][\"path\"]) for e in "
          "s.load(\"vitalharmony/harmonic-forge#<r>\")}))'")
LOG = "python3 tools/transaction-log/transaction_log.py --project-root . "

# Step heading prefix -> strings its own body must contain (AC1: each step names its command).
REQUIRED = {
    "Clean and current": ["in the repo's main checkout,", "git switch main", "git fetch origin",
                          "git merge --ff-only origin/main", "HEAD == origin/main",
                          "then require `HEAD == origin/main` and `git status --short` "
                          "empty. Stop otherwise. Then run the skill's `read` command again and continue in "
                          "the new text with the next step. From here until the Next milestone step begins, merge "
                          "nothing else to the `main` of `vitalharmony/harmonic-forge`:"],
    "Milestone empty, read by number": [MILESTONE_READ,
                                        "require `open_issues == 0`. If issues remain open, stop "
                                        "and ask the operator. Move only issues the operator "
                                        "names by number,",
                                        "Then choose the release's tracking issue `<r>`: suggest "
                                        "the next release's epic.",
                                        f"`{ROUTES}` must print `[]` or `[1]`.",
                                        "If either "
                                        "read fails, suggest another issue. Then ask the operator "
                                        "for everything at once, in one message, each line in its "
                                        "own block",
                                        "- `SCAN F milestone=<n>:closed: <reason>` "
                                                                                "- `BATCH F<r>`, filled in with the checked issue, unless the hook's line for this "
                                        "`/release` says that it recorded the merge approval "
                                        "- any line that an added step below says to ask for here",
                                        "The merge gate does not read chat",
                                        "check it the same way before showing its `BATCH` line.",
                                        "Ask again only for one that has lapsed.",
                                        "gh issue edit <N> --repo vitalharmony/harmonic-forge --milestone 0.<y+1>`, "
                                        "or another numbered release the operator names,",
                                        "create command first",
                                        "gh api repos/vitalharmony/harmonic-forge/issues/<r> --jq "
                                        "'{title,state,milestone:.milestone.title,"
                                        "labels:[.labels[].name]}'",
                                        "before any release work starts",
                                        "must show it open, not in the milestone being closed, "
                                        "and without the `tooling-exception` label."],
    "Branch": [f"git worktree add --no-track {WORKTREE} -b release/0.y.0 main",
               "Cut it from the live `main`, which the log in the Notes source step reads, never `origin/main`.",
               "Every edit, the gate, the commit and the push run in that worktree.",
               "The live checkout stays on `main` throughout",
               "If the release started again, the worktree is already there: run `git merge main` in it instead."],
    "Notes source": [LOG + "--boundary version-minor:. --all --out <scratch path>",
                     "The first line of its output must name the prior release; if it names anything "
                     "else, or the command fails, stop and ask the operator.",
                     "Read the milestone again and keep its `closed_issues` as the closed "
                     "count. Then, under the operator's `SCAN F milestone=<n>:closed` line, "
                     f"run exactly one scan: `{CLOSED_SCAN}`",
                     "The issues are in `pages[].items[]`; there is no top-level `items`",
                     "drop every item that carries `pull_request`, and if the snapshot's "
                     "`truncated` is true or no issue is left, stop and ask the operator. "
                     "All its items, pull requests included, must number the closed count. If "
                     "they do not, stop and ask the operator: the script can serve a snapshot "
                     "saved up to 15 minutes earlier. "
                     "Reconcile the issues with the log. If there is a gap, stop and ask the "
                     "operator about each one."],
    "Consumer changes": ["Consumer changes", CONSUMER_NOTES, "Unlinked entries",
                         "run in the background with its output to a file"],
    "IDE retest": ["With the other lines in the Milestone empty step, ask what the operator retested since the "
                   "last release",
                   "If all five passed, write the date and the versions into the table.",
                   'A surface with no retest gets the label "Untested" and an empty last cell, and the notes '
                   "say so. One where any of the five failed gets \"Not supported:\" and what failed, with the "
                   "same empty cell and note."],
    "Infographic": ["Read the log from the Notes source step for changes to the rules and tools",
                    "Show the operator `before.png` and `after.png` from the scratch folder with the draft notes. "
                    "This is part of that stop and adds no other.",
                    "If the page is not ready, for any reason, put the published page back with "
                    "`git restore --source=origin/main infographic/machine.html` and go on. It keeps its "
                    "older date, the notes say so in one line, and it never blocks the tag."],
    "Draft": ["release-notes/v0.y.0.md",
              "one issue count for each `state_reason` in the snapshot from the Notes source step (`completed`, "
              "`not_planned`, `duplicate`), which must add up to its items that are not pull "
              "requests.", "include every section that an added step above produced",
              "Then stop and ask: the operator reads the draft before the Commit step."],
    "README and ROADMAP": ["README.md", "docs/ROADMAP.md", "## 0.<y+1>",
                           "the same issue counts as the notes",
                           "The documents this release may update are `README.md`, `docs/ROADMAP.md`, `docs/ide.md` "
                           "and `infographic/machine.html`."],
    "Commit": ["git add release-notes/v0.y.0.md README.md docs/ROADMAP.md docs/ide.md infographic/machine.html`",
               "write the message to a file and run `git commit -F <file>`, in the release "
               "worktree.",
               "If there is nothing to commit because the work is already committed, go on to the gate."],
    "Gate": ["in the release worktree, in the background with its output to a file; it must pass.",
             "It reads the commit, so it runs after the Commit step. If it fails, fix it, commit the fix as in the "
             "Commit step, and run it again on the new head.",
             "Edit nothing in the worktree while it runs.",
             "Run `mise run local-check` only when both hold: `git status --short` and "
             "`git diff --name-only origin/main...HEAD` together list nothing but "
             "`release-notes/v0.y.0.md`, `README.md`, `docs/ROADMAP.md`, `docs/ide.md` and "
             "`infographic/machine.html`; and main's CI, "
             "read as in the CI step on the SHA `git merge-base HEAD origin/main` prints, is "
             "green. Otherwise run `mise run check`."],
    "Consumer check": ["from the live checkout", CONSUMER_CHECK, "sync_rules.py --verify --project <path>",
                       "tools/registry/effects.py validate --repo-root <path>",
                       "tools/lane/check_installed_lane_sources.py",
                       "pass / fail / unreachable / n.a.", "never pass",
                       "Show every `fail` or `unreachable` row to the operator as a numbered "
                       "finding, then stop and ask for a ruling on each. If it exits 2 or "
                       "prints no table, it checked nothing: stop and ask the operator.",
                       "edits no consumer repo",
                       "makes no network call", "exits 2"],
    "Push": ["First prove that the notes cover all of `main`: `git fetch origin`, then "
                   f"{NOTHING_MERGED} must exit 0. If it does not, `main` moved, and "
                   "the release starts again. Commit, as in the Commit step, what the worktree holds. "
                   "Write in the record that the release started again and that no step is finished; keep "
                   "`<r>` and `<pr>`. Then go back to the Clean and current step and do every step again "
                   "in order, the added ones too, whatever an added step says about being done already. "
                   "Correct the notes and the documents that are there; the operator reads the notes "
                   "again, and the push updates an open PR. "
                   "Once it exits 0, re-read the milestone. If `closed_issues` is no longer the closed "
                   "count, stop and ask the operator which issue it was, correct the notes, "
                   "the counts and the ROADMAP line, stop and ask the operator to read what "
                   "changed, commit them, keep the new count, and run "
                   "the gate again. Then, in the release worktree, "
                   "`git push -u origin release/0.y.0`",
                   "unless it is already open, open the PR with no closing keyword in the body",
                   "gh pr create --repo vitalharmony/harmonic-forge --base main "
                   "--head release/0.y.0 --title \"Release v0.y.0 (harmonic-forge#<r>)\" "
                   "--body-file <file>",
                   "`<pr>`", "it has no line about `BATCH`. Right after the PR opens, and "
                   "again after CI, run `python3 ~/harmonic-forge/tools/hooks/batch_preflight.py "
                   "--key F<r>`, and clear anything it names before the merge. Read who approved "
                   "the merge there, never from the hook's line. If it says "
                   "`nothing covers this merge`, tell the operator at "
                   "once, with the line that fixes it: `/release 0.y` when the row says that typing "
                   "it again renews it, otherwise the filled-in `BATCH F<r>`. Never wait for the "
                   "merge. If it could not check, run it again."],
    "CI": ['gh api "repos/vitalharmony/harmonic-forge/actions/runs?head_sha=<sha>"',
           "in a repo whose `main` requires the `merge-record` status, first put the merge approval on "
           f"GitHub for this head, or that status never turns green: `{GRANT_SYNC}`, in its own Bash call. "
           "Then wait in the background with `timeout 2400 gh pr checks <pr> --repo "
           "vitalharmony/harmonic-forge --watch --interval 30`",
           "full 40-character head SHA",
           "Require at least one run, and every run `status` `completed` with `conclusion` "
           "`success`.",
           "An empty run list counts as pending", "Never merge on red or pending"],
    "Merge": [
                    "Keep `--repo`: the merge gate does not accept `-R` under either approval.",
                    "approves within 60 minutes of the prompt; after that, run the same line "
                    "again.",
                    "gh pr view <pr> -R vitalharmony/harmonic-forge --json mergeCommit "
                    "--jq .mergeCommit.oid",
                    COUNT_MOVED + "do not merge: correct the notes as the push step says, "
                    "push again, and go back to the CI step for the new head. Otherwise run "
                    "`git fetch origin` and "
                    "`git merge-base --is-ancestor origin/main <40-hex sha>`, on the PR head "
                    "the CI step checked and never on the local branch. If it does not exit 0, "
                    "do not merge: do what the Push step says for that case; its push updates the "
                    "open PR. Otherwise, in a repo whose `main` requires the `merge-record` status, run "
                    f"`{GRANT_SYNC}` again, and if it prints a line, wait for that status with the "
                    "command the CI step waits with. Then squash merge, pinning the head so a moved branch "
                    f"cannot slip in, alone in its own Bash call: `{MERGE_LINE}`.",
                    "A batch-merge authorization is the operator's to mint."],
    "Adopter test green": ["Do this step last before the tag, and again in a session that resumes at the Tag step.",
                           "Read the merge commit's runs with the command in the CI step, on the full merge SHA, "
                           "and find `Adopter install`. No such run counts as pending: read them again. Until it "
                           "has finished, wait in the background with `timeout 2400 gh run watch <run id> --repo "
                           "vitalharmony/harmonic-forge --interval 30 --exit-status`, then read the runs again.",
                           "Tag only if its `status` is `completed` and its `conclusion` is `success`.",
                           "On any other conclusion do not tag: stop and ask the operator, saying what failed. "
                           "Never tag an older commit instead. Only then, since `main` can move during the wait, "
                           "run `git fetch origin`; `git rev-parse origin/main` must print the merge SHA. If it "
                           "does not, do not tag: stop and ask the operator."],
    "Tag": ["The merge happened on GitHub, so `git fetch origin` "
                  "first. Then `git merge-base --is-ancestor <merge sha>^ <40-hex sha>`, on "
                  "the head the Merge step merged, must exit 0. If it does not, something merged "
                  "just before the release: do not tag, and ask the operator. If "
                  "`git rev-parse -q --verify \"v0.y.0^{commit}\"` prints the merge SHA, a "
                  "cleared session already made the tag: only push it. If it prints another "
                  "SHA, stop and ask the operator. Annotated tag on the full merge SHA: "
                  '`git tag -a v0.y.0 <merge sha> -m "v0.y.0"`, then '
                  "`git push origin v0.y.0`. "
                  "Then compare the ship date in the notes and `docs/ROADMAP.md` with "
                  "the tag's own, `git for-each-ref refs/tags/v0.y.0 "
                  "--format='%(taggerdate:short)'`. If they differ, correct both files "
                  "in the next PR; never move or remake the tag."],
    "Verify installed": ["before anything else merges:** in the live checkout, "
                         "`git fetch origin --tags`", "git merge --ff-only origin/main",
                         "`git ls-remote --exit-code --tags origin v0.y.0` must exit 0 (exit 2 "
                         "means the tag never reached GitHub: go back to the push in the Tag step; on any "
                         "other exit, stop and ask the operator), "
                         "`git describe --tags --exact-match` must print `v0.y.0`, "
                         "`git status --short` must be empty, and",
                         "python3 tools/lane/check_installed_lane_sources.py "
                         "--expected-root tools/lane", "must exit 0",
                         "Post all four outputs on `<r>`", "mise run lane-comment",
                         "If something merged first, never move the tag: report it and let the "
                         "operator rule on what counts as installed.",
                         "Start the Next milestone step only once this comment is posted and read back."],
    "Later is empty": ["the milestone does not close while `Later` holds an open issue. During the "
                       f"Milestone empty step, read the `Later` count with `{LATER_READ}`, and tell the "
                       "operator the count then, so that placing the issues does not wait for the tag.",
                       "Do the rest last before the Next milestone step, each time that step starts or goes "
                       "on after a stop, but only while the milestone it closes is still open.",
                       "Read the `Later` count again with the same command. If it prints nothing, stop and "
                       "ask the operator.",
                       "While `open_issues` is not 0, do not start the Next milestone step. Give the operator "
                       "the count and the page that lists the issues, "
                       "`https://github.com/vitalharmony/harmonic-forge/milestone/<number>`, then stop and ask "
                       "them to place, fold or close each one.",
                       "Move only issues that the operator names by number, with the move command in the "
                       "Milestone empty step. Then go back to item 1."],
    "Next milestone, then close": ['select(.title=="0.<y+1>")',
                                   "gh api repos/vitalharmony/harmonic-forge/milestones -f title=0.<y+1>",
                                   MILESTONE_READ,
                                   "and require `open_issues == 0`; if an issue arrived since "
                                   "that step, stop and ask the operator. If only "
                                   "`closed_issues` changed since the merge, tell the operator "
                                   "that the published count is out of date, and go on. Write "
                                   "the board publish in the record as an open step, so a clear "
                                   "cannot lose it. Then close it: "
                                   f"`{MILESTONE_CLOSE}`",
                                   "r.current_release(",
                                   "in `~/Harmonic_Projects/HRSE2`, in the background, "
                                   f"`{PUBLISH}`.",
                                   "If it prints `using the latest capture`, it published "
                                   "nothing, because the last publish was under 30 minutes "
                                   "ago: run it again once they have passed. Exit 0 is not "
                                   "proof. Require all four,",
                                   "docs/metrics/board-snapshots/captured_at.txt` is later than "
                                   "`gh api repos/vitalharmony/harmonic-forge/milestones/<n> "
                                   "--jq .closed_at`",
                                   "every `vitalharmony/harmonic-forge` row whose `milestone` is "
                                   "`0.y` has `state` and `milestone_state` both `CLOSED`, and "
                                   "there is at least one such row",
                                   "the newest run in `gh run list -R vitalharmony/hrse "
                                   "--workflow board-dashboard.yml -L 3 --json "
                                   "createdAt,status,conclusion` "
                                   "that started after the capture finished with `success`",
                                   "the Forge tab shows `0.y` at 100% done and `0.<y+1>` as "
                                   "current. If the browser is not signed in, ask the operator "
                                   "to look; never enter a credential.",
                                   "If the publish or a proof fails, the tag and the close "
                                   "stand: tell the operator at once, and leave it open in the "
                                   "record, so a resumed session retries it. Clear it only when "
                                   "all four pass, and report the release done only once it "
                                   "is cleared."],
    "Refinement pass": ["never blocks the tag",
                        "Ask for its lines, `SCAN F open-issues: <reason>` and `SCAN H open-issues: "
                        "<reason>`, with the others in the Milestone empty step",
                        "Once the tag is on `origin`, and before the scans, run the thread collector in "
                        "the background and wait for it to finish: "
                        "`systemctl --user start forge-thread-extract.service`. The review counts a check "
                        "that caught nothing only when the collector ran after the tag.",
                        "Go on either way: if a reviewed repo is among them, report its numbers as the "
                        "review gives them, `unavailable` or partial.",
                        "Then, under the operator's `SCAN F open-issues` line, run exactly one "
                        f"unprojected scan: `{SCAN}`. Then the same with `--repo H`, under the H line.",
                        "The F snapshot is the one the Open the next release step reads.",
                        "Directly after the scans, because a snapshot is stale after 15 minutes",
                        "`mise run release-review -- --to v0.y.0 --repo <forge checkout> --repo "
                        "<hrse checkout>`",
                        "on `main` and fast-forwarded to `origin/main`, never the release worktree",
                        "Exit 1 names the condition to fix first",
                        "This command line is for a forge release: an hrse release names hrse first",
                        "the issues are in `pages[].items[]`",
                        CUT_SCAN.replace("if the", "If the") + " this pass and ask the operator",
                        "~/Harmonic_Projects/reports/release-reviews/forge-v0.y.0/",
                        "ledger.json", "harmonic-forge#1788",
                        "python3 tools/rules/query_rules.py --duplicates",
                        "python3 tools/memory/memory_triage.py --counts",
                        "**Rises first.** Each row in `rose` in `diff.json`: the number, its change, "
                        "the files behind it, and one proposed fix",
                        "The operator fixes it or accepts it with a reason, recorded as that row's "
                        "`last_decision` in `ledger.json` with `python3 tools/release_review/cuts.py settle`.",
                        "follow `skills/corpus-review/SKILL.md` on the review's folder",
                        "**A second rise in a row** (`rises_in_a_row` of 2 or more) needs one of the two "
                        "before the next release closes",
                        "Each check in `quiet` caught nothing in three releases: the operator keeps it "
                        "or drops it.",
                        '"a signal, not proof", and say that a bug with no comments is not counted',
                        "at most 10 reductions",
                        'It needs new `SCAN` lines and new scans, because the command refuses an old '
                        'snapshot, and it is reported as "late".'],
    "Open the next release": ["The operator rules on both, and nothing is moved or filed "
                              "without that.",
                              "read the closed release's committed-core issue numbers from its "
                              "`docs/ROADMAP.md` section, and ask the operator only if they are "
                              "missing there.",
                              "Once the operator approves a release's core, record its size and "
                              "issue numbers in that release's ROADMAP section, in the next PR.",
                              "never above 11",
                              "~/.claude/state/belt/candidates/deferrals/",
                              "Parked handoffs",
                              "Once the release is current, Lane 1 writes the handoff of each of "
                              "its issues in that snapshot that has none, epics left out, and "
                              "gives a task-list entry to each of those and to each open "
                              "`tooling-exception` issue that already has a handoff.",
                              "`completed` in the snapshot from the Notes source step, and read by number any that "
                              "it lacks."],
    "Back to main": ["git fetch origin", "git merge --ff-only origin/main",
                     f"git worktree remove {WORKTREE}",
                     "git branch -d release/0.y.0", "git status --short",
                     "then ask the operator for the forced delete or leave the branch."],
}

# Every `gh` invocation in SKILL.md must match one of these (AC3: no step scans issues).
# A `gh api` call must also use only the HTTP method the skill uses on that path
# (post-verdict F1768 PV2): GET reads, POST creates (implicit with -f), PATCH closes
# the milestone. Any other method, e.g. DELETE or the PUT merge the gate refuses, fails.
GH_API = re.compile(r'gh api (?:-X [A-Za-z]+ )?"?repos/vitalharmony/harmonic-forge/'
                    r'(?P<path>milestones/<n>|milestones|issues/<r>'
                    r'|actions/runs\?head_sha=<sha>)"?(?=[\s`]|$)')
GH_API_METHODS = {
    "milestones": {"GET", "POST"},
    "milestones/<n>": {"GET", "PATCH"},
    "issues/<r>": {"GET"},
    "actions/runs?head_sha=<sha>": {"GET"},
}
GH_ALLOWED = [
    GH_API,
    re.compile(r"gh issue edit <N> --repo vitalharmony/harmonic-forge --milestone "),
    re.compile(r"gh pr create --repo vitalharmony/harmonic-forge --base main --head release/0\.y\.0 "),
    re.compile(r"gh pr checks <pr> --repo vitalharmony/harmonic-forge --watch --interval 30`"),
    re.compile(r"gh pr merge <pr> --repo vitalharmony/harmonic-forge --squash "
               r"--match-head-commit <40-hex sha>`"),
    re.compile(r"gh pr view <pr> -R vitalharmony/harmonic-forge --json mergeCommit "),
    re.compile(r"gh run watch <run id> --repo vitalharmony/harmonic-forge --interval 30 --exit-status`"),
    re.compile(r"gh run list -R vitalharmony/hrse --workflow board-dashboard\.yml -L 3 "
               r"--json createdAt,status,conclusion`"),
]


# Every push, tag, switch, checkout and reset in SKILL.md, in order
# (harmonic-forge#2138). Options before the verb count too: `git -C <path> switch`.
GIT_MOVES = re.compile(r"\bgit(?:\s+(?:-[cC]\s+\S+|--?[\w-]+(?:=\S+)?))*\s+"
                       r"(?:push|tag|switch|checkout|reset)\b[^`]*")
GIT_MOVES_ALLOWED = ["git switch main", "git push -u origin release/0.y.0",
                     'git tag -a v0.y.0 <merge sha> -m "v0.y.0"', "git push origin v0.y.0"]
#: The same for a repo with a branch workspace.
OTHER_GIT_MOVES = ["git switch main", "git switch -c release/0.y.0",
                   "git switch release/0.y.0", "git switch main",
                   "git switch release/0.y.0", *GIT_MOVES_ALLOWED[1:], "git switch main"]
# The sentences that only a branch workspace, a full gate or several repos print.
OTHER_REQUIRED = [
    "**Branch:** before any edit, `git switch -c release/0.y.0`. Edits on `main` are blocked",
    "If the release started again, the branch is already there: `git switch release/0.y.0`, then `git merge main`. ",
    "the view since the prior release's tag. If the release started again, run it on `main`: `git switch main`, "
    "the command, then `git switch release/0.y.0`. On the branch the log shows only the merge, not the changes "
    "that it brought from `main`.",
    "**Back to main:** `git switch main`, `git fetch origin`, `git merge --ff-only origin/main`, and confirm "
    "`git status --short` is empty. Then `git branch -d release/0.y.0`.",
    "Edit nothing in the branch while it runs. Run `mise run verify`.",
    "`git add notes/v0.y.0.md README.md docs/ROADMAP.md docs/PLAN.md`",
    "Do the same for `acme/infra`: each has its own `<n>` and closed count, and every milestone read, count and "
    "move in this file covers it too.",
    "- `SCAN Z milestone=<n>:closed: <reason>`, and the same line for `acme/infra`, each with its own prefix letter "
    "and milestone number",
    "run exactly one scan for each repo, each under its own line and with its own letter:",
    "Create, re-read and close the milestone in `acme/infra` the same way, before the publish; the proofs below "
    "cover their rows too.",
]
# The step references that no pinned sentence above holds: each names the right step.
STEP_REFS = [
    "If the release PR is merged, the Merge step and every step before it are finished: read the PR's",
    "The exceptions are the Notes source step (",
    "if the read in the Next milestone step finds no",
    "read each gap issue from the Notes source step",
    "before the Next milestone step creates the milestone",
    "the one the Clean and current step cleaned",
    "ROADMAP section already landed in the README and ROADMAP step",
    "with the command from the Milestone empty step,",
    "the publish in the Next milestone step is separate",
    "Nor does a tag on `origin` finish the Tag step:",
    "items in the snapshot from the Refinement pass step",
    "The F snapshot is the one the Open the next release step reads.",
]
# The commands that scan, merge or close: how often each may appear in the whole file.
ONLY = {"bounded_scan": 3, "gh pr merge": 1, "state=closed": 1}


def _api_method(call: str) -> str:
    """The HTTP method of one `gh api` call, read up to its closing backtick:
    explicit -X/--method, else POST when it sends fields (gh's default), else GET."""
    segment = call.split("`", 1)[0]
    methods = {m.upper() for m in
               re.findall(r"(?:^|\s)(?:-X\s*|--method(?:=|\s+))([A-Za-z]+)", segment)}
    if len(methods) > 1:
        return "AMBIGUOUS:" + ",".join(sorted(methods))
    if methods:
        return methods.pop()
    if re.search(r"(?:^|\s)(?:-[fF]|--(?:raw-)?field|--input)(?=[\s=]|$)", segment):
        return "POST"
    return "GET"


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def _steps() -> list[tuple[str, str]]:
    """(heading, body) per numbered step under `## Steps`, in document order."""
    text = TEXT
    section = re.search(r"^## Steps\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    if not section:
        return []
    body = section.group(1)
    heads = list(STEP_HEAD.finditer(body))
    out = []
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(body)
        out.append((m.group(2), body[m.start():end]))
    return out


class ReleaseSkillText(unittest.TestCase):
    def setUp(self):
        self.steps = _steps()
        self.assertTrue(self.steps, "SKILL.md has no numbered steps under ## Steps")

    def _step(self, prefix: str) -> tuple[int, str]:
        """(index, whitespace-collapsed body) of the one step whose heading starts with prefix."""
        hits = [i for i, (head, _) in enumerate(self.steps) if head.startswith(prefix)]
        self.assertEqual(len(hits), 1, f"want exactly one step headed {prefix!r}")
        return hits[0], _flat(self.steps[hits[0]][1])

    def _at(self, command: str) -> tuple[int, int]:
        """(step index, offset in that step) of the one step naming the command."""
        hits = [(i, _flat(body).index(_flat(command))) for i, (_, body) in enumerate(self.steps)
                if _flat(command) in _flat(body)]
        self.assertEqual(len(hits), 1, f"want exactly one step naming {command!r}")
        return hits[0]

    def test_every_step_is_present_in_order(self):
        """The whole sequence, so a swap, a move or a deleted step fails (preclose F1768 E)."""
        heads = [head for head, _ in self.steps]
        self.assertEqual(len(heads), len(ORDER), heads)
        for head, prefix in zip(heads, ORDER):
            self.assertTrue(head.startswith(prefix), f"{head!r} is not {prefix!r}")

    def test_every_step_names_its_commands(self):
        """One table for every step (preclose F1768 P7, P8, P10, P11; P4's CI rule)."""
        self.assertEqual(list(REQUIRED), ORDER)
        for prefix, needles in REQUIRED.items():
            _, body = self._step(prefix)
            for needle in needles:
                with self.subTest(step=prefix, needle=needle):
                    self.assertIn(_flat(needle), body)

    def test_every_gh_call_is_allowlisted(self):
        """Any `gh` spelling outside the allowlist fails, wrapped or not (preclose F1768 D, P6),
        path-prefixed or not (post-verdict F1768 PV1), and each API call uses only its
        path's method (post-verdict F1768 PV2)."""
        text = _flat(TEXT)
        # A `gh` after a `/` (`/usr/bin/gh`, `./gh`) is collected and fails: the allowlist
        # only admits the bare spelling.
        starts = [m.start() for m in re.finditer(r"(?<![\w.-])gh\s", text)]
        self.assertTrue(starts)
        for start in starts:
            call = text[start:]
            with self.subTest(call=call[:80]):
                self.assertNotEqual(text[start - 1:start], "/",
                                    "path-prefixed gh: " + text[max(0, start - 40):start + 80])
                self.assertTrue(any(p.match(call) for p in GH_ALLOWED), call[:120])
                api = GH_API.match(call)
                if api:
                    self.assertIn(_api_method(call), GH_API_METHODS[api.group("path")],
                                  call[:120])

    def test_the_live_checkout_never_leaves_main(self):
        """harmonic-forge#2138 AC2: only step 1 switches, and only to main. The whole file
        holds exactly four push, tag, switch, checkout or reset commands."""
        for text, allowed in ((TEXT, GIT_MOVES_ALLOWED), (OTHER_TEXT, OTHER_GIT_MOVES)):
            self.assertEqual([m.group(0) for m in GIT_MOVES.finditer(_flat(text))], allowed)

    def test_the_other_variants_keep_their_sentences(self):
        """harmonic-forge#2172: forge prints none of these."""
        for needle in OTHER_REQUIRED:
            with self.subTest(needle=needle):
                self.assertIn(needle, _flat(OTHER_TEXT))

    def test_every_step_reference_names_the_right_step(self):
        """The join checks that a title exists; this pins which one. An unlisted reference fails."""
        text = _flat(TEXT)
        for needle in STEP_REFS:
            self.assertIn(needle, text)
        pinned = [_flat(n) for n in (*STEP_REFS, *sum(REQUIRED.values(), []))]
        held = {i for needle in pinned for m in re.finditer(re.escape(needle), text) for i in range(*m.span())}
        heads = "|".join({re.split("[,(:.`]", head)[0].strip() for head, _ in self.steps})
        loose = [text[max(0, m.start() - 50):m.end()] for m in re.finditer(rf"\bthe (?:{heads}) step\b", text)
                 if not held.issuperset(range(*m.span()))]
        self.assertEqual(loose, [], "a step reference no pin holds")

    def test_no_scan_merge_or_close_is_added_anywhere(self):
        """Over the whole file, not only the numbered steps (harmonic-forge#2138)."""
        for text, only in ((TEXT, ONLY), (OTHER_TEXT, {**ONLY, "bounded_scan": 2})):
            self.assertEqual({command: _flat(text).count(command) for command in only}, only)

    def test_notes_never_read_the_mise_boundary(self):
        """Notes call version-minor directly, never via mise.toml (preclose F1768 P3)."""
        _, body = self._step("Notes source")
        self.assertIn("--boundary version-minor:.", body)
        self.assertNotIn("mise run transaction-log", body)

    def test_milestone_is_re_read_just_before_the_close(self):
        """Emptiness is re-checked right before the PATCH, not only at step 2 (preclose F1768 P5)."""
        _, body = self._step("Next milestone, then close")
        create = body.index("milestones -f title=0.<y+1>")
        reread = body.index(_flat(MILESTONE_READ))
        close = body.index(MILESTONE_CLOSE)
        self.assertLess(create, reread)
        self.assertLess(reread, close)
        self.assertIn("open_issues == 0", body[reread:close])

    def test_the_board_is_published_after_the_close(self):
        """harmonic-forge#2149: 0.4's board showed the closed release as open for hours."""
        step, offset = self._at(PUBLISH)
        closed_step, closed_offset = self._at(MILESTONE_CLOSE)
        self.assertEqual(step, closed_step)
        self.assertLess(closed_offset, offset)
        self.assertLess(step, len(self.steps) - 1)

    def test_merge_targets_the_release_pr_not_the_milestone(self):
        """`<n>` is the milestone; the PR is `<pr>`, bound at the push hold (preclose F1768 B)."""
        self.assertNotRegex(TEXT, r"pulls/<n>|gh pr \w+ <n>")

    def test_next_roadmap_section_lands_in_the_release_commit(self):
        """The `## 0.<y+1>` section is added before step 8's commit, never after the merge
        (preclose F1768 C)."""
        roadmap, _ = self._step("README and ROADMAP")
        commit, _ = self._step("Commit")
        self.assertLess(roadmap, commit)
        for head, body in self.steps[commit + 1:]:
            self.assertNotRegex(_flat(body), r"(?i)add[^.]*`## 0\.<y\+1>`", head)

    def test_steps_run_in_order(self):
        idx = {p: self._step(p)[0] for p in ("Milestone empty, read by number", "Branch",
                                             "Notes source", "Tag",
                                             "Verify installed",
                                             "Next milestone, then close")}
        self.assertLess(idx["Milestone empty, read by number"], idx["Branch"])
        self.assertLess(idx["Branch"], idx["Notes source"])
        self.assertLess(idx["Notes source"], idx["Tag"])
        self.assertEqual(idx["Verify installed"], idx["Tag"] + 1)
        self.assertLess(idx["Verify installed"], idx["Next milestone, then close"])

    def test_commit_comes_before_the_gate_in_both_texts(self):
        """harmonic-forge#2289: the light gate reads commits only."""
        for text in (TEXT, OTHER_TEXT):
            heads = [head for _, head in STEP_HEAD.findall(text)]
            commit = next(i for i, head in enumerate(heads) if head.startswith("Commit"))
            gate = next(i for i, head in enumerate(heads) if head.startswith("Gate"))
            self.assertLess(commit, gate, heads)

    def test_next_milestone_comes_before_the_close(self):
        read = self._at('select(.title=="0.<y+1>")')
        create = self._at("milestones -f title=0.<y+1>")
        close = self._at("-f state=closed")
        self.assertLess(read, close)
        self.assertLess(create, close)

    def test_release_is_the_go_for_push_merge_and_tag(self):
        """harmonic-forge#2149 AC1: one sentence grants all three. A reworded request for
        a go is not caught: no pattern can prove that none exists."""
        for command, prefix in (("git push -u origin release/0.y.0", "Push"),
                                ("gh pr merge <pr>", "Merge"),
                                ("git tag -a v0.y.0", "Tag"), ("git push origin v0.y.0", "Tag")):
            index, body = self._step(prefix)
            self.assertEqual(self._at(command)[0], index, command)
            self.assertNotRegex(body, r"HOLD|for a go\b", prefix)
        text = _flat(TEXT)
        self.assertIn(_flat(
            "**`/release 0.y`, typed by the operator, is the go for the push, the merge and the "
            "tag**, also in a session that resumes the release. Never ask for any of them again. "
            "The skill stops only where a step says to stop and ask: the notes review, a failed "
            "check, or a ruling a step needs. This is the same in every repo that uses this skill, "
            "and a shared step wins over anything an added step says. Nothing in this skill closes "
            "an issue: the milestone closes, issues do not."), text)

    def test_the_release_can_resume(self):
        """harmonic-forge#2149 AC4: one record at a fixed path, and live state wins."""
        section = re.search(r"^## Record and resuming\n(.*?)(?=^## )",
                            TEXT, re.M | re.S)
        self.assertIsNotNone(section)
        body = _flat(section.group(1))
        for needle in (RECORD, "run the skill's `read` command again and never reuse an old copy of this file.",
                       "After every step, write the last step finished, by its title, the operator's "
                       "`/release` line, and each value it produced: `<n>`, `<r>`, the closed "
                       "count, the worktree, `<pr>`, the head SHA and the merge "
                       "SHA.",
                       "check the worktree, the PR, the tag on `origin` and the milestone live, "
                       "and continue at the first step not done. Live state wins over the "
                       "record, but a closed milestone does not finish its step: that step is "
                       "done only when the record shows its own publish is no longer open. "
                       "Nor does a tag on `origin` finish the Tag step: it is done only when the record "
                       "says so. "
                       "If the release PR is merged, the Merge step and every step before it are finished: "
                       "read the PR's head SHA and merge commit if the record lacks them. "
                       "Until then, if the record says that the release started again, only the steps it lists "
                       "since then are finished: a worktree or a PR that is there proves nothing. "
                       "A check or CI result counts only for the head SHA it ran on."):
            with self.subTest(needle=needle):
                self.assertIn(_flat(needle), body)

    def test_the_0_4_ship_date_is_the_tag_date(self):
        """harmonic-forge#2149 AC9: v0.4.0 was tagged 2026-12-25 00:30 PST."""
        notes = (ROOT / "release-notes" / "v0.4.0.md").read_text(encoding="utf-8")
        roadmap = (ROOT / "docs" / "ROADMAP.md").read_text(encoding="utf-8")
        self.assertIn("Released 2026-12-25.", notes)
        self.assertIn("**Shipped 2026-12-25** as `v0.4.0`", roadmap)

    def test_consumer_check_runs_after_the_gate_and_before_the_push(self):
        """harmonic-forge#1925 AC1."""
        gate, _ = self._step("Gate")
        check, _ = self._step("Consumer check")
        push, _ = self._step("Push")
        self.assertEqual(check, gate + 1)
        self.assertLess(check, push)

    def test_refinement_pass_runs_after_the_close_and_before_back_to_main(self):
        """harmonic-forge#1925 fold AC1, AC3."""
        close, _ = self._step("Next milestone, then close")
        refine, _ = self._step("Refinement pass")
        opening, _ = self._step("Open the next release")
        back, _ = self._step("Back to main")
        self.assertEqual((refine, opening, back), (close + 1, close + 2, close + 3))
        self.assertIn("after the milestone close", self.steps[refine][0])

    def test_the_holds_allow_only_named_scans(self):
        """harmonic-forge#1925 fold AC2, harmonic-forge#2138 AC3: two named exceptions,
        one scan each, still forbidden elsewhere."""
        holds = _flat(re.search(r"^## Holds\n(.*?)(?=^## )", TEXT,
                                re.M | re.S).group(1))
        self.assertIn("Never scan issues", holds)
        self.assertIn("The exceptions are the Notes source step (`SCAN F milestone=<n>:closed`), and an "
                      "added step that names its own `SCAN` line; each is one `bounded_scan.py` call "
                      "under its own operator line, and a release that starts again runs it again "
                      "under the same line.", holds)
        self.assertIn("Scanning stays forbidden everywhere else in this skill.", holds)
        for head, body in self.steps:
            allowed = head.startswith(("Notes source", "Refinement pass"))
            self.assertEqual(body.count("bounded_scan"), 1 if allowed else 0, head)

    def test_the_description_is_true_in_every_repo(self):
        """harmonic-forge#2172: it is one line for all subscribers, so it names no repo's own step."""
        front = SKILL.read_text(encoding="utf-8").split("---")[1]
        for phrase in ("Typing `/release X.Y` approves the push, merge and tag", "never closes an issue",
                       "the repo's own added steps from its profile", "Refuses to start in a repo with no "
                       "release profile"):
            self.assertIn(phrase, front)
        self.assertNotRegex(front, r"(?i)consumer check|refinement pass|forge")

    def test_the_skill_file_sends_the_reader_to_the_joined_text(self):
        """harmonic-forge#2172: the template is never followed as it stands."""
        top = _flat(SKILL.read_text(encoding="utf-8").split(release_profile.TEMPLATE_MARK)[0])
        for phrase in ("**never follow this file directly.**",
                       "`python3 ~/harmonic-forge/skills/release/release_profile.py read --project-root "
                       "<this repo's main checkout> --version <X.Y> > <scratch path>`",
                       "If it exits 1, stop and tell the operator what it printed; never fall back to "
                       "another repo's profile."):
            self.assertIn(phrase, top)

    def test_steps_are_named_by_title_never_by_number(self):
        """harmonic-forge#2172: the join checks each title; a number would go stale."""
        self.assertNotRegex(_flat(TEXT.replace("## Steps\n", "")), r"(?i)\bsteps?[ -]\d")

    def test_forge_links_the_skill(self):
        manifest = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))
        self.assertIn("release", manifest["skills"])
        self.assertTrue(SKILL.is_file())


if __name__ == "__main__":
    unittest.main()
