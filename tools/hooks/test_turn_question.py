#!/usr/bin/env python3
"""Tests for `turn_question.last_assistant_text`'s reading (harmonic-forge#2040).

The question detector's own tests stay in `test_block_batch_stop.py`, where
they moved from; this file covers how the turn-final text is read: the
payload's `last_assistant_message` first, then a bounded transcript tail
through `session_model._tail_lines`, skipping sidechain records.
"""
from __future__ import annotations

import builtins
import json
import pathlib
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import turn_question  # noqa: E402

_MIB = 1 << 20


def _assistant(text: str, **extra) -> str:
    return json.dumps({"type": "assistant", **extra,
                       "message": {"content": [{"type": "text", "text": text}]}})


def _user(text: str) -> str:
    return json.dumps({"type": "user", "message": {"content": text}})


class _CountingHandle:
    """A binary file handle that totals the bytes `read` returns."""

    def __init__(self, handle, counter: list[int]) -> None:
        self._handle = handle
        self._counter = counter

    def read(self, *args):
        data = self._handle.read(*args)
        self._counter[0] += len(data)
        return data

    def __getattr__(self, name):
        return getattr(self._handle, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self._handle.close()


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def transcript(self, *records: str) -> Path:
        path = self.tmp / "t.jsonl"
        path.write_text("".join(r + "\n" for r in records), encoding="utf-8")
        return path


class BoundedRead(_Base):
    """AC1: a transcript larger than the tail bound is read only up to it."""

    def test_reads_at_most_the_bound_and_returns_the_newest_text(self) -> None:
        filler = "x" * (2 * _MIB)
        path = self.transcript(_assistant("OLD"), _user(filler), _user(filler),
                               _user(filler), _assistant("NEW?"))
        self.assertGreater(path.stat().st_size, 4 * _MIB)
        counter = [0]
        real_open = builtins.open

        def counting_open(*args, **kwargs):
            return _CountingHandle(real_open(*args, **kwargs), counter)

        with mock.patch.object(pathlib.Path, "read_text", side_effect=AssertionError), \
                mock.patch.object(pathlib.Path, "read_bytes", side_effect=AssertionError), \
                mock.patch("session_model.open", create=True, new=counting_open):
            text = turn_question.last_assistant_text(path)
        self.assertEqual(text, "NEW?")
        self.assertGreater(counter[0], 0)
        self.assertLessEqual(counter[0], 4 * _MIB + 64 * 1024)

    def test_text_beyond_the_bound_is_not_read(self) -> None:
        """Pass-1 S2: the newest text sits behind more than the bound, in
        fewer than `_TAIL_RECORDS` records, so only the byte cap stops the
        read. The bytes read stay within 4 MiB and the text is not found."""
        filler = "x" * (2 * _MIB)
        path = self.transcript(_assistant("OLD?"), _user(filler), _user(filler),
                               _user(filler), _user("tail"))
        self.assertGreater(path.stat().st_size, 6 * _MIB)
        counter = [0]
        real_open = builtins.open

        def counting_open(*args, **kwargs):
            return _CountingHandle(real_open(*args, **kwargs), counter)

        with mock.patch("session_model.open", create=True, new=counting_open):
            text = turn_question.last_assistant_text(path)
        self.assertEqual(text, "")
        self.assertGreater(counter[0], 0)
        self.assertLessEqual(counter[0], 4 * _MIB)

    def test_a_larger_max_bytes_reads_past_the_default(self) -> None:
        """Pass-1 S1: a caller that allows on "" passes a larger bound."""
        filler = "x" * (2 * _MIB)
        path = self.transcript(_assistant("OLD?"), _user(filler), _user(filler),
                               _user(filler), _user("tail"))
        self.assertEqual(
            turn_question.last_assistant_text(path, max_bytes=sys.maxsize), "OLD?")


class RecordBound(_Base):
    """`_TAIL_RECORDS`: at most 40 records are looked at, newest first."""

    def test_text_in_the_fortieth_record_is_returned(self) -> None:
        path = self.transcript(_assistant("OLD?"),
                               *[_user(f"u{i}") for i in range(39)])
        self.assertEqual(turn_question.last_assistant_text(path), "OLD?")

    def test_text_behind_forty_later_records_is_not_returned(self) -> None:
        path = self.transcript(_assistant("OLD?"),
                               *[_user(f"u{i}") for i in range(40)])
        self.assertEqual(turn_question.last_assistant_text(path), "")


class PayloadFirst(_Base):
    """AC2: the payload's `last_assistant_message` is used without a read."""

    def test_a_payload_message_is_returned_without_reading_the_transcript(self) -> None:
        path = self.transcript(_assistant("OTHER"))
        with mock.patch.object(turn_question, "_tail_lines", side_effect=AssertionError):
            text = turn_question.last_assistant_text(
                path, {"last_assistant_message": "Merge now?"})
        self.assertEqual(text, "Merge now?")

    def test_a_dot_payload_falls_back_to_the_transcript(self) -> None:
        """harmonic-forge#1418: a `·` tick does not hide the earlier question."""
        path = self.transcript(_assistant("Merge F502?"))
        self.assertEqual(
            turn_question.last_assistant_text(path, {"last_assistant_message": "·"}),
            "Merge F502?")


class SidechainSkipped(_Base):
    """AC3: a sidechain assistant record is not the main thread's text."""

    def test_a_newer_sidechain_record_is_skipped(self) -> None:
        path = self.transcript(_assistant("MAIN?"), _assistant("SIDE", isSidechain=True))
        self.assertEqual(turn_question.last_assistant_text(path), "MAIN?")


if __name__ == "__main__":
    unittest.main()
