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
         "HOLD: push", "CI", "HOLD: merge", "HOLD: tag",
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
    "on the head step 12 merged": "HOLD: merge",
    "go back to step 13's push": "HOLD: tag",
    "start again at step 7": "Gate",
    "do what step 10 says": "HOLD: push",
    "until step 14 is done": "Verify installed",
    "`completed` in step 4's snapshot": "Notes source",
    "items in step 16's snapshot": "Refinement pass",
    "reads the draft before step 9": "Commit",
    "before step 15 creates the milestone": "Next milestone, then close",
    "the one step 1 cleaned": "Clean and current",
    "already landed in step 6": "README and ROADMAP",
    "with step 2's command": "Milestone empty, read by number",
    "arrived since step 2": "Milestone empty, read by number",
}
CONSUMER_CHECK = "python3 skills/release/consumer_check.py table"
CONSUMER_NOTES = "python3 skills/release/consumer_check.py notes --log <scratch path>"
SCAN = "python3 tools/gh/bounded_scan.py --repo F --scope open-issues"
CLOSED_SCAN = "python3 tools/gh/bounded_scan.py --repo F --scope milestone=<n>:closed"
WORKTREE = "~/Harmonic_Projects/.worktrees/harmonic-forge-release-0.y.0"

MILESTONE_READ = ("gh api repos/vitalharmony/harmonic-forge/milestones/<n> "
                  "--jq '{title,open_issues,closed_issues}'")
NOTHING_MERGED = "`git merge-base --is-ancestor origin/main release/0.y.0`"
CUT_SCAN = "if the snapshot's `truncated` is true or it holds no items, stop"
MILESTONE_CLOSE = "gh api -X PATCH repos/vitalharmony/harmonic-forge/milestones/<n> -f state=closed"
LOG = "python3 tools/transaction-log/transaction_log.py --project-root . "

# Step heading prefix -> strings its own body must contain (AC1: each step names its command).
REQUIRED = {
    "Clean and current": ["git switch main", "git fetch origin",
                          "git merge --ff-only origin/main", "HEAD == origin/main",
                          "then require `HEAD == origin/main` and `git status --short` "
                          "empty. Stop otherwise."],
    "Milestone empty, read by number": [MILESTONE_READ,
                                        "require `open_issues == 0`. If issues remain open, stop "
                                        "and ask the operator. Move only issues the operator "
                                        "names by number,",
                                        "Then ask the operator for the release's tracking issue "
                                        "`<r>`",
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
                     "Then ask the operator for one `SCAN F milestone=<n>:closed: <reason>` "
                     f"line. Under it, run exactly one scan: `{CLOSED_SCAN}`",
                     "drop every item that carries `pull_request`, and if the snapshot's "
                     "`truncated` is true or no issue is left, stop and ask the operator. "
                     "Reconcile the issues with the log, and name each gap to the operator."],
    "Draft": ["release-notes/v0.y.0.md", "Consumer changes", CONSUMER_NOTES,
              "Unlinked entries",
              "one issue count for each `state_reason` in step 4's snapshot (`completed`, "
              "`not_planned`, `duplicate`), which must add up to its items that are not pull "
              "requests.", "The operator reads the draft before step 9."],
    "README and ROADMAP": ["README.md", "docs/ROADMAP.md", "## 0.<y+1>",
                           "the same issue counts as the notes"],
    "Gate": ["`mise run check`, in the release worktree; it must pass."],
    "Consumer check": ["from the live checkout", CONSUMER_CHECK, "sync_rules.py --verify --project <path>",
                       "tools/registry/effects.py validate --repo-root <path>",
                       "tools/lane/check_installed_lane_sources.py",
                       "pass / fail / unreachable / n.a.", "never pass",
                       "Show every `fail` or `unreachable` row to the operator as a numbered "
                       "finding before the push hold; the operator rules on each.",
                       "edits no consumer repo",
                       "makes no network call", "exits 2"],
    "Commit": ["git add release-notes/v0.y.0.md README.md docs/ROADMAP.md", "git commit",
               "in the release worktree"],
    "HOLD: push": ["First prove that the notes cover all of `main`: `git fetch origin`, then "
                   f"{NOTHING_MERGED} must exit 0. If it does not, correct the notes first "
                   "and take `main` in last, so a remedy that stops partway still fails this "
                   "check. A resumed session starts the remedy again from here: it never takes "
                   "`<notes sha>` from a `main` it did not log. "
                   "Fast-forward the live checkout, keep its `git rev-parse main` as "
                   "`<notes sha>`, and rerun step 4's log there. Read each new issue by "
                   "number, correct the notes, the counts and the ROADMAP line, and commit "
                   "them as in step 9. Only then, in the release worktree, "
                   "`git merge <notes sha>`, and start again at step 7. Ask the operator. "
                   "Then, in the release worktree, "
                   "`git push -u origin release/0.y.0`",
                   "open the PR with no closing keyword in the body",
                   "gh pr create --repo vitalharmony/harmonic-forge --base main "
                   "--head release/0.y.0 --title \"Release v0.y.0 (harmonic-forge#<r>)\" "
                   "--body-file <file>",
                   "`<pr>`", "Rerun it after CI with `python3 tools/hooks/batch_preflight.py "
                   "--key F<r>`, and clear anything it names before the merge hold."],
    "CI": ['gh api "repos/vitalharmony/harmonic-forge/actions/runs?head_sha=<sha>"',
           "full 40-character head SHA",
           "Require at least one run, and every run `status` `completed` with `conclusion` "
           "`success`.",
           "An empty run list counts as pending", "Never merge on red or pending"],
    "HOLD: merge": ["gh pr merge <pr> -R vitalharmony/harmonic-forge --squash "
                    "--match-head-commit <40-hex sha>", "alone in its own Bash call",
                    "gh pr view <pr> -R vitalharmony/harmonic-forge --json mergeCommit "
                    "--jq .mergeCommit.oid",
                    "Ask the operator, and say that nothing else merges to forge `main` from "
                    "that go until step 14 is done. After the go, run `git fetch origin` and "
                    "`git merge-base --is-ancestor origin/main <40-hex sha>`, on the PR head "
                    "step 11 checked and never on the local branch. If it does not exit 0, "
                    "do not merge: do what step 10 says",
                    "A batch-merge authorization is the operator's to mint."],
    "HOLD: tag": ["Ask the operator. The merge happened on GitHub, so `git fetch origin` "
                  "first. Then `git merge-base --is-ancestor <merge sha>^ <40-hex sha>`, on "
                  "the head step 12 merged, must exit 0. If it does not, something merged "
                  "just before the release: do not tag, and ask the operator.",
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
                         "operator rule on what counts as installed."],
    "Next milestone, then close": ['select(.title=="0.<y+1>")',
                                   "gh api repos/vitalharmony/harmonic-forge/milestones -f title=0.<y+1>",
                                   MILESTONE_READ,
                                   "and require `open_issues == 0`; if an issue arrived since "
                                   "step 2, stop and ask the operator. Then close it: "
                                   f"`{MILESTONE_CLOSE}`",
                                   "r.current_release("],
    "Refinement pass": ["never blocks the tag",
                        "Ask the operator for one `SCAN F open-issues: <reason>` line. Under "
                        f"it, run exactly one unprojected scan: `{SCAN}`",
                        CUT_SCAN.replace("if the", "If the") + " this pass and ask the operator",
                        "~/Harmonic_Projects/reports/release-reviews/forge-v0.y.0/",
                        "ledger.json", "harmonic-forge#1788",
                        "python3 tools/rules/query_rules.py --duplicates",
                        "python3 tools/memory/memory_triage.py --counts",
                        "at most 10 reductions", 'reported as "late", with no rescan',
                        "Review `Later`", "as proposals for the operator to rule on"],
    "Open the next release": ["The operator rules on both, and nothing is moved or filed "
                              "without that.", "committed-core issue numbers",
                              "never above 11",
                              "~/.claude/state/belt/candidates/deferrals/",
                              "Parked handoffs"],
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
    re.compile(r"gh pr merge <pr> -R vitalharmony/harmonic-forge --squash "
               r"--match-head-commit <40-hex sha>`"),
    re.compile(r"gh pr view <pr> -R vitalharmony/harmonic-forge --json mergeCommit "),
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
                                             "Notes source", "HOLD: tag",
                                             "Verify installed",
                                             "Next milestone, then close")}
        self.assertLess(idx["Milestone empty, read by number"], idx["Branch"])
        self.assertLess(idx["Branch"], idx["Notes source"])
        self.assertLess(idx["Notes source"], idx["HOLD: tag"])
        self.assertEqual(idx["Verify installed"], idx["HOLD: tag"] + 1)
        self.assertLess(idx["Verify installed"], idx["Next milestone, then close"])

    def test_next_milestone_comes_before_the_close(self):
        read = self._at('select(.title=="0.<y+1>")')
        create = self._at("milestones -f title=0.<y+1>")
        close = self._at("-f state=closed")
        self.assertLess(read, close)
        self.assertLess(create, close)

    def test_push_merge_and_tag_are_holds(self):
        for command in ("git push -u origin release/0.y.0", "gh pr merge <pr>",
                        "git tag -a v0.y.0", "git push origin v0.y.0"):
            head, _ = self.steps[self._at(command)[0]]
            self.assertTrue(head.startswith("HOLD"), f"step naming {command!r} is not a HOLD")
            body = self._step(head)[1]
            self.assertLess(body.index("Ask the operator"), body.index(command), head)
        text = _flat(SKILL.read_text(encoding="utf-8"))
        self.assertIn("The **push, the merge and the tag** each stop and ask the operator for a "
                      "go. Nothing in this skill closes an issue: the milestone closes, issues "
                      "do not.", text)

    def test_consumer_check_runs_after_the_gate_and_before_the_push_hold(self):
        """harmonic-forge#1925 AC1."""
        gate, _ = self._step("Gate")
        check, _ = self._step("Consumer check")
        push, _ = self._step("HOLD: push")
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
