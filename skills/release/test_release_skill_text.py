"""harmonic-forge#1768: the forge release skill states its steps in order.

Every ordering assertion is by numbered-step index, never by the first
occurrence of a word: steps 4 and 13 both mention the tag and `version-minor`.

Commands are pinned by one table, `REQUIRED`, mapping each step heading to the
command and rule strings its body must contain. Bodies and needles are both
whitespace-collapsed first, so a markdown line wrap neither hides nor breaks a
match. `gh` use is an allowlist, not a denylist: any other subcommand, alias,
flag order or path fails.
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
         "Notes source", "Draft", "README and ROADMAP", "Gate", "Commit",
         "HOLD: push", "CI", "HOLD: merge", "HOLD: tag",
         "One-time boundary switch", "Next milestone, then close", "Back to main"]

MILESTONE_READ = ("gh api repos/vitalharmony/harmonic-forge/milestones/<n> "
                  "--jq '{title,open_issues,closed_issues,created_at}'")
MILESTONE_CLOSE = "gh api -X PATCH repos/vitalharmony/harmonic-forge/milestones/<n> -f state=closed"
LOG = "python3 tools/transaction-log/transaction_log.py --project-root . "

# Step heading prefix -> strings its own body must contain (AC1: each step names its command).
REQUIRED = {
    "Clean and current": ["git switch main", "git fetch origin",
                          "git merge --ff-only origin/main", "HEAD == origin/main",
                          "git status --short"],
    "Milestone empty, read by number": [MILESTONE_READ, "open_issues == 0",
                                        "gh issue edit <N> --repo vitalharmony/harmonic-forge --milestone",
                                        "create command first", "created_at"],
    "Branch": ["git switch -c release/0.y.0"],
    "Notes source": [LOG + "--boundary version-minor:. --all --out <scratch path>",
                     LOG + "--boundary recent:<N> --all --out <scratch path>",
                     "git rev-list --first-parent --count --since=<created_at> HEAD",
                     "closed_issues"],
    "Draft": ["release-notes/v0.y.0.md"],
    "README and ROADMAP": ["README.md", "docs/ROADMAP.md", "## 0.<y+1>"],
    "Gate": ["mise run check"],
    "Commit": ["git add release-notes/v0.y.0.md README.md docs/ROADMAP.md", "git commit"],
    "HOLD: push": ["git push -u origin release/0.y.0",
                   "gh api repos/vitalharmony/harmonic-forge/pulls -f title=",
                   "-f head=release/0.y.0 -f base=main", "--jq .number", "`<pr>`"],
    "CI": ['gh api "repos/vitalharmony/harmonic-forge/actions/runs?head_sha=<sha>"',
           "full 40-character head SHA", "Require at least one run",
           "`status` `completed`", "`conclusion` `success`",
           "An empty run list counts as pending", "Never merge on red or pending"],
    "HOLD: merge": ["gh api -X PUT repos/vitalharmony/harmonic-forge/pulls/<pr>/merge "
                    "-f merge_method=squash -f sha=<head sha>"],
    "HOLD: tag": ["git fetch origin", 'git tag -a v0.y.0 <merge sha> -m "v0.y.0"',
                  "git push origin v0.y.0"],
    "One-time boundary switch": ["mise.toml:297", "--boundary recent:30",
                                 "--boundary version-minor:.", "settings file",
                                 "harmonic-forge#1913"],
    "Next milestone, then close": ['select(.title=="0.<y+1>")',
                                   "gh api repos/vitalharmony/harmonic-forge/milestones -f title=0.<y+1>",
                                   MILESTONE_READ, "open_issues == 0", MILESTONE_CLOSE,
                                   "r.current_release("],
    "Back to main": ["git switch main", "git fetch origin", "git merge --ff-only origin/main",
                     "git branch -d release/0.y.0", "git status --short"],
}

# Every `gh` invocation in SKILL.md must match one of these (AC3: no step scans issues).
# A `gh api` call must also use only the HTTP method the skill uses on that path
# (post-verdict F1768 PV2): GET reads, POST creates (implicit with -f), PATCH closes
# the milestone, PUT merges. Any other method, e.g. DELETE, fails.
GH_API = re.compile(r'gh api (?:-X [A-Za-z]+ )?"?repos/vitalharmony/harmonic-forge/'
                    r'(?P<path>milestones/<n>|milestones|pulls/<pr>/merge|pulls'
                    r'|actions/runs\?head_sha=<sha>)"?(?=[\s`]|$)')
GH_API_METHODS = {
    "milestones": {"GET", "POST"},
    "milestones/<n>": {"GET", "PATCH"},
    "pulls": {"POST"},
    "pulls/<pr>/merge": {"PUT"},
    "actions/runs?head_sha=<sha>": {"GET"},
}
GH_ALLOWED = [
    GH_API,
    re.compile(r"gh issue edit <N> --repo vitalharmony/harmonic-forge --milestone "),
]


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

    def test_first_release_condition_is_stated(self):
        """The exception's trigger (no prior tag) sits with its label (preclose F1768 P9)."""
        _, body = self._step("Notes source")
        self.assertRegex(body, r"First release \(no `v0\.y\.0` tag exists")

    def test_later_notes_never_read_the_mise_boundary(self):
        """Later notes call version-minor directly, never via mise.toml:297 (preclose F1768 P3)."""
        _, body = self._step("Notes source")
        self.assertIn("--boundary version-minor:.", body)
        self.assertNotIn("mise run transaction-log", body)

    def test_boundary_switch_is_a_hand_off(self):
        """Step 13 names #1913 and makes no change itself (preclose F1768 P1, P2)."""
        head, body = self.steps[self._step("One-time boundary switch")[0]]
        self.assertIn("first release only, after the tag exists", head)
        for forbidden in ("git commit", "git push", "git switch", "git add", "pulls/"):
            self.assertNotIn(forbidden, _flat(body), forbidden)
        self.assertNotRegex(body, r"(?<![\w/.-])gh\s")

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
        """`<n>` is the milestone; the PR is `<pr>`, bound in step 9 (preclose F1768 B)."""
        self.assertNotIn("pulls/<n>", SKILL.read_text(encoding="utf-8"))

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
                                             "One-time boundary switch")}
        self.assertLess(idx["Milestone empty, read by number"], idx["Branch"])
        self.assertLess(idx["Branch"], idx["Notes source"])
        self.assertLess(idx["Notes source"], idx["HOLD: tag"])
        self.assertLess(idx["HOLD: tag"], idx["One-time boundary switch"])

    def test_next_milestone_comes_before_the_close(self):
        read = self._at('select(.title=="0.<y+1>")')
        create = self._at("milestones -f title=0.<y+1>")
        close = self._at("-f state=closed")
        self.assertLess(read, close)
        self.assertLess(create, close)

    def test_push_merge_and_tag_are_holds(self):
        for command in ("git push -u origin release/0.y.0", "merge_method=squash",
                        "git tag -a v0.y.0", "git push origin v0.y.0"):
            head, _ = self.steps[self._at(command)[0]]
            self.assertTrue(head.startswith("HOLD"), f"step naming {command!r} is not a HOLD")

    def test_forge_links_the_skill(self):
        manifest = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))
        self.assertIn("release", manifest["skills"])
        self.assertTrue(SKILL.is_file())


if __name__ == "__main__":
    unittest.main()
