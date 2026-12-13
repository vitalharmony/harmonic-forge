"""harmonic-forge#1768: the forge release skill states its steps in order.

Every ordering assertion is by numbered-step index, never by the first
occurrence of a word: steps 4 and 13 both mention the tag and `version-minor`.
"""
import re
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skills" / "release" / "SKILL.md"
MANIFEST = ROOT / ".claude" / "platform-skills.toml"

STEP_HEAD = re.compile(r"^\s*(\d+)\.\s+\*\*(.+?)\*\*", re.M)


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

    def _index(self, heading_prefix: str, command: str) -> int:
        """Index of the one step whose heading starts with the prefix and whose body has the command."""
        hits = [i for i, (head, body) in enumerate(self.steps)
                if head.startswith(heading_prefix) and command in body]
        self.assertEqual(len(hits), 1, f"want exactly one step {heading_prefix!r} naming {command!r}")
        return hits[0]

    def _at(self, command: str) -> tuple[int, int]:
        """(step index, offset in that step) of the one step naming the command."""
        hits = [(i, body.index(command)) for i, (_, body) in enumerate(self.steps) if command in body]
        self.assertEqual(len(hits), 1, f"want exactly one step naming {command!r}")
        return hits[0]

    def test_every_step_is_present_in_order(self):
        """The whole sequence, so a swap, a move or a deleted step fails (preclose F1768 E)."""
        want = ["Clean and current", "Milestone empty, read by number", "Branch",
                "Notes source", "Draft", "README and ROADMAP", "Gate", "Commit",
                "HOLD: push", "CI", "HOLD: merge", "HOLD: tag",
                "One-time boundary switch", "Next milestone, then close", "Back to main"]
        heads = [head for head, _ in self.steps]
        self.assertEqual(len(heads), len(want), heads)
        for head, prefix in zip(heads, want):
            self.assertTrue(head.startswith(prefix), f"{head!r} is not {prefix!r}")

    def test_merge_targets_the_release_pr_not_the_milestone(self):
        """`<n>` is the milestone; the PR is `<pr>`, bound in step 9 (preclose F1768 B)."""
        _, push = self.steps[self._index("HOLD: push", "git push -u origin release/0.y.0")]
        self.assertIn("--jq .number", push)
        self.assertIn("`<pr>`", push)
        _, merge = self.steps[self._index("HOLD: merge", "merge_method=squash")]
        self.assertIn("pulls/<pr>/merge", merge)
        self.assertNotIn("pulls/<n>", SKILL.read_text(encoding="utf-8"))

    def test_boundary_switch_branches_from_origin_main_and_lands(self):
        """The tag is reachable only from origin/main; the change is committed, pushed and merged
        on its own branch (preclose F1768 A, F)."""
        _, body = self.steps[self._index("One-time boundary switch", "mise.toml:297")]
        self.assertIn("git switch -c chore/1913-boundary origin/main", body)
        self.assertIn("git commit", body)
        self.assertIn("git push -u origin chore/1913-boundary", body)
        self.assertIn("head=chore/1913-boundary", body)
        self.assertIn("pulls/<pr2>/merge", body)
        self.assertNotIn("release/0.y.0`", body.split("reaches")[1])

    def test_next_roadmap_section_lands_in_the_release_commit(self):
        """The `## 0.<y+1>` section is added before step 8's commit, never after the merge
        (preclose F1768 C)."""
        roadmap = self._index("README and ROADMAP", "## 0.<y+1>")
        commit = self._index("Commit", "docs/ROADMAP.md")
        self.assertLess(roadmap, commit)
        for head, body in self.steps[commit + 1:]:
            self.assertNotRegex(body, r"(?i)add[^.]*`## 0\.<y\+1>`", head)

    def test_move_to_next_milestone_creates_it_first(self):
        """Step 2 moves an issue to 0.<y+1> only once that milestone exists (preclose F1768 G)."""
        _, body = self.steps[self._index("Milestone empty, read by number", "gh issue edit <N>")]
        self.assertIn("create command first", body)

    def test_steps_run_in_order(self):
        milestone = self._index(
            "Milestone empty, read by number",
            "gh api repos/vitalharmony/harmonic-forge/milestones/<n> --jq")
        branch = self._index("Branch", "git switch -c release/0.y.0")
        notes = self._index("Notes source", "--boundary recent:<N>")
        tag = self._index("HOLD: tag", "git tag -a v0.y.0")
        switch = self._index("One-time boundary switch", "--boundary version-minor:.")
        self.assertLess(milestone, branch)
        self.assertLess(branch, notes)
        self.assertLess(notes, tag)
        self.assertLess(tag, switch)

    def test_next_milestone_comes_before_the_close(self):
        read = self._at('select(.title=="0.<y+1>")')
        create = self._at("milestones -f title=0.<y+1>")
        close = self._at("-f state=closed")
        self.assertLess(read, close)
        self.assertLess(create, close)

    def test_push_merge_and_tag_are_holds(self):
        for command in ("git push -u origin release/0.y.0", "merge_method=squash",
                        "git tag -a v0.y.0"):
            head, _ = self.steps[self._at(command)[0]]
            self.assertTrue(head.startswith("HOLD"), f"step naming {command!r} is not a HOLD")
        _, body = self.steps[self._index("One-time boundary switch", "mise.toml:297")]
        self.assertRegex(body, r"\*\*HOLD\*\* its push\s+and its merge")

    def test_first_release_counts_from_the_milestone_created_at(self):
        _, body = self.steps[self._index("Notes source", "--boundary recent:<N>")]
        self.assertIn("First release", body)
        self.assertIn("git rev-list --first-parent --count --since=<created_at> HEAD", body)
        self.assertIn("created_at", body)
        _, milestone = self.steps[self._index(
            "Milestone empty, read by number", "milestones/<n> --jq")]
        self.assertIn("created_at", milestone)

    def test_boundary_switch_cites_its_issue(self):
        head, body = self.steps[self._index("One-time boundary switch", "mise.toml:297")]
        self.assertIn("first release only, after the tag exists", head)
        self.assertIn("harmonic-forge#1913", body)

    def test_no_step_scans_issues(self):
        text = SKILL.read_text(encoding="utf-8")
        for scan in ("gh issue list", "gh search", "search/issues", "--search", "graphql"):
            self.assertNotIn(scan, text)
        # A REST issue collection (`repos/o/r/issues`, `.../issues?milestone=...`) is a scan;
        # only a single issue by number (`issues/<N>`) is a read (preclose F1768 D).
        self.assertNotRegex(text, r"repos/[^\s\"'`]+/issues(?![/\w])")
        for _, body in self.steps:
            for gh_api in re.findall(r"gh api [^\n`]*", body):
                self.assertNotRegex(gh_api, r"/issues(?![/\w])", gh_api)

    def test_forge_links_the_skill(self):
        manifest = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))
        self.assertIn("release", manifest["skills"])
        self.assertTrue(SKILL.is_file())


if __name__ == "__main__":
    unittest.main()
