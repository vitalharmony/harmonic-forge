#!/usr/bin/env python3
"""harmonic-forge#2007 (Option A): Lane 3 declares each case's helper files in
the spec, the spec post checks them, and the sweep must read each one."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import l1_post  # noqa: E402
import post_lane_discussion as P  # noqa: E402
import sweep_script_reads as ssr  # noqa: E402


def spec(*cases, footer=""):
    block = json.dumps({"cases": [dict(c) for c in cases]})
    return f"## Lane 3 Test Spec\n\n```lane3-spec\n{block}\n```\n{footer}"


def case(cid, helpers=None, run="true"):
    out = {"id": cid, "run": run}
    if helpers is not None:
        out["helpers"] = helpers
    return out


def sweep(*entries):
    lines = ["## Gate-Readiness Sweep — F1", ""]
    for n, (cid, ran) in enumerate(entries, 1):
        lines.append(f"{n}. {cid} — ready: x.")
        lines.append(f"   Ran: `{ran}`")
    return "\n".join(lines) + "\n"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "testplan"
        (self.root / "h1").mkdir(parents=True)
        self.script = self.root / "h1" / "check.py"
        self.script.write_text("print(1)\n")
        self.js = self.root / "h1" / "render.js"
        self.js.write_text("1\n")
        patcher = mock.patch.object(P, "_testplan_root", return_value=self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def helper_problems(self, helpers):
        return P._helper_problems("TC1", helpers)

    def sweep_problems(self, spec_body, sweep_body):
        return ssr.unread_helpers(sweep_body, spec_body, False)


class SpecSideTests(Base):
    def test_case_without_helpers_is_refused(self):
        body = spec(case("TC1"))
        problems = P.spec_structure_problems(body)
        self.assertTrue(any('"helpers": []' in p for p in problems), problems)

    def test_empty_helpers_is_accepted(self):
        self.assertEqual(self.helper_problems([]), [])

    def test_empty_helpers_needs_no_root(self):
        with mock.patch.object(P, "_testplan_root", return_value=None):
            self.assertEqual(self.helper_problems([]), [])
            self.assertEqual(len(self.helper_problems([str(self.script)])), 1)

    def test_helpers_must_be_a_list_of_strings(self):
        for bad in ("x", [1], None, {"a": 1}):
            with self.subTest(bad=bad):
                self.assertIn("list of path strings", self.helper_problems(bad)[0])

    def test_existing_helper_is_accepted(self):
        self.assertEqual(self.helper_problems([str(self.script), str(self.js)]), [])

    def test_relative_helper_is_refused(self):
        self.assertIn("not an absolute path", self.helper_problems(["h1/check.py"])[0])
        self.assertIn("not an absolute path", self.helper_problems(["~/x/check.py"])[0])

    def test_missing_or_directory_helper_is_refused(self):
        for path in (self.root / "h1" / "gone.py", self.root / "h1"):
            with self.subTest(path=path):
                self.assertIn("not an existing regular file", self.helper_problems([str(path)])[0])

    def test_helper_outside_root_is_refused(self):
        outside = Path(self.tmp.name).resolve() / "outside.py"
        outside.write_text("x\n")
        link = self.root / "h1" / "link.py"
        link.symlink_to(outside)
        for path in (str(outside), f"{self.root}/h1/../../outside.py", str(link)):
            with self.subTest(path=path):
                self.assertRegex(self.helper_problems([path])[0], "is not under|not a normalized path")

    def test_colliding_case_ids_are_refused(self):
        body = spec(case("TC1", []), case("TC01", []))
        self.assertTrue(any("duplicate case id" in p for p in P.spec_structure_problems(body)))

    def test_a_missing_path_component_is_refused(self):
        for path in (f"{self.root}/gone/../h1/check.py", f"{self.script}/", f"{self.script}/.",
                     f"{self.root}//h1/check.py", f"{self.root}/h1/../h1/check.py"):
            with self.subTest(path=path):
                self.assertEqual(len(self.helper_problems([path])), 1)

    def test_a_path_needing_shell_quoting_is_refused(self):
        for name in ("has space.py", "q'uote.py", "back`tick.py", "semi;colon.py", "dollar$.py"):
            with self.subTest(name=name):
                odd = self.root / "h1" / name
                odd.write_text("x\n")
                self.assertIn("shell quoting", self.helper_problems([str(odd)])[0])

    def test_problems_name_the_case(self):
        body = spec(case("TC4", ["h1/check.py"]))
        self.assertTrue(any(p.startswith("TC4:") for p in P.spec_structure_problems(body)))


class SweepSideTests(Base):
    def test_incident_ls_is_refused(self):
        p = str(self.script)
        out = self.sweep_problems(spec(case("TC4", [p], f"python3 {p}")),
                                  sweep(("TC4", f"cd /x && ls {p} y.json")))
        self.assertEqual(len(out), 1)
        self.assertIn("TC4", out[0])
        self.assertIn(p, out[0])

    def test_run_shape_does_not_matter(self):
        run = f"PLAYWRIGHT_BROWSERS_PATH=/opt/b node {self.js}"
        out = self.sweep_problems(spec(case("TC7", [str(self.js)], run)), sweep(("TC7", "true")))
        self.assertEqual(len(out), 1)
        out = self.sweep_problems(spec(case("TC7", [str(self.js)], "cd /x && bash -c 'node r.js'")),
                                  sweep(("TC7", "true")))
        self.assertEqual(len(out), 1)

    def test_ls_of_the_path_is_not_a_read(self):
        p = str(self.script)
        self.assertFalse(ssr.reads(f"   Ran: `ls {p}`", p))
        self.assertTrue(ssr.reads(f"   Ran: `cat {p}`", p))

    def test_orig_suffix_is_not_a_read(self):
        p = str(self.script)
        self.assertFalse(ssr.reads(f"Ran: `cat {p}.orig`", p))
        self.assertEqual(len(self.sweep_problems(spec(case("TC1", [p])), sweep(("TC1", f"cat {p}.orig")))), 1)

    def test_only_the_exact_cat_line_is_a_read(self):
        """Operator ruling Q1 (a): one fixed line, never parsed as shell."""
        p = str(self.script)
        for ran in (f"sed -n 1,80p {p}", f"grep -n x {p}", f"cd /y && cat {p}", f"LC_ALL=C cat {p}",
                    f"grep -c {p} /tmp/notes.md", f"printf '%s\\n' '&&' cat {p}", f"cat {p} /tmp/x",
                    f"cat  {p}"):
            with self.subTest(ran=ran):
                self.assertEqual(len(self.sweep_problems(spec(case("TC1", [p])), sweep(("TC1", ran)))), 1)
        self.assertEqual(self.sweep_problems(spec(case("TC1", [p])), sweep(("TC1", f"cat {p}"))), [])

    def test_a_hash_in_the_path_is_read_whole(self):
        odd = self.root / "h1" / "check#2.py"
        odd.write_text("x\n")
        self.assertEqual(self.sweep_problems(spec(case("TC1", [str(odd)])), sweep(("TC1", f"cat {odd}"))), [])

    def test_an_inline_or_split_mention_is_not_a_read(self):
        p = str(self.script)
        for line in (f"1. TC1 — ready: the command is Ran: `cat {p}` here.\n",
                     f"1. TC1 — ready: x.\n   Ran:\n   `cat {p}`\n"):
            with self.subTest(line=line):
                body = "## Gate-Readiness Sweep — F1\n\n" + line
                self.assertEqual(len(self.sweep_problems(spec(case("TC1", [p])), body)), 1)

    def test_a_read_in_another_case_does_not_count(self):
        p = str(self.script)
        out = self.sweep_problems(spec(case("TC1", [p]), case("TC2", [])),
                                  sweep(("TC1", "true"), ("TC2", f"cat {p}")))
        self.assertEqual(len(out), 1)
        self.assertIn("TC1", out[0])

    def test_every_declared_helper_needs_its_own_read(self):
        p, j = str(self.script), str(self.js)
        out = self.sweep_problems(spec(case("TC1", [p, j])), sweep(("TC1", f"cat {p}")))
        self.assertEqual(len(out), 1)
        self.assertIn(j, out[0])

    def test_empty_helpers_needs_nothing(self):
        self.assertEqual(self.sweep_problems(spec(case("TC1", [])), sweep(("TC1", "true"))), [])

    def test_old_spec_without_helpers_needs_nothing(self):
        self.assertEqual(self.sweep_problems(spec(case("TC1", run=f"python3 {self.script}")),
                                             sweep(("TC1", "true"))), [])

    def test_a_carried_forward_case_with_its_cat_line_passes(self):
        p = str(self.script)
        body = ("## Gate-Readiness Sweep — F1\n\n1. TC1 — ready: carried forward, not re-run: "
                f"issuecomment-1234567\n   Ran: `cat {p}`\n")
        self.assertEqual(self.sweep_problems(spec(case("TC1", [p])), body), [])

    def test_carried_forward_case_is_refused(self):
        p = str(self.script)
        body = ("## Gate-Readiness Sweep — F1\n\n1. TC1 — ready: carried forward, not re-run: "
                "issuecomment-1234567\n")
        self.assertEqual(len(self.sweep_problems(spec(case("TC1", [p])), body)), 1)

    def test_no_block_yields_nothing(self):
        self.assertEqual(self.sweep_problems("## Lane 3 Test Spec\n\nno block\n", sweep(("TC1", "true"))), [])


class CallSiteTests(Base):
    def test_validator_fails_naming_the_case(self):
        p = str(self.script)
        with self.assertRaises(SystemExit) as caught:
            l1_post.validate_sweep_script_reads(sweep(("TC4", f"ls {p}")), spec(case("TC4", [p])))
        self.assertIn("TC4", str(caught.exception))
        self.assertIn("harmonic-forge#2007", str(caught.exception))

    def test_validator_passes_a_read(self):
        p = str(self.script)
        l1_post.validate_sweep_script_reads(sweep(("TC4", f"cat {p}")), spec(case("TC4", [p])))


if __name__ == "__main__":
    unittest.main()
