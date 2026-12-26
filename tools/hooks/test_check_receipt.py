"""harmonic-forge#975: the pre-push gate for Tooling Exception branches."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_receipt as C  # noqa: E402

SHA = "a" * 40
OTHER = "b" * 40
SLUG = "vitalharmony__harmonic-forge"
SSH = "git@github.com:vitalharmony/harmonic-forge.git"


def line(branch: str, sha: str = SHA, local: str | None = None) -> str:
    return f"{local or 'refs/heads/' + branch} {sha} refs/heads/{branch} {'0' * 40}"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        patch = mock.patch.object(C, "STORE", Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)
        self.err = mock.patch("sys.stderr", new_callable=lambda: __import__("io").StringIO())
        self.stderr = self.err.start()
        self.addCleanup(self.err.stop)

    def receipt(self, sha: str = SHA):
        path = C.receipt_path(SLUG, sha)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()


class RepoSlug(unittest.TestCase):
    def test_url_forms_normalize_alike(self):
        for url in (SSH, "https://github.com/vitalharmony/harmonic-forge",
                    "https://github.com/vitalharmony/harmonic-forge.git",
                    "ssh://git@github.com/vitalharmony/harmonic-forge.git",
                    "ssh://git@ssh.github.com:443/vitalharmony/harmonic-forge.git",
                    "https://GitHub.com/VitalHarmony/Harmonic-Forge.git"):
            self.assertEqual(C.repo_slug(url), SLUG, url)


class Verify(Base):
    def test_te_branch_without_receipt_is_refused(self):
        with mock.patch.object(C, "labels", return_value=["tooling-exception"]):
            self.assertEqual(C.verify(SSH, [line("fix/975-x")]), 1)
        self.assertIn("no passing `mise run local-check` or `mise run check` receipt", self.stderr.getvalue())

    def test_te_branch_with_receipt_passes_across_url_forms(self):
        self.receipt()  # recorded from an https origin, pushed over ssh
        with mock.patch.object(C, "labels", return_value=["tooling-exception"]):
            self.assertEqual(C.verify(SSH, [line("fix/975-x")]), 0)

    def test_rebased_commit_needs_its_own_receipt(self):
        self.receipt(SHA)
        with mock.patch.object(C, "labels", return_value=["tooling-exception"]):
            self.assertEqual(C.verify(SSH, [line("fix/975-x", OTHER)]), 1)

    def test_non_te_branch_passes(self):
        with mock.patch.object(C, "labels", return_value=["feature"]):
            self.assertEqual(C.verify(SSH, [line("feat/2360-x")]), 0)

    def test_unmatched_branch_names_are_not_looked_up(self):
        with mock.patch.object(C, "labels") as looked:
            self.assertEqual(C.verify(SSH, [line("feat/975x"), line("main")]), 0)
            looked.assert_not_called()

    def test_deletion_of_te_branch_passes(self):
        deletion = f"(delete) {'0' * 40} refs/heads/fix/975-old {SHA}"
        with mock.patch.object(C, "labels", return_value=["tooling-exception"]):
            self.assertEqual(C.verify(SSH, [deletion]), 0)

    def test_head_refspec_is_gated_by_its_remote_ref(self):
        with mock.patch.object(C, "labels", return_value=["tooling-exception"]):
            self.assertEqual(C.verify(SSH, [line("fix/975-x", local="HEAD")]), 1)

    def test_lookup_failure_warns_and_passes(self):
        failed = subprocess.CompletedProcess([], 1, "", "gh: error")
        with mock.patch.object(C.subprocess, "run", return_value=failed):
            self.assertEqual(C.verify(SSH, [line("fix/975-x")]), 0)
        self.assertIn("WARNING", self.stderr.getvalue())


class Main(Base):
    def test_unreadable_store_warns_and_passes(self):
        stdin = mock.patch("sys.stdin", __import__("io").StringIO(line("fix/975-x") + "\n"))
        with stdin, mock.patch.object(C, "labels", return_value=["tooling-exception"]), \
                mock.patch.object(C, "receipt_path", side_effect=PermissionError("denied")):
            self.assertEqual(C.main(["x", "verify", "origin", SSH]), 0)
        self.assertIn("WARNING", self.stderr.getvalue())


    def test_a_label_error_on_a_later_ref_keeps_the_earlier_refusal(self):
        def lookup(slug, issue):
            if issue == "976":
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
            return ["tooling-exception"]

        with mock.patch.object(C, "labels", side_effect=lookup):
            self.assertEqual(C.verify(SSH, [line("fix/975-x"), line("fix/976-y")]), 1)
        self.assertIn("WARNING", self.stderr.getvalue())

    def test_an_error_on_one_ref_keeps_another_refs_refusal(self):
        real = C.receipt_path

        def flaky(slug, sha):
            if sha == OTHER:
                raise PermissionError("denied")
            return real(slug, sha)

        refs = [line("fix/975-x"), line("fix/975-y", OTHER)]
        with mock.patch.object(C, "labels", return_value=["tooling-exception"]), \
                mock.patch.object(C, "receipt_path", side_effect=flaky):
            self.assertEqual(C.verify(SSH, refs), 1)
        self.assertIn("WARNING", self.stderr.getvalue())


class Record(Base):
    def setUp(self):
        super().setUp()
        # harmonic-forge#1213: l1-post exports both receipt vars into its check.
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in (C.SOURCE_ENV, C.FORGE_SHA_ENV):
            os.environ.pop(key, None)

    def _repo(self, root: Path):
        run = lambda *a: subprocess.run(["git", *a], cwd=root, check=True, capture_output=True)  # noqa: E731
        run("init", "-q")
        run("remote", "add", "origin", "https://github.com/vitalharmony/harmonic-forge.git")
        (root / "f").write_text("x")
        run("add", "f")
        run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "c")
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True,
                              text=True).stdout.strip()

    def test_clean_tree_records_head(self):
        with TemporaryDirectory() as d:
            head = self._repo(Path(d))
            C.record(d)
            self.assertTrue(C.receipt_path(SLUG, head).exists())

    def test_head_moved_during_check_refuses(self):
        with TemporaryDirectory() as d:
            head = self._repo(Path(d))
            self.assertEqual(C.record(d, head=OTHER), 0)
            self.assertFalse(C.receipt_path(SLUG, head).exists())

    def test_no_origin_warns_and_does_not_fail(self):
        with TemporaryDirectory() as d:
            self._repo(Path(d))
            subprocess.run(["git", "remote", "remove", "origin"], cwd=d, check=True)
            self.assertEqual(C.record(d), 0)
        self.assertIn("WARNING", self.stderr.getvalue())

    def test_untracked_file_refuses(self):
        with TemporaryDirectory() as d:
            head = self._repo(Path(d))
            (Path(d) / "untracked").write_text("y")
            C.record(d)
            self.assertFalse(C.receipt_path(SLUG, head).exists())


class LocalCheck(Record):
    """harmonic-forge#1343: the machine-local receipt pre-push accepts, its
    no-overwrite rule and the upgrade path."""

    def _source(self, head):
        return C.lookup(SLUG, head)["source"]

    def test_push_with_only_a_local_check_receipt_passes(self):
        with TemporaryDirectory() as d:
            head = self._repo(Path(d))
            C.record(d, source=C.LOCAL_CHECK_SOURCE)
            self.assertEqual(self._source(head), "local-check")
            with mock.patch.object(C, "labels", return_value=["tooling-exception"]):
                self.assertEqual(C.verify(SSH, [line("fix/1343-x", sha=head)]), 0)

    def test_push_with_no_receipt_is_refused(self):
        with mock.patch.object(C, "labels", return_value=["tooling-exception"]):
            self.assertEqual(C.verify(SSH, [line("fix/1343-x", sha=OTHER)]), 1)

    def test_push_with_an_l1_post_scratch_receipt_still_passes(self):
        with TemporaryDirectory() as d:
            head = self._repo(Path(d))
            with mock.patch.dict(os.environ, {C.SOURCE_ENV: C.L1_POST_SOURCE}):
                C.record(d)
            with mock.patch.object(C, "labels", return_value=["tooling-exception"]):
                self.assertEqual(C.verify(SSH, [line("fix/1343-x", sha=head)]), 0)

    def test_local_check_after_l1_post_scratch_keeps_l1_post_scratch(self):
        with TemporaryDirectory() as d:
            head = self._repo(Path(d))
            with mock.patch.dict(os.environ, {C.SOURCE_ENV: C.L1_POST_SOURCE}):
                C.record(d)
            C.record(d, source=C.LOCAL_CHECK_SOURCE)
            self.assertEqual(self._source(head), C.L1_POST_SOURCE)

    def test_local_check_after_check_keeps_check(self):
        with TemporaryDirectory() as d:
            head = self._repo(Path(d))
            C.record(d)
            C.record(d, source=C.LOCAL_CHECK_SOURCE)
            self.assertEqual(self._source(head), "check")

    def test_the_source_override_never_relabels_a_local_check_as_full(self):
        # harmonic-forge#1343 preclose pass 1: with the override set, a
        # local-check run neither becomes l1-post-scratch nor replaces a check.
        # harmonic-forge#894 C1: it is labeled l1-post-scratch-local instead.
        with TemporaryDirectory() as d:
            head = self._repo(Path(d))
            with mock.patch.dict(os.environ, {C.SOURCE_ENV: C.L1_POST_SOURCE}):
                C.record(d, source=C.LOCAL_CHECK_SOURCE)
            self.assertEqual(self._source(head), C.L1_POST_LOCAL_SOURCE)
            self.assertNotEqual(C.L1_POST_LOCAL_SOURCE, C.L1_POST_SOURCE)
        with TemporaryDirectory() as d:
            head = self._repo(Path(d))
            C.record(d)
            with mock.patch.dict(os.environ, {C.SOURCE_ENV: C.L1_POST_SOURCE}):
                C.record(d, source=C.LOCAL_CHECK_SOURCE)
            self.assertEqual(self._source(head), "check")

    def test_check_after_local_check_upgrades_it(self):
        with TemporaryDirectory() as d:
            head = self._repo(Path(d))
            C.record(d, source=C.LOCAL_CHECK_SOURCE)
            C.record(d)
            self.assertEqual(self._source(head), "check")

    def test_main_parses_source_and_refuses_an_unknown_one(self):
        self.assertEqual(C.main(["x", "record", "--source", "bogus"]), 2)


class CheckFull(LocalCheck.__base__):
    """harmonic-forge#1586: hrse's `check-full` records its own receipt source."""
    _source = LocalCheck._source

    def test_main_accepts_check_full_and_still_refuses_an_unknown_source(self):  # TC1-2, AC1
        with TemporaryDirectory() as d:
            head = self._repo(Path(d))
            self.assertEqual(C.main(["x", "record", "--repo-root", d, "--source", "check-full"]), 0)
            self.assertEqual(self._source(head), "check-full")
        self.assertEqual(C.main(["x", "record", "--source", "bogus"]), 2)

    def test_check_full_replaces_a_local_check_or_check_receipt(self):  # TC3, AC2
        for first in (C.LOCAL_CHECK_SOURCE, "check"):
            with self.subTest(first=first), TemporaryDirectory() as d:
                head = self._repo(Path(d))
                C.record(d, source=first)
                C.record(d, source=C.CHECK_FULL_SOURCE)
                self.assertEqual(self._source(head), "check-full")

    def test_the_l1_post_override_never_relabels_check_full(self):  # TC4, AC3
        with TemporaryDirectory() as d:
            head = self._repo(Path(d))
            with mock.patch.dict(os.environ, {C.SOURCE_ENV: C.L1_POST_SOURCE}):
                C.record(d, source=C.CHECK_FULL_SOURCE)
            self.assertEqual(self._source(head), "check-full")


class ScratchLocal(Record):
    """harmonic-forge#894 C1."""

    def _source(self, head):
        return C.lookup(SLUG, head)["source"]

    def test_a_scratch_local_check_never_replaces_a_full_scratch_receipt(self):
        with TemporaryDirectory() as d:
            head = self._repo(Path(d))
            with mock.patch.dict(os.environ, {C.SOURCE_ENV: C.L1_POST_SOURCE}):
                C.record(d)
                C.record(d, source=C.LOCAL_CHECK_SOURCE)
            self.assertEqual(self._source(head), C.L1_POST_SOURCE)

    def test_a_full_scratch_check_upgrades_a_scratch_local_receipt(self):
        with TemporaryDirectory() as d:
            head = self._repo(Path(d))
            with mock.patch.dict(os.environ, {C.SOURCE_ENV: C.L1_POST_SOURCE}):
                C.record(d, source=C.LOCAL_CHECK_SOURCE)
                C.record(d)
            self.assertEqual(self._source(head), C.L1_POST_SOURCE)


if __name__ == "__main__":
    unittest.main()
