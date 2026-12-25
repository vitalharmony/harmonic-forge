"""harmonic-forge#1768: the forge release skill states its steps in order.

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
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skills" / "release" / "SKILL.md"
MANIFEST = ROOT / ".claude" / "platform-skills.toml"

STEP_HEAD = re.compile(r"^\s*(\d+)\.\s+\*\*(.+?)\*\*", re.M)

ORDER = ["Clean and current", "Milestone empty, read by number", "Branch",
         "Notes source", "Draft", "README and ROADMAP", "Gate", "Consumer check", "Commit",
         "Push", "CI", "Merge", "Tag",
         "Verify installed", "Next milestone, then close", "Refinement pass",
         "Open the next release", "Back to main"]

# harmonic-forge#1925: every `step N` phrase in SKILL.md -> the heading prefix the
# step it names must carry. A renumbering that leaves a reference stale fails here,
# and a new reference the table does not list fails too.
STEP_REFS = {
    "step 4's notes source": "Notes source",
    "and step 16's refinement pass": "Refinement pass",
    "if step 15's read finds": "Next milestone, then close",
    "run step 15's create command": "Next milestone, then close",
    "`state_reason` in step 4's snapshot (": "Notes source",
    "rerun step 4's log": "Notes source",
    "which step 4's log reads": "Notes source",
    "commit them as in step 9": "Commit",
    "on the PR head step 11 checked": "CI",
    "on the head step 12 merged": "Merge",
    "go back to step 13's push": "Tag",
    "start again at step 7": "Gate",
    "do what step 10 says": "Push",
    "read as in step 11 on": "CI",
    "From here until step 14 is done": "Verify installed",
    "`completed` in step 4's snapshot": "Notes source",
    "items in step 16's snapshot": "Refinement pass",
    "reads the draft before step 9": "Commit",
    "before step 15 creates the milestone": "Next milestone, then close",
    "the one step 1 cleaned": "Clean and current",
    "already landed in step 6": "README and ROADMAP",
    "with step 2's command": "Milestone empty, read by number",
    "arrived since step 2": "Milestone empty, read by number",
    "step 15's publish is separate": "Next milestone, then close",
    "with step 15's command": "Next milestone, then close",
}
CONSUMER_CHECK = "python3 skills/release/consumer_check.py table"
CONSUMER_NOTES = "python3 skills/release/consumer_check.py notes --log <scratch path>"
SCAN = "python3 tools/gh/bounded_scan.py --repo F --scope open-issues"
CLOSED_SCAN = "python3 tools/gh/bounded_scan.py --repo F --scope milestone=<n>:closed"
WORKTREE = "~/Harmonic_Projects/.worktrees/harmonic-forge-release-0.y.0"

RECORD = "~/Harmonic_Projects/reports/release-reviews/forge-v0.y.0/release.md"
MERGE_LINE = ("gh pr merge <pr> --repo vitalharmony/harmonic-forge --squash "
              "--match-head-commit <40-hex sha>")
COUNT_MOVED = "Re-read the milestone. If `closed_issues` is no longer the closed count, "
MILESTONE_READ = ("gh api repos/vitalharmony/harmonic-forge/milestones/<n> "
                  "--jq '{title,open_issues,closed_issues}'")
NOTHING_MERGED = "`git merge-base --is-ancestor origin/main release/0.y.0`"
CUT_SCAN = "if the snapshot's `truncated` is true or it holds no items, stop"
MILESTONE_CLOSE = "gh api -X PATCH repos/vitalharmony/harmonic-forge/milestones/<n> -f state=closed"
PUBLISH = "mise run sprint-summary-publish"
ROUTES = ("python3 -c 'import sys; sys.path.insert(0,\"tools/routing\"); import route_store as s; "
          "print(sorted({int(e[\"attrs\"][\"path\"]) for e in "
          "s.load(\"vitalharmony/harmonic-forge#<r>\")}))'")
LOG = "python3 tools/transaction-log/transaction_log.py --project-root . "

# Step heading prefix -> strings its own body must contain (AC1: each step names its command).
REQUIRED = {
    "Clean and current": ["git switch main", "git fetch origin",
                          "git merge --ff-only origin/main", "HEAD == origin/main",
                          "then require `HEAD == origin/main` and `git status --short` "
                          "empty. Stop otherwise. From here until step 14 is done, merge "
                          "nothing else to forge `main`,"],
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
                                        "- `SCAN F open-issues: <reason>` "
                                        "- `BATCH F<r>`, filled in with the checked issue",
                                        "The merge gate does not read chat",
                                        "check it the same way before showing its `BATCH` line.",
                                        "Ask again only for one that has lapsed.",
                                        "gh issue edit <N> --repo vitalharmony/harmonic-forge --milestone",
                                        "create command first",
                                        "gh api repos/vitalharmony/harmonic-forge/issues/<r> --jq "
                                        "'{title,state,milestone:.milestone.title,"
                                        "labels:[.labels[].name]}'",
                                        "before any release work starts",
                                        "must show it open, not in the milestone being closed, "
                                        "and without the `tooling-exception` label."],
    "Branch": [f"git worktree add --no-track {WORKTREE} -b release/0.y.0 main",
               "Cut it from the live `main`, which step 4's log reads, never `origin/main`.",
               "Every edit, the gate, the commit and the push run in that worktree.",
               "The live checkout stays on `main` throughout"],
    "Notes source": [LOG + "--boundary version-minor:. --all --out <scratch path>",
                     "Read the milestone again and keep its `closed_issues` as the closed "
                     "count. Then, under the operator's `SCAN F milestone=<n>:closed` line, "
                     f"run exactly one scan: `{CLOSED_SCAN}`",
                     "The issues are in `pages[].items[]`; there is no top-level `items`",
                     "drop every item that carries `pull_request`, and if the snapshot's "
                     "`truncated` is true or no issue is left, stop and ask the operator. "
                     "All its items, pull requests included, must number the closed count. If "
                     "they do not, the script served a saved snapshot, which it does for 15 "
                     "minutes: once those have passed, read the count and scan again. If they "
                     "still differ, stop and ask the operator. "
                     "Reconcile the issues with the log. If there is a gap, stop and ask the "
                     "operator about each one."],
    "Draft": ["release-notes/v0.y.0.md", "Consumer changes", CONSUMER_NOTES,
              "Unlinked entries",
              "one issue count for each `state_reason` in step 4's snapshot (`completed`, "
              "`not_planned`, `duplicate`), which must add up to its items that are not pull "
              "requests.", "run in the background with its output to a file",
              "Then stop and ask: the operator reads the draft before step 9."],
    "README and ROADMAP": ["README.md", "docs/ROADMAP.md", "## 0.<y+1>",
                           "the same issue counts as the notes"],
    "Gate": ["in the release worktree, in the background with its output to a file; it must "
             "pass. Edit nothing in the worktree while it runs.",
             "Run `mise run local-check` only when both hold: `git status --short` and "
             "`git diff --name-only origin/main...HEAD` together list nothing but "
             "`release-notes/v0.y.0.md`, `README.md` and `docs/ROADMAP.md`; and main's CI, "
             "read as in step 11 on the SHA `git merge-base HEAD origin/main` prints, is "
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
    "Commit": ["git add release-notes/v0.y.0.md README.md docs/ROADMAP.md",
               "write the message to a file and run `git commit -F <file>`, in the release "
               "worktree.",
               "If a restart from the gate leaves nothing to commit, go on to the push."],
    "Push": ["First prove that the notes cover all of `main`: `git fetch origin`, then "
                   f"{NOTHING_MERGED} must exit 0. If it does not, correct the notes first "
                   "and take `main` in last, so a remedy that stops partway still fails this "
                   "check. A resumed session starts the remedy again from here: it never takes "
                   "`<notes sha>` from a `main` it did not log. "
                   "Fast-forward the live checkout, keep its `git rev-parse main` as "
                   "`<notes sha>`, and rerun step 4's log there. Read each new issue by "
                   "number, correct the notes, the counts and the ROADMAP line, stop and "
                   "ask the operator to read what changed, and commit "
                   "them as in step 9. Only then, in the release worktree, "
                   "`git merge <notes sha>`, and start again at step 7. "
                   "Then re-read the milestone. If `closed_issues` is no longer the closed "
                   "count, stop and ask the operator which issue it was, correct the notes, "
                   "the counts and the ROADMAP line, stop and ask the operator to read what "
                   "changed, commit them, keep the new count, and run "
                   "the gate again. Then, in the release worktree, "
                   "`git push -u origin release/0.y.0`",
                   "open the PR with no closing keyword in the body",
                   "gh pr create --repo vitalharmony/harmonic-forge --base main "
                   "--head release/0.y.0 --title \"Release v0.y.0 (harmonic-forge#<r>)\" "
                   "--body-file <file>",
                   "`<pr>`", "it has no line about `BATCH`. Right after the PR opens, and "
                   "again after CI, run `python3 tools/hooks/batch_preflight.py "
                   "--key F<r>`, and clear anything it names before the merge. If it says "
                   "`no live BATCH` or `no live authorization`, tell the operator at once, "
                   "with the filled-in `BATCH F<r>` line; never wait for the merge."],
    "CI": ['gh api "repos/vitalharmony/harmonic-forge/actions/runs?head_sha=<sha>"',
           "wait in the background with `timeout 2400 gh pr checks <pr> --repo "
           "vitalharmony/harmonic-forge --watch --interval 30`",
           "full 40-character head SHA",
           "Require at least one run, and every run `status` `completed` with `conclusion` "
           "`success`.",
           "An empty run list counts as pending", "Never merge on red or pending"],
    "Merge": [f"`{MERGE_LINE}`", "alone in its own Bash call",
                    "Keep `--repo`: the merge gate does not accept `-R` under a `BATCH` line.",
                    "approves within 60 minutes of the prompt; after that, run the same line "
                    "again.",
                    "gh pr view <pr> -R vitalharmony/harmonic-forge --json mergeCommit "
                    "--jq .mergeCommit.oid",
                    COUNT_MOVED + "do not merge: correct the notes as the push step says, "
                    "push again, and go back to the CI step for the new head. Otherwise run "
                    "`git fetch origin` and "
                    "`git merge-base --is-ancestor origin/main <40-hex sha>`, on the PR head "
                    "step 11 checked and never on the local branch. If it does not exit 0, "
                    "do not merge: do what step 10 says",
                    "A batch-merge authorization is the operator's to mint."],
    "Tag": ["The merge happened on GitHub, so `git fetch origin` "
                  "first. Then `git merge-base --is-ancestor <merge sha>^ <40-hex sha>`, on "
                  "the head step 12 merged, must exit 0. If it does not, something merged "
                  "just before the release: do not tag, and ask the operator. If "
                  "`git rev-parse -q --verify \"v0.y.0^{commit}\"` prints the merge SHA, a "
                  "cleared session already made the tag: only push it. If it prints another "
                  "SHA, stop and ask the operator.",
                  "Annotated tag on the full merge SHA: "
                  '`git tag -a v0.y.0 <merge sha> -m "v0.y.0"`',
                  "git push origin v0.y.0"],
    "Verify installed": ["before anything else merges:** in the live checkout, "
                         "`git fetch origin --tags`", "git merge --ff-only origin/main",
                         "`git ls-remote --exit-code --tags origin v0.y.0` must exit 0 (exit 2 "
                         "means the tag never reached GitHub: go back to step 13's push; on any "
                         "other exit, stop and ask the operator), "
                         "`git describe --tags --exact-match` must print `v0.y.0`, "
                         "`git status --short` must be empty, and",
                         "python3 tools/lane/check_installed_lane_sources.py "
                         "--expected-root tools/lane", "must exit 0",
                         "Post all four outputs on `<r>`", "mise run lane-comment",
                         "If something merged first, never move the tag: report it and let the "
                         "operator rule on what counts as installed.",
                         "Then compare the ship date in the notes and `docs/ROADMAP.md` with "
                         "the tag's own, `git for-each-ref refs/tags/v0.y.0 "
                         "--format='%(taggerdate:short)'`. If they differ, correct both files "
                         "in the next PR; never move or remake the tag."],
    "Next milestone, then close": ["start only once the installed-check comment is posted "
                                   "and read back.",
                                   'select(.title=="0.<y+1>")',
                                   "gh api repos/vitalharmony/harmonic-forge/milestones -f title=0.<y+1>",
                                   MILESTONE_READ,
                                   "and require `open_issues == 0`; if an issue arrived since "
                                   "step 2, stop and ask the operator. If only "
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
                                   "all four pass."],
    "Refinement pass": ["never blocks the tag",
                        "Under the operator's `SCAN F open-issues` line, run exactly one "
                        f"unprojected scan: `{SCAN}`",
                        "the issues are in `pages[].items[]`",
                        CUT_SCAN.replace("if the", "If the") + " this pass and ask the operator",
                        "~/Harmonic_Projects/reports/release-reviews/forge-v0.y.0/",
                        "ledger.json", "harmonic-forge#1788",
                        "python3 tools/rules/query_rules.py --duplicates",
                        "python3 tools/memory/memory_triage.py --counts",
                        "at most 10 reductions", 'reported as "late", with no rescan',
                        "Review `Later`", "as proposals for the operator to rule on"],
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
                              "`completed` in step 4's snapshot, and read by number any that "
                              "it lacks.",
                              "After the operator's rulings have moved issues, write a second "
                              "publish in the record as an open step and publish the "
                              "board once more with step 15's command, at least 30 minutes "
                              "after the last publish, so the next release's counts are right. "
                              "Require its first and third proofs again, against the time of the "
                              "last move, and that every moved issue's row in the capture shows "
                              "its new `milestone`",
                              "Clear it only when all three pass.",
                              "The skill reports done only when no publish is still open in "
                              "the record."],
    "Back to main": ["git fetch origin", "git merge --ff-only origin/main",
                     f"git worktree remove {WORKTREE}",
                     "git branch -d release/0.y.0", "git status --short",
                     "then ask the operator for the forced delete or leave the branch."],
}

# Every "ask the operator" in the push, merge and tag steps, with the words after it: a
# failed check or a ruling. An added one, such as a request for a go, fails (AC1).
ASKS = re.compile(r"ask the operator\b[^.,]*", re.I)
ASKS_ALLOWED = {
    "Push": ["ask the operator to read what changed", "ask the operator which issue it was",
             "ask the operator to read what changed"],
    "Merge": [],
    "Tag": ["ask the operator", "ask the operator"],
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
    re.compile(r"gh run list -R vitalharmony/hrse --workflow board-dashboard\.yml -L 3 "
               r"--json createdAt,status,conclusion`"),
]


# Every push, tag, switch, checkout and reset in SKILL.md, in order
# (harmonic-forge#2138). Options before the verb count too: `git -C <path> switch`.
GIT_MOVES = re.compile(r"\bgit(?:\s+(?:-[cC]\s+\S+|--?[\w-]+(?:=\S+)?))*\s+"
                       r"(?:push|tag|switch|checkout|reset)\b[^`]*")
GIT_MOVES_ALLOWED = ["git switch main", "git push -u origin release/0.y.0",
                     'git tag -a v0.y.0 <merge sha> -m "v0.y.0"', "git push origin v0.y.0"]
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
    text = SKILL.read_text(encoding="utf-8")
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
        hits = [(i, _flat(body).index(command)) for i, (_, body) in enumerate(self.steps)
                if command in _flat(body)]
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
        text = _flat(SKILL.read_text(encoding="utf-8"))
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
        text = _flat(SKILL.read_text(encoding="utf-8"))
        self.assertEqual([m.group(0) for m in GIT_MOVES.finditer(text)], GIT_MOVES_ALLOWED)

    def test_no_scan_merge_or_close_is_added_anywhere(self):
        """Over the whole file, not only the numbered steps (harmonic-forge#2138)."""
        text = _flat(SKILL.read_text(encoding="utf-8"))
        self.assertEqual({command: text.count(command) for command in ONLY}, ONLY)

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
        self.assertNotRegex(SKILL.read_text(encoding="utf-8"), r"pulls/<n>|gh pr \w+ <n>")

    def test_next_roadmap_section_lands_in_the_release_commit(self):
        """The `## 0.<y+1>` section is added before step 8's commit, never after the merge
        (preclose F1768 C)."""
        roadmap, _ = self._step("README and ROADMAP")
        commit, _ = self._step("Commit")
        self.assertLess(roadmap, commit)
        for head, body in self.steps[commit + 1:]:
            self.assertNotRegex(body, r"(?i)add[^.]*`## 0\.<y\+1>`", head)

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

    def test_next_milestone_comes_before_the_close(self):
        read = self._at('select(.title=="0.<y+1>")')
        create = self._at("milestones -f title=0.<y+1>")
        close = self._at("-f state=closed")
        self.assertLess(read, close)
        self.assertLess(create, close)

    def test_release_is_the_go_for_push_merge_and_tag(self):
        """harmonic-forge#2149 AC1: one sentence grants all three, and none asks for a go."""
        for command, prefix in (("git push -u origin release/0.y.0", "Push"),
                                ("gh pr merge <pr>", "Merge"),
                                ("git tag -a v0.y.0", "Tag"), ("git push origin v0.y.0", "Tag")):
            index, body = self._step(prefix)
            self.assertEqual(self._at(command)[0], index, command)
            self.assertNotRegex(body, r"HOLD|for a go\b", prefix)
            self.assertEqual(ASKS.findall(body), ASKS_ALLOWED[prefix], prefix)
        text = _flat(SKILL.read_text(encoding="utf-8"))
        self.assertIn("**`/release 0.y`, typed by the operator, is the go for the push, the "
                      "merge and the tag**, also in a session that resumes the release. Never "
                      "ask for any of them again. The skill stops only where a step says to stop "
                      "and ask: the notes review, a failed check, or a ruling a step needs. "
                      "Nothing in this skill closes an issue: the milestone closes, issues do "
                      "not.", text)

    def test_the_release_can_resume(self):
        """harmonic-forge#2149 AC4: one record at a fixed path, and live state wins."""
        section = re.search(r"^## Record and resuming\n(.*?)(?=^## )",
                            SKILL.read_text(encoding="utf-8"), re.M | re.S)
        self.assertIsNotNone(section)
        body = _flat(section.group(1))
        for needle in (RECORD, "After every step, write the last step finished, the operator's "
                       "`/release` line, and each value it produced: `<n>`, `<r>`, the closed "
                       "count, the worktree, `<notes sha>`, `<pr>`, the head SHA and the merge "
                       "SHA.",
                       "check the worktree, the PR, the tag on `origin` and the milestone live, "
                       "and continue at the first step not done. Live state wins over the "
                       "record, but a closed milestone does not finish its step: that step is "
                       "done only when the record shows no open publish. "
                       "A check or CI result counts only for the head SHA it ran on. "
                       "The push step's remedy for a moved `main` always starts again from its "
                       "beginning."):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)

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

    def test_the_holds_allow_only_the_two_named_scans(self):
        """harmonic-forge#1925 fold AC2, harmonic-forge#2138 AC3: two named exceptions,
        one scan each, still forbidden elsewhere."""
        holds = _flat(re.search(r"^## Holds\n(.*?)(?=^## )", SKILL.read_text(encoding="utf-8"),
                                re.M | re.S).group(1))
        self.assertIn("Never scan issues", holds)
        self.assertIn("exactly two exceptions", holds)
        self.assertIn("step 4's notes source (`SCAN F milestone=<n>:closed`)", holds)
        self.assertIn("step 16's refinement pass (`SCAN F open-issues`)", holds)
        self.assertIn("each one `bounded_scan.py` call under its own operator line", holds)
        self.assertIn("Scanning stays forbidden everywhere else in this skill.", holds)
        for head, body in self.steps:
            allowed = head.startswith(("Notes source", "Refinement pass"))
            self.assertEqual(body.count("bounded_scan"), 1 if allowed else 0, head)

    def test_description_names_the_consumer_check_and_the_refinement_pass(self):
        """harmonic-forge#1925 fold AC4."""
        front = SKILL.read_text(encoding="utf-8").split("---")[1]
        self.assertIn("consumer check", front)
        self.assertIn("refinement pass", front)
        self.assertIn("installed check", front)
        self.assertNotIn("boundary switch", front)

    def test_every_step_reference_names_the_right_step(self):
        """harmonic-forge#1925 fold AC1: references resolve after the renumbering."""
        text = _flat(SKILL.read_text(encoding="utf-8"))
        heads = [head for head, _ in self.steps]
        covered: set[int] = set()
        for phrase, prefix in STEP_REFS.items():
            with self.subTest(phrase=phrase):
                starts = [m.start() for m in re.finditer(re.escape(phrase), text)]
                self.assertEqual(len(starts), 1, f"want {phrase!r} exactly once")
                number = int(re.search(r"step (\d+)", phrase).group(1))
                self.assertTrue(heads[number - 1].startswith(prefix),
                                f"{phrase!r} names step {number}, {heads[number - 1]!r}")
                covered.add(starts[0] + phrase.index("step "))
        unlisted = [text[m.start():m.start() + 40] for m in re.finditer(r"\bsteps? \d+", text)
                    if m.start() not in covered]
        self.assertEqual(unlisted, [], "a step reference STEP_REFS does not list")

    def test_forge_links_the_skill(self):
        manifest = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))
        self.assertIn("release", manifest["skills"])
        self.assertTrue(SKILL.is_file())


if __name__ == "__main__":
    unittest.main()
