"""Tests for check_copies.py (harmonic-forge#2284), over scratch git repositories."""
from __future__ import annotations

import hashlib
import json
import sys
import unittest
from pathlib import Path

from test_check_file_size import Scratch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "telemetry"))
import check_log_fetch

CLEAT = Path(__file__).resolve().parents[2] / "third_party" / "cleat"
ANALYSIS = b"Size analysis: it is third-party code, kept whole so it can be compared with its source.\n\n"
#: The git blob ids at f53ebbb0e5a81de3fe5b69b63f6add59eca34a82.
BLOBS = {
    "LICENSE": "7d21739409ac908e95223311e05a9f8758551266",
    "check-duplication.py": "7c9b2b6c73ffdfcc69145ddf066acaae5b684a74",
    "quality_config.py": "1435a55e134274e52e577eb0fbfff143f78b81f6",
    "ratchet.py": "28898d0f5f2fbc6e0e5f036ebf8039e985671e0b",
    "extractors/__init__.py": "c55d32133a52f52cf13c9d86541e82ed4b26e134",
    "extractors/census.py": "36ea0bd9e40b13d2ee553a6e3737e95b47c1a6da",
    "extractors/changed.py": "186a63b262c53dd253fb482ad97118304aceb9fb",
    "extractors/duplication.py": "e2da04cc1c8000429d411a250c18c3ef74a36550",
    "extractors/languages.py": "cd3fc86f6f5df502c6402767e4c7fd76b2f16837",
    "extractors/patterns.py": "2a5ca697890ac324fe7039280da1a23d24a89f27",
}


def block(count: int, tag: str = "step") -> str:
    """`count` lines of code, each with its own shape."""
    return "".join(f"{tag}_{n} = work({', '.join(['value'] * (n + 1))})\n" for n in range(count))


def other(name: str) -> str:
    """Code that looks like nothing else here."""
    return "".join(f"{name}[{n}] = {name} {'+' * (n + 1)} {n}\n" for n in range(8))


class Copies(Scratch):
    script = Path(__file__).resolve().parent / "check_copies.py"

    def setUp(self):
        super().setUp()
        self.write("tools/old.py", other("a") + block(6))
        self.write("tools/free.py", other("b"))
        self.settle()

    def assert_silent(self, *args: str) -> None:
        self.assertEqual(self.run_check(*args), (0, ""))

    def assert_asks(self, *places: str, args: tuple[str, ...] = ()) -> str:
        code, out = self.run_check(*args)
        self.assertEqual(code, 1, out)
        for place in places:
            self.assertIn(place, out)
        return out

    def assert_cannot_say(self, message: str, *args: str) -> None:
        code, out = self.run_check(*args)
        self.assertEqual(code, 2, out)
        self.assertIn(message, out)


class Asks(Copies):
    def test_six_copied_lines_are_asked_about_and_both_places_are_named(self):
        self.write("tools/new.py", other("c") + block(6))
        out = self.assert_asks("tools/new.py:9-14", "tools/old.py:9-14")
        for part in ("one shared function", "a central service", "# Copied on purpose: <reason>", "rules/code-standard.md"):
            self.assertIn(part, out)
        self.assertEqual(out.count("[copies]"), 1)

    def test_five_are_not(self):
        self.write("tools/new.py", other("c") + block(5))
        self.assert_silent()

    def test_several_copies_make_one_message(self):
        self.write("tools/new.py", block(6))
        self.write("tools/more.py", block(6))
        out = self.assert_asks("tools/new.py:1-6", "tools/more.py:1-6")
        self.assertEqual(out.count("[copies]"), 1)

    def test_a_block_added_twice_is_asked_about(self):
        self.write("tools/new.py", block(6, "fresh") + other("c") + block(6, "fresh"))
        self.assert_asks("tools/new.py:1-6 and tools/new.py:15-20")

    def test_changed_names_are_asked_about_while_six_lines_in_a_row_stay(self):
        self.write("tools/old.py", other("a") + block(10))
        self.settle()
        kept = block(10).replace("step_0", "first").replace("step_9", "last")
        self.write("tools/new.py", kept)
        self.assert_asks("tools/new.py:2-9")
        self.write("tools/new.py", kept.replace("step_5", "middle"))
        self.assert_silent()

    def test_typescript_is_read(self):
        self.write("tools/old.ts", block(6, "ts"))
        self.settle()
        self.write("tools/new.mjs", block(6, "ts"))
        self.assert_asks("tools/new.mjs:1-6")
        self.write("tools/new.mjs", "// Copied on purpose: the page loads alone\n" + block(6, "ts"))
        self.assert_silent()

    def test_a_file_not_added_to_git_is_read(self):
        (self.root / "tools/new.py").write_text(block(6), encoding="utf-8")
        self.assert_asks("tools/new.py:1-6")

    def test_tests_and_other_folders_are_not_compared(self):
        for path in ("tools/test_new.py", "tools/tests/new.py", "lib/new.py"):
            self.write(path, block(6))
        self.assert_silent()
        self.assert_asks("lib/new.py:1-6", args=("--scope", "tools", "--scope", "./lib"))

    def test_a_scope_named_twice_is_read_once(self):
        self.assert_silent("--scope", "tools", "--scope", "./tools/")

    def test_root_names_another_repository(self):
        self.write("tools/new.py", block(6))
        code, out = self.run_check("--root", str(self.root), cwd=Path(__file__).resolve().parent)
        self.assertEqual(code, 1, out)
        self.assertIn("tools/new.py:1-6", out)


class Reasons(Copies):
    def test_a_reason_above_the_copy_or_inside_it_answers(self):
        reason = "# Copied on purpose: the two may drift apart\n"
        first, rest = block(6).split("\n", 1)
        for text in (reason + block(6), f"{first}\n{reason}{rest}"):
            with self.subTest(text):
                self.write("tools/new.py", other("c") + text)
                self.assert_silent()

    def test_a_reason_added_beside_the_old_copy_answers(self):
        self.write("tools/old.py", other("a") + "# Copied on purpose: the two may drift apart\n" + block(6))
        self.write("tools/new.py", block(6))
        self.assert_silent()

    def test_a_blank_reason_does_not(self):
        for reason in ("", "  ", " ok", " 1234", " # noqa: E402", " // eslint-disable"):
            with self.subTest(reason):
                self.write("tools/new.py", f"# Copied on purpose:{reason}\n" + block(6))
                self.assert_asks("tools/new.py:2-7")

    def test_a_reason_further_away_does_not(self):
        reason = "# Copied on purpose: the two may drift apart\n"
        for text in (reason + "\n" + block(6), block(6) + reason):
            with self.subTest(text):
                self.write("tools/new.py", text)
                self.assert_asks("tools/new.py")

    def test_a_reason_that_was_already_there_does_not(self):
        reason = "# Copied on purpose: the two may drift apart\n"
        self.write("tools/old.py", other("a") + reason + block(6))
        self.write("tools/free.py", other("b") + reason)
        self.settle()
        self.write("tools/new.py", block(6))
        self.assert_asks("tools/new.py:1-6")
        self.git("rm", "-qf", "tools/new.py")
        self.write("tools/free.py", other("b") + reason + block(6))
        self.assert_asks("tools/free.py:10-15")

    def test_each_copy_needs_its_own_reason(self):
        self.write("tools/new.py", "# Copied on purpose: the two may drift apart\n" + block(6))
        self.write("tools/more.py", block(6))
        out = self.assert_asks("tools/more.py:1-6 and tools/old.py:9-14")
        self.assertNotIn("tools/new.py:2-7 and tools/old.py", out)


class OldCopies(Copies):
    def setUp(self):
        super().setUp()
        self.write("tools/twin.py", other("c") + block(12))
        self.write("tools/old.py", other("a") + block(12))
        self.settle()

    def test_a_moved_file_is_not_a_new_copy(self):
        self.git("mv", "tools/twin.py", "tools/moved.py")
        self.assert_silent()

    def test_a_moved_block_is_not(self):
        self.write("tools/twin.py", other("c"))
        self.write("tools/free.py", other("b") + block(12))
        self.assert_silent()

    def test_an_edit_to_one_copy_or_to_both_is_not(self):
        edited = block(12).replace("step_7 = work(", "step_7 = rest(")
        self.write("tools/twin.py", other("c") + edited)
        self.assert_silent()
        self.write("tools/old.py", other("a") + edited)
        self.assert_silent()


class CannotSay(Copies):
    def test_a_base_that_is_not_a_commit(self):
        self.assert_cannot_say("nowhere is not a commit here", "--base", "nowhere", "--head", "HEAD")

    def test_head_is_the_commit_checked_out_with_nothing_on_top(self):
        base = self.git("rev-parse", "HEAD")
        self.write("tools/new.py", block(6))
        self.commit()
        named = ("--base", base, "--head", "HEAD")
        self.assert_asks("tools/new.py:1-6", args=named)
        self.assert_cannot_say("is not checked out", "--base", base, "--head", base)
        (self.root / "loose.txt").write_text("x", encoding="utf-8")
        self.assert_cannot_say("it holds changes", *named)
        (self.root / "loose.txt").unlink()
        (self.root / "tools/new.py").write_text("x = 1\n", encoding="utf-8")
        self.assert_cannot_say("it holds changes", *named)

    def test_a_changed_file_that_is_not_utf8(self):
        (self.root / "tools/new.py").write_bytes(b"# caf\xe9\n" + block(6).encode())
        self.git("add", "tools/new.py")
        self.assert_cannot_say("not UTF-8")

    def test_a_git_setting_that_hides_every_file_from_cleat(self):
        self.git("config", "diff.mnemonicPrefix", "true")
        for path in ("tools/new.py", "tools/new.jsx", "scripts/new.py"):
            with self.subTest(path):
                self.write(path, block(6))
                self.assert_cannot_say(f"cleat cannot read what changed in {path}.", "--scope", "tools", "--scope", "scripts")
                self.git("rm", "-qf", path)

    def test_a_renamed_file_with_an_edit_is_known_by_its_new_name(self):
        self.write("tools/twin.py", other("c") + other("d") + other("e"))
        self.settle()
        self.git("mv", "tools/twin.py", "tools/moved.py")
        self.git("config", "diff.mnemonicPrefix", "true")
        self.assert_silent()
        self.write("tools/moved.py", other("c") + other("d") + other("e") + block(6))
        self.assert_cannot_say("cleat cannot read what changed in tools/moved.py.")

    def test_a_file_name_that_git_quotes(self):
        (self.root / "tools/caf\u00e9.py").write_text(block(6), encoding="utf-8")
        self.assert_cannot_say("cleat cannot read what changed in tools/caf")
        self.git("add", ".")
        self.assert_cannot_say("cleat cannot read what changed in tools/caf")

    def test_a_file_that_cannot_be_read(self):
        (self.root / "tools/gone.py").symlink_to("nowhere.py")
        self.git("add", ".")
        self.settle()
        self.assert_cannot_say("gone.py: No such file")


class Log(Copies):
    def test_an_ask_leaves_one_line_that_ci_can_send_back(self):
        log = self.root.parent / "log.jsonl"
        self.env["CODE_CHECK_LOG"] = str(log)
        self.assert_silent()
        self.assertFalse(log.exists())
        self.write("tools/new.py", block(6))
        self.assert_asks("tools/new.py")
        [line] = log.read_text(encoding="utf-8").splitlines()
        stored = check_log_fetch.read_line(line, json.loads(line)["repo"])
        self.assertEqual((stored["check"], stored["outcome"]), ("copies", "asked"))


class CopiedFiles(unittest.TestCase):
    def test_they_are_the_source_files_but_for_the_one_listed_change(self):
        for name, blob in BLOBS.items():
            with self.subTest(name):
                text = (CLEAT / name).read_bytes()
                if name == "ratchet.py":
                    self.assertEqual(text.count(ANALYSIS), 1)
                    text = text.replace(ANALYSIS, b"")
                self.assertEqual(hashlib.sha1(b"blob %d\0" % len(text) + text).hexdigest(), blob)

    def test_nothing_else_is_there(self):
        found = {path.relative_to(CLEAT).as_posix() for path in CLEAT.rglob("*")
                 if path.is_file() and "__pycache__" not in path.parts}
        self.assertEqual(found, {*BLOBS, "README.md"})


if __name__ == "__main__":
    unittest.main()
