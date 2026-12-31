"""F2182: the lane status command derives versioned records from live reads."""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import lane_state
import lane_status

REPO = "vitalharmony/harmonic-forge"
HANDOFF = ("## Handoff: Issue #1 -- x\n\n"
           "<!-- l1-post v1; kind=handoff; plan-first=false; sha=abc; "
           f"body-sha256={'a' * 64}; checks=x -->")
L2D = "## L2D -- done\n\ntext"
READY = ("Ready for Lane 3.\n\n<!-- l1-post v1; kind=ready-for-l3; sha=abc; "
         f"body-sha256={'a' * 64}; checks=x -->")


def answer(number, *bodies, state="open", pull=False):
    kind = "pull" if pull else "issues"
    return SimpleNamespace(issue={"state": state, "html_url": f"https://github.com/{REPO}/{kind}/{number}"},
                           comments=[{"body": body} for body in bodies])


class LaneStatusTests(unittest.TestCase):
    def run_status(self, args, reader=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        reader = reader or (lambda repo, number: answer(number))
        with mock.patch.object(lane_status.gh_read, "thread", side_effect=reader) as read, \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = lane_status.main(["--repo", REPO, *args])
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue(), read.call_args_list

    def test_open_threads_match_classifier_and_vocabulary(self):
        for bodies, subkey in (((), None), ((HANDOFF,), None),
                               ((HANDOFF, L2D), lane_state.SUBKEY_AWAITING_REVIEW),
                               ((HANDOFF, L2D, READY), lane_state.SUBKEY_AWAITING_SPEC)):
            with self.subTest(bodies=bodies):
                thread = answer(1, *bodies)
                expected = lane_state.classify({"comments": thread.comments,
                                                "fields": {"Tier": "standard"}}, [])
                self.assertEqual(expected.subkey, subkey)
                vocab = lane_state.VOCABULARY[expected.subkey or expected.key]
                code, out, _, calls = self.run_status(["1", "--json"], lambda *_: thread)
                self.assertEqual(code, 0)
                self.assertEqual(calls, [mock.call(REPO, 1)])
                record = json.loads(out)["issues"][0]
                self.assertEqual((record["state"], record["substate"], record["owner"],
                                  record["owes"], record["next_lane"]),
                                 (expected.key, expected.subkey, *vocab[:3]))

    def test_closed_issue(self):
        code, out, _, _ = self.run_status(["1", "--json"], lambda *_: answer(1, HANDOFF, state="closed"))
        self.assertEqual(code, 0)
        record = json.loads(out)["issues"][0]
        self.assertEqual(record["state"], "closed")
        self.assertIsNone(record["owner"])
        self.assertIsNone(record["next_lane"])

    def test_read_failure_has_no_state_and_keeps_other_records(self):
        def reader(repo, number):
            if number == 1:
                raise RuntimeError("failed read")
            return answer(number)

        code, out, err, _ = self.run_status(["1", "2", "--json"], reader)
        self.assertEqual(code, 1)
        records = json.loads(out)["issues"]
        self.assertTrue(records[0]["unreadable"])
        for field in ("state", "substate", "owner", "owes", "next_lane"):
            self.assertIsNone(records[0][field])
        self.assertEqual(records[1]["state"], "no-handoff")
        self.assertIn("failed read", err)

    def test_format_version_1_fields_are_stable(self):
        code, out, _, _ = self.run_status(["1", "--json"])
        self.assertEqual(code, 0)
        document = json.loads(out)
        self.assertEqual(document["format_version"], 1)
        # Removing or renaming a field requires a minor release and a new version.
        self.assertTrue({"format_version", "repo", "listed_at", "complete", "issues"} <= document.keys())
        self.assertTrue({"number", "unreadable", "state", "substate", "owner", "owes", "next_lane"}
                        <= document["issues"][0].keys())
        self.assertIsNone(document["listed_at"])
        self.assertTrue(document["complete"])

    def snapshot(self, directory, items, **overrides):
        path = Path(directory) / "scan.json"
        snapshot = {"repo": REPO, "scope": "open-issues", "fetched_at": 1700000000,
                    "truncated": False, "pages": [{"items": items}]}
        snapshot.update(overrides)
        path.write_text(json.dumps(snapshot))
        return str(path)

    def test_scan_slices_and_empty_result(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.snapshot(directory, [{"number": n} for n in reversed(range(1, 12))])
            for after, expected, complete in (([], list(range(1, 9)), False),
                                               (["--after", "8"], [9, 10, 11], True),
                                               (["--after", "11"], [], True)):
                code, out, err, calls = self.run_status(["--scan-file", path, *after, "--json"])
                self.assertEqual(code, 0)
                document = json.loads(out)
                self.assertEqual(document["complete"], complete)
                self.assertEqual(document["listed_at"], "2023-11-14T22:13:20+00:00")
                self.assertEqual([r["number"] for r in document["issues"]], expected)
                self.assertEqual(calls, [mock.call(REPO, n) for n in expected])
                if not complete:
                    self.assertIn("--after 8", err)

    def test_truncated_last_slice_and_pull_filter(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.snapshot(directory, [{"number": 1}, {"number": 2, "pull_request": None},
                                             *[{"number": n} for n in range(3, 10)]], truncated=True)
            reader = lambda repo, number: answer(number, pull=number == 1)
            code, out, err, calls = self.run_status(["--scan-file", path, "--json"], reader)
            self.assertEqual(code, 0)
            self.assertEqual(len(calls), 8)
            document = json.loads(out)
            self.assertEqual([r["number"] for r in document["issues"]], list(range(2, 9)))
            self.assertFalse(document["complete"])
            self.assertIn("--after 8", err)
            code, out, err, _ = self.run_status(["--scan-file", path, "--after", "8", "--json"], reader)
            self.assertEqual(code, 0)
            self.assertFalse(json.loads(out)["complete"])
            self.assertIn("truncated", err)
            self.assertNotIn("--after", err)

    def test_refused_scan_files(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "scan.json"
            for malformed in ("not JSON", "{}", '{"repo": "o/r"}'):
                path.write_text(malformed)
                self.assert_usage_error(["--scan-file", str(path)])
            for items, override in (([{}], {}), ([{"number": 1.5}], {}), ([{"number": True}], {}),
                                    ([{"number": 0}], {}), ([{"number": 1}], {"repo": "o/r"}),
                                    ([{"number": 1}], {"scope": "open-prs"}),
                                    ([{"number": 1}], {"fetched_at": "now"}),
                                    ([{"number": 1}], {"fetched_at": None})):
                with self.subTest(items=items, override=override):
                    path = self.snapshot(directory, items, **override)
                    self.assert_usage_error(["--scan-file", path])

    def assert_usage_error(self, args):
        code, out, _, calls = self.run_status([*args, "--json"])
        self.assertEqual((code, out, calls), (2, "", []))

    def test_usage_errors_and_duplicate_number(self):
        for args in ([], ["0"], ["1", "--after", "2"], ["1", "--scan-file", "missing"],
                     [str(n) for n in range(1, 10)], ["--scan-file", "missing"]):
            with self.subTest(args=args):
                self.assert_usage_error(args)
        code, out, _, calls = self.run_status(["1", "1", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)["issues"]), 1)
        self.assertEqual(calls, [mock.call(REPO, 1)])

    def test_named_pull_request_is_usage_error_without_partial_stdout(self):
        for args in (["1", "2", "--json"], ["1", "2"]):
            code, out, err, _ = self.run_status(args, lambda _, n: answer(n, pull=n == 2))
            self.assertEqual((code, out), (2, ""))
            self.assertIn("pull request", err)

    def test_text_and_no_local_writes(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as cwd:
            original = Path.cwd()
            try:
                os.chdir(cwd)
                with mock.patch.dict(os.environ, {"HOME": home, "XDG_CONFIG_HOME": home}):
                    code, out, _, _ = self.run_status(["1"], lambda *_: answer(1, HANDOFF))
                self.assertEqual(code, 0)
                self.assertEqual(out, "#1 ready.implement: l2 owes implement, then l1\n")
                self.assertEqual(list(Path(home).iterdir()), [])
                self.assertEqual(list(Path(cwd).iterdir()), [])
            finally:
                os.chdir(original)


if __name__ == "__main__":
    unittest.main()
