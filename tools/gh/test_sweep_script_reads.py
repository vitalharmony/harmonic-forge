#!/usr/bin/env python3
"""harmonic-forge#2007: a sweep case reads the Lane 3 testplan files its run names."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import l1_post  # noqa: E402
import sweep_script_reads as ssr  # noqa: E402


def spec(*cases):
    block = json.dumps({"cases": [{"id": i, "run": r} for i, r in cases]})
    return f"## Lane 3 Test Spec\n\n```lane3-spec\n{block}\n```\n"


def sweep(*entries):
    lines = ["## Gate-Readiness Sweep — F1", ""]
    for n, (case, ran) in enumerate(entries, 1):
        lines.append(f"{n}. {case} — ready: x.")
        lines.append(f"   Ran: `{ran}`")
    return "\n".join(lines) + "\n"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        (self.root / "h1").mkdir()
        self.script = self.root / "h1" / "check.py"
        self.script.write_text("print(1)\n")
        self.js = self.root / "h1" / "render.js"
        self.js.write_text("1\n")
        self.addCleanup(self.tmp.cleanup)

    def problems(self, spec_body, sweep_body):
        return ssr.unread_testplan_files(sweep_body, spec_body, False, root=self.root)


class IncidentTests(Base):
    def test_incident_ls_is_refused(self):
        p = str(self.script)
        out = self.problems(spec(("TC4", f"python3 {p}")), sweep(("TC4", f"cd /x && ls {p} y.json")))
        self.assertEqual(len(out), 1)
        self.assertIn("TC4", out[0])
        self.assertIn(p, out[0])

    def test_ls_of_the_path_is_not_a_read(self):
        self.assertFalse(ssr.reads(f"ls {self.script}", str(self.script)))
        self.assertTrue(ssr.reads(f"cat {self.script}", str(self.script)))

    def test_env_prefixed_node_script_is_refused(self):
        run = f"PLAYWRIGHT_BROWSERS_PATH=/opt/b node {self.js} /out"
        out = self.problems(spec(("TC7", run)), sweep(("TC7", "ls /out")))
        self.assertEqual(len(out), 1)
        self.assertIn(str(self.js), out[0])

    def test_env_value_naming_a_testplan_file_is_found(self):
        self.assertEqual(ssr.testplan_files(f"CFG={self.script} make x", self.root), [str(self.script)])


class ReadTests(Base):
    def test_each_reader_form_is_accepted(self):
        p = str(self.script)
        for ran in (f"cat {p}", f"sed -n 1,80p {p}", f"grep -n x {p}", f"cd /y && nl {p}",
                    f"head -50 {p}", f"awk 1 {p}", f"/usr/bin/tail {p}"):
            with self.subTest(ran=ran):
                self.assertEqual(self.problems(spec(("TC1", f"python3 {p}")), sweep(("TC1", ran))), [])

    def test_relative_path_is_refused(self):
        p = str(self.script)
        out = self.problems(spec(("TC1", f"python3 {p}")), sweep(("TC1", "cd /x && cat h1/check.py")))
        self.assertEqual(len(out), 1)

    def test_tilde_path_is_matched_as_written(self):
        home = str(self.root.parent)
        with mock.patch.dict(os.environ, {"HOME": home}):
            tilde = "~/" + str(self.script.relative_to(home))
            self.assertEqual(self.problems(spec(("TC1", f"bash {tilde}")), sweep(("TC1", f"cat {tilde}"))), [])
            self.assertEqual(len(self.problems(spec(("TC1", f"bash {tilde}")),
                                               sweep(("TC1", f"cat {self.script}")))), 1)

    def test_a_read_in_another_case_does_not_count(self):
        p = str(self.script)
        out = self.problems(spec(("TC1", f"python3 {p}"), ("TC2", "true")),
                            sweep(("TC1", "true"), ("TC2", f"cat {p}")))
        self.assertEqual(len(out), 1)
        self.assertIn("TC1", out[0])

    def test_carried_forward_case_is_refused(self):
        p = str(self.script)
        body = ("## Gate-Readiness Sweep — F1\n\n1. TC1 — ready: carried forward, not re-run: "
                "issuecomment-1234567\n")
        self.assertEqual(len(self.problems(spec(("TC1", f"python3 {p}")), body)), 1)


class ScopeTests(Base):
    def test_repo_file_needs_nothing(self):
        outside = tempfile.NamedTemporaryFile(suffix=".py", delete=False)
        self.addCleanup(os.unlink, outside.name)
        run = f"python3 -m pytest {outside.name}"
        self.assertEqual(self.problems(spec(("TC1", run)), sweep(("TC1", "true"))), [])

    def test_missing_file_under_root_needs_nothing(self):
        run = f"python3 {self.root}/h1/gone.py"
        self.assertEqual(self.problems(spec(("TC1", run)), sweep(("TC1", "true"))), [])

    def test_directory_under_root_needs_nothing(self):
        self.assertEqual(ssr.testplan_files(f"ls {self.root}/h1", self.root), [])

    def test_unparseable_run_is_refused(self):
        out = self.problems(spec(("TC1", "python3 'unclosed")), sweep(("TC1", "true")))
        self.assertEqual(len(out), 1)
        self.assertIn("cannot be parsed", out[0])

    def test_no_block_yields_nothing(self):
        self.assertEqual(self.problems("## Lane 3 Test Spec\n\nno block\n", sweep(("TC1", "true"))), [])

    def test_every_case_is_checked_whatever_its_class(self):
        # The incident's TC4 was an `ac` case, so a class filter would miss it.
        p = str(self.script)
        body = spec(("TC4", f"python3 {p}")) + "\n<!-- l1-post v1; kind=spec; classes=4:ac -->\n"
        self.assertEqual(len(self.problems(body, sweep(("TC4", f"ls {p}")))), 1)


class CallSiteTests(Base):
    def test_validator_fails_naming_the_case(self):
        p = str(self.script)
        with mock.patch.object(ssr, "testplan_root", return_value=self.root):
            with self.assertRaises(SystemExit) as caught:
                l1_post.validate_sweep_script_reads(sweep(("TC4", f"ls {p}")), spec(("TC4", f"python3 {p}")))
        self.assertIn("TC4", str(caught.exception))
        self.assertIn("harmonic-forge#2007", str(caught.exception))

    def test_validator_passes_a_read(self):
        p = str(self.script)
        with mock.patch.object(ssr, "testplan_root", return_value=self.root):
            l1_post.validate_sweep_script_reads(sweep(("TC4", f"cat {p}")), spec(("TC4", f"python3 {p}")))


if __name__ == "__main__":
    unittest.main()
