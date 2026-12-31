"""harmonic-forge#2172: a repo's release text comes only from the shared steps and
its own valid profile. Every refusal exits 1 and prints no step."""
import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_profile

ROOT = Path(__file__).resolve().parents[2]
SHARED = ["Clean and current", "Milestone empty", "Branch", "Notes source", "Draft", "README and ROADMAP",
          "Commit", "Gate", "Push", "CI", "Merge", "Tag", "Next milestone", "Back to main"]
#: Unlike forge in every way a profile can be: a branch, two repos, no light gate, no steps.
OTHER = {
    "repos": [{"repo": "acme/app"}, {"repo": "acme/infra"}],
    "name": "app", "prefix": "Z", "board_tab": "App", "workspace": "branch", "gate": "mise run verify",
    "notes_source": "mise run transaction-log --all --out <scratch path>", "notes_dir": "notes",
    "docs": ["README.md", "docs/ROADMAP.md", "docs/PLAN.md"],
    "board_publish": {"command": "mise run publish", "folder": "~/work/app"},
}


def titles(text: str) -> list[str]:
    return re.findall(r"^\d+\. \*\*([^,(:.`*]+?)\s*[,(:.`*]", text.split("## Steps\n")[1], re.M)


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.profile = json.loads(json.dumps(OTHER))

    def read(self, version="3.4", root=None, raw=None):
        """(exit code, stdout, stderr) of `read`, after writing the profile."""
        if self.profile is not None:
            (self.root / ".claude").mkdir(exist_ok=True)
            (self.root / release_profile.PROFILE).write_text(raw or json.dumps(self.profile))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = release_profile.main(["read", "--project-root", str(root or self.root), "--version", version])
        return code, out.getvalue(), err.getvalue()

    def refused(self, words, version="3.4", raw=None):
        code, out, err = self.read(version, raw=raw)
        self.assertEqual((code, out), (1, ""), err)
        self.assertEqual(err.count("\n"), 1, err)
        self.assertIn(words, err)

    def add(self, body, at="before-gate", title="Our own check", file="extra.md"):
        (self.root / "extra.md").write_text(body)
        self.profile["steps"] = [{"at": at, "title": title, "file": file}]


class Refused(Case):
    def test_no_profile(self):
        self.profile = None
        self.refused("no release profile")

    def test_a_profile_the_schema_does_not_allow(self):
        for change, words in (({"skip": ["CI"]}, "unknown key 'skip'"), ({"docs": "README.md"}, "JSON array"),
                              ({"docs": []}, "is empty"), ({"prefix": "ZZ"}, "invalid value"),
                              ({"workspace": "none"}, "must be one of"),
                              ({"board_tab": "App\nand more"}, "line break"),
                              ({"steps": [{"at": "instead-of-merge", "title": "x", "file": "extra.md"}]},
                               "must be one of")):
            with self.subTest(change=change):
                self.profile = {**OTHER, **change}
                self.refused(words)

    def test_every_pattern_in_the_schema_refuses_something(self):
        """A pattern with no row here fails, so a loosened one cannot pass unseen."""
        steps = [{"at": "at-end", "title": "Ours", "file": "extra.md"}]
        task = ["true", "mise run check || true", "true; mise run check", "mise run check build"]
        rows = {
            "repos.repo": ["app", "a/b/c", "a b/c"], "name": ["an app"], "prefix": ["ZZ", "z", "1"], "board_tab": [" "],
            "gate": task, "light_gate": task, "board_publish.command": task,
            "board_publish.folder": ["work/app", "~/work/app; ls", "~/work/my app"], "notes_dir": ["/notes", "notes v2"], "steps.file": [" "],
            "notes_source": ["mise run log --out <scratch path>", "mise run log --all-time --out <scratch path>",
                             "mise run log --all", "mise run log --all --out <scratch path> | head"],
            "docs": ["mise.toml", "tools", "docs", "docs/../skills/x.md", "CLAUDE.md",
                     "src/README.md", "README.md.py", "docs/my notes.md", "infographic/index.html",
                     "infographic/machine.html.md", "infographic/machineXhtml", "docs/infographic/machine.html"],
            "steps.title": ["HOLD: merge", "12. Merge", "Merge - ours", "Merge?", "`Merge`"],
        }

        def patterns(spec, at=()):
            if "pattern" in spec:
                yield ".".join(at)
            for name, item in spec.get("properties", {}).items():
                yield from patterns(item, (*at, name))
            if "items" in spec:
                yield from patterns(spec["items"], at)

        self.assertEqual(set(rows), set(patterns(json.loads(release_profile.SCHEMA.read_text()))))
        for at, values in rows.items():
            for value in values:
                with self.subTest(at=at, value=value):
                    self.profile = json.loads(json.dumps({**OTHER, "light_gate": "mise run lint", "steps": steps}))
                    first, _, last = at.partition(".")
                    if last:
                        held = self.profile[first]
                        (held[0] if isinstance(held, list) else held)[last] = value
                    else:
                        self.profile[first] = [value] if first == "docs" else value
                    self.refused("invalid value")

    def test_a_key_given_twice(self):
        whole = json.dumps(OTHER)
        self.refused("no key given twice", raw=whole[:-1] + ', "docs": ["README.md"]}')
        self.refused("no key given twice", raw=whole.replace('{"command"', '{"command": "mise run x", "command"'))

    def test_a_step_file_with_nothing_to_do(self):
        for body in ("", " \n\n", "<!-- todo -->"):
            with self.subTest(body=body):
                self.add(body)
                self.refused("is empty or holds a comment")

    def test_text_that_was_not_filled_in(self):
        self.add("Go back to {{step:No such\nstep}} then.")
        self.refused("not filled in")
        self.profile = {**OTHER, "notes_source": "mise run log --all --since v{{version}} --out <scratch path>"}
        self.refused("not filled in")

    def test_a_missing_key(self):
        for name in OTHER:
            with self.subTest(key=name):
                self.profile = {k: v for k, v in OTHER.items() if k != name}
                self.refused(f"has no {name!r}")

    def test_an_added_step_with_a_shared_title(self):
        for title in ("merge", "CI", "Merge, quietly", "Next  Milestone", "Draft", "merge (ours)"):
            with self.subTest(title=title):
                self.add("Do it.", title=title)
                self.refused("uses the title of another step")

    def test_a_step_file_that_is_missing_or_outside_the_project(self):
        self.add("Do it.", file="gone.md")
        self.refused("cannot read step file")
        with tempfile.NamedTemporaryFile("w", suffix=".md") as outside:
            self.add("Do it.", file=os.path.relpath(outside.name, self.root))
            self.refused("outside the project")

    def test_a_reference_or_a_fact_that_does_not_exist(self):
        self.add("After {{step:Bump}}.")
        self.refused("refers to a step 'Bump'")
        self.add("Use {{colour}}.")
        self.refused("names a fact 'colour'")

    def test_two_added_steps_of_one_title(self):
        """The record names a finished step by its title."""
        self.add("Do it.")
        self.profile["steps"].append({**self.profile["steps"][0], "at": "after-tag", "title": "our own  check, again"})
        self.refused("uses the title of another step")

    def test_a_version_that_is_not_x_y(self):
        for version in ("0.10", "3.10", "0.0", "v3.4", "3.4.0", "3", "a", "3.4\n"):
            with self.subTest(version=version):
                self.refused("is not X.Y", version)


class Joined(Case):
    def test_one_version_rule_for_every_repo(self):
        """After 0.9 comes 1.0 (operator, 2026-12-25)."""
        for version, after in (("0.5", "0.6"), ("0.9", "1.0"), ("1.0", "1.1"), ("3.9", "4.0")):
            code, out, err = self.read(version)
            self.assertEqual(code, 0, err)
            self.assertIn(f'select(.title=="{after}")', out)
            self.assertIn(f"git push origin v{version}.0", out)

    def test_every_shared_step_is_in_every_repos_text(self):
        self.assertEqual(titles(self.read()[1]), SHARED)

    def test_the_other_profile_has_nothing_of_forges(self):
        _, out, _ = self.read()
        self.assertNotIn("{{", out)
        self.assertNotIn("<!--", out)
        self.assertNotRegex(out, r"vitalharmony/harmonic-forge|SCAN F|BATCH F|forge-v")
        self.assertNotRegex(out, r"(?<![\w/.-])(?:tools|skills|rules)/", "a path that needs the forge folder")

    def test_no_value_of_forges_is_written_into_the_shared_text(self):
        """Read from the template and every variant, so no profile has to select the text."""
        forge = release_profile.facts(release_profile.load(ROOT), "0.5")
        text = "".join([release_profile.MASTER.read_text().partition(release_profile.TEMPLATE_MARK)[2],
                        *(text for name, values in release_profile.VARIANTS.items()
                          for text in values.values())])
        for allowed in (r"~/harmonic-forge/", r"harmonic-forge#\d+", r"-R vitalharmony/hrse\b", r"git commit -F\b"):
            text = re.sub(allowed, "", text)
        for name, value in forge.items():
            if value and not name.startswith("variant:") and name not in ("workspace", "workplace"):
                with self.subTest(fact=name):
                    self.assertNotRegex(text, rf"(?<!\w){re.escape(value)}(?!\w)")

    def test_the_text_does_not_depend_on_the_current_folder(self):
        here = self.read()[1]
        old = os.getcwd()
        self.addCleanup(os.chdir, old)
        os.chdir(self.root)
        self.assertEqual(self.read()[1], here)
        self.assertEqual(self.read(root=Path("."))[1], here)

    def test_only_the_chosen_variant_is_printed(self):
        _, out, _ = self.read()
        for gone in ("worktree", "local-check", "live checkout"):
            self.assertNotIn(gone, out)
        self.assertIn("git switch -c release/3.4.0", out)
        self.assertIn("Run `mise run verify`.", out)
        self.assertEqual(out.count("`acme/infra`"), 3)
        self.profile["repos"].pop()
        self.profile["workspace"] = "worktree"
        _, out, _ = self.read()
        self.assertIn("git worktree add --no-track ~/Harmonic_Projects/.worktrees/app-release-3.4.0", out)
        self.assertNotIn("git switch -c", out)
        self.assertNotIn("acme/infra", out)

    def test_an_added_step_lands_at_its_point(self):
        for at, before, after in (("before-gate", "Notes source", "Draft"), ("before-push", "Gate", "Push"),
                                  ("before-tag", "Merge", "Tag"), ("after-tag", "Tag", "Next milestone"),
                                  ("after-milestone-close", "Next milestone", "Back to main"),
                                  ("at-end", "Back to main", None)):
            with self.subTest(at=at):
                self.add("Before {{step:Push}} of v{{version}}.0.\n\n- one\n", at=at)
                _, out, err = self.read()
                found = titles(out)
                where = found.index("Our own check")
                self.assertEqual(found[where - 1], before, err)
                self.assertEqual(found[where + 1] if after else None, after)
                self.assertIn("**Our own check:** Before the Push step of v3.4.0.", out)

    def test_steps_are_numbered_and_indented_in_one_list(self):
        self.add("First.\n\n1. one\n2. two\n")
        self.profile["steps"].append({"at": "at-end", "title": "Last of all", "file": "extra.md"})
        _, out, _ = self.read()
        lines = out.split("## Steps\n\n")[1].splitlines()
        count = 0
        for line in lines:
            if line.startswith(f"{count + 1}. **"):
                count += 1
            else:
                self.assertRegex(line, r"^$|^" + " " * (len(str(count)) + 2))
        self.assertEqual(count, 16)

    def test_forge_uses_its_own_profile(self):
        self.profile = None
        code, out, err = self.read("0.5", root=ROOT)
        self.assertEqual(code, 0, err)
        self.assertEqual(titles(out), [
            "Clean and current", "Milestone empty", "Branch", "Notes source", "Consumer changes",
            "IDE retest", "Infographic", "Draft", "README and ROADMAP", "Commit", "Gate", "Consumer check", "Push", "CI",
            "Merge",
            "Adopter test green", "Tag", "Verify installed", "Later is empty", "Next milestone", "Refinement pass", "Open the next release", "Back to main"])

    def test_the_schema_is_what_is_checked(self):
        """A profile error comes from the schema file, not from a second list in the script."""
        schema = json.loads(release_profile.SCHEMA.read_text())
        schema["properties"]["owner"] = {"type": "string"}
        schema["required"].append("owner")
        with tempfile.NamedTemporaryFile("w", suffix=".json") as changed:
            changed.write(json.dumps(schema))
            changed.flush()
            with mock.patch.object(release_profile, "SCHEMA", Path(changed.name)):
                self.refused("has no 'owner'")


if __name__ == "__main__":
    unittest.main()
