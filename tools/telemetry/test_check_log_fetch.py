"""Tests for check_log_fetch.py (harmonic-forge#2283): what CI uploads is not trusted."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_log_fetch as clf
import emit

REPO = "o/r"
GOOD = {"check": "imports", "repo": REPO, "date": "2026-12-20T10:00:00Z", "outcome": "refused"}


def zipped(*texts: str) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        for number, text in enumerate(texts):
            archive.writestr(f"{number}.jsonl", text)
    return data.getvalue()


def lines(*rows: object) -> bytes:
    return zipped("".join((row if isinstance(row, str) else json.dumps(row)) + "\n" for row in rows))


def artifact(number: int, **change: object) -> dict:
    return {"id": number, "name": clf.ARTIFACT, "expired": False, "created_at": "2026-12-20T10:05:00Z",
            "workflow_run": {"id": 700 + number, "repository_id": 1, "head_repository_id": 1}, **change}


class Fetch(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Path(folder.name)
        env = mock.patch.dict(os.environ, {emit.STORE_ENV: folder.name})
        env.start()
        self.addCleanup(env.stop)
        self.said = io.StringIO()
        self.downloaded: list[int] = []

    def fetch(self, *found: tuple[dict, object], since: str | None = "2026-12-19T00:00:00Z") -> dict:
        zips = {item["id"]: data for item, data in found}

        def download(repo: str, number: int) -> bytes:
            self.assertEqual(repo, REPO)
            self.downloaded.append(number)
            if isinstance(zips[number], Exception):
                raise zips[number]
            return zips[number]

        half = len(found) // 2  # two pages, as `rest_get` returns them
        pages = [{"total_count": len(found), "artifacts": [item for item, _ in part]} for part in (found[:half], found[half:])]
        with redirect_stderr(self.said):
            return clf.fetch(REPO, lambda path: pages, download, since)

    def rows(self) -> list[dict]:
        return [json.loads(row) for path in sorted(self.store.rglob("*.jsonl")) for row in path.read_text().splitlines()]

    def test_a_line_is_stored_once(self):
        found = (artifact(1), lines(GOOD, {**GOOD, "check": "bypasses"}))
        self.assertEqual(self.fetch(found), {"written": 2, "duplicate": 0, "rejected": 0})
        self.assertEqual(self.fetch(found), {"written": 0, "duplicate": 2, "rejected": 0})
        self.assertEqual({(row["source"], row["event_type"], row["subject_id"], row["repo"], row["ts"]) for row in self.rows()},
                         {("code-check", "check.refused", f"{check}:run-701", REPO, GOOD["date"]) for check in ("imports", "bypasses")})

    def test_only_this_repos_own_unexpired_artifacts_in_the_window_are_downloaded(self):
        fork = {"id": 9, "repository_id": 1, "head_repository_id": 2}
        self.fetch((artifact(1, workflow_run=fork), b""), (artifact(2, expired=True), b""),
                   (artifact(3, created_at="2026-12-18T00:00:00Z"), b""), (artifact(4, workflow_run=None), b""),
                   (artifact(5, workflow_run={"id": 9}), b""), (artifact(6, name="other"), b""), (artifact(7), lines(GOOD)))
        self.assertEqual(self.downloaded, [7])
        self.assertEqual(len(self.rows()), 1)

    def test_a_line_that_the_check_could_not_have_written_is_skipped_and_the_rest_stored(self):
        bad = [{**GOOD, "check": "other"}, {**GOOD, "outcome": "passed"}, {**GOOD, "note": "hello"},
               {**GOOD, "repo": "someone/else"}, {**GOOD, "date": "yesterday"}, {**GOOD, "date": 5}, {**GOOD, "check": ["imports"]},
               {k: v for k, v in GOOD.items() if k != "date"}, [1], "not json", "[" * 5000]
        for row in bad:
            with self.subTest(str(row)[:60]):
                with self.assertRaises(clf.Malformed):
                    clf.read_line(row if isinstance(row, str) else json.dumps(row), REPO)
        self.assertEqual(self.fetch((artifact(1), lines(*bad, GOOD)))["written"], 1)
        self.assertEqual(self.said.getvalue().count("a line skipped"), len(bad))

    def test_a_bad_artifact_is_skipped_and_the_rest_stored(self):
        bad = [zipped((json.dumps(GOOD) + "\n") * 1000), zipped(json.dumps(GOOD), json.dumps(GOOD)), b"not a zip", lines(GOOD)[:-30],
               clf.Gone("HTTP 404"), _not_utf8()]
        for data in (data for data in bad if isinstance(data, bytes)):
            self.assertRaises(clf.Malformed, clf.unpack, data)
        found = [(artifact(number), data) for number, data in enumerate(bad, 1)]
        self.assertEqual(self.fetch(*found, (artifact(50), lines(GOOD)))["written"], 1)
        self.assertEqual(self.said.getvalue().count("skipped"), len(bad))

    def test_a_failed_list_and_a_failed_download_raise(self):
        def refuse(path: str) -> list:
            raise RuntimeError("HTTP 500")
        with self.assertRaises(RuntimeError):
            clf.fetch(REPO, refuse, lambda repo, number: b"", None)
        with self.assertRaises(RuntimeError):
            self.fetch((artifact(1), RuntimeError("no network")))


def _not_utf8() -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("a", b"\xff\xfe\xff")
    return data.getvalue()


class Download(unittest.TestCase):
    def run_with(self, code: int, out: bytes = b"", err: bytes = b"", left: int = 5000, background: str = "1"):
        done = subprocess.CompletedProcess([], code, out, err)
        budget = {"core": {"remaining": left, "reset": 0}}
        with (mock.patch.object(clf.subprocess, "run", return_value=done) as run,
              mock.patch.object(clf.gh_budget, "read", return_value=budget),
              mock.patch.dict(os.environ, {"GH_SHIM_BACKGROUND": background})):
            return clf.download(REPO, 7), run

    def test_it_returns_the_bytes_and_names_its_caller(self):
        data, run = self.run_with(0, b"PK\xff")
        self.assertEqual(data, b"PK\xff")
        self.assertEqual(run.call_args.args[0], ["gh", "api", "repos/o/r/actions/artifacts/7/zip"])
        self.assertEqual(run.call_args.kwargs["env"]["GH_SHIM_CALLER"], "extract_threads")

    def test_only_a_missing_artifact_is_gone(self):
        for err, kind in ((b"gh: Not Found (HTTP 404)", clf.Gone), (b"gh: Gone (HTTP 410)", clf.Gone),
                          (b"gh: Server Error (HTTP 502)", RuntimeError), (b"error connecting to api.github.com", RuntimeError)):
            with self.subTest(err):
                with self.assertRaises(RuntimeError) as caught:
                    self.run_with(1, err=err)
                self.assertIs(type(caught.exception), kind)

    def test_the_background_floor_stops_it(self):
        with self.assertRaisesRegex(RuntimeError, "REST budget low"):
            self.run_with(0, left=10)
        self.run_with(0, left=10, background="")


if __name__ == "__main__":
    unittest.main()
