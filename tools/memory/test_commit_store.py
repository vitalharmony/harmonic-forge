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
#: One of each fixed shape, in halves for the same reason.
KEYS = {"github-token": "gh" + "p_" + "a" * 36, "anthropic-key": "sk-" + "ant-" + "a" * 24,
        "openai-key": "sk-" + "proj-" + "a" * 24, "aws-access-key": KEY, "slack-token": "xo" + "xb-" + "1" * 12,
        "jwt": "ey" + "J" + "a" * 12 + ".b.c", "private-key": "-----BEGIN " + "PRIVATE KEY-----"}


class CommitStore(unittest.TestCase):
    def setUp(self) -> None:
        self.work = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.work, True)
        # Nothing inherited: a GIT_DIR from a hook would send these commits to the caller's repository.
        patched = mock.patch.dict(os.environ, {"PATH": os.environ["PATH"], "HOME": str(self.work)}, clear=True)
        patched.start()
        self.addCleanup(patched.stop)
        self.store = self.work / "store"
        self.store.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "t")
        self.git("config", "user.email", "t@example.invalid")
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

    def last_commit(self) -> list[str]:
        return self.git("show", "--name-only", "--format=", "HEAD").splitlines()

    def make_repository(self, name: str) -> None:
        self.write(f"{name}/inner.md", "x\n")
        inner = ["git", "-C", str(self.store / name), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "inner"]):
            subprocess.run([*inner, *args], check=True)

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
        self.write("notes 1.md", "fine\n")  # the flagged name, read as a pattern, matches it
        code, said = self.run_it()
        self.assertEqual((code, self.commits()), (1, 2), said)
        self.assertIn("notes [1].md", said)
        self.assertIn("aws-access-key", said)
        self.assertNotIn(KEY, said)
        self.assertEqual(self.last_commit(), ["notes 1.md"])
        self.assertEqual(self.git("status", "--porcelain"), '?? "notes [1].md"\n')

    def test_only_flagged_files_changed_is_exit_1_with_no_commit(self) -> None:
        self.write("leak.md", KEY)
        code, said = self.run_it()
        self.assertEqual((code, self.commits()), (1, 1), said)

    def test_every_fixed_shape_is_left_out(self) -> None:
        self.assertEqual(set(KEYS), commit_store.SHAPES)
        for kind, key in KEYS.items():
            self.write(f"{kind}.md", f"it is {key}\n")
        code, said = self.run_it()
        self.assertEqual((code, self.commits()), (1, 1), said)
        for kind in KEYS:
            self.assertIn(f"'{kind}.md': {kind}", said)

    def test_a_name_git_could_read_as_a_stage_number_is_scanned_as_itself(self) -> None:
        for name in ("0:safe.md", "1:1 with a friend.md", "3:x.md"):
            self.write(name, KEY)
        for name in ("safe.md", "2:fine.md"):
            self.write(name, "fine\n")
        code, said = self.run_it()
        self.assertEqual((code, self.last_commit()), (1, ["2:fine.md", "safe.md"]), said)
        self.assertEqual(said.count("LEFT OUT"), 3)

    def test_the_staged_text_is_scanned_not_the_file(self) -> None:
        real = commit_store.git

        def then_edited(store: Path, *args: str) -> bytes:
            out = real(store, *args)
            if args[0] == "add":
                self.write("leak.md", "edited since\n")
            return out
        self.write("leak.md", KEY)
        with mock.patch.object(commit_store, "git", then_edited):
            code, said = self.run_it()
        self.assertEqual((code, self.commits()), (1, 1), said)

    def test_a_key_staged_before_the_run_is_left_out(self) -> None:
        self.write("leak.md", KEY)
        self.git("add", "-A")
        code, said = self.run_it()
        self.assertEqual((code, self.commits()), (1, 1), said)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")

    def test_a_repository_in_the_store_is_left_out_and_named(self) -> None:
        self.make_repository("inner")
        self.write("leak.md", KEY)
        self.write("fine.md", "fine\n")
        code, said = self.run_it()
        self.assertEqual((code, self.last_commit()), (1, ["fine.md"]), said)
        self.assertIn("'inner': a git repository of its own", said)

    def test_the_count_is_what_was_committed(self) -> None:
        self.write("d/a.md", "a\n")
        self.write("d/b.md", "b\n")
        self.run_it()
        shutil.rmtree(self.store / "d")
        self.write("d", KEY)
        code, said = self.run_it()
        self.assertEqual((code, self.commits()), (1, 2), said)
        self.write("new.md", "x\n")
        code, said = self.run_it()
        self.assertEqual((code, self.last_commit()), (1, ["new.md"]), said)
        self.assertIn("committed 1 files", said)

    def test_it_never_pushes(self) -> None:
        remote = self.work / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "-u", "origin", "main")
        self.write("new.md", "x\n")
        code, said = self.run_it()
        self.assertEqual((code, self.commits()), (0, 2), said)
        self.assertEqual(self.git("rev-list", "--count", "origin/main").strip(), "1")

    def test_an_unresolved_conflict_is_not_committed(self) -> None:
        self.write("kept.md", "mine\n")
        self.git("stash")
        self.write("kept.md", "theirs\n")
        self.run_it()
        subprocess.run(["git", "-C", str(self.store), "stash", "pop"], capture_output=True)
        code, said = self.run_it()
        self.assertEqual((code, self.commits()), (2, 2), said)
        self.assertIn("unresolved conflict", said)

    def test_an_inherited_git_dir_does_not_choose_the_repository(self) -> None:
        plain = self.work / "plain"
        plain.mkdir()
        (plain / "note.md").write_text("x\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.store / ".git")}):
            code, said = self.run_it(store=plain)
        self.assertEqual((code, self.commits()), (2, 1), said)

    def test_these_tests_leave_the_callers_repository_alone(self) -> None:
        env = {**os.environ, "GIT_DIR": str(self.store / ".git"), "PYTHONDONTWRITEBYTECODE": "1"}
        done = subprocess.run([sys.executable, __file__, "CommitStore.test_a_clean_store_gets_no_commit"],
                              env=env, capture_output=True, text=True)
        self.assertEqual((done.returncode, self.commits()), (0, 1), done.stderr)

    def test_a_refusal_always_has_gits_reason(self) -> None:
        with self.assertRaisesRegex(commit_store.Refused, "nothing to commit"):
            commit_store.git(self.store, "commit", "-m", "x")

    def test_ordinary_notes_with_addresses_words_and_ids_are_committed(self) -> None:
        self.write("note.md", "token t@example.com https://example.com/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdEF\n")
        code, said = self.run_it()
        self.assertEqual((code, self.commits()), (0, 2), said)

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
                *((lambda name=name: (self.store / ".git" / name).touch(),
                   lambda name=name: (self.store / ".git" / name).unlink())
                  for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"))):
            prepare()
            code, said = self.run_it()
            undo()
            self.assertEqual((code, self.commits()), (2, 1), said)

    def test_a_second_run_waits_for_the_first(self) -> None:
        self.write("leak.md", KEY)
        self.write("new.md", "x\n")
        real, second = commit_store.git, []

        def with_a_second_run(store: Path, *args: str) -> bytes:
            if args[0] == "commit":
                second.append(subprocess.Popen([sys.executable, commit_store.__file__, "--store", str(store)],
                                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True))
                with self.assertRaises(subprocess.TimeoutExpired):
                    second[0].wait(1)
            return real(store, *args)
        with mock.patch.object(commit_store, "git", with_a_second_run):
            code, said = self.run_it()
        again = second[0].communicate(timeout=30)[0]
        self.assertEqual((code, second[0].returncode, self.last_commit()), (1, 1, ["new.md"]), said + again)
        self.assertIn("LEFT OUT 'leak.md'", again)

    def test_a_renamed_note_is_committed(self) -> None:
        (self.store / "kept.md").rename(self.store / "moved.md")
        code, said = self.run_it()
        self.assertEqual((code, self.last_commit(), self.git("status", "--porcelain")), (0, ["moved.md"], ""), said)

    def test_a_file_that_is_not_utf_8_is_committed(self) -> None:
        (self.store / "image.png").write_bytes(b"\x89PNG\xff\xfe\x00")
        code, said = self.run_it()
        self.assertEqual((code, self.last_commit()), (0, ["image.png"]), said)

    def test_a_slow_git_is_a_refusal(self) -> None:
        with mock.patch.object(commit_store.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("git", 120)) as slow:
            code, said = self.run_it()
        self.assertEqual((code, slow.call_args.kwargs["timeout"]), (2, 120), said)
        self.assertIn("REFUSED", said)

    def test_the_timer_runs_it_every_hour(self) -> None:
        units = Path(commit_store.__file__).parent / "systemd"
        service = (units / "forge-memory-commit.service").read_text(encoding="utf-8").splitlines()
        self.assertIn("ExecStart=/usr/bin/python3 %h/harmonic-forge/tools/memory/commit_store.py", service)
        self.assertIn("OnCalendar=hourly", (units / "forge-memory-commit.timer").read_text(encoding="utf-8").splitlines())


if __name__ == "__main__":
    unittest.main()
