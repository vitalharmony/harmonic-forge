"""The memory store's committer (harmonic-forge#1786), against stores made here, never the live one."""
from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import commit_store  # noqa: E402

#: Built at run time, so that no scanner takes this file for a leak.
KEY = "AKIA" + "ABCDEFGHIJKLMNOP"
IDENTITY = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


class CommitStore(unittest.TestCase):
    def setUp(self) -> None:
        self.work = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.work, True)
        patched = mock.patch.dict(os.environ, IDENTITY)
        patched.start()
        self.addCleanup(patched.stop)
        self.store = self.work / "store"
        self.store.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write("kept.md", "one\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "first")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.store), *args], check=True, capture_output=True,
                              text=True).stdout

    def write(self, name: str, text: str) -> None:
        path = self.store / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def run_it(self, *args: str, store: Path | None = None) -> tuple[int, str]:
        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            code = commit_store.main(["--store", str(store or self.store), *args])
        return code, said.getvalue()

    def commits(self) -> int:
        return int(self.git("rev-list", "--count", "HEAD"))

    def test_new_changed_and_deleted_files_are_committed_once(self) -> None:
        self.write("gone.md", "x\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "second")
        (self.store / "gone.md").unlink()
        self.write("kept.md", "two\n")
        self.write("new folder/né w.md", "three\n")
        code, said = self.run_it()
        self.assertEqual((code, self.commits()), (0, 3), said)
        self.assertIn("committed 3 files", said)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertIn("Store snapshot: 3 files", self.git("log", "-1", "--format=%s"))

    def test_a_clean_store_gets_no_commit(self) -> None:
        code, said = self.run_it()
        self.assertEqual((code, self.commits()), (0, 1), said)
        self.assertIn("nothing to commit", said)

    def test_a_file_with_a_key_shape_is_left_out_and_its_neighbor_is_committed(self) -> None:
        self.write("notes [1].md", f"the id is {KEY}\n")
        self.write("neighbor.md", "fine\n")
        code, said = self.run_it()
        self.assertEqual((code, self.commits()), (1, 2), said)
        self.assertIn("notes [1].md", said)
        self.assertIn("aws-access-key", said)
        self.assertNotIn(KEY, said)
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD").split(), ["neighbor.md"])
        self.assertEqual(self.git("status", "--porcelain"), '?? "notes [1].md"\n')

    def test_only_flagged_files_changed_is_exit_1_with_no_commit(self) -> None:
        self.write("leak.md", KEY)
        code, said = self.run_it()
        self.assertEqual((code, self.commits()), (1, 1), said)

    def test_ordinary_notes_with_addresses_words_and_ids_are_committed(self) -> None:
        self.write("note.md", "token t@example.com https://example.com/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdEF\n")
        code, said = self.run_it()
        self.assertEqual((code, self.commits()), (0, 2), said)

    def test_a_dry_run_reports_the_same_and_stages_nothing(self) -> None:
        self.write("folder/a.md", "a\n")
        self.write("folder/b.md", "b\n")
        self.write("leak.md", KEY)
        (self.store / "kept.md").unlink()
        code, said = self.run_it("--dry-run")
        self.assertEqual((code, self.commits()), (1, 1), said)
        self.assertIn("would commit 3 files", said)
        self.assertIn("leak.md", said)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")

    def test_a_locked_index_stops_the_run_and_the_lock_stays(self) -> None:
        self.write("new.md", "x\n")
        lock = self.store / ".git" / "index.lock"
        lock.touch()
        code, said = self.run_it()
        self.assertEqual((code, self.commits()), (2, 1), said)
        self.assertIn("index.lock", said)
        self.assertTrue(lock.exists())

    def test_a_repository_it_may_not_commit_in_is_refused(self) -> None:
        self.write("inner/note.md", "x\n")
        plain, empty = self.work / "plain", self.work / "empty"
        plain.mkdir()
        subprocess.run(["git", "init", "-q", str(empty)], check=True)
        for store in (self.store / "inner", plain, empty):
            with self.subTest(store=store.name):
                code, said = self.run_it(store=store)
                self.assertEqual((code, self.commits()), (2, 1), said)
                self.assertIn("REFUSED", said)
        for prepare, undo in (
                (lambda: self.git("checkout", "-q", "--detach"), lambda: self.git("checkout", "-q", "main")),
                (lambda: (self.store / ".git" / "MERGE_HEAD").write_text(self.git("rev-parse", "HEAD")),
                 lambda: (self.store / ".git" / "MERGE_HEAD").unlink())):
            prepare()
            code, said = self.run_it()
            undo()
            self.assertEqual((code, self.commits()), (2, 1), said)


if __name__ == "__main__":
    unittest.main()
