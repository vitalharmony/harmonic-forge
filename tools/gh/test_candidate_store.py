#!/usr/bin/env python3
"""harmonic-forge#1593: the belt candidate writer moved to the core `candidate_store`.

Pins the split: one copy of each store helper (deferral_store's), the belt reading
what the writer wrote under the same default, the attribute HRSE2's conftest patches,
and harmonic-forge#865's guard kept on the new writer.

Run: python3 tools/gh/test_candidate_store.py
"""
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import belt_candidates  # noqa: E402
import candidate_store  # noqa: E402
import deferral_store  # noqa: E402

REPO = "vitalharmony/hrse"
KINDS, POSTERS = {"l2": ("handoff",)}, {"l2": ("l1",)}
HELPERS = ("_refuses_real_store", "_refused", "_candidate_path", "_store_lock", "_replace")


class OneCopyOfEachHelperTests(unittest.TestCase):
    def test_each_helper_is_deferral_stores_in_both_modules(self):
        for name in HELPERS:
            with self.subTest(helper=name):
                self.assertIs(getattr(candidate_store, name), getattr(deferral_store, name))
                self.assertIs(getattr(belt_candidates, name), getattr(deferral_store, name))

    def test_belt_candidates_no_longer_writes(self):
        self.assertFalse(hasattr(belt_candidates, "record_candidate"))


class RoundTripTests(unittest.TestCase):
    def test_the_belt_reads_what_the_writer_wrote_under_one_base_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            candidate_store.record_candidate(REPO, 3, "handoff", "l1", base_dir=Path(tmp))
            self.assertEqual(belt_candidates.read_candidates(
                [REPO], "l2", queue_kinds=KINDS, queue_posters=POSTERS, base_dir=Path(tmp)),
                {(REPO, 3)})

    def test_the_belt_reads_the_writers_default_at_call_time(self):
        # No base_dir on either side: the redirect of candidate_store's default
        # alone must move the reader too.
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(candidate_store, "DEFAULT_CANDIDATES_DIR", Path(tmp)):
            candidate_store.record_candidate(REPO, 4, "handoff", "l1")
            self.assertEqual(len(list(Path(tmp).glob("*.json"))), 1)
            self.assertEqual(belt_candidates.read_candidates(
                [REPO], "l2", queue_kinds=KINDS, queue_posters=POSTERS), {(REPO, 4)})
            self.assertFalse(belt_candidates.closed_marked(REPO, 4))


class HrseConftestAttributeTests(unittest.TestCase):
    def test_both_modules_keep_a_default_candidates_dir(self):
        # HRSE2's scripts/conftest.py patches both with raising=True (hrse#2903).
        # Presence only: run_tests rebinds candidate_store's value to a temp dir.
        self.assertTrue(hasattr(candidate_store, "DEFAULT_CANDIDATES_DIR"))
        self.assertTrue(hasattr(belt_candidates, "DEFAULT_CANDIDATES_DIR"))


class RealStoreGuardTests(unittest.TestCase):
    def test_a_flagged_record_aimed_at_the_real_store_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            with mock.patch.object(deferral_store, "REAL_CANDIDATES_DIR", real), \
                    mock.patch.dict(os.environ, {deferral_store.TESTING_ENV: "1"}), \
                    mock.patch.object(sys, "stderr", io.StringIO()) as err:
                candidate_store.record_candidate(REPO, 5, "handoff", "l1", base_dir=real)
            self.assertFalse(real.exists() and any(real.iterdir()))
            self.assertIn("not writing the real candidate store", err.getvalue())


if __name__ == "__main__":
    unittest.main()
