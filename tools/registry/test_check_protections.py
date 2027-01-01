"""The protection check (harmonic-forge#2205), on scratch repos with an `origin/main` and a branch."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_protections as C

CORE, OPERATOR = "pieces.core.toml", "pieces.operator.toml"
REF = f"{C.FORGE_REPO.partition('/')[2]}#12 comment 345"
APPROVAL = f'approval = "{REF}"\n'


def piece(name: str, level: str = "protection", extra: str = "") -> str:
    return f'[[piece]]\nname = "{name}"\nlevel = "{level}"\n{extra}'


def manifest(side: str, *rows: str) -> str:
    return f'schema = 1\nside = "{side}"\n' + "".join(rows)


def retired(name: str, extra: str = "") -> str:
    return f'[[retired]]\nname = "{name}"\ndate = 2027-01-01\n{extra}'


BASE = {CORE: manifest("core", piece("guard"), piece("other"), piece("plain", "standard")),
        OPERATOR: manifest("operator", piece("ours"))}


def core(*rows: str) -> dict[str, str]:
    """The base with `guard` replaced by `rows`."""
    return {**BASE, CORE: manifest("core", *rows, piece("other"), piece("plain", "standard"))}


def moved(extra: str = "") -> dict[str, str]:
    return {**core(), OPERATOR: manifest("operator", piece("ours"), piece("guard", extra=extra))}


#: change -> the manifests that make it, given what to add to the entry.
CHANGES = {
    "optional": lambda extra: core(piece("guard", "optional", extra)),
    "standard": lambda extra: core(piece("guard", "standard", extra)),
    "lane-only": lambda extra: core(piece("guard", extra='lane_only = "why"\n' + extra)),
    "operator-only": moved,
    "optional, lane-only": lambda extra: core(piece("guard", "optional", 'lane_only = "why"\n' + extra)),
    "retired": lambda extra: core(retired("guard", extra)),
}


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.git("init", "-q", "-b", "main")
        self.comment = None
        self.reads = []
        stub = mock.patch.object(C, "read_comment", lambda c: self.reads.append(c) or self.comment)
        stub.start()
        self.addCleanup(stub.stop)

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@t",
                        "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                       check=True, capture_output=True)

    def write(self, files: dict[str, str]) -> None:
        folder = self.root / C.FOLDER
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.iterdir():
            old.unlink()
        for name, text in files.items():
            (folder / name).write_text(text, encoding="utf-8")

    def commit(self, files: dict[str, str]) -> None:
        self.write(files)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "x")

    def branch(self, before: dict[str, str], after: dict[str, str]) -> None:
        """`before` on origin/main, then two commits: `after`, and one that changes nothing."""
        self.commit(before)
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.commit(after)
        self.commit(after)

    def run_check(self, before: dict[str, str], after: dict[str, str], *args: str) -> tuple[int, str]:
        self.branch(before, after)
        return self.main(*args)

    def main(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = C.main(list(args), self.root)
        return code, out.getvalue()

    def approve(self, change: str, name: str = "guard", **fields) -> None:
        account = C.manifest_scope.home_project(C.FORGE_REPO).account
        self.comment = {"issue_url": f"https://api.github.com/repos/{C.FORGE_REPO}/issues/12",
                        "user": {"login": account}, "created_at": "2027-01-01T00:00:00Z",
                        "updated_at": "2027-01-01T00:00:00Z",
                        "body": f"## Protection approval — {name}: {change}\n\nThe words.", **fields}


class WhatIsWeaker(Case):
    def test_each_change_with_no_reference_is_refused(self):
        for change, make in CHANGES.items():
            with self.subTest(change=change):
                code, said = self.run_check(BASE, make(""))
                self.assertEqual(code, 1)
                self.assertIn(f"guard: {change}: no new `approval` reference", said)
                self.assertIn(f"## Protection approval — guard: {change}\n", said)
        self.assertEqual(self.reads, [])

    def test_each_change_passes_with_its_own_approval(self):
        for change, make in CHANGES.items():
            with self.subTest(change=change):
                self.approve(change)
                code, said = self.run_check(BASE, make(APPROVAL))
                self.assertEqual((code, self.reads.pop()), (0, "345"), said)

    def test_a_deleted_protection_is_refused(self):
        code, said = self.run_check(BASE, core())
        self.assertEqual(code, 1)
        self.assertIn("guard: removed: move its entry to [[retired]]", said)

    def test_each_weakened_piece_needs_its_own_approval(self):
        for approved, bare in (("guard", "ours"), ("ours", "guard")):
            with self.subTest(approved=approved):
                self.approve("optional", name=approved)
                row = {name: piece(name, "optional", APPROVAL if name == approved else "") for name in (approved, bare)}
                code, said = self.run_check(BASE, {**core(row["guard"]), OPERATOR: manifest("operator", row["ours"])})
                self.assertEqual(code, 1)
                self.assertIn(f"{bare}: optional: no new `approval` reference", said)
                self.assertNotIn(f"{approved}: optional:", said)

    def test_a_protection_main_gained_after_the_branch_was_cut(self):
        self.commit(BASE)
        self.git("branch", "work")
        self.commit(core(piece("guard"), piece("new")))
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("checkout", "-q", "work")
        self.commit(BASE)
        self.assertEqual(self.main(), (0, "check_protections: no protection weakened\n"))

    def test_what_is_not_weaker_passes_and_reads_nothing(self):
        for label, after in {
            "unchanged": BASE,
            "a new protection": core(piece("guard"), piece("new")),
            "raised": {**BASE, CORE: BASE[CORE].replace('"standard"', '"protection"')},
            "a standard piece lowered": {**BASE, CORE: BASE[CORE].replace('"standard"', '"optional"')},
            "operator to core": {CORE: BASE[CORE] + piece("ours"), OPERATOR: manifest("operator")},
        }.items():
            with self.subTest(label):
                self.assertEqual(self.run_check(BASE, after), (0, "check_protections: no protection weakened\n"))
        self.assertEqual(self.reads, [])

    def test_a_mark_the_base_already_had_is_not_a_change(self):
        marked = core(piece("guard", extra='lane_only = "why"\n'))
        self.assertEqual(self.run_check(marked, marked)[0], 0)

    def test_a_third_manifest_is_read_on_both_sides(self):
        both = {**BASE, "pieces.sample.toml": manifest("module:sample", piece("third"))}
        self.assertEqual(self.run_check(both, both)[0], 0)
        code, said = self.run_check(both, {**both, "pieces.sample.toml": manifest(
            "module:sample", piece("third", "optional"))})
        self.assertEqual(code, 1)
        self.assertIn("third: optional:", said)


class WhatApproves(Case):
    def refused(self, want: str, change: str = "optional") -> None:
        code, said = self.run_check(BASE, CHANGES[change](APPROVAL))
        self.assertEqual(code, 1)
        self.assertIn(want, said)

    def test_a_comment_that_cannot_be_read(self):
        self.refused("cannot be read")

    def test_an_edited_comment(self):
        self.approve("optional", updated_at="2027-01-01T00:00:01Z")
        self.refused("not an unedited comment by the repo's own account")

    def test_another_account(self):
        self.approve("optional", user={"login": "someone"})
        self.refused("not an unedited comment by the repo's own account")

    def test_another_issue(self):
        self.approve("optional", issue_url=f"https://api.github.com/repos/{C.FORGE_REPO}/issues/112")
        self.refused("is not on that issue")

    def test_another_piece(self):
        self.approve("optional", name="other")
        self.refused("does not start with the line for this change")

    def test_another_change(self):
        for approved, made in (("retired", "optional"), ("optional, lane-only", "optional"),
                               ("optional", "optional, lane-only")):
            with self.subTest(approved=approved, made=made):
                self.approve(approved)
                self.refused("does not start with the line for this change", made)

    def test_a_reference_the_base_already_had(self):
        self.approve("optional")
        code, said = self.run_check(core(piece("guard", extra=APPROVAL)), CHANGES["optional"](APPROVAL))
        self.assertEqual((code, self.reads), (1, []))
        self.assertIn("no new `approval` reference", said)

    def test_a_new_reference_in_place_of_an_old_one(self):
        self.approve("optional")
        old = core(piece("guard", extra=APPROVAL.replace("345", "344")))
        code, said = self.run_check(old, CHANGES["optional"](APPROVAL))
        self.assertEqual((code, self.reads), (0, ["345"]), said)

    def test_a_comment_with_windows_line_ends(self):
        self.approve("optional", body="## Protection approval — guard: optional\r\n\r\nThe words.")
        self.assertEqual(self.run_check(BASE, CHANGES["optional"](APPROVAL))[0], 0)

    def test_a_reference_of_another_form_or_repo(self):
        for text, want in (("approval = 3\n", "is not `<repo>#<issue> comment <id>`"),
                           ('approval = "yes"\n', "is not `<repo>#<issue> comment <id>`"),
                           ('approval = "elsewhere#12 comment 345"\n', f"is not in {C.FORGE_REPO}")):
            for args in ((), ("--offline",)):
                with self.subTest(text=text, args=args):
                    code, said = self.run_check(BASE, CHANGES["optional"](text), *args)
                    self.assertEqual((code, self.reads), (1, []))
                    self.assertIn(want, said)


class Offline(Case):
    def test_no_reference_is_still_refused(self):
        self.assertEqual(self.run_check(BASE, CHANGES["optional"](""), "--offline")[0], 1)

    def test_a_new_reference_passes_unread_and_says_so(self):
        code, said = self.run_check(BASE, CHANGES["optional"](APPROVAL), "--offline")
        self.assertEqual((code, self.reads), (0, []))
        self.assertIn("the approval comment was not read here", said)


class WhatCannotBeRead(Case):
    def test_no_origin_main(self):
        self.branch(BASE, CHANGES["optional"](""))
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        code, said = self.main()
        self.assertEqual(code, 1)
        self.assertIn("the base could not be read: git rev-parse failed", said)

    def test_no_parent_commit(self):
        self.commit(BASE)
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        code, said = self.main()
        self.assertEqual(code, 1)
        self.assertIn("the base could not be read: HEAD has no parent", said)

    def test_a_base_with_no_manifest_or_a_broken_one(self):
        for before, want in (({"x.toml": ""}, "holds no piece manifest"), ({CORE: "schema ="}, "is not TOML")):
            with self.subTest(want):
                code, said = self.run_check(before, BASE)
                self.assertEqual(code, 1)
                self.assertIn("the base could not be read", said)
                self.assertIn(want, said)

    def test_a_manifest_that_is_broken_or_gone_now(self):
        gone = {OPERATOR: BASE[OPERATOR]}
        for after, want in (({**BASE, CORE: "schema ="}, "cannot be read"), (gone, "is missing")):
            with self.subTest(want):
                code, said = self.run_check(BASE, after)
                self.assertEqual(code, 1)
                self.assertIn(f"{C.FOLDER}/{CORE} {want}", said)


class AsAProcess(Case):
    """A copy of the script in the scratch repo, with a `gh` that answers from a file."""

    def run_script(self, *args: str) -> tuple[int, str]:
        for name in ("rules", "gh", "onboard", "hooks"):
            (self.root / "tools" / name).symlink_to(C.FORGE_ROOT / "tools" / name)
        script = self.root / C.FOLDER / "check_protections.py"
        shutil.copyfile(C.__file__, script)
        gh = self.root / "bin" / "gh"
        gh.parent.mkdir()
        gh.write_text(f'#!/bin/sh\necho "$@" >> {self.root}/asked\ncat {self.root}/answer\n', encoding="utf-8")
        gh.chmod(0o755)
        done = subprocess.run([sys.executable, "-B", str(script), *args], capture_output=True, text=True,
                              env={**os.environ, "PATH": f"{gh.parent}:{os.environ['PATH']}"})
        return done.returncode, done.stdout + done.stderr

    def test_a_refusal_is_a_failed_process(self):
        self.branch(BASE, CHANGES["optional"](""))
        code, said = self.run_script("--offline")
        self.assertEqual(code, 1, said)
        self.assertIn("guard: optional: no new `approval` reference", said)

    def test_the_named_comment_is_read_from_github(self):
        self.approve("optional")
        self.branch(BASE, CHANGES["optional"](APPROVAL))
        (self.root / "answer").write_text(json.dumps(self.comment), encoding="utf-8")
        code, said = self.run_script()
        self.assertEqual(code, 0, said)
        self.assertEqual((self.root / "asked").read_text(encoding="utf-8"),
                         f"api repos/{C.FORGE_REPO}/issues/comments/345\n")

    def test_a_failed_read_is_refused(self):
        self.branch(BASE, CHANGES["optional"](APPROVAL))
        code, said = self.run_script()  # no answer file, so `gh` fails
        self.assertEqual(code, 1, said)
        self.assertIn(f"`{REF}` cannot be read", said)


class Wiring(unittest.TestCase):
    def test_ci_reads_no_comment_and_the_local_checks_do(self):
        tasks = tomllib.loads((C.FORGE_ROOT / "mise.toml").read_text(encoding="utf-8"))["tasks"]
        call = "python3 tools/registry/check_protections.py"
        for task, offline in (("precheck", True), ("ci-check", True), ("check", False), ("local-check", False)):
            lines = [line.partition("  #")[0] for line in tasks[task]["run"].splitlines() if call in line]
            with self.subTest(task):
                self.assertEqual(len(lines), 0 if task == "ci-check" else 1)
                if task in ("check", "local-check"):
                    self.assertLess(tasks[task]["run"].index(lines[0]),
                                    tasks[task]["run"].index("check_receipt.py record"))
                for line in lines:
                    self.assertEqual(f"{call} --offline" in line, offline)
                    run = subprocess.run(["bash", "-c", f"set -e\npython3() {{ return 1; }}\n{line}\necho went on"],
                                         cwd=C.FORGE_ROOT, capture_output=True, text=True)
                    self.assertEqual((run.returncode, run.stdout), (1, ""), line)


if __name__ == "__main__":
    unittest.main()
