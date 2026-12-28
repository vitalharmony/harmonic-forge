"""Tests for the effect registry (harmonic-forge#1290), one class per decision."""
from __future__ import annotations

import json
import re
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from typing import ClassVar

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[0] / "gh"))
sys.path.insert(0, str(HERE.parents[0] / "precheck"))

import _preflight  # noqa: E402
import effects  # noqa: E402
import replay_harness  # noqa: E402

REGISTRY = effects.load()


def classify(command: str):
    import shlex
    return effects.classify_outside(shlex.split(command), REGISTRY)


class Fixture:
    """A throwaway forge root: files, plus a registry file naming them."""

    def __init__(self, files: dict[str, str], registry: str):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        for rel, text in files.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.base = self.root / "effects.toml"
        self.base.write_text(textwrap.dedent(registry), encoding="utf-8")

    def load(self, repo_root=None):
        return effects.load(repo_root, base=self.base, forge_root=self.root)

    def close(self):
        self._tmp.cleanup()


SCRIPT = "#!/usr/bin/env python3\nprint('x')\nif __name__ == \"__main__\":\n    pass\n"
#: harmonic-forge#1771: line 2 holds a backstop call, line 1 holds none.
#: harmonic-forge#1847: the backstop names the file; validate scans it.
BACKSTOP_SCRIPT = "#!/usr/bin/env python3\n_preflight.require('tools/gh/t.py', [])\nif __name__ == \"__main__\":\n    pass\n"


def fixture(registry: str, files: dict[str, str] | None = None) -> Fixture:
    return Fixture(files if files is not None else {"tools/gh/t.py": SCRIPT}, registry)


def tool(modes: str, path: str = "tools/gh/t.py", extra: str = "") -> str:
    return f'[[tool]]\npath = "{path}"\n{extra}\n' + textwrap.dedent(modes)


class TestDeclaration(unittest.TestCase):
    """Decision 4: every non-test script is a tool, a library or data."""

    def test_forge_scripts_are_all_declared(self):
        self.assertEqual(effects.declaration_problems(REGISTRY), [])

    def test_undeclared_script_fails(self):
        fx = fixture(tool('[[tool.mode]]\nname = "m"\nmatch = []\nclass = "read"\ncite = ["tools/gh/t.py:1"]\n'),
                     {"tools/gh/t.py": SCRIPT, "tools/lane/new_tool.py": SCRIPT,
                      "tools/gh/test_t.py": "", "tools/gh/README.md": ""})
        self.addCleanup(fx.close)
        problems = effects.declaration_problems(fx.load(), fx.root)
        self.assertEqual(problems, ["undeclared script: tools/lane/new_tool.py"])

    def test_main_block_declared_as_library_fails(self):
        fx = fixture('[[library]]\npath = "tools/gh/t.py"\n')
        self.addCleanup(fx.close)
        problems = effects.declaration_problems(fx.load(), fx.root)
        self.assertEqual(len(problems), 1)
        self.assertIn("__main__ block", problems[0])

    def test_extensionless_declared_as_library_fails(self):
        fx = fixture('[[library]]\npath = "tools/lane/runme"\n', {"tools/lane/runme": "#!/bin/sh\n"})
        self.addCleanup(fx.close)
        problems = effects.declaration_problems(fx.load(), fx.root)
        self.assertEqual(len(problems), 1)
        self.assertIn("extensionless", problems[0])

    def test_sh_library_names_its_source_site(self):
        files = {"tools/lane/_lib.sh": "f() { :; }\n"}
        fx = fixture('[[library]]\npath = "tools/lane/_lib.sh"\n', files)
        self.addCleanup(fx.close)
        with self.assertRaisesRegex(effects.RegistryError, "sourced_by"):
            fx.load()
        ok = fixture('[[library]]\npath = "tools/lane/_lib.sh"\nsourced_by = "tools/lane/_lib.sh:1"\n', files)
        self.addCleanup(ok.close)
        self.assertEqual(effects.declaration_problems(ok.load(), ok.root), [])


class TestGhReadShape(unittest.TestCase):
    """Decision 4: a gh call is a read only on `_gh_permitted`'s allowlist."""

    def test_field_without_method_is_external_publish(self):
        verdict = classify("gh api -f x=y repos/o/r/issues")
        self.assertEqual((verdict.family, verdict.klass), ("gh", "external-publish"))

    def test_input_is_external_publish(self):
        verdict = classify("gh api --input f repos/o/r/issues")
        self.assertEqual((verdict.family, verdict.klass), ("gh", "external-publish"))

    def test_plain_api_read_is_read(self):
        verdict = classify("gh api repos/o/r/issues")
        self.assertEqual((verdict.family, verdict.klass, verdict.read), ("gh", "read", True))

    def test_verdict_equals_the_hooks_allowlist(self):
        cases = [["api", "repos/o/r"], ["api", "-X", "POST", "repos/o/r"], ["api", "-XPOST", "x"],
                 ["issue", "view", "1"], ["issue", "edit", "1"], ["pr", "create"], ["pr", "list"],
                 ["search", "issues", "x"], ["workflow", "run", "ci"], ["release", "create", "v1"],
                 ["api", "graphql", "-f", "query=mutation { x }"], ["api", "graphql", "-f", "query=query { x }"],
                 ["-R", "o/r", "issue", "view", "1"], []]
        for args in cases:
            with self.subTest(args=args):
                verdict = classify(" ".join(["gh", *[f"'{a}'" for a in args]]))
                self.assertEqual(verdict.read, effects.gh_hook._gh_permitted(args))


class TestFamilyMatching(unittest.TestCase):
    """Decision 4: the family is never read from a token's position."""

    def assertFamily(self, command, family, klass=None):
        verdict = classify(command)
        self.assertIsNotNone(verdict, command)
        self.assertEqual(verdict.family, family, command)
        if klass:
            self.assertEqual(verdict.klass, klass, command)
        return verdict

    def test_git_push_spellings(self):
        for command in ("git push", "git -C x push", "git -c k=v push", "env A=1 git push",
                        "A=1 git push origin main", "/usr/bin/git push"):
            self.assertFamily(command, "git push", "external-publish")

    def test_gh_pr_merge_spellings(self):
        for command in ("gh pr merge 5", "gh -R o/r pr merge 5", "gha vh pr merge 5",
                        "gh-as vh gh pr merge 5", "gh api -X PUT repos/o/r/pulls/5/merge"):
            verdict = self.assertFamily(command, "gh pr merge", "irreversible")
            self.assertIn("batch_gate.py", verdict.guard)
            self.assertEqual(verdict.guard_kind, "hook")

    def test_gh_issue_close_is_guarded(self):
        for command in ("gh issue close 5", "gh --repo o/r issue close 5"):
            verdict = self.assertFamily(command, "gh issue close", "external-publish")
            self.assertIn("batch_gate.py", verdict.guard)

    def test_an_undecided_call_is_not_claimed_as_a_merge_or_close(self):
        """harmonic-forge#1497: the recognizer claims a merge or close only with a number."""
        for command in ("gh -R o/r pr " + "list", "gh triage-done 12"):
            verdict = classify(command)
            self.assertNotIn(getattr(verdict, "family", None), ("gh pr merge", "gh issue close"), command)
        self.assertFamily("gh pr -R o/r merge 5", "gh pr merge", "irreversible")

    def test_shell_escape(self):
        self.assertFamily("bash -c 'git push'", "git push", "external-publish")
        self.assertFamily("sh -c 'cd x && gh -R o/r pr merge 5'", "gh pr merge", "irreversible")
        self.assertFamily("xargs git push", "git push", "external-publish")
        # Fail-closed: a gh name inside a shell escape takes gh's highest family.
        self.assertFamily("bash -c 'gh issue view 1'", "gh pr merge", "irreversible")
        self.assertFamily("eval 'curl -s https://x'", "curl, wget", "external-publish")

    def test_an_unknown_leading_program_is_not_a_bypass(self):
        # preclose pass 1 (F1290): exec wrappers the strip list does not name.
        for command in ("timeout 60 gh pr merge 5", "command gh pr merge 5", "env -u X gh pr merge 5"):
            self.assertFamily(command, "gh pr merge", "irreversible")
        for command in ("nice git push", "nohup git push origin main"):
            self.assertFamily(command, "git push", "external-publish")

    def test_pass_two_wrapper_survivors(self):
        # preclose pass 2 (F1290): every later family or shell-escape token is
        # a candidate, the highest wins; no position is trusted.
        self.assertFamily("timeout 60 sh -c 'git push'", "git push", "external-publish")
        self.assertFamily("timeout 60 sh -c 'gh pr merge 123'", "gh pr merge", "irreversible")
        self.assertFamily("env -u docker gh pr merge 123", "gh pr merge", "irreversible")
        self.assertFamily("timeout 60 gh pr merge 5", "gh pr merge", "irreversible")
        self.assertFamily("nice git push", "git push", "external-publish")

    def test_gha_behind_a_wrapper_or_in_a_shell_escape_is_gh(self):
        # preclose post-verdict check (F1290): the gha alias was never normalized
        # in the later-token scan or the shell-escape name scan.
        for command in ("timeout 60 gha vitalharmony pr merge 123",
                        "sh -c 'cd .; gha vh pr merge 123'",
                        "timeout 60 sh -c 'cd .; gha vh pr merge 123'"):
            self.assertFamily(command, "gh pr merge", "irreversible")

    def test_ungated(self):
        for command in ("git status", "ls", "git log --oneline", "python3 x.py"):
            self.assertIsNone(classify(command), command)


class TestCurlWget(unittest.TestCase):
    """Decision 4: curl and wget read only on the flag allowlist."""

    def test_reads(self):
        for command in ("curl https://x", "curl -sSfL https://x", "curl -o out --max-time=5 https://x",
                        "wget -q https://x", "wget -nv -O f https://x"):
            self.assertEqual(classify(command).klass, "read", command)

    def test_writes(self):
        for command in ("curl -d x https://x", "curl -sXPOST https://x", "curl --json x https://x",
                        "curl --frobnicate https://x", "wget --post-data=x https://x",
                        "curl -H 'A: b' https://x", "curl https://x https://y", "curl"):
            verdict = classify(command)
            self.assertEqual((verdict.family, verdict.klass), ("curl, wget", "external-publish"), command)


class TestPodman(unittest.TestCase):
    def test_read_and_write(self):
        self.assertEqual(classify("podman ps").klass, "read")
        self.assertEqual(classify("docker inspect x").klass, "read")
        for command in ("podman --root ps rm x", "podman rm x", "docker run x", "podman"):
            verdict = classify(command)
            self.assertEqual((verdict.family, verdict.klass), ("podman, docker", "shared-state"), command)


class TestUnmatchedCall(unittest.TestCase):
    """Decision 3: a call no mode matches takes the tool's highest-class mode."""

    MODES = """
    [[tool.mode]]
    name = "low"
    match = ["low"]
    class = "local-write"
    cite = ["tools/gh/t.py:1"]
    [[tool.mode]]
    name = "high"
    match = ["high"]
    class = "{high}"
    gap = "g"
    cite = ["tools/gh/t.py:1"]
    provenance = "no-body"
    [[tool.mode]]
    name = "mid"
    match = ["mid"]
    class = "shared-state"
    gap = "g"
    cite = ["tools/gh/t.py:1"]
    """

    def test_plain_tool(self):
        fx = fixture(tool(self.MODES.replace("{high}", "external-publish")))
        self.addCleanup(fx.close)
        self.assertEqual(effects.resolve_mode(fx.load(), "tools/gh/t.py", ["other"])["name"], "high")
        # A non-exact lower mode documents only: its token never selects it.
        self.assertEqual(effects.resolve_mode(fx.load(), "tools/gh/t.py", ["low"])["name"], "high")

    def test_an_exact_lower_form_still_resolves_low(self):
        fx = fixture(tool(self.MODES.replace("{high}", "external-publish")
                          .replace('match = ["low"]', 'match = ["low"]\n    exact = true')))
        self.addCleanup(fx.close)
        self.assertEqual(effects.resolve_mode(fx.load(), "tools/gh/t.py", ["low"])["name"], "low")
        self.assertEqual(effects.resolve_mode(fx.load(), "tools/gh/t.py", ["low", "x"])["name"], "high")
        self.assertEqual(effects.resolve_mode(REGISTRY, "tools/lane/lanes-claude", ["--dry-run"])["class"], "read")

    def test_wrapper(self):
        fx = fixture(tool(self.MODES.replace("{high}", "irreversible"), extra="wrapper = true"))
        self.addCleanup(fx.close)
        self.assertEqual(effects.resolve_mode(fx.load(), "tools/gh/t.py", ["--", "gh", "x"])["name"], "high")

    def test_exact_match_is_exact(self):
        mode = effects.resolve_mode(REGISTRY, "tools/gh/gh_shim", ["auth", "token"])
        self.assertEqual(mode["class"], "read")
        mode = effects.resolve_mode(REGISTRY, "tools/gh/gh_shim", ["auth", "token", "--extra"])
        self.assertEqual(mode["class"], "shared-state")

    def test_an_argument_value_never_lowers_the_class(self):
        # preclose pass 1 (F1290): a lower-class mode's token as a flag value.
        fx = fixture(tool(self.MODES.replace("{high}", "external-publish")))
        self.addCleanup(fx.close)
        self.assertEqual(effects.resolve_mode(fx.load(), "tools/gh/t.py", ["high", "--status", "low"])["name"], "high")
        mode = effects.resolve_mode(REGISTRY, "tools/gh/l2_post.py",
                                    ["post", "--kind", "completion", "--status", "snapshot"])
        self.assertEqual(mode["class"], "external-publish")
        mode = effects.resolve_mode(REGISTRY, "tools/lane/lanes-claude", ["--dry-run", "--stop-lanes"])
        self.assertEqual(mode["class"], "shared-state")

    def test_pass_two_survivors_resolve_at_or_above_their_class(self):
        # preclose pass 2 (F1290): argv is never parsed below the ceiling.
        mode = effects.resolve_mode(REGISTRY, "tools/gh/l2_post.py", ["post", "--status", "snapshot"])
        self.assertEqual(mode["class"], "external-publish")
        self.assertEqual(effects.resolve_mode(REGISTRY, "tools/gh/repo_hygiene.py", ["--prune"])["class"],
                         "irreversible")
        for argv in (["--dry-run", "--stop-lanes"], ["--session", "--dry-run"]):
            mode = effects.resolve_mode(REGISTRY, "tools/lane/lanes-claude", argv)
            self.assertEqual(mode["class"], "shared-state", argv)
        # Not an exact form, so the ceiling: the safe direction.
        mode = effects.resolve_mode(REGISTRY, "tools/gh/repo_hygiene.py", ["--prune-worktrees", "--dry-run"])
        self.assertEqual(mode["class"], "irreversible")

    def test_alias_resolves_to_its_target(self):
        mode = effects.resolve_mode(REGISTRY, "tools/lane/lane1-rebase", ["repo", "1", "b"])
        self.assertEqual(mode["name"], "run")


class TestSchema(unittest.TestCase):
    """Decision 6 and receipt binding: the loader refuses, never defaults."""

    def refuses(self, modes: str, pattern: str):
        fx = fixture(tool(modes), {"tools/gh/t.py": BACKSTOP_SCRIPT})
        self.addCleanup(fx.close)
        with self.assertRaisesRegex(effects.RegistryError, pattern):
            fx.load()

    BASE_MODE = '[[tool.mode]]\nname = "m"\nmatch = []\ncite = ["tools/gh/t.py:1"]\n'

    def test_gated_mode_needs_precheck_guard_or_gap(self):
        self.refuses(self.BASE_MODE + 'class = "shared-state"\n', "exactly one of")

    def test_gap_and_guard_together_refuse(self):
        self.refuses(self.BASE_MODE + 'class = "shared-state"\ngap = "g"\nguard_kind = "hook"\nguard = "h"\n',
                     "exactly one of")

    def test_unknown_class_refuses(self):
        self.refuses(self.BASE_MODE + 'class = "mostly-read"\n', "unknown class")

    def test_unknown_guard_kind_refuses(self):
        self.refuses(self.BASE_MODE + 'class = "shared-state"\nguard_kind = "vibes"\nguard = "h"\n',
                     "unknown guard_kind")

    def test_catch_all_mode_must_be_last(self):
        self.refuses(self.BASE_MODE + 'class = "read"\n' + self.BASE_MODE.replace('"m"', '"n"').replace(
            "[]", '["x"]') + 'class = "read"\n', "must be last")

    def test_citation_past_end_loads_but_validate_refuses(self):
        # harmonic-forge#1827: load() reads no cited file; validate exits 2.
        fx = fixture(tool(self.BASE_MODE.replace(":1", ":99") + 'class = "read"\n'))
        self.addCleanup(fx.close)
        fx.load()
        status, err = self.run_validate(fx)
        self.assertEqual(status, 2, err)
        self.assertIn("past the end", err)

    def test_a_publish_mode_without_provenance_refuses(self):
        """harmonic-forge#1293 kill check 15: DJC 5's declaration is required."""
        self.refuses(self.BASE_MODE + 'class = "external-publish"\ngap = "g"\n', "needs provenance")
        self.refuses(self.BASE_MODE + 'class = "irreversible"\ngap = "g"\n', "needs provenance")

    def test_provenance_values_are_validated(self):
        mode = self.BASE_MODE + 'class = "external-publish"\ngap = "g"\n'
        self.refuses(mode + 'provenance = "posted"\n', "is not one of")
        self.refuses(mode + 'provenance = {body = []}\n', "non-empty list")
        self.refuses(mode + 'provenance = {body = ["file"]}\n', "option flags")
        self.refuses(mode + 'provenance = {file = ["--file"]}\n', "unknown key")
        self.refuses(self.BASE_MODE + 'class = "shared-state"\ngap = "g"\nprovenance = "minted"\n',
                     "belongs to an external-publish")
        for value in ('"minted"', '"no-body"', '"operator-chat"', '{body = ["--file", "-b"]}'):
            fx = fixture(tool(mode + f"provenance = {value}\n"))
            self.addCleanup(fx.close)
            self.assertIn("provenance", fx.load()["tools"][0]["modes"][0])

    def test_every_forge_publish_mode_declares_provenance(self):
        rank = effects.RANK["external-publish"]
        entries = [m for t in REGISTRY["tools"] for m in t["modes"] if effects.RANK[m["class"]] >= rank]
        entries += [o for o in REGISTRY["outside"] if effects.RANK[o["class"]] >= rank]
        self.assertTrue(entries)
        for entry in entries:
            self.assertIn("provenance", entry)
        self.assertEqual(effects.provenance_covered_tools(REGISTRY),
                         ["gh-api", "gh-issue-close", "gh-issue-list", "gh-new-issue", "gh-pr-create",
                          "gh-workflow-run", "l1_post", "l2_post", "post-comment", "post-lane-discussion"])

    PRECHECK = ('[[tool.mode]]\nname = "check"\nmatch = ["--check"]\nclass = "local-write"\n'
                'cite = ["tools/gh/t.py:1"]\n' + BASE_MODE + 'class = "shared-state"\nprecheck = "check"\n')

    def test_precheck_without_binds_refuses(self):
        self.refuses(self.PRECHECK, "needs binds")

    def test_unknown_binds_token_refuses(self):
        self.refuses(self.PRECHECK + 'binds = ["vibes"]\nbinds_cite = "tools/gh/t.py:1"\n', "binds must be")

    def test_binds_without_cite_refuses(self):
        self.refuses(self.PRECHECK + 'binds = ["head_sha"]\n', "binds_cite")

    #: harmonic-forge#1291: every precheck mode carries the gate's fields.
    GATE = ('precheck_form = {add = ["--check"]}\nbind_args = {}\nprefix = true\n'
            'receipt_writer = true\nbackstop = "tools/gh/t.py"\n')

    def test_empty_binds_is_the_ceiling(self):
        fx = fixture(tool(self.PRECHECK + "binds = []\n" + self.GATE), {"tools/gh/t.py": BACKSTOP_SCRIPT})
        self.addCleanup(fx.close)
        self.assertEqual(fx.load()["tools"][0]["modes"][1]["binds"], [])

    def test_precheck_must_name_another_mode(self):
        self.refuses(self.BASE_MODE + 'class = "shared-state"\nprecheck = "nope"\nbinds = []\n' + self.GATE,
                     "names no other mode")

    def test_validates_shell_or_provenance_refuses(self):
        self.refuses(self.PRECHECK + 'binds = []\n' + self.GATE
                     + 'validates = [{class = "provenance", cite = "tools/gh/t.py:1"}]\n',
                     "never claimed")

    def test_precheck_mode_needs_precheck_form(self):
        self.refuses(self.PRECHECK + "binds = []\n", "needs precheck_form")

    def test_precheck_form_needs_a_token(self):
        self.refuses(self.PRECHECK + "binds = []\n" + self.GATE.replace('add = ["--check"]', "add = []"),
                     "strip or an add token")

    def test_precheck_form_exclude_must_be_option_tokens(self):
        """harmonic-forge#1880."""
        bad = self.GATE.replace('add = ["--check"]', 'add = ["--check"], exclude = ["force"]')
        self.refuses(self.PRECHECK + "binds = []\n" + bad, "precheck_form.exclude")

    def test_bind_args_must_cover_every_bind(self):
        self.refuses(self.PRECHECK + 'binds = ["head_sha", "args"]\nbinds_cite = "tools/gh/t.py:1"\n'
                     + self.GATE, r"names no input for \['head_sha'\]")

    def test_bind_args_refuses_an_unknown_bind(self):
        self.refuses(self.PRECHECK + "binds = []\n" + self.GATE.replace("bind_args = {}", 'bind_args = {vibes = "--x"}'),
                     "unknown key")

    def test_gate_fields_belong_to_a_precheck_mode(self):
        self.refuses(self.BASE_MODE + 'class = "read"\nreceipt_writer = true\n', "belong to a precheck mode")

    def test_backstop_belongs_to_a_precheck_mode(self):
        # harmonic-forge#1291 sticky-wicket PATCH: a mode never declares it has no
        # backstop. harmonic-forge#1771: a precheck mode names it; no other mode carries one.
        self.refuses(self.BASE_MODE + 'class = "read"\nbackstop = "tools/gh/t.py"\n',
                     "belong to a precheck mode")

    def test_precheck_mode_without_backstop_refuses(self):
        # harmonic-forge#1771 AC2: the live registry, less one mode's backstop line.
        mode = next(m for t, m in effects.precheck_modes(REGISTRY) if t["path"] == "tools/gh/kill_check.py")
        line = f'  backstop = "{mode["backstop"]}"'
        lines = effects.BASE.read_text(encoding="utf-8").split("\n")
        kept = [x for x in lines if x != line]
        self.assertEqual(len(lines) - len(kept), 1)
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "effects.toml"
            copy.write_text("\n".join(kept), encoding="utf-8")
            with self.assertRaisesRegex(effects.RegistryError, r"tools/gh/kill_check.py \(run\).*needs backstop"):
                effects.load(base=copy, forge_root=effects.FORGE_ROOT)

    def validate(self, gate: str, files: dict[str, str] | None = None, remove: str = "") -> tuple[int, str]:
        """harmonic-forge#1771: `effects.py validate` over a fixture registry,
        load() included: (exit status, stderr). `remove` is a file deleted
        after load(), before the validate-path checks."""
        fx = fixture(tool(self.PRECHECK + "binds = []\n" + gate),
                     files if files is not None else {"tools/gh/t.py": BACKSTOP_SCRIPT})
        self.addCleanup(fx.close)
        return self.run_validate(fx, remove)

    def run_validate(self, fx: Fixture, remove: str = "") -> tuple[int, str]:
        """`effects.py validate` over any fixture: (exit status, stderr)."""
        import contextlib
        import io
        from unittest import mock
        real_load = effects.load

        def load(repo_root=None):
            registry = real_load(repo_root, base=fx.base, forge_root=fx.root)
            if remove:
                (fx.root / remove).unlink()
            return registry

        err = io.StringIO()
        with mock.patch.object(effects, "load", load), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            return effects.main(["validate"]), err.getvalue()

    #: harmonic-forge#1847: BACKSTOP_SCRIPT less its call line.
    NO_CALL = BACKSTOP_SCRIPT.replace("_preflight.require('tools/gh/t.py', [])\n", "")

    def test_backstop_file_with_no_call_refuses(self):
        # harmonic-forge#1771 AC3, harmonic-forge#1847 AC2 test (ii): `effects.py
        # validate` refuses a backstop file that holds no call.
        status, err = self.validate(self.GATE, {"tools/gh/t.py": self.NO_CALL})
        self.assertEqual(status, 2, err)
        self.assertIn("backstop tools/gh/t.py holds no", err)

    def test_backstop_call_moved_by_inserted_lines_validates(self):
        # harmonic-forge#1847 AC1 test (i): an edit above the call that only moves
        # its line does not refuse.
        shifted = BACKSTOP_SCRIPT.replace("#!/usr/bin/env python3\n",
                                          "#!/usr/bin/env python3\n\"\"\"A docstring\nreworded.\"\"\"\n\n")
        fx = fixture(tool(self.PRECHECK + "binds = []\n" + self.GATE), {"tools/gh/t.py": shifted})
        self.addCleanup(fx.close)
        self.assertNotEqual(shifted.splitlines()[1], BACKSTOP_SCRIPT.splitlines()[1])
        effects.backstop_problems(fx.load())  # accepted: no RegistryError

    def test_backstop_call_left_only_in_a_comment_refuses(self):
        # harmonic-forge#1847 AC2 test (v): a commented-out copy of a removed call
        # does not satisfy validate.
        commented = self.NO_CALL + "# _preflight.require('tools/gh/t.py', [])\n"
        status, err = self.validate(self.GATE, {"tools/gh/t.py": commented})
        self.assertEqual(status, 2, err)
        self.assertIn("holds no", err)

    def test_backstop_call_left_only_in_a_trailing_comment_refuses(self):
        # harmonic-forge#1847 preclose pass-1 survivor: a trailing `# …` copy of
        # a removed call does not satisfy validate either.
        trailing = self.NO_CALL + "refusal = None  # was _preflight.require('tools/gh/t.py', [])\n"
        status, err = self.validate(self.GATE, {"tools/gh/t.py": trailing})
        self.assertEqual(status, 2, err)
        self.assertIn("holds no", err)

    def test_old_path_line_backstop_refuses_with_the_new_form(self):
        # harmonic-forge#1847 test (iv): `path:line` is the old form; the message names the new one.
        for old in ("tools/gh/t.py:2", "tools/gh/t.py:1-2"):
            with self.subTest(old):
                self.refuses(self.PRECHECK + "binds = []\n" + self.GATE.replace("tools/gh/t.py", old),
                             r'write backstop = "tools/gh/t\.py", a path, not path:line')

    def test_stale_backstop_loads_but_validate_refuses(self):
        # harmonic-forge#1771 sticky-wicket PATCH: load(), which every runtime
        # reader shares, never reads tool source for a backstop.
        fx = fixture(tool(self.PRECHECK + "binds = []\n" + self.GATE), {"tools/gh/t.py": self.NO_CALL})
        self.addCleanup(fx.close)
        registry = fx.load()
        self.assertEqual(registry["tools"][0]["modes"][1]["backstop"], "tools/gh/t.py")
        with self.assertRaisesRegex(effects.RegistryError, "holds no"):
            effects.backstop_problems(registry)
        self.assertEqual(self.validate(self.GATE, {"tools/gh/t.py": self.NO_CALL})[0], 2)

    def test_load_reads_no_backstop_source(self):
        # harmonic-forge#1771 pass 2: load() never reads the backstop's file, and
        # a backstop file with no call loads but validate refuses it. The cite entries
        # point at c.py so the only possible read of t.py would be the backstop's.
        from unittest import mock
        modes = (self.PRECHECK + "binds = []\n" + self.GATE).replace(
            'cite = ["tools/gh/t.py:1"]', 'cite = ["tools/gh/c.py:1"]').replace(
            'binds_cite = "tools/gh/t.py:1"', 'binds_cite = "tools/gh/c.py:1"')
        fx = fixture(tool(modes), {"tools/gh/t.py": self.NO_CALL, "tools/gh/c.py": BACKSTOP_SCRIPT})
        self.addCleanup(fx.close)
        effects._line_count.cache_clear()
        opened: list[str] = []
        real = Path.open

        def open_(path, *args, **kwargs):
            opened.append(str(path))
            return real(path, *args, **kwargs)

        with mock.patch.object(Path, "open", open_):
            registry = fx.load()
        self.assertFalse([p for p in opened if p.endswith("tools/gh/t.py")], opened)
        with self.assertRaisesRegex(effects.RegistryError, "holds no"):
            effects.backstop_problems(registry)

    def test_live_backstops_all_hold_their_tool_call(self):
        # harmonic-forge#1771: the content check over the live registry's precheck modes
        # (harmonic-forge#1905 added post_comment; harmonic-forge#1751, gh_issue --handoff-file;
        # harmonic-forge#1880, preclose --complete).
        self.assertEqual(len(list(effects.precheck_modes(REGISTRY))), 11)
        effects.backstop_problems(REGISTRY)

    def test_backstop_problems_reads_each_cited_file_once(self):
        # harmonic-forge#1771 #5: range and content are checked against one read.
        # The cache is cleared (load() primed it) and Path.open is counted, which
        # read_text and any separate length read both go through.
        from unittest import mock
        reads: list[str] = []
        real = Path.open

        def open_(path, *args, **kwargs):
            reads.append(str(path))
            return real(path, *args, **kwargs)

        effects._line_count.cache_clear()
        with mock.patch.object(Path, "open", open_):
            effects.backstop_problems(REGISTRY)
        cited = sorted(str(Path(t["root"]) / m["backstop"].split(":", 1)[0])
                       for t, m in effects.precheck_modes(REGISTRY))
        self.assertEqual(sorted(reads), cited)

    def test_backstop_call_naming_another_tool_refuses(self):
        # harmonic-forge#1771 decision 31: the call must name this mode's tool.
        # harmonic-forge#1847 AC2 test (iii).
        other = BACKSTOP_SCRIPT.replace("'tools/gh/t.py'", "'tools/gh/u.py'")
        status, err = self.validate(self.GATE, {"tools/gh/t.py": other})
        self.assertEqual(status, 2)
        self.assertIn("consume call naming tools/gh/t.py", err)

    def test_backstop_argument_must_be_the_exact_tool_path(self):
        # harmonic-forge#1771 pass 2: the runtime matches the argument exactly, so
        # a computed, prefixed or commented spelling does not name the tool.
        for call in ("_preflight.require(str(FORGE / 'tools/gh/t.py'), [])",
                     "_preflight.require('./tools/gh/t.py', [])",
                     "_preflight.require('tools/gh/t.pyx', [])",
                     "_preflight.require('tools/gh/u.py', [])  # tools/gh/t.py",
                     "_preflight.require(str(ROOT / TOOL_PATH), [])"):
            with self.subTest(call):
                script = BACKSTOP_SCRIPT.replace("_preflight.require('tools/gh/t.py', [])", call)
                status, err = self.validate(self.GATE, {"tools/gh/t.py": script + 'TOOL_PATH = "tools/gh/t.py"\n'})
                self.assertEqual(status, 2, err)
                self.assertIn("consume call naming tools/gh/t.py", err)

    def test_backstop_tool_path_constant_binds_the_call(self):
        # harmonic-forge#1771 decision 31: TOOL_PATH binds only where the same
        # file defines it to this tool's path.
        call = "#!/usr/bin/env python3\n_preflight.require(TOOL_PATH, [])\n"
        fx = fixture(tool(self.PRECHECK + "binds = []\n" + self.GATE),
                     {"tools/gh/t.py": call + 'TOOL_PATH = "tools/gh/t.py"\n'})
        self.addCleanup(fx.close)
        effects.backstop_problems(fx.load())  # the known positive
        for define in ('TOOL_PATH = "tools/gh/u.py"\n', ""):
            status, err = self.validate(self.GATE, {"tools/gh/t.py": call + define})
            self.assertEqual(status, 2, define)
            self.assertIn("consume call naming tools/gh/t.py", err)

    def test_bad_backstops_refuse_with_exit_2(self):
        # harmonic-forge#1771 #4: each is a refusal (exit 2), never a traceback.
        # harmonic-forge#1847: a bare path is now the form (accepted at the end).
        cases = {"non-string": ('backstop = "tools/gh/t.py"', "backstop = false", "is not this mode's own tool file"),
                 "missing file": ('backstop = "tools/gh/t.py"', 'backstop = "tools/gh/t.py"', "names no file")}
        for name, (old, new, pattern) in cases.items():
            with self.subTest(name):
                remove = "tools/gh/t.py" if name == "missing file" else ""
                status, err = self.validate(self.GATE.replace(old, new), remove=remove)
                self.assertEqual(status, 2, err)
                self.assertIn(pattern, err)
        fx = fixture(tool(self.PRECHECK + "binds = []\n" + self.GATE), {"tools/gh/t.py": BACKSTOP_SCRIPT})
        self.addCleanup(fx.close)
        effects.backstop_problems(fx.load())  # the bare path is the form now

    def test_backstop_in_another_tool_file_refuses(self):
        # harmonic-forge#1771 amendment: both files hold the call, so only the
        # same-file check can refuse a mode on t.py citing u.py.
        fx = fixture(tool(self.PRECHECK + "binds = []\n" + self.GATE.replace("t.py", "u.py")),
                     {"tools/gh/t.py": BACKSTOP_SCRIPT, "tools/gh/u.py": BACKSTOP_SCRIPT})
        self.addCleanup(fx.close)
        with self.assertRaisesRegex(effects.RegistryError,
                                    r"backstop 'tools/gh/u\.py' is not this mode's own tool file"):
            fx.load()

    #: harmonic-forge#1827: one citation of each kind load() used to read.
    CITES: ClassVar[dict[str, str]] = {"cite": "tools/gh/t.py:1", "binds_cite": "tools/gh/t.py:1-2",
             "validates": "tools/gh/t.py:3", "sourced_by": "tools/lane/_lib.sh:1"}
    STALE: ClassVar[dict[str, str]] = {"cite": "tools/gh/t.py:99", "binds_cite": "tools/gh/gone.py:1",
             "validates": "tools/gh/t.py:3-99", "sourced_by": "tools/lane/gone:1"}

    def cite_fixture(self, stale: str | None = None) -> Fixture:
        cites = dict(self.CITES)
        if stale is not None:
            cites[stale] = self.STALE[stale]
        cite = cites["cite"]
        binds_cite = cites["binds_cite"]
        validates = cites["validates"]
        sourced_by = cites["sourced_by"]
        modes = ('[[tool.mode]]\nname = "check"\nmatch = ["--check"]\nclass = "local-write"\n'
                 f'cite = ["{cite}"]\n'
                 '[[tool.mode]]\nname = "m"\nmatch = []\ncite = ["tools/gh/t.py:1"]\n'
                 'class = "shared-state"\nprecheck = "check"\nbinds = []\n'
                 f'binds_cite = "{binds_cite}"\n' + self.GATE
                 + f'validates = [{{class = "receipt", cite = "{validates}"}}]\n')
        registry = (tool(modes) + '\n[[library]]\npath = "tools/lane/_lib.sh"\n'
                    f'sourced_by = "{sourced_by}"\n')
        fx = fixture(registry, {"tools/gh/t.py": BACKSTOP_SCRIPT, "tools/lane/_lib.sh": "f() { :; }\n"})
        self.addCleanup(fx.close)
        return fx

    def test_fresh_cites_of_every_kind_pass_cite_problems(self):
        effects.cite_problems(self.cite_fixture().load())

    def test_stale_cite_of_each_kind_loads_reading_no_fixture_file(self):
        # harmonic-forge#1827 AC2: load() succeeds, and opens no fixture file
        # but the registry itself.
        from unittest import mock
        real = Path.open
        for kind in self.STALE:
            with self.subTest(kind):
                fx = self.cite_fixture(kind)
                effects._line_count.cache_clear()
                opened: list[str] = []

                def open_(path, *args, _opened=opened, **kwargs):
                    _opened.append(str(path))
                    return real(path, *args, **kwargs)

                with mock.patch.object(Path, "open", open_):
                    fx.load()
                inside = [p for p in opened if Path(p).is_relative_to(fx.root) and Path(p) != fx.base]
                self.assertEqual(inside, [])

    def test_stale_cite_of_each_kind_fails_validate_with_exit_2(self):
        # harmonic-forge#1827 AC2: validate exits 2 naming the stale citation.
        for kind, value in self.STALE.items():
            with self.subTest(kind):
                status, err = self.run_validate(self.cite_fixture(kind))
                self.assertEqual(status, 2, err)
                self.assertIn(f"citation {value} ", err)

    def test_outside_validates_cite_is_checked_on_the_validate_path(self):
        # harmonic-forge#1827: an outside entry's validates cite, under the forge root.
        family = next(o for o in REGISTRY["outside"] if o["validates"])
        registry = dict(REGISTRY, outside=[dict(family, validates=[
            dict(family["validates"][0], cite="tools/gh/no_such_file.py:1")])])
        with self.assertRaisesRegex(effects.RegistryError,
                                    rf"outside {family['family']} validates: citation "
                                    r"tools/gh/no_such_file\.py:1 names no file"):
            effects.cite_problems(registry)

    def test_live_registry_cites_all_resolve(self):
        effects.cite_problems(REGISTRY)

    def test_gaps_lists_exactly_the_gap_entries(self):
        rows = effects.gaps(REGISTRY).splitlines()[2:]
        expected = sum(1 for t in REGISTRY["tools"] for m in t["modes"] if "gap" in m) + \
            sum(1 for o in REGISTRY["outside"] if "gap" in o)
        self.assertEqual(len(rows), expected)
        for tool_entry in REGISTRY["tools"]:
            for mode in tool_entry["modes"]:
                listed = any(r.startswith(f"| `{Path(tool_entry['path']).name}` | {mode['name']} |") for r in rows)
                self.assertEqual(listed, "gap" in mode, (tool_entry["path"], mode["name"]))
        for entry in REGISTRY["outside"]:
            self.assertEqual(any(r.startswith(f"| `{entry['family']}` |") for r in rows), "gap" in entry)
        for tool_entry in REGISTRY["tools"]:
            for mode in tool_entry["modes"]:
                if effects.RANK[mode["class"]] >= effects.GATED and "gap" not in mode:
                    self.assertTrue("precheck" in mode or "guard" in mode)


# harmonic-forge#1806: #1293's refusal texts at 7418d1c8, after the "<where>: " prefix.
BELOW_PUBLISH = "provenance belongs to an external-publish mode or above"
UNKNOWN_WORD = "provenance 'vibes' is not one of ('minted', 'no-body', 'operator-chat') or a body table"
BAD_BODY = "provenance body must be a non-empty list of distinct option flags"
BAD_KEY = "provenance: unknown key(s) ['flags']"
PUBLISH_MODE = ('[[tool.mode]]\nname = "m"\nmatch = []\nclass = "external-publish"\n'
                'cite = ["{cite}"]\ngap = "g"\n')


class TestProvenance(unittest.TestCase):
    """harmonic-forge#1806 added provenance with #1293's grammar; harmonic-forge#1293
    makes it required at external-publish and above (handoff amendment item 10)."""

    def load_mode(self, extra: str, cls: str = "external-publish"):
        mode = PUBLISH_MODE.format(cite="tools/gh/t.py:1").replace('"external-publish"', f'"{cls}"')
        if cls == "read":  # a read mode takes no gap
            mode = mode.replace('gap = "g"\n', "")
        fx = fixture(tool(mode + extra))
        self.addCleanup(fx.close)
        return fx.load()

    def refusal(self, extra: str, cls: str = "external-publish") -> str:
        with self.assertRaises(effects.RegistryError) as caught:
            self.load_mode(extra, cls)
        return str(caught.exception)

    def assert_message(self, text: str, tail: str):
        # Byte-identical after the location prefix, never an unescaped regex.
        self.assertRegex(text, r"\A.+[: ]" + re.escape(tail) + r"\Z")

    def mode(self, registry):
        return effects.resolve_mode(registry, "tools/gh/t.py", [])

    def test_absent_provenance_refuses(self):
        # #1806 accepted an absent key; #1293 refuses it (kill check 15's mechanism).
        self.assertIn("needs provenance", self.refusal(""))
        self.assertIn("needs provenance", self.refusal("", cls="irreversible"))

    def test_each_word_loads(self):
        for word in effects.PROVENANCE_WORDS:
            with self.subTest(word=word):
                self.assertEqual(self.mode(self.load_mode(f'provenance = "{word}"\n'))["provenance"], word)

    def test_body_table_loads(self):
        mode = self.mode(self.load_mode('provenance = {body = ["--file", "-F"]}\n'))
        self.assertEqual(mode["provenance"], {"body": ["--file", "-F"]})

    def test_irreversible_mode_accepts_provenance(self):
        mode = self.mode(self.load_mode('provenance = "minted"\n', cls="irreversible"))
        self.assertEqual(mode["provenance"], "minted")

    def test_below_publish_refuses(self):
        self.assert_message(self.refusal('provenance = "minted"\n', cls="read"), BELOW_PUBLISH)

    def test_unknown_word_refuses(self):
        self.assert_message(self.refusal('provenance = "vibes"\n'), UNKNOWN_WORD)

    def test_other_table_key_refuses(self):
        self.assert_message(self.refusal('provenance = {flags = ["--f"]}\n'), BAD_KEY)

    def test_bad_bodies_refuse(self):
        # '"-"' is a string whose characters pass every check but the list-type one.
        for body in ('[]', '"--file"', '"-"', '["file"]', '["--f", "--f"]', '[1]'):
            with self.subTest(body=body):
                self.assert_message(self.refusal(f"provenance = {{body = {body}}}\n"), BAD_BODY)

    OUTSIDE = ('[[outside]]\nfamily = "pub"\nprograms = ["pubtool"]\nclass = "{cls}"\n'
               'read_shape = "none"\ngap = "g"\n{extra}')

    def load_outside(self, cls: str, extra: str):
        fx = fixture(self.OUTSIDE.format(cls=cls, extra=extra), files={})
        self.addCleanup(fx.close)
        return fx.load()

    def test_outside_family_accepts_body(self):
        registry = self.load_outside("external-publish", 'provenance = {body = ["--file"]}\n')
        entry = next(o for o in registry["outside"] if o["family"] == "pub")
        self.assertEqual(entry["provenance"], {"body": ["--file"]})

    def test_outside_family_below_publish_refuses(self):
        with self.assertRaises(effects.RegistryError) as caught:
            self.load_outside("shared-state", 'provenance = "minted"\n')
        self.assert_message(str(caught.exception), BELOW_PUBLISH)

    def test_shipped_registry_declares_every_publish_entry(self):
        # #1806 shipped none; #1293 declares every one (test_every_forge_publish_mode_declares_provenance).
        rank = effects.RANK[effects.PUBLISH]
        self.assertFalse([m["name"] for t in REGISTRY["tools"] for m in t["modes"]
                          if effects.RANK[m["class"]] >= rank and "provenance" not in m])
        self.assertFalse([o["family"] for o in REGISTRY["outside"]
                          if effects.RANK[o["class"]] >= rank and "provenance" not in o])


class TestExtension(unittest.TestCase):
    """Decision 7: a repo extension adds tools; it never redefines or adds outside entries."""

    def repo(self, text: str) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / ".claude").mkdir()
        (root / "scripts").mkdir()
        (root / "scripts" / "gate.py").write_text(SCRIPT, encoding="utf-8")
        (root / ".claude" / "effects.toml").write_text(textwrap.dedent(text), encoding="utf-8")
        return root

    MODE = '[[tool.mode]]\nname = "m"\nmatch = []\nclass = "read"\ncite = ["scripts/gate.py:1"]\n'

    def test_no_extension_is_the_base(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.assertEqual(len(effects.load(tmp.name)["tools"]), len(REGISTRY["tools"]))

    def test_extension_adds_a_tool(self):
        root = self.repo(tool(self.MODE, path="scripts/gate.py"))
        registry = effects.load(root)
        self.assertEqual(len(registry["tools"]), len(REGISTRY["tools"]) + 1)
        self.assertEqual(effects.resolve_mode(registry, "scripts/gate.py", [])["class"], "read")
        self.assertEqual(effects.declaration_problems(registry, root, dirs=()), [])

    def test_extension_stale_cite_is_a_declaration_problem(self):
        # harmonic-forge#1827 pass 1: HRSE2's CI reads its extension only
        # through load() and declaration_problems(..., dirs=()).
        root = self.repo(tool(self.MODE.replace("scripts/gate.py:1", "scripts/gate.py:900-950"),
                              path="scripts/gate.py"))
        problems = effects.declaration_problems(effects.load(root), root, dirs=())
        self.assertEqual(problems, ["tool scripts/gate.py (m): citation scripts/gate.py:900-950 "
                                    "is past the end of scripts/gate.py"])

    def test_validate_reports_an_extension_stale_cite_once_and_exits_2(self):
        import contextlib
        import io
        root = self.repo(tool(self.MODE.replace("scripts/gate.py:1", "scripts/gate.py:900-950"),
                              path="scripts/gate.py"))
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            status = effects.main(["validate", "--repo-root", str(root)])
        self.assertEqual(status, 2)
        self.assertEqual(err.getvalue().count("citation scripts/gate.py:900-950"), 1)

    def test_redefining_a_forge_tool_refuses(self):
        root = self.repo(tool(self.MODE.replace("scripts/gate.py:1", "tools/gh/l1_post.py:1"),
                              path="tools/gh/l1_post.py"))
        with self.assertRaisesRegex(effects.RegistryError, "declared twice"):
            effects.load(root)

    def test_extension_publish_mode_declares_provenance(self):
        # harmonic-forge#1806 AC1: hrse#3049's shape loads through the extension path.
        root = self.repo(tool(PUBLISH_MODE.format(cite="scripts/gate.py:1")
                              + 'provenance = {body = ["--file"]}\n', path="scripts/gate.py"))
        mode = effects.resolve_mode(effects.load(root), "scripts/gate.py", [])
        self.assertEqual(mode["provenance"], {"body": ["--file"]})

    def test_extension_publish_mode_without_provenance_refuses(self):
        # #1806 loaded it so hrse#3049 could declare first; #1293 refuses it.
        root = self.repo(tool(PUBLISH_MODE.format(cite="scripts/gate.py:1"), path="scripts/gate.py"))
        with self.assertRaisesRegex(effects.RegistryError, "needs provenance"):
            effects.load(root)

    def test_outside_table_refuses(self):
        root = self.repo('[[outside]]\nfamily = "rm"\nprograms = ["rm"]\nclass = "irreversible"\n'
                         'read_shape = "none"\ngap = "g"\n')
        with self.assertRaisesRegex(effects.RegistryError, r"\[\[tool\]\] and \[\[library\]\] only"):
            effects.load(root)


class TestGenerated(unittest.TestCase):
    """Decision 1 and AC2: the generated artifacts equal a fresh render."""

    def test_preflight_table_equals_inventory(self):
        lines = _preflight.__doc__.splitlines()
        start = lines.index("| Tool | Mode | Class | Precheck, guard or gap |")
        table = []
        for line in lines[start:]:
            if not line.startswith("|"):
                break
            table.append(line)
        self.assertEqual("\n".join(table), effects.inventory(REGISTRY),
                         "regenerate with: python3 tools/registry/effects.py inventory")

    def test_committed_layer_set_equals_a_fresh_render(self):
        committed = (effects.FORGE_ROOT / "tools/precheck/layersets/registry-v1.json").read_text(encoding="utf-8")
        self.assertEqual(committed, effects.layer_set_document(REGISTRY),
                         "regenerate with: python3 tools/registry/effects.py layerset")

    def test_layer_set_shape(self):
        path = effects.FORGE_ROOT / "tools/precheck/layersets/registry-v1.json"
        parsed = replay_harness.load_layer_set(path)
        design = json.loads(effects.DESIGN_LAYER_SET.read_text(encoding="utf-8"))
        document = json.loads(path.read_text(encoding="utf-8"))
        gate_index = [layer["name"] for layer in design["layers"]].index("gate")
        layer = document["layers"][gate_index]
        self.assertEqual((layer["name"], layer["claims_basis"], layer["module"]), ("registry", "validated", "../gate.py"))
        design_bar = json.loads(json.dumps(design["layers"][gate_index]["bar"]))
        design_bar["replay"]["tools"] = effects.gated_replay_tools(REGISTRY)
        self.assertEqual(layer["bar"], design_bar)
        for other in document["layers"]:
            if other["name"] not in ("registry", "provenance"):
                self.assertNotIn("tools", other["bar"]["replay"] or {})
        # harmonic-forge#1293: the provenance layer is generated from the registry too.
        provenance = next(lay for lay in document["layers"] if lay["name"] == "provenance")
        self.assertEqual(provenance, effects.provenance_layer(REGISTRY))
        # The R1 reforge: the command-sample bar is 0 (the step never denies).
        # Amendment item 6: no bar key is added.
        self.assertEqual(sorted(provenance["bar"]), ["replay", "sample_max_refusals"])
        self.assertEqual(provenance["bar"]["sample_max_refusals"], 0)
        self.assertEqual([lay["name"] for lay in parsed["layers"]], ["lint", "registry", "provenance"])
        cited = {f"{tool}|{klass}" for tool, klass, cite in effects.claims(REGISTRY) if cite}
        for claim in layer["claims"]:
            self.assertNotIn(claim.split("|")[1], effects.NEVER_CLAIMED)
            self.assertIn(claim, cited)
        self.assertIn("gh-pr-merge|receipt", layer["claims"])
        self.assertIn("git-push|receipt", layer["claims"])

    def test_scope_is_every_gated_mode_claimed_or_not(self):
        # harmonic-forge#1291: an unclaimed gated tool is in scope, so its slips
        # count against the bar; a read-only tool is not.
        fx = fixture(tool('''
            [[tool.mode]]
            name = "post"
            match = ["post"]
            class = "shared-state"
            cite = ["tools/gh/t.py:1"]
            gap = "no precheck yet"
            [[tool.mode]]
            name = "show"
            match = ["show"]
            class = "read"
            cite = ["tools/gh/t.py:1"]
            ''', extra='replay_tool = "gh-api"') + tool('''
            [[tool.mode]]
            name = "show"
            match = ["show"]
            class = "read"
            cite = ["tools/gh/r.py:1"]
            ''', path="tools/gh/r.py", extra='replay_tool = "git-push"'),
            {"tools/gh/t.py": SCRIPT, "tools/gh/r.py": SCRIPT})
        self.addCleanup(fx.close)
        registry = fx.load()
        self.assertEqual(effects.claims(registry), [])
        self.assertEqual(effects.gated_replay_tools(registry), ["gh-api"])
        self.assertEqual(effects.layerset(registry)["bar"]["replay"]["tools"], ["gh-api"])
        self.assertEqual(effects.gated_modes_without_alias(registry), [])

    def test_cli(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(effects.main(["validate"]), 0)
        self.assertIn("effects: valid", out.getvalue())


class TestGateInputs(unittest.TestCase):
    """harmonic-forge#1291: the mise mapping and the option lists cannot drift."""

    def test_live_mise_mapping_is_valid(self):
        self.assertEqual(effects.mise_problems(REGISTRY), [])

    def test_mise_task_mapping_validated(self):
        text = effects.MISE_FILE.read_text(encoding="utf-8")
        self.assertIn("[tasks.preclose-check]", text)  # the known positive
        with tempfile.TemporaryDirectory() as tmp:
            renamed = Path(tmp) / "mise.toml"
            renamed.write_text(text.replace("[tasks.preclose-check]", "[tasks.preclose-renamed]"),
                               encoding="utf-8")
            problems = effects.mise_problems(REGISTRY, renamed)
        self.assertEqual(problems, ["mise task preclose-check does not run tools/gh/preclose_check.py"])

    def test_mise_prefix_validated(self):
        text = effects.MISE_FILE.read_text(encoding="utf-8")
        self.assertIn("check_lane3_ready.py --mark-active", text)
        with tempfile.TemporaryDirectory() as tmp:
            changed = Path(tmp) / "mise.toml"
            changed.write_text(text.replace("check_lane3_ready.py --mark-active", "check_lane3_ready.py"),
                               encoding="utf-8")
            problems = effects.mise_problems(REGISTRY, changed)
        self.assertEqual(problems, ["mise task lane3-begin does not pass --mark-active"])

    def test_committed_tool_options_are_fresh(self):
        self.assertEqual(effects.options_problems(REGISTRY), [],
                         "regenerate with: python3 tools/registry/effects.py options")

    def test_stale_tool_options_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            stale = Path(tmp) / "tool_options.json"
            data = json.loads(effects.TOOL_OPTIONS_FILE.read_text(encoding="utf-8"))
            data["tools/gh/l1_post.py"].remove("--dry-run")
            stale.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            self.assertEqual(len(effects.options_problems(REGISTRY, stale)), 1)

    def test_every_precheck_mode_carries_the_gate_fields(self):
        modes = list(effects.precheck_modes(REGISTRY))
        # harmonic-forge#1736 AC6: sticky_receipt.py record --operator-ruling is the seventh;
        # harmonic-forge#1905: post_comment is the eighth; harmonic-forge#1751:
        # gh_issue.py handoff-file is the ninth; harmonic-forge#1880: preclose
        # --complete is the tenth.
        self.assertEqual(len(modes), 11)
        for tool, mode in modes:
            self.assertIn("precheck_form", mode, tool["path"])
            self.assertIn("backstop", mode, tool["path"])
        # Operator ruling 2026-11-19: preclose's FORCE modes are grant-guarded only.
        preclose = [m for t, m in modes if t["path"] == "tools/gh/preclose_check.py"]
        self.assertEqual([(m["name"], m["precheck_form"]["exclude"]) for m in preclose],
                         [("--complete", ["--force"])])


def live_copy(old: str, new: str) -> dict:
    """harmonic-forge#1772: load() over the live registry with one exact edit."""
    text = effects.BASE.read_text(encoding="utf-8")
    assert text.count(old) == 1, old
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "effects.toml"
        copy.write_text(text.replace(old, new), encoding="utf-8")
        return effects.load(base=copy, forge_root=effects.FORGE_ROOT)


#: harmonic-forge#1772: kill_check `run`'s live examples line.
KILL_EXAMPLES = ('examples = {match = [["run", "--issue", "1"]], precheck = [["run", "--issue", "1", "--validate"]], '
                 'not_match = [["waive", "--issue", "1"]]}')
#: A fixture precheck tool whose prefix-resolved add token needs its --help option list.
OPTIONS_SCRIPT = ("#!/usr/bin/env python3\n# _preflight.require('tools/gh/t.py', [])\nimport argparse\n"
                  "if __name__ == \"__main__\":\n    p = argparse.ArgumentParser()\n"
                  "    p.add_argument('--check', action='store_true')\n    p.add_argument('--x')\n"
                  "    p.parse_args()\n")


class TestExamples(unittest.TestCase):
    """harmonic-forge#1772: example argvs, run through resolve_mode/classify at load."""

    EXACT = TestUnmatchedCall.MODES.replace("{high}", "external-publish").replace(
        'match = ["low"]', 'match = ["low"]\n    exact = true\n    examples = {EX}')

    def exact_fixture(self, examples: str) -> Fixture:
        fx = fixture(tool(self.EXACT.replace("{EX}", examples)))
        self.addCleanup(fx.close)
        return fx

    def test_required_modes_carry_examples(self):
        # AC1: every forge precheck and exact mode, 15 at d6455720; 16 with harmonic-forge#1905;
        # 17 with harmonic-forge#1751; 18 with harmonic-forge#1880; 19 with harmonic-forge#1920;
        # 20 with harmonic-forge#2136.
        self.assertEqual(effects.examples_missing(REGISTRY), [])
        required = {(t["path"], m["name"]) for t in REGISTRY["tools"] for m in t["modes"]
                    if "precheck" in m or m.get("exact")}
        carrying = {(t["path"], m["name"]) for t in REGISTRY["tools"] for m in t["modes"] if "examples" in m}
        self.assertEqual(carrying, required)
        self.assertEqual(len(required), 20)

    def test_a_missing_example_is_named_by_validate(self):
        registry = live_copy(KILL_EXAMPLES, "")
        self.assertEqual(effects.examples_missing(registry),
                         [("tool tools/gh/kill_check.py (run): a precheck mode needs examples "
                           "['match', 'not_match', 'precheck'] (harmonic-forge#1772)")])

    def test_match_resolving_elsewhere_refuses(self):
        # AC2: a fixture exact mode, and the live kill_check mode.
        self.exact_fixture('{match = [["low"]], not_match = [["low", "x"]]}').load()  # the known positive
        fx = self.exact_fixture('{match = [["low", "x"]], not_match = [["other"]]}')
        with self.assertRaisesRegex(effects.RegistryError, r"tools/gh/t\.py \(low\).*\['low', 'x'\]"):
            fx.load()
        with self.assertRaisesRegex(effects.RegistryError,
                                    r"tools/gh/kill_check\.py \(run\): match example \['waive'\]"):
            live_copy('{match = [["run", "--issue", "1"]]', '{match = [["waive"]]')

    def test_a_malformed_example_leaves_the_runtime_registry_loading(self):
        # Pass 2 survivor 4: the shape check runs only where examples are
        # resolved, so the runtime load (check_examples=False) never raises on it.
        fx = self.exact_fixture('{match = "low"}')
        loaded = effects.load(None, base=fx.base, forge_root=fx.root, check_examples=False)
        self.assertEqual(loaded["tools"][0]["path"], "tools/gh/t.py")
        with self.assertRaisesRegex(effects.RegistryError, r"tools/gh/t\.py \(low\): examples\.match"):
            fx.load()

    def test_not_match_resolving_here_refuses(self):
        # AC3.
        fx = self.exact_fixture('{match = [["low"]], not_match = [["low"]]}')
        with self.assertRaisesRegex(effects.RegistryError, r"tools/gh/t\.py \(low\): not_match example \['low'\]"):
            fx.load()
        with self.assertRaisesRegex(effects.RegistryError,
                                    r"tools/gh/kill_check\.py \(run\): not_match example \['run', '--issue', '1'\]"):
            live_copy('not_match = [["waive", "--issue", "1"]]', 'not_match = [["run", "--issue", "1"]]')

    def test_l1_post_dry_run_is_the_precheck_form(self):
        # AC4: the precheck example carries --dry-run and is not a real run; the match example is.
        import gate_receipt  # noqa: PLC0415
        tool_entry = effects.find_tool(REGISTRY, "tools/gh/l1_post.py")
        mode = next(m for m in tool_entry["modes"] if "precheck" in m)
        for argv in mode["examples"]["precheck"]:
            self.assertIn("--dry-run", argv)
            self.assertEqual(gate_receipt.classify(tool_entry, argv)[1], False)
        for argv in mode["examples"]["match"]:
            self.assertNotIn("--dry-run", argv)
            self.assertEqual(gate_receipt.classify(tool_entry, argv)[1], True)
        line = next(x for x in effects.BASE.read_text(encoding="utf-8").splitlines()
                    if x.strip().startswith("examples =") and '"handoff"' in x)
        with self.assertRaisesRegex(effects.RegistryError,
                                    r"tools/gh/l1_post\.py \(post \(every --kind\)\): precheck example"):
            live_copy(line, line.replace(', "--dry-run"]]', "]]"))

    def test_a_precheck_form_match_example_refuses(self):
        # Preclose pass 1, S3 (AC4): a `match` example on l1_post that is the
        # precheck form (carries --dry-run) is not this mode's real run.
        old = '{match = [["--kind", "handoff", "--repo", "o/r", "--issue", "1", "--file", "f.md"]]'
        with self.assertRaisesRegex(effects.RegistryError,
                                    r"tools/gh/l1_post\.py \(post \(every --kind\)\): match example .*"
                                    r"'--dry-run'\] classifies as \('post \(every --kind\)', False\), "
                                    r"not this mode's real run"):
            live_copy(old, old.replace('"f.md"]]', '"f.md", "--dry-run"]]'))

    def test_a_precheck_match_resolving_to_another_class_refuses(self):
        # Preclose pass 1, S3 (AC2): kill_check `waive` raised above `run`'s
        # class makes resolve_mode send `run`'s real-run example to `waive`.
        # The raised mode declares provenance, which an irreversible mode
        # needs (harmonic-forge#1293), so the example check is what refuses.
        old = 'class = "shared-state"\n  gap = "writes a waived kill-check receipt"'
        new = 'class = "irreversible"\n  provenance = "no-body"\n  gap = "writes a waived kill-check receipt"'
        with self.assertRaisesRegex(effects.RegistryError,
                                    r"tools/gh/kill_check\.py \(run\): match example \['run', '--issue', '1'\] "
                                    r"resolves to 'waive' \(irreversible\)"):
            live_copy(old, new)

    def test_validate_refuses_a_missing_example(self):
        # Preclose pass 1, S3: `effects.py validate` reports examples_missing.
        import contextlib
        import io
        from unittest import mock

        registry = live_copy(KILL_EXAMPLES, "")
        err = io.StringIO()
        with mock.patch.object(effects, "load", lambda *a, **k: registry), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(effects.main(["validate"]), 1)
        self.assertIn("tools/gh/kill_check.py (run): a precheck mode needs examples", err.getvalue())

    def test_precheck_examples_belong_to_a_precheck_mode(self):
        fx = self.exact_fixture('{match = [["low"]], not_match = [["x"]], precheck = [["low"]]}')
        with self.assertRaisesRegex(effects.RegistryError, r"\(low\): examples.precheck belongs to a precheck mode"):
            fx.load()
        for bad in ('{match = []}', '{match = [["low", ""]]}', '{match = ["low"]}', '{matches = [["low"]]}'):
            with self.subTest(bad=bad), self.assertRaises(effects.RegistryError):
                self.exact_fixture(bad).load()

    def test_options_rebuild_never_checks_examples(self):
        # Operator Q14: classify reads tool_options.json, so its rebuild loads
        # without examples, and an unreadable file is a RegistryError.
        import contextlib
        import io
        from unittest import mock

        import gate_receipt  # noqa: PLC0415
        modes = (TestSchema.PRECHECK + "binds = []\n" + TestSchema.GATE
                 + 'examples = {match = [["--x", "1"]], precheck = [["--check"]], not_match = [["--help"]]}\n')
        fx = fixture(tool(modes), {"tools/gh/t.py": OPTIONS_SCRIPT})
        self.addCleanup(fx.close)
        options = fx.root / "tool_options.json"
        real_load = effects.load

        def load(repo_root=None, **kwargs):
            return real_load(repo_root, base=fx.base, forge_root=fx.root, **kwargs)

        with mock.patch.object(effects, "TOOL_OPTIONS_FILE", options), \
                mock.patch.object(gate_receipt, "tool_options",
                                  lambda: json.loads(options.read_text(encoding="utf-8"))):
            with self.assertRaisesRegex(effects.RegistryError, "tool_options.json is unreadable"):
                fx.load()
            options.write_text("{}\n", encoding="utf-8")
            with self.assertRaisesRegex(effects.RegistryError, r"precheck example \['--check'\]"):
                fx.load()
            with mock.patch.object(effects, "load", load), contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(effects.main(["options"]), 0)
            self.assertIn("--check", json.loads(options.read_text(encoding="utf-8"))["tools/gh/t.py"])
            fx.load()

    def test_an_extension_needs_no_examples(self):
        # The HRSE2 guard: an extension's exact mode without examples loads and is never required.
        ext = TestExtension()
        ext.addCleanup = self.addCleanup
        modes = ('[[tool.mode]]\nname = "show"\nmatch = ["show"]\nexact = true\nclass = "read"\n'
                 'cite = ["scripts/gate.py:1"]\n' + TestExtension.MODE)
        root = ext.repo(tool(modes, path="scripts/gate.py"))
        registry = effects.load(root)
        self.assertEqual(effects.resolve_mode(registry, "scripts/gate.py", ["show"])["name"], "show")
        self.assertFalse([p for p in effects.examples_missing(registry) if "scripts/gate.py" in p])
        self.assertEqual(effects.examples_missing(registry), [])


if __name__ == "__main__":
    unittest.main()
