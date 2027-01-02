"""Tests for the generated reference blocks and their gates (harmonic-forge#1950).

Issue test cases 1, 2 and 4, plus AC3's drift places, AC5's manifest entry and
AC1's determinism (identical output with `HOME` pointed at an empty
directory).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
FORGE_ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(FORGE_ROOT / "tools" / "onboard"))
import generate_reference as gen
import manifest
import sync_rules

GENERATOR = HERE / "generate_reference.py"
BLOCK = re.compile(r"<!-- generated:([a-z-]+) -->\n.*?<!-- /generated -->", re.S)

#: The generator's sources and targets, which is all docs-check reads.
CHECKOUT_PATHS = ("sync_rules.py", "mise.toml", "projects.toml", "README.md",
                  "harmonic-forge.md", ".claude/settings.json", "agents", "skills", "rules",
                  "docs/reference", "docs/decisions", "tools/docs", "tools/onboard", "tools/registry",
                  "tools/rules/registry.toml", "tools/lane/lane_hooks.json",
                  "tools/lane/lane_hooks.operator.json")

#: AC3: each drift place in the issue's table, pinned by (file, phrase). None
#: may appear outside a generated block.
DRIFT_PHRASES = (
    ("README.md", "Seven universal directive files"),          # row 1
    ("README.md", "# 7 universal directive files"),            # row 1, the tree
    ("README.md", "Four universal subagents"),                 # row 2
    ("README.md", "# 4 project-agnostic subagents"),           # row 2, the tree
    # Split so forge never spells the retired file's name (harmonic-forge#1954 AC1).
    ("README.md", ".winds" + "urfrules"),                      # row 3
    ("README.md", "| Hook | Stops |"),                         # row 4
    ("tools/gh/README.md", "Two `gh`-CLI wrappers"),           # row 5
    ("harmonic-forge.md", "Clones (or pulls)"),                # row 6
    ("harmonic-forge.md", "| Project | Repo | Status | Primary Stack |"),  # row 7
    ("README.md", "# verification gate"),                      # row 8
)


def copy_checkout(dest: Path) -> None:
    """The files the generator and docs-check read, copied under `dest`."""
    ignore = shutil.ignore_patterns("__pycache__", ".pytest_cache")
    for rel in CHECKOUT_PATHS:
        src, out = FORGE_ROOT / rel, dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, out, ignore=ignore)
        else:
            shutil.copy2(src, out)
    (dest / "tools" / "gh").mkdir(parents=True)
    for src in (FORGE_ROOT / "tools" / "gh").glob("*.py"):
        if not src.name.startswith("test_"):
            shutil.copy2(src, dest / "tools" / "gh" / src.name)


def copy_targets(dest: Path) -> None:
    for rel in gen.TARGETS:
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(FORGE_ROOT / rel, dest / rel)


def docs_check(cwd: Path) -> subprocess.CompletedProcess:
    """mise.toml's own docs-check script, run in `cwd`."""
    with (FORGE_ROOT / "mise.toml").open("rb") as fh:
        script = tomllib.load(fh)["tasks"]["docs-check"]["run"]
    return subprocess.run(["bash", "-c", script], cwd=cwd, capture_output=True, text=True)


def outside_blocks(text: str) -> str:
    return BLOCK.sub("", text)


class ReplaceBlockTests(unittest.TestCase):
    def test_body_is_replaced_between_the_markers(self):
        text = "a\n<!-- generated:x -->\nold\n<!-- /generated -->\nb\n"
        self.assertEqual(gen.replace_block(text, "x", "new", "f.md"),
                         "a\n<!-- generated:x -->\nnew\n<!-- /generated -->\nb\n")

    def test_missing_start_marker_exits_naming_file_and_block(self):
        with self.assertRaises(SystemExit) as caught:
            gen.replace_block("a\n<!-- /generated -->\n", "x", "new", "f.md")
        self.assertIn("f.md", str(caught.exception.code))
        self.assertIn("'x'", str(caught.exception.code))

    def test_missing_end_marker_exits_naming_file_and_block(self):
        with self.assertRaises(SystemExit) as caught:
            gen.replace_block("<!-- generated:x -->\nold\n", "x", "new", "f.md")
        self.assertIn("f.md", str(caught.exception.code))

    def test_issue_case_1_a_removed_marker_fails_the_generator(self):
        """Issue test case 1: the run exits non-zero naming the file."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_targets(root)
            # The reference pages are generated in full; README's blocks sit
            # among hand-written text, so a lost marker there must stop the run.
            target = root / "README.md"
            target.write_text(target.read_text().replace("<!-- generated:agents -->", ""))
            proc = subprocess.run([sys.executable, str(GENERATOR), "--root", str(root)],
                                  capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("README.md", proc.stderr)
        # The orphaned closer may be reported at the block before it, which
        # is caught first; either way the run names the file and a block.
        self.assertRegex(proc.stderr, r"block '(agents|[a-z-]+)': (missing marker|a second)")

    def test_a_marker_inside_fenced_code_is_never_a_real_marker(self):
        text = ("<!-- generated:x -->\nold\n\n```\n<!-- /generated -->\n```\nkeep\n")
        with self.assertRaises(SystemExit) as caught:
            gen.replace_block(text, "x", "new", "f.md")
        self.assertIn("missing marker <!-- /generated -->", str(caught.exception.code))

    def test_a_shorter_fence_line_inside_a_longer_fence_stays_code(self):
        """Pass 2 #9: CommonMark closes a fence only at the opener's length or more."""
        text = ("<!-- generated:x -->\nold\n<!-- /generated -->\n````\n```\n"
                "<!-- generated:x -->\nexample\n<!-- /generated -->\n```\n````\n")
        self.assertEqual(gen.replace_block(text, "x", "new", "f.md"),
                         text.replace("old", "new", 1))

    def test_a_second_closing_marker_stops_the_run(self):
        text = "<!-- generated:x -->\na\n<!-- /generated -->\nb\n<!-- /generated -->\n"
        with self.assertRaises(SystemExit) as caught:
            gen.replace_block(text, "x", "new", "f.md")
        self.assertIn("a second", str(caught.exception.code))

    def test_a_second_copy_of_a_block_stops_the_run(self):
        text = ("<!-- generated:x -->\na\n<!-- /generated -->\n"
                "<!-- generated:x -->\nstale\n<!-- /generated -->\n")
        with self.assertRaises(SystemExit) as caught:
            gen.replace_block(text, "x", "new", "f.md")
        self.assertIn("2 copies", str(caught.exception.code))


class DocsCheckTests(unittest.TestCase):
    def test_issue_case_2_a_registry_row_without_regenerating_is_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_checkout(root)
            fresh = docs_check(root)
            self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
            with (root / "tools" / "rules" / "registry.toml").open("a") as fh:
                fh.write('\n[[rule]]\nid = "R-4998"\nfile = "rules/universal-agent.md"\n'
                         'anchor = "x"\nstatement = "A row added without regenerating."\n'
                         'text_sha = "0000000000000000"\nhooks = []\n')
            stale = docs_check(root)
            untouched = (root / "docs" / "reference" / "rules.md").read_text()
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn("stale: docs/reference/rules.md", stale.stdout)
        self.assertNotIn("R-4998", untouched, "docs-check must never write the working tree")


class PassOneFixes(unittest.TestCase):
    """Preclose pass 1 (sticky-wicket PATCH, harmonic-forge#1950 issuecomment-7726528430)."""

    def test_a_hand_edit_outside_a_reference_block_is_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_checkout(root)
            target = root / "docs" / "reference" / "hooks.md"
            target.write_text(target.read_text().replace("# Hook reference", "# Hooks, edited"))
            result = docs_check(root)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stale: docs/reference/hooks.md", result.stdout)

    def test_reference_pages_carry_no_count_line_a_clean_merge_could_leave_wrong(self):
        self.assertNotIn("Python files", gen.block_tools_gh())
        self.assertNotRegex(gen.block_agents_and_skills(), r"### (Agents|Skills) \(\d+\)")

    def test_a_folded_frontmatter_description_renders_its_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "SKILL.md"
            path.write_text("---\nname: probe\ndescription: >-\n  first line\n  second line\n---\n")
            self.assertEqual(gen._frontmatter(path),
                             {"name": "probe", "description": "first line second line"})

    def test_a_crlf_checkout_of_an_unchanged_readme_is_fresh(self):
        """Pass 2 #15: one line-ending policy, the file's own."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_checkout(root)
            readme = root / "README.md"
            readme.write_bytes(readme.read_bytes().replace(b"\n", b"\r\n"))
            result = docs_check(root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_every_generated_in_full_page_is_rewritten_whole(self):
        """Pass 2 #2: each declared page, not one sample, reports a hand edit."""
        forge = next(p for p in manifest.load(FORGE_ROOT / "projects.toml")
                     if p.name == "harmonic-forge")
        self.assertEqual(set(gen.HEADERS), set(forge.protocol.rebase_regenerate or {}))
        for rel in gen.HEADERS:
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                copy_checkout(root)
                page = root / rel
                lines = page.read_text().split("\n")
                page.write_text("\n".join([lines[0] + " (edited)"] + lines[1:]))
                result = docs_check(root)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"stale: {rel}", result.stdout)


class ReforgePassOneFixes(unittest.TestCase):
    """Reforge epoch pass 1 (sticky-wicket PATCH, harmonic-forge#1950 issuecomment-7744777039)."""

    def test_a_crlf_checkout_of_every_unchanged_page_is_fresh(self):
        """#1: the full-file pages keep the file's own line endings too."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_checkout(root)
            for rel in ("README.md", "harmonic-forge.md", *gen.HEADERS):
                page = root / rel
                page.write_bytes(page.read_bytes().replace(b"\n", b"\r\n"))
            result = docs_check(root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_full_page_missing_a_marker_is_refused_not_rebuilt(self):
        """#5: generate exits non-zero and leaves the page as it was."""
        for marker in ("<!-- generated:hooks -->", gen.END_MARKER):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                copy_checkout(root)
                page = root / "docs" / "reference" / "hooks.md"
                page.write_text(page.read_text().replace(marker + "\n", ""))
                before = page.read_bytes()
                result = subprocess.run([sys.executable, str(GENERATOR), "--root", str(root)],
                                        capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("docs/reference/hooks.md", result.stderr)
                self.assertEqual(page.read_bytes(), before)

    def test_the_piece_list_says_lane_only_for_exactly_the_lane_only_pieces(self):
        lane_only = {p["name"]: "lane_only" in p for d in map(gen.pieces.load, gen.pieces.MANIFESTS) for p in d["piece"]}
        rows = [[cell.strip() for cell in line.split("|")[1:-1]] for line in gen.block_pieces().splitlines()]
        column = rows[0].index("Lane only")
        said = {row[0].strip("`"): row[column] for row in rows[2:]}
        self.assertEqual(said, {name: "yes" if only else "" for name, only in lane_only.items()})
        self.assertIn("yes", said.values())

    def test_no_renderer_states_a_claim_it_does_not_derive(self):
        """#3, #10: no hand-kept claim; the link prefixes and hook sources come from code."""
        self.assertNotIn("never clones", gen.block_sync_pull())
        self.assertNotIn("CI runs", gen.HEADERS["docs/reference/tasks.md"])
        for src in gen.HOOK_SOURCES:
            self.assertIn(f"`{src}`", gen.HEADERS["docs/reference/hooks.md"])
        with mock.patch.object(sync_rules, "RULES_DIR", sync_rules.PLATFORM_ROOT / "moved-rules"), \
                mock.patch.object(sync_rules, "AGENTS_DIR", sync_rules.PLATFORM_ROOT / "moved-agents"):
            self.assertIn("](moved-rules/", gen.block_rule_files())
            self.assertIn("subagents in `moved-agents/`", gen.block_agents())


class DeterminismTests(unittest.TestCase):
    def test_output_is_identical_with_home_empty_and_with_a_user_settings_file(self):
        """AC1: no file outside the checkout is read, ~/.claude included."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            empty, user = tmp / "home-empty", tmp / "home-user"
            empty.mkdir()
            (user / ".claude").mkdir(parents=True)
            (user / ".claude" / "settings.json").write_text(
                '{"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", '
                '"command": "python3 /x/tools/hooks/home_only_hook.py"}]}]}}')
            outputs = []
            for home in (empty, user):
                root = tmp / f"root-{home.name}"
                copy_targets(root)
                env = dict(os.environ, HOME=str(home))
                proc = subprocess.run([sys.executable, str(GENERATOR), "--root", str(root)],
                                      capture_output=True, text=True, env=env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                outputs.append({rel: (root / rel).read_text() for rel in gen.TARGETS})
        self.assertEqual(outputs[0], outputs[1])

    def test_the_committed_render_is_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_targets(root)
            gen.generate(root)
            for rel in gen.TARGETS:
                self.assertEqual((root / rel).read_text(), (FORGE_ROOT / rel).read_text(),
                                 f"stale: {rel}")


class DriftPlacesTests(unittest.TestCase):
    def test_no_drift_phrase_survives_outside_a_generated_block(self):
        for rel, phrase in DRIFT_PHRASES:
            text = outside_blocks((FORGE_ROOT / rel).read_text(encoding="utf-8"))
            self.assertNotIn(phrase, text, f"{rel} still hand-keeps {phrase!r}")

    def test_issue_case_4_readme_names_the_real_counts(self):
        readme = (FORGE_ROOT / "README.md").read_text(encoding="utf-8")
        blocks = {m.group(1): m.group(0) for m in BLOCK.finditer(readme)}
        self.assertIn(f"delivers {len(sync_rules.UNIVERSAL_RULE_FILES)} universal rule files",
                      blocks["rule-files"])
        for name in sync_rules.UNIVERSAL_RULE_FILES:
            how = "link" if name == "lane-shorthand.md" else "copy"
            self.assertIn(f"(rules/{name}) ({how})", blocks["rule-files"])
        agents = sync_rules._universal_agent_files()
        self.assertIn(f"{len(agents)} universal subagents", blocks["agents"])
        for name in agents:
            self.assertIn(f"(agents/{name})", blocks["agents"])

    def test_drift_places_link_to_the_generated_reference(self):
        readme = (FORGE_ROOT / "README.md").read_text(encoding="utf-8")
        for link in ("docs/reference/hooks.md", "docs/reference/tasks.md",
                     "rules/universal-agent.md"):
            self.assertIn(f"]({link})", readme)
        self.assertIn("](../../docs/reference/tools-gh.md)",
                      (FORGE_ROOT / "tools" / "gh" / "README.md").read_text(encoding="utf-8"))
        spec = (FORGE_ROOT / "harmonic-forge.md").read_text(encoding="utf-8")
        self.assertIn("](docs/reference/repos.md)", spec)
        self.assertIn("<!-- generated:sync-pull -->", spec)


class ManifestTests(unittest.TestCase):
    """AC5: forge's entry regenerates its reference files on a rebase conflict."""

    def test_forge_declares_every_reference_file_and_both_tasks_exist(self):
        forge = next(p for p in manifest.load(FORGE_ROOT / "projects.toml")
                     if p.name == "harmonic-forge")
        regen = forge.protocol.rebase_regenerate or {}
        files = {f"docs/reference/{p.name}" for p in (FORGE_ROOT / "docs" / "reference").glob("*.md")}
        self.assertEqual(set(regen), files)
        with (FORGE_ROOT / "mise.toml").open("rb") as fh:
            tasks = tomllib.load(fh)["tasks"]
        for task in list(regen.values()) + [forge.protocol.rebase_provision_task]:
            self.assertIn(str(task).split()[0], tasks, task)

    def test_each_regenerated_file_is_generated_in_full(self):
        """One block, and nothing outside it but the fixed title and note."""
        for rel, blocks in gen.TARGETS.items():
            if rel.startswith("docs/reference/"):
                self.assertEqual(len(blocks), 1, rel)
                text = (FORGE_ROOT / rel).read_text(encoding="utf-8")
                self.assertEqual(len(BLOCK.findall(text)), 1, rel)
                self.assertIn("Do not edit by hand", text)


class ReforgePassTwoFixes(unittest.TestCase):
    """Reforge epoch pass 2 #1 (sticky-wicket PATCH, harmonic-forge#1950): docs-check's
    marker-block path, asserted through the exit code the gate reads."""

    def test_a_hand_edit_inside_a_marked_block_is_stale(self):
        for rel, old, new in (
                ("README.md", "delivers 3 universal rule files", "links 7 universal rule files"),
                ("harmonic-forge.md", "runs `git -C <its own checkout> pull --ff-only`",
                 "runs `git clone`")):
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                copy_checkout(root)
                page = root / rel
                text = page.read_text()
                self.assertIn(old, text)
                page.write_text(text.replace(old, new))
                result = docs_check(root)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"stale: {rel}", result.stdout)


class AdvisoryTailTests(unittest.TestCase):
    """harmonic-forge#2057: four agents carry one generated last section."""

    AGENTS = ("agents/pitch-inspection.md", "agents/preclose-inspection.md",
              "agents/product-strategy.md", "agents/sticky-wicket.md")

    def test_the_four_advisory_agents_are_the_agent_targets(self):
        found = {rel: [name for name, _ in blocks] for rel, blocks in gen.TARGETS.items()
                 if rel.startswith("agents/")}
        self.assertEqual(found, {rel: ["advisory-tail"] for rel in self.AGENTS})

    def test_the_block_is_the_shared_section(self):
        self.assertTrue(gen.block_advisory_tail().startswith("## Returning your findings (harmonic-forge#693)\n"))

    def test_a_one_word_edit_of_any_agents_block_is_stale(self):
        for rel in self.AGENTS:
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                copy_checkout(root)
                page = root / rel
                before, block = page.read_text().split("<!-- generated:advisory-tail -->")
                self.assertIn("return only the path", block)
                page.write_text(before + "<!-- generated:advisory-tail -->"
                                + block.replace("return only the path", "return just the path"))
                result = docs_check(root)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(result.stdout, f"stale: {rel}\n")

    def test_a_removed_closing_marker_names_the_agent_and_the_block(self):
        for rel in self.AGENTS:
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                copy_checkout(root)
                page = root / rel
                page.write_text(page.read_text().replace(gen.END_MARKER + "\n", ""))
                result = docs_check(root)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(rel, result.stderr)
                self.assertIn("'advisory-tail'", result.stderr)


if __name__ == "__main__":
    unittest.main()
