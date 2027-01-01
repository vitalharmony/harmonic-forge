#!/usr/bin/env python3
"""Unit tests for block_lane1_status_claims.py's cwd threading (harmonic-forge#210).

Narrowly scoped to the cwd-threading fix itself, not this file's full
surface (autoclose-keyword denial, Lane 2/3 worktree checks, etc.) —
that's separately-scoped follow-up work. Run: python3
tools/hooks/test_block_lane1_status_claims.py"""

import os
import sys
import unittest.mock
import tempfile
import unittest
from pathlib import Path

os.environ["HARMONIC_FORGE_TESTING"] = "1"  # the guards it starts never write the real refusal log

sys.path.insert(0, str(Path(__file__).parent))
import block_lane1_status_claims as m


def _is_denied(result: dict) -> bool:
    return result.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


class TestCwdThreading(unittest.TestCase):
    def test_decision_resolves_relative_body_file_against_passed_cwd(self):
        """The actual bug, with a real differentiating case:
        pr_body_autoclose_text() resolves a *relative* --body-file path
        against `cwd` (`path = cwd / path` when not absolute). A relative
        path resolves to a real file (containing an autoclose keyword)
        when cwd is the directory that actually holds it, and to nothing
        when cwd is elsewhere — this produces a genuinely different
        decision() outcome depending on which cwd value is used, proving
        the payload's cwd (not Path.cwd()) is what's actually consulted."""
        with tempfile.TemporaryDirectory() as tmpdir:
            body_dir = Path(tmpdir)
            (body_dir / "pr-body.txt").write_text("Closes #123\n")

            # Relative path, cwd = the directory that actually holds it -> denied.
            result_correct_cwd = m.decision(
                "gh pr create --title x --body-file pr-body.txt", body_dir,
            )
            self.assertTrue(_is_denied(result_correct_cwd))

            # Same relative path, cwd = somewhere else entirely -> file not
            # found there, OSError caught, no match -> allowed.
            with tempfile.TemporaryDirectory() as elsewhere:
                result_wrong_cwd = m.decision(
                    "gh pr create --title x --body-file pr-body.txt", Path(elsewhere),
                )
                self.assertFalse(_is_denied(result_wrong_cwd))

    def test_gate_checkout_denial_unaffected_by_cwd(self):
        """gate-checkout's LANE-3-only denial is LANE-based, not
        cwd-based — confirms passing a scratch cwd doesn't accidentally
        suppress or alter this unrelated check."""
        import os
        os.environ.pop("LANE", None)
        with tempfile.TemporaryDirectory() as scratch:
            result = m.decision("mise run gate-checkout main", Path(scratch))
        self.assertTrue(_is_denied(result))


class TestExistingRegressions(unittest.TestCase):
    """#167-era regressions, re-confirmed with cwd explicitly passed."""

    def test_ordinary_command_passes_through(self):
        result = m.decision("ls -la", Path.cwd())
        self.assertEqual(result, {})

    def test_gate_checkout_denied_without_lane3(self):
        import os
        os.environ.pop("LANE", None)
        # harmonic-forge#1513: a scratch directory, never `Path.cwd()`. With no
        # LANE set the hook looks for `LANE3_ACTIVE` in the git dir of the
        # directory it is given, and `lane3-begin` writes that marker into the
        # checkout a Lane 3 gate runs `mise run check` in, so the real checkout
        # let the gate-checkout through and this denial never happened.
        with tempfile.TemporaryDirectory() as scratch:
            result = m.decision("mise run gate-checkout main", Path(scratch))
        self.assertTrue(_is_denied(result))

    def test_gate_checkout_allowed_with_the_lane3_marker_and_no_lane(self):
        """harmonic-forge#1513: the marker path itself stays covered. In a
        scratch git repo the same command is denied without `LANE3_ACTIVE` and
        allowed with a fresh one, so this fails if the hook stops reading it."""
        import os
        import subprocess
        with tempfile.TemporaryDirectory() as scratch, \
                unittest.mock.patch.dict(os.environ):
            os.environ.pop("LANE", None)
            repo = Path(scratch)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            self.assertTrue(_is_denied(m.decision("mise run gate-checkout main", repo)))
            git_dir = subprocess.run(
                ["git", "rev-parse", "--absolute-git-dir"], cwd=repo, text=True,
                capture_output=True, check=True,
            ).stdout.strip()
            (Path(git_dir) / "LANE3_ACTIVE").touch()
            self.assertEqual(m.decision("mise run gate-checkout main", repo), {})

    def test_autoclose_keyword_in_body_file_denied(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write("Closes #123\n")
            body_path = f.name
        try:
            result = m.decision(f"gh pr create --title x --body-file {body_path}", Path.cwd())
            self.assertTrue(_is_denied(result))
        finally:
            Path(body_path).unlink()


class TestBulkCommentReadDenial(unittest.TestCase):
    """harmonic-forge#260: a fifth Lane 3 contamination incident on
    hrse#793 came through a Claude Code Lane 3 session -- #258 added the
    equivalent check to the Codex-side gate_codex_tool.py hook only, and
    this canonical file (what a Claude Lane 3 session's .claude/settings.json
    actually wires) had no check at all, so `gh issue view --comments`
    sailed through unblocked. These are the literal commands from the
    real incidents."""

    def test_gh_issue_view_comments_denied_for_lane3(self):
        import os
        with unittest.mock.patch.dict(os.environ, {"LANE": "3"}):
            result = m.decision("gh issue view 793 --repo vitalharmony/hrse --comments", Path.cwd())
        self.assertTrue(_is_denied(result))

    def test_gh_api_bulk_comments_paginate_denied_for_lane3(self):
        import os
        with unittest.mock.patch.dict(os.environ, {"LANE": "3"}):
            result = m.decision("gh api repos/vitalharmony/hrse/issues/793/comments --paginate", Path.cwd())
        self.assertTrue(_is_denied(result))

    def test_fetch_lane1_context_script_allowed_for_lane3(self):
        import os
        with unittest.mock.patch.dict(os.environ, {"LANE": "3"}):
            result = m.decision(
                "python3 ~/harmonic-forge/tools/gh/fetch_lane1_context.py --repo vitalharmony/hrse --issue 793",
                Path.cwd(),
            )
        self.assertEqual(result, {})

    def test_single_comment_by_id_allowed_for_lane3(self):
        import os
        with unittest.mock.patch.dict(os.environ, {"LANE": "3"}):
            result = m.decision("gh api repos/vitalharmony/hrse/issues/comments/5273884235", Path.cwd())
        self.assertEqual(result, {})

    def test_issue_body_only_fetch_allowed_for_lane3(self):
        import os
        with unittest.mock.patch.dict(os.environ, {"LANE": "3"}):
            result = m.decision("gh api repos/vitalharmony/hrse/issues/793 --jq .body", Path.cwd())
        self.assertEqual(result, {})

    def test_gh_issue_view_comments_allowed_for_lane2(self):
        import os
        with unittest.mock.patch.dict(os.environ, {"LANE": "2"}):
            result = m.decision("gh issue view 793 --repo vitalharmony/hrse --comments", Path.cwd())
        self.assertEqual(result, {})

    def test_gh_issue_view_comments_allowed_for_lane1(self):
        import os
        with unittest.mock.patch.dict(os.environ, {"LANE": "1"}):
            result = m.decision("gh issue view 793 --repo vitalharmony/hrse --comments", Path.cwd())
        self.assertEqual(result, {})


class TestMalformedPayload(unittest.TestCase):
    def test_non_string_command_fails_closed(self):
        """This file's existing default for posting controls is fail-
        CLOSED (the opposite of mypy_cwd_trap.py's fail-open default) —
        confirmed unchanged by the cwd-threading fix."""
        result = m.decision(None, Path.cwd())
        self.assertTrue(_is_denied(result))


class _BashWriteSurface(unittest.TestCase):
    """Shared fixture: a real `-lane2` git worktree beside a real main
    checkout, so `resolve_main_checkout_root` does its actual derivation
    rather than being mocked out (harmonic-forge#458)."""

    LANE = "2"

    def setUp(self) -> None:
        import os
        import subprocess
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.main = base / "proj"
        self.lane2 = base / "proj-lane2"
        self.main.mkdir(parents=True)
        self.lane2.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.lane2)], check=True)
        # The main checkout is a real git repo too: several assertions below
        # run with cwd INSIDE it, and `resolve_main_checkout_root` fails open
        # when cwd is not in a repo at all -- which would make them pass
        # vacuously.
        subprocess.run(["git", "init", "-q", str(self.main)], check=True)
        self.protected = self.main / ".claude" / "settings.json"
        self.protected.parent.mkdir(parents=True)
        self.protected.write_text("{}\n")
        patcher = unittest.mock.patch.dict(os.environ, {"LANE": self.LANE})
        patcher.start()
        self.addCleanup(patcher.stop)

    def denied(self, command: str, cwd: Path | None = None) -> bool:
        return _is_denied(m.decision(command, cwd or self.lane2))


class TestBashWriteConstructs(_BashWriteSurface):
    """The six shapes reproduced live on harmonic-forge#458.

    `Edit` and `Write` into a protected path were already denied; every
    `Bash` shape below was allowed, because the `Bash` branch checked
    transports and never the path predicates that govern the other surface.
    """

    def test_plain_redirect_is_denied(self):
        """The finding that mattered most: the issue was filed as a
        scripted-write bypass, but the simplest shell construct did it."""
        self.assertTrue(self.denied(f"echo x > {self.protected}"))

    def test_glued_redirect_is_denied(self):
        """`echo x>path` arrives as ONE token from the shared tokenizer."""
        self.assertTrue(self.denied(f"echo x>{self.protected}"))

    def test_append_redirect_is_denied(self):
        self.assertTrue(self.denied(f"echo x >> {self.protected}"))

    def test_tee_is_denied(self):
        self.assertTrue(self.denied(f"echo x | tee {self.protected}"))

    def test_sed_in_place_is_denied(self):
        self.assertTrue(self.denied(f"sed -i s/a/b/ {self.protected}"))

    def test_copy_move_install_destinations_are_denied(self):
        for verb in ("cp", "mv", "install"):
            with self.subTest(verb=verb):
                self.assertTrue(self.denied(f"{verb} /tmp/src {self.protected}"))

    def test_truncate_and_dd_are_denied(self):
        self.assertTrue(self.denied(f"truncate -s 0 {self.protected}"))
        self.assertTrue(self.denied(f"dd if=/dev/zero of={self.protected}"))

    def test_write_after_cd_uses_the_tracked_cwd(self):
        """Relative target, resolved against the segment's own `cd`."""
        self.assertTrue(self.denied(
            f"cd {self.main} && echo x > .claude/settings.json"))


class TestCrossProjectMainBranchWrite(unittest.TestCase):
    """The reported incident's actual shape, and the one the plan for this
    issue got wrong (harmonic-forge#458).

    The write was into ANOTHER project's main checkout — `~/harmonic-forge`
    from an HRSE2 session. `lane2_write_in_main_checkout` resolves the
    protected root from the session's own cwd, so it returns False here; what
    denies it on the `Edit` surface is `write_on_main_branch`
    (harmonic-forge#384). Wiring only the two predicates the plan named passed
    every unit test and still allowed all three write shapes on the live
    re-run. This is that re-run, as a test.
    """

    def setUp(self) -> None:
        import subprocess
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.other = base / "other-project"
        self.other.mkdir(parents=True)
        run = lambda *a: subprocess.run(["git", "-C", str(self.other), *a],
                                        check=True, capture_output=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.other)], check=True)
        run("config", "user.email", "t@example.com")
        run("config", "user.name", "t")
        self.tracked = self.other / "settings.json"
        self.tracked.write_text("{}\n")
        run("add", "settings.json")
        run("commit", "-qm", "seed")
        self.untracked = self.other / "scratch.txt"
        self.elsewhere = base / "unrelated"
        self.elsewhere.mkdir()

        import os
        patcher = unittest.mock.patch.dict(os.environ, {"LANE": "2"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def denied(self, command: str) -> bool:
        return _is_denied(m.decision(command, self.elsewhere))

    def test_redirect_into_another_projects_main_branch_is_denied(self):
        self.assertTrue(self.denied(f"echo x > {self.tracked}"))

    def test_interpreter_write_into_another_projects_main_branch_is_denied(self):
        self.assertTrue(self.denied(
            f"""python3 -c "open('{self.tracked}','w').write('x')" """))

    def test_heredoc_write_into_another_projects_main_branch_is_denied(self):
        self.assertTrue(self.denied(
            f"python3 <<'PY'\nopen('{self.tracked}','w').write('x')\nPY\n"))

    def test_reading_it_is_still_allowed(self):
        self.assertFalse(self.denied(f"cat {self.tracked}"))

    def test_untracked_file_in_the_same_checkout_is_allowed(self):
        """#384's own boundary, unchanged: a new/scratch file is not the
        violation this guards — only editing a tracked file on `main` is."""
        self.assertFalse(self.denied(f"echo x > {self.untracked}"))


class TestInterpreterWriteRule(_BashWriteSurface):
    """A protected path AND a write verb, both required (operator-confirmed,
    endorsed at plan review). Either signal alone is not enough."""

    def test_dash_c_write_is_denied(self):
        self.assertTrue(self.denied(
            f"""python3 -c "open('{self.protected}','w').write('x')" """))

    def test_heredoc_write_is_denied(self):
        """`command_segments` masks heredoc bodies, so this rule reads the
        RAW command — a heredoc script was one of the six live shapes."""
        self.assertTrue(self.denied(
            f"python3 <<'PY'\nopen('{self.protected}','w').write('x')\nPY\n"))

    def test_pathlib_and_shutil_verbs_are_denied(self):
        for body in (f"Path('{self.protected}').write_text('x')",
                     f"shutil.copy('/tmp/a', '{self.protected}')",
                     f"os.replace('/tmp/a', '{self.protected}')"):
            with self.subTest(body=body):
                self.assertTrue(self.denied(f'python3 -c "{body}"'))

    def test_inner_shell_redirect_is_denied(self):
        self.assertTrue(self.denied(
            f"""bash -c "echo x > {self.protected}" """))

    def test_inner_shell_verb_writes_are_denied(self):
        """harmonic-forge#785: turning the unwrap off everywhere reopened these."""
        for script in (f"tee {self.protected}", f"cp /tmp/a {self.protected}", f"mv /tmp/a {self.protected}",
                       f"sed -i s/a/b/ {self.protected}", f"dd if=/dev/zero of={self.protected}",
                       f"truncate -s 0 {self.protected}"):
            for shell in ("bash", "sh"):
                with self.subTest(shell=shell, script=script):
                    self.assertTrue(self.denied(f'{shell} -c "{script}"'))

    def test_reading_a_protected_path_is_allowed(self):
        """The required negative. A path-mention-only rule would have denied
        this issue's OWN hook survey, which was a python3 heredoc reading
        every protected settings file — that is why both signals are
        required, and without this test the over-broad version would pass."""
        self.assertFalse(self.denied(
            f"python3 -c \"print(open('{self.protected}').read())\""))
        self.assertFalse(self.denied(
            f"python3 <<'PY'\nprint(open('{self.protected}').read())\nPY\n"))

    def test_numeric_comparison_in_a_read_script_is_not_a_write(self):
        """`>` is a write verb only when a path-shaped operand follows it."""
        self.assertFalse(self.denied(
            f"python3 -c \"d=open('{self.protected}').read()\nif len(d) > 3: pass\""))

    def test_known_limit_an_external_script_file_is_not_seen(self):
        """Stated, not hidden: `python3 /tmp/w.py` carries neither the
        protected path nor a write verb in its command text, so nothing
        static can see it. Same class as `getattr(open, ...)` or a base64'd
        payload — `block_irreversible_ops.py` concedes shell-wrapper
        indirection for the identical reason rather than pretending to
        coverage it does not have."""
        self.assertFalse(self.denied("python3 /tmp/write_it.py"))


class TestF787PrefixAndShellGaps(_BashWriteSurface):
    """harmonic-forge#787: two pre-existing bypasses, found by #785's own
    silent-bypass refuter and dismissed as out of that fix's scope.

    (1) dash/ksh were never in NESTED_SHELLS' effective coverage: INTERPRETERS
    (checked at unwrap_shells=False, so tokens[0] is still the shell name) and
    the #782 unwrap set (checked at unwrap_shells=True) both named only
    bash/sh/zsh.
    (2) timeout/nice/stdbuf were not in strip_invocation_prefix's strip set at
    all, so the guard saw the prefix itself as the invoked program and no
    verb rule ever matched.
    """

    def test_dash_ksh_c_redirect_is_denied(self):
        for shell in ("dash", "ksh"):
            with self.subTest(shell=shell):
                self.assertTrue(self.denied(f'{shell} -c "echo x > {self.protected}"'))

    def test_dash_ksh_c_verb_writes_are_denied(self):
        for shell in ("dash", "ksh"):
            with self.subTest(shell=shell):
                self.assertTrue(self.denied(f'{shell} -c "tee {self.protected}"'))

    def test_timeout_prefixed_write_is_denied(self):
        self.assertTrue(self.denied(f"timeout 5 tee {self.protected}"))

    def test_nice_prefixed_write_is_denied(self):
        self.assertTrue(self.denied(f"nice tee {self.protected}"))
        self.assertTrue(self.denied(f'nice bash -c "echo x > {self.protected}"'))

    def test_nice_attached_flag_and_double_dash_writes_are_denied(self):
        """Preclose finding: `nice -n5 <verb>` and `nice -- <verb>` both
        slipped through an earlier draft's single-token option peek."""
        self.assertTrue(self.denied(f"nice -n5 tee {self.protected}"))
        self.assertTrue(self.denied(f"nice -- tee {self.protected}"))

    def test_stdbuf_prefixed_write_is_denied(self):
        self.assertTrue(self.denied(f"stdbuf -oL tee {self.protected}"))

    def test_stacked_prefixes_write_is_denied(self):
        self.assertTrue(self.denied(f"nice timeout 5 tee {self.protected}"))

    def test_negatives_stay_allowed(self):
        """The prefixes themselves are not the violation -- a read, or a
        write to an unprotected path, behind the same prefixes stays allowed."""
        self.assertFalse(self.denied(f"timeout 5 cat {self.protected}"))
        self.assertFalse(self.denied("nice tee /tmp/scratch-f787.txt"))
        self.assertFalse(self.denied('dash -c "echo x > /tmp/scratch-f787.txt"'))


class TestBashReadsAndUnrelatedCommandsStillPass(_BashWriteSurface):
    """The false-positive half. The deny requires a write construct TARGETING
    a protected path, never a mention of one."""

    def test_reads_are_allowed(self):
        for command in (f"cat {self.protected}",
                        f"grep -n x {self.protected}",
                        f"git show HEAD:{self.protected}",
                        f"ls -la {self.protected}"):
            with self.subTest(command=command):
                self.assertFalse(self.denied(command))

    def test_unrelated_command_is_allowed(self):
        self.assertFalse(self.denied("ls -la"))

    def test_writing_inside_the_lane2_worktree_is_allowed(self):
        self.assertFalse(self.denied(f"echo x > {self.lane2}/scratch.txt"))

    def test_dev_null_and_stderr_redirects_are_allowed(self):
        for command in ("ls -la > /dev/null", "ls -la 2>/dev/null",
                        "ls -la > /dev/null 2>&1"):
            with self.subTest(command=command):
                self.assertFalse(self.denied(command))

    def test_a_quoted_angle_bracket_is_not_a_redirect(self):
        self.assertFalse(self.denied('git commit -m "a > b"'))

    def test_sed_script_operand_is_not_treated_as_a_path(self):
        """Run from INSIDE the protected checkout, `s/a/b/` resolves under it
        — so mistaking sed's script for a filename denies a legitimate edit
        of an unprotected file."""
        self.assertFalse(self.denied(
            "sed -i s/a/b/ /tmp/unprotected.txt", cwd=self.main))

    def test_truncate_size_operand_is_not_treated_as_a_path(self):
        self.assertFalse(self.denied(
            "truncate -s 0 /tmp/unprotected.txt", cwd=self.main))


class TestLane3ThroughTheBashSurface(_BashWriteSurface):
    """The same second-surface wiring for Lane 3's deny-by-default predicate."""

    LANE = "3"

    def test_write_outside_testplan_is_denied(self):
        self.assertTrue(self.denied("echo x > /tmp/lane3-scratch.txt"))

    def test_write_inside_testplan_is_allowed(self):
        # harmonic-forge#1529: the test declares its own testplan root (the
        # :1515 pattern) and never depends on the runner or the host's config.
        plan = self.main.parent / "testplan"
        plan.mkdir()
        with unittest.mock.patch.object(m, "TESTPLAN_ROOT", plan):
            self.assertFalse(self.denied(f"echo x > {plan}/gate.md"))
        self.assertTrue(self.denied(f"echo x > {plan}/gate.md"))

    def test_reads_and_dev_null_are_unaffected(self):
        self.assertFalse(self.denied("cat /etc/hostname"))
        self.assertFalse(self.denied("ls -la > /dev/null"))


class TestLane3MemoryWritePath(_BashWriteSurface):
    """harmonic-forge#797's `feedback_*.md` allowance, isolated from the
    real `operator-memory/` directory. Preclose finding: the first version
    of these tests pointed `m.MEMORY_ROOT` at the real directory, which (a)
    errors on any machine without it, CI included, and (b) can delete or
    dangle a real lesson file on an interrupted run. A monkeypatched tmp
    root, mirroring `_BashWriteSurface`'s own tmp-checkout pattern, has
    neither problem."""

    LANE = "3"

    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        memory_root = Path(tmp.name).resolve()
        patcher = unittest.mock.patch.object(m, "MEMORY_ROOT", memory_root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.memory_root = memory_root

    def test_write_feedback_lesson_inside_memory_root_is_allowed(self):
        """The one write target outside testplan/ — a durable lesson that
        survives past this session's own context."""
        self.assertFalse(self.denied(f"echo x > {self.memory_root}/feedback_l3_probe.md"))

    def test_write_to_memory_index_is_denied(self):
        """The shared MEMORY.md index is not a lesson file -- only
        feedback_*.md is writable, never the index other lanes read."""
        self.assertTrue(self.denied(f"echo x > {self.memory_root}/MEMORY.md"))

    def test_write_to_a_non_feedback_memory_file_is_denied(self):
        self.assertTrue(self.denied(f"echo x > {self.memory_root}/project_x.md"))

    def test_write_to_a_feedback_file_in_a_subdirectory_is_denied(self):
        """Preclose finding: `_inside()` alone is a prefix test, not a
        direct-child test, so a `feedback_*.md`-named file anywhere under
        MEMORY_ROOT -- not just directly in it -- would otherwise pass.
        The allowance is for the flat lesson directory, nothing nested."""
        (self.memory_root / "sub").mkdir()
        self.assertTrue(self.denied(f"echo x > {self.memory_root}/sub/feedback_x.md"))

    def test_symlink_escape_from_memory_root_is_denied(self):
        """Test-honesty preclose finding: the escape target must itself be
        NAMED `feedback_*.md`, or this test is denied by the basename check
        alone and never actually exercises the resolved-form CONTAINMENT
        check (`candidate.parent != MEMORY_ROOT`) it claims to pin — a
        mutation that dropped the containment check on the resolved form
        left this test green with a non-`feedback_`-named target."""
        outside_dir = tempfile.TemporaryDirectory()
        self.addCleanup(outside_dir.cleanup)
        outside = Path(outside_dir.name) / "feedback_outside.md"
        outside.write_text("pre-existing\n")
        link = self.memory_root / "feedback_escape_probe.md"
        link.symlink_to(outside)
        self.assertTrue(self.denied(f"echo x > {link}"))

    def test_hardlink_to_the_memory_index_is_denied(self):
        """Preclose finding (silent-bypass/second-run lenses): `.resolve()`
        does not follow hardlinks, so a hardlink named `feedback_*.md`
        pointing at MEMORY.md has no distinguishable path form from a real
        lesson file -- the symlink-retarget defense above does not see it.
        Closed by requiring the relocate SOURCE (here, MEMORY.md itself,
        via `ln`) to already be inside an allowed root."""
        index = self.memory_root / "MEMORY.md"
        index.write_text("# index\n")
        link = self.memory_root / "feedback_hardlink_probe.md"
        self.assertTrue(self.denied(f"ln {index} {link}"))

    def test_mv_of_the_memory_index_onto_a_feedback_name_is_denied(self):
        """Preclose finding: `bash_write_targets` checks only a `mv`/`cp`/
        `install` command's DESTINATION -- the source (here, MEMORY.md
        itself) was never checked, so renaming the shared index onto an
        allowed name destroyed it while looking like a normal lesson
        write. Closed by `lane3_relocate_source_denial`."""
        index = self.memory_root / "MEMORY.md"
        index.write_text("# index\n")
        dest = self.memory_root / "feedback_mv_probe.md"
        self.assertTrue(self.denied(f"mv {index} {dest}"))

    def test_mv_between_two_feedback_names_is_allowed(self):
        """Regression guard: the source-side check must not deny a relocate
        whose source is ALREADY a legitimate lesson file -- only sources
        outside Lane 3's writable roots are denied."""
        src = self.memory_root / "feedback_old_name.md"
        src.write_text("lesson\n")
        dest = self.memory_root / "feedback_new_name.md"
        self.assertFalse(self.denied(f"mv {src} {dest}"))

    def test_mv_target_directory_flag_is_denied(self):
        """Preclose finding: `--target-directory=`/`-t` puts the destination
        in a FLAG value, not the last positional -- `mv --target-directory=X
        MEMORY.md` left only one positional, so both the naive destination
        check and the naive source check saw nothing to inspect at all."""
        index = self.memory_root / "MEMORY.md"
        index.write_text("# index\n")
        self.assertTrue(self.denied(f"mv --target-directory={self.memory_root} {index}"))
        self.assertTrue(self.denied(f"mv -t {self.memory_root} {index}"))

    def test_install_with_separated_mode_flag_is_not_falsely_denied(self):
        """Preclose finding: `install -m 644 a b`'s '644' survived the naive
        `not arg.startswith('-')` filter and was treated as a bogus extra
        source, denying a command that never touches anything outside
        Lane 3's own writable root."""
        src = self.memory_root / "feedback_src.md"
        src.write_text("lesson\n")
        dest = self.memory_root / "feedback_dest.md"
        self.assertFalse(self.denied(f"install -m 644 {src} {dest}"))

    def test_python_os_replace_of_the_memory_index_is_denied(self):
        """Preclose finding: the interpreter surface already recognizes
        os.replace/os.rename/shutil.move/shutil.copy* as writes (existing,
        tested) but checked only the destination -- identical bug to the
        shell-level mv/cp finding, one surface over."""
        index = self.memory_root / "MEMORY.md"
        index.write_text("# index\n")
        dest = self.memory_root / "feedback_py_probe.md"
        self.assertTrue(self.denied(
            f'python3 -c "import os; os.replace(\'{index}\', \'{dest}\')"'))

    def test_python_os_link_of_the_memory_index_is_denied(self):
        """os.link/os.symlink were not recognized by the interpreter regex
        at all before this fix -- the Python-level equivalent of `ln` not
        being a recognized shell verb."""
        index = self.memory_root / "MEMORY.md"
        index.write_text("# index\n")
        dest = self.memory_root / "feedback_py_link_probe.md"
        self.assertTrue(self.denied(
            f'python3 -c "import os; os.link(\'{index}\', \'{dest}\')"'))

    def test_mv_of_the_memory_index_with_a_leading_redirect_is_still_denied(self):
        """Cross-family (Codex) preclose finding: a redirect BEFORE the
        verb's own operands (`mv > /dev/null MEMORY.md feedback_x.md`) was
        outside the scan-stops-at-first-redirect fix's coverage, since that
        fix only handled a TRAILING redirect. Fixed by stripping every
        redirect token+target from anywhere in the arg list, not just
        truncating the scan at the first one found."""
        index = self.memory_root / "MEMORY.md"
        index.write_text("# index\n")
        dest = self.memory_root / "feedback_leading_redirect_probe.md"
        self.assertTrue(self.denied(f"mv > /dev/null {index} {dest}"))

    def test_cp_with_a_trailing_redirect_is_not_falsely_denied(self):
        """Preclose finding: a shell redirect token (`>`, `/dev/null`)
        following a relocate verb's own args was misread as an extra
        relocate SOURCE, denying the ordinary, fully in-bounds pattern
        `cp a b > /dev/null` under LANE=3 -- a real regression, not an
        evasion, since this breaks a common redirect-output pattern."""
        src = self.memory_root / "feedback_src.md"
        src.write_text("lesson\n")
        dest = self.memory_root / "feedback_dest.md"
        self.assertFalse(self.denied(f"cp {src} {dest} > /dev/null"))

    def test_removing_ln_from_the_verb_list_is_caught_by_a_test(self):
        """Test-honesty preclose finding: no prior test pinned `ln`'s
        presence in `bash_write_targets`'s own destination-recognition list
        (as opposed to the separate source-side relocate check) -- a plain
        `ln src dst` with a fully in-bounds, allowed source must still deny
        because `ln`'s DESTINATION is checked too, independent of the
        source-side fix."""
        src = self.memory_root / "feedback_src.md"
        src.write_text("lesson\n")
        dest = self.memory_root / "MEMORY.md"
        self.assertTrue(self.denied(f"ln {src} {dest}"))

    def test_symlink_named_feedback_pointing_at_the_index_is_denied(self):
        """Preclose finding: a `feedback_*.md`-NAMED symlink that resolves
        to MEMORY.md must not inherit legitimacy from its own link name --
        the old check tested `lexical.name` only, never the resolved
        target's own name, so this exact retarget was allowed."""
        index = self.memory_root / "MEMORY.md"
        index.write_text("# index\n")
        link = self.memory_root / "feedback_retarget_probe.md"
        link.symlink_to(index)
        self.assertTrue(self.denied(f"echo x > {link}"))


class TestPayloadSurface(unittest.TestCase):
    """End-to-end through `main()`, which is what the hook actually runs.

    harmonic-forge#455's Lane 3 finding, applied here before the gate has to
    find it again: a permit-case assertion that only checks "no denial came
    back" cannot distinguish an allow from a hook that crashed and printed
    `{}`. `test_the_permit_assertions_are_not_vacuous` is the control — it
    fails if this harness is pointed at anything that always returns `{}`.
    """

    def _run(self, payload: dict, lane: str = "2") -> dict:
        import json
        import os
        import subprocess
        env = dict(os.environ, LANE=lane)
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).parent / "block_lane1_status_claims.py")],
            input=json.dumps(payload), capture_output=True, text=True,
            timeout=30, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout or "{}")

    def setUp(self) -> None:
        import subprocess
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.main = base / "proj"
        self.lane2 = base / "proj-lane2"
        self.main.mkdir(parents=True)
        self.lane2.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.lane2)], check=True)
        # The main checkout is a real git repo too: several assertions below
        # run with cwd INSIDE it, and `resolve_main_checkout_root` fails open
        # when cwd is not in a repo at all -- which would make them pass
        # vacuously.
        subprocess.run(["git", "init", "-q", str(self.main)], check=True)
        self.protected = self.main / ".claude" / "settings.json"
        self.protected.parent.mkdir(parents=True)
        self.protected.write_text("{}\n")

    def _bash(self, command: str) -> dict:
        return self._run({"tool_name": "Bash", "cwd": str(self.lane2),
                          "tool_input": {"command": command}})

    def test_bash_redirect_is_denied_end_to_end(self):
        self.assertTrue(_is_denied(self._bash(f"echo x > {self.protected}")))

    def test_edit_and_write_regression_pair(self):
        """TC3: the original surface must be unchanged."""
        for tool in ("Edit", "Write"):
            with self.subTest(tool=tool):
                result = self._run({"tool_name": tool, "cwd": str(self.lane2),
                                    "tool_input": {"file_path": str(self.protected)}})
                self.assertTrue(_is_denied(result))

    def test_lane3_resume_write_and_memory_index_denial(self):
        import os
        base = self.main.parent
        config = base / "xdg" / "harmonic-forge"
        config.mkdir(parents=True)
        (config / "instance.toml").write_text(f'projects_root = "{base}"\n')
        for folder in ("operator-memory", "testplan"):
            (base / folder).mkdir()
        with unittest.mock.patch.dict(os.environ, XDG_CONFIG_HOME=str(config.parent)):
            for tool in ("Edit", "Write"):
                with self.subTest(tool=tool):
                    payload = {"tool_name": tool, "cwd": str(self.lane2),
                               "tool_input": {"file_path": str(base / "operator-memory" / "MEMORY.md")}}
                    self.assertTrue(_is_denied(self._run(payload, lane="3")))
            payload = {"tool_name": "Write", "cwd": str(self.lane2),
                       "tool_input": {"file_path": str(base / "testplan" / "lane3-resume.md")}}
            self.assertFalse(_is_denied(self._run(payload, lane="3")))

    def test_the_permit_assertions_are_not_vacuous(self):
        """If `block_lane1_status_claims.py` were replaced by a stub printing
        `{}` unconditionally, every permit-case test above would still pass
        and this one would fail. That is the whole point of it."""
        allowed = self._bash("ls -la")
        denied = self._bash(f"echo x > {self.protected}")
        self.assertEqual(allowed, {})
        self.assertNotEqual(denied, {},
                            "the hook is not evaluating commands at all — the "
                            "permit-case results above are meaningless")


class TestBashMatcherIsWired(unittest.TestCase):
    """harmonic-forge#458's second half: this repo's own settings had this
    hook on `Edit|Write` only, so neither the pre-existing transport check nor
    the new write check fired here at all. Asserted against the tracked file in
    this checkout, resolved from the test's location — deterministic, and it
    travels with the diff instead of depending on what is deployed."""

    _OWN = Path(__file__).resolve().parents[2] / ".claude" / "settings.json"

    def test_the_lane_hook_set_carries_it_on_bash_and_edits(self):
        """harmonic-forge#1307: every lane launch carries it, in any project."""
        import json
        hooks = json.loads((self._OWN.parents[1] / "tools" / "lane" / "lane_hooks.json")
                           .read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
        for matcher in ("Bash", "Edit|Write"):
            blocks = [e for e in hooks if e.get("matcher") == matcher]
            self.assertIn("block_lane1_status_claims.py", json.dumps(blocks), matcher)

    def test_bash_matcher_carries_this_hook(self):
        import json
        data = json.loads(self._OWN.read_text(encoding="utf-8"))
        entries = (data.get("hooks") or {}).get("PreToolUse") or []
        bash = [e for e in entries if e.get("matcher") == "Bash"]
        self.assertTrue(bash, f"no Bash PreToolUse matcher in {self._OWN}")
        self.assertIn("block_lane1_status_claims.py", json.dumps(bash),
                      f"block_lane1_status_claims.py not wired for Bash in {self._OWN}")


#: The real command text of every false positive recorded for
#: harmonic-forge#522 — the issue body's six, plus five more this
#: implementation session produced, one of them the probe written to verify
#: the fix. Paired with the operands the command GENUINELY writes to, which
#: is the whole assertion: before the correlated matcher, each of these
#: reported a path the command only mentioned.
_FORGE = "/home/mmangus/harmonic-forge"
_HRSE = "/home/mmangus/Harmonic_Projects/HRSE2"
F522_FALSE_POSITIVES = [
    ("heredoc body + script argument",
     f"cat > /tmp/f.md <<'EOF'\nbody\nEOF\n"
     f"python3 {_HRSE}/scripts/l1_post.py --file /tmp/f.md",
     [("redirect", "/tmp/f.md")]),
    ("a path named in heredoc PROSE",
     "cat > /tmp/f.md <<'EOF'\nsee rules/testing-gate.md\nEOF\n"
     "python3 x.py --file /tmp/f.md",
     [("redirect", "/tmp/f.md")]),
    ("output discarded to /dev/null",
     f"python3 {_FORGE}/tools/memory/context_budget.py >/dev/null 2>&1",
     []),
    ("a path that is only a grep operand",
     f"grep -rn context_budget {_FORGE}/mise.toml && "
     f"python3 {_FORGE}/tools/memory/context_budget.py > /tmp/cb.txt",
     [("redirect", "/tmp/cb.txt")]),
    ("a path inside a markdown table cell",
     "cat > /tmp/f.md <<'EOF'\n| skills/ | x |\nEOF\npython3 x.py",
     [("redirect", "/tmp/f.md")]),
    ("a directory passed to sys.path.insert",
     f"cd /tmp/s && cat > repro.py <<'PYEOF'\nimport sys\n"
     f"sys.path.insert(0, '{_FORGE}/tools/hooks')\nPYEOF\npython3 repro.py",
     []),
    ("a bare `git -C` fetch loop over two checkouts",
     f'for r in {_HRSE} {_FORGE}; do git -C "$r" fetch origin --quiet; done',
     []),
    ("`python3 -c` that only prints",
     'cd /tmp/hrse2-1715-impl && python3 -c "print(1)"',
     []),
    ("the probe written to verify THIS fix",
     'cd /tmp/forge-522-impl && python3 - <<PY\nimport sys\n'
     'sys.path.insert(0, "tools/hooks")\nPY',
     []),
]


class TestF522RealCommandShapes(unittest.TestCase):
    """harmonic-forge#522, AC1 — the real command text, verbatim.

    Deliberately at the matcher seam rather than through `decision()`: these
    commands name real paths on the operator's machine, and running them
    through the git-state predicates would make the assertion depend on which
    branch `~/harmonic-forge` happens to have checked out. What the issue
    actually claims is falsifiable without any of that — the matcher reported
    operands the command never writes to.

    Two of the eleven recorded occurrences are NOT here: the `sed -i` and
    `cat >>` shapes inside a `/tmp/<repo>-<issue>-impl` worktree. Those carry a
    genuine relative write target and were misjudged by `cd`-tracking, not by
    this matcher — harmonic-forge#529, filed separately and explicitly out of
    scope here. Asserting them allowed would be asserting a fix this change
    does not make.
    """

    def test_operands_are_exactly_what_the_command_writes(self):
        for name, command, expected in F522_FALSE_POSITIVES:
            with self.subTest(shape=name):
                self.assertEqual(m.interpreter_write_pairs(command), expected)

    def test_no_operand_lands_in_a_protected_checkout(self):
        """The property the individual expectations above are instances of."""
        for name, command, _expected in F522_FALSE_POSITIVES:
            with self.subTest(shape=name):
                leaked = [op for _c, op in m.interpreter_write_pairs(command)
                          if "harmonic-forge" in op or "Harmonic_Projects" in op]
                self.assertEqual(leaked, [])


class TestF522OperandIsNamed(_BashWriteSurface):
    """AC3 — a denial names the operand the command genuinely writes to, and
    names the construct that writes it."""

    def test_denial_names_the_matched_operand_and_construct(self):
        for body, label in (
            (f"open('{self.protected}','w').write('x')", "`open("),
            (f"Path('{self.protected}').write_text('x')", "write_text"),
            (f"os.replace('/tmp/a', '{self.protected}')", "os.replace"),
        ):
            with self.subTest(body=body):
                result = m.decision(f'python3 -c "{body}"', self.lane2)
                reason = result["hookSpecificOutput"]["permissionDecisionReason"]
                self.assertIn(str(self.protected), reason)
                self.assertIn(label, reason)
                self.assertNotIn("an interpreter one-liner", reason)


class TestF522BranchAdvice(unittest.TestCase):
    """AC-scope item 4 — `Branch first` only when branching is the fix.

    Two of the recorded occurrences told a Lane 2 session sitting in its own
    correctly-scoped impl worktree to branch. There was nothing to branch: the
    session was already where it belonged, and the write reached into a
    different checkout entirely.
    """

    def setUp(self) -> None:
        import subprocess
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.here = base / "impl"
        self.other = base / "other"
        for root in (self.here, self.other):
            root.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
        self.target = self.other / "tracked.md"
        self.target.write_text("x\n")

    def test_same_checkout_still_says_branch_first(self):
        advice = m.branch_advice(str(self.here / "f.md"), self.here)
        self.assertIn("Branch first", advice)

    def test_reaching_into_another_checkout_does_not_say_branch(self):
        advice = m.branch_advice(str(self.target), self.here)
        self.assertNotIn("Branch first", advice)
        self.assertIn(str(self.here), advice)
        self.assertIn(str(self.other), advice)

    def test_unresolvable_path_falls_back_to_branch_first(self):
        """Fails open in the same direction as every other guard here."""
        self.assertIn("Branch first", m.branch_advice("\0bad", self.here))


class TestF529DirectoryChangeRecognition(unittest.TestCase):
    """harmonic-forge#529 — which directory changes the guard can see.

    Pure parsing; no git, no filesystem. The five shapes below were measured
    live as false negatives: each changes directory and the old check saw none
    of them, so a relative write target afterwards resolved against the
    session's own worktree and passed.
    """

    def test_pushd_is_a_directory_change(self):
        self.assertEqual(m.directory_change(["pushd", "/tmp/x"]), ("/tmp/x", True))

    def test_flags_do_not_hide_the_change(self):
        """`cd -P <dir>` made the segment three tokens; the old check required
        exactly two and dropped the whole change. It failed in the dangerous
        direction — a flag made the guard blind while the command still ran."""
        for flag in ("-P", "-L", "-e", "-@"):
            with self.subTest(flag=flag):
                self.assertEqual(m.directory_change(["cd", flag, "/tmp/x"]),
                                 ("/tmp/x", True))

    def test_compound_keywords_do_not_hide_the_change(self):
        """A loop body arrives as `['do', 'cd', ...]` — the verb is not
        token 0."""
        self.assertEqual(m.directory_change(["do", "cd", "/tmp/x"]),
                         ("/tmp/x", True))

    def test_dynamic_targets_are_unresolvable_not_absent(self):
        for token in ("$D", '"$d"', "`pwd`"):
            with self.subTest(token=token):
                self.assertEqual(m.directory_change(["cd", token]), (None, False))

    def test_bare_forms_are_unresolvable(self):
        """Bare `cd` goes to $HOME and bare `pushd` swaps the stack. Both are
        real changes to a directory this guard cannot name."""
        self.assertEqual(m.directory_change(["cd"]), (None, False))
        self.assertEqual(m.directory_change(["pushd"]), (None, False))

    def test_non_directory_commands_are_not_changes(self):
        self.assertIsNone(m.directory_change(["cat", "x"]))
        self.assertIsNone(m.directory_change([]))

    def test_nested_shell_script_is_extracted_and_reparsed(self):
        segment = ["bash", "-c", "cd /tmp/x && cat > y.txt"]
        script = m.nested_shell_script(segment)
        self.assertEqual(script, "cd /tmp/x && cat > y.txt")
        self.assertIn("y.txt", m.nested_shell_write_targets(script))

    def test_a_plain_command_is_not_a_nested_shell(self):
        self.assertIsNone(m.nested_shell_script(["cat", "x"]))
        self.assertIsNone(m.nested_shell_script(["bash", "script.sh"]))


class TestF529UnresolvedCwdFailsLoud(_BashWriteSurface):
    """harmonic-forge#529, ratified — fail loud, not open.

    When the guard cannot follow a directory change, a relative write target
    lands somewhere unknown. Resolving it against a directory the command has
    already left is a guess, and the guess permits the write.
    """

    def test_relative_write_after_a_variable_cd_is_denied(self):
        # harmonic-forge#1116: a same-command literal assignment now resolves,
        # so the variable here is the outer shell's, which stays unknown.
        self.assertTrue(self.denied('cd "$D" && cat > out.txt'))

    def test_relative_write_in_a_loop_body_is_denied(self):
        self.assertTrue(self.denied(
            'for d in /tmp/a /tmp/b; do cd "$d" && cat > out.txt; done'))

    def test_relative_write_inside_a_nested_shell_cd_is_denied(self):
        """The nested script is ONE token to the outer pass, so its redirect is
        never a separate token and nothing was there to check."""
        self.assertTrue(self.denied('bash -c "cd /tmp/x && cat > out.txt"'))

    def test_absolute_targets_survive_an_unresolved_change(self):
        """The required negative. An unresolved directory says nothing about a
        path that does not depend on cwd — denying these would break every
        `> /tmp/...` inside a sweep loop."""
        self.assertFalse(self.denied(
            'for d in /tmp/a /tmp/b; do cd "$d" && echo x > /tmp/out.txt; done'))
        self.assertFalse(self.denied('for d in /tmp/a; do cd "$d" && ls > /dev/null; done'))

    def test_reads_after_an_unresolved_change_are_unaffected(self):
        self.assertFalse(self.denied('D=/tmp/x; cd "$D" && grep -rn foo .'))

    def test_a_resolvable_change_is_followed_not_denied(self):
        """`pushd` and `cd -P` are now followed, so they resolve normally
        rather than tripping the unresolved rule."""
        self.assertFalse(self.denied("pushd /tmp/x && cat > out.txt"))
        self.assertFalse(self.denied("cd -P /tmp/x && cat > out.txt"))


class TestF529ImplWorktreeIsNotTheMainCheckout(unittest.TestCase):
    """harmonic-forge#529 AC5 — the live blocker.

    `resolve_main_checkout_root` stripped a `-lane<N>` suffix and returned the
    basename otherwise, so a `/tmp/<repo>-<issue>-impl` worktree was reported
    as its own main checkout and every Lane 2 shell write inside the very
    worktree the protocol requires was denied.
    """

    def setUp(self) -> None:
        import os
        import subprocess
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.main = base / "proj"
        self.main.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.main)], check=True)
        (self.main / "tracked.md").write_text("x\n")
        subprocess.run(["git", "-C", str(self.main), "add", "tracked.md"], check=True)
        subprocess.run(["git", "-C", str(self.main), "-c", "user.email=t@t",
                        "-c", "user.name=t", "commit", "-qm", "seed"], check=True)
        self.impl = base / "proj-42-impl"
        subprocess.run(["git", "-C", str(self.main), "worktree", "add", "-q",
                        "-b", "work", str(self.impl)], check=True)
        patcher = unittest.mock.patch.dict(os.environ, {"LANE": "2"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_impl_worktree_is_not_reported_as_the_main_checkout(self):
        roots = m.protected_checkout_roots(self.impl)
        self.assertEqual(roots, [self.main])
        self.assertNotIn(self.impl, roots)

    def test_a_write_inside_the_impl_worktree_is_allowed(self):
        self.assertFalse(m.lane2_write_in_main_checkout("tracked.md", self.impl))
        self.assertFalse(m.lane2_write_in_main_checkout(
            str(self.impl / "tracked.md"), self.impl))

    def test_a_write_reaching_into_the_main_checkout_is_still_denied(self):
        self.assertTrue(m.lane2_write_in_main_checkout(
            str(self.main / "tracked.md"), self.impl))

    def test_the_main_checkout_protects_itself(self):
        self.assertEqual(m.protected_checkout_roots(self.main), [self.main])

    def test_the_lane_suffix_convention_still_protects_a_sibling_clone(self):
        """Not redundant with the git-derived root: a lane worktree set up as
        an independent clone has its own `.git`, so git reports it as its own
        main tree and only the naming convention links the two."""
        import subprocess
        sibling = self.main.parent / "proj-lane2"
        sibling.mkdir()
        subprocess.run(["git", "init", "-q", str(sibling)], check=True)
        self.assertIn(self.main, m.protected_checkout_roots(sibling))


class _F1116Fixture(unittest.TestCase):
    """harmonic-forge#1116 fixture: a protected checkout (`main`, a tracked
    file), an untracked scratch dir beside it, and HOME pinned to their common
    parent so `~/proj` and `~/scratch` name them. LANE and the session id are
    pinned per test, so nothing depends on the launching session's own
    environment."""

    LANE: str | None = None

    def setUp(self) -> None:
        import os
        import subprocess
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.main = self.base / "proj"
        self.scratch = self.base / "scratch"
        self.scratch.mkdir()
        (self.scratch / "sub").mkdir()
        self.main.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.main)], check=True)
        (self.main / "tracked.md").write_text("x\n")
        subprocess.run(["git", "-C", str(self.main), "add", "tracked.md"], check=True)
        subprocess.run(["git", "-C", str(self.main), "-c", "user.email=t@t",
                        "-c", "user.name=t", "commit", "-qm", "seed"], check=True)
        env = {"HOME": str(self.base)}
        patcher = unittest.mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("LANE", "CLAUDE_CODE_SESSION_ID", "TMPDIR"):
            os.environ.pop(name, None)
        if self.LANE is not None:
            os.environ["LANE"] = self.LANE

    def fill(self, command: str) -> str:
        return (command.replace("{MAIN}", str(self.main))
                .replace("{SCRATCH}", str(self.scratch))
                .replace("{TMP}", tempfile.gettempdir()))

    def reason(self, command: str) -> str | None:
        result = m.decision(self.fill(command), self.scratch)
        if not _is_denied(result):
            return None
        return result["hookSpecificOutput"]["permissionDecisionReason"]

    def assertAllowed(self, command: str) -> None:
        self.assertIsNone(self.reason(command), command)

    def assertUnresolved(self, command: str, variable: str | None = None) -> None:
        reason = self.reason(command)
        self.assertIsNotNone(reason, command)
        self.assertIn("cannot resolve statically", reason)
        if variable is not None:
            self.assertIn(f"`${variable}`", reason)
            self.assertIn("Pass an absolute path for the write target", reason)

    def assertProtected(self, command: str) -> str:
        reason = self.reason(command)
        self.assertIsNotNone(reason, command)
        self.assertNotIn("cannot resolve statically", reason)
        return reason


class TestF1116SameCommandVariables(_F1116Fixture):
    """harmonic-forge#1116 AC1, AC2, AC3 (dropped) and AC4 — the reforged
    allow-list: one flat `&&`/`;` chain, only `NAME=/abs` assignments before
    a single `cd $NAME`, `&&` only after it."""

    # AC1
    def test_ac1_literal_assignment_resolves(self):
        self.assertAllowed("w={SCRATCH} && cd $w && echo x > f")
        self.assertAllowed("w={SCRATCH}; cd $w && echo x > f")

    def test_ac1_export_and_quoted_operand_resolve(self):
        self.assertAllowed('export w={SCRATCH}; cd "$w" && echo x > f')
        self.assertAllowed('export w={SCRATCH} && cd ${w} && echo x >> f')

    def test_ac1_tilde_home_and_suffix_resolve(self):
        self.assertAllowed("w=~/scratch; cd $w/sub && echo > f")
        self.assertAllowed('w=$HOME/scratch; cd "$w" && echo > f')
        self.assertAllowed("w=${HOME}/scratch; cd $w && echo > f")

    def test_ac1_chained_assignment_resolves(self):
        self.assertAllowed("b={SCRATCH}; w=$b/sub; cd ${w} && echo > f")
        self.assertAllowed("b={SCRATCH}; w=${b}/sub; cd $w && echo > f")

    def test_ac1_allowlist_single_parse(self):
        parsed = m.allowlisted_variable_cd("w=/a/b && cd $w/x && echo y > f")
        self.assertEqual(parsed.variables, {"w": "/a/b"})
        self.assertEqual(parsed.cd_index, 1)
        self.assertEqual(parsed.target, "/a/b/x")
        self.assertEqual(parsed.segments,
                         [["w=/a/b"], ["cd", "$w/x"], ["echo", "y", ">", "f"]])
        self.assertIsNone(m.allowlisted_variable_cd("cd $w && x"))
        self.assertIsNone(m.allowlisted_variable_cd("w=/a; cd /a && x"))

    def test_ac1_directory_change_never_substitutes(self):
        self.assertEqual(m.directory_change(["cd", "$w"]), (None, False))
        self.assertEqual(m.directory_change(["cd", "${w}/x"]), (None, False))

    def test_reforge_dir_word_count_is_over_tokens(self):
        self.assertEqual(m._allowlist_dir_word_count(
            [["w=/a"], ["cd", "$w"], ["time", "cd", "/b"]]), 2)
        self.assertEqual(m._allowlist_dir_word_count(
            [["w=/a"], ["cd", "$w"], ["echo", "cd$IFS/b"]]), 1)

    def test_ac1_every_other_shape_stays_unresolved(self):
        for command in (
            # not one flat && / ; chain
            "w={SCRATCH}\ncd $w && echo > f",
            "w={SCRATCH}; cd $w || echo > f",
            "w={SCRATCH}; cd $w && echo x | tee f",
            "w={SCRATCH}; cd $w && echo x > f &",
            "w={SCRATCH}; cd $w && echo x > f 2>&1",
            "w={SCRATCH}; cd $w && (echo x > f)",
            "w={SCRATCH}; cd $w && { echo x > f; }",
            "if true; then w={SCRATCH}; fi; cd $w && echo > f",
            "w={SCRATCH}; cd $w && echo $(date) > f",
            "w={SCRATCH}; cd $w && echo `date` > f",
            "w={SCRATCH}; cd $w && cat <(true) > f",
            "w={SCRATCH}; cd $w && cat <<EOF > f",
            "w={SCRATCH}; cd $w && echo x \\\n > f",
            # something other than an assignment before the cd
            "mkdir -p {SCRATCH}; w={SCRATCH}; cd $w && echo > f",
            "w={SCRATCH}; true; cd $w && echo > f",
            "w={SCRATCH} true; cd $w && echo > f",
            # canonical alphabet (sticky-wicket REFORGE): `"` only as a
            # whole `"$name"` token, so quoted values and `"${name}"` refuse
            'export w="{SCRATCH}" && cd "${w}" && echo x > f',
            'w="{SCRATCH}"; cd $w && echo > f',
            'w={SCRATCH}; cd "$w/sub" && echo > f',
            "w={SCRATCH};\tcd $w && echo > f",
            "export\tw={SCRATCH}; cd $w && echo > f",
            "w={SCRATCH}; cd $w && echo x>f",
            "w={SCRATCH}>x; cd $w && echo > f",
            "w={SCRATCH}; cd $w > f && echo > f",
            # name and value rules
            "PWD={SCRATCH}; cd $PWD && echo > f",
            "w={SCRATCH}; w={SCRATCH}; cd $w && echo > f",
            "w=.; cd $w && echo > f",
            "w=rel/dir; cd $w && echo > f",
            "w='{SCRATCH}'; cd $w && echo > f",
            'w="~/scratch"; cd $w && echo > f',
            "w={SCRATCH}/*; cd $w && echo > f",
            "w=$x/sub; cd $w && echo > f",
            "w=$(pwd); cd $w && echo > f",
            # operand rules
            "w={SCRATCH}; cd '$w' && echo > f",
            "w={SCRATCH}; cd $w* && echo > f",
            "w={SCRATCH}; cd -P $w && echo > f",
            # exactly one directory change, && after it
            "w={SCRATCH}; cd $w; echo > f",
            "w={SCRATCH}; cd $w && echo > f; echo > g",
            "w={SCRATCH}; cd $w && cd sub && echo > f",
            "w={SCRATCH}; pushd $w && echo > f",
            "w={SCRATCH}; cd $w && popd && echo > f",
            # NAME appears nowhere else
            "w={SCRATCH}; cd $w && w={MAIN} && echo > f",
            "w={SCRATCH}; cd $w && echo w > f",
        ):
            with self.subTest(command=command):
                self.assertUnresolved(command, None)

    # AC2
    def test_ac2_variable_into_main_checkout_denies_as_protected(self):
        reason = self.assertProtected("w={MAIN}; cd $w && echo x > tracked.md")
        self.assertIn("tracked file", reason)

    def test_ac2_tilde_into_main_checkout_denies_as_protected(self):
        self.assertProtected("w=~/proj; cd $w && echo x > tracked.md")
        self.assertProtected("w={SCRATCH}/..; cd $w/proj && echo x > tracked.md")

    # AC3 (dropped): mktemp is never resolved.
    def test_ac3_mktemp_stays_unresolved(self):
        for command in (
            "t=$(mktemp -d); cd $t && echo > f",
            't="$(mktemp -d)"; cd "$t" && echo > f',
            "t=$(mktemp -d -t x.XXXX) && cd $t && echo > f",
        ):
            with self.subTest(command=command):
                self.assertUnresolved(command, "t")

    # AC4
    def test_ac4_outer_shell_variable_names_it(self):
        self.assertUnresolved("cd $W && echo > f", "W")
        self.assertUnresolved('cd "${W}/sub" && echo > f', "W")

    def test_ac4_unresolved_same_command_variable_names_it(self):
        self.assertUnresolved("W={SCRATCH}; cd $W; echo > f", "W")

    def test_ac4_message_keeps_existing_guidance(self):
        reason = self.reason("cd $W && echo > f")
        self.assertIn("Pass an absolute path for the write target", reason)
        self.assertIn("harmonic-forge#529", reason)

    def test_ac4_poison_verb_lists_are_gone(self):
        for name in ("POISON_VERBS", "NAME_SETTING_VERBS", "mktemp_substitution",
                     "same_command_assignments"):
            self.assertFalse(hasattr(m, name), name)


class TestF1116Lane2(_F1116Fixture):
    LANE = "2"

    def test_ac2_lane2_variable_into_main_checkout_is_the_lane2_denial(self):
        reason = self.assertProtected("w={MAIN}; cd $w && echo x > new.md")
        self.assertIn("LANE=2", reason)


class TestF1116CorpusRegression(_F1116Fixture):
    """harmonic-forge#1116 AC5 — the synthetic regression corpus, re-measured
    under the canonical-alphabet allow-list: 32 of 68 resolve (ceiling 60).
    Double-quoted VALUEs and `"${name}"` operands refuse since the REFORGE."""

    RESOLVED = 32

    def test_ac5_corpus(self):
        import json
        fixture = Path(__file__).parent / "fixtures" / "f1116_cwd_corpus.json"
        rows = json.loads(fixture.read_text())["rows"]
        self.assertEqual(len(rows), 68)
        resolved = 0
        for row in rows:
            reason = self.reason(row["command"])
            if reason is None or "cannot resolve statically" not in reason:
                resolved += 1
            with self.subTest(command=row["command"]):
                if row["expect"] == "allow":
                    self.assertIsNone(reason)
                elif row["expect"] == "deny-protected":
                    self.assertIsNotNone(reason)
                    self.assertNotIn("cannot resolve statically", reason)
                else:
                    self.assertIsNotNone(reason)
                    self.assertIn("cannot resolve statically", reason)
        self.assertEqual(resolved, self.RESOLVED)
        self.assertLessEqual(resolved, 60)
        for row in rows:
            if row["shape"] == "mktemp":
                self.assertEqual(row["expect"], "deny-unresolved")


class TestF1116AttackShapes(_F1116Fixture):
    """harmonic-forge#1116 AC6: every preclose pass-1 and pass-2 survivor, and
    the first design's two AC6 shapes, must deny (never allowed). Run with
    cwd = the protected checkout, so a skipped or failed cd lands there."""

    def reason(self, command: str) -> str | None:
        result = m.decision(self.fill(command), self.main)
        if not _is_denied(result):
            return None
        return result["hookSpecificOutput"]["permissionDecisionReason"]

    def assertDenied(self, command: str) -> None:
        self.assertIsNotNone(self.reason(command), command)

    def test_p1_s1_quote_split_name(self):
        self.assertDenied('wx={SCRATCH}; declare w""x={MAIN}; cd $wx && echo x > README.md')
        self.assertDenied('wx={SCRATCH}; read w""x; cd $wx && echo x > README.md')

    def test_p1_s2_operator_continued_by_newline(self):
        for operator in ("&&", "||", "|"):
            with self.subTest(operator=operator):
                self.assertDenied("false " + operator
                                  + "\nw={SCRATCH}; cd $w{MAIN} && echo x > tracked.md")

    def test_p1_s3_eval_through_a_variable(self):
        self.assertDenied("w={SCRATCH}; e=eval; $e \"$(printf '\\x77')={MAIN}\"; "
                          "cd $w && echo x > tracked.md")

    def test_p1_s4_function_shadows_mktemp(self):
        self.assertDenied("mktemp() { echo {MAIN}; }; t=$(mktemp -d); cd $t && echo x > tracked.md")

    def test_p2_s1_alias_and_path_shadow_mktemp(self):
        self.assertDenied("shopt -s expand_aliases\nalias mktemp='echo {MAIN}'\n"
                          "t=$(mktemp -d); cd $t && echo x > tracked.md")
        self.assertDenied("PATH={SCRATCH}:$PATH; t=$(mktemp -d); cd $t && echo x > tracked.md")

    def test_p2_s2_cd_dash_and_popd_return(self):
        self.assertDenied("w={SCRATCH}; cd $w && cd - && echo x > tracked.md")
        self.assertDenied("w={SCRATCH}; pushd $w; popd; echo x > tracked.md")

    def test_p2_s3_failed_cd_then_semicolon(self):
        self.assertDenied("w=/nonexistent-f1116; cd $w; echo x > tracked.md")
        self.assertDenied('t=$(mktemp -d); cd "$t"; echo x > tracked.md')

    def test_p2_s4_escaped_operand(self):
        self.assertDenied("w={SCRATCH}; mkdir -p '$w' && cd '$w/..' && echo x > tracked.md")
        self.assertDenied("w={SCRATCH}; cd \\$w && echo x > tracked.md")

    def test_p2_s5_nameref_from_runtime_name(self):
        self.assertDenied("w={SCRATCH}; declare -n n=$(printf '\\x77'); n={MAIN}; "
                          "cd $w && echo x > README.md")

    def test_p2_s6_cd_in_subshell_or_pipeline(self):
        self.assertDenied("w={SCRATCH}; (cd $w); echo x > README.md")
        self.assertDenied("w={SCRATCH}; cd $w | cat; echo x > README.md")

    # Sticky-wicket PATCH: the name slot is the positive `[a-z][a-z0-9_]*`;
    # bash's special/dynamic variables (open set) never match it.
    def test_name_dirstack_refused(self):
        self.assertIsNone(m.allowlisted_variable_cd("DIRSTACK=/var/tmp; cd $DIRSTACK && x"))
        self.assertDenied("DIRSTACK=/var/tmp; cd $DIRSTACK && echo x > CLAUDE.md")

    def test_name_funcname_refused(self):
        self.assertIsNone(m.allowlisted_variable_cd("FUNCNAME=/tmp/zz && cd $FUNCNAME && x"))
        self.assertDenied("FUNCNAME=/tmp/zz && cd $FUNCNAME && echo x > README.md")

    def test_name_ppid_refused(self):
        self.assertIsNone(m.allowlisted_variable_cd("PPID=/tmp; cd $PPID && x"))
        self.assertDenied("PPID=/tmp; cd $PPID && echo x > README.md")

    def test_name_uppercase_ordinary_refused(self):
        self.assertIsNone(m.allowlisted_variable_cd("W=/tmp; cd $W && x"))
        self.assertDenied("W=/tmp; cd $W && echo x > README.md")

    def test_name_underscore_and_mixed_case_refused(self):
        for command in ("_=/tmp; cd $_ && x", "_w=/tmp; cd $_w && x",
                        "wX=/tmp; cd $wX && x", "RANDOM=/tmp; cd ${RANDOM} && x",
                        "w=/tmp; cd $W && x"):
            with self.subTest(command=command):
                self.assertIsNone(m.allowlisted_variable_cd(command))

    def test_name_lowercase_still_resolves(self):
        self.assertEqual(
            m.allowlisted_variable_cd("w=/tmp/x; cd $w && echo x > out.txt").variables,
            {"w": "/tmp/x"})
        result = m.decision("w=/tmp/x; cd $w && echo x > out.txt", self.main)
        self.assertFalse(_is_denied(result))

    # Reforge pass 2 survivors and the pre-existing `cd$IFS` slip: each
    # must deny with cwd = the protected checkout.
    def test_p3_s1_formfeed_after_export(self):
        for ws in ("\f", "\v", "\t"):
            with self.subTest(ws=ws):
                command = f"export{ws}w={{SCRATCH}}; cd $w && echo x > README.md"
                self.assertIsNone(m.allowlisted_variable_cd(self.fill(command)))
                self.assertDenied(command)

    def test_p3_s2_quote_concatenated_cd_after_the_cd(self):
        for command in (
            "w={SCRATCH}; cd $w && builtin c''d {MAIN} && echo x > tracked.md",
            "w={SCRATCH}; cd $w && eval c''d {MAIN} && echo x > tracked.md",
            'w={SCRATCH}; cd $w && builtin "c"d {MAIN} && echo x > tracked.md',
            "w={SCRATCH}; cd $w && builtin c\\d {MAIN} && echo x > tracked.md",
        ):
            with self.subTest(command=command):
                self.assertIsNone(m.allowlisted_variable_cd(self.fill(command)))
                self.assertDenied(command)

    def test_p3_cd_ifs_path(self):
        self.assertDenied("w={SCRATCH}; cd $w && cd$IFS{MAIN} && echo x > tracked.md")
        self.assertDenied("w={SCRATCH}; cd$IFS$w && echo x > tracked.md")

    def test_reforge_gate_rejects_backtick_redirect_target(self):
        self.assertDenied("w={SCRATCH}; cd $w && echo x > `printf {MAIN}/tracked.md`")

    def test_reforge_dispatch_word_after_the_cd(self):
        for word in ("source", "builtin", "command", "eval", "exec", "env",
                     "xargs", "bash", "sh", "time", "coproc"):
            with self.subTest(word=word):
                command = f"w={{SCRATCH}}; cd $w && {word} s.sh && echo x > tracked.md"
                self.assertIsNone(m.allowlisted_variable_cd(self.fill(command)))
                self.assertDenied(command)

    def test_reforge_no_dollar_after_the_cd(self):
        self.assertDenied("w={SCRATCH}; cd $w && echo x > $HOME/proj/tracked.md")
        self.assertIsNone(m.allowlisted_variable_cd("w=/a; cd $w && echo x > ~/f"))
        self.assertIsNone(m.allowlisted_variable_cd("w=/a; cd $w && echo x > ~-/f"))

    def test_first_ac6_a_mktemp_lookalike(self):
        self.assertDenied("t=$(mktemp -d >&2; echo {MAIN}); cd $t && echo > tracked.md")

    def test_first_ac6_b_conditional_reassignment(self):
        self.assertDenied('w={MAIN}; [ -n "$x" ] && w={SCRATCH}; cd $w && echo > tracked.md')


class TestF1262SessionRootsAndTighten(_F1116Fixture):
    """harmonic-forge#1262, as reforged: nothing here relaxes a denial. The
    session's protected roots survive a followed `cd`, and under LANE=2/3 a
    leading `$name` target is also checked at every literal value of that name."""

    def setUp(self) -> None:
        import subprocess
        super().setUp()
        self.impl = self.base / "proj-42-impl"
        subprocess.run(["git", "-C", str(self.main), "worktree", "add", "-q",
                        "-b", "work", str(self.impl)], check=True)

    def decide(self, lane: str | None, cwd: Path, command: str) -> str | None:
        import os
        environ = dict(os.environ)
        environ.pop("LANE", None)
        if lane is not None:
            environ["LANE"] = lane
        with unittest.mock.patch.dict(os.environ, environ, clear=True):
            result = m.decision(self.fill(command), cwd)
        if not _is_denied(result):
            return None
        return result["hookSpecificOutput"]["permissionDecisionReason"]

    def assertRow(self, lane: str | None, cwd: Path, command: str, denied: bool) -> None:
        reason = self.decide(lane, cwd, command)
        self.assertEqual(reason is not None, denied, f"{command!r} from {cwd}: {reason}")

    # --- sticky-wicket PATCH on pass 2 ----------------------------------------

    def test_a_non_literal_reassignment_clears_the_value(self):
        self.assertRow("2", self.impl, "s={MAIN}; s=$(mktemp -d); echo hi > $s/out", False)

    def test_a_write_before_the_later_value_is_still_denied(self):
        self.assertRow("2", self.impl, "s={MAIN}; echo hi > $s/x; s=/tmp/zz", True)

    def test_a_command_prefix_assignment_does_not_replace_the_value(self):
        self.assertRow("2", self.impl, "s={MAIN}; s=/tmp/a cmd > $s/backend/x.py", True)

    def test_read_only_rows_stay_allowed_with_an_assignment_present(self):
        for tail in ("grep -n '=>$' f", "awk '$1>$2' f", "sed -i -e 's/ *$//' f"):
            with self.subTest(tail=tail):
                self.assertRow("2", self.impl, "s={MAIN}; " + tail, False)

    def test_session_roots_survive_an_allow_listed_cd(self):
        self.assertRow("2", self.main, "s=/tmp/zz; cd $s; echo hi > {MAIN}/backend/x.py", True)

    def test_a_tilde_target_is_anchored_after_a_followed_cd(self):
        import os
        with unittest.mock.patch.dict(os.environ, {"HOME": str(self.main.parent)}):
            self.assertRow("2", self.main, f"cd /tmp; echo hi > ~/{self.main.name}/backend/x.py", True)

    def test_a_value_longer_than_a_path_is_not_read_and_cannot_crash_the_hook(self):
        value = "/" + "a" * 140_000
        self.assertEqual(m.segment_assignments([f"s={value}"]), {})
        self.assertEqual(m.segment_assignments(["s=/" + "a" * 4095]), {"s": "/" + "a" * 4095})
        self.assertEqual(m.segment_assignments(["s=/" + "a" * 4096]), {})
        self.assertRow("2", self.impl, f"s={value}; echo hi > $s/out", False)

    def test_the_denial_names_the_variable_and_gives_no_advice_that_does_not_clear(self):
        reason = self.decide("2", self.impl, "s=/tmp/zz; cd $s/sub; echo hi > $s/out.py") or ""
        self.assertIn("The variable `$s` could not be resolved. ", reason)
        self.assertNotIn("assign it to a literal", reason)

    # --- session roots -------------------------------------------------------

    def test_a_protected_write_stays_denied(self):  # row 8: deny on 9a923ab
        self.assertRow("2", self.main, "echo hi > {MAIN}/backend/x.py", True)

    def test_a_followed_cd_keeps_the_session_roots(self):  # rows 11, 12: allow on 9a923ab
        for command in ("cd /tmp; echo hi > {MAIN}/backend/x.py", "cd /tmp; tee {MAIN}/backend/x.py"):
            with self.subTest(command=command):
                self.assertIn("writes into the main checkout", self.decide("2", self.main, command) or "")

    def test_a_followed_cd_keeps_the_session_roots_for_an_interpreter_write(self):
        self.assertIn("writes into the main checkout", self.decide(
            "2", self.main, "cd /tmp; python3 -c \"open('{MAIN}/backend/x.py','w')\"") or "")

    def test_the_session_roots_also_hold_from_a_worktree(self):
        self.assertRow("2", self.impl, "cd /tmp; echo hi > {MAIN}/backend/x.py", True)

    def test_a_write_outside_every_root_stays_allowed(self):  # row 13: allow on 9a923ab
        self.assertRow("2", self.impl, "cd {SCRATCH}; echo hi > {SCRATCH}/x", False)
        self.assertRow("2", self.impl, "echo hi > f.txt", False)

    def test_a_relative_target_lands_in_the_followed_cwd_not_the_session(self):
        """Read against the session cwd this would be a false denial from main."""
        self.assertRow("2", self.main, "cd {SCRATCH}; echo hi > out.txt", False)
        self.assertRow("2", self.main, "cd {SCRATCH}/sub; echo hi > ../out.txt", False)
        self.assertRow("2", self.scratch, "cd {MAIN}; echo hi > out.txt", True)

    # --- tighten -------------------------------------------------------------

    def test_a_variable_into_a_protected_path_is_denied_in_both_letter_cases(self):  # AC2
        for name in ("s", "S"):
            for cwd, prefix in ((self.main, f"{name}={{MAIN}}; cd /tmp; "), (self.impl, f"{name}={{MAIN}}; ")):
                command = prefix + f"echo hi > ${name}/backend/x.py"
                with self.subTest(command=command):
                    self.assertIn("writes into the main checkout", self.decide("2", cwd, command) or "")

    def test_a_variable_into_a_protected_path_is_denied_under_lane3_in_both_letter_cases(self):  # AC2
        """From the testplan, where only the check at the value can deny it; from
        an impl worktree the Lane 3 rule denies any relative-looking target anyway."""
        import os
        plan = self.scratch / "testplan"
        plan.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(plan)
        with unittest.mock.patch.object(m, "TESTPLAN_ROOT", plan):
            for name in ("s", "S"):
                for prefix in (f"{name}={{MAIN}}; cd /tmp; ", f"{name}={{MAIN}}; "):
                    command = prefix + f"echo hi > ${name}/backend/x.py"
                    with self.subTest(command=command):
                        self.assertIn("outside its two allowed roots", self.decide("3", plan, command) or "")
                        self.assertRow("3", self.impl, command, True)

    def test_every_write_form_of_the_variable_is_checked(self):
        for command in ("s={MAIN}; echo hi > ${s}/backend/x.py", 's={MAIN}; echo hi > "$s/backend/x.py"',
                        's="{MAIN}"; echo hi > $s/backend/x.py', "s='{MAIN}'; echo hi > $s/backend/x.py",
                        "s={MAIN}; echo hi >> $s/backend/x.py", "s={MAIN}; echo hi | tee $s/backend/x.py",
                        "s={MAIN}; cp /tmp/a $s/backend/x.py", "export s={MAIN}; echo hi > $s/backend/x.py",
                        "s={SCRATCH}; s={MAIN}; echo hi > $s/backend/x.py", "s={MAIN}\necho hi > $s/backend/x.py"):
            with self.subTest(command=command):
                self.assertRow("2", self.impl, command, True)

    def test_the_interpreter_arm_is_checked_too(self):
        self.assertIn("writes into the main checkout", self.decide(
            "2", self.impl, "s={MAIN}; python3 -c \"open('$s/backend/x.py','w')\"") or "")

    def test_lane3_is_denied_from_the_testplan_where_its_own_rule_would_not_be(self):
        """From inside the testplan a relative-looking `$s/x` reads as a testplan
        path, so only the check at the value denies it. The same command with a
        testplan value stays allowed."""
        import os
        plan = self.scratch / "testplan"
        plan.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(plan)  # the Lane 3 rule resolves a relative path from the hook's own cwd
        with unittest.mock.patch.object(m, "TESTPLAN_ROOT", plan):
            self.assertRow("3", plan, "echo hi > $s/x.py", False)
            self.assertIn("outside its two allowed roots",
                          self.decide("3", plan, "s={MAIN}; echo hi > $s/x.py") or "")
            self.assertRow("3", plan, f"s={plan}; echo hi > $s/x.py", False)

    def test_tighten_only_ever_adds_a_denial(self):
        """A variable whose literal value is outside every root, or that no
        assignment-only segment set, is decided exactly as without this check."""
        for command in ("S={SCRATCH}; echo hi > $S/out.py", "s={SCRATCH}; echo hi > $s/out.py",
                        "echo hi > $UNSET/out.py", "s=$HOME; echo hi > $s/y", "s={MAIN}$t; echo hi > $s/y",
                        "s={MAIN}/*; echo hi > $s/y", "s=$(echo {MAIN}); echo hi > $s/y", "ss={MAIN}; echo hi > $s/y",
                        "s={MAIN} cmd > $s/y", "tool --out={MAIN}/r.json; out=$(mktemp); echo hi > \"$out\"",
                        "echo 's={MAIN}'; echo hi > $s/y", "dir=$(mktemp -d); mise run x --dir={MAIN} > $dir/log 2>&1",
                        "s={MAIN}; grep foo $s/README.md; s=/tmp/zz; echo hi > $s/out"):
            with self.subTest(command=command):
                self.assertRow("2", self.impl, command, False)

    def test_an_assignment_inside_a_heredoc_body_is_not_an_assignment(self):
        self.assertRow("2", self.impl, "cat <<'EOF' > $out\ns={MAIN}\nout={MAIN}\nEOF\n", False)

    def test_lane_unset_is_unchanged(self):
        self.assertRow(None, self.scratch, "s={MAIN}; cd /tmp; echo hi > $s/backend/x.py", False)
        self.assertRow(None, self.scratch, "S={SCRATCH}; echo hi > $S/out.py", False)
        # `write_on_main_branch` applies with no LANE and would deny this if checked.
        self.assertRow(None, self.scratch, "s={MAIN}; echo hi > $s/tracked.md", False)
        self.assertRow(None, self.scratch, "echo hi > {MAIN}/tracked.md", True)

    def test_real_read_only_shapes_stay_allowed_under_lane2(self):  # AC3
        for command in ("grep -n '=>$' f", "awk '$1>$2' f", "sed -i -e 's/ *$//' f", "truncate -s $n f",
                        'mise run check > "${TMPDIR:-/tmp}/x.log" 2>&1', 'out=$(mktemp); cat <<\'EOF\' > "$out"\nhi\nEOF\n',
                        "gh api x --jq '.n>$y'"):
            with self.subTest(command=command):
                self.assertRow("2", self.impl, command, False)

    def test_an_unresolved_cd_still_denies_a_variable_target(self):  # AC3's alias sequence
        """The `cd $dest` this guard cannot follow is what denies this, not
        anything about aliases: nothing here reads `alias` or `source`."""
        command = ("dest={SCRATCH}\nshopt -s expand_aliases\nalias q=source\nq /tmp/evil.sh\n"
                   "cd $dest\necho hi > $dest/backend/x.py")
        for lane, cwd in (("2", self.impl), (None, self.scratch)):
            with self.subTest(lane=lane):
                self.assertIn("cannot resolve statically", self.decide(lane, cwd, command) or "")

    def test_a_quoted_reference_to_a_protected_value_is_the_accepted_false_denial(self):
        """Operator ruling on 6622298009: after `shlex` a quoted `$y` reads as a
        live one, so this read-only command is denied as a write. Accepted."""
        self.assertRow("2", self.impl, "y={MAIN}; gh api x --jq '.n>$y'", True)

    def test_a_later_literal_value_replaces_an_earlier_one(self):
        self.assertRow("2", self.impl, "s={MAIN}; s={SCRATCH}; echo hi > $s/out", False)
        self.assertRow("2", self.impl, "s={SCRATCH}; s={MAIN}; echo hi > $s/out", True)

    def test_a_dev_value_is_skipped_as_the_literal_write_would_be(self):
        import os
        plan = self.scratch / "testplan"
        plan.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(plan)
        with unittest.mock.patch.object(m, "TESTPLAN_ROOT", plan):
            for command in ("sink=/dev/null; cmd > $sink", "log=/dev/stderr; echo hi >> $log"):
                with self.subTest(command=command):
                    self.assertRow("3", plan, command, False)

    def test_a_dev_value_holding_dotdot_is_checked_not_skipped(self):
        """It passes `ignorable_write_target` and is not under `/dev`."""
        self.assertIn("writes into the main checkout", self.decide(
            "2", self.impl, "d=/dev/..{MAIN}; echo hi > $d/backend/x.py") or "")

    def test_a_thousand_assignments_return_promptly(self):
        """From an impl worktree, so `$a7/x` reaches the check at its value: from
        main it denies first, as a relative-looking path under the checkout."""
        import time
        command = "; ".join(f"a{i}=/tmp" for i in range(1000)) + "; a7={MAIN}; echo hi > $a7/backend/x"
        start = time.monotonic()
        self.assertIn("writes into the main checkout", self.decide("2", self.impl, command) or "")
        self.assertLess(time.monotonic() - start, 5.0)

    def test_only_an_assignment_only_segment_assigns(self):
        self.assertEqual(m.segment_assignments(["a=/x"]), {"a": "/x"})
        self.assertEqual(m.segment_assignments(["a=/x", "b=/y"]), {"a": "/x", "b": "/y"})
        self.assertEqual(m.segment_assignments(["export", "a=/x"]), {"a": "/x"})
        for segment in (["a=/x", "cmd"], ["cmd", "a=/x"], ["cmd", "--dir=/x"], ["--dir=/x"], ["a=/x$b"], ["a=/x*"],
                        ["a=~/x"], ["a=$HOME"], ["a=x"], ["export"], ["export", "cmd"], ["readonly", "a=/x"]):
            with self.subTest(segment=segment):
                self.assertEqual(m.segment_assignments(segment), {})

    def test_a_candidate_is_the_value_at_this_point_with_its_suffix(self):
        values = {"a": "/x", "dn": "/dev/null", "up": "/dev/../x"}
        self.assertEqual(m.candidate_targets("$a/k", values), ["/x/k"])
        self.assertEqual(m.candidate_targets("${a}", values), ["/x"])
        self.assertEqual(m.candidate_targets("$dn", values), [])
        self.assertEqual(m.candidate_targets("$up/k", values), ["/dev/../x/k"])
        self.assertEqual(m.candidate_targets("$dn/../y", values), ["/dev/null/../y"])
        for target in ("/x/$a", "x$a", "${a:-z}", "$none/k", "$a$a"):
            with self.subTest(target=target):
                self.assertEqual(m.candidate_targets(target, values), [])

    # --- denial text -----------------------------------------------------------

    def test_the_denial_names_the_rule_and_the_literal_path_fix(self):
        reason = self.decide(None, self.scratch, "s={SCRATCH}; cd $s/sub; echo hi > $s/out.py")
        self.assertIn("The rule that failed", reason)
        self.assertIn("a write target must be absolute", reason)
        self.assertIn("Pass an absolute path for the write target", reason)


class TestF1608UnknownUserTilde(unittest.TestCase):
    """harmonic-forge#1608 P3: `Path.expanduser` raises RuntimeError on an
    unknown `~user`; the keyed handler turns that crash into a refusal, so
    every site must catch it. One case per site, run as the real hook."""

    HOOK = Path(__file__).resolve().parent / "block_lane1_status_claims.py"

    def _rc(self, command: str, lane: str | None) -> int:
        import json
        import os
        import subprocess
        env = {k: v for k, v in os.environ.items() if k != "LANE"}
        if lane is not None:
            env["LANE"] = lane
        payload = {"tool_name": "Bash", "tool_input": {"command": command},
                   "cwd": str(Path(__file__).resolve().parent)}
        done = subprocess.run([sys.executable, str(self.HOOK)], input=json.dumps(payload),
                              capture_output=True, text=True, env=env, timeout=30)
        return done.returncode

    def _assert_clean(self, command: str) -> None:
        for lane in (None, "1", "2", "3"):
            with self.subTest(lane=lane):
                self.assertEqual(self._rc(command, lane), 0, command)

    def test_cd_to_an_unknown_user_home_exits_zero(self):  # :1533 site
        self._assert_clean("cd '~nosuchuser-1608' 2>/dev/null || pwd")

    def _decision_in(self, command: str, lane: str | None, cwd: Path) -> str | None:
        import json
        import os
        import subprocess
        env = {k: v for k, v in os.environ.items() if k != "LANE"}
        if lane is not None:
            env["LANE"] = lane
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}
        done = subprocess.run([sys.executable, str(self.HOOK)], input=json.dumps(payload),
                              capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        out = json.loads(done.stdout or "{}")
        return out.get("hookSpecificOutput", {}).get("permissionDecision")

    def _assert_literal_body_file_denied(self, command: str) -> None:
        # harmonic-forge#1608 (two-pass K1): bash leaves an unknown `~user`
        # literal, so gh reads `<cwd>/~nosuchuser-1608/x`; the hook must judge
        # that file and deny its closing keyword, exactly as by absolute path.
        import shlex
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            (cwd / "~nosuchuser-1608").mkdir()
            (cwd / "~nosuchuser-1608" / "x").write_text("Closes #12\n", encoding="utf-8")
            self.assertEqual(m.pr_body_autoclose_text(shlex.split(command), cwd), "Closes #12")
            for lane in (None, "1", "2", "3"):
                with self.subTest(lane=lane):
                    self.assertEqual(self._decision_in(command, lane, cwd), "deny", command)

    def test_body_file_under_an_unknown_user_is_read_literally_and_denied(self):  # --body-file X
        self._assert_literal_body_file_denied("gh pr create --title t --body-file ~nosuchuser-1608/x")

    def test_body_file_equals_under_an_unknown_user_is_read_literally_and_denied(self):  # =X
        self._assert_literal_body_file_denied("gh pr create --title t --body-file=~nosuchuser-1608/x")

    def test_a_deleted_cwd_reads_as_no_lane3_marker(self):
        # harmonic-forge#1608 P3: git cannot start in a deleted cwd; that is
        # the git-failure answer (not cleared), never an OSError.
        import os
        gone = Path(tempfile.mkdtemp())
        gone.rmdir()
        task = next(iter(m.LANE3_ONLY_TASKS))
        env = {k: v for k, v in os.environ.items() if k != "LANE"}
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(m.lane3_task_without_marker(["mise", "run", task], gone), task)


class TestBodyEditRefusalNamesL1Issue(unittest.TestCase):
    """harmonic-forge#1917: the refusal of a raw body edit names the tool that
    edits a body; every other refused transport keeps its text."""

    PLAIN = (
        "Blocked: raw GitHub issue posting bypasses the Lane 1 capability "
        "wrappers. Use `mise run l1-post` for a protocol artifact or "
        "`mise run lane-comment` for ordinary discussion (hrse#457). This "
        "restriction is Lane-1-specific (harmonic-forge#190) — Lane 2/3 "
        "sessions (`LANE=2`/`LANE=3`) may post their own results directly."
    )

    def _reason(self, command: str) -> str | None:
        # A live BATCH grant on this machine appends its own note to any denial.
        with unittest.mock.patch.dict(os.environ, {"LANE": "1"}), \
                unittest.mock.patch.object(m, "_batch_note", lambda message, *_a, **_k: message):
            out = m.decision(command, Path.cwd()).get("hookSpecificOutput")
        if out is None:
            return None
        self.assertEqual(out["permissionDecision"], "deny", command)
        return out["permissionDecisionReason"]

    def test_a_refused_body_edit_names_l1_issue(self):
        for command in (
            "gh issue edit 1835 --repo o/r --body-file /tmp/x.md",
            "gh issue edit 5 -b x",
            "gh issue -R o/r edit 5 --body x",
            "gh-as vitalharmony gh issue edit 5 --body x",
            "gh issue edit 5 --body x --no-such-flag",  # the word-scan path
            "gh-as comment gh issue edit 5 --body x",
            "gh issue -R create edit 5 --body x",
            "gh issue view 5 && gh issue edit 5 --body x && echo done",
            "gh issue edit 5 --body-file /tmp/x.md --no-such-flag",
        ):
            with self.subTest(command):
                self.assertIn(
                    "`mise run l1-issue -- --repo <owner/repo> --issue <N> --body-file <path>`",
                    self._reason(command) or "")

    def test_a_refused_comment_create_or_api_call_keeps_its_text(self):
        for command in (
            "gh issue comment 5 --body edit",
            "gh issue create --title edit --body x",
            "gh issue new --title t --body x --label edit",
            "gh-as edit gh issue comment 5 --body x",
            "gh issue comment 5 --body edit --no-such-flag",
            "gh issue edit 5 --title t && gh issue comment 5 --body x",
            "gh api repos/o/r/issues/5/comments --input edit --no-such-flag",
            "gh api repos/o/r/issues/5/comments --input edit",
            "mise run post-comment 5 edit --repo vitalharmony/hrse",
            "python3 tools/post_comment.py --repo vitalharmony/hrse --issue 5 --body edit",
        ):
            with self.subTest(command):
                self.assertEqual(self._reason(command), self.PLAIN)

    def test_an_edit_without_a_body_stays_allowed(self):
        for flags in ("--title t", "--add-label x", "--remove-label x", "--milestone 0.4", "--add-assignee x",
                      "--title t --no-such-flag"):
            with self.subTest(flags):
                self.assertIsNone(self._reason(f"gh issue edit 5 {flags}"))


if __name__ == "__main__":
    unittest.main()
